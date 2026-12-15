# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Run a local tool so that its whole process tree stops with the call.

A launcher such as `az.cmd` starts the program that does the work, so ending
only the launcher can leave that program running and holding the output
pipes. Each process here starts in its own supervised tree: a Windows job
object, which holds every process the tool starts, or on other platforms a new
session whose process group holds them unless one moves to another group. A
call ends only after Site Ops has stopped every process in the tree, whether
the tool completed, reached its deadline, exceeded an output limit or was
interrupted. When Site Ops cannot confirm that, the call raises
`ProcessSupervisionError`, unless an interrupt is already propagating. The new
tree also keeps a terminal's Ctrl+C from reaching the tool, so the caller
decides when it stops. For the same reason a signal sent to Site Ops' process
group does not reach the tool either, so a termination handler calls
`stop_every_tree` to end every tree, on any thread.
"""

from __future__ import annotations

import ctypes
import errno
import os
import signal
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache, partial
from itertools import repeat
from types import FrameType
from typing import Any

from siteops.process_args import prepare_process_args
from siteops.process_capture import BoundedCapture

# How long stopping a tree may take before its end counts as unconfirmed.
STOP_SECONDS = 2.0
# Every text caller runs Azure CLI. ARM limits a template and a parameter file
# to 4 MB each, and a deployment to 800 resources and 64 outputs, so a
# deployment record or its operation list normally takes a few megabytes. The
# bound leaves wide room above that, and a tool that writes past it fails the
# call clearly rather than growing memory without limit.
TEXT_OUTPUT_LIMIT_BYTES = 64 * 1024 * 1024
# Stdin carries a short request, such as an ARM URL, never a document.
INPUT_LIMIT_BYTES = 8 * 1024
# What a stopped tree covers, as messages state it.
TREE_SCOPE = "every process it started" if os.name == "nt" else "every process in its process group"
_MIB = 1024 * 1024
_POLL_SECONDS = 0.01
_CREATE_SUSPENDED = 0x00000004
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x00001000
# What a stop needs of each process it waits for: to wait for it, and to ask whether it is in the job.
_MEMBER_ACCESS = _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION
_ERROR_INVALID_PARAMETER = 87
_WAIT_OBJECT_0 = 0


class ProcessSupervisionError(subprocess.SubprocessError):
    """Site Ops could not supervise a process tree or confirm that it stopped."""


class DeadlinePassed(Exception):
    """The deadline passed before a suspended launcher was allowed to run."""


class ProcessStartError(OSError):
    """The operating system did not start the process."""


class OutputLimitError(subprocess.SubprocessError):
    """A process wrote more than its caller reads. Its tree has stopped."""

    def __init__(self, tool: str, stream: str, limit: int):
        self.stream = stream
        self.limit = limit
        size = f"{limit // _MIB} MiB" if limit % _MIB == 0 else f"{limit} bytes"
        super().__init__(
            f"Site Ops stopped {tool} and {TREE_SCOPE} because it wrote "
            f"more than {size} to {stream}."
        )


def _owned_group(process: subprocess.Popen[Any]) -> int | None:
    # A process Site Ops starts leads its own group, so its ID is never 0 or 1.
    # Any other value would signal processes this call does not own.
    group = process.pid
    return group if type(group) is int and group > 1 else None


class PosixProcessGroup:
    """Supervise a process that leads a new session, with every process in its group.

    The guarantee covers the process group. A descendant that moves itself to
    another group or session is outside it. The group is signalled only while
    the launcher is this process's unreaped child, because until then its
    process ID, and so the group ID, cannot name another process. That needs
    SIGCHLD at its default action, so `process_tree` refuses otherwise.
    Where `os.waitid` exists, SIGCHLD ignored, or given a handler that reaps
    the launcher, after a tree starts leaves the group unsignalled: the
    tree's stop is then unconfirmed while a process remains in the group,
    and the launcher's exit status can read 0. One lock covers each signal
    and the reap, so a termination on another thread cannot signal between
    them. Without `os.waitid`, as on macOS with Python 3.12 or earlier, the
    launcher's exit is seen by reaping it, as before, so a signal can still
    reach a group that took the ID in that moment, or after such a handler
    reaped the launcher.
    """

    def __init__(self) -> None:
        # Reentrant, since a termination handler can run on the thread that holds it.
        self._lock = threading.RLock()
        self._reaped = False

    @staticmethod
    def popen_options() -> dict[str, Any]:
        return {"start_new_session": True}

    def assign_and_resume(
        self,
        process: subprocess.Popen[Any],
        deadline: float | None = None,
        *,
        interrupted: Callable[[], bool] | None = None,
    ) -> None:
        # The process runs from its start, so there is no resume to hold back.
        _TREES.enter(self, process)

    def launcher_exited(self, process: subprocess.Popen[Any]) -> bool:
        """Whether the launcher exited, without reaping it where `os.waitid` exists."""
        if process.returncode is not None:
            return True
        if not hasattr(os, "waitid"):
            return process.poll() is not None
        try:
            return os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None
        except ChildProcessError:
            return True

    def wait_for_launcher(self, process: subprocess.Popen[Any], timeout: float) -> None:
        """Wait up to `timeout` seconds for the launcher to exit, without reaping it."""
        deadline = time.monotonic() + timeout
        while not self.launcher_exited(process):
            if not _pause_until(deadline):
                raise subprocess.TimeoutExpired(process.args, timeout)

    def _signalable(self, process: subprocess.Popen[Any]) -> bool:
        """Whether the launcher's ID still names its group. Call it with the lock held."""
        if not hasattr(os, "waitid"):
            return not self._reaped
        if process.returncode is not None:
            return False
        try:
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            # Something else reaped it, so its ID may already name another process.
            return False
        return True

    def ask_to_stop(self, process: subprocess.Popen[Any]) -> bool:
        """Send the group SIGTERM without waiting, and return whether it was sent.

        The group is the launcher's process ID. As for `kill`, the signal
        goes under the lock that covers Site Ops' own reap, and where
        `os.waitid` exists only while the launcher is unreaped, so nothing is
        sent once something else reaped it. Anything that reaps the launcher
        between that check and the signal, such as a SIGCHLD handler, can
        still let SIGTERM reach a group that took the ID.
        """
        group = _owned_group(process)
        if group is None:
            return False
        with self._lock:
            if not self._signalable(process):
                return False
            os.killpg(group, signal.SIGTERM)
        return True

    def kill(self, process: subprocess.Popen[Any]) -> bool:
        """Send the group SIGKILL without waiting. Returns whether the group got it or was gone."""
        group = _owned_group(process)
        if group is None:
            return False
        with self._lock:
            if not self._signalable(process):
                return False
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except OSError:
                return False
        return True

    def stop(self, process: subprocess.Popen[Any]) -> None:
        group = _owned_group(process)
        if group is None:
            raise ProcessSupervisionError(_unconfirmed("the process"))
        deadline = time.monotonic() + STOP_SECONDS
        with self._lock:
            signalled = self._signalable(process)
            if signalled:
                try:
                    os.killpg(group, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except OSError:
                    raise ProcessSupervisionError(_unconfirmed("the process")) from None
        if signalled:
            # Until the launcher is reaped, its ID still names this group.
            while not self.launcher_exited(process) or _live_member_in_proc(group):
                if not _pause_until(deadline):
                    raise ProcessSupervisionError(_unconfirmed("the process"))
            with self._lock:
                try:
                    process.wait(timeout=max(0.0, deadline - time.monotonic()))
                except (OSError, subprocess.TimeoutExpired):
                    raise ProcessSupervisionError(_unconfirmed("the process")) from None
                self._reaped = True
        # A launcher reaped earlier no longer reserves the group ID, so the group
        # gets no signal then, only this check that no member is left.
        while _live_member(group):
            if not _pause_until(deadline):
                raise ProcessSupervisionError(_unconfirmed("the process"))

    def close(self) -> None:
        _TREES.leave(self)


def _pause_until(deadline: float) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return False
    time.sleep(min(_POLL_SECONDS, remaining))
    return True


def _live_member_in_proc(group: int) -> bool | None:
    """Whether /proc lists a member of `group` that is not a zombie, or None without /proc.

    A zombie does not count, since a container's first process may never
    reap one.
    """
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as stream:
                fields = stream.read().rpartition(b")")[2].split()
        except OSError:
            continue
        if len(fields) > 2 and fields[2] == str(group).encode() and fields[0] not in (b"Z", b"X"):
            return True
    return False


def _live_member(group: int) -> bool:
    """Whether a member of `group` may remain. Without /proc a signal 0 answers, and a zombie counts."""
    listed = _live_member_in_proc(group)
    if listed is not None:
        return listed
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return False
    except OSError:
        pass
    return True


class JobAccounting(ctypes.Structure):
    _fields_ = [
        ("total_user_time", ctypes.c_int64),
        ("total_kernel_time", ctypes.c_int64),
        ("period_user_time", ctypes.c_int64),
        ("period_kernel_time", ctypes.c_int64),
        ("total_page_faults", ctypes.c_uint32),
        ("total_processes", ctypes.c_uint32),
        ("active_processes", ctypes.c_uint32),
        ("total_terminated_processes", ctypes.c_uint32),
    ]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("per_process_user_time", ctypes.c_int64),
        ("per_job_user_time", ctypes.c_int64),
        ("limit_flags", wintypes.DWORD),
        ("min_working_set", ctypes.c_size_t),
        ("max_working_set", ctypes.c_size_t),
        ("active_process_limit", wintypes.DWORD),
        ("affinity", ctypes.c_size_t),
        ("priority_class", wintypes.DWORD),
        ("scheduling_class", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        (name, ctypes.c_uint64)
        for name in (
            "read_operations",
            "write_operations",
            "other_operations",
            "read_bytes",
            "write_bytes",
            "other_bytes",
        )
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("basic_limits", _BasicLimits),
        ("io_counters", _IoCounters),
        ("process_memory_limit", ctypes.c_size_t),
        ("job_memory_limit", ctypes.c_size_t),
        ("peak_process_memory_used", ctypes.c_size_t),
        ("peak_job_memory_used", ctypes.c_size_t),
    ]


class _ThreadEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("usage", wintypes.DWORD),
        ("thread_id", wintypes.DWORD),
        ("owner_id", wintypes.DWORD),
        ("base_priority", wintypes.LONG),
        ("delta_priority", wintypes.LONG),
        ("flags", wintypes.DWORD),
    ]


class _ProcessIds(ctypes.Structure):
    # Room for far more processes than an Azure CLI call runs at once.
    _fields_ = [
        ("assigned", wintypes.DWORD),
        ("listed", wintypes.DWORD),
        ("ids", ctypes.c_size_t * 256),
    ]


@lru_cache(maxsize=1)
def _kernel32() -> Any:
    """Load the job and thread declarations once, since every Azure CLI call uses them."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    entry = ctypes.POINTER(_ThreadEntry)
    for function, arguments, result in (
        (kernel.CreateJobObjectW, [wintypes.LPVOID, wintypes.LPCWSTR], wintypes.HANDLE),
        (kernel.SetInformationJobObject, [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD],
         wintypes.BOOL),
        (kernel.AssignProcessToJobObject, [wintypes.HANDLE, wintypes.HANDLE], wintypes.BOOL),
        (kernel.QueryInformationJobObject,
         [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)],
         wintypes.BOOL),
        (kernel.TerminateJobObject, [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL),
        (kernel.CloseHandle, [wintypes.HANDLE], wintypes.BOOL),
        (kernel.CreateToolhelp32Snapshot, [wintypes.DWORD, wintypes.DWORD], wintypes.HANDLE),
        (kernel.Thread32First, [wintypes.HANDLE, entry], wintypes.BOOL),
        (kernel.Thread32Next, [wintypes.HANDLE, entry], wintypes.BOOL),
        (kernel.OpenThread, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        (kernel.ResumeThread, [wintypes.HANDLE], wintypes.DWORD),
        (kernel.OpenProcess, [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE),
        (kernel.IsProcessInJob, [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)], wintypes.BOOL),
        (kernel.WaitForSingleObject, [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD),
    ):
        function.argtypes = arguments
        function.restype = result
    return kernel


class WindowsJob:
    """Start the launcher suspended, then supervise it and its children as one job.

    The launcher also starts in a new process group, which keeps Ctrl+C from
    the console away from the tree and lets a caller send CTRL_BREAK_EVENT to
    it. Closing the job ends any process still in it.
    """

    def __init__(self) -> None:
        # Handles a stop opened to the job's processes. The job owns each from the moment it opens,
        # so an interrupt anywhere in the stop leaves none open once the stop or `close` ends.
        self._members: list[int] = []
        self._kernel = kernel = _kernel32()
        self._handle = kernel.CreateJobObjectW(None, None)
        if not self._handle:
            raise ProcessSupervisionError(_unsupervised("the process"))
        self._assigned = False
        limits = _ExtendedLimits()
        limits.basic_limits.limit_flags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(
            self._handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            self.close()
            raise ProcessSupervisionError(_unsupervised("the process"))

    @staticmethod
    def popen_options() -> dict[str, Any]:
        return {"creationflags": _CREATE_SUSPENDED | _CREATE_NEW_PROCESS_GROUP}

    def assign_and_resume(
        self,
        process: subprocess.Popen[Any],
        deadline: float | None = None,
        *,
        interrupted: Callable[[], bool] | None = None,
    ) -> None:
        """Place the suspended launcher in the job, then let it run unless it must not.

        Raises `DeadlinePassed` once `deadline` has passed, `KeyboardInterrupt`
        once `interrupted()` is true, and `ProcessSupervisionError` once Site
        Ops is stopping, with the launcher still suspended in the job, for the
        caller to stop.
        """
        if not self._kernel.AssignProcessToJobObject(self._handle, process._handle):
            raise ProcessSupervisionError(_unsupervised("the process"))
        self._assigned = True
        kernel = self._kernel
        snapshot = kernel.CreateToolhelp32Snapshot(0x00000004, 0)
        if snapshot in (None, ctypes.c_void_p(-1).value):
            raise ProcessSupervisionError(_unsupervised("the process"))
        threads = []
        try:
            entry = _ThreadEntry()
            entry.size = ctypes.sizeof(entry)
            if not kernel.Thread32First(snapshot, ctypes.byref(entry)):
                raise ProcessSupervisionError(_unsupervised("the process"))
            while True:
                if entry.owner_id == process.pid:
                    threads.append(entry.thread_id)
                if not kernel.Thread32Next(snapshot, ctypes.byref(entry)):
                    break
        finally:
            kernel.CloseHandle(snapshot)
        if not threads:
            raise ProcessSupervisionError(_unsupervised("the process"))
        for thread_id in threads:
            thread = kernel.OpenThread(0x0002, False, thread_id)
            if not thread:
                raise ProcessSupervisionError(_unsupervised("the process"))
            try:
                # Checked last before the resume, so a launcher whose deadline
                # passed, or whose call was interrupted, while Site Ops prepared
                # it never runs.
                if deadline is not None and time.monotonic() >= deadline:
                    raise DeadlinePassed()
                if interrupted is not None and interrupted():
                    raise KeyboardInterrupt
                if _TREES.stopping:
                    raise ProcessSupervisionError("Site Ops is stopping, so it did not let the process run.")
                if kernel.ResumeThread(thread) == 0xFFFFFFFF:
                    raise ProcessSupervisionError(_unsupervised("the process"))
            finally:
                kernel.CloseHandle(thread)
        _TREES.enter(self, process)

    def launcher_exited(self, process: subprocess.Popen[Any]) -> bool:
        # A Windows process ID stays reserved while Site Ops holds the process handle.
        return process.poll() is not None

    def wait_for_launcher(self, process: subprocess.Popen[Any], timeout: float) -> None:
        process.wait(timeout=timeout)

    def ask_to_stop(self, process: subprocess.Popen[Any]) -> bool:
        """Send the launcher's process group CTRL_BREAK_EVENT without waiting, and return True.

        The launcher's ID names that group while Site Ops holds its handle.
        """
        process.send_signal(signal.CTRL_BREAK_EVENT)
        return True

    def _accounting(self) -> JobAccounting:
        accounting = JobAccounting()
        if not self._kernel.QueryInformationJobObject(
            self._handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None
        ):
            raise ProcessSupervisionError(_unconfirmed("the process"))
        return accounting

    def is_done(self, process: subprocess.Popen[Any]) -> bool:
        # A job handle does not signal when its processes exit normally.
        return self._accounting().active_processes == 0

    def _open_members(self) -> tuple[list[int], int]:
        """Open every process in the job, and return those to wait for with the job's count of processes so far.

        The handles stay the job's, in `_members`, and the caller closes them. The count is the same
        before and after the list, so no process joined while it was read.
        """
        kernel = self._kernel
        for _ in range(3):
            total = self._accounting().total_processes
            listed = _ProcessIds()
            if not kernel.QueryInformationJobObject(
                self._handle, 3, ctypes.byref(listed), ctypes.sizeof(listed), None
            ) or listed.listed < listed.assigned:
                raise ProcessSupervisionError(_unconfirmed("the process"))
            waits: list[int] = []
            for pid in listed.ids[: listed.listed]:
                # The open and the store run in C, with no bytecode between them where an interrupt could fall.
                self._members.extend(map(partial(kernel.OpenProcess, _MEMBER_ACCESS, False), (pid,)))
                handle = self._members[-1]
                if not handle:
                    error = ctypes.get_last_error()
                    self._members.pop()
                    if error == _ERROR_INVALID_PARAMETER:
                        # It ended, and its ID names no process.
                        continue
                    raise ProcessSupervisionError(_unconfirmed("the process"))
                member = wintypes.BOOL()
                if not kernel.IsProcessInJob(handle, self._handle, ctypes.byref(member)):
                    raise ProcessSupervisionError(_unconfirmed("the process"))
                # A process outside the job has the listed one's ID, so that one ended. Its handle only closes.
                if member.value:
                    waits.append(handle)
            if self._accounting().total_processes == total:
                return waits, total
            self._close_members()
        raise ProcessSupervisionError(_unconfirmed("the process"))

    def _close_members(self) -> None:
        # Each handle leaves the list and closes in one C loop, so an interrupt cannot leave it open or
        # in the list to close twice.
        members = self._members
        if members:
            deque(map(self._kernel.CloseHandle, map(members.pop, repeat(-1, len(members)))), maxlen=0)

    def _ended(self, members: list[int], deadline: float) -> bool:
        """Whether every process in `members` ends by `deadline`."""
        for handle in members:
            remaining = max(0, int((deadline - time.monotonic()) * 1000))
            if self._kernel.WaitForSingleObject(handle, remaining) != _WAIT_OBJECT_0:
                return False
        return True

    def kill(self, process: subprocess.Popen[Any]) -> bool:
        """End every process in the job without waiting. Returns whether Windows accepted that.

        The job then lists none of the processes it ends, so a later `stop` has none to wait for and
        confirms only that the job has no active process. Only a termination kills a job, and a call
        that a termination ended reports that Site Ops ended its tool, whatever its stop confirmed.
        """
        return bool(self._handle and self._assigned and self._kernel.TerminateJobObject(self._handle, 1))

    def stop(self, process: subprocess.Popen[Any]) -> None:
        """End every process in the job, and return once each has ended.

        The job stops counting a process as soon as its termination is asked
        for, while the process can still finish a system call it began, such
        as a write. So the stop opens every process before it ends them and
        waits for each. The list, the termination and the waits share one
        deadline, `STOP_SECONDS` from the start of the stop, and the job is
        ended even when the list took all of it. The stop raises
        `ProcessSupervisionError` when it cannot confirm that each ended.
        """
        if not self._assigned:
            # The launcher is still suspended, so no child can have been created.
            try:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=STOP_SECONDS)
            except (OSError, subprocess.TimeoutExpired):
                raise ProcessSupervisionError(_unconfirmed("the process")) from None
            return
        deadline = time.monotonic() + STOP_SECONDS
        query_failed = False
        members: list[int] = []
        total: int | None = None
        # From before the list, so the handles it opens are closed however the stop ends.
        try:
            try:
                done = self.is_done(process)
                if not done:
                    members, total = self._open_members()
            except ProcessSupervisionError:
                done = False
                query_failed = True
            termination_failed = not done and not self._kernel.TerminateJobObject(self._handle, 1)
            while True:
                try:
                    accounting = self._accounting()
                except ProcessSupervisionError:
                    accounting = None
                    query_failed = True
                done = accounting is not None and accounting.active_processes == 0
                if done and process.poll() is not None:
                    try:
                        process.wait(timeout=max(0, deadline - time.monotonic()))
                    except (OSError, subprocess.TimeoutExpired):
                        raise ProcessSupervisionError(_unconfirmed("the process")) from None
                    # With no process left in the job, none can join it, so this count is final. A
                    # process that joined after the list is not among those the stop waited for.
                    joined = total is not None and accounting.total_processes != total
                    ended = self._ended(members, deadline)
                    if query_failed or termination_failed or joined or not ended:
                        raise ProcessSupervisionError(_unconfirmed("the process"))
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ProcessSupervisionError(_unconfirmed("the process"))
                time.sleep(min(_POLL_SECONDS, remaining))
        finally:
            self._close_members()

    def close(self) -> None:
        # Leave first, so a termination never ends this job through a closing handle.
        _TREES.leave(self)
        # Any handle a stop opened and an interrupt kept it from closing.
        self._close_members()
        if self._handle:
            self._kernel.CloseHandle(self._handle)
            self._handle = None


ProcessTree = WindowsJob | PosixProcessGroup


@dataclass
class _Entry:
    tree: ProcessTree
    thread: int
    process: subprocess.Popen[Any] | None = None


class _Trees:
    """Every tree of this process that is starting or running, so a termination can end them all.

    `process_tree` admits a tree before its process starts, the tree enters
    once its process runs in it and leaves when it closes. A termination
    therefore waits for starts already under way instead of missing them,
    and admits no tree after it.
    """

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._entries: dict[int, _Entry] = {}
        self.stopping = False
        # The thread a termination interrupted while it started a call, and
        # what releases it. Nothing sets it while Site Ops runs: the exit ends it.
        self._held: int | None = None
        self._released = threading.Event()

    def admit(self, tree: ProcessTree) -> None:
        with self._changed:
            if self.stopping:
                raise ProcessSupervisionError("Site Ops is stopping, so it starts no new process.")
            self._entries[id(tree)] = _Entry(tree, threading.get_ident())

    def enter(self, tree: ProcessTree, process: subprocess.Popen[Any]) -> None:
        with self._changed:
            entry = self._entries.get(id(tree))
            if entry is not None:
                entry.process = process
                self._changed.notify_all()
        self._hold_a_stopped_start()

    def leave(self, tree: ProcessTree) -> None:
        with self._changed:
            if self._entries.pop(id(tree), None) is not None:
                self._changed.notify_all()
        self._hold_a_stopped_start()

    def stop_after_start_on_this_thread(self) -> bool:
        """If this thread is starting a call, stop admitting trees and return True.

        That start then finishes, so a termination ends its tree with the
        rest, and this thread waits in `enter` or `leave` for the exit rather
        than return to a caller that could report a result first.
        """
        thread = threading.get_ident()
        with self._changed:
            if not any(entry.thread == thread and entry.process is None for entry in self._entries.values()):
                return False
            self.stopping = True
            self._held = thread
            return True

    def _hold_a_stopped_start(self) -> None:
        if self._held == threading.get_ident():
            self._released.wait()

    def stop_every_tree(self, wait: float) -> bool:
        deadline = time.monotonic() + wait
        ended = True
        killed: dict[int, _Entry] = {}

        def kill_running() -> None:
            nonlocal ended
            for key, entry in self._entries.items():
                if entry.process is not None and key not in killed:
                    killed[key] = entry
                    try:
                        ended = entry.tree.kill(entry.process) and ended
                    except Exception:
                        ended = False

        with self._changed:
            self.stopping = True
            # Under the lock, so no tree closes while it is being ended. Running
            # trees end first, so a start still under way does not delay them.
            kill_running()
            self._changed.wait_for(
                lambda: all(entry.process is not None for entry in self._entries.values()),
                timeout=max(0.0, deadline - time.monotonic()),
            )
            if any(entry.process is None for entry in self._entries.values()):
                ended = False
            kill_running()
        running = list(killed.values())
        # A delivered kill cannot be ignored, so this only gives the launchers
        # time to exit before Site Ops does. It does not reap a launcher, so the
        # call that runs it still owns its exit.
        while not all(_exited(entry) for entry in running):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(_POLL_SECONDS, remaining))
        return ended


def _exited(entry: _Entry) -> bool:
    if isinstance(entry.tree, PosixProcessGroup) and not hasattr(os, "waitid"):
        # Seeing the exit there reaps the launcher, which belongs to the call
        # that runs it and which a termination may have interrupted inside `wait`.
        return entry.process.returncode is not None
    try:
        return entry.tree.launcher_exited(entry.process)
    except Exception:
        return False


_TREES = _Trees()


def sigchld_ignored() -> bool:
    """Whether SIGCHLD is ignored, as a parent can leave it for Site Ops on POSIX.

    The kernel then reaps each child as it exits, so `subprocess` reads every
    exit status as 0 and a launcher's ID stops reserving its process group.
    """
    child_exit = getattr(signal, "SIGCHLD", None)
    return child_exit is not None and signal.getsignal(child_exit) is signal.SIG_IGN


def _sigchld_changed() -> bool:
    """Whether this platform has SIGCHLD and gives it any action but its default.

    Ignored, or with a handler that reaps the launcher, `subprocess` can read
    the launcher's exit status as 0, and its ID stops reserving its process
    group. A handler installed outside Python reads as None here. One that C
    code installs after Python starts is out of Python's view.
    """
    child_exit = getattr(signal, "SIGCHLD", None)
    return child_exit is not None and signal.getsignal(child_exit) is not signal.SIG_DFL


def _sigpipe_changed() -> bool:
    """Whether this platform has SIGPIPE and gives it any action but being ignored.

    Python ignores SIGPIPE when it starts, so a write to a pipe whose reader
    is gone raises `BrokenPipeError`. At its default action the same write
    would end Site Ops, and a handler would run in place of that error. A
    handler installed outside Python reads as None here.
    """
    broken_pipe = getattr(signal, "SIGPIPE", None)
    return broken_pipe is not None and signal.getsignal(broken_pipe) is not signal.SIG_IGN


def process_tree() -> ProcessTree:
    """Return a supervisor for one new process tree on this platform.

    Raises `ProcessSupervisionError` once `stop_every_tree` has run, and on
    POSIX unless SIGCHLD has its default action. Ignored, or with a handler
    that reaps the launcher, the launcher's exit status would read 0 and its
    process group could not be stopped. `siteops.cli.main` restores an
    inherited ignored SIGCHLD before any call. Where `os.waitid` exists,
    SIGCHLD ignored, or given a handler that reaps the launcher, after a tree
    starts leaves that tree's stop unconfirmed while a process remains in its
    group.
    """
    if _sigchld_changed():
        raise ProcessSupervisionError(_sigchld_refusal("a process"))
    tree = WindowsJob() if os.name == "nt" else PosixProcessGroup()
    try:
        _TREES.admit(tree)
    except ProcessSupervisionError:
        tree.close()
        raise
    return tree


def stop_every_tree(wait: float) -> bool:
    """End every supervised tree, and refuse to admit another one.

    For a termination signal: every running tree is ended at once, without
    waiting for its caller. A tree whose process is still starting on another
    thread gets up to `wait` seconds to start and is then ended too, and the
    launchers get the rest of `wait` to exit. Returns whether every start
    finished and the operating system accepted every end.
    """
    return _TREES.stop_every_tree(wait)


def stopping() -> bool:
    """Whether a termination has begun.

    A start checks this before it creates its process, so a start already past
    the check runs until the termination ends it.
    """
    return _TREES.stopping


def stop_after_start_on_this_thread() -> bool:
    """For a termination: whether this thread is between admitting a tree and starting its process.

    If it is, no tree starts from now on, and once that start finishes or
    fails this thread waits for the process to exit instead of returning.
    """
    return _TREES.stop_after_start_on_this_thread()


@dataclass(frozen=True)
class Completed:
    """The exit status and complete output of a process whose tree has stopped."""

    returncode: int
    stdout: bytes
    stderr: bytes


class _HeldInterrupts:
    """Ctrl+C on the main thread, recorded while a call owns its tree.

    Python's own SIGINT handler raises `KeyboardInterrupt` after any bytecode,
    including one inside a tree's stop before it signals the tree, and a POSIX
    tree that is then closed keeps running. The handler here only records the
    request, and the call acts on it where its stop cannot be cut short.
    """

    def __init__(self) -> None:
        self.requested = False
        self._previous: Any = None
        # Bound once, since each `self._record` is a new object and restore() compares identity.
        self._handler = self._record

    @classmethod
    def hold(cls) -> _HeldInterrupts | None:
        """Record SIGINT instead of raising it, where Python's own handler would raise it.

        Returns None and changes nothing off the main thread, or when another
        handler is installed, such as Site Ops' stop handler or an embedder's.
        """
        if threading.current_thread() is not threading.main_thread():
            return None
        if signal.getsignal(signal.SIGINT) is not signal.default_int_handler:
            return None
        held = cls()
        try:
            held._previous = signal.signal(signal.SIGINT, held._handler)
        except (OSError, ValueError):  # pragma: no cover - host restriction
            return None
        return held

    def _record(self, signum: int, frame: FrameType | None) -> None:
        self.requested = True

    def restore(self) -> None:
        """Restore the previous handler, unless another one was installed during the call."""
        if signal.getsignal(signal.SIGINT) is self._handler:
            signal.signal(signal.SIGINT, self._previous)

    def release(self) -> None:
        """Restore the previous handler, then raise an interrupt recorded meanwhile."""
        self.restore()
        if self.requested:
            raise KeyboardInterrupt


def run(
    argv: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None,
    stdout_limit: int,
    stderr_limit: int,
    tool: str = "the process",
    input: bytes | None = None,
) -> Completed:
    """Run `argv` with `input` or an empty stdin and bounded output, and stop its tree before returning.

    `timeout` counts from this call, so preparing and starting the process
    count against it. When it passes, the tree stops and `TimeoutExpired`
    carries the output read until then. Output past a limit raises
    `OutputLimitError`. Arguments that cannot be prepared raise what
    `prepare_process_args` raises, and a process the operating system does not
    start raises `ProcessStartError`. `ProcessSupervisionError` means Site Ops
    is stopping, the tree's end could not be confirmed or the tree could not
    be supervised, as on POSIX unless SIGCHLD has its default action. It
    replaces any other outcome except an interrupt, which propagates once the
    tree has been stopped or its stop has failed. `tool` names the program in
    messages.

    `input` must be bytes of at most `INPUT_LIMIT_BYTES`, else `ValueError`
    before anything starts. On POSIX, input also needs SIGPIPE ignored, as
    Python leaves it, else `ProcessSupervisionError` before anything starts. A
    thread writes it once the process runs, then closes stdin. The exit status
    and output decide the outcome even when the process exits or closes stdin
    before reading it all. A write that fails for any other reason raises
    `ProcessSupervisionError`, whether it fails while the process runs or
    while the stop waits for the writer after the process exited. An
    interrupt, an unconfirmed stop or Site Ops stopping still decides the
    outcome first, and so does a timeout or an output limit reached before
    the failure is seen.

    On the main thread, while Python's own SIGINT handler is installed, Ctrl+C
    is held from before the tree exists until it is stopped and closed. A
    request recorded before the start starts nothing. On Windows, one
    recorded before the launcher is resumed means it never runs: it ends
    still suspended. A POSIX process runs from its start, so one recorded
    during the start ends it right after. One recorded later ends the tree by
    the next poll. The call then restores the handler, unless another one was
    installed meanwhile, and raises `KeyboardInterrupt` in place of any other
    outcome.
    Any other SIGINT handler, such as Site Ops' stop handler during
    execution, stays in effect.
    """
    deadline = time.monotonic() + timeout
    if input is not None:
        if type(input) is not bytes or len(input) > INPUT_LIMIT_BYTES:
            raise ValueError("Process input must be bytes of at most 8 KiB.")
        if _sigpipe_changed():
            raise ProcessSupervisionError(_sigpipe_refusal(tool))
    prepared = prepare_process_args(argv)
    stdout, stderr = BoundedCapture.create(stdout_limit), BoundedCapture.create(stderr_limit)
    interrupts = _HeldInterrupts.hold()
    try:
        completed = _run_in_tree(
            prepared, argv, deadline=deadline, timeout=timeout, stdout=stdout, stderr=stderr,
            env=env, tool=tool, interrupts=interrupts, input=input,
        )
    except KeyboardInterrupt:
        if interrupts is not None:
            interrupts.restore()
        raise
    except BaseException:
        if interrupts is not None:
            # An interrupt held during the call replaces its other outcome.
            interrupts.release()
        raise
    if interrupts is not None:
        interrupts.release()
    return completed


def _run_in_tree(
    prepared: Sequence[str],
    argv: Sequence[str],
    *,
    deadline: float,
    timeout: float,
    stdout: BoundedCapture,
    stderr: BoundedCapture,
    env: Mapping[str, str] | None,
    tool: str,
    interrupts: _HeldInterrupts | None,
    input: bytes | None = None,
) -> Completed:
    try:
        tree = process_tree()
    except ProcessSupervisionError:
        if _TREES.stopping:
            message = f"Site Ops is stopping, so it did not start {tool}."
        elif _sigchld_changed():
            message = _sigchld_refusal(tool)
        else:
            message = _unsupervised(tool)
        raise ProcessSupervisionError(message) from None
    try:
        if time.monotonic() >= deadline:
            # Preparing the arguments used the whole time, so nothing starts.
            raise subprocess.TimeoutExpired(argv[0], timeout, output=b"", stderr=b"")

        def start() -> subprocess.Popen[bytes]:
            return subprocess.Popen(
                prepared,
                stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                bufsize=0,
                env=None if env is None else dict(env),
                **tree.popen_options(),
            )

        return _supervise(
            start, tree, deadline=deadline, timeout=timeout, command=argv[0],
            stdout=stdout, stderr=stderr, tool=tool, interrupts=interrupts, input=input,
        )
    finally:
        tree.close()


def _supervise(
    start: Callable[[], subprocess.Popen[bytes]],
    tree: ProcessTree,
    *,
    deadline: float,
    timeout: float,
    command: str,
    stdout: BoundedCapture,
    stderr: BoundedCapture,
    tool: str,
    interrupts: _HeldInterrupts | None = None,
    input: bytes | None = None,
) -> Completed:
    process: subprocess.Popen[bytes] | None = None
    # Each reader with the stream it owns. The loop below waits only for these.
    readers: list[tuple[threading.Thread, Any]] = []
    # The writer with the stream it owns. A process that leaves stdin unread
    # must not hold the call, so only the stop waits for it.
    writers: list[tuple[threading.Thread, Any]] = []
    write_failed = threading.Event()
    interrupted = timed_out = False

    def interrupt_if_requested() -> None:
        # Raised here, so the stop below runs with further Ctrl+C only recorded.
        if interrupts is not None and interrupts.requested:
            raise KeyboardInterrupt

    def check() -> None:
        for capture, stream in ((stdout, "standard output"), (stderr, "standard error")):
            if capture.exceeded.is_set():
                raise OutputLimitError(tool, stream, capture.limit)
        if stdout.failed.is_set() or stderr.failed.is_set():
            raise ProcessSupervisionError(f"Site Ops could not read the output of {tool}.")
        if write_failed.is_set():
            raise ProcessSupervisionError(_input_failed(tool))

    try:
        interrupt_if_requested()
        if _TREES.stopping:
            # A termination began after this tree was admitted. Its thread may
            # be held by the close below, and the exit ends Site Ops.
            raise ProcessSupervisionError(f"Site Ops is stopping, so it did not start {tool}.")
        # The process belongs to this call from the moment it exists, so every
        # exit below stops it, including one before it runs.
        try:
            process = start()
        except OSError as error:
            raise ProcessStartError(str(error)) from error
        # Before it joins its tree, so a suspended Windows launcher is ended without running.
        interrupt_if_requested()
        try:
            tree.assign_and_resume(
                process, deadline, interrupted=None if interrupts is None else lambda: interrupts.requested,
            )
        except DeadlinePassed:
            timed_out = True
        except ProcessSupervisionError:
            raise ProcessSupervisionError(
                f"Site Ops is stopping, so it did not let {tool} run." if _TREES.stopping else _unsupervised(tool)
            ) from None
        if process.stdout is None or process.stderr is None:
            raise ProcessSupervisionError(f"Site Ops could not read the output of {tool}.")
        if not timed_out:
            for capture, stream in ((stdout, process.stdout), (stderr, process.stderr)):
                reader = threading.Thread(target=_read_then_close, args=(capture, stream), daemon=True)
                # Tracked before it starts, since from then on it may own the stream.
                readers.append((reader, stream))
                try:
                    reader.start()
                except RuntimeError:
                    # No thread started, so the stream is not its own and the stop closes it.
                    readers.pop()
                    raise ProcessSupervisionError(f"Site Ops could not read the output of {tool}.") from None
            if input is not None:
                # After the resume and both readers, so the process runs and its output never blocks it.
                if process.stdin is None:
                    raise ProcessSupervisionError(_input_failed(tool))
                writer = threading.Thread(
                    target=_write_then_close, args=(input, process.stdin, write_failed), daemon=True,
                )
                writers.append((writer, process.stdin))
                try:
                    writer.start()
                except RuntimeError:
                    writers.pop()
                    raise ProcessSupervisionError(_input_failed(tool)) from None
        while not timed_out:
            interrupt_if_requested()
            check()
            now = time.monotonic()
            if now >= deadline:
                timed_out = True
                break
            # A child can outlive the launcher after closing its pipes. The
            # tree stops before this call returns.
            if all(not reader.is_alive() for reader, _ in readers) and tree.launcher_exited(process):
                break
            time.sleep(min(_POLL_SECONDS, deadline - now))
        if not timed_out:
            check()
    except BaseException as error:
        interrupted = not isinstance(error, Exception)
        raise
    finally:
        if process is not None and not _stop(process, tree, readers, writers) and not interrupted:
            raise ProcessSupervisionError(_unconfirmed(tool))
    if _TREES.stopping:
        # A termination ended this tree, so its exit status says nothing about the tool.
        raise ProcessSupervisionError(f"Site Ops is stopping, so it ended {tool}.")
    if timed_out:
        raise subprocess.TimeoutExpired(
            command, timeout, output=bytes(stdout.content), stderr=bytes(stderr.content),
        )
    # The writer can fail after the loop's last check, while the stop waits for it. The stop has
    # joined it by now, so the flag is final.
    if write_failed.is_set():
        raise ProcessSupervisionError(_input_failed(tool))
    if process.returncode is None:
        raise ProcessSupervisionError(f"Site Ops could not read the output of {tool}.")
    return Completed(process.returncode, bytes(stdout.content), bytes(stderr.content))


def _read_then_close(capture: BoundedCapture, stream: Any) -> None:
    # Only the reader closes its stream. Closing it from another thread can wait
    # for this read, which lasts as long as any process holds the pipe open.
    try:
        capture.read(stream)
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _write_then_close(data: bytes, stream: Any, failed: threading.Event) -> None:
    # Only the writer closes its stream, as only a reader closes its own. A
    # write to a pipe whose reader is gone ends quietly, as `subprocess` does:
    # Windows reports that as EINVAL. Any other failure sets `failed`.
    try:
        remaining = memoryview(data)
        while remaining:
            # An unbuffered pipe can accept part of a write.
            written = stream.write(remaining)
            if not written:
                failed.set()
                return
            remaining = remaining[written:]
    except BrokenPipeError:
        pass
    except OSError as error:
        if error.errno != errno.EINVAL:
            failed.set()
    except ValueError:
        failed.set()
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _stop(
    process: subprocess.Popen[bytes],
    tree: ProcessTree,
    readers: list[tuple[threading.Thread, Any]],
    writers: Sequence[tuple[threading.Thread, Any]] = (),
) -> bool:
    """Stop the tree, then wait a bounded time for its pipes to end. Return whether both are confirmed.

    A writer blocked on a pipe that a stopped process held ends with the tree.
    """
    confirmed = True
    owners = [*readers, *writers]
    try:
        tree.stop(process)
    except ProcessSupervisionError:
        confirmed = False
    finally:
        # Closing the job ends anything a failed stop left in it, which ends the pipes.
        tree.close()
        deadline = time.monotonic() + STOP_SECONDS
        for thread, _ in owners:
            try:
                thread.join(timeout=max(0.0, deadline - time.monotonic()))
            except RuntimeError:
                # An interrupt came before its start. It may still start, so its stream stays its own.
                pass
        for stream in (process.stdin, process.stdout, process.stderr):
            # No thread can use these, so closing them cannot wait. Each closes on
            # its own, and a failure replaces neither the outcome nor an interrupt.
            if stream is not None and all(stream is not owned for _, owned in owners):
                try:
                    stream.close()
                except OSError:
                    pass
    return confirmed and not any(thread.is_alive() for thread, _ in owners)


def decode_text(data: bytes) -> str:
    """Decode tool output as UTF-8 with universal newlines, as `subprocess.run(text=True)` does.

    A byte that is not UTF-8 becomes U+FFFD rather than failing the call.
    """
    return data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def run_text(
    argv: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None,
    tool: str,
    limit: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run `argv` as `run` does, and decode its output with `decode_text`.

    `limit` bounds each stream and defaults to `TEXT_OUTPUT_LIMIT_BYTES`. A
    timeout's `TimeoutExpired` carries decoded output too.
    """
    limit = TEXT_OUTPUT_LIMIT_BYTES if limit is None else limit
    try:
        completed = run(
            argv, timeout=timeout, env=env, stdout_limit=limit, stderr_limit=limit, tool=tool,
        )
    except subprocess.TimeoutExpired as error:
        error.output = decode_text(error.output or b"")
        error.stderr = decode_text(error.stderr or b"")
        raise
    return subprocess.CompletedProcess(
        list(argv), completed.returncode, decode_text(completed.stdout), decode_text(completed.stderr),
    )


def _sigchld_refusal(subject: str) -> str:
    return (
        f"Site Ops cannot supervise {subject} while SIGCHLD is ignored or has a handler, because "
        "either can discard its exit status. Set SIGCHLD to its default action first."
    )


def _sigpipe_refusal(tool: str) -> str:
    return (
        f"Site Ops cannot pass input to {tool} while SIGPIPE is not ignored, because a closed pipe "
        "would end Site Ops. Ignore SIGPIPE first."
    )


def _input_failed(tool: str) -> str:
    return f"Site Ops could not pass the input to {tool}."


def _unsupervised(tool: str) -> str:
    return f"Site Ops could not supervise {tool}, so it did not let it run."


def _unconfirmed(tool: str) -> str:
    return f"Site Ops could not confirm that {tool} and {TREE_SCOPE} stopped."
