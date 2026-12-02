// extension-snapshots.bicep
// -------------------------------------------------------------------------------------
// Import-only library: the AIO Arc extension snapshot that both
// resolve-aio-extension.bicep and resolve-extensions.bicep return, so that
// check-upgrade-path, update-extensions and the integration tests read one
// shape whichever step read the extension.
// -------------------------------------------------------------------------------------

import { aioExtensionSuffix } from '../../common/extension-names.bicep'

@export()
@description('Snapshot of the AIO Arc extension. version is the version the extension requests and currentVersion the version it runs, which the upgrade path decision starts from. releaseNamespace is forwarded so the upgrade PUT keeps the namespace that the install stamped.')
func aioExtensionSnapshot(id string, name string, properties object, identity object, clusterResourceId string) object => {
  id: id
  name: name
  extensionType: properties.extensionType
  version: properties.?version ?? ''
  currentVersion: properties.?currentVersion ?? ''
  releaseTrain: properties.?releaseTrain ?? ''
  configurationSettings: properties.?configurationSettings ?? {}
  identity: identity
  releaseNamespace: properties.?scope.?cluster.?releaseNamespace ?? 'azure-iot-operations'
  extensionSuffix: aioExtensionSuffix(clusterResourceId)
}
