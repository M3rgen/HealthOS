"""scripts/hooks/pre-push runs in a known environment, whatever the caller's environment holds.

Review round 3: the caller's environment must not choose the hook's shell, interpreter or
helpers. Each reproduction pushes a private fresh-root release tag through the installed hook
with a real `git push` to a local bare receiver behind a fake ssh; no network.
"""

import difflib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from support.hook_harness import FIXTURE_PATH, FIXTURE_VARIABLES, harness_hook
from support.refusals import GIT_PUSH_LINES, refused
from support.snapshot_receipts import record_snapshot
from test_branch_scripts import ROOT, Repo
from test_github_publication import (
    GITHUB_URL,
    PRIVATE_URL,
    SCANNER,
    ZERO,
    git_push,
    git_shim,
    installed_hook,
    push,
    record_gate,
    remote_refs,
    scanner,
)
from test_github_publication import branch_repo as branch_repo
from test_github_publication import repo as repo
from test_snapshot_receipt_attacks import has_object, receipted_release


def private_release_tag(repo: Repo) -> tuple[Path, str]:
    """A receiver with the public base, and a release tag on a private root ready to push."""
    receiver, _, private = receipted_release(repo)
    repo.git("tag", "-a", "-m", "Release", "v1.0.0", private)
    record_gate(repo, private)
    return receiver, private


def refused_and_absent(repo: Repo, receiver: Path, private: str) -> None:
    before = remote_refs(receiver, repo)
    result = git_push(repo, "published", "refs/tags/v1.0.0")
    assert result.returncode != 0, result.stderr
    # The real check refused it, in a known environment: not a refusal of the environment.
    assert refused(result, "pre-push", "tag-off-branch", allow=GIT_PUSH_LINES)
    assert remote_refs(receiver, repo) == before
    assert not has_object(receiver, repo, private)


def test_bash_env_cannot_end_the_hook_early(repo: Repo) -> None:
    receiver, private = private_release_tag(repo)
    startup = Path(repo.env["HOME"]) / "startup.sh"
    startup.write_text("exit 0\n")
    repo.env["BASH_ENV"] = str(startup)
    repo.env["ENV"] = str(startup)
    refused_and_absent(repo, receiver, private)


def test_a_bash_first_on_path_cannot_stand_in_for_the_hook_shell(repo: Repo) -> None:
    receiver, private = private_release_tag(repo)
    shells = Path(repo.env["HOME"]) / "shells"
    shells.mkdir()
    (shells / "bash").write_text("#!/bin/sh\nexit 0\n")
    (shells / "bash").chmod(0o755)
    repo.env["PATH"] = f"{shells}:{repo.env['PATH']}"
    refused_and_absent(repo, receiver, private)


def test_pythonpath_cannot_end_the_hook_early(repo: Repo) -> None:
    receiver, private = private_release_tag(repo)
    site = Path(repo.env["HOME"]) / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text("import os\nos._exit(0)\n")
    repo.env["PYTHONPATH"] = str(site)
    refused_and_absent(repo, receiver, private)


@pytest.mark.skipif(sys.platform != "darwin", reason="DEVELOPER_DIR steers the macOS xcrun shims")
def test_developer_dir_cannot_choose_the_python(repo: Repo) -> None:
    receiver, private = private_release_tag(repo)
    app = Path(repo.env["HOME"]) / "Fixture.app/Contents"
    tools = app / "Developer/usr/bin"
    tools.mkdir(parents=True)
    (app / "Info.plist").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<plist version="1.0"><dict>'
        "<key>CFBundleIdentifier</key><string>com.apple.dt.Xcode</string>"
        "<key>CFBundleShortVersionString</key><string>26.0</string>"
        "<key>CFBundleVersion</key><string>1</string></dict></plist>\n"
    )
    for name, body in (
        ("python3", "exit 0"),
        ("xcrun", "exit 0"),
        ("xcodebuild", f'for a do last=$a; done\necho "{tools}/$last"'),
    ):
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o755)
    repo.env["DEVELOPER_DIR"] = str(app / "Developer")
    refused_and_absent(repo, receiver, private)


# --- the structure: allowlist, one re-run, stdin and arguments ----------------------------------

HOOK = ROOT / "scripts/hooks/pre-push"


def hook_allowlist(text: str) -> set[str]:
    body = re.search(r"^HOOK_ENVIRONMENT=\(\n(.*?)^\)", text, re.MULTILINE | re.DOTALL)
    assert body
    return set(body[1].split())


def hook_set_names(text: str) -> set[str]:
    rerun = text.split('hook_decision="$(/usr/bin/env -i', 1)[1].split("/bin/bash -p", 1)[0]
    exec_path = re.findall(r'hook_kept\+=\("(HEALTHOS_[A-Z_]+)=', text)
    return set(re.findall(r"([A-Z_]+)=", rerun)) | set(exec_path)


def documented(treatment: str) -> set[str]:
    text = (ROOT / "docs/DEVELOPMENT.md").read_text(encoding="utf-8")
    table = text.split("*The hook's environment.*", 1)[1].split("\n\n", 1)[1].split("\n\n", 1)[0]
    names: set[str] = set()
    for row in table.splitlines()[2:]:
        cells = [cell.strip() for cell in row.strip("|").split("|")]
        if cells[1] == treatment:
            names.update(re.findall(r"`([A-Z_*]+)`", cells[0]))
    return names


def hook_destination_config(text: str) -> set[str]:
    body = re.search(r"^HOOK_DESTINATION_CONFIG=\(\n(.*?)^\)", text, re.MULTILINE | re.DOTALL)
    assert body and "GIT_CONFIG_(KEY|VALUE)_" in text
    return set(body[1].split()) | {"GIT_CONFIG_KEY_*", "GIT_CONFIG_VALUE_*"}


def test_allowlist_and_documentation_are_the_same_set() -> None:
    text = HOOK.read_text(encoding="utf-8")
    assert documented("kept") == hook_allowlist(text)
    assert documented("kept, destination calls only") == hook_destination_config(text)
    assert (
        documented("set")
        == hook_set_names(text)
        == {
            "PATH",
            "LC_ALL",
            "LANG",
            "HEALTHOS_PRE_PUSH_CLEAN",
            "HEALTHOS_PRE_PUSH_EXEC_PATH",
        }
    )
    for dropped in ("BASH_ENV", "DEVELOPER_DIR", "GIT_EXEC_PATH", "GIT_REPLACE_REF_BASE", "IFS"):
        assert dropped in documented("dropped")


def test_test_copies_differ_from_the_shipped_hook_in_two_lines_only(repo: Repo) -> None:
    shipped = HOOK.read_text(encoding="utf-8")
    copied = (repo.path / "scripts/hooks/pre-push").read_text(encoding="utf-8")
    assert copied == harness_hook(shipped)
    diff = [
        line
        for line in difflib.unified_diff(shipped.splitlines(), copied.splitlines(), lineterm="")
        if line[:1] in "+-" and line[:3] not in ("+++", "---")
    ]
    assert [line[0] for line in diff] == ["-", "+", "+"], diff  # PATH line; one allowlist line
    assert hook_allowlist(copied) == hook_allowlist(shipped) | set(FIXTURE_VARIABLES)
    assert shipped.startswith("#!/bin/bash -p\n")


def environment_probe(repo: Repo) -> Path:
    """The git shim records the arguments and environment of every git call the hook makes."""
    probes = Path(repo.env["HOME"]) / "probes"
    probes.mkdir()
    git_shim(
        repo,
        f'{{ printf "args %s\\n" "$*"; env; }} > "{probes}/$$.$(od -An -N4 -tu4 /dev/urandom'
        ' | tr -d " ")"',
    )
    return probes


DESTINATION_CALLS = (
    "args config --get core.sshCommand",
    "args config --get ssh.variant",
    "args config --get remote.",
    "args ls-remote",
)


def probe_dumps(probes: Path) -> list[tuple[str, set[str], str]]:
    dumps = []
    for path in probes.iterdir():
        text = path.read_text()
        names = {line.split("=", 1)[0] for line in text.splitlines()[1:] if "=" in line}
        dumps.append((text.splitlines()[0], names, text))
    return dumps


def test_unknown_variables_reach_no_python_check_and_no_verifier(repo: Repo) -> None:
    base = repo.git("rev-parse", "main")
    tip = repo.git("commit-tree", f"{base}^{{tree}}", "-p", base, "-m", "Fixture snapshot")
    repo.git("update-ref", "refs/heads/github-main", tip)
    record_snapshot(repo, tip)
    record_gate(repo, tip)
    probes = environment_probe(repo)
    stray = {
        "ZZ_UNKNOWN_FIXTURE": "1",
        "PYTHONSTARTUP": "/nonexistent",
        "GIT_TRACE": "0",
        "HEALTHOS_REQUIRE_GITLEAKS": "1",
    }
    repo.env.update(stray, GIT_CONFIG_PARAMETERS="'color.ui=never'")
    result = push(repo, f"refs/heads/github-main {tip} refs/heads/main {base}\n")
    assert result.returncode == 0, result.stderr
    dumps = probe_dumps(probes)
    assert any("core.commitGraph=false" in text for _, _, text in dumps)  # the verifier's calls
    path_line = f"PATH={FIXTURE_PATH.strip(chr(34)).replace('$HOME', repo.env['HOME'])}"
    for args, names, text in dumps:
        assert not names & set(stray), (args, names & set(stray))
        assert path_line in text
        # The push's own configuration reaches only the calls that classify its destination.
        assert ("GIT_CONFIG_PARAMETERS" in names) is args.startswith(DESTINATION_CALLS), args
    assert any(args.startswith(DESTINATION_CALLS) for args, _, _ in dumps)


def test_push_configuration_cannot_bring_back_replacement_objects(repo: Repo) -> None:
    receiver, snapshot, private = receipted_release(repo)
    repo.git("tag", "-a", "-m", "Decoy", "decoy", snapshot)
    repo.git("tag", "-a", "-m", "Release", "v1.0.0", private)
    repo.git("replace", "-f", repo.git("rev-parse", "v1.0.0"), repo.git("rev-parse", "decoy"))
    config = Path(repo.env["HOME"]) / "replace.cfg"
    config.write_text("[core]\n\tuseReplaceRefs = true\n")
    repo.env["GIT_CONFIG_GLOBAL"] = str(config)
    result = subprocess.run(
        ["git", "-c", "core.useReplaceRefs=true", "push", "published", "refs/tags/v1.0.0"],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert refused(result, "pre-push", "tag-off-branch", allow=GIT_PUSH_LINES)
    assert not has_object(receiver, repo, private)


@pytest.mark.skipif(SCANNER is None, reason="real gitleaks runs git log -p, where textconv applies")
def test_push_configuration_runs_no_program_in_the_object_calls(repo: Repo) -> None:
    """Aliases, fsmonitor, pagers, external diffs and textconv given to the push never run.

    Real Gitleaks runs `git log -p`, which applies a textconv driver named in the caller's
    configuration (checked by hand: it does, without the hook's stripping).
    """
    assert SCANNER
    scanner(repo).unlink()
    scanner(repo).symlink_to(SCANNER)
    base = repo.git("rev-parse", "main")
    repo.git("switch", "-q", "--detach")
    repo.commit("textconv fixture", {".gitattributes": "* diff=fixture\n"})
    tip = repo.git("rev-parse", "HEAD")
    repo.git("update-ref", "refs/heads/github-main", tip)
    record_snapshot(repo, tip)
    record_gate(repo, tip)
    ran = Path(repo.env["HOME"]) / "probe-ran"
    probe = Path(repo.env["HOME"]) / "probe"
    probe.write_text(f'#!/bin/sh\necho "$*" >> "{ran}"\nexit 0\n')
    probe.chmod(0o755)
    settings = [
        f"core.fsmonitor={probe}",
        f"core.pager={probe}",
        f"diff.external={probe}",
        f"diff.fixture.textconv={probe}",
        f"alias.rev-parse=!{probe}",
        f"alias.cat-file=!{probe}",
        f"core.alternateRefsCommand={probe}",
        f"gpg.program={probe}",
    ]
    repo.env["GIT_CONFIG_PARAMETERS"] = " ".join(f"'{setting}'" for setting in settings)
    result = push(repo, f"refs/heads/github-main {tip} refs/heads/main {base}\n")
    assert result.returncode == 0, result.stderr
    assert not ran.exists(), ran.read_text()


def test_the_second_run_refuses_rather_than_loops(repo: Repo) -> None:
    repo.env.update(HEALTHOS_PRE_PUSH_CLEAN="1", ZZ_UNKNOWN_FIXTURE="1")
    oid = repo.git("rev-parse", "eklenti/x")
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    result = push(repo, f"refs/heads/eklenti/x {oid} refs/heads/x {ZERO}\n", "mirror", PRIVATE_URL)
    assert refused(result, "pre-push", "environment-unknown", status=1)


def test_rerun_keeps_standard_input_and_arguments(repo: Repo) -> None:
    """Many unknown variables force the re-run; the decision still uses Git's lines and address."""
    repo.env.update({f"ZZ_FIXTURE_{number}": "x" for number in range(20)})
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    oid = repo.git("rev-parse", "eklenti/x")
    line = f"refs/heads/eklenti/x {oid} refs/heads/x {ZERO}\n"
    assert push(repo, line, "mirror", PRIVATE_URL).returncode == 0
    refused = push(repo, line, "mirror", GITHUB_URL)
    assert refused.returncode == 1 and "1 new private commit" in refused.stderr
    damaged = push(repo, line.rstrip("\n"), "mirror", PRIVATE_URL)
    assert damaged.returncode == 1 and "incomplete Git ref update list" in damaged.stderr


def test_an_already_known_environment_runs_without_a_second_start(repo: Repo) -> None:
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    oid = repo.git("rev-parse", "eklenti/x")
    known = {
        "HOME": repo.env["HOME"],
        "PATH": FIXTURE_PATH.strip('"').replace("$HOME", repo.env["HOME"]),
        "LC_ALL": "C",
        "LANG": "C",
        "TMPDIR": repo.env["TMPDIR"],
        "FIXTURE_GIT": repo.env["FIXTURE_GIT"],
        "HEALTHOS_PRE_PUSH_CLEAN": "1",  # a re-run would refuse if anything were unknown
    }
    result = subprocess.run(
        ["/bin/bash", "-p", "scripts/hooks/pre-push", "mirror", PRIVATE_URL],
        input=f"refs/heads/eklenti/x {oid} refs/heads/x {ZERO}\n",
        cwd=repo.path,
        env=known,
        capture_output=True,
        text=True,
        check=False,
    )
    # It ran the checks itself (no second start, no environment refusal), but a run that was not
    # started by the supervisor has no approval channel, so even an exempt push is refused.
    assert refused(result, "pre-push", "no-approval-channel")


def test_exec_path_is_refused_for_github_and_free_for_the_private_mirror(repo: Repo) -> None:
    receiver = installed_hook(repo)
    real = subprocess.run(
        ["git", "--exec-path"], env=repo.env, capture_output=True, text=True, check=True
    ).stdout.strip()
    # A folder of one's own whose helpers are the real ones: what a wrapper would start from.
    helpers = Path(repo.env["HOME"]) / "helpers"
    helpers.mkdir()
    for program in Path(real).iterdir():
        (helpers / program.name).symlink_to(program)
    tip = repo.git("rev-parse", "github-main")
    record_snapshot(repo, tip)
    record_gate(repo, tip)
    result = subprocess.run(
        ["git", f"--exec-path={helpers}", "push", "published", "github-main:refs/heads/main"],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0 and "git --exec-path or GIT_EXEC_PATH" in result.stderr
    assert remote_refs(receiver, repo) == ""
    mirror = repo.path.parent / "exec-mirror.git"
    repo.git("init", "-q", "--bare", str(mirror))
    repo.git("config", "--add", "healthos.privatePushUrl", mirror.as_uri())
    allowed = subprocess.run(
        ["git", f"--exec-path={helpers}", "push", mirror.as_uri(), "eklenti/x"],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert allowed.returncode == 0, allowed.stderr


def test_a_python_that_cannot_run_is_named(repo: Repo) -> None:
    """The message when /usr/bin/python3 exists but does not run (here a stand-in that fails)."""
    broken = Path(repo.env["HOME"]) / "broken-python3"
    broken.write_text("#!/bin/sh\nexit 1\n")
    broken.chmod(0o755)
    hook = repo.path / "scripts/hooks/pre-push"
    hook.write_text(hook.read_text().replace("PYTHON=/usr/bin/python3", f"PYTHON={broken}", 1))
    result = push(repo, "", "mirror", PRIVATE_URL)
    assert refused(result, "pre-push", "python-unusable", status=1)
    assert os.access(broken, os.X_OK)


def shipped_tool(name: str) -> Path | None:
    line = re.search(r"^HOOK_PATH=(.*)$", HOOK.read_text(encoding="utf-8"), re.MULTILINE)
    assert line
    for folder in line[1].split(":"):
        if (Path(folder) / name).is_file() and os.access(Path(folder) / name, os.X_OK):
            return Path(folder) / name
    return None


@pytest.mark.skipif(
    shipped_tool("git") is None
    or shipped_tool("gitleaks") is None
    or not Path("/usr/bin/python3").exists(),
    reason="the shipped hook's fixed PATH holds no git or gitleaks here, or no /usr/bin/python3",
)
def test_the_shipped_hook_unmodified_publishes_a_snapshot_and_refuses_private_history(
    repo: Repo,
) -> None:
    """The real hook file with its real PATH line: real git, real Gitleaks, the system Python."""
    receiver = installed_hook(repo)
    hook = repo.path / "scripts/hooks/pre-push"
    hook.write_bytes(HOOK.read_bytes())
    hook.chmod(0o755)
    # A transport with the receiver written in: the shipped hook passes no fixture variable.
    ssh = Path(repo.env["HOME"]) / "baked-ssh"
    ssh.write_text(
        "#!/bin/sh\nfor arg do command=$arg; done\n"
        'case "$command" in\n'
        f'  "git-receive-pack "*) exec git receive-pack "{receiver}" ;;\n'
        f'  "git-upload-pack "*) exec git upload-pack "{receiver}" ;;\n'
        "esac\nexit 8\n"
    )
    ssh.chmod(0o755)
    repo.env["GIT_SSH_COMMAND"] = str(ssh)
    repo.git("push", "--no-verify", "published", "github-main:main")
    built = repo.run("github_snapshot.sh", "--no-extensions")
    assert built.returncode == 0, built.stderr
    tip = repo.git("rev-parse", "github-main")
    record_gate(repo, tip)
    refused = git_push(repo, "published", "eklenti/x:refs/heads/other")
    assert refused.returncode != 0 and "1 new private commit" in refused.stderr
    published = git_push(repo, "published", "github-main:refs/heads/main")
    assert published.returncode == 0, published.stderr
    assert repo.git("--git-dir", str(receiver), "rev-parse", "main") == tip
    assert hook.read_bytes() == HOOK.read_bytes()
