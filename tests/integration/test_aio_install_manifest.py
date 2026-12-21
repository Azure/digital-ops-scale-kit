"""Integration tests for the aio-install.yaml manifest."""

import json
import os
import time

import pytest
import yaml

from siteops.results import RunStatus, SiteStatus
from siteops.step_reports import step_warnings
from tests.integration.conftest import WORKSPACE_PATH
from tests.integration.helpers.assertions import (
    assert_output_exists,
    assert_same_resource_id,
    assert_step_skipped,
    assert_step_succeeded,
    find_step,
    site_names,
    site_results,
)
from tests.integration.helpers.azure import run_az
from tests.integration.helpers.kube import is_pod_ready, list_opcua_connector_templates, list_pods
from tests.integration.helpers.releases import (
    EXTENSION_API_VERSION,
    installed_aio_version,
    load_aio_release,
    opcua_connector_endpoint_types,
    opcua_endpoint_types,
    release_notices,
)
from tests.integration.helpers.roles import (
    admitted_parameters,
    assert_content_names,
    content_grants,
    deployed_install_grants,
    published_failure,
)

pytestmark = [pytest.mark.integration]

SECURITY_PKI_APPLICATION_URI = "connectors.values.securityPki.applicationUri"
SECURITY_PKI_SUBJECT_NAME = "connectors.values.securityPki.subjectName"


def _extension_configuration_keys(extension_id: str) -> set[str]:
    """Read live ARM state without adding test-only template outputs."""
    proc = run_az(
        [
            "az",
            "resource",
            "show",
            "--ids",
            extension_id,
            "--api-version",
            EXTENSION_API_VERSION,
            "--query",
            "properties.configurationSettings",
            "-o",
            "json",
        ],
        timeout=120,
    )
    try:
        configuration = json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise AssertionError(
            "The deployed AIO extension configuration was not valid JSON."
        ) from None
    if not isinstance(configuration, dict):
        raise AssertionError(
            "The deployed AIO extension configuration was not an object."
        )
    return set(configuration)


class TestAioInstallDeployment:
    """Validate that aio-install.yaml deploys successfully."""

    def test_no_failures(self, aio_install_result):
        assert aio_install_result.status is RunStatus.SUCCEEDED

    def test_all_sites_succeeded(self, aio_install_result):
        for site in site_results(aio_install_result):
            assert site.status is SiteStatus.SUCCEEDED, (
                f"Site '{site.target}' did not succeed: "
                f"{site.failure_reason()}"
            )

    def test_schema_registry_outputs(self, aio_install_result):
        for name in site_names(aio_install_result):
            step = assert_step_succeeded(aio_install_result, name, "schema-registry")
            assert_output_exists(step, "schemaRegistry")

    def test_adr_ns_outputs(self, aio_install_result):
        for name in site_names(aio_install_result):
            step = assert_step_succeeded(aio_install_result, name, "adr-ns")
            assert_output_exists(step, "adrNamespace")

    def test_aio_enablement_outputs(self, aio_install_result):
        for name in site_names(aio_install_result):
            step = assert_step_succeeded(aio_install_result, name, "aio-enablement")
            assert_output_exists(step, "clExtensionIds")

    def test_aio_instance_outputs(self, aio_install_result):
        for name in site_names(aio_install_result):
            step = assert_step_succeeded(aio_install_result, name, "aio-instance")
            assert_output_exists(step, "aio")
            assert_output_exists(step, "customLocation")
            assert_output_exists(step, "aioExtension")

    def test_schema_registry_role_succeeds(self, aio_install_result):
        for name in site_names(aio_install_result):
            assert_step_succeeded(aio_install_result, name, "schema-registry-role")

    def test_aio_instance_reports_the_release_notices(self, aio_install_result, orchestrator):
        """aio-instance reports the selected release file's notices, such as
        the AIO 1.2 deprecation, and Site Ops publishes exactly those
        messages as `warning.step-reported`."""
        for name in site_names(aio_install_result):
            step = assert_step_succeeded(aio_install_result, name, "aio-instance")
            release_key, release = load_aio_release(orchestrator, name, WORKSPACE_PATH)
            reported = step_warnings(step.copy_outputs(), "warnings")
            assert reported == release_notices(release), (
                f"Site '{name}': aio-instance reported {reported!r}, not the "
                f"notices of release {release_key}."
            )


class TestAioInstallConditionalSteps:
    """Validate that conditional steps are gated correctly."""

    def test_global_edge_site_skipped_for_rg_sites(self, aio_install_result):
        """RG-level sites should skip the subscription-scoped edge site step."""
        for name in site_names(aio_install_result):
            assert_step_skipped(
                aio_install_result,
                name,
                "global-edge-site",
            )

    def test_secretsync_steps_skipped_when_disabled(
        self, aio_install_result, orchestrator
    ):
        """Sites with deployOptions.enableSecretSync=false should skip both
        secretsync steps embedded in aio-install.yaml (a regression guard for
        the E2E site template and anyone reusing the same deployOptions)."""
        for name in site_names(aio_install_result):
            site = orchestrator.load_site(name)
            enabled = site.properties.get("deployOptions", {}).get("enableSecretSync", True)
            if enabled:
                continue
            assert_step_skipped(aio_install_result, name, "resolve-aio")
            assert_step_skipped(aio_install_result, name, "secretsync")

    def test_secretsync_steps_run_when_enabled(self, aio_install_result, orchestrator):
        """A configured Site that enables Secret Sync runs its steps inside aio-install."""
        for name in site_names(aio_install_result):
            site = orchestrator.load_site(name)
            if not site.properties.get("deployOptions", {}).get("enableSecretSync", True):
                continue
            for step in ("resolve-aio", "check-secretsync-prerequisites", "secretsync"):
                assert_step_succeeded(aio_install_result, name, step)


class TestAioInstallVersioning:
    """Validate that the AIO extension Azure actually deployed matches the
    versioned-templates contract (requested aioRelease selects a template dir
    that pins the extension version)."""

    def test_aio_extension_version_matches_version_config(
        self, aio_install_result, orchestrator
    ):
        """The bicep output `aioExtension.version` reflects
        `Microsoft.KubernetesConfiguration/extensions/.../properties/version`
        from Azure. Cross-check it against the `aioVersion` declared in the
        site's aio-releases config file (selected by the site's aioRelease).
        This is the primary regression guard for versioned-templates wiring.
        A drift here means the wrong template dispatched, even if everything
        else looks green.
        """
        for name in site_names(aio_install_result):
            step = assert_step_succeeded(aio_install_result, name, "aio-instance")
            aio_extension = assert_output_exists(step, "aioExtension")
            assert isinstance(aio_extension, dict), (
                f"Site '{name}': aioExtension output is not an object: {aio_extension!r}"
            )
            deployed_version = aio_extension.get("version")
            assert deployed_version, (
                f"Site '{name}': aioExtension.version missing "
                f"(keys: {sorted(aio_extension.keys())})"
            )

            site = orchestrator.load_site(name)
            aio_release_key = site.properties.get("aioRelease")
            assert aio_release_key, f"Site '{name}': missing properties.aioRelease"

            version_config = (
                WORKSPACE_PATH / "parameters" / "aio-releases" / f"{aio_release_key}.yaml"
            )
            assert version_config.is_file(), (
                f"Site '{name}': version config not found: {version_config}"
            )
            expected = yaml.safe_load(version_config.read_text(encoding="utf-8"))["aioVersion"]
            assert deployed_version == expected, (
                f"Site '{name}': aio extension version drift. "
                f"expected {expected!r} (from {version_config.name}), "
                f"deployed {deployed_version!r}. The versioned-templates dispatch "
                f"selected the wrong API version or the version YAML is stale."
            )

    def test_installed_aio_version_matches_the_release(self, aio_install_result, orchestrator):
        """The AIO extension's `currentVersion`, read from ARM rather than from
        a deployment output, is the release's `aioVersion`.

        The release comes from `AIO_RELEASE`, which the workflow exports apart
        from the Site file, and from the Site when it is unset.
        """
        for name in site_names(aio_install_result):
            assert_step_succeeded(aio_install_result, name, "aio-instance")
            release_key = os.environ.get("AIO_RELEASE", "").strip()
            if not release_key:
                release_key, _ = load_aio_release(orchestrator, name, WORKSPACE_PATH)
            version_config = WORKSPACE_PATH / "parameters" / "aio-releases" / f"{release_key}.yaml"
            expected = str(yaml.safe_load(version_config.read_text(encoding="utf-8"))["aioVersion"])
            installed = installed_aio_version(orchestrator, name, expected)
            assert installed == expected, (
                f"Site '{name}': the AIO extension runs {installed!r}, not "
                f"{expected!r} from release {release_key}."
            )

    def test_opcua_connector_template_matches_feature_mode(
        self, aio_install_result, orchestrator, aio_namespace, kubectl_available,
    ):
        for name in site_names(aio_install_result):
            _, release = load_aio_release(orchestrator, name, WORKSPACE_PATH)
            connector = release["aioReleaseConfiguration"].get("resources", {}).get("opcUaConnector", {})
            if not connector.get("version"):
                continue
            step = assert_step_succeeded(aio_install_result, name, "aio-instance")
            site = orchestrator.load_site(name)
            features = site.parameters.get("features") or {}
            opcua_feature = features.get("opcua")
            if opcua_feature is None:
                opcua_feature = features.get("connectors") or {}
            disabled = opcua_feature.get("mode") == "Disabled"
            templates = list_opcua_connector_templates(aio_namespace)
            assert bool(templates) is not disabled, (
                f"Site '{name}': OPC UA template presence does not match its feature mode"
            )
            api_version = release["aioApiVersion"]
            custom_location = assert_output_exists(step, "customLocation")
            endpoint_types = opcua_connector_endpoint_types(orchestrator, name, custom_location["id"], api_version)
            expected = [] if disabled else [set(opcua_endpoint_types(api_version))]
            assert endpoint_types == expected, (
                f"Site '{name}': OPC UA connector templates in ARM list endpoint "
                f"types {endpoint_types!r}, expected {expected!r} at {api_version}."
            )

    def test_security_pki_settings_match_release_contract(
        self, aio_install_result, orchestrator
    ):
        for name in site_names(aio_install_result):
            step = assert_step_succeeded(aio_install_result, name, "aio-instance")
            aio_extension = assert_output_exists(step, "aioExtension")
            assert isinstance(aio_extension, dict), (
                f"Site '{name}': aioExtension output is not an object"
            )
            extension_id = aio_extension.get("id")
            assert isinstance(extension_id, str) and extension_id, (
                f"Site '{name}': aioExtension.id is missing"
            )
            configuration_keys = _extension_configuration_keys(extension_id)

            release_key, release = load_aio_release(
                orchestrator, name, WORKSPACE_PATH
            )
            aio_api_version = release["aioApiVersion"]
            extension = release["aioReleaseConfiguration"].get("extension", {})

            expected = {
                SECURITY_PKI_APPLICATION_URI: aio_api_version
                in {"2026-03-01", "2026-07-01", "2026-10-01"},
                SECURITY_PKI_SUBJECT_NAME: (
                    aio_api_version in {"2026-07-01", "2026-10-01"}
                    or extension.get("securityPkiSubjectName") is True
                ),
            }
            actual = {
                setting: setting in configuration_keys
                for setting in expected
            }
            assert actual == expected, (
                f"Site '{name}': deployed security PKI key presence "
                f"{actual!r}, expected {expected!r} for "
                f"release {release_key}"
            )


@pytest.fixture(scope="module")
def redeploy_result(orchestrator, selector, aio_install_result):
    """Re-deploy aio-install once. Both idempotency tests compare the first install with it."""
    return orchestrator.deploy(
        manifest_path=WORKSPACE_PATH / "manifests" / "aio-install" / "manifest.yaml",
        selector=selector,
    )


class TestAioInstallIdempotency:
    """Validate that re-deploying produces the same results."""

    def test_redeploy_preserves_resource_ids(self, aio_install_result, redeploy_result):
        """Re-deploying resolves the same resources.

        A resource id is derived from its name, so this catches a resource that
        moved or was renamed. It cannot show that a resource survived, since a
        delete and recreate under the same name produces the same id. The
        extension identity below is what covers that.
        """
        assert redeploy_result.status is RunStatus.SUCCEEDED

        for name in site_names(aio_install_result):
            step1 = find_step(aio_install_result, name, "aio-instance")
            step2 = find_step(redeploy_result, name, "aio-instance")
            for output_name in ("aio", "customLocation", "aioExtension"):
                v1 = assert_output_exists(step1, output_name)
                v2 = assert_output_exists(step2, output_name)
                id1 = v1.get("id") if isinstance(v1, dict) else v1
                id2 = v2.get("id") if isinstance(v2, dict) else v2
                assert_same_resource_id(id1, id2, f"Site '{name}': {output_name}")

    def test_redeploy_does_not_recreate_the_aio_extension(self, aio_install_result, redeploy_result):
        """The extension's managed identity survives a second deploy.

        Azure assigns a principal id when it creates the identity, and a new one
        whenever the extension is recreated. It is therefore the field that
        separates a reconcile from a delete and recreate, which the resource id
        cannot do. A recreated extension drops every role assignment granted to
        the old principal, and both deploys still report success.
        """
        assert redeploy_result.status is RunStatus.SUCCEEDED

        for name in site_names(aio_install_result):
            before = assert_output_exists(
                find_step(aio_install_result, name, "aio-instance"), "aioExtension"
            ).get("identityPrincipalId")
            after = assert_output_exists(
                find_step(redeploy_result, name, "aio-instance"), "aioExtension"
            ).get("identityPrincipalId")

            assert before, (
                f"Site '{name}': the aio extension reported no "
                f"identityPrincipalId, so a recreate could not be told from a "
                f"reconcile."
            )
            assert after == before, (
                f"Site '{name}': the aio extension's managed identity changed on "
                f"redeploy, so the extension was recreated rather than "
                f"reconciled. Every role assignment made to the previous "
                f"principal no longer applies."
            )


class TestAioInstallRoleAssignments:
    """The content's role assignments keep the names they had before the role skips existed.

    Another name would make a redeploy of an existing installation fail with
    `RoleAssignmentExists`. A grant that the Site skips has no name from the
    content to check.
    """

    def test_each_role_keeps_its_deterministic_name(self, orchestrator, aio_install_result):
        with published_failure("The install role name check"):
            checked = 0
            for name in site_names(aio_install_result):
                grants = content_grants(deployed_install_grants(aio_install_result, name),
                                        admitted_parameters(orchestrator, name))
                assert_content_names(grants, name)
                checked += len(grants)
        if not checked:
            pytest.skip("The Sites under test skip both install roles.")


class TestAioInstallClusterHealth:
    """Validate AIO operator pods landed on the cluster after install.

    Catches the class of regressions where ARM resources are created
    successfully but the cluster-side operators fail to deploy or
    reconcile (CRD crash, image pull failure, RBAC misconfiguration).
    Assertions are intentionally loose (presence of pods plus at least
    one Ready) so the check does not flake on per-release changes to the
    AIO operator pod set.
    """

    def test_aio_operators_present(
        self, aio_install_result, aio_namespace, kubectl_available
    ):
        """The AIO namespace must contain operator pods after install.
        An empty namespace after a successful ARM deploy indicates the
        cluster-side operators did not land at all."""
        pods = list_pods(aio_namespace)
        assert pods, (
            f"AIO namespace '{aio_namespace}' has no pods after install. "
            f"ARM deploy succeeded but cluster operators did not land."
        )

    def test_at_least_one_aio_pod_ready(
        self, aio_install_result, aio_namespace, kubectl_available
    ):
        """At least one AIO operator pod must reach Ready within a
        bounded timeout. Stricter `all pods Ready` assertions flake
        because AIO ships short-lived Job pods alongside long-running
        operators."""
        deadline = time.monotonic() + 300
        while time.monotonic() < deadline:
            pods = list_pods(aio_namespace)
            for p in pods:
                if p.get("status", {}).get("phase") == "Running" and is_pod_ready(p):
                    return
            time.sleep(5)
        pods = list_pods(aio_namespace)
        summary = [
            (p["metadata"]["name"], p.get("status", {}).get("phase"))
            for p in pods
        ]
        pytest.fail(
            f"No Running and Ready pod observed in '{aio_namespace}' after 300s. "
            f"Pods: {summary}"
        )
