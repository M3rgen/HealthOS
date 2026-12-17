"""scripts/github_snapshot_receipt.py: format, strict verifier, trust and the atomic store.

All keys are disposable fixture keys made inside each test's temporary directory.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from support.refusals import printed_states, refused
from support.snapshot_receipts import (
    POLICY,
    RECEIPT_TOOL,
    Builder,
    all_pass,
    configure,
    enroll,
    envelope_for,
    named_details,
    payload_for,
    refused_without_receipt,
    run_tool,
    stand_in_for,
    store_path,
    write_record,
)
from test_branch_scripts import MIGRATION, Repo
from test_branch_scripts import repo as repo
from test_github_location_publication import LAT, LON

from scripts import github_snapshot_receipt as receipts

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("ssh-keygen") is None,
    reason="git and ssh-keygen are required",
)


def empty_repo(tmp_path: Path, name: str) -> Repo:
    home = tmp_path / f"{name}-home"
    home.mkdir()
    repo = Repo(tmp_path / name, home)
    repo.path.mkdir()
    repo.git("-c", "init.defaultBranch=main", "init", "-q")
    for key, value in {
        "user.name": "Test",
        "user.email": "test@example.invalid",
        "commit.gpgsign": "false",
    }.items():
        repo.git("config", key, value)
    return repo


def plain_repo(tmp_path: Path, name: str = "repo") -> Repo:
    repo = empty_repo(tmp_path, name)
    repo.commit("base", {"README.md": "Synthetic fixture\n"})
    return repo


@pytest.fixture
def builder(tmp_path: Path) -> Builder:
    return enroll(tmp_path / "keys")


@pytest.fixture
def clone(tmp_path: Path, builder: Builder) -> Repo:
    repo = plain_repo(tmp_path)
    configure(repo, builder)
    return repo


def sign_record(repo: Repo, builder: Builder, oid: str, **changes: object) -> Path:
    payload = receipts.encode_payload(payload_for(repo, oid, **changes))
    return write_record(repo, oid, envelope_for(builder.key, payload))


def raw_record(repo: Repo, builder: Builder, oid: str, payload: bytes) -> Path:
    return write_record(repo, oid, envelope_for(builder.key, payload))


def verify(repo: Repo, *revisions: str) -> subprocess.CompletedProcess[str]:
    return run_tool(repo, "verify", *revisions)


def head(repo: Repo) -> str:
    return repo.git("rev-parse", "HEAD")


def test_valid_receipt_verifies(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    path = sign_record(clone, builder, oid)
    result = verify(clone, oid)
    assert result.returncode == 0, result.stderr
    payload, _ = receipts.decode_envelope(path.read_bytes())
    receipt = receipts.decode_payload(payload)
    assert receipt.commit == oid and receipt.parents == ()
    assert receipt.tree == clone.git("rev-parse", "HEAD^{tree}")
    assert [name for name, _ in receipt.audits] == [name for name, _ in receipts.AUDITS]


def test_missing_receipt_names_the_commit(clone: Repo) -> None:
    oid = head(clone)
    result = verify(clone, oid)
    assert refused_without_receipt(clone, result, oid)


def edited_payload(repo: Repo, oid: str, edit: str) -> bytes:
    """Canonical payload bytes with one field changed, removed, added or spelled differently."""
    text = receipts.encode_payload(payload_for(repo, oid)).decode()
    value = json.loads(text)
    if edit == "missing-result":
        value["audits"] = value["audits"][:-1]
    elif edit == "reordered-results":
        value["audits"] = value["audits"][::-1]
    elif edit == "failed-outcome":
        value["audits"][-1][1] = "fail"
    elif edit == "extra-field":
        value["note"] = "x"
    elif edit == "missing-field":
        del value["scanner"]
    elif edit == "number":
        value["version"] = 1
    elif edit == "two-parents":
        value["parents"] = [oid, oid]
    elif edit == "unknown-schema":
        value["schema"] = "healthos.other"
    elif edit == "duplicate-field":
        return text.replace('"audits":', '"audits":[],"audits":', 1).encode()
    elif edit == "spacing":
        return json.dumps(value, sort_keys=True).encode()
    return receipts.canonical(value)


@pytest.mark.parametrize(
    "edit",
    [
        "missing-result",
        "reordered-results",
        "failed-outcome",
        "extra-field",
        "missing-field",
        "number",
        "two-parents",
        "unknown-schema",
        "duplicate-field",
        "spacing",
    ],
)
def test_signed_but_malformed_payload_is_refused(clone: Repo, builder: Builder, edit: str) -> None:
    oid = head(clone)
    raw_record(clone, builder, oid, edited_payload(clone, oid, edit))
    result = verify(clone, oid)
    assert result.returncode == 1, result.stderr
    assert refused_without_receipt(clone, result, oid, "receipt-malformed")


@pytest.mark.parametrize(
    "field, value, reason",
    [
        ("policy", "unreviewed-policy", "policy-not-enrolled"),
        ("tree", "1" * 40, "tree-differs"),
        ("parents", ("2" * 40,), "parents-differ"),
        ("issuer", "SHA256:" + "A" * 43, "issuer-mismatch"),
    ],
)
def test_signed_field_that_disagrees_is_refused(
    clone: Repo, builder: Builder, field: str, value: object, reason: str
) -> None:
    oid = head(clone)
    sign_record(clone, builder, oid, **{field: value})
    result = verify(clone, oid)
    assert refused_without_receipt(clone, result, oid, reason)


def test_changed_signed_bytes_are_refused(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    path = sign_record(clone, builder, oid)
    payload, signature = receipts.decode_envelope(path.read_bytes())
    forged = payload.replace(b'"policy":"fixture', b'"policy":"Fixture', 1)
    assert forged != payload
    path.write_bytes(receipts.encode_envelope(forged, signature))
    result = verify(clone, oid)
    assert result.returncode == 1 and "not signed by an enrolled" in result.stderr


def test_unknown_key_is_refused(clone: Repo, tmp_path: Path) -> None:
    oid = head(clone)
    stranger = enroll(tmp_path / "stranger", name="stranger")
    payload = receipts.encode_payload(
        payload_for(clone, oid, issuer=receipts.key_fingerprint(str(stranger.key)))
    )
    write_record(clone, oid, envelope_for(stranger.key, payload))
    result = verify(clone, oid)
    assert result.returncode == 1 and "not signed by an enrolled" in result.stderr


@pytest.mark.parametrize("cut", [1, 40, 400])
def test_truncated_envelope_is_refused(clone: Repo, builder: Builder, cut: int) -> None:
    oid = head(clone)
    path = sign_record(clone, builder, oid)
    path.write_bytes(path.read_bytes()[:-cut])
    result = verify(clone, oid)
    assert result.returncode == 1, result.stderr


def test_same_tree_under_another_commit_id_takes_no_receipt_from_it(
    clone: Repo, builder: Builder
) -> None:
    """Looks the same but is different: the identical tree under a new ID, a copied receipt."""
    audited = head(clone)
    path = sign_record(clone, builder, audited)
    twin = clone.git("commit-tree", f"{audited}^{{tree}}", "-m", "Same tree, new commit")
    assert twin != audited
    assert clone.git("rev-parse", f"{twin}^{{tree}}") == clone.git("rev-parse", "HEAD^{tree}")
    copy = store_path(clone, twin)
    copy.write_bytes(path.read_bytes())
    result = verify(clone, twin)
    assert result.returncode == 1
    assert refused_without_receipt(clone, result, twin, "receipt-other-commit")
    assert audited not in result.stdout + result.stderr
    assert verify(clone, audited).returncode == 0


def test_identical_commit_bytes_stored_twice_are_one_object(
    clone: Repo, builder: Builder, tmp_path: Path
) -> None:
    """Looks different but is the same: identical bytes written again by anyone are one commit.

    A receipt attests that the builder produced these bytes; it cannot tell who stored an
    identical object first (docs/DEVELOPMENT.md, limits).
    """
    audited = head(clone)
    path = sign_record(clone, builder, audited)
    raw = subprocess.run(
        ["git", "cat-file", "commit", audited], cwd=clone.path, capture_output=True, check=True
    ).stdout
    elsewhere = empty_repo(tmp_path, "elsewhere")
    configure(elsewhere, builder, signing=False)
    blob = (
        subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=elsewhere.path,
            input=b"Synthetic fixture\n",
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    elsewhere.git("update-index", "--add", "--cacheinfo", f"100644,{blob},README.md")
    assert elsewhere.git("write-tree") == clone.git("rev-parse", "HEAD^{tree}")
    rewritten = (
        subprocess.run(
            ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
            cwd=elsewhere.path,
            input=raw,
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    assert rewritten == audited
    write_record(elsewhere, audited, path.read_bytes())
    result = verify(elsewhere, audited)
    assert result.returncode == 0, result.stderr


# --- trust ---------------------------------------------------------------------------------------


def shipped(repo: Repo, *args: str) -> subprocess.CompletedProcess[str]:
    """The real verifier file, with its production ownership rule."""
    return subprocess.run(
        ["python3", "-I", str(RECEIPT_TOOL), *args],
        cwd=repo.path,
        env=repo.env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_trust_owned_by_the_publishing_account_is_refused(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    sign_record(clone, builder, oid)
    assert verify(clone, oid).returncode == 0  # the stand-in names another publishing account
    result = shipped(clone, "verify", oid)
    assert result.returncode == 1 and "belongs to the publishing account" in result.stderr


@pytest.mark.parametrize("target", ["directory", "parent", "allowed_signers", "policies"])
def test_trust_writable_by_others_is_refused(clone: Repo, builder: Builder, target: str) -> None:
    oid = head(clone)
    sign_record(clone, builder, oid)
    path = {
        "directory": builder.trust,
        "parent": builder.trust.parent,
        "allowed_signers": builder.trust / "allowed_signers",
        "policies": builder.trust / "policies",
    }[target]
    path.chmod(path.stat().st_mode | 0o020)
    result = verify(clone, oid)
    assert refused(result, "github_snapshot_receipt", "trust-unprotected", status=1)


def test_trust_file_must_not_be_a_link(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    sign_record(clone, builder, oid)
    signers = builder.trust / "allowed_signers"
    elsewhere = builder.trust.parent / "elsewhere"
    signers.rename(elsewhere)
    signers.symlink_to(elsewhere)
    result = verify(clone, oid)
    assert refused(result, "github_snapshot_receipt", "trust-unreadable", status=1)


@pytest.mark.parametrize(
    "line",
    [
        "snapshot-builder ssh-ed25519 {blob}",
        'snapshot-builder namespaces="other" ssh-ed25519 {blob}',
        'other-principal namespaces="healthos-snapshot-audit-v1" ssh-ed25519 {blob}',
        'snapshot-builder,other namespaces="healthos-snapshot-audit-v1" ssh-ed25519 {blob}',
        'snapshot-builder cert-authority namespaces="{namespace}" ssh-ed25519 {blob}',
        'snapshot-builder namespaces="healthos-snapshot-audit-v1" ssh-rsa {blob}',
    ],
)
def test_only_plain_ed25519_builder_lines_are_enrolled(
    clone: Repo, builder: Builder, line: str
) -> None:
    oid = head(clone)
    sign_record(clone, builder, oid)
    blob = builder.key.with_suffix(".pub").read_text().split()[1]
    signers = builder.trust / "allowed_signers"
    added = line.format(blob=blob, namespace=receipts.NAMESPACE)
    signers.write_text(signers.read_text() + added + "\n")
    result = verify(clone, oid)
    assert refused(result, "github_snapshot_receipt", "trust-invalid", status=1)


def test_trust_needs_enrollment(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    sign_record(clone, builder, oid)
    (builder.trust / "policies").write_text("# none yet\n")
    result = verify(clone, oid)
    assert refused(result, "github_snapshot_receipt", "trust-invalid", status=1)
    clone.git("config", "--local", "healthos.snapshotTrustDir", "relative/trust")
    result = verify(clone, oid)
    assert result.returncode == 1 and "must be an absolute path" in result.stderr
    clone.git("config", "--local", "--unset", "healthos.snapshotTrustDir")
    result = verify(clone, oid)
    assert result.returncode == 1 and "no snapshot receipt trust is enrolled" in result.stderr


def test_trust_outside_repository_config_is_ignored(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    sign_record(clone, builder, oid)
    clone.git("config", "--local", "--unset", "healthos.snapshotTrustDir")
    clone.env["GIT_CONFIG_PARAMETERS"] = f"'healthos.snapshotTrustDir={builder.trust}'"
    result = verify(clone, oid)
    assert result.returncode == 1 and "no snapshot receipt trust is enrolled" in result.stderr


def test_ownership_rule_reads_no_environment() -> None:
    """The production module names no variable that could change whose files are trusted."""
    source = Path(receipts.__file__).read_text(encoding="utf-8")
    rule = source.split("def _trust_owner_problem", 1)[1].split("\ndef ", 1)[0]
    assert "os.geteuid()" in rule and "environ" not in rule
    assert "HEALTHOS_SNAPSHOT_TRUST" not in source and "os.environ.get" not in source


def test_revoked_key_refuses_its_receipts(clone: Repo, builder: Builder, tmp_path: Path) -> None:
    oid = head(clone)
    sign_record(clone, builder, oid)
    successor = enroll(tmp_path / "next", name="next")
    signers = builder.trust / "allowed_signers"
    signers.write_text((successor.trust / "allowed_signers").read_text())
    result = verify(clone, oid)
    assert result.returncode == 1 and "not signed by an enrolled" in result.stderr


# --- store ---------------------------------------------------------------------------------------


def repository(repo: Repo) -> receipts.Repository:
    common = Path(repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    return receipts.Repository(common, "sha1")


def envelope(repo: Repo, builder: Builder, oid: str, **changes: object) -> bytes:
    payload = receipts.encode_payload(payload_for(repo, oid, **changes))
    return envelope_for(builder.key, payload)


def test_store_installs_once_and_keeps_conflicting_records(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    first = envelope(clone, builder, oid)
    store = repository(clone)
    assert receipts.install(store, oid, first) == "stored"
    assert receipts.install(store, oid, first) == "present"
    other = envelope(clone, builder, oid, scanner="8.30.2")
    with pytest.raises(receipts.Refusal, match="record-conflict"):
        receipts.install(store, oid, other)
    assert store.record(oid).read_bytes() == first
    assert sorted(path.name for path in store.store.iterdir()) == [f"{oid}.json"]
    for directory in (store.store, store.store.parent, store.store.parent.parent):
        assert directory.stat().st_mode & 0o777 == 0o700
    assert store.record(oid).stat().st_mode & 0o777 == 0o600


def test_store_refuses_a_link_or_an_open_store(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    record = envelope(clone, builder, oid)
    store = repository(clone)
    receipts.private_directory(store)
    target = clone.path.parent / "planted.json"
    target.write_bytes(record)
    store.record(oid).symlink_to(target)
    # A link is not a readable record: refused as one that could not be compared (not "different").
    with pytest.raises(receipts.Refusal, match="^record-unconfirmed$"):
        receipts.install(store, oid, record)
    assert verify(clone, oid).returncode == 1
    store.record(oid).unlink()
    store.store.chmod(0o755)
    with pytest.raises(receipts.Refusal, match="^store-unusable$"):
        receipts.install(store, oid, record)


def test_interrupted_write_leaves_nothing_that_verifies(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    record = envelope(clone, builder, oid)
    store = repository(clone)
    directory = receipts.private_directory(store)
    # What a writer killed before its link leaves behind: a partial temporary file only.
    (directory / ".incoming-killed").write_bytes(record[: len(record) // 2])
    result = verify(clone, oid)
    assert result.returncode == 1 and "missing" in result.stderr
    assert receipts.install(store, oid, record) == "stored"
    assert verify(clone, oid).returncode == 0


def test_record_that_is_not_a_regular_file_is_refused_without_waiting(clone: Repo) -> None:
    oid = head(clone)
    path = store_path(clone, oid)
    path.parent.mkdir(parents=True)
    os.mkfifo(path)
    result = subprocess.run(
        ["python3", "-I", str(stand_in_for(clone)), "verify", oid],
        cwd=clone.path,
        env=clone.env,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert refused_without_receipt(clone, result, oid, "receipt-unreadable")


# --- import --------------------------------------------------------------------------------------


def test_import_installs_only_verified_records(
    clone: Repo, builder: Builder, tmp_path: Path
) -> None:
    oid = head(clone)
    transfer = tmp_path / "transfer"
    transfer.mkdir()
    good = transfer / "good.json"
    good.write_bytes(envelope(clone, builder, oid))
    stranger = enroll(tmp_path / "stranger", name="stranger")
    forged_payload = receipts.encode_payload(
        payload_for(clone, oid, issuer=receipts.key_fingerprint(str(stranger.key)))
    )
    forged = transfer / "forged.json"
    forged.write_bytes(envelope_for(stranger.key, forged_payload))
    result = run_tool(clone, "import", str(good), str(forged))
    assert refused(result, "github_snapshot_receipt", "record-invalid", status=1)
    assert "record 2 is not a valid receipt" in result.stderr
    assert "forged.json" not in result.stderr
    assert not store_path(clone, oid).exists()
    result = run_tool(clone, "import", str(good))
    assert result.returncode == 0, result.stderr
    assert result.stdout == "stored: record 1 of 1\n"
    assert verify(clone, oid).returncode == 0
    assert run_tool(clone, "import", str(good)).stdout == "present: record 1 of 1\n"


def test_import_cannot_certify_an_arbitrary_commit(
    clone: Repo, builder: Builder, tmp_path: Path
) -> None:
    """Publishing-clone access alone: no key, so no receipt names a commit of its choosing."""
    audited = head(clone)
    clone.commit("unaudited", {"notes.txt": "Synthetic private note\n"})
    unaudited = head(clone)
    record = tmp_path / "copied.json"
    record.write_bytes(envelope(clone, builder, audited))
    absent = tmp_path / "absent.json"
    absent.write_bytes(envelope(clone, builder, audited, commit="3" * 40))
    clone.git("config", "--local", "--unset", "healthos.snapshotSigningKey")
    result = run_tool(clone, "import", str(record))
    assert result.returncode == 0  # the authentic record installs under its own commit only
    assert verify(clone, audited).returncode == 0
    assert verify(clone, unaudited).returncode == 1
    # A record for an object this clone does not hold proves nothing and is refused.
    result = run_tool(clone, "import", str(absent))
    assert refused(result, "github_snapshot_receipt", "record-invalid", status=1)
    assert "commits-unreadable" in named_details(clone, result.stderr)


def test_command_line_offers_no_signing_of_a_given_commit(clone: Repo) -> None:
    oid = head(clone)
    required = ("--tree", oid, "--message-file", "m", "--outcomes", "o")
    result = run_tool(clone, "issue", *required, "--commit", oid)
    assert refused(result, "github_snapshot_receipt", "request-invalid", status=1)
    assert "--commit" not in result.stderr
    for command in ("sign", "certify"):
        result = run_tool(clone, command, oid)
        assert refused(result, "github_snapshot_receipt", "request-invalid", status=1)
        assert command not in result.stderr


def test_policy_is_a_listed_revision(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    sign_record(clone, builder, oid)
    assert verify(clone, oid).returncode == 0
    (builder.trust / "policies").write_text("fixture-policy-2\n")
    result = verify(clone, oid)
    assert refused_without_receipt(clone, result, oid, "policy-not-enrolled")


def test_payload_encoding_is_canonical_base64(clone: Repo, builder: Builder) -> None:
    oid = head(clone)
    path = sign_record(clone, builder, oid)
    value = json.loads(path.read_bytes())
    value["payload"] = base64.b64encode(base64.b64decode(value["payload"])).decode() + "\n"
    path.write_bytes(receipts.canonical(value) + b"\n")
    result = verify(clone, oid)
    assert result.returncode == 1 and "malformed" in result.stderr


# --- issuance through the normal builder entry point ---------------------------------------------


def ledger(repo: Repo) -> Path:
    common = Path(repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    return common / "healthos-snapshot-audit"


def records(repo: Repo) -> list[str]:
    return sorted(path.stem for path in (ledger(repo) / "v1/sha1").glob("*.json"))


def receipt_of(repo: Repo, oid: str) -> receipts.Receipt:
    payload, _ = receipts.decode_envelope(store_path(repo, oid).read_bytes())
    return receipts.decode_payload(payload)


def builder_digest(root: Path) -> str:
    manifest = hashlib.sha256()
    for name in receipts.BUILDER_FILES:
        path = root / name
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "absent"
        manifest.update(f"{name}\0{digest}\n".encode())
    return f"sha256:{manifest.hexdigest()}"


def commit_objects(repo: Repo) -> dict[str, str]:
    """Every commit object in the repository, reachable or not, with its subject."""
    listing = repo.git(
        "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)"
    )
    commits = [line.split()[0] for line in listing.splitlines() if line.endswith(" commit")]
    return {oid: repo.git("log", "-1", "--format=%s", oid) for oid in commits}


def shim(repo: Repo, name: str, body: str) -> None:
    """A stand-in for `name` first on PATH that runs `body`, then the real program."""
    real = shutil.which(name)
    assert real
    path = Path(repo.env["HOME"]) / "bin" / name
    path.write_text(f'#!/bin/sh\n{body}\nexec "{real}" "$@"\n')
    path.chmod(0o755)


def signing_program(repo: Repo, body: str) -> None:
    """A signing program for the stand-in verifier only (FIXTURE_SSH_KEYGEN), then the real one."""
    path = Path(repo.env["HOME"]) / "fixture-ssh-keygen"
    path.write_text(f'#!/bin/sh\n{body}\nexec {receipts.SSH_KEYGEN} "$@"\n')
    path.chmod(0o755)
    repo.env["FIXTURE_SSH_KEYGEN"] = str(path)


def test_real_build_signs_exactly_its_final_commit(repo: Repo) -> None:
    before = repo.git("rev-parse", "github-main")
    result = repo.run("github_snapshot.sh")
    assert result.returncode == 0, result.stderr
    tip = repo.git("rev-parse", "github-main")
    assert f"snapshot receipt: {tip}\n" in result.stdout
    assert records(repo) == [tip]
    receipt = receipt_of(repo, tip)
    assert receipt.commit == tip and receipt.parents == (before,)
    assert receipt.tree == repo.git("rev-parse", "github-main^{tree}")
    assert receipt.audits == all_pass() and receipt.policy == POLICY
    # The digest of the installation that ran (this fixture's own files), not of this checkout.
    assert receipt.builder == builder_digest(repo.path) == receipts.builder_release(repo.path)
    assert receipt.builder != builder_digest(RECEIPT_TOOL.parents[1])
    assert receipt.scanner == "8.30.1"
    assert receipt.issuer == receipts.key_fingerprint(
        repo.git("config", "healthos.snapshotSigningKey")
    )
    assert "notes/maintainer-log.md" not in repo.files(tip)
    temporary = [
        oid for oid, subject in commit_objects(repo).items() if "snapshot merge" in subject
    ]
    assert temporary and not set(temporary) & set(records(repo))
    assert run_tool(repo, "verify", "github-main").returncode == 0
    for oid in temporary:
        assert run_tool(repo, "verify", oid).returncode == 1


def test_dry_run_and_unchanged_tree_mint_nothing(repo: Repo) -> None:
    before = repo.git("rev-parse", "github-main")
    result = repo.run("github_snapshot.sh", "--dry-run")
    assert result.returncode == 0, result.stderr
    assert not ledger(repo).exists() and repo.git("rev-parse", "github-main") == before
    assert repo.run("github_snapshot.sh").returncode == 0
    tip = repo.git("rev-parse", "github-main")
    again = repo.run("github_snapshot.sh")
    assert again.returncode == 0 and "already has this tree; nothing to do" in again.stdout
    assert records(repo) == [tip] and repo.git("rev-parse", "github-main") == tip


def test_gate_dry_run_command_needs_no_key_and_mints_nothing(repo: Repo) -> None:
    """The lane gate runs exactly this command in clones that hold no signing key."""
    for key in ("healthos.snapshotSigningKey", "healthos.snapshotPolicy"):
        repo.git("config", "--unset", key)
    repo.commit("fixture", {"README.md": "See maintainer-log.md\n"})
    before = repo.git("rev-parse", "github-main")
    arguments = ("--source", "HEAD", "--no-extensions", "--allow-references", "--dry-run")
    result = repo.run("github_snapshot.sh", *arguments)
    assert result.returncode == 0, result.stderr
    assert "dry run: tree" in result.stdout
    assert not ledger(repo).exists() and repo.git("rev-parse", "github-main") == before


FAILURES = {
    "message": ((), {}, ("-m", "Release abc1234"), 1, "message-rejected"),
    "forbidden": ((), {"notes/public.txt": "private-host-fixture\n"}, (), 1, "forbidden-pattern"),
    "data": ((), {"exports/day.csv": "a,b\n"}, (), 1, "data-files"),
    "location": ((), {"docs/route.md": f"Start: {LAT}, {LON}\n"}, (), 1, "locations"),
    "gitleaks": (("scanner-rejects",), {}, (), 1, "gitleaks-rejected"),
    "scanner-version": (("scanner-version",), {}, (), 2, "receipt-issuance-failed"),
    "heads": (
        (),
        {"migrations/versions/m0002.py": MIGRATION.format(rev="0002", down='"0001"')},
        (),
        2,
        "alembic-heads",
    ),
    "references": ((), {"README.md": "See maintainer-log.md\n"}, (), 1, "excluded-references"),
    "reference-search": (("grep-error",), {}, (), 2, "reference-search-failed"),
    "override": (
        (),
        {},
        ("--override", "notes/maintainer-log.md=main"),
        1,
        "excluded-path-reintroduced",
    ),
    "no-key": (("no-key",), {}, (), 2, "receipt-issuance-failed"),
    "no-policy": (("no-policy",), {}, (), 2, "receipt-issuance-failed"),
    "signing": (("sign-fails",), {}, (), 2, "receipt-issuance-failed"),
    "lock": (("locked",), {}, (), 2, "builder-locked"),
    "store": (("open-store",), {}, (), 2, "receipt-issuance-failed"),
}
# Issuance failures share the builder's code; each has its own reason in the receipt tool's line,
# which the builder captured into this run's diagnostic file.
INNER = {
    "scanner-version": "issue-scanner-version",
    "no-key": "issue-setting-missing",
    "no-policy": "issue-setting-missing",
    "signing": "issue-signing-failed",
    "store": "store-unusable",
}


@pytest.mark.parametrize("case", FAILURES)
def test_failed_audit_or_issuance_mints_nothing_and_keeps_the_branch(repo: Repo, case: str) -> None:
    setups, files, arguments, status, message = FAILURES[case]
    if files:
        repo.commit("fixture", files)
    scanner = Path(repo.env["HOME"]) / "bin/gitleaks"
    for setup in setups:
        if setup == "scanner-rejects":
            scanner.write_text(
                '#!/bin/sh\n[ "$*" = version ] && { echo 8.30.1; exit 0; }\nexit 1\n'
            )
        elif setup == "scanner-version":
            scanner.write_text('#!/bin/sh\n[ "$*" = version ] && exit 3\nexit 0\n')
        elif setup == "grep-error":
            shim(repo, "git", '[ "$1 $2" = "grep -n" ] && exit 2')
        elif setup == "no-key":
            repo.git("config", "--unset", "healthos.snapshotSigningKey")
        elif setup == "no-policy":
            repo.git("config", "--unset", "healthos.snapshotPolicy")
        elif setup == "sign-fails":
            signing_program(repo, '[ "$1 $2" = "-Y sign" ] && exit 1')
        elif setup == "locked":
            (ledger(repo) / "builder.lock").mkdir(parents=True)
        elif setup == "open-store":
            (ledger(repo) / "v1").mkdir(parents=True, mode=0o755)
            (ledger(repo) / "v1").chmod(0o755)
    before = repo.git("rev-parse", "github-main")
    result = repo.run("github_snapshot.sh", *arguments)
    # `message` is the builder's refusal code; the receipt tool's own reason is in the details.
    assert refused(result, "github_snapshot", message, status=status)
    if case in INNER:
        inner = re.findall(
            r"^github_snapshot_receipt: refused: ([a-z0-9-]+):", repo.diagnostics(result), re.M
        )
        assert inner == [INNER[case]], inner
    assert records(repo) == []
    assert repo.git("rev-parse", "github-main") == before
    if case == "lock":
        assert (ledger(repo) / "builder.lock").is_dir()  # another builder's lock is left alone
    elif ledger(repo).exists():
        assert not (ledger(repo) / "builder.lock").exists()


def test_reference_waiver_is_signed_as_its_own_outcome(repo: Repo) -> None:
    repo.commit("fixture", {"README.md": "See maintainer-log.md\n"})
    result = repo.run("github_snapshot.sh", "--allow-references")
    assert result.returncode == 0, result.stderr
    tip = repo.git("rev-parse", "github-main")
    outcomes = dict(receipt_of(repo, tip).audits)
    assert outcomes["excluded-references"] == "waived-by-builder-option"
    assert {name: value for name, value in outcomes.items() if name != "excluded-references"} == {
        name: value for name, value in all_pass() if name != "excluded-references"
    }
    assert run_tool(repo, "verify", tip).returncode == 0


def test_absent_migrations_directory_is_a_positive_outcome(repo: Repo) -> None:
    repo.git("rm", "-r", "-q", "migrations")
    repo.git("commit", "-q", "-m", "no migrations")
    result = repo.run("github_snapshot.sh", "--no-extensions")
    assert result.returncode == 0, result.stderr
    tip = repo.git("rev-parse", "github-main")
    assert dict(receipt_of(repo, tip).audits)["migration-heads"] == "no-migrations-directory"


def test_unreadable_migrations_are_an_error_not_an_absence(repo: Repo) -> None:
    repo.git("rm", "-r", "-q", "migrations")
    repo.commit("versions as a file", {"migrations/versions": "not a directory\n"})
    before = repo.git("rev-parse", "github-main")
    for arguments in (("--dry-run",), ()):
        result = repo.run("github_snapshot.sh", "--no-extensions", *arguments)
        assert refused(result, "github_snapshot", "alembic-check-failed", status=2)
        assert "is not a directory" in repo.diagnostics(result)
    assert records(repo) == [] and repo.git("rev-parse", "github-main") == before


def test_initial_root_creates_an_audited_parentless_snapshot(repo: Repo) -> None:
    missing = repo.run("github_snapshot.sh", "--branch", "public-root")
    assert refused(missing, "github_snapshot", "unknown-branch", status=2)
    result = repo.run("github_snapshot.sh", "--branch", "public-root", "--initial-root")
    assert result.returncode == 0, result.stderr
    root = repo.git("rev-parse", "public-root")
    assert "(initial root)" in result.stdout
    assert receipt_of(repo, root).parents == () and repo.git("rev-list", "--count", root) == "1"
    again = repo.run("github_snapshot.sh", "--branch", "public-root", "--initial-root")
    assert refused(again, "github_snapshot", "initial-root-branch-exists", status=2)
    repo.commit("next", {"app/next.py": "VALUE = 2\n"})
    result = repo.run("github_snapshot.sh", "--branch", "public-root")
    assert result.returncode == 0, result.stderr
    child = repo.git("rev-parse", "public-root")
    assert receipt_of(repo, child).parents == (root,)
    assert records(repo) == sorted([root, child])


def test_a_stale_builder_cannot_move_the_winning_branch(repo: Repo) -> None:
    start = repo.git("rev-parse", "github-main")
    assert repo.run("github_snapshot.sh").returncode == 0
    winner = repo.git("rev-parse", "github-main")
    winning_record = store_path(repo, winner).read_bytes()
    # A second build began from the same parent; the winner lands while it signs.
    repo.git("update-ref", "refs/heads/github-main", start)
    repo.commit("later source", {"app/later.py": "VALUE = 9\n"})
    repo.env["WINNER"] = winner
    signing_program(
        repo, '[ "$1 $2" = "-Y sign" ] && git update-ref refs/heads/github-main "$WINNER"'
    )
    result = repo.run("github_snapshot.sh")
    assert result.returncode == 2 and "moved during this build" in result.stderr
    assert repo.git("rev-parse", "github-main") == winner
    assert store_path(repo, winner).read_bytes() == winning_record
    # A refused run prints no review, so the stale commit is the ledger's other record.
    assert "snapshot receipt:" not in result.stdout + result.stderr
    (stale,) = set(records(repo)) - {winner}
    # The stale writer's record is authentic for its own dangling commit and nothing else.
    assert receipt_of(repo, stale).parents == (start,)
    assert stale not in repo.git("for-each-ref", "--format=%(objectname)")


def test_identical_rebuild_reuses_the_identical_record(repo: Repo) -> None:
    """An interrupted ref update, retried: identical commit bytes, the identical record."""
    repo.env.update(
        GIT_AUTHOR_DATE="2026-12-01T00:00:00Z", GIT_COMMITTER_DATE="2026-12-01T00:00:00Z"
    )
    start = repo.git("rev-parse", "github-main")
    assert repo.run("github_snapshot.sh").returncode == 0
    tip = repo.git("rev-parse", "github-main")
    record = store_path(repo, tip).read_bytes()
    repo.git("update-ref", "refs/heads/github-main", start)
    result = repo.run("github_snapshot.sh")
    assert result.returncode == 0, result.stderr
    assert repo.git("rev-parse", "github-main") == tip
    assert store_path(repo, tip).read_bytes() == record


def test_conflicting_record_stops_a_rebuild(repo: Repo) -> None:
    repo.env.update(
        GIT_AUTHOR_DATE="2026-12-01T00:00:00Z", GIT_COMMITTER_DATE="2026-12-01T00:00:00Z"
    )
    start = repo.git("rev-parse", "github-main")
    assert repo.run("github_snapshot.sh").returncode == 0
    tip = repo.git("rev-parse", "github-main")
    key = Path(repo.git("config", "healthos.snapshotSigningKey"))
    other = receipts.encode_payload(payload_for(repo, tip, scanner="8.30.2"))
    store_path(repo, tip).write_bytes(envelope_for(key, other))
    planted = store_path(repo, tip).read_bytes()
    repo.git("update-ref", "refs/heads/github-main", start)
    result = repo.run("github_snapshot.sh")
    assert refused(result, "github_snapshot", "receipt-issuance-failed", status=2)
    assert "record-conflict" in repo.diagnostics(result)
    assert repo.git("rev-parse", "github-main") == start
    assert store_path(repo, tip).read_bytes() == planted


def issue_request(repo: Repo, lines: list[str], message: bytes) -> subprocess.CompletedProcess[str]:
    work = Path(repo.env["HOME"])
    (work / "audits").write_text("".join(f"{line}\n" for line in lines))
    (work / "message").write_bytes(message)
    tree = repo.git("rev-parse", "main^{tree}")
    return run_tool(
        repo,
        "issue",
        "--tree",
        tree,
        "--parent",
        repo.git("rev-parse", "github-main"),
        "--message-file",
        str(work / "message"),
        "--outcomes",
        str(work / "audits"),
    )


def audit_lines(repo: Repo, message: bytes) -> list[str]:
    tree = repo.git("rev-parse", "main^{tree}")
    lines = [f"audit {name} {outcome} {tree}" for name, outcome in all_pass()]
    scanner = Path(repo.env["HOME"]) / "bin/gitleaks"
    return [
        *lines,
        f"scanner {tree} {scanner}",
        f"message {tree} {hashlib.sha256(message).hexdigest()}",
    ]


@pytest.mark.parametrize("damage", ["other-message", "missing-audit", "other-tree", "bad-outcome"])
def test_issue_signs_only_a_complete_record_for_the_same_tree_and_message(
    repo: Repo, damage: str
) -> None:
    message = b"Release\n\nSource: dev 0000000\n"
    lines = audit_lines(repo, message)
    tree = repo.git("rev-parse", "main^{tree}")
    if damage == "other-message":
        message = b"Another message\n"
    elif damage == "missing-audit":
        lines = lines[1:]
    elif damage == "other-tree":
        lines[0] = lines[0].replace(tree, "1" * 40)
    else:
        lines[-3] = lines[-3].replace(" pass ", " skipped ")
    commits = set(commit_objects(repo))
    result = issue_request(repo, lines, message)
    code = "issue-message-differs" if damage == "other-message" else "issue-audit-record"
    assert refused(result, "github_snapshot_receipt", code, status=2)
    # Only what was read back: the store, once issuance began (the audit record is read first).
    assert printed_states("github_snapshot_receipt", result.stderr) in ([], ["store-unchanged"])
    assert set(commit_objects(repo)) == commits and records(repo) == []
    assert issue_request(repo, audit_lines(repo, message), message).returncode == 0


@pytest.mark.skipif(os.geteuid() == 0, reason="root owns / and is refused as a publisher")
def test_production_ownership_check_accepts_a_root_owned_directory() -> None:
    """The real rule: a root-owned, unwritable path passes; only its files are absent here."""
    with pytest.raises(receipts.Refusal, match=r"^trust-unreadable$"):
        receipts.load_trust("/")
