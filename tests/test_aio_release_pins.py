"""Compare AIO release files with upstream release templates through synthetic fixtures."""

import importlib.util
import io
import json
import sys
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError

import pytest

ROOT = Path(__file__).resolve().parents[1]
ENABLEMENT = "release/azure-iot-operations-enablement.json"
INSTANCE = "release/azure-iot-operations-instance.json"
SCHEMA = "https://schema.management.azure.com/schemas/2019-04-01/deploymentTemplate.json#"
WASM_TRUST = (
    "dataFlows.values.wasmGraphController.mqttBroker.caCertConfigMapRef",
    "dataFlows.values.wasmGraphController.mqttBroker.caCertFileName",
)
WASM_FLAG = "aioReleaseConfiguration.extension.wasmGraphControllerMqttTrust"
CONNECTOR_VERSION = "aioReleaseConfiguration.resources.opcUaConnector.version"
TRUST_TARGETS = 'certManagerConfigurationOverrides["trust-manager.secretTargets.enabled"]'


def _override(key):
    return f'aioReleaseConfiguration.extension.configurationOverrides["{key}"]'


@pytest.fixture(scope="module")
def pins():
    spec = importlib.util.spec_from_file_location(
        "aio_release_pins", ROOT / "scripts" / "check-aio-release-pins.py",
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _extension(extension_type, version, settings):
    return {
        "type": "Microsoft.KubernetesConfiguration/extensions",
        "apiVersion": "2023-05-01",
        "properties": {
            "extensionType": extension_type,
            "version": version,
            "releaseTrain": "stable",
            "autoUpgradeMinorVersion": False,
            "configurationSettings": dict(settings),
        },
    }


def _connector_template(version):
    image = {"tagDigestSettings": {"tagDigestType": "Tag", "tag": version}}
    return {
        "type": "Microsoft.IoTOperations/instances/akriConnectorTemplates",
        "apiVersion": "2026-10-01",
        "properties": {
            "connectorMetadataRef": f"mcr.microsoft.com/azureiotoperations/aio-connectors/opcua-metadata:{version}",
            "runtimeConfiguration": {"managedConfigurationSettings": {"imageConfigurationSettings": image}},
            "deviceInboundEndpointTypes": [{"endpointType": "Microsoft.OpcUa"}],
        },
    }


def _upstream():
    """Predicted resources shaped like the release templates of an AIO release."""
    return [
        (ENABLEMENT, _extension("microsoft.certmanagement", "1.2.3", {
            "AgentOperationTimeoutInMinutes": "20",
            "global.telemetry.enabled": "true",
            "trust-manager.secretTargets.enabled": "false",
        })),
        (ENABLEMENT, _extension("microsoft.azure.secretstore", "1.6.1", {"rotationPollIntervalInSeconds": "120"})),
        (INSTANCE, _extension("microsoft.iotoperations", "1.5.45", {
            "AgentOperationTimeoutInMinutes": "120",
            "connectors.image.tag": "1.5.22",
            "connectors.values.securityPki.subjectName": "[format('CN={0}', subscription().subscriptionId)]",
            "trustSource": "SelfSigned",
            WASM_TRUST[0]: "azure-iot-operations-aio-ca-trust-bundle",
            WASM_TRUST[1]: "ca.crt",
        })),
        (INSTANCE, {"type": "Microsoft.ExtendedLocation/customLocations", "apiVersion": "2021-08-31-preview"}),
        (INSTANCE, {"type": "Microsoft.IoTOperations/instances", "apiVersion": "2026-10-01"}),
        (INSTANCE, {"type": "Microsoft.IoTOperations/instances/brokers", "apiVersion": "2026-10-01"}),
        (INSTANCE, _connector_template("1.5.22")),
    ]


def _properties(upstream, extension_type):
    return next(
        resource["properties"] for _, resource in upstream
        if resource.get("properties", {}).get("extensionType") == extension_type
    )


def _release_file():
    return {
        "aioVersion": "1.5.45",
        "aioTrain": "stable",
        "aioApiVersion": "2026-10-01",
        "adrApiVersion": "2026-04-01",
        "aioReleaseConfiguration": {
            "extension": {
                "wasmGraphControllerMqttTrust": True,
                "configurationOverrides": {"connectors.image.tag": "1.5.22"},
            },
            "resources": {"opcUaConnector": {"version": "1.5.22"}},
        },
        "certManagerVersion": "1.2.3",
        "certManagerTrain": "stable",
        "certManagerConfigurationOverrides": {"trust-manager.secretTargets.enabled": "false"},
        "secretStoreVersion": "1.6.1",
        "secretStoreTrain": "stable",
        "aioReleaseNotices": [],
    }


def _differences(pins, findings):
    """Each finding that needs a decision, with None where a side sets nothing."""
    def shown(value):
        return None if value is pins.MISSING else value
    return [
        (finding.status, finding.key or finding.location, shown(finding.release_file), shown(finding.upstream))
        for finding in findings if finding.status in pins.DIFFERENCES
    ]


def _statuses(findings, key):
    return [finding.status for finding in findings if finding.key == key]


def test_a_matching_release_file_has_no_difference(pins):
    findings = pins.compare_release(_release_file(), _upstream())

    assert _differences(pins, findings) == []
    for key in ("aioVersion", "aioTrain", "aioApiVersion", "certManagerVersion", "certManagerTrain",
                "secretStoreVersion", "secretStoreTrain", _override("connectors.image.tag"), TRUST_TARGETS,
                WASM_FLAG):
        assert _statuses(findings, key) == ["equal"], key
    assert _statuses(findings, CONNECTOR_VERSION) == ["equal", "equal"]
    assert _statuses(findings, "adrApiVersion") == _statuses(findings, "aioReleaseNotices") == ["not-compared"]
    reasons = {finding.location: finding.reason for finding in findings if finding.status == "not-compared"}
    subject = "configurationSettings[\"connectors.values.securityPki.subjectName\"]"
    assert reasons[f"{INSTANCE}, microsoft.iotoperations extension, {subject}"] == pins.CERTIFICATE_SETTING
    assert reasons[f"{INSTANCE}, Microsoft.IoTOperations/instances/brokers resource"] == pins.INSTANCE_RESOURCE


@pytest.mark.parametrize("path, value, key, upstream", [
    (("aioVersion",), "1.5.41", "aioVersion", "1.5.45"),
    (("aioTrain",), "preview", "aioTrain", "stable"),
    (("aioApiVersion",), "2026-07-01", "aioApiVersion", "2026-10-01"),
    (("certManagerVersion",), "1.2.2", "certManagerVersion", "1.2.3"),
    (("certManagerTrain",), "preview", "certManagerTrain", "stable"),
    (("secretStoreVersion",), "1.6.0", "secretStoreVersion", "1.6.1"),
    (("secretStoreTrain",), "preview", "secretStoreTrain", "stable"),
    (("certManagerConfigurationOverrides", "trust-manager.secretTargets.enabled"), "true", TRUST_TARGETS, "false"),
    (("certManagerConfigurationOverrides", "trust-manager.secretTargets.enabled"), False, TRUST_TARGETS, "false"),
    (("aioReleaseConfiguration", "extension", "configurationOverrides", "connectors.image.tag"), "1.5.21",
     _override("connectors.image.tag"), "1.5.22"),
])
def test_a_changed_pin_is_different(pins, path, value, key, upstream):
    release_file = _release_file()
    parent = release_file
    for part in path[:-1]:
        parent = parent[part]
    parent[path[-1]] = value

    differences = _differences(pins, pins.compare_release(release_file, _upstream()))

    assert differences == [("different", key, value, upstream)]


def test_a_changed_connector_version_differs_at_both_upstream_locations(pins):
    release_file = _release_file()
    release_file["aioReleaseConfiguration"]["resources"]["opcUaConnector"]["version"] = "1.5.21"

    differences = _differences(pins, pins.compare_release(release_file, _upstream()))

    assert differences == [("different", CONNECTOR_VERSION, "1.5.21", "1.5.22")] * 2


def _add_aio_setting(upstream):
    _properties(upstream, "microsoft.iotoperations")["configurationSettings"]["connectors.values.newSetting"] = "on"


def _add_extension(upstream):
    upstream.append((ENABLEMENT, _extension("microsoft.newdependency", "0.1.0", {})))


def _add_resource(upstream):
    upstream.append((INSTANCE, {"type": "Microsoft.IoTOperations/instances/dataflowGraphs", "apiVersion": "2026-10-01"}))


def _add_extension_property(upstream):
    _properties(upstream, "microsoft.certmanagement")["configurationProtectedSettings"] = {"key": "value"}


@pytest.mark.parametrize("change, subject, value", [
    (_add_aio_setting, _override("connectors.values.newSetting"), "on"),
    (_add_extension, f"{ENABLEMENT}, microsoft.newdependency extension", {"version": "0.1.0", "releaseTrain": "stable"}),
    (_add_resource, f"{INSTANCE}, Microsoft.IoTOperations/instances/dataflowGraphs resource", "2026-10-01"),
    (_add_extension_property, f"{ENABLEMENT}, microsoft.certmanagement extension, configurationProtectedSettings",
     {"key": "value"}),
])
def test_an_upstream_addition_is_reported(pins, change, subject, value):
    upstream = _upstream()
    change(upstream)

    differences = _differences(pins, pins.compare_release(_release_file(), upstream))

    assert differences == [("upstream-only", subject, None, value)]


def test_a_release_file_value_is_compared_even_where_upstream_values_are_excluded(pins):
    release_file = _release_file()
    release_file["aioReleaseConfiguration"]["extension"]["configurationOverrides"]["AgentOperationTimeoutInMinutes"] = "60"

    differences = _differences(pins, pins.compare_release(release_file, _upstream()))

    key = "aioReleaseConfiguration.extension.configurationOverrides.AgentOperationTimeoutInMinutes"
    assert differences == [("different", key, "60", "120")]


def test_release_file_values_without_an_upstream_counterpart_are_reported(pins):
    release_file = _release_file()
    release_file["aioReleaseConfiguration"]["extension"]["configurationOverrides"]["connectors.values.extra"] = "x"
    release_file["aioReleaseConfiguration"]["resources"]["newResource"] = {"version": "1.0.0"}
    release_file["newPin"] = "1.0.0"

    findings = pins.compare_release(release_file, _upstream())

    assert _differences(pins, findings) == [
        ("release-file-only", _override("connectors.values.extra"), "x", None),
        ("release-file-only", "aioReleaseConfiguration.resources.newResource.version", "1.0.0", None),
        ("release-file-only", "newPin", "1.0.0", None),
    ]
    assert [finding.reason for finding in findings if finding.key == "newPin"] == [pins.UNMAPPED_RELEASE_FILE_KEY]


def test_a_dependency_or_connector_template_missing_upstream_is_reported(pins):
    upstream = [
        (template, resource) for template, resource in _upstream()
        if resource["type"] != "Microsoft.IoTOperations/instances/akriConnectorTemplates"
        and resource.get("properties", {}).get("extensionType") != "microsoft.certmanagement"
    ]

    differences = _differences(pins, pins.compare_release(_release_file(), upstream))

    assert differences == [
        ("release-file-only", "certManagerVersion", "1.2.3", None),
        ("release-file-only", "certManagerTrain", "stable", None),
        ("release-file-only", TRUST_TARGETS, "false", None),
        ("release-file-only", CONNECTOR_VERSION, "1.5.22", None),
    ]


@pytest.mark.parametrize("flag, upstream_keys, expected", [
    (None, WASM_TRUST, [("upstream-only", WASM_FLAG, None, True)]),
    (True, (), [("release-file-only", WASM_FLAG, True, None)]),
    (False, (), []),
    (True, WASM_TRUST[:1], [("different", WASM_FLAG, True, list(WASM_TRUST[:1]))]),
])
def test_the_wasm_trust_flag_follows_the_upstream_settings(pins, flag, upstream_keys, expected):
    release_file = _release_file()
    extension = release_file["aioReleaseConfiguration"]["extension"]
    if flag is None:
        del extension["wasmGraphControllerMqttTrust"]
    else:
        extension["wasmGraphControllerMqttTrust"] = flag
    upstream = _upstream()
    settings = _properties(upstream, "microsoft.iotoperations")["configurationSettings"]
    for key in set(WASM_TRUST) - set(upstream_keys):
        del settings[key]

    assert _differences(pins, pins.compare_release(release_file, upstream)) == expected


def test_api_versions_are_compared_for_each_resource_provider_upstream_uses(pins):
    upstream = _upstream()
    upstream.append((INSTANCE, {"type": "Microsoft.DeviceRegistry/namespaces", "apiVersion": "2026-05-01"}))
    upstream.append((INSTANCE, {"type": "Microsoft.IoTOperations/instances/dataflowProfiles", "apiVersion": "2026-07-01"}))

    differences = _differences(pins, pins.compare_release(_release_file(), upstream))

    assert differences == [
        ("upstream-only", f"{INSTANCE}, Microsoft.DeviceRegistry/namespaces resource", None, "2026-05-01"),
        ("different", "aioApiVersion", "2026-10-01", ["2026-07-01", "2026-10-01"]),
        ("different", "adrApiVersion", "2026-04-01", "2026-05-01"),
    ]


@pytest.mark.parametrize("value, message", [
    ("aio-release-pin-check-input-clusterName", "depends on the deployment input clusterName"),
    ("[parameters('aioVersion')]", "depends on the deployment context"),
])
def test_an_upstream_pin_that_needs_a_deployment_value_stops_the_comparison(pins, value, message):
    upstream = _upstream()
    _properties(upstream, "microsoft.iotoperations")["version"] = value

    with pytest.raises(pins.PinCheckError, match=message):
        pins.compare_release(_release_file(), upstream)


@pytest.mark.parametrize("change, message", [
    (lambda properties: properties["runtimeConfiguration"].clear(), "has no image tag"),
    (lambda properties: properties.update(connectorMetadataRef="mcr.microsoft.com/opcua-metadata@sha256:00"),
     "without a tag"),
])
def test_an_unrecognized_connector_template_shape_stops_the_comparison(pins, change, message):
    upstream = _upstream()
    change(upstream[-1][1]["properties"])

    with pytest.raises(pins.PinCheckError, match=message):
        pins.compare_release(_release_file(), upstream)


class _Response:
    status = 200

    def __init__(self, body):
        self._body = io.BytesIO(body)

    def read(self, limit):
        return self._body.read(limit)

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        return False


class _Opener:
    def __init__(self, found):
        self.found = found
        self.urls = []

    def open(self, request, timeout):
        self.urls.append(request.full_url)
        if request.full_url not in self.found:
            raise HTTPError(request.full_url, 404, "Not Found", Message(), io.BytesIO(b""))
        return _Response(self.found[request.full_url])


def test_github_reads_only_the_exact_tag(pins):
    url = f"https://raw.githubusercontent.com/Azure/azure-iot-operations/refs/tags/v1.5.45/{INSTANCE}"
    opener = _Opener({url: b"{}"})
    templates = pins.GitHubTemplates(opener)

    assert templates.read("v1.5.45", INSTANCE) == (url, b"{}")
    with pytest.raises(pins.PinCheckError, match=f"{ENABLEMENT} was not found at tag v1.5.45 of Azure/azure-iot-operations"):
        templates.read("v1.5.45", ENABLEMENT)
    assert opener.urls == [url, url.replace(INSTANCE, ENABLEMENT)]


@pytest.mark.parametrize("version", ["1.5.45", "1.6.0-preview.60"])
def test_the_upstream_tag_is_the_aio_version(pins, version):
    assert pins.upstream_tag({"aioVersion": version}) == f"v{version}"


@pytest.mark.parametrize("version", [None, 1.5, "main", "v1.5.45", "1.5", "1.5.45/../main", "1.5.45 "])
def test_an_aio_version_that_names_no_tag_is_refused(pins, version):
    with pytest.raises(pins.PinCheckError, match="aioVersion must be an AIO version"):
        pins.upstream_tag({"aioVersion": version})


def _write_release(folder, name, release_file):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.yaml").write_text(json.dumps(release_file), encoding="utf-8")


def _write_upstream(folder, tag, documents):
    for template, document in documents.items():
        path = folder / tag / template
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document), encoding="utf-8")


def test_a_missing_upstream_template_is_an_error(pins, tmp_path, monkeypatch):
    _write_release(tmp_path / "releases", "2610", _release_file())
    _write_upstream(tmp_path / "upstream", "v1.5.45", {ENABLEMENT: {}})
    monkeypatch.setattr(pins, "RELEASES", tmp_path / "releases")
    monkeypatch.setattr(pins, "evaluate_template", lambda raw, source, az: [])

    result = pins.check_release("2610", pins.DirectoryTemplates(tmp_path / "upstream"), "az")

    assert result.status == "error"
    assert result.error.startswith(f"{tmp_path / 'upstream' / 'v1.5.45' / Path(INSTANCE)} was not found.")
    assert result.findings == []


@pytest.mark.parametrize("change, exit_code, status", [
    ({}, 0, "equal"),
    ({"certManagerTrain": "preview"}, 1, "different"),
    ({"aioVersion": "1.5.46"}, 2, "error"),
])
def test_the_exit_status_reflects_the_worst_release(pins, tmp_path, monkeypatch, capsys, change, exit_code, status):
    _write_release(tmp_path / "releases", "2609", _release_file())
    _write_release(tmp_path / "releases", "2610", {**_release_file(), **change})
    _write_upstream(tmp_path / "upstream", "v1.5.45", {ENABLEMENT: {}, INSTANCE: {}})
    evaluated = {str(Path(template)): [] for template in (ENABLEMENT, INSTANCE)}
    for template, resource in _upstream():
        evaluated[str(Path(template))].append(resource)
    monkeypatch.setattr(pins, "RELEASES", tmp_path / "releases")
    monkeypatch.setattr(pins, "which", lambda name: "az")
    monkeypatch.setattr(pins, "evaluate_template", lambda raw, source, az: next(
        resources for template, resources in evaluated.items() if source.endswith(template)
    ))

    assert pins.main(["--all", "--upstream-dir", str(tmp_path / "upstream"), "--output", "json"]) == exit_code

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == status
    assert [release["status"] for release in report["releases"]] == ["equal", status]


def test_plain_output_lists_each_difference_with_both_values(pins):
    release_file = _release_file()
    release_file["certManagerTrain"] = "preview"
    upstream = _upstream()
    _add_aio_setting(upstream)
    findings = pins.compare_release(release_file, upstream)

    lines = pins.render_plain(pins.ReleaseResult("2610", "1.5.45", "v1.5.45", findings=findings))

    assert lines == [
        "AIO release 2610: AIO 1.5.45 compared with Azure/azure-iot-operations tag v1.5.45",
        f'  only upstream: {_override("connectors.values.newSetting")} = "on", at {INSTANCE}, '
        'microsoft.iotoperations extension, configurationSettings["connectors.values.newSetting"]',
        f'  different: certManagerTrain is "preview" in the release file and "stable" upstream, at '
        f"{ENABLEMENT}, microsoft.certmanagement extension, releaseTrain",
        "  11 equal, 1 different, 1 only upstream, 15 not compared",
    ]


@pytest.mark.parametrize("argv", [[], ["2610", "--all"], ["9999"]])
def test_the_command_needs_known_releases_or_all(pins, monkeypatch, tmp_path, argv):
    _write_release(tmp_path, "2610", _release_file())
    monkeypatch.setattr(pins, "RELEASES", tmp_path)

    with pytest.raises(SystemExit) as raised:
        pins.main(argv)
    assert raised.value.code == 2


def _connector_version(variable):
    return f"[coalesce(tryGet(tryGet(parameters('advancedConfig'), 'connectors'), 'version'), {variable})]"


# Synthetic templates in the two shapes Bicep compiles to: symbolic resource names under
# languageVersion 2.0, as the release templates use, and the classic resource array.
INSTANCE_TEMPLATE = {
    "$schema": SCHEMA,
    "languageVersion": "2.0",
    "contentVersion": "1.0.0.0",
    "parameters": {
        "clusterName": {"type": "string"},
        "clusterNamespace": {"type": "string", "defaultValue": "azure-iot-operations"},
        "clExtensionIds": {"type": "array"},
        "adrNamespaceId": {"type": "string", "nullable": True},
        "advancedConfig": {"type": "object", "defaultValue": {}},
    },
    "variables": {
        "VERSIONS": {"iotOperations": "1.5.45", "connectors": "1.5.22"},
        "CONNECTOR_VERSION": _connector_version("variables('VERSIONS').connectors"),
        "defaultSettings": {
            "connectors.image.tag": "[variables('CONNECTOR_VERSION')]",
            "connectors.values.mqttBroker.address": (
                "[format('mqtts://aio-broker.{0}:18883', parameters('clusterNamespace'))]"
            ),
            "connectors.values.securityPki.subjectName": (
                "[format('CN=aio-opc-opcuabroker-{0}', parameters('clusterName'))]"
            ),
        },
    },
    "resources": {
        "cluster": {
            "existing": True,
            "type": "Microsoft.Kubernetes/connectedClusters",
            "apiVersion": "2021-03-01",
            "name": "[parameters('clusterName')]",
        },
        "aioExtension": {
            "type": "Microsoft.KubernetesConfiguration/extensions",
            "apiVersion": "2023-05-01",
            "scope": "[resourceId('Microsoft.Kubernetes/connectedClusters', parameters('clusterName'))]",
            "name": "azure-iot-operations",
            "properties": {
                "extensionType": "microsoft.iotoperations",
                "version": (
                    "[coalesce(tryGet(tryGet(parameters('advancedConfig'), 'aio'), 'version'), "
                    "variables('VERSIONS').iotOperations)]"
                ),
                "releaseTrain": "stable",
                "configurationSettings": (
                    "[union(variables('defaultSettings'), coalesce(tryGet(tryGet(parameters('advancedConfig'), "
                    "'aio'), 'configurationSettingsOverride'), createObject()))]"
                ),
            },
        },
        "aioInstance": {
            "type": "Microsoft.IoTOperations/instances",
            "apiVersion": "2026-10-01",
            "name": "aio",
            "location": "eastus",
            "properties": {},
        },
        "connectorTemplate": {
            "type": "Microsoft.IoTOperations/instances/akriConnectorTemplates",
            "apiVersion": "2026-10-01",
            "name": "aio/opcua",
            "properties": {
                "connectorMetadataRef": (
                    "[format('mcr.microsoft.com/azureiotoperations/aio-connectors/opcua-metadata:{0}', "
                    "variables('CONNECTOR_VERSION'))]"
                ),
                "runtimeConfiguration": {"managedConfigurationSettings": {"imageConfigurationSettings": {
                    "tagDigestSettings": {"tagDigestType": "Tag", "tag": "[variables('CONNECTOR_VERSION')]"},
                }}},
                "deviceInboundEndpointTypes": [{"endpointType": "Microsoft.OpcUa"}],
            },
            "dependsOn": ["aioInstance"],
        },
    },
}

ENABLEMENT_TEMPLATE = {
    "$schema": SCHEMA,
    "contentVersion": "1.0.0.0",
    "parameters": {
        "clusterName": {"type": "string"},
        "trustSource": {"type": "string", "defaultValue": "SelfSigned"},
    },
    "variables": {"VERSIONS": {"certManager": "1.2.3", "secretStore": "1.6.1"}},
    "resources": [
        {
            "condition": "[equals(parameters('trustSource'), 'SelfSigned')]",
            "type": "Microsoft.KubernetesConfiguration/extensions",
            "apiVersion": "2023-05-01",
            "name": "cert-manager",
            "properties": {
                "extensionType": "microsoft.certmanagement",
                "version": "[variables('VERSIONS').certManager]",
                "releaseTrain": "stable",
                "configurationSettings": {
                    "AgentOperationTimeoutInMinutes": "20",
                    "trust-manager.secretTargets.enabled": "false",
                },
            },
        },
        {
            "type": "Microsoft.KubernetesConfiguration/extensions",
            "apiVersion": "2023-05-01",
            "name": "azure-secret-store",
            "properties": {
                "extensionType": "microsoft.azure.secretstore",
                "version": "[variables('VERSIONS').secretStore]",
                "releaseTrain": "stable",
            },
        },
    ],
}


def test_snapshot_evaluates_the_defaults_and_marks_each_deployment_input(pins):
    az = pins.which("az")
    assert az, "Azure CLI (az) is required to evaluate templates with az bicep snapshot."

    resources = pins.evaluate_template(json.dumps(INSTANCE_TEMPLATE).encode(), "instance.json", az)

    by_type = {resource["type"]: resource["properties"] for resource in resources}
    assert sorted(by_type) == [
        "Microsoft.IoTOperations/instances",
        "Microsoft.IoTOperations/instances/akriConnectorTemplates",
        "Microsoft.KubernetesConfiguration/extensions",
    ]
    extension = by_type["Microsoft.KubernetesConfiguration/extensions"]
    assert extension["version"] == "1.5.45"
    assert extension["configurationSettings"] == {
        "connectors.image.tag": "1.5.22",
        "connectors.values.mqttBroker.address": "mqtts://aio-broker.azure-iot-operations:18883",
        "connectors.values.securityPki.subjectName": "CN=aio-opc-opcuabroker-aio-release-pin-check-input-clusterName",
    }
    connector = by_type["Microsoft.IoTOperations/instances/akriConnectorTemplates"]
    assert connector["connectorMetadataRef"] == "mcr.microsoft.com/azureiotoperations/aio-connectors/opcua-metadata:1.5.22"
    release_file = {"aioReleaseConfiguration": {"extension": {"configurationOverrides": {
        "connectors.values.securityPki.subjectName": "CN=aio-opc-opcuabroker-cluster",
    }}}}
    with pytest.raises(pins.PinCheckError, match="depends on the deployment input clusterName"):
        pins.compare_release(release_file, [(INSTANCE, resource) for resource in resources])


@pytest.mark.parametrize("document, message", [
    (b"{", "is not valid JSON"),
    ({**ENABLEMENT_TEMPLATE, "$schema": SCHEMA.replace("deploymentTemplate", "subscriptionDeploymentTemplate")},
     "is not a resource group deployment template"),
    ({**ENABLEMENT_TEMPLATE, "parameters": {"replicas": {"type": "int"}}}, "requires parameter replicas"),
    ({**ENABLEMENT_TEMPLATE, "parameters": {"trust": {"$ref": "#/definitions/trust"}}}, "requires parameter trust"),
])
def test_a_template_the_check_cannot_evaluate_is_refused_before_snapshot(pins, document, message):
    raw = document if isinstance(document, bytes) else json.dumps(document).encode()

    with pytest.raises(pins.PinCheckError, match=message):
        pins.evaluate_template(raw, "template.json", "az-is-not-run")


@pytest.mark.parametrize("snapshot, message", [
    ({"predictedResources": [], "diagnostics": [{"level": "Warning", "message": "x"}]}, "reported diagnostics"),
    ({"diagnostics": []}, "returned no predicted resources"),
    ({"predictedResources": [{"type": "Microsoft.IoTOperations/instances"}]}, "without a type and API version"),
])
def test_an_unrecognized_snapshot_stops_the_comparison(pins, snapshot, message):
    with pytest.raises(pins.PinCheckError, match=message):
        pins._predicted_resources(snapshot, "template.json")


def test_the_command_compares_a_release_file_with_templates_from_a_directory(pins, tmp_path, monkeypatch, capsys):
    release_file = _release_file()
    release_file["certManagerTrain"] = "preview"
    del release_file["aioReleaseConfiguration"]["extension"]["wasmGraphControllerMqttTrust"]
    del release_file["certManagerConfigurationOverrides"]
    _write_release(tmp_path / "releases", "2610", release_file)
    _write_upstream(tmp_path / "upstream", "v1.5.45", {ENABLEMENT: ENABLEMENT_TEMPLATE, INSTANCE: INSTANCE_TEMPLATE})
    monkeypatch.setattr(pins, "RELEASES", tmp_path / "releases")

    exit_code = pins.main(["2610", "--upstream-dir", str(tmp_path / "upstream"), "--output", "json"])

    report = json.loads(capsys.readouterr().out)
    assert exit_code == 1, report
    findings = report["releases"][0]["findings"]
    assert [finding for finding in findings if finding["status"] not in ("equal", "not-compared")] == [
        {"status": "different", "key": "certManagerTrain", "releaseFile": "preview", "upstream": "stable",
         "location": f"{ENABLEMENT}, microsoft.certmanagement extension, releaseTrain"},
        {"status": "upstream-only", "key": TRUST_TARGETS, "upstream": "false",
         "location": f'{ENABLEMENT}, microsoft.certmanagement extension, configurationSettings["trust-manager.secretTargets.enabled"]'},
    ]
    assert {finding["key"] for finding in findings if finding["status"] == "equal"} == {
        "aioVersion", "aioTrain", "aioApiVersion", "certManagerVersion", "secretStoreVersion", "secretStoreTrain",
        _override("connectors.image.tag"), CONNECTOR_VERSION,
    }
