"""verify's index notes: which raw-table indexes are missing or invalid, and the fix for each.

The catalog queries (pg_index, pg_statistic_ext) are PostgreSQL's; a scripted session answers
them, so each note's trigger and its repair statement are pinned. The statements are compiled
from the models with the PostgreSQL dialect, exactly as verify prints them.
"""

from app.services.identities import identity_verification as verification

notes_of = verification._index_notes.__wrapped__


class Result:
    def __init__(self, rows):
        self.rows = rows

    def scalar_one_or_none(self):
        return self.rows[0][0] if self.rows else None

    def all(self):
        return list(self.rows)

    def __iter__(self):
        return iter(self.rows)


class Catalog:
    def __init__(self, deleted=(True,), readers=None, invalid=(), statistics=True):
        self.answers = {
            verification._DELETED_INDEX_SQL: [deleted] if deleted else [],
            verification._READER_INDEXES_SQL: [(name, True) for name in verification.READER_INDEXES]
            if readers is None
            else readers,
            verification._INVALID_INDEXES_SQL: [(name,) for name in invalid],
        }
        self.statistics = statistics

    async def execute(self, statement):
        return Result(self.answers[statement])

    async def scalar(self, statement):
        assert statement is verification._LONG_STEP_STATISTICS_SQL
        return self.statistics


async def test_a_complete_index_set_gives_no_note():
    assert await notes_of(Catalog()) == []


async def test_a_missing_deleted_index_names_its_build_statement():
    (note,) = await notes_of(Catalog(deleted=None))
    assert note.startswith("index ix_raw_health_data_source_deleted is missing")
    assert verification._BUILD_DELETED_INDEX in note


async def test_missing_or_invalid_reader_indexes_and_statistics_name_their_statements():
    first, second, *rest = verification.READER_INDEXES
    readers = [(second, False), *((name, True) for name in rest)]
    notes = await notes_of(Catalog(readers=readers, statistics=False))
    assert notes[0].startswith(f"index {first} of 20261116_0041 is missing;")
    assert notes[1].startswith(f"index {second} of 20261116_0041 is invalid (an interrupted build)")
    assert f"DROP INDEX CONCURRENTLY IF EXISTS {second}; then CREATE INDEX CONCURRENTLY" in notes[1]
    assert notes[2].startswith("statistics raw_health_data_long_steps of 20261116_0041 are missing")
    assert "CREATE STATISTICS IF NOT EXISTS raw_health_data_long_steps ON ((" in notes[2]
    assert len(notes) == 3


async def test_invalid_indexes_are_named_once_each_with_their_repair():
    invalid = (
        verification.READER_INDEXES[0],  # already reported with its own statements
        "ix_raw_health_data_source_deleted",
        "ix_raw_health_data_ccnew",
    )
    readers = [(name, name != invalid[0]) for name in verification.READER_INDEXES]
    notes = await notes_of(Catalog(readers=readers, invalid=invalid))
    assert len(notes) == 3
    assert notes[1].startswith("index ix_raw_health_data_source_deleted is invalid")
    assert "REINDEX INDEX CONCURRENTLY ix_raw_health_data_source_deleted" in notes[1]
    assert notes[2].startswith("index ix_raw_health_data_ccnew on raw_health_data is invalid")
    assert "DROP INDEX CONCURRENTLY ix_raw_health_data_ccnew" in notes[2]


def test_reader_index_statements_are_built_concurrently_from_the_models():
    for name in verification.READER_INDEXES:
        statement = verification.reader_index_statement(name)
        assert statement.startswith(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON ")
        assert statement.endswith(";") and "\n" not in statement
