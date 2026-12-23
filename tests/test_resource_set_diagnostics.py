"""Contracts for the resource set composition probes and their failure reports.

The live checks need a fresh cluster, which is gone when a check fails. These tests run the
integration tests themselves with kubectl, the clock and the run's fixtures replaced, and the
probe pod ends at a set time with a short literal log. The probe's shell runs under Bash with
stand-ins for the MQTT clients, the package manager, `stdbuf`, `timeout` and the clock.
"""

from __future__ import annotations

import re
import subprocess
from types import SimpleNamespace

import pytest
import yaml

from tests.integration import test_resource_set_samples_manifest as sample
from tests.integration.helpers import asset_probe, kube, opcua
from tests.integration.helpers.mqtt import mqtt_asset_probe_pod_manifest, probe_payload
from tests.shell_helpers import run_script, write_executable

ASSETS = sample._asset_topics("site")
NAMES = [item.asset for item in ASSETS]
BOILER, PRIVATE = NAMES[1], "private-cluster-value"
METHODS = {
    "telemetry": "test_every_asset_publishes_telemetry",
    "routes": "test_every_asset_topic_is_routed_independently",
}
TOKENS = {"telemetry": "TELEMETRY", "routes": "ROUTED"}
FORBIDDEN = kube.KubectlError(PRIVATE, 1, f"Error from server (Forbidden): {PRIVATE}")
DELETES = ["delete pod", "delete serviceaccount"]


def _log(check, *, missing=(BOILER,), grants="1, 1, 1", acked="2", early=0, published=2,
         connects=1, disconnects=1, exit_code="27"):
    """A probe log as the pod's shell prints it, with `early` rounds of sends before `ACKED`."""
    lines = ["CONNECT"] * connects + [f"Subscribed (mid: 1): {grants}"]
    lines += [f"PUBLISHED {name}" for name in NAMES] * early + [f"ACKED {acked}"] * bool(acked)
    lines += [f"{TOKENS[check]} {name}" for name in NAMES if name not in missing]
    lines += [f"PUBLISHED {name}" for name in NAMES] * published
    lines += ["DISCONNECT"] * disconnects + [f"PROBE exit {exit_code}"] * bool(exit_code)
    return "".join(f"{line}\n" for line in lines)


class Cluster:
    """Answers kubectl calls on a fake clock and records when each one starts. An error given
    as a list is raised once per call until the list is empty."""

    def __init__(self, monkeypatch, log="", *, ends_at=20.0, slow=(), pods=None, errors=None,
                 nodes=None):
        self.now, self.log, self.ends_at, self.slow = 0.0, log, ends_at, slow
        self.pods = {"items": []} if pods is None else pods
        self.nodes = {"items": []} if nodes is None else nodes
        self.errors, self.calls, self.applied = errors or {}, [], []
        uuid = SimpleNamespace(uuid4=lambda: SimpleNamespace(hex="abcdef0123"))
        for module, name, value in (
            (asset_probe, "monotonic", lambda: self.now),
            (asset_probe, "sleep", self._sleep),
            (kube, "apply_manifest", lambda text, timeout: self._call("apply", timeout, text)),
            (kube, "kubectl_json", lambda args, timeout: self._call(args[1], timeout)),
            (kube, "get_pod_logs", lambda *_args, container, timeout: self._call("logs", timeout)),
            (kube, "delete_resource", lambda kind, *_, wait, timeout: self._call(f"delete {kind}",
                                                                                timeout)),
            (sample, "_single_site_name", lambda _result: "site"),
            (sample, "wait_for_deployment_ready", lambda *_args: None),
            (sample, "wait_for_service_endpoints", lambda *_args: None),
            (sample, "uuid", uuid),
        ):
            monkeypatch.setattr(module, name, value)

    def _sleep(self, seconds):
        assert seconds >= 0
        self.calls.append(("sleep", self.now, seconds))
        self.now += seconds

    def _call(self, kind, timeout, text=None):
        started = self.now
        assert timeout > 0
        self.calls.append((kind, started, timeout))
        # A slow call overruns its timeout, as process start and stop add to it.
        self.now += 35 if kind in self.slow else 1
        error = self.errors.get(kind)
        if isinstance(error, Exception) or error:
            raise error.pop(0) if isinstance(error, list) else error
        if kind == "apply":
            self.applied.append(text)
        if kind == "pod":
            return {"status": {"phase": "Succeeded" if started >= self.ends_at else "Running"}}
        if kind == "events":
            return {"items": [{"type": "Warning", "reason": "FailedCreate", "message": PRIVATE}]}
        if kind == "nodes":
            return self.nodes
        return self.log if kind == "logs" else self.pods

    def kinds(self, *wanted):
        return [kind for kind, *_ in self.calls if kind in wanted]

    def run(self, check):
        try:
            getattr(sample.TestResourceSetCompositionSample(), METHODS[check])(None, "ns", None)
        except pytest.fail.Exception as failure:
            return str(failure)
        return None


@pytest.mark.parametrize("check", METHODS)
def test_healthy_assets_pass_and_the_probe_is_removed(monkeypatch, check):
    cluster = Cluster(monkeypatch, _log(check, missing=()))

    assert cluster.run(check) is None

    assert cluster.kinds("apply", *DELETES) == ["apply", *DELETES]
    account, pod = yaml.safe_load_all(cluster.applied[0])
    assert account["metadata"]["name"] == pod["metadata"]["name"] == f"resource-set-{check}-abcdef01"
    window = asset_probe.TELEMETRY_SECONDS if check == "telemetry" else asset_probe.ROUTE_SECONDS
    budget = asset_probe.START_SECONDS + window + asset_probe.POLL_SECONDS
    assert pod["spec"]["activeDeadlineSeconds"] == budget
    # The route probe stops sending 31 s before its 180 s window ends.
    assert ("stop=$((t0 + 149))" in pod["spec"]["containers"][0]["args"][0]) == (check == "routes")


# Each case: the check, its log, the stage in the report, and the boiler's verdict when it is
# not the stage's own `not assessed (<stage>).`
COMPLETE = "ran to its timer"
IN_TIME = "acknowledged by the broker at least 31s before the window ended."
CASES = {
    "silent-topic": ("telemetry", {}, COMPLETE, "not observed in 336s of measured subscription."),
    "observed-at-the-minimum": (
        "telemetry", {"acked": "278"}, COMPLETE, "not observed in 60s of measured subscription."
    ),
    "unrouted": (
        "routes", {}, COMPLETE,
        f"not observed in 156s of measured subscription, after 2 probe messages {IN_TIME}",
    ),
    "unrouted-after-one-send": (
        "routes", {"published": 1}, COMPLETE,
        f"not observed in 156s of measured subscription, after 1 probe message {IN_TIME}",
    ),
    "late-acknowledgement": (
        "routes", {"acked": "99"}, COMPLETE, "not assessed, observation too short (59s of 60s)."
    ),
    "sends-before-acknowledgement": (
        "routes", {"early": 2, "published": 0}, COMPLETE, f"not assessed, no probe message {IN_TIME}"
    ),
    "seen-but-qos-2": ("telemetry", {"missing": (), "grants": "1, 2, 1"},
                       "subscription not granted", "seen."),
    "unparsed-grant": ("routes", {"grants": "1, 1, x"}, "subscription not granted", None),
    "no-acknowledgement-time": (
        "telemetry", {"acked": None}, COMPLETE, "not assessed, observation too short (0s of 60s)."
    ),
    "reconnected": ("telemetry", {"connects": 2}, "connection interrupted", None),
    "early-exit": ("routes", {"exit_code": "255"}, "client ended early (exit 255)", None),
    "lost": ("telemetry", {"disconnects": 0}, "connection lost before its timer", None),
    "install-failed": ("telemetry", "PROBE install-failed\n", "client install failed", None),
}


@pytest.mark.parametrize("case", CASES)
def test_each_asset_reads_as_seen_not_observed_or_not_assessed(monkeypatch, case):
    check, log, stage, verdict = CASES[case]

    report = Cluster(monkeypatch, log if isinstance(log, str) else _log(check, **log)).run(check)

    assert f"Probe: {stage}." in report, report
    assert f"`{BOILER}`: {verdict or f'not assessed ({stage}).'}\n" in report, report
    assert ("measured subscription none," in report) == (stage != COMPLETE), report


def test_after_the_pod_ends_only_the_log_read_is_retried(monkeypatch):
    errors = {"logs": [subprocess.TimeoutExpired(["kubectl"], 30)]}
    cluster = Cluster(monkeypatch, _log("telemetry", missing=()), ends_at=0, errors=errors)

    assert cluster.run("telemetry") is None
    assert cluster.kinds("pod", "logs") == ["pod", "logs", "logs"]


@pytest.mark.parametrize(
    "ends, error, last",
    [(-10, None, "logs"), (-10, FORBIDDEN, "logs"), (None, None, "pod")],
    ids=["late-log-reply", "late-log-refusal", "pod-never-ends"],
)
def test_no_call_starts_without_a_second_left_and_no_late_evidence_counts(
    monkeypatch, ends, error, last
):
    deadline = asset_probe.START_SECONDS + asset_probe.ROUTE_SECONDS + asset_probe.POLL_SECONDS
    cluster = Cluster(
        monkeypatch, _log("routes", missing=()), slow=("logs",), errors={"logs": error},
        ends_at=deadline + ends if ends else float("inf"),
    )

    report = cluster.run("routes")

    assert report.count("not assessed (deadline reached).") == 3 and "read errors none." in report
    probe = [call for call in cluster.calls if call[0] in ("apply", "pod", "logs")]
    assert probe[-1][0] == last
    assert all(deadline - start >= 1 and start + timeout <= deadline for _, start, timeout in probe)
    assert all(start + pause <= deadline for kind, start, pause in cluster.calls if kind == "sleep")


DELETION_ERRORS = {
    "delete pod": subprocess.TimeoutExpired(["kubectl"], 30),
    "delete serviceaccount": kube.KubectlError(PRIVATE, 1, PRIVATE),
}
PROBLEM = "Probe deletion failed: pod timeout, serviceaccount failed."


@pytest.mark.parametrize("call, stage, read", [
    ("pod", "read forbidden", "events"), ("apply", "not created (forbidden)", "pods")
])
def test_a_refusal_stops_the_check_and_a_deletion_problem_ends_the_report(
    monkeypatch, call, stage, read
):
    errors = {call: FORBIDDEN, read: ValueError(PRIVATE), **DELETION_ERRORS}
    cluster = Cluster(monkeypatch, _log("routes", missing=()), errors=errors)

    report = cluster.run("routes")

    assert cluster.kinds(call) == [call] and report.count(f"not assessed ({stage}).") == 3
    assert "\nRuntime summary unavailable.\n" in report and report.endswith(PROBLEM)
    assert PRIVATE not in report
    assert cluster.kinds(*DELETES) == DELETES


def test_a_deletion_problem_after_a_pass_is_a_warning(monkeypatch):
    cluster = Cluster(monkeypatch, _log("telemetry", missing=()), errors=dict(DELETION_ERRORS))

    with pytest.warns(UserWarning, match=re.escape(PROBLEM)):
        assert cluster.run("telemetry") is None
    assert cluster.kinds(*DELETES) == DELETES


def _pod(name, *, owner=None, waiting=None, unschedulable=False):
    state = {"waiting": {"reason": waiting, "message": PRIVATE}} if waiting else {"running": {}}
    return {
        "metadata": {"name": name, "labels": {"private": PRIVATE},
                     "ownerReferences": [{"name": owner}] if owner else None},
        "status": {
            "phase": "Pending" if unschedulable else "Running",
            "message": PRIVATE,
            "conditions": [{"reason": "Unschedulable", "message": PRIVATE}] * unschedulable,
            "containerStatuses": [{"state": state}],
        },
    }


def test_the_report_holds_only_closed_fields(monkeypatch):
    pods = {"items": [
        _pod("catalog-profile-0", waiting="CrashLoopBackOff"),
        _pod(f"{PRIVATE}-a", owner=PRIVATE, waiting=f"{PRIVATE}Reason", unschedulable=True),
        _pod(f"{PRIVATE}-b"),
    ]}
    report = Cluster(monkeypatch, _log("telemetry"), pods=pods).run("telemetry")

    assert (
        "\nRuntime summary: profilePods=1, podPhases=Pending:1,Running:2, unschedulablePods=1, "
        "waitingReasons=CrashLoopBackOff:1,Other:1, terminatedReasons=none, warningEvents=FailedCreate:1, "
        "nodePressure=none.\n"
    ) in report
    assert PRIVATE not in report


def test_a_node_read_failure_leaves_the_runtime_summary(monkeypatch):
    report = Cluster(monkeypatch, _log("telemetry"), errors={"nodes": FORBIDDEN}).run("telemetry")

    assert (
        "\nRuntime summary: profilePods=0, podPhases=none, unschedulablePods=0, waitingReasons=none, "
        "terminatedReasons=none, warningEvents=FailedCreate:1, nodePressure=unavailable.\n"
    ) in report
    assert PRIVATE not in report


def test_a_probe_read_of_another_shape_is_an_unreadable_read(monkeypatch):
    """A list in place of the probe pod, or one pod in place of the pods, is a failed read."""
    cluster = Cluster(monkeypatch, _log("telemetry", missing=()))
    shapes = {"pod": {"kind": "List", "items": []}, "pods": {"kind": "Pod", "metadata": {"name": "x"}}}

    def read(args, timeout):
        answer = cluster._call(args[1], timeout)
        return shapes.get(args[1], answer)

    monkeypatch.setattr(kube, "kubectl_json", read)
    report = cluster.run("telemetry")

    assert re.search(r"read errors unreadable output \d+\.", report)
    assert "\nRuntime summary unavailable.\n" in report


def test_a_simulator_that_never_becomes_ready_is_diagnosed_masked_and_bounded(monkeypatch):
    site = "e2e-12345678-1-2609-sync-on"
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    cluster = Cluster(monkeypatch, _log("telemetry", missing=()))
    status = f"{site} status\n" + ("y" * 100 + "\n") * 600

    def never_ready(*_args, **_kwargs):
        raise TimeoutError(f"Deployment never ready. Last status: {status}")

    monkeypatch.setattr(sample, "wait_for_deployment_ready", never_ready)
    monkeypatch.setattr(sample, "_single_site_name", lambda _result: site)

    report = cluster.run("telemetry")

    assert report.startswith(
        f"Site '<site>': simulator deployment `{sample._SIMULATOR_DEPLOYMENT}` in `ns` never became Ready."
    )
    assert report.index("nodePressure=none") < report.index("[Readiness wait]\nDeployment never ready.")
    kept, marker = report.rsplit("\n", 1)
    assert marker == f"(diagnosis cut at {opcua.DIAGNOSTIC_CHARS} characters)"
    assert len(kept) <= opcua.DIAGNOSTIC_CHARS and "<secret> status" in kept and site not in report


def test_a_failed_client_delete_neither_replaces_the_failure_nor_skips_the_rest(monkeypatch):
    deleted, applied = [], []

    def delete(kind, _name, _namespace, *, wait):
        deleted.append(kind)
        if applied:
            raise FORBIDDEN

    def never_finishes(*_args, **_kwargs):
        raise TimeoutError("The roundtrip pod did not finish.")

    monkeypatch.setattr(sample, "delete_resource", delete)
    monkeypatch.setattr(sample, "apply_manifest", lambda _manifest: applied.append(1))
    monkeypatch.setattr(sample, "wait_for_pod_phase", never_finishes)
    monkeypatch.setattr(sample, "_single_site_name", lambda _result: "site")

    with pytest.raises(TimeoutError, match="did not finish"):
        sample.TestResourceSetBasicSample().test_unique_message_reaches_the_destination(None, "ns", None)

    assert deleted == ["pod", "serviceaccount", "pod", "serviceaccount"]


def test_a_refused_cleanup_after_a_successful_roundtrip_fails_once_every_delete_was_tried(monkeypatch):
    deleted, applied = [], []

    def delete(kind, _name, _namespace, *, wait):
        deleted.append(kind)
        if applied:
            raise FORBIDDEN

    monkeypatch.setattr(sample, "delete_resource", delete)
    monkeypatch.setattr(sample, "apply_manifest", applied.append)
    monkeypatch.setattr(sample, "wait_for_pod_phase", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(sample, "get_pod_logs", lambda *_args: applied[0])
    monkeypatch.setattr(sample, "_single_site_name", lambda _result: "site")

    with pytest.raises(type(FORBIDDEN)) as failure:
        sample.TestResourceSetBasicSample().test_unique_message_reaches_the_destination(None, "ns", None)

    assert failure.value is FORBIDDEN and deleted == ["pod", "serviceaccount", "pod", "serviceaccount"]


def _shell(tmp_path, check, head, rest, *, until=1000, wait="true", apk_exit=0, refused="none"):
    """Run the probe's shell with stand-ins, and return its output and the stand-ins' records.

    The subscriber records whether any publish came before it printed `head`, holds `rest`
    until `wait` holds, and exits 27. The clock reads 1000 and then one second more at each
    read. The broker refuses publishes to `refused`.
    """
    routes = check == "routes"
    manifest = mqtt_asset_probe_pod_manifest(
        name="probe", namespace="ns", token=TOKENS[check], run_seconds=600, deadline_seconds=900,
        watches=tuple(
            (item.asset, item.routed, f"nonce-{index}") if routes else (item.asset, item.source, "")
            for index, item in enumerate(ASSETS)
        ),
        publishes=tuple(
            (item.asset, item.source, probe_payload(f"nonce-{index}"))
            for index, item in enumerate(ASSETS) if routes
        ),
        publish_until_seconds=until, publish_seconds=2,
    )
    sent = "$(cat published 2>/dev/null | grep -c -- --message)"
    for name, body in {
        "apk": f'printf "%s\\n" "$@" > installed\necho {PRIVATE}\nexit {apk_exit}',
        "date": 'n=$(cat clock 2>/dev/null || echo 0)\necho $((n + 1)) > clock\necho $((1000 + n))',
        "stdbuf": 'echo "$1" > buffered\nshift\nexec "$@"',
        "timeout": 'echo "$1" >> limits\nshift\nexec "$@"',
        "mosquitto_pub": f'printf "%s\\n" "$@" >> published\ncase "$*" in *{refused}*) echo x;; esac',
        "mosquitto_sub": f'printf "%s\\n" "$@" > subscribed\nsleep 0.5\necho {sent} > early\n'
        f"cat head\ni=0; while ! {{ {wait}; }} && [ $i -lt 100 ]; do sleep 0.1; i=$((i + 1)); done\n"
        f"cat rest\necho {PRIVATE} >&2\nexit 27",
    }.items():
        (tmp_path / "bin").mkdir(exist_ok=True)
        write_executable(tmp_path / "bin" / name, f"#!/bin/sh\n{body}\n")
    for name, lines in (("head", head), ("rest", rest)):
        (tmp_path / name).write_text("".join(f"{line}\n" for line in lines), newline="\n")
    args = list(yaml.safe_load_all(manifest))[1]["spec"]["containers"][0]["args"][0]
    result = run_script(args, tmp_path, {}, shell_options=())
    assert result.returncode == 0, result.stderr
    output = result.stdout.splitlines()
    records = ("installed", "buffered", "limits", "published", "subscribed", "early", "clock")
    return output, {
        name: (tmp_path / name).read_text().splitlines() if (tmp_path / name).exists() else []
        for name in records
    }


def _message(topic, payload):
    return f"{topic} {payload.encode().hex()}"


@pytest.mark.parametrize("apk_exit", [0, 1], ids=["installed", "install-failed"])
def test_the_telemetry_shell_takes_nonempty_non_probe_messages_and_prints_closed_lines(
    tmp_path, apk_exit
):
    oven, boiler, external = (item.source for item in ASSETS)
    live = '{"Temperature":{"Value":21}}'
    head = ["Client null sending CONNECT", _message(oven, live), "Subscribed (mid: 1): 1, 1, 1"]
    rest = [
        f"Client null received PUBLISH (d0, q1, r0, m1, '{oven}', ... (28 bytes))",
        _message(boiler, probe_payload("run-0")),
        _message(boiler, '{"note":"siteopsProbe"}'),
        f"{boiler} ",
        _message("elsewhere", live),
        _message(external, live),
        "Client null sending DISCONNECT",
    ]

    lines, records = _shell(tmp_path, "telemetry", head, rest, apk_exit=apk_exit)

    assert {"mosquitto-clients", "coreutils"} <= set(records["installed"])
    if apk_exit:
        assert lines == ["PROBE install-failed"]
        return
    assert lines == [
        "CONNECT", f"TELEMETRY {NAMES[0]}", "Subscribed (mid: 1): 1, 1, 1", "ACKED 1",
        f"TELEMETRY {NAMES[2]}", "DISCONNECT", "PROBE exit 27",
    ]
    arguments = records["subscribed"]
    assert records["buffered"] == ["-oL"] and {"-d", "-R"} <= set(arguments)
    assert arguments[arguments.index("-F") + 1] == "%t %x"
    assert [arguments[i + 1] for i, value in enumerate(arguments) if value == "--topic"] == [
        item.source for item in ASSETS
    ]


def test_the_route_shell_publishes_after_the_grant_and_stops_once_every_nonce_arrived(tmp_path):
    oven, boiler, external = (item.routed for item in ASSETS)
    head = ["Client null sending CONNECT", "Subscribed (mid: 1): 1, 1, 1"]
    rest = [
        _message(oven, '{"Temperature":{"Value":21}}'),
        _message(oven, probe_payload("nonce-1")),
        _message(boiler, probe_payload("nonce-0")),
        _message(oven, probe_payload("nonce-0")),
        _message(external, probe_payload("nonce-2")),
        _message(boiler, probe_payload("nonce-1")),
        "Client null sending DISCONNECT",
    ]
    # The routed messages wait for the second round's first send, so the first round's
    # `PUBLISHED` lines are all printed before the filter stops the loop.
    second_round = '[ "$(cat published 2>/dev/null | grep -c -- --message)" -ge 4 ]'

    lines, records = _shell(
        tmp_path, "routes", head, rest, until=22, wait=second_round, refused=ASSETS[1].source
    )

    assert [line for line in lines if not line.startswith("PUBLISHED ")] == [
        "CONNECT", *head[1:], "ACKED 1", *(f"ROUTED {NAMES[index]}" for index in (0, 2, 1))
    ]
    assert {line for line in lines if line.startswith("PUBLISHED ")} == {
        f"PUBLISHED {NAMES[0]}", f"PUBLISHED {NAMES[2]}"
    }
    arguments = records["published"]
    sent = [(arguments[i + 1], arguments[i + 3]) for i, v in enumerate(arguments) if v == "--topic"]
    assert sent[:3] == [
        (item.source, probe_payload(f"nonce-{index}")) for index, item in enumerate(ASSETS)
    ]
    assert not {"-r", "--retain"} & set(arguments) and records["early"] == ["0"]
    # The filter stops the loop, which would otherwise send five rounds before its end.
    assert len(sent) <= 6 and records["limits"] == ["10"] * len(sent)


def test_the_route_shell_counts_only_sends_acknowledged_before_the_loop_ends(tmp_path):
    head = ["Client null sending CONNECT", "Subscribed (mid: 1): 1, 1, 1"]
    # The clock reads t0, ACKED, the loop test, after each of three sends, and the loop test.
    ended = '[ "$(cat clock)" -ge 7 ]'

    lines, records = _shell(
        tmp_path, "routes", head, ["Client null sending DISCONNECT"], until=5, wait=ended
    )

    assert lines == [
        "CONNECT", *head[1:], "ACKED 1", f"PUBLISHED {NAMES[0]}", f"PUBLISHED {NAMES[1]}",
        "DISCONNECT", "PROBE exit 27",
    ]
    assert records["published"].count("--message") == 3 and records["clock"] == ["7"]
