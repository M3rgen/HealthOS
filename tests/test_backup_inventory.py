"""The checked producer emits an optional same-snapshot companion with strict v1 bytes."""

import base64
import hashlib
import io
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from support.backup_scripts import (
    BASH,
    DUMP,
    PROCESS_GUARD,
    ROOT,
    backup_env_file,
    backup_process,
    old_dumps,
    partials,
    run,
    snapshot_topology,
    status,
    wait_for,
    write_key,
)
from support.backup_scripts import fake_age as fake_age
from support.backup_scripts import fixed_age as fixed_age
from support.backup_scripts import sandbox as sandbox

from scripts import backup_files, recovery_limits

GOLDEN = (
    (
        '{"alembic_heads":["20261203_0055","branch_b"],"backup_created_at":"2026-10-25T03:30:00Z",'
        '"dump_bytes":21,"dump_sha256":"DIGEST","schema_version":1,"source_database_bytes":8192,'
        '"source_database_name":"health","source_system_identifier":"9223372036854775808",'
        '"tables":[{"kind":"r","name":"ç\\"atı","rows":1,"schema":"plugin"},'
        '{"kind":"r","name":"alembic_version","rows":2,"schema":"public"},'
        '{"kind":"r","name":"manual_measurements","rows":0,"schema":"public"},'
        '{"kind":"r","name":"ç\\"atı","rows":3,"schema":"public"}]}\n'
    )
    .replace("DIGEST", hashlib.sha256(DUMP).hexdigest())
    .encode()
)

# The 0.3.0 producer, before inventories, as an installed unit may still run it.
PRE_INVENTORY = Path(__file__).parent / "fixtures" / "pre_inventory_producer"
PRE_INVENTORY_SHA256 = {
    "backup.sh": "bf7513f1df893d55c951978e09966ebce63fcf49ec6bc836dd42e0cb82b727a5",
    "backup_env.sh": "a6af2874e435672b2071be9e28e37820314cba371f466fb2da79f26b7325ee9f",
    "backup_files.py": "bb1f54a864da42a735f097589a16cd4c1e7514cd3e6734641623b321c2f0764f",
    "write_backup_status.py": "92c8fe6e9dd5d383e063c334f83c8061f4d4c33399bdc3dbe30d0ef3de3de2d9",
}

DOCKER_SHIM = r"""
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
fault = os.environ.get("INVENTORY_FAULT")
with open(os.environ["FAKE_DOCKER_LOG"], "a") as log:
    print(json.dumps(args), file=log)
model, inspect = json.loads(os.environ["FAKE_TOPOLOGY"])
cid = inspect[0]["Id"]

if args[:1] == ["compose"]:
    if "config" in args:
        if fault == "unsupported":
            sys.exit(1)
        if fault == "contradictory":
            model["services"]["backup"]["environment"]["PGHOST"] = "elsewhere"
        print(json.dumps(model))
    elif "ps" in args:
        print(cid)
    elif "backup" in args and "run" in args:
        sys.stdout.buffer.write(b"PGDMP-synthetic-dump\n")
    else:
        sys.exit(2)
elif args[:1] == ["inspect"]:
    assert args[-1] == cid
    print(json.dumps(inspect))
elif args[:2] == ["exec", "-i"]:
    assert args[4] == cid and "-h" in args
    assert args[args.index("-h") + 1] == "/var/run/postgresql"
    if "pg_dump" in args:
        snap = args[args.index("--snapshot") + 1]
        assert snap == "00000003-0000001B-1"
        assert "--format=custom" in args and "--compress=9" in args
        assert "timeout" not in args and not any("timeout" in arg for arg in args)
        if fault == "expired":
            print(f'pg_dump: error: query failed: ERROR:  invalid snapshot identifier: "{snap}"',
                  file=sys.stderr)
            print(f"pg_dump: detail: Query was: SET TRANSACTION SNAPSHOT '{snap}'", file=sys.stderr)
            sys.exit(1)
        if fault in ("dump", "short", "empty"):
            sys.stdout.buffer.write({"dump": b"PGDMP-incomplete", "short": b"PGDMP",
                                      "empty": b""}[fault])
            sys.exit(fault == "dump")
        sys.stdout.buffer.write(b"PGDMP-synthetic-dump\n")
    else:
        assert "psql" in args and "ON_ERROR_STOP=1" in args and "-0" in args

        def record(value):
            sys.stdout.write(str(value) + "\0")
            sys.stdout.flush()

        relations = [
            ("public", "manual_measurements", 200, 0), ("public", 'ç"atı', 201, 3),
            ("plugin", 'ç"atı', 202, 1), ("public", "alembic_version", 203, 2),
        ]
        sql = ""
        for line in sys.stdin:
            sql += line
            if not line.rstrip().endswith(";"):
                continue
            if "pg_export_snapshot" in sql:
                record("wrong" if fault == "token" else "00000003-0000001B-1")
            elif "pg_control_system" in sql:
                directory = Path(os.environ["BACKUP_HOST_DIR"])
                report = json.loads((directory / "last-backup-status.json").read_text())
                assert report["result"] == "success" and Path(report["file"]).is_file()
                if fault == "paused-query":
                    import time
                    Path(os.environ["FAKE_PAUSED_QUERY"]).touch()
                    while True:
                        time.sleep(0.02)
                if fault == "exporter":
                    sys.exit(1)
                record(json.dumps({
                    "source_system_identifier": "9223372036854775808",
                    "source_database_name": "other" if fault == "identity" else "health",
                    "source_database_bytes": 8192,
                }))
            elif "pg_tablespace" in sql:
                record("t")
            elif "pg_class" in sql:
                # Real psql emits literal LF separators between composite JSON rows.
                record(json.dumps([
                    dict(schema=s, name=n, oid=o, filenode=o+100, kind="r",
                         supported=fault != "unlogged")
                    for s, n, o, _ in relations
                ], indent=2))
            elif "LOCK TABLE ONLY" in sql or "SELECT count(*) FROM ONLY" in sql:
                for schema, name, oid, rows in relations:
                    qualified = '"' + schema + '"."' + name.replace('"', '""') + '"'
                    if qualified in sql:
                        if "LOCK TABLE" in sql:
                            assert "NOWAIT" in sql
                            record(f"{oid}|{oid + (101 if fault == 'rewritten' else 100)}")
                        else:
                            record(rows)
                        break
                else:
                    sys.exit(4)
            elif "version_num" in sql:
                record('["branch_b","20261203_0055"]')
            elif "COMMIT;" in sql:
                record("t")
                if fault == "commit":
                    sys.exit(1)
            else:
                sys.exit(3)
            sql = ""
else:
    sys.exit(2)
"""

CRYPTO_SHIM = r"""
import base64
import json
import os
import sys
from pathlib import Path

raw = sys.stdin.buffer.read()
inventory = raw.startswith(b"{")
fault = os.environ.get("INVENTORY_FAULT")
with open(os.environ["FAKE_CRYPTO_LOG"], "a") as log:
    print(json.dumps(sys.argv[1:]), file=log)
if inventory and fault in ("unwritable", "race"):
    (dump,) = Path(os.environ["BACKUP_HOST_DIR"]).glob("health-*.dump.age")
    sidecar = dump.with_name("inventory-" + dump.name + ".json.age")
    if fault == "unwritable":
        sidecar.mkdir()
    else:
        sidecar.write_bytes(b"other run's inventory")
if fault == ("inventory-encryption" if inventory else "dump-encryption"):
    sys.exit(1)
if not (inventory and fault == "empty-inventory"):
    sys.stdout.buffer.write(b"ciphertext-header\n" + base64.b64encode(raw) + b"\n")
"""


@pytest.fixture
def inventory_env(fixed_age, tmp_path):
    bin_dir = Path(fixed_age["PATH"].split(os.pathsep)[0])
    docker = bin_dir / "docker"
    docker.rename(bin_dir / "restore-docker")
    for path, code in [(docker, DOCKER_SHIM), (bin_dir / "age", CRYPTO_SHIM)]:
        path.write_text(f"#!{sys.executable}\n{code}")
        path.chmod(0o755)
    return {
        **fixed_age,
        "BACKUP_MIN_FREE_MB": "0",
        "FAKE_TOPOLOGY": json.dumps(snapshot_topology()),
        "FAKE_CRYPTO_LOG": str(tmp_path / "crypto.log"),
    }


def _plaintext(path):
    header, data = path.read_bytes().split(b"\n", 1)
    assert header == b"ciphertext-header"
    return base64.b64decode(data)


def test_v1_pair_and_database_identity(inventory_env):
    result = run("backup.sh", inventory_env)
    assert result.returncode == 0, result.stderr
    dump = Path(result.stdout.strip())
    sidecar = backup_files.inventory_path(dump)
    assert _plaintext(sidecar) == GOLDEN
    assert _plaintext(dump) == DUMP
    doc = backup_files.read_inventory(io.BytesIO(GOLDEN))
    backup_files.verify_dump(io.BytesIO(DUMP), doc)
    for wrong in (DUMP[:-1], DUMP + b"x", DUMP[:-1] + b"x"):
        with pytest.raises(ValueError, match="dump does not match"):
            backup_files.verify_dump(io.BytesIO(wrong), doc)
    for path in (dump, sidecar):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    args = [
        json.loads(line) for line in Path(inventory_env["FAKE_CRYPTO_LOG"]).read_text().splitlines()
    ]
    assert args == [["--encrypt", "--recipient", "synthetic-public-recipient"]] * 2
    assert not partials(dump.parent)
    assert status(inventory_env)["file"] == str(dump)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (b'"schema_version":1', b'"schema_version":1,"schema_version":1'),
        (b'"schema_version":1', b'"schema_version":2'),
        (b'"schema_version":1', b'"schema_version":true'),
        (b'"schema_version":1', b'"unknown":1'),
        (b'"schema_version":1', b'"schema_version":1,"installation_id":"invented"'),
        (b'"rows":1', b'"rows":1,"rows":1'),
        (b'"rows":1', b'"rows":1,"other":"x"'),
        (b'"rows":1', b'"rows":null'),
        (b'"rows":1', b'"rows":NaN'),
        (b'"rows":1', b'"rows":-1'),
        (b'"rows":1', b'"rows":9223372036854775808'),
        (b'"rows":1', b'"rows":1.0'),
        (b'"rows":0', b'"rows":false'),
        (b'"dump_bytes":21', b'"dump_bytes":0'),
        (b'"dump_bytes":21', b'"dump_bytes":1e1000'),
        (b"9223372036854775808", b"18446744073709551616"),
        (b"9223372036854775808", b"09223372036854775808"),
        (b"2026-10-25T03:30:00Z", b"2026-02-29T03:30:00Z"),
        (b"2026-10-25T03:30:00Z", b"2026-10-25T03:30:00+00:00"),
        (b'"branch_b"', b'"20261203_0055"'),
        (b'"branch_b"', b'"bad space"'),
        (b'"plugin"', b'"pg_catalog"'),
        (b'"plugin"', b'"plugin\\u0000"'),
        (b'"plugin"', b'"' + b"a" * 64 + b'"'),
        (b'"plugin"', b'"\xff"'),
        (b'"plugin"', b'"\\udfff"'),
        (b'"public"', b'"other"'),
        (b'"kind":"r","name":"alembic', b'"kind":"p","name":"alembic'),
        (b"]}", b"]}{}"),
    ],
)
def test_strict_inventory_fields(old, new):
    assert old in GOLDEN
    with pytest.raises(ValueError):
        backup_files.read_inventory(io.BytesIO(GOLDEN.replace(old, new)))


def test_inventory_document_and_relation_bounds():
    doc = json.loads(GOLDEN)
    table = doc["tables"][0].copy()
    for tables in (
        [table, *doc["tables"]],
        [{**table, "name": f"t{index:04}"} for index in range(4097)],
    ):
        with pytest.raises(ValueError):
            backup_files.read_inventory(io.BytesIO(json.dumps({**doc, "tables": tables}).encode()))
    with pytest.raises(ValueError, match="byte limit"):
        backup_files.read_inventory(io.BytesIO(GOLDEN + b" " * backup_files.INVENTORY_LIMIT))


@pytest.mark.parametrize(
    "fault",
    [
        "unsupported",
        "contradictory",
        "unlogged",
        "token",
        "expired",
        "identity",
        "rewritten",
        "exporter",
        "commit",
        "inventory-encryption",
        "empty-inventory",
        "unwritable",
        "race",
    ],
)
def test_inventory_fault_keeps_published_dump(inventory_env, fault):
    result = run("backup.sh", {**inventory_env, "INVENTORY_FAULT": fault})
    assert result.returncode == 0, result.stderr
    assert result.stderr.count("inventory unavailable") == 1
    dump = Path(result.stdout.strip())
    sidecar = backup_files.inventory_path(dump)
    assert not sidecar.exists()
    original = dump.parent / "health-20261025T033000Z.dump.age"
    foreign = backup_files.inventory_path(original)
    if fault in ("race", "unwritable"):
        assert dump != original and not original.exists()
        if fault == "race":
            assert foreign.read_bytes() == b"other run's inventory"
        else:
            assert foreign.is_dir()
    assert status(inventory_env)["file"] == str(dump)
    assert _plaintext(dump) == DUMP

    assert not partials(dump.parent)
    assert status(inventory_env)["result"] == "success"
    calls = [
        json.loads(line) for line in Path(inventory_env["FAKE_DOCKER_LOG"]).read_text().splitlines()
    ]
    ordinary = [call for call in calls if "run" in call]
    if fault in ("unsupported", "contradictory", "token", "expired"):
        assert ordinary == [["compose", "--profile", "backup", "run", "--rm", "-T", "backup"]]
    else:
        assert not ordinary


def test_pinned_backup_refuses_a_different_container_without_fallback(inventory_env):
    env = {**inventory_env, "HEALTHOS_RECOVERY_POSTGRES_ID": "f" * 64}
    result = run("backup.sh", env, "--pinned-handoff")
    assert result.returncode == 1
    assert "verified snapshot required" in result.stderr
    docker = Path(env["FAKE_DOCKER_LOG"]).read_text()
    assert '"exec"' not in docker and '"run"' not in docker
    backups = Path(env["BACKUP_HOST_DIR"])
    assert not list(backups.glob("health-*.dump.*"))
    assert not partials(backups)


@pytest.mark.parametrize("fault", ["dump", "short", "empty", "dump-encryption"])
def test_failed_snapshot_dump_is_not_published_or_retried(inventory_env, fault):
    result = run("backup.sh", {**inventory_env, "INVENTORY_FAULT": fault})
    assert result.returncode == 1 and not result.stdout
    assert status(inventory_env)["result"] == "failure"
    directory = Path(inventory_env["BACKUP_HOST_DIR"])
    assert not list(directory.glob("*.dump.age")) and not partials(directory)
    assert '"run"' not in Path(inventory_env["FAKE_DOCKER_LOG"]).read_text()


def test_stopping_during_inventory_keeps_dump_and_success_status(inventory_env, tmp_path):
    ready = tmp_path / "inventory-query"
    env = {**inventory_env, "INVENTORY_FAULT": "paused-query", "FAKE_PAUSED_QUERY": str(ready)}
    with backup_process(env) as process:
        wait_for(ready)
        report = status(env)
        dump = Path(report["file"])
        assert report["result"] == "success" and _plaintext(dump) == DUMP
        os.killpg(process.pid, signal.SIGTERM)
        _, stderr = process.communicate(timeout=PROCESS_GUARD)
        assert process.returncode == 143, stderr
    assert status(env) == report
    assert _plaintext(dump) == DUMP
    assert not backup_files.inventory_path(dump).exists()
    assert not partials(dump.parent)


# Runs the shipped producer, but delivers a stop at the one point where an exception leaves Popen's
# wait lock held: after the non-blocking acquire, before the `try` that releases it.
STOP_AT_WAIT_LOCK = r"""
import os
import signal
import subprocess
import sys

CASE, SCRIPTS = {case!r}, {scripts!r}
args = sys.argv[1:]
if os.path.basename(args[0]) != "backup_files.py" or args[1] != "create":
    os.execv(sys.executable, [sys.executable, *args])
sys.path.insert(0, SCRIPTS)
import backup_files

TERM = [signal.SIGTERM]
armed = CASE == "first"
start, cancel = subprocess.Popen.__init__, backup_files._cancel


class Lock:
    def __init__(self, lock):
        self.lock = lock

    def acquire(self, blocking=True):
        global armed
        taken = self.lock.acquire(blocking)
        if armed and taken and not blocking:
            armed = False
            open({hit!r}, "w").close()
            os.kill(os.getpid(), signal.SIGTERM)
            signal.pthread_sigmask(signal.SIG_UNBLOCK, TERM)
        return taken

    def release(self):
        self.lock.release()

    def __enter__(self):
        self.lock.acquire()

    def __exit__(self, *exc):
        self.lock.release()


def popen(process, command, *rest, **options):
    start(process, command, *rest, **options)
    if "psql" in command:
        process._waitpid_lock = Lock(process._waitpid_lock)


def first_stop(signum, frame):
    global armed
    if CASE == "second" and not armed:
        armed = True
        # Hold back the stop backup.sh passes on, so that it lands at the lock as well.
        signal.pthread_sigmask(signal.SIG_BLOCK, TERM)
    cancel(signum, frame)


subprocess.Popen.__init__ = popen
backup_files._cancel = first_stop
# A first stop needs the timer; a second one must not get as far as needing it.
backup_files.CLEANUP_TIMEOUT = 1 if CASE == "first" else 3600
sys.exit(backup_files.main(args[1:]))
"""


@pytest.mark.parametrize("case", ["second", "first"])
def test_a_stop_at_the_wait_lock_does_not_hang_the_producer(inventory_env, tmp_path, case):
    """Without the guard in _cancel the producer waits forever for a lock it holds itself."""
    ready, hit, python = tmp_path / "inventory-query", tmp_path / "hit", tmp_path / "python"
    code = STOP_AT_WAIT_LOCK.format(case=case, scripts=str(ROOT / "scripts"), hit=str(hit))
    python.write_text(f"#!{sys.executable}\n{code}")
    python.chmod(0o755)
    env = {**inventory_env, "BACKUP_PYTHON": str(python)}
    if case == "second":
        env.update(INVENTORY_FAULT="paused-query", FAKE_PAUSED_QUERY=str(ready))
    with backup_process(env) as process:
        if case == "second":
            wait_for(ready)
            os.killpg(process.pid, signal.SIGTERM)
        try:
            # Ends with the producer, which holds stderr, not with the shell.
            stdout, stderr = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            raise
    assert hit.exists(), stderr
    # A stop that reaches only the producer costs the inventory; the shell finishes the backup.
    assert process.returncode == (143 if case == "second" else 0), stderr
    report = status(env)
    dump = Path(report["file"])
    assert report["result"] == "success" and _plaintext(dump) == DUMP
    assert stdout.strip() == ("" if case == "second" else str(dump))
    assert not backup_files.inventory_path(dump).exists()
    assert not partials(dump.parent)


@pytest.mark.parametrize("fallback", [False, True])
def test_child_environments_have_only_required_credentials(inventory_env, tmp_path, fallback):
    ledger = tmp_path / "children"
    binaries = Path(inventory_env["PATH"].split(os.pathsep)[0])
    for name in (
        "awk",
        "base64",
        "cat",
        "chmod",
        "cut",
        "dirname",
        "grep",
        "id",
        "ls",
        "mkdir",
        "mktemp",
        "mv",
        "python3",
        "rm",
        "sed",
        "tr",
        "wc",
    ):
        (binaries / name).symlink_to(shutil.which(name))
    credentials = tmp_path / "credential-copy"
    credentials.mkdir()
    (credentials / "healthos.env").write_text("POSTGRES_PASSWORD=fixture\n")
    env = {
        **inventory_env,
        "FAKE_CHILD_LEDGER": str(ledger),
        "CREDENTIALS_DIRECTORY": str(credentials),
        "POSTGRES_PASSWORD": "db-credential-marker",
        "APP_UI_TOKEN": "app-credential-marker",
        "OTHER_ACCESS_TOKEN": "other-credential-marker",
        "INVENTORY_FAULT": "unsupported" if fallback else "",
    }
    result = run("backup.sh", env)
    assert result.returncode == 0, result.stderr
    entries = [json.loads(line) for line in ledger.read_text().splitlines()]
    assert entries
    for tool, args, markers in entries:
        resolves_compose = tool == "docker" and args[0] == "compose"
        assert markers == (
            ["APP_UI_TOKEN", "OTHER_ACCESS_TOKEN", "POSTGRES_PASSWORD"] if resolves_compose else []
        ), (tool, args, markers)
    tools = [tool for tool, _, _ in entries]
    assert tools.count("age") == (1 if fallback else 2)
    assert any(
        "write_backup_status.py" in args[0] for tool, args, _ in entries if tool == "python3"
    )
    controlled = [args[0] for tool, args, markers in entries if tool == "docker" and not markers]
    assert controlled == ([] if fallback else ["inspect", "exec", "exec"])


def test_inventory_storage_error_preserves_dump(tmp_path, monkeypatch, capsys):
    dump = tmp_path / "health-fixed.dump.age"
    partial = backup_files.create_partial(dump)
    partial.write_bytes(b"encrypted archive")

    def deny_storage(path):
        assert path == backup_files.inventory_path(dump)
        raise PermissionError("synthetic filesystem error")

    monkeypatch.setattr(backup_files, "create_partial", deny_storage)
    assert backup_files.publish(partial, dump) == dump
    env = backup_files.BackupEnvironment({}, {}, {})
    assert backup_files._finish_inventory(dump, [], GOLDEN, env) == dump
    captured = capsys.readouterr()
    assert not captured.out
    assert captured.err == f"{backup_files.UNAVAILABLE_NOTICE}\n"
    assert dump.read_bytes() == b"encrypted archive"
    assert list(tmp_path.iterdir()) == [dump]


GIB = 1024**3


class _Source:
    """Answers the inventory queries of a database of one size; the counts take their time."""

    def __init__(self, monkeypatch, size, counting):
        self.size, self.counting, self.now = size, counting, 0.0
        monkeypatch.setattr(backup_files, "monotonic", lambda: self.now)

    def query(self, sql, deadline):
        if "SELECT count(*) FROM ONLY" in sql:
            self.now += self.counting
            answer = b"5"
        elif "LOCK TABLE" in sql:
            answer = b"1|2"
        elif "pg_class" in sql:
            table = {"schema": "public", "oid": 1, "filenode": 2, "kind": "r", "supported": True}
            names = ("alembic_version", "manual_measurements")
            answer = json.dumps([{**table, "name": name} for name in names]).encode()
        elif "pg_control_system" in sql:
            source = {"source_system_identifier": "1", "source_database_name": "health"}
            answer = json.dumps({**source, "source_database_bytes": self.size}).encode()
        else:
            answer = b'["synthetic_revision"]' if "version_num" in sql else b"t"
        backup_files._remaining(deadline)
        return answer

    def finish(self, deadline):
        backup_files._remaining(deadline)


def _collect(source):
    return backup_files._collect_inventory(source, "health", "20310102T030405Z", ("a" * 64, 21))


@pytest.mark.parametrize("scale", [1, 2, 3])
def test_inventory_counts_may_take_longer_in_a_larger_database(monkeypatch, scale):
    # Measured: 475 s for the counts of a database of about 30 GiB, here with the
    # margin the recovery limits keep. Two tables share the time.
    size, seconds = scale * 30 * GIB, 3.5 * scale * 475
    inventory = json.loads(_collect(_Source(monkeypatch, size, seconds / 2)))
    assert inventory["source_database_bytes"] == size
    assert [table["rows"] for table in inventory["tables"]] == [5, 5]


@pytest.mark.parametrize(("size", "seconds"), [(8192, 970), (30 * GIB, 2710), (90 * GIB, 6310)])
def test_the_inventory_limit_that_ran_out_is_named(monkeypatch, capsys, size, seconds):
    with pytest.raises(TimeoutError):
        _collect(_Source(monkeypatch, size, seconds))
    assert capsys.readouterr().err == (
        f"backup: time limit reached: the inventory counts did not finish in {seconds} s / "
        f"Süre sınırı aşıldı: envanter sayımı {seconds} saniyede bitmedi\n"
    )


def test_an_unreadable_database_size_ends_the_inventory_before_the_counts(monkeypatch, capsys):
    source = _Source(monkeypatch, None, 1)
    with pytest.raises(ValueError, match="database size"):
        _collect(source)
    assert source.now == 0 and not capsys.readouterr().err


def test_a_slow_size_query_ends_at_the_base_limit(monkeypatch, capsys):
    source = _Source(monkeypatch, 30 * GIB, 0)
    answer = source.query

    def slow(sql, deadline):
        source.now += 911 if "pg_control_system" in sql else 0
        return answer(sql, deadline)

    source.query = slow
    with pytest.raises(TimeoutError):
        _collect(source)
    assert "reading the database size did not finish in 910 s" in capsys.readouterr().err


def test_inventory_limit_is_finite_and_never_below_the_recovery_limit():
    # The producer runs as root on its own checked files and cannot import recovery_limits.
    for size in (0, 1, GIB, GIB + 1, *(scale * GIB for scale in (30, 60, 90, 1000, 10**6))):
        seconds = backup_files.inventory_seconds(size)
        assert seconds >= recovery_limits.step_limit("snapshot", size).seconds
        assert 910 <= seconds <= recovery_limits.MAX_SECONDS
    assert (recovery_limits.MAX_SECONDS + 1) * 1000 < 2**31


@pytest.mark.parametrize("late", [True, False])
def test_a_statement_cancelled_at_the_deadline_is_a_time_limit(monkeypatch, late):
    # The server can cancel the statement and psql exit before the client sees its own deadline.
    clock = [0.0]
    wait = backup_files.select

    def ready(inputs, outputs, errors, _timeout):
        found = wait(inputs, outputs, errors, 10)
        if inputs:
            clock[0] = 100.0 if late else 50.0
        return found

    monkeypatch.setattr(backup_files, "monotonic", lambda: clock[0])
    monkeypatch.setattr(backup_files, "select", ready)
    with subprocess.Popen(
        [BASH, "-c", "read -r _"], bufsize=0, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as process:
        exporter = backup_files._Exporter(process)
        with pytest.raises(TimeoutError if late else backup_files.EvidenceUnavailable):
            exporter.query("SELECT 1;", 100.0)


def test_statement_limit_never_ends_before_the_shared_deadline(monkeypatch):
    monkeypatch.setattr(backup_files, "monotonic", lambda: 0.0)
    with subprocess.Popen(
        [BASH, "-c", "read -r line; printf '%s\\0' \"$line\""],
        bufsize=0,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as process:
        exporter = backup_files._Exporter(process)
        exporter.bound_statements = True
        sent = exporter.query("SELECT 1;", 2709.9999).decode()
    millis = int(sent.split("= ")[1].split(";")[0])
    assert 2709999.9 <= millis <= 2710001


def test_slow_inventory_encryption_and_missing_acknowledgement_are_named(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(backup_files, "COMMAND_TIMEOUT", 0.1)
    dump = tmp_path / "health-fixed.dump.age"
    dump.write_bytes(b"encrypted archive")
    env = backup_files.BackupEnvironment({}, {}, {"PATH": os.environ["PATH"]})
    assert backup_files._finish_inventory(dump, ["sleep", "10"], GOLDEN, env) == dump
    first, second = capsys.readouterr().err.splitlines()
    assert "inventory encryption did not finish in 0.1 s" in first
    assert second == backup_files.UNAVAILABLE_NOTICE
    assert list(tmp_path.iterdir()) == [dump]

    assert not backup_files._record_dump(dump)
    assert "recording the finished dump did not finish in 0.1 s" in capsys.readouterr().err


def test_collision_retention_and_reader_compatibility(inventory_env):
    directory = Path(inventory_env["BACKUP_HOST_DIR"])
    old, _ = old_dumps(directory)
    retired = backup_files.inventory_path(old[1])
    retired.write_bytes(b"old companion")
    target = directory / "health-20261025T033000Z.dump.age"
    orphan = backup_files.inventory_path(target)
    orphan.write_bytes(b"orphan")
    with ThreadPoolExecutor(2) as pool:
        first, second = list(pool.map(lambda _: run("backup.sh", inventory_env), range(2)))
    assert first.returncode == second.returncode == 0
    dumps = [Path(result.stdout.strip()) for result in (first, second)]
    assert len(set(dumps)) == 2 and target not in dumps
    assert all(_plaintext(backup_files.inventory_path(dump)) == GOLDEN for dump in dumps)
    result = run("backup.sh", {**inventory_env, "BACKUP_RETENTION_DAYS": "5"})
    assert result.returncode == 0, result.stderr
    assert all(not path.exists() for path in [*old, retired])
    assert orphan.read_bytes() == b"orphan"
    assert all(backup_files.inventory_path(dump).is_file() for dump in dumps)

    bin_dir = Path(inventory_env["PATH"].split(os.pathsep)[0])
    (bin_dir / "restore-docker").replace(bin_dir / "docker")
    (bin_dir / "age").write_text('#!/usr/bin/env bash\ntail -n +2 "${@: -1}" | base64 -d\n')
    write_key(inventory_env)
    restored = run("restore.sh", inventory_env, str(dumps[0]))
    assert restored.returncode == 0, restored.stderr
    assert Path(inventory_env["FAKE_RESTORE_SINK"]).read_bytes() == DUMP


@pytest.mark.parametrize("protected", ["dump", "inventory"])
def test_retention_retries_locked_pair_and_older_producer_orphan(tmp_path, monkeypatch, protected):
    current = tmp_path / "health-fresh.dump.age"
    current.write_bytes(b"fresh")
    dumps, unrelated = old_dumps(tmp_path)
    dump = dumps[0]
    companion = backup_files.inventory_path(dump)
    companion.write_bytes(b"pair")
    orphan = backup_files.inventory_path(dumps[1])
    orphan.write_bytes(b"older producer left this")
    real_unlink = Path.unlink
    expired = dump.stat().st_mtime
    for sidecar in (companion, orphan):
        os.utime(sidecar, (expired, expired))
    dumps[1].unlink()
    protected_path = dump if protected == "dump" else companion

    def unlink(path, **kwargs):
        if path == protected_path:
            raise PermissionError("fixture cannot be unlinked")
        return real_unlink(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        assert backup_files.prune_backups(current, 5) == 1
    assert dump.exists()
    assert companion.exists()
    assert not orphan.exists()
    assert backup_files.prune_backups(current, 5) == 1
    assert not dump.exists() and not companion.exists()
    assert current.exists() and all(path.exists() for path in unrelated)


def test_retention_recovers_a_dump_removal_interrupted_before_its_companion(tmp_path):
    current = tmp_path / "health-fresh.dump.age"
    current.write_bytes(b"fresh")
    dumps, _ = old_dumps(tmp_path)
    dump = dumps[0]
    companion = backup_files.inventory_path(dump)
    companion.write_bytes(b"paired")
    marker = tmp_path / ".backup-prune-interrupted"
    marker.mkdir()
    os.link(dump, marker / dump.name)
    dump.unlink()
    assert backup_files.prune_backups(current, 5) == 2
    assert not marker.exists() and not companion.exists()
    assert current.exists()


def test_compose_smoke_cleanup_removes_the_owned_pair(tmp_path, monkeypatch):
    from scripts import verify_compose

    directory = tmp_path / "smoke"
    directory.mkdir()
    dump = directory / "health-20310102T030405Z-collision.dump.gpg"
    dump.write_bytes(b"dump")
    backup_files.inventory_path(dump).write_bytes(b"companion")
    monkeypatch.setattr(verify_compose, "ROOT", tmp_path)
    monkeypatch.setattr(verify_compose, "BACKUP_DIR", directory)
    for name in (
        "SMOKE_ENV_FILE",
        "SMOKE_NO_ENV_FILE",
        "SMOKE_KEY_FILE",
        "SMOKE_DRILL_DIR",
        "STATUS_DIR",
    ):
        monkeypatch.setattr(verify_compose, name, tmp_path / name)
    verify_compose.STATUS_DIR.mkdir()
    for name in (
        "recovery-drill.json",
        "recovery-drill-active.json",
        ".drill-writer.lock",
        ".drill-abcdef01",
    ):
        (verify_compose.STATUS_DIR / name).touch()
    verify_compose.cleanup_smoke({}, cleanup_needed=False)
    assert not directory.exists()
    assert not verify_compose.STATUS_DIR.exists()


def test_pre_inventory_producer_fixture_is_frozen():
    files = {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in PRE_INVENTORY.iterdir()
        if path.name != "README.md"
    }
    assert files == PRE_INVENTORY_SHA256


def test_fallback_matches_baseline_stdout_status_and_refusal(fixed_age, tmp_path):
    baseline = tmp_path / "baseline"
    (baseline / "scripts").mkdir(parents=True)
    for name in PRE_INVENTORY_SHA256:
        shutil.copyfile(PRE_INVENTORY / name, baseline / "scripts" / name)
    for updates in ({}, {"BACKUP_MIN_FREE_MB": "bad", "BACKUP_AGE_RECIPIENT": ""}):
        env = {**fixed_age, **updates}
        old = subprocess.run(
            [BASH, str(baseline / "scripts/backup.sh")],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        old_status = status(env)
        if old.stdout:
            dump = Path(old.stdout.strip())
            old_ciphertext = dump.read_bytes()
            dump.unlink()
        new = run("backup.sh", env)
        assert new.returncode == old.returncode and new.stdout == old.stdout
        assert new.stderr.replace(backup_files.UNAVAILABLE_NOTICE + "\n", "") == old.stderr
        assert status(env) == old_status
        if new.stdout:
            assert Path(new.stdout.strip()).read_bytes() == old_ciphertext


def test_key_sources_apply_same_encryption_to_both_products(inventory_env):
    bin_dir = Path(inventory_env["PATH"].split(os.pathsep)[0])
    shutil.copy(bin_dir / "age", bin_dir / "gpg")
    env = {**inventory_env, "BACKUP_AGE_RECIPIENT": ""}
    for key, prefix in (
        ("AGE-SECRET-KEY-synthetic", ["--encrypt", "--identity"]),
        ("fake passphrase", ["--batch", "--quiet", "--yes", "--pinentry-mode", "loopback"]),
    ):
        key_path = Path(env["BACKUP_KEY_FILE"])
        key_path.write_text(key + "\n")
        key_path.chmod(0o600)
        backup_env_file(env, f"BACKUP_KEY_FILE={key_path}\n")
        result = run("backup.sh", env)
        assert result.returncode == 0, result.stderr
        dump = Path(result.stdout.strip())
        assert _plaintext(backup_files.inventory_path(dump)) == GOLDEN
        calls = [json.loads(line) for line in Path(env["FAKE_CRYPTO_LOG"]).read_text().splitlines()]
        assert calls[-1] == calls[-2] and calls[-1][: len(prefix)] == prefix
        assert str(key_path) in calls[-1]
