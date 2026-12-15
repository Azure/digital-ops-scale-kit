"""Read-only ARM observation contract and controlled Azure CLI adapter tests."""

import ctypes
import io
import json
import math
import os
import random
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from siteops import (
    __version__,
    arm_resources,
    arm_resources_azure_cli,
    azure_cli_errors,
    diagnostics,
    process_supervision,
)
from siteops.arm_resources import (
    ArmResourceError,
    ArmResourceObservation,
    ArmResourceReader,
    new_arm_reader,
    parse_arm_resource_id,
    validate_arm_observation,
)
from siteops.compilation import VersionProvenance
from siteops.planning import CapabilityProviderIdentity
from siteops.process_args import prepare_process_args
from tests.process_doubles import PosixLauncher, PosixSystem

RESOURCE_ID = (
    "/subscriptions/12345678-1234-1234-1234-123456789abc/resourceGroups/group-1/"
    "providers/Microsoft.Kubernetes/connectedClusters/cluster-1"
)
TYPE = "Microsoft.Kubernetes/connectedClusters"
VERSION = "2024-07-15-preview"
ISSUER = "https://private-issuer.example.invalid/tenant/secret"


def reference(resource_id=RESOURCE_ID, resource_type=TYPE):
    return parse_arm_resource_id(resource_id, expected_type=resource_type, api_version=VERSION)


def response(ref=None, **changes):
    ref = ref or reference()
    document = {
        "id": ref.resource_id,
        "type": ref.resource_type,
        "name": ref.name,
        "location": "eastus",
        "properties": {},
    }
    document.update(changes)
    return json.dumps(document).encode("utf-8")


def assert_safe(error, *private_values):
    assert isinstance(error.value, ArmResourceError)
    for value in private_values:
        if value:
            assert value not in str(error.value)
            assert value not in repr(error.value)


def test_parse_resource_id_is_bounded_and_retains_independent_references():
    first = reference()
    other = reference(
        "/SUBSCRIPTIONS/abcdefab-1234-5678-aaaa-000000000001/"
        "resourcegroups/Second_group/providers/Microsoft.HybridCompute/machines/Other.vm",
        "microsoft.hybridcompute/MACHINES",
    )
    assert (first.subscription, first.resource_group, first.resource_type, first.name) == (
        "12345678-1234-1234-1234-123456789abc",
        "group-1",
        TYPE,
        "cluster-1",
    )
    assert other.subscription == "abcdefab-1234-5678-aaaa-000000000001"
    assert other.resource_group == "Second_group"
    assert other.resource_type == "microsoft.hybridcompute/MACHINES"
    assert other.name == "Other.vm"
    assert first.resource_id not in repr(first)
    assert other.resource_id not in repr(other)
    assert first != other


@pytest.mark.parametrize(
    "value",
    [
        "",
        "/subscriptions/not-a-guid/resourceGroups/rg/providers/Microsoft.Kubernetes/"
        "connectedClusters/cluster",
        RESOURCE_ID + "/childType/child",
        RESOURCE_ID + "/providers/Other.Provider/extensions/ext",
        RESOURCE_ID + "/",
        RESOURCE_ID.replace("/resourceGroups/", "/resourceGroup/"),
        RESOURCE_ID.replace("/providers/", "/missing/"),
        RESOURCE_ID.replace("/cluster-1", "/cluster%2Fone"),
        RESOURCE_ID.replace("/cluster-1", '/cluster"one'),
        RESOURCE_ID + "?api-version=latest",
        RESOURCE_ID + "#anchor",
        RESOURCE_ID + "\n",
        RESOURCE_ID.replace("group-1", "group one"),
        RESOURCE_ID.replace("cluster-1", "clu\\ster"),
        RESOURCE_ID.replace("Microsoft.Kubernetes", "Microsoft"),
        RESOURCE_ID.replace("connectedClusters", "connected-Clusters"),
        RESOURCE_ID.replace("Kubernetes", "Kubernetes"),
        RESOURCE_ID + "a" * 513,
    ],
)
def test_invalid_id_fails_without_echoing_input(value):
    with pytest.raises(ArmResourceError) as error:
        reference(value)
    assert error.value.code == "INVALID_ID"
    assert_safe(error, value, "12345678-1234-1234-1234-123456789abc")


@pytest.mark.parametrize("expected", ["Microsoft.Kubernetes", "Microsoft./clusters", "x y/t"])
def test_invalid_expected_type_fails_before_side_effect(expected):
    with pytest.raises(ArmResourceError) as error:
        reference(RESOURCE_ID, expected)
    assert error.value.code in {"INVALID_TYPE", "TYPE_MISMATCH"}
    assert_safe(error, RESOURCE_ID)


@pytest.mark.parametrize(
    "api_version",
    [
        "",
        "latest",
        "2024-7-15",
        "2024-13-01",
        "2024-02-30",
        "2024-07-15-preview-extra",
        "2024-07-15-preview?scope=secret",
        "2024-07-15 ",
        "0000-01-01",
    ],
)
def test_invalid_api_version_fails_without_echoing_value(api_version):
    with pytest.raises(ArmResourceError) as error:
        parse_arm_resource_id(RESOURCE_ID, expected_type=TYPE, api_version=api_version)
    assert error.value.code == "INVALID_API_VERSION"
    assert_safe(error, RESOURCE_ID, api_version)


def test_real_calendar_leap_date_is_a_valid_pinned_api_version():
    ref = parse_arm_resource_id(RESOURCE_ID, expected_type=TYPE, api_version="2024-02-29")
    assert ref.api_version == "2024-02-29"


def test_type_mismatch_is_distinct_from_invalid_id():
    with pytest.raises(ArmResourceError) as error:
        reference(RESOURCE_ID, "Microsoft.HybridCompute/machines")
    assert error.value.code == "TYPE_MISMATCH"
    assert_safe(error, RESOURCE_ID)


def test_directly_constructed_reference_cannot_bypass_resource_id_validation():
    ref = reference()
    with pytest.raises(ArmResourceError) as error:
        replace(ref, subscription="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    assert error.value.code == "INVALID_ID"
    assert_safe(error, RESOURCE_ID, ref.subscription)


def test_observation_validates_identity_location_and_canonical_name():
    ref = reference()
    observation = ArmResourceObservation(
        RESOURCE_ID.upper().replace("RESOURCEGROUPS", "resourceGroups"),
        "microsoft.kubernetes/CONNECTEDCLUSTERS",
        "East US",
        "CLUSTER-1",
        {},
    )
    assert validate_arm_observation(ref, observation) is None
    assert RESOURCE_ID not in repr(observation)


@pytest.mark.parametrize(
    "changes",
    [
        {"resource_id": RESOURCE_ID.replace("cluster-1", "cluster-2")},
        {"resource_type": "Microsoft.HybridCompute/machines"},
        {"location": ""},
        {"location": "East\nUS"},
        {"name": "cluster-2"},
    ],
)
def test_observation_rejects_mismatched_identity_or_missing_location(changes):
    ref = reference()
    observation = ArmResourceObservation(
        **dict(
            resource_id=ref.resource_id,
            resource_type=TYPE,
            location="eastus",
            name=ref.name,
            facts={},
        )
        | changes
    )
    with pytest.raises(ArmResourceError) as error:
        validate_arm_observation(ref, observation)
    assert error.value.code == "INVALID_OBSERVATION"
    assert_safe(error, RESOURCE_ID, ref.subscription)


def test_fact_mapping_is_closed_boolean_and_not_mutable():
    original = {"connectedClusters.oidcIssuerAvailable": True}
    observation = ArmResourceObservation(RESOURCE_ID, TYPE, "eastus", "cluster-1", original)
    original["connectedClusters.oidcIssuerAvailable"] = False
    assert observation.facts["connectedClusters.oidcIssuerAvailable"] is True
    with pytest.raises(TypeError):
        observation.facts["connectedClusters.oidcIssuerAvailable"] = False
    for facts in ({"privateIssuer": True}, {"connectedClusters.oidcIssuerAvailable": ISSUER}):
        with pytest.raises(ArmResourceError) as error:
            ArmResourceObservation(RESOURCE_ID, TYPE, "eastus", "cluster-1", facts)
        assert_safe(error, ISSUER, RESOURCE_ID)


def test_related_resource_ids_are_private_closed_and_immutable():
    related = RESOURCE_ID.replace(
        "Microsoft.Kubernetes/connectedClusters/cluster-1",
        "Microsoft.ExtendedLocation/customLocations/location-1",
    )
    references = {"extendedLocation": related}
    observation = ArmResourceObservation(RESOURCE_ID, TYPE, "eastus", "cluster-1", {}, references)
    references["extendedLocation"] = RESOURCE_ID
    assert observation.references["extendedLocation"] == related
    assert related not in repr(observation)
    with pytest.raises(TypeError):
        observation.references["extendedLocation"] = RESOURCE_ID
    for invalid in ({"unknown": related}, {"extendedLocation": ISSUER}):
        with pytest.raises(ArmResourceError) as error:
            ArmResourceObservation(RESOURCE_ID, TYPE, "eastus", "cluster-1", {}, invalid)
        assert_safe(error, ISSUER, related)


class _ProductionOptions:
    """Start a process with the options of this platform's real supervisor."""

    @staticmethod
    def popen_options():
        real = process_supervision.WindowsJob if os.name == "nt" else process_supervision.PosixProcessGroup
        return real.popen_options()

    @staticmethod
    def launcher_exited(process):
        return process.poll() is not None


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0, running=False):
        self.stdin = None
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode
        self.running = running
        self.stopped = False
        self.pid = 12345

    def poll(self):
        return None if self.running and not self.stopped else self.returncode

    def wait(self, timeout=None):
        if self.running and not self.stopped:
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.returncode

    def terminate(self):
        self.stopped = True

    def kill(self):
        self.stopped = True
        # Ending the tree ends its pipes, since no process is left to hold them.
        for stream in (self.stdout, self.stderr):
            getattr(stream, "end", lambda: None)()


class StepClock:
    """A clock that moves only when the read loop sleeps, and only once `settled()` holds.

    A deadline then passes after a fixed number of waits, never because a
    busy host delayed the process start or a reader thread.
    """

    def __init__(self, settled=lambda: True):
        self.now = 0.0
        self.settled = settled

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        waited = time.monotonic() + 10
        while not self.settled() and time.monotonic() < waited:
            time.sleep(0.001)
        self.now += seconds


@pytest.fixture
def controlled_process(monkeypatch, tmp_path):
    calls = []
    processes = []
    tool = tmp_path / ("az.cmd" if os.name == "nt" else "az")
    monkeypatch.setattr(
        arm_resources_azure_cli,
        "resolve_tool_from_path",
        lambda name: str(tool) if name == "az" else None,
    )

    def blocked(*_args, **_kwargs):
        raise AssertionError("unexpected real process")

    monkeypatch.setattr(arm_resources_azure_cli.subprocess, "Popen", blocked)

    def run(process):
        def launch(argv, **kwargs):
            calls.append((argv, kwargs))
            processes.append(process)
            return process

        monkeypatch.setattr(arm_resources_azure_cli.subprocess, "Popen", launch)
        return process

    class FakeGroup(_ProductionOptions):
        active_processes = 0

        def assign_and_resume(self, _process, _deadline=None, **_options):
            self.active_processes = 1 if _process.poll() is None else 0

        def is_done(self, process):
            return self.active_processes == 0

        def stop(self, process):
            process.kill()
            self.active_processes = 0

        def close(self):
            pass

    # Mock both platform supervisors: tests must never signal an actual PID.
    monkeypatch.setattr(process_supervision, "process_tree", FakeGroup)

    return run, calls, processes, tool


def test_cli_reads_fixed_argv_from_absolute_path_without_account_mutation(controlled_process):
    run, calls, processes, tool = controlled_process
    ref = reference()
    run(FakeProcess(response(ref)))
    result = arm_resources_azure_cli.AzureCliArmReader().read(ref)

    expected = [
        str(tool),
        "resource",
        "show",
        "--ids",
        ref.resource_id,
        "--api-version",
        VERSION,
        "--subscription",
        ref.subscription,
        "--output",
        "json",
        "--only-show-errors",
    ]
    assert Path(str(tool)).is_absolute()
    assert calls == [(prepare_process_args(expected), calls[0][1])]
    options = calls[0][1]
    assert options["stdin"] is subprocess.DEVNULL
    assert options["stdout"] is subprocess.PIPE
    assert options["stderr"] is subprocess.PIPE
    assert options["shell"] is False
    if os.name == "nt":
        assert options["creationflags"] == (
            process_supervision._CREATE_SUSPENDED | process_supervision._CREATE_NEW_PROCESS_GROUP
        )
    else:
        assert options["start_new_session"] is True
    assert f"siteops/{__version__} (ci=" in options["env"]["AZURE_HTTP_USER_AGENT"]
    assert "login" not in str(calls[0][0]) and "account" not in str(calls[0][0])
    assert result.location == "eastus" and result.name == ref.name
    assert result.facts == {}
    assert ref.resource_id not in repr(result)
    assert processes[0].stdout.closed and processes[0].stderr.closed


def test_each_cli_read_selects_its_own_subscription(controlled_process):
    run, calls, _, _ = controlled_process
    first = reference()
    second = reference(
        RESOURCE_ID.replace(first.subscription, "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
    )
    reader = arm_resources_azure_cli.AzureCliArmReader()
    for ref in (first, second):
        run(FakeProcess(stdout=response(ref)))
        validate_arm_observation(ref, reader.read(ref))
    assert len(calls) == 2
    for (argv, options), ref in zip(calls, (first, second), strict=True):
        assert options["stdin"] is subprocess.DEVNULL
        assert argv == prepare_process_args(
            [
                str(controlled_process[3]),
                "resource",
                "show",
                "--ids",
                ref.resource_id,
                "--api-version",
                VERSION,
                "--subscription",
                ref.subscription,
                "--output",
                "json",
                "--only-show-errors",
            ]
        )


@pytest.mark.parametrize(
    ("resource_type", "requested", "body"),
    [
        (
            "Microsoft.HybridCompute/machines",
            "extendedLocation",
            {"extendedLocation": {"name": RESOURCE_ID.replace(
                "Microsoft.Kubernetes/connectedClusters/cluster-1",
                "Microsoft.ExtendedLocation/customLocations/location-1",
            )}},
        ),
        (
            "Microsoft.ExtendedLocation/customLocations",
            "customLocations.hostResourceId",
            {"properties": {"hostResourceId": RESOURCE_ID}},
        ),
    ],
)
def test_cli_projects_only_requested_standard_resource_links(controlled_process, resource_type, requested, body):
    run, calls, _, _ = controlled_process
    ref = reference(
        RESOURCE_ID.replace("Microsoft.Kubernetes/connectedClusters", resource_type),
        resource_type,
    )
    run(FakeProcess(response(ref, **body, secret=ISSUER)))
    observation = arm_resources_azure_cli.AzureCliArmReader().read(
        ref, references=frozenset({requested}),
    )
    assert set(observation.references) == {requested}
    assert len(calls) == 1
    assert ISSUER not in repr(observation)
    assert observation.facts == {}


def test_cli_rejects_unsupported_related_field_before_starting_a_process(controlled_process):
    _, calls, _, _ = controlled_process
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(
            reference(), references=frozenset({"customLocations.hostResourceId"}),
        )
    assert_safe(error, RESOURCE_ID)
    assert calls == []


@pytest.mark.parametrize("body", [
    {},
    {"extendedLocation": None},
    {"extendedLocation": {"name": ISSUER}},
    {"extendedLocation": {"name": [RESOURCE_ID]}},
])
def test_cli_rejects_missing_or_malformed_related_ids(controlled_process, body):
    run, calls, _, _ = controlled_process
    run(FakeProcess(response(**body)))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(
            reference(), references=frozenset({"extendedLocation"}),
        )
    assert error.value.code == "INVALID_OBSERVATION"
    assert_safe(error, ISSUER, RESOURCE_ID)
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("stderr", "code"),
    [
        (b"(ResourceNotFound) The resource was not found", "NOT_FOUND"),
        (b"status code: 404", "NOT_FOUND"),
        (b"(AuthorizationFailed) status code: 403", "FORBIDDEN"),
        (b"Please run 'az login' to setup account.", "NOT_LOGGED_IN"),
        (b"(SubscriptionNotFound) Subscription not found", "SUBSCRIPTION_MISSING"),
        (
            b"ERROR: Subscription '00000000-0000-0000-0000-000000000001' not found. "
            b"Check the spelling and casing and try again.",
            "SUBSCRIPTION_MISSING",
        ),
        (
            b"ERROR: Subscription '00000000-0000-0000-0000-000000000001' not found. "
            b"Profile has tenant-level account only.",
            "SUBSCRIPTION_MISSING",
        ),
        (b"An unexpected error occurred", "FAILED"),
    ],
)
def test_cli_errors_are_closed_without_stderr_or_input_values(controlled_process, stderr, code):
    run, _, _, _ = controlled_process
    private = f" {RESOURCE_ID} secret=credential tenant=very-private".encode()
    run(FakeProcess(stderr=stderr + private, returncode=1))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == code
    assert_safe(
        error, RESOURCE_ID, "credential", "very-private", "12345678-1234-1234-1234",
        "00000000-0000-0000-0000-000000000001",
    )


@pytest.mark.parametrize(
    ("code", "remedy"),
    [
        ("TOOL_MISSING", "https://aka.ms/installazurecli"),
        ("NOT_LOGGED_IN", "Run `az login`"),
        ("FORBIDDEN", "read access"),
        ("SUBSCRIPTION_MISSING", "not visible to the account signed in to Azure CLI"),
    ],
)
def test_read_errors_carry_their_remedy(code, remedy):
    assert remedy in str(ArmResourceError(code))


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (b"", "INVALID_OBSERVATION"),
        (b"not json" + ISSUER.encode(), "INVALID_OBSERVATION"),
        (b"[]", "INVALID_OBSERVATION"),
        (response(location=None), "INVALID_OBSERVATION"),
        (response(id=RESOURCE_ID.replace("cluster-1", "cluster-other")), "INVALID_OBSERVATION"),
        (response(type="Microsoft.HybridCompute/machines"), "INVALID_OBSERVATION"),
    ],
)
def test_cli_rejects_malformed_or_mismatched_response(controlled_process, body, code):
    run, _, _, _ = controlled_process
    run(FakeProcess(stdout=body))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == code
    assert_safe(error, RESOURCE_ID, ISSUER)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            b'{"id":"'
            + RESOURCE_ID.encode()
            + b'","id":"'
            + RESOURCE_ID.encode()
            + b'","type":"'
            + TYPE.encode()
            + b'","name":"cluster-1","location":"eastus"}',
            id="duplicate-identity",
        ),
        pytest.param(
            b'{"nested":' + b"[" * 1100 + b"0" + b"]" * 1100 + b"}",
            id="nested-over-limit",
        ),
    ],
)
def test_ambiguous_or_excessively_nested_json_fails_closed(controlled_process, body):
    run, _, _, _ = controlled_process
    run(FakeProcess(stdout=body))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == "INVALID_OBSERVATION"
    assert_safe(error, RESOURCE_ID)


def test_cli_bounds_output_and_stops_running_process(controlled_process, monkeypatch):
    run, _, _, _ = controlled_process
    monkeypatch.setattr(arm_resources_azure_cli, "_MAX_RESPONSE_BYTES", 32)
    process = run(FakeProcess(stdout=b"x" * 1024, running=True))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == "RESPONSE_LIMIT"
    assert process.stopped
    assert_safe(error, RESOURCE_ID)


def test_cli_bounds_stderr_even_on_success(controlled_process, monkeypatch):
    run, _, _, _ = controlled_process
    monkeypatch.setattr(arm_resources_azure_cli, "_MAX_STDERR_BYTES", 16)
    process = run(FakeProcess(stdout=response(), stderr=b"z" * 1024, running=True))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == "RESPONSE_LIMIT"
    assert process.stopped


def test_cli_deadline_stops_process_without_returning_live_child(controlled_process, monkeypatch):
    run, _, _, _ = controlled_process
    monkeypatch.setattr(process_supervision, "time", StepClock())
    monkeypatch.setattr(arm_resources_azure_cli, "_CLI_TIMEOUT_SECONDS", 0.05)
    process = run(FakeProcess(running=True))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == "TIMEOUT"
    assert process.stopped
    assert_safe(error, RESOURCE_ID)


class SlowAzureCli:
    """Azure CLI that answers on stderr and exits when a fake clock reaches `answer_at`.

    The read loop's clock advances only when the loop sleeps, and pauses until
    the answer has been read, so the result never depends on thread timing.
    """

    def __init__(self, answer_at, answer):
        self.now = 0.0
        self.answer_at = answer_at
        self.answer = answer
        self.due = threading.Event()
        self.answered = threading.Event()
        self.closed = False

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.answer_at is not None and self.now >= self.answer_at and not self.due.is_set():
            self.due.set()
            self.answered.wait(timeout=10)
        time.sleep(0)

    def read(self, _size):
        self.due.wait()
        data, self.answer = (b"" if self.closed else self.answer), b""
        self.answered.set()
        return data

    def close(self):
        self.closed = True
        self.due.set()

    end = close


@pytest.mark.parametrize(
    ("answer_at", "code"),
    [pytest.param(30.0, "NOT_LOGGED_IN", id="slow-start"), pytest.param(None, "TIMEOUT", id="hang")],
)
def test_a_slow_azure_cli_start_gets_its_answer_while_a_hang_still_stops(
    controlled_process, monkeypatch, answer_at, code,
):
    run, _, _, _ = controlled_process
    cli = SlowAzureCli(answer_at, b"ERROR: Please run 'az login' to setup account.\n")
    monkeypatch.setattr(process_supervision, "time", cli)

    class Launched(FakeProcess):
        def poll(self):
            return self.returncode if self.stopped or cli.due.is_set() else None

    process = Launched(returncode=1, running=True)
    process.stderr = cli
    run(process)
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == code
    # Azure CLI can take tens of seconds to start and report that no account is
    # signed in, and a read that never answers still ends within a minute.
    assert cli.now <= 61
    assert process.stopped


def test_a_call_limit_counts_the_process_startup(controlled_process, monkeypatch):
    run, _, _, _ = controlled_process
    cli = SlowAzureCli(None, b"")
    monkeypatch.setattr(process_supervision, "time", cli)

    class Launched(FakeProcess):
        def poll(self):
            return self.returncode if self.stopped or cli.due.is_set() else None

    process = Launched(returncode=1, running=True)
    process.stderr = cli
    run(process)
    launch = arm_resources_azure_cli.subprocess.Popen

    def slow_launch(argv, **kwargs):
        # Starting the process takes half a second.
        cli.now += 0.5
        return launch(argv, **kwargs)

    monkeypatch.setattr(arm_resources_azure_cli.subprocess, "Popen", slow_launch)
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli._run_az(["az", "group", "exists"], timeout=2.0)
    assert error.value.code == "TIMEOUT"
    assert 2.0 <= cli.now <= 2.1


@pytest.mark.parametrize(("limit", "ends_at"), [(5.0, 5.0), (600.0, 60.0)], ids=["shorter", "longer"])
def test_a_call_limit_can_shorten_the_cli_deadline_but_never_extend_it(controlled_process, monkeypatch, limit, ends_at):
    run, _, _, _ = controlled_process
    cli = SlowAzureCli(None, b"")
    monkeypatch.setattr(process_supervision, "time", cli)

    class Launched(FakeProcess):
        def poll(self):
            return self.returncode if self.stopped or cli.due.is_set() else None

    process = Launched(returncode=1, running=True)
    process.stderr = cli
    run(process)
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli._run_az(["az", "group", "exists"], timeout=limit)
    assert error.value.code == "TIMEOUT"
    assert ends_at <= cli.now <= ends_at + 0.1
    assert process.stopped


@pytest.mark.parametrize(
    ("stderr", "code"),
    [
        (b"ERROR: Please run 'az login' to setup account.\n", "NOT_LOGGED_IN"),
        (b"ERROR: (AuthorizationFailed) The client does not have authorization", "FORBIDDEN"),
        (b"ERROR: The command failed with an unexpected error.", "TIMEOUT"),
    ],
)
def test_an_error_written_before_the_deadline_names_its_cause(controlled_process, monkeypatch, stderr, code):
    run, _, _, _ = controlled_process
    monkeypatch.setattr(arm_resources_azure_cli, "_CLI_TIMEOUT_SECONDS", 0.25)
    process = run(FakeProcess(stderr=stderr + f" {RESOURCE_ID}".encode(), running=True))
    # The error is read before the clock can reach the deadline.
    monkeypatch.setattr(process_supervision, "time", StepClock(lambda: process.stderr.closed))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == code
    assert process.stopped
    assert_safe(error, RESOURCE_ID)


@pytest.mark.parametrize(
    "running",
    [
        pytest.param(True, id="timeout-with-live-process"),
        pytest.param(False, id="valid-json-with-live-grandchild"),
    ],
)
def test_failed_tree_cleanup_overrides_success_or_timeout(controlled_process, monkeypatch, running):
    run, _, _, _ = controlled_process
    process = run(FakeProcess(stdout=response() if not running else b"", running=running))

    class UnstoppableGroup(_ProductionOptions):
        attempted = False
        closed = False

        def assign_and_resume(self, _process, _deadline=None, **_options):
            pass

        def is_done(self, _process):
            return False

        def stop(self, _process):
            self.attempted = True
            self.stopped_at = clock.now
            raise process_supervision.ProcessSupervisionError("The tree did not stop.")

        def close(self):
            if self.closed:
                return
            self.closed = True
            process.kill()

    readers = []

    class Reader(threading.Thread):
        def start(self):
            readers.append(self)
            super().start()

    group = UnstoppableGroup()
    monkeypatch.setattr(process_supervision, "process_tree", lambda: group)
    monkeypatch.setattr(process_supervision, "threading", SimpleNamespace(**{**vars(threading), "Thread": Reader}))
    # Time passes only once both readers have ended, so the valid output is read before the deadline.
    clock = StepClock(lambda: len(readers) == 2 and not any(reader.is_alive() for reader in readers))
    monkeypatch.setattr(process_supervision, "time", clock)
    limit = 0.05 if running else 0.25
    monkeypatch.setattr(arm_resources_azure_cli, "_CLI_TIMEOUT_SECONDS", limit)
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == "FAILED"
    assert group.attempted and group.closed and process.stopped
    # The failed cleanup overrode the timeout, or the success read before it.
    assert (group.stopped_at >= limit) is running
    assert process.stdout.closed and process.stderr.closed
    assert_safe(error, RESOURCE_ID)


def test_exited_launcher_with_drained_pipes_stops_remaining_job_child(
    controlled_process, monkeypatch
):
    run, _, _, _ = controlled_process
    process = run(FakeProcess(stdout=response(), returncode=0))

    class ChildGroup(_ProductionOptions):
        child_stopped = False
        stop_calls = 0

        def assign_and_resume(self, _process, _deadline=None, **_options):
            pass

        def is_done(self, _process):
            return self.child_stopped

        def stop(self, _process):
            self.child_stopped = True
            self.stop_calls += 1

        def close(self):
            pass

    group = ChildGroup()
    monkeypatch.setattr(process_supervision, "process_tree", lambda: group)
    # Both pipes are drained before the clock can reach the deadline.
    monkeypatch.setattr(
        process_supervision, "time", StepClock(lambda: process.stdout.closed and process.stderr.closed),
    )
    monkeypatch.setattr(arm_resources_azure_cli, "_CLI_TIMEOUT_SECONDS", 0.25)
    result = arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert result.name == "cluster-1"
    assert group.child_stopped and group.stop_calls == 1
    assert process.stdout.closed and process.stderr.closed


def test_exited_launcher_with_pipe_held_by_child_still_times_out(controlled_process, monkeypatch):
    run, _, _, _ = controlled_process

    class HeldPipe:
        def __init__(self):
            self.released = threading.Event()
            self.closed = False

        def read(self, _size):
            self.released.wait()
            return b""

        def close(self):
            self.released.set()
            self.closed = True

    process = FakeProcess(stdout=response(), returncode=0)
    held_pipe = HeldPipe()
    process.stdout = held_pipe
    run(process)

    class ChildGroup(_ProductionOptions):
        child_stopped = False

        def assign_and_resume(self, _process, _deadline=None, **_options):
            pass

        def is_done(self, _process):
            return self.child_stopped

        def stop(self, _process):
            self.child_stopped = True
            held_pipe.released.set()

        def close(self):
            pass

    group = ChildGroup()
    monkeypatch.setattr(process_supervision, "process_tree", lambda: group)
    monkeypatch.setattr(process_supervision, "time", StepClock())
    monkeypatch.setattr(arm_resources_azure_cli, "_CLI_TIMEOUT_SECONDS", 0.02)
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == "TIMEOUT"
    assert group.child_stopped and held_pipe.closed and process.stderr.closed


def test_interrupted_read_stops_child_tree_and_returns_safe_cancelled(
    controlled_process, monkeypatch
):
    run, _, _, _ = controlled_process

    class InterruptedProcess(FakeProcess):
        def poll(self):
            if not self.stopped:
                raise KeyboardInterrupt("synthetic private value")
            return self.returncode

    class FakeTree(_ProductionOptions):
        child_stopped = False
        stopped = False
        closed = False

        def assign_and_resume(self, _process, _deadline=None, **_options):
            pass

        def is_done(self, process):
            return process.poll() is not None

        def stop(self, process):
            process.kill()
            self.child_stopped = True
            self.stopped = True

        def close(self):
            self.closed = True

    tree = FakeTree()
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    process = run(InterruptedProcess(stdout=response(), running=True))
    with pytest.raises((ArmResourceError, KeyboardInterrupt)) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert tree.stopped and tree.child_stopped and tree.closed
    assert process.stopped and process.stdout.closed and process.stderr.closed
    assert isinstance(error.value, ArmResourceError)
    assert error.value.code == "CANCELLED"
    assert_safe(error, RESOURCE_ID, ISSUER, "synthetic private value")


def test_windows_job_stops_suspended_launcher_if_assignment_fails():
    job = object.__new__(process_supervision.WindowsJob)
    job._members = []

    class EmptyJob:
        def WaitForSingleObject(self, _handle, _timeout):
            return 0

    job._kernel = EmptyJob()
    job._handle = 1
    job._assigned = False
    process = FakeProcess(running=True)
    job.stop(process)
    assert process.stopped


def _set_fake_active_process_count(buffer, size, count):
    assert size == 48
    assert process_supervision.JobAccounting.active_processes.offset == 40
    ctypes.memset(buffer, 0, size)
    ctypes.cast(buffer, ctypes.POINTER(ctypes.c_uint32))[10] = count


def _answer_fake_job_query(info_class, buffer, size, active):
    """Answer a stop's job queries: the accounting with `active` processes, or an empty process list."""
    if info_class == 3:
        ctypes.memset(buffer, 0, size)
        return True
    assert info_class == 1
    _set_fake_active_process_count(buffer, size, active)
    return True


def test_windows_job_accounting_waits_for_children_after_launcher_exits():
    job = object.__new__(process_supervision.WindowsJob)
    job._members = []
    process = FakeProcess(returncode=0)

    class AccountingKernel:
        active = 1

        def QueryInformationJobObject(self, _handle, info_class, buffer, size, _returned):
            assert info_class == 1
            _set_fake_active_process_count(buffer, size, self.active)
            return True

        def WaitForSingleObject(self, _handle, _timeout):
            raise AssertionError("A job handle does not signal on normal exit.")

    job._kernel = AccountingKernel()
    job._handle = 1
    job._assigned = True
    assert not job.is_done(process)
    job._kernel.active = 0
    assert job.is_done(process)


def test_windows_job_accounting_failure_cannot_claim_completion():
    job = object.__new__(process_supervision.WindowsJob)
    job._members = []

    class FailingKernel:
        def QueryInformationJobObject(self, _handle, _info_class, _buffer, _size, _returned):
            return False

    job._kernel = FailingKernel()
    job._handle = 1
    with pytest.raises(process_supervision.ProcessSupervisionError):
        job.is_done(FakeProcess())


def test_windows_job_terminates_assigned_tree_before_failure_returns():
    job = object.__new__(process_supervision.WindowsJob)
    job._members = []
    process = FakeProcess(running=True)

    class RunningJob:
        def __init__(self):
            self.terminated = False

        def QueryInformationJobObject(self, _handle, info_class, buffer, size, _returned):
            return _answer_fake_job_query(info_class, buffer, size, 0 if self.terminated else 2)

        def WaitForSingleObject(self, _handle, _timeout):
            raise AssertionError("A job handle does not signal on normal exit.")

        def TerminateJobObject(self, _handle, _exit_code):
            self.terminated = True
            process.kill()
            return True

    job._kernel = RunningJob()
    job._handle = 1
    job._assigned = True
    job.stop(process)
    assert job._kernel.terminated and process.stopped


def test_windows_job_waits_even_if_termination_call_reports_failure():
    job = object.__new__(process_supervision.WindowsJob)
    job._members = []
    process = FakeProcess(running=True)

    class UncertainJob:
        queries = 0

        def QueryInformationJobObject(self, _handle, info_class, buffer, size, _returned):
            self.queries += info_class == 1
            if self.queries >= 2:
                process.kill()
            return _answer_fake_job_query(info_class, buffer, size, 0 if process.stopped else 1)

        def WaitForSingleObject(self, _handle, _timeout):
            raise AssertionError("A job handle does not signal on normal exit.")

        def TerminateJobObject(self, _handle, _exit_code):
            return False

    job._kernel = UncertainJob()
    job._handle = 1
    job._assigned = True
    with pytest.raises(process_supervision.ProcessSupervisionError):
        job.stop(process)
    assert job._kernel.queries >= 2 and process.stopped


def test_windows_job_failed_termination_is_bounded_and_explicit(monkeypatch):
    monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0)
    job = object.__new__(process_supervision.WindowsJob)
    job._members = []
    process = FakeProcess(running=True)

    class UnstoppableJob:
        queried = False
        termination_attempted = False

        def QueryInformationJobObject(self, _handle, info_class, buffer, size, _returned):
            self.queried = True
            return _answer_fake_job_query(info_class, buffer, size, 2)

        def TerminateJobObject(self, _handle, _exit_code):
            self.termination_attempted = True
            return False

        def WaitForSingleObject(self, _handle, _timeout):
            raise AssertionError("Cleanup must not wait indefinitely on a job handle.")

    job._kernel = UnstoppableJob()
    job._handle = 1
    job._assigned = True
    with pytest.raises(process_supervision.ProcessSupervisionError):
        job.stop(process)
    assert job._kernel.queried and job._kernel.termination_attempted


class _MemberJob:
    """A job kernel that lists `ids`, each of which opens to a handle that has ended unless in `running`.

    `totals` gives the job's count of processes so far for each accounting query, repeating the last.
    `after` gives the active and total counts for each accounting query once the job is ended, repeating
    the last. `gone` IDs name no process, `others` name a process outside the job, and `denied` refuse
    to open.
    """

    def __init__(
        self, process, ids, *, totals=(1,), running=(), gone=(), others=(), denied=(), listing=None, after=None,
    ):
        self.process, self.ids, self.totals, self.after = process, ids, totals, list(after or ())
        self.running, self.gone, self.others, self.denied = set(running), set(gone), set(others), set(denied)
        self.listing = listing or (lambda: None)
        self.queries = self.lists = 0
        self.terminated = False
        self.waited, self.closed, self.timeouts = [], [], []

    def QueryInformationJobObject(self, _handle, info_class, buffer, size, _returned):
        if info_class == 3:
            self.lists += 1
            self.listing()
            listed = ctypes.cast(buffer, ctypes.POINTER(process_supervision._ProcessIds)).contents
            listed.assigned = listed.listed = len(self.ids)
            for index, pid in enumerate(self.ids):
                listed.ids[index] = pid
            return True
        active, total = 0 if self.terminated else 1, self.totals[min(self.queries, len(self.totals) - 1)]
        if self.terminated and self.after:
            active, total = self.after.pop(0) if len(self.after) > 1 else self.after[0]
        _set_fake_active_process_count(buffer, size, active)
        assert process_supervision.JobAccounting.total_processes.offset == 36
        ctypes.cast(buffer, ctypes.POINTER(ctypes.c_uint32))[9] = total
        self.queries += 1
        return True

    def TerminateJobObject(self, _handle, _exit_code):
        self.terminated = True
        self.process.kill()
        return True

    def OpenProcess(self, _access, _inherit, pid):
        if pid in self.gone | self.denied:
            ctypes.set_last_error(87 if pid in self.gone else 5)
            return 0
        return 1000 + pid

    def IsProcessInJob(self, handle, _job, member):
        member._obj.value = handle - 1000 not in self.others
        return True

    def WaitForSingleObject(self, handle, milliseconds):
        self.waited.append(handle - 1000)
        self.timeouts.append(milliseconds)
        return 0x102 if handle - 1000 in self.running else 0

    def CloseHandle(self, handle):
        self.closed.append(handle - 1000)
        return True


def _stop_member_job(kernel, process):
    job = object.__new__(process_supervision.WindowsJob)
    job._members = []
    job._kernel, job._handle, job._assigned = kernel, 1, True
    job.stop(process)


def test_windows_stop_waits_for_each_process_its_job_listed():
    process = FakeProcess(running=True)
    kernel = _MemberJob(process, [101, 102])
    _stop_member_job(kernel, process)
    assert kernel.terminated and kernel.waited == [101, 102] and sorted(kernel.closed) == [101, 102]


def test_windows_stop_cannot_confirm_a_listed_process_that_does_not_end(monkeypatch):
    monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0)
    process = FakeProcess(running=True)
    kernel = _MemberJob(process, [101], running={101})
    with pytest.raises(process_supervision.ProcessSupervisionError):
        _stop_member_job(kernel, process)
    assert kernel.waited == [101] and kernel.closed == [101]


@pytest.mark.skipif(os.name != "nt", reason="Windows error codes")
def test_windows_stop_passes_over_a_listed_process_that_ended():
    process = FakeProcess(running=True)
    # 101's ID names no process now, and 102's names one outside the job.
    kernel = _MemberJob(process, [101, 102, 103], gone={101}, others={102})
    _stop_member_job(kernel, process)
    assert kernel.waited == [103] and sorted(kernel.closed) == [102, 103]


@pytest.mark.skipif(os.name != "nt", reason="Windows error codes")
def test_windows_stop_cannot_confirm_a_listed_process_it_cannot_open():
    process = FakeProcess(running=True)
    kernel = _MemberJob(process, [101, 102], denied={102})
    with pytest.raises(process_supervision.ProcessSupervisionError):
        _stop_member_job(kernel, process)
    assert kernel.terminated and kernel.waited == [] and kernel.closed == [101]


def test_windows_stop_lists_again_when_a_process_joins_while_it_lists():
    process = FakeProcess(running=True)
    # The count moves from 2 to 3 during the first list, then holds.
    kernel = _MemberJob(process, [101], totals=(2, 2, 3, 3))
    _stop_member_job(kernel, process)
    assert kernel.lists == 2 and kernel.waited == [101] and kernel.closed == [101, 101]


@pytest.mark.parametrize("ends", [True, False], ids=["ended", "still-running"])
def test_windows_stop_charges_its_list_to_its_one_deadline(monkeypatch, ends):
    clock = SimpleNamespace(now=100.0)
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, "now", clock.now + seconds)
    monkeypatch.setattr(process_supervision, "time", clock)
    process = FakeProcess(running=True)

    def slow_list():
        # The list alone takes longer than the whole stop may.
        clock.now += process_supervision.STOP_SECONDS + 0.25

    kernel = _MemberJob(process, [101], running=() if ends else {101}, listing=slow_list)
    if ends:
        _stop_member_job(kernel, process)
    else:
        with pytest.raises(process_supervision.ProcessSupervisionError):
            _stop_member_job(kernel, process)
    # The job was still ended, then checked once without waiting.
    assert kernel.terminated and kernel.timeouts == [0]
    assert clock.now == pytest.approx(100.0 + process_supervision.STOP_SECONDS + 0.25)


def test_windows_stop_cannot_confirm_a_process_that_joined_while_the_job_ended():
    process = FakeProcess(running=True)
    # After the termination, one process is still ending, and one more joins and ends before the job is done.
    kernel = _MemberJob(process, [101], totals=(2,), after=[(1, 2), (0, 3)])
    with pytest.raises(process_supervision.ProcessSupervisionError):
        _stop_member_job(kernel, process)
    assert kernel.waited == [101] and kernel.closed == [101]


def test_windows_stop_closes_what_it_opened_when_interrupted_after_its_list():
    process = FakeProcess(running=True)
    kernel = _MemberJob(process, [101])
    stop = process_supervision.WindowsJob.stop.__code__

    def interrupt(frame, event, _arg):
        # An interrupt at the stop's first line once it holds the handles it opened.
        if event == "line" and frame.f_locals.get("members"):
            raise KeyboardInterrupt
        return interrupt

    previous = sys.gettrace()
    sys.settrace(lambda frame, _event, _arg: interrupt if frame.f_code is stop else None)
    try:
        with pytest.raises(KeyboardInterrupt):
            _stop_member_job(kernel, process)
    finally:
        sys.settrace(previous)
    assert kernel.closed == [101]


def test_windows_stop_waits_for_its_list_before_it_reports_a_failed_query():
    process = FakeProcess(running=True)
    kernel = _MemberJob(process, [101], totals=(2,), after=[(0, 3)])
    with pytest.raises(process_supervision.ProcessSupervisionError):
        _stop_member_job(kernel, process)
    assert kernel.waited == [101]


def test_windows_stop_cannot_confirm_a_process_that_joined_after_its_list():
    process = FakeProcess(running=True)
    # The count holds during the list and moves before the termination is checked.
    kernel = _MemberJob(process, [101], totals=(2, 2, 2, 3))
    with pytest.raises(process_supervision.ProcessSupervisionError):
        _stop_member_job(kernel, process)
    assert kernel.terminated and kernel.closed == [101]


def test_posix_group_stops_only_the_selected_process_group(monkeypatch):
    process = PosixLauncher()
    system = PosixSystem(monkeypatch, process, {process.pid + 1: (process.pid + 1, "S")})
    process_supervision.PosixProcessGroup().stop(process)
    assert system.signals == [(process.pid, process_supervision.signal.SIGKILL)]
    assert process.returncode == -9 and system.members[process.pid + 1][1] == "S"


def test_missing_tool_and_start_failure_have_safe_codes(controlled_process, monkeypatch):
    run, calls, _, _ = controlled_process
    monkeypatch.setattr(arm_resources_azure_cli, "resolve_tool_from_path", lambda _name: None)
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == "TOOL_MISSING"
    assert not calls
    assert_safe(error, RESOURCE_ID)

    monkeypatch.setattr(
        arm_resources_azure_cli,
        "resolve_tool_from_path",
        lambda _name: str(Path.cwd().resolve() / "az"),
    )
    monkeypatch.setattr(
        arm_resources_azure_cli.subprocess,
        "Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError(ISSUER)),
    )
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == "TOOL_MISSING"
    assert_safe(error, ISSUER, RESOURCE_ID)


def test_fact_extraction_is_boolean_only_and_never_discloses_issuer(controlled_process):
    run, _, _, _ = controlled_process
    run(
        FakeProcess(
            stdout=response(
                properties={
                    "oidcIssuerProfile": {
                        "enabled": True,
                        "issuerUrl": ISSUER,
                        "selfHostedIssuerUrl": ISSUER,
                    },
                    "securityProfile": {"workloadIdentity": {"enabled": True}},
                }
            )
        )
    )
    result = arm_resources_azure_cli.AzureCliArmReader().read(
        reference(),
        facts=frozenset(
            {
                "connectedClusters.workloadIdentityEnabled",
                "connectedClusters.oidcIssuerAvailable",
            }
        ),
    )
    assert result.facts == {
        "connectedClusters.workloadIdentityEnabled": True,
        "connectedClusters.oidcIssuerAvailable": True,
    }
    assert ISSUER not in repr(result) and ISSUER not in str(result)


class FakeFutureArmReader:
    identity = CapabilityProviderIdentity(
        name="azure-sdk", version=None, version_provenance=VersionProvenance.UNKNOWN
    )

    def __init__(self, private_document):
        self._document = private_document

    def read(self, ref, *, facts=frozenset(), references=frozenset()):
        document = self._document
        observation = ArmResourceObservation(
            resource_id=document["id"],
            resource_type=document["type"],
            location=document["location"],
            name=document["name"],
            facts=arm_resources.normalize_arm_resource_facts(ref, document, facts=facts),
            references=arm_resources.normalize_arm_resource_references(ref, document, references=references),
        )
        validate_arm_observation(ref, observation)
        return observation

    def list_children(self, request, *, deadline, stop_requested=None, verified_parent=None):
        raise ArmResourceError("UNSUPPORTED_PROVIDER")


def test_cli_and_future_provider_use_identical_reference_projection(controlled_process):
    run, _, _, _ = controlled_process
    related = RESOURCE_ID.replace(
        "Microsoft.Kubernetes/connectedClusters/cluster-1",
        "Microsoft.ExtendedLocation/customLocations/location-1",
    )
    document = json.loads(response(extendedLocation={"name": related}, privateValue=ISSUER))
    requested = frozenset({"extendedLocation"})
    run(FakeProcess(json.dumps(document).encode("utf-8")))
    cli = arm_resources_azure_cli.AzureCliArmReader().read(reference(), references=requested)
    alternative = FakeFutureArmReader(document).read(reference(), references=requested)
    assert cli == alternative
    assert cli.references == {"extendedLocation": related}
    assert related not in repr(cli) and ISSUER not in repr(cli)

@pytest.mark.parametrize(
    ("properties", "expected"),
    [
        pytest.param(
            {
                "securityProfile": {"workloadIdentity": {"enabled": False}},
                "oidcIssuerProfile": {"enabled": True, "issuerUrl": ISSUER},
            },
            (False, True),
            id="oidc-on-workload-off",
        ),
        pytest.param(
            {
                "securityProfile": {"workloadIdentity": {"enabled": True}},
                "oidcIssuerProfile": {"enabled": False, "issuerUrl": ISSUER},
            },
            (True, True),
            id="workload-on-oidc-flag-off",
        ),
        pytest.param(
            {"securityProfile": {"workloadIdentity": {"enabled": True}}},
            (True, False),
            id="no-oidc-profile",
        ),
        pytest.param(
            {"oidcIssuerProfile": {"issuerUrl": ISSUER}},
            (False, True),
            id="no-workload-profile",
        ),
        pytest.param({}, (False, False), id="no-optional-profiles"),
        pytest.param(
            {"workloadIdentityEnabled": True, "oidcIssuerUrl": ISSUER},
            (False, False),
            id="unrelated-paths-do-not-count",
        ),
    ],
)
def test_cli_and_future_provider_use_closed_identical_fact_normalization(
    controlled_process, properties, expected
):
    run, _, _, _ = controlled_process
    ref = reference()
    document = json.loads(response(properties=properties))
    original_document = json.dumps(document, sort_keys=True)
    requested = frozenset(
        {
            "connectedClusters.workloadIdentityEnabled",
            "connectedClusters.oidcIssuerAvailable",
        }
    )
    fake = FakeFutureArmReader(document)
    assert isinstance(fake, ArmResourceReader)
    run(FakeProcess(stdout=json.dumps(document).encode("utf-8")))
    cli_observation = arm_resources_azure_cli.AzureCliArmReader().read(ref, facts=requested)
    fake_observation = fake.read(ref, facts=requested)
    assert (
        cli_observation.facts
        == fake_observation.facts
        == {
            "connectedClusters.workloadIdentityEnabled": expected[0],
            "connectedClusters.oidcIssuerAvailable": expected[1],
        }
    )
    assert set(fake_observation.facts) == requested
    assert all(type(value) is bool for value in fake_observation.facts.values())
    assert json.dumps(document, sort_keys=True) == original_document
    for observation in (cli_observation, fake_observation):
        assert ISSUER not in str(observation) and ISSUER not in repr(observation)
        assert RESOURCE_ID not in repr(observation)


@pytest.mark.parametrize(
    "properties",
    [
        pytest.param({"securityProfile": ISSUER}, id="invalid-security-profile"),
        pytest.param({"securityProfile": {"workloadIdentity": ISSUER}}, id="invalid-workload"),
        pytest.param(
            {"securityProfile": {"workloadIdentity": {"enabled": "true"}}},
            id="invalid-workload-enabled",
        ),
        pytest.param({"securityProfile": {"workloadIdentity": {}}}, id="missing-enabled-field"),
        pytest.param({"oidcIssuerProfile": {"issuerUrl": [ISSUER]}}, id="invalid-issuer-url"),
        pytest.param([ISSUER], id="invalid-properties-shape"),
    ],
)
def test_cli_and_future_provider_reject_malformed_facts_without_value_leakage(
    controlled_process, properties
):
    run, _, _, _ = controlled_process
    ref = reference()
    document = json.loads(response(properties=properties))
    requested = frozenset(
        {
            "connectedClusters.workloadIdentityEnabled",
            "connectedClusters.oidcIssuerAvailable",
        }
    )
    run(FakeProcess(stdout=json.dumps(document).encode("utf-8")))
    for reader in (arm_resources_azure_cli.AzureCliArmReader(), FakeFutureArmReader(document)):
        with pytest.raises(ArmResourceError) as error:
            reader.read(ref, facts=requested)
        assert error.value.code == "INVALID_OBSERVATION"
        assert_safe(error, ISSUER, RESOURCE_ID, ref.subscription)


@pytest.mark.parametrize(
    ("ref", "requested"),
    [
        pytest.param(reference(), "connectedClusters.privateIssuer", id="unknown-fact"),
        pytest.param(
            reference(
                RESOURCE_ID.replace(TYPE, "Microsoft.HybridCompute/machines"),
                "Microsoft.HybridCompute/machines",
            ),
            "connectedClusters.oidcIssuerAvailable",
            id="wrong-resource-type",
        ),
    ],
)
def test_neutral_normalizer_rejects_unrecognized_or_wrong_type_facts(ref, requested):
    document = json.loads(response(ref, properties={"oidcIssuerProfile": {"issuerUrl": ISSUER}}))
    with pytest.raises(ArmResourceError) as error:
        arm_resources.normalize_arm_resource_facts(ref, document, facts=frozenset({requested}))
    assert error.value.code == "UNSUPPORTED_FACT"
    assert_safe(error, ISSUER, ref.resource_id, ref.subscription)


def test_cli_calls_neutral_fact_normalizer_at_read_boundary(controlled_process, monkeypatch):
    run, _, _, _ = controlled_process
    run(FakeProcess(stdout=response(properties={})))
    normalizer = arm_resources.normalize_arm_resource_facts
    calls = []

    def tracked(ref, document, *, facts):
        calls.append((ref, document, facts))
        return normalizer(ref, document, facts=facts)

    monkeypatch.setattr(arm_resources_azure_cli, "normalize_arm_resource_facts", tracked)
    requested = frozenset({"connectedClusters.oidcIssuerAvailable"})
    observation = arm_resources_azure_cli.AzureCliArmReader().read(reference(), facts=requested)
    assert observation.facts == {"connectedClusters.oidcIssuerAvailable": False}
    assert len(calls) == 1 and calls[0][2] == requested


@pytest.mark.parametrize(
    ("security_profile", "oidc_enabled", "workload_enabled"),
    [
        pytest.param({"workloadIdentity": {"enabled": False}}, True, False, id="oidc-on-wi-off"),
        pytest.param({"workloadIdentity": {"enabled": True}}, False, True, id="oidc-off-wi-on"),
        pytest.param(None, True, False, id="security-profile-absent"),
        pytest.param({}, True, False, id="workload-profile-absent"),
    ],
)
def test_workload_identity_uses_security_profile_not_oidc_profile(
    controlled_process, security_profile, oidc_enabled, workload_enabled
):
    run, _, _, _ = controlled_process
    properties = {"oidcIssuerProfile": {"enabled": oidc_enabled, "issuerUrl": ISSUER}}
    if security_profile is not None:
        properties["securityProfile"] = security_profile
    run(FakeProcess(stdout=response(properties=properties)))
    observation = arm_resources_azure_cli.AzureCliArmReader().read(
        reference(),
        facts=frozenset(
            {
                "connectedClusters.workloadIdentityEnabled",
                "connectedClusters.oidcIssuerAvailable",
            }
        ),
    )
    assert observation.facts == {
        "connectedClusters.workloadIdentityEnabled": workload_enabled,
        "connectedClusters.oidcIssuerAvailable": True,
    }
    assert ISSUER not in repr(observation) and ISSUER not in str(observation)


@pytest.mark.parametrize(
    "security_profile",
    [
        pytest.param(ISSUER, id="security-profile-string"),
        pytest.param({"workloadIdentity": ISSUER}, id="workload-profile-string"),
        pytest.param({"workloadIdentity": {"enabled": "true"}}, id="enabled-string"),
        pytest.param({"workloadIdentity": {"enabled": 1}}, id="enabled-number"),
        pytest.param({"workloadIdentity": {"enabled": None}}, id="enabled-null"),
        pytest.param({"workloadIdentity": {}}, id="enabled-missing"),
    ],
)
def test_malformed_workload_identity_is_invalid_observation_without_values(
    controlled_process, security_profile
):
    run, _, _, _ = controlled_process
    run(
        FakeProcess(
            stdout=response(
                properties={
                    "oidcIssuerProfile": {"enabled": True, "issuerUrl": ISSUER},
                    "securityProfile": security_profile,
                }
            )
        )
    )
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(
            reference(),
            facts=frozenset({"connectedClusters.workloadIdentityEnabled"}),
        )
    assert error.value.code == "INVALID_OBSERVATION"
    assert_safe(error, ISSUER, RESOURCE_ID)


def test_missing_optional_oidc_profile_means_both_facts_are_false(controlled_process):
    run, _, _, _ = controlled_process
    run(FakeProcess(stdout=response(properties={})))
    result = arm_resources_azure_cli.AzureCliArmReader().read(
        reference(),
        facts=frozenset(
            {
                "connectedClusters.workloadIdentityEnabled",
                "connectedClusters.oidcIssuerAvailable",
            }
        ),
    )
    assert result.facts == {
        "connectedClusters.workloadIdentityEnabled": False,
        "connectedClusters.oidcIssuerAvailable": False,
    }


def test_workload_identity_remains_true_without_oidc_profile(controlled_process):
    run, _, _, _ = controlled_process
    run(
        FakeProcess(
            stdout=response(properties={"securityProfile": {"workloadIdentity": {"enabled": True}}})
        )
    )
    result = arm_resources_azure_cli.AzureCliArmReader().read(
        reference(),
        facts=frozenset(
            {
                "connectedClusters.workloadIdentityEnabled",
                "connectedClusters.oidcIssuerAvailable",
            }
        ),
    )
    assert result.facts == {
        "connectedClusters.workloadIdentityEnabled": True,
        "connectedClusters.oidcIssuerAvailable": False,
    }


@pytest.mark.parametrize(
    "properties",
    [
        {"securityProfile": {"workloadIdentity": {"enabled": "true"}}},
        {"oidcIssuerProfile": {"enabled": True, "issuerUrl": [ISSUER]}},
        {
            "securityProfile": {"workloadIdentity": {"enabled": None}},
            "oidcIssuerProfile": {"issuerUrl": ISSUER},
        },
    ],
)
def test_invalid_fact_types_are_rejected_without_raw_properties(controlled_process, properties):
    run, _, _, _ = controlled_process
    run(FakeProcess(stdout=response(properties=properties)))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(
            reference(),
            facts=frozenset(
                {
                    "connectedClusters.workloadIdentityEnabled",
                    "connectedClusters.oidcIssuerAvailable",
                }
            ),
        )
    assert error.value.code == "INVALID_OBSERVATION"
    assert_safe(error, ISSUER, RESOURCE_ID)


def test_non_cluster_or_unknown_facts_rejected_before_process(controlled_process):
    _, calls, _, _ = controlled_process
    for ref, fact in [
        (reference(RESOURCE_ID, TYPE), "connectedClusters.privateIssuer"),
        (
            reference(
                RESOURCE_ID.replace(TYPE, "Microsoft.HybridCompute/machines"),
                "Microsoft.HybridCompute/machines",
            ),
            "connectedClusters.oidcIssuerAvailable",
        ),
    ]:
        with pytest.raises(ArmResourceError) as error:
            arm_resources_azure_cli.AzureCliArmReader().read(ref, facts=frozenset({fact}))
        assert error.value.code == "UNSUPPORTED_FACT"
    assert not calls


def test_selected_provider_is_explicit_and_fake_reader_is_interchangeable(monkeypatch):
    selected = new_arm_reader()
    assert isinstance(selected, ArmResourceReader)
    assert selected.identity == CapabilityProviderIdentity(
        name="azure-cli", version=None, version_provenance=VersionProvenance.UNKNOWN
    )
    with pytest.raises(ArmResourceError) as error:
        new_arm_reader("azure-sdk")
    assert error.value.code == "UNSUPPORTED_PROVIDER"

    class FakeReader:
        identity = CapabilityProviderIdentity(
            name="fake", version=None, version_provenance=VersionProvenance.UNKNOWN
        )

        def read(self, ref, *, facts=frozenset()):
            return ArmResourceObservation(
                ref.resource_id,
                ref.resource_type,
                "westus",
                ref.name,
                {fact: False for fact in facts},
            )

        def list_children(self, request, *, deadline, stop_requested=None, verified_parent=None):
            raise ArmResourceError("UNSUPPORTED_PROVIDER")

    monkeypatch.setitem(arm_resources._READERS, "fake", FakeReader)
    fake = new_arm_reader("fake")
    assert isinstance(fake, ArmResourceReader)
    for ref in (
        reference(),
        reference(
            RESOURCE_ID.replace(
                "12345678-1234-1234-1234-123456789abc", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            )
        ),
    ):
        observed = fake.read(ref, facts=frozenset({"connectedClusters.oidcIssuerAvailable"}))
        validate_arm_observation(ref, observed)
        assert not observed.facts["connectedClusters.oidcIssuerAvailable"]


# Lists of a parent's children through `az rest`.

CLUSTER_API = "2026-05-01"
EXTENSION_TYPE = "Microsoft.KubernetesConfiguration/extensions"
EXTENSIONS = f"{RESOURCE_ID}/providers/{EXTENSION_TYPE}"
ORIGIN = "https://management.azure.com"
CLUSTER_PAYLOAD = f"{ORIGIN}{RESOURCE_ID}?api-version={CLUSTER_API}".encode()
FIRST_PAGE = f"{ORIGIN}{EXTENSIONS}?api-version=2023-05-01".encode()
REST = ["rest", "--method", "get", "--url", "@-", "--output", "json", "--only-show-errors"]
CLOUD = ["cloud", "show", "--output", "json", "--only-show-errors"]
_ABSENT = object()


def cluster_request(resource_id=RESOURCE_ID):
    return arm_resources.ListRequest(
        arm_resources.ARC_CLUSTER_EXTENSIONS,
        parse_arm_resource_id(resource_id, expected_type=TYPE, api_version=CLUSTER_API),
    )


def cluster(**changes):
    return {"id": RESOURCE_ID, "type": TYPE, "name": "cluster-1", "location": "eastus", **changes}


def extension(child_name, extension_type="microsoft.iotoperations", **changes):
    child = {
        "id": f"{EXTENSIONS}/{child_name}",
        "name": child_name,
        "type": EXTENSION_TYPE,
        "properties": {
            "extensionType": extension_type,
            "version": None,
            "currentVersion": "1.4.112",
            "releaseTrain": "stable",
            "provisioningState": "Succeeded",
            "configurationSettings": {"private": ISSUER},
        },
    }
    child.update(changes)
    return child


def page(*children, next_link=_ABSENT):
    document = {"value": list(children)}
    if next_link is not _ABSENT:
        document["nextLink"] = next_link
    return document


def next_link(token, *, origin=ORIGIN, path=EXTENSIONS, query=None):
    return f"{origin}{path}?" + (query or f"api-version=2023-05-01&$skiptoken={token}")


def link_payload(link):
    return link.encode()


def cloud(resource_manager=ORIGIN + "/"):
    return {"name": "AzureCloud", "endpoints": {"resourceManager": resource_manager}}


class ScriptedAzureCli:
    """Answers each `az` call by its request: `cloud` for the cloud lookup, else the URL it goes to.

    As Azure CLI 2.94.1 does, a request URL on stdin that holds `://` goes as it is, and any other
    goes after `resource_manager`, the cloud's endpoint at the time of the call. Each answer is a
    JSON document, a `(returncode, stdout, stderr)` tuple, an exception to raise or a callable run at
    the call. A cloud lookup without an answer of its own gets the current endpoint. The fake clock
    moves `elapsed` seconds per call.
    """

    def __init__(self, monkeypatch, tmp_path):
        self.tool = str(tmp_path / ("az.cmd" if os.name == "nt" else "az"))
        self.routes, self.calls = {}, []
        self.now, self.elapsed = 1000.0, 0.5
        self.environment = {"PATH": "unchanged"}
        self.resource_manager = ORIGIN + "/"
        self._lock = threading.Lock()
        monkeypatch.setattr(
            arm_resources_azure_cli, "resolve_tool_from_path", lambda name: self.tool if name == "az" else None,
        )
        monkeypatch.setattr(arm_resources_azure_cli, "_run_az", self.run)
        monkeypatch.setattr(arm_resources_azure_cli, "azure_cli_environment", lambda: dict(self.environment))
        monkeypatch.setattr(arm_resources_azure_cli, "time", self)

    def monotonic(self):
        return self.now

    def answer(self, key, *answers):
        self.routes.setdefault(key, []).extend(answers)
        return self

    def run(self, argv, *, timeout=None, input=None, stdout_limit=None, environment=None):
        with self._lock:
            key = "cloud" if argv[1:] == CLOUD else self.destination(input)
            self.calls.append(SimpleNamespace(
                argv=argv, key=key, timeout=timeout, input=input, stdout_limit=stdout_limit,
                environment=environment, at=self.now,
            ))
            answers = self.routes.get(key) or ([cloud(self.resource_manager)] if key == "cloud" else self.routes[key])
            answer = answers.pop(0)
            self.now += self.elapsed
        if callable(answer):
            answer = answer()
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, tuple):
            return answer
        return 0, json.dumps(answer).encode(), b""

    def keys(self):
        return [call.key for call in self.calls]

    def destination(self, payload):
        url = payload.decode("ascii")
        return (url if "://" in url else self.resource_manager.rstrip("/") + "/" + url.lstrip("/")).encode()


@pytest.fixture
def azure_cli(monkeypatch, tmp_path):
    return ScriptedAzureCli(monkeypatch, tmp_path)


def list_extensions(reader=None, request=None, **options):
    reader = reader or arm_resources_azure_cli.AzureCliArmReader()
    return reader.list_children(request or cluster_request(), deadline=options.pop("deadline", None), **options)


def reader_with_cloud_endpoint():
    """A reader that already holds the cloud's ARM endpoint, so a list's first call reads its parent."""
    reader = arm_resources_azure_cli.AzureCliArmReader()
    configuration = arm_resources_azure_cli._configuration(
        reader._tool(), arm_resources_azure_cli.azure_cli_environment(),
    )
    reader._keep_cloud_endpoint(configuration, arm_resources_azure_cli._cloud_arm_endpoint(ORIGIN + "/"))
    return reader


def test_a_list_reads_the_cluster_then_follows_every_page_on_stdin(azure_cli):
    second = next_link("page-2")
    azure_cli.answer(CLUSTER_PAYLOAD, cluster(id=RESOURCE_ID.upper().replace("/SUBSCRIPTIONS", "/subscriptions")))
    azure_cli.answer(FIRST_PAGE, page(extension("zeta", "Microsoft.Arc.Other"), extension("alpha"), next_link=second))
    azure_cli.answer("cloud", cloud())
    azure_cli.answer(link_payload(second), page(extension("Beta", "microsoft.secretsynccontroller"), next_link=None))

    result = list_extensions()

    assert azure_cli.keys() == ["cloud", CLUSTER_PAYLOAD, FIRST_PAGE, link_payload(second)]
    assert [call.argv for call in azure_cli.calls] == [
        [azure_cli.tool, *CLOUD], [azure_cli.tool, *REST], [azure_cli.tool, *REST], [azure_cli.tool, *REST],
    ]
    # One environment, checked once, reaches every call.
    assert all(call.environment == azure_cli.environment for call in azure_cli.calls)
    assert result.parent_id == RESOURCE_ID.upper().replace("/SUBSCRIPTIONS", "/subscriptions")
    assert [item["name"] for item in result.items] == ["alpha", "Beta", "zeta"]
    assert dict(result.items[0]) == {
        "id": f"{EXTENSIONS}/alpha", "name": "alpha", "extensionType": "microsoft.iotoperations",
        "version": None, "currentVersion": "1.4.112", "releaseTrain": "stable", "provisioningState": "Succeeded",
    }
    assert (result.calls, result.pages) == (3, 2)
    assert result.output_bytes == sum(
        len(json.dumps(document).encode()) for document in (
            cloud(),
            cluster(id=RESOURCE_ID.upper().replace("/SUBSCRIPTIONS", "/subscriptions")),
            page(extension("zeta", "Microsoft.Arc.Other"), extension("alpha"), next_link=second),
            page(extension("Beta", "microsoft.secretsynccontroller"), next_link=None),
        )
    )
    assert ISSUER not in repr(result) and RESOURCE_ID not in repr(result)


@pytest.mark.parametrize("last", [_ABSENT, None, ""], ids=["absent", "null", "empty"])
def test_a_single_page_list_checks_the_cloud_endpoint_before_its_first_request(azure_cli, last):
    reader = arm_resources_azure_cli.AzureCliArmReader()
    azure_cli.answer(CLUSTER_PAYLOAD, cluster(), cluster()).answer(FIRST_PAGE, page(next_link=last), page())
    result = list_extensions(reader)
    assert azure_cli.keys() == ["cloud", CLUSTER_PAYLOAD, FIRST_PAGE]
    assert result.items == () and (result.calls, result.pages) == (2, 1)
    # The reader keeps the endpoint for its next list.
    list_extensions(reader)
    assert azure_cli.keys() == ["cloud", CLUSTER_PAYLOAD, FIRST_PAGE, CLUSTER_PAYLOAD, FIRST_PAGE]


@pytest.mark.parametrize("endpoint", [
    pytest.param("http://management.azure.com/", id="http"),
    pytest.param("https://user@management.azure.com/", id="user-information"),
    pytest.param("https://management.azure.com/#x", id="fragment"),
    pytest.param("https://management.azure.com/prefix", id="path"),
    pytest.param("https://management.azure.com/?a=1", id="query"),
])
@pytest.mark.parametrize("verified", [False, True], ids=["parent-read", "verified-parent"])
def test_a_list_sends_no_request_to_a_cloud_endpoint_that_is_not_an_https_host(azure_cli, endpoint, verified):
    observation = ArmResourceObservation(RESOURCE_ID, TYPE, "eastus", "cluster-1", {}) if verified else None
    azure_cli.answer("cloud", cloud(endpoint)).answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page())
    with pytest.raises(ArmResourceError) as error:
        list_extensions(verified_parent=observation)
    assert error.value.code == "INVALID_ENDPOINT" and error.value.attempts == 0
    assert azure_cli.keys() == ["cloud"]
    assert_safe(error, endpoint)


def test_a_continuation_matches_its_names_ignoring_case_and_goes_on_as_the_server_spelled_it(azure_cli):
    spelled = next_link(None, path=EXTENSIONS.lower(), query="$SkipToken=Opaque%2BToken&API-Version=2023-05-01")
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page(extension("a"), next_link=spelled))
    azure_cli.answer(link_payload(spelled), page(extension("b")))
    result = list_extensions()
    assert azure_cli.calls[-1].input == link_payload(spelled)
    assert [item["name"] for item in result.items] == ["a", "b"]


# Azure CLI 2.70.0 attaches the ARM token when the URL starts with the endpoint as configured, and
# 2.94.1 when it has the endpoint's origin. A request that starts with the configured endpoint meets
# both, whatever spelling of the origin a `nextLink` uses.
@pytest.mark.parametrize(("endpoint", "link_origin"), [
    pytest.param("https://management.azure.com:443/", ORIGIN, id="endpoint-port-443"),
    pytest.param("https://management.azure.com/", ORIGIN + ":443", id="next-link-port-443"),
    pytest.param("https://MANAGEMENT.Azure.com/", ORIGIN, id="uppercase-host"),
    pytest.param("https://[2001:db8:0:0:0:0:0:1]/", "https://[2001:db8::1]", id="ipv6-long-form"),
    pytest.param("https://management.azure.com", ORIGIN, id="no-trailing-slash"),
])
def test_every_request_starts_with_the_endpoint_as_configured(azure_cli, endpoint, link_origin):
    reader = arm_resources_azure_cli.AzureCliArmReader()
    base = endpoint.rstrip("/")
    link = next_link("t", origin=link_origin)
    expected = [
        f"{base}{RESOURCE_ID}?api-version={CLUSTER_API}".encode(),
        f"{base}{EXTENSIONS}?api-version=2023-05-01".encode(),
        f"{base}{EXTENSIONS}?api-version=2023-05-01&$skiptoken=t".encode(),
    ]
    azure_cli.answer("cloud", cloud(endpoint))
    azure_cli.answer(expected[0], cluster(), cluster())
    azure_cli.answer(expected[1], page(extension("a"), next_link=link), page(extension("a"), next_link=link))
    azure_cli.answer(expected[2], page(extension("b")), page(extension("b")))
    # A second list on the reader uses the endpoint it kept, spelled as configured.
    for _ in range(2):
        assert [item["name"] for item in list_extensions(reader).items] == ["a", "b"]
    assert azure_cli.keys() == ["cloud", *expected, *expected]
    sent = [call.input.decode("ascii") for call in azure_cli.calls if call.key != "cloud"]
    assert len(sent) == 6 and all(url.startswith(endpoint) for url in sent)


def test_the_cloud_origin_is_read_once_per_reader(azure_cli):
    reader = arm_resources_azure_cli.AzureCliArmReader()
    for token in ("first", "second"):
        link = next_link(token)
        azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page(next_link=link))
        azure_cli.answer(link_payload(link), page())
    azure_cli.answer("cloud", cloud())
    list_extensions(reader)
    list_extensions(reader)
    assert azure_cli.keys().count("cloud") == 1
    # Another reader reads it again.
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page(next_link=next_link("third")))
    azure_cli.answer(link_payload(next_link("third")), page()).answer("cloud", cloud())
    list_extensions()
    assert azure_cli.keys().count("cloud") == 2


def test_lists_on_parallel_site_threads_share_one_reader(azure_cli):
    reader = arm_resources_azure_cli.AzureCliArmReader()
    started = threading.Barrier(2)
    for token in ("site-a", "site-b"):
        azure_cli.answer(link_payload(next_link(token)), page(extension(token)))
    azure_cli.answer(CLUSTER_PAYLOAD, cluster(), cluster())
    azure_cli.answer(FIRST_PAGE, page(next_link=next_link("site-a")), page(next_link=next_link("site-b")))
    azure_cli.answer("cloud", cloud(), cloud())
    results, errors = [], []

    def site():
        started.wait(10)
        try:
            results.append(list_extensions(reader))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=site) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert errors == []
    assert sorted(result.items[0]["name"] for result in results) == ["site-a", "site-b"]
    assert 1 <= azure_cli.keys().count("cloud") <= 2


def test_a_cloud_change_after_the_check_moves_no_request_of_a_later_list(azure_cli):
    reader = arm_resources_azure_cli.AzureCliArmReader()
    link = next_link("t")
    azure_cli.answer(CLUSTER_PAYLOAD, cluster(), cluster()).answer(FIRST_PAGE, page(next_link=link), page(next_link=link))
    azure_cli.answer(link_payload(link), page(), page())
    list_extensions(reader)
    # Azure CLI's cloud now names another endpoint, which the kept origin does not follow.
    azure_cli.resource_manager = "http://elsewhere.example.invalid/"
    list_extensions(reader)
    assert azure_cli.keys() == [
        "cloud", CLUSTER_PAYLOAD, FIRST_PAGE, link_payload(link), CLUSTER_PAYLOAD, FIRST_PAGE, link_payload(link),
    ]


def test_a_cloud_change_during_a_list_moves_none_of_its_requests(azure_cli):
    link = next_link("t")

    def checked_then_changed():
        azure_cli.resource_manager = "http://elsewhere.example.invalid/"
        return cloud()

    azure_cli.answer("cloud", checked_then_changed).answer(CLUSTER_PAYLOAD, cluster())
    azure_cli.answer(FIRST_PAGE, page(extension("a"), next_link=link)).answer(link_payload(link), page(extension("b")))
    result = list_extensions()
    assert azure_cli.keys() == ["cloud", CLUSTER_PAYLOAD, FIRST_PAGE, link_payload(link)]
    assert [item["name"] for item in result.items] == ["a", "b"]


def test_parallel_lists_that_find_different_endpoints_each_use_their_own(azure_cli):
    reader = arm_resources_azure_cli.AzureCliArmReader()
    both_looking = threading.Barrier(2)
    other = "https://management.usgovcloudapi.net"

    def lookup(endpoint):
        def answer():
            # Both lookups run before either list keeps what it found.
            both_looking.wait(10)
            return cloud(endpoint + "/")
        return answer

    azure_cli.answer("cloud", lookup(ORIGIN), lookup(other))
    for origin, name in ((ORIGIN, "public"), (other, "government")):
        azure_cli.answer(f"{origin}{RESOURCE_ID}?api-version={CLUSTER_API}".encode(), cluster())
        azure_cli.answer(f"{origin}{EXTENSIONS}?api-version=2023-05-01".encode(), page(extension(name)))
    results, errors = [], []

    def site():
        try:
            results.append(list_extensions(reader))
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=site) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(10)
    assert errors == []
    assert sorted(result.items[0]["name"] for result in results) == ["government", "public"]


def test_the_reader_keeps_the_endpoint_only_for_the_same_azure_cli_and_environment(azure_cli, tmp_path):
    reader = arm_resources_azure_cli.AzureCliArmReader()
    azure_cli.answer(CLUSTER_PAYLOAD, *[cluster()] * 4).answer(FIRST_PAGE, *[page()] * 4)
    list_extensions(reader)
    azure_cli.environment["AZURE_CONFIG_DIR"] = str(tmp_path / "other-config")
    list_extensions(reader)
    azure_cli.tool = str(tmp_path / ("other-az.cmd" if os.name == "nt" else "other-az"))
    list_extensions(reader)
    list_extensions(reader)
    assert azure_cli.keys().count("cloud") == 3
    assert [call.argv[0] for call in azure_cli.calls if call.key == "cloud"][-1] == azure_cli.tool

@pytest.mark.parametrize(
    "link",
    [
        pytest.param(next_link("t", origin="https://elsewhere.example.invalid"), id="other-host"),
        pytest.param(next_link("t", origin="http://management.azure.com"), id="http"),
        pytest.param(next_link("t", origin="https://user@management.azure.com"), id="user-information"),
        pytest.param(next_link("t", origin="https://management.azure.com:444"), id="other-port"),
        pytest.param(next_link("t") + "#fragment", id="fragment"),
        pytest.param(next_link("t", path=EXTENSIONS + "/other"), id="other-path"),
        pytest.param(next_link("t", path=RESOURCE_ID), id="parent-path"),
        pytest.param(next_link(None, query="api-version=2023-05-01"), id="no-continuation"),
        pytest.param(next_link(None, query="api-version=2023-05-01&$skiptoken="), id="empty-continuation"),
        pytest.param(next_link(None, query="$skiptoken=t"), id="no-api-version"),
        pytest.param(next_link(None, query="api-version=2024-01-01&$skiptoken=t"), id="other-api-version"),
        pytest.param(next_link(None, query="api-version=2023-05-01&$skiptoken=t&x=1"), id="extra-key"),
        pytest.param(next_link(None, query="api-version=2023-05-01&$top=1"), id="other-continuation"),
        pytest.param(next_link(None, query="$skiptoken=a&$SkipToken=b"), id="key-twice-in-other-case"),
        pytest.param(next_link(None, query="api-version=2023-05-01&&$skiptoken=t"), id="malformed-query"),
        pytest.param(next_link("t\n"), id="line-break"),
        pytest.param(next_link("t\tu"), id="tab"),
        pytest.param(next_link("t u"), id="space"),
        pytest.param(next_link("{subscriptionId}"), id="placeholder"),
        pytest.param(next_link("x://y"), id="absolute-url-inside"),
        pytest.param(next_link("t", origin="https://management.azure.com:0"), id="port-zero"),
        pytest.param(next_link("t", origin="https://[management.azure.com"), id="unclosed-bracket"),
        pytest.param(next_link("t\u00e9"), id="not-ascii"),
        pytest.param(next_link("t" * 8 * 1024), id="over-the-input-limit"),
        pytest.param(" \t", id="only-white-space"),
        pytest.param(" " + next_link("t"), id="leading-space"),
        pytest.param(EXTENSIONS + "?api-version=2023-05-01&$skiptoken=t", id="relative"),
    ],
)
def test_a_next_link_outside_its_rules_fails_the_list(azure_cli, link):
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page(extension("a"), next_link=link))
    azure_cli.answer("cloud", cloud())
    with pytest.raises(ArmResourceError) as error:
        list_extensions()
    assert error.value.code == "INVALID_OBSERVATION" and error.value.attempts == 2
    assert [key for key in azure_cli.keys() if key != "cloud"] == [CLUSTER_PAYLOAD, FIRST_PAGE]
    assert_safe(error, RESOURCE_ID, link)


# A path that would read as another authority or a second URL never reaches Azure CLI.
@pytest.mark.parametrize("path", [
    pytest.param("//elsewhere.example.invalid/x", id="protocol-relative"),
    pytest.param("/x?next=https://elsewhere.example.invalid/x", id="absolute-url-inside"),
    pytest.param("/x{subscriptionId}", id="placeholder"),
    pytest.param("x", id="no-slash"),
    pytest.param("/" + "x" * (8 * 1024 - len(ORIGIN)), id="url-over-the-input-limit"),
])
def test_a_request_path_that_could_reach_elsewhere_is_refused(path):
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli._request(ORIGIN, path)
    assert error.value.code == "INVALID_OBSERVATION"


@pytest.mark.parametrize(("endpoint", "url"), [
    pytest.param("https://management.azure.com/", b"https://management.azure.com/x?a=1", id="trailing-slash"),
    pytest.param("https://management.azure.com", b"https://management.azure.com/x?a=1", id="no-trailing-slash"),
    pytest.param("https://MANAGEMENT.azure.com:443/", b"https://MANAGEMENT.azure.com:443/x?a=1", id="as-spelled"),
    pytest.param("https://[2001:db8:0:0:0:0:0:1]:8443", b"https://[2001:db8:0:0:0:0:0:1]:8443/x?a=1", id="ipv6"),
])
def test_a_request_is_an_absolute_url_on_the_endpoint_as_configured(endpoint, url):
    base = arm_resources_azure_cli._cloud_arm_endpoint(endpoint).base
    assert arm_resources_azure_cli._request(base, "/x?a=1") == url


@pytest.mark.parametrize(("url", "origin"), [
    pytest.param("https://management.azure.com/", ("management.azure.com", 443), id="default-port"),
    pytest.param("https://management.azure.com:8443/", ("management.azure.com", 8443), id="own-port"),
    pytest.param("https://management.azure.com:0/", None, id="port-zero"),
    pytest.param("https://[::1/", None, id="unclosed-bracket"),
])
def test_an_origin_keeps_its_port_and_port_zero_is_none(url, origin):
    if origin is None:
        with pytest.raises(ArmResourceError) as error:
            arm_resources_azure_cli._https_origin(url)
        assert error.value.code == "INVALID_OBSERVATION"
    else:
        assert arm_resources_azure_cli._https_origin(url) == origin


def test_a_repeated_continuation_fails_the_list(azure_cli):
    link = next_link("same")
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page(extension("a"), next_link=link))
    azure_cli.answer("cloud", cloud())
    azure_cli.answer(link_payload(link), page(extension("b"), next_link=next_link("same", path=EXTENSIONS.upper())))
    with pytest.raises(ArmResourceError) as error:
        list_extensions()
    assert error.value.code == "INVALID_OBSERVATION" and error.value.attempts == 3


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        pytest.param((1, b"", b"ERROR: (AuthorizationFailed) denied"), "FORBIDDEN", id="denied"),
        pytest.param((0, b"not json", b""), "INVALID_OBSERVATION", id="not-json"),
        pytest.param([cloud()], "INVALID_ENDPOINT", id="not-an-object"),
        pytest.param({"endpoints": []}, "INVALID_ENDPOINT", id="endpoints-not-an-object"),
        pytest.param({"endpoints": {}}, "INVALID_ENDPOINT", id="no-endpoint"),
        pytest.param(cloud(None), "INVALID_ENDPOINT", id="null-endpoint"),
        pytest.param(cloud("http://management.azure.com"), "INVALID_ENDPOINT", id="http-endpoint"),
        pytest.param(cloud("https://management.azure.com:0/"), "INVALID_ENDPOINT", id="port-zero-endpoint"),
        pytest.param(cloud("https://[management.azure.com/"), "INVALID_ENDPOINT", id="unclosed-bracket-endpoint"),
        pytest.param(cloud("https://user@management.azure.com/"), "INVALID_ENDPOINT", id="user-endpoint"),
        pytest.param(cloud("https://user:secret@management.azure.com/"), "INVALID_ENDPOINT",
                     id="password-endpoint"),
        pytest.param(cloud("https://management.azure.com/#x"), "INVALID_ENDPOINT", id="fragment-endpoint"),
        pytest.param(cloud("https://management.azure.com#"), "INVALID_ENDPOINT", id="empty-fragment-endpoint"),
        pytest.param(cloud("https://management.azure.com/prefix"), "INVALID_ENDPOINT", id="path-endpoint"),
        pytest.param(cloud("https://management.azure.com//"), "INVALID_ENDPOINT", id="double-slash-endpoint"),
        pytest.param(cloud("https://management.azure.com/?a=1"), "INVALID_ENDPOINT", id="query-endpoint"),
        pytest.param(cloud("https://management.azure.com?"), "INVALID_ENDPOINT", id="empty-query-endpoint"),
        # Authorities `urlsplit` accepts but that are no host and port, or that another parser reads otherwise.
        pytest.param(cloud("https://management.azure.com\\.example.org/"), "INVALID_ENDPOINT", id="backslash"),
        pytest.param(cloud("https://management..azure.com/"), "INVALID_ENDPOINT", id="empty-label"),
        pytest.param(cloud("https://-management.azure.com/"), "INVALID_ENDPOINT", id="leading-hyphen"),
        pytest.param(cloud("https://management_arm.azure.com/"), "INVALID_ENDPOINT", id="underscore"),
        pytest.param(cloud("https://management.azure.com./"), "INVALID_ENDPOINT", id="trailing-dot"),
        pytest.param(cloud("https://" + "a" * 64 + ".azure.com/"), "INVALID_ENDPOINT", id="long-label"),
        pytest.param(cloud("https://0x7f.1/"), "INVALID_ENDPOINT", id="hex-ipv4"),
        pytest.param(cloud("https://10.1.1/"), "INVALID_ENDPOINT", id="short-ipv4"),
        pytest.param(cloud("https://256.1.1.1/"), "INVALID_ENDPOINT", id="ipv4-out-of-range"),
        pytest.param(cloud("https://[1.2.3.4]/"), "INVALID_ENDPOINT", id="ipv4-in-brackets"),
        pytest.param(cloud("https://[::1]x/"), "INVALID_ENDPOINT", id="after-the-bracket"),
        pytest.param(cloud("https://management.azure.com:/"), "INVALID_ENDPOINT", id="empty-port"),
        pytest.param(cloud("https://management.azure.com:+443/"), "INVALID_ENDPOINT", id="signed-port"),
        pytest.param(cloud("https://management.azure.com:65536/"), "INVALID_ENDPOINT", id="port-out-of-range"),
        pytest.param(cloud("https:management.azure.com"), "INVALID_ENDPOINT", id="no-authority"),
    ],
)
def test_a_failed_cloud_lookup_fails_the_list_before_any_request_and_is_not_kept(azure_cli, answer, code):
    reader = arm_resources_azure_cli.AzureCliArmReader()
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page())
    azure_cli.answer("cloud", answer, cloud())
    with pytest.raises(ArmResourceError) as error:
        list_extensions(reader)
    assert error.value.code == code and error.value.attempts == 0
    assert azure_cli.keys() == ["cloud"]
    assert list_extensions(reader).pages == 1
    assert azure_cli.keys() == ["cloud", "cloud", CLUSTER_PAYLOAD, FIRST_PAGE]


@pytest.mark.parametrize(("endpoint", "origin"), [
    pytest.param("https://management.azure.com", ("management.azure.com", 443), id="no-slash"),
    pytest.param("https://management.azure.com/", ("management.azure.com", 443), id="slash"),
    pytest.param("https://MANAGEMENT.azure.com:8443/", ("management.azure.com", 8443), id="own-port"),
    pytest.param("https://management.usgovcloudapi.net/", ("management.usgovcloudapi.net", 443), id="sovereign"),
    pytest.param("https://management.local.azurestack.external:443/",
                 ("management.local.azurestack.external", 443), id="azure-stack"),
    pytest.param("https://xn--bcher-kva.example/", ("xn--bcher-kva.example", 443), id="punycode"),
    pytest.param("https://arm-1.example/", ("arm-1.example", 443), id="inner-hyphen"),
    pytest.param("https://10.0.0.1:8443/", ("10.0.0.1", 8443), id="ipv4"),
    pytest.param("https://[2001:DB8::1]/", ("2001:db8::1", 443), id="ipv6"),
    pytest.param("https://[2001:db8:0:0:0:0:0:1]/", ("2001:db8::1", 443), id="ipv6-long-form"),
    pytest.param("https://[::1]:65535/", ("::1", 65535), id="ipv6-highest-port"),
])
def test_a_cloud_endpoint_of_an_https_host_gives_its_origin(endpoint, origin):
    assert arm_resources_azure_cli._cloud_arm_origin(endpoint) == origin


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        pytest.param(cluster(type="Microsoft.HybridCompute/machines"), "INVALID_OBSERVATION", id="other-type"),
        pytest.param(cluster(id=RESOURCE_ID.replace("cluster-1", "cluster-2")), "INVALID_OBSERVATION",
                     id="other-cluster"),
        pytest.param(cluster(id=RESOURCE_ID.replace("group-1", "group-2")), "INVALID_OBSERVATION", id="other-group"),
        pytest.param(cluster(id=RESOURCE_ID + "/extra/segment"), "INVALID_OBSERVATION", id="extra-segments"),
        pytest.param(
            cluster(id=RESOURCE_ID.replace("Microsoft.Kubernetes/connectedClusters", "Microsoft.Other/things")),
            "INVALID_OBSERVATION", id="id-of-other-type",
        ),
        pytest.param(cluster(name="cluster-2"), "INVALID_OBSERVATION", id="other-name"),
        pytest.param(cluster(id=None), "INVALID_OBSERVATION", id="no-id"),
        pytest.param([cluster()], "INVALID_OBSERVATION", id="not-an-object"),
        pytest.param((0, b"", b""), "INVALID_OBSERVATION", id="empty"),
        pytest.param((0, b"<html>", b""), "INVALID_OBSERVATION", id="not-json"),
        pytest.param((1, b"", b"ERROR: (ResourceNotFound) not found"), "NOT_FOUND", id="absent"),
    ],
)
def test_the_cluster_read_must_return_the_requested_cluster(azure_cli, answer, code):
    azure_cli.answer(CLUSTER_PAYLOAD, answer)
    with pytest.raises(ArmResourceError) as error:
        list_extensions()
    assert error.value.code == code and error.value.attempts == 1
    assert azure_cli.keys() == ["cloud", CLUSTER_PAYLOAD]
    assert_safe(error, RESOURCE_ID)


def test_success_depends_on_the_exit_code_and_stdout_never_on_stderr(azure_cli):
    noise = b"WARNING: something about ERROR: (AuthorizationFailed) and status code: 429"
    azure_cli.answer(CLUSTER_PAYLOAD, (0, json.dumps(cluster()).encode(), noise))
    azure_cli.answer(FIRST_PAGE, (0, json.dumps(page(extension("a"))).encode(), noise))
    assert [item["name"] for item in list_extensions().items] == ["a"]


def test_a_verified_parent_skips_the_cluster_read_but_not_the_page_bound(azure_cli):
    verified = ArmResourceObservation(RESOURCE_ID.upper(), TYPE.lower(), "eastus", "CLUSTER-1", {})
    links = [next_link(f"t{index}") for index in range(5)]
    azure_cli.answer(FIRST_PAGE, page(extension("a"), next_link=links[0])).answer("cloud", cloud())
    for index in range(4):
        azure_cli.answer(link_payload(links[index]), page(extension(f"p{index}"), next_link=links[index + 1]))
    with pytest.raises(ArmResourceError) as error:
        list_extensions(verified_parent=verified)
    assert error.value.code == "READ_INCOMPLETE"
    # Four pages, as when the parent's own call runs.
    assert [key for key in azure_cli.keys() if key != "cloud"] == [FIRST_PAGE, *map(link_payload, links[:3])]

    azure_cli.calls.clear()
    azure_cli.answer(FIRST_PAGE, page(extension("a")))
    result = list_extensions(verified_parent=verified)
    # A verified parent still leaves the cloud's endpoint to check.
    assert azure_cli.keys() == ["cloud", FIRST_PAGE] and result.parent_id == RESOURCE_ID.upper() and result.calls == 1


@pytest.mark.parametrize("verified", [
    pytest.param(ArmResourceObservation(RESOURCE_ID.replace("cluster-1", "cluster-2"), TYPE, "eastus", "cluster-2", {}),
                 id="other-cluster"),
    pytest.param(ArmResourceObservation(
        RESOURCE_ID.replace("Microsoft.Kubernetes/connectedClusters", "Microsoft.HybridCompute/machines"),
        "Microsoft.HybridCompute/machines", "eastus", "cluster-1", {}), id="other-type"),
    pytest.param(ArmResourceObservation(RESOURCE_ID, "Microsoft.HybridCompute/machines", "eastus", "cluster-1", {}),
                 id="same-id-other-type"),
    pytest.param(ArmResourceObservation(None, TYPE, "eastus", "cluster-1", {}), id="id-not-text"),
    pytest.param(ArmResourceObservation(RESOURCE_ID, None, "eastus", "cluster-1", {}), id="type-not-text"),
])
def test_a_verified_parent_of_another_resource_does_not_replace_the_cluster_read(azure_cli, verified):
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page())
    assert list_extensions(verified_parent=verified).parent_id == RESOURCE_ID
    assert azure_cli.keys() == ["cloud", CLUSTER_PAYLOAD, FIRST_PAGE]


def _child(**changes):
    return extension("a", **changes)


@pytest.mark.parametrize(
    "document",
    [
        pytest.param({"nextLink": None}, id="no-value"),
        pytest.param({"value": {"a": 1}}, id="value-not-a-list"),
        pytest.param(page(next_link=7), id="next-link-not-a-string"),
        pytest.param([extension("a")], id="not-an-object"),
        pytest.param(page("a"), id="child-not-an-object"),
        pytest.param(page(_child(id=f"{RESOURCE_ID.replace('cluster-1', 'cluster-2')}/providers/{EXTENSION_TYPE}/a")),
                     id="child-of-another-cluster"),
        pytest.param(page(_child(id=f"{EXTENSIONS}/a/nested/b")), id="child-id-deeper"),
        pytest.param(page(_child(type="Microsoft.KubernetesConfiguration/fluxConfigurations")), id="other-type"),
        pytest.param(page(_child(name="b")), id="name-not-its-id"),
        pytest.param(page(_child(name="a/b", id=f"{EXTENSIONS}/a/b")), id="name-with-a-slash"),
        pytest.param(page(_child(id=f"{EXTENSIONS}/\u212aelvin", name="kelvin")), id="unicode-case-fold"),
        pytest.param(page(_child(properties={})), id="no-extension-type"),
        pytest.param(page(_child(properties={"extensionType": "  "})), id="blank-extension-type"),
        pytest.param(page(_child(properties={"extensionType": 7})), id="extension-type-not-a-string"),
        pytest.param(page(_child(properties={"extensionType": "x", "version": 1})), id="version-not-a-string"),
        pytest.param(page(_child(properties=None)), id="no-properties"),
        pytest.param(page(extension("a"), extension("A")), id="duplicate-in-other-case"),
    ],
)
def test_a_malformed_page_or_child_fails_the_list(azure_cli, document):
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, document)
    with pytest.raises(ArmResourceError) as error:
        list_extensions()
    assert error.value.code == "INVALID_OBSERVATION"
    assert_safe(error, RESOURCE_ID, ISSUER)


def test_a_child_listed_on_two_pages_fails_the_list(azure_cli):
    link = next_link("t")
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page(extension("a"), next_link=link))
    azure_cli.answer("cloud", cloud()).answer(link_payload(link), page(extension("A")))
    with pytest.raises(ArmResourceError) as error:
        list_extensions()
    assert error.value.code == "INVALID_OBSERVATION"


@pytest.mark.parametrize(("count", "code"), [(64, None), (65, "READ_INCOMPLETE")])
def test_a_list_holds_at_most_64_children_across_pages(azure_cli, count, code):
    link = next_link("t")
    azure_cli.answer(CLUSTER_PAYLOAD, cluster())
    azure_cli.answer(FIRST_PAGE, page(*(extension(f"a{index}") for index in range(40)), next_link=link))
    azure_cli.answer("cloud", cloud())
    azure_cli.answer(link_payload(link), page(*(extension(f"b{index}") for index in range(count - 40))))
    if code is None:
        assert len(list_extensions().items) == 64
    else:
        with pytest.raises(ArmResourceError) as error:
            list_extensions()
        assert error.value.code == code


@pytest.mark.parametrize("end", [None, ""], ids=["null-end", "empty-end"])
@pytest.mark.parametrize(("pages", "code"), [(4, None), (5, "READ_INCOMPLETE")])
def test_a_list_makes_at_most_five_calls(azure_cli, pages, code, end):
    links = [next_link(f"t{index}") for index in range(pages)]
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer("cloud", cloud())
    azure_cli.answer(FIRST_PAGE, page(extension("p0"), next_link=links[1] if pages > 1 else end))
    for index in range(1, pages):
        azure_cli.answer(
            link_payload(links[index]),
            page(extension(f"p{index}"), next_link=links[index + 1] if index + 1 < pages else end),
        )
    if code is None:
        result = list_extensions()
        assert (result.calls, result.pages, len(result.items)) == (5, 4, 4)
    else:
        with pytest.raises(ArmResourceError) as error:
            list_extensions()
        assert error.value.code == code and error.value.attempts == 5
    assert len([key for key in azure_cli.keys() if key != "cloud"]) == 5


def test_each_call_reads_at_most_the_output_the_list_has_left(azure_cli):
    link = next_link("t")
    first, lookup = page(extension("a"), next_link=link), cloud()
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, first).answer("cloud", lookup)
    azure_cli.answer(link_payload(link), ArmResourceError("READ_INCOMPLETE"))
    with pytest.raises(ArmResourceError) as error:
        list_extensions()
    assert error.value.code == "READ_INCOMPLETE"
    budget = 2 * 1024 * 1024
    spent = [len(json.dumps(document).encode()) for document in (lookup, cluster(), first)]
    assert [call.stdout_limit for call in azure_cli.calls] == [
        budget, budget - spent[0], budget - spent[0] - spent[1], budget - sum(spent),
    ]


def test_a_list_that_spent_its_output_bytes_starts_no_further_call(azure_cli):
    link = next_link("t")
    first, lookup = page(extension("a"), next_link=link), cloud()
    spent = sum(len(json.dumps(document).encode()) for document in (cluster(), first, lookup))
    budget = replace(arm_resources.ARC_CLUSTER_EXTENSIONS.budget, output_bytes=spent)
    request = arm_resources.ListRequest(
        replace(arm_resources.ARC_CLUSTER_EXTENSIONS, budget=budget), cluster_request().parent,
    )
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, first).answer("cloud", lookup)
    with pytest.raises(ArmResourceError) as error:
        list_extensions(request=request)
    assert error.value.code == "READ_INCOMPLETE" and error.value.attempts == 2
    assert azure_cli.keys() == ["cloud", CLUSTER_PAYLOAD, FIRST_PAGE]


def test_deadlines_cap_each_call_and_start_none_with_under_a_second_left(azure_cli):
    links = [next_link(f"t{index}") for index in range(3)]
    azure_cli.elapsed = 50.0
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page(next_link=links[0]))
    azure_cli.answer("cloud", cloud()).answer(link_payload(links[0]), page(next_link=links[1]))
    with pytest.raises(ArmResourceError) as error:
        list_extensions()
    assert error.value.code == "TIMEOUT" and error.value.attempts == 2
    # 120 seconds from the start: 60 for the lookup, 60, then 20 for the first page, and nothing with 0 left.
    assert azure_cli.keys() == ["cloud", CLUSTER_PAYLOAD, FIRST_PAGE]
    assert [(call.at - 1000.0, call.timeout) for call in azure_cli.calls] == [
        (0.0, 60.0), (50.0, 60.0), (100.0, 20.0),
    ]


def test_a_caller_deadline_before_the_list_bound_wins(azure_cli):
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page())
    azure_cli.elapsed = 9.2
    with pytest.raises(ArmResourceError) as error:
        list_extensions(deadline=1010.0)
    assert error.value.code == "TIMEOUT"
    assert [(call.at - 1000.0, call.timeout) for call in azure_cli.calls] == [(0.0, 10.0)]
    with pytest.raises(ArmResourceError) as error:
        list_extensions(deadline=1000.9 + 9.2)
    assert error.value.code == "TIMEOUT" and len(azure_cli.calls) == 1


@pytest.mark.parametrize(
    "deadline", [math.nan, math.inf, -math.inf, 10**400, True, "1010"],
    ids=["nan", "inf", "minus-inf", "too-large", "bool", "text"],
)
def test_a_deadline_that_is_not_a_time_starts_no_call(azure_cli, deadline):
    with pytest.raises(ValueError) as error:
        list_extensions(deadline=deadline)
    # A caller's error, not a read's, which would be an ArmResourceError.
    assert type(error.value) is ValueError and azure_cli.calls == []


def test_a_deadline_past_the_list_bound_leaves_the_list_bound(azure_cli):
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page())
    assert list_extensions(deadline=10**18).pages == 1
    assert [call.timeout for call in azure_cli.calls] == [60, 60, 60]


def test_a_stop_request_starts_no_further_call(azure_cli):
    stop = threading.Event()
    stop.set()
    with pytest.raises(ArmResourceError) as error:
        list_extensions(stop_requested=stop)
    assert error.value.code == "CANCELLED" and azure_cli.calls == []

    stop.clear()

    def first_page_then_stop():
        stop.set()
        return page(next_link=next_link("t"))

    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, first_page_then_stop)
    with pytest.raises(ArmResourceError) as error:
        list_extensions(stop_requested=stop)
    assert error.value.code == "CANCELLED" and error.value.attempts == 2
    assert azure_cli.keys() == ["cloud", CLUSTER_PAYLOAD, FIRST_PAGE]


def test_an_interrupt_during_a_call_cancels_the_list(azure_cli):
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, KeyboardInterrupt())
    with pytest.raises(ArmResourceError) as error:
        list_extensions()
    assert error.value.code == "CANCELLED" and error.value.attempts == 2


@pytest.mark.parametrize(("value", "refused"), [
    ("1", True), ("0", True), ("false", True), (" ", True), ("", False), (None, False),
])
def test_a_list_refuses_before_any_call_while_tls_verification_is_off(azure_cli, value, refused):
    if value is not None:
        azure_cli.environment["AZURE_CLI_DISABLE_CONNECTION_VERIFICATION"] = value
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page())
    if refused:
        with pytest.raises(ArmResourceError) as error:
            list_extensions()
        assert error.value.code == "TLS_VERIFICATION_DISABLED" and error.value.attempts == 0
        assert "REQUESTS_CA_BUNDLE" in str(error.value)
        assert azure_cli.calls == []
    else:
        assert list_extensions().pages == 1


@pytest.mark.parametrize(("platform", "refused"), [("nt", True), ("posix", False)])
def test_tls_variable_names_ignore_case_only_on_windows(azure_cli, monkeypatch, platform, refused):
    monkeypatch.setattr(arm_resources_azure_cli, "os", SimpleNamespace(**{**vars(os), "name": platform}))
    azure_cli.environment["azure_cli_disable_connection_verification"] = "1"
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page())
    if refused:
        with pytest.raises(ArmResourceError) as error:
            list_extensions()
        assert error.value.code == "TLS_VERIFICATION_DISABLED"
    else:
        assert list_extensions().pages == 1


def test_a_bound_azure_cli_runs_without_a_path_lookup(azure_cli, monkeypatch, tmp_path):
    bound = str(tmp_path / "bound" / "az")
    monkeypatch.setattr(
        arm_resources_azure_cli, "resolve_tool_from_path", lambda name: pytest.fail("PATH was searched"),
    )
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page())
    list_extensions(arm_resources_azure_cli.AzureCliArmReader(az_path=bound))
    assert {call.argv[0] for call in azure_cli.calls} == {bound}
    with pytest.raises(ArmResourceError) as error:
        list_extensions(arm_resources_azure_cli.AzureCliArmReader(az_path="az"))
    assert error.value.code == "TOOL_MISSING" and len(azure_cli.calls) == 3


def test_a_list_definition_beside_the_step_lists_reuses_the_engine(azure_cli):
    """A child collection of the parent's own provider, as capture would list one."""
    instance_type = "Microsoft.IoTOperations/instances"
    instance = RESOURCE_ID.replace("Microsoft.Kubernetes/connectedClusters/cluster-1", f"{instance_type}/instance-1")
    endpoints = f"{instance}/dataflowEndpoints"
    definition = arm_resources.ListDefinition(
        parent_type=instance_type,
        parent_api_version="2026-07-01",
        collection_path="dataflowEndpoints",
        child_type=f"{instance_type}/dataflowEndpoints",
        child_api_version="2026-07-01",
        project=lambda child: {"name": child["name"]},
        budget=arm_resources.ListBudget(calls=3, children=200, output_bytes=8 * 1024 * 1024, seconds=300, call_seconds=60),
        continuation="$skipToken",
    )
    request = arm_resources.ListRequest(
        definition, parse_arm_resource_id(instance, expected_type=instance_type, api_version="2026-07-01"),
    )
    link = f"{ORIGIN}{endpoints}?api-version=2026-07-01&$skipToken=x"

    def endpoint(name):
        return {"id": f"{endpoints}/{name}", "name": name, "type": f"{instance_type}/dataflowEndpoints", "properties": {}}

    azure_cli.answer(f"{ORIGIN}{instance}?api-version=2026-07-01".encode(), {"id": instance, "type": instance_type, "name": "instance-1"})
    azure_cli.answer(f"{ORIGIN}{endpoints}?api-version=2026-07-01".encode(), page(endpoint("default"), next_link=link))
    azure_cli.answer("cloud", cloud()).answer(link_payload(link), page(endpoint("mqtt")))
    result = list_extensions(request=request)
    assert [dict(item) for item in result.items] == [{"name": "default"}, {"name": "mqtt"}]


@pytest.mark.parametrize(("call_seconds", "refused"), [(60.0, False), (60.5, True), (90, True)])
def test_a_list_refuses_a_per_call_bound_its_reader_cannot_give(azure_cli, call_seconds, refused):
    budget = replace(arm_resources.ARC_CLUSTER_EXTENSIONS.budget, call_seconds=call_seconds)
    definition = replace(arm_resources.ARC_CLUSTER_EXTENSIONS, budget=budget)
    request = arm_resources.ListRequest(definition, cluster_request().parent)
    # Answers for a list that runs, so a refusal is told from a list that never found its answers.
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, page(extension("alpha"), next_link=None))
    if refused:
        with pytest.raises(ValueError, match="one minute"):
            list_extensions(request=request)
        assert azure_cli.calls == []
        return
    list_extensions(request=request)
    assert [call.timeout for call in azure_cli.calls] == [60.0, 60.0, 60.0]


@pytest.mark.parametrize(("request_id", "api", "code"), [
    (RESOURCE_ID.replace("Microsoft.Kubernetes/connectedClusters", "Microsoft.HybridCompute/machines"), CLUSTER_API,
     "TYPE_MISMATCH"),
    (RESOURCE_ID, "2024-01-01", "INVALID_API_VERSION"),
])
def test_a_request_must_name_the_definitions_parent(request_id, api, code):
    resource_type = request_id.split("/providers/")[1].rsplit("/", 1)[0]
    with pytest.raises(ArmResourceError) as error:
        arm_resources.ListRequest(
            arm_resources.ARC_CLUSTER_EXTENSIONS,
            parse_arm_resource_id(request_id, expected_type=resource_type, api_version=api),
        )
    assert error.value.code == code


@pytest.mark.parametrize("changes", [
    {"collection_path": "/providers/x"}, {"collection_path": "../x"}, {"collection_path": "x?y=1"},
    {"child_type": "extensions"}, {"parent_type": "Microsoft.Kubernetes/connectedClusters/x"},
    {"child_api_version": "latest"}, {"continuation": "skip&token"},
    {"budget": SimpleNamespace(calls=5)},
])
def test_a_list_definition_is_closed(changes):
    with pytest.raises((ValueError, ArmResourceError)):
        replace(arm_resources.ARC_CLUSTER_EXTENSIONS, **changes)
    with pytest.raises(ValueError):
        arm_resources.ListBudget(calls=1, children=64, output_bytes=1, seconds=1, call_seconds=1)


@pytest.mark.parametrize("bound", ["seconds", "call_seconds"])
@pytest.mark.parametrize(
    "value", [True, math.inf, math.nan, 10**400, 0, "60"], ids=["bool", "inf", "nan", "too-large", "zero", "text"],
)
def test_a_list_budget_needs_a_finite_positive_number_of_seconds(bound, value):
    bounds = {"calls": 5, "children": 64, "output_bytes": 1, "seconds": 120, "call_seconds": 60.5}
    arm_resources.ListBudget(**bounds)
    with pytest.raises(ValueError):
        arm_resources.ListBudget(**{**bounds, bound: value})


def test_list_calls_send_each_request_on_stdin_through_the_supervised_runner(controlled_process, monkeypatch):
    _, calls, _, tool = controlled_process
    written = []

    class Stdin:
        def write(self, data):
            written.append(bytes(data))
            return len(data)

        def close(self):
            pass

    answers = [
        FakeProcess(json.dumps(cloud()).encode()), FakeProcess(json.dumps(cluster()).encode()),
        FakeProcess(json.dumps(page(extension("a"))).encode()),
    ]

    def launch(argv, **kwargs):
        calls.append((argv, kwargs))
        process = answers.pop(0)
        process.stdin = Stdin() if kwargs["stdin"] is subprocess.PIPE else None
        return process

    monkeypatch.setattr(arm_resources_azure_cli.subprocess, "Popen", launch)
    result = list_extensions()
    assert [item["name"] for item in result.items] == ["a"]
    assert [argv for argv, _ in calls] == [
        prepare_process_args([str(tool), *CLOUD]), *[prepare_process_args([str(tool), *REST])] * 2,
    ]
    assert [options["stdin"] is subprocess.PIPE for _, options in calls] == [False, True, True]
    assert written == [CLUSTER_PAYLOAD, FIRST_PAGE]


@pytest.mark.parametrize(("stream", "code"), [("stdout", "READ_INCOMPLETE"), ("stderr", "FAILED")])
def test_list_output_past_its_bound_names_the_stream(controlled_process, monkeypatch, stream, code):
    run, _, _, _ = controlled_process
    monkeypatch.setattr(arm_resources_azure_cli, "_MAX_STDERR_BYTES", 16)
    process = run(FakeProcess(**{stream: b"x" * 4 * 1024 * 1024}, running=True))
    process.stdin = io.BytesIO()
    with pytest.raises(ArmResourceError) as error:
        list_extensions(reader_with_cloud_endpoint())
    assert error.value.code == code and process.stopped


def test_filters_match_every_field_ignoring_ascii_case_only():
    items = tuple({"name": name, "extensionType": kind} for name, kind in (
        ("aio", "Microsoft.IoTOperations"), ("kelvin", "\u212aelvin.type"), ("other", "microsoft.other"),
    ))
    assert arm_resources.filter_items(items, None) == items
    assert arm_resources.filter_items(items, {"extensionType": "microsoft.iotoperations"}) == items[:1]
    assert arm_resources.filter_items(items, {"extensionType": "MICROSOFT.IOTOPERATIONS", "name": "AIO"}) == items[:1]
    assert arm_resources.filter_items(items, {"extensionType": "microsoft.iotoperations", "name": "other"}) == ()
    # Only ASCII letters fold: the Kelvin sign is not a K.
    assert arm_resources.filter_items(items, {"extensionType": "kelvin.type"}) == ()
    for invalid in ({}, {"name": 1}):
        with pytest.raises(ValueError):
            arm_resources.filter_items(items, invalid)


# Azure CLI 2.70.0 and 2.94.1 wrote these, byte for byte, for a failed `az rest`
# call against a loopback server answering each status, with an ARM error body
# unless noted.
def rest_form(reason, code=None, body=None):
    text = body if body is not None else json.dumps({"error": {"code": code, "message": "Synthetic message."}})
    return f"ERROR: {reason}({text})\n".encode() if text else f"ERROR: {reason}\n".encode()


REST_FORMS = [
    pytest.param(rest_form("Bad Request", "InvalidParameter"), "FAILED", id="400"),
    pytest.param(rest_form("Unauthorized", "AuthenticationFailed"), "FAILED", id="401"),
    pytest.param(
        rest_form("Unauthorized", "InvalidAuthenticationToken")
        + b"Interactive authentication is needed. Please run:\naz logout\naz login\n",
        "NOT_LOGGED_IN", id="401-with-challenge",
    ),
    pytest.param(rest_form("Forbidden", "AuthorizationFailed"), "FORBIDDEN", id="403"),
    pytest.param(rest_form("Not Found", "ResourceNotFound"), "NOT_FOUND", id="404"),
    pytest.param(rest_form("Not Found", "ResourceGroupNotFound"), "NOT_FOUND", id="404-group"),
    pytest.param(rest_form("Conflict", "Conflict"), "FAILED", id="409"),
    pytest.param(rest_form("Too Many Requests", "TooManyRequests"), "THROTTLED", id="429"),
    pytest.param(rest_form("Too Many Requests", "SubscriptionRequestsThrottled"), "THROTTLED", id="429-subscription"),
    # AKS's resource provider answers a throttled request with the code `Throttled`.
    pytest.param(rest_form("Too Many Requests", "Throttled"), "THROTTLED", id="429-throttled"),
    pytest.param(rest_form("", "Throttled"), "THROTTLED", id="429-throttled-without-reason"),
    pytest.param(rest_form("Internal Server Error", "InternalServerError"), "SERVER_ERROR", id="500"),
    pytest.param(
        rest_form("Internal Server Error", body=json.dumps(
            {"error": {"code": "InternalServerError", "message": "The resource was not found in a cache."}},
        )),
        "SERVER_ERROR", id="500-saying-not-found",
    ),
    pytest.param(rest_form("Bad Gateway", "BadGateway"), "SERVER_ERROR", id="502"),
    pytest.param(rest_form("Service Unavailable", "ServiceUnavailable"), "SERVER_ERROR", id="503"),
    pytest.param(rest_form("Gateway Timeout", "GatewayTimeout"), "SERVER_ERROR", id="504"),
    pytest.param(rest_form("Internal Server Error", body="<html>Synthetic failure.</html>"), "SERVER_ERROR",
                 id="500-not-json"),
    pytest.param(rest_form("", "ServiceUnavailable"), "SERVER_ERROR", id="503-without-reason"),
    pytest.param(rest_form("Bad Gateway", body=""), "SERVER_ERROR", id="502-without-body"),
    pytest.param(
        b"ERROR: The command failed with an unexpected error. Here is the traceback:\n"
        b"ERROR: HTTPConnectionPool(host='127.0.0.1', port=<port>): Max retries exceeded with url: /x "
        b"(Caused by NewConnectionError(\"Failed to establish a new connection\"))\nTraceback (most recent call last):\n",
        "FAILED", id="connection-refused",
    ),
    pytest.param(
        b"ERROR: HTTPSConnectionPool(host='127.0.0.1', port=<port>): Max retries exceeded with url: /x "
        b"(Caused by SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify "
        b"failed: self-signed certificate (_ssl.c:1085)')))\nCertificate verification failed. This typically "
        b"happens when using Azure CLI behind a proxy that intercepts traffic with a self-signed certificate.\n",
        "FAILED", id="untrusted-certificate",
    ),
]


# What both versions wrote for `az resource show`, through the handler that reports an Azure SDK error.
def sdk_form(code, message="Synthetic message."):
    return f"ERROR: ({code}) {message}\nCode: {code}\nMessage: {message}\n".encode()


# azure-core refuses to send a token to an `http` endpoint before any request.
BEARER_REFUSAL = "Bearer token authentication is not permitted for non-TLS protected (non-https) URLs."


SDK_FORMS = [
    pytest.param(sdk_form("AuthorizationFailed"), "FORBIDDEN", id="403"),
    pytest.param(sdk_form("ResourceNotFound"), "NOT_FOUND", id="404"),
    pytest.param(sdk_form("ResourceGroupNotFound"), "NOT_FOUND", id="404-group"),
    pytest.param(sdk_form("TooManyRequests"), "THROTTLED", id="429"),
    pytest.param(sdk_form("SubscriptionRequestsThrottled"), "THROTTLED", id="429-subscription"),
    pytest.param(sdk_form("Throttled"), "THROTTLED", id="429-throttled"),
    pytest.param(b"ERROR: Operation returned an invalid status 'Too Many Requests'\n", "THROTTLED",
                 id="429-not-json"),
    pytest.param(sdk_form("InternalServerError"), "SERVER_ERROR", id="500"),
    pytest.param(sdk_form("InternalServerError", "The resource was not found in a cache."), "SERVER_ERROR",
                 id="500-saying-not-found"),
    pytest.param(sdk_form("BadGateway"), "SERVER_ERROR", id="502"),
    pytest.param(sdk_form("ServiceUnavailable"), "SERVER_ERROR", id="503"),
    pytest.param(sdk_form("GatewayTimeout"), "SERVER_ERROR", id="504"),
    pytest.param(b"ERROR: Operation returned an invalid status 'Internal Server Error'\n", "SERVER_ERROR",
                 id="500-not-json"),
    pytest.param(f"ERROR: {BEARER_REFUSAL}\n".encode(), "INVALID_ENDPOINT", id="http-endpoint"),
]


@pytest.mark.parametrize(("stderr", "code"), [*REST_FORMS, *SDK_FORMS])
def test_each_recorded_azure_cli_failure_has_one_category(stderr, code):
    assert azure_cli_errors.classify(stderr) == code


# Azure CLI's refusal to send a token over plain HTTP counts only as the whole of its first error line.
# Quoted anywhere else, in a provider's message, a body or a later line, it names no endpoint.
@pytest.mark.parametrize(("stderr", "code"), [
    pytest.param(f"ERROR: {BEARER_REFUSAL}\r\n".encode(), "INVALID_ENDPOINT", id="crlf"),
    pytest.param(f"ERROR: {BEARER_REFUSAL}".encode(), "INVALID_ENDPOINT", id="no-line-end"),
    pytest.param(f"ERROR: {BEARER_REFUSAL}\nTo learn more, run az cloud show.\n".encode(), "INVALID_ENDPOINT",
                 id="advice-after"),
    pytest.param(sdk_form("ProviderSpecificFailure", BEARER_REFUSAL), "FAILED", id="unmapped-sdk-code"),
    pytest.param(sdk_form("AuthorizationFailed", BEARER_REFUSAL), "FORBIDDEN", id="mapped-sdk-code"),
    pytest.param(f"ERROR: {BEARER_REFUSAL} Retry later.\n".encode(), "FAILED", id="more-on-the-line"),
    pytest.param(f"ERROR: The command failed.\n{BEARER_REFUSAL}\n".encode(), "FAILED", id="later-line"),
    pytest.param(f"ERROR: The command failed.\nERROR: {BEARER_REFUSAL}\n".encode(), "FAILED",
                 id="later-error-line"),
    pytest.param(f"{BEARER_REFUSAL}\n".encode(), "FAILED", id="no-error-line"),
    pytest.param(rest_form("Bad Request", body=json.dumps({"error": {"code": "X", "message": BEARER_REFUSAL}})),
                 "FAILED", id="json-body"),
    pytest.param(rest_form("Bad Request", body=BEARER_REFUSAL), "FAILED", id="text-body"),
    pytest.param(rest_form("", body=json.dumps({"error": {"code": "X", "message": BEARER_REFUSAL}})), "FAILED",
                 id="json-body-without-a-reason"),
])
def test_the_http_refusal_counts_only_as_azure_clis_own_first_error_line(stderr, code):
    assert azure_cli_errors.classify(stderr) == code


# The first `ERROR: ` line decides. A body is the server's text, so a line in it that looks like
# another form decides nothing. Without an `ERROR: ` line, either Azure SDK form still decides.
@pytest.mark.parametrize(("stderr", "code"), [
    pytest.param(rest_form("Internal Server Error", body="<html>\n(ResourceNotFound) Synthetic.</html>"),
                 "SERVER_ERROR", id="code-line-in-a-body"),
    pytest.param(rest_form("Internal Server Error", body="ResourceNotFound) Synthetic."), "SERVER_ERROR",
                 id="body-that-reads-as-a-code"),
    pytest.param(rest_form("Conflict", body="<html>\n(TooManyRequests) Synthetic.</html>"), "FAILED",
                 id="code-line-in-a-body-of-another-status"),
    pytest.param(rest_form("Conflict", body="<html>\nOperation returned an invalid status 'Service Unavailable'"),
                 "FAILED", id="status-line-in-a-body-of-another-status"),
    pytest.param(rest_form("Not Found", body=' {"error": {"code": "SubscriptionNotFound"}}'), "SUBSCRIPTION_MISSING",
                 id="body-after-a-space"),
    pytest.param(rest_form("", body='\r\n\t{"error": {"code": "ServiceUnavailable"}}'), "SERVER_ERROR",
                 id="body-after-white-space-without-a-reason"),
    pytest.param(b"(TooManyRequests) Synthetic.\n", "THROTTLED", id="code-without-an-error-line"),
    pytest.param(b"Operation returned an invalid status 'Bad Gateway'\n", "SERVER_ERROR",
                 id="status-without-an-error-line"),
])
def test_the_first_error_line_names_the_failure_and_not_the_text_after_it(stderr, code):
    assert azure_cli_errors.classify(stderr) == code


def json_body(code, message):
    return json.dumps({"error": {"code": code, "message": message}})


# Azure CLI's own messages name a local failure, but an `az rest` body is the server's text however it reads.
@pytest.mark.parametrize(("stderr", "code"), [
    pytest.param(rest_form("Conflict", body="<html>\n(ResourceNotFound) Synthetic.</html>"), "FAILED",
                 id="not-found-code-in-a-body"),
    pytest.param(rest_form("Unauthorized", body="<html>\n(AuthorizationFailed) Synthetic.</html>"), "FAILED",
                 id="401-with-a-forbidden-code-in-its-body"),
    pytest.param(rest_form("Unauthorized", body=json_body("InvalidAuthenticationToken", "Run az login.")), "FAILED",
                 id="401-whose-body-mentions-az-login"),
    pytest.param(rest_form("Unauthorized", body="Please run 'az login' to setup account."), "FAILED",
                 id="401-whose-text-body-mentions-az-login"),
    pytest.param(rest_form("Conflict", body=json_body("Conflict", "Subscription 'x' not found.")), "FAILED",
                 id="subscription-message-in-a-body"),
    pytest.param(rest_form("", body=json_body("Conflict", "Please run 'az login'.")), "FAILED",
                 id="az-login-in-a-body-without-a-reason"),
    pytest.param(
        rest_form("Unauthorized", body=json_body("InvalidAuthenticationToken", "Synthetic message."))
        + b"Interactive authentication is needed. Please run:\naz logout\naz login\n",
        "NOT_LOGGED_IN", id="advice-after-a-json-body",
    ),
    pytest.param(b"ERROR: Please run 'az login' to setup account.\n", "NOT_LOGGED_IN", id="advice-without-a-body"),
    pytest.param(sdk_form("LinkedAuthorizationFailed", "The client does not have authorization to perform action."),
                 "FORBIDDEN", id="sdk-message-keeps-its-text"),
    pytest.param(rest_form("", body="<html>\n(ResourceNotFound) Synthetic.</html>"), "FAILED",
                 id="not-found-code-in-a-body-without-a-reason"),
    pytest.param(rest_form("", body="<html>\n(AuthorizationFailed) Synthetic.</html>"), "FAILED",
                 id="forbidden-code-in-a-body-without-a-reason"),
    pytest.param(rest_form("", body="Please run 'az login' to setup account."), "FAILED",
                 id="az-login-in-a-text-body-without-a-reason"),
    pytest.param(rest_form("", body="ResourceNotFound)Synthetic."), "FAILED",
                 id="code-then-text-in-a-body-without-a-reason"),
    pytest.param(b"ERROR: Conflict(1) (ResourceNotFound))\n", "FAILED", id="json-number-then-a-parenthesis"),
    pytest.param(b'ERROR: Unauthorized("err") AuthorizationFailed)\n', "FAILED", id="json-text-then-a-parenthesis"),
    pytest.param(
        b'ERROR: Unauthorized({"error": {"code": "InvalidAuthenticationToken"}})\nPlease run az login)\n', "FAILED",
        id="json-object-then-a-line-the-body-closes",
    ),
    pytest.param(
        b'ERROR: Unauthorized({"error": {"code": "InvalidAuthenticationToken"}}) Please run az login\n', "FAILED",
        id="json-object-then-text-on-its-line",
    ),
    pytest.param(
        rest_form("Unauthorized", body='"Synthetic message."') + b"Please run 'az login' to setup account.\n",
        "FAILED", id="text-after-a-json-body-that-is-not-an-object",
    ),
])
def test_only_azure_cli_text_outside_a_body_names_a_local_failure(stderr, code):
    assert azure_cli_errors.classify(stderr) == code


# Azure CLI's own message can hold a parenthesis without being a response body.
@pytest.mark.parametrize(("stderr", "code"), [
    pytest.param(
        b"ERROR: AADSTS50173: The provided grant has expired. TokensValidFrom date (before which tokens are not "
        b"valid) is '2026-01-01'.\nInteractive authentication is needed. Please run:\naz login\n",
        "NOT_LOGGED_IN", id="expired-grant",
    ),
    pytest.param(
        b"ERROR: AADSTS50079: You must enroll in MFA to access '00000000' (Azure Resource Manager).\n"
        b"Interactive authentication is needed. Please run:\naz login\n",
        "NOT_LOGGED_IN", id="sign-in-needs-mfa",
    ),
    pytest.param(b"ERROR: Subscription '00000000-0000-0000-0000-000000000001' not found (check tenant).\n",
                 "SUBSCRIPTION_MISSING", id="subscription-not-found"),
    pytest.param(b"ERROR: Failed to authenticate (token expired). Please run 'az login' to setup account.\n",
                 "NOT_LOGGED_IN", id="token-expired"),
    pytest.param(b"ERROR: Sign in failed (1). Please run 'az login' to setup account.\n",
                 "NOT_LOGGED_IN", id="number-in-parentheses"),
])
def test_azure_cli_s_own_message_with_a_parenthesis_names_its_local_failure(stderr, code):
    assert azure_cli_errors.classify(stderr) == code


# A server can word or space its reason phrase another way. The response keeps its body apart from Azure
# CLI's text all the same: by the phrase's words, or by the JSON object only a response body holds.
@pytest.mark.parametrize(("stderr", "code"), [
    pytest.param(rest_form("Service  Unavailable", "ServiceUnavailable"), "SERVER_ERROR", id="two-spaces"),
    pytest.param(rest_form("Service  Unavailable", body=""), "SERVER_ERROR", id="two-spaces-without-a-body"),
    pytest.param(rest_form("Service\tUnavailable", "ServiceUnavailable"), "SERVER_ERROR", id="tab"),
    pytest.param(rest_form("Error 503", "ServiceUnavailable"), "SERVER_ERROR", id="digits"),
    pytest.param(rest_form("Conflict ", body=json_body("Conflict", "Please run 'az login'.")), "FAILED",
                 id="space-before-the-body"),
    pytest.param(rest_form("Conflict: retry", body=json_body("Conflict", "Subscription 'x' not found.")), "FAILED",
                 id="punctuation"),
    pytest.param(rest_form("Service Unavailable (maintenance)", "ServiceUnavailable"), "SERVER_ERROR",
                 id="parenthesis-in-the-reason"),
    pytest.param(rest_form("Conflict (retry)", body=json_body("Conflict", "Please run 'az login'.")), "FAILED",
                 id="parenthesis-in-the-reason-before-a-body-that-mentions-az-login"),
    pytest.param(rest_form("Conflict(retry)", "ServiceUnavailable"), "SERVER_ERROR",
                 id="parenthesis-without-a-space-in-the-reason"),
    pytest.param(rest_form("(retry)", "ServiceUnavailable"), "SERVER_ERROR", id="reason-that-starts-with-a-parenthesis"),
])
def test_a_response_worded_another_way_keeps_its_body_apart(stderr, code):
    assert azure_cli_errors.classify(stderr) == code


# An Azure SDK client's code can hold dots, underscores and hyphens. Its message is Azure CLI's text.
@pytest.mark.parametrize(("stderr", "code"), [
    pytest.param(sdk_form("Authorization_RequestDenied", "The client does not have authorization to perform action."),
                 "FORBIDDEN", id="underscore"),
    pytest.param(sdk_form("Auth.Denied", "The client does not have authorization to perform action."),
                 "FORBIDDEN", id="dot"),
    pytest.param(sdk_form("Token-Expired", "Please run 'az login' to setup account."), "NOT_LOGGED_IN", id="hyphen"),
    pytest.param(b"ERROR: (Token-Expired)\nPlease run 'az login' to setup account.\n", "NOT_LOGGED_IN",
                 id="code-at-the-line-end"),
])
def test_an_sdk_code_with_punctuation_keeps_its_message(stderr, code):
    assert azure_cli_errors.classify(stderr) == code


# Pieces of the forms Azure CLI writes, and of what a server or a broken pipe can put in them.
_STDERR_PIECES = (
    "ERROR: ", "ERROR: ", "(", ")", "({", "})", "{", "}", "[", "]", '"', "'", ":", ",", " ", "  ", "\t", "\r", "\n",
    "\r\n", '{"error": {"code": "ServiceUnavailable"}}', '{"error": {"code": 1}}', '"error"', '"code"',
    "Service Unavailable", "Conflict", "Unauthorized", "Not Found", "(ResourceNotFound)", "(Auth.Denied)",
    "Code: ", "Message: ", "Operation returned an invalid status '", "Please run 'az login'", "az login",
    "Subscription 'x' not found", "does not have authorization", "status code: 429", "503", "-", ".", "_",
    "\u00e9", "\u0130", "\ufffd", "\x00", "\\", "null", "true", "1e999", "[" * 64,
)


def _adversarial_stderr(rng):
    def pieces(most):
        return "".join(rng.choice(_STDERR_PIECES) for _ in range(rng.randrange(most)))

    shape = rng.random()
    if shape < 0.1:
        return bytes(rng.randrange(256) for _ in range(rng.randrange(1, 200)))
    if shape < 0.6:
        # The `az rest` layout, with anything in its reason, body and the text around them.
        body = rng.choice(('{"error": {"code": "ServiceUnavailable"}}', '{"error": {"code": "TooManyRequests"}}', ""))
        return f"{pieces(3)}ERROR: {pieces(6)}({pieces(2)}{body}{pieces(2)}){pieces(6)}".encode()
    return pieces(40).encode("utf-8")


@pytest.mark.parametrize("stderr", [
    pytest.param(b'ERROR: Conflict\r(x)({"error": {"code": "ServiceUnavailable"}})\n', id="interior-cr"),
    pytest.param(b'ERROR: Conflict\r\n({"error": {"code": "ServiceUnavailable"}})\n', id="crlf-before-the-body"),
    pytest.param(b"ERROR: (" + b"[" * 100000 + b"\n", id="deep-nesting"),
    pytest.param(b"ERROR: (" + b"(" * 5000 + b"{" * 5000 + b"\n", id="many-parentheses"),
    pytest.param(b"\xff\xfe\x00ERROR: \x80(\x81)\n", id="not-utf-8"),
    pytest.param(b"", id="empty"),
])
def test_the_classifier_names_a_category_for_any_stderr(stderr):
    assert azure_cli_errors.classify(stderr) in arm_resources._ERROR_TEXT


def test_the_classifier_names_a_category_for_random_stderr():
    rng = random.Random(20261212)
    for _ in range(3000):
        stderr = _adversarial_stderr(rng)
        try:
            code = azure_cli_errors.classify(stderr)
        except Exception as error:  # noqa: BLE001 - any exception is the failure under test
            pytest.fail(f"classify raised {type(error).__name__} for {stderr!r}")
        assert code in arm_resources._ERROR_TEXT, stderr


@pytest.mark.parametrize("message", [
    process_supervision._unconfirmed("Azure CLI"),
    process_supervision._sigpipe_refusal("Azure CLI"),
    process_supervision._input_failed("Azure CLI"),
], ids=["unconfirmed-stop", "sigpipe-refusal", "input-failed"])
@pytest.mark.parametrize("method", ["read", "list"])
def test_a_failed_read_keeps_the_reason_site_ops_gave_for_its_call(monkeypatch, tmp_path, message, method):
    tool = tmp_path / ("az.cmd" if os.name == "nt" else "az")
    monkeypatch.setattr(arm_resources_azure_cli, "resolve_tool_from_path", lambda _name: str(tool))
    monkeypatch.setattr(arm_resources_azure_cli, "azure_cli_environment", lambda: {"PATH": "unchanged"})

    def refused(*_args, **_kwargs):
        raise process_supervision.ProcessSupervisionError(message)

    monkeypatch.setattr(process_supervision, "run", refused)
    reader = reader_with_cloud_endpoint()
    with pytest.raises(ArmResourceError) as error:
        reader.read(reference()) if method == "read" else list_extensions(reader)
    assert error.value.code == "FAILED"
    assert str(error.value) == f"The ARM resource read failed. {message}"
    # A list counts the parent read it started.
    assert error.value.attempts == (1 if method == "list" else 0)


def test_every_reader_error_has_a_guided_code():
    # Only a list can stop before its last page, and no guided read lists.
    list_only = {"READ_INCOMPLETE"}
    guided = {code for code in diagnostics.REGISTRY if code.startswith("inputs.resource.")}
    unregistered = {
        code for code in arm_resources._ERROR_TEXT
        if f"inputs.resource.{code.lower().replace('_', '-')}" not in guided
    }
    assert unregistered == list_only


@pytest.mark.parametrize(("stderr", "code"), SDK_FORMS)
def test_a_failed_read_reports_its_category(controlled_process, stderr, code):
    run, _, _, _ = controlled_process
    run(FakeProcess(stderr=stderr, returncode=3 if code == "NOT_FOUND" else 1))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == code
    assert_safe(error, "Synthetic message.")


def test_a_read_learns_of_an_http_endpoint_from_its_own_call(controlled_process):
    run, calls, _, _ = controlled_process
    run(FakeProcess(stderr=f"ERROR: {BEARER_REFUSAL}\n".encode(), returncode=1))
    with pytest.raises(ArmResourceError) as error:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
    assert error.value.code == "INVALID_ENDPOINT" and error.value.attempts == 0
    # Azure CLI refused before any request, so the read needs no cloud lookup of its own.
    assert len(calls) == 1 and "resource" in calls[0][0] and "cloud" not in calls[0][0]


@pytest.mark.parametrize(("stderr", "code"), REST_FORMS)
def test_a_failed_list_call_reports_its_category(azure_cli, stderr, code):
    azure_cli.answer(CLUSTER_PAYLOAD, cluster()).answer(FIRST_PAGE, (1, b"", stderr))
    with pytest.raises(ArmResourceError) as error:
        list_extensions()
    assert error.value.code == code and error.value.attempts == 2


@pytest.mark.parametrize(("stderr", "code"), [
    pytest.param(
        b"ERROR: Too Many Requests(" + json.dumps({"error": {"code": "TooManyRequests"}}).encode() + b")\n",
        "THROTTLED", id="429",
    ),
    pytest.param(b"ERROR: Service Unavailable\n", "SERVER_ERROR", id="503"),
])
def test_an_error_written_before_a_list_call_deadline_names_its_cause(controlled_process, monkeypatch, stderr, code):
    run, _, _, _ = controlled_process
    budget = replace(arm_resources.ARC_CLUSTER_EXTENSIONS.budget, call_seconds=0.25)
    request = arm_resources.ListRequest(
        replace(arm_resources.ARC_CLUSTER_EXTENSIONS, budget=budget), cluster_request().parent,
    )
    process = run(FakeProcess(stderr=stderr, running=True))
    process.stdin = io.BytesIO()
    # The error is read before the clock can reach the deadline.
    monkeypatch.setattr(process_supervision, "time", StepClock(lambda: process.stderr.closed))
    with pytest.raises(ArmResourceError) as error:
        list_extensions(reader_with_cloud_endpoint(), request=request)
    assert error.value.code == code and process.stopped


@pytest.mark.parametrize(("value", "refused"), [
    ("1", True), ("0", True), ("false", True), (" ", True), ("", False), (None, False),
])
def test_a_read_refuses_before_any_process_while_tls_verification_is_off(
    controlled_process, monkeypatch, value, refused,
):
    run, calls, _, _ = controlled_process
    monkeypatch.delenv("AZURE_CLI_DISABLE_CONNECTION_VERIFICATION", raising=False)
    environment = {"PATH": "unchanged"}
    if value is not None:
        environment["AZURE_CLI_DISABLE_CONNECTION_VERIFICATION"] = value
    built = []

    def build():
        built.append({**environment, "BUILT": str(len(built))})
        return built[-1]

    monkeypatch.setattr(arm_resources_azure_cli, "azure_cli_environment", build)
    run(FakeProcess(response()))
    if refused:
        with pytest.raises(ArmResourceError) as error:
            arm_resources_azure_cli.AzureCliArmReader().read(reference())
        assert error.value.code == "TLS_VERIFICATION_DISABLED"
        assert calls == []
    else:
        arm_resources_azure_cli.AzureCliArmReader().read(reference())
        # The environment that was checked is the one Azure CLI gets.
        assert len(built) == 1 and calls[0][1]["env"] == built[0]
