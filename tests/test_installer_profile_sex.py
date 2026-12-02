"""The installers' profile-sex question (HEALTHOS_PROFILE_SEX, docs/reference/config.md).

Both installers ask the same question with the same rules: male, female or skip; skip is the
default and writes nothing, nothing is guessed; an answer already in `.env` is never replaced
(the app applied it once; a change is made in the dashboard); a value the app would refuse keeps
the stack from starting. install.sh runs in the stubbed sandbox of test_installer_unix; install.ps1
needs `pwsh` and runs its dry run (the only mode outside Windows). The interactive cases answer the
real prompt on a pseudo terminal. Synthetic values only.
"""

from __future__ import annotations

import os
import re
import select
import sys
import time
from pathlib import Path

import pytest
from test_installer_unix import BASH, DRY, HOST_PLATFORM, REAL, Sandbox, parse_env
from test_installer_unix import box as box
from test_installer_windows import PWSH, dry_run, needs_pwsh
from test_installer_windows import checkout as checkout
from test_installer_windows import home as home

ON_UNIX = BASH is not None and not sys.platform.startswith("win")
unix_only = pytest.mark.skipif(not ON_UNIX, reason="bash and a pseudo terminal are required")
KEY = "HEALTHOS_PROFILE_SEX"
SH_CHOICES = ("--lang", "en", "--platform", HOST_PLATFORM, "--mode", "trial", "--sources", "none",
              "--backups", "no", "--autostart", "no", "--umay", "no")  # fmt: skip
PS_CHOICES = ("-Lang", "en", "-Platform", "windows", "-Mode", "trial", "-Sources", "none",
              "-Backups", "no", "-Autostart", "no", "-Umay", "no")  # fmt: skip
NOTE = f"{KEY} already has a value in .env; the new one was not written"
INVALID = f"{KEY} must be male, female or empty"


def on_terminal(argv: list[str], env: dict[str, str], cwd: Path, answers: list[str]) -> str:
    """Runs ARGV with a pseudo terminal as its controlling terminal (so install.sh's /dev/tty
    and PowerShell's Read-Host work) and types each answer at the next `[default]: ` prompt."""
    import pty  # Unix only

    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - the child
        os.chdir(cwd)
        os.execve(argv[0], argv, {**env, "NO_COLOR": "1"})
    out, typed, queries = b"", 0, 0
    deadline = time.monotonic() + 120
    try:
        while time.monotonic() < deadline:
            if select.select([fd], [], [], 0.2)[0]:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    break
                if not data:
                    break
                out += data
                # .NET asks the terminal where the cursor is; answer as a terminal would.
                while out.count(b"\x1b[6n") > queries:
                    queries += 1
                    os.write(fd, b"\x1b[1;1R")
            if typed < len(answers) and out.removesuffix(b"\x1b[6n").endswith(b"]: "):
                os.write(fd, answers[typed].encode() + b"\r")
                typed += 1
                out += b"\n"
    finally:
        _, status = os.waitpid(pid, 0)
        os.close(fd)
    text = re.sub(
        r"\x1b(\[[0-9;?]*[A-Za-z]|[=>]|\][^\x07]*\x07)", "", out.decode("utf-8", "replace")
    )
    assert os.waitstatus_to_exitcode(status) == 0, text
    return text.replace("\r\n", "\n")


def with_answer(path: Path, value: str | None) -> None:
    """Writes an existing .env from the template, with VALUE as the profile answer (None: an
    older .env without the key at all)."""
    template = (path.parent / ".env.example").read_text(encoding="utf-8")
    assert f"\n{KEY}=\n" in template
    line = "" if value is None else f"{KEY}={value}\n"
    path.write_text(template.replace(f"{KEY}=\n", line), encoding="utf-8")


# ---- install.sh ------------------------------------------------------------------------------


def sh_dry(box: Sandbox, *extra: str):
    result = box.run(*DRY, *SH_CHOICES, *extra)
    preview = box.repo / ".env.dry-run"
    return result, (parse_env(preview) if preview.exists() else {})


@unix_only
@pytest.mark.parametrize(("typed", "expected", "plan"), [
    ("", "", "Profile sex: skip (not set)"),
    ("2", "male", "Profile sex: male"),
    ("3", "female", "Profile sex: female"),
])  # fmt: skip
def test_sh_asks_and_writes_only_an_answer(box, typed, expected, plan):
    argv = [BASH, str(box.repo / "install.sh"), "--dry-run", *SH_CHOICES]
    out = on_terminal(argv, box.env, box.repo, [typed, ""])
    assert "only picks the body figure shown on the overview" in out
    assert "change it later in\nthe dashboard" in out and "nothing is guessed" in out
    assert "1) Skip - leave it not set  <- default" in out
    assert plan in out
    assert parse_env(box.repo / ".env.dry-run")[KEY] == expected


@unix_only
def test_sh_asks_in_turkish(box):
    argv = [BASH, str(box.repo / "install.sh"), "--dry-run", *SH_CHOICES[2:], "--lang", "tr"]
    out = on_terminal(argv, box.env, box.repo, ["3", ""])
    assert "Profil cinsiyeti yalnız genel bakışta gösterilen beden figürünü seçer" in out
    assert "1) Atla - belirtilmemiş kalsın" in out and "3) Kadın" in out
    assert parse_env(box.repo / ".env.dry-run")[KEY] == "female"


@unix_only
def test_sh_scripted_runs_take_the_flag_and_default_to_skip(box):
    result, values = sh_dry(box)
    assert result.returncode == 0, result.stdout + result.stderr
    assert values[KEY] == "" and "Profile sex: skip (not set)" in result.stdout
    result, values = sh_dry(box, "--profile-sex", "Female")  # any case, like the app
    assert result.returncode == 0, result.stdout + result.stderr
    assert values[KEY] == "female" and "Profile sex: female" in result.stdout


@unix_only
@pytest.mark.parametrize("value", ["erkek", "m", "other"])
def test_sh_refuses_any_other_flag_value(box, value):
    result = box.run(*DRY, *SH_CHOICES, "--profile-sex", value)
    assert result.returncode == 2
    assert "--profile-sex must be male, female or skip" in result.stderr
    assert not (box.repo / ".env.dry-run").exists()


@unix_only
def test_sh_rerun_keeps_an_existing_answer(box):
    env = box.repo / ".env"
    with_answer(env, "female")
    argv = [BASH, str(box.repo / "install.sh"), *SH_CHOICES, "--no-start"]
    out = on_terminal(argv, box.env, box.repo, [""])  # only "Continue?" is asked
    assert "Choose a number" not in out
    assert "Profile sex: already set in .env, kept (change it in the dashboard)" in out
    assert parse_env(env)[KEY] == "female"
    changed = box.run(*REAL, *SH_CHOICES, "--profile-sex", "male")
    assert changed.returncode == 0, changed.stdout + changed.stderr
    assert parse_env(env)[KEY] == "female" and NOTE in changed.stdout
    skipped = box.run(*REAL, *SH_CHOICES, "--profile-sex", "skip")
    assert parse_env(env)[KEY] == "female" and NOTE not in skipped.stdout
    same = box.run(*REAL, *SH_CHOICES, "--profile-sex", "female")
    assert parse_env(env)[KEY] == "female" and NOTE not in same.stdout


@unix_only
def test_sh_fills_an_empty_or_missing_key(box):
    env = box.repo / ".env"
    with_answer(env, None)  # an .env from before the key existed
    result = box.run(*REAL, *SH_CHOICES, "--profile-sex", "male")
    assert result.returncode == 0, result.stdout + result.stderr
    assert parse_env(env)[KEY] == "male"
    assert env.read_text(encoding="utf-8").count(f"{KEY}=") == 1


@unix_only
def test_sh_does_not_start_with_a_value_the_app_refuses(box):
    env = box.repo / ".env"
    with_answer(env, "erkek")
    result = box.run("--non-interactive", *SH_CHOICES)  # may start: only the value stops it
    assert result.returncode == 0, result.stdout + result.stderr
    assert "NOT started" in result.stdout and INVALID in result.stdout
    assert not [c for c in box.calls() if c.startswith("docker compose up")]
    assert parse_env(env)[KEY] == "erkek"  # reported, never changed
    with_answer(env, " Male ")  # case and spaces do not matter to the app
    ok = box.run(*REAL, *SH_CHOICES)
    assert ok.returncode == 0 and INVALID not in ok.stdout


# ---- install.ps1 -----------------------------------------------------------------------------


def ps_dry(checkout: Path, home: dict[str, str], *extra: str):
    choices = [*PS_CHOICES]
    del choices[choices.index("-Autostart") : choices.index("-Autostart") + 2]  # dry_run sets it
    result, out = dry_run(checkout, home, *choices, *extra)
    return result, (parse_env(out) if out.exists() else {})


@needs_pwsh
@unix_only
@pytest.mark.parametrize(("typed", "expected", "plan"), [
    ("", "", "profile sex skip (not set)"),
    ("2", "male", "profile sex male"),
    ("3", "female", "profile sex female"),
])  # fmt: skip
def test_ps1_asks_and_writes_only_an_answer(checkout, home, typed, expected, plan):
    out_file = checkout.parent / "preview.env"
    argv = [PWSH, "-NoProfile", "-File", str(checkout / "install.ps1"), "-DryRun",
            "-EnvOut", str(out_file), *PS_CHOICES]  # fmt: skip
    out = on_terminal(argv, home, checkout, [typed, ""])
    assert "only picks the body figure shown on the overview" in out
    assert "change it later in the dashboard" in out and "nothing is guessed" in out
    assert "1) Skip - leave it not set" in out
    assert plan in out
    assert parse_env(out_file)[KEY] == expected


@needs_pwsh
def test_ps1_scripted_runs_take_the_flag_and_default_to_skip(checkout, home):
    result, values = ps_dry(checkout, home)
    assert result.returncode == 0, result.stdout + result.stderr
    assert values[KEY] == ""
    result, values = ps_dry(checkout, home, "-ProfileSex", "Female")
    assert result.returncode == 0, result.stdout + result.stderr
    assert values[KEY] == "female"


@needs_pwsh
@pytest.mark.parametrize("value", ["erkek", "m", "other"])
def test_ps1_refuses_any_other_flag_value(checkout, home, value):
    result, values = ps_dry(checkout, home, "-ProfileSex", value)
    assert result.returncode == 2
    assert "-ProfileSex must be male, female or skip" in result.stdout + result.stderr
    assert not values


@needs_pwsh
def test_ps1_rerun_keeps_an_existing_answer_and_refuses_a_bad_one(checkout, home):
    with_answer(checkout / ".env", "female")
    result, values = ps_dry(checkout, home, "-ProfileSex", "male")
    assert result.returncode == 0, result.stdout + result.stderr
    assert values[KEY] == "female" and NOTE in result.stdout
    result, values = ps_dry(checkout, home, "-ProfileSex", "skip")
    assert values[KEY] == "female" and NOTE not in result.stdout
    with_answer(checkout / ".env", None)
    result, values = ps_dry(checkout, home, "-ProfileSex", "male")
    assert values[KEY] == "male"
    with_answer(checkout / ".env", "erkek")
    result, values = ps_dry(checkout, home)
    assert result.returncode == 0, result.stdout + result.stderr
    assert values[KEY] == "erkek" and INVALID in result.stdout


@needs_pwsh
@unix_only
@pytest.mark.parametrize("flag", [None, "male", "FEMALE", "skip"])
def test_both_installers_write_the_same_value(box, checkout, home, flag):
    sh_extra = () if flag is None else ("--profile-sex", flag)
    ps_extra = () if flag is None else ("-ProfileSex", flag)
    sh_result, sh_values = sh_dry(box, *sh_extra)
    ps_result, ps_values = ps_dry(checkout, home, *ps_extra)
    assert sh_result.returncode == ps_result.returncode == 0
    assert sh_values[KEY] == ps_values[KEY] == ("" if flag in (None, "skip") else flag.lower())
