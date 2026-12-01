"""A child process stand-in for code that stops a process and waits for it."""

import signal
import subprocess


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
