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

v1.0.0b8 is not published yet, so this section can change. These are the
changes from v1.0.0b7 that can need action. Do the rows that match how you
use Scale Kit.

| If you... | Do this |
|---|---|
| Use Site Ops in any way | Install the v1.0.0b8 engine, and take workspace content, Azure Pipelines templates and helper scripts from the same release. See [the v1.0.0b8 engine](#install-the-v100b8-engine). |
| Write a step field or `type` that Site Ops does not define, such as a misspelled one | Correct or remove it. See [unknown step fields and types](#unknown-step-fields-and-types). |
| Limit the roles your deployment identity can assign | Allow Azure Device Registry Administrator, or set `skipSchemaRegistryRoleAssignment`. See [schema registry role](#schema-registry-role). |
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

An earlier engine refuses v1.0.0b8 content. A package stops with the
message above. A local checkout stops with `has unknown top-level key(s)`,
naming `requiredFeatures`, or with
`type must be string, boolean or azureResourceId`. Take the Azure Pipelines
templates and their helper scripts, such as
`scripts/render-siteops-output.py`, from the same release.

### Unknown step fields and types

```text
Manifest 'manifests/main.yaml' has unknown step 'deploy' key(s): `parmeters` (did you mean `parameters`?). Allowed: ['name', 'parameters', 'reports', 'scope', 'template', 'type', 'when']. This content may need a newer Site Ops engine.
Step 'deploy' in 'manifests/main.yaml' has unsupported type `wiat`. Did you mean `wait`? Supported: deployment, kubectl, wait. This content may need a newer Site Ops engine.
```

Site Ops now refuses a step field or `type` that it does not define, with
[`content.unknown-field`](diagnostics.md#contentunknown-field) or
[`content.step-type-unsupported`](diagnostics.md#contentstep-type-unsupported).
This covers the fields of a step, of a kubectl step's `arc` and of a wait
step's `condition`. Earlier engines ignored an unknown field and ran a step
with an unknown type as a template deployment. This affects custom Manifests
and partials, in a workspace or a package you build. Official Scale Kit
content from every release passes.

Correct or remove the field or type. Removing an unknown field or `type` keeps
what earlier engines did. Correcting a misspelled field, such as `parameters`
or `when`, applies it for the first time, so review the plan before you
deploy. If the content was written for a newer Site Ops engine, install that
engine.

### Schema registry role

`aio-install` now gives the AIO extension the Azure Device Registry
Administrator role (`12675fd7-7f59-493f-9201-f7944860a2f1`) on the schema
registry, instead of Contributor. If a condition limits the roles your
deployment identity can assign, allow this role, as
[Assign Azure roles](ci-cd-setup.md#3-assign-azure-roles) shows.

To manage the role yourself, set
`parameters.skipSchemaRegistryRoleAssignment: true` on the Site, or pass
`--input skipSchemaRegistryRoleAssignment=true`. Set it also when
`aio-install` fails with `RoleAssignmentExists`, which means the extension
already has this role under another assignment.

An existing instance keeps Contributor. To replace it with the narrower
role, see the
[`aio-install` guide](../workspaces/iot-operations/manifests/aio-install/README.md#schema-registry-role).

### Broker redundancy

```text
The default broker runs with a backend redundancy factor of 1, and Azure IoT Operations does not support broker upgrades for a single replica. The default broker cannot change after deployment, so uninstall Azure IoT Operations, then install the target AIO release with a backend redundancy factor of 2 or more.
```

`aio-install` now accepts `parameters.brokerConfig.backendRedundancyFactor`
from 2 to 5, so the broker can upgrade. A Site that sets 1 fails at the
`aio-instance` step. Set 2 or more, or remove the setting to use the
default of 2.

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

`aio-upgrade` now checks the upgrade path before it changes anything. It
stops when the target AIO release does not list the installed AIO version as
a supported upgrade, or when the change is a downgrade or a switch between
preview and GA. Upgrade to the AIO release that the message names, then to
your target. A downgrade or a switch needs an uninstall and a new
installation. See
[choose a supported upgrade path](../workspaces/iot-operations/manifests/aio-upgrade/README.md#choose-a-supported-upgrade-path).

### Secret Sync prerequisites

```text
Secret Sync needs the OIDC issuer on the Arc cluster, and oidcIssuerProfile.enabled is not true. Enable the OIDC issuer and workload identity on the cluster, and configure its API server to issue tokens with that issuer, then run Secret Sync again. See https://learn.microsoft.com/azure/iot-operations/secure-iot-ops/howto-enable-secure-settings.
```

Secret Sync, in `aio-install` or in the `secretsync` Manifest, now checks the
Arc cluster before any Secret Sync write. It stops at
`check-secretsync-prerequisites` when the OIDC issuer or workload identity
is not enabled, or when the issuer URL does not start with `https://`.
Enable both on the cluster:

```bash
az connectedk8s update --name <cluster> --resource-group <resource-group> --enable-oidc-issuer --enable-workload-identity
```

Then configure the cluster's API server to issue tokens with its issuer URL,
and run Secret Sync again. See
[Secret Sync troubleshooting](secret-sync.md#secret-sync-needs-the-oidc-issuer-or-workload-identity).

### AIO releases 2512 and 2602

```text
AIO release 2602 is deprecated because AIO 1.2 is outside Microsoft's support window. Upgrade to AIO release 2609, the newest AIO release that upgrades from AIO 1.2.
```

AIO releases 2512 and 2602 still install and upgrade, and a deploy that
selects one shows this warning. With output redaction on, as in pipelines,
it shows
[`A deployment step reported a warning.`](diagnostics.md#warningstep-reported)
Upgrade those instances to AIO release 2609, then to a newer AIO release if
you want one. See
[deprecated AIO releases](aio-releases.md#deprecated-aio-releases).

### Warnings in JSON results

`validate`, `plan` and `deploy` with `--output json` now add warnings to the
`diagnostics` array with `"severity": "warning"`, and
`summary.diagnosticCount` counts them. For example, a Manifest that still
uses `siteSelector` adds `deprecation.manifest-site-selector`. Status and
exit codes do not change. If your automation fails on any diagnostic, check
`severity` instead. See [read warnings](run-output.md#read-warnings).

### Other changes in v1.0.0b8

These need action only in uncommon cases.

- `Run the installer as your own user, without sudo.`: the Linux bootstrap
  now refuses to run as root through `sudo`, which would install Site Ops for
  root with your settings. Run it as your own user. A root shell without `sudo`,
  as in a container, still installs for root. On Windows an elevated
  terminal still works, and the bootstrap says that it is elevated. See
  [before you start](install-siteops.md#before-you-start).
- `A positional parameter cannot be found that accepts argument`: the
  PowerShell bootstrap now takes each option only by its name. It refuses a
  value without an option, including the value of a switch written as
  `-Yes:false` under `powershell.exe -File`, and an option it does not
  declare. Name each option as the installation commands do, and leave out
  `-Yes` to be asked for consent.
- `Cache paths need trusted ownership and access controls.`: on Windows,
  Site Ops now makes you the owner of each cache, project and approved source
  file it creates. In an elevated terminal, earlier releases left the
  Administrators group as the owner, so the cache refused its own files and
  `siteops source remove` refused the source. Delete a cache that such a run
  left, `%LOCALAPPDATA%\siteops\cache` by default, and repeat the command. To
  remove such a source, delete its directory under
  `%LOCALAPPDATA%\siteops\sources`. To keep such a source, delete its
  directory and repeat `siteops source enroll`. To pin such a project again,
  delete its `.siteops` directory and repeat `siteops project pin`.
- `Warning: new terminals run`: the PowerShell bootstrap now adds uv's
  command directory to your user PATH, and warns when another `siteops`
  would run first. Add `-NoModifyPath` to keep your saved PATH. See
  [install Site Ops](install-siteops.md#common-problems).
- `CPython 3.14.7 could not be downloaded.`: new installations use CPython
  3.14.7, and existing ones keep their runtime. Follow the remedy in the
  message.
- `found a duplicate key '='`: YAML reads a bare `=` key and a quoted `"="`
  key as the same key. Keep one.
- `is not a valid property path`: `forEach`, `when`, parameter file paths
  and `{{ site.properties }}` and `{{ site.parameters }}` references now read
  one path grammar, with at most one decimal index after a name, such as
  `waves[1]`. Related errors include `indexes a name that contains '-'`,
  `which earlier releases read instead`, `is not a valid reference` and
  `A parameter file path cannot read`. See
  [Manifest parameters](manifest-reference.md#manifest-parameters).
- `Parameter file '<path>' cannot be read:`: a parameter file that refers to
  itself, nests deeper than 100 levels or holds more than 1,000,000 values
  is refused.
- `The trusted-root snapshot must be JSON Lines of Sigstore trusted roots.`:
  `source enroll --trusted-root` records only the output of
  `gh attestation trusted-root`. See
  [use a custom policy](projects.md#use-a-custom-policy).
- `SITEOPS_ARC_PROXY_WAIT must be a whole number of seconds from 1 to 999999999.`:
  this and `SITEOPS_ARC_PROXY_MAX_PORT_RETRIES` and
  `SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS` take a whole number from 1 to
  999999999, and `deploy` checks the ones it needs before it submits
  anything. For the old meaning of zero or less in
  `SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS`, use `1`.
- `update-extensions would apply AIO`: custom content that sets `aioVersion`
  or `aioTrain` on the `update-extensions` step of `aio-upgrade` must set it
  on the Site or on `check-upgrade-path` instead.
- `aio-upgrade` now reads the default broker, so the deployment identity
  needs `Microsoft.IoTOperations/instances/brokers/read`, which Contributor
  includes. It also checks that the custom location, host cluster and AIO
  extension it reads belong to the instance. See the
  [upgrade operation](../workspaces/iot-operations/manifests/aio-upgrade/README.md#choose-a-supported-upgrade-path).
- `The artifact proof names a runner class that the approved source does not allow.`:
  a rejected package proof now names the failed check. The code stays
  `artifact.invalid`. A failed `browse --output json` for a pinned project
  reports the pinned package as its `source`.
- `Missing required input`: the message now ends with the `--input` form
  that supplies the value. The code stays `inputs.invalid`.
- `contains an unresolved or unsupported template`: a template error names
  the value's location and the supported syntax, without the value. Match
  the diagnostic code rather than the text.
- With output redaction on, the repeated Site warning reads
  `A Manifest names the same Site more than once. Deploying it once.`, and
  cleanup warnings name only the leftover's own name. See
  [`warning.cleanup-incomplete`](diagnostics.md#warningcleanup-incomplete).
- With `--output json`, `validate`, `plan` and `deploy` now write their
  result document for more errors that stop them before anything is
  submitted, and a failed `plan --describe` records `"intent": "describe"`.
  Read the exit code and `status`, not whether stdout is empty.
- `which its release declaration does not list`: if you build your own
  packages, the producer now records each feature the content uses, such as
  `typed-input-maps/v1` and `step-reports/v1`. A release declaration must
  list them in `requiredFeatures`, and the release build names a missing one
  before it compiles any template. See
  [workspace packages](workspace-packages.md#build-workspaces-declared-by-a-release).
- `may have reached Azure, and Azure could not confirm whether it exists`:
  when a deployment submission fails with a transient error, Site Ops now
  looks for the deployment by name before it submits again. It follows a
  deployment that Azure shows, submits again only when Azure reports it
  missing for two minutes, and otherwise reports the outcome as unknown with
  the reason. It also reports unknown when the deployment's deadline passes
  before it can submit again. A submission that times out is followed by name
  and not submitted again. Inspect the deployment in Azure before you deploy
  again.
- Azure deployment names now end with the run's UTC start time and eight
  characters of its run ID, such as
  `aio-install-munich-aio-instance-20261204120000-0a1b2c3d`, so two runs never
  share a name. Match a deployment by its `<manifest>-<Site>-<step>` prefix
  rather than its whole name. When that prefix is longer than 40 characters,
  the name keeps 29 characters of it and adds a 10 character SHA-256 suffix.
- A step output reference such as `{{ steps.<step>.outputs.<output> }}` now
  unwraps the ARM output envelope once, on the named output. An object inside
  an output that has its own `type` and `value` keys resolves as written. Add
  `.value` where custom content relied on the second unwrap.
- Python code that calls the engine directly uses interfaces that changed. An
  `Orchestrator` created with `dry_run=True` previews by default, and
  `execute_plan` raises `ValueError` for an explicit apply. A preview never
  calls the orchestrator's executor, whatever executor it holds.
  `Manifest.required_features` also lists the features that Site Ops infers
  from the content.
- `Workspace pin not found. Create one with`: `siteops project show` without
  a pin now suggests
  `siteops --approved-source NAME project pin DIRECTORY --release RELEASE`.
  Its code stays `project.pin-missing`.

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
`templates/siteops-deploy.yaml` from another repository, make these changes:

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
- Python code that calls the engine directly uses internal interfaces that
  changed. `Orchestrator.deploy` returns a `RunResult`,
  `Orchestrator.validate` returns a `ValidationResult`, tool calls return a
  `ToolCallResult`, deploying an invalid plan raises
  `PlanNotExecutableError`, and `Orchestrator.build_plan` with
  `intent=PlanIntent.EXECUTABLE` replaces `get_template_parameters` and
  `filter_parameters`.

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
`templates/siteops-deploy.yaml` can succeed when validation fails, and
`Setup site overrides` can succeed without writing overrides when its script
fails. Deploy then runs. Run `validate` on your own machine before you
deploy, rather than trusting those steps. From v1.0.0b7, both steps fail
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

### Other changes in v1.0.0b4

- Python code that calls `Manifest.from_file` passes `workspace_root`, for
  example `Manifest.from_file(path, workspace_root=workspace)`.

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
| `This package requires unsupported Site Ops features.`, or `has unknown top-level key(s)` naming `requiredFeatures` | v1.0.0b8 | [Install the v1.0.0b8 engine](#install-the-v100b8-engine) |
| `has unknown step`, `has unsupported type` or `to text, one of:` | v1.0.0b8 | [Unknown step fields and types](#unknown-step-fields-and-types) |
| `RoleAssignmentExists` from `aio-install` | v1.0.0b8 | [Schema registry role](#schema-registry-role) |
| `The default broker runs with a backend redundancy factor of 1` | v1.0.0b8 | [Broker redundancy](#broker-redundancy) |
| `Microsoft's supported upgrade list for AIO release` | v1.0.0b8 | [Upgrade path check](#upgrade-path-check) |
| `Secret Sync needs` | v1.0.0b8 | [Secret Sync prerequisites](#secret-sync-prerequisites) |
| `AIO release 2512 is deprecated` or `AIO release 2602 is deprecated` | v1.0.0b8 | [AIO releases 2512 and 2602](#aio-releases-2512-and-2602) |
| `found a duplicate key '='`, `is not a valid property path`, `cannot be read:`, `The trusted-root snapshot must be JSON Lines`, `must be a whole number`, `update-extensions would apply AIO`, `which its release declaration does not list`, `may have reached Azure`, `CPython 3.14.7 could not be downloaded.`, `Run the installer as your own user, without sudo.`, `A positional parameter cannot be found that accepts argument` or `Cache paths need trusted ownership and access controls.` | v1.0.0b8 | [Other changes in v1.0.0b8](#other-changes-in-v100b8) |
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
