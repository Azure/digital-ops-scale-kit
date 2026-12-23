# Upgrade Scale Kit

This guide lists what to change when you move to a newer Scale Kit release.
To upgrade Azure IoT Operations (AIO) on your clusters, see
[AIO releases](aio-releases.md) and the
[upgrade operation](../workspaces/iot-operations/manifests/aio-upgrade/README.md).

## How to upgrade

1. Find your starting release in the next table.
2. On your own machine, with the release you run now, check your workspace
   and fix what it reports. For a project, put `--project DIRECTORY` in
   place of `-w <workspace>`, with `--approved-source NAME` before it for
   `validate`:

   ```bash
   siteops -w <workspace> sites
   siteops -w <workspace> validate <manifest>
   ```

3. [Install the Site Ops engine](install-siteops.md) of the Scale Kit
   release you move to. Take its workspace content and Azure Pipelines
   templates from the same release. For a project, pin the new release with
   `siteops --approved-source NAME project pin DIRECTORY --release RELEASE`.
   For a single Site, change the release in `--source NAME@RELEASE`.
4. Do the sections that the next table names, oldest first. In each, do the
   rows of its table that match how you use Scale Kit.
5. Plan each Manifest you deploy, fix what it reports, then deploy. For a
   project, put `--approved-source NAME --project DIRECTORY` in place of
   `-w <workspace>`:

   ```bash
   siteops -w <workspace> plan <manifest> -l <selector>
   ```

`plan` needs v1.0.0b7 or later. If a command stops after you upgrade, find
its message in [If you see this message](#if-you-see-this-message).

## Find your starting release

| You run | Do these sections, oldest first |
|---|---|
| v1.0.0b7 | To v1.0.0b8 |
| v1.0.0b6 | To v1.0.0b7 and each later section |
| v1.0.0b5 | To v1.0.0b6 and each later section |
| v1.0.0b4 | To v1.0.0b5 and each later section |
| v1.0.0b2 or v1.0.0b3 | To v1.0.0b3 from v1.0.0b2, then To v1.0.0b4 and each later section. If you move to v1.0.0b7 or later with the Azure Pipelines templates, follow the template rows of To v1.0.0b7 instead of those of older sections. |
| Not sure | The oldest release you might run |

Stop at the release you move to.

Through v1.0.0b7, every Site Ops engine reports version `1.0.0b1`, so
`siteops --version` does not show your Scale Kit release. Your workspace,
engine and pipeline templates can also come from different releases, so
check each one:

- A clone: run `git describe --tags` for the release, and `git status` for
  local changes.
- An installed release: use the tag in the command you installed with. The
  version ends in `g` and the first 12 characters of the release commit,
  such as `siteops 1.0.0b1+build.12345.1.gabcdef123456`.
- Azure Pipelines: the `ref` of your repository resource, or the branch or
  tag the pipeline runs from, selects the templates. The engine comes from
  `siteopsSource`, or from `release` and `sourceCommit`. With neither set,
  v1.0.0b7 and later install the engine of the template repository's
  release tag, and earlier releases install it from your checkout. The
  workspace comes from your checkout.

## To v1.0.0b8 (not yet released)

v1.0.0b8 is not published yet, so this section can change. Many of its
changes keep your installations and runs on a supported path: Site Ops stops,
with a message that names the fix, rather than continue into a state that
Azure IoT Operations does not support or that Site Ops cannot check.
These are the changes from v1.0.0b7 that can need action. Do the rows that
match how you use Scale Kit.

| If you... | Do this |
|---|---|
| Use Site Ops in any way | Install the v1.0.0b8 engine, and take workspace content, Azure Pipelines templates and helper scripts from the same release. See [the v1.0.0b8 engine](#install-the-v100b8-engine). |
| Keep a v1.0.0b7 pipeline, or return to v1.0.0b7, where a Site lists `requiredFeatures` | So that v1.0.0b7 never creates the grants a Site skips, it refuses every Site that lists the field, and a run that selects Sites by label with `-l` stops when any Site in its directory lists it. Move every pipeline that reads the Site directory to v1.0.0b8 first. To return to v1.0.0b7, remove each feature only together with the settings that need it. See [the v1.0.0b8 engine](#install-the-v100b8-engine). |
| Write a step field or `type` that Site Ops does not define, such as a misspelled one | Correct or remove it. See [unknown step fields and types](#unknown-step-fields-and-types). |
| Set `skipRoleAssignments` | Once every pipeline that reads the Site directory uses v1.0.0b8, rename it `skipSecretSyncKeyVaultRoleAssignments`. Until then the old name still works. Add `aio.role-assignment-control/v1` to the Site's `requiredFeatures` when the new name is `true`, and also when it overrides a different value that another of the Site's files sets under the old name. See [Key Vault role skip](#key-vault-role-skip). |
| Use a template in a parameter name at the top level of a Site's `parameters` | Write the name without a template. See [templated parameter names](#templated-parameter-names). |
| Limit the roles your deployment identity can assign | Allow Azure Device Registry Administrator, or skip that grant. See [schema registry role](#schema-registry-role). |
| Set `brokerConfig.backendRedundancyFactor` to 1, or upgrade an instance whose broker uses 1 | Use 2 or more. An existing instance needs a new installation. See [broker redundancy](#broker-redundancy). |
| Upgrade AIO with `aio-upgrade` | Follow a supported upgrade path. When the upgrade stops, upgrade to the AIO release the message names first. See [upgrade path check](#upgrade-path-check). |
| Enable Secret Sync | Enable the OIDC issuer and workload identity on the Arc cluster first. See [Secret Sync prerequisites](#secret-sync-prerequisites). |
| Select AIO release 2512 or 2602 | Plan an upgrade to AIO release 2609. See [AIO releases 2512 and 2602](#aio-releases-2512-and-2602). |
| Treat every diagnostic in JSON results as a failure | Check its `severity`. See [warnings in JSON results](#warnings-in-json-results). |

Less common changes, including message text, are in
[other changes in v1.0.0b8](#other-changes-in-v100b8).

### Install the v1.0.0b8 engine

```text
This package requires unsupported Site Ops features.
```

An earlier engine stops on v1.0.0b8 content that declares Site Ops features
it lacks, rather than run that content wrongly. A package, which declares
every feature its content needs, stops with the message above. A local
checkout of such content stops with `has unknown top-level key(s)`, naming
`requiredFeatures`, or with `type must be string, boolean or azureResourceId`.
Install the v1.0.0b8 engine, and take the Azure Pipelines templates and their
helper scripts, such as `scripts/render-siteops-output.py`, from the same
release.

```text
Site 'plant-a' has unknown top-level key(s): `requiredFeatures`. Allowed: [...]. Merged from: sites/plant-a.yaml.
The selected target set is incomplete. Fix Sites that could not be loaded or narrow the selector.
```

A Site lists a feature in `requiredFeatures` so that content or an engine
that cannot honor the Site's settings refuses the Site instead of ignoring
them. v1.0.0b7 has only the earlier Key Vault skip, `skipRoleAssignments`,
and none of the new ones, so its refusal is what keeps it from creating the
role assignments that a v1.0.0b8 Site skips. The v1.0.0b7 engine
refuses such a Site with the first message above, or with
`has unknown spec key(s)` for a Site in the `metadata` and `spec` shape. A
v1.0.0b7 run that selects Sites by label with `-l` loads every Site in its Site
directories, so one Site that lists the field stops the run with the second
message, even when the selector does not match that Site. A run that names
its Sites, such as `-l name=plant-b`, still loads only those. With redacted
output, as in a pipeline, v1.0.0b7 reports only
[`content.unknown-field`](diagnostics.md#contentunknown-field), with the
guidance `Use a supported field in the correct container. Put operator
metadata in labels or properties.`, and
[`plan.target-set-incomplete`](diagnostics.md#plantarget-set-incomplete). The
v1.0.0b8 engine with v1.0.0b7 content refuses it with
`which the selected content does not provide`. The advice about operator
metadata does not apply. Keep the field and use the v1.0.0b8 engine and
content. Move every pipeline that reads a Site directory to v1.0.0b8 before
any Site there lists the field, including a Site that
`siteops inputs --save-site` writes there. To return to v1.0.0b7, remove a
feature only together with the settings that need it.

### Unknown step fields and types

```text
Manifest 'manifests/main.yaml' has unknown step 'deploy' key(s): `parmeters` (did you mean `parameters`?). Allowed: ['name', 'parameters', 'reports', 'scope', 'template', 'type', 'when']. This content may need a newer Site Ops engine.
Step 'deploy' in 'manifests/main.yaml' has unsupported type `wiat`. Did you mean `wait`? Supported: deployment, kubectl, wait. This content may need a newer Site Ops engine.
```

Site Ops now refuses a step field or `type` that it does not define, where
earlier engines ignored the field or ran the step as a template deployment.
It reports
[`content.unknown-field`](diagnostics.md#contentunknown-field) or
[`content.step-type-unsupported`](diagnostics.md#contentstep-type-unsupported).
This covers the fields of a step, of a kubectl step's `arc` and of a wait
step's `condition`. This affects custom Manifests
and partials, in a workspace or a package you build. Official Scale Kit
content from every release passes.

Correct or remove the field or type. Removing an unknown field or `type` keeps
what earlier engines did. Correcting a misspelled field, such as `parameters`
or `when`, applies it for the first time, so review the plan before you
deploy. If the content was written for a newer Site Ops engine, install that
engine.

### Key Vault role skip

```text
sites/plant-a.yaml sets parameters.skipRoleAssignments, renamed parameters.skipSecretSyncKeyVaultRoleAssignments. The old name still works, and content from before the rename reads only it. Once every pipeline that reads that file uses content with the new name and Site Ops v1.0.0b8 or later, use the new name in that file, and add aio.role-assignment-control/v1 to its requiredFeatures.
Site 'plant-a' sets parameters.skipSecretSyncKeyVaultRoleAssignments, which needs aio.role-assignment-control/v1. Add aio.role-assignment-control/v1 to the Site's requiredFeatures, so content that cannot honor the setting refuses the Site.
Site 'plant-a' sets parameters.skipSecretSyncKeyVaultRoleAssignments, which overrides parameters.skipRoleAssignments from sites/fleet.yaml and needs aio.role-assignment-control/v1. Add aio.role-assignment-control/v1 to the Site's requiredFeatures, so content that cannot honor the setting refuses the Site.
Set skipSecretSyncKeyVaultRoleAssignments or skipRoleAssignments, not both with different values.
```

The new name says whose grants the setting skips and on what, Secret Sync's
on the Key Vault, so it reads apart from `skipAllRoleAssignments`, which
skips every grant, and from any grant that later content adds on a vault,
which gets its own setting. Deprecated, with the old name still working:
`skipRoleAssignments` is now `skipSecretSyncKeyVaultRoleAssignments`. A
Site that sets the old name keeps its meaning, and each selected Site warns
once on `validate`, `plan` and `deploy` with
[`deprecation.site-path-renamed`](diagnostics.md#deprecationsite-path-renamed),
without changing the status or exit code.

Rename it in the file that the warning names. When the value is `true`, also
add `aio.role-assignment-control/v1` to the Site's `requiredFeatures`, or
validation refuses the Site with
[`content.site-feature-undeclared`](diagnostics.md#contentsite-feature-undeclared),
the second message above. So that content without the new name cannot skip
grants that the Site means to create, add the feature also when the new name
overrides a different value that another of the Site's files sets under the
old name, such as `false` in a Site whose parent template sets
`skipRoleAssignments: true`. Without it, validation refuses the Site with
the same code and the third message, which names the file that sets the old
name. With the feature, v1.0.0b7 refuses the Site, so keep the old name
while any pipeline that reads the Site directory still uses v1.0.0b7. A
v1.0.0b7 run that selects Sites by label with `-l` reads every Site there, including
Sites it does not deploy.

Manifest and step parameter files keep working under either name, so a
shared default in a manifest parameter file still yields to a Site's value,
and a step parameter file still overrides the Site, whichever name each one
uses. That includes a name that a manifest parameter file computes from the
Site. A step parameter file that computes the name while another source sets
the parameter stops with `resolve to the same name`, under either name, as
for any other parameter, or, when two keys that still compete after the merge
compute it from the same expression, with a message that names that expression
once. Each parameter file that sets `skipRoleAssignments`
warns once with
[`deprecation.parameter-path-renamed`](diagnostics.md#deprecationparameter-path-renamed).
Rename it in that file once every pipeline that reads the file uses content
with the new name. A parameter file needs no `requiredFeatures`. A Site file
or parameter file that sets both names, as written or once its templates
resolve for a Site, is refused with
[`content.site-path-conflict`](diagnostics.md#contentsite-path-conflict).
Site Ops does not carry a parameter name that a prior step's output supplies,
so if both names reach the template with different values, as from a
deployment outside Site Ops or from such an output, the deployment fails with
the last message. Keep one name.

### Templated parameter names

```text
sites/plant-a.yaml names the parameter '{{ site.labels.roleSkip }}' with a template, under parameters, where the content declares settings that validation checks before deployment. Write the name without a template, so validation can see which setting the Site sets.
```

So that every role skip gets the checks that protect it, validation refuses
a Site file that names a parameter with a template at the top level of
`parameters`, with
[`content.site-path-templated`](diagnostics.md#contentsite-path-templated).
This applies to every file of a Site: Site and parent template files,
`sites.local` overlays, including pipeline Site overrides, extra Site
directories and `--site-file`. Validation reads names as written, and such a
name can resolve to a role skip at deployment. As
`skipAllRoleAssignments: true`, it would skip the
`aio.role-assignment-control/v1` check. As `skipRoleAssignments`, it would
skip the rename warning and the checks that keep the old and new names from
disagreeing, though the AIO templates still apply it. Write the name without
a template. A template in a nested name, as in
[templates in a parameter name](site-configuration.md#templates-in-a-parameter-name),
still works.

### Schema registry role

`aio-install` now gives the AIO extension a narrower role on the schema
registry, Azure Device Registry Administrator
(`12675fd7-7f59-493f-9201-f7944860a2f1`), instead of Contributor. If a
condition limits the roles your deployment identity can assign, allow this
role, as [Assign Azure roles](ci-cd-setup.md#assign-azure-roles) shows.

To manage the role yourself, set
`parameters.skipAioSchemaRegistryRoleAssignments: true` on the Site and add
`aio.role-assignment-control/v1` to its `requiredFeatures`, or pass
`--input skipAioSchemaRegistryRoleAssignments=true`, which adds the feature.
Without the feature, validation refuses the Site with
[`content.site-feature-undeclared`](diagnostics.md#contentsite-feature-undeclared).
When `aio-install` fails with `RoleAssignmentExists`, the principal already
holds a role that a step writes, under another assignment.
[RoleAssignmentExists](troubleshooting.md#roleassignmentexists) names the
setting for each step.

An existing instance keeps Contributor. To replace it with the narrower
role, see the
[`aio-install` guide](../workspaces/iot-operations/manifests/aio-install/README.md#schema-registry-role).

### Broker redundancy

```text
The default broker runs with a backend redundancy factor of 1, and Azure IoT Operations does not support broker upgrades for a single replica. The default broker cannot change after deployment, so uninstall Azure IoT Operations, then install the target AIO release with a backend redundancy factor of 2 or more.
```

Every default broker that `aio-install` creates now has a backend redundancy
factor of 2 or more, which Azure IoT Operations needs to upgrade a broker.
`aio-install` accepts
`parameters.brokerConfig.backendRedundancyFactor` from 2 to 5. A Site that
sets 1 fails at the `aio-instance` step. Set 2 or more, or remove the setting
to use the default of 2.

`aio-upgrade` stops with the message above before a version change on an
instance whose default broker uses 1. A settled rerun at the installed AIO
version and train, with no other pending version request, passes. To
upgrade such an instance, uninstall Azure IoT Operations from the cluster,
then run `aio-install` for the target AIO release with 2 or more.
See [the default broker](https://learn.microsoft.com/azure/iot-operations/manage-mqtt-broker/overview-broker#default-broker-resource).

### Upgrade path check

```text
Microsoft's supported upgrade list for AIO release 2609 (1.4.112) does not include AIO 1.1.69. Upgrade to AIO release 2606 first.
```

`aio-upgrade` now checks the upgrade path against Microsoft's supported
upgrade list before it changes anything. It stops when the target AIO release
does not list the installed AIO version as a supported upgrade, or when the
change is a downgrade or a switch between preview and GA. Upgrade to
the AIO release that the message names, then to your target. A downgrade or a
switch needs an uninstall and a new installation. See
[choose a supported upgrade path](../workspaces/iot-operations/manifests/aio-upgrade/README.md#choose-a-supported-upgrade-path).

### Secret Sync prerequisites

```text
Secret Sync needs the OIDC issuer on the Arc cluster, and oidcIssuerProfile.enabled is not true. Enable the OIDC issuer and workload identity on the cluster, and configure its API server to issue tokens with that issuer, then run Secret Sync again. See https://learn.microsoft.com/azure/iot-operations/secure-iot-ops/howto-enable-secure-settings.
```

Secret Sync, in `aio-install` or in the `secretsync` Manifest, now checks
that the Arc cluster has the OIDC issuer and workload identity it needs
before any Secret Sync write. It stops at `check-secretsync-prerequisites`
when either is not enabled, or when the issuer URL does not start with
`https://`. Enable both on the cluster:

```bash
az connectedk8s update --name <cluster> --resource-group <resource-group> --enable-oidc-issuer --enable-workload-identity
```

Then configure the cluster's API server to issue tokens with its issuer URL,
and run Secret Sync again. See
[Secret Sync troubleshooting](secret-sync.md#secret-sync-needs-the-oidc-issuer-or-workload-identity).

Because the check runs as its own step, a custom Manifest that includes the
Secret Sync partial and already has a step named
`check-secretsync-prerequisites` stops with `Duplicate step name`. Rename
your step.

### AIO releases 2512 and 2602

```text
AIO release 2602 is deprecated because AIO 1.2 is outside Microsoft's support window. Upgrade to AIO release 2609, the newest AIO release that upgrades from AIO 1.2.
```

A deploy that selects AIO release 2512 or 2602 now shows this warning, so you
can move those instances to a supported AIO release in good time. Both
releases still install and upgrade. With output redaction on, as in
pipelines, the warning shows
[`A deployment step reported a warning.`](diagnostics.md#warningstep-reported)
Upgrade those instances to AIO release 2609, then to a newer AIO release if
you want one. See
[deprecated AIO releases](aio-releases.md#deprecated-aio-releases).

### Warnings in JSON results

With `--output json`, `validate`, `plan` and `deploy` now add warnings to the
`diagnostics` array, so automation can read them from the result document. A
warning has `"severity": "warning"`, and in `validate` and `plan` results
`summary.diagnosticCount` counts it. For example, a Manifest that still uses
`siteSelector` adds `deprecation.manifest-site-selector`. Status and exit
codes do not change. If your automation fails on any diagnostic, check
`severity` instead. See [read warnings](run-output.md#read-warnings).

### Other changes in v1.0.0b8

These need action only in uncommon cases.

- `Run the installer as your own user, without sudo.`: the Linux bootstrap
  now refuses to run as root through `sudo`, which would install Site Ops for
  root with your settings. Run it as your own user. A root shell
  without `sudo`, as in a container, still installs for root. See
  [before you start](install-siteops.md#before-you-start).
- `Run siteops-bootstrap.sh with bash, not source.` or
  `not by dot-sourcing it or through Invoke-Expression.`: each bootstrap now
  refuses to run in the scope of the shell or PowerShell session you start it
  from, where it would change that session. The Bash script refuses to be
  sourced, and the PowerShell script refuses dot-sourcing and
  `Invoke-Expression`. Run it as the installation commands show, with `bash`
  or `powershell.exe -File`.
- `A positional parameter cannot be found that accepts argument`: the
  PowerShell bootstrap now takes each option only by its name, so a leftover
  value is never taken by another option. It refuses a value without an
  option, including the value of a switch written as `-Yes:false` under
  `powershell.exe -File`, and an option it does not declare. Name each option
  as the installation commands do, and leave out `-Yes` to be asked for
  consent.
- Each `curl` call in the bootstraps now starts with `-q`, so a personal curl
  configuration file such as `.curlrc` cannot change it. If your proxy or
  certificate settings are only in `.curlrc`, set them in the environment,
  such as `HTTPS_PROXY`, or in the system. See
  [bootstrap from HTTPS](install-siteops.md#bootstrap-from-https).
- `Warning: new terminals run`: the PowerShell bootstrap now adds uv's
  command directory to your user PATH, so new terminals find `siteops`, and
  warns when another `siteops` would run first. Add `-NoModifyPath` to keep
  your saved PATH. See
  [install Site Ops](install-siteops.md#common-problems).
- `CPython 3.14.7 could not be downloaded.`: existing installations keep
  their runtime, and new installations use CPython 3.14.7. Follow the remedy
  in the message.
- `Cache paths need trusted ownership and access controls.`: on Windows,
  Site Ops now makes you the owner of each cache, project and approved source
  file it creates, so files that an elevated terminal creates stay usable. In
  an elevated terminal, earlier releases left the Administrators group as the
  owner, so the cache refused its own files and `siteops source remove`
  refused the source. Delete a cache that such a run left,
  `%LOCALAPPDATA%\siteops\cache` by default, and repeat the command. To
  remove such a source, delete its directory under
  `%LOCALAPPDATA%\siteops\sources`. To keep such a source, delete its
  directory and repeat `siteops source enroll`. To pin such a project again,
  delete its `.siteops` directory and repeat `siteops project pin`.
- You can now turn off the usage data that Site Ops adds to the user agent
  of its Azure requests: set `SITEOPS_TELEMETRY_OPTOUT` to `1`. That data now
  also says whether a CI system runs Site Ops and which official Manifest you
  selected, and carries nothing from your content. See
  [usage data](install-siteops.md#usage-data).
- `The trusted-root snapshot must be JSON Lines of Sigstore trusted roots.`:
  a trusted-root file in another format now stops at enrollment. The global
  `--trusted-root` option before `source enroll` accepts only JSON Lines of
  Sigstore trusted roots, as `gh attestation trusted-root` prints them. Site
  Ops still checks the signing material each time it verifies content. See
  [use a custom policy](projects.md#use-a-custom-policy).
- `This read did not start. It needs Azure CLI's TLS certificate verification`:
  resource reads no longer run with Azure CLI's TLS certificate verification
  turned off, so the Site values they derive never come from a connection
  whose certificate went unchecked. `inputs --read-resources`, and `plan`
  or `deploy` with a resource ID answer, stop before the read while
  `AZURE_CLI_DISABLE_CONNECTION_VERIFICATION` has a nonempty value, including
  `0` and `false`. Unset it. Behind a proxy that inspects TLS, set
  `REQUESTS_CA_BUNDLE` to a CA bundle that also holds the proxy's certificate,
  as
  [Work behind a proxy](https://learn.microsoft.com/cli/azure/use-azure-cli-successfully-troubleshooting#work-behind-a-proxy)
  describes. The code is
  [`inputs.resource.tls-verification-disabled`](diagnostics.md#inputsresourcetls-verification-disabled).
- `This read did not start. It needs the active Azure CLI cloud's Resource Manager endpoint`:
  a read that Azure CLI refuses to send to a Resource Manager endpoint
  without HTTPS now names the cloud setting that stopped it, and how to fix
  it. `inputs --read-resources`, and `plan` or `deploy` with a resource ID
  answer, report `inputs.resource.invalid-endpoint` in place of
  `inputs.resource.failed` when `endpoints.resourceManager` in
  `az cloud show` is a plain HTTP address. Run `az cloud set --name <cloud>`
  to select a cloud that has an HTTPS endpoint, or
  `az cloud update --endpoint-resource-manager <address>` to correct it. If
  your automation matches `inputs.resource.failed`, match this code too. See
  [invalid endpoints](diagnostics.md#inputsresourceinvalid-endpoint).
- `inputs.resource.throttled` and `inputs.resource.server-error`: a read that
  Azure throttles or fails with a server error has its own code, so output and
  CI logs say to wait or to run the command again later.
  `inputs --read-resources`, and `plan` or `deploy` with a resource ID answer,
  report these codes in place of `inputs.resource.failed`. If your automation
  matches `inputs.resource.failed`, match these too. See
  [throttled reads](diagnostics.md#inputsresourcethrottled).
- `found a duplicate key '='`: YAML reads a bare `=` key and a quoted `"="`
  key as the same key, so Site Ops now refuses a file with both rather than
  keep one of them silently. Keep one.
- `is not a valid property path`: `forEach`, `when`, parameter file paths
  and `{{ site.properties }}` and `{{ site.parameters }}` references now read
  one path grammar, so a path reads the same way in each of them. It allows at
  most one decimal index after a name, such as `waves[1]`. Related errors
  include `indexes a name that contains '-'`,
  `which earlier releases read instead`, `is not a valid reference` and
  `A parameter file path cannot read`. See
  [Manifest parameters](manifest-reference.md#manifest-parameters).
- `Parameter file '<path>' cannot be read:`: Site Ops now bounds the work
  that one parameter file can cause, so it refuses a file that refers to
  itself, nests deeper than 100 levels or holds more than 1,000,000 values.
- `holds more than 100,000 values`, `nests more than 100 levels deep` or
  `contains itself`: Site Ops now reads each Site file in bounded memory and
  time as it loads, and the Site that its files merge into, so a Site file
  that holds more than 100,000 values, counting each use of a YAML alias,
  nests more than 100 levels deep, or holds a value that contains itself,
  fails to load with
  [`content.site-too-large`](diagnostics.md#contentsite-too-large), as does
  every Site that inherits it and a Site whose parents and overlays merge
  past either limit. Like any Site file that fails to load, it
  stops a command that selects Sites by label with `-l`, even when the Site is not
  selected. Write repeated values with fewer YAML aliases, nest values in
  fewer levels, and remove any alias that refers back to the value that
  holds it.
- `is larger than 4 MiB`: so that one oversized file cannot use up memory, Site
  Ops now reads at most 4 MiB of each YAML file that it parses, and refuses a
  larger file before parsing it. This covers configured Sites, SiteTemplates
  and overlays, YAML parameter files, Manifests and their includes, and
  parameter composition contracts, with
  [`content.yaml-too-large`](diagnostics.md#contentyaml-too-large) naming the
  file. Split Site values into a SiteTemplate and overlays, parameter values
  into several files, steps into included Manifests, and a composition contract
  into several that `parameterCompositions` lists. `--site-file`, input
  contracts and answer files keep their 128 KiB limit.
- `nests more than 100 levels deep as written` or `nests deeper than 100 levels
  as written`: so that a deeply nested file gets a clear message, Site Ops now
  counts how deep each YAML file nests as written, before it builds any value,
  and refuses more than 100 levels with
  [`content.yaml-too-deep`](diagnostics.md#contentyaml-too-deep). Manifests,
  includes and parameter composition contracts, which earlier releases read at
  any depth until a Python traceback stopped them near 490 levels, now have
  this limit. For configured Sites, SiteTemplates, overlays and YAML parameter
  files, the count also includes a mapping written inline under a merge key
  `<<`, which the merge then removes, so a file within the limit of 100 levels
  once read can be refused. Move such a mapping to an anchor at a shallower
  level and merge it through an alias, or write the value with fewer levels.
- `repeats YAML aliases more than Site Ops reads`: so that a small file cannot
  expand into millions of values, Site Ops now refuses a YAML file in which
  aliases supply almost all of the values, by the rule of Go's yaml.v3: once
  more than 100 values come from aliases and more than 1,000 are read in all,
  aliases may supply at most 99 percent of them, a share that falls to 10
  percent at 4,000,000 values, and refuses the rest with
  [`content.yaml-too-many-aliases`](diagnostics.md#contentyaml-too-many-aliases).
  A merge key `<<` counts when it merges an alias. `--site-file`, input
  contracts and answer files keep their smaller limits instead of this rule.
  Write repeated values out, or reuse fewer aliases.
- `so the package would omit this Manifest`: so that you find a Manifest that
  no command can read before your consumers do, building a package now refuses
  a `.yaml` or `.yml` file that says `kind: Manifest` and that one of the limits
  above stops. Bring it within the limits. Other files past a limit are packaged
  as before.
- `which no Site file can hold` or `A Site passed from Python is of type`:
  this concerns only Python code that builds a Site and passes it to Site Ops.
  Validation, planning and deployment now take a `siteops.models.Site` that
  holds the plain types that reading a Site file gives, and refuse any other
  type, a subclass such as `OrderedDict` or a string enum included, with
  [`content.invalid-type`](diagnostics.md#contentinvalid-type). Pass plain
  values, and check that each gives the text you deployed before. For example,
  an enum member's `str()` and its `value` can differ. In place of a subclass
  of `Site`, pass a `Site` that holds the same values.
- `which a template writes into text` or `which a condition compares as text`:
  so that text built from a Site, such as a resource name, stays the same from
  one run to the next, Site Ops now refuses a YAML set (`!!set`), or a value
  that holds one, inside other text or in a `when` comparison, with
  [`content.site-set-in-text`](diagnostics.md#contentsite-set-in-text). Write
  the setting as a list, or as the exact text, which also keeps a name that an
  earlier deployment used.
- `holds an integer with more than 4,300 digits`: so that Site Ops calls a
  plan ready only when it can send the deployment, planning now refuses an
  integer too long for Python to write in decimal where a deployment receives
  it or text includes it, with
  [`content.value-not-deployable`](diagnostics.md#contentvalue-not-deployable).
  Write it as a string.
- `holds a number that is not finite`: planning now refuses `.nan`, `.inf` and
  `-.inf` where a deployment receives them, with the same code, since JSON has
  no such number. Write a finite number or a string.
- `Site file <file> must contain a mapping`: so that a mistyped overlay is not
  silently ignored, a configured Site's file or overlay now holds settings or
  nothing, which is an empty file, `null` or `[]`. Earlier releases also read
  `false`, `0` and any other empty value as nothing. Empty the file, or write
  the settings it should hold. A file passed with `--site-file` still holds a
  complete Site.
- `SITEOPS_ARC_PROXY_WAIT must be a whole number of seconds from 1 to 999999999.`:
  a value that `deploy` cannot use now stops the run before any change.
  This, `SITEOPS_ARC_PROXY_MAX_PORT_RETRIES` and
  `SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS` take a whole number from 1 to
  999999999, and `deploy` checks the ones it needs before it submits
  anything. For the old meaning of zero or less in
  `SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS`, use `1`.
- `BadIdentityTokenRejected`: the simulators in the OPC UA solution and
  resource set composition samples now run OPC PLC 2.15.14, which has no built
  in user accounts, so no client can sign in with a published default
  password. The samples connect anonymously and need no action. If your own
  client signs in as `user1` or `sysadmin`, set an account in your copy of the
  simulator manifest, with the arguments `--du` and `--dc` for a user or
  `--au` and `--ac` for an administrator, and take the password from a
  Kubernetes Secret. If the OPC UA solution sample's
  telemetry never arrived in an earlier installation, its trust Job may have
  finished with empty certificates. The Job now waits for them, but a finished
  Job does not run again. Deploy the v1.0.0b8 sample first, which updates the
  script that the Job runs. Then run
  `kubectl delete job opcplc-000000-execute-mutual-trust -n azure-iot-operations`
  on the same Site's cluster and deploy the sample again. In the other order, the new Job can start with
  the old script.
- `update-extensions would apply AIO`: every AIO version change that
  `aio-upgrade` makes now passes its upgrade path check, so custom content
  that sets `aioVersion` or
  `aioTrain` on the `update-extensions` step of `aio-upgrade` must set it on
  the Site or on `check-upgrade-path` instead.
- `aio-upgrade` now reads the default broker to check its redundancy, and
  checks that the custom location, host cluster and AIO extension it reads
  belong to the instance. The deployment identity needs
  `Microsoft.IoTOperations/instances/brokers/read`, which Contributor
  includes. See the
  [upgrade operation](../workspaces/iot-operations/manifests/aio-upgrade/README.md#choose-a-supported-upgrade-path).
- `which its release declaration does not list`: the release build now
  checks the features that each package needs before it compiles any
  template, so a package matches its release declaration. If you build
  workspace packages from a release declaration, add each feature that the
  message names to that workspace's `compatibility.requiredFeatures`. See
  [build workspaces declared by a release](workspace-packages.md#build-workspaces-declared-by-a-release).
- `The artifact proof names a runner class that the approved source does not allow.`:
  a rejected package proof now names the check that failed. The code stays
  `artifact.invalid`. A failed `browse --output json` for a pinned project
  reports the pinned package as its `source`.
- `Missing required input`: the message now shows how to supply the value,
  such as its `--input` form. The code stays `inputs.invalid`.
- `contains an unresolved or unsupported template`: a template error now
  leaves out the value, which can be sensitive, and names its location and
  the supported syntax instead. Match the diagnostic code rather than the
  text.
- With output redaction on, as in pipelines, two warnings now show less of
  your content. The repeated Site warning reads
  `A Manifest names the same Site more than once. Deploying it once.`, and
  cleanup warnings name only the leftover's own name. See
  [`warning.cleanup-incomplete`](diagnostics.md#warningcleanup-incomplete).
- Automation can now read more failures as JSON: with `--output json`,
  `validate`, `plan` and `deploy` write their result document when an error
  with a code in the [diagnostic index](diagnostics.md) stops them before
  anything is submitted. A usage error, such as an unknown or refused option,
  still writes no document. A `plan --describe` failure document records
  `"intent": "describe"`. Check the exit code first, then read `status` when
  a document is present.
- `may have reached Azure, and Azure could not confirm whether it exists`:
  Site Ops now checks Azure before it submits a deployment again. After a
  submission fails with a transient error, it looks for the deployment by
  name, and submits again only when Azure keeps reporting it missing for two
  minutes. A submission that times out is followed by name and not submitted
  again. When Azure cannot confirm the deployment, Site Ops reports the
  outcome as unknown. Inspect the deployment in Azure before you deploy
  again.
- Runs that start in the same second are now unlikely to share an Azure
  deployment name: each name ends with eight characters of the run's ID after
  its UTC start time, such as
  `aio-install-munich-aio-instance-20261204120000-0a1b2c3d`. To find the
  deployments of one run, read each operation's `deploymentName` in
  `--output json --projection local-private`. A name starts with its
  `<manifest>-<Site>-<step>` prefix only when that prefix has 40 characters or
  fewer. A longer prefix is cut to 29 characters and followed by a 10
  character SHA-256 suffix.
  As in v1.0.0b7, each run adds its deployments to the deployment history.
  Azure deletes the oldest ones as the history nears its limit of 800, if the
  deployment identity can delete deployments and no `CanNotDelete` lock
  blocks it. If a deployment fails with `DeploymentQuotaExceeded`, see
  [deployment history deletions](https://learn.microsoft.com/azure/azure-resource-manager/templates/deployment-history-deletions).
- `because it wrote more than 64 MiB to`: Site Ops now keeps at most 64 MiB
  from each output stream of an Azure CLI call that submits or follows a
  deployment, polls a wait condition or compiles a template, and stops a
  call that writes more.
  Azure may have received a deployment that stopped this way, so inspect it
  in Azure before you deploy again.
- On Linux and macOS, when a CI runner, a supervisor or a closed terminal
  sends SIGTERM or SIGHUP and Site Ops handles it, Site Ops now asks the
  operating system to end the Azure CLI calls it supervises, including calls
  on other Sites. It waits briefly, then exits with `143` or `129` and writes
  no result, even when it could not confirm that every call ended. Azure work
  already accepted continues, so inspect the Sites in Azure before you retry.
  A signal that Site Ops starts with ignored, as under `nohup`, stays
  ignored, so the run continues. A parent process that read the signal from
  the exit status, such as a Python `returncode` of `-15`, now sees the exit
  code instead. See [interrupt a run](run-output.md#interrupt-a-run).
- An object inside a step output that has its own `type` and `value` keys
  now resolves as written: a reference such as
  `{{ steps.<step>.outputs.<output> }}` unwraps the ARM output envelope once,
  on the named output. Add `.value` where custom content relied on the second
  unwrap.
- `Workspace pin not found. Create one with`: `siteops project show` without
  a pin now suggests the command that creates one,
  `siteops --approved-source NAME project pin DIRECTORY --release RELEASE`.
  Its code stays `project.pin-missing`.
- `A field that a newer Site Ops engine added needs that engine.`: a Site that
  `content.unknown-field` refuses now gets this guidance first, as a Manifest
  already did, followed by
  `Otherwise, put operator metadata in labels or properties.` The code stays
  `content.unknown-field`. Match the code rather than the text.
- `Warning (<N> Sites):`: a plain `plan`, and the plan that `deploy` asks you to
  confirm, now list the warnings logged while the plan is prepared under
  `Diagnostics:`, rather than on stderr. A warning that several Sites share
  is shown once, with the number of Sites. With `--output json` or output
  redaction on, the warnings stay on stderr, and the JSON result counts each
  Site.
- `applies only when`: so that a typed answer never reads as applied when
  the input that controls it turns it off, an answer to a conditional input
  while that input has another value is refused with
  `Input '<name>' applies only when '<controller>' is <value>. Remove it, or set '<controller>' to <value>.`,
  where v1.0.0b7 printed
  `Input '<name>' was supplied while its condition is inactive.` Redacted
  output leaves out a value that is text. The diagnostic code does not change,
  so match the code rather than the text.
- `Did you mean one of:`, or a suggestion that is gone: Site Ops now
  suggests a name only when the typed one reads as a typing error in it, so
  that a suggestion is less likely to name another setting, input,
  Manifest, feature version, field or identity. That is a different case, a
  trailing `s` after two letters on a declared name of 3 characters or
  more, or typing errors in letters that keep every word. The edits keep
  every number and punctuation mark and never edit a version that the
  declared name holds, such as `v2`. A letter that the typed name attaches
  to a number is edited like any other, so `registerV7` can suggest
  `registerx7`. A name that leaves out, adds or rewords a word, such as
  `skipVaultRoleAssignments` or `aio-uninstall`, gets no suggestion, and so
  does one that makes two edits together at the start or end of a word
  other than a swap, such as `aio-install` for `aio-uninstall` or
  `widget-preactivate` for `widget-deactivate`.
  A suggestion is only a hint and never selects anything. This
  covers typed inputs,
  [`warning.site-path-near-miss`](diagnostics.md#warningsite-path-near-miss),
  Manifest names, `requiredFeatures`, Manifest and Site fields, and
  composition identities. Typed inputs and the warning name two to four
  equally close names, and the others name one or none. A typed input that
  Site Ops fills from another input's resource, such as `cluster` for
  `secretsync`, is no longer suggested, even for the old name of a renamed
  setting, since it cannot be supplied. Without a suggestion, use the full
  name: the `siteops inputs` command that the message names lists the inputs
  and what each one does, and `siteops browse` lists the Manifests.

## To v1.0.0b7

These are the changes from v1.0.0b6 that can need action. Do the rows that
match how you use Scale Kit. New features are in the
[v1.0.0b7 release notes](https://github.com/Azure/digital-ops-scale-kit/releases/tag/v1.0.0b7).

| If you... | Do this |
|---|---|
| Use Site Ops in any way | Install the v1.0.0b7 engine, and take Azure Pipelines templates and helper scripts from the same release. See [the v1.0.0b7 engine](#install-the-v100b7-engine). |
| Run `plan` or `deploy` | Use Azure CLI 2.70.0 or newer, and install the tools your steps use. See [Azure CLI and local tools](#azure-cli-and-local-tools). |
| Run `deploy` from a script or pipeline | Add `--yes`. See [deployment confirmation](#deployment-confirmation). |
| Use `deploy --dry-run`, `validate --plan` or `sites --render`, or run `sites` in a pipeline | Use `plan`, `plan --describe` or `sites <name> --output yaml` on your own machine. See [removed options](#removed-options). |
| Read plain `deploy` output in a script | Capture stderr as well as stdout, or use `--output json`. See [plain output](#plain-output). |
| Name a shipped Manifest, partial or dataflow set by its path | Use its new path. See [workspace content paths](#workspace-content-paths). |
| Rely on the default AIO release in `sites/base-site.yaml` | Expect AIO release 2609, or pin the AIO release you want. See [default AIO release 2609](#default-aio-release-2609). |
| Select dataflow sets, or attach dataflow files to a Manifest | Write a list, and name the collections. See [resource sets](#resource-sets). |
| Write Sites, Manifests or parameter files | Run `plan`, and fix what it reports. See [preparation checks](#preparation-checks). |
| Queue `.pipelines/deploy.yaml` in Azure Pipelines | Select a release, and move your connection names into its Environment settings block. See [the deploy pipeline](#azure-pipelines-deploy-pipeline). |
| Use the Azure Pipelines templates in your own pipeline | Pin them to the release tag, and set `templateRepository`. See [your own pipeline](#azure-pipelines-templates-in-your-own-pipeline). |
| Call the reusable GitHub Actions workflow | Pass the selector as the `SITE_SELECTOR` secret. See [GitHub Actions workflow](#github-actions-workflow). |

Less common changes, including message text, are in
[other changes in v1.0.0b7](#other-changes-in-v100b7).

### Install the v1.0.0b7 engine

```text
ModuleNotFoundError: No module named 'packaging'
```

The v1.0.0b7 engine also depends on `packaging`. After you update a clone
that you installed with `pip install -e .`, run `pip install -e .` again, or
the engine can stop with the message above. You can instead install the
[release wheel](install-siteops.md#install-the-release-wheel) or use the
[verified bootstrap](install-siteops.md#bootstrap-from-https), with the
commands in that release's notes. Deactivate or uninstall the pip
installation first.

Use the engine, the Azure Pipelines templates and their helper scripts from
one release. When the engine rejects a template's command as a usage error,
with exit code 2 and no result, the pipeline step stops with:

```text
Site Ops engine and template releases do not match. Use matching engine, setup, templates and helpers.
```

### Azure CLI and local tools

```text
Error: Azure CLI 2.69.0 was found. Azure CLI 2.70.0 or newer is required. Run `az upgrade`, then retry.
```

Before anything is submitted, `plan` and `deploy` now check the local tools
that the selected steps use. When a tool is missing or too old, the plan
cannot run and `deploy` submits nothing. A missing tool reports
`A required local tool is unavailable`, with the step and the fix.

| Steps | Install |
|---|---|
| Deployment and wait steps | Azure CLI 2.70.0 or newer. Run `az upgrade`. |
| Bicep template steps | Azure CLI with Bicep. Run `az bicep install`. |
| kubectl steps | Azure CLI, kubectl and the connectedk8s extension. Run `az extension add --name connectedk8s`. |

`validate` and `plan --describe` run without these tools. See
[Azure CLI errors](troubleshooting.md#azure-cli-errors).

### Deployment confirmation

```text
siteops: error: Noninteractive deployment requires --yes. Use `plan` to inspect without deploying.
```

`deploy` now shows the plan and asks `Deploy this plan? [y/N]` before it
submits anything. Any answer other than `y` or `yes` cancels with exit code
130. Without `--yes`, it stops with the message above and exit code 2 when
no one can answer: with no interactive terminal, with `--output json` or
output redaction, or when `CI`, `GITHUB_ACTIONS` or `TF_BUILD` is set. Add
`--yes` to unattended deployments. It skips only the question, not
validation. The shipped GitHub Actions workflow and Azure Pipelines
templates already pass it.

### Removed options

```text
siteops: error: unrecognized arguments: --dry-run
```

These options were removed, not renamed:

| Old | New |
|---|---|
| `deploy <manifest> --dry-run` | `plan <manifest>` |
| `validate <manifest> --plan` | `plan <manifest> --describe` |
| `sites --render` | `sites <name> --output yaml`, or `sites --output json` for every Site |

`plan` prepares every value known before execution without deploying
anything, and `plan --describe` skips compiling templates. Both need target
Sites. `validate` without targets still checks a Manifest's structure.
`sites --output json` always writes an array.

While output redaction is on, `sites` stops with
`Site inspection output is private` and exit code 1. Redaction is on when
`SITEOPS_REDACT_OUTPUT` is true, or when it is unset and `GITHUB_ACTIONS` or
`TF_BUILD` is set, as in pipelines. Run `sites` on your own machine, and set
`SITEOPS_REDACT_OUTPUT=0` only for an authorized private destination.

### Plain output

`deploy` progress and its confirmation question now go to stderr, and the
final summary goes to stdout. Capture both streams to keep a full log.
Progress, summary and error text changed too, for example
`Deployment Summary` is now `Deployment summary`. Scripts should read
`--output json` and the exit code rather than text. See
[run output](run-output.md) and
[CI diagnostic output](ci-cd-setup.md#ci-diagnostic-output).

### Workspace content paths

```text
Manifest not found. Did you mean 'aio-install' (manifests/aio-install/manifest.yaml)? Run `siteops browse` to list manifests.
```

Each core Manifest now has its own directory, partials moved to `_partials`,
and dataflow sets moved to `resource-sets`. An old path stops with a message
such as the one above. Moving a file changes no Azure resources.

| v1.0.0b6 path | v1.0.0b7 path |
|---|---|
| `manifests/aio-install.yaml` | `manifests/aio-install/manifest.yaml` |
| `manifests/aio-upgrade.yaml` | `manifests/aio-upgrade/manifest.yaml` |
| `manifests/aio-resources.yaml` | `manifests/aio-resources/manifest.yaml` |
| `manifests/secretsync.yaml` | `manifests/secretsync/manifest.yaml` |
| `manifests/aksee-bootstrap.yaml` | `manifests/aksee-bootstrap/manifest.yaml` |
| `manifests/aksee-upgrade.yaml` | `manifests/aksee-upgrade/manifest.yaml` |
| `manifests/_<name>.yaml` | `manifests/_partials/_<name>.yaml` |
| `parameters/dataflows/<set>.yaml` | `resource-sets/dataflows/<set>.yaml` |

Update Manifest paths in commands and pipelines, and fixed parameter file
paths in your Manifests. Recompute each relative `include` path from the
file that includes it. Sample directories keep their paths. You can also
select a shipped Manifest by name, such as `plan aio-install`.

### Default AIO release 2609

`sites/base-site.yaml` now sets `aioRelease: "2609"`, where v1.0.0b6 set
`"2607"`. Sites that inherit it and do not set `properties.aioRelease`
themselves target AIO release 2609 on their next deploy. To keep AIO release
2607, the v1.0.0b6 default, pin it on the Site:

```yaml
properties:
  aioRelease: "2607"
```

Pin `properties.aioRelease: "2608"` to select that AIO release instead. To
move an existing instance to a newer AIO release, use the
[upgrade operation](../workspaces/iot-operations/manifests/aio-upgrade/README.md),
not installation again.

AIO releases 2608 and 2609 add the OPC UA connector template. Installation
and upgrade skip it when the `opcua` feature mode is `Disabled`, or when
`opcua` is absent and the legacy `connectors` mode is `Disabled`. See
[AIO releases](aio-releases.md).

### Resource sets

```text
Site 'munich-dev' sets properties.resourceSets.dataflows to the legacy scalar 'site-telemetry'. Replace it with the ordered list [site-telemetry].
```

A resource set selection is now an ordered list:

```yaml
# Before
properties:
  resourceSets:
    dataflows: site-telemetry

# After
properties:
  resourceSets:
    dataflows:
      - site-telemetry
```

Remove `none`. Omit the area for no selection, or write `[]` when a child
Site must clear a list it inherits. `parameters/dataflows/none.yaml` has no
replacement.

A dataflow file that a Manifest attaches directly must name its collections.
Otherwise planning stops with a message that the parameter source
contributes a governed collection without listing it in `collections`:

```yaml
parameters:
  - path: samples/my-sample/dataflows.yaml
    collections: [dataflowEndpoints, dataflowProfiles, dataflows]
```

A custom Manifest that built a dataflow path from
`{{ site.properties.resourceSets.dataflows }}` and tested `!= 'none'` can
include the shipped catalog partial instead, as
`manifests/aio-resources/manifest.yaml` does. From a Manifest at
`manifests/<name>/manifest.yaml`:

```yaml
steps:
  - include: ../_partials/_aio-resources.yaml
```

The partial also deploys the devices and assets that the Site selects. See
the [resource catalog](resource-catalog.md), and `parameterCompositions` in
the [Manifest reference](manifest-reference.md#manifest-parameters) for a
partial of your own.

### Preparation checks

`plan` and `deploy` now run the checks of `validate` before anything is
submitted, and stop where v1.0.0b6 `deploy` warned or left the problem to
Azure. Run `plan` before your first deployment, and fix what it reports:

| Message | What to do |
|---|---|
| `Manifest parameter file not found` or `Parameter file not found` | Add the file, or remove it from the Manifest. |
| `must contain a mapping` | Make the parameter file a YAML mapping, not a list or a single value. |
| `No Sites matched the specified criteria` | Check the selector. The command now exits with code 1, where v1.0.0b6 `deploy` printed `Nothing to deploy` and exited with 0. |
| `Manifest has no steps defined` | Add steps, or stop deploying the Manifest. |
| `missing required template parameter` | Give the parameter a value in a parameter file or on the Site. |
| `Kubectl file must stay within the workspace` | Move the file into the workspace. A local workspace can use an HTTPS URL instead. |

### Azure Pipelines deploy pipeline

```text
Site Ops setup: Select a tagged GitHub template repository, an explicit release and sourceCommit, or siteopsSource. An unpinned checkout is not an engine selection.
```

`.pipelines/deploy.yaml` now installs a released Site Ops engine on a Linux
agent, so it needs a release. Queue it from a release tag of a GitHub
repository, or set the `release` and `sourceCommit` run parameters. It no
longer offers `siteopsSource` when you queue a run.

The pipeline now reads each environment's service connection and variable
group from the Environment settings block under `variables`, not from the
`serviceConnections` and `secretGroups` parameters. Move your names into the
block, as [Environment settings](ci-cd-setup.md#environment-settings) shows,
and remove those parameters from scripts that queue the pipeline.

`dryRun` now runs `plan`, and deployment passes `--yes`.

### Azure Pipelines templates in your own pipeline

```text
The templates need their matching automation scripts. Set templateRepository to the repository resource that holds the templates, or copy the matching helpers.
Release installation requires the matching automation scripts. Select templateRepository or copy the matching helpers.
```

The templates now run helper scripts from the repository that holds them,
and install a released engine unless you name one. In a pipeline that uses
`.pipelines/templates/siteops-deploy.yaml` from another repository, make
these changes:

1. Point your repository resource `ref` at the release tag, such as
   `refs/tags/v1.0.0b7`.
2. Set `templateRepository` to that resource's alias. For a reference ending
   in `@scalekit`, pass `templateRepository: scalekit`.
3. Choose one engine route. Leave `siteopsSource` empty to install the
   release engine from the tagged GitHub repository on a Linux agent. Or set
   `release` and the full `sourceCommit`, adding `repository` for a fork. Or
   set `siteopsSource` to the same release as the `ref`, because a template
   older than its engine can report success for a command the engine
   rejected.
4. Pass workspace and Site file paths relative to the checkout, and
   Manifest paths relative to the workspace. Other paths, including `..`,
   drive paths and leading backslashes, stop with
   `Workspace, manifest and Site file paths must be relative to the checkout.`
5. Define `SITE_OVERRIDES`, empty when you use no overrides. Set each field
   through one path, so combine `parameters.brokerConfig` and
   `parameters.brokerConfig.memoryProfile` into one mapping. Invalid JSON
   stops with `Site overrides could not be masked. Check the JSON locally.`

If you copied the templates into your repository, replace the whole set and
its `scripts` helpers from one release, and select the engine as in step 3.
See [templates your pipeline uses](ci-cd-setup.md#templates-your-pipeline-uses).

### GitHub Actions workflow

`.github/workflows/_siteops-deploy.yaml` no longer accepts a `selector`
input. Pass the selector as the `SITE_SELECTOR` secret, as `deploy.yaml`
does. Its `dry-run` input now runs `plan`, deployment passes `--yes`, and
workspace and Manifest paths must be relative. An empty `siteops-source`
still installs the checkout.

### Other changes in v1.0.0b7

These need action only in uncommon cases.

- `argument -w/--workspace: may be supplied only once`,
  `unrecognized arguments: --sel` or `-w is a global option`: give an option
  that takes one value only once, spell option names in full, and put
  global options before the command. Options such as `-l` still repeat.
- `Manifest selection is ambiguous` or
  `Name lookup requires a complete inventory`: a Manifest argument without a
  directory is now looked up by name. Write `./install.yaml` to select a
  file.
- `Invalid 'when' condition syntax`: `when: ""` on a step or an include no
  longer means always. Omit `when:`, or set it to `null`.
- `does not resolve to` or
  `is provider-owned and cannot be written by a resource set`: each dataflow
  `endpointRef` and `profileRef` must name a selected endpoint or profile,
  AIO's `default`, or an `_siteops.external` assertion. Do not declare an
  endpoint or profile named `default`.
- `Windows batch launchers require arguments without percent signs, double quotes or control characters`
  or `The Windows batch command exceeds its supported length.`: rename a
  workspace or temporary path that holds these characters, or shorten the
  command.
- `.pipelines/integration-test.yaml` also reads the Environment settings
  block, so move your connection names into its block too. Its
  `environment` parameter accepts only `dev`, `staging` and `prod`.
- A bare `labels:`, `properties:` or `parameters:` in a child Site no longer
  clears what it inherits. Write an explicit value, such as
  `resourceSets.dataflows: []`.
- A parameter file path that a Site value selects must stay inside the
  workspace, with no `..`.
- Custom Manifests must stop reading `endpointNames`, `profileNames`,
  `dataflowNames`, `dataflowProfileRefs` and `apiVersion` from the
  `dataflow-resources` step.
- On AIO releases 2603 to 2606, installation and upgrade now set
  `connectors.values.securityPki.applicationUri`, and on 2605 and 2606 also
  `connectors.values.securityPki.subjectName`, to the values that 2607 and
  later use. Upgrade keeps a value already set. If an OPC UA server trusts
  other values, set them in `aioConfigurationOverrides`.
- When `<manifest>-<Site>-<step>` is longer than 49 characters, the Azure
  deployment name now keeps 38 characters and adds a 10 character SHA-256
  suffix, instead of 42 characters and a 6 character MD5 suffix. Update
  scripts that find these deployments by name. Resource names do not change.
- Deployments run Azure CLI with `--no-prompt`, so a template parameter
  without a value fails at once instead of waiting for input.
- Ctrl-C during `deploy` stops new operations and exits with code 130. Work
  that Azure accepted continues.
- Site Ops no longer writes to `<workspace>/.siteops/tmp`. Check what is
  left there, which can include sensitive values, before you delete it.
  `SITEOPS_TEMP_DIR` takes an absolute path for temporary files, which
  inherit its access controls on Windows.

## To v1.0.0b6

These are the changes from v1.0.0b5 that can need action. Site files,
Manifests and parameter files are checked more strictly. Run `sites` and
`validate` with the engine you install to find what to fix. New features
are in the
[v1.0.0b6 release notes](https://github.com/Azure/digital-ops-scale-kit/releases/tag/v1.0.0b6).

| If you... | Do this |
|---|---|
| Write YAML or JSON files that Site Ops reads | Remove repeated keys. See [duplicate keys](#duplicate-keys). |
| Write Site files | Fix each Site that `sites` reports. See [Site files](#site-files). |
| Write Manifests | Write list fields as lists of text, and fix each include `when:`. See [Manifest lists and conditions](#manifest-lists-and-conditions). |
| Use templates in parameter names or parameter file paths | Fix each template that does not resolve. See [parameter templates](#parameter-templates). |
| Pass `-l` terms without `=` | Write each term as `key=value`. See [selector terms](#selector-terms). |
| Target two Sites at subscription level in one subscription | Target one of them. See [one Site at subscription level](#one-site-at-subscription-level). |
| Use `parameters/inputs/sync-secrets.yaml` | Declare your secrets in your own copy of the sample's `secrets.yaml`. See [Secret Sync secrets](#secret-sync-secrets). |
| Put `-v` after a command | Put it before the command. See [verbose option](#verbose-option). |

### Duplicate keys

```text
found a duplicate key 'location'. YAML keeps the last one, so the first is discarded. Merge them or rename one.
```

Site Ops now rejects a key repeated in one mapping of a YAML file it reads,
such as a Site file, a Manifest or a parameter file, and names the line. A
JSON parameter file reports
`Duplicate key 'location' in a JSON parameter file` without a line. Merge
the entries, or rename one.

### Site files

Site files are checked after inheritance and overlays merge, and an error
ends with `Merged from:` and the files behind the Site. A Site that does not
load now stops `deploy` and `sites` with `site(s) could not be loaded`,
instead of leaving the Site out.

| Message contains | What to do |
|---|---|
| `has unknown top-level key(s)`, or unknown `metadata` or `spec` key(s) | Remove the key. Put operator metadata such as `owner` in `properties:`. |
| `has no value` | Give `subscription` or `location` a value, or remove the key to inherit it. |
| `must be a mapping` | Write `labels`, `properties` and `parameters` as mappings. |
| `must be text` | Quote the value, such as `release: "2607"` or `name: "2607"`. A label that is not text matches no selector. |
| `which is never read` | Move `inherits:` out of `spec`, to the top level of the file. |
| `mixes the two site shapes` | Use one shape in the file and across its `inherits` chain. |

Once you fix `inherits:` or the shape, a Site can gain values it did not
have. Review it with `sites <name> --render`, which v1.0.0b7 replaced with
`sites <name> --output yaml`, before you deploy.

### Manifest lists and conditions

```text
'sites' in 'manifests/custom.yaml' must be a list, got str.
```

Manifest `sites:`, `steps:` and `parameters:`, and step `parameters:` and
`files:`, must be lists. Add the `-` bullets. Entries in `sites:`,
`parameters:` and `files:` must be text, so quote a value YAML reads as a
number, such as `- "2607"`.

An include's `when:` that does not parse now stops loading with
`Invalid 'when' condition syntax on include of`, where it used to run the
included steps on every Site.

### Parameter templates

```text
Unresolved template(s) in parameter name(s) for step 'aio-instance' (site: munich-dev): {{ site.properties.zone }}
```

A parameter name with a template that does not resolve, or with a mistyped
delimiter such as `{ site.x }}` or `{{ site.x }`, now fails the step. Search
your parameter files for `{{` to the left of a colon. A templated parameter
name that resolves now reaches Azure resolved, which can change what
deploys. Two names that resolve to the same string stop with
`resolve to the same name`. Rename one.

A parameter file path that a Site value selects, such as
`parameters/aio-releases/{{ site.properties.aioRelease }}.yaml`, must name a
file that exists. Otherwise the step fails.

`deploy --dry-run` now fails on what the deployment would fail on, apart
from outputs of earlier steps. v1.0.0b7 replaced it with `plan`.

### Selector terms

```text
Selector term `munich-dev` is not in `key=value` form. Did you mean `name=munich-dev`?
```

Write each `-l` term as `key=value`, such as `-l name=munich-dev`.

### One Site at subscription level

```text
Subscription '<subscription-ID>' has multiple subscription-level sites: <site>, <site>. Only one subscription-level site per subscription is allowed.
```

When a Manifest has steps at subscription scope, `deploy` now stops if the
targeted Sites include two Sites at subscription level, without a resource
group, in one subscription. Target one of them.

### Secret Sync secrets

`parameters/inputs/sync-secrets.yaml` was split.
`samples/secretsync-sample/secrets.yaml` holds the secrets a Site declares,
and `samples/secretsync-sample/inputs.yaml` holds the step wiring. Copy
`secrets.yaml` into your own workspace, declare your secrets there, and
reference your copy. A Manifest that still names the old path reports
`Step parameter file not found` and runs that step without those values, and
`validate` reports `Parameter file not found`.

### Verbose option

```text
siteops: error: unrecognized arguments: -v
```

`-v` is now a global option that turns on debug logging. Put it before the
command. The output a trailing `-v` selected has its own option:

| v1.0.0b5 | v1.0.0b6 |
|---|---|
| `siteops validate m.yaml -v` | `siteops validate m.yaml --plan` |
| `siteops sites -v` | `siteops sites --show-sources` |

v1.0.0b7 replaced `validate --plan` with `plan --describe`.

## To v1.0.0b5

These are the changes from v1.0.0b4 that can need action. New features are
in the
[v1.0.0b5 release notes](https://github.com/Azure/digital-ops-scale-kit/releases/tag/v1.0.0b5).

| If you... | Do this |
|---|---|
| Rely on the default AIO release in `sites/base-site.yaml` | Expect AIO release 2607, or pin the AIO release you want. See [default AIO release 2607](#default-aio-release-2607). |

### Default AIO release 2607

`sites/base-site.yaml` now sets `aioRelease: "2607"`, where v1.0.0b4 set
`"2605"`. Sites that inherit it target AIO release 2607 on their next
deploy. To keep AIO release 2605, pin it on the Site:

```yaml
properties:
  aioRelease: "2605"
```

To move an existing instance to a newer AIO release, use
`manifests/aio-upgrade.yaml`, not installation again.

## To v1.0.0b4

These are the changes from v1.0.0b3 that can need action. Follow this
section rather than the migration notes in the
[v1.0.0b4 release notes](https://github.com/Azure/digital-ops-scale-kit/releases/tag/v1.0.0b4),
which hold the new features.

| If you... | Do this |
|---|---|
| Set `includeGlobalSite` or `includeEdgeSite` | Rename them, and set `enableEdgeSite: true` where the `edge-site` step should still run. See [deployment options](#deployment-options). |
| Set `includeSolution` or `includeOpcPlcSimulator` | Deploy the OPC UA sample instead. See [OPC UA solution](#opc-ua-solution). |
| Install AIO with `aio-install` | Expect AIO release 2605, or pin the AIO release your instances run. See [default AIO release 2605](#default-aio-release-2605). |
| Use `siteSelector:` in a Manifest | Rename it to `selector:`. See [Manifest selector](#manifest-selector). |
| Repeat a key other than `name` in a selector | Use each key once. See [selectors](#selectors). |
| Use the Azure Pipelines templates or the deploy workflows | Define `SITE_OVERRIDES`, pass Manifest paths, and validate on your own machine. See [pipelines and workflows](#pipelines-and-workflows). |
| Write Sites, overlays or Manifests | Fix what `validate` reports. See [Sites and Manifests](#sites-and-manifests). |
| Name shared files by path | Use their new paths. See [content paths](#content-paths). |
| Use the Secret Sync template in your own Manifest | Pass a `secrets` array. See [Secret Sync template](#secret-sync-template). |

### Deployment options

Rename `deployOptions.includeGlobalSite` and `includeEdgeSite` to
`enableGlobalSite` and `enableEdgeSite`. The old names have no aliases and
no longer affect a deployment. `sites/base-site.yaml` also changed the
`edge-site` step's default from `includeEdgeSite: true` to
`enableEdgeSite: false`. Set `enableEdgeSite: true` on Sites that should keep
deploying it.

### OPC UA solution

`aio-install` no longer deploys the OPC UA solution or the OPC PLC
simulator, and `deployOptions.includeSolution` and `includeOpcPlcSimulator`
no longer do anything. Remove them from your Sites. To deploy the solution
and simulator on an existing instance, deploy
`samples/opc-ua-solution/manifest.yaml`. To install AIO with them, deploy
`samples/aio-with-opc-ua/manifest.yaml`.

### Default AIO release 2605

In v1.0.0b3, `aio-install` installed AIO release 2602. Each Site now selects
an AIO release with `properties.aioRelease`, and `sites/base-site.yaml`
sets `"2605"`. To keep an instance on 2602, pin it on its Site:

```yaml
properties:
  aioRelease: "2602"
```

To move an existing instance to a newer AIO release, use
`manifests/aio-upgrade.yaml`, not installation again.

### Manifest selector

```text
manifests/custom.yaml uses deprecated `siteSelector:`. Rename to `selector:`.
```

The Manifest key `siteSelector:` is now `selector:`. `siteSelector:` alone
still works and logs the warning above. A Manifest with both stops with
`declares both`. Rename it to `selector:`.

### Selectors

Only `name` can repeat in a selector, and its values match any of them.
Repeating another key, such as `-l country=a -l country=b`, fails with
`may only appear once`. An empty key or value also fails.

### Pipelines and workflows

Define `SITE_OVERRIDES` in Azure Pipelines, empty when you do not use
overrides. Invalid JSON, including the literal `$(SITE_OVERRIDES)` of an
undefined variable, fails the override step.

The `manifest` input of `.pipelines/deploy.yaml` and
`.github/workflows/deploy.yaml` is now a path relative to the workspace,
such as `manifests/aio-install.yaml` for `aio-install`, and
`samples/opc-ua-solution/manifest.yaml` for `opc-ua-solution`.

Through v1.0.0b6, the `Validate and show target sites` step of
`.pipelines/templates/siteops-deploy.yaml` can succeed when validation
fails, and `Setup site overrides` can succeed without writing overrides when
its script fails. Deploy then runs. Run `validate` on your own machine before
you deploy, rather than trusting those steps. From v1.0.0b7, both steps fail
when their command fails.

### Sites and Manifests

- A parent declared `kind: Site` fails with `Cannot inherit from kind 'Site'`.
  Move shared settings into a `kind: SiteTemplate` file.
- An overlay that changes `name` fails with `cannot rename the site`. Use
  `inherits:` or rename the base file.
- Manifest `sites` entries use the relative form, such as
  `regions/eu/munich`, without a leading `./`.
- A Manifest key at the top level, or under `metadata` or `spec`, that Site
  Ops does not read fails with `has unknown` and the key.

### Content paths

Update references to the moved shared files under `workspaces/iot-operations`:

| v1.0.0b3 | v1.0.0b4 |
|---|---|
| `parameters/common.yaml` | `parameters/common/common.yaml` |
| `parameters/chaining.yaml` | `parameters/inputs/aio-instance.yaml` |
| `parameters/post-instance.yaml` | `parameters/outputs/aio-instance.yaml` |
| `parameters/secretsync-chaining.yaml` | `parameters/inputs/secretsync.yaml` |
| `templates/iot-ops/install/<release>/` | `templates/aio/enablement.bicep` and `templates/aio/instance.bicep` |
| `templates/iot-ops/common/resolve-aio.bicep` | `templates/aio/resolve-aio.bicep` |
| `templates/iot-ops/common/modules/` | `templates/common/modules/` |
| `templates/iot-ops/deps/` | `templates/deps/` |
| `templates/iot-ops/secretsync/` | `templates/secretsync/` |
| `manifests/opc-ua-solution.yaml` | `samples/opc-ua-solution/manifest.yaml` |
| `templates/iot-ops/solutions/opc-ua-solution.bicep` | `samples/opc-ua-solution/template.bicep` |

### Secret Sync template

`templates/secretsync/sync-secrets.bicep` replaces
`templates/iot-ops/secretsync/sync-secret.bicep`. Pass a `secrets` array, put
the values in `secretValues` keyed by secret name, and supply
`managedIdentityClientId` and `instanceLocation`. Read results from
`materializedSecrets` or `secretCount` instead of the former single secret
outputs.

## To v1.0.0b3

These are the changes from v1.0.0b2 that can need action. New features are
in the
[v1.0.0b3 release notes](https://github.com/Azure/digital-ops-scale-kit/releases/tag/v1.0.0b3).

| If you... | Do this |
|---|---|
| Use `SITE_OVERRIDES` with the Azure Pipelines template from another repository | Copy `scripts/generate-site-overrides.py` from the same release. See [Site overrides in Azure Pipelines](#site-overrides-in-azure-pipelines). |

### Site overrides in Azure Pipelines

With a nonempty `SITE_OVERRIDES`, the deployment template runs
`scripts/generate-site-overrides.py` from your own checkout. If your
pipeline references the template from another repository, copy that script
from the same release into your repository at the same path. Without it,
the override step can still succeed, and Deploy runs without your
overrides. From v1.0.0b7, set `templateRepository` instead, as
[your own pipeline](#azure-pipelines-templates-in-your-own-pipeline)
describes.

## If you see this message

Find text from the message in the first column, then follow the link.

| Message contains | Release | See |
|---|---|---|
| `This package requires unsupported Site Ops features.`, `has unknown top-level key(s)` or `has unknown spec key(s)` naming `requiredFeatures`, `The selected target set is incomplete.` from a v1.0.0b7 run over such a Site's directory, `type must be string, boolean or azureResourceId`, `which the selected content does not provide`, or `content.unknown-field` from a v1.0.0b7 pipeline | v1.0.0b8 | [Install the v1.0.0b8 engine](#install-the-v100b8-engine) |
| `has unknown step`, `has unsupported type` or `to text, one of:` | v1.0.0b8 | [Unknown step fields and types](#unknown-step-fields-and-types) |
| `RoleAssignmentExists` from `aio-install` | v1.0.0b8 | [RoleAssignmentExists](troubleshooting.md#roleassignmentexists) |
| `renamed parameters.skipSecretSyncKeyVaultRoleAssignments`, `which needs aio.role-assignment-control/v1`, `which overrides parameters.skipRoleAssignments` or `Set skipSecretSyncKeyVaultRoleAssignments or skipRoleAssignments` | v1.0.0b8 | [Key Vault role skip](#key-vault-role-skip) |
| `with a template, under` or `content.site-path-templated` | v1.0.0b8 | [Templated parameter names](#templated-parameter-names) |
| `The default broker runs with a backend redundancy factor of 1` | v1.0.0b8 | [Broker redundancy](#broker-redundancy) |
| `Microsoft's supported upgrade list for AIO release` | v1.0.0b8 | [Upgrade path check](#upgrade-path-check) |
| `Secret Sync needs` or `Duplicate step name 'check-secretsync-prerequisites'` | v1.0.0b8 | [Secret Sync prerequisites](#secret-sync-prerequisites) |
| `AIO release 2512 is deprecated` or `AIO release 2602 is deprecated` | v1.0.0b8 | [AIO releases 2512 and 2602](#aio-releases-2512-and-2602) |
| `Run the installer as your own user, without sudo.`, `with bash, not source.`, `not by dot-sourcing it or through Invoke-Expression.`, `A positional parameter cannot be found that accepts argument`, `Warning: new terminals run`, `CPython 3.14.7 could not be downloaded.` or `Cache paths need trusted ownership and access controls.` | v1.0.0b8 | [Other changes in v1.0.0b8](#other-changes-in-v100b8) |
| `The trusted-root snapshot must be JSON Lines`, `found a duplicate key '='`, `is not a valid property path`, `cannot be read:`, `holds more than 100,000 values`, `nests more than 100 levels deep`, `contains itself`, `is larger than 4 MiB`, `as written`, `repeats YAML aliases more than Site Ops reads`, `so the package would omit this Manifest`, `which no Site file can hold`, `which a template writes into text`, `which a condition compares as text`, `holds an integer with more than`, `holds a number that is not finite`, `Site file <file> must contain a mapping`, `A Site passed from Python is of type`, `must be a whole number`, `update-extensions would apply AIO`, `which its release declaration does not list`, `The artifact proof names a runner class`, `Missing required input`, `applies only when`, `contains an unresolved or unsupported template`, `may have reached Azure`, `DeploymentQuotaExceeded`, `because it wrote more than 64 MiB to`, `Workspace pin not found`, `A field that a newer Site Ops engine added needs that engine.`, `Warning (<N> Sites):` or `Did you mean one of:` | v1.0.0b8 | [Other changes in v1.0.0b8](#other-changes-in-v100b8) |
| `This read did not start. It needs Azure CLI's TLS certificate verification` or `inputs.resource.tls-verification-disabled` | v1.0.0b8 | [Other changes in v1.0.0b8](#other-changes-in-v100b8) |
| `This read did not start. It needs the active Azure CLI cloud's Resource Manager endpoint` or `inputs.resource.invalid-endpoint` | v1.0.0b8 | [Other changes in v1.0.0b8](#other-changes-in-v100b8) |
| `inputs.resource.throttled` or `inputs.resource.server-error` | v1.0.0b8 | [Other changes in v1.0.0b8](#other-changes-in-v100b8) |
| `ModuleNotFoundError: No module named 'packaging'` or `Site Ops engine and template releases do not match.` | v1.0.0b7 | [Install the v1.0.0b7 engine](#install-the-v100b7-engine) |
| `Azure CLI 2.70.0 or newer is required` or `A required local tool is unavailable` | v1.0.0b7 | [Azure CLI and local tools](#azure-cli-and-local-tools) |
| `Noninteractive deployment requires --yes` | v1.0.0b7 | [Deployment confirmation](#deployment-confirmation) |
| `unrecognized arguments: --dry-run`, `--plan` or `--render`, or `Site inspection output is private` | v1.0.0b7 | [Removed options](#removed-options) |
| `Manifest not found.` | v1.0.0b7 | [Workspace content paths](#workspace-content-paths) |
| `to the legacy scalar` or `contributes governed collection` | v1.0.0b7 | [Resource sets](#resource-sets) |
| `Manifest parameter file not found`, `must contain a mapping`, `No Sites matched the specified criteria`, `Manifest has no steps defined`, `missing required template parameter` or `Kubectl file must stay within the workspace` | v1.0.0b7 | [Preparation checks](#preparation-checks) |
| `Site Ops setup: Select a tagged GitHub template repository` | v1.0.0b7 | [Azure Pipelines deploy pipeline](#azure-pipelines-deploy-pipeline) |
| `The templates need their matching automation scripts`, `Release installation requires the matching automation scripts`, `must be relative to the checkout` or `Site overrides could not be masked` | v1.0.0b7 | [Azure Pipelines templates in your own pipeline](#azure-pipelines-templates-in-your-own-pipeline) |
| `may be supplied only once`, `is a global option`, `Manifest selection is ambiguous`, `Invalid 'when' condition syntax`, `does not resolve to`, `is provider-owned` or `Windows batch` | v1.0.0b7 | [Other changes in v1.0.0b7](#other-changes-in-v100b7) |
| `found a duplicate key` or `in a JSON parameter file` | v1.0.0b6 | [Duplicate keys](#duplicate-keys) |
| `has unknown top-level key(s)`, `has no value`, `must be a mapping`, `must be text`, `which is never read`, `mixes the two site shapes` or `could not be loaded` | v1.0.0b6 | [Site files](#site-files) |
| `must be a list` or `Invalid 'when' condition syntax on include of` | v1.0.0b6 | [Manifest lists and conditions](#manifest-lists-and-conditions) |
| `Unresolved template(s)` or `resolve to the same name` | v1.0.0b6 | [Parameter templates](#parameter-templates) |
| `Selector term` | v1.0.0b6 | [Selector terms](#selector-terms) |
| `has multiple subscription-level sites` | v1.0.0b6 | [One Site at subscription level](#one-site-at-subscription-level) |
| `Step parameter file not found` naming `sync-secrets.yaml` | v1.0.0b6 | [Secret Sync secrets](#secret-sync-secrets) |
| `unrecognized arguments: -v` | v1.0.0b6 | [Verbose option](#verbose-option) |
| `uses deprecated` or `declares both` | v1.0.0b4 | [Manifest selector](#manifest-selector) |
| `may only appear once` | v1.0.0b4 | [Selectors](#selectors) |
| `Cannot inherit from kind 'Site'` or `cannot rename the site` | v1.0.0b4 | [Sites and Manifests](#sites-and-manifests) |
