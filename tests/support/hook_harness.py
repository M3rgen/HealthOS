"""The pre-push hook as synthetic repositories run it.

The hook fixes its own PATH and passes only an allowlist of variables (scripts/hooks/pre-push,
HOOK_PATH and HOOK_ENVIRONMENT). Tests replace programs with fakes in `$HOME/bin` and steer
them with a few fixture variables, so the copy written into each synthetic repository changes
exactly those two lines: `$HOME/bin` first on a PATH without the account-owned package folders,
and the fixture variables below added to the allowlist, each by name. Nothing else differs from
the shipped hook (tests/test_pre_push_environment.py pins that).
"""

from __future__ import annotations

import re

# Read by the fakes in `$HOME/bin`: the git shim's receiver listing, the fake ssh's receiver and
# the git shim's tag-reading failure; and by the receipt stand-in: a signature program to break.
FIXTURE_VARIABLES = (
    "FIXTURE_LS_REMOTE",
    "FIXTURE_GIT",
    "FAKE_SSH_REMOTE",
    "FIXTURE_TAG_OID",
    "FIXTURE_SSH_KEYGEN",
)
FIXTURE_PATH = '"$HOME/bin:/usr/bin:/bin:/usr/sbin:/sbin"'
PATH_LINE = re.compile(r"^HOOK_PATH=.*$", re.MULTILINE)
ALLOWLIST_START = "HOOK_ENVIRONMENT=(\n"


def harness_hook(text: str) -> str:
    assert len(PATH_LINE.findall(text)) == 1 and text.count(ALLOWLIST_START) == 1
    text = PATH_LINE.sub(f"HOOK_PATH={FIXTURE_PATH}", text)
    return text.replace(ALLOWLIST_START, f"{ALLOWLIST_START}  {' '.join(FIXTURE_VARIABLES)}\n")
