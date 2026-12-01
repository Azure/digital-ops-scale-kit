// resolve-aio-extension.bicep
// -------------------------------------------------------------------------------------
// Read-only: finds the AIO Arc extension that aio-upgrade checks and updates,
// through the instance's custom location and the cluster that hosts it, and
// returns the snapshot that check-upgrade-path and update-extensions decide on.
// It also reads the instance's default broker, whose backend redundancy factor
// check-upgrade-path needs, because a single replica cannot upgrade.
//
// The instance read uses one API version, chosen deliberately and never the
// target AIO release's. check-upgrade-path therefore decides before
// resolve-aio reads the instance at the target's API version, and a read that
// the target's API generation cannot serve cannot hide a refusal. The chosen
// version, 2026-07-01, was the newest this content supported when it was
// chosen. It stays as a bridge for 2026-10-01, which adds only the instance
// SKU and a dataflow graph setting that this read does not use, and AIO 1.5.45
// still serves 2026-07-01. A 2610 source is therefore read at an older API
// version than its own, and every other known source at its own or a newer
// one. Content that adds an aioApiVersion decides this pin again, and
// tests/workspace/test_aio_upgrade_paths.py records the API versions it was
// chosen against.
//
// The broker read uses the same API version, for the same reason. The
// instance's own API version is not known before the extension is read, and
// the backend redundancy factor has the same shape in every API version this
// content supports. A read writes nothing through the custom location.
//
// It reads the instance, its default broker, its custom location and the AIO
// extension, and none of the dependency extensions, which resolve-extensions
// reads after the check.
//
// The custom location, cluster and extension reads are lookups by name in the
// Site's subscription and resource group. The step fails before it reads a
// custom location or cluster that a full ID names elsewhere, so it never reads
// a same-named one in the Site's resource group, and reports the full IDs for
// check-upgrade-path to verify with upgrade-identity.bicep.
// -------------------------------------------------------------------------------------

import { outsideSite } from 'upgrade-identity.bicep'

@description('Name of the existing IoT Operations instance.')
param aioInstanceName string

resource instance 'Microsoft.IoTOperations/instances@2026-07-01' existing = {
  name: aioInstanceName
}

// Azure IoT Operations names its only broker `default`.
resource broker 'Microsoft.IoTOperations/instances/brokers@2026-07-01' existing = {
  parent: instance
  name: 'default'
}

var locationOutsideSite = outsideSite(
  'instance\'s custom location',
  instance.extendedLocation.name,
  resourceId('Microsoft.ExtendedLocation/customLocations', last(split(instance.extendedLocation.name, '/')))
)

module customLocation '../../common/modules/resolve-custom-location.bicep' = {
  name: 'aio-extension-cl-${uniqueString(aioInstanceName)}'
  params: {
    customLocationResourceId: empty(locationOutsideSite) ? instance.extendedLocation.name : fail(locationOutsideSite)
  }
}

var hostResourceId = customLocation.outputs.hostResourceId
var hostOutsideSite = outsideSite(
  'custom location\'s host cluster',
  hostResourceId,
  resourceId('Microsoft.Kubernetes/connectedClusters', last(split(hostResourceId, '/')))
)

module extension 'modules/read-aio-extension.bicep' = {
  name: 'aio-extension-${uniqueString(aioInstanceName)}'
  params: {
    connectedClusterName: empty(hostOutsideSite) ? last(split(hostResourceId, '/')) : fail(hostOutsideSite)
  }
}

@description('Name of the Arc-connected cluster that hosts the instance, from its custom location.')
output connectedClusterName string = extension.outputs.connectedClusterName

@description('Full ARM resource ID of that cluster, from which the AIO Arc extension name is derived as the install derived it.')
output connectedClusterResourceId string = extension.outputs.connectedClusterResourceId

@description('AIO Arc extension snapshot, in the shape of resolve-extensions.outputs.aio. currentVersion is the version it runs and version the version it requests.')
output aio object = extension.outputs.aio

@description('The full IDs that check-upgrade-path verifies: those the instance and its custom location name, those this step read, the custom location\'s cluster extensions and the AIO extension\'s type.')
output identity object = {
  instanceId: instance.id
  customLocationId: instance.extendedLocation.name
  customLocationReadId: customLocation.outputs.id
  hostResourceId: hostResourceId
  clusterId: extension.outputs.connectedClusterResourceId
  clusterExtensionIds: customLocation.outputs.clusterExtensionIds
  extensionId: extension.outputs.aio.id
  extensionType: extension.outputs.aio.extensionType
}

@description('Default broker snapshot. redundancyFactor is its backend redundancy factor, null when the broker reports none.')
output broker object = {
  name: broker.name
  redundancyFactor: broker.properties.?cardinality.?backendChain.?redundancyFactor
}
