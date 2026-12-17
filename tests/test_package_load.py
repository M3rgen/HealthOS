"""H2 load plan, admission-before-write and bounded binary COPY frames, without a database."""

import random
import struct
from types import MappingProxyType
from uuid import UUID

import psycopg
import pytest
from test_package_preflight import _fixture
from test_package_verify import body, project, sha

from app.cli import package_preflight as preflight
from app.services.archive.package import load, writer
from app.services.archive.package.admission import RevisionAdapter
from app.services.archive.package.encode import JsonText
from scripts import verify_package as verifier

HEAD = verifier.HEADS[-1]
CANDIDATE, RESERVED = 70001, 70002
IDENTITY = f"7000000000000000001:healthos_package_fixture:{CANDIDATE}"


def _assert_dependencies(plan, adapter):
    position = {name: index for index, name in enumerate(plan.tables)}
    for name in plan.tables:
        for key in adapter.tables[name].foreign_keys:
            if key.target_table in position:
                assert position[key.target_table] < position[name], (key, name)
    for before, after in load.LOGICAL_EDGES:
        if before in position and after in position:
            assert position[before] < position[after]


def _shuffled(mapping, seed):
    items = list(mapping.items())
    random.Random(seed).shuffle(items)
    return MappingProxyType(dict(items))


class _NoDatabase:
    """Any statement fails the test: admission must refuse before the first one."""

    info = None

    def execute(self, *_args, **_kwargs):
        raise AssertionError("statement sent before admission")

    def transaction(self):
        raise AssertionError("transaction opened before admission")


class _Recorder:
    """Answers the stamp query with another revision; records every statement."""

    def __init__(self, stamp, database_oid=IDENTITY):
        self.statements = []
        self._stamp = stamp
        self._database_oid = database_oid

    def execute(self, query, *_args):
        self.statements.append(str(query))
        rows = [(self._database_oid if query == load._CURRENT else self._stamp,)]
        return type("Cursor", (), {"fetchall": lambda _self: rows, "fetchone": lambda _: rows[0]})()

    def transaction(self):
        recorder = self

        class _Block:
            def __enter__(self):
                recorder.statements.append("BEGIN")

            def __exit__(self, *_exc):
                recorder.statements.append("END")

        return _Block()


def _journal(identifier, supersedes=None):
    return project(
        "context_journal_entries",
        id=UUID(int=identifier),
        kind="caffeine",
        answer="value",
        event_precision="exact",
        timezone="UTC",
        utc_offset_minutes=0,
        supersedes_id=None if supersedes is None else UUID(int=supersedes),
    )


async def test_dependency_order_and_unknown_schema(tmp_path, monkeypatch):
    # Journal corrections whose UUIDs sort before their predecessors.
    rows = {"context_journal_entries": [_journal(1, 2), _journal(2, 3), _journal(3)]}
    for settings in ({}, {"derived": False, "omit": True}):
        path, pin = await _fixture(tmp_path, rows=rows, settings=settings)
        with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
            adapter = handle.adapter
            BINDING = load.CandidateBinding(CANDIDATE, RESERVED, handle.manifest_sha256, IDENTITY)
            plan = load.load_plan(adapter, handle.tables)
            _assert_dependencies(plan, adapter)
            assert load._DELIVERY not in plan.tables
            assert all(adapter.tables[name].category in load.LOADED_CLASSES for name in plan.tables)
            assert plan.tables.index("raw_health_data") < plan.tables.index(
                "raw_health_data_events"
            )
            # Table and member order in the package or the metadata do not matter.
            for seed in range(5):
                shuffled = RevisionAdapter(
                    adapter.head,
                    _shuffled(adapter.tables, seed),
                    _shuffled(adapter.destinations, seed),
                )
                assert load.load_plan(shuffled, _shuffled(handle.tables, seed)) == plan
            order = [
                row.get("id") for row, _ in load._journal_rows(handle, tmp_path, load._Tally())
            ]
            assert order == [str(UUID(int=3)), str(UUID(int=2)), str(UUID(int=1))]
            # The wrong source revision, a candidate at another stamp or a cyclic graph:
            # refused before any archive or staging statement.
            other = verifier.HEADS[0]
            target = load.LoadTarget(
                _NoDatabase(), "loader", "stage", tmp_path, lambda: True, BINDING
            )
            with pytest.raises(load.LoadError) as wrong:
                load.load_archive(target, handle, other)
            assert wrong.value.code == "candidate"
            recorder = _Recorder(other)
            target = load.LoadTarget(recorder, "loader", "stage", tmp_path, lambda: True, BINDING)
            with pytest.raises(load.LoadError) as stamp:
                load.load_archive(target, handle, adapter.head)
            assert stamp.value.code == "candidate"
            assert recorder.statements == [load._CURRENT, "BEGIN", load._STAMP, "END"]
            # A connection to any database but the recorded candidate, or no recorded
            # binding at all: refused after one identity read.
            for binding, current in (
                (BINDING, f"7000000000000000001:other:{RESERVED}"),
                (None, IDENTITY),
            ):
                recorder = _Recorder(adapter.head, current)
                target = load.LoadTarget(
                    recorder, "loader", "stage", tmp_path, lambda: True, binding
                )
                with pytest.raises(load.LoadError) as elsewhere:
                    load.load_archive(target, handle, adapter.head)
                assert elsewhere.value.code == "candidate"
                assert recorder.statements in ([load._CURRENT], [])
            lost = load.LoadTarget(
                _NoDatabase(), "loader", "stage", tmp_path, lambda: False, BINDING
            )
            with pytest.raises(load.LoadError) as gone:
                load.load_archive(lost, handle, adapter.head)
            assert gone.value.code == "lock_lost"
            with monkeypatch.context() as patched:
                patched.setattr(
                    load,
                    "LOGICAL_EDGES",
                    (*load.LOGICAL_EDGES, ("raw_health_data_events", "raw_api_responses")),
                )
                with pytest.raises(load.LoadError) as cycle:
                    load.load_plan(adapter, handle.tables)
                assert cycle.value.code == "order"
            # Another live package at the same head than the one the journal pinned.
            other = load.CandidateBinding(CANDIDATE, RESERVED, "0" * 64, IDENTITY)
            elsewhere = load.LoadTarget(
                _NoDatabase(), "loader", "stage", tmp_path, lambda: True, other
            )
            with pytest.raises(load.LoadError) as unpinned:
                load.load_archive(elsewhere, handle, adapter.head)
            assert unpinned.value.code == "candidate"
            pinned = load.CandidateBinding(CANDIDATE, RESERVED, handle.manifest_sha256, IDENTITY)
        # A normally closed handle, with a binding that would otherwise pass: no SQL at all.
        closed_target = load.LoadTarget(
            _NoDatabase(), "loader", "stage", tmp_path, lambda: True, pinned
        )
        assert not handle.read_failed and handle.closed
        with pytest.raises(load.LoadError) as closed:
            load.load_archive(closed_target, handle, handle.adapter.head)
        assert closed.value.code == "candidate"


def _parse(stream):
    """Decode one binary COPY tuple into field byte strings (None for SQL NULL)."""
    (count,) = struct.unpack(">h", stream[:2])
    position, fields = 2, []
    for _ in range(count):
        (length,) = struct.unpack(">i", stream[position : position + 4])
        position += 4
        if length < 0:
            fields.append(None)
            continue
        fields.append(stream[position : position + length])
        position += length
    assert position == len(stream)
    return fields


async def test_wide_fields_and_spanning_body_stream_in_bounded_frames(tmp_path, monkeypatch):
    monkeypatch.setattr(writer, "_SEGMENT_BYTES", 96 * 1024)
    data = bytes(range(256)) * 1024  # 256 KiB across three stored segments
    # Text above one 64 KiB block, with multibyte characters and an escaped surrogate pair.
    wide = "ü🌾\t" * 40_000
    document = b'{"wide": "' + ("x" * 150_000).encode() + b'", "n": [1, 2.50, null]}'
    row = project(
        "raw_api_responses",
        id=5,
        body=body(data),
        body_size=len(data),
        body_sha256=sha(data),
        error=None,
        request_body=None,
        path="/" + "p" * 300,
        query=wide,
    )
    row["headers"] = JsonText(document)
    path, pin = await _fixture(tmp_path, rows={"raw_api_responses": [row]})
    with preflight.verified_package(path, tmp_path, expected_manifest_sha256=pin) as handle:
        assert sum(name.endswith(".bin") for name in handle.tables["raw_api_responses"].members) > 1
        columns = load._layout(handle, "raw_api_responses")
        writes = []
        frames = load._Frames(writes.append, lambda: True)
        sink = load._RowSink(frames, handle)
        tally = load._Tally()
        for wire_row, _ in load._classified(handle, "raw_api_responses", tmp_path, tally):
            load._encode(sink, wire_row, columns)
        frames.flush()
        tally.check(handle, "raw_api_responses")
    assert writes and max(map(len, writes)) <= load.FRAME_BYTES
    fields = dict(zip((column.name for column in columns), _parse(b"".join(writes)), strict=True))
    assert fields["body"] == data
    # The writer keeps JSON lexically but removes whitespace between tokens.
    assert fields["headers"] == b'{"wide":"' + b"x" * 150_000 + b'","n":[1,2.50,null]}'
    assert fields["path"] == ("/" + "p" * 300).encode()
    assert fields["error"] is None and fields["request_body"] is None
    assert fields["query"] == wide.encode("utf-8")
    assert struct.unpack(">q", fields["id"]) == (5,)


def test_guard_inventory_heads_and_receipt_tables_cover_the_same_revisions():
    """A new source revision must be added to all three registries at once."""
    from app.services.archive.package.receipts import RECEIPT_TABLES

    assert set(load.GUARD_INVENTORY) == set(verifier.HEADS) == set(RECEIPT_TABLES)


def test_the_newest_receipt_set_is_todays_exportable_catalogue():
    """Older sets are frozen literals (pinned against the migrations on PostgreSQL); a table
    added to the catalogue needs a new revision's set, never a change to an older one."""
    from app.services.archive.package.receipts import EXPORTABLE, RECEIPT_TABLES

    assert RECEIPT_TABLES[verifier.HEADS[-1]] == EXPORTABLE


def test_generated_keys_follow_the_ddl_rule_for_a_referring_key():
    # PostgreSQL 17 probe over every exportable table at all eight source revisions
    # found exactly these generators.
    assert load._generated_key_columns("garmin_time_evidence") == set()
    assert load._generated_key_columns("plan_state") == {("plan_state", "id")}
    assert load._generated_key_columns("package_imports") == {("package_imports", "id")}


@pytest.mark.timeout(30)
def test_the_head_verifier_gives_up_on_an_endpoint_that_never_answers(monkeypatch):
    import asyncio
    import socket
    import time

    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import OperationalError

    from app.cli import package_load
    from scripts.package_candidate import Candidate

    # Accepts the TCP connection and never says a word, like a stalled server or proxy.
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        url = make_url(f"postgresql://fixture:fixture@127.0.0.1:{port}/fixture")
        made = Candidate("fixture", "fixture_loader", 1, 1, url, ("127.0.0.1", port, None))
        monkeypatch.setattr(package_load, "CONNECT_SECONDS", 1, raising=False)
        started = time.monotonic()
        with pytest.raises(OperationalError) as failed:
            asyncio.run(package_load._verify_at_head(made))
        assert time.monotonic() - started < 15
    # The connect timeout itself, not some other early connection failure.
    assert isinstance(failed.value.orig, psycopg.errors.ConnectionTimeout), type(failed.value.orig)


def test_no_model_column_draws_from_a_sequence_outside_its_generated_key():
    from app.db.base import Base

    # Every table of the models, not only the exportable ones: none raises.
    for table in Base.metadata.tables.values():
        load.table_generators(table)


@pytest.mark.parametrize(
    "where", ["referring-key", "other-column", "client-sequence", "client-next-value"]
)
def test_a_column_drawing_from_an_unowned_sequence_is_refused(where):
    from sqlalchemy import Column, ForeignKey, Integer, MetaData, Sequence, Table

    metadata = MetaData()
    Table("parent", metadata, Column("id", Integer, primary_key=True))
    drawn = Sequence("fixture_seq", metadata=metadata)
    if where == "referring-key":
        # An auto key that refers to another column is no serial, yet draws from a sequence.
        columns = [
            Column(
                "id",
                Integer,
                ForeignKey("parent.id"),
                primary_key=True,
                server_default=drawn.next_value(),
            )
        ]
    elif where == "other-column":
        columns = [
            Column("id", Integer, primary_key=True),
            Column("number", Integer, server_default=drawn.next_value()),
        ]
    elif where == "client-sequence":
        columns = [Column("id", Integer, primary_key=True), Column("number", Integer, drawn)]
    else:
        # A client-side SQL expression: SQLAlchemy emits nextval() in the INSERT itself.
        columns = [
            Column("id", Integer, primary_key=True),
            Column("number", Integer, default=drawn.next_value()),
        ]
    table = Table("fixture", metadata, *columns)
    with pytest.raises(load.LoadError) as refused:
        load.table_generators(table)
    assert refused.value.code == "sequence"
