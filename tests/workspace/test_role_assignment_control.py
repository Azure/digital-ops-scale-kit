"""Role assignment control: every grant the content creates, and the Site settings that skip it.

What this module guarantees:

1. Every workspace `.bicep` file compiles, and every ARM template `.json` file parses, and each role assignment
   that one creates is found: `Microsoft.Authorization/roleAssignments` or the providers form, as a child,
   symbolic or in a module at any depth, behind any condition or loop, in any case. A file that holds a grant
   and that no Manifest deploys, directly or as an inlined module, fails, and so does an unused copy of one.
2. The parameters that each grant's conditions and loop counts read, and its role definition IDs, are traced
   through a closed ARM expression grammar and function allowlist (`tests/workspace/arm_grants.py`). Anything
   else fails closed: a function outside the allowlist, a dynamic `parameters()` or `variables()` name or
   resource type, a linked template, a module evaluated in its parent's scope or with a property loop, a Key
   Vault reference, a role definition ID that a deployment parameter chooses, a value or user defined function
   that refers to itself, or a gate parameter that is neither pinned nor listed in `NON_SKIP_GATE_PARAMETERS`.
3. `az bicep snapshot` shows that each pinned setting removes exactly its pinned grants, that
   `skipAllRoleAssignments: true` removes all of them, and that the Key Vault rename handles both names, an
   explicit null and a disagreement.
4. The content interface, `entry.yaml`, the typed input contract of each Manifest under `manifests/`, the
   planned step parameters, the role IDs and delegation condition in the CI/CD setup guide, and the three step
   tables all match the pinned grants.

What it does not cover:

1. Access granted other than by Azure role assignments, such as Privileged Identity Management requests, Key
   Vault access policies, storage keys or shared access signatures, Kubernetes RBAC and host scripts. The
   workspace templates manage Azure access only through role assignments.
2. Linked templates, which are refused rather than fetched. Every workspace module is local Bicep, inlined at
   build time.
3. Whether live Azure grants suffice and have propagated. The live E2E role assignment modes own that.
4. Templates outside `workspaces/iot-operations/`.
"""

import dataclasses
import functools
import itertools
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml

from siteops.content_interface import local_interface_path, read_content_interface
from siteops.guided_inputs import contract_path, load_contract
from siteops.models import DeploymentStep, Manifest
from siteops.orchestrator import Orchestrator
from siteops.planning import (
    DeploymentOperation,
    LiteralValue,
    PlanDisposition,
    PlanIntent,
    PlanStatus,
    resolve_plan_value,
)
from siteops.site_admission import site_near_misses
from tests.integration.helpers import roles
from tests.workspace import arm_grants
from tests.workspace.bicep_snapshot_helpers import _bicep, _snapshot, _snapshot_document
from tests.workspace.conftest import WORKSPACE_PATH, az_path
from tests.workspace.plan_helpers import _session
from tests.workspace.role_assignment_helpers import (
    ALL,
    FEATURE,
    REGISTRY_SKIP,
    SKIPS,
    STORAGE_SKIP,
    VAULT_SKIP,
    _project,
)

OLD_VAULT_SKIP = "skipRoleAssignments"
SAMPLE_OPTION = "createRoleAssignment"
STORAGE = "ba92f5b4-2d11-453d-a403-e96b0029c9fe"
ADMINISTRATOR = "12675fd7-7f59-493f-9201-f7944860a2f1"
SECRETS_USER = "4633458b-17de-408a-b874-0445c86b69e6"
READER = "21090545-7ca7-4776-b22c-e363652d74d2"
DATA_SENDER = "2b629674-e913-4c01-ae53-ef4638d8f975"
GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
CONFLICT = "Set skipSecretSyncKeyVaultRoleAssignments or skipRoleAssignments, not both with different values."
SUBSCRIPTION = "00000000-0000-0000-0000-000000000001"

# Every role assignment that a workspace Manifest deploys, by the template that holds it, with the Site
# settings that leave it to the operator. Each per grant setting covers exactly its rows here and never
# widens: a new grant gets its own setting, named for the identity that receives it and then its target, in a
# new content feature. skipAllRoleAssignments covers every grant.
PINNED_GRANTS = {
    "samples/opc-ua-solution/template.bicep": ((DATA_SENDER, (ALL, SAMPLE_OPTION)),),
    "templates/deps/schema-registry-role.bicep": ((ADMINISTRATOR, (ALL, REGISTRY_SKIP)),),
    "templates/deps/schema-registry.bicep": ((STORAGE, (ALL, STORAGE_SKIP)),),
    "templates/secretsync/enable-secretsync.bicep": (
        (READER, (ALL, VAULT_SKIP, OLD_VAULT_SKIP)), (SECRETS_USER, (ALL, VAULT_SKIP, OLD_VAULT_SKIP)),
    ),
}
# The value of each setting that leaves its grants to the operator. Every other setting skips with true.
SKIP_VALUES = {SAMPLE_OPTION: False}


@pytest.fixture(scope="module")
def templates(tmp_path_factory) -> Path:
    """A copy of the templates and the OPC UA sample, so snapshots write nothing into the workspace."""
    root = tmp_path_factory.mktemp("role-assignment-control")
    shutil.copytree(WORKSPACE_PATH / "templates", root / "templates")
    shutil.copytree(WORKSPACE_PATH / "samples" / "opc-ua-solution", root / "samples" / "opc-ua-solution")
    return root


def _roles(root: Path, name: str, template: str, parameters: dict) -> list[str]:
    document = _snapshot_document(root, name, template, parameters)
    return sorted(
        GUID.findall(resource["properties"]["roleDefinitionId"])[-1]
        for resource in document["predictedResources"]
        if arm_grants.is_role_assignment(resource["type"])
    )


def _skips(**values):
    """Template parameters for the skips that are set, leaving out the ones that are None."""
    return {name: value for name, value in values.items() if value is not None}


VAULT = {
    "aioInstanceName": "aio", "customLocationName": "cl", "customLocationNamespace": "azure-iot-operations",
    "customLocationId": f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg/providers/"
                        "Microsoft.ExtendedLocation/customLocations/cl",
    "connectedClusterName": "arc", "oidcIssuerUrl": "https://issuer.example/", "instanceLocation": "eastus",
    "schemaRegistryResourceId": f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg/providers/"
                                "Microsoft.DeviceRegistry/schemaRegistries/sr",
    "aioApiVersion": "2025-10-01",
}
SAMPLE = {"clusterName": "arc", "customLocationName": "cl", "aioInstanceName": "aio", "adrNamespaceName": "ns"}
# The parameters each pinned template needs for a snapshot.
TEMPLATE_PARAMETERS = {
    "samples/opc-ua-solution/template.bicep": SAMPLE,
    "templates/deps/schema-registry-role.bicep": {
        "schemaRegistryName": "plant-registry", "aioExtensionPrincipalId": "00000000-0000-0000-0000-0000000000aa",
    },
    "templates/deps/schema-registry.bicep": {"schemaRegistryName": "plant-registry"},
    "templates/secretsync/enable-secretsync.bicep": VAULT,
}
# Each parameter other than a skip that a grant's conditions or loop counts read, by template, with the value that
# switches the grant on. Each is merged into the template's snapshot parameters, so the polarity snapshots see the
# grant. Today no grant reads one.
NON_SKIP_GATE_PARAMETERS: dict[str, dict[str, Any]] = {}


def _baseline_parameters(template: str, snapshot: dict = TEMPLATE_PARAMETERS,
                         enabling: dict = NON_SKIP_GATE_PARAMETERS) -> dict:
    """A template's snapshot parameters with each value that switches one of its grants on."""
    parameters, flags = snapshot[template], enabling.get(template, {})
    overlap = sorted(set(parameters) & set(flags))
    assert not overlap, f"{template} sets {overlap} in both TEMPLATE_PARAMETERS and NON_SKIP_GATE_PARAMETERS."
    return {**parameters, **flags}


def _assert_baseline(roles: list[str]) -> None:
    assert roles, (
        "The template's baseline snapshot holds no grant, so its polarity cases would pass on an empty list. Give "
        "each parameter that switches a grant on its value in NON_SKIP_GATE_PARAMETERS."
    )


_EACH_SETTING = [
    (template, setting) for template, grants in PINNED_GRANTS.items()
    for setting in (None, *sorted({name for _, names in grants for name in names}))
]


@pytest.mark.parametrize("template,setting", _EACH_SETTING,
                         ids=[f"{Path(template).stem}-{setting or 'none'}" for template, setting in _EACH_SETTING])
def test_each_grant_follows_exactly_its_pinned_settings(templates, template, setting):
    """A snapshot shows which grants a setting leaves out, so a setting that reads inverted or skips another
    grant fails here, as the compiled map below cannot tell."""
    parameters = _baseline_parameters(template)
    if setting:
        parameters[setting] = SKIP_VALUES.get(setting, True)
    expected = sorted(role for role, names in PINNED_GRANTS[template] if setting not in names)
    found = _roles(templates, f"pinned-{Path(template).stem}-{setting}", template, parameters)
    assert found == expected
    if setting is None:
        _assert_baseline(found)


@pytest.mark.parametrize("skip_all,new,old", itertools.product([None, True], [None, True, False], [None, True, False]))
def test_the_vault_grants_follow_both_names_and_refuse_a_disagreement(templates, skip_all, new, old):
    name = f"vault-{skip_all}-{new}-{old}"
    parameters = {**VAULT, **_skips(skipAllRoleAssignments=skip_all, skipSecretSyncKeyVaultRoleAssignments=new,
                                    skipRoleAssignments=old)}
    if new is not None and old is not None and new != old:
        # The disagreement fails even when the global skip would skip the grants anyway.
        result = _snapshot(templates, name, "templates/secretsync/enable-secretsync.bicep", parameters)
        assert result.returncode != 0 and CONFLICT in result.stderr
        return
    skipped = skip_all or (new if new is not None else old if old is not None else False)
    roles = _roles(templates, name, "templates/secretsync/enable-secretsync.bicep", parameters)
    assert roles == ([] if skipped else sorted([SECRETS_USER, READER]))


# A Site that writes the old name as null reaches the vault template as an explicit null under the new name.
EXPLICIT_NULL = "explicit null"


@pytest.mark.parametrize("new,old,skipped", [
    (EXPLICIT_NULL, None, False), (None, EXPLICIT_NULL, False), (EXPLICIT_NULL, EXPLICIT_NULL, False),
    (EXPLICIT_NULL, True, True), (False, EXPLICIT_NULL, False), (True, EXPLICIT_NULL, True),
])
def test_an_explicit_null_reads_as_unset_on_the_vault(templates, new, old, skipped):
    parameters = dict(VAULT)
    for name, value in (("skipSecretSyncKeyVaultRoleAssignments", new), ("skipRoleAssignments", old)):
        if value is not None:
            parameters[name] = None if value == EXPLICIT_NULL else value
    roles = _roles(templates, f"vault-null-{new}-{old}".replace(" ", "-"),
                   "templates/secretsync/enable-secretsync.bicep", parameters)
    assert roles == ([] if skipped else sorted([SECRETS_USER, READER]))


def test_the_interface_lists_each_skip_and_the_renamed_vault_skip(workspace):
    interface = read_content_interface(local_interface_path(workspace))
    assert interface.listed_paths == {f"parameters.{name}": (FEATURE, False) for name in SKIPS}
    assert [(item.path, item.replacement) for item in interface.renamed] == [
        ("parameters.skipRoleAssignments", "parameters.skipSecretSyncKeyVaultRoleAssignments"),
    ]


ENTRY_TYPES = {bool: "boolean", str: "string", int: "integer"}


def test_entry_input_rows_name_and_type_each_listed_setting_as_the_interface_does(workspace):
    """Every listed setting has a row in an entry that lists inputs, with its neutral value's type. A row for a
    role assignment skip names a listed setting, never a renamed one or a near miss."""
    interface = read_content_interface(local_interface_path(workspace))
    renamed = {item.path for item in interface.renamed}
    rows: dict[str, list[tuple[str, str]]] = {}
    for path in sorted(workspace.rglob("entry.yaml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        for row in document.get("inputs") or ():
            field = row["field"]
            assert field not in renamed, (path, field)
            if field in interface.listed_paths or re.fullmatch(r"parameters\.skip\w*RoleAssignments?", field):
                rows.setdefault(field, []).append((path.relative_to(workspace).as_posix(), row["type"]))
    assert set(rows) == set(interface.listed_paths)
    for field, found in rows.items():
        expected = ENTRY_TYPES[type(interface.listed_paths[field][1])]
        assert all(kind == expected for _, kind in found), (field, found)


def test_a_singular_skip_name_suggests_the_plural_one(workspace):
    interface = read_content_interface(local_interface_path(workspace))
    site = dataclasses.replace(Orchestrator(workspace).load_site("munich-dev"), parameters={
        "clusterName": "arc", **{name.removesuffix("s"): True for name in SKIPS},
    })
    messages = site_near_misses(site, interface, frozenset({"clusterName"}))
    assert sorted(messages) == sorted(
        f"Site 'munich-dev' sets parameters.{name.removesuffix('s')}, which no template accepts. "
        f"Did you mean parameters.{name}?" for name in SKIPS
    )


@pytest.mark.parametrize("key", [
    "skipAioRoleAssignments", "skipAoiRoleAssignments", "skipAdrRoleAssignments", "skipArcRoleAssignments",
    "skipAksRoleAssignments", "skipAclRoleAssignments", "skipValutRoleAssignments", "skipVaultRoleAssignments",
])
def test_a_key_for_another_grant_is_never_offered_the_global_skip(workspace, key):
    """Each of these names a grant of its own, so offering skipAllRoleAssignments would skip every grant."""
    interface = read_content_interface(local_interface_path(workspace))
    site = dataclasses.replace(Orchestrator(workspace).load_site("munich-dev"), parameters={"clusterName": "arc", key: True})
    assert site_near_misses(site, interface, frozenset({"clusterName"})) == ()


def _manifests(workspace: Path) -> dict[str, Manifest]:
    """Each Manifest under a workspace, in a .yaml or .yml file, by its path from the workspace."""
    found = {}
    for path in sorted([*workspace.rglob("*.yaml"), *workspace.rglob("*.yml")]):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(document, dict) and document.get("kind") == "Manifest":
            found[path.relative_to(workspace).as_posix()] = Manifest.from_file(path, workspace_root=workspace)
    return found


def _run_templates(workspace: Path) -> set[str]:
    """The templates that the workspace's Manifests deploy, by path from the workspace."""
    root = workspace.resolve()
    return {
        (workspace / step.template).resolve().relative_to(root).as_posix()
        for manifest in _manifests(workspace).values()
        for step in manifest.steps if getattr(step, "template", None)
    }


@pytest.fixture(scope="module")
def compiled_workspace(tmp_path_factory) -> dict[str, dict]:
    """Every workspace .bicep file compiled to ARM in one Bicep run, and every ARM template .json file."""
    return arm_grants.compile_tree(WORKSPACE_PATH, tmp_path_factory.mktemp("compiled-workspace"), shutil.which("az"))


@pytest.fixture(scope="module")
def deployed(compiled_workspace) -> dict[str, dict]:
    """Each template that a workspace Manifest deploys, compiled, so modules and loops are expanded."""
    templates = _run_templates(WORKSPACE_PATH)
    assert templates <= set(compiled_workspace), sorted(templates - set(compiled_workspace))
    return {template: compiled_workspace[template] for template in sorted(templates)}


def test_each_listed_and_renamed_setting_is_a_parameter_of_a_deployed_template(workspace, deployed):
    interface = read_content_interface(local_interface_path(workspace))
    declared = {name for document in deployed.values() for name in document.get("parameters") or {}}
    for path in (*interface.listed_paths, *(item.path for item in interface.renamed)):
        container, name = path.split(".")
        assert container == "parameters" and name in declared, path


@functools.cache
def _settings() -> frozenset[str]:
    """The Site settings that the content interface lists or renamed."""
    interface = read_content_interface(local_interface_path(WORKSPACE_PATH))
    return frozenset(
        path.split(".", 1)[1] for path in (*interface.listed_paths, *(item.path for item in interface.renamed))
    )


def _skip_settings(names: set[str]) -> tuple[str, ...]:
    """The names that skip a grant: each setting the interface lists or renamed, and any parameter whose name
    says it controls role assignments, such as the OPC UA sample's createRoleAssignment."""
    return tuple(sorted(name for name in names if name in _settings() or "RoleAssignment" in name))


def _coverage(table: dict) -> dict[str, list[tuple[str, str]]]:
    """For each setting, the grants it leaves to the operator, as template and role."""
    covered: dict[str, list[tuple[str, str]]] = {}
    for template, grants in table.items():
        for role, names in grants:
            for name in names:
                covered.setdefault(name, []).append((template, role))
    return {name: sorted(grants) for name, grants in covered.items()}


def _found_grants(documents: dict[str, dict]) -> dict[str, tuple]:
    """Each template's grants, as the role and every parameter that its gates read, sorted."""
    found = {}
    for template, document in documents.items():
        grants = sorted((role, tuple(sorted(names))) for role, names in arm_grants.grants(document))
        if grants:
            found[template] = tuple(grants)
    return found


def _check_pins(found: dict[str, tuple], pinned_grants: dict = PINNED_GRANTS,
                enabling: dict = NON_SKIP_GATE_PARAMETERS) -> None:
    """Each grant's gate parameters, less its template's allowlisted flags, are exactly the settings pinned for
    it, so a new grant, a widened skip or a gate that reads an unlisted parameter fails."""
    for template, grants in found.items():
        flags, read = set(enabling.get(template, {})), {name for _, names in grants for name in names}
        assert flags <= read, (
            f"{template} lists {sorted(flags - read)} in NON_SKIP_GATE_PARAMETERS, which gate none of its grants."
        )
    found = {
        template: tuple(sorted(
            (role, tuple(sorted(set(names) - set(enabling.get(template, {}))))) for role, names in grants
        ))
        for template, grants in found.items()
    }
    pinned = {
        template: tuple(sorted((role, tuple(sorted(names))) for role, names in grants))
        for template, grants in pinned_grants.items()
    }
    unskipped = [(template, role) for template, grants in found.items() for role, names in grants if ALL not in names]
    assert not unskipped, f"skipAllRoleAssignments must skip every grant: {unskipped}"
    found_coverage, pinned_coverage = _coverage(found), _coverage(pinned)
    skips = (set(pinned_coverage) | _settings()) - {ALL}
    for name in sorted((set(found_coverage) | set(pinned_coverage)) & skips):
        assert found_coverage.get(name) == pinned_coverage.get(name), (
            f"{name} leaves {found_coverage.get(name)} to the operator, pinned {pinned_coverage.get(name)}. A per "
            "grant setting never widens: give a new grant its own setting, named for the identity that receives "
            "it and then its target, in a new content feature."
        )
    assert found == pinned, (
        "Pin each grant in PINNED_GRANTS with the settings that skip it, and its row in the CI/CD setup guide. A "
        "parameter that only switches a grant on goes in NON_SKIP_GATE_PARAMETERS, with the value that does."
    )


def test_every_grant_the_workspace_deploys_is_pinned_to_the_settings_that_skip_it(deployed):
    """Compiled ARM shows every grant, behind any flag or loop, so a grant that no row names, a setting that
    starts to cover another grant, a gate that reads an unlisted parameter, or a grant that
    skipAllRoleAssignments does not skip fails here."""
    found = _found_grants(deployed)
    _check_pins(found)
    assert _settings() <= {name for grants in found.values() for _, names in grants for name in names}, (
        "Each listed and renamed setting skips a grant."
    )
    for template, document in deployed.items():
        declared = set(_skip_settings(set(document.get("parameters") or {})))
        allowed = {name for _, names in PINNED_GRANTS.get(template, ()) for name in names}
        assert declared <= allowed, f"{template} declares {sorted(declared - allowed)}, which skip none of its grants."


_ARM_SCHEMA = "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#"
_STORAGE_GRANT = {"roleDefinitionId": f"[subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '{STORAGE}')]"}
_UNLESS_ALL = f"[not(parameters('{ALL}'))]"


def _document(resources: list, parameters=(ALL, STORAGE_SKIP, "skipFooGrant", "x"), variables=None) -> dict:
    return {"$schema": _ARM_SCHEMA, "parameters": {name: {"type": "bool"} for name in parameters},
            "variables": variables or {}, "resources": resources}


def _grant(condition: str = _UNLESS_ALL, **properties) -> dict:
    return {"type": "Microsoft.Authorization/roleAssignments", "name": "grant", "condition": condition,
            "properties": {**_STORAGE_GRANT, **properties}}


def _module(template: dict, **properties) -> dict:
    return {"type": "Microsoft.Resources/deployments", "name": "child", "properties": {
        "expressionEvaluationOptions": {"scope": "inner"}, "mode": "Incremental", "template": template, **properties,
    }}


def test_a_gate_that_reads_an_unlisted_parameter_fails_the_pin():
    """A parameter that is neither a pinned skip nor an allowlisted flag would otherwise be dropped unseen."""
    template = "templates/deps/schema-registry.bicep"
    pinned = {template: PINNED_GRANTS[template]}
    gate = f"[and(not(parameters('{ALL}')), not(parameters('{STORAGE_SKIP}')), not(parameters('skipFooGrant')))]"
    found = _found_grants({template: _document([_grant(gate)])})
    with pytest.raises(AssertionError, match="NON_SKIP_GATE_PARAMETERS, with the value"):
        _check_pins(found, pinned, {})
    _check_pins(found, pinned, {template: {"skipFooGrant": False}})
    plain = _found_grants({template: _document([_grant(gate.replace(", not(parameters('skipFooGrant'))", ""))])})
    with pytest.raises(AssertionError, match="which gate none of its grants"):
        _check_pins(plain, pinned, {template: {"skipFooGrant": False}})


def test_a_snapshot_parameter_and_an_enabling_value_never_overlap():
    assert _baseline_parameters("t", {"t": {"a": 1}}, {"t": {"b": True}}) == {"a": 1, "b": True}
    with pytest.raises(AssertionError, match="in both TEMPLATE_PARAMETERS and NON_SKIP_GATE_PARAMETERS"):
        _baseline_parameters("t", {"t": {"a": 1}}, {"t": {"a": True}})


@pytest.mark.parametrize("resources,expected", [
    pytest.param([{"type": "Microsoft.Storage/storageAccounts", "name": "sa", "condition": _UNLESS_ALL, "resources": [
        {"type": "providers/roleAssignments", "name": "Microsoft.Authorization/grant", "properties": _STORAGE_GRANT},
    ]}], [(STORAGE, set())], id="child-of-a-resource"),
    pytest.param([{"type": "Microsoft.Storage/storageAccounts/providers/roleAssignments", "condition": _UNLESS_ALL,
                   "name": "sa/Microsoft.Authorization/grant", "properties": _STORAGE_GRANT}],
                 [(STORAGE, {ALL})], id="providers-form"),
    pytest.param([{"type": "Microsoft.Authorization/roleAssignments", "condition": _UNLESS_ALL, "copy": {
        "name": "grants", "count": f"[length(if(parameters('skipWidened'), createArray(), createArray('{STORAGE}')))]",
    }, "name": "grant", "properties": _STORAGE_GRANT}], [(STORAGE, {ALL, "skipWidened"})], id="loop-count"),
    pytest.param([_grant("[[parameters('skipFake')]")], [(STORAGE, set())], id="escaped-literal"),
])
def test_the_grant_walk_reads_each_form_that_arm_holds(resources, expected):
    """ARM can hold a grant as a child of another resource, in the providers form that Bicep keeps for a type
    with a /providers/ segment, or in a loop whose count reads a setting, as Bicep writes
    [for role in (skipWidened ? [] : [...]): if (!skipAllRoleAssignments)]. Each one is a grant with the settings
    that its condition and count read. A parent's condition does not reach its child, since ARM deploys the child
    anyway. A string that starts with [[ is a literal, not an expression."""
    document = {"$schema": _ARM_SCHEMA, "parameters": {ALL: {"type": "bool"}, "skipWidened": {"type": "bool"}},
                "resources": resources}
    assert arm_grants.grants(document) == expected


@pytest.mark.parametrize("document,message", [
    pytest.param(_document([_grant("[not(variables(parameters('x')))]")]), "dynamic variables", id="dynamic-variables"),
    pytest.param(_document([_grant("[not(parameters(concat('skip', 'All')))]")]), "dynamic parameters",
                 id="dynamic-parameters"),
    pytest.param(_document([_grant("[reference('settings').skip]")]), r"reference\(\) is not modeled",
                 id="reference-in-a-gate"),
    pytest.param(_document([_grant(roleDefinitionId="[reference('settings').role]")]), r"reference\(\) is not modeled",
                 id="reference-in-the-role"),
    pytest.param(_document([_module({"resources": [_grant()]}, expressionEvaluationOptions={"scope": "outer"})]),
                 "in its parent's scope", id="outer-scope"),
    pytest.param(_document([{"type": "Microsoft.Resources/deployments", "name": "child",
                             "properties": {"templateLink": {"uri": "https://example.com/template.json"}}}]),
                 "linked template", id="linked-template"),
    pytest.param(_document([{"type": "Microsoft.Resources/deployments", "name": "child",
                             "properties": {"expressionEvaluationOptions": {"scope": "inner"}}}]),
                 "inline template", id="no-template"),
    pytest.param(_document([{**_grant(), "type": "[variables('kind')]"}],
                           variables={"kind": "Microsoft.Authorization/roleAssignments"}),
                 "must be literal", id="dynamic-type"),
    pytest.param(_document([_grant("[not(variables('missing'))]")]), "names no variable", id="unknown-variable"),
    pytest.param(_document([_module(
        {"parameters": {"skip": {"type": "bool"}}, "resources": [_grant("[not(parameters('skip'))]")]},
        parameters={"skip": {"reference": {"keyVault": {"id": "vault"}, "secretName": "skip"}}},
    )]), "Key Vault reference", id="key-vault-reference"),
    pytest.param(_document([_grant("[not(lambdaVariables('x'))]")]), r"lambdaVariables\(\) is not modeled",
                 id="lambda"),
    pytest.param(_document([{"type": "Microsoft.Storage/storageAccounts", "name": "sa", "copy": {"name": "accounts",
                             "count": "[if(parameters('x'), 0, 2)]"}, "resources": [
        {"type": "providers/roleAssignments", "name": "Microsoft.Authorization/grant", "properties": _STORAGE_GRANT},
    ]}]), "cannot hold child resources", id="loop-with-children"),
    pytest.param({**_document([_grant(roleDefinitionId="[subscriptionResourceId("
                                      "'Microsoft.Authorization/roleDefinitions', parameters('role'))]")]),
                  "parameters": {ALL: {"type": "bool"}, "role": {"type": "string", "defaultValue": STORAGE}}},
                 r"reads the parameters \['role'\]", id="role-from-a-parameter"),
    pytest.param(_document([_module({"parameters": {"role": {"type": "string"}}, "resources": [_grant(
        roleDefinitionId="[subscriptionResourceId('Microsoft.Authorization/roleDefinitions', parameters('role'))]",
    )]}, parameters={"role": {"value": "[parameters('x')]"}})]), r"reads the parameters \['x'\]",
                 id="role-passed-to-a-module"),
    pytest.param(_document([_module({"resources": [_grant()]}, copy=[
        {"name": "parameters", "count": 1, "input": {}},
    ])]), "property loop in a module's properties", id="module-property-loop"),
])
def test_a_form_the_reader_does_not_model_fails_closed(document, message):
    with pytest.raises(AssertionError, match=message):
        arm_grants.grants(document)


def _functions(**members: tuple[tuple[str, ...], str]) -> list:
    return [{"namespace": "__bicep", "members": {
        name: {"parameters": [{"name": item, "type": "bool"} for item in parameters],
               "output": {"type": "bool", "value": body}}
        for name, (parameters, body) in members.items()
    }}]


@pytest.mark.parametrize("members,condition,expected", [
    pytest.param({"f": (("a",), "[not(parameters('a'))]")}, "[__bicep.f(__bicep.f(parameters('x')))]", {"x"},
                 id="nested-call"),
    pytest.param({"f": (("a",), "[__bicep.g(parameters('a'))]"), "g": (("a",), "[not(parameters('a'))]")},
                 "[__bicep.f(__bicep.f(parameters('x')))]", {"x"}, id="nested-call-through-a-helper"),
    pytest.param({"relay": (("a",), "[parameters('a')]"), "outer": (("a",), "[__bicep.relay(parameters('a'))]"),
                  "entry": (("a",), "[__bicep.outer(__bicep.relay(parameters('a')))]")},
                 "[and(not(parameters('x')), __bicep.entry(parameters('y')))]", {"x", "y"}, id="three-forwarding"),
])
def test_a_user_defined_function_is_read_through_nesting_and_forwarding(members, condition, expected):
    """An argument is read in the scope of its call, so the same function nested in its own argument, or the
    same helper reached again through another function, reads every parameter that its argument reads."""
    document = {**_document([_grant(condition)], parameters=(ALL, "x", "y")), "functions": _functions(**members)}
    assert arm_grants.grants(document) == [(STORAGE, set(expected))]


@pytest.mark.parametrize("document,message", [
    pytest.param({**_document([_grant("[__bicep.f(parameters('x'))]")]), "functions": _functions(
        f=(("a",), "[or(parameters('a'), __bicep.f(parameters('a')))]"),
    )}, r"__bicep\.f\(\) calls itself through __bicep\.f -> __bicep\.f\.", id="direct"),
    pytest.param({**_document([_grant("[__bicep.f(parameters('x'))]")]), "functions": _functions(
        f=(("a",), "[__bicep.g(parameters('a'))]"), g=(("a",), "[or(parameters('a'), __bicep.f(parameters('a')))]"),
    )}, r"__bicep\.f\(\) calls itself through __bicep\.f -> __bicep\.g -> __bicep\.f\.", id="mutual"),
    pytest.param({**_document([_grant("[__bicep.f(parameters('x'), parameters('y'), parameters('z'))]")],
                              parameters=(ALL, "x", "y", "z")), "functions": _functions(
        f=(("a", "b", "c"), "[or(parameters('a'), __bicep.f(parameters('b'), parameters('c'), parameters('a')))]"),
    )}, r"__bicep\.f\(\) calls itself", id="rotation"),
    pytest.param(_document([_grant("[not(variables('a'))]")],
                           variables={"a": "[variables('b')]", "b": "[variables('a')]"}),
                 "The variable 'a' refers to itself", id="variables"),
])
def test_a_value_that_refers_to_itself_fails_closed(document, message):
    """Bicep refuses a function that calls itself and ARM refuses a variable that does, so the reader names the
    cycle rather than read the parameters it found before the cycle as all that the gate reads."""
    with pytest.raises(AssertionError, match=message):
        arm_grants.grants(document)


_PRINCIPAL = "00000000-0000-0000-0000-0000000000aa"


def _bicep_grant(role: str, condition: str = "!skipAllRoleAssignments", name: str = "grant",
                 symbol: str = "grant", kind: str = "Microsoft.Authorization/roleAssignments", prefix: str = "") -> str:
    gate = f" if ({condition})" if condition else ""
    return (
        f"{prefix}resource {symbol} '{kind}@2022-04-01' ={gate} {{\n"
        f"  name: guid('{name}')\n"
        "  properties: {\n"
        f"    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '{role}')\n"
        f"    principalId: '{_PRINCIPAL}'\n"
        "  }\n"
        "}\n"
    )


_FLAGS = "param skipAllRoleAssignments bool = false\nparam skipNarrow bool = false\n"
GRANT_FORMS = {
    "variable-loop.bicep": _FLAGS + (
        "var recipients = [for i in range(0, skipNarrow ? 0 : 2): 'recipient-${i}']\n"
        "resource grant 'Microsoft.Authorization/roleAssignments@2022-04-01' = [for recipient in recipients: "
        "if (!skipAllRoleAssignments) {\n"
        "  name: guid(recipient)\n"
        "  properties: {\n"
        f"    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', '{STORAGE}')\n"
        f"    principalId: '{_PRINCIPAL}'\n"
        "  }\n"
        "}]\n"
    ),
    "role-from-a-variable-loop.bicep": _FLAGS + (
        f"var roleList = [for i in range(0, 1): '{READER}']\n"
        "resource grant 'Microsoft.Authorization/roleAssignments@2022-04-01' = if (!skipAllRoleAssignments) {\n"
        "  name: guid('reader')\n"
        "  properties: {\n"
        "    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleList[0])\n"
        f"    principalId: '{_PRINCIPAL}'\n"
        "  }\n"
        "}\n"
    ),
    "function.bicep": _FLAGS + (
        "func deployIt(skipAll bool, narrow bool) bool => !skipAll && !narrow\n"
        f"func roleGuid() string => '{SECRETS_USER}'\n"
        "resource grant 'Microsoft.Authorization/roleAssignments@2022-04-01' = "
        "if (deployIt(skipAllRoleAssignments, skipNarrow)) {\n"
        "  name: guid('user')\n"
        "  properties: {\n"
        "    roleDefinitionId: subscriptionResourceId('Microsoft.Authorization/roleDefinitions', roleGuid())\n"
        f"    principalId: '{_PRINCIPAL}'\n"
        "  }\n"
        "}\n"
    ),
    "forwarding-functions.bicep": _FLAGS + "param flag bool = true\n" + (
        "func relay(a bool) bool => a\n"
        "func outer(a bool) bool => relay(a)\n"
        "func entry(a bool) bool => outer(relay(a))\n"
    ) + _bicep_grant(STORAGE, "!skipAllRoleAssignments && !skipNarrow && entry(flag)"),
    "object-variable.bicep": (
        "param skipAllRoleAssignments bool = false\nparam skipA bool = false\nparam skipB bool = false\n"
        "var flags = {\n  a: skipA\n  b: skipB\n}\n"
        + _bicep_grant(STORAGE, "!skipAllRoleAssignments && !flags.a")
    ),
    "conditional-module.bicep": _FLAGS + (
        "param principalId string = ''\n"
        "module child 'modules/child-grant.bicep' = {\n"
        "  name: 'child'\n"
        "  params: {\n"
        "    skipAllRoleAssignments: skipAllRoleAssignments\n"
        "    skipNarrow: !empty(principalId) ? skipNarrow : fail('A principal is required.')\n"
        "  }\n"
        "}\n"
    ),
    "modules/child-grant.bicep": "param skipAllRoleAssignments bool\nparam skipNarrow bool\n" + _bicep_grant(
        STORAGE, "!skipAllRoleAssignments && !skipNarrow",
    ),
    "existing.bicep": (
        "resource assignment 'Microsoft.Authorization/roleAssignments@2022-04-01' existing = {\n  name: 'existing'\n}\n"
        "output id string = assignment.id\n"
    ),
    "off-by-default.bicep": "param skipAllRoleAssignments bool = false\nparam enableReaderGrant bool = false\n"
                            + _bicep_grant(READER, "enableReaderGrant && !skipAllRoleAssignments"),
}


@pytest.fixture(scope="module")
def grant_forms(tmp_path_factory) -> tuple[Path, dict[str, dict]]:
    """Each Bicep form in GRANT_FORMS, written to one folder and compiled in one Bicep run."""
    root = tmp_path_factory.mktemp("grant-forms")
    for name, source in GRANT_FORMS.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(source, encoding="utf-8")
    return root, arm_grants.compile_tree(root, tmp_path_factory.mktemp("grant-forms-compiled"), shutil.which("az"))


@pytest.mark.parametrize("name,expected", [
    ("variable-loop.bicep", [(STORAGE, (ALL, "skipNarrow"))]),
    ("role-from-a-variable-loop.bicep", [(READER, (ALL,))]),
    ("function.bicep", [(SECRETS_USER, (ALL, "skipNarrow"))]),
    ("forwarding-functions.bicep", [(STORAGE, (ALL, "flag", "skipNarrow"))]),
    ("object-variable.bicep", [(STORAGE, (ALL, "skipA"))]),
    ("conditional-module.bicep", [(STORAGE, (ALL, "principalId", "skipNarrow"))]),
    ("modules/child-grant.bicep", [(STORAGE, (ALL, "skipNarrow"))]),
    ("existing.bicep", []),
    ("off-by-default.bicep", [(READER, (ALL, "enableReaderGrant"))]),
])
def test_each_compiled_bicep_form_is_read_with_every_setting_it_reads(grant_forms, name, expected):
    """A loop over a variable built by a loop, a role ID from such a variable, a user defined function, one field
    of an object variable, and a module value chosen by a condition are each read through to the parameters
    they read, and a reference to an existing assignment is not a grant."""
    found = sorted((role, tuple(sorted(names))) for role, names in arm_grants.grants(grant_forms[1][name]))
    assert found == sorted((role, tuple(sorted(names))) for role, names in expected)


def test_a_grant_off_by_default_is_seen_only_with_its_enabling_value(grant_forms):
    root, compiled = grant_forms
    template = "off-by-default.bicep"
    enabling = {template: {"enableReaderGrant": True}}
    _check_pins(_found_grants({template: compiled[template]}), {template: ((READER, (ALL,)),)}, enabling)
    parameters = _baseline_parameters(template, {template: {}}, enabling)
    _assert_baseline(_roles(root, "off-by-default-enabled", template, parameters))
    with pytest.raises(AssertionError, match="baseline snapshot holds no grant"):
        _assert_baseline(_roles(root, "off-by-default", template, {}))


def _assert_no_orphan_grants(workspace: Path, compiled: dict[str, dict]) -> None:
    """Every compiled file that holds a grant is deployed by a Manifest or is a module inlined in a deployed
    template, and no two such modules compile alike, so an unused copy cannot pass for the one in use."""
    deployed = _run_templates(workspace)
    holders = {path for path, document in compiled.items() if arm_grants.grants(document)}
    inline = set().union(*(arm_grants.inline_templates(compiled[path]) for path in deployed if path in compiled))
    modules = sorted(holders - deployed)
    orphans = [path for path in modules if arm_grants.canonical(compiled[path]) not in inline]
    assert not orphans, f"No Manifest deploys these files that hold a grant: {orphans}"
    forms: dict[str, list[str]] = {}
    for path in modules:
        forms.setdefault(arm_grants.canonical(compiled[path]), []).append(path)
    copies = [paths for paths in forms.values() if len(paths) > 1]
    assert not copies, f"These files compile to the same module that holds a grant, so one is an unused copy: {copies}"
    assert holders, "No workspace file declares a role assignment, so the scan read nothing."


def test_no_workspace_file_holds_a_grant_that_no_manifest_deploys(workspace, compiled_workspace):
    """A grant in a file that no Manifest deploys would escape the pinned map until a Manifest picks it up."""
    _assert_no_orphan_grants(workspace, compiled_workspace)


def _arm_grant_file(resources: list) -> str:
    return json.dumps({"$schema": _ARM_SCHEMA, "contentVersion": "1.0.0.0", "resources": resources})


_JSON_GRANT = {"name": "d", "apiVersion": "2022-04-01", "properties": {**_STORAGE_GRANT, "principalId": _PRINCIPAL}}


@pytest.mark.parametrize("name,text", [
    ("lowercase.bicep", _bicep_grant(STORAGE, "", "b", kind="microsoft.authorization/roleassignments")),
    ("providers.bicep", _bicep_grant(STORAGE, "", "c", kind="Microsoft.Storage/storageAccounts/providers/roleAssignments")
     .replace("name: guid('c')", "name: 'sa/Microsoft.Authorization/${guid('c')}'")),
    ("after-a-comment.bicep", _bicep_grant(STORAGE, "", "e", prefix="/* role grant */ ")),
    ("lowercase.json", _arm_grant_file([{**_JSON_GRANT, "type": "microsoft.authorization/roleassignments"}])),
    ("providers.json", _arm_grant_file([{"type": "Microsoft.Storage/storageAccounts", "name": "sa",
                                         "apiVersion": "2023-05-01", "resources": [
                                             {**_JSON_GRANT, "type": "providers/roleAssignments"}]}])),
])
def test_the_orphan_scan_finds_a_grant_in_any_case_or_form(tmp_path, name, text):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "known.bicep").write_text(_bicep_grant(STORAGE, "", "a"), encoding="utf-8")
    (workspace / name).write_text(text, encoding="utf-8")
    compiled = arm_grants.compile_tree(workspace, tmp_path / "compiled", shutil.which("az"))
    with pytest.raises(AssertionError) as raised:
        _assert_no_orphan_grants(workspace, compiled)
    assert f"hold a grant: {sorted([name, 'known.bicep'])}" in str(raised.value)


_MANIFEST = {"apiVersion": "siteops/v1", "kind": "Manifest", "name": "main", "selector": "environment=dev",
             "steps": [{"name": "main", "template": "templates/main.bicep", "scope": "resourceGroup"}]}
_USE_ROLES = "module roles 'roles.bicep' = {\n  name: 'roles'\n}\n"


@pytest.mark.parametrize("main,extra,message", [
    pytest.param(_USE_ROLES, {}, None, id="module-in-use"),
    pytest.param("/*\n" + _USE_ROLES + "*/\noutput unused string = 'none'\n", {}, "hold a grant: ['templates/roles.bicep']",
                 id="module-only-in-a-comment"),
    pytest.param(_USE_ROLES, {"templates/roles-copy.bicep": _bicep_grant(STORAGE, "", "r")},
                 "one is an unused copy: [['templates/roles-copy.bicep', 'templates/roles.bicep']]", id="unused-copy"),
])
def test_a_module_counts_as_deployed_only_when_its_compiled_form_is(tmp_path, main, extra, message):
    """Reachability reads compiled ARM, so a module line in a comment reaches nothing, and an identical copy of a
    module in use is still found."""
    workspace = tmp_path / "workspace"
    for relative, source in {"manifests/main.yaml": yaml.safe_dump(_MANIFEST), "templates/main.bicep": main,
                             "templates/roles.bicep": _bicep_grant(STORAGE, "", "r"), **extra}.items():
        (workspace / relative).parent.mkdir(parents=True, exist_ok=True)
        (workspace / relative).write_text(source, encoding="utf-8")
    compiled = arm_grants.compile_tree(workspace, tmp_path / "compiled", shutil.which("az"))
    if message is None:
        _assert_no_orphan_grants(workspace, compiled)
        return
    with pytest.raises(AssertionError) as raised:
        _assert_no_orphan_grants(workspace, compiled)
    assert message in str(raised.value)


def _setup_section() -> str:
    text = (WORKSPACE_PATH.parents[1] / "docs" / "ci-cd-setup.md").read_text(encoding="utf-8")
    start = text.index("\n## Azure roles\n")
    return text[start:text.index("\n## ", start + 1)]


def test_the_setup_guide_lists_exactly_the_roles_the_content_assigns(templates):
    """The guide's table names the roles that the core templates and the OPC UA sample assign with no skip
    set, the sample's row by the sample, and for each the settings that the pinned map says leave it to the
    operator. Both role lists of its example condition name the core roles."""
    core = {
        role for template in ("templates/deps/schema-registry.bicep", "templates/deps/schema-registry-role.bicep",
                              "templates/secretsync/enable-secretsync.bicep")
        for role in _roles(templates, f"guide-{Path(template).stem}", template, _baseline_parameters(template))
    }
    sample_template = "samples/opc-ua-solution/template.bicep"
    sample = set(_roles(templates, "guide-sample", sample_template, _baseline_parameters(sample_template)))
    section = _setup_section()
    rows = re.findall(r"^\| [^|]+ \| `([0-9a-f-]{36})` \| ([^|]+) \| ([^|]+) \|$", section, re.MULTILINE)
    assert {role for role, _, _ in rows} == core | sample
    assert {role for role, writer, _ in rows if writer.startswith("The OPC UA solution sample")} == sample
    assert core == {STORAGE, ADMINISTRATOR, SECRETS_USER, READER} and sample == {DATA_SENDER}
    # The global setting covers every row and the earlier vault name has its own section, so each row names
    # the settings that leave only its own grants.
    expected = {}
    for grants in PINNED_GRANTS.values():
        for role, names in grants:
            expected.setdefault(role, set()).update(
                (name, "false" if SKIP_VALUES.get(name, True) is False else "true")
                for name in names if name not in {ALL, OLD_VAULT_SKIP}
            )
    assert {role: set(re.findall(r"`(\w+): (true|false)`", setting)) for role, _, setting in rows} == expected
    conditions = re.findall(r"GuidEquals \{([^}]*)\}", section)
    assert len(conditions) == 2
    assert all({item.strip() for item in condition.split(",")} == core for condition in conditions)


def _pinned_steps(manifests) -> dict[str, set[str]]:
    """For each step that deploys a pinned template, the settings other than skipAllRoleAssignments and the
    earlier vault name that skip its grants."""
    steps: dict[str, set[str]] = {}
    templates: dict[str, str] = {}
    for manifest in manifests:
        for step in manifest.steps:
            template = Path(getattr(step, "template", None) or "").as_posix()
            if template in PINNED_GRANTS:
                assert templates.setdefault(step.name, template) == template, (step.name, template)
                steps.setdefault(step.name, set()).update(
                    name for _, names in PINNED_GRANTS[template] for name in names if name not in {ALL, OLD_VAULT_SKIP}
                )
    return steps


# Each guide that maps a failing step to the settings that skip its grants: the file, its table's header row,
# and the Manifests whose steps it lists, or None for every Manifest.
STEP_TABLES = (
    ("docs/troubleshooting.md", "| Failing step | Role it writes | Setting |", None),
    ("plugins/siteops/skills/troubleshoot-siteops/references/errors.md", "| Failing step | Skip |", None),
    ("plugins/siteops/skills/deploy-aio/SKILL.md", "| Step | Grant | Settings that skip it |",
     ("manifests/aio-install/manifest.yaml", "manifests/secretsync/manifest.yaml")),
)


@pytest.mark.parametrize("document,header,listed", STEP_TABLES, ids=[Path(item[0]).parent.name for item in STEP_TABLES])
def test_each_step_table_names_the_settings_pinned_for_its_grants(workspace, document, header, listed):
    """A table that maps a step to its skip names exactly the pinned settings for each step that deploys a grant,
    so a new grant or skip without its row fails here."""
    manifests = _manifests(workspace)
    steps = _pinned_steps(manifest for path, manifest in manifests.items() if listed is None or path in listed)
    text = (WORKSPACE_PATH.parents[1] / document).read_text(encoding="utf-8")
    assert text.count(f"\n{header}\n") == 1, header
    lines = text.split(f"\n{header}\n", 1)[1].splitlines()[1:]
    rows = {}
    for line in itertools.takewhile(lambda line: line.startswith("| "), lines):
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        rows[cells[0].strip("`")] = cells[-1]
    if listed is None:
        expected = {step: {(name, str(SKIP_VALUES.get(name, True)).lower()) for name in names}
                    for step, names in steps.items()}
        assert {step: set(re.findall(r"`(\w+): (true|false)`", cell)) for step, cell in rows.items()} == expected
    else:
        expected = {step: {*names, ALL} for step, names in steps.items()}
        assert {step: set(re.findall(r"`(\w+)`", cell)) for step, cell in rows.items()} == expected


def _role_inputs(contract, paths: set[str]) -> dict:
    """The inputs of a contract that set a role assignment skip, by name or by the Site path they write."""
    return {
        field.name: field for field in contract.fields
        if "RoleAssignment" in field.name or any("RoleAssignment" in part for part in field.site_path or ())
        or ".".join(field.site_path or ()) in paths
    }


def _assert_guided_manifests_ask_for_their_skips(workspace: Path) -> None:
    """Each Manifest under manifests/ that deploys a grant has a typed input contract, at the sidecar path the
    engine reads, that asks for skipAllRoleAssignments and each setting that skips one of its grants. Any other
    contract asks for no skip that its Manifest does not deploy. Each such input is an optional boolean without a
    default, written to the Site parameter of its name. A partial, whose file name starts with _, is checked as
    part of each Manifest that includes it."""
    interface = read_content_interface(local_interface_path(WORKSPACE_PATH))
    paths = {*interface.listed_paths, *(item.path for item in interface.renamed)}
    asked = False
    for path, manifest in _manifests(workspace).items():
        if Path(path).name.startswith("_"):
            continue
        steps = _pinned_steps([manifest])
        expected = {ALL, *(name for names in steps.values() for name in names)} if steps else set()
        contract = load_contract(workspace / path)
        if path.startswith("manifests/") and expected:
            assert contract is not None, (
                f"{path} deploys grants, so it needs a typed input contract at "
                f"{contract_path(workspace / path).relative_to(workspace).as_posix()}."
            )
        if contract is None:
            continue
        fields = _role_inputs(contract, paths)
        if path.startswith("manifests/"):
            assert set(fields) == expected, (path, sorted(fields), sorted(expected))
        else:
            assert set(fields) <= expected, (path, sorted(set(fields) - expected))
        for name, field in fields.items():
            assert (field.type, field.site_path, field.required, field.has_default) == (
                "boolean", ("parameters", name), False, False,
            ), (path, name)
        asked = asked or bool(fields)
    assert asked, "No guided Manifest asks for a role assignment skip, so the check read nothing."


def test_each_guided_manifest_asks_for_the_settings_that_skip_its_grants(workspace):
    _assert_guided_manifests_ask_for_their_skips(workspace)


_SITE_INPUTS = [
    {"name": "siteName", "type": "string", "description": "Site.", "sitePath": "name"},
    {"name": "subscription", "type": "string", "description": "Subscription.", "sitePath": "subscription"},
    {"name": "resourceGroup", "type": "string", "description": "Resource group.", "sitePath": "resourceGroup"},
    {"name": "location", "type": "string", "description": "Region.", "sitePath": "location"},
]


def _skip_input(name: str, **fields) -> dict:
    return {"name": name, "type": "boolean", "required": False, "description": "Skip.",
            "sitePath": f"parameters.{name}", **fields}


def _guided(tmp_path: Path, manifests: dict[str, str], contracts: dict[str, list]) -> Path:
    """A workspace with the storage grant's template, Manifests that deploy the given templates, and contracts."""
    workspace = tmp_path / "workspace"
    template = workspace / "templates" / "deps" / "schema-registry.bicep"
    template.parent.mkdir(parents=True)
    shutil.copy(WORKSPACE_PATH / "templates" / "deps" / "schema-registry.bicep", template)
    (workspace / "templates" / "plain.bicep").write_text("output none string = ''\n", encoding="utf-8")
    for relative, deployed_template in manifests.items():
        (workspace / relative).parent.mkdir(parents=True, exist_ok=True)
        (workspace / relative).write_text(yaml.safe_dump({
            "apiVersion": "siteops/v1", "kind": "Manifest", "name": Path(relative).stem.strip("_"),
            "selector": "environment=dev",
            "steps": [{"name": "schema-registry", "template": deployed_template, "scope": "resourceGroup"}],
        }), encoding="utf-8")
    for relative, inputs in contracts.items():
        (workspace / relative).write_text(yaml.safe_dump({
            "apiVersion": "siteops.inputs/v1", "kind": "SiteInputContract", "inputs": [*_SITE_INPUTS, *inputs],
        }), encoding="utf-8")
    return workspace


STORAGE_TEMPLATE = "templates/deps/schema-registry.bicep"
COMPLETE = [_skip_input(ALL), _skip_input(STORAGE_SKIP)]


@pytest.mark.parametrize("manifests,contracts,message", [
    pytest.param({"manifests/new/manifest.yaml": STORAGE_TEMPLATE}, {}, "needs a typed input contract at "
                 "manifests/new/inputs.yaml", id="no-contract"),
    pytest.param({"manifests/custom.yaml": STORAGE_TEMPLATE}, {"manifests/custom.inputs.yaml": COMPLETE}, None,
                 id="flat-manifest-complete"),
    pytest.param({"manifests/custom.yaml": STORAGE_TEMPLATE}, {"manifests/custom.inputs.yaml": COMPLETE[:1]},
                 "manifests/custom.yaml", id="flat-manifest-missing-a-skip"),
    pytest.param({"manifests/custom.yaml": STORAGE_TEMPLATE}, {}, "manifests/custom.inputs.yaml",
                 id="flat-manifest-no-contract"),
    pytest.param({"manifests/custom.yml": STORAGE_TEMPLATE}, {}, "manifests/custom.inputs.yaml",
                 id="yml-manifest-no-contract"),
    pytest.param({"manifests/_partials/_custom.yaml": STORAGE_TEMPLATE, "manifests/other/manifest.yaml":
                  "templates/plain.bicep"}, {"manifests/other/inputs.yaml": []}, "read nothing",
                 id="partial-needs-no-contract"),
    pytest.param({"manifests/plain/manifest.yaml": "templates/plain.bicep"},
                 {"manifests/plain/inputs.yaml": [_skip_input(STORAGE_SKIP)]}, "manifests/plain/manifest.yaml",
                 id="stale-skip"),
    pytest.param({"manifests/new/manifest.yaml": STORAGE_TEMPLATE},
                 {"manifests/new/inputs.yaml": [_skip_input(ALL), _skip_input(STORAGE_SKIP, default=False)]},
                 STORAGE_SKIP, id="skip-with-a-default"),
    pytest.param({"manifests/new/manifest.yaml": STORAGE_TEMPLATE},
                 {"manifests/new/inputs.yaml": [_skip_input(ALL, required=True), _skip_input(STORAGE_SKIP)]},
                 ALL, id="required-skip"),
    pytest.param({"manifests/new/manifest.yaml": STORAGE_TEMPLATE}, {"manifests/new/inputs.yaml": [
        _skip_input(ALL), {**_skip_input(STORAGE_SKIP), "name": "storageSkip"},
    ]}, "storageSkip", id="misnamed-skip"),
])
def test_the_typed_input_check_reads_each_contract_the_engine_reads(tmp_path, manifests, contracts, message):
    """The check finds each contract where the engine does, through contract_path, so a missing contract fails
    rather than being skipped, and it holds each skip input to its exact shape."""
    workspace = _guided(tmp_path, manifests, contracts)
    if message is None:
        _assert_guided_manifests_ask_for_their_skips(workspace)
        return
    with pytest.raises(AssertionError) as raised:
        _assert_guided_manifests_ask_for_their_skips(workspace)
    assert message in str(raised.value)


def _site(**fields) -> dict:
    return {
        "apiVersion": "siteops/v1", "kind": "Site", "name": "plant", "subscription": SUBSCRIPTION,
        "resourceGroup": "rg-existing", "location": "eastus",
        "properties": {"aioRelease": "2609", "deployOptions": {
            "enableGlobalSite": False, "enableEdgeSite": False, "enableSecretSync": False, "enableCertManager": True,
        }},
        **fields,
    }


@pytest.mark.parametrize("skip", SKIPS)
def test_a_configured_skip_needs_the_feature(workspace, tmp_path, skip):
    for features, codes in (([], ["content.site-feature-undeclared"]), ([FEATURE], [])):
        project = _project(tmp_path / str(bool(features)), _site(
            parameters={"clusterName": "existing-arc", skip: True},
            **({"requiredFeatures": features} if features else {}),
        ))
        result = Orchestrator(workspace, site_config_root=project).validate(
            workspace / "manifests" / "aio-install" / "manifest.yaml", "name=plant",
        )
        assert [diagnostic.code for diagnostic in result.diagnostics] == codes


def test_the_earlier_vault_skip_keeps_working_without_the_feature(workspace, tmp_path, caplog):
    project = _project(tmp_path, _site(parameters={"clusterName": "existing-arc", "skipRoleAssignments": True}))
    orchestrator = Orchestrator(workspace, site_config_root=project)
    result = orchestrator.validate(workspace / "manifests" / "aio-install" / "manifest.yaml", "name=plant")
    assert result.diagnostics == ()
    admitted = orchestrator.admitted_site(orchestrator.load_site("plant"))
    assert admitted.parameters == {"clusterName": "existing-arc", "skipSecretSyncKeyVaultRoleAssignments": True}
    assert "sites/plant.yaml sets parameters.skipRoleAssignments, renamed parameters.skipSecretSyncKeyVaultRoleAssignments." in (
        caplog.text
    )


def test_the_migration_guide_says_when_the_renamed_vault_skip_needs_the_feature(workspace, tmp_path):
    """Renaming a false override of a parent's skipRoleAssignments: true changes what content without the new name
    reads, so the Site needs the feature then too. The migration row and entry say so, and quote the refusal."""
    guide = (WORKSPACE_PATH.parents[1] / "docs" / "migrating.md").read_text(encoding="utf-8")
    (row,) = [" ".join(line.split()) for line in guide.splitlines() if line.startswith("| Set `skipRoleAssignments` |")]
    entry = " ".join(guide.split("\n### Key Vault role skip\n", 1)[1].split("\n### ", 1)[0].split())
    phrase = "overrides a different value that another of the Site's files sets under the old name"
    assert phrase in row and phrase in entry
    lookup = guide.split("## If you see this message", 1)[1].split("\n## ", 1)[0]
    (lookup_row,) = [line for line in lookup.splitlines() if "(#key-vault-role-skip)" in line]
    for case, (parent, child, features, codes) in {
        "override": ({OLD_VAULT_SKIP: True}, {VAULT_SKIP: False}, [], ["content.site-feature-undeclared"]),
        "override-with-feature": ({OLD_VAULT_SKIP: True}, {VAULT_SKIP: False}, [FEATURE], []),
        "same-value": ({OLD_VAULT_SKIP: True}, {VAULT_SKIP: True}, [], []),
        "new-name-alone": ({}, {VAULT_SKIP: False}, [], []),
    }.items():
        project = _project(tmp_path / case, _site(
            name="plant-a", inherits="fleet.yaml", parameters={"clusterName": "existing-arc", **child},
            **({"requiredFeatures": features} if features else {}),
        ), fleet={"parameters": parent})
        result = Orchestrator(workspace, site_config_root=project).validate(
            workspace / "manifests" / "aio-install" / "manifest.yaml", "name=plant-a",
        )
        assert [diagnostic.code for diagnostic in result.diagnostics] == codes, case
        if codes:
            (diagnostic,) = result.diagnostics
            assert diagnostic.private_detail in guide, "The entry quotes the refusal as the command prints it."
            assert "`which overrides parameters.skipRoleAssignments`" in lookup_row
            assert "which overrides parameters.skipRoleAssignments" in diagnostic.private_detail


def _planned_skips(workspace, tmp_path, monkeypatch, manifest: str, parameters: dict, *, secret_sync=False,
                   features=(FEATURE,)) -> dict:
    """Plan a manifest for a workspace Site with the given parameters, and return each step's skip values."""
    session = _session(tmp_path)
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: session)
    monkeypatch.setattr(subprocess, "Popen", MagicMock(side_effect=AssertionError("No real tools")))
    orchestrator = Orchestrator(workspace)
    base = orchestrator.load_site("munich-dev")
    properties = {**base.properties, "deployOptions": {**base.properties["deployOptions"],
                                                       "enableSecretSync": secret_sync}}
    site = dataclasses.replace(base, parameters={**base.parameters, **parameters}, properties=properties,
                               required_features=features, _layers=())
    path = workspace / manifest
    # The OPC UA sample's kubectl step needs a real tool, and reads no skip.
    selected = Manifest.from_file(path, workspace_root=workspace)
    selected.steps[:] = [step for step in selected.steps if isinstance(step, DeploymentStep)]
    result = orchestrator.build_plan(path, sites=[site], intent=PlanIntent.EXECUTABLE, manifest=selected)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    found = {}
    for operation in result.plan.targets[0].operations:
        if operation.disposition is not PlanDisposition.EXECUTE or not isinstance(
            operation.details, DeploymentOperation,
        ):
            continue
        values = {
            entry.key.value: resolve_plan_value(entry.value, {}) for entry in operation.details.parameters.entries
            if isinstance(entry.key, LiteralValue) and entry.key.value.startswith("skip")
        }
        if values:
            found[operation.identity.step] = values
    return found


@pytest.mark.parametrize("manifest,parameters,secret_sync,features,expected", [
    pytest.param("manifests/aio-install/manifest.yaml",
                 {"skipAllRoleAssignments": True, "skipSchemaRegistryStorageRoleAssignments": True,
                  "skipSecretSyncKeyVaultRoleAssignments": True}, True, (FEATURE,),
                 {"schema-registry": {"skipAllRoleAssignments": True, "skipSchemaRegistryStorageRoleAssignments": True},
                  "schema-registry-role": {"skipAllRoleAssignments": True},
                  "secretsync": {"skipAllRoleAssignments": True, "skipSecretSyncKeyVaultRoleAssignments": True}},
                 id="install with Secret Sync"),
    pytest.param("manifests/aio-install/manifest.yaml", {"skipAioSchemaRegistryRoleAssignments": True}, False,
                 (FEATURE,), {"schema-registry-role": {"skipAioSchemaRegistryRoleAssignments": True}},
                 id="install, registry skip"),
    pytest.param("manifests/secretsync/manifest.yaml", {"skipAllRoleAssignments": True}, True, (FEATURE,),
                 {"secretsync": {"skipAllRoleAssignments": True}}, id="secretsync, global skip"),
    pytest.param("manifests/secretsync/manifest.yaml", {"skipRoleAssignments": True}, True, (),
                 {"secretsync": {"skipSecretSyncKeyVaultRoleAssignments": True}}, id="secretsync, earlier name"),
    pytest.param("manifests/secretsync/manifest.yaml", {"skipRoleAssignments": None}, True, (),
                 {"secretsync": {"skipSecretSyncKeyVaultRoleAssignments": None}}, id="secretsync, earlier name null"),
    pytest.param("samples/opc-ua-solution/manifest.yaml", {"skipAllRoleAssignments": True}, False, (FEATURE,),
                 {"opc-ua-solution": {"skipAllRoleAssignments": True}}, id="OPC UA sample, global skip"),
])
def test_each_skip_reaches_the_steps_whose_templates_read_it(workspace, tmp_path, monkeypatch, manifest, parameters,
                                                             secret_sync, features, expected):
    """A planned step carries exactly the skips its template declares, and the earlier vault name arrives
    under the new one only, null included."""
    assert _planned_skips(workspace, tmp_path, monkeypatch, manifest, parameters, secret_sync=secret_sync,
                          features=features) == expected


@pytest.fixture(scope="module")
def vault_tiers(tmp_path_factory) -> Path:
    """A copy of the content that Secret Sync reads, where each case adds its own parameter files."""
    root = tmp_path_factory.mktemp("vault-tiers")
    for part in ("contracts", "templates", "parameters", "manifests/_partials"):
        shutil.copytree(WORKSPACE_PATH / part, root / part)
    return root


# A parameter name that a parameter file computes from the Site, which resolves to the earlier vault skip name, and
# one that resolves to that template, so only a second pass would resolve it.
COMPUTED_SKIP = "{{ site.labels.skipParameter }}"
TWICE_COMPUTED_SKIP = "{{ site.properties.skipAlias }}"
# The refusal of two keys that resolve to one name, which a step file's computed name meets under either name.
SAME_NAME = "both resolve to the same name"


@pytest.mark.parametrize("shared,site,step,skipped", [
    pytest.param({OLD_VAULT_SKIP: False}, {OLD_VAULT_SKIP: True}, None, True, id="shared false, Site true"),
    pytest.param({OLD_VAULT_SKIP: True}, {OLD_VAULT_SKIP: False}, None, False, id="shared true, Site false"),
    pytest.param({VAULT_SKIP: False}, {OLD_VAULT_SKIP: True}, None, True, id="shared new false, Site old true"),
    pytest.param({OLD_VAULT_SKIP: True}, {VAULT_SKIP: False}, None, False, id="shared old true, Site new false"),
    pytest.param(None, {OLD_VAULT_SKIP: False}, {OLD_VAULT_SKIP: True}, True, id="Site false, step file true"),
    pytest.param(None, {OLD_VAULT_SKIP: True}, {OLD_VAULT_SKIP: False}, False, id="Site true, step file false"),
    pytest.param({COMPUTED_SKIP: False}, {OLD_VAULT_SKIP: True}, None, True, id="computed shared false, Site true"),
    pytest.param(None, {}, {COMPUTED_SKIP: True}, True, id="computed step true alone"),
    pytest.param(None, {OLD_VAULT_SKIP: True}, {COMPUTED_SKIP: False}, SAME_NAME, id="Site old true, computed step"),
    pytest.param(None, {VAULT_SKIP: True}, {COMPUTED_SKIP: False}, SAME_NAME, id="Site new true, computed step"),
    pytest.param(None, {VAULT_SKIP: True}, {TWICE_COMPUTED_SKIP: False}, "unresolved or unsupported template",
                 id="Site new true, step name computed twice"),
])
def test_a_vault_skip_from_any_tier_reaches_the_template_by_the_tier_order(vault_tiers, templates, tmp_path,
                                                                            monkeypatch, shared, site, step, skipped):
    """A shared default in a manifest parameter file and a Site's override, or a Site's value and a step file's
    override, under either name, reach enable-secretsync.bicep as one value under the new name, and the template
    assigns the vault roles as the tier with the highest precedence says. So does a name that a manifest file, or a
    step file alone, computes from the Site. A step file that computes the name over a Site that sets it, under
    either name, stops executable preparation as for any other parameter, and so does a step file name that needs
    two passes to resolve."""
    case = tmp_path.name
    attached = {}
    for tier, values in (("shared", shared), ("step", step)):
        if values is not None:
            attached[tier] = f"cases/{case}/{tier}.yaml"
            (vault_tiers / attached[tier]).parent.mkdir(parents=True, exist_ok=True)
            (vault_tiers / attached[tier]).write_text(yaml.safe_dump(values), encoding="utf-8")
    manifest = vault_tiers / "manifests" / case / "manifest.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(yaml.safe_dump({
        "apiVersion": "siteops/v1", "kind": "Manifest", "name": "vault-tiers", "sites": ["plant"],
        "parameters": ["parameters/common/common.yaml", "parameters/aio-releases/{{ site.properties.aioRelease }}.yaml",
                       *([attached["shared"]] if "shared" in attached else [])],
        "steps": [
            {"include": "../_partials/_resolve-aio.yaml"},
            {"name": "secretsync", "template": "templates/secretsync/enable-secretsync.bicep", "scope": "resourceGroup",
             "parameters": ["parameters/inputs/secretsync.yaml", *([attached["step"]] if "step" in attached else [])]},
        ],
    }), encoding="utf-8")
    properties = {**_site()["properties"], "skipAlias": COMPUTED_SKIP}
    features = {"requiredFeatures": [FEATURE]} if site.get(VAULT_SKIP) else {}
    project = _project(tmp_path, _site(labels={"environment": "dev", "skipParameter": OLD_VAULT_SKIP},
                                       properties=properties, parameters={"clusterName": "existing-arc", **site},
                                       **features))
    with monkeypatch.context() as patch:
        session = _session(tmp_path)
        patch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: session)
        patch.setattr(subprocess, "Popen", MagicMock(side_effect=AssertionError("No real tools")))
        orchestrator = Orchestrator(vault_tiers, site_config_root=project)
        assert orchestrator.validate(manifest).diagnostics == ()
        result = orchestrator.build_plan(manifest, intent=PlanIntent.EXECUTABLE)
    if isinstance(skipped, str):
        assert result.status is not PlanStatus.PLANNED
        assert skipped in " ".join(diagnostic.detail or "" for diagnostic in result.diagnostics)
        return
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    operation = next(item for item in result.plan.targets[0].operations if item.identity.step == "secretsync")
    skips = {
        entry.key.value: resolve_plan_value(entry.value, {}) for entry in operation.details.parameters.entries
        if isinstance(entry.key, LiteralValue) and entry.key.value.startswith("skip")
    }
    assert skips == {VAULT_SKIP: skipped}
    roles = _roles(templates, f"tiers-{case}", "templates/secretsync/enable-secretsync.bicep", {**VAULT, **skips})
    assert roles == ([] if skipped else sorted([SECRETS_USER, READER]))


def test_the_setup_guide_names_every_skip_and_how_to_find_each_principal():
    section = " ".join(_setup_section().split())
    for name in (*SKIPS, "skipRoleAssignments", "requiredFeatures", FEATURE, "RoleAssignmentExists"):
        assert name in section, name
    for command in ("az resource show", "az k8s-extension list", "az identity list", "az keyvault list",
                    "az eventhubs namespace list", "az role assignment create", "az role assignment list"):
        assert command in section, command

# The live managed check names each assignment with tests/integration/helpers/roles.py. A snapshot in a
# fixed group lets Bicep evaluate the same names, so the helper cannot drift from a template.
GROUP = f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg-Plant"
PRINCIPAL = "00000000-0000-0000-0000-0000000000aa"
# The AIO extension's ID as aio-instance reports it. The sample names its own extension.
EXTENSION = (f"{GROUP}/providers/Microsoft.Kubernetes/connectedClusters/arc"
             "/providers/Microsoft.KubernetesConfiguration/extensions/azure-iot-operations-abc12")


def _in_group(root: Path, name: str, template: str, parameters: dict) -> list[dict]:
    lines = [f"using '{template}'", *(f"param {key} = {_bicep(value)}" for key, value in parameters.items())]
    (root / f"{name}.bicepparam").write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = subprocess.run(
        [az_path(), "bicep", "snapshot", "--file", str(root / f"{name}.bicepparam"), "--subscription-id",
         SUBSCRIPTION, "--resource-group", "rg-Plant", "--location", "eastus"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, cwd=root,
    )
    assert result.returncode == 0, result.stderr
    return json.loads((root / f"{name}.snapshot.json").read_text(encoding="utf-8"))["predictedResources"]


def _names(resources: list[dict]) -> dict[str, str]:
    return {
        GUID.findall(resource["properties"]["roleDefinitionId"])[-1]: resource["name"]
        for resource in resources if arm_grants.is_role_assignment(resource["type"])
    }


def test_the_integration_helpers_name_each_assignment_as_the_templates_do(templates):
    resources = _in_group(templates, "names-storage", "templates/deps/schema-registry.bicep",
                          {"schemaRegistryName": "plant-registry"})
    account = next(item for item in resources if item["type"] == "Microsoft.Storage/storageAccounts")
    registry = next(item for item in resources if item["type"] == "Microsoft.DeviceRegistry/schemaRegistries")
    storage, schema_registry = roles.install_grants(
        {"id": registry["id"], "principalId": "unused"},
        {"id": account["id"], "containerUrl": f"https://{account['name']}.blob.core.windows.net/schemas"},
        {"identityPrincipalId": PRINCIPAL},
    )
    assert _names(resources) == {STORAGE: storage.content_name}
    resources = _in_group(templates, "names-registry", "templates/deps/schema-registry-role.bicep",
                          {"schemaRegistryName": "plant-registry", "aioExtensionPrincipalId": PRINCIPAL})
    assert _names(resources) == {ADMINISTRATOR: schema_registry.content_name}
    resources = _in_group(templates, "names-vault", "templates/secretsync/modules/keyvault-roles.bicep",
                          {"keyVaultName": "kvaio-plant", "principalId": PRINCIPAL})
    vault = roles.vault_grants(f"{GROUP}/providers/Microsoft.KeyVault/vaults/kvaio-plant", PRINCIPAL)
    assert _names(resources) == {grant.role_id: grant.content_name for grant in vault}
    resources = _in_group(templates, "names-sample", "samples/opc-ua-solution/template.bicep", {
        "clusterName": "arc", "customLocationName": "cl", "aioInstanceName": "aio", "adrNamespaceName": "ns",
        "aioExtensionName": "aio-extension",
    })
    namespace = next(item for item in resources if item["type"] == "Microsoft.EventHub/namespaces")
    sample = roles.event_hubs_grant(
        *roles.sample_ids(EXTENSION, namespace["name"], "aio-extension"), PRINCIPAL,
    )
    assert namespace["id"] == sample.scope
    assert _names(resources) == {DATA_SENDER: sample.content_name}
