# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Name Site Ops in the Azure requests that Azure CLI sends for it."""

from __future__ import annotations

import os
from collections.abc import Mapping

from siteops import __version__

USER_AGENT_VARIABLE = "AZURE_HTTP_USER_AGENT"
SITEOPS_USER_AGENT = f"siteops/{__version__}"


def azure_cli_environment(environment: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the environment for one Azure CLI process that Site Ops starts.

    Azure CLI appends `AZURE_HTTP_USER_AGENT` to the user agent of its Azure
    requests, so Azure activity logs and telemetry show `siteops/<version>`.
    An existing value is kept and Site Ops is added once. The returned mapping
    is a copy, and the environment of the calling process never changes.
    """
    child = dict(os.environ if environment is None else environment)
    existing = child.get(USER_AGENT_VARIABLE, "").strip()
    if SITEOPS_USER_AGENT not in existing.split():
        child[USER_AGENT_VARIABLE] = f"{existing} {SITEOPS_USER_AGENT}".strip()
    return child
