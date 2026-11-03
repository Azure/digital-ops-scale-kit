// upgrade-identity.bicep
// -------------------------------------------------------------------------------------
// Import-only library: checks that the AIO extension aio-upgrade read is the
// instance's own, through the full resource IDs that resolve-aio-extension
// reports.
//
// resolve-aio-extension reads the custom location, the cluster and the AIO
// extension by name in the Site's subscription and resource group, because a
// Bicep lookup needs a scope that is known when the deployment starts. An ID
// that names a resource elsewhere could lead it to a same-named resource
// there. These functions compare full IDs without regard to case, as ARM
// compares them:
//   the instance's extendedLocation.name   equals the custom location read
//   the custom location's hostResourceId   equals the cluster read
//   the AIO extension read                 is an extension of that cluster, of
//                                          type microsoft.iotoperations, that
//                                          the custom location lists in its
//                                          clusterExtensionIds
// aio-upgrade supports no instance whose custom location or host cluster is
// in another subscription or resource group.
// -------------------------------------------------------------------------------------

@export()
@description('Why a full ID that a resource names is not the resource read in the Site\'s subscription and resource group, or empty when it is.')
func outsideSite(what string, named string, read string) string =>
  toLower(named) == toLower(read)
    ? ''
    : 'The ${what} is ${named}, which is not ${read} in the Site\'s subscription and resource group. ${supported()}'

@export()
@description('Why the extension that resolve-aio-extension read is not the instance\'s own AIO extension, or empty when it is. The identity holds customLocationId, customLocationReadId, hostResourceId, clusterId, clusterExtensionIds, extensionId and extensionType.')
func identityProblem(identity object) string =>
  join(take(filter([
    outsideSite('instance\'s custom location', identity.customLocationId, identity.customLocationReadId)
    outsideSite('custom location\'s host cluster', identity.hostResourceId, identity.clusterId)
    isExtensionOf(identity.extensionId, '${toLower(identity.clusterId)}/providers/microsoft.kubernetesconfiguration/extensions/')
      ? ''
      : 'The AIO extension ${identity.extensionId} is not an extension of the cluster ${identity.clusterId}. ${supported()}'
    toLower(identity.extensionType) == 'microsoft.iotoperations'
      ? ''
      : 'The extension ${identity.extensionId} has the type ${identity.extensionType}, not microsoft.iotoperations. ${supported()}'
    !empty(filter(identity.clusterExtensionIds, member => toLower(member) == toLower(identity.extensionId)))
      ? ''
      : 'The custom location ${identity.customLocationId} does not list the AIO extension ${identity.extensionId} among its cluster extensions. ${supported()}'
  ], problem => !empty(problem)), 1), '')

func supported() string =>
  'aio-upgrade supports an instance whose custom location, host cluster and AIO extension are in the Site\'s subscription and resource group, with the extension listed by the custom location.'

// An extension of the cluster has an ID of the cluster's lowercased ID and the
// extensions provider path, the prefix, then one name.
func isExtensionOf(extensionId string, prefix string) bool =>
  startsWith(toLower(extensionId), prefix) && length(extensionId) > length(prefix) && !contains(substring(extensionId, length(prefix)), '/')
