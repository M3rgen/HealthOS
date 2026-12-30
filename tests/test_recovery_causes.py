"""A failed recovery step names a known cause and shows nothing else its child wrote."""

import ast
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

# The fixture runs one drill attempt around a given ``_perform``.
from test_recovery_limits import drill as drill

from scripts import recovery_causes as causes
from scripts import recovery_drill_status as status
from scripts import recovery_limits as limits
from scripts import restore_archive as restore
from scripts.recovery_resources import ChildFailed, Engine, RecoveryError, line_sink

ROOT = Path(__file__).resolve().parents[1]
AGAIN = "Temporary: a new attempt can pass / Geçici: yeni bir deneme geçebilir"
NOT_AUTOVACUUM = (
    "Recovery keeps automatic vacuum off until the migrations end, so a session opened on this "
    "copy by hand most likely held the lock; open none before the recovery ends / Kurtarma, "
    "göçler bitene kadar otomatik vakumu kapalı tutar; kilidi büyük olasılıkla bu kopyada elle "
    "açılmış bir oturum tutuyordu, kurtarma bitmeden oturum açmayın"
)
FINAL = (
    "Not temporary: a new attempt fails the same way until this is resolved / "
    "Geçici değil: bu giderilmeden yeni deneme de aynı düşer"
)
OPEN = (
    "Whether a new attempt can pass is not known / Yeni bir denemenin geçip geçmeyeceği bilinmiyor"
)
# Invented, and never to be printed by a failed step.
PRIVATE = ("sentinel", "private_table", "people/me", "88.5", "SELECT", "File", "2031-01-02")


def traceback(*last: str) -> str:
    """What a failed ``alembic upgrade`` writes, with values where PostgreSQL would put them."""
    return "\n".join(
        [
            "INFO  [alembic.runtime.migration] Context impl PostgresqlImpl.",
            "INFO  [alembic.runtime.migration] Running upgrade a -> b, sentinel.",
            "Traceback (most recent call last):",
            '  File "/app/sentinel.py", line 7, in execute',
            "    raise ex.with_traceback(None)",
            "psycopg.errors.UniqueViolation: sentinel (people/me, 88.5) already exists",
            "DETAIL:  Key (id)=(sentinel) already exists.",
            "",
            "The above exception was the direct cause of the following exception:",
            "",
            "Traceback (most recent call last):",
            '  File "/app/sentinel.py", line 9, in <module>',
            *last,
            "[SQL: SELECT sentinel FROM private_table]",
            "[parameters: {'day': '2031-01-02', 'value': 88.5}]",
            "",
        ]
    )


TOKEN = "20261227_0065_token_rewrite"
MIGRATE = {
    "lock": (
        "sqlalchemy.exc.OperationalError: (psycopg.errors.LockNotAvailable) could not obtain lock "
        'on relation "public.private_table"',
        "a table it needs is locked",
        AGAIN,
    ),
    "retried-lock": (
        "RuntimeError: 20261204_0058_selected_dirty could not lock the invalidation tables "
        "within 30s",
        "a table it needs is locked",
        AGAIN,
    ),
    "old-lock": (
        "RuntimeError: 20261020_0011 could not lock its tables within 30s: another session holds",
        "a table it needs is locked",
        AGAIN,
    ),
    "autovacuum": (
        f"RuntimeError: {TOKEN}: autovacuum has been working since before this step for 30 minutes",
        "autovacuum was still working",
        OPEN,
    ),
    "session": (
        f"RuntimeError: {TOKEN}: another transaction has been open since before this step, and",
        "another transaction stayed open",
        AGAIN,
    ),
    "rewrite-lock": (
        f"RuntimeError: {TOKEN}: garmin_api_responses could not be rewritten (LockNotAvailable). ",
        "a table it needs is locked",
        AGAIN,
    ),
    "second-migration": (
        "RuntimeError: Another migration is running on this database (waited 30 seconds). Retry",
        "another migration is running",
        AGAIN,
    ),
    "disk": (
        "sqlalchemy.exc.OperationalError: (psycopg.errors.DiskFull) could not extend file "
        '"base/1/sentinel": No space left on device',
        "PostgreSQL ran out of disk space",
        FINAL,
    ),
    "shared-memory": (
        "sqlalchemy.exc.OperationalError: (psycopg.errors.DiskFull) could not resize shared memory "
        'segment "/PostgreSQL.4711" to 88.5 bytes: No space left on device',
        "PostgreSQL ran out of shared memory",
        OPEN,
    ),
    "constraint": (
        "sqlalchemy.exc.IntegrityError: (psycopg.errors.UniqueViolation) duplicate sentinel",
        "stored rows do not satisfy a constraint",
        FINAL,
    ),
    "payloads": (
        "RuntimeError: raw_json -> jsonb would change how some stored payloads read back, so "
        "nothing was converted (columns stay json): private_table: 1 row(s), e.g. sentinel",
        "some stored payloads would read back differently",
        FINAL,
    ),
    "connection": (
        "sqlalchemy.exc.OperationalError: (psycopg.OperationalError) consuming input failed: "
        "sentinel",
        "the connection to PostgreSQL was lost",
        OPEN,
    ),
    "unknown": ("pydantic_core.ValidationError: sentinel", causes.UNKNOWN.english, OPEN),
}


def failing(role, stderr, code=1, *, query=None):
    """``verify_core`` whose ``role`` job writes ``stderr`` and exits with ``code``."""

    def job(task, **kwargs):
        if task.role == role:
            if "errors" in kwargs:
                for line in stderr.splitlines(keepends=True):
                    kwargs["errors"](line.encode())
            raise ChildFailed(code, "sentinel", b"sentinel 88.5")
        return b'[["rev_fixture"], [], []]' if task.role == "release" else b""

    def rows(statement):
        return "[]" if statement == restore.RELATIONS_SQL else '["rev_fixture"]'

    def perform(target, backup, args, summary):
        fake = SimpleNamespace(job=job, sql=query or rows, resume_autovacuum=lambda: None)
        restore.verify_core(fake, ["rev_fixture"], restore.Credentials("owner", "runtime"))

    return perform


@pytest.mark.parametrize("case", MIGRATE)
def test_failed_migration_names_its_cause_and_whether_it_is_temporary(drill, capsys, case):
    line, cause, nature = MIGRATE[case]
    stderr = traceback(line)
    code, record = drill(failing("migrate", stderr))
    assert (code, record["reason"]) == (1, "migrate_failed")
    printed = capsys.readouterr()
    first, second, *advice, third, last = printed.err.splitlines()
    assert first.startswith("Migration, exit 1: " + cause) and " / Göç, çıkış 1: " in first
    assert second == nature
    assert advice == ([NOT_AUTOVACUUM] if "locked" in cause else [])
    # Every line but the progress notes, the empty ones and the named one.
    total = sum(1 for row in stderr.splitlines() if row and not row.startswith("INFO"))
    hidden = total - (case != "unknown") - 1  # the superseded UniqueViolation is a known name
    assert third == (f"Unrecognized lines, not shown / Tanınmayan, gösterilmeyen satır: {hidden}")
    assert last == restore.MESSAGES["migrate_failed"]
    assert not [word for word in PRIVATE if word in printed.err + printed.out]


def test_a_later_line_of_a_message_cannot_replace_the_cause():
    errors = causes.StepErrors("migrate")
    for line in (
        "Traceback (most recent call last):",
        "sqlalchemy.exc.IntegrityError: (psycopg.errors.CheckViolation) sentinel",
        "RuntimeError: Another migration is running on this database (waited",
    ):
        errors.add(line.encode())
    assert "constraint" in errors.explained(1).lines[0]


@pytest.mark.parametrize(
    ("role", "step", "stderr", "cause", "nature"),
    [
        (
            "role-check",
            "Role settings",
            "provision-app-role: POSTGRES_APP_PASSWORD is weaker than a generated secret (32+",
            "POSTGRES_APP_PASSWORD is not accepted",
            FINAL,
        ),
        (
            "role-check",
            "Role settings",
            "provision-app-role: managed deployments require a separate application role and",
            "POSTGRES_APP_USER and POSTGRES_APP_PASSWORD are both needed",
            FINAL,
        ),
        (
            "role-check",
            "Role settings",
            "provision-app-role: POSTGRES_APP_USER must not name a privileged or owner role",
            "POSTGRES_APP_USER is not accepted",
            FINAL,
        ),
        (
            "role",
            "Role setup",
            "provision-app-role: role sentinel is a member of private_table and could SET ROLE",
            "the application role holds or can borrow more rights than it may",
            FINAL,
        ),
        (
            "role",
            "Role setup",
            "provision-app-role: plugin role, credential, grants or archive guards failed "
            "verification",
            "the plugin role, its credential, its grants or an archive guard was refused",
            OPEN,
        ),
        (
            "role",
            "Role setup",
            "Traceback (most recent call last):\npsycopg.errors.LockNotAvailable: sentinel",
            "a table it needs is locked",
            AGAIN,
        ),
        (
            "release",
            "Release check",
            "Traceback (most recent call last):\n"
            "ModuleNotFoundError: No module named 'migrations.sentinel'",
            "the application image lacks a module this check needs",
            FINAL,
        ),
    ],
)
def test_other_core_jobs_name_their_cause_too(drill, capsys, role, step, stderr, cause, nature):
    code, record = drill(failing(role, stderr + "\nsentinel 88.5\n", 2))
    reason = "migrate_failed" if role == "release" else "role_failed"
    assert (code, record["reason"]) == (1, reason)
    printed = capsys.readouterr()
    lines = printed.err.splitlines()
    assert lines[0].startswith(f"{step}, exit 2: {cause}")
    assert lines[1] == nature and lines[-1] == restore.MESSAGES[reason]
    assert not [word for word in PRIVATE if word in printed.err + printed.out]


def test_unknown_revision_and_wrong_schema_are_named(drill, capsys):
    def unknown(target, backup, args, summary):
        fake = SimpleNamespace(job=lambda task, **_: b'[["rev_fixture"], [], ["sentinel"]]')
        restore.verify_core(fake, ["sentinel"], restore.Credentials("owner", "runtime"))

    assert drill(unknown)[1]["reason"] == "migrate_failed"
    err = capsys.readouterr().err
    assert "The backup is at a revision this application image does not know" in err
    assert "sentinel" not in err

    schema = failing(None, "", query=lambda _: "[]")
    assert drill(schema)[1]["reason"] == "migrate_failed"
    assert "The migrated database differs from the release" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("stderr", "cause", "nature"),
    [
        (
            "pg_restore: error: unsupported version (1.17) in file header",
            "the dump was made by a newer pg_dump",
            FINAL,
        ),
        (
            "pg_restore: error: could not read from input file: end of file",
            "the dump is cut short or damaged",
            FINAL,
        ),
        (
            "pg_restore: error: could not execute query: ERROR:  could not extend file "
            '"base/1/sentinel": No space left on device\nCommand was: SELECT 88.5',
            "PostgreSQL ran out of disk space",
            FINAL,
        ),
        (
            "pg_restore: error: could not execute query: ERROR:  could not resize shared memory "
            'segment "/PostgreSQL.4711" to 8388608 bytes: No space left on device',
            "PostgreSQL ran out of shared memory",
            OPEN,
        ),
        (
            'pg_restore: error: COPY failed for table "private_table": ERROR:  duplicate key value '
            'violates unique constraint "sentinel"\nDETAIL:  Key (id)=(88.5) already exists.',
            "stored rows do not satisfy a constraint",
            FINAL,
        ),
        ("sentinel: 88.5 people/me", causes.UNKNOWN.english, OPEN),
    ],
)
def test_failed_pg_restore_names_its_cause(monkeypatch, drill, capsys, stderr, cause, nature):
    script = "import sys; sys.stderr.write(sys.argv[1]); raise SystemExit(1)"
    engine = SimpleNamespace(
        env={}, argv=lambda *_: [sys.executable, "-c", script, stderr], run=lambda *_: b""
    )

    def perform(target, backup, args, summary):
        fake = SimpleNamespace(
            engine=engine,
            attempt=SimpleNamespace(check=lambda *_: None),
            disk_space=lambda: 2**60,
            check=lambda: "a" * 64,
        )
        fake._monitor = lambda *items: restore.Target._monitor(fake, *items)
        monkeypatch.setattr(restore, "host_space", lambda *_: None)
        with restore.stage("restore_failed"), tempfile.TemporaryFile() as spool:
            restore.Target._load(fake, spool, restore.Capacity(1, 1))

    code, record = drill(perform)
    assert (code, record["reason"]) == (1, "restore_failed")
    printed = capsys.readouterr()
    lines = printed.err.splitlines()
    assert lines[0].startswith(f"Database restore, exit 1: {cause}")
    assert lines[1] == nature and lines[-1] == restore.MESSAGES["restore_failed"]
    assert not [word for word in PRIVATE if word in printed.err + printed.out]


DOCKER = "a Docker command this step needs failed; the step's own program gave no result"


@pytest.mark.parametrize("role", ["release", "role-check", "migrate", "role", "verify"])
@pytest.mark.parametrize("before", [True, False])
def test_a_docker_failure_is_not_the_exit_of_the_step(drill, capsys, role, before):
    """Either creating the container failed, or Docker refused to start the created one."""

    def job(task, **kwargs):
        if task.role != role:
            return b'[["rev_fixture"], [], []]' if task.role == "release" else b""
        if before:
            raise subprocess.CalledProcessError(1, "sentinel", b"sentinel")
        kwargs["errors"](b"Error response from daemon: sentinel is not running\n")
        raise ChildFailed(1, "sentinel", b"")

    def perform(target, backup, args, summary):
        rows = {restore.RELATIONS_SQL: "[]", restore.REVISION_SQL: '["rev_fixture"]'}
        fake = SimpleNamespace(job=job, sql=rows.__getitem__, resume_autovacuum=lambda: None)
        restore.verify_core(fake, ["rev_fixture"], restore.Credentials("owner", "runtime"))

    assert drill(perform)[0] == 1
    first, nature, last = capsys.readouterr().err.splitlines()
    assert DOCKER in first and "exit" not in first and "çıkış" not in first
    assert nature == OPEN and "sentinel" not in first and last in restore.MESSAGES.values()


def test_only_the_child_itself_fails_as_the_step(monkeypatch):
    engine = object.__new__(Engine)
    engine.id, engine.env = "engine", {}
    engine.command = [sys.executable, "-c", "raise SystemExit(4)"]
    monkeypatch.setattr(engine, "_identity", lambda: "engine")
    with pytest.raises(ChildFailed) as failed:
        engine.run("start", errors=lambda _: None)
    assert failed.value.returncode == 4

    def unreachable():
        raise subprocess.CalledProcessError(1, "docker info")

    monkeypatch.setattr(engine, "_identity", unreachable)
    with pytest.raises(subprocess.CalledProcessError) as refused:
        engine.run("start", errors=lambda _: None)
    assert not isinstance(refused.value, ChildFailed)


def test_a_failed_stop_does_not_hide_the_time_limit(monkeypatch):
    stops = []

    def stop(*argv):
        stops.append(argv[:2])
        raise subprocess.CalledProcessError(1, "docker", b"sentinel")

    def late(*_):
        raise limits.StepTimeout(limits.step_limit("restore"))

    engine = SimpleNamespace(env={}, argv=lambda *_: [sys.executable, "-c", ""], run=stop)
    fake = SimpleNamespace(
        engine=engine,
        attempt=SimpleNamespace(check=lambda *_: None),
        disk_space=lambda: 2**60,
        check=lambda: "a" * 64,
        _monitor=late,
    )
    monkeypatch.setattr(restore, "host_space", lambda *_: None)
    with pytest.raises(RecoveryError, match="restore_failed") as failed:
        with restore.stage("restore_failed"), tempfile.TemporaryFile() as spool:
            restore.Target._load(fake, spool, restore.Capacity(1, 1))
    assert stops == [("container", "stop")]
    assert "database restore did not finish in" in limits.explain(failed.value)[0]


# --- Planner statistics -------------------------------------------------------------------


def _statistics(run):
    """A target whose psql is ``run``; it records what the core jobs do."""
    receipts = SimpleNamespace(plan=None, get=lambda _role: SimpleNamespace(id="a" * 64))
    target = restore.Target(SimpleNamespace(run=run), receipts)
    target.check = lambda: "a" * 64
    return target


@pytest.mark.parametrize(
    ("stderr", "seconds", "first", "nature"),
    [
        (b"psql:<stdin>:1: HATA:  55P03\n", 15, "a table it needs is locked", AGAIN),
        (b"psql:<stdin>:1: ERROR:  53100\n", 5, "PostgreSQL ran out of disk space", FINAL),
        (b"psql:<stdin>:1: ERROR:  53200\n", 5, "PostgreSQL ran out of memory", OPEN),
        (b"psql:<stdin>:1: FATAL:  57P01\n", 5, "the connection to PostgreSQL was lost", OPEN),
        (b"psql:<stdin>:1: server closed the connection unexpectedly\n", 5, "the connection", OPEN),
        (b"psql:<stdin>:1: ERROR:  XX001\nsentinel 88.5\n", 5, causes.UNKNOWN.english, OPEN),
        (b"psql:<stdin>:1: ERROR:  57014\n", 960, None, None),
        (None, 970, None, None),
    ],
)
def test_failed_statistics_stop_the_recovery_with_their_own_reason(
    drill, capsys, monkeypatch, stderr, seconds, first, nature
):
    clock = [0.0]
    monkeypatch.setattr(restore, "monotonic", lambda: clock[0])

    def run(*argv, data, timeout, errors):
        assert data == b"ANALYZE;" and "VERBOSITY=sqlstate" in argv
        assert "statement_timeout=960000 " in argv[3] and timeout == 970
        clock[0] += seconds
        if stderr is None:
            raise subprocess.TimeoutExpired("sentinel", timeout, b"sentinel")
        for line in stderr.splitlines(keepends=True):
            errors(line)
        raise ChildFailed(3, "sentinel", b"sentinel")

    def perform(target, backup, args, summary):
        _statistics(run).analyze(restore.Capacity(1, 1))

    code, record = drill(perform)
    assert (code, record["result"], record["reason"]) == (1, "failed", "analyze_failed")
    lines = capsys.readouterr().err.splitlines()
    assert lines[-1] == restore.MESSAGES["analyze_failed"]
    assert "sentinel" not in "".join(lines)
    if first is None:
        assert lines[0].startswith("Time limit reached: collecting planner statistics did not")
        assert "in 960 s" in lines[0] and "--time-limit-factor" in lines[1]
    else:
        assert lines[0].startswith(f"Planner statistics, exit 3: {first}")
        assert lines[1] == nature


@pytest.mark.parametrize("stamps", [["head_fixture"], ["older_fixture"]])
def test_statistics_are_collected_again_only_after_a_migration(stamps):
    events = []

    def job(task, **_):
        events.append(task.role)
        return b'[["head_fixture"], [], []]' if task.role == "release" else b""

    def run(*argv, data, **_):
        if data == restore.RELATIONS_SQL.encode():
            return b"[]"
        if data == restore.REVISION_SQL.encode():
            return b'["head_fixture"]'
        events.append(data.decode())
        return b""

    target = _statistics(run)
    target.job = job
    target.resume_autovacuum = lambda: events.append("autovacuum")
    restore.verify_core(target, stamps, restore.Credentials("owner", "runtime"))
    again = ["ANALYZE;"] if stamps == ["older_fixture"] else []
    # Automatic vacuum may lock tables again only when nothing of the migrations is left.
    order = ["release", "role-check", "migrate", *again, "autovacuum", "role", "verify"]
    assert events == order


@pytest.mark.parametrize("late", [0, 2, None])
def test_automatic_vacuum_is_on_again_before_the_recovery_goes_on(drill, capsys, monkeypatch, late):
    """The server reads its settings again on its own time; None never does."""
    clock, answers, events = [0.0], [], []
    monkeypatch.setattr(restore, "monotonic", lambda: clock[0])
    monkeypatch.setattr(restore, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + 1))

    def run(*argv, data=None, **_):
        if data is None:
            events.append(argv[-1])
        elif data == b"SELECT pg_reload_conf();":
            events.append("reload")
            return b"t"
        else:
            assert data == b"SHOW autovacuum;"
            answers.append("on" if late is not None and len(answers) >= late else "off")
            return answers[-1].encode()
        return b""

    def perform(target, backup, args, summary):
        _statistics(run).resume_autovacuum()

    code, record = drill(perform)
    # The file is written before the server is told to read it, and without the setting.
    assert events[1:] == ["reload"] and "autovacuum" not in events[0]
    assert events[0].endswith("> " + restore.SERVER_CONFIG)
    printed = capsys.readouterr().err
    if late is None:
        assert (code, record["reason"]) == (1, "target_changed")
        assert "Automatic vacuum could not be turned on again after the migrations" in printed
    else:
        assert (code, len(answers), printed) == (3, late + 1, "")


@pytest.mark.parametrize("failing", ["file", "reload", "show"])
@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(1, "sentinel", b"sentinel", b"sentinel"),
        ChildFailed(1, "sentinel", b"sentinel", b"sentinel"),
        subprocess.TimeoutExpired("sentinel", 30, b"sentinel"),
    ],
    ids=["docker", "child", "timeout"],
)
def test_a_command_that_fails_while_automatic_vacuum_is_turned_on_is_named(
    drill, capsys, failing, error
):
    """Without the name only "target could not be established" is left, though nothing moved."""

    def run(*argv, data=None, **_):
        step = "file" if data is None else "reload" if b"reload" in data else "show"
        if step == failing:
            raise error
        return b"t"

    code, record = drill(lambda target, *_: _statistics(run).resume_autovacuum())
    assert (code, record["reason"]) == (1, "target_changed")
    named, nature, *limit, last = capsys.readouterr().err.splitlines()
    assert named.startswith("Automatic vacuum could not be turned on again after the migrations / ")
    assert nature == OPEN and last == restore.MESSAGES["target_changed"]
    assert len(limit) == isinstance(error, subprocess.TimeoutExpired)
    assert "sentinel" not in "".join([named, *limit])


def _refusals(path: Path):
    """The first words of every RuntimeError an upgrade in ``path`` can end with."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    revision = next(
        (
            node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and getattr(node.targets[0], "id", None) == "revision"
            and isinstance(node.value, ast.Constant)
        ),
        "",
    )
    skipped = {
        id(inner)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and "downgrade" in node.name
        for inner in ast.walk(node)
    }
    for node in ast.walk(tree):
        if not isinstance(node, ast.Raise) or id(node) in skipped:
            continue
        if not isinstance(node.exc, ast.Call) or not node.exc.args:
            continue
        name, message = getattr(node.exc.func, "id", ""), node.exc.args[0]
        if isinstance(message, ast.BinOp):
            message = message.left
        if name not in ("RuntimeError", "CommandError"):
            continue
        parts = message.values if isinstance(message, ast.JoinedStr) else [message]
        text = ""
        for part in parts:
            if isinstance(part, ast.Constant):
                text += str(part.value)
            else:
                field = ast.unparse(part.value)
                known = {
                    "revision": revision,
                    "_PENDING": "derived_day_pending",
                    "pending": "5",
                    "_ISOLATION_REFUSAL[0]": f"{revision} runs under read committed only (",
                }
                text += known.get(field, "x")
        if not re.search("downgrad|online|offline", text):
            yield name, text


def test_every_refusal_of_an_upgrade_has_a_name():
    found = 0
    for path in [
        *sorted((ROOT / "migrations").rglob("*.py")),
        ROOT / "app/db/migration_lock.py",
    ]:
        for name, text in _refusals(path):
            errors = causes.StepErrors("migrate")
            # A CommandError ends in Alembic's own message instead of a traceback; the next test
            # shows the form of that line.
            command_error = name == "CommandError"
            start = "ERROR [alembic.util.messaging] " if command_error else f"{name}: "
            errors.add(f"{start}{text}".encode())
            assert errors.cause is not None, (path.name, text)
            found += 1
    assert found >= 30


@pytest.mark.parametrize("stamps", [["20991231_9999"], ["20261120_a009", "20261116_0041"]])
def test_a_stamp_the_real_alembic_refuses_has_a_name(tmp_path, stamps):
    path = tmp_path / "stamps.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
        conn.executemany("INSERT INTO alembic_version VALUES (?)", [(item,) for item in stamps])
    errors = causes.StepErrors("migrate")
    with line_sink(errors.add) as sink:
        refused = subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            env=os.environ | {"DATABASE_URL": f"sqlite:///{path}", "APP_ENV": "test"},
            stdout=subprocess.DEVNULL,
            stderr=sink,
            timeout=120,
        )
    named, nature = errors.explained(refused.returncode).lines
    assert named.startswith("Migration, exit 255: the revision stamp of the backup cannot be used")
    assert nature == FINAL


# --- A time limit is not a damaged backup --------------------------------------------------


def _late(_statement):
    raise limits.StepTimeout(limits.step_limit("snapshot"))


@pytest.mark.parametrize("paired", [True, False])
@pytest.mark.parametrize("short", [True, False])
def test_row_counts_past_their_limit_have_their_own_reason(drill, capsys, paired, short):
    def query(statement):
        if short:
            raise subprocess.TimeoutExpired("sentinel", 30)
        _late(statement)

    def perform(target, backup, args, summary):
        restore.check_snapshot(query, {"tables": [], "alembic_heads": []} if paired else None)

    code, record = drill(perform)
    assert (code, record["result"], record["reason"]) == (1, "failed", "counts_timeout")
    lines = capsys.readouterr().err.splitlines()
    assert "Time limit reached: " in lines[0] and lines[-1] == restore.MESSAGES["counts_timeout"]


@pytest.mark.parametrize(
    ("paired", "reason"), [(True, "inventory_invalid"), (False, "counts_failed")]
)
def test_other_failures_of_the_row_counts_keep_their_reasons(paired, reason):
    with pytest.raises(RecoveryError, match=reason):
        restore.check_snapshot(lambda _: "[]", {"tables": []} if paired else None)


def test_slow_inventory_decryption_and_slow_listing_are_not_an_invalid_inventory(monkeypatch):
    @contextmanager
    def opened():
        with tempfile.TemporaryFile() as stream:
            stream.write(b"synthetic")
            stream.seek(0)
            yield stream

    @contextmanager
    def hung(*_):
        raise limits.StepTimeout(limits.step_limit("decrypt"))
        yield

    monkeypatch.setattr(restore, "_plaintext", hung)
    with opened() as stream, pytest.raises(RecoveryError, match="decrypt_failed"):
        restore.checked_inventory(SimpleNamespace(open_inventory=lambda: stream), None)

    def listing(*_, **__):
        raise limits.StepTimeout(limits.step_limit("helper"))

    with pytest.raises(RecoveryError, match="restore_failed"):
        restore.Target.restore(SimpleNamespace(exec=listing), None, None, {})


def test_every_reason_is_published_and_has_a_message():
    assert set(restore.MESSAGES) <= set(status.REASONS)
    assert "counts_timeout" in status.REASONS and "counts_timeout" in restore.MESSAGES


# --- Live comparison -----------------------------------------------------------------------

IDENTITY = "server identity could not be verified: "
ONE_GIB = limits.step_limit("compare", limits.GIB)  # 900 + 60 s


def compared(monkeypatch, capsys, psql, *, private=True, limit=ONE_GIB, started=True):
    """The last line `compare_live` prints when psql behaves as given."""
    connection = {"host": "db.example", "port": 5432, "database": "health"}
    raw = json.dumps(connection | {"user": "observer", "password": "sentinel"}).encode()

    @contextmanager
    def opened(*_, **__):
        if not private:
            raise ValueError("private file required, sentinel")
        with tempfile.TemporaryFile() as stream:
            stream.write(raw)
            stream.seek(0)
            yield stream

    monkeypatch.setattr(restore, "_regular", opened)
    monkeypatch.setattr(restore.subprocess, "run", psql)
    target = SimpleNamespace(identity=("2000", "health", "1"))
    summary = restore.Summary(snapshot=([], []))
    restore.compare_live(ROOT / "compare.json", target, summary, limit)
    *before, line = capsys.readouterr().out.splitlines()
    # Nothing is counted without a usable connection file and a home directory.
    counting = [text.split(" for at most ")[0] for text in before]
    assert counting == ["Counting the live rows"] * (private and started)
    assert "sentinel" not in "".join(before) + line
    return line


@pytest.mark.parametrize(
    ("code", "stdout", "stderr", "seconds", "expected"),
    [
        (3, b"", b"psql:<stdin>:21: ERROR:  57014\n", 960.2, "the live row counts did not finish"),
        (3, b"", b"psql:<stdin>:21: HATA:  57014\n", 960.2, "the live row counts did not finish"),
        (3, b"", b"psql:<stdin>:21: ERROR:  57014\n", 15.2, "the server cancelled a query"),
        (3, b"", b"psql:<stdin>:21: ERROR:  55P03\n", 3.1, "a table stayed locked for 3 s"),
        (3, b"", b"psql:<stdin>:4: ERROR:  42501\n", 0.1, IDENTITY + "the login may not run "),
        (3, b"[]\n", b"psql:<stdin>:4: ERROR:  42501\n", 0.1, "the login may not read every "),
        (2, b"[]\n", b"psql:<stdin>:21: FATAL:  57P01\n", 9.0, "the connection to the server "),
        (
            2,
            b"",
            b'psql: error: connection to server at "sentinel" failed\n',
            0.1,
            "the connection",
        ),
        (
            2,
            b"",
            b'psql: error: root certificate file "/sentinel/root.crt" does not exist\n',
            0.1,
            IDENTITY + "its certificate was not accepted",
        ),
        (
            2,
            b"",
            b'psql: error: connection to server at "sentinel" failed: could not read root '
            b'certificate file "/sentinel/root.crt": no certificate or crl found\n',
            0.1,
            IDENTITY + "its certificate was not accepted",
        ),
        (
            2,
            b"",
            b'psql: error: connection to server at "sentinel" failed: HATA:  sentinel '
            b'"client_connection_check_interval"\n',
            0.1,
            "the server does not know client_connection_check_interval",
        ),
        (3, b"[]\n", b"psql:<stdin>:21: ERROR:  XX001\n", 0.1, causes.UNKNOWN.english),
        (None, b"", b"sentinel", 975.0, "the live row counts did not finish in 960 s"),
    ],
)
def test_live_comparison_names_why_it_gave_no_result(
    monkeypatch, capsys, code, stdout, stderr, seconds, expected
):
    clock = [0.0]

    def psql(argv, **kwargs):
        clock[0] += seconds
        assert "VERBOSITY=sqlstate" in argv  # no message text at all, only its code
        assert "statement_timeout=960000 " in kwargs["env"]["PGOPTIONS"]
        assert "lock_timeout=3000 " in kwargs["env"]["PGOPTIONS"]
        # Without it the live server would count on for nobody after an interruption.
        assert "-c client_connection_check_interval=10000 " in kwargs["env"]["PGOPTIONS"]
        if code is None:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"], stderr)
        raise subprocess.CalledProcessError(code, argv, stdout, stderr)

    monkeypatch.setattr(restore, "monotonic", lambda: clock[0])
    line = compared(monkeypatch, capsys, psql)
    assert line.startswith("Live comparison unavailable: " + expected)
    assert " / Canlı karşılaştırma yapılamadı: " in line
    assert ("--time-limit-factor" in line) == ("did not finish" in expected)


@pytest.mark.parametrize(
    ("access", "expected"),
    [
        (b"same-server", IDENTITY + "it is the restored copy itself"),
        (b"privileged", "access is not read-only: the login holds "),
        (b"writable", "access is not read-only: the login may change a table"),
        (b"sentinel", "the server's answer could not be read"),
    ],
)
def test_live_comparison_names_the_refused_identity_or_access(
    monkeypatch, capsys, access, expected
):
    def psql(argv, **_):
        return subprocess.CompletedProcess(argv, 0, b'["1000", "health", "1"]\n' + access + b"\n")

    assert expected in compared(monkeypatch, capsys, psql)


@pytest.mark.parametrize(
    "answer",
    [
        b"",
        b"[]\nallowed\n[]\n",
        b"{}\nallowed\n[]\n",
        b"7\nallowed\n[]\n",
        b"sentinel\nallowed\n[]\n",
        b'["1000"]\nallowed\n',
        b'["1000"]\nallowed\nsentinel\n',
        b'["1000"]\nallowed\n7\n',
        b'["1000"]\nallowed\n' + b"[" * 100_000,
        b'["1000"]\nallowed\n[' + b"0," * 4096 + b"0]",
    ],
)
def test_live_comparison_names_an_answer_it_cannot_read(monkeypatch, capsys, answer):
    line = compared(
        monkeypatch, capsys, lambda argv, **_: subprocess.CompletedProcess(argv, 0, answer)
    )
    assert "the server's answer could not be read" in line


def test_live_comparison_without_a_home_directory_misses_the_certificate(monkeypatch, capsys):
    def home():
        raise RuntimeError("sentinel")

    monkeypatch.setattr(restore.Path, "home", home)
    line = compared(monkeypatch, capsys, None, started=False)
    assert IDENTITY + "its certificate was not accepted, or the CA certificate is missing" in line


def test_no_exception_leaves_the_live_comparison(monkeypatch, capsys):
    def surprising(*_, **__):
        raise RuntimeError("sentinel")

    assert causes.UNKNOWN.english in compared(monkeypatch, capsys, surprising)


def test_live_comparison_names_an_unusable_file_and_a_missing_psql(monkeypatch, capsys):
    def missing(*_, **__):
        raise FileNotFoundError(2, "sentinel", "psql")

    assert "the connection file could not be used" in compared(
        monkeypatch, capsys, missing, private=False
    )
    assert "psql could not be started on this machine" in compared(monkeypatch, capsys, missing)


def test_the_limit_of_the_live_comparison_grows_with_size_and_factor_and_stays_finite(
    monkeypatch, capsys
):
    seen = []

    def psql(argv, **kwargs):
        milliseconds = re.search(r"statement_timeout=(\d+) ", kwargs["env"]["PGOPTIONS"])
        seen.append((int(milliseconds[1]) // 1000, kwargs["timeout"]))
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    for capacity in (
        restore.Capacity(1, 30 * limits.GIB),
        restore.Capacity(1, 30 * limits.GIB, 3),
        restore.Capacity(1, restore.MAX_DATABASE, limits.MAX_FACTOR),
    ):
        compared(monkeypatch, capsys, psql, limit=capacity.limit("compare"))
    # The process outlasts the server's own limit, so that the server ends its query itself.
    top = limits.MAX_SECONDS
    assert seen == [(2700, 2715), (8100, 8115), (top, top + 15)]
    assert (top + 15) * 1000 < 2**31


def test_the_live_comparison_runs_after_a_finished_drill_is_recorded(drill, monkeypatch, capsys):
    clock = [0.0]
    seen = []

    def perform(target, backup, args, summary):
        target.identity = ("2000", "health", "1")
        summary.inventory = {
            "source_system_identifier": "1000",
            "source_database_name": "health",
            "backup_created_at": "2031-01-02T03:04:05Z",
            "tables": [],
        }
        summary.snapshot = ([], ["rev_fixture"])
        summary.compare_limit = ONE_GIB
        clock[0] += 100

    def compare(path, target, summary, limit):
        # What an end without warning, a kill for example, would leave behind.
        directory = Path(target.attempt.plan.status_dir)
        record = status.read_recovery_drill(directory / status.DRILL_FILE)
        seen.append((path, limit, record["kinds"]["backup_restore"]["last_attempt"]["result"]))
        assert not status.drill_is_active(directory) and not target.attempt.journals.ids()
        assert "Restored, content verified" in capsys.readouterr().out
        clock[0] += 50
        raise endings[len(seen) - 1]

    monkeypatch.setattr(restore, "monotonic", lambda: clock[0])
    monkeypatch.setattr(restore, "compare_live", compare)
    endings = [restore.Interrupted(), OSError("sentinel")]
    for _ in endings:
        code, record = drill(perform, "--compare-live", "/compare.json")
        assert (code, record["result"], record["reason"]) == (0, "passed", None)
        # The comparison is no part of the drill, so neither is its time.
        assert record["duration_seconds"] == 100
        output = capsys.readouterr()
        assert "Live comparison / Canlı karşılaştırma: 50 s" in output.out
        assert "sentinel" not in output.out + output.err
    assert seen == [(Path("/compare.json"), ONE_GIB, "passed")] * 2


def test_a_failed_drill_is_not_compared(drill, monkeypatch):
    def perform(target, backup, args, summary):
        summary.compare_limit = ONE_GIB
        raise RecoveryError("verify_failed")

    monkeypatch.setattr(restore, "compare_live", lambda *_: pytest.fail("compared"))
    code, record = drill(perform, "--compare-live", "/compare.json")
    assert (code, record["reason"]) == (1, "verify_failed")


def test_an_interrupted_live_comparison_says_that_the_drill_stands(monkeypatch, capsys):
    def interrupted(*_, **__):
        raise restore.Interrupted()

    line = compared(monkeypatch, capsys, interrupted)
    assert "it was interrupted; the result of the drill stands" in line


def test_the_live_comparison_first_says_how_long_it_may_take(monkeypatch, capsys):
    seen = []

    def psql(argv, **_):
        text = capsys.readouterr().out
        seen.append(text)
        print(text, end="")  # for the check in `compared`
        raise FileNotFoundError(2, "sentinel")

    compared(monkeypatch, capsys, psql)
    assert seen == [
        "Counting the live rows for at most 975 s; the result of the drill is recorded / "
        "Canlı satırlar sayılıyor, en çok 975 saniye; tatbikatın sonucu kaydedildi\n"
    ]


def test_the_drill_passes_the_limit_of_its_size_to_the_live_comparison(monkeypatch):
    monkeypatch.setattr(restore, "checked_inventory", lambda *_: None)
    capacity = restore.Capacity(1, 30 * limits.GIB, 2)
    monkeypatch.setattr(restore, "capacity_for", lambda *_: capacity)
    for name in ("host_space", "docker_space", "spool_dump", "verify_core"):
        monkeypatch.setattr(restore, name, lambda *_: 0)
    monkeypatch.setattr(restore, "check_snapshot", lambda *_: ([], []))
    monkeypatch.setattr(restore, "inventory_plugin_companion", lambda _: False)

    @contextmanager
    def spool(*_, **__):
        yield None

    monkeypatch.setattr(restore, "_spool_file", spool)
    nothing = SimpleNamespace(
        attempt=None,
        identity=None,
        sql=lambda *_, **__: "f",
    )
    for name in ("allocate", "disk_space", "start", "restore", "analyze"):
        setattr(nothing, name, lambda *_, **__: None)
    args = SimpleNamespace(
        legacy_database_bytes=0,
        time_limit_factor=2,
        paths=SimpleNamespace(spool=None),
        plugins_present=False,
        no_plugins=True,
        compare_live=ROOT / "compare.json",
    )
    summary = restore.Summary()
    restore._perform(nothing, None, args, summary)
    assert summary.compare_limit == limits.StepLimit("compare", 2 * 2700)
