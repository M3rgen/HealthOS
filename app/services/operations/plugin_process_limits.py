"""Own worker exit status on the host and install process limits in the child."""

import asyncio
import ctypes
import logging
import os
import select
import signal
import subprocess
import sys
import threading
from contextlib import closing
from typing import Never

from app.core.plugin_wire import LimitDiagnostic, Payload

if sys.platform != "win32":  # POSIX-only; Windows hosts still import the app (installer tests)
    import resource

MAX_ADDRESS_SPACE = 768 * 1024**2
MAX_FILES = 64
LIMIT_EXIT = 75
PROTOCOL_EXIT = 76
START_FAILED_EXIT = 77

_log = logging.getLogger(__name__)
_LIBC = ctypes.CDLL(None, use_errno=True)
# C11 _Exit ends the child without waiting on Python cleanup or plugin threads.
_EXIT = _LIBC._Exit
_EXIT.argtypes = (ctypes.c_int,)
_EXIT.restype = None


class WorkerChild:
    """A Popen whose exit status is collected only by the owning event loop."""

    def __init__(self, command: tuple[str, ...], peer_fd: int, workspace: str) -> None:
        # Linux parent-death notification is bound to the spawning thread.
        self._process = subprocess.Popen(
            command,
            pass_fds=(peer_fd,),
            close_fds=True,
            cwd=workspace,
            env={"LC_ALL": "C.UTF-8", "TZ": "UTC"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    @property
    def pid(self) -> int:
        return self._process.pid

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    def kill(self) -> None:
        # Only wait() reaps, on this same loop. An unreaped child still owns its PID.
        if self.returncode is None:
            os.kill(self.pid, signal.SIGKILL)

    async def wait(self) -> int:
        status = self._process.poll()
        if status is not None:
            return status
        try:
            await _wait_exit_notification(self.pid)
        except OSError as error:
            # An unavailable notification (e.g. seccomp) must not prevent reaping.
            _log.debug("Worker exit notification unavailable (errno %s)", error.errno)
        # Without a kernel notification there is no event to await.
        while (status := self._process.poll()) is None:  # noqa: ASYNC110
            await asyncio.sleep(0.025)
        return status


async def _wait_exit_notification(pid: int) -> None:
    if sys.platform == "darwin":
        with closing(select.kqueue()) as queue:
            watch = select.kevent(
                pid,
                filter=select.KQ_FILTER_PROC,
                flags=select.KQ_EV_ADD,
                fflags=select.KQ_NOTE_EXIT,
            )
            queue.control([watch], 0, 0)
            await _wait_readable(queue.fileno())
    elif hasattr(os, "pidfd_open"):
        fd = os.pidfd_open(pid)
        try:
            await _wait_readable(fd)
        finally:
            os.close(fd)


async def _wait_readable(fd: int) -> None:
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    loop.add_reader(fd, ready.set)
    try:
        await ready.wait()
    finally:
        loop.remove_reader(fd)


def exit_worker(status: int) -> Never:
    _EXIT(status)
    raise SystemExit(status)


def watch_parent_socket(fd: int) -> None:
    """Observe parent EOF on macOS even when Python callbacks occupy the event loop."""
    if sys.platform != "darwin":
        raise RuntimeError("kqueue parent watch is macOS-only")

    def watch() -> None:
        with closing(select.kqueue()) as queue:
            registration = select.kevent(
                fd, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR
            )
            try:
                events = queue.control([registration], 1)
                while events and not (events[0].flags & select.KQ_EV_EOF):
                    events = queue.control(None, 1)
            except OSError:
                return  # The worker's own channel can still observe EOF.
            if events:
                exit_worker(0)

    threading.Thread(target=watch, daemon=True).start()


def bind_worker_parent(expected_parent: int) -> None:
    """Install the Linux kernel notification, including the exec-to-prctl race."""
    if sys.platform == "linux":
        if _LIBC.prctl(1, int(signal.SIGKILL), 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
            exit_worker(START_FAILED_EXIT)
    if os.getppid() != expected_parent:
        exit_worker(START_FAILED_EXIT)


def _lower_limit(which: int, ceiling: int) -> int:
    soft, hard = resource.getrlimit(which)
    effective = min(limit for limit in (soft, hard, ceiling) if limit != resource.RLIM_INFINITY)
    resource.setrlimit(which, (effective, effective))
    return effective


def _adjust_oom_score() -> LimitDiagnostic | None:
    try:
        with open("/proc/self/oom_score_adj", encoding="ascii") as score:
            previous = int(score.read())
        if previous < 800:
            with open("/proc/self/oom_score_adj", "w", encoding="ascii") as score:
                score.write("800")
        with open("/proc/self/oom_score_adj", encoding="ascii") as score:
            if int(score.read()) < max(previous, 800):
                return LimitDiagnostic.OOM_ADJUSTMENT_UNAVAILABLE
    except (OSError, ValueError):
        return LimitDiagnostic.OOM_ADJUSTMENT_UNAVAILABLE
    return None


def apply_worker_limits() -> Payload:
    os.umask(0o077)
    linux = sys.platform == "linux"
    try:
        address_space = _lower_limit(resource.RLIMIT_AS, MAX_ADDRESS_SPACE) if linux else None
        files = _lower_limit(resource.RLIMIT_NOFILE, MAX_FILES)
        core = _lower_limit(resource.RLIMIT_CORE, 0)
        nice = os.nice(10)
    except (OSError, ValueError):
        exit_worker(LIMIT_EXIT)
    diagnostic = _adjust_oom_score() if linux else None
    return {
        "address_space": address_space,
        "files": files,
        "core": core,
        "nice": nice,
        "diagnostic": diagnostic.value if diagnostic else None,
    }
