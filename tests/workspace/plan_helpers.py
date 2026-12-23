"""Plan workspace Manifests offline, with Bicep builds answered locally, for the workspace tests."""

import json
import re
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

from siteops.compilation import TemplateCompilationSession
from siteops.orchestrator import Orchestrator
from siteops.planning import (
    DeploymentOperation,
    LiteralValue,
    PlanDisposition,
    PlanIntent,
    PlanStatus,
)
from tests.test_orchestrator_planning import _arm_template, _RecordingToolRunner

MANUAL = [
    "siteName=plant-one", "subscription=00000000-0000-0000-0000-000000000001",
    "resourceGroup=rg-existing", "location=eastus", "clusterName=existing-arc",
]


def _session(tmp_path: Path) -> TemplateCompilationSession:
    runner = _RecordingToolRunner()

    def compile_locally(argv, timeout):
        result = runner(argv, timeout)
        if argv[1:3] == ("bicep", "build"):
            source = Path(argv[argv.index("--file") + 1]).read_text(encoding="utf-8")
            parameters = {
                name: {
                    "type": kind if kind in {"string", "bool", "int", "object", "array"} else "object",
                    "defaultValue": None,
                }
                for name, kind in re.findall(r"^param\s+(\w+)\s+(\w+)", source, re.MULTILINE)
            }
            template = _arm_template(parameters)
            template["outputs"] = {
                name: {"type": kind, "value": None}
                for name, kind in re.findall(r"^output\s+(\w+)\s+(\w+)", source, re.MULTILINE)
            }
            Path(argv[argv.index("--outfile") + 1]).write_text(
                json.dumps(template), encoding="utf-8",
            )
        return result

    return TemplateCompilationSession(
        command_runner=compile_locally, tool_resolver=lambda name: str(tmp_path / name),
    )


def _plan(workspace: Path, tmp_path: Path, manifest: str, monkeypatch, **selection):
    session = _session(tmp_path)
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: session)
    monkeypatch.setattr(subprocess, "Popen", MagicMock(side_effect=AssertionError("No real tools")))
    orchestrator = Orchestrator(workspace, site_config_root=selection.pop("site_config_root", None))
    result = orchestrator.build_plan(
        workspace / "manifests" / manifest / "manifest.yaml", intent=PlanIntent.EXECUTABLE, **selection,
    )
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    return result.plan


def _parameters(plan, step: str) -> dict:
    operation = next(op for op in plan.targets[0].operations if op.identity.step == step)
    assert operation.disposition is PlanDisposition.EXECUTE
    assert isinstance(operation.details, DeploymentOperation) and operation.details.parameters is not None
    return {
        entry.key.value: entry.value for entry in operation.details.parameters.entries
        if isinstance(entry.key, LiteralValue)
    }
