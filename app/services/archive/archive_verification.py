"""Archive verification use case shared by command entry points."""

from collections import Counter

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.fit import FIT_FILE, FIT_NORMALIZED, fit_body_shaped, fit_reserved
from app.core.jsonb import readable, stored_body
from app.db.dialect import database
from app.models.state import RawHealthData, SyncState

from .provider_verification import FamilyChecks, verify_providers

# The FIT-reserved names FIT import writes; any other name of the namespace is counted as one.
_FIT_WRITTEN = (FIT_FILE.name, *FIT_NORMALIZED)
_FIT_OTHER = "other"


def _fit_name(data_type: str) -> str | None:
    """The count a current row adds to the FIT-name diagnosis (fit_unshaped_notes), if any."""
    if not fit_reserved(data_type):
        return None
    return data_type if data_type in _FIT_WRITTEN else _FIT_OTHER


def fit_unshaped_notes(counts: Counter[str]) -> list[str]:
    """Read-only diagnosis: rows stored under a FIT-reserved name without the FIT body shape.

    The count says only that a row lacks the structure FIT import writes (fit_body_shaped). A
    name once configured as an extra data type (refused since) is one possible cause, not the
    only one, and whether a row is usable evidence stays the question of the checks that decide
    it. Only counts and the reserved names FIT import writes are printed: never a row id, a value
    or another configured name. Nothing is changed and the exit code is not affected.
    """
    notes = []
    for name in (*_FIT_WRITTEN, _FIT_OTHER):
        if not (count := counts[name]):
            continue
        if name == _FIT_OTHER:
            where = (
                "under another name of the FIT namespace (garmin-fit, garmin-fit-*)",
                "FIT ad alanının başka bir adı altında (garmin-fit, garmin-fit-*)",
            )
        else:
            where = (f"under the FIT-reserved type {name}", f"FIT'e ayrılmış {name} türünde")
        notes.append(
            f"raw records {where[0]} without the expected FIT structure: {count}; they remain "
            f"unchanged in the archive / {where[1]} beklenen FIT yapısı olmadan saklanmış ham "
            f"kayıt: {count}; arşivde değişmeden kalırlar"
        )
    return notes


async def verify_archive(
    session: AsyncSession, *, provider_counts: dict[str, FamilyChecks] | None = None
):
    from app.services.identities import identity_tables_missing, verify_identities

    from .civil_index_verification import verify_civil_index
    from .manual_flags import flag_schema_errors
    from .raw_history_verification import (
        REFUSAL_LINES,
        VERIFIED,
        judge_body,
        verify_guards,
        verify_versions,
    )
    from .responses import verify_responses

    errors = []
    count = 0
    if await identity_tables_missing(session):
        # An older schema: say so instead of failing on the first missing table.
        _, identity_errors, notes = await verify_identities(session)
        return 0, 0, 0, 0, identity_errors, notes, []
    if old_schema := await flag_schema_errors(session):  # not at 20261024_0014 yet
        return 0, 0, 0, 0, old_schema, [], []
    # First: a missing or disabled guard means deletes could go through unnoticed.
    errors.extend(await verify_guards(session))
    # Then the civil-day index the daily readers trust, against the raw rows (0063).
    errors.extend(await verify_civil_index(session))
    # The stored text, judged exactly (stored_body): a decoded float would round away a digit.
    rows = await session.stream(
        select(
            RawHealthData.data_type,
            RawHealthData.google_data_point_id,
            database(session).retained_text(RawHealthData.raw_json),
            RawHealthData.payload_hash,
        ).execution_options(yield_per=1_000)
    )
    # jsonb may respell a number the writer hashed (-0.0, 1e+16): a record a respelling
    # reproduces, or one with too many such numbers to try, is counted apart and is no error
    # (counted_as_respelled); any other difference is a mismatch.
    google = FamilyChecks("Google")
    respells = database(session).raw_json_respells_numbers
    unshaped: Counter[str] = Counter()
    async for data_type, google_data_point_id, stored, expected_hash in rows:
        payload = stored_body(stored)
        # A body this check cannot read is already an error below, never part of the diagnosis.
        if (
            (name := _fit_name(data_type)) is not None
            and readable(payload)
            and not fit_body_shaped(data_type, payload)
        ):
            unshaped[name] += 1
        verdict = judge_body(stored, payload, expected_hash, google, respells)
        # Released before the next row is read: two decoded bodies are never held at once.
        del payload
        if verdict is None:
            continue
        count += 1
        if verdict != VERIFIED:
            google.add(verdict)
            errors.append(f"{REFUSAL_LINES[verdict]}: {data_type}/{google_data_point_id}")
    versions, version_errors = await verify_versions(session, google=google)
    errors.extend(version_errors)
    responses, response_errors = await verify_responses(session)
    errors.extend(response_errors)
    aliases, identity_errors, notes = await verify_identities(session)
    errors.extend(identity_errors)
    notes = [*notes, *fit_unshaped_notes(unshaped)]
    failed = (
        await session.scalars(select(SyncState).where(SyncState.last_error.is_not(None)))
    ).all()
    failed = [{"data_type": row.data_type, "last_error": row.last_error} for row in failed]
    # Guard verification makes temporary tables. Use an independent read-only snapshot
    # for the new passes without changing the caller's transaction or the legacy checks.
    bind = session.bind
    async with AsyncSession(bind.engine if isinstance(bind, AsyncConnection) else bind) as read:
        providers = await verify_providers(read)
    for checks in providers.values():
        errors.extend(checks.diagnostics)
    google.checked = count + versions
    if provider_counts is not None:
        # Listed only with such records: Google's results otherwise keep their summary line.
        if google.untried or google.respelled or google.historical or google.reader_limit:
            provider_counts[google.family] = google
        provider_counts.update(providers)
    return count, versions, responses, aliases, errors, notes, failed
