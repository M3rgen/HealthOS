"""Installation-keyed names for the private parts of bounded archive views."""

import hmac
from dataclasses import dataclass, field
from re import fullmatch
from typing import Literal
from uuid import UUID

type LabelDomain = Literal["kind", "channel"]
# A FIT device name (``fit.``/``garmin.fit.`` + an unkeyed hash of manufacturer, product and
# serial) is replaced by its keyed label, so a delivered record cannot confirm a guessed serial.
type KeyedLabel = LabelDomain | Literal["device"]
# P07/P08: a plain SHA-256 that Umay would otherwise receive (a selection set digest, a sleep
# session id's digest, an interpretation cursor's snapshot) leaves as a keyed tag of the same
# length, so equal sets still compare equal but no guess can be tested against it.
type DigestDomain = Literal["set", "session", "cursor"]
_DIGEST_DOMAINS = frozenset(("set", "session", "cursor"))
# FIT stores: the imported file's content digest, or one raw FIT record's version digest.
_FIT_PREFIXES = {"file": "fit", "raw": "raw.google"}
# The largest direct Garmin/Apple row id a witness names (a positive signed 64-bit integer). The
# Umay selection form table (umay/selection_witness) applies the same bound before signing.
MIN_DIRECT_ID, MAX_DIRECT_ID = 1, 2**63 - 1


def direct_identifier(identifier: object) -> bool:
    return type(identifier) is int and MIN_DIRECT_ID <= identifier <= MAX_DIRECT_ID


@dataclass(frozen=True)
class ArchiveEvidence:
    key: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.key) is not bytes or len(self.key) != 32:
            raise ValueError("Invalid archive evidence material")

    def version(self, provider: str, store: str, identifier: int | UUID, digest: str) -> str:
        if fullmatch("[0-9a-f]{64}", digest) is None:
            raise ValueError("Invalid archive evidence digest")
        if provider in ("garmin", "apple") and store == "direct":
            if not direct_identifier(identifier):
                raise ValueError("Invalid direct archive identifier")
            prefix = f"raw.{provider}"
        elif (
            provider == "plugin" and store in ("native", "legacy") and isinstance(identifier, UUID)
        ):
            prefix = "record.plugin"
        elif provider == "fit" and store in _FIT_PREFIXES and isinstance(identifier, UUID):
            prefix = _FIT_PREFIXES[store]
        else:
            raise ValueError("Invalid archive evidence identity")
        message = f"version\0{provider}\0{store}\0{identifier}\0{digest}".encode("ascii")
        return f"{prefix}.{identifier}.{self._mac(message)}"

    def label(self, domain: KeyedLabel, value: str) -> str:
        message = self.label_domain(domain) + value.encode("utf-8")
        return f"{domain}-{self._mac(message)}"

    def digest(self, domain: DigestDomain, plain: str) -> str:
        """64 lowercase hex: HMAC over ``digest\\0<domain>\\0<plain hex>``."""
        if domain not in _DIGEST_DOMAINS or fullmatch("[0-9a-f]{64}", plain) is None:
            raise ValueError("Invalid archive evidence digest")
        return self._mac(f"digest\0{domain}\0{plain}".encode("ascii"))

    def sleep_choice(self, local: str) -> str:
        if not isinstance(local, str) or fullmatch(r"sleep\.[0-9a-f]{32}", local) is None:
            raise ValueError("Invalid sleep choice")
        return "sleep." + self._mac(b"digest\x00sleep-choice\x00" + local[6:].encode("ascii"))[:32]

    @staticmethod
    def label_domain(domain: KeyedLabel) -> bytes:
        return domain.encode("ascii") + b"\0"

    def _mac(self, message: bytes) -> str:
        return hmac.digest(self.key, message, "sha256").hex()
