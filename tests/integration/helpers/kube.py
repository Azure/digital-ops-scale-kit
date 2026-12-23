"""Kubernetes assertion helpers for integration tests.

These helpers shell out to `kubectl` so the test process can read CRs and
Secrets that were written by cluster-side controllers (SecretSync, AIO
operators).

## Routing assumption

The helpers do NOT start `az connectedk8s proxy`. They route via the same
kubeconfig kubectl would normally pick up, with one workflow-time
override: if `SITEOPS_TEST_KUBECONFIG` is set in the environment, every
kubectl invocation is given an explicit `--kubeconfig=<path>` flag
pointed at that file. This makes direct integration-test reads independent
of ambient kubeconfig state and of the isolated per-proxy kubeconfig that
Site Ops creates for each `arc:` kubectl step. The override file is
read-only for the runner user (e.g. the k3s admin file at
`/etc/rancher/k3s/k3s.yaml`, mode 0644 from create-k3s-cluster).

For a remote Arc-onboarded cluster you would need to start an Arc proxy
before running these tests (or layer Arc-proxy management into the
helpers in a later change). Customer integration tests against a
production Arc cluster are out of scope today.

The `kubectl_available` fixture in `conftest.py` guards on actual
`kubectl version` exit. In CI it hard-fails rather than skipping so a
misconfigured workflow does not silently lose the headline coverage.
"""

import base64
import functools
import hashlib
import hmac
import importlib.util
import json
import os
import re
import shutil
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from siteops import sanitize
from siteops.sanitize import GUID_PLACEHOLDER, is_redaction_enabled, scrub, scrub_command

# Hard timeout per kubectl call so a flaky API server cannot hang a test.
KUBECTL_REQUEST_TIMEOUT = "10s"
KUBECONFIG_ENV = "SITEOPS_TEST_KUBECONFIG"
# The engine's scrub rules. `text_for_output` passes them to the output masker, which finds their
# matches in the same pass as credentials and known values.
SCRUB_RULES = (
    sanitize._RESOURCE_ID_PATTERN,
    sanitize._JWT_PATTERN,
    sanitize._UPN_PATTERN,
    sanitize._AZURE_HOST_PATTERN,
    sanitize._RESOURCE_GROUP_PATTERN,
    sanitize._GUID_PATTERN,
)
# The groups and values that the output masker reads from the environment.
_CONFIGURED_ENV = ("MASK_RESOURCE_GROUPS", "MASK_VALUES", "SITE_OVERRIDES", "INTEGRATION_SELECTOR")
_MASKER = Path(__file__).resolve().parents[3] / "scripts" / "mask-test-output.py"


def _kubectl_base() -> list[str]:
    """Return the base kubectl argv with an optional --kubeconfig override.

    Read at every call (not cached at import) so a test that temporarily
    unsets the env var via monkeypatch can fall back to default
    kubeconfig discovery.
    """
    base = ["kubectl"]
    override = os.environ.get(KUBECONFIG_ENV)
    if override:
        base.extend(["--kubeconfig", override])
    return base


@functools.cache
def _masker() -> Any:
    """The output masker's module, loaded from its script."""
    spec = importlib.util.spec_from_file_location("mask_test_output", _MASKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@functools.lru_cache(maxsize=16)
def _output_masker(
    kubeconfig: str, site_name: str, configured: tuple[str | None, ...], file_values: tuple[str, ...]
) -> Callable[[str], str]:
    """The output masker for the configured values, the values file's values, the kubeconfig path and
    the Site name, with the engine's scrub rules in its pass. The values file's values are part of
    the cache key, so a value a test adds makes a new masker.

    Groups pass as values, and a masker with a rewrite numbers nothing, so this masker holds no
    state between calls and no number that the job log's masker could use for another value. The
    rewrite also masks a GUID inside a word, such as in an address's domain, which the engine's
    bounded GUID rule leaves.

    Raises:
        ValueError: the configured values cannot be read, as the job log's masker would refuse.
    """
    module = _masker()
    environment = {name: value for name, value in zip(_CONFIGURED_ENV, configured) if value is not None}
    groups, values = module.configured(environment)
    # kubectl prints the kubeconfig path as it was given, so the path is masked as configured.
    known = [value for value in (*groups, *values, *file_values, kubeconfig, site_name) if value.strip()]
    return module.Masker(
        secrets=known, rules=SCRUB_RULES,
        rewrite=lambda segment: module.GUID.sub(GUID_PLACEHOLDER, scrub(segment) or ""),
    )


def text_for_output(text: str, site_name: str | None = None) -> str:
    """Mask text that a published failure or warning carries.

    When output is published, the output masker's own pass masks it, with the test kubeconfig
    path, `site_name` and the engine's scrub rules added. The configured values include those in
    the file that `MASK_VALUES_FILE` names, read at each call, so a value a test adds there masks
    the next text, such as a log line before it is cut. Credentials, GUIDs, configured values, the
    path, the Site name and the rules' matches (resource IDs, tokens, addresses, Azure hosts and
    quoted resource groups) are all found in the original text, and each overlap is replaced once.
    An overlap with a credential takes the credential's placeholder, one with a known value becomes
    `<secret>`, and one of rule matches and GUIDs alone takes the engine's replacement. Text whose
    configured values or values file cannot be read is withheld, while a values file not written
    yet holds no value. A local run keeps the text whole.
    """
    if not is_redaction_enabled() or not text:
        return text
    try:
        mask = _output_masker(
            os.environ.get(KUBECONFIG_ENV, ""), site_name or "",
            tuple(os.environ.get(name) for name in _CONFIGURED_ENV),
            tuple(_masker().file_values(os.environ)),
        )
    except (ValueError, OSError):
        return "(text withheld: the configured values could not be read)"
    return mask(text)


# kubectl writes the error it failed with at the start of a line. That error's text can quote
# another, such as a webhook's, so only the first such line names the failure.
_SERVER_ERROR = re.compile(r"^Error from server \((\w+)\)", re.MULTILINE)
# How kubectl ends when its own limit expires: `--request-timeout` before or partway through an
# answer, or `--timeout` in `kubectl wait`. Its log lines for retried requests start otherwise.
_CLIENT_TIMEOUT = re.compile(
    r"^(?:Unable to connect to the server|error): .*(?:context deadline exceeded|\(Client\.Timeout )"
    r"|^error: timed out waiting for the condition on ",
    re.MULTILINE,
)


def _primary_reason(stderr: Any) -> str | None:
    """The reason of the error kubectl failed with, such as `NotFound`, or None."""
    match = _SERVER_ERROR.search(stderr) if isinstance(stderr, str) else None
    return match[1] if match else None


def error_category(error: BaseException) -> str:
    """A closed category for a failed kubectl call, for a report that holds no cluster text."""
    if isinstance(error, subprocess.TimeoutExpired):
        return "timeout"
    if isinstance(error, OSError):
        return "kubectl unavailable"
    if getattr(error, "category", None):
        return error.category
    stderr = getattr(error, "stderr", "")
    reason = _primary_reason(stderr)
    if reason is None and isinstance(stderr, str) and _CLIENT_TIMEOUT.search(stderr):
        return "timeout"
    return {
        "Forbidden": "forbidden", "NotFound": "not found", "BadRequest": "bad request",
        "Timeout": "timeout", "ServerTimeout": "timeout",
    }.get(reason, "failed")


# The category of a kubectl result that is not UTF-8, or not the JSON document it should be.
UNREADABLE_OUTPUT = "unreadable output"


def _decoded(data: bytes | None) -> str:
    """kubectl output as text, with U+FFFD for each byte that is not UTF-8, so a message keeps the
    readable text and never carries a raw byte."""
    return (data or b"").decode("utf-8", errors="replace")


def _run(full_args: list[str], *, timeout: float, input: str | None = None) -> subprocess.CompletedProcess:
    """Run kubectl and read its output as bytes, the one place kubectl output is decoded.

    Text decoding in the process would fail on a byte that is not UTF-8, and on Windows it would
    turn the whole stream into None. Here stderr becomes text with U+FFFD for such a byte, and each
    reader decodes stdout as it needs: as text the same way, or as JSON strictly.

    Raises:
        KubectlError: with category `timeout` when kubectl does not finish within `timeout`, so a
            poll retries it as it retries a request that timed out. kubectl repeats its first
            request to a silent API server, so it can outlast this limit. The message names the
            command with its kubeconfig path replaced.
    """
    try:
        proc = subprocess.run(
            full_args, input=None if input is None else input.encode("utf-8"),
            capture_output=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        raise KubectlError(
            str(subprocess.TimeoutExpired(scrub_command(full_args), error.timeout)), 1, "", "timeout"
        ) from None
    proc.stderr = _decoded(proc.stderr)
    return proc


class KubectlError(RuntimeError):
    """Raised when a kubectl invocation fails for any reason other than NotFound.

    The message carries kubectl's error output scrubbed by `text_for_output`, and
    `stderr` keeps it whole for code that classifies the failure. `category`
    names a failure that kubectl's error output does not, such as output that
    cannot be read.
    """

    def __init__(self, message: str, returncode: int, stderr: str, category: str | None = None) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr
        self.category = category


def kubectl_json(args: list[str], *, timeout: int = 30) -> Any:
    """Run `kubectl <args> -o=json` and return the parsed JSON document.

    Args:
        args: kubectl arguments (e.g., `["get", "secret", "foo", "-n", "ns"]`).
            Do not include `kubectl` itself or `-o=json` (added automatically).
        timeout: subprocess timeout in seconds.

    Returns:
        The parsed document, as `get -o=json` prints it: a resource, with a `metadata` object, or
        a list, with an `items` array.

    Raises:
        KubectlError: if kubectl returns non-zero, or with category `unreadable output` if the
            output is not UTF-8, not valid JSON, or neither a resource nor a list. A document is
            never repaired, since a repaired one could change a value that a check then reads.
    """
    full_args = [
        *_kubectl_base(),
        *args,
        "-o=json",
        f"--request-timeout={KUBECTL_REQUEST_TIMEOUT}",
    ]
    proc = _run(full_args, timeout=timeout)
    if proc.returncode != 0:
        detail = text_for_output(proc.stderr.strip())
        raise KubectlError(
            f"kubectl {' '.join(args)} failed (exit {proc.returncode}): {detail}",
            proc.returncode,
            proc.stderr,
        )
    try:
        document = json.loads(proc.stdout.decode("utf-8"))
    except UnicodeDecodeError as e:
        raise KubectlError(
            f"kubectl {' '.join(args)} returned output that is not UTF-8, at byte {e.start}.",
            0,
            proc.stderr,
            UNREADABLE_OUTPUT,
        ) from None
    except json.JSONDecodeError as e:
        # The decoder's frames hold the output, which can be a Secret, and a long traceback prints them.
        raise KubectlError(
            f"kubectl {' '.join(args)} returned non-JSON output: {e}",
            0,
            proc.stderr,
            UNREADABLE_OUTPUT,
        ) from None
    if not _resource_or_list(document):
        raise KubectlError(
            f"kubectl {' '.join(args)} returned JSON that is neither a resource nor a list.",
            0,
            proc.stderr,
            UNREADABLE_OUTPUT,
        )
    return document


def _resource_or_list(document: Any) -> bool:
    """Whether `document` is a resource, with a `metadata` object, or a list, with an `items` array."""
    if not isinstance(document, dict):
        return False
    if "items" in document:
        return isinstance(document["items"], list)
    return isinstance(document.get("metadata"), dict)


def kubectl_object(args: list[str], *, timeout: int = 30) -> dict[str, Any]:
    """`kubectl_json` for a read of one named resource, which a list does not answer.

    Raises:
        KubectlError: as `kubectl_json`, and with category `unreadable output` for a list.
    """
    document = kubectl_json(args, timeout=timeout)
    if not isinstance(document, dict) or "items" in document:
        raise KubectlError(
            f"kubectl {' '.join(args)} did not return one resource.", 0, "", UNREADABLE_OUTPUT
        )
    return document


def kubectl_list(args: list[str], *, timeout: int = 30) -> dict[str, Any]:
    """`kubectl_json` for a list read. It returns the whole list, which a summary reads.

    Raises:
        KubectlError: as `kubectl_json`, and with category `unreadable output` for one resource
            or for a list with an item that is not an object.
    """
    document = kubectl_json(args, timeout=timeout)
    items = document.get("items") if isinstance(document, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise KubectlError(
            f"kubectl {' '.join(args)} did not return a list.", 0, "", UNREADABLE_OUTPUT
        )
    return document


def kubectl_text(args: list[str], *, timeout: int = 30) -> str:
    """Run `kubectl <args>` and return raw stdout text.

    Use for `-o jsonpath=...` and `--no-headers` outputs that are not JSON.

    Do not use to extract Secret payloads. The `data` and `stringData`
    fields of a Kubernetes Secret carry the secret values verbatim and
    would land in CI logs if returned from this helper into a
    `pytest.fail` message. Use `get_secret_value` instead, which keeps
    the value local to the test and never returns it on the failure path.
    """
    full_args = [
        *_kubectl_base(),
        *args,
        f"--request-timeout={KUBECTL_REQUEST_TIMEOUT}",
    ]
    proc = _run(full_args, timeout=timeout)
    if proc.returncode != 0:
        detail = text_for_output(proc.stderr.strip())
        raise KubectlError(
            f"kubectl {' '.join(args)} failed (exit {proc.returncode}): {detail}",
            proc.returncode,
            proc.stderr,
        )
    return _decoded(proc.stdout)


OPCUA_TEMPLATE_PREFIX = "azureiotoperationsconnectorforopcua-"


def list_opcua_connector_templates(namespace: str) -> list[str]:
    """Return OPC UA template names, including when the feature installs no CRD."""
    resource = "connectortemplates.akri.iotoperations.azure.com"
    crds = kubectl_list(["get", "customresourcedefinitions"])
    if not any(item["metadata"]["name"] == resource for item in crds["items"]):
        return []
    templates = kubectl_list(["get", resource, "-n", namespace])
    return [
        item["metadata"]["name"] for item in templates["items"]
        if item["metadata"]["name"].startswith(OPCUA_TEMPLATE_PREFIX)
    ]


def _is_not_found(error: KubectlError) -> bool:
    """True when kubectl failed with NotFound, not when its error only quotes one, and not when
    the failure has its own category, such as output that cannot be read."""
    return error.category is None and _primary_reason(error.stderr) == "NotFound"


def get_secret(name: str, namespace: str) -> dict[str, Any] | None:
    """Return the parsed Secret resource, or None if it does not exist.

    Raises:
        KubectlError: on errors other than NotFound.
    """
    try:
        return kubectl_object(["get", "secret", name, "-n", namespace])
    except KubectlError as e:
        if _is_not_found(e):
            return None
        raise


def get_secret_value(name: str, namespace: str, key: str) -> str | None:
    """Return the base64-decoded value of `data[key]` on the named Secret.

    Returns None if the Secret does not exist or the key is not present.
    """
    secret = get_secret(name, namespace)
    if secret is None:
        return None
    encoded = secret.get("data", {}).get(key)
    if encoded is None:
        return None
    return base64.b64decode(encoded).decode("utf-8")


def wait_for_secret(
    name: str,
    namespace: str,
    *,
    expected_key: str | None = None,
    timeout: int = 600,
    interval: int = 5,
) -> dict[str, Any]:
    """Poll for a Secret to materialize and return it once present.

    When `expected_key` is supplied, also requires `data[expected_key]` to be set.

    Args:
        name: Secret name.
        namespace: Secret namespace.
        expected_key: optional data key that must be present (e.g., the
            target_key from a SecretSync mapping).
        timeout: total wall-clock budget in seconds. Default 600 covers
            cold-start federated identity credential propagation, Key
            Vault RBAC propagation, and the first reconcile cycle. Tests
            that hit a known longer worst case should override upward.
        interval: poll interval in seconds.

    Returns:
        Parsed Secret resource.

    Raises:
        TimeoutError: if the Secret does not appear (or the expected key
            is missing) within `timeout`.
    """
    deadline = time.monotonic() + timeout
    last_error: str = "Secret never observed"
    while time.monotonic() < deadline:
        try:
            secret = get_secret(name, namespace)
            if secret is not None:
                if expected_key is None or expected_key in secret.get("data", {}):
                    return secret
                last_error = (
                    f"Secret found but `data[{expected_key}]` is missing. "
                    f"Available keys: {sorted(secret.get('data', {}).keys())}"
                )
            else:
                last_error = "Secret not yet present"
        except KubectlError as e:
            last_error = f"kubectl error during poll: {error_category(e)}"
        time.sleep(interval)
    raise TimeoutError(
        f"Timed out after {timeout}s waiting for Secret `{name}` in namespace "
        f"`{namespace}`. Last observation: {last_error}"
    )


def get_custom_resource(
    api_version: str, kind: str, name: str, namespace: str
) -> dict[str, Any] | None:
    """Return a custom resource by API version + kind + name, or None if not found.

    Args:
        api_version: e.g., `secretsync.x-k8s.io/v1alpha1`.
        kind: e.g., `SecretSync`.
        name: resource name.
        namespace: resource namespace.

    Returns:
        Parsed resource dict, or None if NotFound.

    Raises:
        KubectlError: on errors other than NotFound.
    """
    # kubectl accepts <kind>.<group> as the resource shorthand.
    group = api_version.split("/", 1)[0] if "/" in api_version else ""
    type_arg = f"{kind.lower()}.{group}" if group else kind.lower()
    try:
        return kubectl_object(["get", type_arg, name, "-n", namespace])
    except KubectlError as e:
        if _is_not_found(e):
            return None
        raise


def wait_for_cr(
    resource_type: str,
    name: str,
    namespace: str,
    *,
    timeout: int = 300,
    interval: int = 5,
) -> dict[str, Any]:
    """Poll for a custom resource to appear and return it.

    ARM accepting a PUT and the custom location projecting the resource to the
    cluster are separate events, so a read issued right after a deploy races
    the projection. Every cluster read of a just-deployed resource goes through
    here, otherwise the test is flaky in the failing direction.

    Args:
        resource_type: kubectl resource shorthand, for example
            `dataflows.connectivity.iotoperations.azure.com`.
        name: resource name.
        namespace: resource namespace.
        timeout: total seconds to wait for the projection, sized for the first
            projection on a cold cluster where the operator may still be
            starting rather than for a warm reread.
        interval: seconds between attempts.

    Returns:
        The parsed resource.

    Raises:
        KubectlError: The resource did not appear within the budget. The message
            names what was awaited and for how long, and carries the last
            kubectl diagnostic, since a bare timeout does not say whether the
            resource is late or the read is failing for another reason.
    """
    deadline = time.monotonic() + timeout
    last: KubectlError | None = None
    while True:
        try:
            return kubectl_object(["get", resource_type, name, "-n", namespace])
        except KubectlError as e:
            last = e
            if time.monotonic() >= deadline:
                raise KubectlError(
                    f"'{name}' ({resource_type}) did not appear in namespace "
                    f"'{namespace}' within {timeout}s. ARM accepted the write, so "
                    f"either the custom location has not projected it or the "
                    f"resource was never created. Last kubectl error: {last}",
                    last.returncode,
                    last.stderr,
                    last.category,
                ) from last
            time.sleep(interval)


def wait_for_cr_deleted(
    resource_type: str,
    name: str,
    namespace: str,
    *,
    timeout: int = 300,
    interval: int = 5,
) -> None:
    """Wait until a projected custom resource no longer exists."""
    deadline = time.monotonic() + timeout
    last: KubectlError | None = None
    while True:
        try:
            kubectl_object(["get", resource_type, name, "-n", namespace])
            last = None
        except KubectlError as error:
            if _is_not_found(error):
                return
            last = error
        if time.monotonic() >= deadline:
            detail = (
                f" Last kubectl error: {last}"
                if last is not None
                else ""
            )
            raise KubectlError(
                f"'{name}' ({resource_type}) still exists in namespace "
                f"'{namespace}' after {timeout}s.{detail}",
                last.returncode if last is not None else 1,
                last.stderr if last is not None else "",
                last.category if last is not None else None,
            )
        time.sleep(interval)


def cr_identity(resource_type: str, name: str, namespace: str) -> tuple[str, str]:
    """Return the `(uid, creationTimestamp)` identifying one projected resource.

    Kubernetes assigns both when an object is created and keeps them for its
    lifetime, so an unchanged pair across a redeploy is what separates a
    reconcile from a delete and recreate. A resource id cannot show this,
    because it is derived from the name and is identical either way.

    Args:
        resource_type: kubectl resource shorthand, for example
            `dataflows.connectivity.iotoperations.azure.com`.
        name: resource name.
        namespace: resource namespace.

    Returns:
        The object's `uid` and `creationTimestamp`.

    Raises:
        AssertionError: If either field is absent, since a comparison of two
            empty values would pass while proving nothing.
    """
    metadata = wait_for_cr(resource_type, name, namespace).get("metadata", {})
    uid = metadata.get("uid")
    created = metadata.get("creationTimestamp")
    assert uid and created, (
        f"'{name}' has no metadata.uid or metadata.creationTimestamp, so a "
        f"recreate could not be distinguished from a reconcile."
    )
    return uid, created


# The only value that means every instance of a resource is working. The AIO
# controller aggregates per-instance reports into `Unavailable`, `Degraded`,
# `Unknown`, or `Available`, in that severity order.
CR_HEALTH_AVAILABLE = "Available"

# Health is written after a resource is created, not with it. The data plane
# flushes reports to a ConfigMap on roughly a 60 second cycle and the controller
# polls that ConfigMap on roughly another, so a resource takes about two minutes
# from its own creation to report. Each deployment creates its own resources, so
# every wait budgets for that from scratch. The budget only costs wall clock
# when a resource is genuinely unhealthy, since a healthy one returns as soon as
# it reports.
_HEALTH_TIMEOUT = 300

# One read inside the poll loop. Short enough that several attempts fit in the
# budget above, and clamped further as the deadline approaches.
_HEALTH_READ_TIMEOUT = 30


def cr_health(
    resource_type: str, name: str, namespace: str, *, timeout: int = _HEALTH_READ_TIMEOUT
) -> dict[str, Any]:
    """Return the health block AIO reports for one projected resource.

    Empty until the controller has written it at least once, which is normal
    for the first minutes after a deploy rather than a failure.

    The read is short because the caller owns the waiting. A long read inside a
    poll loop would spend the loop's whole budget on one attempt.
    """
    cr = wait_for_cr(resource_type, name, namespace, timeout=timeout)
    return (cr.get("status") or {}).get("healthState") or {}


_POD_PHASES = {
    "Pending",
    "Running",
    "Succeeded",
    "Failed",
    "Unknown",
}
_CONTAINER_WAIT_REASONS = {
    "BackOff",
    "ContainerCreating",
    "CrashLoopBackOff",
    "CreateContainerConfigError",
    "CreateContainerError",
    "ErrImagePull",
    "ImagePullBackOff",
    "PodInitializing",
    "RunContainerError",
}
_WARNING_EVENT_REASONS = {
    "BackOff",
    "Evicted",
    "Failed",
    "FailedAttachVolume",
    "FailedCreate",
    "FailedMount",
    "FailedPostStartHook",
    "FailedPreStopHook",
    "FailedScheduling",
    "NodeNotReady",
    "Unhealthy",
}
_CONTAINER_TERMINATED_REASONS = {
    "Completed",
    "ContainerCannotRun",
    "DeadlineExceeded",
    "Error",
    "OOMKilled",
    "StartError",
}
_NODE_PRESSURE_CONDITIONS = {
    "DiskPressure",
    "MemoryPressure",
    "PIDPressure",
}


def _allowlisted_reason(value: Any, allowed: set[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "Other"


def _render_counts(counts: Counter[str]) -> str:
    return ",".join(f"{name}:{counts[name]}" for name in sorted(counts)) or "none"


def _last_termination(container: Any) -> str | None:
    """The allowlisted reason for a container's last termination, with its exit code when valid."""
    last = container.get("lastState") if isinstance(container, dict) else None
    terminated = last.get("terminated") if isinstance(last, dict) else None
    if not isinstance(terminated, dict) or not terminated:
        return None
    reason = _allowlisted_reason(terminated.get("reason"), _CONTAINER_TERMINATED_REASONS)
    code = terminated.get("exitCode")
    valid = isinstance(code, int) and not isinstance(code, bool) and 0 <= code <= 255
    return f"{reason}({code})" if valid else reason


def _restart_count(container: dict[str, Any]) -> int | None:
    count = container.get("restartCount")
    return count if isinstance(count, int) and not isinstance(count, bool) and count >= 0 else None


def restart_evidence(pod_list: Any) -> dict[str, Any]:
    """Closed restart evidence for one workload's pods: their count, their containers' restarts,
    the allowlisted reason and exit code of each container's last termination, and how many pods
    are unobserved.

    A pod is unobserved when its status gives no restart counter for one of its containers, as
    for a Pending pod with no container statuses yet, so its restarts are unknown rather than
    zero. The evidence describes the pods that exist when it is read, not pods replaced earlier.
    """
    pods = pod_list.get("items") if isinstance(pod_list, dict) else None
    pods = [pod for pod in pods if isinstance(pod, dict)] if isinstance(pods, list) else []
    restarts = unobserved = 0
    terminated: Counter[str] = Counter()
    for pod in pods:
        spec, status = pod.get("spec"), pod.get("status")
        declared = spec.get("containers") if isinstance(spec, dict) else None
        expected = {item.get("name") for item in declared if isinstance(item, dict)} if isinstance(
            declared, list
        ) else set()
        containers = status.get("containerStatuses") if isinstance(status, dict) else None
        containers = [item for item in containers if isinstance(item, dict)] if isinstance(
            containers, list
        ) else []
        counted, complete = set(), bool(containers)
        for container in containers:
            count = _restart_count(container)
            if count is None:
                complete = False
            else:
                restarts += count
                counted.add(container.get("name"))
            termination = _last_termination(container)
            if termination is not None:
                terminated[termination] += 1
        unobserved += not (complete and expected <= counted)
    return {
        "pods": len(pods), "restarts": restarts, "terminatedReasons": _render_counts(terminated),
        "unobserved": unobserved,
    }


def workload_restarts(namespace: str, label_selector: str) -> dict[str, Any]:
    """Restart evidence for the pods that match `label_selector`, closed values only.

    A read that fails gives `unavailable` with the error's category instead.
    """
    try:
        return restart_evidence(
            kubectl_list(["get", "pods", "-n", namespace, "-l", label_selector])
        )
    except (KubectlError, subprocess.TimeoutExpired, OSError) as error:
        return {"unavailable": error_category(error)}


def node_pressure(node_list: Any) -> str:
    """Count the node pressure conditions that hold, or `unavailable` when the nodes were not read.

    Only condition types and their count are reported, never a node name or message.
    """
    if not isinstance(node_list, dict):
        return "unavailable"
    counts: Counter[str] = Counter()
    for node in node_list.get("items") or []:
        status = node.get("status") if isinstance(node, dict) else None
        conditions = status.get("conditions") if isinstance(status, dict) else None
        for condition in conditions if isinstance(conditions, list) else ():
            if (
                isinstance(condition, dict)
                and condition.get("status") == "True"
                and condition.get("type") in _NODE_PRESSURE_CONDITIONS
            ):
                counts[condition["type"]] += 1
    return _render_counts(counts)


def dataflow_runtime_summary(
    profile_name: str,
    namespace: str,
) -> str:
    """Return allowlisted workload counts for a failed dataflow profile."""
    errors = (KubectlError, subprocess.TimeoutExpired, OSError)
    try:
        pod_list = kubectl_list(["get", "pods", "-n", namespace])
        event_list = kubectl_list(["get", "events", "-n", namespace])
    except errors:
        return "Runtime summary unavailable."
    try:
        node_list = kubectl_list(["get", "nodes"])
    except errors:
        node_list = None
    return runtime_summary(pod_list, event_list, profile_name, node_list)


def runtime_summary(
    pod_list: Any, event_list: Any, profile_name: str, node_list: Any = None
) -> str:
    """Return allowlisted workload counts from one pod, event and node snapshot.

    `terminatedReasons` counts each container's last termination before a restart by its reason
    and exit code, so a memory kill reads apart from a crash. `nodePressure` reads `unavailable`
    when `node_list` is None, as it is when the nodes could not be read.
    """
    pods = pod_list.get("items", []) if isinstance(pod_list, dict) else []
    events = (
        event_list.get("items", [])
        if isinstance(event_list, dict)
        else []
    )
    phase_counts: Counter[str] = Counter()
    profile_pods = 0
    unschedulable = 0
    waiting_reasons: Counter[str] = Counter()
    terminated_reasons: Counter[str] = Counter()
    for pod in pods:
        if not isinstance(pod, dict):
            continue
        metadata = pod.get("metadata", {})
        status = pod.get("status", {})
        if not isinstance(metadata, dict) or not isinstance(status, dict):
            continue
        phase_counts[
            _allowlisted_reason(status.get("phase"), _POD_PHASES)
        ] += 1
        labels = metadata.get("labels", {})
        owners = metadata.get("ownerReferences") or []
        searchable = [
            metadata.get("name"),
            *(
                labels.values()
                if isinstance(labels, dict)
                else ()
            ),
            *(
                owner.get("name")
                for owner in owners
                if isinstance(owner, dict)
            ),
        ]
        if any(
            isinstance(value, str) and profile_name in value
            for value in searchable
        ):
            profile_pods += 1
        conditions = status.get("conditions") or []
        if any(
            isinstance(condition, dict)
            and condition.get("reason") == "Unschedulable"
            for condition in conditions
        ):
            unschedulable += 1
        for container in status.get("containerStatuses") or []:
            if not isinstance(container, dict):
                continue
            state = container.get("state", {})
            waiting = (
                state.get("waiting", {})
                if isinstance(state, dict)
                else {}
            )
            if isinstance(waiting, dict) and waiting:
                waiting_reasons[
                    _allowlisted_reason(
                        waiting.get("reason"),
                        _CONTAINER_WAIT_REASONS,
                    )
                ] += 1
            termination = _last_termination(container)
            if termination is not None:
                terminated_reasons[termination] += 1

    warning_reasons: Counter[str] = Counter()
    for event in events:
        if not isinstance(event, dict) or event.get("type") != "Warning":
            continue
        warning_reasons[
            _allowlisted_reason(
                event.get("reason"),
                _WARNING_EVENT_REASONS,
            )
        ] += 1

    return (
        f"Runtime summary: profilePods={profile_pods}, "
        f"podPhases={_render_counts(phase_counts)}, "
        f"unschedulablePods={unschedulable}, "
        f"waitingReasons={_render_counts(waiting_reasons)}, "
        f"terminatedReasons={_render_counts(terminated_reasons)}, "
        f"warningEvents={_render_counts(warning_reasons)}, "
        f"nodePressure={node_pressure(node_list)}."
    )


def pod_phase(pod: Any) -> str:
    """The allowlisted phase of one pod resource."""
    status = pod.get("status") if isinstance(pod, dict) else None
    phase = status.get("phase") if isinstance(status, dict) else None
    return _allowlisted_reason(phase, _POD_PHASES)


def wait_for_cr_health(
    resource_type: str,
    name: str,
    namespace: str,
    *,
    expected: str = CR_HEALTH_AVAILABLE,
    timeout: int = _HEALTH_TIMEOUT,
    interval: int = 15,
    diagnostics: Callable[[], str] | None = None,
) -> dict[str, Any]:
    """Wait until AIO reports a resource healthy, and return the health block.

    This is what separates a resource ARM accepted from one that runs. A
    projected `spec` matches the declaration whether or not the dataflow can
    reach its endpoints, so health is the only signal that proves function.

    Health lags a successful deploy. The data plane flushes reports to a
    ConfigMap on roughly a 60 second cycle and the controller polls that
    ConfigMap on roughly another, so the value can take about two minutes to
    appear. An absent block means "not reported yet" and is polled through
    rather than failed on.

    Args:
        resource_type: kubectl resource shorthand, for example
            `dataflows.connectivity.iotoperations.azure.com`.
        name: resource name.
        namespace: resource namespace.
        expected: the status to wait for.
        timeout: total seconds to wait, sized for a resource reporting for the
            first time after its own creation.
        interval: seconds between polls.

    Returns:
        The `status.healthState` block once it reports `expected`.

    Raises:
        AssertionError: The status did not reach `expected` within the budget.
            The message carries the last status with the reason and message AIO
            supplied, which is what names the underlying fault.
        KubectlError: The resource could not be read. A read that times out is
            repeated within the budget.
    """
    deadline = time.monotonic() + timeout
    observed: str | None = None
    health: dict[str, Any] = {}
    while True:
        # Both the read and the sleep are clamped to what is left, so the
        # budget is a wall-clock bound. Without that, a read starting just
        # before the deadline runs to its own timeout past it.
        remaining = deadline - time.monotonic()
        try:
            health = cr_health(
                resource_type,
                name,
                namespace,
                timeout=max(1, int(min(_HEALTH_READ_TIMEOUT, max(remaining, 1)))),
            )
        except KubectlError as error:
            if error_category(error) != "timeout" or time.monotonic() >= deadline:
                raise
            continue
        observed = health.get("status")
        if isinstance(observed, str) and observed.casefold() == expected.casefold():
            return health
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval, remaining))

    if observed is None:
        diagnostic_suffix = (
            f" {diagnostics()}"
            if diagnostics is not None
            else ""
        )
        raise AssertionError(
            f"'{name}' never reported a health status within {timeout}s. AIO "
            f"writes `status.healthState.status` once the data plane has "
            f"reported, so the resource was projected but no instance of it "
            f"ever reported running.{diagnostic_suffix}"
        )
    diagnostic_suffix = (
        f" {diagnostics()}"
        if diagnostics is not None
        else ""
    )
    raise AssertionError(
        f"'{name}' reports health '{observed}' after {timeout}s, expected "
        f"'{expected}'. Reason: {health.get('reasonCode') or 'none given'}. "
        f"Message: {health.get('message') or 'none given'}."
        f"{diagnostic_suffix}"
    )


def wait_for_cr_status(
    api_version: str,
    kind: str,
    name: str,
    namespace: str,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: int = 300,
    interval: int = 5,
) -> dict[str, Any]:
    """Poll a CR until `predicate(cr)` returns True or `timeout` elapses.

    Args:
        api_version, kind, name, namespace: as for `get_custom_resource`.
        predicate: callable taking the parsed CR dict, returning True when
            the desired condition holds.
        timeout: total wall-clock budget in seconds.
        interval: poll interval in seconds.

    Returns:
        The CR dict for which the predicate first returned True.

    Raises:
        TimeoutError: if the predicate never holds within `timeout`. The
            error message includes the last observed CR status for
            debugging.
    """
    deadline = time.monotonic() + timeout
    last_observed: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        cr = get_custom_resource(api_version, kind, name, namespace)
        if cr is not None:
            last_observed = cr
            if predicate(cr):
                return cr
        time.sleep(interval)
    msg = (
        f"Timed out after {timeout}s waiting for {kind} `{name}` in "
        f"namespace `{namespace}` to satisfy predicate."
    )
    if last_observed is not None:
        status = last_observed.get("status", {})
        msg += f" Last observed status: {json.dumps(status, indent=2)}"
    else:
        msg += " Resource was never observed."
    raise TimeoutError(msg)


def list_pods(namespace: str, label_selector: str | None = None) -> list[dict[str, Any]]:
    """Return a list of pods in the namespace, optionally filtered by labels.

    Args:
        namespace: Pod namespace.
        label_selector: Optional `key=value,key2=value2` selector forwarded
            to `kubectl --selector`.

    Returns:
        List of pod dicts (the `items` array of the kubectl response).
    """
    args = ["get", "pods", "-n", namespace]
    if label_selector:
        args.extend(["-l", label_selector])
    return kubectl_list(args)["items"]


def is_pod_ready(pod: dict[str, Any]) -> bool:
    """True when the pod has a `Ready=True` status condition."""
    for condition in pod.get("status", {}).get("conditions", []):
        if condition.get("type") == "Ready" and condition.get("status") == "True":
            return True
    return False


def is_available() -> bool:
    """Return True if `kubectl` is on PATH and can reach a cluster.

    Used by the `kubectl_available` conftest fixture. When False, tests
    that depend on cluster reads should skip locally and hard-fail in CI.
    """
    if shutil.which("kubectl") is None:
        return False
    try:
        proc = _run(
            [*_kubectl_base(), "version", f"--request-timeout={KUBECTL_REQUEST_TIMEOUT}"],
            timeout=15,
        )
        return proc.returncode == 0
    except (KubectlError, FileNotFoundError):
        return False


def apply_manifest(manifest_yaml: str, *, timeout: int = 30) -> None:
    """Apply a YAML manifest piped to `kubectl apply -f -`.

    Args:
        manifest_yaml: full YAML document(s) to apply.
        timeout: subprocess timeout in seconds.

    Raises:
        KubectlError: if kubectl returns non-zero.
    """
    proc = _run(
        [*_kubectl_base(), "apply", "-f", "-", f"--request-timeout={KUBECTL_REQUEST_TIMEOUT}"],
        input=manifest_yaml,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise KubectlError(
            f"kubectl apply failed (exit {proc.returncode}): "
            f"{text_for_output(proc.stderr.strip())}",
            proc.returncode,
            proc.stderr,
        )


def delete_resource(
    kind: str,
    name: str,
    namespace: str,
    *,
    ignore_not_found: bool = True,
    wait: bool = True,
    timeout: int = 30,
) -> None:
    """Delete a Kubernetes resource during test teardown."""
    args = [
        *_kubectl_base(),
        "delete",
        kind,
        name,
        "-n",
        namespace,
        f"--request-timeout={KUBECTL_REQUEST_TIMEOUT}",
    ]
    if ignore_not_found:
        args.append("--ignore-not-found=true")
    if not wait:
        args.append("--wait=false")
    proc = _run(args, timeout=timeout)
    if proc.returncode != 0 and not (ignore_not_found and _is_not_found_text(proc.stderr)):
        raise KubectlError(
            f"kubectl delete {kind}/{name} failed (exit {proc.returncode}): "
            f"{text_for_output(proc.stderr.strip())}",
            proc.returncode,
            proc.stderr,
        )


def _is_not_found_text(text: str) -> bool:
    """True when the error is the standard kubectl NotFound diagnostic.

    Anchored on the error kubectl failed with, so an admission webhook
    error that quotes a NotFound in its reason is not swallowed by
    ignore-not-found delete flows.
    """
    return _primary_reason(text) == "NotFound" or "NotFound" == text.strip()


def _rollout_pending(deployment: dict[str, Any]) -> str | None:
    """What a Deployment's rollout still waits for, or None once it is complete.

    The rule is that of `kubectl rollout status`. The counts leave out pods that are terminating,
    so an old pod can still be shutting down when the rollout is complete.

    Raises:
        TimeoutError: if the rollout exceeded its progress deadline.
    """
    metadata, spec = deployment.get("metadata", {}), deployment.get("spec", {})
    status = deployment.get("status", {})
    if metadata.get("generation", 0) > status.get("observedGeneration", 0):
        return "the controller to observe the new spec"
    for condition in status.get("conditions") or []:
        if condition.get("type") == "Progressing" and condition.get("reason") == "ProgressDeadlineExceeded":
            raise TimeoutError(
                f"The rollout exceeded its progress deadline. Last status: {json.dumps(status)}"
            )
    wanted = spec.get("replicas") or 0
    total = status.get("replicas") or 0
    updated = status.get("updatedReplicas") or 0
    available = status.get("availableReplicas") or 0
    if updated < wanted:
        return f"new pods to be created ({updated} of {wanted})"
    if total > updated:
        return f"old pods to start terminating ({total - updated} left)"
    if available < updated:
        return f"new pods to become available ({available} of {updated})"
    return None


def wait_for_deployment_ready(
    name: str,
    namespace: str,
    *,
    min_ready_replicas: int = 1,
    timeout: int = 300,
    interval: int = 5,
) -> dict[str, Any]:
    """Poll a Deployment until its rollout is complete and `.status.readyReplicas` >=
    `min_ready_replicas`, so a pod of an earlier version does not count.

    Args:
        name: Deployment name.
        namespace: Deployment namespace.
        min_ready_replicas: minimum number of Ready pods required.
        timeout: total wall-clock budget in seconds.
        interval: poll interval in seconds.

    Returns:
        Parsed Deployment resource at the moment the predicate became true.

    Raises:
        TimeoutError: if the rollout does not complete with the ready replica count in time, or at
            once if it exceeded its progress deadline.
    """
    deadline = time.monotonic() + timeout
    last_status: dict[str, Any] = {}
    pending: str | None = None
    last_error: str | None = None
    while time.monotonic() < deadline:
        try:
            deploy = kubectl_object(["get", "deployment", name, "-n", namespace])
            last_status = deploy.get("status", {})
            last_error = None
            pending = _rollout_pending(deploy)
            ready = last_status.get("readyReplicas", 0) or 0
            if pending is None and ready >= min_ready_replicas:
                return deploy
        except KubectlError as e:
            last_error = f"kubectl error during poll: {error_category(e)}"
        time.sleep(interval)
    if last_error and last_status:
        observation = (
            f"Last kubectl error: {last_error}. Last successful status: "
            f"{json.dumps(last_status)}."
        )
    elif last_error:
        observation = last_error
    else:
        observation = f"Last status: {json.dumps(last_status)}"
    if pending:
        observation = f"The rollout waits for {pending}. {observation}"
    raise TimeoutError(
        f"Deployment `{name}` in `{namespace}` did not finish its rollout with "
        f"readyReplicas>={min_ready_replicas} within {timeout}s. {observation}"
    )


def wait_for_job_complete(
    name: str,
    namespace: str,
    *,
    timeout: int = 360,
) -> dict[str, Any]:
    """Wait for one Kubernetes Job to report its Complete condition.

    `kubectl wait` ends when its first request times out, so a call that timed out is repeated
    until `timeout` seconds have passed.

    Raises:
        KubectlError: if the Job is not complete in time, or at once for any other failure.
    """
    deadline, remaining = time.monotonic() + timeout, timeout
    while True:
        args = [
            *_kubectl_base(),
            "wait",
            "--for=condition=complete",
            f"job/{name}",
            "-n",
            namespace,
            f"--timeout={remaining}s",
            f"--request-timeout={KUBECTL_REQUEST_TIMEOUT}",
        ]
        try:
            proc = _run(args, timeout=remaining + 30)
            if proc.returncode != 0:
                raise KubectlError(
                    f"kubectl wait for job/{name} failed (exit {proc.returncode}): "
                    f"{text_for_output(proc.stderr.strip())}",
                    proc.returncode,
                    proc.stderr,
                )
            return kubectl_object(["get", "job", name, "-n", namespace])
        except KubectlError as error:
            remaining = int(deadline - time.monotonic())
            if error_category(error) != "timeout" or remaining < 1:
                raise
        time.sleep(1)


def get_endpoint_addresses(
    service_name: str, namespace: str
) -> list[str]:
    """Return the list of ready endpoint IPs backing a Service.

    Reads EndpointSlices (the modern replacement for Endpoints) filtered
    by the Kubernetes-managed label that ties slices to their parent
    Service. Returns only addresses with `conditions.ready=true`.

    Per the Kubernetes API reference, `endpoints[*].conditions.ready` is
    tri-valued: True, False, or None (publisher cannot determine). This
    helper treats None as not-ready so callers asserting "Service has at
    least one Ready endpoint" do not pass on indeterminate state.
    """
    result = kubectl_list(
        [
            "get",
            "endpointslices",
            "-n",
            namespace,
            "-l",
            f"kubernetes.io/service-name={service_name}",
        ]
    )
    addresses: list[str] = []
    for slice_ in result["items"]:
        for endpoint in slice_.get("endpoints", []):
            if endpoint.get("conditions", {}).get("ready") is True:
                addresses.extend(endpoint.get("addresses", []))
    return addresses


def wait_for_service_endpoints(
    service_name: str,
    namespace: str,
    *,
    min_addresses: int = 1,
    timeout: int = 60,
    interval: int = 2,
) -> list[str]:
    """Poll until a Service has at least `min_addresses` Ready endpoints.

    Absorbs the propagation lag between a pod transitioning Ready and
    the EndpointSlice controller publishing its address to the slice.
    For freshly-deployed pods, callers should typically `wait_for_deployment_ready`
    first to bound the wall-clock, then use this helper with a short
    budget to ride out the controller round-trip.

    Args:
        service_name: Service name.
        namespace: Service namespace.
        min_addresses: minimum number of Ready endpoint addresses required.
        timeout: total wall-clock budget in seconds.
        interval: poll interval in seconds.

    Returns:
        The list of Ready endpoint addresses at the moment the predicate
        became true.

    Raises:
        TimeoutError: if the Service does not reach the required address
            count within `timeout`.
    """
    deadline = time.monotonic() + timeout
    last_observed: list[str] = []
    last_error: str | None = None
    while time.monotonic() < deadline:
        try:
            last_observed = get_endpoint_addresses(service_name, namespace)
            last_error = None
            if len(last_observed) >= min_addresses:
                return last_observed
        except KubectlError as e:
            last_error = f"kubectl error during poll: {error_category(e)}"
        time.sleep(interval)
    if last_error and last_observed:
        observation = (
            f"Last kubectl error: {last_error}. Last successful observation: "
            f"{last_observed}."
        )
    elif last_error:
        observation = last_error
    else:
        observation = f"Last observed: {last_observed}."
    raise TimeoutError(
        f"Service `{service_name}` in `{namespace}` did not reach "
        f">={min_addresses} Ready endpoints within {timeout}s. {observation}"
    )


def wait_for_pod_phase(
    name: str,
    namespace: str,
    *,
    target_phases: tuple[str, ...] = ("Succeeded",),
    failure_phases: tuple[str, ...] = ("Failed",),
    timeout: int = 300,
    interval: int = 5,
) -> dict[str, Any]:
    """Poll a Pod until its `.status.phase` is in `target_phases`.

    Args:
        name: Pod name.
        namespace: Pod namespace.
        target_phases: phases that satisfy the wait (return).
        failure_phases: phases that cause early failure (raise).
        timeout: total wall-clock budget in seconds.
        interval: poll interval in seconds.

    Returns:
        Parsed Pod resource at the moment the predicate became true.

    Raises:
        RuntimeError: if the Pod enters a failure phase before timeout.
        TimeoutError: if neither target nor failure phase is reached.
    """
    deadline = time.monotonic() + timeout
    last_phase = "<unknown>"
    last_error: str | None = None
    while time.monotonic() < deadline:
        try:
            pod = kubectl_object(["get", "pod", name, "-n", namespace])
            last_phase = pod.get("status", {}).get("phase", "<unknown>")
            last_error = None
            if last_phase in target_phases:
                return pod
            if last_phase in failure_phases:
                raise RuntimeError(
                    f"Pod `{name}` in `{namespace}` entered failure phase "
                    f"`{last_phase}` before reaching {target_phases}."
                )
        except KubectlError as e:
            last_error = f"kubectl error during poll: {error_category(e)}"
        time.sleep(interval)
    if last_error and last_phase != "<unknown>":
        observation = (
            f"Last kubectl error: {last_error}. Last observed phase: "
            f"{last_phase}."
        )
    elif last_error:
        observation = last_error
    else:
        observation = f"Last observed phase: {last_phase}."
    raise TimeoutError(
        f"Pod `{name}` in `{namespace}` did not reach {target_phases} "
        f"within {timeout}s. {observation}"
    )


def get_pod_logs(
    name: str,
    namespace: str,
    *,
    container: str | None = None,
    tail: int | None = None,
    timeout: int = 30,
) -> str:
    """Return raw `kubectl logs` output for a pod, only its last `tail` lines when given."""
    args = ["logs", name, "-n", namespace]
    if container:
        args.extend(["-c", container])
    if tail is not None:
        args.append(f"--tail={tail}")
    return kubectl_text(args, timeout=timeout)


def assert_secret_value_equals(actual: str, expected: str, *, context: str) -> None:
    """Assert two secret values are byte-equal without echoing either to logs.

    Use this instead of `assert actual == expected` when comparing values
    pulled from a Kubernetes Secret. Plain `assert ==` and f-string
    failure messages would interpolate the value into pytest output, the
    GitHub Actions step log, and any artifact upload of the run log. On
    mismatch this helper reports lengths and short non-reversible
    fingerprints only.

    Args:
        actual: value read from the cluster.
        expected: value the deploy was supposed to write.
        context: short identifier (e.g., "Site=foo Secret=bar Key=baz")
            included in the failure message so a multi-secret loop can be
            triaged.

    Raises:
        AssertionError: if the values differ. The message carries lengths
            and 8-char SHA-256 fingerprints, never the values themselves.
    """
    if hmac.compare_digest(actual, expected):
        return
    actual_fp = hashlib.sha256(actual.encode("utf-8")).hexdigest()[:8]
    expected_fp = hashlib.sha256(expected.encode("utf-8")).hexdigest()[:8]
    raise AssertionError(
        f"Materialized Kubernetes Secret value did not match. {context}. "
        f"Expected len={len(expected)} fp={expected_fp}, "
        f"actual len={len(actual)} fp={actual_fp}."
    )
