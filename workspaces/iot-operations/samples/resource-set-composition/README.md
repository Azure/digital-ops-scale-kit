# resource-set-composition

This sample shows how a fleet composes provider resources without
copying them into one declaration file. The `catalog-composition` Site inherits
its device selections from `sites/shared/catalog-composition.yaml`, then adds
independent asset and dataflow selections:

```text
shared/catalog-composition.yaml
  devices
    composition-opc-ua
    external-opc-ua-device

catalog-composition.yaml
  assets
    composition-oven-assets
    boiler-assets
    external-oven-assets
  dataflows
    shared-mqtt-endpoint
    shared-dataflow-profile
    advanced-routing
```

The composition demonstrates:

- `composition-oven-assets` and `boiler-assets` sharing the managed
  `composition-opc-ua` device
- `external-oven-assets` consuming `external-opc-ua`, which a Bicep step owns
  and `_siteops.external` asserts
- a dataflow resolving its `profileRef` and destination `endpointRef` from two
  separately selected sets
- Site inheritance and source provenance in the local deployment plan
- three selected resource areas deployed through two ordered families

The boiler telemetry nodes follow the OPC PLC boiler simulation used by
[Azure-Samples/explore-iot-operations](https://github.com/Azure-Samples/explore-iot-operations/blob/main/samples/process-control/boiler-simulation.bicep).

## Prerequisites

- AIO is installed on the cluster. The committed sample Site uses
  AIO release `2609`.
- cert-manager is enabled because the simulator creates a local certificate.
- Arc Cluster Connect is enabled.
- The deployment identity has Kubernetes permission to create Deployments,
  Services, Issuers, Certificates, Secrets, Jobs, ConfigMaps,
  ServiceAccounts, Roles, and RoleBindings in `azure-iot-operations`. See
  [Kubernetes RBAC for Arc proxy operations](../../../../docs/ci-cd-setup.md#kubernetes-rbac-for-arc-proxy-operations).

## Prepare the Site

Create `workspaces/iot-operations/sites.local/catalog-composition.yaml`:

```yaml
apiVersion: siteops/v1
kind: Site
name: catalog-composition
subscription: "<subscription-id>"
resourceGroup: "<resource-group>"
location: "<target-location>"
parameters:
  clusterName: "<arc-cluster-name>"
```

Deploy AIO on this Site first:

```bash
siteops -w workspaces/iot-operations \
  deploy manifests/aio-install/manifest.yaml -l name=catalog-composition
```

The committed Site uses `environment=sample`, which keeps it out of ordinary
development fleet deployments. In the GitHub Actions or Azure Pipelines
deployment UI, select the `dev` environment. The workflow uses that environment
for credentials and approvals and adds the sample selector automatically.

The advanced manifest applies the included OPC PLC simulator and creates
`external-opc-ua` through its own Bicep step before the catalog steps run. The
simulator manifest is adapted from a pinned upstream commit, as
`upstream-files.yaml` records, and pins every container image by a digest that
covers all architectures. The simulator has resource requests, and it becomes
Ready only once its OPC UA port accepts connections. The device is external to
the catalog even though the sample owns its lifecycle. An external assertion
validates the declared identity and expected endpoint shape during
composition. It does not query Azure to prove that the device currently
exists.

`external-provider.bicep` pins the oldest supported Device Registry API, which
is the workspace policy for Bicep that a sample owns. The assets that the
catalog manages continue to follow the API generation selected by the Site's
AIO release. This example deliberately spans two lifecycles: the external assertion binds by
provider identity and endpoint shape rather than requiring both owners to use
one deployment template or API version.

## Review the composition

```bash
siteops -w workspaces/iot-operations \
  plan samples/resource-set-composition/manifest.yaml --describe
```

The local plan identifies which Site file selected each source, distinguishes
managed resources from the external device assertion, and shows the resolved
asset, endpoint, and profile references.

## Deploy and exercise the result

```bash
siteops -w workspaces/iot-operations \
  deploy samples/resource-set-composition/manifest.yaml
```

The two managed assets publish to:

```text
azure-iot-operations/data/catalog-composition/resource-set-composition/oven
azure-iot-operations/data/catalog-composition/resource-set-composition/boiler
```

The externally connected oven publishes to:

```text
azure-iot-operations/data/catalog-composition/resource-set-composition/external-oven
```

The composed dataflow preserves each source topic under:

```text
catalog/catalog-composition/azure-iot-operations/data/catalog-composition/resource-set-composition/oven
catalog/catalog-composition/azure-iot-operations/data/catalog-composition/resource-set-composition/boiler
catalog/catalog-composition/azure-iot-operations/data/catalog-composition/resource-set-composition/external-oven
```

Use an MQTT client in the cluster to observe those topics. The boiler asset also
demonstrates OPC UA node identifiers from the simulator's boiler model.

The `resource-set-samples` value of the `tests` input in the
[E2E workflow](../../../../docs/e2e-testing.md) automates this proof on a fresh
cluster. It waits for the simulator trust job, checks the projected device,
asset, endpoint, profile, and dataflow resources, and waits for dataflow health
where the API reports it. Two checks follow, each with its own MQTT client pod.
The telemetry check watches each asset's topic for a nonempty message other
than the test's own probe messages. Once its subscription is acknowledged, the
route check publishes a nonce unique to the run and the asset to each asset's
topic and watches the asset's routed topic for that nonce. A check passes only
when the broker granted its subscriptions and it saw every asset. Otherwise its
report gives each asset as seen, as not observed over the subscription interval
the probe measured, or as not assessed with the reason, and the route check also
counts the probe messages the broker acknowledged in time to be observed. On
the cluster, inspect the named asset's status and the connector and dataflow
pods.

## Remove the sample

Deselecting a resource set stops applying it and does not delete resources.
Delete catalog resources explicitly, in dependency order:

```bash
az resource delete --ids \
  <catalog-routing-dataflow-id> \
  <catalog-mqtt-out-endpoint-id> \
  <catalog-profile-id> \
  <composition-oven-asset-id> \
  <composition-boiler-asset-id> \
  <composition-external-oven-asset-id> \
  <composition-opc-ua-device-id> \
  <external-opc-ua-device-id>

kubectl delete -f \
  workspaces/iot-operations/samples/resource-set-composition/opc-plc.k8s \
  --ignore-not-found=true

kubectl patch secret aio-opc-ua-broker-trust-list \
  -n azure-iot-operations \
  --type=merge \
  -p '{"data":{"resource-set-opc-plc.crt":null}}'
```

Remove `sites.local/catalog-composition.yaml` when the sample Site is no
longer used.

## Authoritative resource shapes

- [Assets and devices in Azure IoT Operations](https://learn.microsoft.com/azure/iot-operations/discover-manage-assets/concept-assets-devices)
- [Device reference TypeSpec](https://github.com/Azure/azure-rest-api-specs/blob/main/specification/deviceregistry/resource-manager/Microsoft.DeviceRegistry/DeviceRegistry/common/deviceRef.tsp)
- [Device properties TypeSpec](https://github.com/Azure/azure-rest-api-specs/blob/main/specification/deviceregistry/resource-manager/Microsoft.DeviceRegistry/DeviceRegistry/properties/ns_deviceProperties.tsp)
- [Asset properties TypeSpec](https://github.com/Azure/azure-rest-api-specs/blob/main/specification/deviceregistry/resource-manager/Microsoft.DeviceRegistry/DeviceRegistry/properties/ns_assetProperties.tsp)
- [AIO dataflow profile TypeSpec](https://github.com/Azure/azure-rest-api-specs/blob/main/specification/iotoperations/resource-manager/Microsoft.IoTOperations/IoTOperations/models/dataflows/dataflowProfiles.tsp)
- [Dynamic dataflow destination topics](https://learn.microsoft.com/azure/iot-operations/connect-to-cloud/howto-configure-dataflow-destination#dynamic-destination-topics)
