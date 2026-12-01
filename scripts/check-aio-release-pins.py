# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Compare AIO release files with Microsoft's release templates at the matching upstream tag.

Each file under workspaces/iot-operations/parameters/aio-releases/ pins one AIO version.
Microsoft publishes release/azure-iot-operations-enablement.json and
release/azure-iot-operations-instance.json with each AIO release, at tag v<aioVersion> of
Azure/azure-iot-operations. The check evaluates both templates with their default parameters
through `az bicep snapshot`, which runs locally without contacting Azure, and compares every
pin the release file carries with the value the templates deploy.

Exit status: 0 when every compared pin is equal, 1 when a pin differs or only one side sets
it, and 2 when an AIO release could not be checked.
"""

from __future__ import annotations

import argparse
import json
import re
import ssl
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from shutil import which
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import yaml  # noqa: E402

from siteops import yamlio  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
RELEASES = ROOT / "workspaces" / "iot-operations" / "parameters" / "aio-releases"
UPSTREAM_REPOSITORY = "Azure/azure-iot-operations"
# refs/tags/ resolves only a tag, never a branch with the same name.
UPSTREAM_TAG_URL = f"https://raw.githubusercontent.com/{UPSTREAM_REPOSITORY}/refs/tags/"
# The templates that Microsoft's release workflow publishes with each AIO release.
TEMPLATE_PATHS = (
    "release/azure-iot-operations-enablement.json",
    "release/azure-iot-operations-instance.json",
)
MAX_TEMPLATE_BYTES = 4 * 1024 * 1024
FETCH_TIMEOUT_SECONDS = 30
SNAPSHOT_TIMEOUT_SECONDS = 600
AIO_VERSION = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z]+(?:\.[0-9A-Za-z]+)*)?")
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# Marks the value given to each template parameter without a default, so a pin derived from a
# deployment input is detected rather than compared.
INPUT_MARKER = "aio-release-pin-check-input-"
INPUT_REFERENCE = re.compile(re.escape(INPUT_MARKER) + r"([A-Za-z_][A-Za-z0-9_]*)")

EQUAL = "equal"
DIFFERENT = "different"
RELEASE_FILE_ONLY = "release-file-only"
UPSTREAM_ONLY = "upstream-only"
NOT_COMPARED = "not-compared"
DIFFERENCES = (DIFFERENT, RELEASE_FILE_ONLY, UPSTREAM_ONLY)
STATUS_LABELS = {
    EQUAL: "equal",
    DIFFERENT: "different",
    RELEASE_FILE_ONLY: "only in the release file",
    UPSTREAM_ONLY: "only upstream",
    NOT_COMPARED: "not compared",
}

EXTENSION_RESOURCE = "microsoft.kubernetesconfiguration/extensions"
CONNECTOR_TEMPLATE_RESOURCE = "microsoft.iotoperations/instances/akriconnectortemplates"
# The release file key that pins the API version of each resource provider, its name, and the
# reason the key is not compared when the release templates create no resource of it.
API_VERSION_PINS = {
    "microsoft.iotoperations": (("aioApiVersion",), "Microsoft.IoTOperations", None),
    "microsoft.deviceregistry": (
        ("adrApiVersion",), "Microsoft.DeviceRegistry",
        "The release templates create no Device Registry resource, so they set no API version.",
    ),
}
OPC_UA_ENDPOINT = "Microsoft.OpcUa"
CONNECTOR_IMAGE_TAG = (
    "runtimeConfiguration", "managedConfigurationSettings", "imageConfigurationSettings",
    "tagDigestSettings", "tag",
)

INSTANCE_RESOURCE = (
    "Scale Kit's instance module for the API generation creates this resource. "
    "Its API version is compared with aioApiVersion."
)
# Resources whose content belongs to Scale Kit's templates for the API generation rather than
# to a release file. Any other resource type is reported, so a resource that a new AIO release
# adds is reviewed.
RESOURCES_NOT_COMPARED = {
    "microsoft.extendedlocation/customlocations": (
        "The custom location that Scale Kit's instance modules create for the instance."
    ),
    "microsoft.iotoperations/instances": INSTANCE_RESOURCE,
    "microsoft.iotoperations/instances/brokers": INSTANCE_RESOURCE,
    "microsoft.iotoperations/instances/brokers/authentications": INSTANCE_RESOURCE,
    "microsoft.iotoperations/instances/brokers/listeners": INSTANCE_RESOURCE,
    "microsoft.iotoperations/instances/dataflowprofiles": INSTANCE_RESOURCE,
    "microsoft.iotoperations/instances/dataflowendpoints": INSTANCE_RESOURCE,
    "microsoft.iotoperations/instances/registryendpoints": INSTANCE_RESOURCE,
}

EXTENSION_PROPERTIES_COMPARED = {
    "extensionType", "version", "releaseTrain", "configurationSettings",
}
EXTENSION_PROPERTIES_NOT_COMPARED = {
    "autoUpgradeMinorVersion": (
        "Scale Kit's templates turn off automatic minor version upgrades for each extension."
    ),
    "scope": "Scale Kit's templates set the namespace each extension installs into.",
}

TIMEOUT_SETTING = "Scale Kit's templates set the extension operation timeout."
BROKER_SETTING = (
    "Scale Kit's instance modules connect the component to the instance's MQTT broker."
)
TRUST_SETTING = "Scale Kit's instance modules set this from the Site's trust configuration."
OBSERVABILITY_SETTING = (
    "Scale Kit's instance modules set this from the Site's observability settings."
)
CERTIFICATE_SETTING = (
    "Scale Kit's instance modules derive the OPC UA certificate identity from the AIO "
    "extension name."
)
# AIO extension settings that Scale Kit's instance modules set for every AIO release, most of
# them from the deployment, so a release file carries none of them. Every other setting is
# compared with aioReleaseConfiguration.extension.configurationOverrides.
AIO_SETTINGS_NOT_CARRIED = {
    "AgentOperationTimeoutInMinutes": TIMEOUT_SETTING,
    "connectors.values.mqttBroker.address": BROKER_SETTING,
    "connectors.values.mqttBroker.serviceAccountTokenAudience": BROKER_SETTING,
    "connectors.values.securityPki.applicationUri": CERTIFICATE_SETTING,
    "connectors.values.securityPki.subjectName": CERTIFICATE_SETTING,
    "dataFlows.values.tinyKube.mqttBroker.hostName": BROKER_SETTING,
    "dataFlows.values.tinyKube.mqttBroker.port": BROKER_SETTING,
    "dataFlows.values.tinyKube.mqttBroker.authentication.serviceAccountTokenAudience": (
        BROKER_SETTING
    ),
    "observability.metrics.enabled": OBSERVABILITY_SETTING,
    "observability.metrics.openTelemetryCollectorAddress": OBSERVABILITY_SETTING,
    "schemaRegistry.values.mqttBroker.host": BROKER_SETTING,
    "schemaRegistry.values.mqttBroker.serviceAccountTokenAudience": BROKER_SETTING,
    "trustSource": TRUST_SETTING,
    "trustBundleSettings.issuer.name": TRUST_SETTING,
    "trustBundleSettings.issuer.kind": TRUST_SETTING,
    "trustBundleSettings.configMap.name": TRUST_SETTING,
    "trustBundleSettings.configMap.key": TRUST_SETTING,
}
# Settings that Scale Kit's enablement template sets for every AIO release. Every other setting
# is compared with certManagerConfigurationOverrides or secretStoreConfigurationOverrides.
CERT_MANAGER_SETTINGS_NOT_CARRIED = {
    "AgentOperationTimeoutInMinutes": TIMEOUT_SETTING,
    "global.telemetry.enabled": "Scale Kit's enablement template sets cert-manager telemetry.",
}
SECRET_STORE_SETTINGS_NOT_CARRIED = {
    "rotationPollIntervalInSeconds": (
        "Scale Kit's enablement template sets the secret rotation poll interval."
    ),
    "validatingAdmissionPolicies.applyPolicies": (
        "Scale Kit's enablement template sets the admission policy option."
    ),
}

# Release file keys without a counterpart in the release templates. Any other key that no
# comparison reads is reported, so a key that a new release file adds is reviewed.
RELEASE_FILE_KEYS_NOT_COMPARED = {
    ("aioReleaseNotices",): "Scale Kit's notices for the AIO release, such as a deprecation.",
    ("aioReleaseConfiguration", "extension", "securityPkiSubjectName"): (
        "Turns on the OPC UA certificate subject name for API generations whose instance "
        "module does not set it. The release templates set the name, which Scale Kit derives "
        "from the AIO extension name."
    ),
}
UNMAPPED_RELEASE_FILE_KEY = "The check does not map this release file key to the release templates."


@dataclass(frozen=True)
class ExtensionPins:
    """Where a release file carries the pins of one Arc extension."""

    extension_type: str
    version: tuple[str, ...]
    train: tuple[str, ...]
    settings: tuple[str, ...]
    settings_not_carried: dict[str, str]
    # A release file flag that turns on settings Scale Kit derives from the deployment. The
    # flag is compared with whether the release templates set those settings.
    derived_flags: dict[tuple[str, ...], tuple[str, ...]] = field(default_factory=dict)


EXTENSION_PINS = (
    ExtensionPins(
        "microsoft.iotoperations",
        ("aioVersion",),
        ("aioTrain",),
        ("aioReleaseConfiguration", "extension", "configurationOverrides"),
        AIO_SETTINGS_NOT_CARRIED,
        {
            ("aioReleaseConfiguration", "extension", "wasmGraphControllerMqttTrust"): (
                "dataFlows.values.wasmGraphController.mqttBroker.caCertConfigMapRef",
                "dataFlows.values.wasmGraphController.mqttBroker.caCertFileName",
            ),
        },
    ),
    ExtensionPins(
        "microsoft.certmanagement",
        ("certManagerVersion",),
        ("certManagerTrain",),
        ("certManagerConfigurationOverrides",),
        CERT_MANAGER_SETTINGS_NOT_CARRIED,
    ),
    ExtensionPins(
        "microsoft.azure.secretstore",
        ("secretStoreVersion",),
        ("secretStoreTrain",),
        ("secretStoreConfigurationOverrides",),
        SECRET_STORE_SETTINGS_NOT_CARRIED,
    ),
)


class PinCheckError(Exception):
    """An AIO release that could not be compared, with the reason for the maintainer."""


class _Missing:
    """A value that one side does not set."""

    def __repr__(self) -> str:
        return "MISSING"


MISSING = _Missing()


@dataclass(frozen=True)
class Finding:
    """How one release file key or upstream template value compares."""

    status: str
    key: str | None = None
    location: str | None = None
    release_file: object = MISSING
    upstream: object = MISSING
    reason: str | None = None

    def as_json(self) -> dict:
        document: dict = {"status": self.status}
        for name, value in (("key", self.key), ("location", self.location)):
            if value is not None:
                document[name] = value
        for name, value in (("releaseFile", self.release_file), ("upstream", self.upstream)):
            if value is not MISSING:
                document[name] = value
        if self.reason is not None:
            document["reason"] = self.reason
        return document


@dataclass
class ReleaseResult:
    """The comparison of one AIO release file with its upstream tag."""

    release: str
    aio_version: object = MISSING
    tag: str | None = None
    templates: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    error: str | None = None

    @property
    def status(self) -> str:
        if self.error is not None:
            return "error"
        if any(finding.status in DIFFERENCES for finding in self.findings):
            return DIFFERENT
        return EQUAL

    def as_json(self) -> dict:
        document: dict = {"release": self.release, "status": self.status}
        if self.aio_version is not MISSING:
            document["aioVersion"] = self.aio_version
        if self.tag is not None:
            document["upstream"] = {
                "repository": UPSTREAM_REPOSITORY, "tag": self.tag, "templates": self.templates,
            }
        if self.error is not None:
            document["error"] = self.error
        else:
            document["findings"] = [finding.as_json() for finding in self.findings]
        return document


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise PinCheckError(f"{req.full_url} redirected to {newurl}. The check reads only the tag.")


class GitHubTemplates:
    """Reads release templates from the exact upstream tag on GitHub."""

    def __init__(self, opener=None) -> None:
        if opener is None:
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            opener = build_opener(_NoRedirect(), HTTPSHandler(context=context))
        self._opener = opener

    def read(self, tag: str, path: str) -> tuple[str, bytes]:
        """Return the URL and content of `path` at `tag`, with no fallback to another ref."""
        url = UPSTREAM_TAG_URL + tag + "/" + path
        request = Request(url, headers={"User-Agent": "digital-ops-scale-kit-pin-check"})
        try:
            with self._opener.open(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    raise PinCheckError(f"Reading {url} returned HTTP {response.status}.")
                raw = response.read(MAX_TEMPLATE_BYTES + 1)
        except HTTPError as error:
            if error.code == 404:
                raise PinCheckError(
                    f"{path} was not found at tag {tag} of {UPSTREAM_REPOSITORY}. "
                    "Confirm that the tag exists and carries the release templates."
                ) from None
            raise PinCheckError(f"Reading {url} returned HTTP {error.code}.") from None
        except OSError as error:
            reason = error.reason if isinstance(error, URLError) else error
            raise PinCheckError(
                f"Could not read {url}: {reason}. Use --upstream-dir where GitHub is unavailable."
            ) from None
        if len(raw) > MAX_TEMPLATE_BYTES:
            raise PinCheckError(f"{url} is larger than {MAX_TEMPLATE_BYTES} bytes.")
        return url, raw


class DirectoryTemplates:
    """Reads release templates from DIRECTORY/<tag>/, a copy of the repository at that tag."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def read(self, tag: str, path: str) -> tuple[str, bytes]:
        """Return the path and content of `path` in the copy of `tag`."""
        folder = self.directory / tag
        file = folder / Path(path)
        if not file.is_file():
            raise PinCheckError(
                f"{file} was not found. Copy {UPSTREAM_REPOSITORY} at tag {tag} to {folder}, "
                f"for example with git clone --depth 1 --branch {tag} "
                f"https://github.com/{UPSTREAM_REPOSITORY}.git {folder}"
            )
        with file.open("rb") as stream:
            raw = stream.read(MAX_TEMPLATE_BYTES + 1)
        if len(raw) > MAX_TEMPLATE_BYTES:
            raise PinCheckError(f"{file} is larger than {MAX_TEMPLATE_BYTES} bytes.")
        return str(file), raw


def upstream_tag(release_file: dict) -> str:
    """Return the upstream tag of the AIO version that a release file pins."""
    version = release_file.get("aioVersion")
    if not isinstance(version, str) or not AIO_VERSION.fullmatch(version):
        raise PinCheckError(
            "aioVersion must be an AIO version such as 1.5.45 to select the upstream tag, "
            f"not {version!r}."
        )
    return "v" + version


def evaluate_template(raw: bytes, source: str, az: str) -> list[dict]:
    """Return the resources that a deployment of a release template with its defaults creates."""
    document = _template_document(raw, source)
    lines = ["using './template.json'"]
    lines += [f"param {name} = {value}" for name, value in _placeholders(document, source).items()]
    # Azure CLI can leave a background process running after it returns, so the subprocess keeps
    # the caller's working directory and cleanup tolerates a file that is still open.
    with tempfile.TemporaryDirectory(prefix="aio-release-pins-", ignore_cleanup_errors=True) as folder:
        workspace = Path(folder)
        (workspace / "template.json").write_bytes(raw)
        parameters = workspace / "template.bicepparam"
        parameters.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            result = subprocess.run(
                [az, "bicep", "snapshot", "--file", str(parameters), "--only-show-errors"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=SNAPSHOT_TIMEOUT_SECONDS, check=False,
            )
        except subprocess.TimeoutExpired:
            raise PinCheckError(
                f"az bicep snapshot did not finish within {SNAPSHOT_TIMEOUT_SECONDS} seconds "
                f"for {source}."
            ) from None
        if result.returncode != 0:
            detail = " ".join(result.stderr.split())[-2000:] or f"exit code {result.returncode}"
            raise PinCheckError(f"az bicep snapshot could not evaluate {source}: {detail}")
        try:
            text = (workspace / "template.snapshot.json").read_text(encoding="utf-8")
            snapshot = json.loads(text)
        except (OSError, ValueError):
            raise PinCheckError(f"az bicep snapshot wrote no readable snapshot of {source}.") from None
    return _predicted_resources(snapshot, source)


def _template_document(raw: bytes, source: str) -> dict:
    try:
        document = json.loads(raw)
    except (ValueError, RecursionError):
        raise PinCheckError(f"{source} is not valid JSON.") from None
    schema = document.get("$schema") if isinstance(document, dict) else None
    if not isinstance(schema, str) or not schema.casefold().endswith("/deploymenttemplate.json#"):
        raise PinCheckError(f"{source} is not a resource group deployment template.")
    return document


def _placeholders(document: dict, source: str) -> dict[str, str]:
    """Return a marked Bicep value for each template parameter that has no default."""
    declarations = document.get("parameters", {})
    if not isinstance(declarations, dict):
        raise PinCheckError(f"{source} declares its parameters in an unrecognized shape.")
    values = {}
    for name, declaration in declarations.items():
        if not isinstance(declaration, dict):
            raise PinCheckError(f"{source} declares parameter {name} in an unrecognized shape.")
        if "defaultValue" in declaration or declaration.get("nullable") is True:
            continue
        kind = declaration.get("type")
        kind = kind.casefold() if isinstance(kind, str) and IDENTIFIER.fullmatch(name) else None
        if kind == "string":
            values[name] = f"'{INPUT_MARKER}{name}'"
        elif kind == "array":
            values[name] = "[]"
        elif kind == "object":
            values[name] = "{}"
        else:
            raise PinCheckError(f"{source} requires parameter {name}, which the check cannot supply.")
    return values


def _predicted_resources(snapshot: object, source: str) -> list[dict]:
    if not isinstance(snapshot, dict):
        raise PinCheckError(f"az bicep snapshot returned an unrecognized document for {source}.")
    diagnostics = snapshot.get("diagnostics", [])
    if diagnostics != []:
        raise PinCheckError(
            f"az bicep snapshot reported diagnostics for {source}: "
            f"{json.dumps(diagnostics)[:2000]}"
        )
    resources = snapshot.get("predictedResources")
    if not isinstance(resources, list):
        raise PinCheckError(f"az bicep snapshot returned no predicted resources for {source}.")
    for resource in resources:
        if not (
            isinstance(resource, dict)
            and isinstance(resource.get("type"), str)
            and isinstance(resource.get("apiVersion"), str)
        ):
            raise PinCheckError(
                f"az bicep snapshot returned a resource without a type and API version for {source}."
            )
    return resources


def compare_release(release_file: dict, resources: list[tuple[str, dict]]) -> list[Finding]:
    """Compare a release file with the resources that its upstream release templates deploy.

    `resources` pairs each predicted resource with the path of the template that declares it.
    Raises PinCheckError when an upstream value cannot be read or depends on a deployment input.
    """
    comparison = _Comparison(release_file)
    extensions: dict[str, tuple[str, str, dict]] = {}
    api_versions: dict[str, dict[str, set[str]]] = {namespace: {} for namespace in API_VERSION_PINS}
    connector_templates: list[tuple[str, dict]] = []
    for template, resource in resources:
        resource_type = resource["type"]
        folded = resource_type.casefold()
        namespace = folded.split("/", 1)[0]
        if namespace in api_versions:
            api_versions[namespace].setdefault(resource["apiVersion"], set()).add(template)
        location = f"{template}, {resource_type} resource"
        if folded == EXTENSION_RESOURCE:
            properties = _properties(resource, location)
            extension_type = properties.get("extensionType")
            if not isinstance(extension_type, str):
                raise PinCheckError(f"An extension in {template} has no extension type.")
            if extension_type.casefold() in extensions:
                raise PinCheckError(
                    f"The release templates declare the {extension_type} extension twice."
                )
            extensions[extension_type.casefold()] = (template, extension_type, properties)
        elif folded == CONNECTOR_TEMPLATE_RESOURCE:
            connector_templates.append((template, _properties(resource, location)))
        elif folded in RESOURCES_NOT_COMPARED:
            comparison.not_compared(location=location, reason=RESOURCES_NOT_COMPARED[folded])
        else:
            comparison.add(UPSTREAM_ONLY, location=location, upstream=resource["apiVersion"])

    for pins in EXTENSION_PINS:
        _compare_extension(comparison, pins, extensions.pop(pins.extension_type, None))
    for template, extension_type, properties in extensions.values():
        comparison.add(
            UPSTREAM_ONLY, location=f"{template}, {extension_type} extension",
            upstream={key: properties[key] for key in ("version", "releaseTrain") if key in properties},
        )
    for namespace, (path, label, absent) in API_VERSION_PINS.items():
        _compare_api_version(comparison, path, label, absent, api_versions[namespace])
    _compare_connector_template(comparison, connector_templates)
    comparison.report_unread_keys()
    return comparison.findings


class _Comparison:
    """Collects findings and records which release file keys a comparison read."""

    def __init__(self, release_file: dict) -> None:
        self.release_file = release_file
        self.read: set[tuple[str, ...]] = set()
        self.findings: list[Finding] = []

    def value(self, path: tuple[str, ...]) -> object:
        self.read.add(path)
        value: object = self.release_file
        for key in path:
            if not isinstance(value, dict) or key not in value:
                return MISSING
            value = value[key]
        return value

    def mapping(self, path: tuple[str, ...]) -> dict:
        value = self.value(path)
        if value is MISSING:
            return {}
        if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
            raise PinCheckError(f"{_key(path)} in the release file must map setting names to values.")
        return value

    def pin(self, path: tuple[str, ...], location: str, upstream: object) -> None:
        self.compare(path, location, self.value(path), upstream)

    def compare(
        self, path: tuple[str, ...], location: str, release_file: object, upstream: object,
    ) -> None:
        if release_file is MISSING and upstream is MISSING:
            return
        if release_file is MISSING:
            status = UPSTREAM_ONLY
        elif upstream is MISSING:
            status = RELEASE_FILE_ONLY
        else:
            _require_resolved(upstream, location)
            status = EQUAL if _same(release_file, upstream) else DIFFERENT
        self.findings.append(Finding(status, _key(path), location, release_file, upstream))

    def add(self, status: str, *, location: str, upstream: object) -> None:
        self.findings.append(Finding(status, location=location, upstream=upstream))

    def not_compared(
        self, *, reason: str, key: tuple[str, ...] | None = None, location: str | None = None,
    ) -> None:
        if key is not None:
            self.read.add(key)
        name = None if key is None else _key(key)
        self.findings.append(Finding(NOT_COMPARED, name, location, reason=reason))

    def report_unread_keys(self) -> None:
        for path, value in _leaves(self.release_file):
            if any(path[:length] in self.read for length in range(1, len(path) + 1)):
                continue
            if path in RELEASE_FILE_KEYS_NOT_COMPARED:
                self.not_compared(key=path, reason=RELEASE_FILE_KEYS_NOT_COMPARED[path])
            else:
                self.findings.append(Finding(
                    RELEASE_FILE_ONLY, _key(path), release_file=value,
                    reason=UNMAPPED_RELEASE_FILE_KEY,
                ))


def _compare_extension(
    comparison: _Comparison, pins: ExtensionPins, found: tuple[str, str, dict] | None,
) -> None:
    if found is None:
        location = f"any {pins.extension_type} extension"
        comparison.pin(pins.version, location, MISSING)
        comparison.pin(pins.train, location, MISSING)
        for key in comparison.mapping(pins.settings):
            comparison.pin(pins.settings + (key,), location, MISSING)
        for flag in pins.derived_flags:
            comparison.compare(flag, location, _flag(comparison.value(flag)), MISSING)
        return

    template, extension_type, properties = found
    location = f"{template}, {extension_type} extension"
    comparison.pin(pins.version, f"{location}, version", properties.get("version", MISSING))
    comparison.pin(pins.train, f"{location}, releaseTrain", properties.get("releaseTrain", MISSING))
    for name, value in properties.items():
        where = f"{location}, {name}"
        if name in EXTENSION_PROPERTIES_NOT_COMPARED:
            comparison.not_compared(location=where, reason=EXTENSION_PROPERTIES_NOT_COMPARED[name])
        elif name not in EXTENSION_PROPERTIES_COMPARED:
            comparison.add(UPSTREAM_ONLY, location=where, upstream=value)

    settings = properties.get("configurationSettings", {})
    if not isinstance(settings, dict):
        raise PinCheckError(f"az bicep snapshot could not evaluate the settings of the {location}.")
    carried = comparison.mapping(pins.settings)
    derived = {key for keys in pins.derived_flags.values() for key in keys}
    for key in sorted(set(settings) | set(carried)):
        where = f"{location}, configurationSettings[{json.dumps(key)}]"
        if key not in carried and key in derived:
            continue
        if key not in carried and key in pins.settings_not_carried:
            comparison.not_compared(location=where, reason=pins.settings_not_carried[key])
        else:
            comparison.pin(pins.settings + (key,), where, settings.get(key, MISSING))
    for flag, keys in pins.derived_flags.items():
        present = [key for key in keys if key in settings]
        upstream = True if len(present) == len(keys) else present or MISSING
        where = f"{location}, configurationSettings " + " and ".join(json.dumps(key) for key in keys)
        comparison.compare(flag, where, _flag(comparison.value(flag)), upstream)


def _compare_api_version(
    comparison: _Comparison, path: tuple[str, ...], label: str, absent: str | None,
    versions: dict[str, set[str]],
) -> None:
    if not versions and absent is not None:
        if comparison.value(path) is not MISSING:
            comparison.not_compared(key=path, reason=absent)
        return
    templates = sorted({template for names in versions.values() for template in names})
    location = f"{', '.join(templates)}, {label} resources, apiVersion" if templates else (
        f"any {label} resource"
    )
    if not versions:
        upstream: object = MISSING
    elif len(versions) == 1:
        upstream = next(iter(versions))
    else:
        upstream = sorted(versions)
    comparison.pin(path, location, upstream)


def _compare_connector_template(
    comparison: _Comparison, connector_templates: list[tuple[str, dict]],
) -> None:
    path = ("aioReleaseConfiguration", "resources", "opcUaConnector", "version")
    opc_ua = []
    for template, properties in connector_templates:
        if _is_opc_ua(properties):
            opc_ua.append((template, properties))
        else:
            comparison.add(
                UPSTREAM_ONLY, location=f"{template}, connector template",
                upstream=properties.get("connectorMetadataRef"),
            )
    if len(opc_ua) > 1:
        raise PinCheckError("The release templates declare more than one OPC UA connector template.")
    if not opc_ua:
        comparison.pin(path, "any OPC UA connector template", MISSING)
        return
    template, properties = opc_ua[0]
    location = f"{template}, OPC UA connector template"
    comparison.pin(path, f"{location}, image tag", _connector_image_tag(properties, location))
    comparison.pin(
        path, f"{location}, connectorMetadataRef tag", _connector_metadata_tag(properties, location),
    )
    comparison.not_compared(
        location=f"{location}, other properties",
        reason=(
            "Scale Kit's connector template module for the API generation sets the registry, "
            "image name, minimum AIO version and inbound endpoint types."
        ),
    )


def _is_opc_ua(properties: dict) -> bool:
    endpoints = properties.get("deviceInboundEndpointTypes")
    return isinstance(endpoints, list) and any(
        isinstance(endpoint, dict) and endpoint.get("endpointType") == OPC_UA_ENDPOINT
        for endpoint in endpoints
    )


def _connector_image_tag(properties: dict, location: str) -> object:
    value: object = properties
    for key in CONNECTOR_IMAGE_TAG:
        if not isinstance(value, dict) or key not in value:
            raise PinCheckError(
                f"The {location} has no image tag at properties.{'.'.join(CONNECTOR_IMAGE_TAG)}, "
                "so the check does not recognize its shape."
            )
        value = value[key]
    return value


def _connector_metadata_tag(properties: dict, location: str) -> str:
    reference = properties.get("connectorMetadataRef")
    if not isinstance(reference, str):
        raise PinCheckError(f"The {location} has no connectorMetadataRef.")
    _require_resolved(reference, f"{location}, connectorMetadataRef")
    name, separator, tag = reference.rpartition(":")
    if not separator or not name or not tag or "/" in tag or "@" in reference:
        raise PinCheckError(f"The {location} has a connectorMetadataRef without a tag: {reference}")
    return tag


def _properties(resource: dict, location: str) -> dict:
    properties = resource.get("properties", {})
    if not isinstance(properties, dict):
        raise PinCheckError(f"az bicep snapshot could not evaluate the properties of the {location}.")
    return properties


def _flag(value: object) -> object:
    """Treat a flag that is off like an absent one, since both leave its settings unset."""
    return MISSING if value is False else value


def _require_resolved(value: object, location: str) -> None:
    if isinstance(value, str):
        reference = INPUT_REFERENCE.search(value)
        if reference:
            raise PinCheckError(
                f"The upstream value at {location} depends on the deployment input "
                f"{reference.group(1)}, so the check cannot compare it."
            )
        if value.startswith("[") and value.endswith("]"):
            raise PinCheckError(
                f"The upstream value at {location} depends on the deployment context, so the "
                f"check cannot compare it: {value}"
            )
    elif isinstance(value, dict):
        for item in value.values():
            _require_resolved(item, location)
    elif isinstance(value, list):
        for item in value:
            _require_resolved(item, location)


def _same(left: object, right: object) -> bool:
    """Compare values strictly, so the string "1" and the number 1 differ."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(_same, left, right))
    return type(left) is type(right) and left == right


def _leaves(value: object, path: tuple[str, ...] = ()):
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _leaves(item, path + (key,))
    else:
        yield path, value


def _key(path: tuple[str, ...]) -> str:
    text = ""
    for part in path:
        if isinstance(part, str) and IDENTIFIER.fullmatch(part):
            text += ("." if text else "") + part
        else:
            text += f"[{json.dumps(str(part))}]"
    return text


def _load_release(path: Path) -> dict:
    try:
        with path.open(encoding="utf-8") as stream:
            release_file = yamlio.load(stream)
    except (OSError, yaml.YAMLError) as error:
        raise PinCheckError(f"{path} could not be read: {error}") from None
    if not isinstance(release_file, dict):
        raise PinCheckError(f"{path} is not a mapping.")
    return release_file


def check_release(
    name: str, templates: GitHubTemplates | DirectoryTemplates, az: str,
) -> ReleaseResult:
    """Compare the release file `name` with the release templates at its upstream tag."""
    result = ReleaseResult(name)
    try:
        release_file = _load_release(RELEASES / f"{name}.yaml")
        result.aio_version = release_file.get("aioVersion", MISSING)
        result.tag = upstream_tag(release_file)
        resources = []
        for path in TEMPLATE_PATHS:
            source, raw = templates.read(result.tag, path)
            result.templates.append(source)
            resources += [(path, resource) for resource in evaluate_template(raw, source, az)]
        result.findings = compare_release(release_file, resources)
    except PinCheckError as error:
        result.error = str(error)
    return result


def render_plain(result: ReleaseResult) -> list[str]:
    """Describe one AIO release, listing only the findings that need a maintainer decision."""
    header = f"AIO release {result.release}"
    if result.tag is not None:
        header += f": AIO {result.aio_version} compared with {UPSTREAM_REPOSITORY} tag {result.tag}"
    lines = [header]
    if result.error is not None:
        return lines + [f"  error: {result.error}"]
    lines += ["  " + _describe(finding) for finding in result.findings if finding.status in DIFFERENCES]
    counts = Counter(finding.status for finding in result.findings)
    lines.append("  " + ", ".join(
        f"{counts[status]} {label}" for status, label in STATUS_LABELS.items()
        if counts[status] or status == EQUAL
    ))
    return lines


def _describe(finding: Finding) -> str:
    if finding.status == DIFFERENT:
        return (
            f"different: {finding.key} is {_show(finding.release_file)} in the release file and "
            f"{_show(finding.upstream)} upstream, at {finding.location}"
        )
    if finding.status == RELEASE_FILE_ONLY:
        text = f"only in the release file: {finding.key} = {_show(finding.release_file)}"
        if finding.location is not None:
            text += f", with nothing upstream at {finding.location}"
        return text + (f". {finding.reason}" if finding.reason else "")
    if finding.key is not None:
        return f"only upstream: {finding.key} = {_show(finding.upstream)}, at {finding.location}"
    return f"only upstream: {finding.location} = {_show(finding.upstream)}"


def _show(value: object) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def main(argv: list[str] | None = None) -> int:
    available = sorted(path.stem for path in RELEASES.glob("*.yaml"))
    parser = argparse.ArgumentParser(
        description=__doc__.split("\n\n", 1)[0],
        epilog=(
            "Exit status: 0 when every compared pin is equal, 1 when a pin differs or only one "
            "side sets it, 2 when an AIO release could not be checked."
        ),
    )
    parser.add_argument(
        "releases", nargs="*", metavar="RELEASE", help="AIO release to check, such as 2610.",
    )
    parser.add_argument("--all", action="store_true", help="Check every AIO release file.")
    parser.add_argument(
        "--upstream-dir", type=Path, metavar="DIRECTORY",
        help="Read the templates of each tag from DIRECTORY/<tag>/release/ instead of GitHub.",
    )
    parser.add_argument(
        "--output", choices=("plain", "json"), default="plain", help="Report format.",
    )
    args = parser.parse_args(argv)
    if args.all == bool(args.releases):
        parser.error("Name one or more AIO releases, such as 2610, or use --all.")
    unknown = [name for name in args.releases if name not in available]
    if unknown:
        parser.error(f"Unknown AIO release {', '.join(unknown)}. Available: {', '.join(available)}.")
    if args.upstream_dir is not None and not args.upstream_dir.is_dir():
        parser.error(f"--upstream-dir {args.upstream_dir} is not a directory.")
    az = which("az")
    if az is None:
        print(
            "Azure CLI (az) was not found on PATH. The check evaluates the release templates "
            "with az bicep snapshot, which needs Azure CLI with Bicep.",
            file=sys.stderr,
        )
        return 2

    if args.upstream_dir is None:
        templates: GitHubTemplates | DirectoryTemplates = GitHubTemplates()
    else:
        templates = DirectoryTemplates(args.upstream_dir)
    results = []
    for name in available if args.all else list(dict.fromkeys(args.releases)):
        result = check_release(name, templates, az)
        results.append(result)
        if args.output == "plain":
            print("\n".join(render_plain(result)), flush=True)

    statuses = {result.status for result in results}
    status = "error" if "error" in statuses else DIFFERENT if DIFFERENT in statuses else EQUAL
    if args.output == "json":
        document = {"status": status, "releases": [result.as_json() for result in results]}
        print(json.dumps(document, indent=2, default=str))
    elif status == EQUAL:
        print("Every compared pin equals the release templates at its upstream tag.")
    elif status == DIFFERENT:
        print("Review each difference against the AIO release notes before changing a release file.")
    else:
        print("At least one AIO release could not be checked.")
    return {EQUAL: 0, DIFFERENT: 1}.get(status, 2)


if __name__ == "__main__":
    sys.exit(main())
