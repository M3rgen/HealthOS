"""A file owned by another user, also when the suite runs as root.

A file a test creates belongs to the user running the suite. As root that owner is root, whom
every owner rule here trusts, so "a file another user owns is refused" would accept it. Root
gives the file to an unrelated UID for the check and takes it back afterwards; any other user
already is "another user" to root and to a reader one UID away, and nothing changes.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

# Invented: no account, neither root nor the image's service users (10001, 10002).
OTHER_UID = 4242


@contextmanager
def owned_by_another_user(path: Path) -> Iterator[int]:
    """Inside the scope `path` belongs to a UID other than root; yields that UID."""
    given = os.geteuid() == 0 and path.lstat().st_uid == 0
    if given:
        os.chown(path, OTHER_UID, -1, follow_symlinks=False)
    try:
        owner = path.lstat().st_uid
        assert owner != 0
        yield owner
    finally:
        if given:
            os.chown(path, 0, -1, follow_symlinks=False)
