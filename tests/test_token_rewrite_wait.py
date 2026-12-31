"""Migration 0065: how long the rewrite waits, and for whom (PostgreSQL's answers scripted)."""

from types import SimpleNamespace

import pytest
from support.migration_chain import TOKEN_PLACEHOLDER
from support.migration_chain import TOKEN_REWRITE_MIGRATION as MIGRATION

NONE, SESSION, AUTOVACUUM, BOTH = (False, False), (True, False), (False, True), (True, True)
TOLD = "waiting for autovacuum to finish"


class Server:
    """Answers the holder query from ``schedule``: (until second, answer) pairs, then nobody."""

    def __init__(self, monkeypatch, *schedule):
        self.now = 1000.0
        self.schedule = schedule
        self.rewritten = None
        self.filenode = 1
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep)
        monkeypatch.setattr(MIGRATION, "time", clock)

    def sleep(self, seconds):
        self.now += seconds

    @property
    def elapsed(self):
        return self.now - 1000.0

    def scalar(self, statement):
        assert str(statement) == MIGRATION.NOW_SQL
        return "742"

    def execute(self, statement, parameters=None):
        sql = str(statement)
        if sql == MIGRATION.HOLDERS_SQL:
            assert parameters == {"start": "742"} and self.rewritten is None
            answer = next((a for until, a in self.schedule if self.elapsed < until), NONE)
        elif sql == MIGRATION.REWRITE:
            self.rewritten, self.filenode = self.elapsed, 2
            return None
        else:
            assert sql == MIGRATION.STATE_SQL
            answer = (self.filenode, ["append_only A", "no_truncate A"])
        return SimpleNamespace(one=lambda: answer)


@pytest.mark.parametrize(
    ("schedule", "rewritten", "told"),
    [
        ((), 0, False),
        (((9, SESSION),), 9, False),
        (((20, AUTOVACUUM),), 20, False),
        (((29 * 60, AUTOVACUUM),), 29 * 60, True),
        (((9, BOTH), (600, AUTOVACUUM)), 600, True),
        # A session that came during the long wait has ten seconds of its own, each time.
        (((60, AUTOVACUUM), (69, BOTH), (90, AUTOVACUUM), (99, SESSION)), 99, True),
    ],
    ids=["nobody", "session", "autovacuum", "long-autovacuum", "session-first", "late-session"],
)
def test_rewrite_runs_once_the_holders_have_ended(monkeypatch, capsys, schedule, rewritten, told):
    server = Server(monkeypatch, *schedule)
    MIGRATION._rewrite(server)
    assert server.rewritten == rewritten
    lines = [line for line in capsys.readouterr().out.splitlines() if TOLD in line]
    assert len(lines) == told
    if told:
        assert "30s so far, at most 30 minutes" in lines[0]


@pytest.mark.parametrize(
    ("schedule", "message", "after"),
    [
        (((9999, SESSION),), "another transaction has been open", 10),
        (((9999, BOTH),), "another transaction has been open", 10),
        (((60, AUTOVACUUM), (9999, BOTH)), "another transaction has been open", 70),
        (((9999, AUTOVACUUM),), "autovacuum has been working .* for 30 minutes", 30 * 60),
    ],
    ids=["session", "session-and-autovacuum", "late-session", "autovacuum"],
)
def test_rewrite_gives_up_at_the_limit_of_who_is_left(monkeypatch, schedule, message, after):
    server = Server(monkeypatch, *schedule)
    with pytest.raises(RuntimeError, match=f"{message}.*stays at {TOKEN_PLACEHOLDER}"):
        MIGRATION._rewrite(server)
    assert server.elapsed == after and server.rewritten is None
