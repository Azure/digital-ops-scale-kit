# CI/CD Setup

This guide covers CI/CD configuration for automated testing and deployments.
Deployment steps, wait steps and resource reads need Azure CLI. `kubectl`
steps also need `kubectl` and the Azure CLI connectedk8s extension, as
described in [Azure CLI and az login](install-siteops.md#azure-cli-and-az-login).
The platforms install the Site Ops engine differently:

| Platform | Location | Engine installation | Role |
|----------|----------|---------------------|------|
| [GitHub Actions](#github-actions) | `.github/workflows/` | pip installs the selected checkout in editable mode, or the optional `siteops-source` pip specification. Neither route verifies a signed release. | Deployment from a repository checkout, CI, and every Site Ops and Scale Kit release |
| [Azure DevOps](#azure-devops) | `.pipelines/` | The verified bootstrap installs the signed engine selected by a release, unless reviewed YAML selects `siteopsSource` or `installDev` explicitly | Consumer deployment, including reusable templates referenced from another repository |

The GitHub Actions deploy workflow is a route for this repository and its
forks. It deploys workspace content from the checkout and installs the Site
Ops engine from that checkout, or from an explicit `siteops-source` pip
specification. The Azure Pipelines templates install an identified release
engine through the verified bootstrap, select workspace content and Site
configuration, then plan, deploy and check outcomes. Other repositories can
reference these templates. Building, signing and publishing Site Ops or Scale
Kit release assets belongs to the GitHub Actions release workflows, not these
ADO deployment pipelines.

## Prerequisites

1. Azure subscription with resources to deploy
2. GitHub repository with Actions enabled **or** Azure DevOps project with Pipelines enabled
3. Microsoft Entra application for OIDC or Workload Identity Federation

## Azure roles

The identity that deploys needs the same Azure roles on every route: your
own sign-in for a local deployment, the GitHub Actions application, or the
Azure DevOps service connection. The examples assign them to `$APP_ID`,
the application that [Create a Microsoft Entra application](#1-create-a-microsoft-entra-application)
creates. For another identity, pass its client ID or object ID.

### Assign Azure roles

Give the deployment identity Contributor at the narrowest scope that covers what it deploys, usually the Site resource groups. A step at subscription scope, such as a global Edge Site, needs Contributor on the subscription. Contributor alone is enough when the manifests you deploy create no role assignments:

```bash
az role assignment create \
  --assignee $APP_ID \
  --role "Contributor" \
  --scope /subscriptions/<subscription-id>/resourceGroups/<resource-group>
```

**When an operation writes role assignments:** the content assigns roles to the managed identities it uses, so the deployment identity also needs Role Based Access Control Administrator, with a condition that lets it assign and remove only the roles that operation writes, and only for service principals. An operation that writes none, such as `aio-upgrade`, needs no role assignment rights.

| Role | ID | Written by, and on | Setting that leaves the grant to you |
| ---- | -- | ------------------ | ------------------------------------ |
| Storage Blob Data Contributor | `ba92f5b4-2d11-453d-a403-e96b0029c9fe` | `aio-install`, to the schema registry on its storage container | `skipSchemaRegistryStorageRoleAssignments: true` |
| Azure Device Registry Administrator | `12675fd7-7f59-493f-9201-f7944860a2f1` | `aio-install`, to the AIO extension on the schema registry | `skipAioSchemaRegistryRoleAssignments: true` |
| Key Vault Secrets User | `4633458b-17de-408a-b874-0445c86b69e6` | Secret Sync, to its managed identity on the Key Vault | `skipSecretSyncKeyVaultRoleAssignments: true` |
| Key Vault Reader | `21090545-7ca7-4776-b22c-e363652d74d2` | Secret Sync, to its managed identity on the Key Vault | `skipSecretSyncKeyVaultRoleAssignments: true` |
| Azure Event Hubs Data Sender | `2b629674-e913-4c01-ae53-ef4638d8f975` | The OPC UA solution sample, to the AIO extension on its Event Hubs namespace | `createRoleAssignment: false` |

`skipAllRoleAssignments: true` leaves every role in the table to you, and any grant that later content adds. Each other setting leaves only the rows that name it, and a later grant always gets its own setting, so that coverage never changes. A Site that sets one of these to `true` lists the content feature `aio.role-assignment-control/v1`, as [Deploy without role assignment rights](#deploy-without-role-assignment-rights) shows, and you grant the roles it leaves to you, before the operation when the principal and scope exist or after the deployment creates them.

The example allows the four roles that `aio-install` with Secret Sync writes, at the Site's resource group, which holds the schema registry and, unless you name an existing vault, the Key Vault. Keep only the IDs of the roles your operations write, in both lists, and delegate at the narrowest scope that holds the resources they write on:

```bash
az role assignment create \
  --assignee $APP_ID \
  --role "Role Based Access Control Administrator" \
  --scope /subscriptions/<subscription-id>/resourceGroups/<resource-group> \
  --condition $'((!(ActionMatches{\'Microsoft.Authorization/roleAssignments/write\'})) OR (@Request[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {ba92f5b4-2d11-453d-a403-e96b0029c9fe, 12675fd7-7f59-493f-9201-f7944860a2f1, 4633458b-17de-408a-b874-0445c86b69e6, 21090545-7ca7-4776-b22c-e363652d74d2} AND @Request[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {\'ServicePrincipal\'})) AND ((!(ActionMatches{\'Microsoft.Authorization/roleAssignments/delete\'})) OR (@Resource[Microsoft.Authorization/roleAssignments:RoleDefinitionId] ForAnyOfAnyValues:GuidEquals {ba92f5b4-2d11-453d-a403-e96b0029c9fe, 12675fd7-7f59-493f-9201-f7944860a2f1, 4633458b-17de-408a-b874-0445c86b69e6, 21090545-7ca7-4776-b22c-e363652d74d2} AND @Resource[Microsoft.Authorization/roleAssignments:PrincipalType] ForAnyOfAnyValues:StringEqualsIgnoreCase {\'ServicePrincipal\'}))' \
  --condition-version "2.0"
```

The condition follows Microsoft's [example that constrains roles and principal types](https://learn.microsoft.com/azure/role-based-access-control/delegate-role-assignments-examples#example-constrain-roles-and-principal-types).

Secret Sync writes its two assignments on the Key Vault. For an existing vault, delegate only those two roles, at the vault. When that vault is in another resource group, a nested deployment there writes the assignments, so the identity also needs permission to deploy in that resource group. With both Key Vault roles already granted and `skipSecretSyncKeyVaultRoleAssignments: true`, the `secretsync` Manifest writes no role assignments and needs no role assignment rights. The standalone OPC UA solution sample writes only Azure Event Hubs Data Sender, on the Event Hubs namespace that it creates in the Site's resource group. That namespace does not exist before the first deployment, so delegate that one role at the Site's resource group. With `createRoleAssignment: false` or `skipAllRoleAssignments: true`, the sample needs no role assignment rights, and you grant Sender on the namespace after it exists. The composed `aio-with-opc-ua` sample also writes the `aio-install` roles.

With v1.0.0b7, `aio-install` assigns Contributor (`b24988ac-6180-42a0-ab88-20f7382dd24c`) to the AIO extension on the schema registry instead of Azure Device Registry Administrator, so allow that ID in the condition in its place. The v1.0.0b7 version of this guide granted Owner on the subscription with a condition that blocks only privileged roles. That recipe is historical, and these operations do not need it.

### Deploy without role assignment rights

A deployment identity with Contributor alone can install AIO and enable Secret Sync when the Site skips every role assignment. Set `skipAllRoleAssignments: true` in the Site's parameters, and list the content feature that the skip needs:

```yaml
requiredFeatures: [aio.role-assignment-control/v1]
parameters:
  skipAllRoleAssignments: true
```

With typed answers, pass `--input skipAllRoleAssignments=true`. `siteops inputs --save-site` then writes the Site with the feature. Content without the new skips, such as v1.0.0b7, which has only the earlier Key Vault skip, refuses a Site that lists the feature instead of creating the grants. A v1.0.0b7 run that selects Sites by label with `-l` reads every Site in its Site directories, so it stops when any of them lists the feature: move every pipeline that reads the directory to v1.0.0b8 before a Site there, or one that `--save-site` writes there, lists it. Validation refuses a Site that sets a skip to `true` without the feature, with [`content.site-feature-undeclared`](diagnostics.md#contentsite-feature-undeclared).

The plan confirms the skip under the Site's `Settings changed from their defaults:`, such as `parameters.skipAllRoleAssignments: true`. Check that the line lists each skip you set. A Site key that differs from a skip by a word, such as `skipSchemaRegistryRoleAssignments`, is not that skip and is ignored without a warning. It still marks the `schema-registry-role` step with `+`, since that step runs, but with `skipAllRoleAssignments` or `skipAioSchemaRegistryRoleAssignments` its deployment writes no role assignment.

To skip one grant, such as one that already exists under another name, set its own skip instead: `skipSchemaRegistryStorageRoleAssignments`, `skipAioSchemaRegistryRoleAssignments` or `skipSecretSyncKeyVaultRoleAssignments`. Each needs the same content feature. `skipRoleAssignments`, the earlier name of `skipSecretSyncKeyVaultRoleAssignments`, still works without the feature, with a [`deprecation.site-path-renamed`](diagnostics.md#deprecationsite-path-renamed) warning.

Installation does not wait for the grants. They are used only when AIO writes schemas and Secret Sync reads secrets, so an administrator grants each role after the deployment and before you add a workload:

| Role | Principal | Scope |
| ---- | --------- | ----- |
| Storage Blob Data Contributor | The schema registry's identity | The schema registry's storage container |
| Azure Device Registry Administrator | The AIO extension's identity | The schema registry |
| Key Vault Secrets User and Key Vault Reader | The Secret Sync managed identity | The Key Vault, only with Secret Sync |
| Azure Event Hubs Data Sender | The AIO extension's identity | The OPC UA solution sample's Event Hubs namespace, only with that sample |

Look up each principal and scope:

```bash
# The schema registry's identity and the container that it uses. The registry is named <site>-sr unless the Site sets schemaRegistryName
az resource show --resource-type Microsoft.DeviceRegistry/schemaRegistries --resource-group "<resource-group>" --name "<schema-registry>" --query "{principalId: identity.principalId, registry: id, container: properties.storageAccountContainerUrl}"
# The storage account named in that container URL
az storage account show --resource-group "<resource-group>" --name "<storage-account>" --query id -o tsv
# The AIO extension's identity, with the k8s-extension Azure CLI extension (az extension add --name k8s-extension)
az k8s-extension list --cluster-type connectedClusters --cluster-name "<cluster>" --resource-group "<resource-group>" --query "[?extensionType=='microsoft.iotoperations'].identity.principalId" -o tsv
# The Secret Sync managed identity, named mi-aio-... unless the Site sets managedIdentityName
az identity list --resource-group "<resource-group>" --query "[?starts_with(name, 'mi-aio-')].{name: name, principalId: principalId}"
# The Key Vault that Secret Sync created, named kvaio... unless the Site sets keyVaultName.
# With existingKeyVaultResourceId, that ID is the scope.
az keyvault list --resource-group "<resource-group>" --query "[?starts_with(name, 'kvaio')].id" -o tsv
# The OPC UA solution sample's Event Hubs namespace, named aio-eh-... unless the Site sets eventHubName
az eventhubs namespace list --resource-group "<resource-group>" --query "[?starts_with(name, 'aio-eh-')].id" -o tsv
```

Grant each role with its ID from the table in [Assign Azure roles](#assign-azure-roles). The container's scope is `<storage-account-ID>/blobServices/default/containers/<container>`. Then confirm the grants:

```bash
az role assignment create --assignee-object-id "<principal-ID>" --assignee-principal-type ServicePrincipal --role "<role-ID>" --scope "<scope>"
az role assignment list --assignee "<principal-ID>" --scope "<scope>" --query "[].roleDefinitionName" -o tsv
```

A new grant can take several minutes to take effect. Then observe AIO readiness, as the [`aio-install` guide](../workspaces/iot-operations/manifests/aio-install/README.md) describes, before you add a workload.

A skip leaves grants made earlier in place, because Site Ops deletes nothing. If you later deploy without the skip, the content's own assignment for a role you granted under another name fails with `RoleAssignmentExists`. Keep the skip, or remove your assignment first.

## GitHub Actions

### Workflows

| Workflow | Trigger | Purpose |
|----------|---------|---------|
| `ci.yaml` | Push, pull request, manual | Lint Python, run unit tests, run the Linux (Ubuntu 26.04) bootstrap tests and the Windows bootstrap and engine tests, check that every unit test skipped on Linux runs on Windows, install Site Ops from the commit's Git URL with pip to validate and describe consumer content, run the [restricted networks](install-siteops.md#restricted-networks) commands with selected GitHub hosts blocked, and validate Bicep templates and manifests. Manual run modes add the [release checks](releasing.md#choose-the-right-workflow). |
| `deploy.yaml` | Manual (`workflow_dispatch`) | Deploy infrastructure to Azure |
| `_siteops-deploy.yaml` | Called by deploy.yaml | Reusable deployment logic |
| `integration-test.yaml` | Manual (`workflow_dispatch`) | Run the integration pytest suite against an environment already deployed by `deploy.yaml` |
| `e2e-test.yaml` | Manual (`workflow_dispatch`) | E2E for the full stack: k3s + Arc + AIO deploy + integration tests (see [E2E testing](e2e-testing.md)) |
| `release.yaml` | Push to `main` that changes a release declaration or its notes, manual (`workflow_dispatch`) | Prepare, accept and publish a reviewed release after approval (see [Release guide](releasing.md)) |
| `codeql.yaml` | Push and pull request to `main`, weekly schedule | CodeQL security analysis of the workflows and Python source |

### Azure OIDC Configuration

OIDC (OpenID Connect) allows GitHub Actions to authenticate to Azure without storing secrets. Examples use bash syntax.

#### 1. Create a Microsoft Entra application

```bash
# Create app registration
az ad app create --display-name "siteops-github-actions"

# Note the appId (client ID) from output
APP_ID=$(az ad app list --display-name "siteops-github-actions" --query "[0].appId" -o tsv)

# Create service principal
az ad sp create --id $APP_ID
```

#### 2. Create federated credentials

```bash
# For main branch deployments
az ad app federated-credential create \
  --id $APP_ID \
  --parameters '{
    "name": "github-main",
    "issuer": "https://token.actions.githubusercontent.com",
    "subject": "repo:YOUR-ORG/YOUR-REPO:ref:refs/heads/main",
    "audiences": ["api://AzureADTokenExchange"]
  }'

# For environment-based deployments (recommended)
for ENV in dev staging prod; do
  az ad app federated-credential create \
    --id $APP_ID \
    --parameters "{
      \"name\": \"github-env-$ENV\",
      \"issuer\": \"https://token.actions.githubusercontent.com\",
      \"subject\": \"repo:YOUR-ORG/YOUR-REPO:environment:$ENV\",
      \"audiences\": [\"api://AzureADTokenExchange\"]
    }"
done
```

Alternatively, configure the subject to match a branch (`ref:refs/heads/main`), pull request (`pull_request`), or tag (`ref:refs/tags/v*`) instead of an environment.

#### 3. Assign Azure roles

Give the deployment identity the roles that [Azure roles](#azure-roles)
describes.

#### Kubernetes RBAC for Arc proxy operations

If your manifests include `kubectl` steps that execute via Arc proxy (Cluster Connect), the CI/CD service principal needs authorization to perform operations inside the Kubernetes cluster. The [Azure roles](#azure-roles) control access to Azure resources. They do not grant permissions within Kubernetes itself.

There are two approaches to grant this access:

- **Azure RBAC for Arc-enabled Kubernetes**: Assign Azure roles like `Azure Arc Kubernetes Cluster Admin` or a custom role to the service principal, scoped to the cluster resource. This is managed entirely through Azure and requires [Azure RBAC to be enabled on the cluster](https://learn.microsoft.com/azure/azure-arc/kubernetes/azure-rbac).
- **Kubernetes RBAC**: Create a `RoleBinding` or `ClusterRoleBinding` on the cluster itself, referencing the service principal's object ID.

The following Kubernetes RBAC example grants broad access for development. Replace it with a role that grants least privilege for production:

```bash
# Replace <object-id> with the service principal's object ID
# Replace <namespace> with the target namespace (e.g., azure-iot-operations)

kubectl create namespace <namespace> --dry-run=client -o yaml | kubectl apply -f -

kubectl create rolebinding ci-cluster-admin \
  --clusterrole=cluster-admin \
  --user=<object-id> \
  --namespace=<namespace>
```

> **Note:** `cluster-admin` is convenient for getting started but grants full access to the namespace. For production, create a custom `ClusterRole` scoped to the specific resources your manifests manage, or use Azure RBAC with a narrowly scoped role.

This configuration applies to one cluster and must be repeated for each cluster connected to Azure Arc that the CI/CD pipeline deploys to.

#### 4. Configure GitHub secrets

Go to **Settings → Secrets and variables → Actions** and add:

| Secret | Required | Description |
|--------|----------|-------------|
| `AZURE_CLIENT_ID` | Yes | Microsoft Entra application client ID |
| `AZURE_TENANT_ID` | Yes | Microsoft Entra tenant ID |
| `AZURE_SUBSCRIPTION_ID` | Yes | Default subscription for OIDC login |
| `SITE_OVERRIDES` | No | JSON object with overrides for each Site (see below) |

#### 5. Configure GitHub environments

Go to **Settings → Environments** and create:

#### `dev` environment

- No protection rules (deploys immediately)

#### `staging` environment

- Required reviewers: 1 person
- Deployment branches: `main` only

#### `prod` environment

- Required reviewers: 2 people
- Deployment branches: `main` only
- Wait timer: 5 minutes (optional)

## Site overrides

Use `SITE_OVERRIDES` when you prefer not to commit configuration values (subscriptions, resource groups, credentials) to the repository. Both GHA and ADO pipelines generate `sites.local/*.yaml` files at runtime from this value using identical logic.

| Platform | Where to store | Type |
|----------|---------------|------|
| GitHub Actions | Repository secret (`Settings → Secrets → Actions`) | Secret |
| Azure DevOps | Variable group `siteops-secrets` (`Pipelines → Library`) | Secret variable |

The JSON format is identical on both platforms.

**When to use:**

- You want to keep committed Site files as templates with placeholder values
- Different CI environments target different resources
- Your team prefers separation between code and environment configuration

**When not needed:**

- Site files already contain real values
- You're comfortable committing configuration to the repository

### Format

Each key names a Site file directly under `sites/` or an extra trusted Site
directory, without its `.yaml` or `.yml` extension. For `sites/selected.yaml`,
use `selected`, even when the Site's `name:` is `inventory-site`. Keys contain
only letters, digits, `_` and `-`, so they cannot name a nested Site such as
`sites/regions/selected.yaml`. The shipped pipelines redact output, so a key
such as `regions/selected` stops them with
`Site overrides are invalid. Run the generator locally with private output for details.`
A local run with private output names the cause, `Invalid site name`. To
override a nested Site, write its overlay
to `sites.local/regions/selected.yaml` in a pipeline step before Site Ops runs.
The pipeline warns about any key that matches no Site file in `sites/` or
`SITEOPS_EXTRA_SITES_DIRS`, and reports only the number of such keys when
output redaction is enabled.

Override subscription, resource group, and parameters for each Site. Supports nested paths using dot notation (e.g., `parameters.clusterName`). A key can also set a top-level list such as `requiredFeatures`, whose features add to those the Site's other files list. A role skip and its feature are not secret, so prefer them in the committed Site file. When a pipeline sets a skip through `SITE_OVERRIDES`, list the feature there too. Like every override string, the feature name is then masked in the pipeline's log:

```json
{
  "munich-dev": {
    "requiredFeatures": ["aio.role-assignment-control/v1"],
    "parameters.skipAllRoleAssignments": true
  }
}
```

A fuller example:

```json
{
  "munich-dev": {
    "subscription": "00000000-0000-0000-0000-000000000000",
    "resourceGroup": "rg-iot-munich-dev",
    "parameters.clusterName": "munich-dev-arc"
  },
  "munich-prod": {
    "subscription": "00000000-0000-0000-0000-000000000000",
    "resourceGroup": "rg-iot-munich-prod",
    "parameters.clusterName": "munich-prod-arc"
  },
  "seattle-dev": {
    "subscription": "00000000-0000-0000-0000-000000000000",
    "resourceGroup": "rg-iot-seattle-dev",
    "parameters.clusterName": "arc-sea-dev-01"
  },
  "seattle-prod": {
    "subscription": "00000000-0000-0000-0000-000000000000",
    "resourceGroup": "rg-iot-seattle-prod",
    "parameters.clusterName": "arc-sea-prod-01"
  },
  "chicago-staging": {
    "subscription": "00000000-0000-0000-0000-000000000000",
    "resourceGroup": "rg-iot-chicago-staging",
    "parameters.clusterName": "arc-chi-staging-01"
  }
}
```

> **Note:** `SITE_OVERRIDES` is stored as a secret for access control (only administrators can modify it).
> Individual override values are masked in pipeline logs to prevent exposure (`::add-mask::` on GHA, `##vso[task.setsecret]` on ADO).

## Running Deployments

### CI (automatic, both platforms)

On GitHub Actions, CI runs on every pull request to main. It also runs on
pushes to main that change:

- `siteops/**`, `workspaces/**`, `tests/**`, `scripts/**` or `pyproject.toml`
- `.pipelines/**`, `.github/workflows/**`, `.github/actions/**`,
  `.github/release-examples/**` or `.github/plugin/**`
- `releases/**/release.json` or `releases/**/notes.md`
- `plugins/**`, `docs/**` or `README.md`

On Azure DevOps, CI runs on pushes and pull requests to main that change
`siteops/**`, `workspaces/**`, `tests/**`, `scripts/**`, `pyproject.toml` or
`.pipelines/**`.

Can also be triggered manually from **Actions → CI → Run workflow** (GHA) or **Pipelines → CI → Run pipeline** (ADO).

### Deploy via GitHub UI

1. Go to **Actions** tab
2. Select **"Deploy Infrastructure"**
3. Click **"Run workflow"**
4. Fill in options:
   - **Git ref**: Branch, tag, or commit (optional)
   - **Workspace**: Workspace name (default: `iot-operations`)
   - **Manifest**: Path to manifest, relative to the workspace root (default: `manifests/aio-install/manifest.yaml`)
   - **Environment**: `dev`, `staging`, or `prod`
   - **Selector**: Additional Site filter (optional, e.g., `region=eastus`)
   - **Dry run**: Have the wrapper prepare an executable plan without invoking `deploy`
   - **Site Ops install source**: Optional pip specification for the engine. Empty installs the selected checkout in editable mode.
5. Click **"Run workflow"**

### Deploy via GitHub CLI

```bash
gh workflow run deploy.yaml \
  -f workspace=iot-operations \
  -f manifest=manifests/aio-install/manifest.yaml \
  -f environment=dev
```

Add `-f selector="<value>"` to filter Sites further:

- `selector="country=US"`: Sites with country label
- `selector="name=seattle-dev"`: specific Site by name
- `selector="country=US,name=seattle-dev"`: multiple filters

### Deploy via REST API

```bash
curl -X POST \
  -H "Authorization: token $GITHUB_TOKEN" \
  -H "Accept: application/vnd.github.v3+json" \
  https://api.github.com/repos/YOUR-ORG/YOUR-REPO/actions/workflows/deploy.yaml/dispatches \
  -d '{
    "ref": "main",
    "inputs": {
      "workspace": "iot-operations",
      "manifest": "manifests/aio-install/manifest.yaml",
      "environment": "dev",
      "selector": "",
      "dry-run": "false"
    }
  }'
```

## Demo Workflows

The IoT Operations workspace demonstrates key Site Ops capabilities:

| Step | Manifest | Environment | Sites | Demonstrates |
|------|----------|-------------|-------|--------------|
| 1 | `manifests/aio-install/manifest.yaml` | `staging` | chicago-staging | Base AIO platform only |
| 2 | `manifests/aio-install/manifest.yaml` | `dev` | munich-dev, seattle-dev | Parallel deployment |
| 3 | `manifests/aio-install/manifest.yaml` | `prod` | munich-prod, seattle-prod | Parallel deployment |
| 4 | `samples/opc-ua-solution/manifest.yaml` | `staging` | chicago-staging | OPC UA sample on existing AIO |
| 5 | `samples/aio-with-opc-ua/manifest.yaml` | any | any | Composed install + sample in one shot |
| 6 | `manifests/aio-upgrade/manifest.yaml` | any | any Site with AIO installed | Upgrade an existing AIO instance to the Site's current `aioRelease` (bump the Site's `aioRelease` first, then dispatch) |

### Site configuration

| Site | Environment | Suggested `enableSecretSync` |
|------|-------------|------------------------------|
| munich-dev | dev | optional |
| seattle-dev | dev | optional |
| munich-prod | prod | recommended |
| seattle-prod | prod | recommended |
| chicago-staging | staging | off |

Committed Sites inherit `enableSecretSync: false` from `base-site.yaml`. Set
`properties.deployOptions.enableSecretSync` on a Site or overlay to follow
these suggestions, after confirming the cluster's OIDC issuer and workload
identity. The committed Sites use placeholder subscriptions, so configure
[`SITE_OVERRIDES`](#site-overrides) or commit real Site values before running
the demo.

### Running the demo

```bash
# Step 1: Deploy base AIO to staging
gh workflow run deploy.yaml -f workspace="iot-operations" -f manifest="manifests/aio-install/manifest.yaml" -f environment="staging"

# Step 2: Deploy AIO to dev (parallel across sites)
gh workflow run deploy.yaml -f workspace="iot-operations" -f manifest="manifests/aio-install/manifest.yaml" -f environment="dev"

# Step 3: Deploy AIO to prod (parallel across sites)
gh workflow run deploy.yaml -f workspace="iot-operations" -f manifest="manifests/aio-install/manifest.yaml" -f environment="prod"

# Step 4: Add the OPC UA sample on top of the staging install
gh workflow run deploy.yaml -f workspace="iot-operations" -f manifest="samples/opc-ua-solution/manifest.yaml" -f environment="staging"

# Step 5: Composed install + sample in one shot (alternative to steps 1+4)
gh workflow run deploy.yaml -f workspace="iot-operations" -f manifest="samples/aio-with-opc-ua/manifest.yaml" -f environment="staging"
```

## Workflow Architecture

### GitHub Actions

```
┌─────────────────────────────────────────────────────────────┐
│                    Trigger Sources                          │
├─────────────┬─────────────┬─────────────┬──────────────────┤
│  GitHub UI  │  REST API   │  GitHub CLI │  Pull Request    │
└──────┬──────┴──────┬──────┴──────┬──────┴────────┬─────────┘
       │             │             │               │
       ▼             ▼             ▼               ▼
┌─────────────────────────┐   ┌─────────────────────────────┐
│     deploy.yaml         │   │          ci.yaml            │
│  (workflow_dispatch)    │   │  (push + pull_request)      │
└───────────┬─────────────┘   ├─────────────────────────────┤
            │                 │  • Lint and Unit Tests      │
            │                 │  • Bootstrap Tests          │
            │                 │  • Manifest Validation      │
            ▼                 └─────────────────────────────┘
┌─────────────────────────────────────────────────────────────┐
│               _siteops-deploy.yaml (reusable)               │
├─────────────────────────────────────────────────────────────┤
│  1. Setup Site Ops                                          │
│  2. Validate inputs (path traversal protection)             │
│  3. Generate sites.local/ from SITE_OVERRIDES secret        │
│  4. Azure Login (OIDC)                                      │
│  5. Start OIDC token refresh service (background)           │
│  6. Prepare and publish the executable plan                 │
│  7. Run siteops deploy unless dry run                       │
│  8. Stop OIDC refresh and Azure Logout                      │
└─────────────────────────────────────────────────────────────┘
```

Executable planning runs after login because Bicep compiler acquisition and
module restore may use the network and may need the workflow identity. Planning
does not submit Azure deployments or contact Kubernetes clusters. The workflow
sets private file permissions, renders only a supported executable
`publishable` JSON plan, and removes stdout and stderr files on the runner when
the step finishes. The workflow's **Dry run** input stops here and publishes
no deployment result.

The deploy step explicitly requests `--yes`, `--output json` and
`--projection publishable`: noninteractive or JSON deployment without
`--yes` is a usage
error before content or Azure access. The workflow's environment approval
and Azure OIDC identity remain separate from the approved source that a
consumer enrolls in Site Ops. `--yes` confirms execution without bypassing
source trust or Site prerequisites, and does not print the private plan to stderr.
The deploy command prepares its own fresh executable plan rather than
executing the separately published preview as a saved plan.
The step captures stdout separately from stderr. The shared
`scripts/render-siteops-output.py` helper checks the `DeploymentRun` envelope,
reported exit, complete counts and interruption flag. It renders status and
counts, preparation diagnostic codes, and failure groups with status, category,
optional Azure code, operation count and guidance. Plan failures also show their
root content causes. The GitHub step summary contains this human report, not a
raw JSON code block. Run capture files are removed when the step finishes.
See [run-output.md](run-output.md) for the result contract.

Reporting and file cleanup preserve a failed or interrupted Site Ops exit
code. If the operation succeeded but its summary or private file cleanup
fails, the task fails too. A warning on stderr alone does not determine the
deployment result.

See [ADO architecture](#ado-architecture) for the Azure DevOps equivalent.

### CI diagnostic output

The ADO validation template runs
`validate --output json --projection publishable`. It prints validation status,
diagnostic record counts and annotations from a `ValidationResult`, without
compilation or Azure authentication. Both CI validation sweeps also capture
stdout JSON separately from stderr and render the publishable result.

Diagnostic summaries, guidance and documentation links come from the engine
registry. The helper reads only stdout JSON and imports no engine module.
It checks field bounds, encodes logging and Markdown delimiters, and groups
identical content records as `N occurrences`. Provider groups count logical
operations instead. See [diagnostic codes](diagnostics.md).
Registered warnings, such as a deprecated Manifest field, appear as warning
annotations and summary lines without failing the task. See
[warnings in results](run-output.md#read-warnings).

Copied templates must include `scripts/render-siteops-output.py` from the same
release, in the automation checkout. Use matching engine, setup, templates and
helpers. The helper needs only standard Python. Its isolated interpreter does
not change Python path policy for other tools.

Older supported plan and run documents can omit added guidance, documentation,
subject, schema fields and failure groups. The helper renders available valid
fields without inventing a cause. Malformed optional details print
`Diagnostic details are unavailable.` while keeping validated status, counts
and the actual operation exit. They alone do not fail a successful operation.
A missing or unsupported core result with exit `0` fails the task instead.
Nonzero operation exits survive reporting and cleanup failures.

An exit `2` without a supported result prints:

```text
Site Ops engine and template releases do not match. Use matching engine, setup, templates and helpers.
```

The invocation keeps exit `2`. Templates do not probe, retry without flags, or
publish captured stderr. Update the engine and copied automation together.

## Security

| Feature | GitHub Actions | Azure DevOps |
|---------|---------------|--------------|
| **Authentication** | OIDC (no stored credentials, tokens with a short lifetime) | WIF service connection (token managed by `AzureCLI@2`) |
| **Engine Installation** | pip installs the checkout in editable mode, or the `siteops-source` specification. No signed release verification. | Verified bootstrap installs the signed engine selected by a release. `siteopsSource` and `installDev` are explicit pip alternatives, set in reviewed YAML rather than at queue time. |
| **Environment Protection** | Required approvals for staging/prod | Approval checks on ADO environments |
| **Input Validation** | Rejects traversal markers and unsupported selector characters | Same validation logic in pipeline scripts |
| **Site Name Sanitization** | `SITE_OVERRIDES` keys validated against `^[a-zA-Z0-9_-]+$` | Same |
| **Override Value Masking** | Encoded `::add-mask::` commands | Encoded `##vso[task.setsecret]` commands |
| **Concurrency Control** | `concurrency` groups (one deploy or integration test per env, shared `azure-${env}` group) | Exclusive lock on ADO environments |
| **Least Privilege** | `permissions:` block scopes GitHub token | Service connection authorization scopes access |
| **Token Refresh** | Background OIDC refresh every 4 min | Opt in with `keepAzSessionActive` for WIF connections |
| **Credential Isolation** | `persist-credentials: false` on checkout | `persistCredentials: false` on checkout |
| **Audit Trail** | All runs logged with triggering user | Same |
| **Output Redaction** | `SITEOPS_REDACT_OUTPUT=1`, and on by default from `GITHUB_ACTIONS` | Same, and on by default from `TF_BUILD` |

### Output redaction

Validation, plan and run reports render only the supported `publishable` JSON
projection. Diagnostics use fixed registry text and documentation links.
The workflows capture progress and diagnostic stderr
separately, then remove it without publishing it. Integration result
assertions likewise use fixed outcome reasons when redaction is enabled.

Redaction follows the destination. Local plain output retains detailed
reasons, while redacted plain output renders the allowed run fields.
`GITHUB_ACTIONS` and `TF_BUILD` enable redaction automatically, and the
shipped workflows also set `SITEOPS_REDACT_OUTPUT=1` explicitly.

Site override generation follows the same setting. CI reports generated
and preserved overlay counts, while private local output includes Site
names and detailed validation errors.

Diagnostic logging also scrubs recognized identifiers and credential
patterns. That heuristic is separate from the publication allowlist and
does not make arbitrary stderr suitable for an artifact.

For a private local diagnostic session, set `SITEOPS_REDACT_OUTPUT=0` and
keep the resulting terminal output or captured stderr on the operator's machine.
See [run-output.md](run-output.md) for projections and recovery guidance.

### Security model

```
┌─────────────────────────────────────────────────────────────┐
│  Layer 1: CI/CD Platform                                    │
│                                                             │
│  GitHub Actions:                                            │
│  • Environment protection rules (approvals, branch gates)   │
│  • Concurrency prevents parallel deploys or integration-tests│
│    to the same env                                          │
│  • Minimal permissions (contents: read, id-token: write)    │
│                                                             │
│  Azure DevOps:                                              │
│  • Environment approval checks and exclusive locks          │
│  • Service connection authorization (admin-controlled)      │
│  • Variable groups with role-based access                   │
│                                                             │
│  Both:                                                      │
│  • Input validation blocks path traversal                   │
│  • SITE_OVERRIDES values masked in logs                     │
│  • Credential persistence disabled on checkout              │
└─────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────┐
│  Layer 2: Identity Federation                               │
│  • No stored Azure credentials on either platform           │
│  • GHA: OIDC token + federated credential subject matching  │
│  • ADO: WIF service connection (automatic token exchange)   │
│  • Token scoped to specific environment/context             │
└─────────────────────────────────────────────────────────────┘
                              │
                              ▼
┌─────────────────────────────────────────────────────────────┐
│  Layer 3: Azure RBAC                                        │
│  • Service principal has scoped permissions                 │
│  • Can further restrict by subscription/resource group      │
│  • Same identity and roles for both platforms               │
└─────────────────────────────────────────────────────────────┘
```

## Extending

### Adding new manifests

To add a new manifest to the deployment workflows:

1. Create your manifest at the appropriate location in the workspace:
   - Core operations at `workspaces/<workspace>/manifests/<name>/manifest.yaml`
   - Worked examples at `workspaces/<workspace>/samples/<name>/manifest.yaml`
   - Keep the operator guide and optional `entry.yaml` beside each public manifest.
2. Update the workflow/pipeline to add the path to the dropdown:

**GitHub Actions** (`.github/workflows/deploy.yaml`): add the path to the `manifest` input's `options:` list.
```yaml
manifest:
    description: "Manifest to deploy (path relative to the workspace root)"
    required: true
    type: choice
    options:
        # ... existing entries ...
        - manifests/my-new-manifest/manifest.yaml
```

**Azure DevOps** (`.pipelines/deploy.yaml`): add the same path to the `manifest` parameter's `values:` list.
```yaml
- name: manifest
  displayName: Manifest (path relative to the workspace root)
  type: string
  default: manifests/aio-install/manifest.yaml
  values:
    # ... existing entries ...
    - manifests/my-new-manifest/manifest.yaml
```

Keep the two lists in step. A manifest offered on one platform and not the other is deployable only from that platform. `tests/workspace/test_deploy_registration.py` derives the expected set from the workspace and fails when either list drifts, so the current manifests are whatever those files hold rather than what this page lists.

Regenerate the [content index](remote-content.md#publish-descriptions-from-a-workspace)
after updating discovery inputs. Descriptive metadata does not replace either
platform's environment, credential or approval policy.

### Adding new workspaces

To add a new workspace (e.g., `iot-hub`):

1. Create `workspaces/iot-hub/` with `manifests/`, `sites/`, `parameters/`, `templates/`
2. Update the workflow/pipeline to add it to the dropdown:

**GitHub Actions** (`.github/workflows/deploy.yaml`):
```yaml
workspace:
    description: "Workspace to deploy"
    required: true
    type: choice
    options:
        - iot-operations
        - iot-hub  # Add here
```

**Azure DevOps** (`.pipelines/deploy.yaml`):
```yaml
- name: workspace
  displayName: Workspace
  type: string
  default: iot-operations
  values: [iot-operations, iot-hub]  # Add here
```

### Custom deployment workflow

**GitHub Actions**: create a new workflow that calls the reusable workflow:

```yaml
name: Deploy My Service

on:
  push:
    branches: [main]
    paths: ['services/my-service/**']

jobs:
  deploy:
    uses: ./.github/workflows/_siteops-deploy.yaml
    with:
      manifest: manifests/my-service.yaml
      environment: dev
    secrets:
      AZURE_CLIENT_ID: ${{ secrets.AZURE_CLIENT_ID }}
      AZURE_TENANT_ID: ${{ secrets.AZURE_TENANT_ID }}
      AZURE_SUBSCRIPTION_ID: ${{ secrets.AZURE_SUBSCRIPTION_ID }}
      SITE_OVERRIDES: ${{ secrets.SITE_OVERRIDES }}
      SITE_SELECTOR: environment=dev
```

The reusable workflow receives its Site selector through the optional
`SITE_SELECTOR` secret, because a selector can contain Site names or private
label values. Without it, the manifest's own `selector` applies.
`deploy.yaml` uses it to pass the environment selector and any additional
selector.

**Azure DevOps**: create a new pipeline that uses the stage template. The
`selector` parameter works the same way, and an empty value uses the
manifest's own `selector`:

```yaml
trigger:
  branches:
    include: [main]
  paths:
    include: [services/my-service/**]

pr: none

variables:
  - name: SITE_OVERRIDES
    value: ''
  - group: siteops-secrets

pool:
  vmImage: ubuntu-24.04

stages:
  - template: templates/siteops-deploy.yaml
    parameters:
      serviceConnection: azure-siteops
      keepAzSessionActive: true  # WIF connections only.
      manifest: manifests/my-service.yaml
      selector: environment=dev
      environment: dev
      release: '<reviewed-release>'
      sourceCommit: '<full-release-source-commit>'
```

### Setup templates

**GitHub Actions**: the `setup-siteops` composite action:

| Input | Default | Description |
|-------|---------|-------------|
| `python-version` | `3.11` | Python version to install |
| `install-dev` | `false` | Include dev dependencies (pytest, pytest-cov, pytest-xdist) |
| `siteops-source` | (empty) | pip installation specification, such as `git+https://github.com/<owner>/digital-ops-scale-kit@<tag>`. Empty installs the checkout in editable mode. pip installs the named source directly and does not verify a signed release. |

```yaml
- uses: ./.github/actions/setup-siteops
  with:
    install-dev: "true"
```

**Azure DevOps**: the `setup-siteops.yaml` steps template:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `pythonVersion` | `'3.11'` | Python version to install |
| `installDev` | `false` | Explicit editable checkout installation with development dependencies. Used by contributor CI. |
| `siteopsSource` | (empty) | Explicit pip installation spec, such as an exact tagged VCS source or wheel. Not the verified bundle route. Set it in reviewed YAML, not as a runtime parameter. |
| `release`, `sourceCommit` | (empty) | An explicit engine/content release and full source commit. Otherwise use the exact tagged template repository selection. |
| `repository` | (empty) | Publisher for an explicit release selection. Defaults to `Azure/digital-ops-scale-kit`. Inferred selection uses the template repository. |
| `templateRepository` | `self` | Automation repository alias. The consumer stage templates supply its runtime ref/version and checkout. |
| `enableCache` | `true` | Pip cache for explicit source/development installation only. Disabled in deployment jobs. |
| `sourceDirectory` | `$(Build.SourcesDirectory)` | Reviewed automation checkout for the shared bootstrap, or the explicitly selected development source directory. |

```yaml
- template: templates/setup-siteops.yaml
  parameters:
    installDev: true
```

---

## Azure DevOps

### Pipelines

| Pipeline file | Purpose | Trigger |
|---------------|---------|---------|
| `.pipelines/ci.yaml` | Contributor checks for engine, workspace and pipeline changes. Does not publish releases. | Push to main, PRs |
| `.pipelines/deploy.yaml` | Manual deploy with environment selection | Manual only |
| `.pipelines/integration-test.yaml` | Integration suite against an environment already deployed by `deploy.yaml` | Manual only |
| `.pipelines/templates/siteops-deploy.yaml` | Stage template: deployment logic | Called by deploy.yaml |
| `.pipelines/templates/siteops-validate.yaml` | Stage template: structural consumer validation without Azure authentication | Referenced by consumer pipelines |
| `.pipelines/templates/setup-siteops.yaml` | Steps template: install Python and Site Ops | Called by all pipelines |
| `.pipelines/templates/siteops-context.yaml` | Variables template: caller and automation checkout roots, the automation repository identity and output redaction | Used by the stage templates |
| `.pipelines/templates/siteops-checkout.yaml` | Steps template: checks out the caller repository and, for a referenced template, the automation repository | Used by the stage templates |
| `.pipelines/templates/siteops-inputs.yaml` | Steps template: validates paths and Site selection, then generates `sites.local/` from `SITE_OVERRIDES` | Used by the stage templates |
| `.pipelines/validate-pipelines.yaml` | Maintainer qualification: full template previews, hosted consumer smoke and one combined report | Manual only |
| `.pipelines/templates/consumer-smoke.yaml` | Maintainer stages using the ordinary consumer validation template with fixture content | Called by maintainer qualification |

### Reference the deployment template from another repository

Keep deployment configuration in your repository and pin the Scale Kit
repository resource to the reviewed template revision. The template's
`templateRepository` parameter names that resource alias. It checks out
your repository into `s/siteops-inputs` and the automation into
`s/siteops-automation`, relative to the agent's pipeline workspace.
`workspace` remains relative to your repository, not the tooling checkout.

Pin one reviewed content release below. Both stages install its exact
selected engine through the verified bootstrap, without a second engine
version pin. The release must include these consumer templates and the
signed engine reference. Configure a GitHub
repository service connection named `scalekit-github`, an Azure WIF service
connection named `azure-siteops`, and the `dev` approval environment.
The validation stage itself needs no Azure service connection.

Azure Pipelines requires a GitHub service connection even for a public
repository. A classic personal access token with no scopes can read a public
template repository. OAuth authorization and the Azure Pipelines GitHub App
both request write access, and the App is limited to the repositories you
select.

```yaml
trigger: none
pr: none

resources:
  repositories:
    - repository: scalekit
      type: github
      name: Azure/digital-ops-scale-kit
      endpoint: scalekit-github
      ref: refs/tags/<reviewed-release>

pool:
  vmImage: ubuntu-24.04

variables:
  - name: SITE_OVERRIDES
    value: ''
  # Add your approved variable group here when overrides are needed.

stages:
  - template: /.pipelines/templates/siteops-validate.yaml@scalekit
    parameters:
      templateRepository: scalekit
      workspace: deployment
      manifest: manifests/install/manifest.yaml

  - template: /.pipelines/templates/siteops-deploy.yaml@scalekit
    parameters:
      templateRepository: scalekit
      workspace: deployment
      manifest: manifests/install/manifest.yaml
      selector: environment=dev
      environment: dev
      serviceConnection: azure-siteops
      keepAzSessionActive: true
      dryRun: true
```

Your `deployment` directory contains the ordinary Site Ops workspace,
including manifests and Sites. No content package or project conversion is
required for this workspace that the caller owns. Structural validation checks
syntax and static references without preparing an executable plan or
using Azure credentials. Set `dryRun: false` only when deployment is
intended. A plan authenticated to Azure can restore compiler modules, but
does not submit deployment writes.

The pinned automation checkout is reviewed executable code. Its tag and
resolved commit select the content reference. The bootstrap then verifies
the signed engine reference and the engine's own bundle provenance.
ADO only downloads and verifies these assets. It needs no signing key or
permission to publish releases. Each job uses fresh installation state
under the agent's temporary directory, separate from any preinstalled
Site Ops tool.

Use a Linux x64 agent based on glibc, such as `ubuntu-24.04`. The bootstrap
requires `curl` and GitHub CLI 2.95 or a later 2.x release on PATH, and runs
GitHub CLI with telemetry disabled. It does not use sudo or install operating
system packages. Some distribution packages of GitHub CLI are older than 2.95,
so check the version on self-hosted agents.

The deployment identity can remain scoped to the existing resource groups
of your Sites. Installation does not log in to Azure, grant permissions,
create groups or enroll content sources. Manifest operations determine any
additional scope needed.

For one standalone Site, pass `siteFile: operator/site.yaml` to either
stage. Its path is relative to the caller checkout, and the file replaces
the configured Sites. A `selector` passed with it selects no other Sites.
The Site must match every selector term instead, otherwise Site Ops stops
before preparing a plan. If operators choose the file at queue time, also
pass the selector for the approval environment, such as
`selector: environment=dev` with `environment: dev`, so a Site file for
another environment cannot run with this environment's identity. A manifest
remains required. For a fleet, keep the existing inventory and selector
semantics.

The validation stage prints typed content causes, not file names or raw errors.
Deployment uploads separate plan and run reports with registry guidance and
provider operation groups. Both use the [shared renderer](#ci-diagnostic-output).

With `templateRepository: self`, a tagged checkout can select its release.
A branch checkout or copied template must instead provide `release` and
`sourceCommit`, or explicitly select `siteopsSource`. The release pair
uses the same verified bootstrap. `siteopsSource` remains an ordinary pip
installation through your approved feed, including exact tagged VCS sources.
Set it only in reviewed YAML. The deployment job installs that source
before the Azure task runs with the service connection, so do not expose it
as a runtime parameter.
Do not combine release, source and `installDev` selections.

Older releases without the signed reference require their explicit engine
selection. There is no lookup of the newest compatible engine and no
silent fallback to editable installation.

#### Templates your pipeline uses

Reference the two stage templates, `siteops-validate.yaml` and
`siteops-deploy.yaml`, and pass their parameters. `setup-siteops.yaml` is a
supported steps template for pipelines that install Site Ops themselves.
The other templates and the helper scripts are internal parts of the stage
templates and can change between releases.

The stage templates run helper scripts from the repository that holds the
templates. When your pipeline references them from another repository, set
`templateRepository` to that repository resource's alias, as in the example
above. Otherwise the templates look for the helpers in your own checkout. A
release engine selection then stops while installing Site Ops, and a
`siteopsSource` selection stops after it:

```text
Release installation requires the matching automation scripts. Select templateRepository or copy the matching helpers.
The templates need their matching automation scripts. Set templateRepository to the repository resource that holds the templates, or copy the matching helpers.
```

Define `SITE_OVERRIDES` in your pipeline, empty when you do not use
overrides, as the example does. An undefined variable reaches the template
as the literal text `$(SITE_OVERRIDES)`.

Referenced templates are the recommended route. If you copy the templates
into your repository instead, copy one matching set from the same release
and replace the whole set when you upgrade:

| Your pipeline uses | Copy from the same release |
|---|---|
| Either stage template | The stage template, `setup-siteops.yaml`, `siteops-context.yaml`, `siteops-checkout.yaml`, `siteops-inputs.yaml` and `scripts/render-siteops-output.py` |
| `SITE_OVERRIDES` | Also `scripts/mask-site-overrides.py` and `scripts/generate-site-overrides.py` |
| The release engine selection | Also `scripts/install-siteops-consumer.py`, `scripts/fleet_process.py` and `scripts/bootstrap/siteops-bootstrap.sh` |

### ADO project setup

#### 1. Create service connection (Workload Identity Federation)

In ADO → **Project settings → Service connections → New → Azure Resource Manager → Workload Identity federation**.

- **Automatic**: creates the Entra app registration and federated credential for you
- **Manual**: reuse the existing app registration from GitHub Actions OIDC setup (same `APP_ID`)

The deploy and integration pipelines name the service connection in their
[Environment settings](#environment-settings) block. Default: `azure-siteops`.

> **Reusing the GitHub Actions app registration:** If you already configured OIDC for GitHub Actions (section above), you can reuse that same app registration. Create a new federated credential for ADO. The issuer and subject claims are different from GitHub's. The Azure roles are shared.

For a WIF service connection, the deploy stage template, deployment pipeline
and integration pipeline expose `keepAzSessionActive`. Set it to `true` to
request session refresh from `AzureCLI@2`. The examples here enable it for
their WIF connections. The default remains `false` for existing callers.
Leave it off for service connections using a client secret, certificate or
managed identity authentication: the task rejects refresh for those schemes.

The Azure CLI task currently labels this option **experimental**. It signs
in periodically during the task using a fresh federated assertion and stops
refreshing when the task finishes. A successful initial login alone does
not guarantee that a long deployment can obtain later tokens. An expired
assertion may produce `AADSTS700024`. Use a deployed task version that supports
the option and qualify it with the selected service connection. See the
[Azure CLI task implementation](https://github.com/microsoft/azure-pipelines-tasks/tree/master/Tasks/AzureCLIV2).

Session refresh does not extend the pipeline's job timeout, change Azure
roles or replace environment approvals. The Site Ops templates keep the
task's isolated Azure configuration and do not expose its service principal
credentials to the inline script. They add no separate login or refresh loop.

#### 2. Create variable group

In ADO → **Pipelines → Library → + Variable group**:

| Variable group | Variable | Type | Description |
|----------------|----------|------|-------------|
| `siteops-secrets` | `SITE_OVERRIDES` | Secret | JSON object, same format as the GitHub secret (see [Site overrides](#site-overrides)) |

The [Environment settings](#environment-settings) block names the group for
each environment. The pipelines at the top level default `SITE_OVERRIDES` to empty before loading
the group, so a missing optional value leaves committed Sites in use.
Callers of reusable templates should likewise define an empty default or
provide the secret through their own variable group. Mask registration
encodes percent signs and line breaks before publishing logging commands.
It is a supplementary protection, not permission to print private values.

#### 3. Create environments

In ADO → **Pipelines → Environments** → create `dev`, `staging`, `prod`.

| Environment | Approvals | Exclusive lock |
|-------------|-----------|----------------|
| `dev` | None | Yes |
| `staging` | 1 approver | Yes |
| `prod` | 2 approvers | Yes |

Exclusive lock ensures one deployment per environment at a time. The GitHub Actions equivalent is the shared `azure-${env}` `concurrency` group on `deploy.yaml` and `integration-test.yaml`, so a deploy and an integration test against the same environment serialize on both platforms.

To configure: **Environments → (select env) → Approvals and checks → + → Exclusive lock** and **+ → Approvals**.

#### 4. Create pipelines

In ADO → **Pipelines → New pipeline** → **Azure Repos Git** (or GitHub, if the repo is hosted there) → select repository → **Existing Azure Pipelines YAML file**:

- `.pipelines/ci.yaml` → name it **"CI"**
- `.pipelines/deploy.yaml` → name it **"Deploy Infrastructure"**

#### 5. Assign Azure roles

See [Azure roles](#azure-roles). The service connection's managed identity needs the same Contributor assignment and, for AIO deployments, the same constrained Role Based Access Control Administrator assignment.

### Running ADO deployments

#### Deploy via ADO UI

1. Go to **Pipelines** → select **"Deploy Infrastructure"**
2. Click **"Run pipeline"**
3. Select branch/tag from the branch picker
4. Fill in parameters:
   - **Workspace**: `iot-operations`
   - **Manifest**: path relative to the workspace root (e.g., `manifests/aio-install/manifest.yaml`, `samples/opc-ua-solution/manifest.yaml`, `samples/aio-with-opc-ua/manifest.yaml`)
   - **Target environment**: `dev`, `staging`, or `prod`. It selects the approval environment, and the [Environment settings](#environment-settings) block pairs it with its service connection and variable group. A queued run cannot choose those separately.
   - **Additional site selector**: e.g., `country=US,name=seattle-dev` (optional)
   - **Prepare executable plan only**: Stop after the publishable plan without deploying
   - **Refresh Azure WIF session**: Enable for the WIF service connection after reviewing the task's experimental setting above
   - **Engine or content release** and **Full source commit**: Required together when running an untagged checkout. When you queue a run, the engine selection accepts only a verified release. Set a custom engine source in reviewed YAML with the `siteopsSource` template parameter.
   - **Complete Site file**: Optional Site file in this checkout, deployed instead of the configured Sites. The environment selector still applies, so the Site must carry `environment=<target environment>` and match any additional selector. For a resource set sample, the Site needs `environment=sample` and `sample=<sample name>` instead.
5. Click **"Run"**

A Site file labeled for another environment stops before any plan is
prepared. Its publishable plan reports `plan.targeting.conflict` with
`The supplied Site conflicts with the selected target requirements.`
Local output retains the `-l` mismatch detail. See
[troubleshooting](troubleshooting.md#does-not-match--l).

#### Deploy via Azure CLI

```bash
az pipelines run \
  --name "Deploy Infrastructure" \
  --parameters workspace=iot-operations manifest=manifests/aio-install/manifest.yaml environment=dev \
               release="<reviewed-release>" sourceCommit="<full-release-source-commit>" \
               keepAzSessionActive=true

# With additional options
az pipelines run \
  --name "Deploy Infrastructure" \
  --parameters workspace=iot-operations manifest=manifests/aio-install/manifest.yaml environment=dev \
               release="<reviewed-release>" sourceCommit="<full-release-source-commit>" \
               selector="country=US" dryRun=true keepAzSessionActive=true
```

### ADO architecture

```
┌─────────────────────────────────────────────────────────────┐
│                    Trigger Sources                          │
├──────────────┬──────────────┬──────────────────────────────┤
│   ADO UI     │  az CLI      │  Push / PR                   │
└──────┬───────┴──────┬───────┴──────────────┬───────────────┘
       │              │                      │
       ▼              ▼                      ▼
┌──────────────────────────┐   ┌─────────────────────────────┐
│    deploy.yaml           │   │         ci.yaml             │
│    (manual trigger)      │   │    (push + pull_request)    │
└───────────┬──────────────┘   ├─────────────────────────────┤
            │                  │  • Lint                     │
            │                  │  • Unit Tests               │
            │                  │  • Manifest Validation      │
            ▼                  └─────────────────────────────┘
┌─────────────────────────────────────────────────────────────┐
│            siteops-deploy.yaml (stage template)             │
├─────────────────────────────────────────────────────────────┤
│  1. Setup Site Ops (steps template)                         │
│  2. Validate inputs (path traversal protection)             │
│  3. Generate sites.local/ from SITE_OVERRIDES               │
│  4. AzureCLI@2: prepare plan, deploy unless dry run         │
└─────────────────────────────────────────────────────────────┘
```

Dry run stops after the publishable plan. Otherwise, `AzureCLI@2` handles
authentication, compiler or module access during planning, deployment and session
cleanup in one task. WIF session refresh is the explicit `keepAzSessionActive`
choice described above, not a guarantee from the initial login. The deployment
result is validated and uploaded as a second human report using the same
diagnostic rendering and envelope rules as the GitHub workflow.

Setup and override steps stop on the first failed command. Empty optional
override values remain valid. Unit and integration result publication
requires a results file and reports failed tests as task failures.

### Automated pipeline validation

Use complementary checks for different parts of the pipeline contract:

| Check | What it establishes |
|---|---|
| Repository regression tests | Actual YAML script bodies preserve command failures, interruption, output validation, summary errors and cleanup outcomes. Controlled tools keep these checks independent of Azure. |
| Azure DevOps YAML preview | The service parses templates and parameters for the selected repository revision. This checks Azure expression expansion rather than approximating it with a local YAML parser. |
| Hosted CI and deployment qualification | Real tasks, agent images, cache and result publication work in the selected project. Authenticated planning and deployment require separately scoped service connections and Sites. |

Run the local pipeline regressions with:

```text
python -B -m pytest tests/test_ado_preview.py tests/test_ado_consumer_smoke.py tests/test_ado_qualification_report.py
python -B -m pytest tests/test_ado_pipelines.py tests/workspace/test_deploy_registration.py tests/test_site_overrides_script.py
```

These tests run in normal CI, including GitHub PRs that change only
`.pipelines/`. Azure Pipelines and GitHub Actions provision the same pinned
Linux installation fixtures before their unit suites. Required native
inputs fail explicitly when unavailable.

For service validation, the
[Preview API](https://learn.microsoft.com/en-us/rest/api/azure/devops/pipelines/preview/preview?view=azure-devops-rest-7.1)
accepts `previewRun: true` and returns `finalYaml` without creating a run.
Bind `resources.repositories.self.refName` and `version` to the chosen
branch and commit. Exercise the default parameters, deployment versus dry
run, each environment mapping, sample selectors and setup template options.
`yamlOverride` replaces the top pipeline document, so bind referenced templates
to the same candidate too. Treat a rejected request or absent final YAML
as a failed check. Keep expanded YAML private.

Use a dedicated validation project or explicitly authorized pipeline
definitions. Preview is a separate operation from queueing a build and
does not establish script behavior, runtime authentication, environment
approval or deployment success. A hosted CI run needs no Azure deployment
identity. A deployment dry run still authenticates and can perform planning
reads or compiler acquisition. Qualify that boundary and actual deployment
only with the corresponding approval and scoped Sites.

Scale Kit maintainers qualify these templates with
`.pipelines/validate-pipelines.yaml`, as described in
[Qualify the Azure Pipelines templates](releasing.md#qualify-the-azure-pipelines-templates).

### Environment settings

`.pipelines/deploy.yaml` and `.pipelines/integration-test.yaml` pair each
environment with one service connection and one variable group in an
**Environment settings** block under `variables`. A queued run chooses only
the environment, so a `dev` run always uses the dev resources, and only a
`prod` run, with its environment approvals, reaches the prod service
connection and secrets. Names in the block are compiled into the run and
cannot be changed when you queue it.

By default every environment uses `azure-siteops` and `siteops-secrets`. To
use separate identities and secrets, edit the names in both files and
create the matching ADO resources:

```yaml
variables:
  - name: SITE_OVERRIDES
    value: ''

  # Environment settings: one service connection and variable group per
  # environment.
  - ${{ if eq(parameters.environment, 'dev') }}:
    - group: siteops-secrets-dev
    - name: siteopsServiceConnection
      value: azure-siteops-dev
  - ${{ if eq(parameters.environment, 'staging') }}:
    - group: siteops-secrets-staging
    - name: siteopsServiceConnection
      value: azure-siteops-staging
  - ${{ if eq(parameters.environment, 'prod') }}:
    - group: siteops-secrets-prod
    - name: siteopsServiceConnection
      value: azure-siteops-prod
```

Keep the block after the `SITE_OVERRIDES` default, so the selected group can
supply a value. To add an environment, add it to the `environment`
parameter's `values` and add a block for it. Authorize each pipeline to use
the service connections and variable groups it names.
