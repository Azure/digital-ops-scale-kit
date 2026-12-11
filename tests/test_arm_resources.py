"""Read-only ARM observation contract and controlled Azure CLI adapter tests."""

import ctypes
import io
import json
import os
import subprocess
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from siteops import __version__, arm_resources, arm_resources_azure_cli, process_supervision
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


def test_windows_job_accounting_waits_for_children_after_launcher_exits():
    job = object.__new__(process_supervision.WindowsJob)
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

    class FailingKernel:
        def QueryInformationJobObject(self, _handle, _info_class, _buffer, _size, _returned):
            return False

    job._kernel = FailingKernel()
    job._handle = 1
    with pytest.raises(process_supervision.ProcessSupervisionError):
        job.is_done(FakeProcess())


def test_windows_job_terminates_assigned_tree_before_failure_returns():
    job = object.__new__(process_supervision.WindowsJob)
    process = FakeProcess(running=True)

    class RunningJob:
        def __init__(self):
            self.terminated = False

        def QueryInformationJobObject(self, _handle, info_class, buffer, size, _returned):
            assert info_class == 1
            _set_fake_active_process_count(buffer, size, 0 if self.terminated else 2)
            return True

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
    process = FakeProcess(running=True)

    class UncertainJob:
        queries = 0

        def QueryInformationJobObject(self, _handle, info_class, buffer, size, _returned):
            assert info_class == 1
            self.queries += 1
            if self.queries >= 2:
                process.kill()
            _set_fake_active_process_count(buffer, size, 0 if process.stopped else 1)
            return True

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
    process = FakeProcess(running=True)

    class UnstoppableJob:
        queried = False
        termination_attempted = False

        def QueryInformationJobObject(self, _handle, info_class, buffer, size, _returned):
            assert info_class == 1
            self.queried = True
            _set_fake_active_process_count(buffer, size, 2)
            return True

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
