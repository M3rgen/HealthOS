"""Theme packages for tests. The sheets in tests/fixtures/themes are those of ``themes/`` as
Vite's minifier leaves them: a list may carry either spelling. To renew them after a change:

    node frontend/scripts/minify-themes.mjs
"""

import json
from pathlib import Path

from app.core.theme_package import ThemePackage, read_theme, sheet_digest

ROOT = Path(__file__).resolve().parents[2]
BUILT = {path.stem: path for path in sorted((ROOT / "tests/fixtures/themes").glob("*.css"))}
ORDER = "@layer base, components, theme, overrides;\n"
METADATA = {
    name: json.loads((ROOT / f"themes/{name}/theme.json").read_text(encoding="utf-8"))
    for name in BUILT
}
PLAIN = ORDER + "@layer theme {\n  :root {\n    color-scheme: dark; --page: #102030;\n  }\n}\n"


def entry(theme_id: str = "deniz", css: str = PLAIN, **changes) -> dict:
    return {
        "id": theme_id,
        "version": "1.0.0",
        "name": {"tr": "Deniz", "en": "Sea"},
        "style": {"tr": "Açık mavi", "en": "Light blue"},
        "swatches": ["#102030", "#405060", "#708090"],
        "light": False,
        "changes": {"tr": "İlk sürüm.", "en": "First version."},
        "healthos_min": "0.3.0",
        "healthos_max_exclusive": "9.0.0",
        "author": "HealthOS",
        "license": "MIT",
        "sha256": sheet_digest(css),
        "css": css,
    } | changes


def theme(*args, **changes) -> ThemePackage:
    return read_theme(entry(*args, **changes))


def theme_list(*entries: dict) -> bytes:
    return json.dumps({"schema_version": 1, "themes": list(entries)}).encode()


def real_entry(name: str, css: str | None = None) -> dict:
    """One of the project's own themes with its own metadata, minified unless ``css`` is given."""
    return entry(name, css or BUILT[name].read_text(encoding="utf-8"), **METADATA[name])
