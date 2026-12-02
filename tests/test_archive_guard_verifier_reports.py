"""What the PostgreSQL archive-guard verifier reports for each tampered trigger.

The trigger catalog (pg_trigger, pg_proc) and the server's own deparsing are PostgreSQL's and
run against a server in tests/integration. Here a scripted catalog answers with the expected
definitions, and each test changes one trigger, so the verdicts and their wording are pinned.
"""

import pytest

import app.models  # noqa: F401 - registers every guarded table's triggers
from app.db.guards import definitions
from app.services.archive import raw_history_verification as verification

verify = verification.verify_trigger_definitions.__wrapped__
PG, FUNCTIONS, TRIGGERS = definitions()


def healthy():
    """Catalog rows as the server prints them for exactly the expected guards."""
    return {
        (table, trigger): ["A", function, FUNCTIONS[function], PG[trigger][1]]
        for table, trigger, function in TRIGGERS
    }


class Catalog:
    def __init__(self, found):
        self.found = found

    async def execute(self, statement):
        assert statement is verification._PG_TRIGGERS_SQL
        return [(table, trigger, *values) for (table, trigger), values in self.found.items()]


@pytest.fixture
def expected(monkeypatch):
    """The server's deparse of every expected guard: here, the canonical text itself."""

    async def expected_definitions(session):
        return {
            (table, trigger): verification._canonical(PG[trigger][1], table)
            for table, trigger, _ in TRIGGERS
        }

    respelled = []

    async def restored(session, table, trigger, wanted, actual):
        respelled.append(trigger)
        # The server re-spells the expected definition this way after a dump and restore.
        return actual == f"{wanted} RESPELLED"

    monkeypatch.setattr(verification, "_expected_pg_definitions", expected_definitions)
    monkeypatch.setattr(verification, "restored_trigger_matches", restored)
    return respelled


async def test_untouched_guards_pass(expected):
    assert await verify(Catalog(healthy())) == []
    assert expected == []


async def test_each_kind_of_tampering_is_reported(expected):
    found = healthy()
    (one, first, function), (two, second, _), (three, third, _), (four, fourth, _) = TRIGGERS[:4]
    del found[(one, first)]
    found[(two, second)][0] = b"O"  # demoted to ENABLE: replica sessions skip it
    found[(three, third)][1] = "healthos_other_function"
    found[(four, fourth)][2] = "BEGIN RETURN NEW; END"
    *_, (five, fifth, fifth_function) = TRIGGERS
    found[(five, fifth)][0] = "D"
    found[(five, fifth)][3] = PG[fifth][1].replace(" FOR EACH ", " FOR EACH STATEMENT -- ", 1)
    errors = await verify(Catalog(found))
    assert errors[0] == f"protective trigger missing: {one}.{first}"
    assert errors[1] == (
        f"protective trigger {two}.{second} is enabled (not ALWAYS); "
        f"run ALTER TABLE {two} ENABLE ALWAYS TRIGGER {second}"
    )
    assert errors[2] == f"protective trigger {three}.{third} calls healthos_other_function()"
    assert errors[3] == f"protective function {TRIGGERS[3][2]}() was changed"
    assert errors[4].startswith(f"protective trigger {five}.{fifth} is disabled; run ALTER")
    assert errors[5].startswith(f"protective trigger {five}.{fifth} was redefined: ")
    assert len(errors) == 6 and expected == [fifth]


async def test_an_honest_restore_spelling_is_accepted(expected):
    found = healthy()
    (table, trigger, _), (other, spaced, _) = TRIGGERS[:2]
    found[(table, trigger)][3] = f"{PG[trigger][1]} RESPELLED"
    # Whitespace is canonicalised before the comparison: no re-parse needed for it.
    found[(other, spaced)][3] = PG[spaced][1].replace(" ON ", "  ON  ", 1)
    assert await verify(Catalog(found)) == [] and expected == [trigger]


async def test_foreign_and_relocated_triggers_are_reported(expected):
    found = healthy()
    table, trigger, function = TRIGGERS[0]
    found[(table, "audit_everything")] = ["A", "audit", "", "CREATE TRIGGER audit_everything"]
    found[("renamed_copy", trigger)] = ["A", function, "", "CREATE TRIGGER moved"]
    found[("unguarded", "harmless")] = ["A", "other", "", "CREATE TRIGGER harmless"]
    assert await verify(Catalog(found)) == [
        f"unexpected trigger on guarded table {table}: CREATE TRIGGER audit_everything",
        f"protective trigger {trigger} sits on renamed_copy, which is not a guarded table "
        "(was a guarded table renamed or replaced?)",
    ]


async def test_an_unknown_enabled_state_is_named_as_stored(expected):
    found = healthy()
    table, trigger, _ = TRIGGERS[0]
    found[(table, trigger)][0] = "Z"
    (error,) = await verify(Catalog(found))
    assert error.startswith(f"protective trigger {table}.{trigger} is Z;")


def test_canonical_definitions_name_the_bare_table():
    definition = "CREATE TRIGGER t BEFORE DELETE ON public.raw_health_data  FOR EACH ROW"
    assert verification._canonical(definition, "raw_health_data") == (
        "CREATE TRIGGER t BEFORE DELETE ON raw_health_data FOR EACH ROW"
    )
