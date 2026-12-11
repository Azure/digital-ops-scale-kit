"""A child process stand-in for code that stops a process and waits for it."""

import io
import os
import signal
import subprocess
from types import SimpleNamespace

import pytest

from siteops import process_supervision

_POPEN = subprocess.Popen


class StubbornProcess:
    """A process that never finishes on its own and exits only on the stop requests it honors.

    `terminate` and a graceful signal record "stop", and `kill` or SIGKILL
    records "kill". A wait on the live process raises `TimeoutExpired` at once,
    as if its bound elapsed, and counts each wait without a bound, which a real
    process that ignores every request would never return from.
    """

    def __init__(self, honors, *, pid=None, stdout=None, stderr=None):
        self.honors, self.pid, self.stdout, self.stderr = honors, pid, stdout, stderr
        self.requests, self.unbounded_waits, self.returncode = [], 0, None

    def poll(self):
        return self.returncode

    def request(self, kind):
        self.requests.append(kind)
        if kind in self.honors:
            self.returncode = -9

    def terminate(self):
        self.request("stop")

    def kill(self):
        self.request("kill")

    def send_signal(self, signum):
        self.request("kill" if signum == getattr(signal, "SIGKILL", None) else "stop")

    def wait(self, timeout=None):
        if self.returncode is None:
            self.unbounded_waits += timeout is None
            raise subprocess.TimeoutExpired("stubborn process", timeout)
        return self.returncode


class _SupervisedDoubles:
    """Supervise a real process as production does, and a process double by its own kill and wait.

    A double has no operating system handle to place in a job or session, so
    stopping its tree ends the double alone, which is all a double can record.
    A job asks a double to stop as it asks a process, and a POSIX group sends
    a double SIGTERM itself.
    """

    def __init__(self, tree):
        self._tree = tree

    def popen_options(self):
        return self._tree.popen_options()

    def assign_and_resume(self, process, deadline=None, **options):
        if isinstance(process, _POPEN):
            self._tree.assign_and_resume(process, deadline, **options)

    def launcher_exited(self, process):
        return self._tree.launcher_exited(process) if isinstance(process, _POPEN) else process.poll() is not None

    def wait_for_launcher(self, process, timeout):
        if isinstance(process, _POPEN):
            self._tree.wait_for_launcher(process, timeout)
        else:
            process.wait(timeout=timeout)

    def ask_to_stop(self, process):
        # A job asks through the process itself, which a double records.
        if isinstance(process, _POPEN) or isinstance(self._tree, process_supervision.WindowsJob):
            return self._tree.ask_to_stop(process)
        process.send_signal(signal.SIGTERM)
        return True

    def is_done(self, process):
        return self._tree.is_done(process) if isinstance(process, _POPEN) else process.poll() is not None

    def stop(self, process):
        if isinstance(process, _POPEN):
            self._tree.stop(process)
            return
        if process.poll() is None:
            process.kill()
        try:
            process.wait(timeout=process_supervision.STOP_SECONDS)
        except subprocess.TimeoutExpired:
            raise process_supervision.ProcessSupervisionError("The process double did not stop.") from None

    def close(self):
        self._tree.close()


@pytest.fixture(autouse=True)
def supervised_process_doubles(monkeypatch):
    """Let a process double stand in wherever production supervises a process tree."""
    create = process_supervision.process_tree
    monkeypatch.setattr(process_supervision, "process_tree", lambda: _SupervisedDoubles(create()))


class PosixLauncher:
    """A launcher that leads its own process group, exits when the group is killed, and keeps its ID until reaped.

    `events` records each reap, by `poll` or `wait`, and each group signal, in order.
    """

    pid = 2**22 + 11

    def __init__(self):
        self.returncode, self.exited, self.events = None, False, []
        self.stdout = self.stderr = None

    def poll(self):
        self.events.append("reap")
        if self.exited:
            self.returncode = -9
        return self.returncode

    def wait(self, timeout=None):
        if not self.exited:
            raise subprocess.TimeoutExpired("launcher", timeout)
        return self.poll()


class PosixSystem:
    """The process calls of a POSIX system that the session supervisor makes, around one launcher.

    `members` maps each other process ID to its group and state, as /proc
    shows them. A kill ends every member of the group except `survivors`,
    and an ended member stays a zombie, as under a first process that never
    reaps. Without `proc` the system has no /proc, and without `waitid` no
    `os.waitid`, as on macOS with Python 3.12 or earlier. `reaped_elsewhere`
    makes the launcher a child that something other than Site Ops reaped.
    """

    def __init__(self, monkeypatch, launcher, members=None, *, proc=True, survivors=(), waitid=True):
        self.launcher, self.proc, self.survivors = launcher, proc, set(survivors)
        self.members = {pid: list(entry) for pid, entry in (members or {}).items()}
        self.signals, self.waitid_options = [], []
        self.refusal = None
        self.reaped_elsewhere = False
        names = {**vars(os), "name": "posix", "killpg": self.killpg, "listdir": self.listdir}
        if waitid:
            names.update(waitid=self.waitid, P_PID=1, WEXITED=4, WNOHANG=1, WNOWAIT=0x01000000)
        else:
            names.pop("waitid", None)
        namespace = SimpleNamespace(**names)
        # Replaces only the supervisor's names, never the shared modules.
        monkeypatch.setattr(process_supervision, "os", namespace)
        monkeypatch.setattr(process_supervision, "open", self.open, raising=False)
        monkeypatch.setattr(process_supervision.signal, "SIGKILL", 9, raising=False)

    def killpg(self, group, signum):
        self.launcher.events.append(("killpg", signum))
        self.signals.append((group, signum))
        if self.refusal is not None:
            raise self.refusal
        in_group = [pid for pid, (member_group, _) in self.members.items() if member_group == group]
        if signum == 0:
            if in_group or (group == self.launcher.pid and self._unreaped()):
                return
            raise ProcessLookupError(3, "No such process")
        if group == self.launcher.pid:
            self.launcher.exited = True
        for pid in in_group:
            if pid not in self.survivors:
                self.members[pid][1] = "Z"

    def _unreaped(self):
        return self.launcher.returncode is None and not self.reaped_elsewhere

    def waitid(self, _idtype, pid, options):
        self.waitid_options.append(options)
        if pid != self.launcher.pid or self.reaped_elsewhere:
            raise ChildProcessError(10, "No child processes")
        return SimpleNamespace(si_pid=pid) if self.launcher.exited else None

    def listdir(self, path):
        if not self.proc or path != "/proc":
            raise FileNotFoundError(2, "No such file or directory", path)
        listed = [*self.members, *([self.launcher.pid] if self._unreaped() else [])]
        return [*map(str, listed), "self"]

    def open(self, path, mode="r"):
        pid = int(path.split("/")[2])
        if pid == self.launcher.pid:
            group, state = pid, "Z" if self.launcher.exited else "S"
        else:
            group, state = self.members[pid]
        # A command name can hold spaces and parentheses.
        return io.BytesIO(f"{pid} (a) b) {state} 1 {group} {group} 0".encode())
