"""Release behavior that differs across AIO versions and API generations."""

import copy
import json
import re
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from siteops.compilation import TemplateCompilationSession
from siteops.models import Site
from siteops.orchestrator import Orchestrator
from siteops.planning import (
    DeploymentOperation,
    LiteralValue,
    PlanDisposition,
    PlanIntent,
    resolve_plan_value,
)
from tests.actions_expressions import parse
from tests.test_orchestrator_planning import _arm_template, _RecordingToolRunner
from tests.workspace.conftest import az_path


def _read(workspace: Path, relative_path: str) -> str:
    return (workspace / relative_path).read_text(encoding="utf-8")


def _release(workspace: Path, release: str) -> dict:
    path = workspace / "parameters" / "aio-releases" / f"{release}.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _arm_value(value, template, parameters):
    """Evaluate only the ARM functions used by the connector deployment guard."""
    if not isinstance(value, str) or not value.startswith("["):
        return value

    def try_get(value, *keys):
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        return value

    def parameter(name):
        if name in parameters:
            return parameters[name]
        declaration = template["parameters"][name]
        if "defaultValue" in declaration:
            return declaration["defaultValue"]
        assert declaration.get("nullable") is True, f"Missing required parameter: {name}"
        return None

    def evaluate(node):
        if node.kind == "literal":
            return node.value
        if node.kind == "index":
            container, key = (evaluate(child) for child in node.children)
            return container[key]
        assert node.kind == "call", node
        args = [evaluate(child) for child in node.children]
        functions = {
            "parameters": parameter,
            "variables": lambda name: _arm_value(template["variables"][name], template, parameters),
            "tryget": try_get,
            "coalesce": lambda *values: next((item for item in values if item is not None), None),
            "createobject": dict,
            "string": str,
            "empty": lambda item: not item,
            "not": lambda item: not item,
            "and": lambda *items: all(items),
            "equals": lambda left, right: left == right,
        }
        assert node.value in functions, f"Unsupported ARM guard function: {node.value}"
        return functions[node.value](*args)

    return evaluate(parse(value[1:-1]))


def _resources(template):
    resources = template.get("resources", {})
    return list(resources.values()) if isinstance(resources, dict) else resources


@pytest.fixture(scope="module", params=[
    "templates/aio/instance.bicep",
    "templates/aio/upgrade/deploy-release-resources.bicep",
], ids=["install", "upgrade"])
def connector_arm(request, workspace):
    result = subprocess.run(
        [az_path(), "bicep", "build", "--file", str(workspace / request.param), "--stdout"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize(("features", "configured", "expected"), [
    pytest.param(None, True, True, id="default"),
    pytest.param({}, True, True, id="empty-features"),
    pytest.param({"opcua": {"settings": {}}}, True, True, id="default-mode"),
    pytest.param({"opcua": {"mode": "Stable", "settings": {}}}, True, True, id="stable"),
    pytest.param({"opcua": {"mode": "Preview", "settings": {}}}, True, True, id="preview"),
    pytest.param({"opcua": {"mode": "Disabled", "settings": {}}}, True, False, id="disabled"),
    pytest.param({"connectors": {"mode": "Disabled", "settings": {}}}, True, False, id="legacy-disabled"),
    pytest.param({
        "opcua": {"mode": "Stable", "settings": {}},
        "connectors": {"mode": "Disabled", "settings": {}},
    }, True, True, id="canonical-stable-wins"),
    pytest.param({
        "opcua": {"mode": "Disabled", "settings": {}},
        "connectors": {"mode": "Stable", "settings": {}},
    }, True, False, id="canonical-disabled-wins"),
    pytest.param({
        "opcua": {"settings": {}},
        "connectors": {"mode": "Disabled", "settings": {}},
    }, True, True, id="canonical-default-wins"),
    pytest.param({"mqtt": {"mode": "Disabled", "settings": {}}}, True, True, id="other-disabled"),
    pytest.param(None, False, False, id="no-version"),
    pytest.param({"opcua": {"mode": "Stable", "settings": {}}}, False, False, id="stable-no-version"),
])
@pytest.mark.parametrize("api_version", ["2026-07-01", "2026-10-01"])
def test_opcua_template_respects_effective_feature_mode(connector_arm, api_version, features, configured, expected):
    parameters = {
        "aioApiVersion": api_version,
        "aioReleaseConfiguration": {"resources": {"opcUaConnector": {"version": "1.4.14"}}}
        if configured else {},
    }
    if features is not None:
        parameters["features"] = features
    connectors = []
    for module in _resources(connector_arm):
        template = module.get("properties", {}).get("template", {})
        for child in _resources(template):
            nested = child.get("properties", {}).get("template", {})
            if any(resource["type"] == "Microsoft.IoTOperations/instances/akriConnectorTemplates"
                   for resource in _resources(nested)):
                connectors.append((module, template, child))
    active = [
        candidate for candidate in connectors
        if _arm_value(candidate[0]["condition"], connector_arm, parameters) is True
    ]
    assert len(active) == 1, f"Expected one typed OPC UA connector deployment at {api_version}"
    module, template, connector = active[0]
    forwarded = module["properties"]["parameters"]
    child_parameters = {
        name: _arm_value(forwarded[name]["value"], connector_arm, parameters)
        for name in ("features", "aioReleaseConfiguration") if name in forwarded
    }
    assert _arm_value(connector.get("condition", True), template, child_parameters) is expected


def test_upgrade_release_resources_use_resolved_instance_features(workspace):
    manifest = yaml.safe_load(_read(workspace, "manifests/aio-upgrade/manifest.yaml"))
    step = next(step for step in manifest["steps"] if step.get("name") == "deploy-release-resources")
    assert "parameters/inputs/aio-upgrade-deploy-release-resources.yaml" in step["parameters"]
    inputs = yaml.safe_load(_read(workspace, "parameters/inputs/aio-upgrade-deploy-release-resources.yaml"))
    assert inputs["features"] == "{{ steps.resolve-aio.outputs.features }}"


def test_aio_install_forwards_site_extension_settings_over_release_values(workspace, tmp_path, monkeypatch):
    overrides = {
        "aioConfigurationOverrides": {"example.setting": "site-aio"},
        "certManagerConfigurationOverrides": {"trust-manager.secretTargets.enabled": "true"},
        "secretStoreConfigurationOverrides": {"rotationPollIntervalInSeconds": "240"},
    }
    site = Site(
        name="settings", subscription="sub", resource_group="rg", location="eastus",
        properties={"aioRelease": "2608", "deployOptions": {
            "enableGlobalSite": False, "enableEdgeSite": False, "enableSecretSync": False, "enableCertManager": True,
        }},
        parameters={"clusterName": "cluster", **overrides},
    )
    runner = _RecordingToolRunner()

    def compile_locally(argv, timeout):
        result = runner(argv, timeout)
        if argv[1:3] == ("bicep", "build"):
            source = Path(argv[argv.index("--file") + 1]).read_text(encoding="utf-8")
            declarations = re.findall(r"^param\s+(\w+)\s+(\S+)", source, re.MULTILINE)
            parameters = {
                name: {"type": kind if kind in {"string", "bool", "int", "array", "object"} else "object",
                       "defaultValue": None}
                for name, kind in declarations
            }
            template = _arm_template(parameters)
            template["outputs"] = {
                name: {"type": kind, "value": None}
                for name, kind in re.findall(r"^output\s+(\w+)\s+(\w+)", source, re.MULTILINE)
            }
            Path(argv[argv.index("--outfile") + 1]).write_text(json.dumps(template), encoding="utf-8")
        return result

    session = TemplateCompilationSession(command_runner=compile_locally, tool_resolver=lambda name: str(tmp_path / name))
    monkeypatch.setattr("siteops.orchestrator.TemplateCompilationSession", lambda: session)
    monkeypatch.setattr(subprocess, "Popen", MagicMock(side_effect=AssertionError("No real tools")))
    result = Orchestrator(workspace).build_plan(
        workspace / "manifests" / "aio-install" / "manifest.yaml", sites=[site], intent=PlanIntent.EXECUTABLE,
    )
    assert result.executable, result.diagnostics
    operations = {op.identity.step: op for op in result.plan.targets[0].operations}
    release = _release(workspace, "2608")
    for step, keys in (
        ("aio-instance", ("aioConfigurationOverrides",)),
        ("aio-enablement", ("certManagerConfigurationOverrides", "secretStoreConfigurationOverrides")),
    ):
        operation = operations[step]
        assert operation.disposition is PlanDisposition.EXECUTE
        assert isinstance(operation.details, DeploymentOperation)
        values = {entry.key.value: entry.value for entry in operation.details.parameters.entries
                  if isinstance(entry.key, LiteralValue)}
        for key in keys:
            expected = {**release.get(key, {}), **overrides[key]}
            assert key in values
            assert resolve_plan_value(values[key], {}) == expected


def test_schema_registry_namespace_fits_the_service_limit_for_every_guided_site_name(workspace):
    # DeviceRegistry rejects a schema registry namespace longer than 32 characters at preflight.
    template = _read(workspace, "templates/deps/schema-registry.bicep")
    contract = yaml.safe_load(_read(workspace, "manifests/aio-install/inputs.yaml"))
    site = next(item for item in contract["inputs"] if item["name"] == "siteName")
    common = yaml.safe_load(_read(workspace, "parameters/common/common.yaml"))
    suffix = common["schemaRegistryName"].removeprefix("{{ site.name }}")
    # The longest guided Site name produces a registry name over the limit, so the long form is reachable.
    assert site["maxLength"] + len(suffix) > 32
    assert re.search(r"(?m)^\s*namespace: schemaRegistryNamespace$", template)
    assert not re.search(r"(?m)^\s*namespace: schemaRegistryName$", template)
    # A name that fits stays unchanged, so existing registries keep their namespace.
    assert "length(schemaRegistryName) <= 32\n  ? schemaRegistryName" in template
    long_form = "'${toLower(take(schemaRegistryName, 26))}${take(uniqueString(resourceGroup().id, schemaRegistryName), 6)}'"
    assert long_form in template
    assert 26 + 6 == 32
    # Typed inputs scope every namespace to its resource group, so Sites that share a name stay distinct.
    assert "param useScopedSchemaRegistryNamespace bool = false" in template
    scoped = "'${toLower(take(schemaRegistryName, 18))}-${uniqueString(resourceGroup().id, schemaRegistryName)}'"
    assert f"useScopedSchemaRegistryNamespace\n  ? {scoped}\n  : legacySchemaRegistryNamespace" in template
    assert 18 + 1 + 13 == 32
    assert contract["siteDefaults"]["parameters"]["useScopedSchemaRegistryNamespace"] is True


def test_security_pki_defaults_follow_released_aio_behavior(workspace):
    create_2025 = _read(
        workspace,
        "templates/aio/modules/instance-2025-10-01.bicep",
    )
    create_2026_03 = _read(
        workspace,
        "templates/aio/modules/instance-2026-03-01.bicep",
    )
    update_extensions = _read(
        workspace,
        "templates/aio/upgrade/update-extensions.bicep",
    )

    application_uri = "connectors.values.securityPki.applicationUri"
    subject_name = "connectors.values.securityPki.subjectName"

    # The application URI starts with the 2026-03-01 generation. Subject name
    # starts in releases 2605 and 2606, then becomes a baseline from 2026-07-01.
    assert application_uri not in create_2025
    assert subject_name not in create_2025
    assert application_uri in create_2026_03
    assert subject_name in create_2026_03
    assert (
        "var configureSecurityPkiSubjectName = "
        "bool(releaseExtensionConfiguration.?securityPkiSubjectName ?? false)"
        in create_2026_03
    )
    for generation in ("2026-07-01", "2026-10-01"):
        create = _read(workspace, f"templates/aio/modules/instance-{generation}.bicep")
        assert application_uri in create
        assert subject_name in create
    assert "deriveAioExtensionSuffix(clusterResourceId)" in create_2026_03

    for release in ("2603", "2604"):
        assert _release(workspace, release)["aioReleaseConfiguration"] == {}
    for release in ("2605", "2606"):
        extension = _release(workspace, release)["aioReleaseConfiguration"]["extension"]
        assert extension["securityPkiSubjectName"] is True
    for release in ("2607", "2608", "2609", "2610"):
        extension = (
            _release(workspace, release)["aioReleaseConfiguration"].get("extension", {})
        )
        assert "securityPkiSubjectName" not in extension

    assert (
        "var aioApplicationUriDefault = aioApiVersion == '2025-10-01'\n  ? {}"
        in update_extensions
    )
    assert (
        "var configureSecurityPkiSubjectName = contains(['2026-07-01', '2026-10-01'], aioApiVersion) "
        "|| bool(releaseExtensionConfiguration.?securityPkiSubjectName ?? false)"
        in update_extensions
    )
    assert application_uri in update_extensions
    assert subject_name in update_extensions
    assert "contains(aio.configurationSettings" in update_extensions
    assert "aio.extensionSuffix" in update_extensions


# Extension settings that each release file sets. `aio-upgrade` merges them over
# the settings the cluster already has and never removes a key, so a setting
# that one release writes stays on every cluster that later upgrades.
CARRIED_SETTINGS = {
    "AIO": lambda release: release["aioReleaseConfiguration"].get("extension", {}).get("configurationOverrides", {}),
    "cert-manager": lambda release: release["certManagerConfigurationOverrides"],
}
# (extension, setting) pairs that a later release may stop setting, each with
# the reason the value left on an upgraded cluster is still right. None yet.
DROPPED_SETTINGS: dict[tuple[str, str], str] = {}


def _dropped_settings(releases: dict[str, dict]) -> list[str]:
    """Settings that an earlier release sets and a later release leaves out.

    aio-upgrade refuses a downgrade, so an instance only upgrades to later
    releases, but it can reach any later release whatever API generation that
    release selects. Every later release must therefore set each key that an
    earlier release sets. Releases before the first one that sets a key, such
    as AIO 1.2 and the 2026-03-01 releases, are unaffected.
    """
    names = sorted(releases, key=int)
    dropped = []
    for extension, settings in CARRIED_SETTINGS.items():
        for index, earlier in enumerate(names):
            for later in names[index + 1:]:
                for key in sorted(set(settings(releases[earlier])) - set(settings(releases[later]))):
                    if (extension, key) not in DROPPED_SETTINGS:
                        dropped.append(f"{later} drops {extension} setting {key!r} that {earlier} sets")
    return dropped


def _all_releases(workspace: Path) -> dict[str, dict]:
    return {
        path.stem: yaml.safe_load(path.read_text(encoding="utf-8"))
        for path in sorted((workspace / "parameters" / "aio-releases").glob("*.yaml"))
    }


def test_later_releases_keep_setting_every_extension_key(workspace):
    assert _dropped_settings(_all_releases(workspace)) == []


def test_a_later_release_that_drops_a_setting_is_reported(workspace):
    releases = _all_releases(workspace)
    same_generation = copy.deepcopy(releases["2610"])
    del same_generation["aioReleaseConfiguration"]["extension"]["configurationOverrides"]["connectors.image.tag"]
    assert _dropped_settings({**releases, "2611": same_generation}) == [
        "2611 drops AIO setting 'connectors.image.tag' that 2610 sets",
    ]
    older_generation = copy.deepcopy(releases["2610"])
    older_generation["aioApiVersion"] = "2026-07-01"
    del older_generation["certManagerConfigurationOverrides"]["trust-manager.secretTargets.enabled"]
    assert _dropped_settings({**releases, "2611": older_generation}) == [
        f"2611 drops cert-manager setting 'trust-manager.secretTargets.enabled' that {earlier} sets"
        for earlier in ("2607", "2608", "2609", "2610")
    ]


def test_release_contract_does_not_opt_in_to_gds_manager(workspace):
    release_files = sorted(
        (workspace / "parameters" / "aio-releases").glob("*.yaml")
    )
    instance_modules = sorted(
        (workspace / "templates" / "aio" / "modules").glob("instance-*.bicep")
    )
    checked = release_files + instance_modules + [
        workspace / "templates" / "aio" / "upgrade" / "update-extensions.bicep"
    ]
    assert release_files and instance_modules

    for path in checked:
        assert "gdsManager" not in path.read_text(encoding="utf-8"), (
            f"{path}: Scale Kit configures published release requirements and "
            "does not opt in to GDS Manager"
        )
