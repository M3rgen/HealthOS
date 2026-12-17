"""Scan known credentials as raw bytes, standard and URL-safe base64 (padded or
unpadded, all three alignments), lower and upper hex, and JSON-escaped bytes.
Also inspect decoded JSON strings, including one nested serialization and
UTF-8/16/32 JSON. Compressed or encrypted payloads cannot be inspected.
"""

import base64
import codecs
import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from app.core.config import Settings, database_password
from app.services.operations import read_source_bearers

_SPECIAL = re.compile(rb'["\\\x00-\x1f]')
_ESCAPE = re.compile(rb'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})')
_HIGH_SURROGATE = re.compile(rb"\\u[dD][89aAbB][0-9a-fA-F]{2}")
_BASE64 = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
_AUTH_SCHEMES = {"basic", "bearer"}
_MIN_SECRET_BYTES = 12
_CONFIG_VALUES = (
    "app_ui_token",
    "codex_bridge_token",
    "database_url",
    "google_client_id",
    "google_client_secret",
    "google_refresh_token",
    "google_token_encryption_key",
    "google_token_encryption_keys_old",
    "google_health_webhook_authorization",
)


@dataclass(frozen=True, slots=True)
class ExportSecrets:
    """Credentials already available to the caller, including any loaded provider tokens."""

    values: tuple[str, ...] = field(default=(), repr=False)
    too_short: tuple[str, ...] = ()

    @classmethod
    def from_settings(
        cls, settings: Settings, loaded: Iterable[str] = (), *, bound_password: str | None = None
    ) -> "ExportSecrets":
        configured = (
            (name, value)
            for name in _CONFIG_VALUES
            for value in _configuration_values(settings, name)
            if value and value != "CHANGE_ME"
        )
        read_sources = (
            ("healthos_plugin_secrets_dir", f"Bearer {value}")
            for value in read_source_bearers(settings.healthos_plugin_secrets_dir)
        )
        values = list(loaded)
        too_short = set()
        for name, value in (*configured, ("database_url", bound_password), *read_sources):
            if value:
                if _credential_parts(value):
                    values.append(value)
                else:
                    too_short.add(name)
        return cls(tuple(values), tuple(sorted(too_short)))


def _configuration_values(settings: Settings, name: str) -> Iterable[str | None]:
    value = getattr(settings, name)
    if name == "database_url":
        yield database_password(value)
    elif isinstance(value, list):
        yield from value
    else:
        yield value


def _credential_parts(value: str) -> tuple[str, ...]:
    scheme, _, credential = value.strip().partition(" ")
    credential = credential.strip() if scheme.lower() in _AUTH_SCHEMES else ""
    if len((credential or value).encode()) < _MIN_SECRET_BYTES:
        return ()
    return (value, credential) if credential else (value,)


def _aligned_base64(value: bytes, alphabet: bytes, alignment: int) -> tuple[bytes, int]:
    encoded = base64.b64encode(b"\0" * alignment + value)
    start, stop = 8 * alignment, 8 * (alignment + len(value))
    first, last = start // 6, (stop - 1) // 6
    translated = encoded.translate(bytes.maketrans(b"+/", alphabet[-2:]))
    pattern = []
    for index in range(first, last + 1):
        sextet = alphabet.index(translated[index])
        left = max(0, start - 6 * index)
        right = max(0, 6 * (index + 1) - stop)
        mask = (63 >> left) & (63 << right)
        if mask == 63:
            pattern.append(re.escape(alphabet[sextet : sextet + 1]))
        else:
            choices = bytes(byte for i, byte in enumerate(alphabet) if i & mask == sextet & mask)
            pattern.append(b"[" + re.escape(choices) + b"]")
    # Padding is optional and a complete encoded value is also a prefix of its padded form.
    return b"".join(pattern), last - first + 1


def _patterns(value: str) -> Iterable[tuple[bytes, int]]:
    raw = value.encode()
    literals = {
        raw,
        raw.hex().encode(),
        raw.hex().upper().encode(),
        json.dumps(value, ensure_ascii=True)[1:-1].encode(),
        json.dumps(value, ensure_ascii=False)[1:-1].encode(),
    }
    yield from ((re.escape(item), len(item)) for item in literals)
    for alphabet in (_BASE64 + b"+/", _BASE64 + b"-_"):
        for alignment in range(3):
            yield _aligned_base64(raw, alphabet, alignment)


class CredentialMatch(ValueError):
    def __init__(self, table: str) -> None:
        super().__init__(f"credential_match / kimlik_bilgisi_eşleşmesi | {table} | count=1")


class CredentialScanner:
    def __init__(self, secrets: ExportSecrets) -> None:
        patterns = {
            entry
            for value in secrets.values
            for part in _credential_parts(value)
            for entry in _patterns(part)
        }
        self.pattern = re.compile(b"|".join(sorted({p for p, _ in patterns}))) if patterns else None
        self.overlap = max((size for _, size in patterns), default=1) - 1

    def stream(self, table: str) -> "_Scan":
        return _Scan(self, table)


class _Scan:
    """Scan raw bytes and decoded JSON strings using bounded carry at each boundary."""

    def __init__(self, scanner: CredentialScanner, table: str) -> None:
        self.scanner = scanner
        self.table = table
        self.raw = b""
        self.transcoded = b""
        self.decoder: codecs.IncrementalDecoder | None = None
        self.detect: bytes | None = b""
        self.strings = _JsonStrings(self._match)

    def _match(self, tail: bytes, chunk: bytes) -> bytes:
        pattern = self.scanner.pattern
        if pattern is None:
            return b""
        overlap = self.scanner.overlap
        if (tail and pattern.search(tail + chunk[:overlap])) or pattern.search(chunk):
            raise CredentialMatch(self.table)
        if not overlap:
            return b""
        return chunk[-overlap:] if len(chunk) >= overlap else (tail + chunk)[-overlap:]

    def feed(self, chunk: bytes, *, final: bool = False) -> None:
        self.raw = self._match(self.raw, chunk)
        if self.detect is not None:
            chunk = self.detect + chunk
            if len(chunk) < 4 and not final:
                self.detect = chunk
                return
            encoding = json.detect_encoding(chunk)
            self.detect = None
            if encoding != "utf-8":
                self.decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        if self.decoder is not None:
            chunk = self.decoder.decode(chunk, final=final).encode()
            self.transcoded = self._match(self.transcoded, chunk)
        self.strings.feed(chunk, final=final)


class _JsonStrings:
    def __init__(self, match: Callable[[bytes, bytes], bytes], *, nested: bool = True) -> None:
        self.match = match
        self.decoded = b""
        self.pending = b""
        self.quoted = False
        self.nested = _JsonStrings(match, nested=False) if nested else None

    def _decode(self, chunk: bytes) -> None:
        self.decoded = self.match(self.decoded, chunk)
        if self.nested is not None:
            self.nested.feed(chunk, final=False)

    def _end_string(self) -> None:
        self.decoded = b""
        if self.nested is not None:
            self.nested.feed(b"", final=True)
            self.nested = _JsonStrings(self.match, nested=False)

    def feed(self, chunk: bytes, *, final: bool) -> None:
        data, self.pending = self.pending + chunk, b""
        pos = 0
        while pos < len(data):
            special = _SPECIAL.search(data, pos)
            end = special.start() if special else len(data)
            if self.quoted and end > pos:
                self._decode(data[pos:end])
            if special is None:
                break
            pos = special.end()
            if special.group() == b'"':
                self.quoted = not self.quoted
                self._end_string()
            elif self.quoted and special.group() == b"\\":
                pos = self._escape(data, end, final=final)
            elif self.quoted:
                self.quoted = False
                self._end_string()
        if final:
            self._end_string()

    def _escape(self, data: bytes, start: int, *, final: bool) -> int:
        end = start + (6 if data[start + 1 : start + 2] == b"u" else 2)
        if _HIGH_SURROGATE.fullmatch(data[start:end]):
            end += 6
        if end > len(data) and not final:
            self.pending = data[start:]
            return len(data)
        match = _ESCAPE.match(data, start)
        if match is None:
            self.quoted = False
            self._end_string()
            return start + 1
        second = _ESCAPE.match(data, match.end()) if end > match.end() else None
        stop = second.end() if second else match.end()
        decoded = json.loads(b'"' + data[start:stop] + b'"').encode(errors="replace")
        self._decode(decoded)
        return stop
