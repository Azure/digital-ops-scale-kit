"""AIO release helpers for live integration tests.

They load the release file a Site selects, and read through ARM what the
installed release reports, apart from any deployment output.
"""

import json
import time
from pathlib import Path
from typing import Any

import yaml

from siteops.orchestrator import Orchestrator
from tests.integration.helpers.azure import run_az
from tests.integration.helpers.kube import OPCUA_TEMPLATE_PREFIX

# Arc extension types, as templates/common/extension-names.bicep declares them.
AIO_EXTENSION_TYPE = "microsoft.iotoperations"
SECRET_STORE_EXTENSION_TYPE = "microsoft.azure.secretstore"
EXTENSION_API_VERSION = "2023-05-01"
_EXTENSION_LABELS = {AIO_EXTENSION_TYPE: "AIO", SECRET_STORE_EXTENSION_TYPE: "Secret Store"}

# Inbound endpoint types of the OPC UA connector template for each IoT
# Operations API generation, as Microsoft's release templates list them.
OPCUA_ENDPOINT_TYPES = {
    "2026-07-01": frozenset({"Microsoft.OpcUa"}),
    "2026-10-01": frozenset({"Microsoft.OpcUa", "Microsoft.OpcUa.WoT"}),
}


def load_aio_release(
    orchestrator: Orchestrator,
    site_name: str,
    workspace_path: Path,
) -> tuple[str, dict[str, Any]]:
    """Load the release selected by a site and return its key and mapping."""
    site = orchestrator.load_site(site_name)
    release_key = site.properties.get("aioRelease")
    if not isinstance(release_key, str) or not release_key:
        raise AssertionError(
            f"Site '{site_name}' does not declare properties.aioRelease."
        )

    path = workspace_path / "parameters" / "aio-releases" / f"{release_key}.yaml"
    if not path.is_file():
        raise AssertionError(
            f"Site '{site_name}': release '{release_key}' has no configuration file."
        )

    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise AssertionError(
            f"Site '{site_name}': release '{release_key}' is not a mapping."
        )
    return release_key, data


def release_notices(release: dict[str, Any]) -> tuple[str, ...]:
    """Return the messages of a release file's `aioReleaseNotices`."""
    return tuple(notice["message"] for notice in release["aioReleaseNotices"])


def opcua_endpoint_types(api_version: str) -> frozenset[str]:
    """Return the endpoint types the OPC UA connector template lists at an API generation."""
    if api_version not in OPCUA_ENDPOINT_TYPES:
        raise AssertionError(
            f"No expected OPC UA endpoint types for IoT Operations API {api_version}. "
            "Add them to OPCUA_ENDPOINT_TYPES from Microsoft's release template."
        )
    return OPCUA_ENDPOINT_TYPES[api_version]


def _arm_list(url: str, redact: tuple[str, ...]) -> list[dict[str, Any]]:
    """Return the items on the first page of an ARM collection."""
    proc = run_az(["az", "rest", "--method", "get", "--url", url, "-o", "json"], timeout=120, redact=redact)
    try:
        listing = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError("The ARM listing was not valid JSON.") from None
    items = listing.get("value") if isinstance(listing, dict) else None
    if not isinstance(items, list):
        raise AssertionError("The ARM listing has no `value` list.")
    return [item for item in items if isinstance(item, dict)]


def installed_aio_version(
    orchestrator: Orchestrator,
    site_name: str,
    expected: str,
    *,
    timeout: float = 300,
    interval: float = 15,
) -> str:
    """Return `currentVersion` of the AIO extension on the Site's cluster, read from ARM."""
    return installed_extension_version(
        orchestrator, site_name, AIO_EXTENSION_TYPE, expected, timeout=timeout, interval=interval,
    )


def installed_extension_version(
    orchestrator: Orchestrator,
    site_name: str,
    extension_type: str,
    expected: str,
    *,
    timeout: float = 300,
    interval: float = 15,
) -> str:
    """Return `currentVersion` of one Arc extension on the Site's cluster, read from ARM.

    The extension is found by its type among the cluster's extensions, so the
    read uses no deployment output. It allows `currentVersion` a bounded time
    to reach `expected`, and returns the last value it saw.
    """
    wanted = extension_type.casefold()
    label = _EXTENSION_LABELS.get(wanted, extension_type)
    site = orchestrator.load_site(site_name)
    cluster_name = site.parameters.get("clusterName")
    if not isinstance(cluster_name, str) or not cluster_name:
        raise AssertionError(f"Site '{site_name}' does not declare parameters.clusterName.")
    cluster_id = (
        f"/subscriptions/{site.subscription}/resourceGroups/{site.resource_group}"
        f"/providers/Microsoft.Kubernetes/connectedClusters/{cluster_name}"
    )
    url = f"{cluster_id}/providers/Microsoft.KubernetesConfiguration/extensions?api-version={EXTENSION_API_VERSION}"
    redact = (cluster_id, site.subscription, site.resource_group, cluster_name)
    deadline = time.monotonic() + timeout
    while True:
        extensions = [
            extension.get("properties") or {}
            for extension in _arm_list(url, redact)
            if str((extension.get("properties") or {}).get("extensionType", "")).casefold() == wanted
        ]
        if len(extensions) != 1:
            raise AssertionError(
                f"Site '{site_name}': the connected cluster has {len(extensions)} {label} extensions, not one."
            )
        version = str(extensions[0].get("currentVersion") or "")
        if version == expected or time.monotonic() >= deadline:
            return version
        time.sleep(interval)


def opcua_connector_endpoint_types(
    orchestrator: Orchestrator,
    site_name: str,
    custom_location_id: str,
    api_version: str,
) -> list[set[str]]:
    """Return the endpoint types of each OPC UA connector template on the Site's instance, read from ARM.

    The instance is the one in the Site's resource group on `custom_location_id`.
    """
    site = orchestrator.load_site(site_name)
    group_id = f"/subscriptions/{site.subscription}/resourceGroups/{site.resource_group}"
    redact = (custom_location_id, group_id, site.subscription, site.resource_group)
    instances = [
        instance
        for instance in _arm_list(
            f"{group_id}/providers/Microsoft.IoTOperations/instances?api-version={api_version}", redact
        )
        if str((instance.get("extendedLocation") or {}).get("name", "")).casefold() == custom_location_id.casefold()
    ]
    if len(instances) != 1 or not isinstance(instances[0].get("id"), str):
        raise AssertionError(
            f"Site '{site_name}': {len(instances)} AIO instances use the custom location, not one."
        )
    instance_id = instances[0]["id"]
    templates = _arm_list(
        f"{instance_id}/akriConnectorTemplates?api-version={api_version}", (instance_id, *redact)
    )
    return [
        {
            str(endpoint.get("endpointType"))
            for endpoint in (template.get("properties") or {}).get("deviceInboundEndpointTypes") or []
            if isinstance(endpoint, dict)
        }
        for template in templates
        if str(template.get("name", "")).startswith(OPCUA_TEMPLATE_PREFIX)
    ]
