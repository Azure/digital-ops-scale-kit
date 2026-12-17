# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Validate the engine version range and the features shared by workspace authors and consumers."""

import re
import unicodedata
from collections.abc import Iterable, Sequence

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from siteops import name_matching
from siteops.artifacts import ArtifactError

COMPILED_TEMPLATE_FEATURE = "compiled-templates/v1"
TYPED_INPUT_MAPS_FEATURE = "typed-input-maps/v1"
STEP_REPORTS_FEATURE = "step-reports/v1"
# A package carrying the content interface document requires this feature, so
# an engine that cannot read the document refuses the package.
CONTENT_INTERFACE_FEATURE = "content-interface/v1"
CONTENT_INTERFACE_PATH = "contracts/content-interface.yaml"
SUPPORTED_FEATURES = frozenset({
    "manifest/v1",
    "composition/v1",
    "manifest-selection/v1",
    COMPILED_TEMPLATE_FEATURE,
    TYPED_INPUT_MAPS_FEATURE,
    STEP_REPORTS_FEATURE,
    CONTENT_INTERFACE_FEATURE,
})
MAX_REQUIRED_FEATURES = 64
MAX_FEATURE_LENGTH = 128
# An engine feature has no dot. A content feature adds a dotted namespace, so
# content can never claim an engine feature and a refusal names the right remedy.
ENGINE_FEATURE_PATTERN = re.compile(r"[a-z][a-z0-9-]*/v[1-9][0-9]*")
CONTENT_FEATURE_PATTERN = re.compile(r"[a-z][a-z0-9-]*(?:\.[a-z][a-z0-9-]*)+/v[1-9][0-9]*")
FEATURE_NAME_GUIDANCE = (
    "Use lowercase names that start with a letter and end in a version, such as "
    "step-reports/v1, with a dotted namespace for a content feature, such as "
    "example.widget-control/v1."
)


def is_feature_name(value: object) -> bool:
    """Whether a value is an engine or content feature name within the length limit."""
    return isinstance(value, str) and len(value) <= MAX_FEATURE_LENGTH and bool(
        ENGINE_FEATURE_PATTERN.fullmatch(value) or CONTENT_FEATURE_PATTERN.fullmatch(value)
    )


def is_content_feature(name: str) -> bool:
    """Whether a valid feature name belongs to content rather than to the engine."""
    return "." in name


def site_feature_problem(features: object) -> str | None:
    """Return why one Site file's `requiredFeatures` is malformed, or None when it is valid.

    The list holds at most 64 unique engine or content feature names. A Site's
    files together share the same bound, which the caller checks on the union.
    """
    if not isinstance(features, list):
        return "must be a list of feature names"
    if len(features) > MAX_REQUIRED_FEATURES:
        return "lists more than 64 features"
    if not all(is_feature_name(item) for item in features):
        return "lists an invalid feature name"
    if len(set(features)) != len(features):
        return "lists a feature more than once"
    return None


def unsupported_engine_features(features: Iterable[str]) -> tuple[str, ...]:
    """Return the engine features in a valid list that this engine lacks, in list order."""
    return tuple(
        feature for feature in features
        if not is_content_feature(feature) and feature not in SUPPORTED_FEATURES
    )


def feature_suggestion(feature: str, known: Iterable[str]) -> str:
    """` Did you mean <name>?` for the one known feature that a missing one misspells, or an empty string.

    A misspelling keeps every word and never changes a version, as `siteops.name_matching` defines, so a
    missing `/v2` is not offered the `/v1` it would downgrade to. Equally close features suggest none.
    """
    close = name_matching.suggestion(feature, sorted(known))
    return f" Did you mean {close}?" if close else ""


def engine_feature_advice(features: Sequence[str]) -> str:
    """The advice after naming engine features this engine lacks, starting with a space.

    A content feature written without its namespace reads as an engine feature, so without a near
    engine name the advice says a content feature has a dot before it suggests another engine.
    """
    suggestion = feature_suggestion(features[0], SUPPORTED_FEATURES) if len(features) == 1 else ""
    remove = " Remove a feature only together with the settings that need it."
    if suggestion:
        return f"{suggestion} Install the Site Ops engine that the content release names.{remove}"
    return (" A content feature's name has a namespace and a dot, such as example.widget-control/v1. Otherwise, "
            f"install the Site Ops engine that the content release names.{remove}")


def feature_inventory_problem(features: object) -> str | None:
    """Return why a required-feature list is malformed, or None when it is valid.

    Packages and Manifests share these limits: at most 64 unique, nonblank,
    printable names of at most 128 characters.
    """
    if not isinstance(features, list) or len(features) > MAX_REQUIRED_FEATURES:
        return "must be a list of at most 64 feature names"
    for item in features:
        if (
            not isinstance(item, str) or not item.strip() or len(item) > MAX_FEATURE_LENGTH
            or any(
                unicodedata.category(character).startswith("C")
                or unicodedata.category(character) in {"Zl", "Zp"}
                for character in item
            )
        ):
            return "must hold nonblank printable names of at most 128 characters"
    if len(set(features)) != len(features):
        return "must not repeat a feature"
    return None


def unsupported_features(
    required: Iterable[str],
    supported: frozenset[str] = SUPPORTED_FEATURES,
) -> tuple[str, ...]:
    """Return the required features this engine does not support, sorted."""
    return tuple(sorted(set(required) - supported))


def validate_engine_range(value: str) -> str:
    if (
        not isinstance(value, str) or not value.strip() or len(value) > 256
        or any(unicodedata.category(character).startswith("C") for character in value)
    ):
        raise ArtifactError("Workspace package text fields must be bounded and printable.")
    try:
        specifiers = SpecifierSet(value)
    except InvalidSpecifier:
        raise ArtifactError("The Site Ops compatibility range is invalid.") from None
    operators = {item.operator for item in specifiers}
    if "===" in operators or not (
        operators & {"==", "~="}
        or (operators & {">", ">="} and operators & {"<", "<="})
    ):
        raise ArtifactError("The Site Ops compatibility range must have lower and upper bounds.")
    return value


def require_engine_version(siteops_range: str, engine_version: str) -> None:
    """Require the target engine version to satisfy the bounded workspace declaration."""
    validate_engine_range(siteops_range)
    try:
        compatible = SpecifierSet(siteops_range).contains(Version(engine_version), prereleases=True)
    except (InvalidVersion, InvalidSpecifier):
        raise ArtifactError("The Site Ops compatibility declaration is invalid.") from None
    if not compatible:
        raise ArtifactError("This package requires a different Site Ops version.")
