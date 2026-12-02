"""Run a reviewed local frontend module against the supplied synthetic Node host."""

import json
import shutil
import subprocess
from importlib.resources import as_file, files
from pathlib import Path

from app.cli.plugin_authoring import check_project
from app.core.plugin_paths import read_project_file
from app.core.plugin_validation import MANIFEST_BYTES


class FrontendFixture:
    def render(
        self, path, *, locale="en", next_locale=None, slot=None, timezone="UTC", responses=None
    ):
        project = Path(path).resolve()
        frontend = check_project(project).get("frontend")
        if frontend is None or locale not in ("en", "tr") or next_locale not in (None, "en", "tr"):
            raise ValueError("invalid_frontend_fixture")
        slot = slot or frontend["slots"][0]
        if slot not in frontend["slots"]:
            raise ValueError("undeclared_frontend_slot")
        node = shutil.which("node")
        if node is None:
            raise ValueError("node_required_for_frontend_fixture")
        payload = {
            "module": str(project / frontend["module"]),
            "locale": locale,
            "nextLocale": next_locale,
            "slot": slot,
            "timezone": timezone,
            "responses": responses or {},
            "strings": {
                language: json.loads(read_project_file(project, name, MANIFEST_BYTES))
                for language, name in frontend["strings"].items()
            },
        }
        with as_file(files("healthos_plugin_testkit").joinpath("frontend.mjs")) as script:
            result = subprocess.run(
                [node, str(script)],
                cwd=project,
                input=json.dumps(payload),
                text=True,
                capture_output=True,
                timeout=10,
                check=False,
                env={"TZ": "UTC"},
            )
        if result.returncode:
            raise ValueError("frontend_fixture_failed")
        return json.loads(result.stdout)
