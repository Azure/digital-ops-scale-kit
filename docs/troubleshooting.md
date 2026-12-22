# Troubleshooting

Common issues and solutions. For problems while installing Site Ops, see
[installation problems](install-siteops.md#common-problems).

## Deployment commands and published content

### "is a global option. Put it before the command"

```
siteops: error: -w is a global option. Put it before the command: siteops -w PATH plan ...
```

**Cause**: A global option came after the command name. `-w`/`--workspace`,
`--project`, `--approved-source`, `--trust-policy`, `--trusted-root`,
`--extra-sites-dir` and `-v` select content, trust and logging for the whole
invocation, so Site Ops accepts them only before the command. The message
names every misplaced global option.

**Solution**: Nothing was read. Move the options before the command, for
example `siteops -w workspaces/iot-operations plan aio-install`.

### "Manifest not found"

```
Error: Manifest not found. Did you mean 'aio-install'? Run `siteops browse` to list manifests, or use an explicit path.
```

An explicit path that does not exist, such as the earlier
`manifests/aio-install.yaml`, names the closest current manifest and its path:

```
Error: Manifest not found. Did you mean 'aio-install' (manifests/aio-install/manifest.yaml)? Run `siteops browse` to list manifests.
```

**Cause**: No manifest in the selected workspace or release has that name or
path. When the name misspells one manifest's name, Site Ops suggests it. A
name with another word, such as `aio-uninstall`, gets no suggestion.
Redacted output omits the suggestion.

**Solution**: Use the suggested name, list the manifests with
`siteops browse`, or pass an explicit path such as
`./manifests/custom/manifest.yaml`.

### "Noninteractive deployment requires --yes"

```
siteops: error: Noninteractive deployment requires --yes. Use `plan` to inspect without deploying.
```

**Cause**: `deploy` ran without `--yes` where it cannot ask for confirmation:
JSON output, redacted output, a CI environment (`CI`, `GITHUB_ACTIONS` or
`TF_BUILD` set), or an input or error stream that is not a terminal.

**Solution**: Nothing was read or deployed. Review the plan with
`siteops plan`, then rerun `deploy` with `--yes` when you confirm unattended
execution.

### "Direct content requires explicit Site inputs"

```
siteops: error: Direct content requires explicit Site inputs or --project for configured Sites.
```

**Cause**: `plan`, `deploy` or `validate` used `--source SOURCE@RELEASE`
without `--input`, `--input-file`, `--site-file` or `--project`. Example Sites
inside a published release are not deployment targets.

**Solution**: For one Site, supply it with `--input` or `--input-file` as
shown in [guided inputs](guided-inputs.md), or pass a complete `--site-file`.
For configured Sites, run the command from a pinned project with
`--approved-source NAME --project DIRECTORY` instead of `--source`, as
[operator projects](projects.md#run-project-pin) shows.

### "Workspace pin not found"

```
Error: Workspace pin not found. Use project pin to select a package, or -w to select local content.
```

`siteops project show` reports the same condition with only the pin command:

```
Error: Workspace pin not found. Create one with `siteops --approved-source NAME project pin DIRECTORY --release RELEASE`.
```

**Cause**: The selected project has no `siteops.pin`, and the command selected
neither local content with `-w` nor a release with `--source`.

**Solution**: For configured Sites, pin a release in the project with
`siteops --approved-source NAME project pin DIRECTORY --release RELEASE`, as
[operator projects](projects.md#run-project-pin) describes, then put
`--approved-source NAME` before later commands. For a single Site or a
one-off run, select a release with `--source NAME@RELEASE`, or local content
with `-w`.

### "GitHub CLI 2.95 or newer is required"

```
Error: GitHub CLI 2.95 or newer is required for detached verification.
```

**Cause**: Site Ops verifies every use of published workspace content with
GitHub CLI, and no `gh` executable is on `PATH`. Related errors report an
unsupported version or a `gh` executable that other users can change.

**Solution**: Install GitHub CLI 2.95 or a later 2.x release from
https://cli.github.com or your approved channel, in a location that only you
or administrators can change. No GitHub login is needed.

### "GitHub API rate limit was reached"

```
Error: GitHub API rate limit was reached. It resets at 17:36 UTC (in 24 minutes). Retry after that time, or set GH_TOKEN to a GitHub token with public read access, for example `export GH_TOKEN=$(gh auth token)`.
```

**Cause**: `--source`, `project pin` and `browse --source` read release and
repository metadata from the GitHub API. Without credentials, GitHub limits
these requests for each IP address, and everyone behind a shared address
shares that limit, for example on a corporate network, Cloud Shell or
Codespaces. The error code is `github.rate-limit`. `browse --source` adds a
suggestion to use `--offline-content` with previously cached metadata.

**Solution**: Retry after the reported time, or set `GH_TOKEN` so the
requests use the limit of your own account:

```bash
export GH_TOKEN=$(gh auth token)
```

```powershell
$env:GH_TOKEN = gh auth token
```

Any GitHub token that can read public repositories works. Site Ops sends it
only to `https://api.github.com` and downloads release files without it.
Site Ops ignores `GITHUB_TOKEN`. When that variable is set, for example in
Codespaces, the message instead suggests choosing its token explicitly with
`export GH_TOKEN="$GITHUB_TOKEN"`. When the message names the token in
`GH_TOKEN`, that token's own limit was reached, so retry after the reported
time. See
[source access](remote-content.md#public-and-authorized-source-access).

### "The approved source policy has expired"

```
Error: The approved source policy has expired. Inspect it with `siteops source show official`. Renew a standard enrollment with `siteops source enroll official`. For a custom policy, remove the name and enroll it again with reviewed trust files.
```

**Cause**: The enrollment for the source name in `--source NAME@<release>` or
`--approved-source NAME` is older than its policy allows. The message names
that source, and redacted output shows `NAME` instead. The error code is
`source.profile-expired`. Enrollments created by `siteops source enroll` last
30 days.

**Solution**: Run `siteops source enroll NAME` again to renew it with the same
publisher. For a custom policy, follow
[renew a custom policy](projects.md#use-a-custom-policy). When renewal
reports `The GitHub trusted-root snapshot could not be obtained.`, follow
[renew on a restricted network](projects.md#renew-on-a-restricted-network).

### "Approved source '...' is not enrolled"

```
Error: Approved source 'official' is not enrolled. Run `siteops source enroll official`. Add --source github:OWNER/REPO to enroll a publisher other than the official one.
Error: Approved source 'official' is not enrolled. Run `siteops source list` to see enrolled names.
```

**Cause**: No source is enrolled under the name used in `--source NAME@<release>`,
`--approved-source NAME` or `siteops source show NAME`, which print the first
message, or in `siteops source remove NAME`, which prints the second. The error
code is `source.profile-missing`. Redacted output omits the name.

**Solution**: Run `siteops source list` to see the enrolled names, or enroll
the official publisher with `siteops source enroll NAME`. See
[approved sources](projects.md#use-an-approved-source).

### "Verified content requires an approved source"

```
Error: Verified content from github:Azure/digital-ops-scale-kit requires an approved source. Approved source 'official' is enrolled for github:Azure/digital-ops-scale-kit: put --approved-source official before the command.
```

**Cause**: A command used a workspace pin, `project pin` or a
`--source github:OWNER/REPO@<release>` locator without an approved source or
trust files. The error code is `project.trust-required`. When a source is
enrolled for that publisher, the message names it. For a locator it suggests
`--source official@<release>` instead. When none is enrolled, it shows the
`siteops source enroll NAME --source github:OWNER/REPO` command. Redacted
output omits the publisher and source names.

**Solution**: Add the named approved source as the message shows, or enroll
one first. Independent `--trust-policy` and `--trusted-root` files are an
alternative.

### "The approved source does not match the selected workspace source"

```
Error: Approved source 'fork' does not match the selected workspace source: it is enrolled for github:example/fork, not github:Azure/digital-ops-scale-kit. Approved source 'official' is enrolled for github:Azure/digital-ops-scale-kit: put --approved-source official before the command.
```

**Cause**: `--approved-source NAME` names a source enrolled for a different
publisher than the project pin or `--source` locator.

**Solution**: Use the approved source the message names, or enroll one for
that publisher.

### "Choose one approved source"

```
Error: Choose one approved source: --source NAME@RELEASE or --approved-source NAME, not both.
```

**Cause**: The command named an approved source twice: in
`--source NAME@<release>` and in global `--approved-source NAME`.

**Solution**: Keep `--source NAME@<release>` for a direct release. Use global
`--approved-source NAME` only with a project pin, `project pin` or a
`--source github:OWNER/REPO@<release>` locator.

### "apply only to a workspace pin or --source content"

```
Error: --approved-source, --trust-policy and --trusted-root apply only to a workspace pin or --source content, not to a local workspace.
Error: --offline-content applies only to a workspace pin, not to a local workspace.
```

**Cause**: Trust options were given with local content selected by `-w` or
local workspace discovery. Local content is not verified, so the options have
no effect there. The same applies to `--offline-content`.

**Solution**: Remove the options, or select verified content with
`--project DIRECTORY` or `--source NAME@<release>`.

### "The existing source approval differs"

```
Error: The existing source approval differs. Remove it before enrolling changed trust.
```

**Cause**: `siteops source enroll NAME` would change the publisher or release
identity that `NAME` already approves. Site Ops never replaces trust
silently.

**Solution**: Inspect the record with `siteops source show NAME`. Enroll the
other publisher under a new name, or run `siteops source remove NAME` first
if you intend to replace it.

### "The artifact proof names ..." or "The detached artifact proof did not pass verification"

```
Error: The artifact proof names a runner class that the approved source does not allow.
```

**Cause**: Site Ops checks the signed proof of every published package
against the approved source before it uses the package. When the proof
itself verifies for the approved repository, the message names the check
that failed, without the observed value. The error code is
`artifact.invalid`.

| Message names | What failed |
|---|---|
| a certificate issuer | A certificate issuer other than GitHub Actions issued the signing certificate. |
| a source repository | The package was built in another repository than the policy allows. |
| a source branch or tag | The package was built from another branch or tag than the policy allows. |
| a source commit | The proof names another commit than the selected release records. |
| a signing workflow or a calling workflow | Another workflow signed or called the build. |
| a runner class | The package was built on another runner class than the policy allows. |
| did not pass verification | Site Ops could not name the reason. The proof signature may not verify with the trusted root stored for the source, or the proof may come from another repository, signing repository or certificate issuer. |

**Solution**: Confirm that you selected the intended release and publisher.
`siteops source show NAME` prints the policy that the proof must satisfy. A
custom policy that no longer matches how the publisher builds releases needs
reviewed trust files, as
[renew a custom policy](projects.md#use-a-custom-policy) describes. If the
release and publisher are right and the message is
`did not pass verification`, renew the enrollment with
`siteops source enroll NAME`, which refreshes the trusted root, and retry.
Browse reports the pinned source with verification `failed` in its JSON
output.

## Azure CLI errors

[Azure CLI and az login](install-siteops.md#azure-cli-and-az-login) lists what
needs Azure CLI and which accounts work.

### "Azure CLI (`az`) was not found on PATH"

```
Error: Azure CLI (`az`) was not found on PATH. Install Azure CLI and retry. Step 'aio-instance' needs Azure CLI to submit ARM deployments or read resource tags. Installation instructions are at https://aka.ms/installazurecli.
```

**Cause**: `siteops plan` or `siteops deploy` selected deployment, wait or
`kubectl` steps, and no `az` executable is on `PATH`. For a `kubectl` step the
message says the step needs Azure CLI and its connectedk8s extension. Local
JSON plans report `capability.arm-control-plane.missing` or
`capability.arc-proxy.missing`, and publishable JSON plans report
`plan.capability-unavailable`, with the same fix.

**Solution**: Nothing ran. Install Azure CLI from
https://aka.ms/installazurecli and open a new shell. For `kubectl` steps, also
run `az extension add --name connectedk8s`. Then rerun the command.

### "The Azure CLI connectedk8s extension is not installed"

```
Error: The Azure CLI connectedk8s extension is not installed. Step 'opc-plc-simulator' needs Azure CLI and its connectedk8s extension to reach the cluster through `az connectedk8s proxy`. Run `az extension add --name connectedk8s`, then rerun the command.
```

**Cause**: A selected `kubectl` step reaches its cluster through
`az connectedk8s proxy`. Before anything runs, `siteops plan` and
`siteops deploy` ask Azure CLI whether the extension is installed, and it is
not. The `kubectl` steps are blocked. When Azure CLI is set to install
extensions without a prompt, through
`az config set extension.use_dynamic_install=yes_without_prompt` or the
`AZURE_EXTENSION_USE_DYNAMIC_INSTALL` environment variable, the plan proceeds
and Azure CLI installs the extension on first use instead.

**Solution**: Nothing ran. Run `az extension add --name connectedk8s`, then
rerun the command.

### "Azure CLI (`az`) with Bicep is required for Bicep template steps"

```
Azure CLI (`az`) with Bicep is required for Bicep template steps. Install Azure CLI from https://aka.ms/installazurecli, run `az bicep install`, then rerun the command.
```

**Cause**: `siteops plan` or `siteops deploy` compiles Bicep templates through
Azure CLI, and its Bicep compiler is missing or could not run. Redacted output
and publishable JSON print this text. Local output names the steps and the
observed cause.

**Solution**: Nothing ran. Run `az bicep install`, then rerun the command.

### "The target subscription is not visible to the account signed in to Azure CLI"

```
The target subscription is not visible to the account signed in to Azure CLI. No deployment was started. Run `az account list` to see the subscriptions this account can use, or run `az login` with an account that can access the subscription. Azure CLI reported: ERROR: Subscription '<subscription>' not found. Check the spelling and casing and try again.
```

**Cause**: The Site's `subscription` is not among the subscriptions of the
account signed in to Azure CLI. Azure CLI rejects the request before sending
it, so the step fails rather than reporting an unconfirmed result. A reported
`Profile has tenant-level account only` means the account can sign in to the
tenant but can use no subscription. A wait step reports the same cause.

**Solution**: Run `az account list` and look for the Site's subscription. If
it is missing, sign in with an account that can access it, assign the service
principal a role on it, or correct `subscription` in the Site. Then rerun the
command.

### "Azure CLI 2.70.0 or newer is required"

```
Error: Azure CLI 2.69.0 was found. Azure CLI 2.70.0 or newer is required. Run `az upgrade`, then retry.
```

**Cause**: `plan` or `deploy` selected steps that use Azure CLI, and the
installed Azure CLI is older than 2.70.0, or `az version` did not report a
version that Site Ops could read. Nothing was submitted.

**Solution**: Run `az upgrade`, or install a current release from
https://aka.ms/installazurecli. If the message says the version could not be
read, check that `az version --output json` reports an `azure-cli` version.
Then rerun the command.

### "Template parameters have no value"

```
Template parameters have no value, so the deployment was rejected before any resource changed. Add values for them to the step's parameter files or the Site's parameters, then retry. Azure CLI reported: WARNING: Missing input parameters: location
```

**Cause**: A template parameter without a default has no value in the step's
parameter files or the Site's `parameters`. Site Ops runs Azure CLI without
prompts, so Azure CLI names the missing parameters and Azure Resource Manager
rejects the template before any resource changes.

**Solution**: Add the named parameters to the step's parameter files or the
Site's `parameters`, review the plan with `siteops plan`, then rerun the
command.

### "Input '...' read failed"

```
Error: inputs.resource.not-logged-in: Input 'cluster' read failed. The selected Azure CLI session is not signed in. Run `az login`, then retry.
```

**Cause**: `inputs --read-resources`, or `plan` and `deploy` with a resource
ID answer, read the resource through Azure CLI before planning. The code
after `inputs.resource.` names the reason, and the message ends with its fix.

| Code | Fix |
|---|---|
| `tool-missing` | Install Azure CLI from https://aka.ms/installazurecli and make sure `az` is on `PATH`. |
| `not-logged-in` | Run `az login`. |
| `subscription-missing` | Run `az account list`, or sign in with an account that can access the subscription. |
| `forbidden` | Ask for a role that grants read access to the resource, such as Reader. |
| `not-found` | Check the resource ID. |
| `timeout` | Azure CLI did not answer within one minute. Check network access to Azure, then retry. If Azure is throttling reads, wait a few minutes before you retry. |
| `throttled` | Azure throttled the read. Wait a few minutes, then run the command again. |
| `server-error` | Azure reported a server error. Run the command again later. |
| `tls-verification-disabled` | Unset `AZURE_CLI_DISABLE_CONNECTION_VERIFICATION`, which turns off TLS certificate verification for any nonempty value, including `0` and `false`. Behind a proxy that inspects TLS, set `REQUESTS_CA_BUNDLE` to a CA bundle that also holds the proxy's certificate, as [Work behind a proxy](https://learn.microsoft.com/cli/azure/use-azure-cli-successfully-troubleshooting#work-behind-a-proxy) describes. |
| `invalid-endpoint` | Azure CLI refused to send the read to the active cloud's Resource Manager endpoint, because it does not use HTTPS. Run `az cloud show` and check `endpoints.resourceManager`, which should be an HTTPS address that names only a host and optionally a port, such as `https://management.azure.com/`. Then run `az cloud set --name <cloud>` to select a cloud that has such an endpoint, or `az cloud update --endpoint-resource-manager <address>` to correct it. |

**Solution**: Nothing was planned or deployed. Apply the fix, then rerun the
same command.

## Typed inputs

### "contain an unknown input"

```
Error: Inline inputs contain an unknown input 'clster'. Did you mean 'cluster'?
```

**Cause**: An `--input NAME=VALUE` name, or a name under `values:` in an
`--input-file` (reported as `Input values contain ...`), is not declared by
the manifest. Site Ops suggests a declared name only when the typed name
misspells it and keeps each of its words, and names two to four when they
are equally close. A shortened or reworded name, such as
`skipVaultRoleAssignments`, gets no suggestion, since the words it leaves
out can name a broader input. Redacted output omits the name and the
suggestion.

**Solution**: Use the suggested name, or run the `siteops inputs` command
that the message names, with the options that chose the content, to list the
declared inputs and what each one does.

### "Missing required input" or "so Site Ops can read the cluster's"

```
Error: Missing required input 'instance'. Supply `--input instance=<AIO-instance-resource-ID>` so Site Ops can read the cluster's OIDC issuer and workload identity settings.
Error: inputs.resource.requirement-unverified: With `enableSecretSync=true`, supply `--input cluster=<Arc-cluster-resource-ID>` so Site Ops can read the cluster's OIDC issuer and workload identity settings.
```

**Cause**: The manifest needs an answer that was not supplied. Secret Sync
needs the cluster's OIDC issuer and workload identity settings, so
`secretsync`, and `aio-install` with `enableSecretSync=true`, need a resource
ID that Site Ops reads before planning, even when the other answers are
complete. The error codes are `inputs.invalid` and
`inputs.resource.requirement-unverified`.

**Solution**: Add the named `--input`, or run `siteops inputs MANIFEST` to list
the required answers. See [guided inputs](guided-inputs.md).

### "name does not fit input 'siteName'"

```
Error: The cluster name 'Plant_A' does not fit input 'siteName'. Supply `--input siteName=<name>`. Input 'siteName' must be a lowercase DNS label, starting and ending with a letter or digit, with at most 63 characters.
```

**Cause**: Without `siteName`, the Site takes the cluster's name in lowercase.
This cluster's name is not a valid Site name, for example because it contains
an underscore or is longer than 59 characters. Redacted output omits the
cluster name.

**Solution**: Add `--input siteName=<name>` with lowercase letters, digits and
interior hyphens.

### "already exists. Choose a new file name"

```
Error: ./aio-inputs.yaml already exists. Choose a new file name.
Error: The directory for ./answers/aio-inputs.yaml does not exist.
```

**Cause**: `inputs --example FILE` or `inputs --save-site FILE` never replaces
an existing file or creates a directory. Redacted output omits the path.

**Solution**: Choose a new file name or an existing directory.

## Validation errors

### "Site files not found for manifest"

```
Error: Site files not found for manifest 'aio-install': munich-dev. Create those Site YAML files under `sites/`, or fix the Site names listed in the manifest.
```

**Cause**: A name in the manifest's `sites:` list matches no Site file.
`siteops sites NAME` reports `Error: No Sites matched the selector: name=NAME`
for the same cause.

**Solution**: Check `sites/` directory. The Site basename, relative path, or internal `name:` must match the identifier referenced in the manifest. See [targeting.md](targeting.md) for the identity model.

### "CLI selector matched no Sites"

```
Error: CLI selector `-l environment=prdo` matched no Sites. `environment=prdo` requested. Workspace `environment` values: 'dev', 'prod', 'sample', 'staging'.
```

**Cause**: A typo in `-l/--selector`, or the requested label value does not exist on any Site.

**Solution**: The diagnostic lists the workspace's actual values for each requested key. Fix the typo or update the Site labels. See [targeting.md](targeting.md) for the selector grammar and the diagnostic when nothing matches.

### "does not match -l"

```
Error: Site 'plant-one' does not match -l environment=prod (its environment label is dev).
Error: The Site does not match the -l label requirement. Check its name and labels against each -l term.
```

**Cause**: The command received one explicit Site through `--site-file`,
`--input-file` or `--input`, together with `-l`. With an explicit Site, every
`-l` term is a requirement: each label must have the requested value, and
`name=` must match the Site's `name:` field. The Azure Pipelines deploy
pipeline always passes its environment selector with `siteFile`, for
example `-l environment=prod`. In that pipeline, this error means the Site
file is labeled for another environment. Redacted plain `plan` and `deploy`
errors use the second form. Publishable JSON and pipeline plan summaries
instead report
`plan.targeting.conflict: The supplied Site conflicts with the selected target requirements.`
No plan is prepared and nothing is deployed.

**Solution**: Select the environment the Site is labeled for, or use a Site
labeled for the selected environment. To see which term differs, run the
same `siteops plan` command locally with `SITEOPS_REDACT_OUTPUT=0`. See
[label requirements](targeting.md#label-requirements-for-an-explicit-site).

### "Template not found"

```
Error: Template not found: templates/missing.bicep
```

**Cause**: Template path is incorrect or file doesn't exist.

**Solution**: Paths are relative to workspace directory. Verify the path exists.

### "references unknown step"

```
Error: Step 'aio-instance' references unknown step 'schema-reg' in parameters/p.yaml
```

**Cause**: Output chaining references a step that doesn't exist.

**Solution**: Check step names in manifest match the references in parameter files.

### "This content may need a newer Site Ops engine"

```
Step 'deploy' in 'manifests/main.yaml' has unsupported type `wiat`. Did you mean `wait`? Supported: deployment, kubectl, wait. This content may need a newer Site Ops engine.
```

**Cause**: A step uses a field or `type` that this engine does not define,
either a typo or content written for a newer Site Ops engine.

**Solution**: Correct the field or type the message names. For content from a
newer release, install the engine that the release names.

### Site looks wrong after inheritance / overlay

When a Site's resolved values disagree with what you expect (wrong location, missing label, an overlay in `sites.local/` or an extras dir not taking effect), preview the fully resolved shape:

```
siteops -w <workspace> sites <name> --output yaml
```

The output is the resolved Site as a single YAML document, with
`resourceGroup` omitted for Sites without a resource group. To see which file
contributed each value, use `siteops -w <workspace> sites <name> --show-sources`
with the default plain output.

## Deployment errors

### "ResourceGroupNotFound"

**Cause**: Resource group doesn't exist yet.

**Solution**: Either create the resource group first, or use a step at subscription scope to create it.

### "AuthorizationFailed"

**Cause**: The identity signed in to Azure CLI may not perform the action
that the error names at the scope it names. Local output and the Azure
activity log show the caller, the action and the scope.

**Solution**: Before you grant anything, check which identity made the call,
the denied action, the scope, and whether a condition on its role
assignment denied it. Then grant the narrowest role that allows that action
at that scope:

- `Microsoft.Authorization/roleAssignments/write` or
  `Microsoft.Authorization/roleAssignments/delete`: the operation assigns or
  removes roles, as `aio-install`, Secret Sync enablement and the OPC UA
  solution sample do unless the Site's skip settings leave those grants to
  you. Delegate Role
  Based Access Control Administrator with a condition that allows only the
  roles that operation writes. The condition limits this delegation to those
  roles, so a role that it omits is denied the same way. When
  [Assign Azure roles](ci-cd-setup.md#assign-azure-roles) lists an omitted
  role for that operation, add it to the condition. Where the role table there
  names a setting for that role, you can instead set that setting and have an
  administrator grant every role that the setting leaves to you. When the
  identity cannot get role assignment rights at all, set
  `skipAllRoleAssignments: true` with `aio.role-assignment-control/v1` in the
  Site's `requiredFeatures`, as
  [deploy without role assignment rights](ci-cd-setup.md#deploy-without-role-assignment-rights)
  shows. Role assignments are additive, so
  Owner or User Access Administrator on the deployment identity would defeat
  the condition. Do not grant either as a workaround.
- A resource write in a deployment at the Site's resource group: Contributor
  there is the usual fit, and all that `aio-upgrade` needs.
- A read: Reader, or a narrower role that allows that read, can be enough.

With v1.0.0b7, `aio-install` assigns Contributor to the AIO extension on the
schema registry instead of Azure Device Registry Administrator, so the
condition allows Contributor's ID in its place.

### "RoleAssignmentExists"

**Cause**: Each role assignment that the content writes has a fixed name, so
a later deployment updates its own assignment rather than adding another.
Azure refuses it when the principal already holds that role at that scope
under another assignment, such as one an administrator granted, or one left
after a Site dropped a skip.

**Solution**: Keep the existing assignment, and leave that grant to it: set
the failing step's setting on the Site, then review a new plan and deploy
again. A skip set to `true` also needs `aio.role-assignment-control/v1` in
the Site's `requiredFeatures`, which the typed `--input` adds. Check that the
new plan lists the setting under the Site's
`Settings changed from their defaults:`. A Site key that differs from it by a
word, such as `skipSchemaRegistryRoleAssignments`, is not that setting and
is ignored without a warning.

| Failing step | Role it writes | Setting |
|---|---|---|
| `schema-registry` | Storage Blob Data Contributor, to the schema registry on its storage container | `skipSchemaRegistryStorageRoleAssignments: true` |
| `schema-registry-role` | Azure Device Registry Administrator, to the AIO extension on the schema registry | `skipAioSchemaRegistryRoleAssignments: true` |
| `secretsync` | Key Vault Secrets User and Key Vault Reader, to the Secret Sync managed identity on the Key Vault | `skipSecretSyncKeyVaultRoleAssignments: true` |
| `opc-ua-solution` | Azure Event Hubs Data Sender, to the AIO extension on the sample's Event Hubs namespace | `createRoleAssignment: false` |

`skipAllRoleAssignments: true` skips all of them, and any grant that later
content adds. Each other setting skips only the grants in its own row, never
another grant on the same kind of resource, as
[Assign Azure roles](ci-cd-setup.md#assign-azure-roles) states with the role
IDs. Each `skip` setting names the identity that receives the grant and then
the resource the grant is on, in the order the "Role it writes" column reads:
the `schema-registry` step's grant, to the schema registry on its storage
container, is `skipSchemaRegistryStorageRoleAssignments`, and the
`schema-registry-role` step's grant, to the AIO extension on the schema
registry, is `skipAioSchemaRegistryRoleAssignments`.

`skipSecretSyncKeyVaultRoleAssignments` skips both Key Vault grants, and a
refused assignment proves only that one of them exists. Before you rely on
it, check that the Secret Sync managed identity holds both Key Vault Secrets
User and Key Vault Reader on the vault, and have an administrator grant
whichever is missing.
[Deploy without role assignment rights](ci-cd-setup.md#deploy-without-role-assignment-rights)
shows how to find the principal and scope and confirm the grants.

### A `kubectl` step fails with "is forbidden"

**Cause**: The identity has Azure permissions on the cluster resource but no Kubernetes RBAC inside
the cluster. Arc cluster connect authorizes the connection rather than the operations that travel
over it, so ARM steps succeed while a `kubectl` step is refused by the API server.

**Solution**: Grant the identity named in the error the Kubernetes permissions its step needs, in
the namespace the step writes to. Run the grant from a context that already holds cluster admin,
since the Arc proxy is the connection being refused.

For a development cluster, binding the standard `admin` role to the target namespace is the quickest
way to continue:

```bash
kubectl create rolebinding siteops-admin --clusterrole=admin --user=<object-id> --namespace=azure-iot-operations
```

Choose the role deliberately before using this beyond a development cluster. `admin` grants read on
Secrets in that namespace, which is where Secret Sync materializes Key Vault values. It also grants
creation of Roles and RoleBindings, which lets a holder widen its own access. Bind a `ClusterRole`
naming the resources your manifests manage instead. A manifest that applies its own Role or
RoleBinding, as the OPC UA sample's simulator does, needs those verbs in the grant. See
[ci-cd-setup.md](ci-cd-setup.md#kubernetes-rbac-for-arc-proxy-operations) for the Azure RBAC
alternative, which keeps the decision in Azure rather than on the cluster.

### Pods restart with exit code 139 on Ubuntu 26.04

**Cause**: One known cause is the default AppArmor profile of containerd, the host's container runtime.
On Ubuntu 26.04 with a recent kernel, the profile can block signals between the processes and threads
of one container. The .NET runtime needs those signals and stops when they are refused, often without
an error message, so a .NET pod, such as the OPC PLC simulator in the samples, can restart with exit
code 139. PostgreSQL and other programs that signal their own processes can fail too.
[containerd 2.3.8 and 2.4.3 fix it](https://github.com/containerd/containerd/pull/14487). Other faults
can end with the same exit code.

To check for it, look for denied signals in the host's kernel log:

```bash
sudo journalctl -k | grep 'apparmor="DENIED" operation="signal"'
```

A line from this cause names the profile `cri-containerd.apparmor.d` and the peer
`cri-containerd.apparmor.d//&unconfined`. No match does not rule the cause out. Where auditd runs,
search `/var/log/audit/audit.log` too.

**Solution**: Use a K3s release with the fix, v1.36.8, v1.37.4 or later in either line, or run the
cluster on Ubuntu 24.04. Before you change the Kubernetes version, check the versions that
[Azure IoT Operations supports](https://learn.microsoft.com/azure/iot-operations/overview-support).

### Partial deployment failure

**Cause**: One step failed, stopping the deployment to that Site.

**Solution**:

1. Inspect the failure details and affected resources.
2. Correct the issue and review a fresh `siteops plan`.
3. Decide whether to deploy again based on the resources' current state.

The final summary reports every prepared operation, so the steps that never
started after the failure are listed as `not-run`. A new run executes a
fresh plan rather than resuming only unfinished operations.

### Ctrl+C does not return the prompt right away

**Cause**: During execution, a stop request reaches waiting code immediately,
but a call already running in a child process is not interrupted. Site Ops
waits for it rather than abandoning scratch files and observed outcomes.

**Solution**: Wait for the call in flight. The bounds are 60 seconds for one
deployment state read, 5 minutes for a deployment submission, and 10 minutes
for a kubectl operation. Pressing Ctrl+C again repeats the same expectation.
An interrupted execution prints its final result and exits `130`. Stopping
locally does not cancel accepted Azure work, so inspect unconfirmed effects
before deciding to deploy again.

During preparation or the confirmation prompt, Ctrl+C cancels the command
before any operation is submitted and exits `130`. `deploy` reports
`Deployment cancelled. No operations were submitted.` Local tool cleanup,
such as stopping a template compilation, can delay the return.

### An operation reports "unknown"

**Cause**: The provider's final result could not be confirmed, for example
after lost observation or an incomplete kubectl apply.

**Solution**: Inspect the affected resources before deciding to deploy
again. For an ARM operation, local output names the unconfirmed deployment.
Check it in the Azure portal or use the command for its scope:

```bash
az deployment group show --name <deployment> --resource-group <resource-group> --subscription <subscription>
az deployment sub show --name <deployment> --subscription <subscription>
```

For a kubectl or wait operation, inspect its resources or condition at the
target. See [run-output.md](run-output.md).

## Azure Pipelines templates

### "The templates need their matching automation scripts"

```
Release installation requires the matching automation scripts. Select templateRepository or copy the matching helpers.
The templates need their matching automation scripts. Set templateRepository to the repository resource that holds the templates, or copy the matching helpers.
Site overrides need the matching automation scripts. Set templateRepository to the repository resource that holds the templates, or copy the matching helpers.
```

**Cause**: The stage templates run helper scripts from the repository that
holds the templates. A pipeline that references them from another repository
without `templateRepository` makes its own checkout that repository, so the
helpers are missing. Copied templates report the same message when a helper
from the matching set was not copied.

**Solution**: Set `templateRepository` to the alias of the repository
resource that holds the templates, or copy the complete matching set. See
[templates your pipeline uses](ci-cd-setup.md#templates-your-pipeline-uses).

## Arc proxy issues

### "Failed to establish Arc proxy"

**Cause**: Arc cluster unreachable or cluster connect not enabled.
An earlier log line names the cause, as described in the entries below.

**Solution**:

1. Verify cluster is connected: `az connectedk8s show -n <cluster> -g <rg>`
2. Enable cluster connect: `az connectedk8s enable-features -n <cluster> -g <rg> --features cluster-connect`

### "Arc proxy needs the Azure CLI connectedk8s extension"

```
Arc proxy needs the Azure CLI connectedk8s extension. Run `az extension add --name connectedk8s`, then retry. Azure CLI reported: ERROR: The command requires the extension connectedk8s. ...
```

**Cause**: `az connectedk8s proxy` exited because the extension is missing.
Site Ops gives Azure CLI no input, so Azure CLI cannot offer to install the
extension and exits instead of waiting.

**Solution**: Run `az extension add --name connectedk8s`, then rerun the
command. `siteops plan` reports the same condition before anything runs.

### "Arc proxy did not open local port"

```
Arc proxy did not open local port 47021 within 180s. Check network access to Azure, that the cluster has cluster connect enabled, and that the account signed in to Azure CLI can reach it.
```

**Cause**: `az connectedk8s proxy` kept running but never accepted
connections on its local port. On first use it also downloads its proxy
binary, which needs network access.

**Solution**: Check the cluster with
`az connectedk8s show -n <cluster> -g <rg>`, enable cluster connect as shown
above, and confirm that the account signed in to Azure CLI can access the
cluster resource. Then retry.

### "Arc proxy opened local port ... but did not become responsive"

```
Arc proxy opened local port 47021 but did not become responsive within 180s. Check that the cluster is reachable and that the account signed in to Azure CLI can use cluster connect.
```

**Cause**: The proxy listened locally, but `kubectl` could not reach the
cluster's API server through it before the deadline.

**Solution**: Confirm the cluster is connected and its agents are healthy with
`az connectedk8s show -n <cluster> -g <rg>`. Check that the account can use
cluster connect on the cluster, then retry.

### "Connection refused" during Arc proxy setup

**Cause**: The Arc proxy did not become ready on its allocated local port, or
an external process occupied the slot.

**Solution**: Site Ops allocates separate slots for concurrent proxies and
retries explicit failures when a port is in use. If the error persists, stop
stale manual proxy sessions or wait for the process using the port to finish,
then retry.

## Debug commands

```bash
# Prepare and show the executable deployment plan
siteops -w workspaces/iot-operations plan manifests/aio-install/manifest.yaml

# Emit one publishable JSON plan document
siteops -w workspaces/iot-operations plan manifests/aio-install/manifest.yaml --output json --projection publishable

# Show the faster compile-free plan shape
siteops -w workspaces/iot-operations plan manifests/aio-install/manifest.yaml --describe

# Show every value's source file (post inherit + overlay merge)
siteops -w workspaces/iot-operations sites <name> --show-sources

# Print the fully resolved Site as YAML
siteops -w workspaces/iot-operations sites <name> --output yaml

# Check Azure CLI authentication
az account show
```

For an explicitly confirmed deployment, follow the
[run output guide](run-output.md). Deployment changes the selected targets,
so use a bounded selector and review its plan before unattended execution.
