"""Unit tests for `tests.integration.helpers.kube.wait_for_cr_health`.

The health assertion is what makes a live run evidence that a dataflow works
rather than evidence that ARM accepted it, and every defect in it costs a full
end-to-end round trip to observe. Its logic is held here instead.

The contract it implements is the AIO controller's: it aggregates per-instance
reports and patches `status.healthState`, where `status` is one of `Available`,
`Degraded`, `Unavailable`, or `Unknown`. The block is absent until the first
patch, which lags a successful deploy by up to about two minutes.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from siteops import sanitize
from tests.integration import test_enable_secretsync_manifest as enable_secretsync
from tests.integration import test_sync_secrets_manifest as sync_secrets
from tests.integration.helpers import kube

MASKER = Path(__file__).resolve().parents[1] / "scripts" / "mask-test-output.py"


def _cr(status: str | None = None, **fields):
    """A projected resource carrying the given health status, or none at all."""
    if status is None and not fields:
        return {"metadata": {"name": "flow"}, "status": {}}
    health = {"status": status, **fields} if status is not None else dict(fields)
    return {"metadata": {"name": "flow"}, "status": {"healthState": health}}


@pytest.fixture(autouse=True)
def fast_clock(monkeypatch):
    """Advance time quickly so no budget can turn a failure into a hang.

    `wait_for_cr_health` takes its default timeout as a default argument, which
    binds at import and cannot be monkeypatched. A test that forgets to pass a
    small budget would otherwise poll for the real one. Advancing the clock
    instead of shrinking the budget keeps the real constant readable, so the
    tests that assert on its value still see it.
    """
    clock = {"now": 0.0}

    def monotonic():
        clock["now"] += 1.0
        return clock["now"]

    monkeypatch.setattr(kube.time, "monotonic", monotonic)
    monkeypatch.setattr(kube.time, "sleep", lambda _seconds: None)


@pytest.fixture
def no_sleep():
    """Retained for readability at call sites. The clock is already stubbed."""
    return None


# A small explicit budget, paired with the fast clock above. Ten stubbed
# seconds is longer than any test needs to observe a settled status and short
# enough that a timeout path resolves immediately.
_BUDGET = {"timeout": 10, "interval": 0}


def test_cleanup_delete_can_opt_out_of_waiting(monkeypatch):
    captured = {}

    def run(args, **kwargs):
        captured["args"] = args
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(kube.subprocess, "run", run)

    kube.delete_resource("pod", "probe", "ns", wait=False)

    assert "--wait=false" in captured["args"]


def test_cleanup_delete_waits_by_default(monkeypatch):
    captured = {}

    def run(args, **kwargs):
        captured["args"] = args
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(kube.subprocess, "run", run)

    kube.delete_resource("pod", "probe", "ns")

    assert "--wait=false" not in captured["args"]


def test_job_wait_requires_the_complete_condition(monkeypatch):
    captured = {}

    def run(args, **kwargs):
        captured["args"] = args
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(kube.subprocess, "run", run)
    monkeypatch.setattr(
        kube,
        "kubectl_json",
        lambda args, **_kwargs: {"metadata": {"name": "trust"}},
    )

    result = kube.wait_for_job_complete("trust", "ns", timeout=15)

    assert result["metadata"]["name"] == "trust"
    assert "--for=condition=complete" in captured["args"]
    assert "--timeout=15s" in captured["args"]


def test_wait_for_cr_deleted_polls_until_not_found(monkeypatch):
    responses = [
        {"metadata": {"name": "flow"}},
        kube.KubectlError(
            "not found",
            1,
            "Error from server (NotFound): dataflows flow not found",
        ),
    ]

    def read(*_args, **_kwargs):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(kube, "kubectl_json", read)

    kube.wait_for_cr_deleted(
        "dataflows",
        "flow",
        "ns",
        timeout=10,
        interval=0,
    )

    assert responses == []


def test_wait_for_cr_deleted_reports_a_resource_that_remains(monkeypatch):
    monkeypatch.setattr(
        kube,
        "kubectl_json",
        lambda *_args, **_kwargs: {"metadata": {"name": "flow"}},
    )

    with pytest.raises(kube.KubectlError, match="still exists"):
        kube.wait_for_cr_deleted(
            "dataflows",
            "flow",
            "ns",
            timeout=3,
            interval=0,
        )


def test_available_returns_the_health_block(monkeypatch, no_sleep):
    monkeypatch.setattr(kube, "wait_for_cr", lambda *a, **k: _cr("Available", reasonCode="Ok"))

    health = kube.wait_for_cr_health("dataflows", "flow", "ns", **_BUDGET)

    assert health["status"] == "Available"


def test_status_is_compared_case_insensitively(monkeypatch, no_sleep):
    """The controller's own test compares case-insensitively, so this matches it."""
    monkeypatch.setattr(kube, "wait_for_cr", lambda *a, **k: _cr("available"))

    health = kube.wait_for_cr_health("dataflows", "flow", "ns", **_BUDGET)

    assert health["status"] == "available"


def test_polls_until_health_becomes_available(monkeypatch, no_sleep):
    """Health lags a deploy, so an early unhealthy reading is not a failure."""
    readings = [_cr(), _cr("Unknown"), _cr("Degraded"), _cr("Available")]
    calls = {"n": 0}

    def _next(*_args, **_kwargs):
        cr = readings[min(calls["n"], len(readings) - 1)]
        calls["n"] += 1
        return cr

    monkeypatch.setattr(kube, "wait_for_cr", _next)

    health = kube.wait_for_cr_health("dataflows", "flow", "ns", **_BUDGET)
    assert health["status"] == "Available"
    assert calls["n"] == len(readings), "stopped polling before health settled"


def _failed_read(category, stderr=""):
    return kube.KubectlError("'flow' did not appear.", 1, stderr, category)


def test_a_read_that_times_out_does_not_end_the_health_wait(monkeypatch, no_sleep):
    readings = iter([_failed_read("timeout"), _cr("Unknown"), _failed_read("timeout"), _cr("Available")])

    def read(*_args, **_kwargs):
        reading = next(readings)
        if isinstance(reading, Exception):
            raise reading
        return reading

    monkeypatch.setattr(kube, "wait_for_cr", read)
    assert kube.wait_for_cr_health("dataflows", "flow", "ns", **_BUDGET)["status"] == "Available"


@pytest.mark.parametrize("category,stderr,reads", [
    ("timeout", "", range(3, 11)), (None, "Error from server (Forbidden): no", [1]),
], ids=["times out until the budget ends", "refused"])
def test_a_health_wait_that_cannot_read_raises_the_read_error(monkeypatch, no_sleep, category, stderr, reads):
    calls = []

    def read(*_args, **_kwargs):
        calls.append(1)
        raise _failed_read(category, stderr)

    monkeypatch.setattr(kube, "wait_for_cr", read)
    with pytest.raises(kube.KubectlError, match="did not appear"):
        kube.wait_for_cr_health("dataflows", "flow", "ns", **_BUDGET)
    assert len(calls) in reads


def test_unhealthy_reports_the_reason_and_message(monkeypatch, no_sleep):
    """The reason and message are what name the underlying fault."""
    monkeypatch.setattr(
        kube,
        "wait_for_cr",
        lambda *a, **k: _cr(
            "Unavailable",
            reasonCode="EndpointUnreachable",
            message="could not connect to the configured host",
        ),
    )

    with pytest.raises(AssertionError) as excinfo:
        kube.wait_for_cr_health("dataflows", "flow", "ns", **_BUDGET)

    message = str(excinfo.value)
    assert "Unavailable" in message
    assert "EndpointUnreachable" in message
    assert "could not connect to the configured host" in message


def test_health_timeout_appends_allowlisted_runtime_summary(
    monkeypatch,
    no_sleep,
):
    monkeypatch.setattr(kube, "wait_for_cr", lambda *a, **k: _cr())

    with pytest.raises(AssertionError) as excinfo:
        kube.wait_for_cr_health(
            "dataflows",
            "flow",
            "ns",
            diagnostics=lambda: (
                "Runtime summary: profilePods=0, podPhases=Pending:1."
            ),
            **_BUDGET,
        )

    assert "profilePods=0" in str(excinfo.value)


def test_runtime_summary_contains_counts_without_names_or_messages(monkeypatch):
    private_name = "private-profile-pod"
    private_message = "private node could not schedule private workload"

    def read(args, **_kwargs):
        if args[1] == "pods":
            return {
                "items": [
                    {
                        "metadata": {
                            "name": private_name,
                            "labels": {"profile": "catalog-profile"},
                        },
                        "status": {
                            "phase": "Pending",
                            "conditions": [
                                {"reason": "Unschedulable"},
                            ],
                            "containerStatuses": [
                                {
                                    "state": {
                                        "waiting": {
                                            "reason": "ImagePullBackOff",
                                            "message": private_message,
                                        }
                                    }
                                }
                            ],
                        },
                    }
                ]
            }
        return {
            "items": [
                {
                    "type": "Warning",
                    "reason": "FailedScheduling",
                    "message": private_message,
                }
            ]
        }

    monkeypatch.setattr(kube, "kubectl_json", read)

    summary = kube.dataflow_runtime_summary(
        "catalog-profile",
        "namespace",
    )

    assert "profilePods=1" in summary
    assert "Pending:1" in summary
    assert "unschedulablePods=1" in summary
    assert "ImagePullBackOff:1" in summary
    assert "FailedScheduling:1" in summary
    assert private_name not in summary
    assert private_message not in summary


def test_runtime_summary_maps_unrecognized_reasons_to_other(monkeypatch):
    private_reason = "private-profile-name"

    def read(args, **_kwargs):
        if args[1] == "pods":
            return {
                "items": [
                    {
                        "metadata": {},
                        "status": {
                            "phase": private_reason,
                            "containerStatuses": [
                                {
                                    "state": {
                                        "waiting": {
                                            "reason": private_reason,
                                        }
                                    }
                                }
                            ],
                        },
                    }
                ]
            }
        return {
            "items": [
                {
                    "type": "Warning",
                    "reason": private_reason,
                }
            ]
        }

    monkeypatch.setattr(kube, "kubectl_json", read)

    summary = kube.dataflow_runtime_summary(
        "catalog-profile",
        "namespace",
    )

    assert private_reason not in summary
    assert "podPhases=Other:1" in summary
    assert "waitingReasons=Other:1" in summary
    assert "warningEvents=Other:1" in summary


def test_runtime_summary_counts_last_terminations_and_node_pressure(monkeypatch):
    """A restart's reason and exit code tell a memory kill from a crash, without free text."""
    private = "private-node-or-message"

    def restarted(reason, exit_code):
        terminated = {"reason": reason, "exitCode": exit_code, "message": private}
        return {"state": {"running": {}}, "lastState": {"terminated": terminated}}

    lists = {
        "pods": {"items": [{
            "metadata": {"name": private},
            "status": {
                "phase": "Running",
                "containerStatuses": [
                    restarted("OOMKilled", 137),
                    restarted("Error", 139),
                    restarted(private, 1),
                    restarted("Error", "137"),
                    {"state": {"running": {}}, "lastState": {}},
                ],
            },
        }]},
        "events": {"items": []},
        "nodes": {"items": [{
            "metadata": {"name": private},
            "status": {"conditions": [
                {"type": "MemoryPressure", "status": "True", "message": private},
                {"type": "DiskPressure", "status": "False"},
                {"type": private, "status": "True"},
                {"type": "Ready", "status": "True"},
            ]},
        }]},
    }
    monkeypatch.setattr(kube, "kubectl_json", lambda args, **_kwargs: lists[args[1]])

    summary = kube.dataflow_runtime_summary("catalog-profile", "namespace")

    assert "terminatedReasons=Error:1,Error(139):1,OOMKilled(137):1,Other(1):1," in summary
    assert summary.endswith(", nodePressure=MemoryPressure:1.")
    assert private not in summary


def test_runtime_summary_reports_nodes_it_cannot_read_as_unavailable(monkeypatch):
    """A namespaced binding cannot list nodes, and the rest of the summary still reports."""

    def read(args, **_kwargs):
        if args[1] == "nodes":
            raise kube.KubectlError("forbidden", 1, "Error from server (Forbidden): nodes")
        return {"items": []}

    monkeypatch.setattr(kube, "kubectl_json", read)

    summary = kube.dataflow_runtime_summary("catalog-profile", "namespace")

    assert summary.startswith("Runtime summary: profilePods=0, podPhases=none,")
    assert summary.endswith(", nodePressure=unavailable.")


@pytest.mark.parametrize(("terminated", "counted"), [
    ({"reason": "Error", "exitCode": 0}, "Error(0):1"),
    ({"reason": "Error", "exitCode": 255}, "Error(255):1"),
    ({"reason": "Error", "exitCode": True}, "Error:1"),
    ({"reason": "Error", "exitCode": -1}, "Error:1"),
    ({"reason": "Error", "exitCode": 256}, "Error:1"),
    ({}, "none"),
], ids=["zero", "highest", "bool", "negative", "too-large", "empty"])
def test_a_last_termination_keeps_only_exit_codes_a_process_returns(terminated, counted):
    container = {"lastState": {"terminated": terminated}}
    pods = {"items": [{"status": {"containerStatuses": [container]}}]}

    summary = kube.runtime_summary(pods, {"items": []}, "profile", {"items": []})

    assert f"terminatedReasons={counted}," in summary


_PRIVATE = "private-cluster-value"
_KUBECONFIG = "/private/kube/config"
_REFUSED = kube.KubectlError(_PRIVATE, 1, f"Error from server (Forbidden): {_PRIVATE}")


@pytest.mark.parametrize("wait", [
    lambda: kube.wait_for_deployment_ready("simulator", "ns", timeout=10, interval=0),
    lambda: kube.wait_for_service_endpoints("simulator", "ns", timeout=10, interval=0),
    lambda: kube.wait_for_pod_phase("probe", "ns", timeout=10, interval=0),
], ids=["deployment", "service", "pod"])
def test_a_poll_that_times_out_names_the_last_read_error_by_category(monkeypatch, wait):
    def refused(*_args, **_kwargs):
        raise _REFUSED

    monkeypatch.setattr(kube, "kubectl_json", refused)

    with pytest.raises(TimeoutError) as timeout:
        wait()

    assert "kubectl error during poll: forbidden" in str(timeout.value)
    assert _PRIVATE not in str(timeout.value)


# Every kubectl call that turns a failed exit into a KubectlError.
_FAILING_CALLS = pytest.mark.parametrize("call", [
    lambda: kube.kubectl_json(["get", "pods", "-n", "ns"]),
    lambda: kube.kubectl_text(["get", "pods", "-n", "ns"]),
    lambda: kube.apply_manifest("kind: ConfigMap\n"),
    lambda: kube.delete_resource("job", "trust", "ns"),
    lambda: kube.wait_for_job_complete("trust", "ns", timeout=1),
], ids=["json", "text", "apply", "delete", "wait-for-job"])


@_FAILING_CALLS
def test_kubectl_failures_carry_scrubbed_text_when_output_is_published(monkeypatch, call):
    guid = "0b5d4c1e-2f3a-4b6c-8d9e-0f1a2b3c4d5e"
    stderr = f"error: open {_KUBECONFIG}: denied for {guid}"
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    monkeypatch.setenv("SITEOPS_TEST_KUBECONFIG", _KUBECONFIG)
    monkeypatch.setattr(kube, "subprocess", SimpleNamespace(
        run=lambda args, **kwargs: SimpleNamespace(returncode=1, stdout=b"", stderr=stderr.encode()),
        TimeoutExpired=subprocess.TimeoutExpired,
    ))

    with pytest.raises(kube.KubectlError) as failure:
        call()

    assert str(failure.value).endswith("(exit 1): error: open <secret>: denied for <guid>")
    assert failure.value.stderr == stderr


def test_a_kubectl_timeout_names_the_command_without_its_kubeconfig(monkeypatch):
    monkeypatch.setenv("SITEOPS_TEST_KUBECONFIG", _KUBECONFIG)

    def run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(
        kube, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
    )

    with pytest.raises(kube.KubectlError) as timeout:
        kube.kubectl_text(["logs", "pod", "-n", "ns"])

    assert kube.error_category(timeout.value) == "timeout"
    assert _KUBECONFIG not in str(timeout.value) and "<kubeconfig>" in str(timeout.value)


# The last line kubectl printed when its own limit expired, recorded from v1.27.1 and v1.36.1 against
# a listener that never answers and one that stops partway through its answer.
_LIMITS = {
    "no-answer": "Unable to connect to the server: net/http: request canceled "
                 "(Client.Timeout exceeded while awaiting headers)",
    "no-answer-context": "Unable to connect to the server: context deadline exceeded",
    "partial-answer": "error: unexpected error when reading response body. Please retry. Original error: "
                      "net/http: request canceled (Client.Timeout or context cancellation while reading body)",
    "partial-answer-connection": "error: unexpected error when reading response body. Please retry. Original "
                                 "error: read tcp 127.0.0.1:50454->127.0.0.1:50443: use of closed network "
                                 "connection (Client.Timeout or context cancellation while reading body)",
    "partial-log": "error: context deadline exceeded",
    "apply": 'error: error validating "STDIN": error validating data: failed to download openapi: Get '
             '"http://127.0.0.1:50443/openapi/v2?timeout=10s": context deadline exceeded; if you choose to '
             "ignore these errors, turn validation off with --validate=false",
    "wait": "error: timed out waiting for the condition on jobs/trust",
    # The reasons `Timeout` and `ServerTimeout` of the Kubernetes API, apimachinery `StatusReason`.
    "server-timeout": "Error from server (Timeout): request did not complete within requested timeout",
    "server-busy": "Error from server (ServerTimeout): The get operation against secrets could not be "
                   "completed at this time, please try again.",
}
# kubectl logs each request it repeats, and then prints the error it failed with.
_RETRIED = (
    'E1222 18:52:46.319382   31956 memcache.go:265] "Unhandled Error" err="couldn\'t get current server API '
    'group list: Get \\"http://127.0.0.1:50443/api?timeout=10s\\": context deadline exceeded '
    '(Client.Timeout exceeded while awaiting headers)"\n'
)


@pytest.mark.parametrize("line", _LIMITS.values(), ids=_LIMITS.keys())
def test_a_limit_that_kubectl_or_the_server_reached_first_reads_as_a_timeout(line):
    assert kube.error_category(kube.KubectlError("", 1, f"{_RETRIED}{line}\n")) == "timeout"


@pytest.mark.parametrize(("line", "category"), [
    ("Error from server (Forbidden): secrets is forbidden", "forbidden"),
    ("The connection to the server 127.0.0.1:50443 was refused - did you specify the right host or port?",
     "failed"),
    ("Error from server (InternalError): failed calling webhook: context deadline exceeded\n"
     "error: context deadline exceeded", "failed"),
], ids=["forbidden", "refused", "webhook"])
def test_a_timeout_that_is_not_the_final_error_does_not_name_it(line, category):
    assert kube.error_category(kube.KubectlError("", 1, _RETRIED + line)) == category


def _replies(monkeypatch, *replies):
    """Answer each kubectl call with the next reply, and the last one from then on. A reply is a
    document, a string as the error output of a failed call, or None for a call that never ends.
    Return the calls' arguments."""
    calls = []

    def run(args, **kwargs):
        reply = replies[min(len(calls), len(replies) - 1)]
        calls.append(args)
        if reply is None:
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        failed = isinstance(reply, str)
        return SimpleNamespace(
            returncode=int(failed), stdout=b"" if failed else json.dumps(reply).encode(),
            stderr=reply.encode() if failed else b"",
        )

    monkeypatch.setattr(
        kube, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired)
    )
    return calls


def _deployment(generation=2, **status):
    """A Deployment of one replica whose rollout is complete, with `status` in place of its own."""
    settled = {"observedGeneration": 2, "replicas": 1, "updatedReplicas": 1, "readyReplicas": 1,
               "availableReplicas": 1}
    return {"metadata": {"name": "simulator", "generation": generation}, "spec": {"replicas": 1},
            "status": {**settled, **status}}


_SLICE = {"endpoints": [{"addresses": ["10.0.0.1"], "conditions": {"ready": True}}]}


@pytest.mark.parametrize(("wait", "answer"), [
    (lambda: kube.wait_for_secret("trust", "ns", timeout=10), {"metadata": {"name": "trust"}}),
    (lambda: kube.wait_for_cr("things.x.io", "trust", "ns", timeout=10), {"metadata": {"name": "trust"}}),
    (lambda: kube.wait_for_cr_deleted("things.x.io", "trust", "ns", timeout=10),
     'Error from server (NotFound): things "trust" not found'),
    (lambda: kube.wait_for_deployment_ready("simulator", "ns", timeout=10), _deployment()),
    (lambda: kube.wait_for_service_endpoints("simulator", "ns", timeout=10), {"items": [_SLICE]}),
    (lambda: kube.wait_for_pod_phase("probe", "ns", timeout=10),
     {"metadata": {"name": "probe"}, "status": {"phase": "Succeeded"}}),
    (lambda: kube.wait_for_job_complete("trust", "ns", timeout=10), {"metadata": {"name": "trust"}}),
], ids=["secret", "appear", "deleted", "deployment", "endpoints", "pod-phase", "job"])
def test_a_wait_outlasts_one_call_that_never_ends(monkeypatch, wait, answer):
    calls = _replies(monkeypatch, None, answer)

    wait()

    assert len(calls) > 1


@pytest.mark.parametrize("earlier", [
    _deployment(generation=3),
    _deployment(updatedReplicas=0),
    _deployment(replicas=2),
    _deployment(replicas=2, updatedReplicas=1, readyReplicas=2, availableReplicas=2),
    _deployment(availableReplicas=0),
], ids=["spec-not-observed", "no-new-pod", "old-pod-serves", "both-ready", "new-pod-unavailable"])
def test_a_ready_pod_of_an_earlier_version_does_not_end_the_deployment_wait(monkeypatch, earlier):
    calls = _replies(monkeypatch, earlier, _deployment())

    assert kube.wait_for_deployment_ready("simulator", "ns", timeout=10) == _deployment()
    assert len(calls) == 2


def test_a_rollout_that_does_not_finish_says_what_it_waits_for(monkeypatch):
    _replies(monkeypatch, _deployment(replicas=2))

    with pytest.raises(TimeoutError, match=r"waits for old pods to start terminating \(1 left\)"):
        kube.wait_for_deployment_ready("simulator", "ns", timeout=5)


def test_a_rollout_past_its_progress_deadline_fails_at_once(monkeypatch):
    conditions = [{"type": "Progressing", "status": "False", "reason": "ProgressDeadlineExceeded"}]
    calls = _replies(monkeypatch, _deployment(conditions=conditions))

    with pytest.raises(TimeoutError, match="exceeded its progress deadline"):
        kube.wait_for_deployment_ready("simulator", "ns", timeout=10)
    assert len(calls) == 1


@pytest.mark.parametrize(("error", "category", "repeated"), [
    (_LIMITS["no-answer"], "timeout", True),
    ("Error from server (Forbidden): jobs is forbidden", "forbidden", False),
], ids=["timeout", "forbidden"])
def test_a_job_wait_repeats_only_a_call_that_timed_out(monkeypatch, error, category, repeated):
    calls = _replies(monkeypatch, error)

    with pytest.raises(kube.KubectlError) as failure:
        kube.wait_for_job_complete("trust", "ns", timeout=10)

    assert kube.error_category(failure.value) == category and (len(calls) > 1) == repeated


def _stand_in(monkeypatch, tmp_path, *, stdout=b"", stderr=b"", code=0):
    """Make kubectl a real process that writes these bytes, so a test meets the real decoding.

    Byte 0x81 is not UTF-8 and has no character in Windows code page 1252 either.
    """
    script = tmp_path / "kubectl.py"
    script.write_text(
        f"import sys\nsys.stdout.buffer.write({stdout!r})\nsys.stderr.buffer.write({stderr!r})\n"
        f"sys.exit({code})\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(kube, "_kubectl_base", lambda: [sys.executable, str(script)])


def test_an_undecodable_byte_in_text_output_reads_as_a_replacement_character(monkeypatch, tmp_path):
    _stand_in(monkeypatch, tmp_path, stdout=b"connected \x81 to plc\n")

    assert kube.get_pod_logs("simulator", "ns") == "connected \ufffd to plc\n"


@_FAILING_CALLS
def test_an_undecodable_byte_in_error_output_keeps_the_classified_failure(
    monkeypatch, tmp_path, call
):
    _stand_in(monkeypatch, tmp_path, stderr=b"Error from server (Forbidden): pods \x81 denied", code=1)

    with pytest.raises(kube.KubectlError) as failure:
        call()

    assert kube.error_category(failure.value) == "forbidden"
    assert str(failure.value).endswith("Error from server (Forbidden): pods \ufffd denied")


@pytest.mark.parametrize("stdout", [b'{"name": "plc\x81"}', b"not a document"],
                         ids=["not-utf-8", "not-json"])
def test_unreadable_json_output_is_a_failure_and_never_an_altered_document(
    monkeypatch, tmp_path, stdout
):
    _stand_in(monkeypatch, tmp_path, stdout=stdout)

    with pytest.raises(kube.KubectlError) as failure:
        kube.kubectl_json(["get", "pods", "-n", "ns"])

    assert kube.error_category(failure.value) == "unreadable output"
    assert "plc" not in str(failure.value) and "\ufffd" not in str(failure.value)


def test_a_truncated_secret_read_keeps_its_values_out_of_a_long_traceback(monkeypatch, tmp_path):
    """The live run prints long tracebacks, with each frame's arguments and every chained error."""
    encoded = base64.b64encode(b"planted-secret-value").decode()
    document = json.dumps({"data": {"key": encoded}, "metadata": {"name": "trust"}})
    _stand_in(monkeypatch, tmp_path, stdout=document[:-1].encode())

    with pytest.raises(kube.KubectlError) as failure:
        kube.get_secret_value("trust", "ns", "key")

    report = str(failure.getrepr(style="long", funcargs=True, truncate_args=False))
    assert "returned non-JSON output" in report and encoded not in report


@pytest.mark.parametrize("wait", [
    lambda: kube.wait_for_cr("things.x.io", "trust", "ns", timeout=0, interval=0),
    lambda: kube.wait_for_cr_deleted("things.x.io", "trust", "ns", timeout=0, interval=0),
], ids=["appear", "deleted"])
def test_a_projection_wait_keeps_the_category_of_its_last_read(monkeypatch, tmp_path, wait):
    _stand_in(monkeypatch, tmp_path, stdout=b"\x81")

    with pytest.raises(kube.KubectlError) as failure:
        wait()

    assert kube.error_category(failure.value) == "unreadable output"


@pytest.mark.parametrize("call", [
    lambda: kube.get_secret("trust", "ns"),
    lambda: kube.get_custom_resource("x.io/v1", "Thing", "trust", "ns"),
    lambda: kube.wait_for_cr_deleted("things.x.io", "trust", "ns", timeout=0, interval=0),
], ids=["secret", "custom-resource", "deleted"])
def test_unreadable_output_never_reads_as_absence(monkeypatch, tmp_path, call):
    """A read that exited 0 failed on its output, whatever its error output says."""
    _stand_in(monkeypatch, tmp_path, stdout=b"\x81", stderr=b'Error from server (NotFound): x "trust"')

    with pytest.raises(kube.KubectlError) as failure:
        call()

    assert kube.error_category(failure.value) == "unreadable output"


def _answer(monkeypatch, document):
    """Make every kubectl call exit 0 and print `document` as JSON."""
    stdout = json.dumps(document).encode()
    monkeypatch.setattr(kube, "subprocess", SimpleNamespace(
        run=lambda args, **kwargs: SimpleNamespace(returncode=0, stdout=stdout, stderr=b""),
        TimeoutExpired=subprocess.TimeoutExpired,
    ))


_RESOURCE = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "trust"}}
_LIST = {"apiVersion": "v1", "kind": "List", "metadata": {"resourceVersion": ""}, "items": []}


@pytest.mark.parametrize("document", [
    None, [], 5, "pods", {}, {"kind": "Pod"}, {"metadata": None}, {"items": None}, {"items": {}},
], ids=["null", "array", "number", "string", "empty", "no-metadata", "null-metadata", "null-items",
        "object-items"])
def test_json_that_is_neither_a_resource_nor_a_list_is_unreadable(monkeypatch, document):
    """`get -o=json` prints a resource, with a `metadata` object, or a list, with an `items` array."""
    _answer(monkeypatch, document)

    with pytest.raises(kube.KubectlError) as failure:
        kube.kubectl_json(["get", "pods", "-n", "ns"])

    assert kube.error_category(failure.value) == "unreadable output"


@pytest.mark.parametrize("document", [_RESOURCE, _LIST, {"items": []}], ids=["resource", "list", "bare-list"])
def test_a_resource_or_a_list_is_read_whole(monkeypatch, document):
    _answer(monkeypatch, document)

    assert kube.kubectl_json(["get", "pods", "-n", "ns"]) == document


# Each reader of one named resource fails with a category, never absence or presence, when kubectl
# answers with a document of another shape, a list included.
_NAMED_READS = {
    "get-secret": lambda: kube.get_secret("trust", "ns"),
    "get-custom-resource": lambda: kube.get_custom_resource("x.io/v1", "Thing", "trust", "ns"),
    "wait-for-cr": lambda: kube.wait_for_cr("things.x.io", "trust", "ns", timeout=1, interval=0),
    "wait-for-cr-deleted": lambda: kube.wait_for_cr_deleted(
        "things.x.io", "trust", "ns", timeout=1, interval=0
    ),
    "wait-for-cr-status": lambda: kube.wait_for_cr_status(
        "x.io/v1", "Thing", "trust", "ns", lambda _cr: True, timeout=3, interval=0
    ),
    "wait-for-job": lambda: kube.wait_for_job_complete("trust", "ns", timeout=1),
}
# Each list reader fails with a category, never an empty list, when kubectl answers with a resource.
_LIST_READS = {
    "list-pods": lambda: kube.list_pods("ns"),
    "endpoint-addresses": lambda: kube.get_endpoint_addresses("simulator", "ns"),
    "connector-templates": lambda: kube.list_opcua_connector_templates("ns"),
}
# A poll keeps the failure as its last observation and names it when it times out.
_POLLS = {
    "deployment-ready": lambda: kube.wait_for_deployment_ready("simulator", "ns", timeout=3, interval=0),
    "pod-phase": lambda: kube.wait_for_pod_phase("probe", "ns", timeout=3, interval=0),
}
_NOT_A_RESOURCE = pytest.mark.parametrize("document", [None, {}, _LIST], ids=["null", "empty", "list"])
_NOT_A_LIST = pytest.mark.parametrize("document", [
    None, {}, _RESOURCE, {**_LIST, "items": [None]}, {**_LIST, "items": ["pod"]},
], ids=["null", "empty", "resource", "null-item", "string-item"])


@_NOT_A_RESOURCE
@pytest.mark.parametrize("read", _NAMED_READS.values(), ids=_NAMED_READS.keys())
def test_a_named_read_of_another_shape_is_unreadable(monkeypatch, read, document):
    _answer(monkeypatch, document)

    with pytest.raises(kube.KubectlError) as failure:
        read()

    assert kube.error_category(failure.value) == "unreadable output"


@_NOT_A_RESOURCE
@pytest.mark.parametrize("poll", _POLLS.values(), ids=_POLLS.keys())
def test_a_poll_that_reads_another_shape_names_it_when_it_times_out(monkeypatch, poll, document):
    _answer(monkeypatch, document)

    with pytest.raises(TimeoutError, match="kubectl error during poll: unreadable output"):
        poll()


@_NOT_A_LIST
@pytest.mark.parametrize("read", _LIST_READS.values(), ids=_LIST_READS.keys())
def test_a_list_read_of_another_shape_is_unreadable(monkeypatch, read, document):
    _answer(monkeypatch, document)

    with pytest.raises(kube.KubectlError) as failure:
        read()

    assert kube.error_category(failure.value) == "unreadable output"


@_NOT_A_LIST
def test_a_summary_of_another_shape_reads_as_unavailable(monkeypatch, document):
    _answer(monkeypatch, document)

    assert kube.workload_restarts("ns", "app=simulator") == {"unavailable": "unreadable output"}
    assert kube.dataflow_runtime_summary("profile", "ns") == "Runtime summary unavailable."


# The Secret Sync checks read one named resource each, so a list in its place is a failed read.
_SECRET_SYNC_READS = {
    "secret-sync": lambda: sync_secrets.TestSyncSecretsCustomResources().test_secret_sync_crs_present(
        None, "ns", None
    ),
    "provider-class": lambda: sync_secrets.TestSyncSecretsCustomResources().test_spc_present(
        None, "ns", None
    ),
    "aio-instance": lambda: (
        enable_secretsync.TestSecretSyncInstanceAdoption().test_aio_instance_default_spc_ref(
            None, None, "ns", None
        )
    ),
}
_OUTPUTS = {"materializedSecrets": [{"secretSyncName": "sync"}], "spcResourceName": "spc", "aio": {"name": "aio"}}


@pytest.mark.parametrize("read", _SECRET_SYNC_READS.values(), ids=_SECRET_SYNC_READS.keys())
def test_a_secret_sync_read_of_a_list_is_unreadable(monkeypatch, read):
    _answer(monkeypatch, _LIST)
    for module in (sync_secrets, enable_secretsync):
        monkeypatch.setattr(module, "site_names", lambda _result: ["site"])
        monkeypatch.setattr(module, "assert_output_exists", lambda _step, key: _OUTPUTS[key])
    monkeypatch.setattr(sync_secrets, "assert_step_succeeded", lambda *_args: None)
    monkeypatch.setattr(enable_secretsync, "find_step", lambda *_args: None)

    with pytest.raises(pytest.fail.Exception, match="did not return one resource"):
        read()


def test_a_pod_log_read_can_ask_for_its_last_lines_only(monkeypatch):
    calls = []
    monkeypatch.setattr(kube, "kubectl_text", lambda args, **_kwargs: calls.append(args) or "")

    kube.get_pod_logs("subscriber", "ns", tail=40)
    kube.get_pod_logs("subscriber", "ns")

    assert calls == [["logs", "subscriber", "-n", "ns", "--tail=40"], ["logs", "subscriber", "-n", "ns"]]


_GUID = "0b5d4c1e-2f3a-4b6c-8d9e-0f1a2b3c4d5e"
_SITE = "e2e-12345678-1-2609-sync-on"


@pytest.fixture
def published(monkeypatch):
    """Published output, as in CI, with no configured value unless a test sets one."""
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    for name in (
        "MASK_RESOURCE_GROUPS", "MASK_VALUES", "MASK_VALUES_FILE", "SITE_OVERRIDES", "INTEGRATION_SELECTOR"
    ):
        monkeypatch.delenv(name, raising=False)


def test_a_value_added_to_the_values_file_is_masked_on_the_next_call(monkeypatch, published, tmp_path):
    """A test adds a private name to the values file as it reads it, and a file not written yet holds none."""
    values = tmp_path / "mask-values"
    monkeypatch.setenv("MASK_VALUES_FILE", str(values))

    before = kube.text_for_output("account stplanted7 in vault kvplanted7")
    values.write_text("stplanted7\n", encoding="utf-8")
    first = kube.text_for_output("account stplanted7 in vault kvplanted7")
    with values.open("a", encoding="utf-8") as handle:
        handle.write("kvplanted7\n")
    second = kube.text_for_output("account stplanted7 in vault kvplanted7")

    assert before == "account stplanted7 in vault kvplanted7"
    assert (first, second) == ("account <secret> in vault kvplanted7", "account <secret> in vault <secret>")


@pytest.mark.parametrize("unreadable", [
    lambda path: path.mkdir(),
    lambda path: path.write_bytes(b"stplanted7 \x81\n"),
], ids=["directory", "not-utf-8"])
def test_an_unreadable_values_file_withholds_the_text(monkeypatch, published, tmp_path, unreadable):
    values = tmp_path / "mask-values"
    unreadable(values)
    monkeypatch.setenv("MASK_VALUES_FILE", str(values))

    assert kube.text_for_output("account stplanted7") == (
        "(text withheld: the configured values could not be read)"
    )


@pytest.mark.parametrize("folder", [_GUID, _SITE], ids=["guid", "site"])
@pytest.mark.parametrize("form", [str, lambda path: repr(path)[1:-1]], ids=["plain", "escaped"])
def test_a_kubeconfig_path_that_holds_an_identifier_is_hidden_whole(
    monkeypatch, published, folder, form
):
    path = rf"C:\Users\private-account\{folder}\kube.yaml"
    monkeypatch.setenv("SITEOPS_TEST_KUBECONFIG", path)

    assert kube.text_for_output(f"error: open {form(path)}: denied", _SITE) == (
        "error: open <secret>: denied"
    )


@pytest.mark.parametrize(("site", "text", "expected"), [
    (f"munich-{_GUID}-prod", f"Site munich-{_GUID}-prod failed", "Site <secret> failed"),
    ("munich-0b5d4c1e", f"Site munich-{_GUID} failed", "Site <secret> failed"),
    (_SITE, f"/subscriptions/{_GUID}/resourceGroups/rg-{_SITE}/providers/Microsoft.Storage"
     "/storageAccounts/acct: denied", "<secret>: denied"),
    (_SITE, f"by bob.{_SITE}@contoso.com", "by <secret>"),
    (_SITE, f"by bob@{_SITE}.contoso.com", "by <secret>"),
    (_SITE, f"{_SITE}-acct.blob.core.windows.net refused", "<secret> refused"),
    (_SITE, f"resource group 'rg-{_SITE}' could not be found", "<secret>' could not be found"),
], ids=["guid-inside", "guid-across", "resource-id", "user", "user-domain", "host",
        "resource-group"])
def test_a_site_name_and_a_scrub_rule_match_are_hidden_together(published, site, text, expected):
    """The Site name and each rule's match are found in the same text, and an overlap that holds
    the Site name is hidden whole."""
    assert kube.text_for_output(text, site) == expected


@pytest.mark.parametrize("text", [
    f"/subscriptions/{_GUID}/resourceGroups/rg/providers/Microsoft.Storage/storageAccounts/acct: no",
    "token eyJhbGciOiJub25lIn0.eyJzdWIiOiJ4In0.c2ln refused",
    "by alice@contoso.com and alice@acct.blob.core.windows.net",
    "acct.privatelink.blob.core.windows.net refused",
    "resource group 'rg-private' could not be found",
    f"id {_GUID.upper()} done",
], ids=["resource-id", "token", "user", "host", "resource-group", "guid"])
def test_without_a_known_value_the_engine_rules_decide(published, text):
    assert kube.text_for_output(text) == sanitize.scrub(text)


@pytest.mark.parametrize("text", [
    f"alice@sub{_GUID}.contoso.com", f"alice@{_GUID}prod.contoso.com", f"alice@rg{_GUID}prod.contoso.com",
], ids=["after-a-word", "before-a-word", "inside-a-word"])
def test_a_guid_inside_a_rule_match_is_masked_in_the_same_pass(published, text):
    """The masker finds a GUID inside a word, which the engine's bounded GUID rule does not."""
    assert kube.text_for_output(text) == text.replace("alice", "<user>").replace(_GUID, "<guid>")


@pytest.mark.parametrize(("variable", "value"), [
    ("SITE_OVERRIDES", json.dumps({"site1": {"tenantId": _GUID}})),
    ("MASK_VALUES", _GUID[:8]),
], ids=["equal-to-a-guid", "inside-a-guid"])
def test_a_configured_value_in_a_guid_reads_as_a_secret_and_is_never_numbered(
    monkeypatch, published, variable, value
):
    """The helper's masker is cached, so numbering a GUID would carry state from one call to the
    next and collide with the job log masker's own numbers."""
    other = "9e8d7c6b-5a4f-4e3d-a2c1-b0a9f8e7d6c5"
    monkeypatch.setenv(variable, value)

    first = kube.text_for_output(f"first {_GUID}")
    second = kube.text_for_output(f"second {other} and {_GUID}")

    assert (first, second) == ("first <secret>", "second <guid> and <secret>")


def _stream(text: str) -> str:
    """The real job log masker's output for the text, with this process's configured values."""
    return subprocess.run(
        [sys.executable, str(MASKER), "stream"], input=text + "\n",
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=True,
    ).stdout


@pytest.mark.parametrize(("configured", "text", "hidden"), [
    ("account", "AccountKey=private-key-value", "private-key-value"),
    ("account", "DefaultEndpointsProtocol=https;AccountName=acct;AccountKey=private-key-value;"
     "EndpointSuffix=core.windows.net", "private-key-value"),
    ("account", "AccountKey\\u003dprivate-key-value", "private-key-value"),
    ("acct", "retry with bearer abc.acct.private-suffix", "private-suffix"),
    ("acct", "token=bearer%20abc.acct.private-suffix&x=1", "private-suffix"),
    ("acct", "auth SharedKey storage:sig-acct-private-suffix done", "private-suffix"),
    ("acct", "https://acct.blob.core.windows.net/c?sv=1&sig=sig-acct-private-suffix", "private-suffix"),
    ("", f"retry with bearer abc-{_GUID}-private-suffix", "private-suffix"),
], ids=["account-key", "connection-string", "json-escaped-account-key", "bearer",
        "url-encoded-bearer", "shared-key", "sas", "guid-in-bearer"])
def test_a_configured_value_in_or_beside_a_credential_leaves_the_credential_masked(
    monkeypatch, published, configured, text, hidden
):
    """Credentials, configured values and the engine's rules are found in the same text, so a
    configured value or a rule match that is part of a credential cannot leave the credential for
    the job log."""
    monkeypatch.setenv("MASK_VALUES", configured)

    published_text = kube.text_for_output(text)

    for output in (published_text, _stream(published_text)):
        assert hidden not in output and (not configured or configured not in output.casefold())


def test_the_helper_finds_every_scrub_rule_of_the_engine():
    rules = {
        value.pattern for name, value in vars(sanitize).items()
        if name.endswith("_PATTERN") and isinstance(value, re.Pattern)
    }

    assert {rule.pattern for rule in kube.SCRUB_RULES} == rules


@pytest.mark.parametrize("variable", ["MASK_VALUES", "MASK_RESOURCE_GROUPS"])
def test_a_configured_value_that_holds_a_guid_never_reaches_the_masker_in_parts(
    monkeypatch, published, variable
):
    value = f"arc-private-{_GUID}-cluster"
    monkeypatch.setenv(variable, value)

    masked = _stream(kube.text_for_output(f"cluster {value} refused the read"))

    assert "arc-private" not in masked and "-cluster" not in masked
    assert masked.startswith("cluster <") and masked.endswith("> refused the read\n")


_NESTED = (
    "Error from server (InternalError): Internal error occurred: failed calling webhook: "
    'Error from server (NotFound): configmaps "trust" not found'
)


def test_only_the_primary_error_names_the_category():
    warned = "Warning: deprecated\nError from server (NotFound): pods \"probe\" not found"
    quoted = (
        'Warning: webhook saw Error from server (NotFound): leases "probe" not found\n'
        "Error from server (Forbidden): pods is forbidden"
    )

    assert kube.error_category(kube.KubectlError("", 1, _NESTED)) == "failed"
    assert kube.error_category(kube.KubectlError("", 1, warned)) == "not found"
    assert kube.error_category(kube.KubectlError("", 1, quoted)) == "forbidden"


@pytest.mark.parametrize("call", [
    lambda: kube.get_secret("trust", "ns"),
    lambda: kube.get_custom_resource("x.io/v1", "Thing", "trust", "ns"),
    lambda: kube.delete_resource("configmap", "trust", "ns"),
    lambda: kube.wait_for_cr_deleted("things.x.io", "trust", "ns", timeout=3, interval=0),
], ids=["secret", "custom-resource", "delete", "deleted"])
def test_a_not_found_inside_another_error_does_not_read_as_absence(monkeypatch, call):
    monkeypatch.setattr(kube, "subprocess", SimpleNamespace(
        run=lambda args, **kwargs: SimpleNamespace(returncode=1, stdout=b"", stderr=_NESTED.encode()),
        TimeoutExpired=subprocess.TimeoutExpired,
    ))

    with pytest.raises(kube.KubectlError):
        call()


@pytest.mark.parametrize(("pod", "unobserved"), [
    ({"status": {"phase": "Pending"}}, 1),
    ({"status": {"containerStatuses": []}}, 1),
    ({"status": {"containerStatuses": [{"name": "opc-plc", "restartCount": True}]}}, 1),
    ({"spec": {"containers": [{"name": "opc-plc"}, {"name": "sidecar"}]},
      "status": {"containerStatuses": [{"name": "opc-plc", "restartCount": 0}]}}, 1),
    ({"spec": {"containers": [{"name": "opc-plc"}]},
      "status": {"containerStatuses": [{"name": "opc-plc", "restartCount": 0}]}}, 0),
], ids=["no-status", "no-container-status", "invalid-counter", "missing-container", "complete"])
def test_a_pod_without_a_restart_counter_for_each_container_is_unobserved(pod, unobserved):
    evidence = kube.restart_evidence({"items": [pod]})

    assert evidence == {
        "pods": 1, "restarts": 0, "terminatedReasons": "none", "unobserved": unobserved,
    }


def test_never_reported_is_distinguished_from_unhealthy(monkeypatch, no_sleep):
    """Nothing reported and reported-unhealthy are different faults.

    An absent block means no instance ever reported, which points at the
    resource never running. A present unhealthy block points at what it says.
    """
    monkeypatch.setattr(kube, "wait_for_cr", lambda *a, **k: _cr())

    with pytest.raises(AssertionError) as excinfo:
        kube.wait_for_cr_health("dataflows", "flow", "ns", **_BUDGET)

    assert "never reported a health status" in str(excinfo.value)


def test_a_degraded_resource_is_not_accepted(monkeypatch, no_sleep):
    """`Degraded` means some instances are not working, so it is not success."""
    monkeypatch.setattr(kube, "wait_for_cr", lambda *a, **k: _cr("Degraded"))

    with pytest.raises(AssertionError):
        kube.wait_for_cr_health("dataflows", "flow", "ns", **_BUDGET)


class TestHealthBudget:
    """The budget is sized for a resource reporting after its own creation.

    Each deployment creates its own resources, and health is written a cycle or
    two after creation rather than with it, so a later deployment cannot borrow
    an earlier one's propagation.
    """

    def test_the_budget_covers_propagation(self):
        """Propagation takes about two minutes, so a shorter budget would flake."""
        assert kube._HEALTH_TIMEOUT >= 240

    def test_the_budget_applies_to_every_call(self, monkeypatch, no_sleep):
        """No call is shortened by what an earlier one observed."""
        monkeypatch.setattr(kube, "wait_for_cr", lambda *a, **k: _cr("Available"))
        kube.wait_for_cr_health("dataflows", "first", "ns", **_BUDGET)

        monkeypatch.setattr(kube, "wait_for_cr", lambda *a, **k: _cr())
        with pytest.raises(AssertionError) as excinfo:
            kube.wait_for_cr_health("dataflows", "second", "ns", **_BUDGET)
        assert f"within {_BUDGET['timeout']}s" in str(excinfo.value)

    def test_the_read_inside_the_loop_is_short(self, monkeypatch, no_sleep):
        """A long read would spend the whole loop budget on a single attempt.

        Bounded against the poll interval rather than the total budget. A read
        just under the total satisfies "shorter than the budget" while still
        consuming all of it before the second attempt.
        """
        captured = {}

        def _capture(_type, _name, _ns, **kwargs):
            captured.update(kwargs)
            return _cr("Available")

        monkeypatch.setattr(kube, "wait_for_cr", _capture)
        kube.wait_for_cr_health("dataflows", "flow", "ns", **_BUDGET)

        assert captured["timeout"] <= kube._HEALTH_TIMEOUT // 4

    def test_the_read_is_clamped_to_the_remaining_budget(self, monkeypatch, no_sleep):
        """The budget is a wall-clock bound, not a bound on when a read starts.

        A read that begins just before the deadline would otherwise run to its
        own timeout past it, so several assertions could overrun a live run's
        remaining time together.
        """
        seen = []

        def _capture(_type, _name, _ns, **kwargs):
            seen.append(kwargs["timeout"])
            return _cr()

        monkeypatch.setattr(kube, "wait_for_cr", _capture)
        with pytest.raises(AssertionError):
            kube.wait_for_cr_health("dataflows", "flow", "ns", timeout=5, interval=0)

        assert seen, "the read was never attempted"
        assert max(seen) <= 5, (
            f"a read was given {max(seen)}s inside a 5s budget, so the budget "
            f"is not a wall-clock bound"
        )

    def test_a_non_default_expected_status_is_honored(self, monkeypatch, no_sleep):
        """`expected` selects what to wait for, so a caller can await any status."""
        monkeypatch.setattr(kube, "wait_for_cr", lambda *a, **k: _cr("Degraded"))

        health = kube.wait_for_cr_health(
            "dataflows", "flow", "ns", expected="Degraded", **_BUDGET
        )
        assert health["status"] == "Degraded"

    def test_a_non_default_expected_status_still_times_out(self, monkeypatch, no_sleep):
        """The same parameter has to reject a status it did not ask for."""
        monkeypatch.setattr(kube, "wait_for_cr", lambda *a, **k: _cr("Available"))

        with pytest.raises(AssertionError) as excinfo:
            kube.wait_for_cr_health(
                "dataflows", "flow", "ns", expected="Degraded", **_BUDGET
            )
        assert "expected 'Degraded'" in str(excinfo.value)


class TestWaitForCrTimeout:
    """A projection wait that expires says what it was waiting for.

    ARM accepting a write and the custom location projecting the resource are
    separate events, so the useful question when this expires is which of the
    two did not happen. The underlying kubectl error alone does not answer it.
    """

    def _expired(self, monkeypatch):
        err = kube.KubectlError("Error from server (NotFound): dataflows not found", 1, "stderr text")

        def _raise(_args, **_kwargs):
            raise err

        monkeypatch.setattr(kube, "kubectl_json", _raise)
        with pytest.raises(kube.KubectlError) as excinfo:
            kube.wait_for_cr("dataflows.x.io", "site-telemetry", "azure-iot-operations", timeout=1)
        return str(excinfo.value)

    def test_the_message_names_the_resource_and_namespace(self, monkeypatch):
        message = self._expired(monkeypatch)
        # One equality on the opening clause rather than three containment
        # checks, so the assertion pins the order the message names things.
        assert message.startswith(
            "'site-telemetry' (dataflows.x.io) did not appear in namespace "
            "'azure-iot-operations' within 1s."
        )

    def test_the_message_names_the_budget_and_the_two_possibilities(self, monkeypatch):
        message = self._expired(monkeypatch)
        assert "1s" in message
        assert "projected" in message

    def test_the_underlying_kubectl_error_is_kept(self, monkeypatch):
        """The kubectl text is what distinguishes a late projection from a broken read."""
        assert "NotFound" in self._expired(monkeypatch)
