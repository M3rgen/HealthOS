"""Exercise host delivery using fake Compose, age and df executables."""

import ast
import errno
import os
import pty
import re
import select
import signal
import stat
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from unittest.mock import Mock
from unittest.mock import call as mock_call

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/export_package.sh"
DOCKER = """#!/usr/bin/env bash
set -eu
if [[ "$*" == "compose exec -T app python -c "* ]]; then
    read -r unexpected && exit 92
    printf 'cleanup %s\n' "${!#}" >> "$CALLS"
    [[ "${CLEANUP_TIMEOUT-}" != 1 ]] || exec sleep 30
    exit "${CLEANUP_STATUS-0}"
fi
[[ "$*" == "compose exec -T app healthos export-package"* ]] || exit 90
shift 6
printf '%s\n' "$*" >> "$CALLS"
if [[ -n ${WORKER_GROUP-} && ${1-} == --plan ]]; then
    python3 -c 'import os; print(os.getpgrp())' > "$WORKER_GROUP"
fi
if [[ "$SCENARIO" == "tty-stdin" ]]; then
    cat >/dev/null
fi
if [[ ${1-} == --plan ]]; then
    [[ "$SCENARIO" != "plan-failure" ]] || exit 2
    printf '{"upper_disk_bytes":%s}\n' "$UPPER"
    exit 0
fi
case "$SCENARIO" in
    age-failure-quiet)
        if [[ -n ${PRODUCER_PID-} ]]; then
            printf '%s\\n' "$$" > "$PRODUCER_PID"
        fi
        touch "$READY"
        exec sleep 5
        ;;
    signal)
        printf 'first chunk'
        touch "$READY"
        sleep 30
        ;;
    collision) printf 'other writer' > "$TARGET" ;;
    directory) mkdir "$TARGET" ;;
    full-disk) printf 'partial ZIP'; exit 1 ;;
esac
printf 'private synthetic ZIP'
"""
DF = """#!/usr/bin/env bash
[[ "$1" == -Pk ]] || exit 91
printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n'
printf 'fixture 9000000 1 %s 1%% /synthetic disk\n' "$FREE_BLOCKS"
"""
AGE = """#!/usr/bin/env python3
import base64
import os
import sys
import time
from pathlib import Path
if sys.argv[1:] == ["-r", "malformed-age-recipient"]:
    Path(os.environ["AGE_PROBE"]).write_bytes(sys.stdin.buffer.read(1))
    sys.exit(12)
assert sys.argv[1:] == ["-r", "fictional-age-recipient"]
directory = Path(os.environ["TARGET"]).parent
files = list(directory.iterdir())
if not files:
    assert sys.stdin.buffer.read(1) == b""
    sys.exit(0)
assert len(files) == 1 and files[0].name.startswith(".healthos-export.partial.")
assert files[0].read_bytes() == b""
if os.environ["SCENARIO"] == "age-failure-quiet":
    deadline = time.monotonic() + 2
    while not Path(os.environ["READY"]).exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    if release := os.environ.get("AGE_RELEASE"):
        deadline = time.monotonic() + 3
        while not Path(release).exists():
            assert time.monotonic() < deadline
            time.sleep(0.01)
if os.environ["SCENARIO"] in {"age-failure", "age-failure-quiet"}:
    sys.stdout.buffer.write(b"partial encryption")
    sys.exit(1)
if os.environ["SCENARIO"] == "signal":
    open(os.environ["AGE_PID"], "w").write(str(os.getpid()))
sys.stdout.buffer.write(b"fake age encryption:" + base64.b64encode(sys.stdin.buffer.read()))
if os.environ["SCENARIO"] == "full-disk":
    Path(os.environ["READY"]).touch()
"""
AGE_ARGS = ("--age-recipient", "fictional-age-recipient")
# BASH_ENV hooks that signal the script once a step before the worker has finished.
EARLY_SIGNAL_HOOKS = """trap() {
  builtin trap "$@" || return
  if [[ ${SIGNAL_AFTER-} == traps && $1 == "interrupted 143" && -z ${signalled-} ]]; then
    signalled=1
    kill -"$EARLY_SIGNAL" "$$"
  fi
}
mktemp() {
  command mktemp "$@" || return
  [[ ${SIGNAL_AFTER-} != temporary-file ]] || kill -"$EARLY_SIGNAL" "$$"
}
python3() {
  if [[ ${SIGNAL_AFTER-} == run-token && ${2-} == *secrets.token_hex* ]]; then
    command python3 "$@" || return
    kill -"$EARLY_SIGNAL" "$$"
    return
  fi
  command python3 "$@"
}
"""


@pytest.fixture
def host(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, script in (("docker", DOCKER), ("df", DF), ("age", AGE)):
        file = bin_dir / name
        file.write_text(script)
        file.chmod(0o700)
    directory = tmp_path / "private export"
    directory.mkdir(mode=0o700)
    target = directory / "history.zip"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "TARGET": str(target),
        "CALLS": str(tmp_path / "calls"),
        "READY": str(tmp_path / "ready"),
        "AGE_PID": str(tmp_path / "age-pid"),
        "UPPER": "1048576",
        "FREE_BLOCKS": "2097152",
        "SCENARIO": "",
    }
    return target, env


def run_export(host, *flags, **overrides):
    target, env = host
    return subprocess.run(
        [SCRIPT, target, *flags],
        env={**env, **overrides},
        text=True,
        capture_output=True,
        check=False,
        timeout=10,
    )


def assert_docker_calls(env, *expected, cleanup=False):
    calls = Path(env["CALLS"]).read_text().splitlines()
    commands = []
    tokens = []
    for call in calls:
        if call.startswith("cleanup "):
            continue
        args = call.split()
        index = args.index("--run-token")
        tokens.append(args[index + 1])
        del args[index : index + 2]
        commands.append(" ".join(args))
    assert commands == list(expected)
    assert len(set(tokens)) == 1 and re.fullmatch(r"[a-zA-Z0-9-]{16,64}", tokens[0])
    assert calls[len(expected) :] == ([f"cleanup {tokens[0]}"] if cleanup else [])
    return tokens[0]


@pytest.mark.parametrize(
    "scenario,expected",
    [
        ("age-failure", b""),
        ("full-disk", b""),
        ("collision", b"other writer"),
        ("directory", b""),
        ("low-space", b""),
        ("plan-failure", b""),
    ],
)
def test_age_failure_signal_collision_and_low_space(host, scenario, expected):
    target, env = host
    flags = AGE_ARGS if scenario in {"age-failure", "full-disk"} else ()
    free = "1049600" if scenario == "low-space" else env["FREE_BLOCKS"]
    result = run_export(host, *flags, SCENARIO=scenario, FREE_BLOCKS=free)
    assert result.returncode == 1 and not result.stdout
    assert not list(target.parent.glob(".healthos-export.partial.*"))
    if scenario == "collision":
        assert target.read_bytes() == expected
    elif scenario == "directory":
        assert target.is_dir() and not list(target.iterdir())
    else:
        assert not target.exists()
    if scenario == "low-space":
        assert "Insufficient free space" in result.stderr
    if scenario == "full-disk":
        assert Path(env["READY"]).exists()
    if scenario == "plan-failure":
        assert (
            result.stderr.splitlines()[-1] == "Export plan failed. / Dışa aktarım planı alınamadı."
        )
        assert "Export stream failed" not in result.stderr
    commands = ("--plan",) if scenario in {"low-space", "plan-failure"} else ("--plan", "")
    assert_docker_calls(env, *commands, cleanup=True)


@pytest.mark.parametrize("disposition", [signal.SIG_DFL, signal.SIG_IGN])
def test_age_error_stops_a_quiet_compose_producer_immediately(host, disposition):
    target, env = host
    started = time.monotonic()
    previous = signal.signal(signal.SIGUSR1, disposition)
    try:
        result = run_export(host, *AGE_ARGS, SCENARIO="age-failure-quiet")
    finally:
        signal.signal(signal.SIGUSR1, previous)
    elapsed = time.monotonic() - started
    assert Path(env["READY"]).exists()
    assert result.returncode == 1 and not result.stdout
    assert "Export stream failed" in result.stderr
    assert not list(target.parent.iterdir())
    assert_docker_calls(env, "--plan", "", cleanup=True)
    assert elapsed < 3, f"Waited {elapsed:.2f} seconds for the quiet producer"


def test_age_error_signals_only_the_owned_producer_after_supervisor_exits(host, tmp_path):
    target, env = host
    shell_recorder = tmp_path / "record-kill.sh"
    shell_recorder.write_text('kill() { printf "%s\\n" "${!#}" >> "$SIGNALS"; }\n')
    (tmp_path / "sitecustomize.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "send_signal = os.kill\n"
        "def record_signal(pid, signum):\n"
        "    with open(os.environ['SIGNALS'], 'a') as log:\n"
        "        print(pid, file=log)\n"
        "    if pid == int(Path(os.environ['PRODUCER_PID']).read_text()):\n"
        "        send_signal(pid, signum)\n"
        "os.kill = record_signal\n"
    )
    release = tmp_path / "release-age"
    producer_pid = tmp_path / "producer-pid"
    signals = tmp_path / "signals"
    with subprocess.Popen(
        [SCRIPT, target, *AGE_ARGS],
        env={
            **env,
            "BASH_ENV": str(shell_recorder),
            "PYTHONPATH": str(tmp_path),
            "SCENARIO": "age-failure-quiet",
            "AGE_RELEASE": str(release),
            "PRODUCER_PID": str(producer_pid),
            "SIGNALS": str(signals),
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as supervisor:
        try:
            deadline = time.monotonic() + 3
            while not Path(env["READY"]).exists():
                assert supervisor.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
        finally:
            if supervisor.poll() is None:
                supervisor.kill()
            supervisor.wait(timeout=2)
            release.touch()
            supervisor.communicate(timeout=6)
    assert supervisor.returncode == -signal.SIGKILL
    assert signals.read_text().splitlines() == [producer_pid.read_text().strip()]


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
def test_signal_cancels_the_export_and_encryptor(host, signum):
    target, env = host
    ready = Path(env["READY"])
    age_pid = Path(env["AGE_PID"])
    with subprocess.Popen(
        [SCRIPT, target, *AGE_ARGS],
        env={**env, "SCENARIO": "signal"},
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        try:
            deadline = time.monotonic() + 8
            while not (ready.exists() and age_pid.exists() and age_pid.stat().st_size):
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
            process.send_signal(signum)
            stdout, stderr = process.communicate(timeout=5)
        finally:
            if process.poll() is None:
                process.kill()
    assert process.returncode == 128 + signum and not stdout
    assert "Export interrupted" in stderr
    assert not list(target.parent.iterdir())
    assert_docker_calls(env, "--plan", "", cleanup=True)


def run_terminal_export(host, interrupt):
    target, env = host
    worker_group = target.parent.parent / "worker-group"
    ready = Path(env["READY"])
    env = {
        **env,
        "WORKER_GROUP": str(worker_group),
        "SCENARIO": "signal" if interrupt else "tty-stdin",
    }
    pid, terminal = pty.fork()
    if pid == 0:
        os.execve(SCRIPT, [SCRIPT, target], env)

    output = bytearray()
    pending_interrupt = interrupt
    reaped = False
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if pending_interrupt and ready.exists():
                # Exercise interruption even when the worker process group is stopped.
                os.killpg(int(worker_group.read_text()), signal.SIGSTOP)
                os.write(terminal, b"\x03")
                pending_interrupt = False
            if select.select([terminal], [], [], 0.05)[0]:
                try:
                    output.extend(os.read(terminal, 4096))
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
            finished, status = os.waitpid(pid, os.WNOHANG)
            if finished:
                reaped = True
                return os.waitstatus_to_exitcode(status), output.decode()
        pytest.fail(f"Terminal export timed out after: {output.decode()}")
    finally:
        if not reaped:
            if worker_group.exists() and (group := worker_group.read_text().strip()):
                with suppress(ProcessLookupError):
                    os.killpg(int(group), signal.SIGKILL)
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        os.close(terminal)


def test_terminal_export_finishes_when_compose_reads_stdin(host):
    target, _ = host
    status, output = run_terminal_export(host, interrupt=False)
    assert status == 0, output
    assert target.read_bytes() == b"private synthetic ZIP"
    assert list(target.parent.iterdir()) == [target]


def test_terminal_ctrl_c_cleans_up_a_stopped_worker_mid_stream(host):
    target, env = host
    status, output = run_terminal_export(host, interrupt=True)
    assert status == 130, output
    assert not list(target.parent.iterdir())
    assert_docker_calls(env, "--plan", "", cleanup=True)


def test_destination_without_hard_links_fails_before_planning(host, tmp_path):
    target, env = host
    (tmp_path / "sitecustomize.py").write_text(
        "import errno\n"
        "import os\n"
        "def no_hard_links(*args, **kwargs):\n"
        "    raise OSError(errno.ENOTSUP, 'hard links unsupported')\n"
        "os.link = no_hard_links\n"
    )
    result = run_export(host, PYTHONPATH=str(tmp_path))
    assert result.returncode == 1 and not result.stdout
    assert result.stderr.splitlines()[-1] == (
        "Hard links are required on the destination. / Hedefte sabit bağlantı desteği gerekli."
    )
    assert not Path(env["CALLS"]).exists()
    assert not list(target.parent.iterdir())


def test_publication_syncs_the_file_then_links_and_syncs_the_directory():
    script = SCRIPT.read_text()
    assert (
        script.index("os.fsync(file.fileno())")
        < script.index("os.link(temporary, output)")
        < script.index("directory_fd = os.open(os.path.dirname(output)")
        < script.index("os.fsync(directory_fd)")
        < script.index("os.close(directory_fd)")
    )


def test_directory_sync_failure_warns_after_successful_publication(host, tmp_path):
    target, env = host
    (tmp_path / "sitecustomize.py").write_text(
        "import errno, os, stat\n"
        "original_fsync = os.fsync\n"
        "def fsync(fd):\n"
        "    if stat.S_ISDIR(os.fstat(fd).st_mode):\n"
        "        raise OSError(errno.EIO, 'synthetic directory sync failure')\n"
        "    original_fsync(fd)\n"
        "os.fsync = fsync\n"
    )
    result = run_export(host, PYTHONPATH=str(tmp_path))
    assert result.returncode == 0 and result.stdout == f"{target}\n"
    assert "directory entry could not be confirmed on disk" in result.stderr
    assert "dizin kaydının diske yazıldığı doğrulanamadı" in result.stderr
    assert "Could not publish" not in result.stderr
    assert target.read_bytes() == b"private synthetic ZIP"
    assert list(target.parent.iterdir()) == [target]
    assert_docker_calls(env, "--plan", "")


@pytest.mark.parametrize("encrypted", [False, True])
def test_output_mode_and_no_plaintext_intermediate(host, encrypted):
    target, env = host
    flags = ("--no-location", "--no-derived")
    result = run_export(host, *flags, *(AGE_ARGS if encrypted else ()))
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{target}\n"
    assert result.stderr.startswith(
        "This package contains all your personal data. / Bu paket tüm kişisel verilerinizi içerir."
    )
    assert_docker_calls(
        env,
        "--plan --no-location --no-derived",
        "--no-location --no-derived",
    )
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert list(target.parent.iterdir()) == [target]
    if encrypted:
        assert "Output encryption: age" in result.stderr
        assert target.read_bytes().startswith(b"fake age encryption:")
        assert b"private synthetic ZIP" not in target.read_bytes()
    else:
        assert "unencrypted ZIP" in result.stderr
        assert target.read_bytes() == b"private synthetic ZIP"


def test_malformed_age_recipient_is_rejected_before_docker(host, tmp_path):
    target, env = host
    probe = tmp_path / "age-probe"
    result = run_export(host, "--age-recipient", "malformed-age-recipient", AGE_PROBE=str(probe))
    assert result.returncode == 2 and not result.stdout
    assert "Invalid age recipient. / age alıcısı geçersiz." in result.stderr
    assert probe.read_bytes() == b""
    assert not Path(env["CALLS"]).exists() and not list(target.parent.iterdir())


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
@pytest.mark.parametrize("window", ["traps", "temporary-file", "run-token"])
def test_cancel_before_the_worker_exists_is_reported_as_interrupted(host, tmp_path, window, signum):
    target, env = host
    hooks = tmp_path / "early-signal.sh"
    hooks.write_text(EARLY_SIGNAL_HOOKS)
    result = run_export(
        host,
        BASH_ENV=str(hooks),
        SIGNAL_AFTER=window,
        EARLY_SIGNAL=signum.name.removeprefix("SIG"),
    )
    assert result.returncode == 128 + signum and not result.stdout, result.stderr
    assert result.stderr.splitlines()[-1] == "Export interrupted. / Dışa aktarım kesildi."
    assert "unbound variable" not in result.stderr
    assert not list(target.parent.iterdir())
    calls = Path(env["CALLS"])
    if window == "run-token":
        # The run token exists, so the container is asked once to stop that run.
        assert re.fullmatch(r"cleanup [0-9a-f]{32}\n", calls.read_text())
    else:
        assert not calls.exists()


def test_cleanup_failure_or_timeout_preserves_the_original_error(host):
    _, env = host
    token = None
    for overrides in ({"CLEANUP_STATUS": "99"}, {"CLEANUP_TIMEOUT": "1"}):
        result = run_export(host, SCENARIO="plan-failure", **overrides)
        assert result.returncode == 1
        assert result.stderr.splitlines()[-1].startswith("Export plan failed.")
        observed = assert_docker_calls(env, "--plan", cleanup=True)
        assert observed != token
        token = observed
        Path(env["CALLS"]).unlink()


def test_cleanup_scanner_signals_only_this_run_through_pidfds(tmp_path, monkeypatch):
    host = SCRIPT.read_text().split("<<'PY' >/dev/null 2>&1 || true\n", 1)[1].split("\nPY\n", 1)[0]
    source = ast.literal_eval(
        next(node.value for node in ast.parse(host).body if isinstance(node, ast.Assign))
    )
    run_mark = "0123456789abcdef0123456789abcdef"
    prefix = ["/app/.venv/bin/python", "/app/.venv/bin/healthos", "export-package"]
    cases = {
        101: [*prefix, "--run-token", run_mark],
        102: [*prefix, "--run-token", run_mark + "a"],
        103: ["python", "observe.py", "export-package", "--run-token", run_mark],
        104: ["python", "-c", source, run_mark],
        105: ["sh", "-c", f"echo export-package --run-token {run_mark}"],
        106: [*prefix, "--plan", "--run-token", run_mark, "--no-derived"],
        107: [*prefix, "--run-token", run_mark],
        108: [*prefix, "--", "--run-token", run_mark],
    }
    files = []
    for pid, argv in cases.items():
        path = tmp_path / str(pid) / "cmdline"
        path.parent.mkdir()
        path.write_bytes(b"\0".join(arg.encode() for arg in argv) + b"\0")
        files.append(path)

    operations = Mock()
    operations.open.side_effect = [
        1000 + pid if pid != 107 else ProcessLookupError() for pid in cases
    ]
    read_bytes = Path.read_bytes

    def read_cmdline(path):
        operations.read(int(path.parent.name))
        return read_bytes(path)

    monkeypatch.setattr(Path, "glob", lambda *_: files)
    monkeypatch.setattr(Path, "read_bytes", read_cmdline)
    monkeypatch.setattr("sys.argv", ["-c", run_mark])
    monkeypatch.setattr(os, "pidfd_open", operations.open, raising=False)
    monkeypatch.setattr(signal, "pidfd_send_signal", operations.send, raising=False)
    monkeypatch.setattr(os, "close", operations.close)
    monkeypatch.setattr(os, "kill", operations.kill)
    exec(compile(source, "export cleanup scanner", "exec"), {})

    assert operations.kill.call_args_list == []
    assert operations.send.call_args_list == [
        mock_call(1101, signal.SIGTERM),
        mock_call(1106, signal.SIGTERM),
    ]
    assert operations.read.call_args_list == [mock_call(pid) for pid in cases if pid != 107]
    assert operations.close.call_args_list == [mock_call(1000 + pid) for pid in cases if pid != 107]
    for pid in cases.keys() - {107}:
        opened_at = operations.mock_calls.index(mock_call.open(pid))
        assert opened_at < operations.mock_calls.index(mock_call.read(pid))


@pytest.mark.parametrize(
    "upper,free,reserve,status,detail",
    [
        ("null", "2097152", (), 1, "Unknown estimate"),
        ("null", "2097152", ("--reserve-bytes", "0"), 2, "Usage"),
        ("null", "2097152", ("--reserve-bytes", "1"), 0, "Package saved"),
        ("1048576", "1049600", ("--reserve-bytes", "1"), 1, "Insufficient free space"),
        ("1", "1049600", ("--reserve-bytes", "1048576"), 1, "Insufficient free space"),
    ],
)
def test_positive_reservation_only_increases_required_space(
    host, upper, free, reserve, status, detail
):
    target, _ = host
    result = run_export(host, *reserve, UPPER=upper, FREE_BLOCKS=free)
    assert result.returncode == status and detail in result.stderr
    assert target.is_file() is (status == 0)
