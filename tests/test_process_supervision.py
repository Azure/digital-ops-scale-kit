"""Every Azure CLI call stops its whole process tree at its deadline, limit or interrupt."""

import contextlib
import ctypes
import errno
import io
import json
import os
import signal
import site
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from siteops import arm_resources_azure_cli, process_supervision
from siteops.arm_resources import ArmResourceError
from siteops.azure_cli_errors import Command
from siteops.compilation import TemplateCompilationSession
from siteops.diagnostics import OTHER_FAILURE, ProviderFailure
from siteops.executor import ENGINE_TIMEOUT_SENTINEL, AzCliExecutor, _run_local_az
from siteops.runtime import RuntimePaths
from tests.process_doubles import PosixLauncher, PosixSystem

# The base interpreter, because a virtual environment's launcher on Windows
# would add a process between the test and the launcher.
PYTHON = getattr(sys, "_base_executable", None) or sys.executable
# Long enough for the child to start on a busy runner before the deadline. The
# deadline counts the launcher's and the child's starts, which took up to 8.9
# seconds while two `pytest -n 8` runs of these tests loaded 16 processors.
TIMEOUT = 10

# Starts a child that beats into a file, then lives for argv[3] seconds. The
# child keeps the launcher's output pipes unless argv[4] is "detached", as the
# Python that `az.cmd` starts keeps the pipes of `cmd.exe`. A detached child
# has begun to beat before the launcher reports, so its end proves something.
LAUNCHER = r"""
import os, subprocess, sys, time
detached = sys.argv[4] == "detached"
streams = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL} if detached else {}
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]], stdin=subprocess.DEVNULL, **streams)
started = time.monotonic() + 30
while detached and not os.path.exists(sys.argv[2]) and time.monotonic() < started:
    time.sleep(0.05)
print("launched", flush=True)
time.sleep(float(sys.argv[3]))
"""
CHILD = r"""
import os, sys, time
beat, deadline = sys.argv[1], time.monotonic() + 60
while time.monotonic() < deadline and not os.path.exists(beat + ".stop"):
    with open(beat, "a") as stream:
        stream.write(".")
    time.sleep(0.05)
"""


def _beats(path: Path, *, within: float) -> bool:
    """Whether the heartbeat file grows within the given seconds."""

    def size():
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0

    deadline, first = time.monotonic() + within, size()
    while time.monotonic() < deadline:
        time.sleep(0.1)
        if size() > first:
            return True
    return False


@pytest.fixture
def heartbeat(tmp_path):
    beat = tmp_path / "child.beat"
    yield beat
    # Releases any child a failed test left running.
    beat.with_name(beat.name + ".stop").write_text("")


def _launcher_arguments(beat: Path, lifetime: float, streams: str = "held") -> list[str]:
    return ["-c", LAUNCHER, CHILD, str(beat), str(lifetime), streams]


# A synthetic ARM request, as a list call passes it to Azure CLI on stdin.
REQUEST = (
    b"/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/group-1/providers/"
    b"Microsoft.Kubernetes/connectedClusters/cluster-1?api-version=2026-05-01"
)


def _call_site(site: str, argv: list[str], timeout: int, tmp_path: Path):
    """Run `argv` through one production Azure CLI call site and return its outcome."""
    if site == "deployment":
        executor = AzCliExecutor(tmp_path, runtime_paths=RuntimePaths(temp_root=tmp_path / "scratch"))
        executor._az_path = argv[0]
        try:
            return executor._run_az(argv[1:], timeout=timeout)
        finally:
            executor.close()
    if site == "extension-probe":
        return _run_local_az(argv[0], argv[1:], timeout)
    if site == "compiler":
        try:
            return TemplateCompilationSession(timeout_seconds=timeout)._run(tuple(argv))
        except subprocess.TimeoutExpired as error:
            return error
    try:
        if site == "resource-list":
            return arm_resources_azure_cli._run_az(argv, command=Command.REST, timeout=timeout, input=REQUEST)
        return arm_resources_azure_cli._run_az(argv, command=Command.SDK, timeout=timeout)
    except ArmResourceError as error:
        return error


def _timed_out(site: str, outcome) -> bool:
    if site == "deployment":
        return (
            not outcome.success
            and outcome.stderr == ENGINE_TIMEOUT_SENTINEL.format(timeout=TIMEOUT)
            and outcome.diagnostic == ProviderFailure("timeout")
        )
    if site == "extension-probe":
        return outcome is None
    if site == "compiler":
        return isinstance(outcome, subprocess.TimeoutExpired)
    return isinstance(outcome, ArmResourceError) and outcome.code == "TIMEOUT"


SITES = ["deployment", "extension-probe", "compiler", "resource-read", "resource-list"]


@pytest.mark.parametrize("site", SITES)
@pytest.mark.parametrize("lifetime", [30, 0], ids=["running-launcher", "exited-launcher"])
def test_a_timeout_returns_at_its_deadline_and_ends_the_child_holding_the_pipes(
    site, lifetime, heartbeat, tmp_path,
):
    started = time.monotonic()
    outcome = _call_site(site, [PYTHON, *_launcher_arguments(heartbeat, lifetime)], TIMEOUT, tmp_path)
    elapsed = time.monotonic() - started

    assert _timed_out(site, outcome)
    assert TIMEOUT - 0.1 <= elapsed < TIMEOUT + process_supervision.STOP_SECONDS + 3
    assert heartbeat.exists(), "the launcher's child never started"
    assert not _beats(heartbeat, within=1.5), "the child outlived the call"


@pytest.mark.parametrize("site", SITES)
def test_a_completed_call_ends_a_child_that_released_the_pipes(site, heartbeat, tmp_path):
    started = time.monotonic()
    outcome = _call_site(site, [PYTHON, *_launcher_arguments(heartbeat, 0, "detached")], 20, tmp_path)
    elapsed = time.monotonic() - started

    assert not _timed_out(site, outcome)
    assert heartbeat.exists(), "the launcher's child never started"
    if site == "deployment":
        assert outcome.success and outcome.stdout.strip() == "launched"
    elif site in {"extension-probe", "compiler"}:
        assert outcome.returncode == 0 and outcome.stdout.strip() == "launched"
    else:
        assert outcome == (0, b"launched" + os.linesep.encode(), b"")
    # It returned once the launcher exited, not at its 20 second timeout.
    assert elapsed < 20
    assert not _beats(heartbeat, within=1.5), "the child outlived the call"


class _DebugEvent(ctypes.Structure):
    # DEBUG_EVENT: its code, process and thread IDs, then a union of at most 160 bytes, 8 byte aligned.
    _fields_ = [
        ("code", ctypes.c_uint32), ("pid", ctypes.c_uint32), ("tid", ctypes.c_uint32), ("union", ctypes.c_uint64 * 20),
    ]


class _JobProcessIds(ctypes.Structure):
    _fields_ = [("assigned", ctypes.c_uint32), ("listed", ctypes.c_uint32), ("ids", ctypes.c_size_t * 8)]


def _process_kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel.WaitForSingleObject.restype = ctypes.c_uint32
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
    ]
    return kernel


class _HeldExit(threading.Thread):
    """Debug a process, so that once it begins to exit, it cannot end until `released` is set."""

    def __init__(self, pid):
        super().__init__(daemon=True)
        self.pid, self.error = pid, None
        self.attached, self.released = threading.Event(), threading.Event()

    def run(self):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.WaitForDebugEvent.argtypes = [ctypes.POINTER(_DebugEvent), ctypes.c_uint32]
        kernel.ContinueDebugEvent.argtypes = [ctypes.c_uint32] * 3
        kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        if not kernel.DebugActiveProcess(self.pid):
            self.error = ctypes.get_last_error()
            self.attached.set()
            return
        kernel.DebugSetProcessKillOnExit(False)
        event, pending, until = _DebugEvent(), None, time.monotonic() + 60

        def resume(event):
            breakpoint_hit = event.code == 1 and event.union[0] & 0xFFFFFFFF == 0x80000003
            if event.code in (3, 6) and event.union[0]:
                # The file handles of a process start and a module load belong to the debugger.
                kernel.CloseHandle(event.union[0])
            status = 0x00010002 if event.code != 1 or breakpoint_hit else 0x80010001
            kernel.ContinueDebugEvent(event.pid, event.tid, status)
            return breakpoint_hit

        while time.monotonic() < until:
            if pending is not None and self.released.is_set():
                code = pending.code
                resume(pending)
                pending = None
                if code == 5:
                    return
            if pending is not None or not kernel.WaitForDebugEvent(ctypes.byref(event), 20):
                time.sleep(0.01 if pending is not None else 0)
                continue
            if not self.attached.is_set():
                # Every event up to the break that attaching causes, so the process runs on.
                if resume(event):
                    self.attached.set()
                continue
            pending = _DebugEvent.from_buffer_copy(event)


@contextlib.contextmanager
def _a_job_whose_child_cannot_end_until_released(heartbeat):
    """A job whose launcher has exited and whose beating child is held by a debugger once it begins to exit."""
    kernel = _process_kernel()
    job = process_supervision.WindowsJob()
    launcher = subprocess.Popen(
        [PYTHON, *_launcher_arguments(heartbeat, 0, "detached")], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **job.popen_options(),
    )
    held, child = None, None
    try:
        job.assign_and_resume(launcher)
        launcher.wait(30)
        listed = _JobProcessIds()
        assert kernel.QueryInformationJobObject(job._handle, 3, ctypes.byref(listed), ctypes.sizeof(listed), None)
        assert listed.listed == 1, "the job should hold only the launcher's child"
        child = kernel.OpenProcess(0x00100000 | 0x1000, False, listed.ids[0])
        held = _HeldExit(listed.ids[0])
        held.start()
        assert held.attached.wait(30) and held.error is None, f"could not debug the child: {held.error}"
        yield job, launcher, child, held
    finally:
        if held is not None:
            held.released.set()
            held.join(30)
        if child:
            kernel.WaitForSingleObject(child, 10_000)
            kernel.CloseHandle(child)
        job.close()


def _ended(process_handle) -> bool:
    return _process_kernel().WaitForSingleObject(process_handle, 0) == 0


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_a_windows_stop_returns_once_every_process_in_its_job_has_ended(heartbeat):
    with _a_job_whose_child_cannot_end_until_released(heartbeat) as (job, launcher, child, held):
        threading.Timer(0.3, held.released.set).start()
        started = time.monotonic()
        job.stop(launcher)
        assert _ended(child), "the stop returned while the child it ended had not ended"
        assert time.monotonic() - started >= 0.25


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_a_windows_stop_that_cannot_see_every_process_end_says_so(heartbeat, monkeypatch):
    monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0.5)
    with _a_job_whose_child_cannot_end_until_released(heartbeat) as (job, launcher, child, _held):
        with pytest.raises(process_supervision.ProcessSupervisionError) as error:
            job.stop(launcher)
        assert not _ended(child)
    assert str(error.value) == f"Site Ops could not confirm that the process and {process_supervision.TREE_SCOPE} stopped."


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_a_windows_stop_that_ctrl_c_interrupts_after_its_list_closes_what_it_opened(
    heartbeat, monkeypatch, python_sigint,
):
    kernel = process_supervision._kernel32()
    real_open, opened = kernel.OpenProcess, []
    monkeypatch.setattr(kernel, "OpenProcess", lambda *arguments: opened.append(real_open(*arguments)) or opened[-1])
    job = process_supervision.WindowsJob()
    launcher = subprocess.Popen(
        [PYTHON, *_launcher_arguments(heartbeat, 0, "detached")], stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **job.popen_options(),
    )
    try:
        job.assign_and_resume(launcher)
        launcher.wait(30)
        open_members = job._open_members

        def interrupted_handoff():
            # Ctrl+C as the list hands its handles to the stop.
            listed = open_members()
            signal.raise_signal(signal.SIGINT)
            return listed

        job._open_members = interrupted_handoff
        with pytest.raises(KeyboardInterrupt):
            job.stop(launcher)
        information = ctypes.c_ulong()
        assert opened and all(handle for handle in opened)
        still_open = [handle for handle in opened if ctypes.windll.kernel32.GetHandleInformation(
            ctypes.c_void_p(handle), ctypes.byref(information),
        )]
        for handle in still_open:
            ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))
        assert still_open == [], "the stop left a handle it opened"
    finally:
        job.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_closing_a_windows_job_closes_a_handle_its_stop_kept():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    job = process_supervision.WindowsJob()
    # As if an interrupt kept the stop from closing a handle it opened.
    handle = kernel.OpenProcess(0x00100000, False, os.getpid())
    job._members.append(handle)
    job.close()
    information = ctypes.c_ulong()
    still_open = kernel.GetHandleInformation(ctypes.c_void_p(handle), ctypes.byref(information))
    if still_open:
        kernel.CloseHandle(ctypes.c_void_p(handle))
    assert not still_open and job._members == []


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_repeated_windows_calls_reuse_their_native_types(monkeypatch):
    def call():
        process_supervision.run([PYTHON, "-c", "pass"], timeout=30, env=None, stdout_limit=64, stderr_limit=64)

    call()
    loads = process_supervision._kernel32.cache_info().misses
    declared = []
    pointer, library = ctypes.POINTER, ctypes.WinDLL
    monkeypatch.setattr(ctypes, "POINTER", lambda kind: declared.append(kind) or pointer(kind))
    monkeypatch.setattr(ctypes, "WinDLL", lambda *args, **kwargs: declared.append(args) or library(*args, **kwargs))
    for _ in range(3):
        call()
    # ctypes keeps every pointer type it makes, so a type declared per call would stay for the process.
    assert declared == []
    # Calls that start at once on several threads can each load them first, so only later loads count.
    assert process_supervision._kernel32.cache_info().misses == loads


@pytest.mark.skipif(os.name != "nt", reason="Windows batch launchers")
@pytest.mark.parametrize("site", ["deployment", "compiler", "resource-list"])
def test_a_batch_launcher_timeout_ends_the_program_it_started(site, heartbeat, tmp_path):
    # The shape of `az.cmd`: the command interpreter waits for the Python it starts.
    child = tmp_path / "child.py"
    child.write_text(CHILD, encoding="utf-8")
    launcher = tmp_path / "az.cmd"
    launcher.write_text(f'@echo off\n"{PYTHON}" "{child}" "{heartbeat}"\n', encoding="utf-8")

    started = time.monotonic()
    outcome = _call_site(site, [str(launcher), "deployment", "group", "show"], TIMEOUT, tmp_path)
    elapsed = time.monotonic() - started

    assert _timed_out(site, outcome)
    assert TIMEOUT - 0.1 <= elapsed < TIMEOUT + process_supervision.STOP_SECONDS + 3
    assert heartbeat.exists(), "the batch launcher's program never started"
    assert not _beats(heartbeat, within=1.5), "the program outlived the call"


# Starts CHILD with the heartbeat argv[2], and writes past the limit only once that child beats.
OVERFLOWING_LAUNCHER = r"""
import os, subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]], stdin=subprocess.DEVNULL)
deadline = time.monotonic() + 30
while not os.path.exists(sys.argv[2]) and time.monotonic() < deadline:
    time.sleep(0.05)
sys.stderr.write("e" * 4096)
sys.stderr.flush()
time.sleep(30)
"""


def test_output_past_its_limit_stops_the_tree_and_names_the_stream(heartbeat):
    with pytest.raises(process_supervision.OutputLimitError) as error:
        process_supervision.run(
            [PYTHON, "-c", OVERFLOWING_LAUNCHER, CHILD, str(heartbeat)],
            timeout=20, env=None, stdout_limit=1024 * 1024, stderr_limit=1024, tool="Azure CLI",
        )
    assert heartbeat.exists(), "the overflow came before the launcher's child ran"
    assert error.value.stream == "standard error" and error.value.limit == 1024
    assert str(error.value) == (
        f"Site Ops stopped Azure CLI and {process_supervision.TREE_SCOPE} because it wrote more than "
        "1024 bytes to standard error."
    )
    assert not _beats(heartbeat, within=1.5)


def test_azure_cli_output_past_its_limit_fails_the_call_without_partial_output(tmp_path, monkeypatch):
    monkeypatch.setattr(process_supervision, "TEXT_OUTPUT_LIMIT_BYTES", 4096)
    executor = AzCliExecutor(tmp_path, runtime_paths=RuntimePaths(temp_root=tmp_path / "scratch"))
    executor._az_path = PYTHON
    try:
        call = executor._run_az(["-c", "print('{' + ' ' * 8192 + '}')"], timeout=20)
    finally:
        executor.close()
    assert not call.success and call.stdout == ""
    assert call.stderr == (
        f"Site Ops stopped Azure CLI and {process_supervision.TREE_SCOPE} because it wrote more than "
        "4096 bytes to standard output."
    )
    assert call.diagnostic == OTHER_FAILURE


@pytest.mark.parametrize("site", SITES)
def test_an_interrupt_ends_the_tree_and_still_propagates(site, heartbeat, tmp_path, monkeypatch):
    real_sleep = time.sleep

    class InterruptOnce:
        interrupted = False

        @staticmethod
        def monotonic():
            return time.monotonic()

        def sleep(self, seconds):
            if not self.interrupted and heartbeat.exists():
                self.interrupted = True
                raise KeyboardInterrupt
            real_sleep(seconds)

    clock = InterruptOnce()
    monkeypatch.setattr(process_supervision, "time", clock)
    with pytest.raises(KeyboardInterrupt):
        _call_site(site, [PYTHON, *_launcher_arguments(heartbeat, 30)], 30, tmp_path)
    assert clock.interrupted
    assert not _beats(heartbeat, within=1.5), "the child outlived the interrupted call"


class _HeldPipe:
    """A pipe that stays open until it is closed, like one a running child holds."""

    def __init__(self):
        self.released = threading.Event()

    def read(self, _size):
        self.released.wait()
        return b""

    def close(self):
        self.released.set()


class _Launcher:
    pid = 2**22 + 11
    stdin = None

    def __init__(self):
        self.stdout, self.stderr = _HeldPipe(), _HeldPipe()
        self.returncode = None

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class _Tree:
    def __init__(self, process, *, fails=False):
        self.process, self.fails, self.stopped = process, fails, False

    @staticmethod
    def popen_options():
        return {}

    def assign_and_resume(self, _process, _deadline=None, **_options):
        pass

    @staticmethod
    def launcher_exited(process):
        return process.poll() is not None

    def stop(self, process):
        self.stopped = True
        if self.fails:
            raise process_supervision.ProcessSupervisionError("The tree did not stop.")
        if process.returncode is None:
            process.returncode = -9
        process.stdout.close()
        process.stderr.close()

    def close(self):
        pass


def test_an_interrupt_survives_a_tree_stop_that_fails(monkeypatch):
    launcher = _Launcher()
    tree = _Tree(launcher, fails=True)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0.1)

    class Interrupting:
        @staticmethod
        def monotonic():
            return 0.0

        @staticmethod
        def sleep(_seconds):
            raise KeyboardInterrupt

    monkeypatch.setattr(process_supervision, "time", Interrupting)
    with pytest.raises(KeyboardInterrupt):
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64)
    assert tree.stopped
    launcher.stdout.close()
    launcher.stderr.close()


@pytest.fixture
def python_sigint():
    """Python's own SIGINT handler, as Site Ops has it while it prepares a run."""
    previous = signal.signal(signal.SIGINT, signal.default_int_handler)
    yield
    signal.signal(signal.SIGINT, previous)


# Starts CHILD with the heartbeat argv[2], then beats into argv[3] itself.
BEATING_LAUNCHER = r"""
import os, subprocess, sys, time
subprocess.Popen([sys.executable, "-c", sys.argv[1], sys.argv[2]], stdin=subprocess.DEVNULL)
beat, deadline = sys.argv[3], time.monotonic() + 60
while time.monotonic() < deadline and not os.path.exists(beat + ".stop"):
    with open(beat, "a") as stream:
        stream.write(".")
    time.sleep(0.05)
"""


def test_ctrl_c_during_a_call_stops_its_whole_tree_before_it_raises(heartbeat, tmp_path, python_sigint):
    launcher = tmp_path / "launcher.beat"
    pressed = []
    # Set once the call has returned, so no Ctrl+C reaches Python's own handler outside it.
    returned, gate = threading.Event(), threading.Lock()

    def press_ctrl_c():
        # Only while the launcher and its child both run.
        if _beats(heartbeat, within=30) and _beats(launcher, within=30):
            with gate:
                if not returned.is_set():
                    pressed.append(time.monotonic())
                    signal.raise_signal(signal.SIGINT)

    presser = threading.Thread(target=press_ctrl_c, daemon=True)
    presser.start()
    try:
        with pytest.raises(KeyboardInterrupt):
            process_supervision.run(
                [PYTHON, "-c", BEATING_LAUNCHER, CHILD, str(heartbeat), str(launcher)],
                timeout=60, env=None, stdout_limit=1024, stderr_limit=1024, tool="Azure CLI",
            )
    finally:
        raised = time.monotonic()
        with gate:
            returned.set()
        launcher.with_name(launcher.name + ".stop").write_text("")
        presser.join(60)
    # The call acts on the request at once, not at its 60 second timeout.
    assert pressed and raised - pressed[0] < 15
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    assert not _beats(heartbeat, within=1.5), "the child outlived the interrupted call"
    assert not _beats(launcher, within=1.5), "the launcher outlived the interrupted call"


class _Finished:
    """A launcher that exited at once with empty output."""

    pid = 2**22 + 13
    stdin = None

    def __init__(self):
        self.stdout, self.stderr = io.BytesIO(), io.BytesIO()
        self.returncode = 0

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        return self.returncode


class _SignalledTree:
    """A tree that receives SIGINT as it stops or as it first closes, and records what it did."""

    def __init__(self, during):
        self.during, self.events, self.handlers = during, [], []

    @staticmethod
    def popen_options():
        return {}

    def assign_and_resume(self, _process, _deadline=None, **_options):
        pass

    @staticmethod
    def launcher_exited(process):
        return process.poll() is not None

    def stop(self, _process):
        if self.during == "stop":
            self.handlers.append(signal.getsignal(signal.SIGINT))
            signal.raise_signal(signal.SIGINT)
        self.events.append("stopped")

    def close(self):
        if self.during == "close" and "close" not in self.events:
            signal.raise_signal(signal.SIGINT)
        self.events.append("close")


def _run_finished(monkeypatch, tree):
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: _Finished())
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    return process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64)


class _UnreadPipe:
    """A pipe that records whether a reader ever read it."""

    def __init__(self, reads):
        self.reads = reads

    def read(self, _size=-1):
        self.reads.append(self)
        return b""

    def close(self):
        pass


class _JoiningTree(_SignalledTree):
    """A tree that records whether the launcher joined it."""

    def assign_and_resume(self, _process, _deadline=None, **_options):
        self.events.append("assigned")


def test_ctrl_c_during_the_start_ends_the_process_before_it_joins_its_tree(monkeypatch, python_sigint):
    tree = _JoiningTree(None)
    reads = []

    def start(*_args, **_kwargs):
        # Ctrl+C while the operating system creates the process.
        launcher = _Finished()
        launcher.stdout, launcher.stderr = _UnreadPipe(reads), _UnreadPipe(reads)
        signal.raise_signal(signal.SIGINT)
        return launcher

    monkeypatch.setattr(process_supervision.subprocess, "Popen", start)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    with pytest.raises(KeyboardInterrupt):
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64)
    # A suspended Windows launcher outside its job never runs, and no reader started.
    assert tree.events[0] == "stopped" and set(tree.events[1:]) == {"close"}
    assert reads == []
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


class _FailingTree(_SignalledTree):
    """A tree whose launcher missed its deadline or whose stop failed, with Ctrl+C during the stop."""

    def __init__(self, failure):
        super().__init__("stop")
        self.failure = failure

    def assign_and_resume(self, _process, _deadline=None, **_options):
        if self.failure == "deadline":
            raise process_supervision.DeadlinePassed()

    def stop(self, process):
        super().stop(process)
        if self.failure == "stop":
            raise process_supervision.ProcessSupervisionError("The tree did not stop.")


@pytest.mark.parametrize("failure", ["deadline", "stop"])
def test_ctrl_c_during_the_stop_replaces_another_error(monkeypatch, python_sigint, failure):
    tree = _FailingTree(failure)
    # Without the interrupt, the call raises TimeoutExpired or ProcessSupervisionError.
    with pytest.raises(KeyboardInterrupt):
        _run_finished(monkeypatch, tree)
    assert tree.events[0] == "stopped"
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@pytest.mark.parametrize("recorded", [False, True], ids=["no-request", "recorded-request"])
def test_a_sigint_handler_installed_during_the_call_stays(monkeypatch, python_sigint, recorded):
    received = []

    def installed(signum, _frame):
        received.append(signum)

    class Replacing(_SignalledTree):
        def stop(self, process):
            if recorded:
                signal.raise_signal(signal.SIGINT)
            # Another part of the program installs its own handler during the call.
            signal.signal(signal.SIGINT, installed)
            super().stop(process)

    try:
        if recorded:
            with pytest.raises(KeyboardInterrupt):
                _run_finished(monkeypatch, Replacing(None))
        else:
            assert _run_finished(monkeypatch, Replacing(None)) == process_supervision.Completed(0, b"", b"")
        assert signal.getsignal(signal.SIGINT) is installed
    finally:
        signal.signal(signal.SIGINT, signal.default_int_handler)
    assert received == []


def test_ctrl_c_during_the_stop_does_not_cut_it_short(monkeypatch, python_sigint):
    tree = _SignalledTree("stop")
    with pytest.raises(KeyboardInterrupt):
        _run_finished(monkeypatch, tree)
    # The stop finished and the tree closed before the interrupt was raised.
    assert tree.events[0] == "stopped" and set(tree.events[1:]) == {"close"}
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_ctrl_c_after_the_process_finished_still_raises(monkeypatch, python_sigint):
    tree = _SignalledTree("close")
    with pytest.raises(KeyboardInterrupt):
        _run_finished(monkeypatch, tree)
    assert tree.events[0] == "stopped" and set(tree.events[1:]) == {"close"}
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_ctrl_c_before_the_start_starts_nothing(monkeypatch, python_sigint):
    tree = _SignalledTree(None)
    started = []

    def admit():
        signal.raise_signal(signal.SIGINT)
        return tree

    monkeypatch.setattr(process_supervision, "process_tree", admit)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: started.append(args))
    with pytest.raises(KeyboardInterrupt):
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64)
    assert started == [] and tree.events == ["close"]
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_ctrl_c_before_a_windows_launcher_resumes_keeps_it_from_running(monkeypatch, tmp_path, python_sigint):
    ran = tmp_path / "ran"
    kernel = process_supervision._kernel32()
    open_thread, resume_thread = kernel.OpenThread, kernel.ResumeThread
    resumed = []

    def interrupted_open(*arguments):
        # Ctrl+C while Site Ops opens the suspended launcher's thread to resume it.
        signal.raise_signal(signal.SIGINT)
        return open_thread(*arguments)

    monkeypatch.setattr(kernel, "OpenThread", interrupted_open)
    monkeypatch.setattr(kernel, "ResumeThread", lambda thread: resumed.append(thread) or resume_thread(thread))
    with pytest.raises(KeyboardInterrupt):
        process_supervision.run(
            [PYTHON, "-c", "import sys; open(sys.argv[1], 'w').close()", str(ran)],
            timeout=30, env=None, stdout_limit=64, stderr_limit=64,
        )
    # Its job ended it still suspended, so it never ran.
    assert resumed == [] and not ran.exists()
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_a_windows_launcher_is_not_resumed_once_site_ops_is_stopping(monkeypatch, tmp_path):
    ran = tmp_path / "ran"
    kernel = process_supervision._kernel32()
    open_thread, resume_thread = kernel.OpenThread, kernel.ResumeThread
    resumed = []
    trees = process_supervision._Trees()
    monkeypatch.setattr(process_supervision, "_TREES", trees)

    def terminated_open(*arguments):
        # A termination begins while Site Ops opens the suspended launcher's thread.
        trees.stopping = True
        return open_thread(*arguments)

    monkeypatch.setattr(kernel, "OpenThread", terminated_open)
    monkeypatch.setattr(kernel, "ResumeThread", lambda thread: resumed.append(thread) or resume_thread(thread))
    with pytest.raises(process_supervision.ProcessSupervisionError) as error:
        process_supervision.run(
            [PYTHON, "-c", "import sys; open(sys.argv[1], 'w').close()", str(ran)],
            timeout=30, env=None, stdout_limit=64, stderr_limit=64, tool="Azure CLI",
        )
    assert str(error.value) == "Site Ops is stopping, so it did not let Azure CLI run."
    # Its job ended it still suspended, so it never ran.
    assert resumed == [] and not ran.exists()


@pytest.mark.parametrize("handler", ["own", "ignored"])
def test_another_sigint_handler_stays_in_effect(monkeypatch, handler):
    received = []
    installed = (lambda signum, _frame: received.append(signum)) if handler == "own" else signal.SIG_IGN
    previous = signal.signal(signal.SIGINT, installed)
    try:
        tree = _SignalledTree("stop")
        try:
            completed = _run_finished(monkeypatch, tree)
        except KeyboardInterrupt:
            pytest.fail("The call raised an interrupt that another handler had.")
        assert completed == process_supervision.Completed(0, b"", b"")
        assert tree.handlers == [installed] and signal.getsignal(signal.SIGINT) is installed
    finally:
        signal.signal(signal.SIGINT, previous)
    assert received == ([signal.SIGINT] if handler == "own" else [])


def test_a_call_on_another_thread_leaves_sigint_alone(monkeypatch, python_sigint):
    tree = _SignalledTree(None)
    outcome = {}

    def call():
        try:
            outcome["completed"] = _run_finished(monkeypatch, tree)
        except BaseException as error:
            outcome["error"] = error

    site = threading.Thread(target=call)
    site.start()
    site.join(30)
    assert outcome == {"completed": process_supervision.Completed(0, b"", b"")}
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


class _RecordingClock:
    """A clock that moves only when the code under test sleeps or starts a process."""

    def __init__(self):
        self.now = 0.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append((self.now, seconds))
        self.now += seconds


def test_the_deadline_counts_startup_and_no_pause_passes_it(monkeypatch):
    clock = _RecordingClock()
    launcher = _Launcher()
    tree = _Tree(launcher)

    def start(*_args, **_kwargs):
        # Starting the process takes a little over half a second.
        clock.now += 0.505
        return launcher

    monkeypatch.setattr(process_supervision.subprocess, "Popen", start)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    monkeypatch.setattr(process_supervision, "time", clock)
    with pytest.raises(subprocess.TimeoutExpired):
        process_supervision.run(["az"], timeout=2.0, env=None, stdout_limit=64, stderr_limit=64)

    assert clock.sleeps, "the call never waited"
    assert all(start < 2.0 for start, _ in clock.sleeps)
    assert all(start + seconds <= 2.0 + 1e-9 for start, seconds in clock.sleeps)
    assert clock.now == pytest.approx(2.0)
    assert tree.stopped


def test_a_deadline_already_passed_starts_nothing_it_waits_for(monkeypatch):
    clock = _RecordingClock()
    launcher = _Launcher()
    tree = _Tree(launcher)

    def start(*_args, **_kwargs):
        clock.now += 3.0
        return launcher

    monkeypatch.setattr(process_supervision.subprocess, "Popen", start)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    monkeypatch.setattr(process_supervision, "time", clock)
    with pytest.raises(subprocess.TimeoutExpired):
        process_supervision.run(["az"], timeout=2.0, env=None, stdout_limit=64, stderr_limit=64)
    assert clock.sleeps == []
    assert tree.stopped


def test_a_deadline_used_up_before_the_start_starts_nothing(monkeypatch):
    clock = _RecordingClock()
    started = []

    def prepare(argv):
        # Preparing the command takes longer than the whole timeout.
        clock.now += 3.0
        return list(argv)

    monkeypatch.setattr(process_supervision, "prepare_process_args", prepare)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: started.append(args))
    monkeypatch.setattr(process_supervision, "process_tree", lambda: _Tree(None))
    monkeypatch.setattr(process_supervision, "time", clock)
    with pytest.raises(subprocess.TimeoutExpired):
        process_supervision.run(["az"], timeout=2.0, env=None, stdout_limit=64, stderr_limit=64)
    assert started == []


@pytest.mark.parametrize("slow", ["finding-threads", "opening-thread"])
def test_a_windows_launcher_whose_deadline_passes_before_its_resume_never_runs(monkeypatch, slow):
    clock = _RecordingClock()
    resumed, opened, closed = [], [], []
    launcher = _Launcher()
    launcher._handle = 2
    delay = {"finding-threads": 0.0, "opening-thread": 0.0}

    def first_thread(_snapshot, entry):
        clock.now += delay["finding-threads"]
        entry._obj.owner_id, entry._obj.thread_id = launcher.pid, 7
        return True

    def open_thread(_access, _inherit, thread_id):
        clock.now += delay["opening-thread"]
        opened.append(thread_id)
        return thread_id

    kernel = SimpleNamespace(
        AssignProcessToJobObject=lambda _job, _process: True,
        CreateToolhelp32Snapshot=lambda _flags, _pid: 3,
        Thread32First=first_thread,
        Thread32Next=lambda _snapshot, _entry: False,
        OpenThread=open_thread,
        ResumeThread=lambda thread: resumed.append((thread, clock.now)) or 1,
        CloseHandle=lambda handle: closed.append(handle) or True,
    )
    monkeypatch.setattr(process_supervision, "time", clock)

    def job():
        job = object.__new__(process_supervision.WindowsJob)
        job._kernel, job._handle, job._assigned = kernel, 1, False
        return job

    job().assign_and_resume(launcher, deadline=2.0)
    assert resumed == [(7, 0.0)]

    resumed.clear()
    opened.clear()
    closed.clear()
    # Preparing the resume takes the rest of the time.
    delay[slow] = 5.0
    held = job()
    with pytest.raises(process_supervision.DeadlinePassed):
        held.assign_and_resume(launcher, deadline=2.0)
    assert resumed == []
    # Every thread handle is closed, and the launcher is in the job, so stopping the job ends it.
    assert set(opened) <= set(closed) and held._assigned


def test_a_job_opening_its_launcher_as_site_ops_stops_never_resumes_it(monkeypatch):
    resumed, opened, closed = [], [], []
    launcher = _Launcher()
    launcher._handle = 2
    trees = process_supervision._Trees()
    monkeypatch.setattr(process_supervision, "_TREES", trees)

    def first_thread(_snapshot, entry):
        entry._obj.owner_id, entry._obj.thread_id = launcher.pid, 7
        return True

    def open_thread(_access, _inherit, thread_id):
        # A termination begins while the job opens the launcher's thread.
        trees.stopping = True
        opened.append(thread_id)
        return thread_id

    kernel = SimpleNamespace(
        AssignProcessToJobObject=lambda _job, _process: True,
        CreateToolhelp32Snapshot=lambda _flags, _pid: 3,
        Thread32First=first_thread,
        Thread32Next=lambda _snapshot, _entry: False,
        OpenThread=open_thread,
        ResumeThread=lambda thread: resumed.append(thread) or 1,
        CloseHandle=lambda handle: closed.append(handle) or True,
    )
    job = object.__new__(process_supervision.WindowsJob)
    job._kernel, job._handle, job._assigned = kernel, 1, False
    with pytest.raises(process_supervision.ProcessSupervisionError):
        job.assign_and_resume(launcher, deadline=None)
    # The launcher is in the job, still suspended, so stopping the job ends it.
    assert resumed == [] and set(opened) <= set(closed) and job._assigned


def test_a_start_admitted_before_site_ops_stopped_starts_nothing_and_waits_for_the_exit(monkeypatch):
    trees = process_supervision._Trees()
    monkeypatch.setattr(process_supervision, "_TREES", trees)
    started, outcome = [], {}

    class Closing(_SignalledTree):
        def close(self):
            super().close()
            # As a real tree's close leaves the registry, where a held thread waits.
            trees.leave(self)

    tree = Closing(None)
    holding = threading.Event()

    class Hold(threading.Event):
        def wait(self, timeout=None):
            # The thread has entered the hold.
            holding.set()
            return super().wait(timeout)

    trees._released = Hold()

    def admitted_then_terminated():
        trees.admit(tree)
        # SIGTERM arrives on this thread right after the tree is admitted.
        assert trees.stop_after_start_on_this_thread()
        return tree

    def call():
        try:
            process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64, tool="Azure CLI")
        except BaseException as error:
            outcome["error"] = error

    monkeypatch.setattr(process_supervision, "process_tree", admitted_then_terminated)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: started.append(args))
    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    try:
        assert holding.wait(10), "the call never reached the hold"
        # The call started nothing, and its thread waits for the exit rather than return.
        assert caller.is_alive() and started == [] and tree.events == ["close"]
        # The termination does not wait for that start, which has left the registry.
        assert process_supervision.stop_every_tree(1.0) is True
    finally:
        trees._released.set()
        caller.join(10)
    assert str(outcome["error"]) == "Site Ops is stopping, so it did not start Azure CLI."


def test_a_launcher_held_back_at_its_deadline_stops_as_a_timeout(monkeypatch):
    launcher = _Launcher()

    class HeldBack(_Tree):
        def assign_and_resume(self, _process, _deadline=None, **_options):
            raise process_supervision.DeadlinePassed()

    tree = HeldBack(launcher)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    with pytest.raises(subprocess.TimeoutExpired) as error:
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64)
    assert tree.stopped and error.value.output == b""


def test_a_failure_before_the_start_leaves_no_process_behind(monkeypatch):
    launched = []
    tree = _Tree(None)
    created = []
    create = process_supervision.BoundedCapture.create

    def create_once(limit):
        if created:
            raise MemoryError
        created.append(limit)
        return create(limit)

    def popen(*_args, **_kwargs):
        launched.append(_Launcher())
        return launched[-1]

    monkeypatch.setattr(process_supervision.BoundedCapture, "create", staticmethod(create_once))
    monkeypatch.setattr(process_supervision.subprocess, "Popen", popen)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    with pytest.raises(MemoryError):
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64)
    assert not launched or tree.stopped


class _PipeHeldByChild:
    """A pipe that a surviving child holds open.

    A read waits for that child to end, and a close waits for the read, as
    closing a Windows pipe waits for a read on another thread.
    """

    def __init__(self):
        self.child_ended = threading.Event()
        self._reading = threading.Lock()

    def read(self, _size):
        with self._reading:
            self.child_ended.wait()
            return b""

    def close(self):
        with self._reading:
            pass


def test_a_failed_stop_returns_within_its_bound_while_a_child_holds_the_pipes(monkeypatch):
    launcher = _Launcher()
    launcher.stdout, launcher.stderr = _PipeHeldByChild(), _PipeHeldByChild()
    tree = _Tree(launcher, fails=True)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0.2)
    # The deadline passes after the loop's waits, never before the start on a busy host.
    monkeypatch.setattr(process_supervision, "time", _RecordingClock())
    outcome = {}

    def call():
        try:
            process_supervision.run(["az"], timeout=0.2, env=None, stdout_limit=64, stderr_limit=64)
        except BaseException as error:
            outcome["error"] = error

    worker = threading.Thread(target=call, daemon=True)
    started = time.monotonic()
    worker.start()
    try:
        worker.join(10)
        assert not worker.is_alive(), "the call waited for the child that holds its pipes"
        assert time.monotonic() - started < 5
        assert isinstance(outcome["error"], process_supervision.ProcessSupervisionError)
    finally:
        launcher.stdout.child_ended.set()
        launcher.stderr.child_ended.set()
        worker.join(10)


def test_an_interrupt_as_a_reader_starts_leaves_its_pipe_to_that_reader(monkeypatch):
    launcher = _Launcher()
    launcher.stdout, launcher.stderr = _PipeHeldByChild(), _PipeHeldByChild()
    tree = _Tree(launcher, fails=True)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0.2)

    class InterruptedStart(threading.Thread):
        def start(self):
            super().start()
            # The interrupt arrives as soon as the reader runs.
            raise KeyboardInterrupt

    monkeypatch.setattr(
        process_supervision, "threading", SimpleNamespace(**{**vars(threading), "Thread": InterruptedStart}),
    )
    outcome = {}

    def call():
        try:
            process_supervision.run(["az"], timeout=30, env=None, stdout_limit=64, stderr_limit=64)
        except BaseException as error:
            outcome["error"] = error

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    try:
        worker.join(10)
        assert not worker.is_alive(), "the call closed a pipe its reader was reading"
        assert isinstance(outcome["error"], KeyboardInterrupt)
    finally:
        launcher.stdout.child_ended.set()
        launcher.stderr.child_ended.set()
        worker.join(10)


class _ClosedPipe:
    """An empty pipe that records its close, and fails it when `fails` is set."""

    def __init__(self, fails=False):
        self.fails, self.closed = fails, False

    def read(self, _size=-1):
        return b""

    def close(self):
        self.closed = True
        if self.fails:
            raise OSError("The pipe could not be closed.")


@pytest.mark.parametrize("refused", ["stdout", "stderr"])
def test_a_reader_that_cannot_start_fails_the_call_and_closes_both_pipes(monkeypatch, tmp_path, refused):
    launcher = _Finished()
    launcher.stdout, launcher.stderr = _ClosedPipe(), _ClosedPipe()
    tree = _SignalledTree(None)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)

    class Refused(threading.Thread):
        def start(self):
            # A loaded host refuses this reader's thread.
            if self._args[1] is getattr(launcher, refused):
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(process_supervision, "threading", SimpleNamespace(**{**vars(threading), "Thread": Refused}))
    executor = AzCliExecutor(tmp_path, runtime_paths=RuntimePaths(temp_root=tmp_path / "scratch"))
    executor._az_path = "az"
    try:
        call = executor._run_az(["deployment", "group", "create"])
    finally:
        executor.close()
    # The launcher ran, so the request may have reached Azure and its outcome is unknown.
    assert not call.success and call.diagnostic == OTHER_FAILURE
    assert call.stderr == "Site Ops could not read the output of Azure CLI."
    assert tree.events[0] == "stopped" and launcher.stdout.closed and launcher.stderr.closed


def test_a_pipe_that_fails_to_close_keeps_the_interrupt_and_the_other_close(monkeypatch):
    launcher = _Finished()
    launcher.stdout, launcher.stderr = _ClosedPipe(fails=True), _ClosedPipe()

    class Interrupted(_SignalledTree):
        def assign_and_resume(self, _process, _deadline=None, **_options):
            # Before any reader starts, so the stop closes both pipes.
            raise KeyboardInterrupt

    tree = Interrupted(None)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    with pytest.raises(KeyboardInterrupt):
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64)
    assert tree.events[0] == "stopped" and launcher.stdout.closed and launcher.stderr.closed


def test_a_launcher_its_tree_refuses_is_stopped_without_running(monkeypatch):
    launcher = _Finished()
    launcher.stdout, launcher.stderr = _ClosedPipe(), _ClosedPipe()

    class Refusing(_SignalledTree):
        def assign_and_resume(self, _process, _deadline=None, **_options):
            raise process_supervision.ProcessSupervisionError("The job refused the process.")

    tree = Refusing(None)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    with pytest.raises(process_supervision.ProcessSupervisionError) as error:
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64, tool="Azure CLI")
    assert str(error.value) == "Site Ops could not supervise Azure CLI, so it did not let it run."
    assert tree.events[0] == "stopped" and launcher.stdout.closed and launcher.stderr.closed


def test_a_process_the_system_cannot_start_is_a_start_failure(tmp_path):
    missing = tmp_path / "missing-az"
    with pytest.raises(process_supervision.ProcessStartError) as error:
        process_supervision.run([str(missing)], timeout=5, env=None, stdout_limit=64, stderr_limit=64)
    assert isinstance(error.value, OSError)


def test_every_azure_cli_call_site_uses_the_supervised_runner(tmp_path, monkeypatch):
    calls = []

    def record(argv, **options):
        calls.append((list(argv), options))
        return process_supervision.Completed(0, b'{"azure-cli": "2.87.0"}', b"")

    monkeypatch.setattr(process_supervision, "run", record)
    _call_site("deployment", ["az", "group", "show"], 60, tmp_path)
    _call_site("extension-probe", ["az", "extension", "show"], 20, tmp_path)
    _call_site("compiler", ["az", "version"], 300, tmp_path)
    _call_site("resource-read", ["az", "resource", "show"], 60, tmp_path)
    _call_site("resource-list", ["az", "rest", "--url", "@-"], 60, tmp_path)

    assert [argv for argv, _ in calls] == [
        ["az", "group", "show"], ["az", "extension", "show"], ["az", "version"], ["az", "resource", "show"],
        ["az", "rest", "--url", "@-"],
    ]
    for _, options in calls:
        assert options["tool"] == "Azure CLI"
        assert "AZURE_HTTP_USER_AGENT" in options["env"]
    text = process_supervision.TEXT_OUTPUT_LIMIT_BYTES
    assert [(options["timeout"], options["stdout_limit"], options["stderr_limit"]) for _, options in calls] == [
        (60, text, text), (20, text, text), (300, text, text), (60, 2 * 1024 * 1024, 32 * 1024),
        (60, 2 * 1024 * 1024, 32 * 1024),
    ]
    # Only the list passes input, and only on stdin.
    assert [options.get("input") for _, options in calls] == [None, None, None, None, REQUEST]


def test_tool_output_decodes_as_utf8_with_universal_newlines():
    assert process_supervision.decode_text(b"caf\xc3\xa9\r\nline\rend\xff") == "caf\u00e9\nline\nend\ufffd"


def test_a_timeout_carries_the_decoded_output_read_before_it(heartbeat):
    script = "print('partial\\r', flush=True)\n" + LAUNCHER
    with pytest.raises(subprocess.TimeoutExpired) as error:
        process_supervision.run_text(
            [PYTHON, "-c", script, CHILD, str(heartbeat), "30", "held"],
            timeout=TIMEOUT, env=None, tool="Azure CLI",
        )
    assert error.value.output.startswith("partial\n")
    assert heartbeat.exists(), "the launcher's child never started"
    assert not _beats(heartbeat, within=1.5)


# Writes what it reads on stdin to stdout, byte for byte.
ECHO = "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
# Text that a command interpreter or a shell would read as syntax.
COMMAND_SYNTAX = b'/x?a=%PATH%&b=^!"|<>&c=%%1 $(id) `id`\r\n'


@pytest.mark.parametrize("payload", [
    pytest.param(COMMAND_SYNTAX, id="command-syntax"),
    pytest.param(bytes(range(256)) * 32, id="at-the-limit"),
])
def test_input_reaches_the_child_byte_for_byte(payload):
    completed = process_supervision.run(
        [PYTHON, "-c", ECHO], timeout=TIMEOUT, env=None, stdout_limit=64 * 1024, stderr_limit=1024,
        input=payload,
    )
    assert completed == process_supervision.Completed(0, payload, b"")
    assert len(payload) <= process_supervision.INPUT_LIMIT_BYTES == 8 * 1024


@pytest.mark.skipif(os.name != "nt", reason="Windows batch launchers")
def test_input_reaches_the_program_behind_a_batch_launcher(tmp_path):
    # The shape of `az.cmd`: the command interpreter passes its stdin to the Python it starts.
    child = tmp_path / "echo.py"
    child.write_text(ECHO, encoding="utf-8")
    launcher = tmp_path / "az.cmd"
    launcher.write_text(f'@echo off\n"{PYTHON}" "{child}" %*\n', encoding="utf-8")
    completed = process_supervision.run(
        [str(launcher), "rest", "--url", "@-"], timeout=TIMEOUT, env=None, stdout_limit=1024,
        stderr_limit=1024, tool="Azure CLI", input=COMMAND_SYNTAX,
    )
    assert completed == process_supervision.Completed(0, COMMAND_SYNTAX, b"")


@pytest.mark.parametrize("payload", [
    pytest.param(b"x" * (8 * 1024 + 1), id="over-the-limit"),
    pytest.param("/x?a=1", id="text"),
    pytest.param(bytearray(b"/x?a=1"), id="bytearray"),
])
def test_input_over_its_limit_or_not_bytes_starts_nothing(monkeypatch, payload):
    admitted, started = [], []
    monkeypatch.setattr(process_supervision, "process_tree", lambda: admitted.append(True))
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: started.append(args))
    with pytest.raises(ValueError) as error:
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64, input=payload)
    assert str(error.value) == "Process input must be bytes of at most 8 KiB."
    assert admitted == [] and started == []


def test_no_input_keeps_an_empty_stdin(monkeypatch):
    stdin = []
    popen = subprocess.Popen

    def record(*args, **kwargs):
        stdin.append(kwargs["stdin"])
        return popen(*args, **kwargs)

    monkeypatch.setattr(process_supervision.subprocess, "Popen", record)
    completed = process_supervision.run(
        [PYTHON, "-c", "import sys; print(len(sys.stdin.buffer.read()))"],
        timeout=TIMEOUT, env=None, stdout_limit=64, stderr_limit=1024,
    )
    assert stdin == [subprocess.DEVNULL]
    assert completed.returncode == 0 and completed.stdout.strip() == b"0"


@pytest.mark.parametrize("status", [0, 3])
@pytest.mark.parametrize("size", [64, 8 * 1024], ids=["small", "at-the-limit"])
def test_a_child_that_exits_without_reading_keeps_its_exit_status(status, size):
    # 8 KiB is more than a Windows pipe holds, so that write meets a closed pipe.
    for _ in range(20):
        completed = process_supervision.run(
            [PYTHON, "-c", "import sys; sys.exit(int(sys.argv[1]))", str(status)],
            timeout=TIMEOUT, env=None, stdout_limit=64, stderr_limit=1024, input=b"x" * size,
        )
        assert completed == process_supervision.Completed(status, b"", b"")


# Starts CHILD with the heartbeat argv[2] and this launcher's stdin, but not
# its output pipes, then exits once the child beats without reading stdin.
STDIN_HOLDING_LAUNCHER = r"""
import os, subprocess, sys, time
subprocess.Popen(
    [sys.executable, "-c", sys.argv[1], sys.argv[2]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
started = time.monotonic() + 30
while not os.path.exists(sys.argv[2]) and time.monotonic() < started:
    time.sleep(0.05)
print("launched", flush=True)
"""


def test_a_descendant_holding_stdin_does_not_hold_the_call(heartbeat):
    started = time.monotonic()
    completed = process_supervision.run(
        [PYTHON, "-c", STDIN_HOLDING_LAUNCHER, CHILD, str(heartbeat)],
        timeout=30, env=None, stdout_limit=1024, stderr_limit=1024, tool="Azure CLI",
        input=b"x" * process_supervision.INPUT_LIMIT_BYTES,
    )
    elapsed = time.monotonic() - started

    assert completed == process_supervision.Completed(0, b"launched" + os.linesep.encode(), b"")
    assert heartbeat.exists(), "the launcher's child never started"
    # It returned once the launcher exited and its output ended, not at its 30 second timeout.
    assert elapsed < 20
    assert not _beats(heartbeat, within=1.5), "the child outlived the call"


def _recorded_threads(monkeypatch) -> list[threading.Thread]:
    """Record every thread the supervisor creates."""
    created = []

    class Recorded(threading.Thread):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(process_supervision, "threading", SimpleNamespace(**{**vars(threading), "Thread": Recorded}))
    return created


def _recorded_write_and_stop(monkeypatch) -> list[tuple]:
    """Record each stdin write as it starts and returns, and the start of the stop, in order."""
    events = []
    write_then_close, stop = process_supervision._write_then_close, process_supervision._stop

    class Recorded:
        def __init__(self, stream):
            self.stream = stream

        def write(self, data):
            events.append(("write", len(data)))
            try:
                return self.stream.write(data)
            finally:
                events.append(("returned",))

        def close(self):
            self.stream.close()

    def recorded_write(data, stream, failed):
        write_then_close(data, Recorded(stream), failed)

    def stopping(*args, **kwargs):
        events.append(("stop",))
        return stop(*args, **kwargs)

    monkeypatch.setattr(process_supervision, "_write_then_close", recorded_write)
    monkeypatch.setattr(process_supervision, "_stop", stopping)
    return events


def _assert_the_write_waited_for_the_stop(events):
    assert events[0] == ("write", process_supervision.INPUT_LIMIT_BYTES)
    if os.name == "nt":
        # A Windows pipe holds 4 KiB, so the write still waited when the stop began, and ended with the tree.
        assert events[1:3] == [("stop",), ("returned",)]


def test_a_child_that_never_reads_times_out_and_its_writer_ends(monkeypatch):
    threads = _recorded_threads(monkeypatch)
    events = _recorded_write_and_stop(monkeypatch)
    started = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        process_supervision.run(
            [PYTHON, "-c", "import time; time.sleep(60)"], timeout=TIMEOUT, env=None, stdout_limit=64,
            stderr_limit=64, input=b"x" * process_supervision.INPUT_LIMIT_BYTES,
        )
    assert TIMEOUT - 0.1 <= time.monotonic() - started < TIMEOUT + process_supervision.STOP_SECONDS + 3
    _assert_the_write_waited_for_the_stop(events)
    # Two readers and the writer, and the writer ended with the tree.
    assert len(threads) == 3 and not any(thread.is_alive() for thread in threads)


class _Stdin:
    """A stdin pipe whose writes `accept` answers, recording what it accepts and its close."""

    def __init__(self, accept):
        self.accept, self.received, self.closed = accept, bytearray(), False

    def write(self, data):
        accepted = self.accept(bytes(data))
        if accepted:
            self.received.extend(bytes(data)[:accepted])
        return accepted

    def close(self):
        self.closed = True


def test_a_writer_that_cannot_start_fails_the_call_and_closes_every_pipe(monkeypatch):
    launcher = _Finished()
    launcher.stdin = _Stdin(len)
    launcher.stdout, launcher.stderr = _ClosedPipe(), _ClosedPipe()
    tree = _SignalledTree(None)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)

    class Refused(threading.Thread):
        def start(self):
            # A loaded host refuses the writer's thread.
            if self._args[1] is launcher.stdin:
                raise RuntimeError("can't start new thread")
            super().start()

    monkeypatch.setattr(process_supervision, "threading", SimpleNamespace(**{**vars(threading), "Thread": Refused}))
    with pytest.raises(process_supervision.ProcessSupervisionError) as error:
        process_supervision.run(
            ["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64, tool="Azure CLI", input=REQUEST,
        )
    assert str(error.value) == "Site Ops could not pass the input to Azure CLI."
    assert tree.events[0] == "stopped"
    assert launcher.stdin.closed and launcher.stdout.closed and launcher.stderr.closed
    assert launcher.stdin.received == b""


@pytest.mark.parametrize(("failure", "fails"), [
    pytest.param(BrokenPipeError(errno.EPIPE, "Broken pipe"), False, id="closed-pipe"),
    pytest.param(OSError(errno.EINVAL, "Invalid argument"), False, id="closed-pipe-on-windows"),
    pytest.param(OSError(errno.EIO, "Input/output error"), True, id="io-error"),
    pytest.param(ValueError("I/O operation on closed file."), True, id="unusable-stream"),
])
def test_write_failures_other_than_a_closed_pipe_fail_the_call(monkeypatch, failure, fails):
    launcher = _Launcher()

    def refuse(_data):
        if not fails:
            # The process exited without reading, which closed its pipes.
            launcher.returncode = 0
            launcher.stdout.close()
            launcher.stderr.close()
        raise failure

    launcher.stdin = _Stdin(refuse)
    tree = _Tree(launcher)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)

    def call():
        return process_supervision.run(
            ["az"], timeout=30, env=None, stdout_limit=64, stderr_limit=64, tool="Azure CLI", input=REQUEST,
        )

    if fails:
        # The process keeps running, so only the failed write ends the call.
        with pytest.raises(process_supervision.ProcessSupervisionError) as error:
            call()
        assert str(error.value) == "Site Ops could not pass the input to Azure CLI."
    else:
        assert call() == process_supervision.Completed(0, b"", b"")
    assert tree.stopped and launcher.stdin.closed


class _WatchedStopTree(_Tree):
    """A tree whose stop a writer can wait for."""

    def __init__(self, process, **options):
        super().__init__(process, **options)
        self.stopping = threading.Event()

    def stop(self, process):
        self.stopping.set()
        super().stop(process)


def _late_writer(launcher, tree, failure, *, exits=True):
    """A stdin whose write ends only once the stop began, so it fails after the call's last check."""

    def accept(_data):
        if exits:
            # The launcher exits and closes its output first, so the call's loop ends before the write.
            launcher.returncode = 0
            launcher.stdout.close()
            launcher.stderr.close()
        assert tree.stopping.wait(10)
        if isinstance(failure, BaseException):
            raise failure
        return failure

    return _Stdin(accept)


@pytest.mark.parametrize(("failure", "fails"), [
    pytest.param(OSError(errno.EIO, "Input/output error"), True, id="io-error"),
    pytest.param(ValueError("I/O operation on closed file."), True, id="unusable-stream"),
    pytest.param(0, True, id="nothing-written"),
    pytest.param(None, True, id="no-count"),
    pytest.param(BrokenPipeError(errno.EPIPE, "Broken pipe"), False, id="closed-pipe"),
])
def test_a_write_that_fails_while_the_stop_waits_for_it_fails_the_call(monkeypatch, failure, fails):
    launcher = _Launcher()
    tree = _WatchedStopTree(launcher)
    launcher.stdin = _late_writer(launcher, tree, failure)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)

    def call():
        return process_supervision.run(
            ["az"], timeout=30, env=None, stdout_limit=64, stderr_limit=64, tool="Azure CLI", input=REQUEST,
        )

    if fails:
        with pytest.raises(process_supervision.ProcessSupervisionError) as error:
            call()
        assert str(error.value) == "Site Ops could not pass the input to Azure CLI."
    else:
        # A process that exits without reading its input keeps its exit status.
        assert call() == process_supervision.Completed(0, b"", b"")
    assert tree.stopped and launcher.stdin.closed


@pytest.mark.parametrize("outcome", ["unconfirmed", "stopping", "timeout"])
def test_a_late_write_failure_leaves_a_stronger_outcome_in_place(monkeypatch, outcome):
    launcher = _Launcher()
    tree = _WatchedStopTree(launcher, fails=outcome == "unconfirmed")
    launcher.stdin = _late_writer(launcher, tree, OSError(errno.EIO, "Input/output error"), exits=outcome != "timeout")
    if outcome == "stopping":
        stop = tree.stop

        def stop_while_site_ops_stops(process):
            monkeypatch.setattr(process_supervision._TREES, "stopping", True)
            stop(process)

        tree.stop = stop_while_site_ops_stops
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    expected = {
        "unconfirmed": (
            process_supervision.ProcessSupervisionError,
            f"Site Ops could not confirm that Azure CLI and {process_supervision.TREE_SCOPE} stopped.",
        ),
        "stopping": (process_supervision.ProcessSupervisionError, "Site Ops is stopping, so it ended Azure CLI."),
        "timeout": (subprocess.TimeoutExpired, None),
    }[outcome]
    with pytest.raises(expected[0]) as error:
        process_supervision.run(
            ["az"], timeout=0.5 if outcome == "timeout" else 30, env=None, stdout_limit=64, stderr_limit=64,
            tool="Azure CLI", input=REQUEST,
        )
    if expected[1] is not None:
        assert str(error.value) == expected[1]
    assert tree.stopping.is_set()


def test_a_short_write_is_completed():
    stream, failed = _Stdin(lambda data: min(len(data), 5)), threading.Event()
    payload = bytes(range(256)) * 3
    process_supervision._write_then_close(payload, stream, failed)
    assert bytes(stream.received) == payload
    assert not failed.is_set() and stream.closed


def test_a_writer_the_stop_cannot_end_leaves_the_call_unconfirmed_and_its_stdin_its_own(monkeypatch):
    monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0.2)
    launcher, released = _Launcher(), threading.Event()

    def held(data):
        # The launcher exits, and a process its tree cannot stop holds stdin unread.
        launcher.returncode = 0
        launcher.stdout.close()
        launcher.stderr.close()
        released.wait(10)
        return len(data)

    launcher.stdin = _Stdin(held)
    tree = _Tree(launcher)
    threads = _recorded_threads(monkeypatch)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    try:
        with pytest.raises(process_supervision.ProcessSupervisionError) as error:
            process_supervision.run(
                ["az"], timeout=30, env=None, stdout_limit=64, stderr_limit=64, tool="Azure CLI", input=REQUEST,
            )
        assert str(error.value) == (
            f"Site Ops could not confirm that Azure CLI and {process_supervision.TREE_SCOPE} stopped."
        )
        # Only the writer closes the stream it may still be writing to.
        assert tree.stopped and threads[2].is_alive() and not launcher.stdin.closed
    finally:
        released.set()
    threads[2].join(5)
    assert launcher.stdin.closed


def test_output_past_its_limit_ends_a_writer_the_child_left_waiting(monkeypatch):
    threads = _recorded_threads(monkeypatch)
    events = _recorded_write_and_stop(monkeypatch)
    # It overflows only once a byte of the input has reached it, so the write is under way by then. It reads
    # that one byte alone, as a buffered read would take all the pipe holds and let the write finish.
    overflow = (
        "import os, sys, time\n"
        "if os.read(0, 1):\n"
        "    sys.stdout.buffer.write(b'x' * 4096); sys.stdout.flush(); time.sleep(60)\n"
    )
    with pytest.raises(process_supervision.OutputLimitError) as error:
        process_supervision.run(
            [PYTHON, "-c", overflow], timeout=TIMEOUT, env=None, stdout_limit=64, stderr_limit=1024,
            input=b"x" * process_supervision.INPUT_LIMIT_BYTES,
        )
    assert error.value.stream == "standard output" and error.value.limit == 64
    _assert_the_write_waited_for_the_stop(events)
    assert len(threads) == 3 and not any(thread.is_alive() for thread in threads)

@pytest.mark.parametrize("answer", [0, None])
def test_a_write_that_accepts_nothing_fails(answer):
    stream, failed = _Stdin(lambda _data: answer), threading.Event()
    process_supervision._write_then_close(REQUEST, stream, failed)
    assert failed.is_set() and stream.closed


def test_stdin_closes_when_the_deadline_passes_before_the_launcher_runs(monkeypatch):
    launcher = _Launcher()
    launcher.stdin = _Stdin(len)

    class HeldBack(_Tree):
        def assign_and_resume(self, _process, _deadline=None, **_options):
            raise process_supervision.DeadlinePassed()

    tree = HeldBack(launcher)
    threads = _recorded_threads(monkeypatch)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    with pytest.raises(subprocess.TimeoutExpired):
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64, input=REQUEST)
    assert tree.stopped and threads == []
    assert launcher.stdin.closed and launcher.stdin.received == b""


def test_an_interrupt_before_the_resume_writes_nothing(monkeypatch):
    launcher = _Finished()
    launcher.stdin = _Stdin(len)
    launcher.stdout, launcher.stderr = _ClosedPipe(), _ClosedPipe()

    class Interrupted(_SignalledTree):
        def assign_and_resume(self, _process, _deadline=None, **_options):
            raise KeyboardInterrupt

    tree = Interrupted(None)
    threads = _recorded_threads(monkeypatch)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", lambda *args, **kwargs: launcher)
    monkeypatch.setattr(process_supervision, "process_tree", lambda: tree)
    with pytest.raises(KeyboardInterrupt):
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64, input=REQUEST)
    assert tree.events[0] == "stopped" and threads == []
    assert launcher.stdin.closed and launcher.stdout.closed and launcher.stderr.closed
    assert launcher.stdin.received == b""


@pytest.mark.parametrize(("action", "refused"), [
    pytest.param(signal.SIG_DFL, True, id="default"),
    pytest.param(lambda _signum, _frame: None, True, id="handler"),
    pytest.param(None, True, id="handler-outside-python"),
    pytest.param(signal.SIG_IGN, False, id="ignored"),
])
def test_input_is_refused_unless_sigpipe_is_ignored(monkeypatch, action, refused):
    broken_pipe = getattr(signal, "SIGPIPE", 13)

    def getsignal(signum):
        return action if signum == broken_pipe else signal.getsignal(signum)

    # Replaces only the supervisor's name, so this runs on every platform.
    monkeypatch.setattr(
        process_supervision, "signal", SimpleNamespace(**{**vars(signal), "SIGPIPE": broken_pipe, "getsignal": getsignal}),
    )
    admitted = []

    def admit():
        admitted.append(True)
        return _SignalledTree(None)

    def start(*_args, **_kwargs):
        launcher = _Finished()
        launcher.stdin = _Stdin(len)
        return launcher

    monkeypatch.setattr(process_supervision, "process_tree", admit)
    monkeypatch.setattr(process_supervision.subprocess, "Popen", start)

    def call(payload):
        return process_supervision.run(
            ["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64, tool="Azure CLI", input=payload,
        )

    if refused:
        with pytest.raises(process_supervision.ProcessSupervisionError) as error:
            call(REQUEST)
        assert str(error.value) == (
            "Site Ops cannot pass input to Azure CLI while SIGPIPE is not ignored, because a closed pipe "
            "would end Site Ops. Ignore SIGPIPE first."
        )
        assert admitted == []
    else:
        assert call(REQUEST) == process_supervision.Completed(0, b"", b"")
        assert admitted == [True]
    # A call without input does not depend on SIGPIPE.
    assert call(None) == process_supervision.Completed(0, b"", b"")


# Passes input as Python starts, with SIGPIPE at its default action, with a
# handler, then ignored again.
INPUT_BY_SIGPIPE = r"""
import signal, sys
from siteops import process_supervision


def call():
    try:
        return process_supervision.run(
            [sys.executable, "-c", sys.argv[1]],
            timeout=60, env=None, stdout_limit=1024, stderr_limit=1024, tool="Azure CLI", input=b"/request",
        ).stdout.decode()
    except process_supervision.ProcessSupervisionError as error:
        return str(error)


outcomes = [call()]
for action in (signal.SIG_DFL, lambda signum, frame: None, signal.SIG_IGN):
    signal.signal(signal.SIGPIPE, action)
    outcomes.append(call())
print("\n".join(outcomes))
"""


@pytest.mark.skipif(not hasattr(signal, "SIGPIPE"), reason="POSIX SIGPIPE")
def test_site_ops_passes_input_while_sigpipe_is_ignored_as_python_leaves_it():
    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root), *site.getsitepackages()])}
    completed = subprocess.run(
        [PYTHON, "-c", INPUT_BY_SIGPIPE, ECHO], env=environment, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=120,
    )
    refusal = (
        "Site Ops cannot pass input to Azure CLI while SIGPIPE is not ignored, because a closed pipe "
        "would end Site Ops. Ignore SIGPIPE first."
    )
    assert completed.stdout.splitlines() == ["/request", refusal, refusal, "/request"], completed.stderr


def test_a_posix_tree_stop_signals_the_session_and_confirms_the_launcher(monkeypatch):
    launcher = PosixLauncher()
    system = PosixSystem(monkeypatch, launcher, proc=False)
    group = process_supervision.process_tree()
    assert isinstance(group, process_supervision.PosixProcessGroup)
    assert group.popen_options() == {"start_new_session": True}
    group.stop(launcher)
    # Without /proc, a signal 0 after the reap shows that the group is empty.
    assert system.signals == [(launcher.pid, 9), (launcher.pid, 0)]
    assert launcher.returncode == -9

    system.refusal = PermissionError(1, "Operation not permitted")
    with pytest.raises(process_supervision.ProcessSupervisionError):
        group.stop(PosixLauncher())

    # A process ID that a started process cannot have signals nothing.
    system.refusal = None
    system.signals.clear()
    for pid in (0, 1, -5, MagicMock().pid):
        stranger = PosixLauncher()
        stranger.pid = pid
        with pytest.raises(process_supervision.ProcessSupervisionError):
            group.stop(stranger)
        assert group.kill(stranger) is False
        assert group.ask_to_stop(stranger) is False
    assert system.signals == []

    # A termination ends the group without waiting for it.
    assert group.kill(PosixLauncher()) is True
    assert system.signals == [(PosixLauncher.pid, 9)]
    system.refusal = PermissionError(1, "Operation not permitted")
    assert group.kill(PosixLauncher()) is False
    group.close()


def test_a_posix_launcher_that_exits_first_keeps_its_group_until_the_group_is_killed(monkeypatch):
    # The launcher exited on its own while a process it started still runs.
    launcher = PosixLauncher()
    launcher.exited = True
    system = PosixSystem(monkeypatch, launcher, {launcher.pid + 1: (launcher.pid, "S")})
    group = process_supervision.PosixProcessGroup()

    assert group.launcher_exited(launcher)
    group.stop(launcher)

    # Only the reap frees the group ID, so it comes after the group signal.
    assert launcher.events == [("killpg", 9), "reap"]
    assert system.waitid_options and all(
        options & process_supervision.os.WNOWAIT for options in system.waitid_options
    )
    assert system.members[launcher.pid + 1][1] == "Z"


def test_a_reaped_posix_launcher_group_gets_no_signal(monkeypatch):
    launcher = PosixLauncher()
    launcher.returncode = 0
    system = PosixSystem(monkeypatch, launcher, proc=False)
    group = process_supervision.PosixProcessGroup()

    group.stop(launcher)
    assert group.kill(launcher) is False
    assert group.ask_to_stop(launcher) is False
    # Its ID can name another group by now, so only a signal 0 checks it.
    assert system.signals == [(launcher.pid, 0)]


@pytest.mark.parametrize(("signalling", "signum"), [
    pytest.param("kill", 9, id="termination-kill"),
    pytest.param("ask_to_stop", signal.SIGTERM, id="stop-request"),
])
def test_no_signal_reaches_a_group_from_another_thread_while_its_launcher_is_reaped(
    monkeypatch, signalling, signum,
):
    class SlowReap(PosixLauncher):
        def __init__(self):
            super().__init__()
            self.reaping, self.release = threading.Event(), threading.Event()

        def wait(self, timeout=None):
            self.events.append("reaping")
            self.reaping.set()
            self.release.wait(10)
            return super().wait(timeout)

    launcher = SlowReap()
    PosixSystem(monkeypatch, launcher, proc=False)
    group = process_supervision.PosixProcessGroup()
    stopping = threading.Thread(target=group.stop, args=(launcher,))
    stopping.start()
    killed = {}
    # A termination handler's kill, or an Arc proxy's stop request, on another
    # thread, while the call reaps its launcher.
    killer = threading.Thread(target=lambda: killed.update(result=getattr(group, signalling)(launcher)))
    try:
        assert launcher.reaping.wait(10)
        killer.start()
        killer.join(0.3)
        assert killer.is_alive(), "the signal did not wait for the reap"
    finally:
        launcher.release.set()
        stopping.join(10)
        if killer.ident is not None:
            killer.join(10)
    assert killed["result"] is False
    # Once the reap begins, the launcher's ID can name another group, so only the probe follows.
    reaping = launcher.events.index("reaping")
    assert ("killpg", signum) not in launcher.events[reaping:]


def test_a_launcher_reaped_elsewhere_gets_no_group_signal(monkeypatch):
    launcher = PosixLauncher()
    system = PosixSystem(monkeypatch, launcher, proc=False)
    system.reaped_elsewhere = True
    group = process_supervision.PosixProcessGroup()
    assert group.kill(launcher) is False
    assert group.ask_to_stop(launcher) is False
    group.stop(launcher)
    assert system.signals == [(launcher.pid, 0)]


def test_without_waitid_the_group_stops_as_before(monkeypatch):
    # Python 3.12 and earlier on macOS have no os.waitid, so the exit is seen by reaping, as before.
    launcher = PosixLauncher()
    system = PosixSystem(monkeypatch, launcher, {launcher.pid + 1: (launcher.pid, "S")}, waitid=False)
    group = process_supervision.PosixProcessGroup()
    # Without os.waitid, only its process ID shows that a process is not one Site Ops started.
    for pid in (0, 1, -5, MagicMock().pid):
        stranger = PosixLauncher()
        stranger.pid = pid
        assert group.ask_to_stop(stranger) is False and group.kill(stranger) is False
    assert system.signals == []
    assert group.launcher_exited(launcher) is False
    group.stop(launcher)
    assert system.signals[0] == (launcher.pid, 9)
    assert launcher.returncode == -9 and system.members[launcher.pid + 1][1] == "Z"
    assert group.kill(launcher) is False
    assert group.ask_to_stop(launcher) is False


def test_a_posix_tree_stop_waits_for_live_members_of_its_group_only(monkeypatch):
    launcher = PosixLauncher()
    members = {
        launcher.pid + 1: (launcher.pid, "Z"),  # ended earlier, never reaped by the first process
        launcher.pid + 2: (launcher.pid, "S"),
        launcher.pid + 3: (77, "S"),  # another group
    }
    system = PosixSystem(monkeypatch, launcher, members)
    process_supervision.PosixProcessGroup().stop(launcher)
    assert system.signals == [(launcher.pid, 9)]

    monkeypatch.setattr(process_supervision, "STOP_SECONDS", 0.05)
    launcher = PosixLauncher()
    PosixSystem(monkeypatch, launcher, {launcher.pid + 2: (launcher.pid, "D")}, survivors={launcher.pid + 2})
    with pytest.raises(process_supervision.ProcessSupervisionError) as error:
        process_supervision.PosixProcessGroup().stop(launcher)
    assert str(error.value) == (
        f"Site Ops could not confirm that the process and {process_supervision.TREE_SCOPE} stopped."
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows job objects")
def test_a_windows_job_starts_suspended_in_its_own_process_group():
    job = process_supervision.process_tree()
    try:
        assert isinstance(job, process_supervision.WindowsJob)
        assert job.popen_options() == {"creationflags": 0x00000004 | subprocess.CREATE_NEW_PROCESS_GROUP}
    finally:
        job.close()


class _Started:
    """A launcher that ends when its tree is ended."""

    def __init__(self):
        self.returncode, self.kills = None, 0

    def poll(self):
        return self.returncode

    def kill(self):
        self.kills += 1
        self.returncode = -9


class _EndableTree:
    def kill(self, process):
        process.kill()
        return True

    @staticmethod
    def launcher_exited(process):
        return process.poll() is not None


class _RefusingTree:
    """A tree that the operating system refuses to end."""

    @staticmethod
    def kill(_process):
        return False

    @staticmethod
    def launcher_exited(process):
        return process.poll() is not None


@pytest.fixture
def trees(monkeypatch):
    """A registry of its own, so a termination test cannot stop the rest of the session."""
    registry = process_supervision._Trees()
    monkeypatch.setattr(process_supervision, "_TREES", registry)
    return registry


def _start_on_a_site_thread(trees, tree, process, *, entered=None):
    """Admit `tree` on another thread, and enter it with `process` once `entered` is set."""
    admitted = threading.Event()

    def start():
        trees.admit(tree)
        admitted.set()
        if entered is not None:
            entered.wait()
        trees.enter(tree, process)

    thread = threading.Thread(target=start)
    thread.start()
    assert admitted.wait(10)
    return thread


def test_a_termination_ends_every_running_tree_on_any_thread_and_starts_no_other(trees):
    here, there, closed = _Started(), _Started(), _Started()
    trees.admit(here_tree := _EndableTree())
    trees.enter(here_tree, here)
    _start_on_a_site_thread(trees, _EndableTree(), there).join()
    trees.admit(closed_tree := _EndableTree())
    trees.enter(closed_tree, closed)
    trees.leave(closed_tree)

    assert process_supervision.stop_every_tree(1.0) is True
    assert (here.kills, there.kills, closed.kills) == (1, 1, 0)
    with pytest.raises(process_supervision.ProcessSupervisionError):
        process_supervision.process_tree()
    with pytest.raises(process_supervision.ProcessSupervisionError) as error:
        process_supervision.run(["az"], timeout=5, env=None, stdout_limit=64, stderr_limit=64, tool="Azure CLI")
    assert str(error.value) == "Site Ops is stopping, so it did not start Azure CLI."


def test_a_termination_waits_for_a_start_under_way_within_its_bound(trees):
    entered = threading.Event()
    late = _Started()
    starting = _start_on_a_site_thread(trees, _EndableTree(), late, entered=entered)

    def enter_once_the_termination_waits():
        # Entering takes the registry's lock, which the termination gives up only to wait for starts.
        while not trees.stopping:
            time.sleep(0.001)
        entered.set()

    threading.Thread(target=enter_once_the_termination_waits, daemon=True).start()
    started = time.monotonic()
    assert process_supervision.stop_every_tree(3.0) is True
    # The start entered during the wait and was ended, well before the bound.
    assert late.kills == 1
    assert time.monotonic() - started < 3.0
    starting.join()


def test_a_termination_ends_running_trees_before_it_waits_for_a_start(trees):
    running, late = _Started(), _Started()
    killed = threading.Event()

    class SignalledTree(_EndableTree):
        def kill(self, process):
            killed.set()
            return super().kill(process)

    trees.admit(running_tree := SignalledTree())
    trees.enter(running_tree, running)
    entered = threading.Event()
    starting = _start_on_a_site_thread(trees, _EndableTree(), late, entered=entered)
    outcome = {}
    stopping = threading.Thread(target=lambda: outcome.update(ended=process_supervision.stop_every_tree(30.0)))
    stopping.start()
    try:
        # The running tree ends while the other start is still under way.
        assert killed.wait(5)
        assert (running.kills, late.kills) == (1, 0)
    finally:
        entered.set()
        starting.join(10)
        stopping.join(10)
    assert outcome["ended"] is True
    assert (running.kills, late.kills) == (1, 1)


def test_without_waitid_a_termination_does_not_reap_a_launcher(monkeypatch):
    monkeypatch.delattr(process_supervision.os, "waitid", raising=False)
    polls = []

    class Launcher:
        returncode = None

        def poll(self):
            polls.append(self)
            return None

    entry = process_supervision._Entry(process_supervision.PosixProcessGroup(), 0, Launcher())
    assert process_supervision._exited(entry) is False
    entry.process.returncode = -9
    assert process_supervision._exited(entry) is True
    # The call that runs the launcher reaps it, and may be inside `wait` while the handler runs.
    assert polls == []


@pytest.mark.parametrize("stuck", ["start", "refused"])
def test_a_termination_that_cannot_confirm_returns_at_its_bound(stuck, trees):
    entered = threading.Event()
    if stuck == "start":
        starting = _start_on_a_site_thread(trees, _EndableTree(), _Started(), entered=entered)
    else:
        trees.admit(tree := _RefusingTree())
        trees.enter(tree, _Started())

    started = time.monotonic()
    try:
        assert process_supervision.stop_every_tree(0.5) is False
        assert 0.45 <= time.monotonic() - started < 2.0
    finally:
        entered.set()
    if stuck == "start":
        starting.join()


def test_a_termination_ends_a_running_call_on_another_thread_and_its_children(trees, heartbeat):
    outcome = {}

    def call():
        try:
            process_supervision.run(
                [PYTHON, *_launcher_arguments(heartbeat, 30)],
                timeout=30, env=None, stdout_limit=1 << 20, stderr_limit=1 << 20, tool="Azure CLI",
            )
        except BaseException as error:
            outcome["error"] = error

    worker = threading.Thread(target=call)
    worker.start()
    assert _beats(heartbeat, within=30), "the supervised call never started"

    assert process_supervision.stop_every_tree(2.0) is True
    worker.join(timeout=10)
    assert not worker.is_alive()
    assert isinstance(outcome.get("error"), process_supervision.ProcessSupervisionError)
    assert str(outcome["error"]) == "Site Ops is stopping, so it ended Azure CLI."
    assert not _beats(heartbeat, within=1.5), "the child outlived the termination"


# Installs the Site Ops CLI termination handler, then runs a supervised call
# that would outlive the test, on the main thread or on a Site thread.
TERMINATED_SITE_OPS = r"""
import sys, threading
from siteops import cli, process_supervision

cli._install_termination_handler()


def call():
    process_supervision.run(
        [sys.executable, "-c", sys.argv[2], sys.argv[3], sys.argv[4], "60", "held"],
        timeout=60, env=None, stdout_limit=1 << 20, stderr_limit=1 << 20, tool="Azure CLI",
    )


if sys.argv[1] == "site-thread":
    site = threading.Thread(target=call)
    site.start()
    site.join()
else:
    call()
"""


@pytest.mark.parametrize("thread", ["main-thread", "site-thread"])
def test_terminating_site_ops_ends_every_azure_cli_tree_within_the_grace(thread, heartbeat):
    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root), *site.getsitepackages()])}
    # A new session, as scripts/fleet_process.py starts Site Ops.
    session = {} if os.name == "nt" else {"start_new_session": True}
    site_ops = subprocess.Popen(
        [PYTHON, "-c", TERMINATED_SITE_OPS, thread, LAUNCHER, CHILD, str(heartbeat)],
        env=environment, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        **session,
    )
    try:
        assert _beats(heartbeat, within=30), "the supervised call never started"
        if os.name == "nt":
            # Windows has no termination request for another process. This
            # ends Site Ops at once, and the job ends with its last handle.
            os.kill(site_ops.pid, signal.SIGTERM)
        else:
            # What scripts/fleet_process.py sends before it waits 5 seconds.
            os.killpg(site_ops.pid, signal.SIGTERM)
        returncode = site_ops.wait(timeout=5)
    finally:
        if site_ops.poll() is None:
            site_ops.kill()
            site_ops.wait()
        stderr = site_ops.stderr.read().decode("utf-8", "replace")
        site_ops.stderr.close()

    assert not _beats(heartbeat, within=1.5), "an Azure CLI process outlived Site Ops"
    if os.name != "nt":
        assert returncode == 128 + signal.SIGTERM, stderr
        assert stderr == ""


# A parent that leaves SIGCHLD ignored for the program it starts, as some supervisors do.
IGNORING_SIGCHLD = r"""
import os, signal, sys
signal.signal(signal.SIGCHLD, signal.SIG_IGN)
os.execv(sys.argv[1], sys.argv[1:])
"""
# Site Ops' entry point, with a command that runs a tool that fails, the same
# tool unsupervised, as gh, kubectl and the asset worker run, and a launcher
# that exits at once while its child holds the pipes past the call's timeout.
# Only the launcher's unreaped exit then keeps its group ID reserved.
SITE_OPS_RUNNING_TOOLS = r"""
import json, signal, subprocess, sys
from siteops import cli, process_supervision

outcome = {"inherited": signal.getsignal(signal.SIGCHLD) is signal.SIG_IGN}


def supervised(argv, timeout):
    try:
        return process_supervision.run(
            argv, timeout=timeout, env=None, stdout_limit=1 << 20, stderr_limit=1 << 20, tool="Azure CLI",
        ).returncode
    except subprocess.TimeoutExpired:
        return "timed out"
    except process_supervision.ProcessSupervisionError as error:
        return str(error)


def command():
    failing = [sys.executable, "-c", "raise SystemExit(3)"]
    outcome["supervised"] = supervised(failing, 60)
    outcome["unsupervised"] = subprocess.run(failing, stdin=subprocess.DEVNULL).returncode
    outcome["outlived"] = supervised(
        [sys.executable, "-c", sys.argv[2], sys.argv[3], sys.argv[4], "0", "held"], float(sys.argv[5]),
    )
    with open(sys.argv[1], "w") as stream:
        json.dump(outcome, stream)


cli._main = command
cli.main()
"""


@pytest.mark.skipif(not hasattr(signal, "SIGCHLD"), reason="POSIX SIGCHLD")
def test_site_ops_started_with_sigchld_ignored_reads_exit_statuses_and_stops_trees(heartbeat, tmp_path):
    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root), *site.getsitepackages()])}
    result = tmp_path / "result.json"
    completed = subprocess.run(
        [
            PYTHON, "-c", IGNORING_SIGCHLD, PYTHON, "-c", SITE_OPS_RUNNING_TOOLS,
            str(result), LAUNCHER, CHILD, str(heartbeat), str(TIMEOUT),
        ],
        env=environment, stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
    )

    assert completed.returncode == 0, completed.stderr
    outcome = json.loads(result.read_text())
    outcome["child started"] = heartbeat.exists()
    outcome["child outlived the call"] = _beats(heartbeat, within=1.5)
    assert outcome == {
        "inherited": True, "supervised": 3, "unsupervised": 3, "outlived": "timed out",
        "child started": True, "child outlived the call": False,
    }


@pytest.mark.skipif(not hasattr(signal, "SIGCHLD"), reason="POSIX SIGCHLD")
def test_site_ops_keeps_a_sigchld_handler_it_starts_with(monkeypatch):
    from siteops import cli

    def handler(signum, frame):
        pass

    observed = []
    monkeypatch.setattr(cli, "_main", lambda: observed.append(signal.getsignal(signal.SIGCHLD)))
    previous = signal.signal(signal.SIGCHLD, handler)
    try:
        cli.main()
    finally:
        signal.signal(signal.SIGCHLD, previous)

    assert observed == [handler]


# Asks for a tree and runs a failing tool while SIGCHLD is ignored, then has a
# handler that reaps every exited child, then is back at its default.
TREES_BY_SIGCHLD = r"""
import os, signal, sys
from siteops import process_supervision


def tree():
    try:
        process_supervision.process_tree().close()
    except process_supervision.ProcessSupervisionError as error:
        return str(error)
    return "supervised"


def call():
    try:
        return str(process_supervision.run(
            [sys.executable, "-c", "raise SystemExit(3)"],
            timeout=60, env=None, stdout_limit=1024, stderr_limit=1024, tool="Azure CLI",
        ).returncode)
    except process_supervision.ProcessSupervisionError as error:
        return str(error)


def reap(signum, frame):
    # Such as an embedding program's handler, which would take the launcher's exit status first.
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass


signal.signal(signal.SIGCHLD, signal.SIG_IGN)
outcomes = [tree(), call(), str(len(process_supervision._TREES._entries))]
signal.signal(signal.SIGCHLD, reap)
outcomes += [tree(), call(), str(len(process_supervision._TREES._entries))]
signal.signal(signal.SIGCHLD, signal.SIG_DFL)
outcomes += [tree(), call()]
print("\n".join(outcomes))
"""


@pytest.mark.skipif(not hasattr(signal, "SIGCHLD"), reason="POSIX SIGCHLD")
def test_a_process_tree_is_refused_unless_sigchld_has_its_default_action():
    root = Path(__file__).resolve().parents[1]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root), *site.getsitepackages()])}
    completed = subprocess.run(
        [PYTHON, "-c", TREES_BY_SIGCHLD], env=environment, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=120,
    )

    refusal = (
        "Site Ops cannot supervise {} while SIGCHLD is ignored or has a handler, because either can "
        "discard its exit status. Set SIGCHLD to its default action first."
    )
    refused = [refusal.format("a process"), refusal.format("Azure CLI"), "0"]
    assert completed.stdout.splitlines() == [*refused, *refused, "supervised", "3"], completed.stderr


def test_a_process_tree_is_refused_under_a_sigchld_handler_installed_outside_python(monkeypatch, trees):
    # `signal.getsignal` reports such a handler, such as an embedding program's, as None.
    without_python = SimpleNamespace(
        **{**vars(signal), "SIGCHLD": getattr(signal, "SIGCHLD", 17), "getsignal": lambda signum: None},
    )
    monkeypatch.setattr(process_supervision, "signal", without_python)
    with pytest.raises(process_supervision.ProcessSupervisionError, match="SIGCHLD is ignored or has a handler"):
        process_supervision.process_tree()
    assert trees._entries == {}
