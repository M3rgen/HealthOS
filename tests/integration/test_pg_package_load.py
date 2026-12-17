"""H2: insert-only loading of a verified package into a private candidate on PostgreSQL."""

import asyncio
import errno
import json
import os
import signal
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import timedelta
from uuid import UUID

import psycopg
import pytest
from psycopg import sql
from sqlalchemy.engine import make_url
from support import pg_server_wide as server_wide
from test_package_preflight import _outer_version
from test_package_verify import WHEN, body, package, project, receipts, response, rewrite, sha
from test_pg_package_target import _configured, _listing, _reference, _store_files, _uri
from test_pg_package_target import template_pair as template_pair

from app.cli import package_load
from app.core.normalization import payload_hash
from app.services.archive.package import encode, load
from app.services.archive.package.admission import PreflightError
from app.services.archive.package.catalog import TABLE_CATALOG, TableClass
from app.services.archive.package.receipts import RECEIPT_TABLES
from scripts import package_candidate
from scripts import package_target as target
from scripts import verify_package as verifier

# Makes candidates and asserts none exists anywhere on the server; two tests end every holder.
pytestmark = [pytest.mark.integration, pytest.mark.server_wide("candidates")]
HEAD = verifier.HEADS[-1]
OWNER = "schema/plugin-owners.jsonl"
RAW_JSON = {"value": 1, "nested": [1, 2.5]}
MARKED, LEGACY, UNMARKED = UUID(int=0xA1), UUID(int=0xB2), UUID(int=0xC3)
# Candidate and loader names carry the 32-hex invocation; fixtures use shorter suffixes.
CANDIDATE = server_wide.CANDIDATE


def _raw(identifier, deleted=None):
    return project(
        "raw_health_data",
        id=identifier,
        google_data_point_id=f"point-{identifier.int}",
        data_type="steps",
        raw_json=encode.JsonText(json.dumps(RAW_JSON).encode()),
        payload_hash=payload_hash(RAW_JSON),
        source_deleted_at=deleted,
        response_id=5,
    )


def _event(identifier, raw_id, kind, at, previous=None):
    return project(
        "raw_health_data_events",
        id=identifier,
        raw_id=raw_id,
        data_type="steps",
        google_data_point_id=f"point-{raw_id.int}",
        event=kind,
        occurred_at=at,
        previous_deleted_at=previous,
        created_at=at + timedelta(microseconds=123457),
    )


# Deleted/returned/deleted with sparse IDs; a legacy marked parent with no event; an
# unmarked parent with its own history.
EVENTS = [
    (7, MARKED, "source-deleted", WHEN, None),
    (19, MARKED, "source-returned", WHEN + timedelta(days=1), WHEN),
    (40, MARKED, "source-deleted", WHEN + timedelta(days=3), None),
    (11, UNMARKED, "source-deleted", WHEN, None),
    (12, UNMARKED, "source-returned", WHEN + timedelta(hours=1), WHEN),
]


def _history_rows():
    return {
        "raw_api_responses": [response(5, b"synthetic response body")],
        "raw_health_data": [
            _raw(MARKED, WHEN + timedelta(days=3)),
            _raw(LEGACY, WHEN),
            _raw(UNMARKED),
        ],
        "raw_health_data_events": [_event(*values) for values in EVENTS],
    }


def _receipt(identifier, head=HEAD):
    return project(
        "package_imports",
        id=identifier,
        imported_at=WHEN,
        manifest_sha256=sha(f"earlier synthetic package {identifier}".encode()),
        format_version=1,
        source_app_version="0+unknown",
        source_alembic_heads=encode.JsonText(json.dumps([head]).encode()),
        table_counts=encode.JsonText(b'{"apple_imports":0}'),
        result="passed",
    )


def _build(path, rows, *, head=HEAD, owners=()):
    async def write():
        auxiliary = {OWNER: list(owners)} if owners else None
        await package(path, rows, settings={"head": head}, auxiliary=auxiliary)

    asyncio.run(write())
    rewrite(path, _outer_version)
    return path


@contextmanager
def _recovered_after_failure(request, installation):
    """After a failed test, run the product's own recovery for what that test left recorded.

    A passing test proved its own cleanliness already; nothing runs after it. A failed test
    may have left a recorded candidate behind: the one recovery entry point retires it here,
    before the target is dropped, so only this test reports the failure. Whatever recovery
    cannot retire (an unrecorded object, a record kept for review) stays, and the next
    candidate-making test reports it before it starts.
    """
    yield installation
    if server_wide.failed(request.node):
        _recover(installation)


@pytest.fixture
def installation(template_pair, tmp_path_factory, request):
    # Both databases come from a maintenance session on postgres, so no pooled helper
    # connection stays on the target.
    database_url, reference_url = template_pair
    journal = tmp_path_factory.mktemp("journal")
    journal.chmod(0o700)
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    with _recovered_after_failure(request, _quiet(configured)) as recovered:
        yield recovered


@pytest.fixture
def scratch(tmp_path):
    directory = tmp_path / "scratch"
    directory.mkdir(mode=0o700)
    return directory


def _quiet(installation):
    """H1's helper reads the target's identity on the target itself; wait until that session
    has really ended, or the reservation would rightly see a busy target."""
    deadline = time.monotonic() + 10
    with psycopg.connect(_server(installation), autocommit=True) as maintenance:
        while maintenance.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE datname = %s",
            (installation.url.database,),
        ).fetchone() != (0,):
            assert time.monotonic() < deadline, "a session on the target did not end"
            time.sleep(0.1)
    return installation


def _server(installation, database="postgres"):
    return _uri(installation.url.render_as_string(hide_password=False), database)


def _target_identity(installation):
    """Read from the maintenance database: a session on the target would make it busy."""
    with psycopg.connect(_server(installation), autocommit=True) as connection:
        return connection.execute(
            "SELECT system_identifier, oid, pg_get_userbyid(datdba), datacl::text, datallowconn "
            "FROM pg_control_system(), pg_database WHERE datname = %s",
            (installation.url.database,),
        ).fetchone()


def _leftovers(installation):
    with psycopg.connect(_server(installation), autocommit=True) as connection:
        databases = connection.execute(
            "SELECT datname FROM pg_database WHERE datname ~ %s", (CANDIDATE,)
        ).fetchall()
        roles = connection.execute(
            "SELECT rolname FROM pg_roles WHERE rolname ~ %s", (CANDIDATE,)
        ).fetchall()
    return databases, roles


def _assert_target_untouched(installation, identity, scratch):
    assert _target_identity(installation) == identity
    assert _leftovers(installation) == ([], [])
    assert _listing(installation.journal_directory) == _store_files(installation)
    assert not list(scratch.iterdir())
    # The lock and the journal record were released: a fresh reservation succeeds.
    with target.private_run(scratch) as run, target.reserve_target(installation, run, "1" * 64):
        pass


@contextmanager
def _candidate_connection(loaded):
    with package_candidate.owner_connection(loaded.candidate) as connection:
        yield connection


def _fresh_copy(installation, loaded, name):
    with psycopg.connect(_server(installation), autocommit=True) as maintenance:
        maintenance.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(loaded.candidate.name)
            )
        )
    return _server(installation, name)


def _drop(installation, name):
    with psycopg.connect(_server(installation), autocommit=True) as maintenance:
        maintenance.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def _events(connection):
    return connection.execute(
        "SELECT id, raw_id, event, occurred_at, previous_deleted_at, created_at "
        "FROM raw_health_data_events ORDER BY id"
    ).fetchall()


def _expected_events():
    return [
        (identifier, raw_id, kind, at, previous, at + timedelta(microseconds=123457))
        for identifier, raw_id, kind, at, previous in sorted(EVENTS)
    ]


def _replacement(monkeypatch, change):
    original = load._replacement_body
    monkeypatch.setattr(load, "_replacement_body", lambda *a: change(original(*a)))


@pytest.mark.timeout(300)
def test_source_deleted_history_exact(installation, scratch, tmp_path, monkeypatch):
    path = _build(tmp_path / "history.zip", _history_rows())
    identity = _target_identity(installation)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert (loaded.source.marked_parents, loaded.source.archived_events) == (2, 5)
        with _candidate_connection(loaded) as connection:
            assert _events(connection) == _expected_events()
            fingerprint = load._fingerprint(connection)
        assert fingerprint[1] == load.expected_producer_definition()
        assert tuple(binding[1:] for binding in fingerprint[-1]) == tuple(
            tuple(binding) for binding in load.PRODUCER_BINDINGS
        )
        copy = _fresh_copy(installation, loaded, f"{loaded.candidate.name}_copy")
        try:
            with psycopg.connect(copy, autocommit=True) as connection:
                started = connection.execute("SELECT now()").fetchone()[0]
                connection.execute(
                    "UPDATE raw_health_data SET source_deleted_at = now(), "
                    "last_seen_at = now() WHERE id = %s",
                    (UNMARKED,),
                )
                fresh = connection.execute(
                    "SELECT id, raw_id, event, created_at >= %s FROM raw_health_data_events "
                    "WHERE id > 40",
                    (started,),
                ).fetchall()
            assert fresh == [(41, UNMARKED, "source-deleted", True)]
        finally:
            _drop(installation, f"{loaded.candidate.name}_copy")
    _assert_target_untouched(installation, identity, scratch)

    observed = []
    original_replay = load._replay_history

    def inspect(load_target, *args):
        try:
            return original_replay(load_target, *args)
        except load.LoadError as error:
            name = load_target.connection.info.dbname
            with psycopg.connect(_server(installation, name), autocommit=True) as connection:
                observed.append(
                    (
                        error.code,
                        load._fingerprint(connection)[1] == load.expected_producer_definition(),
                        connection.execute(
                            "SELECT count(*) FROM raw_health_data_events"
                        ).fetchone(),
                        connection.execute("SELECT count(*) FROM raw_health_data").fetchone(),
                    )
                )
            raise

    monkeypatch.setattr(load, "_replay_history", inspect)
    cases = {
        "image": lambda body: body.replace("IS NOT DISTINCT FROM", "IS DISTINCT FROM"),
        "coverage": lambda body: body.replace(
            'INSERT INTO "healthos_package_load".consumed (raw_id) VALUES (NEW.id);', ""
        ),
        "duplicate": lambda body: body.replace(
            "VALUES (NEW.id);",
            "VALUES (NEW.id);\n        INSERT INTO "
            '"healthos_package_load".consumed (raw_id) VALUES (NEW.id);',
        ),
    }
    for change in cases.values():
        with monkeypatch.context() as patched:
            _replacement(patched, change)
            with (
                pytest.raises(load.LoadError),
                package_load.loaded_candidate(path, installation, scratch),
            ):
                pytest.fail("history mismatch accepted")
        _assert_target_untouched(installation, identity, scratch)

    original_proof = load._proof

    def kill_backend(connection, template, load_target):
        with psycopg.connect(_server(installation), autocommit=True) as other:
            other.execute("SELECT pg_terminate_backend(%s, 5000)", (connection.info.backend_pid,))
        return original_proof(connection, template, load_target)

    monkeypatch.setattr(load, "_proof", kill_backend)
    with pytest.raises(load.LoadError), package_load.loaded_candidate(path, installation, scratch):
        pytest.fail("killed producer transaction accepted")
    _assert_target_untouched(installation, identity, scratch)
    # Every rollback restored the shipped producer and left no event and no marked parent.
    assert [entry[1:] for entry in observed] == [(True, (0,), (1,))] * 4
    assert [entry[0] for entry in observed] == ["history"] * 4


def _plugin_rows():
    owner, rows = receipts()
    return owner, {name: rows[name] for name in ("plugin_payload_chunks", "plugin_payloads")}


def _role_attempts(connection, role):
    outcomes = {}
    statements = {
        "update": "UPDATE plugin_payload_chunks SET size_bytes = size_bytes",
        "delete": "DELETE FROM plugin_payload_chunks",
        "truncate": "TRUNCATE plugin_payload_chunks",
        # The detached stream has no final receipt, so only the key can refuse its duplicate.
        "duplicate": (
            "INSERT INTO plugin_payload_chunks SELECT * FROM plugin_payload_chunks "
            "WHERE stream_id = 'open'"
        ),
        "after_final": (
            "INSERT INTO plugin_payload_chunks (stream_id, ordinal, plugin_id, channel, body, "
            "sha256, size_bytes, received_at) SELECT stream_id, 9, plugin_id, channel, body, "
            "sha256, size_bytes, received_at FROM plugin_payload_chunks "
            "WHERE stream_id = 'together' AND ordinal = 0"
        ),
    }
    for name, statement in statements.items():
        try:
            with connection.transaction():
                if role:
                    connection.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
                connection.execute(statement)
        except psycopg.Error as error:
            outcomes[name] = type(error).__name__
        else:
            outcomes[name] = "accepted"
    return outcomes


@pytest.mark.timeout(300)
def test_chunks_before_receipt_with_guards_active(installation, scratch, tmp_path, monkeypatch):
    owner, rows = _plugin_rows()
    path = _build(tmp_path / "plugin.zip", rows, owners=[owner])
    identity = _target_identity(installation)
    attempts = {}
    original_release = load.release

    def before_release(load_target):
        connection = load_target.connection
        attempts["loader"] = _role_attempts(connection, load_target.loader_role)
        attempts["owner"] = _role_attempts(connection, None)
        return original_release(load_target)

    monkeypatch.setattr(load, "release", before_release)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.source.tables["plugin_payload_chunks"].rows == 3
        assert loaded.source.tables["plugin_payloads"].rows == 2
        with _candidate_connection(loaded) as connection:
            assert connection.execute(
                "SELECT id, registry_identity, state, enabled, generation, desired_version, "
                "current_version, operation_id, error_code FROM installed_plugins"
            ).fetchall() == [
                (owner["plugin_id"], "package-import", "disabled", False, 0, None, None, None, None)
            ]
            modes = connection.execute(
                "SELECT DISTINCT tgenabled::text FROM pg_trigger WHERE NOT tgisinternal AND "
                "tgrelid IN ('plugin_payload_chunks'::regclass, 'plugin_payloads'::regclass)"
            ).fetchall()
            assert modes == [("A",)]
    # The data role cannot change archive rows; the owner's attempts hit the guards instead.
    assert attempts["loader"] == {
        "update": "InsufficientPrivilege",
        "delete": "InsufficientPrivilege",
        "truncate": "InsufficientPrivilege",
        "duplicate": "UniqueViolation",
        "after_final": "RaiseException",
    }
    assert attempts["owner"] == {
        "update": "RaiseException",
        "delete": "RaiseException",
        "truncate": "RaiseException",
        "duplicate": "UniqueViolation",
        "after_final": "RaiseException",
    }
    _assert_target_untouched(installation, identity, scratch)

    # A stream transaction above READ COMMITTED is refused by the unchanged insert guard.
    original_role = load._set_role

    def repeatable(connection, role):
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        original_role(connection, role)

    monkeypatch.setattr(load, "_set_role", repeatable)
    with pytest.raises(load.LoadError), package_load.loaded_candidate(path, installation, scratch):
        pytest.fail("plugin stream outside read committed accepted")
    _assert_target_untouched(installation, identity, scratch)


def _revision_rows(head):
    rows = _history_rows()
    if "package_imports" in RECEIPT_TABLES[head]:
        rows["package_imports"] = [_receipt(7), _receipt(900)]
    return rows


@pytest.mark.timeout(300)
def test_head_load_fills_discordant_days(installation, scratch, tmp_path):
    """At 0063 the raw-row triggers fill the sparse civil-day index during the COPY."""
    document = {
        "name": "synthetic/daily-resting-heart-rate/remote",
        "dataSource": {"platform": "FITBIT"},
        # The day before the row's start (WHEN, 2 January): one discordant summary.
        "dailyRestingHeartRate": {"date": "2092-01-01", "beatsPerMinute": 61},
    }
    remote = UUID(int=0xE1)
    rows = _revision_rows(HEAD)
    rows["raw_health_data"] += [
        project(
            "raw_health_data",
            id=remote,
            google_data_point_id=document["name"],
            data_type="daily-resting-heart-rate",
            raw_json=encode.JsonText(json.dumps(document).encode()),
            payload_hash=payload_hash(document),
            response_id=5,
        )
    ]
    path = _build(tmp_path / "discordant.zip", rows)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        with _candidate_connection(loaded) as connection:
            assert connection.execute(
                "SELECT raw_id, data_type, civil_day FROM google_summary_discordant_days"
            ).fetchall() == [(remote, "daily-resting-heart-rate", "2092-01-01")]


@pytest.mark.timeout(300)
@pytest.mark.parametrize("head", verifier.HEADS)
def test_previous_revision_preserves_keys_and_next_sequence(installation, scratch, tmp_path, head):
    path = _build(tmp_path / "revision.zip", _revision_rows(head), head=head)
    identity = _target_identity(installation)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.source.source_head == head
        sequences = loaded.source.sequences
        assert sequences["raw_health_data_events.id"] == (40, True)
        assert sequences["raw_api_responses.id"] == (5, True)
        assert sequences["plan_state.id"] == (1, False)
        expected_receipts = (900, True) if "package_imports" in RECEIPT_TABLES[head] else (1, False)
        assert sequences.get("package_imports.id", (1, False)) == expected_receipts
        assert loaded.head == loaded.source.tables
        with _candidate_connection(loaded) as connection:
            assert connection.execute("SELECT version_num FROM alembic_version").fetchall() == [
                (HEAD,)
            ]
            assert connection.execute(
                "SELECT count(*) FROM package_imports WHERE id IN (7, 900)"
            ).fetchone() == ((2,) if "package_imports" in RECEIPT_TABLES[head] else (0,))
        copy = _fresh_copy(installation, loaded, f"{loaded.candidate.name}_copy")
        try:
            with psycopg.connect(copy, autocommit=True) as connection:
                fresh = connection.execute(
                    "INSERT INTO package_imports (manifest_sha256, format_version, "
                    "source_app_version, source_alembic_heads, table_counts, result) "
                    "VALUES (%s, 1, '0+unknown', %s, '{}', 'passed') RETURNING id",
                    ("2" * 64, json.dumps([HEAD])),
                ).fetchone()
                assert fresh == ((901,) if "package_imports" in RECEIPT_TABLES[head] else (1,))
        finally:
            _drop(installation, f"{loaded.candidate.name}_copy")
    _assert_target_untouched(installation, identity, scratch)


def _identity_rows():
    rows = _history_rows()
    rows["raw_health_data_identity"] = [
        project(
            "raw_health_data_identity",
            data_type="steps",
            identity_key=f"key-{raw_id.int}",
            raw_id=raw_id,
            google_data_point_id=f"point-{raw_id.int}",
        )
        for raw_id in (MARKED, UNMARKED)
    ]
    return rows


@pytest.mark.timeout(300)
def test_reconcile_identity_from_archived_rows(installation, scratch, tmp_path, monkeypatch):
    path = _build(tmp_path / "identity.zip", _identity_rows())
    identity = _target_identity(installation)
    trapped = _trap_identity_writers(monkeypatch)
    writes = _record_verifier_writes(monkeypatch)
    # Both traps can fire: a deliberate call through the package interface, and a deliberate
    # write on the verifier's own session, are each caught.
    from app.services import identities

    with pytest.raises(_InferenceCalled):
        asyncio.run(identities.identity_backfill(None))
    assert trapped and "identity_backfill" in trapped
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.identity_aliases == 2
        with _candidate_connection(loaded) as connection:
            assert connection.execute(
                "SELECT identity_key, raw_id FROM raw_health_data_identity ORDER BY identity_key"
            ).fetchall() == [(f"key-{MARKED.int}", MARKED), (f"key-{UNMARKED.int}", UNMARKED)]
    _assert_target_untouched(installation, identity, scratch)
    # The verifier session read only: no INSERT, UPDATE or DELETE reached the candidate.
    assert writes["statements"] and not _dml(writes["statements"])
    writes["statements"].clear()
    with monkeypatch.context() as patched:
        from app.services.archive import raw_history_verification

        original_guards = raw_history_verification.verify_guards

        async def deliberate_write(session):
            from sqlalchemy import text

            await session.execute(text("DELETE FROM raw_health_data_identity WHERE false"))
            return await original_guards(session)

        patched.setattr(raw_history_verification, "verify_guards", deliberate_write)
        with package_load.loaded_candidate(path, installation, scratch):
            pass
    assert _dml(writes["statements"]) == ["DELETE FROM raw_health_data_identity WHERE false"]
    _assert_target_untouched(installation, identity, scratch)

    # Swap one binding with identical counts: the readback of the retained image refuses.
    original_get = verifier.TableRow.get

    def swapped(row, name):
        value = original_get(row, name)
        if row.table.name == "raw_health_data_identity" and name == "raw_id":
            return str(UNMARKED if value == str(MARKED) else MARKED)
        return value

    monkeypatch.setattr(verifier.TableRow, "get", swapped)
    with (
        pytest.raises(load.LoadError) as failure,
        package_load.loaded_candidate(path, installation, scratch),
    ):
        pytest.fail("wrong identity binding accepted")
    assert failure.value.code == "readback"
    _assert_target_untouched(installation, identity, scratch)


def _recover(installation):
    """The one recovery entry point, for a dead invocation in either journal phase."""
    deadline = time.monotonic() + 30
    while True:
        try:
            target.reconcile_reservation(installation)
            return
        except target.TargetRefusal as refusal:
            # The killed backend can hold the target-name lock for a moment.
            if refusal.code != "target_busy" or time.monotonic() > deadline:
                raise
            time.sleep(0.5)


class _InferenceCalled(BaseException):
    pass


# Functions that write identity state (aliases, links, chains, agreement, decisions). The
# modules also hold readers the shipped verifier uses, so writers are named one by one.
_IDENTITY_WRITERS = {
    "app.services.identities.identity_backfill": (
        "backfill_data_type",
        "relink_data_type",
        "reconcile_data_type",
        "identity_backfill",
        "analyze_identity_tables",
    ),
    "app.services.identities.identity_backfill_linking": ("settle_starts", "link_pass"),
    "app.services.identities.identity_backfill_agreement": ("record_agreement", "mark_counted"),
    "app.services.identities.identity_writes": ("add_aliases", "add_links"),
    "app.services.identities.identity_decisions": ("decide_sources",),
    "app.services.identities.hollow_names": ("link_hollow_rows",),
}


def _trap_identity_writers(monkeypatch):
    """Replace every binding of every public writer function, in every loaded module.

    A caller that imported a writer by name holds its own binding; matching by object identity
    across sys.modules traps those too, including the package's lazy re-exports.
    """
    import importlib
    import inspect

    targets = {}
    for name, attributes in _IDENTITY_WRITERS.items():
        module = importlib.import_module(name)
        for attribute in attributes:
            value = getattr(module, attribute)
            assert inspect.iscoroutinefunction(value) and value.__module__ == name
            targets[id(value)] = attribute

    def trap(attribute):
        def called(*_args, **_kwargs):
            raise _InferenceCalled(attribute)

        return called

    trapped = set()
    for module in list(sys.modules.values()):
        for attribute, value in list(vars(module).items() if module else ()):
            if id(value) in targets:
                monkeypatch.setattr(module, attribute, trap(targets[id(value)]))
                trapped.add(targets[id(value)])
    from app.services import identities

    for attribute in set(targets.values()) & set(getattr(identities, "__all__", ())):
        monkeypatch.setattr(identities, attribute, trap(attribute), raising=False)
        trapped.add(attribute)
    return trapped


def _record_verifier_writes(monkeypatch):
    """Record every statement the head verifier's engine sends."""
    from sqlalchemy import event

    recorded = {"statements": []}
    original = package_load.create_async_engine

    def recording(*args, **kwargs):
        engine = original(*args, **kwargs)

        def before(_connection, _cursor, statement, *_rest):
            recorded["statements"].append(" ".join(statement.split()))

        event.listen(engine.sync_engine, "before_cursor_execute", before)
        return engine

    monkeypatch.setattr(package_load, "create_async_engine", recording)
    return recorded


def _dml(statements):
    return [
        statement
        for statement in statements
        if statement.split(" ", 1)[0].upper() in {"INSERT", "UPDATE", "DELETE", "MERGE", "TRUNCATE"}
    ]


class _Cancelled(BaseException):
    pass


def _cancel_after(monkeypatch, module, name, *, calls=1):
    original = getattr(module, name)
    seen = []

    def wrapper(*args, **kwargs):
        result = original(*args, **kwargs)
        seen.append(1)
        if len(seen) >= calls:
            raise _Cancelled
        return result

    monkeypatch.setattr(module, name, wrapper)


@pytest.mark.timeout(300)
def test_interrupted_load_never_changes_target(installation, scratch, tmp_path, monkeypatch):
    path = _build(tmp_path / "interrupt.zip", _identity_rows())
    identity = _target_identity(installation)
    boundaries = [
        (load, "_encode", 2),  # during the COPY of the first table batch
        (load, "_create_producer", 1),  # replacement producer installed, not yet used
        (load, "_proof", 1),  # archive rows inserted under the replacement producer
        (load, "reseed_sequences", 1),  # sequences advanced in the candidate
        (package_load, "migrate", 1),  # candidate upgraded to head
        (package_load, "head_parity", 1),  # head readback finished
    ]
    for module, name, calls in boundaries:
        with monkeypatch.context() as patched:
            _cancel_after(patched, module, name, calls=calls)
            with (
                pytest.raises(_Cancelled),
                package_load.loaded_candidate(path, installation, scratch),
            ):
                pytest.fail("cancelled load completed")
        _assert_target_untouched(installation, identity, scratch)

    # A migration child that outlives its deadline is killed and the candidate discarded.
    monkeypatch.setattr(package_candidate, "MIGRATION_SECONDS", 0)
    # Look at once: on a fast host the child ends within the normal first wait, in time.
    monkeypatch.setattr(package_candidate, "_POLL_SECONDS", 0.01)
    with (
        pytest.raises(package_candidate.CandidateError),
        package_load.loaded_candidate(path, installation, scratch),
    ):
        pytest.fail("migration deadline ignored")
    monkeypatch.undo()
    _assert_target_untouched(installation, identity, scratch)

    # Hard kill: the candidate and role survive, recorded in the journal; the target does not
    # change; reconciliation under the same lock discards exactly those objects.
    script = tmp_path / "killed.py"
    script.write_text(_killed_script())
    child = subprocess.Popen(
        [sys.executable, str(script), str(path), str(scratch), str(installation.journal_directory)],
        cwd=package_candidate.ROOT,
        env={
            **os.environ,
            "PYTHONPATH": str(package_candidate.ROOT),
            "H2_INSTALLATION": _installation_json(installation),
        },
        stdout=subprocess.PIPE,
        stderr=(tmp_path / "killed.log").open("w"),
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "stalled"
        databases, roles = _leftovers(installation)
        assert len(databases) == len(roles) == 1
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
    records = sorted(installation.journal_directory.glob("package-target-*.json"))
    assert len(records) == 1
    assert json.loads(records[0].read_text())["phase"] == "candidate"
    assert _target_identity(installation) == identity
    # The dead run's private scratch (H1's run directory, with H2's load directory inside it)
    # is still on disk; recovery, not the operator, removes it.
    [run] = scratch.iterdir()
    assert run.name == f"healthos-import-{json.loads(records[0].read_text())['invocation']}"
    assert any(entry.name.startswith("load-") for entry in run.iterdir())
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)

    # A clean retry succeeds after every interruption.
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        statements = loaded.source.statements
        assert statements["copy"] == sum(
            count for key, count in statements.items() if key.startswith("batches:")
        )
    _assert_target_untouched(installation, identity, scratch)


def _installation_json(installation):
    return json.dumps(
        {
            "url": installation.url.render_as_string(hide_password=False),
            "project": installation.project.hex,
            "cluster": installation.cluster_identifier,
            "oid": installation.database_oid,
            "owner": installation.owner,
            "reference": [
                installation.virgin_schemas[None].raw_sha256,
                installation.virgin_schemas[None].catalogue_sha256,
                installation.virgin_schemas[None].sequences,
            ],
            "store": installation.journal_store.hex,
        }
    )


def _killed_script():
    return """
import json, os, sys, time
from pathlib import Path
from uuid import UUID
from sqlalchemy.engine import make_url
from app.cli import package_load
from app.services.archive.package.admission import PreflightError
from app.services.archive.package import load
from scripts import package_target as target

data = json.loads(os.environ["H2_INSTALLATION"])
raw, catalogue, sequences = data["reference"]
config = target.OfflineInstallation(
    make_url(data["url"]), UUID(data["project"]), data["cluster"], data["oid"], data["owner"],
    {None: target.VirginSchema(None, raw, catalogue, tuple(map(tuple, sequences)))},
    Path(sys.argv[3]), UUID(data["store"]), fence_check=lambda: True,
)
original = load._copy_rows
def stall(*args, **kwargs):
    result = original(*args, **kwargs)
    print("stalled", flush=True)
    time.sleep(600)
    return result
load._copy_rows = stall
with package_load.loaded_candidate(Path(sys.argv[1]), config, Path(sys.argv[2])):
    pass
"""


# Settings that keep row values out of the server log, on every session of the candidate.
PRIVATE_LOGGING = {
    "log_min_messages": "fatal",
    "client_min_messages": "error",
    "log_error_verbosity": "terse",
    "log_min_error_statement": "panic",
    "log_parameter_max_length": "0",
    "log_parameter_max_length_on_error": "0",
}


# Loaded by every Alembic child of the test through PYTHONPATH: it reads the settings on the
# child's own migration connection, as soon as that connection exists, and appends them to the
# file the test names. Test-only; the product has no hook for it.
_ALEMBIC_PROBE = """
import json, os
from sqlalchemy import event
from sqlalchemy.engine import Engine

OUT = os.environ.get("H2_ALEMBIC_SETTINGS")
NAMES = %r

if OUT:
    @event.listens_for(Engine, "connect")
    def _shown(dbapi_connection, _record):
        with dbapi_connection.cursor() as cursor:
            shown = {}
            for name in NAMES:
                cursor.execute("SHOW " + name)
                shown[name] = cursor.fetchone()[0]
        dbapi_connection.rollback()
        with open(OUT, "a") as file:
            file.write(json.dumps(shown) + "\\n")
"""


@pytest.mark.timeout(300)
def test_private_logging_reaches_every_candidate_session(
    installation, scratch, tmp_path, monkeypatch
):
    from sqlalchemy import text

    from app.services.archive import raw_history_verification

    path = _build(tmp_path / "logging.zip", _history_rows())
    seen = {}
    probe = tmp_path / "probe"
    probe.mkdir()
    (probe / "sitecustomize.py").write_text(_ALEMBIC_PROBE % (sorted(PRIVATE_LOGGING),))
    shown = tmp_path / "alembic-settings.jsonl"
    monkeypatch.setenv("H2_ALEMBIC_SETTINGS", str(shown))
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(filter(None, [str(probe), os.environ.get("PYTHONPATH")]))
    )
    original_guards = raw_history_verification.verify_guards

    async def guards_and_probe(session):
        seen["verifier"] = {
            name: (await session.execute(text(f"SHOW {name}"))).scalar_one()
            for name in PRIVATE_LOGGING
        }
        return await original_guards(session)

    monkeypatch.setattr(raw_history_verification, "verify_guards", guards_and_probe)
    with package_load.loaded_candidate(path, installation, scratch):
        pass
    # Both Alembic children (source revision, then head), each on its own connection.
    seen["migration"] = [json.loads(line) for line in shown.read_text().splitlines()]
    assert seen == {"migration": [PRIVATE_LOGGING] * 2, "verifier": PRIVATE_LOGGING}


def _migrate(url, revision):
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    environment["DATABASE_URL"] = _uri(url).replace("postgresql://", "postgresql+psycopg://", 1)
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        cwd=package_candidate.ROOT,
        env=environment,
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.fixture
def migrated_installation(template_pair, tmp_path_factory, request):
    database_url, reference_url = template_pair
    for url in template_pair:
        _migrate(url, HEAD)
    journal = tmp_path_factory.mktemp("journal")
    journal.chmod(0o700)
    configured = _configured(database_url, {HEAD: _reference(reference_url, HEAD)}, journal)
    with _recovered_after_failure(request, _quiet(configured)) as recovered:
        yield recovered


@pytest.mark.timeout(300)
def test_load_refuses_a_database_other_than_the_candidate(
    migrated_installation, scratch, tmp_path, monkeypatch
):
    installation = migrated_installation
    path = _build(tmp_path / "elsewhere.zip", _history_rows())
    identity = _target_identity(installation)
    target_url = installation.url.set(drivername="postgresql")
    original = package_load.owner_connection
    calls = []

    def wrong_database(made):
        # A wiring mistake in a caller: the loader is handed a raw session on the reserved
        # target, migrated and empty at the same head, instead of the proven candidate.
        calls.append(made.name)
        return _raw_session(target_url) if len(calls) == 1 else original(made)

    monkeypatch.setattr(package_load, "owner_connection", wrong_database)
    with (
        pytest.raises(load.LoadError) as refused,
        package_load.loaded_candidate(path, installation, scratch),
    ):
        pytest.fail("load into the reserved target accepted")
    assert refused.value.code == "candidate"
    with psycopg.connect(_uri(target_url.render_as_string(hide_password=False))) as connection:
        assert connection.execute(
            "SELECT (SELECT count(*) FROM pg_namespace WHERE nspname = 'healthos_package_load'),"
            " (SELECT count(*) FROM raw_api_responses), (SELECT count(*) FROM raw_health_data)"
        ).fetchone() == (0, 0, 0)
    assert _target_identity(installation) == identity
    assert _leftovers(installation) == ([], [])


@pytest.mark.timeout(300)
@pytest.mark.parametrize("kind", ["database", "role"])
def test_name_collision_keeps_the_other_object_and_leaves_nothing_of_ours(
    installation, scratch, tmp_path, monkeypatch, kind
):
    path = _build(tmp_path / "collision.zip", _history_rows())
    identity = _target_identity(installation)
    original = package_candidate._create
    squatted = {}

    def squat(reservation, name, role):
        # Someone else's object already carries the invocation's candidate or role name.
        squatted.update(name=name, role=role)
        statement, catalogue, value = (
            ("CREATE DATABASE {}", "SELECT oid FROM pg_database WHERE datname = %s", name)
            if kind == "database"
            else ("CREATE ROLE {}", "SELECT oid FROM pg_roles WHERE rolname = %s", role)
        )
        with psycopg.connect(_server(installation), autocommit=True) as other:
            other.execute(sql.SQL(statement).format(sql.Identifier(value)))
            squatted["oid"] = other.execute(catalogue, (value,)).fetchone()[0]
        return original(reservation, name, role)

    monkeypatch.setattr(package_candidate, "_create", squat)
    try:
        with (
            pytest.raises(target.TargetRefusal) as refused,
            package_load.loaded_candidate(path, installation, scratch),
        ):
            pytest.fail("name collision accepted")
        assert refused.value.code == "collision"
        with psycopg.connect(_server(installation), autocommit=True) as other:
            database = other.execute(
                "SELECT oid FROM pg_database WHERE datname = %s", (squatted["name"],)
            ).fetchone()
            role = other.execute(
                "SELECT oid FROM pg_roles WHERE rolname = %s", (squatted["role"],)
            ).fetchone()
        # The other object stays exactly as it was; nothing created by this invocation does.
        if kind == "database":
            assert (database, role) == ((squatted["oid"],), None)
        else:
            assert (database, role) == (None, (squatted["oid"],))
        assert _listing(installation.journal_directory) == _store_files(installation)
        assert _target_identity(installation) == identity
        monkeypatch.undo()
        with package_load.loaded_candidate(path, installation, scratch) as loaded:
            assert loaded.candidate.name != squatted["name"]
    finally:
        with psycopg.connect(_server(installation), autocommit=True) as other:
            other.execute(
                sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(squatted["name"]))
            )
            other.execute(
                sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(squatted["role"]))
            )
    _assert_target_untouched(installation, identity, scratch)


_LOCALE = (
    "SELECT datlocprovider::text, datcollate, datctype, datlocale, daticurules,"
    " pg_encoding_to_char(encoding) FROM pg_database WHERE datname = %s"
)


@pytest.fixture
def locale_installation(database_url, tmp_path_factory, request):
    """A target and its reference made with a locale other than the cluster default."""
    names = [f"healthos_locale_{index}_{os.getpid()}" for index in range(2)]
    created = []
    with psycopg.connect(_uri(database_url, "postgres"), autocommit=True) as maintenance:
        try:
            for name in names:
                maintenance.execute(
                    sql.SQL(
                        "CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8' "
                        "LOCALE_PROVIDER icu ICU_LOCALE 'und' LC_COLLATE 'C' LC_CTYPE 'C'"
                    ).format(sql.Identifier(name))
                )
                created.append(name)
            journal = tmp_path_factory.mktemp("journal")
            journal.chmod(0o700)
            target_url, reference_url = (_uri(database_url, name) for name in names)
            configured = _configured(target_url, {None: _reference(reference_url, None)}, journal)
            with _recovered_after_failure(request, _quiet(configured)) as recovered:
                yield recovered
        finally:
            for name in created:
                maintenance.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
                )


@pytest.mark.timeout(300)
def test_candidate_has_the_target_locale(locale_installation, scratch, tmp_path):
    installation = locale_installation
    path = _build(tmp_path / "locale.zip", _history_rows())
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        with psycopg.connect(_server(installation), autocommit=True) as maintenance:
            reserved = maintenance.execute(_LOCALE, (installation.url.database,)).fetchone()
            made = maintenance.execute(_LOCALE, (loaded.candidate.name,)).fetchone()
            default = maintenance.execute(_LOCALE, ("template1",)).fetchone()
    assert reserved == ("i", "C", "C", "und", None, "UTF8")
    assert reserved != default
    assert made == reserved


async def _seed_real_source(sessions, scratch):
    """Rows written by the application's own paths, then exported by the real exporter."""
    from identity_records import HEART
    from sqlalchemy import select
    from support.identity import archive_with_duplicates
    from test_package_verify_export import seed_receipts

    from app.models.identity_tables import RawSourceChain
    from app.models.plugin_archive import PluginLegacyArchive
    from app.models.plugins import InstalledPlugin
    from app.models.state import RawHealthData
    from app.services.identities.identity_backfill import identity_backfill
    from app.services.identities.identity_decisions import SourceDecision, decide_sources

    await archive_with_duplicates(sessions)
    await identity_backfill(sessions)
    async with sessions() as session:
        chain = (
            await session.scalars(
                select(RawSourceChain).where(RawSourceChain.data_type == HEART.name)
            )
        ).first()
    assert chain is not None
    await decide_sources(
        sessions,
        HEART.name,
        request=SourceDecision("confirm", chain.from_fingerprint[:12], chain.to_fingerprint[:12]),
    )
    # Webhook events and notifications come from seed_receipts. A signed batch with its
    # batch item (seed_stored_webhook) is not seeded: from a PostgreSQL source, the standalone
    # verifier itself fails on it, before H1 or H2 run.
    await seed_receipts(sessions, scratch)
    # An unsigned batch (no stored body) with one item: E admits it, unlike a signed batch
    # from a PostgreSQL source, which the standalone verifier currently fails on.
    from app.models.state import WebhookBatchItem, WebhookEvent, WebhookNotification

    element_json = {"fixture": 8}
    element = payload_hash(element_json)
    batch = sha(b"unsigned synthetic batch")
    async with sessions.begin() as session:
        session.add_all(
            [
                WebhookEvent(payload_hash=batch, raw_json=[element_json], element_count=1),
                WebhookNotification(element_hash=element, raw_json=element_json, is_valid=False),
            ]
        )
        await session.flush()
        session.add(WebhookBatchItem(batch_hash=batch, ordinal=1, element_hash=element))
    async with sessions.begin() as session:
        raw = (await session.scalars(select(RawHealthData).limit(1))).one()
        session.add(InstalledPlugin(id="fixture.legacy", registry_identity="fixture.legacy"))
        await session.flush()
        session.add(
            PluginLegacyArchive(
                id=str(UUID(int=0x1E6)),
                plugin_id="fixture.legacy",
                evidence_type="record",
                legacy_table="raw_health_data",
                legacy_pk=str(raw.id),
                channel="fixture",
                kind="activity",
                source_key="workout",
                content_hash=raw.payload_hash,
                canonical_record_id="legacy:fixture",
                verified_count=1,
                verified_sha256="b" * 64,
            )
        )


EVIDENCE_TABLES = (
    "raw_source_sightings",
    "raw_source_decisions",
    "raw_source_chains",
    "raw_health_data_identity",
    "apple_imports",
    "apple_import_packages",
    "apple_import_package_members",
    "plugin_legacy_archives",
    "plugin_payload_chunks",
    "webhook_events",
    "webhook_notifications",
    "webhook_batch_items",
)


@pytest.mark.timeout(300)
async def test_real_export_of_identity_apple_legacy_and_webhook_rows_loads_exactly(
    pg_sessions, installation, scratch, tmp_path
):
    from sqlalchemy import text

    from app.cli.package_checks import daily_checks
    from app.core.config import Settings
    from app.services.archive.package import export

    seed_scratch = tmp_path / "seed"
    seed_scratch.mkdir()
    await _seed_real_source(pg_sessions, seed_scratch)
    async with pg_sessions() as session:
        source = {
            name: (await session.execute(text(f"SELECT count(*) FROM {name}"))).scalar_one()
            for name in EVIDENCE_TABLES
        }
    path = tmp_path / "real.zip"
    async with pg_sessions() as session:
        with path.open("wb") as file:
            await export.export_snapshot(
                session,
                file,
                export.ExportOptions(),
                daily_checks(Settings(_env_file=None), timezone="UTC"),
            )

    def load_and_count():
        with package_load.loaded_candidate(path, installation, scratch) as loaded:
            return loaded.source.tables, loaded.identity_aliases

    tables, aliases = await asyncio.to_thread(load_and_count)
    assert aliases > 0
    # Every evidence table is populated at the source and reads back with the same count; the
    # readback already matched each row image against the package's own digest.
    assert {name: tables[name].rows for name in EVIDENCE_TABLES} == source
    assert all(source.values()), source


async def _seed_refutation(sessions, clock):
    """A refuted chain written by the reconciler itself (identity_backfill), as in
    test_identity_agreement_and_flapping's agreement test but with 3 initial keys and 12 newer
    disagreements: band A1 renamed A2, later fetches establish two devices."""
    from identity_records import HEART, T0, heart, store
    from test_identity_agreement_and_flapping import (
        A1,
        A2,
        HOUR,
        MINUTE,
        nightly,
        renamed_with_history,
    )

    keys = [T0 + index * MINUTE for index in range(3)]
    await renamed_with_history(sessions, clock, keys)
    clock.now = T0 + 30 * HOUR
    await store(
        sessions,
        HEART,
        *(heart(70, at=at, name=A1) for at in keys),
        *(heart(60, at=at, name=A2) for at in keys),
    )
    clock.now = T0 + 33 * HOUR
    await nightly(sessions)
    clock.now = T0 + 60 * HOUR
    newer = [clock.now - (index + 1) * MINUTE for index in range(12)]
    await store(
        sessions,
        HEART,
        *(heart(80, at=at, name=A1) for at in newer),
        *(heart(81, at=at, name=A2) for at in newer),
    )
    clock.now = T0 + 63 * HOUR
    await nightly(sessions)
    await nightly(sessions)


@pytest.mark.timeout(300)
async def test_a_reconciler_refutation_reads_back_at_both_stamps(
    pg_sessions, clock, installation, scratch, tmp_path
):
    from sqlalchemy import text

    from app.cli.package_checks import daily_checks
    from app.core.config import Settings
    from app.services.archive.package import export
    from app.services.identities.identity_verification import verify_identities

    await _seed_refutation(pg_sessions, clock)
    async with pg_sessions() as session:
        events = sorted(
            tuple(row)
            for row in await session.execute(
                text("SELECT event, count(*) FROM raw_source_chain_events GROUP BY event")
            )
        )
        _, errors, _notes = await verify_identities(session)
    # The source is consistent for the shipped verifier and holds exactly one refutation.
    assert ("refuted", 1) in events and errors == []
    path = tmp_path / "refuted.zip"
    async with pg_sessions() as session:
        with path.open("wb") as file:
            await export.export_snapshot(
                session,
                file,
                export.ExportOptions(),
                daily_checks(Settings(_env_file=None), timezone="UTC"),
            )

    def load_and_read():
        name = "raw_source_chain_events"
        with package_load.loaded_candidate(path, installation, scratch) as loaded:
            with _candidate_connection(loaded) as connection:
                loaded_events = sorted(
                    tuple(row)
                    for row in connection.execute(
                        "SELECT event, count(*) FROM raw_source_chain_events GROUP BY event"
                    )
                )
            return loaded.source.tables[name], loaded.head[name], loaded_events

    source, head, loaded_events = await asyncio.to_thread(load_and_read)
    # Read back against the package at the source stamp, then unchanged at head.
    assert source == head and source.rows == sum(count for _, count in events)
    assert loaded_events == events


_STALL_COPY = """original = load._copy_rows
def stall(*args, **kwargs):
    result = original(*args, **kwargs)
    print("stalled", flush=True)
    time.sleep(600)
    return result
load._copy_rows = stall
"""
# Stop after CREATE DATABASE succeeded and before its OID is read and journaled.
_STALL_DATABASE_OID = """from scripts import package_candidate
original = package_candidate._oid
def stall(maintenance, query, name):
    if "pg_database" in query:
        print("stalled", flush=True)
        time.sleep(600)
    return original(maintenance, query, name)
package_candidate._oid = stall
"""


@pytest.mark.timeout(300)
def test_crash_between_creating_the_database_and_recording_it(installation, scratch, tmp_path):
    path = _build(tmp_path / "unrecorded.zip", _history_rows())
    identity = _target_identity(installation)
    script = tmp_path / "killed.py"
    script.write_text(_killed_script().replace(_STALL_COPY, _STALL_DATABASE_OID))
    assert _STALL_DATABASE_OID in script.read_text()
    child = subprocess.Popen(
        [sys.executable, str(script), str(path), str(scratch), str(installation.journal_directory)],
        cwd=package_candidate.ROOT,
        env={
            **os.environ,
            "PYTHONPATH": str(package_candidate.ROOT),
            "H2_INSTALLATION": _installation_json(installation),
        },
        stdout=subprocess.PIPE,
        stderr=(tmp_path / "killed.log").open("w"),
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "stalled"
        [(database,)], [(role,)] = _leftovers(installation)
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
    [record] = installation.journal_directory.glob("package-target-*.json")
    candidate = json.loads(record.read_text())["candidate"]
    assert candidate["name"] == database and candidate["role"] == role
    assert candidate["database_oid"] is None and candidate["role_oid"] is not None
    # Ownership of the database is unproven: recovery removes the dead run's plaintext and
    # the recorded role, refuses, and keeps the database and the record for the operator.
    with pytest.raises(target.TargetRefusal) as refused:
        _recover(installation)
    assert refused.value.code == "journal"
    assert _leftovers(installation) == ([(database,)], [])
    assert record.exists() and not list(scratch.iterdir())
    assert _target_identity(installation) == identity
    # The operator inspects it, removes the invocation's database, and recovery completes.
    with psycopg.connect(_server(installation), autocommit=True) as maintenance:
        maintenance.execute(
            sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database))
        )
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    "drift",
    [
        "ALTER TABLE public.raw_api_responses ALTER COLUMN path DROP NOT NULL",
        "ALTER TABLE public.raw_api_responses ALTER COLUMN attempt ADD GENERATED BY DEFAULT AS "
        "IDENTITY",
    ],
    ids=["nullability", "identity"],
)
def test_candidate_column_flags_must_match_the_model(
    installation, scratch, tmp_path, monkeypatch, drift
):
    path = _build(tmp_path / "flags.zip", _history_rows())
    identity = _target_identity(installation)
    # The source-revision migration runs inside the candidate lifecycle.
    original = package_candidate.migrate

    def migrate_then_drift(reservation, made, revision):
        original(reservation, made, revision)
        with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
            connection.execute(drift)

    monkeypatch.setattr(package_candidate, "migrate", migrate_then_drift)
    with (
        pytest.raises(load.LoadError) as refused,
        package_load.loaded_candidate(path, installation, scratch),
    ):
        pytest.fail("candidate with drifted column flags accepted")
    assert refused.value.code == "candidate"
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
def test_loader_effective_grants_are_exactly_the_reviewed_set(
    installation, scratch, tmp_path, monkeypatch
):
    owner, rows = _plugin_rows()
    rows.update(_history_rows())
    path = _build(tmp_path / "grants.zip", rows, owners=[owner])
    found = {}
    original_release = load.release

    def sweep(load_target):
        connection, role = load_target.connection, load_target.loader_role
        # has_*_privilege includes grants to PUBLIC and through role membership.
        found["tables"] = dict(
            connection.execute(
                "SELECT c.relname::text, array_agg(p ORDER BY p) FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public' "
                "CROSS JOIN unnest(ARRAY['UPDATE', 'DELETE', 'TRUNCATE', 'REFERENCES', "
                "'TRIGGER', 'MAINTAIN']) p WHERE c.relkind IN ('r', 'p', 'v', 'm') "
                "AND has_table_privilege(%s, c.oid, p) GROUP BY 1",
                (role,),
            ).fetchall()
        )
        found["insert"] = {
            name
            for (name,) in connection.execute(
                "SELECT c.relname::text FROM pg_class c JOIN pg_namespace n "
                "ON n.oid = c.relnamespace AND n.nspname = 'public' "
                "WHERE c.relkind = 'r' AND has_table_privilege(%s, c.oid, 'INSERT')",
                (role,),
            )
        }
        found["select"] = {
            name
            for (name,) in connection.execute(
                "SELECT c.relname::text FROM pg_class c JOIN pg_namespace n "
                "ON n.oid = c.relnamespace AND n.nspname = 'public' "
                "WHERE c.relkind IN ('r', 'p', 'v', 'm') "
                "AND has_table_privilege(%s, c.oid, 'SELECT')",
                (role,),
            )
        }
        found["sequences"] = connection.execute(
            "SELECT count(*) FROM pg_class WHERE relkind = 'S' AND "
            "(has_sequence_privilege(%s, oid, 'UPDATE')"
            " OR has_sequence_privilege(%s, oid, 'USAGE')"
            " OR has_sequence_privilege(%s, oid, 'SELECT'))",
            (role, role, role),
        ).fetchone()[0]
        found["schemas"] = connection.execute(
            "SELECT count(*) FROM pg_namespace WHERE has_schema_privilege(%s, oid, 'CREATE')",
            (role,),
        ).fetchone()[0]
        found["database"] = connection.execute(
            "SELECT has_database_privilege(%s, current_database(), 'CREATE'),"
            " has_database_privilege(%s, current_database(), 'TEMP'),"
            " has_database_privilege(%s, current_database(), 'CONNECT')",
            (role, role, role),
        ).fetchone()
        found["attributes"] = connection.execute(
            "SELECT rolcanlogin, rolinherit, rolsuper, rolcreatedb, rolcreaterole, "
            "rolreplication, rolbypassrls FROM pg_roles WHERE rolname = %s",
            (role,),
        ).fetchone()
        return original_release(load_target)

    monkeypatch.setattr(load, "release", sweep)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        loaded_tables = set(loaded.source.tables)
    # Reviewed literally, not read from the code under test: the shipped invalidation triggers
    # write exactly these seven work tables, and since 0063 the raw-row triggers keep the
    # civil-day index of Google summaries (an eighth).
    work = {
        "coverage_dirty",
        "derived_day_pending",
        "derived_days",
        "google_heart_hours",
        "google_heart_pending",
        "google_step_hours",
        "google_step_pending",
        "google_summary_discordant_days",
    }
    derived = {name for name, spec in TABLE_CATALOG.items() if spec.category == TableClass.DERIVED}
    assert found["tables"] == {name: ["DELETE", "UPDATE"] for name in work}
    assert found["insert"] == loaded_tables | {load.OWNER_TABLE} | work
    assert found["select"] == loaded_tables | {load.OWNER_TABLE} | work | derived
    assert found["sequences"] == found["schemas"] == 0
    assert found["database"] == (False, False, False)
    assert found["attributes"] == (False, False, False, False, False, False, False)


@contextmanager
def _raw_session(url):
    """An owner-like session that skips the candidate proof, as a caller's mistake would."""
    with psycopg.connect(
        url.render_as_string(hide_password=False),
        options="-c search_path=public -c TimeZone=UTC",
        autocommit=True,
    ) as connection:
        yield connection


class _Recorded:
    """A connection that records every statement sent through execute."""

    def __init__(self, connection, log):
        self._connection = connection
        self._log = log

    def execute(self, query, *args, **kwargs):
        text = query if isinstance(query, str) else query.as_string(self._connection)
        self._log.append(" ".join(text.split()))
        return self._connection.execute(query, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._connection, name)


@pytest.mark.timeout(300)
def test_refused_connection_receives_no_cleanup_statement(
    template_pair, migrated_installation, scratch, tmp_path, monkeypatch
):
    installation = migrated_installation
    _, elsewhere = template_pair
    path = _build(tmp_path / "misrouted.zip", _history_rows())
    identity = _target_identity(installation)
    # Another database, migrated at the same head, already holds a schema with the staging
    # name and a table in it: nothing of it may be dropped.
    with psycopg.connect(_uri(elsewhere)) as connection:
        connection.execute("CREATE SCHEMA healthos_package_load")
        connection.execute("CREATE TABLE healthos_package_load.sentinel (v integer)")
    sent = []

    @contextmanager
    def misrouted(_made):
        with _raw_session(make_url(elsewhere).set(drivername="postgresql")) as connection:
            yield _Recorded(connection, sent)

    monkeypatch.setattr(package_load, "owner_connection", misrouted)
    with (
        pytest.raises(load.LoadError) as refused,
        package_load.loaded_candidate(path, installation, scratch),
    ):
        pytest.fail("load into another database accepted")
    assert refused.value.code == "candidate"
    assert sent == [load._CURRENT]
    with psycopg.connect(_uri(elsewhere)) as connection:
        assert connection.execute(
            "SELECT count(*) FROM healthos_package_load.sentinel"
        ).fetchone() == (0,)
    assert _target_identity(installation) == identity
    assert _leftovers(installation) == ([], [])


@pytest.mark.timeout(300)
def test_migration_uses_the_reservation_endpoint_and_proves_the_candidate(
    installation, scratch, tmp_path, monkeypatch
):
    from dataclasses import replace

    # The operator's URL names no host: libpq takes it from the environment, as the holder
    # resolved it. The migration child must reach that same endpoint, not a default one.
    monkeypatch.setenv("PGHOST", installation.url.host)
    monkeypatch.setenv("PGPORT", str(installation.url.port))
    hostless = replace(installation, url=installation.url._replace(host=None, port=None))
    path = _build(tmp_path / "hostless.zip", _history_rows())
    identity = _target_identity(installation)
    with package_load.loaded_candidate(path, hostless, scratch) as loaded:
        assert loaded.source.marked_parents == 2
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
def test_every_candidate_connection_proves_cluster_name_and_oid(
    installation, scratch, tmp_path, monkeypatch
):
    from dataclasses import replace

    path = _build(tmp_path / "proof.zip", _history_rows())
    identity = _target_identity(installation)
    original = package_candidate.migrate
    relations = []

    def migrate_elsewhere(reservation, made, revision):
        # The recorded identity names another OID: the child must refuse before Alembic runs.
        wrong = replace(made, database_oid=made.database_oid + 1)
        try:
            original(reservation, wrong, revision)
        finally:
            with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
                relations.append(
                    connection.execute(
                        "SELECT count(*) FROM pg_class c JOIN pg_namespace n "
                        "ON n.oid = c.relnamespace WHERE n.nspname = 'public'"
                    ).fetchone()[0]
                )

    monkeypatch.setattr(package_candidate, "migrate", migrate_elsewhere)
    with (
        pytest.raises(target.TargetRefusal) as refused,
        package_load.loaded_candidate(path, installation, scratch),
    ):
        pytest.fail("migration of an unproven database accepted")
    assert refused.value.code == "target_identity"
    assert relations == [0]
    _assert_target_untouched(installation, identity, scratch)
    monkeypatch.undo()
    # An owner session that reaches another database is refused by its first statement.
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        wrong = replace(loaded.candidate, database_oid=loaded.candidate.database_oid + 1)
        with pytest.raises(target.TargetRefusal) as unproven:
            with package_candidate.owner_connection(wrong):
                pytest.fail("unproven owner session yielded")
        assert unproven.value.code == "target_identity"
    _assert_target_untouched(installation, identity, scratch)


def _server_log():
    """This lane's own disposable server log; integration gates name the container."""
    container = os.environ.get("HEALTHOS_PG_DOCKER")
    if not container:
        pytest.skip("server log needs HEALTHOS_PG_DOCKER")
    return subprocess.run(
        ["docker", "logs", container], capture_output=True, text=True, check=True, timeout=60
    )


def _assert_private(error, canary, caplog, sizes, capfd):
    import traceback

    shown = "".join(traceback.format_exception(error))
    assert canary not in shown and canary not in repr(error.args)
    assert error.__cause__ is None and error.__context__ is None
    assert canary not in caplog.text
    captured = capfd.readouterr()
    assert canary not in captured.out and canary not in captured.err
    _assert_server_log_clean(canary, sizes)


@pytest.mark.timeout(300)
def test_private_values_reach_neither_client_error_nor_server_log(
    installation, scratch, tmp_path, monkeypatch, caplog, capfd
):
    import logging
    from uuid import uuid4

    from sqlalchemy import text

    from app.services.archive import raw_history_verification

    caplog.set_level(logging.DEBUG)
    logging.getLogger("sqlalchemy").setLevel(logging.DEBUG)
    canary = f"private-{uuid4().hex}"
    rows = _history_rows()
    # Two records with one natural key: the server's unique violation would quote it.
    rows["raw_health_data"] += [
        project(
            "raw_health_data",
            id=UUID(int=0xD0 + index),
            google_data_point_id=canary,
            data_type="steps",
            raw_json=encode.JsonText(json.dumps(RAW_JSON).encode()),
            payload_hash=payload_hash(RAW_JSON),
            response_id=5,
        )
        for index in range(2)
    ]
    path = _build(tmp_path / "duplicate.zip", rows)
    # Evidence that the failure is the server's unique violation inside the parents' COPY.
    reached = []
    original_copy = load._copy_rows

    def recording_copy(target_, package, destination, rows_, counters):
        try:
            return original_copy(target_, package, destination, rows_, counters)
        except load.LoadError as error:
            reached.append((destination[0], error.code))
            raise

    # At the driver boundary: only the SQLSTATE of what the server raised, never its text.
    states = []
    original_database = load._database

    @contextmanager
    def recording_database(code):
        with original_database(code):
            try:
                yield
            except psycopg.Error as error:
                states.append((code, error.sqlstate))
                raise

    monkeypatch.setattr(load, "_copy_rows", recording_copy)
    monkeypatch.setattr(load, "_database", recording_database)
    sizes = _log_sizes()
    with pytest.raises(load.LoadError) as copy_failure:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("duplicate natural key loaded")
    monkeypatch.setattr(load, "_database", original_database)
    assert reached == [(("public", "raw_health_data"), "load")]
    assert states == [("load", "23505")]  # unique_violation
    _assert_private(copy_failure.value, canary, caplog, sizes, capfd)

    # A failing statement on the head verifier's own session, carrying the canary as text.
    path = _build(tmp_path / "verifier.zip", _history_rows())

    failed_statement = []

    async def failing_guards(session):
        try:
            await session.execute(text(f"SELECT 1 / 0 WHERE '{canary}' <> ''"))
        except Exception as error:
            failed_statement.append(type(error).__name__)
            raise

    monkeypatch.setattr(raw_history_verification, "verify_guards", failing_guards)
    sizes = _log_sizes()
    with pytest.raises(load.LoadError) as verifier_failure:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("failing verifier accepted")
    # The server really refused the statement on the verifier's session.
    assert failed_statement == ["DataError"] and verifier_failure.value.code == "verify"
    _assert_private(verifier_failure.value, canary, caplog, sizes, capfd)


def _killed_run(installation, scratch, tmp_path, path):
    """SIGKILL a load after its first table: the candidate, record and plaintext scratch stay."""
    script = tmp_path / "killed.py"
    script.write_text(_killed_script())
    child = subprocess.Popen(
        [sys.executable, str(script), str(path), str(scratch), str(installation.journal_directory)],
        cwd=package_candidate.ROOT,
        env={
            **os.environ,
            "PYTHONPATH": str(package_candidate.ROOT),
            "H2_INSTALLATION": _installation_json(installation),
        },
        stdout=subprocess.PIPE,
        stderr=(tmp_path / "killed.log").open("w"),
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "stalled"
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
    [record] = installation.journal_directory.glob("package-target-*.json")
    [run] = scratch.iterdir()
    return record, run


@pytest.mark.timeout(300)
def test_recovery_keeps_the_record_until_the_recorded_scratch_is_gone(
    installation, scratch, tmp_path
):
    path = _build(tmp_path / "scratch.zip", _history_rows())
    identity = _target_identity(installation)
    record, run = _killed_run(installation, scratch, tmp_path, path)
    # The recorded scratch root is missing (moved away): nothing proves the plaintext gone.
    moved = tmp_path / "moved"
    scratch.rename(moved)
    with pytest.raises(target.TargetRefusal) as missing:
        _recover(installation)
    assert missing.value.code == "journal" and record.exists()
    moved.rename(scratch)
    # A run marker for another project is not this record's run: refuse, keep both.
    marker = run / "invocation.json"
    original = marker.read_bytes()
    document = json.loads(original)
    marker.write_text(json.dumps({**document, "project": "0" * 32}))
    marker.chmod(0o600)
    with pytest.raises(target.TargetRefusal) as foreign:
        _recover(installation)
    assert foreign.value.code == "journal" and record.exists() and run.exists()
    marker.write_bytes(original)
    # The recorded candidate database now belongs to another role: keep it and the record.
    with psycopg.connect(_server(installation), autocommit=True) as maintenance:
        [(database,)], _ = _leftovers(installation)
        maintenance.execute("CREATE ROLE healthos_h2_other_owner")
        maintenance.execute(
            sql.SQL("ALTER DATABASE {} OWNER TO healthos_h2_other_owner").format(
                sql.Identifier(database)
            )
        )
        try:
            with pytest.raises(target.TargetRefusal) as reassigned:
                _recover(installation)
            assert reassigned.value.code == "journal" and record.exists()
            assert _leftovers(installation)[0] == [(database,)]
            maintenance.execute(
                sql.SQL("ALTER DATABASE {} OWNER TO CURRENT_USER").format(sql.Identifier(database))
            )
        finally:
            maintenance.execute(
                sql.SQL("ALTER DATABASE {} OWNER TO CURRENT_USER").format(sql.Identifier(database))
            )
            maintenance.execute("DROP ROLE healthos_h2_other_owner")
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
def test_orderly_exit_clears_the_run_before_retiring_the_record(
    installation, scratch, tmp_path, monkeypatch
):
    path = _build(tmp_path / "orderly.zip", _history_rows())
    identity = _target_identity(installation)
    original = os.unlink
    seen = []

    def unlink(name, *args, **kwargs):
        # The record is retired only once the run directory holds no plaintext any more.
        if str(name).startswith("package-target-") and str(name).endswith(".json"):
            [run] = scratch.iterdir()
            seen.append(sorted(entry.name for entry in run.iterdir()))
        return original(name, *args, **kwargs)

    monkeypatch.setattr(target.os, "unlink", unlink)
    with package_load.loaded_candidate(path, installation, scratch):
        pass
    monkeypatch.undo()
    assert seen == [[]]
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("parent", "change"),
    [
        (MARKED, {"data_type": "sleep", "google_data_point_id": "point-other"}),
        (MARKED, {"google_data_point_id": "point-other"}),
        (UNMARKED, {"data_type": "sleep"}),
    ],
    ids=["marked-type-and-point", "marked-point", "unmarked-type"],
)
def test_event_bound_to_another_record_is_refused(installation, scratch, tmp_path, parent, change):
    rows = _history_rows()
    # E and H1 admit an event whose UUID names one parent but whose type or point is another's.
    [event] = [row for row in rows["raw_health_data_events"] if row["raw_id"] == parent][:1]
    event.update(change)
    path = _build(tmp_path / "rebound.zip", rows)
    identity = _target_identity(installation)
    with pytest.raises(load.LoadError) as refused:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("event bound to another record loaded")
    assert refused.value.code == "history"
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("fault", ["empty-source-map", "owner-enabled", "delivery-at-head"])
def test_comparison_covers_every_packaged_table_owner_and_delivery(
    installation, scratch, tmp_path, monkeypatch, fault
):
    owner, rows = _plugin_rows()
    rows.update(_history_rows())
    path = _build(tmp_path / "scope.zip", rows, owners=[owner])
    identity = _target_identity(installation)
    if fault == "empty-source-map":
        # The reviewer's probe: head parity handed a source result without any table.
        from dataclasses import replace
        from types import MappingProxyType

        with package_load.loaded_candidate(path, installation, scratch) as loaded:
            empty = replace(loaded.source, tables=MappingProxyType({}))
            with _candidate_connection(loaded) as connection, pytest.raises(load.LoadError):
                package_load.head_parity(connection, loaded.package, empty)
        _assert_target_untouched(installation, identity, scratch)
        return
    elif fault == "owner-enabled":
        monkeypatch.setattr(
            load, "_OWNERS", load._OWNERS.replace("'disabled', false", "'disabled', true")
        )
    else:
        original = package_load.migrate

        def deliver_then_upgrade(reservation, made, revision):
            with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
                connection.execute(
                    "INSERT INTO plugin_webhook_deliveries (plugin_id, source, delivery_id, status,"
                    " received_at) VALUES (%s, 'fixture', 'late', 'complete', now())",
                    (owner["plugin_id"],),
                )
            return original(reservation, made, revision)

        monkeypatch.setattr(package_load, "migrate", deliver_then_upgrade)
    with pytest.raises(load.LoadError) as refused:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail(f"{fault} accepted")
    assert refused.value.code == "readback"
    _assert_target_untouched(installation, identity, scratch)


def _terminate_holder(installation, ended):
    """End the reservation's maintenance session from outside, as a server restart would.

    Every holder on the server, by name: callers are server_wide("ends_reservations"), so the
    only holder is this test's. What was ended is recorded and asserted by the test after the
    load returns; an assertion raised here, inside the product's lifecycle, would surface only
    as the phase of the recovery outcome ('load', 'verify'), not as what was actually found.
    """
    with psycopg.connect(_server(installation), autocommit=True) as other:
        ended.append(
            other.execute(
                "SELECT pg_terminate_backend(pid, 5000) FROM pg_stat_activity "
                "WHERE datname = 'postgres' AND application_name = 'healthos-package-reservation'"
            ).fetchall()
        )


@pytest.mark.timeout(300)
@pytest.mark.server_wide("ends_reservations")
@pytest.mark.parametrize("phase", ["before-head-migration", "final-verification"])
def test_lost_holder_never_reaches_the_handoff(installation, scratch, tmp_path, monkeypatch, phase):
    from app.services.archive import raw_history_verification

    path = _build(tmp_path / "holder.zip", _history_rows())
    identity = _target_identity(installation)
    ended = []
    if phase == "before-head-migration":
        original = package_load.migrate

        def lose_then_migrate(reservation, made, revision):
            _terminate_holder(installation, ended)
            return original(reservation, made, revision)

        monkeypatch.setattr(package_load, "migrate", lose_then_migrate)
    else:
        original_guards = raw_history_verification.verify_guards

        async def lose_then_verify(session):
            _terminate_holder(installation, ended)
            return await original_guards(session)

        monkeypatch.setattr(raw_history_verification, "verify_guards", lose_then_verify)
    with pytest.raises((target.TargetRefusal, load.LoadError)) as lost:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("handoff after the reservation was lost")
    # Exactly one holder existed and was ended, once.
    assert ended == [[(True,)]]
    # Without its holder the lifecycle cannot discard: the fixed outcome says recovery is
    # required and keeps the primary reason.
    assert (lost.value.code, getattr(lost.value, "phase", None)) == ("recovery", "lock_lost")
    # The candidate stays recorded for recovery, which a fresh lock may now run.
    monkeypatch.undo()
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
def test_history_staging_is_keyed_and_proofs_stay_row_sized(
    installation, scratch, tmp_path, monkeypatch
):
    path = _build(tmp_path / "keyed.zip", _history_rows())
    identity = _target_identity(installation)
    seen = {}
    original = load._replay_history

    def inspect(load_target, *args):
        seen["indexes"] = [
            definition
            for (definition,) in load_target.connection.execute(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = %s AND tablename = 'history'",
                (load_target.staging_schema,),
            )
        ]
        return original(load_target, *args)

    monkeypatch.setattr(load, "_replay_history", inspect)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.source.archived_events == 5
    assert any("(raw_id, id)" in definition for definition in seen["indexes"]), seen
    # No proof concatenates a parent's events into one server value.
    for template in (load._EXPECTED, load._PER_PARENT, load._ALL_EVENTS, load._BOUND_EVENTS):
        assert "string_agg" not in template
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
def test_candidate_accepts_no_connection_until_it_is_private(
    installation, scratch, tmp_path, monkeypatch
):
    path = _build(tmp_path / "closed.zip", _history_rows())
    identity = _target_identity(installation)
    original = package_candidate.cluster_statement
    observed = []

    def recording(maintenance, statement):
        original(maintenance, statement)
        text = statement.as_string(maintenance)
        if " DATABASE " in f" {text} ":
            name = text.split('"')[1]
            allowed = maintenance.execute(
                "SELECT datallowconn FROM pg_database WHERE datname = %s", (name,)
            ).fetchone()
            observed.append((text.split()[0], allowed))

    monkeypatch.setattr(package_candidate, "cluster_statement", recording)
    with package_load.loaded_candidate(path, installation, scratch):
        pass
    # Created closed; PUBLIC's rights revoked and private logging set while closed; then opened.
    created, *configured, opened = [entry for entry in observed if entry[0] != "DROP"]
    assert created == ("CREATE", (False,))
    assert configured and all(allowed == (False,) for _, allowed in configured)
    assert opened == ("ALTER", (True,))
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("drift", ["producer-owner", "new-sequence-advanced"])
def test_initial_producer_and_new_sequences_are_pinned(
    installation, scratch, tmp_path, monkeypatch, drift
):
    head = "20261208_0060_no_replace" if drift == "new-sequence-advanced" else HEAD
    path = _build(tmp_path / "pinned.zip", _history_rows(), head=head)
    identity = _target_identity(installation)
    if drift == "producer-owner":
        original = package_candidate.migrate

        def migrate_then_reown(reservation, made, revision):
            original(reservation, made, revision)
            with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
                connection.execute("CREATE ROLE healthos_h2_producer_owner")
                connection.execute(
                    "ALTER FUNCTION public.raw_health_data_record_event() "
                    "OWNER TO healthos_h2_producer_owner"
                )

        monkeypatch.setattr(package_candidate, "migrate", migrate_then_reown)
        expected = "producer"
    else:
        original = package_load.migrate

        def upgrade_then_advance(reservation, made, revision):
            original(reservation, made, revision)
            # The receipt table and its sequence are new at head for a pre-G source.
            with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
                connection.execute("SELECT nextval('public.package_imports_id_seq')")

        monkeypatch.setattr(package_load, "migrate", upgrade_then_advance)
        expected = "sequence"
    try:
        with pytest.raises(load.LoadError) as refused:
            with package_load.loaded_candidate(path, installation, scratch):
                pytest.fail(f"{drift} accepted")
        assert refused.value.code == expected
    finally:
        if drift == "producer-owner":
            with psycopg.connect(_server(installation), autocommit=True) as maintenance:
                maintenance.execute("DROP ROLE IF EXISTS healthos_h2_producer_owner")
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("oracle", ["readback-alone", "identity-verifier-alone"])
def test_each_identity_oracle_refuses_a_swapped_binding_alone(
    installation, scratch, tmp_path, monkeypatch, oracle
):
    from app.services import identities as identity_services

    path = _build(tmp_path / "swapped.zip", _identity_rows())
    identity = _target_identity(installation)
    original_get = verifier.TableRow.get

    def swapped(row, name):
        value = original_get(row, name)
        if row.table.name == "raw_health_data_identity" and name == "raw_id":
            return str(UNMARKED if value == str(MARKED) else MARKED)
        return value

    monkeypatch.setattr(verifier.TableRow, "get", swapped)
    if oracle == "readback-alone":
        # The identity verifier sees nothing wrong.
        async def quiet(session):
            return 2, [], []

        monkeypatch.setattr(package_load, "verify_identities", quiet)
        assert identity_services.verify_identities is not quiet
    else:
        # Readback of the identity table is skipped at both stamps.
        original_readback = load.readback

        def skip_identity(connection, package, name):
            if name == "raw_health_data_identity":
                accounting = package.accounting[name]
                return load.TableReadback(accounting.retained, accounting.retained_digest)
            return original_readback(connection, package, name)

        monkeypatch.setattr(load, "readback", skip_identity)
        monkeypatch.setattr(package_load, "readback", skip_identity)
    with pytest.raises(load.LoadError) as refused:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("swapped identity binding accepted")
    assert refused.value.code == "readback"
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
def test_recovery_keeps_a_role_recreated_under_the_recorded_name(installation, scratch, tmp_path):
    path = _build(tmp_path / "role.zip", _history_rows())
    identity = _target_identity(installation)
    record, _run = _killed_run(installation, scratch, tmp_path, path)
    role = json.loads(record.read_text())["candidate"]["role"]
    with psycopg.connect(_server(installation), autocommit=True) as maintenance:
        [(database,)], _ = _leftovers(installation)
        maintenance.execute(
            sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database))
        )
        maintenance.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
        maintenance.execute(sql.SQL("CREATE ROLE {}").format(sql.Identifier(role)))
        try:
            # Same name, another OID: not this invocation's role. Keep it and the record.
            with pytest.raises(target.TargetRefusal) as refused:
                _recover(installation)
            assert refused.value.code == "journal" and record.exists()
            assert _leftovers(installation)[1] == [(role,)]
        finally:
            maintenance.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


@pytest.fixture
def builtin_installation(database_url, tmp_path_factory, request):
    """A target whose locale provider this import has not proved: builtin."""
    names = [f"healthos_builtin_{index}_{os.getpid()}" for index in range(2)]
    created = []
    with psycopg.connect(_uri(database_url, "postgres"), autocommit=True) as maintenance:
        try:
            for name in names:
                maintenance.execute(
                    sql.SQL(
                        "CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8' "
                        "LOCALE_PROVIDER builtin BUILTIN_LOCALE 'C.UTF-8' "
                        "LC_COLLATE 'C' LC_CTYPE 'C'"
                    ).format(sql.Identifier(name))
                )
                created.append(name)
            journal = tmp_path_factory.mktemp("journal")
            journal.chmod(0o700)
            target_url, reference_url = (_uri(database_url, name) for name in names)
            configured = _configured(target_url, {None: _reference(reference_url, None)}, journal)
            with _recovered_after_failure(request, _quiet(configured)) as recovered:
                yield recovered
        finally:
            for name in created:
                maintenance.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
                )


@pytest.fixture
def second_installation(database_url, tmp_path_factory, request):
    """Another target (with its own reference and journal store) on the same server."""
    names = [f"healthos_second_{index}_{os.getpid()}" for index in range(2)]
    created = []
    with psycopg.connect(_uri(database_url, "postgres"), autocommit=True) as maintenance:
        try:
            for name in names:
                maintenance.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name))
                )
                created.append(name)
            journal = tmp_path_factory.mktemp("journal")
            journal.chmod(0o700)
            target_url, reference_url = (_uri(database_url, name) for name in names)
            configured = _configured(target_url, {None: _reference(reference_url, None)}, journal)
            with _recovered_after_failure(request, _quiet(configured)) as recovered:
                yield recovered
        finally:
            for name in created:
                maintenance.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
                )


@pytest.mark.timeout(300)
def test_a_held_target_stays_intact_through_another_targets_discard(
    installation, second_installation, scratch, tmp_path
):
    path = _build(tmp_path / "two.zip", _history_rows())
    first, second = installation, second_installation
    first_identity, second_identity = _target_identity(first), _target_identity(second)
    second_scratch = tmp_path / "second-scratch"
    second_scratch.mkdir(mode=0o700)
    with package_load.loaded_candidate(path, second, second_scratch) as held:
        with _candidate_connection(held) as connection:
            before = package_load.head_parity(
                connection, held.package, held.source, alive=held.reservation.holds
            )
        # The first target loads to the end and discards its own candidate meanwhile.
        with package_load.loaded_candidate(path, first, scratch) as loaded:
            assert loaded.candidate.name != held.candidate.name
        assert _leftovers(first) == ([(held.candidate.name,)], [(held.candidate.role,)])
        assert _target_identity(first) == first_identity
        assert _listing(first.journal_directory) == _store_files(first)
        assert not list(scratch.iterdir())
        # The held target, verified on its own: holder, readback at head and the verifiers.
        assert held.reservation.holds()
        with _candidate_connection(held) as connection:
            after = package_load.head_parity(
                connection, held.package, held.source, alive=held.reservation.holds
            )
        assert after == before == held.head
        assert asyncio.run(package_load._verify_at_head(held.candidate)) == held.identity_aliases
    _assert_target_untouched(second, second_identity, second_scratch)
    _assert_target_untouched(first, first_identity, scratch)


@pytest.mark.timeout(300)
def test_unproved_locale_configuration_is_refused_before_creation(
    builtin_installation, scratch, tmp_path
):
    installation = builtin_installation
    path = _build(tmp_path / "builtin.zip", _history_rows())
    identity = _target_identity(installation)
    with pytest.raises(target.TargetRefusal) as refused:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("candidate made with an unproved locale provider")
    assert refused.value.code == "target_schema"
    assert _target_identity(installation) == identity
    assert _leftovers(installation) == ([], [])
    assert _listing(installation.journal_directory) == _store_files(installation)


@pytest.mark.timeout(300)
def test_recovery_refuses_a_replacement_scratch_root(installation, scratch, tmp_path):
    path = _build(tmp_path / "replaced.zip", _history_rows())
    identity = _target_identity(installation)
    record, run = _killed_run(installation, scratch, tmp_path, path)
    survivor = run.name
    moved = tmp_path / "moved"
    scratch.rename(moved)
    scratch.mkdir(mode=0o700)  # an empty private directory at the recorded path
    with pytest.raises(target.TargetRefusal) as replaced:
        _recover(installation)
    assert replaced.value.code == "journal" and record.exists()
    assert (moved / survivor).is_dir()  # the dead run's plaintext still exists elsewhere
    scratch.rmdir()
    moved.rename(scratch)
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
def test_recovery_removes_the_marker_last_and_requires_the_reserved_marker(
    installation, scratch, tmp_path, monkeypatch
):
    path = _build(tmp_path / "marker.zip", _history_rows())
    identity = _target_identity(installation)
    record, run = _killed_run(installation, scratch, tmp_path, path)
    marker = run / "invocation.json"
    reserved = marker.read_bytes()
    # In phase candidate only H1's reserved document is this run's marker, not its input one.
    marker.write_text(json.dumps({"phase": "input", "invocation": run.name.split("-")[-1]}))
    marker.chmod(0o600)
    with pytest.raises(target.TargetRefusal) as input_only:
        _recover(installation)
    assert input_only.value.code == "journal" and record.exists()
    marker.write_bytes(reserved)
    # A kill during removal must leave the marker for the retry: it goes last.
    original = os.unlink
    removed = []

    def unlink(name, *args, **kwargs):
        removed.append(str(name))
        return original(name, *args, **kwargs)

    monkeypatch.setattr(target.os, "unlink", unlink)
    _recover(installation)
    monkeypatch.undo()
    files = [name for name in removed if not name.startswith("package-target-")]
    assert files and files[-1] == "invocation.json", files
    _assert_target_untouched(installation, identity, scratch)


class _Interrupted(BaseException):
    """Stands in for a kill inside a cleanup: nothing after it removes anything in the run."""


class _Listing(list):
    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def close(self):
        pass


def _plant(run):
    """Plaintext of the kinds a run holds: a top-level file (the verifier's index lives in
    one) and a nested one (the loader's spill directory)."""
    for path, data in ((run / "index", b"synthetic index"), (run / "spill" / "rows", b"rows")):
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.write_bytes(data)
        path.chmod(0o600)


def _interrupt_run_cleanup(monkeypatch, run, when):
    """Interrupt the first removal in ``run`` of a payload (``when="payload"``), or right after
    its marker is unlinked (``when="marker"``); every later removal there is interrupted too.
    Or fail the first fsync of the run directory once with an I/O error (``when="fsync"``).
    Directory enumeration lists the marker first, as a file system may."""
    status = run.stat()
    identity = (status.st_dev, status.st_ino)
    state = {"killed": False}
    unlink, rmdir, scandir, fsync = os.unlink, os.rmdir, os.scandir, os.fsync

    def inside(dir_fd):
        if not isinstance(dir_fd, int):
            return False
        info = os.fstat(dir_fd)
        return (info.st_dev, info.st_ino) == identity

    def guarded(remove):
        def removal(name, *args, dir_fd=None, **kwargs):
            if not inside(dir_fd):
                return remove(name, *args, dir_fd=dir_fd, **kwargs)
            if state["killed"] or (when == "payload" and name != "invocation.json"):
                state["killed"] = True
                raise _Interrupted
            remove(name, *args, dir_fd=dir_fd, **kwargs)
            if when == "marker" and name == "invocation.json":
                state["killed"] = True
                raise _Interrupted
            return None

        return removal

    def ordered(path=".", *args, **kwargs):
        listing = scandir(path, *args, **kwargs)
        if not inside(path):
            return listing
        with listing:
            return _Listing(sorted(listing, key=lambda entry: entry.name != "invocation.json"))

    def failing_fsync(descriptor):
        if not state["killed"] and inside(descriptor):
            state["killed"] = True
            raise OSError(errno.EIO, "synthetic I/O error")
        return fsync(descriptor)

    if when == "fsync":
        monkeypatch.setattr(target.os, "fsync", failing_fsync)
    else:
        monkeypatch.setattr(target.os, "unlink", guarded(unlink))
        monkeypatch.setattr(target.os, "rmdir", guarded(rmdir))
    monkeypatch.setattr(target.os, "scandir", ordered)
    return state


def _one_marked_run(scratch):
    """Exactly one run is left and it still names its record; its entries."""
    [run] = scratch.iterdir()
    names = sorted(entry.name for entry in run.iterdir())
    assert "invocation.json" in names, names
    return names


def _lose_holder_and_break_the_run_cleanup(installation, scratch, monkeypatch, when):
    """At final verification: plant payloads, arm the cleanup fault, end the holder."""
    from app.services.archive import raw_history_verification

    ended, armed = [], {}
    original_guards = raw_history_verification.verify_guards

    async def lose_then_verify(session):
        [run] = scratch.iterdir()
        _plant(run)
        armed["state"] = _interrupt_run_cleanup(monkeypatch, run, when)
        # With a candidate recorded and the holder gone, H1 keeps its record: only the outer
        # run exit is left to remove the plaintext.
        _terminate_holder(installation, ended)
        return await original_guards(session)

    monkeypatch.setattr(raw_history_verification, "verify_guards", lose_then_verify)
    return ended, armed


@pytest.mark.timeout(300)
@pytest.mark.server_wide("ends_reservations")
@pytest.mark.parametrize("when", ["payload", "marker"])
def test_interrupted_run_cleanup_after_a_lost_holder_recovers_and_retries(
    installation, scratch, tmp_path, monkeypatch, when
):
    path = _build(tmp_path / "interrupted.zip", _history_rows())
    identity = _target_identity(installation)
    ended, armed = _lose_holder_and_break_the_run_cleanup(installation, scratch, monkeypatch, when)
    with pytest.raises(_Interrupted):
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("handoff after the reservation was lost")
    monkeypatch.undo()
    assert ended == [[(True,)]] and armed["state"] == {"killed": True}
    [record] = installation.journal_directory.glob("package-target-*.json")
    assert json.loads(record.read_text())["phase"] == "candidate"
    # The interruption left a run that still names its record, or an empty one.
    [run] = scratch.iterdir()
    left = sorted(entry.name for entry in run.iterdir())
    if when == "marker":
        assert left == []
    else:
        assert "invocation.json" in left and "index" in left, left
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.source.marked_parents == 2
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.server_wide("ends_reservations")
def test_failed_run_fsync_after_a_lost_holder_keeps_the_marker_and_recovers(
    installation, scratch, tmp_path, monkeypatch
):
    path = _build(tmp_path / "fsync.zip", _history_rows())
    identity = _target_identity(installation)
    ended, armed = _lose_holder_and_break_the_run_cleanup(
        installation, scratch, monkeypatch, "fsync"
    )
    with pytest.raises(load.LoadError) as stopped:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("handoff after the reservation was lost")
    monkeypatch.undo()
    assert ended == [[(True,)]] and armed["state"] == {"killed": True}
    # The failed cleanup is reported as needing recovery, with the first failure's phase.
    assert (stopped.value.code, stopped.value.phase) == ("recovery", "lock_lost")
    [record] = installation.journal_directory.glob("package-target-*.json")
    assert json.loads(record.read_text())["phase"] == "candidate"
    # Payloads were removed before the failed fsync; the marker stayed.
    assert _one_marked_run(scratch) == ["invocation.json"]
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.source.marked_parents == 2
    _assert_target_untouched(installation, identity, scratch)


def _plant_and_arm_at_verification(scratch, monkeypatch, when):
    from app.services.archive import raw_history_verification

    armed = {}
    original_guards = raw_history_verification.verify_guards

    async def plant_then_verify(session):
        [run] = scratch.iterdir()
        _plant(run)
        armed["state"] = _interrupt_run_cleanup(monkeypatch, run, when)
        return await original_guards(session)

    monkeypatch.setattr(raw_history_verification, "verify_guards", plant_then_verify)
    return armed


@pytest.mark.timeout(300)
@pytest.mark.parametrize("where", ["orderly-retirement", "recovery"])
def test_interrupted_retirement_or_recovery_recovers_and_retries(
    installation, scratch, tmp_path, monkeypatch, where
):
    path = _build(tmp_path / "interrupted.zip", _history_rows())
    identity = _target_identity(installation)
    if where == "orderly-retirement":
        armed = _plant_and_arm_at_verification(scratch, monkeypatch, "payload")
        with pytest.raises(_Interrupted):
            with package_load.loaded_candidate(path, installation, scratch):
                pass
        monkeypatch.undo()
        [record] = installation.journal_directory.glob("package-target-*.json")
        assert json.loads(record.read_text())["phase"] == "reserved"
    else:
        record, run = _killed_run(installation, scratch, tmp_path, path)
        _plant(run)
        armed = {"state": _interrupt_run_cleanup(monkeypatch, run, "payload")}
        with pytest.raises(_Interrupted):
            _recover(installation)
        monkeypatch.undo()
        assert record.exists()
    assert armed["state"] == {"killed": True}
    assert "index" in _one_marked_run(scratch)
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.source.marked_parents == 2
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("where", ["orderly-retirement", "recovery"])
def test_failed_run_fsync_in_retirement_or_recovery_recovers_and_retries(
    installation, scratch, tmp_path, monkeypatch, where
):
    path = _build(tmp_path / "fsync.zip", _history_rows())
    identity = _target_identity(installation)
    if where == "orderly-retirement":
        armed = _plant_and_arm_at_verification(scratch, monkeypatch, "fsync")
        with pytest.raises(load.LoadError) as stopped:
            with package_load.loaded_candidate(path, installation, scratch):
                pass
        monkeypatch.undo()
        assert (stopped.value.code, stopped.value.phase) == ("recovery", None)
        [record] = installation.journal_directory.glob("package-target-*.json")
        assert json.loads(record.read_text())["phase"] == "reserved"
        # The outer exit retried the one-shot I/O error and removed the run; the record stays.
        assert list(scratch.iterdir()) == []
    else:
        record, run = _killed_run(installation, scratch, tmp_path, path)
        _plant(run)
        armed = {"state": _interrupt_run_cleanup(monkeypatch, run, "fsync")}
        with pytest.raises(target.TargetRefusal) as stopped:
            _recover(installation)
        monkeypatch.undo()
        assert stopped.value.code == "journal" and record.exists()
        assert _one_marked_run(scratch) == ["invocation.json"]
    assert armed["state"] == {"killed": True}
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.source.marked_parents == 2
    _assert_target_untouched(installation, identity, scratch)


_PROXY = """
import os, socket, sys, threading
path, port = sys.argv[1], int(sys.argv[2])
server = socket.socket(socket.AF_UNIX)
server.bind(path)
server.listen(64)
print("ready", flush=True)
def pump(source, sink):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            sink.sendall(data)
    except OSError:
        pass
    for end in (source, sink):
        try:
            end.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
while True:
    client, _ = server.accept()
    upstream = socket.create_connection(("127.0.0.1", port))
    for pair in ((client, upstream), (upstream, client)):
        threading.Thread(target=pump, args=pair, daemon=True).start()
"""


@contextmanager
def _unix_proxy(port):
    """A Unix-socket endpoint forwarding to the lane's server, in its own process. AF_UNIX
    paths are limited to about 104 bytes, so the socket directory is short and removed."""
    import shutil
    import tempfile

    directory = tempfile.mkdtemp(prefix="h2-", dir="/tmp")
    proxy = subprocess.Popen(
        [sys.executable, "-c", _PROXY, os.path.join(directory, f".s.PGSQL.{port}"), str(port)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proxy.stdout is not None and proxy.stdout.readline().strip() == "ready"
        yield directory
    finally:
        proxy.kill()
        proxy.wait(timeout=30)
        shutil.rmtree(directory, ignore_errors=True)


@pytest.mark.timeout(300)
def test_unix_socket_endpoint_reaches_every_candidate_session(installation, scratch, tmp_path):
    from dataclasses import replace

    path = _build(tmp_path / "socket.zip", _history_rows())
    port = installation.url.port
    with _unix_proxy(port) as directory:
        socket_url = installation.url._replace(host=None, port=None).update_query_dict(
            {"host": directory, "port": str(port)}
        )
        through_socket = replace(installation, url=socket_url)
        identity = _target_identity(through_socket)
        with package_load.loaded_candidate(path, through_socket, scratch) as loaded:
            assert dict(loaded.candidate.url.query)["host"] == directory
            assert loaded.source.marked_parents == 2
        _assert_target_untouched(through_socket, identity, scratch)


@pytest.mark.timeout(300)
def test_hostaddr_endpoint_keeps_name_address_and_tls_policy(
    installation, scratch, tmp_path, monkeypatch
):
    from dataclasses import replace

    path = _build(tmp_path / "hostaddr.zip", _history_rows())
    named = installation.url.set(host="localhost").update_query_dict(
        {"hostaddr": "127.0.0.1", "sslmode": "prefer"}
    )
    configured = replace(installation, url=named)
    identity = _target_identity(configured)
    engines = []
    original = package_load.create_async_engine

    def recording(url, **kwargs):
        engines.append(make_url(url))
        return original(url, **kwargs)

    monkeypatch.setattr(package_load, "create_async_engine", recording)
    with package_load.loaded_candidate(path, configured, scratch) as loaded:
        pinned = dict(loaded.candidate.url.query)
        assert (pinned["host"], pinned["hostaddr"], pinned["sslmode"]) == (
            "localhost",
            "127.0.0.1",
            "prefer",
        )
    # The verifier reaches the same endpoint under the same TLS policy and certificate name.
    [verifier_url] = engines
    query = dict(verifier_url.query)
    assert (query.get("host"), query.get("hostaddr"), query.get("sslmode")) == (
        "localhost",
        "127.0.0.1",
        "prefer",
    )
    _assert_target_untouched(configured, identity, scratch)


@pytest.mark.timeout(300)
def test_explicitly_empty_candidate_identity_stops_the_migration(template_pair):
    database_url, _ = template_pair
    environment = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    environment["DATABASE_URL"] = _uri(database_url).replace(
        "postgresql://", "postgresql+psycopg://", 1
    )
    environment["HEALTHOS_CANDIDATE_IDENTITY"] = ""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", HEAD],
        cwd=package_candidate.ROOT,
        env=environment,
        capture_output=True,
        timeout=120,
    )
    assert result.returncode == 3
    # A direct caller is told what to change, in a fixed line; the lifecycle discards it.
    assert result.stderr.decode().splitlines() == [
        "HEALTHOS_CANDIDATE_IDENTITY is set but empty: unset it for an ordinary migration / "
        "HEALTHOS_CANDIDATE_IDENTITY tanımlı ama boş: sıradan bir göç için tanımını kaldırın"
    ]
    with psycopg.connect(_uri(database_url)) as connection:
        assert connection.execute(
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public'"
        ).fetchone() == (0,)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("when", ["after-history-refusal", "on-handoff-exit"])
def test_a_failing_teardown_keeps_the_primary_outcome_and_no_driver_text(
    installation, scratch, tmp_path, monkeypatch, when
):
    import traceback
    from uuid import uuid4

    canary = f"private-{uuid4().hex}"
    rows = _history_rows()
    if when == "after-history-refusal":
        rows["raw_health_data_events"][0]["data_type"] = "sleep"
    path = _build(tmp_path / "teardown.zip", rows)
    identity = _target_identity(installation)

    def failing_discard(_maintenance, _candidate):
        raise psycopg.errors.InternalError(f"could not drop: {canary}")

    monkeypatch.setattr(package_candidate, "discard_candidate", failing_discard)
    with pytest.raises(load.LoadError) as outcome:
        with package_load.loaded_candidate(path, installation, scratch):
            if when == "after-history-refusal":
                pytest.fail("history refusal skipped")
    error = outcome.value
    assert error.code == "recovery"
    assert error.phase == ("history" if when == "after-history-refusal" else None)
    shown = "".join(traceback.format_exception(error))
    assert canary not in shown and error.__context__ is None and error.__cause__ is None
    # The candidate stays recorded; recovery under a fresh lock finishes the job.
    monkeypatch.undo()
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.server_wide("ends_reservations")
@pytest.mark.parametrize(
    "where", ["first-candidate-intent", "h1-entry-recheck", "h1-entry-recheck-then-cleanup-fsync"]
)
def test_holder_lost_before_the_first_candidate_intent_reports_recovery(
    installation, scratch, tmp_path, monkeypatch, where
):
    path = _build(tmp_path / "intent.zip", _history_rows())
    identity = _target_identity(installation)
    ended = []
    armed = {}
    if where == "first-candidate-intent":
        original = package_candidate._create

        def lose_then_create(reservation, name, role):
            _terminate_holder(installation, ended)
            return original(reservation, name, role)

        monkeypatch.setattr(package_candidate, "_create", lose_then_create)
    else:
        # H1 journaled its reserved record, then loses the holder in its own entry recheck,
        # before preflight yields anything to the composition.
        original_recheck = target.Reservation.recheck

        def lose_then_recheck(reservation):
            if not ended:
                _terminate_holder(installation, ended)
                if where.endswith("cleanup-fsync"):
                    # The outer run cleanup then fails its first fsync, after H1's refusal.
                    [run] = scratch.iterdir()
                    armed["state"] = _interrupt_run_cleanup(monkeypatch, run, "fsync")
            return original_recheck(reservation)

        monkeypatch.setattr(target.Reservation, "recheck", lose_then_recheck)
    with pytest.raises((target.TargetRefusal, load.LoadError)) as lost:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("handoff after the reservation was lost")
    monkeypatch.undo()
    assert ended == [[(True,)]]
    if where.endswith("cleanup-fsync"):
        assert armed["state"] == {"killed": True}
        assert _one_marked_run(scratch) == ["invocation.json"]
    # Nothing was created, yet H1 could not retire its reserved record: recovery is required.
    assert (lost.value.code, getattr(lost.value, "phase", None)) == ("recovery", "lock_lost")
    [record] = installation.journal_directory.glob("package-target-*.json")
    assert json.loads(record.read_text())["phase"] == "reserved"
    assert _leftovers(installation) == ([], [])
    with pytest.raises(target.TargetRefusal) as retried:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("retry before recovery")
    assert retried.value.code == "journal"
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
def test_a_failed_journal_fsync_after_linking_the_record_reports_recovery(
    installation, scratch, tmp_path, monkeypatch
):
    path = _build(tmp_path / "linked.zip", _history_rows())
    identity = _target_identity(installation)
    real_link, real_fsync = os.link, os.fsync
    state = {"linked": False, "failed": False}

    def link(source, destination, *args, **kwargs):
        real_link(source, destination, *args, **kwargs)
        if str(destination).startswith("package-target-"):
            state["linked"] = True

    def fsync(descriptor):
        # The journal directory's fsync right after the record was linked: an I/O error.
        if state["linked"] and not state["failed"]:
            state["failed"] = True
            raise OSError(errno.EIO, "synthetic I/O error")
        return real_fsync(descriptor)

    monkeypatch.setattr(target.os, "link", link)
    monkeypatch.setattr(target.os, "fsync", fsync)
    with pytest.raises(load.LoadError) as stopped:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("handoff after the record could not be made durable")
    monkeypatch.undo()
    assert state == {"linked": True, "failed": True}
    # The record exists and is this invocation's: the caller is told to run recovery.
    assert (stopped.value.code, stopped.value.phase) == ("recovery", "journal")
    [record] = installation.journal_directory.glob("package-target-*.json")
    assert json.loads(record.read_text())["phase"] == "reserved"
    assert _leftovers(installation) == ([], [])
    with pytest.raises(target.TargetRefusal) as retried:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("retry before recovery")
    assert retried.value.code == "journal"
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


class _CallerError(Exception):
    pass


@pytest.mark.timeout(300)
@pytest.mark.parametrize("teardown", ["fails", "succeeds"])
def test_a_caller_error_is_kept_and_noted_when_teardown_fails(
    installation, scratch, tmp_path, monkeypatch, teardown
):
    import traceback
    from uuid import uuid4

    canary = f"private-{uuid4().hex}"
    path = _build(tmp_path / "caller.zip", _history_rows())
    identity = _target_identity(installation)

    def failing_discard(_maintenance, _candidate):
        raise psycopg.errors.InternalError(f"could not drop: {canary}")

    if teardown == "fails":
        monkeypatch.setattr(package_candidate, "discard_candidate", failing_discard)
    with pytest.raises(_CallerError) as caught:
        with package_load.loaded_candidate(path, installation, scratch):
            raise _CallerError("the caller's own failure")
    monkeypatch.undo()
    error = caught.value
    # The caller's exception, unchanged; a failed cleanup only adds the fixed recovery note.
    assert str(error) == "the caller's own failure"
    notes = getattr(error, "__notes__", [])
    assert notes == ([str(load.LoadError("recovery"))] if teardown == "fails" else [])
    assert canary not in "".join(traceback.format_exception(error))
    if teardown == "fails":
        _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


def _log_sizes():
    log = _server_log()
    return len(log.stdout), len(log.stderr)


def _assert_server_log_clean(canary, sizes):
    log = _server_log()
    # stdout and stderr are separate sinks: slice each from its own offset.
    assert canary not in log.stdout[sizes[0] :] and canary not in log.stderr[sizes[1] :]


@pytest.mark.timeout(300)
def test_a_returned_private_row_reaches_no_log_sink(
    installation, scratch, tmp_path, monkeypatch, caplog, capfd
):
    import logging
    from uuid import uuid4

    from sqlalchemy import text

    from app.services.archive import raw_history_verification

    caplog.set_level(logging.DEBUG)
    logging.getLogger("sqlalchemy").setLevel(logging.DEBUG)
    canary = f"private-{uuid4().hex}"
    path = _build(tmp_path / "rows.zip", _history_rows())
    identity = _target_identity(installation)
    original = raw_history_verification.verify_guards
    returned = []

    async def reading_guards(session):
        # A successful verifier read that returns a private value as a row.
        returned.append((await session.execute(text(f"SELECT '{canary}'"))).scalar_one())
        return await original(session)

    monkeypatch.setattr(raw_history_verification, "verify_guards", reading_guards)
    sizes = _log_sizes()
    with package_load.loaded_candidate(path, installation, scratch):
        pass
    assert returned == [canary]  # the read really happened and returned the value
    captured = capfd.readouterr()
    assert canary not in caplog.text
    assert canary not in captured.out and canary not in captured.err
    _assert_server_log_clean(canary, sizes)
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
def test_inert_owner_parity_does_not_depend_on_collation(locale_installation, scratch, tmp_path):
    installation = locale_installation
    # ICU und sorts alpha before Zeta; byte order puts Zeta first.
    owners = ["alpha", "Zeta"]
    chunks = [
        project(
            "plugin_payload_chunks",
            stream_id=f"open-{owner}",
            ordinal=0,
            plugin_id=owner,
            body=body(b"chunk"),
            sha256=sha(b"chunk"),
            size_bytes=5,
        )
        for owner in owners
    ]
    declared = [
        {"plugin_id": owner, "version": None, "archive_sha256": None, "manifest_sha256": None}
        for owner in owners
    ]
    path = _build(tmp_path / "owners.zip", {"plugin_payload_chunks": chunks}, owners=declared)
    identity = _target_identity(installation)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.source.owners == 2
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    "drift",
    [
        "ALTER TABLE public.plugin_payload_chunks ENABLE TRIGGER plugin_payload_chunks_append_only",
        "DROP TRIGGER plugin_payload_chunks_no_truncate ON public.plugin_payload_chunks",
    ],
    ids=["guard-in-ordinary-mode", "guard-missing"],
)
def test_source_revision_guards_are_checked_before_any_archive_write(
    installation, scratch, tmp_path, monkeypatch, drift
):
    owner, rows = _plugin_rows()
    path = _build(tmp_path / "guards.zip", rows, owners=[owner])
    identity = _target_identity(installation)
    original = package_candidate.migrate
    copies = []

    def migrate_then_drift(reservation, made, revision):
        original(reservation, made, revision)
        with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
            connection.execute(drift)

    original_copy = load._copy_rows

    def counting_copy(*args, **kwargs):
        copies.append(args[2][0])
        return original_copy(*args, **kwargs)

    monkeypatch.setattr(package_candidate, "migrate", migrate_then_drift)
    monkeypatch.setattr(load, "_copy_rows", counting_copy)
    with pytest.raises(load.LoadError) as refused:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("candidate with a weakened guard accepted")
    assert refused.value.code == "candidate"
    assert copies == []
    _assert_target_untouched(installation, identity, scratch)


_DETACH = "ALTER SEQUENCE public.package_imports_id_seq OWNED BY NONE"
# Owned by the right column, but the column's default still draws from the detached one.
_SUBSTITUTE = (
    "CREATE SEQUENCE public.package_imports_substitute_seq OWNED BY public.package_imports.id"
)


@pytest.mark.timeout(300)
@pytest.mark.parametrize("drift", ["detached", "unused-substitute", "start-and-step"])
def test_new_sequence_ownership_is_required_not_just_its_state(
    installation, scratch, tmp_path, monkeypatch, drift
):
    # A pre-G source: the head upgrade creates package_imports and its owned id sequence.
    path = _build(tmp_path / "detached.zip", _history_rows(), head="20261208_0060_no_replace")
    identity = _target_identity(installation)
    original = package_load.migrate

    def upgrade_then_detach(reservation, made, revision):
        original(reservation, made, revision)
        with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
            if drift == "start-and-step":
                # Owned and the default's generator, never called, at its (new) start.
                connection.execute(
                    "ALTER SEQUENCE public.package_imports_id_seq "
                    "START WITH 5 RESTART WITH 5 INCREMENT BY 2"
                )
                return
            connection.execute(_DETACH)
            if drift == "unused-substitute":
                connection.execute(_SUBSTITUTE)

    monkeypatch.setattr(package_load, "migrate", upgrade_then_detach)
    with pytest.raises(load.LoadError) as refused:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail(f"{drift} sequence accepted")
    assert refused.value.code == "sequence"
    _assert_target_untouched(installation, identity, scratch)


def _next_receipt(installation, loaded):
    """What the receipt key's default issues next, inserted in a disposable copy."""
    name = f"{loaded.candidate.name}_copy"
    copy = _fresh_copy(installation, loaded, name)
    try:
        with psycopg.connect(copy, autocommit=True) as connection:
            try:
                return connection.execute(
                    "INSERT INTO package_imports (manifest_sha256, format_version, "
                    "source_app_version, source_alembic_heads, table_counts, result) "
                    "VALUES (%s, 1, '0+unknown', %s, '{}', 'passed') RETURNING id",
                    ("2" * 64, json.dumps([HEAD])),
                ).fetchone()
            except psycopg.errors.UniqueViolation:
                return "unique violation"
            except psycopg.errors.SequenceGeneratorLimitExceeded:
                return "sequence exhausted"
    finally:
        _drop(installation, name)


_G = "20261208_0061_package_imports"
_G2 = "20261211_0062_plugin_no_replace"


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("head", "drift"),
    [
        (_G, "none"),
        (_G, "detached"),
        (_G, "unused-substitute"),
        (_G, "default-elsewhere-at-head"),
        (_G, "start-at-source"),
        (_G, "negative-step-at-head"),
        (_G, "maximum-at-head"),
        (_G, "unowned-default-at-head"),
        (_G, "late-bound-default-at-head"),
        (_G, "ahead-at-head"),
        (_G, "behind-at-head"),
        (_G2, "detached"),
        (_G2, "unused-substitute"),
    ],
)
def test_loaded_receipt_key_must_draw_from_its_reseeded_sequence(
    installation, scratch, tmp_path, monkeypatch, head, drift
):
    # Receipt 1 is what an unreseeded default would issue next.
    rows = _history_rows()
    rows["package_imports"] = [_receipt(1), _receipt(900)]
    path = _build(tmp_path / "receipts.zip", rows, head=head)
    identity = _target_identity(installation)
    at_source = {
        "detached": [_DETACH],
        "unused-substitute": [_DETACH, _SUBSTITUTE],
        # Reseeding would still continue after 900; the generator is not the shipped one.
        "start-at-source": ["ALTER SEQUENCE public.package_imports_id_seq START WITH 5"],
    }
    at_head = {
        # Ownership unchanged; the key's default now draws from another sequence.
        "default-elsewhere-at-head": [
            "CREATE SEQUENCE public.package_imports_other_seq",
            "ALTER TABLE public.package_imports ALTER COLUMN id "
            "SET DEFAULT nextval('public.package_imports_other_seq')",
        ],
        # State unchanged at (900, true); the next value would be 1.
        "negative-step-at-head": ["ALTER SEQUENCE public.package_imports_id_seq INCREMENT BY -899"],
        # State unchanged; the sequence is exhausted.
        "maximum-at-head": ["ALTER SEQUENCE public.package_imports_id_seq MAXVALUE 900"],
        # Late-bound by name: PostgreSQL records no dependency on the sequence.
        "late-bound-default-at-head": [
            "CREATE SEQUENCE public.package_imports_other_seq",
            "ALTER TABLE public.package_imports ALTER COLUMN format_version "
            "SET DEFAULT nextval('public.package_imports_other_seq'::text)",
        ],
        # Already past the reseeded floor: the next value is 902, no key can collide.
        "ahead-at-head": ["SELECT setval('public.package_imports_id_seq', 901)"],
        # Back below the loaded keys: the next value, 11, could collide with a later key.
        "behind-at-head": ["SELECT setval('public.package_imports_id_seq', 10)"],
        # The key is untouched; another column of the loaded table draws from a sequence.
        "unowned-default-at-head": [
            "CREATE SEQUENCE public.package_imports_other_seq",
            "ALTER TABLE public.package_imports ALTER COLUMN format_version "
            "SET DEFAULT nextval('public.package_imports_other_seq')",
        ],
    }
    if drift in at_source:
        original = package_candidate.migrate

        def migrate_then_drift(reservation, made, revision):
            # Right after the source migration, before anything is loaded.
            original(reservation, made, revision)
            with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
                for statement in at_source[drift]:
                    connection.execute(statement)

        monkeypatch.setattr(package_candidate, "migrate", migrate_then_drift)
    elif drift in at_head:
        original = package_load.migrate

        def upgrade_then_drift(reservation, made, revision):
            original(reservation, made, revision)
            with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
                for statement in at_head[drift]:
                    connection.execute(statement)

        monkeypatch.setattr(package_load, "migrate", upgrade_then_drift)
    if drift in ("none", "ahead-at-head"):
        with package_load.loaded_candidate(path, installation, scratch) as loaded:
            assert loaded.source.sequences["package_imports.id"] == (900, True)
            following = _next_receipt(installation, loaded)
        # Never a collision: the next key is past every loaded one.
        assert following == ((901,) if drift == "none" else (902,)), following
    else:
        with pytest.raises(load.LoadError) as refused:
            with package_load.loaded_candidate(path, installation, scratch) as loaded:
                # Reached only if the drift was accepted: show what the default issues next.
                pytest.fail(
                    f"{drift} accepted; next receipt: {_next_receipt(installation, loaded)}"
                )
        assert refused.value.code == "sequence"
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(120)
@pytest.mark.parametrize("fault", ["wrong-channel", "wrong-owner"])
def test_complete_stream_with_a_foreign_final_is_refused_before_loading(
    installation, scratch, tmp_path, fault
):
    owner, rows = _plugin_rows()
    final = next(row for row in rows["plugin_payloads"] if row["id"] == "together")
    declared = [owner]
    if fault == "wrong-channel":
        final["channel"] = "another-channel"
    else:
        # Declared as an owner of its own, yet finalizing another owner's stream.
        final["plugin_id"] = "fixture.other"
        declared.append({**owner, "plugin_id": "fixture.other"})
    path = _build(tmp_path / "stream.zip", rows, owners=declared)
    identity = _target_identity(installation)
    with pytest.raises(PreflightError) as refused:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("foreign final admitted")
    assert refused.value.code == "source"
    # Refused by E/H1 before the reservation: no candidate, no record, no lock file yet.
    assert _leftovers(installation) == ([], [])
    assert _target_identity(installation) == identity
    assert _listing(installation.journal_directory) == _store_files(installation, locked=False)
    assert not list(scratch.iterdir())


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    "fault", ["delivery-dropped-on-reread", "physical-type-drift", "sequence-exhausted"]
)
def test_independent_load_negatives(installation, scratch, tmp_path, monkeypatch, fault):
    if fault == "delivery-dropped-on-reread":
        from test_package_preflight import _traces

        rows, auxiliary = _traces()
        path = _build(tmp_path / "traces.zip", rows, owners=auxiliary[next(iter(auxiliary))])
        original = load._rows
        dropped = []

        def dropping(package, name, scratch_):
            for index, item in enumerate(original(package, name, scratch_)):
                if name == "plugin_webhook_deliveries" and index == 0:
                    dropped.append(index)
                    continue
                yield item

        monkeypatch.setattr(load, "_rows", dropping)
        expected = "recount"
    elif fault == "physical-type-drift":
        path = _build(tmp_path / "drift.zip", _history_rows())
        original_migrate = package_candidate.migrate

        def migrate_then_retype(reservation, made, revision):
            original_migrate(reservation, made, revision)
            with psycopg.connect(made.url.render_as_string(hide_password=False)) as connection:
                connection.execute(
                    "ALTER TABLE public.raw_api_responses ALTER COLUMN error TYPE varchar(200)"
                )

        monkeypatch.setattr(package_candidate, "migrate", migrate_then_retype)
        expected = "candidate"
    else:
        rows = _history_rows()
        rows["raw_api_responses"][0]["id"] = 2**63 - 1
        for record in rows["raw_health_data"]:
            record["response_id"] = 2**63 - 1
        path = _build(tmp_path / "exhausted.zip", rows)
        expected = "sequence"
    identity = _target_identity(installation)
    with pytest.raises(load.LoadError) as refused:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail(f"{fault} accepted")
    assert refused.value.code == expected
    if fault == "delivery-dropped-on-reread":
        assert dropped == [0]
    _assert_target_untouched(installation, identity, scratch)


@pytest.mark.timeout(300)
@pytest.mark.server_wide("ends_reservations")
@pytest.mark.parametrize("phase", ["inside-a-wide-value", "during-the-migration-child"])
def test_holder_loss_mid_frame_and_mid_migration(
    installation, scratch, tmp_path, monkeypatch, phase
):
    rows = _history_rows()
    ended = []
    if phase == "inside-a-wide-value":
        data = bytes(range(256)) * 8192  # 2 MiB: the frame writer checks the holder every 1 MiB
        rows["raw_api_responses"] = [response(5, data)]
        original_flush = load._Frames.flush
        state = {"done": False}

        def flush_then_lose(frames):
            if not state["done"] and frames.bytes > load.FRAME_BYTES:
                state["done"] = True
                _terminate_holder(installation, ended)
            return original_flush(frames)

        monkeypatch.setattr(load._Frames, "flush", flush_then_lose)
    else:
        original_popen = package_candidate.subprocess.Popen

        def popen_then_lose(*args, **kwargs):
            child = original_popen(*args, **kwargs)
            _terminate_holder(installation, ended)
            return child

        monkeypatch.setattr(package_candidate.subprocess, "Popen", popen_then_lose)
    path = _build(tmp_path / "holder.zip", rows)
    identity = _target_identity(installation)
    with pytest.raises((target.TargetRefusal, load.LoadError)) as lost:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("load continued without its holder")
    assert ended == [[(True,)]]
    assert (lost.value.code, getattr(lost.value, "phase", None)) == ("recovery", "lock_lost")
    monkeypatch.undo()
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)


_STALL_INSIDE_COPY = """original = load._Frames.flush
def stall(frames):
    result = original(frames)
    if frames.bytes > 0:
        print("stalled", flush=True)
        time.sleep(600)
    return result
load._Frames.flush = stall
"""
_STALL_INSIDE_REPLAY = """original = load._proof
def stall(*args, **kwargs):
    print("stalled", flush=True)
    time.sleep(600)
load._proof = stall
"""


@pytest.mark.timeout(300)
@pytest.mark.parametrize("where", ["inside-copy", "inside-replay-transaction"])
def test_kill_inside_copy_or_replay_then_recover_and_retry(installation, scratch, tmp_path, where):
    path = _build(tmp_path / "killed.zip", _history_rows())
    identity = _target_identity(installation)
    stall = _STALL_INSIDE_COPY if where == "inside-copy" else _STALL_INSIDE_REPLAY
    script = tmp_path / "killed.py"
    script.write_text(_killed_script().replace(_STALL_COPY, stall))
    assert stall in script.read_text()
    child = subprocess.Popen(
        [sys.executable, str(script), str(path), str(scratch), str(installation.journal_directory)],
        cwd=package_candidate.ROOT,
        env={
            **os.environ,
            "PYTHONPATH": str(package_candidate.ROOT),
            "H2_INSTALLATION": _installation_json(installation),
        },
        stdout=subprocess.PIPE,
        stderr=(tmp_path / "killed.log").open("w"),
        text=True,
    )
    try:
        assert child.stdout is not None and child.stdout.readline().strip() == "stalled"
        [(database,)], _ = _leftovers(installation)
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=30)
    finally:
        if child.poll() is None:
            child.kill()
    if where == "inside-replay-transaction":
        # The open replay transaction died with the process: the shipped producer is back.
        time.sleep(1)
        with psycopg.connect(_server(installation, database), autocommit=True) as connection:
            assert load._fingerprint(connection)[1] == load.expected_producer_definition()
            assert connection.execute("SELECT count(*) FROM raw_health_data_events").fetchone() == (
                0,
            )
    _recover(installation)
    _assert_target_untouched(installation, identity, scratch)
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        assert loaded.source.archived_events == 5
    _assert_target_untouched(installation, identity, scratch)


@pytest.fixture
def icu_rules_installation(database_url, tmp_path_factory, request):
    """A target whose ICU collation carries custom rules, which this import has not proved."""
    names = [f"healthos_rules_{index}_{os.getpid()}" for index in range(2)]
    created = []
    with psycopg.connect(_uri(database_url, "postgres"), autocommit=True) as maintenance:
        try:
            for name in names:
                maintenance.execute(
                    sql.SQL(
                        "CREATE DATABASE {} TEMPLATE template0 ENCODING 'UTF8' "
                        "LOCALE_PROVIDER icu ICU_LOCALE 'und' ICU_RULES '&a < b' "
                        "LC_COLLATE 'C' LC_CTYPE 'C'"
                    ).format(sql.Identifier(name))
                )
                created.append(name)
            journal = tmp_path_factory.mktemp("journal")
            journal.chmod(0o700)
            target_url, reference_url = (_uri(database_url, name) for name in names)
            configured = _configured(target_url, {None: _reference(reference_url, None)}, journal)
            with _recovered_after_failure(request, _quiet(configured)) as recovered:
                yield recovered
        finally:
            for name in created:
                maintenance.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
                )


@pytest.mark.timeout(300)
def test_icu_rules_are_refused_before_creation(icu_rules_installation, scratch, tmp_path):
    installation = icu_rules_installation
    path = _build(tmp_path / "rules.zip", _history_rows())
    identity = _target_identity(installation)
    with psycopg.connect(_server(installation), autocommit=True) as maintenance:
        assert maintenance.execute(
            "SELECT daticurules FROM pg_database WHERE datname = %s", (installation.url.database,)
        ).fetchone() == ("&a < b",)
    with pytest.raises(target.TargetRefusal) as refused:
        with package_load.loaded_candidate(path, installation, scratch):
            pytest.fail("candidate made with unproved ICU rules")
    assert refused.value.code == "target_schema"
    assert _target_identity(installation) == identity
    assert _leftovers(installation) == ([], [])
    assert _listing(installation.journal_directory) == _store_files(installation)


@pytest.mark.timeout(300)
def test_candidate_owner_and_rebuild_sessions_are_read_committed(installation, scratch, tmp_path):
    """Writers into the candidate fire the daily invalidation triggers, which refuse any
    isolation but READ COMMITTED (25000): the owner and rebuild sessions must not follow a
    server or database default of REPEATABLE READ."""
    from app.cli import package_rebuild

    path = _build(tmp_path / "isolation.zip", _history_rows())
    with package_load.loaded_candidate(path, installation, scratch) as loaded:
        name = loaded.candidate.name
        with psycopg.connect(_server(installation), autocommit=True) as maintenance:
            maintenance.execute(
                sql.SQL(
                    "ALTER DATABASE {} SET default_transaction_isolation = 'repeatable read'"
                ).format(sql.Identifier(name))
            )
        try:
            with package_candidate.owner_connection(loaded.candidate) as owner:
                assert owner.execute("SHOW transaction_isolation").fetchone() == ("read committed",)
            options = package_rebuild.rebuild_session_options(loaded.candidate.role)
            with psycopg.connect(_server(installation, name), options=options) as rebuild:
                assert rebuild.execute("SHOW transaction_isolation").fetchone() == (
                    "read committed",
                )
        finally:
            with psycopg.connect(_server(installation), autocommit=True) as maintenance:
                maintenance.execute(
                    sql.SQL("ALTER DATABASE {} RESET default_transaction_isolation").format(
                        sql.Identifier(name)
                    )
                )
