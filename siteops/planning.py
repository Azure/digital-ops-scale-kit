# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Immutable models for prepared Site Ops plans."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, TypeAlias

from siteops import __version__, terminal
from siteops.compilation import (
    CompilationKey,
    PreparedTemplateUnit,
    TemplateKind,
    TemplateParameter,
    ToolIdentity,
    VersionProvenance,
    detect_template_kind,
)
from siteops.diagnostics import (
    CAPABILITY_SUMMARIES,
    ContentDiagnostic,
    ContentError,
    public_document,
    public_entry,
    render_diagnostics,
    resolve_member,
    with_warnings,
)
from siteops.models import exceeded_digit_limit

STEP_OUTPUT_PATTERN = re.compile(
    r"\{\{\s*steps\.([a-zA-Z0-9_-]+)\.outputs\."
    r"([a-zA-Z0-9_.-]+)\s*\}\}"
)
_MALFORMED_TEMPLATE_PATTERN = re.compile(
    r"(?<!\{)\{\s*(?:site|steps)\.[^{}]*\}\}"
)
_SINGLE_BRACE_TEMPLATE_PATTERN = re.compile(
    r"(?<!\{)\{\s*(?:site|steps)\.[^{}]*\}(?!\})"
)
_EXTRA_CLOSER_AFTER_TEMPLATE_PATTERN = re.compile(
    STEP_OUTPUT_PATTERN.pattern + r"\s*\}"
)
# Template errors name the location and never the value, which can carry settings.
_TEMPLATE_REMEDY = (
    "Write `{{ site.<field> }}` or `{{ steps.<step>.outputs.<name> }}` with "
    "one space inside each pair of braces, and name a field the Site sets. "
    "Remove `{{` from text that is not a template."
)


class PlanIntent(str, Enum):
    """How completely a plan must prepare an operation."""

    DESCRIBE = "describe"
    EXECUTABLE = "executable"


class PlanStatus(str, Enum):
    """Result of building a plan."""

    PLANNED = "planned"
    INVALID = "invalid"


class PlanProjection(str, Enum):
    """Structured view of a private plan."""

    LOCAL_PRIVATE = "local-private"
    PUBLISHABLE = "publishable"


class DiagnosticSeverity(str, Enum):
    """Importance of a planning diagnostic."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class PlanDisposition(str, Enum):
    """Static treatment of an operation."""

    EXECUTE = "execute"
    SKIP = "skip"
    BLOCKED = "blocked"


class SkipReasonCode(str, Enum):
    """Stable category explaining why an operation will not execute."""

    CONDITION_FALSE = "condition-false"
    SCOPE_MISMATCH = "scope-mismatch"
    TARGET_PREPARATION_FAILED = "target-preparation-failed"
    DEPENDENCY_BLOCKED = "dependency-blocked"
    COMPILATION_FAILED = "compilation-failed"
    CAPABILITY_UNAVAILABLE = "capability-unavailable"


class OperationKind(str, Enum):
    """Prepared operation implementation."""

    DEPLOYMENT = "deployment"
    KUBECTL = "kubectl"
    WAIT = "wait"


class OperationScope(str, Enum):
    """Control-plane boundary where an operation executes."""

    SUBSCRIPTION = "subscription"
    RESOURCE_GROUP = "resourceGroup"
    TARGET = "target"


class TargetKind(str, Enum):
    """Azure scope represented by a prepared target."""

    SUBSCRIPTION = "subscription"
    RESOURCE_GROUP = "resourceGroup"


class InputStatus(str, Enum):
    """Preparation state of deployment inputs."""

    DESCRIBED = "described"
    PREPARED = "prepared"
    INVALID = "invalid"


class SubmissionMode(str, Enum):
    """Artifact form submitted to the deployment provider."""

    SOURCE = "source"
    ARM_JSON = "arm-json"


class CompilationBinding(str, Enum):
    """Strength of the link between observed and submitted compilation."""

    OBSERVED_NOT_ENFORCED = "observed-not-enforced"
    PACKAGE_ARTIFACT = "package-artifact"


class CapabilityKind(str, Enum):
    """Provider-independent capability required by prepared operations."""

    ARM_CONTROL_PLANE = "arm-control-plane"
    BICEP_COMPILER = "bicep-compiler"
    KUBECTL = "kubectl"
    ARC_PROXY = "arc-proxy"


class CapabilityStatus(str, Enum):
    """Planning-time availability of one capability."""

    AVAILABLE = "available"
    MISSING = "missing"
    UNKNOWN = "unknown"


class PlanExecutionMode(str, Enum):
    """Runtime treatment of deferred operation outputs."""

    APPLY = "apply"
    PREVIEW = "preview"


class ResourceDisposition(str, Enum):
    """How a composed resource participates in the plan."""

    APPLY = "apply"
    EXTERNAL = "external"


class PlanNotExecutableError(ValueError):
    """Raised when execution receives an invalid or describe-only plan."""

    def __init__(self, result: PlanBuildResult):
        self.result = result
        super().__init__(self.message(redacted=False))

    def message(self, *, redacted: bool) -> str:
        """Return the blocking diagnostics permitted for the output destination.

        A single problem is returned as its own text. Several are listed, up
        to `_BLOCKING_MESSAGE_LIMIT`, followed by the number not shown.
        """
        diagnostics = [
            diagnostic
            for diagnostic in self.result.diagnostics
            if diagnostic.severity is DiagnosticSeverity.ERROR
        ] or list(self.result.diagnostics)
        texts = []
        for diagnostic in diagnostics:
            if redacted:
                public = _publishable_diagnostic(diagnostic)
                text = f"{public['code']}: {public['summary']}\n{public['guidance']}\n{public['documentation']}"
            else:
                text = diagnostic.detail or diagnostic.summary
            if text not in texts:
                texts.append(text)
        if not texts:
            return "The deployment plan is not executable."
        if len(texts) == 1:
            return texts[0]
        lines = [f"The deployment plan has {len(texts)} blocking problems:"]
        for text in texts[:_BLOCKING_MESSAGE_LIMIT]:
            first, *rest = text.split("\n")
            lines.append(f"  - {first}")
            lines.extend(f"    {line}" for line in rest)
        hidden = len(texts) - _BLOCKING_MESSAGE_LIMIT
        if hidden > 0:
            lines.append(
                f"  {hidden} more not shown. `siteops plan` lists every diagnostic."
            )
        return "\n".join(lines)


_BLOCKING_MESSAGE_LIMIT = 5
_DESCRIBE_NOTE = (
    "Plan shape only. Run `siteops plan` without --describe to compile templates "
    "and check local tools."
)


class PlanValueResolutionError(ValueError):
    """Runtime failure with separate local and publishable messages."""

    def __init__(
        self, detail: str, public_message: str, *, diagnostic: ContentDiagnostic | None = None,
    ):
        self.public_message = public_message
        self.diagnostic = diagnostic
        super().__init__(detail)


def _require_text(value: str, label: str) -> None:
    if not value.strip():
        raise ValueError(f"{label} must be non-empty.")


@dataclass(frozen=True)
class OperationIdentity:
    """Logical identity that remains stable across plan details."""

    target: str
    step: str

    def __post_init__(self) -> None:
        _require_text(self.target, "Operation target")
        _require_text(self.step, "Operation step")


@dataclass(frozen=True)
class DataReference:
    """Runtime read from a prior logical operation output."""

    source: OperationIdentity
    output_path: tuple[str, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "output_path", tuple(self.output_path))
        if not self.output_path:
            raise ValueError("Data reference output path must be non-empty.")
        for segment in self.output_path:
            _require_text(segment, "Data reference output path segment")

    @classmethod
    def from_dotted_path(
        cls,
        source: OperationIdentity,
        output_path: str,
    ) -> DataReference:
        """Build a reference from the manifest's dotted output syntax."""
        return cls(source=source, output_path=tuple(output_path.split(".")))


class UnavailableDataReferenceError(ValueError):
    """A valid prior-step reference whose producer cannot execute."""

    def __init__(self, reference: DataReference, path: str):
        self.reference = reference
        super().__init__(
            f"{_value_location(path)} references step "
            f"{reference.source.step!r}, whose prior operation is "
            "unavailable."
        )


PlanScalar: TypeAlias = str | int | float | bool | None


@dataclass(frozen=True)
class LiteralValue:
    """Known scalar value."""

    value: PlanScalar

    def __post_init__(self) -> None:
        if not (
            self.value is None
            or isinstance(self.value, (str, int, float, bool))
        ):
            raise TypeError("Literal plan values must be scalar.")


@dataclass(frozen=True)
class OutputValue:
    """Value supplied entirely by a runtime data reference."""

    reference: DataReference


StringPart: TypeAlias = str | DataReference


@dataclass(frozen=True)
class InterpolatedValue:
    """String assembled from literal text and runtime data references."""

    parts: tuple[StringPart, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "parts", tuple(self.parts))
        if not self.parts:
            raise ValueError("Interpolated value must contain at least one part.")
        if not any(isinstance(part, DataReference) for part in self.parts):
            raise ValueError(
                "Interpolated value must contain a data reference."
            )


@dataclass(frozen=True)
class ListValue:
    """Ordered recursive plan values."""

    items: tuple[PlanValue, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "items", tuple(self.items))


@dataclass(frozen=True)
class MappingEntry:
    """One ordered mapping entry, including a potentially deferred key."""

    key: PlanValue
    value: PlanValue


@dataclass(frozen=True)
class MappingValue:
    """Ordered recursive mapping that can represent deferred keys."""

    entries: tuple[MappingEntry, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "entries", tuple(self.entries))


PlanValue: TypeAlias = (
    LiteralValue
    | OutputValue
    | InterpolatedValue
    | ListValue
    | MappingValue
)


def classify_plan_value(
    value: Any,
    available_sources: Mapping[str, OperationIdentity],
    path: str = "",
    *,
    unavailable_sources: Mapping[str, OperationIdentity] | None = None,
    current_source: OperationIdentity | None = None,
) -> PlanValue:
    """Classify known and runtime-deferred values recursively.

    Site expressions must already be resolved. The caller supplies only steps
    that execute before the operation being classified, so an unknown, current,
    or later step is rejected through the same boundary. So are an integer past
    Python's digit limit and a number that is not finite, since the deployment
    could not write either as JSON.
    """
    unavailable = unavailable_sources or {}
    if type(value) is int:
        limit = exceeded_digit_limit(value)
        if limit is not None:
            raise ContentError(
                f"{_value_location(path)} holds an integer with more than {limit:,} digits, which deployment cannot "
                "encode. Write it as a string.", code="content.value-not-deployable", subject="parameters",
            )
    if isinstance(value, float) and not math.isfinite(value):
        raise ContentError(
            f"{_value_location(path)} holds a number that is not finite, which deployment cannot encode. Write a "
            "finite number or a string.", code="content.value-not-deployable", subject="parameters",
        )
    if value is None or isinstance(value, (bool, int, float)):
        return LiteralValue(value)
    if isinstance(value, str):
        return _classify_plan_string(
            value,
            available_sources,
            unavailable,
            path,
            current_source,
        )
    if isinstance(value, list):
        return ListValue(
            tuple(
                classify_plan_value(
                    item,
                    available_sources,
                    f"{path}[{index}]",
                    unavailable_sources=unavailable,
                    current_source=current_source,
                )
                for index, item in enumerate(value)
            )
        )
    if isinstance(value, dict):
        entries: list[MappingEntry] = []
        for key, item in value.items():
            key_path = f"{path}.<key>" if path else "<key>"
            # Classified first, since a refused key has no text for the path of its value.
            classified_key = classify_plan_value(
                key,
                available_sources,
                key_path,
                unavailable_sources=unavailable,
                current_source=current_source,
            )
            value_path = (
                f"{path}.{key}"
                if path
                else str(key)
            )
            entries.append(
                MappingEntry(
                    key=classified_key,
                    value=classify_plan_value(
                        item,
                        available_sources,
                        value_path,
                        unavailable_sources=unavailable,
                        current_source=current_source,
                    ),
                )
            )
        return MappingValue(tuple(entries))
    raise TypeError(
        f"{_value_location(path)} has unsupported type "
        f"{type(value).__name__}."
    )


def _classify_plan_string(
    value: str,
    available_sources: Mapping[str, OperationIdentity],
    unavailable_sources: Mapping[str, OperationIdentity],
    path: str,
    current_source: OperationIdentity | None,
) -> PlanValue:
    if (
        _MALFORMED_TEMPLATE_PATTERN.search(value)
        or _SINGLE_BRACE_TEMPLATE_PATTERN.search(value)
        or _EXTRA_CLOSER_AFTER_TEMPLATE_PATTERN.search(value)
    ):
        raise ValueError(
            f"{_value_location(path)} contains a malformed template. "
            f"{_TEMPLATE_REMEDY}"
        )

    stripped = value.strip()
    full_match = STEP_OUTPUT_PATTERN.fullmatch(stripped)
    if full_match:
        return OutputValue(
            _data_reference_from_match(
                full_match,
                available_sources,
                unavailable_sources,
                path,
                current_source,
            )
        )

    matches = list(STEP_OUTPUT_PATTERN.finditer(value))
    if matches:
        parts: list[StringPart] = []
        cursor = 0
        for match in matches:
            if match.start() > cursor:
                parts.append(value[cursor:match.start()])
            parts.append(
                _data_reference_from_match(
                    match,
                    available_sources,
                    unavailable_sources,
                    path,
                    current_source,
                )
            )
            cursor = match.end()
        if cursor < len(value):
            parts.append(value[cursor:])
        remainder = STEP_OUTPUT_PATTERN.sub("", value)
        if "{{" in remainder:
            raise ValueError(
                f"{_value_location(path)} contains an unsupported or "
                f"malformed template. {_TEMPLATE_REMEDY}"
            )
        return InterpolatedValue(tuple(parts))

    if "{{" in value:
        raise ValueError(
            f"{_value_location(path)} contains an unresolved or unsupported "
            f"template. {_TEMPLATE_REMEDY}"
        )
    return LiteralValue(value)


def _data_reference_from_match(
    match: re.Match[str],
    available_sources: Mapping[str, OperationIdentity],
    unavailable_sources: Mapping[str, OperationIdentity],
    path: str,
    current_source: OperationIdentity | None,
) -> DataReference:
    step_name = match.group(1)
    if (
        current_source is not None
        and step_name == current_source.step
    ):
        raise ValueError(
            f"{_value_location(path)} cannot reference its own outputs."
        )
    source = available_sources.get(step_name)
    if source is None:
        unavailable_source = unavailable_sources.get(step_name)
        if unavailable_source is not None:
            raise UnavailableDataReferenceError(
                DataReference.from_dotted_path(
                    unavailable_source,
                    match.group(2),
                ),
                path,
            )
        raise ValueError(
            f"{_value_location(path)} references step {step_name!r}, which "
            "is not an available prior operation."
        )
    return DataReference.from_dotted_path(source, match.group(2))


def _value_location(path: str) -> str:
    return f"Plan value at {path!r}" if path else "Plan value"


def collect_data_references(value: PlanValue) -> tuple[DataReference, ...]:
    """Return unique runtime references in first-appearance order."""
    found: list[DataReference] = []

    def collect(current: PlanValue) -> None:
        if isinstance(current, OutputValue):
            if current.reference not in found:
                found.append(current.reference)
        elif isinstance(current, InterpolatedValue):
            for part in current.parts:
                if isinstance(part, DataReference) and part not in found:
                    found.append(part)
        elif isinstance(current, ListValue):
            for item in current.items:
                collect(item)
        elif isinstance(current, MappingValue):
            for entry in current.entries:
                collect(entry.key)
                collect(entry.value)

    collect(value)
    return tuple(found)


def resolve_plan_value(
    value: PlanValue,
    outputs: Mapping[OperationIdentity, Mapping[str, Any]],
    *,
    mode: PlanExecutionMode = PlanExecutionMode.APPLY,
) -> Any:
    """Resolve a prepared value from completed operation outputs."""
    if isinstance(value, LiteralValue):
        return value.value
    if isinstance(value, OutputValue):
        return _resolve_data_reference(value.reference, outputs, mode)
    if isinstance(value, InterpolatedValue):
        parts: list[str] = []
        for part in value.parts:
            if isinstance(part, str):
                parts.append(part)
                continue
            resolved = _resolve_data_reference(part, outputs, mode)
            if isinstance(resolved, (dict, list)):
                raise PlanValueResolutionError(
                    detail=(
                        "A complex operation output cannot be embedded in a "
                        "string."
                    ),
                    public_message=(
                        "A runtime output could not be used in a string."
                    ),
                )
            parts.append(str(resolved))
        return "".join(parts)
    if isinstance(value, ListValue):
        return [
            resolve_plan_value(item, outputs, mode=mode)
            for item in value.items
        ]

    resolved_mapping: dict[Any, Any] = {}
    key_sources: dict[Any, PlanValue] = {}
    for entry in value.entries:
        key = resolve_plan_value(entry.key, outputs, mode=mode)
        if not isinstance(entry.key, LiteralValue) and not isinstance(key, str):
            raise PlanValueResolutionError(
                detail=(
                    "A deferred mapping key must resolve to a string, got "
                    f"{type(key).__name__}."
                ),
                public_message=(
                    "A deferred mapping key resolved to an unsupported type."
                ),
            )
        if key in resolved_mapping:
            raise PlanValueResolutionError(
                detail=(
                    f"Two prepared mapping keys both resolve to {key!r}."
                ),
                public_message=(
                    "Deferred mapping keys resolved to the same name."
                ),
            )
        key_sources[key] = entry.key
        resolved_mapping[key] = resolve_plan_value(
            entry.value,
            outputs,
            mode=mode,
        )
    return resolved_mapping


def _resolve_data_reference(
    reference: DataReference,
    outputs: Mapping[OperationIdentity, Mapping[str, Any]],
    mode: PlanExecutionMode,
) -> Any:
    operation_outputs = outputs.get(reference.source)
    if operation_outputs is None:
        if mode is PlanExecutionMode.PREVIEW:
            return _render_data_reference(reference)
        raise PlanValueResolutionError(
            detail=(
                f"Step '{reference.source.step}' on Site "
                f"'{reference.source.target}' has no available outputs."
            ),
            public_message=(
                "A required prior-operation output is unavailable."
            ),
        )

    current: Any = operation_outputs
    for index, segment in enumerate(reference.output_path):
        if not isinstance(current, Mapping) or segment not in current:
            if mode is PlanExecutionMode.PREVIEW:
                return _render_data_reference(reference)
            raise PlanValueResolutionError(
                detail=(
                    f"Step '{reference.source.step}' on Site "
                    f"'{reference.source.target}' has no output at "
                    f"{'.'.join(reference.output_path)!r}."
                ),
                public_message=(
                    "A required prior-operation output is unavailable."
                ),
            )
        current = current[segment]
        if index == 0:
            # ARM wraps each named output as `{type, value}`. The data inside is
            # the template's own and is never unwrapped.
            current = _unwrap_arm_output(current)
    return current


def _unwrap_arm_output(value: Any) -> Any:
    if (
        isinstance(value, Mapping)
        and "type" in value
        and "value" in value
    ):
        return value["value"]
    return value


@dataclass(frozen=True)
class PlanSkipReason:
    """Typed local-private explanation for a static disposition."""

    code: SkipReasonCode
    detail: str

    def __post_init__(self) -> None:
        _require_text(self.detail, "Plan skip detail")


@dataclass(frozen=True)
class PlanDiagnostic:
    """Diagnostic with local detail and optional value-free serialized detail."""

    code: str
    severity: DiagnosticSeverity
    summary: str
    detail: str | None = None
    serialized_detail: str | None = None
    public_summary: str | None = None
    content_diagnostic: ContentDiagnostic | None = None

    def __post_init__(self) -> None:
        _require_text(self.code, "Diagnostic code")
        _require_text(self.summary, "Diagnostic summary")
        if self.detail is not None:
            _require_text(self.detail, "Diagnostic detail")
        if self.serialized_detail is not None:
            _require_text(
                self.serialized_detail,
                "Serialized diagnostic detail",
            )
        if self.public_summary is not None:
            _require_text(self.public_summary, "Public diagnostic summary")


@dataclass(frozen=True)
class CapabilityProviderIdentity:
    """Selected provider identity with an optional local executable."""

    name: str
    version: str | None
    version_provenance: VersionProvenance
    executable_path: Path | None = None

    def __post_init__(self) -> None:
        _require_text(self.name, "Capability provider name")
        if self.version is not None:
            _require_text(self.version, "Capability provider version")
        if self.executable_path is not None:
            object.__setattr__(
                self,
                "executable_path",
                Path(self.executable_path).resolve(),
            )

    @classmethod
    def from_tool(
        cls,
        tool: ToolIdentity,
    ) -> CapabilityProviderIdentity:
        """Adapt a resolved local tool into a capability provider."""
        return cls(
            name=tool.provider,
            version=tool.version,
            version_provenance=tool.version_provenance,
            executable_path=tool.resolved_path,
        )


@dataclass(frozen=True)
class PlanCapability:
    """Resolved capability and the operations that require it."""

    kind: CapabilityKind
    status: CapabilityStatus
    required_by: tuple[OperationIdentity, ...]
    provider: CapabilityProviderIdentity | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "required_by", tuple(self.required_by))
        if not self.required_by:
            raise ValueError(
                "Plan capabilities require at least one operation."
            )
        if len(self.required_by) != len(set(self.required_by)):
            raise ValueError(
                "Plan capability operation identities must be unique."
            )
        if (
            self.status is not CapabilityStatus.MISSING
            and self.provider is None
        ):
            raise ValueError(
                "Resolved plan capabilities require a provider."
            )
        if (
                self.status is CapabilityStatus.MISSING
            and self.provider is not None
        ):
            raise ValueError(
                    "Missing plan capabilities cannot carry a provider."
            )


@dataclass(frozen=True)
class ResourceIdentity:
    """Provider-shaped resource identity with declaration field names."""

    collection: str
    components: tuple[tuple[str, str], ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "components", tuple(self.components))
        _require_text(self.collection, "Resource identity collection")
        if not self.components:
            raise ValueError(
                "Resource identity must contain at least one component."
            )
        for path, value in self.components:
            _require_text(path, "Resource identity path")
            _require_text(value, "Resource identity value")


@dataclass(frozen=True)
class CompositionSource:
    """Selected parameter source and the site path that selected it."""

    path: Path
    selected_by: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", Path(self.path))
        _require_text(self.selected_by, "Composition source origin")


@dataclass(frozen=True)
class CompositionResource:
    """Applied or externally asserted composed resource."""

    identity: ResourceIdentity
    disposition: ResourceDisposition
    source: Path
    reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", Path(self.source))
        if self.disposition is ResourceDisposition.EXTERNAL:
            if self.reason is None:
                raise ValueError(
                    "External composition resources require a reason."
                )
            _require_text(self.reason, "External resource reason")
        elif self.reason is not None:
            raise ValueError(
                "Applied composition resources cannot carry an external reason."
            )


@dataclass(frozen=True)
class CompositionReference:
    """Resolved or recorded provider reference."""

    rule_id: str
    source: ResourceIdentity
    source_bindings: tuple[tuple[str, str], ...]
    target: ResourceIdentity | None
    target_member_name: str | None = None
    target_member_identity: str | None = None
    external: bool = False
    unverified_reason: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "source_bindings",
            tuple(self.source_bindings),
        )
        _require_text(self.rule_id, "Composition reference rule")
        for name, value in self.source_bindings:
            _require_text(name, "Composition reference binding name")
            _require_text(value, "Composition reference binding value")
        if self.unverified_reason is not None:
            _require_text(
                self.unverified_reason,
                "Unverified reference reason",
            )
            if self.target is not None:
                raise ValueError(
                    "Unverified composition references cannot carry a target."
                )
        elif self.target is None:
            raise ValueError(
                "Verified composition references require a target."
            )
        if (self.target_member_name is None) != (
            self.target_member_identity is None
        ):
            raise ValueError(
                "Reference target member name and identity must be paired."
            )


@dataclass(frozen=True)
class CompositionRequirement:
    """Source-local co-presence requirement."""

    identity: ResourceIdentity
    source: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "source", Path(self.source))


@dataclass(frozen=True)
class PlanComposition:
    """Effective resource composition for one target."""

    sources: tuple[CompositionSource, ...]
    resources: tuple[CompositionResource, ...]
    references: tuple[CompositionReference, ...]
    requirements: tuple[CompositionRequirement, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "sources", tuple(self.sources))
        object.__setattr__(self, "resources", tuple(self.resources))
        object.__setattr__(self, "references", tuple(self.references))
        object.__setattr__(self, "requirements", tuple(self.requirements))


@dataclass(frozen=True)
class DeploymentOperation:
    """Prepared Bicep or ARM deployment details."""

    template: Path
    input_status: InputStatus
    effective_template: Path | None = None
    parameters: MappingValue | None = None
    template_unit_key: CompilationKey | None = None
    warnings_output: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "template", Path(self.template))
        if self.effective_template is not None:
            object.__setattr__(
                self,
                "effective_template",
                Path(self.effective_template),
            )
        if self.input_status is InputStatus.PREPARED and self.parameters is None:
            raise ValueError(
                "Prepared deployment inputs require a parameter mapping."
            )

    @property
    def submission_template(self) -> Path:
        """Return the authored source or its selected executable artifact."""
        return self.effective_template or self.template


@dataclass(frozen=True)
class KubectlOperation:
    """Prepared kubectl operation details."""

    input_status: InputStatus
    operation: str
    cluster_name: PlanValue
    cluster_resource_group: PlanValue
    files: tuple[PlanValue, ...]

    def __post_init__(self) -> None:
        object.__setattr__(self, "files", tuple(self.files))
        _require_text(self.operation, "Kubectl operation")
        if not self.files:
            raise ValueError(
                "Prepared kubectl operation must contain at least one file."
            )


@dataclass(frozen=True)
class ArmTagWaitOperation:
    """Prepared ARM tag wait details."""

    input_status: InputStatus
    resource_id: PlanValue
    tag_key: PlanValue
    expected_value: PlanValue
    failure_pattern: PlanValue | None
    timeout_minutes: int
    poll_interval_seconds: int

    def __post_init__(self) -> None:
        if self.timeout_minutes <= 0:
            raise ValueError("Wait timeout must be positive.")
        if self.poll_interval_seconds <= 0:
            raise ValueError("Wait poll interval must be positive.")
        if self.poll_interval_seconds > self.timeout_minutes * 60:
            raise ValueError("Wait poll interval must not exceed its timeout.")


OperationDetails: TypeAlias = (
    DeploymentOperation | KubectlOperation | ArmTagWaitOperation
)


def _validate_operation_details(
    kind: OperationKind,
    scope: OperationScope,
    details: OperationDetails,
) -> None:
    expected_details = {
        OperationKind.DEPLOYMENT: DeploymentOperation,
        OperationKind.KUBECTL: KubectlOperation,
        OperationKind.WAIT: ArmTagWaitOperation,
    }[kind]
    if not isinstance(details, expected_details):
        raise TypeError(
            f"{kind.value} operation requires "
            f"{expected_details.__name__} details."
        )

    if kind is OperationKind.DEPLOYMENT and scope is OperationScope.TARGET:
        raise ValueError(
            "Deployment operations require an Azure deployment scope."
        )
    if kind is not OperationKind.DEPLOYMENT and scope is not OperationScope.TARGET:
        raise ValueError("Kubectl and wait operations use target scope.")


@dataclass(frozen=True)
class PlanStep:
    """Immutable authored step definition in manifest order."""

    name: str
    sequence: int
    kind: OperationKind
    scope: OperationScope
    details: OperationDetails
    condition: str | None = None

    def __post_init__(self) -> None:
        _require_text(self.name, "Plan step name")
        if self.sequence <= 0:
            raise ValueError("Plan step sequence must be positive.")
        if self.condition is not None:
            _require_text(self.condition, "Plan step condition")
        _validate_operation_details(self.kind, self.scope, self.details)


@dataclass(frozen=True)
class PreparedOperation:
    """One statically classified operation in manifest order."""

    identity: OperationIdentity
    step: PlanStep
    disposition: PlanDisposition
    details: OperationDetails
    skip_reason: PlanSkipReason | None = None
    data_references: tuple[DataReference, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "data_references",
            tuple(self.data_references),
        )
        if self.identity.step != self.step.name:
            raise ValueError(
                "Operation identity step must match its plan step."
            )
        if self.disposition is PlanDisposition.EXECUTE:
            if self.skip_reason is not None:
                raise ValueError(
                    "Executable operations cannot carry a skip reason."
                )
        elif self.skip_reason is None:
            raise ValueError(
                "Skipped or blocked operations require a typed reason."
            )
        _validate_operation_details(
            self.step.kind,
            self.step.scope,
            self.details,
        )

    @property
    def sequence(self) -> int:
        """Return the authored manifest sequence."""
        return self.step.sequence

    @property
    def kind(self) -> OperationKind:
        """Return the authored operation kind."""
        return self.step.kind

    @property
    def scope(self) -> OperationScope:
        """Return the authored operation scope."""
        return self.step.scope

    @property
    def condition(self) -> str | None:
        """Return the authored condition text."""
        return self.step.condition


@dataclass(frozen=True)
class PreparedTarget:
    """Resolved private execution target and its ordered operations.

    `features` lists the Site's `requiredFeatures`, and `changed_settings`
    holds each setting the content interface lists that the Site sets to a
    value other than its neutral one, as path and value pairs. Both are
    local detail that no publishable output carries.
    """

    name: str
    kind: TargetKind
    subscription: str
    resource_group: str | None
    location: str
    operations: tuple[PreparedOperation, ...]
    composition: PlanComposition | None = None
    diagnostics: tuple[PlanDiagnostic, ...] = ()
    features: tuple[str, ...] = ()
    changed_settings: tuple[tuple[str, Any], ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "operations", tuple(self.operations))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        object.__setattr__(self, "features", tuple(self.features))
        object.__setattr__(self, "changed_settings", tuple(self.changed_settings))
        _require_text(self.name, "Target name")
        _require_text(self.subscription, "Target subscription")
        _require_text(self.location, "Target location")
        if self.kind is TargetKind.RESOURCE_GROUP:
            if self.resource_group is None:
                raise ValueError(
                    "Resource-group targets require a resource group."
                )
            _require_text(self.resource_group, "Target resource group")
        elif self.resource_group is not None:
            raise ValueError(
                "Subscription targets cannot carry a resource group."
            )

        identities: set[OperationIdentity] = set()
        sequences: set[int] = set()
        for operation in self.operations:
            if operation.identity.target != self.name:
                raise ValueError(
                    "Operation identity target must match its prepared target."
                )
            if operation.identity in identities:
                raise ValueError(
                    f"Duplicate operation identity: {operation.identity}."
                )
            if operation.sequence in sequences:
                raise ValueError(
                    f"Duplicate operation sequence: {operation.sequence}."
                )
            identities.add(operation.identity)
            sequences.add(operation.sequence)


@dataclass(frozen=True)
class DeploymentPlan:
    """Private prepared deployment plan."""

    manifest_name: str
    source_path: Path
    intent: PlanIntent
    description: str | None
    max_parallel_sites: int
    steps: tuple[PlanStep, ...]
    targets: tuple[PreparedTarget, ...]
    template_units: tuple[PreparedTemplateUnit, ...] = ()
    capabilities: tuple[PlanCapability, ...] = ()
    submission_mode: SubmissionMode = SubmissionMode.SOURCE
    compilation_binding: CompilationBinding = (
        CompilationBinding.OBSERVED_NOT_ENFORCED
    )
    cli_selector: str | None = None
    manifest_selector: str | None = None
    composition_enabled: bool = False
    target_selection: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "source_path", Path(self.source_path))
        object.__setattr__(self, "steps", tuple(self.steps))
        object.__setattr__(self, "targets", tuple(self.targets))
        object.__setattr__(
            self,
            "template_units",
            tuple(self.template_units),
        )
        object.__setattr__(
            self,
            "capabilities",
            tuple(self.capabilities),
        )
        _require_text(self.manifest_name, "Manifest name")
        if self.max_parallel_sites < 0:
            raise ValueError("Maximum parallel sites must be non-negative.")
        if (
            self.submission_mode is SubmissionMode.SOURCE
        ) != (
            self.compilation_binding
            is CompilationBinding.OBSERVED_NOT_ENFORCED
        ):
            raise ValueError(
                "Plan submission mode and compilation binding are inconsistent."
            )
        step_names = [step.name for step in self.steps]
        if len(step_names) != len(set(step_names)):
            raise ValueError("Prepared plan step names must be unique.")
        step_sequences = [step.sequence for step in self.steps]
        if len(step_sequences) != len(set(step_sequences)):
            raise ValueError("Prepared plan step sequences must be unique.")
        known_steps = {step.name: step for step in self.steps}
        names = [target.name for target in self.targets]
        if len(names) != len(set(names)):
            raise ValueError("Prepared plan target names must be unique.")
        units = {unit.key: unit for unit in self.template_units}
        if len(units) != len(self.template_units):
            raise ValueError("Prepared template unit keys must be unique.")
        referenced_units: set[CompilationKey] = set()
        for target in self.targets:
            for operation in target.operations:
                if known_steps.get(operation.step.name) != operation.step:
                    raise ValueError(
                        "Prepared operation must use a plan step definition."
                    )
                details = operation.details
                if not isinstance(details, DeploymentOperation):
                    continue
                key = details.template_unit_key
                if key is not None:
                    if key not in units:
                        raise ValueError(
                            "Prepared deployment operation references an "
                            "unknown template unit."
                        )
                    unit = units[key]
                    if details.submission_template.resolve() != (
                        unit.identity.source.path
                    ):
                        raise ValueError(
                            "Prepared deployment operation artifact must "
                            "match its template unit source."
                        )
                    referenced_units.add(key)
                if operation.disposition is PlanDisposition.SKIP:
                    if key is not None:
                        raise ValueError(
                            "Skipped deployment operations cannot reference "
                            "a prepared template unit."
                        )
                    continue
                if (
                    operation.disposition is PlanDisposition.EXECUTE
                    and self.intent is PlanIntent.EXECUTABLE
                ):
                    if details.input_status is not InputStatus.PREPARED:
                        raise ValueError(
                            "Executable deployment operations require "
                            "prepared inputs."
                        )
                    if key is None:
                        raise ValueError(
                            "Executable deployment operations require a "
                            "prepared template unit."
                        )
        if referenced_units != set(units):
            raise ValueError(
                "Prepared template units must be referenced by plan "
                "operations."
            )
        if self.intent is PlanIntent.DESCRIBE and self.template_units:
            raise ValueError(
                "Describe plans cannot contain prepared template units."
            )
        capability_kinds = [
            capability.kind
            for capability in self.capabilities
        ]
        if len(capability_kinds) != len(set(capability_kinds)):
            raise ValueError("Plan capability kinds must be unique.")
        operation_by_identity = {
            operation.identity: operation
            for target in self.targets
            for operation in target.operations
        }
        capabilities_by_kind = {
            capability.kind: capability
            for capability in self.capabilities
        }
        for capability in self.capabilities:
            for identity in capability.required_by:
                operation = operation_by_identity.get(identity)
                if operation is None:
                    raise ValueError(
                        "Plan capability references an unknown operation."
                    )
                if operation.disposition is PlanDisposition.SKIP:
                    raise ValueError(
                        "Skipped operations cannot require capabilities."
                    )
                if capability.kind not in required_capability_kinds(
                    operation
                ):
                    raise ValueError(
                        "Plan capability does not apply to its referenced "
                        "operation."
                    )
        if self.intent is PlanIntent.EXECUTABLE:
            for operation in operation_by_identity.values():
                if operation.disposition is not PlanDisposition.EXECUTE:
                    continue
                for kind in required_capability_kinds(operation):
                    capability = capabilities_by_kind.get(kind)
                    if (
                        capability is None
                        or operation.identity
                        not in capability.required_by
                    ):
                        raise ValueError(
                            "Executable operation is missing a required "
                            "capability."
                        )
                    if (
                        kind is not CapabilityKind.ARC_PROXY
                        and capability.status
                        is not CapabilityStatus.AVAILABLE
                    ):
                        raise ValueError(
                            "Executable operation requires an available "
                            "local capability."
                        )
        if self.intent is PlanIntent.DESCRIBE and self.capabilities:
            raise ValueError(
                "Describe plans cannot contain capability preflight."
            )

    def template_unit(
        self,
        key: CompilationKey,
    ) -> PreparedTemplateUnit:
        """Return one prepared template unit by its content-addressed key."""
        for unit in self.template_units:
            if unit.key == key:
                return unit
        raise KeyError(f"Prepared template unit not found: {key!r}.")


def required_capability_kinds(
    operation: PreparedOperation,
) -> frozenset[CapabilityKind]:
    """Return the provider-independent requirements of an operation."""
    details = operation.details
    if isinstance(details, DeploymentOperation):
        try:
            template_kind = detect_template_kind(
                details.submission_template
            )
        except ValueError:
            return frozenset()
        required = {CapabilityKind.ARM_CONTROL_PLANE}
        if template_kind is TemplateKind.BICEP:
            required.add(CapabilityKind.BICEP_COMPILER)
        return frozenset(required)
    if isinstance(details, KubectlOperation):
        return frozenset(
            {
                CapabilityKind.KUBECTL,
                CapabilityKind.ARC_PROXY,
            }
        )
    return frozenset({CapabilityKind.ARM_CONTROL_PLANE})


@dataclass(frozen=True)
class PlanBuildResult:
    """Plan plus typed status and diagnostics."""

    status: PlanStatus
    executable: bool
    plan: DeploymentPlan | None
    diagnostics: tuple[PlanDiagnostic, ...] = ()
    intent: PlanIntent | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))
        if self.plan is not None:
            if self.intent is None:
                object.__setattr__(self, "intent", self.plan.intent)
            elif self.intent is not self.plan.intent:
                raise ValueError(
                    "Plan result intent must match its prepared plan."
                )
        if self.status is PlanStatus.PLANNED and self.plan is None:
            raise ValueError("A planned result requires a plan.")
        if self.status is PlanStatus.INVALID and self.executable:
            raise ValueError("An invalid plan cannot be executable.")
        if self.executable:
            if self.plan is None:
                raise ValueError("An executable result requires a plan.")
            if self.plan.intent is not PlanIntent.EXECUTABLE:
                raise ValueError(
                    "Only executable preparation can produce an executable plan."
                )
            if any(
                diagnostic.severity is DiagnosticSeverity.ERROR
                for diagnostic in self.diagnostics
            ):
                raise ValueError(
                    "An executable plan cannot carry error diagnostics."
                )


def render_plain_plan(
    result: PlanBuildResult,
    *,
    redacted: bool,
    width: int | None = None,
    warnings: Iterable[tuple[str, int]] = (),
) -> str:
    """Render the plain deployment plan deterministically.

    Authored and Site text is shown with control characters escaped. `width`
    sets the prose wrap width, defaulting to the width resolved for stdout.
    `warnings` holds the local warnings logged while the plan was prepared,
    each with the number of Sites that share it. The redacted plan omits
    them, as it omits Site detail.
    """
    if redacted:
        return _render_publishable_plan(
            _publishable_plan_document(result, __version__)
        )

    warnings = tuple(warnings)
    plan = result.plan
    if plan is None:
        lines = ["Deployment plan is unavailable."]
        for diagnostic in _distinct_local_diagnostics(result.diagnostics):
            lines.extend(_diagnostic_lines(diagnostic, indent="  "))
        lines.extend(_warning_lines(warnings, indent="  ", width=width))
        lines.append("")
        return _plain_text(lines)

    if not plan.targets:
        lines = [
            f"{terminal.WARNING} No Sites matched for manifest "
            f"'{terminal.sanitize(plan.manifest_name)}'"
        ]
        if plan.cli_selector:
            lines.append(f"  Selector: {plan.cli_selector}")
        elif plan.manifest_selector:
            lines.append(f"  Manifest selector: {plan.manifest_selector}")
        lines.extend(_warning_lines(warnings, indent="  ", width=width))
        lines.append("")
        return _plain_text(lines)

    width = terminal.line_width() if width is None else width
    lines = terminal.heading(
        f"Deployment plan: {terminal.sanitize(plan.manifest_name)}",
        blank_after=False,
    )
    if plan.cli_selector:
        lines.append(f"  Selector: {plan.cli_selector}")

    summary = _first_paragraph(plan.description or "")
    if summary:
        lines.append("")
        lines.extend(terminal.wrap(terminal.sanitize(summary), width=width))

    if plan.intent is PlanIntent.EXECUTABLE:
        binding_description = {
            CompilationBinding.OBSERVED_NOT_ENFORCED: "local compilation recorded",
            CompilationBinding.PACKAGE_ARTIFACT: "package artifact",
        }[plan.compilation_binding]
        lines.extend(
            (
                "",
                f"  Status: {result.status.value}",
                (
                    "  Executable: yes"
                    if result.executable
                    else "  Executable: no"
                ),
                f"  Submission: {plan.submission_mode.value} ({binding_description})",
            )
        )
        if not result.executable:
            lines.append(
                "  No operations will be submitted from this plan."
            )
    else:
        lines.append("")
        lines.extend(terminal.wrap(_DESCRIBE_NOTE, width=width))

    if plan.target_selection == "explicit-site":
        lines.extend(("", "  Site selection: explicit Site (replaces manifest targeting)"))
    lines.extend(("", f"  Sites ({len(plan.targets)}):"))
    for target in plan.targets:
        lines.extend((
            f"    {target.name} ({target.location})",
            f"      Subscription: {target.subscription}",
            f"      Resource group: {target.resource_group}"
            if target.kind is TargetKind.RESOURCE_GROUP else "      Scope: subscription",
        ))
        if target.features:
            lines.append(f"      Required features: {', '.join(target.features)}")
        if target.changed_settings:
            lines.append("      Settings changed from their defaults:")
            lines.extend(
                f"        {path}: {_setting_text(value)}" for path, value in target.changed_settings
            )

    presented_details: set[str] = set()
    if plan.composition_enabled:
        lines.extend(("", "  Resource composition:"))
        _render_local_composition(lines, plan.targets, presented_details)

    operations_by_step: dict[str, list[PreparedOperation]] = {}
    for target in plan.targets:
        for operation in target.operations:
            operations_by_step.setdefault(operation.step.name, []).append(
                operation
            )
    lines.extend(("", f"  Steps ({len(plan.steps)}):"))
    for step in plan.steps:
        _render_plan_step(
            lines,
            step,
            operations_by_step.get(step.name, []),
            len(plan.targets),
        )

    remaining_diagnostics = tuple(
        diagnostic for diagnostic in _distinct_local_diagnostics(result.diagnostics)
        if (diagnostic.detail or diagnostic.summary) not in presented_details
    )
    if remaining_diagnostics or warnings:
        lines.extend(("", "  Diagnostics:"))
        for diagnostic in remaining_diagnostics:
            lines.extend(_diagnostic_lines(diagnostic, indent="    "))
        lines.extend(_warning_lines(warnings, indent="    ", width=width))

    disposition_counts = {
        disposition.value: sum(
            operation.disposition is disposition
            for target in plan.targets
            for operation in target.operations
        )
        for disposition in PlanDisposition
    }
    lines.extend(("", _operation_counts(disposition_counts)))

    if len(plan.targets) > 1:
        if plan.max_parallel_sites == 1:
            lines.append("  Execution: one Site at a time")
        elif plan.max_parallel_sites == 0:
            lines.append("  Execution: all Sites at once")
        else:
            lines.append(
                f"  Execution: up to {plan.max_parallel_sites} Sites at once"
            )
    lines.append("")
    return _plain_text(lines)


def _plain_text(lines: list[str]) -> str:
    """Join rendered lines, escaping control characters a field carried in."""
    return "\n".join(terminal.sanitize(line) for line in lines) + "\n"


def _first_paragraph(text: str) -> str:
    """Return the text before the first blank line as one line of prose."""
    paragraph: list[str] = []
    for line in text.strip().split("\n"):
        if not line.strip():
            break
        paragraph.append(line.strip())
    return " ".join(paragraph)


def _diagnostic_lines(diagnostic: PlanDiagnostic, *, indent: str) -> list[str]:
    first, *rest = terminal.sanitize_lines(
        diagnostic.detail or diagnostic.summary
    )
    return [
        f"{indent}{diagnostic.severity.value.capitalize()}: {first}",
        *(f"{indent}  {line}" for line in rest),
    ]


def _warning_lines(warnings: tuple[tuple[str, int], ...], *, indent: str, width: int | None) -> list[str]:
    """Label each local warning, with the number of Sites that share it when more than one does."""
    lines = []
    for message, sites in warnings:
        label = f"Warning ({sites} Sites)" if sites > 1 else "Warning"
        lines.extend(terminal.wrap(f"{label}: {message}", indent=indent, hanging=f"{indent}  ", width=width))
    return lines


def _setting_text(value: Any) -> str:
    """Show a setting's value in JSON form, so the string "true" never reads as the boolean."""
    return json.dumps(_json_value(value), ensure_ascii=False, default=str, allow_nan=False)


def _json_value(value: Any) -> Any:
    """Return a setting's value in a form JSON holds, keeping every entry.

    A renamed setting keeps any value YAML can hold, so a mapping key that is
    not text, such as a date, becomes its text, and a number that JSON cannot
    hold, `.nan`, `.inf`, `-.inf` or an integer past Python's digit limit,
    becomes its YAML text, hexadecimal for the integer. A mapping whose
    keys then read the same, such as `2` and `"2"`, becomes a list of key and
    value pairs, where JSON tells a number from text, so no entry is lost.
    """
    if isinstance(value, Mapping):
        entries = [(_json_key(key), key, item) for key, item in value.items()]
        if len({text for text, _, _ in entries}) == len(entries):
            return {text: _json_value(item) for text, _, item in entries}
        return [[_json_scalar(key), _json_value(item)] for _, key, item in entries]
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        # JSON has no set, and a set's own order changes from run to run.
        return sorted(map(_json_value, value), key=lambda item: json.dumps(item, ensure_ascii=False, default=str))
    if isinstance(value, float) and not math.isfinite(value):
        return ".nan" if math.isnan(value) else ".inf" if value > 0 else "-.inf"
    if type(value) is int and exceeded_digit_limit(value) is not None:
        return hex(value)
    return value


def _json_scalar(key: Any) -> Any:
    """A mapping key as JSON holds it: text, a number, a boolean or null as itself, and anything else as its text."""
    key = _json_value(key)
    return key if key is None or isinstance(key, (str, bool, int, float)) else str(key)


def _json_key(key: Any) -> str:
    key = _json_scalar(key)
    if isinstance(key, str):
        return key
    return json.dumps(key)


def _distinct_local_diagnostics(diagnostics: tuple[PlanDiagnostic, ...]) -> tuple[PlanDiagnostic, ...]:
    typed_details = {
        diagnostic.detail or diagnostic.summary
        for diagnostic in diagnostics if diagnostic.content_diagnostic is not None
    }
    seen = set()
    result = []
    for diagnostic in diagnostics:
        detail = diagnostic.detail or diagnostic.summary
        if diagnostic.content_diagnostic is None and detail in typed_details:
            continue
        if detail not in seen:
            result.append(diagnostic)
            seen.add(detail)
    return tuple(result)


def _operation_counts(dispositions: Mapping[str, int]) -> str:
    """Summarize operation dispositions the same way for every plain plan."""
    execute = dispositions[PlanDisposition.EXECUTE.value]
    skip = dispositions[PlanDisposition.SKIP.value]
    blocked = dispositions[PlanDisposition.BLOCKED.value]
    parts = [f"{execute + skip + blocked} total", f"{execute} to run"]
    if skip:
        parts.append(f"{skip} skipped")
    if blocked:
        parts.append(f"{blocked} blocked")
    return "  Operations: " + ", ".join(parts)


def _render_publishable_plan(document: Mapping[str, Any]) -> str:
    """Render only fields from the allowlisted publication projection."""
    summary = document["summary"]
    dispositions = summary["dispositions"]
    composition = summary["composition"]
    lines = [
        *terminal.heading("Deployment plan"),
        f"  Status: {document['status']}",
        f"  Intent: {document['intent'] or 'unspecified'}",
        "  Executable: yes" if document["executable"] else "  Executable: no",
    ]
    if document["intent"] == PlanIntent.DESCRIBE.value:
        lines.append(f"  {_DESCRIBE_NOTE}")
    elif not document["executable"]:
        lines.append("  No operations will be submitted from this plan.")
    lines.extend(
        (
            "",
            f"  Sites: {summary['targetCount']} selected",
            _operation_counts(dispositions),
        )
    )
    if any(composition.values()):
        lines.extend(
            (
                "",
                "  Resource composition:",
                f"    Across {summary['targetCount']} Site(s): "
                f"{composition['selectedSourceCount']} selected source(s), "
                f"{composition['appliedResourceCount']} applied resource(s), "
                f"{composition['externalAssertionCount']} external assertion(s)",
                f"    {composition['verifiedReferenceCount']} verified reference(s), "
                f"{composition['recordedReferenceCount']} recorded reference(s), "
                f"{composition['requirementCount']} requirement(s)",
                "    apply semantics: only listed definitions are applied. "
                "Deselecting a set does not delete existing resources",
            )
        )
    if document["diagnostics"]:
        lines.extend(("", "  Diagnostics:"))
        lines.extend(render_diagnostics(document["diagnostics"], indent="    "))
    lines.append("")
    return _plain_text(lines)


def _render_local_composition(
    lines: list[str],
    targets: tuple[PreparedTarget, ...],
    presented_details: set[str],
) -> None:
    for target in targets:
        lines.append(f"    {target.name}:")
        if target.diagnostics:
            for diagnostic in _distinct_local_diagnostics(target.diagnostics):
                detail = diagnostic.detail or diagnostic.summary
                if detail in presented_details:
                    continue
                presented_details.add(detail)
                first, *rest = terminal.sanitize_lines(
                    detail
                )
                lines.append(f"      error: {first}")
                lines.extend(f"        {line}" for line in rest)
            continue

        composition = target.composition
        if composition is None:
            continue
        if composition.sources:
            lines.append("      sets:")
            for source in composition.sources:
                lines.append(
                    f"        {source.path.as_posix()} "
                    f"[selected by {source.selected_by}]"
                )
        else:
            lines.append("      sets: none selected")

        collections: dict[str, list[CompositionResource]] = {}
        for resource in composition.resources:
            collections.setdefault(
                resource.identity.collection,
                [],
            ).append(resource)
        for collection, resources in collections.items():
            lines.append(f"      {collection}:")
            for resource in resources:
                identity = _format_resource_identity(resource.identity)
                if resource.disposition is ResourceDisposition.APPLY:
                    lines.append(
                        f"        apply     {identity} "
                        f"({resource.source.as_posix()})"
                    )
                else:
                    lines.append(
                        f"        external  {identity} "
                        f"({resource.source.as_posix()}): {resource.reason}"
                    )

        for reference in composition.references:
            source = _format_resource_identity(reference.source)
            if reference.unverified_reason is not None:
                bindings = ", ".join(
                    f"{name}={value!r}"
                    for name, value in reference.source_bindings
                )
                binding_suffix = f" [{bindings}]" if bindings else ""
                lines.append(
                    f"      reference [{reference.rule_id}]: "
                    f"{source}{binding_suffix} recorded, not verified: "
                    f"{reference.unverified_reason}"
                )
                continue

            if reference.target is None:
                raise ValueError(
                    "Verified composition reference has no target."
                )
            target = _format_resource_identity(reference.target)
            suffix = " (external)" if reference.external else ""
            member = ""
            if reference.target_member_name is not None:
                member = (
                    f"/{reference.target_member_name}"
                    f"[key={reference.target_member_identity!r}]"
                )
            lines.append(
                f"      reference [{reference.rule_id}]: "
                f"{source} -> {target}{member}{suffix}"
            )

        for requirement in composition.requirements:
            lines.append(
                "      requires: "
                f"{_format_resource_identity(requirement.identity)} "
                f"({requirement.source.as_posix()})"
            )
        lines.append(
            "      apply semantics: only listed definitions are applied. "
            "Deselecting a set does not delete existing resources"
        )


def _render_plan_step(
    lines: list[str],
    step: PlanStep,
    operations: list[PreparedOperation],
    target_count: int,
) -> None:
    """Mark whether a step runs for the selected Sites, then show its details."""
    counts = {disposition: 0 for disposition in PlanDisposition}
    for operation in operations:
        counts[operation.disposition] += 1
    if counts[PlanDisposition.BLOCKED]:
        marker = terminal.FAILED
    elif counts[PlanDisposition.EXECUTE]:
        marker = terminal.SUCCEEDED
    else:
        marker = terminal.NOT_RUN
    states = []
    for disposition, word in (
        (PlanDisposition.SKIP, "skipped"),
        (PlanDisposition.BLOCKED, "blocked"),
    ):
        if not counts[disposition]:
            continue
        if target_count == 1:
            states.append(word)
        elif counts[disposition] == target_count:
            states.append(f"{word} for all {target_count} Sites")
        else:
            states.append(
                f"{word} for {counts[disposition]} of {target_count} Sites"
            )
    status = f": {', '.join(states)}" if states else ""
    reasons = list(dict.fromkeys(
        operation.skip_reason.detail
        for operation in operations
        if operation.skip_reason is not None
    ))

    details = step.details
    detail_indent = "         "
    if isinstance(details, KubectlOperation):
        kind = f"kubectl:{details.operation}"
        detail_lines = [
            f"cluster: {_render_plan_value(details.cluster_name)}",
            *(_render_plan_value(file_value) for file_value in details.files),
        ]
    elif isinstance(details, ArmTagWaitOperation):
        kind = "wait"
        detail_lines = [
            f"resource: {_render_plan_value(details.resource_id)}",
            f"tag: {_render_plan_value(details.tag_key)} == "
            f"{_render_plan_value(details.expected_value)}",
        ]
        if details.failure_pattern is not None:
            detail_lines.append(
                f"failurePattern: {_render_plan_value(details.failure_pattern)}"
            )
        detail_lines.append(
            f"timeout {details.timeout_minutes}m, "
            f"poll {details.poll_interval_seconds}s"
        )
    else:
        kind = step.scope.value
        detail_lines = [details.template.as_posix()]
    lines.append(f"    {marker} {step.sequence}. {step.name} ({kind}){status}")
    lines.extend(f"{detail_indent}{line}" for line in detail_lines)
    lines.extend(f"{detail_indent}Reason: {reason}" for reason in reasons)


def _format_resource_identity(identity: ResourceIdentity) -> str:
    fields = ", ".join(
        f"{path}={value!r}"
        for path, value in identity.components
    )
    return f"{identity.collection}[{fields}]"


def _render_plan_value(value: PlanValue) -> str:
    if isinstance(value, LiteralValue):
        if value.value is None:
            return "null"
        if isinstance(value.value, bool):
            return str(value.value).lower()
        return str(value.value)
    if isinstance(value, OutputValue):
        return _render_data_reference(value.reference)
    if isinstance(value, InterpolatedValue):
        return "".join(
            part if isinstance(part, str) else _render_data_reference(part)
            for part in value.parts
        )
    if isinstance(value, ListValue):
        return "[" + ", ".join(
            _render_plan_value(item) for item in value.items
        ) + "]"
    return "{" + ", ".join(
        f"{_render_plan_value(entry.key)}: "
        f"{_render_plan_value(entry.value)}"
        for entry in value.entries
    ) + "}"


def _render_data_reference(reference: DataReference) -> str:
    return (
        "{{ steps."
        f"{reference.source.step}.outputs."
        f"{'.'.join(reference.output_path)}"
        " }}"
    )


# Fixed tool names and remedies that plan and run projections both publish.
# Bicep templates compile through Azure CLI, so template compiler failures
# share one remedy.
PUBLISHABLE_CAPABILITY_SUMMARIES = CAPABILITY_SUMMARIES


def content_plan_diagnostic(issue: ContentDiagnostic) -> PlanDiagnostic:
    entry = public_entry(resolve_member(issue.code, "DeploymentPlan"), issue.subject)
    return PlanDiagnostic(
        code=issue.code, severity=DiagnosticSeverity.ERROR, summary=entry.summary,
        detail=issue.private_detail or entry.summary, content_diagnostic=issue,
    )


def _publishable_diagnostic(
    diagnostic: PlanDiagnostic,
    *, private: bool = False,
) -> dict[str, str]:
    content = diagnostic.content_diagnostic
    return public_document(
        resolve_member(diagnostic.code, "DeploymentPlan", private=private), diagnostic.severity.value,
        subject=content.subject if content else None,
        schema_field=content.schema_field if content else None,
    )


def serialize_plan(
    result: PlanBuildResult,
    projection: PlanProjection,
    *,
    engine_version: str,
) -> dict[str, Any]:
    """Build one explicit structured projection of a plan result."""
    if projection is PlanProjection.PUBLISHABLE:
        return _publishable_plan_document(result, engine_version)
    return _local_private_plan_document(result, engine_version)


def serialize_plan_json(
    result: PlanBuildResult,
    projection: PlanProjection,
    *,
    engine_version: str,
    warnings: Iterable[Mapping[str, Any]] = (),
) -> str:
    """Serialize one deterministic plan document."""
    return json.dumps(
        with_warnings(serialize_plan(
            result,
            projection,
            engine_version=engine_version,
        ), warnings),
        indent=2,
        sort_keys=True,
    )


def _plan_envelope(
    result: PlanBuildResult,
    projection: PlanProjection,
    engine_version: str,
) -> dict[str, Any]:
    return {
        "apiVersion": "siteops/v1alpha1",
        "kind": "DeploymentPlan",
        "projection": projection.value,
        "status": result.status.value,
        "executable": result.executable,
        "intent": (
            result.intent.value
            if result.intent is not None
            else None
        ),
        "engine": {
            "name": "siteops",
            "version": engine_version,
        },
    }


def _plan_summary(result: PlanBuildResult) -> dict[str, Any]:
    plan = result.plan
    targets = plan.targets if plan is not None else ()
    operations = tuple(
        operation
        for target in targets
        for operation in target.operations
    )
    compositions = tuple(
        target.composition
        for target in targets
        if target.composition is not None
    )
    return {
        "targetCount": len(targets),
        "operationCount": len(operations),
        "dispositions": {
            disposition.value: sum(
                operation.disposition is disposition
                for operation in operations
            )
            for disposition in PlanDisposition
        },
        "composition": {
            "selectedSourceCount": sum(
                len(composition.sources)
                for composition in compositions
            ),
            "appliedResourceCount": sum(
                resource.disposition is ResourceDisposition.APPLY
                for composition in compositions
                for resource in composition.resources
            ),
            "externalAssertionCount": sum(
                resource.disposition is ResourceDisposition.EXTERNAL
                for composition in compositions
                for resource in composition.resources
            ),
            "verifiedReferenceCount": sum(
                reference.unverified_reason is None
                for composition in compositions
                for reference in composition.references
            ),
            "recordedReferenceCount": sum(
                reference.unverified_reason is not None
                for composition in compositions
                for reference in composition.references
            ),
            "requirementCount": sum(
                len(composition.requirements)
                for composition in compositions
            ),
        },
        "diagnosticCount": len(result.diagnostics),
    }


def _publishable_plan_document(
    result: PlanBuildResult,
    engine_version: str,
) -> dict[str, Any]:
    document = _plan_envelope(
        result,
        PlanProjection.PUBLISHABLE,
        engine_version,
    )
    document["summary"] = _plan_summary(result)
    document["diagnostics"] = [
        _publishable_diagnostic(diagnostic)
        for diagnostic in result.diagnostics
    ]
    return document


def _local_private_plan_document(
    result: PlanBuildResult,
    engine_version: str,
) -> dict[str, Any]:
    document = _plan_envelope(
        result,
        PlanProjection.LOCAL_PRIVATE,
        engine_version,
    )
    document["summary"] = _plan_summary(result)
    document["diagnostics"] = [
        _local_diagnostic_document(diagnostic)
        for diagnostic in result.diagnostics
    ]
    if result.plan is not None:
        document["plan"] = _local_plan_document(result.plan)
    return document


def _local_diagnostic_document(
    diagnostic: PlanDiagnostic,
) -> dict[str, Any]:
    document: dict[str, Any] = _publishable_diagnostic(diagnostic, private=True)
    document["code"] = diagnostic.code
    if diagnostic.content_diagnostic is not None:
        context = diagnostic.content_diagnostic.document(private=True).get("context")
        if context:
            document["context"] = context
    return document


def _local_plan_document(plan: DeploymentPlan) -> dict[str, Any]:
    template_units = {
        unit.key: unit
        for unit in plan.template_units
    }
    document = {
        "intent": plan.intent.value,
        "manifest": {
            "name": plan.manifest_name,
            "description": plan.description,
            "sourcePath": plan.source_path.as_posix(),
            "cliSelector": plan.cli_selector,
            "manifestSelector": plan.manifest_selector,
        },
        "parallel": {
            "maxSites": plan.max_parallel_sites,
        },
        "templateUnits": [
            _local_template_unit_document(unit)
            for unit in plan.template_units
        ],
        "capabilities": [
            _local_capability_document(capability)
            for capability in plan.capabilities
        ],
        "steps": [
            _local_step_document(step)
            for step in plan.steps
        ],
        "targets": [
            _local_target_document(target, template_units)
            for target in plan.targets
        ],
    }
    if plan.target_selection is not None:
        document["manifest"]["targetSelection"] = plan.target_selection
    if plan.intent is PlanIntent.EXECUTABLE:
        document["submission"] = {
            "mode": plan.submission_mode.value,
            "compilationBinding": plan.compilation_binding.value,
        }
    return document


def _local_step_document(step: PlanStep) -> dict[str, Any]:
    return {
        "name": step.name,
        "sequence": step.sequence,
        "kind": step.kind.value,
        "scope": step.scope.value,
        "condition": step.condition,
        "details": _local_operation_details(
            step.details,
            include_parameter_descriptors=False,
        ),
    }


def _local_target_document(
    target: PreparedTarget,
    template_units: Mapping[CompilationKey, PreparedTemplateUnit],
) -> dict[str, Any]:
    return {
        "name": target.name,
        "kind": target.kind.value,
        "subscription": target.subscription,
        "resourceGroup": target.resource_group,
        "location": target.location,
        "requiredFeatures": list(target.features),
        "changedSettings": [
            {"path": path, "value": json.loads(_setting_text(value))}
            for path, value in target.changed_settings
        ],
        "operations": [
            _local_operation_document(operation, template_units)
            for operation in target.operations
        ],
        "composition": (
            _local_composition_document(target.composition)
            if target.composition is not None
            else None
        ),
        "diagnostics": [
            _local_diagnostic_document(diagnostic)
            for diagnostic in target.diagnostics
        ],
    }


def _local_operation_document(
    operation: PreparedOperation,
    template_units: Mapping[CompilationKey, PreparedTemplateUnit],
) -> dict[str, Any]:
    unit = (
        template_units.get(operation.details.template_unit_key)
        if isinstance(operation.details, DeploymentOperation)
        and operation.details.template_unit_key is not None
        else None
    )
    return {
        "identity": {
            "target": operation.identity.target,
            "step": operation.identity.step,
        },
        "sequence": operation.sequence,
        "kind": operation.kind.value,
        "scope": operation.scope.value,
        "disposition": operation.disposition.value,
        "condition": operation.condition,
        "skipReason": (
            {
                "code": operation.skip_reason.code.value,
                "detail": operation.skip_reason.detail,
            }
            if operation.skip_reason is not None
            else None
        ),
        "dataReferences": [
            _data_reference_document(reference)
            for reference in operation.data_references
        ],
        "details": _local_operation_details(
            operation.details,
            include_parameter_descriptors=True,
            template_unit=unit,
        ),
    }


def _local_operation_details(
    details: OperationDetails,
    *,
    include_parameter_descriptors: bool,
    template_unit: PreparedTemplateUnit | None = None,
) -> dict[str, Any]:
    if isinstance(details, DeploymentOperation):
        document: dict[str, Any] = {
            "type": "deployment",
            "templatePath": details.template.as_posix(),
            "inputStatus": details.input_status.value,
        }
        if details.effective_template is not None:
            document["effectiveTemplatePath"] = (
                details.effective_template.as_posix()
            )
        if include_parameter_descriptors:
            document["parameters"] = (
                _parameter_descriptors(
                    details.parameters,
                    template_unit,
                )
                if details.parameters is not None
                else []
            )
            document["valuesSerialized"] = False
            document["templateUnit"] = (
                _compilation_key_document(details.template_unit_key)
                if details.template_unit_key is not None
                else None
            )
        return document
    if isinstance(details, KubectlOperation):
        return {
            "type": "kubectl",
            "inputStatus": details.input_status.value,
            "operation": details.operation,
            "clusterName": _plan_value_descriptor(
                details.cluster_name,
                details.input_status,
            ),
            "clusterResourceGroup": _plan_value_descriptor(
                details.cluster_resource_group,
                details.input_status,
            ),
            "files": [
                _plan_value_descriptor(
                    file_value,
                    details.input_status,
                )
                for file_value in details.files
            ],
            "valuesSerialized": False,
        }
    return {
        "type": "wait",
        "inputStatus": details.input_status.value,
        "conditionType": "arm-tag",
        "resourceId": _plan_value_descriptor(
            details.resource_id,
            details.input_status,
        ),
        "tagKey": _plan_value_descriptor(
            details.tag_key,
            details.input_status,
        ),
        "expectedValue": _plan_value_descriptor(
            details.expected_value,
            details.input_status,
        ),
        "failurePattern": (
            _plan_value_descriptor(
                details.failure_pattern,
                details.input_status,
            )
            if details.failure_pattern is not None
            else None
        ),
        "timeoutMinutes": details.timeout_minutes,
        "pollIntervalSeconds": details.poll_interval_seconds,
        "valuesSerialized": False,
    }


def _parameter_descriptors(
    parameters: MappingValue,
    template_unit: PreparedTemplateUnit | None,
) -> list[dict[str, Any]]:
    schema = (
        {
            parameter.name: parameter
            for parameter in template_unit.parameters
        }
        if template_unit is not None
        else {}
    )
    descriptors: list[dict[str, Any]] = []
    for entry in parameters.entries:
        references = tuple(
            dict.fromkeys(
                (
                    *collect_data_references(entry.key),
                    *collect_data_references(entry.value),
                )
            )
        )
        name = (
            entry.key.value
            if isinstance(entry.key, LiteralValue)
            and isinstance(entry.key.value, str)
            else None
        )
        descriptors.append(
            {
                "name": name,
                "expectedType": (
                    schema[name].type
                    if name is not None and name in schema
                    else None
                ),
                "secure": (
                    schema[name].secure
                    if name is not None and name in schema
                    else None
                ),
                "hasDefault": (
                    schema[name].has_default
                    if name is not None and name in schema
                    else None
                ),
                "nullable": (
                    schema[name].nullable
                    if name is not None and name in schema
                    else None
                ),
                "required": (
                    schema[name].is_required
                    if name is not None and name in schema
                    else None
                ),
                "resolution": "deferred" if references else "known",
                "dataReferences": [
                    _data_reference_document(reference)
                    for reference in references
                ],
                "serialized": False,
            }
        )
    return descriptors


def _local_template_unit_document(
    unit: PreparedTemplateUnit,
) -> dict[str, Any]:
    identity = unit.identity
    return {
        "key": _compilation_key_document(unit.key),
        "source": {
            "path": identity.source.path.as_posix(),
            "contentDigest": identity.source.content_digest,
            "sizeBytes": identity.source.size_bytes,
        },
        "compilerDriver": (
            _tool_identity_document(identity.compiler_driver)
            if identity.compiler_driver is not None
            else None
        ),
        "compiler": (
            _tool_identity_document(identity.compiler)
            if identity.compiler is not None
            else None
        ),
        "configuration": (
            {
                "path": (
                    identity.configuration.path.as_posix()
                    if identity.configuration.path is not None
                    else None
                ),
                "contentDigest": identity.configuration.content_digest,
                "discovery": identity.configuration.discovery.value,
            }
            if identity.configuration is not None
            else None
        ),
        "dependencies": {
            "coverage": identity.dependencies.coverage.value,
            "templateHashes": list(
                identity.dependencies.template_hashes
            ),
        },
        "compiledOutputDigest": identity.compiled_output_digest,
        "outputDigestForm": identity.output_digest_form.value,
        "parameters": [
            _template_parameter_document(parameter)
            for parameter in unit.parameters
        ],
    }


def _local_capability_document(
    capability: PlanCapability,
) -> dict[str, Any]:
    return {
        "kind": capability.kind.value,
        "status": capability.status.value,
        "requiredBy": [
            {
                "target": identity.target,
                "step": identity.step,
            }
            for identity in capability.required_by
        ],
        "provider": (
            {
                "name": capability.provider.name,
                "version": capability.provider.version,
                "versionProvenance": (
                    capability.provider.version_provenance.value
                ),
                "executablePath": (
                    capability.provider.executable_path.as_posix()
                    if capability.provider.executable_path is not None
                    else None
                ),
            }
            if capability.provider is not None
            else None
        ),
    }


def _compilation_key_document(
    key: CompilationKey,
) -> dict[str, Any]:
    return {
        "sourcePath": key.source_path.as_posix(),
        "sourceContentDigest": key.source_content_digest,
        "templateKind": key.template_kind.value,
        "compilerFingerprint": key.compiler_fingerprint,
        "configurationDigest": key.configuration_digest,
        "invocation": list(key.invocation),
    }


def _tool_identity_document(tool: ToolIdentity) -> dict[str, Any]:
    return {
        "provider": tool.provider,
        "resolvedPath": tool.resolved_path.as_posix(),
        "version": tool.version,
        "versionProvenance": tool.version_provenance.value,
    }


def _template_parameter_document(
    parameter: TemplateParameter,
) -> dict[str, Any]:
    return {
        "name": parameter.name,
        "type": parameter.type,
        "secure": parameter.secure,
        "hasDefault": parameter.has_default,
        "nullable": parameter.nullable,
        "required": parameter.is_required,
    }


def _plan_value_descriptor(
    value: PlanValue,
    input_status: InputStatus,
) -> dict[str, Any]:
    references = collect_data_references(value)
    return {
        "resolution": (
            "described"
            if input_status is InputStatus.DESCRIBED
            else "deferred"
            if references
            else "known"
        ),
        "dataReferences": [
            _data_reference_document(reference)
            for reference in references
        ],
        "serialized": False,
    }


def _data_reference_document(
    reference: DataReference,
) -> dict[str, Any]:
    return {
        "source": {
            "target": reference.source.target,
            "step": reference.source.step,
        },
        "outputPath": list(reference.output_path),
    }


def _local_composition_document(
    composition: PlanComposition,
) -> dict[str, Any]:
    return {
        "sources": [
            {
                "path": source.path.as_posix(),
                "selectedBy": source.selected_by,
            }
            for source in composition.sources
        ],
        "resources": [
            {
                "identity": _resource_identity_document(resource.identity),
                "disposition": resource.disposition.value,
                "sourcePath": resource.source.as_posix(),
                "reason": resource.reason,
            }
            for resource in composition.resources
        ],
        "references": [
            {
                "rule": reference.rule_id,
                "source": _resource_identity_document(reference.source),
                "sourceBindings": [
                    {"name": name, "value": value}
                    for name, value in reference.source_bindings
                ],
                "target": (
                    _resource_identity_document(reference.target)
                    if reference.target is not None
                    else None
                ),
                "targetMember": (
                    {
                        "name": reference.target_member_name,
                        "identity": reference.target_member_identity,
                    }
                    if reference.target_member_name is not None
                    else None
                ),
                "external": reference.external,
                "unverifiedReason": reference.unverified_reason,
            }
            for reference in composition.references
        ],
        "requirements": [
            {
                "identity": _resource_identity_document(
                    requirement.identity
                ),
                "sourcePath": requirement.source.as_posix(),
            }
            for requirement in composition.requirements
        ],
    }


def _resource_identity_document(
    identity: ResourceIdentity,
) -> dict[str, Any]:
    return {
        "collection": identity.collection,
        "components": [
            {"path": path, "value": value}
            for path, value in identity.components
        ],
    }
