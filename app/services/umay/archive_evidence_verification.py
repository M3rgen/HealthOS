"""Verify an owner's delivered witness against the local, original archived version."""

import base64
import binascii
import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from re import fullmatch
from typing import Any
from uuid import UUID

from sqlalchemy import Text, cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.apple.records import body_digest
from app.core.archive_evidence import ArchiveEvidence, DigestDomain
from app.core.config import Settings
from app.core.fit import FIT_EXERCISE, FIT_FILE, FIT_HEART_RATE
from app.core.jsonb import stored_json
from app.core.normalization import payload_hash
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminRawRecord
from app.models.plugin_archive import PluginRecord
from app.models.state import RawHealthData
from app.services.archive import PluginArchiveError, verify_record_digest
from app.services.providers import plugin_archive_bindings
from scripts.verify_package import reproduced_by_respelling

from .archive_cursor import ArchiveRefusal, archive_evidence

_DIRECT = {
    "garmin_account_fields_omitted": ("garmin", GarminRawRecord, payload_hash),
    "apple_file_references_omitted": ("apple", AppleRawRecord, body_digest),
}


class BodyCheck(StrEnum):
    """The stored body against the version digest the witness names."""

    MATCHED = "matched"
    # A backend that respells numbers (jsonb: -0.0, 1e+16) may hold a body that cannot
    # reproduce its writer's digest; the check can then neither confirm nor refute it.
    UNAVAILABLE = "unavailable"
    MISMATCHED = "mismatched"


@dataclass(frozen=True)
class EvidenceCheck:
    """``tag``: the witness authenticates this stored version under these settings."""

    tag: bool
    body: BodyCheck

    @property
    def verified(self) -> bool:
        """An authentic tag over a stored body that reproduces the version digest."""
        return self.tag and self.body is BodyCheck.MATCHED


_REFUSED = EvidenceCheck(tag=False, body=BodyCheck.UNAVAILABLE)


async def verify_archive_evidence(
    session: AsyncSession, settings: Settings, witness: str, *, policy: str
) -> bool:
    """Use the receipt-era settings and the policy from the delivered page, if available."""
    return (await check_archive_evidence(session, settings, witness, policy=policy)).verified


async def check_archive_evidence(
    session: AsyncSession, settings: Settings, witness: str, *, policy: str
) -> EvidenceCheck:
    """The tag and the original-body check of one delivered witness, reported apart."""
    try:
        signer = archive_evidence(settings)
        async with database(session).private_sql(session):
            if policy == "plugin_health_fields_only":
                return await _verify_plugin(session, signer, witness)
            if policy in _DIRECT:
                return await _verify_direct(session, signer, witness, policy)
            if policy in _FIT:
                return await _verify_fit(session, signer, witness, policy)
    except (ArchiveRefusal, TypeError, ValueError, OverflowError, RecursionError):
        return _REFUSED
    return _REFUSED


def verify_selection_tag(
    settings: Settings, plain: str, delivered: str, *, domain: DigestDomain = "set"
) -> bool:
    """P07/P08: whether a tag Umay received is the keyed form of a local plain digest.

    ``plain`` is what the dashboard explanation or the CSV evidence column shows (a set
    digest), a sleep session id's digest (without ``s.``) or a cursor snapshot."""
    try:
        return hmac.compare_digest(delivered, archive_evidence(settings).digest(domain, plain))
    except (ArchiveRefusal, TypeError, ValueError):
        return False


async def check_selection_member(
    session: AsyncSession, settings: Settings, witness: str
) -> EvidenceCheck:
    """A Garmin or Apple member id from a selection reply, checked like its archive witness."""
    for policy, (provider, *_) in _DIRECT.items():
        if witness.startswith(f"raw.{provider}."):
            return await check_archive_evidence(session, settings, witness, policy=policy)
    return _REFUSED


def _body_check(
    canonical_digest: Callable[[Any], str], text: str | None, digest: str, *, respells: bool
) -> BodyCheck:
    def reproduces(candidate: Any) -> bool:
        return hmac.compare_digest(digest, canonical_digest(candidate))

    # Judged from the stored text: a number that only rounds to the writer's double, or a
    # repeated member, is no body the writer produced.
    try:
        body = stored_json(text)
    except (ValueError, RecursionError):
        return BodyCheck.MISMATCHED
    if reproduces(body):
        return BodyCheck.MATCHED
    # Unavailable only where the backend may have respelled the writer's numbers, and only
    # if a respelling reproduces the digest or there are too many numbers to try.
    if respells and reproduced_by_respelling(body, reproduces) is not False:
        return BodyCheck.UNAVAILABLE
    return BodyCheck.MISMATCHED


async def _verify_direct(
    session: AsyncSession, signer: ArchiveEvidence, witness: str, policy: str
) -> EvidenceCheck:
    provider, model, canonical_digest = _DIRECT[policy]
    match = fullmatch(rf"raw\.{provider}\.([1-9][0-9]{{0,18}})\.[0-9a-f]{{64}}", witness)
    if match is None or (identifier := int(match[1])) >= 2**63:
        return _REFUSED
    row = (
        await session.execute(
            select(model.body_sha256, cast(model.body, Text)).where(model.id == identifier)
        )
    ).one_or_none()
    if row is None:
        return _REFUSED
    digest, text = row
    respells = database(session).raw_json_respells_numbers
    return EvidenceCheck(
        tag=hmac.compare_digest(witness, signer.version(provider, "direct", identifier, digest)),
        body=_body_check(canonical_digest, text, digest, respells=respells),
    )


async def _verify_plugin(
    session: AsyncSession, signer: ArchiveEvidence, witness: str
) -> EvidenceCheck:
    match = fullmatch(r"record\.plugin\.([0-9a-f-]{36})\.[0-9a-f]{64}", witness)
    if match is None or str(identifier := UUID(match[1])) != match[1]:
        return _REFUSED
    native = select(PluginRecord.content_hash, cast(PluginRecord.body, Text)).where(
        PluginRecord.id == str(identifier)
    )
    retained = plugin_archive_bindings(None).retained_evidence(identifier)
    found = _REFUSED
    for store, statement in (("native", native), *(("legacy", query) for query in retained)):
        row = (await session.execute(statement)).one_or_none()
        if row is None:
            continue
        digest, text = row
        # A malformed digest is a miss for this store only; the next store is still tried.
        if not isinstance(digest, str) or fullmatch("[0-9a-f]{64}", digest) is None:
            continue
        # The stored digest is authenticated first; the body of that store is checked apart.
        if hmac.compare_digest(witness, signer.version("plugin", store, identifier, digest)):
            # Plugin bodies are JSON text, never respelled: the body matches or it does not.
            try:
                verify_record_digest(stored_json(text), digest)
            except (PluginArchiveError, ValueError, RecursionError):
                if found is _REFUSED:
                    found = EvidenceCheck(tag=True, body=BodyCheck.MISMATCHED)
            else:
                found = EvidenceCheck(tag=True, body=BodyCheck.MATCHED)
    return found


# FIT: a file_id names the imported file's content; a raw witness names one stored FIT record.
_FIT = {
    "fit_file": (FIT_FILE.name,),
    "fit_device_names_keyed": (FIT_EXERCISE.name, FIT_HEART_RATE.name),
}


def _fit_file_content(text: str | None) -> tuple[str, BodyCheck] | None:
    """The stored content digest and whether the stored body still decodes to it."""
    try:
        content = stored_json(text)[FIT_FILE.json_key]
        digest = content["sha256"]
    except (ValueError, RecursionError, TypeError, KeyError):
        return None
    if not isinstance(digest, str) or fullmatch("[0-9a-f]{64}", digest) is None:
        return None
    try:
        data = base64.b64decode(content["body"], validate=True)
    except (ValueError, TypeError, KeyError, binascii.Error):
        return digest, BodyCheck.MISMATCHED
    matched = hmac.compare_digest(digest, hashlib.sha256(data).hexdigest())
    return digest, BodyCheck.MATCHED if matched else BodyCheck.MISMATCHED


async def _verify_fit(
    session: AsyncSession, signer: ArchiveEvidence, witness: str, policy: str
) -> EvidenceCheck:
    match = fullmatch(r"(fit|raw\.google)\.([0-9a-f-]{36})\.[0-9a-f]{64}", witness)
    if match is None or str(identifier := UUID(match[2])) != match[2]:
        return _REFUSED
    content = match[1] == "fit"
    if content and policy != "fit_file":
        return _REFUSED
    row = (
        await session.execute(
            select(
                RawHealthData.data_type,
                RawHealthData.payload_hash,
                cast(RawHealthData.raw_json, Text),
            ).where(RawHealthData.id == identifier)
        )
    ).one_or_none()
    if row is None or row[0] not in _FIT[policy]:
        return _REFUSED
    _, version, text = row
    if content:
        if (stored := _fit_file_content(text)) is None:
            return _REFUSED
        digest, body = stored
        tag = signer.version("fit", "file", identifier, digest)
        return EvidenceCheck(tag=hmac.compare_digest(witness, tag), body=body)
    respells = database(session).raw_json_respells_numbers
    return EvidenceCheck(
        tag=hmac.compare_digest(witness, signer.version("fit", "raw", identifier, version)),
        body=_body_check(payload_hash, text, version, respells=respells),
    )
