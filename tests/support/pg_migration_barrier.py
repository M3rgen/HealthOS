"""Pause a separate Alembic process just inside revision 0041's autocommit block."""

import sys
import time
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, event


def main(barrier: Path) -> None:
    @event.listens_for(Engine, "before_cursor_execute")
    def pause(connection, _cursor, statement, _params, _context, _many):
        if statement != "SET lock_timeout = 0":
            return
        assert connection.connection.driver_connection.autocommit
        (barrier / "inside-autocommit").touch()
        deadline = time.monotonic() + 50
        while not (barrier / "resume").exists():
            if time.monotonic() >= deadline:
                raise TimeoutError("test did not release the 0041 barrier")
            time.sleep(0.02)

    command.upgrade(Config("alembic.ini"), "head")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
