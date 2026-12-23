# Site Ops diagnostics

Use a diagnostic code to identify the next action without publishing Site values,
paths or provider messages. Validate the same Manifest locally for file and line
details of most content diagnostics:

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

Use a supported field in its correct container. Site and Manifest fields,
including step fields, are closed, so a field that a newer Site Ops engine
added is refused rather than ignored, and it needs that engine. Otherwise, a
Site's operator metadata belongs in `labels` or `properties`. Unknown authored
names are not published.
See [Site fields](site-configuration.md#what-a-site-file-is-checked-against).

## content.site-selector-misplaced

Neither `selector` nor `siteSelector` belongs in a Site. Move targeting to
`selector` on the Manifest, or pass `-l` to the command.
`siteSelector` was renamed on Manifests in v1.0.0b4 and remains an accepted
deprecated Manifest alias. Renaming a Site field alone does not repair it.

## content.invalid-type

Use the type required by the configuration schema. Quote labels and other fields
that must be text. See [Site fields](site-configuration.md#what-a-site-file-is-checked-against).

A Site's `requiredFeatures` takes a list of feature names, at most 64 unique
names across the Site's files. A name is lowercase, starts with a letter and
ends in a version, such as `step-reports/v1`, with a dotted namespace for a
content feature, such as `aio.role-assignment-control/v1`. Local output names
the file. See [required features](site-configuration.md#required-features).

The same code refuses content whose
[content interface](content-interface.md),
`contracts/content-interface.yaml`, is invalid. Correct the document. Content
with an invalid interface is refused, never read as having none.

It also refuses a Site file that sets a setting the content interface lists to
`null` or to another type than the setting takes, or that sets a key above
such a setting to a value other than a mapping or `null`. Local output names
the file. Remove a `null` to inherit the value, or set the type the setting
takes, such as `true` or `false` without quotes for a boolean, or a mapping
above it.

Planning refuses with this code an integer that Python cannot write in
decimal, one with more than 4,300 digits by default, where a deployment
receives it or a template or condition reads it as text. Write it as a string.
It also refuses a number that is not finite, `.nan`, `.inf` or `-.inf`, where
a deployment receives it, since JSON has no such number. Write a finite number
or a string.

A Site that a Python caller passes is a `siteops.models.Site`, not a subclass
of it, and holds only the plain types that reading a Site file gives: `dict`,
`list`, `tuple`, `set`, `str`, `int`, `float`, `bool`, `None`, `bytes`, `date`
and `datetime`, in a fixed offset without a name or in none. This code refuses
any other type, a subclass such as `OrderedDict`, `defaultdict` or a string
enum included. Local output names the setting and the type. Pass the plain
value that your class stands for.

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

The same code reports a value that its YAML type cannot hold, such as the date
`2026-02-30` or `!!int abc`, with its line and without the value. Correct the
value, or quote it to keep it as text.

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

## content.site-feature-unsupported

A Site's `requiredFeatures` lists a feature that the selected content or the
installed Site Ops engine does not provide. The refusal is the protection:
content or an engine without the feature would ignore the settings that need
it, such as creating the role assignments that a skip leaves to an
administrator. Nothing is deployed. Local output names the Site and the
feature.

- A content feature has a dot in its name, such as
  `aio.role-assignment-control/v1`. Select a content release that provides it
  with `siteops project pin` or `--source`, or update a local `-w` workspace.
- An engine feature has no dot. Install the Site Ops engine that the content
  release names. A Site that needs a newer engine fails to load, so a command
  that loads every Site, such as one that selects Sites by label with `-l`, also
  reports it when the Site is not selected. A content feature written
  without its namespace reads as an engine feature, so local output then
  reminds you of the dot.

Remove a feature only together with the settings that need it. See
[required features](site-configuration.md#required-features).

## content.site-feature-undeclared

A Site sets a setting that needs a content feature, and its `requiredFeatures`
does not list that feature. Content without the feature ignores the setting,
so a Site that relies on it lists the feature, and older content then refuses
the Site rather than deploying without the setting. Local output names the
Site, the setting and the feature. With the shipped AIO content, a role skip
set to `true` needs `aio.role-assignment-control/v1`. Add the feature to the
Site's `requiredFeatures`. A Site saved with
`siteops inputs <manifest> --save-site FILE` lists the features its answers
need. A Site that sets a setting to the value it has when left out, such as
`false` for a skip, needs no feature. See
[required features](site-configuration.md#required-features).

## content.site-path-conflict

One Site file, or one manifest or step parameter file, sets a setting under
both its old and its new name, which is refused even when the values are
equal. A parameter file is also refused when its names, once they resolve for
a Site, give it both names. Local output names the file, and the Site in that
case. Keep the new name and remove the old one in that file. See
[renamed settings](content-interface.md#renamed-settings).

## content.site-path-templated

A Site file names a parameter with a template, such as
`"{{ site.labels.roleSkip }}": true`, in a mapping that holds, or leads to, a
setting the selected content declares or renamed. For the shipped AIO content,
that is the top level of `parameters`. Deployment resolves the name later, so
validation could not tell whether the Site sets a setting that needs a
feature, or a renamed one. Local output names the file and the parameter.
Write that parameter name without a template. A template in a name nested
outside those mappings still works, such as one under `siteRoles` with the
shipped AIO content. See
[templates in a parameter name](site-configuration.md#templates-in-a-parameter-name).

## content.site-set-in-text

A template writes a YAML set (`!!set`) from a Site, or a value that holds one,
into other text, or a `when` condition compares one with text. A set has no
fixed order, so the text, such as a resource name, could change from one run to
the next. Local output names the Site and the setting. Write the setting as a
list, or as the exact text. A value that is one whole reference, such as
`{{ site.properties.tags }}`, writes no text and is not refused with this code.

`siteops validate` reports one that a Manifest parameter file, a file path or a
condition reads. `siteops plan` also reports one in the Site's `parameters` and
in a step's own parameter files and fields, which it resolves for the
deployment.

## content.value-not-deployable

A deployment, or a text such as a resource name, would receive a number that
Site Ops cannot write: `.nan`, `.inf` or `-.inf`, which JSON does not have, or
an integer past Python's digit limit, 4,300 digits by default. Write a finite
number or a string. Run `siteops plan` to see the setting or the parameter,
since `siteops validate` does not resolve every deployment parameter.

## content.site-too-large

A Site, or a file it merges, holds more than 100,000 values, counting each
use of a YAML alias, nests more than 100 levels deep, or holds a mapping or
list that contains itself. Site Ops
reads each Site file in bounded memory and time as it loads, before it
merges the file with its parents and overlays or lists its values, and
checks the Site that the files merge into the same way, so the Site fails
to load. A command that loads every Site, such as one that selects Sites by
label with `-l`, also reports it when the Site is not selected.
Validation, planning and deployment refuse a Site built in Python past
either limit the same way, including one whose mapping key or
`requiredFeatures` nests too deep.
Local output names the file, the files that the Site merges, or the Site
when it has no file. Write repeated values with fewer YAML aliases, nest
values in fewer levels, and remove any alias that refers back to the value
that holds it.

## content.yaml-too-large

A YAML file is larger than the 4 MiB that Site Ops reads. Site Ops reads at
most that much of each Site, SiteTemplate, overlay, YAML parameter file,
Manifest, include and parameter composition contract, and refuses a larger
file before it parses it. The diagnostic names the file. Split Site values
into a SiteTemplate and overlays, parameter values into several files, and
Manifest steps into included files. Shorten a composition contract, or split
it into several that the Manifest lists in `parameterCompositions`, keeping
each reference rule with the collections it names. `--site-file`, input
contracts and answer files keep their 128 KiB limit. When a package build
reports this code for a file that is not a Manifest, see
[Produce from a reviewed commit](workspace-packages.md#produce-from-a-reviewed-commit).

## content.yaml-too-deep

A YAML file nests more than 100 levels deep as written. Site Ops counts
nesting as the file writes it, before it builds any value, so a mapping
written inline under a merge key `<<` counts although the merge removes it.
The diagnostic names the file and the line where reading stopped. Write the
value with fewer levels, or move an inline `<<` mapping to an anchor at a
shallower level and merge it through an alias.

## content.yaml-too-many-aliases

A YAML file takes almost all of its values from aliases. Once more than 100
values come from aliases and more than 1,000 are read, aliases may supply at
most 99 percent of a file's values, a share that falls to 10 percent at
4,000,000 values, as Go's yaml.v3 allows. A merge key `<<` counts when it
merges an alias. The diagnostic names the file and the line where reading
stopped. Write repeated values out, or reuse fewer aliases.

This rule covers the files that the 4 MiB limit covers. `--site-file`, input
contracts, answer files, content interfaces and the files that `browse` reads
have smaller limits on size and nesting instead, which count each use of an
alias.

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

## deprecation.site-path-renamed

A Site sets a setting under a name that the selected content has renamed. The
old name still works and keeps its meaning: Site Ops passes the value to
templates under the new name, and a `{{ site.parameters.* }}` reference to the
old name still reads it.
Each selected Site warns once for each renamed setting it uses, on
`validate`, `plan` and `deploy`, and a JSON result counts each Site. Sites
that share the warning's text, such as Sites that inherit the setting from
one template, print it once, and a plain plan labels it with the number of
Sites. Content from before the rename reads only the old name, so once every
pipeline that reads the file that the local output names uses content with
the new name, use the new name in that file. When the local output also names
a feature, wait as well for Site Ops v1.0.0b8 or later in each of those
pipelines, since an earlier engine refuses a Site that lists one. A run that selects Sites by label with
`-l` reads every Site file in its Site directories, so that includes
pipelines that do not deploy the Site. When the local output also names a
feature, add it to that file's `requiredFeatures`, since the new name with
that value needs it. Run
`validate` locally, with the options that chose the content and Sites, to see
the Site file in the command log on stderr. A file
that sets both names is refused with
[`content.site-path-conflict`](#contentsite-path-conflict).

## deprecation.parameter-path-renamed

A manifest or step parameter file sets a parameter under a name that the
selected content has renamed. The old name still works and keeps its meaning:
Site Ops carries the value under the new name before the parameter tiers
merge, so the documented precedence holds whichever name each file uses. Each
parameter file warns once for each renamed parameter it sets, as written or
once its names resolve for a Site, on `validate`, `plan` and `deploy`.
Content from before the rename reads only the old name, so once every
pipeline that reads the file that the local output names uses content with
the new name, use the new name in that file. A parameter file carries no
`requiredFeatures`, so the advice names none. Run `validate` locally, with
the options that chose the content and Sites, to see the parameter file in
the command log on stderr. A file that sets both names is refused with
[`content.site-path-conflict`](#contentsite-path-conflict), and then does not
also warn.

## warning.manifest-site-repeated

Remove the repeated name from the Manifest's `sites` list. Site Ops deploys each
Site once. Run `validate` locally to see the Manifest and Site names in the
command log on stderr.

## warning.site-labels-cleared

A Site overlay or template writes `labels:` with no value under `metadata` and
has no `spec` mapping, so it clears the labels that earlier files of the Site
set, and a selector on those labels no longer matches the Site. Local output
names the files. Add `spec: {}` to the file to keep the labels, or remove
`labels:` from it. Site Ops warns once for each Site and file, for every Site
that it loads, selected or not. In any other Site file, `labels:` with no value
keeps the labels.

## warning.site-path-near-miss

A Site sets a key that misspells a setting that the selected content declares
in its [content interface](content-interface.md): a different case, a trailing
`s` after two letters on a setting of 3 characters or more, or typing errors in
letters that keep every word of the name, at most one in a word of 4 to 7
letters, two in a longer word, and only a swap of two letters in a 3 letter
word. The edits keep every number and punctuation mark and never edit a
version that the setting's name holds, such as `v2`. A letter that the key
attaches to a number is edited like any other, so `registerV7` can warn for
`registerx7`. A key that leaves out, adds or rewords a word, or makes two
edits together at the start or end of a word other than a swap, such as `un`
in `uninstall` or `pr` for `d` in `deactivate`, does not warn, since it can
mean another setting, so check that the plan lists each setting you set under
`Settings changed from their defaults:`.
When two to four settings are equally close, the warning names them all. A misspelled setting
is ignored, so correct the name. `plan` and `deploy` check once templates
compile, and warn once for each Site and key. A top level parameter warns
only when a deployment step runs for the Site and none of its templates
accepts the key.
A Site whose preparation or template compilation failed is not checked.
`validate` and `plan --describe` compile no templates and do not check. Run
`plan` locally, with the options that chose the content and Sites, to see the
Site, the key and the suggested name under the plan's `Diagnostics:`.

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

When the denied action is `Microsoft.Authorization/roleAssignments/write`,
the content writes role assignments that the identity may not write.
[AuthorizationFailed](troubleshooting.md#authorizationfailed) shows the
condition that delegates only those roles. With the shipped AIO content, to
have an administrator grant them instead, set `skipAllRoleAssignments: true`
with `aio.role-assignment-control/v1` in the Site's `requiredFeatures`, as
[deploy without role assignment rights](ci-cd-setup.md#deploy-without-role-assignment-rights)
shows.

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
