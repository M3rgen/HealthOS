"""Read and create the dedicated, bounded Apple receiver credential."""

import os
import re
import secrets
import stat
from pathlib import Path
from tempfile import NamedTemporaryFile

TOKEN = r"[A-Za-z0-9._~+/-]{32,1024}={0,2}"
BEARER = re.compile(r"Bearer (" + TOKEN + r")", re.IGNORECASE | re.ASCII)
MAX_FILE_BYTES = 1026 + 2  # token and an optional CRLF


def read_receiver_token(path: Path) -> str | None:
    """Read a small regular file; a FIFO, socket or device cannot hold admission open."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path.expanduser(), flags)
        with os.fdopen(descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                return None
            data = handle.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            return None
        token = data.decode("ascii").removesuffix("\n").removesuffix("\r")
    except (OSError, UnicodeError, RuntimeError, ValueError):
        return None
    return token if re.fullmatch(TOKEN, token) else None


def write_receiver_token(target: Path, *, rotate: bool) -> None:
    """Publish a private file atomically without following or truncating the destination."""
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="ascii", dir=target.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(secrets.token_urlsafe(32) + "\n")
            handle.close()
            if rotate:
                temporary.replace(target)
            else:
                target.hardlink_to(temporary)
        finally:
            temporary.unlink(missing_ok=True)
