"""The schema registry role that aio-install assigns to the AIO extension, and the option to skip it."""

import re
import shutil
from pathlib import Path

import pytest
import yaml

from siteops.guided_inputs import load_contract
from siteops.orchestrator import Orchestrator
from siteops.planning import resolve_plan_value
from tests.workspace.arm_grants import is_role_assignment
from tests.workspace.conftest import WORKSPACE_PATH
from tests.workspace.test_aio_extension_settings import MANUAL, _parameters, _plan
from tests.workspace.test_aio_upgrade_paths import _snapshot_document

ROLE = Path("templates") / "deps" / "schema-registry-role.bicep"
ADMINISTRATOR = "12675fd7-7f59-493f-9201-f7944860a2f1"
GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
FEATURE = "aio.role-assignment-control/v1"


@pytest.fixture(scope="module")
def role_template(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("schema-registry-role")
    (root / ROLE.parent).mkdir(parents=True)
    shutil.copy(WORKSPACE_PATH / ROLE, root / ROLE)
    return root


def _assigned_roles(root: Path, name: str, parameters: dict) -> list[str]:
    document = _snapshot_document(root, name, ROLE.as_posix(), {
        "schemaRegistryName": "plant-registry", "aioExtensionPrincipalId": "00000000-0000-0000-0000-0000000000aa",
        **parameters,
    })
    return [
        GUID.findall(resource["properties"]["roleDefinitionId"])[-1]
        for resource in document["predictedResources"]
        if is_role_assignment(resource["type"])
    ]


def _configured(tmp_path: Path, parameters: dict, features: tuple[str, ...] = ()) -> Path:
    project = tmp_path / "project"
    (project / "sites").mkdir(parents=True)
    (project / "sites" / "plant.yaml").write_text(yaml.safe_dump({
        "apiVersion": "siteops/v1", "kind": "Site", "name": "plant", **({"requiredFeatures": list(features)} if features else {}),
        "subscription": "00000000-0000-0000-0000-000000000001", "resourceGroup": "rg-existing", "location": "eastus",
        "properties": {"aioRelease": "2609", "deployOptions": {
            "enableGlobalSite": False, "enableEdgeSite": False, "enableSecretSync": False, "enableCertManager": True,
        }},
        "parameters": {"clusterName": "existing-arc", **parameters},
    }), encoding="utf-8")
    return project


@pytest.mark.parametrize("skip", [True, False])
@pytest.mark.parametrize("route", ["configured", "typed"])
def test_the_skip_option_reaches_the_role_step_on_every_install_route(
    workspace, tmp_path, monkeypatch, role_template, route, skip,
):
    """With true the content assigns no schema registry role, and with false it assigns Azure Device
    Registry Administrator."""
    if route == "typed":
        contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
        site = contract.resolve(inline=[*MANUAL, f"skipAioSchemaRegistryRoleAssignments={str(skip).lower()}"])
        # As `inputs` and `plan --input` do, the Site lists the feature that its skip needs.
        site = Orchestrator(workspace).declare_needed_features(site)
        assert site.required_features == ((FEATURE,) if skip else ())
        plan = _plan(workspace, tmp_path, "aio-install", monkeypatch, sites=[site])
    else:
        project = _configured(tmp_path, {"skipAioSchemaRegistryRoleAssignments": skip}, (FEATURE,) if skip else ())
        plan = _plan(workspace, tmp_path, "aio-install", monkeypatch, selector="name=plant", site_config_root=project)
    value = resolve_plan_value(_parameters(plan, "schema-registry-role")["skipAioSchemaRegistryRoleAssignments"], {})
    assert value is skip
    # Planning allows no real tools. The template's effect needs the Bicep snapshot.
    monkeypatch.undo()
    roles = _assigned_roles(role_template, f"{route}-{skip}", {"skipAioSchemaRegistryRoleAssignments": value})
    assert roles == ([] if skip else [ADMINISTRATOR])


def test_the_role_is_assigned_unless_a_site_asks_otherwise(workspace, tmp_path, monkeypatch, role_template):
    contract = load_contract(workspace / "manifests" / "aio-install" / "manifest.yaml")
    assert "skipAioSchemaRegistryRoleAssignments" not in contract.resolve(inline=MANUAL).parameters
    plan = _plan(workspace, tmp_path, "aio-install", monkeypatch, selector="name=plant",
                 site_config_root=_configured(tmp_path, {}))
    assert "skipAioSchemaRegistryRoleAssignments" not in _parameters(plan, "schema-registry-role")
    monkeypatch.undo()
    assert _assigned_roles(role_template, "default", {}) == [ADMINISTRATOR]


def _section(document: str, heading: str) -> str:
    text = (WORKSPACE_PATH.parents[1] / document).read_text(encoding="utf-8")
    start = text.index(heading) + len(heading)
    following = re.search(r"\n#{2,3} ", text[start:])
    return " ".join(text[start:start + following.start() if following else len(text)].split())


def test_the_handoff_confirms_a_kept_replacement_before_contributor_is_removed():
    """The administrator finds grants by principal, scope and role, and deletes Contributor only once the
    replacement grant exists, which a replay with the skip option does not add."""
    section = _section("workspaces/iot-operations/manifests/aio-install/README.md", "### Schema registry role")
    replacement = f'--role "{ADMINISTRATOR}"'
    contributor = '--role "b24988ac-6180-42a0-ab88-20f7382dd24c"'
    assert replacement in section and contributor in section
    assert section.index(replacement) < section.index("az role assignment delete")
    assert "names the existing assignment" not in section
    assert "Storage Blob Data Contributor" in section
