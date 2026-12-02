# AIO Releases

Azure IoT Operations (AIO) ships on a release cadence. Each AIO release pins specific versions of the AIO extension, cert-manager, secret store, and a matching control plane API version. Scale Kit represents every supported AIO release as a release config file under `workspaces/iot-operations/parameters/aio-releases/` and selects one for each Site via `site.properties.aioRelease`.

## How release selection works

```
site.properties.aioRelease: "2609"
            │
            ▼
workspaces/iot-operations/parameters/aio-releases/2609.yaml
            │
            ▼  (siteops auto-forwards matching params to Bicep)
templates/aio/enablement.bicep       ──► cert-manager, secret store extensions
templates/aio/instance.bicep         ──► AIO extension + instance (dispatches on aioApiVersion)
templates/secretsync/enable-secretsync.bicep  ──► instance update (dispatches on aioApiVersion)
templates/deps/adr-ns.bicep          ──► ADR namespace (dispatches on adrApiVersion)
```

Each AIO release YAML has a stable schema at the top level.
`aioReleaseConfiguration` holds behavior owned by the AIO release that can
differ even when two AIO releases use the same ARM API generation:

```yaml
# parameters/aio-releases/2609.yaml
aioVersion: "1.4.112"           # AIO extension version pinned in Arc
aioTrain: stable                # Extension release train
aioApiVersion: "2026-07-01"     # Microsoft.IoTOperations/instances API version
adrApiVersion: "2026-04-01"     # Microsoft.DeviceRegistry/namespaces API version
aioReleaseConfiguration:
  extension:
    wasmGraphControllerMqttTrust: true
  resources:
    opcUaConnector:
      version: "1.4.14"
certManagerVersion: "1.1.2"
certManagerTrain: stable
certManagerConfigurationOverrides:
  trust-manager.secretTargets.enabled: "false"
  trust-manager.secretTargets.authorizedSecretsAll: "false"
secretStoreVersion: "1.5.3"
secretStoreTrain: stable
```

The `aioApiVersion` and `adrApiVersion` values route CREATE and UPDATE operations through their matching versioned modules (for example `templates/aio/modules/instance-2026-07-01.bicep` and `templates/deps/modules/adr-ns-2026-04-01.bicep`). Configuration override objects specific to an AIO release are forwarded automatically to templates that declare them. Bicep cannot parameterize API version strings, so the dispatchers use `@allowed` + conditional modules. See [Adding a new AIO release](#adding-a-new-aio-release) below.

The AIO release 2608 and 2609 configurations also deploy the OPC UA connector template
and supply the MQTT trust settings required by the WebAssembly graph
controller. Install and upgrade use the same typed connector template module.
Settings under `aioReleaseConfiguration.extension` belong to the AIO Arc
extension. Settings under `aioReleaseConfiguration.resources` describe child
resources that the AIO release requires. `extension.configurationOverrides` is
available for static extension settings owned by the AIO release. Site or
deployment overrides remain in the `aioConfigurationOverrides` parameter at
the top level and take precedence. Resources that the AIO release requires
have no separate Site override because they describe the components that the
AIO release needs.
`extension.securityPkiSubjectName` enables the OPC UA certificate subject for
AIO releases where it is not yet a default of the API generation.
`extension.wasmGraphControllerMqttTrust` enables the derived MQTT trust settings
required by the WebAssembly graph controller.

The connector template is deployed only when its version is configured and
the instance's effective OPC UA feature mode is not `Disabled`.
`features.opcua` takes precedence over the legacy `features.connectors` alias.
When `opcua` is absent, `connectors` supplies the feature. An omitted mode
uses `Stable`. Upgrade reads the existing instance's resolved features
rather than the Site's desired features.

For a Site override, keep the map under `parameters`:

```yaml
parameters:
  aioConfigurationOverrides:
    "<setting.key>": "<value>"
```

Site values win over the release settings and template defaults. Values must
be strings and are visible in Azure, not secret storage. See
[Arc extension settings](../workspaces/iot-operations/manifests/aio-install/README.md#arc-extension-settings)
for all extension override maps and the typed inputs that set them.

## Pinning a Site to an AIO release

Set `properties.aioRelease` on the Site (or on a parent via inheritance). The value must be the filename (without extension) of a YAML under `parameters/aio-releases/`.

```yaml
# sites/munich-prod.yaml
apiVersion: siteops/v1
kind: Site
name: munich-prod
inherits: base-site.yaml

properties:
  aioRelease: "2609"    # must match parameters/aio-releases/2609.yaml
```

If not specified, the Site inherits the value from its parent template. Every committed Site in this workspace inherits `base-site.yaml`, directly or through a shared template, and `base-site.yaml` declares `"2609"`. A manifest that loads the release file fails preparation for a Site that carries no `aioRelease` at all, reporting that the Site does not carry the property the path selects on.

## Pin an extension version or train

Each AIO release file sets the version and release train of the AIO, secret store and cert-manager Arc extensions. For an advanced case, such as a build that Microsoft support asks you to run, a Site or SiteTemplate can set them under `parameters`. Set only the keys you need:

```yaml
# sites/munich-prod.yaml
properties:
  aioRelease: "2609"
parameters:
  aioVersion: "<AIO version>"
  aioTrain: stable
  secretStoreVersion: "<secret store version>"
  secretStoreTrain: stable
  certManagerVersion: "<cert-manager version>"
  certManagerTrain: stable
```

These Site values outrank the release file, which `aio-install` and `aio-upgrade` attach at manifest level. A SiteTemplate value applies to each Site that inherits it, and a Site value replaces it. The IoT Operations API version and the release's other settings still come from the release file. See [parameter resolution](parameter-resolution.md#merge-order).

Scale Kit qualifies each AIO release with its own versions, so an override runs a combination that its tests have not covered. Removing the keys makes the next `aio-install` or `aio-upgrade` run target the release's values. On `aio-upgrade` that target still passes the [upgrade path check](#supported-upgrade-paths), so removing a pin above the release's AIO version requests a downgrade, which is refused.

`aio-upgrade` checks an overridden AIO version and train like any target. It refuses a target that is not a valid semantic version, a downgrade, a switch between preview and GA, or a version and train that do not match, and checks a version and train that `upgrade-paths.yaml` lists as it checks that release. For any other valid target, including a build of a listed version such as `1.4.112+support.1`, it shows a warning that the path was not checked. Microsoft pins the secret store and cert-manager versions for each AIO release, so `aio-upgrade` does not check their paths.

## Available AIO releases

Every file in `workspaces/iot-operations/parameters/aio-releases/` is a shipped AIO release:

| AIO release | `aioApiVersion` | `adrApiVersion` | Notes |
|------|-----------------|-----------------|-------|
| `2512` | `2025-10-01` | `2025-10-01` | |
| `2602` | `2025-10-01` | `2025-10-01` | |
| `2603` | `2026-03-01` | `2026-04-01` | |
| `2604` | `2026-03-01` | `2026-04-01` | |
| `2605` | `2026-03-01` | `2026-04-01` | |
| `2606` | `2026-03-01` | `2026-04-01` | |
| `2607` | `2026-07-01` | `2026-04-01` | OPC connector template affected by [Microsoft known issue 1330](https://learn.microsoft.com/azure/iot-operations/troubleshoot/known-issues#opc-connector-template-missing) |
| `2608` | `2026-07-01` | `2026-04-01` | Selectable by an explicit pin |
| `2609` | `2026-07-01` | `2026-04-01` | Default in `base-site.yaml`. Pins from AIO CLI v2.10.0 |

Source of truth for every pinned version number is the YAML itself. Check it against the [IoT Operations release matrix](https://github.com/Azure/azure-iot-ops-cli-extension/wiki/IoT-Operations-versions) before shipping a new one.

### Select 2609 or 2608

2609 is the default for configured Sites and guided installation.
2608 remains selectable through a Site pin or the guided `aioRelease` input.
2609 uses the same AIO and ADR API versions as 2608.
The [AIO CLI v2.10.0 release notes](https://github.com/Azure/azure-iot-ops-cli-extension/releases/tag/v2.10.0)
record the fix that skips the OPC UA connector template when OPC UA is disabled.
Scale Kit applies that guard to both install and upgrade, for 2608 as well as
2609, because both releases deploy the same connector template.

For a configured Site, set:

```yaml
properties:
  aioRelease: "2609"
```

For guided installation on an existing Arc cluster, select 2609 with an input:

```text
siteops deploy aio-install --source "official@<release>" --input "cluster=<Arc-cluster-resource-ID>" --input aioRelease=2609
```

Use a Scale Kit source release that includes `2609.yaml`.
To select 2608, set `properties.aioRelease: "2608"` on the Site or pass
`--input aioRelease=2608` to guided installation.
For an existing AIO installation, pin the Site to 2609 and follow the
[upgrade operation guide](../workspaces/iot-operations/manifests/aio-upgrade/README.md)
instead of running installation again.

## Upgrading an existing Site

Follow the [upgrade operation guide](../workspaces/iot-operations/manifests/aio-upgrade/README.md)
to prepare and deploy an AIO release change in place. The operation updates
extensions and the resources that the AIO release requires rather than reapplying the
greenfield instance configuration. Upgrades to 2608 or 2609 deploy the OPC UA
connector template when OPC UA is enabled.

### Catalog families and upgrade order

Bumping `aioRelease` changes the API version a Site writes at, and that takes effect as soon as the Site file changes, before the upgrade manifest has moved the cluster. A catalog deploy in that window writes resources at the new API version while the cluster still runs the old one.

Deploy catalog families outside that window, and reapply them once the upgrade finishes:

```bash
siteops -w workspaces/iot-operations deploy manifests/aio-resources/manifest.yaml -l "name=<site>"
```

This applies to every resource area a Site selects through `properties.resourceSets`. See [resource-catalog.md](resource-catalog.md).

### Supported upgrade paths

Microsoft lists, for each AIO version, the versions that can upgrade to it, in the "Upgrade From (AIO)" column of [IoT Operations versions](https://aka.ms/aio-versions). For example, AIO release 2609 (1.4.112) lists the AIO versions of 2512 to 2608, so it can skip a minor version. `templates/aio/upgrade/upgrade-paths.yaml` copies that list for each AIO release in this workspace, with the page revision and retrieval date.

`aio-upgrade` reads the instance and its default broker at one chosen AIO API version, currently the newest in this workspace, and the AIO Arc extension through the instance's custom location, then checks the installed AIO version against that list before any read that the target release selects and before any change. It compares versions by [Semantic Versioning](https://semver.org) precedence, without build metadata. A listed version and a rerun match the exact version, so a build such as `1.4.112+support.1` is not the listed `1.4.112`. It stops in these cases:

- The target's list does not include the installed version. The message names the AIO release to upgrade to first when a release in this workspace offers a path.
- The target is older than the installed version, because Azure IoT Operations does not support a downgrade.
- The version change is a switch between preview and GA, in either direction. A version with a prerelease label, such as `1.6.0-preview.60`, is a preview version whatever its release train.
- The extension's release train does not match its installed version, or the target train does not match the target version.
- The target AIO version is not a valid semantic version.
- The instance's default broker has a backend redundancy factor of 1, which cannot upgrade, and the run is a version change: anything but a settled rerun at the installed version and train with no other pending version request. Only an invalid or incoherent target is reported before it.
- The custom location, host cluster or AIO extension that it read is not the instance's own in the Site's subscription and resource group.

A downgrade, a switch between preview and GA, or a broker with a factor of 1 needs an uninstall and reinstall. When nothing above stops the run, the upgrade continues and Site Ops shows a warning that the path was not checked when the target is a version and train that the table does not list, for example through an `aioVersion` override, when the instance or the target uses a train other than `stable` or `preview`, or when the extension's installed version or release train, or the broker's factor, cannot be read. The extension update applies the target that the check decided on, checks it again before it writes, and reports any warning the check did not. It stops before any write when a parameter file on `update-extensions` sets another target, so set a target override on the Site, or on `check-upgrade-path` in custom content. See [Upgrade Azure IoT Operations](https://learn.microsoft.com/azure/iot-operations/manage-iot-ops/howto-upgrade) for Microsoft's guidance, and the [upgrade operation guide](../workspaces/iot-operations/manifests/aio-upgrade/README.md#choose-a-supported-upgrade-path) for the AIO version of each release and the broker redundancy requirement.

The check starts from the AIO version the extension runs. When an earlier change did not complete, the extension requests a different version, and Site Ops shows a warning that names both. A refusal names both versions too. An empty `aioVersion` keeps the installed version. When `aio-upgrade` cannot read that version, or an earlier change did not complete, it stops and asks you to select the target AIO release explicitly.

Microsoft states that individual upgrade paths require release qualification. The optional E2E workflow can exercise selected upgrades, such as `2608` to `2609`. A passing dispatch establishes its selected
integration assertions. It is not a general readiness or support
certification for another cluster or upgrade path.

### Sample template API version policy

Sample templates under `samples/<name>/template.bicep` (e.g. `samples/opc-ua-solution/template.bicep`) pin every `Microsoft.IoTOperations/*` and `Microsoft.DeviceRegistry/*` reference to the **oldest supported** API version in the matrix above. They rely on resource provider backward compatibility so a single file works against every shipped AIO release. Bump these pins only when the oldest supported API version is removed from the matrix, not on every AIO release. The workspace test `test_samples_pin_to_oldest_api_version` enforces this.

This policy applies to samples. The platform fundamentals (the top level of `templates/aio/`, and `templates/deps/`) and the catalog templates driven by configuration under `templates/aio/dataflows/` and `templates/aio/assets/` use the dispatch for each API version described under "Adding a new AIO release", so a Site's resources are written at the API version its AIO release ships. Adding an AIO release that introduces an API version therefore means adding a catalog module too, which `tests/workspace/test_aio_dispatch_shape.py` checks. See [resource-catalog.md](resource-catalog.md). One read pins a chosen API version instead, currently the newest: `templates/aio/upgrade/resolve-aio-extension.bicep`, where `aio-upgrade` finds the AIO extension and the default broker before it checks the upgrade path, at an API version that does not depend on the target release.

## Adding a new AIO release

1. **Ship the release YAML.** Create `parameters/aio-releases/<release>.yaml` with the required version, train, API, dependency, and `aioReleaseConfiguration` fields used by the supported release matrix. Add its row to `templates/aio/upgrade/upgrade-paths.yaml` with the same version and train, and Microsoft's "Upgrade From (AIO)" list copied verbatim. Update the table's `source` revision and retrieval date. `tests/workspace/test_aio_upgrade_paths.py` checks the row against the release file and checks the listed paths.
2. **If `aioApiVersion` is new**, extend every consumer of the AIO API version:
   - `templates/aio/instance.bicep`: add to `@allowed` on `param aioApiVersion`, add a new conditional `module instance_<YYYY>` block, move the version that was newest from `else` into an explicit equality, make the new version the `else`.
   - `templates/aio/modules/update-instance.bicep`: same pattern. The file header has a checklist.
   - `templates/aio/resolve-aio.bicep`: add the matching read module for that version and its active output branch.
   - `templates/aio/upgrade/resolve-aio-extension.bicep`: decide whether its instance and broker reads use the new API version. `aio-upgrade` reads there, at one chosen API version, before it checks the upgrade path. Adopt the new version once live runs qualify those reads for every supported source release, or keep the current one, and record the decision in `IDENTITY_API` in `tests/workspace/test_aio_upgrade_paths.py`.
   - `templates/secretsync/enable-secretsync.bicep`: extend the `aioApiVersion` allowlist used by the instance update.
   - `templates/aio/upgrade/update-extensions.bicep`: extend the allowlist used by extension defaults specific to an AIO release.
   - `templates/aio/upgrade/deploy-release-resources.bicep`: add the matching conditional module.
   - Add `templates/aio/modules/instance-<YYYY-MM-DD>.bicep`, `resolve-instance-<YYYY-MM-DD>.bicep`, and `update-instance-<YYYY-MM-DD>.bicep`. Seed them from the previous API version, then apply every verified schema change for the new API.
   - Add `templates/aio/upgrade/modules/deploy-release-resources-<YYYY-MM-DD>.bicep` with the same public parameter surface as the earlier generation modules.
   - `templates/aio/dataflows/main.bicep`: extend `@allowed` on `param aioApiVersion` and add a `module dataflows_<YYYY>` block. Add `templates/aio/dataflows/modules/dataflows-<YYYY-MM-DD>.bicep` by copying the newest module and changing every API version literal in it.
3. **If `adrApiVersion` is new**, extend the ADR dispatch:
   - `templates/deps/adr-ns.bicep`: add to `@allowed` on `param adrApiVersion`, add a new conditional `module ns_<YYYY>` block, fold the version that was newest into an explicit equality.
   - Add `templates/deps/modules/adr-ns-<YYYY-MM-DD>.bicep` by copying the previous version verbatim and changing the API version string.
   - `templates/aio/assets/main.bicep`: extend `@allowed` on `param adrApiVersion` and add a `module assets_<YYYY>` block. Add `templates/aio/assets/modules/assets-<YYYY-MM-DD>.bicep` by copying the newest module and changing every API version literal in it.
4. **If neither API version is new**, no Bicep dispatch changes are needed,
   and automatic parameter filtering forwards the new extension versions. Extend
   `aioReleaseConfiguration` and the existing
   `templates/aio/modules/instance-<generation>.bicep` module when the AIO release
   adds behavior that the API version alone cannot distinguish. A new
   `resources` entry must also be implemented by the matching
   `templates/aio/upgrade/modules/deploy-release-resources-<generation>.bicep`
   module.
5. **Run the workspace suite**: `pytest tests/workspace/ -q`. The relevant checks are:
   - `test_release_api_versions_are_accepted_by_every_consumer`: every API version a release selects appears in the `@allowed` list of every consumer that dispatches on it, discovered rather than listed.
   - `test_allowed_sets_match_across_consumers`: the consumers agree on which versions they accept.
   - `test_version_config_aio_api_versions_have_modules`: every selectable version has its own module file.
   - `test_all_sites_aio_releases_have_config_files`: no Site references a missing YAML file.
   - `TestUpdateInstanceDispatch`: every param of the `update-instance` dispatcher is forwarded by every caller.
6. **Decide the default for new Sites.** If the new AIO release should be the workspace default, update `aioRelease:` in `sites/base-site.yaml`. Sites that don't override `properties.aioRelease` will then pick it up on the next deploy. If Sites should select the new AIO release explicitly, leave the base alone and pin specific Sites individually.
7. **Test live**: dispatch the E2E workflow including the new release in `aio-releases`:
   ```
   gh workflow run e2e-test.yaml -f aio-releases=<existing>,<new>
   ```
   The matrix runs each AIO release in its own fresh resource group and Arc cluster, and the integration suite checks the deployed `aioExtension.version` against the YAML.

## Removing an EOL release

When an AIO release reaches end of life (tied to AIO's official support window), drop it from the workspace.

1. **Remove the release YAML.** Delete `parameters/aio-releases/<release>.yaml` and its row in `templates/aio/upgrade/upgrade-paths.yaml`. Keep its version in other rows' lists, so the check can still name a first hop for an instance that runs it. Git history preserves the values for future reference.
2. **Verify no Site still pins the removed AIO release.** Run `pytest tests/workspace/ -q`. `test_all_sites_aio_releases_have_config_files` fails fast on any Site that references the missing YAML. Update those Sites to a supported AIO release.
3. **Remove orphaned Bicep modules for API versions.** If no remaining AIO release uses a given `aioApiVersion` or `adrApiVersion`, the corresponding modules for that version and their `@allowed` + conditional dispatch entries can be removed. For `aioApiVersion` these are `instance-<YYYY-MM-DD>.bicep`, `resolve-instance-<YYYY-MM-DD>.bicep`, `update-instance-<YYYY-MM-DD>.bicep`, `upgrade/modules/deploy-release-resources-<YYYY-MM-DD>.bicep` and `dataflows/modules/dataflows-<YYYY-MM-DD>.bicep`. For `adrApiVersion` they are `adr-ns-<YYYY-MM-DD>.bicep` and `assets/modules/assets-<YYYY-MM-DD>.bicep`. Leave them if any supported release still uses the API version.
4. **Update sample template API pins if needed.** Samples under `samples/<name>/template.bicep` pin to the **oldest supported** API version. If removing the EOL AIO release leaves a newer oldest supported version, bump the pins. `test_samples_pin_to_oldest_api_version` enforces this.
5. **Remove the release from the E2E matrix.** Update any documentation, CI workflow defaults, or release notes recipes that named the EOL AIO release.

A Site pinned to a removed AIO release fails at workflow preparation (`aio-releases entries without a matching ... Available: [...]`) and at deploy time (validator rejects the missing YAML). The error is clear enough that no deprecation flag is needed.

## Validation summary

Release misconfigurations surface at these points:

| Layer | Check | When it runs |
|-------|-------|--------------|
| Workflow prep job | Every requested `aio-releases` entry has a matching YAML | E2E dispatch (`e2e-test.yaml`) |
| Workspace unit tests | `@allowed` membership, coverage of all Sites and of `base-site.yaml` | Every CI run |
| Workspace unit tests | `TestUpdateInstanceDispatch`: parameter parity between callers and the dispatcher | Every CI run |
| Workspace unit tests | `upgrade-paths.yaml` rows equal the release files, and the upgrade decision for every listed pair | Every CI run |
| `aio-upgrade` | The installed AIO version is in the target's upgrade list, with no downgrade and no switch between preview and GA | After the instance and extension reads and before any change, and again before the extension update |
| Live integration | Deployed `aioExtension.version` equals YAML's `aioVersion` | E2E matrix (per cell) |

## See also

- [Site configuration](site-configuration.md): the `aioRelease` field lives in `properties:`. Inheritance and overlays apply normally.
- [Parameter resolution](parameter-resolution.md): how AIO release YAML values are forwarded automatically to Bicep.
- [E2E testing](e2e-testing.md): how to dispatch a matrix over multiple AIO releases.
- `templates/aio/instance.bicep`, `templates/aio/resolve-aio.bicep`, `templates/aio/modules/update-instance.bicep`, `templates/aio/upgrade/update-extensions.bicep`, and `templates/aio/upgrade/deploy-release-resources.bicep`: checklists for dispatchers and AIO release defaults.
