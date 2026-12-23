"""Live qualification for resource sets selected through site configuration."""

import copy
import json
import os
import subprocess
import uuid

import pytest

from siteops.results import RunResult
from siteops.sanitize import site_name_for_output
from tests.integration.conftest import (
    WORKSPACE_PATH,
    _assert_deployed,
    _resolve_or_fail,
)
from tests.integration.helpers.assertions import (
    assert_step_succeeded,
    site_names,
    skip_unless_health_is_reported,
)
from tests.integration.helpers.asset_probe import (
    AssetTopics,
    check_asset_routes,
    check_asset_telemetry,
)
from tests.integration.helpers.kube import (
    KubectlError,
    apply_manifest,
    dataflow_runtime_summary,
    delete_resource,
    get_pod_logs,
    text_for_output,
    wait_for_cr,
    wait_for_cr_health,
    wait_for_deployment_ready,
    wait_for_job_complete,
    wait_for_pod_phase,
    wait_for_service_endpoints,
)
from tests.integration.helpers.mqtt import mqtt_roundtrip_pod_manifest
from tests.integration.helpers.opcua import fail_unchained, record_restarts, simulator_sections
from tests.integration.helpers.releases import load_aio_release

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not os.environ.get("SITEOPS_TEST_KUBECONFIG"),
        reason="Resource-set sample qualification runs on the E2E cluster.",
    ),
]

_BASIC_MANIFEST = (
    WORKSPACE_PATH / "samples" / "resource-set-basic" / "manifest.yaml"
)
_ADVANCED_MANIFEST = (
    WORKSPACE_PATH / "samples" / "resource-set-composition" / "manifest.yaml"
)

_DEVICE_TYPE = "devices.namespaces.deviceregistry.microsoft.com"
_ASSET_TYPE = "assets.namespaces.deviceregistry.microsoft.com"
_ENDPOINT_TYPE = "dataflowendpoints.connectivity.iotoperations.azure.com"
_PROFILE_TYPE = "dataflowprofiles.connectivity.iotoperations.azure.com"
_DATAFLOW_TYPE = "dataflows.connectivity.iotoperations.azure.com"

_BASIC_DATAFLOW = "basic-routing"
_EXTERNAL_DEVICE = "external-opc-ua"
_MANAGED_DEVICE = "composition-opc-ua"
_MANAGED_OVEN = "composition-oven"
_MANAGED_BOILER = "composition-boiler"
_EXTERNAL_OVEN = "composition-external-oven"
# Each asset with the last segment of the topic its declaration publishes to.
_MANAGED_ASSETS = (
    (_MANAGED_OVEN, "oven"),
    (_MANAGED_BOILER, "boiler"),
    (_EXTERNAL_OVEN, "external-oven"),
)
_ADVANCED_ENDPOINT = "catalog-mqtt-out"
_ADVANCED_PROFILE = "catalog-profile"
_ADVANCED_DATAFLOW = "catalog-routing"

_SIMULATOR_DEPLOYMENT = "resource-set-opc-plc"
_SIMULATOR_SERVICE = "resource-set-opc-plc"
_SIMULATOR_TRUST_JOB = "resource-set-opc-plc-trust"
_SIMULATOR_SELECTOR = "app.kubernetes.io/component=resource-set-opc-plc"


@pytest.fixture(scope="module", autouse=True)
def record_simulator_restarts(aio_namespace, record_testsuite_property):
    """Record the simulator's restarts once this module's checks have run."""
    yield
    record_restarts(
        record_testsuite_property, _SIMULATOR_DEPLOYMENT, aio_namespace, _SIMULATOR_SELECTOR
    )


def _deploy_with_committed_sample_selection(
    orchestrator,
    selector,
    manifest_path,
    sample_site_name,
):
    if not selector:
        pytest.skip(
            "Resource-set sample qualification needs an explicit live-site "
            "selector. The committed sample sites carry placeholder identity."
        )

    manifest, sites = _resolve_or_fail(orchestrator, manifest_path, selector)
    if len(sites) != 1:
        pytest.fail(
            "Resource-set live qualification requires exactly one selected "
            "site because the assertions read one cluster."
        )
    sample_site = orchestrator.load_site(sample_site_name)
    sample_resource_sets = copy.deepcopy(
        sample_site.properties["resourceSets"]
    )
    for site in sites:
        site.properties["resourceSets"] = copy.deepcopy(sample_resource_sets)

    result = orchestrator.deploy(
        manifest_path=manifest_path,
        manifest=manifest,
        sites=sites,
    )
    return _assert_deployed(result, manifest_path.parent.name)


@pytest.fixture(scope="session")
def resource_set_basic_result(
    orchestrator,
    selector,
    aio_install_result,
):
    return _deploy_with_committed_sample_selection(
        orchestrator,
        selector,
        _BASIC_MANIFEST,
        "catalog-basic",
    )


@pytest.fixture(scope="session")
def resource_set_composition_result(
    orchestrator,
    selector,
    aio_install_result,
):
    return _deploy_with_committed_sample_selection(
        orchestrator,
        selector,
        _ADVANCED_MANIFEST,
        "catalog-composition",
    )


def _single_site_name(result: RunResult) -> str:
    names = site_names(result)
    assert len(names) == 1, (
        "Resource-set live qualification reads one cluster and therefore "
        "requires exactly one selected site."
    )
    return names[0]


def _delete_mqtt_clients(
    namespace: str, pod_names: tuple[str, ...], sa_name: str, *, quietly: bool = False
) -> None:
    """Delete the MQTT client pods and their service account, each on its own, so one that fails
    does not skip the rest. Quietly, a failed delete is left for the run's teardown, so cleanup
    cannot replace a failure on its way. Otherwise the first failure is raised once every delete was
    tried."""
    failure = None
    for kind, name in (*(("pod", pod_name) for pod_name in pod_names), ("serviceaccount", sa_name)):
        try:
            delete_resource(kind, name, namespace, wait=False)
        except (KubectlError, subprocess.TimeoutExpired, OSError) as error:
            failure = failure or error
    if failure is not None and not quietly:
        raise failure


def _asset_topics(site_name: str) -> tuple[AssetTopics, ...]:
    """Each asset's topic, and the topic `catalog-routing` republishes it to."""
    topics = []
    for asset, suffix in _MANAGED_ASSETS:
        source = f"azure-iot-operations/data/{site_name}/resource-set-composition/{suffix}"
        topics.append(AssetTopics(asset, source, f"catalog/{site_name}/{source}"))
    return tuple(topics)


class TestResourceSetBasicSample:
    """One selected set produces one healthy, observable dataflow."""

    def test_sample_steps_succeed(self, resource_set_basic_result):
        site_name = _single_site_name(resource_set_basic_result)
        assert_step_succeeded(
            resource_set_basic_result,
            site_name,
            "resolve-aio",
        )
        assert_step_succeeded(
            resource_set_basic_result,
            site_name,
            "dataflow-resources",
        )

    def test_dataflow_reports_available(
        self,
        resource_set_basic_result,
        aio_namespace,
        kubectl_available,
        orchestrator,
    ):
        site_name = _single_site_name(resource_set_basic_result)
        _, release = load_aio_release(
            orchestrator,
            site_name,
            WORKSPACE_PATH,
        )
        skip_unless_health_is_reported(release.get("aioApiVersion"))
        wait_for_cr_health(
            _DATAFLOW_TYPE,
            _BASIC_DATAFLOW,
            aio_namespace,
        )

    def test_unique_message_reaches_the_destination(
        self,
        resource_set_basic_result,
        aio_namespace,
        kubectl_available,
    ):
        site_name = _single_site_name(resource_set_basic_result)
        nonce = uuid.uuid4().hex
        source_topic = (
            f"azure-iot-operations/data/siteops-samples/basic/{nonce}"
        )
        destination_topic = f"siteops-samples/{site_name}/basic"
        payload = json.dumps(
            {"siteopsProbe": nonce},
            separators=(",", ":"),
        )
        suffix = nonce[:8]
        sa_name = f"resource-set-basic-{suffix}"
        pod_name = f"resource-set-basic-{suffix}"

        _delete_mqtt_clients(
            aio_namespace,
            (pod_name,),
            sa_name,
        )
        try:
            apply_manifest(
                mqtt_roundtrip_pod_manifest(
                    sa_name=sa_name,
                    pod_name=pod_name,
                    namespace=aio_namespace,
                    source_topic=source_topic,
                    destination_topic=destination_topic,
                    payload=payload,
                    wait_seconds=180,
                )
            )
            wait_for_pod_phase(pod_name, aio_namespace, timeout=240)
            received = get_pod_logs(pod_name, aio_namespace)
            if nonce not in received:
                raise AssertionError(
                    "The beginner roundtrip completed without the current "
                    "run's probe value."
                )
        except BaseException:
            _delete_mqtt_clients(aio_namespace, (pod_name,), sa_name, quietly=True)
            raise
        _delete_mqtt_clients(aio_namespace, (pod_name,), sa_name)


class TestResourceSetCompositionSample:
    """Inherited sets resolve to healthy provider and routing behavior."""

    def test_all_sample_steps_succeed(self, resource_set_composition_result):
        site_name = _single_site_name(resource_set_composition_result)
        for step_name in (
            "external-opc-ua-device",
            "external-opc-plc-simulator",
            "resolve-aio",
            "asset-resources",
            "dataflow-resources",
        ):
            assert_step_succeeded(
                resource_set_composition_result,
                site_name,
                step_name,
            )

    def test_external_and_managed_topology_projects(
        self,
        resource_set_composition_result,
        aio_namespace,
        kubectl_available,
    ):
        wait_for_job_complete(_SIMULATOR_TRUST_JOB, aio_namespace)
        external = wait_for_cr(
            _DEVICE_TYPE,
            _EXTERNAL_DEVICE,
            aio_namespace,
        )
        external_inbound = (
            external.get("spec", {})
            .get("endpoints", {})
            .get("inbound", {})
        )
        assert external_inbound.get("opc-ua-connector-0", {}).get(
            "endpointType"
        ) == "Microsoft.OpcUa"

        wait_for_cr(_DEVICE_TYPE, _MANAGED_DEVICE, aio_namespace)
        for asset_name, _ in _MANAGED_ASSETS:
            asset = wait_for_cr(_ASSET_TYPE, asset_name, aio_namespace)
            device_ref = asset.get("spec", {}).get("deviceRef", {})
            expected_device = (
                _EXTERNAL_DEVICE
                if asset_name == _EXTERNAL_OVEN
                else _MANAGED_DEVICE
            )
            assert device_ref.get("deviceName") == expected_device, (
                f"Asset '{asset_name}' did not project the device selected by "
                "the committed composition."
            )

        wait_for_cr(_ENDPOINT_TYPE, _ADVANCED_ENDPOINT, aio_namespace)
        wait_for_cr(_PROFILE_TYPE, _ADVANCED_PROFILE, aio_namespace)
        wait_for_cr(_DATAFLOW_TYPE, _ADVANCED_DATAFLOW, aio_namespace)

    def test_dataflow_reports_available(
        self,
        resource_set_composition_result,
        aio_namespace,
        kubectl_available,
        orchestrator,
    ):
        site_name = _single_site_name(resource_set_composition_result)
        _, release = load_aio_release(
            orchestrator,
            site_name,
            WORKSPACE_PATH,
        )
        skip_unless_health_is_reported(release.get("aioApiVersion"))
        wait_for_cr_health(
            _DATAFLOW_TYPE,
            _ADVANCED_DATAFLOW,
            aio_namespace,
            diagnostics=lambda: dataflow_runtime_summary(
                _ADVANCED_PROFILE,
                aio_namespace,
            ),
        )

    def test_every_asset_publishes_telemetry(
        self,
        resource_set_composition_result,
        aio_namespace,
        kubectl_available,
    ):
        """Each asset's own topic carries a nonempty message without the probe marker."""
        site_name = _single_site_name(resource_set_composition_result)
        try:
            wait_for_deployment_ready(
                _SIMULATOR_DEPLOYMENT,
                aio_namespace,
            )
        except (KubectlError, subprocess.TimeoutExpired, OSError) as error:
            closed, logs = simulator_sections(aio_namespace, _SIMULATOR_SELECTOR, site_name)
            fail_unchained(
                f"Site '{site_name_for_output(site_name)}': simulator deployment "
                f"`{_SIMULATOR_DEPLOYMENT}` in `{aio_namespace}` never became Ready.",
                closed,
                f"[Readiness wait]\n{text_for_output(str(error), site_name)}",
                logs,
            )
        wait_for_service_endpoints(
            _SIMULATOR_SERVICE,
            aio_namespace,
        )
        report = check_asset_telemetry(
            _asset_topics(site_name),
            aio_namespace,
            run_id=uuid.uuid4().hex[:8],
            profile_name=_ADVANCED_PROFILE,
        )
        if report:
            pytest.fail(report, pytrace=False)

    def test_every_asset_topic_is_routed_independently(
        self,
        resource_set_composition_result,
        aio_namespace,
        kubectl_available,
    ):
        """Each asset's routed topic carries the nonce the probe published to its own topic."""
        site_name = _single_site_name(resource_set_composition_result)
        report = check_asset_routes(
            _asset_topics(site_name),
            aio_namespace,
            run_id=uuid.uuid4().hex[:8],
            profile_name=_ADVANCED_PROFILE,
        )
        if report:
            pytest.fail(report, pytrace=False)
