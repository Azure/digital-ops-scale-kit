"""Fast contracts for the OPC UA solution phase of the live suite.

The phase needs a live cluster, so these run its tests, its simulator fixture and its diagnostics
with kubectl replaced. The restart fixture of the resource set phase runs here too. Published output
is on, as in CI, unless a test says otherwise.
"""

import ast
import json
import subprocess
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest

from siteops.results import RunStatus
from tests.integration import test_opc_ua_solution_manifest as phase
from tests.integration import test_resource_set_samples_manifest as resource_set
from tests.integration.helpers import kube, opcua

PRIVATE = "private-cluster-value"
SITE = "e2e-12345678-1-2609-sync-on"
KUBECONFIG = "/private/kube/config"
GUID = "0b5d4c1e-2f3a-4b6c-8d9e-0f1a2b3c4d5e"
MASKER = Path(__file__).resolve().parents[1] / "scripts" / "mask-test-output.py"


@pytest.fixture(autouse=True)
def published(monkeypatch):
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    monkeypatch.setenv("SITEOPS_TEST_KUBECONFIG", KUBECONFIG)
    for name in (
        "MASK_RESOURCE_GROUPS", "MASK_VALUES", "MASK_VALUES_FILE", "SITE_OVERRIDES", "INTEGRATION_SELECTOR"
    ):
        monkeypatch.delenv(name, raising=False)


def _pod(*, name="opc-plc-000000-abc", phase_name="Running", restarts=6, conditions=()):
    terminated = {
        "reason": "OOMKilled", "exitCode": 137, "signal": 9, "message": PRIVATE,
        "startedAt": "2026-12-17T01:33:05Z", "finishedAt": "2026-12-17T01:33:15Z",
    }
    statuses = [] if phase_name == "Pending" else [{
        "name": "opc-plc", "restartCount": restarts, "ready": False,
        "state": {"waiting": {"reason": "CrashLoopBackOff", "message": PRIVATE}},
        "lastState": {"terminated": terminated},
    }]
    return {
        "metadata": {"name": name, "annotations": {"note": PRIVATE}},
        "spec": {"containers": [{"name": "opc-plc", "env": [{"name": "NOTE", "value": PRIVATE}]}]},
        "status": {
            "phase": phase_name, "qosClass": "Burstable", "message": PRIVATE,
            "conditions": list(conditions), "containerStatuses": statuses,
        },
    }


NODES = {"items": [{"metadata": {"name": PRIVATE}, "status": {"conditions": [
    {"type": "MemoryPressure", "status": "True", "message": PRIVATE},
]}}]}


def _cluster(monkeypatch, *, pods=None, logs="", selectors=None):
    """Answer the diagnostics' kubectl reads. A read given as an exception raises it."""

    def read_json(args, **_kwargs):
        if args[1] == "pods":
            if selectors is not None:
                selectors.append(args[args.index("-l") + 1])
            if isinstance(pods, BaseException):
                raise pods
            return {"items": [_pod()]} if pods is None else pods
        return NODES

    def read_text(args, **_kwargs):
        if args[0] == "logs":
            if "--previous" in args:
                return logs
            raise kube.KubectlError(PRIVATE, 1, f"Error from server (BadRequest): {PRIVATE}")
        return f"status of {SITE}"

    monkeypatch.setattr(opcua, "kubectl_list", read_json)
    monkeypatch.setattr(opcua, "kubectl_text", read_text)


@pytest.fixture(params=["opc-ua-solution", "resource-set-samples"])
def finish_phase(request, monkeypatch):
    """Run one simulator phase's restart fixture around an empty phase, with `pods` as kubectl's
    answer. Return the Deployment's name and each recorded property."""
    fixture, deployment, selector = {
        "opc-ua-solution": (
            phase.record_simulator_restarts, phase.SIMULATOR_DEPLOYMENT_NAME, phase.SIMULATOR_SELECTOR
        ),
        "resource-set-samples": (
            resource_set.record_simulator_restarts, resource_set._SIMULATOR_DEPLOYMENT,
            resource_set._SIMULATOR_SELECTOR,
        ),
    }[request.param]

    def finish(pods):
        calls, recorded = [], []

        def read(args, **_kwargs):
            calls.append(args)
            if isinstance(pods, BaseException):
                raise pods
            return {"items": pods}

        monkeypatch.setattr(kube, "kubectl_list", read)
        running = fixture.__wrapped__("namespace", lambda name, value: recorded.append((name, value)))
        next(running)
        assert calls == recorded == []
        with pytest.raises(StopIteration):
            next(running)
        assert calls == [["get", "pods", "-n", "namespace", "-l", selector]]
        return deployment, recorded

    return finish


def test_a_phase_whose_simulator_restarted_records_it_and_warns(finish_phase):
    pods = [_pod(name=PRIVATE, restarts=2), _pod(restarts=True)]

    with pytest.warns(UserWarning) as caught:
        deployment, [(name, value)] = finish_phase(pods)

    # The pod whose counter is not a number is not an observation of zero restarts.
    assert name == "simulator_restarts" and json.loads(value) == {
        "deployment": deployment, "pods": 2, "restarts": 2,
        "terminatedReasons": "OOMKilled(137):2", "unobserved": 1,
    }
    [warning] = [str(item.message) for item in caught]
    assert f"`{deployment}`" in warning and warning.endswith(
        ": pods=2, restarts=2, terminatedReasons=OOMKilled(137):2, unobserved=1."
    )
    assert PRIVATE not in value + warning


@pytest.mark.parametrize(("restarts", "phase_name"), [(1, "Running"), (0, "Pending")],
                         ids=["restarted", "unobserved"])
def test_a_restart_or_an_unobserved_pod_alone_is_a_warning(finish_phase, restarts, phase_name):
    with pytest.warns(UserWarning, match="restarts="):
        finish_phase([_pod(restarts=restarts, phase_name=phase_name)])


def test_a_simulator_without_a_restart_records_it_and_does_not_warn(finish_phase):
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        _, [(_, value)] = finish_phase([_pod(restarts=0)])

    assert json.loads(value)["restarts"] == json.loads(value)["unobserved"] == 0


def test_restarts_that_cannot_be_read_are_recorded_by_category_and_warn(finish_phase):
    refused = kube.KubectlError(PRIVATE, 1, f"Error from server (Forbidden): {PRIVATE}")

    with pytest.warns(UserWarning, match="unavailable=forbidden") as caught:
        deployment, [(_, value)] = finish_phase(refused)

    assert json.loads(value) == {"deployment": deployment, "unavailable": "forbidden"}
    assert PRIVATE not in str(caught[0].message)


@pytest.mark.parametrize("count", [0, 2])
def test_a_simulator_without_exactly_one_pod_is_a_warning(finish_phase, count):
    with pytest.warns(UserWarning, match=f"pods={count}, restarts=0, .*unobserved=0"):
        finish_phase([_pod(name=f"opc-plc-{index}", restarts=0) for index in range(count)])


@pytest.mark.parametrize("check", ["test_simulator_deployment_ready", "test_simulator_runs_the_recorded_image"])
def test_a_simulator_that_never_becomes_ready_reports_its_state(monkeypatch, check):
    selectors = []
    _cluster(monkeypatch, selectors=selectors)
    monkeypatch.setattr(phase, "site_names", lambda _result: [SITE])

    def never_ready(*_args, **_kwargs):
        raise TimeoutError(f"Deployment of {SITE} at {GUID} never ready. Last error: forbidden")

    monkeypatch.setattr(phase, "wait_for_deployment_ready", never_ready)

    with pytest.raises(pytest.fail.Exception) as failure:
        getattr(phase.TestOpcUaSolutionSimulatorRuntime(), check)(None, "namespace", None)

    message = str(failure.value)
    assert failure.value.__suppress_context__ and not failure.value.pytrace, "More than the message is printed."
    assert message.startswith("Site '<site>': simulator deployment `opc-plc-000000`")
    assert "lastState: terminated reason=OOMKilled exitCode=137" in message
    assert selectors == [phase.SIMULATOR_SELECTOR]
    assert SITE not in message and GUID not in message and PRIVATE not in message


# Eight simulator pods whose previous logs fill more than one bound, so a cut is certain.
CROWDED = {"items": [_pod(name=f"opc-plc-000000-{index}") for index in range(8)]}
LONG_LOG = "".join(f"log {index:03d} " + "z" * 280 + "\n" for index in range(40))


def _bounded_once(message: str) -> str:
    """The text a bounded message kept, after checking it carries one cut mark, at its end."""
    kept, marker = message.rsplit("\n", 1)
    assert marker == f"(diagnosis cut at {opcua.DIAGNOSTIC_CHARS} characters)"
    assert "(diagnosis cut at" not in kept and len(kept) <= opcua.DIAGNOSTIC_CHARS
    return kept


def _closed_first(message: str, wait: str, opened: str) -> None:
    """Every pod's state and the node pressure come before the wait's error, and that before the
    first open text, `opened`."""
    for index in range(8):
        assert f"Pod `opc-plc-000000-{index}`: phase=Running" in message
    pressure, error = message.index("nodePressure=MemoryPressure:1"), message.index(wait)
    assert pressure < error < message.index(opened)


def test_a_readiness_failure_keeps_the_closed_state_first_under_one_bound(monkeypatch):
    _cluster(monkeypatch, pods=CROWDED, logs=LONG_LOG)
    monkeypatch.setattr(phase, "site_names", lambda _result: [SITE])

    def never_ready(*_args, **_kwargs):
        raise TimeoutError(f"Deployment of {SITE} never ready. Last status: " + "y" * 2_000)

    monkeypatch.setattr(phase, "wait_for_deployment_ready", never_ready)

    with pytest.raises(pytest.fail.Exception) as failure:
        phase.TestOpcUaSolutionSimulatorRuntime().test_simulator_deployment_ready(
            None, "namespace", None
        )

    message = _bounded_once(str(failure.value))
    assert message.startswith("Site '<site>': simulator deployment `opc-plc-000000`")
    _closed_first(message, "[Readiness wait]\nDeployment of <secret> never ready.", "log 000 ")
    assert SITE not in message


@pytest.mark.parametrize("error", [
    subprocess.TimeoutExpired(["kubectl", "--kubeconfig", "<kubeconfig>", "get"], 30),
    FileNotFoundError(2, "No such file or directory", "kubectl"),
], ids=["kubectl-timeout", "kubectl-missing"])
def test_a_readiness_read_that_cannot_run_still_reports_the_simulator(monkeypatch, error):
    _cluster(monkeypatch)
    monkeypatch.setattr(phase, "site_names", lambda _result: [SITE])

    def cannot_run(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(phase, "wait_for_deployment_ready", cannot_run)

    with pytest.raises(pytest.fail.Exception) as failure:
        phase.TestOpcUaSolutionSimulatorRuntime().test_simulator_deployment_ready(
            None, "namespace", None
        )

    assert f"[Simulator pods matching `{phase.SIMULATOR_SELECTOR}`]" in str(failure.value)


def _subscriber(monkeypatch, *, poll, logs, deleted=None, reads=None, pods=None, simulator_logs=""):
    """Run the telemetry test with its subscriber pod failing as `poll` says, or succeeding when
    `poll` is None. A log read or a cleanup given as an exception raises it, and `reads` collects
    each log read's options. Return the failure the test raised."""
    selectors, applied = [], []
    _cluster(monkeypatch, selectors=selectors, pods=pods, logs=simulator_logs)
    monkeypatch.setattr(phase, "site_names", lambda _result: [SITE])
    monkeypatch.setattr(phase, "_telemetry_skip_reason", lambda *_args: None)
    monkeypatch.setattr(phase, "apply_manifest", lambda *_args, **_kwargs: applied.append(1))
    monkeypatch.setattr(phase, "time", SimpleNamespace(sleep=lambda _seconds: None))

    def delete(kind, *_args, **_kwargs):
        if deleted is not None:
            deleted.append(kind)
            if applied and kind == "pod":
                raise kube.KubectlError(PRIVATE, 1, f"Error from server (Forbidden): {PRIVATE}")

    def read_logs(*_args, **kwargs):
        if reads is not None:
            reads.append(kwargs)
        if isinstance(logs, BaseException):
            raise logs
        return logs

    def failed(*_args, **_kwargs):
        if poll is not None:
            raise poll

    monkeypatch.setattr(phase, "delete_resource", delete)
    monkeypatch.setattr(phase, "get_pod_logs", read_logs)
    monkeypatch.setattr(phase, "wait_for_pod_phase", failed)

    with pytest.raises((pytest.fail.Exception, AssertionError)) as failure:
        phase.TestOpcUaSolutionDataFlowing().test_oven_telemetry_observed_on_mqtt(
            None, "namespace", None, None
        )
    assert selectors == ([] if poll is None else [phase.SIMULATOR_SELECTOR])
    return str(failure.value)


def test_telemetry_that_never_reaches_the_broker_reports_the_simulator(monkeypatch):
    message = _subscriber(
        monkeypatch, poll=RuntimeError(f"Pod of {SITE} entered failure phase `Failed`."),
        logs=f"Timed out on {SITE}\n",
    )

    assert message.startswith("Site '<site>': MQTT subscriber pod did not Succeed.")
    assert "Subscriber pod logs:\nTimed out on <secret>" in message
    assert f"[Simulator pods matching `{phase.SIMULATOR_SELECTOR}`]" in message
    assert "Container `opc-plc`: restartCount=6 ready=false" in message
    assert SITE not in message and PRIVATE not in message


@pytest.mark.parametrize(("poll", "logs", "reported"), [
    (RuntimeError("failed"), kube.KubectlError(PRIVATE, 1, "Error from server (Forbidden): x"),
     "Subscriber pod logs:\n(subscriber log unavailable: forbidden)"),
    (RuntimeError("failed"), subprocess.TimeoutExpired(["kubectl", "logs"], 30),
     "Subscriber pod logs:\n(subscriber log unavailable: timeout)"),
    (subprocess.TimeoutExpired(["kubectl", "get"], 30), "Timed out\n",
     "Subscriber pod logs:\nTimed out"),
], ids=["log-refused", "log-timeout", "poll-timeout"])
def test_a_failed_subscriber_read_keeps_the_simulator_diagnosis(monkeypatch, poll, logs, reported):
    message = _subscriber(monkeypatch, poll=poll, logs=logs)

    assert reported in message and "Container `opc-plc`: restartCount=6" in message
    assert PRIVATE not in message


def test_a_telemetry_failure_keeps_the_closed_state_first_under_one_bound(monkeypatch):
    reads, line = [], f"retry {SITE} " + "z" * 90 + "\n"

    message = _subscriber(
        monkeypatch, poll=RuntimeError(f"Pod of {SITE} failed."), logs=line * 2000, reads=reads,
        pods=CROWDED, simulator_logs=LONG_LOG,
    )

    kept = _bounded_once(message)
    assert reads == [{"tail": phase.TestOpcUaSolutionDataFlowing.SUBSCRIBER_LOG_LINES}]
    _closed_first(kept, "[Subscriber wait]\nPod of <secret> failed.", "Subscriber pod logs:\nretry <secret> ")
    # Masked first, the subscriber log fills the bound to its last line end.
    assert opcua.DIAGNOSTIC_CHARS - len(line) < len(kept) and SITE not in message


def test_a_payload_that_is_not_json_is_reported_bounded_after_masking(monkeypatch):
    message = _subscriber(monkeypatch, poll=None, logs=f"{SITE} " * 20_000)

    kept = _bounded_once(message)
    assert kept.startswith("Site '<site>': MQTT payload is not valid JSON")
    # One line, so the bound cuts it at the bound itself, after masking.
    assert len(kept) == opcua.DIAGNOSTIC_CHARS and SITE not in message


def test_a_payload_with_a_byte_that_is_not_utf_8_is_not_telemetry(monkeypatch):
    message = _subscriber(monkeypatch, poll=None, logs='{"Temperature": {"Value": "\ufffd"}}\n')

    assert "MQTT payload is not valid JSON: it holds U+FFFD, which stands for a byte that is not UTF-8." in message


def test_a_payload_without_an_expected_key_counts_the_others_without_naming_them(monkeypatch):
    message = _subscriber(monkeypatch, poll=None, logs=json.dumps({PRIVATE: 1, "other": 2}) + "\n")

    assert "observed 2 other keys." in message and PRIVATE not in message


@pytest.mark.parametrize("module", [phase, resource_set], ids=["opc-ua-solution", "resource-set-samples"])
def test_no_failure_in_an_except_block_prints_the_error_it_handles(module):
    """A failure raised there needs `fail_unchained`, or a long traceback prints the handled error whole."""
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    chained = [
        call.lineno for handler in ast.walk(tree) if isinstance(handler, ast.ExceptHandler)
        for call in ast.walk(handler)
        if isinstance(call, ast.Call) and ast.unparse(call.func) == "pytest.fail"
    ]
    assert not chained, f"Lines {chained} raise a chained failure."


def _answer(monkeypatch, document):
    """Make every kubectl call exit 0 and print `document` as JSON."""
    stdout = json.dumps(document).encode()
    monkeypatch.setattr(kube, "subprocess", SimpleNamespace(
        run=lambda args, **kwargs: SimpleNamespace(returncode=0, stdout=stdout, stderr=b""),
        TimeoutExpired=subprocess.TimeoutExpired,
    ))
    monkeypatch.setattr(phase, "site_names", lambda _result: [SITE])
    monkeypatch.setattr(phase, "_opcua_connector_version", lambda *_args: "1.0.0")


def test_a_list_in_place_of_the_dataflow_is_unreadable_rather_than_not_enabled(monkeypatch):
    _answer(monkeypatch, {"kind": "List", "metadata": {}, "items": []})

    with pytest.raises(pytest.fail.Exception, match=r"not retrievable in `ns` \(unreadable output\)"):
        phase.TestOpcUaSolutionDataflowRuntime().test_dataflow_cr_present_on_cluster(None, "ns", None)


def test_one_resource_in_place_of_the_templates_is_unreadable_rather_than_none(monkeypatch):
    _answer(monkeypatch, {"kind": "ConnectorTemplate", "metadata": {"name": "x"}})

    with pytest.raises(pytest.fail.Exception, match=r"not retrievable in `ns` \(unreadable output\)"):
        phase.TestOpcUaConnectorTemplate().test_connector_template_present_on_cluster(
            None, "ns", None, None
        )


@pytest.mark.parametrize("terminating", [True, False], ids=["terminating", "serving"])
def test_only_an_old_pod_that_is_not_shutting_down_fails_the_image_check(monkeypatch, terminating):
    """A completed rollout leaves the old pod in phase `Running` until its containers stop."""
    labels = {"app.kubernetes.io/component": "opcplc-000000"}
    images = {"new": phase._recorded_simulator_image(), "old": "mcr.microsoft.com/iotedge/opc-plc:2.12.48"}
    pods = [
        {"metadata": {"name": name}, "spec": {"containers": [{"image": image}]}, "status": {"phase": "Running"}}
        for name, image in images.items()
    ]
    if terminating:
        pods[1]["metadata"]["deletionTimestamp"] = "2026-12-22T18:00:00Z"
    counts = dict.fromkeys(("replicas", "updatedReplicas", "readyReplicas", "availableReplicas"), 1)
    deployment = {
        "metadata": {"name": "opc-plc-000000", "generation": 2},
        "spec": {"replicas": 1, "selector": {"matchLabels": labels},
                 "template": {"spec": {"containers": [{"image": images["new"]}]}}},
        "status": {"observedGeneration": 2, **counts},
    }
    monkeypatch.setattr(phase, "site_names", lambda _result: [SITE])
    monkeypatch.setattr(kube, "kubectl_json", lambda args, **_kwargs: (
        {"items": pods} if args[1] == "pods" else deployment
    ))

    def check():
        phase.TestOpcUaSolutionSimulatorRuntime().test_simulator_runs_the_recorded_image(None, "ns", None)

    if terminating:
        check()
    else:
        with pytest.raises(AssertionError, match="the running simulator pods use"):
            check()


def test_a_cleanup_that_fails_after_a_failure_keeps_the_failure(monkeypatch):
    deleted = []

    message = _subscriber(monkeypatch, poll=RuntimeError("failed"), logs="", deleted=deleted)

    assert message.startswith("Site '<site>': MQTT subscriber pod did not Succeed.")
    assert deleted == ["pod", "pod", "serviceaccount"]


@pytest.mark.parametrize(("first", "second", "changed"), [
    ({"name": "eh-private", "namespace": "ns-private"},
     {"name": "eh-renamed", "namespace": "ns-private"}, "['name']"),
    ({"name": "eh-private", "namespace": None}, {"name": "eh-private"}, "['namespace']"),
], ids=["renamed", "null-dropped"])
def test_a_changed_event_hub_output_names_the_changed_keys_only(
    monkeypatch, first, second, changed
):
    outputs = {"first": first, "second": second}
    monkeypatch.setattr(phase, "site_names", lambda _result: [SITE])
    monkeypatch.setattr(
        phase, "find_step", lambda result, *_args: "first" if result == "first" else "second"
    )
    monkeypatch.setattr(phase, "assert_output_exists", lambda step, _key: outputs[step])
    redeployed = SimpleNamespace(status=RunStatus.SUCCEEDED)
    orchestrator = SimpleNamespace(deploy=lambda **_kwargs: redeployed)

    with pytest.raises(pytest.fail.Exception) as failure:
        phase.TestOpcUaSolutionIdempotency().test_redeploy_preserves_outputs(
            orchestrator, None, "first"
        )

    message = str(failure.value)
    assert f"Site '<site>': eventHub output changed on redeploy in {changed}." in message
    assert "eh-private" not in message and "ns-private" not in message and SITE not in message


def _diagnose(*, connector=False):
    """The simulator's sections, and the connector's queries when asked, composed as a failure
    composes them."""
    closed, logs = opcua.simulator_sections("namespace", "app=simulator", SITE)
    queries = opcua.connector_queries("oven", "flow", "namespace", "device", SITE) if connector else ""
    return opcua.compose_diagnosis(closed, queries, logs)


def test_simulator_status_reports_container_state_and_bounded_logs(monkeypatch):
    spaced = " ".join(["word"] * 80)
    # Scrubbed before the cut, the GUID fits within the bound, so the line stays whole.
    straddling = "a " * 140 + GUID
    previous = "".join(f"line {index}\n" for index in range(100)) + "".join([
        f"connected to {SITE} with {KUBECONFIG}\n",
        straddling + "\n",
        spaced + "\n",
        "y" * 400 + "\n",
    ])
    _cluster(monkeypatch, logs=previous)

    status = _diagnose()

    assert "Pod `opc-plc-000000-abc`: phase=Running qosClass=Burstable" in status
    assert "Container `opc-plc`: restartCount=6 ready=false" in status
    assert "state: waiting reason=CrashLoopBackOff" in status
    assert (
        "lastState: terminated reason=OOMKilled exitCode=137 signal=9 "
        "startedAt=2026-12-17T01:33:05Z finishedAt=2026-12-17T01:33:15Z"
    ) in status
    assert "(current log unavailable: bad request)" in status
    assert "nodePressure=MemoryPressure:1" in status
    for value in (PRIVATE, SITE, KUBECONFIG, GUID[:8]):
        assert value not in status
    kept = status.split(", previous log, last 40 lines:\n", 1)[1].split("\nPod `", 1)[0].splitlines()
    assert len(kept) == opcua.SIMULATOR_LOG_LINES and kept[0] == "line 64"
    assert kept[-4] == "connected to <secret> with <secret>"
    assert kept[-3] == "a " * 140 + "<guid>"
    # A cut keeps whole words where the line has a space, and marks where it cut.
    assert kept[-2] == " ".join(["word"] * 60) + "..." and kept[-1] == "y" * 300 + "..."


def test_a_cut_log_line_never_leaves_part_of_a_configured_group(monkeypatch):
    group = "rg-munich-private-7"
    monkeypatch.setenv("MASK_RESOURCE_GROUPS", group)
    # No space to cut at, and the group straddles the bound.
    _cluster(monkeypatch, logs="x" * 290 + group + "y" * 40 + "\n")

    status = _diagnose()
    masked = subprocess.run(
        [sys.executable, str(MASKER), "stream"], input=status + "\n",
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout

    assert "x" * 290 in masked and "rg-munich" not in masked


def test_a_cut_log_line_never_leaves_part_of_a_values_file_name(monkeypatch, tmp_path):
    """A name that a test added to the values file is masked before the cut, so no part of it is left
    that the job log's masker could not recognize."""
    values = tmp_path / "mask-values"
    values.write_text("stplantedaccount7\n", encoding="utf-8")
    monkeypatch.setenv("MASK_VALUES_FILE", str(values))
    # No space to cut at, and the name straddles the bound.
    _cluster(monkeypatch, logs="x" * 290 + "stplantedaccount7" + "y" * 40 + "\n")

    status = _diagnose()
    masked = subprocess.run(
        [sys.executable, str(MASKER), "stream"], input=status + "\n",
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout

    assert "x" * 290 in masked and "stplanted" not in status and "stplanted" not in masked


def test_a_cut_log_line_never_leaves_part_of_a_credential(monkeypatch):
    monkeypatch.setenv("MASK_VALUES", "account")
    # The configured value is part of the key's keyword, and the key straddles the bound.
    _cluster(monkeypatch, logs="x" * 280 + "AccountKey=" + "private-key-value-" * 3 + "\n")

    status = _diagnose()
    masked = subprocess.run(
        [sys.executable, str(MASKER), "stream"], input=status + "\n",
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout

    assert "x" * 280 in masked and "private" not in status and "private" not in masked


def test_a_cut_log_line_never_leaves_part_of_a_guid_inside_an_address(monkeypatch):
    # The engine's bounded GUID rule misses a GUID inside a word, and the line is cut after it.
    _cluster(monkeypatch, logs="x" * 287 + f":alice@rg{GUID}.contoso.com\n")

    status = _diagnose()
    masked = subprocess.run(
        [sys.executable, str(MASKER), "stream"], input=status + "\n",
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout

    assert "x" * 287 in masked and "rg0b5" not in status and "rg0b5" not in masked


def test_an_undecodable_log_line_keeps_the_rest_of_the_diagnosis(monkeypatch, tmp_path):
    """A real stand-in process answers each read, so the log reaches the real decoding."""
    for name, data in (("pods", json.dumps({"items": [_pod()]}).encode()),
                       ("nodes", json.dumps(NODES).encode()), ("logs", b"connected \x81 to plc\n")):
        (tmp_path / name).write_bytes(data)
    script = tmp_path / "kubectl.py"
    script.write_text(
        "import pathlib, sys\n"
        "kind = next(k for k in ('logs', 'pods', 'nodes') if k in sys.argv)\n"
        "sys.stdout.buffer.write((pathlib.Path(__file__).parent / kind).read_bytes())\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(kube, "_kubectl_base", lambda: [sys.executable, str(script)])

    status = _diagnose()

    assert "connected \ufffd to plc" in status and "unavailable" not in status
    assert "nodePressure=MemoryPressure:1" in status


@pytest.mark.parametrize("dump", ["simulator", "connector"])
def test_the_whole_diagnosis_is_bounded_and_cut_at_a_line_end(monkeypatch, dump):
    log = "".join(f"log {index:03d} " + "z" * 280 + "\n" for index in range(40))
    _cluster(monkeypatch, pods={"items": [_pod(name=f"opc-plc-{index}") for index in range(8)]}, logs=log)

    def diagnose():
        return _diagnose(connector=dump == "connector")

    bound = opcua.DIAGNOSTIC_CHARS
    monkeypatch.setattr(opcua, "DIAGNOSTIC_CHARS", 10**9)
    whole = diagnose()
    monkeypatch.setattr(opcua, "DIAGNOSTIC_CHARS", bound)
    cut = diagnose()

    kept, marker = cut.rsplit("\n", 1)
    assert len(whole) > bound >= len(kept) and marker == f"(diagnosis cut at {bound} characters)"
    assert whole.startswith(kept + "\n")


def test_simulator_status_keeps_node_pressure_when_pods_cannot_be_read(monkeypatch):
    refused = kube.KubectlError(PRIVATE, 1, f"Error from server (Forbidden): {KUBECONFIG}")
    _cluster(monkeypatch, pods=refused)

    status = _diagnose()

    assert status.splitlines()[1:] == [
        "(pods unavailable: forbidden)", "[Node pressure]", "nodePressure=MemoryPressure:1",
    ]


def test_simulator_status_reports_why_a_pod_is_pending(monkeypatch):
    conditions = [
        {"type": "PodScheduled", "status": "False", "reason": "Unschedulable", "message": PRIVATE},
        {"type": "Initialized", "status": "True"},
    ]
    _cluster(monkeypatch, pods={"items": [_pod(phase_name="Pending", conditions=conditions)]})

    status = _diagnose()

    assert "Pod `opc-plc-000000-abc`: phase=Pending qosClass=Burstable" in status
    assert "  conditions: PodScheduled=False(Unschedulable)" in status
    assert PRIVATE not in status and "Initialized" not in status


def test_connector_status_reports_refused_reads_by_category(monkeypatch):
    def refused(*_args, **_kwargs):
        raise kube.KubectlError(PRIVATE, 1, f"Error from server (Forbidden): {KUBECONFIG}")

    monkeypatch.setattr(opcua, "kubectl_text", refused)
    monkeypatch.setattr(opcua, "kubectl_list", refused)

    status = opcua.connector_queries("oven", "flow", "namespace", "device", SITE)

    assert "(cluster-wide query failed: forbidden. Fallback also failed: forbidden)" in status
    assert "(diagnostic query failed: forbidden)" in status
    assert "[Simulator pods" not in status
    assert PRIVATE not in status and KUBECONFIG not in status
