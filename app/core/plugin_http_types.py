"""Value-only HTTP types shared by the host and worker SDK."""

from collections.abc import Mapping
from dataclasses import dataclass


class PluginHttpError(RuntimeError):
    """Only a stable category escapes; no URLs, headers, addresses or body text."""


@dataclass(frozen=True)
class Response:
    status_code: int
    headers: Mapping[str, str]
    body: bytes
