# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read an explicitly selected ARM resource, or list its children, with the existing Azure CLI session."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import parse_qsl, urlsplit

from siteops import azure_cli_errors, process_supervision
from siteops.arm_resources import (
    ArmResourceError,
    ArmResourceObservation,
    ArmResourceRef,
    ListRequest,
    ListResult,
    _validate_requested_facts,
    ascii_fold,
    finite_seconds,
    normalize_arm_resource_facts,
    normalize_arm_resource_references,
    parse_arm_resource_id,
    project_list_page,
    validate_arm_observation,
    validate_arm_reference_fields,
)
from siteops.compilation import VersionProvenance, resolve_tool_from_path
from siteops.planning import CapabilityProviderIdentity
from siteops.user_agent import azure_cli_environment

# Azure CLI can take tens of seconds on a busy Windows host only to start and
# report that no account is signed in. One minute leaves room for that, matches
# the bound on each `az resource show` poll in wait steps, and still stops a
# read that hangs.
_CLI_TIMEOUT_SECONDS = 60.0
_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_MAX_STDERR_BYTES = 32 * 1024
# Any nonempty value turns off Azure CLI's TLS certificate verification.
_TLS_VARIABLE = "AZURE_CLI_DISABLE_CONNECTION_VERIFICATION"
# Azure CLI takes longer than this only to start, so a list starts no call with less left.
_MIN_CALL_SECONDS = 1.0
_VISIBLE_ASCII = re.compile(r"[!-~]+")
# An authority Site Ops sends a request to: a DNS name of letters, digits and inner hyphens in dotted
# labels, or an IPv6 address in brackets, then an optional port of digits. Nothing else, so every URL
# parser reads the same host from it.
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_AUTHORITY = re.compile(rf"(?:(?P<name>{_LABEL}(?:\.{_LABEL})*)|\[(?P<ipv6>[0-9A-Fa-f:.]+)\])(?::(?P<port>[0-9]{{1,5}}))?")
# Other URL parsers read a name whose last label is a number, decimal or `0x`, as an IPv4 address.
_NUMERIC_LABEL = re.compile(r"[0-9]+|0[Xx][0-9A-Fa-f]*")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document: dict[str, Any] = {}
    for name, value in pairs:
        if name in document:
            raise ArmResourceError("INVALID_OBSERVATION")
        document[name] = value
    return document


def _run_az(
    argv: list[str], *, command: azure_cli_errors.Command, timeout: float | None = None,
    input: bytes | None = None, stdout_limit: int | None = None, environment: Mapping[str, str] | None = None,
) -> tuple[int, bytes, bytes]:
    """Run one bounded az call. `timeout` can shorten the one-minute limit, never extend it.

    `command` names the Azure CLI command `argv` runs, for reading its stderr.
    The limit counts from the call, so process startup is charged to it.
    `input` reaches Azure CLI on stdin. A list passes the output it has left
    as `stdout_limit`: stdout past it is `READ_INCOMPLETE`, and stderr past
    its bound `FAILED`. Without it, output past either bound is
    `RESPONSE_LIMIT`. `environment` is the one `azure_cli_environment`
    returned for the caller, else a new one.
    """
    limit = _CLI_TIMEOUT_SECONDS if timeout is None else min(timeout, _CLI_TIMEOUT_SECONDS)
    try:
        completed = process_supervision.run(
            argv,
            timeout=limit,
            env=azure_cli_environment() if environment is None else environment,
            stdout_limit=_MAX_RESPONSE_BYTES if stdout_limit is None else stdout_limit,
            stderr_limit=_MAX_STDERR_BYTES,
            tool="Azure CLI",
            input=input,
        )
    except process_supervision.ProcessStartError:
        raise ArmResourceError("TOOL_MISSING") from None
    except (OSError, ValueError):
        raise ArmResourceError("FAILED") from None
    except process_supervision.OutputLimitError as error:
        if stdout_limit is None:
            raise ArmResourceError("RESPONSE_LIMIT") from None
        raise ArmResourceError("READ_INCOMPLETE" if error.stream == "standard output" else "FAILED") from None
    except subprocess.TimeoutExpired as error:
        # The process tree has stopped. Azure CLI can write its error before
        # it exits, so a recognized error names the cause more accurately than
        # the deadline does.
        code = azure_cli_errors.classify(error.stderr or b"", command=command)
        raise ArmResourceError("TIMEOUT" if code == "FAILED" else code) from None
    except process_supervision.ProcessSupervisionError as error:
        # Site Ops wrote this message, about the Azure CLI call itself.
        raise ArmResourceError("FAILED", detail=str(error)) from None
    return completed.returncode, completed.stdout, completed.stderr


class AzureCliArmReader:
    """Bounded, read-only Azure CLI calls with the selected local az session.

    `az_path` is the absolute path of the Azure CLI to run, such as the one
    a plan bound. Without it, `az` comes from PATH for each call. A list
    reads the cloud's ARM endpoint with `az cloud show` before its first
    request, and starts no request unless that endpoint names only an
    `https` host and its port. It sends each request on stdin as the
    absolute URL Azure CLI would build from the request path: the endpoint
    as configured, then the path. So a later change to the cloud's
    configuration cannot send the request elsewhere, and Azure CLI attaches
    the cloud's ARM token as it would for that path, only while the
    configuration still names that endpoint. The reader keeps the endpoint
    for its later lists on any thread that run the same Azure CLI with the
    same environment. A read or list starts no process while the
    environment it gives Azure CLI sets
    `AZURE_CLI_DISABLE_CONNECTION_VERIFICATION`, which turns off TLS
    certificate verification for any nonempty value.
    """

    identity = CapabilityProviderIdentity(
        name="azure-cli", version=None, version_provenance=VersionProvenance.UNKNOWN
    )

    def __init__(self, az_path: str | None = None) -> None:
        self._az_path = az_path
        self._endpoint_lock = threading.Lock()
        # The configuration a lookup ran with, and the endpoint it found. Both are immutable.
        self._endpoint: tuple[tuple[str, tuple[tuple[str, str], ...]], _Endpoint] | None = None

    def _tool(self) -> str:
        if self._az_path is not None:
            tool = self._az_path
        else:
            try:
                tool = resolve_tool_from_path("az")
            except OSError:
                raise ArmResourceError("TOOL_MISSING") from None
        if not isinstance(tool, str) or not Path(tool).is_absolute():
            raise ArmResourceError("TOOL_MISSING")
        return tool

    def read(
        self, ref: ArmResourceRef, *, facts: frozenset[str] = frozenset(),
        references: frozenset[str] = frozenset(),
    ) -> ArmResourceObservation:
        try:
            return self._read(ref, facts=facts, references=references)
        except KeyboardInterrupt:
            raise ArmResourceError("CANCELLED") from None

    def _read(
        self, ref: ArmResourceRef, *, facts: frozenset[str] = frozenset(),
        references: frozenset[str] = frozenset(),
    ) -> ArmResourceObservation:
        if not isinstance(ref, ArmResourceRef):
            raise ArmResourceError("INVALID_ID")
        _validate_requested_facts(ref, facts)
        validate_arm_reference_fields(ref.resource_type, references)
        parsed = parse_arm_resource_id(
            ref.resource_id, expected_type=ref.resource_type, api_version=ref.api_version
        )
        if parsed != ref:
            raise ArmResourceError("INVALID_ID")
        environment = azure_cli_environment()
        if _verification_disabled(environment):
            raise ArmResourceError("TLS_VERIFICATION_DISABLED")
        tool = self._tool()
        argv = [
            tool,
            "resource",
            "show",
            "--ids",
            ref.resource_id,
            "--api-version",
            ref.api_version,
            "--subscription",
            ref.subscription,
            "--output",
            "json",
            "--only-show-errors",
        ]
        return_code, stdout, stderr = _run_az(argv, command=azure_cli_errors.Command.SDK, environment=environment)
        if return_code:
            raise ArmResourceError(azure_cli_errors.classify(stderr, command=azure_cli_errors.Command.SDK))
        document = _json_document(stdout)
        if not isinstance(document, dict):
            raise ArmResourceError("INVALID_OBSERVATION")
        observation = ArmResourceObservation(
            resource_id=document.get("id"),
            resource_type=document.get("type"),
            location=document.get("location"),
            name=document.get("name"),
            facts=normalize_arm_resource_facts(ref, document, facts=facts),
            references=normalize_arm_resource_references(ref, document, references=references),
        )
        validate_arm_observation(ref, observation)
        return observation

    def list_children(
        self, request: ListRequest, *, deadline: float | None,
        stop_requested: threading.Event | None = None,
        verified_parent: ArmResourceObservation | None = None,
    ) -> ListResult:
        """List the children `request` names with `az rest`, and return them only once every page is read.

        First the list checks the cloud's ARM endpoint, unless the reader
        holds it for the same Azure CLI and environment, and raises
        `INVALID_ENDPOINT` before any request unless the endpoint names only
        an `https` host and its port. Then it reads the parent, unless
        `verified_parent` is an earlier observation of the same resource.
        Each request reaches Azure CLI on stdin as an absolute URL that
        starts with that endpoint as configured. A page whose `nextLink` is absent,
        null or empty is the last. The list ends by the earlier of
        `deadline`, a `time.monotonic()` value or None, and the definition's
        own bound, which counts from this call. Each call gets the
        definition's per call bound or the time left. That bound is at most
        the minute any Azure CLI call here may take, and a definition with a
        longer one raises `ValueError` before any call. No call starts once
        `stop_requested` is set, or with less than a second left. A
        `nextLink` is followed only within the origin of the endpoint the
        list checked, the list's path and a query of
        exactly `api-version` and the definition's continuation parameter,
        whose value never repeats. Errors carry the number of `az rest`
        calls the list started as `attempts`. A `deadline` that is not a
        finite number raises `ValueError`. None, not infinity, leaves the
        list to its own bound.
        """
        listing: _Listing | None = None
        try:
            listing = _Listing(self, request, deadline, stop_requested)
            return listing.run(verified_parent)
        except KeyboardInterrupt:
            raise ArmResourceError("CANCELLED", attempts=listing.calls if listing else 0) from None
        except ArmResourceError as error:
            raise ArmResourceError(
                error.code, attempts=listing.calls if listing else 0, detail=error.detail,
            ) from None

    def _cloud_endpoint(self, configuration: tuple[str, tuple[tuple[str, str], ...]]) -> _Endpoint | None:
        with self._endpoint_lock:
            kept = self._endpoint
        return kept[1] if kept is not None and kept[0] == configuration else None

    def _keep_cloud_endpoint(
        self, configuration: tuple[str, tuple[tuple[str, str], ...]], endpoint: _Endpoint,
    ) -> None:
        with self._endpoint_lock:
            self._endpoint = (configuration, endpoint)


class _Endpoint(NamedTuple):
    """The cloud's ARM endpoint a list checked."""

    # As configured, without its trailing slash: what Azure CLI puts before a relative request path.
    base: str
    # The lowercase host and the port, to compare a `nextLink`'s authority with.
    origin: tuple[str, int]


def _configuration(tool: str, environment: Mapping[str, str]) -> tuple[str, tuple[tuple[str, str], ...]]:
    """What selects Azure CLI's cloud for a call: the tool and every variable of its environment."""
    return tool, tuple(sorted(environment.items()))


def _json_document(stdout: bytes) -> object:
    try:
        return json.loads(stdout.decode("utf-8"), object_pairs_hook=_unique_object)
    # Undecodable bytes, malformed JSON and an integer longer than Python converts are all ValueErrors.
    except (ValueError, RecursionError):
        raise ArmResourceError("INVALID_OBSERVATION") from None


def _verification_disabled(environment: Mapping[str, str]) -> bool:
    """Whether the environment turns off Azure CLI's TLS verification. Windows names ignore case."""
    if os.name == "nt":
        return any(value for name, value in environment.items() if name.upper() == _TLS_VARIABLE)
    return bool(environment.get(_TLS_VARIABLE))


def _request(base: str, path: str) -> bytes:
    """An absolute URL for `az rest --url @-`: the checked endpoint as configured, then a path of visible ASCII.

    This is the URL Azure CLI builds itself for the relative path, so its rule for the ARM token, a
    prefix of the configured endpoint in 2.70.0 and the same origin in 2.94.1, attaches the token as it
    would for that path. Azure CLI sends an absolute URL as it is, whatever the cloud's configuration
    says by then. It fills a `{subscriptionId}` placeholder, so braces never pass. The path starts with
    one `/` and holds no `://`, and the URL fits within the input bound.
    """
    if (
        not path.startswith("/") or path.startswith("//")
        or not _VISIBLE_ASCII.fullmatch(path) or "{" in path or "}" in path or "://" in path
    ):
        raise ArmResourceError("INVALID_OBSERVATION")
    url = f"{base}{path}"
    if len(url) > process_supervision.INPUT_LIMIT_BYTES:
        raise ArmResourceError("INVALID_OBSERVATION")
    return url.encode("ascii")


def _authority(netloc: str) -> tuple[str, int] | None:
    """The lowercase host and the port of a valid authority, 443 when it names none, or None."""
    match = _AUTHORITY.fullmatch(netloc)
    if match is None:
        return None
    port = 443 if match["port"] is None else int(match["port"])
    if not 0 < port < 65536:
        return None
    try:
        if match["ipv6"] is not None:
            return str(ipaddress.IPv6Address(match["ipv6"])), port
        name = match["name"]
        if len(name) > 253:
            return None
        if _NUMERIC_LABEL.fullmatch(name.rsplit(".", 1)[-1]):
            ipaddress.IPv4Address(name)
    except ValueError:
        return None
    return name.lower(), port


def _https_origin(url: str, *, code: str = "INVALID_OBSERVATION") -> tuple[str, int]:
    """The host and port of an `https` URL whose authority is a host and an optional port, without a fragment.

    `code` is the error for any other URL: a server's response is invalid, a configured endpoint is not.
    """
    if not isinstance(url, str) or not _VISIBLE_ASCII.fullmatch(url) or "#" in url:
        raise ArmResourceError(code)
    try:
        # Raises ValueError, such as for an unclosed bracket in the host.
        parts = urlsplit(url)
    except ValueError:
        raise ArmResourceError(code) from None
    origin = _authority(parts.netloc) if parts.scheme == "https" else None
    if origin is None:
        raise ArmResourceError(code)
    return origin


def _cloud_arm_origin(endpoint: object) -> tuple[str, int]:
    """The host and port of the cloud's ARM endpoint, which names only an `https` host and its port.

    An `http` endpoint, or one with a path or query, which Azure CLI puts before any relative request
    path, fails before any request.
    """
    origin = _https_origin(endpoint, code="INVALID_ENDPOINT")
    if urlsplit(endpoint).path not in ("", "/") or "?" in endpoint:
        raise ArmResourceError("INVALID_ENDPOINT")
    return origin


def _cloud_arm_endpoint(endpoint: object) -> _Endpoint:
    """The checked ARM endpoint, spelled as configured without its trailing slash, as Azure CLI joins a path to it."""
    origin = _cloud_arm_origin(endpoint)
    return _Endpoint(endpoint.rstrip("/"), origin)


class _Listing:
    """One list's state: its tool, environment, deadline and what it has used of its budget."""

    def __init__(
        self, reader: AzureCliArmReader, request: ListRequest, deadline: float | None,
        stop_requested: threading.Event | None,
    ) -> None:
        if not isinstance(request, ListRequest):
            raise ArmResourceError("INVALID_ID")
        if deadline is not None and finite_seconds(deadline) is None:
            raise ValueError("A list deadline is a finite time.monotonic() value or None.")
        self.reader, self.definition, self.parent = reader, request.definition, request.parent
        budget = self.definition.budget
        if budget.call_seconds > _CLI_TIMEOUT_SECONDS:
            raise ValueError("A list's per call bound is at most the one minute an Azure CLI call may take.")
        own = time.monotonic() + budget.seconds
        self.deadline = own if deadline is None else min(deadline, own)
        self.stop_requested = stop_requested
        self.bytes_left = budget.output_bytes
        self.calls = self.pages = self.output_bytes = 0
        self.environment = azure_cli_environment()
        if _verification_disabled(self.environment):
            raise ArmResourceError("TLS_VERIFICATION_DISABLED")
        self.tool = reader._tool()

    def run(self, verified_parent: ArmResourceObservation | None) -> ListResult:
        definition = self.definition
        # Every request goes to this endpoint as an absolute URL, so it is checked before any request.
        endpoint = self._cloud_endpoint()
        parent_id = self._parent_id(verified_parent, endpoint)
        collection = f"{self.parent.resource_id}/{definition.collection_path}"
        payload = _request(endpoint.base, f"{collection}?api-version={definition.child_api_version}")
        seen: set[str] = set()
        tokens: set[str] = set()
        items: list[tuple[str, Mapping[str, object]]] = []
        while True:
            document = self._rest(payload)
            self.pages += 1
            page, next_link = project_list_page(definition, parent_id, document, seen)
            items.extend(page)
            if len(items) > definition.budget.children:
                raise ArmResourceError("READ_INCOMPLETE")
            if next_link is None:
                break
            # The parent's call counts whether or not it ran, so pages never exceed the rest.
            if self.pages >= definition.budget.calls - 1:
                raise ArmResourceError("READ_INCOMPLETE")
            payload = self._next_payload(next_link, collection, tokens, endpoint)
        items.sort(key=lambda entry: entry[0])
        return ListResult(
            parent_id=parent_id, items=tuple(item for _, item in items), calls=self.calls,
            pages=self.pages, output_bytes=self.output_bytes,
        )

    def _parent_id(self, verified: ArmResourceObservation | None, endpoint: _Endpoint) -> str:
        definition, parent = self.definition, self.parent
        if (
            isinstance(verified, ArmResourceObservation)
            and isinstance(verified.resource_id, str) and isinstance(verified.resource_type, str)
            and ascii_fold(verified.resource_id) == ascii_fold(parent.resource_id)
            and ascii_fold(verified.resource_type) == ascii_fold(definition.parent_type)
        ):
            return verified.resource_id
        document = self._rest(
            _request(endpoint.base, f"{parent.resource_id}?api-version={definition.parent_api_version}"),
        )
        if not isinstance(document, dict):
            raise ArmResourceError("INVALID_OBSERVATION")
        returned, kind, name = document.get("id"), document.get("type"), document.get("name")
        if not isinstance(returned, str) or not isinstance(kind, str) or not isinstance(name, str):
            raise ArmResourceError("INVALID_OBSERVATION")
        # The request was checked, so a response of another resource is the response's fault, as for a read.
        try:
            parse_arm_resource_id(
                returned, expected_type=definition.parent_type, api_version=definition.parent_api_version,
            )
        except ArmResourceError:
            raise ArmResourceError("INVALID_OBSERVATION") from None
        if (
            ascii_fold(kind) != ascii_fold(definition.parent_type)
            or ascii_fold(returned) != ascii_fold(parent.resource_id)
            or ascii_fold(name) != ascii_fold(parent.name)
        ):
            raise ArmResourceError("INVALID_OBSERVATION")
        return returned

    def _next_payload(self, next_link: str, collection: str, tokens: set[str], endpoint: _Endpoint) -> bytes:
        # The server's authority counts only as an origin. The request goes to the endpoint as configured.
        if _https_origin(next_link) != endpoint.origin:
            raise ArmResourceError("INVALID_OBSERVATION")
        parts = urlsplit(next_link)
        if ascii_fold(parts.path) != ascii_fold(collection):
            raise ArmResourceError("INVALID_OBSERVATION")
        # The server's own spelling of the path and query goes on, checked first against the input rules.
        payload = _request(endpoint.base, f"{parts.path}?{parts.query}")
        try:
            pairs = parse_qsl(parts.query, keep_blank_values=True, strict_parsing=True)
        except ValueError:
            raise ArmResourceError("INVALID_OBSERVATION") from None
        values = {ascii_fold(key): value for key, value in pairs}
        continuation = ascii_fold(self.definition.continuation)
        token = values.get(continuation)
        if (
            len(pairs) != 2 or set(values) != {"api-version", continuation}
            or values["api-version"] != self.definition.child_api_version
            or not token or token in tokens
        ):
            raise ArmResourceError("INVALID_OBSERVATION")
        tokens.add(token)
        return payload

    def _cloud_endpoint(self) -> _Endpoint:
        configuration = _configuration(self.tool, self.environment)
        endpoint = self.reader._cloud_endpoint(configuration)
        if endpoint is None:
            document = self._call(
                [self.tool, "cloud", "show", "--output", "json", "--only-show-errors"], None,
                command=azure_cli_errors.Command.LOCAL,
            )
            endpoints = document.get("endpoints") if isinstance(document, dict) else None
            configured = endpoints.get("resourceManager") if isinstance(endpoints, dict) else None
            # This list goes on with what its own lookup found, whatever another thread keeps.
            endpoint = _cloud_arm_endpoint(configured)
            self.reader._keep_cloud_endpoint(configuration, endpoint)
        return endpoint

    def _rest(self, payload: bytes) -> object:
        return self._call(
            [self.tool, "rest", "--method", "get", "--url", "@-", "--output", "json", "--only-show-errors"],
            payload, command=azure_cli_errors.Command.REST, counted=True,
        )

    def _call(
        self, argv: list[str], payload: bytes | None, *, command: azure_cli_errors.Command, counted: bool = False,
    ) -> object:
        if self.stop_requested is not None and self.stop_requested.is_set():
            raise ArmResourceError("CANCELLED")
        left = self.deadline - time.monotonic()
        if left < _MIN_CALL_SECONDS:
            raise ArmResourceError("TIMEOUT")
        if self.bytes_left <= 0:
            raise ArmResourceError("READ_INCOMPLETE")
        # Only `az rest` calls count against the budget's calls. The cloud lookup counts toward time and bytes.
        if counted:
            self.calls += 1
        return_code, stdout, stderr = _run_az(
            argv, command=command, timeout=min(self.definition.budget.call_seconds, left), input=payload,
            stdout_limit=self.bytes_left, environment=self.environment,
        )
        self.bytes_left -= len(stdout)
        self.output_bytes += len(stdout)
        if return_code:
            raise ArmResourceError(azure_cli_errors.classify(stderr, command=command))
        return _json_document(stdout)
