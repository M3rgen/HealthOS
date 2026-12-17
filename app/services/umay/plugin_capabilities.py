"""Public descriptor-only document exchanged by the configured bridge and the app."""

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any

MAX_CATALOG_BYTES = 4 * 1024 * 1024
EMPTY: dict[str, list] = {"owners": [], "tools": [], "sources": []}
PLUGIN = re.compile(r"(?!.*--)[a-z][a-z0-9-]{0,14}[a-z0-9]\.[a-z][a-z0-9-]{0,14}[a-z0-9]")
LOCAL = re.compile(r"[a-z][a-z0-9_]{0,47}")
APPLE_ARCHIVE_DEFINITION = (
    "When Apple Health is selected, daily can use built-in Apple readings with source "
    "HEALTH_KIT and provider APPLE. For eligible measurements with the same source code, Google's "
    "relay takes precedence and Apple's readings fill gaps. Apple HRV is SDNN. Selecting "
    "Apple changes the selection_key in daily and adds Apple streams and selected evidence "
    "to source-daily/15. Baseline, analyze and relationship include selected Apple evidence "
    "when available, and their explicit streams basis can return separate Apple series. "
    "Explicit sleep with basis=selected can return qualified direct Apple main and additional "
    "intervals when Apple wins. Default sleep reads the Google timelines. "
    "Live plugin winners have no cached core evidence. The device "
    "list includes archived Apple sources even when Apple Health is deselected, and one "
    "matched device can list both GOOGLE and APPLE providers. Bounded archive pages list "
    "direct Apple exports and HAE records independently of Apple selection, alongside Google "
    "records including relays, Garmin Connect, imported FIT, manual entries, synthetic sample "
    "projections and the permitted fields of persisted plugin records. Apple file names and "
    "paths stay "
    "local. Filtered records carry a payload policy and their transfer digest covers "
    "permitted bytes. Their evidence_id ends in an installation-keyed tag, not the stored "
    "digest. An export record with more than 512 reference occurrences, a reference longer "
    "than 640 UTF-8 bytes or a type or kind revealing a reference refuses its whole page and "
    "inventory with archive_record_unavailable."
)
SOURCE_DEFINITIONS = {
    "projection": (
        "Use the returned source and definition to distinguish direct measurements from "
        "relayed copies. Count alternatives once. HRV RMSSD and SDNN are separate measurements "
        "in milliseconds and must not be combined."
    ),
}


def encoded(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    ).encode()


def check_catalog(value: Any) -> dict:
    if not isinstance(value, dict) or value.keys() != {"owners", "tools", "sources"}:
        raise ValueError("invalid_plugin_catalog")
    owners, tools, sources = value["owners"], value["tools"], value["sources"]
    if (
        not isinstance(owners, list)
        or len(owners) > 1024
        or not isinstance(tools, list)
        or len(tools) > 128
        or not isinstance(sources, list)
    ):
        raise ValueError("invalid_plugin_catalog")
    ids = set()
    for pair in owners:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not isinstance(pair[0], str)
            or not PLUGIN.fullmatch(pair[0])
            or pair[0] in ids
            or not isinstance(pair[1], str)
            or not re.fullmatch(r"[0-9A-Za-z.+-]{1,127}", pair[1])
        ):
            raise ValueError("invalid_plugin_catalog")
        ids.add(pair[0])
    if (
        any(not isinstance(s, str) or s not in SOURCE_DEFINITIONS for s in sources)
        or len(sources) != len(set(sources))
        or (sources and not owners)
    ):
        raise ValueError("invalid_plugin_catalog")
    prefixes = ["plg_" + k.replace("-", "_").replace(".", "__") + "_" for k in ids]
    names = set()
    for tool in tools:
        if not isinstance(tool, dict) or tool.keys() != {
            "name",
            "description",
            "inputSchema",
            "effect",
        }:
            raise ValueError("invalid_plugin_catalog")
        n = tool["name"]
        if (
            not isinstance(n, str)
            or len(n) > 64
            or n in names
            or not any(n.startswith(p) and LOCAL.fullmatch(n[len(p) :]) for p in prefixes)
            or tool["effect"] not in ("read", "write")
            or not isinstance(tool["description"], str)
            or not isinstance(tool["inputSchema"], dict)
            or tool["inputSchema"].get("type") != "object"
        ):
            raise ValueError("invalid_plugin_catalog")
        names.add(n)
    if len(encoded(value)) > MAX_CATALOG_BYTES:
        raise ValueError("invalid_plugin_catalog")
    return value


def catalog_digest(value: dict) -> str:
    return hashlib.sha256(encoded(check_catalog(value))).hexdigest()


def unique_fields(pairs: list[tuple[str, Any]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("invalid_plugin_catalog")
    return result


def configured_catalog() -> dict:
    path = os.getenv("HEALTHOS_UMAY_PLUGIN_CATALOG")
    if not path:
        return check_catalog(dict(owners=[], tools=[], sources=[]))
    if not Path(path).is_absolute():
        raise ValueError("invalid_plugin_catalog")
    # Where POSIX file ownership cannot be verified, the operator pins the exact file bytes.
    restricted = hasattr(os, "geteuid") and hasattr(os, "O_NOFOLLOW")
    pin = os.getenv("HEALTHOS_UMAY_PLUGIN_CATALOG_SHA256", "")
    if (pin or not restricted) and not re.fullmatch(r"[0-9a-f]{64}", pin):
        raise ValueError("invalid_plugin_catalog")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or restricted
            and (info.st_mode & 0o022 or info.st_uid not in (0, os.geteuid()))
        ):
            raise ValueError("invalid_plugin_catalog")
        raw = file.read(MAX_CATALOG_BYTES + 1)
    if len(raw) > MAX_CATALOG_BYTES or (pin and hashlib.sha256(raw).hexdigest() != pin):
        raise ValueError("invalid_plugin_catalog")
    return check_catalog(json.loads(raw, object_pairs_hook=unique_fields))


def thread_tools(health_tool: dict, catalog: dict) -> list[dict]:
    check_catalog(catalog)
    health = dict(health_tool)
    if catalog["sources"]:
        health["description"] += " " + " ".join(SOURCE_DEFINITIONS[s] for s in catalog["sources"])
    return [
        health,
        *[
            {"type": "function", **{k: v for k, v in t.items() if k != "effect"}}
            for t in catalog["tools"]
        ],
    ]
