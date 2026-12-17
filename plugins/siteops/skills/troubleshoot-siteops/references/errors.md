# Site Ops error guide

Read this file when a Site Ops command fails. Each entry starts with the
message Site Ops prints. The
[troubleshooting guide](https://github.com/Azure/digital-ops-scale-kit/blob/main/docs/troubleshooting.md)
has the full explanation for each one.

## Commands and published content

### "is a global option. Put it before the command"

Cause: `-w`, `--project`, `--approved-source`, `--trust-policy`,
`--trusted-root`, `--extra-sites-dir` or `-v` came after the command name.
Nothing was read.

Fix: Move those options before the command, for example
`siteops --approved-source <source> --project ./factory plan aio-install -l name=<site-name>`.

### "Manifest not found"

Cause: No manifest in the selected release or workspace has that name or
path. Site Ops suggests a name only when the one given misspells it. A name
with another word, such as `aio-uninstall`, gets no suggestion.

Fix: Use the suggested name, or list the manifests with
`siteops browse --source "<source>@<release>"`.

### "Direct source use requires an explicit published release"

Cause: `--source` named a source without `@` and a release tag.

Fix: Add the release, for example
`siteops inputs aio-install --source "<source>@<release>"`.

### "This package requires a different Site Ops version" or "This package requires unsupported Site Ops features"

Cause: The installed Site Ops engine is outside the range the release's
content supports, or lacks a feature the content requires, such as an engine
from an earlier release reading newer content.

Fix: Install the release's own engine with the install-siteops skill, or
choose a release that matches the installed engine.

### "This content may need a newer Site Ops engine"

Cause: A step uses a field or `type` that the installed engine does not
define, either a typo or content written for a newer engine. Nothing ran.

Fix: Correct the field or type the message names. For content from a newer
release, install that release's engine with the install-siteops skill.

### "Project directory not found"

Cause: `--project` names a directory that does not exist.

Fix: Check the path with the user. Create the directory only with their
agreement.

### "Noninteractive deployment requires --yes"

Cause: `deploy` cannot ask for confirmation in an agent shell, JSON output or
CI. Nothing was read or deployed.

Fix: Show the plan and end your turn with "Reply deploy to run this plan."
in plain text. When the user's next message agrees, run the same `deploy`
command with `--yes`.

### "Direct content requires explicit Site inputs or --project for configured Sites"

Cause: `plan`, `deploy` or `validate` used `--source` without `--input`,
`--input-file`, `--site-file` or `--project`. Example Sites inside a release
are not deployment targets.

Fix: For one cluster, add `--input "cluster=<cluster-resource-ID>"` or a
complete `--site-file`. For the user's configured Sites, run the command from
their pinned project instead, with `--approved-source <source> --project "<project>"`
before the command and without `--source`.

### "Workspace pin not found"

Cause: The selected project has no `siteops.pin`, and the command named
neither `--source` nor `-w`.

Fix: For configured Sites, pin a release in the project after the user agrees,
with `siteops --approved-source <source> project pin "<project>" --release <release>`,
then rerun the command with `--approved-source <source>` before it. For a
single Site or a one-off run, add `--source "<source>@<release>"` instead.

### "GitHub CLI 2.95 or newer is required"

Cause: Site Ops verifies published content with GitHub CLI, which is missing,
too old or in a location other users can change.

Fix: Install GitHub CLI 2.95 or a later 2.x release from
https://cli.github.com. No GitHub login is needed.

### "GitHub API rate limit was reached"

Cause: Unauthenticated GitHub API reads are limited per IP address, which is
shared on corporate networks, Cloud Shell and Codespaces.

Fix: Wait until the reported time. Otherwise, with the user's agreement and
only if GitHub CLI is signed in (`gh auth status`), set `GH_TOKEN` in the
same command, for example `GH_TOKEN=$(gh auth token) siteops browse --source "<source>@<release>"`
in bash. In Codespaces, the message suggests `GITHUB_TOKEN` instead. Never
print the token.

## Approved sources

### "The approved source policy has expired"

Cause: The enrollment is older than 30 days.

Fix: With the user's agreement, renew it with `siteops source enroll <source>`,
using the name the message shows. Renewal keeps the publisher enrolled
under that name.

### "Approved source '...' is not enrolled"

Cause: No source is enrolled under that name.

Fix: Check `siteops source list`, or enroll the official publisher with
`siteops source enroll official` after the user agrees.

### "requires an approved source"

Cause: A pinned project, `project pin` or a `github:OWNER/REPO` locator was
used without an approved source.

Fix: Follow the message. For a pinned project, it names an approved source
to put before the command, for example
`siteops --approved-source official --project "<project>" plan aio-install -l name=<site-name>`.
For a locator, it suggests `--source official@<release>` instead. If no
source is enrolled for that publisher, it shows the enrollment command to
run with the user's agreement.

### "does not match the selected workspace source"

Cause: The approved source belongs to a different publisher than the pin or
locator.

Fix: Use the approved source the message names.

### "Choose one approved source"

Cause: The command named a source in both `--source NAME@RELEASE` and
`--approved-source NAME`.

Fix: Keep `--source NAME@RELEASE` for a direct release. Use
`--approved-source` only with a pinned project or `project pin`.

## Azure CLI

### "Azure CLI (`az`) was not found on PATH"

Cause: The plan needs Azure CLI and none is installed. Nothing ran.

Fix: Install Azure CLI from https://aka.ms/installazurecli and open a new
shell.

### "Azure CLI 2.70.0 or newer is required"

Cause: Azure CLI is older than 2.70.0. Nothing was submitted.

Fix: Run `az upgrade` after the user agrees, then retry.

### "The target subscription is not visible to the account signed in to Azure CLI"

Cause: The Site's subscription is not available to the signed in account.
No deployment started.

Fix: Run `az account list`. If the subscription is missing, the user signs
in with an account that can use it.

### "Input '...' read failed"

Cause: Site Ops reads the cluster or instance through Azure CLI before
planning. The code after `inputs.resource.` names the reason. Nothing was
planned or deployed.

Fix, by code:

| Code | Fix |
|---|---|
| `not-logged-in` | The user runs `az login`. |
| `forbidden` | The user needs a role that can read the resource, such as Reader. |
| `not-found` | Check the resource ID with the user. |
| `subscription-missing` | Run `az account list`, or sign in with an account that can use the subscription. |
| `tool-missing` | Install Azure CLI. |
| `timeout` | Check network access to Azure, then retry. If Azure is throttling reads, wait a few minutes before you retry. |
| `throttled` | Azure throttled the read, which changed nothing. Wait a few minutes, then run the command again. |
| `server-error` | Azure reported a server error, and the read changed nothing. Run the command again later. |
| `tls-verification-disabled` | The user unsets `AZURE_CLI_DISABLE_CONNECTION_VERIFICATION`, which turns off TLS certificate verification for any nonempty value, including `0` and `false`. Behind a proxy that inspects TLS, the user sets `REQUESTS_CA_BUNDLE` to a CA bundle that also holds the proxy's certificate, as [Work behind a proxy](https://learn.microsoft.com/cli/azure/use-azure-cli-successfully-troubleshooting#work-behind-a-proxy) describes. |
| `invalid-endpoint` | Azure CLI refused to send the read to the active cloud's Resource Manager endpoint, because it does not use HTTPS. The user runs `az cloud show` and checks `endpoints.resourceManager`, which should be an HTTPS address that names only a host and optionally a port, such as `https://management.azure.com/`, then runs `az cloud set --name <cloud>` to select a cloud that has such an endpoint, or `az cloud update --endpoint-resource-manager <address>` to correct it. |

## Typed inputs

### "contain an unknown input"

Cause: An `--input` name is not declared by the manifest. Site Ops suggests
a declared name only for a misspelling of it, and names two to four when
they are equally close. A shortened or reworded name gets no suggestion.

Fix: Use the suggested name, or list the inputs with
`siteops inputs aio-install --source "<source>@<release>"`, using the
manifest that failed.

### "Missing required input" or "so Site Ops can read the cluster's"

Cause: A required answer is missing. Secret Sync needs a cluster or instance
resource ID so Site Ops can read its OIDC issuer and workload identity.

Fix: Add the `--input` the message names.

### "does not report"

Cause: Secret Sync needs the cluster to report an OIDC issuer and workload
identity, and the cluster that Site Ops read reports at least one of them
as missing. Nothing was planned or deployed.

Fix: Show the message to the user. The cluster's owner enables both
features on the Arc cluster, as the
[Secret Sync prerequisites](https://github.com/Azure/digital-ops-scale-kit/blob/main/docs/secret-sync.md#prerequisites)
describe. Then prepare the plan again.

### "does not fit input 'siteName'"

Cause: The cluster's name is not a valid Site name, for example because it
contains an underscore or is too long.

Fix: Add `--input siteName=<name>` with lowercase letters, digits and
interior hyphens.

### "already exists. Choose a new file name"

Cause: `--save-site` never replaces an existing file.

Fix: Ask the user for a new file name.

### "directory does not exist" or "The directory for"

Cause: `--save-site` names a file in a directory that does not exist. Site
Ops does not create directories.

Fix: Create the directory with the user's agreement, or ask them for
another path.

## Sites and selection

### "matched no Sites"

Cause: A `-l` selector has a typo or names a label value no Site has. The
message lists the real values.

Fix: Correct the selector with the user.

### "does not match -l"

Cause: An explicit Site from `--input`, `--input-file` or `--site-file` does
not satisfy a `-l` term.

Fix: Remove the conflicting `-l` term, or use a Site that matches it.

### "which needs", "which overrides" or content.site-feature-undeclared

Cause: A Site sets a setting, such as a role skip set to `true`, and its
`requiredFeatures` does not list the feature that the setting needs. The
feature makes content that cannot honor the setting refuse the Site instead
of ignoring it. Local output says `which needs`, or, when the setting
overrides an earlier name that another file sets, `which overrides ... and
needs`, and names the feature. With redacted output, as in CI, only the code
`content.site-feature-undeclared` shows. With the shipped AIO content, a
role skip set to `true` needs `aio.role-assignment-control/v1`.

Fix: Add the feature to the Site's `requiredFeatures`, in any file of the
Site, such as the one that sets the setting. A Site saved with
`siteops inputs <manifest> --save-site FILE`, or deployed with the typed
`--input`, lists it already.

### "which the selected content does not provide", "which this Site Ops engine does not provide" or content.site-feature-unsupported

Cause: The Site lists a feature in `requiredFeatures` that the selected
content release or the installed Site Ops engine lacks, such as a Site
saved for v1.0.0b8 on v1.0.0b7 content. The refusal is the protection: that
content would ignore the settings that need the feature, such as creating
the role assignments that a skip leaves to an administrator. With redacted
output, only the code `content.site-feature-unsupported` shows.

Fix: Select a content release that provides the feature, update the local
workspace for a `-w` checkout, or install the engine that the content
release names. A name without a dot is read as an engine feature, so a
content feature needs its namespace, such as `aio.`. Do not remove the
feature to get past the refusal. Remove it only together with the settings
that need it, and only when the user agrees.

## Deployment

### "AuthorizationFailed"

Cause: The signed in identity lacks a role on the subscription or resource
group.

Fix: The user checks role assignments with their administrator. Do not
change roles yourself. When the failure is a role assignment write and the
user cannot get the rights, with v1.0.0b8 and later they can deploy again
with `skipAllRoleAssignments: true` and
`requiredFeatures: [aio.role-assignment-control/v1]` in the Site, or the
typed `--input skipAllRoleAssignments=true`, which adds the feature. An
administrator then grants the roles, as
[deploy without role assignment rights](https://github.com/Azure/digital-ops-scale-kit/blob/main/docs/ci-cd-setup.md#deploy-without-role-assignment-rights)
shows.

### "RoleAssignmentExists"

Cause: The principal already holds the role at that scope under another
assignment, such as one an administrator granted, so Azure refused the
assignment that the content writes.

Fix: Find the failing step, and with the user's agreement set its setting
on the Site. A skip set to `true` also needs
`aio.role-assignment-control/v1` in the Site's `requiredFeatures`, which the
typed `--input` adds. Keep the existing assignment, and show a new plan
before deploying again. Check that the plan lists the skip under
`Settings changed from their defaults:`, since a Site key that differs from
it by a word is ignored without a warning.

| Failing step | Skip |
|---|---|
| `schema-registry` | `skipSchemaRegistryStorageRoleAssignments: true` |
| `schema-registry-role` | `skipAioSchemaRegistryRoleAssignments: true` |
| `secretsync` | `skipSecretSyncKeyVaultRoleAssignments: true` |
| `opc-ua-solution` | `createRoleAssignment: false` |

The Key Vault skip leaves out both Key Vault grants, and a refused
assignment proves only that one of them exists. Before the user relies on
it, an administrator checks that the Secret Sync managed identity holds both
Key Vault Secrets User and Key Vault Reader on the vault, and grants
whichever is missing, as
[deploy without role assignment rights](https://github.com/Azure/digital-ops-scale-kit/blob/main/docs/ci-cd-setup.md#deploy-without-role-assignment-rights)
shows. Do not assign the roles yourself. See
[RoleAssignmentExists](https://github.com/Azure/digital-ops-scale-kit/blob/main/docs/troubleshooting.md#roleassignmentexists).

### A kubectl step fails with "is forbidden"

Cause: The identity can reach the cluster through Azure Arc but lacks
Kubernetes permissions inside it.

Fix: Explain the gap and point the user to the troubleshooting guide's
section on this error. Granting cluster roles is the user's decision.

### An operation reports "unknown"

Cause: Site Ops could not confirm the provider's final result.

Fix: Inspect the named deployment before deciding to deploy again.

### A step failed and later steps are "not-run"

Cause: One operation failed, which stops the remaining operations for that
Site.

Fix: Show the failure, correct the cause, then prepare a new plan through the
deploy-aio or upgrade-aio skill.
