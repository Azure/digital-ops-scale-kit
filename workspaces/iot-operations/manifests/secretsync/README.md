# Enable Secret Sync

Enable Secret Sync, backed by workload identity, on an existing AIO instance.
This standalone operation performs enablement directly. The optional
Secret Sync path inside [aio-install](../aio-install/README.md) is controlled
by that manifest's Site capability flag.

## Use an existing instance ID

With an approved source named `official` that you enrolled independently, select the release
from its instructions and supply the existing AIO 2607, 2608 or 2609 instance ID:

```text
siteops deploy secretsync --source "official@<release>" --input "instance=<AIO-instance-resource-ID>"
```

The authorized reads resolve the instance's custom location and Arc cluster
within the same subscription and resource group. They verify existing OIDC
and workload identity before deployment. The operation uses the actual
instance name and the API shared by those releases. It does not reinstall
AIO, change extension versions or guess the installed AIO release.
The `2609` content profile supplies the pinned API configuration only.
Deploy displays the prepared plan and asks for confirmation before executing
it. Use `--yes` for unattended execution, or `plan` for a separate preview.

`siteName`, `environment`, `country` and `existingVault` are optional answers.
The default Site name is derived from the associated cluster. Keep an explicit
name when reusing older Site configuration. See
[guided inputs](../../../../docs/guided-inputs.md#enable-secret-sync-on-an-existing-instance)
for answer files and the route with an existing vault.

For an existing AIO 2610 instance, use the [route with configured
Sites](#review-and-deploy) with `properties.aioRelease: "2610"` and the
instance's actual name in `parameters.aioInstanceName`.

## Prerequisites and configuration

The existing connected cluster must already have OIDC issuer and workload
identity enabled. On every route, the `check-secretsync-prerequisites` step
reads both and the issuer URL, and stops before any Secret Sync write when
one is missing. For the route with configured Sites, confirm its subscription, resource group,
`properties.aioRelease` and instance name. Use
`parameters.aioInstanceName` for an instance that does not follow the
convention derived from the Site.

Enablement can create or configure a user-assigned identity, Key Vault,
federation, role assignments and a Secret Provider Class, and update the
instance's Secret Sync configuration. Review the
[Secret Sync reference](../../../../docs/secret-sync.md) for settings that
cover an existing vault, permissions and object preservation.

The deployment identity needs Contributor at the deployment scope.
Enablement also assigns Key Vault Secrets User and Key Vault Reader to its
managed identity on the vault (`Microsoft.Authorization/roleAssignments/write`),
so the identity needs Role Based Access Control Administrator with a
condition that allows only those two roles: at the vault for an existing
vault, or at the Site's resource group when enablement creates the vault.
For an existing vault in another resource group, a nested deployment there
writes the assignments, so the identity also needs permission to deploy in
that resource group. With `skipSecretSyncKeyVaultRoleAssignments: true` or
`skipAllRoleAssignments: true`, and `aio.role-assignment-control/v1` in the
Site's `requiredFeatures`, enablement writes no role assignments and needs no
role assignment rights. Grant both roles yourself, before enablement when
the vault and the identity already exist, or after it, as
[deploy without role assignment rights](../../../../docs/ci-cd-setup.md#deploy-without-role-assignment-rights)
shows. `skipRoleAssignments`, the earlier name of
`skipSecretSyncKeyVaultRoleAssignments`, still works.
[Assign Azure roles](../../../../docs/ci-cd-setup.md#assign-azure-roles)
shows the condition.
Resource creation can incur Azure charges. Planning does not establish
effective authorization or cluster readiness.

## Review and deploy

For configured Sites, run from the repository root:

```bash
siteops -w workspaces/iot-operations plan manifests/secretsync/manifest.yaml -l name=<site>
siteops -w workspaces/iot-operations deploy manifests/secretsync/manifest.yaml -l name=<site>
```

Replace `<site>` with the configured Site. The explicit selector replaces
the default selector for the development fleet.

## Enablement and secret materialization

Enablement alone is not proof that a selected Key Vault value materialized in
Kubernetes. Secret population and SecretSync resources have their own
ownership and observation requirements. The
[Secret Sync sample](../../samples/secretsync-sample/README.md) demonstrates
those steps using deliberately replaceable placeholder values.

Keep real values in authorized private configuration. Review Secret Provider
Class object ownership before applying another declaration.

## Removal

Removing a selection does not automatically remove identities, permissions,
vault data or synchronized resources. Follow the reference's removal guidance
for the objects you own. There is no automatic rollback of partial changes.
