"""20261021_0012: which sessions keep the concurrent source-deleted index for later.

The PostgreSQL side (a real upgrade, downgrade and re-upgrade) is
tests/integration/test_pg_migrations.py; this pins the busy rule alone.
"""

from contextlib import nullcontext
from importlib import import_module
from types import SimpleNamespace

MIGRATION = import_module("migrations.versions.20261021_0012_record_identity")


class Bind:
    """No index of that name yet, and one other session counted as busy."""

    def __init__(self):
        self.statements = []

    def scalar(self, statement, _parameters=None):
        self.statements.append(str(statement))
        return 1 if "pg_stat_activity" in str(statement) else None

    def execute(self, statement):
        self.statements.append(str(statement))


def busy_statement(monkeypatch, capsys):
    bind = Bind()
    monkeypatch.setattr(
        MIGRATION,
        "op",
        SimpleNamespace(
            get_context=lambda: SimpleNamespace(autocommit_block=nullcontext),
            get_bind=lambda: bind,
        ),
    )
    monkeypatch.setattr(MIGRATION, "context", SimpleNamespace(is_offline_mode=lambda: False))
    MIGRATION._deleted_index()
    assert f"{MIGRATION.DELETED_INDEX} is left for later" in capsys.readouterr().out
    assert not any("CREATE INDEX" in statement for statement in bind.statements)
    return next(statement for statement in bind.statements if "pg_stat_activity" in statement)


def test_only_client_sessions_count_as_busy(monkeypatch, capsys):
    """A concurrent build does not wait for autovacuum: only client backends hold it back."""
    statement = busy_statement(monkeypatch, capsys)
    assert "a.backend_type = 'client backend'" in statement
    # A held transaction or snapshot, and a lock beyond reading the table, still count.
    assert "a.backend_xid IS NOT NULL OR a.backend_xmin IS NOT NULL" in statement
    assert "l.mode <> 'AccessShareLock'" in statement
