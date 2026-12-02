"""AIO release notices: a release file's notices reach install and upgrade as step warnings.

`aioReleaseNotices` in an AIO release file is the only source, so deprecating
a release is a change to that file alone. The step that already selects the
release returns the notices through `reports.warnings`. In aio-upgrade that is
the early check. The extension update receives the check's warnings only to
leave out the ones already reported, and reports only its own decision's
warnings, so it never reports a notice again.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from siteops.models import Manifest
from siteops.planning import resolve_plan_value
from tests.workspace.conftest import az_path
from tests.workspace.test_aio_extension_settings import _parameters, _plan
from tests.workspace.test_aio_upgrade_paths import IDENTITY, REPLICATED, _bicep, _writer

DEPRECATED = {"2512", "2602"}
REPORTING_STEPS = {
    "aio-install": ("aio-instance", "templates/aio/instance.bicep"),
    "aio-upgrade": ("check-upgrade-path", "templates/aio/upgrade/check-upgrade-path.bicep"),
}
SNAPSHOT_PARAMETERS = {
    "aio-install": {
        "clusterName": "arc", "clExtensionIds": [], "aioVersion": "1.4.112", "aioApiVersion": "2026-07-01",
        "schemaRegistryId": "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg"
        "/providers/Microsoft.DeviceRegistry/schemaRegistries/registry",
    },
    # A settled rerun, which the check passes with no warning of its own.
    "aio-upgrade": {
        "aio": _writer("1.4.112", "1.4.112")["aio"], "identity": IDENTITY, "broker": REPLICATED,
        "aioVersion": "1.4.112", "aioTrain": "stable",
    },
}


def _releases(workspace: Path) -> dict[str, dict]:
    folder = workspace / "parameters" / "aio-releases"
    return {path.stem: yaml.safe_load(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.yaml"))}


def _project(tmp_path: Path, release: str) -> Path:
    project = tmp_path / release
    (project / "sites").mkdir(parents=True)
    site = {
        "apiVersion": "siteops/v1", "kind": "Site", "name": "plant",
        "subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": "rg-existing",
        "location": "eastus", "parameters": {"clusterName": "existing-arc"},
        "properties": {"aioRelease": release, "deployOptions": {
            "enableGlobalSite": False, "enableEdgeSite": False, "enableSecretSync": False,
            "enableCertManager": True,
        }},
    }
    (project / "sites" / "plant.yaml").write_text(yaml.safe_dump(site), encoding="utf-8")
    return project


def _warnings(workspace: Path, root: Path, manifest: str, notices: list) -> list:
    """The reporting template's `warnings` output for the given notices, evaluated offline."""
    _, template = REPORTING_STEPS[manifest]
    shutil.copytree(workspace / "templates", root / "templates")
    parameters = {**SNAPSHOT_PARAMETERS[manifest], "aioReleaseNotices": notices}
    lines = [f"using '{template}'"] + [f"param {key} = {_bicep(value)}" for key, value in parameters.items()]
    (root / "probe.bicepparam").write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = subprocess.run(
        [az_path(), "bicep", "snapshot", "--file", str(root / "probe.bicepparam")],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, cwd=root,
    )
    assert result.returncode == 0, result.stderr
    return json.loads((root / "probe.snapshot.json").read_text(encoding="utf-8"))["outputs"]["warnings"]


def test_only_the_aio_1_2_releases_carry_a_notice(workspace):
    releases = _releases(workspace)
    upgrade_to = yaml.safe_load(
        (workspace / "templates" / "aio" / "upgrade" / "upgrade-paths.yaml").read_text(encoding="utf-8")
    )["releases"]["2609"]["upgradeFrom"]
    assert {name for name, release in releases.items() if release.get("aioReleaseNotices")} == DEPRECATED
    for name in DEPRECATED:
        (notice,) = releases[name]["aioReleaseNotices"]
        assert set(notice) == {"message"}, name
        assert notice["message"] == (
            f"AIO release {name} is deprecated because AIO 1.2 is outside Microsoft's support window. "
            "Upgrade to AIO release 2609, the newest AIO release that upgrades from AIO 1.2."
        )
        assert releases[name]["aioVersion"] in upgrade_to, name


@pytest.mark.parametrize("manifest", sorted(REPORTING_STEPS))
def test_each_release_reports_its_notices_through_the_step_that_selects_it(workspace, tmp_path, monkeypatch, manifest):
    step_name, _ = REPORTING_STEPS[manifest]
    loaded = Manifest.from_file(workspace / "manifests" / manifest / "manifest.yaml", workspace_root=workspace)
    (step,) = [step for step in loaded.steps if step.name == step_name]
    assert step.reports_warnings == "warnings"
    assert "step-reports/v1" in loaded.required_features

    forwarded = {}
    for name in _releases(workspace):
        plan = _plan(workspace, tmp_path, manifest, monkeypatch,
                     selector="name=plant", site_config_root=_project(tmp_path, name))
        forwarded[name] = resolve_plan_value(_parameters(plan, step_name)["aioReleaseNotices"], {})
        if manifest == "aio-upgrade":
            assert "aioReleaseNotices" not in _parameters(plan, "update-extensions"), name
    # Planning ran with fake tools. The snapshots below need the real Bicep compiler.
    monkeypatch.undo()

    produced = {}
    for name, notices in forwarded.items():
        key = json.dumps(notices)
        if key not in produced:
            produced[key] = _warnings(workspace, tmp_path / f"snapshot-{len(produced)}", manifest, notices)
        assert bool(produced[key]) == (name in DEPRECATED), name
        assert produced[key] == notices, name
