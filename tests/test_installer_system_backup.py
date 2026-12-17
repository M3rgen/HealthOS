"""Run the installer guard and shipped backup unit commands in a fake system checkout."""

import configparser
import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_installer_unix import BASH, ROOT
from test_installer_unix import box as box
from test_installer_unix import pytestmark as pytestmark


@pytest.fixture
def system_backup_units(box):
    log_dir = box.repo.parent
    # The producer removes fixture variables from child environments.
    box.stub(
        "stat",
        f"""#!{sys.executable}
import sys
from pathlib import Path

path = Path(sys.argv[-1])
with Path({str(log_dir / "stat.log")!r}).open("a") as log:
    print(path, file=log)
nonroot = Path({str(log_dir / "nonroot-path")!r})
uid = 60001 if nonroot.is_file() and str(path) == nonroot.read_text() else 0
mode = path.stat().st_mode & 0o777 if path.is_relative_to(Path.cwd()) else 0o755
print(uid, format(mode, "o"))
""",
    )
    system_bin = box.repo / "system-bin"
    system_bin.mkdir()
    python = system_bin / "python3.12"
    python.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> {shlex.quote(str(log_dir / "python.log"))}\n'
        f'exec "{sys.executable}" "$@"\n'
    )
    python.chmod(0o755)
    helper = box.repo / "scripts" / "backup_env.sh"
    # Inject the Linux stat and system Python locations in the disposable copy.
    helper.write_text(
        helper.read_text()
        .replace("/usr/bin/stat", str(box.bin / "stat"))
        .replace("/usr/bin/python3", f'"{system_bin}"/python3')
    )
    return box.repo.parent / "system-units"


def install_system_backups(box, units, **env):
    return box.source(
        'DIR="$(pwd -P)"; UNIT_MODE=system; BACKUPS=yes; DRY_RUN=0; '
        "make_backup_key() { return 0; }; "
        'install_file() { mkdir -p "$UNIT_DEST"; cp "$1" "$UNIT_DEST/${2##*/}"; }; '
        "linux_backups",
        UNIT_DEST=str(units),
        **env,
    )


def unsafe_backup_path(box, problem):
    script = box.repo / "scripts" / "backup_files.py"
    if problem == "parent":
        box.repo.chmod(0o775)
    elif problem == "writable file":
        script.chmod(0o646)
    elif problem == "owner":
        (box.repo.parent / "nonroot-path").write_text(str(script.resolve()))
    elif problem == "symlink":
        target = script.with_name("writable.sh")
        script.rename(target)
        target.chmod(0o646)
        script.symlink_to(target)


@pytest.mark.parametrize("problem", [None, "parent", "writable file", "owner", "symlink"])
def test_system_backup_installer_checks_paths_before_writing_units(
    box, system_backup_units, problem
):
    unsafe_backup_path(box, problem)
    result = install_system_backups(box, system_backup_units)
    if problem is None:
        assert result.returncode == 0, result.stderr
        assert {p.name for p in system_backup_units.iterdir()} == {
            "healthos-backup.service",
            "healthos-backup.timer",
            "healthos-backup-failure.service",
        }
        assert "systemctl enable --now healthos-backup.timer" in box.calls()
    else:
        assert result.returncode == 1, result.stderr
        assert "System backup units were not installed" in result.stderr
        assert "Use a user unit" in result.stderr and "root-owned location" in result.stderr
        assert not system_backup_units.exists()
        assert not any(call.startswith("systemctl ") for call in box.calls())


@pytest.mark.parametrize("problem", [None, "parent", "writable file", "owner", "symlink"])
def test_installed_system_backup_guard_rechecks_path(box, system_backup_units, problem):
    setup = install_system_backups(box, system_backup_units)
    assert setup.returncode == 0, setup.stderr
    guard, _ = backup_unit_commands(box, system_backup_units)
    unsafe_backup_path(box, problem)
    result = subprocess.run(
        guard,
        cwd=box.repo,
        env=box.env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == (0 if problem is None else 255), result.stderr
    assert ("unsafe checkout path" in result.stderr) == (problem is not None)


def backup_unit_commands(box, units):
    unit = configparser.RawConfigParser(strict=False)
    unit.read(units / "healthos-backup.service", encoding="utf-8")
    condition = unit["Service"]["ExecCondition"]
    guard = shlex.split(condition.removeprefix(":").replace("\\\n", " ").replace("%%", "%"))
    guard[2] = guard[2].replace("/usr/bin/stat", shlex.quote(str(box.bin / "stat")))
    return guard, shlex.split(unit["Service"]["ExecStart"])


def checked_files(box):
    return {
        path.relative_to(box.repo)
        for line in (box.repo.parent / "stat.log").read_text().splitlines()
        if (path := Path(line)).is_relative_to(box.repo) and path.is_file()
    }


def test_system_backup_executes_exactly_the_checked_checkout_code(box, system_backup_units):
    setup = install_system_backups(box, system_backup_units)
    assert setup.returncode == 0, setup.stderr
    installer_checks = checked_files(box)
    (box.repo.parent / "stat.log").write_text("")
    python_log = box.repo.parent / "python.log"
    python_log.write_text("")
    guard, start = backup_unit_commands(box, system_backup_units)
    box.stub("age", "#!/bin/sh\ncat\n")
    box.stub("docker", "#!/bin/sh\necho synthetic-dump\n")
    env = {
        **box.env,
        "BACKUP_PYTHON": str(box.repo / ".venv/bin/python"),
        "PYTHONPATH": str(box.repo / "untrusted"),
        "BACKUP_AGE_RECIPIENT": "synthetic-public-recipient",
        "BACKUP_MIN_FREE_MB": "0",
        "BACKUP_ENV_FILE": str(box.repo / "absent.env"),
    }
    condition = subprocess.run(
        guard, cwd=box.repo, env=env, capture_output=True, text=True, timeout=30
    )
    assert condition.returncode == 0, condition.stderr
    unit_checks = checked_files(box)
    # Bash traces loaded shell files, and the simulated system interpreter traces its argv.
    result = subprocess.run(
        [start[0], "-x", *start[1:]],
        cwd=box.repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    calls = [shlex.split(line) for line in python_log.read_text().splitlines()]
    assert all(call[:3] == ["-I", "-B", "-S"] for call in calls)
    commands = [call[3:] for call in calls if call[3] != "-c"]
    assert [call[1] for call in commands if Path(call[0]).name == "backup_files.py"] == [
        "create",
        "check-stream",
        "publish",
    ]
    sourced = [
        shlex.split(line)[2] for line in result.stderr.splitlines() if line.startswith("+ . ")
    ]
    executed = {Path(path).relative_to(box.repo) for path in [start[2], *sourced]}
    executed.update(Path(call[0]).relative_to(box.repo) for call in commands)
    system_python = Path("system-bin/python3.12")
    assert unit_checks - {system_python} == executed
    assert installer_checks - {system_python} - executed == {
        Path("deploy/systemd") / f"healthos-backup{suffix}"
        for suffix in (".service", ".timer", "-failure.service")
    }
    assert executed <= installer_checks and system_python in installer_checks & unit_checks
    assert (box.repo / result.stdout.strip()).read_bytes() == b"synthetic-dump\n"
    report = json.loads((box.repo / "backup-status/status.json").read_bytes())
    assert report["last_attempt"]["result"] == "success"
    assert "failure_reason" not in report  # Only the shell fallback adds this field.


@pytest.mark.parametrize("problem", ["missing", "writable", "wrong owner", "symlink"])
def test_system_backup_does_not_fall_back_to_checkout_python(box, system_backup_units, problem):
    assert install_system_backups(box, system_backup_units).returncode == 0
    guard, start = backup_unit_commands(box, system_backup_units)
    python = box.repo / "system-bin/python3.12"
    venv = box.repo / ".venv/bin/python"
    venv.parent.mkdir(parents=True)
    shutil.copy2(python, venv)
    env = {"BACKUP_PYTHON": str(venv)}
    if problem == "missing":
        python.unlink()
    elif problem == "writable":
        python.chmod(0o775)
    elif problem == "wrong owner":
        (box.repo.parent / "nonroot-path").write_text(str(python))
    else:
        python.unlink()
        python.symlink_to(venv)
    missing = box.repo.parent / "rejected-system-units"
    installer = install_system_backups(box, missing, **env)
    assert installer.returncode == 1 and not missing.exists()
    assert "trusted system Python 3.11+" in installer.stderr
    python_log = box.repo.parent / "python.log"
    python_log.write_text("")
    for command, exit_code in ((guard, 255), (start, 1)):
        result = subprocess.run(
            command,
            cwd=box.repo,
            env={**box.env, **env},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == exit_code, result.stderr
        assert "requires a root-owned system Python 3.11+" in result.stderr
    assert python_log.read_text() == ""


def test_user_backup_unit_omits_system_path_guard(box):
    result = box.source('DIR="$(pwd -P)"; render_unit deploy/systemd/healthos-backup.service user')
    assert result.returncode == 0, result.stderr
    assert "ExecCondition=" not in result.stdout
    assert "trusted()" not in result.stdout and "unsafe checkout path" not in result.stdout
    unit = configparser.RawConfigParser(strict=False)
    unit.read_string(result.stdout)
    command = shlex.split(unit["Service"]["ExecStart"])
    assert command == ["/bin/bash", str(box.repo / "scripts/backup.sh")]
    python = box.repo / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    box.stub("age", "#!/bin/sh\ncat\n")
    box.stub("docker", "#!/bin/sh\necho synthetic-dump\n")
    result = subprocess.run(
        command,
        cwd=box.repo,
        env={
            **box.env,
            "BACKUP_PYTHON": str(python),
            "BACKUP_AGE_RECIPIENT": "synthetic-public-recipient",
            "BACKUP_MIN_FREE_MB": "0",
            "BACKUP_ENV_FILE": str(box.repo / "absent.env"),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert (box.repo / result.stdout.strip()).read_bytes() == b"synthetic-dump\n"


@pytest.mark.parametrize("kind", ["system", "user"])
def test_rendered_backup_unit_uses_its_runtime_directory(box, kind):
    rendered = box.source(
        f"DIR=/opt/fixture; render_unit deploy/systemd/healthos-backup.service {kind}"
    )
    assert rendered.returncode == 0, rendered.stderr
    specifier = "Environment=GNUPGHOME=%t/healthos-backup-gnupg"
    lines = rendered.stdout.splitlines()
    assert "RuntimeDirectory=healthos-backup-gnupg" in lines
    assert "RuntimeDirectoryMode=0700" in lines
    assert [line for line in lines if line.startswith("Environment=GNUPGHOME=")] == [specifier]

    # Exercise the real transient property loader without starting systemd or Docker.
    verifier = (ROOT / "scripts/verify_backup_unit.sh").read_text()
    loader = verifier[
        verifier.index("load_properties() {") : verifier.index("\nload_properties backup ")
    ]
    command = (
        r"""set -euo pipefail
    die() { printf '%s\n' "$*" >&2; exit 2; }
    properties=()
    exec_start=()
    SOURCE_UNIT=fixture.service
    """
        + loader
        + r"""
    load_properties backup
    printf '%s\n' "${properties[@]}"
    """
    )
    for contents in (
        rendered.stdout,
        rendered.stdout.replace(specifier, "Environment=GNUPGHOME=/run/wrong"),
    ):
        result = subprocess.run(
            [BASH, "-c", command], input=contents, capture_output=True, text=True, timeout=30
        )
        if contents == rendered.stdout:
            assert result.returncode == 0, result.stderr
            assert "Environment=GNUPGHOME=/run/healthos-backup-gnupg" in result.stdout.splitlines()
        else:
            assert result.returncode == 2
            assert "GNUPGHOME must use %t/healthos-backup-gnupg" in result.stderr


@pytest.mark.parametrize("kind", ["system", "user"])
@pytest.mark.parametrize("character", ["&", " ", "%", "\\"])
def test_render_unit_refuses_unsupported_checkout_path(box, kind, character):
    result = box.source(
        f'DIR="$FIXTURE_UNIT_DIR"; render_unit deploy/systemd/healthos-backup.service {kind}',
        FIXTURE_UNIT_DIR=f"/opt/fixture{character}dir",
    )
    assert result.returncode == 1
    assert result.stdout == ""
