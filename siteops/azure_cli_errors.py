# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read a failed Azure CLI call's stderr in the forms of the command that wrote it.

Each command writes its own forms, so the caller names the command, and
`parse` reads only the first error record: the first `ERROR: ` line and
what follows it, or all of stderr when there is no such line.

A closed list of Azure CLI's own messages counts where the record starts:
its refusal to send a token to an endpoint without TLS, which must fill
the line, a subscription it cannot find and a sign in it needs. For a
command with an Azure SDK client, whose responses Azure CLI always frames,
a leading `status code: <status>` also counts.

Otherwise the record counts only in one of the command's own forms:

- `Command.REST`, `az rest`: `<reason phrase>(<response body>)`, or the
  reason phrase alone. The reason phrase is words of letters, or none. The
  body runs from the parenthesis right after it to the parenthesis that
  ends stderr, which only the advice Azure CLI adds to a 401 with a claims
  challenge can follow. The code is a string `error.code` at the root of a
  body that is one JSON document.
- `Command.SDK`, a command that uses an Azure SDK client, such as
  `az resource show`: `(<code>) <message>`, or `Operation returned an
  invalid status '<reason phrase>'` for a response without a code. Without
  an `ERROR: ` line, a leading `Code: <code>` line also counts.
- `Command.DEPLOYMENT`, `az deployment ... create`: its handler prints a
  failed request's raw body as the record, so the record can hold any text
  the server sent. The Azure SDK forms count, and so does a JSON error that
  starts the record and ends its line, across lines if the server wrapped
  it: an ARM error envelope, `{"error": {"code": ...}}`, or the error object
  `az deployment` writes for a deployment it refused before it started.
  Only the code at its root counts, never the text after it.
- `Command.LOCAL`, a command that sends no request, such as `az cloud show`,
  has no server forms.

Anything else is opaque, and no message, body or later line is searched. So
nothing a server wrote names a local failure, and only a code or a reason
phrase in its own position names a response.

The code and reason tuples are shared, so a read, a deployment's
submission and a wait step's poll agree on which codes and reason phrases
mean throttling and which a temporary server fault.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

# ARM's codes for a throttled request (429). AKS's resource provider answers with `Throttled`.
THROTTLING_CODES = ("TooManyRequests", "SubscriptionRequestsThrottled", "TenantRequestsThrottled", "Throttled")
# ARM's codes for a temporary server fault (5xx).
SERVER_ERROR_CODES = ("InternalServerError", "BadGateway", "ServiceUnavailable", "GatewayTimeout", "ServerTimeout")
# The HTTP reason phrases of the same responses, for a response without a code.
THROTTLING_REASONS = ("Too Many Requests",)
SERVER_ERROR_REASONS = ("Internal Server Error", "Bad Gateway", "Service Unavailable", "Gateway Timeout", "Gateway Time-out")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


def folded(value: str) -> str:
    """A code or reason phrase as the tables here compare it: ASCII lowercase, with single spaces."""
    return " ".join(value.split()).translate(_ASCII_LOWER)


_CODES = MappingProxyType({
    **dict.fromkeys(map(folded, THROTTLING_CODES), "THROTTLED"),
    **dict.fromkeys(map(folded, SERVER_ERROR_CODES), "SERVER_ERROR"),
    "authorizationfailed": "FORBIDDEN",
    "linkedauthorizationfailed": "FORBIDDEN",
    "resourcenotfound": "NOT_FOUND",
    "resourcegroupnotfound": "NOT_FOUND",
    "subscriptionnotfound": "SUBSCRIPTION_MISSING",
    "invalidsubscriptionid": "SUBSCRIPTION_MISSING",
})
_REASONS = MappingProxyType({
    **dict.fromkeys(map(folded, THROTTLING_REASONS), "THROTTLED"),
    **dict.fromkeys(map(folded, SERVER_ERROR_REASONS), "SERVER_ERROR"),
    "forbidden": "FORBIDDEN",
    "not found": "NOT_FOUND",
})


class Command(Enum):
    """The Azure CLI command whose stderr is read, which decides the forms it can hold."""

    REST = "az rest"
    SDK = "a command that uses an Azure SDK client"
    DEPLOYMENT = "az deployment create"
    LOCAL = "a command that sends no request"


@dataclass(frozen=True)
class ServerResponse:
    """A response the server sent: its ARM code and HTTP reason phrase as written, each None when absent."""

    code: str | None = None
    reason: str | None = None
    # Azure CLI's advice to sign in again, which it adds after a 401 with a claims challenge.
    sign_in: bool = False


@dataclass(frozen=True)
class LocalDiagnostic:
    """A failure that Azure CLI reports in a message of its own, by its `ArmResourceError` code."""

    category: str


@dataclass(frozen=True)
class Opaque:
    """A record in none of the command's forms. Nothing in it counts."""


_ERROR_LINE = re.compile(r"^ERROR: ", re.MULTILINE)
# Azure CLI 2.94.1's own messages, from `azure.cli.core`: `_profile`, `auth.msal_credentials`,
# `auth.identity`, the advice in `util`, Microsoft Entra ID's `AADSTS` errors, and the refusal of the
# HTTP policy in `aaz` and azure-core to send a token to an `http` endpoint.
_LOCAL_MESSAGES = (
    (
        re.compile(r"Bearer token authentication is not permitted for non-TLS protected \(non-https\) URLs\."
                   r"[ \t]*(?=\r?\n|\Z)"),
        "INVALID_ENDPOINT",
    ),
    (re.compile(r"Subscription '[^'\r\n]*' not found\b|No subscription found\."), "SUBSCRIPTION_MISSING"),
    (
        re.compile(
            r"Please run 'az login'|AADSTS[0-9]+:|Interactive authentication is needed\.|"
            r"User '[^'\r\n]*' does not exist in MSAL token cache\.|Can't find token from MSAL cache\.|"
            r"Could not retrieve credential from local cache for service principal "
        ),
        "NOT_LOGGED_IN",
    ),
)
# A status line that leads the record, which only a command with an Azure SDK client counts: `az rest` writes
# none, and `az deployment ... create` can print a raw body that holds one.
_STATUS = re.compile(r"status code:[ \t]*(?P<status>403|404|429|5[0-9][0-9])\b", re.IGNORECASE)
_STATUS_CATEGORIES = MappingProxyType({"403": "FORBIDDEN", "404": "NOT_FOUND", "429": "THROTTLED"})
# `az rest`: a reason phrase of words of letters, joined by spaces, tabs, hyphens or apostrophes, then the
# body in parentheses right after it. Either can be missing, and the body ends with the last parenthesis.
_REST_RECORD = re.compile(r"(?P<reason>[A-Za-z]+(?:[ \t'-]+[A-Za-z]+)*)?(?:\((?P<body>.*)\))?(?:\r?\n)?", re.DOTALL)
# The advice Azure CLI 2.94.1 adds after a 401 with a claims challenge, in `azure.cli.core.util`.
_SIGN_IN_ADVICE = re.compile(
    r"\r?\nInteractive authentication is needed\. Please run:\r?\naz logout\r?\naz login[ \t]*(?:\r?\n)?\Z"
)
# An Azure SDK client: the ARM code in parentheses leads the message, then a space or the line's end.
# A code can hold dots, underscores and hyphens, such as Microsoft Graph's `Authorization_RequestDenied`.
_SDK_CODE = re.compile(r"\((?P<code>[A-Za-z][A-Za-z0-9._-]{0,63})\)(?=[ \t\r\n]|\Z)")
_SDK_STATUS = re.compile(r"Operation returned an invalid status '(?P<reason>[^'\r\n]*)'")
_CODE_LINE = re.compile(r"[ \t]*Code:[ \t]*(?P<code>[A-Za-z][A-Za-z0-9._-]{0,63})[ \t]*(?=\r?\n|\Z)")
_JSON_SPACE = re.compile(r"[ \t\r\n]*")
_LINE_END = re.compile(r"[ \t]*(?:\r?\n|\Z)")


def _document(text: str) -> object:
    """The JSON document that all of `text` holds, or None."""
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return None


def _envelope_code(document: object) -> str | None:
    """The string `error.code` of an ARM error envelope at the root of `document`, or None."""
    error = document.get("error") if isinstance(document, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def _rest_response(text: str, start: int) -> ServerResponse | Opaque:
    advice = _SIGN_IN_ADVICE.search(text, start)
    record = _REST_RECORD.fullmatch(text, start, len(text) if advice is None else advice.start())
    if record is None or record["reason"] is None and record["body"] is None:
        return Opaque()
    body = record["body"]
    return ServerResponse(None if body is None else _envelope_code(_document(body)), record["reason"], advice is not None)


def _deployment_error(text: str, start: int) -> ServerResponse:
    """The code of the JSON error that starts the record at `start`, if it names one.

    The value is an ARM error envelope, `{"error": {"code": ...}}`, or the error object itself, with a
    message beside its code. It can span lines, as a server wraps it, but must end its last line. What
    follows, such as `az deployment`'s inner errors or another record, is not read.
    """
    try:
        document, end = json.JSONDecoder().raw_decode(text, start)
    except (ValueError, RecursionError):
        return ServerResponse()
    if not isinstance(document, dict) or not _LINE_END.match(text, end):
        return ServerResponse()
    if "error" in document:
        return ServerResponse(_envelope_code(document))
    code, message = document.get("code"), document.get("message")
    return ServerResponse(code if isinstance(code, str) and isinstance(message, str) else None)


def parse(text: str, *, command: Command) -> ServerResponse | LocalDiagnostic | Opaque:
    """What the first error record of `command`'s stderr reports, read only in that command's forms."""
    if not isinstance(command, Command):
        raise TypeError(f"command must be a Command, not {type(command).__name__}")
    line = _ERROR_LINE.search(text)
    start = 0 if line is None else line.end()
    for pattern, category in _LOCAL_MESSAGES:
        if pattern.match(text, start):
            return LocalDiagnostic(category)
    status = _STATUS.match(text, start) if command is Command.SDK else None
    if status is not None:
        return LocalDiagnostic(_STATUS_CATEGORIES.get(status["status"], "SERVER_ERROR"))
    if command is Command.REST:
        return _rest_response(text, start)
    if command is Command.LOCAL:
        return Opaque()
    if (sdk := _SDK_CODE.match(text, start)) is not None:
        return ServerResponse(sdk["code"])
    if (status := _SDK_STATUS.match(text, start)) is not None:
        return ServerResponse(reason=status["reason"])
    if line is None and (code := _CODE_LINE.match(text)) is not None:
        return ServerResponse(code["code"])
    value = _JSON_SPACE.match(text, start).end()
    if command is Command.DEPLOYMENT and text.startswith("{", value):
        return _deployment_error(text, value)
    return Opaque()


def _mapped(table: MappingProxyType, key: str | None) -> str | None:
    return None if key is None else table.get(folded(key))


def classify(stderr: bytes, *, command: Command) -> str:
    """Return the `ArmResourceError` code for `command`'s failed stderr, as `parse` reads it, else `FAILED`."""
    reported = parse(stderr.decode("utf-8", errors="replace"), command=command)
    if isinstance(reported, LocalDiagnostic):
        return reported.category
    if isinstance(reported, ServerResponse):
        category = _mapped(_CODES, reported.code) or _mapped(_REASONS, reported.reason)
        if category is not None:
            return category
        if reported.sign_in:
            return "NOT_LOGGED_IN"
    return "FAILED"
