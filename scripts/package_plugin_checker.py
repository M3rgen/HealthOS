"""Build a deterministic, digest-addressed stdlib-only checker application.

Run from a prepared frozen host environment. The artifact contains the exact schemas,
raw-input corpus, SDK contracts and a runtime-only inventory, never candidate code.
"""

import argparse
import base64
import hashlib
import io
import json
import os
import stat
import sys
import zipfile
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.plugin_manifest import (  # noqa: E402
    CHECKER_VERSION,
    read_entry,
    read_index,
    read_manifest,
    runtime_packages,
)
from app.core.plugin_paths import pinned_directory, read_regular_file  # noqa: E402
from app.core.plugin_validation import (  # noqa: E402
    INDEX_BYTES,
    MANIFEST_BYTES,
    PluginValidationError,
)

MODULES = (
    "plugin_sdk",
    "plugin_types",
    "plugin_manifest",
    "plugin_validation",
    "plugin_versions",
    "plugin_paths",
    "plugin_http",
    "receiver_endpoints",
)


def build_checker(destination: Path) -> tuple[Path, str]:
    root = Path(__file__).resolve().parents[1]
    files = {
        f"app/core/{module}.py": (root / "app" / "core" / f"{module}.py").read_bytes()
        for module in MODULES
    }
    files.update(
        {
            "app/__init__.py": b"",
            "app/core/__init__.py": b"",
            "scripts/__init__.py": b"",
            "scripts/package_plugin_checker.py": Path(__file__).read_bytes(),
            "__main__.py": b"from scripts.package_plugin_checker import main\nmain()\n",
            "app/core/runtime-packages.json": json.dumps(
                runtime_packages(), sort_keys=True
            ).encode(),
            "plugin_validation.json": (root / "tests/fixtures/plugin_validation.json").read_bytes(),
        }
    )
    contract = root / "docs/plugins"
    for name in ("manifest.schema.json", "registry-index.schema.json"):
        files[f"app/core/{name}"] = (contract / name).read_bytes()
    for name in (
        "STANDARD.md",
        "examples/manifest.json",
        "examples/manifest-receiver.json",
        "examples/registry-index.json",
    ):
        files[f"docs/plugins/{name}"] = (contract / name).read_bytes()
    payload = io.BytesIO()
    with zipfile.ZipFile(payload, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, content in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content)
    raw = payload.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / f"checker-{digest}.pyz"
    path.write_bytes(raw)
    lock = {
        "checker_version": CHECKER_VERSION,
        "sha256": digest,
        "artifact": path.name,
        "files": {
            name: hashlib.sha256(content).hexdigest() for name, content in sorted(files.items())
        },
    }
    (destination / "checker-lock.json").write_text(
        json.dumps(lock, sort_keys=True, indent=2) + "\n"
    )
    return path, digest


def corpus_bytes() -> bytes:
    if zipfile.is_zipfile(sys.argv[0]):
        with zipfile.ZipFile(sys.argv[0]) as archive:
            return archive.read("plugin_validation.json")
    return (
        Path(__file__).resolve().parents[1] / "tests/fixtures/plugin_validation.json"
    ).read_bytes()


def case_bytes(corpus: dict, case: dict) -> bytes:
    """Expand trusted byte splices without parsing or reserializing candidate input.

    Prefix/suffix counts address the original template's bytes, preserving duplicate
    keys, whitespace, invalid UTF-8 and every other raw-input distinction.
    """
    replacement = base64.b64decode(case["raw_base64"], validate=True)
    if "raw_template" not in case:
        return replacement
    template = base64.b64decode(corpus["raw_templates"][case["raw_template"]], validate=True)
    prefix, suffix = case["prefix_bytes"], case["suffix_bytes"]
    if (
        type(prefix) is not int
        or type(suffix) is not int
        or min(prefix, suffix) < 0
        or prefix + suffix > len(template)
    ):
        raise PluginValidationError("invalid_corpus_splice")
    return template[:prefix] + replacement + (template[-suffix:] if suffix else b"")


def run_corpus() -> int:
    corpus = json.loads(corpus_bytes())  # Trusted artifact member, not candidate input.
    if corpus["corpus_version"] != 3:
        raise PluginValidationError("unsupported_corpus_version")
    count = 0
    for case in corpus["cases"]:
        raw = case_bytes(corpus, case)
        try:
            check(raw, case["kind"], case.get("format", "json"))
            valid = True
        except (ValueError, TypeError):
            valid = False
        if valid != case["valid"]:
            raise PluginValidationError("corpus_mismatch")
        count += 1
    return count


def check(raw: bytes, kind: str, format: str = "json", root: Path | int | None = None) -> None:
    if kind == "manifest":
        read_manifest(raw, format=format, root=root)
    elif kind == "index":
        read_index(raw)
    elif kind == "entry":
        read_entry(raw)
    else:
        raise PluginValidationError("unknown_document_kind")


def check_input(path: Path, kind: str) -> None:
    limit = MANIFEST_BYTES if kind == "manifest" else INDEX_BYTES
    with pinned_directory(path.parent) as parent:
        name = Path(path.name or ".")
        if stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
            with pinned_directory(name, dir_fd=parent) as root:
                raw = read_regular_file(Path("healthos-plugin.toml"), limit, dir_fd=root)
                check(raw, kind, "toml", root)
        else:
            raw = read_regular_file(name, limit, dir_fd=parent)
            check(raw, kind, "toml" if name.suffix == ".toml" else "json")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", nargs="?", type=Path)
    parser.add_argument("--build", type=Path, metavar="DIRECTORY")
    parser.add_argument("--kind", choices=("manifest", "index", "entry"), default="manifest")
    parser.add_argument("--runtime-packages", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    try:
        if args.build:
            _, digest = build_checker(args.build)
            print(json.dumps({"checker_version": CHECKER_VERSION, "sha256": digest}))
        elif args.runtime_packages:
            print(json.dumps(runtime_packages(), sort_keys=True))
        elif args.self_test:
            print(json.dumps({"cases_passed": run_corpus(), "checker_version": CHECKER_VERSION}))
        elif args.path:
            check_input(args.path, args.kind)
            print(json.dumps({"valid": True, "checker_version": CHECKER_VERSION}))
        else:
            parser.error("supply a document or an action")
    except (OSError, ValueError, TypeError):
        print(json.dumps({"valid": False, "error": "plugin_check_failed"}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
