"""End-to-end integrity of what a deployment reports.

These contracts hold only end to end, so each is asserted at the boundary a
consumer actually reads rather than at a helper behind it.

The exit code reflects the fleet. A site whose step fails is counted as failed,
and any failure makes `siteops deploy` exit non-zero. Everything from the step
result through the site status and the summary count to the exit code runs for
real, with only the calls that reach Azure replaced.

A step output reaches the next step. A `{{ steps.<name>.outputs.<key> }}`
reference in a later step's parameter file arrives at the executor carrying the
producing step's value. Asserting on the parameters the executor receives covers
recording the output and forwarding it as well as substituting it.

An interrupted fleet accounts for every Site, a provider process that ignores a
request to stop cannot hold up the run, and Site property selection decides
which parameter files reach a submission or blocks it. `siteops validate`,
`siteops plan` and `siteops deploy` read one Site property path grammar. These run the `siteops`
command with only the Azure CLI and kubectl processes replaced, and read the
result it prints.

Templates are ARM JSON so these tests do not depend on a Bicep compiler.
"""

import importlib.util
import io
import json
import logging
import signal
import subprocess
import sys
import threading
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml

from siteops import cli
from siteops.cli import cmd_deploy
from siteops.compilation import TemplateCompilationSession
from siteops.diagnostics import REGISTRY, public_document
from siteops.executor import DeploymentResult
from siteops.orchestrator import Orchestrator
from siteops.planning import PlanProjection
from siteops.reporting import serialize_run_json
from siteops.results import RunStatus, SiteStatus
from tests.process_doubles import StubbornProcess
from tests.process_doubles import supervised_process_doubles as supervised_process_doubles

SUBSCRIPTION = "00000000-0000-0000-0000-000000000000"
ROOT = Path(__file__).resolve().parents[1]
_PARAMETER_CANARY = "parameter-canary-4c1e"
_PROVIDER_CANARY = "provider-canary-9b7d"
_OUTPUT_CANARY = "output-canary-2f8a"


@pytest.fixture(autouse=True)
def deterministic_tools(tmp_path, monkeypatch):
    def run(argv, timeout):
        assert argv[1:] == ("version", "--output", "json")
        return subprocess.CompletedProcess(argv, 0, '{"azure-cli":"2.87.0"}', "")

    monkeypatch.setattr(
        "siteops.orchestrator.TemplateCompilationSession",
        lambda: TemplateCompilationSession(
            command_runner=run, tool_resolver=lambda name: str(tmp_path / name),
        ),
    )
    monkeypatch.setattr(
        subprocess, "Popen",
        lambda *a, **k: pytest.fail("Result integrity tests must not launch processes"),
    )


def _write_arm_template(path, parameters, **defaults):
    """Write a minimal ARM template declaring the named parameters, then the optional ones."""
    declared = {name: {"type": "string"} for name in parameters}
    declared.update({name: {"type": "string", "defaultValue": value} for name, value in defaults.items()})
    path.write_text(
        json.dumps(
            {
                "$schema": (
                    "https://schema.management.azure.com/schemas/2019-04-01/"
                    "deploymentTemplate.json#"
                ),
                "contentVersion": "1.0.0.0",
                "parameters": declared,
                "resources": [],
            }
        ),
        encoding="utf-8",
    )


def _write_site(workspace, name, **fields):
    """Write a site file with the fields a deployment requires, plus any others given."""
    (workspace / "sites" / f"{name}.yaml").write_text(
        yaml.dump(
            {
                "apiVersion": "siteops/v1",
                "kind": "Site",
                "name": name,
                "subscription": SUBSCRIPTION,
                "resourceGroup": f"rg-{name}",
                "location": "eastus",
                **fields,
            }
        ),
        encoding="utf-8",
    )


def _deploy_args(workspace, manifest_path):
    """Build the namespace `cmd_deploy` reads from argparse."""
    args = Namespace()
    args.manifest = manifest_path
    args.workspace = workspace
    args.selector = None
    args.parallel = None
    return args


def _write_manifest(workspace, name, **fields):
    """Write a manifest with the given fields and return its path."""
    path = workspace / "manifests" / f"{name}.yaml"
    path.write_text(
        yaml.dump({"apiVersion": "siteops/v1", "kind": "Manifest", "name": name, **fields}), encoding="utf-8",
    )
    return path


def _siteops(*arguments):
    """Run the `siteops` command line and return its exit code."""
    with patch.object(sys, "argv", ["siteops", *arguments]):
        with pytest.raises(SystemExit) as finished:
            cli.main()
    return finished.value.code


def _deployment_state(state, **outputs):
    """Render what `az deployment group show` prints for one provisioning state."""
    properties = {"provisioningState": state}
    if outputs:
        properties["outputs"] = {key: {"type": "String", "value": value} for key, value in outputs.items()}
    return json.dumps({"properties": properties})


def _result_renderer():
    """Load the renderer the delivery workflows run on a printed result."""
    spec = importlib.util.spec_from_file_location("render_siteops_output", ROOT / "scripts" / "render-siteops-output.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _ProviderProcesses:
    """Answer every Azure CLI and kubectl process a deployment runs, recording each call.

    `answer(call)` returns `(returncode, stdout, stderr)`. A submission's
    parameter file is read during the call, since the engine removes it once
    Azure holds the request.
    """

    def __init__(self, monkeypatch, answer):
        self.calls = []
        self._answer = answer
        monkeypatch.setattr("siteops.executor.subprocess.run", self)
        monkeypatch.setattr("siteops.process_supervision.run_text", self)

    def __call__(self, argv, **_options):
        words = list(argv[1:])

        def option(name):
            for index, word in enumerate(words):
                if word == name:
                    return words[index + 1]
                if word.startswith(name + "="):
                    return word.split("=", 1)[1]
            return None

        az = Path(argv[0]).name == "az"
        call = SimpleNamespace(
            action=" ".join(words[:3]) if az else next(word for word in words if not word.startswith("-")),
            group=option("--resource-group"),
            name=option("--name"),
            kubeconfig=option("--kubeconfig"),
            parameters=self._parameters(option("--parameters")),
        )
        self.calls.append(call)
        code, stdout, stderr = self._answer(call)
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    @staticmethod
    def _parameters(reference):
        """Read a named parameter file, or return None when there is none to read."""
        path = Path(reference.removeprefix("@")) if reference else None
        if path is None or not path.is_file():
            return None
        document = json.loads(path.read_text(encoding="utf-8"))
        return {key: entry["value"] for key, entry in document["parameters"].items()}


class TestAFailedFleetIsReportedAsFailed:
    """`siteops deploy` exits non-zero whenever a site fails.

    Only `deploy_resource_group` is replaced, since it is the one call that
    reaches Azure. The step result, the site status, the summary counts, and the
    exit code are all produced by the engine.
    """

    @pytest.fixture
    def fleet(self, tmp_workspace):
        """A two-site manifest with one deployment step."""
        for name in ("plant-east", "plant-west"):
            _write_site(tmp_workspace, name)
        _write_arm_template(tmp_workspace / "templates" / "fleet.json", [])

        manifest_path = tmp_workspace / "manifests" / "fleet.yaml"
        manifest_path.write_text(
            yaml.dump(
                {
                    "apiVersion": "siteops/v1",
                    "kind": "Manifest",
                    "name": "fleet",
                    "sites": ["plant-east", "plant-west"],
                    "steps": [{"name": "deploy", "template": "templates/fleet.json"}],
                }
            ),
            encoding="utf-8",
        )
        return tmp_workspace, manifest_path

    @staticmethod
    def _orchestrator(workspace, monkeypatch, failing_sites):
        """Return an orchestrator whose step fails for the named sites."""
        orchestrator = Orchestrator(workspace)

        def fake_deploy_resource_group(*, site_name, step_name, deployment_name, **kwargs):
            failed = site_name in failing_sites
            return DeploymentResult(
                success=not failed,
                step_name=step_name,
                site_name=site_name,
                deployment_name=deployment_name,
                error="BadRequest: the template was rejected" if failed else None,
            )

        monkeypatch.setattr(
            orchestrator.executor, "deploy_resource_group", fake_deploy_resource_group
        )
        return orchestrator

    def test_every_site_failing_exits_nonzero(self, fleet, monkeypatch):
        workspace, manifest_path = fleet
        orchestrator = self._orchestrator(
            workspace, monkeypatch, {"plant-east", "plant-west"}
        )

        args = _deploy_args(workspace, manifest_path)
        args.yes = True
        assert cmd_deploy(args, orchestrator) == 1

    def test_one_site_failing_among_several_exits_nonzero(self, fleet, monkeypatch):
        """A single failure carries the exit code for the whole run."""
        workspace, manifest_path = fleet
        orchestrator = self._orchestrator(workspace, monkeypatch, {"plant-west"})

        args = _deploy_args(workspace, manifest_path)
        args.yes = True
        assert cmd_deploy(args, orchestrator) == 1

    def test_the_summary_counts_what_the_sites_reported(self, fleet, monkeypatch):
        """The counts themselves, which the summary and any artifact reader use."""
        workspace, manifest_path = fleet
        orchestrator = self._orchestrator(workspace, monkeypatch, {"plant-west"})

        result = orchestrator.deploy(manifest_path)

        document = json.loads(serialize_run_json(
            result, PlanProjection.PUBLISHABLE, engine_version="test",
        ))
        assert document["summary"]["sites"]["total"] == 2
        assert document["summary"]["sites"]["counts"]["succeeded"] == 1
        assert document["summary"]["sites"]["counts"]["failed"] == 1
        sites = {site.target: site for site in result.sites}
        assert sites["plant-west"].status is SiteStatus.FAILED
        assert sites["plant-east"].status is SiteStatus.SUCCEEDED

    def test_a_healthy_fleet_exits_zero(self, fleet, monkeypatch):
        """A clean run exits 0, which is what gives the non-zero cases meaning."""
        workspace, manifest_path = fleet
        orchestrator = self._orchestrator(workspace, monkeypatch, set())

        args = _deploy_args(workspace, manifest_path)
        args.yes = True
        assert cmd_deploy(args, orchestrator) == 0


class TestAStepOutputReachesTheNextStep:
    """A value one step produces arrives as the next step's parameter.

    Asserted on what the executor is called with, which is where the value has
    to be correct for the deployment to be right. Catalog families chain their
    steps this way.
    """

    @pytest.fixture
    def chaining(self, tmp_workspace):
        """A two-step manifest whose second step consumes the first's output."""
        _write_site(tmp_workspace, "plant-east")
        _write_arm_template(tmp_workspace / "templates" / "producer.json", [])
        # The consumer declares the parameter, since resolution is followed by a
        # filter that keeps only what the template accepts.
        _write_arm_template(tmp_workspace / "templates" / "consumer.json", ["chainedId"])
        (tmp_workspace / "parameters" / "chain.yaml").write_text(
            yaml.dump({"chainedId": "{{ steps.produce.outputs.storageId }}"}),
            encoding="utf-8",
        )

        manifest_path = tmp_workspace / "manifests" / "chain.yaml"
        manifest_path.write_text(
            yaml.dump(
                {
                    "apiVersion": "siteops/v1",
                    "kind": "Manifest",
                    "name": "chain",
                    "sites": ["plant-east"],
                    "steps": [
                        {"name": "produce", "template": "templates/producer.json"},
                        {
                            "name": "consume",
                            "template": "templates/consumer.json",
                            "parameters": ["parameters/chain.yaml"],
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        return tmp_workspace, manifest_path

    def test_the_consumer_is_called_with_the_producers_value(self, chaining, monkeypatch):
        workspace, manifest_path = chaining
        orchestrator = Orchestrator(workspace)
        seen: dict[str, dict] = {}

        def fake_deploy_resource_group(
            *, site_name, step_name, deployment_name, parameters, **kwargs
        ):
            seen[step_name] = parameters
            return DeploymentResult(
                success=True,
                step_name=step_name,
                site_name=site_name,
                deployment_name=deployment_name,
                outputs={"storageId": "storage-from-produce"} if step_name == "produce" else {},
            )

        monkeypatch.setattr(
            orchestrator.executor, "deploy_resource_group", fake_deploy_resource_group
        )

        result = orchestrator.deploy(manifest_path)

        assert result.status is RunStatus.SUCCEEDED
        assert seen["consume"]["chainedId"] == "storage-from-produce"


class TestAnInterruptedFleetAccountsForEverySite:
    """Ctrl+C during a fleet deployment ends in one result that covers every Site.

    The stop arrives while each Site is at a different point: polling an
    accepted deployment, observing one complete, rejected at submission,
    failing after the run starts draining its workers, or still queued. The
    parameter, provider message and output values are canaries that must not
    reach the printed result.
    """

    SITES = ("s1-accepted", "s2-completes", "s3-rejected", "s4-faults", "s5-queued")

    @pytest.fixture
    def fleet(self, tmp_workspace, tmp_path, monkeypatch):
        monkeypatch.setenv("SITEOPS_TEMP_DIR", str(tmp_path / "runtime"))
        for name in self.SITES:
            _write_site(tmp_workspace, name)
        _write_arm_template(tmp_workspace / "templates" / "fleet.json", ["adminPassword"])
        (tmp_workspace / "parameters" / "fleet.yaml").write_text(
            yaml.dump({"adminPassword": _PARAMETER_CANARY}), encoding="utf-8",
        )
        manifest = _write_manifest(tmp_workspace, "fleet", sites=list(self.SITES), parallel=4, steps=[
            {"name": step, "template": "templates/fleet.json", "parameters": ["parameters/fleet.yaml"]}
            for step in ("first", "second")
        ])
        return tmp_workspace, manifest, tmp_path / "runtime"

    @pytest.mark.parametrize("redacted", [False, True], ids=["local", "redacted"])
    def test_accepted_work_stays_unknown_and_nothing_is_submitted_again(
        self, fleet, monkeypatch, capsys, caplog, redacted,
    ):
        workspace, manifest, runtime = fleet
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
        # Debug records as `-v` shows them, including the executor's own.
        for name in ("siteops", "siteops.executor"):
            caplog.set_level(logging.DEBUG, logger=name)
        # `siteops` installs its Ctrl+C handler only on the main thread.
        assert threading.current_thread() is threading.main_thread()
        previous = signal.getsignal(signal.SIGINT)
        stopped, draining = threading.Event(), threading.Event()

        def ctrl_c():
            handler = signal.getsignal(signal.SIGINT)
            assert handler is not previous, "siteops installed no stop handler"
            stopped.set()
            handler(signal.SIGINT, None)

        class ObservedWorkers(ThreadPoolExecutor):
            def shutdown(self, *args, **kwargs):
                if stopped.is_set():
                    draining.set()
                return super().shutdown(*args, **kwargs)

        # Ctrl+C arrives once every running Site has a provider call in flight.
        in_flight = threading.Barrier(4, action=ctrl_c, timeout=30)

        def answer(call):
            call.after_stop = stopped.is_set()
            site = call.group.removeprefix("rg-")
            if call.after_stop or (call.action.endswith("create") and site != "s3-rejected"):
                return 0, _deployment_state("Running"), ""
            in_flight.wait()
            if site == "s3-rejected":
                return 1, "", f"ERROR: (InvalidTemplateDeployment) Template validation failed: {_PROVIDER_CANARY}\n"
            if site == "s2-completes":
                return 0, _deployment_state("Succeeded", token=_OUTPUT_CANARY), ""
            if site == "s4-faults":
                draining.wait(timeout=30)
                ctrl_c()
                raise RuntimeError(f"Provider transport failed: {_PROVIDER_CANARY}")
            return 0, _deployment_state("Running"), ""

        provider = _ProviderProcesses(monkeypatch, answer)
        monkeypatch.setattr("siteops.orchestrator.ThreadPoolExecutor", ObservedWorkers)

        assert _siteops("-v", "-w", str(workspace), "deploy", str(manifest), "--yes", "--output", "json") == 130

        output = capsys.readouterr()
        logged = caplog.text
        assert draining.is_set(), "the late fault did not arrive while the run drained its workers"
        submitted = {call.group: call for call in provider.calls if call.action == "deployment group create"}
        # Each started Site submitted its first step once, with its parameters. The
        # queued Site and every second step were never submitted, and nothing
        # started after the stop, neither a resubmission nor another observation.
        assert sorted(submitted) == [f"rg-{site}" for site in self.SITES[:4]]
        assert len(submitted) == sum(call.action == "deployment group create" for call in provider.calls)
        assert all(call.parameters == {"adminPassword": _PARAMETER_CANARY} for call in submitted.values())
        assert [call for call in provider.calls if call.after_stop] == []

        result = json.loads(output.out)
        assert (result["exitCode"], result["summary"]["interrupted"]) == (130, True)
        assert result["summary"]["sites"]["total"] == len(self.SITES)
        assert result["summary"]["operations"]["counts"] == {
            "succeeded": 1, "failed": 1, "skipped": 0, "not-run": 3, "cancelled": 3, "unknown": 2,
        }
        if redacted:
            logs, summary, valid = _result_renderer().render(result, "DeploymentRun", 130, "github")
            assert valid and logs[0] == "Status failed. Sites 5. Operations 10. Interrupted yes."
            published = output.out + output.err + logged + "\n".join(logs + summary)
            private = (*self.SITES, *(call.name for call in submitted.values()), _PROVIDER_CANARY)
            assert [text for text in private if text in published] == []
        else:
            sites = {site["target"]: site for site in result["sites"]}
            assert list(sites) == list(self.SITES)
            assert {name: [op["status"] for op in site["operations"]] for name, site in sites.items()} == {
                "s1-accepted": ["unknown", "not-run"],
                "s2-completes": ["succeeded", "cancelled"],
                "s3-rejected": ["failed", "not-run"],
                "s4-faults": ["unknown", "not-run"],
                "s5-queued": ["cancelled", "cancelled"],
            }
            for name in ("s1-accepted", "s4-faults"):
                assert sites[name]["operations"][0]["deploymentName"] == submitted[f"rg-{name}"].name
        assert _PROVIDER_CANARY not in output.out
        streams = output.out + output.err + logged
        assert [text for text in (_PARAMETER_CANARY, _OUTPUT_CANARY) if text in streams] == []
        assert output.err.count("Stopping after the operations already in progress finish") == 2
        assert [path for path in runtime.rglob("*") if path.is_file()] == []


class TestAnArcProxyThatIgnoresStopIsForced:
    """Each Site's kubectl step runs through its own Arc proxy, stopped on the way out.

    A proxy that ignores the graceful request is killed without an unbounded
    wait, and one that survives even that is left behind rather than holding up
    the run. The other Site's proxy receives only its own graceful request, and
    neither proxy changes the outcome its kubectl step reported.
    """

    @pytest.mark.parametrize("stubborn", [{"kill"}, set()], ids=["ignores-stop", "ignores-kill"])
    def test_a_proxy_that_ignores_stop_is_killed_without_holding_up_the_run(
        self, tmp_workspace, monkeypatch, capsys, stubborn,
    ):
        (tmp_workspace / "manifests" / "config.yaml").write_text("kind: ConfigMap\n", encoding="utf-8")
        for name in ("east", "west"):
            _write_site(tmp_workspace, name, parameters={"clusterName": f"{name}-cluster"})
        manifest = _write_manifest(tmp_workspace, "configure", sites=["east", "west"], parallel=2, steps=[{
            "name": "apply", "type": "kubectl", "operation": "apply", "files": ["manifests/config.yaml"],
            "arc": {"name": "{{ site.parameters.clusterName }}", "resourceGroup": "{{ site.resourceGroup }}"},
        }])
        proxies, by_pid, kubeconfigs = {}, {}, {}

        def start(argv, **_options):
            cluster = argv[argv.index("-n") + 1]
            kubeconfigs[argv[argv.index("--file") + 1]] = cluster
            east = cluster == "east-cluster"
            # Process IDs above the Linux and macOS limits, so a stray signal reaches no real process.
            proxy = StubbornProcess(
                stubborn if east else {"stop", "kill"}, pid=2**22 + (1 if east else 2),
                stdout=io.StringIO(""), stderr=io.StringIO(f"proxy diagnostic {_PROVIDER_CANARY}\n"),
            )
            proxies[cluster] = by_pid[proxy.pid] = proxy
            return proxy

        def process_group(pid):
            if pid not in by_pid:
                raise ProcessLookupError(pid)
            return pid

        def apply(call):
            if kubeconfigs[call.kubeconfig] == "east-cluster":
                return 0, "configmap/config configured\n", ""
            return 1, "", f"error: the server rejected the request: {_PROVIDER_CANARY}\n"

        _ProviderProcesses(monkeypatch, apply)
        monkeypatch.setattr("siteops.executor.subprocess.Popen", start)
        monkeypatch.setattr("siteops.executor.os.getpgid", process_group, raising=False)
        monkeypatch.setattr(
            "siteops.executor.os.killpg", lambda group, signum: by_pid[process_group(group)].send_signal(signum),
            raising=False,
        )
        # Readiness has its own tests. Here each proxy is ready as soon as it starts.
        monkeypatch.setattr("siteops.executor._probe_arc_proxy_ready", lambda *args, **kwargs: True)

        assert _siteops("-w", str(tmp_workspace), "deploy", str(manifest), "--yes", "--output", "json") == 1

        output = capsys.readouterr()
        result = json.loads(output.out)
        assert {site["target"]: [op["status"] for op in site["operations"]] for site in result["sites"]} == {
            "east": ["succeeded"], "west": ["unknown"],
        }
        east, west = proxies["east-cluster"], proxies["west-cluster"]
        assert (east.requests, east.unbounded_waits) == (["stop", "kill"], 0)
        assert (east.poll() is None) is ("kill" not in stubborn)
        assert (west.requests, west.unbounded_waits) == (["stop"], 0) and west.poll() is not None
        assert [path for path in kubeconfigs if Path(path).exists()] == []
        assert _PROVIDER_CANARY not in output.out



def _arc_proxies(monkeypatch, clusters, behaviour):
    """Start a stand-in Arc proxy per cluster, honoring the stop requests `behaviour(cluster)` names.

    Each cluster's process ID comes from its place in `clusters`, so proxies
    that Sites start on parallel threads never share one.
    """
    proxies, by_pid, kubeconfigs = {}, {}, {}

    def start(argv, **_options):
        cluster = argv[argv.index("-n") + 1]
        kubeconfigs[argv[argv.index("--file") + 1]] = cluster
        # Process IDs above the Linux and macOS limits, so a stray signal reaches no real process.
        proxy = StubbornProcess(
            behaviour(cluster), pid=2**22 + 1 + clusters.index(cluster),
            stdout=io.StringIO(""), stderr=io.StringIO(""),
        )
        proxies[cluster] = by_pid[proxy.pid] = proxy
        return proxy

    def process_group(pid):
        if pid not in by_pid:
            raise ProcessLookupError(pid)
        return pid

    monkeypatch.setattr("siteops.executor.subprocess.Popen", start)
    monkeypatch.setattr("siteops.executor.os.getpgid", process_group, raising=False)
    monkeypatch.setattr(
        "siteops.executor.os.killpg", lambda group, signum: by_pid[process_group(group)].send_signal(signum),
        raising=False,
    )
    # Readiness has its own tests. Here each proxy is ready as soon as it starts.
    monkeypatch.setattr("siteops.executor._probe_arc_proxy_ready", lambda *args, **kwargs: True)
    return proxies, kubeconfigs


def test_parallel_proxy_doubles_never_share_a_process_id(monkeypatch):
    # Both Sites build their proxy at the same moment, as parallel workers can.
    together = threading.Barrier(2, timeout=10)

    class Simultaneous(StubbornProcess):
        def __init__(self, *args, **kwargs):
            together.wait()
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(sys.modules[__name__], "StubbornProcess", Simultaneous)
    proxies, _ = _arc_proxies(monkeypatch, ["east-cluster", "west-cluster"], lambda cluster: {"stop"})
    start = subprocess.Popen
    workers = [
        threading.Thread(target=start, args=(["az", "connectedk8s", "proxy", "-n", cluster, "--file", cluster],))
        for cluster in ("east-cluster", "west-cluster")
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)

    assert {cluster: proxy.pid for cluster, proxy in proxies.items()} == {
        "east-cluster": 2**22 + 1, "west-cluster": 2**22 + 2,
    }


class TestArcProxyStopWarningsReachEveryResultConsumer:
    """Forced and unconfirmed proxy stops in a mixed fleet reach the document and both renderers.

    Two Sites' proxies need a kill, one survives it, and one stops when asked.
    Two kubectl steps succeed and two fail, so the run fails. The warnings
    keep their registered text, count each occurrence and change no outcome.
    """

    SITES = {
        # Site: (proxy honors, kubectl apply succeeds)
        "east": ({"kill"}, True),
        "west": ({"kill"}, False),
        "north": (set(), True),
        "south": ({"stop", "kill"}, False),
    }

    @pytest.mark.parametrize("redacted", [False, True], ids=["local", "redacted"])
    def test_each_warning_is_published_once_with_its_count(
        self, tmp_workspace, monkeypatch, capsys, caplog, redacted,
    ):
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
        caplog.set_level(logging.WARNING, logger="siteops")
        (tmp_workspace / "manifests" / "config.yaml").write_text("kind: ConfigMap\n", encoding="utf-8")
        for name in self.SITES:
            _write_site(tmp_workspace, name, parameters={"clusterName": f"{name}-cluster"})
        manifest = _write_manifest(tmp_workspace, "configure", sites=list(self.SITES), parallel=4, steps=[{
            "name": "apply", "type": "kubectl", "operation": "apply", "files": ["manifests/config.yaml"],
            "arc": {"name": "{{ site.parameters.clusterName }}", "resourceGroup": "{{ site.resourceGroup }}"},
        }])
        proxies, kubeconfigs = _arc_proxies(
            monkeypatch, [f"{name}-cluster" for name in self.SITES],
            lambda cluster: self.SITES[cluster.removesuffix("-cluster")][0],
        )

        def apply(call):
            if self.SITES[kubeconfigs[call.kubeconfig].removesuffix("-cluster")][1]:
                return 0, "configmap/config configured\n", ""
            return 1, "", "error: the server rejected the request\n"

        _ProviderProcesses(monkeypatch, apply)

        exit_code = _siteops(
            "-w", str(tmp_workspace), "deploy", str(manifest), "--yes", "--output", "json",
            "--projection", "publishable",
        )

        output = capsys.readouterr()
        result = json.loads(output.out)
        assert exit_code == result["exitCode"] == 1
        assert result["summary"]["operations"]["counts"]["succeeded"] == 2
        assert {name: proxy.requests for name, proxy in proxies.items()} == {
            "east-cluster": ["stop", "kill"], "west-cluster": ["stop", "kill"],
            "north-cluster": ["stop", "kill"], "south-cluster": ["stop"],
        }
        warnings = {item["code"]: item for item in result["diagnostics"] if item["severity"] == "warning"}
        assert warnings == {
            "warning.arc-proxy-stop-forced": {
                **public_document(REGISTRY["warning.arc-proxy-stop-forced"].member, "warning"), "occurrences": 2,
            },
            "warning.arc-proxy-exit-unconfirmed": public_document(
                REGISTRY["warning.arc-proxy-exit-unconfirmed"].member, "warning",
            ),
        }
        # The warning lines on stderr name a cluster only in a local run.
        clusters = [f"{name}-cluster" for name in self.SITES]
        logged = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
        named = [cluster for cluster in clusters if any(f"cluster '{cluster}'" in line for line in logged)]
        assert len(logged) == 3
        assert named == ([] if redacted else ["east-cluster", "west-cluster", "north-cluster"])
        assert [cluster for cluster in clusters if cluster in output.out] == []

        renderer = _result_renderer()
        for platform, prefix in (("ado", "##vso[task.logissue type=warning]"), ("github", "::warning::")):
            logs, summary, valid = renderer.render(result, "DeploymentRun", exit_code, platform)
            assert valid
            forced = [line for line in logs if line.startswith(f"{prefix}warning.arc-proxy-stop-forced")]
            unconfirmed = [line for line in logs if line.startswith(f"{prefix}warning.arc-proxy-exit-unconfirmed")]
            assert [line.startswith(f"{prefix}warning.arc-proxy-stop-forced (2 occurrences): ") for line in forced] == [True]
            assert [line.startswith(f"{prefix}warning.arc-proxy-exit-unconfirmed: ") for line in unconfirmed] == [True]
            rendered = "\n".join(logs + summary)
            assert [cluster for cluster in clusters if cluster in rendered] == []


class TestExecutionSettingsAreCheckedBeforeAnySubmission:
    """`deploy` checks the settings its operations read before it submits anything.

    An ARM step comes first and a kubectl or wait step second. An unusable
    setting for the second step used to fail only that step, after the ARM
    deployment was already submitted. Commands that submit nothing still run.
    """

    ARC = (
        f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-east/providers/"
        "Microsoft.Kubernetes/connectedClusters/east-cluster"
    )
    LATER = {
        "kubectl": {
            "name": "apply", "type": "kubectl", "operation": "apply", "files": ["manifests/config.yaml"],
            "arc": {"name": "east-cluster", "resourceGroup": "{{ site.resourceGroup }}"},
        },
        "wait": {
            "name": "settle", "type": "wait", "timeoutMinutes": 1, "pollIntervalSeconds": 1,
            "condition": {"type": "arm-tag", "resourceId": ARC, "tagKey": "state", "expectedValue": "ready"},
        },
    }

    @pytest.fixture
    def mixed(self, tmp_workspace):
        (tmp_workspace / "manifests" / "config.yaml").write_text("kind: ConfigMap\n", encoding="utf-8")
        _write_site(tmp_workspace, "east")
        _write_arm_template(tmp_workspace / "templates" / "base.json", [])

        def manifest(later):
            return _write_manifest(tmp_workspace, f"mixed-{later}", sites=["east"], steps=[
                {"name": "base", "template": "templates/base.json"}, self.LATER[later],
            ])

        return tmp_workspace, manifest

    @staticmethod
    def _submissions(provider):
        return [call.action for call in provider.calls if call.action.endswith(" create") or call.action == "apply"]

    @pytest.mark.parametrize(("later", "variable"), [
        ("kubectl", "SITEOPS_ARC_PROXY_WAIT"),
        ("kubectl", "SITEOPS_ARC_PROXY_MAX_PORT_RETRIES"),
        ("wait", "SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS"),
    ])
    @pytest.mark.parametrize("value", ["soon", "0"])
    @pytest.mark.parametrize("redacted", [False, True], ids=["local", "redacted"])
    def test_an_unusable_setting_stops_the_deployment_before_the_first_submission(
        self, mixed, monkeypatch, capsys, later, variable, value, redacted,
    ):
        workspace, manifest = mixed
        path = manifest(later)
        monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1" if redacted else "0")
        monkeypatch.setenv(variable, value)
        provider = _ProviderProcesses(monkeypatch, lambda call: (0, _deployment_state("Succeeded"), ""))

        assert _siteops("-w", str(workspace), "validate", str(path)) == 0
        assert _siteops("-w", str(workspace), "plan", str(path), "--describe") == 0
        capsys.readouterr()
        exit_code = _siteops(
            "-w", str(workspace), "deploy", str(path), "--yes", "--output", "json", "--projection", "publishable",
        )

        output = capsys.readouterr()
        result = json.loads(output.out)
        assert exit_code == result["exitCode"] == 1
        assert (result["status"], result["summary"]["operations"]["total"]) == ("invalid", 0)
        assert result["diagnostics"] == [
            public_document(REGISTRY["run.execution-setting-invalid"].member, "error"),
        ]
        assert self._submissions(provider) == []
        assert f"Error: {variable} must be a whole number of " in output.err

    @pytest.mark.parametrize("spelling", ["+3", "1_000", " 7 "])
    def test_a_usable_spelling_deploys_and_a_setting_no_operation_reads_is_not_checked(
        self, mixed, monkeypatch, capsys, spelling,
    ):
        workspace, manifest = mixed
        path = manifest("kubectl")
        monkeypatch.setenv("SITEOPS_ARC_PROXY_WAIT", spelling)
        monkeypatch.setenv("SITEOPS_ARC_PROXY_MAX_PORT_RETRIES", spelling)
        # Only a wait step reads this one, and the deployment has none.
        monkeypatch.setenv("SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS", "soon")
        _arc_proxies(monkeypatch, ["east-cluster"], lambda cluster: {"stop", "kill"})

        def answer(call):
            if call.action == "apply":
                return 0, "configmap/config configured\n", ""
            return 0, _deployment_state("Succeeded"), ""

        provider = _ProviderProcesses(monkeypatch, answer)

        exit_code = _siteops("-w", str(workspace), "deploy", str(path), "--yes", "--output", "json")

        assert exit_code == 0, capsys.readouterr().err
        assert self._submissions(provider) == ["deployment group create", "apply"]

class TestSitePropertySelectionReachesTheSubmission:
    """An indexed `forEach` loads parameter files named by one element of a Site list.

    An absent key loads nothing, as an omitted property does. A missing index,
    a null element or the wrong container type blocks the plan, so nothing is
    submitted.
    """

    @pytest.mark.parametrize(("rollout", "submitted"), [
        ({"waves": [["base"], ["canary"]]}, {"zone": "z1", "tier": "canary"}),
        ({}, {"zone": "z1"}),
        ({"waves": [["base"]]}, None),
        ({"waves": [["base"], None]}, None),
        ({"waves": {"1": ["canary"]}}, None),
        ([["base"], ["canary"]], None),
    ], ids=["selected", "absent", "missing-index", "null-element", "mapping", "list-parent"])
    def test_indexed_selection_reaches_the_submission_or_blocks_it(
        self, tmp_workspace, monkeypatch, capsys, rollout, submitted,
    ):
        _write_site(tmp_workspace, "plant", properties={"rollout": rollout})
        _write_arm_template(tmp_workspace / "templates" / "wave.json", ["zone"], tier="standard")
        (tmp_workspace / "parameters" / "zone.yaml").write_text("zone: z1\n", encoding="utf-8")
        (tmp_workspace / "parameters" / "waves").mkdir()
        for name in ("base", "canary"):
            (tmp_workspace / "parameters" / "waves" / f"{name}.yaml").write_text(f"tier: {name}\n", encoding="utf-8")
        manifest = _write_manifest(tmp_workspace, "wave", sites=["plant"], parameters=[
            "parameters/zone.yaml",
            {"path": "parameters/waves/{{ item }}.yaml", "forEach": "{{ site.properties.rollout.waves[1] }}"},
        ], steps=[{"name": "deploy", "template": "templates/wave.json"}])
        provider = _ProviderProcesses(monkeypatch, lambda call: (0, _deployment_state("Succeeded"), ""))

        code = _siteops("-w", str(tmp_workspace), "deploy", str(manifest), "--yes", "--output", "json")

        result = json.loads(capsys.readouterr().out)
        if submitted is None:
            assert (code, result["status"]) == (1, "invalid")
            assert "parameter-selection.invalid" in [item["code"] for item in result["diagnostics"]]
            assert provider.calls == []
        else:
            assert (code, result["status"]) == (0, "succeeded")
            assert [call.parameters for call in provider.calls if call.action.endswith("create")] == [submitted]


def _alias_chain(levels):
    """A parameter file whose deepest value nests `levels` containers, built bottom-up from reused anchors.

    The file's mapping is the first level. Each `xN` list reuses the anchor before it, so the YAML
    stays flat while `x{levels - 2}` reaches the deepest level.
    """
    lines = ["tier: base", "x0: &x0 []", *(f"x{n}: &x{n} [*x{n - 1}]" for n in range(1, levels - 1))]
    return "\n".join(lines) + "\n"


def _tagged_nesting(tag, levels):
    """A parameter file whose deepest value nests `levels` containers through a `!!pairs`, `!!omap`
    or `!!set` collection.

    The file's mapping is the first level. A `!!pairs` or `!!omap` entry is a list holding one
    (key, value) tuple, two levels. A `!!set` holds only scalars, so it is the innermost level under
    plain lists.
    """
    if tag == "set":
        inner = "!!set {x}"
        for _ in range(levels - 2):
            inner = f"[{inner}]"
    else:
        inner = "x" if levels % 2 else "[x]"
        for _ in range((levels - 1) // 2):
            inner = f"!!{tag} [{{k: {inner}}}]"
    return f"tier: base\ndeep: {inner}\n"



# An integer YAML reads from hexadecimal without converting it to decimal. Printed in decimal it has
# about 4,817 digits, past Python's default limit of 4,300, so formatting it raises ValueError.
_UNPRINTABLE_INTEGER = "0x" + "f" * 4000


class TestOnePropertyPathGrammar:
    """`forEach`, `when`, value references and parameter file paths read one Site property path grammar.

    A segment is a name, which may contain `-`, or a name with one decimal index. The Manifest's
    expressions are checked when it loads, so `siteops validate` refuses any other spelling with or
    without targets. Parameter file values are read per Site, so `siteops plan` refuses theirs. A
    spelling that read something else in earlier releases is refused, never read differently, and
    nothing is submitted.
    """

    @pytest.fixture
    def workspace(self, tmp_workspace):
        _write_site(tmp_workspace, "plant", properties={
            "waves": [["base"], ["canary"]], "rollout-waves": [["base"], ["canary"]], "tiers": ["base", "canary"],
            "release-train": "canary", "flags": [False, True], "rollout-flags": [False, True], "off": False,
            "waves[x]": "canary",
        }, parameters={"zones": ["z0", "z1"], "zone-name": "z1"})
        _write_arm_template(tmp_workspace / "templates" / "wave.json", [], tier="standard")
        for folder, names in (("waves", ("base", "canary")), ("tiers", ("base", "canary", "False"))):
            (tmp_workspace / "parameters" / folder).mkdir()
            for name in names:
                (tmp_workspace / "parameters" / folder / f"{name}.yaml").write_text(f"tier: '{name}'\n", encoding="utf-8")
        return tmp_workspace

    @staticmethod
    def _run(workspace, monkeypatch, capsys, **manifest):
        """Validate, plan and deploy one Manifest for the Site.

        Returns each command's result, every submission, and deploy's exit code with the status
        in the JSON result it prints.
        """
        path = _write_manifest(workspace, "wave", sites=["plant"], **manifest)
        provider = _ProviderProcesses(monkeypatch, lambda call: (0, _deployment_state("Succeeded"), ""))
        validated = _siteops("-w", str(workspace), "validate", str(path))
        validation = " ".join(capsys.readouterr().err.split())
        planned = _siteops("-w", str(workspace), "plan", str(path))
        output = capsys.readouterr()
        planning = " ".join((output.out + output.err).split())
        deployed = _siteops("-w", str(workspace), "deploy", str(path), "--yes", "--output", "json")
        result = json.loads(capsys.readouterr().out)
        submitted = [call.parameters for call in provider.calls if call.action.endswith("create")]
        return validated, validation, planned, planning, submitted, (deployed, result["status"])

    @pytest.mark.parametrize(("path", "submitted"), [
        ("waves[1]", {"tier": "canary"}), ("rollout-waves[1]", {"tier": "canary"}),
        ("waves[-1]", None), ("waves[x]", None), ("waves[]", None), ("waves[1][0]", None), ("waves.[1]", None),
        ("[1]", None), ("waves[01]", None),
    ])
    def test_for_each_selects_by_index_or_refuses_the_path(self, workspace, monkeypatch, capsys, path, submitted):
        validated, validation, planned, planning, calls, _ = self._run(
            workspace, monkeypatch, capsys,
            parameters=[{"path": "parameters/waves/{{ item }}.yaml", "forEach": f"{{{{ site.properties.{path} }}}}"}],
            steps=[{"name": "deploy", "template": "templates/wave.json"}],
        )
        if submitted is not None:
            assert (validated, planned, calls) == (0, 0, [submitted])
        else:
            refusal = f"site.properties.{path} is not a valid property path."
            assert (validated, planned, calls) == (1, 1, [])
            assert refusal in validation and refusal in planning

    @pytest.mark.parametrize(("path", "runs", "refusal"), [
        ("flags[1]", True, None), ("flags[0]", False, None), ("flags[5]", False, None), ("off", False, None),
        ("missing", False, None), ("release-train", True, None),
        ("flags[x]", None, "site.properties.flags[x] is not a valid property path."),
        ("flags[-1]", None, "site.properties.flags[-1] is not a valid property path."),
        ("flags[1][0]", None, "site.properties.flags[1][0] is not a valid property path."),
        ("waves[x]", None, "site.properties.waves[x] is not a valid property path."),
        ("flags.[1]", None,
         "site.properties.flags.[1] is not a valid property path. Write the index after its name, as in "
         "site.properties.flags[1]."),
        ("flags[01]", None,
         "site.properties.flags[01] is not a valid property path. Write the index without leading zeros, as in "
         "site.properties.flags[1]."),
        ("rollout-flags[1]", None,
         "site.properties.rollout-flags[1] indexes a name that contains '-', which earlier releases read as a "
         "literal key, normally missing."),
    ])
    def test_when_reads_the_indexed_value_or_refuses_the_path(
        self, workspace, monkeypatch, capsys, path, runs, refusal,
    ):
        validated, validation, planned, planning, calls, _ = self._run(
            workspace, monkeypatch, capsys,
            steps=[{"name": "deploy", "template": "templates/wave.json", "when": f"{{{{ site.properties.{path} }}}}"}],
        )
        if refusal is None:
            assert (validated, planned, len(calls)) == (0, 0, runs)
        else:
            refusal = f"Invalid 'when' condition on step 'deploy': {refusal}"
            assert (validated, planned, calls) == (1, 1, [])
            assert refusal in validation and refusal in planning

    @pytest.mark.parametrize("level", ["manifest", "step"])
    @pytest.mark.parametrize(("path", "selected", "refusal"), [
        ("release-train", "canary", None), ("tiers[1]", "canary", None), ("off", "False", None),
        ("missing", None, "did not resolve for Site 'plant'"),
        ("waves[x]", None, "site.properties.waves[x] is not a valid property path."),
        ("tiers.[1]", None, "Write the index after its name, as in site.properties.tiers[1]."),
        ("tiers[01]", None, "Write the index without leading zeros, as in site.properties.tiers[1]."),
    ], ids=["hyphen", "index", "false", "omitted", "literal-key", "bare-index", "leading-zero"])
    def test_a_parameter_file_path_selects_by_the_grammar_or_refuses_it(
        self, workspace, monkeypatch, capsys, level, path, selected, refusal,
    ):
        file = f"parameters/tiers/{{{{ site.properties.{path} }}}}.yaml"
        step = {"name": "deploy", "template": "templates/wave.json"}
        validated, validation, planned, planning, calls, _ = self._run(
            workspace, monkeypatch, capsys,
            **({"parameters": [file], "steps": [step]} if level == "manifest" else {"steps": [{**step, "parameters": [file]}]}),
        )
        if refusal is None:
            assert (validated, planned, calls) == (0, 0, [{"tier": selected}])
        else:
            assert (validated, planned, calls) == (1, 1, [])
            assert refusal in validation and refusal in planning

    @pytest.mark.parametrize("level", ["manifest", "step"])
    @pytest.mark.parametrize(("properties", "path", "refusal"), [
        ({"tiers": ["base", "canary"], "tiers[1]": "base"}, "tiers[1]",
         "but Site 'plant' has the property key 'tiers[1]', which earlier releases read instead."),
        ({"rollout": {"tiers": ["base", "canary"], "tiers[1]": "base"}}, "rollout.tiers[1]",
         "but Site 'plant' has the property key 'tiers[1]', which earlier releases read instead."),
        ({"tiers": ["base", "canary"], "tiers[01]": "base"}, "tiers[01]",
         "site.properties.tiers[01] is not a valid property path. Write the index without leading zeros"),
        ({"tiers": ["base", "canary"], "tiers[1]": "base"}, "tiers[01]",
         "site.properties.tiers[01] is not a valid property path. Write the index without leading zeros"),
    ], ids=["same-spelling", "nested", "padded-key", "padded-path"])
    def test_a_parameter_file_path_refuses_a_key_earlier_releases_read(
        self, workspace, monkeypatch, capsys, level, properties, path, refusal,
    ):
        """Before v1.0.0b8 a parameter file path read each dotted segment, as written, as a literal key."""
        _write_site(workspace, "plant", properties=properties)
        file = f"parameters/tiers/{{{{ site.properties.{path} }}}}.yaml"
        step = {"name": "deploy", "template": "templates/wave.json"}
        validated, validation, planned, planning, calls, _ = self._run(
            workspace, monkeypatch, capsys,
            **({"parameters": [file], "steps": [step]} if level == "manifest" else {"steps": [{**step, "parameters": [file]}]}),
        )
        assert (validated, planned, calls) == (1, 1, [])
        assert refusal in validation and refusal in planning

    @pytest.mark.parametrize("level", ["manifest", "step"])
    @pytest.mark.parametrize(("reference", "submitted", "refusal"), [
        ("site.properties.tiers[1]", "canary", None), ("site.properties.release-train", "canary", None),
        ("site.properties.off", False, None), ("site.parameters.zones[1]", "z1", None),
        ("site.parameters.zone-name", "z1", None),
        ("site.properties.waves[x]", None, "site.properties.waves[x] is not a valid property path."),
        ("site.properties.tiers.[1]", None, "Write the index after its name, as in site.properties.tiers[1]."),
        ("site.parameters.zones.[1]", None, "Write the index after its name, as in site.parameters.zones[1]."),
        ("site.properties.tiers[01]", None, "Write the index without leading zeros, as in site.properties.tiers[1]."),
        ("site.properties.", None, "'{{ site.properties. }}' is not a valid reference."),
        ("site.parameters.zone name", None, "'{{ site.parameters.zone name }}' is not a valid reference."),
    ])
    def test_a_parameter_value_resolves_by_the_grammar_or_validation_refuses_it(
        self, workspace, monkeypatch, capsys, level, reference, submitted, refusal,
    ):
        (workspace / "parameters" / "tier.yaml").write_text(f"tier: '{{{{ {reference} }}}}'\n", encoding="utf-8")
        step = {"name": "deploy", "template": "templates/wave.json"}
        file = "parameters/tier.yaml"
        validated, validation, planned, planning, calls, _ = self._run(
            workspace, monkeypatch, capsys,
            **({"parameters": [file], "steps": [step]} if level == "manifest" else {"steps": [{**step, "parameters": [file]}]}),
        )
        if refusal is None:
            assert (validated, planned, calls) == (0, 0, [{"tier": submitted}])
        else:
            assert (validated, planned, calls) == (1, 1, [])
            assert refusal in validation and refusal in planning

    @pytest.mark.parametrize("level", ["manifest", "step"])
    def test_only_the_plan_reads_whether_the_site_sets_a_referenced_value(self, workspace, monkeypatch, capsys, level):
        """Validation checks how a parameter file spells each reference. The plan resolves it for each Site."""
        (workspace / "parameters" / "tier.yaml").write_text("tier: '{{ site.properties.missing }}'\n", encoding="utf-8")
        step = {"name": "deploy", "template": "templates/wave.json"}
        file = "parameters/tier.yaml"
        validated, _, planned, planning, calls, _ = self._run(
            workspace, monkeypatch, capsys,
            **({"parameters": [file], "steps": [step]} if level == "manifest" else {"steps": [{**step, "parameters": [file]}]}),
        )
        assert (validated, planned, calls) == (0, 1, [])
        assert "contains an unresolved or unsupported template." in planning

    @pytest.mark.parametrize(("place", "valid", "malformed"), [
        ("forEach", "waves[1]", "waves[-1]"),
        ("manifest-file", "tiers[1]", "waves[x]"),
        ("step-file", "release-train", "tiers.[1]"),
        ("when", "flags[1]", "rollout-flags[1]"),
        ("kubectl", "cluster-name", "clusters[x]"),
        ("wait", "machine.id", "machines.[0]"),
    ])
    def test_validation_without_targets_checks_every_manifest_expression(
        self, tmp_workspace, capsys, place, valid, malformed,
    ):
        def validate(path):
            reference = f"{{{{ site.properties.{path} }}}}"
            step = {"name": "deploy", "template": "templates/wave.json"}
            manifest = {
                "forEach": {"parameters": [{"path": "parameters/{{ item }}.yaml", "forEach": reference}], "steps": [step]},
                "manifest-file": {"parameters": [f"parameters/{reference}.yaml"], "steps": [step]},
                "step-file": {"steps": [{**step, "parameters": [f"parameters/{reference}.yaml"]}]},
                "when": {"steps": [{**step, "when": reference}]},
                "kubectl": {"steps": [{"name": "deploy", "type": "kubectl", "operation": "apply",
                                       "arc": {"name": reference, "resourceGroup": "rg"}, "files": ["apply.yaml"]}]},
                "wait": {"steps": [{"name": "deploy", "type": "wait", "condition": {
                    "type": "arm-tag", "resourceId": f"/machines/{reference}", "tagKey": "state", "expectedValue": "ready",
                }}]},
            }[place]
            code = _siteops("-w", str(tmp_workspace), "validate", str(_write_manifest(tmp_workspace, "library", **manifest)))
            return code, " ".join(capsys.readouterr().err.split())

        _write_arm_template(tmp_workspace / "templates" / "wave.json", [], tier="standard")
        (tmp_workspace / "apply.yaml").write_text("kind: ConfigMap\n", encoding="utf-8")
        assert validate(valid) == (0, "")
        code, error = validate(malformed)
        assert code == 1
        assert f"site.properties.{malformed} " in error

    @pytest.mark.parametrize(("place", "valid", "refused", "refusal"), [
        ("manifest-file", "parameters/{{ site.properties.tier }}.yaml", "parameters/{{ site.properties. }}.yaml",
         "'{{ site.properties. }}' is not a valid reference."),
        ("step-file", "parameters/{{ site.properties.tier }}.yaml", "parameters/{{ site.properties.tier name }}.yaml",
         "'{{ site.properties.tier name }}' is not a valid reference."),
        ("wait-failure", "failed-{{ site.properties.state }}", "failed-{{ site.properties.state[x] }}",
         "site.properties.state[x] is not a valid property path."),
        ("manifest-file", "parameters/{{ site.properties.zone }}.yaml", "parameters/{{ site.parameters.zone }}.yaml",
         "A parameter file path cannot read '{{ site.parameters.zone }}'."),
        ("step-file", "parameters/{{ site.properties.zone }}.yaml", "parameters/{{ site.parameters.zone }}.yaml",
         "A parameter file path cannot read '{{ site.parameters.zone }}'."),
    ], ids=["empty-path", "spaced-path", "wait-failure-pattern", "manifest-file-parameters", "step-file-parameters"])
    def test_validation_without_targets_refuses_a_reference_it_cannot_read(
        self, tmp_workspace, capsys, place, valid, refused, refusal,
    ):
        def validate(text):
            step = {"name": "deploy", "template": "templates/wave.json"}
            manifest = {
                "manifest-file": {"parameters": [text], "steps": [step]},
                "step-file": {"steps": [{**step, "parameters": [text]}]},
                "wait-failure": {"steps": [{"name": "deploy", "type": "wait", "condition": {
                    "type": "arm-tag", "resourceId": "/machines/m", "tagKey": "state", "expectedValue": "ready",
                    "failurePattern": text,
                }}]},
            }[place]
            code = _siteops("-w", str(tmp_workspace), "validate", str(_write_manifest(tmp_workspace, "library", **manifest)))
            return code, " ".join(capsys.readouterr().err.split())

        _write_arm_template(tmp_workspace / "templates" / "wave.json", [], tier="standard")
        assert validate(valid) == (0, "")
        code, error = validate(refused)
        assert code == 1 and refusal in error

    @pytest.mark.parametrize("level", ["manifest", "step"])
    @pytest.mark.parametrize(("content", "refusal"), [
        ("tier: base\nloop: &loop\n  - *loop\n", "it refers to itself through a YAML alias."),
        ("tier: base\nshared: &shared {zone: z1}\ncopy: *shared\nagain: *shared\n", None),
        ("tier: base\ndeep: " + "[" * 101 + "]" * 101 + "\n", "it nests deeper than 100 levels as written."),
        ("tier: base\ndeep: " + "[" * 2000 + "]" * 2000 + "\n", "it nests deeper than 100 levels as written."),
        ("tier: base\n" + "".join(
            f"l{level}: &l{level} [{', '.join([f'*l{level - 1}'] * 10) if level else ', '.join(['x'] * 10)}]\n"
            for level in range(7)
        ), "it repeats YAML aliases more than Site Ops reads."),
        (_alias_chain(100), None),
        (_alias_chain(101), "it nests deeper than 100 levels."),
        (_alias_chain(1001), "it repeats YAML aliases more than Site Ops reads."),
    ], ids=["cycle", "shared", "deep", "deeper-than-the-reader", "expanded", "alias-chain-at-limit",
            "alias-chain-over-limit", "alias-chain-far-over-limit"])
    def test_validation_without_targets_bounds_parameter_file_data(self, tmp_workspace, capsys, level, content, refusal):
        """A parameter file is read whole by every plan, so validation refuses data it cannot walk."""
        _write_arm_template(tmp_workspace / "templates" / "wave.json", [], tier="standard")
        (tmp_workspace / "parameters" / "data.yaml").write_text(content, encoding="utf-8")
        step = {"name": "deploy", "template": "templates/wave.json"}
        manifest = (
            {"parameters": ["parameters/data.yaml"], "steps": [step]} if level == "manifest"
            else {"steps": [{**step, "parameters": ["parameters/data.yaml"]}]}
        )
        code = _siteops("-w", str(tmp_workspace), "validate", str(_write_manifest(tmp_workspace, "library", **manifest)))
        error = " ".join(capsys.readouterr().err.split())
        if refusal is None:
            assert (code, error) == (0, "")
        else:
            assert code == 1 and refusal in error

    @pytest.mark.parametrize("level", ["manifest", "step"])
    @pytest.mark.parametrize(("content", "refusal"), [
        ("tier: base\nloop: &loop\n  - *loop\n", "it refers to itself through a YAML alias."),
        (_alias_chain(101), "it nests deeper than 100 levels."),
        (_alias_chain(1001), "it repeats YAML aliases more than Site Ops reads."),
        (_alias_chain(100), None),
    ], ids=["cycle", "alias-chain-over-limit", "alias-chain-far-over-limit", "alias-chain-at-limit"])
    def test_a_plan_refuses_parameter_data_it_cannot_resolve(self, workspace, monkeypatch, capsys, level, content, refusal):
        """Plan resolves parameter data recursively, so data past the bounds stops with a fixed message."""
        (workspace / "parameters" / "data.yaml").write_text(content, encoding="utf-8")
        step = {"name": "deploy", "template": "templates/wave.json"}
        file = "parameters/data.yaml"
        validated, validation, planned, planning, calls, deployed = self._run(
            workspace, monkeypatch, capsys,
            **({"parameters": [file], "steps": [step]} if level == "manifest" else {"steps": [{**step, "parameters": [file]}]}),
        )
        if refusal is None:
            assert (validated, planned, deployed) == (0, 0, (0, "succeeded"))
            assert [call["tier"] for call in calls] == ["base"]
        else:
            refusal = f"data.yaml' cannot be read: {refusal}"
            assert (validated, planned, deployed, calls) == (1, 1, (1, "invalid"), [])
            assert refusal in validation and refusal in planning

    @pytest.mark.parametrize("level", ["manifest", "step"])
    @pytest.mark.parametrize(("tag", "levels"), [
        ("pairs", 100), ("pairs", 101), ("pairs", 401), ("omap", 100), ("omap", 101), ("omap", 401),
        ("set", 100), ("set", 101),
    ])
    def test_tagged_yaml_collections_count_toward_the_nesting_limit(
        self, workspace, monkeypatch, capsys, level, tag, levels,
    ):
        """The tuples and sets that `!!pairs`, `!!omap` and `!!set` build nest like any other container.

        Uncounted, 401 levels of either pair tag could pass the walk and exhaust the stack when the
        loader copied the data.
        """
        (workspace / "parameters" / "data.yaml").write_text(_tagged_nesting(tag, levels), encoding="utf-8")
        step = {"name": "deploy", "template": "templates/wave.json"}
        file = "parameters/data.yaml"
        files = {"parameters": [file], "steps": [step]} if level == "manifest" else {"steps": [{**step, "parameters": [file]}]}
        provider = _ProviderProcesses(monkeypatch, lambda call: (0, _deployment_state("Succeeded"), ""))

        def run(*arguments):
            code = _siteops("-w", str(workspace), *arguments)
            output = capsys.readouterr()
            return code, " ".join((output.out + output.err).split())

        results = [
            run("validate", str(_write_manifest(workspace, "library", **files))),
            run("plan", str(_write_manifest(workspace, "configured", sites=["plant"], **files)), "--describe"),
            run("plan", str(workspace / "manifests" / "configured.yaml")),
        ]
        if levels > 100:
            assert [code for code, _ in results] == [1, 1, 1]
            assert all("cannot be read: it nests deeper than 100 levels as written." in text for _, text in results)
        else:
            assert [code for code, _ in results] == [0, 0, 0]
        assert provider.calls == []

    @pytest.mark.parametrize("level", ["manifest", "step"])
    def test_a_set_is_walked_without_formatting_its_members(self, workspace, monkeypatch, capsys, level):
        """A `!!set` of mixed scalars, one too large to print in decimal, is accepted as before."""
        (workspace / "parameters" / "data.yaml").write_text(
            f"tier: base\nmixed: !!set {{{_UNPRINTABLE_INTEGER}, 7, 2.5, true, 2026-11-30, bravo, alpha}}\n",
            encoding="utf-8",
        )
        step = {"name": "deploy", "template": "templates/wave.json"}
        file = "parameters/data.yaml"
        files = {"parameters": [file], "steps": [step]} if level == "manifest" else {"steps": [{**step, "parameters": [file]}]}
        provider = _ProviderProcesses(monkeypatch, lambda call: (0, _deployment_state("Succeeded"), ""))

        validated = _siteops("-w", str(workspace), "validate", str(_write_manifest(workspace, "library", **files)))
        validation = capsys.readouterr()
        configured = _write_manifest(workspace, "configured", sites=["plant"], **files)
        described = _siteops("-w", str(workspace), "plan", str(configured), "--describe")
        description = capsys.readouterr()
        assert (validated, validation.err) == (0, "")
        assert (described, description.err.count("Error")) == (0, 0)
        assert provider.calls == []
