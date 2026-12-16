"""Output guide examples use the engine's actual publishable contracts."""

import json
import re
from pathlib import Path

import pytest

from siteops import __version__, process_supervision
from siteops.arm_resources import _ERROR_TEXT
from siteops.diagnostics import REGISTRY, ProviderFailure
from siteops.orchestrator import Orchestrator
from siteops.planning import OperationIdentity, OperationKind, PlanProjection, TargetKind
from siteops.reporting import render_plain_run, serialize_run_json
from siteops.results import (
    OperationResult,
    OperationStatus,
    OutcomeReason,
    OutcomeReasonCode,
    RunResult,
    SiteResult,
)
from tests.test_content_diagnostics import workspace

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"


def _examples():
    return [json.loads(block) for block in re.findall(
        r"```json\n(.*?)\n```", (DOCS / "run-output.md").read_text(encoding="utf-8"), re.DOTALL,
    )]


def _operation(site, step, status, failure=None):
    reason = None if status is OperationStatus.SUCCEEDED else OutcomeReason(
        OutcomeReasonCode.CONDITION_FALSE if status is OperationStatus.SKIPPED else OutcomeReasonCode.OPERATION_FAILED,
    )
    return OperationResult(OperationIdentity(site, step), OperationKind.DEPLOYMENT, status, 0,
                           reason=reason, failure=failure)


def _document(sites):
    return json.loads(serialize_run_json(RunResult.from_sites(tuple(sites), elapsed=0),
                                        PlanProjection.PUBLISHABLE, engine_version=__version__))


@pytest.mark.parametrize("engine_version", [__version__, "9.8.7"])
def test_documented_validation_and_successful_run_match_real_results(tmp_path, monkeypatch, engine_version):
    monkeypatch.setitem(globals(), "__version__", engine_version)
    root = workspace(tmp_path, "valid")
    validation = Orchestrator(root).validate(root / "manifests" / "smoke.yaml").document("publishable", __version__)
    assert validation["summary"]["targetResolution"] == "not-requested"
    sites = [
        SiteResult.from_operations(target=name, kind=TargetKind.RESOURCE_GROUP, elapsed=0, operations=(
            _operation(name, "first", OperationStatus.SUCCEEDED),
            _operation(name, "second", OperationStatus.SKIPPED if index else OperationStatus.SUCCEEDED),
        ))
        for index, name in enumerate(("one", "two"))
    ]
    examples = {item["kind"]: item for item in _examples() if "kind" in item}
    for example in examples.values():
        example["engine"]["version"] = __version__
    assert examples["ValidationResult"] == validation
    assert examples["DeploymentRun"] == _document(sites)


def test_documented_plain_failure_guidance_matches_rendered_output(monkeypatch):
    monkeypatch.setattr("siteops.terminal.line_width", lambda *args: 72)
    operation = _operation("example", "first", OperationStatus.FAILED)
    site = SiteResult.from_operations(target="example", kind=TargetKind.RESOURCE_GROUP, operations=(operation,), elapsed=0)
    output = render_plain_run(RunResult.from_sites((site,), elapsed=0), redacted=False)
    section = re.search(r"  Failure diagnostics\n  -+\n.*?(?=\n\n)", output, re.DOTALL)
    assert section is not None
    text = (DOCS / "run-output.md").read_text(encoding="utf-8")
    assert section.group() in text


def test_documented_failure_aggregate_matches_logical_operations_and_registry():
    operations = (
        _operation("example", "first", OperationStatus.FAILED,
                   ProviderFailure("subscription-not-visible", "SubscriptionNotFound")),
        _operation("example", "second", OperationStatus.UNKNOWN, ProviderFailure("timeout")),
    )
    site = SiteResult.from_operations(target="example", kind=TargetKind.RESOURCE_GROUP, operations=operations, elapsed=0)
    expected = _document((site,))["summary"]["operations"]
    examples = [item for item in _examples() if "failureDiagnostics" in item]
    assert examples == [expected]


def test_the_diagnostic_guide_quotes_the_sigchld_refusal_as_a_deployment_step_reports_it():
    guide = " ".join((DOCS / "diagnostics.md").read_text(encoding="utf-8").split())
    assert f"`{process_supervision._sigchld_refusal('Azure CLI')}`" in guide


_PROXY_GUIDE = "https://learn.microsoft.com/cli/azure/use-azure-cli-successfully-troubleshooting#work-behind-a-proxy"


def _flat(text):
    return " ".join(text.replace("`", "").split()).lower()


def _guide_entry(code):
    """The paragraph under `## inputs.resource.<code>` and any headings that share it."""
    text = (DOCS / "diagnostics.md").read_text(encoding="utf-8")
    after = text.split(f"\n## inputs.resource.{code}\n", 1)[1]
    return re.sub(r"\A(?:## [^\n]*\n)*\n", "", after).split("\n## ", 1)[0]


def _table_row(path, code):
    rows = [line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith(f"| `{code}` |")]
    assert len(rows) == 1, f"{path.name} needs one `{code}` row"
    return rows[0]


@pytest.mark.parametrize(("code", "remedies"), [
    ("timeout", ["If Azure is throttling reads, wait a few minutes before you retry"]),
    ("throttled", ["Wait a few minutes, then run the command again"]),
    ("server-error", ["Run the command again later"]),
    ("tls-verification-disabled", [
        "for any nonempty value, including 0 and false",
        "a CA bundle that also holds the proxy's certificate",
        _PROXY_GUIDE,
    ]),
    ("invalid-endpoint", [
        "an HTTPS address that names only a host and optionally a port",
        "az cloud show",
        "endpoints.resourceManager",
        "az cloud set --name <cloud> to select a cloud that has such an endpoint",
        "az cloud update --endpoint-resource-manager <address> to correct it",
    ]),
])
def test_a_read_failure_gives_one_remedy_on_every_surface(code, remedies):
    surfaces = {
        "the read's message": _ERROR_TEXT[code.upper().replace("-", "_")],
        "the registry guidance": REGISTRY[f"inputs.resource.{code}"].guidance,
        "the diagnostic guide": _guide_entry(code),
        "the troubleshooting table": _table_row(DOCS / "troubleshooting.md", code),
        "the plugin table": _table_row(
            ROOT / "plugins" / "siteops" / "skills" / "troubleshoot-siteops" / "references" / "errors.md", code,
        ),
    }
    for remedy in remedies:
        missing = [name for name, text in surfaces.items() if _flat(remedy) not in _flat(text)]
        assert not missing, f"{remedy!r} is missing from {missing}"


def test_the_endpoint_guidance_states_what_each_path_checks():
    """A guided read stops only when Azure CLI refuses plain HTTP. Only a list checks the endpoint's whole form."""
    refusal = "does not use https"
    read_surfaces = {
        "the troubleshooting table": _table_row(DOCS / "troubleshooting.md", "invalid-endpoint"),
        "the plugin table": _table_row(
            ROOT / "plugins" / "siteops" / "skills" / "troubleshoot-siteops" / "references" / "errors.md",
            "invalid-endpoint",
        ),
        "the guided inputs guide": (DOCS / "guided-inputs.md").read_text(encoding="utf-8"),
    }
    for name, text in read_surfaces.items():
        assert refusal in _flat(text), name
        assert "must be an https address" not in _flat(text), name
    guide = _flat(_guide_entry("invalid-endpoint"))
    assert refusal in guide
    assert "a resource list checks the endpoint itself before its first request" in guide


@pytest.mark.parametrize("name", ["run-output.md", "plan-output.md", "ci-cd-setup.md", "migrating.md", "guided-inputs.md"])
def test_diagnostic_guide_links_resolve_to_permanent_entries(name):
    text = (DOCS / name).read_text(encoding="utf-8")
    links = re.findall(r"\[[^\]]+\]\((diagnostics\.md(?:#[^\)]+)?)\)", text)
    assert links, f"{name} must link to the diagnostic index."
    headings = (DOCS / "diagnostics.md").read_text(encoding="utf-8")
    anchors = {
        re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
        for title in re.findall(r"^#{1,6} (.+)$", headings, re.MULTILINE)
    }
    for link in links:
        _, _, anchor = link.partition("#")
        if anchor:
            assert anchor in anchors
    assert "blob/siteops%2Fv" not in text
