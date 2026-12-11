"""Check the resource set composition assets with one MQTT probe pod per check.

The telemetry check watches each asset's own topic. Once its subscription is acknowledged, the
route check publishes a nonce unique to the run and the asset to each asset's own topic, and
watches the asset's routed topic for it. `mqtt_asset_probe_pod_manifest` states what a watch
accepts and what the pod's log holds.

A check passes only when every asset was seen and each subscription acknowledgement granted
QoS 0 or 1 to every topic. Otherwise it fails, even when no asset could be assessed, and its
report gives each asset as seen, as not observed over the subscription interval the probe
measured, or as not assessed with the reason. A report holds fixed text, the sample's asset
names, counts and allowlisted values, never a name, topic, payload or log line from the cluster.

Startup and acceptance share one deadline: request timeouts are capped at the time left, and
evidence that arrives later is discarded. Diagnostics and cleanup have their own budgets after
it. Both deletions are requested after ordinary errors, and a deletion problem ends a failure
report or is a warning when the check passed. An interrupt can stop them. A pod created after
both deletions stops at its `activeDeadlineSeconds`, and the teardown of the test's ephemeral
cluster removes the rest.
"""

import re
import subprocess
import uuid
import warnings
from collections import Counter
from dataclasses import dataclass
from time import monotonic, sleep
from types import SimpleNamespace

from tests.integration.helpers import kube
from tests.integration.helpers.mqtt import (
    KEEPALIVE_SECONDS,
    PROBE_CONTAINER,
    mqtt_asset_probe_pod_manifest,
    probe_payload,
)

# Startup covers creation, scheduling, the client install and its connection. A window is the
# client's `-W` timer, which starts after the shell reads `t0`.
START_SECONDS, POLL_SECONDS, CALL_SECONDS, DIAGNOSTIC_SECONDS = 120, 5, 30, 45
TELEMETRY_SECONDS, ROUTE_SECONDS = 360, 180
# libmosquitto can take two keepalive periods to notice a silent connection, plus a second as its
# loop checks the keepalive on a whole second clock, so the last TAIL seconds never count.
TAIL_SECONDS = 2 * KEEPALIVE_SECONDS + 1
# A probe message counts only when the broker acknowledged it at least MARGIN seconds before
# the window ended, which leaves 10 s for the dataflow to deliver it before the tail.
MARGIN_SECONDS = TAIL_SECONDS + 10
# The sample's datasets publish every 1000 ms, so this minimum spans 60 publishing intervals.
TELEMETRY_MINIMUM = 60
# The probe sends each asset's message every 3 s from the acknowledgement until MARGIN before
# the window ends, so this minimum leaves about 50 s of sends.
ROUTE_MINIMUM = 60
_ACKNOWLEDGEMENT = re.compile(r"Subscribed \(mid: \d+\): (\d+(?:, \d+)*)")
_COMPLETE, _ENDED = "ran to its timer", ("Succeeded", "Failed")
_ERRORS = (kube.KubectlError, subprocess.TimeoutExpired, OSError)


@dataclass(frozen=True)
class AssetTopics:
    asset: str
    source: str
    routed: str


class _Late(Exception):
    """A request with less than a second left to start, or that ended after the deadline."""


def _call(deadline: float, call, *args, **kwargs):
    if (left := deadline - monotonic()) < 1:
        raise _Late
    try:
        result = call(*args, timeout=min(CALL_SECONDS, left), **kwargs)
    except Exception:
        if monotonic() > deadline:
            raise _Late from None
        raise
    if monotonic() > deadline:
        raise _Late
    return result


def _category(error: BaseException) -> str:
    if isinstance(error, subprocess.TimeoutExpired):
        return "timeout"
    if isinstance(error, OSError):
        return "kubectl unavailable"
    stderr = getattr(error, "stderr", "")
    for reason, category in (("Forbidden", "forbidden"), ("NotFound", "not found")):
        if isinstance(stderr, str) and f"Error from server ({reason})" in stderr:
            return category
    return "failed"


def _run(name: str, namespace: str, manifest: str, deadline: float, errors: Counter):
    """Create the probe, wait for its pod to end and read its log, all before `deadline`.

    Returns the stage reached, the pod's last phase and its log, empty unless the stage is
    `ended`. Once the pod has ended, only the log read is retried. A refusal or a missing
    kubectl stops at once, and other failed reads count in `errors` and are retried.
    """
    phase = "not observed"
    try:
        try:
            _call(deadline, kube.apply_manifest, manifest)
        except _ERRORS as error:
            return f"not created ({_category(error)})", phase, ""
        while True:
            try:
                if phase not in _ENDED:
                    pod = _call(deadline, kube.kubectl_json, ["get", "pod", name, "-n", namespace])
                    phase = kube.pod_phase(pod)
                if phase in _ENDED:
                    pod_log = (name, namespace)
                    log = _call(deadline, kube.get_pod_logs, *pod_log, container=PROBE_CONTAINER)
                    return "ended", phase, log
            except _ERRORS as error:
                errors[category := _category(error)] += 1
                if category in ("forbidden", "kubectl unavailable"):
                    return f"read {category}", phase, ""
            sleep(max(0.0, min(POLL_SECONDS, deadline - monotonic())))
    except _Late:
        return "deadline reached", phase, ""


def _read(text: str) -> SimpleNamespace:
    """A probe log's line counts and parsed facts. An acknowledgement line that does not parse
    is None, and a `PUBLISHED` line counts only after the first `ACKED` line."""
    log = SimpleNamespace(lines=Counter(), acks=[], acked=None, exit_code=None, published=Counter())
    for line in text.splitlines():
        log.lines[line] += 1
        word, _, rest = line.rpartition(" ")
        if line.startswith("Subscribed (mid: "):
            match = _ACKNOWLEDGEMENT.fullmatch(line)
            log.acks.append(tuple(map(int, match[1].split(", "))) if match else None)
        elif word == "ACKED" and rest.isdecimal() and log.acked is None:
            log.acked = int(rest)
        elif word == "PROBE exit" and rest.isdecimal():
            log.exit_code = int(rest)
        elif word == "PUBLISHED" and log.acked is not None:
            log.published[rest] += 1
    return log


def _granted(codes: tuple[int, ...] | None, count: int) -> bool:
    """Each of `count` QoS 1 requests is granted QoS 0 or 1."""
    return codes is not None and len(codes) == count and set(codes) <= {0, 1}


def _stage(log: SimpleNamespace, count: int) -> str:
    """How far the probe got. An asset can read as not observed only at `_COMPLETE`.

    mosquitto_sub exits 27 when its timer ends after the broker accepted the connection, and
    logs a DISCONNECT only while that connection is still open.
    """
    if log.lines["PROBE install-failed"]:
        return "client install failed"
    if not log.acks:
        return "no subscription acknowledgement"
    if not all(_granted(codes, count) for codes in log.acks):
        return "subscription not granted"
    if log.lines["CONNECT"] != 1 or len(log.acks) != 1:
        return "connection interrupted"
    if log.exit_code != 27:
        return f"client ended early (exit {'none' if log.exit_code is None else log.exit_code})"
    return _COMPLETE if log.lines["DISCONNECT"] == 1 else "connection lost before its timer"


def _observed(log: SimpleNamespace, window: int) -> int:
    # From the acknowledgement to the window's end, less the tail. The shell reads its clock in
    # whole seconds, so the acknowledgement can be a second later than `ACKED`.
    return 0 if log.acked is None else max(0, window - log.acked - 1 - TAIL_SECONDS)


def _verdict(found: bool, stage: str, observed: int | None, minimum: int, sent: int | None) -> str:
    if found:
        return "seen."
    if stage != _COMPLETE:
        return f"not assessed ({stage})."
    if observed < minimum:
        return f"not assessed, observation too short ({observed}s of {minimum}s)."
    in_time = f"acknowledged by the broker at least {MARGIN_SECONDS}s before the window ended"
    if sent == 0:
        return f"not assessed, no probe message {in_time}."
    plural = "" if sent == 1 else "s"
    after = "" if sent is None else f", after {sent} probe message{plural} {in_time}"
    return f"not observed in {observed}s of measured subscription{after}."


def _diagnostics(namespace: str, profile_name: str) -> str:
    """One pod and event snapshot under its own budget. Evidence is best effort, so a failure
    leaves a short note and the verdict stands."""
    ends = monotonic() + DIAGNOSTIC_SECONDS
    try:
        pods = _call(ends, kube.kubectl_json, ["get", "pods", "-n", namespace])
        events = _call(ends, kube.kubectl_json, ["get", "events", "-n", namespace])
        return kube.runtime_summary(pods, events, profile_name)
    except Exception:
        return "Runtime summary unavailable."


def _check(*, kind, token, shown, window, minimum, watches, publishes, namespace, run_id,
           profile_name) -> str | None:
    """Run one probe, and return its failure report or None when it passed."""
    name, assets = f"resource-set-{kind}-{run_id}", [asset for asset, _, _ in watches]
    errors, report, budget = Counter(), None, START_SECONDS + window + POLL_SECONDS
    try:
        deadline = monotonic() + budget
        manifest = mqtt_asset_probe_pod_manifest(
            name=name, namespace=namespace, token=token, watches=watches, run_seconds=window,
            deadline_seconds=budget, publishes=publishes,
            publish_until_seconds=window - MARGIN_SECONDS,
        )
        stage, phase, text = _run(name, namespace, manifest, deadline, errors)
        log = _read(text)
        found = [asset for asset in assets if log.lines[f"{token} {asset}"]]
        granted = bool(log.acks) and all(_granted(codes, len(assets)) for codes in log.acks)
        if len(found) < len(assets) or not granted:
            stage = _stage(log, len(assets)) if stage == "ended" else stage
            observed = _observed(log, window) if stage == _COMPLETE else None
            valid = sum(code in (0, 1) for code in log.acks[0] or ()) if log.acks else 0
            read_errors = ", ".join(f"{key} {count}" for key, count in sorted(errors.items()))
            report = "\n".join([
                f"{len(found)} of {len(assets)} sample assets showed {shown}.",
                *(
                    f"Asset `{asset}`: " + _verdict(
                        asset in found, stage, observed, minimum,
                        log.published[asset] if publishes else None,
                    )
                    for asset in assets
                ),
                f"Probe: {stage}. Pod phase {phase}, connections {log.lines['CONNECT']}, "
                f"acknowledgements {len(log.acks)}, valid grants {valid} of {len(assets)}, "
                f"acknowledged at {'none' if log.acked is None else f'{log.acked}s'}, "
                f"measured subscription {'none' if observed is None else f'{observed}s'}, "
                f"client exit {'none' if log.exit_code is None else log.exit_code}, "
                + (f"probe messages counted {sum(log.published.values())}, " if publishes else "")
                + f"read errors {read_errors or 'none'}.",
                _diagnostics(namespace, profile_name),
            ])
    finally:
        problems = []
        for resource in ("pod", "serviceaccount"):
            try:
                kube.delete_resource(resource, name, namespace, wait=False, timeout=CALL_SECONDS)
            except Exception as error:  # A deletion problem never replaces the verdict.
                problems.append(f"{resource} {_category(error)}")
    cleanup = "Probe deletion requested."
    if problems:
        cleanup = f"Probe deletion failed: {', '.join(problems)}."
    if report:
        return f"{report}\n{cleanup}"
    if problems:
        warnings.warn(cleanup, stacklevel=3)
    return None


def check_asset_telemetry(
    assets: tuple[AssetTopics, ...], namespace: str, *, run_id: str, profile_name: str
) -> str | None:
    """Return the telemetry check's failure report, or None when it passed."""
    return _check(
        kind="telemetry", token="TELEMETRY", window=TELEMETRY_SECONDS, minimum=TELEMETRY_MINIMUM,
        shown="a nonempty message without the probe marker on their own topic", publishes=(),
        watches=tuple((item.asset, item.source, "") for item in assets),
        namespace=namespace, run_id=run_id, profile_name=profile_name,
    )


def check_asset_routes(
    assets: tuple[AssetTopics, ...], namespace: str, *, run_id: str, profile_name: str
) -> str | None:
    """Return the route check's failure report, or None when it passed."""
    nonces = [f"{run_id}-{uuid.uuid4().hex[:16]}" for _ in assets]
    return _check(
        kind="routes", token="ROUTED", window=ROUTE_SECONDS, minimum=ROUTE_MINIMUM,
        shown="their nonce for this run on their routed topic",
        watches=tuple((item.asset, item.routed, nonce) for item, nonce in zip(assets, nonces)),
        publishes=tuple(
            (item.asset, item.source, probe_payload(nonce)) for item, nonce in zip(assets, nonces)
        ),
        namespace=namespace, run_id=run_id, profile_name=profile_name,
    )
