# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Closed public diagnostics and immutable content validation results."""

from __future__ import annotations

import json
import logging
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from typing import Any, Iterable, Iterator, Mapping, NamedTuple

_INDEX = "https://github.com/Azure/digital-ops-scale-kit/blob/main/docs/diagnostics.md"
# A command that repeats a stage needs the options that chose the content and
# the Sites, and none that only the reporting command accepts.
_SAME_SELECTION = (
    "Keep the options that chose the content and Sites: `-w`, `--project`, `--extra-sites-dir`, "
    "`--approved-source`, `--trust-policy` and `--trusted-root` before the command, and `--source`, "
    "`--offline-content`, `-l`, `--site-file`, `--input` and `--input-file` after it."
)
LOCAL_REPRODUCTION = (
    "Run `siteops validate <manifest>` locally for the file and line. " + _SAME_SELECTION
    + " Leave out `--yes`, `-p` and `--describe`, which `validate` does not accept."
)
# Each diagnostic names the command that repeats its stage. `validate` checks
# content without reading Azure resources or preparing operations, so later
# stages name `plan` instead.
TARGETING_REPRODUCTION = (
    "Run `siteops plan <manifest> --describe` locally to see which Sites match. " + _SAME_SELECTION
    + " Leave out `--yes`, which only `deploy` accepts."
)
READ_REPRODUCTION = (
    "Run `siteops plan <manifest> --describe` locally to repeat the read. " + _SAME_SELECTION
    + " Leave out `--yes`, which only `deploy` accepts."
)
PREPARATION_REPRODUCTION = (
    "Run `siteops plan <manifest>` locally for the detailed error. " + _SAME_SELECTION
    + " Leave out `--yes`, which only `deploy` accepts."
)
BICEP_COMPILER_SUMMARY = (
    "Azure CLI (`az`) with Bicep is required for Bicep template steps. Install "
    "Azure CLI from https://aka.ms/installazurecli, run `az bicep install`, "
    "then rerun the command."
)
CAPABILITY_SUMMARIES = {
    "capability.arm-control-plane.missing": (
        "Azure CLI (`az`) is required for deployment and wait steps. Install "
        "it from https://aka.ms/installazurecli, then rerun the command."
    ),
    "capability.bicep-compiler.missing": BICEP_COMPILER_SUMMARY,
    "capability.kubectl.missing": (
        "kubectl is required for kubectl steps. Install it from "
        "https://kubernetes.io/docs/tasks/tools/, then rerun the command."
    ),
    "capability.arc-proxy.missing": (
        "Azure CLI (`az`) and its connectedk8s extension are required for "
        "kubectl steps. Install Azure CLI from https://aka.ms/installazurecli, "
        "run `az extension add --name connectedk8s`, then rerun the command."
    ),
}
_SUBJECTS = frozenset({
    "site", "manifest", "parameters", "include", "reference", "composition",
    "inputs", "template", "targeting", "workspace",
})
_MODEL_FIELDS = {
    "site": frozenset({
        "apiVersion", "kind", "name", "description", "inherits", "subscription",
        "resourceGroup", "location", "labels", "properties", "parameters", "requiredFeatures",
        "metadata", "spec",
    }),
    "manifest": frozenset({
        "apiVersion", "kind", "name", "description", "metadata", "spec", "sites",
        "selector", "siteSelector", "parallel", "parameters", "parameterCompositions",
        "requiredFeatures", "steps",
    }),
}


@dataclass(frozen=True)
class RegistryCode:
    """A registered member, not producer supplied public text."""

    value: str
    source_alias: str | None = None


@dataclass(frozen=True)
class PublicEntry:
    code: str
    summary: str
    guidance: str
    documentation: str


@dataclass(frozen=True)
class _Definition:
    member: RegistryCode
    summary: str
    guidance: str
    reproduction: str | None = None
    addenda: tuple[tuple[str, str], ...] = ()


def _definition(
    code: str, summary: str, guidance: str, *, reproduction: str | None = None,
    addenda: tuple[tuple[str, str], ...] = (),
) -> _Definition:
    return _Definition(RegistryCode(code), summary, guidance, reproduction, addenda)


_CONTENT = (
    ("duplicate-key", "A mapping contains a duplicate key.", "Merge the repeated entries or rename one."),
    ("unknown-field", "A configuration document contains an unrecognized key.",
     "Use a supported field in the correct container."),
    ("site-selector-misplaced", "A Site contains Manifest targeting fields.",
     "Move targeting to selector on the Manifest, or pass -l to the command. "
     "Neither selector nor siteSelector belongs in a Site."),
    ("invalid-type", "A configuration field has an invalid value type.",
     "Use the type required by the configuration schema. Quote values that must be text."),
    ("required-value-empty", "A required configuration field has no value.",
     "Provide a value for the required field."),
    ("required-field-missing", "A required configuration field is missing.", "Supply the required field."),
    ("field-placement-invalid", "A configuration field is in the wrong container.",
     "Move the field to its supported container."),
    ("legacy-resource-selection", "A resource set selection uses the legacy scalar form.",
     "Use an ordered list of resource set names. Omit the selection for none, or use [] to clear inheritance."),
    ("condition-invalid", "An operation or include condition is invalid.",
     "Use a supported when expression. Omit when or use null for an unconditional operation."),
    ("path-invalid", "A configuration path is not permitted.",
     "Use a path accepted by the selected workspace boundary. Keep dynamic paths within the "
     "workspace and use HTTPS where remote inputs are permitted."),
    ("file-missing", "A required configuration file was not found.",
     "Restore the required file or correct its reference."),
    ("syntax-invalid", "A configuration document could not be parsed.",
     "Correct the document syntax and encoding."),
    ("file-unreadable", "A configuration file could not be read.",
     "Check local file access and encoding, then validate again."),
    ("schema-unsupported", "A configuration document uses an unsupported schema or kind.",
     "Use the supported document apiVersion and kind."),
    ("feature-unsupported", "A Manifest requires a Site Ops feature that this engine does not support.",
     "Install the Site Ops engine that the content release names."),
    ("site-feature-unsupported", "A Site needs a feature that the selected content or engine does not provide.",
     "The refusal keeps content or an engine that cannot honor the Site's settings from ignoring them. For a "
     "content feature, whose name has a dot, select a content release that provides it with `siteops project pin` "
     "or `--source`, or update a local workspace. For an engine feature, install the Site Ops engine that the "
     "content release names. Remove a feature only together with the settings that need it."),
    ("site-feature-undeclared", "A Site uses a setting whose feature it does not declare.",
     "Add the feature to the Site's `requiredFeatures`, so content that cannot honor the setting refuses the "
     "Site. Local output names the setting and the feature. "
     "`siteops inputs <manifest> --save-site FILE` writes it into a new Site file."),
    ("site-path-conflict", "A Site file or parameter file sets one setting under both its old and new names.",
     "Keep the new name and remove the old one in that file."),
    ("site-path-templated", "A Site uses a template in a parameter name where the content declares settings that "
     "validation checks.",
     "Write that parameter name without a template, so validation sees which setting the Site sets."),
    ("site-set-in-text", "A template or condition reads a set from a Site as text.",
     "A set has no fixed order, so the text, such as a resource name, could change from one run to the next. "
     "Write the setting as a list, or as the exact text. Local output names the Site and the setting."),
    ("value-not-deployable", "A deployment or a text would receive a number that Site Ops cannot write.",
     "JSON has no number that is not finite, such as `.nan`, and Python writes no integer past its digit limit, "
     "4,300 digits by default. Write a finite number or a string. Local output names the setting or the parameter."),
    ("site-too-large", "A Site, or a file it merges, holds more values or levels than Site Ops reads, counting "
     "each use of a YAML alias, or a value that contains itself.",
     "Site Ops checks each Site file as it loads, and the Site that its files merge into, so the Site fails to "
     "load, and a command that loads every Site, such as one that selects Sites by label with `-l`, reports it "
     "even when it does not select that Site. Write repeated values with fewer YAML aliases, nest values in "
     "fewer levels, and remove any alias that refers back to the value that holds it."),
    ("yaml-too-large", "A YAML file is larger than the 4 MiB that Site Ops reads.",
     "Site Ops refuses a larger Site, parameter, Manifest or composition file before it parses it."),
    ("yaml-too-deep", "A YAML file nests more than 100 levels deep as written.",
     "Site Ops counts nesting as the file writes it, including a mapping written inline under a merge key `<<`, "
     "and refuses the file before it builds any value. Write the value with fewer levels, or move an inline "
     "`<<` mapping to an anchor at a shallower level and merge it through an alias."),
    ("yaml-too-many-aliases", "A YAML file takes almost all of its values from aliases.",
     "Once more than 100 values come from aliases and more than 1,000 are read, aliases may supply at most 99 "
     "percent of a file's values, a share that falls to 10 percent at 4,000,000 values, as Go's yaml.v3 "
     "allows. A merge key `<<` counts as an alias. Write repeated values out, or reuse fewer aliases."),
    ("step-type-unsupported", "A step names a type that this engine does not support.",
     "Use a supported step type, or omit type for a deployment step. Content written for a newer "
     "Site Ops engine needs that engine."),
    ("other", "Configuration validation reported an unclassified problem.",
     "Inspect the detailed error locally, correct the content, and validate again."),
)
_ADDENDA = {
    "unknown-field": (
        ("site", "A field that a newer Site Ops engine added needs that engine. Otherwise, put operator metadata "
                 "in labels or properties."),
        ("manifest", "A field that a newer Site Ops engine added needs that engine."),
    ),
    "site-selector-misplaced": (
        ("site", "siteSelector was renamed to selector on Manifests in v1.0.0b4."),
    ),
    "required-value-empty": (("site", "Remove an empty scalar when the value should be inherited."),),
    "required-field-missing": (("site", "Inherit it from a SiteTemplate where supported."),),
    "field-placement-invalid": (
        ("site", "Use one Site shape and keep inherits at the top level."),
        ("composition", "Composition metadata and governed resource definitions belong in Manifest parameter sources."),
    ),
    "schema-unsupported": (("site", "Use SiteTemplate only as an inheritance parent."),),
    "yaml-too-large": (
        ("site", "Split its values into a SiteTemplate and overlays."),
        ("parameters", "Split its values into several files."),
        ("manifest", "Split its steps into included files."),
        ("composition", "Shorten the contract, or split it into several that the Manifest lists in "
                        "`parameterCompositions`, keeping each reference rule with the collections it names."),
    ),
}
# Validation resolves no deployment parameter, so a value refused there needs `plan` to repeat it.
_PREPARED_CONTENT = frozenset({"site-set-in-text", "value-not-deployable"})
_definitions = [
    _definition(
        f"content.{code}", summary, guidance, addenda=_ADDENDA.get(code, ()),
        reproduction=PREPARATION_REPRODUCTION if code in _PREPARED_CONTENT else LOCAL_REPRODUCTION,
    )
    for code, summary, guidance in _CONTENT
]
_PROVIDERS = (
    ("subscription-not-visible", "The target subscription is not visible to the current Azure account.",
     "Check the subscriptions visible to the current account and use an identity with access to the target subscription."),
    ("authorization-failed", "The current identity is not authorized for the requested operation.",
     "Check the identity and its access at the required Azure scope. For unknown work, confirm the provider state before another deployment."),
    ("template-invalid", "The deployment template or its parameters were rejected.",
     "Correct the template or required parameter inputs, then review a new plan. Inspect the full provider detail locally or in the Azure activity log."),
    ("tool-unavailable", "A required local tool is unavailable.",
     "Install or repair the tools required by the selected steps, then plan again."),
    ("timeout", "The local execution or observation deadline was reached.",
     "Confirm the provider state before another deployment. A local deadline does not establish whether cloud work completed."),
    ("other", "The operation failed or its completion could not be established.",
     "Inspect the detailed error locally or in the Azure activity log. Confirm unknown work before another deployment."),
    ("check-refused", "A template's own check stopped this Site.",
     "The template refused through its own check, such as a Bicep fail(), and the Site's later steps did not "
     "run. Its message names the reason. Correct what it names, then deploy again."),
)
_definitions.extend(_definition("provider." + code, summary, guidance) for code, summary, guidance in _PROVIDERS)
_PROVIDER_CATEGORIES = frozenset(code for code, _, _ in _PROVIDERS)
_AZURE_CODES = {
    "SubscriptionNotFound": "subscription-not-visible",
    "AuthorizationFailed": "authorization-failed",
    "InvalidTemplate": "template-invalid",
}
_LEGACY = {
    "plan.diagnostic": "Plan processing reported a diagnostic.",
    "run.diagnostic": "The deployment run reported a diagnostic.",
    "plan.composition-invalid": "Resource composition failed.",
    "plan.operation-preparation-failed": "Operation preparation failed.",
    "plan.parameter-selection-invalid": "Parameter file selection failed.",
    "plan.validation-failed": "Manifest validation failed.",
    "run.validation-failed": "Manifest validation failed.",
    "run.preparation-invalid": "Preparation failed before execution started.",
    "plan.target-set-incomplete": "The selected target set is incomplete.",
    "run.targeting-incomplete": "The selected target set is incomplete.",
    "plan.targeting-empty": "No Sites matched the selected criteria.",
    "run.targeting-empty": "No Sites matched the selected criteria.",
    "plan.targeting-required": "The manifest has no targeting.",
    "run.targeting-required": "The manifest has no targeting.",
    "plan.subscription-target-missing": "A required subscription target is missing.",
    "plan.dependency-blocked": "A required prior operation is unavailable.",
    "run.dependency-unavailable": "A required prior operation is unavailable.",
    "site.invalid": "The supplied Site file is invalid.",
    "inputs.invalid": "Typed Site inputs are unavailable or invalid.",
    "plan.targeting.conflict": "The supplied Site conflicts with the selected target requirements.",
    "lookup.missing": "Manifest not found.",
    "lookup.incomplete": "Name lookup requires a complete inventory.",
    "lookup.ambiguous": "Manifest selection is ambiguous.",
    "plan.compilation-failed": "Template compilation failed.",
    "run.compilation-failed": "Template compilation failed.",
    "plan.capability-unavailable": "A required local tool is unavailable.",
    "run.capability-unavailable": "A required local tool is unavailable.",
    "run.interrupted": "Execution was interrupted before every operation finished.",
    "run.progress-reporting-failed": "Progress reporting stopped before execution completed.",
}
_TOOL_GUIDANCE = (
    "Install the tools required by the selected steps. Azure CLI is available at "
    "https://aka.ms/installazurecli. For Bicep, run `az bicep install`. For Arc proxy access, "
    "run `az extension add --name connectedk8s`. Install kubectl from "
    "https://kubernetes.io/docs/tasks/tools/, then plan again."
)
_GUIDANCE = {
    "plan.targeting-required": "Add sites or selector to the Manifest, or pass -l <key>=<value>.",
    "run.targeting-required": "Add sites or selector to the Manifest, or pass -l <key>=<value>.",
    "plan.target-set-incomplete": "Correct the Site loading diagnostics or select explicit valid Sites.",
    "run.targeting-incomplete": "Correct the Site loading diagnostics or select explicit valid Sites.",
    "run.dependency-unavailable": (
        "Review the outcome of the earlier operation whose outputs this operation reads, "
        "and correct that failure first."
    ),
    "site.invalid": (
        "Correct the Site file. Run `siteops validate <manifest> --site-file <file>` locally for the file "
        "and line. Keep the options that chose the content: `-w`, `--project`, `--extra-sites-dir`, "
        "`--approved-source`, `--trust-policy` and `--trusted-root` before the command, and `--source` and "
        "`--offline-content` after it. Leave out `--yes`, `-p` and `--describe`, which `validate` does not "
        "accept."
    ),
    "inputs.invalid": (
        "Run `siteops inputs <manifest>` locally with the same answers to see the problem and the declared "
        "input contract. Keep the options that chose the content and answers: `-w`, `--project`, "
        "`--approved-source`, `--trust-policy` and `--trusted-root` before the command, and `--source`, "
        "`--offline-content`, `--input` and `--input-file` after it. Add `--read-resources` when an answer is "
        "an Azure resource ID, because `inputs` reads declared resources only then. Leave out `--yes`, `-p`, "
        "`-l` and `--site-file`, which `inputs` does not accept."
    ),
    "lookup.missing": "Run `siteops browse` to list Manifests, then use an exact name or path.",
    "lookup.incomplete": "Use an explicit Manifest path. Run `siteops browse` to list Manifests and their paths.",
    "lookup.ambiguous": "Use an explicit Manifest path. Run `siteops browse` to list Manifests and their paths.",
}
# The command that repeats each preparation stage. Interruption, tool and
# compiler codes, lookups and the inputs stage carry their own guidance.
_REPRODUCTIONS = {
    **dict.fromkeys(("plan.validation-failed", "run.validation-failed"), LOCAL_REPRODUCTION),
    **dict.fromkeys((
        "plan.target-set-incomplete", "run.targeting-incomplete", "plan.targeting-empty",
        "run.targeting-empty", "plan.targeting-required", "run.targeting-required",
        "plan.targeting.conflict", "plan.subscription-target-missing",
    ), TARGETING_REPRODUCTION),
    **dict.fromkeys((
        "plan.composition-invalid", "plan.operation-preparation-failed", "plan.parameter-selection-invalid",
        "run.preparation-invalid", "plan.dependency-blocked",
    ), PREPARATION_REPRODUCTION),
}
for _code, _summary in _LEGACY.items():
    _tool = _code.endswith("capability-unavailable")
    _definitions.append(_definition(
        _code, _summary,
        _TOOL_GUIDANCE if _tool else _GUIDANCE.get(
            _code, "Inspect the detailed error locally and correct the reported problem.",
        ),
        reproduction=_REPRODUCTIONS.get(_code),
    ))
_RESOURCE_SUMMARIES = {
    "invalid-id": "The resource ID is invalid.",
    "invalid-type": "The resource type is invalid.",
    "type-mismatch": "The resource ID does not have the required type.",
    "invalid-api-version": "The resource API version is invalid.",
    "invalid-observation": "The resource observation is invalid.",
    "unsupported-fact": "The requested resource fact is unsupported.",
    "unsupported-reference": "The requested resource relationship is unsupported.",
    "unsupported-provider": "The resource reader is unavailable.",
    "tool-missing": "The resource reader's local tool is unavailable.",
    "timeout": "The resource read reached its deadline.",
    "response-limit": "The resource read exceeded its output limit.",
    "not-found": "The resource was not found.",
    "forbidden": "The current identity cannot read the resource.",
    "not-logged-in": "The current Azure CLI session is not signed in.",
    "subscription-missing": "The subscription is not visible to the current Azure account.",
    "cancelled": "The resource read was cancelled.",
    "throttled": "Azure throttled the resource read.",
    "server-error": "Azure reported a server error for the resource read.",
    "tls-verification-disabled": "Azure CLI TLS certificate verification is turned off.",
    "invalid-endpoint": "The active Azure CLI cloud's Resource Manager endpoint is not a supported HTTPS address.",
    "failed": "The resource read failed.",
    "subscription-mismatch": "The resource conflicts with the Site subscription.",
    "resource-group-mismatch": "The resource conflicts with the required resource group.",
    "conflict": "Resource inputs conflict with other supplied inputs.",
    "requirement-unmet": "A required resource fact was not observed.",
    "requirement-unverified": "A required resource fact has not been verified.",
    "nothing-to-read": "No active resource input was supplied.",
    "read-required": "Validation does not read Azure resources.",
    "provider-unavailable": "The selected resource reader is unavailable.",
}
_RESOURCE_GUIDANCE = {
    "tool-missing": "Install Azure CLI from https://aka.ms/installazurecli, then read the declared resource again.",
    "not-logged-in": "Run `az login` locally with the intended identity, then read the declared resource again.",
    "subscription-missing": (
        "The subscription is not visible to the account signed in to Azure CLI. "
        "Use an identity with read access to the required subscription."
    ),
    "timeout": (
        "The read changed nothing. Check network access to Azure, then retry. If Azure is throttling reads, "
        "wait a few minutes before you retry."
    ),
    "throttled": "The read changed nothing. Wait a few minutes, then run the command again.",
    "server-error": "The read changed nothing. Run the command again later.",
    "tls-verification-disabled": (
        "The read did not start. Unset AZURE_CLI_DISABLE_CONNECTION_VERIFICATION, which turns off TLS "
        "certificate verification for any nonempty value, including 0 and false. Behind a proxy that "
        "inspects TLS, set REQUESTS_CA_BUNDLE to a CA bundle that also holds the proxy's certificate, as "
        "https://learn.microsoft.com/cli/azure/use-azure-cli-successfully-troubleshooting#work-behind-a-proxy "
        "describes. Then run the command again."
    ),
    "invalid-endpoint": (
        "The read did not start. Run `az cloud show` and check `endpoints.resourceManager`. It must be an HTTPS "
        "address that names only a host and optionally a port, such as https://management.azure.com/. Run "
        "`az cloud set --name <cloud>` to select a cloud that has such an endpoint, or "
        "`az cloud update --endpoint-resource-manager <address>` to correct it. Then run the command again."
    ),
    "nothing-to-read": (
        "Supply a declared resource ID with `--input` or `--input-file`, or omit `--read-resources`."
    ),
    "read-required": (
        "Run `siteops plan <manifest> --describe` locally to read the declared resources, or "
        "`siteops inputs <manifest> --read-resources` to preview the Site. Keep the options that chose the "
        "content and answers: `-w`, `--project`, `--approved-source`, `--trust-policy` and `--trusted-root` "
        "before the command, and `--source`, `--offline-content`, `--input` and `--input-file` after it. "
        "Leave out `--yes`, which neither command accepts."
    ),
}
for _code, _summary in _RESOURCE_SUMMARIES.items():
    _definitions.append(_definition(
        f"inputs.resource.{_code}", _summary,
        _RESOURCE_GUIDANCE.get(
            _code, "Check the declared input and required read access. Use `siteops inputs` for the input contract.",
        ),
        reproduction=None if _code in {"nothing-to-read", "read-required"} else READ_REPRODUCTION,
    ))
# Content source admission: what a project, an approved source or the content
# cache can report before a command reads any content, with its remedy. Every
# other code from those families publishes `source.unavailable`.
SOURCE_UNAVAILABLE = "source.unavailable"
_SOURCE_FAMILIES = frozenset({"project", "source", "cache", "artifact", "path"})
_OFFLINE_RESTORE = (
    "Run the command once without `--offline-content` where the source is reachable, so Site Ops restores "
    "the verified package to the cache. Then work offline again."
)
_SOURCES = (
    ("project.missing", "The project directory was not found.",
     "Pass an existing operator project directory with `--project`, or run the command from that directory."),
    ("project.io", "The project directory or its workspace pin could not be read.",
     "Check local access to the project directory and its `siteops.pin` file, then rerun the command."),
    ("project.pin-missing", "The project has no workspace pin.",
     "Pin a verified release with `siteops project pin`, or put `-w <workspace>` before the command to use "
     "local content."),
    ("project.pin-invalid", "The project's workspace pin is invalid.",
     "Record the pin again with `siteops project pin`. Do not edit `siteops.pin` by hand."),
    ("project.trust-required", "Verified content requires an approved source or trust files.",
     "Put `--approved-source NAME` before the command, or supply both `--trust-policy` and `--trusted-root`. "
     "Enroll a source first with `siteops source enroll NAME`. A local run names an enrolled source on stderr."),
    ("project.cache-overlap", "The project directory and the content cache overlap.",
     "Choose project and cache directories in separate directory trees. `SITEOPS_CACHE_DIR` selects the cache."),
    ("source.profile-missing", "The approved source is not enrolled.",
     "Run `siteops source list` to see the enrolled names, or enroll one with `siteops source enroll NAME`."),
    ("source.profile-expired", "The approved source's enrollment has expired.",
     "Renew it with `siteops source enroll NAME`. For a custom policy, remove the name and enroll it again "
     "with reviewed trust files."),
    ("cache.missing", "The selected package is not in the content cache.", _OFFLINE_RESTORE),
    ("cache.proof-missing", "The proof for the selected package is not in the content cache.", _OFFLINE_RESTORE),
    (SOURCE_UNAVAILABLE, "Site Ops could not obtain or verify the selected content.",
     "Run the command locally for the detailed error. Check the project's pin with `siteops project show`, "
     "the approved source with `siteops source show NAME` and the cache with `siteops cache list`, then rerun "
     "the command."),
)
_definitions.extend(_definition(code, summary, guidance) for code, summary, guidance in _SOURCES)


def is_source_code(code: str) -> bool:
    """Whether a project, approved source or cache failure code publishes a source diagnostic."""
    return type(code) is str and (
        code in {entry for entry, *_ in _SOURCES} or code.partition(".")[0] in _SOURCE_FAMILIES
    )


EXECUTION_SETTING_INVALID = "run.execution-setting-invalid"
_definitions.append(_definition(
    EXECUTION_SETTING_INVALID, "An execution setting in the environment is unusable.",
    "Set `SITEOPS_ARC_PROXY_WAIT`, `SITEOPS_ARC_PROXY_MAX_PORT_RETRIES` or "
    "`SITEOPS_WAIT_MAX_CONSECUTIVE_ERRORS` to a whole number from 1 to 999999999, or unset it to use its "
    "default. Nothing was submitted. The error on stderr names the variable.",
))
# Warnings that the engine logs on stderr and also records for result documents.
CLEANUP_INCOMPLETE = "warning.cleanup-incomplete"
ARC_PROXY_STOP_FORCED = "warning.arc-proxy-stop-forced"
ARC_PROXY_EXIT_UNCONFIRMED = "warning.arc-proxy-exit-unconfirmed"
STEP_REPORTED = "warning.step-reported"
STEP_REPORT_INVALID = "warning.step-report-invalid"
SITE_PATH_RENAMED = "deprecation.site-path-renamed"
PARAMETER_PATH_RENAMED = "deprecation.parameter-path-renamed"
SITE_PATH_NEAR_MISS = "warning.site-path-near-miss"
SITE_LABELS_CLEARED = "warning.site-labels-cleared"
_WARNINGS = (
    ("deprecation.manifest-site-selector", "manifest", "A Manifest uses the deprecated siteSelector field.",
     "Rename siteSelector to selector on the Manifest. Both spellings select the same Sites.\n"
     "Run `siteops -w <workspace> validate <manifest>` locally to see the Manifest file on stderr."),
    (SITE_PATH_RENAMED, "site", "A Site uses a setting name that the selected content has renamed.",
     "The old name still works, and content from before the rename reads only it. Once every pipeline that reads "
     "the file that the local output names uses content with the new name, and Site Ops v1.0.0b8 or later when "
     "that output names a feature, use the new name in that file, and add any feature that output names to its "
     "requiredFeatures.\n"
     "Run `siteops validate <manifest>` locally to see the Site file on stderr. " + _SAME_SELECTION
     + " Leave out `--yes`, `-p` and `--describe`, which `validate` does not accept."),
    (PARAMETER_PATH_RENAMED, "parameters",
     "A parameter file uses a parameter name that the selected content has renamed.",
     "The old name still works, and content from before the rename reads only it. Once every pipeline that reads "
     "the file that the local output names uses content with the new name, use the new name in that file.\n"
     "Run `siteops validate <manifest>` locally to see the parameter file on stderr. " + _SAME_SELECTION
     + " Leave out `--yes`, `-p` and `--describe`, which `validate` does not accept."),
    ("warning.manifest-site-repeated", "manifest", "A Manifest lists the same Site more than once.",
     "Remove the repeated Site name from sites. Site Ops deploys each Site once.\n"
     "Run `siteops -w <workspace> validate <manifest>` locally to see the Manifest and Site names on stderr."),
    (SITE_PATH_NEAR_MISS, "site",
     "A Site setting that no template accepts is close to a setting the selected content declares.",
     "Correct the name. A misspelled setting is ignored.\n"
     "Run `siteops plan <manifest>` locally to see the Site and the setting in the plan. " + _SAME_SELECTION
     + " Leave out `--yes`, which only `deploy` accepts."),
    (SITE_LABELS_CLEARED, "site", "A Site file clears the labels that earlier files of the Site set.",
     "The file writes `labels:` with no value under `metadata` and has no `spec` mapping, so a selector on those "
     "labels no longer matches the Site. Add `spec: {}` to the file to keep the labels, or remove `labels:` from it.\n"
     "Run `siteops validate <manifest>` locally to see the Site files on stderr. " + _SAME_SELECTION
     + " Leave out `--yes`, `-p` and `--describe`, which `validate` does not accept."),
    (CLEANUP_INCOMPLETE, None, "Site Ops could not remove some of its temporary or staging files.",
     "When no Site Ops command is running, remove the leftovers. They are usually in the Site Ops temporary "
     "directory, which is `SITEOPS_TEMP_DIR` or the system default, or in the cache's `staging` folder. A local "
     "run names each leftover on stderr. If output redaction withheld a location, look in the folder the "
     "command was writing to. Temporary deployment files can hold resolved parameter values. The command "
     "outcome is unchanged."),
    (ARC_PROXY_STOP_FORCED, None, "An Arc proxy did not stop on request, so Site Ops tried to end its process.",
     "Site Ops observed that the `az connectedk8s proxy` process it started has exited. The message on stderr "
     "says whether Site Ops ended the proxy together with the processes it supervises for it: every process the "
     "proxy started on Windows, or every process in the proxy's process group on other platforms. When Site Ops "
     "could not, a process that the "
     "proxy started can still be running, holding a local port and a connection to the cluster. When no Site "
     "Ops command is running, look for one and stop it. A local run names the cluster on stderr. The kubectl "
     "step's outcome is unchanged."),
    (ARC_PROXY_EXIT_UNCONFIRMED, None, "Site Ops could not confirm that an Arc proxy exited.",
     "An `az connectedk8s proxy` process, or a process it started, may still be running, holding a local port "
     "and a connection to the cluster. When no Site Ops command is running, find that process and stop it, "
     "with any process it started. A local run names the cluster on stderr. The kubectl step's outcome is "
     "unchanged."),
    (STEP_REPORTED, "template", "A deployment step reported a warning.",
     "The operation outcome is unchanged. Consult the Manifest documentation. Detailed messages are "
     "available in authorized local stderr or the deployment outputs."),
    (STEP_REPORT_INVALID, "template", "A deployment step returned an invalid warning report.",
     "The operation outcome is unchanged. Correct the declared warning output to match the step report "
     "contract."),
)
_definitions.extend(_definition(code, summary, guidance) for code, _, summary, guidance in _WARNINGS)
WARNING_CODES = frozenset(code for code, *_ in _WARNINGS)
_WARNING_SUBJECTS = MappingProxyType({code: subject for code, subject, *_ in _WARNINGS})
_base_definitions = MappingProxyType({entry.member.value: entry for entry in _definitions})
_PUBLIC_NAMES = {
    "composition.invalid": ("plan.composition-invalid", "run.preparation-invalid"),
    "operation-preparation.invalid": ("plan.operation-preparation-failed", "run.preparation-invalid"),
    "operation.dependency-blocked": ("plan.dependency-blocked", "run.dependency-unavailable"),
    "parameter-selection.invalid": ("plan.parameter-selection-invalid", "run.preparation-invalid"),
    "validation.failed": ("plan.validation-failed", "run.validation-failed"),
    "plan.target-set-incomplete": ("plan.target-set-incomplete", "run.targeting-incomplete"),
    "plan.targeting.empty": ("plan.targeting-empty", "run.targeting-empty"),
    "plan.targeting.required": ("plan.targeting-required", "run.targeting-required"),
    "subscription-target.missing": ("plan.subscription-target-missing", "run.preparation-invalid"),
    "run-interrupted": ("run.interrupted", "run.interrupted"),
    "progress-reporting-failed": ("run.progress-reporting-failed", "run.progress-reporting-failed"),
    **{code: ("plan.capability-unavailable", "run.capability-unavailable") for code in CAPABILITY_SUMMARIES},
    **{
        f"compilation.{suffix}": (
            ("plan.capability-unavailable", "run.capability-unavailable")
            if suffix in {"tool-missing", "tool-unavailable"}
            else ("plan.compilation-failed", "run.compilation-failed")
        )
        for suffix in (
            "failed", "input-changed", "module-unavailable", "output-invalid",
            "source-unreadable", "timeout", "tool-missing", "tool-unavailable",
        )
    },
}
_ALIAS_SUMMARIES = {
    **CAPABILITY_SUMMARIES,
    "compilation.tool-missing": BICEP_COMPILER_SUMMARY,
    "compilation.tool-unavailable": BICEP_COMPILER_SUMMARY,
}
for _code, _aliases in _PUBLIC_NAMES.items():
    if _code not in _base_definitions:
        _base = _base_definitions[_aliases[0]]
        _definitions.append(_definition(
            _code, _ALIAS_SUMMARIES.get(_code, _base.summary), _base.guidance,
            reproduction=_base.reproduction, addenda=_base.addenda,
        ))
REGISTRY = MappingProxyType({entry.member.value: entry for entry in _definitions})
_PUBLIC_MEMBERS = MappingProxyType({
    (source, kind): RegistryCode(_PUBLIC_NAMES[source][index], source_alias=source)
    for source in _ALIAS_SUMMARIES
    for index, kind in enumerate(("DeploymentPlan", "DeploymentRun"))
})


def resolve_member(code: str, kind: str = "ValidationResult", *, private: bool = False) -> RegistryCode:
    """Resolve producer codes without admitting producer text or prefix matches.

    An unregistered code from a content source family, such as `cache.identity`,
    resolves to the one fixed `source.unavailable` member, never a member that
    its spelling names.
    """
    if type(code) is str:
        if not private:
            member = _PUBLIC_MEMBERS.get((code, kind))
            if member is not None:
                return member
        aliases = _PUBLIC_NAMES.get(code)
        if not private and aliases is not None and kind in {"ValidationResult", "DeploymentPlan", "DeploymentRun"}:
            code = aliases[kind == "DeploymentRun"]
        entry = REGISTRY.get(code)
        if entry is not None:
            return entry.member
        # A fixed member for a whole producer family, never one the code names.
        if code.partition(".")[0] in _SOURCE_FAMILIES:
            return REGISTRY[SOURCE_UNAVAILABLE].member
    fallback = {"DeploymentPlan": "plan.diagnostic", "DeploymentRun": "run.diagnostic"}.get(kind, "content.other")
    return REGISTRY[fallback].member


def public_entry(member: RegistryCode, subject: str | None) -> PublicEntry:
    """Look up every public text field from an actual registry member."""
    definition = REGISTRY.get(member.source_alias or member.value) if type(member) is RegistryCode else None
    registered = definition is not None and (
        definition.member is member or any(
            _PUBLIC_MEMBERS.get((member.source_alias, kind)) is member
            for kind in ("DeploymentPlan", "DeploymentRun")
        )
    )
    if not registered:
        raise ValueError("Publication requires a registered diagnostic member.")
    guidance = definition.guidance
    addendum = dict(definition.addenda).get(subject) if type(subject) is str else None
    if addendum:
        guidance = f"{guidance} {addendum}"
    if definition.reproduction:
        guidance = f"{guidance}\n{definition.reproduction}"
    return PublicEntry(member.value, definition.summary, guidance, f"{_INDEX}#{member.value.replace('.', '')}")


def public_document(
    member: RegistryCode, severity: str, *,
    subject: str | None = None, schema_field: str | None = None,
) -> dict[str, str]:
    """Publish only registry text and independently allowed structural fields."""
    subject = subject if type(subject) is str and subject in _SUBJECTS else None
    entry = public_entry(member, subject)
    document = {
        "code": entry.code, "severity": severity, "summary": entry.summary,
        "guidance": entry.guidance, "documentation": entry.documentation,
    }
    if subject is not None:
        document["subject"] = subject
    fields = _MODEL_FIELDS.get(subject, frozenset())
    if member.value == "content.site-selector-misplaced":
        fields = frozenset({"siteSelector"}) if subject == "site" else frozenset()
    field_codes = {
        "content.unknown-field", "content.site-selector-misplaced", "content.invalid-type",
        "content.required-value-empty", "content.required-field-missing",
        "content.field-placement-invalid", "content.path-invalid", "content.schema-unsupported",
    }
    if member.value in field_codes and schema_field in fields:
        document["schemaField"] = schema_field
    return document


@dataclass(frozen=True)
class ProviderFailure:
    category: str = "other"
    azure_code: str | None = None


OTHER_FAILURE = ProviderFailure()
CHECK_REFUSED = ProviderFailure("check-refused")
# ARM codes that only a template's own evaluation produces, such as a `fail()`
# call. The set is empty on purpose, so `check-refused` is reserved and reports
# nothing yet. An ARM code alone cannot activate it: it also needs a way to
# tell which steps are checks, and verified handling of the error a failed
# operation reports in its `statusMessage` on the poll path. A broad code such
# as `InvalidTemplate` never joins.
TEMPLATE_EVALUATION_CODES: frozenset[str] = frozenset()


def normalize_provider_failure(value: Any) -> ProviderFailure:
    if type(value) is not ProviderFailure or type(value.category) is not str or value.category not in _PROVIDER_CATEGORIES:
        return OTHER_FAILURE
    if value.azure_code is None:
        return value
    if type(value.azure_code) is str and _AZURE_CODES.get(value.azure_code) == value.category:
        return value
    return OTHER_FAILURE


def provider_document(value: Any) -> dict[str, str]:
    failure = normalize_provider_failure(value)
    entry = public_entry(resolve_member("provider." + failure.category), None)
    document = {"category": failure.category, "summary": entry.summary,
                "guidance": entry.guidance, "documentation": entry.documentation}
    if failure.azure_code is not None:
        document["azureCode"] = failure.azure_code
    return document


def arm_failure(nodes: Any) -> ProviderFailure:
    """Reduce only documented error nodes, with bounded structural admission.

    An error whose codes are all template evaluation codes, apart from
    `DeploymentFailed` wrappers, is a check refusal. Mixed with any other
    cause, it is `other`.
    """
    if type(nodes) not in (list, tuple) or not nodes or len(nodes) > 64:
        return OTHER_FAILURE
    pending = [(node, 0) for node in nodes]
    seen = set()
    causes = []
    refused = False
    try:
        while pending:
            node, depth = pending.pop()
            if type(node) is not dict or depth > 8 or id(node) in seen or len(seen) >= 64:
                return OTHER_FAILURE
            seen.add(id(node))
            code = node.get("code")
            if type(code) is not str or not code or len(code) > 64:
                return OTHER_FAILURE
            children = []
            if "details" in node:
                if type(node["details"]) is not list or len(node["details"]) > 64:
                    return OTHER_FAILURE
                children.extend(node["details"])
            if "innererror" in node:
                if type(node["innererror"]) is not dict:
                    return OTHER_FAILURE
                children.append(node["innererror"])
            if len(seen) + len(pending) + len(children) > 64:
                return OTHER_FAILURE
            if code in TEMPLATE_EVALUATION_CODES:
                refused = True
            elif code != "DeploymentFailed" or not children:
                category = _AZURE_CODES.get(code)
                if category is None:
                    return OTHER_FAILURE
                causes.append((category, code))
            pending.extend((child, depth + 1) for child in children)
        if refused:
            return OTHER_FAILURE if causes else CHECK_REFUSED
        return ProviderFailure(*causes[0]) if causes and len(set(causes)) == 1 else OTHER_FAILURE
    except Exception:
        return OTHER_FAILURE


@dataclass(frozen=True)
class ContentDiagnostic:
    code: str
    private_detail: str
    subject: str | None = None
    schema_field: str | None = None
    source_path: Path | None = None
    line: int | None = None
    column: int | None = None
    severity: str = "error"

    def document(self, *, private: bool = False) -> dict[str, Any]:
        result: dict[str, Any] = public_document(
            resolve_member(self.code, private=private), self.severity,
            subject=self.subject, schema_field=self.schema_field,
        )
        if private:
            result["code"] = self.code
            context = {}
            if self.source_path is not None:
                context["sourcePath"] = str(self.source_path)
            for name in ("line", "column"):
                value = getattr(self, name)
                if type(value) is int and value > 0:
                    context[name] = value
            if context:
                result["context"] = context
        return result


class ContentError(ValueError):
    """An expected content rejection carrying its cause across wrappers."""

    diagnostic_code = "content.other"
    diagnostic_subject: str | None = None
    private_message: str | None = None

    def __init__(
        self, message: str, *, code: str | None = None,
        diagnostic: ContentDiagnostic | None = None, subject: str | None = None,
        schema_field: str | None = None, source: Path | None = None,
    ):
        super().__init__(message)
        self.diagnostic = replace(diagnostic, private_detail=message) if diagnostic else ContentDiagnostic(
            code or self.diagnostic_code, message, subject or self.diagnostic_subject, schema_field, source,
        )


# The code for each parser limit of `yamlio.load`, by the limit that `YamlStructureLimitError.limit` names.
YAML_LIMIT_CODES: dict[str | None, str] = {
    "bytes": "content.yaml-too-large", "depth": "content.yaml-too-deep", "aliases": "content.yaml-too-many-aliases",
}


def yaml_limit_error(
    message: str, error: Exception, *, subject: str, source: Path, error_type: type[ContentError] | None = None,
) -> ContentError:
    """A reader's refusal of a file that a parser limit stopped, with the limit's code, the file and the line."""
    mark = getattr(error, "problem_mark", None)
    if mark is not None:
        message += f" Reading stopped at line {mark.line + 1}."
    diagnostic = ContentDiagnostic(
        YAML_LIMIT_CODES.get(getattr(error, "limit", None), "content.other"), message, subject, source_path=source,
        line=mark.line + 1 if mark is not None else None, column=mark.column + 1 if mark is not None else None,
    )
    return (error_type or ContentError)(message, diagnostic=diagnostic)


def diagnostic_from_error(
    error: Exception, *, subject: str | None = None, source: Path | None = None,
) -> ContentDiagnostic:
    """Normalize only at an expected parse/load/content error boundary."""
    import yaml

    from siteops.yamlio import DuplicateKeyError, YamlStructureLimitError

    existing = getattr(error, "diagnostic", None)
    if isinstance(existing, ContentDiagnostic):
        path = existing.source_path
        if source is not None and (path is None or not path.is_absolute()):
            path = source
        return replace(
            existing, subject=existing.subject or subject,
            source_path=path,
            private_detail=getattr(error, "private_message", None) or existing.private_detail,
        )
    if isinstance(error, DuplicateKeyError):
        code = "content.duplicate-key"
    elif isinstance(error, YamlStructureLimitError):
        code = YAML_LIMIT_CODES.get(error.limit, "content.other")
    elif isinstance(error, (yaml.YAMLError, UnicodeError, json.JSONDecodeError)):
        code = "content.syntax-invalid"
    elif isinstance(error, FileNotFoundError):
        code = "content.file-missing"
    elif isinstance(error, OSError):
        code = "content.file-unreadable"
    else:
        code = "content.other"
    mark = getattr(error, "problem_mark", None)
    if mark is not None and type(mark.name) is str and Path(mark.name).is_absolute():
        source = Path(mark.name)
    return ContentDiagnostic(
        code, str(error) or type(error).__name__, subject, source_path=source,
        line=mark.line + 1 if mark is not None else None,
        column=mark.column + 1 if mark is not None else None,
    )


class SiteLoadFailure(NamedTuple):
    name: str
    diagnostic: ContentDiagnostic


@dataclass(frozen=True)
class DiagnosticCollector:
    """Collect independent issues without shared mutable state or fail-fast behavior."""

    diagnostics: tuple[ContentDiagnostic, ...] = ()

    def add(self, detail: str, *, code: str = "content.other", subject: str | None = None) -> DiagnosticCollector:
        return self.extend((ContentDiagnostic(code, detail, subject),))

    def error(
        self, error: Exception, *, subject: str | None = None,
        source: Path | None = None, detail: str | None = None,
        fallback_code: str | None = None,
    ) -> DiagnosticCollector:
        diagnostic = diagnostic_from_error(error, subject=subject, source=source)
        if diagnostic.code == "content.other" and fallback_code is not None:
            diagnostic = replace(diagnostic, code=fallback_code)
        if detail is not None:
            diagnostic = replace(diagnostic, private_detail=detail)
        return self.extend((diagnostic,))

    def extend(self, diagnostics: Iterable[ContentDiagnostic]) -> DiagnosticCollector:
        return DiagnosticCollector(self.diagnostics + tuple(diagnostics))


@dataclass(frozen=True)
class ValidationResult:
    diagnostics: tuple[ContentDiagnostic, ...] = ()
    target_resolution: str = "not-requested"
    manifest_name: str | None = None
    source_path: Path | None = None

    @property
    def status(self) -> str:
        return "invalid" if any(issue.severity == "error" for issue in self.diagnostics) else "valid"

    @property
    def exit_code(self) -> int:
        return int(self.status == "invalid")

    def local_messages(self) -> list[str]:
        return [diagnostic.private_detail for diagnostic in self.diagnostics]

    def document(self, projection: str, engine_version: str) -> dict[str, Any]:
        private = projection == "local-private"
        result = {
            "apiVersion": "siteops/v1alpha1", "kind": "ValidationResult",
            "projection": projection, "engine": {"name": "siteops", "version": engine_version},
            "status": self.status, "exitCode": self.exit_code,
            "summary": {"diagnosticCount": len(self.diagnostics), "targetResolution": self.target_resolution},
            "diagnostics": [diagnostic.document(private=private) for diagnostic in self.diagnostics],
        }
        if private and self.manifest_name is not None:
            result["manifest"] = {"name": self.manifest_name, "sourcePath": str(self.source_path)}
        return result


def grouped_diagnostics(documents: Iterable[dict[str, Any]]) -> list[tuple[dict[str, Any], int]]:
    """Count published occurrences without changing records or private context."""
    records: dict[str, dict[str, Any]] = {}
    counts: Counter[str] = Counter()
    for document in documents:
        public = {key: value for key, value in document.items() if key != "context"}
        key = json.dumps(public, sort_keys=True)
        records.setdefault(key, public)
        counts[key] += 1
    return [(document, counts[key]) for key, document in records.items()]


def render_diagnostics(documents: Iterable[dict[str, Any]], *, indent: str = "  ") -> list[str]:
    """Render fixed published text with presentation occurrence counts."""
    from siteops import terminal

    lines = []
    for document, count in grouped_diagnostics(documents):
        occurrence = f" ({count} occurrences)" if count > 1 else ""
        head = f"{document['severity'].capitalize()}: {document['code']}{occurrence}: {document['summary']}"
        lines.extend(terminal.wrap(head, indent=indent, hanging=indent + "  "))
        if document.get("schemaField"):
            lines.extend(terminal.wrap(f"Field: {document['schemaField']}.", indent=indent + "  "))
        for text in document.get("guidance", "").splitlines():
            lines.extend(terminal.wrap(text, indent=indent + "  "))
        if document.get("documentation"):
            lines.extend(terminal.wrap(document["documentation"], indent=indent + "  "))
    return lines


_WARNING_ATTRIBUTE = "siteops_diagnostic"
_WARNING_SITE = "siteops_site"


def warn(logger: logging.Logger, code: str, message: str, *args: Any, site: str | None = None) -> None:
    """Log a private warning and tag it with its registered public code.

    The message keeps its local detail on stderr. A result document publishes
    only the registry text for `code`. `site` names the Site the warning is
    for, so identical warnings for several Sites can be shown once.
    """
    extra: dict[str, Any] = {_WARNING_ATTRIBUTE: code}
    if site is not None:
        extra[_WARNING_SITE] = site
    logger.warning(message, *args, extra=extra, stacklevel=2)


def warning_code(record: logging.LogRecord) -> str | None:
    """Return the registered code that `warn` tagged a log record with, or None."""
    code = getattr(record, _WARNING_ATTRIBUTE, None)
    return code if type(code) is str and code in WARNING_CODES else None


def warning_site(record: logging.LogRecord) -> str | None:
    """Return the Site that `warn` named for a log record, or None."""
    site = getattr(record, _WARNING_SITE, None)
    return site if type(site) is str else None


class WarningRecorder(logging.Handler):
    """Count registered warnings that the engine logs while one command runs."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self._counts: Counter[str] = Counter()

    def emit(self, record: logging.LogRecord) -> None:
        code = warning_code(record)
        if code is not None:
            self._counts[code] += 1

    def documents(self) -> list[dict[str, Any]]:
        """Return one registry record per code, in the order first logged.

        A record for a code logged more than once carries `occurrences`.
        """
        with self.lock:
            counts = list(self._counts.items())
        documents = []
        for code, count in counts:
            document: dict[str, Any] = public_document(
                REGISTRY[code].member, "warning", subject=_WARNING_SUBJECTS[code],
            )
            if count > 1:
                document["occurrences"] = count
            documents.append(document)
        return documents


@contextmanager
def recording_warnings() -> Iterator[WarningRecorder]:
    """Record registered warnings from every engine logger until the block exits."""
    recorder = WarningRecorder()
    logger = logging.getLogger("siteops")
    logger.addHandler(recorder)
    try:
        yield recorder
    finally:
        logger.removeHandler(recorder)


def with_warnings(document: dict[str, Any], warnings: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Append warning records after a document's own diagnostics.

    A `summary.diagnosticCount` keeps counting every serialized record.
    """
    records = [dict(record) for record in warnings]
    if records:
        document["diagnostics"] = [*document["diagnostics"], *records]
        summary = document.get("summary")
        if isinstance(summary, dict) and "diagnosticCount" in summary:
            summary["diagnosticCount"] += len(records)
    return document
