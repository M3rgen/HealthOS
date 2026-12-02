"""Run the approved installed Codex CLI against a synthetic loopback provider only."""

import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from app.services.umay.plugin_bridge_probe import SYNTHETIC, attest_plugins  # noqa: E402

if __name__ == "__main__":
    cli = os.environ.get("HEALTHOS_CODEX_CLI") or shutil.which("codex")
    if not cli:
        raise SystemExit("set HEALTHOS_CODEX_CLI to the measured local Codex CLI")
    print(json.dumps(attest_plugins([str(Path(cli).resolve())], SYNTHETIC), sort_keys=True))
