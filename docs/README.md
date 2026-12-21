# Documentation

Use this page to find the guide for your task. New here?
[Install Site Ops](install-siteops.md), then deploy AIO to one existing
cluster with [guided inputs](guided-inputs.md). For a local checkout and a
reusable Site file, use the [local checkout guide](getting-started.md). A
separate plan is optional because an interactive deploy reviews and
confirms its own prepared plan. Check workload health separately after
deployment.

## Start with installed Site Ops

| Task | Guide |
|---|---|
| Install an identified Site Ops release | [Install Site Ops](install-siteops.md) |
| Install and run Site Ops where GitHub is blocked | [Restricted networks](install-siteops.md#restricted-networks) |
| Deploy AIO to one existing cluster | [Guided inputs](guided-inputs.md) |
| Ask GitHub Copilot to install Site Ops and deploy AIO | [Site Ops plugin](../plugins/siteops/README.md) |
| Install AIO and enable Secret Sync together | [Combined installation](guided-inputs.md#install-aio-with-secret-sync) |
| Enable Secret Sync on an existing AIO instance | [Inputs for an existing instance](guided-inputs.md#enable-secret-sync-on-an-existing-instance) |
| Upgrade AIO on an existing instance | [Upgrade with typed inputs](guided-inputs.md#upgrade-an-existing-instance) or the [AIO upgrade guide](../workspaces/iot-operations/manifests/aio-upgrade/README.md) |
| Deploy AIO with a configured example Site | [Local checkout guide](getting-started.md) |
| Configure and inspect a Site | [Site configuration](site-configuration.md) |
| Understand the included AIO content | [IoT Operations workspace](../workspaces/iot-operations/README.md) |
| Find and inspect deployment choices | [Browse Manifests](browse-content.md) |
| Browse a published source without cloning | [Remote content indexes](remote-content.md) |
| Keep typed answers in a file, or keep a Site for later | [Answer files](guided-inputs.md#use-an-answer-file-instead) and [Keep a Site for later](guided-inputs.md#keep-a-site-for-later) |
| Use configured Sites with packaged or local content | [Operator projects](projects.md) |
| Inspect storage or remove a cached entry safely | [Cache maintenance](cache.md) |
| See which files Site Ops saves and which releases read them | [Saved data](saved-data.md) |
| See the usage data Site Ops adds to Azure requests, or turn it off | [Usage data](install-siteops.md#usage-data) |
| Diagnose a failed command or provider operation | [Troubleshooting](troubleshooting.md) |
| Look up a diagnostic code | [Diagnostic codes](diagnostics.md) |
| Fix an installation problem | [Installation problems](install-siteops.md#common-problems) |

Installing the CLI enrolls a source only when you pass `--enroll-source` or
`-EnrollSource` to the bootstrap, and it never acquires a workspace. Follow
the selected release's installation and source instructions. With a
compatible published workspace and an approved source that you enrolled,
begin without pinning a project or writing an answer file:

```text
siteops deploy aio-install --source "official@<release>" --input "cluster=<Arc-cluster-resource-ID>"
```

This private interactive command prepares, reviews, confirms and executes
one plan. Use `--yes` only for explicitly authorized unattended execution.
The cluster read and deployment still require your Azure identity. A local
checkout uses `-w`, while [operator projects](projects.md) add configured
Sites, fleet selection and optional reuse of offline content.

## Prepare and run deployments

For configured Sites, fleets and deeper inspection, choose the reference
you need. These are not prerequisites for the direct deployment above:

1. Use [Site configuration](site-configuration.md) to inspect inheritance and
   overlays.
2. Use [Site targeting](targeting.md) to select one Site or a fleet.
3. Use the [manifest reference](manifest-reference.md) to understand the
   ordered steps.
4. Use [deployment plan output](plan-output.md) for a separate optional
   executable preview without deployment writes.
5. Use [deployment run output](run-output.md) to interpret results,
   interruption, temporary files, and output that is safe to publish.

For advanced authoring:

- [Manifest includes](manifest-includes.md) covers reusable partials and
  composition.
- [Parameter resolution](parameter-resolution.md) covers merge order,
  template variables, and output chaining.
- [Content interface](content-interface.md) covers the features content
  provides to Sites and the Site settings it renamed.

`validate` checks structure without compiling or reading Azure resources. `plan`
adds compilation and local capability preflight, with authorized prerequisite
reads when you supply typed resource IDs. `deploy` performs provider operations. Neither a
valid plan nor a successful resource deployment establishes workload
readiness.

## Build Azure IoT Operations content

| Task | Guide |
|---|---|
| Select or upgrade an AIO release | [AIO releases](aio-releases.md) |
| Compose reusable workload definitions | [Resource catalog](resource-catalog.md) |
| Declare Device Registry devices and assets | [Assets](assets.md) |
| Declare endpoints, profiles, and dataflows | [Dataflows](dataflows.md) |
| Enable and operate Secret Sync | [Secret Sync](secret-sync.md) |
| Start from a deployable example | [Workspace samples](../workspaces/iot-operations/samples/README.md) |

These pages describe workspace content. The Site Ops engine does not depend
on any particular content.

## Automate and qualify

| Task | Guide |
|---|---|
| Configure OIDC, protected environments, overrides, and deployment workflows | [CI/CD setup](ci-cd-setup.md) |
| Give the deployment identity its Azure roles, or deploy without role assignment rights | [Azure roles](ci-cd-setup.md#azure-roles) |
| Run selected scenarios in a live subscription | [E2E testing](e2e-testing.md) |
| Publish private and public plan or run output safely | [Plan output](plan-output.md) and [run output](run-output.md) |

Hosted tests establish only the assertions selected by that workflow run.
They do not certify an arbitrary Site, deployment, or AIO workload as ready
for production.

## Upgrade, release, or contribute

| Task | Guide |
|---|---|
| Upgrade from an earlier Scale Kit release | [Scale Kit upgrade guide](migrating.md) |
| Prepare and publish a Scale Kit or Site Ops release | [Release guide](releasing.md) |
| Build a complete workspace package | [Workspace packages](workspace-packages.md) |
| Identify workspace packages within a release | [Workspace release sources](workspace-sources.md) |
| Understand publisher policy and artifact evidence | [Artifact verification](artifact-verification.md) |
| Understand repository and workspace boundaries | [Repository and workspace guide](repository-guide.md) |
| Set up a development environment and submit changes | [Contributing](../CONTRIBUTING.md) |

## Core terms

| Term | Meaning |
|---|---|
| **Site Ops** | The deployment orchestration engine, installed independently. The command is `siteops` |
| **Scale Kit** | The content component: manifests, templates, parameters, Sites and samples |
| **Package** | The signed form in which a publisher distributes workspace content |
| **Approved source** | A publisher you enrolled with `siteops source enroll`, selected by name |
| **Workspace** | A directory containing Sites, manifests, parameters, and templates, with optional resource sets, contracts, samples, and local overlays |
| **Site** | One deployment target with subscription, optional resource group, location, labels, parameters, and properties |
| **Site feature** | A name in a Site's `requiredFeatures`, such as `aio.role-assignment-control/v1`, naming what the Site needs from the engine or the content. Engine features have no dot, and content features take a dotted namespace. A Site that needs a feature neither provides is refused before any operation |
| **Content interface** | `contracts/content-interface.yaml`: the features content provides, each with the Site settings it governs, and the Site settings it renamed. See [content interface](content-interface.md) |
| **Project** | An operator directory containing Site configuration and an optional workspace pin |
| **SiteTemplate** | A reusable Site base referenced through `inherits:` and not deployed directly |
| **Manifest** | An ordered set of steps with Site targeting and parameter sources |
| **Partial** | A manifest intended for `include:` composition, conventionally named with a leading underscore |
| **Plan** | The prepared operation set produced without Azure or Kubernetes mutation |
| **Run result** | The final account of attempted, skipped, incomplete, and unconfirmed operations |
| **Resource set** | A file of reusable AIO resource definitions, such as devices, assets or dataflows, that a Site selects by name in an ordered list |

For the directory responsibilities and the boundary between generic engine
behavior and AIO content, see the
[repository and workspace guide](repository-guide.md).
