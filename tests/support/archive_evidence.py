"""Independent expected tags for invented bounded archive fixtures."""

import hashlib
import hmac
import json
import os

from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.services.umay.archive_cursor import _development_material


def oracle_material(settings):
    return (
        settings.app_ui_token.encode("utf-8")
        if settings.app_ui_token
        else _development_material(os.getpid())
    )


def oracle_mac(message, settings=None):
    settings = settings or get_settings()
    url = make_url(settings.database_url)
    namespace = hashlib.sha256(
        json.dumps(
            [url.get_backend_name(), url.host, url.port, url.database],
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).digest()
    extracted = hmac.digest(namespace, oracle_material(settings), "sha256")
    expanded = hmac.digest(extracted, b"healthos/umay/archive-evidence/1\x01", "sha256")
    return hmac.digest(expanded, message, "sha256").hex()


def protected_witness(provider, store, identifier, digest, *, settings=None):
    message = b"\x00".join(
        segment.encode("ascii") for segment in ("version", provider, store, str(identifier), digest)
    )
    public = "record.plugin" if provider == "plugin" else f"raw.{provider}"
    return f"{public}.{identifier}.{oracle_mac(message, settings)}"


def opaque_label(domain, value, *, settings=None):
    return f"{domain}-{oracle_mac(domain.encode() + bytes(1) + value.encode(), settings)}"


def fit_witness(store, identifier, digest, *, settings=None):
    """A FIT file_id (``file``: content digest) or a FIT raw record's protected witness."""
    message = b"\x00".join(
        segment.encode("ascii") for segment in ("version", "fit", store, str(identifier), digest)
    )
    public = "fit" if store == "file" else "raw.google"
    return f"{public}.{identifier}.{oracle_mac(message, settings)}"


def selection_tag(domain, plain, *, settings=None):
    """P07/P08: the keyed tag Umay receives for a plain set digest, session or cursor digest."""
    return oracle_mac(b"digest\x00" + domain.encode("ascii") + b"\x00" + plain.encode(), settings)
