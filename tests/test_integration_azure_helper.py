"""Fast contracts for the integration Azure CLI helper."""

import subprocess

import pytest

from tests.integration.helpers.azure import delete_arm_resource, poll_az_observation, run_az

RESOURCE_ID = (
    "/subscriptions/00000000-0000-0000-0000-000000000000/"
    "resourceGroups/rg-private/providers/Microsoft.Example/widgets/private"
)


def test_timeout_does_not_expose_the_argument_vector(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "az.cmd")

    def time_out(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", time_out)

    with pytest.raises(RuntimeError) as excinfo:
        run_az(["az", "resource", "show", "--ids", RESOURCE_ID])

    assert RESOURCE_ID not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


def test_failure_redacts_resource_ids_and_explicit_values(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "az.cmd")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0],
            1,
            stdout="",
            stderr=f"request for {RESOURCE_ID} carried sensitive-value",
        ),
    )

    with pytest.raises(RuntimeError) as excinfo:
        run_az(
            ["az", "resource", "show", "--ids", RESOURCE_ID],
            redact=("sensitive-value",),
        )

    message = str(excinfo.value)
    assert RESOURCE_ID not in message
    assert "sensitive-value" not in message
    assert "<Microsoft.Example/widgets>" in message
    assert "***" in message


def test_missing_azure_cli_fails_clearly(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: None)

    with pytest.raises(RuntimeError, match=r"Azure CLI \(`az`\) is required"):
        run_az(["az", "resource", "show"])


def test_success_returns_raw_stdout_to_the_parsing_caller(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "az.cmd")
    seen = {}

    def succeed(command, **kwargs):
        seen["command"] = command
        return subprocess.CompletedProcess(
            command,
            0,
            stdout='{"value": "raw"}',
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", succeed)

    result = run_az(["az", "resource", "show"])

    assert seen["command"][0] == "az.cmd"
    assert result.stdout == '{"value": "raw"}'


def test_os_error_does_not_expose_the_argument_vector(monkeypatch):
    monkeypatch.setattr("shutil.which", lambda _: "az.cmd")

    def fail_to_start(*args, **kwargs):
        raise OSError("launch failed")

    monkeypatch.setattr(subprocess, "run", fail_to_start)

    with pytest.raises(RuntimeError) as excinfo:
        run_az(["az", "resource", "show", "--ids", RESOURCE_ID])

    assert RESOURCE_ID not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


def test_delete_arm_resource_uses_exact_id_and_api_version(monkeypatch):
    seen = {}

    def run(args, **kwargs):
        seen["args"] = args
        seen["kwargs"] = kwargs

    monkeypatch.setattr(
        "tests.integration.helpers.azure.run_az",
        run,
    )

    delete_arm_resource(
        RESOURCE_ID,
        "2026-07-01",
        redact=("private-name",),
    )

    assert seen["args"] == [
        "az",
        "resource",
        "delete",
        "--ids",
        RESOURCE_ID,
        "--api-version",
        "2026-07-01",
    ]
    assert seen["kwargs"]["redact"] == (
        RESOURCE_ID,
        "private-name",
    )


class _Clock:
    """A monotonic clock that only moves when the poll sleeps or a read takes time."""

    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _reader(clock, results, *, takes=5.0):
    seen = []

    def read(timeout):
        seen.append(timeout)
        clock.now += takes
        result = results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    return read, seen


def test_poll_gives_each_read_the_remaining_budget():
    clock = _Clock()
    read, timeouts = _reader(clock, [0, 0, 3])
    assert poll_az_observation(read, budget_seconds=60, interval_seconds=10, clock=clock, sleep=clock.sleep) == (3, None)
    assert timeouts == [60, 45, 30]


def test_poll_reads_again_after_a_transient_failure():
    clock = _Clock()
    read, timeouts = _reader(clock, [RuntimeError("az rest failed (exit 1): Service Unavailable"), 2])
    assert poll_az_observation(read, budget_seconds=60, interval_seconds=10, clock=clock, sleep=clock.sleep) == (2, None)
    assert len(timeouts) == 2


@pytest.mark.parametrize("message", [
    "az rest failed (exit 1): Forbidden({\"error\": {\"code\": \"AuthorizationFailed\"}})",
    "az rest failed (exit 1): Not Found",
    "Could not start the Azure CLI command.",
])
def test_poll_raises_a_permanent_failure_at_once(message):
    clock = _Clock()
    read, timeouts = _reader(clock, [RuntimeError(message), 1])
    with pytest.raises(RuntimeError, match="failed|Could not start"):
        poll_az_observation(read, budget_seconds=60, interval_seconds=10, clock=clock, sleep=clock.sleep)
    assert len(timeouts) == 1


def test_poll_stops_at_the_budget_with_the_last_observation():
    clock = _Clock()
    read, timeouts = _reader(clock, [0, RuntimeError("Timed out waiting for the Azure CLI command to complete."), 0, 0])
    assert poll_az_observation(read, budget_seconds=40, interval_seconds=10, clock=clock, sleep=clock.sleep) == (0, None)
    assert timeouts == [40, 25, 10]


@pytest.mark.parametrize(("budget", "expected"), [
    pytest.param(0.1, [0.1], id="less-than-a-second"),
    pytest.param(12.5, [12.5, 2.5], id="a-fraction-left-after-a-retry"),
])
def test_poll_never_gives_a_read_more_than_the_remaining_budget(budget, expected):
    clock = _Clock()
    read, timeouts = _reader(clock, [0, 0], takes=min(budget, 5.0))
    poll_az_observation(read, budget_seconds=budget, interval_seconds=5, clock=clock, sleep=clock.sleep)
    assert timeouts == pytest.approx(expected)
