"""P07/P08: selection evidence reaches Umay only as installation-keyed tags (invented values).

Each surface test plays the recipient: it sees Umay replies and the P10 archive pages, guesses
the hidden Garmin account member (or an Apple file reference), and searches for a delivered
value that a guess reproduces. The same search over the server's internal plain values must
succeed: that positive control proves the oracle would work if the value were sent."""

import base64
import hashlib
import hmac
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from apple_norm_records import quantity
from derived_records import DAY, T0
from garmin_records import heart_rate, sleep, store_page
from sqlalchemy import select
from support.archive_evidence import protected_witness, selection_tag
from support.selection_oracle import KeyedOracle
from support.selection_recipient import (
    ACCOUNT_MEMBER,
    DIRECT,
    INVENTED_PK,
    apple_guess,
    archive_bodies,
    around,
    delivered,
    direct_ids,
    evidence_groups,
    garmin_guess,
    keyed_settings,
    plain_groups,
    plain_session,
    plainify,
    search,
    strings,
)
from test_apple_readers import ingest

from app.core.normalization import payload_hash
from app.core.plugin_evidence_codec import evidence_for
from app.models.apple import AppleRawRecord
from app.models.garmin import GarminRawRecord
from app.services.interpretation.interpretation_inputs import (
    MeasurementSnapshot,
    _input_fingerprint,
)
from app.services.providers.garmin_normalize import normalize_window
from app.services.umay.codex_health import read_health

RADIUS = 2_000
UTC_QUERY = {"timezone": "UTC"}
MEMBER_PATHS = (".ids[]", ".record", ".evidence_id", ".evidence_members[]")
MEMBER_PATHS += (".x_records[]", ".y_records[]")
DIGEST_PATHS = (".digest", ".evidence_digest", ".x_evidence_digest", ".y_evidence_digest")
SESSION_PATHS = (".session_id", ".main_session_id")
CHOICE_PATHS = {
    ".derived.days[].result.sleep.main_session_key",
    ".derived.days[].result.sleep.sessions[].key",
    ".summaries[].main_session_key",
    ".summaries[].sessions[].session_key",
}


def test_sleep_choice_known_vector():
    from app.core.archive_evidence import ArchiveEvidence

    preimage = (
        "GOOGLE\nFITBIT\ngoogle/sleep/estimate/1\n"
        "2031-02-02T23:00:00.000000Z\n2031-02-03T07:00:00.000000Z"
    )
    local = hashlib.sha256(preimage.encode()).hexdigest()[:32]
    assert "sleep." + local == "sleep.575e6876087bf7bc781942e959f29911"
    message = b"digest\x00sleep-choice\x00" + local.encode("ascii")
    wire = hmac.digest(bytes(range(32)), message, "sha256").hex()[:32]
    assert "sleep." + wire == "sleep.2f70ae80bd3c7a9cd2a882349a8dbb77"
    assert ArchiveEvidence(bytes(range(32))).sleep_choice("sleep." + local) == "sleep." + wire


def window(first, last):
    return {"start_date": str(first), "end_date": str(last), **UTC_QUERY}


def garmin_sleep(day, pk=INVENTED_PK, seconds=28_800):
    start = datetime(day.year, day.month, day.day, tzinfo=UTC) - timedelta(hours=1)
    ms = int(start.timestamp() * 1000)
    return sleep(day, seconds=seconds) | {
        ACCOUNT_MEMBER: pk,
        "sleepStartTimestampGMT": ms,
        "sleepEndTimestampGMT": ms + seconds * 1000,
    }


async def seed_garmin(sessions, count, *, pk=INVENTED_PK, with_sleep=True):
    days = [DAY - timedelta(days=n) for n in range(count)]
    for n, day in enumerate(days):
        body = heart_rate(day) | {ACCOUNT_MEMBER: pk, "restingHeartRate": 50 + n % 5}
        await store_page(sessions, "heart-rate", [body], T0 + timedelta(minutes=n))
        if with_sleep:
            await store_page(
                sessions, "sleep", [garmin_sleep(day, pk)], T0 + timedelta(hours=1, minutes=n)
            )
    async with sessions.begin() as session:
        await normalize_window(session, days[-1] - timedelta(days=1), DAY + timedelta(days=1))
    return days


async def stored_members(sessions, model=GarminRawRecord, provider="garmin"):
    async with sessions() as session:
        rows = (await session.execute(select(model.id, model.body_sha256))).all()
    return {f"raw.{provider}.{identifier}.{sha}" for identifier, sha in rows} | {
        sha for _, sha in rows
    }


async def recipient(sessions, settings, first, last):
    bodies = await archive_bodies(sessions, settings, "garmin", str(first), str(last))
    assert bodies and all(ACCOUNT_MEMBER not in body for body in bodies.values())
    return garmin_guess(bodies)


def member_search(guess, values):
    def hit(candidate):
        guess.apply(candidate)
        return any(
            member in values or member.rsplit(".", 1)[1] in values
            for member in guess.members.values()
        )

    return search(around(INVENTED_PK, RADIUS), hit)


def digest_search(guess, reply, values):
    groups = evidence_groups(reply) + [[f"raw.garmin.{i}.{'0' * 64}"] for i in guess.bodies]

    def hit(candidate):
        guess.apply(candidate)
        return bool(plain_groups(guess, groups) & values)

    return search(around(INVENTED_PK, RADIUS), hit)


def assert_closed(result, label):
    assert result.found is None, f"{label}: recovered {result.found} after {result.tried} guesses"
    assert result.tried == 2 * RADIUS + 1


def assert_control(guess, internal):
    # Positive control: the same search on the server's plain stored values finds the id.
    assert member_search(guess, internal).found == INVENTED_PK


async def test_s1_daily_member_ids_confirm_no_guess(sessions):
    settings = keyed_settings()
    days = await seed_garmin(sessions, 3)
    reply = await read_health(
        sessions, {"action": "daily", **window(days[-1], DAY)}, settings=settings
    )
    values = delivered(reply, *MEMBER_PATHS)
    assert direct_ids(reply), "the daily reply must still carry Garmin member ids"
    guess = await recipient(sessions, settings, days[-1], DAY)
    assert_closed(member_search(guess, values), "daily members")
    assert_control(guess, await stored_members(sessions))


async def test_s2_daily_selection_digests_confirm_no_guess(sessions):
    settings = keyed_settings()
    days = await seed_garmin(sessions, 3)
    reply = await read_health(
        sessions, {"action": "daily", **window(days[-1], DAY)}, settings=settings
    )
    values = delivered(reply, *DIGEST_PATHS)
    assert any(path.startswith(".days[].selection.") for path, _ in strings(reply))
    guess = await recipient(sessions, settings, days[-1], DAY)
    assert_closed(digest_search(guess, reply, values), "daily digests")
    internal = {evidence_for([m]).digest for m in await stored_members(sessions) if "." in m}
    assert digest_search(guess, reply, internal).found == INVENTED_PK


@pytest.mark.parametrize("action", ["baseline", "analyze", "relationship"])
async def test_s3_default_selected_interpretation_digest_confirms_no_guess(sessions, action):
    settings = keyed_settings()
    days = await seed_garmin(sessions, 3, with_sleep=False)
    query = window(days[-1], DAY) | {"action": action, "metric": "resting_bpm"}
    if action == "relationship":
        query["other_metric"] = "resting_bpm"
    reply = await read_health(sessions, query, settings=settings)
    cells = reply["selected_interpretation"]["cells"]
    assert any("evidence_digest" in cell for cell in cells), reply
    values = delivered(reply["selected_interpretation"], ".evidence_digest")
    guess = await recipient(sessions, settings, days[-1], DAY)
    assert_closed(digest_search(guess, reply, values), f"{action} selected_interpretation")


async def test_s4_relationship_pairs_confirm_no_guess(sessions):
    settings = keyed_settings()
    days = await seed_garmin(sessions, 20, with_sleep=False)
    query = window(days[-1], DAY) | {
        "action": "relationship",
        "metric": "resting_bpm",
        "other_metric": "resting_bpm",
        "basis": "selected",
    }
    reply = await read_health(sessions, query, settings=settings)
    assert any(summary["pairs"] for summary in reply["summaries"]), reply
    guess = await recipient(sessions, settings, days[-1], DAY)
    members = delivered(reply, ".x_records[]", ".y_records[]")
    assert_closed(member_search(guess, members), "relationship records")
    digests = delivered(reply, ".x_evidence_digest", ".y_evidence_digest")
    assert digests
    assert_closed(digest_search(guess, reply, digests), "relationship digests")


@pytest.mark.parametrize("basis", ["selected", "streams"])
@pytest.mark.parametrize("action", ["baseline", "analyze"])
async def test_s5_explicit_basis_evidence_confirms_no_guess(sessions, action, basis):
    settings = keyed_settings()
    days = await seed_garmin(sessions, 30, with_sleep=False)
    query = window(DAY - timedelta(days=2), DAY) | {
        "action": action,
        "metric": "resting_bpm",
        "basis": basis,
        "lookback_days": 14,
    }
    reply = await read_health(sessions, query, settings=settings)
    assert reply.get("summaries"), reply
    guess = await recipient(sessions, settings, days[-1], DAY)
    assert_closed(member_search(guess, delivered(reply, ".record")), f"{action}/{basis} records")
    digests = delivered(reply, ".evidence_digest")
    assert digests
    assert_closed(digest_search(guess, reply, digests), f"{action}/{basis} digests")


async def test_s6_selected_sleep_evidence_confirms_no_guess(sessions):
    settings = keyed_settings()
    await seed_garmin(sessions, 1)
    query = window(DAY, DAY) | {"action": "sleep", "basis": "selected"}
    reply = await read_health(sessions, query, settings=settings)
    (summary,) = reply["summaries"]
    assert summary["kind"] == "selected_sleep" and summary["sessions"], reply
    guess = await recipient(sessions, settings, DAY, DAY)
    assert_closed(member_search(guess, delivered(reply, ".ids[]")), "selected sleep ids")
    assert_closed(digest_search(guess, reply, delivered(reply, ".digest")), "selected sleep digest")


@pytest.mark.parametrize("action", ["daily", "sleep"])
async def test_s7_session_ids_confirm_no_guess(sessions, action):
    settings = keyed_settings()
    await seed_garmin(sessions, 1)
    query = window(DAY, DAY) | {"action": action}
    if action == "sleep":
        query["basis"] = "selected"
    reply = await read_health(sessions, query, settings=settings)
    if action == "daily":
        intervals = reply["derived"]["days"][0]["result"]["sleep"]["sessions"]
    else:
        intervals = reply["summaries"][0]["sessions"]
        assert reply["summaries"][0]["main_session_id"] == intervals[0]["session_id"]
    assert intervals
    values = delivered(reply, *SESSION_PATHS)
    guess = await recipient(sessions, settings, DAY, DAY)

    def hit(candidate):
        guess.apply(candidate)
        return any(
            plain_session(guess, interval, interval["evidence"]["ids"]) in values
            for interval in intervals
        )

    assert_closed(search(around(INVENTED_PK, RADIUS), hit), f"{action} session_id")


async def test_s8_apple_member_with_a_file_reference_confirms_no_guess(sessions):
    """Surface 8: a daily Apple contributor that holds a file reference is filtered on its
    archive page; its daily member must not let a recipient test guessed file names."""
    settings = keyed_settings()
    hidden = "workout-routes/route_0712.gpx"
    start = datetime(DAY.year, DAY.month, DAY.day, 9, tzinfo=UTC)
    await ingest(
        sessions,
        quantity(
            "StepCount",
            321,
            "count",
            start,
            start + timedelta(hours=1),
            children=[{"tag": "FileReference", "path": hidden, "valid": True}],
        ),
    )
    reply = await read_health(sessions, {"action": "daily", **window(DAY, DAY)}, settings=settings)
    assert direct_ids(reply, "apple"), "the Apple contributor must reach the daily reply"
    request = {
        "action": "records",
        "archive_protocol": "bounded/1",
        **window(DAY, DAY),
        "provider": "apple",
    }
    request.pop("timezone")
    page = await read_health(sessions, request, settings=settings)
    (record,) = page["records"]
    assert record["payload_policy"] == "apple_file_references_omitted"
    assert hidden not in json.dumps(record["payload"])
    assert record["payload"]["children"] == [{"tag": "FileReference", "valid": True}]
    guess = apple_guess({int(record["evidence_id"].split(".")[2]): record["payload"]})
    names = [f"workout-routes/route_{h:02d}{m:02d}.gpx" for h in range(24) for m in range(60)]

    def hit_in(values):
        def hit(candidate):
            guess.apply(candidate)
            return any(member in values for member in guess.members.values())

        return hit

    found = search(names, hit_in(delivered(reply, *MEMBER_PATHS)))
    assert found.found is None and found.tried == len(names)
    groups = evidence_groups(reply)

    def digest_hit(candidate):
        guess.apply(candidate)
        return bool(plain_groups(guess, groups) & delivered(reply, *DIGEST_PATHS))

    assert search(names, digest_hit).found is None
    control = await stored_members(sessions, AppleRawRecord, "apple")
    assert search(names, hit_in(control)).found == hidden


async def cursor_case(sessions, settings):
    await seed_garmin(sessions, 20, with_sleep=False)
    query = window(DAY - timedelta(days=2), DAY) | {
        "action": "baseline",
        "metric": "resting_bpm",
        "basis": "streams",
        "lookback_days": 14,
        "limit": 1,
    }
    first = await read_health(sessions, query, settings=settings)
    assert first["next_cursor"], first
    summaries, cursor = list(first["summaries"]), first["next_cursor"]
    while cursor:
        page = await read_health(sessions, query | {"cursor": cursor}, settings=settings)
        summaries += page["summaries"]
        cursor = page["next_cursor"]
    cells = {}
    for offset in range(0, 21, 3):
        last = DAY - timedelta(days=offset)
        daily = await read_health(
            sessions,
            {"action": "daily", **window(last - timedelta(days=2), last)},
            settings=settings,
        )
        assert daily["derived"]["detail"] == "full"
        cells |= {day["date"]: day for day in daily["derived"]["days"]}
    return query, first, summaries, cells, daily["derived"]["selection_key"]


async def test_s9_interpretation_cursor_snapshot_confirms_no_guess(sessions):
    """Surface 9, tried first (scope report: read only): in a Garmin-only archive the cursor
    snapshot is rebuilt from replies alone, so it is an oracle unless it is keyed."""
    settings = keyed_settings()
    query, first, summaries, cells, selection = await cursor_case(sessions, settings)
    _, _, snapshot, _ = json.loads(base64.urlsafe_b64decode(first["next_cursor"]))
    empty = _input_fingerprint([], set(), [], [], manual=MeasurementSnapshot([], set(), []))
    read_first = DAY - timedelta(days=2 + query["lookback_days"])
    dates = [str(read_first + timedelta(days=n)) for n in range((DAY - read_first).days + 1)]
    guess = await recipient(sessions, settings, DAY - timedelta(days=20), DAY)

    def state(candidate):
        guess.apply(candidate)
        days = [
            (day, cells[day]["revision"], plainify(guess, cells[day]["result"]["selected"]))
            for day in dates
        ]
        return payload_hash(
            [
                empty,
                plainify(guess, summaries),
                ("source-daily/14", "source-daily/15"),
                [selection, days],
            ]
        )

    radius = 300
    result = search(around(INVENTED_PK, radius), lambda candidate: state(candidate) == snapshot)
    assert result.found is None and result.tried == 2 * radius + 1
    # Control: the rebuild with the true value reproduces the server's own plain snapshot
    # exactly (the delivered one is that snapshot sealed under the installation key), so the
    # same search would succeed if the plain snapshot were sent.
    assert snapshot == selection_tag("cursor", state(INVENTED_PK), settings=settings)


async def test_same_looking_but_different_versions_get_different_tags(sessions):
    """Two stored versions whose delivered bodies are byte-identical (only the omitted account
    member differs) get different member ids and selection tags, each equal to its own page."""
    settings = keyed_settings()
    seen = []
    for pk in (111_111_111, 111_111_112):
        body = heart_rate(DAY) | {ACCOUNT_MEMBER: pk}
        await store_page(sessions, "heart-rate", [body], T0 + timedelta(minutes=len(seen)))
        async with sessions.begin() as session:
            await normalize_window(session, DAY - timedelta(days=1), DAY + timedelta(days=1))
        page = await read_health(
            sessions,
            {
                "action": "records",
                "archive_protocol": "bounded/1",
                "start_date": str(DAY),
                "end_date": str(DAY),
                "provider": "garmin",
                "data_type": "heart-rate",
            },
            settings=settings,
        )
        (record,) = page["records"]
        daily = await read_health(
            sessions, {"action": "daily", **window(DAY, DAY)}, settings=settings
        )
        cell = daily["derived"]["days"][0]["result"]["selected"]["resting_bpm"]
        (member,) = cell["evidence"]["ids"]
        assert member == record["evidence_id"]
        tag = daily["days"][0]["selection"]["resting_bpm"]["evidence"]["digest"]
        seen.append((record["payload"], member, tag, cell["evidence"]["digest"]))
        guess = garmin_guess({int(member.split(".")[2]): record["payload"]})
        values = delivered(daily)

        def hit(candidate, guess=guess, values=values):
            guess.apply(candidate)
            return any(
                m in values or evidence_for([m]).digest in values for m in guess.members.values()
            )

        assert search(around(pk, RADIUS), hit).found is None
    (first_body, first_member, first_tag, first_digest), (second_body, *second) = seen
    assert first_body == second_body
    assert first_member != second[0] and first_tag != second[1]
    assert first_tag == first_digest and second[1] == second[2]


async def test_different_looking_but_same_version_gets_one_tag(sessions):
    """One stored Garmin version reached through every selection surface gives one tag."""
    settings = keyed_settings()
    days = await seed_garmin(sessions, 20, with_sleep=False)
    query = window(DAY, DAY)
    daily = await read_health(sessions, {"action": "daily", **query}, settings=settings)
    tags = {
        daily["days"][0]["selection"]["resting_bpm"]["evidence"]["digest"],
        daily["derived"]["days"][0]["result"]["selected"]["resting_bpm"]["evidence"]["digest"],
    }
    baseline = await read_health(
        sessions, query | {"action": "baseline", "metric": "resting_bpm"}, settings=settings
    )
    tags |= {cell["evidence_digest"] for cell in baseline["selected_interpretation"]["cells"]}
    relationship = await read_health(
        sessions,
        window(days[-1], DAY)
        | {
            "action": "relationship",
            "metric": "resting_bpm",
            "other_metric": "resting_bpm",
            "basis": "selected",
        },
        settings=settings,
    )
    pairs = [pair for summary in relationship["summaries"] for pair in summary["pairs"]]
    tags |= {
        pair[side]
        for pair in pairs
        if pair["x_date"] == str(DAY)
        for side in ("x_evidence_digest", "y_evidence_digest")
    }
    explicit = await read_health(
        sessions,
        query
        | {"action": "baseline", "metric": "resting_bpm", "basis": "streams", "lookback_days": 14},
        settings=settings,
    )
    member = daily["derived"]["days"][0]["result"]["selected"]["resting_bpm"]["evidence"]["ids"][0]
    (summary,) = [row for row in explicit["summaries"] if row["date"] == str(DAY)]
    one_day = evidence_for([member])
    assert len(tags) == 1, tags
    page = await archive_bodies(sessions, settings, "garmin", str(DAY), str(DAY), "heart-rate")
    async with sessions() as session:
        ((identifier, sha),) = (
            await session.execute(
                select(GarminRawRecord.id, GarminRawRecord.body_sha256).where(
                    GarminRawRecord.id == int(member.split(".")[2])
                )
            )
        ).all()
    assert identifier in page
    assert member == protected_witness("garmin", "direct", identifier, sha, settings=settings)
    plain_member = f"raw.garmin.{identifier}.{sha}"
    assert tags == {selection_tag("set", evidence_for([plain_member]).digest, settings=settings)}
    assert one_day.count == 1 and summary["evidence"]
    # Two members fed in both insertion orders give one tag.
    other = f"raw.garmin.{identifier + 1}.{'1' * 64}"
    both = {evidence_for([plain_member, other]).digest, evidence_for([other, plain_member]).digest}
    assert len(both) == 1
    assert len({selection_tag("set", digest, settings=settings) for digest in both}) == 1


def test_member_pattern_matches_both_direct_archives():
    assert DIRECT.fullmatch(f"raw.garmin.12.{'a' * 64}")
    assert DIRECT.fullmatch(f"raw.apple.3.{'b' * 64}")
    assert not DIRECT.fullmatch(f"raw.google.12.{'a' * 64}")


async def test_key_epoch_and_stale_cursors(sessions, monkeypatch):
    """Two UI tokens: different tags, equal fields, counts and lengths. A cursor issued under
    token 1, and one in the pre-change plain form, each return stale_cursor once; a fresh
    listing then pages normally."""
    from app.services.interpretation import health_interpretation

    one, two = keyed_settings(b"synthetic epoch one"), keyed_settings(b"synthetic epoch two")
    query, first, *_ = await cursor_case(sessions, one)
    daily = {"action": "daily", **window(DAY - timedelta(days=2), DAY)}
    replies = {
        name: [await read_health(sessions, request, settings=s) for s in (one, two)]
        for name, request in (("daily", daily), ("baseline", query))
    }
    for left, right in replies.values():
        assert json.dumps(left) != json.dumps(right)
        assert len(json.dumps(left).encode()) == len(json.dumps(right).encode())
        paths = [path for path, _ in strings(left)]
        assert paths == [path for path, _ in strings(right)]
        for (_, a), (_, b) in zip(strings(left), strings(right), strict=True):
            assert len(a) == len(b)
    stale = await read_health(sessions, query | {"cursor": first["next_cursor"]}, settings=two)
    assert stale["code"] == "stale_cursor"
    fresh = await read_health(sessions, query, settings=two)
    follow = await read_health(sessions, query | {"cursor": fresh["next_cursor"]}, settings=two)
    assert follow["summary_offset"] == 1 and "code" not in follow
    # A cursor issued before this change (plain snapshot) is stale once under the keyed server.
    keyed_snapshot = health_interpretation.CursorBinding.snapshot
    with monkeypatch.context() as patch:
        patch.setattr(
            health_interpretation.CursorBinding, "snapshot", lambda self, state: payload_hash(state)
        )
        old = await read_health(sessions, query, settings=one)
    assert health_interpretation.CursorBinding.snapshot is keyed_snapshot
    _, _, plain, _ = json.loads(base64.urlsafe_b64decode(old["next_cursor"]))
    _, _, keyed, _ = json.loads(base64.urlsafe_b64decode(first["next_cursor"]))
    assert keyed == selection_tag("cursor", plain, settings=one) != plain
    again = await read_health(sessions, query | {"cursor": old["next_cursor"]}, settings=one)
    assert again["code"] == "stale_cursor"
    restarted = await read_health(sessions, query, settings=one)
    assert restarted["next_cursor"] == first["next_cursor"]
    resumed = await read_health(
        sessions, query | {"cursor": restarted["next_cursor"]}, settings=one
    )
    assert "code" not in resumed and resumed["summary_offset"] == 1


async def test_tokenless_development_reads_are_keyed(sessions):
    """Loopback development without a UI token keys with its per-process key, never plain."""
    settings = keyed_settings().model_copy(update={"app_ui_token": None})
    await seed_garmin(sessions, 1)
    reply = await read_health(sessions, {"action": "daily", **window(DAY, DAY)}, settings=settings)
    internal = await stored_members(sessions)
    assert direct_ids(reply) and not (delivered(reply) & internal)
    async with sessions() as session:
        rows = (
            await session.execute(select(GarminRawRecord.id, GarminRawRecord.body_sha256))
        ).all()
    expected = {protected_witness("garmin", "direct", i, sha, settings=settings) for i, sha in rows}
    members = {text for _, text in strings(reply) if DIRECT.fullmatch(text)}
    assert members and members <= expected
    again = await read_health(sessions, {"action": "daily", **window(DAY, DAY)}, settings=settings)
    assert again == reply


@pytest.mark.parametrize("action", ["daily", "baseline", "sleep", "intraday"])
async def test_missing_key_material_refuses_before_any_read(sessions, action):
    from app.models.derived import DerivedDay

    await seed_garmin(sessions, 1)
    missing = keyed_settings().model_copy(update={"app_ui_token": None, "app_env": "production"})
    query = {"action": action, **window(DAY, DAY)}
    if action == "sleep":
        query["basis"] = "selected"
    if action == "intraday":
        query["data_type"] = "heart-rate"
    reply = await read_health(sessions, query, settings=missing)
    assert reply["code"] == "archive_record_unavailable"
    assert reply["reason_codes"] == ["archive_record_unavailable"]
    async with sessions() as session:
        assert (await session.scalars(select(DerivedDay))).all() == []


def test_every_interpretation_summary_kind_is_mapped():
    from typing import get_args

    from app.core.archive_evidence import ArchiveEvidence
    from app.services.interpretation.interpretation_types import Summary
    from app.services.umay.selection_witness import SUMMARY_KINDS, SelectionWitness

    def members(alias):
        value = getattr(alias, "__value__", alias)
        found = get_args(value)
        return [item for member in found for item in members(member)] if found else [value]

    kinds = {get_args(model.model_fields["kind"].annotation) for model in members(Summary)}
    kinds = {kind for group in kinds for kind in group}
    assert kinds == SUMMARY_KINDS
    witness = SelectionWitness(ArchiveEvidence(bytes(32)))
    with pytest.raises(ValueError):
        witness.interpretation({"summaries": [{"kind": "unforeseen"}]})
    for broken in (f"raw.garmin.0.{'a' * 64}", f"raw.apple.1.{'A' * 64}", "raw.garmin.x"):
        with pytest.raises(ValueError):
            witness.member(broken)
    google = f"raw.google.{UUID(int=7)}.{'a' * 64}"
    assert witness.member(google) == google


async def identity_and_keyed(sessions, monkeypatch, requests, settings):
    """Each reply with every mapping replaced by identity (the base's values), then keyed."""
    from app.services.interpretation import health_interpretation
    from app.services.umay.selection_witness import SelectionWitness

    with monkeypatch.context() as patch:
        for name in ("member", "digest", "session", "choice"):
            patch.setattr(SelectionWitness, name, lambda self, value: value)
        patch.setattr(
            health_interpretation.CursorBinding, "snapshot", lambda self, state: payload_hash(state)
        )
        plain = [await read_health(sessions, request, settings=settings) for request in requests]
    keyed = [await read_health(sessions, request, settings=settings) for request in requests]
    return plain, keyed


def assert_same_but_tags(plain, keyed, settings):
    assert len(json.dumps(plain, ensure_ascii=False).encode()) == len(
        json.dumps(keyed, ensure_ascii=False).encode()
    )
    for (path, a), (other, b) in zip(strings(plain), strings(keyed), strict=True):
        assert path == other and len(a) == len(b), path
        if path in CHOICE_PATHS:
            assert b == KeyedOracle(settings).choice(a) != a, path
        elif a != b:
            assert path.endswith(MEMBER_PATHS + DIGEST_PATHS + SESSION_PATHS + (".next_cursor",)), (
                path
            )


@pytest.mark.parametrize("kind", ["summary", "single_omitted", "sparse"])
async def test_daily_budget_decisions_and_lengths_are_unchanged(sessions, monkeypatch, kind):
    """The daily card's detail, size_bytes and suggested range under keyed tags equal those of
    an identity-mapped run, at the budget fixtures tests/test_daily_derived_budget.py uses."""
    from test_daily_derived_budget import _seed_cached_replies, synthetic_production
    from test_daily_derived_budget import daily as daily_request

    from app.services.dashboard_views import selected_build

    days = {"summary": 3, "single_omitted": 1, "sparse": 2}[kind]
    first = DAY - timedelta(days=days - 1)
    settings = keyed_settings(healthos_sources="google")
    # The seeded synthetic streams were never produced from archive inputs: their own
    # fixture projections stand at the producer seam.
    productions = await _seed_cached_replies(
        sessions, selected_build.selected_build_context(settings), first, kind
    )
    synthetic_production(monkeypatch, productions)
    (plain,), (keyed,) = await identity_and_keyed(
        sessions, monkeypatch, [daily_request(first)], settings
    )
    for key in ("detail", "size_bytes", "suggested_range", "reason_codes"):
        assert plain["derived"].get(key) == keyed["derived"].get(key), key
    assert_same_but_tags(plain, keyed, settings)
    assert plain != keyed or kind == "sparse"


async def test_interpretation_lengths_and_cursors_are_unchanged(sessions, monkeypatch):
    settings = keyed_settings()
    days = await seed_garmin(sessions, 20)
    recent = window(DAY - timedelta(days=2), DAY)
    requests = [
        {"action": "daily", **recent},
        {"action": "baseline", "metric": "resting_bpm", **recent},
        {
            "action": "baseline",
            "metric": "resting_bpm",
            "basis": "streams",
            "lookback_days": 14,
            "limit": 1,
            **recent,
        },
        {
            "action": "analyze",
            "metric": "resting_bpm",
            "basis": "selected",
            "lookback_days": 14,
            **recent,
        },
        {
            "action": "relationship",
            "metric": "resting_bpm",
            "other_metric": "sleep_seconds",
            "basis": "selected",
            **window(days[-1], DAY),
        },
        {"action": "sleep", "basis": "selected", "limit": 1, **recent},
        {"action": "sleep", **recent},
    ]
    plain, keyed = await identity_and_keyed(sessions, monkeypatch, requests, settings)
    for left, right in zip(plain, keyed, strict=True):
        assert_same_but_tags(left, right, settings)
        assert left.get("code") == right.get("code")
        assert left.get("total_summaries") == right.get("total_summaries")
        assert bool(left.get("next_cursor")) == bool(right.get("next_cursor"))


async def test_owner_verifier_matches_local_plain_values(sessions):
    """D3-A: the owner matches a CSV/dashboard digest with Umay's tag through the verifier."""
    from app.services.umay.archive_evidence_verification import (
        BodyCheck,
        check_selection_member,
        verify_selection_tag,
    )

    settings, other = keyed_settings(), keyed_settings(b"synthetic other installation")
    await seed_garmin(sessions, 1)
    reply = await read_health(sessions, {"action": "daily", **window(DAY, DAY)}, settings=settings)
    cell = reply["derived"]["days"][0]["result"]["selected"]["resting_bpm"]
    (member,) = cell["evidence"]["ids"]
    async with sessions() as session:
        sha = await session.scalar(
            select(GarminRawRecord.body_sha256).where(
                GarminRawRecord.id == int(member.split(".")[2])
            )
        )
    plain = evidence_for([f"raw.garmin.{member.split('.')[2]}.{sha}"]).digest
    assert verify_selection_tag(settings, plain, cell["evidence"]["digest"])
    assert not verify_selection_tag(other, plain, cell["evidence"]["digest"])
    assert not verify_selection_tag(settings, "0" * 64, cell["evidence"]["digest"])
    assert not verify_selection_tag(settings, plain, cell["evidence"]["digest"], domain="session")
    assert not verify_selection_tag(settings, "not hex", cell["evidence"]["digest"])
    session_id = reply["derived"]["days"][0]["result"]["sleep"]["sessions"][0]["session_id"]
    assert len(session_id) == 66 and session_id.startswith("s.")
    async with sessions() as session:
        checked = await check_selection_member(session, settings, member)
        assert checked.verified and checked.body is BodyCheck.MATCHED
        assert not (await check_selection_member(session, other, member)).tag
        assert not (await check_selection_member(session, settings, f"raw.garmin.1.{sha}")).tag
        assert not (await check_selection_member(session, settings, "raw.google.1.x")).tag


async def test_d4_plugin_source_name_goes_in_clear_beside_its_code(
    sessions, monkeypatch, time_machine
):
    """D4-A, as the documents now say: a plugin reader's unknown source name leaves both as the
    unkeyed ``OTHER.`` code and in clear in the same reply, so that code protects nothing. The
    plugin's provider name is not sent in clear; its unkeyed code is left as decided and the
    documents say a guessed provider name can be checked against it."""
    from derived_records import steps, store
    from test_provider_scope import DAY as plugin_day
    from test_provider_scope import NOW, SAMPLE, enable_plugin

    from app.core.plugin_evidence_codec import canonical_digest

    time_machine.move_to(NOW, tick=False)
    enable_plugin(monkeypatch)
    await store(sessions, "steps", steps(count=913, start=SAMPLE))
    settings = keyed_settings(source_precedence_health="EXAMPLE_SENSOR,FITBIT")
    query = {"action": "daily", **window(plugin_day, plugin_day), "timezone": "Etc/GMT-1"}
    reply = await read_health(sessions, query, settings=settings)
    (row,) = reply["days"]
    live = row["selection"]["steps"]
    assert live["missing_reason"] == "plugin_reader_not_cached" and live["evidence"] is None
    code = "OTHER." + canonical_digest("source", "EXAMPLE_SENSOR")[:16]
    assert live["selected"]["source"] in {code, "EXAMPLE_SENSOR"}
    assert row["sources"]["steps"]["source"] == "EXAMPLE_SENSOR"
    provider = "OTHER." + canonical_digest("provider", "EXAMPLE")[:16]
    assert live["selected"]["provider"] == provider
    clear = [path for path, text in strings(reply) if text == "EXAMPLE" or ".EXAMPLE" in text]
    # The plugin's own provider name is not in the reply: its code stays testable (documented).
    assert clear == []


# Round 2 (review B1): a stream with more than one contributor sends ``record`` as
# ``evidence.<set digest>``. Both reproductions below build such a stream from invented data.


def plain_record_search(guess, reply, names):
    """Rebuild each multi-member observation's plain set digest from the delivered member ids
    and compare it with the delivered ``record`` and ``evidence.digest``."""
    observations = [
        row
        for group in (reply["derived"]["days"][0]["result"] or {}).get("streams", [])
        for row in group.get("observations", [])
        if len(row.get("evidence_members") or ()) > 1
    ]
    assert observations, "the reply must carry a multi-member observation"
    targets = {
        value.removeprefix("evidence.")
        for row in observations
        for value in (row["record"], row["evidence"]["digest"])
    }

    def hit(candidate):
        guess.apply(candidate)
        return any(
            evidence_for(guess.plain(m) for m in row["evidence_members"]).digest in targets
            for row in observations
        )

    return search(names, hit), observations


async def test_b1_apple_two_samples_record_confirms_no_guess(sessions):
    settings = keyed_settings()
    hidden = "workout-routes/route_0712.gpx"
    start = datetime(DAY.year, DAY.month, DAY.day, 9, tzinfo=UTC)
    reference = [{"tag": "FileReference", "path": hidden, "valid": True}]
    await ingest(
        sessions,
        quantity("StepCount", 321, "count", start, start + timedelta(hours=1), children=reference),
        quantity("StepCount", 500, "count", start + timedelta(hours=3), start + timedelta(hours=4)),
    )
    reply = await read_health(sessions, {"action": "daily", **window(DAY, DAY)}, settings=settings)
    bodies = await archive_bodies(sessions, settings, "apple", str(DAY), str(DAY))
    assert len(bodies) == 2
    guess = apple_guess(bodies)
    restore = guess.restore
    guess.restore = lambda body, value: restore(body, value) if "children" in body else body
    names = [f"workout-routes/route_{h:02d}{m:02d}.gpx" for h in range(24) for m in range(60)]
    found, observations = plain_record_search(guess, reply, names)
    assert found.found is None and found.tried == len(names), found
    # Control: the server's own plain members reproduce the plain set digest it holds.
    async with sessions() as session:
        rows = (await session.execute(select(AppleRawRecord.id, AppleRawRecord.body_sha256))).all()
    plain = evidence_for(f"raw.apple.{i}.{sha}" for i, sha in rows).digest
    (row,) = observations
    assert row["record"] == "evidence." + selection_tag("set", plain, settings=settings)
    assert row["record"] == "evidence." + row["evidence"]["digest"]


async def seed_legacy_garmin_sleeps(sessions, pk, day=DAY):
    """Two legacy Garmin sleep rows (no published projection) under two day keys whose sleeps
    both end on ``day``: the selected sleep stream then has two direct members."""
    from app.models.health import SleepSession
    from app.services.providers.garmin_normalize import build_rows
    from app.services.providers.garmin_normalize_writing import write_rows

    night = garmin_sleep(day, pk) | {"calendarDate": str(day - timedelta(days=1)), "id": 1}
    start = datetime(day.year, day.month, day.day, 13, tzinfo=UTC)
    ms = int(start.timestamp() * 1000)
    nap = garmin_sleep(day, pk, seconds=3_600) | {
        "calendarDate": str(day),
        "id": 2,
        "sleepStartTimestampGMT": ms,
        "sleepEndTimestampGMT": ms + 3_600_000,
    }
    for body in (night, nap):
        await store_page(sessions, "sleep", [body], T0 + timedelta(minutes=body["id"]))
    latest = {"sleep": {night["calendarDate"]: night, nap["calendarDate"]: nap}}
    rows, _ = build_rows(latest, day - timedelta(days=1), day, "Synthetic")
    async with sessions.begin() as session:
        await write_rows(session, SleepSession, rows[SleepSession])


async def test_b1_garmin_multi_member_stream_confirms_no_guess(sessions):
    settings = keyed_settings()
    await seed_legacy_garmin_sleeps(sessions, INVENTED_PK)
    reply = await read_health(sessions, {"action": "daily", **window(DAY, DAY)}, settings=settings)
    bodies = await archive_bodies(
        sessions, settings, "garmin", str(DAY - timedelta(days=1)), str(DAY)
    )
    assert len(bodies) == 2 and all(ACCOUNT_MEMBER not in body for body in bodies.values())
    guess = garmin_guess(bodies)
    found, observations = plain_record_search(guess, reply, around(INVENTED_PK, RADIUS))
    assert found.found is None and found.tried == 2 * RADIUS + 1, found
    (row,) = observations
    direct = [m for m in row["evidence_members"] if m.startswith("raw.garmin.")]
    assert len(direct) == 2, row["evidence_members"]
    async with sessions() as session:
        stored = dict(
            (await session.execute(select(GarminRawRecord.id, GarminRawRecord.body_sha256))).all()
        )
    # The server's plain set: its stored members, with each direct one in plain form.
    plain_members = [
        f"raw.garmin.{m.split('.')[2]}.{stored[int(m.split('.')[2])]}"
        if m.startswith("raw.garmin.")
        else m
        for m in row["evidence_members"]
    ]
    plain = evidence_for(plain_members).digest
    assert row["record"] == "evidence." + selection_tag("set", plain, settings=settings)


# Follow-up: a value outside the form table refuses the whole reply with its own
# code and an honest text; one local log line names the field path and the form class only.
UNSENDABLE_NAMES = {
    "archive member": "raw.garmin.0." + "c" * 64,
    "bare digest": "d" * 64,
    # A name longer than 1024 cannot be stored: google_data_point_id is VARCHAR(512) on
    # PostgreSQL. A control character can, and is outside the form table too.
    "control characters": "users/me/dataTypes/steps/dataPoints/synthetic\x01point",
}
# Round 3, N2: the fixed category each one reports to the owner.
UNSENDABLE_CATEGORIES = {
    "archive member": "healthos_shape",
    "bare digest": "bare_digest",
    "control characters": "control_characters",
}


@pytest.mark.parametrize("label", UNSENDABLE_NAMES, ids=UNSENDABLE_NAMES.keys())
async def test_unsupported_form_refuses_with_its_code_and_logs_no_value(sessions, caplog, label):
    from derived_records import store, summary

    from app.services.umay.codex_health import EVIDENCE_FORM_TEXT, EVIDENCE_FORM_UNSUPPORTED

    caplog.set_level(logging.INFO)
    name = UNSENDABLE_NAMES[label]
    kind = "daily-resting-heart-rate"
    await store(sessions, kind, summary(kind, "a", DAY, beatsPerMinute=55) | {"name": name})
    settings = keyed_settings()
    reply = await read_health(sessions, {"action": "daily", **window(DAY, DAY)}, settings=settings)
    assert reply["code"] == EVIDENCE_FORM_UNSUPPORTED
    assert reply["reason_codes"] == [EVIDENCE_FORM_UNSUPPORTED]
    assert reply["error"] == EVIDENCE_FORM_TEXT
    assert "güvenle gönderemeyeceği" in reply["error"] and "cannot send safely" in reply["error"]
    # Round 3, N2: the read ran; its result was not delivered; a fixed category, no length.
    assert "Okuma yapıldı ama sonucu gönderilmedi" in reply["error"]
    assert "The read ran but its result was not delivered" in reply["error"]
    assert reply["form_category"] == UNSENDABLE_CATEGORIES[label]
    (line,) = [
        r.getMessage() for r in caplog.records if "selection evidence refused" in r.getMessage()
    ]
    assert "field derived.days[].result.streams[].observations[].record" in line
    assert label in line and "length" not in line and str(len(name)) not in line
    # Neither the value nor any 8-character piece of it reaches the log or the reply.
    pieces = {name[i : i + 8] for i in range(len(name) - 7)}
    for text in (json.dumps(reply), "\n".join(r.getMessage() for r in caplog.records)):
        assert not any(piece in text for piece in pieces)


async def test_unsupported_form_refusal_is_a_failed_tool_call_with_the_text(sessions):
    from derived_records import store, summary

    from app.services.umay import chat_relay
    from app.services.umay.codex_health import EVIDENCE_FORM_TEXT

    kind = "daily-resting-heart-rate"
    record = summary(kind, "a", DAY, beatsPerMinute=55) | {"name": "e" * 64}
    await store(sessions, kind, record)
    arguments = {"action": "daily", **window(DAY, DAY)}
    result, success = await chat_relay.run_health_tool(
        {"tool": "health_archive", "arguments": arguments}, sessions
    )
    assert not success and result["error"] == EVIDENCE_FORM_TEXT
    assert "Sorgu geçersiz" not in json.dumps(result)


async def test_upper_case_digest_name_refuses_and_is_counted_by_readiness(sessions):
    """Round 3, N1 (the reviewer's probe): an upper-case SHA-256 as a Google name passed as a
    Google name and left unchanged in ``daily``; bare hex is now matched in any letter case."""
    from derived_records import store, summary

    from app.services.umay.selection_readiness import selection_form_counts

    kind = "daily-resting-heart-rate"
    name = hashlib.sha256(b"70.5").hexdigest().upper()
    await store(sessions, kind, summary(kind, "a", DAY, beatsPerMinute=55) | {"name": name})
    reply = await read_health(
        sessions, {"action": "daily", **window(DAY, DAY)}, settings=keyed_settings()
    )
    assert reply["code"] == "evidence_form_unsupported" and reply["form_category"] == "bare_digest"
    assert name.lower() not in json.dumps(reply).lower()
    counts = await selection_form_counts(sessions)
    assert counts.unsendable == {(kind, "bare_digest"): 1} and not counts.accepted


# Only a whole name of a shape HealthOS itself generates is refused.
# These Google-plausible names returned days on dev and must keep doing so.
H = "550E8400E29B41D4A716446655440000"
POINTS = "users/me/dataTypes/daily-resting-heart-rate/dataPoints/"
COMPATIBLE_NAMES = {
    "reviewer: 32 hex": H,
    "reviewer: path ending com.example.fit:<hex>-sample": f"{POINTS}com.example.fit:{H}-sample",
    "reviewer: path ending com.example.fit.<hex>": f"{POINTS}com.example.fit.{H}",
    "32 hex lower": H.lower(),
    "40 hex": "d" * 40,
    "63 hex": "e" * 63,
    "label before 64 hex": "lab.garmin.17." + "c" * 64,
    "HealthOS-looking part inside a path": f"{POINTS}raw.garmin.12.{'c' * 64}",
    "64 hex as the last path part": POINTS + "C" * 64,
}
# Whole names of shapes HealthOS generates, in any letter case.
GENERATED_NAMES = {
    "bare digest": "c" * 64,
    "bare digest upper": "C" * 64,
    "archive member": f"RAW.GARMIN.12.{'c' * 64}",
    # Lower-case, this is a projection member (a known form that passes unchanged).
    "projection id": f"PROJECTION.google.steps.{UUID(int=7)}.{'c' * 64}",
    "plugin or manual witness": f"record.manual.{UUID(int=7)}.{'c' * 64}",
    "plugin witness": f"reader.{'c' * 64}",
    "set record": f"Evidence.{'c' * 64}",
    "session id": f"s.{'c' * 64}",
    "sleep choice key": f"sleep.{'c' * 32}",
    "keyed label": f"device-{'c' * 64}",
    "source fingerprint": f"cihaz-{'c' * 64}",
    "provider or source code": f"OTHER.{'c' * 16}",
    "FIT name": f"garmin.fit.{'c' * 64}",
    "Google id of an unknown version": f"synthetic:v3:{'c' * 64}",
}


async def _daily_with_name(sessions, name):
    from derived_records import store, summary

    kind = "daily-resting-heart-rate"
    await store(sessions, kind, summary(kind, "a", DAY, beatsPerMinute=55) | {"name": name})
    return await read_health(
        sessions, {"action": "daily", **window(DAY, DAY)}, settings=keyed_settings()
    )


@pytest.mark.parametrize("name", COMPATIBLE_NAMES.values(), ids=COMPATIBLE_NAMES.keys())
async def test_google_plausible_names_keep_their_daily_read(sessions, name):
    reply = await _daily_with_name(sessions, name)
    assert "code" not in reply and reply["days"], reply.get("code")
    assert name in json.dumps(reply)


@pytest.mark.parametrize("label", GENERATED_NAMES, ids=GENERATED_NAMES.keys())
async def test_a_name_of_a_generated_shape_refuses(sessions, label):
    name = GENERATED_NAMES[label]
    reply = await _daily_with_name(sessions, name)
    assert reply["code"] == "evidence_form_unsupported"
    expected = "bare_digest" if label.startswith("bare digest") else "healthos_shape"
    assert reply["form_category"] == expected
    assert name.lower()[-16:] not in json.dumps(reply).lower()


@pytest.mark.parametrize("loss", ["production", "nonloopback", "invalid", "rng", "derivation"])
async def test_sleep_choice_key_loss_refuses_before_sql(sessions, monkeypatch, loss):
    from app.services.umay import archive_cursor

    def fail(*args):
        raise OSError("invented failure")

    def no_sql():
        pytest.fail("A refused read opened a database session")

    one = keyed_settings()
    await seed_garmin(sessions, 2)
    recent = window(DAY - timedelta(days=1), DAY)
    daily = {"action": "daily", **recent}
    selected = {"action": "sleep", "basis": "selected", "limit": 1, **recent}
    assert (await read_health(sessions, daily, settings=one))["derived"]["detail"] == "full"
    first = await read_health(sessions, selected, settings=one)
    overrides = {
        "production": {"app_env": "production", "app_ui_token": None},
        "nonloopback": {"app_host": "0.0.0.0", "app_ui_token": None},
        "invalid": {"app_ui_token": "short"},
        "rng": {"app_ui_token": None},
        "derivation": {},
    }
    if loss == "rng":
        monkeypatch.setattr(archive_cursor, "_development_material", fail)
    elif loss == "derivation":
        monkeypatch.setattr(archive_cursor, "HKDF", fail)
    settings = one.model_copy(update=overrides[loss])
    empty = window(DAY - timedelta(days=3), DAY - timedelta(days=3))
    for request in (
        daily,
        daily | empty,
        selected,
        selected | empty,
        selected | {"cursor": first["next_cursor"]},
    ):
        reply = await read_health(no_sql, request, settings=settings)
        assert reply["code"] == "archive_record_unavailable"
        assert reply["reason_codes"] == ["archive_record_unavailable"]
        assert not {"derived", "summaries", "next_cursor"} & reply.keys()


async def test_sleep_choice_labels_join_all_paths_and_expire_with_key(sessions, monkeypatch):
    from support import archive_evidence as oracle_material

    from app.models.derived import DerivedDay
    from app.services.umay import archive_cursor

    one = keyed_settings()
    await seed_garmin(sessions, 2)
    span = window(DAY - timedelta(days=1), DAY)
    daily = {"action": "daily", **span}
    selected = {"action": "sleep", "basis": "selected", "limit": 1, **span}
    first = await read_health(sessions, selected, settings=one)
    async with sessions() as session:
        internal = {
            str(day): result
            for day, result in await session.execute(
                select(DerivedDay.day, DerivedDay.result).where(
                    DerivedDay.day.in_([DAY, DAY - timedelta(days=1)])
                )
            )
        }
    first_day = first["summaries"][0]["date"]
    local = internal[first_day]["sleep"]["main_session_key"]
    for settings in (
        one,
        keyed_settings(b"rotated"),
        one.model_copy(update={"database_url": "sqlite:///invented"}),
        one.model_copy(update={"app_ui_token": None}),
    ):
        oracle = KeyedOracle(settings)
        day_reply = await read_health(sessions, daily, settings=settings)
        page = await read_health(sessions, selected, settings=settings)
        while True:
            (summary,) = page["summaries"]
            (canonical,) = [
                item["result"]["sleep"]
                for item in day_reply["derived"]["days"]
                if item["date"] == summary["date"]
            ]
            expected = oracle.choice(internal[summary["date"]]["sleep"]["main_session_key"])
            assert canonical["main_session_key"] == summary["main_session_key"] == expected
            assert [row["key"] for row in canonical["sessions"]] == [expected]
            assert [row["session_key"] for row in summary["sessions"]] == [expected]
            if not page["next_cursor"]:
                break
            page = await read_health(
                sessions, selected | {"cursor": page["next_cursor"]}, settings=settings
            )
        if settings is not one:
            old = await read_health(
                sessions, selected | {"cursor": first["next_cursor"]}, settings=settings
            )
            assert old["code"] == "stale_cursor"
            assert oracle.choice(local) != KeyedOracle(one).choice(local)

    development = one.model_copy(update={"app_ui_token": None})
    current = KeyedOracle(development).choice(local)

    def next_process(_):
        return bytes(range(32))

    monkeypatch.setattr(archive_cursor, "_development_material", next_process)
    monkeypatch.setattr(oracle_material, "_development_material", next_process)
    changed = await read_health(sessions, selected, settings=development)
    assert changed["summaries"][0]["main_session_key"] == KeyedOracle(development).choice(local)
    assert changed["summaries"][0]["main_session_key"] != current


def test_sleep_choice_conversion_is_scoped_to_present_members():
    from app.core.archive_evidence import ArchiveEvidence
    from app.services.umay.selection_witness import SelectionWitness

    witness = SelectionWitness(ArchiveEvidence(bytes(range(32))))
    local = "sleep.575e6876087bf7bc781942e959f29911"
    wire = "sleep.2f70ae80bd3c7a9cd2a882349a8dbb77"
    unrelated = {"key": local, "session_key": local}
    original = {
        "result": {
            "sleep": {"main_session_key": None, "sessions": [{"key": local}]},
            "other": unrelated,
        }
    }
    projected = witness.derived_day(original)["result"]
    assert projected["sleep"] == {"main_session_key": None, "sessions": [{"key": wire}]}
    assert original["result"]["sleep"]["sessions"] == [{"key": local}]
    assert projected["other"] == unrelated
    rows = [
        {"kind": "selected_sleep", "sessions": [{"session_key": local}]},
        {"kind": "selected_sleep", "state": "empty"},
        {"kind": "selected_sleep_issue", "state": "uncertain"},
    ]
    expected = [rows[0] | {"sessions": [{"session_key": wire}]}, *rows[1:]]
    assert witness.interpretation({"summaries": rows})["summaries"] == expected


async def test_summarized_sleep_labels_cannot_confirm_guessed_times(sessions):
    from derived_records import sleep as google_sleep
    from derived_records import store
    from test_daily_derived_budget import five_minute_steps

    from app.services.dashboard_views.sleep_sessions import session_key

    settings = keyed_settings(healthos_sources="google")
    length = timedelta(hours=6)
    await store(sessions, "sleep", google_sleep("invented", T0, T0 + length))
    query = window(DAY, DAY)
    detailed = await read_health(sessions, {"action": "daily", **query}, settings=settings)
    assert detailed["derived"]["detail"] == "full"
    plain = session_key("GOOGLE", "FITBIT", "google/sleep/estimate/1", T0, T0 + length)
    expected = KeyedOracle(settings).choice(plain)
    (day,) = detailed["derived"]["days"]
    assert day["result"]["sleep"]["main_session_key"] == expected
    assert [row["key"] for row in day["result"]["sleep"]["sessions"]] == [expected]

    await five_minute_steps(sessions, 1)
    reply = await read_health(sessions, {"action": "daily", **query}, settings=settings)
    assert reply["derived"]["detail"] == "summary"
    (day,) = reply["derived"]["days"]
    summary = day["result"]["sleep"]
    assert "sessions" not in summary and summary["main_session_key"] == expected

    ends = (T0 + timedelta(minutes=minute) for minute in range(1440))
    guesses = [
        session_key("GOOGLE", "FITBIT", "google/sleep/estimate/1", end - length, end)
        for end in ends
    ]
    assert guesses.count(plain) == 1
    assert guesses.count(summary["main_session_key"]) == 0


@pytest.mark.parametrize(
    "bad",
    [
        "sleep." + "a" * 31,
        "sleep." + "a" * 33,
        99,
        "sleep." + "A" * 32,
        "other." + "a" * 32,
        "sleep." + "a" * 32 + "\n",
        None,
    ],
)
@pytest.mark.parametrize("selected", [False, True])
async def test_bad_sleep_interval_choice_refuses_with_redacted_path(
    sessions, monkeypatch, caplog, bad, selected
):
    from copy import deepcopy
    from dataclasses import replace

    from derived_records import sleep as google_sleep
    from derived_records import store
    from test_daily_derived_budget import five_minute_steps

    from app.services.interpretation import daily_transfer, derived
    from app.services.umay import codex_health

    settings = keyed_settings(healthos_sources="google")
    await store(sessions, "sleep", google_sleep("invented", T0, T0 + timedelta(hours=6)))
    query = window(DAY, DAY)
    if selected:
        request = {"action": "sleep", "basis": "selected", **query}
        interpret = codex_health.interpret

        async def invalid_interval(*args, **kwargs):
            result = await interpret(*args, **kwargs)
            result["summaries"][0]["sessions"][0]["session_key"] = bad
            return result

        monkeypatch.setattr(codex_health, "interpret", invalid_interval)
        path = "summaries[].sessions[].session_key"
    else:
        await five_minute_steps(sessions, 1)
        request = {"action": "daily", **query}
        healthy = await read_health(sessions, request, settings=settings)
        assert healthy["derived"]["detail"] == "summary"
        current = derived._current
        production = daily_transfer.DailyTransfer.production

        def invalid_day(*args, **kwargs):
            day = current(*args, **kwargs)
            day["result"]["sleep"]["sessions"][0]["key"] = bad
            return day

        def invalid_production(self, day):
            # The gate passes only a card equal to its production: the bad form is
            # produced too, so the verified day reaches the witness with it.
            found = production(self, day)
            result = deepcopy(dict(found.result))
            result["sleep"]["sessions"][0]["key"] = bad
            return replace(found, result=result)

        monkeypatch.setattr(derived, "_current", invalid_day)
        monkeypatch.setattr(daily_transfer.DailyTransfer, "production", invalid_production)
        path = "derived.days[].result.sleep.sessions[].key"
    refused = await read_health(sessions, request, settings=settings)
    assert refused["code"] == "evidence_form_unsupported"
    assert refused["reason_codes"] == ["evidence_form_unsupported"]
    assert refused["form_category"] == "sleep_choice"
    assert not {"derived", "summaries"} & refused.keys()
    (diagnostic,) = [
        record.message
        for record in caplog.records
        if "selection evidence refused" in record.message
    ]
    assert (
        diagnostic == f"Umay selection evidence refused: field {path}, "
        f"form invalid sleep choice, action {request['action']}"
    )
    if isinstance(bad, str):
        assert bad.strip() not in json.dumps(refused)


@pytest.mark.parametrize(
    ("surface", "field"),
    [
        ("daily", "input_bytes"),
        ("daily", "main_session_key"),
        ("daily", "key"),
        ("selected", "main_session_key"),
        ("selected", "session_key"),
    ],
)
def test_independent_expectations_detect_each_disclosure_bypass(monkeypatch, surface, field):
    from app.services.umay import selection_witness as boundary

    settings = keyed_settings()
    local = "sleep.575e6876087bf7bc781942e959f29911"
    sleep = {"main_session_key": local}
    day = {"result": {"input_bytes": 9, "sleep": sleep | {"sessions": [{"key": local}]}}}
    page = {"summaries": [sleep | {"kind": "selected_sleep", "sessions": [{"session_key": local}]}]}
    witness = boundary.selection_witness(settings)
    oracle = KeyedOracle(settings)
    mapping, reply, expected = (
        (witness.derived_day, day, oracle.derived_day(day))
        if surface == "daily"
        else (witness.interpretation, page, oracle.selected_sleep(page))
    )
    assert mapping(reply) == expected
    original = boundary._with

    def bypass(value, **fields):
        if field in fields:
            fields[field] = lambda item: item
        return original(value, **fields)

    monkeypatch.setattr(boundary, "_with", bypass)
    missing_projection = mapping(reply)
    assert missing_projection != expected
    if field == "input_bytes":
        assert missing_projection["result"]["input_bytes"] == 9
    else:
        assert {text for _, text in strings(missing_projection)} >= {local}
        assert local not in delivered(expected)
