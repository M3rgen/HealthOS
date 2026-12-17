"""The unmarked plain-mode interpretation bodies of the archive wire goldens, as facts.

Run like ``archive_wire_goldens.py`` (PYTHONHASHSEED=0, the tree and its tests on
PYTHONPATH). Prints, for each analyze/baseline/relationship sample (first page and
resume), the SHA-256 of its body without ``next_cursor`` and the cursor's query hash and
offset (the snapshot component apart), so a test can show that only the snapshot moved.
"""

import asyncio
import base64
import hashlib
import json
import os
import sys

os.environ["HEALTHOS_GOLDEN_SELECTION"] = "plain"
from support.sqlite_database import install  # noqa: E402

install()
import archive_wire_goldens as goldens  # noqa: E402

FACTS = []
_probe = goldens.probe


async def probe(sessions, request, *, bodies=None):
    mine = [] if bodies is None else bodies
    reply = await _probe(sessions, request, bodies=mine)
    if request.get("action") in {"analyze", "baseline", "relationship"}:
        body = json.loads(mine[-1])
        cursor = body.pop("next_cursor", None)
        version = query_hash = offset = None
        if cursor is not None:
            version, query_hash, _, offset = json.loads(base64.urlsafe_b64decode(cursor))
        FACTS.append(
            {
                "action": request["action"] + ("_resume" if "cursor" in request else ""),
                "page": hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest(),
                "cursor": [version, query_hash, offset],
            }
        )
    return reply


goldens.probe = probe
asyncio.run(goldens.unmarked_frames())
json.dump(FACTS, sys.stdout, sort_keys=True)
