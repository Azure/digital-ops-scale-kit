# Site Ops diagnostics

Use a diagnostic code to identify the next action without publishing Site values,
paths or provider messages. Validate the same Manifest locally for file and line
details of a content diagnostic:

```bash
siteops -w <workspace> validate <manifest> -l <key>=<value>
```

Validation reads no Azure resources and prepares no operations, so the guidance
of a targeting, resource read or preparation diagnostic names the `plan` command
that repeats its stage instead.

The command a guidance names reaches the same content and Sites only with the
options that chose them. Keep `-w`, `--project`, `--extra-sites-dir`,
`--approved-source`, `--trust-policy` and `--trusted-root` before the command,
and `--source`, `--offline-content`, `-l`, `--site-file`, `--input` and
`--input-file` after it. Leave out options the named command does not
accept. Only `deploy` accepts `--yes`. `validate` also takes no `-p` or
`--describe`, and `inputs` takes neither those nor `-l` or `--site-file`.
For example, after
`siteops --approved-source official --project ops deploy aio-install -l site=munich --yes`
reports a preparation diagnostic, run
`siteops --approved-source official --project ops plan aio-install -l site=munich`.

In CI, request `--output json --projection publishable`. Validation emits a
`ValidationResult`. Planning and deployment retain their own document kinds and
published codes. Each diagnostic's summary, guidance and documentation link comes
from the engine registry, not an exception message.

Diagnostic codes are permanent anchors in this main branch index. A retired
code keeps its section. A remedy that depends on the engine version names the
version it applies to.

Identical public diagnostics are grouped for display with an occurrence count.
JSON retains each record. An occurrence count is not a deployment operation count.
Private output retains the context for each occurrence.
Both JSON projections use registry text and omit exception messages. Authorized
local plain output retains detailed errors.

## content.duplicate-key

Merge repeated YAML or JSON mapping entries, or rename one. The public diagnostic
does not name the key. See [duplicate keys](migrating.md#duplicate-keys).

## content.unknown-field

Use a supported field in its correct container. A Site's operator metadata belongs
in `labels` or `properties`. That advice does not apply to Manifest fields.
Manifest fields, including step fields, are closed, so a field that a newer Site
Ops engine added is refused rather than ignored. Unknown authored names are not published.
See [Site fields](site-configuration.md#what-a-site-file-is-checked-against).

## content.site-selector-misplaced

Neither `selector` nor `siteSelector` belongs in a Site. Move targeting to
`selector` on the Manifest, or pass `-l` to the command.
`siteSelector` was renamed on Manifests in v1.0.0b4 and remains an accepted
deprecated Manifest alias. Renaming a Site field alone does not repair it.

## content.invalid-type

Use the type required by the configuration schema. Quote labels and other fields
that must be text. See [Site fields](site-configuration.md#what-a-site-file-is-checked-against).

## content.required-value-empty

Give the required field a value. Remove an empty Site scalar when its value
should be inherited. An explicit empty scalar overrides the inherited value.

## content.required-field-missing

Supply the required field, or inherit it where supported.
See [preparation checks](migrating.md#preparation-checks).

## content.field-placement-invalid

Move the field to its supported container. Use one Site shape and keep `inherits`
at the top level. Composition metadata and governed resource definitions belong
in Manifest parameter sources.

## content.legacy-resource-selection

Use an ordered list of resource set names. Omit a selection for none, or use `[]`
to clear an inherited selection.
See [resource sets](migrating.md#resource-sets).

## content.condition-invalid

Use a supported `when` expression. Omit `when` or use `null` for an unconditional
operation. See [conditions](manifest-reference.md#supported-syntax).

## content.path-invalid

Keep dynamic paths within the workspace. Use HTTPS where remote inputs are
permitted. See [dynamic parameter paths](parameter-resolution.md#dynamic-parameter-paths).

## content.file-missing

Restore the required file or correct its reference.
See [preparation checks](migrating.md#preparation-checks).

## content.syntax-invalid

Correct the document syntax and encoding. Local validation reports the parser
detail. Public output never includes a source excerpt.

## content.file-unreadable

Check local file access and encoding, then validate again.

## content.schema-unsupported

Use the supported document `apiVersion` and `kind`. A `SiteTemplate` is an
inheritance parent, not a directly deployable Site.

## content.feature-unsupported

A Manifest, or a Manifest it includes, lists a `requiredFeatures` entry that
this Site Ops engine does not support. Install the Site Ops engine that the
content release names. The engine refuses each file before reading its steps,
so nothing is deployed.

## content.step-type-unsupported

A step's `type` is not one the installed Site Ops engine supports. Correct the
type, or omit it for a deployment step. See
[step types](manifest-reference.md#step-types).

## content.other

Inspect the detailed error locally, correct the content, and validate again.
This is the safe fallback for an expected content rejection without a more
specific registered cause. It does not turn an unexpected programming error into
a successful validation.

## Warnings and deprecations

A warning names something to correct that does not stop the command. Codes
that start with `deprecation.` name a spelling that still works and has a
replacement. Other warning codes start with `warning.`. A result with warnings
keeps its status and exit code. See [warnings in results](run-output.md#read-warnings).

## deprecation.manifest-site-selector

Rename `siteSelector` to `selector` on the Manifest. Both spellings select the
same Sites. A Manifest that declares both is rejected. Run `validate` locally
to see the Manifest file in the command log on stderr.

## warning.manifest-site-repeated

Remove the repeated name from the Manifest's `sites` list. Site Ops deploys each
Site once. Run `validate` locally to see the Manifest and Site names in the
command log on stderr.

## warning.cleanup-incomplete

Site Ops could not remove some of its temporary or staging files. The command
outcome is unchanged. The leftovers are usually in the Site Ops temporary
directory, which is `SITEOPS_TEMP_DIR` or the system default as
[temporary files](run-output.md#temporary-files) describes, or in the
`staging` folder of the [Site Ops cache root](cache.md). A local run names
each leftover on stderr by its folder and name, such as
`.../staging/transfer-<id>`, without the rest of the path. When a removal
failed, the reason follows, such as `Access is denied`. The GitHub
Actions and Azure Pipelines templates keep stderr private, so their
summaries show the guidance that names these folders instead.

When output redaction is on, the log names a folder only when Site Ops
created that folder itself, such as the cache's `staging` folder or an engine
scratch directory. Other leftovers appear by their own names, such as
`.../.siteops-cache-<id>` next to the configured cache directory or
`.../siteops-run-<id>` in the temporary directory. The log withholds the
location of a file that Site Ops was writing under a name you chose, such as
a `siteops inputs` output file or an approved source. Look in the folder that
the command was writing to. The reason stays in the log either way. For the
folder that redaction withholds, run the same command locally with
`SITEOPS_REDACT_OUTPUT=0` and keep that output private. Remove leftovers
when no Site Ops command is running, because temporary deployment files can
hold resolved parameter values.

## warning.arc-proxy-stop-forced

A kubectl step's Arc proxy did not stop on request as the step ended, so Site
Ops tried to end the `az connectedk8s proxy` process it started, with the
processes it supervises for that one: every process that one started on
Windows, or every process in its process group on other platforms. Site Ops
then observed that this process exited. The message on stderr says what Site
Ops observed: whether its request to stop reached the proxy, and whether Site
Ops ended the proxy with those processes or the proxy exited after Site Ops
could not end it. In that second
case a process the proxy started, such as the one that holds the connection,
can still be running, holding a local port and a connection to the cluster.
When no Site Ops command is running, look for one and stop it. The step's
outcome is unchanged. A local run names the cluster on stderr. Redacted
output names no cluster.

## warning.arc-proxy-exit-unconfirmed

Site Ops could not confirm that a kubectl step's Arc proxy exited. Either the
`az connectedk8s proxy` process it started, or a process that one started,
outlived the forced stop, or the request to stop it failed.
Such a process may still be running, holding a local port and a connection to
the cluster. When no Site Ops command is running, find it and stop it, with any
process it started. A local run names the cluster on stderr. The step's
outcome is unchanged. When the proxy is one whose local port was in use, Site
Ops starts no other attempt with the same kubeconfig, so the proxy does not
start and the step fails.

## warning.step-reported

A deployment step whose Manifest declares
[`reports.warnings`](manifest-reference.md#step-reports) returned a warning.
The operation outcome is unchanged. Consult the Manifest documentation for
what its steps report. Detailed messages are available in authorized local
stderr, where each line names the Site and step, or in the deployment
outputs in Azure. With output redaction on, the log shows only this
registry text. JSON results record the code once, with `occurrences` for
more than one message.

## warning.step-report-invalid

A deployment step returned a value for its `reports.warnings` output that
does not match the step report contract: an array of at most 16 records,
each with exactly one `message` of 1 to 500 printable characters. The
operation outcome is unchanged, and no message from that value is shown.
Correct the declared warning output in the template.

## Existing preparation diagnostics

Existing `plan.*`, `run.*`, `site.invalid`, `inputs.invalid`,
`inputs.resource.*` and lookup codes retain their meanings and spellings.
Their text also comes from the registry. Use `siteops inputs` for typed input
requirements, `siteops browse` for Manifest selection, and
[plan output](plan-output.md) for executable preparation.

## plan.diagnostic
## run.diagnostic

Inspect the detailed error locally and correct the reported problem.

## plan.validation-failed
## run.validation-failed

Validate the Manifest locally for the file and line, correct the content, and
plan again.

## plan.composition-invalid
## plan.operation-preparation-failed
## plan.parameter-selection-invalid
## run.preparation-invalid

Run `siteops plan <manifest>` locally for the detailed preparation error, with
the options that chose the content and Sites and without `--yes`. Executable
planning repeats composition, parameter file selection and operation
preparation without deploying.

## plan.target-set-incomplete
## run.targeting-incomplete
## plan.targeting-empty
## run.targeting-empty
## plan.targeting-required
## run.targeting-required
## plan.subscription-target-missing
## plan.targeting.conflict

Correct rejected Sites or selection requirements. An incomplete inventory is not
a usable partial plan. Run `siteops plan <manifest> --describe` locally, with
the options that chose the content and Sites and without `--yes`, to see which
Sites match.

## plan.dependency-blocked
## run.dependency-unavailable

A required prior operation is unavailable. Review its outcome and the reference.
For a plan, run `siteops plan <manifest>` locally with the options that chose
the content and Sites for the detailed error.

## plan.compilation-failed
## run.compilation-failed

Inspect the local compiler detail and correct the template or module source.

## plan.capability-unavailable
## run.capability-unavailable

Install the tools needed by the selected steps, then plan again.

## site.invalid
## inputs.invalid

Check the Site structure, then run `siteops validate <manifest> --site-file <file>`
for the file and line, keeping the options that chose the content, such as `-w`
or `--project`. For typed answers, run `siteops inputs <manifest>` with the same
`--input` and `--input-file` answers to see the problem and the declared input
contract. Add `--read-resources` when an answer is an Azure resource ID, because
`inputs` reads declared resources only then. `inputs` does not accept `-l`,
`--site-file`, `-p`, `--describe` or `--yes`.

## lookup.missing
## lookup.incomplete
## lookup.ambiguous

Use `siteops browse` to inspect Manifest choices. Choose an explicit path if name
selection is ambiguous or the inventory is incomplete.

## run.interrupted
## run.progress-reporting-failed

Interruption is distinct from provider failure. Progress reporting errors do not
change observed operation outcomes. See [run output](run-output.md).

## composition.invalid
## operation-preparation.invalid
## operation.dependency-blocked
## parameter-selection.invalid
## validation.failed
## plan.targeting.empty
## plan.targeting.required
## subscription-target.missing
## run-interrupted
## progress-reporting-failed

Local structured results retain these existing code spellings. Their summaries
and guidance come from the same registry as the publishable preparation codes.

## capability.arm-control-plane.missing
## capability.bicep-compiler.missing
## capability.kubectl.missing
## capability.arc-proxy.missing
## compilation.failed
## compilation.input-changed
## compilation.module-unavailable
## compilation.output-invalid
## compilation.source-unreadable
## compilation.timeout
## compilation.tool-missing
## compilation.tool-unavailable

Install required local tools or correct the compiler inputs. These existing
local codes retain their spelling and fixed recovery guidance.

## inputs.resource.invalid-id
## inputs.resource.invalid-type
## inputs.resource.type-mismatch
## inputs.resource.invalid-api-version
## inputs.resource.invalid-observation
## inputs.resource.unsupported-fact
## inputs.resource.unsupported-reference
## inputs.resource.unsupported-provider
## inputs.resource.tool-missing
## inputs.resource.response-limit
## inputs.resource.not-found
## inputs.resource.forbidden
## inputs.resource.not-logged-in
## inputs.resource.subscription-missing
## inputs.resource.cancelled
## inputs.resource.failed
## inputs.resource.subscription-mismatch
## inputs.resource.resource-group-mismatch
## inputs.resource.conflict
## inputs.resource.requirement-unmet
## inputs.resource.requirement-unverified
## inputs.resource.nothing-to-read
## inputs.resource.read-required
## inputs.resource.provider-unavailable

Check the declared input and required read access. Resource input admission is
not a deployment outcome. Run `siteops plan <manifest> --describe` locally, with
the options that chose the content and Sites and without `--yes`, to repeat the
read. Validation does not read Azure resources, so
`inputs.resource.read-required` names that command, or
`siteops inputs <manifest> --read-resources` to preview the Site.

## inputs.resource.timeout

Azure CLI did not finish the resource read within its time limit. The read
changed nothing. Check network access to Azure, then retry. If Azure is
throttling reads, wait a few minutes before you retry, since Azure CLI retries
a throttled read itself until the time limit.

## inputs.resource.throttled
## inputs.resource.server-error

Azure throttled the resource read, or reported a server error for it. The read
changed nothing. For `throttled`, wait a few minutes, then run the command
again. For `server-error`, run the command again later. Azure CLI retries such
a read itself, so when the condition persists the read can end as
`inputs.resource.timeout` instead.

## inputs.resource.tls-verification-disabled

A resource read needs Azure CLI's TLS certificate verification, which
`AZURE_CLI_DISABLE_CONNECTION_VERIFICATION` turns off for any nonempty value,
including `0` and `false`, so the read did not start. Unset the variable.
Behind a proxy that inspects TLS, set `REQUESTS_CA_BUNDLE` to a CA bundle that
also holds the proxy's certificate, as
[Work behind a proxy](https://learn.microsoft.com/cli/azure/use-azure-cli-successfully-troubleshooting#work-behind-a-proxy)
describes.

## inputs.resource.invalid-endpoint

The active Azure CLI cloud's Resource Manager endpoint stopped the read before
any request. For a resource read, Azure CLI refuses to send the read's token to
an endpoint that does not use HTTPS. A resource list checks the endpoint itself
before its first request, and needs an HTTPS address that names only a host and
optionally a port, such as `https://management.azure.com/`. Run `az cloud show`
and check `endpoints.resourceManager`. Then run `az cloud set --name <cloud>` to
select a cloud that has such an endpoint, or
`az cloud update --endpoint-resource-manager <address>` to correct it.

## Content source diagnostics

These codes report a project, approved source or content cache problem that
stopped `validate`, `plan` or `deploy` before it read any content. JSON output
publishes them in an invalid result. Plain output prints the detailed error on
stderr. Any other project, source or cache failure publishes
`source.unavailable`. A local-private document keeps the original code.

## project.missing

The project directory was not found. Pass an existing operator project
directory with `--project`, or run the command from that directory.

## project.io

The project directory or its `siteops.pin` file could not be read. Check local
access to both, then rerun the command.

## project.pin-missing

The project has no workspace pin. Pin a verified release with
`siteops project pin`, or put `-w <workspace>` before the command to use local
content instead.

## project.pin-invalid

The project's workspace pin is invalid. Record it again with
`siteops project pin` rather than editing `siteops.pin` by hand.

## project.trust-required

Verified content needs an approved source or independent trust files. Put
`--approved-source NAME` before the command, or supply both `--trust-policy`
and `--trusted-root`. Enroll a source first with `siteops source enroll NAME`.
A local run names an enrolled source for the publisher on stderr. See
[troubleshooting](troubleshooting.md#verified-content-requires-an-approved-source).

## project.cache-overlap

The project directory and the content cache overlap. Choose them in separate
directory trees. `SITEOPS_CACHE_DIR` selects the cache.

## source.profile-missing

The approved source is not enrolled. Run `siteops source list` to see the
enrolled names, or enroll one with `siteops source enroll NAME`.

## source.profile-expired

The approved source's enrollment has expired. Renew it with
`siteops source enroll NAME`. For a custom policy, remove the name and enroll it
again with reviewed trust files. On a machine that cannot renew online, follow
[Renew on a restricted network](projects.md#renew-on-a-restricted-network).

## cache.missing
## cache.proof-missing

`--offline-content` needs the pinned package and its proof in the cache, and
one of them is missing. Run the command once without `--offline-content` where
the source is reachable, so Site Ops restores the verified package, then work
offline again.

## source.unavailable

Site Ops could not obtain or verify the selected content, for a reason without
its own code here. Run the command locally for the detailed error. Check the
project's pin with `siteops project show`, the approved source with
`siteops source show NAME` and the cache with `siteops cache list`.

## run.execution-setting-invalid

`SITEOPS_ARC_PROXY_WAIT`, `SITEOPS_ARC_PROXY_MAX_PORT_RETRIES` or
`SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS` is set to a value that is not a whole
number from 1 to 999999999, and an operation in the deployment reads it.
`deploy` checks these settings before it submits anything, so nothing was
submitted. The error on stderr names the variable and its default. Correct the
value, or unset it to use the default.

## provider.subscription-not-visible

The target subscription is not visible to the current Azure account.
Check the subscriptions visible to the current account and use an identity with
access to the target subscription. `SubscriptionNotFound` is published only
when it comes from a supported structured Azure error.

## provider.authorization-failed

The current identity is not authorized for the requested operation.
Check the identity and its access at the required Azure scope. For unknown
work, confirm the provider state before another deployment.
The admitted structured Azure code is `AuthorizationFailed`.

## provider.template-invalid

The deployment template or its parameters were rejected.
Correct the template or required parameter inputs, then review a new plan.
Inspect the full provider detail locally or in the Azure activity log.
The admitted structured Azure code is `InvalidTemplate`.

## provider.tool-unavailable

A required local tool is unavailable. Install or repair the tools required by
the selected steps, then plan again.

## provider.timeout

The local execution or observation deadline was reached.
Confirm the provider state before another deployment. A local deadline does
not establish whether cloud work completed.

## provider.check-refused

Reserved for a template that stops a Site through its own check, such as a
Bicep `fail()`. Site Ops does not report this category in this release. Such a
failure currently reports its own category, usually `provider.other`, and its
message names the reason.

## provider.other

The operation failed or its completion could not be established.
Inspect the detailed error locally or in the Azure activity log. Confirm
unknown work before another deployment. Unrecognized or conflicting causes
use this category without an Azure code, including `QuotaExceeded`.

An Azure CLI call of a deployment step that writes more than 64 MiB to
standard output or standard error also reports this category. Site Ops stops
the call with the processes it supervises. When it confirms that they stopped,
the message names the stream. Otherwise the message says that Site Ops could
not confirm that the call and those processes stopped. ARM limits keep a
deployment record far below that size, so inspect the step's Azure CLI output
locally to find what produced it. A submission whose result Site Ops did not
read stays unknown, so confirm the deployment state in Azure before another
deployment. Other Azure CLI calls report their own outcome: a resource read has
smaller limits and its own code, a template compilation fails, and an Arc
proxy's output has no byte limit.

A deployment step also reports this category with one of these messages when
Site Ops cannot supervise its Azure CLI call to the end:

- `Site Ops could not confirm that Azure CLI and every process it started
  stopped.` On Linux and macOS the message ends `every process in its process
  group stopped.` Site Ops stopped the call but could not confirm that its
  processes exited. Treat the step's Azure work as unknown and confirm it in
  Azure before another deployment. End any process from the call that is still
  running.
- `Site Ops could not supervise Azure CLI, so it did not let it run.` The
  operating system did not let Site Ops place the call in a process tree it
  supervises, so the call never ran and nothing reached Azure. Retry the
  command.
- `Site Ops could not read the output of Azure CLI.` Site Ops stopped the call
  because it could not read its output, for example when the system could not
  start another thread. Azure CLI may already have sent its request, so confirm
  the deployment state in Azure before you retry.
- `Site Ops cannot supervise Azure CLI while SIGCHLD is ignored or has a
  handler, because either can discard its exit status. Set SIGCHLD to its
  default action first.` On Linux and macOS, Site Ops runs Azure CLI only while
  SIGCHLD has its default action, so the call never ran. The `siteops` command
  restores a SIGCHLD it starts with ignored, so this message comes from a
  program that runs Site Ops in its own process. Restore the default action
  there before it calls Site Ops.

A wait step treats a poll that fails in one of these ways, or by exceeding
the output limit above, as a failed poll and keeps polling. When it stops
after too many consecutive failed polls, it reports this category.

Provider groups count logical Site Ops operations, not provider attempts,
Sites or nested ARM operations. Failed and unknown groups stay distinct.
Their counts reconcile with the existing operation counters.

## CI result rendering

Copy `scripts/render-siteops-output.py` with updated automation templates.
It uses standard Python, validates the publishable envelope and field bounds,
and encodes logging and Markdown delimiters. It does not import the engine.
It renders `ValidationResult`, `DeploymentPlan` and `DeploymentRun` documents.
Older supported documents can omit optional diagnostic fields and provider
groups. The adapter validates counts and preserves the actual operation exit.

Malformed details print `Diagnostic details are unavailable.` without replacing
a validated status, counts or operation exit. An engine that rejects the new
flags exits with code 2 and gets a fixed engine/template release mismatch
message. Templates never print captured private stderr or probe by retrying
without the flags.
