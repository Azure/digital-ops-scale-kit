# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Provider-neutral, value-safe observations of explicitly selected ARM resources."""

from __future__ import annotations

import math
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Protocol, runtime_checkable

from siteops.planning import CapabilityProviderIdentity

_ERROR_TEXT = MappingProxyType(
    {
        "INVALID_ID": "The ARM resource ID is not a supported single-resource ID.",
        "INVALID_TYPE": "The ARM resource type is not supported by this contract.",
        "TYPE_MISMATCH": "The ARM resource ID does not have the expected resource type.",
        "INVALID_API_VERSION": "The ARM API version must be a pinned calendar date.",
        "INVALID_OBSERVATION": "The ARM resource response has invalid or mismatched data.",
        "UNSUPPORTED_FACT": "The requested ARM resource fact is not supported.",
        "UNSUPPORTED_REFERENCE": "The requested ARM resource relationship is not supported.",
        "UNSUPPORTED_PROVIDER": "The selected ARM resource reader is not available.",
        "TOOL_MISSING": (
            "The selected Azure CLI could not be started. Install Azure CLI from "
            "https://aka.ms/installazurecli and make sure `az` is on PATH."
        ),
        "TIMEOUT": (
            "The ARM resource read exceeded its deadline. Check network access "
            "to Azure, then retry. If Azure is throttling reads, wait a few "
            "minutes before you retry."
        ),
        "RESPONSE_LIMIT": "The ARM resource read exceeded its output limit.",
        "NOT_FOUND": "The ARM resource was not found. Check the resource ID.",
        "FORBIDDEN": (
            "The account signed in to Azure CLI cannot read the ARM resource. "
            "Ask for a role that grants read access to it, such as Reader."
        ),
        "NOT_LOGGED_IN": (
            "The selected Azure CLI session is not signed in. Run `az login`, "
            "then retry."
        ),
        "SUBSCRIPTION_MISSING": (
            "The subscription is not visible to the account signed in to Azure "
            "CLI. Run `az account list` to see the subscriptions it can use, or "
            "run `az login` with an account that can access the subscription."
        ),
        "CANCELLED": "The ARM resource read was cancelled.",
        "THROTTLED": (
            "Azure throttled the ARM resource read, which changed nothing. Wait a few minutes, then run "
            "the command again."
        ),
        "SERVER_ERROR": (
            "Azure reported a server error for the ARM resource read, which changed nothing. Run the "
            "command again later."
        ),
        "TLS_VERIFICATION_DISABLED": (
            "This read did not start. It needs Azure CLI's TLS certificate verification, which "
            "AZURE_CLI_DISABLE_CONNECTION_VERIFICATION turns off for any nonempty value, including 0 and "
            "false. Unset it. Behind a proxy that inspects TLS, set REQUESTS_CA_BUNDLE to a CA bundle that "
            "also holds the proxy's certificate, as "
            "https://learn.microsoft.com/cli/azure/use-azure-cli-successfully-troubleshooting#work-behind-a-proxy "
            "describes."
        ),
        "READ_INCOMPLETE": "The ARM resource list reached its limit before Azure returned every page.",
        "INVALID_ENDPOINT": (
            "This read did not start. It needs the active Azure CLI cloud's Resource Manager endpoint to be an "
            "HTTPS address that names only a host and optionally a port, such as https://management.azure.com/. "
            "Run `az cloud show` and check `endpoints.resourceManager`. Then run `az cloud set --name <cloud>` to "
            "select a cloud that has such an endpoint, or `az cloud update --endpoint-resource-manager <address>` "
            "to correct it."
        ),
        "FAILED": "The ARM resource read failed.",
    }
)
_GUID = r"[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}"
_RESOURCE_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:\.[A-Za-z][A-Za-z0-9]*)+/[A-Za-z][A-Za-z0-9]*")
_RESOURCE_ID = re.compile(
    rf"/subscriptions/(?P<subscription>{_GUID})"
    r"/resourceGroups/(?P<resource_group>[A-Za-z0-9][A-Za-z0-9._()-]{0,89})"
    r"/providers/(?P<resource_type>"
    + _RESOURCE_TYPE.pattern
    + r")/(?P<name>[A-Za-z0-9][A-Za-z0-9._()-]{0,259})",
    re.IGNORECASE | re.ASCII,
)
_API_VERSION = re.compile(r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2})(?:-preview)?")
_LOCATION = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[ -][A-Za-z0-9]+)*")
_CONNECTED_CLUSTER = "microsoft.kubernetes/connectedclusters"
_CLUSTER_WORKLOAD = "connectedClusters.workloadIdentityEnabled"
_CLUSTER_OIDC = "connectedClusters.oidcIssuerAvailable"
_CLUSTER_FACTS = frozenset(
    {
        _CLUSTER_WORKLOAD,
        _CLUSTER_OIDC,
    }
)
_REFERENCE_FIELDS = MappingProxyType({
    "extendedLocation": (None, ("extendedLocation", "name")),
    "customLocations.hostResourceId": (
        "microsoft.extendedlocation/customlocations", ("properties", "hostResourceId"),
    ),
})


class ArmResourceError(ValueError):
    """A stable error category whose text cannot contain untrusted values.

    `attempts` counts the calls a list started against its budget before it
    failed, so a caller can report them apart from what it read. `detail` is
    a sentence of Site Ops' own that follows the category's text and names a
    local cause, such as a process Site Ops could not confirm had stopped. It
    never holds text from Azure, a tool or an input.
    """

    def __init__(self, code: str, *, attempts: int = 0, detail: str | None = None):
        if code not in _ERROR_TEXT:
            raise ValueError("Unsupported ARM resource error code.")
        self.code = code
        self.attempts = attempts
        self.detail = detail
        super().__init__(_ERROR_TEXT[code] if detail is None else f"{_ERROR_TEXT[code]} {detail}")


def _validated_api_version(api_version: str) -> None:
    if not isinstance(api_version, str) or not (version := _API_VERSION.fullmatch(api_version)):
        raise ArmResourceError("INVALID_API_VERSION")
    try:
        date.fromisoformat(version.group("date"))
    except ValueError:
        raise ArmResourceError("INVALID_API_VERSION") from None


def _validated_parts(value: str, expected_type: str, api_version: str) -> re.Match[str]:
    _validated_api_version(api_version)
    if (
        not isinstance(expected_type, str)
        or len(expected_type) > 128
        or not _RESOURCE_TYPE.fullmatch(expected_type)
    ):
        raise ArmResourceError("INVALID_TYPE")
    if not isinstance(value, str) or len(value) > 512:
        raise ArmResourceError("INVALID_ID")
    match = _RESOURCE_ID.fullmatch(value)
    if match is None:
        raise ArmResourceError("INVALID_ID")
    if match.group("resource_type").casefold() != expected_type.casefold():
        raise ArmResourceError("TYPE_MISMATCH")
    return match


@dataclass(frozen=True)
class ArmResourceRef:
    """An explicitly selected top-level ARM resource and pinned API version."""

    resource_id: str = field(repr=False)
    subscription: str
    resource_group: str
    resource_type: str
    name: str
    api_version: str

    def __post_init__(self) -> None:
        match = _validated_parts(self.resource_id, self.resource_type, self.api_version)
        if any(
            not isinstance(value, str) or value.casefold() != match.group(key).casefold()
            for key, value in (
                ("subscription", self.subscription),
                ("resource_group", self.resource_group),
                ("name", self.name),
            )
        ):
            raise ArmResourceError("INVALID_ID")


@dataclass(frozen=True)
class ArmResourceObservation:
    """Only requested facts and closed ARM references leave the provider adapter."""

    resource_id: str = field(repr=False)
    resource_type: str
    location: str
    name: str
    facts: Mapping[str, bool]
    references: Mapping[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.facts, Mapping):
            raise ArmResourceError("INVALID_OBSERVATION")
        facts = dict(self.facts)
        if any(
            name not in _CLUSTER_FACTS or type(value) is not bool for name, value in facts.items()
        ):
            raise ArmResourceError("INVALID_OBSERVATION")
        object.__setattr__(self, "facts", MappingProxyType(facts))
        if not isinstance(self.references, Mapping):
            raise ArmResourceError("INVALID_OBSERVATION")
        references = dict(self.references)
        for name, value in references.items():
            if (
                name not in _REFERENCE_FIELDS or not isinstance(value, str)
                or len(value) > 512 or not _RESOURCE_ID.fullmatch(value)
            ):
                raise ArmResourceError("INVALID_OBSERVATION")
        object.__setattr__(self, "references", MappingProxyType(references))


@runtime_checkable
class ArmResourceReader(Protocol):
    identity: CapabilityProviderIdentity

    def read(
        self, ref: ArmResourceRef, *, facts: frozenset[str] = frozenset(),
        references: frozenset[str] = frozenset(),
    ) -> ArmResourceObservation: ...

    def list_children(
        self, request: ListRequest, *, deadline: float | None,
        stop_requested: threading.Event | None = None,
        verified_parent: ArmResourceObservation | None = None,
    ) -> ListResult: ...


_COLLECTION_PATH = re.compile(r"[A-Za-z][A-Za-z0-9.]*(?:/[A-Za-z][A-Za-z0-9.]*)*")
_CHILD_TYPE = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:\.[A-Za-z][A-Za-z0-9]*)+(?:/[A-Za-z][A-Za-z0-9]*)+")
_CHILD_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._()-]{0,259}", re.ASCII)
_CONTINUATION = re.compile(r"\$?[A-Za-z][A-Za-z0-9]*")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def ascii_fold(value: str) -> str:
    """Fold only ASCII letters, as ARM compares names and types."""
    return value.translate(_ASCII_LOWER)


def finite_seconds(value: object) -> float | None:
    """`value` as a float when it is an int or a float, not a bool, and finite as a float, else None.

    An int too large for a float is not finite here, since it could not be added to a clock reading.
    """
    if type(value) not in (int, float):
        return None
    try:
        seconds = float(value)
    except OverflowError:
        return None
    return seconds if math.isfinite(seconds) else None


@dataclass(frozen=True)
class ListBudget:
    """What one list may use: Azure calls, children, stdout bytes, seconds in all and per call.

    A reader can bound each call more tightly than `call_seconds` allows, and refuses a list whose
    per call bound it cannot give, as the Azure CLI reader does above one minute.
    """

    calls: int
    children: int
    output_bytes: int
    seconds: float
    call_seconds: float

    def __post_init__(self) -> None:
        # A list needs a call for the parent and at least one page.
        if (
            any(type(value) is not int for value in (self.calls, self.children, self.output_bytes))
            or self.calls < 2 or self.children < 1 or self.output_bytes < 1
            or not all((finite_seconds(value) or 0) > 0 for value in (self.seconds, self.call_seconds))
        ):
            raise ValueError("A list budget needs positive, finite bounds and at least two calls.")


@dataclass(frozen=True)
class ListDefinition:
    """One list the engine can read: a parent, the children under it, and how to project them.

    The parent is a top level resource read at `parent_api_version`. Its
    children live at `{parent ID}/{collection_path}` and are read at
    `child_api_version`. The engine checks only what ARM guarantees for each
    child: its ID, type and name. `project` owns every other check. It takes
    one raw child and returns its closed item, or raises `ArmResourceError`
    with `INVALID_OBSERVATION`, so nothing else of the child leaves the
    adapter. `continuation` names the query parameter that a `nextLink`
    carries beside `api-version`.
    """

    parent_type: str
    parent_api_version: str
    collection_path: str
    child_type: str
    child_api_version: str
    project: Callable[[Mapping[str, object]], Mapping[str, object]] = field(repr=False)
    budget: ListBudget
    continuation: str

    def __post_init__(self) -> None:
        for version in (self.parent_api_version, self.child_api_version):
            _validated_api_version(version)
        if (
            not isinstance(self.parent_type, str) or not _RESOURCE_TYPE.fullmatch(self.parent_type)
            or not isinstance(self.child_type, str) or not _CHILD_TYPE.fullmatch(self.child_type)
            or not isinstance(self.collection_path, str) or not _COLLECTION_PATH.fullmatch(self.collection_path)
            or not callable(self.project) or not isinstance(self.budget, ListBudget)
            or not isinstance(self.continuation, str) or not _CONTINUATION.fullmatch(self.continuation)
        ):
            raise ValueError("The list definition is invalid.")


@dataclass(frozen=True)
class ListRequest:
    """A list of `definition`'s children under one parent, read at the definition's parent API."""

    definition: ListDefinition
    parent: ArmResourceRef

    def __post_init__(self) -> None:
        if not isinstance(self.definition, ListDefinition) or not isinstance(self.parent, ArmResourceRef):
            raise ArmResourceError("INVALID_ID")
        if ascii_fold(self.parent.resource_type) != ascii_fold(self.definition.parent_type):
            raise ArmResourceError("TYPE_MISMATCH")
        if self.parent.api_version != self.definition.parent_api_version:
            raise ArmResourceError("INVALID_API_VERSION")


@dataclass(frozen=True)
class ListResult:
    """A complete list: the parent ID Azure returned and every projected child, sorted by ID.

    `calls` counts the calls the list made against its budget, `pages` the
    pages it read and `output_bytes` the output it read, including any
    lookup the provider needed before its first request.
    """

    parent_id: str = field(repr=False)
    items: tuple[Mapping[str, object], ...] = field(repr=False)
    calls: int
    pages: int
    output_bytes: int


def filter_items(
    items: tuple[Mapping[str, object], ...], filter: Mapping[str, str] | None,
) -> tuple[Mapping[str, object], ...]:
    """Keep the items whose every filtered field equals its literal, ignoring ASCII case only.

    `None` keeps every item. An empty filter, or one with a value that is
    not a string, raises `ValueError`.
    """
    if filter is None:
        return tuple(items)
    if (
        not isinstance(filter, Mapping) or not filter
        or not all(isinstance(name, str) and isinstance(value, str) for name, value in filter.items())
    ):
        raise ValueError("A filter needs at least one field and literal string values.")
    wanted = {name: ascii_fold(value) for name, value in filter.items()}
    return tuple(
        item for item in items
        if all(isinstance(item.get(name), str) and ascii_fold(item[name]) == value for name, value in wanted.items())
    )


_EXTENSION_FIELDS = ("version", "currentVersion", "releaseTrain", "provisioningState")


def _project_cluster_extension(child: Mapping[str, object]) -> Mapping[str, object]:
    """An Arc cluster extension's closed item: identity, type and version state, verbatim."""
    properties = child.get("properties")
    if not isinstance(properties, Mapping):
        raise ArmResourceError("INVALID_OBSERVATION")
    extension_type = properties.get("extensionType")
    if not isinstance(extension_type, str) or not extension_type.strip():
        raise ArmResourceError("INVALID_OBSERVATION")
    item: dict[str, object] = {"id": child["id"], "name": child["name"], "extensionType": extension_type}
    for name in _EXTENSION_FIELDS:
        value = properties.get(name)
        if value is not None and not isinstance(value, str):
            raise ArmResourceError("INVALID_OBSERVATION")
        item[name] = value
    return MappingProxyType(item)


# A cluster and its extensions, within five Azure calls (the cluster and four
# pages), 64 extensions, 2 MiB of output, 120 seconds and 60 per call.
ARC_CLUSTER_EXTENSIONS = ListDefinition(
    parent_type="Microsoft.Kubernetes/connectedClusters",
    parent_api_version="2026-05-01",
    collection_path="providers/Microsoft.KubernetesConfiguration/extensions",
    child_type="Microsoft.KubernetesConfiguration/extensions",
    child_api_version="2023-05-01",
    project=_project_cluster_extension,
    budget=ListBudget(calls=5, children=64, output_bytes=2 * 1024 * 1024, seconds=120.0, call_seconds=60.0),
    continuation="$skiptoken",
)


def project_list_page(
    definition: ListDefinition, parent_id: str, document: object, seen: set[str],
) -> tuple[list[tuple[str, Mapping[str, object]]], str | None]:
    """Check one page of a list and project its children. Return each item with its sort key, and the `nextLink`.

    A page is an object with a `value` array and a `nextLink` that is absent,
    null or a string. An empty `nextLink` ends the list as an absent or null
    one does, so it returns as None. Each child needs the definition's child
    type, a name that is one ARM name segment and an ID of exactly
    `{parent_id}/{collection_path}/{name}`, all compared ignoring ASCII case.
    A child already in `seen` fails the list, and each new one joins it. The
    sort key is the child's ID with ASCII case folded.
    """
    if not isinstance(definition, ListDefinition) or not isinstance(document, Mapping):
        raise ArmResourceError("INVALID_OBSERVATION")
    children, next_link = document.get("value"), document.get("nextLink")
    if not isinstance(children, list) or (next_link is not None and not isinstance(next_link, str)):
        raise ArmResourceError("INVALID_OBSERVATION")
    prefix = ascii_fold(f"{parent_id}/{definition.collection_path}/")
    child_type = ascii_fold(definition.child_type)
    items = []
    for child in children:
        if not isinstance(child, Mapping):
            raise ArmResourceError("INVALID_OBSERVATION")
        child_id, kind, name = child.get("id"), child.get("type"), child.get("name")
        if (
            not isinstance(name, str) or not _CHILD_NAME.fullmatch(name)
            or not isinstance(child_id, str) or ascii_fold(child_id) != prefix + ascii_fold(name)
            or not isinstance(kind, str) or ascii_fold(kind) != child_type
        ):
            raise ArmResourceError("INVALID_OBSERVATION")
        key = ascii_fold(child_id)
        if key in seen:
            raise ArmResourceError("INVALID_OBSERVATION")
        seen.add(key)
        item = definition.project(child)
        if not isinstance(item, Mapping):
            raise ArmResourceError("INVALID_OBSERVATION")
        items.append((key, item))
    return items, None if next_link == "" else next_link


def parse_arm_resource_id(value: str, *, expected_type: str, api_version: str) -> ArmResourceRef:
    """Parse only a single subscription-scoped resource with one type/name pair."""
    match = _validated_parts(value, expected_type, api_version)
    return ArmResourceRef(
        resource_id=value,
        subscription=match.group("subscription"),
        resource_group=match.group("resource_group"),
        resource_type=expected_type,
        name=match.group("name"),
        api_version=api_version,
    )


def _validate_requested_facts(ref: ArmResourceRef, facts: frozenset[str]) -> None:
    if (
        not isinstance(facts, frozenset)
        or not facts.issubset(_CLUSTER_FACTS)
        or (facts and ref.resource_type.casefold() != _CONNECTED_CLUSTER)
    ):
        raise ArmResourceError("UNSUPPORTED_FACT")


def validate_arm_reference_fields(resource_type: str, references: frozenset[str]) -> None:
    """Admit only closed relationship fields for their supported source resource."""
    if not isinstance(resource_type, str) or not isinstance(references, frozenset):
        raise ArmResourceError("UNSUPPORTED_REFERENCE")
    for name in references:
        if name not in _REFERENCE_FIELDS:
            raise ArmResourceError("UNSUPPORTED_REFERENCE")
        source_type, _ = _REFERENCE_FIELDS[name]
        if source_type is not None and resource_type.casefold() != source_type:
            raise ArmResourceError("UNSUPPORTED_REFERENCE")


def normalize_arm_resource_references(
    ref: ArmResourceRef, document: Mapping[str, object], *, references: frozenset[str],
) -> dict[str, str]:
    """Project selected ARM IDs without returning arbitrary provider properties."""
    if not isinstance(ref, ArmResourceRef):
        raise ArmResourceError("INVALID_ID")
    validate_arm_reference_fields(ref.resource_type, references)
    if not isinstance(document, Mapping):
        raise ArmResourceError("INVALID_OBSERVATION")
    result: dict[str, str] = {}
    for name in sorted(references):
        value: object = document
        for part in _REFERENCE_FIELDS[name][1]:
            if not isinstance(value, Mapping) or part not in value:
                raise ArmResourceError("INVALID_OBSERVATION")
            value = value[part]
        if not isinstance(value, str) or len(value) > 512 or not _RESOURCE_ID.fullmatch(value):
            raise ArmResourceError("INVALID_OBSERVATION")
        result[name] = value
    return result


def normalize_arm_resource_facts(
    ref: ArmResourceRef, document: Mapping[str, object], *, facts: frozenset[str]
) -> dict[str, bool]:
    """Extract only requested boolean facts from a private, bounded ARM document."""
    if not isinstance(ref, ArmResourceRef):
        raise ArmResourceError("INVALID_ID")
    _validate_requested_facts(ref, facts)
    if not isinstance(document, Mapping):
        raise ArmResourceError("INVALID_OBSERVATION")
    if not facts:
        return {}
    properties = document.get("properties")
    if not isinstance(properties, Mapping):
        raise ArmResourceError("INVALID_OBSERVATION")
    observed: dict[str, bool] = {}
    if _CLUSTER_WORKLOAD in facts:
        security_profile = properties.get("securityProfile")
        if security_profile is None:
            observed[_CLUSTER_WORKLOAD] = False
        else:
            if not isinstance(security_profile, Mapping):
                raise ArmResourceError("INVALID_OBSERVATION")
            workload_profile = security_profile.get("workloadIdentity")
            if workload_profile is None:
                observed[_CLUSTER_WORKLOAD] = False
            else:
                if not isinstance(workload_profile, Mapping):
                    raise ArmResourceError("INVALID_OBSERVATION")
                enabled = workload_profile.get("enabled")
                if type(enabled) is not bool:
                    raise ArmResourceError("INVALID_OBSERVATION")
                observed[_CLUSTER_WORKLOAD] = enabled
    if _CLUSTER_OIDC in facts:
        oidc_profile = properties.get("oidcIssuerProfile")
        if oidc_profile is None:
            observed[_CLUSTER_OIDC] = False
        else:
            if not isinstance(oidc_profile, Mapping):
                raise ArmResourceError("INVALID_OBSERVATION")
            issuer = oidc_profile.get("issuerUrl")
            if issuer is not None and not isinstance(issuer, str):
                raise ArmResourceError("INVALID_OBSERVATION")
            observed[_CLUSTER_OIDC] = bool(issuer and issuer.strip())
    return observed


def validate_arm_observation(ref: ArmResourceRef, observation: ArmResourceObservation) -> None:
    """Reject a provider response that cannot be tied to the requested resource."""
    if not isinstance(ref, ArmResourceRef) or not isinstance(observation, ArmResourceObservation):
        raise ArmResourceError("INVALID_OBSERVATION")
    try:
        returned = parse_arm_resource_id(
            observation.resource_id,
            expected_type=ref.resource_type,
            api_version=ref.api_version,
        )
    except ArmResourceError:
        raise ArmResourceError("INVALID_OBSERVATION") from None
    if (
        returned.resource_id.casefold() != ref.resource_id.casefold()
        or not isinstance(observation.resource_type, str)
        or observation.resource_type.casefold() != ref.resource_type.casefold()
        or not isinstance(observation.name, str)
        or observation.name.casefold() != ref.name.casefold()
        or not isinstance(observation.location, str)
        or len(observation.location) > 128
        or not _LOCATION.fullmatch(observation.location)
    ):
        raise ArmResourceError("INVALID_OBSERVATION")
    _validate_requested_facts(ref, frozenset(observation.facts))
    validate_arm_reference_fields(ref.resource_type, frozenset(observation.references))


def _azure_cli_reader() -> ArmResourceReader:
    from siteops.arm_resources_azure_cli import AzureCliArmReader

    return AzureCliArmReader()


_READERS: dict[str, Callable[[], ArmResourceReader]] = {"azure-cli": _azure_cli_reader}


def new_arm_reader(selected: str = "azure-cli") -> ArmResourceReader:
    """Construct only the operator-selected adapter, with no provider fallback."""
    if not isinstance(selected, str) or selected not in _READERS:
        raise ArmResourceError("UNSUPPORTED_PROVIDER")
    return _READERS[selected]()
