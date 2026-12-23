"""Integration tests for the secretsync-sample manifest.

Drives end-to-end coverage of the secret-sync data path. Scalekit writes
N Key Vault secrets, updates the default SPC's `properties.objects` to
include all of them, and creates one SecretSync ARM resource per entry.
The cluster-side SecretSync controller reads each Key Vault secret using
the managed identity and materializes a Kubernetes Secret on the cluster.
The canonical assertion in TestSyncSecretsMaterialize iterates over every
configured secret and asserts exact-bytes equality with the value supplied
to Bicep.
"""

import base64
import json
import os
import sys
import time
import uuid

import pytest

from siteops.models import Manifest
from siteops.results import OperationStatus, RunStatus, SiteStatus
from tests.integration.conftest import WORKSPACE_PATH
from tests.integration.helpers.assertions import (
    assert_output_exists,
    assert_step_succeeded,
    site_names,
    site_results,
)
from tests.integration.helpers.azure import run_az
from tests.integration.helpers.kube import (
    KubectlError,
    assert_secret_value_equals,
    delete_resource,
    get_secret,
    kubectl_object,
    wait_for_secret,
)
from tests.integration.helpers.secretsync import dump_secretsync_status

pytestmark = [pytest.mark.integration]

# Fixed sample values from
# `workspaces/iot-operations/samples/secretsync-sample/secrets.yaml`. Every
# materialized Kubernetes Secret is asserted to carry the matching value.
# Order matches the declaration file's `secrets` array.
SAMPLE_SECRETS = [
    {
        "secretName": "secretsync-sample-secret-a",
        "kubernetesSecretName": "secretsync-sample-secret-a",
        "kubernetesSecretKey": "secretsync-sample-secret-a",
        "value": "secretsync-sample-value-a",
    },
    {
        "secretName": "secretsync-sample-secret-b",
        "kubernetesSecretName": "secretsync-sample-app-b",
        "kubernetesSecretKey": "token",
        "value": "secretsync-sample-value-b",
    },
    # Multi-key group: the three entries below materialize into one
    # Kubernetes Secret `secretsync-sample-db-credentials` with three keys.
    {
        "secretName": "secretsync-sample-db-host",
        "kubernetesSecretName": "secretsync-sample-db-credentials",
        "kubernetesSecretKey": "host",
        "value": "secretsync-sample-db-host-value",
    },
    {
        "secretName": "secretsync-sample-db-username",
        "kubernetesSecretName": "secretsync-sample-db-credentials",
        "kubernetesSecretKey": "username",
        "value": "secretsync-sample-db-username-value",
    },
    {
        "secretName": "secretsync-sample-db-password",
        "kubernetesSecretName": "secretsync-sample-db-credentials",
        "kubernetesSecretKey": "password",
        "value": "secretsync-sample-db-password-value",
    },
    # Second multi-key group. The `host` key intentionally collides with
    # db-credentials's `host` so any bug that bled entries across groups
    # would land the wrong value on one of the two `host` keys.
    {
        "secretName": "secretsync-sample-mqtt-host",
        "kubernetesSecretName": "secretsync-sample-mqtt-credentials",
        "kubernetesSecretKey": "host",
        "value": "secretsync-sample-mqtt-host-value",
    },
    {
        "secretName": "secretsync-sample-mqtt-port",
        "kubernetesSecretName": "secretsync-sample-mqtt-credentials",
        "kubernetesSecretKey": "port",
        "value": "1883",
    },
]

# Distinct Kubernetes Secret names the sample materializes, computed
# from SAMPLE_SECRETS so this stays accurate when entries change.
SAMPLE_K8S_SECRET_NAMES = sorted({s["kubernetesSecretName"] for s in SAMPLE_SECRETS})

# Multi-key groups: each entry maps a Kubernetes Secret name to the keys
# it must contain. `TestMultiKeySecrets` asserts grouping produces one
# Secret per name with all expected keys, and that same-named keys
# across groups stay isolated to their own Secret resource.
SAMPLE_MULTI_KEY_SECRETS = {
    "secretsync-sample-db-credentials": {"host", "username", "password"},
    "secretsync-sample-mqtt-credentials": {"host", "port"},
}


class TestSyncSecretsDeployment:
    """Validate that the secretsync-sample manifest deploys successfully."""

    def test_no_failures(self, sync_secret_result):
        assert sync_secret_result.status is RunStatus.SUCCEEDED

    def test_all_sites_succeeded(self, sync_secret_result):
        for site in site_results(sync_secret_result):
            assert site.status is SiteStatus.SUCCEEDED, (
                f"Site '{site.target}' did not succeed: "
                f"{site.failure_reason()}"
            )
            # Manifest composes resolve-aio + check-secretsync-prerequisites
            # + secretsync + sync-secrets.
            assert sum(
                operation.status is OperationStatus.SUCCEEDED
                for operation in site.operations
            ) == 4


class TestSyncSecretsArmOutputs:
    """Validate the ARM-side outputs of the sync-secrets step."""

    def test_sync_secrets_step_succeeds(self, sync_secret_result):
        for name in site_names(sync_secret_result):
            assert_step_succeeded(sync_secret_result, name, "sync-secrets")

    def test_outputs_present(self, sync_secret_result):
        for name in site_names(sync_secret_result):
            step = assert_step_succeeded(sync_secret_result, name, "sync-secrets")
            assert_output_exists(step, "materializedSecrets")
            assert_output_exists(step, "secretCount")
            assert_output_exists(step, "kubernetesSecretCount")

    def test_secret_count_matches_sample(self, sync_secret_result):
        for name in site_names(sync_secret_result):
            step = assert_step_succeeded(sync_secret_result, name, "sync-secrets")
            count = assert_output_exists(step, "secretCount")
            assert count == len(SAMPLE_SECRETS), (
                f"Expected {len(SAMPLE_SECRETS)} secrets, got {count}"
            )

    def test_kubernetes_secret_count_matches_distinct_names(self, sync_secret_result):
        """`kubernetesSecretCount` equals the number of distinct K8s Secret
        names across all entries, not the entry count. Detects a regression
        in the grouping logic that would emit one SecretSync per entry."""
        for name in site_names(sync_secret_result):
            step = assert_step_succeeded(sync_secret_result, name, "sync-secrets")
            count = assert_output_exists(step, "kubernetesSecretCount")
            assert count == len(SAMPLE_K8S_SECRET_NAMES), (
                f"Expected {len(SAMPLE_K8S_SECRET_NAMES)} distinct Kubernetes "
                f"Secret names ({sorted(SAMPLE_K8S_SECRET_NAMES)}), got {count}"
            )

    def test_materialized_secrets_match_sample(self, sync_secret_result):
        """Per-entry output metadata matches what the chaining file asks for."""
        expected_by_name = {s["secretName"]: s for s in SAMPLE_SECRETS}
        for name in site_names(sync_secret_result):
            step = assert_step_succeeded(sync_secret_result, name, "sync-secrets")
            materialized = assert_output_exists(step, "materializedSecrets")
            actual_names = {entry["secretName"] for entry in materialized}
            assert actual_names == set(expected_by_name), (
                f"Site '{name}': materialized secret-name set mismatch. "
                f"Missing: {set(expected_by_name) - actual_names}. "
                f"Unexpected: {actual_names - set(expected_by_name)}."
            )
            for entry in materialized:
                expected = expected_by_name[entry["secretName"]]
                assert entry["kubernetesSecretName"] == expected["kubernetesSecretName"]
                assert entry["kubernetesSecretKey"] == expected["kubernetesSecretKey"]
                assert entry["secretSyncName"] == expected["kubernetesSecretName"]


class TestSyncSecretsCustomResources:
    """Validate the SecretSync custom resources are on the cluster.

    The SPC and SecretSync CRs are intermediaries that the controller
    reconciles. Their presence is a useful localizing signal when
    `TestSyncSecretsMaterialize` fails. Uses kubectl by resource
    shortname so the test is resilient to API-version changes in the
    SecretSync controller.
    """

    def test_secret_sync_crs_present(
        self, sync_secret_result, aio_namespace, kubectl_available
    ):
        for name in site_names(sync_secret_result):
            step = assert_step_succeeded(sync_secret_result, name, "sync-secrets")
            materialized = assert_output_exists(step, "materializedSecrets")
            for entry in materialized:
                cr_name = entry["secretSyncName"]
                try:
                    kubectl_object(["get", "secretsync", cr_name, "-n", aio_namespace])
                except KubectlError as e:
                    pytest.fail(
                        f"SecretSync CR '{cr_name}' not retrievable in namespace "
                        f"'{aio_namespace}': {e}"
                    )

    def test_spc_present(
        self, sync_secret_result, aio_namespace, kubectl_available
    ):
        """The default Secret Provider Class (created by enable-secretsync
        and updated by sync-secrets to include all configured object names)
        backs SecretSync reconciliation. The Azure SecretSyncController
        extension projects the ARM
        `Microsoft.SecretSyncController/azureKeyVaultSecretProviderClasses`
        resource to a stock upstream `SecretProviderClass` CR in the
        `secrets-store.csi.x-k8s.io` group on the cluster."""
        for name in site_names(sync_secret_result):
            step = assert_step_succeeded(sync_secret_result, name, "secretsync")
            spc_name = assert_output_exists(step, "spcResourceName")
            try:
                kubectl_object(
                    [
                        "get",
                        "secretproviderclass",
                        spc_name,
                        "-n",
                        aio_namespace,
                    ]
                )
            except KubectlError as e:
                pytest.fail(
                    f"SPC '{spc_name}' not retrievable in namespace "
                    f"'{aio_namespace}': {e}"
                )


class TestSyncSecretsMaterialize:
    """The canonical end-to-end assertion: every configured Key Vault value
    lands on the cluster as a Kubernetes Secret with exact-bytes equality."""

    def test_all_secrets_materialize_with_value(
        self, sync_secret_result, aio_namespace, kubectl_available
    ):
        """Wait for every configured SecretSync to materialize and assert
        each one carries the value supplied via Bicep. Proves the full data
        path: scalekit's KV writes, the SPC objects update, the federated
        identity exchange, the controller reads, and the Secret writes are
        all working end to end.

        Note: value comparison goes through `assert_secret_value_equals`
        so the failure message never echoes the materialized value. Do
        not replace with `assert actual == expected` in test variants
        that read real customer values from a real Key Vault.
        """
        expected_by_name = {s["secretName"]: s for s in SAMPLE_SECRETS}
        for site_name in site_names(sync_secret_result):
            step = assert_step_succeeded(
                sync_secret_result, site_name, "sync-secrets"
            )
            materialized = assert_output_exists(step, "materializedSecrets")
            actual_names = {entry["secretName"] for entry in materialized}
            assert actual_names == set(expected_by_name), (
                f"Site '{site_name}': materialized secret-name set mismatch. "
                f"Missing: {set(expected_by_name) - actual_names}. "
                f"Unexpected: {actual_names - set(expected_by_name)}."
            )
            secretsync_step = assert_step_succeeded(
                sync_secret_result, site_name, "secretsync"
            )
            spc_name = assert_output_exists(secretsync_step, "spcResourceName")
            for entry in materialized:
                expected = expected_by_name[entry["secretName"]]
                k8s_name = entry["kubernetesSecretName"]
                k8s_key = entry["kubernetesSecretKey"]
                secretsync_name = entry["secretSyncName"]
                try:
                    secret = wait_for_secret(
                        k8s_name,
                        aio_namespace,
                        expected_key=k8s_key,
                        timeout=600,
                        interval=10,
                    )
                except TimeoutError as e:
                    diagnostic = dump_secretsync_status(
                        secretsync_name, spc_name, aio_namespace
                    )
                    pytest.fail(f"{e}\n\n{diagnostic}")
                encoded = secret["data"][k8s_key]
                actual = base64.b64decode(encoded).decode("utf-8")
                assert_secret_value_equals(
                    actual,
                    expected["value"],
                    context=(
                        f"Site='{site_name}' Secret='{k8s_name}' Key='{k8s_key}'"
                    ),
                )


class TestMultiKeySecrets:
    """Multiple `secrets:` entries sharing a `kubernetesSecretName`
    materialize into one multi-key Kubernetes Secret, with one key per
    entry. The Bicep groups by that name and emits one SecretSync ARM
    resource with N `objectSecretMapping` entries.
    """

    def test_grouped_entries_produce_one_secret_with_all_keys(
        self, sync_secret_result, aio_namespace, kubectl_available
    ):
        """For each multi-key Secret in the sample, assert exactly one
        Kubernetes Secret resource exists with all the expected keys
        present and each carrying the correct value."""
        expected_by_name = {s["secretName"]: s for s in SAMPLE_SECRETS}
        for site_name in site_names(sync_secret_result):
            assert_step_succeeded(sync_secret_result, site_name, "sync-secrets")
            secretsync_step = assert_step_succeeded(
                sync_secret_result, site_name, "secretsync"
            )
            spc_name = assert_output_exists(secretsync_step, "spcResourceName")
            for k8s_name, expected_keys in SAMPLE_MULTI_KEY_SECRETS.items():
                # Wait for the K8s Secret to materialize with one of the
                # expected keys. Subsequent keys are asserted from the
                # same single Secret payload.
                first_key = sorted(expected_keys)[0]
                try:
                    secret = wait_for_secret(
                        k8s_name,
                        aio_namespace,
                        expected_key=first_key,
                        timeout=600,
                        interval=10,
                    )
                except TimeoutError as e:
                    diagnostic = dump_secretsync_status(
                        k8s_name, spc_name, aio_namespace
                    )
                    pytest.fail(f"{e}\n\n{diagnostic}")
                actual_keys = set(secret.get("data", {}))
                assert expected_keys.issubset(actual_keys), (
                    f"Site '{site_name}' Secret '{k8s_name}': expected keys "
                    f"{sorted(expected_keys)} but Secret has {sorted(actual_keys)}. "
                    f"A missing key means grouping did not materialize all "
                    f"entries sharing this kubernetesSecretName into one "
                    f"multi-key Secret."
                )
                # Validate per-key values. Any input entry whose
                # kubernetesSecretName equals k8s_name contributes one key.
                grouped_entries = [
                    s for s in SAMPLE_SECRETS
                    if s["kubernetesSecretName"] == k8s_name
                ]
                for entry in grouped_entries:
                    k8s_key = entry["kubernetesSecretKey"]
                    encoded = secret["data"].get(k8s_key)
                    assert encoded is not None, (
                        f"Site '{site_name}' Secret '{k8s_name}' missing "
                        f"key '{k8s_key}' (sourced from KV "
                        f"'{entry['secretName']}')"
                    )
                    actual = base64.b64decode(encoded).decode("utf-8")
                    expected_value = expected_by_name[entry["secretName"]]["value"]
                    assert_secret_value_equals(
                        actual,
                        expected_value,
                        context=(
                            f"Site='{site_name}' Secret='{k8s_name}' "
                            f"Key='{k8s_key}' (multi-key)"
                        ),
                    )

    def test_grouped_entries_share_secret_sync_name(self, sync_secret_result):
        """`materializedSecrets` output reports the same `secretSyncName`
        for every entry that targets a shared `kubernetesSecretName`. The
        downstream contract is that one SecretSync ARM resource backs the
        whole multi-key Secret."""
        for site_name in site_names(sync_secret_result):
            step = assert_step_succeeded(
                sync_secret_result, site_name, "sync-secrets"
            )
            materialized = assert_output_exists(step, "materializedSecrets")
            by_k8s_name: dict[str, set[str]] = {}
            for entry in materialized:
                by_k8s_name.setdefault(
                    entry["kubernetesSecretName"], set()
                ).add(entry["secretSyncName"])
            for k8s_name, secret_sync_names in by_k8s_name.items():
                assert secret_sync_names == {k8s_name}, (
                    f"Site '{site_name}' kubernetesSecretName='{k8s_name}' "
                    f"reported {len(secret_sync_names)} distinct "
                    f"secretSyncName values {sorted(secret_sync_names)}. "
                    f"Expected exactly one matching the kubernetesSecretName."
                )


class TestSyncSecretsIdempotency:
    """Re-deploying the sample preserves every materialized Secret value.

    A regression where the controller silently re-creates a Secret on
    every reconcile would create observable gaps for dependent workloads.
    Redeploy with the same inputs and assert exact-bytes equality on
    every materialized Secret.
    """

    def test_redeploy_preserves_secret_values(
        self,
        orchestrator,
        selector,
        sync_secret_result,
        aio_namespace,
        kubectl_available,
    ):
        manifest_path = (
            WORKSPACE_PATH / "samples" / "secretsync-sample" / "manifest.yaml"
        )
        result2 = orchestrator.deploy(
            manifest_path=manifest_path,
            selector=selector,
        )
        assert result2.status is RunStatus.SUCCEEDED
        expected_by_name = {s["secretName"]: s for s in SAMPLE_SECRETS}
        for site_name in site_names(sync_secret_result):
            step = assert_step_succeeded(result2, site_name, "sync-secrets")
            materialized = assert_output_exists(step, "materializedSecrets")
            actual_names = {entry["secretName"] for entry in materialized}
            assert actual_names == set(expected_by_name), (
                f"Site '{site_name}': materialized secret-name set mismatch on "
                f"redeploy. Missing: {set(expected_by_name) - actual_names}. "
                f"Unexpected: {actual_names - set(expected_by_name)}."
            )
            for entry in materialized:
                expected = expected_by_name[entry["secretName"]]
                k8s_name = entry["kubernetesSecretName"]
                k8s_key = entry["kubernetesSecretKey"]
                secret = get_secret(k8s_name, aio_namespace)
                assert secret is not None, (
                    f"Secret '{k8s_name}' missing in '{aio_namespace}' after redeploy"
                )
                encoded = secret.get("data", {}).get(k8s_key)
                assert encoded is not None, (
                    f"Secret '{k8s_name}' missing key '{k8s_key}' after redeploy"
                )
                actual = base64.b64decode(encoded).decode("utf-8")
                assert_secret_value_equals(
                    actual,
                    expected["value"],
                    context=(
                        f"Site='{site_name}' Secret='{k8s_name}' Key='{k8s_key}' "
                        f"(after redeploy)"
                    ),
                )



class TestSyncSecretsAfterUpgrade:
    """A secret first synced after a cross-release upgrade reaches the cluster.

    Runs in the upgrade phase of a dispatch that selects `sync-secrets` with an
    `upgrade-to` release, so the Secret Store extension already runs the target
    release's version. Secrets synced before the upgrade stay in the cluster
    whatever that version does, so only a new secret shows that Secret Sync
    works after it. Skipped without a cross-release upgrade, and when Secret
    Sync is disabled.
    """

    def test_a_secret_added_after_the_upgrade_materializes(
        self, sync_secret_after_upgrade_result, aio_namespace, kubectl_available
    ):
        result, added = sync_secret_after_upgrade_result
        for site_name in site_names(result):
            step = assert_step_succeeded(result, site_name, "sync-secrets")
            materialized = assert_output_exists(step, "materializedSecrets")
            entries = [entry for entry in materialized if entry["secretName"] == added["secretName"]]
            assert len(entries) == 1, (
                f"Site '{site_name}': the sync after the upgrade reported "
                f"{len(entries)} entries for the added secret, not one."
            )
            (entry,) = entries
            spc_name = assert_output_exists(
                assert_step_succeeded(result, site_name, "secretsync"), "spcResourceName"
            )
            try:
                secret = wait_for_secret(
                    entry["kubernetesSecretName"],
                    aio_namespace,
                    expected_key=entry["kubernetesSecretKey"],
                    timeout=600,
                    interval=10,
                )
            except TimeoutError as e:
                diagnostic = dump_secretsync_status(entry["secretSyncName"], spc_name, aio_namespace)
                pytest.fail(f"{e}\n\n{diagnostic}")
            actual = base64.b64decode(secret["data"][entry["kubernetesSecretKey"]]).decode("utf-8")
            assert_secret_value_equals(
                actual,
                added["value"],
                context=f"Site='{site_name}' Secret='{entry['kubernetesSecretName']}' (after the upgrade)",
            )

class TestEnablementPreservesSyncedObjects:
    """Re-running enablement leaves the synced object list on the class.

    Both `enable-secretsync.bicep` and `sync-secrets.bicep` PUT the default
    Secret Provider Class, and a PUT replaces the fields it omits. Neither
    product manifest declares a `secrets` array, so day-2 enablement reaches
    the template with none and has to keep what the cluster already carries.

    This is the one sequence no other test covers. Every redeploy test re-runs
    the manifest it started with, whereas the failure here needs the sync step
    to establish the list and a different manifest to write the class next.
    Losing it stops the controller materializing every Kubernetes Secret, so
    the assertions below check the object list and then the Secrets themselves.
    """

    def test_day_two_enablement_keeps_object_list(
        self,
        orchestrator,
        selector,
        sync_secret_result,
        aio_namespace,
        kubectl_available,
    ):
        expected_names = {s["secretName"] for s in SAMPLE_SECRETS}

        spc_ids: dict[str, str] = {}
        for site_name in site_names(sync_secret_result):
            step = assert_step_succeeded(sync_secret_result, site_name, "secretsync")
            spc_ids[site_name] = assert_output_exists(step, "spcResourceId")

        # Baseline, so a failure below distinguishes "enablement dropped it"
        # from "the sync step never wrote it".
        for site_name, spc_id in spc_ids.items():
            objects = _read_spc_objects(spc_id)
            missing = expected_names - _object_names(objects)
            assert not missing, (
                f"Site '{site_name}': the sync step did not leave every sample "
                f"secret on the class. Missing: {sorted(missing)}."
            )

        # Day-2 enablement, the standalone path that declares no secrets.
        manifest_path = WORKSPACE_PATH / "manifests" / "secretsync" / "manifest.yaml"
        result = orchestrator.deploy(manifest_path=manifest_path, selector=selector)
        assert result.status is RunStatus.SUCCEEDED, (
            f"Day-2 enablement failed: status={result.status.value}"
        )

        for site_name, spc_id in spc_ids.items():
            assert_step_succeeded(result, site_name, "secretsync")
            objects = _read_spc_objects(spc_id)
            missing = expected_names - _object_names(objects)
            assert not missing, (
                f"Site '{site_name}': re-running enablement dropped "
                f"{sorted(missing)} from the class object list. The controller "
                f"stops materializing every Kubernetes Secret once the list is "
                f"replaced, so the secrets the sync step established are gone."
            )

        # The object list is the mechanism. These are the Secrets an operator
        # would notice, so assert them too rather than trusting the projection.
        for site_name in site_names(sync_secret_result):
            step = assert_step_succeeded(sync_secret_result, site_name, "sync-secrets")
            for entry in assert_output_exists(step, "materializedSecrets"):
                k8s_name = entry["kubernetesSecretName"]
                secret = wait_for_secret(k8s_name, aio_namespace)
                assert secret is not None, (
                    f"Site '{site_name}': Secret '{k8s_name}' is gone from "
                    f"'{aio_namespace}' after re-running enablement."
                )
                assert entry["kubernetesSecretKey"] in secret.get("data", {}), (
                    f"Site '{site_name}': Secret '{k8s_name}' lost key "
                    f"'{entry['kubernetesSecretKey']}' after re-running enablement."
                )


def _read_spc_objects(spc_resource_id: str) -> str:
    """Return `properties.objects` off the Secret Provider Class, or empty."""
    proc = run_az(
        ["az", "resource", "show", "--ids", spc_resource_id, "-o", "json"],
        timeout=180,
    )
    payload = json.loads(proc.stdout)
    return (payload.get("properties") or {}).get("objects") or ""


def _object_names(objects_yaml: str) -> set[str]:
    """Extract the `objectName` values from the class's objects document.

    The document is a YAML string of literal blocks rather than structured
    data, so the names are read by line prefix. An unparseable or empty
    document yields an empty set, which the callers report as missing names.
    """
    names: set[str] = set()
    for line in objects_yaml.splitlines():
        stripped = line.strip()
        if stripped.startswith("objectName:"):
            names.add(stripped.split(":", 1)[1].strip())
    return names


def _discover_caller_principal() -> tuple[str, str]:
    """Return `(object_id, assignee_principal_type)` for the current `az` caller.

    Dispatches on `az account show --query user.type`:

    - `user`: query Graph for the signed-in user's object id.
    - `servicePrincipal` (also returned for managed identities): query the
      service principal by its appId.

    Returns:
        (object_id, principal_type) where principal_type is one of
        `"User"` or `"ServicePrincipal"`, suitable for
        `--assignee-principal-type` on `az role assignment create`.

    Raises:
        RuntimeError: if `az account show` returns an unsupported `type`.
    """
    account = json.loads(run_az(
        ["az", "account", "show", "--query", "user", "-o", "json"]
    ).stdout)
    user_name = account.get("name", "")
    user_type = account.get("type", "")
    if user_type == "user":
        oid = run_az(
            ["az", "ad", "signed-in-user", "show", "--query", "id", "-o", "tsv"]
        ).stdout.strip()
        return oid, "User"
    if user_type == "servicePrincipal":
        oid = run_az(
            ["az", "ad", "sp", "show", "--id", user_name, "--query", "id", "-o", "tsv"]
        ).stdout.strip()
        return oid, "ServicePrincipal"
    raise RuntimeError(f"Unsupported az caller type: {user_type!r}")


class TestSyncSecretsExistingKvSecret:
    """Cover the `createInKv: false` branch of sync-secrets.bicep.

    The default sample exercises only `createInKv: true` (write to Key Vault
    then sync to the cluster). Customers who already manage Key Vault
    secrets out of band need the inverse path: scalekit must update the SPC
    objects list and create a SecretSync ARM resource pointing at the
    pre-existing Key Vault secret without re-writing it. This test
    pre-creates the Key Vault secret directly, then re-deploys
    sync-secrets.bicep with the full sample set plus the new entry marked
    `createInKv: false`, and asserts the value materializes on the cluster.

    The sample manifest cannot exercise this branch because siteops
    resolves chaining parameter files workspace-relative and we do not put
    test-only fixtures into the customer-facing workspace. The deploy is
    therefore driven via `az deployment group create` against the same
    bicep the customer-facing path uses.

    Cluster-state contract: this test runs the SPC through two PUTs. The
    first PUT writes SAMPLE_SECRETS + the new test entry. The second
    (cleanup) PUT writes SAMPLE_SECRETS only, restoring baseline before
    the test-only KV secret is purged so the SPC never carries a dangling
    objectName referencing a deleted secret. Existing tags on the SPC are
    read upfront and round-tripped through both PUTs so they are not
    wiped. Not safe to run under pytest-xdist alongside other secret-sync
    tests because the SPC name is global.

    RBAC: enable-secretsync.bicep grants only the secretsync managed
    identity on the vault (read-only). The running `az` caller has no
    data-plane role by default, so the test grants itself `Key Vault
    Secrets Officer` scoped to the vault for the duration of the test,
    then deletes the assignment in cleanup. The assignment uses a per-run
    uuid name so parallel runners do not race on the same (principal,
    role, scope) tuple.

    Secret-value hygiene: the test value never enters argv. It is staged
    to a 0600 file in tmp_path and passed via `az keyvault secret set
    --file`. All `az` calls go through a local wrapper that uses
    `check=False` and raises a redacted RuntimeError on failure so a
    misbehaving CLI that echoes input on stderr cannot leak the value.
    """

    def test_existing_kv_secret_materializes(
        self,
        orchestrator,
        selector,
        sync_secret_result,
        aio_namespace,
        kubectl_available,
        tmp_path,
    ):
        manifest_path = (
            WORKSPACE_PATH / "samples" / "secretsync-sample" / "manifest.yaml"
        )
        manifest = Manifest.from_file(manifest_path, workspace_root=WORKSPACE_PATH)
        sites = orchestrator.resolve_sites(manifest, selector)
        site_by_name = {s.name: s for s in sites}

        # First site only. Multi-site materialization is already covered by
        # TestSyncSecretsMaterialize. A per-site loop would double the
        # deploy cost without adding coverage of the createInKv branch.
        site_name = site_names(sync_secret_result)[0]
        site = site_by_name[site_name]

        resolve_aio_step = assert_step_succeeded(
            sync_secret_result, site_name, "resolve-aio"
        )
        custom_location_name = assert_output_exists(
            resolve_aio_step, "customLocationName"
        )
        instance_location = assert_output_exists(resolve_aio_step, "instanceLocation")

        secretsync_step = assert_step_succeeded(
            sync_secret_result, site_name, "secretsync"
        )
        kv_name = assert_output_exists(secretsync_step, "keyVaultName")
        spc_name = assert_output_exists(secretsync_step, "spcResourceName")
        mi_client_id = assert_output_exists(
            secretsync_step, "managedIdentityClientId"
        )

        # Round-trip the SPC's current tags so the PUT does not strip
        # whatever the prior siteops deploy stamped. The bicep applies one
        # tags object to the SPC, the KV writes, and every SecretSync, so
        # the SPC's tags are a faithful representation of baseline state.
        spc_resource_id = (
            f"/subscriptions/{site.subscription}"
            f"/resourceGroups/{site.resource_group}"
            f"/providers/Microsoft.SecretSyncController"
            f"/azureKeyVaultSecretProviderClasses/{spc_name}"
        )
        spc_show = run_az([
            "az", "resource", "show",
            "--ids", spc_resource_id,
            "--api-version", "2024-08-21-preview",
            "-o", "json",
        ])
        spc_tags = json.loads(spc_show.stdout).get("tags") or {}

        suffix = uuid.uuid4().hex[:8]
        kv_secret_name = f"existing-test-{suffix}"
        k8s_secret_name = f"existing-test-{suffix}"
        k8s_secret_key = "value"
        secret_value = f"existing-value-{suffix}"

        # Grant the running az caller `Key Vault Secrets Officer` on the
        # vault so the test can write the pre-existing secret out of band.
        # enable-secretsync.bicep grants only the secretsync managed
        # identity (read-only) on the vault. The role assignment uses a
        # per-run uuid name so parallel runners do not race on (principal,
        # role, scope). Cleanup deletes by --ids and never touches another
        # runner's assignment.
        caller_oid, caller_principal_type = _discover_caller_principal()
        vault_id = (
            f"/subscriptions/{site.subscription}"
            f"/resourceGroups/{site.resource_group}"
            f"/providers/Microsoft.KeyVault/vaults/{kv_name}"
        )
        role_assignment_name = str(uuid.uuid4())
        run_az([
            "az", "role", "assignment", "create",
            "--assignee-object-id", caller_oid,
            "--assignee-principal-type", caller_principal_type,
            "--role", "Key Vault Secrets Officer",
            "--scope", vault_id,
            "--name", role_assignment_name,
            "-o", "none",
        ])

        # Verify the assignment exists before polling. If `create` succeeded
        # but `list` returns empty, the management-plane projection is
        # lagging and we surface a distinct error to keep "propagation
        # in progress" from being conflated with "grant never happened".
        assignment_list = json.loads(run_az([
            "az", "role", "assignment", "list",
            "--assignee", caller_oid,
            "--scope", vault_id,
            "--role", "Key Vault Secrets Officer",
            "-o", "json",
        ]).stdout)
        if not assignment_list:
            raise RuntimeError(
                "Role assignment created but does not appear in list query. "
                "Management-plane projection may be lagging."
            )

        bicep_path = (
            WORKSPACE_PATH / "templates" / "secretsync" / "sync-secrets.bicep"
        )
        sample_secrets_input = [
            {
                "secretName": s["secretName"],
                "kubernetesSecretName": s["kubernetesSecretName"],
                "kubernetesSecretKey": s["kubernetesSecretKey"],
            }
            for s in SAMPLE_SECRETS
        ]
        sample_values_input = {
            s["secretName"]: s["value"] for s in SAMPLE_SECRETS
        }

        deploy_param_files: list[os.PathLike] = []

        def _az_deploy_sync_secrets(secrets, values, label, *, redact=()):
            params = {
                "$schema": (
                    "https://schema.management.azure.com/schemas/2019-04-01/"
                    "deploymentParameters.json#"
                ),
                "contentVersion": "1.0.0.0",
                "parameters": {
                    "keyVaultName": {"value": kv_name},
                    "customLocationName": {"value": custom_location_name},
                    "spcName": {"value": spc_name},
                    "managedIdentityClientId": {"value": mi_client_id},
                    "instanceLocation": {"value": instance_location},
                    "secrets": {"value": secrets},
                    "secretValues": {"value": values},
                    "tags": {"value": spc_tags},
                },
            }
            params_path = tmp_path / f"sync-secrets-{label}.params.json"
            params_path.write_text(json.dumps(params))
            # 0600 prevents any other user on the runner from reading the
            # secretValues block while the file is on disk. tmp_path is
            # already in a per-user dir on GH runners. This is defense in
            # depth.
            os.chmod(params_path, 0o600)
            deploy_param_files.append(params_path)
            run_az(
                [
                    "az", "deployment", "group", "create",
                    "-g", site.resource_group,
                    "--subscription", site.subscription,
                    "-f", str(bicep_path),
                    "-p", f"@{params_path}",
                    "-o", "none",
                    "--name", f"sync-secrets-test-{suffix}-{label}",
                ],
                timeout=600,
                redact=redact,
            )

        # Stage the secret value in a 0600 file so it never enters argv
        # (argv would otherwise show up in `ps`, in any subprocess error
        # chain, and in pytest --showlocals frame dumps).
        secret_value_path = tmp_path / "kv-secret-value.txt"
        secret_value_path.write_text(secret_value)
        os.chmod(secret_value_path, 0o600)

        try:
            # Poll-until-success on the actual KV write. Azure RBAC
            # propagation is typically 30 to 90 seconds. The KV `set` is
            # idempotent, so using it as the readiness probe is safe.
            deadline = time.monotonic() + 90.0
            last_error: str | None = None
            while time.monotonic() < deadline:
                try:
                    run_az(
                        [
                            "az", "keyvault", "secret", "set",
                            "--vault-name", kv_name,
                            "--name", kv_secret_name,
                            "--file", str(secret_value_path),
                            "--encoding", "utf-8",
                            "--subscription", site.subscription,
                            "-o", "none",
                        ],
                        redact=(secret_value,),
                    )
                    last_error = None
                    break
                except RuntimeError as e:
                    last_error = str(e)
                    if (
                        "Forbidden" not in last_error
                        and "AuthorizationFailed" not in last_error
                    ):
                        raise
                    time.sleep(10)
            if last_error is not None:
                raise RuntimeError(
                    "Role assignment grant did not propagate within 90s. "
                    f"Last KV set error: {last_error}"
                )

            # PUT the SPC with SAMPLE_SECRETS plus the new createInKv:false
            # entry. The full union preserves the sample SecretSyncs already
            # established by sync_secret_result so they are not orphaned mid
            # test.
            test_secrets = sample_secrets_input + [
                {
                    "secretName": kv_secret_name,
                    "kubernetesSecretName": k8s_secret_name,
                    "kubernetesSecretKey": k8s_secret_key,
                    "createInKv": False,
                }
            ]
            _az_deploy_sync_secrets(
                test_secrets,
                sample_values_input,
                "with-existing",
                redact=tuple(sample_values_input.values()),
            )

            try:
                secret = wait_for_secret(
                    k8s_secret_name,
                    aio_namespace,
                    expected_key=k8s_secret_key,
                    timeout=600,
                    interval=10,
                )
            except TimeoutError as e:
                diagnostic = dump_secretsync_status(
                    k8s_secret_name, spc_name, aio_namespace
                )
                pytest.fail(f"{e}\n\n{diagnostic}")
            encoded = secret["data"][k8s_secret_key]
            actual = base64.b64decode(encoded).decode("utf-8")
            assert_secret_value_equals(
                actual,
                secret_value,
                context=(
                    f"Site='{site_name}' Secret='{k8s_secret_name}' "
                    f"Key='{k8s_secret_key}' (createInKv:false)"
                ),
            )
        finally:
            # Restore the SPC objects list to baseline BEFORE deleting the
            # KV secret so the SPC never references a missing object name
            # (the SecretSync controller would error on the dangling ref
            # and pollute subsequent test status reads).
            try:
                _az_deploy_sync_secrets(
                    sample_secrets_input,
                    sample_values_input,
                    "restore",
                    redact=tuple(sample_values_input.values()),
                )
            except RuntimeError as e:
                sys.stderr.write(f"[cleanup] baseline SPC restore failed: {e}\n")

            secretsync_resource_id = (
                f"/subscriptions/{site.subscription}"
                f"/resourceGroups/{site.resource_group}"
                f"/providers/Microsoft.SecretSyncController"
                f"/secretSyncs/{k8s_secret_name}"
            )
            try:
                run_az([
                    "az", "resource", "delete",
                    "--ids", secretsync_resource_id,
                    "-o", "none",
                ])
            except RuntimeError as e:
                sys.stderr.write(f"[cleanup] SecretSync ARM delete failed: {e}\n")

            try:
                delete_resource("secret", k8s_secret_name, aio_namespace)
            except KubectlError as e:
                sys.stderr.write(f"[cleanup] K8s Secret delete failed: {e}\n")

            try:
                run_az([
                    "az", "keyvault", "secret", "delete",
                    "--vault-name", kv_name,
                    "--name", kv_secret_name,
                    "--subscription", site.subscription,
                    "-o", "none",
                ])
            except RuntimeError as e:
                sys.stderr.write(f"[cleanup] KV secret delete failed: {e}\n")

            # Purge so a re-run with the same uuid (vanishingly unlikely)
            # would not collide on the soft-delete tombstone.
            # `Key Vault Secrets Officer` includes the purge data action.
            # Purge protection is not set on the vault by
            # enable-secretsync.bicep, so this is expected to succeed.
            try:
                run_az([
                    "az", "keyvault", "secret", "purge",
                    "--vault-name", kv_name,
                    "--name", kv_secret_name,
                    "--subscription", site.subscription,
                    "-o", "none",
                ])
            except RuntimeError as e:
                sys.stderr.write(f"[cleanup] KV secret purge failed: {e}\n")

            try:
                run_az([
                    "az", "role", "assignment", "delete",
                    "--ids",
                    f"{vault_id}/providers/Microsoft.Authorization"
                    f"/roleAssignments/{role_assignment_name}",
                    "-o", "none",
                ])
            except RuntimeError as e:
                sys.stderr.write(
                    f"[cleanup] role assignment delete failed: {e}\n"
                )

            # Explicit unlink for the on-disk secret material. tmp_path is
            # cleaned by pytest but defense in depth removes the files
            # immediately so they cannot be read after the test body exits.
            for path in (secret_value_path, *deploy_param_files):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
