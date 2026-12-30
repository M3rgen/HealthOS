"""scripts/ci_gate.sh: a receipt exists only after every ci.yml job passed for that exact tree."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml
from support.refusals import refused
from support.snapshot_receipts import record_snapshot, refused_without_receipt
from test_branch_scripts import ROOT, Repo
from test_github_publication import branch_repo as branch_repo
from test_github_publication import push
from test_github_publication import repo as repo

FAKE_ACT = """#!/bin/sh
if [ "$1" = "--version" ]; then echo "act version fake"; exit "${FAKE_VERSION_EXIT:-0}"; fi
printf '%s\\n' "$@" > "$HOME/act-args"
previous=""
for arg in "$@"; do
  [ "$previous" = -W ] && cp "$arg" "$HOME/act-workflow.yml"
  if [ "$previous" = --local-repository ]; then
    mkdir -p "$HOME/act-actions"
    cp "${arg#*=}/action.yml" "$HOME/act-actions/$(basename "${arg#*=}").yml"
  fi
  previous="$arg"
done
pwd > "$HOME/act-cwd"
git rev-parse HEAD > "$HOME/act-head"
git symbolic-ref HEAD > "$HOME/act-branch"
git for-each-ref --format='%(refname)' > "$HOME/act-refs"
ls -a > "$HOME/act-files"
exit "${FAKE_ACT_EXIT:-0}"
"""
FAKE_DOCKER = """#!/bin/sh
case "$1 $2" in
  "context inspect") echo unix:///fake.sock ;;
  "info --format") echo aarch64 ;;
esac
"""


@pytest.fixture
def gate_repo(repo: Repo) -> Repo:
    bin_dir = Path(repo.env["HOME"]) / "bin"
    for name, body in (("act", FAKE_ACT), ("docker", FAKE_DOCKER)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    repo.git("switch", "--detach")
    repo.commit(
        "workflow",
        {
            ".github/workflows/ci.yml": "name: ci\n",
            "scripts/ci_gate.sh": (ROOT / "scripts/ci_gate.sh").read_text(encoding="utf-8"),
        },
    )
    repo.git("branch", "-f", "github-main", "HEAD")
    repo.git("remote", "add", "origin", "https://github.com/example/healthos.git")
    return repo


def run_gate(repo: Repo, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "scripts/ci_gate.sh", *args],
        cwd=repo.path,
        env={**repo.env, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def receipt(repo: Repo, commit: str) -> Path:
    return repo.path / repo.git("rev-parse", "--git-common-dir") / "healthos-ci-gate" / commit


def home(repo: Repo, name: str) -> str:
    return (Path(repo.env["HOME"]) / name).read_text()


def test_passing_gate_records_the_tree_and_opens_the_hook(gate_repo: Repo) -> None:
    commit = gate_repo.git("rev-parse", "github-main")
    before = gate_repo.git("rev-parse", f"{commit}~1")
    update = f"refs/heads/github-main {commit} refs/heads/main {before}\n"
    assert push(gate_repo, update).returncode == 1
    result = run_gate(gate_repo)
    assert result.returncode == 0, result.stderr
    tree = gate_repo.git("rev-parse", f"{commit}^{{tree}}")
    assert receipt(gate_repo, commit).read_text().startswith(f"tree {tree}\n")
    # A receipt must say what act could not exercise, not imply it passed.
    assert (
        "not-run-under-act codeql smoke installer_lint installer_hosts installer_linux_docker"
        " installer_windows_ps51\n"
    ) in receipt(gate_repo, commit).read_text()
    # The CI receipt alone no longer opens the hook: the snapshot receipt is separate evidence.
    only_ci = push(gate_repo, update)
    assert refused_without_receipt(gate_repo, only_ci, commit, via="hook")
    record_snapshot(gate_repo, commit)
    assert push(gate_repo, update).returncode == 0


def test_act_runs_the_whole_workflow_on_a_pristine_main_checkout(gate_repo: Repo) -> None:
    gate_repo.write("uncommitted.txt", "local state\n")
    gate_repo.git("branch", "private/secret-work")
    assert run_gate(gate_repo).returncode == 0
    args = home(gate_repo, "act-args").splitlines()
    assert args[:2] == ["push", "-W"]
    assert "--job" not in args and "-j" not in args  # no job may be left out of the gate
    assert args[args.index("--matrix") + 1] == "python:3.12.16"  # the blocking entry
    assert "--cache-server-path" in args  # no cache carried over from another run
    # Jobs in sequence on one Docker host (one PostgreSQL port).
    assert args[args.index("--concurrent-jobs") + 1] == "1"
    assert home(gate_repo, "act-head").strip() == gate_repo.git("rev-parse", "github-main")
    assert home(gate_repo, "act-branch").strip() == "refs/heads/main"
    assert home(gate_repo, "act-refs").split() == ["refs/heads/main"]
    assert "uncommitted.txt" not in home(gate_repo, "act-files")
    assert not Path(home(gate_repo, "act-cwd").strip()).exists()


def test_failed_job_writes_no_receipt(gate_repo: Repo) -> None:
    commit = gate_repo.git("rev-parse", "github-main")
    result = run_gate(gate_repo, FAKE_ACT_EXIT="1")
    assert result.returncode == 1 and "no receipt" in result.stderr
    assert not receipt(gate_repo, commit).exists()


@pytest.mark.parametrize("failure", ["FAKE_ACT_EXIT", "FAKE_VERSION_EXIT"])
def test_failed_rerun_cannot_leave_a_valid_receipt(gate_repo: Repo, failure: str) -> None:
    commit = gate_repo.git("rev-parse", "github-main")
    assert run_gate(gate_repo).returncode == 0
    assert receipt(gate_repo, commit).exists()
    assert run_gate(gate_repo, **{failure: "1"}).returncode != 0
    assert not receipt(gate_repo, commit).exists()


def test_receipt_is_for_one_commit_only(gate_repo: Repo) -> None:
    assert run_gate(gate_repo).returncode == 0
    old = gate_repo.git("rev-parse", "github-main")
    gate_repo.commit("later", {"notes/later.txt": "x\n"})
    new = gate_repo.git("rev-parse", "HEAD")
    gate_repo.git("branch", "-f", "github-main", new)
    result = push(gate_repo, f"refs/heads/github-main {new} refs/heads/main {old}\n")
    assert result.returncode == 1 and "no CI gate receipt" in result.stderr


def test_tampered_receipt_tree_is_refused(gate_repo: Repo) -> None:
    assert run_gate(gate_repo).returncode == 0
    commit = gate_repo.git("rev-parse", "github-main")
    receipt(gate_repo, commit).write_text("tree " + "0" * 40 + "\n")
    before = gate_repo.git("rev-parse", f"{commit}~1")
    result = push(gate_repo, f"refs/heads/github-main {commit} refs/heads/main {before}\n")
    # The receipt exists but records another tree: not "missing", but not confirmed either.
    assert refused(result, "pre-push", "ci-receipt-mismatch", status=1, numbers=[1])


def test_missing_tools_and_bad_revision_are_usage_errors(gate_repo: Repo) -> None:
    assert run_gate(gate_repo, "no-such-revision").returncode == 2
    (Path(gate_repo.env["HOME"]) / "bin/docker").write_text("#!/bin/sh\nexit 1\n")
    result = run_gate(gate_repo)
    assert result.returncode == 2 and "Docker" in result.stderr


CI_YML = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")


def test_act_runs_the_committed_workflow_one_matrix_entry_at_a_time(gate_repo: Repo) -> None:
    """act's copy differs from ci.yml only by max-parallel 1 in each strategy, and the pinned
    artifact actions are replaced by stand-ins that share one directory across job containers."""
    gate_repo.commit("real workflow", {".github/workflows/ci.yml": CI_YML})
    gate_repo.git("branch", "-f", "github-main", "HEAD")
    assert run_gate(gate_repo).returncode == 0
    ran = yaml.safe_load(home(gate_repo, "act-workflow.yml"))
    committed = yaml.safe_load(CI_YML)
    for name, job in ran["jobs"].items():
        if "strategy" in job:
            assert job["strategy"].pop("max-parallel") == 1, name
    assert ran == committed
    args = home(gate_repo, "act-args").splitlines()
    shared = args[args.index("--container-options") + 1]
    assert shared.endswith(":/healthos-gate-artifacts") and shared.startswith("-v ")
    mapped = {args[i + 1].split("=", 1)[0] for i, a in enumerate(args) if a == "--local-repository"}
    pinned = set(re.findall(r"actions/(?:upload|download)-artifact@[0-9a-f]{40}", CI_YML))
    assert mapped == pinned and len(pinned) == 2
    upload = yaml.safe_load(home(gate_repo, "act-actions/upload.yml"))
    download = yaml.safe_load(home(gate_repo, "act-actions/download.yml"))
    used = {key for step in iter_steps(committed) for key in step_with(step, "upload-artifact")}
    assert used <= set(upload["inputs"])
    used = {key for step in iter_steps(committed) for key in step_with(step, "download-artifact")}
    assert used <= set(download["inputs"])


def iter_steps(workflow: dict):
    for job in workflow["jobs"].values():
        yield from job["steps"]


def step_with(step: dict, action: str) -> dict:
    return step.get("with", {}) if f"actions/{action}@" in step.get("uses", "") else {}


@pytest.mark.parametrize("files,missing,ok", [(True, "error", True), (False, "error", False)])
def test_the_artifact_stand_ins_keep_and_hand_on_files(gate_repo, tmp_path, files, missing, ok):
    gate_repo.commit("real workflow", {".github/workflows/ci.yml": CI_YML})
    gate_repo.git("branch", "-f", "github-main", "HEAD")
    assert run_gate(gate_repo).returncode == 0
    actions = {
        name: yaml.safe_load(home(gate_repo, f"act-actions/{name}.yml"))["runs"]["steps"][0]["run"]
        for name in ("upload", "download")
    }
    shared = tmp_path / "shared"
    source = tmp_path / "source"
    source.mkdir()
    if files:
        (source / "manifest.json").write_text("{}")

    def run(script: str, **env: str) -> subprocess.CompletedProcess[str]:
        script = script.replace("/healthos-gate-artifacts", str(shared))
        return subprocess.run(
            ["bash", "-ec", script], env={**os.environ, **env}, capture_output=True, text=True
        )

    up = run(actions["upload"], NAME="shard-3.12.16-sqlite-1", SOURCE=str(source), MISSING=missing)
    assert (up.returncode == 0) is ok, up.stdout + up.stderr
    if not ok:
        assert "no files found" in up.stdout
        return
    again = run(
        actions["upload"], NAME="shard-3.12.16-sqlite-1", SOURCE=str(source), MISSING=missing
    )
    assert again.returncode != 0 and "exists already" in again.stdout
    dest = tmp_path / "dest"
    down = run(actions["download"], PATTERN="shard-3.12.16-*", DEST=str(dest))
    assert down.returncode == 0 and "downloaded 1 artifacts" in down.stdout
    assert (dest / "shard-3.12.16-sqlite-1/manifest.json").read_text() == "{}"
    other = run(actions["download"], PATTERN="shard-3.13.16-*", DEST=str(tmp_path / "none"))
    assert "downloaded 0 artifacts" in other.stdout
