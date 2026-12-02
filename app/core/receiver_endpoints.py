"""Exact external HTTPS endpoints shared by grant storage, HTTP admission and ingress."""

import re
from urllib.parse import urlsplit, urlunsplit

from app.core.plugin_paths import validate_hostname

WEBHOOK_PATH = "/webhooks/google-health"
APPLE_RECEIVER_PATH = "/webhooks/apple-health"
CORE_RECEIVER_PATHS = frozenset({WEBHOOK_PATH, APPLE_RECEIVER_PATH})
RECEIVER_PATH = re.compile(r"/webhooks/[a-z][a-z0-9-]{0,62}")


def canonical_receiver_endpoint(value: str, *, path: str) -> str:
    """Canonicalize DNS case and the default port; retain the literal path."""
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
        if (
            value != value.strip()
            or not value.isascii()
            or any(ord(c) <= 32 for c in value)
            or url.scheme != "https"
            or not host
            or url.netloc.lower() != (host if port is None else f"{host}:{port}")
            or "?" in value
            or "#" in value
            or url.path != path
            or not RECEIVER_PATH.fullmatch(path)
            or host.endswith((".localhost", ".local", ".internal"))
            or not re.search("[a-z]", host.rsplit(".", 1)[-1])
            or port == 0
        ):
            raise ValueError
        validate_hostname(host)
        authority = host if port in {None, 443} else f"{host}:{port}"
        return urlunsplit(("https", authority, path, "", ""))
    except ValueError:
        raise ValueError("invalid_receiver_endpoint") from None
