"""SQL metadata and admitted bodies for the two direct health archives."""

from dataclasses import dataclass
from typing import Literal

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    DateTime,
    Select,
    String,
    and_,
    case,
    cast,
    false,
    func,
    literal,
    or_,
    select,
    true,
    tuple_,
    type_coerce,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased
from sqlalchemy.sql.base import ReadOnlyColumnCollection
from sqlalchemy.sql.selectable import CTE, FromClause

from app.apple.records import ACTIVITY_SUMMARY, HAE_METRIC, HAE_WORKOUT, QUANTITY, WORKOUT
from app.db.dialect import PostgreSQL, database
from app.models.apple import AppleRawRecord as Apple
from app.models.garmin import (
    GarminActivityResult,
    GarminDailyProjection,
    GarminHeartMember,
    GarminHeartSet,
)
from app.models.garmin import GarminRawRecord as Garmin
from app.models.state import RawHealthData

from .apple_normalize_rows import TARGETS
from .garmin_activity_identity import activity_identifier_sql
from .garmin_current import activity_identity, current_record_ids
from .garmin_daily_state import INPUTS

type DirectChannel = Literal["garmin", "apple"]

ARCHIVE_METRIC_ALIASES = {
    "steps": {
        "garmin": ("steps",),
        "apple": ("HKQuantityTypeIdentifierStepCount", "StepCount", "step_count"),
    },
    "sleep": {
        "garmin": ("sleep", "sleep-summaries"),
        "apple": ("HKCategoryTypeIdentifierSleepAnalysis", "SleepAnalysis", "sleep_analysis"),
    },
    "daily-resting-heart-rate": {
        "garmin": ("daily-summaries", "heart-rate"),
        "apple": (
            "HKQuantityTypeIdentifierRestingHeartRate",
            "RestingHeartRate",
            "resting_heart_rate",
        ),
    },
    "daily-heart-rate-variability": {
        "garmin": ("hrv-summaries", "hrv"),
        "apple": (
            "HKQuantityTypeIdentifierHeartRateVariabilitySDNN",
            "HeartRateVariabilitySDNN",
            "heart_rate_variability",
        ),
    },
    "daily-oxygen-saturation": {
        "garmin": ("spo2",),
        "apple": (
            "HKQuantityTypeIdentifierOxygenSaturation",
            "OxygenSaturation",
            "blood_oxygen_saturation",
        ),
    },
}


def _current_apple():
    newer = aliased(Apple)
    return (
        ~select(newer.id)
        .where(
            newer.channel == Apple.channel,
            newer.kind == Apple.kind,
            newer.key == Apple.key,
            newer.id > Apple.id,
        )
        .correlate(Apple)
        .exists()
    )


def _garmin_times(session: AsyncSession):
    db = database(session)
    activity = Garmin.kind == "activities"
    start, end, relation = db.archive_activity_interval(Garmin.body, activity)
    usable = and_(
        activity,
        activity_identifier_sql(Garmin.body).is_not(None),
        start.is_not(None),
        end.is_not(None),
    )
    date_type = DateTime(timezone=True)
    return (
        type_coerce(case((usable, start)), date_type),
        type_coerce(case((usable, end)), date_type),
        case((~activity, db.archive_civil_key(Garmin.key))),
        relation,
    )


def _current_garmin(native_types: tuple[str, ...], *, days_only: bool = False):
    kinds = []
    days = tuple(kind for kind in native_types if kind != "activities")
    if days or not native_types:
        ordered = Garmin.kind.in_(days) if days else Garmin.kind != "activities"
        kinds.append(and_(ordered, Garmin.id.in_(current_record_ids(ordered))))
    if not days_only and ("activities" in native_types or not native_types):
        kinds.append(
            and_(Garmin.kind == "activities", Garmin.id.in_(current_record_ids(activities=True)))
        )
    return or_(*kinds)


@dataclass(frozen=True)
class _GarminTypeSelection:
    native_types: tuple[str, ...] = ()
    days_only: bool = False


_ALL_GARMIN_TYPES = _GarminTypeSelection()


def direct_archive_metadata(
    session: AsyncSession,
    provider: DirectChannel,
    *,
    inventory: bool = False,
    ownership: FromClause | None = None,
    discovery: bool = False,
    native_types: tuple[str, ...] = (),
):
    """Select the current version before applying any request-specific filters."""
    if (
        provider == "garmin"
        and not discovery
        and (not native_types or "activities" in native_types)
    ):
        days = tuple(kind for kind in native_types if kind != "activities")
        if not native_types or days:
            # Day records take their date from the key; only activities parse their body for
            # times. Two branches keep the parser off every day record.
            return union_all(
                _direct_metadata(
                    session,
                    provider,
                    inventory=inventory,
                    ownership=ownership,
                    garmin_types=_GarminTypeSelection(days, days_only=True),
                ),
                _direct_metadata(
                    session,
                    provider,
                    inventory=inventory,
                    ownership=ownership,
                    garmin_types=_GarminTypeSelection(("activities",)),
                ),
            )
    return _direct_metadata(
        session,
        provider,
        inventory=inventory,
        ownership=ownership,
        discovery=discovery,
        garmin_types=_GarminTypeSelection(native_types),
    )


def _direct_metadata(
    session: AsyncSession,
    provider: DirectChannel,
    *,
    inventory: bool = False,
    ownership: FromClause | None = None,
    discovery: bool = False,
    garmin_types: _GarminTypeSelection = _ALL_GARMIN_TYPES,
):
    db = database(session)
    state = _direct_state(provider, ownership)
    unsafe: ColumnElement[bool] = literal(False)
    raw = Apple if provider == "apple" else Garmin
    activity_times = None
    if provider == "apple":
        start, end = Apple.start_time, Apple.end_time
        native, current = Apple.type, true() if discovery else _current_apple()
        day, channel, kind = (literal(None, String), Apple.channel, Apple.kind)
        if inventory:
            unsafe = or_(
                ~Apple.channel.in_(("export", "hae")),
                and_(
                    Apple.channel == "export",
                    db.archive_apple_name_conflict(Apple.body, Apple.kind, Apple.type),
                ),
            )
    else:
        native_types, days_only = garmin_types.native_types, garmin_types.days_only
        if days_only or (native_types and "activities" not in native_types):
            start = end = literal(None, DateTime(timezone=True))
            day = db.archive_civil_key(Garmin.key)
        else:
            start, end, day, activity_times = _garmin_times(session)
        native, current = (
            Garmin.kind,
            true() if discovery else _current_garmin(native_types, days_only=days_only),
        )
        if days_only:
            current = and_(Garmin.kind != "activities", current)
        channel = kind = literal(None, String)
    metadata = select(
        literal(provider).label("provider"),
        native.label("data_type"),
        raw.id,
        start.label("source_start_time"),
        end.label("source_end_time"),
        literal(None, String).label("source_timezone"),
        raw.body_sha256.label("payload_hash"),
        day.label("source_day"),
        (state.c.raw_id.is_not(None) if state is not None else literal(False)).label(
            "projection_quarantined"
        ),
        channel.label("apple_channel"),
        kind.label("apple_kind"),
        unsafe.label("apple_unsafe"),
    ).where(current)
    if state is not None:
        metadata = metadata.outerjoin(state, state.c.raw_id == raw.id).where(
            func.coalesce(state.c.ambiguous, 0) == 0
        )
    if activity_times is not None:
        metadata = metadata.outerjoin(activity_times, true())
    return metadata


def _direct_state(provider: DirectChannel, ownership: FromClause | None):
    if ownership is None:
        return None
    c = ownership.c
    return (
        select(
            cast(case((c.provider == provider, c.raw_id)), BigInteger).label("raw_id"), c.ambiguous
        )
        .where(c.provider == provider)
        .subquery()
    )


def direct_archive_body(session: AsyncSession, provider: DirectChannel, eligible: FromClause):
    raw = Apple if provider == "apple" else Garmin
    match = raw.id == eligible.c.id
    if provider == "apple":
        candidate = select(Apple.body, Apple.channel, Apple.kind, Apple.type).join(eligible, match)
        return database(session).archive_apple_admission(candidate)
    candidate = select(Garmin.body.label("raw_json")).join(eligible, match)
    return database(session).archive_garmin_admission(candidate)


_GARMIN_TABLES = {
    "steps": ("steps", None),
    "distance": ("distance", None),
    "resting-heart-rate": ("resting_heart_rate", None),
    "sleep": ("sleep_sessions", None),
    "hrv": ("heart_rate_variability", None),
    "spo2": ("oxygen_saturation", None),
    "stress": ("scalar_metrics", "garmin-stress"),
    "body-battery": ("scalar_metrics", "garmin-body-battery"),
}
_APPLE_TABLES = {
    "steps": "steps",
    "distance": "distance",
    "energy": "energy_expenditure",
    "heart": "heart_rate",
    "resting": "resting_heart_rate",
    "hrv": "heart_rate_variability",
    "spo2": "oxygen_saturation",
    "respiratory": "respiratory_rate",
    "vo2": "vo2_max",
    "weight": "weight",
    "temperature": "temperature",
    "sleep": "sleep_sessions",
}


def _apple_short_type(value: ColumnElement[str]):
    prefixes = ("HKQuantityTypeIdentifier", "HKCategoryTypeIdentifier", "HKWorkoutActivityType")
    return case(
        *(
            (func.substr(value, 1, len(prefix)) == prefix, func.substr(value, len(prefix) + 1))
            for prefix in prefixes
        ),
        else_=value,
    )


def _apple_scalar_owner(
    db: PostgreSQL,
    cell: ReadOnlyColumnCollection,
    native: ColumnElement[str],
    key: ColumnElement[str],
):
    part = func.substr(cell.physical_key, func.length(key) + 2)
    scalar = "apple:" + native
    return and_(
        cell.model == "scalar_metrics",
        or_(
            and_(cell.physical_key == key, cell.subtype == func.substr(scalar, 1, 128)),
            and_(
                func.substr(cell.physical_key, 1, func.length(key) + 1) == key + ":",
                cell.subtype == func.substr(scalar + ":" + part, 1, 128),
                or_(
                    and_(
                        Apple.kind == HAE_METRIC, db.archive_json_member(Apple.body["point"], part)
                    ),
                    and_(Apple.kind == ACTIVITY_SUMMARY, db.archive_json_member(Apple.body, part)),
                ),
            ),
        ),
    )


def _key_positions(suffix: str = ""):
    positions = select(literal(0).label("n")).cte("archive_key_positions" + suffix, recursive=True)
    return positions.union_all(select(positions.c.n + 1).where(positions.c.n < 64))


def _apple_writer_keys(db: PostgreSQL, cells: CTE, positions: CTE, suffix: str = ""):
    c = cells.c
    remainder = func.substr(c.physical_key, 7)
    channel_end = db.archive_separator(remainder, ":")
    after_channel = func.substr(remainder, channel_end + 1)
    kind_end = db.archive_separator(after_channel, ":")
    tail = func.substr(after_channel, kind_end + 1)
    n = positions.c.n
    return (
        select(
            *c,
            func.substr(remainder, 1, case((channel_end > 0, channel_end - 1), else_=0)).label(
                "channel"
            ),
            func.substr(after_channel, 1, case((kind_end > 0, kind_end - 1), else_=0)).label(
                "kind"
            ),
            func.substr(tail, 1, n).label("writer_key"),
        )
        .join(positions, true())
        .where(
            func.substr(c.physical_key, 1, 6) == "apple:",
            channel_end > 0,
            kind_end > 0,
            or_(
                n == func.length(tail),
                and_(c.model == "scalar_metrics", func.substr(tail, n + 1, 1) == ":"),
            ),
        )
        .cte("archive_apple_writer_keys" + suffix)
    )


def _apple_hits(db: PostgreSQL, cells: CTE, positions: CTE, suffix: str = ""):
    writers = _apple_writer_keys(db, cells, positions, suffix)
    cell = writers.c
    native = func.coalesce(
        Apple.body["type"].as_string(),
        Apple.body["metric"].as_string(),
        Apple.type,
    )
    key = "apple:" + Apple.channel + ":" + Apple.kind + ":" + Apple.key
    target = case(TARGETS, value=_apple_short_type(native), else_="")
    model = case(_APPLE_TABLES, value=target, else_="")
    dedicated = and_(
        cell.physical_key == key,
        or_(
            and_(Apple.kind.in_((WORKOUT, HAE_WORKOUT)), cell.model == "exercise_sessions"),
            and_(target == "sleep", cell.model == "sleep_sessions"),
            and_(Apple.kind.in_((QUANTITY, HAE_METRIC)), cell.model == model),
        ),
    )
    return (
        select(cell.id.label("cell"), cell.model, Apple.channel, Apple.kind, Apple.key)
        .select_from(writers)
        .join(
            Apple,
            and_(
                Apple.channel == cell.channel, Apple.kind == cell.kind, Apple.key == cell.writer_key
            ),
        )
        .where(or_(dedicated, _apple_scalar_owner(db, cell, native, key)))
        .distinct()
        .cte("archive_apple_writer_hits" + suffix)
    )


def _apple_owners(db: PostgreSQL, cells: CTE, positions: CTE):
    hits = _apple_hits(db, cells, positions)
    h = hits.c
    return (
        select(h.cell, h.model, Apple.id.label("raw_id"), literal("apple").label("provider"))
        .select_from(hits)
        .join(Apple, and_(Apple.channel == h.channel, Apple.kind == h.kind, Apple.key == h.key))
        .where(_current_apple())
        .distinct()
    )


def _garmin_key_matches(
    physical: ColumnElement[str], origin: ColumnElement[str] | InstrumentedAttribute[str]
):
    key = "garmin:" + origin
    return or_(physical == key, physical == key + ":v2")


def _daily_garmin_owner(cell: ReadOnlyColumnCollection, previous: type[Garmin]):
    state = GarminDailyProjection
    matches = []
    for projection, (model, subtype) in _GARMIN_TABLES.items():
        origin = projection + ":" + previous.key
        complete = and_(state.normalized_key == cell.physical_key, state.source_record_id == origin)
        wrote_input = or_(
            *(
                and_(
                    previous.kind == name,
                    state.raw_record_ids[name].as_string() == cast(previous.id, String),
                )
                for name in INPUTS[projection]
            )
        )
        recorded = select(state.id).where(complete, wrote_input).correlate_except(state).exists()
        known = select(state.id).where(complete).correlate_except(state).exists()
        matches.append(
            and_(
                cell.model == model,
                cell.subtype == subtype if subtype is not None else literal(True),
                previous.kind.in_(INPUTS[projection]),
                _garmin_key_matches(cell.physical_key, origin),
                or_(recorded, ~known),
            )
        )
    return or_(*matches)


def recorded_heart_cell(model: ColumnElement[str] | str, key: ColumnElement[str]):
    """A heart cell whose exact key a Garmin heart set recorded: a writer claim that needs
    no family prefix. Discovery, family activation and the complete SQL path all use it."""
    if isinstance(model, str) and model != "heart_rate":
        return false()
    member, state = GarminHeartMember, GarminHeartSet
    recorded = (
        select(member.set_id)
        .join(state, state.id == member.set_id)
        .where(member.sample_key == key)
        .exists()
    )
    return recorded if isinstance(model, str) else and_(model == "heart_rate", recorded)


def _heart_garmin_owner(cell: ReadOnlyColumnCollection, previous: type[Garmin]):
    origin = "garmin:heart-rate:" + previous.key + ":"
    part = func.substr(cell.physical_key, func.length(origin) + 1)
    member, state = GarminHeartMember, GarminHeartSet
    known = select(member.set_id).where(member.sample_key == cell.physical_key)
    recorded = known.join(state, state.id == member.set_id).where(
        state.raw_record_id == previous.id
    )
    return and_(
        cell.model == "heart_rate",
        previous.kind == "heart-rate",
        or_(
            recorded.correlate_except(member, state).exists(),
            and_(
                ~known.correlate_except(member).exists(),
                func.substr(cell.physical_key, 1, func.length(origin)) == origin,
                part.regexp_match(r"^-?[0-9]+(:v2)?$"),
            ),
        ),
    )


def _activity_result_claims(cells: CTE, suffix: str = ""):
    state = GarminActivityResult
    c = cells.c
    origin = state.source_record_id
    identity = activity_identifier_sql(Garmin.body)
    return (
        select(c.id.label("cell"), state.raw_record_id)
        .select_from(cells)
        .join(state, state.normalized_key == c.physical_key)
        .join(Garmin, Garmin.id == state.raw_record_id)
        .where(
            c.model == "exercise_sessions",
            Garmin.kind == "activities",
            or_(origin == "activities:" + Garmin.key, origin == "activities:" + identity),
            or_(
                _garmin_key_matches(c.physical_key, origin),
                _garmin_key_matches(c.physical_key, "activities:" + identity),
            ),
        )
        .cte("garmin_activity_result_claims" + suffix)
    )


def _legacy_digest_claims(
    db: PostgreSQL,
    cells: CTE,
    completed: CTE,
    requested: FromClause | None = None,
    suffix: str = "",
):
    c = cells.c
    digest_key = func.substr(c.physical_key, len("garmin:activities:") + 1, 50)
    present = (
        select(Garmin.id)
        .where(Garmin.kind == "activities", Garmin.key == digest_key)
        .correlate(cells)
        .exists()
    )
    unresolved = (
        select(c.id.label("cell"), digest_key.label("writer_key"))
        .where(
            c.model == "exercise_sessions",
            c.physical_key.regexp_match(r"^garmin:activities:sha256:[A-Za-z0-9_-]{43}(:v2)?$"),
            ~select(completed.c.cell).where(completed.c.cell == c.id).exists(),
            ~present,
        )
        .cte("garmin_unresolved_activity_digests" + suffix)
    )
    identity = activity_identifier_sql(Garmin.body)
    # With no completed or modern writer, any requested version of this full identity
    # is itself legacy and can prove the digest. The resolver can still see all claimants.
    requested_ids = () if requested is None else (Garmin.id.in_(select(requested.c.id)),)
    legacy = (
        select(
            Garmin.id.label("raw_id"), db.archive_garmin_activity_key(identity).label("writer_key")
        )
        .where(
            select(unresolved.c.cell).exists(),
            Garmin.kind == "activities",
            *requested_ids,
            func.length(Garmin.key) == 64,
            func.length(identity) > 64,
            Garmin.key == func.substr(identity, 1, 64),
        )
        .cte("garmin_legacy_activity_keys" + suffix)
        .prefix_with("MATERIALIZED")
    )
    return (
        select(unresolved.c.cell, legacy.c.raw_id)
        .join(legacy, legacy.c.writer_key == unresolved.c.writer_key)
        .cte("garmin_legacy_activity_claims" + suffix)
    )


def _activity_garmin_owner(cell: ReadOnlyColumnCollection, previous: type[Garmin], claims: CTE):
    full = activity_identifier_sql(previous.body)
    known = select(claims.c.cell).where(claims.c.cell == cell.id)
    return and_(
        cell.model == "exercise_sessions",
        previous.kind == "activities",
        or_(
            known.where(claims.c.raw_record_id == previous.id).correlate_except(claims).exists(),
            and_(
                ~known.correlate_except(claims).exists(),
                or_(
                    _garmin_key_matches(cell.physical_key, "activities:" + previous.key),
                    _garmin_key_matches(cell.physical_key, "activities:" + full),
                ),
            ),
        ),
    )


def _current_garmin_owners(db: PostgreSQL, hits: CTE):
    logical = select(hits.c.identity).where(hits.c.kind == "activities").distinct().subquery()
    identity = logical.c.identity
    stored_keys = union_all(
        select(func.substr(identity, 1, 64)),
        select(db.archive_garmin_activity_key(identity)),
        select(hits.c.key).where(hits.c.kind == "activities"),
    )
    activities = current_record_ids(
        Garmin.key.in_(stored_keys), activity_identity().in_(select(identity)), activities=True
    )
    direct_days = select(hits.c.kind, hits.c.key).where(hits.c.kind != "activities")
    days = current_record_ids(tuple_(Garmin.kind, Garmin.key).in_(direct_days))
    return (
        select(Garmin.id, Garmin.kind, Garmin.key, activity_identity().label("identity"))
        .where(or_(Garmin.id.in_(activities), Garmin.id.in_(days)))
        .cte("archive_current_garmin_owners")
    )


def _garmin_suffix(tail: ColumnElement[str]):
    return case(
        (
            func.substr(tail, func.length(tail) - 2) == ":v2",
            func.substr(tail, 1, func.length(tail) - 3),
        ),
        else_=tail,
    )


# Probe forms: the exact key tail, or a 64-character / writer-normalized activity key.
_TAIL, _ACTIVITY_PREFIX, _ACTIVITY_KEY = 0, 1, 2


def _garmin_probe_specs():
    """One literal row per (key prefix, model, subtype, raw kind, form) the probes test.

    A single join against this small relation replaces one probe SELECT per combination, so
    each statement references the cell input once for all the indexed key probes."""
    rows = [
        (f"garmin:{projection}:", model, subtype, kind, _TAIL)
        for projection, (model, subtype) in _GARMIN_TABLES.items()
        for kind in INPUTS[projection]
    ] + [
        ("garmin:activities:", "exercise_sessions", None, "activities", form)
        for form in (_ACTIVITY_PREFIX, _ACTIVITY_KEY)
    ]
    return union_all(
        *(
            select(
                literal(prefix, String).label("prefix"),
                literal(model, String).label("model"),
                literal(subtype, String).label("subtype"),
                literal(kind, String).label("kind"),
                literal(form).label("form"),
            )
            for prefix, model, subtype, kind, form in rows
        )
    ).subquery("archive_garmin_probe_specs")


def _garmin_key_probes(db: PostgreSQL, cells: CTE):
    c = cells.c
    spec = _garmin_probe_specs()
    s = spec.c
    suffixes = union_all(select(literal(0).label("stripped")), select(literal(1))).subquery(
        "archive_garmin_probe_suffixes"
    )
    tail = func.substr(c.physical_key, func.length(s.prefix) + 1)
    value = case((suffixes.c.stripped == 1, _garmin_suffix(tail)), else_=tail)
    key = case(
        (s.form == _TAIL, value),
        (s.form == _ACTIVITY_PREFIX, func.substr(value, 1, 64)),
        else_=db.archive_garmin_activity_key(value),
    )
    return (
        select(c.id, c.model, s.kind.label("kind"), key.label("key"))
        .select_from(cells)
        .join(
            spec,
            and_(
                c.model == s.model,
                or_(s.subtype.is_(None), c.subtype == s.subtype),
                func.substr(c.physical_key, 1, func.length(s.prefix)) == s.prefix,
            ),
        )
        .join(suffixes, true())
    )


def _garmin_heart_probes(cells: CTE, positions: CTE):
    c = cells.c
    prefix = "garmin:heart-rate:"
    tail = func.substr(c.physical_key, len(prefix) + 1)
    n = positions.c.n
    return (
        select(
            c.id, c.model, literal("heart-rate").label("kind"), func.substr(tail, 1, n).label("key")
        )
        .join(positions, true())
        .where(
            c.model == "heart_rate",
            func.substr(c.physical_key, 1, len(prefix)) == prefix,
            func.substr(tail, n + 1, 1) == ":",
            func.substr(tail, n + 2).regexp_match(r"^-?[0-9]+(:v2)?$"),
        )
    )


def _indexed_garmin_writers(
    db: PostgreSQL, cells: CTE, claims: CTE, positions: CTE, suffix: str = ""
):
    c = cells.c
    probes = union_all(
        _garmin_key_probes(db, cells),
        _garmin_heart_probes(cells, positions),
    ).cte("archive_garmin_key_probes" + suffix)
    member, state = GarminHeartMember, GarminHeartSet
    heart = (
        select(c.id, c.model, state.raw_record_id.label("raw_id"))
        .join(member, member.sample_key == c.physical_key)
        .join(state, state.id == member.set_id)
        .where(c.model == "heart_rate")
    )
    return union_all(
        select(probes.c.id, probes.c.model, Garmin.id.label("raw_id")).join(
            Garmin, and_(Garmin.kind == probes.c.kind, Garmin.key == probes.c.key)
        ),
        select(claims.c.cell, literal("exercise_sessions"), claims.c.raw_record_id),
        heart,
    ).cte("archive_garmin_indexed_writers" + suffix)


def _garmin_hits(
    db: PostgreSQL,
    cells: CTE,
    positions: CTE,
    requested: FromClause | None = None,
    suffix: str = "",
):
    cell = cells.c
    previous = aliased(Garmin)
    completed = _activity_result_claims(cells, suffix)
    legacy = _legacy_digest_claims(db, cells, completed, requested, suffix)
    claims = union_all(select(completed), select(legacy)).cte(
        "archive_garmin_state_claims" + suffix
    )
    writers = _indexed_garmin_writers(db, cells, claims, positions, suffix)
    return (
        select(
            cell.id.label("cell"),
            cell.model,
            previous.kind,
            previous.key,
            activity_identity(previous).label("identity"),
        )
        .select_from(cells)
        .join(writers, and_(writers.c.id == cell.id, writers.c.model == cell.model))
        .join(previous, previous.id == writers.c.raw_id)
        .where(
            or_(
                _daily_garmin_owner(cell, previous),
                _heart_garmin_owner(cell, previous),
                _activity_garmin_owner(cell, previous, claims),
            )
        )
        .distinct()
        .cte("archive_garmin_writer_hits" + suffix)
    )


def _garmin_owners(db: PostgreSQL, cells: CTE, positions: CTE):
    hits = _garmin_hits(db, cells, positions)
    h = hits.c
    current = _current_garmin_owners(db, hits)
    return (
        select(
            h.cell,
            h.model,
            current.c.id.label("raw_id"),
            literal("garmin").label("provider"),
        )
        .select_from(hits)
        .join(
            current,
            and_(
                current.c.kind == h.kind,
                case(
                    (
                        h.kind == "activities",
                        current.c.identity == h.identity,
                    ),
                    else_=current.c.key == h.key,
                ),
            ),
        )
        .distinct()
    )


def resolve_direct_archive_cells(db: PostgreSQL, families: tuple[DirectChannel, ...], cells: CTE):
    positions = _key_positions()
    branches = [
        _apple_owners(db, cells, positions)
        if family == "apple"
        else _garmin_owners(db, cells, positions)
        for family in families
    ]
    owners = (branches[0] if len(branches) == 1 else union_all(*branches)).cte(
        "archive_direct_owners"
    )
    direct_cells = (
        select(owners.c.cell, owners.c.model, func.count().label("owner_count"))
        .group_by(owners.c.cell, owners.c.model)
        .cte("archive_direct_cell_counts")
    )
    shared = (
        select(RawHealthData.id)
        .where(RawHealthData.google_data_point_id == cells.c.physical_key)
        .correlate(cells)
        .exists()
    )
    held = (
        select(
            owners.c.provider,
            owners.c.raw_id,
            case(
                (or_(direct_cells.c.owner_count > 1, shared, cells.c.local_claim == 1), 1),
                else_=0,
            ).label("ambiguous"),
        )
        .select_from(owners)
        .join(
            direct_cells,
            and_(direct_cells.c.cell == owners.c.cell, direct_cells.c.model == owners.c.model),
        )
        .join(cells, and_(cells.c.id == owners.c.cell, cells.c.model == owners.c.model))
        .cte("archive_direct_dispositions")
    )
    direct_keys = (
        select(cells.c.physical_key)
        .join(
            direct_cells,
            and_(direct_cells.c.cell == cells.c.id, direct_cells.c.model == cells.c.model),
        )
        .cte("archive_shared_direct_keys")
    )
    return direct_keys, held


def archive_direct_models(provider: DirectChannel):
    if provider == "apple":
        return {*_APPLE_TABLES.values(), "exercise_sessions", "scalar_metrics"}
    return {*(model for model, _ in _GARMIN_TABLES.values()), "heart_rate", "exercise_sessions"}


def archive_direct_candidate_cells(
    db: PostgreSQL, cells: CTE, candidates: dict[DirectChannel, Select]
):
    # Fallback statements consume discovery and resolution CTEs in the same scope.
    suffix = "_discovery"
    positions = _key_positions(suffix)
    branches = []
    for provider, query in candidates.items():
        candidate = query.subquery(f"archive_{provider}_candidate_rows")
        if provider == "apple":
            h = _apple_hits(db, cells, positions, suffix).c
            match = and_(Apple.channel == h.channel, Apple.kind == h.kind, Apple.key == h.key)
            raw = Apple
        else:
            h = _garmin_hits(db, cells, positions, candidate, suffix).c
            activity = and_(
                Garmin.kind == "activities",
                activity_identity() == h.identity,
                Garmin.key.in_(
                    (
                        h.key,
                        func.substr(h.identity, 1, 64),
                        db.archive_garmin_activity_key(h.identity),
                    )
                ),
            )
            day = and_(Garmin.kind == h.kind, Garmin.key == h.key, Garmin.kind != "activities")
            match = and_(Garmin.kind == h.kind, or_(day, activity))
            raw = Garmin
        branches.append(
            select(h.cell.label("id"), h.model)
            .join(raw, match)
            .join(candidate, candidate.c.id == raw.id)
            .distinct()
        )
    return branches
