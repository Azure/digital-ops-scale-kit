"""Integration tests for the secretsync.yaml manifest."""

import json

import pytest

from siteops.results import RunStatus, SiteStatus
from tests.integration.conftest import WORKSPACE_PATH
from tests.integration.helpers.assertions import (
    assert_output_exists,
    assert_output_starts_with,
    assert_step_succeeded,
    find_step,
    site_names,
    site_results,
)
from tests.integration.helpers.azure import run_az
from tests.integration.helpers.kube import KubectlError, kubectl_object
from tests.integration.helpers.roles import (
    admitted_parameters,
    assert_content_names,
    content_grants,
    deployed_vault_grants,
    published_failure,
)

pytestmark = [pytest.mark.integration]


class TestSecretSyncDeployment:
    """Validate that secretsync.yaml deploys successfully."""

    def test_no_failures(self, secretsync_result):
        assert secretsync_result.status is RunStatus.SUCCEEDED

    def test_all_sites_succeeded(self, secretsync_result):
        for site in site_results(secretsync_result):
            assert site.status is SiteStatus.SUCCEEDED, (
                f"Site '{site.target}' did not succeed: "
                f"{site.failure_reason()}"
            )
            assert len(site.operations) == 3


class TestSecretSyncResolveAio:
    """Validate resolve-aio step outputs across all sites."""

    def test_resolve_aio_succeeds(self, secretsync_result):
        for name in site_names(secretsync_result):
            assert_step_succeeded(secretsync_result, name, "resolve-aio")

    def test_infrastructure_outputs(self, secretsync_result):
        for name in site_names(secretsync_result):
            step = assert_step_succeeded(secretsync_result, name, "resolve-aio")
            assert_output_exists(step, "customLocationName")
            assert_output_exists(step, "customLocationNamespace")
            assert_output_exists(step, "connectedClusterName")
            assert_output_starts_with(step, "customLocationId", "/subscriptions/")

    def test_oidc_issuer_url(self, secretsync_result):
        for name in site_names(secretsync_result):
            step = assert_step_succeeded(secretsync_result, name, "resolve-aio")
            assert_output_starts_with(step, "oidcIssuerUrl", "https://")

    def test_instance_properties_forwarded(self, secretsync_result):
        for name in site_names(secretsync_result):
            step = assert_step_succeeded(secretsync_result, name, "resolve-aio")
            assert_output_exists(step, "instanceLocation")
            assert_output_starts_with(step, "schemaRegistryResourceId", "/subscriptions/")
            assert_output_exists(step, "identityType")


class TestSecretSyncIssuer:
    """The guard passes the issuer through, and the credential federates with it exactly."""

    def test_guard_passes_the_resolved_issuer(self, secretsync_result):
        for name in site_names(secretsync_result):
            resolved = assert_output_exists(find_step(secretsync_result, name, "resolve-aio"), "oidcIssuerUrl")
            guard = assert_step_succeeded(secretsync_result, name, "check-secretsync-prerequisites")
            assert assert_output_exists(guard, "oidcIssuerUrl") == resolved, (
                f"Site '{name}': the prerequisite guard changed the issuer."
            )

    def test_credential_issuer_matches_the_cluster_exactly(self, secretsync_result):
        for name in site_names(secretsync_result):
            resolved = assert_output_exists(find_step(secretsync_result, name, "resolve-aio"), "oidcIssuerUrl")
            step = find_step(secretsync_result, name, "secretsync")
            identity = assert_output_exists(step, "managedIdentityResourceId")
            credential = assert_output_exists(step, "federatedCredentialName")
            parts = identity.split("/")
            proc = run_az([
                "az", "identity", "federated-credential", "show", "--subscription", parts[2],
                "--resource-group", parts[4], "--identity-name", parts[-1], "--name", credential,
                "--output", "json",
            ])
            issuer = json.loads(proc.stdout).get("issuer")
            assert issuer == resolved, (
                f"Site '{name}': the federated credential's issuer differs from the cluster's issuer."
            )
            assert issuer[:8].casefold() == "https://", f"Site '{name}': the credential's issuer is not HTTPS."

class TestSecretSyncEnablement:
    """Validate secretsync step outputs across all sites."""

    def test_secretsync_succeeds(self, secretsync_result):
        for name in site_names(secretsync_result):
            assert_step_succeeded(secretsync_result, name, "secretsync")

    def test_spc_created(self, secretsync_result):
        for name in site_names(secretsync_result):
            step = assert_step_succeeded(secretsync_result, name, "secretsync")
            assert_output_starts_with(step, "spcResourceId", "/subscriptions/")
            assert_output_exists(step, "spcResourceName")

    def test_managed_identity_created(self, secretsync_result):
        for name in site_names(secretsync_result):
            step = assert_step_succeeded(secretsync_result, name, "secretsync")
            assert_output_exists(step, "managedIdentityPrincipalId")
            assert_output_exists(step, "managedIdentityClientId")
            assert_output_starts_with(step, "managedIdentityResourceId", "/subscriptions/")

    def test_key_vault_created(self, secretsync_result):
        for name in site_names(secretsync_result):
            step = assert_step_succeeded(secretsync_result, name, "secretsync")
            assert_output_exists(step, "keyVaultName")
            assert_output_starts_with(step, "keyVaultResourceId", "/subscriptions/")

    def test_federated_credential_created(self, secretsync_result):
        for name in site_names(secretsync_result):
            step = assert_step_succeeded(secretsync_result, name, "secretsync")
            assert_output_exists(step, "federatedCredentialName")


class TestSecretSyncRoleAssignments:
    """Both Key Vault roles keep the names they had before the role skips existed.

    Another name would make a redeploy of an existing Secret Sync fail with
    `RoleAssignmentExists`.
    """

    def test_both_vault_roles_keep_their_deterministic_names(self, orchestrator, secretsync_result):
        with published_failure("The Key Vault role name check"):
            checked = 0
            for name in site_names(secretsync_result):
                grants = content_grants(deployed_vault_grants(secretsync_result, name),
                                        admitted_parameters(orchestrator, name))
                assert_content_names(grants, name)
                checked += len(grants)
        if not checked:
            pytest.skip("The Sites under test skip the Key Vault roles.")


class TestSecretSyncIdempotency:
    """Validate that re-deploying produces consistent results."""

    def test_redeploy_succeeds_with_same_outputs(self, orchestrator, selector, secretsync_result):
        """Every resource secretsync creates is expected to be idempotent.

        The resource ids catch a resource that moved or was renamed. The managed
        identity's principal and client ids are what catch a recreate, since
        Azure assigns both at creation and issues new ones for a replacement
        identity, while the resource id is derived from the name and is
        identical either way. A recreated identity keeps the same id and no
        longer holds the federated credential or the vault role, so workload
        identity silently stops working.
        """
        result2 = orchestrator.deploy(
            manifest_path=WORKSPACE_PATH / "manifests" / "secretsync" / "manifest.yaml",
            selector=selector,
        )
        assert result2.status is RunStatus.SUCCEEDED

        stable_outputs = (
            "spcResourceId",
            "managedIdentityResourceId",
            "keyVaultResourceId",
        )
        # Assigned by Azure at creation rather than derived from the name.
        identity_outputs = (
            "managedIdentityPrincipalId",
            "managedIdentityClientId",
        )
        for name in site_names(secretsync_result):
            step1 = find_step(secretsync_result, name, "secretsync")
            step2 = find_step(result2, name, "secretsync")
            for output_name in stable_outputs:
                v1 = assert_output_exists(step1, output_name)
                v2 = assert_output_exists(step2, output_name)
                assert v1 == v2, (
                    f"Site '{name}': {output_name} changed on redeploy "
                    f"({v1!r} -> {v2!r})"
                )
            for output_name in identity_outputs:
                v1 = assert_output_exists(step1, output_name)
                v2 = assert_output_exists(step2, output_name)
                assert v1, (
                    f"Site '{name}': {output_name} is empty, so a recreated "
                    f"managed identity could not be told from a reconciled one."
                )
                assert v1 == v2, (
                    f"Site '{name}': {output_name} changed on redeploy "
                    f"({v1!r} -> {v2!r}), so the managed identity was recreated "
                    f"rather than reconciled. Its federated credential and vault "
                    f"role no longer apply."
                )


class TestSecretSyncInstanceAdoption:
    """Validate that the AIO instance adopted the deployed SPC as its
    default secret provider class.

    The enable-secretsync template updates the AIO instance's
    `defaultSecretProviderClassRef` after creating the SPC. Reading the
    AIO instance custom resource on the cluster proves the instance
    update path took effect (not just the SPC creation, which
    `TestSecretSyncEnablement` already covers).
    """

    def test_aio_instance_default_spc_ref(
        self,
        secretsync_result,
        aio_install_result,
        aio_namespace,
        kubectl_available,
    ):
        for name in site_names(secretsync_result):
            install_step = find_step(aio_install_result, name, "aio-instance")
            aio = assert_output_exists(install_step, "aio")
            instance_name = aio.get("name") if isinstance(aio, dict) else None
            assert instance_name, (
                f"Site '{name}': aio-install aio-instance.aio has no `name` "
                f"field (got {aio!r})"
            )

            secretsync_step = find_step(secretsync_result, name, "secretsync")
            expected_spc = assert_output_exists(secretsync_step, "spcResourceName")

            try:
                instance = kubectl_object(
                    [
                        "get",
                        "instance.iotoperations.azure.com",
                        instance_name,
                        "-n",
                        aio_namespace,
                    ]
                )
            except KubectlError as e:
                pytest.fail(
                    f"Site '{name}': could not read AIO instance custom "
                    f"resource '{instance_name}' in '{aio_namespace}': {e}"
                )

            ref = instance.get("spec", {}).get("defaultSecretProviderClassRef")
            actual = _extract_spc_name_from_ref(ref)
            assert actual == expected_spc, (
                f"Site '{name}': AIO instance defaultSecretProviderClassRef "
                f"resolved to ({actual!r}) but the deployed SPC was "
                f"({expected_spc!r}). Raw ref field: {ref!r}. "
                f"The enable-secretsync instance update did not take effect."
            )


def _extract_spc_name_from_ref(ref: object) -> str | None:
    """Extract the SPC short name from a defaultSecretProviderClassRef projection.

    AIO operator versions vary in how they project the ARM
    `defaultSecretProviderClassRef.resourceId` onto the cluster CR. Some
    versions expose a direct `name` field, others leave the full ARM
    `resourceId` (or just `id`) for callers to parse. This helper accepts
    either shape and returns just the trailing resource name, so the
    assertion is resilient across operator versions.
    """
    if not isinstance(ref, dict):
        return None
    name = ref.get("name")
    if name:
        return name
    resource_id = ref.get("resourceId") or ref.get("id")
    if isinstance(resource_id, str) and "/" in resource_id:
        return resource_id.rstrip("/").split("/")[-1]
    return None
