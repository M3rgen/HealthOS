"""Worker-side limit installation and exit handling, with process-wide calls replaced.

The real functions would lower this test process's own limits, niceness or OOM score,
so every operating-system call is substituted and only the decisions are checked.
"""

import asyncio
import io
import os
import sys
from types import SimpleNamespace

import pytest

from app.core.plugin_wire import LimitDiagnostic
from app.services.operations import plugin_process_limits as limits

INFINITY = limits.resource.RLIM_INFINITY


@pytest.fixture
def exits(monkeypatch):
    statuses = []
    monkeypatch.setattr(limits, "_EXIT", statuses.append)
    return statuses


@pytest.fixture
def rlimits(monkeypatch):
    current = {}
    installed = []

    def getrlimit(which):
        return current[which]

    def setrlimit(which, pair):
        installed.append((which, pair))
        current[which] = pair

    monkeypatch.setattr(limits.resource, "getrlimit", getrlimit)
    monkeypatch.setattr(limits.resource, "setrlimit", setrlimit)
    return current, installed


class OomScore:
    """A /proc/self/oom_score_adj stand-in that may refuse the write."""

    def __init__(self, value, *, accepts=True, readable=True):
        self.value = value
        self.accepts = accepts
        self.readable = readable
        self.writes = []

    def open(self, path, mode="r", encoding=None):
        assert path == "/proc/self/oom_score_adj"
        if not self.readable:
            raise FileNotFoundError(path)
        score = self

        class Handle(io.StringIO):
            def __exit__(self, *error):
                if mode == "w":
                    score.writes.append(self.getvalue())
                    if score.accepts:
                        score.value = self.getvalue()
                return super().__exit__(*error)

        return Handle("" if mode == "w" else self.value)


def test_exit_worker_ends_with_the_given_status(exits):
    with pytest.raises(SystemExit) as ended:
        limits.exit_worker(limits.PROTOCOL_EXIT)
    assert ended.value.code == limits.PROTOCOL_EXIT
    assert exits == [limits.PROTOCOL_EXIT]


@pytest.mark.parametrize(
    ("soft", "hard", "ceiling", "expected"),
    [
        (INFINITY, INFINITY, 64, 64),
        (32, INFINITY, 64, 32),
        (INFINITY, 16, 64, 16),
        (4096, 8192, 0, 0),
    ],
)
def test_lower_limit_takes_the_smallest_finite_bound(rlimits, soft, hard, ceiling, expected):
    current, installed = rlimits
    current[limits.resource.RLIMIT_NOFILE] = (soft, hard)
    assert limits._lower_limit(limits.resource.RLIMIT_NOFILE, ceiling) == expected
    assert installed == [(limits.resource.RLIMIT_NOFILE, (expected, expected))]


@pytest.mark.parametrize(
    ("score", "expected_writes", "diagnostic"),
    [
        (OomScore("0\n"), ["800"], None),
        (OomScore("900\n"), [], None),
        (OomScore("0\n", accepts=False), ["800"], LimitDiagnostic.OOM_ADJUSTMENT_UNAVAILABLE),
        (OomScore("not a number"), [], LimitDiagnostic.OOM_ADJUSTMENT_UNAVAILABLE),
        (OomScore("0", readable=False), [], LimitDiagnostic.OOM_ADJUSTMENT_UNAVAILABLE),
    ],
    ids=["raised", "already-high", "refused", "garbled", "unavailable"],
)
def test_oom_score_is_raised_or_reported(monkeypatch, score, expected_writes, diagnostic):
    monkeypatch.setattr(limits, "open", score.open, raising=False)
    assert limits._adjust_oom_score() == diagnostic
    assert score.writes == expected_writes


def _quiet_process(monkeypatch, *, nice=10):
    calls = SimpleNamespace(umask=[], nice=[])

    def umask(mask):
        calls.umask.append(mask)
        return 0o022

    def renice(step):
        calls.nice.append(step)
        if isinstance(nice, BaseException):
            raise nice
        return nice

    monkeypatch.setattr(limits.os, "umask", umask)
    monkeypatch.setattr(limits.os, "nice", renice)
    return calls


def test_linux_limits_include_address_space_and_oom_diagnostic(monkeypatch, rlimits):
    current, installed = rlimits
    current.update(
        {
            limits.resource.RLIMIT_AS: (INFINITY, INFINITY),
            limits.resource.RLIMIT_NOFILE: (1024, 4096),
            limits.resource.RLIMIT_CORE: (INFINITY, INFINITY),
        }
    )
    calls = _quiet_process(monkeypatch, nice=12)
    monkeypatch.setattr(limits.sys, "platform", "linux")
    monkeypatch.setattr(
        limits, "_adjust_oom_score", lambda: LimitDiagnostic.OOM_ADJUSTMENT_UNAVAILABLE
    )
    assert limits.apply_worker_limits() == {
        "address_space": limits.MAX_ADDRESS_SPACE,
        "files": limits.MAX_FILES,
        "core": 0,
        "nice": 12,
        "diagnostic": "oom_adjustment_unavailable",
    }
    assert calls.umask == [0o077]
    assert calls.nice == [10]
    assert [which for which, _pair in installed] == [
        limits.resource.RLIMIT_AS,
        limits.resource.RLIMIT_NOFILE,
        limits.resource.RLIMIT_CORE,
    ]


def test_other_platforms_skip_address_space_and_oom(monkeypatch, rlimits):
    current, installed = rlimits
    current.update(
        {
            limits.resource.RLIMIT_NOFILE: (32, 4096),
            limits.resource.RLIMIT_CORE: (0, 0),
        }
    )
    _quiet_process(monkeypatch)
    monkeypatch.setattr(limits.sys, "platform", "darwin")

    def unexpected():
        raise AssertionError("OOM score is Linux-only")

    monkeypatch.setattr(limits, "_adjust_oom_score", unexpected)
    assert limits.apply_worker_limits() == {
        "address_space": None,
        "files": 32,
        "core": 0,
        "nice": 10,
        "diagnostic": None,
    }
    assert limits.resource.RLIMIT_AS not in {which for which, _pair in installed}


def test_refused_limit_ends_the_worker_with_the_limit_status(monkeypatch, rlimits, exits):
    current, _installed = rlimits
    current.update(
        {
            limits.resource.RLIMIT_NOFILE: (32, 4096),
            limits.resource.RLIMIT_CORE: (0, 0),
        }
    )
    _quiet_process(monkeypatch, nice=PermissionError("synthetic: renice refused"))
    monkeypatch.setattr(limits.sys, "platform", "darwin")
    with pytest.raises(SystemExit) as ended:
        limits.apply_worker_limits()
    assert ended.value.code == limits.LIMIT_EXIT
    assert exits == [limits.LIMIT_EXIT]


def test_parent_binding_checks_the_expected_parent(monkeypatch, exits):
    monkeypatch.setattr(limits.sys, "platform", "darwin")
    limits.bind_worker_parent(os.getppid())
    assert exits == []
    with pytest.raises(SystemExit) as ended:
        limits.bind_worker_parent(os.getppid() + 1)
    assert ended.value.code == limits.START_FAILED_EXIT


@pytest.mark.parametrize(("result", "expected"), [(0, []), (-1, [limits.START_FAILED_EXIT])])
def test_linux_parent_death_signal_must_install(monkeypatch, exits, result, expected):
    requests = []

    def prctl(*args):
        requests.append(args)
        return result

    monkeypatch.setattr(limits, "_LIBC", SimpleNamespace(prctl=prctl))
    monkeypatch.setattr(limits.sys, "platform", "linux")
    if expected:
        with pytest.raises(SystemExit):
            limits.bind_worker_parent(os.getppid())
    else:
        limits.bind_worker_parent(os.getppid())
    assert exits == expected
    assert requests == [(1, int(limits.signal.SIGKILL), 0, 0, 0)]


async def test_child_is_reaped_by_polling_when_no_exit_notification_exists(monkeypatch, tmp_path):
    async def unavailable(_pid):
        raise OSError(38, "synthetic: notification unavailable")

    monkeypatch.setattr(limits, "_wait_exit_notification", unavailable)
    read, write = os.pipe()
    try:
        child = limits.WorkerChild(
            (sys.executable, "-I", "-c", "raise SystemExit(3)"), write, str(tmp_path)
        )
    finally:
        os.close(read)
        os.close(write)
    assert await asyncio.wait_for(child.wait(), 10) == 3
    assert child.returncode == 3
    # A reaped child is never signalled again; its PID may belong to someone else.
    child.kill()
    assert await child.wait() == 3
