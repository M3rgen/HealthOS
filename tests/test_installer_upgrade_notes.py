"""What install.sh tells someone who re-runs it on an existing installation.

A re-run builds the checked-out version and never changes the code, so a different installer
version says so and how to move to its tag; a failed `docker compose up` names the migration's
log as well as the app's; and a Umay bridge that was already running is restarted when its unit
changed, otherwise the exact restart command is printed (the installer cannot tell whether the
checkout changed since the bridge started). Runs in the stub sandbox of test_installer_unix.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from test_installer_unix import HOST_PLATFORM, STUB, Sandbox
from test_installer_unix import box as box
from test_installer_unix import pytestmark as pytestmark  # bash on a Unix host

ROOT = Path(__file__).resolve().parents[1]
INSTALLER_VERSION = re.search(
    r'^HEALTHOS_INSTALLER_VERSION="([^"]+)"$',
    (ROOT / "install.sh").read_text(encoding="utf-8"),
    re.MULTILINE,
)[1]


def pyproject(version: str) -> str:
    # The build system's and a tool's own `version` keys must not be read as the project's.
    return (
        '[build-system]\nversion = "99"\n\n[project]\nname = "healthos"\n'
        f'version = "{version}"\n\n[tool.example]\nversion = "98"\n'
    )


def test_the_checkout_version_is_read_from_the_project_table(box: Sandbox):
    (box.repo / "pyproject.toml").write_text(pyproject("0.3.0"))
    result = box.source('checkout_version "$PWD"')
    assert result.stdout.strip() == "0.3.0", result.stderr


def test_the_version_is_also_read_from_a_crlf_checkout(box: Sandbox):
    (box.repo / "pyproject.toml").write_bytes(pyproject("0.3.0").replace("\n", "\r\n").encode())
    assert box.source('checkout_version "$PWD"').stdout.strip() == "0.3.0"


@pytest.mark.parametrize(
    ("older", "newer"),
    [("0.3.0", "0.3.1"), ("0.3.1", "0.3.1.1"), ("0.2.5", "0.3.0"), ("0.9.9", "1.0")],
)
def test_version_order(box: Sandbox, older: str, newer: str):
    assert box.source(f"version_older {older} {newer}").returncode == 0
    assert box.source(f"version_older {newer} {older}").returncode == 1
    assert box.source(f"version_older {older} {older}").returncode == 1


def test_an_older_checkout_is_built_as_it_is_and_the_new_tag_is_named(box: Sandbox):
    result = box.source('DIR="$PWD"; note_checkout_version 0.0.9; printf "%s" "$NOTES"')
    out = " ".join(result.stdout.split())
    assert f"This checkout holds HealthOS 0.0.9; this installer is {INSTALLER_VERSION}" in out
    assert "builds and starts the checked-out 0.0.9 and does not change your code" in out
    assert f"git fetch --tags && git checkout v{INSTALLER_VERSION}" in out
    assert "take a backup, read its release notes" in out
    # Printed at once and kept for the summary.
    assert out.count("This checkout holds HealthOS 0.0.9") == 2


def test_a_newer_checkout_is_never_pointed_at_an_older_tag(box: Sandbox):
    result = box.source('DIR="$PWD"; note_checkout_version 99.0.0; printf "%s" "$NOTES"')
    out = " ".join(result.stdout.split())
    assert "newer than this installer" in out and "git checkout" not in out
    assert "Do not check out an older release over a newer database" in out


@pytest.mark.parametrize("found", ["", INSTALLER_VERSION, "unknown", "1.0-rc1"])
def test_same_or_unreadable_versions_say_nothing(box: Sandbox, found: str):
    result = box.source(f'DIR="$PWD"; note_checkout_version "{found}"; printf "%s" "$NOTES"')
    assert result.returncode == 0 and result.stdout == "", result.stdout + result.stderr


def test_a_dry_run_in_an_older_checkout_says_what_gets_built(box: Sandbox):
    (box.repo / "pyproject.toml").write_text(pyproject("0.0.9"))
    result = box.run("--dry-run", "--non-interactive", "--platform", "linux", "--mode", "trial")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "builds and starts the checked-out 0.0.9 and does not change your code" in " ".join(
        result.stdout.split()
    )
    # The code is not touched: no Git command beyond reading.
    assert not [c for c in box.calls() if c.startswith(("git checkout", "git fetch", "git pull"))]


@pytest.mark.parametrize("version", ["0.3.1", "0.3.1.1", "0.3.10", "unknown", None])
def test_summary_names_the_theme_tab_only_for_a_checkout_that_has_it(box: Sandbox, version):
    if version is not None:
        (box.repo / "pyproject.toml").write_text(pyproject(version), encoding="utf-8")
    expected = version in {"0.3.1.1", "0.3.10"}
    for language, tab in (
        ("en", "System > Plugins > Themes"),
        ("tr", "Sistem > Eklentiler > Temalar"),
    ):
        result = box.run(
            "--dry-run",
            "--non-interactive",
            "--platform",
            "linux",
            "--mode",
            "trial",
            "--lang",
            language,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tab in result.stdout) == expected


def test_a_failed_compose_up_names_the_migration_log(box: Sandbox):
    failing_up = STUB.replace("{name}", "docker").replace(
        "esac\nexit 0", '  "docker compose up"*) exit 1 ;;\nesac\nexit 0'
    )
    box.stub("docker", failing_up)
    box.stub("curl", "#!/bin/sh\nexit 7\n")
    result = box.run(
        "--non-interactive", "--platform", HOST_PLATFORM, "--mode", "trial", "--backups", "no",
        "--autostart", "no", "--umay", "no",
    )  # fmt: skip
    assert result.returncode == 1, result.stdout + result.stderr
    assert "docker compose logs --tail=80 migrate" in result.stderr
    assert "docker compose logs --tail=80 app" in result.stderr


def bridge(box: Sandbox, *, active: bool, same_unit: bool, skipped: str = "", dry_run: int = 0):
    """linux_umay as a signed-in user unit, with the bridge running or not."""
    (box.home / ".codex").mkdir()
    (box.home / ".codex/auth.json").write_text("{}")
    systemctl = STUB.replace("{name}", "systemctl").replace(
        '  "systemctl is-enabled"*) echo enabled ;;',
        '  "systemctl is-enabled"*) echo enabled ;;\n'
        f'  "systemctl --user is-active"*) exit {0 if active else 3} ;;',
    )
    box.stub("systemctl", systemctl)
    unit = box.home / ".config/systemd/user/healthos-bridge.service"
    if same_unit:
        rendered = box.source('DIR="$PWD"; render_unit deploy/systemd/healthos-bridge.service user')
        assert rendered.returncode == 0, rendered.stderr
        unit.parent.mkdir(parents=True)
        unit.write_text(rendered.stdout)
    result = box.source(
        f'UMAY=yes; UNIT_MODE=user; DRY_RUN={dry_run}; NO_START=0; DIR="$PWD"; '
        f'START_SKIPPED="{skipped}"; '
        'linux_umay; printf "NOTES:%s" "$NOTES"'
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result, [c for c in box.calls() if c.startswith("systemctl --user")]


def test_a_stopped_bridge_is_started(box: Sandbox):
    _, calls = bridge(box, active=False, same_unit=False)
    assert "systemctl --user enable --now healthos-bridge.service" in calls
    assert not [c for c in calls if " restart " in f"{c} "]


def test_a_running_bridge_is_restarted_when_its_unit_changed(box: Sandbox):
    _, calls = bridge(box, active=True, same_unit=False)
    assert "systemctl --user restart healthos-bridge.service" in calls
    assert "systemctl --user enable --now healthos-bridge.service" not in calls


def test_a_running_bridge_is_left_alone_when_the_app_was_not_started(box: Sandbox):
    result, calls = bridge(box, active=True, same_unit=False, skipped="missing")
    assert not [c for c in calls if "restart" in c or "--now" in c]
    assert "systemctl --user restart healthos-bridge" in result.stdout.split("NOTES:", 1)[1]


def test_a_dry_run_previews_the_restart_and_asks_systemd_nothing(box: Sandbox):
    unit = box.home / ".config/systemd/user/healthos-bridge.service"
    unit.parent.mkdir(parents=True)
    unit.write_text("[Service]\n")
    result, calls = bridge(box, active=True, same_unit=False, dry_run=1)
    assert "a bridge that is running would be restarted" in result.stdout
    assert calls == [] and unit.read_text() == "[Service]\n"


def test_a_running_bridge_with_an_unchanged_unit_gets_the_exact_command(box: Sandbox):
    result, calls = bridge(box, active=True, same_unit=True)
    assert not [c for c in calls if "restart" in c or "--now" in c]
    notes = result.stdout.split("NOTES:", 1)[1]
    assert "keeps the code it started with" in notes
    assert "systemctl --user restart healthos-bridge" in notes
