"""Publication checks for the immutable tree assembled by github_snapshot.sh."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn

if __package__:
    from . import github_location_checks as locations
else:  # run as a script by github_snapshot.sh
    import github_location_checks as locations

# Generic private-network markers only. A maintainer's own markers (account names, home paths,
# host names) belong in the local, repeatable `healthos.githubForbidPattern` setting, never in
# this public file: listing them here, even split into pieces, would publish them.
DEFAULT_FORBID_PATTERNS = (
    rb"192\.168\.",
    rb"homelab\.local",
)

DEFAULT_DATA_JSON_LIMIT = 100_000
DATA_EXTENSIONS = frozenset(
    ".fit .tcx .gpx .xml .csv .tsv .zip .gz .tgz .tar .7z .sqlite .sqlite3 .db .dump .sql "
    ".gpg .age .parquet .ndjson .jsonl .xlsx .hdf5 .pkl".split()
)
# Exact path, SHA-256, and provenance. Changing a fixture requires a deliberate review here.
DATA_FILE_ALLOWLIST = {
    b"tests/fixtures/synthetic_activity.fit": (
        "b44fe76b904ebb0cdeec4125a29ddce6f0889ebd95fe71421d23ff55c0e95024",
        "Synthetic output of tests/fit_factory.py",
    ),
}
DATA_SIGNATURES = (
    (b"PK\x03\x04", "ZIP"),
    (b"\x1f\x8b", "gzip"),
    (b"SQLite format 3\0", "SQLite"),
    (b"PGDMP", "PostgreSQL dump"),
    (b"-----BEGIN PGP ", "OpenPGP armor"),
    (b"age-encryption.org/v1", "age"),
    (b"-----BEGIN AGE ENCRYPTED FILE-----", "age armor"),
    (b"PAR1", "Parquet"),
)


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, capture_output=True).stdout


# The checker never prints a refusal: it writes its code (one of the builder's table in
# github_snapshot.sh) and a number to the builder's refusal file, its detail to stderr (which the
# builder keeps in its private work folder and diagnostic file), and stops. The builder prints
# the one refusal line.
REFUSAL: str | None = None  # set by main() from the builder


def reject(code: str, number: int = 0, detail: str = "") -> NoReturn:
    if detail:
        print(detail, file=sys.stderr)
    if REFUSAL:
        with open(REFUSAL, "w", encoding="ascii") as stream:
            stream.write(f"{code} {number}\n")
    raise SystemExit(1)


# Refusals print reason codes and counts only. What the operator needs to find the cause (paths,
# matching lines, revisions) goes to this build's owner-only diagnostic file in the common Git
# directory, never to stdout or stderr, which agents and logs may keep.
DIAGNOSTICS = "healthos-snapshot-diagnostics"
DIAGNOSTIC: str | None = None  # set by main() from the builder; None when imported by a test


def witness(text: str, path: str | None = None) -> str:
    """Append `text` to the owner-only diagnostic file; where it is, or "" if not written."""
    path = path or DIAGNOSTIC
    if not path or not text:
        return ""
    directory = os.path.dirname(path)
    try:
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            pass
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            return ""
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(path, flags, 0o600)
        try:
            info = os.fstat(descriptor)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
            ):
                return ""
            data = text.encode("utf-8", "surrogateescape")
            if not data.endswith(b"\n"):
                data += b"\n"
            while data:
                data = data[os.write(descriptor, data) :]
        finally:
            os.close(descriptor)
    except OSError:
        return ""
    return f"{DIAGNOSTICS}/{os.path.basename(path)} in the common Git directory"


def reject_with(code: str, findings: list[str], counts: Counter[str]) -> NoReturn:
    """Refuse with a code and a count; findings and per-reason counts go to the diagnostic file."""
    summary = [f"{reason}: {count}" for reason, count in sorted(counts.items())]
    witness("\n".join([*summary, *findings]))
    reject(code, len(findings))


def commit_message(tree: str, supplied: str, source_short: str) -> str:
    if supplied:
        message = supplied
    else:
        try:
            changelog = git("show", f"{tree}:CHANGELOG.md").decode("utf-8")
        except (subprocess.CalledProcessError, UnicodeError):
            reject("changelog-unusable")
        section = re.search(r"^## ([^\n]+)\n(.*?)(?=^## |\Z)", changelog, re.MULTILINE | re.DOTALL)
        if section is None or not re.search(r"^[-*] ", section[2], re.MULTILINE):
            reject("changelog-unusable")
        message = f"{section[1].strip()}\n\n{section[2].strip()}"
    trace = re.compile(r"(?<!\w)dev ([0-9a-fA-F]{7,64})(?!\w)")
    references = trace.findall(message)
    if any(reference != source_short for reference in references):
        reject("message-rejected", detail="the dev trace does not match the source commit")
    if re.search(r"eklenti/\S+|(?<!\w)[0-9a-f]{7,64}(?!\w)", trace.sub("", message), re.IGNORECASE):
        reject("message-rejected", detail="a private branch name or a hash-shaped word")
    if not references:
        message += ("" if message.endswith("\n") else "\n") + f"Source: dev {source_short}"
    return message


def check_patterns(tree: str, entries: list[tuple[bytes, bytes, bytes]]) -> None:
    patterns = local_values("healthos.githubForbidPattern")
    if b"" in patterns:  # an empty pattern would match everything and prove nothing
        reject("forbidden-pattern-invalid", detail="an empty healthos.githubForbidPattern")
    if not patterns:
        patterns = list(DEFAULT_FORBID_PATTERNS)
    findings: list[str] = []
    counts: Counter[str] = Counter()
    for number, pattern in enumerate(patterns, start=1):
        # Extended regular expressions, including binary blobs, without printing content.
        result = subprocess.run(
            [b"git", b"grep", b"-i", b"-l", b"-E", b"-e", pattern, tree.encode(), b"--"],
            capture_output=True,
            check=False,
        )
        paths = subprocess.run(
            [b"grep", b"-i", b"-E", b"-e", pattern],
            input=b"\n".join(path for _, _, path in entries) + b"\n",
            capture_output=True,
            check=False,
        )
        if result.returncode not in (0, 1) or paths.returncode not in (0, 1):
            reject("forbidden-pattern-invalid")
        # The matching paths may themselves hold the marker: they are witnesses, never output.
        listed = [line for line in result.stdout.splitlines() if line]
        named = [line for line in paths.stdout.splitlines() if line]
        if listed or named:
            counts[f"forbidden pattern {number} (content or path), files"] += len(listed) + len(
                named
            )
            findings.append(f"forbidden pattern {number} (content or path):")
            findings.extend(line.decode("utf-8", errors="replace") for line in listed + named)
    if counts:
        summary = [f"{reason}: {count}" for reason, count in sorted(counts.items())]
        witness("\n".join([*summary, *findings]))
        reject("forbidden-pattern", sum(counts.values()))


def local_values(key: str) -> list[bytes]:
    """Every local value of `key`, read completely, as github_snapshot.sh reads its settings.

    Status 0 with each value ended by its NUL, or status 1 (no value) with no output; anything
    else (a failure after partial output, a cut-off last value) stops the build. Empty values and
    values with control characters stop it too.
    """
    result = subprocess.run(
        ["git", "config", "--local", "--null", "--get-all", key],
        capture_output=True,
        check=False,
    )
    if result.returncode == 1 and not result.stdout:
        return []
    if result.returncode != 0 or not result.stdout.endswith(b"\0"):
        reject("setting-unreadable", detail=key)
    values = result.stdout[:-1].split(b"\0")
    if any(re.search(rb"[\x00-\x1f\x7f]", value) for value in values):
        reject("setting-has-control-characters", detail=key)
    return values


def data_file_settings() -> tuple[int, set[bytes]]:
    key = "healthos.githubDataJsonLimit"
    values = local_values(key)
    limit = DEFAULT_DATA_JSON_LIMIT
    if values:
        if len(values) != 1 or not re.fullmatch(rb"[0-9]+", values[0]):
            reject("data-setting-invalid", detail=key)
        try:
            limit = int(values[0])
        except ValueError:
            reject("data-setting-invalid", detail=key)
        if not 0 < limit <= DEFAULT_DATA_JSON_LIMIT:
            reject("data-setting-invalid", detail=key)
    extensions = {value.encode() for value in DATA_EXTENSIONS}
    key = "healthos.githubDataForbidExtension"
    for value in local_values(key):
        if not re.fullmatch(rb"\.?[A-Za-z0-9][A-Za-z0-9._-]*", value):
            reject("data-setting-invalid", detail=key)
        extensions.add(b"." + value.lower().lstrip(b"."))
    return limit, extensions


def tree_blobs(entries: list[tuple[bytes, bytes, bytes]]) -> Iterator[tuple[bytes, bytes]]:
    # Read immutable objects: export-ignore, checkout filters and dirty files cannot hide data.
    if any(kind != b"blob" for kind, _, _ in entries):
        reject("submodule-in-tree")
    objects = subprocess.run(
        ["git", "cat-file", "--batch"],
        input=b"".join(oid + b"\n" for _, oid, _ in entries),
        capture_output=True,
        check=True,
    )
    stream = io.BytesIO(objects.stdout)
    for _, _, name in entries:
        size = int(stream.readline().split()[2])
        yield name, stream.read(size)
        stream.read(1)  # batch separator


def _is_utf8_text(prefix: bytes) -> bool:
    """True for a UTF-8 prefix without control bytes; a cut-off trailing character is tolerated."""
    for cut in range(4):
        try:
            text = prefix[: len(prefix) - cut].decode("utf-8")
        except UnicodeDecodeError:
            continue
        return not any(ord(char) < 32 and char not in "\t\n\r" for char in text)
    return False


def data_signatures(data: bytes) -> list[str]:
    signatures = [label for prefix, label in DATA_SIGNATURES if data.startswith(prefix)]
    if data[8:12] == b".FIT":
        signatures.append("FIT")
    # An XML declaration or BOM may precede the Apple Health root/doctype.
    prefix = data[:4096]
    if re.match(
        rb"(?:\xef\xbb\xbf)?\s*(?:<\?xml\b[^>]*\?>\s*)?"
        rb"(?:<HealthData|<!DOCTYPE\s+HealthData)",
        prefix,
    ):
        signatures.append("Apple Health")
    # A UTF-8 text may begin with a multi-byte letter whose lead byte resembles a packet header.
    if len(data) >= 2 and data[0] & 0x80 and not _is_utf8_text(prefix):
        tag = data[0] & 0x3F if data[0] & 0x40 else (data[0] >> 2) & 0x0F
        # Session-key, encrypted-data and legacy marker packets (old and new headers).
        if tag in (1, 3, 9, 10, 18, 20):
            signatures.append("OpenPGP packet")
    return signatures


def check_data_files(entries: list[tuple[bytes, bytes, bytes]]) -> None:
    limit, extensions = data_file_settings()
    findings: list[str] = []
    counts: Counter[str] = Counter()
    for name, data in tree_blobs(entries):
        lower = name.lower()
        reasons = [
            f"extension {extension.decode()}"
            for extension in sorted(extensions)
            if lower.endswith(extension)
        ]
        reasons.extend(f"signature {label}" for label in data_signatures(data))
        if lower.endswith(b".json") and len(data) > limit:
            reasons.append(f"JSON size > {limit}")
        allowance = DATA_FILE_ALLOWLIST.get(name)
        if not reasons or (allowance and hashlib.sha256(data).hexdigest() == allowance[0]):
            continue
        counts.update(f"data file, {reason}" for reason in reasons)
        # repr escapes control characters in paths; neither content nor a content excerpt is logged.
        path = repr(name.decode("utf-8", errors="replace"))
        findings.append(f"data file {path}: {', '.join(reasons)}; {len(data)} bytes")
    if findings:
        reject_with("data-files", findings, counts)


def check_locations(entries: list[tuple[bytes, bytes, bytes]]) -> None:
    """Coordinates outside the fictional region stop publication (github_location_checks.py)."""
    findings: list[str] = []
    counts: Counter[str] = Counter()
    for name, data in tree_blobs(entries):
        allowance = locations.LOCATION_ALLOWLIST.get(name)
        if allowance and hashlib.sha256(data).hexdigest() == allowance[0]:
            continue
        for line, kind in locations.find_locations(data):
            counts[f"location, {kind}"] += 1
            # Path, line and kind only, and only in the diagnostic file; never the value.
            path = repr(name.decode("utf-8", errors="replace"))
            findings.append(f"location {path} line {line}: {kind}")
    if findings:
        reject_with("locations", findings, counts)


# The scanner policy comes from the builder's own reviewed installation, never from the candidate:
# a candidate .gitleaks.toml or root .gitleaksignore could otherwise hide its own findings.
BUILDER_ROOT = Path(__file__).resolve().parents[1]
CANDIDATE_IGNORE = b".gitleaksignore"


def scanner_policy(work: Path) -> list[str]:
    config = BUILDER_ROOT / ".gitleaks.toml"
    ignore = BUILDER_ROOT / ".gitleaksignore"
    if not config.is_file():
        config = work / "gitleaks.toml"
        config.write_text("[extend]\nuseDefault = true\n", encoding="utf-8")
    if not ignore.is_file():
        ignore = work / "gitleaksignore"
        ignore.write_bytes(b"")
    return ["--config", str(config), "--gitleaks-ignore-path", str(ignore)]


def fold(name: str) -> str:
    """One spelling per name a case-insensitive, normalisation-insensitive volume (APFS) treats
    as the same: full Unicode case folding over canonical decomposition."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def check_paths_distinct(entries: list[tuple[bytes, bytes, bytes]]) -> None:
    """Every tree path must stay its own file on any volume, or a scan of the materialised tree
    could see fewer files than the tree holds: refuse before anything is scanned."""
    spellings: dict[tuple[str, ...], tuple[str, ...]] = {}
    findings: list[str] = []
    for _, _, name in entries:
        parts = tuple(name.decode("utf-8", errors="surrogateescape").split("/"))
        if any(part in ("", ".", "..") for part in parts):
            findings.append(f"unusable path {name!r}")
            continue
        for depth in range(1, len(parts) + 1):
            prefix = parts[:depth]
            seen = spellings.setdefault(tuple(fold(part) for part in prefix), prefix)
            if seen != prefix:
                findings.append(f"{'/'.join(seen)!r} and {'/'.join(prefix)!r} name one entry")
                break
    if findings:
        reject_with(
            "colliding-paths",
            findings,
            Counter({"colliding or unusable tree paths": len(findings)}),
        )


# Long enough for the whole publication tree; a stalled scanner refuses instead of hanging.
SCAN_SECONDS = 900


def materialise(root: Path, entries: list[tuple[bytes, bytes, bytes]]) -> None:
    """Write each blob to its own new file, then prove the directory holds exactly those files.

    Exclusive creation refuses a second path that lands on an existing file; the inventory
    afterwards compares every stored path and its content with the tree, one to one.
    """
    folded_root = {fold(name.decode("utf-8", "surrogateescape")) for _, _, name in entries}
    alias = CANDIDATE_IGNORE + b".candidate"
    while fold(alias.decode()) in folded_root:
        alias += b"_"
    ignore = fold(CANDIDATE_IGNORE.decode())
    base = os.fsencode(root)
    expected: dict[bytes, str] = {}
    try:
        for name, data in tree_blobs(entries):
            # Gitleaks reads a .gitleaksignore at the scan root, on a case-insensitive volume under
            # any spelling: the candidate's own is scanned under another name.
            top = b"/" not in name and fold(name.decode("utf-8", "surrogateescape")) == ignore
            stored = alias if top else name
            parts = stored.split(b"/")
            current = base
            for part in parts[:-1]:
                current = os.path.join(current, part)
                try:
                    os.mkdir(current, 0o700)
                except FileExistsError:
                    if not stat.S_ISDIR(os.lstat(current).st_mode):
                        raise
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            descriptor = os.open(os.path.join(current, parts[-1]), flags, 0o600)
            try:
                remaining = data
                while remaining:
                    remaining = remaining[os.write(descriptor, remaining) :]
            finally:
                os.close(descriptor)
            expected[stored] = hashlib.sha256(data).hexdigest()
        found: dict[bytes, str] = {}
        for directory, _, files in os.walk(base):
            for file in files:
                path = os.path.join(directory, file)
                with open(path, "rb") as stream:
                    found[os.path.relpath(path, base)] = hashlib.sha256(stream.read()).hexdigest()
    except OSError as exc:
        reject_with(
            "scan-directory-mismatch",
            [f"materialising the tree failed: {exc.strerror or exc.__class__.__name__}"],
            Counter({"tree paths not stored one to one": 1}),
        )
    if found != expected:
        missing = len(set(expected) - set(found)) or 1
        reject_with(
            "scan-directory-mismatch",
            [f"{len(expected)} tree files, {len(found)} stored files"],
            Counter({"tree paths not stored one to one": missing}),
        )


def scan_tree(entries: list[tuple[bytes, bytes, bytes]]) -> str:
    """Scan the materialised tree with the builder's pinned policy; return the scanner."""
    scanner = shutil.which("gitleaks")
    if scanner is None:
        reject("gitleaks-missing")
    with (
        tempfile.TemporaryDirectory(prefix="github-snapshot-tree-") as directory,
        tempfile.TemporaryDirectory(prefix="github-snapshot-policy-") as policy,
    ):
        root = Path(directory)
        # Symlink blobs are stored as text so their targets are checked too.
        materialise(root, entries)
        try:
            result = subprocess.run(
                [
                    scanner,
                    "dir",
                    directory,
                    *scanner_policy(Path(policy)),
                    "--redact",
                    "--no-banner",
                ],
                cwd=root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                timeout=SCAN_SECONDS,
            )
        except subprocess.TimeoutExpired:
            reject("gitleaks-timeout")
        if result.returncode != 0:
            # Scanner output names files; it goes to the diagnostic file only.
            output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
            reject_with(
                "gitleaks-rejected",
                [output],
                Counter({"gitleaks exit status " + str(result.returncode): 1}),
            )
    return scanner


class AuditRecord:
    """The builder-private channel for completed audits, bound to the tree they examined.

    scripts/github_snapshot_receipt.py signs these outcomes; the message stays on stdout.
    """

    def __init__(self, path: str | None, tree: str) -> None:
        self.path = path
        self.tree = tree

    def add(self, kind: str, *values: str) -> None:
        if self.path is None:
            return
        with open(self.path, "a", encoding="utf-8") as stream:
            if kind == "audit":
                stream.write(f"audit {values[0]} {values[1]} {self.tree}\n")
            else:
                stream.write(f"{kind} {self.tree} {values[0]}\n")


# --- worktree holds (shared): word for word in github_snapshot_checks.py and
# github_snapshot_transfer.py (tests/test_snapshot_worktree_inventory.py compares them).
# Git reserves a branch for every worktree that has it checked out or has an operation in
# progress on it: a rebase whose head-name (merge or apply backend) or pending update-refs name
# it, or a bisect started from it. `git worktree list --porcelain` is no proof: it exits 0 while
# leaving out a worktree whose admin record cannot be read, and says `detached` during a rebase.
# So every admin record (the common directory, and every entry under its worktrees/, dot names
# included) must prove its state: a HEAD that Git reads for that record (`git --git-dir=<record>`,
# which also covers reftable) as a valid refs/heads/ name or as the ID of an existing commit, a
# readable `gitdir` record for each linked one, and in-progress state made of real directories
# and regular files only. State files are read as Git reads them: universal line ends, each line
# trimmed of space, tab, CR and LF only (U+00A0 and other Unicode spaces are valid in a ref name,
# and Git keeps them), and a line holding VT, FF or 0x1c-0x1f is malformed; content that cannot be
# decoded or parsed proves nothing. Git's own output loses only its final newline. Branch names
# are compared case-insensitively and by Unicode normalisation form: on a case-insensitive volume
# the files backend stores two such spellings as one loose ref, and comparing them alike
# everywhere (reftable included, where they are distinct refs) only makes refusal stricter.
WORKTREE_GIT_ENV_DROPPED = (
    "GIT_DIR",
    "GIT_COMMON_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)
# What a state-file line is trimmed of: what Git trims (space, tab, CR, LF). Nothing outside
# ASCII is trimmed: U+00A0 belongs to the name.
WORKTREE_BLANKS = " \t\r\n"
# The other ASCII characters `str.strip()` would remove. Git neither trims them nor accepts them
# in a name or an ID, so a state file holding one is refused, never trimmed into a valid record.
WORKTREE_CONTROLS = "\x0b\x0c\x1c\x1d\x1e\x1f"


class WorktreeStateUnreadable(Exception):
    """A worktree record whose state cannot be proven (missing, unreadable, linked, ambiguous)."""


def fold_ref(name: str) -> str:
    """One spelling for ref names a case- or normalisation-insensitive volume stores as one."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", name).casefold())


def worktree_git(record: str, *args: str) -> tuple[int, str]:
    """Git run on one admin record; status -1 when it could not run or finish."""
    environment = {
        key: value for key, value in os.environ.items() if key not in WORKTREE_GIT_ENV_DROPPED
    }
    environment["GIT_NO_REPLACE_OBJECTS"] = "1"
    try:
        result = subprocess.run(
            ["git", f"--git-dir={record}", *args],
            capture_output=True,
            check=False,
            timeout=60,
            env=environment,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return result.returncode, result.stdout.decode("utf-8", "surrogateescape")


def worktree_output(text: str) -> str:
    """One line of Git's output without its final newline; nothing else is removed."""
    return text[:-1] if text.endswith("\n") else text


def worktree_entry(path: str, directory: bool) -> bool:
    """False only when `path` does not exist; True for a real directory (searchable) or a
    regular file. A link, another type or a lookup error proves nothing and refuses."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise WorktreeStateUnreadable(f"{path}: {exc}") from exc
    if directory:
        if not stat.S_ISDIR(info.st_mode) or not os.access(path, os.R_OK | os.X_OK):
            raise WorktreeStateUnreadable(f"{path}: not a searchable real directory")
    elif not stat.S_ISREG(info.st_mode):
        raise WorktreeStateUnreadable(f"{path}: not a regular file")
    return True


def worktree_bytes(path: str) -> bytes | None:
    """A state file's content; None when it does not exist."""
    if not worktree_entry(path, directory=False):
        return None
    try:
        with open(path, "rb") as stream:
            return stream.read()
    except OSError as exc:
        raise WorktreeStateUnreadable(f"{path}: {exc}") from exc


def worktree_lines(path: str) -> list[str] | None:
    """A state file's non-empty lines as Git reads them: UTF-8, CRLF, CR or LF line ends, each
    line trimmed of WORKTREE_BLANKS, none holding WORKTREE_CONTROLS; None when it does not exist."""
    data = worktree_bytes(path)
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorktreeStateUnreadable(f"{path}: not UTF-8") from exc
    if any(control in text for control in WORKTREE_CONTROLS):
        raise WorktreeStateUnreadable(f"{path}: a control character Git does not trim")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    trimmed = [line.strip(WORKTREE_BLANKS) for line in lines]
    return [line for line in trimmed if line]


def worktree_name(path: str) -> str | None:
    """The one name a state file holds (head-name, BISECT_START); None when it does not exist."""
    lines = worktree_lines(path)
    if lines is None:
        return None
    if len(lines) != 1:
        raise WorktreeStateUnreadable(f"{path}: not exactly one name")
    return lines[0]


def worktree_pending_refs(path: str) -> list[str]:
    """The refs a rebase's update-refs file names: records of a ref, its old and its new ID."""
    lines = worktree_lines(path)
    if lines is None:
        return []
    oid = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
    if len(lines) % 3 or not all(oid.fullmatch(line) for line in lines[1::3] + lines[2::3]):
        raise WorktreeStateUnreadable(f"{path}: not whole records of a ref and two IDs")
    return lines[0::3]


def worktree_head(record: str) -> str | None:
    """The branch a record's HEAD names, or None for the ID of an existing commit."""
    status, name = worktree_git(record, "symbolic-ref", "-q", "HEAD")
    if status == 0:
        name = worktree_output(name)
        valid, _ = worktree_git(record, "check-ref-format", name)
        if name.startswith("refs/heads/") and valid == 0:
            return name
    elif status == 1:
        status, oid = worktree_git(record, "rev-parse", "-q", "--verify", "HEAD")
        oid = worktree_output(oid)
        if status == 0 and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", oid):
            status, kind = worktree_git(record, "cat-file", "-t", oid)
            if status == 0 and worktree_output(kind) == "commit":
                return None
    raise WorktreeStateUnreadable(f"{record}: HEAD is neither a branch nor an existing commit")


def worktree_hold(common: str, ref: str) -> str | None:
    """ "checked-out" or "in-use" when any worktree record holds `ref`, None when none does."""
    target = fold_ref(ref)
    short = fold_ref(ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref)
    status, bare = worktree_git(common, "rev-parse", "--is-bare-repository")
    bare = worktree_output(bare)
    if status != 0 or bare not in ("true", "false"):
        raise WorktreeStateUnreadable(f"{common}: cannot tell whether it is bare")
    if not worktree_entry(common, directory=True):
        raise WorktreeStateUnreadable(f"{common}: missing")
    records = [(common, bare == "true")]
    linked = os.path.join(common, "worktrees")
    if worktree_entry(linked, directory=True):
        try:
            names = sorted(os.listdir(linked))
        except OSError as exc:
            raise WorktreeStateUnreadable(f"{linked}: {exc}") from exc
        for entry in names:
            record = os.path.join(linked, entry)
            if not worktree_entry(record, directory=True):
                raise WorktreeStateUnreadable(f"{record}: vanished")
            if worktree_bytes(os.path.join(record, "gitdir")) is None:
                raise WorktreeStateUnreadable(f"{record}: no gitdir record")
            records.append((record, False))
    for record, bare_main in records:
        if not bare_main:
            head = worktree_head(record)
            if head is not None and fold_ref(head) == target:
                return "checked-out"
        for folder in ("rebase-merge", "rebase-apply"):
            if worktree_entry(os.path.join(record, folder), directory=True):
                name = worktree_name(os.path.join(record, folder, "head-name"))
                if name is not None and fold_ref(name) == target:
                    return "in-use"
        pending = worktree_pending_refs(os.path.join(record, "rebase-merge", "update-refs"))
        if target in (fold_ref(line) for line in pending):
            return "in-use"
        start = worktree_name(os.path.join(record, "BISECT_START"))
        if start is not None and fold_ref(start) in (target, short):
            return "in-use"
    return None


# --- worktree holds end


def main() -> None:
    global DIAGNOSTIC, REFUSAL
    if len(sys.argv) == 3 and sys.argv[1] == "--worktree-hold":
        # The builder's question, before issuance: exit 0 none holds the branch, 3 a worktree
        # has it checked out, 4 an operation in progress holds it, 5 a record cannot be proven.
        common = git("rev-parse", "--path-format=absolute", "--git-common-dir").decode().strip()
        try:
            held = worktree_hold(common, sys.argv[2])
        except WorktreeStateUnreadable as exc:
            print(f"worktree state: {exc}", file=sys.stderr)
            raise SystemExit(5) from exc
        raise SystemExit({None: 0, "checked-out": 3, "in-use": 4}[held])
    if len(sys.argv) == 3 and sys.argv[1] == "--witness":
        # The shell's own findings: standard input to the diagnostic file, its place on stdout.
        print(witness(sys.stdin.read(), sys.argv[2]))
        return
    REFUSAL = sys.argv[6] if len(sys.argv) == 7 else None
    if len(sys.argv) not in (4, 5, 6, 7):
        reject(
            "checker-failed",
            detail="usage: github_snapshot_checks.py <tree> <message> <source> [<audit record> "
            "[<diagnostic file> [<refusal file>]]]",
        )
    tree, supplied, source_short = sys.argv[1:4]
    record = AuditRecord(sys.argv[4] if len(sys.argv) >= 5 else None, tree)
    DIAGNOSTIC = sys.argv[5] if len(sys.argv) >= 6 else None
    message = commit_message(tree, supplied, source_short)
    record.add("audit", "message-and-source-trace", "pass")
    record.add("message", hashlib.sha256(message.encode("utf-8")).hexdigest())
    entries = []
    for entry in git("ls-tree", "-r", "-z", tree).split(b"\0"):
        if entry:
            metadata, path = entry.split(b"\t", 1)
            _, kind, oid = metadata.split()
            entries.append((kind, oid, path))
    check_paths_distinct(entries)
    check_patterns(tree, entries)
    record.add("audit", "forbidden-paths-and-content", "pass")
    check_data_files(entries)
    record.add("audit", "data-and-allowances", "pass")
    check_locations(entries)
    record.add("audit", "locations-and-allowances", "pass")
    record.add("scanner", scan_tree(entries))
    record.add("audit", "gitleaks-dir", "pass")
    print(message, end="")


if __name__ == "__main__":
    main()
