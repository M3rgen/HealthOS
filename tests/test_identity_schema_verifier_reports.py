"""What the PostgreSQL identity schema verifier reports for each catalog anomaly.

The catalog queries are PostgreSQL's (pg_class, pg_constraint, pg_rules); a scripted session
answers them with synthetic catalog rows, so each test states one anomaly and the exact
report line. The view comparison (temporary views, pg_get_viewdef) runs against a server in
tests/integration and is replaced here by its result.
"""

from copy import deepcopy

import pytest

from app.models.identity_constants import GUARDED_TABLES
from app.services.identities import identity_schema

verify = identity_schema.verify_identity_schema.__wrapped__
missing = identity_schema.identity_tables_missing.__wrapped__


def healthy_constraints():
    return [
        (table, name, definition, True, False)
        for table, expected in identity_schema.EXPECTED_CONSTRAINTS.items()
        for name, definition in expected.items()
    ]


class Catalog:
    """Answers the verifier's catalog queries with synthetic rows."""

    def __init__(self, security=None, constraints=None, rules=(), present=GUARDED_TABLES):
        self.security = (
            [(table, "r", False, False, 0) for table in GUARDED_TABLES]
            if security is None
            else security
        )
        self.constraints = healthy_constraints() if constraints is None else constraints
        self.rules = list(rules)
        self.present = list(present)
        self.parameters = []

    async def execute(self, statement, parameters):
        self.parameters.append(parameters)
        if statement is identity_schema._ROW_SECURITY_SQL:
            return iter(self.security)
        if statement is identity_schema._CONSTRAINTS_SQL:
            return iter(self.constraints)
        if statement is identity_schema._RULES_SQL:
            return iter(self.rules)
        raise AssertionError(f"unexpected query: {statement}")

    async def scalars(self, statement, parameters):
        self.parameters.append(parameters)
        present = self.present

        class Found:
            def all(self):
                return present

        return Found()


@pytest.fixture(autouse=True)
def views(monkeypatch):
    found = []

    async def verify_views(session):
        return list(found)

    monkeypatch.setattr(identity_schema, "verify_views", verify_views)
    return found


async def test_a_healthy_catalog_reports_nothing():
    catalog = Catalog()
    assert await verify(catalog, GUARDED_TABLES) == []
    assert catalog.parameters[0] == {"tables": sorted(GUARDED_TABLES)}
    assert catalog.parameters[1] == {"tables": sorted(identity_schema.EXPECTED_CONSTRAINTS)}


async def test_view_findings_are_part_of_the_report(views):
    views.append("analytics view missing: analytics_steps")
    assert await verify(Catalog(), GUARDED_TABLES) == ["analytics view missing: analytics_steps"]


async def test_kind_row_security_and_missing_tables_are_reported():
    first, second, *rest = sorted(GUARDED_TABLES)
    security = [(first, b"v", False, False, 0), (second, "r", True, False, 2)]
    errors = await verify(Catalog(security=security), GUARDED_TABLES)
    assert errors[0] == f"guarded table {first} is not a plain table (relkind v)"
    assert errors[1].startswith(
        f"guarded table {second} has row-level security (enabled=True, forced=False, policies=2)"
    )
    assert f"ALTER TABLE {second} NO FORCE ROW LEVEL SECURITY" in errors[1]
    assert errors[2:] == [f"guarded table missing: {table}" for table in rest]


async def test_missing_changed_and_unexpected_constraints_are_reported(monkeypatch):
    checked = []

    async def restored(session, table, name, expected, actual):
        checked.append((table, name))
        return actual == "CHECK ((old_raw_id <> new_raw_id) AND true)"

    monkeypatch.setattr(identity_schema, "restored_check_matches", restored)
    rows = healthy_constraints()
    by_name = {row[1]: index for index, row in enumerate(rows)}

    def change(name, **values):
        table, _, definition, validated, deferrable = rows[by_name[name]]
        rows[by_name[name]] = (
            table,
            name,
            values.get("definition", definition),
            values.get("validated", validated),
            values.get("deferrable", deferrable),
        )

    rows.pop(by_name.pop("pk_raw_source_devices"))
    by_name = {row[1]: index for index, row in enumerate(rows)}
    change("pk_raw_source_sightings", validated=False)
    change("pk_raw_source_agreements", deferrable=True)
    change("ck_raw_source_pairs_ordered", definition="CHECK (true)")
    # A spelling an honest dump and restore produces is accepted.
    change(
        "ck_raw_health_data_supersessions_distinct_rows",
        definition="CHECK ((old_raw_id <> new_raw_id) AND true)",
    )
    rows.append(("raw_source_chains", "ck_extra", "CHECK (false)", True, False))
    errors = await verify(Catalog(constraints=rows), GUARDED_TABLES)
    assert errors == [
        "unexpected constraint on raw_source_chains: ck_extra CHECK (false)",
        "constraint raw_source_pairs.ck_raw_source_pairs_ordered was changed: CHECK (true)",
        "constraint missing: raw_source_devices.pk_raw_source_devices",
        "constraint raw_source_sightings.pk_raw_source_sightings was changed: "
        "PRIMARY KEY (data_type, fingerprint)",
        "constraint raw_source_agreements.pk_raw_source_agreements was changed: PRIMARY KEY (id)",
    ]
    assert sorted(checked) == [
        ("raw_health_data_supersessions", "ck_raw_health_data_supersessions_distinct_rows"),
        ("raw_source_pairs", "ck_raw_source_pairs_ordered"),
    ]


async def test_a_rule_on_a_guarded_table_is_reported():
    table = sorted(GUARDED_TABLES)[0]
    errors = await verify(Catalog(rules=[(table, "instead_insert")]), deepcopy(GUARDED_TABLES))
    assert errors == [
        f"rule instead_insert on guarded table {table} (it could bypass the triggers)"
    ]


async def test_missing_identity_tables_are_listed_in_their_order():
    present = [table for index, table in enumerate(GUARDED_TABLES) if index % 2]
    catalog = Catalog(present=present)
    assert await missing(catalog) == [
        table for index, table in enumerate(GUARDED_TABLES) if not index % 2
    ]
    assert catalog.parameters == [{"tables": list(GUARDED_TABLES)}]
    assert await missing(Catalog()) == []
