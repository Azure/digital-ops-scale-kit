// read-aio-extension.bicep
// -------------------------------------------------------------------------------------
// Module of resolve-aio-extension.bicep: reads the AIO Arc extension on a
// connected cluster in this resource group. The module boundary turns the
// cluster name, which the caller reads from a custom location, into a
// parameter, which the `existing` lookups need.
//
// The extension name is derived from the cluster resource ID with the deriver
// that the install path and resolve-extensions.bicep use.
// -------------------------------------------------------------------------------------

import { aioExtensionName } from '../../../common/extension-names.bicep'
import { aioExtensionSnapshot } from '../extension-snapshots.bicep'

@description('Name of the Arc-connected cluster that hosts the AIO instance.')
param connectedClusterName string

resource cluster 'Microsoft.Kubernetes/connectedClusters@2024-07-15-preview' existing = {
  name: connectedClusterName
}

resource aioExtension 'Microsoft.KubernetesConfiguration/extensions@2023-05-01' existing = {
  scope: cluster
  name: aioExtensionName(cluster.id)
}

@description('Connected cluster name.')
output connectedClusterName string = cluster.name

@description('Full ARM resource ID of the connected cluster.')
output connectedClusterResourceId string = cluster.id

@description('AIO Arc extension snapshot.')
output aio object = aioExtensionSnapshot(
  aioExtension.id,
  aioExtension.name,
  aioExtension.properties,
  aioExtension.?identity ?? { type: 'None' },
  cluster.id
)
