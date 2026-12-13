# AKS Edge Essentials host bootstrap

Takes a Windows VM freshly onboarded to Azure Arc through:

- AKS EE install (MSI + Hyper-V, including the reboot)
- K3s cluster deployment on a single node
- Cluster connection to Azure Arc with custom locations enabled (OIDC issuer and workload identity optional)

After this completes, the cluster satisfies the AIO prerequisites and the existing AIO deploy chain runs against it.

Delivered remotely from Azure via Arc Run Command. The launcher writes a worker
state machine and supporting files to the VM, registers a Scheduled Task that
drives the worker through all phases, and returns once the task is started. RDP
is not required to start the bootstrap. The monitoring steps below use an
administrator session on the VM.

## How it composes

Ways to run it:

| Manifest | Use |
|---|---|
| `manifests/aksee-bootstrap/manifest.yaml` | Standalone host bootstrap. Stops after the cluster is connected to Azure Arc and prepared for AIO deployment. |
| `templates/host-bootstrap/aksee/_partial.yaml` | Internal partial kept with this implementation. Composed by the standalone above and by compositions like the next row. |
| `samples/aio-with-aksee-bootstrap/manifest.yaml` | From a bare VM to AIO in one deploy. Composes the partial above plus `_aio-fundamentals.yaml`. |

## Prerequisites for each VM (once)

### 1. Server is connected to Azure Arc

The VM must already be onboarded to Azure Arc as a `Microsoft.HybridCompute/machines` resource before the bootstrap runs. Use the [official onboarding flow](https://learn.microsoft.com/azure/azure-arc/servers/onboard-portal) or your existing onboarding script. The bootstrap finds the VM by its Arc machine name.

### 2. Grant the Arc machine identity access to the resource group

The bootstrap uses no service principal. The worker authenticates as the Arc machine's system-assigned managed identity for everything it does in Azure: the Phase 3 Arc connection, the AIO feature enablement, and the Phase 99 state tag write. Grant that identity access on the Site's resource group, either `Contributor` (simplest) or, for least privilege, `Kubernetes Cluster - Azure Arc Onboarding` (connect and enable features) plus `Tag Contributor` (for the `Microsoft.Resources/tags/write` the tag needs).

```bash
ARC_PRINCIPAL_ID=$(az resource show -g <rg> -n <vm-name> --resource-type Microsoft.HybridCompute/machines --query "identity.principalId" -o tsv)
# Simplest: one Contributor grant on the resource group.
az role assignment create --assignee-object-id $ARC_PRINCIPAL_ID --assignee-principal-type ServicePrincipal --role "Contributor" --scope "/subscriptions/<sub>/resourceGroups/<rg>"
```

### 3. Resource providers registered on the subscription

```bash
az provider register --namespace Microsoft.HybridCompute
az provider register --namespace Microsoft.Kubernetes
az provider register --namespace Microsoft.KubernetesConfiguration
az provider register --namespace Microsoft.ExtendedLocation
az provider register --namespace Microsoft.IoTOperations
```

## Site configuration

Set the cluster name and an `aksee` section under your Site's `parameters`. The bootstrap uses no secret, so the whole config lives in the committable `sites/` tree:

```yaml
# sites/<site>.yaml (committable)
name: my-site
inherits: base-site.yaml
subscription: <subscription-id>
resourceGroup: <rg-name>
location: westus2
labels:
  environment: dev
parameters:
  clusterName: my-aksee-cluster
  aksee:
    machineName: my-arc-windows-vm
    customLocationsOid: <custom-locations RP object id>
```

`inherits: base-site.yaml` supplies the AKS EE installer URL and the
`deployOptions` toggles the bootstrap reads. A Site that omits required values
fails executable planning before deployment.

Required fields:

| Field | Source |
|---|---|
| `clusterName` (top level) | Name to register the new K3s cluster as in Arc. The AIO steps use the same name, so set it once. New for each Site. |
| `aksee.machineName` | The machine resource name of the VM onboarded to Azure Arc. |
| `aksee.customLocationsOid` | `az ad sp show --id bc313c14-388c-4e7d-a58e-70017303ee3b --query id -o tsv`. The same across the tenant. |

Optional fields:

| Field | Default | Source |
|---|---|---|
| `aksee.aksEdgeMsiUrl` | latest K3s build (`base-site`) | A versioned AKS EE MSI URL published by Microsoft, to pin a specific AKS EE release. |

## Run

```bash
# Standalone host bootstrap (stops after Arc connection and AIO prerequisites)
siteops -w workspaces/iot-operations plan manifests/aksee-bootstrap/manifest.yaml -l name=<site>
siteops -w workspaces/iot-operations deploy manifests/aksee-bootstrap/manifest.yaml -l name=<site>

# Or bootstrap + AIO install in one deploy
siteops -w workspaces/iot-operations deploy samples/aio-with-aksee-bootstrap/manifest.yaml -l name=<site>
```

Replace `<site>` with the configured Site. The explicit selector replaces the
manifest's `environment=dev` default.

The Run Command step completes when the launcher returns `REGISTERED`. The
manifest then waits for the worker's state tag, so the complete `siteops deploy`
does not return until the bootstrap succeeds, fails, or reaches the wait
timeout. Use the monitor commands below to track phase progression.

## Monitor

From an administrator PowerShell session on the VM (other sessions cannot read the working directory, whose ACL admits only Administrators and SYSTEM):

```powershell
$dir = 'C:\ProgramData\siteops\aksee-bootstrap'

# State (re-run every 30 to 60 seconds)
Get-Content (Join-Path $dir 'state.json') | ConvertFrom-Json | Format-List

# Worker log tail
$log = Get-ChildItem (Join-Path $dir 'worker-*.log') | Sort-Object LastWriteTime | Select-Object -Last 1
if ($log) { Get-Content $log.FullName -Tail 30 }
```

Phase progression to expect:

| Phase | Status | What's happening |
|---|---|---|
| 0 | running | Preflight checks (administrator, OS, memory, disk, nested virtualization, NuGet provider) |
| 1 | running | MSI install, Hyper-V enable (may reboot) |
| 2 | pending-reboot | Hyper-V reboot imminent or in progress |
| 2 | running | Cluster deployment |
| 3 | running | Azure CLI install, Arc operations, custom locations enablement |
| 99 | succeeded | Done |

To follow the latest worker log as it grows:

```powershell
$log = Get-ChildItem 'C:\ProgramData\siteops\aksee-bootstrap\worker-*.log' | Sort-Object LastWriteTime | Select-Object -Last 1
Get-Content $log.FullName -Tail 50 -Wait
```

## Verify

On the VM after `state.json` shows `phase=99 status=succeeded`. The bootstrap copies the cluster kubeconfig to the shared, ACL protected path below (the original under the task account's profile is purged in Phase 99). Open an admin PowerShell and point `KUBECONFIG` at the shared copy:

```powershell
$env:KUBECONFIG = 'C:\ProgramData\siteops\aksee-bootstrap\kubeconfig'

kubectl get nodes
# Expect: one node, status Ready

az connectedk8s show --name <cluster-name> --resource-group <rg> --query connectivityStatus
# Expect: Connected
```

If you bootstrapped with workload identity enabled (see "Optional flags" below), additionally verify the OIDC issuer and workload identity surface:

```powershell
az connectedk8s show --name <cluster-name> --resource-group <rg> --query "{oidc:oidcIssuerProfile.enabled, wi:securityProfile.workloadIdentity.enabled}"
# Expect: oidc=true, wi=true
```

## If something goes wrong

### Monitoring shells need admin

`C:\ProgramData\siteops\aksee-bootstrap\` has ACLs locked to Administrators + SYSTEM at launcher time (the directory holds the cluster kubeconfig and the az token cache). A PowerShell session without administrator rights cannot read the state file, the worker transcripts, or the msiexec log. Open monitoring shells as Administrator.

### Bootstrap stuck on a phase

```powershell
# Read the error from state.json
$state = Get-Content 'C:\ProgramData\siteops\aksee-bootstrap\state.json' | ConvertFrom-Json
$state.error

# Read the latest transcript
$log = Get-ChildItem 'C:\ProgramData\siteops\aksee-bootstrap\worker-*.log' | Sort-Object LastWriteTime | Select-Object -Last 1
Get-Content $log.FullName -Tail 100

# MSI install errors (Phase 1)
Get-Content 'C:\ProgramData\siteops\aksee-bootstrap\msiexec.log' -Tail 100

# AKS EE deployment errors (Phase 2). Worker captures the cmdlet's stdout
# and stderr from the child PowerShell process to separate files.
Get-ChildItem 'C:\ProgramData\siteops\aksee-bootstrap\aksee-deploy-*.log*' | Sort-Object LastWriteTime | Select-Object -Last 2 | ForEach-Object {
    Write-Host "===== $($_.Name) ====="
    Get-Content $_.FullName -Tail 20
}
```

### Scheduled Task is not firing

```powershell
Get-ScheduledTask -TaskName SiteOpsAksEeBootstrap | Get-ScheduledTaskInfo
# Look at LastRunTime and LastTaskResult. Result 0 = success.

Get-WinEvent -LogName 'Microsoft-Windows-TaskScheduler/Operational' -MaxEvents 50 |
    Where-Object { $_.Message -like '*SiteOpsAksEeBootstrap*' }
```

### Reapply against a host that is already bootstrapped

Rerunning the bootstrap against a completed host revalidates Phase 3 only. The launcher changes the
state tag to `running`, records a new run ID, and starts the worker at Phase 3. The worker verifies the
cluster connected to Azure Arc and reapplies the requested Arc features. It does not reinstall AKS EE, enable
host features, recreate K3s, or reboot Windows.

### Rerun a failed phase

Use when a transient failure hit a single phase (network blip, az CLI download timeout) and you want to retry the same phase without rerunning the launcher.

```powershell
# Reset state to re-attempt a specific phase after correcting the failure.
@{ phase = 2; status = 'running'; lastUpdated = (Get-Date).ToString('o'); error = $null } |
    ConvertTo-Json | Set-Content 'C:\ProgramData\siteops\aksee-bootstrap\state.json'
Start-ScheduledTask -TaskName SiteOpsAksEeBootstrap
```

### Full clean restart (Phase 0 or 1 failed, no cluster yet)

Use when a host or cluster setting needs to change and you want to deploy from scratch. Skip cluster cleanup because no cluster exists yet at Phase 0 or 1.

```powershell
Stop-ScheduledTask       -TaskName SiteOpsAksEeBootstrap -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName SiteOpsAksEeBootstrap -Confirm:$false -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force 'C:\ProgramData\siteops\aksee-bootstrap\' -ErrorAction SilentlyContinue

# Then re-run `siteops deploy ...`
```

### Wipe and redo from scratch (Phase 2 or 3 failed, cluster exists)

```powershell
# Stop and remove the partial cluster (only valid once AKS EE is installed)
Import-Module AksEdge -ErrorAction SilentlyContinue
Stop-AksEdgeDeployment   -Confirm:$false -ErrorAction SilentlyContinue
Remove-AksEdgeDeployment -Confirm:$false -ErrorAction SilentlyContinue

# Then run the Full clean restart block above to remove the task and working directory.
```

## Phases reference

| Phase | Action | May reboot? |
|---|---|---|
| 0  | Preflight: administrator, OS, memory, disk, nested virtualization, NuGet provider | No |
| 1  | MSI install + `Install-AksEdgeHostFeatures` | Yes (Hyper-V enable) |
| 2  | Render the cluster config (`AioDeploy` set, cluster only, no service principal) and create the K3s cluster on a single node | No |
| 3  | Install Azure CLI if missing, authenticate with the Arc machine managed identity, connect the cluster to Azure Arc, enable `cluster-connect` and `custom-locations`, and (when `enableWorkloadIdentity` is requested) wire the OIDC issuer through the K3s apiserver | No |
| 99 | Cleanup (unregister the scheduled task, purge the kubeconfig in the system profile and the az token cache, and remove the rendered config). Write the terminal bootstrap tags on the Arc machine. | No |

The worker checks existing state so supported retries can resume without
repeating completed work. Phase 1 writes the next phase to `state.json` before
calling `Install-AksEdgeHostFeatures` so the scheduled task trigger at startup
resumes at Phase 2 after the reboot.

Phase 3 adds features specific to AIO on top of the basic cluster connected to Azure Arc. The reason for layering instead of doing everything in Phase 2: the inner `aksedge-config.json` schema does not recognize OIDC issuer, workload identity, or custom locations fields. Phase 3 handles them explicitly through `az connectedk8s` commands.

## Bootstrap state tag

The launcher and worker write tags on the configured Arc machine resource:

- `siteops.bootstrap.state=running` before a new worker run starts when Azure CLI is available.
- `siteops.bootstrap.state=succeeded` on Phase 99 success.
- `siteops.bootstrap.state=failed-phase-N` on any phase failure. N is the failing phase number.
- `siteops.bootstrap.runId=<value>` records correlation metadata for the
  deployment that wrote the state. The shipped wait checks only
  `siteops.bootstrap.state`.

Downstream automation reads this tag to gate on actual bootstrap completion. A Site Ops `type: wait` step is the intended primary consumer. A CI script polling via `az tag list` works the same way.

The worker writes the tag using the Arc machine managed identity (the same identity it uses for all Phase 3 Azure operations). The required permission is `Microsoft.Resources/tags/write` on the Arc machine resource.

Failures before Azure CLI is installed cannot write a terminal tag. In that case the wait reaches its
timeout and `state.json` plus the worker log contain the failure details.

- If you granted the identity `Contributor` in [prereq #2](#2-grant-the-arc-machine-identity-access-to-the-resource-group), no extra grant is needed.
- If you scoped it to the narrow `Kubernetes Cluster - Azure Arc Onboarding` role instead, add a `Tag Contributor` assignment on the Arc machine resource:

```bash
az role assignment create \
  --assignee-object-id $ARC_PRINCIPAL_ID \
  --assignee-principal-type ServicePrincipal \
  --role "Tag Contributor" \
  --scope "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.HybridCompute/machines/<vm-name>"
```

Terminal tag writes retry and then log a warning without changing the local
worker result. The manifest wait can time out or observe an older state when a
terminal write never lands. Verify or set the tag manually:

```bash
az tag list --resource-id "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.HybridCompute/machines/<vm-name>" \
    --query "properties.tags" -o json
```

## Optional flags

| Flag | Default | Effect |
|---|---|---|
| `enableWorkloadIdentity` | false | When true, Phase 3 enables the OIDC issuer and workload identity on the Arc connection and patches the K3s apiserver `service-account-issuer`. Required when downstream AIO components use Secret Sync backed by workload identity. |

Set it for each Site via `deployOptions.enableWorkloadIdentity: true` (paired with `enableSecretSync`). For direct launcher invocation, pass `-EnableWorkloadIdentity true`.

## Security

- **No secret:** the bootstrap uses no service principal. The worker authenticates with the Arc machine's system-assigned managed identity (HIMDS tokens with a short lifetime), so there is no credential to deliver, encrypt, store, or clean up.
- **ACLs:** `C:\ProgramData\siteops\aksee-bootstrap\` has inherited ACLs removed and access granted again to Administrators + SYSTEM only.
- **Task identity:** the worker Scheduled Task runs as `NT AUTHORITY\SYSTEM`, so no local account or password is created or stored. SYSTEM uses a `ServiceAccount` logon, which needs no stored credential to survive the bootstrap's reboot.
- **az token cache:** Phase 3 scopes `AZURE_CONFIG_DIR` into the protected working directory so the az tokens stay behind the Administrators + SYSTEM ACL. Phase 99 removes the cache on success.
- **Cluster kubeconfig:** Phase 2 copies the cluster kubeconfig (a bearer token with a long lifetime) into the protected working directory and Phase 99 keeps it there for the operator, behind the Administrators + SYSTEM ACL.

## Installer integrity

The worker verifies the Authenticode signature of each installer MSI (AKS EE, Azure CLI) before running it. The signature must be `Valid` (signed, untampered, trusted through its chain) and the signer organization must be Microsoft, so a poisoned `aka.ms` redirect to a binary signed by anyone else is rejected. The default revocation check reaches the CRL or OCSP endpoint over the same network used for the download, so a fully disconnected host may report a non-`Valid` status and need a revocation exception.

## Run directly (advanced)

Site Ops delivers the launcher through Bicep and Arc Run Command. For debugging or a single run without Site Ops, the full launcher script can run directly on the VM. See the [script build workflow](../../templates/host-bootstrap/aksee/scripts/README.md) for the development workflow.

## Known limitations

- The Run Command resource returns `executionState=Succeeded` the moment the launcher returns `REGISTERED`, not when the worker reaches `phase=99 status=succeeded`. Use the [bootstrap state tag](#bootstrap-state-tag) to gate downstream pipeline steps on actual bootstrap completion.
