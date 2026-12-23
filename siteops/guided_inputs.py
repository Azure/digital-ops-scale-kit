# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Resolve one declarative set of typed answers into an ordinary Site."""

from __future__ import annotations

import copy
import json
import re
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import date
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import yaml

from siteops import name_matching, yamlio
from siteops.artifacts import ArtifactError, open_regular_file
from siteops.cache_layout import write_new
from siteops.diagnostics import ContentError, diagnostic_from_error
from siteops.models import Site, _validate_resource
from siteops.workspace_package import MaterializedPackageBinding

if TYPE_CHECKING:
    from siteops.arm_resources import ArmResourceObservation, ArmResourceRef

_VERSION = "siteops.inputs/v1"
_MAX_YAML_BYTES = 128 * 1024
_MAX_INPUTS = 64
_TYPES = ("string", "boolean", "azureResourceId", "stringMap")
# Limits for each supplied stringMap source and for the combined map, in code points and UTF-8 bytes.
_MAP_ENTRIES = 64
_MAP_KEY_LENGTH = 256
_MAP_VALUE_LENGTH = 4096
_MAP_BYTES = 64 * 1024
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z", re.ASCII)
_ROOT_FIELDS = {"name", "subscription", "resourceGroup", "location"}
_MAPPING_FIELDS = {"labels", "parameters", "properties"}
_FIELD_KEYS = {
    "name", "type", "description", "sitePath", "required", "default", "sensitive",
    "when", "resource", "derive", "requires", "format", "maxLength", "fromResource",
}
_MISSING = object()
_RESOURCE_FACTS = {
    "Microsoft.Kubernetes/connectedClusters": frozenset({
        "connectedClusters.workloadIdentityEnabled",
        "connectedClusters.oidcIssuerAvailable",
    }),
}
# Plain text for each supported fact: the setting a read checks and the state Azure must report.
_FACT_TEXT = {
    "connectedClusters.workloadIdentityEnabled": ("workload identity", "workload identity enabled"),
    "connectedClusters.oidcIssuerAvailable": ("OIDC issuer", "an OIDC issuer"),
}
# Resource noun and command placeholder label, matching `siteops browse` suggestions.
_RESOURCE_TEXT = {
    "microsoft.kubernetes/connectedclusters": ("cluster", "Arc-cluster"),
    "microsoft.iotoperations/instances": ("instance", "AIO-instance"),
}
_OBSERVED_FIELDS = frozenset({"id", "subscription", "resourceGroup", "name", "location"})


class GuidedInputError(ContentError):
    """A guided-input validation failure with no supplied values or local paths.

    `private_message` may name a supplied input or file for output that is not
    redacted.
    """

    private_message: str | None = None


# A manifest argument that Bash, PowerShell and cmd each read as one word without quotes. Quoting differs between
# them, so a name that needs it, or a backslash that Bash reads as an escape, is shown as the placeholder.
_PLAIN_ARGUMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:+-]*")


def _unknown_input(
    name: str, declared: list[str], source: str, replacements: Mapping[str, str | None] | None = None,
    manifest: str | None = None,
) -> GuidedInputError:
    """Refuse an unknown input name, suggesting a declared one only for a misspelling of it.

    A renamed setting's old name suggests only the input for its replacement.
    Otherwise a shortened or reworded name gets the list command, for
    `manifest` as the command received it, since the words it leaves out can
    name a broader or more destructive input, and two to four equally close
    names are all offered.
    """
    error = GuidedInputError(
        f"{source} contain an unknown input name.", code="content.unknown-field", subject="inputs",
    )
    if replacements is not None and name in replacements:
        replacement = replacements[name]
        found = [replacement] if replacement else []
    else:
        found = name_matching.choices(name_matching.matches(name, declared))
    if len(found) == 1:
        hint = f"Did you mean '{found[0]}'?"
    elif found:
        listed = ", ".join(f"'{item}'" for item in found)
        hint = f"Did you mean one of: {listed}?"
    else:
        shown = manifest if manifest and _PLAIN_ARGUMENT.fullmatch(manifest) else "MANIFEST"
        hint = f"Run `siteops inputs {shown}` with the options that chose the content to list the declared inputs."
    error.private_message = f"{source} contain an unknown input '{name}'. {hint}"
    return error


def _join_words(items: list[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


class ResourceInputError(GuidedInputError):
    """A value-safe input error with a stable resource observation code."""

    def __init__(self, category: str, message: str):
        if category not in {
            "invalid-id", "type-mismatch", "subscription-mismatch", "resource-group-mismatch",
            "conflict", "requirement-unmet", "requirement-unverified",
            "invalid-observation",
        }:
            raise ValueError("Unsupported resource input failure category.")
        self.code = f"inputs.resource.{category}"
        super().__init__(f"{self.code}: {message}")


def contract_path(manifest_path: Path) -> Path:
    """Choose one manifest-specific sidecar without inspecting the filesystem."""
    if manifest_path.suffix not in {".yaml", ".yml"}:
        raise GuidedInputError("The manifest must have a .yaml or .yml filename.")
    if manifest_path.stem == "manifest":
        return manifest_path.with_name("inputs.yaml")
    return manifest_path.with_name(f"{manifest_path.stem}.inputs.yaml")


def _file_error(message: str, path: Path, code: str | None = None) -> GuidedInputError:
    """Refuse a file, naming its path only in private detail."""
    error = GuidedInputError(message, code=code, subject="inputs", source=path)
    error.private_message = f"{message} See {path}."
    return error


@contextmanager
def naming_file(path: Path, *, subject: str) -> Iterator[None]:
    """Attach the absolute `path` to any refusal of the file, whichever reader raised it, in private detail only."""
    try:
        yield
    except ContentError as error:
        detail = getattr(error, "private_message", None) or str(error)
        error.private_message = detail if str(path) in detail else f"{detail} See {path}."
        error.diagnostic = diagnostic_from_error(error, subject=subject, source=path)
        raise


def _read_yaml(path: Path, *, label: str) -> Any:
    if not path.exists() and not path.is_symlink():
        raise _file_error(f"{label} was not found.", path, "content.file-missing")
    with open_regular_file(path) as stream:
        raw = stream.read(_MAX_YAML_BYTES + 1)
    if len(raw) > _MAX_YAML_BYTES:
        raise _file_error(f"{label} exceeds the 128 KiB YAML limit.", path)
    try:
        return yamlio.load_bounded(raw.decode("utf-8"))
    except (UnicodeError, yaml.YAMLError, RecursionError) as error:
        message = (
            f"{label} contains a duplicate YAML key." if isinstance(error, yamlio.DuplicateKeyError)
            else f"{label} must be valid UTF-8 YAML within structural limits."
        )
        refused = GuidedInputError(message, diagnostic=diagnostic_from_error(error, subject="inputs", source=path))
        line, problem = refused.diagnostic.line, getattr(error, "problem", None)
        detail = f" {error}" if isinstance(error, yamlio.YamlStructureLimitError) else (
            f" The parser {str(problem).rstrip('.')}." if problem else ""
        )
        refused.private_message = f"{message}{detail} See {path}{f', line {line}' if line else ''}."
        raise refused from error


def _read_operator_yaml(path: Path, *, label: str) -> Any:
    try:
        return _read_yaml(path, label=label)
    except (ArtifactError, OSError) as error:
        raise _file_error(
            f"{label} could not be read. It must be a regular file, not a link or a directory, that you can open.", path,
            "content.file-unreadable",
        ) from error


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GuidedInputError(f"{label} must be a mapping.", code="content.invalid-type", subject="inputs")
    if any(not isinstance(key, str) for key in value):
        raise GuidedInputError(f"{label} must have string keys.", code="content.invalid-type", subject="inputs")
    return value


def _shape(value: dict[str, Any], *, allowed: set[str], required: set[str], label: str) -> None:
    if value.keys() - allowed:
        raise GuidedInputError(f"{label} contains an unknown key.", code="content.unknown-field", subject="inputs")
    if required - value.keys():
        raise GuidedInputError(
            f"{label} is missing a required key.", code="content.required-field-missing", subject="inputs",
        )


def _site_defaults(value: Any) -> dict[str, Any]:
    defaults = _mapping(value, "siteDefaults")
    _shape(defaults, allowed=_MAPPING_FIELDS, required=set(), label="siteDefaults")
    for name, content in defaults.items():
        _mapping(content, f"siteDefaults.{name}")
    pending = [defaults]
    while pending:
        item = pending.pop()
        if isinstance(item, dict):
            _mapping(item, "siteDefaults nested mapping")
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
        elif item is not None and type(item) not in (str, int, float, bool):
            raise GuidedInputError("siteDefaults contains an unsupported YAML value.")
    return defaults


def _typed_value(value: Any, kind: str, label: str, *, required: bool) -> None:
    if kind == "string":
        if not isinstance(value, str):
            raise GuidedInputError(f"{label} must be a string.")
        if required and not value.strip():
            raise GuidedInputError(f"{label} is required and must be a nonempty string.")
    elif kind == "boolean" and type(value) is not bool:
        raise GuidedInputError(f"{label} must be a boolean (true or false).")
    elif kind == "azureResourceId" and (
        not isinstance(value, str) or not value.strip()
    ):
        raise GuidedInputError(f"{label} must be one nonempty ARM resource ID.")


def _map_key(key: Any, label: str) -> None:
    """Check one stringMap key before any message can name it.

    Printable keys exclude Unicode control, format, surrogate, private use and
    unassigned characters, and line and paragraph separators.
    """
    if not isinstance(key, str):
        raise GuidedInputError(f"{label} keys must be text. Quote each key in YAML.")
    if not 1 <= len(key) <= _MAP_KEY_LENGTH or any(
        unicodedata.category(character)[0] == "C"
        or unicodedata.category(character) in ("Zl", "Zp")
        for character in key
    ):
        raise GuidedInputError(
            f"{label} keys must be printable text of 1 to {_MAP_KEY_LENGTH} characters."
        )


def _map_entry_error(label: str, key: str, problem: str) -> GuidedInputError:
    """Name the input publicly and its checked key only in private detail, never the value."""
    error = GuidedInputError(f"{label} has a value that {problem}")
    error.private_message = f"{label} key '{key}' has a value that {problem}"
    return error


def _string_map(value: Any, label: str) -> None:
    """Check one supplied stringMap source, or the combined map, against its limits."""
    if not isinstance(value, Mapping):
        raise GuidedInputError(f"{label} must be a mapping of string keys to string values.")
    if len(value) > _MAP_ENTRIES:
        raise GuidedInputError(f"{label} exceeds its limit of {_MAP_ENTRIES} entries.")
    size = 0
    for key, item in value.items():
        _map_key(key, label)
        if isinstance(item, Mapping):
            raise _map_entry_error(
                label, key, "is a mapping. Write each setting as one dotted key with a quoted value.",
            )
        if type(item) is not str:
            raise _map_entry_error(label, key, "is not a string. Quote each value in YAML.")
        if len(item) > _MAP_VALUE_LENGTH:
            raise _map_entry_error(label, key, "is longer than 4,096 characters.")
        try:
            size += len(key.encode("utf-8")) + len(item.encode("utf-8"))
        except UnicodeEncodeError:
            raise _map_entry_error(label, key, "is not valid Unicode text.") from None
    if size > _MAP_BYTES:
        raise GuidedInputError(f"{label} exceeds its 64 KiB limit for keys and values.")


def _site_path(value: Any) -> tuple[str, ...]:
    if not isinstance(value, str):
        raise GuidedInputError("Input sitePath must be a dotted Site field.")
    try:
        size = len(value.encode("ascii"))
    except UnicodeEncodeError:
        raise GuidedInputError("Input sitePath must use ASCII identifiers.") from None
    if size > 256:
        raise GuidedInputError("Input sitePath exceeds the 256-byte limit.")
    parts = tuple(value.split("."))
    if (
        parts[0] in _ROOT_FIELDS and len(parts) == 1
        or parts[0] == "labels" and len(parts) == 2
        or parts[0] in {"parameters", "properties"} and len(parts) >= 2
    ) and len(parts) <= 8 and all(
        len(part) <= 64 and _IDENTIFIER.fullmatch(part) for part in parts
    ):
        return parts
    raise GuidedInputError(
        "Input sitePath must name a supported Site field with at most "
        "8 segments of 64 characters, without indexes or wildcards."
    )


@dataclass(frozen=True)
class InputCondition:
    input: str
    equals: str | bool


@dataclass(frozen=True)
class ResourceRequirement:
    fact: str
    description: str
    when: InputCondition | None = None


@dataclass(frozen=True)
class ResourceLink:
    """A closed relationship from one earlier resource input."""

    input: str
    field: str


@dataclass(frozen=True)
class ResourceBinding:
    resource_type: str
    api_version: str
    derive: tuple[tuple[str, str], ...]
    subscription: str | None = None
    requires: tuple[ResourceRequirement, ...] = ()
    from_resource: ResourceLink | None = None


@dataclass(frozen=True)
class InputField:
    name: str
    type: str
    description: str
    site_path: tuple[str, ...] | None
    required: bool
    sensitive: bool
    default: str | bool | object = _MISSING
    when: InputCondition | None = None
    resource: ResourceBinding | None = None
    format: str | None = None
    max_length: int | None = None

    @property
    def has_default(self) -> bool:
        return self.default is not _MISSING

    def validate(self, value: Any, label: str) -> None:
        """Check the declared type and closed constraints.

        A stringMap is checked for each supplied source and for the combined map.
        Its `required` rule applies only to the combined map.
        """
        if self.type == "stringMap":
            _string_map(value, label)
            return
        _typed_value(value, self.type, label, required=self.required)
        if self.type != "string":
            return
        if self.format == "nonEmpty" and not value.strip():
            raise GuidedInputError(f"{label} must be a nonempty string.")
        if self.format == "dnsLabel" and (
            len(value) > 63 or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", value, re.ASCII)
        ):
            raise GuidedInputError(
                f"{label} must be a lowercase DNS label, starting and ending "
                "with a letter or digit, with at most 63 characters."
            )
        if self.max_length is not None and len(value) > self.max_length:
            raise GuidedInputError(f"{label} exceeds its {self.max_length}-character limit.")


def _condition(
    value: Any, label: str, earlier: dict[str, InputField],
) -> InputCondition:
    row = _mapping(value, label)
    _shape(row, allowed={"input", "equals"}, required={"input", "equals"}, label=label)
    controller = row["input"]
    if not isinstance(controller, str) or controller not in earlier:
        raise GuidedInputError(f"{label} must reference an earlier declared input.")
    field = earlier[controller]
    if field.when is not None or field.resource is not None or field.type == "stringMap":
        raise GuidedInputError(f"{label} cannot reference a conditional, resource or map input.")
    _typed_value(row["equals"], field.type, f"{label} equals", required=False)
    return InputCondition(controller, row["equals"])


def _resource_binding(
    row: dict[str, Any], label: str, earlier: dict[str, InputField],
    *, activation: InputCondition | None = None,
) -> ResourceBinding:
    resource = _mapping(row["resource"], f"{label} resource")
    _shape(
        resource,
        allowed={"type", "apiVersion", "subscription"},
        required={"type", "apiVersion"},
        label=f"{label} resource",
    )
    resource_type = resource["type"]
    if not isinstance(resource_type, str) or not re.fullmatch(
        r"[A-Za-z][A-Za-z0-9_.-]{0,127}/[A-Za-z][A-Za-z0-9_.-]{0,127}",
        resource_type,
        re.ASCII,
    ):
        raise GuidedInputError(f"{label} resource type must be one ARM provider/type.")
    api_version = resource["apiVersion"]
    if not isinstance(api_version, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}(?:-preview)?", api_version, re.ASCII,
    ):
        raise GuidedInputError(f"{label} resource apiVersion must be a pinned date.")
    try:
        date.fromisoformat(api_version[:10])
    except ValueError:
        raise GuidedInputError(f"{label} resource apiVersion must be a real date.") from None
    subscription = resource.get("subscription")
    if subscription is not None and subscription != "site":
        raise GuidedInputError(f"{label} resource subscription must be `site` when supplied.")
    link = None
    if "fromResource" in row:
        from siteops.arm_resources import ArmResourceError, validate_arm_reference_fields

        source = _mapping(row["fromResource"], f"{label} fromResource")
        _shape(
            source, allowed={"input", "field"}, required={"input", "field"},
            label=f"{label} fromResource",
        )
        name, reference = source["input"], source["field"]
        if not isinstance(name, str) or name not in earlier:
            raise GuidedInputError(f"{label} fromResource must name an earlier resource input.")
        parent = earlier[name]
        if parent.resource is None:
            raise GuidedInputError(f"{label} fromResource must select a resource input.")
        if parent.when != activation:
            raise GuidedInputError(f"{label} fromResource must have the same condition as its source.")
        if not isinstance(reference, str):
            raise GuidedInputError(f"{label} fromResource needs a supported relationship field.")
        try:
            validate_arm_reference_fields(parent.resource.resource_type, frozenset({reference}))
        except ArmResourceError:
            raise GuidedInputError(f"{label} fromResource names an unsupported relationship.") from None
        link = ResourceLink(name, reference)
    derive = _mapping(row.get("derive", {}), f"{label} derive")
    if derive.keys() - _OBSERVED_FIELDS or any(
        not isinstance(target, str) or not _IDENTIFIER.fullmatch(target)
        for target in derive.values()
    ):
        raise GuidedInputError(f"{label} derive must map known resource facts to input names.")
    if subscription == "site" and "subscription" in derive:
        raise GuidedInputError(f"{label} cannot constrain and derive the Site subscription.")
    checks = row.get("requires", [])
    if not isinstance(checks, list) or len(checks) > 8:
        raise GuidedInputError(f"{label} requires must be a list of at most eight checks.")
    allowed_facts = next(
        (facts for kind, facts in _RESOURCE_FACTS.items()
         if kind.casefold() == resource_type.casefold()),
        frozenset(),
    )
    requirements: list[ResourceRequirement] = []
    for number, item in enumerate(checks, start=1):
        requirement_label = f"{label} requires {number}"
        check = _mapping(item, requirement_label)
        _shape(
            check,
            allowed={"fact", "description", "when"},
            required={"fact", "description"},
            label=requirement_label,
        )
        fact, description = check["fact"], check["description"]
        if not isinstance(fact, str) or fact not in allowed_facts:
            raise GuidedInputError(f"{requirement_label} names an unsupported resource fact.")
        if not isinstance(description, str) or not description.strip() or len(description) > 256:
            raise GuidedInputError(f"{requirement_label} description must be bounded text.")
        if any(existing.fact == fact for existing in requirements):
            raise GuidedInputError(f"{label} contains a duplicate resource requirement.")
        when = (
            _condition(check["when"], f"{requirement_label} when", earlier)
            if "when" in check else None
        )
        requirements.append(ResourceRequirement(fact, description, when))
    return ResourceBinding(
        resource_type, api_version, tuple(derive.items()), subscription, tuple(requirements),
        link,
    )


def _parse_fields(value: Any) -> tuple[InputField, ...]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_INPUTS:
        raise GuidedInputError("Contract inputs must be a nonempty list of at most 64 fields.")
    fields: list[InputField] = []
    by_name: dict[str, InputField] = {}
    for index, item in enumerate(value, start=1):
        label = f"Input declaration {index}"
        row = _mapping(item, label)
        _shape(
            row,
            allowed=_FIELD_KEYS,
            required={"name", "type", "description"},
            label=label,
        )
        name = row["name"]
        if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
            raise GuidedInputError(f"{label} name must be a simple ASCII identifier.")
        if name in by_name:
            raise GuidedInputError(f"Contract inputs contain a duplicate name: {name}.")
        kind = row["type"]
        if kind not in _TYPES:
            raise GuidedInputError(
                f"{label} type must be string, boolean, azureResourceId or stringMap."
            )
        description = row["description"]
        if not isinstance(description, str) or not description.strip():
            raise GuidedInputError(f"{label} description must be nonempty text.")
        resource_role = kind == "azureResourceId"
        if not resource_role and (
            "sitePath" not in row or any(key in row for key in ("resource", "derive", "requires", "fromResource"))
        ):
            raise GuidedInputError(f"{label} requires sitePath and cannot declare a resource read.")
        if resource_role and ("resource" not in row or "default" in row):
            raise GuidedInputError(f"{label} requires resource and cannot declare a default.")
        path = _site_path(row["sitePath"]) if "sitePath" in row else None
        if resource_role and path is None and not row.get("derive") and not row.get("fromResource"):
            raise GuidedInputError(f"{label} requires sitePath or derived input fields.")
        if resource_role and path is not None and path[0] not in {"parameters", "properties"}:
            raise GuidedInputError(f"{label} resource ID sitePath must be a parameter or property.")
        if kind == "stringMap" and path[0] not in {"parameters", "properties"}:
            raise GuidedInputError(f"{label} stringMap sitePath must be a parameter or property.")
        if kind == "stringMap" and "default" in row:
            raise GuidedInputError(f"{label} stringMap cannot declare a default.")
        if path is not None and any(
            field.site_path is not None and (
                path[: len(field.site_path)] == field.site_path
                or field.site_path[: len(path)] == path
            )
            for field in fields
        ):
            raise GuidedInputError(f"{label} sitePath overlaps another input writer path.")
        default = row.get("default", _MISSING)
        required = row.get("required", default is _MISSING and "fromResource" not in row)
        sensitive = row.get("sensitive", False)
        if type(required) is not bool:
            raise GuidedInputError(f"{label} required must be a boolean.")
        if required and "fromResource" in row:
            raise GuidedInputError(f"{label} derived resource cannot require an operator answer.")
        if type(sensitive) is not bool:
            raise GuidedInputError(f"{label} sensitive must be a boolean.")
        if sensitive:
            raise GuidedInputError(
                f"{label} sensitive inputs are unsupported until protected Site output is available."
            )
        value_format = row.get("format")
        max_length = row.get("maxLength")
        if "format" in row and (
            kind != "string" or value_format not in ("nonEmpty", "dnsLabel")
        ):
            raise GuidedInputError(f"{label} format must be nonEmpty or dnsLabel on a string.")
        if "maxLength" in row and (
            kind != "string" or type(max_length) is not int or not 1 <= max_length <= 65536
        ):
            raise GuidedInputError(f"{label} maxLength must be a string limit from 1 to 65536.")
        when = _condition(row["when"], f"{label} when", by_name) if "when" in row else None
        resource = _resource_binding(row, label, by_name, activation=when) if resource_role else None
        field = InputField(
            name, kind, description, path, required, sensitive, default, when, resource,
            value_format, max_length,
        )
        if default is not _MISSING:
            field.validate(default, f"{label} default")
        fields.append(field)
        by_name[name] = field
    roles = [field for field in fields if field.resource is not None]
    if len(roles) > 4:
        raise GuidedInputError("A contract supports at most four resource inputs.")
    if any(role.resource.subscription == "site" for role in roles) and not any(
        field.site_path == ("subscription",) for field in fields
    ):
        raise GuidedInputError(
            "A resource requiring the Site subscription needs a declared Site subscription input."
        )
    for role in roles:
        if (
            role.site_path is None and not role.resource.derive and not role.resource.requires
            and not any(
                child.resource.from_resource is not None
                and child.resource.from_resource.input == role.name for child in roles
            )
        ):
            raise GuidedInputError(f"Resource input '{role.name}' has no mapping, prerequisite or dependent read.")
    controllers = {
        field.when.input for field in fields if field.when is not None
    } | {
        check.when.input for field in roles for check in field.resource.requires
        if check.when is not None
    }
    derived_targets: set[str] = set()
    for role in roles:
        for fact, target_name in role.resource.derive:
            target = by_name.get(target_name)
            if (
                target is None or target.type != "string"
                or target.has_default or target_name in controllers
                or target.when != role.when or target_name in derived_targets
            ):
                raise GuidedInputError(
                    f"Input '{role.name}' has an invalid or conflicting derive target."
                )
            derived_targets.add(target_name)
            if role.site_path is not None and target.site_path is not None and (
                role.site_path[: len(target.site_path)] == target.site_path
                or target.site_path[: len(role.site_path)] == role.site_path
            ):
                raise GuidedInputError(
                    f"Input '{role.name}' would write a derived Site path twice."
                )
    return tuple(fields)


def _validate_default_writers(
    defaults: dict[str, Any], fields: tuple[InputField, ...],
) -> None:
    for field in fields:
        if field.site_path is None:
            continue
        current: Any = defaults
        for part in field.site_path:
            if not isinstance(current, dict):
                if field.type == "stringMap":
                    raise GuidedInputError(
                        f"Input '{field.name}' sitePath overlaps a siteDefaults value."
                    )
                break
            if part not in current:
                break
            current = current[part]
        else:
            if field.type == "stringMap":
                raise GuidedInputError(
                    f"Input '{field.name}' sitePath overlaps a siteDefaults value."
                )
            if isinstance(current, dict):
                raise GuidedInputError(
                    f"Input '{field.name}' sitePath would replace a siteDefaults mapping."
                )


def _same_observed_value(fact: str, supplied: str, observed: str) -> bool:
    if fact == "location":
        return "".join(supplied.split()).casefold() == "".join(observed.split()).casefold()
    return supplied.casefold() == observed.casefold()


@dataclass(frozen=True)
class BoundResource:
    """A declared resource role and one syntactically validated supplied ID."""

    field: InputField
    ref: ArmResourceRef = dataclass_field(repr=False)
    required_facts: frozenset[str] = frozenset()


@dataclass(frozen=True)
class BoundInputs:
    """Resolved local answers and their origins, before any provider read.

    A stringMap answer is a read-only mapping. Its origin is `input file`,
    `inline`, or `input file and inline` when both supply entries.
    """

    active_values: Mapping[str, Any] = dataclass_field(repr=False)
    sources: Mapping[str, str]
    resources: tuple[BoundResource, ...] = dataclass_field(default=(), repr=False)


@dataclass(frozen=True)
class InputContract:
    """A closed, versioned contract that resolves file and inline answers into one Site."""

    fields: tuple[InputField, ...]
    _site_defaults: dict[str, Any]
    name_from_resource: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "_site_defaults", copy.deepcopy(self._site_defaults))
        if self.name_from_resource is not None:
            resource = next(
                (field for field in self.fields if field.name == self.name_from_resource), None,
            )
            name = next((field for field in self.fields if field.site_path == ("name",)), None)
            controllers = {
                field.when.input for field in self.fields if field.when is not None
            } | {
                check.when.input for field in self.fields if field.resource is not None
                for check in field.resource.requires if check.when is not None
            }
            if (
                not isinstance(self.name_from_resource, str)
                or resource is None or resource.resource is None or resource.when is not None
                or name is None or name.type != "string" or name.when is not None
                or not name.required or name.has_default or name.name in controllers
                or any(
                    target == name.name for field in self.fields if field.resource is not None
                    for _, target in field.resource.derive
                )
            ):
                raise GuidedInputError(
                    "nameFromResource needs an unconditional resource input and a "
                    "required unconditional string name input without another default, "
                    "derivation or conditional readers."
                )

    @property
    def inputs(self) -> tuple[InputField, ...]:
        return self.fields

    def describe(self) -> dict[str, Any]:
        """Return safe metadata, without protected defaults or supplied values."""
        controllers = {field.name: field for field in self.fields}
        derivations: dict[str, list[str]] = {}
        for field in self.fields:
            if field.resource is not None:
                for _, target in field.resource.derive:
                    derivations.setdefault(target, []).append(field.name)
        rows = []
        for field in self.fields:
            status = (
                "derived" if field.resource is not None and field.resource.from_resource is not None else
                "conditional" if field.when else
                "defaulted" if field.has_default else
                "required" if field.required else "optional"
            )
            row: dict[str, Any] = {
                "name": field.name,
                "type": field.type,
                "description": field.description,
                "required": field.required,
                "sensitive": field.sensitive,
                "status": status,
            }
            if field.site_path is not None:
                row["sitePath"] = ".".join(field.site_path)
            if self.name_from_resource is not None and field.site_path == ("name",):
                row["defaultFromResource"] = self.name_from_resource
            if field.format is not None:
                row["format"] = field.format
            if field.max_length is not None:
                row["maxLength"] = field.max_length
            if field.name in derivations:
                row["derivableFrom"] = derivations[field.name]
            if field.resource is not None:
                row["resource"] = {
                    "type": field.resource.resource_type,
                    "apiVersion": field.resource.api_version,
                }
                if field.resource.subscription is not None:
                    row["resource"]["subscription"] = field.resource.subscription
                if field.resource.from_resource is not None:
                    row["fromResource"] = {
                        "input": field.resource.from_resource.input,
                        "field": field.resource.from_resource.field,
                    }
                if field.resource.derive:
                    row["derive"] = dict(field.resource.derive)
                if field.resource.requires:
                    row["requires"] = [
                        {
                            "fact": check.fact,
                            "description": check.description,
                            **(
                                {"when": {"input": check.when.input, "equals": check.when.equals}}
                                if check.when else {}
                            ),
                        }
                        for check in field.resource.requires
                    ]
            if field.has_default and not field.sensitive:
                row["default"] = field.default
            if field.when:
                row["when"] = {"input": field.when.input}
                if not controllers[field.when.input].sensitive:
                    row["when"]["equals"] = field.when.equals
            rows.append(row)
        return {"apiVersion": _VERSION, "kind": "SiteInputContract", "inputs": rows}

    def example(self) -> dict[str, Any]:
        """Provide incomplete answers, never a deployable placeholder Site."""
        required = {
            field.name for field in self.fields
            if field.required and not field.has_default and field.when is None
        }
        if self.name_from_resource is not None:
            resource = next(field for field in self.fields if field.name == self.name_from_resource)
            resource = self._source_input(resource)
            names = (required - self.resource_route_fields(resource.name)) | {resource.name}
            return {
                "apiVersion": _VERSION,
                "kind": "SiteInputValues",
                "values": {field.name: None for field in self.fields if field.name in names},
            }
        return {
            "apiVersion": _VERSION,
            "kind": "SiteInputValues",
            "values": {
                field.name: None for field in self.fields
                if field.name in required
                or (
                    field.resource is not None and field.resource.from_resource is None and not field.required
                    and field.when is None
                    and any(target in required for _, target in field.resource.derive)
                )
            },
        }

    def _source_input(self, field: InputField) -> InputField:
        while field.resource is not None and field.resource.from_resource is not None:
            source_name = field.resource.from_resource.input
            field = next(item for item in self.fields if item.name == source_name)
        return field

    @staticmethod
    def _resource_answer(field: InputField) -> str:
        """Format the `--input` an operator supplies for one resource input."""
        label = _RESOURCE_TEXT.get(field.resource.resource_type.casefold(), (None, field.name))[1]
        return f"`--input {field.name}=<{label}-resource-ID>`"

    def _read_purpose(
        self, root: InputField, active_values: Mapping[str, Any],
    ) -> str:
        """Name the settings that active prerequisites read through one resource input."""
        parts = []
        for field in self._selected_resource_fields({root.name}):
            settings = sorted({
                _FACT_TEXT[check.fact][0] for check in field.resource.requires
                if check.when is None or active_values.get(check.when.input) == check.when.equals
            })
            if settings:
                noun = _RESOURCE_TEXT.get(field.resource.resource_type.casefold(), (field.name,))[0]
                parts.append(f"the {noun}'s {_join_words(settings)} settings")
        return f" so Site Ops can read {_join_words(parts)}" if parts else ""

    def _missing_input(self, name: str, active_values: Mapping[str, Any]) -> GuidedInputError:
        """Name a missing answer and the resource input that can supply it, if any."""
        field = next(item for item in self.fields if item.name == name)
        if field.resource is not None:
            return GuidedInputError(
                f"Missing required input '{name}'. Supply {self._resource_answer(field)}"
                f"{self._read_purpose(field, active_values)}."
            )
        route = next((
            root for root in self.fields
            if root.resource is not None and root.resource.from_resource is None
            and (root.when is None or active_values.get(root.when.input) == root.when.equals)
            and name in self.resource_route_fields(root.name)
        ), None)
        if route is not None:
            return GuidedInputError(
                f"Missing required input '{name}'. Supply it, or supply "
                f"{self._resource_answer(route)} to derive it."
            )
        if field.type == "stringMap":
            return GuidedInputError(
                f"Missing required input '{name}'. Supply at least one entry, such as "
                f"`--input {name}=<KEY>=<VALUE>`."
            )
        placeholder = "<true-or-false>" if field.type == "boolean" else "<value>"
        return GuidedInputError(
            f"Missing required input '{name}'. Supply `--input {name}={placeholder}`."
        )

    @staticmethod
    def _supplied(field: InputField) -> bool:
        """Whether an operator can supply the input, rather than Site Ops deriving it from a resource."""
        return field.resource is None or field.resource.from_resource is None

    def _replacements(self, renamed: Mapping[str, str]) -> dict[str, str | None]:
        """Map the last name of each renamed setting to the input that sets its replacement, or None.

        A last name that two renamed settings share is left out, so it gets the
        usual suggestion. A replacement that no input sets, or only one that Site
        Ops derives from a resource, maps to None, so the old name gets the list
        command rather than an input it cannot supply.
        """
        targets: dict[str, list[str]] = {}
        for old, new in renamed.items():
            targets.setdefault(old.rsplit(".", 1)[-1], []).append(new)
        replacements: dict[str, str | None] = {}
        for name, paths in targets.items():
            if len(paths) != 1:
                continue
            inputs = [field for field in self.fields if field.site_path == tuple(paths[0].split("."))]
            replacements[name] = inputs[0].name if len(inputs) == 1 and self._supplied(inputs[0]) else None
        return replacements

    def _read_answers(
        self, path: Path, supplied: list[str], replacements: Mapping[str, str | None], manifest: str | None,
    ) -> dict[str, Any]:
        """Read an answer file and check each value against its input."""
        fields = {field.name: field for field in self.fields}
        document = _mapping(_read_operator_yaml(path, label="Input values file"), "Input values file")
        _shape(
            document,
            allowed={"apiVersion", "kind", "values"},
            required={"apiVersion", "kind", "values"},
            label="Input values file",
        )
        if document["apiVersion"] != _VERSION:
            raise GuidedInputError("Input values file has an unsupported apiVersion.")
        if document["kind"] != "SiteInputValues":
            raise GuidedInputError("Input values file kind must be SiteInputValues.")
        values = _mapping(document["values"], "Input values")
        for name, value in values.items():
            if name not in fields:
                raise _unknown_input(name, supplied, "Input values", replacements, manifest)
            field = fields[name]
            if field.resource is not None and field.resource.from_resource is not None:
                raise GuidedInputError(
                    f"Input '{name}' is derived from '{self._source_input(field).name}' "
                    "and cannot be supplied."
                )
            if value is None and (
                field.required or (field.resource is not None and field.when is None)
            ):
                continue
            field.validate(value, f"Input '{name}'")
        return values

    def bind(
        self, values_file: Path | None = None, inline: list[str] | None = None,
        renamed: Mapping[str, str] | None = None, manifest: str | None = None,
    ) -> BoundInputs:
        """Validate and merge local answers without constructing a Site.

        A stringMap input repeats inline once per key as `NAME=KEY=VALUE`, and
        each inline key replaces the same key from the input file. `renamed`
        maps each Site path that the content renamed to its replacement, so an
        unknown input named like a renamed setting suggests the input for its
        replacement. `manifest`, as the command received it, completes the
        command that an unknown input's error offers.
        """
        fields = {field.name: field for field in self.fields}
        # A name that Site Ops derives from a resource cannot be supplied, so it is never suggested.
        supplied = [field.name for field in self.fields if self._supplied(field)]
        replacements = self._replacements(renamed or {})
        inline_values: dict[str, Any] = {}
        for answer in inline or []:
            if not isinstance(answer, str) or "=" not in answer:
                raise GuidedInputError("Inline inputs must use NAME=VALUE format.")
            name, value = answer.split("=", 1)
            if name not in fields:
                raise _unknown_input(name, supplied, "Inline inputs", replacements, manifest)
            field = fields[name]
            if field.type == "stringMap":
                if "=" not in value:
                    raise GuidedInputError(
                        f"Inline input '{name}' must use {name}=KEY=VALUE for each entry."
                    )
                key, item = value.split("=", 1)
                entries = inline_values.setdefault(name, {})
                _map_key(key, f"Inline input '{name}'")
                if key in entries:
                    error = GuidedInputError(f"Inline input '{name}' repeats a key.")
                    error.private_message = f"Inline input '{name}' repeats key '{key}'."
                    raise error
                entries[key] = item
                continue
            if name in inline_values:
                raise GuidedInputError(f"Duplicate inline input '{name}'.")
            if field.resource is not None and field.resource.from_resource is not None:
                raise GuidedInputError(
                    f"Input '{name}' is derived from '{self._source_input(field).name}' "
                    "and cannot be supplied."
                )
            if field.sensitive:
                raise GuidedInputError(f"Sensitive input '{name}' cannot be supplied inline.")
            if field.type == "boolean":
                if value not in ("true", "false"):
                    raise GuidedInputError(f"Input '{name}' must be a boolean (true or false).")
                inline_values[name] = value == "true"
            else:
                if field.resource is None:
                    field.validate(value, f"Input '{name}'")
                else:
                    _typed_value(value, "string", f"Input '{name}'", required=field.required)
                inline_values[name] = value
        for name, entries in inline_values.items():
            if fields[name].type == "stringMap":
                fields[name].validate(entries, f"Inline input '{name}'")

        file_values: dict[str, Any] = {}
        if values_file is not None:
            with naming_file(values_file, subject="inputs"):
                file_values = self._read_answers(values_file, supplied, replacements, manifest)

        effective = {
            field.name: field.default for field in self.fields if field.has_default
        }
        effective.update(file_values)
        effective.update(inline_values)
        map_sources: dict[str, str] = {}
        for name, entries in inline_values.items():
            from_file = file_values.get(name)
            if fields[name].type != "stringMap" or not isinstance(from_file, Mapping) or not from_file:
                continue
            combined = {**from_file, **entries}
            fields[name].validate(combined, f"Combined input '{name}'")
            effective[name] = combined
            if any(key not in entries for key in from_file):
                map_sources[name] = "input file and inline"
        active_values: dict[str, Any] = {}
        sources: dict[str, str] = {}
        missing_required: list[str] = []
        for field in self.fields:
            if field.when is not None:
                controller = active_values.get(field.when.input, _MISSING)
                if controller is _MISSING:
                    if fields[field.when.input].required:
                        # The missing required controller is reported below, in input order.
                        continue
                    raise GuidedInputError(
                        f"Input '{field.when.input}' is missing. It controls conditional "
                        f"input '{field.name}'."
                    )
                if controller != field.when.equals:
                    if field.name in file_values or field.name in inline_values:
                        expected = json.dumps(field.when.equals)
                        from_file = field.name in map_sources or field.name not in inline_values
                        detail = (
                            f"Input '{field.name}' applies only when '{field.when.input}' is {expected}. "
                            f"Remove it, or set '{field.when.input}' to {expected}."
                        )
                        # A condition's text can be private. True and false are not.
                        error = GuidedInputError(
                            detail if isinstance(field.when.equals, bool) else
                            f"Input '{field.name}' applies only for another value of '{field.when.input}'. "
                            f"Remove it, or change '{field.when.input}'.",
                            subject="inputs",
                        )
                        error.private_message = detail
                        with naming_file(values_file, subject="inputs") if from_file else nullcontext():
                            raise error
                    continue
            value = effective.get(field.name, _MISSING)
            if value is _MISSING or value is None or (
                field.type == "stringMap" and field.required and not value
            ):
                if field.required:
                    missing_required.append(field.name)
                continue
            if field.type == "stringMap":
                value = MappingProxyType(dict(value))
            active_values[field.name] = value
            sources[field.name] = map_sources.get(field.name) or (
                "inline" if field.name in inline_values
                else "input file" if field.name in file_values else "default"
            )
        resource_refs: list[BoundResource] = []
        for field in self.fields:
            if field.resource is None or field.name not in active_values:
                continue
            from siteops.arm_resources import ArmResourceError, parse_arm_resource_id

            try:
                ref = parse_arm_resource_id(
                    active_values[field.name],
                    expected_type=field.resource.resource_type,
                    api_version=field.resource.api_version,
                )
            except ArmResourceError as error:
                category = "type-mismatch" if error.code == "TYPE_MISMATCH" else "invalid-id"
                raise ResourceInputError(
                    category, f"Resource input '{field.name}' has an invalid ID."
                ) from None
            for fact, target_name in field.resource.derive:
                if fact == "location":
                    continue
                observed = {
                    "id": ref.resource_id,
                    "subscription": ref.subscription,
                    "resourceGroup": ref.resource_group,
                    "name": ref.name,
                }[fact]
                existing = active_values.get(target_name)
                if existing is not None and not _same_observed_value(fact, existing, observed):
                    raise ResourceInputError(
                        "conflict",
                        f"Input '{target_name}' ({sources[target_name]}) conflicts "
                        f"with resource input '{field.name}'.",
                    )
                if existing is None:
                    active_values[target_name] = observed
                    sources[target_name] = f"resource '{field.name}'"
            required_facts = frozenset(
                check.fact for check in field.resource.requires
                if check.when is None
                or active_values.get(check.when.input) == check.when.equals
            )
            resource_refs.append(BoundResource(field, ref, required_facts))
        bound = BoundInputs(
            MappingProxyType(active_values), MappingProxyType(sources), tuple(resource_refs),
        )
        for resource in resource_refs:
            self._require_resource_scope(resource, bound)
        resource_fields = self.resource_fields(bound)
        derivable = {
            target for field in resource_fields for _, target in field.resource.derive
        }
        selected_roles = {field.name for field in resource_fields}
        if self.name_from_resource in selected_roles:
            derivable.update(
                field.name for field in self.fields if field.site_path == ("name",)
            )
        for name in missing_required:
            if name not in active_values and name not in derivable:
                raise self._missing_input(name, active_values)
        for field in self.fields:
            if field.resource is None:
                continue
            if (
                field.when is not None
                and active_values.get(field.when.input) != field.when.equals
            ):
                continue
            active = [
                check for check in field.resource.requires
                if check.when is None or active_values.get(check.when.input) == check.when.equals
            ]
            if active and field.name not in selected_roles:
                source = self._source_input(field)
                condition = next((check.when for check in active if check.when is not None), None)
                controller = fields[condition.input] if condition is not None else None
                prefix = (
                    f"With `{condition.input}={'true' if condition.equals else 'false'}`, supply "
                    if controller is not None and controller.type == "boolean" and not controller.sensitive
                    else "Supply "
                )
                raise ResourceInputError(
                    "requirement-unverified",
                    f"{prefix}{self._resource_answer(source)}{self._read_purpose(source, active_values)}.",
                )
        return bound

    def resource_fields(self, bound: BoundInputs) -> tuple[InputField, ...]:
        """Select explicit resource inputs and their declared related reads in order."""
        return self._selected_resource_fields({resource.field.name for resource in bound.resources})

    def _selected_resource_fields(self, selected: set[str]) -> tuple[InputField, ...]:
        fields = []
        for field in self.fields:
            if field.resource is None:
                continue
            link = field.resource.from_resource
            if field.name in selected or (link is not None and link.input in selected):
                selected.add(field.name)
                fields.append(field)
        return tuple(fields)

    def resource_route_fields(self, resource_name: str) -> set[str]:
        """Describe answers supplied by one explicit resource and its declared relationships."""
        fields = self._selected_resource_fields({resource_name})
        names = {target for field in fields for _, target in field.resource.derive}
        if self.name_from_resource in {field.name for field in fields}:
            names.update(field.name for field in self.fields if field.site_path == ("name",))
        return names

    def reference_fields(self, field: InputField, bound: BoundInputs) -> frozenset[str]:
        """Select only the relationship fields needed by active dependent reads."""
        return frozenset(
            child.resource.from_resource.field for child in self.resource_fields(bound)
            if child.resource.from_resource is not None and child.resource.from_resource.input == field.name
        )

    def _require_resource_scope(self, resource: BoundResource, bound: BoundInputs) -> None:
        binding = resource.field.resource
        if binding is None:
            raise GuidedInputError("A resource read needs a resource declaration.")
        if binding.subscription != "site":
            return
        target = next((field for field in self.fields if field.site_path == ("subscription",)), None)
        value = bound.active_values.get(target.name) if target is not None else None
        if not isinstance(value, str):
            raise GuidedInputError(f"Resource input '{resource.field.name}' requires a Site subscription.")
        if value.casefold() != resource.ref.subscription.casefold():
            raise ResourceInputError(
                "subscription-mismatch", f"Resource input '{resource.field.name}' conflicts with the Site subscription.",
            )

    def resource_request(
        self, field: InputField, bound: BoundInputs, observations: Mapping[str, ArmResourceObservation],
    ) -> BoundResource:
        """Bind a related ID only after validating its source and target scope."""
        from siteops.arm_resources import ArmResourceError, parse_arm_resource_id

        fixed = next((resource for resource in bound.resources if resource.field == field), None)
        if fixed is not None:
            return fixed
        binding = field.resource
        if field not in self.resource_fields(bound) or binding is None or binding.from_resource is None:
            raise GuidedInputError("The resource read is not part of the selected input contract.")
        link = binding.from_resource
        parent_field = next(item for item in self.fields if item.name == link.input)
        if link.input not in observations:
            raise GuidedInputError("A required source resource observation is unavailable.")
        parent = self.resource_request(parent_field, bound, observations)
        observation = observations[link.input]
        self.validate_resource_observation(parent, bound, observation)
        try:
            ref = parse_arm_resource_id(
                observation.references[link.field],
                expected_type=binding.resource_type, api_version=binding.api_version,
            )
        except ArmResourceError as error:
            category = "type-mismatch" if error.code == "TYPE_MISMATCH" else "invalid-id"
            raise ResourceInputError(category, f"Resource input '{field.name}' has an invalid related ID.") from None
        if ref.subscription.casefold() != parent.ref.subscription.casefold():
            raise ResourceInputError(
                "subscription-mismatch", f"Related resource '{field.name}' must stay in its parent subscription.",
            )
        if ref.resource_group.casefold() != parent.ref.resource_group.casefold():
            raise ResourceInputError(
                "resource-group-mismatch", f"Related resource '{field.name}' must stay in its parent resource group.",
            )
        facts = frozenset(
            check.fact for check in binding.requires
            if check.when is None or bound.active_values.get(check.when.input) == check.when.equals
        )
        resource = BoundResource(field, ref, facts)
        self._require_resource_scope(resource, bound)
        return resource

    def validate_resource_observation(
        self, resource: BoundResource, bound: BoundInputs, observation: ArmResourceObservation,
    ) -> None:
        """Validate identity, requested relationships and prerequisites before following links."""
        from siteops.arm_resources import ArmResourceError, validate_arm_observation

        field = resource.field
        try:
            validate_arm_observation(resource.ref, observation)
            if set(observation.references) != self.reference_fields(field, bound):
                raise ArmResourceError("INVALID_OBSERVATION")
        except ArmResourceError as error:
            raise ResourceInputError(
                "invalid-observation", f"Resource input '{field.name}' returned invalid metadata ({error.code}).",
            ) from None
        for requirement in field.resource.requires:
            if requirement.fact in resource.required_facts and observation.facts.get(requirement.fact) is not True:
                noun = _RESOURCE_TEXT.get(field.resource.resource_type.casefold(), ("resource",))[0]
                raise ResourceInputError(
                    "requirement-unmet",
                    f"The {noun} read for input '{self._source_input(field).name}' does not report "
                    f"{_FACT_TEXT[requirement.fact][1]}.",
                )

    def build_site(
        self,
        bound: BoundInputs,
        observations: Mapping[str, ArmResourceObservation] | None = None,
    ) -> Site:
        """Construct one ordinary Site after all selected resource reads succeed."""
        fields = self.resource_fields(bound)
        resource_names = {field.name for field in fields}
        if resource_names and observations is None:
            raise GuidedInputError(
                "Resource ID inputs require validated resource observations before Site construction."
            )
        if set(observations or {}) != resource_names:
            raise GuidedInputError("The selected resource observations are incomplete or unexpected.")
        values = dict(bound.active_values)
        sources = dict(bound.sources)
        data = copy.deepcopy(self._site_defaults)
        for field in fields:
            resource = self.resource_request(field, bound, observations)
            observation = observations[field.name]
            self.validate_resource_observation(resource, bound, observation)
            for fact, target_name in field.resource.derive:
                observed = (
                    observation.location if fact == "location"
                    else observation.resource_id if fact == "id"
                    else {
                        "subscription": resource.ref.subscription,
                        "resourceGroup": resource.ref.resource_group,
                        "name": resource.ref.name,
                    }[fact]
                )
                existing = values.get(target_name)
                if existing is not None and not _same_observed_value(fact, existing, observed):
                    raise ResourceInputError(
                        "conflict",
                        f"Input '{target_name}' ({sources[target_name]}) conflicts "
                        f"with resource input '{field.name}'.",
                    )
                if existing is None:
                    values[target_name] = observed
                    sources[target_name] = f"resource '{field.name}'"
            if field.site_path is not None:
                _assign(data, field.site_path, observation.resource_id)
            if field.name == self.name_from_resource:
                name_field = next(
                    item for item in self.fields if item.site_path == ("name",)
                )
                if name_field.name not in values:
                    # ARM names ignore case, so the lowercase name identifies the same resource.
                    default = resource.ref.name.casefold()
                    try:
                        name_field.validate(default, f"Input '{name_field.name}'")
                    except GuidedInputError as invalid:
                        problem = f"name does not fit input '{name_field.name}'"
                        remedy = f"Supply `--input {name_field.name}=<name>`. {invalid}"
                        error = GuidedInputError(f"The {field.name} {problem}. {remedy}")
                        error.private_message = (
                            f"The {field.name} name '{resource.ref.name}' does not fit input "
                            f"'{name_field.name}'. {remedy}"
                        )
                        raise error from None
                    values[name_field.name] = default
                    sources[name_field.name] = f"resource '{field.name}'"
        for field in self.fields:
            if field.resource is not None:
                continue
            if field.name not in values:
                if field.required and (
                    field.when is None
                    or values.get(field.when.input) == field.when.equals
                ):
                    raise self._missing_input(field.name, values)
                continue
            if field.site_path is None:
                raise GuidedInputError("A mapped input needs a Site field.")
            field.validate(values[field.name], f"Input '{field.name}'")
            if field.type == "stringMap":
                if field.required and not values[field.name]:
                    raise self._missing_input(field.name, values)
                # An empty map writes nothing to the Site.
                if values[field.name]:
                    _assign(data, field.site_path, dict(values[field.name]))
                continue
            _assign(data, field.site_path, values[field.name])
        return Site.from_data(data, source="guided inputs", default_name="guided-site")

    def known_identity(
        self, bound: BoundInputs,
    ) -> tuple[str | None, dict[str, Any], frozenset[str]]:
        """Return the Site name and labels fixed by answers before any resource read.

        The name is None while a selected resource read still supplies it or no
        answer sets it. The returned label keys are those a read still supplies.
        """
        selected = self.resource_fields(bound)
        derived = {target for field in selected for _, target in field.resource.derive}
        if self.name_from_resource in {field.name for field in selected}:
            derived.update(field.name for field in self.fields if field.site_path == ("name",))
        data = copy.deepcopy(self._site_defaults)
        name_pending = False
        pending: set[str] = set()
        for field in self.fields:
            path = field.site_path
            if field.resource is not None or path is None or path[0] not in {"name", "labels"}:
                continue
            if field.name in bound.active_values:
                _assign(data, path, bound.active_values[field.name])
            elif field.name in derived and path == ("name",):
                name_pending = True
            elif field.name in derived:
                pending.add(path[1])
        name = data.get("name")
        labels = data.get("labels")
        return (
            None if name_pending or not isinstance(name, str) else name,
            dict(labels) if isinstance(labels, dict) else {},
            frozenset(pending),
        )

    def resolve(
        self, values_file: Path | None = None, inline: list[str] | None = None,
        renamed: Mapping[str, str] | None = None, manifest: str | None = None,
    ) -> Site:
        """Build a Site from local file and inline answers.

        `renamed` and `manifest` are as for `bind`.
        """
        return self.build_site(self.bind(values_file=values_file, inline=inline, renamed=renamed, manifest=manifest))


def _assign(data: dict[str, Any], path: tuple[str, ...], value: Any) -> None:
    current = data
    for part in path[:-1]:
        child = current.setdefault(part, {})
        if not isinstance(child, dict):
            raise GuidedInputError(
                f"Cannot map input to {'.'.join(path)}: '{part}' is not a mapping in siteDefaults."
            )
        current = child
    current[path[-1]] = value


def _is_contract(document: dict[str, Any]) -> bool:
    """Treat a sibling as a contract by its kind or its input API namespace."""
    version = document.get("apiVersion")
    return document.get("kind") == "SiteInputContract" or (
        isinstance(version, str) and version.startswith("siteops.inputs/")
    )


def declares_string_map(path: Path) -> bool:
    """Report whether a file read as an input contract declares a stringMap input.

    Package producers use this to require the matching package feature. YAML
    that is not a contract declares none, and unreadable YAML raises
    GuidedInputError rather than counting as none.
    """
    document = _read_yaml(path, label="Input contract")
    if not isinstance(document, dict) or not _is_contract(document):
        return False
    inputs = document.get("inputs")
    return isinstance(inputs, list) and any(
        isinstance(row, dict) and row.get("type") == "stringMap" for row in inputs
    )


def load_contract(
    manifest_path: Path, *, binding: MaterializedPackageBinding | None = None,
) -> InputContract | None:
    """Load this manifest's contract, if present; verify acquired bytes before reading."""
    path = contract_path(manifest_path)
    if binding is not None:
        binding.validate()
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    if binding is not None:
        verified, _ = binding.require_workspace_file(path)
    else:
        verified = path
    document = _mapping(_read_yaml(verified, label="Input contract"), "Input contract")
    if binding is not None:
        binding.require_workspace_file(path)
    if not _is_contract(document):
        return None
    _shape(
        document,
        allowed={"apiVersion", "kind", "siteDefaults", "inputs", "nameFromResource"},
        required={"apiVersion", "kind", "inputs"},
        label="Input contract",
    )
    if document["apiVersion"] != _VERSION:
        raise GuidedInputError("Input contract has an unsupported apiVersion.")
    if document["kind"] != "SiteInputContract":
        raise GuidedInputError("Input contract kind must be SiteInputContract.")
    defaults = _site_defaults(document.get("siteDefaults", {}))
    fields = _parse_fields(document["inputs"])
    _validate_default_writers(defaults, fields)
    if "nameFromResource" in document and document["nameFromResource"] is None:
        raise GuidedInputError("nameFromResource must name a declared resource input.")
    return InputContract(fields, defaults, document.get("nameFromResource"))


def load_direct_site(path: Path) -> Site:
    """Read a bounded standalone Site, without access to configured inheritance."""
    data = _read_operator_yaml(path, label="Site file")
    if not isinstance(data, dict):
        raise _file_error("Site file must be a mapping.", path, "content.invalid-type")
    _mapping(data, "Site file")
    if "inherits" in data or (
        isinstance(data.get("spec"), dict) and "inherits" in data["spec"]
    ):
        raise GuidedInputError("A direct Site file cannot use inherits. Provide a complete Site.")
    if "apiVersion" in data and not isinstance(data["apiVersion"], str):
        raise GuidedInputError("Site file apiVersion must be text.", code="content.invalid-type", subject="site")
    if data.get("kind") is not None and not isinstance(data["kind"], str):
        raise GuidedInputError("Site file kind must be text.", code="content.invalid-type", subject="site")
    try:
        _validate_resource(data, "Site", path)
    except ValueError as error:
        raise GuidedInputError(
            "Site file has an unsupported apiVersion or kind.",
            diagnostic=diagnostic_from_error(error, subject="site", source=path),
        ) from error
    return Site.from_data(data, source=path, default_name=path.stem)


def write_yaml_exclusive(path: Path, data: dict[str, Any]) -> None:
    """Write UTF-8 YAML only to a new file in an existing directory."""
    _mapping(data, "YAML output")
    try:
        raw = yaml.safe_dump(data, sort_keys=False, allow_unicode=True).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, yaml.YAMLError):
        raise GuidedInputError("YAML output must contain only supported plain data.") from None
    if len(raw) > _MAX_YAML_BYTES:
        raise GuidedInputError("YAML output exceeds the 128 KiB limit.")
    try:
        write_new(path, raw, inherit_windows_access=True)
    except FileExistsError:
        error = GuidedInputError("The output file already exists. Choose a new file name.")
        error.private_message = f"{path} already exists. Choose a new file name."
        raise error from None
    except FileNotFoundError:
        error = GuidedInputError("The output file's directory does not exist.")
        error.private_message = f"The directory for {path} does not exist."
        raise error from None
