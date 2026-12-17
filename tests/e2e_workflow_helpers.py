"""Read and run the E2E workflow's steps, for the tests of that workflow."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from tests.yaml_documents import cached_safe_load

ROOT = Path(__file__).parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "e2e-test.yaml"


def _workflow() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def _parse_inputs(**changes: str) -> subprocess.CompletedProcess[str]:
    workflow = cached_safe_load(_workflow())
    step = next(
        item
        for item in workflow["jobs"]["prep"]["steps"]
        if item.get("name") == "Parse inputs"
    )
    match = re.search(r"<<'PY' >> \"\$GITHUB_OUTPUT\"\n(.*?)\n\s*PY", step["run"], re.S)
    assert match is not None
    environment = {
        "INPUT_SCENARIO": "aio",
        "INPUT_CANDIDATE_SET": "false",
        "INPUT_RELEASES": "2609",
        "INPUT_RG": "",
        "INPUT_CLUSTER": "",
        "INPUT_UPGRADE_TO": "",
        "INPUT_UPGRADE_FIRST_HOP": "",
        "INPUT_SECRET_SYNC_MODES": "enabled",
        "INPUT_OPCUA_MODES": "Stable",
        "INPUT_TESTS": "",
        "INPUT_PUBLISHED_RELEASE": "",
        "INPUT_PUBLISHED_SOURCE_SHA": "",
        "INPUT_PUBLISHED_JOURNEY": "configured",
        "INPUT_SKIP_TEARDOWN": "false",
        "INPUT_KEEP_ALIVE": "0",
        "RUN_ID": "42",
        **changes,
    }
    target = {
        "resource-group": environment.pop("INPUT_RG"),
        "cluster-name": environment.pop("INPUT_CLUSTER"),
        "custom-locations-oid": environment.pop("INPUT_OID", ""),
    }
    with tempfile.TemporaryDirectory() as directory:
        event_path = Path(directory) / "event.json"
        event_path.write_text(
            json.dumps({"inputs": target}), encoding="utf-8",
        )
        return subprocess.run(
            [sys.executable, "-c", match.group(1)],
            cwd=ROOT,
            env={**os.environ, **environment, "GITHUB_EVENT_PATH": str(event_path)},
            capture_output=True,
            text=True,
            check=False,
        )


def _embedded_python(run: str) -> list[str]:
    return re.findall(r"<<'PY'\n(.*?)\n\s*PY(?:\n|$)", run, re.S)


def _bash_executable() -> Path:
    if os.name == "nt":
        bash = Path(os.environ.get("ProgramFiles", "")) / "Git" / "bin" / "bash.exe"
        if not bash.is_file():
            pytest.skip("Git Bash is needed for Windows workflow checks.")
        return bash
    resolved = shutil.which("bash")
    if resolved is None:
        pytest.skip("Bash is needed for workflow checks.")
    return Path(resolved)


def _outputs(result):
    return dict(line.split("=", 1) for line in result.stdout.splitlines())
