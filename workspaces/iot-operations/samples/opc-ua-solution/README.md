# opc-ua-solution

Reference sample that adds a simulated OPC UA asset, an Event Hub destination, and a dataflow that routes oven telemetry from the AIO broker to the Event Hub. Demonstrates the full data path from asset to cloud against an existing AIO instance.

This sample expresses its dataflow as ARM resources in `template.bicep`, alongside the Event Hub and role assignment it also needs. For dataflows whose values are known ahead of the deployment, `../dataflow-sample/` declares the same kind of resource in YAML. [docs/resource-catalog.md](../../../../docs/resource-catalog.md) covers when each route fits.

## What this sample deploys

1. **resolve-aio**: reads custom location and ADR namespace names from the existing AIO instance.
2. **opc-ua-solution** (`template.bicep`): an OPC UA `device` and `asset` in the resolved ADR namespace, an Event Hub namespace + hub, an Event Hubs Data Sender role assignment for the AIO extension principal, and a dataflow that maps the oven's data points (Temperature, EnergyUse, Weight) from the broker to the Event Hub. Its Event Hub endpoint copies the connector's MQTT properties to event headers, so each event carries the asset reference.
3. **opc-plc-simulator** (`kubectl`): applies `opc-plc-simulator.k8s`, an adapted copy of Microsoft's OPC PLC simulator deployment, so the asset has something to read. The copy pins the OPC PLC image by digest, gives the simulator resource requests, and marks it Ready only once its OPC UA port accepts connections.

Once running, the OPC UA connector polls the simulator over `opc.tcp://opcplc-000000:50000`, publishes oven telemetry to the broker on `azure-iot-operations/data/oven`, and the dataflow forwards each message to the Event Hub.

## Releases this data path reaches

The sample creates its device, asset, Event Hub, and dataflow on every AIO release.

AIO releases `2608`, `2609` and `2610` deploy the connector template during
both install and upgrade, and Sites inherit `2609` by default. The
supervisor then creates the connector pod on demand, and the complete
telemetry path described above is available.

AIO releases before 2607 deploy the OPC UA connector statically. AIO release `2607` is
affected by [Microsoft known issue 1330](https://learn.microsoft.com/azure/iot-operations/troubleshoot/known-issues#opc-connector-template-missing),
where the OPC UA connector template is absent. The sample resources deploy, but
that AIO release does not create the connector pod that publishes their telemetry.

## Prerequisites

- AIO must be installed on the cluster. Run `aio-install` first, or use the composed `samples/aio-with-opc-ua/manifest.yaml` to install AIO and the sample with one command.
- The Site's `aioRelease` must point to an AIO release config under `parameters/aio-releases/`.
- cert-manager is enabled, because the simulator creates a local certificate.
- The deployment identity needs Contributor at the deployment scope. This sample writes one role assignment, Azure Event Hubs Data Sender to the AIO extension principal, on the Event Hubs namespace it creates in the Site's resource group. Delegate only that role, at the Site's resource group, with Role Based Access Control Administrator and a condition, as [Assign Azure roles](../../../../docs/ci-cd-setup.md#assign-azure-roles) shows. Set `createRoleAssignment: false` when the role is already granted at a higher scope, or to grant it on the namespace after it exists. `skipAllRoleAssignments: true`, which skips every grant in this content, skips it too, and a Site that sets it lists `aio.role-assignment-control/v1` in `requiredFeatures`, as [deploy without role assignment rights](../../../../docs/ci-cd-setup.md#deploy-without-role-assignment-rights) shows. With either setting, the sample needs no role assignment rights. The composed `aio-with-opc-ua` sample also writes the `aio-install` roles.
- Your principal also needs Kubernetes RBAC inside the cluster, because the `opc-plc-simulator` step applies the simulator through Arc cluster connect. Azure roles on the cluster resource authorize the connection rather than the operations that travel over it, so a principal without a binding sees `is forbidden` from the API server. The simulator manifest creates Deployments, Services, Issuers, Certificates, Secrets, Jobs, ConfigMaps, ServiceAccounts, Roles, and RoleBindings in `azure-iot-operations`, so the grant has to cover each of those kinds. [docs/ci-cd-setup.md](../../../../docs/ci-cd-setup.md#kubernetes-rbac-for-arc-proxy-operations) covers both the Kubernetes RBAC and Azure RBAC routes, and [docs/troubleshooting.md](../../../../docs/troubleshooting.md) covers what to weigh when choosing the role.

## Configure before deploying

Default values in `samples/opc-ua-solution/inputs.yaml` are wired from `resolve-aio` outputs, so a stock deploy works out of the box. Override the Event Hub name or skip the role assignment via a `sites.local/` overlay or CI parameter:

```yaml
# workspaces/iot-operations/sites.local/<site>.yaml
parameters:
  eventHubName: "my-existing-eh"      # default: aio-eh-<resourceSuffix>
  createRoleAssignment: false         # default: true. Disable if the role exists at a higher scope.
```

See `template.bicep` for the full parameter list.

## Deploy

```bash
siteops -w workspaces/iot-operations plan samples/opc-ua-solution/manifest.yaml -l name=<site>
siteops -w workspaces/iot-operations deploy samples/opc-ua-solution/manifest.yaml -l name=<site>
```

Replace `<site>` with the configured Site. The explicit selector replaces the
manifest's `environment=dev` default.

To install AIO and the sample together on a fresh cluster, use the composed wrapper:

```bash
siteops -w workspaces/iot-operations deploy samples/aio-with-opc-ua/manifest.yaml -l name=<site>
```

## Verifying the result

Check the dataflow CR is projected to the cluster:

```bash
kubectl get dataflows.connectivity.iotoperations.azure.com -n azure-iot-operations
```

Subscribe to the topic with an MQTT client in the cluster (see Microsoft's [`mqtt-client.yaml` reference](https://learn.microsoft.com/azure/iot-operations/manage-mqtt-broker/howto-test-connection)) and watch for messages on `azure-iot-operations/data/oven`. Telemetry flow from end to end lags the deploy: after Bicep returns, the OPC UA connector still needs to reconcile the asset, establish the OPC UA session, and warm up polling before the first MQTT publish lands. On AIO release `2607`, read [Releases this data path reaches](#releases-this-data-path-reaches) before waiting on this step.

For Event Hub egress, inspect incoming messages in the Azure portal under the deployed Event Hub namespace, or query via the Event Hubs SDK.

## Removing the sample

The Bicep deploy is incremental. To remove the OPC UA resources after a deploy:

```bash
# Remove the asset, device, dataflow, and Event Hub endpoint ARM resources
az resource delete --ids <assetResourceId> <deviceResourceId> <dataflowResourceId> <dataflowEndpointResourceId>

# From the repository root, remove the simulator objects and its broker trust entry
kubectl delete -f workspaces/iot-operations/samples/opc-ua-solution/opc-plc-simulator.k8s
kubectl patch secret aio-opc-ua-broker-trust-list -n azure-iot-operations --type=merge -p '{"data":{"opcplc-000000.crt":null}}'

# Optional: delete the Event Hub namespace if no other workloads use it
az eventhubs namespace delete --name <eventHubName> --resource-group <rg>
```

## Writing your own sample

See `../README.md` for sample conventions and how to add a new sample to this workspace.
