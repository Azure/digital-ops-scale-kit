"""The E2E role assignment modes, checked without Azure.

The live cells deploy only on an approved dispatch. These tests hold the parts
that decide what such a run does: the integration helpers that name and grant
roles, the Site renderer, the workflow's input checks, jobs and steps, and the
warning that a Site with the earlier vault skip name gets on both CI platforms.
"""

import ast
import importlib.util
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
import yaml

from siteops.arm_resources import ArmResourceObservation
from siteops.cli import main
from siteops.orchestrator import Orchestrator
from tests.actions_expressions import dispatch_inputs, evaluate, job_runs
from tests.compatibility_helpers import RELEASE, RELEASE_COMMIT
from tests.e2e_workflow_helpers import (
    _bash_executable,
    _embedded_python,
    _outputs,
    _parse_inputs,
)
from tests.integration.helpers import roles
from tests.yaml_documents import cached_safe_load

ROOT = Path(__file__).resolve().parents[1]
WORKSPACE = ROOT / "workspaces" / "iot-operations"
WORKFLOW = ROOT / ".github" / "workflows" / "e2e-test.yaml"
TEMPLATE = ROOT / "tests" / "e2e" / "sites" / "e2e-test.yaml.tmpl"
FEATURE = "aio.role-assignment-control/v1"
SUBSCRIPTION = "00000000-0000-0000-0000-000000000001"
GROUP = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-Plant"
SKIP_ALL_PHASES = ("aio-install", "enable-secretsync", "sync-secrets", "opc-ua-solution")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render_e2e_site = _load("render_e2e_site_roles", ROOT / "scripts" / "render-e2e-site.py")
render_output = _load("render_siteops_output_roles", ROOT / "scripts" / "render-siteops-output.py")


def _workflow() -> dict:
    return cached_safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _step(job: str, name: str) -> dict:
    return next(step for step in _workflow()["jobs"][job]["steps"] if step.get("name") == name)


# --- Integration helpers -----------------------------------------------------------------------

def test_arm_guid_matches_values_that_bicep_computed():
    # From `az bicep snapshot` of `guid(a)` and `guid(a, b, c)` with these arguments.
    container = ("/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg-E2e/providers/"
                 "Microsoft.Storage/storageAccounts/st1/blobServices/default/containers/schemas")
    assert roles.arm_guid(container) == "342eb39a-a1cb-5a72-aca0-cec4e00df8f1"
    assert roles.arm_guid(container, "Ünïcode-ß", roles.STORAGE_BLOB_DATA_CONTRIBUTOR) == (
        "4a309fb0-b8f9-5a94-8eb2-715d864306b1"
    )


def _install_outputs():
    registry = {"id": f"{GROUP}/providers/Microsoft.DeviceRegistry/schemaRegistries/plant-registry",
                "principalId": "registry-principal"}
    storage = {"id": f"{GROUP}/providers/Microsoft.Storage/storageAccounts/srjhb72ynxgvobw",
               "containerUrl": "https://srjhb72ynxgvobw.blob.core.windows.net/schemas"}
    extension = {"identityPrincipalId": "extension-principal"}
    return registry, storage, extension


def test_install_grants_use_the_template_scopes_principals_and_names():
    storage, registry = roles.install_grants(*_install_outputs())
    container = f"{GROUP}/providers/Microsoft.Storage/storageAccounts/srjhb72ynxgvobw/blobServices/default/containers/schemas"
    assert (storage.kind, storage.scope, storage.principal_id, storage.role_id) == (
        "storage", container, "registry-principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR,
    )
    # The name `az bicep snapshot` gives the container grant for this registry in this group.
    assert storage.content_name == "123b59e5-f8f1-5e30-b781-d0d6761a8de8"
    assert (registry.kind, registry.scope, registry.principal_id, registry.role_id) == (
        "registry", f"{GROUP}/providers/Microsoft.DeviceRegistry/schemaRegistries/plant-registry",
        "extension-principal", roles.DEVICE_REGISTRY_ADMINISTRATOR,
    )
    assert registry.content_name == roles.arm_guid(registry.scope, "extension-principal",
                                                   roles.DEVICE_REGISTRY_ADMINISTRATOR)


def _run(**operations) -> Any:
    """A run for one Site named plant, with each step's outputs."""
    steps = tuple(
        type("Operation", (), {"identity": type("Identity", (), {"step": step})(),
                               "copy_outputs": lambda self, outputs=outputs: dict(outputs)})()
        for step, outputs in operations.items()
    )
    return type("Result", (), {"sites": (type("Site", (), {"target": "plant", "operations": steps})(),)})()


def test_the_sample_grant_takes_its_ids_from_the_extension_id_azure_reports():
    # Azure names the group in its own case, which can differ from the Site's resourceGroup.
    group = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/RG-PLANT"
    extension = (f"{group}/providers/Microsoft.Kubernetes/connectedClusters/arc"
                 "/providers/Microsoft.KubernetesConfiguration/extensions/azure-iot-operations-abc12")
    install = _run(**{"aio-instance": {"aioExtension": {"id": extension, "identityPrincipalId": "principal"}}})
    sample = _run(**{"opc-ua-solution": {"eventHub": {"name": "destinationeh", "namespace": "aio-eh-1"},
                                         "resolvedExtensionName": "azure-iot-operations-abc12"}})
    grant = roles.deployed_event_hubs_grant("plant", install, sample)
    assert grant.scope == f"{group}/providers/Microsoft.EventHub/namespaces/aio-eh-1"
    assert (grant.principal_id, grant.role_id) == ("principal", roles.EVENT_HUBS_DATA_SENDER)
    assert grant.content_name == roles.arm_guid(grant.scope, extension, roles.EVENT_HUBS_DATA_SENDER)


@pytest.mark.parametrize("parameters,kinds", [
    ({}, ["storage", "registry", "vault", "vault", "event-hubs"]),
    ({"skipAllRoleAssignments": False, "skipSchemaRegistryStorageRoleAssignments": False}, [
        "storage", "registry", "vault", "vault", "event-hubs"]),
    ({"skipSchemaRegistryStorageRoleAssignments": True}, ["registry", "vault", "vault", "event-hubs"]),
    ({"skipAioSchemaRegistryRoleAssignments": True}, ["storage", "vault", "vault", "event-hubs"]),
    ({"skipSecretSyncKeyVaultRoleAssignments": True}, ["storage", "registry", "event-hubs"]),
    ({"skipSecretSyncKeyVaultRoleAssignments": None}, ["storage", "registry", "vault", "vault", "event-hubs"]),
    ({"createRoleAssignment": False}, ["storage", "registry", "vault", "vault"]),
    ({"skipAllRoleAssignments": True}, []),
])
def test_a_site_skip_leaves_its_grants_to_someone_else(parameters, kinds):
    grants = [*roles.install_grants(*_install_outputs()), *roles.vault_grants("vault", "identity"),
              roles.event_hubs_grant("namespace", "extension", "extension-principal")]
    assert [grant.kind for grant in roles.content_grants(grants, parameters)] == kinds


def test_the_earlier_vault_skip_name_reaches_the_grant_check_under_its_new_name(tmp_path):
    (tmp_path / "plant.yaml").write_text(yaml.safe_dump({
        "apiVersion": "siteops/v1", "kind": "Site", "name": "plant", "subscription": SUBSCRIPTION,
        "resourceGroup": "rg-plant", "location": "eastus2",
        "parameters": {"clusterName": "arc-plant", "skipRoleAssignments": True},
    }), encoding="utf-8")
    parameters = roles.admitted_parameters(Orchestrator(WORKSPACE, extra_trusted_sites_dirs=[tmp_path]), "plant")
    assert roles.content_grants(roles.vault_grants("vault", "identity"), parameters) == []


@pytest.mark.parametrize("value,expected", [(None, "managed"), ("", "managed"), (" skip-all ", "skip-all"),
                                            ("storage-existing", "storage-existing")])
def test_the_role_assignment_mode_defaults_to_managed(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv(roles.MODE_ENV, raising=False)
    else:
        monkeypatch.setenv(roles.MODE_ENV, value)
    assert roles.role_assignment_mode() == expected


def test_an_unknown_role_assignment_mode_is_refused(monkeypatch):
    monkeypatch.setenv(roles.MODE_ENV, "skip-some")
    with pytest.raises(ValueError, match="managed, skip-all, storage-existing"):
        roles.role_assignment_mode()


def _completed(stdout: str) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, stdout=stdout, stderr="")


def test_assignments_are_read_at_exactly_the_scope(monkeypatch):
    scope = f"{GROUP}/providers/Microsoft.KeyVault/vaults/kvaio"
    rows = [
        {"name": "a", "scope": scope.upper(), "principalId": "P", "roleDefinitionId": f"/x/{roles.KEY_VAULT_READER}"},
        {"name": "b", "scope": GROUP, "principalId": "p", "roleDefinitionId": f"/x/{roles.KEY_VAULT_READER}"},
        {"name": "c", "scope": f"{scope}/secrets/s", "principalId": "p",
         "roleDefinitionId": f"/x/{roles.KEY_VAULT_READER}"},
        {"name": "d", "scope": scope, "principalId": "other", "roleDefinitionId": f"/x/{roles.KEY_VAULT_READER}"},
        {"name": "e", "scope": scope, "principalId": "p", "roleDefinitionId": f"/x/{roles.KEY_VAULT_SECRETS_USER}"},
    ]
    calls = []
    monkeypatch.setattr(roles, "run_az", lambda args, **kwargs: calls.append((args, kwargs)) or _completed(
        json.dumps(rows)))
    found = roles.assignments_at(scope)
    assert [row["name"] for row in found] == ["a", "d", "e"]
    (args, kwargs), = calls
    assert args[:4] == ["az", "role", "assignment", "list"] and args[args.index("--scope") + 1] == scope
    assert scope in kwargs["redact"]
    reader = roles.Grant("vault", "Key Vault Reader", scope, "p", roles.KEY_VAULT_READER, "n")
    assert [row["name"] for row in roles.matching(found, reader)] == ["a"]


@pytest.mark.parametrize("stdout", ["not json", '{"value": []}', "[1]"])
def test_an_unreadable_listing_fails_without_its_text(monkeypatch, stdout):
    monkeypatch.setattr(roles, "run_az", lambda args, **kwargs: _completed(stdout))
    with pytest.raises(AssertionError) as raised:
        roles.assignments_at("scope")
    assert stdout not in str(raised.value)


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.mark.parametrize("failure", ["PrincipalNotFound: the principal does not exist", "Too Many Requests"])
def test_a_grant_retries_until_the_principal_is_found(monkeypatch, failure):
    attempts = []

    def run_az(args, **kwargs):
        attempts.append(args)
        if len(attempts) < 3:
            raise RuntimeError(f"az role failed (exit 1): {failure}")
        return _completed("")

    monkeypatch.setattr(roles, "run_az", run_az)
    clock = _Clock()
    grant = roles.Grant("storage", "label", "scope", "principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "content")
    roles.assign(grant, "granted", clock=clock, sleep=clock.sleep)
    assert len(attempts) == 3 and clock.now == 30
    assert all(args[args.index("--name") + 1] == "granted" for args in attempts)
    assert attempts[0][attempts[0].index("--assignee-principal-type") + 1] == "ServicePrincipal"


def test_a_grant_raises_other_failures_and_stops_at_its_budget(monkeypatch):
    grant = roles.Grant("storage", "label", "scope", "principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "content")
    attempts = []

    def refused(args, **kwargs):
        attempts.append(args)
        raise RuntimeError("az role failed (exit 1): RoleAssignmentExists")

    monkeypatch.setattr(roles, "run_az", refused)
    clock = _Clock()
    with pytest.raises(RuntimeError, match="RoleAssignmentExists"):
        roles.assign(grant, "granted", clock=clock, sleep=clock.sleep)
    assert len(attempts) == 1

    def missing(args, **kwargs):
        attempts.append(args)
        raise RuntimeError("az role failed (exit 1): PrincipalNotFound")

    attempts.clear()
    monkeypatch.setattr(roles, "run_az", missing)
    with pytest.raises(RuntimeError, match="PrincipalNotFound"):
        roles.assign(grant, "granted", budget_seconds=60, clock=clock, sleep=clock.sleep)
    assert len(attempts) == 4


def test_the_grant_stage_reads_every_scope_before_its_first_grant(monkeypatch):
    calls = []

    def run_az(args, **kwargs):
        calls.append(args[3])
        if args[3] == "create" and args[args.index("--role") + 1] == roles.KEY_VAULT_READER:
            raise RuntimeError("az role failed (exit 1): AuthorizationFailed")
        return _completed("[]")

    monkeypatch.setattr(roles, "run_az", run_az)
    grants = [*roles.install_grants(*_install_outputs()), *roles.vault_grants("vault", "identity")]
    before, granted = roles.grant_stage(grants)
    assert before == {grant.scope: [] for grant in grants}
    assert calls == ["list", "list", "list", "create", "create", "create", "create"]
    assert isinstance(granted[grants[3]], RuntimeError)
    names = [granted[grant] for grant in grants[:3]]
    assert len(set(names)) == 3 and not {grant.content_name for grant in grants} & set(names)
    assert all(str(uuid.UUID(str(name))) == name for name in names)


def test_a_grant_never_runs_past_its_budget(monkeypatch):
    clock = _Clock()
    calls = []

    def run_az(args, *, timeout, **kwargs):
        calls.append((clock.now, timeout))
        clock.now += timeout
        raise RuntimeError("Timed out waiting for the Azure CLI command to complete.")

    monkeypatch.setattr(roles, "run_az", run_az)
    grant = roles.Grant("storage", "label", "scope", "principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "content")
    with pytest.raises(RuntimeError, match="Timed out"):
        roles.assign(grant, "granted", budget_seconds=300, clock=clock, sleep=clock.sleep)
    assert calls == [(0, 120), (135, 120), (270, 30)]
    assert all(0 < timeout and start + timeout <= 300 for start, timeout in calls)


@pytest.mark.parametrize("left,attempts", [(15, 1), (15.5, 2)])
def test_a_grant_retries_only_when_time_is_left_after_the_wait(monkeypatch, left, attempts):
    clock = _Clock()
    calls = []

    def run_az(args, *, timeout, **kwargs):
        calls.append(timeout)
        clock.now = 300 - left if len(calls) == 1 else 300
        raise RuntimeError("az role failed (exit 1): PrincipalNotFound")

    monkeypatch.setattr(roles, "run_az", run_az)
    grant = roles.Grant("storage", "label", "scope", "principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "content")
    with pytest.raises(RuntimeError, match="PrincipalNotFound"):
        roles.assign(grant, "granted", budget_seconds=300, clock=clock, sleep=clock.sleep)
    assert len(calls) == attempts
    assert all(timeout > 0 for timeout in calls)


def test_a_grant_starts_no_attempt_after_a_late_wakeup(monkeypatch):
    clock = _Clock()
    calls = []

    def run_az(args, *, timeout, **kwargs):
        calls.append((clock.now, timeout))
        clock.now = max(clock.now, 284.5)
        raise RuntimeError("az role failed (exit 1): PrincipalNotFound")

    def late_sleep(seconds):
        clock.now += seconds + 1

    monkeypatch.setattr(roles, "run_az", run_az)
    grant = roles.Grant("storage", "label", "scope", "principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "content")
    with pytest.raises(RuntimeError, match="PrincipalNotFound"):
        roles.assign(grant, "granted", budget_seconds=300, clock=clock, sleep=late_sleep)
    assert calls == [(0, 120)]
    calls.clear()
    with pytest.raises(RuntimeError, match="ended before the first attempt"):
        roles.assign(grant, "granted", budget_seconds=0, clock=clock, sleep=late_sleep)
    assert calls == []


@pytest.mark.parametrize("names,passes", [
    (["content"], True), (["CONTENT"], True), ([], False), (["other"], False), (["content", "other"], False),
])
def test_content_names_need_exactly_one_assignment_under_the_content_name(monkeypatch, names, passes):
    grant = roles.Grant("registry", "Azure Device Registry Administrator on the schema registry",
                        "/subscriptions/private-scope", "private-principal", roles.DEVICE_REGISTRY_ADMINISTRATOR,
                        "content")
    monkeypatch.setattr(roles, "wait_for_assignment", lambda grant: [{"name": name} for name in names])
    if passes:
        roles.assert_content_names([grant], "plant")
        return
    with pytest.raises(pytest.fail.Exception) as raised:
        roles.assert_content_names([grant], "plant")
    message = str(raised.value)
    assert grant.label in message and f"has {len(names)} assignments" in message
    assert all(private not in message for private in ("private-scope", "private-principal", "content'"))


# --- Site renderer -----------------------------------------------------------------------------

RENDER_ENV = {
    "E2E_RESOURCE_GROUP": "rg-test", "E2E_CLUSTER_NAME": "cl-test", "E2E_AIO_RELEASE": "2609",
    "E2E_SITE_NAME": "e2e-unit-test", "E2E_SUBSCRIPTION": SUBSCRIPTION, "E2E_LOCATION": "eastus2",
    "E2E_ENABLE_SECRET_SYNC": "true", "E2E_OPCUA_MODE": "Stable",
}


@pytest.mark.parametrize("mode,skip", [
    (None, None), ("managed", None), ("skip-all", "skipAllRoleAssignments"),
    ("storage-existing", "skipSchemaRegistryStorageRoleAssignments"),
])
def test_the_rendered_site_carries_the_mode_skip_and_its_feature(tmp_path, mode, skip):
    values = render_e2e_site.compute_defaults({**RENDER_ENV, **({"E2E_ROLE_ASSIGNMENT_MODE": mode} if mode else {})})
    rendered = render_e2e_site.render(TEMPLATE, values)
    document = yaml.safe_load(rendered)
    skips = {key for key in document["parameters"] if key.startswith("skip")}
    assert skips == ({skip} if skip else set())
    assert document.get("requiredFeatures") == ([FEATURE] if skip else None)
    (tmp_path / "e2e-unit-test.yaml").write_text(rendered, encoding="utf-8")
    orchestrator = Orchestrator(WORKSPACE, extra_trusted_sites_dirs=[tmp_path])
    site = orchestrator.load_site("e2e-unit-test")
    result = orchestrator.validate(WORKSPACE / "manifests" / "aio-install" / "manifest.yaml", sites=[site])
    assert result.diagnostics == ()
    if skip:
        assert site.parameters[skip] is True


def test_the_renderer_refuses_an_unknown_role_mode():
    with pytest.raises(RuntimeError, match="E2E_ROLE_ASSIGNMENT_MODE"):
        render_e2e_site.compute_defaults({**RENDER_ENV, "E2E_ROLE_ASSIGNMENT_MODE": "skip-some"})


# --- Workflow inputs ---------------------------------------------------------------------------

def test_a_run_without_the_input_stays_managed():
    for changes in ({}, {"INPUT_ROLE_ASSIGNMENT_MODES": ""}, {"INPUT_ROLE_ASSIGNMENT_MODES": "managed"}):
        result = _parse_inputs(**changes)
        assert result.returncode == 0, result.stderr
        outputs = _outputs(result)
        assert outputs["role_assignment_mode"] == "managed"
        assert outputs["pytest_paths"] == "tests/integration/"


@pytest.mark.parametrize("mode,secret_sync,phases", [
    ("skip-all", "enabled", SKIP_ALL_PHASES),
    ("storage-existing", "disabled", ("aio-install",)),
])
def test_a_role_mode_selects_its_phases_after_its_own_module(mode, secret_sync, phases):
    result = _parse_inputs(INPUT_ROLE_ASSIGNMENT_MODES=mode, INPUT_SECRET_SYNC_MODES=secret_sync)
    assert result.returncode == 0, result.stderr
    outputs = _outputs(result)
    assert outputs["role_assignment_mode"] == mode
    assert outputs["pytest_paths"].split() == [
        "tests/integration/test_role_assignment_modes.py",
        *(f"tests/integration/test_{phase.replace('-', '_')}_manifest.py" for phase in phases),
    ]
    assert json.loads(outputs["secret_sync_modes"]) == [secret_sync]


@pytest.mark.parametrize("changes", [
    {"INPUT_ROLE_ASSIGNMENT_MODES": "skip-all,storage-existing"},
    {"INPUT_ROLE_ASSIGNMENT_MODES": "managed,skip-all"},
    {"INPUT_ROLE_ASSIGNMENT_MODES": "skip-some"},
])
def test_a_run_selects_one_known_role_mode(changes):
    result = _parse_inputs(**changes)
    assert result.returncode != 0 and result.stdout == ""
    assert "role-assignment-modes must select one of managed, skip-all or storage-existing." in result.stderr


@pytest.mark.parametrize("mode,changes", [
    ("skip-all", {"INPUT_SECRET_SYNC_MODES": "disabled"}),
    ("skip-all", {"INPUT_SECRET_SYNC_MODES": "enabled,disabled"}),
    ("storage-existing", {"INPUT_SECRET_SYNC_MODES": "enabled"}),
    ("skip-all", {"INPUT_TESTS": "aio-install"}),
    ("skip-all", {"INPUT_RELEASES": "2608,2609"}),
    ("skip-all", {"INPUT_OPCUA_MODES": "Stable,Disabled"}),
    ("skip-all", {"INPUT_UPGRADE_TO": "2610", "INPUT_RELEASES": "2609"}),
    ("skip-all", {"INPUT_PUBLISHED_RELEASE": RELEASE, "INPUT_PUBLISHED_SOURCE_SHA": RELEASE_COMMIT}),
    ("skip-all", {"INPUT_CANDIDATE_SET": "true"}),
])
def test_a_role_mode_refuses_a_run_it_cannot_check(mode, changes):
    secret_sync = "enabled" if mode == "skip-all" else "disabled"
    result = _parse_inputs(**{"INPUT_SECRET_SYNC_MODES": secret_sync, **changes, "INPUT_ROLE_ASSIGNMENT_MODES": mode})
    assert result.returncode != 0 and result.stdout == ""
    assert f"role-assignment-modes={mode} needs secret-sync-modes={secret_sync}" in result.stderr


def test_the_guide_names_each_role_the_harness_assigns_to_the_test_identity():
    """A constrained condition must list them, and only the guide tells an operator which they are."""
    from tests.integration.helpers.eventhub import DATA_RECEIVER_ROLE_ID

    secrets = (ROOT / "tests" / "integration" / "test_sync_secrets_manifest.py").read_text(encoding="utf-8")
    assert '"--role", "Key Vault Secrets Officer",' in secrets
    modes = (ROOT / "docs" / "e2e-testing.md").read_text(encoding="utf-8").split("\n## Modes\n", 1)[1]
    modes = " ".join(modes.split("\n## ", 1)[0].split())
    assert "Azure Event Hubs Data Receiver" in modes
    assert "Key Vault Secrets Officer (`b86a8fe4-44ce-4948-aee5-eccb2c155cd7`)" in modes
    guide = (ROOT / "docs" / "e2e-testing.md").read_text(encoding="utf-8")
    assert f"`{DATA_RECEIVER_ROLE_ID}`" in guide


def test_the_guide_lists_the_roles_each_mode_grants_as_the_setup_guide_does():
    """A condition written for one operation, such as the OPC UA sample's Data Sender alone, refuses the
    harness's other grants, so the guide lists each mode's roles with the scope the content would use."""
    guide = (ROOT / "docs" / "e2e-testing.md").read_text(encoding="utf-8")
    section = guide.split("\n### Check the role assignment modes\n", 1)[1].split("\n### ", 1)[0]
    rows = re.findall(r"^\| `([a-z-]+)` \| ([^|]+) \| `([0-9a-f-]{36})` \| ([^|]+) \|$", section, re.MULTILINE)
    granted = {}
    for mode, name, role, scope in rows:
        granted.setdefault(mode, {})[role] = (name.strip(), scope.strip())
    assert {mode: set(table) for mode, table in granted.items()} == {
        "skip-all": {roles.STORAGE_BLOB_DATA_CONTRIBUTOR, roles.DEVICE_REGISTRY_ADMINISTRATOR,
                     roles.KEY_VAULT_SECRETS_USER, roles.KEY_VAULT_READER, roles.EVENT_HUBS_DATA_SENDER},
        "storage-existing": {roles.STORAGE_BLOB_DATA_CONTRIBUTOR},
    }
    setup = (ROOT / "docs" / "ci-cd-setup.md").read_text(encoding="utf-8")
    setup_rows = dict(re.findall(r"^\| ([^|]+?) \| `([0-9a-f-]{36})` \|", setup, re.MULTILINE))
    assert all(setup_rows.get(name) == role for table in granted.values() for role, (name, _) in table.items())
    assert granted["storage-existing"] == {
        roles.STORAGE_BLOB_DATA_CONTRIBUTOR: granted["skip-all"][roles.STORAGE_BLOB_DATA_CONTRIBUTOR]}


def test_the_input_is_documented_and_defaults_to_managed():
    workflow = _workflow()
    assert dispatch_inputs(workflow)["role-assignment-modes"] == "managed"
    assert len(workflow.get("on", workflow.get(True, {}))["workflow_dispatch"]["inputs"]) <= 25
    guide = (ROOT / "docs" / "e2e-testing.md").read_text(encoding="utf-8")
    assert "| `role-assignment-modes` | `managed` |" in guide
    dispatches = []
    for block in re.findall(r"```bash\n(.*?)```", guide, re.DOTALL):
        tokens = shlex.split(block.replace("\\\n", " "))
        if tokens[:4] != ["gh", "workflow", "run", "e2e-test.yaml"]:
            continue
        fields = dict(tokens[index + 1].split("=", 1) for index, token in enumerate(tokens) if token == "-f")
        if "role-assignment-modes" in fields:
            dispatches.append(fields)
    assert sorted(fields["role-assignment-modes"] for fields in dispatches) == ["skip-all", "storage-existing"]
    for fields in dispatches:
        result = _parse_inputs(INPUT_RELEASES=fields["aio-releases"], INPUT_SECRET_SYNC_MODES=fields[
            "secret-sync-modes"], INPUT_ROLE_ASSIGNMENT_MODES=fields["role-assignment-modes"])
        assert result.returncode == 0, result.stderr


# --- The e2e job -------------------------------------------------------------------------------

@pytest.mark.parametrize("mode,suffix", [
    ("managed", ""), (None, ""), ("skip-all", ", roles skip-all"), ("storage-existing", ", roles storage-existing"),
])
def test_the_cell_name_shows_a_role_mode_other_than_managed(mode, suffix):
    outputs = {"candidate-mode": "false", **({"role-assignment-mode": mode} if mode else {})}
    name = evaluate(_workflow()["jobs"]["e2e"]["name"], {
        "needs": {"prep": {"outputs": outputs}},
        "matrix": {"secret-sync-mode": "enabled", "aio-release": "2609", "opcua-mode": "Stable"},
    })
    assert name == f"e2e (2609, enabled{suffix})"


@pytest.mark.parametrize("mode", ["managed", "skip-all", "storage-existing"])
def test_the_skip_all_cell_saves_its_site_instead_of_rendering_it(mode):
    job = _workflow()["jobs"]["e2e"]
    assert job["env"]["E2E_ROLE_ASSIGNMENT_MODE"] == "${{ needs.prep.outputs.role-assignment-mode }}"
    contexts = {"needs": {"prep": {"outputs": {"published-mode": "false"}}}, "env": {"E2E_ROLE_ASSIGNMENT_MODE": mode}}
    rendered = evaluate(_step("e2e", "Render E2E site")["if"], contexts)
    saved = evaluate(_step("e2e", "Save the guided Site without role assignments")["if"], contexts)
    assert (rendered, saved) == ((False, True) if mode == "skip-all" else (True, False))
    names = [step.get("name") or step.get("uses") for step in job["steps"]]
    order = ["./.github/actions/setup-siteops", "Render E2E site", "Save the guided Site without role assignments",
             "Run E2E integration tests"]
    assert [names.index(name) for name in order] == sorted(names.index(name) for name in order)


def _siteops_command(run: str, values: dict[str, str]) -> list[str]:
    """The `siteops ... inputs` command of a step, with its shell variables replaced."""
    joined = run.replace("\\\n", " ")
    line = next(line for line in joined.splitlines() if "siteops -w" in line and " inputs " in line)
    command = line[line.index("siteops -w"):].split(" > ", 1)[0].split("; then", 1)[0]
    for name in sorted(values, key=len, reverse=True):
        command = command.replace(f"${name}", values[name])
    assert "$" not in command, command
    return shlex.split(command)


def _cluster_reader(cluster_id: str, reads: list):
    class Reader:
        identity = type("Identity", (), {"name": "azure-cli", "version": None})()

        def read(self, ref, *, facts=frozenset()):
            reads.append((ref.resource_id, facts))
            return ArmResourceObservation(
                cluster_id, "Microsoft.Kubernetes/connectedClusters", "eastus2", cluster_id.rsplit("/", 1)[1],
                {fact: True for fact in facts},
            )

    return Reader()


def _invoke(argv: list[str]) -> int:
    with patch.object(sys, "argv", ["siteops", *argv]):
        with pytest.raises(SystemExit) as stopped:
            main()
    assert isinstance(stopped.value.code, int)
    return stopped.value.code


def test_the_guided_save_writes_the_skip_all_site_the_cell_deploys(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(ROOT)
    monkeypatch.setenv("SITEOPS_REDACT_OUTPUT", "1")
    run = _step("e2e", "Save the guided Site without role assignments")["run"]
    site_name = "e2e-12345678-1-2609-sync-on"
    cluster_id = f"{GROUP}/providers/Microsoft.Kubernetes/connectedClusters/{site_name}"
    site = tmp_path / f"{site_name}.yaml"
    command = _siteops_command(run, {
        "E2E_SITE_NAME": site_name, "cluster_id": cluster_id, "E2E_AIO_RELEASE": "2609", "site": site.as_posix(),
    })
    assert command[:4] == ["siteops", "-w", "workspaces/iot-operations", "inputs"]
    reads = []
    with patch("siteops.cli.new_arm_reader", return_value=_cluster_reader(cluster_id, reads)):
        assert _invoke(command[1:]) == 0
    assert [resource for resource, _ in reads] == [cluster_id]
    document = yaml.safe_load(site.read_text(encoding="utf-8"))
    assert document["name"] == site_name and document["requiredFeatures"] == [FEATURE]
    assert document["parameters"]["skipAllRoleAssignments"] is True
    assert document["parameters"]["brokerConfig"] == {"memoryProfile": "Low"}
    assert document["properties"]["deployOptions"]["enableSecretSync"] is True
    assert (document["subscription"], document["resourceGroup"]) == (SUBSCRIPTION, "rg-Plant")
    assert cluster_id not in capsys.readouterr().out
    orchestrator = Orchestrator(WORKSPACE, extra_trusted_sites_dirs=[tmp_path])
    loaded = orchestrator.load_site(site_name)
    for manifest in ("manifests/aio-install/manifest.yaml", "manifests/secretsync/manifest.yaml",
                     "samples/secretsync-sample/manifest.yaml", "samples/opc-ua-solution/manifest.yaml"):
        assert orchestrator.validate(WORKSPACE / manifest, sites=[loaded]).diagnostics == (), manifest


# --- The v1.0.0b7 rollback job -----------------------------------------------------------------

@pytest.mark.parametrize("mode,runs", [("managed", False), ("skip-all", True), ("storage-existing", True)])
def test_the_rollback_job_runs_for_each_role_mode_without_azure(mode, runs):
    workflow = _workflow()
    assert job_runs(workflow, "role-rollback", inputs=dispatch_inputs(workflow), needs={"prep": "success"},
                    outputs={"prep": {"role-assignment-mode": mode}}) is runs
    job = workflow["jobs"]["role-rollback"]
    assert job["permissions"] == {"contents": "read", "actions": "read"}
    assert "environment" not in job
    text = json.dumps(job)
    assert "azure/login" not in text and "secrets." not in text and "create-k3s-cluster" not in text
    assert (job["env"]["ROLLBACK_RELEASE"], job["env"]["ROLLBACK_SOURCE_SHA"]) == (RELEASE, RELEASE_COMMIT)
    assert job["env"]["ROLLBACK_REPOSITORY"] == OFFICIAL
    setup = next(step for step in job["steps"] if step.get("uses") == "./.github/actions/setup-published-siteops")
    assert setup["with"] == {
        "repository": "${{ env.ROLLBACK_REPOSITORY }}", "release": "${{ env.ROLLBACK_RELEASE }}",
        "source-sha": "${{ env.ROLLBACK_SOURCE_SHA }}", "official-baseline": "true",
        "github-token": "${{ github.token }}", "state": "${{ runner.temp }}/rollback-siteops",
    }
    run = _step("role-rollback", "Refuse the Site on v1.0.0b7")["run"]
    assert '--source "github:$ROLLBACK_REPOSITORY"' in run and "GITHUB_REPOSITORY" not in run


OFFICIAL = "Azure/digital-ops-scale-kit"
ACTION = ROOT / ".github" / "actions" / "setup-published-siteops" / "action.yaml"


def _admit_release(tmp_path: Path, repository: str, current: str, release: str, sha: str, baseline: str):
    """Run the published setup's first check, which runs before any network call."""
    run = cached_safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"][-1]["run"]
    check = _embedded_python(run)[0]
    assert "OFFICIAL_BASELINE" in check
    return subprocess.run(
        [sys.executable, "-c", check, str(tmp_path / "state"), str(tmp_path), repository, current, release, sha,
         baseline],
        capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize("current", [OFFICIAL, "contoso/digital-ops-scale-kit"])
def test_the_official_baseline_installs_from_any_repository(tmp_path, current):
    result = _admit_release(tmp_path, OFFICIAL, current, RELEASE, RELEASE_COMMIT, "true")
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "state").is_dir()


@pytest.mark.parametrize("repository,release,sha", [
    ("contoso/digital-ops-scale-kit", RELEASE, RELEASE_COMMIT),
    (OFFICIAL.lower(), RELEASE, RELEASE_COMMIT),
    (OFFICIAL, "v1.0.0b8", RELEASE_COMMIT),
    (OFFICIAL, RELEASE, "0" * 40),
])
def test_the_official_baseline_refuses_any_other_repository_release_or_commit(tmp_path, repository, release, sha):
    result = _admit_release(tmp_path, repository, "contoso/digital-ops-scale-kit", release, sha, "true")
    assert result.returncode != 0 and not (tmp_path / "state").exists()
    assert "The official baseline is v1.0.0b7 of Azure/digital-ops-scale-kit at its tagged commit." in result.stderr


def test_without_the_opt_in_a_release_comes_from_the_current_repository_only(tmp_path):
    result = _admit_release(tmp_path, OFFICIAL, "contoso/digital-ops-scale-kit", RELEASE, RELEASE_COMMIT, "false")
    assert result.returncode != 0 and not (tmp_path / "state").exists()
    assert "Published E2E can consume releases only from the current repository." in result.stderr
    result = _admit_release(tmp_path, "contoso/digital-ops-scale-kit", "contoso/digital-ops-scale-kit", "v9", "a" * 40,
                            "false")
    assert result.returncode == 0, result.stderr
    for index, value in enumerate(("TRUE", "yes", "")):
        base = tmp_path / f"value-{index}"
        base.mkdir()
        result = _admit_release(base, OFFICIAL, OFFICIAL, RELEASE, RELEASE_COMMIT, value)
        assert result.returncode != 0 and "official-baseline must be true or false." in result.stderr


def test_only_the_rollback_job_opts_in_to_the_official_baseline():
    """Published release runs stay locked to the current repository, since no dispatch input reaches the opt-in."""
    uses = []
    for path in sorted((ROOT / ".github").rglob("*.y*ml")):
        document = cached_safe_load(path.read_text(encoding="utf-8"))
        jobs = (document or {}).get("jobs") or {}
        steps = [(job, step) for job, body in jobs.items() for step in body.get("steps") or []]
        steps += [("action", step) for step in ((document or {}).get("runs") or {}).get("steps") or []]
        uses += [(path.name, job, step.get("with") or {}) for job, step in steps
                 if "setup-published-siteops" in str(step.get("uses", ""))]
    assert [(name, job) for name, job, given in uses if "official-baseline" in given] == [
        ("e2e-test.yaml", "role-rollback"),
    ]
    assert all(given.get("repository") == "${{ github.repository }}" for _, job, given in uses
               if job != "role-rollback")


@pytest.mark.parametrize("mode,skip", [("skip-all", "skipAllRoleAssignments"),
                                       ("storage-existing", "skipSchemaRegistryStorageRoleAssignments")])
def test_the_rollback_site_lists_the_feature_beside_the_mode_skip(tmp_path, monkeypatch, mode, skip):
    monkeypatch.chdir(ROOT)
    run = _step("role-rollback", "Save a Site with the run's role skip")["run"]
    assert f"{mode}) skip={skip} ;;" in run
    site = tmp_path / "rollback" / "rollback-check.yaml"
    site.parent.mkdir()
    command = _siteops_command(run, {"skip": skip, "RUNNER_TEMP": tmp_path.as_posix()})
    with patch("siteops.cli.new_arm_reader", side_effect=AssertionError("No Azure read")):
        assert _invoke(command[1:]) == 0
    document = yaml.safe_load(site.read_text(encoding="utf-8"))
    assert document["requiredFeatures"] == [FEATURE]
    assert document["parameters"][skip] is True


def _refused(route: str, version: str) -> dict:
    """The parts of the publishable result v1.0.0b7 writes for a Site with an unknown top-level key."""
    first = "run.validation-failed" if route == "deploy" else "plan.validation-failed" if route == "plan" else (
        "site.invalid")
    result = {
        "engine": {"version": version}, "status": "invalid",
        "diagnostics": [{"code": first}, {"code": "content.unknown-field"}],
    }
    if route == "plan":
        result["summary"] = {"operationCount": 0, "targetCount": 0}
    else:
        result["summary"] = {"operations": {"total": 0}, "sites": {"total": 0}}
    return result


def _check_refusals(tmp_path: Path, results: dict, statuses: dict | None = None) -> subprocess.CompletedProcess:
    run = _step("role-rollback", "Refuse the Site on v1.0.0b7")["run"]
    (checker,) = _embedded_python(run)
    for route, result in results.items():
        (tmp_path / f"rollback-{route}.json").write_text(json.dumps(result), encoding="utf-8")
        (tmp_path / f"rollback-{route}.exit").write_text(f"{(statuses or {}).get(route, 1)}\n", encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-c", checker], capture_output=True, text=True, check=False,
        env={**os.environ, "RUNNER_TEMP": str(tmp_path), "SITEOPS_E2E_ENGINE_VERSION": "1.0.0b1+build.7"},
    )


ROUTES = ("plan", "deploy", "site-file")


def test_the_rollback_check_accepts_a_refusal_on_every_route(tmp_path):
    result = _check_refusals(tmp_path, {route: _refused(route, "1.0.0b1+build.7") for route in ROUTES})
    assert result.returncode == 0, result.stderr
    assert "refused the Site on the configured and Site file routes" in result.stdout


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("change", [
    "accepted", "other-code", "other-engine", "operations", "targets", "no-counters", "exit", "missing",
])
def test_the_rollback_check_fails_unless_v1_0_0b7_refused_before_any_operation(tmp_path, route, change):
    results = {name: _refused(name, "1.0.0b1+build.7") for name in ROUTES}
    statuses = {}
    broken = results[route]
    if change == "accepted":
        broken["status"] = "planned" if route == "plan" else "succeeded"
    elif change == "other-code":
        broken["diagnostics"] = [{"code": "plan.targeting-empty"}]
    elif change == "other-engine":
        broken["engine"]["version"] = "1.0.0b8"
    elif change == "operations":
        broken["summary"] = {"operationCount": 3, "targetCount": 0} if route == "plan" else {
            "operations": {"total": 3}, "sites": {"total": 0}}
    elif change == "targets":
        broken["summary"] = {"operationCount": 0, "targetCount": 1} if route == "plan" else {
            "operations": {"total": 0}, "sites": {"total": 1}}
    elif change == "no-counters":
        broken["summary"] = {}
    elif change == "exit":
        statuses[route] = 0
    else:
        del results[route]
    result = _check_refusals(tmp_path, results, statuses)
    assert result.returncode != 0
    assert f"on the {route} route." in result.stderr


# A double for the published v1.0.0b7 engine. As that release does, it refuses a project command while
# output is redacted, explicitly or by a CI marker, and on each route it reports a refusal of the Site.
_V1_0_0B7 = r'''
import json
import os
import sys
from pathlib import Path

explicit = os.environ.get("SITEOPS_REDACT_OUTPUT", "").strip().lower()
redacted = explicit in {"1", "true", "yes", "on"} or (
    explicit not in {"0", "false", "no", "off"} and any(os.environ.get(name) for name in ("GITHUB_ACTIONS", "TF_BUILD"))
)
arguments = sys.argv[1:]
with open(os.environ["V1_0_0B7_CALLS"], "a", encoding="utf-8") as calls:
    calls.write(json.dumps({"arguments": arguments, "redacted": redacted}) + "\n")
if os.environ.get("V1_0_0B7_STDERR"):
    print(os.environ["V1_0_0B7_STDERR"], file=sys.stderr)
if arguments == ["--version"]:
    print("siteops " + os.environ.get("V1_0_0B7_VERSION", os.environ["SITEOPS_E2E_ENGINE_VERSION"]))
    sys.exit(0)
if "project" in arguments:
    if redacted:
        print("Error: Project source details are private. Use SITEOPS_REDACT_OUTPUT=0 for an authorized "
              "destination.", file=sys.stderr)
        sys.exit(1)
    if os.environ.get("V1_0_0B7_PIN_ERROR"):
        print(os.environ["V1_0_0B7_PIN_ERROR"], file=sys.stderr)
        sys.exit(1)
    project = Path(arguments[arguments.index("pin") + 1])
    (project / ".siteops").mkdir()
    print(f"Project: {project}")
    sys.exit(0)
route = "plan" if "plan" in arguments else "site-file" if "--site-file" in arguments else "deploy"
result = json.loads(os.environ["V1_0_0B7_RESULTS"])[route]
print(result if isinstance(result, str) else json.dumps(result))
sys.exit(1)
'''

TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


def _executable(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8", newline="\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _run_rollback_step(tmp_path: Path, name: str, **environment: str) -> tuple[subprocess.CompletedProcess, list]:
    """Run one step of the rollback job in Bash, with the v1.0.0b7 double as `siteops`, as the job runs it."""
    bin_dir = tmp_path / "bin"
    if not bin_dir.is_dir():
        bin_dir.mkdir()
        (tmp_path / "v1_0_0b7.py").write_text(_V1_0_0B7, encoding="utf-8")
        python = shlex.quote(Path(sys.executable).as_posix())
        _executable(bin_dir / "python3", f"#!/usr/bin/env bash\nexec {python} \"$@\"\n")
        _executable(bin_dir / "siteops", f"#!/usr/bin/env bash\nexec {python} "
                                         f"{shlex.quote((tmp_path / 'v1_0_0b7.py').as_posix())} \"$@\"\n")
        (tmp_path / "rollback").mkdir()
        (tmp_path / "rollback" / "rollback-check.yaml").write_text("name: rollback-check\n", encoding="utf-8")
    script = tmp_path / "step.sh"
    script.write_text(_step("role-rollback", name)["run"], encoding="utf-8", newline="\n")
    calls = tmp_path / "calls.jsonl"
    env = {key: value for key, value in os.environ.items() if key not in TOKENS}
    env.update({
        "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"], "RUNNER_TEMP": tmp_path.as_posix(),
        "GITHUB_ACTIONS": "true", "SITEOPS_REDACT_OUTPUT": "1", "SITEOPS_E2E_ENGINE_VERSION": "1.0.0b1+build.7",
        "SITEOPS_E2E_POLICY": "policy.json", "SITEOPS_E2E_TRUSTED_ROOT": "trusted-root.json",
        "ROLLBACK_REPOSITORY": OFFICIAL, "ROLLBACK_RELEASE": RELEASE, "V1_0_0B7_CALLS": calls.as_posix(),
        "V1_0_0B7_RESULTS": json.dumps({route: _refused(route, "1.0.0b1+build.7") for route in ROUTES}),
        **environment,
    })
    # Git Bash starts the step's processes slowly on a busy host, so the limit only stops a hang.
    result = subprocess.run([str(_bash_executable()), str(script)], env=env, cwd=ROOT, capture_output=True,
                            text=True, timeout=120, check=False)
    recorded = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()] if calls.exists() else []
    return result, recorded


def test_the_rollback_step_pins_v1_0_0b7_unredacted_and_reads_each_route_redacted(tmp_path):
    """v1.0.0b7 refuses `project pin` while output is redacted, as the published workflow's is."""
    result, calls = _run_rollback_step(tmp_path, "Refuse the Site on v1.0.0b7")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "refused the Site on the configured and Site file routes" in result.stdout
    assert [call["redacted"] for call in calls if "project" in call["arguments"]] == [False]
    routes = [call for call in calls if "--output" in call["arguments"]]
    assert len(routes) == 3 and all(call["redacted"] for call in routes)


REFUSE = "Refuse the Site on v1.0.0b7"
VERSION = "1.0.0b1+build.7"
PLAN_REFUSED = ("plan: exit 1, status invalid, engine matches, operations 0, targets 0, "
                "codes plan.validation-failed content.unknown-field")
SITE_FILE_REFUSED = ("site-file: exit 1, status invalid, engine matches, operations 0, targets 0, "
                     "codes site.invalid content.unknown-field")


def _private(tmp_path: Path) -> str:
    """Values that a fork's public run log must never show: unconfigured names and the runner's paths."""
    return (f"Site plant-east-private in rg-contoso-private for tenant contoso-private, "
            f"project {tmp_path.as_posix()}/rollback-project ::error::injected")


def _assert_public(result: subprocess.CompletedProcess, tmp_path: Path) -> None:
    shown = result.stdout + result.stderr
    for value in ("plant-east-private", "rg-contoso-private", "contoso-private", "injected", tmp_path.as_posix(),
                  str(tmp_path)):
        assert value not in shown, value


@pytest.mark.parametrize("message,reason", [
    ("Error: Project source details are private. Use SITEOPS_REDACT_OUTPUT=0 for an authorized destination.",
     "output-redacted"),
    ("Error: The asset source rate limit was reached. Retry after the limit resets.", "rate-limited"),
    ("Error: GitHub could not be reached for a read-only metadata request.", "github-unreachable"),
    ("Error: The verification tool could not complete within its output/time limits.", "verification-failed"),
    ("Error: The release has no such workspace.", "unclassified"),
], ids=["output-redacted", "rate-limited", "github-unreachable", "verification-failed", "unclassified"])
def test_a_failed_pin_shows_its_exit_and_a_fixed_reason_only(tmp_path, message, reason):
    """The pin log can name runner paths and private values, so the run log gets a fixed reason instead."""
    private = _private(tmp_path)
    result, _ = _run_rollback_step(tmp_path, REFUSE, V1_0_0B7_PIN_ERROR=f"{private}\n{message}",
                                   V1_0_0B7_STDERR=private)
    assert result.returncode == 1
    assert result.stdout.splitlines() == [f"pin: exit 1, {reason}",
                                          "::error::The v1.0.0b7 workspace could not be pinned."]
    _assert_public(result, tmp_path)


def test_a_failed_version_check_shows_its_exit_only(tmp_path):
    result, _ = _run_rollback_step(tmp_path, REFUSE, V1_0_0B7_VERSION=_private(tmp_path))
    assert result.returncode == 1
    assert result.stdout.splitlines() == ["version: exit 0, output differs",
                                          "::error::The published v1.0.0b7 engine is not the one on PATH."]
    _assert_public(result, tmp_path)


@pytest.mark.parametrize("change,shown", [
    ("accepted", "deploy: exit 1, status succeeded, engine matches, operations 0, targets 0, codes none"),
    ("private", "deploy: exit 1, status other, engine differs, operations unknown, targets unknown, "
                "codes run.validation-failed content.unknown-field and 2 unlisted"),
    ("malformed", "deploy: exit 1, result unavailable"),
], ids=["accepted", "private", "malformed"])
def test_a_failed_route_check_shows_allowlisted_outcomes_only(tmp_path, change, shown):
    """After a successful pin, whose log names the runner's project path, a route that v1.0.0b7 did not
    refuse is reported by fixed fields, never by its JSON, its stderr or the pin log."""
    private = _private(tmp_path)
    results: dict[str, Any] = {route: _refused(route, VERSION) for route in ROUTES}
    if change == "accepted":
        results["deploy"].update(status="succeeded", diagnostics=[])
    elif change == "private":
        results["deploy"].update(status=private, engine={"version": private}, sites=[{"name": private}],
                                 summary={"operations": {"total": private}, "sites": {"total": [private]}})
        results["deploy"]["diagnostics"] += [{"code": "plant-east-private", "summary": private}, {"code": [private]}]
    else:
        results["deploy"] = "{" + private
    result, _ = _run_rollback_step(tmp_path, REFUSE, V1_0_0B7_RESULTS=json.dumps(results), V1_0_0B7_STDERR=private)
    assert result.returncode == 1
    assert result.stdout.splitlines() == [PLAN_REFUSED, shown, SITE_FILE_REFUSED]
    assert result.stderr.strip() == "v1.0.0b7 did not refuse the Site before any operation on the deploy route."
    assert "Project: " in (tmp_path / "rollback-pin.log").read_text(encoding="utf-8")
    _assert_public(result, tmp_path)


def test_no_rollback_step_prints_or_uploads_a_private_file():
    """A fork's run log is public, so the job reports fixed outcomes and keeps engine output on the runner."""
    for step in _workflow()["jobs"]["role-rollback"]["steps"]:
        assert "upload-artifact" not in str(step.get("uses", "")), step.get("name")
        run = step.get("run", "")
        assert not re.search(r"\b(cat|tail|head|less|more|tee|sed|awk)\b", run), step.get("name")
        assert all(command.startswith("grep -q") for command in re.findall(r"\bgrep\b\S* *\S*", run)), step.get("name")


def test_the_rollback_and_guided_steps_never_name_a_private_value_in_their_messages():
    for job, name in (("e2e", "Save the guided Site without role assignments"),
                      ("role-rollback", "Save a Site with the run's role skip"),
                      ("role-rollback", "Refuse the Site on v1.0.0b7")):
        run = _step(job, name)["run"]
        for message in re.findall(r'echo "::error::([^"]*)"', run):
            assert "$" not in message, message


@pytest.mark.parametrize("job,name", [
    ("e2e", "Save the guided Site without role assignments"),
    ("role-rollback", "Save a Site with the run's role skip"),
    ("role-rollback", "Refuse the Site on v1.0.0b7"),
])
def test_each_new_bash_step_parses(job, name):
    parsed = subprocess.run([str(_bash_executable()), "-n"], input=_step(job, name)["run"],
                            capture_output=True, text=True, timeout=30, check=False)
    assert parsed.returncode == 0, parsed.stderr


# --- The earlier vault skip name on both CI platforms ------------------------------------------

def _publishable_json(sites: Path, command: list[str], marker: tuple[str, str], monkeypatch, capsys) -> tuple[int, dict]:
    monkeypatch.delenv("SITEOPS_REDACT_OUTPUT", raising=False)
    for name in ("GITHUB_ACTIONS", "TF_BUILD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(*marker)
    capsys.readouterr()
    code = _invoke(["-w", str(WORKSPACE), "--extra-sites-dir", str(sites), *command,
                    "manifests/secretsync/manifest.yaml", "-l", "name=plant", "--output", "json",
                    "--projection", "publishable"])
    return code, json.loads(capsys.readouterr().out)


# Each CI platform sets its marker to the value shown, and both CI templates render these two results.
@pytest.mark.parametrize("marker,platform,prefix", [
    (("GITHUB_ACTIONS", "true"), "github", "::warning::"),
    (("TF_BUILD", "True"), "ado", "##vso[task.logissue type=warning]"),
])
@pytest.mark.parametrize("command,kind", [
    (["validate"], "ValidationResult"), (["plan", "--describe"], "DeploymentPlan"),
])
def test_the_earlier_vault_skip_name_warns_once_without_changing_the_result(
    tmp_path, monkeypatch, capsys, marker, platform, prefix, command, kind,
):
    outcomes = {}
    for name, parameters in (("plain", {}), ("renamed", {"skipRoleAssignments": True})):
        sites = tmp_path / name
        sites.mkdir()
        (sites / "plant.yaml").write_text(yaml.safe_dump({
            "apiVersion": "siteops/v1", "kind": "Site", "name": "plant", "subscription": SUBSCRIPTION,
            "resourceGroup": "rg-plant", "location": "eastus2",
            "properties": {"aioRelease": "2609", "deployOptions": {
                "enableGlobalSite": False, "enableEdgeSite": False, "enableSecretSync": True,
                "enableCertManager": True,
            }},
            "parameters": {"clusterName": "arc-plant", **parameters},
        }), encoding="utf-8")
        code, document = _publishable_json(sites, command, marker, monkeypatch, capsys)
        logs, summary, valid = render_output.render(document, kind, code, platform)
        outcomes[name] = code, document, logs, summary, valid
    (plain_code, plain, plain_logs, _, _), (code, document, logs, summary, valid) = (
        outcomes["plain"], outcomes["renamed"]
    )
    assert code == plain_code == 0 and valid
    assert document["status"] == plain["status"]
    assert [item["code"] for item in document["diagnostics"]] == [
        *(item["code"] for item in plain["diagnostics"]), "deprecation.site-path-renamed",
    ]
    # The first line counts the diagnostics, so only its numbers change.
    assert re.sub(r"\d+", "N", logs[0]) == re.sub(r"\d+", "N", plain_logs[0])
    assert logs[1:-1] == plain_logs[1:]
    assert logs[-1].startswith(f"{prefix}deprecation.site-path-renamed: ")
    assert not any(line.startswith(("::error::", "##vso[task.logissue type=error]")) for line in logs)
    assert all("plant" not in text for text in (json.dumps(document), *logs, *summary))

# --- The live checks, given recorded observations ----------------------------------------------

INSTALL = WORKSPACE / "manifests" / "aio-install" / "manifest.yaml"
LIVE_CHECKS = ROOT / "tests" / "integration" / "test_role_assignment_modes.py"


def _grants():
    return [*roles.install_grants(*_install_outputs()), *roles.vault_grants("vault", "identity"),
            roles.event_hubs_grant("namespace", "extension", "extension-principal")]


def test_the_skip_all_zero_check_fails_on_any_assignment_at_any_scope():
    grants = _grants()
    empty = {grant.scope: [] for grant in grants}
    roles.check_no_role_assigned({"plant": (grants, empty, {})})
    for grant in grants:
        before = {**empty, grant.scope: [{"name": "made-by-content"}]}
        with pytest.raises(pytest.fail.Exception) as raised:
            roles.check_no_role_assigned({"plant": (grants, before, {})})
        assert grant.label in str(raised.value)


def test_the_skip_all_grant_check_needs_only_the_stage_assignment(monkeypatch):
    grants = _grants()
    granted = {grant: str(uuid.uuid4()) for grant in grants}
    listed = {grant.scope + grant.role_id: [{"name": granted[grant]}] for grant in grants}
    monkeypatch.setattr(roles, "wait_for_assignment", lambda grant: listed[grant.scope + grant.role_id])
    roles.check_every_role_granted({"plant": (grants, {}, granted)})
    listed[grants[1].scope + grants[1].role_id].append({"name": grants[1].content_name})
    with pytest.raises(pytest.fail.Exception, match="Expected only the stage's own"):
        roles.check_every_role_granted({"plant": (grants, {}, granted)})
    with pytest.raises(pytest.fail.Exception, match="could not assign"):
        roles.check_every_role_granted(
            {"plant": (grants, {}, {**granted, grants[0]: RuntimeError("AuthorizationFailed")})})


def test_the_saved_site_check_reads_the_file_in_the_extra_site_directory(tmp_path, monkeypatch):
    monkeypatch.setenv(roles.MODE_ENV, "skip-all")
    result = type("Result", (), {"sites": (type("Site", (), {"target": "plant"})(),)})()
    request: Any = _Request({"aio_install_result": result})
    document = {"requiredFeatures": [FEATURE], "parameters": {"skipAllRoleAssignments": True},
                "properties": {"deployOptions": {"enableSecretSync": True}}}
    (tmp_path / "plant.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")
    roles.check_saved_sites(request, [tmp_path])
    for broken in ({"requiredFeatures": []}, {"parameters": {"skipAllRoleAssignments": False}}):
        (tmp_path / "plant.yaml").write_text(yaml.safe_dump({**document, **broken}), encoding="utf-8")
        with pytest.raises(pytest.fail.Exception):
            roles.check_saved_sites(request, [tmp_path])
    monkeypatch.setenv(roles.MODE_ENV, "managed")
    with pytest.raises(pytest.skip.Exception):
        roles.check_saved_sites(request, [tmp_path])


class _Request:
    """Records each fixture a check requests, and answers with a run that has no Site unless told otherwise."""

    def __init__(self, values: dict | None = None):
        self.names: list[str] = []
        self.values = values or {}

    def getfixturevalue(self, name: str):
        self.names.append(name)
        return self.values.get(name, type("Result", (), {"sites": ()})())


def test_the_storage_existing_stage_waits_for_the_grant_after_the_redeploy(monkeypatch):
    monkeypatch.setenv(roles.MODE_ENV, "storage-existing")
    grant = roles.install_grants(*_install_outputs())[0]
    install = type("Result", (), {"sites": (type("Site", (), {"target": "plant"})(),)})()
    redeploy = object()
    deployed = []

    class Orchestrator:
        def resolve_sites(self, manifest, selector):
            assert [step.name for step in manifest.steps] == ["schema-registry"] and selector == "name=plant"
            return ["plant"]

        def deploy(self, **kwargs):
            deployed.append(kwargs["sites"])
            return redeploy

    waited = []
    monkeypatch.setattr(roles, "deployed_install_grants", lambda result, name: (grant, None))
    monkeypatch.setattr(roles, "grant_stage", lambda grants: ({grant.scope: []}, {grant: "foreign"}))
    monkeypatch.setattr(roles, "wait_for_assignment", lambda grant: waited.append(grant) or [{"name": "foreign"}])
    observed, result, after = roles.storage_existing_stage(
        cast(Any, _Request({"aio_install_result": install})), Orchestrator(), "name=plant", INSTALL, WORKSPACE,
    )
    assert observed == {"plant": (grant, [], "foreign")} and result is redeploy and deployed == [["plant"]]
    assert waited == [grant] and after == {"plant": [{"name": "foreign"}]}


@pytest.mark.parametrize("mode", ["managed", "skip-all", "storage-existing"])
def test_each_check_requests_only_the_deployments_of_its_own_mode(monkeypatch, mode):
    monkeypatch.setenv(roles.MODE_ENV, mode)
    checks = {
        "skip-all stage": (lambda request: roles.skip_all_stage(request), "skip-all",
                           ["aio_install_result", "opc_ua_solution_result"]),
        "saved Site": (lambda request: roles.check_saved_sites(request, []), "skip-all", ["aio_install_result"]),
        "storage-existing stage": (lambda request: roles.storage_existing_stage(request, None, None, INSTALL, WORKSPACE),
                                   "storage-existing", ["aio_install_result"]),
    }
    for check, (run, own, names) in checks.items():
        request = _Request()
        # A requested run without Sites stops the check at its first use of the run.
        with pytest.raises((pytest.skip.Exception, pytest.fail.Exception, AssertionError)):
            run(request)
        assert request.names == (names if mode == own else []), check


def test_no_live_check_takes_a_deployment_as_a_parameter():
    """pytest sets up a parameter's fixture before the body checks the mode, so that would deploy it."""
    conftest = ast.parse((ROOT / "tests" / "integration" / "conftest.py").read_text(encoding="utf-8"))
    deployments = {
        node.name for node in conftest.body
        if isinstance(node, ast.FunctionDef) and node.name.endswith(("_result", "_started_at"))
    }
    assert {"aio_install_result", "opc_ua_solution_result", "opc_ua_solution_started_at"} <= deployments
    module = ast.parse(LIVE_CHECKS.read_text(encoding="utf-8"))
    parameters = {
        argument.arg for node in ast.walk(module) if isinstance(node, ast.FunctionDef)
        for argument in node.args.args
    }
    assert not parameters & deployments


def _storage_stage(before, assignment, after_names, status="succeeded"):
    from siteops.results import OperationStatus, RunStatus

    grant = roles.install_grants(*_install_outputs())[0]
    step = type("Step", (), {"identity": type("Identity", (), {"step": "schema-registry"})(),
                             "status": OperationStatus(status)})()
    site = type("Site", (), {"target": "plant", "operations": (step,)})()
    redeploy = type("Result", (), {"status": RunStatus(status), "sites": (site,)})()
    return {"plant": (grant, before, assignment)}, redeploy, {"plant": [{"name": name} for name in after_names]}


def test_the_storage_existing_checks_need_one_assignment_under_another_name():
    foreign = str(uuid.uuid4())
    stage = _storage_stage([], foreign, [foreign])
    roles.check_no_storage_role_assigned(stage)
    roles.check_redeploy_succeeded(stage)
    roles.check_only_the_other_assignment_remains(stage)
    content = roles.install_grants(*_install_outputs())[0].content_name
    with pytest.raises(pytest.fail.Exception, match="despite skipSchemaRegistryStorageRoleAssignments"):
        roles.check_no_storage_role_assigned(_storage_stage([{"name": content}], foreign, [foreign]))
    with pytest.raises(pytest.fail.Exception):
        roles.check_redeploy_succeeded(_storage_stage([], foreign, [foreign], status="failed"))
    for names in ([], [foreign, content], [content]):
        with pytest.raises(pytest.fail.Exception, match="Expected only the one granted under another name"):
            roles.check_only_the_other_assignment_remains(_storage_stage([], foreign, names))
    refused = _storage_stage([], RuntimeError("AuthorizationFailed"), [])
    for check in (roles.check_redeploy_succeeded, roles.check_only_the_other_assignment_remains):
        with pytest.raises(pytest.fail.Exception, match="granted under another name"):
            check(refused)


_PRIVATE_SCOPE = ("/subscriptions/private-subscription/resourceGroups/private-group/providers/Microsoft.Storage/"
                  "storageAccounts/privateaccount/blobServices/default/containers/private-container")
PRIVATE = ("private-subscription", "private-group", "privateaccount", "private-principal", "private-name",
           "private-content", "private-detail")


class _Private:
    """A fake run, Site or step whose repr holds a private value, as a real result's repr holds its outputs."""

    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __repr__(self) -> str:
        return f"Result(detail='private-detail', fields={self.__dict__!r})"


def _private_redeploy(run: str, step: str):
    from siteops.results import OperationStatus, RunStatus

    operation = _Private(identity=_Private(step="schema-registry"), status=OperationStatus(step))
    return _Private(status=RunStatus(run), sites=(_Private(target="plant-a", operations=(operation,)),))


def _fail_role_check(case: str, monkeypatch, tmp_path) -> None:
    grant = roles.Grant("storage", "Storage Blob Data Contributor on the schema registry's storage container",
                        _PRIVATE_SCOPE, "private-principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "private-content")
    row = {"name": "private-name", "principalId": "private-principal", "scope": _PRIVATE_SCOPE,
           "id": f"{_PRIVATE_SCOPE}/providers/Microsoft.Authorization/roleAssignments/private-name"}
    monkeypatch.setattr(roles, "wait_for_assignment", lambda grant: [row])
    observed = {"plant-a": (grant, [], "private-granted")}
    if case == "saved Site":
        monkeypatch.setenv(roles.MODE_ENV, "skip-all")
        (tmp_path / "plant-a.yaml").write_text(yaml.safe_dump({
            "subscription": "private-subscription", "resourceGroup": "private-group",
            "parameters": {"skipAllRoleAssignments": True}, "properties": {"deployOptions": {"enableSecretSync": True}},
        }), encoding="utf-8")
        result = _Private(sites=(_Private(target="plant-a"),))
        roles.check_saved_sites(cast(Any, _Request({"aio_install_result": result})), [tmp_path])
    elif case == "assigned before the grant stage":
        roles.check_no_role_assigned({"plant-a": ([grant], {grant.scope: [row]}, {})})
    elif case == "another assignment after the grant stage":
        roles.check_every_role_granted({"plant-a": ([grant], {}, {grant: "private-granted"})})
    elif case == "assigned by the skipped install":
        roles.check_no_storage_role_assigned(({"plant-a": (grant, [row], "x")}, None, {}))
    elif case == "failed redeploy":
        roles.check_redeploy_succeeded((observed, _private_redeploy("failed", "failed"), {}))
    elif case == "failed redeploy step":
        roles.check_redeploy_succeeded((observed, _private_redeploy("succeeded", "failed"), {}))
    elif case == "another assignment after the redeploy":
        roles.check_only_the_other_assignment_remains((observed, None, {"plant-a": [row]}))
    else:
        roles.assert_content_names([grant], "plant-a")


@pytest.mark.parametrize("case", [
    "saved Site", "assigned before the grant stage", "another assignment after the grant stage",
    "assigned by the skipped install", "failed redeploy", "failed redeploy step",
    "another assignment after the redeploy", "content names",
])
def test_a_failed_role_check_shows_no_assignment_principal_scope_or_account(monkeypatch, tmp_path, case):
    """pytest explains a failed assert with the values it compared and the repr of each object it read, and the
    live test output is public, so a role check fails with its message alone."""
    with pytest.raises(pytest.fail.Exception) as raised:
        _fail_role_check(case, monkeypatch, tmp_path)
    text = str(raised.value)
    assert text.startswith(("Site 'plant-a'", "The schema registry redeploy ended failed."))
    assert [item for item in PRIVATE if item in text] == []


def test_a_grant_shows_only_its_kind_and_role():
    """A grant can reach output inside any value that pytest renders, and its scope, principal and assignment
    name are private."""
    grant = roles.Grant("storage", "Storage Blob Data Contributor", "/subscriptions/private-subscription",
                        "private-principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "private-name")
    assert repr(grant) == "Grant('storage', 'Storage Blob Data Contributor')"


LIVE_CHECK_OWNERS = {
    "test_role_assignment_modes.py": None,
    "test_aio_install_manifest.py": "TestAioInstallRoleAssignments",
    "test_enable_secretsync_manifest.py": "TestSecretSyncRoleAssignments",
    "test_opc_ua_solution_manifest.py": "TestOpcUaSolutionRoleAssignment",
}


def _live_source(relative: str) -> str:
    return (ROOT / "tests" / "integration" / relative).read_text(encoding="utf-8")


def _live_scopes(source: str, owner: str | None) -> list:
    tree = ast.parse(source)
    scopes = [tree] if owner is None else [
        node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == owner
    ]
    assert scopes, f"No class {owner}."
    return scopes


def _bare_asserts(source: str, owner: str | None) -> list[int]:
    """The line of each assert statement in the scope, which pytest would explain with the values it compared."""
    return [node.lineno for scope in _live_scopes(source, owner) for node in ast.walk(scope)
            if isinstance(node, ast.Assert)]


def _fixed_skip(statement) -> bool:
    """Whether a statement only skips, with fixed text, when a local name is false."""
    if not (isinstance(statement, ast.If) and not statement.orelse and len(statement.body) == 1
            and isinstance(statement.body[0], ast.Expr) and isinstance(statement.test, ast.UnaryOp)
            and isinstance(statement.test.op, ast.Not) and isinstance(statement.test.operand, ast.Name)):
        return False
    call = statement.body[0].value
    return (isinstance(call, ast.Call) and ast.unparse(call.func) == "pytest.skip" and not call.keywords
            and len(call.args) == 1 and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str))


def _outside_the_wrapper(source: str, owner: str | None) -> tuple[list[str], int]:
    """Each live check or stage fixture with a statement that runs outside published_failure, other than a fixed
    text skip after it, and how many functions were read."""
    found, functions = [], 0
    for scope in _live_scopes(source, owner):
        for function in (node for node in ast.walk(scope) if isinstance(node, ast.FunctionDef)):
            functions += 1
            body = function.body[1:] if ast.get_docstring(function) is not None else function.body
            wrapped = bool(body) and isinstance(body[0], ast.With) and any(
                isinstance(item.context_expr, ast.Call)
                and ast.unparse(item.context_expr.func) in ("published_failure", "roles.published_failure")
                for item in body[0].items
            )
            if not wrapped or not all(_fixed_skip(statement) for statement in body[1:]):
                found.append(f"{function.lineno} {function.name}")
    return found, functions


def test_each_live_role_check_fails_through_require():
    """A bare assert in a live role check would print what it compared, so each check calls require instead."""
    found = [f"{relative}:{line}" for relative, owner in {**LIVE_CHECK_OWNERS, "helpers/roles.py": None}.items()
             for line in _bare_asserts(_live_source(relative), owner)]
    assert found == []


def test_each_live_role_check_runs_inside_published_failure():
    """An unexpected error renders its frames and their arguments, so each live role check and stage fixture
    runs inside published_failure, and only a skip with fixed text follows it."""
    unwrapped, checked = [], 0
    for relative, owner in LIVE_CHECK_OWNERS.items():
        found, functions = _outside_the_wrapper(_live_source(relative), owner)
        unwrapped += [f"{relative}:{item}" for item in found]
        checked += functions
    assert checked >= 11 and unwrapped == []


INSTALL_SKIP = '        if not checked:\n            pytest.skip("The Sites under test skip both install roles.")\n'
STAGE_CALL = "            roles.check_no_role_assigned(skip_all_stage)\n"
STAGE_WRAPPER = '    with roles.published_failure("The skip-all grant stage"):\n'


@pytest.mark.parametrize(("relative", "anchor", "change", "bare", "outside"), [
    # A benign assert after the wrapper runs outside it, and pytest explains it with what it compared.
    ("test_aio_install_manifest.py", INSTALL_SKIP, lambda anchor: "        assert checked >= 0\n" + anchor, True, True),
    # A bare assert inside the wrapper still prints what it compared.
    ("test_role_assignment_modes.py", STAGE_CALL, lambda anchor: "            assert skip_all_stage\n" + anchor,
     True, False),
    # A skip after the wrapper whose text holds a value is not fixed text.
    ("test_aio_install_manifest.py", INSTALL_SKIP,
     lambda anchor: anchor.replace('"The Sites under test skip both install roles."', 'f"{checked}"'), False, True),
    # A statement before the wrapper runs outside it.
    ("test_role_assignment_modes.py", STAGE_WRAPPER, lambda anchor: "    request.node.name\n" + anchor, False, True),
    # The source as it is holds neither.
    ("test_role_assignment_modes.py", STAGE_CALL, lambda anchor: anchor, False, False),
], ids=["assert-after-the-wrapper", "assert-in-a-live-check", "skip-with-a-value", "statement-before-the-wrapper",
        "unchanged"])
def test_the_live_check_guards_find_what_they_guard(relative, anchor, change, bare, outside):
    """Each guard runs on a copy of a live check source, changed in memory, and finds its own target only."""
    source = _live_source(relative)
    assert source.count(anchor) == 1
    changed, owner = source.replace(anchor, change(anchor)), LIVE_CHECK_OWNERS[relative]
    assert (bool(_bare_asserts(changed, owner)), bool(_outside_the_wrapper(changed, owner)[0])) == (bare, outside)


# The planted values live in their own module, so a rendered frame's source lines cannot hold them.
LIVE_PLANTED = """
from siteops.results import OperationStatus, RunStatus
from tests.integration.helpers import roles

SCOPE = ("/subscriptions/planted-subscription/resourceGroups/planted-group/providers/Microsoft.Storage/"
         "storageAccounts/plantedaccount/blobServices/default/containers/planted-container")
GRANT = roles.Grant("storage", "Storage Blob Data Contributor on the schema registry's storage container",
                    SCOPE, "planted-principal", roles.STORAGE_BLOB_DATA_CONTRIBUTOR, "planted-content")
ROW = {"name": "planted-name", "principalId": "planted-principal", "scope": SCOPE}
SAVED = "parameters: {skipAllRoleAssignments: true\\nsubscription: planted-yaml\\n"


class Private:
    def __init__(self, **fields):
        self.__dict__.update(fields)

    def __repr__(self):
        return f"Result(detail='planted-detail', fields={self.__dict__!r})"


def redeploy(run, step):
    operation = Private(identity=Private(step="schema-registry"), status=OperationStatus(step))
    return Private(status=RunStatus(run), sites=(Private(target="plant-a", operations=(operation,)),))


RUN = Private(sites=(Private(target="plant-a", operations=()),))
GROUP = "/subscriptions/planted-subscription/resourceGroups/planted-group"
EXTENSION = (GROUP + "/providers/Microsoft.Kubernetes/connectedClusters/planted-cluster/providers/"
             "Microsoft.KubernetesConfiguration/extensions/planted-extension")


class Step:
    def __init__(self, step, **outputs):
        self.identity = Private(step=step)
        self.outputs = outputs

    def copy_outputs(self):
        return dict(self.outputs)

    def __repr__(self):
        return f"Step(detail='planted-detail', outputs={self.outputs!r})"


def run(*steps):
    return Private(sites=(Private(target="plant-a", operations=steps),))


INSTALL = run(
    Step("schema-registry",
         schemaRegistry={"id": GROUP + "/providers/Microsoft.DeviceRegistry/schemaRegistries/planted-registry",
                         "principalId": "planted-registry-principal"},
         storageAccount={"id": GROUP + "/providers/Microsoft.Storage/storageAccounts/plantedaccount",
                         "containerUrl": "https://plantedaccount.blob.core.windows.net/planted-container"}),
    Step("aio-instance", aioExtension={"id": EXTENSION, "identityPrincipalId": "planted-principal"}),
    # Without its principal, the Key Vault check stops on an error that lists the outputs the step has.
    Step("secretsync", keyVaultResourceId=GROUP + "/providers/Microsoft.KeyVault/vaults/planted-vault",
         **{"planted-output": "planted-detail"}),
)
SAMPLE = run(Step("opc-ua-solution", eventHub={"namespace": "planted-namespace"},
                  resolvedExtensionName="planted-extension"))


def storage_row(scope):
    return {"name": "planted-name", "principalId": "planted-registry-principal", "scope": scope,
            "roleDefinitionId": "/subscriptions/planted-subscription/providers/Microsoft.Authorization/"
                                f"roleDefinitions/{roles.STORAGE_BLOB_DATA_CONTRIBUTOR}"}


class Orchestrator:
    def load_site(self, name):
        return name

    def carried_site(self, site):
        return Private(parameters={})

    def __repr__(self):
        return "Orchestrator(detail='planted-detail')"
"""
LIVE_PUBLISHED = """
import pytest

import planted
from tests.integration import test_role_assignment_modes as live
from tests.integration.helpers import roles
from tests.integration.test_role_assignment_modes import skip_all_stage

pytestmark = pytest.mark.integration
OBSERVED = {"plant-a": (planted.GRANT, [], "planted-granted")}


@pytest.fixture(autouse=True)
def private_listing(monkeypatch, tmp_path):
    monkeypatch.setattr(roles, "wait_for_assignment", lambda grant: [planted.ROW])
    monkeypatch.setenv("SITEOPS_EXTRA_SITES_DIRS", str(tmp_path))
    (tmp_path / "plant-a.yaml").write_text(planted.SAVED, encoding="utf-8")


@pytest.fixture(scope="module")
def aio_install_result():
    return planted.RUN


@pytest.fixture(scope="module")
def opc_ua_solution_result():
    return planted.RUN


def test_saved_site(request):
    live.TestSkipAllRoleAssignments().test_the_saved_site_lists_the_feature_beside_the_skip(request)


def test_assigned_before_the_grant_stage():
    live.TestSkipAllRoleAssignments().test_no_role_is_assigned_at_any_scope(
        {"plant-a": ([planted.GRANT], {planted.GRANT.scope: [planted.ROW]}, {})})


def test_another_assignment_after_the_grant_stage():
    live.TestSkipAllRoleAssignments().test_the_grant_stage_assigns_every_role(
        {"plant-a": ([planted.GRANT], {}, {planted.GRANT: "planted-granted"})})


def test_a_check_that_stops_on_an_unexpected_error():
    live.TestSkipAllRoleAssignments().test_no_role_is_assigned_at_any_scope({"plant-a": ([planted.GRANT], {}, {})})


def test_assigned_by_the_skipped_install():
    live.TestStorageExistingRoleAssignment().test_the_skipped_install_assigned_no_storage_role(
        ({"plant-a": (planted.GRANT, [planted.ROW], "x")}, None, {}))


def test_failed_redeploy():
    live.TestStorageExistingRoleAssignment().test_the_redeploy_with_the_skip_succeeds(
        (OBSERVED, planted.redeploy("failed", "failed"), {}))


def test_failed_redeploy_step():
    live.TestStorageExistingRoleAssignment().test_the_redeploy_with_the_skip_succeeds(
        (OBSERVED, planted.redeploy("succeeded", "failed"), {}))


def test_another_assignment_after_the_redeploy():
    live.TestStorageExistingRoleAssignment().test_only_the_assignment_under_another_name_remains(
        (OBSERVED, None, {"plant-a": [planted.ROW]}))


def test_a_stage_that_stops_while_it_reads_the_deployments(skip_all_stage):
    pass
"""
# The Manifest role classes, collected here with planted fixtures in place of the deployments.
LIVE_MANIFESTS = """
import pytest

import planted
from tests.integration.helpers import roles
from tests.integration.test_aio_install_manifest import TestAioInstallRoleAssignments
from tests.integration.test_enable_secretsync_manifest import TestSecretSyncRoleAssignments
from tests.integration.test_opc_ua_solution_manifest import TestOpcUaSolutionRoleAssignment

pytestmark = pytest.mark.integration


@pytest.fixture(autouse=True)
def private_listing(monkeypatch):
    monkeypatch.setattr(roles, "wait_for_assignment", lambda grant: [planted.ROW])


@pytest.fixture
def orchestrator():
    return planted.Orchestrator()


@pytest.fixture
def aio_install_result():
    return planted.INSTALL


@pytest.fixture
def secretsync_result():
    return planted.INSTALL


@pytest.fixture
def opc_ua_solution_result():
    return planted.SAMPLE
"""
# The storage-existing stage and its checks, collected with the stage fixture itself. PATCHES replaces the
# Azure CLI calls: one module refuses each grant, and the other stops the stage while it reads a scope.
LIVE_STORAGE = """
import pytest

import planted
from tests.integration.helpers import roles
from tests.integration.test_role_assignment_modes import TestStorageExistingRoleAssignment, storage_existing_stage

pytestmark = pytest.mark.integration


def refused(*args, **kwargs):
    raise RuntimeError(f"The Azure CLI failed with planted-az-stderr for {args!r}.")


@pytest.fixture(scope="module", autouse=True)
def storage_existing_mode():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(roles.MODE_ENV, "storage-existing")
        PATCHES
        yield


@pytest.fixture(scope="module")
def orchestrator():
    return planted.Orchestrator()


@pytest.fixture(scope="module")
def selector():
    return "name=planted-selector"


@pytest.fixture(scope="module")
def aio_install_result():
    return planted.INSTALL
"""
LIVE_STORAGE_PATCHES = {
    "test_live_storage_refused.py": ('patch.setattr(roles, "assignments_at", lambda scope, timeout=120: '
                                     '[planted.storage_row(scope)])\n        patch.setattr(roles, "assign", refused)'),
    "test_live_storage_stops.py": 'patch.setattr(roles, "assignments_at", refused)',
}
PLANTED_VALUES = ("planted-subscription", "planted-group", "plantedaccount", "planted-container", "planted-principal",
                  "planted-name", "planted-content", "planted-detail", "planted-yaml", "planted-granted",
                  "planted-registry", "planted-cluster", "planted-extension", "planted-vault", "planted-namespace",
                  "planted-output", "planted-az-stderr", "planted-selector")


def test_a_failed_live_role_check_publishes_no_private_value_under_the_workflow_options(tmp_path):
    """The E2E job runs pytest with -v, -m integration, --tb=long and a JUnit report, and both reach the public
    log and artifact. A failed role check, an unexpected error inside one and a failed stage fixture each publish
    only fixed text, counts and the Site name, whatever the objects they compared hold. The mode checks, the
    Manifest role classes and both stage fixtures run with their fixtures injected as pytest injects them."""
    (tmp_path / "planted.py").write_text(LIVE_PLANTED, encoding="utf-8")
    modules = {"test_live_published.py": LIVE_PUBLISHED, "test_live_manifests.py": LIVE_MANIFESTS,
               **{name: LIVE_STORAGE.replace("PATCHES", patches) for name, patches in LIVE_STORAGE_PATCHES.items()}}
    for name, text in modules.items():
        (tmp_path / name).write_text(text, encoding="utf-8")
    report, values = tmp_path / "report.xml", tmp_path / "mask-values"
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-c", str(ROOT / "pyproject.toml"), "-p", "no:cacheprovider",
         *(str(tmp_path / name) for name in modules), "-v", "-m", "integration", "--tb=long", f"--junitxml={report}",
         f"--basetemp={tmp_path / 'basetemp'}"],
        cwd=tmp_path, env={**os.environ, "PYTHONPATH": os.pathsep.join((str(ROOT), str(tmp_path))),
                           roles.MODE_ENV: "skip-all", "MASK_VALUES_FILE": str(values)},
        capture_output=True, text=True, encoding="utf-8", timeout=300, check=False,
    )
    published = {"log": result.stdout + result.stderr, "junit": report.read_text(encoding="utf-8")}
    assert result.returncode == 1 and "14 failed, 4 errors" in published["log"], published["log"][-2000:]
    assert published["log"].count("Site 'plant-a'") >= 8
    # Each new route ran to its own failure rather than skipping.
    for message in ("Storage Blob Data Contributor on the schema registry's storage container has 1 assignments",
                    "The Key Vault role name check stopped with AssertionError.",
                    "Azure Event Hubs Data Sender on the sample's Event Hubs namespace has 1 assignments",
                    "the install assigned the storage role 1 times",
                    "The storage-existing stage stopped with RuntimeError."):
        assert message in published["log"], message
    # A YAML parse error quotes the line it stopped at, so the saved Site check fails with fixed text.
    assert "Site 'plant-a': the saved Site file could not be read as YAML." in published["log"]
    leaks = {channel: [value for value in PLANTED_VALUES if value in text] for channel, text in published.items()}
    assert leaks == {"log": [], "junit": []}
    # The grant's private names reach the maskers too, which hide them wherever else they appear.
    recorded = {line.strip() for line in values.read_text(encoding="utf-8").splitlines()}
    assert {"planted-subscription", "planted-group", "plantedaccount", "planted-container", "planted-principal",
            "planted-content", "planted-registry", "planted-registry-principal", "planted-namespace"} <= recorded
    assert "default" not in recorded
    masked = tmp_path / "masked.xml"
    report.write_text(report.read_text(encoding="utf-8").replace("plant-a", "plantedaccount"), encoding="utf-8")
    subprocess.run([sys.executable, str(ROOT / "scripts" / "mask-test-output.py"), "junit", str(report), str(masked)],
                   env={**os.environ, "MASK_VALUES_FILE": str(values)}, timeout=60, check=True)
    assert "plantedaccount" not in masked.read_text(encoding="utf-8")
