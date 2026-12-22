# E2E Testing

The default E2E (end to end) scenario exercises selected Scale Kit deployments
in a live Azure subscription. A workflow matrix cell creates a fresh k3s
cluster, registers it with Azure Arc, deploys Azure IoT Operations through
Site Ops, and runs the selected integration tests. Ephemeral mode normally
deletes its resource group. Persistent mode removes resources in the run's
snapshot delta, and `skip-teardown` preserves them for inspection.

A passing cell establishes only the assertions selected for that AIO release,
mode, and test allowlist. It does not certify an arbitrary cluster, AIO
installation, or workload as ready for production. The AIO runs create Azure
resources and can incur charges until teardown completes.

Use E2E tests when:

- Validating a PR that changes orchestration, merge, or deployment logic.
- Qualifying a new AIO release before updating workspace defaults.
- Reproducing a field issue from start to finish against a real subscription.

Unit tests (`pytest tests/ -m "not integration" -n auto`) cover local engine,
workspace, and workflow behavior and should remain the default gate before
each commit. E2E runs only when you dispatch it (`workflow_dispatch`).

## How it fits together

```text
 ┌────────────────────────────────────────────────────────────┐
 │ GitHub workflow: e2e-test.yaml                             │
 │                                                            │
 │  prep ──► site-groups ──► e2e                              │
 │                           (matrix over aio-releases,       │
 │                            secret-sync-modes, opcua-modes) │
 │                  ┌─────────┘                               │
 │                  ├─ setup-published-siteops + project pin  │
 │                  │       (published-package mode)          │
 │                  ├─ create-k3s-cluster  (composite action) │
 │                  ├─ azure/login         (OIDC)             │
 │                  ├─ render Site + offline plan (published) │
 │                  ├─ connect-arc         (composite action) │
 │                  ├─ setup-siteops       (source mode)      │
 │                  ├─ render-e2e-site.py  ──►  $RUNNER_TEMP/ │
 │                  │                           e2e-sites/    │
 │                  ├─ pytest tests/integration (source)      │
 │                  │    (SITEOPS_EXTRA_SITES_DIRS points to  │
 │                  │     the rendered-site dir above)        │
 │                  ├─ offline aio-install + readiness        │
 │                  │    (published-package mode)             │
 │                  ├─ upload the cell's JUnit XML report     │
 │                  │                                         │
 │                  │  ── if upgrade-to set and != cell ──    │
 │                  ├─ render-e2e-site.py at upgrade-to       │
 │                  │    (overwrites same site file)          │
 │                  ├─ pytest tests/integration               │
 │                  │    (SITEOPS_E2E_UPGRADE_PHASE=1,        │
 │                  │     only allowlisted classes run,       │
 │                  │     install fixture short-circuits)     │
 │                  ├─ upload the upgrade JUnit XML report    │
 │                  │                                         │
 │                  └─ teardown (ephemeral: delete RG,        │
 │                               persistent: delta cleanup)   │
 └────────────────────────────────────────────────────────────┘
```

No Site file specific to Azure is committed. The E2E Site is rendered at run time from `tests/e2e/sites/e2e-test.yaml.tmpl` into a writable directory and surfaced to the orchestrator via `SITEOPS_EXTRA_SITES_DIRS` (see [Site configuration](site-configuration.md)).

## Modes

| Mode | Resource group | SP scope | When to use |
|------|---------------|----------|-------------|
| ephemeral (default) | In an `aio` run without `resource-group` or a pool, the workflow creates and deletes it for each run. | `Owner`, or `Contributor` plus constrained Role Based Access Control Administrator, at subscription level. | Routine CI validation, fully automated. |
| persistent | Operator supplies an existing RG. Only resources created during the run are deleted (snapshot delta). The cluster itself is always a fresh k3s on the runner. | The same roles on the RG. | Restricted subscriptions where roles at subscription level are not acceptable. Matrices with several AIO releases are serialized in the shared RG. |
| pool | In an `aio` run with an empty `resource-group` and the `E2E_SITE_RESOURCE_GROUPS` secret set, each cell runs as a persistent run on the pool member assigned to its run and attempt. | The same roles on each member. | Persistent runs in parallel, up to the number of members. Release acceptance uses the pool for its Site cases with its own cleanup, as [Choose ephemeral or persistent resource groups](#choose-ephemeral-or-persistent-resource-groups) describes. |

AIO deployments assign roles, for example on the schema registry and Key Vault, so the SP needs role assignment rights as well as `Contributor`. [Assign Azure roles](ci-cd-setup.md#assign-azure-roles) shows the condition that limits Role Based Access Control Administrator to those roles. The OPC UA solution phase also assigns Azure Event Hubs Data Sender to the AIO extension, and its [Event Hub check](#check-that-opc-ua-telemetry-reaches-the-event-hub) assigns Azure Event Hubs Data Receiver to the SP. The `sync-secrets` phase checks a secret that already exists in Key Vault, so it assigns Key Vault Secrets Officer (`b86a8fe4-44ce-4948-aee5-eccb2c155cd7`) on the run's vault to the SP and removes it afterward. If a condition limits the roles the SP can assign, add the ID of each role a phase assigns, Data Sender, Data Receiver and Key Vault Secrets Officer included, to both of its role lists.

## Prerequisites

### 1. Azure and OIDC setup

Follow [CI/CD setup - Azure OIDC Configuration](ci-cd-setup.md#azure-oidc-configuration) to create the service principal and federated credential. The SP needs:

- **ephemeral mode:** `Owner`, or `Contributor` plus constrained Role Based Access Control Administrator, on the subscription.
- **persistent mode:** the same roles on the selected resource group.

### 2. Custom Locations RP object ID

`connect-arc` uses the Custom Locations RP principal object ID in the tenant. Grab it once per tenant:

```bash
az ad sp list --filter "displayname eq 'Custom Locations RP'" --query "[0].id" -o tsv
```

Store the value in the GitHub Environment as `CUSTOM_LOCATIONS_OID`. An explicit
`custom-locations-oid` workflow input overrides the secret for one run.

### 3. GitHub Environment and secrets

Create a GitHub Environment (for example, `dev`) and set these secrets:

| Secret | Source | Required |
|--------|--------|----------|
| `AZURE_CLIENT_ID` | App registration client ID | yes |
| `AZURE_TENANT_ID` | `az account show --query tenantId -o tsv` | yes |
| `AZURE_SUBSCRIPTION_ID` | `az account show --query id -o tsv` | yes |
| `CUSTOM_LOCATIONS_OID` | Custom Locations RP principal object ID from prerequisite 2 | yes, unless passed as workflow input |
| `AZURE_CLIENT_OID` | `az ad sp show --id <AZURE_CLIENT_ID> --query id -o tsv` | optional |
| `DEBUG_USER_OID` | `az ad signed-in-user show --query id -o tsv` (or a group OID) | optional |

The optional secrets that select persistent or pool resource groups are described in [Choose ephemeral or persistent resource groups](#choose-ephemeral-or-persistent-resource-groups).

`AZURE_CLIENT_OID` is the SP's directory object ID. The e2e job grants it namespace admin rights on `azure-iot-operations` so kubectl steps that traverse the Arc proxy (e.g. the OPC PLC simulator) succeed. If unset, the workflow falls back to a Microsoft Graph lookup, which requires the SP to have `Directory.Read.All`.

`DEBUG_USER_OID` is a human user (or group) Microsoft Entra object ID. When set, the e2e job binds it to `cluster-admin` on the runner k3s so you can inspect the live cluster via `az connectedk8s proxy -n <cluster> -g <rg>`. Pair with `skip-teardown: true` and/or `keep-cluster-alive-minutes` to keep the cluster around long enough to debug.

```bash
gh secret set AZURE_CLIENT_ID       --env dev --body "<app-client-id>"
gh secret set AZURE_TENANT_ID       --env dev --body "$(az account show --query tenantId -o tsv)"
gh secret set AZURE_SUBSCRIPTION_ID --env dev --body "$(az account show --query id -o tsv)"
gh secret set CUSTOM_LOCATIONS_OID  --env dev --body "$(az ad sp show --id bc313c14-388c-4e7d-a58e-70017303ee3b --query id -o tsv)"
gh secret set AZURE_CLIENT_OID      --env dev --body "$(az ad sp show --id <app-client-id> --query id -o tsv)"
gh secret set DEBUG_USER_OID        --env dev --body "$(az ad signed-in-user show --query id -o tsv)"
```

## Running in CI

From the **Actions** tab, dispatch **E2E Tests** with the defaults to run one AIO release in ephemeral mode against the `dev` environment:

| Input | Typical value | Notes |
|-------|--------------|-------|
| `scenario` | `aio` | `aio` runs the AIO matrix described on this page. `release-acceptance` and `site-cleanup` run [release acceptance](#accept-one-release-candidate). `fleet` and `fleet-cleanup` run [fleet qualification](#qualify-one-exact-candidate-across-two-sites). `windows-installer-preflight` runs the [Windows runner check](#check-a-windows-runner-before-installer-qualification). |
| `aio-releases` | `2609` or `2608,2609` | Separated by commas. Ephemeral mode runs them in parallel. Persistent mode serializes cells in the same RG. See [aio-releases.md](aio-releases.md) for how AIO releases are defined and pinned. |
| `environment` | `dev` | GitHub Environment whose secrets/approvers apply. With required reviewers, the jobs that select Site groups and reconciliation locks need approval too. |
| `location` | `eastus2` | ephemeral mode only. Persistent derives from the RG. |
| `resource-group` | empty (pool when `E2E_SITE_RESOURCE_GROUPS` is set, otherwise ephemeral) or existing RG (persistent) | A pool run behaves as a persistent run on each cell's member. A name that contains `/`, `\`, `?`, `#` or `%`, or is `.` or `..`, is refused. |
| `cluster-name` | empty | Arc cluster name to register. Generated automatically if empty. The same characters are refused as for `resource-group`. |
| `custom-locations-oid` | tenant value | See prerequisite 2. |
| `skip-teardown` | false | Preserve the deployment for inspection. Scope depends on mode (see below). |
| `keep-cluster-alive-minutes` | `0` | Hold the runner for N min before teardown for debugging. The hold ends 40 minutes before the job limit so teardown still runs. Nothing should be added to the persistent RG during the hold (it'll be deleted by teardown). |
| `tests` | empty (run all) or `aio-install,enable-secretsync` | Allowlist of test phases to deploy and run, separated by commas. Valid values: `aio-install`, `enable-secretsync`, `sync-secrets`, `opc-ua-solution`, `dataflow-sample`, `aio-resources`, `resource-set-samples`, `aio-upgrade`. Useful for demos and focused debugging when paired with `keep-cluster-alive-minutes`. |
| `upgrade-to` | empty or `2609` | Optional AIO release to upgrade to after the install phase tests pass. Empty skips the upgrade phase. Each cell skips it when it equals the cell's `aio-releases` value. Requires `aio-upgrade` to be in the `tests` allowlist (or `tests` empty). With `published-release`, see [upgrade from a published release](#upgrade-from-a-published-release). |
| `upgrade-first-hop` | empty | Set it when `aio-upgrade` should refuse `upgrade-to`. It names the AIO release that the refusal must name to upgrade to first. The upgrade phase then checks only that refusal. |
| `secret-sync-modes` | `enabled` or `enabled,disabled` | Matrix modes for Secret Sync and workload identity. Use `enabled,disabled` with `tests=aio-upgrade` to qualify upgrade behavior with and without the OIDC profile. |
| `opcua-modes` | `Stable` or `Stable,Disabled` | Source AIO runs only. `Disabled` requires explicit tests limited to `aio-install`, `enable-secretsync`, `sync-secrets` and `aio-upgrade`. Published and candidate acceptance runs require `Stable`. |
| `role-assignment-modes` | `managed` | Source AIO runs only, one mode for each run. `skip-all` and `storage-existing` deploy without some of the content's role assignments, as [Check the role assignment modes](#check-the-role-assignment-modes) describes. |
| `published-release` | empty or an exact tag | Empty keeps the integration suite that runs from the checkout source. A tag selects the bounded, verified published package mode below. |
| `published-source-sha` | empty or a full commit | Required with `published-release`. Must be the exact commit targeted by the published tag. |
| `published-journey` | `configured` | Applies only with `published-release`. `configured` deploys a configured Site, and `guided` deploys one guided Site. See below. |
| `candidate` | empty | Candidate scenarios use the JSON from the release producer's **Exact candidate selection** summary. With `aio`, it runs the Site cases without the fleet. |
| `original-run`, `original-attempt` | empty | The `fleet-cleanup` and `site-cleanup` scenarios use the original acceptance workflow run ID and attempt. |

Qualify both AIO upgrade optionality paths in one dispatch:

```bash
gh workflow run e2e-test.yaml \
  -f aio-releases=2608 \
  -f upgrade-to=2609 \
  -f tests=aio-upgrade \
  -f secret-sync-modes=enabled,disabled
```

To cover fresh 2610 installation, 2609 to 2610 upgrade, Secret Sync and both
OPC UA feature modes in one source run, use:

```bash
gh workflow run e2e-test.yaml \
  -f aio-releases=2609,2610 \
  -f upgrade-to=2610 \
  -f opcua-modes=Stable,Disabled \
  -f secret-sync-modes=enabled \
  -f tests=aio-install,enable-secretsync,sync-secrets,aio-upgrade
```

This creates four cells. Both 2609 cells upgrade to 2610 after installation
tests pass, then sync one more secret through the Secret Sync sample, which
must reach the cluster. Both 2610 cells skip the extra upgrade phase.
The rendered Site sets `parameters.features.opcua.mode` to `Disabled` only
for the Disabled cells. Stable cells omit features and exercise the default mode.
Install and upgrade tests read the OPC UA connector templates on the cluster
and in ARM. `Stable` requires one template that lists the endpoint types of
the release's IoT Operations API version, and `Disabled` requires none in
either place. This checks fresh test Sites, not removal of a template that an
earlier deployment already created.
The selected phases do not test OPC UA data delivery.
Resource names and result artifacts distinguish the OPC UA modes.

For 2610 qualification, retain evidence from a second dispatch with the full
default test selection:

```bash
gh workflow run e2e-test.yaml \
  -f aio-releases=2610 \
  -f opcua-modes=Stable
```

Leave `tests` empty. This runs the full integration suite on 2610, including
`opc-ua-solution` with its Event Hub check. A dispatch that selects `Disabled`
accepts only the four phases above, so the matrix above cannot run that phase.
Both dispatches form part of the 2610 qualification evidence.

### Qualify a published engine and workspace

Published package mode proves a different boundary from the ordinary source
suite. It does not install `-e .`, import Site Ops from checkout, or use the
checkout workspace as workspace content.

The workflow:

1. Checks the published tag points at the exact supplied `main` commit.
2. Downloads the installation ZIP and detached proof from the current
   repository and compares both with GitHub's published size and SHA-256.
3. Verifies the exact `_siteops-distribution.yaml` signer, `release.yaml`
   caller, source/signer/caller commit, GitHub OIDC issuer, `main` ref and
   `self-hosted` runner class with stock GitHub CLI.
4. Acquires pinned native uv and a separate managed CPython 3.14.7 runtime.
   Controller Python performs verification and preparation only. The
   authenticated bundle helper admits the complete payload, installs without
   an index or source build, and checks the installed bytes. Command and
   module checks require the selected installed engine rather than checkout.
5. Creates an independent workspace signer policy and trusted root snapshot.
6. Before Azure provisioning, renders a complete operator Site outside
   the package, anonymously pins the published IoT Operations workspace into
   that project, confirms pinning did not change the Site and prepares an
   offline `aio-install` plan without compiling.
7. Runs `aio-install` through the same project with package acquisition
   offline, then checks the redacted deployment summary, expected Azure
   resource types and at least one AIO instance custom resource. Every active pod in
   `azure-iot-operations` must be Running and Ready within fifteen minutes.
   Completed job pods with phase `Succeeded` are excluded.
   This does not check workload data flow.
8. Uploads only bounded count and status receipts and runs the existing
   persistent teardown of the snapshot delta, preserving the RG that the
   operator supplied.

Published qualification is deliberately bounded:

| Input | Required value |
|---|---|
| `published-release` | Exact approved published tag |
| `published-source-sha` | Exact full source commit |
| `aio-releases` | One AIO release. Guided mode uses `2609`. |
| `tests` | `aio-install`, or `aio-install,aio-upgrade` with `upgrade-to` |
| `published-journey` | `configured` or `guided` |
| `secret-sync-modes` | `disabled` for configured Sites. Guided supports `disabled`, `enabled` or both. |
| `resource-group` | Existing dedicated RG |
| `cluster-name` | Empty, so the workflow creates a unique Arc registration. |
| `upgrade-to` | Empty, or an AIO release in this checkout for a configured Site |
| `skip-teardown` | `false` |
| `keep-cluster-alive-minutes` | `0` |

The mode snapshots an existing RG, creates a fresh k3s registration connected
to Azure Arc and deploys the selected AIO release. It can incur Azure charges
until cleanup of the snapshot delta completes. The RG itself is preserved. Anything
another actor adds after the snapshot can enter the deletion delta, so use a
dedicated RG and do not make concurrent changes during the run. The mode
establishes the published engine/package deployment route and bounded AIO
readiness observations. Without `upgrade-to`, they do not establish upgrade behavior, workload
data movement or general production health. A configured disabled cell
does not establish Secret Sync. A guided enabled cell additionally
observes the Secret Provider Class, managed identity, vault, federated
credential and instance binding. The cell compares current RG resource IDs
with its private snapshot from before the run, before selecting resources. It
rejects missing or ambiguous resources that the run owns without publishing
their identities.
Secret Sync infrastructure enablement does not prove secret materialization.

Within the guided disabled cell, the installed engine prepares plans from a
resource ID, a manual file and inline inputs, using the verified package.
The manual and inline routes do not authorize a cluster resource read. A
complete manual Site is also saved to the operator project and planned with a
bounded selector for configured Sites. The cell compares the selected Site and
operation identities and dispositions in private runner files, then deploys
only the Site built from the resource ID. These additional preparations do not
prove identical parameter bytes, a second deployment, or live readiness for
the other input routes.

Example guided qualification in one dedicated existing RG. Supply an
approved published tag and its exact full main commit before running:

```bash
gh workflow run e2e-test.yaml \
  --ref main \
  -f published-release=<approved-published-release> \
  -f published-source-sha=<full-main-commit> \
  -f aio-releases=2609 \
  -f resource-group=<dedicated-existing-rg> \
  -f published-journey=guided \
  -f tests=aio-install \
  -f secret-sync-modes=disabled,enabled
```

### Upgrade from a published release

A configured published cell with `upgrade-to` installs AIO with the published
release's verified engine and content, at the `aio-releases` value that
release ships. Then it installs this checkout's engine and runs the upgrade
phase with this checkout's content, as a source run does. The published
engine keeps its own verified environment, and the upgrade tests must import
the checkout engine. For example, from AIO release 2602 in v1.0.0b7:

```bash
gh workflow run e2e-test.yaml \
  --ref <branch> \
  -f published-release=v1.0.0b7 \
  -f published-source-sha=<full-main-commit-of-v1.0.0b7> \
  -f aio-releases=2602 \
  -f upgrade-to=2609 \
  -f resource-group=<dedicated-existing-rg> \
  -f tests=aio-install,aio-upgrade \
  -f secret-sync-modes=disabled
```

The cell expects the upgrade to succeed and runs the upgrade tests. The upgrade
results artifact is uploaded as for a source run. Set `upgrade-first-hop` when
the installed AIO version is outside the target's list, so the path check
should refuse the target and name that release first. For example, AIO
release 2610 does not list the AIO 1.2 versions of 2512 and 2602, so an
upgrade from either to 2610 sets `upgrade-first-hop=2609`.

### What `skip-teardown` leaves behind

| Mode | Normal teardown | With `skip-teardown: true` |
|------|----------------|----------------------------|
| ephemeral | `az group delete` on the RG that the workflow created. | **Entire RG and every resource inside it persist.** You are responsible for deleting the RG afterwards. Otherwise orphan RGs accumulate and bill indefinitely. |
| persistent | An ARM delete of the Arc cluster (only if this run created it) + deletion of the snapshot delta, the resources created during the run. RG itself is never touched. | Arc cluster + resources created by this run persist inside the operator's RG. Anything that existed before the run is untouched in either case. |

### Teardown safety guarantees

Ephemeral teardown runs three independent guards before `az group delete`. Any single mismatch fails the step rather than proceeding:

1. **Name pattern.** RG must match `rg-e2e-<run_id>-<run_attempt>-*` built from the **current** workflow run, not a generic prefix. An existing RG named `rg-e2e-...` from another run cannot pass.
2. **Tag provenance.** RG must carry `managedBy=siteops-e2e`, `ephemeral=true`, `run_id=<this run>`, `run_attempt=<this attempt>`. Tags are written by the `Create resource group (ephemeral mode)` step and are never applied by the persistent path, so an RG that an operator supplies cannot accidentally carry them.
3. **Existence.** A missing RG is treated as idempotent success (not failure), so reruns after manual cleanup do not fail spuriously.

Persistent teardown deletes the Arc cluster only if it was not present in the snapshot taken before the run (only clusters this run registered). A cluster with the same name that an operator owns is preserved. Resource deletion is bounded to the snapshot delta (after minus before): the workflow records every resource ID present in the RG before it creates anything in Azure and deletes only what was added during the run. Missing snapshot → skip delta cleanup (manual inspection). A listing with nothing this run created confirms cleanup. An empty listing does not prove that nothing is pending, so after a step that did not exit 0, including one that the cutoff refused or stopped, teardown first waits 2 minutes, Azure's visibility window, and ephemeral teardown waits the same before its first existence check. A first check that cannot be read counts as a group never created only when its creation never ran. Persistent teardown checks the time before each Azure call and ends a minute before the job limit. Azure keeps running a deployment after the cutoff stops the step that started it, so teardown waits up to 10 minutes for every deployment in the RG to finish before its first listing, and checks again before each later one. A deployment that is still running, or whose state cannot be read, fails the cell. Teardown never cancels a deployment, because its name cannot show which run started it. Resources that remain after the final pass, or an RG that cannot be listed, fail the cell. Ephemeral teardown waits up to 20 minutes for the deleted RG to disappear, and fails the cell when it remains or cannot be checked. The job clock starts when the runner sets up the job. Tests, deployment steps, the upgrade setup and a hold that keeps the cluster alive stop 40 minutes before the job limit. Report uploads after them are limited to a few minutes each, so teardown and Site case cleanup keep their window.

**Use a dedicated RG for persistent mode.** Anything added to the RG between the snapshot and teardown (by operators, automation, or a `keep-cluster-alive-minutes` hold) appears in the delta and is deleted.

Names that the operator supplies are masked before step environments can
display them. Persistent runs serialize on a concurrency key that ignores
case and does not contain the resource group name. Further runs on the same
key wait in a queue rather than replacing a pending run. For the published
persistent snapshot and teardown, public logs and summaries report fixed
reasons and aggregate counts, as they do for source and pool runs.
Those steps keep resource ID lists and provider diagnostics in private runner
files. The published Arc connection also keeps provider diagnostics on the
runner instead of printing arbitrary errors publicly. These files are not
uploaded and disappear with the runner.
When cleanup reports an incomplete or unknown result, inspect the dedicated
RG privately through an authorized Azure inventory. A successful cleanup
step is not an independent RG inventory check.

Each source mode matrix cell uploads its JUnit XML report as the artifact
`e2e-results-<release>-secretsync-<mode>-opcua-<opcua-mode>`, which holds
the file of that name with `.xml`. When `upgrade-to` is set and the cell
exercises the upgrade phase, it also uploads the upgrade test results as
`e2e-results-<release>-to-<upgrade-to>-secretsync-<mode>-opcua-<opcua-mode>`,
with the `.xml` file of the same name. Published package mode instead uploads
only `published-deployment.json` and `published-readiness.json`. They contain
public release identities and aggregate counts, not Azure resource IDs.
The workflows pass the integration test output through
`scripts/mask-test-output.py` before it reaches the log. pytest writes the raw
JUnit report outside the published paths, and only a masked copy is uploaded,
also when the tests fail. Each upload runs only when its masking step
succeeded, so a report that cannot be masked, whose configured values cannot
be read, or whose earlier copy cannot be removed is never uploaded.
Each GUID and each configured resource group becomes a placeholder such as
`<guid-1>` or `<resource-group-1>`, numbered consistently within the log or
the report, and an encoded group name shares the placeholder of the plain
name. Each report masker receives the same configured values as its test
step.

Masking guarantees these forms, which `scripts/mask-test-output.py` describes
exactly. Configured values (resource groups, the Arc cluster name, Site names
and string values in the overrides, and the Site selector, whole and as each
`name=` value it selects) are masked in their plain form under full Unicode
case folding, and GUIDs in any case. A `name=` value that names a Site file is
also masked without its folder and YAML suffix, since pytest can print a
selected Site's name bare, such as in an assertion or a fixture's value. The
masker does not know the name of a Site selected by other keys alone, or by a
file name that differs from the `name:` field in that file. Configured values
and GUIDs are also masked in the single layer URL encoding, form encoding,
JSON escaping and Python escaping forms that the script lists, and in the
Python `repr` of a JSON string, as pytest prints it. In an encoded form, ASCII
letters match in any case, and a value written entirely in upper case, lower
case or case folded form also matches. Each line is matched on its own, after
terminal escape codes are removed. Any other form of a value is not masked.

Common credential formats (Authorization headers, bearer tokens, SharedKey
signatures, JWTs, SAS signatures and account keys) are masked as a best
effort, in their plain, URL encoded and JSON escaped forms. A value that
overlaps a GUID, a credential or another value is hidden together with it,
and an overlap with a credential takes the credential's placeholder.

Masking is a safety net for values that reach the output by accident. Keep
secrets and other sensitive values out of what the tests print and report,
and out of public logs. A report is uploaded only after masking succeeds, and
its count, duration and timestamp attributes stay as written. Logging
commands such as `##vso[` and `::warning::` in test output get a space after
their prefix, so they stay readable but inert.

## Scenarios

Select these runs with the `scenario` input described under
[Running in CI](#running-in-ci). The sections on workload isolation and the
Event Hub describe checks inside the default `aio` scenario.

### Accept one release candidate

Choose `scenario=release-acceptance` with the JSON from the producer's
**Exact candidate selection** summary as `candidate`. The log of the step
that renders that summary repeats the same JSON on one line that starts with
`Exact candidate selection:`. The release workflow starts this run on
`main` after it admits a candidate, with `environment=dev` and
`location=eastus2`. The run is named **Release acceptance** and runs at the
candidate's source commit. Leave the options for one Site at their defaults,
because the run selects its own cases.

The run starts these scenarios together:

- Three single Site cases through the installed candidate engine and package.
  `disabled` installs AIO only. `enabled` installs AIO with Secret Sync.
  `existing` installs AIO, then enables Secret Sync on that instance with a
  Key Vault created beforehand and passed as `existingVault`.
- The [two Site fleet](#qualify-one-exact-candidate-across-two-sites).

The candidate is labeled prepublication. Each case installs the exact engine
outside the checkout, checks its module origin and seeds its project from the
admitted workspace package. It never reads, enrolls or pins a public release.

#### Choose ephemeral or persistent resource groups

Each scenario selects its groups from its own secret in the selected environment:

| Secret | Value | Effect |
|---|---|---|
| `E2E_SITE_RESOURCE_GROUPS` | Resource group names separated by commas, without spaces | A pool for the single Site cases and for source runs without `resource-group`. Cells run in parallel up to the number of members, each on its own member. |
| `E2E_SITE_RESOURCE_GROUP` | One resource group name | Without a pool, the single Site cases run one after another in this persistent group. |
| `E2E_FLEET_RESOURCE_GROUPS` | Two names separated by one comma, without spaces | Fleet slots `one` and `two` use these persistent groups. |

Without its secret, a scenario uses ephemeral groups. Each Site case or fleet
slot creates a new group named for its run attempt and deletes it afterward,
which needs Owner on the subscription. Persistent groups need Owner on each
group. The run never creates or deletes a persistent group. Before any write
it commits a private snapshot of the group and refuses a group that already
hosts an AIO instance. Cleanup deletes only resources missing from that
snapshot. Use groups dedicated to acceptance and distinct from each other,
and do not deploy into them while a run is active. A `resource-group` input or
`E2E_SITE_RESOURCE_GROUP` must be dedicated to E2E, because E2E teardown
removes whatever appears in it after its snapshot. Group names stay in the
secrets and never appear in logs, outputs or receipts.

With a pool, every pool member, the Site group, both fleet groups and the
`resource-group` input must name different groups, ignoring case, or the run
stops before any cell or the release acceptance fleet starts. Fleet groups
serve only fleet runs, so in every mode the Site group and the
`resource-group` input must differ from both fleet groups. Without a pool, the
other checks are unchanged. The workflow's run number selects the member that
a run starts on, so consecutive runs start on consecutive members. The cells
of one run take the members that follow, in pool order, and the order wraps
from the last member to the first. Each cell holds its member's lock through
cleanup. Cells run in parallel up to the number of members, and a cell whose
member is busy, in its own run or another, waits in a queue. A rerun keeps its
run number, so a rerun of a failed cell moves to the next member. A cell runs
at most 10 attempts. An eleventh stops before it uses a member, so start a new
run instead. With one member, cells run one after another on it, and a rerun
uses the same member. A member starts empty. To keep a resource in it, tag the
resource `siteops-e2e-baseline=true`. The workflow never writes that tag. A cell
refuses a member that holds any other resource, or a deployment that is still
running or reports an unknown state, so a member whose cleanup failed or was
cut off stays out of use until it is emptied. A source or published pool cell
cleans up in its own teardown, which has no step limit and leaves no
reconciliation receipt, so when that cleanup is cut off, remove the resources
the run created from the member by hand. Deployments are checked first, and
one resource listing gives both the baseline check and the snapshot.
Reconciliation finds the original group of each Site case from its ownership
record: a pool member, even in a reordered pool, the Site group of an attempt
from before the pool, or the group the attempt owned. It takes that group's
lock, and stops when no configured group matches. Without a pool, reconcile an
attempt that used ephemeral groups before you set `E2E_SITE_RESOURCE_GROUP`,
because reconciliation then reads that group instead.

Cleanup runs after a failed step and must confirm that everything the attempt
created is gone. Residual or unknown state fails the case. When a step that
may have written to Azure did not succeed, cleanup first waits 2 minutes,
Azure's visibility window, so it also finds a request that Azure lists late. A cancelled run or
a job timeout can stop cleanup, so reconcile that attempt as described below.
Only after confirmed cleanup does the
case purge the soft deleted Key Vaults it created: the vault named for the
attempt, or one found among its own created resources, and only when the
deleted record names that case's group. A purge failure is recorded in the
result without failing acceptance.

#### Allow the vault purge with persistent groups

Soft deleted vaults are records of the subscription, not of the group, so
listing and purging them needs permissions at subscription scope. A group
Owner role does not include them, and with persistent groups the result
records the purge as `failed`. The vaults then stay soft deleted until their
retention period ends.

To let acceptance purge its vaults, give its identity a custom role at the
subscription that has only these actions:

```json
{
  "Name": "Site Ops acceptance vault purge",
  "IsCustom": true,
  "Description": "List and purge soft deleted Key Vaults after release acceptance.",
  "Actions": [
    "Microsoft.KeyVault/deletedVaults/read",
    "Microsoft.KeyVault/locations/deletedVaults/read",
    "Microsoft.KeyVault/locations/deletedVaults/purge/action",
    "Microsoft.KeyVault/locations/operationResults/read"
  ],
  "NotActions": [],
  "AssignableScopes": ["/subscriptions/<subscription-ID>"]
}
```

Save the definition as `vault-purge-role.json`. Then create the role and
assign it to the service principal of `AZURE_CLIENT_ID`:

```bash
az role definition create --role-definition @vault-purge-role.json
az role assignment create --assignee-object-id "$(az ad sp show --id <app-client-id> --query id -o tsv)" --assignee-principal-type ServicePrincipal --role "Site Ops acceptance vault purge" --scope "/subscriptions/<subscription-ID>"
```

The role can purge any soft deleted vault in the subscription. Acceptance
purges only a vault whose deleted record names its own group and that has no
purge protection.

Without the role, purge the vaults yourself after a run. List the soft
deleted vaults, keep only those whose vault ID names an acceptance group and
whose deletion date matches the run, then purge each one. Purging is
permanent.

```bash
az keyvault list-deleted --subscription "<subscription-ID>" --resource-type vault --query "[].{name:name, location:properties.location, deleted:properties.deletionDate, vaultId:properties.vaultId}" --output table
az keyvault purge --subscription "<subscription-ID>" --name "<vault-name>" --location "<location>"
```

#### Read the result and retry

The final job uploads `release-acceptance-<run>-<attempt>-<admission digest>`
with one row each for the installer, the three Site cases and the fleet. A row
records its status, group mode, cleanup and vault purge. Missing, skipped,
duplicated, ambiguous or failed evidence fails the run, and the result is
uploaded either way. When aggregation cannot run, the run uploads a failing
placeholder result for the candidate instead. Publication requires the newest acceptance run for the
candidate to pass.

Site job names match the receipt scenarios: `Site case (site-aio)`,
`Site case (site-combined)` and `Site case (site-existing-secretsync)`.
Reconciliation jobs use `Reconcile original Site case (<scenario>)`.

- Retry a failed Site case with **Re-run failed jobs**. Each attempt uses new
  names and its own snapshot, and the newest attempt of each case governs.
- The fleet must pass within one attempt. Rerunning only its failed jobs stops
  before any Azure work and asks for **Re-run all jobs**.
- In a persistent group, an attempt's own cleanup lists the group only after
  every deployment in it finishes, because Azure keeps running a deployment
  after a deadline or timeout stops the step that started it. A deployment
  still running when the cleanup bound of 20 minutes ends leaves the case
  incomplete.
- Reconcile an attempt whose cleanup did not complete with
  `scenario=site-cleanup` or `scenario=fleet-cleanup`,
  `original-run` and `original-attempt` from that run, the same `candidate`
  and the same environment secrets.
  Reconciliation starts only after every attempt of the original run has
  completed. In a persistent group it removes only resources outside the
  original snapshot, bounded by the completion of the original Site case or
  latest fleet job. Deployments that started before that bound extend it to
  their end, allowing two minutes of clock difference. Later resources stay.
  A deployment still running leaves the case incomplete. Rerun reconciliation
  after it finishes. Resources without a creation time stay and leave the case
  incomplete, so remove them yourself after checking them.

With ephemeral groups the Site cases run in parallel, the fleet is usually the
longest path, and a run takes about 1 to 1.5 hours. With a persistent Site
group the three cases run one after another, each about 35 to 40 minutes, so a
run takes about 2 hours. Job timeouts set longer failure ceilings.

### Qualify one exact candidate across two Sites

Choose `scenario=fleet` for acceptance of a fleet with mixed AIO releases.
This is separate from the existing `aio` matrix, which deploys one Site. It uses two simultaneous
`ubuntu-24.04` host jobs, each with native K3s and a new Arc registration
in its own owned resource group. One installed Site Ops controller selects
both Sites and makes one deployment with `--parallel 2`. It also checks that
an unselected sentinel Site is excluded.

Use the JSON from the selected release producer's **Exact candidate selection**
summary as `candidate`. Run the workflow
at that same source commit, using a branch or retained tag pointing there.
The selection binds the producer run/attempt, artifact IDs and frozen
digests. Preview candidates remain previews and cannot authorize publication.
The chosen candidate must contain the complete `azure.iot-operations`
workspace. Select the separately approved Azure `environment` and `location`.
Keep the ordinary overrides for one Site empty and leave teardown enabled.

The approved environment supplies `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`,
`AZURE_SUBSCRIPTION_ID` and, when directory lookup is unavailable,
`CUSTOM_LOCATIONS_OID`. Azure permission must cover creation and deletion of
the new groups, Arc onboarding, AIO deployment and its role assignments.
The test does not create or widen those permissions.

Ephemeral fleet groups use private ownership markers in Azure's immutable
`managedBy` property. Their hashes are retained before creation and checked
before deployment or cleanup. This also applies in a shared subscription,
without a separate allocation service. With `E2E_FLEET_RESOURCE_GROUPS`, the
slots use those persistent groups instead, as described in
[Choose ephemeral or persistent resource groups](#choose-ephemeral-or-persistent-resource-groups).
Each host then connects its cluster in its group's region.

The two configured Sites select AIO `2607` and `2609`, Secret Sync disabled
and the existing E2E Low broker memory profile. Acceptance checks exact Site
identities, operation identities and dispositions, effective AIO release parameters,
the installed engine version, actual deployed extension versions, Kubernetes
instance presence, and readiness of active pods. It does not claim application
data delivery or Secret Sync functionality. Those remain separate scenarios.

#### Runtime and resource budget

Keep capacity for **three simultaneous Linux jobs**: two hosts and the
controller. Resource creation first records an absence/ownership receipt
and uploads it before writes. Afterward, the host/controller startup barrier
allows 15 minutes from that preflight for all three jobs to start, before
provisioning their clusters. A capacity failure releases the host slots
rather than holding them while the controller remains queued.

Installation runs concurrently with host provisioning. All waits consume
one clock started before group creation, rather than restarting a full
allowance at each phase:

| Boundary | Latest elapsed time from ownership preflight |
|---|---|
| All three runner jobs started | 15 minutes |
| Both Arc/K3s hosts ready | 45 minutes |
| Installed deployment and extension version checks | 245 minutes |
| Both Kubernetes readiness observations | 265 minutes |
| Hosts stop waiting for automatic cleanup | 320 minutes |

These are failure ceilings, not predicted durations or sleeps. Commands
finish and release resources as soon as their assertions pass. The deployment
command retains its maximum of 150 minutes, bounded further by the remaining
shared time. Phase timings appear as fixed messages without identities.
Long waits poll every 30 seconds and retain only their latest metadata
diagnostics. Output and execution of child processes are bounded. If shutdown
cannot be confirmed within its cleanup deadline, the phase stops with an
explicit failure rather than retrying the command or reporting success.

The controller job has a cap of 275 minutes, cleanup a separate cap of 45
minutes, and host jobs a cap of 330 minutes, below the six hour ceiling for
hosted jobs.
The timeline reserves ten minutes after readiness for controller reporting
and 45 minutes for cleanup, with further host shutdown headroom.
Environment approvals and runner queueing are not guaranteed to finish
inside that reserve. The environment must allow approved host, controller
and cleanup jobs to proceed without additional unattended approval stalls.
Missing or late cleanup is a failing or unknown result, never success.

Runs for the same fleet acceptance environment wait in a queue, so a new
run cancels neither the active run nor a pending one. Do not start
unnecessary concurrent fleet runs
or reduce asserted workloads just to fit a runner. Existing source,
guided cases for one Site, Secret Sync and workload cases remain in their owning
lanes. Select relevant lanes during development and retain all required
candidate coverage before release.

#### Cleanup and interruption

The cleanup job depends on the controller, not on host completion. Hosts
remain alive through readiness and automatic cleanup, then exit. Each
deletion requires the original receipt, its immutable marker commitment and
matching run ownership tags. Cleanup waits until the resource group is confirmed absent.
The final gate requires the controller, both host receipts and cleanup
to identify the same candidate and run. A green wrapper or missing receipt
cannot substitute for that evidence.

Hard workflow cancellation can prevent automatic cleanup. For a separately
approved recovery, choose `scenario=fleet-cleanup` with the same
`candidate`, `original-run` and `original-attempt`.
Reuse the original subscription and environment. Use the original controller
commit, preserving a branch or tag if necessary. Reconciliation recovers
and verifies the original ownership artifact by ID and digest, then checks
resource ownership again. It needs no copy of the private allocation file
and does not regenerate ownership commitments. It refuses an original run
that is still running, including a later attempt of that run. It does not
provision clusters or perform deployments.
Raw Site identities, Site files, kubeconfigs and provider logs are not
uploaded by either mode.

For another attempt, use **Re-run all jobs** or start a new run. Rerunning
only failed jobs stops before any Azure work, because the fleet must pass
within one attempt. Reconcile an earlier attempt whose cleanup did not complete.

### Keep workload phases isolated on one Site

When an `aio` run selects both `dataflow-sample` and `resource-set-samples`, the
test harness removes the first sample's dataflows, profiles, and endpoints
after its module completes. It waits for their projected custom resources to
disappear before the advanced resource set sample starts. A focused run that
selects only one phase preserves that phase's resources for an optional
inspection hold before teardown.

### Check that OPC UA telemetry reaches the Event Hub

The `opc-ua-solution` phase checks that the sample's dataflow delivers oven
telemetry to its Event Hub. Early in the phase, the test harness creates the
consumer group `siteops-receipt-check` on the sample's event hub and assigns
Azure Event Hubs Data Receiver there to the identity that runs the tests. If a
condition limits the roles that identity can assign, as in [Assign Azure
roles](ci-cd-setup.md#assign-azure-roles), add the role's ID
`a638d3c7-ab3a-418d-83e6-5f17a39d4fde` to both of its role lists. Owner
without a condition needs no change, and the identities that deploy your Sites
never need this role. The last check of the phase reads through the consumer
group from the time the run started deploying the sample. It passes on the
first event whose connector properties name the UUID that Azure Device
Registry gave the Site's oven asset, so an event from an earlier run or from
another Site does not count. The harness removes the role assignment and the
consumer group when the phase finishes.

The JUnit property `event_hub_receipt` records counts, timestamps, the names
of the properties the reader saw and the name that matched, never event
bodies or property values. A failure starts with its outcome:

| Message | Meaning |
|---|---|
| `Event Hub receipt not observed.` | The deployment succeeded and the reader was authorized, but no event from the Site's asset arrived in time. The message lists the property names that events carried. Check the dataflow's health, that its Event Hub endpoint copies MQTT properties, and the AIO extension's Azure Event Hubs Data Sender role. |
| `Event Hub access denied.` | The role could not be assigned, or it did not take effect in time. |
| `Event Hub unreachable.` | The reader could not connect to the namespace. |
| `Event Hub reader not set up.` | The harness could not read the signed in identity or the namespace, or create its consumer group. |

A failed deployment errors in the test fixture instead. Releases that send no
oven telemetry skip this check, as they skip the MQTT telemetry check.

### Diagnose a simulator or telemetry failure

When either sample's simulator never becomes Ready, or the OPC UA solution
sample's oven telemetry never reaches the broker, the failure message reports
what the harness can read about the simulator. It starts with the simulator's
closed state: each pod's phase, QoS class and the conditions that do not hold,
each container's restart count and state, the reason, exit code, signal and
times of its last termination, and the node pressure conditions. The error of
the wait that failed follows. Open text comes last: for a telemetry failure
the subscriber pod's last 40 log lines and the connector's status queries,
then the last lines of each simulator container's previous and current log,
each line cut near a bounded length. A payload that is not JSON shows its
first line. Each read stands alone. A pod or log read that is refused, times
out or cannot start reports only its category, such as `forbidden` or
`timeout`, a failed node read reports `nodePressure=unavailable`, and the
others still report. Output that is not UTF-8 shows each such byte as U+FFFD
in logs and error text. A JSON read reports `unreadable output` when its
output is not UTF-8, not JSON, or a list where it asked for one resource, or
the reverse, so such an answer never reads as absent, present or empty. In CI each log
line, before it is cut, and then each part go through the output masker's own
pass, with the Site name, the kubeconfig path as configured, which is how
kubectl prints it, and the engine's scrub rules added. The credential formats
the masker knows, GUIDs, the values it reads from the environment and from the
file that `MASK_VALUES_FILE` names, read at each call, the Site name, the
path, resource IDs, tokens, addresses and Azure hosts are all found in the
original text, and an overlap is replaced once, so no part of one is left.
After masking, a message longer than 50,000 characters is cut once, at its
last line end within that length, or at that length when one line is longer,
and says so. The closed state comes first, so the cut takes open text before
it. The job log's masker then reads the message like the rest of the test
output.

Each simulator's phase records the JUnit property `simulator_restarts` when it
ends. It holds the Deployment's name, its pod count, its containers' restart
count, the reason and exit code of each container's last termination, and the
count of unobserved pods, whose status gives no restart counter for one of
their containers, such as a Pending pod. An example is
`{"deployment": "opc-plc-000000", "pods": 1, "restarts": 0, "terminatedReasons": "none", "unobserved": 0}`.
A read that fails gives `unavailable` with a category instead. A restart or an
unobserved pod does not fail the run. It is a pytest warning, which the job log
lists in the warnings summary at the end of the tests. When both properties
read `"pods": 1`, `"unobserved": 0` and `"restarts": 0`, both final pod
snapshots report zero restarts and no missing counter. The property describes
the pods that exist when it is read, so a pod replaced earlier in the phase is
not in it, and Kubernetes can reset a restart count when the kubelet loses its
state, for example after a node restart. The E2E workflow runs these phases
without pytest-xdist, which drops testsuite properties.

The resource set sample's probes and its dataflow health check end a failure
with a runtime summary of allowlisted counts. `terminatedReasons` counts each
container's last termination before a restart by reason and exit code, such as
`OOMKilled(137)` when the kernel's out of memory killer stopped it, or
`Error(1)` when the process exited with code 1. `nodePressure` counts the node
conditions that hold, such as `MemoryPressure`.

### Check the role assignment modes

AIO content assigns roles to the managed identities it uses, unless a Site
skips them as [Deploy without role assignment
rights](ci-cd-setup.md#deploy-without-role-assignment-rights) describes. The
`role-assignment-modes` input selects how a source run treats those roles:

| Mode | Secret Sync | What the run checks |
|---|---|---|
| `managed`, the default | Any | The content assigns each role under the name it has always given it, a `guid()` of the scope, the principal and the role. The `aio-install`, `enable-secretsync` and `opc-ua-solution` phases check each name, since another name makes a later deployment of an existing installation fail with `RoleAssignmentExists`. |
| `skip-all` | `enabled` | The run saves its Site with `siteops inputs aio-install --input skipAllRoleAssignments=true --read-resources --save-site`, and the saved Site must list `aio.role-assignment-control/v1`. After `aio-install` and the OPC UA solution sample deploy, no role may be assigned at the schema registry's storage container, the schema registry, the Key Vault or the sample's Event Hubs namespace. The test harness then grants every role, as an administrator would. The `aio-install`, `enable-secretsync`, `sync-secrets` and `opc-ua-solution` phases run next and need those grants for AIO health, a secret delivered to the cluster, a schema write and telemetry that reaches the Event Hub. |
| `storage-existing` | `disabled` | The Site sets `skipSchemaRegistryStorageRoleAssignments: true`, so the install assigns no role on the storage container. The harness grants Storage Blob Data Contributor there under another name and deploys the schema registry again with the skip. The deployment must succeed and leave that one assignment in place. The `aio-install` phase runs next. |

A mode other than `managed` needs one AIO release, `opcua-modes=Stable` and
an empty `tests` input, since it selects its own phases. It cannot run with
`upgrade-to`, `published-release` or `candidate`. Such a run also starts a job
with no cluster and no Azure sign-in. That job installs the official v1.0.0b7
engine and workspace from Azure/digital-ops-scale-kit, the last release before
the feature, so it runs from a fork too. It checks that they refuse a saved
Site with the mode's skip before any operation, as a configured Site and
through `--site-file`. A fork's run log is public, so that job shows only
fixed outcomes for each stage and route, such as the exit status, the result
status, the operation and target counts and known diagnostic codes, and keeps
the engine's output on the runner.

The live role checks publish as little. A failed check names only the Site,
the role and counts, and ends without a traceback, since the job's
`--tb=long` prints the values in each frame. The harness also writes each
private name it reads, such as the storage account's, to the file that
`MASK_VALUES_FILE` names, so the log and report maskers hide it wherever else
it appears.

```bash
gh workflow run e2e-test.yaml \
  -f aio-releases=2609 \
  -f secret-sync-modes=enabled \
  -f role-assignment-modes=skip-all
```

```bash
gh workflow run e2e-test.yaml \
  -f aio-releases=2609 \
  -f secret-sync-modes=disabled \
  -f role-assignment-modes=storage-existing
```

The harness grants each role to a service principal, with the identity that
runs the tests, at the scope where the content would assign it, on resources
the run creates in its resource group:

| Mode | Role | ID | Scope |
|---|---|---|---|
| `skip-all` | Storage Blob Data Contributor | `ba92f5b4-2d11-453d-a403-e96b0029c9fe` | The schema registry's storage container |
| `skip-all` | Azure Device Registry Administrator | `12675fd7-7f59-493f-9201-f7944860a2f1` | The schema registry |
| `skip-all` | Key Vault Secrets User | `4633458b-17de-408a-b874-0445c86b69e6` | The Key Vault |
| `skip-all` | Key Vault Reader | `21090545-7ca7-4776-b22c-e363652d74d2` | The Key Vault |
| `skip-all` | Azure Event Hubs Data Sender | `2b629674-e913-4c01-ae53-ef4638d8f975` | The OPC UA solution sample's Event Hubs namespace |
| `storage-existing` | Storage Blob Data Contributor | `ba92f5b4-2d11-453d-a403-e96b0029c9fe` | The schema registry's storage container |

These are the roles and scopes in the table in
[Assign Azure roles](ci-cd-setup.md#assign-azure-roles). A condition on that
identity's Role Based Access Control Administrator must allow, in both of its
role lists, each ID that the mode grants: all five for `skip-all`, as for
`aio-install` with Secret Sync and the OPC UA solution sample together, and
Storage Blob Data Contributor for `storage-existing`. A condition that allows
only one operation's roles, such as the sample's Data Sender alone, refuses
the other grants. The `sync-secrets` and `opc-ua-solution` phases of a
`skip-all` run also assign Key Vault Secrets Officer and Azure Event Hubs Data
Receiver to that identity, as [Modes](#modes) describes, so the condition
allows those two IDs too. Owner without a condition needs no change.
Teardown removes the harness's grants with the resources the run creates.

### Check a Windows runner before installer qualification

Choose `scenario=windows-installer-preflight` in a separately approved
**E2E Tests** dispatch to check a fresh `windows-2025` runner. This
diagnostic runs without Azure credentials, a cluster, source checkout or
package installation. It reports only whether WinGet is callable,
whether Python and GitHub CLI are on PATH, and whether the runner
can create a private copied file and file symlink. Missing WinGet or
file link capability fails the job. CI uses file links to exercise symlink
rejection independently of the installation manager.

The default `scenario=aio` keeps the existing Azure E2E behavior.
The Windows diagnostic does not verify a signed script, install tools
through WinGet, or qualify a Site Ops build. These need separate
installation coverage and approval. Windows Server runners hosted by GitHub
run as administrators without UAC, so they do not establish the Windows
desktop experience for a standard user.

The regular PR CI job runs native controls for copied commands, symlink
rejection and unsafe paths, with required symlink capability. Neither Windows check
builds a Site Ops release or claims a verified
engine installation, Azure deployment or a normal Windows desktop session.
Signed bundle installation remains a distinct qualification gate.

## Running locally

Local runs use your own k3s cluster (or any cluster connected to Azure Arc) and your own subscription. The renderer is Python and runs on any platform. No `envsubst` or bash required.

Set the required variables. The renderer fills in defaults for the optional ones.

| Variable | Required | Default |
|----------|----------|---------|
| `E2E_RESOURCE_GROUP` | yes | n/a |
| `E2E_CLUSTER_NAME` | yes | n/a |
| `E2E_AIO_RELEASE` | yes | n/a |
| `E2E_SITE_NAME` | no | `e2e-local-<unix_time>` |
| `E2E_SUBSCRIPTION` | no | `az account show --query id -o tsv` |
| `E2E_LOCATION` | no | `az group show -n $E2E_RESOURCE_GROUP --query location -o tsv` |
| `E2E_ENABLE_SECRET_SYNC` | no | `true` |
| `E2E_ROLE_ASSIGNMENT_MODE` | no | `managed`. `skip-all` or `storage-existing` adds that role skip and its feature to the Site. Run `tests/integration/test_role_assignment_modes.py` first, since it grants the roles the later phases need. |
| `E2E_OPCUA_MODE` | no | `Stable`. `Disabled` sets `parameters.features.opcua.mode: Disabled` on the Site. |

### PowerShell (Windows)

```powershell
$env:E2E_RESOURCE_GROUP = "rg-e2e-dev"
$env:E2E_CLUSTER_NAME   = "arc-e2e-dev"
$env:E2E_AIO_RELEASE    = "2609"
$env:E2E_SITE_NAME      = "e2e-local-$([DateTimeOffset]::Now.ToUnixTimeSeconds())"

$sitesDir = Join-Path $env:TEMP "e2e-sites"
python scripts/render-e2e-site.py --output-dir $sitesDir

$env:SITEOPS_EXTRA_SITES_DIRS = $sitesDir
$env:INTEGRATION_SELECTOR     = "name=$env:E2E_SITE_NAME"

pytest tests/integration/ -v -m integration
```

### bash (Linux / macOS / WSL)

```bash
export E2E_RESOURCE_GROUP=rg-e2e-dev
export E2E_CLUSTER_NAME=arc-e2e-dev
export E2E_AIO_RELEASE=2609
export E2E_SITE_NAME="e2e-local-$(date +%s)"

SITES_DIR="${TMPDIR:-/tmp}/e2e-sites"
python scripts/render-e2e-site.py --output-dir "$SITES_DIR"

export SITEOPS_EXTRA_SITES_DIRS="$SITES_DIR"
export INTEGRATION_SELECTOR="name=$E2E_SITE_NAME"

pytest tests/integration/ -v -m integration
```

Setting `E2E_SITE_NAME` explicitly (or letting the renderer default to `e2e-local-<unix_time>`) gives you a predictable Site name up front. The renderer also writes the file as `<E2E_SITE_NAME>.yaml` so the filename matches the Site's `name:` field (the standard Site Ops convention).

You must already be logged in (`az login`) and have the cluster registered with Arc. The workflow automates these steps but local runs assume your cluster is already connected to Azure Arc.

### Running upgrade phase tests locally

To exercise an upgrade between AIO releases locally, install at one AIO release first (block above), then render the Site again at the release you upgrade to and run the upgrade test classes:

```bash
# Re-render with the upgrade target. Same E2E_SITE_NAME so the file overwrites in place.
export E2E_AIO_RELEASE=2609
python scripts/render-e2e-site.py --output-dir "$SITES_DIR"

export SITEOPS_E2E_UPGRADE_PHASE=1
pytest tests/integration/ -v -m integration
```

`SITEOPS_E2E_UPGRADE_PHASE=1` does two things:

- **Narrows test collection** to `_UPGRADE_PHASE_ALLOWED_CLASSES` in `tests/integration/conftest.py`. Classes whose assertions require outputs from the install phase are listed in `_UPGRADE_PHASE_INSTALL_ONLY_CLASSES` instead. A workspace test requires every class in the upgrade module to appear in exactly one collection. `_UPGRADE_PHASE_MODULE_CLASSES` adds classes from other modules, which run only when the `tests` input selects their module, such as the Secret Sync check after the upgrade when it selects `sync-secrets`.
- **Bypasses the `aio_install_result` fixture** so `aio-install` is not deployed again at the new AIO release on top of the existing instance.

When `AIO_RELEASE_FROM` and `AIO_RELEASE_TO` differ, as the workflow sets them, and this checkout still ships the source release, the upgrade tests also select the source release again after the upgrade. They require the `check-upgrade-path` step to refuse that downgrade before any later step runs, then rerun `aio-upgrade` at the target and require the path check to find the installed AIO version unchanged. An upgrade from a release this checkout does not ship skips that pair.

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `azure/login` fails with `AADSTS70021` | Federated credential `sub` claim mismatch. | Confirm the credential matches `repo:<org>/<repo>:environment:<env>` (or branch ref) exactly. See [CI/CD setup](ci-cd-setup.md#azure-oidc-configuration). |
| Pytest collects 0 integration tests | Selector does not match the rendered Site, or `SITEOPS_EXTRA_SITES_DIRS` is unset. | Check `INTEGRATION_SELECTOR` equals the rendered Site's `name:` field. |
| Rendered output still contains `${...}` | Template references a variable not in `ALL_VARS`. | Add it to `REQUIRED_VARS` or `OPTIONAL_VARS` in `scripts/render-e2e-site.py`. |
| AIO deploy fails with `AuthorizationFailed` on role assignment | The SP cannot assign the role, or the condition does not list it. | Grant Role Based Access Control Administrator with the condition in [Assign Azure roles](ci-cd-setup.md#assign-azure-roles), and add any role your phases assign, such as Azure Event Hubs Data Sender, to both role lists. |
| An OPC UA test fails with `Event Hub receipt not observed.` or `Event Hub access denied.` | Telemetry did not reach the sample's Event Hub, or the SP could not read it. | See [Check that OPC UA telemetry reaches the Event Hub](#check-that-opc-ua-telemetry-reaches-the-event-hub). |
| Teardown in persistent mode leaves resources | The snapshot step failed or was skipped. | Inspect the step summary warning and the `Snapshot RG resources (persistent mode)` step log. Clean up residual resources manually. |
| Step summary shows `Persistent-mode teardown incomplete (N residual resource(s))` | One or more delta deletes did not converge in 5 retry passes. | The `[delete-failed pass=*]` warnings in the teardown step log name only the kind of each failed delete, `connectedk8s ARM` or `resource`. List the dedicated RG privately, for example with `az resource list -g <rg>`, and delete what the run created. Delete a connectedCluster through ARM, because `az connectedk8s delete` needs a connection to the cluster: `az rest --method DELETE --uri "/subscriptions/<sub>/resourceGroups/<rg>/providers/Microsoft.Kubernetes/connectedClusters/<name>?api-version=2024-01-01"`. |
| `connect-arc` times out waiting for `Connected`, or its step stops at the 25 minute limit | Arc registration or heartbeat did not reach `Connected`. Authentication, cluster reachability, or custom locations configuration may be involved. | Verify prerequisite 2. Rerun with `skip-teardown: true` and inspect `az connectedk8s show` from an authorized local session. |

## Related docs

- [CI/CD setup](ci-cd-setup.md): OIDC, federated credential, general CI wiring.
- [Site configuration](site-configuration.md): trusted Site directories and `SITEOPS_EXTRA_SITES_DIRS`.
- [Troubleshooting](troubleshooting.md): general Site Ops diagnostics.
