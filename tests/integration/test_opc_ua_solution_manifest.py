"""Integration tests for the opc-ua-solution sample manifest."""

import json
import subprocess
import time

import pytest
import yaml

from siteops.results import RunStatus, SiteStatus
from siteops.sanitize import site_name_for_output
from tests.integration.conftest import WORKSPACE_PATH
from tests.integration.helpers.assertions import (
    assert_output_exists,
    assert_step_succeeded,
    find_step,
    site_names,
    site_results,
)
from tests.integration.helpers.azure import poll_az_observation, run_az
from tests.integration.helpers.eventhub import (
    CliTokenCredential,
    ReaderAccess,
    ReceiptCheck,
    ReceiptOutcome,
    asset_uuid,
    grant_reader,
    read_receipt,
    reader_access,
    receipt_failure,
    remove_reader,
)
from tests.integration.helpers.kube import (
    OPCUA_TEMPLATE_PREFIX,
    KubectlError,
    apply_manifest,
    cr_identity,
    delete_resource,
    error_category,
    get_pod_logs,
    kubectl_list,
    kubectl_object,
    list_pods,
    text_for_output,
    wait_for_deployment_ready,
    wait_for_pod_phase,
    wait_for_service_endpoints,
)
from tests.integration.helpers.mqtt import mqtt_subscriber_pod_manifest
from tests.integration.helpers.opcua import (
    connector_queries,
    fail_unchained,
    record_restarts,
    simulator_sections,
)
from tests.integration.helpers.releases import load_aio_release
from tests.integration.helpers.roles import (
    admitted_parameters,
    assert_content_names,
    content_grants,
    deployed_event_hubs_grant,
    published_failure,
)

pytestmark = [pytest.mark.integration]

OPC_UA_SOLUTION_MANIFEST = WORKSPACE_PATH / "samples" / "opc-ua-solution" / "manifest.yaml"

# The simulator manifest applied by the opc-plc-simulator step
# (samples/opc-ua-solution/opc-plc-simulator.k8s, a copy recorded in
# upstream-files.yaml). The names below are fixed by that copy and would only
# change when the copy is updated to another upstream commit.
SIMULATOR_DEPLOYMENT_NAME = "opc-plc-000000"
SIMULATOR_SERVICE_NAME = "opcplc-000000"
SIMULATOR_SELECTOR = "app.kubernetes.io/component=opcplc-000000"
# A kubectl read that fails, cannot start or does not finish.
_READ_ERRORS = (KubectlError, subprocess.TimeoutExpired, OSError)
UPSTREAM_FILES = WORKSPACE_PATH.parent.parent / "upstream-files.yaml"
SIMULATOR_COPY = "workspaces/iot-operations/samples/opc-ua-solution/opc-plc-simulator.k8s"

# The oven asset / device / dataflow names are stamped by
# samples/opc-ua-solution/template.bicep.
OVEN_ASSET_NAME = "oven"
OVEN_DEVICE_NAME = "opc-ua-connector"
OVEN_DATAFLOW_NAME = "opc-ua-solution-oven-dataflow"
OVEN_MQTT_TOPIC = "azure-iot-operations/data/oven"
EXPECTED_OVEN_DATA_KEYS = {"Temperature", "EnergyUse", "Weight"}

# From this AIO API generation onward the OPC UA supervisor serves an asset only
# after it adopts a `ConnectorTemplate`. A release deploys one when its
# configuration declares a connector version. Earlier generations ship the
# connector statically, which is the path the telemetry assertion covers.
TEMPLATE_MANAGED_API_VERSION = "2026-07-01"

# The schema registry API version that templates/deps/schema-registry.bicep deploys.
SCHEMA_REGISTRY_API_VERSION = "2025-10-01"

# Releases whose oven telemetry does not reach the broker, so the telemetry test
# skips them. The schema registry check still runs on them.
TELEMETRY_EXCLUDED_RELEASES = {
    "2603": (
        "AIO release 2603 leaves the oven asset and its inbound endpoint without "
        "health, and its telemetry does not reach the broker, while the connector "
        "still registers its schema. Release 2604 fixes connector health "
        "retransmission and a connector startup timeout."
    ),
}

# Releases whose schema registry lists no connector schema, so the schema
# registry check skips them.
_AIO_1_2_SCHEMA_REASON = (
    "AIO 1.2 releases 2512 and 2602 list no schemas in the schema registry "
    "after the solution deploys. Release 2602 lists none with the Contributor "
    "role either, so the narrower role is not the cause. Releases 2603 and "
    "2609 list a schema."
)
SCHEMA_EXCLUDED_RELEASES = {
    "2512": _AIO_1_2_SCHEMA_REASON,
    "2602": _AIO_1_2_SCHEMA_REASON,
}


def _release_config(orchestrator, site_name: str) -> dict:
    """The release configuration the deployment reads for one site."""
    _, data = load_aio_release(orchestrator, site_name, WORKSPACE_PATH)
    return data


def _aio_release(orchestrator, site_name: str) -> str:
    """The AIO release the site selects."""
    release, _ = load_aio_release(orchestrator, site_name, WORKSPACE_PATH)
    return str(release)


def _aio_api_version(orchestrator, site_name: str) -> str:
    """The AIO control-plane API version the site's release declares.

    A release that declares no version is a workspace defect rather than an
    older generation, so it is reported here. Defaulting instead would silently
    pick a branch, and the quiet choice is the one that spends the subscribe
    budget waiting for data that may never arrive.
    """
    data = _release_config(orchestrator, site_name)
    api_version = str(data.get("aioApiVersion") or "")
    assert api_version, (
        f"Site '{site_name}': its release declares no `aioApiVersion`, which "
        "every release config supplies and the AIO templates require."
    )
    return api_version


def _opcua_connector_version(orchestrator, site_name: str) -> str:
    """The connector version whose presence enables the template-managed path."""
    data = _release_config(orchestrator, site_name)
    release_configuration = data.get("aioReleaseConfiguration") or {}
    connector_configuration = (
        release_configuration.get("resources", {})
        .get("opcUaConnector", {})
    )
    return str(connector_configuration.get("version") or "")


def _recorded_simulator_image() -> str:
    """The OPC PLC image, with tag and digest, that `upstream-files.yaml` records for the copy."""
    record = yaml.safe_load(UPSTREAM_FILES.read_text(encoding="utf-8"))
    [entry] = [item for item in record["files"] if item["path"] == SIMULATOR_COPY]
    [image] = [
        change["to"] for change in entry["modifications"]["images"] if "/opc-plc:" in change["to"]
    ]
    return image


def _telemetry_skip_reason(orchestrator, site_name: str) -> str | None:
    """Why the Site's release sends no oven telemetry, or `None` when it does."""
    release = _aio_release(orchestrator, site_name)
    if release in TELEMETRY_EXCLUDED_RELEASES:
        return TELEMETRY_EXCLUDED_RELEASES[release]
    api_version = _aio_api_version(orchestrator, site_name)
    if api_version >= TEMPLATE_MANAGED_API_VERSION and not _opcua_connector_version(
        orchestrator, site_name
    ):
        return (
            "Release 2607 uses the template-managed connector without a "
            "release-provided ConnectorTemplate, a documented limitation, "
            "so no telemetry is expected."
        )
    return None


@pytest.fixture(scope="module")
def event_hub_readers(orchestrator, opc_ua_solution_result):
    """Read access on the event hub of each Site that sends telemetry.

    `TestOpcUaSolutionEventHubReader` runs early and grants it, so the role
    takes effect while the other checks run. A failed grant is kept as its
    message for the tests to report. Teardown removes the role assignment and
    the consumer group.
    """
    credential = CliTokenCredential()
    readers: dict[str, ReaderAccess | str] = {}
    attempted: list[ReaderAccess] = []
    for name in site_names(opc_ua_solution_result):
        if _telemetry_skip_reason(orchestrator, name):
            continue
        site = orchestrator.load_site(name)
        step = find_step(opc_ua_solution_result, name, "opc-ua-solution")
        event_hub = assert_output_exists(step, "eventHub")
        namespace_id = (
            f"/subscriptions/{site.subscription}/resourceGroups/{site.resource_group}"
            f"/providers/Microsoft.EventHub/namespaces/{event_hub['namespace']}"
        )
        try:
            access = reader_access(namespace_id, event_hub["name"], credential)
        except RuntimeError as error:
            readers[name] = text_for_output(f"Event Hub reader not set up. {error}", name)
            continue
        attempted.append(access)
        try:
            grant_reader(access)
            readers[name] = access
        except RuntimeError as error:
            readers[name] = text_for_output(str(error), name)
    yield readers
    errors = []
    for access in attempted:
        try:
            remove_reader(access)
        except RuntimeError as error:
            errors.append(str(error))
    assert not errors, f"The Event Hub reader was not removed: {' '.join(errors)}"


@pytest.fixture(scope="module", autouse=True)
def record_simulator_restarts(aio_namespace, record_testsuite_property):
    """Record the simulator's restarts once this module's checks have run."""
    yield
    record_restarts(
        record_testsuite_property, SIMULATOR_DEPLOYMENT_NAME, aio_namespace, SIMULATOR_SELECTOR
    )


def _schema_count(registry_id: str, timeout: float) -> int:
    """The number of schemas on the first page of one registry's listing.

    Reads with core Azure CLI, so the runner needs no CLI extension. The
    registry ID is redacted from any error, and the raw response is never
    reported.
    """
    proc = run_az(
        [
            "az",
            "rest",
            "--method",
            "get",
            "--url",
            f"{registry_id}/schemas?api-version={SCHEMA_REGISTRY_API_VERSION}",
            "-o",
            "json",
        ],
        timeout=timeout,
        redact=(registry_id,),
    )
    try:
        listing = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError("The schema registry listing was not valid JSON.") from None
    schemas = listing.get("value") if isinstance(listing, dict) else None
    if not isinstance(schemas, list):
        raise AssertionError("The schema registry listing has no `value` list.")
    return len(schemas)


class TestOpcUaSolutionDeployment:
    """Validate that samples/opc-ua-solution/manifest.yaml deploys successfully."""

    def test_no_failures(self, opc_ua_solution_result):
        assert opc_ua_solution_result.status is RunStatus.SUCCEEDED

    def test_all_sites_succeeded(self, opc_ua_solution_result):
        for site in site_results(opc_ua_solution_result):
            assert site.status is SiteStatus.SUCCEEDED, (
                f"Site '{site_name_for_output(site.target)}' did not succeed: "
                f"{text_for_output(str(site.failure_reason()), site.target)}"
            )

    def test_opc_ua_solution_step_succeeds(self, opc_ua_solution_result):
        for name in site_names(opc_ua_solution_result):
            assert_step_succeeded(opc_ua_solution_result, name, "opc-ua-solution")

    def test_event_hub_outputs(self, opc_ua_solution_result):
        """Dataflow destination must be reachable. Surface the Event Hub
        name/namespace that downstream consumers (e.g., tests, dashboards)
        key off. Catches template regressions where the output object
        shape changes silently."""
        for name in site_names(opc_ua_solution_result):
            step = assert_step_succeeded(opc_ua_solution_result, name, "opc-ua-solution")
            event_hub = assert_output_exists(step, "eventHub")
            assert isinstance(event_hub, dict), (
                f"Site '{site_name_for_output(name)}': eventHub output is not an object, "
                f"but {type(event_hub).__name__}."
            )
            for key in ("name", "namespace"):
                assert event_hub.get(key), (
                    f"Site '{site_name_for_output(name)}': eventHub.{key} missing "
                    f"(keys: {sorted(event_hub.keys())})"
                )

    def test_resolved_extension_name_output(self, opc_ua_solution_result):
        for name in site_names(opc_ua_solution_result):
            step = assert_step_succeeded(opc_ua_solution_result, name, "opc-ua-solution")
            assert_output_exists(step, "resolvedExtensionName")


class TestOpcUaSolutionEventHubReader:
    """The identity running the tests can read the sample's event hub.

    Runs early, so the role takes effect before the Event Hub receipt check in
    `TestOpcUaSolutionDataFlowing` reads. A grant also shows that the identity
    may assign Azure Event Hubs Data Receiver, which a constrained role
    assignment condition has to list.
    """

    def test_reader_role_is_granted(self, event_hub_readers):
        if not event_hub_readers:
            pytest.skip("No Site under test sends oven telemetry, so none needs a reader.")
        for name, access in event_hub_readers.items():
            assert isinstance(access, ReaderAccess), f"Site '{site_name_for_output(name)}': {access}"


class TestOpcUaSolutionRoleAssignment:
    """The sample's Azure Event Hubs Data Sender keeps the name it had before the role skips existed.

    Another name would make a redeploy of an existing sample fail with
    `RoleAssignmentExists`.
    """

    def test_the_sender_role_keeps_its_deterministic_name(
        self, orchestrator, aio_install_result, opc_ua_solution_result
    ):
        with published_failure("The sample role name check"):
            checked = 0
            for name in site_names(opc_ua_solution_result):
                grant = deployed_event_hubs_grant(name, aio_install_result, opc_ua_solution_result)
                grants = content_grants([grant], admitted_parameters(orchestrator, name))
                assert_content_names(grants, name)
                checked += len(grants)
        if not checked:
            pytest.skip("The Sites under test skip the sample's role.")


class TestOpcUaSolutionSimulator:
    """Validate that the opc-plc-simulator step deploys successfully.

    The simulator is part of the sample's core layer and runs unconditionally
    when the sample is deployed.
    """

    def test_simulator_succeeds(self, opc_ua_solution_result):
        for name in site_names(opc_ua_solution_result):
            assert_step_succeeded(
                opc_ua_solution_result,
                name,
                "opc-plc-simulator",
            )


class TestOpcUaSolutionIdempotency:
    """Validate that re-deploying produces the same results."""

    def test_redeploy_preserves_outputs(
        self, orchestrator, selector, opc_ua_solution_result
    ):
        """Event Hub name and namespace stay stable across redeploys.

        Both are derived from configuration, so this catches a rename or a
        relocation rather than a recreate. The projected dataflow below is what
        shows the AIO resources survived.
        """
        result2 = orchestrator.deploy(
            manifest_path=OPC_UA_SOLUTION_MANIFEST,
            selector=selector,
        )
        assert result2.status is RunStatus.SUCCEEDED

        for name in site_names(opc_ua_solution_result):
            step1 = find_step(opc_ua_solution_result, name, "opc-ua-solution")
            step2 = find_step(result2, name, "opc-ua-solution")
            eh1 = assert_output_exists(step1, "eventHub")
            eh2 = assert_output_exists(step2, "eventHub")
            # A key that one output lacks differs from one it holds as null.
            missing = object()
            changed = sorted(
                key for key in {*eh1, *eh2} if eh1.get(key, missing) != eh2.get(key, missing)
            ) if isinstance(eh1, dict) and isinstance(eh2, dict) else ["eventHub"]
            # A plain comparison would print both outputs, so a change names only its keys.
            if eh1 != eh2:
                pytest.fail(
                    f"Site '{site_name_for_output(name)}': eventHub output changed on redeploy "
                    f"in {changed}."
                )

    def test_redeploy_does_not_recreate_the_projected_dataflow(
        self, orchestrator, selector, opc_ua_solution_result, aio_namespace, kubectl_available
    ):
        """The dataflow survives a second deploy as the same cluster object.

        The deploy's own outputs echo configuration both runs read, so they
        cannot show this. `metadata.uid` is assigned when Kubernetes creates the
        object and kept for its lifetime, so an unchanged uid is what separates
        a reconcile from a delete and recreate. A recreate drops data in flight
        and still reports a successful deploy.

        Scoped to the dataflow because its namespace is the one the projection
        assertions in this module already read. The asset and device are looked
        up across namespaces elsewhere, so they are not asserted here.
        """
        before = cr_identity(
            "dataflows.connectivity.iotoperations.azure.com",
            OVEN_DATAFLOW_NAME,
            aio_namespace,
        )

        result2 = orchestrator.deploy(
            manifest_path=OPC_UA_SOLUTION_MANIFEST,
            selector=selector,
        )
        assert result2.status is RunStatus.SUCCEEDED

        after = cr_identity(
            "dataflows.connectivity.iotoperations.azure.com",
            OVEN_DATAFLOW_NAME,
            aio_namespace,
        )
        assert after == before, (
            f"Dataflow '{OVEN_DATAFLOW_NAME}' was recreated by the redeploy "
            f"rather than reconciled. Before: {before}. After: {after}."
        )


class TestOpcUaSolutionCrossManifestJoin:
    """Validate the sample resolves to the AIO instance produced by this
    run's aio-install, not some pre-existing instance in the resource
    group. Closes a class of "wrong-target" defects that per-manifest
    tests cannot see.
    """

    def test_resolved_extension_matches_install(
        self, aio_install_result, opc_ua_solution_result
    ):
        """The sample's resolved AIO Arc extension name must equal the
        name the install just produced. A mismatch means the sample
        resolved to a different AIO instance and any subsequent
        assertions about deployment correctness are off-target."""
        for name in site_names(opc_ua_solution_result):
            sample_step = find_step(opc_ua_solution_result, name, "opc-ua-solution")
            install_step = find_step(aio_install_result, name, "aio-instance")

            sample_ext = assert_output_exists(sample_step, "resolvedExtensionName")
            install_ext = assert_output_exists(install_step, "aioExtension")
            install_ext_name = (
                install_ext.get("name") if isinstance(install_ext, dict) else None
            )

            keys = sorted(install_ext) if isinstance(install_ext, dict) else []
            assert install_ext_name, (
                f"Site '{site_name_for_output(name)}': aio-install aio-instance.aioExtension has no "
                f"`name` field (keys: {keys})"
            )
            if sample_ext != install_ext_name:
                pytest.fail(f"Site '{site_name_for_output(name)}': " + text_for_output(
                    f"opc-ua-solution.resolvedExtensionName "
                    f"({sample_ext!r}) does not match aio-install's "
                    f"aio-instance.aioExtension.name ({install_ext_name!r}). "
                    f"The sample resolved to a different AIO instance.",
                    name,
                ))


def _wait_for_simulator(namespace: str, site_name: str) -> dict:
    """The simulator's Deployment once its rollout is complete, or a failure that shows its state."""
    try:
        return wait_for_deployment_ready(
            SIMULATOR_DEPLOYMENT_NAME,
            namespace,
            min_ready_replicas=1,
            timeout=300,
            interval=10,
        )
    except _READ_ERRORS as e:
        closed, logs = simulator_sections(namespace, SIMULATOR_SELECTOR, site_name)
        fail_unchained(
            f"Site '{site_name_for_output(site_name)}': simulator deployment "
            f"`{SIMULATOR_DEPLOYMENT_NAME}` in `{namespace}` never became Ready.",
            closed,
            f"[Readiness wait]\n{text_for_output(str(e), site_name)}",
            logs,
        )


class TestOpcUaSolutionSimulatorRuntime:
    """Validate the OPC PLC simulator is actually running on the cluster.

    The base `TestOpcUaSolutionSimulator` only confirms the kubectl apply
    step returned OK. A successful apply does not guarantee the pod
    became Ready (image pull, cert-manager Issuer, projected volume, or
    selector typos can all leave the apply 'green' but the simulator
    down). These tests close that gap.
    """

    def test_simulator_deployment_ready(
        self, opc_ua_solution_result, aio_namespace, kubectl_available
    ):
        """The opc-plc-000000 Deployment must finish its rollout with `readyReplicas` >= 1."""
        for name in site_names(opc_ua_solution_result):
            _wait_for_simulator(aio_namespace, name)

    def test_simulator_service_has_endpoints(
        self, opc_ua_solution_result, aio_namespace, kubectl_available
    ):
        """The opcplc-000000 Service selector must resolve to >=1 ready pod
        endpoint. A Service with zero endpoints means the AIO OPC UA
        connector can resolve the DNS name but every TCP connect refuses.

        Short poll absorbs the EndpointSlice controller's propagation
        lag after the deployment becomes Ready.
        """
        for name in site_names(opc_ua_solution_result):
            try:
                wait_for_service_endpoints(
                    SIMULATOR_SERVICE_NAME,
                    aio_namespace,
                    min_addresses=1,
                    timeout=60,
                    interval=2,
                )
            except TimeoutError as e:
                fail_unchained(
                    f"Site '{site_name_for_output(name)}': Service `{SIMULATOR_SERVICE_NAME}` in "
                    f"`{aio_namespace}` never got a Ready endpoint. The "
                    f"Service selector does not match any Running+Ready "
                    f"pods. {text_for_output(str(e), name)}"
                )

    def test_simulator_runs_the_recorded_image(
        self, opc_ua_solution_result, aio_namespace, kubectl_available
    ):
        """The simulator runs the OPC PLC image recorded for the workspace copy.

        The upstream manifest uses `opc-plc:latest`. A Deployment and running
        pods with the recorded tag and digest show that the step applied the
        copy that the workspace carries. A pod of an earlier version that is still
        shutting down after the rollout is left out.
        """
        expected = _recorded_simulator_image()
        for name in site_names(opc_ua_solution_result):
            deployment = _wait_for_simulator(aio_namespace, name)
            spec = deployment.get("spec", {})
            template = [
                container.get("image")
                for container in spec.get("template", {}).get("spec", {}).get("containers", [])
            ]
            labels = spec.get("selector", {}).get("matchLabels", {})
            assert labels, f"Site '{site_name_for_output(name)}': the simulator Deployment has no label selector."
            running = [
                [container.get("image") for container in pod.get("spec", {}).get("containers", [])]
                for pod in list_pods(
                    aio_namespace,
                    label_selector=",".join(f"{key}={value}" for key, value in sorted(labels.items())),
                )
                if pod.get("status", {}).get("phase") == "Running"
                and not pod.get("metadata", {}).get("deletionTimestamp")
            ]
            assert template == [expected], (
                f"Site '{site_name_for_output(name)}': the simulator Deployment uses {template}, not the "
                f"recorded {expected}."
            )
            assert running and all(images == [expected] for images in running), (
                f"Site '{site_name_for_output(name)}': the running simulator pods use {running}, not the "
                f"recorded {expected}."
            )


class TestOpcUaSolutionDataflowRuntime:
    """Validate the dataflow CR projected from ARM is healthy on the cluster.

    The Bicep step succeeding only means ARM accepted the PUT. The
    custom-location-backed projection to a cluster-side dataflow CR is
    where misconfiguration (e.g., endpoint authentication problems)
    surfaces. Status schema is intentionally release-version-tolerant:
    we assert the CR exists and is not in an obviously-failed phase.
    """

    def test_dataflow_cr_present_on_cluster(
        self, opc_ua_solution_result, aio_namespace, kubectl_available
    ):
        for name in site_names(opc_ua_solution_result):
            try:
                dataflow = kubectl_object(
                    [
                        "get",
                        "dataflows.connectivity.iotoperations.azure.com",
                        OVEN_DATAFLOW_NAME,
                        "-n",
                        aio_namespace,
                    ]
                )
            except KubectlError as e:
                fail_unchained(
                    f"Site '{site_name_for_output(name)}': dataflow CR `{OVEN_DATAFLOW_NAME}` not "
                    f"retrievable in `{aio_namespace}` ({error_category(e)})."
                )
            mode = dataflow.get("spec", {}).get("mode")
            assert mode == "Enabled", (
                f"Site '{site_name_for_output(name)}': dataflow `{OVEN_DATAFLOW_NAME}` is not "
                f"Enabled (mode={mode!r})."
            )


class TestOpcUaConnectorTemplate:
    """Validate the template required by supervisor-managed connectors."""

    def test_connector_template_present_on_cluster(
        self, opc_ua_solution_result, aio_namespace, kubectl_available, orchestrator
    ):
        checked = 0
        for name in site_names(opc_ua_solution_result):
            if not _opcua_connector_version(orchestrator, name):
                continue
            try:
                templates = kubectl_list(
                    [
                        "get",
                        "connectortemplates.akri.iotoperations.azure.com",
                        "-n",
                        aio_namespace,
                    ]
                )
            except KubectlError as e:
                fail_unchained(
                    f"Site '{site_name_for_output(name)}': connector templates not retrievable in "
                    f"`{aio_namespace}` ({error_category(e)})."
                )
            names = [
                item.get("metadata", {}).get("name", "")
                for item in templates["items"]
            ]
            matching = [
                value
                for value in names
                if value.startswith(OPCUA_TEMPLATE_PREFIX)
            ]
            assert matching, (
                f"Site '{site_name_for_output(name)}': no OPC UA connector template is present in "
                f"`{aio_namespace}`. The cluster reports {len(names)} connector "
                "template(s), none for OPC UA."
            )
            checked += 1

        if checked == 0:
            pytest.skip(
                "No site under test declares an OPC UA connector version, so "
                "none deploys a connector template."
            )


class TestOpcUaSolutionDataFlowing:
    """Prove data flows from the simulator through the AIO MQTT broker to the Event Hub.

    Subscribes to the oven dataset's MQTT topic via an ephemeral pod and
    asserts at least one message arrives with the expected oven schema.
    Proves the upstream half of the data path: simulator → OPC UA
    connector → broker. The Event Hub receipt check then proves the
    dataflow's egress: a fresh event from the Site's oven asset reaches the
    sample's Event Hub. The connector's schema is also checked in the Site's
    schema registry.

    Earlier releases deploy the connector statically. Template-managed
    releases run when their release configuration declares the connector
    version. `samples/opc-ua-solution/README.md` links the Microsoft issue
    explaining why release 2607 has neither path, so that site is skipped
    without spending the subscribe budget. The telemetry and receipt tests
    also skip the releases in `TELEMETRY_EXCLUDED_RELEASES`, and the schema
    check still runs on them. The schema check skips the releases in
    `SCHEMA_EXCLUDED_RELEASES`.
    """

    SA_NAME = "scalekit-mqtt-test-client"
    POD_NAME = "scalekit-mqtt-test-client"
    # Wall-clock budgets. The OPC UA connector cold-start can take several
    # minutes after the asset is created: AIO operator reconciles, connector
    # pod schedules, connector establishes the OPC UA session, polling
    # warms up, then the first MQTT publish lands. Empirically 2603 needs
    # more than 180s on the first deploy. 360s for mosquitto_sub -W gives
    # comfortable headroom. POD_TIMEOUT_SECONDS must exceed it to leave
    # room for apk install plus pod scheduling.
    SUBSCRIBE_WAIT_SECONDS = 360
    POD_TIMEOUT_SECONDS = 600
    # The connector writes its schema asynchronously. The telemetry test runs
    # first, so the connector is already sampling when the schema read starts.
    SCHEMA_WAIT_SECONDS = 180
    SCHEMA_POLL_SECONDS = 10
    # The receipt check runs last, after the reader role was granted early in
    # this module and after the telemetry test saw data at the broker.
    EVENT_HUB_WAIT_SECONDS = 300
    # A failure reports the subscriber log's last lines, masked, after the simulator's closed state.
    SUBSCRIBER_LOG_LINES = 40

    def test_oven_telemetry_observed_on_mqtt(
        self, opc_ua_solution_result, aio_namespace, kubectl_available, orchestrator
    ):
        checked = 0
        skip_reasons: list[str] = []
        for name in site_names(opc_ua_solution_result):
            reason = _telemetry_skip_reason(orchestrator, name)
            if reason:
                skip_reasons.append(reason)
                continue
            manifest = mqtt_subscriber_pod_manifest(
                sa_name=self.SA_NAME,
                pod_name=self.POD_NAME,
                namespace=aio_namespace,
                topic=OVEN_MQTT_TOPIC,
                wait_seconds=self.SUBSCRIBE_WAIT_SECONDS,
            )
            # Best-effort cleanup of any residue from a previous attempt
            # (e.g., a prior failed test left the pod behind).
            # One that still runs can use its 30 second grace period to stop.
            delete_resource("pod", self.POD_NAME, aio_namespace, timeout=90)
            try:
                apply_manifest(manifest)
                # Wait briefly for the API server to project the pod and
                # for the kubelet to schedule it. The MQTT wait itself
                # happens INSIDE the pod (apk add + mosquitto_sub -W).
                time.sleep(5)
                try:
                    wait_for_pod_phase(
                        self.POD_NAME,
                        aio_namespace,
                        target_phases=("Succeeded",),
                        failure_phases=("Failed",),
                        timeout=self.POD_TIMEOUT_SECONDS,
                        interval=10,
                    )
                except (RuntimeError, *_READ_ERRORS) as e:
                    # Each diagnostic read stands alone, so one that fails leaves the others.
                    try:
                        log = get_pod_logs(
                            self.POD_NAME, aio_namespace, tail=self.SUBSCRIBER_LOG_LINES
                        )
                        logs = text_for_output(log, name) or "(empty)"
                    except _READ_ERRORS as read_error:
                        logs = f"(subscriber log unavailable: {error_category(read_error)})"
                    closed, simulator_logs = simulator_sections(
                        aio_namespace, SIMULATOR_SELECTOR, name
                    )
                    queries = connector_queries(
                        OVEN_ASSET_NAME, OVEN_DATAFLOW_NAME, aio_namespace, OVEN_DEVICE_NAME, name
                    )
                    fail_unchained(
                        f"Site '{site_name_for_output(name)}': MQTT subscriber pod did not Succeed.",
                        closed,
                        f"[Subscriber wait]\n{text_for_output(str(e), name)}",
                        f"Subscriber pod logs:\n{logs}",
                        f"OPC UA connector diagnostic:\n{queries}",
                        simulator_logs,
                    )
                logs = get_pod_logs(self.POD_NAME, aio_namespace).strip()
                assert logs, (
                    f"Site '{site_name_for_output(name)}': MQTT subscriber pod produced no output. "
                    f"mosquitto_sub exited Succeeded but logged nothing."
                )
                # mosquitto_sub -C 1 emits exactly one payload line. Some
                # AIO connector versions inject trailing whitespace.
                first_line = next(
                    (line for line in logs.splitlines() if line.strip()), ""
                )
                try:
                    # A log read puts U+FFFD in place of a byte that is not UTF-8, which JSON would accept. The oven's
                    # payload holds numbers, so it never holds that character itself.
                    if "\ufffd" in first_line:
                        raise ValueError("it holds U+FFFD, which stands for a byte that is not UTF-8")
                    payload = json.loads(first_line)
                except ValueError as e:
                    fail_unchained(
                        f"Site '{site_name_for_output(name)}': MQTT payload is not valid JSON: {e}. "
                        f"First line: {text_for_output(repr(first_line), name)}"
                    )
                observed_keys = set(payload.keys()) if isinstance(payload, dict) else set()
                shared = observed_keys & EXPECTED_OVEN_DATA_KEYS
                assert shared, (
                    f"Site '{site_name_for_output(name)}': MQTT payload carries none of the "
                    f"expected oven data points. Expected any of "
                    f"{sorted(EXPECTED_OVEN_DATA_KEYS)}, observed {len(observed_keys)} other keys."
                )
            except BaseException:
                # A cleanup that fails must not replace the failure already on its way.
                self._delete_subscriber(aio_namespace, quietly=True)
                raise
            self._delete_subscriber(aio_namespace)
            checked += 1

        if checked == 0:
            pytest.skip(" ".join(dict.fromkeys(skip_reasons)))

    def _delete_subscriber(self, namespace: str, *, quietly: bool = False) -> None:
        """Delete the subscriber pod and its service account. Quietly, each delete is tried
        and a failed one is left for the run's teardown."""
        for kind, name in (("pod", self.POD_NAME), ("serviceaccount", self.SA_NAME)):
            try:
                delete_resource(kind, name, namespace)
            except _READ_ERRORS:
                if not quietly:
                    raise

    def test_the_schema_registry_accepts_a_write_after_deployment(
        self, aio_install_result, opc_ua_solution_result, orchestrator
    ):
        """Smoke evidence that a schema reaches the Site's schema registry.

        The connector for OPC UA creates a schema for each asset source, and
        AIO stores it through the AIO extension's identity. Each run creates a
        new registry, so a listed schema shows that a write to it succeeded.
        It does not identify the connector's schema, and it does not prove
        which role assignment authorized the write. Sites without a running
        connector are skipped, as above, and so are the releases in
        `SCHEMA_EXCLUDED_RELEASES`.
        """
        checked = 0
        skip_reasons: list[str] = []
        for name in site_names(opc_ua_solution_result):
            release = _aio_release(orchestrator, name)
            if release in SCHEMA_EXCLUDED_RELEASES:
                skip_reasons.append(SCHEMA_EXCLUDED_RELEASES[release])
                continue
            api_version = _aio_api_version(orchestrator, name)
            connector_version = _opcua_connector_version(orchestrator, name)
            if api_version >= TEMPLATE_MANAGED_API_VERSION and not connector_version:
                skip_reasons.append(
                    "A release without an OPC UA connector version runs no "
                    "connector, so no connector schema is expected."
                )
                continue
            install_step = find_step(aio_install_result, name, "schema-registry")
            registry = assert_output_exists(install_step, "schemaRegistry")
            registry_id = registry.get("id") if isinstance(registry, dict) else None
            assert registry_id, (
                f"Site '{site_name_for_output(name)}': aio-install schema-registry.schemaRegistry has "
                "no `id` field."
            )

            try:
                count, last_error = poll_az_observation(
                    lambda timeout: _schema_count(registry_id, timeout),
                    budget_seconds=self.SCHEMA_WAIT_SECONDS,
                    interval_seconds=self.SCHEMA_POLL_SECONDS,
                )
            except RuntimeError as error:
                reason = text_for_output(str(error), name).rstrip(".")
                fail_unchained(
                    f"Site '{site_name_for_output(name)}': the schema registry could not be read: "
                    f"{reason}."
                )

            if not count:
                observation = (
                    "could not be read" if count is None else f"listed {count} schemas"
                )
                detail = (
                    f" Last read error: {text_for_output(last_error, name).rstrip('.')}."
                    if last_error else ""
                )
                pytest.fail(
                    f"Site '{site_name_for_output(name)}': after {self.SCHEMA_WAIT_SECONDS}s the schema "
                    f"registry {observation}.{detail} Check the connector's status "
                    "and the AIO extension's role on the registry."
                )
            checked += 1

        if checked == 0:
            pytest.skip(" ".join(dict.fromkeys(skip_reasons)))

    def test_oven_telemetry_reaches_the_event_hub(
        self,
        opc_ua_solution_result,
        opc_ua_solution_started_at,
        event_hub_readers,
        orchestrator,
        record_property,
    ):
        """A fresh event from the Site's oven asset reaches the sample's Event Hub.

        Reads through the harness's own consumer group from the time this run
        started deploying the sample, so an event from an earlier run cannot
        pass. An event counts only when a connector property names the UUID
        that Azure Device Registry gave this Site's asset, so an event from
        another Site cannot pass either. The JUnit property
        `event_hub_receipt` records counts, timestamps and property names. A
        failure names its outcome: not observed, access denied, unreachable or
        reader not set up. A deployment failure errors in the fixture before
        this test runs.
        """
        if not event_hub_readers:
            reasons = [
                _telemetry_skip_reason(orchestrator, name)
                for name in site_names(opc_ua_solution_result)
            ]
            pytest.skip(" ".join(dict.fromkeys(reason for reason in reasons if reason)))
        for name, access in event_hub_readers.items():
            label = site_name_for_output(name)
            if not isinstance(access, ReaderAccess):
                pytest.fail(f"Site '{label}': {access}")
            resolve = find_step(opc_ua_solution_result, name, "resolve-aio")
            adr_namespace_id = assert_output_exists(resolve, "adrNamespaceResourceId")
            check = ReceiptCheck(
                started_at=opc_ua_solution_started_at,
                asset_uuid=asset_uuid(f"{adr_namespace_id}/assets/{OVEN_ASSET_NAME}"),
            )
            read_receipt(access, check, wait_seconds=self.EVENT_HUB_WAIT_SECONDS)
            record_property("event_hub_receipt", json.dumps(check.evidence(), sort_keys=True))
            if check.outcome is not ReceiptOutcome.RECEIVED:
                pytest.fail(
                    f"Site '{label}': {receipt_failure(check, self.EVENT_HUB_WAIT_SECONDS)}"
                )
