"""scripts/github_snapshot.sh and scripts/check_no_extension.sh against throwaway git repos."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from support.hook_harness import harness_hook
from support.refusals import refused
from support.snapshot_receipts import configure, enroll, enroll_installation, install_stand_in

ROOT = Path(__file__).resolve().parents[1]
GIT = shutil.which("git")
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(GIT is None or BASH is None, reason="git and bash are required")

MIGRATION = 'revision = "{rev}"\ndown_revision = {down}\n\n\ndef upgrade():\n    pass\n'
RELEASE = "Unreleased\n\n### Fixed\n\n- Preserve every source record.\n  Keep its history."


class Repo:
    def __init__(self, path: Path, home: Path) -> None:
        self.path = path
        self.env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(home),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "TMPDIR": str(home),
            "LANG": "C",
        }

    def git(self, *args: str) -> str:
        result = subprocess.run(
            ["git", *args], cwd=self.path, env=self.env, capture_output=True, text=True, check=True
        )
        return result.stdout.strip()

    def write(self, path: str, text: str) -> None:
        target = self.path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def commit(self, message: str, files: dict[str, str]) -> None:
        for path, text in files.items():
            self.write(path, text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def run(self, script: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", f"scripts/{script}", *args],
            cwd=self.path,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def files(self, rev: str) -> set[str]:
        return set(self.git("ls-tree", "-r", "--name-only", rev).splitlines())

    def diagnostics(self, result: subprocess.CompletedProcess[str]) -> str:
        """The owner-only diagnostic file that `result`'s refusal line names, and only that one:
        an earlier run's file can never satisfy a later check."""
        named = re.findall(r"\[details: (healthos-[a-z-]+-diagnostics/[^\]\s]+)\]", result.stderr)
        assert len(named) == 1, result.stderr
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        path = common / named[0]
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600, path
        return path.read_text(encoding="utf-8", errors="replace")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    home = tmp_path / "home"
    home.mkdir()
    bin_dir = home / "bin"
    bin_dir.mkdir()
    scanner = bin_dir / "gitleaks"
    scanner.write_text(
        '#!/bin/sh\nif [ "$*" = version ]; then echo 8.30.1; exit 0; fi\n'
        'printf "%s\\n" "$@" >> "$HOME/scanner-args"\n'
        'if [ "$1" = stdin ]; then cat >/dev/null; fi\n'
    )
    scanner.chmod(0o755)
    repo = Repo(tmp_path / "repo", home)
    repo.env["PATH"] = f"{bin_dir}:{repo.env['PATH']}"
    repo.path.mkdir()
    repo.git("-c", "init.defaultBranch=main", "init", "-q")
    for key, value in {
        "user.name": "Test",
        "user.email": "test@example.invalid",
        "commit.gpgsign": "false",
        "healthos.githubAuthorName": "Snapshot",
        "healthos.githubAuthorEmail": "snapshot@example.invalid",
        "healthos.githubExclude": "notes/maintainer-log.md",
        "healthos.sourceBranch": "main",
        "healthos.extensionMarker": "secretword",
        "healthos.githubExtension": "eklenti/apple",
        "healthos.githubExtensionMarker": "applehealth",
        "healthos.githubForbidPattern": "private-host-fixture",
    }.items():
        repo.git("config", key, value)
    # A disposable builder key: real builds sign their snapshot receipt with it.
    builder = enroll(home / "snapshot-builder")
    configure(repo, builder)
    for script in (
        "github_snapshot.sh",
        "github_snapshot_checks.py",
        "github_location_checks.py",
        "check_no_extension.sh",
        "hooks/pre-push",
    ):
        text = (ROOT / "scripts" / script).read_text(encoding="utf-8")
        repo.write(f"scripts/{script}", harness_hook(text) if script == "hooks/pre-push" else text)
    # The verifier runs as a stand-in that accepts this fixture's own trust folder.
    install_stand_in(repo.path / "scripts/github_snapshot_receipt.py")
    # Builds run this installation and sign its own builder release digest.
    enroll_installation(builder, repo.path)
    repo.commit(
        "base",
        {
            "README.md": "HealthOS\n",
            "CHANGELOG.md": f"# Changelog\n\n## {RELEASE}\n\n## 0.1.0\n\n- Older release.\n",
            "docs/BRANCHES.md": "private-host-fixture\n",
            "app/core.py": "VALUE = 1\n",
            "notes/maintainer-log.md": "maintainer notes\n",
            "migrations/versions/m0001.py": MIGRATION.format(rev="0001", down="None"),
        },
    )
    repo.git("branch", "github-main")
    repo.git("branch", "dev")
    base = repo.git("rev-parse", "HEAD")
    for branch in ("eklenti/apple", "eklenti/x"):
        repo.git("config", "--add", "healthos.extensionFork", f"{branch}={base}")
    repo.git("switch", "-q", "-c", "eklenti/apple")
    repo.commit(
        "apple",
        {
            "app/apple_import.py": "APPLEHEALTH_ENABLED = False\n",
            "migrations/versions/m0002_apple.py": MIGRATION.format(rev="0002a", down='"0001"'),
        },
    )
    repo.git("switch", "-q", "-c", "eklenti/x", "main")
    repo.commit("private", {"app/private_ext.py": "SECRETWORD = 1\n"})
    repo.git("switch", "-q", "main")
    return repo


def test_snapshot_merges_github_only_extension(repo: Repo) -> None:
    result = repo.run("github_snapshot.sh")
    assert result.returncode == 0, result.stderr
    assert "merged: extension 1 @" in result.stdout
    assert "eklenti/" not in result.stdout + result.stderr  # private branch names stay unprinted
    files = repo.files("github-main")
    assert "app/apple_import.py" in files
    assert "migrations/versions/m0002_apple.py" in files
    assert "notes/maintainer-log.md" not in files
    assert "app/private_ext.py" not in files
    message = repo.git("log", "-1", "--format=%B", "github-main")
    assert message == f"{RELEASE}\nSource: dev {repo.git('rev-parse', '--short=7', 'main')}"
    assert "docs/BRANCHES.md" not in files
    assert repo.git("rev-list", "--count", "github-main") == "2"


def test_snapshot_without_extensions(repo: Repo) -> None:
    result = repo.run("github_snapshot.sh", "--no-extensions")
    assert result.returncode == 0, result.stderr
    assert "app/apple_import.py" not in repo.files("github-main")


def test_snapshot_dry_run_does_not_move_branch(repo: Repo) -> None:
    before = repo.git("rev-parse", "github-main")
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "dry run: tree" in result.stdout
    assert repo.git("rev-parse", "github-main") == before


def test_snapshot_conflict_exits_2(repo: Repo) -> None:
    repo.commit("main change", {"app/core.py": "VALUE = 2\n"})
    repo.git("switch", "-q", "eklenti/apple")
    repo.commit("apple change", {"app/core.py": "VALUE = 3\n"})
    repo.git("switch", "-q", "main")
    before = repo.git("rev-parse", "github-main")
    result = repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "extension-conflict", status=2)
    assert "merge the source into extension 1 first" in result.stderr
    assert "app/core.py" not in result.stdout + result.stderr
    assert "eklenti/apple" not in result.stdout + result.stderr
    assert "app/core.py" in repo.diagnostics(result)
    assert repo.git("rev-parse", "github-main") == before


def test_snapshot_missing_extension_branch_exits_2(repo: Repo) -> None:
    repo.git("config", "--add", "healthos.githubExtension", "eklenti/missing")
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert refused(result, "github_snapshot", "extension-missing", status=2)
    assert "healthos.githubExtension entry 2 names no branch" in result.stderr
    assert "eklenti/missing" not in result.stdout + result.stderr


def test_snapshot_refuses_two_alembic_heads(repo: Repo) -> None:
    repo.commit(
        "main migration",
        {"migrations/versions/m0002.py": MIGRATION.format(rev="0002", down='"0001"')},
    )
    before = repo.git("rev-parse", "github-main")
    for args in (("--dry-run",), ()):
        result = repo.run("github_snapshot.sh", *args)
        assert result.returncode == 2, result.stdout
        assert "the snapshot tree has 2 Alembic heads" in result.stderr
        assert "add a merge migration" in result.stderr
        assert "0002" not in result.stdout + result.stderr
        assert "alembic head: 0002 " in repo.diagnostics(result)
        assert "alembic head: 0002a " in repo.diagnostics(result)
    assert repo.git("rev-parse", "github-main") == before

    repo.git("switch", "-q", "eklenti/apple")
    repo.git("merge", "-q", "--no-edit", "main")
    merge = 'revision = "0003m"\ndown_revision = (\n    "0002a",\n    "0002",\n)\n'
    repo.commit("merge heads", {"migrations/versions/m0003_merge.py": merge})
    repo.git("switch", "-q", "main")
    result = repo.run("github_snapshot.sh")
    assert result.returncode == 0, result.stderr
    assert "migrations/versions/m0003_merge.py" in repo.files("github-main")


def test_check_github_only_file_leaked_into_main(repo: Repo) -> None:
    assert repo.run("check_no_extension.sh").returncode == 0
    repo.commit("leak", {"app/apple_import.py": "copied\n"})
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 1
    assert "main:app/apple_import.py (added by eklenti/apple, GitHub-only)" in result.stdout


def test_check_github_only_marker_in_main(repo: Repo) -> None:
    repo.commit("leak", {"app/other.py": "if settings.applehealth_enabled: pass\n"})
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 1
    assert "main:app/other.py" in result.stdout


def test_check_snapshot_allows_github_only_but_not_private(repo: Repo) -> None:
    assert repo.run("github_snapshot.sh").returncode == 0
    result = repo.run("check_no_extension.sh", "github-main")
    assert result.returncode == 0, result.stdout + result.stderr
    assert repo.run("check_no_extension.sh", "eklenti/apple").returncode == 0

    repo.git("switch", "-q", "github-main")
    repo.commit("private leak", {"app/leak.py": "secretword\n"})
    repo.git("switch", "-q", "main")
    result = repo.run("check_no_extension.sh", "github-main")
    assert result.returncode == 1
    assert "github-main:app/leak.py" in result.stdout


def test_check_github_only_mode_on_deployment(repo: Repo) -> None:
    repo.git("switch", "-q", "-c", "deployed")
    repo.git("merge", "-q", "--no-ff", "--no-edit", "eklenti/x")
    result = repo.run("check_no_extension.sh", "--github-only", "deployed")
    assert result.returncode == 0, result.stdout + result.stderr
    assert repo.run("check_no_extension.sh", "deployed").returncode == 1

    repo.git("merge", "-q", "--no-ff", "--no-edit", "eklenti/apple")
    result = repo.run("check_no_extension.sh", "--github-only", "deployed")
    assert result.returncode == 1
    assert "deployed:app/apple_import.py (added by eklenti/apple, GitHub-only)" in result.stdout


def test_check_github_only_mode_needs_no_private_marker(repo: Repo) -> None:
    repo.git("config", "--unset-all", "healthos.extensionMarker")
    assert repo.run("check_no_extension.sh").returncode == 2
    assert repo.run("check_no_extension.sh", "--github-only").returncode == 0


def test_check_unconfigured_exits_2(repo: Repo) -> None:
    repo.git("config", "--unset-all", "healthos.githubExtension")
    repo.git("config", "--unset-all", "healthos.githubExtensionMarker")
    result = repo.run("check_no_extension.sh", "--github-only", "main")
    assert result.returncode == 2
    assert "refusing to report clean" in result.stderr
    repo.git("config", "--unset-all", "healthos.extensionMarker")
    assert repo.run("check_no_extension.sh").returncode == 2


def test_core_installers_publish_without_github_only_extensions(repo: Repo) -> None:
    repo.git("config", "--unset-all", "healthos.githubExtension")
    repo.git("config", "--unset-all", "healthos.githubExtensionMarker")
    repo.git("branch", "-m", "eklenti/apple", "archive/old-extension")
    installers = {
        "install.sh": 'HEALTHOS_INSTALLER_VERSION="1.0.0"\n',
        "install.ps1": "# Installer\n",
    }
    repo.commit("core installers", installers)
    repo.git("branch", "-f", "dev", "main")
    assert repo.run("check_no_extension.sh", "main", "dev").returncode == 0
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "merged:" not in result.stdout
    # A core installer does not exempt any private extension from the regular check.
    repo.commit("private leak", {"app/private_ext.py": "SECRETWORD = 1\n"})
    result = repo.run("check_no_extension.sh", "main", "dev")
    assert result.returncode == 1
    assert "app/private_ext.py" in result.stdout


def private_branch(repo: Repo, name: str, files: dict[str, str]) -> None:
    """A private extension branch off main with one own commit and a recorded fork point."""
    fork = repo.git("rev-parse", "main")
    repo.git("config", "--add", "healthos.extensionFork", f"{name}={fork}")
    repo.git("switch", "-q", "-c", name, "main")
    repo.commit(f"{name} work", files)
    repo.git("switch", "-q", "main")


def test_working_branch_defaults_to_dev(repo: Repo) -> None:
    repo.git("config", "--unset-all", "healthos.sourceBranch")
    repo.git("switch", "-q", "dev")
    repo.commit("dev work", {"app/dev_only.py": "VALUE = 3\n"})
    repo.git("switch", "-q", "main")
    repo.commit("off the working branch", {"app/main_only.py": "VALUE = 4\n"})

    result = repo.run("github_snapshot.sh", "--no-extensions")
    assert result.returncode == 0, result.stderr
    files = repo.files("github-main")
    assert "app/dev_only.py" in files and "app/main_only.py" not in files
    message = repo.git("log", "-1", "--format=%B", "github-main")
    assert message.endswith(f"Source: dev {repo.git('rev-parse', '--short=7', 'dev')}")

    result = repo.run("check_no_extension.sh")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "clean: dev"
    repo.git("switch", "-q", "dev")
    repo.commit("leak", {"app/apple_import.py": "copied\n"})
    result = repo.run("check_no_extension.sh")
    assert result.returncode == 1
    assert "dev:app/apple_import.py (added by eklenti/apple, GitHub-only)" in result.stdout


def test_check_ignores_core_files_an_extension_merged(repo: Repo) -> None:
    private_branch(repo, "eklenti/quiet", {"app/quiet_ext.py": "VALUE = 5\n"})
    for number in range(3):
        repo.commit(f"core {number}", {f"app/core_{number}.py": "VALUE = 1\n"})
        repo.git("switch", "-q", "eklenti/quiet")
        repo.git("merge", "-q", "--no-ff", "--no-edit", "main")
        repo.git("switch", "-q", "main")
    repo.commit("core after the last merge", {"app/core_late.py": "VALUE = 1\n"})
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 0, result.stdout + result.stderr
    # The extension itself is still told apart from the core files it took in.
    result = repo.run("check_no_extension.sh", "eklenti/quiet")
    assert result.returncode == 1
    lines = result.stdout.splitlines()
    assert "eklenti/quiet:app/quiet_ext.py (added by eklenti/quiet)" in lines
    assert not [line for line in lines if "app/core_" in line]


@pytest.mark.parametrize("merge", ["--no-ff", "--ff-only"])
@pytest.mark.parametrize("moved_on", [False, True])
def test_check_reports_a_private_branch_merged_into_the_working_branch(
    repo: Repo, merge: str, moved_on: bool
) -> None:
    private_branch(repo, "eklenti/quiet", {"app/quiet_ext.py": "VALUE = 5\n"})
    assert repo.run("check_no_extension.sh", "main").returncode == 0
    repo.git("merge", "-q", merge, "--no-edit", "eklenti/quiet")
    repo.git("rm", "-q", "app/quiet_ext.py")
    repo.git("commit", "-q", "-m", "hide the file")
    if moved_on:
        repo.git("switch", "-q", "eklenti/quiet")
        repo.commit("more", {"app/quiet_more.py": "VALUE = 6\n"})
        repo.git("switch", "-q", "main")

    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 1
    # No marker word and no extension file left in the tree: only the commits tell.
    assert (
        result.stdout.strip()
        == "main contains commits of the private extension branch eklenti/quiet"
    )
    assert "private extension traces found" in result.stderr


def test_check_reports_a_copied_file_after_the_extension_merged_it_back(repo: Repo) -> None:
    private_branch(repo, "eklenti/quiet", {"app/quiet_ext.py": "VALUE = 5\n"})
    repo.commit("copied by hand", {"app/quiet_ext.py": "VALUE = 5\n"})
    repo.git("switch", "-q", "eklenti/quiet")
    repo.git("merge", "-q", "--no-ff", "--no-edit", "main")
    repo.git("switch", "-q", "main")
    assert repo.git("diff", "--name-only", "main...eklenti/quiet") == ""

    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 1
    assert result.stdout.strip() == "main:app/quiet_ext.py (added by eklenti/quiet)"


def test_check_reports_a_file_an_extension_kept_through_a_merge(repo: Repo) -> None:
    # The file is core history at the fork point of the branch below; the working branch
    # removes it and the extension keeps it while merging that removal.
    repo.commit("feature in core", {"app/moved_out.py": "VALUE = 7\n"})
    repo.git("switch", "-q", "-c", "eklenti/kept", "main")
    repo.git("switch", "-q", "main")
    repo.git("rm", "-q", "app/moved_out.py")
    repo.git("commit", "-q", "-m", "move the feature out")
    fork = repo.git("rev-parse", "main")
    repo.git("config", "--add", "healthos.extensionFork", f"eklenti/kept={fork}")
    repo.git("switch", "-q", "eklenti/kept")
    repo.git("merge", "-q", "--no-ff", "--no-commit", "main")
    repo.git("checkout", "-q", "HEAD", "--", "app/moved_out.py")
    repo.git("commit", "-q", "-m", "merge main, keep the feature")
    repo.git("switch", "-q", "main")
    assert repo.run("check_no_extension.sh", "main").returncode == 0

    repo.commit("brought back", {"app/moved_out.py": "VALUE = 7\n"})
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 1
    assert result.stdout.strip() == "main:app/moved_out.py (added by eklenti/kept)"


def test_check_reports_a_github_only_branch_merged_into_the_working_branch(repo: Repo) -> None:
    repo.git("merge", "-q", "--no-ff", "--no-edit", "eklenti/apple")
    repo.git("rm", "-q", "app/apple_import.py", "migrations/versions/m0002_apple.py")
    repo.git("commit", "-q", "-m", "hide the files")
    result = repo.run("check_no_extension.sh", "--github-only", "main")
    assert result.returncode == 1
    assert (
        result.stdout.strip()
        == "main contains commits of the GitHub-only extension branch eklenti/apple"
    )
    assert "GitHub-only extension traces found" in result.stderr


def test_check_needs_one_usable_fork_point_per_extension(repo: Repo) -> None:
    def refused(expected: str) -> None:
        result = repo.run("check_no_extension.sh", "main")
        assert result.returncode == 2, result.stdout
        assert expected in result.stderr and "clean" not in result.stdout

    def fork(value: str | None) -> None:
        repo.git("config", "--unset-all", "healthos.extensionFork", "^eklenti/new=")
        if value is not None:
            repo.git("config", "--add", "healthos.extensionFork", f"eklenti/new={value}")

    base = repo.git("rev-parse", "main")
    repo.git("branch", "eklenti/new", "main")
    refused("set exactly one fork point for eklenti/new")
    repo.git("config", "--add", "healthos.extensionFork", f"eklenti/new={base}")
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 0, result.stderr
    assert "note: eklenti/new has no commit after its fork point" in result.stderr

    repo.git("config", "--add", "healthos.extensionFork", f"eklenti/new={base}")
    refused("set exactly one fork point for eklenti/new")
    fork("missing-revision")
    refused("unknown fork point of eklenti/new")
    # A name or a short id resolves today and may resolve to another commit tomorrow.
    for moving in ("main", "github-main", base[:12]):
        fork(moving)
        refused(f"as a full commit id: healthos.extensionFork eklenti/new={base}")

    repo.git("switch", "-q", "eklenti/new")
    repo.commit("own", {"app/new_ext.py": "VALUE = 6\n"})
    own = repo.git("rev-parse", "HEAD")
    repo.git("switch", "-q", "main")
    fork(own)
    refused("the fork point of eklenti/new is not a commit of the working branch main")
    repo.commit("main moves on", {"app/core.py": "VALUE = 8\n"})
    fork(repo.git("rev-parse", "main"))
    refused("the fork point of eklenti/new is not in the history of that branch")
    fork(base)
    assert repo.run("check_no_extension.sh", "main").returncode == 0


def test_check_reports_a_merged_branch_whatever_the_commit_dates(repo: Repo) -> None:
    private_branch(repo, "eklenti/quiet", {"app/quiet_ext.py": "VALUE = 5\n"})
    repo.git("merge", "-q", "--no-ff", "--no-edit", "eklenti/quiet")
    repo.git("rm", "-q", "app/quiet_ext.py")
    repo.git("commit", "-q", "-m", "hide the file")
    # A machine with a slow clock: everything after the merge is dated before the extension.
    for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
        repo.env[name] = "2001-01-01T00:00:00+00:00"
    for number in range(8):
        repo.commit(f"later {number}", {f"app/later_{number}.py": "VALUE = 1\n"})
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 1
    assert (
        result.stdout.strip()
        == "main contains commits of the private extension branch eklenti/quiet"
    )


def test_check_reports_a_file_from_a_side_branch_of_the_extension(repo: Repo) -> None:
    private_branch(repo, "eklenti/quiet", {"app/quiet_ext.py": "VALUE = 5\n"})
    repo.git("switch", "-q", "-c", "quiet-part", "eklenti/quiet")
    repo.commit("part", {"app/quiet_part.py": "VALUE = 9\n"})
    repo.git("switch", "-q", "eklenti/quiet")
    repo.git("merge", "-q", "--no-ff", "--no-edit", "quiet-part")
    repo.git("switch", "-q", "main")
    assert repo.run("check_no_extension.sh", "main").returncode == 0
    repo.commit("copied by hand", {"app/quiet_part.py": "VALUE = 9\n"})
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 1
    assert result.stdout.strip() == "main:app/quiet_part.py (added by eklenti/quiet)"


def test_check_keeps_a_kept_file_listed_after_the_extension_leaked_once(repo: Repo) -> None:
    # The working branch holds the extension's commit after a mistaken merge. Merging the
    # working branch is still taking in core work: what the extension keeps stays its file.
    repo.commit("feature in core", {"app/moved_out.py": "VALUE = 7\n"})
    private_branch(repo, "eklenti/quiet", {"app/quiet_ext.py": "VALUE = 5\n"})
    repo.git("merge", "-q", "--no-ff", "--no-edit", "eklenti/quiet")
    repo.git("rm", "-q", "app/quiet_ext.py", "app/moved_out.py")
    repo.git("commit", "-q", "-m", "remove the leak, move the feature out")
    repo.git("switch", "-q", "eklenti/quiet")
    repo.git("merge", "-q", "--no-ff", "--no-commit", "main")
    repo.git("checkout", "-q", "HEAD", "--", "app/moved_out.py", "app/quiet_ext.py")
    repo.git("commit", "-q", "-m", "merge main, keep the feature")
    repo.git("switch", "-q", "github-main")
    repo.commit("copied by hand", {"app/moved_out.py": "VALUE = 7\n"})
    repo.git("switch", "-q", "main")

    result = repo.run("check_no_extension.sh", "github-main")
    assert result.returncode == 1
    assert result.stdout.strip() == "github-main:app/moved_out.py (added by eklenti/quiet)"
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 1
    assert (
        result.stdout.strip()
        == "main contains commits of the private extension branch eklenti/quiet"
    )


@pytest.mark.skipif(os.name == "nt", reason="the file name is not valid on Windows")
def test_check_reports_a_file_whose_name_git_would_quote(repo: Repo) -> None:
    name = 'app/odd "na\tme".py'
    private_branch(repo, "eklenti/quiet", {name: "VALUE = 5\n"})
    repo.commit("copied by hand", {name: "VALUE = 5\n"})
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 1
    assert result.stdout.strip() == f"main:{name} (added by eklenti/quiet)"


def test_check_refuses_the_retired_base_override(repo: Repo) -> None:
    repo.env["EXTENSION_BASE"] = "main"
    result = repo.run("check_no_extension.sh", "main")
    assert result.returncode == 2
    assert "EXTENSION_BASE is no longer read" in result.stderr


def test_unknown_working_branch_exits_2(repo: Repo) -> None:
    repo.git("config", "healthos.sourceBranch", "missing-branch")
    result = repo.run("check_no_extension.sh")
    assert result.returncode == 2
    assert "unknown revision: missing-branch" in result.stderr
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert refused(result, "github_snapshot", "unknown-source", status=2)
    assert "missing-branch" not in result.stderr
