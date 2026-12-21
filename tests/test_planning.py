# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Tests for immutable prepared plan models."""

import json
from pathlib import Path

import pytest

from siteops.compilation import (
    CompilationKey,
    DependencyCoverage,
    DependencyIdentity,
    PreparedTemplateUnit,
    SourceIdentity,
    TemplateCompilationIdentity,
    TemplateKind,
    TemplateParameter,
    VersionProvenance,
)
from siteops.planning import (
    ArmTagWaitOperation,
    CapabilityKind,
    CapabilityProviderIdentity,
    CapabilityStatus,
    CompositionReference,
    CompositionRequirement,
    CompositionResource,
    CompositionSource,
    DataReference,
    DeploymentOperation,
    DeploymentPlan,
    DiagnosticSeverity,
    InputStatus,
    InterpolatedValue,
    KubectlOperation,
    ListValue,
    LiteralValue,
    MappingEntry,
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
    PlanProjection,
    PlanSkipReason,
    PlanStatus,
    PlanStep,
    PlanValueResolutionError,
    PreparedOperation,
    PreparedTarget,
    ResourceDisposition,
    ResourceIdentity,
    SkipReasonCode,
    TargetKind,
    classify_plan_value,
    collect_data_references,
    render_plain_plan,
    resolve_plan_value,
    serialize_plan,
    serialize_plan_json,
)
from tests.diagnostic_helpers import published


def _template_unit(
    *,
    parameter: str = "connection",
    nullable: bool = False,
) -> PreparedTemplateUnit:
    source = SourceIdentity(
        path=Path("templates/main.json"),
        content_digest="source-digest",
        size_bytes=1,
    )
    key = CompilationKey(
        source_path=source.path,
        source_content_digest=source.content_digest,
        template_kind=TemplateKind.ARM_JSON,
        compiler_fingerprint="arm-json",
        configuration_digest="none",
        invocation=("read-arm-json",),
    )
    return PreparedTemplateUnit(
        key=key,
        identity=TemplateCompilationIdentity(
            source=source,
            compiler_driver=None,
            compiler=None,
            configuration=None,
            dependencies=DependencyIdentity(
                coverage=DependencyCoverage.NOT_APPLICABLE,
            ),
            compiled_output_digest=source.content_digest,
        ),
        parameters=(
            TemplateParameter(
                name=parameter,
                type="string",
                secure=False,
                has_default=False,
                nullable=nullable,
            ),
        ),
    )


def _deployment_details() -> DeploymentOperation:
    return DeploymentOperation(
        template=Path("templates/main.bicep"),
        input_status=InputStatus.DESCRIBED,
    )


def _operation(
    *,
    target: str = "munich",
    step: str = "deploy",
    sequence: int = 1,
) -> PreparedOperation:
    details = _deployment_details()
    plan_step = PlanStep(
        name=step,
        sequence=sequence,
        kind=OperationKind.DEPLOYMENT,
        scope=OperationScope.RESOURCE_GROUP,
        details=details,
    )
    return PreparedOperation(
        identity=OperationIdentity(target=target, step=step),
        step=plan_step,
        disposition=PlanDisposition.EXECUTE,
        details=details,
    )


def _target(
    *operations: PreparedOperation,
    name: str = "munich",
) -> PreparedTarget:
    return PreparedTarget(
        name=name,
        kind=TargetKind.RESOURCE_GROUP,
        subscription="sub",
        resource_group="rg-munich",
        location="eastus",
        operations=operations or (_operation(target=name),),
    )


def _tool_identity(
    *,
    provider: str = "azure-cli",
    path: Path = Path("tools/az"),
    version: str | None = "2.87.0",
) -> CapabilityProviderIdentity:
    return CapabilityProviderIdentity(
        name=provider,
        executable_path=path,
        version=version,
        version_provenance=(
            VersionProvenance.KNOWN
            if version is not None
            else VersionProvenance.UNKNOWN
        ),
    )


def test_operation_identity_uses_only_target_and_step():
    first = OperationIdentity(target="munich", step="deploy")
    second = OperationIdentity(target="munich", step="deploy")

    assert first == second
    assert hash(first) == hash(second)


@pytest.mark.parametrize(
    ("target", "step"),
    [
        ("", "deploy"),
        ("munich", ""),
        (" ", "deploy"),
        ("munich", " "),
    ],
)
def test_operation_identity_requires_non_empty_parts(target, step):
    with pytest.raises(ValueError, match="must be non-empty"):
        OperationIdentity(target=target, step=step)


def test_data_reference_preserves_logical_source_and_output_path():
    source = OperationIdentity(target="subscription-target", step="resolve")

    reference = DataReference.from_dotted_path(
        source,
        "resource.identity.id",
    )

    assert reference.source is source
    assert reference.output_path == ("resource", "identity", "id")


def test_plan_capability_requires_operations():
    with pytest.raises(ValueError, match="at least one operation"):
        PlanCapability(
            kind=CapabilityKind.ARM_CONTROL_PLANE,
            status=CapabilityStatus.UNKNOWN,
            required_by=(),
        )


def test_plan_capability_rejects_duplicate_operations():
    identity = OperationIdentity(target="munich", step="deploy")

    with pytest.raises(ValueError, match="must be unique"):
        PlanCapability(
            kind=CapabilityKind.ARM_CONTROL_PLANE,
            status=CapabilityStatus.UNKNOWN,
            required_by=(identity, identity),
        )


def test_available_plan_capability_requires_provider():
    with pytest.raises(ValueError, match="require a provider"):
        PlanCapability(
            kind=CapabilityKind.ARM_CONTROL_PLANE,
            status=CapabilityStatus.AVAILABLE,
            required_by=(
                OperationIdentity(target="munich", step="deploy"),
            ),
        )


def test_missing_plan_capability_rejects_provider():
    with pytest.raises(ValueError, match="Missing plan capabilities"):
        PlanCapability(
            kind=CapabilityKind.ARM_CONTROL_PLANE,
            status=CapabilityStatus.MISSING,
            required_by=(
                OperationIdentity(target="munich", step="deploy"),
            ),
            provider=_tool_identity(),
        )


def test_unknown_plan_capability_records_selected_provider():
    capability = PlanCapability(
        kind=CapabilityKind.ARC_PROXY,
        status=CapabilityStatus.UNKNOWN,
        required_by=(
            OperationIdentity(target="munich", step="apply"),
        ),
        provider=_tool_identity(),
    )

    assert capability.provider is not None


def test_deployment_plan_rejects_duplicate_capability_kinds():
    target = _target()
    capability = PlanCapability(
        kind=CapabilityKind.ARM_CONTROL_PLANE,
        status=CapabilityStatus.UNKNOWN,
        required_by=(target.operations[0].identity,),
        provider=_tool_identity(),
    )

    with pytest.raises(ValueError, match="kinds must be unique"):
        DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.DESCRIBE,
            description=None,
            max_parallel_sites=1,
            steps=(target.operations[0].step,),
            targets=(target,),
            capabilities=(capability, capability),
        )


def test_deployment_plan_rejects_unknown_capability_operation():
    target = _target()

    with pytest.raises(ValueError, match="unknown operation"):
        DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.DESCRIBE,
            description=None,
            max_parallel_sites=1,
            steps=(target.operations[0].step,),
            targets=(target,),
            capabilities=(
                PlanCapability(
                    kind=CapabilityKind.ARM_CONTROL_PLANE,
                    status=CapabilityStatus.UNKNOWN,
                    required_by=(
                        OperationIdentity(
                            target="other",
                            step="deploy",
                        ),
                    ),
                    provider=_tool_identity(),
                ),
            ),
        )


def test_skipped_operation_cannot_require_capability():
    operation = _operation()
    skipped = PreparedOperation(
        identity=operation.identity,
        step=operation.step,
        disposition=PlanDisposition.SKIP,
        details=operation.details,
        skip_reason=PlanSkipReason(
            code=SkipReasonCode.CONDITION_FALSE,
            detail="Condition not met.",
        ),
    )
    target = _target(skipped)

    with pytest.raises(ValueError, match="Skipped operations"):
        DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.DESCRIBE,
            description=None,
            max_parallel_sites=1,
            steps=(skipped.step,),
            targets=(target,),
            capabilities=(
                PlanCapability(
                    kind=CapabilityKind.ARM_CONTROL_PLANE,
                    status=CapabilityStatus.UNKNOWN,
                    required_by=(skipped.identity,),
                    provider=_tool_identity(),
                ),
            ),
        )


def test_describe_plan_cannot_carry_capabilities():
    target = _target()

    with pytest.raises(ValueError, match="Describe plans"):
        DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.DESCRIBE,
            description=None,
            max_parallel_sites=1,
            steps=(target.operations[0].step,),
            targets=(target,),
            capabilities=(
                PlanCapability(
                    kind=CapabilityKind.ARM_CONTROL_PLANE,
                    status=CapabilityStatus.UNKNOWN,
                    required_by=(target.operations[0].identity,),
                    provider=_tool_identity(),
                ),
            ),
        )


def test_executable_plan_requires_capability_coverage():
    unit = _template_unit()
    step = PlanStep(
        name="deploy",
        sequence=1,
        kind=OperationKind.DEPLOYMENT,
        scope=OperationScope.RESOURCE_GROUP,
        details=DeploymentOperation(
            template=unit.identity.source.path,
            input_status=InputStatus.DESCRIBED,
        ),
    )
    operation = PreparedOperation(
        identity=OperationIdentity(target="munich", step="deploy"),
        step=step,
        disposition=PlanDisposition.EXECUTE,
        details=DeploymentOperation(
            template=unit.identity.source.path,
            input_status=InputStatus.PREPARED,
            parameters=MappingValue(()),
            template_unit_key=unit.key,
        ),
    )

    with pytest.raises(ValueError, match="missing a required capability"):
        DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.EXECUTABLE,
            description=None,
            max_parallel_sites=1,
            steps=(step,),
            targets=(_target(operation),),
            template_units=(unit,),
        )


def test_executable_operation_template_matches_template_unit():
    unit = _template_unit()
    step = PlanStep(
        name="deploy",
        sequence=1,
        kind=OperationKind.DEPLOYMENT,
        scope=OperationScope.RESOURCE_GROUP,
        details=DeploymentOperation(
            template=Path("templates/other.json"),
            input_status=InputStatus.DESCRIBED,
        ),
    )
    operation = PreparedOperation(
        identity=OperationIdentity(target="munich", step="deploy"),
        step=step,
        disposition=PlanDisposition.EXECUTE,
        details=DeploymentOperation(
            template=Path("templates/other.json"),
            input_status=InputStatus.PREPARED,
            parameters=MappingValue(()),
            template_unit_key=unit.key,
        ),
    )

    with pytest.raises(ValueError, match="must match its template unit"):
        DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.EXECUTABLE,
            description=None,
            max_parallel_sites=1,
            steps=(step,),
            targets=(_target(operation),),
            template_units=(unit,),
            capabilities=(
                PlanCapability(
                    kind=CapabilityKind.ARM_CONTROL_PLANE,
                    status=CapabilityStatus.AVAILABLE,
                    required_by=(operation.identity,),
                    provider=_tool_identity(),
                ),
            ),
        )


def test_recursive_value_preserves_deferred_mapping_keys():
    source = OperationIdentity(target="munich", step="resolve")
    reference = DataReference.from_dotted_path(source, "dynamicKey")
    value = MappingValue(
        entries=(
            MappingEntry(
                key=OutputValue(reference),
                value=ListValue(
                    items=(
                        LiteralValue("prefix"),
                        InterpolatedValue(
                            parts=("value-", reference),
                        ),
                    )
                ),
            ),
        )
    )

    assert value.entries[0].key == OutputValue(reference)
    assert value.entries[0].value.items[1].parts == ("value-", reference)


def test_recursive_collections_normalize_to_immutable_tuples():
    source = OperationIdentity(target="munich", step="resolve")
    reference = DataReference(source=source, output_path=["value"])
    interpolated = InterpolatedValue(parts=["prefix-", reference])
    values = ListValue(items=[interpolated])
    mapping = MappingValue(
        entries=[MappingEntry(key=LiteralValue("key"), value=values)]
    )

    assert reference.output_path == ("value",)
    assert interpolated.parts == ("prefix-", reference)
    assert values.items == (interpolated,)
    assert mapping.entries == (
        MappingEntry(key=LiteralValue("key"), value=values),
    )


def test_literal_value_rejects_mutable_containers():
    with pytest.raises(TypeError, match="must be scalar"):
        LiteralValue({"mutable": True})


def test_interpolated_value_requires_a_data_reference():
    with pytest.raises(ValueError, match="data reference"):
        InterpolatedValue(parts=("literal-only",))


def test_classifier_distinguishes_full_and_embedded_output_references():
    source = OperationIdentity(target="munich", step="resolve")
    available = {"resolve": source}

    complete = classify_plan_value(
        "{{ steps.resolve.outputs.resource }}",
        available,
    )
    embedded = classify_plan_value(
        "prefix/{{ steps.resolve.outputs.resource.id }}/suffix",
        available,
    )

    assert complete == OutputValue(
        DataReference.from_dotted_path(source, "resource")
    )
    assert embedded == InterpolatedValue(
        (
            "prefix/",
            DataReference.from_dotted_path(source, "resource.id"),
            "/suffix",
        )
    )


def test_classifier_walks_lists_mapping_values_and_mapping_keys():
    source = OperationIdentity(target="munich", step="resolve")
    available = {"resolve": source}

    classified = classify_plan_value(
        {
            "{{ steps.resolve.outputs.key }}": [
                "{{ steps.resolve.outputs.first }}",
                {"nested": "value"},
            ]
        },
        available,
    )

    assert isinstance(classified, MappingValue)
    entry = classified.entries[0]
    assert entry.key == OutputValue(
        DataReference.from_dotted_path(source, "key")
    )
    assert isinstance(entry.value, ListValue)
    assert entry.value.items[0] == OutputValue(
        DataReference.from_dotted_path(source, "first")
    )


@pytest.mark.parametrize(
    "value",
    [
        "{{ steps.unknown.outputs.value }}",
        "{{ site.parameters.missing }}",
        "{ site.name }}",
        "{ steps.first.outputs.value }",
        "{{ steps.first.outputs.value }}}",
        "prefix {{ steps.resolve.outputs.value }",
    ],
)
def test_classifier_rejects_unavailable_or_malformed_templates(value):
    with pytest.raises(ValueError):
        classify_plan_value(value, {})


@pytest.mark.parametrize(
    ("value", "problem"),
    [
        ("PRIVATE_VALUE { site.name }}", "a malformed template"),
        (
            "{{ steps.resolve.outputs.value }} PRIVATE_VALUE {{ other }}",
            "an unsupported or malformed template",
        ),
        ("PRIVATE_VALUE {{ other }}", "an unresolved or unsupported template"),
    ],
)
def test_classifier_template_errors_name_the_location_and_never_the_value(
    value,
    problem,
):
    available = {"resolve": OperationIdentity(target="munich", step="resolve")}

    with pytest.raises(ValueError) as rejected:
        classify_plan_value(
            {"settings": {"key": value}},
            available,
            "munich.deploy.parameters",
        )

    assert str(rejected.value) == (
        "Plan value at 'munich.deploy.parameters.settings.key' contains "
        f"{problem}. Write `{{{{ site.<field> }}}}` or "
        "`{{ steps.<step>.outputs.<name> }}` with one space inside each "
        "pair of braces, and name a field the Site sets. Remove `{{` from "
        "text that is not a template."
    )


def test_classifier_rejects_later_step_reference():
    prior = OperationIdentity(target="munich", step="prior")

    with pytest.raises(ValueError, match="not an available prior operation"):
        classify_plan_value(
            "{{ steps.later.outputs.value }}",
            {"prior": prior},
        )


def test_classifier_does_not_treat_nested_rendered_data_as_a_template():
    value = "{'state': {'phase': 'succeeded'}}"

    assert classify_plan_value(value, {}) == LiteralValue(value)


def test_collect_data_references_deduplicates_in_first_appearance_order():
    source = OperationIdentity(target="munich", step="resolve")
    first = DataReference.from_dotted_path(source, "first")
    second = DataReference.from_dotted_path(source, "second")
    value = MappingValue(
        (
            MappingEntry(
                key=OutputValue(first),
                value=InterpolatedValue(("x", second, "y", first)),
            ),
        )
    )

    assert collect_data_references(value) == (first, second)


def test_resolve_plan_value_preserves_complex_whole_output():
    source = OperationIdentity(target="munich", step="resolve")
    reference = DataReference.from_dotted_path(source, "resource")
    value = OutputValue(reference)

    resolved = resolve_plan_value(
        value,
        {source: {"resource": {"id": "resource-id"}}},
    )

    assert resolved == {"id": "resource-id"}


def test_resolve_plan_value_unwraps_real_arm_output_envelopes():
    source = OperationIdentity(target="munich", step="resolve")
    outputs = {
        source: {
            "flat": {
                "type": "String",
                "value": "flat-value",
            },
            "resource": {
                "type": "Object",
                "value": {
                    "id": "resource-id",
                },
            },
        }
    }

    assert resolve_plan_value(
        OutputValue(DataReference.from_dotted_path(source, "flat")),
        outputs,
    ) == "flat-value"
    assert resolve_plan_value(
        OutputValue(DataReference.from_dotted_path(source, "resource.id")),
        outputs,
    ) == "resource-id"
    assert resolve_plan_value(
        InterpolatedValue(
            (
                "id=",
                DataReference.from_dotted_path(source, "flat"),
            )
        ),
        outputs,
    ) == "id=flat-value"


def test_resolve_plan_value_unwraps_only_the_arm_output_envelope():
    """Data inside an output keeps `type` and `value` keys, and outputs may be named `type` and `value`."""
    source = OperationIdentity(target="munich", step="resolve")
    ordinary = {"type": "Microsoft.Storage/storageAccounts", "value": "kept", "id": "resource-id"}
    outputs = {
        source: {
            "resource": {"type": "Object", "value": {"inner": ordinary}},
            "type": {"type": "String", "value": "type-output"},
            "value": {"type": "String", "value": "value-output"},
        }
    }

    def resolve(path):
        return resolve_plan_value(OutputValue(DataReference.from_dotted_path(source, path)), outputs)

    assert resolve("resource") == {"inner": ordinary}
    assert resolve("resource.inner") == ordinary
    assert resolve("resource.inner.id") == "resource-id"
    assert resolve("resource.inner.value") == "kept"
    assert resolve("type") == "type-output"
    assert resolve("value") == "value-output"


def test_resolve_plan_value_rejects_complex_embedded_output():
    source = OperationIdentity(target="munich", step="resolve")
    reference = DataReference.from_dotted_path(source, "resource")

    with pytest.raises(ValueError, match="cannot be embedded"):
        resolve_plan_value(
            InterpolatedValue(("prefix-", reference)),
            {source: {"resource": {"id": "resource-id"}}},
        )


def test_resolve_plan_value_rejects_non_string_deferred_key():
    source = OperationIdentity(target="munich", step="resolve")
    reference = DataReference.from_dotted_path(source, "key")
    value = MappingValue(
        (
            MappingEntry(
                key=OutputValue(reference),
                value=LiteralValue("value"),
            ),
        )
    )

    with pytest.raises(ValueError, match="must resolve to a string"):
        resolve_plan_value(value, {source: {"key": ["not", "text"]}})


def test_resolve_plan_value_rejects_duplicate_resolved_keys():
    source = OperationIdentity(target="munich", step="resolve")
    reference = DataReference.from_dotted_path(source, "key")
    value = MappingValue(
        (
            MappingEntry(
                key=LiteralValue("same"),
                value=LiteralValue("first"),
            ),
            MappingEntry(
                key=OutputValue(reference),
                value=LiteralValue("second"),
            ),
        )
    )

    with pytest.raises(ValueError, match="both resolve"):
        resolve_plan_value(value, {source: {"key": "same"}})


def test_resolve_plan_value_rejects_missing_output_path():
    source = OperationIdentity(target="munich", step="resolve")
    reference = DataReference.from_dotted_path(source, "missing.path")

    with pytest.raises(ValueError, match="has no output"):
        resolve_plan_value(OutputValue(reference), {source: {}})


def test_value_resolution_error_has_separate_publishable_text():
    source = OperationIdentity(target="private-site", step="private-step")
    reference = DataReference.from_dotted_path(source, "private.path")

    with pytest.raises(PlanValueResolutionError) as exc_info:
        resolve_plan_value(OutputValue(reference), {})

    assert "private-site" in str(exc_info.value)
    assert (
        exc_info.value.public_message
        == "A required prior-operation output is unavailable."
    )
    assert "private" not in exc_info.value.public_message


def test_preview_resolution_preserves_unavailable_output_reference():
    source = OperationIdentity(target="munich", step="resolve")
    reference = DataReference.from_dotted_path(source, "resource.id")

    resolved = resolve_plan_value(
        InterpolatedValue(("id=", reference)),
        {},
        mode=PlanExecutionMode.PREVIEW,
    )

    assert resolved == "id={{ steps.resolve.outputs.resource.id }}"


def test_prepared_operation_requires_matching_details():
    plan_step = PlanStep(
        name="apply",
        sequence=1,
        kind=OperationKind.KUBECTL,
        scope=OperationScope.TARGET,
        details=KubectlOperation(
            input_status=InputStatus.DESCRIBED,
            operation="apply",
            cluster_name=LiteralValue("cluster"),
            cluster_resource_group=LiteralValue("rg"),
            files=(LiteralValue("config.yaml"),),
        ),
    )
    with pytest.raises(TypeError, match="KubectlOperation"):
        PreparedOperation(
            identity=OperationIdentity(target="munich", step="apply"),
            step=plan_step,
            disposition=PlanDisposition.EXECUTE,
            details=_deployment_details(),
        )


def test_skipped_operation_requires_typed_reason():
    details = _deployment_details()
    with pytest.raises(ValueError, match="typed reason"):
        PreparedOperation(
            identity=OperationIdentity(target="munich", step="deploy"),
            step=PlanStep(
                name="deploy",
                sequence=1,
                kind=OperationKind.DEPLOYMENT,
                scope=OperationScope.RESOURCE_GROUP,
                details=details,
            ),
            disposition=PlanDisposition.SKIP,
            details=details,
        )


def test_execute_operation_rejects_skip_reason():
    details = _deployment_details()
    with pytest.raises(ValueError, match="cannot carry"):
        PreparedOperation(
            identity=OperationIdentity(target="munich", step="deploy"),
            step=PlanStep(
                name="deploy",
                sequence=1,
                kind=OperationKind.DEPLOYMENT,
                scope=OperationScope.RESOURCE_GROUP,
                details=details,
            ),
            disposition=PlanDisposition.EXECUTE,
            details=details,
            skip_reason=PlanSkipReason(
                code=SkipReasonCode.CONDITION_FALSE,
                detail="Condition did not match.",
            ),
        )


def test_non_deployment_operations_require_target_scope():
    wait = ArmTagWaitOperation(
        input_status=InputStatus.DESCRIBED,
        resource_id=LiteralValue("/resource"),
        tag_key=LiteralValue("state"),
        expected_value=LiteralValue("ready"),
        failure_pattern=None,
        timeout_minutes=5,
        poll_interval_seconds=10,
    )

    with pytest.raises(ValueError, match="target scope"):
        PlanStep(
            name="wait",
            sequence=1,
            kind=OperationKind.WAIT,
            scope=OperationScope.RESOURCE_GROUP,
            details=wait,
        )


def test_prepared_target_requires_operation_identity_to_match():
    with pytest.raises(ValueError, match="must match"):
        _target(_operation(target="seattle"))


def test_prepared_target_rejects_duplicate_operation_identity():
    operation = _operation()

    with pytest.raises(ValueError, match="Duplicate operation identity"):
        _target(operation, operation)


def test_prepared_target_rejects_duplicate_operation_sequence():
    with pytest.raises(ValueError, match="Duplicate operation sequence"):
        _target(
            _operation(step="first"),
            _operation(step="second"),
        )


def test_subscription_target_cannot_carry_resource_group():
    with pytest.raises(ValueError, match="cannot carry"):
        PreparedTarget(
            name="subscription-target",
            kind=TargetKind.SUBSCRIPTION,
            subscription="sub",
            resource_group="rg",
            location="eastus",
            operations=(),
        )


def test_subscription_target_rejects_empty_resource_group():
    with pytest.raises(ValueError, match="cannot carry"):
        PreparedTarget(
            name="subscription-target",
            kind=TargetKind.SUBSCRIPTION,
            subscription="sub",
            resource_group="",
            location="eastus",
            operations=(),
        )


def test_deployment_plan_rejects_duplicate_targets():
    target = _target()

    with pytest.raises(ValueError, match="must be unique"):
        DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.DESCRIBE,
            description=None,
            max_parallel_sites=1,
            steps=(target.operations[0].step,),
            targets=(target, target),
        )


def test_planned_result_requires_a_plan():
    with pytest.raises(ValueError, match="requires a plan"):
        PlanBuildResult(
            status=PlanStatus.PLANNED,
            executable=False,
            plan=None,
        )


def test_invalid_result_cannot_be_executable():
    with pytest.raises(ValueError, match="cannot be executable"):
        PlanBuildResult(
            status=PlanStatus.INVALID,
            executable=True,
            plan=None,
        )


def test_describe_plan_cannot_claim_executable():
    plan = DeploymentPlan(
        manifest_name="install",
        source_path=Path("manifests/install.yaml"),
        intent=PlanIntent.DESCRIBE,
        description=None,
        max_parallel_sites=1,
        steps=(_target().operations[0].step,),
        targets=(_target(),),
    )

    with pytest.raises(ValueError, match="executable preparation"):
        PlanBuildResult(
            status=PlanStatus.PLANNED,
            executable=True,
            plan=plan,
        )


def test_executable_result_rejects_error_diagnostics():
    unit = _template_unit()
    details = DeploymentOperation(
        template=unit.identity.source.path,
        input_status=InputStatus.PREPARED,
        parameters=MappingValue(()),
        template_unit_key=unit.key,
    )
    step = PlanStep(
        name="deploy",
        sequence=1,
        kind=OperationKind.DEPLOYMENT,
        scope=OperationScope.RESOURCE_GROUP,
        details=DeploymentOperation(
            template=unit.identity.source.path,
            input_status=InputStatus.DESCRIBED,
        ),
    )
    target = PreparedTarget(
        name="munich",
        kind=TargetKind.RESOURCE_GROUP,
        subscription="sub",
        resource_group="rg-munich",
        location="eastus",
        operations=(
            PreparedOperation(
                identity=OperationIdentity(
                    target="munich",
                    step="deploy",
                ),
                step=step,
                disposition=PlanDisposition.EXECUTE,
                details=details,
            ),
        ),
    )
    plan = DeploymentPlan(
        manifest_name="install",
        source_path=Path("manifests/install.yaml"),
        intent=PlanIntent.EXECUTABLE,
        description=None,
        max_parallel_sites=1,
        steps=(step,),
        targets=(target,),
        template_units=(unit,),
        capabilities=(
            PlanCapability(
                kind=CapabilityKind.ARM_CONTROL_PLANE,
                status=CapabilityStatus.AVAILABLE,
                required_by=(target.operations[0].identity,),
                provider=_tool_identity(),
            ),
        ),
    )

    with pytest.raises(ValueError, match="error diagnostics"):
        PlanBuildResult(
            status=PlanStatus.PLANNED,
            executable=True,
            plan=plan,
            diagnostics=(
                PlanDiagnostic(
                    code="plan.invalid",
                    severity=DiagnosticSeverity.ERROR,
                    summary="Plan is invalid.",
                ),
            ),
        )


def test_local_private_projection_omits_parameter_values():
    secret = "SECRET_VALUE_SENTINEL"
    unit = _template_unit(nullable=True)
    details = DeploymentOperation(
        template=unit.identity.source.path,
        input_status=InputStatus.PREPARED,
        parameters=MappingValue(
            (
                MappingEntry(
                    key=LiteralValue("connection"),
                    value=LiteralValue(secret),
                ),
            )
        ),
        template_unit_key=unit.key,
    )
    step = PlanStep(
        name="deploy",
        sequence=1,
        kind=OperationKind.DEPLOYMENT,
        scope=OperationScope.RESOURCE_GROUP,
        details=DeploymentOperation(
            template=unit.identity.source.path,
            input_status=InputStatus.DESCRIBED,
        ),
    )
    target = PreparedTarget(
        name="munich",
        kind=TargetKind.RESOURCE_GROUP,
        subscription="sub",
        resource_group="rg",
        location="eastus",
        operations=(
            PreparedOperation(
                identity=OperationIdentity(
                    target="munich",
                    step="deploy",
                ),
                step=step,
                disposition=PlanDisposition.EXECUTE,
                details=details,
            ),
        ),
    )
    provider = _tool_identity()
    result = PlanBuildResult(
        status=PlanStatus.PLANNED,
        executable=True,
        plan=DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.EXECUTABLE,
            description=None,
            max_parallel_sites=1,
            steps=(step,),
            targets=(target,),
            template_units=(unit,),
            capabilities=(
                PlanCapability(
                    kind=CapabilityKind.ARM_CONTROL_PLANE,
                    status=CapabilityStatus.AVAILABLE,
                    required_by=(target.operations[0].identity,),
                    provider=provider,
                ),
            ),
        ),
    )

    document = serialize_plan(
        result,
        PlanProjection.LOCAL_PRIVATE,
        engine_version="1.0.0b1",
    )
    encoded = serialize_plan_json(
        result,
        PlanProjection.LOCAL_PRIVATE,
        engine_version="1.0.0b1",
    )

    parameter = document["plan"]["targets"][0]["operations"][0][
        "details"
    ]["parameters"][0]
    assert parameter == {
        "name": "connection",
        "expectedType": "string",
        "secure": False,
        "hasDefault": False,
        "nullable": True,
        "required": False,
        "resolution": "known",
        "dataReferences": [],
        "serialized": False,
    }
    assert document["plan"]["templateUnits"][0]["parameters"] == [
        {
            "name": "connection",
            "type": "string",
            "secure": False,
            "hasDefault": False,
            "nullable": True,
            "required": False,
        }
    ]
    assert secret not in encoded
    assert document["projection"] == "local-private"
    assert document["intent"] == "executable"
    assert document["plan"]["submission"] == {
        "mode": "source",
        "compilationBinding": "observed-not-enforced",
    }
    assert document["plan"]["capabilities"] == [
        {
            "kind": "arm-control-plane",
            "status": "available",
            "requiredBy": [
                {
                    "target": "munich",
                    "step": "deploy",
                }
            ],
            "provider": {
                "name": "azure-cli",
                "executablePath": (
                    provider.executable_path.as_posix()
                ),
                "version": "2.87.0",
                "versionProvenance": "known",
            },
        }
    ]


def test_local_private_projection_omits_raw_diagnostic_detail():
    secret = "PRIVATE_VALUE_SENTINEL"
    result = PlanBuildResult(
        status=PlanStatus.INVALID,
        executable=False,
        plan=None,
        diagnostics=(
            PlanDiagnostic(
                code="operation-preparation.invalid",
                severity=DiagnosticSeverity.ERROR,
                summary="Operation preparation failed.",
                detail=f"Invalid value: {secret}",
            ),
        ),
    )

    encoded = serialize_plan_json(
        result,
        PlanProjection.LOCAL_PRIVATE,
        engine_version="1.0.0b1",
    )
    document = serialize_plan(
        result,
        PlanProjection.LOCAL_PRIVATE,
        engine_version="1.0.0b1",
    )

    assert secret not in encoded
    assert "detail" not in document["diagnostics"][0]


def test_local_private_projection_uses_registry_guidance_instead_of_producer_detail():
    result = PlanBuildResult(
        status=PlanStatus.INVALID,
        executable=False,
        plan=None,
        diagnostics=(
            PlanDiagnostic(
                code="subscription-target.missing",
                severity=DiagnosticSeverity.ERROR,
                summary="A required subscription target is missing.",
                detail="private detail",
                serialized_detail="Add one subscription-level site.",
            ),
        ),
    )

    document = serialize_plan(
        result,
        PlanProjection.LOCAL_PRIVATE,
        engine_version="1.0.0b1",
    )

    assert document["diagnostics"] == [published("subscription-target.missing")]
    assert "Add one subscription-level site." not in str(document)


def test_publishable_and_redacted_plain_collapse_compiler_detail():
    secret = "PRIVATE_COMPILER_DETAIL_SENTINEL"
    result = PlanBuildResult(
        status=PlanStatus.INVALID,
        executable=False,
        plan=None,
        diagnostics=(
            PlanDiagnostic(
                code="compilation.module-unavailable",
                severity=DiagnosticSeverity.ERROR,
                summary="Template compilation failed.",
                detail=f"Private module {secret} could not be restored.",
            ),
        ),
    )

    document = serialize_plan(
        result,
        PlanProjection.PUBLISHABLE,
        engine_version="1.0.0b1",
    )
    plain = render_plain_plan(result, redacted=True)

    assert document["diagnostics"] == [
        published("plan.compilation-failed")
    ]
    assert secret not in serialize_plan_json(
        result,
        PlanProjection.PUBLISHABLE,
        engine_version="1.0.0b1",
    )
    assert secret not in plain


def test_invalid_executable_plan_states_that_nothing_will_run():
    operation = _operation()
    blocked = PreparedOperation(
        identity=operation.identity,
        step=operation.step,
        disposition=PlanDisposition.BLOCKED,
        details=operation.details,
        skip_reason=PlanSkipReason(
            code=SkipReasonCode.CAPABILITY_UNAVAILABLE,
            detail="A required capability is unavailable.",
        ),
    )
    result = PlanBuildResult(
        status=PlanStatus.INVALID,
        executable=False,
        plan=DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.EXECUTABLE,
            description=None,
            max_parallel_sites=1,
            steps=(blocked.step,),
            targets=(_target(blocked),),
        ),
    )

    rendered = render_plain_plan(result, redacted=False)

    assert "Status: invalid" in rendered
    assert "Executable: no" in rendered
    assert "Submission: source (local compilation recorded)" in rendered
    assert "No operations will be submitted from this plan." in rendered
    assert "Operations: 1 total, 0 to run, 1 blocked" in rendered
    assert "    x 1. " in rendered
    assert "Reason: A required capability is unavailable." in rendered


def test_describe_plan_names_the_executable_preparation_command():
    target = _target()
    result = PlanBuildResult(
        status=PlanStatus.PLANNED,
        executable=False,
        plan=DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.DESCRIBE,
            description=None,
            max_parallel_sites=1,
            steps=(target.operations[0].step,),
            targets=(target,),
        ),
    )

    rendered = render_plain_plan(result, redacted=False, width=200)

    assert (
        "  Plan shape only. Run `siteops plan` without --describe to compile templates "
        "and check local tools.\n"
    ) in rendered
    assert " not " not in rendered


@pytest.mark.parametrize("kind", [TargetKind.RESOURCE_GROUP, TargetKind.SUBSCRIPTION])
def test_private_plan_discloses_target_scope_without_publishing_it(kind):
    target = PreparedTarget(
        name="private-site", kind=kind, subscription="private-subscription",
        resource_group="private-group" if kind is TargetKind.RESOURCE_GROUP else None,
        location="eastus", operations=(),
    )
    result = PlanBuildResult(
        status=PlanStatus.PLANNED, executable=False,
        plan=DeploymentPlan(
            manifest_name="install", source_path=Path("manifest.yaml"),
            intent=PlanIntent.DESCRIBE, description=None, max_parallel_sites=1,
            steps=(), targets=(target,),
        ),
    )
    private = render_plain_plan(result, redacted=False)
    assert "Subscription: private-subscription" in private
    if kind is TargetKind.RESOURCE_GROUP:
        assert "Resource group: private-group" in private
    else:
        assert "Scope: subscription" in private
        assert "Resource group:" not in private
    public = render_plain_plan(result, redacted=True)
    assert "private-subscription" not in public
    assert "private-group" not in public
    assert "private-site" not in public


def _site_plan(*targets: PreparedTarget) -> PlanBuildResult:
    return PlanBuildResult(
        status=PlanStatus.PLANNED, executable=False,
        plan=DeploymentPlan(
            manifest_name="install", source_path=Path("manifest.yaml"),
            intent=PlanIntent.DESCRIBE, description=None, max_parallel_sites=1,
            steps=(), targets=targets,
        ),
    )


def test_private_plan_lists_site_features_and_changed_settings_without_publishing_them():
    def target(name, **fields):
        return PreparedTarget(
            name=name, kind=TargetKind.RESOURCE_GROUP, subscription="sub", resource_group="rg",
            location="eastus", operations=(), **fields,
        )

    result = _site_plan(
        target(
            "private-site", features=("example.widget-control/v1", "example.gadget-sets/v1"),
            changed_settings=(("parameters.skipAllWidgetGrants", True), ("properties.widget.mode", "true")),
        ),
        target("quiet-site"),
        target("feature-only-site", features=("example.gadget-sets/v1",)),
    )
    assert render_plain_plan(result, redacted=False).split("  Sites (3):\n", 1)[1].split("\n\n", 1)[0] == (
        "    private-site (eastus)\n"
        "      Subscription: sub\n"
        "      Resource group: rg\n"
        "      Required features: example.widget-control/v1, example.gadget-sets/v1\n"
        "      Settings changed from their defaults:\n"
        "        parameters.skipAllWidgetGrants: true\n"
        '        properties.widget.mode: "true"\n'
        "    quiet-site (eastus)\n"
        "      Subscription: sub\n"
        "      Resource group: rg\n"
        "    feature-only-site (eastus)\n"
        "      Subscription: sub\n"
        "      Resource group: rg\n"
        "      Required features: example.gadget-sets/v1"
    )
    local = json.loads(serialize_plan_json(result, PlanProjection.LOCAL_PRIVATE, engine_version="1.0.0"))
    assert [(item["requiredFeatures"], item["changedSettings"]) for item in local["plan"]["targets"]] == [
        (["example.widget-control/v1", "example.gadget-sets/v1"], [
            {"path": "parameters.skipAllWidgetGrants", "value": True},
            {"path": "properties.widget.mode", "value": "true"},
        ]),
        ([], []),
        (["example.gadget-sets/v1"], []),
    ]
    for public in (
        serialize_plan_json(result, PlanProjection.PUBLISHABLE, engine_version="1.0.0"),
        render_plain_plan(result, redacted=True),
    ):
        assert all(text not in public for text in ("widget", "gadget", "Feature", "Settings", "skipAll"))


def test_plain_plan_lists_preparation_warnings_with_the_sites_that_share_them():
    target = PreparedTarget(
        name="private-site", kind=TargetKind.RESOURCE_GROUP, subscription="sub", resource_group="rg",
        location="eastus", operations=(),
    )
    warnings = (("A shared warning.", 3), ("One Site's warning.", 1), ("An engine warning.", 0))
    rendered = render_plain_plan(_site_plan(target), redacted=False, warnings=warnings)
    assert (
        "\n  Diagnostics:\n"
        "    Warning (3 Sites): A shared warning.\n"
        "    Warning: One Site's warning.\n"
        "    Warning: An engine warning.\n"
        "\n  Operations: 0 total, 0 to run\n"
    ) in rendered
    unavailable = PlanBuildResult(status=PlanStatus.INVALID, executable=False, plan=None)
    assert render_plain_plan(unavailable, redacted=False, warnings=warnings[:1]) == (
        "Deployment plan is unavailable.\n  Warning (3 Sites): A shared warning.\n\n"
    )
    assert "warning." not in render_plain_plan(_site_plan(target), redacted=True, warnings=warnings)


def test_local_private_projection_omits_prepared_wait_values():
    secret = "PRIVATE_WAIT_VALUE_SENTINEL"
    details = ArmTagWaitOperation(
        input_status=InputStatus.PREPARED,
        resource_id=LiteralValue(secret),
        tag_key=LiteralValue(secret),
        expected_value=LiteralValue(secret),
        failure_pattern=LiteralValue(secret),
        timeout_minutes=5,
        poll_interval_seconds=10,
    )
    step = PlanStep(
        name="wait",
        sequence=1,
        kind=OperationKind.WAIT,
        scope=OperationScope.TARGET,
        details=details,
    )
    target = PreparedTarget(
        name="munich",
        kind=TargetKind.RESOURCE_GROUP,
        subscription="sub",
        resource_group="rg",
        location="eastus",
        operations=(
            PreparedOperation(
                identity=OperationIdentity(
                    target="munich",
                    step="wait",
                ),
                step=step,
                disposition=PlanDisposition.EXECUTE,
                details=details,
            ),
        ),
    )
    result = PlanBuildResult(
        status=PlanStatus.PLANNED,
        executable=True,
        plan=DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.EXECUTABLE,
            description=None,
            max_parallel_sites=1,
            steps=(step,),
            targets=(target,),
            capabilities=(
                PlanCapability(
                    kind=CapabilityKind.ARM_CONTROL_PLANE,
                    status=CapabilityStatus.AVAILABLE,
                    required_by=(target.operations[0].identity,),
                    provider=_tool_identity(),
                ),
            ),
        ),
    )

    document = serialize_plan(
        result,
        PlanProjection.LOCAL_PRIVATE,
        engine_version="1.0.0b1",
    )
    encoded = serialize_plan_json(
        result,
        PlanProjection.LOCAL_PRIVATE,
        engine_version="1.0.0b1",
    )

    details_document = document["plan"]["targets"][0]["operations"][0][
        "details"
    ]
    assert secret not in encoded
    assert details_document["valuesSerialized"] is False
    assert details_document["expectedValue"] == {
        "resolution": "known",
        "dataReferences": [],
        "serialized": False,
    }


def test_publishable_projection_is_a_strict_allowlist():
    secret = "PRIVATE_SENTINEL"
    diagnostic_secret = "PRIVATE_DIAGNOSTIC_SENTINEL"
    unit = _template_unit(parameter=secret)
    identity = ResourceIdentity(
        collection=secret,
        components=((secret, secret),),
    )
    composition = PlanComposition(
        sources=(
            CompositionSource(
                path=Path(f"{secret}/source.yaml"),
                selected_by=secret,
            ),
        ),
        resources=(
            CompositionResource(
                identity=identity,
                disposition=ResourceDisposition.EXTERNAL,
                source=Path(f"{secret}/resource.yaml"),
                reason=secret,
            ),
        ),
        references=(
            CompositionReference(
                rule_id=secret,
                source=identity,
                source_bindings=((secret, secret),),
                target=None,
                unverified_reason=secret,
            ),
        ),
        requirements=(
            CompositionRequirement(
                identity=identity,
                source=Path(f"{secret}/requirement.yaml"),
            ),
        ),
    )
    details = DeploymentOperation(
        template=unit.identity.source.path,
        input_status=InputStatus.PREPARED,
        parameters=MappingValue(
            (
                MappingEntry(
                    key=LiteralValue(secret),
                    value=LiteralValue(secret),
                ),
            )
        ),
        template_unit_key=unit.key,
    )
    step = PlanStep(
        name=secret,
        sequence=1,
        kind=OperationKind.DEPLOYMENT,
        scope=OperationScope.RESOURCE_GROUP,
        details=details,
        condition=secret,
    )
    target = PreparedTarget(
        name=secret,
        kind=TargetKind.RESOURCE_GROUP,
        subscription=secret,
        resource_group=secret,
        location=secret,
        operations=(
            PreparedOperation(
                identity=OperationIdentity(
                    target=secret,
                    step=secret,
                ),
                step=step,
                disposition=PlanDisposition.EXECUTE,
                details=details,
            ),
        ),
        composition=composition,
        diagnostics=(
            PlanDiagnostic(
                code=diagnostic_secret,
                severity=DiagnosticSeverity.ERROR,
                summary=diagnostic_secret,
                detail=diagnostic_secret,
            ),
        ),
    )
    capability = PlanCapability(
        kind=CapabilityKind.ARM_CONTROL_PLANE,
        status=CapabilityStatus.AVAILABLE,
        required_by=(target.operations[0].identity,),
        provider=_tool_identity(
            provider=secret,
            path=Path(secret) / "az",
            version=secret,
        ),
    )
    result = PlanBuildResult(
        status=PlanStatus.INVALID,
        executable=False,
        plan=DeploymentPlan(
            manifest_name=secret,
            source_path=Path(f"{secret}/manifest.yaml"),
            intent=PlanIntent.EXECUTABLE,
            description=secret,
            max_parallel_sites=1,
            steps=(step,),
            targets=(target,),
            template_units=(unit,),
            capabilities=(capability,),
            cli_selector=secret,
            manifest_selector=secret,
            composition_enabled=True,
        ),
        diagnostics=target.diagnostics,
    )

    document = serialize_plan(
        result,
        PlanProjection.PUBLISHABLE,
        engine_version="1.0.0b1",
    )
    encoded = serialize_plan_json(
        result,
        PlanProjection.PUBLISHABLE,
        engine_version="1.0.0b1",
    )
    redacted_plain = render_plain_plan(result, redacted=True)

    assert secret not in encoded
    assert secret not in redacted_plain
    assert diagnostic_secret not in redacted_plain
    assert set(document) == {
        "apiVersion",
        "kind",
        "projection",
        "status",
        "executable",
        "intent",
        "engine",
        "summary",
        "diagnostics",
    }
    assert document["diagnostics"] == [
        published("plan.diagnostic")
    ]


@pytest.mark.parametrize("intent", list(PlanIntent))
@pytest.mark.parametrize("kind", [OperationKind.KUBECTL, OperationKind.WAIT])
@pytest.mark.parametrize("invalid", [False, True])
def test_redacted_plain_omits_authored_operation_values(intent, kind, invalid):
    secret = "PRIVATE_OPERATION_SENTINEL"
    input_status = (
        InputStatus.PREPARED
        if intent is PlanIntent.EXECUTABLE
        else InputStatus.DESCRIBED
    )
    if kind is OperationKind.KUBECTL:
        details = KubectlOperation(
            input_status=input_status,
            operation="apply",
            cluster_name=LiteralValue(secret),
            cluster_resource_group=LiteralValue(secret),
            files=(LiteralValue(f"https://{secret}/manifest.yaml"),),
        )
        kinds = (CapabilityKind.KUBECTL, CapabilityKind.ARC_PROXY)
    else:
        details = ArmTagWaitOperation(
            input_status=input_status,
            resource_id=LiteralValue(secret),
            tag_key=LiteralValue(secret),
            expected_value=LiteralValue(secret),
            failure_pattern=LiteralValue(secret),
            timeout_minutes=5,
            poll_interval_seconds=10,
        )
        kinds = (CapabilityKind.ARM_CONTROL_PLANE,)
    step = PlanStep(
        name=secret,
        sequence=1,
        kind=kind,
        scope=OperationScope.TARGET,
        details=details,
        condition=secret,
    )
    operation = PreparedOperation(
        identity=OperationIdentity(target=secret, step=secret),
        step=step,
        disposition=PlanDisposition.EXECUTE,
        details=details,
    )
    diagnostics = (
        (
            PlanDiagnostic(
                code=secret,
                severity=DiagnosticSeverity.ERROR,
                summary=secret,
                detail=secret,
            ),
        )
        if invalid
        else ()
    )
    plan = DeploymentPlan(
        manifest_name=secret,
        source_path=Path(secret) / "manifest.yaml",
        intent=intent,
        description=secret,
        max_parallel_sites=1,
        steps=(step,),
        targets=(
            PreparedTarget(
                name=secret,
                kind=TargetKind.RESOURCE_GROUP,
                subscription=secret,
                resource_group=secret,
                location=secret,
                operations=(operation,),
                diagnostics=diagnostics,
            ),
        ),
        capabilities=(
            tuple(
                PlanCapability(
                    kind=capability,
                    status=CapabilityStatus.AVAILABLE,
                    required_by=(operation.identity,),
                    provider=_tool_identity(provider=secret, version=secret),
                )
                for capability in kinds
            )
            if intent is PlanIntent.EXECUTABLE
            else ()
        ),
        cli_selector=secret,
        manifest_selector=secret,
    )
    result = PlanBuildResult(
        status=PlanStatus.INVALID if invalid else PlanStatus.PLANNED,
        executable=intent is PlanIntent.EXECUTABLE and not invalid,
        plan=plan,
        diagnostics=diagnostics,
    )

    published = render_plain_plan(result, redacted=True)
    private = render_plain_plan(result, redacted=False)
    document = serialize_plan(
        result, PlanProjection.PUBLISHABLE, engine_version="1.0.0b1"
    )

    assert secret not in published
    assert secret in private
    assert f"Status: {document['status']}" in published
    assert f"Intent: {document['intent']}" in published
    assert f"Sites: {document['summary']['targetCount']} selected" in published
    dispositions = document["summary"]["dispositions"]
    counts = (
        f"Operations: {document['summary']['operationCount']} total, "
        f"{dispositions['execute']} to run"
    )
    assert counts in published
    assert counts in private
    if invalid:
        assert "Plan processing reported a diagnostic." in published


def test_redacted_empty_plan_omits_manifest_identity():
    secret = "PRIVATE_EMPTY_MANIFEST_SENTINEL"
    result = PlanBuildResult(
        status=PlanStatus.PLANNED,
        executable=False,
        plan=DeploymentPlan(
            manifest_name=secret,
            source_path=Path(secret),
            intent=PlanIntent.DESCRIBE,
            description=secret,
            max_parallel_sites=1,
            steps=(),
            targets=(),
            cli_selector=secret,
        ),
    )

    assert secret not in render_plain_plan(result, redacted=True)
    assert secret in render_plain_plan(result, redacted=False)


def test_preview_json_is_deterministic_and_identifies_projection():
    target = _target()
    plan = DeploymentPlan(
        manifest_name="install",
        source_path=Path("manifests/install.yaml"),
        intent=PlanIntent.DESCRIBE,
        description=None,
        max_parallel_sites=1,
        steps=(target.operations[0].step,),
        targets=(target,),
    )
    result = PlanBuildResult(
        status=PlanStatus.PLANNED,
        executable=False,
        plan=plan,
    )

    first = serialize_plan_json(
        result,
        PlanProjection.PUBLISHABLE,
        engine_version="1.0.0b1",
    )
    second = serialize_plan_json(
        result,
        PlanProjection.PUBLISHABLE,
        engine_version="1.0.0b1",
    )

    assert first == second
    assert '"apiVersion": "siteops/v1alpha1"' in first
    assert '"kind": "DeploymentPlan"' in first
    assert '"intent": "describe"' in first
    assert '"projection": "publishable"' in first


def test_local_describe_plan_omits_submission_claim():
    target = _target()
    result = PlanBuildResult(
        status=PlanStatus.PLANNED,
        executable=False,
        plan=DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.DESCRIBE,
            description=None,
            max_parallel_sites=1,
            steps=(target.operations[0].step,),
            targets=(target,),
        ),
    )

    document = serialize_plan(
        result,
        PlanProjection.LOCAL_PRIVATE,
        engine_version="1.0.0b1",
    )

    assert document["intent"] == "describe"
    assert "submission" not in document["plan"]


def _skipped(operation: PreparedOperation, detail: str) -> PreparedOperation:
    return PreparedOperation(
        identity=operation.identity,
        step=operation.step,
        disposition=PlanDisposition.SKIP,
        details=operation.details,
        skip_reason=PlanSkipReason(code=SkipReasonCode.CONDITION_FALSE, detail=detail),
    )


def _gated_plan(names: tuple[str, ...]) -> PlanBuildResult:
    condition = "Condition not met: {{ site.properties.enabled }}"
    targets = []
    for name in names:
        always = _operation(target=name, step="always", sequence=1)
        gated = _operation(target=name, step="gated", sequence=2)
        targets.append(_target(
            always, gated if name == "munich" else _skipped(gated, condition), name=name,
        ))
    return PlanBuildResult(
        status=PlanStatus.PLANNED,
        executable=False,
        plan=DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.DESCRIBE,
            description=None,
            max_parallel_sites=3,
            steps=tuple(operation.step for operation in targets[0].operations),
            targets=tuple(targets),
        ),
    )


def test_plain_plan_marks_steps_run_or_skipped_across_a_fleet():
    result = _gated_plan(("munich", "seattle", "tokyo"))

    private = render_plain_plan(result, redacted=False)
    public = render_plain_plan(result, redacted=True)

    assert "    + 1. always (resourceGroup)\n" in private
    assert "    + 2. gated (resourceGroup): skipped for 2 of 3 Sites\n" in private
    assert private.count("Reason: Condition not met: {{ site.properties.enabled }}") == 1
    assert "[when:" not in private
    counts = "Operations: 6 total, 4 to run, 2 skipped"
    assert counts in private
    assert counts in public
    assert "Execution: up to 3 Sites at once" in private
    assert private.isascii() and public.isascii()


def test_local_composition_and_plan_footer_show_each_cause_once():
    from dataclasses import replace

    from siteops.diagnostics import ContentDiagnostic
    from siteops.planning import content_plan_diagnostic

    issue = ContentDiagnostic("content.invalid-type", "Private composition cause.", "composition")
    diagnostics = (
        PlanDiagnostic("composition.invalid", DiagnosticSeverity.ERROR, "Composition failed.",
                       detail=issue.private_detail),
        content_plan_diagnostic(issue),
    )
    original = _gated_plan(("munich",))
    target = replace(original.plan.targets[0], composition=PlanComposition((), (), (), ()),
                     diagnostics=diagnostics)
    plan = replace(original.plan, targets=(target,), composition_enabled=True)
    result = replace(original, status=PlanStatus.INVALID, plan=plan, diagnostics=diagnostics)
    assert render_plain_plan(result, redacted=False).count(issue.private_detail) == 1
    assert serialize_plan(result, PlanProjection.LOCAL_PRIVATE, engine_version="test")["summary"]["diagnosticCount"] == 2


def test_plain_plan_says_when_a_step_is_skipped_for_every_site():
    private = render_plain_plan(_gated_plan(("seattle", "tokyo")), redacted=False)

    assert "    - 2. gated (resourceGroup): skipped for all 2 Sites\n" in private
    assert "Operations: 4 total, 2 to run, 2 skipped" in private


def test_plain_plan_for_one_site_marks_skips_and_hides_parallelism():
    result = _gated_plan(("seattle",))

    private = render_plain_plan(result, redacted=False)

    assert "    + 1. always (resourceGroup)\n" in private
    assert "    - 2. gated (resourceGroup): skipped\n" in private
    assert "Operations: 2 total, 1 to run, 1 skipped" in private
    assert "Operations: 2 total, 1 to run, 1 skipped" in render_plain_plan(result, redacted=True)
    assert "Parallel" not in private
    assert "Execution:" not in private


def test_plain_plan_shows_the_first_description_paragraph_only():
    target = _target()
    result = PlanBuildResult(
        status=PlanStatus.PLANNED,
        executable=False,
        plan=DeploymentPlan(
            manifest_name="install",
            source_path=Path("manifests/install.yaml"),
            intent=PlanIntent.DESCRIBE,
            description=(
                "Install the platform.\nAdd optional features per Site.\n\n"
                "See samples/other/manifest.yaml for a composed example."
            ),
            max_parallel_sites=1,
            steps=(target.operations[0].step,),
            targets=(target,),
        ),
    )

    rendered = render_plain_plan(result, redacted=False, width=40)

    assert "\n  Install the platform. Add optional\n  features per Site.\n" in rendered
    assert "samples/other" not in rendered


def test_plain_plan_escapes_terminal_controls_in_authored_and_site_text():
    hostile = "\x1b[2J\x1b[31m\u202e\r"
    name = f"munich{hostile}"
    operation = _skipped(
        _operation(target=name, step=f"deploy{hostile}"), f"Condition {hostile}",
    )
    target = PreparedTarget(
        name=name,
        kind=TargetKind.RESOURCE_GROUP,
        subscription=f"sub{hostile}",
        resource_group=f"rg{hostile}",
        location=f"eastus{hostile}",
        operations=(operation,),
    )
    plan = DeploymentPlan(
        manifest_name=f"install{hostile}",
        source_path=Path("manifests/install.yaml"),
        intent=PlanIntent.DESCRIBE,
        description=f"About{hostile}",
        max_parallel_sites=1,
        steps=(operation.step,),
        targets=(target,),
        cli_selector=f"name={hostile}",
    )
    diagnostic = PlanDiagnostic(
        code="private.warning",
        severity=DiagnosticSeverity.WARNING,
        summary="Warning.",
        detail=f"First{hostile}\nSecond",
    )
    rendered = [
        render_plain_plan(
            PlanBuildResult(
                status=PlanStatus.PLANNED, executable=False, plan=plan,
                diagnostics=(diagnostic,),
            ),
            redacted=False,
        ),
        render_plain_plan(
            PlanBuildResult(
                status=PlanStatus.PLANNED, executable=False,
                plan=DeploymentPlan(
                    manifest_name=f"install{hostile}",
                    source_path=Path("manifests/install.yaml"),
                    intent=PlanIntent.DESCRIBE, description=None,
                    max_parallel_sites=1, steps=(), targets=(),
                    cli_selector=f"name={hostile}",
                ),
            ),
            redacted=False,
        ),
        render_plain_plan(
            PlanBuildResult(
                status=PlanStatus.INVALID, executable=False, plan=None,
                diagnostics=(PlanDiagnostic(
                    code="validation.failed", severity=DiagnosticSeverity.ERROR,
                    summary="Manifest validation failed.", detail=f"Bad{hostile}",
                ),),
            ),
            redacted=False,
        ),
    ]

    for text in rendered:
        assert all(character == "\n" or character.isprintable() for character in text)
        assert "\\u001b[2J" in text
    assert "\\u202e" in rendered[0]
    assert "\\u000d" in rendered[0]
    assert "    Warning: First\\u001b[2J" in rendered[0]
    assert "\n      Second\n" in rendered[0]


def _capability_error(code: str, detail: str) -> PlanDiagnostic:
    return PlanDiagnostic(
        code=code, severity=DiagnosticSeverity.ERROR, summary="Missing.", detail=detail,
    )


def _not_executable(*diagnostics: PlanDiagnostic):
    from siteops.planning import PlanNotExecutableError

    return PlanNotExecutableError(PlanBuildResult(
        status=PlanStatus.INVALID, executable=False, plan=None,
        diagnostics=diagnostics, intent=PlanIntent.EXECUTABLE,
    ))


def test_not_executable_message_lists_every_blocking_diagnostic():
    error = _not_executable(
        _capability_error("capability.arm-control-plane.missing", "Azure CLI was not found."),
        PlanDiagnostic(
            code="private.warning", severity=DiagnosticSeverity.WARNING,
            summary="Warning.", detail="Unrelated warning.",
        ),
        _capability_error("capability.arc-proxy.missing", "Install connectedk8s.\nThen rerun."),
    )

    assert error.message(redacted=False) == (
        "The deployment plan has 2 blocking problems:\n"
        "  - Azure CLI was not found.\n"
        "  - Install connectedk8s.\n"
        "    Then rerun."
    )
    published = error.message(redacted=True)
    assert "The deployment plan has 2 blocking problems:" in published
    assert "https://aka.ms/installazurecli" in published
    assert "`az extension add --name connectedk8s`" in published
    assert "Unrelated warning" not in published


def test_not_executable_message_keeps_one_diagnostic_as_its_own_text():
    error = _not_executable(_capability_error("validation.failed", "Step 'a' is invalid."))

    assert error.message(redacted=False) == "Step 'a' is invalid."
    assert error.message(redacted=True).startswith("plan.validation-failed: Manifest validation failed.")
    assert str(error) == "Step 'a' is invalid."


@pytest.mark.parametrize("code", [
    "capability.bicep-compiler.missing", "compilation.tool-missing", "compilation.tool-unavailable",
])
def test_published_bicep_compiler_failures_name_the_tool_and_fix(code):
    published = _not_executable(_capability_error(code, "Private detail.")).message(redacted=True)
    assert "plan.capability-unavailable" in published
    assert "https://aka.ms/installazurecli" in published
    assert "`az bicep install`" in published
    assert "Private detail" not in published


def test_not_executable_message_is_bounded():
    error = _not_executable(*(
        _capability_error("validation.failed", f"Problem {index}.") for index in range(7)
    ))

    lines = error.message(redacted=False).splitlines()
    assert lines[0] == "The deployment plan has 7 blocking problems:"
    assert lines[1:6] == [f"  - Problem {index}." for index in range(5)]
    assert lines[6] == "  2 more not shown. `siteops plan` lists every diagnostic."
    assert error.message(redacted=True).startswith("plan.validation-failed: Manifest validation failed.")
