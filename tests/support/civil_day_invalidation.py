"""Warm-versus-fresh selected-day checks for the civil summary invalidation (0063).

Invalidation applies to every registered selection and timezone. The two
selection keys used here are a sample.
"""

import copy
from dataclasses import dataclass
from datetime import UTC, timedelta
from zoneinfo import ZoneInfo

from derived_records import DAY, PHONE, T0, store, summary
from sqlalchemy import select

from app.core.records import RecordType
from app.db.dialect import database
from app.models.derived import DerivedDay
from app.models.health import RestingHeartRate
from app.models.identity_tables import RawSourceDevice
from app.models.raw_seen import RawHealthDataSeen
from app.services.dashboard_views import selected_build_context
from app.services.identities import Policy
from app.services.interpretation import canonical_daily, google_daily_readers
from app.services.interpretation.canonical_daily import METHOD as CANONICAL_METHOD
from app.services.interpretation.canonical_daily import SELECTED_METHOD
from app.services.interpretation.derived import build_day, rebuild_day
from app.services.readers import ArchiveTrace, DailyInputBudget, DashboardSources, daily_window
from support.daily_validity_google import REST, _raw, discordant_rest, supersede_rest


class StaleCivilDay(AssertionError):
    """The warm result still serves the old selection after the write."""


_CONTROL = DAY - timedelta(days=30)
_NEXT = DAY + timedelta(days=1)


@dataclass(frozen=True)
class _Revision:
    revision: int
    built: int
    builds: int
    result: dict

    @property
    def cell(self):
        return self.result["selected"]["resting_bpm"]


async def _stored(session, context, day):
    method = f"{SELECTED_METHOD}:{context.selection_key}"
    row = await session.get(DerivedDay, (day, "UTC", method))
    assert row is not None and row.result is not None and row.build_count >= 1
    return _Revision(row.revision, row.built_revision, row.build_count, row.result)


async def _read_revision(sessions, context, day):
    async with sessions() as session:
        return await _stored(session, context, day)


async def _build(sessions, context, day):
    outcome = await build_day(sessions, day, "UTC", context=context)
    assert outcome["state"] == "current", outcome
    return await _read_revision(sessions, context, day)


class CivilOracle:
    def __init__(self, sessions):
        self.sessions = sessions
        self.contexts = (
            selected_build_context(policy=Policy()),
            selected_build_context(policy=Policy(activity=("FITBIT", "GARMIN", "HEALTH_KIT"))),
        )
        assert len({context.selection_key for context in self.contexts}) == 2
        self.before = {}

    async def warm(self, *days):
        for context in self.contexts:
            for day in (*days, _CONTROL):
                self.before[context.selection_key, day] = await _build(self.sessions, context, day)
        assert all(item.revision == item.built for item in self.before.values())
        return tuple(self.before[self.contexts[0].selection_key, day] for day in days)

    async def verify(self, expected, *, totals=None, stream=None, check_receipt=None):
        """``stream``: the fresh (provider, value) pairs of the selected metric, with the
        selected cell unchanged; a callable instead of a list also gets the warm streams and
        returns the expected fresh streams (default: the warm ones)."""
        # Take the entire revision inventory before any rebuild has a chance to hide a miss.
        pending, missing = {}, []
        async with self.sessions() as session:
            for context in self.contexts:
                for selection, day in self.before:
                    if selection != context.selection_key:
                        continue
                    key = selection, day
                    before = self.before[key]
                    current = pending[key] = await _stored(session, context, day)
                    assert current.built == before.revision and current.builds == before.builds
                    assert current.result == before.result
                    if day not in expected:
                        assert current == before, f"unrelated revision expired: {key}"
                    elif current.revision == current.built:
                        missing.append(key)
                    else:
                        assert current.revision > before.revision

        try:
            if missing:
                raise StaleCivilDay(
                    [(key[1], pending[key].cell["value"], expected[key[1]]) for key in missing]
                )
        finally:
            # Even a missing bump must have the intended fresh result. The control cache
            # must be reused independently of whether that bump has landed.
            fresh = await self._fresh(expected, totals, stream, check_receipt)
            for context in self.contexts:
                for selection, day in pending:
                    if selection == context.selection_key and day not in expected:
                        assert await _build(self.sessions, context, day) == pending[selection, day]

        for context in self.contexts:
            for day in expected:
                key = context.selection_key, day
                rebuilt = await _build(self.sessions, context, day)
                assert rebuilt.revision == rebuilt.built == pending[key].revision
                assert rebuilt.builds == pending[key].builds + 1
                assert rebuilt.result == fresh[key]
                assert await _build(self.sessions, context, day) == rebuilt

    async def _fresh(self, expected, totals, stream, check_receipt):
        documents = {}
        async with self.sessions() as session:
            for context in self.contexts:
                for selection, day in self.before:
                    if selection != context.selection_key:
                        continue
                    key = selection, day
                    result = await context.build(session, day, "UTC")
                    document = result.model_dump(mode="json", exclude_unset=True)
                    assert result.input_members is not None
                    document["_scoped_input_members"] = [
                        [table, identifier, size, list(scopes)]
                        for table, identifier, size, scopes in result.input_members
                    ]
                    assert len(result.input_members) == result.input_rows
                    assert sum(row[2] for row in result.input_members) == result.input_bytes
                    if day in expected:
                        assert document["selected"]["resting_bpm"]["value"] == expected[day]
                    else:
                        assert document == self.before[key].result
                    if totals is not None and day in totals:
                        assert (result.input_rows, result.input_bytes) == totals[day]
                    if check_receipt is not None and day in expected:
                        check_receipt(day, document)
                    if stream is not None and day in expected:
                        warm = self.before[key].result["streams"]
                        pairs, streams = stream(warm) if callable(stream) else (stream, warm)
                        assert [
                            (row.provider, row.value)
                            for row in result.streams
                            if row.metric == "resting_bpm"
                        ] == pairs
                        assert document["selected"] == self.before[key].result["selected"]
                        assert document["streams"] == streams
                    documents[key] = document
        assert any(documents[key] != before.result for key, before in self.before.items())
        return documents


async def check_resighting_same_civil_day_rival(sessions, oracle, hours, write):
    a = discordant_rest("a", hours=hours)
    b = summary(REST, "b", beatsPerMinute=59)
    await store(sessions, REST, a, b)
    async with sessions.begin() as session:
        older, newer = await _raw(session, a), await _raw(session, b)
        older.last_seen_at = newer.last_seen_at = T0
        if write == "update-sighting":
            session.add(RawHealthDataSeen(raw_id=older.id, last_seen_at=T0))
    (warm,) = await oracle.warm(DAY)
    assert warm.cell["value"] == 59
    async with sessions.begin() as session:
        row = await _raw(session, a)
        seen = T0 + timedelta(days=2)
        if write == "insert-sighting":
            session.add(RawHealthDataSeen(raw_id=row.id, last_seen_at=seen))
        elif write == "update-sighting":
            (await session.get(RawHealthDataSeen, row.id)).last_seen_at = seen
        else:
            row.last_seen_at = seen
    # The warm day serves 59 after the later sighting makes a=61 win.
    await oracle.verify({DAY: 61})


async def _normalized_rest(session, record):
    return await session.scalar(
        select(RestingHeartRate).where(RestingHeartRate.google_data_point_id == record["name"])
    )


async def check_cross_midnight_eligibility_and_sighting_withdrawal(sessions, oracle, write):
    a = discordant_rest("a")
    b = summary(REST, "b", beatsPerMinute=59)
    revived = write in ("release", "normalized-release", "source-revive")
    sighting = T0 + timedelta(days=2)
    await store(sessions, REST, a, b)
    async with sessions.begin() as session:
        older, newer = await _raw(session, a), await _raw(session, b)
        older.last_seen_at = newer.last_seen_at = T0
        older.is_quarantined = write == "release"
        if write == "normalized-release":
            (await _normalized_rest(session, a)).is_quarantined = True
        if write == "source-revive":
            older.source_deleted_at = sighting
        session.add(RawHealthDataSeen(raw_id=older.id, last_seen_at=sighting))
    (warm,) = await oracle.warm(DAY)
    assert warm.cell["value"] == (59 if revived else 61)
    async with sessions.begin() as session:
        row = await _raw(session, a)
        if write in ("quarantine", "release"):
            row.is_quarantined = write == "quarantine"
        elif write.startswith("normalized-"):
            (await _normalized_rest(session, a)).is_quarantined = write == "normalized-quarantine"
        elif write in ("source-delete", "source-revive"):
            row.source_deleted_at = sighting if write == "source-delete" else None
        else:
            await session.delete(await session.get(RawHealthDataSeen, row.id))
    # Warm 61 survives quarantine, source deletion and sighting removal.
    # Warm 59 survives release and revival.
    await oracle.verify({DAY: 61 if revived else 59})


async def check_late_cross_midnight_insert(sessions, oracle, clock):
    clock.now = T0
    await store(sessions, REST, summary(REST, "b", beatsPerMinute=59))
    (warm,) = await oracle.warm(DAY)
    assert warm.cell["value"] == 59
    clock.advance(days=2)
    await store(sessions, REST, discordant_rest("a"))
    # Warm 59 survives arrival of the later-sighted a=61.
    await oracle.verify({DAY: 61})


async def check_cross_midnight_identity_eligibility(sessions, oracle, write):
    a, b = discordant_rest("a"), discordant_rest("b", value=59)
    await store(sessions, REST, a, b)
    left, right = "a" * 64, "b" * 64
    async with sessions.begin() as session:
        winning, alternate = await _raw(session, a), await _raw(session, b)
        winning.last_seen_at, alternate.last_seen_at = T0 + timedelta(days=2), T0
        if write != "supersession":
            session.add(supersede_rest(winning, alternate, fingerprints=(left, right)))
        if write == "split-devices":
            session.add_all(
                RawSourceDevice(data_type=REST, fingerprint=fp, device=left, decided_at=T0)
                for fp in (left, right)
            )
    (warm,) = await oracle.warm(DAY)
    assert warm.cell["value"] == (59 if write == "split-devices" else 61)
    async with sessions.begin() as session:
        if write == "supersession":
            session.add(supersede_rest(await _raw(session, a), await _raw(session, b)))
        else:
            session.add_all(
                RawSourceDevice(
                    data_type=REST, fingerprint=fp, device=device, decided_at=T0 + timedelta(days=2)
                )
                for fp, device in (
                    (left, left),
                    (right, right if write == "split-devices" else left),
                )
            )
    # Warm 61 survives supersession and device join, and warm 59 survives device split.
    await oracle.verify({DAY: 61 if write == "split-devices" else 59})


async def check_equal_fingerprint_links_ignore_device_decisions(sessions, oracle):
    """A link whose two ends carry one fingerprint is in force whatever a device decision
    says, so a decision for that fingerprint expires only the days of real links."""
    left, right = "a" * 64, "b" * 64
    a, b = discordant_rest("a"), discordant_rest("b", value=59)
    remote = DAY + timedelta(days=10)
    civil = [DAY - timedelta(days=offset) for offset in (2, 3, 4)]
    pairs = [
        (
            discordant_rest(f"held-{index}", day=day, hours=240, value=70 + index),
            discordant_rest(f"holder-{index}", day=day, hours=240, value=60 + index),
        )
        for index, day in enumerate(civil)
    ]
    await store(sessions, REST, a, b, *(record for pair in pairs for record in pair))
    async with sessions.begin() as session:
        winning, alternate = await _raw(session, a), await _raw(session, b)
        winning.last_seen_at, alternate.last_seen_at = T0 + timedelta(days=2), T0
        session.add(supersede_rest(winning, alternate, fingerprints=(left, right)))
        for held, holder in pairs:
            session.add(
                supersede_rest(
                    await _raw(session, held),
                    await _raw(session, holder),
                    fingerprints=(left, left),
                )
            )
    warm = await oracle.warm(DAY, *civil, remote)
    assert [item.cell["value"] for item in warm[:4]] == [61, 60, 61, 62]
    async with sessions.begin() as session:
        session.add_all(
            RawSourceDevice(
                data_type=REST, fingerprint=fp, device=left, decided_at=T0 + timedelta(days=2)
            )
            for fp in (left, right)
        )
    # The join hides a=61 on DAY; the equal-fingerprint days and their remote date stay current.
    await oracle.verify({DAY: 59})


async def check_correction_expires_old_and_new_civil_days(sessions, oracle):
    await store(sessions, REST, discordant_rest("a", hours=48))
    following = DAY + timedelta(days=1)
    first, second = await oracle.warm(DAY, following)
    assert (first.cell["value"], second.cell["value"]) == (61, None)
    await store(sessions, REST, discordant_rest("a", hours=48, day=following))
    # The physical day stays fixed. Warm 61 stays on the old key and warm absence on the new key.
    await oracle.verify({DAY: None, following: 61})


async def check_rejected_remote_zero_expires_input_accounting(sessions, oracle):
    await store(sessions, REST, summary(REST, "b", beatsPerMinute=59))
    (warm,) = await oracle.warm(DAY)
    assert warm.cell["value"] == 59
    async with sessions() as session:
        # Native UUID text includes four hyphens; the test engine stores hex.
        hyphens = 4 if database(session).raw_json_respells_numbers else 0
    assert (warm.result["input_rows"], warm.result["input_bytes"]) == (1, 234 + hyphens)
    await store(sessions, REST, discordant_rest("a", value=0))
    async with sessions() as session:
        zero = await _raw(session, discordant_rest("a", value=0))
        stored = zero.id, zero.payload_hash, zero.source_start_time, zero.source_end_time

    def joined(warm):
        """The warm stream with the remote zero as a named null diagnostic (E1 join): same
        single measured stream and value, a's observation appended, the two uncertainties."""
        identifier, digest, start, end = stored
        expected = copy.deepcopy(warm)
        (resting,) = expected
        assert [row["record"] for row in resting["observations"]] == [
            "synthetic/daily-resting-heart-rate/b"
        ]
        resting["observations"].append(
            {
                "assumptions": ["zero_measurement:beatsPerMinute"],
                "evidence_id": f"raw.google.{identifier}.{digest}",
                "field": "beatsPerMinute",
                "record": "synthetic/daily-resting-heart-rate/a",
                "source_day": DAY.isoformat(),
                "source_end": _utc_text(end),
                "source_start": "2026-09-30T00:00:00+00:00",
                "source_timezone": None,
                "value": None,
            }
        )
        resting["uncertainties"] = ["missing_observations", "zero_measurement:beatsPerMinute"]
        return [("GOOGLE", 59)], expected

    # The writer stores a summary's end at its start (b's warm observation shows the same).
    assert _utc_text(stored[2]) == _utc_text(stored[3]) == "2026-09-30T00:00:00+00:00"
    # Warm 59 is still correct, but 1 row / 234 bytes are stale; fresh is 2 / 528.
    await oracle.verify({DAY: 59}, totals={DAY: (2, 528 + 2 * hyphens)}, stream=joined)


def _utc_text(moment):
    return None if moment is None else moment.replace(tzinfo=moment.tzinfo or UTC).isoformat()


async def check_remote_same_key_replacement(sessions, oracle, change, before, after):
    old = discordant_rest("a", hours=240)
    new = discordant_rest("a", hours=240)
    metric = RecordType(REST).json_key
    if change == "rejected-correction":
        new[metric]["beatsPerMinute"] = -1
    elif change == "payload-only":
        new[metric]["beatsPerMinute"] = 62
    elif change == "platform":
        new["dataSource"] = PHONE
        await store(sessions, REST, summary(REST, "b", beatsPerMinute=59))
    elif change == "valid-to-invalid":
        new[metric]["date"] = {"year": 2026, "month": 13, "day": 29}
    else:
        old[metric]["date"] = {"year": 2026, "month": 13, "day": 29}
    await store(sessions, REST, old)
    async with sessions.begin() as session:
        raw = await _raw(session, old)
        raw.last_seen_at = T0 + timedelta(days=1)
        if change == "platform":
            (await _raw(session, summary(REST, "b"))).last_seen_at = T0
    (warm,) = await oracle.warm(DAY)
    assert warm.cell["value"] == before
    await store(sessions, REST, new)
    # Warm 61 survives the negative correction and invalid date (fresh absence).
    # It also survives payload-only 62 and a switch to the phone (fresh Fitbit 59).
    # An invalid date becoming valid leaves warm absence instead of 61.
    await oracle.verify({DAY: after})


def _assert_move_receipt(document, member, witness=None):
    assert document["_scoped_input_members"] == ([] if member is None else [member])
    assert (document["input_rows"], document["input_bytes"]) == (
        (0, 0) if member is None else (1, member[2])
    )
    cell = document["selected"]["resting_bpm"]
    if witness is not None:
        assert cell["value"] == 61
        assert cell["evidence"]["ids"] == [witness]
        assert cell["method_version"] == "google/resting_bpm/beatsPerMinute/1"
    else:
        assert cell["value"] is None


async def _assert_charge_only_move(sessions, old_day, new_day, identifier, size):
    zone = ZoneInfo("UTC")
    sources = DashboardSources(metrics=("resting_bpm",))
    for day, expected in ((old_day, {}), (new_day, {("raw_health_data", identifier): size})):
        budget = DailyInputBudget(1, size)
        reads = {}
        trace = ArchiveTrace(budget=budget)
        async with sessions() as session:
            await google_daily_readers.read_summaries(
                session, daily_window(day, 1, zone), sources, reads, trace
            )
        assert reads == trace.scalars == {}
        assert budget.inputs == expected
        assert budget.size == sum(expected.values())
        assert budget.memberships == dict.fromkeys(expected, {"google.resting_bpm"})


async def check_physical_day_move_keeps_civil_day(sessions, oracle, monkeypatch):
    start = discordant_rest("a", hours=240)
    await store(sessions, REST, start)
    async with sessions() as session:
        raw = await _raw(session, start)
        identifier, old_hash = raw.id, raw.payload_hash
        hyphens = 4 if database(session).raw_json_respells_numbers else 0
    member = ["raw_health_data", str(identifier), 295 + hyphens, ["google.resting_bpm"]]
    old_day, new_day = (DAY + timedelta(days=offset) for offset in (10, 11))
    await oracle.warm(DAY, old_day, new_day)
    for context in oracle.contexts:
        selection = context.selection_key
        _assert_move_receipt(
            oracle.before[selection, DAY].result, member, f"raw.google.{identifier}.{old_hash}"
        )
        _assert_move_receipt(oracle.before[selection, old_day].result, member)
        _assert_move_receipt(oracle.before[selection, new_day].result, None)
    corrected = discordant_rest("a", hours=264)
    await store(sessions, REST, corrected)
    async with sessions() as session:
        raw = await _raw(session, corrected)
        assert raw.id == identifier and raw.payload_hash != old_hash
        witness = f"raw.google.{identifier}.{raw.payload_hash}"
    await _assert_charge_only_move(sessions, old_day, new_day, identifier, member[2])

    preflight = canonical_daily._admit_google
    receipts = {}

    async def record_preflight(session, request, budget):
        refused = await preflight(session, request, budget)
        if request.day in (old_day, new_day):
            receipts[request.selection_key, request.day] = (
                budget.inputs.copy(),
                budget.size,
                budget.memberships.copy(),
            )
        return refused

    monkeypatch.setattr(canonical_daily, "_admit_google", record_preflight)

    def check_receipt(day, document):
        _assert_move_receipt(
            document, None if day == old_day else member, witness if day == DAY else None
        )
        if day in (old_day, new_day):
            key = document["selection_key"], day
            expected = {} if day == old_day else {("raw_health_data", identifier): member[2]}
            assert receipts[key] == (
                expected,
                sum(expected.values()),
                dict.fromkeys(expected, {"google.resting_bpm"}),
            )

    # Warm civil 61 has the old evidence and physical receipts are 1/0 instead of 0/1.
    await oracle.verify({DAY: 61, old_day: None, new_day: None}, check_receipt=check_receipt)


async def check_sighting_withdrawal_and_byte_tie(sessions, oracle, change):
    next_day = _NEXT
    a = discordant_rest("Z", hours=240)
    b = discordant_rest("a", hours=240, value=59)
    c = discordant_rest("other-Z", day=next_day, hours=264, value=62)
    d = discordant_rest("other-a", day=next_day, hours=264, value=58)
    single_day, no_cross_day = DAY - timedelta(days=4), DAY - timedelta(days=3)
    single = discordant_rest("single", day=single_day, hours=240, value=64)
    lower = discordant_rest("lower", day=no_cross_day, hours=240, value=57)
    higher = discordant_rest("higher", day=no_cross_day, hours=240, value=63)
    await store(sessions, REST, a, b, c, d, single, lower, higher)
    async with sessions.begin() as session:
        for record in (a, b, c, d, single, lower, higher):
            (await _raw(session, record)).last_seen_at = T0
        (await _raw(session, higher)).last_seen_at = T0 + timedelta(days=3)
        row = await _raw(session, a)
        session.add(RawHealthDataSeen(raw_id=row.id, last_seen_at=T0 + timedelta(days=2)))
    first, second, lone, same = await oracle.warm(DAY, next_day, single_day, no_cross_day)
    assert [item.cell["value"] for item in (first, second, lone, same)] == [61, 58, 64, 63]
    async with sessions.begin() as session:
        row = await _raw(session, a)
        seen = await session.get(RawHealthDataSeen, row.id)
        assert seen is not None
        if change == "reassign":
            seen.raw_id = (await _raw(session, c)).id
        else:
            seen.last_seen_at = T0
        for record in (single, lower):
            session.add(
                RawHealthDataSeen(
                    raw_id=(await _raw(session, record)).id, last_seen_at=T0 + timedelta(days=1)
                )
            )
    # Warm 61 survives loss of the side sighting; the byte-order tie belongs to a=59.
    # On reassignment the second day still serves 58 instead of the newly sighted 62.
    # A later sighting of a lone summary or of one that stays behind its rival changes no
    # value, but every sighting change expires its day (no arm compares ranks).
    resighted = {single_day: 64, no_cross_day: 63}
    await oracle.verify(
        {DAY: 59, next_day: 62, **resighted} if change == "reassign" else {DAY: 59, **resighted}
    )


async def check_normalized_quarantine_membership(sessions, oracle, change):
    a = discordant_rest("a", hours=240)
    b = discordant_rest("b", hours=264, day=_NEXT, value=62)
    await store(sessions, REST, a, b)
    async with sessions.begin() as session:
        normalized = await _normalized_rest(session, a)
        assert normalized is not None
        if change == "insert":
            await session.delete(normalized)
        else:
            normalized.is_quarantined = True
        if change == "key-move":
            await session.delete(await _normalized_rest(session, b))
    first, second = await oracle.warm(DAY, _NEXT)
    assert (first.cell["value"], second.cell["value"]) == (61 if change == "insert" else None, 62)
    async with sessions.begin() as session:
        if change == "insert":
            session.add(
                RestingHeartRate(
                    google_data_point_id=a["name"], timestamp=T0, bpm=61, is_quarantined=True
                )
            )
        elif change == "delete":
            await session.delete(await _normalized_rest(session, a))
        else:
            (await _normalized_rest(session, a)).google_data_point_id = b["name"]
    # Insert leaves warm 61 instead of absence. Delete leaves warm absence instead of 61.
    # A key move also leaves warm 62 on the newly quarantined second day instead of absence.
    await oracle.verify(
        {DAY: 61, _NEXT: None}
        if change == "key-move"
        else {DAY: 61 if change == "delete" else None}
    )


async def check_identity_endpoints_on_distinct_civil_days(sessions, oracle, change):
    a = discordant_rest("a", hours=240)
    b = discordant_rest("b", hours=264, day=_NEXT, value=62)
    await store(sessions, REST, a, b)
    left, right = "a" * 64, "b" * 64
    linked = change.startswith("split") or change in ("delete", "quarantine")
    async with sessions.begin() as session:
        held, holder = await _raw(session, a), await _raw(session, b)
        if change in ("delete", "quarantine"):
            session.add(supersede_rest(held, holder))
        elif change != "link":
            session.add(supersede_rest(held, holder, fingerprints=(left, right)))
            session.add_all(
                RawSourceDevice(data_type=REST, fingerprint=fp, device=device, decided_at=T0)
                for fp, device in ((left, left), (right, left if linked else right))
            )
    first, second = await oracle.warm(DAY, _NEXT)
    assert (first.cell["value"], second.cell["value"]) == (None if linked else 61, 62)
    async with sessions.begin() as session:
        held, holder = await _raw(session, a), await _raw(session, b)
        if change == "link":
            session.add(supersede_rest(held, holder))
        elif change == "delete":
            holder.source_deleted_at = T0 + timedelta(days=2)
        elif change == "quarantine":
            holder.is_quarantined = True
        else:
            fp, other = (left, right) if change.endswith("-left") else (right, left)
            device = right if linked else other
            session.add(
                RawSourceDevice(
                    data_type=REST, fingerprint=fp, device=device, decided_at=T0 + timedelta(days=2)
                )
            )
    # Link and join leave warm 61 instead of absence. Splitting leaves warm absence instead of 61.
    # Deletion or quarantine of the holder leaves stale absence/62 instead of fresh 61/absence.
    await oracle.verify(
        {DAY: 61 if linked else None, _NEXT: None if change in ("delete", "quarantine") else 62}
    )


async def check_reactivated_holder_hides_point_on_another_civil_day(sessions, oracle, change):
    a = discordant_rest("a", hours=240)
    b = discordant_rest("b", hours=264, day=_NEXT, value=62)
    await store(sessions, REST, a, b)
    async with sessions.begin() as session:
        held, holder = await _raw(session, a), await _raw(session, b)
        session.add(supersede_rest(held, holder))
        if change == "source-revive":
            holder.source_deleted_at = T0 + timedelta(days=2)
        else:
            holder.is_quarantined = True
    first, second = await oracle.warm(DAY, _NEXT)
    assert (first.cell["value"], second.cell["value"]) == (61, None)
    async with sessions.begin() as session:
        holder = await _raw(session, b)
        if change == "source-revive":
            holder.source_deleted_at = None
        else:
            holder.is_quarantined = False
    # Warm 61/absence survives reactivation. Fresh is absence/62.
    await oracle.verify({DAY: None, _NEXT: 62})


async def _canonical(sessions, *days):
    async with sessions() as session:
        rows = [await session.get(DerivedDay, (day, "UTC", CANONICAL_METHOD)) for day in days]
        return {row.day: (row.revision, row.built_revision) for row in rows}


async def check_canonical_civil_expiry(sessions, write):
    """The canonical generation reads the same civil relation, so the civil arms expire it too."""
    if write == "late-insert":
        await store(sessions, REST, summary(REST, "b", beatsPerMinute=59))
        expected = (DAY,)
    elif write == "civil-move":
        await store(sessions, REST, discordant_rest("a", hours=48))
        expected = (DAY, _NEXT)
    else:
        await store(
            sessions,
            REST,
            discordant_rest("a", hours=240),
            discordant_rest("b", hours=264, day=_NEXT, value=62),
        )
        async with sessions.begin() as session:
            held, holder = (
                await _raw(session, discordant_rest("a")),
                await _raw(session, discordant_rest("b")),
            )
            session.add(supersede_rest(held, holder))
        expected = (DAY, _NEXT)
    days = (*expected, _CONTROL)
    for day in days:
        async with sessions.begin() as session:
            await rebuild_day(session, day, "UTC")
    before = await _canonical(sessions, *days)
    assert all(revision == built for revision, built in before.values())
    if write == "late-insert":
        await store(sessions, REST, discordant_rest("a"))
    elif write == "civil-move":
        await store(sessions, REST, discordant_rest("a", hours=48, day=_NEXT))
    else:
        async with sessions.begin() as session:
            (await _raw(session, discordant_rest("b"))).is_quarantined = True
    after = await _canonical(sessions, *days)
    for day in expected:
        assert after[day][0] > after[day][1] == before[day][1], day
    assert after[_CONTROL] == before[_CONTROL]


async def check_unchanged_sightings_expire_nothing(sessions, oracle):
    """Rewriting a summary's raw or side sighting with the same time is no change: no day of
    any method expires, and the warm documents stay current."""
    from sqlalchemy import text

    a, b = discordant_rest("a", hours=24), summary(REST, "b", beatsPerMinute=59)
    await store(sessions, REST, a, b)
    async with sessions.begin() as session:
        row, other = await _raw(session, a), await _raw(session, b)
        row.last_seen_at = other.last_seen_at = T0
        session.add(RawHealthDataSeen(raw_id=other.id, last_seen_at=T0 + timedelta(hours=1)))
    await oracle.warm(DAY)
    async with sessions.begin() as session:
        for statement in (
            "UPDATE raw_health_data SET last_seen_at = last_seen_at",
            "UPDATE raw_health_data_seen SET last_seen_at = last_seen_at",
        ):
            await session.execute(text(statement))
    for context in oracle.contexts:
        for day in (DAY, _CONTROL):
            key = context.selection_key, day
            assert await _read_revision(sessions, context, day) == oracle.before[key], key
