"""Stage or check an operator's exact public webhook routes. Never reload a proxy."""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import yaml

from app.core.plugin_paths import PLUGIN_ID
from app.core.receiver_endpoints import (
    APPLE_RECEIVER_PATH,
    CORE_RECEIVER_PATHS,
    WEBHOOK_PATH,
    canonical_receiver_endpoint,
)


@dataclass(frozen=True)
class Route:
    authority: str
    path: str

    @property
    def hostname(self) -> str:
        return self.authority.partition(":")[0]


def approved_routes(
    google_endpoint: str | None, approved: list, *, apple_endpoint: str | None = None
) -> tuple[Route, ...]:
    """The input is an operator-owned list, separate from plugin manifests and runtime state."""
    if not isinstance(approved, list):
        raise ValueError("expected a list of approved receivers")
    if google_endpoint is None and apple_endpoint is None:
        raise ValueError("set a core webhook endpoint")
    routes = []
    if google_endpoint is not None:
        google = canonical_receiver_endpoint(google_endpoint, path=WEBHOOK_PATH)
        routes.append(Route(urlsplit(google).netloc, WEBHOOK_PATH))
    paths = set(CORE_RECEIVER_PATHS)
    if apple_endpoint is not None:
        apple = canonical_receiver_endpoint(apple_endpoint, path=APPLE_RECEIVER_PATH)
        routes.append(Route(urlsplit(apple).netloc, APPLE_RECEIVER_PATH))
    handlers = set()
    for record in approved:
        if (
            not isinstance(record, dict)
            or set(record) != {"plugin_id", "handler", "endpoint", "path"}
            or not all(isinstance(v, str) for v in record.values())
        ):
            raise ValueError("invalid approved receiver fields")
        identity = (record["plugin_id"], record["handler"])
        path = record["path"]
        if (
            not PLUGIN_ID.fullmatch(identity[0])
            or not re.fullmatch(r"[a-z][a-z0-9_]{0,47}", identity[1])
            or identity in handlers
            or path in paths
            or identity[0] == "m3rgen.apple"
        ):
            raise ValueError("invalid or conflicting approved receiver")
        endpoint = canonical_receiver_endpoint(record["endpoint"], path=path)
        routes.append(Route(urlsplit(endpoint).netloc, path))
        paths.add(path)
        handlers.add(identity)
    return tuple(sorted(routes, key=lambda r: (r.path != WEBHOOK_PATH, r.authority, r.path)))


CADDY_TEMPLATE = (Route("{$WEBHOOK_HOST}", WEBHOOK_PATH),)
CF_TEMPLATE = (Route("${CLOUDFLARE_WEBHOOK_HOSTNAME}", WEBHOOK_PATH),)
TUNNEL = "${CLOUDFLARE_TUNNEL_ID}"
CREDENTIALS = "${CLOUDFLARED_CREDENTIALS_FILE}"
PORT = "${APP_PORT}"


def render_caddy(routes: tuple[Route, ...]) -> str:
    # External HTTPS authorities may use a mapped port. Caddy always listens on the
    # existing container port 443. Host matching alone would ignore the incoming port.
    hosts = ", ".join(sorted({route.hostname for route in routes}))
    lines = ["{", "\tauto_https disable_redirects", "}", "", f"{hosts} {{"]
    for index, route in enumerate(routes):
        port = route.authority.partition(":")[2]
        port_pattern = f":{port}" if port else "(:443)?"
        matcher = "@google_health_webhook" if route.path == WEBHOOK_PATH else f"@receiver_{index}"
        lines += [
            f"\t{matcher} {{",
            f"\t\thost {route.hostname}",
            "\t\tmethod POST",
            f"\t\tpath {route.path}",
            f"\t\tvars {{http.request.orig_uri}} {route.path}",
            f"\t\tvars_regexp {{http.request.hostport}} ^[^:]+{port_pattern}$",
            "\t}",
            f"\thandle {matcher} {{",
            "\t\treverse_proxy app:8000",
            "\t}",
        ]
    lines += [
        "\thandle {",
        "\t\trespond 404",
        "\t}",
        "}",
        "",
        "https://, http:// {",
        "\trespond 404",
        "}",
        "",
    ]
    return "\n".join(lines)


def tunnel_config(
    routes: tuple[Route, ...], tunnel: str, credentials: str, port: int | str
) -> dict:
    return {
        "tunnel": tunnel,
        "credentials-file": credentials,
        "ingress": [
            *(
                {
                    "hostname": route.hostname,
                    "path": "^" + re.escape(route.path).replace(r"\-", "-") + "$",
                    "service": f"http://127.0.0.1:{port}",
                }
                for route in routes
            ),
            {"service": "http_status:404"},
        ],
    }


def check_caddy_routes(text: str, routes: tuple[Route, ...] = CADDY_TEMPLATE) -> list[str]:
    """Compare the whole routing program (including order, upstream and final deny)."""

    def tokens(program: str) -> list[list[str]]:
        result = []
        names: dict[str, str] = {}
        for line in program.splitlines():
            code = re.split(r"(?:^|\s)#", line, maxsplit=1)[0]
            words = []
            for raw in code.split():
                word = raw[1:-1] if raw.startswith('"') and raw.endswith('"') else raw
                if any(c in word for c in ("'", '"', "\\", "#", "`")):
                    raise ValueError("unsupported Caddy token")
                words.append(word)
            if not words:
                continue
            for i, word in enumerate(words):
                if word.startswith("@"):
                    words[i] = names.setdefault(word, f"@{len(names)}")
            result.append(words)
        return result

    try:
        if tokens(text) == tokens(render_caddy(routes)):
            return []
    except ValueError:
        pass
    return ["Caddy rules differ from the exact approved HTTPS POST routes or their final deny"]


class UniqueYaml(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        mapping = super().construct_mapping(node, deep)
        if len(mapping) != len(node.value):
            raise ValueError("duplicate YAML field")
        return mapping


def check_tunnel_routes(text: str, expected: dict) -> list[str]:
    try:
        if yaml.load(text, Loader=UniqueYaml) == expected:
            return []
    except (yaml.YAMLError, ValueError):
        pass
    return ["cloudflared config differs from the approved routes, loopback upstream or final deny"]


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("proxy", choices=["caddy", "cloudflared"])
    p.add_argument("--google-endpoint", help="stage the configured Google endpoint")
    p.add_argument("--apple-endpoint", help="explicitly stage the configured core Apple endpoint")
    p.add_argument("--approved", type=Path, help="operator-owned JSON list; defaults to empty")
    p.add_argument("--file", type=Path, required=True, help="staging destination or file to check")
    p.add_argument("--check", action="store_true", help="verify the complete staged configuration")
    p.add_argument("--tunnel-id", type=UUID)
    p.add_argument("--credentials-file", type=Path)
    p.add_argument("--app-port", type=int, default=8000)
    return p.parse_args()


def main() -> int:
    args = parse_args()
    try:
        approved = json.loads(args.approved.read_bytes()) if args.approved else []
        routes = approved_routes(args.google_endpoint, approved, apple_endpoint=args.apple_endpoint)
        if args.proxy == "caddy":
            content = render_caddy(routes)
            errors = check_caddy_routes(args.file.read_text(), routes) if args.check else []
        else:
            if not (
                args.tunnel_id
                and args.credentials_file
                and args.credentials_file.is_absolute()
                and 0 < args.app_port <= 65535
            ):
                raise ValueError("set a tunnel ID, absolute credentials file and valid app port")
            cfg = tunnel_config(
                routes, str(args.tunnel_id), str(args.credentials_file), args.app_port
            )
            content = yaml.safe_dump(cfg, sort_keys=False)
            errors = check_tunnel_routes(args.file.read_text(), cfg) if args.check else []
        if errors:
            raise ValueError("staged configuration differs from approved routes")
        if not args.check:
            with args.file.open("x", encoding="utf-8") as output:
                output.write(content)
    except (OSError, ValueError):
        print("Ingress validation failed. Check the inputs and use a new file for staging.")
        return 1
    print(
        "Approved ingress configuration verified."
        if args.check
        else "Ingress configuration staged."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
