// enable-secretsync.bicep
// -------------------------------------------------------------------------------------
// Enables secret synchronization for an Azure IoT Operations instance.
// Mirrors the behavior of `az iot ops secretsync enable`.
//
// All resolved infrastructure values (CL name, cluster name, OIDC issuer, namespace,
// instance properties) are received as parameters, typically via output chaining from
// the resolve-aio step. Shared workspace modules provide naming, role assignment,
// object rendering, and versioned instance updates.
//
// Resources provisioned/managed:
//   1. User-Assigned Managed Identity (idempotent PUT)
//   2. Key Vault with RBAC authorization (idempotent PUT)
//   3. Key Vault role assignments: Key Vault Secrets User + Key Vault Reader, unless
//      skipSecretSyncKeyVaultRoleAssignments, its earlier name skipRoleAssignments, or
//      skipAllRoleAssignments is true
//   4. Federated Identity Credential on the managed identity
//   5. AzureKeyVaultSecretProviderClass (SPC) on the custom location
//   6. IoT Operations instance update: sets defaultSecretProviderClassRef to the SPC
//
// Usage (with siteops output chaining from resolve-aio):
//   The resolve-aio step outputs all required values. The inputs/secretsync.yaml
//   parameter file maps those outputs to this template's parameters.
//
// Usage (standalone):
//   az deployment group create -g <rg> -f enable-secretsync.bicep \
//     -p aioInstanceName=<name> customLocationId=<clId> customLocationName=<cl> \
//        customLocationNamespace=<ns> connectedClusterName=<cluster> \
//        oidcIssuerUrl=<issuer> instanceLocation=<location> \
//        schemaRegistryResourceId=<srId> aioApiVersion=<api-version>
// -------------------------------------------------------------------------------------

// =====================================================================================
// Parameters: resolved infrastructure (from resolve-aio output chaining)
// =====================================================================================

import { aioSecretSyncServiceAccountName } from '../common/extension-names.bicep'
import { spcObjectsYaml as renderSpcObjects } from './spc-objects.bicep'

@description('Name of the existing IoT Operations instance.')
param aioInstanceName string

@description('Full ARM resource ID of the custom location.')
param customLocationId string

@description('Custom location name.')
param customLocationName string

@description('Kubernetes namespace associated with the custom location.')
param customLocationNamespace string

@description('Name of the Arc-connected cluster.')
param connectedClusterName string

@description('OIDC issuer URL for workload identity federation. The federated identity credential uses it exactly as given.')
@minLength(1)
param oidcIssuerUrl string

// =====================================================================================
// Parameters: instance properties (from resolve-aio, forwarded to instance update)
// =====================================================================================

@description('Instance location.')
param instanceLocation string

@description('Instance tags (forwarded to instance update).')
param instanceTags object = {}

@description('Instance identity type (forwarded to instance update).')
param identityType string = 'None'

@description('Instance user-assigned identities map (forwarded to instance update).')
param userAssignedIdentities object = {}

@description('Schema registry resource ID (forwarded to instance update).')
param schemaRegistryResourceId string

@description('ADR namespace resource ID (forwarded to instance update).')
param adrNamespaceResourceId string = ''

@description('Instance features map (forwarded to instance update).')
param features object = {}

@description('Instance description (forwarded to instance update).')
param instanceDescription string = ''

// =====================================================================================
// Parameters: AIO API version (drives update-instance dispatch)
// =====================================================================================

@description('IoT Operations API version for the instance PUT. Must match the version the instance was created with.')
@allowed([
  '2025-10-01'
  '2026-03-01'
  '2026-07-01'
  '2026-10-01'
])
param aioApiVersion string

// =====================================================================================
// Parameters: secret sync configuration
// =====================================================================================

@description('Name for the user-assigned managed identity. Auto-generated if empty.')
param managedIdentityName string = ''

@description('Resource ID of an existing Key Vault. If provided, no Key Vault is created and this one is used instead. Supports cross-resource-group references.')
param existingKeyVaultResourceId string = ''

@description('Name for a new Key Vault. Ignored if existingKeyVaultResourceId is provided. Auto-generated if empty.')
param keyVaultName string = ''

@description('Name override for the Secret Provider Class. Auto-generated if empty.')
param spcName string = ''

@description('Assign neither Key Vault role to the Secret Sync identity. Set true only when it already has Key Vault Secrets User and Key Vault Reader, or equivalent roles, on the vault.')
param skipSecretSyncKeyVaultRoleAssignments bool?

@description('Earlier name of skipSecretSyncKeyVaultRoleAssignments, with the same meaning. Set one of the two.')
param skipRoleAssignments bool?

@description('Create none of the role assignments in this workspace\'s Manifests and samples. Set true when the deployment identity cannot create role assignments. An administrator grants each role afterwards, as Deploy without role assignment rights in the CI/CD setup guide lists.')
param skipAllRoleAssignments bool = false

@description('Key Vault secrets this site synchronizes, the same array the sync step consumes. Both writers derive the Secret Provider Class object list from this one declaration. Leave empty to keep whatever the cluster already has.')
param secrets array = []

@description('Resource ID of the Secret Provider Class the instance is already bound to, chained from the resolve step. Empty on a first install.')
param existingSpcResourceId string = ''

@description('Read the existing Secret Provider Class before writing it. Set false on a site whose instance points at a class that no longer exists, which makes the read fail. Belongs in the site\'s `parameters`, since the chaining file that supplies `existingSpcResourceId` outranks a site value.')
param preserveExistingSpcObjects bool = true

@description('Tags to apply to created resources.')
param tags object = {}

// =====================================================================================
// Variables
// =====================================================================================

var resolvedMiName = !empty(managedIdentityName)
  ? managedIdentityName
  : 'mi-aio-${uniqueString(resourceGroup().id, aioInstanceName)}'

// Key Vault: use existing or create new
var useExistingKv = !empty(existingKeyVaultResourceId)
var kvRgName = useExistingKv ? split(existingKeyVaultResourceId, '/')[4] : resourceGroup().name
var resolvedKvName = useExistingKv
  ? last(split(existingKeyVaultResourceId, '/'))
  : !empty(keyVaultName) ? keyVaultName : 'kvaio${uniqueString(resourceGroup().id, aioInstanceName)}'

var resolvedSpcName = !empty(spcName)
  ? spcName
  : 'spc-ops-${uniqueString(connectedClusterName, resourceGroup().name, aioInstanceName)}'

var fedCredName = 'fc-${uniqueString(connectedClusterName, customLocationName, aioInstanceName)}'

// Site Ops passes the old name under the new one from each Site and parameter file,
// so both names arrive together only from a deployment outside Site Ops or from a
// parameter name that a prior step's output supplies. They must then agree. The
// check runs before the global skip, so a conflict is never hidden by it.
var skipSecretSyncKeyVaultRoles = skipSecretSyncKeyVaultRoleAssignments != null && skipRoleAssignments != null && skipSecretSyncKeyVaultRoleAssignments != skipRoleAssignments
  ? fail('Set skipSecretSyncKeyVaultRoleAssignments or skipRoleAssignments, not both with different values.')
  : skipAllRoleAssignments || (skipSecretSyncKeyVaultRoleAssignments ?? skipRoleAssignments ?? false)

// Kubernetes service account subject for the secret sync controller
var credSubject = 'system:serviceaccount:${customLocationNamespace}:${aioSecretSyncServiceAccountName}'

// =====================================================================================
// Existing Resources
// =====================================================================================

resource customLocation 'Microsoft.ExtendedLocation/customLocations@2021-08-31-preview' existing = {
  name: customLocationName
}

// =====================================================================================
// User-Assigned Managed Identity
//   Idempotent PUT: if an MI with this name already exists, it is confirmed in place.
// =====================================================================================

resource managedIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: resolvedMiName
  location: instanceLocation
  tags: tags
}

// =====================================================================================
// Key Vault
//   Conditional: only created when no existing Key Vault is provided.
//   Idempotent PUT: if a KV with this name already exists in the RG, it is confirmed
//   in place with RBAC authorization enabled.
// =====================================================================================

resource newKeyVault 'Microsoft.KeyVault/vaults@2023-07-01' = if (!useExistingKv) {
  name: resolvedKvName
  location: instanceLocation
  tags: tags
  properties: {
    sku: {
      family: 'A'
      name: 'standard'
    }
    tenantId: tenant().tenantId
    enableRbacAuthorization: true
  }
}

// =====================================================================================
// Key Vault Role Assignments
//   Deployed as a module to support cross-resource-group Key Vaults.
//   The module scope targets the Key Vault's resource group.
// =====================================================================================

module kvRoles './modules/keyvault-roles.bicep' = if (!skipSecretSyncKeyVaultRoles) {
  name: 'kv-roles-${uniqueString(resolvedKvName, aioInstanceName)}'
  scope: resourceGroup(kvRgName)
  params: {
    keyVaultName: resolvedKvName
    principalId: managedIdentity.properties.principalId
  }
  dependsOn: [
    newKeyVault
  ]
}

// =====================================================================================
// Federated Identity Credential
//   Links the MI to the connected cluster's OIDC issuer via the aio-ssc-sa
//   Kubernetes service account, enabling workload identity federation.
// =====================================================================================

resource federatedCredential 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = {
  parent: managedIdentity
  name: fedCredName
  properties: {
    issuer: oidcIssuerUrl
    subject: credSubject
    audiences: [
      'api://AzureADTokenExchange'
    ]
  }
}

// =====================================================================================
// Secret Provider Class (SPC)
//
// `objects` has two writers, this template and sync-secrets.bicep, and an ARM PUT
// replaces whatever it omits. Enablement does not own the field, it avoids destroying
// it: declared secrets win, otherwise keep what the bound class has, otherwise write
// an empty string.
//
// The read is a module because a module carrying `condition: false` is never deployed,
// while an ARM `if()` around a `reference()` evaluates both branches.
// =====================================================================================

var declaredObjects = renderSpcObjects(secrets)
var preserveExistingObjects = preserveExistingSpcObjects && empty(declaredObjects) && !empty(existingSpcResourceId)

// Segment 2 is the subscription and segment 4 the resource group, so the class is read
// from where it lives. Guarded like kvRgName above, so the splits skip an empty id.
var existingSpcSubscriptionId = preserveExistingObjects ? split(existingSpcResourceId, '/')[2] : subscription().subscriptionId
var existingSpcRgName = preserveExistingObjects ? split(existingSpcResourceId, '/')[4] : resourceGroup().name
var existingSpcName = preserveExistingObjects ? last(split(existingSpcResourceId, '/')) : ''

module readExistingObjects './modules/read-spc-objects.bicep' = if (preserveExistingObjects) {
  name: 'read-spc-objects-${uniqueString(aioInstanceName)}'
  scope: resourceGroup(existingSpcSubscriptionId, existingSpcRgName)
  params: {
    spcName: existingSpcName
  }
}

var spcObjects = preserveExistingObjects ? readExistingObjects!.outputs.objects : declaredObjects

resource spc 'Microsoft.SecretSyncController/azureKeyVaultSecretProviderClasses@2024-08-21-preview' = {
  name: resolvedSpcName
  location: instanceLocation
  extendedLocation: {
    name: customLocation.id
    type: 'CustomLocation'
  }
  tags: tags
  // `properties` stays an object literal with per-property expressions. Building
  // it with `union()` makes the whole object one expression, and ARM cannot
  // evaluate that before preflight when it reads a resource or a module output,
  // so the resource provider receives the unevaluated string and rejects it.
  properties: {
    clientId: managedIdentity.properties.clientId
    keyvaultName: resolvedKvName
    tenantId: tenant().tenantId
    objects: spcObjects
  }
  dependsOn: [
    federatedCredential
    newKeyVault
    kvRoles
  ]
}

// =====================================================================================
// Instance Update
//   Dispatched via ../aio/modules/update-instance.bicep (the shared UPDATE primitive
//   for Microsoft.IoTOperations/instances) to the correct API-versioned module based
//   on aioApiVersion. All known writable properties for the pinned API version are
//   forwarded to prevent data loss.
// =====================================================================================

module instanceUpdate '../aio/modules/update-instance.bicep' = {
  name: 'update-instance-spc-${uniqueString(aioInstanceName, spc.id)}'
  params: {
    aioApiVersion: aioApiVersion
    instanceName: aioInstanceName
    instanceLocation: instanceLocation
    extendedLocationName: customLocationId
    instanceTags: instanceTags
    identityType: identityType
    userAssignedIdentities: userAssignedIdentities
    schemaRegistryResourceId: schemaRegistryResourceId
    adrNamespaceResourceId: adrNamespaceResourceId
    features: features
    instanceDescription: instanceDescription
    spcResourceId: spc.id
  }
}

// =====================================================================================
// Outputs
// =====================================================================================

@description('Resource ID of the created Secret Provider Class.')
output spcResourceId string = spc.id

@description('Name of the created Secret Provider Class.')
output spcResourceName string = spc.name

@description('Principal ID of the managed identity.')
output managedIdentityPrincipalId string = managedIdentity.properties.principalId

@description('Client ID of the managed identity.')
output managedIdentityClientId string = managedIdentity.properties.clientId

@description('Resource ID of the managed identity.')
output managedIdentityResourceId string = managedIdentity.id

@description('Name of the Key Vault.')
output keyVaultName string = resolvedKvName

@description('Resource ID of the Key Vault.')
output keyVaultResourceId string = useExistingKv ? existingKeyVaultResourceId : newKeyVault!.id

@description('Name of the federated identity credential.')
output federatedCredentialName string = fedCredName
