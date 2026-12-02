"""Azure CLI helpers for live integration tests.

Standard output is returned unsanitized because callers parse it. Never include
it in an exception or assertion message. Pass secret material through a file or
standard input rather than the argument vector.
"""

import shutil
import subprocess
import time
from collections.abc import Callable
from typing import TypeVar

from siteops.sanitize import scrub

T = TypeVar("T")

# Text in a `run_az` failure that a later attempt can clear: a timeout,
# throttling, or a server or connection error. Any other failure, such as an
# authorization or not found error, is permanent for a read.
_TRANSIENT_FAILURES = (
    "Timed out waiting", "Too Many Requests", "TooManyRequests", "Internal Server Error", "InternalServerError",
    "Bad Gateway", "BadGateway", "Service Unavailable", "ServiceUnavailable", "Gateway Timeout", "GatewayTimeout",
    "Request Timeout", "RequestTimeout", "Connection aborted", "Connection reset", "ConnectionError",
)


def _azure_cli_path() -> str:
    path = shutil.which("az")
    if not path:
        raise RuntimeError(
            "Azure CLI (`az`) is required for live integration tests."
        )
    return path


def run_az(
    args: list[str], *, timeout: float = 120, redact: tuple[str, ...] = ()
) -> subprocess.CompletedProcess[str]:
    """Run Azure CLI without exposing arguments or unsanitized errors.

    `check=False` prevents `CalledProcessError` from carrying the full argument
    vector into a pytest traceback. Failures suppress exception chaining for the
    same reason. Stderr is always structurally scrubbed before it reaches an
    error message.

    Args:
        args: Full argument vector beginning with `az`.
        timeout: Maximum command duration in seconds.
        redact: Additional literal values to replace in stderr before structural
            scrubbing.

    Returns:
        The completed process. Its stdout is raw and must remain private to the
        parsing caller.

    Raises:
        ValueError: If the argument vector does not begin with `az`.
        RuntimeError: If Azure CLI is unavailable, times out, cannot start, or
            exits unsuccessfully.
    """
    if not args or args[0] != "az":
        raise ValueError("run_az expects an argument vector beginning with `az`.")

    command = [_azure_cli_path(), *args[1:]]
    try:
        proc = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "Timed out waiting for the Azure CLI command to complete."
        ) from None
    except OSError:
        raise RuntimeError("Could not start the Azure CLI command.") from None

    if proc.returncode != 0:
        stderr = proc.stderr or ""
        for value in redact:
            if value:
                stderr = stderr.replace(value, "***")
        safe_stderr = (scrub(stderr) or "").strip()
        operation = args[1] if len(args) > 1 else ""
        detail = f": {safe_stderr}" if safe_stderr else ""
        raise RuntimeError(
            f"az {operation} failed (exit {proc.returncode}){detail}"
        ) from None
    return proc


def is_transient_az_failure(error: RuntimeError) -> bool:
    """Whether a `run_az` failure can clear on a later attempt."""
    return any(marker in str(error) for marker in _TRANSIENT_FAILURES)


def poll_az_observation(
    read: Callable[[float], T],
    *,
    budget_seconds: float,
    interval_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[T | None, str | None]:
    """Read until an observation is not empty or the budget ends.

    Each read receives the remaining budget, in seconds and unrounded, as its
    timeout, so no single read outlasts the budget. An empty observation or a
    transient failure is read again after the interval. Any other failure is
    raised at once, since repeating it only delays the report.

    Returns:
        The last observation, None when no read succeeded, and the text of the
        last transient failure when the final read failed.
    """
    deadline = clock() + budget_seconds
    observation: T | None = None
    last_error: str | None = None
    while (remaining := deadline - clock()) > 0:
        try:
            observation, last_error = read(remaining), None
        except RuntimeError as error:
            if not is_transient_az_failure(error):
                raise
            last_error = str(error)
        if observation:
            return observation, None
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(interval_seconds, remaining))
    return observation, last_error


def delete_arm_resource(
    resource_id: str,
    api_version: str,
    *,
    timeout: int = 300,
    redact: tuple[str, ...] = (),
) -> None:
    """Delete one ARM resource without publishing its identity."""
    run_az(
        [
            "az",
            "resource",
            "delete",
            "--ids",
            resource_id,
            "--api-version",
            api_version,
        ],
        timeout=timeout,
        redact=(resource_id, *redact),
    )
