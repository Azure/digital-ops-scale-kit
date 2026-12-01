# Upgrade Azure IoT Operations

Upgrade an existing AIO installation to a selected AIO release. The manifest
updates the Arc extensions for AIO and the resources that the selected AIO
release explicitly requires. Select the target with the Site's
`properties.aioRelease`, or with typed inputs for one existing instance.

The instance ARM resource has no writable version property. This operation
does not perform general migrations of brokers, dataflow profiles or other
instance children.

## Choose a supported upgrade path

Microsoft lists, for each AIO version, the versions that can upgrade to it.
See the "Upgrade From (AIO)" column in
[IoT Operations versions](https://aka.ms/aio-versions). A downgrade, or a
switch between a preview and a generally available version in either
direction, needs an uninstall and an install of the desired version. AIO does
not upgrade live, so expect downtime. See
[Upgrade Azure IoT Operations](https://learn.microsoft.com/azure/iot-operations/manage-iot-ops/howto-upgrade).

Each AIO release in this workspace installs one AIO version:

| AIO release | AIO version | Minor version |
|---|---|---|
| 2512 | 1.2.154 | 1.2 |
| 2602 | 1.2.189 | 1.2 |
| 2603 | 1.3.38 | 1.3 |
| 2604 | 1.3.70 | 1.3 |
| 2605 | 1.3.105 | 1.3 |
| 2606 | 1.3.137 | 1.3 |
| 2607 | 1.4.41 | 1.4 |
| 2608 | 1.4.73 | 1.4 |
| 2609 | 1.4.112 | 1.4 |
| 2610 | 1.5.45 | 1.5 |

Before you choose a target, find the AIO version the instance runs. That is
the AIO Arc extension's `currentVersion`, and `aio-upgrade` decides from it.
The extension's `version` is the version it requests. The two differ while an
earlier change has not completed. Read both, with the release train:

```bash
az k8s-extension list --cluster-name <cluster> --resource-group <resource-group> --cluster-type connectedClusters --query "[?extensionType=='microsoft.iotoperations'].{installed: currentVersion, requested: version, train: releaseTrain}" --output table
```

When the instance runs an AIO release from this workspace, `installed`
matches that release's AIO version in the table above.

Choose a target whose list includes the exact version the instance runs.
[`upgrade-paths.yaml`](../../templates/aio/upgrade/upgrade-paths.yaml) holds
each AIO release's list: Microsoft's list in `upgradeFrom`, and versions that
another Microsoft source adds in `additionalUpgradeFrom`. A version that
neither names is refused, even a patch of a listed minor version. For
example, 2610 accepts the AIO versions of 2603 to 2609 and 1.5.41, so an
instance on AIO 1.2 upgrades to 2609 first. AIO releases 2512 and 2602 are
[deprecated](../../../../docs/aio-releases.md#deprecated-aio-releases), and
the check reports a warning after it passes when the target is one of them.

`aio-upgrade` reads the instance and its default broker at one chosen AIO
API version, and the AIO Arc extension through the instance's custom
location, then checks the path before any read that the target release
selects. It stops before any change
when the target's list does not include it, when the target is older, or
when the version change switches between preview and GA. It also stops
when the custom location, host cluster or AIO extension that it read is not
the instance's own in the Site's subscription and resource group. The message names the AIO release to upgrade to first when a release
in this workspace offers a path, for example:

```text
Microsoft's supported upgrade list for AIO release 2609 (1.4.112) does not include AIO 1.1.69. Upgrade to AIO release 2606 first.
```

Upgrade to the AIO release that the message names, then to your target.
When no AIO release in this workspace offers a path, the message says so and
points to Microsoft's versions page. A rerun at the installed AIO release passes. When
the extension reports no readable installed version, or the target is an AIO
version that this workspace does not list, such as a build of a listed
version, and nothing else refuses it, the upgrade continues and Site Ops
shows a warning that the path was not checked. The check and the extension
update use the AIO extension at the cluster that hosts the instance, and the
extension update applies the target that the check decided on and checks it
again before it changes any extension. A target set only in a parameter file
of `update-extensions` stops the upgrade before any change. To target an extension version or release train other than the
AIO release's, see
[Pin an extension version or train](../../../../docs/aio-releases.md#pin-an-extension-version-or-train).

The check compares full resource IDs as ARM does, so IDs that differ only in
letter case name the same resource. A resource URL, or an ID with a query
string such as `?api-version=`, is not a resource ID and does not match. The
custom location must list the AIO extension in its `clusterExtensionIds`,
as every Scale Kit installation does. When it omits the extension, or lists
an earlier one, the upgrade stops before any change with a message that
names both. Add the AIO extension's ID to the custom location's cluster
extensions, or reinstall. An AIO extension that Scale Kit did not name is
outside what `aio-upgrade` supports, and its read fails before the check.

The MQTT broker upgrades through rolling updates, which need a backend
redundancy factor of 2 or more. Microsoft does not support broker upgrades
with a factor of 1, and the default broker can't be modified after
deployment. `aio-upgrade` reads the default broker's factor and stops before
any write when a version change finds 1. Every run is a version change except
a settled rerun at the installed version and train with no other pending
version request. Uninstall such an instance and install the target AIO
release with 2 or more. When the broker reports no factor, a version change
shows a warning. A failed broker read, such as a missing broker or denied
access, fails the Site before any change, even for a rerun. The deployment
identity needs `Microsoft.IoTOperations/instances/brokers/read`, which
Contributor includes. Scale Kit installs with 2 by default and accepts 2 to
5 for `parameters.brokerConfig.backendRedundancyFactor`.

Scale Kit's live tests have exercised selected upgrades: 2604 to 2605, 2606
to 2607 and 2608 to 2609. These tests support the content in this
workspace. They do not certify another cluster or upgrade path, which
Microsoft's guidance governs.

## Prepare the upgrade

For a configured Site, confirm it identifies the existing instance and
cluster. Update `properties.aioRelease` on the Site or its inherited
configuration. See [AIO releases](../../../../docs/aio-releases.md) for
AIO release selection.

When you saved the installation's Site with `siteops inputs ... --save-site`,
change `properties.aioRelease` in that file. Run this manifest with
`--site-file FILE`, or with `-l name=<site>` when the file is in your
configured Site inventory. Typed answers never change a saved Site. Prefer
the saved Site for an installation you configured, because an instance ID
cannot recover a custom Site name or earlier choices.

The AIO release pin also selects API versions for workload resources. Avoid
applying resource sets between changing the pin and completing the upgrade.
The extension update preserves existing configuration, release train and
identity settings, while applying the changes that the AIO release owns.

## Upgrade one instance with typed inputs

For an existing instance without a saved Site, supply its resource ID, the
target AIO release and your cert-manager answer:

```text
siteops deploy aio-upgrade --source "official@<release>" --input "instance=<AIO-instance-resource-ID>" --input aioRelease=2609 --input "enableCertManager=<true-or-false>"
```

Site Ops reads the instance, its custom location and that location's Arc
cluster with your Azure CLI identity. The related resources must stay in the
instance's subscription and resource group. The upgrade uses the actual
instance name. The Site name defaults to the cluster's name in lowercase.
Supply `siteName` to choose another, and the optional `environment` and
`country` inputs to label the Site. Run `siteops inputs aio-upgrade` with the
same `--source` to list every input.

`aioRelease` has no default, so the upgrade never selects a target for you.
`enableCertManager` has no default either. It answers the question "Include
the existing cert-manager Arc extension in this upgrade?" Answer `true` when
Scale Kit installed cert-manager and manages it, as an installation with the
default `enableCertManager` does, and the upgrade updates its version and
settings. Answer `false` when another owner manages cert-manager, and the
upgrade neither reads nor updates that extension. The instance cannot tell
Site Ops which applies.

The extension settings inputs from
[installation](../aio-install/README.md#arc-extension-settings) also apply
here. `certManagerExtensionSettings` needs `enableCertManager=true`. For
example, this answer file points AIO metrics at an OpenTelemetry collector
that you run separately:

```yaml
apiVersion: siteops.inputs/v1
kind: SiteInputValues
values:
  instance: "<AIO-instance-resource-ID>"
  aioRelease: "2609"
  enableCertManager: <true-or-false>
  aioExtensionSettings:
    "observability.metrics.enabled": "true"
    "observability.metrics.openTelemetryCollectorAddress": "aio-otel-collector.azure-iot-operations.svc.cluster.local:4317"
```

Replace each placeholder, then supply the file with `--input-file` instead
of the inline answers. A setting you made at installation for a key that the
AIO release also sets, such as the cert-manager settings of releases 2607 to
2610, returns to the release value on upgrade unless you supply it again.
[Settings Scale Kit derives](../aio-install/README.md#settings-scale-kit-derives)
lists the AIO settings that the installation computes. Deploy shows
the read resource IDs and the plan, then asks for confirmation. Add `--yes`
only for explicitly authorized unattended execution.

## Change extension settings

Each extension update starts from the settings already on the cluster, so
settings applied at installation stay in place and the same Site applies
them again. A setting from the AIO release replaces the cluster's value on
each upgrade unless the Site sets that key. Removing a key from the Site
never removes it from the cluster. Running installation again can overwrite
settings that you manage, because installation writes the settings without
reading the cluster's.

To change only settings, run `aio-upgrade` with the instance's current AIO
release and the new settings. It applies the same extension versions with
those settings and deploys the release's required resources again. Scale
Kit's live tests do not yet cover this route, so review the plan and check
extension provisioning afterward. Keep the current release for a settings
change rather than selecting a newer one.

## Share an instance with other tools

Some settings and resources that `aio-upgrade` writes stay in place when
another tool later manages the instance:

- Each extension that it updates gets `autoUpgradeMinorVersion: false`, as at
  installation, so Azure does not upgrade the extension to a new minor
  version on its own.
- Installation and upgrade to 2610 write the release's `connectors.image.*`
  settings on the AIO extension, as Microsoft's 2610 release templates do.
  These settings select the OPC UA connector version. A later upgrade that
  changes only the extension version keeps them, so the connectors stay at
  that version until the settings change. `aio-upgrade` rewrites them when
  its target release sets them.
- When OPC UA is not disabled, the OPC UA connector template is named
  `azureiotoperationsconnectorforopcua-` followed by four characters derived
  from the instance resource ID, as in Microsoft's release templates. When an
  instance already has a template with that prefix under another name, the
  upgrade adds a second template beside it. Before you upgrade an instance
  that Scale Kit did not install, list its connector templates:

```bash
az rest --method get --url "https://management.azure.com<AIO-instance-resource-ID>/akriConnectorTemplates?api-version=2026-07-01" --query "value[].name" --output tsv
```

## Review and deploy

From the repository root, replace `<site>` with the configured Site:

```bash
siteops -w workspaces/iot-operations plan manifests/aio-upgrade/manifest.yaml -l name=<site>
siteops -w workspaces/iot-operations deploy manifests/aio-upgrade/manifest.yaml -l name=<site>
```

Use the intended Azure identity and permissions for the selected resource
updates. The plan performs local preparation, not an effective RBAC or
assessment of workload health. It lists the `check-upgrade-path` step, and
the check itself runs during deployment. The explicit selector replaces the manifest's
default for the development fleet.

## Outcome and recovery

After the upgrade, observe extension provisioning and AIO workload health.
Then reapply the Site's selected workload definitions through
[aio-resources](../aio-resources/README.md).

The extension update changes cert-manager first when the upgrade includes
it, then the secret store, then AIO, the order that installation uses. When
an earlier extension update fails, the later ones do not run.

An interrupted or failed upgrade can leave partial changes. There is no
general rollback. Read the reported operation outcomes and the release's
recovery guidance before retrying. Use the install manifest for a new
installation, not as a substitute for this upgrade path.
