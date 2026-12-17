"""Disposable snapshot-receipt keys and trust for synthetic repositories.

Every key here is generated inside a test's temporary directory and thrown away with it. The
trust files belong to the account running the tests, which the shipped verifier rightly refuses.
So synthetic repositories get a stand-in `scripts/github_snapshot_receipt.py` (STAND_IN): it
loads the real module by absolute path, replaces only the ownership rule with the same rule
against an account no fixture file belongs to, and calls the real main(). Production code reads
no environment for that rule; tests/test_github_snapshot_receipt.py runs the shipped file and the
real rule directly. The module runs as the fixture's own installation: its builder release digest
is read from the files beside the stand-in, so changing a fixture's builder file changes the
digest its receipts carry.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from scripts import github_snapshot_receipt as receipts

POLICY = "fixture-policy-1"
# An account ID no fixture file belongs to: the stand-in's publishing account.
FIXTURE_PUBLISHER_UID = 2147483000
RECEIPT_TOOL = Path(__file__).resolve().parents[2] / "scripts/github_snapshot_receipt.py"
# Test code, written into synthetic repositories; runs under Python 3.9 like the real module.
STAND_IN = f'''"""Test stand-in for the snapshot receipt verifier (tests/support)."""
import importlib.util
import os
import sys

spec = importlib.util.spec_from_file_location("github_snapshot_receipt", {str(RECEIPT_TOOL)!r})
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)


def fixture_rule(path, info, sticky_allowed):
    return module._ownership_problem(path, info, {FIXTURE_PUBLISHER_UID}, False, sticky_allowed)


module._trust_owner_problem = fixture_rule
# The builder release digest is read from this installation (scripts/ beside this file).
module.__file__ = __file__
# Only tests of the deadlines shorten them.
if os.environ.get("FIXTURE_DEADLINE"):
    module.GIT_SECONDS = module.SIGNATURE_SECONDS = float(os.environ["FIXTURE_DEADLINE"])
# Only tests that must make signing fail or race name another signing program.
if os.environ.get("FIXTURE_SSH_KEYGEN"):
    module.ssh_keygen = lambda: os.environ["FIXTURE_SSH_KEYGEN"]
# Only the refusal table test points the real ownership check at a program of its own.
if os.environ.get("FIXTURE_SSH_KEYGEN_PATH"):
    module.SSH_KEYGEN = os.environ["FIXTURE_SSH_KEYGEN_PATH"]
# Only the interruption tests learn when the tool starts reading its standard input.
if os.environ.get("FIXTURE_READY"):
    class _Ready:
        def __init__(self, stream):
            self.stream = stream

        def read(self, *args):
            open(os.environ["FIXTURE_READY"], "w").close()
            return self.stream.read(*args)

        def __getattr__(self, name):
            return getattr(self.stream, name)

    sys.stdin = _Ready(sys.stdin)
sys.exit(module.main())
'''


def install_stand_in(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(STAND_IN, encoding="utf-8")
    return path


class GitRepo(Protocol):
    path: Path
    env: dict[str, str]

    def git(self, *args: str) -> str: ...


@dataclass(frozen=True)
class Builder:
    """A fixture builder identity: its private key and the trust directory enrolling it."""

    key: Path
    trust: Path


def new_key(directory: Path, name: str) -> Path:
    key = directory / name
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "fixture", "-f", str(key)],
        check=True,
        capture_output=True,
    )
    return key


def signer_line(key: Path) -> str:
    kind, blob = key.with_suffix(".pub").read_text().split()[:2]
    return f'{receipts.PRINCIPAL} namespaces="{receipts.NAMESPACE}" {kind} {blob} fixture\n'


def enroll_installation(builder: Builder, root: Path) -> str:
    """Enroll the builder release of the fixture installation at `root` too; return its digest."""
    digest = receipts.builder_release(root)
    builders = builder.trust / "builders"
    builders.write_text(builders.read_text() + f"{digest}\n")
    return digest


def enroll(directory: Path, name: str = "builder", policies: str = POLICY) -> Builder:
    """A fresh Ed25519 fixture key and a trust directory that enrolls it."""
    directory.mkdir(parents=True, exist_ok=True)
    key = new_key(directory, f"{name}-key")
    trust = directory / f"{name}-trust"
    trust.mkdir(mode=0o755)
    (trust / "allowed_signers").write_text(signer_line(key))
    (trust / "policies").write_text(f"# fixture policies\n{policies}\n")
    (trust / "builders").write_text(f"# fixture builders\n{receipts.builder_release()}\n")
    for path in (trust, trust / "allowed_signers", trust / "policies", trust / "builders"):
        path.chmod(0o755 if path.is_dir() else 0o644)
    return Builder(key, trust)


def configure(repo: GitRepo, builder: Builder, *, signing: bool = True) -> None:
    """Enroll the trust in `repo`; with `signing`, also make it the builder's clone."""
    repo.git("config", "--local", "healthos.snapshotTrustDir", str(builder.trust))
    if signing:
        repo.git("config", "--local", "healthos.snapshotSigningKey", str(builder.key))
        repo.git("config", "--local", "healthos.snapshotPolicy", POLICY)


def all_pass() -> tuple[tuple[str, str], ...]:
    outcome = {"migration-heads": "no-multiple-heads"}
    return tuple((name, outcome.get(name, "pass")) for name, _ in receipts.AUDITS)


def payload_for(repo: GitRepo, oid: str, **changes: object) -> receipts.Receipt:
    """The receipt the builder would sign for `oid`, with `changes` applied."""
    raw = repo.git("cat-file", "commit", oid)
    tree, parents, _ = receipts.commit_headers(raw.encode() + b"\n")
    fields: dict[str, object] = {
        "object_format": "sha1",
        "commit": oid,
        "tree": tree,
        "parents": parents,
        "policy": POLICY,
        "issuer": receipts.key_fingerprint(str(repo.git("config", "healthos.snapshotSigningKey"))),
        "builder": receipts.builder_release(),
        "scanner": "8.30.1",
        "audits": all_pass(),
    }
    fields.update(changes)
    return receipts.Receipt(**fields)  # type: ignore[arg-type]


def envelope_for(key: Path, payload: bytes) -> bytes:
    return receipts.encode_envelope(payload, receipts.sign(str(key), payload))


def store_path(repo: GitRepo, oid: str) -> Path:
    common = Path(repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    return common.joinpath(*receipts.STORE, "sha1", f"{oid}.json")


def write_record(repo: GitRepo, oid: str, envelope: bytes) -> Path:
    path = store_path(repo, oid)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    for directory in (path.parent, path.parent.parent, path.parent.parent.parent):
        directory.chmod(0o700)
    path.write_bytes(envelope)
    return path


def record_snapshot(repo: GitRepo, tip: str) -> list[str]:
    """Fixture-builder evidence for every commit reachable from `tip`, signed with its key.

    For hook tests about other checks (ranges, tags, addresses): the receipts come from the
    module's own serializer and signer with the clone's disposable key. Tests of the builder's
    own issuance run scripts/github_snapshot.sh instead.
    """
    key = Path(repo.git("config", "healthos.snapshotSigningKey"))
    commits = repo.git("rev-list", tip).split()
    for oid in commits:
        payload = receipts.encode_payload(payload_for(repo, oid))
        write_record(repo, oid, envelope_for(key, payload))
    return commits


def stand_in_for(repo: GitRepo) -> Path:
    """The repository's own stand-in if the fixture wrote one, else one beside its home."""
    own = repo.path / "scripts/github_snapshot_receipt.py"
    if own.is_file():
        return own
    path = Path(repo.env["HOME"]) / "receipt-stand-in/github_snapshot_receipt.py"
    return path if path.is_file() else install_stand_in(path)


def run_tool(
    repo: GitRepo, *args: str, stdin: str | None = None, python: str = "python3"
) -> subprocess.CompletedProcess[str]:
    """The verifier as fixtures see it: the stand-in over the real module."""
    return subprocess.run(
        [python, "-I", str(stand_in_for(repo)), *args],
        cwd=repo.path,
        env=repo.env,
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


DETAILS_NAMED = re.compile(r"\[details: (healthos-(?:receipt|pre-push)-diagnostics/[^\]/]+)\]")


def named_details(repo: GitRepo, line: str) -> str:
    """The owner-only diagnostic file that this refusal line names (this invocation's own)."""
    match = DETAILS_NAMED.search(line)
    assert match, f"no details named: {line!r}"
    common = Path(repo.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
    path = common / match[1]
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.stat().st_mode & 0o777 == 0o600, path
    return path.read_text(encoding="utf-8", errors="replace")


def receipt_refusal(
    repo: GitRepo, result: subprocess.CompletedProcess[str], *, via: str = "tool", status: int = 1
) -> dict[str, str]:
    """{commit: reason code} of this invocation's receipt refusal, from the files it names.

    `via="hook"`: the pre-push hook refused with `receipts-invalid`; the receipt tool's own lines
    are in the hook's diagnostic file. Commit IDs never appear on either stream.
    """
    from support.refusals import GIT_PUSH_LINES, refusal_codes, refused

    assert result.returncode == status, (result.returncode, result.stderr)
    if via == "hook":
        assert refused(result, "pre-push", "receipts-invalid", allow=GIT_PUSH_LINES)
        hook_line = next(line for line in result.stderr.splitlines() if "refused:" in line)
        capture = named_details(repo, hook_line)
        tool = "\n".join(
            line for line in capture.splitlines() if line.startswith("github_snapshot_receipt:")
        )
    else:
        assert result.stdout == ""
        tool = result.stderr
    codes = refusal_codes("github_snapshot_receipt", tool)
    assert codes and codes[-1] == "receipts-invalid", codes
    found: dict[str, str] = {}
    for line in named_details(repo, tool.splitlines()[-1]).splitlines():
        match = re.fullmatch(r"commit \d+: ([0-9a-f]{40,64}): ([a-z-]+): .*", line)
        assert match, line
        found[match[1]] = match[2]
    assert sorted(found.values()) == sorted(codes[:-1])
    shown = result.stdout + result.stderr
    assert not [oid for oid in found if oid in shown]
    return found


def refused_without_receipt(
    repo: GitRepo,
    result: subprocess.CompletedProcess[str],
    oid: str,
    reason: str = "receipt-missing",
    *,
    via: str = "tool",
    status: int = 1,
) -> bool:
    """Exactly `oid` was refused, for exactly `reason`, by this invocation, with `status`."""
    assert receipt_refusal(repo, result, via=via, status=status) == {oid: reason}
    return True
