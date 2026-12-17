"""scripts/hooks/pre-push: every receiver-new commit and every tip needs a snapshot receipt.

Acceptance cases of the snapshot audit receipt: disposable repositories, a local bare receiver,
synthetic files and fixture keys only. Refusals compare the receiver's refs before and after and
show that a refused commit absent before is absent afterwards.
"""

import subprocess
from pathlib import Path

import pytest
from support.refusals import refused
from support.snapshot_receipts import (
    envelope_for,
    payload_for,
    receipt_refusal,
    record_snapshot,
    refused_without_receipt,
    run_tool,
    store_path,
    write_record,
)
from test_branch_scripts import Repo
from test_ci_gate_script import FAKE_ACT, FAKE_DOCKER
from test_github_publication import (
    GITHUB_URL,
    PRIVATE_URL,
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
from test_pre_push_receiver import release_graph

from scripts import github_snapshot_receipt as receipts

ROOT = Path(__file__).resolve().parents[1]
VERSION = '[project]\nname = "x"\nversion = "{}"\n'


def scanner_log(repo: Repo) -> str:
    path = Path(repo.env["HOME"]) / "scanner-args"
    return path.read_text() if path.exists() else ""


def receipt_of(repo: Repo, oid: str) -> receipts.Receipt:
    payload, _ = receipts.decode_envelope(store_path(repo, oid).read_bytes())
    return receipts.decode_payload(payload)


def has_object(receiver: Path, repo: Repo, oid: str) -> bool:
    return (
        subprocess.run(
            ["git", "--git-dir", str(receiver), "cat-file", "-e", f"{oid}^{{commit}}"],
            env=repo.env,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def chain(repo: Repo, base: str, version: str = "9.0.0") -> tuple[str, str]:
    """Two new commits on `base`; the tip carries the project version."""
    repo.write("pyproject.toml", VERSION.format(version))
    repo.write("docs/first.md", "Synthetic note one.\n")
    repo.git("add", "-A")
    first = repo.git("commit-tree", repo.git("write-tree"), "-p", base, "-m", "First fixture")
    repo.write("docs/second.md", "Synthetic note two.\n")
    repo.git("add", "-A")
    tip = repo.git("commit-tree", repo.git("write-tree"), "-p", first, "-m", "Second fixture")
    repo.git("reset", "-q", "--hard", "HEAD")
    repo.git("update-ref", "refs/heads/github-main", tip)
    return first, tip


def receipt_for(repo: Repo, oid: str) -> None:
    """A valid fixture-builder receipt for exactly one commit."""
    key = Path(repo.git("config", "healthos.snapshotSigningKey"))
    write_record(repo, oid, envelope_for(key, receipts.encode_payload(payload_for(repo, oid))))


def published_base(repo: Repo) -> str:
    """The commit the fixture receiver already advertises as main."""
    return repo.git("rev-parse", "main")


# --- legitimate release --------------------------------------------------------------------------


def run_ci_gate(repo: Repo, revision: str) -> subprocess.CompletedProcess[str]:
    bin_dir = Path(repo.env["HOME"]) / "bin"
    for name, body in (("act", FAKE_ACT), ("docker", FAKE_DOCKER)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    repo.write("scripts/ci_gate.sh", (ROOT / "scripts/ci_gate.sh").read_text(encoding="utf-8"))
    return subprocess.run(
        ["bash", "scripts/ci_gate.sh", revision],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("shared", [True, False], ids=["shared", "disjoint"])
def test_legitimate_release_from_the_builder_through_ci_and_the_installed_hook(
    repo: Repo, shared: bool
) -> None:
    public, _, _ = release_graph(repo, shared)
    repo.commit("workflow", {".github/workflows/ci.yml": "name: ci\n"})
    private = repo.git("rev-parse", "dev")
    receiver = installed_hook(repo)
    repo.git("config", "remote.published.url", "fixture-push-alias")
    repo.git("config", f"url.{GITHUB_URL}.pushInsteadOf", "fixture-push-alias")
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    repo.git("push", "--no-verify", "published", "github-main:main")
    result = repo.run("github_snapshot.sh", "--source", "dev", "--no-extensions")
    assert result.returncode == 0, result.stderr
    tip = repo.git("rev-parse", "github-main")
    receipt = receipt_of(repo, tip)
    assert receipt.parents == (public,) and receipt.tree == repo.git("rev-parse", f"{tip}^{{tree}}")
    assert dict(receipt.audits)["excluded-paths"] == "pass"
    assert "notes/maintainer-log.md" not in repo.files(tip)
    assert run_tool(repo, "verify", tip).returncode == 0
    gate = run_ci_gate(repo, tip)
    assert gate.returncode == 0, gate.stderr
    repo.git("tag", "-am", "Fixture release", "v1.0.0", "github-main")
    for spec in ("github-main:snapshot/v1.0.0", "github-main:main", "refs/tags/v1.0.0"):
        pushed = git_push(repo, "published", spec)
        assert pushed.returncode == 0, pushed.stderr
    assert repo.git(
        "--git-dir", str(receiver), "rev-parse", "main", "snapshot/v1.0.0", "v1.0.0^{}"
    ) == (f"{tip}\n{tip}\n{tip}")
    assert not has_object(receiver, repo, private)


# --- private tree under a new ID -----------------------------------------------------------------


def private_refs(repo: Repo) -> list[str]:
    refs = repo.git("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes").split()
    return [ref for ref in refs if ref != "refs/heads/github-main"]


@pytest.mark.parametrize("graph", ["squash-on-published", "stale-private-refs", "no-private-refs"])
def test_private_tree_under_a_new_id_is_refused_for_missing_evidence(
    repo: Repo, graph: str
) -> None:
    receiver = installed_hook(repo)
    repo.git("push", "--no-verify", "published", "main:main")
    before = remote_refs(receiver, repo)
    base = published_base(repo)
    repo.commit("private work", {"notes/private.md": "Synthetic private note.\n"})
    tree = repo.git("rev-parse", "HEAD^{tree}")
    rewritten = repo.git("commit-tree", tree, "-p", base, "-m", "Squashed fixture")
    repo.git("update-ref", "refs/heads/github-main", rewritten)
    if graph == "stale-private-refs":
        for ref in private_refs(repo):
            repo.git("update-ref", ref, base)
    elif graph == "no-private-refs":
        repo.git("switch", "-q", "--detach")
        for ref in private_refs(repo):
            repo.git("update-ref", "-d", ref)
    record_gate(repo, rewritten)
    refs = private_refs(repo)
    if refs:
        assert repo.git("rev-list", "--count", rewritten, "--not", base, *refs) == "1"
    result = git_push(repo, "published", "github-main:main")
    assert result.returncode != 0
    assert "new private commit" not in result.stderr
    assert refused_without_receipt(repo, result, rewritten, via="hook")
    assert f"--log-opts={base}..{rewritten}" in scanner_log(repo)  # the scanner was clean
    assert remote_refs(receiver, repo) == before and not has_object(receiver, repo, rewritten)


# --- complete coverage ---------------------------------------------------------------------------


def test_every_new_commit_needs_its_own_receipt(repo: Repo) -> None:
    first, tip = chain(repo, published_base(repo))
    record_gate(repo, tip)
    receipt_for(repo, tip)
    update = f"refs/heads/github-main {tip} refs/heads/main {published_base(repo)}\n"
    result = push(repo, update)
    # Exactly the ancestor is refused, for a missing record; the tip's valid receipt is accepted.
    assert receipt_refusal(repo, result, via="hook") == {first: "receipt-missing"}
    receipt_for(repo, first)
    result = push(repo, update)
    assert result.returncode == 0, result.stderr


def test_tag_only_push_needs_receipts_for_its_new_history(repo: Repo) -> None:
    first, tip = chain(repo, published_base(repo))
    record_gate(repo, tip)
    receipt_for(repo, tip)
    repo.git("tag", "-a", "-m", "Fixture release", "v9.0.0", tip)
    tag = repo.git("rev-parse", "refs/tags/v9.0.0")
    update = f"refs/tags/v9.0.0 {tag} refs/tags/v9.0.0 {ZERO}\n"
    result = push(repo, update)
    assert result.returncode == 1 and refused_without_receipt(repo, result, first, via="hook")
    assert "stdin" in scanner_log(repo).splitlines()  # the annotation was scanned first
    receipt_for(repo, first)
    assert push(repo, update).returncode == 0


def test_mixed_batch_reports_a_shared_ancestor_once(repo: Repo) -> None:
    base = published_base(repo)
    first, tip = chain(repo, base)
    record_gate(repo, tip)
    receipt_for(repo, tip)
    repo.git("tag", "v9.0.0", tip)
    batch = (
        f"refs/heads/github-main {tip} refs/heads/snapshot/v9.0.0 {ZERO}\n"
        f"refs/heads/github-main {tip} refs/heads/main {base}\n"
        f"refs/tags/v9.0.0 {tip} refs/tags/v9.0.0 {ZERO}\n"
        f"(delete) {ZERO} refs/heads/snapshot/v8.0.0 {base}\n"
    )
    result = push(repo, batch)
    # The shared ancestor is one required commit, reported once.
    assert receipt_refusal(repo, result, via="hook") == {first: "receipt-missing"}
    assert first not in result.stdout + result.stderr
    receipt_for(repo, first)
    result = push(repo, batch)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("step", ["promotion", "tag"])
def test_an_already_advertised_target_still_needs_its_receipt(repo: Repo, step: str) -> None:
    base = published_base(repo)
    _, tip = chain(repo, base)
    record_snapshot(repo, tip)
    record_gate(repo, tip)
    advertised = "refs/heads/snapshot/v9.0.0" if step == "promotion" else "refs/heads/main"
    repo.git("push", repo.env["FIXTURE_LS_REMOTE"], f"{tip}:{advertised}")
    if step == "promotion":
        update = f"refs/heads/github-main {tip} refs/heads/main {base}\n"
    else:
        repo.git("tag", "v9.0.0", tip)
        update = f"refs/tags/v9.0.0 {tip} refs/tags/v9.0.0 {ZERO}\n"
    assert push(repo, update).returncode == 0
    store_path(repo, tip).unlink()
    result = push(repo, update)
    assert result.returncode == 1 and refused_without_receipt(repo, result, tip, via="hook")


# --- first push and exclusions -------------------------------------------------------------------


def test_empty_receiver_takes_only_an_audited_root_and_audited_descendants(repo: Repo) -> None:
    receiver = installed_hook(repo)
    repo.git("branch", "-D", "github-main")
    result = repo.run("github_snapshot.sh", "--initial-root", "--no-extensions")
    assert result.returncode == 0, result.stderr
    root = repo.git("rev-parse", "github-main")
    repo.commit("next release", {"app/next.py": "VALUE = 2\n"})
    result = repo.run("github_snapshot.sh", "--no-extensions")
    assert result.returncode == 0, result.stderr
    tip = repo.git("rev-parse", "github-main")
    assert repo.git("rev-list", "github-main").split() == [tip, root]
    record_gate(repo, tip)
    record = store_path(repo, root)
    kept = record.read_bytes()
    record.unlink()
    refused = git_push(repo, "published", "github-main:main")
    assert refused.returncode != 0 and refused_without_receipt(repo, refused, root, via="hook")
    assert remote_refs(receiver, repo) == "" and not has_object(receiver, repo, root)
    record.write_bytes(kept)
    pushed = git_push(repo, "published", "github-main:main")
    assert pushed.returncode == 0, pushed.stderr
    assert repo.git("--git-dir", str(receiver), "rev-list", "main").split() == [tip, root]


def test_new_candidate_on_a_public_base_needs_no_retroactive_receipts(repo: Repo) -> None:
    base = published_base(repo)
    assert not store_path(repo, base).exists()
    repo.commit("version", {"pyproject.toml": VERSION.format("9.0.0")})
    result = repo.run("github_snapshot.sh", "--no-extensions")
    assert result.returncode == 0, result.stderr
    tip = repo.git("rev-parse", "github-main")
    assert repo.git("rev-parse", f"{tip}^") == base
    record_gate(repo, tip)
    result = push(repo, f"refs/heads/github-main {tip} refs/heads/snapshot/v9.0.0 {ZERO}\n")
    assert result.returncode == 0, result.stderr
    assert not store_path(repo, base).exists()


def test_a_local_tracking_ref_cannot_exempt_a_commit(repo: Repo) -> None:
    first, tip = chain(repo, published_base(repo))
    repo.git("update-ref", "refs/remotes/published/main", first)
    record_gate(repo, tip)
    receipt_for(repo, tip)
    result = push(repo, f"refs/heads/github-main {tip} refs/heads/main {published_base(repo)}\n")
    assert result.returncode == 1 and refused_without_receipt(repo, result, first, via="hook")


def test_a_walk_or_record_read_error_refuses(repo: Repo) -> None:
    base = published_base(repo)
    first, tip = chain(repo, base)
    record_snapshot(repo, tip)
    record_gate(repo, tip)
    repo.git("switch", "-q", "--detach")
    for ref in private_refs(repo):
        repo.git("update-ref", "-d", ref)
    update = f"refs/heads/github-main {tip} refs/heads/main {base}\n"
    record = store_path(repo, first)
    kept = record.read_bytes()
    record.unlink()
    record.mkdir()
    result = push(repo, update)
    assert result.returncode == 1 and refused_without_receipt(
        repo, result, first, "receipt-unreadable", via="hook"
    )
    record.rmdir()
    record.write_bytes(kept)
    assert push(repo, update).returncode == 0
    objects = Path(repo.git("rev-parse", "--path-format=absolute", "--git-path", "objects"))
    (objects / first[:2] / first[2:]).unlink()
    result = push(repo, update)
    assert result.returncode == 1
    assert refused(result, "pre-push", "receipts-invalid", status=1)
    assert "enumerate-failed" in repo.diagnostics(result)


def test_allowed_candidate_deletion_has_no_receipt_obligation(repo: Repo) -> None:
    repo.git("config", "--local", "--unset", "healthos.snapshotTrustDir")
    oid = published_base(repo)
    result = push(repo, f"(delete) {ZERO} refs/heads/snapshot/v0.2.1 {oid}\n")
    assert result.returncode == 0, result.stderr
    assert "snapshot receipt" not in result.stderr


def test_unenrolled_clone_refuses_github_pushes(repo: Repo) -> None:
    _, tip = chain(repo, published_base(repo))
    record_snapshot(repo, tip)
    record_gate(repo, tip)
    repo.git("config", "--local", "--unset", "healthos.snapshotTrustDir")
    result = push(repo, f"refs/heads/github-main {tip} refs/heads/main {published_base(repo)}\n")
    assert refused(result, "pre-push", "receipts-invalid", status=1)
    assert "trust-not-enrolled" in repo.diagnostics(result)


# --- copy resistance at the hook -----------------------------------------------------------------


def test_receipt_copied_to_the_same_tree_under_another_id_is_refused(repo: Repo) -> None:
    base = published_base(repo)
    _, tip = chain(repo, base)
    record_snapshot(repo, tip)
    twin = repo.git("commit-tree", f"{tip}^{{tree}}", "-p", f"{tip}^", "-m", "Twin fixture")
    repo.git("update-ref", "refs/heads/github-main", twin)
    store_path(repo, twin).write_bytes(store_path(repo, tip).read_bytes())
    record_gate(repo, twin)
    result = push(repo, f"refs/heads/github-main {twin} refs/heads/main {base}\n")
    assert result.returncode == 1
    assert refused_without_receipt(repo, result, twin, "receipt-other-commit", via="hook")


# --- independent gates and operations ------------------------------------------------------------


def test_snapshot_receipt_alone_keeps_the_original_ci_refusal(repo: Repo) -> None:
    _, tip = chain(repo, published_base(repo))
    record_snapshot(repo, tip)
    result = push(repo, f"refs/heads/github-main {tip} refs/heads/main {published_base(repo)}\n")
    assert refused(result, "pre-push", "ci-receipt-missing", status=1)
    assert "snapshot receipt" not in result.stderr and scanner_log(repo) == ""


def test_ci_receipt_alone_is_refused_after_a_clean_scan(repo: Repo) -> None:
    base = published_base(repo)
    first, tip = chain(repo, base)
    record_gate(repo, tip)
    result = push(repo, f"refs/heads/github-main {tip} refs/heads/main {base}\n")
    # Both new commits lack a receipt; each is refused for exactly that.
    expected = {first: "receipt-missing", tip: "receipt-missing"}
    assert receipt_refusal(repo, result, via="hook") == expected
    assert f"--log-opts={base}..{tip}\n" in scanner_log(repo)


def test_scanner_and_annotation_failures_still_block_with_both_receipts(repo: Repo) -> None:
    base = published_base(repo)
    _, tip = chain(repo, base)
    record_snapshot(repo, tip)
    record_gate(repo, tip)
    repo.git("tag", "-a", "-m", "inner note", "inner", tip)
    repo.git("-c", "advice.nestedTag=false", "tag", "-a", "-m", "outer note", "v9.0.0", "inner")
    outer = repo.git("rev-parse", "refs/tags/v9.0.0")
    tag_update = f"refs/tags/v9.0.0 {outer} refs/tags/v9.0.0 {ZERO}\n"
    assert push(repo, tag_update).returncode == 0
    inner = repo.git("rev-parse", "refs/tags/inner")
    repo.env["FIXTURE_TAG_OID"] = inner
    git_shim(repo, 'if [ "$*" = "cat-file -p $FIXTURE_TAG_OID" ]; then exit 7; fi')
    result = push(repo, tag_update)
    assert result.returncode == 1 and "cannot read or scan the annotation" in result.stderr
    git_shim(repo)
    scanner(repo).write_text("#!/bin/sh\nexit 1\n")
    result = push(repo, f"refs/heads/github-main {tip} refs/heads/main {base}\n")
    assert result.returncode == 1 and "gitleaks rejected" in result.stderr


def test_new_publishing_clone_succeeds_after_restoring_authentic_receipts(
    repo: Repo, tmp_path: Path
) -> None:
    base = published_base(repo)
    repo.commit("version", {"pyproject.toml": VERSION.format("9.0.0")})
    assert repo.run("github_snapshot.sh", "--no-extensions").returncode == 0
    tip = repo.git("rev-parse", "github-main")
    fresh = Repo(tmp_path / "publishing", Path(repo.env["HOME"]))
    fresh.env = dict(repo.env)
    fresh.path.mkdir()
    fresh.git("-c", "init.defaultBranch=github-main", "init", "-q")
    fresh.git(
        "fetch", "-q", "--update-head-ok", str(repo.path), "github-main:refs/heads/github-main"
    )
    fresh.git("remote", "add", "published", GITHUB_URL)
    hook = fresh.path / "scripts/hooks/pre-push"
    hook.parent.mkdir(parents=True)
    hook.write_text((repo.path / "scripts/hooks/pre-push").read_text())
    (fresh.path / "scripts/github_snapshot_receipt.py").write_text(
        (repo.path / "scripts/github_snapshot_receipt.py").read_text()
    )
    trust = repo.git("config", "healthos.snapshotTrustDir")
    fresh.git("config", "--local", "healthos.snapshotTrustDir", trust)
    record_gate(fresh, tip)
    update = f"refs/heads/github-main {tip} refs/heads/main {base}\n"
    result = push(fresh, update)
    assert result.returncode == 1 and refused_without_receipt(fresh, result, tip, via="hook")
    result = run_tool(fresh, "import", str(store_path(repo, tip)))
    assert result.returncode == 0 and result.stdout == "stored: record 1 of 1\n", result.stderr
    result = push(fresh, update)
    assert result.returncode == 0, result.stderr
    assert result.stderr.splitlines() == [
        "pre-push: GitHub ancestry check skipped because there are no private refs"
    ]


def test_receipts_do_not_change_private_mirror_pushes(repo: Repo) -> None:
    repo.git("config", "--local", "--unset", "healthos.snapshotTrustDir")
    repo.git("config", "--add", "healthos.privatePushUrl", PRIVATE_URL)
    oid = repo.git("rev-parse", "eklenti/x")
    result = push(repo, f"refs/heads/eklenti/x {oid} refs/heads/x {ZERO}\n", "mirror", PRIVATE_URL)
    assert result.returncode == 0, result.stderr


def test_fixture_trust_is_the_builders(repo: Repo) -> None:
    """The positive hook tests above use the same enrolled builder key the builder signs with."""
    key = repo.git("config", "healthos.snapshotSigningKey")
    signers = Path(repo.git("config", "healthos.snapshotTrustDir"), "allowed_signers")
    assert Path(key).with_suffix(".pub").read_text().split()[1] in signers.read_text()
