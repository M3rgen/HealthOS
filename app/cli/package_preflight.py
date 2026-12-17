"""Compose package admission with the offline one-shot target reservation."""

import errno
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from app.services.archive.package.admission import PreflightError, VerifiedPackage, admit_input
from app.services.dashboard_views import package_checks
from scripts.package_target import (
    OfflineInstallation,
    PrivateRun,
    Reservation,
    TargetRefusal,
    private_run,
    reserve_target,
)

_BLOCK = 64 * 1024


def _identity(status: os.stat_result) -> tuple[int, ...]:
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def _source(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)


def copy_input(path: Path, run: PrivateRun) -> tuple[BinaryIO, int]:
    """Freeze caller bytes and leave a sole read-only descriptor to an unlinked file."""
    name = "input.zip"
    with open(path, "rb", opener=_source) as source:
        original = os.fstat(source.fileno())
        if not stat.S_ISREG(original.st_mode):
            raise PreflightError("io")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(name, flags, 0o600, dir_fd=run.directory_fd)
        with os.fdopen(fd, "wb") as spool:
            remaining = original.st_size
            while remaining:
                block = source.read(min(remaining, _BLOCK))
                if not block:
                    raise PreflightError("input_changed")
                spool.write(block)
                remaining -= len(block)
            if source.read(1) or _identity(original) != _identity(os.fstat(source.fileno())):
                raise PreflightError("input_changed")
            spool.flush()
            os.fsync(spool.fileno())
            frozen = os.fstat(spool.fileno())
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=run.directory_fd)
    try:
        if _identity(os.fstat(fd)) != _identity(frozen):
            raise PreflightError("input_changed")
        os.unlink(name, dir_fd=run.directory_fd)
        os.fsync(run.directory_fd)
        return os.fdopen(fd, "rb"), original.st_size
    except BaseException:
        os.close(fd)
        raise


def _check_daily_context(handle: VerifiedPackage) -> None:
    # K repeats the source's daily check. Admit only a context this revision can rebuild.
    scope = handle.comparison
    try:
        package_checks.PackageDayContext.from_package(
            scope.context, scope.providers, scope.precedence
        )
    except ValueError:
        raise PreflightError("replay_unsupported") from None


def _input_error(error: OSError) -> PreflightError:
    return PreflightError("space" if error.errno == errno.ENOSPC else "io")


@contextmanager
def _admitted(path: Path, run: PrivateRun, expected: str | None) -> Iterator[VerifiedPackage]:
    try:
        file, length = copy_input(path, run)
    except OSError as error:
        raise _input_error(error) from None
    with file:
        try:
            handle = admit_input(file, expected, run.directory, length)
            _check_daily_context(handle)
        except PreflightError:
            raise
        except OSError as error:
            raise _input_error(error) from None
        except Exception:
            raise PreflightError("io") from None
        yield handle


class _CallerFailure(Exception):
    """Carry the caller's exception through input and reservation cleanup."""

    def __init__(self, error: Exception):
        self.error = error


@contextmanager
def _caller(handle: VerifiedPackage) -> Iterator[None]:
    try:
        yield
    except Exception as error:
        if handle.read_failed:
            raise _CallerFailure(error) from None
        raise


@contextmanager
def verified_package(
    path: Path, scratch: Path, *, expected_manifest_sha256: str | None = None
) -> Iterator[VerifiedPackage]:
    """Verify and admit a file without making a destination connection."""
    try:
        with private_run(scratch) as run, _admitted(path, run, expected_manifest_sha256) as handle:
            with _caller(handle):
                yield handle
    except _CallerFailure as wrapped:
        failure = wrapped.error
    except OSError as error:
        raise _input_error(error) from None
    else:
        return
    try:
        raise failure
    finally:
        del failure


def _kept_refusal(error: BaseException) -> TargetRefusal | None:
    """A fresh copy of a refusal in this error's context that H1 flagged as leaving its own
    record unretired."""
    seen: BaseException | None = error.__context__
    visited: set[int] = set()
    while seen is not None and id(seen) not in visited:
        if isinstance(seen, TargetRefusal) and seen.record_kept:
            kept = TargetRefusal(seen.code)
            kept.record_kept = True
            return kept
        visited.add(id(seen))
        seen = seen.__context__
    return None


@contextmanager
def preflight_package(
    path: Path,
    installation: OfflineInstallation,
    scratch: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> Iterator[tuple[VerifiedPackage, Reservation]]:
    """Yield the pinned input and live reservation together. No archive writes occur here."""
    try:
        with (
            private_run(scratch) as run,
            _admitted(path, run, expected_manifest_sha256) as handle,
            reserve_target(installation, run, handle.manifest_sha256) as reservation,
        ):
            with _caller(handle):
                yield handle, reservation
    except _CallerFailure as wrapped:
        failure = wrapped.error
    except OSError as error:
        # A run cleanup failing after H1 left its own record unretired must not hide that:
        # the flagged refusal, with its code, still says recovery is required.
        kept = _kept_refusal(error)
        if kept is not None:
            raise kept from None
        raise _input_error(error) from None
    else:
        return
    try:
        raise failure
    finally:
        del failure
