"""Raw catalogue fingerprint: object identities, keys and row order on PostgreSQL 17.

Every case compares two databases created independently from ``template0`` on the test
server. Values that differ between them only because of installation OIDs must normalise
equal; any other difference must either show in the fingerprint or refuse.
"""

from collections.abc import Callable
from uuid import uuid4

import psycopg
import pytest
from alembic import command
from sqlalchemy.engine import make_url
from support.migration_chain import HEAD

from app.core.config import get_settings
from scripts import package_fingerprint as fingerprint
from scripts import package_target as target

pytestmark = pytest.mark.integration
DANGLING = (4_000_000_000, 4_000_000_001)


def _uri(raw, database=None):
    url = make_url(raw).set(drivername="postgresql")
    if database:
        url = url.set(database=database)
    return url.render_as_string(hide_password=False)


def _execute(url, *statements):
    with psycopg.connect(_uri(url), autocommit=True) as connection:
        for statement in statements:
            connection.execute(statement)


def _scalar(url, query):
    with psycopg.connect(_uri(url), autocommit=True) as connection:
        row = connection.execute(query).fetchone()
    assert row is not None
    return row[0]


@pytest.fixture
def databases(database_url):
    """Factory of fresh template0 databases on the test server, dropped afterwards."""
    maintenance = _uri(database_url, "postgres")
    created: list[str] = []

    def make() -> str:
        name = f"healthos_fp_{uuid4().hex[:12]}"
        _execute(maintenance, f"CREATE DATABASE {name} TEMPLATE template0")
        created.append(name)
        return _uri(database_url, name)

    yield make
    for name in created:
        _execute(maintenance, f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


def _upgrade(config, monkeypatch, url, head):
    monkeypatch.setenv(
        "DATABASE_URL",
        make_url(url).set(drivername="postgresql+psycopg").render_as_string(hide_password=False),
    )
    get_settings.cache_clear()
    command.upgrade(config, head)


def _rows(url) -> dict[str, list[str]]:
    with target.inspection_connection(make_url(url)) as connection:
        return fingerprint.normalised_rows(connection.pgconn, connection.info.dbname)[0]


def _digest(url) -> str:
    with target.inspection_connection(make_url(url)) as connection:
        return fingerprint.raw_fingerprint(connection.pgconn, connection.info.dbname)[0]


def _outcome(url) -> str:
    try:
        return _digest(url)
    except fingerprint.CatalogueRefusal as refusal:
        return refusal.code


def _rewrite(monkeypatch, change: Callable[[str, list[dict]], list[dict]]) -> None:
    """Pass every row list the raw pass reads through ``change`` before it is normalised."""
    select = fingerprint._select

    def rewritten(pgconn, catalog, *args, **kwargs):
        return change(catalog.name, select(pgconn, catalog, *args, **kwargs))

    monkeypatch.setattr(fingerprint, "_select", rewritten)


@pytest.mark.timeout(600)
@pytest.mark.parametrize("head", [None, HEAD], ids=["blank", "head"])
def test_independent_clean_installations_normalise_equal(
    databases, alembic_config, monkeypatch, head
):
    first, second = databases(), databases()
    if head is not None:
        _upgrade(alembic_config, monkeypatch, first, head)
        _upgrade(alembic_config, monkeypatch, second, head)
    one, other = _rows(first), _rows(second)
    assert sorted(one) == sorted(other)
    assert [name for name in sorted(one) if one[name] != other[name]] == []
    assert _digest(first) == _digest(second)


# Two aggregates overload one name. Only the initial states are swapped between the targets;
# routine text output prints the same qualified name for both overloads.
_GATHER = (
    "CREATE FUNCTION public.fold(text, anyelement) RETURNS text LANGUAGE sql IMMUTABLE "
    "AS 'SELECT $1'",
    "CREATE AGGREGATE public.gather(integer) (SFUNC = public.fold, STYPE = text, INITCOND = '{}')",
    "CREATE AGGREGATE public.gather(bigint) (SFUNC = public.fold, STYPE = text, INITCOND = '{}')",
)


@pytest.mark.timeout(300)
def test_overloaded_routines_keep_their_argument_identity(databases):
    first, again, swapped = databases(), databases(), databases()
    for url, states in ((first, ("a", "b")), (again, ("a", "b")), (swapped, ("b", "a"))):
        _execute(
            url,
            _GATHER[0],
            _GATHER[1].format(states[0]),
            _GATHER[2].format(states[1]),
        )
    assert _digest(first) == _digest(again)
    assert _digest(first) != _digest(swapped)


def _toast_like(url):
    _execute(url, "CREATE TABLE public.base (value integer)")
    number = _scalar(url, "SELECT 'public.base'::regclass::oid")
    # An index, so no row type carries the name: only the relation name itself differs.
    _execute(url, f'CREATE INDEX "pg_toast_{number}_index" ON public.base (value)')


def _fk_trigger_like(url):
    _execute(
        url,
        "CREATE TABLE public.base (value integer)",
        "CREATE FUNCTION public.keep() RETURNS trigger LANGUAGE plpgsql "
        "AS $$ BEGIN RETURN NEW; END $$",
        "CREATE TRIGGER keep BEFORE INSERT ON public.base FOR EACH ROW "
        "EXECUTE FUNCTION public.keep()",
    )
    number = _scalar(url, "SELECT oid FROM pg_trigger WHERE tgname = 'keep'")
    _execute(url, f'ALTER TRIGGER keep ON public.base RENAME TO "RI_ConstraintTrigger_a_{number}"')


@pytest.mark.timeout(300)
@pytest.mark.parametrize("build", [_toast_like, _fk_trigger_like], ids=["toast", "fk-trigger"])
def test_application_names_that_look_generated_are_compared_literally(databases, build):
    """The literal names differ (each embeds its own installation's OID): not equal."""
    first, second = databases(), databases()
    build(first)
    build(second)
    # Both sides must produce a digest: a refusal on one side would not show the names apart.
    assert _digest(first) != _digest(second)


def _foreign_key(url):
    _execute(
        url,
        "CREATE TABLE public.parent (id integer PRIMARY KEY)",
        "CREATE TABLE public.child (parent integer REFERENCES public.parent)",
        "CREATE TABLE public.base (value text)",
    )


@pytest.mark.timeout(300)
def test_a_renamed_internal_trigger_differs_from_its_generated_name(databases):
    """A table owner may rename an internal FK trigger to any literal, including the spelling
    an earlier normaliser produced for generated names. The two states must not share input."""
    first, again, renamed = databases(), databases(), databases()
    for url in (first, again, renamed):
        _foreign_key(url)
    name = _scalar(
        renamed,
        "SELECT tgname FROM pg_trigger WHERE tgrelid = 'public.child'::regclass "
        "AND tgname LIKE 'RI\\_ConstraintTrigger\\_c\\_%' ORDER BY tgfoid LIMIT 1",
    )
    _execute(
        renamed,
        f'ALTER TRIGGER "{name}" ON public.child RENAME TO "RI_ConstraintTrigger_c_<self>"',
    )
    assert _scalar(
        renamed,
        "SELECT bool_and(tgisinternal) FROM pg_trigger WHERE tgrelid = 'public.child'::regclass",
    )
    assert _digest(first) == _digest(again)
    assert _digest(first) != _digest(renamed)


@pytest.mark.timeout(300)
def test_a_toast_relation_with_a_literal_marker_name_differs(databases):
    """The same for a TOAST relation renamed (by a superuser) to the old rewritten spelling."""
    first, renamed = databases(), databases()
    for url in (first, renamed):
        _foreign_key(url)
    toast = _scalar(
        renamed,
        "SELECT reltoastrelid::regclass::text FROM pg_class WHERE oid = 'public.base'::regclass",
    )
    _execute(
        renamed,
        "SET allow_system_table_mods = on",
        f'ALTER TABLE {toast} RENAME TO "pg_toast_[""pg_class"",[""base"",""2200""]]"',
    )
    assert _digest(first) != _digest(renamed)


@pytest.mark.timeout(300)
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE pg_catalog.pg_class SET reloftype = {} WHERE oid = 'public.base'::regclass",
        "INSERT INTO pg_catalog.pg_description "
        "VALUES ({}, 'pg_catalog.pg_class'::regclass, 0, 'synthetic')",
    ],
    ids=["fixed-class", "object-address"],
)
def test_unresolved_references_refuse(databases, change):
    outcomes = []
    for number in DANGLING:
        url = databases()
        _execute(url, "CREATE TABLE public.base (value integer)", change.format(number))
        outcomes.append(_outcome(url))
    assert outcomes == ["schema", "schema"]


@pytest.mark.timeout(300)
def test_an_oid_shared_by_two_classes_keeps_each_identity(databases, monkeypatch):
    """A namespace that reuses a table's OID number must not change how the table resolves."""
    url = databases()
    _execute(url, "CREATE TABLE public.base (value text)")
    number = str(_scalar(url, "SELECT 'public.base'::regclass::oid"))
    plain = _rows(url)

    def share(name, rows):
        if name != "pg_namespace" or not rows or "nspname" not in rows[0]:
            return rows
        twin = dict(next(row for row in rows if row["nspname"] == "public"))
        twin.update(oid=number, nspname="synthetic_twin")
        return [*rows, twin]

    _rewrite(monkeypatch, share)
    shared = _rows(url)
    assert [name for name in sorted(plain) if plain[name] != shared[name]] == ["pg_namespace"]


@pytest.mark.timeout(300)
def test_colliding_natural_keys_refuse(databases, monkeypatch):
    url = databases()
    _execute(url, "CREATE SCHEMA synthetic")

    def duplicate(name, rows):
        if name != "pg_namespace" or not rows or "nspname" not in rows[0]:
            return rows
        twin = dict(next(row for row in rows if row["nspname"] == "synthetic"))
        twin.update(oid=str(DANGLING[0]))
        return [*rows, twin]

    _rewrite(monkeypatch, duplicate)
    assert _outcome(url) == "schema"


@pytest.mark.timeout(300)
def test_a_key_cycle_refuses(databases, monkeypatch):
    """A TOAST name that resolves through itself has no key: refuse, do not mark it."""
    url = databases()
    _execute(url, "CREATE TABLE public.base (value text)")
    owner = str(_scalar(url, "SELECT 'public.base'::regclass::oid"))
    toast = str(_scalar(url, "SELECT reltoastrelid FROM pg_class WHERE relname = 'base'"))

    def cycle(name, rows):
        if name != "pg_class" or not rows or "reltoastrelid" not in rows[0]:
            return rows
        changed = []
        for row in rows:
            if row["oid"] == owner:
                row = {**row, "reltoastrelid": "0"}
            elif row["oid"] == toast:
                row = {**row, "relname": f"pg_toast_{toast}", "reltoastrelid": toast}
            changed.append(row)
        return changed

    _rewrite(monkeypatch, cycle)
    assert _outcome(url) == "schema"


@pytest.mark.timeout(600)
def test_fingerprint_is_independent_of_row_order(databases, alembic_config, monkeypatch):
    """Scan order is not a key: reversing every catalog's rows changes nothing."""
    url = databases()
    _upgrade(alembic_config, monkeypatch, url, HEAD)
    natural = _rows(url)
    _rewrite(monkeypatch, lambda name, rows: rows[::-1])
    reversed_rows = _rows(url)
    assert [name for name in sorted(natural) if natural[name] != reversed_rows[name]] == []


def test_every_oid_column_has_a_fixed_classification(databases):
    """The pinned reference table equals PostgreSQL 17's own catalog foreign keys."""
    url = databases()
    with psycopg.connect(_uri(url), autocommit=True) as connection:
        found = fingerprint.catalogs(connection.pgconn)
        server = {
            (row[0], row[1]): row[2]
            for row in connection.execute(
                "SELECT fktable::text, fkcols[1], pktable::text "
                "FROM pg_get_catalog_foreign_keys() WHERE cardinality(fkcols) = 1"
            )
        }
        unique = {
            (row[0], tuple(row[1]))
            for row in connection.execute(
                "SELECT c.relname::text, array_agg(a.attname::text ORDER BY k.n) "
                "FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid "
                "CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attnum, n) "
                "JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = k.attnum "
                "WHERE c.relnamespace = 'pg_catalog'::regnamespace AND i.indisunique "
                "GROUP BY i.indexrelid, c.relname"
            )
        }
    compared = {c.name for c in found} - set(fingerprint.EXCLUDED_CATALOGS)
    pinned = {
        (catalog, column): referenced
        for catalog, columns in fingerprint.REFERENCES.items()
        for column, referenced in columns.items()
    }
    assert pinned == {key: value for key, value in server.items() if key[0] in compared}
    assert fingerprint.classification_gaps(found) == set()
    # Every pinned natural key contains the columns of one of the catalog's unique indexes.
    for catalog, key in fingerprint.NATURAL_KEYS.items():
        assert any(name == catalog and set(columns) <= set(key) for name, columns in unique)


@pytest.mark.timeout(300)
def test_an_unclassified_oid_column_refuses(databases, monkeypatch):
    url = databases()
    references = {name: dict(columns) for name, columns in fingerprint.REFERENCES.items()}
    del references["pg_class"]["reltype"]
    monkeypatch.setattr(fingerprint, "REFERENCES", references)
    assert _outcome(url) == "schema"


@pytest.mark.timeout(300)
@pytest.mark.parametrize(("limit", "value"), [("MAX_ROWS", 1_000), ("MAX_BYTES", 100_000)])
def test_collection_stops_at_its_budget(databases, monkeypatch, limit, value):
    """Past the row or byte budget the pass refuses before decoding more, and stays usable."""
    url = databases()
    decoded = []
    select = fingerprint._select

    def counting(pgconn, catalog, *args, **kwargs):
        rows = select(pgconn, catalog, *args, **kwargs)
        decoded.extend(rows)
        return rows

    monkeypatch.setattr(fingerprint, limit, value)
    monkeypatch.setattr(fingerprint, "_select", counting)
    with target.inspection_connection(make_url(url)) as connection:
        with pytest.raises(fingerprint.CatalogueRefusal) as refusal:
            fingerprint.normalised_rows(connection.pgconn, connection.info.dbname)
        assert refusal.value.code == "schema"
        assert connection.execute("SELECT 1").fetchone() == (1,)
    assert len(decoded) <= 1_000 if limit == "MAX_ROWS" else len(decoded) < 27_000
