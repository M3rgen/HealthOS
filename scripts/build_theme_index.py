#!/usr/bin/env python3
"""Build ``themes.json``, the list HealthOS installs themes from (docs/plugins/THEMES.md).

    python scripts/build_theme_index.py THEMES OUTPUT [--sheets DIRECTORY]

``THEMES`` holds one folder per theme with ``theme.json``, the entry without ``id``, ``sha256`` and
``css``. The stylesheet is ``theme.css`` beside it or, with ``--sheets``, the one
``theme-<id>-<hash>.css`` in another directory, named as a bundler names its files; the frontend
build of HealthOS itself makes no theme sheets. Every folder is listed or
the build fails with every problem of every theme, and the server's own checks decide what may be
listed. The same input always gives the same bytes. Nothing is sent anywhere.
"""

from __future__ import annotations

import argparse
import os
import re
import stat
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.theme_package import (  # noqa: E402
    KEYS,
    LIST_BYTES,
    MAX_THEMES,
    RuleBroken,
    ThemePackage,
    decode,
    read_list,
    read_theme,
    require_css,
    sheet_digest,
    write_list,
)
from app.core.theme_sheet import SHEET_BYTES  # noqa: E402

COMPUTED = frozenset({"id", "sha256", "css"})
METADATA_BYTES = 16 * 1024


class BuildError(ValueError):
    """What stands in the way, one line for each problem."""

    def __init__(self, *lines: str):
        super().__init__("\n".join(lines))
        self.lines = lines


def sheet_file(folder: Path, sheets: Path | None) -> Path:
    if sheets is None:
        return folder / "theme.css"
    name = re.compile(rf"theme-{re.escape(folder.name)}-[A-Za-z0-9_-]{{8}}\.css")
    found = [path for path in sheets.iterdir() if name.fullmatch(path.name)]
    if len(found) != 1:
        raise BuildError(f"{folder.name}: expected one built sheet, found {len(found)}")
    return found[0]


def read_input(path: Path, limit: int, too_large: RuleBroken, theme_id: str) -> bytes:
    """Read at most the limit plus one byte, even if the open file grows."""
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise BuildError(f"{theme_id}: {path.name} must be a regular file")
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise BuildError(f"{theme_id}: {path.name} must be a regular file")
            if info.st_size > limit:
                raise too_large
            data = bytearray()
            while len(data) <= limit and (chunk := stream.read1(limit + 1 - len(data))):
                data.extend(chunk)
    except OSError:
        raise BuildError(f"{theme_id}: cannot read {path.name}") from None
    if len(data) > limit:
        raise too_large
    return bytes(data)


def package(folder: Path, sheets: Path | None) -> ThemePackage:
    if folder.is_symlink():
        raise BuildError(f"{folder.name}: the theme folder must not be a symbolic link")
    metadata = decode(
        read_input(
            folder / "theme.json",
            METADATA_BYTES,
            RuleBroken("package", field="file size"),
            folder.name,
        ),
        METADATA_BYTES,
    )
    try:
        sheet = sheet_file(folder, sheets)
        css = read_input(sheet, SHEET_BYTES, RuleBroken("size"), folder.name).decode("utf-8")
    except UnicodeDecodeError:
        raise BuildError(f"{folder.name}: the sheet is not UTF-8") from None
    if not isinstance(metadata, dict) or set(metadata) != KEYS - COMPUTED:
        raise BuildError(f"{folder.name}: theme.json needs exactly {sorted(KEYS - COMPUTED)}")
    entry = {**metadata, "id": folder.name, "sha256": sheet_digest(css), "css": css}
    problems: list[str] = []
    light, name = metadata["light"] is True, metadata["name"]
    names = map(str, name.values()) if isinstance(name, dict) else ()
    for check in (lambda: require_css(css, light=light, names=names), lambda: read_theme(entry)):
        try:
            check()
        except RuleBroken as error:
            problems += [f"{folder.name}: {each.sentence}" for each in error.all]
    if problems:
        raise BuildError(*dict.fromkeys(problems))
    return read_theme(entry)


def build(source: Path, sheets: Path | None = None) -> bytes:
    folders = sorted(path for path in source.iterdir() if path.is_dir())
    if not folders:
        raise BuildError("no theme folders")
    if len(folders) > MAX_THEMES:
        raise BuildError(f"too many themes: found {len(folders)}, the limit is {MAX_THEMES}")
    themes: list[ThemePackage] = []
    problems: list[str] = []
    for folder in folders:
        try:
            themes.append(package(folder, sheets))
        except RuleBroken as error:
            problems.append(f"{folder.name}: {error.sentence}")
        except BuildError as error:
            problems += error.lines
    if problems:
        raise BuildError(*problems)
    raw = write_list(themes)
    if len(raw) > LIST_BYTES:
        raise BuildError("the list is larger than a server reads")
    read_list(raw)  # The exact bytes, read back as a server reads them.
    return raw


def publish(output: Path, raw: bytes) -> None:
    """Complete and flush the new list before atomically replacing the old one."""
    try:
        mode = output.lstat().st_mode
    except FileNotFoundError:
        mode = 0
    with TemporaryDirectory(prefix=".theme-index-", dir=output.parent) as folder:
        temporary = Path(folder) / output.name
        with temporary.open("wb") as stream:
            stream.write(raw)
            stream.flush()
            if stat.S_ISREG(mode):
                temporary.chmod(stat.S_IMODE(mode))
            os.fsync(stream.fileno())
        temporary.replace(output)


def main() -> int:
    parser = argparse.ArgumentParser(description="Build themes.json from finished theme sheets.")
    parser.add_argument("source", type=Path, metavar="THEMES")
    parser.add_argument("output", type=Path, metavar="OUTPUT")
    parser.add_argument(
        "--sheets",
        type=Path,
        metavar="DIRECTORY",
        help="take theme-<id>-<hash>.css from here instead of theme.css beside theme.json",
    )
    args = parser.parse_args()
    try:
        raw = build(args.source, args.sheets)
        publish(args.output, raw)
    except BuildError as error:
        for line in str(error).splitlines():
            print(f"build_theme_index: {line}", file=sys.stderr)
        return 1
    except OSError as error:
        name = f"{Path(error.filename).name}: " if error.filename else ""
        print(f"build_theme_index: {name}{error.strerror or 'I/O error'}", file=sys.stderr)
        return 1
    for theme in read_list(raw):
        print(f"{theme.id} {theme.version} {theme.sha256}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
