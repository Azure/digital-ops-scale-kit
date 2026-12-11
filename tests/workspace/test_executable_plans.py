"""Executable plans for committed workspace entry points without cloud access.

Structural validation deliberately does not acquire schemas. These tests
exercise the real compiler and prepared inputs while allowing only local Azure
CLI version probes and Bicep builds. Missing local tools fail rather than
silently skipping this coverage.
"""

import copy
import ctypes
import os
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

import pytest

from siteops import process_supervision
from siteops.arm_resources import ArmResourceObservation
from siteops.browse import inspect_content
from siteops.compilation import TemplateKind
from siteops.guided_inputs import load_contract
from siteops.planning import (
    CapabilityKind,
    CapabilityStatus,
    DeploymentOperation,
    InputStatus,
    KubectlOperation,
    ListValue,
    LiteralValue,
    OutputValue,
    PlanDisposition,
    PlanIntent,
    PlanStatus,
    ResourceDisposition,
    SkipReasonCode,
    resolve_plan_value,
)
from siteops.process_args import prepare_process_args
from tests.workspace.conftest import az_path

_DIAGNOSTIC = re.compile(
    r"^.+\(\d+,\d+\)\s*:\s*(?:Error|Warning)\s+[\w-]+:",
    re.MULTILINE,
)
_TEMPLATES = {
    "resolve-aio": Path("templates/aio/resolve-aio.bicep"),
    "asset-resources": Path("templates/aio/assets/main.bicep"),
    "dataflow-resources": Path("templates/aio/dataflows/main.bicep"),
    "external-opc-ua-device": Path(
        "samples/resource-set-composition/external-provider.bicep"
    ),
}
_AIO_INSTALL_TEMPLATES = {
    "schema-registry": Path("templates/deps/schema-registry.bicep"),
    "adr-ns": Path("templates/deps/adr-ns.bicep"),
    "aio-enablement": Path("templates/aio/enablement.bicep"),
    "aio-instance": Path("templates/aio/instance.bicep"),
    "schema-registry-role": Path("templates/deps/schema-registry-role.bicep"),
    "resolve-aio": Path("templates/aio/resolve-aio.bicep"),
    "check-secretsync-prerequisites": Path("templates/secretsync/check-prerequisites.bicep"),
    "secretsync": Path("templates/secretsync/enable-secretsync.bicep"),
}


def _logical_process_args(argv):
    """Decode only the literal batch form before applying the local-command allowlist."""
    assert not isinstance(argv, bytes), "Byte command lines are not permitted"
    if not isinstance(argv, str):
        return list(argv)
    assert os.name == "nt", "Shell commands are not permitted"
    interpreter, separator, wrapped = argv.partition(" /d /v:off /s /c ")
    assert separator and wrapped.startswith('"') and wrapped.endswith('"'), (
        "Only prepared Windows batch commands are permitted"
    )
    expected = Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe"
    assert Path(interpreter.strip('"')).resolve() == expected.resolve()
    body = wrapped[1:-1]
    assert re.fullmatch(r'"[^"%\x00-\x1f\x7f]*"(?: "[^"%\x00-\x1f\x7f]*")*', body), (
        "Batch arguments must remain quoted literal values"
    )

    from ctypes import wintypes

    parser = ctypes.WinDLL("shell32", use_last_error=True).CommandLineToArgvW
    parser.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_int)]
    parser.restype = ctypes.POINTER(wintypes.LPWSTR)
    count = ctypes.c_int()
    parsed = parser(body, ctypes.byref(count))
    assert parsed, "The native argument vector could not be decoded"
    try:
        return [parsed[index] for index in range(count.value)]
    finally:
        release = ctypes.WinDLL("kernel32").LocalFree
        release.argtypes = [ctypes.c_void_p]
        release.restype = ctypes.c_void_p
        release(parsed)


def _assert_guidance_supplies_are_retained(workspace, manifest_path, plan):
    inspection = inspect_content(workspace, str(manifest_path))
    assert not inspection.diagnostics
    entry = inspection.entries[0]
    assert entry.metadata_status == "declared"
    for supplied in entry.guidance.supplied or ():
        consumers = [
            operation
            for target in plan.targets
            for operation in target.operations
            if operation.identity.step == supplied.step
            and operation.disposition is PlanDisposition.EXECUTE
        ]
        assert consumers, f"Guidance names an unexercised consumer: {supplied.step}"
        for consumer in consumers:
            details = consumer.details
            assert isinstance(details, DeploymentOperation)
            schema = plan.template_unit(details.template_unit_key)
            assert supplied.input in schema.parameter_names
            retained = {
                parameter.key.value for parameter in details.parameters.entries
                if isinstance(parameter.key, LiteralValue)
            }
            assert supplied.input in retained


def _guard_local_compilation(
    monkeypatch,
    tmp_path,
    expected_templates,
):
    """Allow only Azure CLI version probes and local Bicep builds."""
    azure_cli = Path(az_path()).resolve()
    builds = []
    original_popen = subprocess.Popen
    original_run_text = process_supervision.run_text

    def local_only_popen(argv, *args, **kwargs):
        assert not kwargs.get("shell"), "Shell commands are not permitted"
        logical = _logical_process_args(argv)
        assert Path(logical[0]).resolve() == azure_cli, (
            f"Executable planning must not invoke kubectl or other tools: {argv}"
        )
        command = tuple(logical[1:])
        if command not in {
            ("version", "--output", "json"),
            ("bicep", "version"),
        }:
            assert len(command) == 6 and command[:3] == (
                "bicep",
                "build",
                "--file",
            ), f"Only local version probes and Bicep builds are allowed: {argv}"
            assert command[4] == "--outfile"
            source = Path(command[3]).resolve()
            assert source in expected_templates
            assert Path(command[5]).resolve().is_relative_to(
                tmp_path.resolve()
            )
            builds.append(source)
        return original_popen(argv, *args, **kwargs)

    def checked_run(argv, *args, **kwargs):
        result = original_run_text(argv, *args, **kwargs)
        if tuple(_logical_process_args(argv)[1:3]) == ("bicep", "build"):
            output = f"{result.stdout or ''}\n{result.stderr or ''}"
            assert not _DIAGNOSTIC.search(output), output
        return result

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(subprocess, "Popen", local_only_popen)
    # Compiler commands run through the supervised runner, which starts them with Popen.
    monkeypatch.setattr(process_supervision, "run_text", checked_run)
    monkeypatch.setenv("AZURE_CORE_COLLECT_TELEMETRY", "0")
    return builds


@pytest.mark.parametrize("command", [
    ("deployment", "group", "create"),
    ("connectedk8s", "proxy"),
    ("account", "show"),
])
def test_compilation_guard_rejects_provider_commands(monkeypatch, tmp_path, command):
    def unexpected(*args, **kwargs):
        pytest.fail("A disallowed command reached process creation.")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    _guard_local_compilation(monkeypatch, tmp_path, set())
    prepared = prepare_process_args((az_path(), *command))
    with pytest.raises(AssertionError, match="Only local version probes and Bicep builds"):
        subprocess.Popen(prepared)


def test_compilation_guard_rejects_appended_shell_text(monkeypatch, tmp_path):
    if os.name != "nt":
        pytest.skip("Native Windows batch command form")

    def unexpected(*args, **kwargs):
        pytest.fail("Shell text reached process creation.")

    monkeypatch.setattr(subprocess, "Popen", unexpected)
    _guard_local_compilation(monkeypatch, tmp_path, set())
    prepared = prepare_process_args((az_path(), "version", "--output", "json"))
    if not isinstance(prepared, str):
        prepared = subprocess.list2cmdline(prepared)
    with pytest.raises(AssertionError):
        subprocess.Popen(prepared + ' & "disallowed"')


@pytest.mark.parametrize(
    ("sample", "site_name", "selected_steps", "skipped_steps", "collections"),
    [
        pytest.param(
            "resource-set-basic",
            "catalog-basic",
            ["resolve-aio", "dataflow-resources"],
            ["asset-resources"],
            {"dataflows": 1},
            id="basic",
        ),
        pytest.param(
            "resource-set-composition",
            "catalog-composition",
            [
                "external-opc-plc-simulator",
                "external-opc-ua-device",
                "resolve-aio",
                "asset-resources",
                "dataflow-resources",
            ],
            [],
            {
                "devices": 1,
                "assets": 3,
                "dataflowEndpoints": 1,
                "dataflowProfiles": 1,
                "dataflows": 1,
            },
            id="composition",
        ),
    ],
)
def test_catalog_executable_plan(
    workspace,
    orchestrator,
    monkeypatch,
    tmp_path,
    sample,
    site_name,
    selected_steps,
    skipped_steps,
    collections,
):
    expected_templates = {
        (workspace / _TEMPLATES[step]).resolve()
        for step in selected_steps
        if step in _TEMPLATES
    }
    # Keep artifacts out of the workspace content. Guard at Popen as well as
    # run so even a regression to the executor's proxy path cannot start it.
    builds = _guard_local_compilation(
        monkeypatch,
        tmp_path,
        expected_templates,
    )
    result = orchestrator.build_plan(
        workspace / "samples" / sample / "manifest.yaml",
        intent=PlanIntent.EXECUTABLE,
    )

    assert not result.diagnostics, result.diagnostics
    assert result.status is PlanStatus.PLANNED
    assert result.executable
    assert result.plan is not None
    plan = result.plan
    _assert_guidance_supplies_are_retained(
        workspace, workspace / "samples" / sample / "manifest.yaml", plan
    )
    assert plan.intent is PlanIntent.EXECUTABLE
    assert [target.name for target in plan.targets] == [site_name]
    target = plan.targets[0]
    assert not target.diagnostics
    selected = {
        operation.identity.step: operation
        for operation in target.operations
        if operation.disposition is PlanDisposition.EXECUTE
    }
    assert selected
    assert list(selected) == selected_steps
    skipped = [
        operation for operation in target.operations
        if operation.disposition is not PlanDisposition.EXECUTE
    ]
    assert [operation.identity.step for operation in skipped] == skipped_steps
    for operation in skipped:
        assert operation.disposition is PlanDisposition.SKIP
        assert operation.skip_reason.code is SkipReasonCode.CONDITION_FALSE
        assert operation.details.template_unit_key is None

    assert Counter(builds) == Counter(expected_templates)
    units = {unit.key: unit for unit in plan.template_units}
    assert len(units) == len(expected_templates)
    assert {unit.identity.source.path for unit in units.values()} == expected_templates
    for operation in selected.values():
        details = operation.details
        assert details.input_status is InputStatus.PREPARED
        if not isinstance(details, DeploymentOperation):
            assert isinstance(details, KubectlOperation)
            continue
        unit = units[details.template_unit_key]
        assert unit.key.template_kind is TemplateKind.BICEP
        assert unit.identity.compiler is not None
        assert unit.identity.compiled_output_digest
        assert details.template == unit.identity.source.path
        assert details.parameters is not None
        assert all(isinstance(entry.key, LiteralValue) for entry in details.parameters.entries)
        parameters = {entry.key.value: entry.value for entry in details.parameters.entries}
        assert parameters
        assert parameters.keys() <= unit.parameter_names
        assert {
            parameter.name for parameter in unit.parameters
            if parameter.is_required
        } <= parameters.keys()
        if operation.identity.step in {"asset-resources", "dataflow-resources"}:
            assert isinstance(parameters["customLocationName"], OutputValue)
            reference = parameters["customLocationName"].reference
            assert reference.source == selected["resolve-aio"].identity
            assert reference.output_path == ("customLocationName",)
            family = (
                ("devices", "assets")
                if operation.identity.step == "asset-resources"
                else ("dataflowEndpoints", "dataflowProfiles", "dataflows")
            )
            for collection in family:
                assert isinstance(parameters[collection], ListValue)
                assert len(parameters[collection].items) == collections.get(collection, 0)
            if operation.identity.step == "dataflow-resources":
                assert "adrNamespaceName" not in parameters

    assert target.composition is not None
    assert Counter(
        resource.identity.collection
        for resource in target.composition.resources
        if resource.disposition is ResourceDisposition.APPLY
    ) == collections
    external = [
        resource for resource in target.composition.resources
        if resource.disposition is ResourceDisposition.EXTERNAL
    ]
    assert [resource.identity.collection for resource in external] == (
        ["devices"] if sample == "resource-set-composition" else []
    )

    deployments = {
        operation.identity for operation in selected.values()
        if isinstance(operation.details, DeploymentOperation)
    }
    expected_capabilities = {
        CapabilityKind.ARM_CONTROL_PLANE: (CapabilityStatus.AVAILABLE, deployments),
        CapabilityKind.BICEP_COMPILER: (CapabilityStatus.AVAILABLE, deployments),
    }
    if sample == "resource-set-composition":
        simulator = {selected["external-opc-plc-simulator"].identity}
        expected_capabilities.update({
            CapabilityKind.KUBECTL: (CapabilityStatus.AVAILABLE, simulator),
            CapabilityKind.ARC_PROXY: (CapabilityStatus.UNKNOWN, simulator),
        })
    assert {
        capability.kind: (capability.status, set(capability.required_by))
        for capability in plan.capabilities
    } == expected_capabilities


@pytest.mark.parametrize("enable_secretsync", [False, True])
def test_aio_cluster_only_executable_plan(workspace, orchestrator, monkeypatch, tmp_path, enable_secretsync):
    manifest = workspace / "manifests" / "aio-install" / "manifest.yaml"
    contract = load_contract(manifest)
    resource = (
        "/subscriptions/00000000-0000-0000-0000-000000000001/"
        "resourceGroups/example-rg/providers/Microsoft.Kubernetes/connectedClusters/example"
    )
    bound = contract.bind(inline=[
        f"cluster={resource}", f"enableSecretSync={str(enable_secretsync).lower()}",
    ])
    site = contract.build_site(bound, {
        "cluster": ArmResourceObservation(
            resource, "Microsoft.Kubernetes/connectedClusters", "eastus", "example",
            {fact: True for fact in bound.resources[0].required_facts},
        ),
    })
    expected = {
        step: path for step, path in _AIO_INSTALL_TEMPLATES.items()
        if enable_secretsync or step not in {"resolve-aio", "check-secretsync-prerequisites", "secretsync"}
    }
    builds = _guard_local_compilation(
        monkeypatch, tmp_path, {(workspace / path).resolve() for path in expected.values()},
    )
    result = orchestrator.build_plan(manifest, sites=[site], intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert result.executable
    assert len(result.plan.targets) == 1
    operations = {
        operation.identity.step: operation for operation in result.plan.targets[0].operations
        if operation.disposition is PlanDisposition.EXECUTE
    }
    assert list(operations) == list(expected)
    assert len(builds) == len(expected)
    assert site.labels == {}
    for step in ("schema-registry", "adr-ns"):
        tags = next(
            entry.value for entry in operations[step].details.parameters.entries
            if isinstance(entry.key, LiteralValue) and entry.key.value == "tags"
        )
        assert resolve_plan_value(tags, {}) == {"site": site.name, "managedBy": "siteops"}


def _existing_instance_site(contract):
    root = "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/example-rg/providers/"
    instance_id = root + "Microsoft.IoTOperations/instances/existing-aio"
    location_id = root + "Microsoft.ExtendedLocation/customLocations/existing-location"
    cluster_id = root + "Microsoft.Kubernetes/connectedClusters/existing-cluster"
    bound = contract.bind(inline=[f"instance={instance_id}"])
    return contract.build_site(bound, {
        "instance": ArmResourceObservation(
            instance_id, "Microsoft.IoTOperations/instances", "eastus", "existing-aio", {},
            {"extendedLocation": location_id},
        ),
        "customLocation": ArmResourceObservation(
            location_id, "Microsoft.ExtendedLocation/customLocations", "eastus", "existing-location", {},
            {"customLocations.hostResourceId": cluster_id},
        ),
        "cluster": ArmResourceObservation(
            cluster_id, "Microsoft.Kubernetes/connectedClusters", "eastus", "existing-cluster",
            {"connectedClusters.workloadIdentityEnabled": True, "connectedClusters.oidcIssuerAvailable": True},
        ),
    })


def test_existing_secret_sync_executable_plan_retains_instance_state(
    workspace, orchestrator, monkeypatch, tmp_path,
):
    manifest = workspace / "manifests" / "secretsync" / "manifest.yaml"
    site = _existing_instance_site(load_contract(manifest))
    paths = {
        workspace / "templates" / "aio" / "resolve-aio.bicep",
        workspace / "templates" / "secretsync" / "check-prerequisites.bicep",
        workspace / "templates" / "secretsync" / "enable-secretsync.bicep",
    }
    builds = _guard_local_compilation(monkeypatch, tmp_path, {path.resolve() for path in paths})
    result = orchestrator.build_plan(manifest, sites=[site], intent=PlanIntent.EXECUTABLE)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    assert result.executable
    assert len(result.plan.targets) == 1
    operations = result.plan.targets[0].operations
    assert [operation.identity.step for operation in operations] == [
        "resolve-aio", "check-secretsync-prerequisites", "secretsync",
    ]
    assert len(builds) == 3
    for operation in operations:
        values = {
            entry.key.value: entry.value for entry in operation.details.parameters.entries
            if isinstance(entry.key, LiteralValue)
        }
        if operation.identity.step == "check-secretsync-prerequisites":
            assert {values[name].reference.source.step for name in (
                "connectedClusterName", "oidcIssuerUrl", "useSelfHostedIssuer",
            )} == {"resolve-aio"}
            continue
        assert resolve_plan_value(values["aioInstanceName"], {}) == "existing-aio"
        assert resolve_plan_value(values["aioApiVersion"], {}) == "2026-07-01"
        assert not {"aioVersion", "certManagerVersion", "secretStoreVersion"}.intersection(values)
        if operation.identity.step == "secretsync":
            for name in (
                "instanceTags", "identityType", "userAssignedIdentities", "features",
                "instanceDescription", "existingSpcResourceId",
                "customLocationId", "customLocationName", "customLocationNamespace",
                "connectedClusterName",
            ):
                assert isinstance(values[name], OutputValue)
                assert values[name].reference.source.step == "resolve-aio"
            assert values["oidcIssuerUrl"].reference.source.step == "check-secretsync-prerequisites"


def test_a_custom_secret_sync_manifest_without_the_guard_still_plans(
    workspace, orchestrator, monkeypatch, tmp_path,
):
    """Custom content that composes resolve-aio and the secretsync step with the documented
    parameters/inputs/secretsync.yaml, and no prerequisite guard, keeps the resolver's issuer."""
    from siteops.models import Manifest

    path = workspace / "manifests" / "secretsync" / "manifest.yaml"
    site = _existing_instance_site(load_contract(path))
    manifest = Manifest.from_file(path, workspace_root=workspace)
    manifest.steps[:] = [step for step in manifest.steps if step.name != "check-secretsync-prerequisites"]
    next(step for step in manifest.steps if step.name == "secretsync").parameters[:] = [
        "parameters/inputs/secretsync.yaml",
    ]
    paths = {
        workspace / "templates" / "aio" / "resolve-aio.bicep",
        workspace / "templates" / "secretsync" / "enable-secretsync.bicep",
    }
    _guard_local_compilation(monkeypatch, tmp_path, {path.resolve() for path in paths})
    result = orchestrator.build_plan(path, sites=[site], intent=PlanIntent.EXECUTABLE, manifest=manifest)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    operations = result.plan.targets[0].operations
    assert [operation.identity.step for operation in operations] == ["resolve-aio", "secretsync"]
    values = {
        entry.key.value: entry.value for entry in operations[1].details.parameters.entries
        if isinstance(entry.key, LiteralValue)
    }
    assert values["oidcIssuerUrl"].reference.source.step == "resolve-aio"



def test_a_secret_added_to_the_sample_reaches_both_class_writers(workspace, orchestrator, monkeypatch, tmp_path):
    """The live upgrade phase syncs one more secret through `add_sample_secret`. On a Site that
    declares its own `secrets`, both steps that PUT the Secret Provider Class plan the Site's
    entries and the added one, and the sync step plans every value and the added value. Sites
    with different lists get no shared list."""
    import yaml

    from siteops.models import Manifest
    from tests.integration.helpers.secretsync import add_sample_secret, sample_secrets

    path = workspace / "samples" / "secretsync-sample" / "manifest.yaml"
    sample = yaml.safe_load((path.parent / "secrets.yaml").read_text(encoding="utf-8"))
    manifest = Manifest.from_file(path, workspace_root=workspace)
    added = {"secretName": "secretsync-after-upgrade-0000", "value": "after-upgrade-value"}
    site = copy.deepcopy(orchestrator.load_site("munich-dev"))
    site.properties["deployOptions"]["enableSecretSync"] = True
    site.parameters["secrets"] = [{"secretName": "site-secret"}]
    add_sample_secret(manifest, sample_secrets(sample, [site]), added, tmp_path)
    templates = {
        workspace / "templates" / "aio" / "resolve-aio.bicep",
        workspace / "templates" / "secretsync" / "check-prerequisites.bicep",
        workspace / "templates" / "secretsync" / "enable-secretsync.bicep",
        workspace / "templates" / "secretsync" / "sync-secrets.bicep",
    }
    _guard_local_compilation(monkeypatch, tmp_path, {template.resolve() for template in templates})
    result = orchestrator.build_plan(path, sites=[site], intent=PlanIntent.EXECUTABLE, manifest=manifest)
    assert result.status is PlanStatus.PLANNED, result.diagnostics
    values = {
        operation.identity.step: {
            entry.key.value: entry.value for entry in operation.details.parameters.entries
            if isinstance(entry.key, LiteralValue)
        }
        for operation in result.plan.targets[0].operations
    }
    expected = [{"secretName": "site-secret"}, {"secretName": added["secretName"]}]
    assert {step: resolve_plan_value(values[step]["secrets"], {}) for step in ("secretsync", "sync-secrets")} == {
        "secretsync": expected, "sync-secrets": expected,
    }
    assert resolve_plan_value(values["sync-secrets"]["secretValues"], {}) == {
        **sample["secretValues"], added["secretName"]: added["value"],
    }
    other = copy.deepcopy(site)
    other.parameters.pop("secrets")
    assert sample_secrets(sample, [site, other]) is None

def test_aio_install_executable_plan_omits_nullable_instance_parameters(
    workspace,
    orchestrator,
    monkeypatch,
    tmp_path,
):
    expected_templates = {
        (workspace / template).resolve()
        for template in _AIO_INSTALL_TEMPLATES.values()
    }
    builds = _guard_local_compilation(
        monkeypatch,
        tmp_path,
        expected_templates,
    )
    site = copy.deepcopy(orchestrator.load_site("munich-dev"))
    site.properties["deployOptions"].update(
        {
            "enableSecretSync": True,
            "enableWorkloadIdentity": True,
        }
    )

    result = orchestrator.build_plan(
        workspace / "manifests" / "aio-install" / "manifest.yaml",
        intent=PlanIntent.EXECUTABLE,
        sites=[site],
    )

    assert not result.diagnostics, result.diagnostics
    assert result.status is PlanStatus.PLANNED
    assert result.executable
    assert result.plan is not None
    _assert_guidance_supplies_are_retained(
        workspace, workspace / "manifests" / "aio-install" / "manifest.yaml", result.plan
    )
    target = result.plan.targets[0]
    selected = {
        operation.identity.step: operation
        for operation in target.operations
        if operation.disposition is PlanDisposition.EXECUTE
    }
    assert list(selected) == list(_AIO_INSTALL_TEMPLATES)
    skipped = {
        operation.identity.step: operation
        for operation in target.operations
        if operation.disposition is PlanDisposition.SKIP
    }
    assert set(skipped) == {"global-edge-site", "edge-site"}
    assert skipped["global-edge-site"].skip_reason is not None
    assert (
        skipped["global-edge-site"].skip_reason.code
        is SkipReasonCode.SCOPE_MISMATCH
    )
    assert skipped["edge-site"].skip_reason is not None
    assert (
        skipped["edge-site"].skip_reason.code
        is SkipReasonCode.CONDITION_FALSE
    )
    assert Counter(builds) == Counter(expected_templates)

    details = selected["aio-instance"].details
    assert isinstance(details, DeploymentOperation)
    assert details.template_unit_key is not None
    assert details.parameters is not None
    unit = result.plan.template_unit(details.template_unit_key)
    schema = {parameter.name: parameter for parameter in unit.parameters}
    parameters = {
        entry.key.value: entry.value
        for entry in details.parameters.entries
        if isinstance(entry.key, LiteralValue)
    }
    assert {
        parameter.name
        for parameter in unit.parameters
        if parameter.is_required
    } <= parameters.keys()
    for name in ("features", "userAssignedIdentity"):
        assert schema[name].nullable
        assert not schema[name].has_default
        assert not schema[name].is_required
        assert name not in parameters
