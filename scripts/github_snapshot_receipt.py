"""Signed snapshot audit receipts: format, strict verifier and atomic local store.

A receipt says that the protected snapshot builder (scripts/github_snapshot.sh, run in its own
account with its own key) created one exact publication commit after its audits completed: a
snapshot whose parent, if any, is the previously published snapshot, never a commit of the
private history (only the first snapshot of a new public history has none). It is kept outside
the Git tree, in the common Git directory:

    <git-common-dir>/healthos-snapshot-audit/v1/<object-format>/<commit>.json

The publishing clone may only verify and store authentic receipts:

    python3 -I scripts/github_snapshot_receipt.py verify <commit>...
    python3 -I scripts/github_snapshot_receipt.py import <envelope file>...
    python3 -I scripts/github_snapshot_receipt.py import --base <published> --tip <commit> <file>...
    python3 -I scripts/github_snapshot_receipt.py check-push   # used by scripts/hooks/pre-push

`import --tip` checks a transfer as a whole before storing anything: the tip descends from the
base (or, without --base, every commit reachable from it counts), and every commit between them
has a valid receipt, supplied or already stored; a record for any other commit refuses it. It
moves no ref.

`issue` is the builder's own step: it creates the final commit itself with `git commit-tree`,
reads the stored object back and signs only that object. It takes no commit ID, so it cannot
certify an existing commit; without the builder's private key it signs nothing.

Trust comes only from the enrolled verification policy named by the repository-local
`healthos.snapshotTrustDir`: `allowed_signers` (Ed25519 keys for principal snapshot-builder,
namespace healthos-snapshot-audit-v1), `policies` (accepted policy revisions) and `builders`
(accepted builder release digests). The directory, its files and every directory above it must be
owned by another account than the one verifying and writable by no one else (docs/DEVELOPMENT.md);
no environment variable changes that rule. Signatures are checked only by /usr/bin/ssh-keygen,
which must belong to root. Git runs without replacement objects, command-line configuration or a
commit-graph, so every object is read as it is stored and sent. Every Git call and signature check
has a deadline; a stalled one refuses. Runs on Python 3.9 or later
(the hook starts it with /usr/bin/python3). Exit 0: verified or stored. Exit 1: a receipt is
missing or invalid. Exit 2: missing configuration or tool, or a failed issuance.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import NoReturn

SCHEMA = "healthos.snapshot-audit"
ENVELOPE = "healthos.snapshot-audit-envelope"
VERSION = "1"
PROJECT = "healthos"
NAMESPACE = "healthos-snapshot-audit-v1"
PRINCIPAL = "snapshot-builder"
STORE = ("healthos-snapshot-audit", "v1")
MAX_ENVELOPE = 16 * 1024
MAX_TRUST_FILE = 64 * 1024
# The fixed v1 roster, in signed order, with the outcomes each audit may report.
AUDITS: tuple[tuple[str, frozenset[str]], ...] = (
    ("excluded-paths", frozenset({"pass"})),
    ("migration-heads", frozenset({"no-multiple-heads", "no-migrations-directory"})),
    ("message-and-source-trace", frozenset({"pass"})),
    ("forbidden-paths-and-content", frozenset({"pass"})),
    ("data-and-allowances", frozenset({"pass"})),
    ("locations-and-allowances", frozenset({"pass"})),
    ("gitleaks-dir", frozenset({"pass"})),
    ("excluded-references", frozenset({"pass", "waived-by-builder-option"})),
)
# Files of the builder installation whose bytes make up the release recorded in each receipt,
# relative to its root: the scripts that audit and sign, and the scanner policy they pin.
BUILDER_FILES = (
    "scripts/github_snapshot.sh",
    "scripts/github_snapshot_checks.py",
    "scripts/github_location_checks.py",
    "scripts/github_snapshot_receipt.py",
    ".gitleaks.toml",
    ".gitleaksignore",
)
PAYLOAD_KEYS = frozenset(
    "audits builder commit issuer object-format parents policy project scanner schema tree "
    "version".split()
)
ENVELOPE_KEYS = frozenset({"format", "payload", "signature"})
OID_LENGTH = {"sha1": 40, "sha256": 64}
OBJECT_HASH = {40: "sha1", 64: "sha256"}
POLICY = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
BUILDER = re.compile(r"sha256:[0-9a-f]{64}")
SCANNER = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}")
SIGNATURE = re.compile(
    r"-----BEGIN SSH SIGNATURE-----\n(?:[A-Za-z0-9+/=]{1,76}\n){1,64}-----END SSH SIGNATURE-----\n"
)
SIGNER_LINE = re.compile(
    rf'{PRINCIPAL} namespaces="{NAMESPACE}" ssh-ed25519 ([A-Za-z0-9+/]{{68}})(?: [ -~]*)?'
)
# The only signature verifier: a fixed, root-owned program, never one found on PATH.
SSH_KEYGEN = "/usr/bin/ssh-keygen"
# Replacement objects, grafts and lazy fetches never shape what is built, walked or read; nor does
# configuration given on a command line or in the environment, nor a commit-graph file, whose
# parent lists Git would otherwise trust without reading the commits.
GIT_ENV = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1"}
GIT_ENV_DROPPED = ("GIT_REPLACE_REF_BASE", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")
GIT_OPTIONS = ("-c", "core.commitGraph=false", "-c", "core.useReplaceRefs=false")
# A stalled Git read or signature check refuses instead of hanging; the child is killed.
GIT_SECONDS = 120
SIGNATURE_SECONDS = 30


class Refusal(Exception):
    """A receipt, a trust policy or a request that must not be accepted.

    `code` is a key of REFUSALS, the only text this tool prints about it; `detail` (which may name
    paths, IDs or values) goes to the owner-only diagnostic file only.
    """

    def __init__(self, code: str, detail: str = "", number: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.number = number


class IssueError(Refusal):
    """Issuance stopped before it stored a receipt (the refusal line says what was read back)."""


class Interrupted(BaseException):
    """SIGTERM or SIGHUP, raised where the tool is, like KeyboardInterrupt for SIGINT."""


def interrupted(number: int, _frame: FrameType | None) -> None:
    raise Interrupted(number)


def quiet_signals() -> None:
    """While a refusal is decided and printed, further signals are ignored."""
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)


# Every refusal this tool prints, fixed text only; {n} is a position or a count. One line each,
# `github_snapshot_receipt: refused: <code>: <text>`, printed by `emit` alone.
# tests/test_snapshot_refusals.py drives every entry.
REFUSALS = {
    # One per commit of a push or a verify; {n} is the commit's position (tips first).
    "receipt-missing": "commit {n} has no receipt record",
    "receipt-unreadable": "the receipt record of commit {n} cannot be read as a regular file",
    "receipt-malformed": "the receipt record of commit {n} is not a valid v1 receipt",
    "signature-invalid": "the receipt of commit {n} is not signed by an enrolled snapshot builder "
    "key",
    "signature-timeout": "the signature check of commit {n} did not finish within its deadline",
    "verifier-unsafe": "/usr/bin/ssh-keygen and the folders above it must belong to root and be "
    "writable by no one else",
    "issuer-mismatch": "the issuer of the receipt of commit {n} does not name its signing key",
    "policy-not-enrolled": "the policy revision of the receipt of commit {n} is not enrolled",
    "builder-not-enrolled": "the builder release of the receipt of commit {n} is not enrolled",
    "object-format-differs": "the receipt of commit {n} is for another object format",
    "receipt-other-commit": "the receipt record of commit {n} is for another commit",
    "tree-differs": "the tree of commit {n} differs from the audited tree",
    "parents-differ": "the parents of commit {n} differ from the audited parents",
    # The whole request.
    "receipts-invalid": "{n} commit(s) without a valid snapshot receipt",
    "commits-unreadable": "a commit object of this request cannot be read or does not match its ID",
    "pushed-unreadable": "pushed object {n} cannot be read as a commit",
    "enumerate-failed": "cannot enumerate the commits this push sends",
    "request-invalid": "invalid request; see the usage at the top of the script",
    "shallow-or-grafted": "a shallow or grafted repository cannot prove snapshot history",
    "unsupported-object-format": "the repository's object format is not sha1 or sha256",
    "git-failed": "a Git command failed",
    "git-timeout": "a Git command did not finish within its deadline",
    "trust-not-enrolled": "no snapshot receipt trust is enrolled in this clone "
    "(healthos.snapshotTrustDir); see docs/DEVELOPMENT.md",
    "trust-setting-unreadable": "cannot read healthos.snapshotTrustDir",
    "trust-path-relative": "healthos.snapshotTrustDir must be an absolute path",
    "trust-unprotected": "a trust path belongs to the publishing account or is writable by it or "
    "by others",
    "trust-unreadable": "a trust path or file cannot be read as a protected directory or regular "
    "file",
    "trust-invalid": "the trust directory needs enrolled Ed25519 snapshot-builder keys, policy "
    "revisions and builder digests, one per line",
    "store-unusable": "the receipt store must be an owner-only directory of this account",
    "record-conflict": "a different record for this commit is already stored",
    "record-unconfirmed": "a record for this commit is already stored and could not be read to "
    "compare it",
    "record-invalid": "record {n} is not a valid receipt for a commit of this clone",
    "record-duplicate": "record {n} differs from an earlier record for the same commit",
    "transfer-ids-invalid": "--tip and --base take full commit IDs",
    "transfer-not-descendant": "the tip does not descend from the base",
    "transfer-empty": "the tip adds no commit to the base",
    "transfer-extra-record": "record {n} names a commit that is not between the base and the tip",
    "transfer-incomplete": "{n} commit(s) between the base and the tip lack a receipt",
    "io-error": "a file operation failed",
    "issue-audit-record": "the audit record is incomplete or not bound to the final tree",
    "issue-setting-missing": "set healthos.snapshotSigningKey and healthos.snapshotPolicy in the "
    "protected builder clone",
    "issue-policy-invalid": "healthos.snapshotPolicy is not a valid policy revision",
    "issue-message-differs": "the commit message is not the audited message",
    "issue-key-invalid": "healthos.snapshotSigningKey must name an Ed25519 key",
    "issue-scanner-version": "cannot read the scanner version",
    "issue-commit-failed": "git commit-tree failed",
    "issue-commit-differs": "the new commit does not hold the audited tree, parent and message",
    "issue-signing-failed": "signing the receipt failed",
    "interrupted": "the receipt tool was interrupted",
    "unexpected-failure": "the receipt tool stopped at an unexpected failure",
}
# What a refusal of `import` or `issue` may say about the store: only what `emit` reads back at
# that moment, compared with the store as it was when the command started (STORE_BEFORE).
STATES = {
    "store-unchanged": "the entries of the receipt store have the names, inodes, sizes and times "
    "they had when storing began (metadata only, not contents)",
    "store-changed": "the metadata of the receipt store entries (names, inodes, sizes or times) "
    "changed: run the same import again or check it",
    "store-unknown": "the receipt store could not be read",
}
# (store directory, its entries at the start) once a storing command began; None before.
STORE_BEFORE: tuple[Path, frozenset[tuple[str, int, int, int]] | None] | None = None
# Cleanup failures while a refusal was in flight: diagnostic file only, never the reason.
CLEANUP: list[str] = []
PROGRAM = "github_snapshot_receipt"


def git_environment() -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if name not in GIT_ENV_DROPPED
        and not name.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    environment.update(GIT_ENV)
    return environment


def git(*args: str, data: bytes | None = None, check: bool = True) -> bytes:
    try:
        result = subprocess.run(
            ["git", *GIT_OPTIONS, *args],
            input=data,
            capture_output=True,
            check=False,
            env=git_environment(),
            timeout=GIT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise Refusal(
            "git-timeout", f"git {args[0]} did not finish within {GIT_SECONDS} seconds"
        ) from exc
    if check and result.returncode != 0:
        raise Refusal("git-failed", f"git {args[0]} failed")
    return result.stdout


def canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise Refusal("receipt-malformed", "duplicate field")
        result[key] = value
    return result


def _reject_number(text: str) -> object:
    raise Refusal("receipt-malformed", f"unexpected number {text[:16]}")


def strict_json(data: bytes) -> dict[str, object]:
    """Decode canonical JSON only: no duplicate keys, numbers, defaults or other spellings."""
    try:
        value = json.loads(
            data.decode("ascii"),
            object_pairs_hook=_pairs,
            parse_int=_reject_number,
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
    except (UnicodeDecodeError, ValueError) as exc:
        raise Refusal("receipt-malformed", "not canonical JSON") from exc
    if not isinstance(value, dict) or canonical(value) != data:
        raise Refusal("receipt-malformed", "not canonical JSON")
    return value


def _string(value: object, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or (pattern is not None and not pattern.fullmatch(value)):
        raise Refusal("receipt-malformed", "malformed field")
    return value


@dataclass(frozen=True)
class Receipt:
    """The signed fields of one receipt, after strict decoding."""

    object_format: str
    commit: str
    tree: str
    parents: tuple[str, ...]
    policy: str
    issuer: str
    builder: str
    scanner: str
    audits: tuple[tuple[str, str], ...]


def decode_payload(data: bytes) -> Receipt:
    value = strict_json(data)
    if set(value) != PAYLOAD_KEYS:
        raise Refusal("receipt-malformed", "unexpected or missing field")
    if (value["schema"], value["version"], value["project"]) != (SCHEMA, VERSION, PROJECT):
        raise Refusal("receipt-malformed", "unknown schema, version or project")
    object_format = _string(value["object-format"])
    if object_format not in OID_LENGTH:
        raise Refusal("receipt-malformed", "unknown object format")
    oid = re.compile(f"[0-9a-f]{{{OID_LENGTH[object_format]}}}")
    parents = value["parents"]
    if not isinstance(parents, list) or len(parents) > 1:
        raise Refusal("receipt-malformed", "a snapshot has one parent, or none as an initial root")
    audits = value["audits"]
    if not isinstance(audits, list) or len(audits) != len(AUDITS):
        raise Refusal("receipt-malformed", "incomplete audit roster")
    pairs = []
    for index, (name, allowed) in enumerate(AUDITS):
        entry = audits[index]
        if not (isinstance(entry, list) and len(entry) == 2 and entry[0] == name):
            raise Refusal("receipt-malformed", f"audit roster differs at {name}")
        if entry[1] not in allowed:
            raise Refusal("receipt-malformed", f"audit {name} has no accepted outcome")
        pairs.append((name, entry[1]))
    return Receipt(
        object_format=object_format,
        commit=_string(value["commit"], oid),
        tree=_string(value["tree"], oid),
        parents=tuple(_string(parent, oid) for parent in parents),
        policy=_string(value["policy"], POLICY),
        issuer=_string(value["issuer"], FINGERPRINT),
        builder=_string(value["builder"], BUILDER),
        scanner=_string(value["scanner"], SCANNER),
        audits=tuple(pairs),
    )


def encode_payload(receipt: Receipt) -> bytes:
    return canonical(
        {
            "audits": [list(pair) for pair in receipt.audits],
            "builder": receipt.builder,
            "commit": receipt.commit,
            "issuer": receipt.issuer,
            "object-format": receipt.object_format,
            "parents": list(receipt.parents),
            "policy": receipt.policy,
            "project": PROJECT,
            "scanner": receipt.scanner,
            "schema": SCHEMA,
            "tree": receipt.tree,
            "version": VERSION,
        }
    )


def encode_envelope(payload: bytes, signature: str) -> bytes:
    envelope = {
        "format": ENVELOPE,
        "payload": base64.b64encode(payload).decode("ascii"),
        "signature": signature,
    }
    return canonical(envelope) + b"\n"


def decode_envelope(data: bytes) -> tuple[bytes, str]:
    """The signed payload bytes and the signature; nothing in the payload is trusted yet."""
    if len(data) > MAX_ENVELOPE or not data.endswith(b"\n"):
        raise Refusal("receipt-malformed", "truncated or oversized envelope")
    value = strict_json(data[:-1])
    if set(value) != ENVELOPE_KEYS or value["format"] != ENVELOPE:
        raise Refusal("receipt-malformed", "unexpected envelope")
    signature = _string(value["signature"], SIGNATURE)
    encoded = _string(value["payload"])
    try:
        payload = base64.b64decode(encoded, validate=True)
    except binascii.Error as exc:
        raise Refusal("receipt-malformed", "malformed payload encoding") from exc
    if base64.b64encode(payload).decode("ascii") != encoded:
        raise Refusal("receipt-malformed", "malformed payload encoding")
    return payload, signature


# --- trust --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Trust:
    """The enrolled verification policy, read from the protected trust directory."""

    signers: Path
    fingerprints: frozenset[str]
    policies: frozenset[str]
    builders: frozenset[str]


def _ownership_problem(
    path: Path, info: os.stat_result, uid: int, check_access: bool, sticky_allowed: bool
) -> str | None:
    """Why `path` is not protected from account `uid`, or None when it is."""
    sticky = sticky_allowed and stat.S_ISDIR(info.st_mode) and bool(info.st_mode & stat.S_ISVTX)
    if info.st_uid == uid:
        return f"trust path {path} belongs to the publishing account"
    if info.st_mode & 0o022 and not sticky:
        return f"trust path {path} is writable by group or others"
    # Access also reflects ACLs.
    if check_access and not sticky and os.access(path, os.W_OK):
        return f"trust path {path} is writable by the publishing account"
    return None


def _trust_owner_problem(path: Path, info: os.stat_result, sticky_allowed: bool) -> str | None:
    """The production rule, always against the account running this check; no override exists.

    A sticky, world-writable folder is accepted only above the trust directory: nobody else can
    rename an entry there that the publishing account does not own.
    """
    return _ownership_problem(path, info, os.geteuid(), True, sticky_allowed)


def _protected(path: Path, info: os.stat_result, sticky_allowed: bool = False) -> None:
    problem = _trust_owner_problem(path, info, sticky_allowed)
    if problem is not None:
        raise Refusal("trust-unprotected", problem)


def _read_protected(path: Path) -> bytes:
    try:
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode):
            raise Refusal("trust-unreadable", f"trust file {path} is not a regular file")
    except OSError as exc:
        raise Refusal("trust-unreadable", f"cannot read trust file {path}") from exc
    _protected(path, before)
    try:
        after, data = read_regular(path, MAX_TRUST_FILE)
    except Refusal as exc:
        raise Refusal("trust-unreadable", f"cannot read trust file {path}: {exc}") from exc
    if (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino):
        raise Refusal("trust-unreadable", f"trust file {path} changed while it was read")
    if len(data) > MAX_TRUST_FILE:
        raise Refusal("trust-unreadable", f"trust file {path} is too large")
    return data


def _lines(data: bytes, path: Path) -> list[str]:
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError as exc:
        raise Refusal("trust-unreadable", f"trust file {path} is not ASCII") from exc
    return [line for line in text.splitlines() if line.strip() and not line.startswith("#")]


def key_blob_fingerprint(blob: bytes) -> str:
    digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest}"


def load_trust(directory: str) -> Trust:
    """Read the enrolled policy after proving the publishing account cannot change it."""
    if not directory.startswith("/"):
        raise Refusal("trust-path-relative", "healthos.snapshotTrustDir must be an absolute path")
    resolved = Path(os.path.realpath(directory))
    for component in (resolved, *resolved.parents):
        try:
            info = os.lstat(component)
        except OSError as exc:
            raise Refusal("trust-unreadable", f"cannot inspect trust path {component}") from exc
        if not stat.S_ISDIR(info.st_mode):
            raise Refusal("trust-unreadable", f"trust path {component} is not a directory")
        _protected(component, info, sticky_allowed=component != resolved)
    signers = resolved / "allowed_signers"
    fingerprints = set()
    for line in _lines(_read_protected(signers), resolved):
        match = SIGNER_LINE.fullmatch(line)
        if match is None:
            raise Refusal(
                "trust-invalid",
                "allowed_signers holds a line other than an Ed25519 snapshot-builder key",
            )
        fingerprints.add(key_blob_fingerprint(base64.b64decode(match[1])))
    policies = _lines(_read_protected(resolved / "policies"), resolved)
    builders = _lines(_read_protected(resolved / "builders"), resolved)
    if not fingerprints or not policies or not builders:
        raise Refusal(
            "trust-invalid",
            "the trust directory needs enrolled keys, policy revisions and builders",
        )
    if not all(POLICY.fullmatch(item) for item in policies):
        raise Refusal("trust-invalid", "policies holds a line that is not a policy revision")
    if not all(BUILDER.fullmatch(item) for item in builders):
        raise Refusal("trust-invalid", "builders holds a line that is not a builder release digest")
    return Trust(signers, frozenset(fingerprints), frozenset(policies), frozenset(builders))


def configured_trust() -> Trust:
    try:
        result = subprocess.run(
            ["git", "config", "--local", "--no-includes", "--get", "healthos.snapshotTrustDir"],
            capture_output=True,
            text=True,
            check=False,
            env=git_environment(),
            timeout=GIT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise Refusal(
            "git-timeout", f"git config did not finish within {GIT_SECONDS} seconds"
        ) from exc
    if result.returncode == 1:
        raise Refusal("trust-not-enrolled")
    if result.returncode != 0 or result.stdout.count("\n") != 1:
        raise Refusal("trust-setting-unreadable", "cannot read healthos.snapshotTrustDir")
    return load_trust(result.stdout.rstrip("\n"))


def ssh_keygen() -> str:
    """The fixed verifier program, after checking that only root can have changed it."""
    for path in (SSH_KEYGEN, "/usr/bin", "/usr", "/"):
        try:
            info = os.lstat(path)
        except OSError as exc:
            raise Refusal(
                "verifier-unsafe", f"{SSH_KEYGEN} is required for snapshot receipts"
            ) from exc
        kind = stat.S_ISREG if path == SSH_KEYGEN else stat.S_ISDIR
        if not kind(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise Refusal(
                "verifier-unsafe", f"{path} must belong to root and be writable by no one else"
            )
    return SSH_KEYGEN


def _string_field(data: bytes, position: int) -> tuple[bytes, int]:
    if position + 4 > len(data):
        raise Refusal("signature-invalid", "malformed signature")
    size = int.from_bytes(data[position : position + 4], "big")
    end = position + 4 + size
    if end > len(data):
        raise Refusal("signature-invalid", "malformed signature")
    return data[position + 4 : end], end


def signature_key(signature: str) -> str:
    """The fingerprint of the public key an SSHSIG signature names (checked by ssh-keygen next)."""
    body = "".join(signature.strip().splitlines()[1:-1])
    try:
        blob = base64.b64decode(body, validate=True)
    except binascii.Error as exc:
        raise Refusal("signature-invalid", "malformed signature") from exc
    if not blob.startswith(b"SSHSIG"):
        raise Refusal("signature-invalid", "malformed signature")
    key, _ = _string_field(blob, 10)
    kind, _ = _string_field(key, 0)
    if kind != b"ssh-ed25519":
        raise Refusal("signature-invalid", "the signature is not made with an Ed25519 key")
    return key_blob_fingerprint(key)


def verify_signature(trust: Trust, payload: bytes, signature: str) -> str:
    """The fingerprint of the enrolled key that signed exactly these payload bytes.

    The verdict needs both ssh-keygen's exit status 0 and its exact "Good" line for this
    namespace, principal and key: an exit status alone never approves. The protected
    allowed_signers file is passed as it is, so no copy exists that the publishing account could
    change.
    """
    signer = signature_key(signature)
    if signer not in trust.fingerprints:
        raise Refusal("signature-invalid", "not signed by an enrolled snapshot builder key")
    program = ssh_keygen()
    with tempfile.TemporaryDirectory(prefix="healthos-receipt-") as directory:
        detached = Path(directory, "payload.sig")
        detached.write_text(signature, encoding="ascii")
        try:
            result = subprocess.run(
                [program, "-Y", "verify", "-f", str(trust.signers), "-I", PRINCIPAL]
                + ["-n", NAMESPACE, "-s", str(detached)],
                input=payload,
                capture_output=True,
                check=False,
                timeout=SIGNATURE_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            raise Refusal("signature-timeout") from exc
    good = f'Good "{NAMESPACE}" signature for {PRINCIPAL} with ED25519 key {signer}'
    if result.returncode != 0 or good not in result.stdout.decode("ascii", "replace").splitlines():
        raise Refusal("signature-invalid", "not signed by an enrolled snapshot builder key")
    return signer


# --- repository ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Repository:
    common_dir: Path
    object_format: str

    @property
    def store(self) -> Path:
        return self.common_dir.joinpath(*STORE, self.object_format)

    def record(self, oid: str) -> Path:
        return self.store / f"{oid}.json"


def repository() -> Repository:
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
    object_format = git("rev-parse", "--show-object-format=storage").decode().strip()
    if object_format not in OID_LENGTH:
        raise Refusal("unsupported-object-format", f"unsupported object format {object_format}")
    return Repository(Path(common), object_format)


def complete_graph() -> None:
    """Refuse grafted or shallow views: a walk there may not be the history that is sent."""
    shallow = git("rev-parse", "--is-shallow-repository").decode().strip()
    grafts = git("rev-parse", "--path-format=absolute", "--git-path", "info/grafts").decode()
    if shallow != "false" or os.path.lexists(grafts.strip()):
        raise Refusal(
            "shallow-or-grafted", "a shallow or grafted repository cannot prove snapshot history"
        )


def commit_headers(raw: bytes) -> tuple[str, tuple[str, ...], bytes]:
    """Tree, ordered parents and message of a raw commit object."""
    headers, separator, message = raw.partition(b"\n\n")
    lines = headers.split(b"\n")
    if not separator or not lines[0].startswith(b"tree "):
        raise Refusal("commits-unreadable", "unreadable commit object")
    tree = lines[0][5:].decode("ascii", "replace")
    parents = []
    for line in lines[1:]:
        if not line.startswith(b"parent "):
            break
        parents.append(line[7:].decode("ascii", "replace"))
    return tree, tuple(parents), message


def read_commits(oids: Sequence[str]) -> dict[str, bytes]:
    """Raw commit objects for every OID; a missing or non-commit object refuses."""
    output = git("cat-file", "--batch", data="".join(f"{oid}\n" for oid in oids).encode())
    commits: dict[str, bytes] = {}
    position = 0
    for oid in oids:
        end = output.find(b"\n", position)
        header = output[position:end].split() if end >= 0 else []
        if len(header) != 3 or header[0].decode() != oid or header[1] != b"commit":
            raise Refusal("commits-unreadable", "cannot read a commit object")
        if not header[2].isdigit():
            raise Refusal("commits-unreadable", "cannot read a commit object")
        size = int(header[2])
        raw = output[end + 1 : end + 1 + size]
        stored = hashlib.new(OBJECT_HASH[len(oid)], b"commit %d\0" % size + raw).hexdigest()
        if stored != oid:
            raise Refusal("commits-unreadable", "a commit object does not match its ID")
        commits[oid] = raw
        position = end + 1 + size + 1
    return commits


def read_regular(path: Path, limit: int) -> tuple[os.stat_result, bytes]:
    """At most `limit` + 1 bytes of a regular file, never following a link or waiting on a FIFO."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        raise Refusal("receipt-missing", "missing") from exc
    except OSError as exc:
        raise Refusal("receipt-unreadable", "unreadable record") from exc
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise Refusal("receipt-unreadable", "record is not a regular file")
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        try:
            return info, stream.read(limit + 1)
        except OSError as exc:
            raise Refusal("receipt-unreadable", "unreadable record") from exc


def read_record(path: Path) -> bytes:
    return read_regular(path, MAX_ENVELOPE)[1]


def check_receipt(
    trust: Trust, repo: Repository, envelope: bytes, raw_commit: bytes | None, oid: str | None
) -> Receipt:
    """Signature first, then the strict schema, then every field against the commit object."""
    payload, signature = decode_envelope(envelope)
    signer = verify_signature(trust, payload, signature)
    receipt = decode_payload(payload)
    if receipt.issuer != signer:
        raise Refusal("issuer-mismatch", "issuer field does not name the signing key")
    if receipt.policy not in trust.policies:
        raise Refusal("policy-not-enrolled", f"policy {receipt.policy} is not enrolled")
    if receipt.builder not in trust.builders:
        raise Refusal("builder-not-enrolled", f"builder release {receipt.builder} is not enrolled")
    if receipt.object_format != repo.object_format:
        raise Refusal("object-format-differs", "object format differs")
    if oid is not None and receipt.commit != oid:
        raise Refusal("receipt-other-commit", "receipt is for another commit")
    if raw_commit is None:
        raw_commit = read_commits([receipt.commit])[receipt.commit]
    tree, parents, _ = commit_headers(raw_commit)
    if tree != receipt.tree:
        raise Refusal("tree-differs", "commit tree differs from the audited tree")
    if parents != receipt.parents:
        raise Refusal("parents-differ", "commit parents differ from the audited parents")
    return receipt


def verify_commits(
    trust: Trust, repo: Repository, oids: Sequence[str]
) -> list[tuple[str, Refusal]]:
    """(OID, refusal) for every commit without a valid receipt."""
    commits = read_commits(oids)
    failures = []
    for oid in oids:
        try:
            check_receipt(trust, repo, read_record(repo.record(oid)), commits[oid], oid)
        except Refusal as exc:
            failures.append((oid, exc))
    return failures


# --- store --------------------------------------------------------------------------------------


def private_directory(repo: Repository) -> Path:
    """The ledger directory, created owner-only; any other owner, mode or type refuses."""
    path = repo.common_dir
    for name in (*STORE, repo.object_format):
        path = path / name
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(path)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise Refusal(
                "store-unusable",
                f"receipt store {path} must be an owner-only directory of this account",
            )
    return path


def install(repo: Repository, oid: str, envelope: bytes) -> str:
    """Install atomically without replacement: 'stored', or 'present' for identical bytes."""
    directory = private_directory(repo)
    final = repo.record(oid)
    descriptor, temporary = tempfile.mkstemp(prefix=".incoming-", dir=directory)
    primary: BaseException | None = None
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(envelope)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, final)
            outcome = "stored"
        except FileExistsError:
            outcome = "present"
    except BaseException as exc:
        primary = exc
        raise
    finally:
        try:
            os.unlink(temporary)
        except OSError as exc:
            if primary is None:
                raise
            # The failure in flight stays the reason; the leftover is noted for the owner.
            CLEANUP.append(f"cleanup: a temporary record file was not removed: {exc}")
    if outcome == "present":
        try:
            existing = read_record(final)
        except Refusal as exc:  # it may be identical: this is not proof that it differs
            raise Refusal("record-unconfirmed", f"stored record unreadable: {exc.detail}") from exc
        if existing != envelope:
            raise Refusal("record-conflict", "a different record for this commit is already stored")
    directory_descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(directory_descriptor)
    finally:
        os.close(directory_descriptor)
    return outcome


# --- issuance (protected builder only) ----------------------------------------------------------


@dataclass(frozen=True)
class Audited:
    """What the builder's audits recorded about one candidate tree."""

    tree: str
    outcomes: tuple[tuple[str, str], ...]
    scanner_path: str
    message_digest: str


def read_outcomes(path: Path, tree: str) -> Audited:
    outcomes: dict[str, str] = {}
    scanner = digest = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        kind, _, rest = line.partition(" ")
        if kind == "audit":
            fields = rest.split(" ")
            if len(fields) != 3 or fields[2] != tree or fields[0] in outcomes:
                raise IssueError(
                    "issue-audit-record", "an audit result is not bound once to the final tree"
                )
            name, outcome, _ = fields
            outcomes[name] = outcome
        elif kind in ("scanner", "message"):
            bound, _, value = rest.partition(" ")
            if bound != tree:
                raise IssueError(
                    "issue-audit-record", f"{kind} record is not bound to the final tree"
                )
            if kind == "scanner":
                scanner = value
            else:
                digest = value
        else:
            raise IssueError("issue-audit-record", "unknown audit record line")
    roster = []
    for name, allowed in AUDITS:
        if outcomes.get(name) not in allowed:
            raise IssueError(
                "issue-audit-record", f"audit {name} did not complete with an accepted outcome"
            )
        roster.append((name, outcomes[name]))
    if len(outcomes) != len(AUDITS) or not scanner or not digest:
        raise IssueError("issue-audit-record", "the audit record is incomplete")
    return Audited(tree, tuple(roster), scanner, digest)


def builder_release(root: Path | None = None) -> str:
    """Digest of the builder installation that actually runs, read from its own files.

    An absent scanner policy file is recorded as absent (the checker then uses Gitleaks's
    defaults and an empty ignore list). `root` is for tests that enroll a fixture installation.
    """
    root = root or Path(__file__).resolve().parents[1]
    manifest = hashlib.sha256()
    for name in BUILDER_FILES:
        path = root / name
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "absent"
        manifest.update(f"{name}\0{digest}\n".encode())
    return f"sha256:{manifest.hexdigest()}"


def local_setting(key: str) -> str:
    result = subprocess.run(
        ["git", "config", "--local", "--no-includes", "--get", key],
        capture_output=True,
        text=True,
        check=False,
    )
    value = result.stdout.rstrip("\n")
    if result.returncode != 0 or not value or "\n" in value:
        raise IssueError(
            "issue-setting-missing",
            f"set {key} in the protected builder clone (docs/DEVELOPMENT.md)",
        )
    return value


def key_fingerprint(key: str) -> str:
    result = subprocess.run(
        [ssh_keygen(), "-l", "-E", "sha256", "-f", key], capture_output=True, text=True, check=False
    )
    fields = result.stdout.split()
    if result.returncode != 0 or not fields or fields[-1] != "(ED25519)":
        raise IssueError(
            "issue-key-invalid", "healthos.snapshotSigningKey must name an Ed25519 key"
        )
    if not FINGERPRINT.fullmatch(fields[1]):
        raise IssueError("issue-key-invalid", "cannot read the signing key fingerprint")
    return fields[1]


def scanner_version(path: str) -> str:
    result = subprocess.run([path, "version"], capture_output=True, text=True, check=False)
    lines = result.stdout.strip().splitlines()
    version = lines[0].strip().removeprefix("v") if lines else ""
    if result.returncode != 0 or not SCANNER.fullmatch(version):
        raise IssueError("issue-scanner-version", "cannot read the scanner version")
    return version


def sign(key: str, payload: bytes) -> str:
    result = subprocess.run(
        [ssh_keygen(), "-Y", "sign", "-f", key, "-n", NAMESPACE],
        input=payload,
        capture_output=True,
        check=False,
    )
    signature = result.stdout.decode("ascii", "replace")
    if result.returncode != 0 or not SIGNATURE.fullmatch(signature):
        raise IssueError("issue-signing-failed", "signing the receipt failed")
    return signature


@dataclass(frozen=True)
class Request:
    tree: str
    parent: str | None
    message: bytes
    audited: Audited


def create_commit(request: Request) -> tuple[str, bytes]:
    """Invoke the final commit-tree and read back the object its returned ID names."""
    command = ["commit-tree", request.tree]
    if request.parent is not None:
        command += ["-p", request.parent]
    result = subprocess.run(
        [b"git", *(part.encode() for part in (*GIT_OPTIONS, *command)), b"-m", request.message],
        capture_output=True,
        check=False,
        env=git_environment(),
    )
    commit = result.stdout.decode("ascii", "replace").strip()
    if result.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise IssueError("issue-commit-failed", "git commit-tree failed")
    return commit, read_commits([commit])[commit]


def issue(request: Request) -> str:
    """Create, read back, sign and durably store one final snapshot commit; return its ID."""
    complete_graph()
    repo = repository()
    watch_store(repo)
    key = local_setting("healthos.snapshotSigningKey")
    policy = local_setting("healthos.snapshotPolicy")
    if not POLICY.fullmatch(policy):
        raise IssueError(
            "issue-policy-invalid", "healthos.snapshotPolicy is not a valid policy revision"
        )
    if hashlib.sha256(request.message).hexdigest() != request.audited.message_digest:
        raise IssueError("issue-message-differs", "the commit message is not the audited message")
    issuer = key_fingerprint(key)
    scanner = scanner_version(request.audited.scanner_path)
    commit, raw = create_commit(request)
    tree, parents, message = commit_headers(raw)
    stored = request.message if request.message.endswith(b"\n") else request.message + b"\n"
    expected_parents = () if request.parent is None else (request.parent,)
    if (tree, parents, message) != (request.tree, expected_parents, stored):
        raise IssueError(
            "issue-commit-differs",
            "the new commit does not hold the audited tree, parent and message",
        )
    receipt = Receipt(
        object_format=repo.object_format,
        commit=commit,
        tree=tree,
        parents=parents,
        policy=policy,
        issuer=issuer,
        builder=builder_release(),
        scanner=scanner,
        audits=request.audited.outcomes,
    )
    payload = encode_payload(receipt)
    install(repo, commit, encode_envelope(payload, sign(key, payload)))
    return commit


# --- command line -------------------------------------------------------------------------------


def resolve(revisions: Iterable[str]) -> list[str]:
    oids = []
    for revision in revisions:
        name = f"{revision}^{{commit}}"
        output = git("rev-parse", "--verify", "--quiet", "--end-of-options", name)
        oids.append(output.decode().strip())
    return oids


# Messages name commits and record files by position only. Which commit or file that is goes to
# an owner-only file in the common Git directory (best effort, like the builder's), never to
# stdout or stderr.
DIAGNOSTICS = "healthos-receipt-diagnostics"


def witness(lines: Sequence[str]) -> str:
    """Write `lines` to a new owner-only file (best effort); " [details: ...]" or "" if not."""
    if not lines:
        return ""
    try:
        directory = repository().common_dir / DIAGNOSTICS
    except Refusal:
        return ""
    name = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{os.getpid()}.log"
    try:
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            return ""
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(directory / name, flags, 0o600), "w", encoding="utf-8") as stream:
            stream.write("".join(f"{line}\n" for line in lines))
    except OSError:
        return ""
    return f" [details: {DIAGNOSTICS}/{name}]"


def store_entries(directory: Path) -> frozenset[tuple[str, int, int, int]] | None:
    """Each store entry as (name, inode, size, mtime); empty if absent, None if unreadable."""
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return frozenset()
    except OSError:
        return None
    entries = set()
    for name in names:
        try:
            info = os.lstat(directory / name)
        except OSError:
            return None
        entries.add((name, info.st_ino, info.st_size, info.st_mtime_ns))
    return frozenset(entries)


def watch_store(repo: Repository) -> None:
    """From here on a refusal says whether the store differs from now (read back, never assumed)."""
    global STORE_BEFORE
    STORE_BEFORE = (repo.store, store_entries(repo.store))


def store_state() -> str:
    if STORE_BEFORE is None:
        return ""
    directory, before = STORE_BEFORE
    try:
        now = store_entries(directory)
    except Exception:  # an observation that fails says so; it never guesses
        now = None
    if before is None or now is None:
        return "; " + STATES["store-unknown"]
    return "; " + STATES["store-unchanged" if now == before else "store-changed"]


def emit(refusals: Sequence[Refusal], details: Sequence[str]) -> None:
    """The only place this tool prints a refusal: one fixed line per code, details to the file."""
    quiet_signals()
    where = witness([*details, *CLEANUP])
    state = store_state()
    for index, refusal in enumerate(refusals, start=1):
        code = refusal.code
        text = REFUSALS.get(code)
        if text is None:
            code, text = "unexpected-failure", REFUSALS["unexpected-failure"]
        text = text.replace("{n}", str(refusal.number or 0))
        suffix = state + where if index == len(refusals) else ""
        print(f"{PROGRAM}: refused: {code}: {text}{suffix}", file=sys.stderr)


def per_commit(
    required: Sequence[str], failures: list[tuple[str, Refusal]]
) -> tuple[list[Refusal], list[str]]:
    """One refusal per commit without a valid receipt, by position, then their count."""
    position = {oid: index for index, oid in enumerate(required, start=1)}
    lines = [Refusal(exc.code, number=position[oid]) for oid, exc in failures]
    details = [f"commit {position[oid]}: {oid}: {exc.code}: {exc.detail}" for oid, exc in failures]
    return [*lines, Refusal("receipts-invalid", number=len(failures))], details


def peel(oid: str, position: int) -> str:
    """The commit a pushed object ID names, read without replacement objects."""
    try:
        name = f"{oid}^{{commit}}"
        return git("rev-parse", "--verify", "--quiet", "--end-of-options", name).decode().strip()
    except Refusal as exc:
        raise Refusal(
            "pushed-unreadable", f"cannot read pushed object {position} as a commit", position
        ) from exc


APPROVED = "healthos-pre-push-approved"


def check_push(lines: list[str], approval_fd: int | None = None, batch: str | None = None) -> int:
    """Receipts for N ∪ T, where N = reachable(T) - reachable(P), in one full-parent walk.

    `push <id>` lines carry the raw object IDs Git sends (branch tips, tag objects); this tool
    peels them itself, so no ID resolved with replacement objects is ever trusted. With an
    approval descriptor, success also writes the one approval line the hook's supervisor accepts
    for this batch digest; it is the only writer of that line.
    """
    if (approval_fd is None) != (batch is None) or (
        batch is not None and not re.fullmatch(r"[0-9a-f]{64}", batch)
    ):
        raise Refusal("request-invalid", "--approval-fd needs --batch with a SHA-256 digest")
    pushed: list[str] = []
    excluded: list[str] = []
    for line in lines:
        kind, _, oid = line.partition(" ")
        if kind not in ("push", "exclude") or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            raise Refusal("request-invalid", "invalid receipt check request")
        (pushed if kind == "push" else excluded).append(oid)
    trust = configured_trust()
    repo = repository()
    complete_graph()
    tips = [peel(oid, position) for position, oid in enumerate(pushed, start=1)]
    walk = "".join(f"{oid}\n" for oid in tips) + "".join(f"^{oid}\n" for oid in excluded)
    try:
        listed = git("rev-list", "--stdin", data=walk.encode()).decode().split()
    except Refusal as exc:
        raise Refusal("enumerate-failed", f"{exc.code}: {exc.detail}") from exc
    required = list(dict.fromkeys([*tips, *listed]))
    failures = verify_commits(trust, repo, required)
    if failures:
        raise Refusals(*per_commit(required, failures))
    if approval_fd is not None:
        os.write(approval_fd, f"{APPROVED} {batch}\n".encode("ascii"))
    return 0


class Refusals(Exception):
    """Several refusal lines at once (one per commit), with their details."""

    def __init__(self, lines: list[Refusal], details: list[str]) -> None:
        super().__init__(lines[-1].code)
        self.lines = lines
        self.details = details


def check_transfer(
    trust: Trust, repo: Repository, supplied: dict[str, bytes], tip: str, base: str | None
) -> None:
    """Refuse unless the supplied records complete base..tip.

    The required set is every commit reachable from the tip and not from the base (one
    full-parent walk); each needs a supplied or already stored valid receipt, and no supplied
    record may name a commit outside that set.
    """
    for oid in (tip, base):
        if oid is not None and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            raise Refusal("transfer-ids-invalid")
    complete_graph()
    read_commits([tip] if base is None else [tip, base])
    if base is not None and git("rev-list", "--stdin", data=f"{base}\n^{tip}\n".encode()).strip():
        raise Refusal("transfer-not-descendant", f"base {base}, tip {tip}")
    walk = f"{tip}\n" + ("" if base is None else f"^{base}\n")
    required = git("rev-list", "--stdin", data=walk.encode()).decode().split()
    if not required:
        raise Refusal("transfer-empty", f"base {base}, tip {tip}")
    outside = [index for index, oid in enumerate(supplied, start=1) if oid not in required]
    if outside:
        raise Refusal("transfer-extra-record", f"record {outside[0]}", outside[0])
    commits = read_commits(required)
    missing = []
    for oid in required:
        if oid in supplied:
            continue
        try:
            check_receipt(trust, repo, read_record(repo.record(oid)), commits[oid], oid)
        except Refusal:
            missing.append(oid)
    if missing:
        detail = "\n".join(f"no receipt: {oid}" for oid in missing)
        raise Refusal("transfer-incomplete", detail, len(missing))


def import_records(files: Sequence[str], tip: str | None = None, base: str | None = None) -> int:
    """Verify every envelope completely, then install them; nothing here confers trust.

    With a tip, the records must also complete the transfer from the base (check_transfer);
    otherwise nothing is stored. Records are named by their position on the command line.
    """
    trust = configured_trust()
    repo = repository()
    watch_store(repo)
    accepted: dict[str, bytes] = {}
    for index, name in enumerate(files, start=1):
        try:
            envelope = read_record(Path(name))
            receipt = check_receipt(trust, repo, envelope, None, None)
        except Refusal as exc:
            detail = f"record {index}: {exc.code}: {exc.detail}"
            raise Refusal("record-invalid", detail, index) from exc
        if accepted.setdefault(receipt.commit, envelope) != envelope:
            raise Refusal("record-duplicate", f"record {index}", index)
    if tip is not None:
        check_transfer(trust, repo, accepted, tip, base)
    # Each record is installed atomically, one after another; an interruption can leave some of
    # them stored. Running the same import again completes it: identical records are "present".
    for index, (oid, envelope) in enumerate(accepted.items(), start=1):
        print(f"{install(repo, oid, envelope)}: record {index} of {len(accepted)}")
    if tip is not None:
        print("complete: every commit between the base and the tip has a valid receipt")
    return 0


class Parser(argparse.ArgumentParser):
    """Usage errors are refusals too: argparse would print the offending argument."""

    def error(self, message: str) -> NoReturn:
        raise Refusal("request-invalid", message)


def main(argv: Sequence[str] | None = None) -> int:
    parser = Parser(prog="github_snapshot_receipt.py")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=Parser)
    pushed = commands.add_parser("check-push")
    pushed.add_argument("--approval-fd", type=int)
    pushed.add_argument("--batch")
    verify = commands.add_parser("verify")
    verify.add_argument("revisions", nargs="+")
    imported = commands.add_parser("import")
    imported.add_argument("--tip", help="full ID of the transferred tip; checks completeness")
    imported.add_argument("--base", help="full ID the tip must descend from (needs --tip)")
    imported.add_argument("files", nargs="+")
    issued = commands.add_parser("issue")
    issued.add_argument("--tree", required=True)
    issued.add_argument("--parent")
    issued.add_argument("--message-file", required=True, type=Path)
    issued.add_argument("--outcomes", required=True, type=Path)
    commands.add_parser("builder-digest")
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    failure = 1
    try:
        arguments = parser.parse_args(argv)
        failure = 2 if arguments.command == "issue" else 1
        if arguments.command == "builder-digest":
            print(builder_release())
            return 0
        if arguments.command == "check-push":
            return check_push(sys.stdin.read().splitlines(), arguments.approval_fd, arguments.batch)
        if arguments.command == "verify":
            oids = resolve(arguments.revisions)
            repo = repository()
            failures = verify_commits(configured_trust(), repo, oids)
            if failures:
                raise Refusals(*per_commit(oids, failures))
            return 0
        if arguments.command == "import":
            if arguments.base is not None and arguments.tip is None:
                raise Refusal("request-invalid", "--base needs --tip")
            return import_records(arguments.files, arguments.tip, arguments.base)
        request = Request(
            tree=arguments.tree,
            parent=arguments.parent,
            message=arguments.message_file.read_bytes(),
            audited=read_outcomes(arguments.outcomes, arguments.tree),
        )
        print(issue(request))
        return 0
    except Refusals as exc:
        emit(exc.lines, exc.details)
    except Refusal as exc:
        emit([exc], [f"{exc.code}: {exc.detail}"])
    except OSError as exc:
        emit([Refusal("io-error")], [f"{exc.__class__.__name__}: {exc}"])
    except (KeyboardInterrupt, Interrupted):
        emit([Refusal("interrupted")], [])
    except Exception as exc:  # default refusal: nothing unexpected passes as success
        emit([Refusal("unexpected-failure")], [f"{exc.__class__.__name__}: {exc}"])
    return failure


if __name__ == "__main__":
    sys.exit(main())
