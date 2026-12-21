"""Offline `az bicep snapshot` runs over workspace templates, for the workspace tests."""

import json
import subprocess
from pathlib import Path

from tests.workspace.conftest import az_path


def _bicep(value) -> str:
    """Write a JSON value as a Bicep literal."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'").replace("${", "\\${") + "'"
    if isinstance(value, list):
        return "[" + ", ".join(_bicep(item) for item in value) + "]"
    assert isinstance(value, dict), value
    return "{" + ", ".join(f"{_bicep(key)}: {_bicep(item)}" for key, item in value.items()) + "}"


def _snapshot(folder: Path, name: str, template: str, parameters: dict) -> subprocess.CompletedProcess:
    lines = [f"using '{template}'"]
    lines += [f"param {key} = {_bicep(value)}" for key, value in parameters.items()]
    (folder / f"{name}.bicepparam").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return subprocess.run(
        [az_path(), "bicep", "snapshot", "--file", str(folder / f"{name}.bicepparam")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, cwd=folder,
    )


def _snapshot_document(folder: Path, name: str, template: str, parameters: dict) -> dict:
    result = _snapshot(folder, name, template, parameters)
    assert result.returncode == 0, result.stderr
    return json.loads((folder / f"{name}.snapshot.json").read_text(encoding="utf-8"))
