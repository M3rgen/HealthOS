"""Owner check before an upgrade: live archive record ids whose form a Umay selection reply
cannot send (P07/P08 follow-up; tur 3, rounds 4-6, B3).

One claim, made exactly (rounds 6-8). Member ids of Garmin, Apple, projection, demo and manual
records are built by HealthOS from integers, UUIDs and digests. The open-ended source is a Google
record's own id (``google_data_point_id``), which a ``daily`` or interpretation reply sends as
``record`` (or in ``overlaps``); the other is a Garmin or Apple raw row id, from which a direct
member is built. This counts, at one repeatable read-only snapshot:

* the live Google record ids, of the types whose ids can appear as selection records, whose form
  the selection's own classifier refuses (``selection_witness.form`` with ``RECORD_FORMS``); a row
  is live when some reader of its type counts it (``live``);
* the Garmin and Apple raw rows whose id is outside the signer's bound
  (``archive_evidence.direct_identifier``), every such row, whether or not a reader uses it;
* Google record ids it cannot classify (unreadable: unknown, not a known refusal).

Zero of all three proves that no selection read can be refused for an id's form at that
snapshot. For an id counted as "cannot be sent", a read whose result would include it is refused
with ``evidence_form_unsupported``; a record that no read ever includes causes nothing. An
unreadable id says nothing either way. Other refusals (a missing key, a budget) are not checked.

It never predicts which reads, windows or dates. It only reads: one streamed ``SELECT`` over
``raw_health_data`` and three counts in one transaction, no derived-cache writes, no advisory
locks, so a read-only database role is enough. Nothing returned or printed holds a value, an id or
a length."""

from collections import Counter
from dataclasses import dataclass, field

from sqlalchemy import and_, func, or_, select

from app.core.archive_evidence import MAX_DIRECT_ID, MIN_DIRECT_ID
from app.db.contracts import SessionFactory
from app.db.dialect import database
from app.models.apple import AppleRawRecord
from app.models.eligibility import raw_counted, raw_counted_of_type
from app.models.garmin import GarminRawRecord
from app.models.state import RawHealthData
from app.services.interpretation import DAILY_FIELDS, PHYSIOLOGY, QUANTITIES

from .selection_witness import RECORD_FORMS, UnsendableForm, form, form_category

# Every raw type whose own id a selection or interpretation reply can carry as a record: the
# derived day (daily summaries, steps, sleep; baseline/analyze/relationship/sleep read its
# observations), the measurement catalogues (physiology, longitudinal), sessions and intraday.
# Pinned against the readers by tests/test_umay_selection_readiness.py.
RECORD_DATA_TYPES = frozenset(
    (*DAILY_FIELDS, "steps", "sleep", "heart-rate", "exercise", *PHYSIOLOGY, *QUANTITIES)
)


# The other producers of a value the selection classifies are HealthOS's
# own. Of those, only a direct Garmin or Apple member can take a refusable form, through its raw
# row id (``raw.<archive>.<id>.<digest>``; health_evidence.raw_reference): an id outside the
# signer's bound is counted as ``direct_id_out_of_range``.
DIRECT_TABLES = (("apple raw records", AppleRawRecord), ("garmin raw records", GarminRawRecord))


def live(types: tuple[str, ...]):
    """A raw row is live when SOME reader of its type counts it. Readers filter with their own
    type sets, and ``raw_counted`` probes more normalized tables for a larger set (scalar_metrics
    for every type when one requested type has no table of its own), so the same row can be
    eligible for a single-type read and not for a multi-type one. The smallest set a reader of
    type ``t`` uses is ``(t,)``; this takes, per type, the single-type filter in both of its
    spellings (``raw_counted`` and ``raw_counted_of_type``), so no row a reader can emit is ever
    called inactive."""
    return or_(
        *(
            and_(
                RawHealthData.data_type == kind,
                or_(raw_counted(data_types=(kind,)), raw_counted_of_type(RawHealthData, kind)),
            )
            for kind in types
        )
    )


@dataclass
class FormCounts:
    checked: int = 0
    accepted: Counter[str] = field(default_factory=Counter)
    # (data type, fixed form category) of live ids the selection cannot send
    unsendable: Counter[tuple[str, str]] = field(default_factory=Counter)
    unreadable: int = 0
    inactive: int = 0
    inactive_unsendable: Counter[tuple[str, str]] = field(default_factory=Counter)
    other_rows: int = 0

    @property
    def ready(self) -> bool:
        return not self.unsendable and not self.unreadable


async def selection_form_counts(sessions: SessionFactory) -> FormCounts:
    """Counts per data type and form category; inactive rows and other types apart. All four
    statements read one repeatable, read-only snapshot, so the counts never mix two states."""
    counts = FormCounts()
    types = tuple(sorted(RECORD_DATA_TYPES))
    async with sessions() as session, database(session).readonly(session, repeatable=True):
        rows = await session.stream(
            select(
                RawHealthData.data_type,
                RawHealthData.google_data_point_id,
                live(types).label("active"),
            )
            .where(RawHealthData.data_type.in_(types))
            .execution_options(yield_per=2_000)
        )
        async for kind, value, active in rows:
            _count(counts, kind, value, bool(active))
        for label, model in DIRECT_TABLES:
            outside = or_(model.id < MIN_DIRECT_ID, model.id > MAX_DIRECT_ID)
            number = await session.scalar(select(func.count()).select_from(model).where(outside))
            if number:
                counts.unsendable[label, "direct_id_out_of_range"] += number
        counts.other_rows = (
            await session.scalar(select(func.count()).where(RawHealthData.data_type.not_in(types)))
        ) or 0
    return counts


def _count(counts: FormCounts, kind: str, value: object, active: bool) -> None:
    if active:
        counts.checked += 1
    else:
        counts.inactive += 1
    try:
        name = form(value, RECORD_FORMS)
    except UnsendableForm:
        target = counts.unsendable if active else counts.inactive_unsendable
        target[kind, form_category(value)] += 1
    except Exception:
        # Never abort the scan on a stored value; an unclassifiable one cannot be called ready.
        if active:
            counts.unreadable += 1
    else:
        if active:
            counts.accepted[name] += 1
