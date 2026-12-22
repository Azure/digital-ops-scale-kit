"""Diagnostic helpers specific to the OPC UA data path.

These helpers live in their own module (rather than `kube.py`) because
they hardcode Azure IoT Operations and Azure Device Registry CRD names,
namespace defaults, and asset/dataflow status schemas. Generic kubectl
primitives stay in `kube.py`.

The OPC UA sample provisions namespace-scoped Device Registry resources
(`Microsoft.DeviceRegistry/namespaces/devices` and `.../assets`), not the
legacy root-asset + asset-endpoint-profile pair. The cluster CRs project
into the group `namespaces.deviceregistry.microsoft.com` (kinds `Asset`
and `Device`). The diagnostic prefers `-A` across all namespaces so the
helper is robust to projection-namespace changes between AIO releases, and
falls back to the AIO namespace for a caller that holds only a namespace-scoped
binding. The fallback reports the original error's category when it finds
nothing, since a bare empty result would read as "the resource does not exist"
when the truth is "the query was refused, and the fallback looked in one
namespace".
"""

import json
import subprocess
import warnings
from typing import Any, Callable, NoReturn

import pytest

from tests.integration.helpers.kube import (
    KubectlError,
    error_category,
    kubectl_list,
    kubectl_text,
    node_pressure,
    text_for_output,
    workload_restarts,
)

_READ_ERRORS = (KubectlError, subprocess.TimeoutExpired, OSError)

# A failure message carries each simulator log's last lines. Each line is masked whole by the
# output masker's own pass, credentials and configured values included, then cut to a bounded
# length at its last space within the bound where it has one. So the cut cannot leave part of a
# credential or a value that only the masker would have known. A cut line ends with `...`.
SIMULATOR_LOG_LINES = 40
SIMULATOR_LOG_LINE_CHARS = 300
# Each failure message is bounded once as a whole, since it holds every matched pod, container and
# connector query. The bound applies after masking and cuts at the last line end within it, or at
# the bound itself when one line is longer, and the cut is marked.
DIAGNOSTIC_CHARS = 50_000

# The fields reported for each container state. A termination message is free text, so it is
# left out.
_STATE_FIELDS = {
    "running": ("startedAt",),
    "waiting": ("reason",),
    "terminated": ("reason", "exitCode", "signal", "startedAt", "finishedAt"),
}


def _fields(source: Any, names: tuple[str, ...]) -> list[str]:
    """`name=value` for each named scalar in `source`. Booleans read in lower case."""
    rendered = []
    for name in names:
        value = source.get(name) if isinstance(source, dict) else None
        if isinstance(value, bool):
            rendered.append(f"{name}={str(value).lower()}")
        elif isinstance(value, (str, int)):
            rendered.append(f"{name}={value}")
    return rendered


def _state(state: Any) -> str:
    for kind, names in _STATE_FIELDS.items():
        detail = state.get(kind) if isinstance(state, dict) else None
        if isinstance(detail, dict):
            return " ".join([kind, *_fields(detail, names)])
    return "none"


def _conditions(conditions: Any) -> str:
    """Each pod condition that does not hold, or that names the pod unschedulable, as
    `type=status(reason)`. A condition message is free text, so it is left out."""
    rendered = []
    for condition in conditions if isinstance(conditions, list) else ():
        if not isinstance(condition, dict):
            continue
        kind, status = condition.get("type"), condition.get("status")
        reason = condition.get("reason")
        if not isinstance(kind, str) or not isinstance(status, str):
            continue
        if status != "True" or reason == "Unschedulable":
            rendered.append(f"{kind}={status}" + (f"({reason})" if isinstance(reason, str) else ""))
    return " ".join(rendered)


def _cut(line: str) -> str:
    if len(line) <= SIMULATOR_LOG_LINE_CHARS:
        return line
    head = line[:SIMULATOR_LOG_LINE_CHARS]
    space = max(head.rfind(" "), head.rfind("\t"))
    return f"{head[:space] if space > 0 else head}..."


def compose_diagnosis(*sections: str) -> str:
    """Join masked `sections` in order and bound the whole once by `DIAGNOSTIC_CHARS`.

    A failure message lists its closed sections first, so a cut takes the open text at its end and
    leaves one mark. Each section is masked before, since a cut can split a value that the masker
    finds only whole.
    """
    text = "\n\n".join(section for section in sections if section)
    if len(text) <= DIAGNOSTIC_CHARS:
        return text
    end = text.rfind("\n", 0, DIAGNOSTIC_CHARS + 1)
    return f"{text[:end if end > 0 else DIAGNOSTIC_CHARS]}\n(diagnosis cut at {DIAGNOSTIC_CHARS} characters)"


def fail_unchained(*sections: str) -> NoReturn:
    """Fail the test and print `compose_diagnosis(*sections)` alone.

    A long traceback prints the error that a failure was raised from, and each frame's arguments, unmasked or past the
    bound. So a failure in an `except` block goes through here, without a traceback and with what the reader needs from
    the error among `sections`.
    """
    raise pytest.fail.Exception(compose_diagnosis(*sections), pytrace=False) from None


def _bounded_log(text: str, site_name: str | None) -> str:
    lines = text.splitlines()[-SIMULATOR_LOG_LINES:]
    return "\n".join(_cut(text_for_output(line, site_name)) for line in lines) or "(empty)"


def simulator_sections(
    namespace: str, label_selector: str, site_name: str | None = None
) -> tuple[str, str]:
    """Return the simulator's closed state and its log tails, each masked, for `compose_diagnosis`.

    The closed state holds each matched pod's phase, QoS class and the conditions that do not hold,
    each container's restart count, its state and the reason, exit code, signal and times of its
    last termination, which tell a memory kill from a crash, and the nodes' pressure conditions.
    The log tails hold each container's previous and current log, their last
    `SIMULATOR_LOG_LINES` lines, each cut near `SIMULATOR_LOG_LINE_CHARS` characters. A failure
    lists the closed state first and the log tails last. A pod or log read that fails reports its
    category, and a failed node read reports `nodePressure=unavailable`. When output is published,
    both are masked with `text_for_output` for `site_name`.
    """
    closed, logs = [f"[Simulator pods matching `{label_selector}`]"], []
    try:
        items = kubectl_list(["get", "pods", "-n", namespace, "-l", label_selector])["items"]
        if not items:
            closed.append("(no pod matches)")
    except _READ_ERRORS as e:
        items = None
        closed.append(f"(pods unavailable: {error_category(e)})")
    for pod in items if isinstance(items, list) else ():
        metadata = pod.get("metadata") if isinstance(pod, dict) else None
        status = pod.get("status") if isinstance(pod, dict) else None
        name = metadata.get("name") if isinstance(metadata, dict) else None
        if not isinstance(name, str) or not isinstance(status, dict):
            continue
        closed.append(" ".join([f"Pod `{name}`:", *_fields(status, ("phase", "qosClass"))]))
        if conditions := _conditions(status.get("conditions")):
            closed.append(f"  conditions: {conditions}")
        for container in status.get("containerStatuses") or ():
            if not isinstance(container, dict) or not isinstance(container.get("name"), str):
                continue
            closed.append(
                " ".join([
                    f"Container `{container['name']}`:",
                    *_fields(container, ("restartCount", "ready")),
                ])
            )
            closed.append(f"  state: {_state(container.get('state'))}")
            closed.append(f"  lastState: {_state(container.get('lastState'))}")
            for label, flags in (("previous log", ["--previous"]), ("current log", [])):
                logs.append(
                    f"Pod `{name}` container `{container['name']}`, {label}, "
                    f"last {SIMULATOR_LOG_LINES} lines:"
                )
                args = [
                    "logs", name, "-n", namespace, "-c", container["name"],
                    f"--tail={SIMULATOR_LOG_LINES}", *flags,
                ]
                try:
                    logs.append(_bounded_log(kubectl_text(args), site_name))
                except _READ_ERRORS as e:
                    logs.append(f"({label} unavailable: {error_category(e)})")
    try:
        nodes = kubectl_list(["get", "nodes"])
    except _READ_ERRORS:
        nodes = None
    closed.extend(["[Node pressure]", f"nodePressure={node_pressure(nodes)}"])
    return (
        text_for_output("\n".join(closed), site_name),
        text_for_output("\n".join(["[Simulator logs]", *logs]), site_name) if logs else "",
    )


def record_restarts(
    record_testsuite_property: Callable[[str, object], None],
    deployment: str,
    namespace: str,
    label_selector: str,
) -> None:
    """Record a simulator's restarts in the JUnit property `simulator_restarts`, closed values only.

    Anything but one pod without a restart, such as a failed read or a second pod from a rollout, is
    also a warning, so the job log of a run that passes shows it.
    """
    evidence = workload_restarts(namespace, label_selector)
    record_testsuite_property(
        "simulator_restarts", json.dumps({"deployment": deployment, **evidence}, sort_keys=True)
    )
    if evidence.get("pods") != 1 or evidence["restarts"] or evidence["unobserved"]:
        warnings.warn(
            f"The simulator `{deployment}` is not shown to have run as one pod without a restart: "
            + ", ".join(f"{name}={value}" for name, value in evidence.items()) + ".",
            stacklevel=2,
        )


def connector_queries(
    asset_name: str,
    dataflow_name: str,
    namespace: str,
    device_name: str,
    site_name: str | None = None,
) -> str:
    """Return the .status of the OPC UA device, asset, and dataflow plus AIO pod phases, masked,
    for `compose_diagnosis`.

    Args:
        asset_name: name of the ADR namespace asset that drives the OPC UA
            connector.
        dataflow_name: name of the dataflow CR that routes asset data to
            its destination.
        namespace: AIO namespace where the dataflow and AIO operator pods
            live, and the fallback scope for the cluster-wide queries.
        device_name: name of the device carrying the inbound endpoint the
            asset refers to. Its `spec.enabled` and endpoint names are
            reported, since a device that is not enabled presents no
            endpoint and the supervisor then skips every asset on it.
        site_name: the Site the failure is for. When output is published,
            the text is masked with `text_for_output` for it.

    Returns status fields and broad listings, open text that a failure lists after the
    simulator's closed state. A query that fails reports its error's category, never kubectl's
    text.
    """
    assets = "assets.namespaces.deviceregistry.microsoft.com"
    devices = "devices.namespaces.deviceregistry.microsoft.com"
    asset_status = (
        'jsonpath={range .items[?(@.metadata.name=="' + asset_name + '")]}'
        "{.metadata.namespace}/{.metadata.name}:\n{.status}\n{end}"
    )
    device_state = (
        'jsonpath={range .items[?(@.metadata.name=="' + device_name + '")]}'
        "{.metadata.namespace}/{.metadata.name} enabled={.spec.enabled} "
        "inbound={.spec.endpoints.inbound}\nstatus={.status}\n{end}"
    )

    # Each entry is a label, the preferred query, and a namespaced fallback
    # for when cluster-wide read is refused.
    queries: list[tuple[str, list[str], list[str] | None]] = [
        (
            "Namespace assets",
            ["get", assets, "-A"],
            ["get", assets, "-n", namespace],
        ),
        (
            "Namespace devices",
            ["get", devices, "-A"],
            ["get", devices, "-n", namespace],
        ),
        (
            f"Asset `{asset_name}` .status",
            ["get", assets, "-A", "-o", asset_status],
            ["get", assets, "-n", namespace, "-o", asset_status],
        ),
        (
            f"Device `{device_name}` enabled, endpoints, and .status",
            ["get", devices, "-A", "-o", device_state],
            ["get", devices, "-n", namespace, "-o", device_state],
        ),
        (
            f"Dataflow `{dataflow_name}` .status",
            ["get", "dataflows.connectivity.iotoperations.azure.com",
             dataflow_name, "-n", namespace, "-o", "jsonpath={.status}"],
            None,
        ),
        (
            f"Pods in `{namespace}`",
            ["get", "pods", "-n", namespace, "--no-headers"],
            None,
        ),
    ]

    def _text(args: list[str], fallback: list[str] | None) -> str:
        try:
            return kubectl_text(args).strip()
        except _READ_ERRORS as e:
            if fallback is None:
                return f"(diagnostic query failed: {error_category(e)})"
            first = error_category(e)
        try:
            out = kubectl_text(fallback).strip()
        except _READ_ERRORS as e:
            second = error_category(e)
            return f"(cluster-wide query failed: {first}. Fallback also failed: {second})"
        # An empty fallback result is ambiguous on its own, so it carries the
        # reason the broader query was not available.
        return out or (
            f"(cluster-wide query failed: {first}. The fallback searched only "
            f"`{namespace}` and found nothing)"
        )

    parts: list[str] = []
    for label, args, fallback in queries:
        parts.append(f"[{label}]")
        parts.append(_text(args, fallback) or "(empty)")
        parts.append("")
    return text_for_output("\n".join(parts).rstrip(), site_name)
