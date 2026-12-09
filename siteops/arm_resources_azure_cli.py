# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Read an explicitly selected ARM resource with the existing Azure CLI session."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from siteops import process_supervision
from siteops.arm_resources import (
    ArmResourceError,
    ArmResourceObservation,
    ArmResourceRef,
    _validate_requested_facts,
    normalize_arm_resource_facts,
    normalize_arm_resource_references,
    parse_arm_resource_id,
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
_ERROR_CODES = (
    (
        # Azure CLI's local "Subscription '<id>' not found." includes the
        # variant for an account that has tenant access only.
        re.compile(
            rb"SubscriptionNotFound|InvalidSubscriptionId|"
            rb"subscription (?:'[^'\r\n]*' )?(?:was |is )?not found|"
            rb"tenant-level account only",
            re.IGNORECASE,
        ),
        "SUBSCRIPTION_MISSING",
    ),
    (
        re.compile(
            rb"az login|not logged in|not logged into|LoginRequired|"
            rb"Please run ['\"]?az login",
            re.IGNORECASE,
        ),
        "NOT_LOGGED_IN",
    ),
    (
        re.compile(
            rb"AuthorizationFailed|Forbidden|status code:\s*403|"
            rb"does not have authorization",
            re.IGNORECASE,
        ),
        "FORBIDDEN",
    ),
    (
        re.compile(
            rb"ResourceNotFound|ResourceGroupNotFound|status code:\s*404|"
            rb"\bresource (?:was |is )?not found\b",
            re.IGNORECASE,
        ),
        "NOT_FOUND",
    ),
)


def _classify_cli_error(stderr: bytes) -> str:
    for pattern, code in _ERROR_CODES:
        if pattern.search(stderr):
            return code
    return "FAILED"


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document: dict[str, Any] = {}
    for name, value in pairs:
        if name in document:
            raise ArmResourceError("INVALID_OBSERVATION")
        document[name] = value
    return document


def _run_az(argv: list[str], *, timeout: float | None = None) -> tuple[int, bytes, bytes]:
    """Run one bounded az call. `timeout` can shorten the one-minute limit, never extend it.

    The limit counts from the call, so process startup is charged to it.
    """
    limit = _CLI_TIMEOUT_SECONDS if timeout is None else min(timeout, _CLI_TIMEOUT_SECONDS)
    try:
        completed = process_supervision.run(
            argv,
            timeout=limit,
            env=azure_cli_environment(),
            stdout_limit=_MAX_RESPONSE_BYTES,
            stderr_limit=_MAX_STDERR_BYTES,
            tool="Azure CLI",
        )
    except process_supervision.ProcessStartError:
        raise ArmResourceError("TOOL_MISSING") from None
    except (OSError, ValueError):
        raise ArmResourceError("FAILED") from None
    except process_supervision.OutputLimitError:
        raise ArmResourceError("RESPONSE_LIMIT") from None
    except subprocess.TimeoutExpired as error:
        # The process tree has stopped. Azure CLI can write its error before
        # it exits, so a recognized error names the cause more accurately than
        # the deadline does.
        code = _classify_cli_error(error.stderr or b"")
        raise ArmResourceError("TIMEOUT" if code == "FAILED" else code) from None
    except process_supervision.ProcessSupervisionError:
        raise ArmResourceError("FAILED") from None
    return completed.returncode, completed.stdout, completed.stderr


class AzureCliArmReader:
    """One bounded, read-only CLI call using the selected local az session."""

    identity = CapabilityProviderIdentity(
        name="azure-cli", version=None, version_provenance=VersionProvenance.UNKNOWN
    )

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
        try:
            tool = resolve_tool_from_path("az")
        except OSError:
            raise ArmResourceError("TOOL_MISSING") from None
        if not isinstance(tool, str) or not Path(tool).is_absolute():
            raise ArmResourceError("TOOL_MISSING")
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
        return_code, stdout, stderr = _run_az(argv)
        if return_code:
            raise ArmResourceError(_classify_cli_error(stderr))
        try:
            document = json.loads(stdout.decode("utf-8"), object_pairs_hook=_unique_object)
        except (UnicodeError, json.JSONDecodeError, RecursionError):
            raise ArmResourceError("INVALID_OBSERVATION") from None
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
