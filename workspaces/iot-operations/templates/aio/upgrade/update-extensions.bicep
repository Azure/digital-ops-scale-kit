// update-extensions.bicep
// -------------------------------------------------------------------------------------
// Bumps Arc extension versions for AIO, secret-store, and conditionally cert-manager
// while preserving each extension's existing configurationSettings, releaseTrain, and
// identity. Inputs are typically chained from `resolve-extensions.bicep` outputs.
//
// Per-extension target inputs (`<ext>TargetVersion`, `<ext>TargetTrain`,
// `<ext>ConfigurationOverrides`) are all optional. Empty target version = no bump
// for that extension (the resolved current version is preserved on PUT, which is a
// no-op idempotent re-PUT). Empty train = preserve resolved train.
// configurationOverrides are unioned over the existing configurationSettings so
// the PUT cannot wipe operator state.
//
// cert-manager is gated by `enableCertManager`. When false, no cert-manager PUT
// is emitted and the existing extension is left untouched.
//
// `Microsoft.KubernetesConfiguration/extensions@2023-05-01` is fixed across the
// current release configurations and is not driven by the AIO API version dispatcher.
//
// `union(existing, overrides)` is additive only. This template cannot remove or
// rename an existing configurationSettings key. A release requiring that schema
// migration is unsupported by this update path.
//
// IMPORTANT: `scope.cluster.releaseNamespace` handling is per-extension:
//   - AIO: install path parameterizes `releaseNamespace: clusterNamespace` (default
//     `azure-iot-operations` but overridable). The upgrade PUT MUST forward whatever
//     the install stamped to avoid a full-replace dropping the field. Snapshotted
//     in resolve-extensions and forwarded as `aio.releaseNamespace` below.
//   - secret-store: install path does NOT set `scope` (lets the RP default apply).
//     The upgrade PUT mirrors the install by omitting `scope` entirely.
//   - cert-manager: install path hardcodes `'cert-manager'`. The PUT below hardcodes
//     the same value rather than reading from the snapshot. ARM treats
//     `releaseNamespace` as immutable post-create, so the hardcode is functionally
//     equivalent for scalekit-managed installs and avoids a snapshot field for a
//     value scalekit owns. If Microsoft ever changes the default cert-manager
//     namespace, both install and this template must be updated together.
//
// Upgrade path: before any write, the effective AIO target passes the same
// decision as the check-upgrade-path step (upgrade-path.bicep), from the
// installed `aio.currentVersion`. In aio-upgrade, `aioVersion` and `aioTrain`
// are chained from that step's checked target, and `checkedAioVersion` and
// `checkedAioTrain` record it. A step parameter file that outranks the
// chained target so that this step would apply another version or train
// fails this deployment, so both steps decide on one extension snapshot and
// one target. A refused version change fails it too, and every extension PUT
// below reads a guarded value, so none of them runs. An empty target keeps the
// installed version, and is refused when that version is unreadable or an
// earlier change did not complete. The `warnings` output reports what this
// decision found and the early check did not. Without a checked target, as
// in custom content that runs no check, this step decides alone.
// -------------------------------------------------------------------------------------

import { preserved, targetDecision, upgradePaths } from 'upgrade-path.bicep'

// =====================================================================================
// Parameters: connected cluster + resolved snapshots (from resolve-extensions chaining)
// =====================================================================================

@description('Name of the Arc-connected cluster hosting the AIO instance.')
param connectedClusterName string

@description('AIO extension snapshot from resolve-aio-extension.outputs.aio, the snapshot that check-upgrade-path decided on. Carries name, version, currentVersion, releaseTrain, configurationSettings, identityType.')
param aio object

@description('Secret store extension snapshot from resolve-extensions.outputs.secretStore.')
#disable-next-line secure-secrets-in-params
param secretStore object

@description('cert-manager extension snapshot from resolve-extensions.outputs.certManager. Ignored when enableCertManager is false.')
param certManager object

@description('Whether scalekit owns cert-manager on this cluster. Sourced from `site.properties.deployOptions.enableCertManager`. False skips the cert-manager extension PUT and assumes cert-manager is externally managed.')
param enableCertManager bool

@description('Warnings the check-upgrade-path step already reported, from its `warnings` output. The `warnings` output of this step leaves them out.')
param pathCheckWarnings array = []

@description('AIO version that check-upgrade-path checked, from its targetVersion output. When set, this step fails before any write if it would apply another AIO version or train. Empty when no check ran.')
param checkedAioVersion string = ''

@description('AIO release train that check-upgrade-path checked, from its targetTrain output. Compared without regard to case.')
param checkedAioTrain string = ''

// =====================================================================================
// Parameters: target versions. All optional. Empty = preserve resolved.
// Names mirror the keys in `parameters/aio-releases/<release>.yaml` so the release config
// can be wired in directly via the manifest's `parameters:` list (same source the
// install path consumes).
// =====================================================================================

@description('Target version for the AIO Arc extension. In aio-upgrade, chained from check-upgrade-path.outputs.targetVersion, and a parameter file on this step that changes it stops the step. Empty keeps the installed version.')
param aioVersion string = ''

@description('Target release train for the AIO Arc extension. In aio-upgrade, chained from check-upgrade-path.outputs.targetTrain, and a parameter file on this step that changes it stops the step. Empty preserves the resolved current train.')
param aioTrain string = ''

@description('IoT Operations API version for release-specific extension configuration defaults.')
@allowed([
  '2025-10-01'
  '2026-03-01'
  '2026-07-01'
  '2026-10-01'
])
param aioApiVersion string

@description('Configuration overrides to merge over the AIO extension\'s existing configurationSettings on PUT. Empty preserves config exactly.')
param aioConfigurationOverrides object = {}

@description('Release-owned AIO settings that distinguish releases sharing an ARM API generation.')
param aioReleaseConfiguration object = {}

@description('Target version for the secret store Arc extension. Empty preserves the resolved current version.')
#disable-next-line secure-secrets-in-params
param secretStoreVersion string = ''

@description('Target release train for the secret store Arc extension. Empty preserves the resolved current train.')
#disable-next-line secure-secrets-in-params
param secretStoreTrain string = ''

@description('Configuration overrides to merge over the secret store extension\'s existing configurationSettings on PUT.')
#disable-next-line secure-secrets-in-params
param secretStoreConfigurationOverrides object = {}

@description('Target version for the cert-manager Arc extension. Ignored when enableCertManager is false. Empty preserves the resolved current version.')
param certManagerVersion string = ''

@description('Target release train for the cert-manager Arc extension. Ignored when enableCertManager is false. Empty preserves the resolved current train.')
param certManagerTrain string = ''

@description('Configuration overrides to merge over the cert-manager extension\'s existing configurationSettings on PUT. Ignored when enableCertManager is false.')
param certManagerConfigurationOverrides object = {}

// =====================================================================================
// Effective values: empty target preserves the resolved current value.
// =====================================================================================

var installedAioVersion = aio.?currentVersion ?? ''
var effectiveAioVersion = preserved(aioVersion, installedAioVersion)
var effectiveAioTrain = preserved(aioTrain, aio.releaseTrain)
var releaseExtensionConfiguration = aioReleaseConfiguration.?extension ?? {}
var releaseAioConfigurationOverrides = releaseExtensionConfiguration.?configurationOverrides ?? {}
// The subject name is part of every generation from 2026-07-01. On 2026-03-01 a release opts in.
var configureSecurityPkiSubjectName = contains(['2026-07-01', '2026-10-01'], aioApiVersion) || bool(releaseExtensionConfiguration.?securityPkiSubjectName ?? false)
var configureWasmGraphControllerMqttTrust = bool(releaseExtensionConfiguration.?wasmGraphControllerMqttTrust ?? false)

var aioTrustSource = contains(aio.configurationSettings, 'trustSource')
  ? string(aio.configurationSettings.trustSource)
  : 'SelfSigned'
var aioTrustConfigMap = aioTrustSource == 'CustomerManaged'
  ? string(aio.configurationSettings['trustBundleSettings.configMap.name'])
  : '${aio.releaseNamespace}-aio-ca-trust-bundle'
var aioTrustConfigMapKey = aioTrustSource == 'CustomerManaged'
  ? string(aio.configurationSettings['trustBundleSettings.configMap.key'])
  : 'ca.crt'

// These values depend on the cluster-derived extension suffix, so they cannot
// live as static release-YAML overrides. Add only missing keys to preserve
// operator-customized values on subsequent applies.
var aioApplicationUriDefault = aioApiVersion == '2025-10-01'
  ? {}
  : contains(aio.configurationSettings, 'connectors.values.securityPki.applicationUri')
    ? {}
    : {
        'connectors.values.securityPki.applicationUri': 'urn:microsoft.com:aio:opc:ua:broker:${aio.extensionSuffix}'
      }
var aioSubjectNameDefault = !configureSecurityPkiSubjectName
  ? {}
  : contains(aio.configurationSettings, 'connectors.values.securityPki.subjectName')
    ? {}
    : {
        'connectors.values.securityPki.subjectName': 'CN=aio-opc-opcuabroker-${aio.extensionSuffix}'
      }
var aioApiConfigurationDefaults = union(
  aioApplicationUriDefault,
  aioSubjectNameDefault
)

var aioReleaseConfigurationDefaults = !configureWasmGraphControllerMqttTrust
  ? {}
  : union(
      contains(aio.configurationSettings, 'dataFlows.values.wasmGraphController.mqttBroker.caCertConfigMapRef')
        ? {}
        : {
            'dataFlows.values.wasmGraphController.mqttBroker.caCertConfigMapRef': aioTrustConfigMap
          },
      contains(aio.configurationSettings, 'dataFlows.values.wasmGraphController.mqttBroker.caCertFileName')
        ? {}
        : {
            'dataFlows.values.wasmGraphController.mqttBroker.caCertFileName': aioTrustConfigMapKey
          }
    )

var effectiveSecretStoreVersion = !empty(secretStoreVersion) ? secretStoreVersion : secretStore.version
var effectiveSecretStoreTrain = !empty(secretStoreTrain) ? secretStoreTrain : secretStore.releaseTrain

var effectiveCertManagerVersion = !empty(certManagerVersion) ? certManagerVersion : certManager.version
var effectiveCertManagerTrain = !empty(certManagerTrain) ? certManagerTrain : certManager.releaseTrain

// =====================================================================================
// Upgrade path guard: each PUT reads its version through the decision.
// =====================================================================================

var upgradePath = targetDecision(installedAioVersion, aio.releaseTrain, aio.version, aioVersion, aioTrain, upgradePaths)

// A parameter file on this step that outranks the chained target would apply a
// target that check-upgrade-path did not decide on, so this step stops instead.
var appliesCheckedTarget = empty(checkedAioVersion) || (effectiveAioVersion == checkedAioVersion && toLower(effectiveAioTrain) == toLower(checkedAioTrain))
var uncheckedTarget = 'update-extensions would apply AIO ${effectiveAioVersion}${onTrain(effectiveAioTrain)}, but check-upgrade-path checked AIO ${checkedAioVersion}${onTrain(checkedAioTrain)}. Set the AIO target on the Site, or on the check-upgrade-path step in custom content, not on update-extensions.'
var upgradeRefused = !appliesCheckedTarget || upgradePath.status == 'refused'
var refusal = appliesCheckedTarget ? upgradePath.message : uncheckedTarget
var guardedAioVersion = upgradeRefused ? fail(refusal) : effectiveAioVersion
var guardedSecretStoreVersion = upgradeRefused ? fail(refusal) : effectiveSecretStoreVersion
var guardedCertManagerVersion = upgradeRefused ? fail(refusal) : effectiveCertManagerVersion

func onTrain(train string) string => empty(train) ? '' : ' on the ${train} train'

// The early check reports what it saw. This step adds only what it did not,
// such as its decision in custom content that runs no check.
var pathCheckMessages = map(pathCheckWarnings, warning => warning.message)
var upgradePathWarnings = filter(upgradePath.warnings, warning => !contains(pathCheckMessages, warning.message))

// =====================================================================================
// Cluster reference (extensions are scoped to the connected cluster).
// =====================================================================================

resource cluster 'Microsoft.Kubernetes/connectedClusters@2024-07-15-preview' existing = {
  name: connectedClusterName
}

// =====================================================================================
// AIO Extension: PUT with target version, preserving config + identity.
// =====================================================================================

resource aioExtensionUpdate 'Microsoft.KubernetesConfiguration/extensions@2023-05-01' = {
  scope: cluster
  name: aio.name
  identity: aio.identity
  properties: {
    extensionType: aio.extensionType
    version: guardedAioVersion
    releaseTrain: effectiveAioTrain
    autoUpgradeMinorVersion: false
    scope: {
      cluster: {
        releaseNamespace: aio.releaseNamespace
      }
    }
    configurationSettings: union(
      aio.configurationSettings,
      aioApiConfigurationDefaults,
      releaseAioConfigurationOverrides,
      aioReleaseConfigurationDefaults,
      aioConfigurationOverrides
    )
  }
  // AIO updates last, after cert-manager and the secret store, the order that
  // installation uses. AIO reconciles against cert-manager CRDs and webhooks, so
  // it must not upgrade while cert-manager is mid-upgrade. When the step does not
  // update cert-manager, ARM removes that resource from the dependencies.
  dependsOn: [certManagerExtensionUpdate, secretStoreExtensionUpdate]
}

// =====================================================================================
// Secret Store Extension: PUT with target version, preserving config + identity.
// =====================================================================================

resource secretStoreExtensionUpdate 'Microsoft.KubernetesConfiguration/extensions@2023-05-01' = {
  scope: cluster
  name: secretStore.name
  identity: secretStore.identity
  properties: {
    extensionType: secretStore.extensionType
    version: guardedSecretStoreVersion
    releaseTrain: effectiveSecretStoreTrain
    autoUpgradeMinorVersion: false
    // union() preserves existing keys and overlays overrides. Keys removed in
    // newer schemas are not pruned, so they accumulate across multi-hop upgrades.
    configurationSettings: union(secretStore.configurationSettings, secretStoreConfigurationOverrides)
  }
  // Conditional dependency must stay in sync with the `if (enableCertManager)`
  // guard on certManagerExtensionUpdate below.
  dependsOn: enableCertManager ? [certManagerExtensionUpdate] : []
}

// =====================================================================================
// cert-manager Extension: conditional PUT only when present on the cluster.
// =====================================================================================

resource certManagerExtensionUpdate 'Microsoft.KubernetesConfiguration/extensions@2023-05-01' = if (enableCertManager) {
  scope: cluster
  name: certManager.name
  identity: certManager.identity
  properties: {
    extensionType: certManager.extensionType
    version: guardedCertManagerVersion
    releaseTrain: effectiveCertManagerTrain
    autoUpgradeMinorVersion: false
    scope: {
      cluster: {
        releaseNamespace: 'cert-manager'
      }
    }
    configurationSettings: union(certManager.configurationSettings, certManagerConfigurationOverrides)
  }
}

// =====================================================================================
// Outputs: post-upgrade state, useful for E2E/integration assertions.
// =====================================================================================

@description('Resource ID of the (updated) AIO Arc extension.')
output aioExtensionId string = aioExtensionUpdate.id

@description('Resource ID of the updated secret store Arc extension.')
output secretStoreExtensionId string = secretStoreExtensionUpdate.id

@description('Resource ID of the (updated) cert-manager Arc extension. Empty when enableCertManager is false.')
output certManagerExtensionId string = enableCertManager ? certManagerExtensionUpdate!.id : ''

@description('Effective version applied to the AIO Arc extension.')
output aioVersionApplied string = effectiveAioVersion

@description('Warnings for Site Ops to show: what the upgrade path decision found that check-upgrade-path did not report.')
output warnings array = upgradePathWarnings

@description('IoT Operations API version whose release defaults were applied.')
output aioApiVersionApplied string = aioApiVersion

@description('Effective version applied to the secret store Arc extension.')
output secretStoreVersionApplied string = effectiveSecretStoreVersion

@description('Effective version applied to the cert-manager Arc extension. Empty when enableCertManager is false.')
output certManagerVersionApplied string = enableCertManager ? effectiveCertManagerVersion : ''

@description('Post-PUT snapshot of the AIO Arc extension, mirroring `resolve-extensions.outputs.aio`. Fields reflect ARM\'s returned state after the PUT. Excludes `configurationProtectedSettings` (write-only, returned masked).')
output aioPostUpdate object = {
  id: aioExtensionUpdate.id
  name: aioExtensionUpdate.name
  extensionType: aioExtensionUpdate.properties.extensionType
  version: aioExtensionUpdate.properties.?version ?? ''
  currentVersion: aioExtensionUpdate.properties.?currentVersion ?? ''
  releaseTrain: aioExtensionUpdate.properties.?releaseTrain ?? ''
  configurationSettings: aioExtensionUpdate.properties.?configurationSettings ?? {}
  identity: aioExtensionUpdate.?identity ?? { type: 'None' }
  releaseNamespace: aioExtensionUpdate.properties.?scope.?cluster.?releaseNamespace ?? 'azure-iot-operations'
  extensionSuffix: aio.extensionSuffix
}

@description('Post-PUT snapshot of the secret store Arc extension, mirroring `resolve-extensions.outputs.secretStore`. `releaseNamespace` is omitted because the install path does not set scope.cluster.releaseNamespace and the upgrade mirrors that. Excludes `configurationProtectedSettings` (write-only, returned masked).')
#disable-next-line outputs-should-not-contain-secrets
output secretStorePostUpdate object = {
  id: secretStoreExtensionUpdate.id
  name: secretStoreExtensionUpdate.name
  extensionType: secretStoreExtensionUpdate.properties.extensionType
  version: secretStoreExtensionUpdate.properties.?version ?? ''
  releaseTrain: secretStoreExtensionUpdate.properties.?releaseTrain ?? ''
  configurationSettings: secretStoreExtensionUpdate.properties.?configurationSettings ?? {}
  identity: secretStoreExtensionUpdate.?identity ?? { type: 'None' }
}

@description('Post-PUT snapshot of the cert-manager Arc extension, mirroring `resolve-extensions.outputs.certManager`. Populated when enableCertManager is true, otherwise zero-valued (id is empty) so consumers can skip on the same signal as resolve. Excludes `configurationProtectedSettings` (write-only, returned masked).')
output certManagerPostUpdate object = enableCertManager
  ? {
      id: certManagerExtensionUpdate!.id
      name: certManagerExtensionUpdate!.name
      extensionType: certManagerExtensionUpdate!.properties.extensionType
      version: certManagerExtensionUpdate!.properties.?version ?? ''
      releaseTrain: certManagerExtensionUpdate!.properties.?releaseTrain ?? ''
      configurationSettings: certManagerExtensionUpdate!.properties.?configurationSettings ?? {}
      identity: certManagerExtensionUpdate!.?identity ?? { type: 'None' }
      releaseNamespace: certManagerExtensionUpdate!.properties.?scope.?cluster.?releaseNamespace ?? 'cert-manager'
    }
  : {
      id: ''
      name: ''
      extensionType: ''
      version: ''
      releaseTrain: ''
      configurationSettings: {}
      identity: { type: 'None' }
      releaseNamespace: ''
    }
