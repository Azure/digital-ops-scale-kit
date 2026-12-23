# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Workspace resolution, composition, planning, and execution.

This module provides the Orchestrator class which handles:
- Loading sites and manifests from the workspace
- Resolving and composing parameters with template variable substitution
- Executing Bicep/ARM, kubectl, and wait steps across sites
- Parallel and sequential deployment modes with configurable concurrency
"""

import contextvars
import copy
import hashlib
import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, NamedTuple, cast

import yaml

from siteops import yamlio
from siteops.artifacts import ArtifactError
from siteops.compilation import (
    CompilationFailure,
    CompiledTemplate,
    PreparedTemplateUnit,
    TemplateCompilationSession,
    TemplateKind,
    ToolIdentity,
    VersionProvenance,
    detect_template_kind,
)
from siteops.composition import (
    CompositionContract,
    CompositionError,
    CompositionResult,
    LoadedParameterSource,
    compose_sources,
    contains_composition_metadata,
    load_contract,
    merge_contracts,
    report_composition_error,
)
from siteops.content_interface import ContentInterface, local_interface_path, read_content_interface
from siteops.diagnostics import (
    PARAMETER_PATH_RENAMED,
    SITE_LABELS_CLEARED,
    SITE_PATH_NEAR_MISS,
    SITE_PATH_RENAMED,
    ContentDiagnostic,
    ContentError,
    DiagnosticCollector,
    SiteLoadFailure,
    ValidationResult,
    diagnostic_from_error,
    warn,
    yaml_limit_error,
)
from siteops.executor import (
    ARC_PROXY_MAX_PORT_RETRIES,
    ARC_PROXY_STARTUP_WAIT,
    AZURE_CLI_INSTALL_URL,
    CONNECTEDK8S_INSTALL_COMMAND,
    HTTPS_URL_PATTERN,
    WAIT_MAX_CONSECUTIVE_ERRORS,
    AzCliExecutor,
    AzureCliExtensionStatus,
    DeploymentResult,
    ExecutionSettingError,
    KubectlResult,
    WaitResult,
    probe_azure_cli_extension,
)
from siteops.models import (
    CONDITION_PATTERN,
    SITE_PARAMETERS_PATTERN,
    SITE_PROPERTIES_PATTERN,
    AnyCondition,
    ArmTagCondition,
    DeploymentStep,
    KubectlStep,
    Manifest,
    ManifestStep,
    MultipleSubscriptionSitesError,
    NoTargetingError,
    ParallelConfig,
    ParameterSelectionError,
    ParameterSource,
    SelectorParseError,
    Site,
    SiteLayer,
    WaitStep,
    _normalize_site_identifier,
    _read_manifest_spec,
    _validate_resource,
    admit_manifest_features,
    check_site_references,
    format_when_condition,
    parse_selector,
    property_path_segments,
    read_property_path,
    read_site_document,
    read_site_features,
    refuse_without_text,
    require_site_mapping,
    value_digest,
    without_site_features,
)
from siteops.planning import (
    STEP_OUTPUT_PATTERN,
    ArmTagWaitOperation,
    CapabilityKind,
    CapabilityProviderIdentity,
    CapabilityStatus,
    CompilationBinding,
    CompositionReference,
    CompositionRequirement,
    CompositionResource,
    CompositionSource,
    DataReference,
    DeploymentOperation,
    DeploymentPlan,
    DiagnosticSeverity,
    InputStatus,
    KubectlOperation,
    LiteralValue,
    MappingValue,
    OperationIdentity,
    OperationKind,
    OperationScope,
    OutputValue,
    PlanBuildResult,
    PlanCapability,
    PlanComposition,
    PlanDiagnostic,
    PlanDisposition,
    PlanExecutionMode,
    PlanIntent,
    PlanNotExecutableError,
    PlanSkipReason,
    PlanStatus,
    PlanStep,
    PlanValueResolutionError,
    PreparedOperation,
    PreparedTarget,
    ResourceDisposition,
    ResourceIdentity,
    SkipReasonCode,
    SubmissionMode,
    TargetKind,
    UnavailableDataReferenceError,
    classify_plan_value,
    collect_data_references,
    content_plan_diagnostic,
    render_plain_plan,
    required_capability_kinds,
    resolve_plan_value,
)
from siteops.results import (
    OperationResult,
    OperationStatus,
    OutcomeReason,
    OutcomeReasonCode,
    ProgressCallback,
    ProgressEvent,
    ProgressEventKind,
    ProgressPhase,
    RunDiagnostic,
    RunDiagnosticSeverity,
    RunResult,
    SiteResult,
    SiteStatus,
    operation_result_for_plan_disposition,
)
from siteops.sanitize import (
    is_redaction_enabled,
    report_parameter_selection_error,
    scrub_for_output,
    scrub_site_for_output,
    site_name_for_output,
)
from siteops.site_admission import (
    Admission,
    admit_site,
    bounded_site_value,
    carried_parameters,
    carried_site,
    carry_parameter_names,
    changed_settings,
    cleared_labels_warnings,
    parameter_rename_warning,
    private_site_copy,
    reference_parameters,
    renamed_parameter_conflicts,
    renamed_parameters,
    site_near_misses,
)
from siteops.step_reports import publish_step_warnings
from siteops.workspace_compatibility import (
    CONTENT_INTERFACE_FEATURE,
    CONTENT_INTERFACE_PATH,
    MAX_REQUIRED_FEATURES,
)
from siteops.workspace_package import MaterializedPackageBinding, workspace_payload_path

logger = logging.getLogger(__name__)


# A template whose closing delimiter is intact but whose opening one is not,
# such as `{ site.name }}`. Anchored on a template path so that data rendered
# into a string, which ends in `}}` whenever it nests, is not mistaken for one.
# The path is a run of anything that is not a brace, rather than a list of the
# characters a path may contain, so a name using a character nobody enumerated
# is still caught. A hyphenated step name is the common one.
#
# The lookbehind is what makes this mean "malformed". Without it the single
# brace matches the second brace of a well-formed `{{ ... }}`, so every correct
# template reads as a mistyped one.
_MALFORMED_TEMPLATE_PATTERN = re.compile(r"(?<!\{)\{\s*(?:site|steps)\.[^{}]*\}\}")

UNRESOLVED_SITE_TEMPLATE_PATTERN = re.compile(r"\{\{\s*site\.")
OPTIONAL_LABEL_VALUE_PATTERN = re.compile(
    r"\{\{\s*site\.labels\.([A-Za-z_][A-Za-z0-9_-]*)\?\s*\}\}"
)

# Bounds on the data a parameter file may hold. Plan resolves it recursively, and shipped files
# nest about a dozen levels with fewer than a hundred values.
_PARAMETER_MAX_DEPTH = 100
_PARAMETER_MAX_VALUES = 1_000_000
_WALK_END = object()
# Every container the YAML loader builds: mappings, sequences, and the tuples and sets that the
# `!!pairs`, `!!omap` and `!!set` tags produce.
_PARAMETER_CONTAINERS = (dict, list, tuple, set, frozenset)


def _parameter_data_problem(value: Any, *, references: bool = False) -> str | None:
    """Describe why parameter file data cannot be planned, or with `references`, its first
    unreadable Site reference.

    The walk is iterative and scans each distinct container once, so an alias cycle, deep
    nesting or an alias expansion that multiplies the data is reported rather than exhausting
    the stack or the plan.
    """
    def children(container: Any) -> Iterator[Any]:
        if isinstance(container, dict):
            return iter([*container.keys(), *container.values()])
        if isinstance(container, (set, frozenset)):
            # Strings are the only members a reference check reports on, so visit them in sorted
            # order to report the same one every run. Other members are never formatted.
            strings = sorted(member for member in container if isinstance(member, str))
            return iter([*strings, *(member for member in container if not isinstance(member, str))])
        return iter(container)

    if not isinstance(value, _PARAMETER_CONTAINERS):
        value = [value]
    # Each frame is [container, remaining children, values in its expanded subtree so far, levels of
    # containers below it so far]. A finished container keeps its expanded size and its height, the
    # levels of containers in its subtree counting itself, so a reused alias is counted in full.
    finished: dict[int, tuple[int, int]] = {}
    active = {id(value)}
    stack: list[list[Any]] = [[value, children(value), 1, 0]]
    total = 1
    while stack:
        frame = stack[-1]
        item = next(frame[1], _WALK_END)
        if item is _WALK_END:
            stack.pop()
            active.discard(id(frame[0]))
            finished[id(frame[0])] = (frame[2], frame[3] + 1)
            if stack:
                stack[-1][2] += frame[2]
                stack[-1][3] = max(stack[-1][3], frame[3] + 1)
            continue
        if isinstance(item, _PARAMETER_CONTAINERS):
            if id(item) in active:
                return "it refers to itself through a YAML alias."
            if id(item) in finished:
                size, height = finished[id(item)]
                if len(stack) + height > _PARAMETER_MAX_DEPTH:
                    return f"it nests deeper than {_PARAMETER_MAX_DEPTH} levels."
                frame[2] += size
                frame[3] = max(frame[3], height)
                total += size
            elif len(stack) >= _PARAMETER_MAX_DEPTH:
                return f"it nests deeper than {_PARAMETER_MAX_DEPTH} levels."
            else:
                active.add(id(item))
                stack.append([item, children(item), 1, 0])
                total += 1
        else:
            if references and isinstance(item, str):
                try:
                    check_site_references(item)
                except ValueError as error:
                    return str(error)
            frame[2] += 1
            total += 1
        if total > _PARAMETER_MAX_VALUES:
            return f"it holds more than {_PARAMETER_MAX_VALUES:,} values once YAML aliases are expanded."
    return None


# Result type that can be a deployment, kubectl, or wait result
StepResult = DeploymentResult | KubectlResult | WaitResult

_KUBECTL_INSTALL_URL = "https://kubernetes.io/docs/tasks/tools/"

# The Arc proxy runs through Azure CLI's connectedk8s extension, so its
# provider is recorded with the extension version, as Bicep is.
ARC_PROXY_PROVIDER = "azure-cli-connectedk8s"

# Fixed text for every output destination: what each capability is needed for,
# and how to provide it. Local plain output adds the step names and the
# observed cause.
_CAPABILITY_SUMMARIES = {
    CapabilityKind.ARM_CONTROL_PLANE: (
        "Azure CLI (`az`) is required for deployment and wait steps."
    ),
    CapabilityKind.BICEP_COMPILER: (
        "Azure CLI (`az`) with Bicep is required for Bicep template steps."
    ),
    CapabilityKind.KUBECTL: "kubectl is required for kubectl steps.",
    CapabilityKind.ARC_PROXY: (
        "Azure CLI (`az`) and its connectedk8s extension are required for "
        "kubectl steps."
    ),
}
_CAPABILITY_REMEDIES = {
    CapabilityKind.ARM_CONTROL_PLANE: (
        "Deployment steps and wait steps run through Azure CLI. Install it "
        f"from {AZURE_CLI_INSTALL_URL}, then rerun the command."
    ),
    CapabilityKind.BICEP_COMPILER: (
        "Bicep templates compile through Azure CLI. Install it from "
        f"{AZURE_CLI_INSTALL_URL}, run `az bicep install`, then rerun the "
        "command."
    ),
    CapabilityKind.KUBECTL: (
        f"Install kubectl from {_KUBECTL_INSTALL_URL}, then rerun the command."
    ),
    CapabilityKind.ARC_PROXY: (
        "kubectl steps reach their cluster through "
        "`az connectedk8s proxy`. Install Azure CLI from "
        f"{AZURE_CLI_INSTALL_URL}, run `{CONNECTEDK8S_INSTALL_COMMAND}`, then "
        "rerun the command."
    ),
}
_CAPABILITY_PURPOSES = {
    CapabilityKind.ARM_CONTROL_PLANE: (
        "Azure CLI to submit ARM deployments or read resource tags"
    ),
    CapabilityKind.BICEP_COMPILER: "Azure CLI with Bicep to compile the template",
    CapabilityKind.KUBECTL: "kubectl to apply manifests to the cluster",
    CapabilityKind.ARC_PROXY: (
        "Azure CLI and its connectedk8s extension to reach the cluster "
        "through `az connectedk8s proxy`"
    ),
}
_CAPABILITY_INSTALL_HINTS = {
    CapabilityKind.ARM_CONTROL_PLANE: (
        f"Installation instructions are at {AZURE_CLI_INSTALL_URL}."
    ),
    CapabilityKind.BICEP_COMPILER: (
        f"Installation instructions are at {AZURE_CLI_INSTALL_URL}. After "
        "installing, run `az bicep install`."
    ),
    CapabilityKind.KUBECTL: (
        f"Installation instructions are at {_KUBECTL_INSTALL_URL}."
    ),
    CapabilityKind.ARC_PROXY: (
        f"Installation instructions are at {AZURE_CLI_INSTALL_URL}. After "
        f"installing, run `{CONNECTEDK8S_INSTALL_COMMAND}`."
    ),
}
_CAPABILITY_LABELS = {
    CapabilityKind.ARM_CONTROL_PLANE: "Azure CLI (`az`)",
    CapabilityKind.BICEP_COMPILER: "Azure CLI with Bicep",
    CapabilityKind.KUBECTL: "kubectl",
    CapabilityKind.ARC_PROXY: "Azure CLI with the connectedk8s extension",
}


def _steps_needing(required_by: tuple[OperationIdentity, ...]) -> str:
    """Name the steps that need a capability, as a sentence subject."""
    names = list(dict.fromkeys(identity.step for identity in required_by))
    quoted = [f"'{name}'" for name in names]
    if len(quoted) == 1:
        return f"Step {quoted[0]} needs"
    if len(quoted) > 3:
        return f"Steps {', '.join(quoted[:3])} and {len(quoted) - 3} more need"
    return f"Steps {', '.join(quoted[:-1])} and {quoted[-1]} need"


def _capability_unavailable_detail(kinds: set[CapabilityKind]) -> str:
    labels = [_CAPABILITY_LABELS[kind] for kind in CapabilityKind if kind in kinds]
    return f"A required local tool is unavailable: {', '.join(labels)}."


def _provider_completion_unknown(result: StepResult) -> bool:
    """Use the provider's typed observation result, not diagnostic text."""
    return result.unconfirmed is not None


class SiteLookupError(FileNotFoundError):
    """No trusted Site file has a name.

    `causes` holds the diagnostic of each file that could not be read, since
    one of them may declare the name. A caller reports them beside the name it
    could not find.
    """

    def __init__(self, message: str, causes: tuple[ContentDiagnostic, ...] = ()):
        super().__init__(message)
        self.causes = causes


class InheritedFileMissingError(FileNotFoundError):
    """A Site or SiteTemplate file names a parent file that does not exist. `diagnostic` names the file."""

    def __init__(self, message: str, source: Path):
        super().__init__(message)
        self.diagnostic = ContentDiagnostic("content.file-missing", message, "site", source_path=source)


def _normalize_null_site_mappings(result: dict[str, Any]) -> dict[str, Any]:
    """Treat an explicitly empty site mapping as an empty mapping before merge.

    Fills the document just read in place, so an alias of a mapping reads what
    the mapping does, and nothing walks a value before its depth is checked.
    """
    if "spec" in result and isinstance(result.get("spec"), dict):
        spec = result["spec"]
        for key in ("properties", "parameters"):
            if key in spec and spec[key] is None:
                spec[key] = {}
        metadata = result.get("metadata")
        if isinstance(metadata, dict) and metadata.get("labels") is None:
            metadata["labels"] = {}
        return result

    for key in ("labels", "properties", "parameters"):
        if key in result and result[key] is None:
            result[key] = {}
    return result


def _resolve_parameter_mapping(
    original: dict[Any, Any],
    resolve: Callable[[Any], Any],
) -> dict[Any, Any]:
    """Resolve a parameter mapping's names as well as its values.

    Resolution mapped `{k: resolve(v)}`, so a name kept its braces and reached
    ARM as literal text. The fail-closed guard walked values only, so it missed
    the same class, leaving the one check meant to stop an unresolved template
    unable to see it.

    Two cases are rejected rather than resolved. A name that resolves to a
    whole object or list cannot be a name, and two names that resolve to the
    same string would silently drop a value the operator wrote.

    Args:
        original: The mapping to resolve.
        resolve: Applied to each name and each value.

    Returns:
        A new mapping with both halves resolved.

    Raises:
        ValueError: A name resolved to a non-string, or two names collided.
    """
    resolved: dict[Any, Any] = {}
    origins: dict[Any, Any] = {}

    for key, value in original.items():
        new_key = key
        if isinstance(key, str) and "{{" in key:
            new_key = resolve(key)
            if not isinstance(new_key, str):
                raise ContentError(
                    f"Parameter name '{key}' resolved to "
                    f"{type(new_key).__name__}, which cannot be a name. A name "
                    f"template must resolve to a single value.",
                    code="content.invalid-type", subject="parameters",
                )

        if new_key in resolved:
            # The resolved name is a site value, so it can be an address, a
            # resource group, or anything else the operator put in the site.
            # The two templates that produced it say the same thing to the
            # person fixing it, without publishing the value.
            raise ContentError(
                f"Parameter names '{origins[new_key]}' and '{key}' both "
                f"resolve to the same name. Rename one, since keeping either "
                f"would drop the other."
            )

        origins[new_key] = key
        resolved[new_key] = resolve(value)

    return resolved


class _ManifestParameterTier(NamedTuple):
    """The manifest parameter tier for one Site, as `Orchestrator._manifest_parameter_tier` resolves it."""

    parameters: dict[str, Any]
    result: CompositionResult | None
    contract: CompositionContract | None
    # The key each carried name was last written under, for a refusal to name it.
    authored: dict[Any, Any]
    # Each old parameter name a file set: the file's path and reference, the old and new name, and the Site the
    # name resolved for, or None when the file wrote it.
    renamed: tuple[tuple[Path, str, str, str, str | None], ...]


def _composition_rename_error(conflicts: tuple[tuple[str, str, str, str], ...]) -> CompositionError:
    """The refusal of a composition contract that governs a renamed parameter."""
    name, path, old, new = conflicts[0]
    return CompositionError(
        f"Composition collection '{name}' governs the parameter {path}, which the content renames from {old} to "
        f"{new}. A composed collection keeps one name, so remove the rename or govern another parameter."
    )


def _carries_template(text: str) -> bool:
    """True when a string still carries a template delimiter.

    An opening delimiter always counts, so `{{ site.name }` is caught even
    though its closing brace is mistyped. A token like that resolves to
    nothing, matches no declared parameter, and would otherwise be filtered out
    and deploy defaults while reporting success.

    A closing delimiter counts only alongside a template path, since data
    rendered into a string ends in `}}` whenever it nests and reporting that
    would block a deployment the operator wrote correctly.
    """
    if "{{" in text:
        return True
    return bool(_MALFORMED_TEMPLATE_PATTERN.search(text))


def _reportable_subscription(sub_id: str) -> str:
    """Return a subscription id short enough to name without identifying a tenant.

    Truncated before scrubbing, so the prefix survives redaction. That keeps two
    subscriptions distinguishable in a message that names both, which a full
    placeholder would not.
    """
    return scrub_for_output(f"{sub_id[:8]}...") or ""


# The environment settings each kind of operation reads when it runs, in the
# order a refusal names them.
_EXECUTION_SETTINGS = (
    (OperationKind.KUBECTL, ARC_PROXY_STARTUP_WAIT),
    (OperationKind.KUBECTL, ARC_PROXY_MAX_PORT_RETRIES),
    (OperationKind.WAIT, WAIT_MAX_CONSECUTIVE_ERRORS),
)


def _new_run_id() -> str:
    """Return a new run ID. Its first eight characters end every deployment name of the run."""
    return str(uuid.uuid4())


def _check_execution(plan: DeploymentPlan, *, read_settings: bool) -> None:
    """Refuse a prepared plan that would fail only after work was submitted.

    Raises `MultipleSubscriptionSitesError` when two subscription-level Sites
    share a subscription, and `ExecutionSettingError` when an environment
    setting that an operation to execute reads is unusable. Either is raised
    before any provider is called, so a deployment that would otherwise fail
    part way changes nothing.
    """
    subscription_targets: dict[str, PreparedTarget] = {}
    for target in plan.targets:
        if target.kind is not TargetKind.SUBSCRIPTION:
            continue
        existing = subscription_targets.get(target.subscription)
        if existing is not None:
            names = f"{existing.name}, {target.name}"
            raise MultipleSubscriptionSitesError(
                f"Subscription "
                f"'{_reportable_subscription(target.subscription)}' "
                f"has multiple subscription-level Sites: {names}. "
                "Only one subscription-level Site per subscription "
                "is allowed."
            )
        subscription_targets[target.subscription] = target
    if not read_settings:
        return
    kinds = {
        operation.kind
        for target in plan.targets
        for operation in target.operations
        if operation.disposition is PlanDisposition.EXECUTE
    }
    problems = []
    for kind, setting in _EXECUTION_SETTINGS:
        if kind in kinds:
            try:
                setting.value()
            except ExecutionSettingError as error:
                problems.append(str(error))
    if problems:
        raise ExecutionSettingError(" ".join(problems))


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Build a dict from JSON pairs, refusing a key written twice.

    JSON keeps the last of a repeated key, exactly as YAML does, so a parameter
    file that sets one twice deploys only the second value and discards the
    first in silence. The YAML loader rejects that, and a parameter file should
    not behave differently for being written in JSON.

    Raises:
        ValueError: A key appeared more than once.
    """
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ContentError(
                f"Duplicate key '{key}' in a JSON parameter file. JSON keeps the "
                f"last one, so the first is discarded. Merge them or rename one.",
                code="content.duplicate-key", subject="parameters",
            )
        seen[key] = value
    return seen


@dataclass(frozen=True)
class _TargetExecution:
    site: SiteResult
    outputs: dict[OperationIdentity, dict[str, Any]]
    interrupted: bool = False


def _exception_detail(error: Exception) -> str:
    detail = str(error)
    return detail if detail.strip() else type(error).__name__


class _ProgressOwner:
    """Serialize all worker progress through one callback owner."""

    def __init__(self, callback: ProgressCallback | None, *, clock: Callable[[], float] | None = None):
        self._callback = callback
        self._lock = threading.Lock()
        self._failure: Exception | None = None
        self._clock = clock or time.monotonic
        self._active: dict[OperationIdentity, tuple[float, float]] = {}

    def _notify(self, event: ProgressEvent) -> None:
        if self._callback is None:
            return
        try:
            self._callback(event)
        except Exception as error:
            self._failure = error
            self._callback = None
            logger.error(
                "Progress reporting failed. Deployment execution "
                "continues without further progress output."
            )

    def emit(self, event: ProgressEvent) -> None:
        if self._callback is None:
            return
        with self._lock:
            if self._callback is None:
                return
            if event.operation is not None:
                if event.kind is ProgressEventKind.OPERATION_STARTED:
                    now = self._clock()
                    self._active[event.operation] = (now, now + 60)
                elif event.kind is ProgressEventKind.OPERATION_FINISHED:
                    self._active.pop(event.operation, None)
            self._notify(event)

    def waiting(self) -> None:
        """Report at most one elapsed update per active operation per minute."""
        with self._lock:
            if self._callback is None:
                return
            now = self._clock()
            for operation, (started, due) in list(self._active.items()):
                if now < due:
                    continue
                self._notify(ProgressEvent(
                    kind=ProgressEventKind.OPERATION_WAITING,
                    operation=operation, elapsed=now - started,
                ))
                self._active[operation] = (started, now + 60)

    def finish_target(self, target: str) -> None:
        """Discard any progress state left by an interrupted or failed worker."""
        with self._lock:
            self._active = {
                operation: times for operation, times in self._active.items()
                if operation.target != target
            }

    @property
    def failure(self) -> Exception | None:
        """Return the first observer failure without changing run outcomes."""
        with self._lock:
            return self._failure


def _non_executable_operation_result(
    operation: PreparedOperation,
) -> OperationResult:
    if operation.skip_reason is None:
        raise ValueError(
            f"Non-executable step '{operation.identity.step}' on target "
            f"'{operation.identity.target}' has no typed reason."
        )
    return operation_result_for_plan_disposition(
        identity=operation.identity,
        kind=operation.kind,
        disposition=operation.disposition,
        skip_code=operation.skip_reason.code,
        skip_detail=operation.skip_reason.detail,
    )


def _unreached_operation_result(
    operation: PreparedOperation,
    reason_code: OutcomeReasonCode,
) -> OperationResult:
    if operation.disposition is not PlanDisposition.EXECUTE:
        return _non_executable_operation_result(operation)
    return OperationResult(
        identity=operation.identity,
        kind=operation.kind,
        status=OperationStatus.NOT_RUN,
        elapsed=0.0,
        reason=OutcomeReason(reason_code),
    )


def _cancelled_operation_result(
    operation: PreparedOperation,
) -> OperationResult:
    if operation.disposition is not PlanDisposition.EXECUTE:
        return _non_executable_operation_result(operation)
    return OperationResult(
        identity=operation.identity,
        kind=operation.kind,
        status=OperationStatus.CANCELLED,
        elapsed=0.0,
        reason=OutcomeReason(OutcomeReasonCode.CANCELLED_BEFORE_START),
    )


def _site_reason(operations: tuple[OperationResult, ...]) -> OutcomeReason | None:
    for operation in operations:
        if operation.status not in {
            OperationStatus.SUCCEEDED,
            OperationStatus.SKIPPED,
        }:
            return operation.reason
    return None


def _cancelled_target_result(target: PreparedTarget) -> SiteResult:
    operations = tuple(
        _cancelled_operation_result(operation)
        for operation in target.operations
    )
    return SiteResult.from_operations(
        target=target.name,
        kind=target.kind,
        operations=operations,
        elapsed=0.0,
        reason=_site_reason(operations),
    )


def _dependency_blocked_target_result(
    target: PreparedTarget,
) -> SiteResult:
    operations = tuple(
        (
            _non_executable_operation_result(operation)
            if operation.disposition is not PlanDisposition.EXECUTE
            else OperationResult(
                identity=operation.identity,
                kind=operation.kind,
                status=OperationStatus.NOT_RUN,
                elapsed=0.0,
                reason=OutcomeReason(
                    OutcomeReasonCode.DEPENDENCY_UNAVAILABLE
                ),
            )
        )
        for operation in target.operations
    )
    reason = OutcomeReason(OutcomeReasonCode.DEPENDENCY_UNAVAILABLE)
    return SiteResult.from_operations(
        target=target.name,
        kind=target.kind,
        operations=operations,
        elapsed=0.0,
        reason=reason,
    )


class _TargetExecutionState:
    """Thread-safe snapshot boundary for interrupted target execution."""

    def __init__(self, target: PreparedTarget):
        self.target = target
        self._lock = threading.Lock()
        self._started_at: float | None = None
        self._active: OperationIdentity | None = None
        self._active_deployment_name: str | None = None
        self._records: dict[OperationIdentity, OperationResult] = {}
        self._outputs: dict[OperationIdentity, dict[str, Any]] = {}
        self._finished: _TargetExecution | None = None
        self._abandoned = False

    def start(self) -> None:
        with self._lock:
            if self._started_at is None:
                self._started_at = time.monotonic()

    def begin(
        self, operation: PreparedOperation, deployment_name: str | None = None,
    ) -> bool:
        with self._lock:
            if self._abandoned:
                return False
            self._active = operation.identity
            self._active_deployment_name = deployment_name
            return True

    def record(
        self,
        result: OperationResult,
        outputs: dict[str, Any] | None = None,
    ) -> bool:
        with self._lock:
            if self._abandoned:
                return False
            self._records[result.identity] = result
            if outputs:
                self._outputs[result.identity] = copy.deepcopy(outputs)
            if self._active == result.identity:
                self._active = None
            return True

    def finish(self, execution: _TargetExecution) -> _TargetExecution:
        with self._lock:
            if self._finished is None and not self._abandoned:
                self._finished = execution
            return self._finished or execution

    def is_abandoned(self) -> bool:
        with self._lock:
            return self._abandoned

    def snapshot_interrupted(self) -> _TargetExecution:
        with self._lock:
            if self._finished is not None:
                return self._finished
            self._abandoned = True
            records = dict(self._records)
            active = self._active
            operation_results: list[OperationResult] = []
            for operation in self.target.operations:
                completed = records.get(operation.identity)
                if completed is not None:
                    operation_results.append(completed)
                elif operation.disposition is not PlanDisposition.EXECUTE:
                    operation_results.append(
                        _non_executable_operation_result(operation)
                    )
                elif operation.identity == active:
                    operation_results.append(
                        OperationResult(
                            identity=operation.identity,
                            kind=operation.kind,
                            status=OperationStatus.UNKNOWN,
                            elapsed=0.0,
                            reason=OutcomeReason(
                                OutcomeReasonCode.COMPLETION_UNKNOWN
                            ),
                            _deployment_name=self._active_deployment_name,
                        )
                    )
                else:
                    operation_results.append(
                        _unreached_operation_result(
                            operation,
                            OutcomeReasonCode.RUN_INTERRUPTED,
                        )
                    )
            elapsed = (
                time.monotonic() - self._started_at
                if self._started_at is not None
                else 0.0
            )
            operations = tuple(operation_results)
            site = SiteResult.from_operations(
                target=self.target.name,
                kind=self.target.kind,
                operations=operations,
                elapsed=elapsed,
                reason=_site_reason(operations),
            )
            self._finished = _TargetExecution(
                site=site,
                outputs=copy.deepcopy(self._outputs),
                interrupted=True,
            )
            return self._finished

    def snapshot_cancelled(self) -> _TargetExecution:
        """Stop before another provider call while retaining known outcomes."""
        with self._lock:
            if self._finished is not None:
                return self._finished
            self._abandoned = True
            records = dict(self._records)
            operation_results: list[OperationResult] = []
            for operation in self.target.operations:
                completed = records.get(operation.identity)
                if completed is not None:
                    operation_results.append(completed)
                else:
                    operation_results.append(
                        _cancelled_operation_result(operation)
                    )
            elapsed = (
                time.monotonic() - self._started_at
                if self._started_at is not None
                else 0.0
            )
            operations = tuple(operation_results)
            site = SiteResult.from_operations(
                target=self.target.name,
                kind=self.target.kind,
                operations=operations,
                elapsed=elapsed,
                reason=_site_reason(operations),
            )
            self._finished = _TargetExecution(
                site=site,
                outputs=copy.deepcopy(self._outputs),
                interrupted=True,
            )
            return self._finished

    def snapshot_failed(self, error: Exception) -> _TargetExecution:
        """Retain observations when unexpected execution code fails."""
        with self._lock:
            if self._finished is not None:
                return self._finished
            reason = OutcomeReason(
                OutcomeReasonCode.OPERATION_FAILED,
                private_detail=f"Execution stopped unexpectedly: {error}",
            )
            records = []
            for operation in self.target.operations:
                if operation.identity in self._records:
                    records.append(self._records[operation.identity])
                elif operation.identity == self._active:
                    records.append(OperationResult(
                        identity=operation.identity,
                        kind=operation.kind,
                        status=OperationStatus.UNKNOWN,
                        elapsed=0.0,
                        reason=OutcomeReason(
                            OutcomeReasonCode.COMPLETION_UNKNOWN,
                            private_detail=_exception_detail(error),
                        ),
                        _deployment_name=self._active_deployment_name,
                    ))
                else:
                    records.append(_unreached_operation_result(
                        operation, OutcomeReasonCode.EARLIER_OPERATION_FAILED,
                    ))
            self._finished = _TargetExecution(
                SiteResult.from_operations(
                    target=self.target.name,
                    kind=self.target.kind,
                    operations=tuple(records),
                    elapsed=(
                        time.monotonic() - self._started_at
                        if self._started_at is not None else 0.0
                    ),
                    reason=reason,
                ),
                copy.deepcopy(self._outputs),
            )
            return self._finished


class Orchestrator:
    """Resolve, validate, plan, and execute manifests across sites.

    The orchestrator is responsible for:
    - Loading and caching Sites from the configured Site root
    - Resolving manifest steps, parameter composition, and template variables
    - Executing deployment, kubectl, and wait steps
    - Managing parallel deployment to multiple sites with configurable concurrency

    Attributes:
        workspace: Root for manifests, templates, and parameter libraries
        site_config_root: Root for Sites and overlays, defaulting to the workspace
        dry_run: If True, commands are logged but not executed
        executor: The AzCliExecutor instance for running commands
    """

    def __init__(
        self,
        workspace: Path,
        dry_run: bool = False,
        extra_trusted_sites_dirs: list[Path] | None = None,
        *,
        site_config_root: Path | None = None,
        materialized_package: MaterializedPackageBinding | None = None,
        executor: AzCliExecutor | None = None,
    ):
        self.workspace = Path(workspace).resolve()
        self._materialized_package = materialized_package
        if materialized_package is not None:
            if self.workspace != materialized_package.workspace:
                raise ValueError(
                    "The acquired package binding does not match the "
                    "orchestrator workspace."
                )
            if site_config_root is None:
                raise ValueError(
                    "Acquired package execution requires a separate operator "
                    "Site configuration root."
                )
        self.site_config_root = (
            Path(site_config_root).resolve() if site_config_root is not None else self.workspace
        )
        if site_config_root is not None and not self.site_config_root.is_dir():
            raise FileNotFoundError("The operator Site configuration root was not found.")
        if materialized_package is not None:
            try:
                self.site_config_root.relative_to(
                    materialized_package.package_root
                )
            except ValueError:
                pass
            else:
                raise ValueError(
                    "Operator Site configuration must stay outside acquired "
                    "package content."
                )
        self.dry_run = dry_run
        self.executor = (
            executor
            if executor is not None
            else AzCliExecutor(workspace=self.workspace, dry_run=dry_run)
        )
        # A preview runs every operation through a private executor that only
        # logs what it would run, never through the public or a supplied one.
        self._preview_executor = AzCliExecutor(workspace=self.workspace, dry_run=True)
        self._params_cache: dict[Path, dict[str, Any]] = {}
        self._params_cache_lock = threading.Lock()
        self._composition_cache: dict[tuple[str, str, str, str], _ManifestParameterTier] = {}
        self._composition_cache_lock = threading.Lock()
        self._site_cache: dict[str, Site] = {}
        self._cache_lock = threading.Lock()
        # Lazy site indexes built on first lookup. Workspace-load
        # invariants enforced during build (see `_build_site_indexes`).
        # - basename_index: `munich-dev` to abs path. Unique
        #   workspace-wide so `-l name=munich-dev` resolves unambiguously
        #   under nested `sites/` subdirectories.
        # - rel_path_index: `regions/eu/munich-dev` to abs path. Used
        #   for relative-path lookups (`sites: [regions/eu/munich-dev]`).
        # - internal_name_index: declared `name:` to abs path. Lets a
        #   site resolve by an internal name distinct from its filename.
        self._basename_index: dict[str, Path] | None = None
        self._rel_path_index: dict[str, Path] | None = None
        self._internal_name_index: dict[str, Path] | None = None
        self._internal_name_index_lock = threading.Lock()
        # Memo of `_is_site_template(path)` keyed by resolved path.
        # Avoids 3N+ YAML re-parses across `_get_all_site_names`,
        # `_build_site_indexes`, and per-site `load_site` calls.
        self._template_check_cache: dict[Path, bool] = {}
        # Why each trusted Site file that classification or the name index
        # could not read failed, by resolved path, so a lookup that finds no
        # file can say that an unreadable file may declare the name.
        self._unreadable_site_files: dict[Path, ContentDiagnostic] = {}
        # Memo of the deduped site list returned by `load_all_sites`.
        self._all_sites_cache: list[Site] | None = None
        # Sites that failed to load on the last `load_all_sites`, as
        # `(name, reportable_error)`. Empty until that runs. Read through
        # `skipped_sites`, which no caller can change.
        self._skipped_sites: tuple[SiteLoadFailure, ...] = ()
        # Memo of `_load_inherited_data(path)` keyed by resolved path,
        # used only when no provenance dict is being recorded. With N
        # sites sharing one template, the template would otherwise be
        # parsed N times. Returns are deepcopied to keep callers safe.
        self._inherited_data_cache: dict[Path, tuple[dict[str, Any], tuple[SiteLayer, ...]]] = {}
        self._content_interface: ContentInterface | None = None
        self._content_interface_lock = threading.Lock()
        # Each Site and renamed setting that warned, so each warns once.
        self._warned_site_renames: set[tuple[str | None, str]] = set()
        # Each parameter file and old parameter name that warned, so each warns once.
        self._warned_parameter_renames: set[tuple[str, str]] = set()
        self._admission_lock = threading.Lock()
        self._extra_trusted_sites_dirs = self._normalize_extra_sites_dirs(
            extra_trusted_sites_dirs or []
        )

    def _validate_materialized_package(self) -> None:
        if self._materialized_package is not None:
            self._materialized_package.validate()

    def _require_manifest_path(self, manifest_path: Path) -> Path:
        if self._materialized_package is None:
            return Path(manifest_path)
        return self._materialized_package.require_manifest(
            Path(manifest_path)
        )

    def _guard_manifest_input(self, path: Path) -> Path:
        if self._materialized_package is None:
            return path
        resolved, _ = self._materialized_package.require_workspace_file(path)
        return resolved

    def load_manifest(self, path: Path) -> Manifest:
        """Load the selected manifest with the input guards and feature admission used by preparation.

        An acquired Manifest is admitted against its package here, so no caller
        reads or deploys anything for a Manifest that its package does not cover.
        """
        manifest = Manifest.from_file(
            self._require_manifest_path(path),
            workspace_root=self.workspace,
            input_path_guard=self._guard_manifest_input,
        )
        self._admit_manifest(manifest)
        return manifest

    def manifest_name(self, path: Path) -> str:
        """Read the selected manifest's name from its header, without expanding includes."""
        _, name, _ = _read_manifest_spec(
            self._require_manifest_path(path),
            input_path_guard=self._guard_manifest_input,
        )
        return str(name)

    def _require_bound_manifest_model(
        self,
        manifest: Manifest,
        manifest_path: Path,
    ) -> None:
        if self._materialized_package is None:
            return
        if manifest.source_path is None:
            raise ArtifactError(
                "An acquired manifest model must retain its package source path."
            )
        source_path = self._materialized_package.require_manifest(
            manifest.source_path
        )
        if source_path != manifest_path:
            raise ArtifactError(
                "The acquired manifest model does not match the selected "
                "package entry."
            )

    def _admit_manifest(self, manifest: Manifest) -> None:
        """Admit the features a loaded or supplied Manifest needs, before any operation.

        A supplied model is admitted like a loaded file, and an acquired one
        may need only features that its package declares, which package
        admission already checked against this engine. The content's interface
        is read here too, so content with an invalid one is refused by every
        command that admits a Manifest.
        """
        features = manifest.needed_features()
        admit_manifest_features(features, manifest.source_path)
        self.content_interface()
        if self._materialized_package is None:
            return
        missing = sorted(
            set(features) - set(self._materialized_package.inspection.metadata.required_features)
        )
        if missing:
            raise ArtifactError(
                f"The selected manifest needs Site Ops feature(s) {', '.join(missing)}, "
                "which its package does not declare."
            )

    def content_interface(self) -> ContentInterface:
        """Read the selected content's interface once, from the package or the local workspace.

        Absent means the content provides no features. An invalid document
        raises rather than reading as absent, and is read again on the next
        call. Loading a Site never reads it.

        Raises:
            ContentError: The document is invalid.
            ArtifactError: A package carries the document without requiring
                the feature that reads it.
        """
        with self._content_interface_lock:
            if self._content_interface is not None:
                return self._content_interface
            if self._materialized_package is not None:
                metadata = self._materialized_package.inspection.metadata
                relative = workspace_payload_path(metadata.workspace_root, CONTENT_INTERFACE_PATH)
                path = None
                if any(entry.path == relative for entry in metadata.files):
                    if CONTENT_INTERFACE_FEATURE not in metadata.required_features:
                        raise ArtifactError(
                            f"A package that carries a content interface must require {CONTENT_INTERFACE_FEATURE}."
                        )
                    path = self._materialized_package.require_authored_file(
                        CONTENT_INTERFACE_PATH, label="Content interface",
                    )
            else:
                path = local_interface_path(self.workspace)
            self._content_interface = read_content_interface(path)
            return self._content_interface

    def _content_file(self, reference: str, *, label: str) -> Path:
        if self._materialized_package is not None:
            return self._materialized_package.require_authored_file(
                reference,
                label=label,
            )
        return (self.workspace / reference).resolve()

    def _deployment_template_paths(
        self,
        reference: str,
    ) -> tuple[Path, Path]:
        if self._materialized_package is None:
            source = (self.workspace / reference).resolve()
            return source, source
        bound = self._materialized_package.bind_template(reference)
        return bound.source_path, bound.artifact_path

    def _normalize_extra_sites_dirs(self, dirs: list[Path]) -> list[Path]:
        """Validate and deduplicate extra trusted site directories.

        Extra trusted directories are searched after the configuration root's
        `sites/` directory and before `sites.local/`. They receive the same
        trust level as `sites/`, so their Site files may declare `inherits`.

        Args:
            dirs: Candidate directories to add to the trusted search path.

        Returns:
            Resolved, deduplicated, order-preserving list.

        Raises:
            FileNotFoundError: If any directory does not exist.
            ValueError: If a directory collides with the configuration root's
                `sites/` or `sites.local/`. A `sites.local/` collision
                is specifically refused because registering it as trusted
                would let overlays inject inheritance, breaking the overlay
                security invariant.
        """
        primary = (self.site_config_root / "sites").resolve()
        overlay = (self.site_config_root / "sites.local").resolve()
        result: list[Path] = []
        seen: set[Path] = set()
        for candidate in dirs:
            resolved = Path(candidate).resolve()
            if not resolved.is_dir():
                raise FileNotFoundError(
                    f"Extra trusted Site directory not found: {candidate}"
                )
            if self._materialized_package is not None:
                try:
                    resolved.relative_to(
                        self._materialized_package.package_root
                    )
                except ValueError:
                    pass
                else:
                    raise ValueError(
                        "Extra trusted Site directories must stay outside "
                        "acquired package content."
                    )
            if resolved == primary:
                raise ValueError(
                    f"Extra Site dir '{candidate}' is the workspace's "
                    f"sites/ directory, which is already included by default."
                )
            if resolved == overlay:
                raise ValueError(
                    f"Extra Site dir '{candidate}' is the workspace's "
                    f"sites.local/ directory. Registering it as trusted "
                    f"would allow overlays to inject inheritance, so it is "
                    f"refused for security."
                )
            if resolved in seen:
                continue
            seen.add(resolved)
            result.append(resolved)
        return result

    @property
    def _trusted_sites_dirs(self) -> list[Path]:
        """All trusted site directories, in merge order.

        Trusted means: `inherits` is honored in files from these dirs.
        Excludes `sites.local/` (overlay, always strips `inherits`).
        """
        return [self.site_config_root / "sites", *self._extra_trusted_sites_dirs]

    def _find_trusted_site_file(self, identifier: str) -> Path | None:
        """Return the trusted file path for the named site.

        Resolves `identifier` against three workspace indexes built on
        first call:

        1. Path-form index (`regions/eu/munich-dev`) for explicit
           relative paths under any trusted `sites/` directory.
        2. Basename index (`munich-dev`) for the common shorthand. The
           basename invariant guarantees the basename maps to one file
           workspace-wide.
        3. Internal-name index for sites that declare a `name:` field
           distinct from their filename.

        The eager build catches workspace-wide drift (basename
        collisions, internal-name shadows) on the first lookup, so the
        invariants fire even for commands that only use the basename
        path.

        SiteTemplates are findable via a direct path probe so
        `load_site` can surface a friendly "cannot deploy a template"
        error rather than a generic "not found".

        `sites.local/` is never searched. Sites must live in a
        repository-controlled or operator-vouched trusted location.
        """
        self._ensure_site_indexes()
        # Path-form lookup first. A `/` in the identifier signals an
        # explicit relative path under a trusted `sites/` dir.
        if "/" in identifier or "\\" in identifier:
            try:
                normalized = _normalize_site_identifier(identifier)
            except ValueError:
                return None
            hit = self._rel_path_index.get(normalized)
            if hit is not None:
                return hit
            return self._find_template_path(normalized)
        # Basename lookup. The basename invariant makes this unambiguous.
        if identifier in self._basename_index:
            return self._basename_index[identifier]
        # Internal `name:` fallback.
        hit = self._internal_name_index.get(identifier)
        if hit is not None:
            return hit
        return self._find_template_path(identifier)

    def _find_template_path(self, identifier: str) -> Path | None:
        """Locate a SiteTemplate file matching `identifier`.

        Used by `_find_trusted_site_file` as a fallback so callers can
        surface a clear "this is a SiteTemplate, not deployable" error
        rather than a generic "not found". Walks subdirectories so a
        nested template (e.g., `sites/shared/base.yaml` resolved as
        `base`) gets the friendly error too.
        """
        for sites_dir in self._trusted_sites_dirs:
            if not sites_dir.exists():
                continue
            # Direct path probe (path-form identifier).
            for ext in (".yaml", ".yml"):
                candidate = sites_dir / f"{identifier}{ext}"
                if candidate.exists() and self._is_site_template(candidate):
                    return candidate
            # Recursive basename probe (so nested templates also hit
            # the friendly error path).
            if "/" not in identifier:
                for ext in ("*.yaml", "*.yml"):
                    for path in sorted(sites_dir.rglob(ext)):
                        if path.stem == identifier and self._is_site_template(path):
                            return path
        return None

    def _ensure_site_indexes(self) -> None:
        """Build the trusted-site indexes if they have not been built yet.

        Called by every site-touching entry point so the workspace
        invariants are enforced regardless of which lookup path the
        caller takes.
        """
        with self._internal_name_index_lock:
            if self._internal_name_index is None:
                basename, rel_path, internal = self._build_site_indexes()
                self._basename_index = basename
                self._rel_path_index = rel_path
                self._internal_name_index = internal

    def ensure_new_site_identity(self, name: str, destination: Path) -> None:
        """Check that a new file will not make the selected Site inventory ambiguous."""
        destination = Path(destination).resolve()
        for sites_dir in self._trusted_sites_dirs:
            root = sites_dir.resolve()
            if destination.is_relative_to(root):
                if destination.suffix not in {".yaml", ".yml"}:
                    raise ValueError("Configured Site files must use .yaml or .yml.")
                relative = destination.relative_to(root).with_suffix("").as_posix()
                break
        else:
            return
        if destination.exists() or destination.is_symlink():
            return
        indexes = self._build_site_indexes()
        for identity in (destination.stem, relative, name):
            for index in indexes:
                existing = index.get(identity)
                if existing is not None and existing.resolve() != destination:
                    raise ValueError(
                        "The new Site name or file path matches another configured Site. "
                        "Choose a distinct name and file."
                    )

    def _iter_trusted_site_files(
        self, include_templates: bool = False
    ) -> Iterator[tuple[Path, Path]]:
        """Yield `(sites_dir, abs_path)` for every Site file under a
        trusted directory, walking subdirectories.

        Skips SiteTemplates (`kind: SiteTemplate`) by default since
        those are inheritance-only and never selectable. Pass
        `include_templates=True` to keep them, useful when callers want
        to surface a friendly error if the operator tries to load one
        directly.
        """
        for sites_dir in self._trusted_sites_dirs:
            if not sites_dir.exists():
                continue
            for ext in ("*.yaml", "*.yml"):
                for path in sorted(sites_dir.rglob(ext)):
                    if not include_templates and self._is_site_template(path):
                        continue
                    yield sites_dir, path

    def _build_site_indexes(self) -> tuple[dict[str, Path], dict[str, Path], dict[str, Path]]:
        """Walk trusted dirs and build the basename, relative-path, and
        internal-name indexes.

        Workspace-load invariants enforced during the build:

        - Within any one trusted directory, every basename is unique
          across all subdirectories. Lets `-l name=munich-dev` resolve
          unambiguously when nested layouts are used.
        - Across trusted directories, basename collisions are
          legitimate overlays only when the relative path also matches.
          Cross-directory collisions where the relative path differs
          would create two distinct logical sites sharing one identifier
          and are rejected.
        - No internal `name:` collides with another file's basename.
        - No internal `name:` collides with another file's relative path
          (the path-form identifier).
        - No two sites declare the same internal `name:`.

        Returns:
            `(basename_index, rel_path_index, internal_name_index)`.
        """
        basename_to_path: dict[str, Path] = {}
        rel_path_to_path: dict[str, Path] = {}

        # Group files by their owning trusted directory so the within-dir
        # uniqueness check does not flag legitimate cross-dir overlays.
        per_dir: dict[Path, list[Path]] = {}
        for sites_dir, path in self._iter_trusted_site_files():
            per_dir.setdefault(sites_dir, []).append(path)

        for sites_dir, paths in per_dir.items():
            dir_basenames: dict[str, Path] = {}
            for path in paths:
                rel_path = path.relative_to(sites_dir).with_suffix("").as_posix()
                basename = path.stem

                # Within-dir basename invariant. Catches nested
                # collisions that would make `-l name=basename`
                # ambiguous.
                existing = dir_basenames.get(basename)
                if existing is not None:
                    raise ValueError(
                        f"Two Site files in `{sites_dir}` share basename "
                        f"`{basename}`: `{existing}` and `{path}`. Every "
                        f"basename must be unique within a trusted Site "
                        f"directory so `-l name={basename}` resolves "
                        f"unambiguously. Rename one of the files."
                    )
                dir_basenames[basename] = path
                # Cross-directory basename collisions are only valid
                # overlays when the relative path also matches. Otherwise
                # the same identifier would refer to two distinct logical
                # sites.
                existing_basename = basename_to_path.get(basename)
                if existing_basename is not None:
                    existing_rel = self._canonical_site_id(existing_basename)
                    if existing_rel != rel_path:
                        raise ValueError(
                            f"Cross-directory basename `{basename}` "
                            f"collision between `{existing_basename}` "
                            f"and `{path}`. Cross-directory basename "
                            f"matches are valid only when the relative "
                            f"path also matches (overlay). Different "
                            f"relative paths would let `-l name={basename}` "
                            f"refer to two distinct Sites. Rename one of "
                            f"the files."
                        )
                # First trusted dir wins on basename and relative path
                # (overlay semantics).
                basename_to_path.setdefault(basename, path)
                rel_path_to_path.setdefault(rel_path, path)

        internal_name_to_path: dict[str, Path] = {}
        for path in basename_to_path.values():
            try:
                data = _normalize_null_site_mappings(self._read_site_document(path))
            except (yaml.YAMLError, OSError, ValueError) as error:
                # load_site() reports it with context. A lookup by a name the
                # file may declare reports it too.
                self._note_unreadable_site(path, error)
                continue
            internal_name = self._read_internal_name(data)
            if not internal_name or internal_name == path.stem:
                continue
            collider = basename_to_path.get(internal_name)
            if collider is not None and collider.resolve() != path.resolve():
                raise ValueError(
                    f"Site `{path}` declares `name: {internal_name}` "
                    f"which collides with file basename `{collider.name}`. "
                    f"Each Site identity must resolve to exactly one file. "
                    f"If `{path.name}` is a copy you forgot to update, "
                    f"change its `name:` field to `{path.stem}`. Otherwise "
                    f"rename one of the files."
                )
            collider = rel_path_to_path.get(internal_name)
            if collider is not None and collider.resolve() != path.resolve():
                raise ValueError(
                    f"Site `{path}` declares `name: {internal_name}` "
                    f"which collides with the path-form identifier of "
                    f"file `{collider}`. Rename the `name:` field."
                )
            existing = internal_name_to_path.get(internal_name)
            if existing is not None and existing.resolve() != path.resolve():
                raise ValueError(
                    f"Two Sites declare the same `name: {internal_name}`: "
                    f"`{existing}` and `{path}`. Site names must be "
                    f"unique across the workspace."
                )
            internal_name_to_path[internal_name] = path
        return basename_to_path, rel_path_to_path, internal_name_to_path

    @staticmethod
    def _read_internal_name(data: dict[str, Any]) -> str | None:
        """Read the internal `name:` from a parsed site file.

        Supports the flat shape (`name:` at top level) and the K8s-style
        nested shape (`metadata.name:`). Returns None if neither is set.

        Type-safe on purpose. This runs while the workspace index is built,
        which is before any site is validated, so a malformed `metadata`, or a
        `name` that is a list, would otherwise surface here as an attribute
        error or as an unhashable-key error naming neither the file nor the
        key. Returning None defers the real diagnostic to `Site.from_data`,
        which names both.
        """
        if "spec" in data:
            metadata = data.get("metadata")
            if not isinstance(metadata, dict):
                return None
            name = metadata.get("name")
        else:
            name = data.get("name")
        return name if isinstance(name, str) else None

    def _canonical_site_id(self, site_path: Path) -> str:
        """Return the canonical relative-path identifier for a site file.

        Used to key the overlay merge in `_load_site_data`. Falls back to
        the basename when the path is not under any trusted directory
        as a defensive fallback that should not be needed in practice.
        """
        for sites_dir in self._trusted_sites_dirs:
            try:
                return site_path.relative_to(sites_dir).with_suffix("").as_posix()
            except ValueError:
                continue
        return site_path.stem

    def _deep_merge(self, base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        """Deep merge two dictionaries, with override taking precedence.

        Behavior:
        - Nested dicts are merged recursively
        - Lists are REPLACED entirely (not concatenated)
        - Scalar values from override replace base values

        Args:
            base: Base dictionary
            override: Override dictionary (values take precedence)

        Returns:
            New merged dictionary (neither input is modified)

        Example:
            >>> base = {"a": {"x": 1, "y": 2}, "b": [1, 2]}
            >>> override = {"a": {"x": 10}, "b": [3]}
            >>> _deep_merge(base, override)
            {"a": {"x": 10, "y": 2}, "b": [3]}  # Note: list replaced, not merged
        """
        result = copy.deepcopy(base)
        for key, value in override.items():
            if key in result and isinstance(result[key], dict) and isinstance(value, dict):
                result[key] = self._deep_merge(result[key], value)
            else:
                result[key] = copy.deepcopy(value)
        return result

    def _deep_merge_provenance(
        self,
        base: dict[str, Any],
        override: dict[str, Any],
        origin: str,
        prov: dict[str, str],
        prefix: str = "",
    ) -> dict[str, Any]:
        """Like `_deep_merge` but tracks per-key provenance.

        For each leaf key in `override`, records `prov[<dotted-path>] = origin`.
        Lists and scalars overwrite as a unit (matching `_deep_merge`'s
        list-replacement semantic), so the whole key gets the new origin.
        Nested dicts recurse so per-leaf attribution is preserved, even
        when the dict subtree is new (not present in `base`).

        `prov` is mutated in place. The returned dict is a new merged
        result. Neither input is modified.
        """
        result = copy.deepcopy(base)
        for key, value in override.items():
            full_key = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                if key in result and not isinstance(result[key], dict):
                    self._remove_provenance_subtree(prov, full_key)
                # Recurse whether or not the dict subtree exists in base.
                # When base lacks the key the inner walk attributes every
                # leaf. Otherwise it merges and only re-attributes leaves the
                # override actually touched.
                base_subtree = result[key] if key in result and isinstance(result[key], dict) else {}
                result[key] = self._deep_merge_provenance(
                    base_subtree, value, origin, prov, full_key
                )
            else:
                self._remove_provenance_subtree(prov, full_key)
                result[key] = copy.deepcopy(value)
                prov[full_key] = origin
        return result

    @staticmethod
    def _remove_provenance_subtree(
        prov: dict[str, str],
        path: str,
    ) -> None:
        """Remove an origin for `path` and every descendant below it."""
        descendant_prefix = f"{path}."
        stale = [
            key
            for key in prov
            if key == path or key.startswith(descendant_prefix)
        ]
        for key in stale:
            del prov[key]

    def _resolve_inherits(self, child_path: Path, inherits_value: str) -> Path:
        """Resolve an `inherits:` reference to an absolute path.

        Resolution starts relative to the child file. If a bare filename is
        missing there, the resolver checks only the configuration root's
        `sites/` directory. It does not search other extra directories or
        `sites.local/`.

        Files in `sites/` and extra trusted directories may author
        `inherits:`. The resolved parent is therefore not confined to a fixed
        set of filesystem roots. The security boundary is who can write those
        trusted directories. See the "Trust model" section in
        docs/site-configuration.md.

        Args:
            child_path: Absolute path of the file that declares `inherits`.
            inherits_value: The raw `inherits:` value from that file.

        Returns:
            Absolute, resolved path to the parent template.

        Raises:
            InheritedFileMissingError: If the parent cannot be resolved by
                either strategy. The error lists every path that was checked.
            ValueError: If the value is not a path.
        """
        # Checked here rather than with the other field types, since this is
        # read while the merge is assembled and a non-string reaches a path
        # join before any model exists to validate it.
        if not isinstance(inherits_value, str):
            raise ValueError(
                f"'inherits' in Site '{self._origin_label(child_path)}' must be "
                f"text naming one parent file, got "
                f"{type(inherits_value).__name__}. A Site has a single "
                f"inheritance chain, so chain the parents instead of listing them."
            )

        tried: list[Path] = []

        relative = (child_path.parent / inherits_value).resolve()
        tried.append(relative)
        if relative.exists():
            return relative

        if "/" not in inherits_value and "\\" not in inherits_value:
            workspace_candidate = (self.site_config_root / "sites" / inherits_value).resolve()
            if workspace_candidate != relative:
                tried.append(workspace_candidate)
                if workspace_candidate.exists():
                    logger.debug(
                        "Resolved Site inheritance from the workspace." if is_redaction_enabled() else
                        f"`inherits: {inherits_value}` in {child_path} resolved "
                        f"via workspace fallback to {workspace_candidate}"
                    )
                    return workspace_candidate

        searched = "\n  - ".join(str(p) for p in tried)
        raise InheritedFileMissingError(
            f"Inherited file not found for `inherits: {inherits_value}` "
            f"declared in {child_path}. Searched:\n  - {searched}",
            child_path,
        )

    def _site_file_layer(self, data: Any, path: Path) -> tuple[Any, SiteLayer]:
        """Check one Site file's size and features and return its data for the merge without them.

        The file is read under the value limit before any merge, provenance
        walk or listing reads it, so a file that holds more than 100,000
        values, counting each use of a YAML alias, nests more than 100 levels
        deep, or holds a value that contains itself, fails to load with
        `content.site-too-large`, naming the file.

        `requiredFeatures` is unioned across a Site's files rather than replaced
        like other lists, so each file's list is read in that file's own shape
        and the union is restored once every file has merged.
        """
        origin = self._origin_label(path)
        data = bounded_site_value(data, origin, path)
        features = read_site_features(data, origin, source=path)
        layer = SiteLayer(origin, copy.deepcopy(data) if isinstance(data, dict) else {}, features, path)
        return without_site_features(data), layer

    def _attach_site_features(
        self,
        name: str,
        merged: dict[str, Any],
        layers: Iterable[SiteLayer],
        prov: dict[str, str] | None,
    ) -> dict[str, Any]:
        """Restore the union of every file's `requiredFeatures` in the merged document's shape."""
        layers = tuple(layers)
        union = tuple(dict.fromkeys(feature for layer in layers for feature in layer.features))
        if len(union) > MAX_REQUIRED_FEATURES:
            raise ContentError(
                f"Site '{name}' lists more than 64 features across its files. List at most 64 in total.",
                code="content.invalid-type", subject="site", schema_field="requiredFeatures",
            )
        if not union:
            return merged
        if "spec" in merged:
            # A malformed envelope is reported when the Site is built.
            if not isinstance(merged["spec"], dict):
                return merged
            merged["spec"]["requiredFeatures"] = list(union)
        else:
            merged["requiredFeatures"] = list(union)
        if prov is not None:
            prov["requiredFeatures"] = ", ".join(layer.origin for layer in layers if layer.features)
        return merged

    def _load_inherited_data(
        self,
        path: Path,
        seen: list[Path] | None = None,
        prov: dict[str, str] | None = None,
        sources: list[str] | None = None,
    ) -> tuple[dict[str, Any], tuple[SiteLayer, ...]]:
        """Load inherited site template with support for chained inheritance.

        Resolves the `inherits` field recursively, merging parent data first.

        When called without a provenance dict, the merged result is
        memoized on `path.resolve()` for the orchestrator's lifetime so
        N sites sharing one template only parse it once. Provenance
        callers bypass the cache because each call mutates `prov`.

        Args:
            path: Absolute path to the inherited file
            seen: List of visited paths for cycle detection (preserves order)
            prov: Optional provenance dict. When supplied, every leaf key
                gets its origin attributed to the file that contributed
                the final value. Mutated in place.
            sources: Optional list collecting every file read, in merge order.
                Supplied only when a message needs to name them, since it
                bypasses the memo for the same reason `prov` does.

        Returns:
            Merged data from the inheritance chain, with metadata fields and
            `requiredFeatures` stripped, and each file's layer in merge order.

        Raises:
            FileNotFoundError: If inherited file doesn't exist
            ValueError: If circular inheritance is detected, kind is invalid,
                or a file's `requiredFeatures` is malformed or needs a later engine
            ContentError: `content.site-too-large`, when a file, or the
                chain the files merge into, holds more than 100,000 values or
                nests more than 100 levels deep.
        """
        if seen is None:
            seen = []

        # Normalize path for consistent cycle detection
        normalized = path.resolve()
        if normalized in seen:
            cycle_path = " -> ".join(str(p) for p in seen) + f" -> {normalized}"
            raise ValueError(f"Circular inheritance detected: {cycle_path}")
        seen.append(normalized)

        # The cache keeps its own copy of the data and layers, and a hit
        # returns a deep copy of both, so callers may mutate freely.
        # Skip cache when prov is supplied because each provenance call
        # mutates the caller's prov dict and is not idempotent.
        if prov is None and sources is None and normalized in self._inherited_data_cache:
            cached, cached_layers = self._inherited_data_cache[normalized]
            return copy.deepcopy(cached), copy.deepcopy(cached_layers)

        if not path.exists():
            raise FileNotFoundError(f"Inherited file not found: {path}")

        data = _normalize_null_site_mappings(self._read_site_document(path))

        kind = data.get("kind")
        # The value limits come first, since the refusal of a `kind` writes it.
        data, layer = self._site_file_layer(data, path)

        # Inherits parents must be SiteTemplates. A `kind: Site` parent
        # would chain deployable sites together, where editing one would
        # silently change the other. That is almost always an authoring
        # mistake. Use SiteTemplate for any reusable base.
        if kind is not None and kind != "SiteTemplate":
            raise ValueError(
                f"Cannot inherit from kind '{kind}' in {path}. "
                f"Inherits parents must be SiteTemplate."
            )

        # Handle chained inheritance
        if "inherits" in data:
            parent_path = self._resolve_inherits(path, data["inherits"])
            parent_data, parent_layers = self._load_inherited_data(
                parent_path, seen, prov=prov, sources=sources
            )
            layers = (*parent_layers, layer)
            # Recorded after the parent, so the list reads in merge order.
            if sources is not None:
                sources.append(self._origin_label(path))
            # Remove metadata fields before merging
            child_data = {
                k: v for k, v in data.items() if k not in ("inherits", "kind", "apiVersion")
            }
            if prov is not None:
                data = self._deep_merge_provenance(
                    parent_data, child_data, self._origin_label(path), prov
                )
            else:
                data = self._deep_merge(parent_data, child_data)
            # Each file was read under the value limit, and so is the chain they merge into.
            bounded_site_value(data, f"{self._origin_label(path)}, merged with the templates it inherits,", path)
        else:
            layers = (layer,)
            # Remove metadata fields from leaf template
            leaf_data = {k: v for k, v in data.items() if k not in ("kind", "apiVersion")}
            if sources is not None:
                sources.append(self._origin_label(path))
            if prov is not None:
                # Attribute every leaf in the leaf template to itself.
                data = self._deep_merge_provenance(
                    {}, leaf_data, self._origin_label(path), prov
                )
            else:
                data = leaf_data

        if prov is None and sources is None:
            self._inherited_data_cache[normalized] = (copy.deepcopy(data), copy.deepcopy(layers))

        logger.debug("Loaded inherited Site data." if is_redaction_enabled() else f"Loaded inherited data from: {path}")
        return data, layers

    def _load_site_data(
        self,
        name: str,
        prov: dict[str, str] | None = None,
        sources: list[str] | None = None,
    ) -> tuple[dict[str, Any], tuple[SiteLayer, ...]]:
        """Load and merge site data with inheritance and overlay support.

        Merge order (later overrides earlier):
        1. inherits target         - Parent template (resolved recursively)
        2. sites/                  - Primary trusted site definitions (committed)
        3. extra_trusted_sites_dirs - Additional trusted dirs, in list order
        4. sites.local/            - Local/CI overrides (gitignored)

        `inherits` handling:
        - The FIRST trusted directory to contain the site establishes the
          inheritance chain (`inherits` is honored).
        - Any later file (in another trusted dir OR in `sites.local/`) has
          its `inherits` stripped. A site has exactly one inheritance
          chain, determined by its base file.

        This means `sites.local/` cannot inject inheritance at all: the
        security invariant is preserved regardless of how many extra trusted
        dirs are configured.

        Identity (`name`, `metadata.name`) is set by the BASE file. Overlays
        in other trusted dirs and in `sites.local/` cannot rename the site.
        Lifting that rule would let an overlay produce a site whose name is
        not findable through any of the workspace indexes (built from the
        base file). Use `inherits:` or rename the base file instead.

        `requiredFeatures` is the one list that every file adds to rather
        than replaces, so a child cannot drop a feature its parent needs.

        Each file is read under the value limit as it loads, and so is the
        Site its files merge into, so a Site that holds more than 100,000
        values, or nests more than 100 levels deep, only once its parents and
        overlays merge fails to load as one file past the limit does.

        Args:
            name: Site name (filename without extension).
            prov: Optional provenance dict. When supplied, every leaf key
                in the merged data gets attributed to the file whose
                value won. The outer merge of inherited data uses plain
                `_deep_merge` so attributions from the chain walk
                survive (the inherited dict was already attributed
                inside `_load_inherited_data`). `requiredFeatures` is
                attributed to every file that lists a feature.

        Returns:
            Merged site data, and each file's layer in merge order.

        Raises:
            FileNotFoundError: If no trusted dir or sites.local/ has the file.
            ValueError: If inheritance creates a cycle, references invalid
                kind, an overlay tries to set `name`/`metadata.name`, or a
                file's `requiredFeatures` is malformed or needs a later engine.
            ContentError: `content.site-too-large`, when a file, or what the
                files merge into, holds more than 100,000 values or nests more
                than 100 levels deep.
        """
        site_dirs = [
            *self._trusted_sites_dirs,
            self.site_config_root / "sites.local",
        ]

        merged_data: dict[str, Any] = {}
        layers: list[SiteLayer] = []
        found = False
        is_base_file = True  # First file found establishes the inheritance chain
        base_path: Path | None = None

        for sites_dir in site_dirs:
            for ext in (".yaml", ".yml"):
                path = sites_dir / f"{name}{ext}"
                if path.exists():
                    data = _normalize_null_site_mappings(self._read_site_document(path))
                    data, layer = self._site_file_layer(data, path)

                    # Process inheritance only on the first file found (the base)
                    if is_base_file and "inherits" in data:
                        inherits_path = self._resolve_inherits(path, data["inherits"])
                        # Initialize seen list with current file to detect self-reference
                        inherited_data, inherited_layers = self._load_inherited_data(
                            inherits_path, seen=[path.resolve()], prov=prov, sources=sources
                        )
                        layers.extend(inherited_layers)
                        # Merge inherited into the working dict WITHOUT
                        # re-attribution. The per-leaf provenance for
                        # inherited keys was already set during the chain
                        # walk. The outer merge would otherwise clobber it with
                        # the parent file's label.
                        merged_data = self._deep_merge(merged_data, inherited_data)
                        # Remove inherits from data before merging
                        data = {k: v for k, v in data.items() if k != "inherits"}
                    elif not is_base_file and "inherits" in data:
                        # Strip inherits from any non-base file. For sites.local/
                        # this prevents runtime injection of inheritance (security).
                        # For additional trusted dirs it reflects the rule that a
                        # site has exactly one inheritance chain, established by
                        # the base file.
                        data = {k: v for k, v in data.items() if k != "inherits"}

                    # Reject overlay-renames-site. Identity is set by the
                    # base file. The workspace name indexes are built from
                    # base files, so an overlay rename produces a
                    # site unfindable through any index. Allow overlays
                    # to RESTATE the same name (the common case where
                    # extras-dir overlays mirror the base shape) and
                    # reject only when the overlay tries to CHANGE it.
                    # When the base omits an explicit `name:`, identity
                    # defaults to the basename of the canonical id, so
                    # an overlay introducing a different name is also
                    # a rename.
                    if not is_base_file:
                        overlay_name = self._read_internal_name(data)
                        if overlay_name is not None:
                            existing_name = (
                                self._read_internal_name(merged_data)
                                or name.rsplit("/", 1)[-1]
                            )
                            if overlay_name != existing_name:
                                raise ValueError(
                                    f"Overlay {path} cannot rename the Site "
                                    f"({existing_name!r} -> {overlay_name!r}). "
                                    f"Site identity is established by the base "
                                    f"file. Use `inherits:` or rename the base "
                                    f"file."
                                )

                    # Recorded after the inherit chain, so the list reads in
                    # merge order: parents first, then this file, then overlays.
                    if sources is not None:
                        sources.append(self._origin_label(path))
                    layers.append(layer)

                    if prov is not None:
                        merged_data = self._deep_merge_provenance(
                            merged_data, data, self._origin_label(path), prov
                        )
                    else:
                        merged_data = self._deep_merge(merged_data, data)
                    found = True
                    if is_base_file:
                        base_path = path
                        logger.debug("Loaded Site data." if is_redaction_enabled() else f"Loaded site data from: {path}")
                    else:
                        # DEBUG: avoids per-overlay noise across large fleets.
                        logger.debug("Applied a Site overlay." if is_redaction_enabled() else f"Site '{name}': applied overlay {path}")
                    is_base_file = False  # Subsequent files are overlays
                    break  # Only load one file per directory (prefer .yaml)

        if not found:
            where = "sites/"
            if self._extra_trusted_sites_dirs:
                where += ", extra trusted sites dirs,"
            where += " or sites.local/"
            raise FileNotFoundError(f"Site '{name}' not found in {where}")

        merged_data = self._attach_site_features(name, merged_data, layers, prov)
        if len(layers) > 1:
            origins = [layer.origin for layer in layers]
            merged_from = ", ".join(origins[:-1]) + " and " + origins[-1]
            bounded_site_value(merged_data, f"Site '{name}', merged from {merged_from},", base_path)
        return merged_data, tuple(layers)

    def _read_site_document(self, path: Path) -> dict[str, Any]:
        """Read one trusted Site or SiteTemplate file within the parser limits, as a mapping.

        A file that holds nothing, `null` or `[]` reads as an empty mapping,
        so an overlay that sets nothing changes nothing.

        Raises:
            ContentError: As `read_site_document` raises it, or
                `content.invalid-type` when the file holds a list or a value
                rather than a mapping. Each names the file.
            OSError: The file cannot be read.
        """
        label = self._origin_label(path)
        return require_site_mapping(read_site_document(path, label), label, path)

    def _note_unreadable_site(self, path: Path, error: Exception) -> None:
        """Keep why a trusted Site file could not be read, for a lookup that finds no file."""
        diagnostic = diagnostic_from_error(error, subject="site", source=path)
        label = self._origin_label(path)
        detail = diagnostic.private_detail
        if not detail.startswith(label):
            diagnostic = replace(diagnostic, private_detail=f"{label}: {detail}")
        self._unreadable_site_files.setdefault(path.resolve(), diagnostic)

    def _site_lookup_error(self, message: str) -> SiteLookupError:
        """A lookup that found no file, naming and carrying each trusted Site file that could not be read."""
        causes = tuple(self._unreadable_site_files.values())
        if not causes:
            return SiteLookupError(message)
        files = "1 trusted Site file" if len(causes) == 1 else f"{len(causes)} trusted Site files"
        details = " ".join(
            cause.private_detail if cause.private_detail.endswith(".") else f"{cause.private_detail}."
            for cause in causes
        )
        separator = " " if message.endswith(".") else ". "
        return SiteLookupError(
            f"{message}{separator}Site Ops could not read {files}, and the name may be declared there. {details}",
            causes,
        )

    def _origin_label(self, path: Path) -> str:
        """Return a stable configuration-root-relative label for a Site source.

        Used by the provenance walk so per-key attribution renders
        identically across machines. Falls back to the absolute path
        when the file lives outside the configuration root (e.g., an extra
        trusted dir under a different parent).
        """
        try:
            return path.resolve().relative_to(self.site_config_root).as_posix()
        except ValueError:
            return path.as_posix()

    def _name_the_files_behind(self, canonical_id: str, error: str) -> str:
        """Add the files a site was merged from to a validation error.

        A site is checked after its inherit chain and every overlay are merged,
        so the key that failed can come from a parent template, an extra
        trusted directory, or `sites.local/`. The site's own name points at
        none of those, and one shared parent produces the same error for every
        site that inherits it.

        Collected here rather than during the load, since threading it through
        the normal path would bypass the inherit-chain memo for every site
        instead of only for the one that failed.
        """
        sources: list[str] = []
        try:
            self._load_site_data(canonical_id, sources=sources)
        except (OSError, ValueError):
            return error
        if not sources:
            return error
        return f"{error} Merged from: {', '.join(sources)}."

    def load_site_with_provenance(self, name: str) -> tuple[Site, dict[str, str]]:
        """Load a site and return per-key provenance for its merged data.

        The provenance dict maps every dotted leaf key in the merged
        site to the workspace-relative path of the file whose value
        won. Used by `siteops sites <name> --show-sources` to show where each
        value came from after inherit + overlay merge.

        For sites authored with the K8s envelope shape (`spec:`,
        `metadata:`), prov keys are normalized to the flat-shape view
        (`subscription`, `labels.X`, `properties.X`) so callers do not
        need to know about the on-disk envelope.

        Args:
            name: Basename, relative path, or internal `name:` value.

        Returns:
            `(site, provenance)` where `site` is the fully resolved
            Site (matching `load_site(name)`) and `provenance` is the
            per-leaf origin map.
        """
        if "/" in name or "\\" in name:
            try:
                lookup_key = _normalize_site_identifier(name)
            except ValueError:
                lookup_key = name
        else:
            lookup_key = name
        site_path = self._find_trusted_site_file(lookup_key)
        if site_path is None:
            where = "sites/"
            if self._extra_trusted_sites_dirs:
                where += " or extra trusted sites dirs"
            raise self._site_lookup_error(f"Site file not found: {name} (searched {where})")
        if self._is_site_template(site_path):
            raise ValueError(
                f"Cannot load '{name}' as a site: it is a SiteTemplate "
                f"(inheritance-only). SiteTemplates cannot be deployed directly."
            )
        canonical_id = self._canonical_site_id(site_path)
        default_name = site_path.stem
        prov: dict[str, str] = {}
        merged_data, layers = self._load_site_data(canonical_id, prov=prov)
        _validate_resource(merged_data, "Site", site_path)
        # Built from merged data, so validation covers a key an overlay
        # contributed as well as one the base file carries.
        try:
            site = Site._from_layers(merged_data, source=name, default_name=default_name, layers=layers)
        except ValueError as e:
            raise ContentError(
                self._name_the_files_behind(canonical_id, str(e)),
                diagnostic=diagnostic_from_error(e, subject="site", source=site_path),
            ) from e
        # Normalize prov to the flat-shape view that matches `Site` so
        # display-time lookups like `prov["subscription"]` succeed
        # regardless of whether the on-disk file used the K8s envelope.
        prov = self._normalize_provenance_to_flat_shape(merged_data, prov)
        return site, prov

    @staticmethod
    def _normalize_provenance_to_flat_shape(
        merged_data: dict[str, Any], prov: dict[str, str]
    ) -> dict[str, str]:
        """Rewrite K8s-envelope prov keys to the flat-shape view.

        When the merged data uses `spec:`/`metadata:`, the walker
        attributed keys like `spec.subscription` and `metadata.name`.
        The flat-shape view used by the CLI display is `subscription`
        and `name`. Translate so the consumer sees one shape.

        The trigger is conservative: only rewrite when the merged data
        actually has the K8s-envelope shape (a `spec:` or `metadata:`
        top-level dict), and only for `Site` (or unspecified-kind)
        resources. Anything else is passed through to avoid silently
        mis-normalizing a flat-shape dict that happens to have a
        top-level field named `spec`.
        """
        kind = merged_data.get("kind")
        if kind not in (None, "Site"):
            return prov
        has_envelope = (
            isinstance(merged_data.get("spec"), dict)
            or isinstance(merged_data.get("metadata"), dict)
        )
        if not has_envelope:
            return prov
        new_prov: dict[str, str] = {}
        for key, origin in prov.items():
            if key == "spec" or key == "metadata" or key == "metadata.labels":
                continue
            if key.startswith("spec."):
                new_prov[key[len("spec."):]] = origin
            elif key == "metadata.name":
                new_prov["name"] = origin
            elif key.startswith("metadata.labels."):
                new_prov[key.replace("metadata.labels.", "labels.", 1)] = origin
            else:
                new_prov[key] = origin
        return new_prov

    def load_site(self, name: str) -> Site:
        """Load a site by name, applying inheritance and local overlays.

        `name` may be the site file's basename, its relative path under
        a trusted `sites/` directory, OR its internal `name:` field. All
        three forms are symmetric (see `_find_trusted_site_file`).

        Resolution order (later sources override earlier):
        1. Inherited site/template (if 'inherits' specified on the base file).
        2. Base site file from `sites/` or any extra trusted dir (first
           trusted dir containing the file wins).
        3. Overlays from any remaining trusted dirs (`inherits` stripped).
        4. Local overlay from `sites.local/<relative-path>.yaml` if present
           (`inherits` stripped). Keyed by the relative path of the base
           file under its trusted dir, so nested sites have nested overlays.

        Args:
            name: Basename, relative path, OR internal `name:` value.

        Returns:
            Fully resolved Site instance. Each call returns a new copy of
            the cached Site, so a caller can change it without changing
            what a later call returns.

        Raises:
            ValueError: If the site file is invalid, missing required
                fields, references a non-existent inherited file, or two
                files in the workspace would resolve to the same name.
            FileNotFoundError: If no form matches.
        """
        return private_site_copy(self._cached_site(name))

    def _cached_site(self, name: str) -> Site:
        """Load a site as `load_site` does, returning the cached instance itself.

        The cache holds one instance under each name it knows for a Site, so
        callers in this class compare instances to tell two names of one Site
        from two Sites. Nothing may change it. A Site that leaves this class
        is a copy.
        """
        # Normalize path-form identifiers (forward-slash separators) so
        # the cache lookup is consistent across `regions/eu/munich` and
        # `regions\\eu\\munich` and similar variants.
        if "/" in name or "\\" in name:
            try:
                lookup_key = _normalize_site_identifier(name)
            except ValueError:
                lookup_key = name
        else:
            lookup_key = name
        with self._cache_lock:
            if lookup_key in self._site_cache:
                return self._site_cache[lookup_key]

        site_path = self._find_trusted_site_file(lookup_key)
        if site_path is None:
            where = "sites/"
            if self._extra_trusted_sites_dirs:
                where += " or extra trusted sites dirs"
            raise self._site_lookup_error(f"Site file not found: {name} (searched {where})")

        # Canonical id keys the overlay merge in `_load_site_data`.
        # Equal to the basename for flat layouts, or to the relative
        # path under the owning trusted dir for nested layouts.
        canonical_id = self._canonical_site_id(site_path)
        # Default `Site.name` is the basename. Unique by invariant.
        default_name = site_path.stem

        # Check if this is a SiteTemplate (cannot be loaded directly)
        if self._is_site_template(site_path):
            raise ValueError(
                f"Cannot load '{name}' as a site: it is a SiteTemplate (inheritance-only). "
                f"SiteTemplates cannot be deployed directly."
            )

        # Load and merge site data (handles inheritance + local overlay)
        merged_data, layers = self._load_site_data(canonical_id)

        # Validate merged data
        _validate_resource(merged_data, "Site", site_path)

        # Built from merged data, so validation covers a key an overlay
        # contributed as well as one the base file carries.
        try:
            site = Site._from_layers(merged_data, source=name, default_name=default_name, layers=layers)
        except ValueError as e:
            raise ContentError(
                self._name_the_files_behind(canonical_id, str(e)),
                diagnostic=diagnostic_from_error(e, subject="site", source=site_path),
            ) from e

        # Each Site loads here once, before any selector reads its labels, so each of its files warns once.
        for message in cleared_labels_warnings(layers):
            warn(
                logger, SITE_LABELS_CLEARED,
                "A Site file writes `labels:` with no value under `metadata` and has no `spec` mapping, so it clears "
                "the labels that earlier files set. Add `spec: {}` to keep them, or remove `labels:`. Run `siteops "
                "validate` locally without redaction to see the files."
                if is_redaction_enabled() else message,
                site=site.name,
            )

        # Cache under every form the caller might use later. Always
        # under the canonical id (basename or relative path) and the
        # internal name. Also under whatever the caller actually passed
        # (and its normalized form, if a path-form identifier).
        with self._cache_lock:
            self._site_cache[canonical_id] = site
            if default_name != canonical_id:
                self._site_cache[default_name] = site
            if site.name and site.name not in self._site_cache:
                self._site_cache[site.name] = site
            self._site_cache[lookup_key] = site
            if name != lookup_key:
                self._site_cache[name] = site

        return site

    def _get_all_site_names(self) -> list[str]:
        """Get all deployable site names from trusted site directories.

        Recursively scans every trusted site directory for YAML files
        and returns the basenames of files that represent deployable
        sites (`kind: Site`). Files with `kind: SiteTemplate` are
        excluded (inheritance-only). Files in `sites.local/` are NOT
        discoverable. That directory is the overlay for committed and
        trusted sites, not a source of new site identities.

        The basename-uniqueness invariant (enforced by
        `_build_site_indexes`) guarantees each returned basename maps to
        exactly one file, even when nested under subdirectories.

        Returns:
            Sorted list of site basenames (filenames without extension).

        Note:
            Files that cannot be parsed are included and will error
            during `load_site()`. Allows proper error reporting with
            full context rather than silent omission.
        """
        site_names: set[str] = set()
        for _sites_dir, path in self._iter_trusted_site_files():
            site_names.add(path.stem)
        return sorted(site_names)  # Sort for deterministic order

    def _is_site_template(self, path: Path) -> bool:
        """Check if a YAML file is a SiteTemplate (inheritance-only).

        Memoized on resolved path for the orchestrator's lifetime.

        Args:
            path: Path to the YAML file

        Returns:
            True if the file has kind: SiteTemplate, False otherwise

        Note:
            Returns False if the file cannot be parsed, allowing load_site()
            to handle the error with proper context.
        """
        resolved = path.resolve()
        cached = self._template_check_cache.get(resolved)
        if cached is not None:
            return cached
        try:
            result = self._read_site_document(path).get("kind") == "SiteTemplate"
        except (yaml.YAMLError, OSError, ValueError) as error:
            # Read as a Site, so load_site() reports it with full context.
            self._note_unreadable_site(path, error)
            result = False
        self._template_check_cache[resolved] = result
        return result

    def load_all_sites(self) -> list[Site]:
        """Load all deployable sites from trusted site directories.

        Discovers sites from `sites/` and any extra trusted directories,
        then loads each (applying `sites.local/` overlays where present).
        Precedence within a single site: `sites.local/` > extra trusted
        dirs (last wins) > `sites/`.

        Memoized for the orchestrator's lifetime. The result is a stable
        snapshot of every site once the workspace finishes loading.
        Subsequent commands like `explain_no_match` reuse it. Each call
        returns a new list of new copies, so a caller can change the list
        or a Site in it without changing what a later call returns.

        Returns:
            List of all Site instances found (with merged configuration).
        """
        if self._all_sites_cache is not None:
            return [private_site_copy(site) for site in self._all_sites_cache]

        sites: list[Site] = []
        skipped = []

        for name in self._get_all_site_names():
            try:
                site = self._cached_site(name)
                sites.append(site)
            except (ValueError, yaml.YAMLError, OSError) as e:
                skipped.append(SiteLoadFailure(
                    name, diagnostic_from_error(e, subject="site"),
                ))

        # Recorded so a caller can fail on it. A site that does not load is one
        # the operator expected to deploy to, so a run that silently continues
        # against a smaller fleet is reporting success for work it did not do.
        self._skipped_sites = tuple(skipped)
        self._all_sites_cache = sites
        return [private_site_copy(site) for site in sites]

    @property
    def skipped_sites(self) -> tuple[SiteLoadFailure, ...]:
        """The Sites that failed to load on the last `load_all_sites`, with why.

        Validation and planning refuse a selected target set that these leave
        incomplete. The value is a tuple and has no setter, so no caller can
        clear the record they read.
        """
        return self._skipped_sites

    def load_parameters(self, path: Path) -> dict[str, Any]:
        """Load parameters from a YAML/JSON file with caching.

        Thread-safe caching prevents re-reading files during parallel deployments.
        Returns a deep copy to prevent mutation of cached data.

        Args:
            path: Path to the parameter file

        Returns:
            Dict of parameters (deep copy from cache)
        """
        path = path.resolve()
        if self._materialized_package is not None:
            path, _ = self._materialized_package.require_workspace_file(path)

        with self._params_cache_lock:
            if path in self._params_cache:
                return copy.deepcopy(self._params_cache[path])

        if not path.exists():
            logger.warning("Parameter file not found." if is_redaction_enabled() else f"Parameter file not found: {path}")
            return {}

        try:
            with open(path, "r", encoding="utf-8") as f:
                if path.suffix == ".json":
                    result = json.load(f, object_pairs_hook=_reject_duplicate_json_keys)
                else:
                    result = yamlio.load(f)
        except RecursionError:
            raise ContentError(
                f"Parameter file '{path}' cannot be read: it nests deeper than {_PARAMETER_MAX_DEPTH} levels.",
                subject="parameters", source=path,
            ) from None
        except yamlio.YamlStructureLimitError as error:
            reasons: dict[str | None, str] = {
                "bytes": f"it is larger than {yamlio.size_limit_text()}. Split its values into several files.",
                "depth": f"it nests deeper than {yamlio.MAX_DEPTH} levels as written. Write it with fewer levels.",
            }
            reason = reasons.get(
                error.limit, "it repeats YAML aliases more than Site Ops reads. Write repeated values with fewer aliases.",
            )
            raise yaml_limit_error(
                f"Parameter file '{path}' cannot be read: {reason}", error, subject="parameters", source=path,
            ) from None
        if result is None:
            result = {}
        if not isinstance(result, dict):
            raise ContentError(
                f"Parameter file '{path}' must contain a mapping.",
                code="content.invalid-type", subject="parameters", source=path,
            )
        problem = _parameter_data_problem(result)
        if problem is not None:
            raise ContentError(f"Parameter file '{path}' cannot be read: {problem}", subject="parameters", source=path)

        with self._params_cache_lock:
            self._params_cache[path] = result

        return copy.deepcopy(result)

    def _top_level_parameter_keys(self, data: Any, site: Site | None = None) -> dict[Any, str]:
        """Return the name that each top-level key of one parameter mapping gives, by the key as the mapping holds it.

        With a Site, a key with a template resolves once, as one pass of the
        merge resolves it, and as a name only, so no value is read, and a
        value that cannot resolve, or that a later file replaces, changes
        nothing. A key that cannot
        resolve keeps its template, for the merge to report, and a member
        that an absent optional label leaves out gives no name, as the merge
        leaves it out. A key that is not a string, or a template that resolves
        to a value that is not, gives no name either, and the merge reads it as
        it does without a rename.
        """
        if not isinstance(data, dict):
            return {}
        labels = site.labels if site is not None else {}
        names: dict[Any, str] = {}
        for key, value in data.items():
            name = key
            if site is not None:
                optional = OPTIONAL_LABEL_VALUE_PATTERN.fullmatch(value.strip()) if isinstance(value, str) else None
                if optional is not None and optional.group(1) not in labels:
                    continue
                if isinstance(name, str) and "{{" in name:
                    try:
                        name = self._resolve_template_strings(name, site)
                    except ValueError:
                        pass
            if isinstance(name, str):
                names[key] = name
        return names

    def _renamed_names(
        self, names: dict[Any, Any], path: Path, reference: str, site: Site | None,
    ) -> tuple[tuple[Path, str, str, str, str | None], ...]:
        """Return each old parameter name among one file's names, with the file, its new name and the Site it
        resolved for, or None when the file wrote it."""
        renamed = renamed_parameters(self.content_interface())
        return tuple(
            (path, reference, name, renamed[name], None if key == name or site is None else site.name)
            for key, name in names.items() if isinstance(name, str) and name in renamed
        )

    def _warn_renamed_parameters(self, found: Iterable[tuple[Path, str, str, str, str | None]]) -> None:
        """Warn with `deprecation.parameter-path-renamed` once per parameter file and old name."""
        for path, reference, old, new, site in found:
            key = (str(path), old)
            with self._admission_lock:
                if key in self._warned_parameter_renames:
                    continue
                self._warned_parameter_renames.add(key)
            warn(
                logger, PARAMETER_PATH_RENAMED,
                "A parameter file uses a parameter name that the selected content renamed. The old name still "
                "works, and content from before the rename reads only it. Once every pipeline that reads the "
                "file uses content with the new name, use the new name, and run `siteops validate` locally "
                "without redaction to see the file."
                if is_redaction_enabled() else parameter_rename_warning(reference, old, new, site),
                site=site,
            )

    def _refuse_renamed_names(
        self, passes: Iterable[tuple[dict[Any, str], str | None]], reference: str, path: Path,
    ) -> None:
        """Refuse a manifest parameter file whose names, in one read, give both names of a renamed parameter.

        Each read is the file's names, as written or as one pass resolves
        them for the named Site.

        Raises:
            ContentError: `content.site-path-conflict` for such a file.
        """
        interface = self.content_interface()
        for names, site_name in passes:
            found = renamed_parameter_conflicts(names.values(), interface, reference, path, site_name)
            if found:
                raise ContentError(found[0].private_detail, diagnostic=found[0])

    def _resolve_template_strings(
        self, value: Any, site: Site, step_outputs: dict[str, dict[str, Any]] | None = None
    ) -> Any:
        """Recursively resolve {{ site.X }} templates in values.

        Supports:
        - {{ site.name }}
        - {{ site.location }}
        - {{ site.resourceGroup }}
        - {{ site.subscription }}
        - {{ site.labels.<key> }}
        - {{ site.properties.<path> }} (nested paths supported)
        - {{ site.parameters.<path> }} (nested paths supported)

        Args:
            value: Value to resolve (string, dict, list, or other)
            site: Site to resolve variables from
            step_outputs: Optional step outputs for chaining

        Returns:
            Value with all site templates resolved

        Raises:
            ContentError: `content.site-set-in-text` or `content.invalid-type`,
                when a template writes into text a set or an integer past
                Python's digit limit, or a value that holds one. A value that
                is one template passes it through whole.
        """
        if isinstance(value, str):
            if OPTIONAL_LABEL_VALUE_PATTERN.search(value):
                raise ValueError("Optional label references require a complete parameter mapping value.")
            # Simple replacements
            result = value
            result = result.replace("{{ site.name }}", site.name)
            result = result.replace("{{ site.location }}", site.location)
            result = result.replace("{{ site.resourceGroup }}", site.resource_group)
            result = result.replace("{{ site.subscription }}", site.subscription)

            # Labels
            for key, val in site.labels.items():
                reference = f"{{{{ site.labels.{key} }}}}"
                if reference in result:
                    refuse_without_text(site.name, f"labels.{key}", val)
                    result = result.replace(reference, str(val))

            # Properties (complex paths) - may return non-string for entire object/array templates
            result = self._resolve_properties_templates(result, site.properties, site.name)

            # Parameters (complex paths) - only if result is still a string
            # (properties resolution may have returned a list/dict for templates like {{ site.properties.endpoints }})
            if isinstance(result, str) and "site.parameters" in result:
                # A Site that writes a renamed parameter's old name reads it under either name.
                result = self._resolve_parameters_templates(
                    result, reference_parameters(site, self.content_interface()), site.name,
                )

            return result

        elif isinstance(value, dict):
            selected: dict[Any, Any] = {}
            for key, item in value.items():
                if isinstance(key, str) and OPTIONAL_LABEL_VALUE_PATTERN.search(key):
                    raise ValueError("Optional label references cannot be parameter mapping names.")
                optional = OPTIONAL_LABEL_VALUE_PATTERN.fullmatch(item.strip()) if isinstance(item, str) else None
                if optional is not None:
                    label = optional.group(1)
                    if label not in site.labels:
                        continue
                    refuse_without_text(site.name, f"labels.{label}", site.labels[label])
                    item = str(site.labels[label])
                selected[key] = item
            return _resolve_parameter_mapping(
                selected, lambda v: self._resolve_template_strings(v, site, step_outputs)
            )
        elif isinstance(value, list):
            return [self._resolve_template_strings(v, site, step_outputs) for v in value]
        return value

    def _resolve_parameters_templates(self, value: str, parameters: dict[str, Any], site_name: str) -> Any:
        """Resolve {{ site.parameters.<path> }} templates in a string.

        Supports nested paths like:
        - {{ site.parameters.clusterName }}
        - {{ site.parameters.storage.tier }}

        Args:
            value: String potentially containing parameter templates
            parameters: Site parameters dict
            site_name: The Site to name when a value cannot be written into text

        Returns:
            Resolved value (may be non-string if entire value is a single template)
        """
        # Check if entire string is a single template (for complex types)
        stripped = value.strip()
        full_match = SITE_PARAMETERS_PATTERN.fullmatch(stripped)
        if full_match:
            path = full_match.group(1)
            resolved = self._resolve_property_path(parameters, path)
            if resolved is not None:
                return resolved
            # Return original if path not found
            return value

        # For strings with embedded templates, do string substitution
        def replacer(match: re.Match) -> str:
            path = match.group(1)
            resolved = self._resolve_property_path(parameters, path)
            if resolved is not None:
                refuse_without_text(site_name, f"parameters.{path}", resolved)
                return str(resolved)
            return match.group(0)  # Return original if not found

        return SITE_PARAMETERS_PATTERN.sub(replacer, value)

    def _resolve_properties_templates(self, value: str, properties: dict[str, Any], site_name: str) -> Any:
        """Resolve {{ site.properties.<path> }} templates in a string.

        Supports nested paths like:
        - {{ site.properties.network.gateway }}
        - {{ site.properties.deviceEndpoints[0].host }}
        - {{ site.properties.deviceEndpoints }} (returns entire list/object)

        Args:
            value: String potentially containing property templates
            properties: Site properties dict
            site_name: The Site to name when a value cannot be written into text

        Returns:
            Resolved value (may be non-string if entire value is a single template)
        """
        # Check if entire string is a single template (for complex types)
        stripped = value.strip()
        full_match = SITE_PROPERTIES_PATTERN.fullmatch(stripped)
        if full_match:
            path = full_match.group(1)
            resolved = self._resolve_property_path(properties, path)
            if resolved is not None:
                return resolved
            return value

        # For strings with embedded templates, do string substitution
        def replacer(match: re.Match) -> str:
            path = match.group(1)
            resolved = self._resolve_property_path(properties, path)
            if resolved is not None:
                refuse_without_text(site_name, f"properties.{path}", resolved)
                # Convert to string for embedded templates
                if isinstance(resolved, (dict, list)):
                    return json.dumps(resolved)
                return str(resolved)
            return match.group(0)  # Return original if not found

        return SITE_PROPERTIES_PATTERN.sub(replacer, value)

    def _resolve_property_path(self, obj: Any, path: str) -> Any:
        """Resolve a dotted path with optional array indices.

        Examples:
            - "network.gateway" -> obj["network"]["gateway"]
            - "endpoints[0].host" -> obj["endpoints"][0]["host"]
            - "devices[0]" -> obj["devices"][0]

        Args:
            obj: Object to traverse
            path: Dotted path with optional [N] indices

        Returns:
            Resolved value, or None if the path is malformed or does not exist
        """
        try:
            segments = property_path_segments(path)
        except ValueError:
            return None
        return read_property_path(obj, segments)

    @staticmethod
    def _require_selected_parameter_file(
        declared: str, resolved: str, site: Site, workspace: Path, tier: str
    ) -> None:
        """Fail when a site-selected parameter file does not resolve to a real file.

        A path carrying a variable, such as
        `parameters/<area>/{{ site.properties.X }}.yaml`, means the site picks
        which file to load. Two cases are rejected:

        - The site does not carry the property, so the variable survives and the
          path names no file.
        - The site carries a value naming a file that does not exist.

        Either is a site or manifest defect rather than an intentional skip.
        Without this check the deploy reports success with those parameters
        missing, so neither is visible. A path with no variable in it is a fixed input the
        manifest author controls, and a missing one stays a warning so an
        optional file keeps working.

        Raises:
            ParameterSelectionError: If the path is site-selected and names no file.
        """
        if "{{" not in declared:
            return

        if "{{" in resolved:
            raise ParameterSelectionError(
                f"{tier} parameter path '{declared}' did not resolve for Site "
                f"'{site.name}' (resolved to '{resolved}'). The Site does not "
                f"carry the property the path selects on. Add it to the Site or "
                f"to the Site it inherits from."
            )

        resolved_path = Path(resolved)
        if resolved_path.is_absolute():
            raise ParameterSelectionError(
                f"{tier} parameter path '{declared}' resolved to "
                f"'{resolved}' for Site '{site.name}', but site-selected "
                "parameter paths must be relative to the workspace.",
                code="content.path-invalid", subject="parameters",
            )

        if ".." in resolved_path.parts:
            raise ParameterSelectionError(
                f"{tier} parameter path '{declared}' resolved to "
                f"'{resolved}' for Site '{site.name}', but site-selected "
                "parameter paths must not contain '..' path segments.",
                code="content.path-invalid", subject="parameters",
            )

        workspace_root = workspace.resolve()
        full_path = (workspace_root / resolved_path).resolve()
        try:
            full_path.relative_to(workspace_root)
        except ValueError as exc:
            raise ParameterSelectionError(
                f"{tier} parameter path '{declared}' resolved to "
                f"'{resolved}' for Site '{site.name}', which resolves outside "
                "the workspace.",
                code="content.path-invalid", subject="parameters",
            ) from exc

        if not full_path.is_file():
            raise ParameterSelectionError(
                f"{tier} parameter path '{declared}' resolved to "
                f"'{resolved}' for Site '{site.name}', which does not exist. "
                f"Check the value the Site selects for a typo, or add the file.",
                code="content.file-missing", subject="parameters",
            )

    def _kubectl_file_validation_error(
        self,
        file_path: str,
        workspace: Path,
    ) -> ContentDiagnostic | None:
        """Validate one known kubectl file path without contacting a cluster."""
        security_error = self._kubectl_file_security_error(
            file_path,
            workspace,
        )
        if security_error is not None:
            return security_error
        if HTTPS_URL_PATTERN.match(file_path):
            return None
        if self._materialized_package is not None:
            try:
                self._materialized_package.require_authored_path(
                    file_path,
                    label="Kubectl file",
                )
            except ArtifactError as error:
                return diagnostic_from_error(error, subject="manifest")
            return None

        workspace_root = workspace.resolve()
        resolved = (workspace_root / file_path).resolve()
        if not resolved.exists():
            return ContentDiagnostic("content.file-missing", f"Kubectl file not found: {file_path}", "manifest")
        return None

    def _kubectl_file_security_error(
        self,
        file_path: str,
        workspace: Path,
    ) -> ContentDiagnostic | None:
        """Validate kubectl URL scheme and workspace confinement."""
        if HTTPS_URL_PATTERN.match(file_path):
            if self._materialized_package is not None:
                return ContentDiagnostic("content.other",
                    "Acquired package kubectl inputs must be local verified "
                    "workspace paths, not remote URLs.", "manifest",
                )
            return None
        if file_path.lower().startswith("http://"):
            return ContentDiagnostic("content.path-invalid", f"HTTP URLs not allowed (use HTTPS): {file_path}", "manifest")
        if self._materialized_package is not None:
            try:
                self._materialized_package.authored_path(
                    file_path,
                    label="Kubectl file",
                )
            except ArtifactError as error:
                return diagnostic_from_error(error, subject="manifest")
            return None

        workspace_root = workspace.resolve()
        resolved = (workspace_root / file_path).resolve()
        try:
            resolved.relative_to(workspace_root)
        except ValueError:
            return ContentDiagnostic("content.path-invalid",
                "Kubectl file must stay within the workspace: "
                f"{file_path}", "manifest",
            )
        return None

    def _resolve_property_path_with_presence(
        self,
        obj: Any,
        path: str,
    ) -> tuple[bool, Any]:
        """Resolve a property path while distinguishing absent from null."""
        try:
            segments = property_path_segments(path)
        except ValueError as error:
            raise ParameterSelectionError(str(error)) from None
        current = obj
        traversed: list[str] = []
        for key, index in segments:
            if not isinstance(current, dict):
                parent = ".".join(traversed) or "properties"
                raise ParameterSelectionError(
                    f"site.properties.{parent} must be a mapping to resolve "
                    f"site.properties.{path}, got "
                    f"{type(current).__name__}."
                )
            if key not in current:
                return False, None
            current = current[key]
            traversed.append(key)
            if index is None:
                continue
            if not isinstance(current, list) or index >= len(current):
                raise ParameterSelectionError(
                    f"site.properties.{'.'.join(traversed)} must be a list containing "
                    f"index {index} to resolve site.properties.{path}."
                )
            current = current[index]
            traversed[-1] = f"{key}[{index}]"
        return True, current

    def _expand_manifest_parameter_source(
        self,
        source: str | ParameterSource,
        manifest: Manifest,
        site: Site,
    ) -> list[tuple[str, tuple[str, ...]]]:
        """Resolve one manifest parameter source into ordered file paths."""
        if isinstance(source, str):
            resolved = manifest.resolve_parameter_path(source, site)
            self._require_selected_parameter_file(
                source,
                resolved,
                site,
                self.workspace,
                "Manifest",
            )
            return [(resolved, ())]

        if source.for_each is None:
            resolved = manifest.resolve_parameter_path(source.path, site)
            self._require_selected_parameter_file(
                source.path,
                resolved,
                site,
                self.workspace,
                "Manifest",
            )
            return [(resolved, source.collections)]

        match = SITE_PROPERTIES_PATTERN.fullmatch(source.for_each)
        if not match:
            raise ParameterSelectionError(
                f"Manifest parameter source '{source.path}' declares forEach "
                f"as '{source.for_each}', but forEach must be one complete "
                "`{{ site.properties.X }}` expression."
            )

        property_path = match.group(1)
        found, values = self._resolve_property_path_with_presence(
            site.properties,
            property_path,
        )
        if not found:
            return []
        if values is None:
            raise ParameterSelectionError(
                f"Site '{site.name}' sets properties.{property_path} to null. "
                "Omit the key for no selection, or use [] to clear an "
                "inherited selection."
            )
        if isinstance(values, str):
            if values == "none":
                replacement = "[]"
            else:
                replacement = f"[{values}]"
            raise ParameterSelectionError(
                f"Site '{site.name}' sets properties.{property_path} to the "
                f"legacy scalar {values!r}. Replace it with the ordered list "
                f"{replacement}.",
                code="content.legacy-resource-selection", subject="site",
            )
        if not isinstance(values, list):
            raise ParameterSelectionError(
                f"Site '{site.name}' properties.{property_path} must be an "
                f"ordered list of resource set names, got "
                f"{type(values).__name__}.",
                code="content.invalid-type", subject="site",
            )

        items: list[str] = []
        for index, value in enumerate(values):
            if not isinstance(value, str) or not value.strip():
                raise ParameterSelectionError(
                    f"Site '{site.name}' properties.{property_path}[{index}] "
                    "must be a non-empty resource set name."
                )
            item = value.strip()
            if item in items:
                raise ParameterSelectionError(
                    f"Site '{site.name}' properties.{property_path} selects "
                    f"resource set '{item}' more than once."
                )
            items.append(item)

        expanded: list[tuple[str, tuple[str, ...]]] = []
        for item in items:
            declared = source.path
            item_path = declared.replace("{{ item }}", item)
            resolved = manifest.resolve_parameter_path(item_path, site)
            self._require_selected_parameter_file(
                declared,
                resolved,
                site,
                self.workspace,
                "Manifest",
            )
            expanded.append((resolved, source.collections))
        return expanded

    def _load_composition_contract(self, manifest: Manifest) -> CompositionContract | None:
        """Read the Manifest's composition contract, refusing one that governs a renamed parameter.

        Raises:
            CompositionError: The contract cannot be read, or governs a
                parameter that the content renames, under either name.
        """
        contract = self._read_composition_contract(manifest)
        conflicts = self._composition_rename_conflicts(contract)
        if conflicts:
            raise _composition_rename_error(conflicts)
        return contract

    def _composition_rename_conflicts(
        self, contract: CompositionContract | None,
    ) -> tuple[tuple[str, str, str, str], ...]:
        """Return each collection, its parameter, and the old and new names, where the content renames it."""
        if contract is None:
            return ()
        return tuple(sorted(
            (name, spec.path, old, new)
            for name, spec in contract.collections.items()
            for old, new in renamed_parameters(self.content_interface()).items() if spec.path in (old, new)
        ))

    def _read_composition_contract(self, manifest: Manifest) -> CompositionContract | None:
        if not manifest.parameter_compositions:
            return None
        contracts = [
            load_contract(
                self._content_file(
                    path,
                    label="Parameter composition",
                )
            )
            for path in manifest.parameter_compositions
        ]
        return merge_contracts(contracts)

    def _resolve_manifest_parameters(
        self,
        manifest: Manifest,
        site: Site,
    ) -> tuple[
        dict[str, Any],
        CompositionResult | None,
        CompositionContract | None,
    ]:
        """Resolve and compose the manifest parameter tier once per site."""
        tier = self._manifest_parameter_tier(manifest, site)
        return copy.deepcopy(tier.parameters), tier.result, tier.contract

    def _manifest_parameter_tier(self, manifest: Manifest, site: Site) -> _ManifestParameterTier:
        """Resolve and compose the manifest parameter tier once per site.

        Each file resolves on its own, as before, and then carries each
        renamed parameter it sets to the new name, so the files merge and
        compose under one name. A file whose names give both names, as written
        or once they resolve for the Site, is refused first. The result also
        holds the name each carried key was written under, and each old name
        a file set, for the caller to warn once the file is known to pass.
        The cache shares the result, so a caller that changes its parameters
        copies them first.

        Raises:
            ContentError: `content.site-path-conflict` for such a file.
            CompositionError: A file carries a renamed parameter into a
                composed collection, or composition fails.
        """
        manifest_key = (
            str(manifest.source_path)
            if manifest.source_path is not None
            else "<memory>"
        )
        manifest_state = {
            "parameters": manifest.parameters,
            "parameterCompositions": manifest.parameter_compositions,
            "steps": manifest.steps,
        }
        site_state = {
                "name": site.name,
                "subscription": site.subscription,
                "resourceGroup": site.resource_group,
                "location": site.location,
                "labels": site.labels,
                "properties": site.properties,
                # A reference to a renamed parameter reads it under either name the Site sets.
                "parameters": reference_parameters(site, self.content_interface()),
        }
        key = (
            manifest_key,
            value_digest(manifest_state),
            site.name,
            value_digest(site_state),
        )
        with self._composition_cache_lock:
            cached = self._composition_cache.get(key)
        if cached is not None:
            return cached

        interface = self.content_interface()
        renamed = renamed_parameters(interface)
        renames = bool(renamed)
        authored: dict[Any, Any] = {}
        renamed_names: list[tuple[Path, str, str, str, str | None]] = []
        contract = self._load_composition_contract(manifest)
        loaded: list[LoadedParameterSource] = []
        plain_parameters: dict[str, Any] = {}
        resolved_sources: dict[Path, tuple[str, tuple[str, ...]]] = {}
        for source in manifest.parameters:
            for resolved_path, collections in (
                self._expand_manifest_parameter_source(
                    source,
                    manifest,
                    site,
                )
            ):
                full_path = self._content_file(
                    resolved_path,
                    label="Manifest parameter file",
                )
                previous = resolved_sources.get(full_path)
                if previous is not None:
                    previous_path, previous_collections = previous
                    detail = (
                        ""
                        if previous_collections == collections
                        else " with different `collections` metadata"
                    )
                    raise ParameterSelectionError(
                        "Manifest parameter sources "
                        f"{previous_path!r} and {resolved_path!r} resolve to "
                        f"'{resolved_path}' more than once for Site "
                        f"'{site.name}'{detail}. Select each source once."
                    )
                resolved_sources[full_path] = (resolved_path, collections)
                if not full_path.exists():
                    if collections:
                        raise CompositionError(
                            f"Governed parameter source '{resolved_path}' "
                            "does not exist."
                        )
                    logger.warning(
                        f"Manifest parameter file not found: {full_path}"
                    )
                    continue
                file_parameters = self.load_parameters(full_path)
                first: dict[Any, str] = {}
                if renames:
                    # A file's own names, as written and once they resolve in the first pass, decide a conflict
                    # before any of its values resolve.
                    written = self._top_level_parameter_keys(file_parameters)
                    first = self._top_level_parameter_keys(file_parameters, site)
                    self._refuse_renamed_names(((written, None), (first, site.name)), resolved_path, full_path)
                resolved_parameters = self._resolve_template_strings(
                    file_parameters,
                    site,
                )
                if renames:
                    # The merge resolves this first-pass mapping once more, so the second pass reads its names
                    # and leaves out what it leaves out.
                    second = self._top_level_parameter_keys(resolved_parameters, site)
                    self._refuse_renamed_names(((second, site.name),), resolved_path, full_path)
                    literal = {name for key, name in first.items() if key == name}
                    renamed_names.extend(
                        (full_path, resolved_path, name, renamed[name],
                         None if key == name and name in literal else site.name)
                        for key, name in second.items() if name in renamed
                    )
                    for written_key, name in first.items():
                        if isinstance(name, str) and "{{" not in name:
                            authored[renamed.get(name, name)] = written_key
                    resolved_parameters = carry_parameter_names(resolved_parameters, interface)
                if contract is None:
                    if collections:
                        raise CompositionError(
                            f"{resolved_path}: parameter source declares "
                            "`collections` but the manifest has no "
                            "`parameterCompositions` contract."
                        )
                    if contains_composition_metadata(resolved_parameters):
                        raise CompositionError(
                            f"{resolved_path}: `_siteops` requires an active "
                            "`ParameterComposition` contract."
                        )
                    plain_parameters = self._deep_merge(
                        plain_parameters,
                        resolved_parameters,
                    )
                    continue
                loaded.append(
                    LoadedParameterSource(
                        path=Path(resolved_path),
                        data=resolved_parameters,
                        collections=collections,
                    )
                )

        result: CompositionResult | None = None
        if contract is not None:
            result = compose_sources(contract, loaded)
            plain_parameters = result.parameters
        self._validate_composition_lower_tiers(
            manifest,
            site,
            contract,
        )

        cached = _ManifestParameterTier(plain_parameters, result, contract, authored, tuple(renamed_names))
        with self._composition_cache_lock:
            self._composition_cache[key] = cached
        return cached

    def _validate_composition_lower_tiers(
        self,
        manifest: Manifest,
        site: Site,
        contract: CompositionContract | None,
    ) -> None:
        """Keep composition metadata and governed arrays at manifest level."""
        # The parameters the merge reads, as the cache key reads them, so an old name that a later file overrides
        # decides nothing.
        parameters = carried_parameters(site, self.content_interface())[0]
        if contains_composition_metadata(parameters):
            raise CompositionError(
                f"Site '{site.name}' carries `_siteops` in site.parameters. "
                "Composition metadata is allowed only in manifest-level "
                "parameter sources."
            )
        governed_paths = (
            {spec.path for spec in contract.collections.values()}
            if contract is not None
            else set()
        )
        governed_site_keys = governed_paths & set(parameters)
        if governed_site_keys:
            raise CompositionError(
                f"Site '{site.name}' writes composed collection(s) "
                f"{sorted(governed_site_keys)} in site.parameters. Select a "
                "manifest-level resource set instead."
            )

        for step in manifest.steps:
            if not isinstance(step, DeploymentStep):
                continue
            for param_path in step.parameters:
                resolved_path = manifest.resolve_parameter_path(
                    param_path,
                    site,
                )
                if "{{" in resolved_path:
                    continue
                full_path = self._content_file(
                    resolved_path,
                    label="Step parameter file",
                )
                if not full_path.is_file():
                    continue
                file_params = self.load_parameters(full_path)
                if contains_composition_metadata(file_params):
                    raise CompositionError(
                        f"Step parameter file '{resolved_path}' carries "
                        "`_siteops`. Composition metadata is allowed only in "
                        "manifest-level parameter sources."
                    )
                governed_step_keys = governed_paths & set(file_params)
                if governed_step_keys:
                    raise CompositionError(
                        f"Step parameter file '{resolved_path}' writes "
                        f"composed collection(s) "
                        f"{sorted(governed_step_keys)}. Attach resource "
                        "definitions at manifest level."
                    )

    def _validate_composition_step_coverage(
        self,
        manifest: Manifest,
        site: Site,
        contract: CompositionContract,
        result: CompositionResult,
        parameter_names_by_step: dict[str, frozenset[str]],
    ) -> None:
        """Require each composed writer to reach an ordered deployment step."""
        collection_steps: dict[str, list[int]] = {
            name: [] for name in contract.collections
        }
        for index, step in enumerate(manifest.steps):
            if not isinstance(step, DeploymentStep):
                continue
            if self._check_step_site_compatibility(step, site) is not None:
                continue
            if not self._evaluate_condition(step.when, site):
                continue
            accepted = parameter_names_by_step.get(step.name)
            if accepted is None:
                continue
            for name, spec in contract.collections.items():
                if spec.path in accepted:
                    collection_steps[name].append(index)

        for name, composed_entries in result.entries.items():
            if not composed_entries:
                continue
            if not collection_steps[name]:
                raise CompositionError(
                    f"Site '{site.name}' composes collection '{name}', but no "
                    "selected deployment step accepts its parameter path "
                    f"'{contract.collections[name].path}'."
                )
            if len(collection_steps[name]) > 1:
                step_names = [
                    manifest.steps[index].name
                    for index in collection_steps[name]
                ]
                raise CompositionError(
                    f"Site '{site.name}' composes collection '{name}', but "
                    "more than one selected deployment step accepts its "
                    f"parameter path '{contract.collections[name].path}': "
                    f"{step_names}."
                )

        for reference in result.references:
            if (
                reference.target_collection is None
                or reference.external
                or reference.target_source is None
            ):
                continue
            provider_steps = collection_steps[reference.target_collection]
            consumer_steps = collection_steps[reference.source_collection]
            if not provider_steps or not consumer_steps:
                continue
            if min(provider_steps) > min(consumer_steps):
                raise CompositionError(
                    f"Site '{site.name}' rule '{reference.rule_id}' deploys "
                    f"provider collection '{reference.target_collection}' "
                    f"after consumer collection "
                    f"'{reference.source_collection}'."
                )

    def _merge_known_parameters(
        self,
        step: DeploymentStep,
        site: Site,
        manifest: Manifest,
    ) -> dict[str, Any]:
        """Merge parameter tiers and resolve values known from the site.

        When the content renames a parameter, each manifest and step file
        carries it to the new name before the tiers merge, as admission
        carries it in the Site's files, so the documented precedence holds
        whichever name each file uses. A name that only a key with a template
        gives settles once the merged parameters resolve.
        """
        tier = self._manifest_parameter_tier(manifest, site)
        # The merge below copies the shared tier before it changes anything.
        params = tier.parameters
        interface = self.content_interface()
        renames = bool(renamed_parameters(interface))
        authored = dict(tier.authored)
        if renames:
            self._warn_renamed_parameters(tier.renamed)
        # 2. Merge site-level parameters (site-specific overrides)
        if renames:
            site_parameters, site_old = carried_parameters(site, interface)
            authored.update({key: site_old.get(key, key) for key in site_parameters})
        else:
            site_parameters = site.get_all_parameters()
        params = self._deep_merge(params, site_parameters)

        # 3. Merge step-level parameter files (step-specific overrides)
        for param_path in step.parameters:
            resolved_path = manifest.resolve_parameter_path(param_path, site)
            self._require_selected_parameter_file(param_path, resolved_path, site, self.workspace, "Step")
            full_path = self._content_file(
                resolved_path,
                label="Step parameter file",
            )
            if full_path.exists():
                file_params = self.load_parameters(full_path)
                if renames:
                    names = self._top_level_parameter_keys(file_params, site)
                    for found in (
                        renamed_parameter_conflicts(file_params, interface, resolved_path, full_path),
                        renamed_parameter_conflicts(names.values(), interface, resolved_path, full_path, site.name),
                    ):
                        if found:
                            raise ContentError(found[0].private_detail, diagnostic=found[0])
                    self._warn_renamed_parameters(self._renamed_names(names, full_path, resolved_path, site))
                    for key in file_params:
                        if isinstance(key, str) and "{{" not in key:
                            authored[renamed_parameters(interface).get(key, key)] = key
                    file_params = carry_parameter_names(file_params, interface)
                params = self._deep_merge(params, file_params)
            else:
                logger.warning("Step parameter file not found." if is_redaction_enabled() else f"Step parameter file not found: {full_path}")

        # 4. Resolve template variables ({{ site.X }})
        if not renames:
            return self._resolve_template_strings(params, site)
        # Two keys that give one renamed setting are refused as the merge refuses two keys that resolve to one name,
        # naming each key as its file wrote it.
        renamed = renamed_parameters(interface)
        settings: dict[Any, Any] = {}
        for key, name in self._top_level_parameter_keys(params, site).items():
            setting = renamed.get(name, name) if isinstance(name, str) else None
            if setting not in renamed.values():
                continue
            written = key if isinstance(key, str) and "{{" in key else authored.get(key, key)
            if setting in settings:
                raise ContentError(
                    f"More than one parameter source computes the parameter {setting} from '{written}'. Keep it in "
                    "one source, since keeping both would drop one."
                    if settings[setting] == written else
                    f"Parameter names '{settings[setting]}' and '{written}' both resolve to the same name. Rename "
                    "one, since keeping either would drop the other."
                )
            settings[setting] = written
        return carry_parameter_names(self._resolve_template_strings(params, site), interface)

    def resolve_parameters(
        self,
        step: DeploymentStep,
        site: Site,
        manifest: Manifest,
        step_outputs: dict[str, dict[str, Any]] | None = None,
        subscription_outputs: (
            dict[str, dict[str, dict[str, Any]]] | None
        ) = None,
    ) -> dict[str, Any]:
        """Resolve and filter parameters for one deployment step.

        Use this for a single step. `build_plan()` and `execute_plan()` cover a
        whole manifest. The step must belong to `manifest`, and each prior-step
        output reference must have supplied outputs. The Site is admitted
        against the selected content first, as planning admits it.

        Raises:
            ContentError: The selected content refuses the Site, or the Site
                or a file it merges holds more than 100,000 values, nests more
                than 100 levels deep, or holds a value that contains itself.
        """
        if step not in manifest.steps:
            raise ValueError(
                f"Step '{step.name}' is not part of manifest "
                f"'{manifest.name}'."
            )
        site = self.admitted_site(site)
        step_index = manifest.steps.index(step)
        prior_names = {
            prior.name for prior in manifest.steps[:step_index]
        }
        available_sources: dict[str, OperationIdentity] = {}
        outputs: dict[OperationIdentity, dict[str, Any]] = {}

        for name, values in (step_outputs or {}).items():
            if name not in prior_names:
                continue
            identity = OperationIdentity(target=site.name, step=name)
            available_sources[name] = identity
            outputs[identity] = values

        if subscription_outputs is not None:
            for name, values in subscription_outputs.get(
                site.subscription,
                {},
            ).items():
                if name not in prior_names:
                    continue
                identity = OperationIdentity(target=site.name, step=name)
                available_sources[name] = identity
                outputs[identity] = values

        _, template_path = self._deployment_template_paths(step.template)
        outcome = TemplateCompilationSession().acquire(template_path)
        if isinstance(outcome, CompilationFailure):
            raise ValueError(outcome.detail)
        template_unit = outcome.prepared_unit()
        details, _ = self._prepare_operation_details(
            step,
            site,
            manifest,
            available_sources,
            {},
            OperationIdentity(target=site.name, step=step.name),
            template_unit,
        )
        if (
            not isinstance(details, DeploymentOperation)
            or details.parameters is None
        ):
            raise TypeError(
                "Deployment parameter preparation did not produce a "
                "deployment operation."
            )
        parameters = resolve_plan_value(details.parameters, outputs)
        if not isinstance(parameters, dict):
            raise TypeError(
                "Prepared deployment parameters did not resolve to a mapping."
            )
        self._validate_prepared_parameter_names(
            template_unit,
            parameters.keys(),
        )
        return parameters

    def _evaluate_condition(
        self,
        condition: str | AnyCondition | None,
        site: Site,
    ) -> bool:
        """Evaluate a step condition against a site.

        Supports:
        - {{ site.labels.key == 'value' }}
        - {{ site.labels.key != 'value' }}
        - {{ site.properties.path == 'value' }}
        - {{ site.properties.path != 'value' }}
        - {{ site.properties.nested.path == 'value' }}
        - {{ site.properties.array[0].field == 'value' }}
        - {{ site.properties.path == true }}
        - {{ site.properties.path == false }}
        - {{ site.properties.path }} (truthy check)
        - any: [<expression>, ...] (passes when any expression passes)

        Truthy check returns True if:
        - Boolean: value is True
        - String: value is not empty and not in ('false', '0') (case-insensitive)
        - Number: value is not 0
        - List/Dict: value is not empty

        Args:
            condition: The condition expression (or None)
            site: The site to evaluate against

        Returns:
            True if condition passes (or is None/empty), False otherwise

        Raises:
            ContentError: The condition compares a property that has no text,
                as `refuse_without_text` refuses it. `any` stops at the first
                expression that passes, so one after it compares nothing.
        """
        if not condition:
            return True
        if isinstance(condition, AnyCondition):
            return any(
                self._evaluate_condition(expression, site)
                for expression in condition.expressions
            )

        condition = condition.strip()
        match = CONDITION_PATTERN.fullmatch(condition)
        if not match:
            logger.warning(f"Invalid condition syntax: {condition}")
            return True

        field_path = match.group(1)  # e.g., "labels.environment" or "properties.deployOptions.enableMonitoring"
        operator = match.group(2)  # "==" or "!=" or None (for truthy check)
        # Group 3 is quoted string value, group 4 is unquoted boolean
        expected_value = match.group(3) if match.group(3) is not None else match.group(4)

        # Resolve the raw value based on field path
        if field_path.startswith("labels."):
            raw_value = site.labels.get(field_path[7:], "")  # Remove "labels." prefix
        elif field_path.startswith("properties."):
            raw_value = self._resolve_property_path(site.properties, field_path[11:])  # Remove "properties." prefix
        else:
            logger.warning(f"Unknown condition field type: {field_path}")
            return True

        # Handle truthy check (no operator)
        if operator is None:
            # Truthy: True for bool True, non-empty strings, non-zero numbers
            if raw_value is None:
                return False
            if isinstance(raw_value, bool):
                return raw_value
            if isinstance(raw_value, str):
                return raw_value.lower() not in ("", "false", "0")
            if isinstance(raw_value, (int, float)):
                return raw_value != 0
            # For lists/dicts, truthy if non-empty
            return bool(raw_value)

        # A label compares as it is, and a property as text (booleans become "true"/"false")
        actual_value = raw_value
        if field_path.startswith("properties."):
            if raw_value is None:
                actual_value = ""
            elif isinstance(raw_value, bool):
                actual_value = "true" if raw_value else "false"
            else:
                refuse_without_text(site.name, field_path, raw_value, use="a condition compares as text")
                actual_value = str(raw_value)
        return (actual_value == expected_value) is (operator == "==")

    @staticmethod
    def _check_step_site_compatibility(step: ManifestStep, site: Site) -> str | None:
        """Check if a step should run for a given site based on scope compatibility.

        Args:
            step: The manifest step to check
            site: The site to check against

        Returns:
            Skip reason string if incompatible, None if compatible
        """
        # Kubectl steps run on any site with a cluster
        if isinstance(step, KubectlStep):
            return None

        # Wait steps gate on an external condition, not a deployment scope.
        # They run on any site (the condition's resourceId carries the full
        # ARM path).
        if isinstance(step, WaitStep):
            return None

        # Check scope/site level compatibility
        is_sub_level = site.is_subscription_level
        if step.scope == "subscription" and not is_sub_level:
            return "Runs at subscription scope. This Site has a resource group."
        if step.scope == "resourceGroup" and is_sub_level:
            return "Runs in a resource group. This Site has none."

        return None

    def _static_step_skip_reason(
        self,
        step: ManifestStep,
        site: Site,
    ) -> PlanSkipReason | None:
        """Return the shared static reason an operation does not apply.

        Raises:
            ContentError: As `_evaluate_condition` raises it. Validation
                reports it, so a validated step and Site raise none.
        """
        compatibility = self._check_step_site_compatibility(step, site)
        if compatibility is not None:
            return PlanSkipReason(
                code=SkipReasonCode.SCOPE_MISMATCH,
                detail=compatibility,
            )
        if not self._evaluate_condition(step.when, site):
            return PlanSkipReason(
                code=SkipReasonCode.CONDITION_FALSE,
                detail=(
                    "Condition not met: "
                    f"{format_when_condition(step.when)}"
                ),
            )
        return None

    def _any_subscription_step_would_execute(
        self,
        subscription_steps: list[DeploymentStep],
        rg_level_sites: list[Site],
    ) -> bool:
        """Check if any subscription-scoped step would execute for any RG-level site.

        Used during validation to determine if a subscription-level site is actually
        needed. If all subscription-scoped steps have `when` conditions that evaluate
        to False for all RG-level sites, no subscription-level site is required.

        Args:
            subscription_steps: List of subscription-scoped steps to check
            rg_level_sites: RG-level sites in the subscription

        Returns:
            True if at least one step would execute (needs subscription-level site)

        Raises:
            ContentError: As `_evaluate_condition` raises it, naming the step.
        """
        for step in subscription_steps:
            # No condition = always runs
            if not step.when:
                return True

            # Check if condition passes for any RG-level site
            for site in rg_level_sites:
                try:
                    if self._evaluate_condition(cast("str | AnyCondition", step.when), site):
                        return True
                except ContentError as error:
                    raise ContentError(f"{error} (step: {step.name})", diagnostic=error.diagnostic) from None

        return False

    @staticmethod
    def _reportable_deploy_error(
        error: Exception,
        site_name: str = "",
    ) -> str:
        if isinstance(error, CompositionError):
            return report_composition_error(error)
        if isinstance(error, ParameterSelectionError):
            return report_parameter_selection_error(error)
        if (
            isinstance(error, PlanValueResolutionError)
            and is_redaction_enabled()
        ):
            return error.public_message
        return scrub_site_for_output(str(error), site_name) or ""

    @staticmethod
    def _group_sites_by_subscription(
        sites: list[Site],
    ) -> dict[str, tuple[list[Site], list[Site]]]:
        """Group sites by subscription ID, separating subscription-level from RG-level.

        Args:
            sites: List of sites to group

        Returns:
            Dict mapping subscription_id to (subscription_sites, rg_sites) tuple
        """
        groups: dict[str, tuple[list[Site], list[Site]]] = {}

        for site in sites:
            sub_id = site.subscription
            if sub_id not in groups:
                groups[sub_id] = ([], [])

            sub_sites, rg_sites = groups[sub_id]
            if site.is_subscription_level:
                sub_sites.append(site)
            else:
                rg_sites.append(site)

        return groups

    def filter_sites(self, selector: dict[str, list[str]]) -> list[Site]:
        """Apply a parsed selector to the workspace's sites.

        Resolves `name=` keys via the trusted-file fast path (path-form,
        basename, or internal name) and falls back to a full-sweep
        attribute match for the remaining selector keys. Used by both
        `resolve_sites` (manifest deploy) and `cmd_sites` (CLI listing)
        so the two commands accept identical selector grammar.

        Args:
            selector: Parsed selector dict (from `parse_selector`).

        Returns:
            Matching Site instances. When the selector has a `name` key,
            results are sorted by `Site.name` and deduplicated so a name
            appearing in both the trusted-file and fallback sweeps is
            returned once. Other selectors return the underlying
            `load_all_sites()` order without an additional sort.
        """
        # When the operator explicitly names sites via `name=X` (or
        # repeated `name=X,name=Y`), route every name whose filename
        # exists in a trusted sites/ directory through load_site() so
        # load errors (broken inherits chain, invalid YAML) propagate
        # instead of being silently swallowed by load_all_sites() and
        # reported as "no sites matched". Names that have no trusted
        # filename match fall through to load_all_sites() so the
        # operator may also select by the site's internal `name:`
        # field, which is permitted to differ from the filename.
        if "name" in selector:
            requested_names = selector["name"]
            # The fast-path treats `_find_trusted_site_file` as the
            # name-key matcher. Re-checking via matches_selector
            # would fail when `name=` is a path-form or internal
            # name and `Site.name` defaults to the basename. Other
            # selector keys still apply.
            other_selector = {k: v for k, v in selector.items() if k != "name"}
            trusted_results: list[Site] = []
            untrusted_names: list[str] = []
            for n in requested_names:
                if self._find_trusted_site_file(n) is not None:
                    site = self.load_site(n)
                    if not other_selector or site.matches_selector(other_selector):
                        trusted_results.append(site)
                else:
                    untrusted_names.append(n)
            # Resolve untrusted names (and any other selector keys)
            # via the full sweep, scoped to the untrusted name set so
            # we do not double-count trusted sites.
            if untrusted_names:
                sweep_selector = {**selector, "name": untrusted_names}
                fallback = [
                    s for s in self.load_all_sites()
                    if s.matches_selector(sweep_selector)
                ]
                seen = {s.name for s in trusted_results}
                for s in fallback:
                    if s.name not in seen:
                        trusted_results.append(s)
                        seen.add(s.name)
            trusted_results.sort(key=lambda s: s.name)
            return trusted_results
        all_sites = self.load_all_sites()
        return [s for s in all_sites if s.matches_selector(selector)]

    def resolve_sites(self, manifest: Manifest, cli_selector: str | None = None) -> list[Site]:
        """Resolve sites from manifest, applying selectors.

        Priority:
        1. CLI --selector overrides everything
        2. Explicit sites list in manifest
        3. Manifest selector (`selector:`, or legacy `siteSelector:`)

        Raises:
            ValueError: When neither the manifest nor the CLI provides any
                site targeting. The manifest is "generic" (no `sites:` and
                no `selector:`) AND no `-l/--selector` was passed. The
                operator must add targeting to the manifest or supply it
                on the CLI.
            SiteLookupError: When the manifest lists explicit site names
                that do not resolve to any file in the workspace.
            FileNotFoundError: When a named Site's file inherits one that does
                not exist.

        Args:
            manifest: The manifest
            cli_selector: Optional selector from CLI

        Returns:
            List of matching sites
        """
        # Hard error when the manifest declares no targeting AND the operator
        # passed no -l/--selector. Today this would silently resolve to the
        # empty set and cause a confusing "nothing to deploy" exit. Surface
        # the missing-targeting case so the operator can add targeting to the
        # manifest or pass it on the CLI.
        if not cli_selector and not manifest.sites and not manifest.site_selector:
            raise NoTargetingError(
                f"Manifest '{manifest.name}' has no targeting. "
                f"Add `sites:` or `selector:` to the manifest, or pass `-l <key>=<value>` on the CLI."
            )

        # CLI selector requires loading all sites for filtering
        if cli_selector:
            selector = parse_selector(cli_selector)
            return self.filter_sites(selector)

        # Explicit sites list - load only the named sites (most common case)
        if manifest.sites:
            missing = []
            sites = []
            # A site is cached under several keys (basename, canonical path,
            # internal name), so two manifest entries naming the same site yield
            # the same object. Deploying it twice would race two deployments
            # onto one ARM deployment name and collapse both into one result
            # row, so keep the first occurrence and drop the rest.
            seen: set[int] = set()
            duplicates: list[str] = []
            for name in manifest.sites:
                try:
                    site = self._cached_site(name)
                except SiteLookupError:
                    missing.append(name)
                    continue
                if id(site) in seen:
                    duplicates.append(name)
                    continue
                seen.add(id(site))
                sites.append(private_site_copy(site))
            if missing:
                names = ", ".join(missing)
                raise self._site_lookup_error(
                    f"Site files not found for manifest '{manifest.name}': {names}. "
                    f"Create those Site YAML files under `sites/`, or fix the Site names listed in the manifest."
                )
            if duplicates:
                warn(
                    logger, "warning.manifest-site-repeated",
                    "A Manifest names the same Site more than once. Deploying it once."
                    if is_redaction_enabled() else
                    f"Manifest '{manifest.name}' names the same Site more than once "
                    f"({', '.join(duplicates)}). Deploying it once."
                )
            return sites

        # Site selector requires loading all sites for filtering
        if manifest.site_selector:
            all_sites = self.load_all_sites()
            selector = parse_selector(manifest.site_selector)
            return [s for s in all_sites if s.matches_selector(selector)]

        return []

    def explain_no_match(self, cli_selector: str | None) -> str:
        """Diagnose why a CLI selector matched no workspace sites.

        For each selector key, report what values the operator
        requested and what values are actually present in the
        workspace. Distinguishes a typo (`-l env=prdo`) from an
        empty workspace or a missing label.

        Returns a single-paragraph diagnostic suitable for the
        `cmd_deploy` error path, or a generic message when
        `cli_selector` is None.
        """
        if not cli_selector:
            return "No Sites matched the manifest's targeting."
        try:
            sel = parse_selector(cli_selector)
        except SelectorParseError as e:
            return f"CLI selector `-l {cli_selector}` is invalid: {e}"
        all_sites = self.load_all_sites()
        if not all_sites:
            if self.skipped_sites:
                names = ", ".join(name for name, _ in self.skipped_sites)
                return (
                    f"No Site could be loaded, so CLI selector "
                    f"`-l {cli_selector}` has nothing to match. "
                    f"{len(self.skipped_sites)} Site file(s) were rejected "
                    f"({names}). Fix those files rather than adding a new Site."
                )
            return (
                f"No Sites in workspace. CLI selector `-l {cli_selector}` "
                f"cannot match. Add a Site file under `sites/` or pass "
                f"`--extra-sites-dir` to point at one."
            )
        parts: list[str] = []
        for key, requested in sel.items():
            if key == "name":
                names_in_ws = sorted({s.name for s in all_sites})
                missing = [v for v in requested if v not in names_in_ws]
                if missing:
                    parts.append(
                        f"`name={','.join(missing)}` not found. Workspace "
                        f"Site names: {', '.join(names_in_ws)}."
                    )
                else:
                    # Names matched. Another selector key must have filtered
                    # them out. Surface the matched names so the operator does
                    # not get a generic "no match".
                    matched = ",".join(requested)
                    parts.append(
                        f"`name={matched}` matched a workspace Site but "
                        f"another selector key filtered it out."
                    )
            else:
                values_in_ws = sorted(
                    {str(s.labels[key]) for s in all_sites if key in s.labels}
                )
                requested_str = ",".join(requested)
                if not values_in_ws:
                    parts.append(
                        f"`{key}={requested_str}` requested but no Site "
                        f"declares the `{key}` label."
                    )
                else:
                    # Quoted, so a value that differs only by surrounding
                    # whitespace does not read as identical to the one asked
                    # for.
                    shown = ", ".join(repr(value) for value in values_in_ws)
                    parts.append(
                        f"`{key}={requested_str}` requested. Workspace "
                        f"`{key}` values: {shown}."
                    )
        if not parts:
            return f"CLI selector `-l {cli_selector}` matched no Sites."
        return (
            f"CLI selector `-l {cli_selector}` matched no Sites. " + " ".join(parts)
        )

    def _admit(self, site: Site) -> Admission:
        """Admit one Site against the selected content.

        Admission reads a private copy of the Site, taken before anything is
        read, in which each mapping sits at one path, so a caller that
        changes the Site it passed in, even while this runs, changes nothing
        it returns, and each return is the caller's own. The copy keeps the
        names the Site's files wrote. A Site that validation, planning and
        inputs each admit logs each renamed setting once, even when callers
        on several threads admit it together. A Site too large to copy is
        refused with its diagnostic.
        """
        interface = self.content_interface()
        try:
            admission = admit_site(site, interface, interface.feature_names)
        except ContentError as error:
            return Admission(None, (error.diagnostic,))
        # The name of the copy that admission read, whether or not it admits the Site.
        name = admission.copy.name if admission.copy is not None else None
        for message in admission.renamed:
            with self._admission_lock:
                if (name, message) in self._warned_site_renames:
                    continue
                self._warned_site_renames.add((name, message))
            warn(
                logger, SITE_PATH_RENAMED,
                "A Site uses a setting name that the selected content renamed. The old name still works, and "
                "content from before the rename reads only it. Once every pipeline that reads the Site uses content "
                "with the new name, and Site Ops v1.0.0b8 or later when local output names a feature, use the new "
                "name, and run `siteops validate` locally without redaction to see the file and any feature to add."
                if is_redaction_enabled() else message,
                site=name,
            )
        return admission

    def admitted_site(self, site: Site) -> Site:
        """Return a Site as validation admits it, a private copy that keeps the names its files wrote.

        `carried_site` gives the Site with each renamed parameter under its new
        name, as templates receive it.

        Raises:
            ContentError: The selected content refuses the Site, or the Site
                or a file it merges holds more than 100,000 values, counting
                each use of a YAML alias, nests more than 100 levels deep, or
                holds a value that contains itself. The error carries the
                first diagnostic.
        """
        admission = self._admit(site)
        if admission.site is None:
            first = admission.diagnostics[0]
            raise ContentError(first.private_detail, diagnostic=first)
        return admission.site

    def carried_site(self, site: Site) -> Site:
        """Return a Site as validation admits it, with each renamed parameter under its new name only.

        This is the Site that templates receive and that `inputs` saves.

        Raises:
            ContentError: As `admitted_site` raises it.
        """
        return carried_site(self.admitted_site(site), self.content_interface())

    def declare_needed_features(self, site: Site) -> Site:
        """Add the features that a Site written from typed answers needs for the settings it sets.

        The Site is read as one document of its own values, as a saved file
        is read. A feature is added only when content without it would treat
        one of those settings differently, which includes a renamed parameter
        that the Site carries under its new name. Validation still reports
        every other problem.
        """
        interface = self.content_interface()
        written = private_site_copy(site)
        needed = admit_site(replace(written, _layers=()), interface, interface.feature_names).needed
        if not needed:
            return site
        return replace(written, required_features=(*written.required_features, *needed))

    def site_to_save(self, site: Site) -> Site:
        """Return the Site that `inputs` previews and saves for typed answers.

        The Site is admitted, carries each renamed parameter under its new
        name and lists the features its written names need. It is then
        admitted again as the file it becomes. A renamed parameter keeps its
        released meaning for any value, while its new name takes the listed
        type, so an answer that is valid under the old name can be refused
        here.

        Raises:
            ContentError: The selected content refuses the Site, or would
                refuse it as written. The error carries the first diagnostic.
        """
        interface = self.content_interface()
        saved = self.declare_needed_features(self.carried_site(site))
        diagnostics = admit_site(replace(saved, _layers=()), interface, interface.feature_names).diagnostics
        if diagnostics:
            first = diagnostics[0]
            raise ContentError(
                "The Site written with each renamed setting under its new name would be refused. "
                + first.private_detail,
                diagnostic=first,
            )
        return saved

    def validate(
        self,
        manifest_path: Path,
        selector: str | None = None,
        *,
        manifest: Manifest | None = None,
        sites: list[Site] | None = None,
    ) -> ValidationResult:
        """Validate structure and collect independent typed content issues.

        Checks:
        - Manifest parses correctly
        - Sites exist and match criteria
        - Manifest parameter sources expand to valid workspace files
        - Parameter composition contracts, identities, references, and requirements are valid
        - Governed collections and composition metadata stay at manifest level
        - Template files exist
        - Parameter files exist and are valid YAML (manifest and step level)
        - Authored kubectl paths stay in the workspace
        - Trusted local URLs use HTTPS and acquired remote URLs are rejected
        - Applicable site-resolved kubectl files exist
        - Conditions have valid syntax
        - Required site fields are present
        - Step output references point to valid prior steps (accounting for auto-filtering)

        Args:
            manifest_path: Path to manifest file
            selector: Optional site selector
            manifest: Already loaded manifest to validate without reloading.
            sites: Already resolved targets to validate without reselection.

        Returns:
            A typed result, including every independent content issue.
        """
        return self._validate_and_admit(manifest_path, selector, manifest=manifest, sites=sites)[0]

    def _validate_and_admit(
        self,
        manifest_path: Path,
        selector: str | None = None,
        *,
        manifest: Manifest | None = None,
        sites: list[Site] | None = None,
    ) -> tuple[ValidationResult, list[Site]]:
        """Validate as `validate` does, and also return the copy of each Site that admission read.

        When the result has no diagnostics, every selected Site is among them
        and admitted, so a plan can read the Sites that validation read.
        """
        errors = DiagnosticCollector()

        try:
            self._validate_materialized_package()
            manifest_path = self._require_manifest_path(manifest_path)
            if manifest is None:
                manifest = self.load_manifest(manifest_path)
            else:
                self._require_bound_manifest_model(
                    manifest,
                    manifest_path,
                )
                self._admit_manifest(manifest)
        except (ValueError, OSError, yaml.YAMLError) as e:
            return ValidationResult(
                errors.error(e, subject="manifest", source=manifest_path).diagnostics,
                target_resolution="incomplete", source_path=manifest_path,
            ), []

        resolve_targets = sites is None
        try:
            if resolve_targets:
                sites = self.resolve_sites(manifest, selector)
            selector_parse_failed = False
        except NoTargetingError:
            # Generic library or partial manifest. Skip site-dependent
            # checks since they require a concrete site. `cmd_deploy`
            # surfaces the same condition as a hard error.
            sites = []
            selector_parse_failed = False
        except SelectorParseError as e:
            # CLI selector failed to parse. Append the parse error
            # (operator sees it alongside other manifest issues in one
            # diagnostic pass) but suppress the no-match diagnostic
            # below since the parse error is the higher-signal cause.
            errors = errors.error(e, subject="targeting")
            sites = []
            selector_parse_failed = True
        except ValueError as e:
            # Site-resolution failure (cycle, overlay-rename, missing
            # field, etc.). Append and continue so other manifest
            # issues still surface in this pass.
            errors = errors.error(e, subject="site")
            sites = []
            selector_parse_failed = False
        except OSError as e:
            # A selected site could not be read. A lookup that could not find a name carries each file that
            # could not be read, which may declare it.
            errors = errors.extend(getattr(e, "causes", ())).error(e, subject="site")
            sites = []
            selector_parse_failed = False
        if (
            resolve_targets
            and (selector or (not manifest.sites and manifest.site_selector))
            and self.skipped_sites
        ):
            errors = errors.extend(failure.diagnostic for failure in self.skipped_sites)
            errors = errors.add(
                "The selected target set is incomplete. "
                "Fix Sites that could not be loaded or narrow the selector.",
                code="plan.target-set-incomplete", subject="targeting",
            )
        assert sites is not None
        if not sites and (manifest.sites or manifest.site_selector or selector) and not self.skipped_sites:
            if selector and not selector_parse_failed:
                # Rich diagnostic when CLI selector knocked everything
                # out and the selector itself parsed cleanly.
                errors = errors.add(
                    "CLI selector matched no Sites."
                    if is_redaction_enabled()
                    else self.explain_no_match(selector),
                    code="plan.targeting.empty", subject="targeting",
                )
            elif not selector:
                errors = errors.add(
                    "No Sites matched the specified criteria", code="plan.targeting.empty", subject="targeting",
                )

        admitted_sites = []
        for site in sites:
            admission = self._admit(site)
            errors = errors.extend(admission.diagnostics)
            # Like a Site that fails to load, a Site that admission could not copy, past the Site value limits or
            # holding a type that no Site file holds, is left out of the checks that read it. The checks read any
            # other Site as the copy that admission read, refused or not.
            if admission.copy is not None:
                admitted_sites.append(admission.copy)
        sites = admitted_sites

        interface = self.content_interface()
        renames = bool(renamed_parameters(interface))
        # A parameter file refused for a rename warns for none, even where another Site's names passed, so the
        # warnings wait until every file is checked.
        refused: set[str] = set()
        held: list[tuple[Path, str, str, str, str | None]] = []

        def refuse(found: tuple[ContentDiagnostic, ...], path: Path) -> bool:
            nonlocal errors
            if found and str(path) not in refused:
                refused.add(str(path))
                errors = errors.extend(found[:1])
            return bool(found)

        def check_renamed(params: Any, reference: str, path: Path, site: Site | None = None) -> None:
            """Refuse a parameter file whose names give both names of a renamed parameter, and hold its warnings."""
            if not renames or not isinstance(params, dict):
                return
            if refuse(renamed_parameter_conflicts(params, interface, reference, path), path):
                return
            names = self._top_level_parameter_keys(params, site)
            if site is not None and refuse(
                renamed_parameter_conflicts(names.values(), interface, reference, path, site.name), path,
            ):
                return
            held.extend(self._renamed_names(names, path, reference, site))

        # A contract that governs a renamed parameter refuses the Manifest once, with or without Sites.
        refused_renames: set[str] = set()
        if renames and manifest.parameter_compositions:
            try:
                conflicts = self._composition_rename_conflicts(self._read_composition_contract(manifest))
            except (ArtifactError, OSError, ValueError, yaml.YAMLError):  # each Site's tier reports it
                conflicts = ()
            if conflicts:
                errors = errors.error(_composition_rename_error(conflicts), subject="composition",
                                      fallback_code="composition.invalid")
                refused_renames = {old for _, _, old, _ in conflicts}

        # Validate manifest-level parameter files
        if sites:
            for site in sites:
                source_error = False
                for source in manifest.parameters:
                    try:
                        expanded = self._expand_manifest_parameter_source(
                            source,
                            manifest,
                            site,
                        )
                    except ParameterSelectionError as e:
                        errors = errors.error(e, subject="parameters", fallback_code="parameter-selection.invalid")
                        source_error = True
                        continue
                    for resolved, _ in expanded:
                        try:
                            full_path = self._content_file(
                                resolved,
                                label="Manifest parameter file",
                            )
                        except ArtifactError as e:
                            errors = errors.error(e, subject="parameters")
                            source_error = True
                            continue
                        if not full_path.is_file():
                            errors = errors.add(
                                "Manifest parameter file not found: "
                                f"{resolved}", code="content.file-missing", subject="parameters",
                            )
                            source_error = True
                            continue
                        try:
                            params = self.load_parameters(full_path)
                        except (ValueError, OSError, yaml.YAMLError) as e:
                            errors = errors.error(
                                e, source=full_path, subject="parameters", detail=(
                                f"Invalid manifest parameter file "
                                f"{resolved}: {e}"
                                ),
                            )
                            source_error = True
                            continue
                        malformed = _parameter_data_problem(params, references=True)
                        if malformed is not None:
                            errors = errors.add(
                                f"Invalid manifest parameter file {resolved}: {malformed}", subject="parameters",
                            )
                            source_error = True
                if source_error or refused_renames:
                    continue
                try:
                    self._resolve_manifest_parameters(manifest, site)
                    if renames:
                        held.extend(self._manifest_parameter_tier(manifest, site).renamed)
                except CompositionError as e:
                    errors = errors.error(e, subject="composition", fallback_code="composition.invalid")
                except ParameterSelectionError as e:
                    errors = errors.error(e, subject="parameters", fallback_code="parameter-selection.invalid")
                except ContentError as e:
                    if e.diagnostic.code != "content.site-path-conflict" or e.diagnostic.source_path is None:
                        errors = errors.error(e, subject="parameters")
                    else:
                        refuse((e.diagnostic,), e.diagnostic.source_path)
                except (
                    ValueError,
                    yaml.YAMLError,
                    OSError,
                ) as e:
                    errors = errors.error(e, subject="parameters")
        else:
            for source in manifest.parameters:
                raw_path = source if isinstance(source, str) else source.path
                if "{{" in raw_path or (
                    isinstance(source, ParameterSource)
                    and source.for_each is not None
                ):
                    continue
                try:
                    full_path = self._content_file(
                        raw_path,
                        label="Manifest parameter file",
                    )
                except ArtifactError as e:
                    errors = errors.error(e, subject="parameters")
                    continue
                if not full_path.exists():
                    errors = errors.add(
                        f"Manifest parameter file not found: {raw_path}",
                        code="content.file-missing", subject="parameters",
                    )
                else:
                    try:
                        params = self.load_parameters(full_path)
                    except (ValueError, OSError, yaml.YAMLError) as e:
                        errors = errors.error(
                            e, source=full_path, subject="parameters",
                            detail=f"Invalid manifest parameter file {raw_path}: {e}",
                        )
                        continue
                    malformed = _parameter_data_problem(params, references=True)
                    if malformed is not None:
                        errors = errors.add(
                            f"Invalid manifest parameter file {raw_path}: {malformed}", subject="parameters",
                        )
                    else:
                        check_renamed(params, raw_path, full_path)

        # Build step name lookup for output reference validation
        all_step_names = {step.name for step in manifest.steps}

        # Check for duplicate step names
        seen_names: set[str] = set()
        for step in manifest.steps:
            if step.name in seen_names:
                errors = errors.add(f"Duplicate step name: '{step.name}'")
            seen_names.add(step.name)

        for step_index, step in enumerate(manifest.steps):
            # Steps that execute before this one (valid sources for output references)
            prior_step_names = {s.name for s in manifest.steps[:step_index]}

            if isinstance(step, KubectlStep):
                for declared_path in step.files:
                    authored_error = self._kubectl_file_security_error(
                        declared_path,
                        self.workspace,
                    )
                    if authored_error is not None:
                        errors = errors.extend((replace(
                            authored_error, private_detail=f"{authored_error.private_detail} (step: {step.name})",
                        ),))
                        continue
                    if "{{" not in declared_path:
                        error = self._kubectl_file_validation_error(
                            declared_path,
                            self.workspace,
                        )
                        if error is not None:
                            errors = errors.extend((replace(
                                error, private_detail=f"{error.private_detail} (step: {step.name})",
                            ),))
                        continue

                    for site in sites:
                        try:
                            if self._static_step_skip_reason(step, site) is not None:
                                continue
                        except ContentError:  # the condition check below reports it
                            continue
                        try:
                            resolved_path = self._resolve_template_strings(
                                declared_path,
                                site,
                            )
                        except ContentError as e:
                            errors = errors.error(e, detail=f"{e} (step: {step.name})")
                            continue
                        if not isinstance(resolved_path, str):
                            errors = errors.add(
                                f"Kubectl file path '{declared_path}' "
                                "resolved to a non-string value for Site "
                                f"'{site.name}' (step: {step.name})",
                                code="content.invalid-type", subject="manifest",
                            )
                            continue
                        if UNRESOLVED_SITE_TEMPLATE_PATTERN.search(
                            resolved_path
                        ):
                            errors = errors.add(
                                f"Kubectl file path '{declared_path}' did "
                                f"not resolve for Site '{site.name}' "
                                f"(step: {step.name})"
                            )
                            continue
                        if "{{" in resolved_path:
                            continue
                        error = self._kubectl_file_validation_error(
                            resolved_path,
                            self.workspace,
                        )
                        if error is not None:
                            errors = errors.extend((replace(
                                error, private_detail=f"{error.private_detail} (step: {step.name}, site: {site.name})",
                            ),))
            elif isinstance(step, WaitStep):
                # Validate that step-output references in the condition point
                # only to prior steps. A wait produces no outputs, so a self or
                # later reference can never resolve.
                condition = step.condition
                condition_strings: list[str] = []
                if condition.type == "arm-tag":
                    condition_strings = [
                        condition.resource_id,
                        condition.tag_key,
                        condition.expected_value,
                    ]
                for condition_string in condition_strings:
                    for match in STEP_OUTPUT_PATTERN.finditer(condition_string):
                        ref_step = match.group(1)
                        if ref_step not in all_step_names:
                            errors = errors.add(
                                f"Step '{step.name}' wait condition references unknown step '{ref_step}'"
                            )
                        elif ref_step not in prior_step_names:
                            errors = errors.add(
                                f"Step '{step.name}' wait condition references step '{ref_step}' "
                                f"which does not execute before it"
                            )
            else:
                try:
                    template_path, _ = self._deployment_template_paths(
                        step.template
                    )
                except ArtifactError as e:
                    errors = errors.error(e, detail=f"{e} (step: {step.name})", subject="template")
                    continue

                if not template_path.exists():
                    errors = errors.add(
                        f"Template not found: {step.template}", code="content.file-missing", subject="template",
                    )
                    continue

                for param_path in step.parameters:
                    if "{{" in param_path:
                        # Dynamic path: validate resolved path for each site
                        for site in sites:
                            try:
                                resolved = manifest.resolve_parameter_path(param_path, site)
                                self._require_selected_parameter_file(
                                    param_path, resolved, site, self.workspace, "Step"
                                )
                            except ParameterSelectionError as e:
                                errors = errors.error(
                                    e, detail=f"{e} (step: {step.name})", subject="parameters",
                                    fallback_code="parameter-selection.invalid",
                                )
                                continue
                            try:
                                params = self.load_parameters(
                                    self._content_file(
                                        resolved,
                                        label="Step parameter file",
                                    )
                                )
                                malformed = _parameter_data_problem(params, references=True)
                                if malformed is not None:
                                    errors = errors.add(
                                        f"Invalid parameter file {resolved}: {malformed}", subject="parameters",
                                    )
                                    continue
                                check_renamed(
                                    params, resolved, self._content_file(resolved, label="Step parameter file"), site,
                                )
                                errors = errors.extend(
                                    self._validate_output_references(
                                        params,
                                        step.name,
                                        prior_step_names,
                                        all_step_names,
                                        resolved,
                                        None,
                                    )
                                )
                            except (ValueError, OSError, yaml.YAMLError) as e:
                                errors = errors.error(
                                    e, subject="parameters",
                                    detail=f"Invalid parameter file {resolved}: {e}",
                                )
                        continue

                    try:
                        full_path = self._content_file(
                            param_path,
                            label="Step parameter file",
                        )
                    except ArtifactError as e:
                        errors = errors.error(e, detail=f"{e} (step: {step.name})", subject="parameters")
                        continue
                    if not full_path.exists():
                        errors = errors.add(
                            f"Parameter file not found: {param_path} (step: {step.name})",
                            code="content.file-missing", subject="parameters",
                        )
                    else:
                        try:
                            params = self.load_parameters(full_path)
                            malformed = _parameter_data_problem(params, references=True)
                            if malformed is not None:
                                errors = errors.add(
                                    f"Invalid parameter file {param_path}: {malformed}", subject="parameters",
                                )
                                continue
                            # With Sites, each Site reads the file's names as the merge does, so a member an absent
                            # optional label leaves out neither warns nor claims a warning first.
                            for site in sites:
                                check_renamed(params, param_path, full_path, site)
                            if not sites:
                                check_renamed(params, param_path, full_path)

                            # Validate step output references with auto-filter awareness
                            errors = errors.extend(
                                self._validate_output_references(
                                    params,
                                    step.name,
                                    prior_step_names,
                                    all_step_names,
                                    param_path,
                                    None,
                                )
                            )
                        except (ValueError, OSError, yaml.YAMLError) as e:
                            errors = errors.error(
                                e, source=full_path, subject="parameters",
                                detail=f"Invalid parameter file {param_path}: {e}",
                            )

        if not manifest.steps:
            errors = errors.add(
                "Manifest has no steps defined", code="content.required-value-empty", subject="manifest",
            )

        for step in manifest.steps:
            if not step.when:
                continue
            if isinstance(step.when, str) and not CONDITION_PATTERN.fullmatch(step.when.strip()):
                errors = errors.add(
                    f"Invalid 'when' condition in step '{step.name}': "
                    f"{step.when}", code="content.condition-invalid", subject="manifest",
                )
                continue
            for site in sites:
                try:
                    self._static_step_skip_reason(step, site)
                except ContentError as e:
                    errors = errors.error(e, detail=f"{e} (step: {step.name})")

        for step in manifest.steps:
            if isinstance(step, DeploymentStep) and step.scope == "resourceGroup":
                for site in sites:
                    # Subscription-level sites are exempt - they intentionally skip RG-scoped steps
                    if site.is_subscription_level:
                        continue
                    if not site.resource_group:
                        errors = errors.add(
                            f"Site '{site.name}' missing 'resourceGroup' required by step '{step.name}'",
                            code="content.required-field-missing", subject="site",
                        )

        # Validate subscription-scoped steps
        subscription_steps = [
            step for step in manifest.steps if isinstance(step, DeploymentStep) and step.scope == "subscription"
        ]

        if subscription_steps and sites:
            # Group sites by subscription to check for subscription-level sites
            site_groups = self._group_sites_by_subscription(sites)

            # Check that each subscription has exactly one subscription-level site
            for sub_id, (sub_level_sites, rg_level_sites) in site_groups.items():
                if not sub_level_sites and rg_level_sites:
                    # RG-level sites exist but no subscription-level site.
                    # Check if any subscription-scoped step would actually execute
                    # based on its `when` condition evaluated against RG-level sites.
                    try:
                        needs_subscription_site = self._any_subscription_step_would_execute(
                            subscription_steps, rg_level_sites
                        )
                    except ContentError as e:
                        errors = errors.error(e)
                        continue

                    if needs_subscription_site:
                        site_names = ", ".join(s.name for s in rg_level_sites[:3])
                        if len(rg_level_sites) > 3:
                            site_names += f"... and {len(rg_level_sites) - 3} more"
                        errors = errors.add(
                            f"Subscription '{_reportable_subscription(sub_id)}' has RG-level Sites ({site_names}) "
                            f"but no subscription-level Site for subscription-scoped steps"
                        )
                elif len(sub_level_sites) > 1:
                    # Multiple subscription-level sites for same subscription
                    site_names = ", ".join(s.name for s in sub_level_sites)
                    errors = errors.add(
                        f"Subscription '{_reportable_subscription(sub_id)}' has multiple subscription-level Sites: {site_names}. "
                        f"Only one subscription-level Site per subscription is allowed."
                    )

        self._warn_renamed_parameters(
            found for found in held if str(found[0]) not in refused and found[2] not in refused_renames
        )

        requested = bool(manifest.sites or manifest.site_selector or selector or not resolve_targets)
        incomplete = resolve_targets and bool(self.skipped_sites) and bool(
            selector or (not manifest.sites and manifest.site_selector)
        )
        resolution = "complete" if sites and not incomplete else "incomplete"
        return ValidationResult(
            errors.diagnostics, resolution if requested else "not-requested",
            manifest.name, manifest_path,
        ), sites

    def _composition_source_origins(
        self,
        manifest: Manifest,
        site: Site,
    ) -> dict[Path, str]:
        """Map selected composition files to what chose them."""
        try:
            loaded_site, provenance = self.load_site_with_provenance(site.name)
            # Compared as admission compares values, so a changed type, set kind or mapping order counts too.
            runtime_override = value_digest((loaded_site.properties, loaded_site.parameters, loaded_site.labels)) != (
                value_digest((site.properties, site.parameters, site.labels))
            )
        except (FileNotFoundError, ValueError):
            provenance = {}
            runtime_override = True

        result: dict[Path, str] = {}
        for source in manifest.parameters:
            if not isinstance(source, ParameterSource) or not source.collections:
                continue
            if source.for_each is None:
                origin = (
                    self._origin_label(source.declared_in)
                    if source.declared_in is not None
                    else "manifest"
                )
            else:
                match = SITE_PROPERTIES_PATTERN.fullmatch(
                    source.for_each
                )
                property_path = match.group(1) if match else ""
                origin = (
                    "<runtime site state>"
                    if runtime_override
                    else provenance.get(
                        f"properties.{property_path}",
                        "<site default>",
                    )
                )
            for resolved, _ in self._expand_manifest_parameter_source(
                source,
                manifest,
                site,
            ):
                result[Path(resolved)] = origin
        return result

    @staticmethod
    def _reportable_composition_origin(origin: str) -> str:
        """Hide machine-specific roots from plan provenance."""
        path = Path(origin)
        if path.is_absolute():
            return f"<extra-sites>/{path.name}"
        return origin

    def _validate_output_references(
        self,
        value: Any,
        current_step: str,
        prior_steps: set,
        all_steps: set,
        source_file: Path,
        template_params: frozenset | None = None,
        _current_key: str | None = None,
    ) -> tuple[ContentDiagnostic, ...]:
        """Validate step output references in parameter values.

        Finds all {{ steps.<name>.outputs.<path> }} patterns and validates that:
        1. The referenced step exists in the manifest
        2. The referenced step executes before the current step
        3. Self-references are only flagged if the template accepts that parameter
           (otherwise auto-filtering will remove it)

        Args:
            value: Parameter value to check (recursively handles dict/list/str)
            current_step: Name of the step using these parameters
            prior_steps: Set of step names that execute before current_step
            all_steps: Set of all step names in the manifest
            source_file: Parameter file path for error messages
            template_params: Set of parameter names the template accepts.
                            If None, self-references are always flagged (conservative).
            _current_key: Internal - tracks the top-level parameter key during recursion

        Returns:
            List of validation error messages
        """
        errors = DiagnosticCollector()

        if isinstance(value, dict):
            for key, val in value.items():
                # Track top-level key for self-reference validation
                top_level_key = _current_key if _current_key is not None else key
                errors = errors.extend(
                    self._validate_output_references(
                        val,
                        current_step,
                        prior_steps,
                        all_steps,
                        source_file,
                        template_params,
                        top_level_key,
                    )
                )
        elif isinstance(value, list):
            for item in value:
                errors = errors.extend(
                    self._validate_output_references(
                        item,
                        current_step,
                        prior_steps,
                        all_steps,
                        source_file,
                        template_params,
                        _current_key,
                    )
                )
        elif isinstance(value, str):
            for match in STEP_OUTPUT_PATTERN.finditer(value):
                ref_step = match.group(1)

                if ref_step not in all_steps:
                    errors = errors.add(f"Step '{current_step}' references unknown step '{ref_step}' in {source_file}")
                elif ref_step == current_step:
                    # Structural validation has no template schema.
                    # Executable planning checks self-references after
                    # compiled-schema filtering.
                    if (
                        template_params is not None
                        and _current_key is not None
                        and _current_key in template_params
                    ):
                        # Template accepts this parameter - genuine circular dependency
                        errors = errors.add(
                            f"Step '{current_step}' cannot reference its own outputs "
                            f"for parameter '{_current_key}' in {source_file}"
                        )
                    # else: auto-filtering will remove this parameter, so no error
                elif ref_step not in prior_steps:
                    errors = errors.add(
                        f"Step '{current_step}' references step '{ref_step}' which runs later in {source_file}"
                    )

        return errors.diagnostics

    @staticmethod
    def _plan_resource_identity(
        contract: CompositionContract,
        collection: str,
        identity: tuple[str, ...],
    ) -> ResourceIdentity:
        spec = contract.collections[collection]
        return ResourceIdentity(
            collection=collection,
            components=tuple(
                (field.path, value)
                for field, value in zip(
                    spec.identity,
                    identity,
                    strict=True,
                )
            ),
        )

    def _build_plan_composition(
        self,
        manifest: Manifest,
        site: Site,
        composition: CompositionResult,
        contract: CompositionContract,
    ) -> PlanComposition:
        source_origins = self._composition_source_origins(manifest, site)
        sources = tuple(
            CompositionSource(
                path=source.path,
                selected_by=self._reportable_composition_origin(
                    source_origins.get(source.path, "<unknown>")
                ),
            )
            for source in composition.sources
        )

        resources: list[CompositionResource] = []
        for collection in contract.collections:
            resources.extend(
                CompositionResource(
                    identity=self._plan_resource_identity(
                        contract,
                        collection,
                        entry.identity,
                    ),
                    disposition=ResourceDisposition.APPLY,
                    source=entry.source,
                )
                for entry in composition.entries[collection]
            )
            resources.extend(
                CompositionResource(
                    identity=self._plan_resource_identity(
                        contract,
                        collection,
                        entry.identity,
                    ),
                    disposition=ResourceDisposition.EXTERNAL,
                    source=entry.source,
                    reason=entry.reason,
                )
                for entry in composition.external[collection]
            )

        references = tuple(
            CompositionReference(
                rule_id=reference.rule_id,
                source=self._plan_resource_identity(
                    contract,
                    reference.source_collection,
                    reference.source_identity,
                ),
                source_bindings=reference.source_bindings,
                target=(
                    self._plan_resource_identity(
                        contract,
                        reference.target_collection,
                        reference.target_identity,
                    )
                    if reference.target_collection is not None
                    and reference.target_identity is not None
                    else None
                ),
                target_member_name=reference.target_member_name,
                target_member_identity=reference.target_member_identity,
                external=reference.external,
                unverified_reason=reference.unverified_reason,
            )
            for reference in composition.references
        )
        requirements = tuple(
            CompositionRequirement(
                identity=self._plan_resource_identity(
                    contract,
                    requirement.collection,
                    requirement.identity,
                ),
                source=requirement.source,
            )
            for requirement in composition.requirements
        )
        return PlanComposition(
            sources=sources,
            resources=tuple(resources),
            references=references,
            requirements=requirements,
        )

    def _build_plan_step(
        self,
        step: ManifestStep,
        sequence: int,
    ) -> PlanStep:
        condition = format_when_condition(step.when) if step.when else None
        if isinstance(step, KubectlStep):
            kind = OperationKind.KUBECTL
            scope = OperationScope.TARGET
            details = KubectlOperation(
                input_status=InputStatus.DESCRIBED,
                operation=step.operation,
                cluster_name=LiteralValue(step.arc.name),
                cluster_resource_group=LiteralValue(
                    step.arc.resource_group
                ),
                files=tuple(LiteralValue(path) for path in step.files),
            )
        elif isinstance(step, WaitStep):
            kind = OperationKind.WAIT
            scope = OperationScope.TARGET
            details = ArmTagWaitOperation(
                input_status=InputStatus.DESCRIBED,
                resource_id=LiteralValue(step.condition.resource_id),
                tag_key=LiteralValue(step.condition.tag_key),
                expected_value=LiteralValue(
                    step.condition.expected_value
                ),
                failure_pattern=(
                    LiteralValue(step.condition.failure_pattern)
                    if step.condition.failure_pattern is not None
                    else None
                ),
                timeout_minutes=step.timeout_minutes,
                poll_interval_seconds=step.poll_interval_seconds,
            )
        else:
            kind = OperationKind.DEPLOYMENT
            scope = OperationScope(step.scope)
            effective_template = None
            template = Path(step.template)
            if self._materialized_package is not None:
                bound = self._materialized_package.bind_template(
                    step.template
                )
                template = Path(bound.source_relative_path)
                if bound.artifact_relative_path != bound.source_relative_path:
                    effective_template = Path(
                        bound.artifact_relative_path
                    )
            details = DeploymentOperation(
                template=template,
                input_status=InputStatus.DESCRIBED,
                effective_template=effective_template,
                warnings_output=step.reports_warnings,
            )
        return PlanStep(
            name=step.name,
            sequence=sequence,
            kind=kind,
            scope=scope,
            details=details,
            condition=condition,
        )

    @staticmethod
    def _plan_reference_sources(
        site: Site,
        prior_steps: list[ManifestStep],
        operations: dict[OperationIdentity, PreparedOperation],
        subscription_targets: dict[str, str],
    ) -> tuple[
        dict[str, OperationIdentity],
        dict[str, OperationIdentity],
    ]:
        available: dict[str, OperationIdentity] = {}
        unavailable: dict[str, OperationIdentity] = {}
        for step in prior_steps:
            if not isinstance(step, DeploymentStep):
                continue
            if step.scope == "subscription":
                target_name = (
                    site.name
                    if site.is_subscription_level
                    else subscription_targets.get(site.subscription)
                )
            elif site.is_subscription_level:
                target_name = None
            else:
                target_name = site.name
            if target_name is None:
                continue
            identity = OperationIdentity(
                target=target_name,
                step=step.name,
            )
            operation = operations.get(identity)
            if (
                operation is not None
                and operation.disposition is PlanDisposition.EXECUTE
                and isinstance(
                    operation.details,
                    DeploymentOperation,
                )
                and operation.details.input_status is InputStatus.PREPARED
            ):
                available[step.name] = identity
            elif operation is not None:
                unavailable[step.name] = identity
        return available, unavailable

    def _prepare_operation_details(
        self,
        step: ManifestStep,
        site: Site,
        manifest: Manifest,
        available_sources: dict[str, OperationIdentity],
        unavailable_sources: dict[str, OperationIdentity],
        current_source: OperationIdentity,
        template_unit: PreparedTemplateUnit | None = None,
    ) -> tuple[
        DeploymentOperation | KubectlOperation | ArmTagWaitOperation,
        tuple[DataReference, ...],
    ]:
        if isinstance(step, DeploymentStep):
            if template_unit is None:
                raise ValueError(
                    f"Deployment step '{step.name}' has no prepared template "
                    "unit."
                )
            params = self._merge_known_parameters(step, site, manifest)
            template_path, effective_template = (
                self._deployment_template_paths(step.template)
            )
            accepted_parameters = template_unit.parameter_names
            filtered: dict[Any, Any] = {}
            unused: list[Any] = []
            for key, value in params.items():
                if (
                    isinstance(key, str)
                    and _carries_template(key)
                ) or key in accepted_parameters:
                    filtered[key] = value
                else:
                    unused.append(key)
            if unused:
                logger.debug(
                    scrub_for_output(
                        f"Step '{step.name}': Filtered out parameters not "
                        f"in template: {[key for key in unused if isinstance(key, str)]}"
                    )
                )
            classified = classify_plan_value(
                filtered,
                available_sources,
                f"{site.name}.{step.name}.parameters",
                unavailable_sources=unavailable_sources,
                current_source=current_source,
            )
            if not isinstance(classified, MappingValue):
                raise TypeError(
                    "Prepared deployment parameters must be a mapping."
                )
            known_parameter_names = {
                entry.key.value
                for entry in classified.entries
                if isinstance(entry.key, LiteralValue)
            }
            has_deferred_parameter_name = any(
                not isinstance(entry.key, LiteralValue)
                for entry in classified.entries
            )
            self._validate_prepared_parameter_names(
                template_unit,
                known_parameter_names,
                may_include_deferred_names=has_deferred_parameter_name,
            )
            self._validate_report_binding(template_unit, step.reports_warnings)
            return (
                DeploymentOperation(
                    template=template_path,
                    input_status=InputStatus.PREPARED,
                    effective_template=(
                        effective_template
                        if effective_template != template_path
                        else None
                    ),
                    parameters=classified,
                    template_unit_key=template_unit.key,
                    warnings_output=step.reports_warnings,
                ),
                collect_data_references(classified),
            )

        if isinstance(step, KubectlStep):
            cluster_name = classify_plan_value(
                self._resolve_template_strings(step.arc.name, site),
                available_sources,
                f"{site.name}.{step.name}.clusterName",
                unavailable_sources=unavailable_sources,
                current_source=current_source,
            )
            cluster_resource_group = classify_plan_value(
                self._resolve_template_strings(
                    step.arc.resource_group,
                    site,
                ),
                available_sources,
                f"{site.name}.{step.name}.clusterResourceGroup",
                unavailable_sources=unavailable_sources,
                current_source=current_source,
            )
            files = tuple(
                classify_plan_value(
                    self._resolve_template_strings(path, site),
                    available_sources,
                    f"{site.name}.{step.name}.files[{index}]",
                    unavailable_sources=unavailable_sources,
                    current_source=current_source,
                )
                for index, path in enumerate(step.files)
            )
            self._known_plan_string(
                cluster_name,
                "Kubectl cluster name",
            )
            self._known_plan_string(
                cluster_resource_group,
                "Kubectl cluster resource group",
            )
            for index, file_value in enumerate(files):
                self._known_plan_string(
                    file_value,
                    f"Kubectl file {index + 1}",
                )
            details = KubectlOperation(
                input_status=InputStatus.PREPARED,
                operation=step.operation,
                cluster_name=cluster_name,
                cluster_resource_group=cluster_resource_group,
                files=files,
            )
            references: list[DataReference] = []
            for value in (
                cluster_name,
                cluster_resource_group,
                *files,
            ):
                for reference in collect_data_references(value):
                    if reference not in references:
                        references.append(reference)
            return details, tuple(references)

        condition = step.condition
        resource_id = classify_plan_value(
            self._resolve_template_strings(condition.resource_id, site),
            available_sources,
            f"{site.name}.{step.name}.resourceId",
            unavailable_sources=unavailable_sources,
            current_source=current_source,
        )
        tag_key = classify_plan_value(
            self._resolve_template_strings(condition.tag_key, site),
            available_sources,
            f"{site.name}.{step.name}.tagKey",
            unavailable_sources=unavailable_sources,
            current_source=current_source,
        )
        expected_value = classify_plan_value(
            self._resolve_template_strings(
                condition.expected_value,
                site,
            ),
            available_sources,
            f"{site.name}.{step.name}.expectedValue",
            unavailable_sources=unavailable_sources,
            current_source=current_source,
        )
        failure_pattern = (
            classify_plan_value(
                self._resolve_template_strings(
                    condition.failure_pattern,
                    site,
                ),
                available_sources,
                f"{site.name}.{step.name}.failurePattern",
                unavailable_sources=unavailable_sources,
                current_source=current_source,
            )
            if condition.failure_pattern is not None
            else None
        )
        known_resource_id = self._known_plan_string(
            resource_id,
            "Wait resource ID",
        )
        known_tag_key = self._known_plan_string(
            tag_key,
            "Wait tag key",
        )
        known_expected_value = self._known_plan_string(
            expected_value,
            "Wait expected value",
        )
        known_failure_pattern = (
            self._known_plan_string(
                failure_pattern,
                "Wait failure pattern",
            )
            if failure_pattern is not None
            else None
        )
        if (
            known_resource_id is not None
            and known_tag_key is not None
            and known_expected_value is not None
            and (
                failure_pattern is None
                or known_failure_pattern is not None
            )
        ):
            try:
                ArmTagCondition(
                    type="arm-tag",
                    resource_id=known_resource_id,
                    tag_key=known_tag_key,
                    expected_value=known_expected_value,
                    failure_pattern=known_failure_pattern,
                )
            except ValueError as error:
                raise ContentError(
                    f"Wait step '{step.name}' condition is invalid after "
                    f"Site resolution: {error}",
                    diagnostic=diagnostic_from_error(error, subject="manifest"),
                ) from error
        details = ArmTagWaitOperation(
            input_status=InputStatus.PREPARED,
            resource_id=resource_id,
            tag_key=tag_key,
            expected_value=expected_value,
            failure_pattern=failure_pattern,
            timeout_minutes=step.timeout_minutes,
            poll_interval_seconds=step.poll_interval_seconds,
        )
        references = []
        for value in (
            resource_id,
            tag_key,
            expected_value,
            failure_pattern,
        ):
            if value is None:
                continue
            for reference in collect_data_references(value):
                if reference not in references:
                    references.append(reference)
        return details, tuple(references)

    @staticmethod
    def _compilation_diagnostic(
        failure: CompilationFailure,
    ) -> PlanDiagnostic:
        return PlanDiagnostic(
            code=failure.code.value,
            severity=DiagnosticSeverity.ERROR,
            summary=failure.summary,
            detail=failure.detail,
            serialized_detail=(
                "Check the local template compiler and source, then rerun "
                "executable planning."
            ),
        )

    @staticmethod
    def _required_capabilities(
        targets: list[PreparedTarget],
    ) -> dict[CapabilityKind, tuple[OperationIdentity, ...]]:
        required: dict[CapabilityKind, list[OperationIdentity]] = {}

        def add(
            kind: CapabilityKind,
            identity: OperationIdentity,
        ) -> None:
            identities = required.setdefault(kind, [])
            if identity not in identities:
                identities.append(identity)

        for target in targets:
            for operation in target.operations:
                if operation.disposition is not PlanDisposition.EXECUTE:
                    continue
                for kind in required_capability_kinds(operation):
                    add(kind, operation.identity)

        return {
            kind: tuple(identities)
            for kind, identities in required.items()
        }

    @staticmethod
    def _capability_diagnostic(
        capability: CapabilityKind,
        cause: str,
        required_by: tuple[OperationIdentity, ...],
        *,
        remedy: str | None = None,
    ) -> PlanDiagnostic:
        """Say which tool is missing, which steps need it, and how to fix it.

        `cause` is the observed local fact. The summary and serialized detail
        are fixed text, so every output destination can carry them.
        """
        if remedy is None:
            remedy = _CAPABILITY_INSTALL_HINTS[capability]
        purpose = (
            f"{_steps_needing(required_by)} "
            f"{_CAPABILITY_PURPOSES[capability]}."
        )
        return PlanDiagnostic(
            code=f"capability.{capability.value}.missing",
            severity=DiagnosticSeverity.ERROR,
            summary=_CAPABILITY_SUMMARIES[capability],
            detail=" ".join(
                part for part in (cause, purpose, remedy) if part
            ),
            serialized_detail=_CAPABILITY_REMEDIES[capability],
        )

    def _resolve_arc_proxy(
        self,
        azure_cli: ToolIdentity,
    ) -> tuple[CapabilityStatus, CapabilityProviderIdentity | None]:
        """Check once that Azure CLI has the connectedk8s extension.

        The check reads local extension metadata only. An inconclusive result
        stays unknown rather than blocking the plan.
        """
        probe = probe_azure_cli_extension(azure_cli.resolved_path)
        if probe.status is AzureCliExtensionStatus.MISSING:
            return CapabilityStatus.MISSING, None
        provider = CapabilityProviderIdentity(
            name=ARC_PROXY_PROVIDER,
            version=probe.version,
            version_provenance=(
                VersionProvenance.KNOWN
                if probe.version is not None
                else VersionProvenance.UNKNOWN
            ),
            executable_path=azure_cli.resolved_path,
        )
        if probe.status is AzureCliExtensionStatus.INSTALLED:
            return CapabilityStatus.AVAILABLE, provider
        return CapabilityStatus.UNKNOWN, provider

    def _resolve_plan_capabilities(
        self,
        requirements: dict[
            CapabilityKind,
            tuple[OperationIdentity, ...],
        ],
        session: TemplateCompilationSession,
    ) -> tuple[
        tuple[PlanCapability, ...],
        list[PlanDiagnostic],
        dict[OperationIdentity, set[CapabilityKind]],
    ]:
        capabilities: list[PlanCapability] = []
        diagnostics: list[PlanDiagnostic] = []
        unavailable: dict[
            OperationIdentity,
            set[CapabilityKind],
        ] = {}
        arm_control_plane_available = True

        def mark_missing(
            kind: CapabilityKind,
            required_by: tuple[OperationIdentity, ...],
        ) -> None:
            capabilities.append(
                PlanCapability(
                    kind=kind,
                    status=CapabilityStatus.MISSING,
                    required_by=required_by,
                )
            )
            for identity in required_by:
                unavailable.setdefault(identity, set()).add(kind)

        for kind in CapabilityKind:
            required_by = requirements.get(kind)
            if not required_by:
                continue
            if kind is CapabilityKind.ARM_CONTROL_PLANE:
                outcome = session.resolve_azure_cli()
            elif kind is CapabilityKind.BICEP_COMPILER:
                outcome = session.resolve_bicep_compiler()
            elif kind is CapabilityKind.KUBECTL:
                outcome = session.resolve_kubectl()
            else:
                outcome = session.resolve_azure_cli()

            if isinstance(outcome, CompilationFailure):
                mark_missing(kind, required_by)
                if (
                    kind is not CapabilityKind.BICEP_COMPILER
                    or arm_control_plane_available
                ):
                    diagnostics.append(
                        self._capability_diagnostic(
                            kind,
                            outcome.detail or outcome.summary,
                            required_by,
                        )
                    )
                if kind is CapabilityKind.ARM_CONTROL_PLANE:
                    arm_control_plane_available = False
                continue

            if kind is CapabilityKind.ARC_PROXY:
                status, provider = self._resolve_arc_proxy(outcome)
                if status is CapabilityStatus.MISSING:
                    mark_missing(kind, required_by)
                    diagnostics.append(
                        self._capability_diagnostic(
                            kind,
                            "The Azure CLI connectedk8s extension is not "
                            "installed.",
                            required_by,
                            remedy=(
                                f"Run `{CONNECTEDK8S_INSTALL_COMMAND}`, then "
                                "rerun the command."
                            ),
                        )
                    )
                    continue
                capabilities.append(
                    PlanCapability(
                        kind=kind,
                        status=status,
                        required_by=required_by,
                        provider=provider,
                    )
                )
                continue

            capabilities.append(
                PlanCapability(
                    kind=kind,
                    status=CapabilityStatus.AVAILABLE,
                    required_by=required_by,
                    provider=CapabilityProviderIdentity.from_tool(
                        outcome
                    ),
                )
            )

        return tuple(capabilities), diagnostics, unavailable

    def _acquire_plan_templates(
        self,
        targets: list[PreparedTarget],
        session: TemplateCompilationSession,
        unavailable_capabilities: dict[
            OperationIdentity,
            set[CapabilityKind],
        ],
    ) -> tuple[
        tuple[PreparedTemplateUnit, ...],
        dict[
            OperationIdentity,
            PreparedTemplateUnit | CompilationFailure,
        ],
        list[PlanDiagnostic],
    ]:
        units: dict[Any, PreparedTemplateUnit] = {}
        operation_templates: dict[
            OperationIdentity,
            PreparedTemplateUnit | CompilationFailure,
        ] = {}
        diagnostics: list[PlanDiagnostic] = []
        reported_failures: set[tuple[Any, ...]] = set()

        for target in targets:
            for operation in target.operations:
                details = operation.details
                if (
                    operation.disposition
                    is not PlanDisposition.EXECUTE
                    or not isinstance(details, DeploymentOperation)
                ):
                    continue
                try:
                    template_kind = detect_template_kind(
                        details.submission_template
                    )
                except ValueError:
                    template_kind = None
                if (
                    CapabilityKind.BICEP_COMPILER
                    in unavailable_capabilities.get(
                        operation.identity,
                        set(),
                    )
                    and template_kind is TemplateKind.BICEP
                ):
                    continue
                if self._materialized_package is not None:
                    template_path = (
                        self._materialized_package.bind_template(
                            details.template.as_posix()
                        ).artifact_path
                    )
                else:
                    template_path = (
                        self.workspace / details.submission_template
                    ).resolve()
                outcome = session.acquire(template_path)
                if isinstance(outcome, CompiledTemplate):
                    unit = outcome.prepared_unit()
                    units.setdefault(unit.key, unit)
                    operation_templates[operation.identity] = unit
                    continue

                operation_templates[operation.identity] = outcome
                failure_identity = (
                    outcome.key,
                    outcome.code,
                    template_path,
                )
                if failure_identity in reported_failures:
                    continue
                reported_failures.add(failure_identity)
                diagnostics.append(
                    self._compilation_diagnostic(outcome)
                )

        return (
            tuple(units.values()),
            operation_templates,
            diagnostics,
        )

    def _warn_site_near_misses(
        self,
        sites: list[Site],
        targets: list[PreparedTarget],
        operation_templates: dict[OperationIdentity, PreparedTemplateUnit | CompilationFailure],
    ) -> None:
        """Warn once for each Site key that looks like a misspelled setting the content declares.

        A key that a template in the Site's plan accepts is quiet. A Site
        whose target preparation failed is skipped, and so is one whose
        executed deployment step did not compile, since the parameters its
        templates accept are unknown. A Site with no deployment step to run
        has no template to accept a top level parameter, so only its other
        settings are checked.
        """
        interface = self.content_interface()
        if not interface.listed_paths and not interface.renamed:
            return
        site_by_name = {site.name: site for site in sites}
        for target in targets:
            site = site_by_name.get(target.name)
            outcomes = [
                operation_templates.get(operation.identity)
                for operation in target.operations
                if operation.disposition is PlanDisposition.EXECUTE
                and isinstance(operation.details, DeploymentOperation)
            ]
            units = [outcome for outcome in outcomes if isinstance(outcome, PreparedTemplateUnit)]
            if site is None or target.diagnostics or len(units) != len(outcomes):
                continue
            accepted = frozenset(name for unit in units for name in unit.parameter_names) if units else None
            for message in site_near_misses(site, interface, accepted):
                warn(
                    logger, SITE_PATH_NEAR_MISS,
                    "A Site setting that no template accepts is close to a setting the selected content declares. "
                    "A misspelled setting is ignored. Run `siteops plan` locally without redaction to see the Site "
                    "and the setting."
                    if is_redaction_enabled() else message,
                )

    def _validate_plan_composition_coverage(
        self,
        manifest: Manifest,
        sites: list[Site],
        targets: list[PreparedTarget],
        composition_context: dict[
            str,
            tuple[CompositionResult, CompositionContract],
        ],
        operation_templates: dict[
            OperationIdentity,
            PreparedTemplateUnit | CompilationFailure,
        ],
    ) -> tuple[list[PreparedTarget], list[PlanDiagnostic]]:
        site_by_name = {site.name: site for site in sites}
        validated: list[PreparedTarget] = []
        diagnostics: list[PlanDiagnostic] = []

        for target in targets:
            context = composition_context.get(target.name)
            if context is None or target.diagnostics:
                validated.append(target)
                continue
            if any(
                not isinstance(
                    operation_templates.get(operation.identity),
                    PreparedTemplateUnit,
                )
                for operation in target.operations
                if operation.disposition is PlanDisposition.EXECUTE
                and isinstance(operation.details, DeploymentOperation)
            ):
                validated.append(target)
                continue

            parameter_names_by_step = {
                operation.identity.step: unit.parameter_names
                for operation in target.operations
                if operation.disposition is PlanDisposition.EXECUTE
                and isinstance(operation.details, DeploymentOperation)
                and isinstance(
                    unit := operation_templates.get(operation.identity),
                    PreparedTemplateUnit,
                )
            }
            composition, contract = context
            try:
                self._validate_composition_step_coverage(
                    manifest,
                    site_by_name[target.name],
                    contract,
                    composition,
                    parameter_names_by_step,
                )
            except CompositionError as error:
                diagnostic = PlanDiagnostic(
                    code="composition.invalid",
                    severity=DiagnosticSeverity.ERROR,
                    summary=(
                        "Resource composition failed. Set "
                        "SITEOPS_REDACT_OUTPUT=0, then rerun the command "
                        "locally for source and identity details."
                    ),
                    detail=str(error),
                )
                root_diagnostic = content_plan_diagnostic(diagnostic_from_error(error, subject="composition"))
                diagnostics.extend((diagnostic, root_diagnostic))
                validated.append(
                    replace(
                        target,
                        diagnostics=(
                            *target.diagnostics,
                            diagnostic,
                            root_diagnostic,
                        ),
                    )
                )
                continue
            validated.append(target)

        return validated, diagnostics

    def _bind_deployment_unit(
        self,
        details: DeploymentOperation,
        unit: PreparedTemplateUnit,
    ) -> DeploymentOperation:
        if self._materialized_package is not None:
            return replace(
                details,
                effective_template=unit.identity.source.path,
                template_unit_key=unit.key,
            )
        return replace(
            details,
            template=unit.identity.source.path,
            template_unit_key=unit.key,
        )

    def _prepare_plan_targets(
        self,
        manifest: Manifest,
        sites: list[Site],
        targets: list[PreparedTarget],
        operation_templates: dict[
            OperationIdentity,
            PreparedTemplateUnit | CompilationFailure,
        ],
        unavailable_capabilities: dict[
            OperationIdentity,
            set[CapabilityKind],
        ],
    ) -> tuple[list[PreparedTarget], list[PlanDiagnostic]]:
        site_by_name = {site.name: site for site in sites}
        subscription_targets = {
            target.subscription: target.name
            for target in targets
            if target.kind is TargetKind.SUBSCRIPTION
        }
        operations = {
            operation.identity: operation
            for target in targets
            for operation in target.operations
        }
        prepared_targets: dict[str, PreparedTarget] = {}
        diagnostics: list[PlanDiagnostic] = []
        manifest_steps = {
            step.name: step
            for step in manifest.steps
        }
        manifest_step_indexes = {
            step.name: index
            for index, step in enumerate(manifest.steps)
        }

        ordered_targets = [
            target
            for target in targets
            if target.kind is TargetKind.SUBSCRIPTION
        ] + [
            target
            for target in targets
            if target.kind is not TargetKind.SUBSCRIPTION
        ]
        for target in ordered_targets:
            site = site_by_name[target.name]
            target_diagnostics = list(target.diagnostics)
            target_failed = bool(target_diagnostics)
            prepared_operations: list[PreparedOperation] = []
            for operation in target.operations:
                source_step = manifest_steps[operation.identity.step]
                source_index = manifest_step_indexes[
                    operation.identity.step
                ]
                if operation.disposition is not PlanDisposition.EXECUTE:
                    prepared_operations.append(operation)
                    operations[operation.identity] = operation
                    continue
                if target_failed:
                    details = operation.details
                    unit = operation_templates.get(operation.identity)
                    if (
                        isinstance(details, DeploymentOperation)
                        and isinstance(unit, PreparedTemplateUnit)
                    ):
                        details = self._bind_deployment_unit(
                            details,
                            unit,
                        )
                    blocked = replace(
                        operation,
                        disposition=PlanDisposition.BLOCKED,
                        details=details,
                        skip_reason=PlanSkipReason(
                            code=SkipReasonCode.TARGET_PREPARATION_FAILED,
                            detail="Target preparation failed.",
                        ),
                    )
                    prepared_operations.append(blocked)
                    operations[operation.identity] = blocked
                    continue

                template_unit: PreparedTemplateUnit | None = None
                if isinstance(source_step, DeploymentStep):
                    outcome = operation_templates.get(operation.identity)
                    if isinstance(outcome, CompilationFailure):
                        blocked = replace(
                            operation,
                            disposition=PlanDisposition.BLOCKED,
                            skip_reason=PlanSkipReason(
                                code=SkipReasonCode.COMPILATION_FAILED,
                                detail="Template compilation failed.",
                            ),
                        )
                        prepared_operations.append(blocked)
                        operations[operation.identity] = blocked
                        continue
                    if not isinstance(outcome, PreparedTemplateUnit):
                        if operation.identity in unavailable_capabilities:
                            blocked = replace(
                                operation,
                                disposition=PlanDisposition.BLOCKED,
                                skip_reason=PlanSkipReason(
                                    code=(
                                        SkipReasonCode.CAPABILITY_UNAVAILABLE
                                    ),
                                    detail=_capability_unavailable_detail(
                                        unavailable_capabilities[
                                            operation.identity
                                        ]
                                    ),
                                ),
                            )
                            prepared_operations.append(blocked)
                            operations[operation.identity] = blocked
                            continue
                        raise RuntimeError(
                            f"Deployment step '{source_step.name}' has no "
                            "compilation outcome."
                        )
                    template_unit = outcome

                (
                    available_sources,
                    unavailable_sources,
                ) = self._plan_reference_sources(
                    site,
                    manifest.steps[:source_index],
                    operations,
                    subscription_targets,
                )
                try:
                    details, references = self._prepare_operation_details(
                        source_step,
                        site,
                        manifest,
                        available_sources,
                        unavailable_sources,
                        operation.identity,
                        template_unit,
                    )
                    prepared = replace(
                        operation,
                        details=details,
                        data_references=references,
                    )
                    if operation.identity in unavailable_capabilities:
                        prepared = replace(
                            prepared,
                            disposition=PlanDisposition.BLOCKED,
                            skip_reason=PlanSkipReason(
                                code=(
                                    SkipReasonCode.CAPABILITY_UNAVAILABLE
                                ),
                                detail=_capability_unavailable_detail(
                                    unavailable_capabilities[
                                        operation.identity
                                    ]
                                ),
                            ),
                        )
                except UnavailableDataReferenceError as error:
                    blocked_details = operation.details
                    if (
                        isinstance(blocked_details, DeploymentOperation)
                        and template_unit is not None
                    ):
                        blocked_details = self._bind_deployment_unit(
                            blocked_details,
                            template_unit,
                        )
                    prepared = replace(
                        operation,
                        disposition=PlanDisposition.BLOCKED,
                        details=blocked_details,
                        skip_reason=PlanSkipReason(
                            code=SkipReasonCode.DEPENDENCY_BLOCKED,
                            detail=str(error),
                        ),
                        data_references=(error.reference,),
                    )
                    source_operation = operations.get(
                        error.reference.source
                    )
                    if (
                        source_operation is not None
                        and source_operation.disposition
                        is PlanDisposition.SKIP
                    ):
                        diagnostic = PlanDiagnostic(
                            code="operation.dependency-blocked",
                            severity=DiagnosticSeverity.ERROR,
                            summary=(
                                "A required prior operation is unavailable."
                            ),
                            detail=str(error),
                            serialized_detail=(
                                "Select the required prior operation or "
                                "remove the dependent output reference."
                            ),
                        )
                        target_diagnostics.append(diagnostic)
                        diagnostics.append(diagnostic)
                except (
                    CompositionError,
                    ParameterSelectionError,
                    TypeError,
                    ValueError,
                    FileNotFoundError,
                    OSError,
                    yaml.YAMLError,
                ) as error:
                    diagnostic = PlanDiagnostic(
                        code="operation-preparation.invalid",
                        severity=DiagnosticSeverity.ERROR,
                        summary="Operation preparation failed.",
                        detail=str(error),
                    )
                    target_diagnostics.append(diagnostic)
                    diagnostics.append(diagnostic)
                    blocked_details = operation.details
                    if isinstance(error, (ValueError, OSError, yaml.YAMLError)):
                        root_diagnostic = content_plan_diagnostic(diagnostic_from_error(error, subject="manifest"))
                        target_diagnostics.append(root_diagnostic)
                        diagnostics.append(root_diagnostic)
                    if (
                        isinstance(blocked_details, DeploymentOperation)
                        and template_unit is not None
                    ):
                        blocked_details = self._bind_deployment_unit(
                            blocked_details,
                            template_unit,
                        )
                    prepared = replace(
                        operation,
                        disposition=PlanDisposition.BLOCKED,
                        details=blocked_details,
                        skip_reason=PlanSkipReason(
                            code=SkipReasonCode.TARGET_PREPARATION_FAILED,
                            detail="Target preparation failed.",
                        ),
                    )
                prepared_operations.append(prepared)
                operations[operation.identity] = prepared

            prepared_targets[target.name] = replace(
                target,
                operations=tuple(prepared_operations),
                diagnostics=tuple(target_diagnostics),
            )

        return (
            [prepared_targets[target.name] for target in targets],
            diagnostics,
        )

    @staticmethod
    def _content_plan_diagnostic(issue: ContentDiagnostic) -> PlanDiagnostic:
        return content_plan_diagnostic(issue)

    @staticmethod
    def _invalid_preparation(
        errors: Iterable[ContentDiagnostic],
        intent: PlanIntent,
        *,
        code: str = "validation.failed",
        summary: str = "Manifest validation failed.",
    ) -> PlanBuildResult:
        diagnostics = []
        for issue in errors:
            if issue.code != code and code == "validation.failed":
                diagnostics.append(PlanDiagnostic(
                    code=code, severity=DiagnosticSeverity.ERROR, summary=summary,
                    detail=issue.private_detail or summary,
                ))
            diagnostics.append(Orchestrator._content_plan_diagnostic(issue))
        return PlanBuildResult(
            status=PlanStatus.INVALID,
            executable=False,
            plan=None,
            diagnostics=tuple(diagnostics),
            intent=intent,
        )

    def build_plan(
        self,
        manifest_path: Path,
        selector: str | None = None,
        *,
        intent: PlanIntent = PlanIntent.DESCRIBE,
        manifest: Manifest | None = None,
        sites: list[Site] | None = None,
        parallel_override: int | None = None,
    ) -> PlanBuildResult:
        """Build one immutable plan without printing or deploying.

        Both intents validate the same loaded inputs. Executable intent
        additionally acquires template schemas and local capabilities. Each
        Site the caller passes is copied once, first, so validation and the
        plan read the same values even if the caller changes its Site
        meanwhile. The copy reads the Site under the Site value limits, so a
        Site too large, too deep, or holding a value no Site file can hold is
        refused with its diagnostic, as validation refuses it.
        """
        explicit_target = sites is not None
        if sites is not None:
            try:
                sites = [private_site_copy(site) for site in sites]
            except ContentError as error:
                return self._invalid_preparation((error.diagnostic,), intent)
        try:
            self._validate_materialized_package()
            manifest_path = self._require_manifest_path(manifest_path)
            if manifest is None:
                manifest = self.load_manifest(manifest_path)
            else:
                self._require_bound_manifest_model(
                    manifest,
                    manifest_path,
                )
                self._admit_manifest(manifest)
            if sites is None:
                sites = self.resolve_sites(manifest, selector)
        except NoTargetingError as error:
            return self._invalid_preparation(
                (ContentDiagnostic("plan.targeting.required", str(error), "targeting"),),
                intent,
                code="plan.targeting.required",
                summary=(
                    "Add `sites:` or `selector:` to the manifest, or "
                    "pass `-l <key>=<value>`."
                ),
            )
        except (ValueError, OSError, yaml.YAMLError) as error:
            return self._invalid_preparation(
                (*getattr(error, "causes", ()), diagnostic_from_error(error, source=manifest_path)), intent,
            )

        incomplete = not explicit_target and bool(self.skipped_sites) and bool(
            selector or (not manifest.sites and manifest.site_selector)
        )
        if incomplete:
            validation = self.validate(manifest_path, selector, manifest=manifest, sites=sites)
            return self._invalid_preparation(
                (
                    *(failure.diagnostic for failure in self.skipped_sites),
                    ContentDiagnostic("plan.target-set-incomplete", "The selected target set is incomplete.", "targeting"),
                    *validation.diagnostics,
                ),
                intent, code="plan.target-set-incomplete",
                summary="The selected target set is incomplete.",
            )
        if not sites:
            return self._invalid_preparation(
                (ContentDiagnostic(
                    "plan.targeting.empty",
                    self.explain_no_match(selector)
                    if selector
                    else (
                        "No Sites matched the specified criteria. "
                        f"Manifest selector: {manifest.site_selector}"
                    )
                    if manifest.site_selector
                    else "No Sites matched the specified criteria.",
                    "targeting",
                ),),
                intent,
                code="plan.targeting.empty",
                summary="No Sites matched the selected criteria.",
            )
        # The plan reads each Site as validation admitted it.
        validation, sites = self._validate_and_admit(
            manifest_path,
            selector,
            manifest=manifest,
            sites=sites,
        )
        if validation.diagnostics:
            return self._invalid_preparation(validation.diagnostics, intent)
        interface = self.content_interface()
        plan_steps = tuple(
            self._build_plan_step(step, sequence)
            for sequence, step in enumerate(manifest.steps, 1)
        )

        targets: list[PreparedTarget] = []
        diagnostics: list[PlanDiagnostic] = []
        composition_context: dict[
            str,
            tuple[CompositionResult, CompositionContract],
        ] = {}
        for site in sites:
            target_diagnostics: list[PlanDiagnostic] = []
            plan_composition: PlanComposition | None = None
            if manifest.parameter_compositions:
                try:
                    _, composition, contract = (
                        self._resolve_manifest_parameters(
                            manifest,
                            site,
                        )
                    )
                    if composition is not None and contract is not None:
                        composition_context[site.name] = (
                            composition,
                            contract,
                        )
                        plan_composition = self._build_plan_composition(
                            manifest,
                            site,
                            composition,
                            contract,
                        )
                except CompositionError as error:
                    target_diagnostics.append(content_plan_diagnostic(
                        diagnostic_from_error(error, subject="composition"),
                    ))
                    target_diagnostics.append(
                        PlanDiagnostic(
                            code="composition.invalid",
                            severity=DiagnosticSeverity.ERROR,
                            summary=(
                                "Resource composition failed. Set "
                                "SITEOPS_REDACT_OUTPUT=0, then rerun the "
                                "command locally for source and identity "
                                "details."
                            ),
                            detail=str(error),
                        )
                    )
                except ParameterSelectionError as error:
                    target_diagnostics.append(content_plan_diagnostic(
                        diagnostic_from_error(error, subject="parameters"),
                    ))
                    target_diagnostics.append(
                        PlanDiagnostic(
                            code="parameter-selection.invalid",
                            severity=DiagnosticSeverity.ERROR,
                            summary=(
                                "Parameter file selection failed. Set "
                                "SITEOPS_REDACT_OUTPUT=0, then rerun the "
                                "command locally for Site and path details."
                            ),
                            detail=str(error),
                        )
                    )

            operations: list[PreparedOperation] = []
            target_failed = bool(target_diagnostics)
            for source_step, plan_step in zip(
                manifest.steps,
                plan_steps,
                strict=True,
            ):
                skip_reason: PlanSkipReason | None = None
                if target_failed:
                    disposition = PlanDisposition.BLOCKED
                    skip_reason = PlanSkipReason(
                        code=SkipReasonCode.TARGET_PREPARATION_FAILED,
                        detail="Target preparation failed.",
                    )
                else:
                    skip_reason = self._static_step_skip_reason(
                        source_step,
                        site,
                    )
                    if skip_reason is not None:
                        disposition = PlanDisposition.SKIP
                    else:
                        disposition = PlanDisposition.EXECUTE
                operations.append(
                    PreparedOperation(
                        identity=OperationIdentity(
                            target=site.name,
                            step=source_step.name,
                        ),
                        step=plan_step,
                        disposition=disposition,
                        details=plan_step.details,
                        skip_reason=skip_reason,
                    )
                )

            target = PreparedTarget(
                name=site.name,
                kind=(
                    TargetKind.SUBSCRIPTION
                    if site.is_subscription_level
                    else TargetKind.RESOURCE_GROUP
                ),
                subscription=site.subscription,
                resource_group=site.resource_group or None,
                location=site.location,
                operations=tuple(operations),
                composition=plan_composition,
                diagnostics=tuple(target_diagnostics),
                features=site.required_features,
                changed_settings=changed_settings(site, interface),
            )
            targets.append(target)
            diagnostics.extend(target_diagnostics)

        template_units: tuple[PreparedTemplateUnit, ...] = ()
        capabilities: tuple[PlanCapability, ...] = ()
        if intent is PlanIntent.EXECUTABLE:
            session = TemplateCompilationSession()
            requirements = self._required_capabilities(
                targets,
            )
            (
                capabilities,
                capability_diagnostics,
                unavailable_capabilities,
            ) = self._resolve_plan_capabilities(
                requirements,
                session,
            )
            diagnostics.extend(capability_diagnostics)
            (
                acquired_units,
                operation_templates,
                compilation_diagnostics,
            ) = self._acquire_plan_templates(
                targets,
                session,
                unavailable_capabilities,
            )
            diagnostics.extend(compilation_diagnostics)
            self._warn_site_near_misses(sites, targets, operation_templates)
            targets, coverage_diagnostics = (
                self._validate_plan_composition_coverage(
                    manifest,
                    sites,
                    targets,
                    composition_context,
                    operation_templates,
                )
            )
            diagnostics.extend(coverage_diagnostics)
            targets, preparation_diagnostics = (
                self._prepare_plan_targets(
                    manifest,
                    sites,
                    targets,
                    operation_templates,
                    unavailable_capabilities,
                )
            )
            diagnostics.extend(preparation_diagnostics)
            referenced_unit_keys = {
                operation.details.template_unit_key
                for target in targets
                for operation in target.operations
                if isinstance(operation.details, DeploymentOperation)
                and operation.details.template_unit_key is not None
            }
            template_units = tuple(
                unit
                for unit in acquired_units
                if unit.key in referenced_unit_keys
            )

        effective_parallel = (
            parallel_override
            if parallel_override is not None
            else manifest.parallel.sites
        )
        plan = DeploymentPlan(
            manifest_name=manifest.name,
            source_path=manifest.source_path or manifest_path,
            intent=intent,
            description=manifest.description,
            max_parallel_sites=effective_parallel,
            steps=plan_steps,
            targets=tuple(targets),
            template_units=template_units,
            capabilities=capabilities,
            submission_mode=(
                SubmissionMode.ARM_JSON
                if self._materialized_package is not None
                else SubmissionMode.SOURCE
            ),
            compilation_binding=(
                CompilationBinding.PACKAGE_ARTIFACT
                if self._materialized_package is not None
                else CompilationBinding.OBSERVED_NOT_ENFORCED
            ),
            cli_selector=None if explicit_target else selector,
            manifest_selector=None if explicit_target else manifest.site_selector,
            composition_enabled=bool(manifest.parameter_compositions),
            target_selection="explicit-site" if explicit_target else None,
        )
        has_errors = any(
            diagnostic.severity is DiagnosticSeverity.ERROR
            for diagnostic in diagnostics
        )
        has_blocked_operations = any(
            operation.disposition is PlanDisposition.BLOCKED
            for target in targets
            for operation in target.operations
        )
        return PlanBuildResult(
            status=(
                PlanStatus.INVALID
                if has_errors or has_blocked_operations
                else PlanStatus.PLANNED
            ),
            executable=(
                intent is PlanIntent.EXECUTABLE
                and not has_errors
                and not has_blocked_operations
            ),
            plan=plan,
            diagnostics=tuple(diagnostics),
        )

    def show_plan(
        self,
        manifest_path: Path,
        selector: str | None = None,
    ) -> PlanBuildResult:
        """Print the plain plan without compiling templates or deploying."""
        result = self.build_plan(manifest_path, selector)
        print(
            render_plain_plan(
                result,
                redacted=is_redaction_enabled(),
            ),
            end="",
        )
        return result

    @staticmethod
    def _prepared_deployment_name(
        manifest_name: str,
        target_name: str,
        step_name: str,
        run_stamp: str,
    ) -> str:
        """Name an Azure deployment from its Manifest, Site and step, ending with the run stamp.

        The run stamp is the run's UTC start second and eight characters of its
        run ID, so two runs never share a name. ARM allows 64 characters, so a
        long descriptive part is cut and given a hash, and the run stamp is kept.
        """
        base_name = f"{manifest_name}-{target_name}-{step_name}"
        max_length = 64
        hash_length = 10
        max_base = max_length - len(run_stamp) - 1
        if len(base_name) > max_base:
            name_hash = hashlib.sha256(
                base_name.encode()
            ).hexdigest()[:hash_length]
            base_name = (
                f"{base_name[:max_base - hash_length - 1]}-{name_hash}"
            )
        return f"{base_name}-{run_stamp}"

    @staticmethod
    def _resolved_plan_string(
        value: Any,
        label: str,
        *,
        allow_deferred: bool = False,
    ) -> str:
        if isinstance(value, (dict, list)) or value is None:
            raise ValueError(
                f"{label} must resolve to a scalar value, got "
                f"{type(value).__name__}."
            )
        resolved = str(value)
        if not resolved.strip():
            raise ValueError(f"{label} must resolve to a non-empty value.")
        if not allow_deferred and _carries_template(resolved):
            raise PlanValueResolutionError(
                detail=f"{label} remains unresolved: {resolved!r}.",
                public_message=(
                    "A required runtime value remains unresolved."
                ),
            )
        return resolved

    def _known_plan_string(
        self,
        value: Any,
        label: str,
    ) -> str | None:
        """Validate and return a plan string that needs no runtime output."""
        if collect_data_references(value):
            return None
        return self._resolved_plan_string(
            resolve_plan_value(value, {}),
            label,
        )

    @staticmethod
    def _validate_report_binding(
        template_unit: PreparedTemplateUnit,
        output_name: str | None,
    ) -> None:
        """Require a `reports.warnings` binding to name an array output of its template."""
        if output_name is None or template_unit.output_type(output_name) == "array":
            return
        raise PlanValueResolutionError(
            detail=(
                f"The step's reports.warnings names output '{output_name}', which the "
                "deployment template does not declare as an array."
            ),
            public_message=(
                "A step's warning report does not name an array output of its template."
            ),
        )

    @staticmethod
    def _validate_prepared_parameter_names(
        template_unit: PreparedTemplateUnit,
        parameter_names: Iterable[Any],
        *,
        may_include_deferred_names: bool = False,
    ) -> None:
        provided_names = tuple(parameter_names)
        provided_name_set = set(provided_names)
        invalid_names = [
            name
            for name in provided_names
            if not isinstance(name, str)
            or name not in template_unit.parameter_names
        ]
        if invalid_names:
            raise PlanValueResolutionError(
                detail=(
                    "The deployment template does not accept the resolved "
                    f"parameter name(s): {invalid_names}."
                ),
                public_message=(
                    "A deferred parameter name is not accepted by the "
                    "deployment template."
                ),
            )
        missing_names = sorted(
            parameter.name
            for parameter in template_unit.parameters
            if (
                parameter.is_required
                and parameter.name not in provided_name_set
            )
        )
        if missing_names and not may_include_deferred_names:
            raise PlanValueResolutionError(
                detail=(
                    "The deployment is missing required template parameter "
                    f"name(s): {missing_names}."
                ),
                public_message=(
                    "A required deployment parameter is missing."
                ),
            )

    def _execute_prepared_operation(
        self,
        plan: DeploymentPlan,
        target: PreparedTarget,
        operation: PreparedOperation,
        timestamp: str,
        outputs: dict[OperationIdentity, dict[str, Any]],
        execution_mode: PlanExecutionMode,
        stop_requested: threading.Event | None = None,
    ) -> StepResult:
        details = operation.details
        if isinstance(details, DeploymentOperation):
            if (
                details.input_status is not InputStatus.PREPARED
                or details.parameters is None
            ):
                raise ValueError(
                    f"Deployment step '{operation.identity.step}' on Site "
                    f"'{operation.identity.target}' has no prepared "
                    "parameters."
                )
            parameters = resolve_plan_value(
                details.parameters,
                outputs,
                mode=execution_mode,
            )
            if not isinstance(parameters, dict):
                raise TypeError(
                    "Prepared deployment parameters did not resolve to a "
                    "mapping."
                )
            if details.template_unit_key is None:
                raise ValueError(
                    f"Deployment step '{operation.identity.step}' on "
                    f"Site '{operation.identity.target}' has no prepared "
                    "template unit."
                )
            template_unit = plan.template_unit(
                details.template_unit_key
            )
            if execution_mode is PlanExecutionMode.APPLY:
                self._validate_prepared_parameter_names(
                    template_unit,
                    parameters,
                )
            if self._materialized_package is not None:
                bound = self._materialized_package.bind_template_path(
                    details.template
                )
                if (
                    bound.artifact_path
                    != template_unit.identity.source.path
                    or bound.mapping.artifact_sha256
                    != template_unit.identity.source.content_digest
                ):
                    raise ValueError(
                        "The deployment template no longer matches its "
                        "acquired package artifact."
                    )
                template_path = bound.artifact_path
            else:
                template_path = template_unit.identity.source.path
            deployment_name = self._prepared_deployment_name(
                plan.manifest_name,
                target.name,
                operation.identity.step,
                timestamp,
            )
            if operation.scope is OperationScope.SUBSCRIPTION:
                return self._dispatcher(execution_mode).deploy_subscription(
                    subscription=target.subscription,
                    location=target.location,
                    template_path=template_path,
                    parameters=parameters,
                    deployment_name=deployment_name,
                    step_name=operation.identity.step,
                    site_name=target.name,
                    stop_requested=stop_requested,
                )
            return self._dispatcher(execution_mode).deploy_resource_group(
                subscription=target.subscription,
                resource_group=target.resource_group or "",
                template_path=template_path,
                parameters=parameters,
                deployment_name=deployment_name,
                step_name=operation.identity.step,
                site_name=target.name,
                stop_requested=stop_requested,
            )

        if isinstance(details, KubectlOperation):
            if details.input_status is not InputStatus.PREPARED:
                raise ValueError(
                    f"Kubectl step '{operation.identity.step}' on Site "
                    f"'{operation.identity.target}' has no prepared inputs."
                )
            cluster_name = self._resolved_plan_string(
                resolve_plan_value(
                    details.cluster_name,
                    outputs,
                    mode=execution_mode,
                ),
                "Kubectl cluster name",
                allow_deferred=(
                    execution_mode is PlanExecutionMode.PREVIEW
                ),
            )
            resource_group = self._resolved_plan_string(
                resolve_plan_value(
                    details.cluster_resource_group,
                    outputs,
                    mode=execution_mode,
                ),
                "Kubectl cluster resource group",
                allow_deferred=(
                    execution_mode is PlanExecutionMode.PREVIEW
                ),
            )
            files = [
                self._resolved_plan_string(
                    resolve_plan_value(
                        file_value,
                        outputs,
                        mode=execution_mode,
                    ),
                    "Kubectl file",
                    allow_deferred=(
                        execution_mode is PlanExecutionMode.PREVIEW
                    ),
                )
                for file_value in details.files
            ]
            if self._materialized_package is not None:
                for file_path in files:
                    if (
                        execution_mode is PlanExecutionMode.PREVIEW
                        and _carries_template(file_path)
                    ):
                        continue
                    error = self._kubectl_file_validation_error(
                        file_path,
                        self.workspace,
                    )
                    if error is not None:
                        raise PlanValueResolutionError(
                            detail=error.private_detail,
                            public_message=(
                                "A resolved kubectl input is not part of the "
                                "acquired package."
                            ),
                            diagnostic=error,
                        )
            if details.operation == "apply":
                return self._dispatcher(execution_mode).kubectl_apply(
                    cluster_name=cluster_name,
                    resource_group=resource_group,
                    subscription=target.subscription,
                    files=files,
                    step_name=operation.identity.step,
                    site_name=target.name,
                    stop_requested=stop_requested,
                )
            return KubectlResult(
                success=False,
                step_name=operation.identity.step,
                site_name=target.name,
                error=(
                    "Unsupported kubectl operation: "
                    f"{details.operation}"
                ),
            )

        if details.input_status is not InputStatus.PREPARED:
            raise ValueError(
                f"Wait step '{operation.identity.step}' on Site "
                f"'{operation.identity.target}' has no prepared inputs."
            )
        resource_id = self._resolved_plan_string(
            resolve_plan_value(
                details.resource_id,
                outputs,
                mode=execution_mode,
            ),
            "Wait resource ID",
            allow_deferred=(
                execution_mode is PlanExecutionMode.PREVIEW
            ),
        )
        tag_key = self._resolved_plan_string(
            resolve_plan_value(
                details.tag_key,
                outputs,
                mode=execution_mode,
            ),
            "Wait tag key",
            allow_deferred=(
                execution_mode is PlanExecutionMode.PREVIEW
            ),
        )
        expected_value = self._resolved_plan_string(
            resolve_plan_value(
                details.expected_value,
                outputs,
                mode=execution_mode,
            ),
            "Wait expected value",
            allow_deferred=(
                execution_mode is PlanExecutionMode.PREVIEW
            ),
        )
        failure_pattern = (
            self._resolved_plan_string(
                resolve_plan_value(
                    details.failure_pattern,
                    outputs,
                    mode=execution_mode,
                ),
                "Wait failure pattern",
                allow_deferred=(
                    execution_mode is PlanExecutionMode.PREVIEW
                ),
            )
            if details.failure_pattern is not None
            else None
        )
        try:
            condition = ArmTagCondition(
                type="arm-tag",
                resource_id=resource_id,
                tag_key=tag_key,
                expected_value=expected_value,
                failure_pattern=failure_pattern,
            )
        except ValueError as error:
            raise PlanValueResolutionError(
                detail=(
                    f"Wait step '{operation.identity.step}' condition "
                    f"invalid after resolution: {error}"
                ),
                public_message=(
                    "The resolved wait condition is invalid."
                ),
                diagnostic=diagnostic_from_error(error, subject="manifest"),
            ) from error
        return self._dispatcher(execution_mode).wait_for_condition(
            condition=condition,
            timeout_minutes=details.timeout_minutes,
            poll_interval_seconds=details.poll_interval_seconds,
            subscription=target.subscription,
            step_name=operation.identity.step,
            site_name=target.name,
            stop_requested=stop_requested,
        )

    def _execute_prepared_target(
        self,
        plan: DeploymentPlan,
        target: PreparedTarget,
        timestamp: str,
        inherited_outputs: dict[OperationIdentity, dict[str, Any]],
        *,
        execution_mode: PlanExecutionMode,
        progress: _ProgressOwner,
        state: _TargetExecutionState | None = None,
        stop_requested: threading.Event | None = None,
    ) -> _TargetExecution:
        target_start = time.monotonic()
        state = state or _TargetExecutionState(target)
        state.start()
        outputs = dict(inherited_outputs)
        produced_outputs: dict[
            OperationIdentity,
            dict[str, Any],
        ] = {}
        operation_results: list[OperationResult] = []
        progress.emit(
            ProgressEvent(
                kind=ProgressEventKind.TARGET_STARTED,
                target=target.name,
            )
        )

        for index, operation in enumerate(target.operations):
            if stop_requested is not None and stop_requested.is_set():
                execution = state.snapshot_cancelled()
                progress.emit(
                    ProgressEvent(
                        kind=ProgressEventKind.TARGET_FINISHED,
                        target=target.name,
                        site_status=execution.site.status,
                        elapsed=execution.site.elapsed,
                    )
                )
                return execution
            if state.is_abandoned():
                break
            if operation.disposition is PlanDisposition.SKIP:
                operation_result = _non_executable_operation_result(
                    operation
                )
                operation_results.append(operation_result)
                state.record(operation_result)
                progress.emit(
                    ProgressEvent(
                        kind=ProgressEventKind.OPERATION_FINISHED,
                        target=target.name,
                        operation=operation.identity,
                        operation_kind=operation.kind,
                        operation_status=operation_result.status,
                        reason=operation_result.reason,
                    )
                )
                continue
            if operation.disposition is PlanDisposition.BLOCKED:
                operation_result = _non_executable_operation_result(
                    operation
                )
                operation_results.append(operation_result)
                state.record(operation_result)
                progress.emit(
                    ProgressEvent(
                        kind=ProgressEventKind.OPERATION_FINISHED,
                        target=target.name,
                        operation=operation.identity,
                        operation_kind=operation.kind,
                        operation_status=operation_result.status,
                        reason=operation_result.reason,
                    )
                )
                continue

            deployment_name = (
                self._prepared_deployment_name(
                    plan.manifest_name, target.name, operation.identity.step, timestamp,
                )
                if operation.kind is OperationKind.DEPLOYMENT else None
            )
            progress.emit(
                ProgressEvent(
                    kind=ProgressEventKind.OPERATION_STARTED,
                    target=target.name,
                    operation=operation.identity,
                    operation_kind=operation.kind,
                )
            )
            if stop_requested is not None and stop_requested.is_set():
                return state.snapshot_cancelled()
            if not state.begin(operation, deployment_name):
                break

            operation_start = time.monotonic()
            try:
                result = self._execute_prepared_operation(
                    plan,
                    target,
                    operation,
                    timestamp,
                    outputs,
                    execution_mode,
                    stop_requested,
                )
            except (
                PlanValueResolutionError,
                TypeError,
                ValueError,
            ) as error:
                private_error = str(error)
                if operation.kind is OperationKind.DEPLOYMENT:
                    result = DeploymentResult(
                        success=False,
                        step_name=operation.identity.step,
                        site_name=target.name,
                        deployment_name=self._prepared_deployment_name(
                            plan.manifest_name,
                            target.name,
                            operation.identity.step,
                            timestamp,
                        ),
                        error=private_error,
                    )
                elif operation.kind is OperationKind.KUBECTL:
                    result = KubectlResult(
                        success=False,
                        step_name=operation.identity.step,
                        site_name=target.name,
                        error=private_error,
                    )
                else:
                    result = WaitResult(
                        success=False,
                        step_name=operation.identity.step,
                        site_name=target.name,
                        error=private_error,
                    )
            operation_elapsed = time.monotonic() - operation_start
            if result.success:
                step_outputs = (
                    result.outputs or {}
                    if isinstance(result, DeploymentResult)
                    else {}
                )
                operation_result = OperationResult(
                    identity=operation.identity,
                    kind=operation.kind,
                    status=OperationStatus.SUCCEEDED,
                    elapsed=operation_elapsed,
                    _private_outputs=step_outputs,
                    _deployment_name=(
                        result.deployment_name
                        if isinstance(result, DeploymentResult)
                        else None
                    ),
                )
                if not state.record(operation_result, step_outputs):
                    break
                operation_results.append(operation_result)
                if (
                    execution_mode is PlanExecutionMode.APPLY
                    and isinstance(operation.details, DeploymentOperation)
                    and operation.details.warnings_output is not None
                ):
                    publish_step_warnings(
                        target.name,
                        operation.identity.step,
                        step_outputs,
                        operation.details.warnings_output,
                    )
                if step_outputs:
                    outputs[operation.identity] = step_outputs
                    produced_outputs[operation.identity] = step_outputs
                progress.emit(
                    ProgressEvent(
                        kind=ProgressEventKind.OPERATION_FINISHED,
                        target=target.name,
                        operation=operation.identity,
                        operation_kind=operation.kind,
                        operation_status=operation_result.status,
                    )
                )
                continue

            private_error = result.error
            completion_unknown = _provider_completion_unknown(result)
            reason = OutcomeReason(
                (
                    OutcomeReasonCode.CANCELLED_BEFORE_START
                    if result.stopped_before_start
                    else OutcomeReasonCode.COMPLETION_UNKNOWN
                    if completion_unknown
                    else OutcomeReasonCode.OPERATION_FAILED
                ),
                private_detail=(
                    private_error if private_error and private_error.strip() else None
                ),
            )
            operation_result = OperationResult(
                identity=operation.identity,
                kind=operation.kind,
                status=(
                    OperationStatus.CANCELLED
                    if result.stopped_before_start
                    else OperationStatus.UNKNOWN
                    if completion_unknown
                    else OperationStatus.FAILED
                ),
                elapsed=operation_elapsed,
                reason=reason,
                failure=result.failure,
                _deployment_name=(
                    result.deployment_name
                    if isinstance(result, DeploymentResult)
                    else None
                ),
            )
            if not state.record(operation_result):
                break
            operation_results.append(operation_result)
            progress.emit(
                ProgressEvent(
                    kind=ProgressEventKind.OPERATION_FINISHED,
                    target=target.name,
                    operation=operation.identity,
                    operation_kind=operation.kind,
                    operation_status=operation_result.status,
                    reason=reason,
                )
            )
            for remaining in target.operations[index + 1 :]:
                not_run = (
                    _cancelled_operation_result(remaining)
                    if result.stopped_before_start
                    else _unreached_operation_result(
                        remaining,
                        (
                            OutcomeReasonCode.EARLIER_OPERATION_UNKNOWN
                            if completion_unknown
                            else OutcomeReasonCode.EARLIER_OPERATION_FAILED
                        ),
                    )
                )
                operation_results.append(not_run)
                state.record(not_run)
            break

        if state.is_abandoned():
            return state.snapshot_interrupted()

        elapsed = time.monotonic() - target_start
        operations = tuple(operation_results)
        site = SiteResult.from_operations(
            target=target.name,
            kind=target.kind,
            operations=operations,
            elapsed=elapsed,
            reason=_site_reason(operations),
        )
        execution = state.finish(
            _TargetExecution(
                site=site,
                outputs=produced_outputs,
            )
        )
        progress.emit(
            ProgressEvent(
                kind=ProgressEventKind.TARGET_FINISHED,
                target=target.name,
                site_status=execution.site.status,
                elapsed=execution.site.elapsed,
            )
        )
        return execution

    def _run_prepared_targets(
        self,
        plan: DeploymentPlan,
        targets: list[PreparedTarget],
        timestamp: str,
        inherited_outputs: dict[OperationIdentity, dict[str, Any]],
        execution_mode: PlanExecutionMode,
        *,
        progress: _ProgressOwner,
        stop_requested: threading.Event | None = None,
    ) -> tuple[
        list[SiteResult],
        dict[OperationIdentity, dict[str, Any]],
        bool,
    ]:
        if not targets:
            return [], {}, False
        stop_requested = stop_requested if stop_requested is not None else threading.Event()

        parallel = ParallelConfig(sites=plan.max_parallel_sites)
        max_workers = parallel.max_workers
        worker_count = (
            1 if parallel.is_sequential else
            len(targets) if max_workers is None else min(len(targets), max_workers)
        )
        if worker_count > 1:
            progress.emit(
                ProgressEvent(
                    kind=ProgressEventKind.BATCH_STARTED,
                    target_count=len(targets),
                    worker_count=worker_count,
                )
            )
        results_by_target: dict[str, SiteResult] = {}
        outputs_by_target: dict[
            str,
            dict[OperationIdentity, dict[str, Any]],
        ] = {}
        states = {
            target.name: _TargetExecutionState(target)
            for target in targets
        }
        future_to_target = {}
        executor = ThreadPoolExecutor(max_workers=worker_count)
        interrupted = False
        try:
            for target in targets:
                # Each Site runs in a copy of this context, so it reports the
                # same Azure CLI usage values as the run that started it.
                future = executor.submit(
                    contextvars.copy_context().run,
                    self._execute_prepared_target,
                    plan,
                    target,
                    timestamp,
                    inherited_outputs,
                    execution_mode=execution_mode,
                    progress=progress,
                    state=states[target.name],
                    stop_requested=stop_requested,
                )
                future_to_target[future] = target
            try:
                pending = set(future_to_target)
                while pending:
                    if stop_requested.is_set():
                        interrupted = True
                        break
                    completed, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                    for future in completed:
                        target = future_to_target[future]
                        try:
                            execution = future.result()
                        except KeyboardInterrupt:
                            interrupted = True
                            stop_requested.set()
                            execution = states[target.name].snapshot_interrupted()
                        except Exception as error:
                            reportable = self._reportable_deploy_error(error, target.name)
                            logger.error(
                                "Unexpected error deploying to "
                                f"{site_name_for_output(target.name)}: {reportable}"
                            )
                            execution = states[target.name].snapshot_failed(error)
                        progress.finish_target(target.name)
                        results_by_target[target.name] = execution.site
                        outputs_by_target[target.name] = execution.outputs
                    if not stop_requested.is_set():
                        progress.waiting()
            except KeyboardInterrupt:
                interrupted = True
                stop_requested.set()
        finally:
            if interrupted:
                for future in future_to_target:
                    future.cancel()
            # Never release provider scratch while a worker still owns a call.
            while True:
                try:
                    executor.shutdown(wait=True, cancel_futures=interrupted)
                    break
                except KeyboardInterrupt:
                    interrupted = True
                    stop_requested.set()

        if interrupted:
            for future, target in future_to_target.items():
                if target.name in results_by_target:
                    continue
                if future.cancelled():
                    execution = _TargetExecution(
                        site=_cancelled_target_result(target),
                        outputs={},
                        interrupted=True,
                    )
                else:
                    try:
                        execution = future.result()
                    except KeyboardInterrupt:
                        execution = states[
                            target.name
                        ].snapshot_interrupted()
                    except Exception as error:
                        execution = states[target.name].snapshot_failed(error)
                results_by_target[target.name] = execution.site
                outputs_by_target[target.name] = execution.outputs
            progress.emit(
                ProgressEvent(
                    kind=ProgressEventKind.RUN_INTERRUPTED,
                )
            )

        ordered_results = [
            results_by_target[target.name]
            for target in targets
        ]
        produced = {
            identity: output
            for target in targets
            for identity, output in outputs_by_target.get(
                target.name,
                {},
            ).items()
        }
        return ordered_results, produced, interrupted

    @staticmethod
    def _target_has_unavailable_source_reference(
        target: PreparedTarget,
        source_target: str,
        outputs: dict[OperationIdentity, dict[str, Any]],
    ) -> bool:
        for operation in target.operations:
            for reference in operation.data_references:
                if reference.source.target != source_target:
                    continue
                try:
                    resolve_plan_value(OutputValue(reference), outputs)
                except PlanValueResolutionError:
                    return True
        return False

    def _dispatcher(self, mode: PlanExecutionMode) -> AzCliExecutor:
        """Return the executor that runs operations in this mode. A preview only ever reaches its private one."""
        return self._preview_executor if mode is PlanExecutionMode.PREVIEW else self.executor

    def _bind_plan_capabilities(self, plan: DeploymentPlan, executor: AzCliExecutor | None = None) -> None:
        azure_cli: Path | None = None
        kubectl: Path | None = None
        for capability in plan.capabilities:
            if (
                capability.status is CapabilityStatus.MISSING
                or capability.provider is None
            ):
                continue
            if (
                capability.kind is CapabilityKind.ARM_CONTROL_PLANE
                and capability.provider.name == "azure-cli"
            ) or (
                capability.kind is CapabilityKind.ARC_PROXY
                and capability.provider.name in {"azure-cli", ARC_PROXY_PROVIDER}
            ):
                candidate = capability.provider.executable_path
                if candidate is None:
                    raise ValueError(
                        "Azure CLI capability provider has no executable "
                        "path."
                    )
                if azure_cli is not None and azure_cli != candidate:
                    raise ValueError(
                        "Prepared plan selected conflicting Azure CLI "
                        "providers."
                    )
                azure_cli = candidate
            elif capability.kind is CapabilityKind.KUBECTL:
                kubectl = capability.provider.executable_path
                if kubectl is None:
                    raise ValueError(
                        "kubectl capability provider has no executable path."
                    )
        (executor or self.executor).bind_tool_paths(
            azure_cli=azure_cli,
            kubectl=kubectl,
        )

    def _validate_materialized_plan(self, plan: DeploymentPlan) -> None:
        if self._materialized_package is None:
            if (
                plan.compilation_binding
                is CompilationBinding.PACKAGE_ARTIFACT
            ):
                raise ValueError(
                    "Package-bound plans require their original materialized "
                    "package binding."
                )
            return
        self._materialized_package.validate()
        self._materialized_package.require_manifest(plan.source_path)
        if (
            plan.submission_mode is not SubmissionMode.ARM_JSON
            or plan.compilation_binding
            is not CompilationBinding.PACKAGE_ARTIFACT
        ):
            raise ValueError(
                "The prepared plan does not carry the acquired package "
                "execution binding."
            )
        for target in plan.targets:
            for operation in target.operations:
                details = operation.details
                if (
                    not isinstance(details, DeploymentOperation)
                    or details.template_unit_key is None
                ):
                    continue
                bound = self._materialized_package.bind_template_path(
                    details.template
                )
                unit = plan.template_unit(details.template_unit_key)
                if (
                    details.submission_template.resolve()
                    != bound.artifact_path
                    or unit.identity.source.path != bound.artifact_path
                    or unit.identity.source.content_digest
                    != bound.mapping.artifact_sha256
                    or unit.identity.source.size_bytes
                    != bound.mapping.artifact_size
                ):
                    raise ValueError(
                        "A prepared deployment does not match its acquired "
                        "package artifact."
                    )

    def check_execution(self, result: PlanBuildResult) -> None:
        """Refuse a prepared plan before anything is submitted.

        `execute_plan` runs the same checks first. A caller that asks for
        consent calls this before asking, so a refusal never follows consent.

        Raises:
            PlanNotExecutableError: The plan cannot execute.
            MultipleSubscriptionSitesError: Two subscription-level Sites share
                a subscription.
            ExecutionSettingError: An environment setting that an operation
                to execute reads is unusable. A preview reads none.
        """
        if not result.executable or result.plan is None:
            raise PlanNotExecutableError(result)
        _check_execution(result.plan, read_settings=not self.dry_run)

    def execute_plan(
        self,
        result: PlanBuildResult,
        *,
        mode: PlanExecutionMode | str | None = None,
        progress: ProgressCallback | None = None,
        stop_requested: threading.Event | None = None,
    ) -> RunResult:
        """Execute one previously prepared plan and return typed outcomes.

        `mode` is a `PlanExecutionMode` or its value, and any other value is
        refused before anything runs. Without it, an orchestrator created with
        `dry_run=True` previews and any other applies, and such an orchestrator
        refuses an explicit apply. The resolved mode decides the preflight and
        the dispatch. A preview runs no operation: each one goes to an executor
        that only logs what it would run, whatever executor this orchestrator
        holds.
        """
        if mode is not None:
            try:
                mode = PlanExecutionMode(mode)
            except ValueError:
                raise ValueError(f"Execution mode must be 'apply' or 'preview', not {mode!r}.") from None
        if self.dry_run and mode is PlanExecutionMode.APPLY:
            raise ValueError("An orchestrator created with dry_run=True previews and cannot apply a plan.")
        mode = PlanExecutionMode.PREVIEW if self.dry_run else mode or PlanExecutionMode.APPLY
        if not result.executable or result.plan is None:
            raise PlanNotExecutableError(result)
        plan = result.plan
        run_id = _new_run_id()
        progress_owner = _ProgressOwner(progress)
        stop_requested = stop_requested if stop_requested is not None else threading.Event()
        try:
            _check_execution(plan, read_settings=mode is PlanExecutionMode.APPLY)
            self._validate_materialized_plan(plan)
            self._bind_plan_capabilities(plan, self._dispatcher(mode))
            if not plan.targets:
                return RunResult.from_sites((), elapsed=0.0, run_id=run_id)

            logger.info(
                f"Deploying '{plan.manifest_name}' to "
                f"{len(plan.targets)} Site(s) "
                f"(parallel: {ParallelConfig(plan.max_parallel_sites)})"
            )
            # Every deployment name of this run ends with this stamp, so a run
            # never follows another run's deployment by name.
            timestamp = f"{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{run_id.replace('-', '')[:8]}"
            start_time = time.monotonic()
            results_by_target: dict[str, SiteResult] = {}
            operation_outputs: dict[
                OperationIdentity,
                dict[str, Any],
            ] = {}
            interrupted = False

            subscription_targets: dict[str, PreparedTarget] = {}
            resource_group_targets: list[PreparedTarget] = []
            for target in plan.targets:
                if target.kind is TargetKind.SUBSCRIPTION:
                    subscription_targets[target.subscription] = target
                else:
                    resource_group_targets.append(target)

            has_subscription_steps = any(
                step.scope is OperationScope.SUBSCRIPTION
                for step in plan.steps
            )
            if has_subscription_steps:
                if subscription_targets:
                    progress_owner.emit(
                        ProgressEvent(
                            kind=ProgressEventKind.PHASE_STARTED,
                            phase=ProgressPhase.SUBSCRIPTION,
                            target_count=len(subscription_targets),
                        )
                    )
                (
                    subscription_results,
                    subscription_outputs,
                    subscription_interrupted,
                ) = self._run_prepared_targets(
                    plan,
                    list(subscription_targets.values()),
                    timestamp,
                    operation_outputs,
                    mode,
                    progress=progress_owner,
                    stop_requested=stop_requested,
                )
                for site in subscription_results:
                    results_by_target[site.target] = site
                operation_outputs.update(subscription_outputs)
                interrupted = subscription_interrupted

                if interrupted:
                    for target in resource_group_targets:
                        results_by_target[target.name] = (
                            _cancelled_target_result(target)
                        )
                else:
                    unsuccessful_subscription_targets = {
                        site.target
                        for site in subscription_results
                        if site.status
                        not in {
                            SiteStatus.SUCCEEDED,
                            SiteStatus.SKIPPED,
                        }
                    }
                    proceeding_targets: list[PreparedTarget] = []
                    for target in resource_group_targets:
                        subscription_target = subscription_targets.get(
                            target.subscription
                        )
                        if (
                            subscription_target is not None
                            and subscription_target.name
                            in unsuccessful_subscription_targets
                            and self._target_has_unavailable_source_reference(
                                target,
                                subscription_target.name,
                                operation_outputs,
                            )
                        ):
                            blocked = _dependency_blocked_target_result(
                                target
                            )
                            results_by_target[target.name] = blocked
                            progress_owner.emit(
                                ProgressEvent(
                                    kind=ProgressEventKind.TARGET_BLOCKED,
                                    target=target.name,
                                    site_status=blocked.status,
                                    reason=blocked.reason,
                                )
                            )
                        else:
                            proceeding_targets.append(target)

                    if proceeding_targets:
                        progress_owner.emit(
                            ProgressEvent(
                                kind=ProgressEventKind.PHASE_STARTED,
                                phase=ProgressPhase.RESOURCE_GROUP,
                                target_count=len(proceeding_targets),
                            )
                        )
                        (
                            resource_results,
                            _,
                            resource_interrupted,
                        ) = self._run_prepared_targets(
                            plan,
                            proceeding_targets,
                            timestamp,
                            operation_outputs,
                            mode,
                            progress=progress_owner,
                            stop_requested=stop_requested,
                        )
                        for site in resource_results:
                            results_by_target[site.target] = site
                        interrupted = resource_interrupted
            else:
                progress_owner.emit(
                    ProgressEvent(
                        kind=ProgressEventKind.PHASE_STARTED,
                        phase=ProgressPhase.TARGETS,
                        target_count=len(plan.targets),
                    )
                )
                all_results, _, interrupted = self._run_prepared_targets(
                    plan,
                    list(plan.targets),
                    timestamp,
                    operation_outputs,
                    mode,
                    progress=progress_owner,
                    stop_requested=stop_requested,
                )
                for site in all_results:
                    results_by_target[site.target] = site

            interrupted = interrupted or stop_requested.is_set()
            ordered_sites = tuple(
                results_by_target[target.name]
                for target in plan.targets
            )
            diagnostics: list[RunDiagnostic] = []
            if interrupted:
                diagnostics.append(
                    RunDiagnostic(
                        code="run-interrupted",
                        severity=RunDiagnosticSeverity.WARNING,
                        summary=(
                            "Execution was interrupted. Unfinished outcomes "
                            "were retained."
                        ),
                    )
                )
            progress_failure = progress_owner.failure
            if progress_failure is not None:
                diagnostics.append(
                    RunDiagnostic(
                        code="progress-reporting-failed",
                        severity=RunDiagnosticSeverity.WARNING,
                        summary=(
                            "Progress reporting stopped before execution "
                            "completed."
                        ),
                        private_detail=_exception_detail(progress_failure),
                    )
                )
            return RunResult.from_sites(
                ordered_sites,
                elapsed=time.monotonic() - start_time,
                interrupted=interrupted,
                diagnostics=tuple(diagnostics),
                run_id=run_id,
            )
        finally:
            self._dispatcher(mode).close()

    def deploy(
        self,
        manifest_path: Path,
        selector: str | None = None,
        parallel_override: int | None = None,
        manifest: Manifest | None = None,
        sites: list[Site] | None = None,
        plan_result: PlanBuildResult | None = None,
        *,
        progress: ProgressCallback | None = None,
        stop_requested: threading.Event | None = None,
    ) -> RunResult:
        """Prepare once and return typed outcomes without owning output."""
        result = plan_result or self.build_plan(
            manifest_path,
            selector,
            intent=PlanIntent.EXECUTABLE,
            manifest=manifest,
            sites=sites,
            parallel_override=parallel_override,
        )
        return self.execute_plan(
            result,
            mode=(
                PlanExecutionMode.PREVIEW
                if self.dry_run
                else PlanExecutionMode.APPLY
            ),
            progress=progress,
            stop_requested=stop_requested,
        )
