"""Exercise both bootstrap and Compose checks through the installers with fake tools."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from test_installer_unix import BASH, HOST_PLATFORM
from test_installer_windows import CONTRACT, IS_WINDOWS, ROOT, install_fake, needs_pwsh, pwsh
from test_installer_windows import checkout as checkout
from test_installer_windows import home as home

SYNTHETIC_HEAD = "ab" * 20
OTHER_HEAD = "cd" * 20
SOURCE_WARNING = "Content was not verified"
DEFAULT_ORIGIN = "https://github.com/M3rgen/HealthOS.git"
FAKE_GIT = r"""
import json
import os
import shutil
import sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["GIT_CALLS"], "a") as log:
    print(json.dumps(args), file=log)
if args[0] == "--version":
    print("git version 2.45.0")
elif args[0] == "clone":
    shutil.copytree(os.environ["CLONE_FIXTURE"], args[-1])
    Path(args[-1], ".fixture-head").write_text(os.environ["CLONE_HEAD"])
elif args[0] == "-C":
    if args[2:] == ["--git-dir=.git", "rev-parse", "--verify", "HEAD^{commit}"]:
        head = Path(args[1], ".fixture-head")
        if not head.is_file():
            sys.exit(1)
        print(head.read_text())
    elif args[2:] == ["--git-dir=.git", "remote", "get-url", "origin"]:
        origin = os.environ.get("FIXTURE_ORIGIN", "https://example.invalid/synthetic.git")
        if not origin:
            sys.exit(1)
        print(origin)
    elif args[2:] == ["--git-dir=.git", "symbolic-ref", "-q", "--short", "HEAD"]:
        print("fixture-branch")
    elif "--no-optional-locks" in args:
        if args[-1] == r"^filter\..*\.(clean|process)$":
            sys.exit(1)
        assert args[-2:] == ["ls-files", "-v"] or (
            "diff" in args and "--name-only" in args and args[-1] == "--"
        ), args
    elif args[2:4] != ["checkout", "--quiet"]:
        sys.exit(3)
else:
    sys.exit(3)
"""

# This returns the fields of Compose's normalized JSON used by the audit, plus each service's
# environment: the audit never reads it, but its keys (HTTP_PROXY and http_proxy) must not
# make the model unreadable. Read the selected fixture files and profiles on every call to
# verify the start and report inputs.
FAKE_DOCKER = """
import json
import os
import sys
from pathlib import Path

import yaml
from dotenv import dotenv_values

args = sys.argv[1:]
env_file = Path(".env")
files = profiles = ""
if args[:1] == ["compose"]:
    args = args[1:]
    if args[:1] == ["--env-file"]:
        env_file = Path(args[1])
        args = args[2:]
    if args[:1] in (["config"], ["up"]):
        assert "COMPOSE_FILE" not in os.environ and "COMPOSE_PATH_SEPARATOR" not in os.environ
        env = dotenv_values(env_file)
        files = env.get("COMPOSE_FILE", "")
        profiles = os.environ.get("COMPOSE_PROFILES", env.get("COMPOSE_PROFILES", ""))
with open(os.environ["DOCKER_CALLS"], "a") as log:
    print(json.dumps([args, str(Path.cwd()), str(env_file), files, profiles]), file=log)
case = os.environ.get("COMPOSE_FIXTURE")
if args == ["config", "--format", "json"]:
    if "COMPOSE_FIXTURE_JSON" in os.environ:
        print(os.environ["COMPOSE_FIXTURE_JSON"])
        sys.exit()
    if case == "unresolved":
        sys.exit(5)
    if case == "malformed":
        print('{"services": {"app": {}},')
        sys.exit()
    if case == "wrong-shape":
        print('{"services": {"app": {"ports": ["8000:8000"]}}}')
        sys.exit()
    services, networks = {}, {}
    assert files, "expected installer-selected Compose files"
    for filename in files.split(env["COMPOSE_PATH_SEPARATOR"]):
        config = yaml.safe_load(Path(filename).read_text())
        for name, spec in config.get("networks", {}).items():
            networks.setdefault(name, {}).update(spec or {})
        for name, spec in config["services"].items():
            if spec.get("profiles") and not set(spec["profiles"]) & set(profiles.split(",")):
                continue
            service = services.setdefault(name, {})
            if "network_mode" in spec:
                service["network_mode"] = spec["network_mode"]
            environment = spec.get("environment") or {}
            if isinstance(environment, list):
                environment = dict((item.split("=", 1) + [None])[:2] for item in environment)
            service.setdefault("environment", {}).update(
                {key: None if value is None else str(value) for key, value in environment.items()}
            )
            for binding in spec.get("ports", []):
                binding = binding.replace("${APP_PORT:-8000}", "8000")
                address, published, target = ("::1", *binding[6:].split(":")) if (
                    binding.startswith("[::1]:")
                ) else ([""] + binding.split(":"))[-3:]
                port = {"target": int(target.split("/")[0]), "published": published}
                if address:
                    port["host_ip"] = address
                service.setdefault("ports", []).append(port)
    print(json.dumps({"services": services, "networks": networks}, indent=2))
elif args == ["config", "--environment"]:
    print(f"COMPOSE_FILE={files}")
    print(f"COMPOSE_PROFILES={profiles}")
elif args[:1] == ["up"]:
    print("Synthetic Compose up executed")
elif args[:1] == ["info"]:
    print("fixture-WSL2")
elif args[:1] in (["build"], ["run"]):
    raise AssertionError("this fixture must not start the Apple token container")
else:
    assert args[:1] in (["version"], ["context"], ["up"]), args
"""


class Installer:
    def __init__(self, tmp_path, checkout, home, platform):
        self.root = tmp_path
        self.repo = checkout
        self.platform = platform
        self.env = home
        self.git_log = tmp_path / "git.calls"
        self.docker_log = tmp_path / "docker.calls"
        tools = tmp_path / "tools"
        tools.mkdir()
        self.env.update(
            PATH=f"{tools}{os.pathsep}{home['PATH']}",
            GIT_CALLS=str(self.git_log),
            DOCKER_CALLS=str(self.docker_log),
            CLONE_FIXTURE=str(checkout),
            CLONE_HEAD=SYNTHETIC_HEAD,
            POWERSHELL_TELEMETRY_OPTOUT="1",
        )
        install_fake(tools, "git", FAKE_GIT)
        install_fake(tools, "docker", FAKE_DOCKER)
        install_fake(tools, "curl", "pass\n")
        install_fake(tools, "wsl", "pass\n")
        if platform == "unix":
            self.script = tmp_path / "install.sh"
            self.script.write_bytes((ROOT / self.script.name).read_bytes())
        else:
            self.script = tmp_path / "install.ps1"
            source = (ROOT / self.script.name).read_text()
            # Exercise Windows orchestration on Unix without touching a real OS setting or URL.
            self.script.write_text(
                source.replace(
                    "if (-not (Test-IsWindowsHost) -and -not $DryRun) {", "if ($false) {"
                ).replace(
                    "function Start-Stack {",
                    "function Invoke-WebRequest { [pscustomobject]@{ StatusCode = 200 } }\n"
                    "function Start-Stack {",
                )
            )

    def run(self, *args):
        mode = () if "--mode" in args else ("--mode", "trial")
        args = (
            "--non-interactive",
            *mode,
            "--backups",
            "no",
            "--autostart",
            "no",
            *args,
        )
        if self.platform == "windows":
            flags = (f"-{CONTRACT[arg]}" if arg in CONTRACT else arg for arg in args)
            return pwsh("-File", str(self.script), *flags, env=self.env, cwd=self.root)
        return subprocess.run(
            [BASH, str(self.script), "--platform", HOST_PLATFORM, *args],
            cwd=self.root,
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    def calls(self, tool):
        path = self.git_log if tool == "git" else self.docker_log
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def override(self, spec):
        filename = "synthetic-override.yml"
        separator = ":" if self.platform == "unix" else ";"
        (self.repo / filename).write_text(yaml.safe_dump({"services": {"test-sidecar": spec}}))
        (self.repo / ".env").write_text(
            f"COMPOSE_FILE=docker-compose.yml{separator}{filename}\n"
            f"COMPOSE_PATH_SEPARATOR={separator}\n"
            "COMPOSE_PROFILES=unused-profile\n"
            "POSTGRES_APP_USER=synthetic_runtime_role\n"
        )


@pytest.fixture(
    params=[
        pytest.param(
            "unix", marks=pytest.mark.skipif(IS_WINDOWS or BASH is None, reason="Unix Bash needed")
        ),
        pytest.param("windows", marks=needs_pwsh),
    ]
)
def installer(request, tmp_path, checkout, home):
    return Installer(tmp_path, checkout, home, request.param)


@pytest.mark.parametrize("expected", [SYNTHETIC_HEAD.upper(), OTHER_HEAD])
def test_bootstrap_verifies_the_cloned_commit_before_configuration(installer, expected):
    target = installer.root / "new-checkout"
    ps_cache = Path(installer.env["HOME"]) / ".cache" / "powershell"

    def outside_clone():
        return {
            p: p.read_bytes()
            for p in installer.root.rglob("*")
            if p.is_file()
            and target not in p.parents
            and ps_cache not in p.parents
            and p not in (installer.git_log, installer.docker_log)
        }

    before = outside_clone()
    result = installer.run(
        "--dir", str(target), "--expect-commit", expected, "--no-start", "--apple-receiver", "yes"
    )
    git = [args for args in installer.calls("git") if args != ["--version"]]
    assert git[0][0] == "clone"
    verification = [args for args in git if "rev-parse" in args]
    assert verification == [
        ["-C", str(target), "--git-dir=.git", "rev-parse", "--verify", "HEAD^{commit}"]
    ]
    if installer.platform == "unix":
        assert git[1][2:4] == ["checkout", "--quiet"]
    assert (target / ".fixture-head").read_text() == SYNTHETIC_HEAD
    worktree_commands = [args for args in git if "--no-optional-locks" in args]
    if expected.lower() == SYNTHETIC_HEAD:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (target / ".env").exists()
        assert SOURCE_WARNING not in result.stdout
        assert [cmd[14] for cmd in worktree_commands] == ["config", "diff", "diff", "ls-files"]
        assert worktree_commands[1][-3:] == ["--cached", "HEAD", "--"]
        assert "--cached" not in worktree_commands[2]
        assert git.index(verification[0]) < git.index(worktree_commands[0])
    else:
        assert result.returncode == 1, result.stdout + result.stderr
        for detail in (expected, SYNTHETIC_HEAD, "repository https://", "ref v"):
            assert detail in result.stderr
        assert not (target / ".env").exists()
        assert not worktree_commands
        assert outside_clone() == before
        assert not [args for args, *_ in installer.calls("docker") if args[0] in {"up", "run"}]


@pytest.mark.parametrize("value", ["abcd", "nothex" * 6 + "zzzz", ""])
def test_invalid_commit_is_rejected_before_clone(installer, value):
    target = installer.root / "bad-commit"
    result = installer.run("--dir", str(target), "--expect-commit", value, "--no-start")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "40 hexadecimal characters" in result.stderr
    assert not target.exists()
    assert not [args for args in installer.calls("git") if args[0] == "clone"]


def test_mismatched_head_is_reported_even_if_the_clone_lacks_install_files(installer):
    fixture = installer.root / "empty-tree"
    fixture.mkdir()
    installer.env["CLONE_FIXTURE"] = str(fixture)
    target = installer.root / "new-checkout"
    result = installer.run("--dir", str(target), "--expect-commit", OTHER_HEAD, "--no-start")
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"expected {OTHER_HEAD}, found {SYNTHETIC_HEAD}" in result.stderr
    assert not (target / ".env").exists()


def test_existing_checkout_compares_the_current_head_without_moving_it(installer):
    head = installer.repo / ".fixture-head"
    head.write_text(OTHER_HEAD)
    installer.env["HEALTHOS_EXPECT_COMMIT"] = SYNTHETIC_HEAD
    result = installer.run("--dir", str(installer.repo), "--no-start")
    assert result.returncode == 1, result.stdout + result.stderr
    for detail in (SYNTHETIC_HEAD, OTHER_HEAD, "example.invalid/synthetic.git", "fixture-branch"):
        assert detail in result.stderr
    assert head.read_text() == OTHER_HEAD
    assert not (installer.repo / ".env").exists()
    assert not [args for args, *_ in installer.calls("docker") if args[0] in {"up", "run", "build"}]
    assert not [args for args in installer.calls("git") if "checkout" in args or "clone" in args]


@pytest.mark.parametrize("observed", [None, OTHER_HEAD, SYNTHETIC_HEAD])
def test_dry_run_checks_existing_head_before_using_checkout(installer, observed):
    if observed is not None:
        (installer.repo / ".fixture-head").write_text(observed)
    marker = installer.repo / "helper-loaded"
    if installer.platform == "windows":
        helper = installer.repo / "deploy/windows/common.ps1"
        helper.write_text(
            "Set-Content -LiteralPath (Join-Path $PSScriptRoot '../../helper-loaded') "
            "-Value 'ran'\n" + helper.read_text()
        )
    result = installer.run(
        "--dir", str(installer.repo), "--dry-run", "--expect-commit", SYNTHETIC_HEAD
    )
    matches = observed == SYNTHETIC_HEAD
    assert result.returncode == (0 if matches else 1), result.stdout + result.stderr
    assert "would verify HEAD" not in result.stdout
    assert any("rev-parse" in args for args in installer.calls("git"))
    assert (installer.repo / ".env.dry-run").exists() is matches
    if installer.platform == "windows":
        assert marker.exists() is matches
    if matches:
        assert SOURCE_WARNING not in result.stdout
    else:
        assert f"found {observed or 'unavailable'}" in result.stderr
        assert not installer.calls("docker")


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize("custom", [False, True])
def test_unpinned_custom_ref_warns_before_start_and_in_summary(installer, dry, custom):
    target = installer.root / "new-checkout"
    args = ["--dir", str(target), "--sources", "none", "--umay", "no"]
    if installer.platform == "windows":
        helper = installer.repo / "deploy/windows/common.ps1"
        helper.write_text("Write-Host 'Synthetic checkout helper loaded'\n" + helper.read_text())
    if dry:
        args.append("--dry-run")
    if custom:
        args.extend(("--ref", "fixture-branch"))
    result = installer.run(*args)
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout
    warnings = [i for i, line in enumerate(output.splitlines()) if SOURCE_WARNING in line]
    assert len(warnings) == (1 if dry else 2) * int(custom)
    if not dry:
        lines = output.splitlines()
        compose_up = lines.index("Synthetic Compose up executed")
        assert any(cmd[:1] == ["up"] for cmd, *_ in installer.calls("docker"))
        if custom:
            (plan_warning, summary_warning) = warnings
            source_plan = output.index("== Source plan")
            assert source_plan < output.index(SOURCE_WARNING)
            assert plan_warning < compose_up < summary_warning
            if installer.platform == "windows":
                assert (
                    plan_warning
                    < lines.index("Synthetic checkout helper loaded")
                    < lines.index("== Checking this computer")
                )
            else:
                assert plan_warning < lines.index("== Preflight checks ==")
    assert (target / ".env").exists() is not dry


@pytest.mark.parametrize("origin", ["https://example.invalid/synthetic.git", "", DEFAULT_ORIGIN])
def test_existing_checkout_uses_its_own_origin(installer, origin):
    installer.env["FIXTURE_ORIGIN"] = origin
    # A clone-only flag does not change the source of an existing official checkout.
    custom_ref = ("--ref", "fixture-branch") if origin == DEFAULT_ORIGIN else ()
    result = installer.run("--dir", str(installer.repo), "--no-start", *custom_ref)
    assert result.returncode == 0, result.stdout + result.stderr
    expected_call = ["-C", str(installer.repo), "--git-dir=.git", "remote", "get-url", "origin"]
    assert expected_call in installer.calls("git")
    if origin == DEFAULT_ORIGIN:
        assert SOURCE_WARNING not in result.stdout
    else:
        assert result.stdout.count(SOURCE_WARNING) == 2
        preflight = (
            "Checking this computer" if installer.platform == "windows" else "Preflight checks"
        )
        assert result.stdout.index(SOURCE_WARNING) < result.stdout.index(f"== {preflight}")


def test_dry_run_prints_expected_commit_without_cloning(installer):
    installer.env["HEALTHOS_EXPECT_COMMIT"] = SYNTHETIC_HEAD
    target = installer.root / "new-checkout"
    result = installer.run("--dir", str(target), "--dry-run", "--ref", "main")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"would verify HEAD against commit {SYNTHETIC_HEAD}" in result.stdout
    assert "Content was not verified" not in result.stdout
    assert not target.exists()
    assert all(args == ["--version"] for args in installer.calls("git"))


@pytest.mark.skipif(IS_WINDOWS or BASH is None, reason="Unix Bash needed")
def test_custom_unix_repository_without_commit_warns(tmp_path, checkout, home):
    installer = Installer(tmp_path, checkout, home, "unix")
    installer.env["HEALTHOS_REPO_URL"] = "https://example.invalid/synthetic.git"
    result = installer.run("--dir", str(installer.root / "new-checkout"), "--dry-run")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("Content was not verified") == 1


def config_and_up(installer):
    return [
        (args, cwd, env_file, files, profiles)
        for args, cwd, env_file, files, profiles in installer.calls("docker")
        if args[:1] in (["config"], ["up"])
    ]


@pytest.mark.parametrize(
    ("override", "target", "binding"),
    [
        ({"ports": ["0.0.0.0:8000:8000"]}, "8000", "0.0.0.0:8000"),
        ({"ports": ["8000:8000"]}, "8000", "*:8000"),
        ({"network_mode": "host"}, "-", "network_mode: host"),
    ],
)
def test_unsafe_override_is_rejected_and_never_runs_a_container(
    installer, override, target, binding
):
    installer.override({**override, "profiles": ["audit-profile"]})
    installer.env.update(
        COMPOSE_FILE="caller-file-is-ignored.yml",
        COMPOSE_PROFILES="audit-profile",
        HEALTHOS_ALLOW_NON_LOOPBACK_PORTS="1",
        ALLOW_NON_LOOPBACK_PORTS="1",
    )
    result = installer.run("--dir", str(installer.repo), "--apple-receiver", "yes")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Compose port check blocked startup" in result.stderr
    for detail in (
        "test-sidecar",
        "COMPOSE_PROFILES=audit-profile",
        "synthetic-override.yml",
    ):
        assert detail in result.stdout
    if target == "-":
        assert f"test-sidecar uses {binding}" in result.stdout
    else:
        for detail in (f"container port {target}", f"host binding {binding}", "127.0.0.1:"):
            assert detail in result.stdout
    assert not [args for args, *_ in installer.calls("docker") if args[0] in {"up", "run", "build"}]


@pytest.mark.parametrize(
    "flags, override, warning",
    [
        ((), None, False),
        ((), {"ports": ["[::1]:8000:8000"]}, False),
        ((), {"profiles": ["audit-profile"], "expose": ["8000"]}, False),
        (("--allow-non-loopback-ports",), {"ports": ["8000:8000"]}, True),
    ],
)
def test_start_uses_the_checked_files_and_profiles(installer, flags, override, warning):
    if override:
        installer.override(override)
    installer.env.update(
        COMPOSE_PROFILES="audit-profile", COMPOSE_AUDIT_ENV="caller-preview-is-ignored.env"
    )
    result = installer.run("--dir", str(installer.repo), *flags)
    assert result.returncode == 0, result.stdout + result.stderr
    calls = config_and_up(installer)
    assert calls[0][0] == ["config", "--format", "json"]
    assert calls[-1][0] == ["up", "-d", "--build"]
    assert calls[0][1:] == calls[-1][1:]
    assert "docker-compose.dev.yml" in calls[-1][3]
    assert ("synthetic-override.yml" in calls[-1][3]) is bool(override)
    if warning:
        assert "COMPOSE_PROFILES=audit-profile" in result.stdout
    else:
        assert "Compose port check passed" in result.stdout


def test_default_full_mode_passes_without_trial_or_webhook_ports(installer):
    result = installer.run("--dir", str(installer.repo), "--mode", "full")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Compose port check passed" in result.stdout
    config, up = config_and_up(installer)
    assert config[1:] == up[1:]
    assert config[3] == "docker-compose.yml"


def test_bundled_webhook_profile_is_flagged_for_its_published_ports(installer):
    installer.env["COMPOSE_PROFILES"] = "webhook"
    result = installer.run("--dir", str(installer.repo), "--mode", "full", "--no-start")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Compose port check blocked startup" in result.stderr
    findings = [line for line in result.stdout.splitlines() if "(COMPOSE_FILE=" in line]
    assert len(findings) == 3
    assert all("Compose service caddy, container port" in line for line in findings)
    assert "host binding *:80 " in findings[0]
    assert all("host binding *:443 " in line for line in findings[1:])


@pytest.mark.parametrize("mode", ["--no-start", "--dry-run"])
def test_garmin_and_apple_overrides_are_checked_without_starting(installer, mode):
    key = installer.root / "garmin-key"
    key.write_text("synthetic fixture only\n")
    key.chmod(0o600)
    result = installer.run(
        "--dir",
        str(installer.repo),
        mode,
        "--sources",
        "garmin,apple",
        "--apple-receiver",
        "yes",
        "--garmin-key-file",
        str(key),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Compose port check passed" in result.stdout
    [(args, _, env_file, files, _)] = config_and_up(installer)
    assert args == ["config", "--format", "json"]
    assert ("dry-run" in env_file) is (mode == "--dry-run")
    assert "docker-compose.garmin.yml" in files
    assert "docker-compose.apple.yml" in files
    assert not [args for args, *_ in installer.calls("docker") if args[0] in {"up", "run", "build"}]


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("unresolved", "could not resolve the configuration"),
        ("malformed", "unreadable Compose JSON or port model"),
        ("wrong-shape", "unreadable Compose JSON or port model"),
    ],
)
def test_unreadable_or_unresolved_models_stop_even_with_override(installer, case, message):
    installer.env["COMPOSE_FIXTURE"] = case
    result = installer.run("--dir", str(installer.repo), "--allow-non-loopback-ports")
    assert result.returncode == 1, result.stdout + result.stderr
    assert message in result.stderr
    assert [call[0] for call in config_and_up(installer)] == [["config", "--format", "json"]]


@pytest.mark.parametrize(
    "model",
    [
        '{"services":{"app":{"ports":[{"target":8000,"host_ip":"::","host_ip":"::1"}]}}}',
        '{"services":{"app":{"network_mode":"host"}},"services":{}}',
        '{"services":{"app":{"network_mode":"host"},"app":{}}}',
        '{"services":{"app":{"network_mode":"host","network_mode":"bridge"}}}',
        r'{"services":{"app":{"ports":[{"target":8000,"host_\u0069p":"::1"}]}}}',
    ],
    ids=["port-key", "project-key", "service-name", "service-key", "escaped-key"],
)
def test_ambiguous_json_keys_fail_the_port_check(installer, model):
    installer.env["COMPOSE_FIXTURE_JSON"] = model
    result = installer.run("--dir", str(installer.repo), "--allow-non-loopback-ports")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "unreadable Compose JSON or port model" in result.stderr
    assert [call[0] for call in config_and_up(installer)] == [["config", "--format", "json"]]


def test_port_check_keeps_object_scopes_and_ignores_json_inside_strings(installer):
    installer.env["COMPOSE_FIXTURE_JSON"] = (
        r'{"name":"example \"services\": {[]}", "services":{'
        r'"app":{"ports":[{"target":8000,"host_ip":"::1"},{"target":8080,"host_ip":"::1"}],'
        r'"labels":{"host_ip":"example","host_ip":"another"}}, "other":{"ports":[]}}}'
    )
    result = installer.run("--dir", str(installer.repo), "--no-start")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Compose port check passed" in result.stdout
