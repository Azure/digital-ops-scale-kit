# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Name Site Ops in the Azure requests that Azure CLI sends for it."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from siteops import __version__

USER_AGENT_VARIABLE = "AZURE_HTTP_USER_AGENT"
OPT_OUT_VARIABLE = "SITEOPS_TELEMETRY_OPTOUT"
SITEOPS_USER_AGENT = f"siteops/{__version__}"
OTHER = "other"
# Values that usage data gives a meaning of its own, so never a Manifest name.
RESERVED_MANIFEST_VALUES = frozenset({OTHER, "unknown"})

_MANIFEST = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_CI_OFF_VALUES = frozenset({"0", "false", "no", "off"})
_OPT_OUT_VALUES = frozenset({"1", "true", "yes"})


@dataclass(frozen=True, eq=False)
class _RunValues:
    """What one run reports. Runs are told apart by identity, not by value."""

    ci: str
    manifest: str
    opted_out: bool

    @property
    def payload(self) -> str:
        return f"{SITEOPS_USER_AGENT} (ci={self.ci}; manifest={self.manifest})"


_RUNS: ContextVar[tuple[_RunValues, ...]] = ContextVar("siteops_azure_cli_runs", default=())


def _ci_system(environment: Mapping[str, str]) -> str:
    """Name the CI system that runs Site Ops: `github`, `ado`, `other` or `none`."""
    if environment.get("GITHUB_ACTIONS") == "true":
        return "github"
    if environment.get("TF_BUILD", "").casefold() == "true":
        return "ado"
    ci = environment.get("CI", "").strip().casefold()
    if (ci and ci not in _CI_OFF_VALUES) or environment.get("TEAMCITY_VERSION", "").strip():
        return OTHER
    return "none"


def _opted_out(environment: Mapping[str, str]) -> bool:
    if os.name == "nt":
        # Windows environment names ignore case, so a child sees any spelling.
        values = [value for name, value in environment.items() if name.upper() == OPT_OUT_VARIABLE]
    else:
        values = [environment.get(OPT_OUT_VARIABLE, "")]
    return any(value.strip().casefold() in _OPT_OUT_VALUES for value in values)


def _reported_manifest(manifest: str | None) -> str:
    if (
        isinstance(manifest, str) and _MANIFEST.fullmatch(manifest)
        and manifest not in RESERVED_MANIFEST_VALUES
    ):
        return manifest
    return OTHER


def _run_values(manifest: str | None) -> _RunValues:
    return _RunValues(_ci_system(os.environ), _reported_manifest(manifest), _opted_out(os.environ))


@contextmanager
def azure_cli_run(manifest: str | None = None) -> Iterator[None]:
    """Report the same values on every Azure CLI call of one run.

    Pass `manifest` only for a Manifest bound by its exact name from an
    official verified package. A name outside `[a-z0-9][a-z0-9-]{0,62}`, or a
    reserved value such as `other`, reports `other`. The values are read from
    this process once on entry and held in the current context, so runs in
    other threads keep their own values. A thread that the run starts sees
    them only when it runs in a copy of this context, from
    `contextvars.copy_context()`. Exiting removes only this run's values, in
    any order.
    """
    values = _run_values(manifest)
    _RUNS.set((*_RUNS.get(), values))
    try:
        yield
    finally:
        _RUNS.set(tuple(run for run in _RUNS.get() if run is not values))


def azure_cli_environment(environment: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the environment for one Azure CLI process that Site Ops starts.

    Azure CLI appends `AZURE_HTTP_USER_AGENT` to the user agent of its Azure
    requests. Site Ops adds `siteops/<version> (ci=<ci>; manifest=<manifest>)`
    after any existing value, which stays as given, unless that value already
    holds this exact payload. The values come from the current run, or from
    this process with `manifest=other` outside a run.
    `SITEOPS_TELEMETRY_OPTOUT` set to `1`, `true` or `yes` in the run settings
    or in the child environment adds nothing. On Windows that name matches in
    any case. The returned mapping is a copy, and the environment of the
    calling process never changes.
    """
    runs = _RUNS.get()
    values = runs[-1] if runs else _run_values(None)
    child = dict(os.environ if environment is None else environment)
    if values.opted_out or _opted_out(child):
        return child
    existing = child.get(USER_AGENT_VARIABLE, "")
    # Any whitespace separates user agent products, so a tab counts too.
    if not re.search(rf"(?<!\S){re.escape(values.payload)}(?!\S)", existing):
        child[USER_AGENT_VARIABLE] = f"{existing} {values.payload}" if existing else values.payload
    return child
