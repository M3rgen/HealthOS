"""Apple parsers load with the standard library alone."""

import subprocess
import sys
from pathlib import Path


def test_apple_parsers_import_without_site_packages():
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-ES",
            "-c",
            """
import sys
from app.apple import export_xml, export_zip, hae, records, upload

assert sys.flags.no_site and 'site' not in sys.modules
assert not any('site-packages' in path for path in sys.path)
assert not any(
    name.startswith('app.') and name != 'app.apple' and not name.startswith('app.apple.')
    for name in sys.modules
)
""",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
