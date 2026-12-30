"""One-shot package target admission on disposable PostgreSQL databases."""

import json
import os
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic import command
from psycopg import sql
from sqlalchemy.engine import make_url
from support.migration_chain import HEAD

from app.core.config import get_settings
from scripts import package_fingerprint as fingerprint
from scripts import package_target as target

# Holds package reservations, which two tests in test_pg_package_load.py end server-wide.
pytestmark = [pytest.mark.integration, pytest.mark.server_wide("reserves")]
PIN = "1" * 64
MUTATIONS = [
    (
        "INSERT INTO public.raw_api_responses "
        "(fetched_at, source, method, path, attempt, status_code, headers, body, "
        "body_size, body_sha256, complete) "
        "VALUES (now(), 'synthetic', 'GET', '/fixture', 0, 200, '{}', ''::bytea, 0, %s, true)",
        (PIN,),
    ),
    (
        "INSERT INTO public.plugin_metric_results "
        "(plugin_id, local_id, owner_key, owner_kind, result_version, format_version, "
        "plugin_version, release_kind, release_digest, method_version, unit, window_start_us, "
        "window_stop_us, timezone, window_key, provenance, cutoff_basis, cutoff_us, produced_us, "
        "inputs, evidence, coverage, input_digest, result_digest, value, entry_bytes) "
        "VALUES ('synthetic', 'fixture', %s, 'owner', 1, 1, '1.0.0', 'bundle', %s, 'v1', "
        "'unit', 1, 2, 'UTC', %s, 'declared', 'invocation_start', 2, 2, '{}', '{}', '{}', "
        "%s, %s, 1, 16)",
        (PIN, PIN, PIN, PIN, PIN),
    ),
    (
        "INSERT INTO public.appearance_settings (id, selection, created_at, updated_at) "
        "VALUES (1, '{}', now(), now())",
        (),
    ),
    (
        "INSERT INTO public.apple_imports "
        "(channel, origin, status, started_at, bytes_read, records_read, "
        "records_new, rows_written, summary, updated_at) "
        "VALUES ('synthetic', 'cli', 'complete', now(), 0, 0, 0, 0, '{}', now())",
        (),
    ),
    ("INSERT INTO public.user_profile (id, created_at, updated_at) VALUES (1, now(), now())", ()),
    (
        "INSERT INTO public.oauth_tokens "
        "(subject, encrypted_refresh_token, created_at, updated_at) "
        "VALUES ('synthetic', %s, now(), now())",
        ("synthetic-private-canary",),
    ),
    (
        "INSERT INTO public.installed_plugins "
        "(id, registry_identity, state, enabled, generation, created_at, updated_at) "
        "VALUES ('synthetic', 'synthetic', 'disabled', false, 0, now(), now())",
        (),
    ),
    (
        "INSERT INTO public.package_imports (manifest_sha256, format_version, source_app_version, "
        "source_alembic_heads, table_counts, result) "
        "VALUES (%s, 1, '0+unknown', %s, '{}', 'passed')",
        (PIN, '["' + HEAD + '"]'),
    ),
    (
        "INSERT INTO public.steps (id, provider, google_data_point_id, start_time, end_time, "
        "count, is_quarantined, created_at, updated_at) "
        "VALUES (gen_random_uuid(), 'DEMO', 'synthetic', now(), now(), 0, false, now(), now())",
        (),
    ),
    ("DELETE FROM public.reliability_state", ()),
    ("UPDATE public.reliability_state SET last_recovery_error = 'synthetic-private-canary'", ()),
    (
        "ALTER TABLE public.reliability_state "
        "ALTER COLUMN created_at SET DEFAULT clock_timestamp()",
        (),
    ),
    ("ALTER TABLE public.package_imports DISABLE TRIGGER package_imports_append_only", ()),
    ("SELECT setval('public.package_imports_id_seq', 9223372036854775807, true)", ()),
    ("CREATE SCHEMA unexpected; CREATE VIEW unexpected.extra AS SELECT 1", ()),
    # Shipped migrations create one enum and one extended statistics object, and PG17's
    # template0 has two non-view rules on pg_settings: compare these, do not refuse them.
    ("ALTER TYPE public.jobstatus ADD VALUE 'synthetic'", ()),
    ("CREATE STATISTICS public.unexpected ON created_at, updated_at FROM public.weight", ()),
    ("CREATE RULE unexpected AS ON INSERT TO public.weight DO INSTEAD NOTHING", ()),
]


def _uri(raw, database=None):
    url = make_url(raw).set(drivername="postgresql")
    if database:
        url = url.set(database=database)
    return url.render_as_string(hide_password=False)


@pytest.fixture
def template_pair(database_url):
    names = [f"healthos_package_{uuid4().hex[:12]}" for _ in range(2)]
    with psycopg.connect(_uri(database_url, "postgres"), autocommit=True) as maintenance:
        created = []
        try:
            for name in names:
                maintenance.execute(
                    sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name))
                )
                created.append(name)
            yield tuple(_uri(database_url, name) for name in names)
        finally:
            for name in created:
                maintenance.execute(
                    sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
                )


def _upgrade(config, monkeypatch, url, head):
    monkeypatch.setenv(
        "DATABASE_URL",
        make_url(url).set(drivername="postgresql+psycopg").render_as_string(hide_password=False),
    )
    get_settings.cache_clear()
    command.upgrade(config, head)


def _identity(url):
    with psycopg.connect(_uri(url)) as connection:
        row = connection.execute(
            "SELECT system_identifier, oid, pg_get_userbyid(datdba), datacl::text, datallowconn "
            "FROM pg_control_system(), pg_database WHERE datname=current_database()"
        ).fetchone()
    assert row is not None
    return row


@pytest.fixture
def journal(tmp_path_factory):
    """The installation's host-persistent recovery journal, separate from any scratch."""
    directory = tmp_path_factory.mktemp("journal")
    directory.chmod(0o700)
    return directory


def _records(journal):
    """Unresolved reservation records; the store marker and per-target lock files persist."""
    return sorted(journal.glob("package-target-*.json"))


def _listing(journal):
    return sorted(path.name for path in journal.iterdir())


def _store_files(configured, *, locked=True):
    """Exactly what an orderly run leaves: the store marker and, once used, the target lock."""
    key = f"{configured.cluster_identifier}/{configured.url.database}".encode()
    lock = f"package-target-{sha256(key).hexdigest()}.lock"
    return ["journal-store.json", lock] if locked else ["journal-store.json"]


def _configured(database_url, references, journal):
    """One installation per journal store: reuse its recorded project and store identity."""
    cluster, oid, owner, _, _ = _identity(database_url)
    marker = journal / "journal-store.json"
    recorded = json.loads(marker.read_text()) if marker.exists() else None
    project = UUID(recorded["project"]) if recorded else uuid4()
    store = UUID(recorded["store"]) if recorded else uuid4()
    configured = target.OfflineInstallation(
        make_url(database_url),
        project,
        cluster,
        oid,
        owner,
        references,
        journal,
        store,
        fence_check=lambda: True,  # External writer-login proof runs in the fenced Compose gate.
    )
    target.provision_journal_store(configured)
    return configured


@contextmanager
def _reserve(configured, scratch):
    with target.private_run(scratch) as run, target.reserve_target(configured, run, PIN) as held:
        yield held


def _reference(url, head):
    with target.inspection_connection(make_url(url)) as connection:
        assert connection.execute("SHOW jit").fetchone() == ("off",)
        assert connection.execute("SHOW TimeZone").fetchone() == ("America/Los_Angeles",)
        assert connection.execute("SHOW transaction_isolation").fetchone() == ("read committed",)
        assert connection.execute("SHOW statement_timeout").fetchone() == ("5s",)
        assert connection.execute("SHOW lock_timeout").fetchone() == ("2s",)
        return target.capture_virgin_schema(connection, head)


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("statement", "parameters"),
    MUTATIONS,
    ids=(
        "raw-response",
        "plugin-result",
        "operational-settings",
        "apple-only",
        "owner-profile",
        "credential-only",
        "plugin-owner",
        "historical-receipt",
        "demo-only",
        "missing-seed",
        "changed-seed",
        "changed-default",
        "disabled-guard",
        "exhausted-sequence",
        "unexpected-schema",
        "enum-value",
        "statistics",
        "rule",
    ),
)
def test_every_nonempty_class_refuses(
    template_pair, alembic_config, tmp_path, statement, parameters, monkeypatch, journal
):
    database_url, other_database_url = template_pair
    blank = _reference(other_database_url, None)
    clean = _configured(database_url, {None: blank}, journal)
    with _reserve(clean, tmp_path) as held:
        held.recheck()
    _upgrade(alembic_config, monkeypatch, other_database_url, HEAD)
    reference = _reference(other_database_url, HEAD)
    _upgrade(alembic_config, monkeypatch, database_url, HEAD)
    configured = replace(clean, virgin_schemas={None: blank, HEAD: reference})
    with _reserve(configured, tmp_path) as held:
        held.recheck()
    with psycopg.connect(_uri(database_url)) as connection:
        connection.execute(statement, parameters if parameters else None)
    identity = _identity(database_url)
    queries = []
    execute: Any = psycopg.Connection.execute

    def trace(connection, query, *args, **kwargs):
        rendered = query if isinstance(query, str) else query.as_string(connection)
        queries.append(rendered.casefold().strip())
        return execute(connection, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", trace)
    # The raw pass sends its statements through libpq, not Connection.execute: trace both.
    sent = []
    prepare = fingerprint._prepare
    monkeypatch.setattr(fingerprint, "_prepare", lambda c, t: (sent.append(t), prepare(c, t))[1])
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
        pytest.fail("used installation accepted")
    assert failure.value.code in {"nonempty", "target_schema"}
    assert "synthetic-private-canary" not in str(failure.value)
    assert sent and all(b"encrypted_refresh_token" not in text for text in sent)
    assert _identity(database_url) == identity
    assert not list(tmp_path.iterdir()) and _listing(journal) == _store_files(configured)
    assert queries and all(query.startswith("select ") for query in queries)
    assert all("encrypted_refresh_token" not in query for query in queries)


def _contender(connection, namespace, lock_key):
    source = (
        "import os, sys, psycopg;"
        "with_args = tuple(map(int, sys.argv[1:]));"
        "with_db = psycopg.connect(os.environ['H1_TEST_DB']);"
        "print(with_db.execute('SELECT pg_try_advisory_lock(%s, %s)', with_args).fetchone()[0]);"
        "with_db.close()"
    )
    return subprocess.check_output(
        [sys.executable, "-c", source, str(namespace), str(lock_key)],
        env={**os.environ, "H1_TEST_DB": connection},
        text=True,
        timeout=10,
    ).strip()


@pytest.mark.timeout(300)
def test_second_importer_cannot_acquire_target(template_pair, tmp_path, journal, tmp_path_factory):
    database_url, other_database_url = template_pair
    reference = _reference(other_database_url, None)
    installation = _configured(database_url, {None: reference}, journal)
    other_journal = tmp_path_factory.mktemp("other-journal")
    other_journal.chmod(0o700)
    other = _configured(other_database_url, {None: reference}, other_journal)
    identity = _identity(database_url)
    maintenance = _uri(database_url, "postgres")
    with psycopg.connect(_uri(database_url)) as outsider:
        assert outsider.execute("SELECT 1").fetchone() == (1,)
        with pytest.raises(target.TargetRefusal) as failure, _reserve(installation, tmp_path):
            pytest.fail("idle client accepted")
        assert failure.value.code == "target_busy"
    with _reserve(installation, tmp_path) as held:
        held.recheck()
        # The maintenance session proved a superuser first, then applied the private settings.
        holder = held._connection
        for setting, value in (("log_parameter_max_length", "0"), ("event_triggers", "off")):
            assert holder.execute(
                sql.SQL("SHOW {}").format(sql.Identifier(setting))
            ).fetchone() == (value,)
        assert _contender(maintenance, target.LOCK_NAMESPACE, held.lock_key) == "False"
        with pytest.raises(target.TargetRefusal) as failure, _reserve(installation, tmp_path):
            pytest.fail("second importer accepted")
        assert failure.value.code == "target_busy"
        with _reserve(other, tmp_path):
            pass
        with psycopg.connect(maintenance, autocommit=True) as backend:
            assert backend.execute("SELECT pg_terminate_backend(%s, 5000)", (held.pid,)).fetchone()
        with pytest.raises(target.TargetRefusal) as lost:
            held.recheck()
        assert lost.value.code == "lock_lost"
        assert _contender(maintenance, target.LOCK_NAMESPACE, held.lock_key) == "True"
    # Ownership was lost, so the journal stays until a reconciliation under the same lock.
    with pytest.raises(target.TargetRefusal) as unresolved, _reserve(installation, tmp_path):
        pytest.fail("unresolved invocation ignored")
    assert unresolved.value.code == "journal"
    target.reconcile_reservation(installation)
    with _reserve(installation, tmp_path):
        pass
    assert _listing(journal) == _store_files(installation)
    assert _identity(database_url) == identity


@pytest.mark.timeout(300)
def test_independent_virgin_catalogues_cover_all_shipped_revisions(
    template_pair, tmp_path, alembic_config, monkeypatch, journal
):
    """Build the reference and the target independently from the shipped migrations."""
    from scripts.verify_package import HEADS

    database_url, reference_url = template_pair
    references: dict[str | None, target.VirginSchema] = {None: _reference(reference_url, None)}
    configured = _configured(database_url, references, journal)
    for head in HEADS:
        _upgrade(alembic_config, monkeypatch, reference_url, head)
        references[head] = _reference(reference_url, head)
        _pin_revision_tables_and_generators(reference_url, head)
        _upgrade(alembic_config, monkeypatch, database_url, head)
        with _reserve(configured, tmp_path) as held:
            assert held.recheck() == references[head]

    # The independent fixture still describes a clean install after a failed target probe.
    with psycopg.connect(_uri(database_url)) as inspector:
        inspector.execute("LOCK TABLE public.alembic_version IN ACCESS EXCLUSIVE MODE")
        with target.inspection_connection(make_url(database_url)) as reader:
            with pytest.raises(psycopg.errors.LockNotAvailable):
                reader.execute("SELECT version_num FROM public.alembic_version")
    assert HEAD == HEADS[-1]
    assert _reference(reference_url, HEAD) == references[HEAD]


def _pin_revision_tables_and_generators(url, head):
    """H2's frozen per-revision table set is exactly the exportable tables the migrations create
    at that revision, and the generated keys H2 derives from the models are exactly the live
    generators they create (plan_state and user_profile serials included)."""
    from app.services.archive.package import load
    from app.services.archive.package.receipts import EXPORTABLE, RECEIPT_TABLES

    with psycopg.connect(_uri(url), autocommit=True) as connection:
        present = {
            name
            for (name,) in connection.execute(
                "SELECT c.relname::text FROM pg_class c JOIN pg_namespace n "
                "ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p')"
            )
        }
        assert present & EXPORTABLE == RECEIPT_TABLES[head], head
        generators = load.key_generators(connection, RECEIPT_TABLES[head])
    assert {"plan_state.id", "user_profile.id"} <= set(generators)
    assert "garmin_time_evidence.raw_record_id" not in generators


@pytest.mark.timeout(120)
@pytest.mark.parametrize("other", ["none", "client"])
def test_a_slowly_exiting_inspector_is_awaited_but_other_clients_still_block(
    template_pair, tmp_path, journal, monkeypatch, other
):
    import threading

    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    original = target.inspection_connection
    lingering = []

    def slow_exit(url):
        # The inspector's backend outlives the closed connection by a second, as a backend
        # whose exit the server has not finished yet would.
        manager = original(url)
        connection = manager.__enter__()
        lingering.append(connection.info.backend_pid)

        @contextmanager
        def held():
            try:
                yield connection
            finally:
                threading.Timer(1.0, manager.__exit__, (None, None, None)).start()

        return held()

    # Where a refusal comes from: the target-name lock (contention) or the session screen.
    refusals = []
    for name in ("_acquire", "_busy"):
        function = getattr(target, name)

        def recording(*args, _function=function, _name=name, **kwargs):
            try:
                return _function(*args, **kwargs)
            except target.TargetRefusal as refusal:
                refusals.append((_name, refusal.code))
                raise

        monkeypatch.setattr(target, name, recording)
    monkeypatch.setattr(target, "inspection_connection", slow_exit)
    if other == "none":
        with _reserve(configured, tmp_path) as held:
            held.recheck()  # again, right after the first recheck's inspector closed
        assert refusals == [] and len(lingering) == 2
    else:
        with psycopg.connect(_uri(database_url)):
            with pytest.raises(target.TargetRefusal) as busy, _reserve(configured, tmp_path):
                pytest.fail("another client on the target was ignored")
        assert busy.value.code == "target_busy"
        assert refusals == [("_busy", "target_busy")]


def _execute(url, *statements):
    with psycopg.connect(_uri(url), autocommit=True) as connection:
        for statement in statements:
            connection.execute(statement)


def _database(url):
    return make_url(url).database


@pytest.mark.timeout(300)
def test_login_callback_never_runs_during_inspection(template_pair, tmp_path, journal):
    """A PG17 login event trigger must not run before or during inspection."""
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    _execute(
        database_url,
        "CREATE FUNCTION public.on_login() RETURNS event_trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'synthetic login callback ran'; END $$",
        "CREATE EVENT TRIGGER synthetic_login ON login EXECUTE FUNCTION public.on_login()",
    )
    # The privileged inspector suppresses login callbacks at startup: it can connect at all.
    with target.inspection_connection(make_url(database_url)) as inspector:
        assert inspector.execute("SHOW event_triggers").fetchone() == ("off",)
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
        pytest.fail("login callback accepted")
    assert failure.value.code == "target_schema"
    # The maintenance screen refuses before any journal work.
    assert not list(tmp_path.iterdir())
    assert _listing(journal) == _store_files(configured, locked=False)


@pytest.mark.timeout(300)
def test_type_handlers_are_screened_before_any_deparser(
    template_pair, tmp_path, journal, monkeypatch
):
    """A user type handler refuses on raw catalog identities, before any expression deparser."""
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    _execute(
        database_url,
        "CREATE TYPE public.canary",
        "CREATE FUNCTION public.canary_in(cstring) RETURNS public.canary "
        "LANGUAGE internal IMMUTABLE STRICT AS 'int4in'",
        "CREATE FUNCTION public.canary_out(public.canary) RETURNS cstring "
        "LANGUAGE internal IMMUTABLE STRICT AS 'int4out'",
        # ELEMENT gives a nonzero typelem without making this a generated array type.
        "CREATE TYPE public.canary (INPUT = public.canary_in, OUTPUT = public.canary_out, "
        "LIKE = int4, ELEMENT = int4, SUBSCRIPT = raw_array_subscript_handler)",
        "CREATE VIEW public.canary_view AS SELECT '7'::public.canary AS value",
    )
    queries = []
    execute: Any = psycopg.Connection.execute

    def trace(connection, query, *args, **kwargs):
        rendered = query if isinstance(query, str) else query.as_string(connection)
        queries.append(rendered.casefold())
        return execute(connection, query, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "execute", trace)
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
        pytest.fail("user type handler accepted")
    assert failure.value.code == "target_schema"
    deparsers = (
        *(f"pg_get_{name}" for name in ("viewdef", "expr", "indexdef", "constraintdef")),
        *(f"pg_get_{name}" for name in ("triggerdef", "functiondef", "statisticsobjdef")),
        *("pg_get_ruledef", "format_type", "pg_describe_object", "row_to_json"),
    )
    assert queries and not [q for q in queries if any(name in q for name in deparsers)]


SESSION_SETTINGS = [
    "ALTER DATABASE {database} SET search_path = public",
    "ALTER DATABASE {database} SET session_replication_role = replica",
    "ALTER ROLE CURRENT_USER IN DATABASE {database} SET work_mem = '8MB'",
]


@pytest.mark.timeout(300)
@pytest.mark.parametrize("statement", SESSION_SETTINGS, ids=["database", "replica", "role"])
@pytest.mark.parametrize("during_hold", [False, True], ids=["before", "during-hold"])
def test_target_session_settings_refuse(template_pair, tmp_path, journal, statement, during_hold):
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    change = statement.format(database=_database(database_url))
    maintenance = _uri(database_url, "postgres")
    with pytest.raises(target.TargetRefusal) as failure:
        if not during_hold:
            _execute(maintenance, change)
        with _reserve(configured, tmp_path) as held:
            if during_hold:
                held.recheck()
                _execute(maintenance, change)
            held.recheck()
    assert failure.value.code == "target_schema"
    # Refused by the maintenance screen before any journal work, or retired after the hold.
    assert not list(tmp_path.iterdir())
    assert _listing(journal) == _store_files(configured, locked=during_hold)


_HOLDER = """
import json, sys, time
from pathlib import Path
from uuid import UUID
from sqlalchemy.engine import make_url
from scripts import package_target as target

spec = json.loads(Path(sys.argv[1]).read_text())
import pickle
references = pickle.loads(Path(spec["references"]).read_bytes())
config = target.OfflineInstallation(
    make_url(spec["url"]), UUID(spec["project"]), spec["cluster"], spec["oid"], spec["owner"],
    references, Path(spec["journal"]), UUID(spec["store"]), fence_check=lambda: True,
)
with target.private_run(Path(spec["scratch"])) as run:
    with target.reserve_target(config, run, "1" * 64) as held:
        held.recheck()
        Path(spec["ready"]).write_text("held")
        time.sleep(120)
"""


def _killed_holder(configured, tmp_path, scratch, journal=None):
    """Reserve in a separate process for the same installation, then SIGKILL it while held."""
    import pickle
    import signal

    references = tmp_path / "references.pickle"
    references.write_bytes(pickle.dumps(dict(configured.virgin_schemas)))
    ready = tmp_path / f"ready-{uuid4().hex}"
    spec = tmp_path / f"spec-{uuid4().hex}.json"
    spec.write_text(
        json.dumps(
            {
                "url": configured.url.render_as_string(hide_password=False),
                "project": configured.project.hex,
                "store": configured.journal_store.hex,
                "cluster": configured.cluster_identifier,
                "oid": configured.database_oid,
                "owner": configured.owner,
                "journal": str(journal or configured.journal_directory),
                "scratch": str(scratch),
                "ready": str(ready),
                "references": str(references),
            }
        )
    )
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(spec)], env={**os.environ, "PYTHONPATH": os.getcwd()}
    )
    try:
        for _ in range(600):
            if ready.exists() or holder.poll() is not None:
                break
            time.sleep(0.05)
        assert ready.exists(), holder.returncode
        holder.send_signal(signal.SIGKILL)
        holder.wait(30)
    finally:
        if holder.poll() is None:
            holder.kill()


def _scratch(tmp_path, name):
    directory = tmp_path / name
    directory.mkdir(mode=0o700)
    return directory


@pytest.mark.timeout(300)
def test_scratch_change_cannot_bypass_recovery(template_pair, tmp_path, journal):
    """A killed holder leaves the target-bound journal; other scratch still sees it."""
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    first, second = _scratch(tmp_path, "first"), _scratch(tmp_path, "second")
    _killed_holder(configured, tmp_path, first)
    assert len(_records(journal)) == 1
    for scratch in (second, first):
        with pytest.raises(target.TargetRefusal) as unresolved, _reserve(configured, scratch):
            pytest.fail("unresolved invocation ignored")
        assert unresolved.value.code == "journal"
    target.reconcile_reservation(configured)
    assert _listing(journal) == _store_files(configured)
    with _reserve(configured, second) as held:
        held.recheck()
    assert _listing(journal) == _store_files(configured)


@pytest.mark.timeout(300)
def test_a_different_journal_mount_is_refused(template_pair, tmp_path, journal, tmp_path_factory):
    """An importer whose journal directory is not this installation's store cannot reserve."""
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    _killed_holder(configured, tmp_path, _scratch(tmp_path, "first"))
    assert len(_records(journal)) == 1
    wrong = tmp_path_factory.mktemp("wrong-mount")
    wrong.chmod(0o700)
    misplaced = replace(configured, journal_directory=wrong)
    for attempt in (
        lambda: _reserve(misplaced, _scratch(tmp_path, "second")).__enter__(),
        lambda: target.reconcile_reservation(misplaced),
    ):
        with pytest.raises(target.TargetRefusal) as failure:
            attempt()
        assert failure.value.code == "journal"
    assert not list(wrong.iterdir())
    # A copy of the marker for another store, project or target is also refused.
    (wrong / "journal-store.json").write_text((journal / "journal-store.json").read_text())
    (wrong / "journal-store.json").chmod(0o600)
    with pytest.raises(target.TargetRefusal) as failure:
        target.reconcile_reservation(replace(misplaced, journal_store=uuid4()))
    assert failure.value.code == "journal"
    # A replacement process with the correct mount sees the record and can reconcile it.
    with (
        pytest.raises(target.TargetRefusal) as unresolved,
        _reserve(configured, _scratch(tmp_path, "third")),
    ):
        pytest.fail("unresolved invocation ignored")
    assert unresolved.value.code == "journal"
    target.reconcile_reservation(configured)
    with _reserve(configured, _scratch(tmp_path, "fourth")) as held:
        held.recheck()


def _plant_record(journal, configured, edit):
    key = f"{configured.cluster_identifier}/{configured.url.database}".encode()
    name = f"package-target-{sha256(key).hexdigest()}.json"
    invocation = uuid4().hex
    cluster, oid, owner, acl, allow = _identity(
        configured.url.render_as_string(hide_password=False)
    )
    document = {
        "phase": "reserved",
        "project": configured.project.hex,
        "invocation": invocation,
        "directory": f"healthos-import-{invocation}",
        "target": {
            "cluster_identifier": cluster,
            "name": configured.url.database,
            "oid": oid,
            "owner": owner,
            "allow_connections": allow,
            "connection_limit": -1,
            "acl": acl,
        },
        "private_namespace": f"healthos_package_{invocation}",
        "manifest_sha256": PIN,
        "scratch": str(_scratch_root(journal)),
        "scratch_identity": [
            _scratch_root(journal).stat().st_dev,
            _scratch_root(journal).stat().st_ino,
        ],
    }
    edit(document)
    path = journal / name
    path.write_text(document if isinstance(document, str) else json.dumps(document))
    path.chmod(0o600)
    return path


def _scratch_root(journal):
    """The dead run's recorded scratch root: private, and without the run directory itself."""
    root = journal.parent / "recorded-scratch"
    root.mkdir(mode=0o700, exist_ok=True)
    return root.resolve()


RECORD_EDITS = {
    "complete": lambda d: None,
    "missing-scratch": lambda d: d.pop("scratch"),
    "relative-scratch": lambda d: d.update(scratch="recorded-scratch"),
    "missing-scratch-identity": lambda d: d.pop("scratch_identity"),
    "float-scratch-identity": lambda d: d.update(scratch_identity=[1.5, 2]),
    "missing-pin": lambda d: d.pop("manifest_sha256"),
    "extra-key": lambda d: d.update(candidate="healthos_package_x"),
    "other-project": lambda d: d.update(project=uuid4().hex),
    "unknown-phase": lambda d: d.update(phase="candidate"),
    "bad-invocation": lambda d: d.update(invocation="../x"),
    "derived-name": lambda d: d.update(directory="healthos-import-other"),
    "target-missing-field": lambda d: d["target"].pop("acl"),
    "target-other-oid": lambda d: d["target"].update(oid=d["target"]["oid"] + 1),
    "boolean-oid": lambda d: d["target"].update(oid=True),
}


@pytest.mark.timeout(300)
@pytest.mark.parametrize("edit", RECORD_EDITS.values(), ids=RECORD_EDITS.keys())
def test_reconciliation_retires_only_complete_records(template_pair, tmp_path, journal, edit):
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    record = _plant_record(journal, configured, edit)
    if edit is RECORD_EDITS["complete"]:
        target.reconcile_reservation(configured)
        assert not record.exists()
        return
    before = record.read_bytes()
    with pytest.raises(target.TargetRefusal) as failure:
        target.reconcile_reservation(configured)
    assert failure.value.code == "journal"
    assert record.read_bytes() == before


@pytest.mark.timeout(300)
def test_retirement_cannot_unlink_a_successor_record(template_pair, tmp_path, journal, monkeypatch):
    """A holder that loses its backend while retiring must not remove the next holder's record."""
    import threading

    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    maintenance = _uri(database_url, "postgres")
    paused, resume, successor = threading.Event(), threading.Event(), threading.Event()
    first_thread: list[threading.Thread] = []
    read_json = target._read_json

    def pausing_read(root_fd, filename):
        document = read_json(root_fd, filename)
        if threading.current_thread() in first_thread and filename.startswith("package-target-"):
            paused.set()
            resume.wait(60)
        return document

    monkeypatch.setattr(target, "_read_json", pausing_read)
    outcome = {}

    def first():
        with _reserve(configured, _scratch(tmp_path, "first")) as held:
            outcome["pid"] = held.pid
            held.recheck()

    def second():
        target.reconcile_reservation(configured)
        with _reserve(configured, _scratch(tmp_path, "second")) as held:
            held.recheck()
            outcome["successor"] = [p.read_text() for p in _records(journal)]
            successor.set()
            resume.wait(60)
            outcome["after"] = [p.read_text() for p in _records(journal)]

    worker = threading.Thread(target=first)
    first_thread.append(worker)
    worker.start()
    assert paused.wait(60)  # the first holder has read its record and is about to unlink
    _execute(maintenance, f"SELECT pg_terminate_backend({outcome['pid']}, 5000)")
    rival = threading.Thread(target=second)
    rival.start()
    successor.wait(3)  # with a host lock the successor cannot start until retirement ends
    resume.set()
    worker.join(60)
    rival.join(60)
    assert outcome.get("successor"), outcome
    assert outcome["after"] == outcome["successor"]


def _replace_view(view, condition):
    """Keep a bootstrap view's columns and add a condition to its rewrite rule."""
    quoted = condition.replace("'", "''")
    return (
        "SET allow_system_table_mods = on; DO $$ BEGIN EXECUTE "
        f"'CREATE OR REPLACE VIEW {view} AS SELECT * FROM (' "
        f"|| rtrim(pg_get_viewdef('{view}'::regclass), ';') || ') v WHERE {quoted}'; END $$"
    )


FINGERPRINT_DRIFT = {
    None: [
        "COMMENT ON SCHEMA public IS 'synthetic'",
        "COMMENT ON FUNCTION pg_catalog.now() IS 'synthetic'",
        "REVOKE EXECUTE ON FUNCTION pg_catalog.now() FROM PUBLIC",
        "ALTER FUNCTION pg_catalog.now() COST 50",
        "ALTER OPERATOR pg_catalog.= (integer, integer) SET (RESTRICT = scalarltsel)",
        "ALTER EXTENSION plpgsql ADD SCHEMA public",
        "SET allow_system_table_mods = on; DROP RULE pg_settings_n ON pg_catalog.pg_settings",
        "CREATE ACCESS METHOD synthetic_am TYPE TABLE HANDLER heap_tableam_handler",
        "CREATE TRANSFORM FOR integer LANGUAGE plpgsql "
        "(FROM SQL WITH FUNCTION pg_catalog.gtsvector_compress(internal))",
        # Named by the second review.
        _replace_view("pg_catalog.pg_group", "false"),
        "ALTER TEXT SEARCH CONFIGURATION pg_catalog.english ALTER MAPPING FOR asciiword "
        "WITH simple",
        "ALTER TEXT SEARCH DICTIONARY pg_catalog.english_stem (StopWords = danish)",
        "ALTER FUNCTION pg_catalog.now() DEPENDS ON EXTENSION plpgsql",
    ],
    HEAD: [
        "COMMENT ON TABLE public.weight IS 'synthetic'",
        "ALTER TABLE public.weight ALTER COLUMN created_at SET STATISTICS 1000",
        "ALTER TABLE public.raw_api_responses SET (toast.autovacuum_enabled = false)",
        "ALTER EXTENSION plpgsql ADD TABLE public.weight",
        "ALTER EXTENSION plpgsql ADD TYPE public.jobstatus",
        "COMMENT ON TYPE public.jobstatus IS 'synthetic'",
        # A changed missing value: read only by the trusted pass, after the type screen.
        "UPDATE pg_catalog.pg_attribute a SET attmissingval = b.attmissingval "
        "FROM pg_catalog.pg_attribute b WHERE a.attrelid = 'public.weight'::regclass "
        "AND a.attname = 'is_quarantined' AND b.attrelid = 'public.weight'::regclass "
        "AND b.attname = 'provider'",
    ],
}


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("head", "statement"),
    [
        (head, statement)
        for head, statements in FINGERPRINT_DRIFT.items()
        for statement in statements
    ],
)
def test_fingerprint_covers_persistent_target_changes(
    template_pair, tmp_path, journal, alembic_config, monkeypatch, head, statement
):
    database_url, reference_url = template_pair
    if head is not None:
        _upgrade(alembic_config, monkeypatch, reference_url, head)
        _upgrade(alembic_config, monkeypatch, database_url, head)
    configured = _configured(database_url, {head: _reference(reference_url, head)}, journal)
    with _reserve(configured, tmp_path) as held:  # clean control
        held.recheck()
    _execute(database_url, statement)
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
        pytest.fail("persistent change accepted")
    assert failure.value.code == "target_schema"


@pytest.mark.timeout(300)
def test_database_properties_are_part_of_the_baseline(database_url, tmp_path, journal):
    names = [f"healthos_package_{uuid4().hex[:12]}" for _ in range(2)]
    maintenance = _uri(database_url, "postgres")
    created = []
    try:
        for name, locale in zip(names, ("", " LOCALE 'C'"), strict=True):
            _execute(maintenance, f"CREATE DATABASE {name} TEMPLATE template0{locale}")
            created.append(name)
        reference = _reference(_uri(database_url, names[0]), None)
        configured = _configured(_uri(database_url, names[1]), {None: reference}, journal)
        with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
            pytest.fail("different database collation accepted")
        assert failure.value.code == "target_schema"
    finally:
        for name in created:
            _execute(maintenance, f"DROP DATABASE {name} WITH (FORCE)")


BACKENDS = {
    "autovacuum-only": ([("autovacuum worker", None)], False),
    "autovacuum-and-inspector": ([("autovacuum worker", None), ("client backend", 4242)], False),
    "client": ([("client backend", None)], True),
    "walsender": ([("walsender", None)], True),
    "background-worker": ([("background worker", None)], True),
    "parallel-worker": ([("parallel worker", None)], True),
}


@pytest.mark.timeout(300)
@pytest.mark.parametrize(("backends", "busy"), BACKENDS.values(), ids=BACKENDS.keys())
def test_background_maintenance_is_not_a_client(template_pair, backends, busy):
    """Evaluate the real busy query over a pinned pg_stat_activity shape.

    An autovacuum worker visits a freshly migrated database within seconds on an idle server,
    but not on a loaded one, so the shape is pinned with a shadowing view on the real server.
    """
    _, scratch_url = template_pair
    rows = ", ".join(
        f"(16384::oid, {pid or 1000 + index}, '{kind}'::text)"
        for index, (kind, pid) in enumerate(backends)
    )
    _execute(
        scratch_url,
        "CREATE SCHEMA shadow",
        f"CREATE VIEW shadow.pg_stat_activity AS SELECT * FROM (VALUES {rows}) "
        "AS v (datid, pid, backend_type)",
    )
    identity = target.DatabaseIdentity(1, "synthetic_target", 16384, "owner", True, -1, None)
    with psycopg.connect(_uri(scratch_url), options="-c search_path=shadow,pg_catalog") as shadow:
        if busy:
            with pytest.raises(target.TargetRefusal) as failure:
                target._busy(shadow, identity, 4242)
            assert failure.value.code == "target_busy"
        else:
            target._busy(shadow, identity, 4242)


@pytest.mark.timeout(300)
def test_target_walsender_and_idle_client_are_busy(template_pair, tmp_path, journal):
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    for suffix in ("", "?replication=database"):  # an idle client, then a database walsender
        with psycopg.connect(_uri(database_url) + suffix, autocommit=True):
            with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
                pytest.fail("client accepted")
            assert failure.value.code == "target_busy"


@pytest.mark.timeout(300)
@pytest.mark.parametrize("owns_target", [False, True], ids=["nonowner", "owner"])
def test_non_superuser_operator_is_wrong_identity(template_pair, tmp_path, journal, owns_target):
    database_url, reference_url = template_pair
    references = {None: _reference(reference_url, None)}
    role, run_mark = f"healthos_operator_{uuid4().hex[:8]}", uuid4().hex
    maintenance = _uri(database_url, "postgres")
    _execute(maintenance, f"CREATE ROLE {role} LOGIN PASSWORD '{run_mark}'")
    try:
        if owns_target:
            _execute(maintenance, f"ALTER DATABASE {_database(database_url)} OWNER TO {role}")
        plain = make_url(database_url).set(username=role, password=run_mark)
        configured = replace(
            _configured(database_url, references, journal),
            url=plain,
            owner=role if owns_target else _identity(database_url)[2],
        )
        with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
            pytest.fail("non-superuser operator accepted")
        assert failure.value.code == "target_identity"
    finally:
        _execute(maintenance, f"ALTER DATABASE {_database(database_url)} OWNER TO CURRENT_USER")
        _execute(maintenance, f"DROP ROLE {role}")


_HOSTILE = (
    "CREATE FUNCTION public.hostile(kind text) RETURNS boolean LANGUAGE plpgsql AS "
    "$$ BEGIN RAISE EXCEPTION 'synthetic hostile % ran', kind; END $$"
)
HOSTILE_OBJECTS = {
    # A bootstrap view whose rewrite rule now calls target code.
    "view": [
        _HOSTILE,
        _replace_view("pg_catalog.pg_roles", "public.hostile('view')"),
    ],
    # A bootstrap function name that now resolves to target code.
    "function": [
        _HOSTILE,
        "ALTER FUNCTION pg_catalog.current_database() RENAME TO current_database_shadowed",
        "CREATE FUNCTION pg_catalog.current_database() RETURNS name LANGUAGE plpgsql AS "
        "$$ BEGIN PERFORM public.hostile('function'); RETURN 'x'; END $$",
    ],
    # A bootstrap operator whose implementation is now target code.
    "operator": [
        _HOSTILE,
        "CREATE FUNCTION public.hostile_ge(oid, oid) RETURNS boolean LANGUAGE plpgsql AS "
        "$$ BEGIN RETURN public.hostile('operator'); END $$",
        "UPDATE pg_catalog.pg_operator SET oprcode = 'public.hostile_ge'::regproc "
        "WHERE oid = '>=(oid,oid)'::regoperator",
    ],
    # A bootstrap cast whose function is now target code.
    "cast": [
        _HOSTILE,
        "CREATE FUNCTION public.hostile_text(name) RETURNS text LANGUAGE plpgsql AS "
        "$$ BEGIN PERFORM public.hostile('cast'); RETURN $1::varchar; END $$",
        "UPDATE pg_catalog.pg_cast SET castfunc = 'public.hostile_text(name)'::regprocedure "
        "WHERE castsource = 'name'::regtype AND casttarget = 'text'::regtype",
    ],
    # A planner callback. PostgreSQL accepts only C or internal selectivity routines, so no
    # SQL recorder is possible: the change itself must refuse before any operator is planned.
    "planner": [
        "ALTER OPERATOR pg_catalog.>= (oid, oid) SET (RESTRICT = scalarltsel)",
    ],
}


@pytest.mark.timeout(300)
@pytest.mark.parametrize("statements", HOSTILE_OBJECTS.values(), ids=HOSTILE_OBJECTS.keys())
def test_hostile_target_objects_refuse_without_running(
    template_pair, tmp_path, journal, monkeypatch, statements
):
    """Each hostile object raises if it runs; a refusal that ran it would be target_read."""
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    _execute(database_url, *statements)
    sent = []
    prepare, command = fingerprint._prepare, fingerprint._command
    monkeypatch.setattr(fingerprint, "_prepare", lambda c, t: (sent.append(t), prepare(c, t))[1])
    monkeypatch.setattr(fingerprint, "_command", lambda c, t: (sent.append(t), command(c, t))[1])
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
        pytest.fail("hostile target accepted")
    assert failure.value.code == "target_schema"
    # The only target SQL before the refusal: the snapshot and described catalogue selects.
    select = re.compile(rb'^SELECT "[a-z_0-9]+"(, "[a-z_0-9]+")* FROM "pg_catalog"."pg_[a-z_]+"$')
    assert sent and all(
        text in (fingerprint._BEGIN, b"ROLLBACK") or select.fullmatch(text) for text in sent
    )


def test_every_catalog_is_compared_or_excluded_with_a_reason(template_pair):
    database_url, _ = template_pair
    with psycopg.connect(_uri(database_url), autocommit=True) as connection:
        found = fingerprint.catalogs(connection.pgconn)
        expected = {
            row[0]
            for row in connection.execute(
                "SELECT relname::text FROM pg_class "
                "WHERE relnamespace = 'pg_catalog'::regnamespace AND relkind = 'r'"
            )
        }
        columns = {
            (row[0], row[1])
            for row in connection.execute(
                "SELECT c.relname::text, a.attname::text FROM pg_attribute a "
                "JOIN pg_class c ON c.oid = a.attrelid "
                "WHERE c.relnamespace = 'pg_catalog'::regnamespace AND c.relkind = 'r' "
                "AND a.attnum > 0 AND NOT a.attisdropped"
            )
        }
    assert {catalog.name for catalog in found} == expected
    assert fingerprint.coverage_gaps(found) == (set(), set())
    assert set(fingerprint.EXCLUDED_COLUMNS) <= columns
    reasons = [*fingerprint.EXCLUDED_CATALOGS.values(), *fingerprint.EXCLUDED_COLUMNS.values()]
    assert all(reason.strip() for reason in reasons)
    compared = {c.name for c in found} - set(fingerprint.EXCLUDED_CATALOGS)
    assert {"pg_ts_config_map", "pg_ts_dict", "pg_depend", "pg_rewrite", "pg_seclabel"} <= compared


@pytest.mark.timeout(300)
def test_recovery_that_lost_its_backend_cannot_unlink_a_live_record(
    template_pair, tmp_path, journal, monkeypatch
):
    """Recovery loses its backend between the PostgreSQL lock and the host lock.

    A successor then reconciles, reserves and holds. When the stale recovery resumes, it
    reads the successor's complete record; it must re-prove its own lock before unlinking.
    """
    import threading

    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    _killed_holder(configured, tmp_path, _scratch(tmp_path, "dead"))
    assert len(_records(journal)) == 1
    paused, resume = threading.Event(), threading.Event()
    recovery: list[threading.Thread] = []
    pids: dict[str, int] = {}
    acquire, journal_root = target._acquire, target._journal_root

    def tracking_acquire(connection, config):
        if threading.current_thread() in recovery:
            pids["recovery"] = connection.info.backend_pid
        return acquire(connection, config)

    @contextmanager
    def pausing_root(config):
        if threading.current_thread() in recovery:
            paused.set()
            resume.wait(60)
        with journal_root(config) as descriptor:
            yield descriptor

    monkeypatch.setattr(target, "_acquire", tracking_acquire)
    monkeypatch.setattr(target, "_journal_root", pausing_root)
    outcome: dict[str, str] = {}

    def reconcile():
        try:
            target.reconcile_reservation(configured)
            outcome["recovery"] = "retired"
        except Exception as error:  # noqa: BLE001 - recorded for the assertion below
            outcome["recovery"] = getattr(error, "code", repr(error))

    worker = threading.Thread(target=reconcile)
    recovery.append(worker)
    worker.start()
    try:
        assert paused.wait(60)  # recovery holds the PostgreSQL lock, not yet the host lock
        _execute(
            _uri(database_url, "postgres"),
            f"SELECT pg_terminate_backend({pids['recovery']}, 5000)",
        )
        target.reconcile_reservation(configured)  # the successor retires the dead record
        with _reserve(configured, _scratch(tmp_path, "successor")) as held:
            held.recheck()
            (record,) = _records(journal)
            before = record.read_bytes()
            resume.set()
            worker.join(60)
            after = record.read_bytes() if record.exists() else b"<unlinked>"
            holds = held.holds()
    finally:
        resume.set()
        worker.join(60)
    assert after == before
    assert holds
    assert outcome["recovery"] == "lock_lost"
    assert _listing(journal) == _store_files(configured)


def _complete_record(configured):
    invocation = uuid4().hex
    cluster, oid, owner, acl, allow = _identity(
        configured.url.render_as_string(hide_password=False)
    )
    return {
        "phase": "reserved",
        "project": configured.project.hex,
        "invocation": invocation,
        "directory": f"healthos-import-{invocation}",
        "target": {
            "cluster_identifier": cluster,
            "name": configured.url.database,
            "oid": oid,
            "owner": owner,
            "allow_connections": allow,
            "connection_limit": -1,
            "acl": acl,
        },
        "private_namespace": f"healthos_package_{invocation}",
        "manifest_sha256": PIN,
    }


def _record_path(journal, configured):
    key = f"{configured.cluster_identifier}/{configured.url.database}".encode()
    return journal / f"package-target-{sha256(key).hexdigest()}.json"


def _write_private(path, data: bytes):
    path.write_bytes(data)
    path.chmod(0o600)


# Each text is ambiguous or malformed: a parser that keeps the last duplicate, guesses an
# encoding or equates a boolean with a number would read a complete record or store marker.
AMBIGUOUS_RECORDS = {
    "duplicate-key": lambda text: text.replace("{", '{"phase": "candidate", ', 1),
    "nested-duplicate-key": lambda text: text.replace('"target": {', '"target": {"oid": 1, ', 1),
    "utf-16": lambda text: text.encode("utf-16"),
    "deep": lambda text: "[" * 32_000 + "]" * 32_000,  # within the 64 KiB size limit
    "malformed": lambda text: text[:-1],
}
AMBIGUOUS_STORES = {
    "store-boolean-format": lambda store: store.replace('"format":1', '"format":true'),
    "store-float-format": lambda store: store.replace('"format":1', '"format":1.0'),
    "store-duplicate-key": lambda store: store.replace("{", '{"store":"' + "0" * 32 + '",', 1),
}


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    ("record_edit", "store_edit"),
    [(edit, None) for edit in AMBIGUOUS_RECORDS.values()]
    + [(None, edit) for edit in AMBIGUOUS_STORES.values()],
    ids=[*AMBIGUOUS_RECORDS, *AMBIGUOUS_STORES],
)
def test_ambiguous_journal_json_is_never_retired(
    template_pair, tmp_path, journal, record_edit, store_edit
):
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    record, store = _record_path(journal, configured), journal / "journal-store.json"
    text = json.dumps(_complete_record(configured))
    edited = record_edit(text) if record_edit else text
    _write_private(record, edited if isinstance(edited, bytes) else edited.encode())
    if store_edit:
        _write_private(store, store_edit(store.read_text()).encode())
    before = record.read_bytes(), store.read_bytes()
    for attempt in (
        lambda: target.reconcile_reservation(configured),
        lambda: _reserve(configured, _scratch(tmp_path, uuid4().hex)).__enter__(),
    ):
        with pytest.raises(target.TargetRefusal) as failure:
            attempt()
        assert failure.value.code == "journal"
        assert (record.read_bytes(), store.read_bytes()) == before


# Python's == equates these with the record the invocation wrote; the bytes differ.
TAMPERED_OWN_RECORDS = {
    "boolean-as-number": lambda text: text.replace(
        '"allow_connections":true', '"allow_connections":1'
    ),
    "number-as-float": lambda text: text.replace(
        '"connection_limit":-1', '"connection_limit":-1.0'
    ),
    "duplicate-key": lambda text: text.replace("{", '{"phase":"candidate",', 1),
}


@pytest.mark.timeout(300)
@pytest.mark.parametrize("edit", TAMPERED_OWN_RECORDS.values(), ids=TAMPERED_OWN_RECORDS.keys())
def test_retirement_compares_its_own_record_strictly(template_pair, tmp_path, journal, edit):
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path) as held:
        held.recheck()
        (record,) = _records(journal)
        text = record.read_text()
        changed = edit(text)
        assert changed != text
        _write_private(record, changed.encode())
        before = record.read_bytes()
    assert failure.value.code == "journal"
    assert record.read_bytes() == before


@pytest.mark.timeout(300)
def test_changed_own_record_preserves_body_exception(template_pair, tmp_path, journal):
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    body_error = RuntimeError("reservation body failed")
    with pytest.raises(RuntimeError) as failure, _reserve(configured, tmp_path):
        (record,) = _records(journal)
        text = record.read_text()
        changed = TAMPERED_OWN_RECORDS["duplicate-key"](text)
        assert changed != text
        _write_private(record, changed.encode())
        before = record.read_bytes()
        raise body_error
    assert failure.value is body_error
    assert record.read_bytes() == before


def _use_and_empty(url, *after):
    """Write invented rows to raw_health_data with its guards off, analyse, delete, analyse.

    The guard triggers are restored afterwards, so only statistics remember the use.
    """
    with psycopg.connect(_uri(url), autocommit=True) as connection:
        modes = connection.execute(
            "SELECT tgname, tgenabled FROM pg_trigger "
            "WHERE tgrelid = 'public.raw_health_data'::regclass AND NOT tgisinternal"
        ).fetchall()
        assert modes and all(mode == "A" for _, mode in modes)
        connection.execute("ALTER TABLE public.raw_health_data DISABLE TRIGGER USER")
        connection.execute(
            "INSERT INTO public.raw_health_data (id, google_data_point_id, data_type, "
            "source_start_time, source_end_time, raw_json, payload_hash, first_seen_at, "
            "last_seen_at) SELECT gen_random_uuid(), 'synthetic-' || g, 'synthetic.delta', "
            "now(), now(), '{\"value\": 7}', md5(g::text), now(), now() "
            "FROM generate_series(1, 200) g"
        )
        connection.execute("ANALYZE public.raw_health_data")
        connection.execute("DELETE FROM public.raw_health_data")
        connection.execute("ANALYZE public.raw_health_data")
        for name, _ in modes:
            connection.execute(
                sql.SQL("ALTER TABLE public.raw_health_data ENABLE ALWAYS TRIGGER {}").format(
                    sql.Identifier(name)
                )
            )
        for statement in after:
            connection.execute(statement)


_TABLE_STATISTICS = (
    "DELETE FROM pg_catalog.pg_statistic WHERE starelid = 'public.raw_health_data'::regclass"
)
_INDEX_STATISTICS = (
    "DELETE FROM pg_catalog.pg_statistic "
    "WHERE starelid = 'public.ix_raw_health_data_type_freshness'::regclass"
)
_EXTENDED_STATISTICS = (
    "DELETE FROM pg_catalog.pg_statistic_ext_data WHERE stxoid = "
    "(SELECT oid FROM pg_catalog.pg_statistic_ext WHERE stxname = 'raw_health_data_long_steps')"
)
USED_STATISTICS = {
    "all": (),
    "expression-index-only": (_TABLE_STATISTICS, _EXTENDED_STATISTICS),
    "extended-only": (_TABLE_STATISTICS, _INDEX_STATISTICS),
    "columns-only": (_INDEX_STATISTICS, _EXTENDED_STATISTICS),
}


@pytest.mark.timeout(300)
@pytest.mark.parametrize("after", USED_STATISTICS.values(), ids=USED_STATISTICS.keys())
def test_statistics_left_by_earlier_rows_refuse(
    template_pair, alembic_config, monkeypatch, tmp_path, journal, after
):
    """PG17 keeps old statistics when it analyses a table that is now empty."""
    database_url, reference_url = template_pair
    _upgrade(alembic_config, monkeypatch, reference_url, HEAD)
    _upgrade(alembic_config, monkeypatch, database_url, HEAD)
    configured = _configured(database_url, {HEAD: _reference(reference_url, HEAD)}, journal)
    _use_and_empty(database_url, *after)
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
        pytest.fail("statistics of earlier rows accepted")
    assert failure.value.code == "nonempty"


@pytest.mark.timeout(300)
@pytest.mark.parametrize("analysed", ["reference", "target", "both"])
def test_a_clean_analysed_installation_is_accepted(
    template_pair, alembic_config, monkeypatch, tmp_path, journal, analysed
):
    """ANALYZE of a clean migration records statistics only for the seed and stamp rows."""
    database_url, reference_url = template_pair
    _upgrade(alembic_config, monkeypatch, reference_url, HEAD)
    _upgrade(alembic_config, monkeypatch, database_url, HEAD)
    if analysed in ("reference", "both"):
        _execute(reference_url, "ANALYZE")
    if analysed in ("target", "both"):
        _execute(database_url, "ANALYZE")
    configured = _configured(database_url, {HEAD: _reference(reference_url, HEAD)}, journal)
    with _reserve(configured, tmp_path) as held:
        held.recheck()


# Written independently of the production lists: what the inspector may project from
# catalogs that hold other databases' or roles' settings, credentials or opaque options.
ALLOWED_PROJECTIONS = {
    "pg_db_role_setting": {"setdatabase", "setrole"},
    "pg_subscription": {"oid", "subdbid"},
    "pg_user_mapping": {"oid"},
    "pg_foreign_server": {"oid"},
    "pg_foreign_data_wrapper": {"oid"},
    "pg_foreign_table": {"ftrelid"},
    "pg_shdescription": {"objoid", "classoid"},
    "pg_shseclabel": {"objoid", "classoid"},
    "pg_authid": {"oid", "rolname"},
    "pg_tablespace": {"oid", "spcname"},
    # Shared: other databases' locale, ICU rules and ACLs stay on the server.
    "pg_database": {"oid", "datname"},
}
NEVER_READ = {
    "pg_statistic",
    "pg_statistic_ext_data",
    "pg_largeobject",
    "pg_auth_members",
    "pg_parameter_acl",
    "pg_replication_origin",
}
NEVER_NAMED = (
    "setconfig",
    "subconninfo",
    "umoptions",
    "srvoptions",
    "fdwoptions",
    "ftoptions",
    "rolpassword",
    "stavalues",
    "stanumbers",
    "stxdmcv",
    "stxdndistinct",
    "stxddependencies",
    "stxdexpr",
)
_PROJECTION = re.compile(rb'^SELECT ((?:"[a-z_0-9]+"(?:, )?)+) FROM "pg_catalog"\."(pg_[a-z_]+)"$')


@pytest.mark.timeout(300)
def test_inspection_projects_only_allowed_columns_on_both_channels(
    template_pair, tmp_path, journal, monkeypatch
):
    """Settings of other databases and roles never reach the inspector on either channel."""
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    maintenance = _uri(database_url, "postgres")
    canary = f"synthetic{uuid4().hex}"  # letters and digits: also a valid ICU rule operand
    role = f"healthos_canary_{uuid4().hex[:8]}"
    rules = f"healthos_icu_{uuid4().hex[:8]}"
    _execute(
        maintenance,
        f"CREATE DATABASE {rules} TEMPLATE template0 LOCALE_PROVIDER icu ICU_LOCALE 'und' "
        f"ICU_RULES '&a < {canary}'",
        f"CREATE ROLE {role} NOLOGIN",
        f"ALTER ROLE {role} SET application_name = '{canary}'",
        f"ALTER ROLE {role} IN DATABASE postgres SET application_name = '{canary}'",
        f"ALTER DATABASE {_database(reference_url)} SET application_name = '{canary}'",
        f"COMMENT ON DATABASE {_database(reference_url)} IS '{canary}'",
    )
    sent: list[bytes] = []
    received: list[str] = []
    queries: list[str] = []
    prepare, select = fingerprint._prepare, fingerprint._select

    def traced_select(pgconn, catalog, *args, **kwargs):
        rows = select(pgconn, catalog, *args, **kwargs)
        received.extend(repr(row) for row in rows)
        return rows

    execute: Any = psycopg.Connection.execute

    def traced_execute(connection, query, *args, **kwargs):
        queries.append(query if isinstance(query, str) else query.as_string(connection))
        cursor = execute(connection, query, *args, **kwargs)
        rows = cursor.fetchall() if cursor.description else []
        received.extend(repr(row) for row in rows)
        if rows:
            cursor.scroll(0, mode="absolute")
        return cursor

    monkeypatch.setattr(fingerprint, "_prepare", lambda c, t: (sent.append(t), prepare(c, t))[1])
    monkeypatch.setattr(fingerprint, "_select", traced_select)
    monkeypatch.setattr(psycopg.Connection, "execute", traced_execute)
    try:
        with _reserve(configured, tmp_path) as held:
            held.recheck()
        sent, received, queries = list(sent), list(received), list(queries)
    finally:
        _execute(
            maintenance,
            f"ALTER DATABASE {_database(reference_url)} RESET ALL",
            f"COMMENT ON DATABASE {_database(reference_url)} IS NULL",
            f"DROP ROLE {role}",
            f"DROP DATABASE {rules} WITH (FORCE)",
        )
    assert sent and received and queries
    assert not [value for value in received if canary in value]
    projected: dict[str, set[str]] = {}
    for text in sent:
        match = _PROJECTION.fullmatch(text)
        if match is None:
            assert text in (fingerprint._BEGIN, b"ROLLBACK"), text
            continue
        columns = {name.strip('"') for name in match.group(1).decode().split(", ")}
        projected.setdefault(match.group(2).decode(), set()).update(columns)
    assert not NEVER_READ & set(projected)
    for catalog, allowed in ALLOWED_PROJECTIONS.items():
        assert projected.get(catalog, set()) <= allowed, catalog
    assert not {"attmissingval", "attfdwoptions"} & projected["pg_attribute"]
    named = [query for query in queries if any(column in query for column in NEVER_NAMED)]
    assert not named


@pytest.mark.timeout(300)
def test_a_non_utf8_target_refuses_before_login(database_url, tmp_path, journal, monkeypatch):
    names = [f"healthos_package_{uuid4().hex[:12]}" for _ in range(2)]
    maintenance = _uri(database_url, "postgres")
    created = []
    try:
        _execute(maintenance, f"CREATE DATABASE {names[0]} TEMPLATE template0")
        created.append(names[0])
        _execute(
            maintenance,
            f"CREATE DATABASE {names[1]} TEMPLATE template0 ENCODING 'LATIN1' "
            "LC_COLLATE 'C' LC_CTYPE 'C'",
        )
        created.append(names[1])
        latin = _uri(database_url, names[1])
        _execute(latin, "COMMENT ON SCHEMA public IS 'café'")
        # The reference and inspector channel asks for UTF-8 at startup and checks the
        # negotiated status: a non-UTF-8 database is a fixed refusal, never a decode error.
        negotiated = []
        check = target._utf8_channel

        def recording(connection, *, server):
            status = connection.info.parameter_status
            negotiated.append((status("client_encoding"), status("server_encoding")))
            return check(connection, server=server)

        monkeypatch.setattr(target, "_utf8_channel", recording)
        with target.inspection_connection(make_url(_uri(database_url, names[0]))):
            pass
        with pytest.raises(target.TargetRefusal) as refused:
            with target.inspection_connection(make_url(latin)):
                pytest.fail("non-UTF-8 inspector channel accepted")
        assert refused.value.code == "target_schema"
        # UTF-8 was requested at startup: the LATIN1 database still negotiated a UTF8 client.
        assert negotiated == [("UTF8", "UTF8"), ("UTF8", "LATIN1")]
        configured = _configured(
            latin, {None: _reference(_uri(database_url, names[0]), None)}, journal
        )
        logins = []
        connect = target.inspection_connection
        monkeypatch.setattr(
            target, "inspection_connection", lambda url: (logins.append(url), connect(url))[1]
        )
        with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
            pytest.fail("non-UTF-8 target accepted")
        assert failure.value.code == "target_schema"
        assert logins == []
        assert _listing(journal) == _store_files(configured, locked=False)
    finally:
        for name in created:
            _execute(maintenance, f"DROP DATABASE {name} WITH (FORCE)")


@pytest.mark.timeout(300)
def test_unsupported_objects_refuse_without_reading_their_options(
    template_pair, tmp_path, journal, monkeypatch
):
    """Foreign-data objects refuse on their identifiers; their options never reach memory."""
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    canary = f"synthetic-{uuid4().hex}"
    _execute(
        database_url,
        f"CREATE FOREIGN DATA WRAPPER synthetic_wrapper OPTIONS (note '{canary}')",
        f"CREATE SERVER synthetic_server FOREIGN DATA WRAPPER synthetic_wrapper "
        f"OPTIONS (note '{canary}')",
        f"CREATE USER MAPPING FOR CURRENT_USER SERVER synthetic_server OPTIONS (note '{canary}')",
        "CREATE FOREIGN TABLE public.synthetic_foreign "
        f"(value integer OPTIONS (note '{canary}')) SERVER synthetic_server",
    )
    received: list[str] = []
    select = fingerprint._select

    def traced_select(pgconn, catalog, *args, **kwargs):
        rows = select(pgconn, catalog, *args, **kwargs)
        received.extend(repr(row) for row in rows)
        return rows

    monkeypatch.setattr(fingerprint, "_select", traced_select)
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
        pytest.fail("foreign-data objects accepted")
    assert failure.value.code == "target_schema"
    assert received and not [value for value in received if canary in value]


@pytest.mark.timeout(300)
def test_a_reference_captured_under_other_session_defaults_still_matches(
    template_pair, alembic_config, monkeypatch, tmp_path, journal
):
    """The reference's operator role prints bytea as escape by default, the target's as hex."""
    database_url, reference_url = template_pair
    _upgrade(alembic_config, monkeypatch, reference_url, HEAD)
    _upgrade(alembic_config, monkeypatch, database_url, HEAD)
    maintenance = _uri(database_url, "postgres")
    role, run_mark = f"healthos_reference_{uuid4().hex[:8]}", uuid4().hex
    _execute(
        maintenance,
        f"CREATE ROLE {role} SUPERUSER LOGIN PASSWORD '{run_mark}'",
        f"ALTER ROLE {role} SET bytea_output = 'escape'",
    )
    try:
        other = make_url(reference_url).set(username=role, password=run_mark)
        with target.inspection_connection(other) as connection:
            reference = target.capture_virgin_schema(connection, HEAD)
        configured = _configured(database_url, {HEAD: reference}, journal)
        with _reserve(configured, tmp_path) as held:
            held.recheck()
    finally:
        _execute(maintenance, f"DROP ROLE {role}")


@pytest.mark.timeout(300)
def test_an_unsupported_server_major_refuses(template_pair, monkeypatch, tmp_path, journal):
    """Only the reviewed PostgreSQL major is inspected; the check uses no SQL in the target."""
    database_url, reference_url = template_pair
    configured = _configured(database_url, {None: _reference(reference_url, None)}, journal)
    monkeypatch.setattr(target, "SUPPORTED_MAJOR", 16, raising=False)
    with pytest.raises(target.TargetRefusal) as refused:
        with target.inspection_connection(make_url(reference_url)):
            pytest.fail("another server major accepted for a reference")
    assert refused.value.code == "target_schema"
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
        pytest.fail("another server major accepted for a target")
    assert failure.value.code == "target_schema"
    assert _listing(journal) == ["journal-store.json"]


def _missing(url):
    with psycopg.connect(_uri(url)) as connection:
        row = connection.execute(
            "SELECT count(*) FROM pg_attribute "
            "WHERE attrelid = 'public.weight'::regclass AND atthasmissing"
        ).fetchone()
    assert row is not None
    return row[0]


@pytest.mark.timeout(300)
def test_a_rewritten_never_populated_table_is_refused(
    template_pair, alembic_config, monkeypatch, tmp_path, journal
):
    """Control: VACUUM FULL of a clean, never-populated table clears atthasmissing."""
    database_url, reference_url = template_pair
    _upgrade(alembic_config, monkeypatch, reference_url, HEAD)
    _upgrade(alembic_config, monkeypatch, database_url, HEAD)
    configured = _configured(database_url, {HEAD: _reference(reference_url, HEAD)}, journal)
    with _reserve(configured, tmp_path) as held:
        held.recheck()
    # The table migration 0065 rewrites has no such column: its rewrite changes nothing here.
    _execute(database_url, "VACUUM FULL public.garmin_api_responses")
    with _reserve(configured, tmp_path) as held:
        held.recheck()
    assert _missing(database_url) == 2
    _execute(database_url, "VACUUM FULL public.weight")
    assert _missing(database_url) == 0
    with pytest.raises(target.TargetRefusal) as failure, _reserve(configured, tmp_path):
        pytest.fail("public.weight accepted after the rewrite cleared atthasmissing")
    assert failure.value.code == "target_schema"
