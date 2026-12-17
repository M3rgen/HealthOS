"""One operator-selected CA file, added to system trust for approved plugin read sources only.

The read-source transport trusts only the compiled-in system store, so the process environment
(`SSL_CERT_FILE`, `SSL_CERT_DIR`) cannot change whom it trusts. A private source needs an explicit
operator act instead: `HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE`. Only the read-source deployment reads
that setting. A file that is not exactly a small set of PEM CA certificates is refused; nothing
falls back to wider trust, and hostname and validity checks are unchanged.
"""

from __future__ import annotations

import errno
import hashlib
import os
import re
import ssl
import stat
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cryptography import x509
from cryptography.exceptions import InvalidSignature

from app.core.plugin_http import PinnedTlsTransport

CA_FILE_BYTES = 64 * 1024
CA_CERTIFICATES = 8
_CERTIFICATE = (
    rb"-----BEGIN CERTIFICATE-----\r?\n(?:[A-Za-z0-9+/=]{1,76}\r?\n)+-----END CERTIFICATE-----"
)
_BUNDLE = re.compile(rb"(?:[ \t\r\n]*" + _CERTIFICATE + rb")+[ \t\r\n]*")


class ReadSourceTrustError(ValueError):
    """Value-free refusal of the read-source CA file; the code names the reason."""


@dataclass(frozen=True)
class ReadSourceTrust:
    cadata: str
    sha256: str
    certificates: int

    def transport(self) -> PinnedTlsTransport:
        return PinnedTlsTransport(system_trust_only=True, additional_cadata=self.cadata)


def trusted_owners(runtime_uid: int) -> frozenset[int]:
    """The one owner rule: root, or the UID of the process that reads the file."""
    return frozenset({0, runtime_uid})


def permits(info: os.stat_result, uid: int, gids: Collection[int], wanted: int) -> bool:
    """Whether `uid` with groups `gids` holds every bit of `wanted` (4 read, 1 search).

    Mode bits only: an access control list is not read, so it can refuse what this allows.
    """
    if uid == 0:
        return True
    shift = 6 if info.st_uid == uid else 3 if info.st_gid in gids else 0
    return (info.st_mode >> shift) & wanted == wanted


# Directories are opened without following a link and without needing read permission where
# the platform allows it (Linux O_PATH, macOS O_SEARCH); each name is resolved in its parent.
_DIRECTORY = (
    os.O_DIRECTORY
    | os.O_NOFOLLOW
    | os.O_CLOEXEC
    | getattr(os, "O_PATH", getattr(os, "O_SEARCH", os.O_RDONLY))
)
_LEAF = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _replaceable(directory: os.stat_result, owners: Collection[int], *, parent: bool) -> bool:
    """Whether anyone outside `owners` can rename or replace an entry of `directory`."""
    if directory.st_uid not in owners:
        return True
    if not directory.st_mode & 0o022:
        return False
    # In a root-owned sticky directory (/tmp) only root and an entry's owner may rename the
    # entry, and the next entry on the path is checked in turn; the rule of `configured_directory`
    # in plugin_code. The file's own directory never relies on it: it stays unwritable.
    return parent or directory.st_uid != 0 or not directory.st_mode & stat.S_ISVTX


def _open_directory(name: str, parent: int | None) -> int:
    try:
        return os.open(name, _DIRECTORY, dir_fd=parent)
    except FileNotFoundError:
        raise ReadSourceTrustError("read_source_ca_missing") from None
    except OSError as error:
        # A symbolic link or a non-directory along the path; nothing is followed.
        code = "parent_unsafe" if error.errno in {errno.ELOOP, errno.ENOTDIR} else "unreadable"
        raise ReadSourceTrustError(f"read_source_ca_{code}") from None


def _read_at_most(descriptor: int, limit: int) -> bytes:
    chunks, size = [], 0
    try:
        while size < limit and (chunk := os.read(descriptor, limit - size)):
            chunks.append(chunk)
            size += len(chunk)
    except OSError:
        raise ReadSourceTrustError("read_source_ca_unreadable") from None
    return b"".join(chunks)


def _read_ca_file(
    path: Path, owners: Collection[int], reader: tuple[int, Collection[int]] | None
) -> bytes:
    if not path.is_absolute():
        raise ReadSourceTrustError("read_source_ca_not_absolute")
    if any(part in {".", ".."} for part in path.parts[1:]):
        raise ReadSourceTrustError("read_source_ca_parent_unsafe")
    # Walk from `/` holding each directory open: every name is resolved in the directory that
    # was just checked, so no component can be swapped between the check and the read, and the
    # bytes trusted are the bytes read through the last descriptor.
    names = path.parts[1:-1]
    directory = _open_directory("/", None)
    try:
        unsafe = _replaceable(os.fstat(directory), owners, parent=not names)
        for index, name in enumerate(names, 1):
            child = _open_directory(name, directory)
            os.close(directory)
            directory = child
            unsafe |= _replaceable(os.fstat(directory), owners, parent=index == len(names))
        try:
            leaf = os.open(path.name, _LEAF, dir_fd=directory)
        except FileNotFoundError:
            raise ReadSourceTrustError("read_source_ca_missing") from None
        except OSError as error:
            code = "not_regular" if error.errno in {errno.ELOOP, errno.EISDIR} else "unreadable"
            raise ReadSourceTrustError(f"read_source_ca_{code}") from None
        try:
            entry = os.fstat(leaf)
            if not stat.S_ISREG(entry.st_mode):
                raise ReadSourceTrustError("read_source_ca_not_regular")
            if entry.st_uid not in owners:
                raise ReadSourceTrustError("read_source_ca_owner")
            if entry.st_mode & 0o022:
                raise ReadSourceTrustError("read_source_ca_writable")
            if entry.st_nlink != 1:
                raise ReadSourceTrustError("read_source_ca_linked")
            if reader is not None and not permits(entry, *reader, 0o4):
                # The reader is another process; this one may read more (a checker as root).
                raise ReadSourceTrustError("read_source_ca_unreadable_by_reader")
            payload = _read_at_most(leaf, CA_FILE_BYTES + 1)
        finally:
            os.close(leaf)
    finally:
        os.close(directory)
    if unsafe:
        raise ReadSourceTrustError("read_source_ca_parent_unsafe")
    if len(payload) > CA_FILE_BYTES:
        raise ReadSourceTrustError("read_source_ca_too_large")
    if not payload.strip():
        raise ReadSourceTrustError("read_source_ca_empty")
    return payload


def _ca_certificates(payload: bytes) -> list[bytes]:
    if _BUNDLE.fullmatch(payload) is None:
        raise ReadSourceTrustError("read_source_ca_not_pem")
    blocks = [match.group(0) for match in re.finditer(_CERTIFICATE, payload)]
    if len(blocks) > CA_CERTIFICATES:
        raise ReadSourceTrustError("read_source_ca_too_many")
    for block in blocks:
        try:
            certificate = x509.load_pem_x509_certificate(block)
            constraints = certificate.extensions.get_extension_for_class(x509.BasicConstraints)
        except x509.ExtensionNotFound:
            raise ReadSourceTrustError("read_source_ca_not_ca") from None
        except ValueError:
            raise ReadSourceTrustError("read_source_ca_not_pem") from None
        if not constraints.value.ca:
            raise ReadSourceTrustError("read_source_ca_not_ca")
    return blocks


def read_source_trust(
    path: Path, *, runtime_uid: int | None = None, runtime_gids: Collection[int] = ()
) -> ReadSourceTrust:
    """Load and check the CA file once; every refusal raises, none widens trust.

    `runtime_uid` and `runtime_gids` name the process that will read the file (default: this
    one, whose own read proves access). Another reader must be able to read it by mode bits:
    a checker running as root reads files the app's user cannot.
    """
    reader = os.geteuid() if runtime_uid is None else runtime_uid
    other = None if reader == os.geteuid() else (reader, runtime_gids)
    payload = _read_ca_file(path, trusted_owners(reader), other)
    blocks = _ca_certificates(payload)
    cadata = "\n".join(block.decode("ascii") for block in blocks) + "\n"
    try:
        # The same OpenSSL loader the transport uses must accept every certificate.
        ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT).load_verify_locations(cadata=cadata)
    except (ssl.SSLError, ValueError):
        raise ReadSourceTrustError("read_source_ca_not_pem") from None
    return ReadSourceTrust(cadata, hashlib.sha256(payload).hexdigest(), len(blocks))


def _self_signed(certificate: x509.Certificate) -> bool:
    if certificate.subject != certificate.issuer:
        return False
    try:
        certificate.verify_directly_issued_by(certificate)
    except (ValueError, TypeError, InvalidSignature):
        return False
    return True


def read_source_problems(trust: ReadSourceTrust) -> list[str]:
    """Named reasons an accepted file cannot anchor a chain; they change no trust decision.

    An expired or not yet valid CA fails every handshake, and a file without its self-signed
    root anchors nothing on Python < 3.13 (no partial-chain verification there).
    """
    certificates = x509.load_pem_x509_certificates(trust.cadata.encode("ascii"))
    now = datetime.now(UTC)
    problems = []
    if any(item.not_valid_after_utc < now for item in certificates):
        problems.append("read_source_ca_expired")
    if any(item.not_valid_before_utc > now for item in certificates):
        problems.append("read_source_ca_not_yet_valid")
    if not any(_self_signed(item) for item in certificates):
        problems.append("read_source_ca_no_root")
    return problems
