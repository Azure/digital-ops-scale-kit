# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Azure CLI and kubectl executor for deployments.

This module handles the low-level execution of:
- Azure deployment commands (az deployment group/sub create)
- kubectl commands via Arc-connected cluster proxy

Each Azure CLI process it starts receives `AZURE_HTTP_USER_AGENT` with
"siteops/{version} (ci=...; manifest=...)" for usage data in Azure request
logs, without changing the environment of the calling process.
"""

import json
import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, TextIO

from siteops import azure_cli_errors, process_supervision
from siteops.azure_cli_errors import (
    SERVER_ERROR_CODES,
    SERVER_ERROR_REASONS,
    THROTTLING_CODES,
    THROTTLING_REASONS,
    Command,
)
from siteops.diagnostics import (
    ARC_PROXY_EXIT_UNCONFIRMED,
    ARC_PROXY_STOP_FORCED,
    CHECK_REFUSED,
    CLEANUP_INCOMPLETE,
    OTHER_FAILURE,
    ProviderFailure,
    arm_failure,
    provider_document,
    warn,
)
from siteops.process_args import prepare_process_args
from siteops.runtime import (
    RuntimePathError,
    RuntimePaths,
    bounded_runtime_path,
    cleanup_location,
    create_private_directory,
    create_private_file,
    describe_os_error,
)
from siteops.sanitize import (
    is_redaction_enabled,
    scrub_command_for_output,
    scrub_for_output,
    scrub_site_for_output,
)
from siteops.user_agent import azure_cli_environment

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Thread Safety Locks
# ---------------------------------------------------------------------------

# Lock for allocating unique Arc proxy ports
_arc_port_lock = threading.Lock()

# Track allocated Arc proxy port slots to avoid conflicts
# Each slot represents a (api_server_port, internal_port) pair
_allocated_arc_port_slots: set[int] = set()

# URL pattern - only HTTPS allowed for security
HTTPS_URL_PATTERN = re.compile(r"^https://", re.IGNORECASE)


class ExecutionSettingError(ValueError):
    """An execution setting in the environment cannot be used."""


_SETTING_MAXIMUM = 999_999_999


@dataclass(frozen=True)
class EnvironmentCount:
    """A positive whole number that an environment variable may override.

    Read when a deployment checks the settings its operations need before it
    submits anything, and again by the step that uses it, never at import, so
    every other command runs whatever the value. Any spelling Python's `int`
    reads is accepted, as before, such as ` 7 `, `+7` or `1_000`. The error
    names the variable and its default and carries no value, so it is safe on
    every output destination.
    """

    variable: str
    default: int
    unit: str

    def value(self) -> int:
        """Return the configured count, or raise `ExecutionSettingError`."""
        raw = os.environ.get(self.variable)
        if raw is None:
            return self.default
        try:
            count = int(raw)
        except ValueError:
            count = 0
        if 0 < count <= _SETTING_MAXIMUM:
            return count
        raise ExecutionSettingError(
            f"{self.variable} must be a whole number of {self.unit} from 1 to "
            f"{_SETTING_MAXIMUM}. Correct it, or unset it to use the default of "
            f"{self.default}."
        )


# Upper bound for `_probe_arc_proxy_ready`. Default 180s covers
# observed worst-case proxy startup of ~120s on constrained infra,
# with headroom. Fast environments return in 3-10s.
ARC_PROXY_STARTUP_WAIT = EnvironmentCount("SITEOPS_ARC_PROXY_WAIT", 180, "seconds")

# TCP bind happens microseconds after the proxy is usable, so poll
# fast. Kubectl readiness is gated on API server response time, so
# faster polling adds no value.
_ARC_PROXY_PROBE_TCP_INTERVAL_S = 0.2
_ARC_PROXY_PROBE_READINESS_INTERVAL_S = 0.5

# Reserved window for the kubectl readiness phase so a late TCP bind
# still gets time to confirm the tunnel. Capped at half the total
# budget so very short timeouts allocate to both phases.
_ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S = 10.0

# Attempts when `az connectedk8s proxy` exits with port-in-use. Slots may
# collide with processes outside the in-process allocator.
ARC_PROXY_MAX_PORT_RETRIES = EnvironmentCount(
    "SITEOPS_ARC_PROXY_MAX_PORT_RETRIES", 3, "attempts"
)

# Matches `az connectedk8s proxy` port-in-use stderr (e.g. "ERROR: Port 47020
# is already in use.").
_ARC_PROXY_PORT_IN_USE_PATTERN = re.compile(
    r"port\s+\d+\s+is\s+already\s+in\s+use", re.IGNORECASE
)

# Install guidance shared by capability preflight and runtime messages.
AZURE_CLI_INSTALL_URL = "https://aka.ms/installazurecli"
_AZURE_CLI_NOT_FOUND = (
    f"Azure CLI (`az`) was not found on PATH. Install it from {AZURE_CLI_INSTALL_URL}."
)
CONNECTEDK8S_EXTENSION = "connectedk8s"
CONNECTEDK8S_INSTALL_COMMAND = "az extension add --name connectedk8s"

# `az extension show` reads local files only, so a short bound is enough.
AZURE_CLI_EXTENSION_PROBE_TIMEOUT_SECONDS = 20

# Azure CLI's own error for an extension that is not installed.
_AZ_EXTENSION_NOT_INSTALLED_PATTERN = re.compile(
    r"The extension \S+ is not installed", re.IGNORECASE
)

# What `az connectedk8s proxy` prints when the extension is missing. Stdin is
# empty, so the install question always fails: "Unable to prompt" where stdin
# is not a terminal, and on Windows, where the null device counts as one, the
# question itself on stdout followed by an end of input error. Dynamic install
# turned off reports the command as not recognized. A successful install on
# first use prints "requires the extension" too, so the refusal is matched.
_ARC_PROXY_EXTENSION_MISSING_PATTERN = re.compile(
    r"requires the extension connectedk8s\. "
    r"(?:Unable to prompt|Do you want to install it now)|"
    r"extension connectedk8s is not installed|"
    r"'connectedk8s' is misspelled or not recognized",
    re.IGNORECASE,
)

# Default deployment observation deadline (60 minutes).
DEFAULT_AZ_TIMEOUT_SECONDS = 3600

# Default timeout for kubectl operations (10 minutes)
DEFAULT_KUBECTL_TIMEOUT_SECONDS = 600

# Per-poll az timeout for wait steps. Short by design: a single poll that hangs
# should not block the whole interval. The 3600s deploy default is wrong here.
DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS = 60

# Circuit breaker for wait steps: abort after this many consecutive transient or
# unknown polling errors so a broken `az`/network does not burn the full timeout.
# A single successful observation resets the counter.
WAIT_MAX_CONSECUTIVE_ERRORS = EnvironmentCount(
    "SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS", 10, "polling errors"
)

# Submit with `--no-wait`, then observe with fresh `deployment ... show` processes.
# A blocking create can retain an expired federated assertion (AADSTS700024)
# while ARM continues the deployment. Short-lived observation calls let CI
# credential refresh take effect between requests.
DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS = 300
DEFAULT_DEPLOYMENT_POLL_INTERVAL_SECONDS = 20
DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES = 3

# Bound visibility checks after a submission. If `show` never finds the
# deployment, stop observing and report unknown completion rather than
# inferring that Azure rejected the request. After a submission that may have
# reached ARM, every `show` in this window must report the deployment missing
# before it is submitted again.
DEPLOYMENT_NOTFOUND_GRACE_SECONDS = 120

# Maximum continuous wall-clock time the poller tolerates being unable to OBSERVE the
# deployment (auth blip, throttling, 5xx, torn credential-cache read). Sized to span at
# least two CI credential-refresh cycles so a single late or failed refresh self-heals
# before we give up. An observation error never itself fails the deployment. Only a
# terminal provisioningState, this grace, or the overall deadline ends the poll.
DEPLOYMENT_OBSERVATION_GRACE_SECONDS = 600

# Terminal ARM deployment provisioning states. Everything else (Accepted, Running,
# Creating, Updating, ...) is intermediate and keeps polling. The poll fails closed: an
# unrecognized state polls to the deadline rather than being mistaken for success.
_DEPLOYMENT_TERMINAL_SUCCESS = frozenset({"Succeeded"})
_DEPLOYMENT_TERMINAL_FAILURE = frozenset({"Failed", "Canceled"})

# Classification patterns for `az` failures during a wait poll. Order matters.
# Codes are matched before prose, because "was not found" appears in messages of
# every class: an authorization failure reports a principal that could not be
# found, and a 5xx can carry it as incidental detail. A permanent error fails the
# wait immediately, a transient one keeps polling.
_WAIT_NOT_FOUND_CODE_PATTERN = re.compile(
    # `NotFound` is bounded so it does not match the tail of a more specific
    # code. `SubscriptionNotFound` is a permanent configuration error, not a
    # missing resource, and an unbounded match classified it as the latter.
    r"ResourceNotFound|status code:\s*404|\(?\bNotFound\b\)?",
    re.IGNORECASE,
)
_WAIT_NOT_FOUND_PHRASE_PATTERN = re.compile(
    r"was not found|could not be found",
    re.IGNORECASE,
)
_WAIT_PERMANENT_ERROR_PATTERN = re.compile(
    r"AuthorizationFailed|does not have authorization|\bForbidden\b|status code:\s*403|"
    r"az login|not logged in|AADSTS|SubscriptionNotFound|InvalidResourceId|"
    r"is not a valid resource id|InvalidAuthenticationToken|ExpiredAuthenticationToken|"
    r"InvalidTemplate",
    re.IGNORECASE,
)
# ARM's codes and reason phrases for throttling, a temporary server fault or a 408, the same ones a
# resource read reports.
_TRANSIENT_CODES = frozenset(map(azure_cli_errors.folded, (*THROTTLING_CODES, *SERVER_ERROR_CODES, "RequestTimeout")))
_TRANSIENT_REASONS = frozenset(
    map(azure_cli_errors.folded, (*THROTTLING_REASONS, *SERVER_ERROR_REASONS, "Request Timeout")),
)
# A status line, a timeout or a lost connection in a failure that is not a response from the server. These
# fallbacks stay as they were until the executor reads every failure in its command's forms.
_WAIT_TRANSIENT_TEXT_PATTERN = re.compile(
    # `timeout` is bounded as a whole word. Azure parameter names embed it
    # freely (`idleTimeoutInMinutes`, `sessionTimeoutSeconds`), and an unbounded
    # match would read a deterministic validation error naming one as transient
    # and retry a submit that can never succeed.
    r"timed out|\btimeouts?\b|status code:\s*429|status code:\s*5\d\d|"
    r"connection (?:reset|aborted|refused)|temporarily unavailable|Gateway Time-?out",
    re.IGNORECASE,
)


class WaitState(Enum):
    """Outcome of a single wait-condition observation."""

    SATISFIED = "satisfied"
    FAILED = "failed"
    PENDING = "pending"


@dataclass(frozen=True)
class ToolCallResult:
    success: bool
    stdout: str = ""
    stderr: str = ""
    diagnostic: ProviderFailure | None = None


@dataclass(frozen=True)
class ConditionObservation:
    state: WaitState
    observed: str | None = None
    error: str | None = None
    diagnostic: ProviderFailure | None = None


@dataclass(frozen=True)
class ProxySession:
    kubeconfig: str | None = None
    diagnostic: ProviderFailure | None = None
    error: str | None = None


def _cli_failure(stdout: str, stderr: str) -> ProviderFailure:
    if len(stderr) > 8192:
        return OTHER_FAILURE
    text = stderr
    try:
        envelope = json.loads(text)
    except (ValueError, RecursionError):
        if text.lstrip().startswith(("{", "[")):
            return OTHER_FAILURE
    else:
        return arm_failure([envelope["error"]]) if type(envelope) is dict and "error" in envelope else OTHER_FAILURE
    # An ARM code outranks Azure CLI prose, which a refusal's own message may quote.
    code = _CLI_ERROR_CODE.match(text)
    if code and (refusal := arm_failure([{"code": code["code"]}])) == CHECK_REFUSED:
        return refusal
    if _is_subscription_not_visible(text):
        return ProviderFailure("subscription-not-visible")
    if _is_missing_parameter_prompt(stdout[:8192], text):
        return ProviderFailure("template-invalid")
    match = re.match(r"(?:ERROR:\s*)?\(?((?:AuthorizationFailed|InvalidTemplate))\)?(?:\s*[: -]|$)", text)
    if match:
        return ProviderFailure("authorization-failed" if match[1] == "AuthorizationFailed" else "template-invalid")
    return OTHER_FAILURE


# Azure CLI prints an ARM error response as `ERROR: (Code) Message`.
_CLI_ERROR_CODE = re.compile(r"(?:ERROR:\s*)?\((?P<code>[A-Za-z][A-Za-z0-9.]{0,63})\)")


def _provisioning_state(stdout: str) -> str | None:
    """Return the provisioning state in a deployment `show` response, or None."""
    try:
        document = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    properties = document.get("properties") if isinstance(document, dict) else None
    state = properties.get("provisioningState") if isinstance(properties, dict) else None
    return state if isinstance(state, str) and state else None


def _observation_reason(call: ToolCallResult | None) -> str:
    """Say why a `show` could not confirm whether a deployment exists."""
    if call is None:
        return "its deadline passed first"
    if call.success:
        return "Azure returned no provisioning state"
    code = _CLI_ERROR_CODE.match(call.stderr or "")
    if code:
        return f"Azure reported {code['code']}"
    lines = (call.stderr or "").strip().splitlines()
    return f"Azure CLI reported: {lines[0][:200]}" if lines else "Azure CLI reported no detail"


def _provider_error_text(detail: str, failure: ProviderFailure = OTHER_FAILURE) -> str:
    return provider_document(failure)["summary"] if is_redaction_enabled() else detail


# Azure CLI refuses locally when `--subscription` names a subscription the
# account signed in to Azure CLI cannot see, including an account with tenant
# access only. ARM reports the same condition as `SubscriptionNotFound`. In
# both cases the request is rejected before any deployment starts.
_SUBSCRIPTION_NOT_VISIBLE_PATTERN = re.compile(
    r"Subscription '[^'\r\n]*' not found|tenant-level account only|SubscriptionNotFound",
    re.IGNORECASE,
)


def _is_subscription_not_visible(stderr: str) -> bool:
    return bool(_SUBSCRIPTION_NOT_VISIBLE_PATTERN.search(stderr or ""))


# Azure CLI asks for any template parameter without a value before it sends the
# deployment. Stdin is empty, so the question fails at once: "Missing input
# parameters" where stdin is not a terminal, or, on Windows, where the null
# device counts as one, the question on stdout followed by an end of input
# error.
_AZ_MISSING_PARAMETERS_PATTERN = re.compile(r"Missing input parameters", re.IGNORECASE)
_AZ_PARAMETER_PROMPT_PATTERN = re.compile(r"Please provide \S+ value for '[^'\r\n]+'")
_AZ_END_OF_INPUT_PATTERN = re.compile(r"EOF when reading a line")


def _is_missing_parameter_prompt(stdout: str, stderr: str) -> bool:
    return bool(
        _AZ_MISSING_PARAMETERS_PATTERN.search(stderr or "")
        or (
            _AZ_END_OF_INPUT_PATTERN.search(stderr or "")
            and _AZ_PARAMETER_PROMPT_PATTERN.search(stdout or "")
        )
    )


def _missing_parameter_message(stdout: str, stderr: str) -> str:
    """Explain a deployment that failed because template parameters have no value."""
    parts = [
        "Template parameters have no value, so the deployment was rejected "
        "before any resource changed. Add values for them to the step's "
        "parameter files or the Site's parameters, then retry."
    ]
    asked = [match.group(0) for match in _AZ_PARAMETER_PROMPT_PATTERN.finditer(stdout or "")]
    if asked:
        parts.append(f"Azure CLI asked: {asked[0]}")
    reported = (stderr or "").strip()
    if reported:
        parts.append(f"Azure CLI reported: {reported}")
    return " ".join(parts)


def _subscription_not_visible_message(stderr: str, *, submission: bool) -> str:
    """Explain a subscription that Azure CLI's account cannot see."""
    parts = ["The target subscription is not visible to the account signed in to Azure CLI."]
    if submission:
        parts.append("No deployment was started.")
    parts.append(
        "Run `az account list` to see the subscriptions this account can use, "
        "or run `az login` with an account that can access the subscription."
    )
    reported = (stderr or "").strip()
    if reported:
        parts.append(f"Azure CLI reported: {reported}")
    return " ".join(parts)


def _is_transient_az_error(stderr: str, *, command: Command) -> bool:
    """Whether `command`'s failure shows throttling, a temporary server fault or a lost connection.

    When the first error record is a response from the server, as `azure_cli_errors.parse` reads it,
    only its ARM code or reason phrase decides. A provider's message, a response body or inner details
    then never count, so they never send a deployment again. Otherwise the text fallbacks decide.
    """
    reported = azure_cli_errors.parse(stderr, command=command)
    if isinstance(reported, azure_cli_errors.ServerResponse):
        return (
            reported.code is not None and azure_cli_errors.folded(reported.code) in _TRANSIENT_CODES
            or reported.reason is not None and azure_cli_errors.folded(reported.reason) in _TRANSIENT_REASONS
        )
    return bool(_WAIT_TRANSIENT_TEXT_PATTERN.search(stderr))


def _classify_az_error(stderr: str, *, command: Command) -> str:
    """Classify the stderr of `command`'s failure, for a submission, a deployment's poll or a wait step.

    Returns one of `resource_not_found`, `permanent`, `transient`, or `unknown`.
    Codes are tested before the not-found prose, which appears in messages of
    every class. A subscription the account cannot see is permanent, since
    Azure CLI rejects it before sending anything. `_is_transient_az_error`
    decides `transient`.
    """
    text = stderr or ""
    if _is_subscription_not_visible(text):
        return "permanent"
    if _WAIT_NOT_FOUND_CODE_PATTERN.search(text):
        return "resource_not_found"
    if _WAIT_PERMANENT_ERROR_PATTERN.search(text):
        return "permanent"
    if _is_transient_az_error(text, command=command):
        return "transient"
    if _WAIT_NOT_FOUND_PHRASE_PATTERN.search(text):
        return "resource_not_found"
    return "unknown"


def _format_arm_error(error_node: Any) -> str:
    """Flatten an ARM error object (`code`/`message`/`details`) into one line.

    Used to surface deployment failure detail. Falls back to a JSON dump for shapes that
    do not match the standard ARM error envelope.
    """
    if not isinstance(error_node, dict):
        return str(error_node)
    # Coerced, since this runs while reporting a failure. A provider returning
    # an unexpected shape must not raise from the reporting path and mask the
    # failure being reported.
    code = str(error_node.get("code", "") or "")
    message = str(error_node.get("message", "") or "")
    parts = [part for part in (code, message) if part]
    text = ": ".join(parts) if parts else json.dumps(error_node, default=str)
    details = error_node.get("details")
    if isinstance(details, list) and details and isinstance(details[0], dict):
        detail_code = str(details[0].get("code", "") or "")
        detail_message = str(details[0].get("message", "") or "")
        detail_text = ": ".join(part for part in (detail_code, detail_message) if part)
        if detail_text:
            text = f"{text} ({detail_text})"
    return text


# A Bicep module compiles to a nested deployment, so every module shares this resource
# type. Reporting the type alone would name the mechanism rather than the module.
_NESTED_DEPLOYMENT_TYPE = "microsoft.resources/deployments"


def _operation_target_label(target: Any) -> str:
    """Name the resource a failed deployment operation targeted.

    Falls back to the resource id, then to an empty string when the operation
    carries no target at all. Both fields are coerced, since this runs while
    reporting a failure and a tool that returned something unexpected must not
    raise from the reporting path itself.
    """
    if not isinstance(target, dict):
        return ""
    resource_type = str(target.get("resourceType") or "")
    resource_id = str(target.get("id") or "")

    if resource_type.lower() == _NESTED_DEPLOYMENT_TYPE:
        name = str(target.get("resourceName") or "") or resource_id.rsplit("/", 1)[-1]
        if name:
            return f"{resource_type}/{name}"

    return resource_type or resource_id


def _describe_condition(condition: Any) -> str:
    """Human-readable one-line description of a wait condition for logs."""
    if getattr(condition, "type", None) == "arm-tag":
        return f"tag '{condition.tag_key}'='{condition.expected_value}' on {condition.resource_id}"
    return f"condition type '{getattr(condition, 'type', 'unknown')}'"


def _wait_failure_message(
    condition: Any,
    *,
    reason: str,
    last_value: str | None,
    last_error: str | None,
    poll_count: int,
    elapsed_seconds: float,
) -> str:
    """Build a diagnostic message for a failed or timed-out wait.

    Carries both the last observed value and the last underlying error so the
    operator can diagnose in one read (the diagnostic-on-failure convention).
    """
    parts = [f"Wait failed ({reason}) for {_describe_condition(condition)}."]
    if last_value is not None:
        parts.append(f"Last observed value: {last_value!r}.")
    else:
        parts.append("Tag value never observed.")
    if last_error:
        parts.append(f"Last error: {last_error}")
    parts.append(f"Polls: {poll_count}, elapsed: {elapsed_seconds:.0f}s.")
    return " ".join(parts)

# Arc proxy port configuration
# Each proxy needs 2 ports: api_server_port (--port) and internal_port (api_server_port - 1)
# We allocate slots with spacing of 10 to avoid conflicts
# Start at 47021 (not 47011) so slot 0 also triggers the fallback logic in Azure CLI
# This ensures internal port is always (api_server_port - 1), not the hardcoded 47010
ARC_PROXY_PORT_BASE = 47021  # First slot uses 47021/47020, avoiding default 47010
ARC_PROXY_PORT_SPACING = 10  # Space between slots
ARC_PROXY_MAX_SLOTS = 10  # Maximum concurrent proxies

# The engine's own subprocess timeout, distinct from anything a tool prints. A
# caller that needs to know the engine gave up compares against this exactly,
# since searching stderr for "timeout" also matches an ARM error naming a
# parameter such as `idleTimeoutInMinutes`.
ENGINE_TIMEOUT_SENTINEL = "Command timed out after {timeout}s"


def _allocate_arc_port_slot() -> int:
    """Allocate a unique port slot for Arc proxy.

    Returns:
        The api_server_port to use (internal port will be this - 1)

    Raises:
        RuntimeError: If no slots are available.
    """
    with _arc_port_lock:
        for slot in range(ARC_PROXY_MAX_SLOTS):
            if slot not in _allocated_arc_port_slots:
                _allocated_arc_port_slots.add(slot)
                port = ARC_PROXY_PORT_BASE + (slot * ARC_PROXY_PORT_SPACING)
                logger.debug(f"Allocated Arc proxy slot {slot} (port {port})")
                return port
        raise RuntimeError(
            f"No Arc proxy slot is free. At most {ARC_PROXY_MAX_SLOTS} proxies run "
            f"at once, so a manifest with a kubectl or wait step cannot deploy to "
            f"more than {ARC_PROXY_MAX_SLOTS} Sites at once. Lower `parallel:` "
            f"in the manifest, or pass `--parallel {ARC_PROXY_MAX_SLOTS}`."
        )


def _release_arc_port_slot(port: int) -> None:
    """Release an allocated Arc proxy port slot."""
    with _arc_port_lock:
        slot = (port - ARC_PROXY_PORT_BASE) // ARC_PROXY_PORT_SPACING
        _allocated_arc_port_slots.discard(slot)
        logger.debug(f"Released Arc proxy slot {slot} (port {port})")


def _compute_probe_phase_budget(total_budget: float) -> tuple[float, float]:
    """Split the total probe budget into per-phase deadlines (relative).

    Returns `(tcp_budget, total_budget)`, where the kubectl readiness phase
    runs until the total budget elapses. The TCP phase exits earlier to
    reserve `_ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S` for readiness, capped
    at half the total so a small user-supplied timeout still allocates
    time to both phases. The readiness phase therefore always has at least
    `min(total_budget / 2, _ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S)` seconds.

    Pure function so the split math can be unit-tested without timing.
    """
    readiness_budget = min(total_budget / 2.0, _ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S)
    return total_budget - readiness_budget, total_budget


_ARC_PROXY_RETAINED_LINES = 200


class _ProxyOutputDrainer:
    """Continuously read a subprocess's pipes so it cannot block writing to them.

    The Arc proxy runs for the whole life of the caller's `with` body. A proxy
    that fills the operating system's pipe buffer blocks on its next write and
    stops serving, which presents as a deploy that hangs rather than one that
    fails.

    `DEVNULL` would also stop the blocking, but the port-in-use retry matches on
    stderr, so that output is retained rather than discarded.
    """

    def __init__(
        self, process: subprocess.Popen, max_lines: int = _ARC_PROXY_RETAINED_LINES
    ) -> None:
        self._buffers: dict[str, "deque[str]"] = {}
        self._threads: list[threading.Thread] = []
        # Set as stderr is read, not derived from the retained tail. The tail
        # is bounded, so a proxy that keeps talking after the port error
        # evicts the line the retry depends on, and a retryable collision
        # would become a hard failure.
        self._port_in_use = False
        # Set from either stream, since on Windows the extension question that
        # identifies a missing connectedk8s extension is written to stdout.
        self._extension_missing = False

        streams = [(name, getattr(process, name, None)) for name in ("stdout", "stderr")]
        streams = [(name, stream) for name, stream in streams if stream is not None]
        for index, (name, stream) in enumerate(streams):
            # Both pipes are drained, since either one filling blocks the
            # proxy. Only stderr is retained, because the diagnostic is its
            # only reader, and an unbounded buffer would move the pipe's growth
            # into memory. A zero-length buffer still drains.
            buffer: "deque[str]" = deque(maxlen=max_lines if name == "stderr" else 0)
            self._buffers[name] = buffer
            thread = threading.Thread(
                target=self._drain,
                args=(stream, buffer, name == "stderr"),
                name=f"arc-proxy-{name}",
                daemon=True,
            )
            try:
                thread.start()
            except RuntimeError:
                # No reader owns this pipe or the next, so they close here. The
                # caller reports a failed start and stops the proxy.
                for _, unread in streams[index:]:
                    try:
                        unread.close()
                    except (OSError, ValueError):
                        pass
                raise
            self._threads.append(thread)

    def _drain(
        self, stream: TextIO, buffer: "deque[str]", watch_for_port: bool = False
    ) -> None:
        """Read until end of stream, keeping whatever the buffer retains."""
        try:
            for line in stream:
                buffer.append(line)
                if watch_for_port and _ARC_PROXY_PORT_IN_USE_PATTERN.search(line):
                    self._port_in_use = True
                if _ARC_PROXY_EXTENSION_MISSING_PATTERN.search(line):
                    self._extension_missing = True
        except UnicodeDecodeError:
            # Ordered above `ValueError`, which it subclasses, so this handler
            # is reachable at all. The Arc proxy's streams are opened with
            # `errors="replace"`, so this is the guard for a stream that is
            # not, rather than a case the current caller produces. Reported
            # rather than ending the drain silently, since the pipe stops being
            # read from here and the proxy can block on its next write.
            logger.debug("Arc proxy output could not be decoded, stopping this reader")
        except (OSError, ValueError):
            # Raised if the stream is closed while this read is in flight.
            # Treated as the end of the stream either way.
            pass
        finally:
            try:
                stream.close()
            except (OSError, ValueError):
                pass

    def join(self, timeout: float = 5.0) -> None:
        """Wait for the readers to reach end of stream, within one total budget.

        The budget is shared rather than one each, since per reader made a
        `join(2)` take four seconds.

        A reader can outlive the proxy, because `az connectedk8s proxy` runs a
        separate binary that can inherit the write end and hold it open, so end
        of stream is not guaranteed. Two ways of forcing this reader to stop
        were measured and rejected: closing the stream deadlocks against the
        lock the blocked read holds, and closing the descriptor hangs the
        interpreter. Terminating every process that holds the write end does
        work, which is what the caller's cleanup aims at. A reader that still
        survives is a daemon bounded by `max_lines`, so it cannot block exit or
        grow without limit.
        """
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))

    @property
    def port_in_use(self) -> bool:
        """Whether the proxy reported its port was taken.

        Two readings, because neither covers the other. The flag is set as each
        line is read, so it survives a chatty proxy evicting the line from the
        bounded tail. The tail is searched as well, since a message split
        across two writes never appears whole on any single line.
        """
        return self._port_in_use or bool(
            _ARC_PROXY_PORT_IN_USE_PATTERN.search(self.stderr)
        )

    @property
    def extension_missing(self) -> bool:
        """Whether Azure CLI reported the connectedk8s extension as missing."""
        return self._extension_missing or bool(
            _ARC_PROXY_EXTENSION_MISSING_PATTERN.search(self.stderr)
        )

    @property
    def stderr(self) -> str:
        """The retained tail of stderr, as one string."""
        return "".join(self._buffers.get("stderr", ()))


def _stopping(stop_requested: threading.Event | None) -> bool:
    return stop_requested is not None and stop_requested.is_set()


def _wait_or_stop(seconds: float, stop_requested: threading.Event | None) -> bool:
    # A wait computed from a deadline that has passed is negative. It waits no time.
    seconds = max(0.0, seconds)
    if stop_requested is None:
        time.sleep(seconds)
        return False
    return stop_requested.wait(seconds)


def _probe_arc_proxy_ready(
    proxy_process: subprocess.Popen,
    port: int,
    timeout_s: int | None = None,
    kubectl_path: str | None = None,
    kubeconfig_path: str | None = None,
    stop_requested: threading.Event | None = None,
    launcher_exited: Callable[[], bool] | None = None,
) -> bool:
    """Active readiness probe for the Arc proxy.

    Two phases. First, TCP bind detection: poll `127.0.0.1:port` until it
    accepts a connection. Second, kubectl readiness: poll
    `kubectl get --raw /version` until it succeeds. The kubectl phase
    proves connectivity through the tunnel and that the proxy-written
    kubeconfig context is usable. It does not exercise resource RBAC,
    so a positive signal means apply can reach the API server but a
    later 401 or 403 on a write call is still possible.

    The total budget is split so the kubectl phase always has at least
    `_ARC_PROXY_PROBE_READINESS_MIN_BUDGET_S` seconds (capped at half the
    total when the user-supplied timeout is small). A TCP bind that
    succeeds right before the overall deadline still gets a real chance
    to confirm the tunnel.

    Bails early if the proxy process exits so the caller can read stderr
    and retry on port-in-use. `launcher_exited` tells, without reaping the
    process, and defaults to `poll()`.

    Args:
        proxy_process: Running `az connectedk8s proxy` subprocess.
        port: Local port the proxy is bound to (`--port` argument).
        timeout_s: Upper bound for the probe in seconds.
            Defaults to the configured `SITEOPS_ARC_PROXY_WAIT`.
        kubectl_path: Path to the kubectl binary. When None, resolved via
            `shutil.which("kubectl")`. Pass an explicit path from the
            caller to avoid a second PATH lookup.
        kubeconfig_path: Path to the kubeconfig file the proxy writes
            (`--file` argument to `az connectedk8s proxy`). Passed to
            kubectl as `--kubeconfig=<path>` so the probe targets this
            specific proxy rather than the ambient `current-context`.
            None falls back to the default kubeconfig discovery.

    Returns:
        True if the proxy became responsive within the deadline.
        False if the deadline elapsed, or the proxy died, or kubectl was
        not available.
    """
    exited = launcher_exited or (lambda: proxy_process.poll() is not None)
    total_budget = timeout_s if timeout_s is not None else ARC_PROXY_STARTUP_WAIT.value()
    start = time.monotonic()
    tcp_budget, readiness_total = _compute_probe_phase_budget(total_budget)
    tcp_deadline = start + tcp_budget
    deadline = start + readiness_total

    # Phase 1: TCP bind detection.
    bound = False
    while time.monotonic() < tcp_deadline:
        if _stopping(stop_requested) or exited():
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                bound = True
                break
        except (ConnectionRefusedError, OSError):
            if _wait_or_stop(_ARC_PROXY_PROBE_TCP_INTERVAL_S, stop_requested):
                return False
    if not bound:
        logger.debug(f"Arc proxy TCP bind probe timed out on port {port}")
        return False

    # Phase 2: kubectl readiness. Mirrors the engine path the orchestrator
    # runs for `apply`, so a positive signal here means apply will reach
    # the API server through the tunnel.
    if kubectl_path is None:
        kubectl_path = shutil.which("kubectl")
    if kubectl_path is None:
        logger.error(
            "Arc proxy readiness probe cannot run: kubectl not found in "
            "PATH. Install kubectl from "
            "https://kubernetes.io/docs/tasks/tools/."
        )
        return False

    cmd = [kubectl_path]
    if kubeconfig_path is not None:
        cmd.append(f"--kubeconfig={kubeconfig_path}")
    cmd.extend(["get", "--raw=/version", "--request-timeout=5s"])

    last_observation = "no kubectl invocation yet"
    while time.monotonic() < deadline:
        if _stopping(stop_requested) or exited():
            return False
        # Clamp the subprocess timeout to the remaining budget so a single
        # hung kubectl call cannot overrun the readiness deadline by 10s.
        # Floor at 1s so the call always gets a real attempt.
        remaining = deadline - time.monotonic()
        run_timeout = max(1.0, min(10.0, remaining))
        try:
            result = subprocess.run(
                prepare_process_args(cmd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=run_timeout,
            )
        except subprocess.TimeoutExpired:
            last_observation = f"kubectl invocation timed out at {run_timeout:.1f}s"
            if _wait_or_stop(_ARC_PROXY_PROBE_READINESS_INTERVAL_S, stop_requested):
                return False
            continue
        if result.returncode == 0:
            return True
        stderr_text = (result.stderr or "").strip()
        stdout_text = (result.stdout or "").strip()
        detail = stderr_text or stdout_text or "(no output)"
        first_line = detail.splitlines()[0]
        last_observation = (
            f"argv={scrub_command_for_output(cmd)!r} exit={result.returncode} "
            f"detail={scrub_for_output(first_line)[:200]!r}"
        )
        if is_redaction_enabled():
            last_observation = f"kubectl exited with code {result.returncode}"
        if _wait_or_stop(_ARC_PROXY_PROBE_READINESS_INTERVAL_S, stop_requested):
            return False

    logger.error(
        f"Arc proxy kubectl readiness probe timed out on port {port}. "
        f"Last observation: {last_observation}"
    )
    return False


def _arc_proxy_port_open(port: int) -> bool:
    """Whether something accepts connections on the proxy's local port now."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _arc_proxy_timeout_message(port: int, *, bound: bool, wait: int) -> str:
    """Describe an Arc proxy that is still running but never became usable."""
    if bound:
        return (
            f"Arc proxy opened local port {port} but did not become responsive "
            f"within {wait}s. Check that the cluster is "
            "reachable and that the account signed in to Azure CLI can use "
            "cluster connect."
        )
    return (
        f"Arc proxy did not open local port {port} within "
        f"{wait}s. Check network access to Azure, that the "
        "cluster has cluster connect enabled, and that the account signed in "
        "to Azure CLI can reach it."
    )


# A stop that needed force, or whose end Site Ops cannot confirm, is an
# operator-visible warning. The text names the cluster only when output is
# not redacted, and never a kubeconfig path. It states only what Site Ops
# observed: whether its request reached the proxy, and whether it confirmed
# that the forced stop ended the proxy and its supervised tree.
def _warn_arc_proxy_stop_forced(cluster_name: str, *, asked: bool, ended: bool) -> None:
    """Report a launcher that exited only after Site Ops tried to end it.

    `asked` is whether the stop request reached it, and `ended` whether Site
    Ops confirmed that it ended the launcher and its supervised tree.
    """
    redacted = is_redaction_enabled()
    proxy = "an Arc proxy" if redacted else f"the Arc proxy for cluster '{cluster_name}'"
    launcher = "the `az connectedk8s proxy` process it started"

    def sentence(text: str) -> str:
        return text[:1].upper() + text[1:]

    remaining = "A process that the proxy started can still be running."
    if asked and ended:
        message = (
            f"{sentence(proxy)} did not stop when asked, so Site Ops ended it and "
            f"{process_supervision.TREE_SCOPE}."
        )
    elif asked:
        message = (
            f"{sentence(proxy)} did not stop when asked, and Site Ops could not end it. "
            f"{sentence(launcher)} has since exited. {remaining}"
        )
    elif ended:
        message = (
            f"Site Ops could not ask {proxy} to stop, so it ended it and {process_supervision.TREE_SCOPE}."
        )
    else:
        message = (
            f"Site Ops could not ask {proxy} to stop or end it. {sentence(launcher)} has since exited. "
            f"{remaining}"
        )
    warn(logger, ARC_PROXY_STOP_FORCED, message if redacted else scrub_for_output(message))


def _warn_arc_proxy_exit_unconfirmed(cluster_name: str) -> None:
    warn(
        logger, ARC_PROXY_EXIT_UNCONFIRMED,
        "Site Ops could not confirm that an Arc proxy exited. Stop any `az connectedk8s proxy` "
        "process it left running, and any process that one started." if is_redaction_enabled()
        else scrub_for_output(
            f"Site Ops could not confirm that the Arc proxy for cluster '{cluster_name}' exited. "
            "Stop any `az connectedk8s proxy` process it left running, and any process that one started."
        ),
    )


def _launcher_exited(process: subprocess.Popen, tree: process_supervision.ProcessTree) -> bool:
    # The tree does not reap the launcher, so its process group stays reserved for the stop.
    try:
        return tree.launcher_exited(process)
    except Exception:
        return False


def _stop_arc_proxy(
    process: subprocess.Popen, cluster_name: str, tree: process_supervision.ProcessTree,
) -> bool:
    """Ask a running proxy to stop, then end it and its supervised tree.

    The request goes to the proxy's process group through its tree:
    CTRL+BREAK on Windows and SIGTERM elsewhere, which the tree sends only
    while it can tell that the launcher's ID still names that group.
    Whatever the launcher does, its supervised tree is then stopped, so no
    process the proxy started keeps the local port or the cluster
    connection. A launcher that did not exit when asked is reported with
    what Site Ops observed, and a tree whose end Site Ops cannot confirm is
    reported as unconfirmed. Ordinary failures of these steps are handled
    here, so the caller's cleanup and the step's outcome survive them.
    Anything that still escapes, such as an interrupt, first ends the tree
    through its stop alone, since closing a POSIX tree does not end it, and
    then propagates. Returns whether Site Ops confirmed that the tree ended.
    """
    try:
        return _ask_then_stop_arc_proxy(process, cluster_name, tree)
    except BaseException:
        _force_stop_arc_proxy(process, cluster_name, tree)
        raise


def _ask_then_stop_arc_proxy(
    process: subprocess.Popen, cluster_name: str, tree: process_supervision.ProcessTree,
) -> bool:
    logger.debug("Terminating Arc proxy...")
    asked = True
    exited = _launcher_exited(process, tree)
    if not exited:
        try:
            # SIGTERM, or CTRL+BREAK on Windows, reaches every process in the proxy's group.
            asked = tree.ask_to_stop(process)
            if asked:
                tree.wait_for_launcher(process, 5)
                exited = True
        except subprocess.TimeoutExpired:
            pass
        except Exception as error:
            logger.debug("Arc proxy stop request failed." if is_redaction_enabled()
                         else f"Arc proxy stop request failed: {error}")
            asked = False
        if not asked:
            # Unasked, the launcher gets no wait, only a check that it exited.
            exited = _launcher_exited(process, tree)
    try:
        tree.stop(process)
    except Exception as error:
        ended = False
        logger.debug("Arc proxy termination failed." if is_redaction_enabled()
                     else f"Failed to end the Arc proxy: {error}")
    else:
        ended = True
    if exited:
        # A launcher that stopped on request needs a report only when a
        # process it started may remain.
        if not ended:
            _warn_arc_proxy_exit_unconfirmed(cluster_name)
        return ended
    if not _launcher_exited(process, tree):
        _warn_arc_proxy_exit_unconfirmed(cluster_name)
        return False
    _warn_arc_proxy_stop_forced(cluster_name, asked=asked, ended=ended)
    return ended


def _force_stop_arc_proxy(
    process: subprocess.Popen, cluster_name: str, tree: process_supervision.ProcessTree,
) -> None:
    """End a proxy through its tree alone, without asking it to stop.

    A stop that Site Ops cannot confirm is reported. An interrupt still propagates.
    """
    try:
        tree.stop(process)
    except Exception as error:
        logger.debug("Arc proxy termination failed." if is_redaction_enabled()
                     else f"Failed to end the Arc proxy: {error}")
        _warn_arc_proxy_exit_unconfirmed(cluster_name)


def _end_unstarted_arc_proxy(
    process: subprocess.Popen, cluster_name: str, tree: process_supervision.ProcessTree,
) -> None:
    """End a proxy launcher that may never have run, through its tree alone, and close its pipes."""
    try:
        _force_stop_arc_proxy(process, cluster_name, tree)
    finally:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class UnconfirmedCompletion(str, Enum):
    """Why a provider's final outcome could not be established."""

    SUBMIT_UNCLASSIFIED = "submit-unclassified"
    NEVER_VISIBLE = "never-visible"
    OBSERVATION_LOST = "observation-lost"
    DEADLINE_EXCEEDED = "deadline-exceeded"
    APPLY_INCOMPLETE = "apply-incomplete"
    STOPPED_OBSERVING = "stopped-observing"


def _validate_completion(
    success: bool,
    unconfirmed: UnconfirmedCompletion | None,
    stopped_before_start: bool,
) -> None:
    if type(success) is not bool or type(stopped_before_start) is not bool:
        raise TypeError("Execution result flags must be booleans.")
    if unconfirmed is not None and not isinstance(unconfirmed, UnconfirmedCompletion):
        raise TypeError("Unconfirmed completion requires a typed reason.")
    if success and (unconfirmed is not None or stopped_before_start):
        raise ValueError("Observed success cannot be unconfirmed or unstarted.")
    if stopped_before_start and unconfirmed is not None:
        raise ValueError("Work stopped before starting cannot have an unconfirmed effect.")


@dataclass
class DeploymentResult:
    """Result of a Bicep/ARM deployment operation.

    Attributes:
        success: Whether the deployment succeeded
        step_name: Name of the step that was executed
        site_name: Name of the site deployed to
        deployment_name: Azure deployment name
        outputs: Deployment outputs (from Bicep/ARM)
        error: Error message if deployment failed
    """

    success: bool
    step_name: str
    site_name: str
    deployment_name: str
    outputs: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    unconfirmed: UnconfirmedCompletion | None = None
    stopped_before_start: bool = False
    failure: ProviderFailure | None = None

    def __post_init__(self) -> None:
        _validate_completion(self.success, self.unconfirmed, self.stopped_before_start)


@dataclass
class KubectlResult:
    """Result of a kubectl operation.

    Attributes:
        success: Whether the operation succeeded
        step_name: Name of the step that was executed
        site_name: Name of the site
        error: Error message if operation failed
    """

    success: bool
    step_name: str
    site_name: str
    error: str | None = None
    unconfirmed: UnconfirmedCompletion | None = None
    stopped_before_start: bool = False
    failure: ProviderFailure | None = None

    def __post_init__(self) -> None:
        _validate_completion(self.success, self.unconfirmed, self.stopped_before_start)


@dataclass
class WaitResult:
    """Result of a wait step.

    A wait step is a gate. It produces no outputs. `error` carries the full
    diagnostic (last observed value, last underlying error, poll count, elapsed)
    when the wait fails or times out.

    Attributes:
        success: Whether the wait condition was satisfied.
        step_name: Name of the step that was executed.
        site_name: Name of the site.
        error: Diagnostic message if the wait failed or timed out.
    """

    success: bool
    step_name: str
    site_name: str
    error: str | None = None
    unconfirmed: UnconfirmedCompletion | None = None
    stopped_before_start: bool = False
    failure: ProviderFailure | None = None

    def __post_init__(self) -> None:
        _validate_completion(self.success, self.unconfirmed, self.stopped_before_start)


class AzureCliExtensionStatus(str, Enum):
    """Local presence of one Azure CLI extension."""

    INSTALLED = "installed"
    MISSING = "missing"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AzureCliExtensionProbe:
    """Result of a local Azure CLI extension check."""

    status: AzureCliExtensionStatus
    version: str | None = None


def _run_local_az(
    az_path: str | Path, args: list[str], timeout: float
) -> subprocess.CompletedProcess[str] | None:
    """Run one local `az` query with empty stdin, or return None if it cannot finish."""
    try:
        return process_supervision.run_text(
            [str(az_path), *args], timeout=timeout, env=azure_cli_environment(), tool="Azure CLI",
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _json_field(stdout: str | None, name: str) -> str | None:
    try:
        document = json.loads(stdout or "")
    except json.JSONDecodeError:
        return None
    value = document.get(name) if isinstance(document, dict) else None
    return value.strip() if isinstance(value, str) and value.strip() else None


def _azure_cli_installs_extensions_without_prompt(
    az_path: str | Path, timeout: float
) -> bool | None:
    """Read `extension.use_dynamic_install`, which the environment can also set.

    With `yes_without_prompt`, set in Azure CLI's configuration or through
    `AZURE_EXTENSION_USE_DYNAMIC_INSTALL`, az installs a missing extension on
    first use. None means the setting could not be read.
    """
    result = _run_local_az(
        az_path,
        [
            "config",
            "get",
            "extension.use_dynamic_install",
            "--output",
            "json",
            "--only-show-errors",
        ],
        timeout,
    )
    if result is None:
        return None
    if result.returncode != 0:
        return False if "is not set" in (result.stderr or "") else None
    value = _json_field(result.stdout, "value")
    return value is not None and value.lower() == "yes_without_prompt"


def probe_azure_cli_extension(
    az_path: str | Path,
    name: str = CONNECTEDK8S_EXTENSION,
    *,
    timeout: float = AZURE_CLI_EXTENSION_PROBE_TIMEOUT_SECONDS,
) -> AzureCliExtensionProbe:
    """Report whether an Azure CLI extension is available, without contacting Azure.

    `MISSING` means Azure CLI said the extension is not installed and is not
    configured to install it without a prompt. A timeout, a launch failure or
    any other error is `UNKNOWN`, so an inconclusive probe never blocks a plan
    by itself. Stdin is empty, so az cannot wait on a prompt.
    """
    result = _run_local_az(
        az_path,
        ["extension", "show", "--name", name, "--output", "json", "--only-show-errors"],
        timeout,
    )
    if result is None:
        return AzureCliExtensionProbe(AzureCliExtensionStatus.UNKNOWN)
    if result.returncode == 0:
        return AzureCliExtensionProbe(
            AzureCliExtensionStatus.INSTALLED, _json_field(result.stdout, "version")
        )
    if not _AZ_EXTENSION_NOT_INSTALLED_PATTERN.search(result.stderr or ""):
        return AzureCliExtensionProbe(AzureCliExtensionStatus.UNKNOWN)
    if _azure_cli_installs_extensions_without_prompt(az_path, timeout) is False:
        return AzureCliExtensionProbe(AzureCliExtensionStatus.MISSING)
    return AzureCliExtensionProbe(AzureCliExtensionStatus.UNKNOWN)


class AzCliExecutor:
    """Executes Azure CLI deployments and kubectl operations.

    Handles:
    - Resource group and subscription-scoped ARM/Bicep deployments
    - kubectl apply via Arc-connected cluster proxy

    Transient files (ARM parameter files, per-proxy kubeconfigs) are written to
    a private directory this executor allocates under the engine temp root, not
    into the workspace. The workspace holds authored deployment inputs and is
    read-only to the engine. Call `close()` to release that directory.

    Attributes:
        workspace: Path to the Site Ops workspace directory
        dry_run: If True, commands are logged but not executed
    """

    def __init__(
        self,
        workspace: Path,
        dry_run: bool = False,
        *,
        runtime_paths: RuntimePaths | None = None,
    ):
        """Construct an executor.

        Args:
            workspace: Workspace directory. Read-only to the executor.
            dry_run: Log commands instead of running them.
            runtime_paths: Internal seam for injecting engine-owned roots.
                When omitted the roots are resolved from the environment on
                first scratch allocation, so constructing an executor neither
                reads a misconfigured variable nor creates a directory.
        """
        self.workspace = workspace
        self.dry_run = dry_run
        self._runtime_paths = runtime_paths
        self._runtime_paths_lock = threading.Lock()
        self._scratch_dir: Path | None = None
        self._scratch_lock = threading.Lock()
        self._az_path: str | None = None
        self._kubectl_path: str | None = None
        self._tool_paths_bound = False

    def bind_tool_paths(
        self,
        *,
        azure_cli: Path | None = None,
        kubectl: Path | None = None,
    ) -> None:
        """Use the local executables resolved during plan preflight."""
        self._az_path = (
            str(Path(azure_cli).resolve())
            if azure_cli is not None
            else None
        )
        self._kubectl_path = (
            str(Path(kubectl).resolve())
            if kubectl is not None
            else None
        )
        self._tool_paths_bound = True

    @property
    def az_path(self) -> str | None:
        """Find and cache the az CLI executable path."""
        if self._az_path is None and not self._tool_paths_bound:
            self._az_path = shutil.which("az")
        return self._az_path

    @property
    def kubectl_path(self) -> str | None:
        """Find and cache the kubectl executable path."""
        if self._kubectl_path is None and not self._tool_paths_bound:
            self._kubectl_path = shutil.which("kubectl")
        return self._kubectl_path

    @property
    def runtime_paths(self) -> RuntimePaths:
        """Engine-owned roots, resolved from the environment on first use.

        Resolution is deferred so that describing, validating, or planning a
        deployment never depends on the environment being configured, and an
        unusable `SITEOPS_TEMP_DIR` fails at the point something is actually
        allocated rather than at construction.
        """
        if self._runtime_paths is None:
            with self._runtime_paths_lock:
                if self._runtime_paths is None:
                    self._runtime_paths = RuntimePaths.resolve()
        return self._runtime_paths

    @property
    def tmp_dir(self) -> Path:
        """Private scratch directory owned by this executor.

        Allocated on first use under the engine temp root, unique per
        executor, and owner-only from creation. Nothing is created until a
        transient file is actually needed, so a dry run, a describe, or a
        deployment with no parameters allocates nothing.

        After `close()` the next access allocates a fresh directory, so an
        executor that is reused across invocations keeps working.
        """
        scratch = self._scratch_dir
        if scratch is not None:
            return scratch

        # Resolved outside the scratch lock: the two locks are never held at
        # the same time, and resolution touches no file system state.
        temp_root = self.runtime_paths.temp_root
        with self._scratch_lock:
            if self._scratch_dir is None:
                self._scratch_dir = create_private_directory(
                    temp_root, prefix="siteops-run-"
                )
                logger.debug(
                    "Allocated engine scratch %s",
                    bounded_runtime_path(self._scratch_dir),
                )
            return self._scratch_dir

    def close(self) -> None:
        """Release the scratch directory this executor created.

        Removes only what this executor allocated. The temp root itself, and
        anything an operator put there, is left alone. Safe to call more than
        once and safe to call on an executor that never allocated anything.

        A cleanup failure is reported rather than swallowed, and never raised:
        `close()` runs in a `finally` around real work, so raising here would
        replace the deployment's own error with a cleanup error.
        """
        with self._scratch_lock:
            scratch = self._scratch_dir
            self._scratch_dir = None

        if scratch is None:
            return

        try:
            shutil.rmtree(scratch)
        except FileNotFoundError:
            return
        except OSError as error:
            warn(
                logger, CLEANUP_INCOMPLETE,
                "Failed to remove engine scratch directory %s: %s",
                cleanup_location(scratch),
                describe_os_error(error),
            )

    def _run_az(
        self,
        args: list[str],
        timeout: int = DEFAULT_AZ_TIMEOUT_SECONDS,
        site_name: str = "",
    ) -> ToolCallResult:
        """Run an Azure CLI command.

        Args:
            args: Command arguments (without 'az' prefix)
            timeout: Command timeout in seconds (default: 60 minutes)

        Returns:
            Private command output and typed failure evidence.
        """
        if not self.az_path:
            return ToolCallResult(False, stderr=_AZURE_CLI_NOT_FOUND, diagnostic=ProviderFailure("tool-unavailable"))

        cmd = [self.az_path] + args
        # Rendered from the vector rather than scrubbed after joining, so a
        # value containing a space is replaced whole. Display only. Both lines
        # below carry the subscription and resource group the command targets.
        # This low-level dry-run path remains for compatibility tests. The CLI
        # uses executable planning for `deploy --dry-run`.
        cmd_display = "Azure CLI command" if is_redaction_enabled() else scrub_command_for_output(cmd)
        cmd_display = scrub_site_for_output(cmd_display, site_name) or ""

        if self.dry_run:
            logger.info(f"[DRY-RUN] {cmd_display}")
            return ToolCallResult(True, "{}")

        logger.debug(f"Executing: {cmd_display}")

        try:
            # The whole Azure CLI process tree stops at the timeout, an output
            # limit or an interrupt before this returns. Output is UTF-8, and a
            # byte the locale cannot represent becomes U+FFFD rather than an
            # error. Empty stdin makes an `az` question fail at once rather
            # than wait for an answer nobody can see. A Windows password
            # prompt reads the console directly and is the exception.
            result = process_supervision.run_text(
                cmd, timeout=timeout, env=azure_cli_environment(), tool="Azure CLI",
            )
            stdout, stderr = result.stdout or "", result.stderr or ""
            return ToolCallResult(result.returncode == 0, stdout, stderr,
                                  None if result.returncode == 0 else _cli_failure(stdout, stderr))
        except subprocess.TimeoutExpired:
            return ToolCallResult(False, stderr=ENGINE_TIMEOUT_SENTINEL.format(timeout=timeout),
                                  diagnostic=ProviderFailure("timeout"))
        except (process_supervision.OutputLimitError, process_supervision.ProcessSupervisionError) as e:
            # Azure CLI may have sent its request, so the outcome is unknown.
            return ToolCallResult(False, stderr=str(e), diagnostic=OTHER_FAILURE)
        except OSError as e:
            return ToolCallResult(False, stderr=f"Failed to execute az command: {e}",
                                  diagnostic=ProviderFailure("tool-unavailable"))

    def _run_kubectl(
        self,
        args: list[str],
        timeout: int = DEFAULT_KUBECTL_TIMEOUT_SECONDS,
        kubeconfig: str | None = None,
    ) -> ToolCallResult:
        """Run a kubectl command.

        Args:
            args: Command arguments (without 'kubectl' prefix)
            timeout: Command timeout in seconds (default: 10 minutes)
            kubeconfig: When set, pass `--kubeconfig=<value>` to kubectl so
                the call targets a specific kubeconfig file rather than
                the ambient `current-context`. Used by `_arc_proxy` to
                pin kubectl to the per-proxy kubeconfig.

        Returns:
            Private command output and typed failure evidence.
        """
        if not self.kubectl_path:
            return ToolCallResult(False, stderr="kubectl not found in PATH. Install from https://kubernetes.io/docs/tasks/tools/",
                                  diagnostic=ProviderFailure("tool-unavailable"))

        cmd = [self.kubectl_path]
        if kubeconfig is not None:
            cmd.append(f"--kubeconfig={kubeconfig}")
        cmd.extend(args)
        cmd_display = "kubectl command" if is_redaction_enabled() else scrub_command_for_output(cmd)

        if self.dry_run:
            logger.info(f"[DRY-RUN] {cmd_display}")
            return ToolCallResult(True)

        logger.debug(f"Executing: {cmd_display}")

        try:
            # Empty stdin: kubectl never waits on input, such as an exec
            # credential prompt, that nobody can answer.
            result = subprocess.run(
                prepare_process_args(cmd),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=timeout,
            )
            return ToolCallResult(result.returncode == 0, result.stdout or "", result.stderr or "",
                                  None if result.returncode == 0 else OTHER_FAILURE)
        except subprocess.TimeoutExpired:
            return ToolCallResult(False, stderr=ENGINE_TIMEOUT_SENTINEL.format(timeout=timeout),
                                  diagnostic=ProviderFailure("timeout"))
        except OSError as e:
            return ToolCallResult(False, stderr=f"Failed to execute kubectl command: {e}",
                                  diagnostic=ProviderFailure("tool-unavailable"))

    @contextmanager
    def _arc_proxy(
        self,
        cluster_name: str,
        resource_group: str,
        subscription: str,
        *,
        stop_requested: threading.Event | None = None,
    ) -> Generator[ProxySession, None, None]:
        """Context manager for Arc-connected cluster proxy.

        Starts `az connectedk8s proxy` in the background, waits for it to
        establish, and ensures cleanup on exit (even on exceptions).

        Allocates a per-proxy kubeconfig file (`--file` argument to az) and
        a unique local port so parallel deploys targeting different Arc
        clusters do not race the ambient `~/.kube/config` current-context.

        Args:
            cluster_name: Name of the Arc-connected cluster
            resource_group: Resource group containing the cluster
            subscription: Azure subscription ID

        Yields:
            A session with the per-proxy kubeconfig path on success, or typed
            failure evidence when startup fails. Pass the path to
            `_run_kubectl(..., kubeconfig=<path>)` so the call targets
            this proxy rather than the ambient context.

        Example:
            with self._arc_proxy("my-cluster", "my-rg", "sub-id") as session:
                if session.kubeconfig is not None:
                    self._run_kubectl(["apply", "-f", "config.yaml"], kubeconfig=session.kubeconfig)
        """
        if _stopping(stop_requested):
            yield ProxySession()
            return
        if self.dry_run:
            logger.info(
                "Previewing an Arc proxy session." if is_redaction_enabled() else
                scrub_for_output(
                    f"[DRY-RUN] az connectedk8s proxy -n {cluster_name} "
                    f"-g {resource_group} --subscription {subscription}"
                )
            )
            yield ProxySession("dry-run-kubeconfig")
            return

        if not self.az_path:
            logger.error(f"{_AZURE_CLI_NOT_FOUND} The Arc proxy cannot start without it.")
            yield ProxySession(diagnostic=ProviderFailure("tool-unavailable"), error=_AZURE_CLI_NOT_FOUND)
            return

        try:
            startup_wait = ARC_PROXY_STARTUP_WAIT.value()
            attempts = ARC_PROXY_MAX_PORT_RETRIES.value()
        except ExecutionSettingError as error:
            # Fixed text without values, so every destination can show it.
            # Nothing has started yet.
            logger.error(str(error))
            yield ProxySession(diagnostic=OTHER_FAILURE, error=str(error))
            return

        proxy_process: subprocess.Popen | None = None
        proxy_tree: process_supervision.ProcessTree | None = None
        drainer: _ProxyOutputDrainer | None = None
        allocated_port: int | None = None
        # A slot stays held until the attempt sequence ends, so a retry cannot
        # be handed back the port that just failed.
        held_ports: list[int] = []
        started = False
        failure = OTHER_FAILURE
        detail = "Failed to establish Arc proxy connection"
        # Per-proxy kubeconfig so parallel proxies do not race the
        # ambient current-context in `~/.kube/config`. Created in this
        # executor's private scratch under the engine temp root, with an
        # atomic, unique, owner-only name. The fd is closed immediately.
        # az populates the file when the proxy starts.
        try:
            kubeconfig_fd, kubeconfig_file = create_private_file(
                self.tmp_dir, prefix="arc-proxy-", suffix=".kubeconfig"
            )
        except (RuntimePathError, OSError) as error:
            # Same contract as any other startup failure: report and yield
            # None so the caller returns a step failure.
            detail = (
                "Failed to allocate a private kubeconfig for the Arc proxy: "
                f"{describe_os_error(error) if isinstance(error, OSError) else error}"
            )
            logger.error(_provider_error_text(detail))
            yield ProxySession(diagnostic=OTHER_FAILURE, error=detail)
            return
        os.close(kubeconfig_fd)
        # az, kubectl, and the yielded value all take the path as text.
        kubeconfig_path = str(kubeconfig_file)

        try:
            for attempt in range(attempts):
                if _stopping(stop_requested):
                    break
                # Allocate a unique port slot for this proxy instance
                allocated_port = _allocate_arc_port_slot()
                held_ports.append(allocated_port)

                cmd = [
                    self.az_path,
                    "connectedk8s",
                    "proxy",
                    "-n",
                    cluster_name,
                    "-g",
                    resource_group,
                    "--subscription",
                    subscription,
                    "--port",
                    str(allocated_port),
                    "--file",
                    kubeconfig_path,
                ]

                logger.debug("Starting Arc proxy." if is_redaction_enabled()
                             else f"Starting Arc proxy: {scrub_command_for_output(cmd)}")

                # Empty stdin: without it, a missing connectedk8s extension
                # makes az ask to install it and wait for an answer that never
                # comes, until the readiness deadline expires. The proxy and
                # every process it starts form one supervised tree, so cleanup
                # can ask the tree to stop and then end all of it: a job in a
                # new process group on Windows, which can receive
                # CTRL_BREAK_EVENT, and a new session on other platforms.
                # `start_new_session` runs setsid in the child without the
                # Python callback that `preexec_fn` runs between fork and exec,
                # which is unsafe while Sites run on threads.
                proxy_tree = process_supervision.process_tree()
                launched = False
                try:
                    if process_supervision.stopping():
                        # A termination began after the tree was admitted, so the
                        # proxy does not start.
                        raise process_supervision.ProcessSupervisionError(
                            "Site Ops is stopping, so it did not start the Arc proxy."
                        )
                    proxy_process = subprocess.Popen(
                        prepare_process_args(cmd),
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        env=azure_cli_environment(),
                        **proxy_tree.popen_options(),
                    )
                    resumed = False
                    try:
                        proxy_tree.assign_and_resume(proxy_process)
                        resumed = True
                    finally:
                        if not resumed:
                            # The launcher may never have run, so ending its tree is its
                            # whole stop, without the request a running proxy gets.
                            launcher, proxy_process = proxy_process, None
                            _end_unstarted_arc_proxy(launcher, cluster_name, proxy_tree)
                    launched = True
                finally:
                    if not launched:
                        # Whatever stopped the start, the tree leaves before the
                        # failure is yielded, so a termination does not wait for
                        # this start while the caller's body runs.
                        unstarted, proxy_tree = proxy_tree, None
                        unstarted.close()

                # Drain from the moment the process exists, so it can never
                # block on a full pipe.
                drainer = _ProxyOutputDrainer(proxy_process)

                # Active readiness probe. Bails early if the proxy process dies.
                logger.debug(
                    f"Probing Arc proxy readiness on port {allocated_port} "
                    f"(deadline {startup_wait}s)..."
                )
                ready = _probe_arc_proxy_ready(
                    proxy_process,
                    allocated_port,
                    timeout_s=startup_wait,
                    kubectl_path=self.kubectl_path,
                    kubeconfig_path=kubeconfig_path,
                    stop_requested=stop_requested,
                    launcher_exited=lambda: _launcher_exited(proxy_process, proxy_tree),
                )
                if ready:
                    started = True
                    break  # proxy responsive

                if _stopping(stop_requested):
                    break

                # Probe did not become ready. Determine cause.
                if not _launcher_exited(proxy_process, proxy_tree):
                    failure = ProviderFailure("timeout")
                    # The proxy is still running, so its port was not taken
                    # and it is not retried. Whether the port opened tells
                    # the operator which half of the startup stalled.
                    detail = _arc_proxy_timeout_message(
                        allocated_port,
                        bound=_arc_proxy_port_open(allocated_port),
                        wait=startup_wait,
                    )
                    logger.error(detail)
                    try:
                        if proxy_tree.ask_to_stop(proxy_process):
                            proxy_tree.wait_for_launcher(proxy_process, 5)
                    except (subprocess.TimeoutExpired, ProcessLookupError, OSError):
                        # Best-effort terminate. Finally block handles full cleanup.
                        pass
                    break

                # The process has already exited here, so the readers are at end
                # of stream or about to be. Read what the drainer collected
                # rather than calling `communicate()`, which would contend with
                # them. The retry decision comes from a flag set as the line was
                # read, since the retained tail is bounded and a chatty proxy
                # can push the port error out of it.
                drainer.join(timeout=5)
                stderr = drainer.stderr
                is_port_in_use = drainer.port_in_use
                is_last_attempt = attempt == attempts - 1

                if is_port_in_use and not is_last_attempt:
                    logger.warning(
                        f"Arc proxy port {allocated_port} (internal {allocated_port - 1}) "
                        f"in use, retrying with next slot "
                        f"(attempt {attempt + 1}/{attempts})"
                    )
                    # The launcher has exited. Anything it started ends with its
                    # tree, through the same cleanup and warnings as the last attempt.
                    try:
                        ended = _stop_arc_proxy(proxy_process, cluster_name, proxy_tree)
                    finally:
                        # Even after an interrupt, so the final cleanup does not stop it again.
                        proxy_tree.close()
                        proxy_process = proxy_tree = None
                    allocated_port = None
                    drainer = None
                    if not ended:
                        # A process from that attempt may still use the kubeconfig.
                        detail = (
                            "Arc proxy did not start. Site Ops could not confirm that the attempt on a "
                            "port in use stopped, so it did not retry with the same kubeconfig."
                        )
                        logger.error(detail)
                        break
                    continue

                # Not retryable: surface stderr and bail.
                if drainer.extension_missing:
                    failure = ProviderFailure("tool-unavailable")
                    guidance = (
                        "Arc proxy needs the Azure CLI connectedk8s extension. "
                        f"Run `{CONNECTEDK8S_INSTALL_COMMAND}`, then retry."
                    )
                    detail = f"{guidance} Azure CLI reported: {stderr}"
                    logger.error(guidance if is_redaction_enabled() else scrub_for_output(detail))
                    break
                detail = f"Arc proxy exited unexpectedly: {stderr}"
                logger.error(_provider_error_text(detail))
                break

        except Exception as e:
            failure = ProviderFailure("tool-unavailable") if isinstance(e, OSError) else OTHER_FAILURE
            detail = f"Failed to start Arc proxy: {e}"
            logger.error(_provider_error_text(detail, failure))
            yield ProxySession(diagnostic=failure, error=detail)

        else:
            # Every yield sits outside the handler above. Inside the `try` it
            # caught whatever the caller's `with` body raised, reported it as a
            # startup failure, and destroyed the original exception. `finally`
            # still runs, so cleanup is unchanged.
            if started:
                logger.debug("Arc proxy established successfully")
                yield ProxySession(kubeconfig_path)
            else:
                yield ProxySession(diagnostic=failure, error=detail)

        finally:
            try:
                try:
                    if proxy_process is not None:
                        _stop_arc_proxy(proxy_process, cluster_name, proxy_tree)
                finally:
                    if proxy_tree is not None:
                        proxy_tree.close()
            finally:
                # Each cleanup stage runs even when an earlier one raises,
                # including an interrupt, which still propagates afterwards.
                try:
                    # Join briefly to retire the readers. Once the tree has
                    # stopped the pipes reach end of stream, but a descendant
                    # that a failed stop left running can still hold a write
                    # end, so this is best effort. They are daemons bounded by
                    # their buffers, so one that survives cannot block exit or
                    # grow without limit.
                    if drainer is not None:
                        drainer.join(timeout=2)
                finally:
                    try:
                        # Release every slot this call took, including those a
                        # retry left held.
                        for port in held_ports:
                            _release_arc_port_slot(port)
                    finally:
                        # Best-effort remove the per-proxy kubeconfig. The file
                        # may already be gone (test teardown, manual cleanup),
                        # so swallow FileNotFoundError. Other errors are logged
                        # at debug because the file is inside this executor's
                        # private scratch, so `close()` sweeps whatever survives.
                        try:
                            os.unlink(kubeconfig_path)
                        except FileNotFoundError:
                            pass
                        except OSError as e:
                            logger.debug(
                                "Failed to remove per-proxy kubeconfig "
                                f"{bounded_runtime_path(kubeconfig_path)}: {describe_os_error(e)}"
                            )

    def _write_params_file(self, parameters: dict[str, Any], step_name: str, site_name: str) -> Path:
        """Write parameters to a private temp file in ARM parameter format.

        The file is created in this executor's scratch directory with
        `mkstemp`, which allocates a unique name atomically and creates the
        file 0o600 so the resolved parameters (which can include secrets, e.g.
        an SP password) are never briefly readable by another account. POSIX
        mode is advisory on Windows, where access is ACL-based.

        The name is engine-generated. Neither the site nor the step name goes
        into a path, so authored text can never traverse or collide. The
        correlation lives in the debug record instead, and in the deployment
        the file is passed to.

        Args:
            parameters: Parameter key-value pairs
            step_name: Step name (for correlation)
            site_name: Site name (for correlation)

        Returns:
            Path to the created parameter file
        """
        arm_params = {
            "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
            "contentVersion": "1.0.0.0",
            "parameters": {k: {"value": v} for k, v in parameters.items()},
        }

        descriptor, params_path = create_private_file(
            self.tmp_dir, prefix="params-", suffix=".json"
        )
        try:
            handle = os.fdopen(descriptor, "w", encoding="utf-8")
        except BaseException:
            # The descriptor is still ours only until fdopen adopts it.
            os.close(descriptor)
            self._discard_scratch_file(params_path)
            raise

        try:
            with handle:
                json.dump(arm_params, handle, indent=2)
        except BaseException:
            # A parameter value that will not serialize, a full disk, or a
            # cancellation must not leave a half-written secret behind.
            self._discard_scratch_file(params_path)
            raise

        logger.debug(
            "Wrote deployment parameters." if is_redaction_enabled() else
            scrub_site_for_output(
                f"Wrote deployment parameters for step '{step_name}' "
                f"to {bounded_runtime_path(params_path)}",
                site_name,
            )
        )
        return params_path

    def _discard_scratch_file(self, path: Path) -> None:
        """Remove one engine-owned transient file, reporting a real failure."""
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            warn(
                logger, CLEANUP_INCOMPLETE,
                "Failed to remove engine scratch file %s: %s",
                cleanup_location(path, parent_is_engine_owned=True),
                describe_os_error(error),
            )

    def _deploy(
        self,
        create_args: list[str],
        show_args: list[str],
        ops_args: list[str],
        parameters: dict[str, Any],
        deployment_name: str,
        step_name: str,
        site_name: str,
        stop_requested: threading.Event | None = None,
    ) -> DeploymentResult:
        """Submit an Azure deployment asynchronously and poll it to a terminal state.

        The deployment is submitted with `--no-wait` and then observed with short
        `az deployment ... show` calls. This keeps every `az` process well under the OIDC
        federated-assertion lifetime, so a long deployment cannot fail on a stale
        in-memory assertion (AADSTS700024) the way a single blocking `create` does.

        Args:
            create_args: Base `az deployment ... create` arguments (without `--no-wait`).
            show_args: Matching `az deployment ... show` arguments for polling.
            ops_args: Matching `az deployment operation ... list` arguments for failure detail.
            parameters: Parameters to pass to the deployment.
            deployment_name: Name for the Azure deployment.
            step_name: Site Ops step name.
            site_name: Site Ops site name.

        Returns:
            DeploymentResult with success status and outputs.
        """
        if _stopping(stop_requested):
            return DeploymentResult(
                False, step_name, site_name, deployment_name,
                stopped_before_start=True,
            )
        if not self.dry_run and not self.az_path:
            return DeploymentResult(
                success=False,
                step_name=step_name,
                site_name=site_name,
                deployment_name=deployment_name,
                error=_AZURE_CLI_NOT_FOUND,
                failure=ProviderFailure("tool-unavailable"),
            )

        if parameters:
            try:
                params_path = self._write_params_file(parameters, step_name, site_name)
            except (RuntimePathError, OSError) as error:
                # A misconfigured temp root or an unwritable one is a step
                # failure with a clear cause, not a traceback out of the
                # engine. Nothing was submitted.
                return DeploymentResult(
                    success=False,
                    step_name=step_name,
                    site_name=site_name,
                    deployment_name=deployment_name,
                    error=(
                        "Deployment parameters could not be staged: "
                        f"{describe_os_error(error) if isinstance(error, OSError) else error}"
                    ),
                )
            create_args = create_args + ["--parameters", f"@{params_path}"]

        try:
            # Submit without blocking. A single long blocking `create` would re-use a
            # stale in-memory OIDC assertion across the token-refresh boundary. Do NOT
            # replace the show poll below with `az deployment ... wait`: that is itself a
            # single long-lived process and reintroduces the same failure.
            # --no-prompt makes a missing parameter an error instead of a console prompt.
            submit_args = create_args + ["--no-wait", "--no-prompt"]

            if self.dry_run:
                # Log the intended submit. Never submit or poll in dry-run.
                self._run_az(submit_args, site_name=site_name)
                return DeploymentResult(
                    success=True,
                    step_name=step_name,
                    site_name=site_name,
                    deployment_name=deployment_name,
                )

            # One deadline bounds every observation of this deployment, through
            # submission retries and polling alike.
            deadline = time.monotonic() + DEFAULT_AZ_TIMEOUT_SECONDS
            proceed, early_result = self._submit_deployment(
                submit_args, deployment_name, step_name, site_name, stop_requested,
                show_args=show_args, deadline=deadline,
            )
            # ARM holds the parameters inline in the submit PUT now, and the
            # poll uses `show` (no params file), so delete it here rather than
            # holding it for the full poll deadline. The finally is a backstop.
            if parameters:
                self._discard_scratch_file(params_path)
            if not proceed:
                if not isinstance(early_result, DeploymentResult):
                    raise RuntimeError("Submission stopped without a result.")
                return early_result

            return self._poll_deployment(
                show_args, ops_args, deployment_name, step_name, site_name, stop_requested,
                deadline=deadline,
                observed=early_result if isinstance(early_result, ToolCallResult) else None,
            )
        finally:
            # Clean up the per-deploy params file. ARM has the parameters inline in the
            # submit PUT by the time we poll, so `show` never needs the file. Runs on a
            # failure, a timeout, and a cancellation. Best-effort: report a cleanup
            # error rather than masking the deploy result with it.
            if parameters:
                self._discard_scratch_file(params_path)

    def _submit_deployment(
        self,
        submit_args: list[str],
        deployment_name: str,
        step_name: str,
        site_name: str,
        stop_requested: threading.Event | None = None,
        *,
        show_args: list[str] | None = None,
        deadline: float | None = None,
    ) -> tuple[bool, DeploymentResult | ToolCallResult | None]:
        """Submit the deployment with `--no-wait`, retrying only once Azure confirms it absent.

        A `--no-wait` submit makes a synchronous ARM PUT and returns once the request is
        accepted. Bad template or parameter errors surface here and fail fast. A transient
        failure may have reached ARM, so the deployment is observed by name first. It is
        polled once Azure shows it, and submitted again only when every observation
        through the not-found grace reports it missing. Any other observation leaves the
        outcome unknown, and it is reported as unknown without another submission. A
        submit timeout, or a transient failure on the last attempt, falls through to
        polling, where the same grace decides.

        Args:
            submit_args: Full `az deployment ... create ... --no-wait` arguments.
            deployment_name: Name for the Azure deployment.
            step_name: Site Ops step name.
            site_name: Site Ops site name.
            show_args: Matching `az deployment ... show` arguments. Without them a
                transient failure is reported as unknown.
            deadline: Monotonic time that bounds every observation, shared with polling.
                Defaults to the poll budget from the first observation.

        Returns:
            A tuple `(proceed_to_poll, early_result)`. When `proceed_to_poll` is True,
            the caller polls, and `early_result` is None or the `show` that found the
            deployment, which polling processes before it calls again. When False,
            `early_result` is a terminal DeploymentResult for a fail-fast submit error.
        """
        last_error = ""
        last_failure = None
        for attempt in range(1, DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES + 1):
            if _stopping(stop_requested):
                return False, DeploymentResult(
                    False, step_name, site_name, deployment_name,
                    error=(
                        "Stopped before deployment submission."
                        if attempt == 1
                        else "Stopped locally. An earlier submission may still be running."
                    ),
                    unconfirmed=(
                        UnconfirmedCompletion.STOPPED_OBSERVING if attempt > 1 else None
                    ),
                    stopped_before_start=attempt == 1,
                    failure=last_failure,
                )
            timeout = DEFAULT_DEPLOYMENT_SUBMIT_TIMEOUT_SECONDS
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining < 1:
                    # A not-found read shows only that the deployment was not visible
                    # then, so an earlier attempt that may have reached ARM stays unknown.
                    return False, DeploymentResult(
                        False, step_name, site_name, deployment_name,
                        error=(
                            f"Deployment '{deployment_name}' was not submitted because its "
                            f"{DEFAULT_AZ_TIMEOUT_SECONDS // 60}m deadline passed."
                            if attempt == 1 else
                            f"Deployment '{deployment_name}' may have reached Azure, and it was not "
                            f"submitted again because its {DEFAULT_AZ_TIMEOUT_SECONDS // 60}m deadline "
                            "passed. Azure last reported DeploymentNotFound, which shows only that it was "
                            "not visible then. Inspect it in Azure before you deploy again. The "
                            f"submission reported: {last_error}"
                        ),
                        unconfirmed=UnconfirmedCompletion.DEADLINE_EXCEEDED if attempt > 1 else None,
                        failure=ProviderFailure("timeout"),
                    )
                timeout = min(timeout, int(remaining))
            call = self._run_az(submit_args, timeout=timeout, site_name=site_name)
            ok, stdout, stderr = call.success, call.stdout, call.stderr
            if ok:
                return True, None
            last_failure = call.diagnostic or _cli_failure(stdout, stderr)
            # A template's own refusal is a definite answer from ARM. Its code
            # outranks Azure CLI prose that its message may quote.
            refused = last_failure == CHECK_REFUSED
            if not refused and _is_missing_parameter_prompt(stdout, stderr):
                # Azure CLI names missing parameters before Azure Resource Manager
                # validates the template, so no resource changed and this is definite.
                return False, DeploymentResult(
                    success=False,
                    step_name=step_name,
                    site_name=site_name,
                    deployment_name=deployment_name,
                    error=_missing_parameter_message(stdout, stderr),
                    failure=ProviderFailure("template-invalid"),
                )
            last_error = stderr
            category = "permanent" if refused else _classify_az_error(stderr, command=Command.DEPLOYMENT)
            # Stopping must preserve a definitive response already received.
            if _stopping(stop_requested) and category not in {
                "permanent", "resource_not_found",
            }:
                return False, DeploymentResult(
                    False, step_name, site_name, deployment_name,
                    error="Stopped observing submission. Azure was not cancelled.",
                    unconfirmed=UnconfirmedCompletion.STOPPED_OBSERVING,
                    failure=last_failure,
                )

            if stderr == ENGINE_TIMEOUT_SENTINEL.format(timeout=timeout):
                # The engine's own timeout, not an ARM error. The PUT may have
                # reached ARM, so poll and let the not-found grace decide.
                logger.warning(
                    "Deployment submission timed out. Polling for provider state."
                    if is_redaction_enabled() else
                    scrub_site_for_output(
                        f"Submit of '{deployment_name}' timed out. Polling in "
                        "case ARM accepted the request.",
                        site_name,
                    )
                )
                return True, None

            if category == "transient":
                if attempt == DEFAULT_DEPLOYMENT_SUBMIT_MAX_RETRIES:
                    # The PUT may still have reached ARM. Poll and let the
                    # not-found grace decide.
                    return True, None
                if show_args is None:
                    presence, observed = "unknown", None
                else:
                    if deadline is None:
                        deadline = time.monotonic() + DEFAULT_AZ_TIMEOUT_SECONDS
                    presence, observed = self._observe_submission(
                        show_args, site_name, stop_requested, deadline,
                    )
                if presence == "absent":
                    continue
                if presence == "present":
                    return True, observed
                stopped = presence == "stopped"
                return False, DeploymentResult(
                    False, step_name, site_name, deployment_name,
                    error=(
                        "Stopped locally. An earlier submission may still be running."
                        if stopped else
                        f"Deployment '{deployment_name}' may have reached Azure, and Azure could not "
                        f"confirm whether it exists: {_observation_reason(observed)}. Inspect it in "
                        f"Azure before you deploy again. The submission reported: {last_error}"
                    ),
                    unconfirmed=(
                        UnconfirmedCompletion.STOPPED_OBSERVING
                        if stopped else UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
                    ),
                    failure=last_failure,
                )

            # Unclassified transport/tool errors cannot prove the PUT was rejected.
            return False, DeploymentResult(
                success=False,
                step_name=step_name,
                site_name=site_name,
                deployment_name=deployment_name,
                error=(
                    _subscription_not_visible_message(last_error, submission=True)
                    if not refused and _is_subscription_not_visible(last_error)
                    else last_error
                ),
                unconfirmed=(
                    UnconfirmedCompletion.SUBMIT_UNCLASSIFIED
                    if category == "unknown" else None
                ),
                failure=last_failure,
            )

        return True, None

    def _observe_submission(
        self,
        show_args: list[str],
        site_name: str,
        stop_requested: threading.Event | None,
        deadline: float,
    ) -> tuple[str, ToolCallResult | None]:
        """Observe a deployment by name after a submission that may have reached ARM.

        Returns `present` with the `show` that reports a provisioning state, which
        outranks a stop that arrives during that call. Returns `absent` only when every
        `show` fails with ARM's `DeploymentNotFound` code and the last one started at or
        after the end of the not-found grace. Returns `stopped` when a stop arrives, and
        `unknown` for any other observation, with the `show` that caused it, or without
        one when the deadline leaves no room for the next call, since registration can
        lag and a failed read proves nothing. Each call is capped to the time left
        before the deadline.
        """
        boundary = time.monotonic() + DEPLOYMENT_NOTFOUND_GRACE_SECONDS
        while True:
            if _stopping(stop_requested):
                return "stopped", None
            started = time.monotonic()
            remaining = deadline - started
            if remaining < 1:
                return "unknown", None
            call = self._run_az(
                show_args,
                timeout=min(DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS, int(remaining)),
                site_name=site_name,
            )
            if call.success and _provisioning_state(call.stdout) is not None:
                return "present", call
            if _stopping(stop_requested):
                return "stopped", None
            # Only the deployment's own not-found code shows that it is missing. A
            # missing resource group, a bare 404 or matching prose does not.
            code = None if call.success else _CLI_ERROR_CODE.match(call.stderr)
            if code is None or code["code"] != "DeploymentNotFound":
                return "unknown", call
            if started >= boundary:
                return "absent", None
            _wait_or_stop(
                min(
                    DEFAULT_DEPLOYMENT_POLL_INTERVAL_SECONDS,
                    max(0.0, boundary - time.monotonic()),
                    max(0.0, deadline - time.monotonic()),
                ),
                stop_requested,
            )

    def _poll_deployment(
        self,
        show_args: list[str],
        ops_args: list[str],
        deployment_name: str,
        step_name: str,
        site_name: str,
        stop_requested: threading.Event | None = None,
        *,
        deadline: float | None = None,
        observed: ToolCallResult | None = None,
    ) -> DeploymentResult:
        """Poll a submitted deployment to a terminal state with short `show` calls.

        The authoritative outcome is the deployment's own `provisioningState`
        (Succeeded, or Failed/Canceled). A local deadline leaves completion
        unconfirmed. Any failure to OBSERVE
        the deployment (auth blip, throttling, 5xx, a torn credential-cache read, or a
        transient not-found right after submit) never fails the deployment. It only
        retries under a grace window, because the deployment is owned by ARM and its fate
        is independent of our ability to read it.

        Args:
            show_args: `az deployment ... show` arguments.
            ops_args: `az deployment operation ... list` arguments for failure detail.
            deployment_name: Name for the Azure deployment.
            step_name: Site Ops step name.
            site_name: Site Ops site name.
            deadline: Monotonic time shared with submission retries. Each `show` is
                capped to the time left. Defaults to the poll budget from now.
            observed: A `show` already made, processed before any other call.

        Returns:
            DeploymentResult. On success, `outputs` carries `properties.outputs`.
        """
        start = time.monotonic()
        if deadline is None:
            deadline = start + DEFAULT_AZ_TIMEOUT_SECONDS
        last_clean_obs = start
        ever_visible = False
        last_obs_error: str | None = None
        last_failure: ProviderFailure | None = None
        last_state: str | None = None
        poll_count = 0

        def deadline_exceeded() -> DeploymentResult:
            return DeploymentResult(
                success=False,
                step_name=step_name,
                site_name=site_name,
                deployment_name=deployment_name,
                unconfirmed=UnconfirmedCompletion.DEADLINE_EXCEEDED,
                failure=ProviderFailure("timeout"),
                error=(
                    f"Deployment '{deployment_name}' did not reach a terminal state within "
                    f"{DEFAULT_AZ_TIMEOUT_SECONDS // 60}m (last observed state: "
                    f"{last_state or 'none'}). ARM was not canceled and may still be in "
                    f"progress."
                ),
            )

        while True:
            if observed is not None:
                call, observed = observed, None
            else:
                if _stopping(stop_requested):
                    return DeploymentResult(
                        False, step_name, site_name, deployment_name,
                        error="Stopped local observation. Azure was not cancelled.",
                        unconfirmed=UnconfirmedCompletion.STOPPED_OBSERVING,
                        failure=last_failure,
                    )
                remaining = deadline - time.monotonic()
                if remaining < 1:
                    return deadline_exceeded()
                call = self._run_az(
                    show_args,
                    timeout=min(DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS, int(remaining)),
                    site_name=site_name,
                )
            poll_count += 1
            ok, stdout, stderr = call.success, call.stdout, call.stderr

            deployment_obj: dict[str, Any] | None = None
            observed_state: str | None = None
            if ok and stdout:
                try:
                    parsed = json.loads(stdout)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict):
                    deployment_obj = parsed
                    properties = parsed.get("properties")
                    state = properties.get("provisioningState") if isinstance(properties, dict) else None
                    observed_state = state if isinstance(state, str) and state else None

            if observed_state is not None:
                ever_visible = True
                last_clean_obs = time.monotonic()
                last_obs_error = None
                last_failure = None
                last_state = observed_state

                if observed_state in _DEPLOYMENT_TERMINAL_SUCCESS:
                    outputs = deployment_obj.get("properties", {}).get("outputs") or {}
                    logger.debug(
                        "Deployment reached a successful provider state." if is_redaction_enabled() else
                        scrub_site_for_output(
                            f"Deployment '{deployment_name}' succeeded after "
                            f"{poll_count} poll(s)",
                            site_name,
                        )
                    )
                    return DeploymentResult(
                        success=True,
                        step_name=step_name,
                        site_name=site_name,
                        deployment_name=deployment_name,
                        outputs=outputs,
                    )

                if observed_state in _DEPLOYMENT_TERMINAL_FAILURE:
                    node = deployment_obj.get("properties", {}).get("error")
                    detail, failure = (
                        (_format_arm_error(node), arm_failure([node]))
                        if _stopping(stop_requested)
                        else self._format_deployment_failure(
                            deployment_obj, ops_args, site_name, deadline=deadline,
                        )
                    )
                    return DeploymentResult(
                        success=False,
                        step_name=step_name,
                        site_name=site_name,
                        deployment_name=deployment_name,
                        error=(
                            f"Deployment '{deployment_name}' reached terminal state "
                            f"'{observed_state}'. {detail}"
                        ),
                        failure=failure,
                    )
                # Intermediate state. Keep polling.
            else:
                # Could not observe a provisioningState this poll. This never fails the
                # deployment, only bounds how long we keep trying to read it.
                last_obs_error = (
                    stderr or "deployment show returned no parseable provisioningState"
                )
                if not ok:
                    last_failure = call.diagnostic or _cli_failure(stdout, stderr)
                category = _classify_az_error(stderr, command=Command.SDK) if stderr else "unknown"
                now = time.monotonic()

                if category == "resource_not_found" and not ever_visible:
                    if now - start > DEPLOYMENT_NOTFOUND_GRACE_SECONDS:
                        return DeploymentResult(
                            success=False,
                            step_name=step_name,
                            site_name=site_name,
                            deployment_name=deployment_name,
                            unconfirmed=UnconfirmedCompletion.NEVER_VISIBLE,
                            error=(
                                f"Deployment '{deployment_name}' never became visible within "
                                f"{DEPLOYMENT_NOTFOUND_GRACE_SECONDS}s of submit. Verify the "
                                f"create and show target the same subscription and resource "
                                f"group. Last error: {last_obs_error}"
                            ),
                        )
                    # Still within the registration window. Keep polling.
                elif now - last_clean_obs > DEPLOYMENT_OBSERVATION_GRACE_SECONDS:
                    return DeploymentResult(
                        success=False,
                        step_name=step_name,
                        site_name=site_name,
                        deployment_name=deployment_name,
                        unconfirmed=UnconfirmedCompletion.OBSERVATION_LOST,
                        failure=last_failure,
                        error=(
                            f"Lost the ability to observe deployment '{deployment_name}' for "
                            f"over {DEPLOYMENT_OBSERVATION_GRACE_SECONDS}s (last observed state: "
                            f"{last_state or 'none'}). ARM was not canceled and may still be "
                            f"running. Last error: {last_obs_error}"
                        ),
                    )

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return deadline_exceeded()
            _wait_or_stop(
                min(DEFAULT_DEPLOYMENT_POLL_INTERVAL_SECONDS, remaining),
                stop_requested,
            )

    def _format_deployment_failure(
        self,
        deployment_obj: dict[str, Any],
        ops_args: list[str],
        site_name: str = "",
        *,
        deadline: float | None = None,
    ) -> tuple[str, ProviderFailure]:
        """Build a diagnostic for a Failed or Canceled deployment.

        The deployment's own `properties.error` is usually the shallow generic node ("At
        least one resource deployment operation failed"). The real per-resource cause
        lives in the deployment operations, so fetch those first and fall back to the
        top-level error only when the operations cannot be read, or when no time is left
        before `deadline` to read them.
        """
        properties = deployment_obj.get("properties", {})
        error_node = properties.get("error")
        root_failure = arm_failure([error_node])
        detail, failure = self._fetch_failed_operations(ops_args, site_name, deadline=deadline)
        if failure is not None and "error" in properties:
            wrapper_only = (
                type(error_node) is dict and error_node.get("code") == "DeploymentFailed"
                and "innererror" not in error_node
                and ("details" not in error_node or type(error_node["details"]) is list and not error_node["details"])
            )
            if not wrapper_only and root_failure != failure:
                failure = OTHER_FAILURE
        if detail:
            return detail, failure
        if error_node:
            return _format_arm_error(error_node), root_failure
        return "No error detail was reported by ARM.", OTHER_FAILURE

    def _fetch_failed_operations(
        self,
        ops_args: list[str],
        site_name: str = "",
        *,
        deadline: float | None = None,
    ) -> tuple[str | None, ProviderFailure | None]:
        """Fetch failed deployment operations and format their root-cause errors.

        Classify structured errors before private formatting. A failed enrichment
        call supplies no evidence, so the caller can use the deployment root. The
        call is capped to the time left before `deadline`, and skipped without it.
        """
        timeout = DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining < 1:
                return None, None
            timeout = min(timeout, int(remaining))
        call = self._run_az(ops_args, timeout=timeout, site_name=site_name)
        if not call.success or not call.stdout:
            return None, None
        try:
            operations = json.loads(call.stdout)
        except json.JSONDecodeError:
            return None, None
        if not isinstance(operations, list):
            return None, None

        failed = []
        nodes = []
        for operation in operations:
            if not isinstance(operation, dict):
                continue
            props = operation.get("properties", {})
            if props.get("provisioningState") != "Failed":
                continue
            status_message = props.get("statusMessage")
            error_node = None
            if type(status_message) is dict:
                error_node = status_message.get("error")
            nodes.append(error_node)
            failed.append((props, status_message))

        failure = arm_failure(nodes) if failed else None
        messages: list[str] = []
        for props, status_message in failed:
            error_node = status_message.get("error", status_message) if isinstance(status_message, dict) else None
            target = props.get("targetResource") or {}
            target_label = _operation_target_label(target)
            formatted = (
                _format_arm_error(error_node)
                if error_node
                else json.dumps(status_message)
            )
            messages.append(
                f"{target_label}: {formatted}" if target_label else formatted
            )

        return (". ".join(messages) if messages else None), failure

    def deploy_resource_group(
        self,
        subscription: str,
        resource_group: str,
        template_path: Path,
        parameters: dict[str, Any],
        deployment_name: str,
        step_name: str,
        site_name: str,
        *,
        stop_requested: threading.Event | None = None,
    ) -> DeploymentResult:
        """Deploy a Bicep/ARM template to a resource group.

        Args:
            subscription: Azure subscription ID
            resource_group: Target resource group name
            template_path: Path to the template file
            parameters: Deployment parameters
            deployment_name: Name for the Azure deployment
            step_name: Site Ops step name
            site_name: Site Ops site name

        Returns:
            DeploymentResult with success status and outputs
        """
        create_args = [
            "deployment",
            "group",
            "create",
            "--subscription",
            subscription,
            "--resource-group",
            resource_group,
            "--template-file",
            str(template_path),
            "--name",
            deployment_name,
            "--output",
            "json",
        ]
        show_args = [
            "deployment",
            "group",
            "show",
            "--subscription",
            subscription,
            "--resource-group",
            resource_group,
            "--name",
            deployment_name,
            "--output",
            "json",
        ]
        ops_args = [
            "deployment",
            "operation",
            "group",
            "list",
            "--subscription",
            subscription,
            "--resource-group",
            resource_group,
            "--name",
            deployment_name,
            "--output",
            "json",
        ]
        return self._deploy(
            create_args, show_args, ops_args, parameters, deployment_name, step_name, site_name,
            stop_requested,
        )

    def deploy_subscription(
        self,
        subscription: str,
        location: str,
        template_path: Path,
        parameters: dict[str, Any],
        deployment_name: str,
        step_name: str,
        site_name: str,
        *,
        stop_requested: threading.Event | None = None,
    ) -> DeploymentResult:
        """Deploy a Bicep/ARM template at subscription scope.

        Args:
            subscription: Azure subscription ID
            location: Azure region for deployment metadata
            template_path: Path to the template file
            parameters: Deployment parameters
            deployment_name: Name for the Azure deployment
            step_name: Site Ops step name
            site_name: Site Ops site name

        Returns:
            DeploymentResult with success status and outputs
        """
        create_args = [
            "deployment",
            "sub",
            "create",
            "--subscription",
            subscription,
            "--location",
            location,
            "--template-file",
            str(template_path),
            "--name",
            deployment_name,
            "--output",
            "json",
        ]
        show_args = [
            "deployment",
            "sub",
            "show",
            "--subscription",
            subscription,
            "--name",
            deployment_name,
            "--output",
            "json",
        ]
        ops_args = [
            "deployment",
            "operation",
            "sub",
            "list",
            "--subscription",
            subscription,
            "--name",
            deployment_name,
            "--output",
            "json",
        ]
        return self._deploy(
            create_args, show_args, ops_args, parameters, deployment_name, step_name, site_name,
            stop_requested,
        )

    def _validate_kubectl_file(self, file_path: str) -> tuple[bool, str | None]:
        """Validate a kubectl file path or URL for security.

        Security checks:
        - URLs must be HTTPS (HTTP not allowed)
        - Local paths cannot traverse outside workspace

        Args:
            file_path: Local file path or URL

        Returns:
            Tuple of (is_valid, error_message)
        """
        if HTTPS_URL_PATTERN.match(file_path):
            return True, None

        if file_path.lower().startswith("http://"):
            return False, f"HTTP URLs not allowed for security (use HTTPS): {file_path}"

        try:
            resolved = (self.workspace / file_path).resolve()
            resolved.relative_to(self.workspace)
        except ValueError:
            return False, f"Path traversal not allowed (must be within workspace): {file_path}"

        if not resolved.exists():
            return False, f"File not found: {file_path}"

        return True, None

    def kubectl_apply(
        self,
        cluster_name: str,
        resource_group: str,
        subscription: str,
        files: list[str],
        step_name: str,
        site_name: str,
        *,
        stop_requested: threading.Event | None = None,
    ) -> KubectlResult:
        """Apply Kubernetes manifests to an Arc-connected cluster.

        Manages the full lifecycle:
        1. Start `az connectedk8s proxy` in background
        2. Wait for proxy to establish (~25 seconds)
        3. Run `kubectl apply -f` for all files
        4. Terminate proxy

        Args:
            cluster_name: Name of the Arc-connected cluster
            resource_group: Resource group containing the cluster
            subscription: Azure subscription ID
            files: List of file paths (workspace-relative) or HTTPS URLs
            step_name: Site Ops step name
            site_name: Site Ops site name

        Returns:
            KubectlResult with success status
        """
        if _stopping(stop_requested):
            return KubectlResult(False, step_name, site_name, stopped_before_start=True)
        # Validate all files first
        resolved_files: list[str] = []
        for file_path in files:
            if self.dry_run and "{{" in file_path:
                # A preview leaves a path from an earlier step's output unresolved.
                continue
            is_valid, error = self._validate_kubectl_file(file_path)
            if not is_valid:
                return KubectlResult(
                    success=False,
                    step_name=step_name,
                    site_name=site_name,
                    error=error,
                )

            if HTTPS_URL_PATTERN.match(file_path):
                resolved_files.append(file_path)
            else:
                resolved_files.append(str((self.workspace / file_path).resolve()))

        if self.dry_run:
            files_display = ", ".join(files)
            logger.info(
                "Previewing kubectl apply through an Arc proxy." if is_redaction_enabled() else
                scrub_for_output(
                    f"[DRY-RUN] kubectl apply via Arc proxy ({cluster_name}): {files_display}"
                )
            )
            return KubectlResult(success=True, step_name=step_name, site_name=site_name)

        if not self.kubectl_path:
            return KubectlResult(
                success=False,
                step_name=step_name,
                site_name=site_name,
                error="kubectl not found in PATH",
                failure=ProviderFailure("tool-unavailable"),
            )

        with self._arc_proxy(
            cluster_name, resource_group, subscription, stop_requested=stop_requested,
        ) as proxy:
            if _stopping(stop_requested):
                return KubectlResult(False, step_name, site_name, stopped_before_start=True)
            if proxy.kubeconfig is None:
                return KubectlResult(
                    success=False,
                    step_name=step_name,
                    site_name=site_name,
                    error=proxy.error or "Failed to establish Arc proxy connection",
                    failure=proxy.diagnostic,
                )

            args = ["apply"]
            for f in resolved_files:
                args.extend(["-f", f])

            call = self._run_kubectl(args, kubeconfig=proxy.kubeconfig)
            success, stdout, stderr = call.success, call.stdout, call.stderr

            if success and stdout and not is_redaction_enabled():
                logger.debug(f"kubectl output:\n{scrub_for_output(stdout)}")

            return KubectlResult(
                success=success,
                step_name=step_name,
                site_name=site_name,
                error=stderr if not success else None,
                unconfirmed=UnconfirmedCompletion.APPLY_INCOMPLETE if not success else None,
                failure=call.diagnostic,
            )

    @contextmanager
    def _condition_session(self, condition: Any) -> Generator[None, None, None]:
        """Per-condition context wrapping the wait loop. No-op for `arm-tag`.

        Reserved for future condition types that need a long-lived resource
        (for example an Arc proxy) spanning all polls.
        """
        with nullcontext():
            yield

    def _evaluate_condition(self, condition: Any, subscription: str) -> ConditionObservation:
        """Take one observation of a wait condition.

        Returns a typed state, observed value, private error and failure evidence.
        The observed value is the value
        seen this poll (or None). `error` is a non-fatal poll error worth
        surfacing in the timeout diagnostic. On a PENDING state it also drives
        the consecutive-error circuit breaker.

        Dispatches by condition type. Unknown types are rejected at parse and
        validate time, so this guard is defensive.
        """
        if condition.type == "arm-tag":
            return self._evaluate_arm_tag(condition, subscription)
        raise ValueError(f"Unsupported wait condition type: {condition.type}")

    def _evaluate_arm_tag(self, condition: Any, subscription: str) -> ConditionObservation:
        """Take one observation of an arm-tag condition via `az resource show`."""
        args = [
            "resource",
            "show",
            "--ids",
            condition.resource_id,
            "--query",
            "tags",
            "--output",
            "json",
        ]
        if subscription:
            # Inline --subscription per call. Never `az account set`, which
            # mutates global state and races across concurrent site threads.
            args.extend(["--subscription", subscription])

        call = self._run_az(args, timeout=DEFAULT_WAIT_POLL_AZ_TIMEOUT_SECONDS)
        success, stdout, stderr = call.success, call.stdout, call.stderr

        if success:
            try:
                tags = json.loads(stdout) if stdout.strip() else {}
            except json.JSONDecodeError as e:
                # A malformed tags payload is unexpected. Treat as a transient
                # hiccup and keep polling, but surface it for the diagnostic.
                return ConditionObservation(WaitState.PENDING, error=f"could not parse tags JSON: {e}")
            if not isinstance(tags, dict):
                tags = {}

            observed = tags.get(condition.tag_key)
            if observed is not None:
                observed = str(observed)

            # Satisfied (exact) is checked before failed (glob), so a failure
            # glob can never override an exact success match.
            if observed == condition.expected_value:
                return ConditionObservation(WaitState.SATISFIED, observed)
            if (
                condition.failure_pattern
                and observed is not None
                and fnmatchcase(observed, condition.failure_pattern)
            ):
                return ConditionObservation(WaitState.FAILED, observed, (
                    f"tag reached failure value '{observed}' matching failurePattern "
                    f"'{condition.failure_pattern}'"
                ))
            # Tag absent or some intermediate value. Not ready yet.
            return ConditionObservation(WaitState.PENDING, observed)

        # The `az` call failed. Classify so permanent errors fail fast instead
        # of polling for the full timeout.
        classification = _classify_az_error(stderr, command=Command.SDK)
        message = stderr.strip()
        if classification == "resource_not_found":
            return ConditionObservation(WaitState.FAILED, None, (
                f"resource not found: {condition.resource_id}. For arm-tag the resource is "
                f"expected to exist before the wait. Check the resourceId (subscription, resource "
                f"group, name). az error: {message}"
            ), call.diagnostic)
        if classification == "permanent":
            if _is_subscription_not_visible(stderr):
                return ConditionObservation(WaitState.FAILED, None, _subscription_not_visible_message(
                    stderr, submission=False
                ), call.diagnostic or ProviderFailure("subscription-not-visible"))
            return ConditionObservation(WaitState.FAILED, None, f"permanent error polling tags: {message}",
                                        call.diagnostic or _cli_failure(stdout, stderr))
        # transient or unknown: keep polling, surface for the diagnostic.
        return ConditionObservation(WaitState.PENDING, None, message or "transient error polling tags",
                                    call.diagnostic or _cli_failure(stdout, stderr))

    def wait_for_condition(
        self,
        condition: Any,
        timeout_minutes: int,
        poll_interval_seconds: int,
        subscription: str,
        step_name: str,
        site_name: str,
        *,
        stop_requested: threading.Event | None = None,
    ) -> WaitResult:
        """Poll `condition` until satisfied, failed, or the timeout elapses.

        Evaluates before sleeping (an already-satisfied condition returns on the
        first poll), uses a monotonic deadline, and clamps the final sleep so the
        wait does not overshoot the timeout. A permanent error or a failure-glob
        match aborts fast. A run of consecutive polling errors trips a circuit
        breaker so a broken `az`/network does not burn the full timeout.

        Args:
            condition: The wait condition (already template-resolved).
            timeout_minutes: Maximum minutes to wait before failing.
            poll_interval_seconds: Seconds between observations.
            subscription: Subscription passed inline to each `az` call.
            step_name: Site Ops step name.
            site_name: Site Ops site name.

        Returns:
            WaitResult. On failure, `error` carries the full diagnostic.
        """
        if _stopping(stop_requested):
            return WaitResult(False, step_name, site_name, stopped_before_start=True)
        description = _describe_condition(condition)

        if self.dry_run:
            logger.info(
                "Previewing a wait condition." if is_redaction_enabled() else
                scrub_for_output(
                    f"[DRY-RUN] would wait for {description} "
                    f"(timeout {timeout_minutes}m, poll {poll_interval_seconds}s)"
                )
            )
            return WaitResult(success=True, step_name=step_name, site_name=site_name)

        try:
            max_consecutive_errors = WAIT_MAX_CONSECUTIVE_ERRORS.value()
        except ExecutionSettingError as error:
            # Fixed text without values, reported before the first poll.
            logger.error(str(error))
            return WaitResult(False, step_name, site_name, error=str(error))

        start = time.monotonic()
        deadline = start + timeout_minutes * 60
        last_value: str | None = None
        last_error: str | None = None
        last_failure: ProviderFailure | None = None
        poll_count = 0
        consecutive_errors = 0

        with self._condition_session(condition):
            while True:
                if _stopping(stop_requested):
                    return WaitResult(
                        False, step_name, site_name,
                        error="Stopped observing the wait condition.",
                        unconfirmed=UnconfirmedCompletion.STOPPED_OBSERVING,
                        failure=last_failure,
                    )
                poll_count += 1
                observation = self._evaluate_condition(condition, subscription)
                state, observed, error = observation.state, observation.observed, observation.error
                if observed is not None:
                    last_value = observed
                if error is not None:
                    last_error = error
                if observation.diagnostic is not None:
                    last_failure = observation.diagnostic
                elif error is None:
                    last_failure = None

                if state == WaitState.SATISFIED:
                    logger.debug(
                        "Wait condition satisfied." if is_redaction_enabled() else
                        scrub_for_output(f"{description} satisfied after {poll_count} poll(s)")
                    )
                    return WaitResult(success=True, step_name=step_name, site_name=site_name)

                if state == WaitState.FAILED:
                    return WaitResult(
                        success=False,
                        step_name=step_name,
                        site_name=site_name,
                        error=_wait_failure_message(
                            condition,
                            reason="condition reached a terminal failure",
                            last_value=last_value,
                            last_error=error or last_error,
                            poll_count=poll_count,
                            elapsed_seconds=time.monotonic() - start,
                        ),
                        failure=last_failure,
                    )

                # PENDING. Track consecutive polling errors for the breaker.
                if error is not None:
                    consecutive_errors += 1
                    if consecutive_errors >= max_consecutive_errors:
                        return WaitResult(
                            success=False,
                            step_name=step_name,
                            site_name=site_name,
                            unconfirmed=UnconfirmedCompletion.OBSERVATION_LOST,
                            failure=last_failure,
                            error=_wait_failure_message(
                                condition,
                                reason=f"{consecutive_errors} consecutive polling errors",
                                last_value=last_value,
                                last_error=last_error,
                                poll_count=poll_count,
                                elapsed_seconds=time.monotonic() - start,
                            ),
                        )
                else:
                    consecutive_errors = 0

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return WaitResult(
                        success=False,
                        step_name=step_name,
                        site_name=site_name,
                        error=_wait_failure_message(
                            condition,
                            reason=f"timed out after {timeout_minutes}m",
                            last_value=last_value,
                            last_error=last_error,
                            poll_count=poll_count,
                            elapsed_seconds=time.monotonic() - start,
                        ),
                        failure=ProviderFailure("timeout"),
                    )
                _wait_or_stop(min(poll_interval_seconds, remaining), stop_requested)
