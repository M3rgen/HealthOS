"""Offline recovery contracts with synthetic inputs and recorded child operations."""

import errno
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace

import pytest

from scripts import recovery_drill_status as status
from scripts import recovery_handoff as handoff
from scripts import restore_archive as restore
from scripts.backup_files import inventory_path
from scripts.recovery_resources import Attempt, Journals, Plan, RecoveryError

BODY = b"PGDMP synthetic material"
STAMP = "2031-01-02T03:04:05Z"
TABLES = [
    {"schema": "public", "name": "alembic_version", "kind": "r", "rows": 1},
    {"schema": "public", "name": "manual_measurements", "kind": "r", "rows": 0},
    {"schema": 'test "schema"', "name": "part", "kind": "p", "rows": 0},
]
BEFORE = {
    "result": "passed",
    "reason": None,
    "finished_at": "2021-01-02T03:04:05Z",
    "backup_created_at": STAMP,
    "duration_seconds": 4,
}


def inventory(body=BODY, **changes):
    return {
        "schema_version": 1,
        "backup_created_at": STAMP,
        "source_system_identifier": "1000",
        "source_database_name": "health",
        "dump_sha256": hashlib.sha256(body).hexdigest(),
        "dump_bytes": len(body),
        "source_database_bytes": 1000,
        "alembic_heads": ["rev_fixture"],
        "tables": TABLES,
    } | changes


@pytest.fixture
def recovery(tmp_path, monkeypatch):
    install = tmp_path / "install"
    install.mkdir()
    backup_dir = install / "backups"
    backup_dir.mkdir()
    source = backup_dir / "health-20310102T030405Z.dump.age"
    source.write_bytes(BODY)
    identity = tmp_path / "identity"
    identity.write_bytes(b"test key")
    identity.chmod(0o600)
    config = tmp_path / "backup.conf"
    config.touch()
    args = restore._options(
        [
            "drill",
            "--install-dir",
            str(install),
            "--identity-file",
            str(identity),
            "--backup-config",
            str(config),
        ]
    )
    monkeypatch.setattr(restore, "state_root", lambda _: tmp_path / "private" / "installation")
    args.paths = restore.HostPaths.resolve(args)
    return args, source


@pytest.fixture
def crypto(monkeypatch, tmp_path):
    calls = []
    executable = tmp_path / "crypto.py"
    executable.write_text(
        "import os, sys\n"
        "data = sys.stdin.buffer.read()\n"
        "sys.stdout.buffer.write(data.removeprefix(b'fail:'))\n"
        "sys.stderr.write('private crypto sentinel')\n"
        "raise SystemExit(13 if data.startswith(b'fail:') else 0)\n"
    )
    child = restore._child

    @contextmanager
    def shim(argv, env, **kwargs):
        calls.append((argv, env))
        with child([sys.executable, str(executable)], env, **kwargs) as result:
            yield result

    monkeypatch.setattr(restore, "_child", shim)
    return calls


def test_newest_regular_file_uses_nanoseconds_and_literal_basename(recovery):
    args, original = recovery
    name = "health-20310102T030405Z-" + "7" * 32 + ".dump.age"
    winner = original.with_name(name)
    winner.write_bytes(BODY)
    os.utime(original, ns=(100, 100))
    os.utime(winner, ns=(101, 101))
    original.with_name("health-newer.dump.gpg").symlink_to(winner)
    os.mkfifo(original.with_name("health-blocking.dump.gpg"))
    with ExitStack() as stack:
        backup = restore.open_backup(stack, args.paths, args)
        assert backup.name == name
        assert restore.backup_timestamp(backup.name) == STAMP

    literal = original.with_name("-quoted ' \" $ & ;.dump")
    literal.write_bytes(BODY)
    args.file = str(literal)
    with ExitStack() as stack:
        backup = restore.open_backup(stack, args.paths, args)
        literal.unlink()
        literal.write_bytes(b"replacement")
        assert backup.archive.read() == BODY


def test_host_configuration_ignores_live_dotenv_and_other_settings(recovery, monkeypatch):
    args, _ = recovery
    args.backup_config.write_text(
        'export BACKUP_HOST_DIR="safe # directory" # comment\n'
        "BACKUP_STATUS_HOST_DIR=reports # comment\n"
        "COMPOSE_FILE=somewhere\nDATABASE_URL=private\n"
    )
    (args.paths.installation / ".env").write_text("BACKUP_HOST_DIR=wrong")
    monkeypatch.setenv("BACKUP_HOST_DIR", "ambient")
    paths = restore.HostPaths.resolve(args)
    assert paths.backups == paths.installation / "safe # directory"
    assert paths.status == paths.installation / "reports"


@pytest.mark.timeout(10)
@pytest.mark.parametrize("quote", ["'", '"'])
def test_a_quoted_setting_is_read_one_way_and_in_linear_time(quote):
    escapes = "\\a" * 50_000
    with pytest.raises(ValueError, match="invalid backup path setting"):
        restore._config_value(quote + escapes)
    with pytest.raises(ValueError, match="nonliteral installer setting"):
        handoff._selectors(f"NOTE={quote}{escapes}".encode())
    assert restore._config_value(quote + escapes + quote + " # note") == escapes
    handoff._selectors(f"NOTE={quote}{escapes}{quote} # note".encode())  # admitted
    # Compose reads the last quote as escaped and continues on the next line.
    with pytest.raises(ValueError, match="invalid backup path setting"):
        restore._config_value(f"{quote}folder\\{quote}")
    with pytest.raises(ValueError, match="nonliteral installer setting"):
        handoff._selectors(f"NOTE={quote}folder\\{quote}".encode())
    assert restore._config_value(f"{quote}a\\{quote}b{quote}") == f"a{quote}b"


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "valid",
        "dangling",
        "unreadable",
        "cipher-limit",
        "json-limit",
        "malformed",
        "unsupported",
        "late-failure",
        "wrong-db",
        "wrong-source",
    ],
)
def test_inventory_absence_is_the_only_unverified_candidate(recovery, crypto, case, capsys):
    args, source = recovery
    sidecar = inventory_path(source)
    raw = json.dumps(inventory()).encode()
    if case == "dangling":
        sidecar.symlink_to(source.parent / "missing")
    elif case != "missing":
        data = {
            "cipher-limit": b" " * (2 * restore.INVENTORY_LIMIT + 1),
            "json-limit": b" " * (restore.INVENTORY_LIMIT + 1),
            "malformed": b"{",
            "unsupported": json.dumps(inventory(schema_version=9)).encode(),
            "late-failure": b"fail:" + raw,
            "wrong-db": json.dumps(inventory(source_database_name="other")).encode(),
        }.get(case, raw)
        sidecar.write_bytes(data)
        if case == "unreadable":
            sidecar.chmod(0)
    if case == "wrong-source":
        args.expect_source_system_identifier = "2000"
    with ExitStack() as stack:
        backup = restore.open_backup(stack, args.paths, args)
        if case in ("missing", "valid"):
            actual = restore.checked_inventory(backup, args)
            assert actual == (inventory() if case == "valid" else None)
        else:
            with pytest.raises(RecoveryError, match="inventory_invalid"):
                restore.checked_inventory(backup, args)
    captured = capsys.readouterr()
    assert "private crypto sentinel" not in captured.err + captured.out
    if case in ("missing", "dangling", "unreadable", "cipher-limit"):
        assert not crypto


@pytest.mark.parametrize("case", ["good", "digest", "length", "late", "fsync"])
def test_checked_spool_has_one_unnamed_inode_and_requires_decrypt_exit(
    recovery, crypto, case, monkeypatch
):
    args, source = recovery
    evidence = inventory()
    if case == "digest":
        source.write_bytes(BODY[:-1] + b"X")
    elif case == "length":
        evidence["dump_bytes"] -= 1
    elif case == "late":
        source.write_bytes(b"fail:" + BODY)
    elif case == "fsync":

        def delayed(*args):
            raise OSError(errno.ENOSPC, "test delayed allocation")

        monkeypatch.setattr(restore.os, "fsync", delayed)
    for name in ("APP_UI_TOKEN", "DATABASE_URL", "POSTGRES_PASSWORD", "COMPOSE_FILE", "PGHOST"):
        monkeypatch.setenv(name, "parent-secret-sentinel")
    monkeypatch.setattr(restore, "host_space", lambda *args: None)
    with ExitStack() as stack, tempfile.TemporaryFile() as spool:
        backup = restore.open_backup(stack, args.paths, args)
        capacity = restore.capacity_for(backup, evidence, 0)
        if case == "good":
            restore.spool_dump(backup, spool, capacity, evidence)
            assert os.fstat(spool.fileno()).st_nlink == 0
            assert spool.read() == BODY
        else:
            reason = {
                "digest": "inventory_invalid",
                "length": "inventory_invalid",
                "late": "decrypt_failed",
                "fsync": "space_failed",
            }[case]
            with pytest.raises(RecoveryError, match=reason):
                restore.spool_dump(backup, spool, capacity, evidence)
    for argv, environment in crypto:
        assert "parent-secret-sentinel" not in repr((argv, environment))
        assert not any(str(args.identity_file) in arg for arg in argv)


def test_capacity_checks_shared_storage_and_delayed_pg_exhaustion(recovery, monkeypatch):
    capacity = restore.Capacity(17, 1000)
    assert capacity.total() == 17 + 1200 + 2 * restore.HEADROOM
    assert capacity.total(17, loaded=990) == 210 + 2 * restore.HEADROOM
    with tempfile.TemporaryFile() as spool:
        monkeypatch.setattr(
            restore.os, "fstatvfs", lambda _fd: SimpleNamespace(f_bavail=4, f_frsize=1024)
        )
        with pytest.raises(RecoveryError, match="space_failed"):
            restore.host_space(spool, capacity.total())
        monkeypatch.setattr(restore, "host_space", lambda *_: None)
        target = SimpleNamespace(disk_space=lambda: 17)

        def waiting(timeout):
            raise subprocess.TimeoutExpired("pg_restore", timeout)

        with pytest.raises(RecoveryError, match="space_failed"):
            restore.Target._monitor(
                target, SimpleNamespace(wait=waiting), spool, capacity, capacity.total()
            )


@pytest.mark.parametrize("change", ["none", "count", "missing", "extra", "stamp"])
def test_qualified_contents_are_compared_before_migration(change):
    rows = [table.copy() for table in TABLES]
    heads = ["rev_fixture"]
    if change == "count":
        rows[1]["rows"] = 1
    elif change == "missing":
        rows.pop()
    elif change == "extra":
        rows.append({"schema": "z", "name": "part", "kind": "r", "rows": 4})
    elif change == "stamp":
        heads = ["other_revision"]
    counts = [row["rows"] for row in rows]

    def query(statement):
        if statement == restore.RELATIONS_SQL:
            return json.dumps(
                [
                    {k: v for k, v in table.items() if k != "rows"} | {"supported": True}
                    for table in rows
                ]
            )
        if statement == restore.REVISION_SQL:
            return json.dumps(heads)
        assert "SELECT count(*) FROM ONLY" in statement
        assert 'ONLY "public"."manual_measurements"' in statement
        return json.dumps(counts)

    if change == "none":
        assert restore.check_snapshot(query, inventory()) == (TABLES, heads)
    else:
        with pytest.raises(RecoveryError, match="inventory_invalid"):
            restore.check_snapshot(query, inventory())


@pytest.mark.parametrize("method", ["plain", "wrong-source"])
def test_custom_toc_source_is_checked(method):
    database = "health" if method == "plain" else "other"
    listing = (
        f";\n; Archive created at 2031-01-02\n;     dbname: {database}\n"
        ";     TOC Entries: 61\n;\n;\n"
    ).encode()
    if method == "plain":
        restore.validate_archive_database(listing, "health")
    else:
        with pytest.raises(ValueError, match="source database"):
            restore.validate_archive_database(listing, "health")


def journal_plan(args, *, keep=False):
    return Plan(
        "1" * 32,
        "engine",
        "healthos-drill-unit",
        "sha256:" + "a" * 64,
        "sha256:" + "b" * 64,
        restore.timestamp(),
        str(args.paths.status),
        keep,
    )


@pytest.mark.parametrize(
    ("reason", "code", "result"),
    [
        (None, 0, "passed"),
        ("legacy", 3, "restored_unverified"),
        *[
            (reason, 1, "failed")
            for reason in (
                "inventory_invalid",
                "counts_timeout",
                "analyze_failed",
                "restore_failed",
                "decrypt_failed",
                "role_failed",
                "verify_failed",
                "migrate_failed",
                "space_failed",
                "target_changed",
                "interrupted",
            )
        ],
    ],
)
def test_attempt_disposes_and_records_every_outcome(recovery, monkeypatch, reason, code, result):
    args, source = recovery
    status.record_drill(args.paths.status, "backup_restore", BEFORE)
    with Journals.open(args.paths.state) as journals, ExitStack() as stack:
        attempt = Attempt(journals, journal_plan(args))
        backup = restore.open_backup(stack, args.paths, args)
        target = SimpleNamespace(
            attempt=attempt,
            engine=SimpleNamespace(id="engine", names=lambda *_: set()),
            reserve=lambda: None,
            identity=None,
        )

        def perform(target, backup, args, summary):
            assert status.drill_is_active(args.paths.status)
            if reason == "legacy":
                return
            if reason:
                raise RecoveryError(reason)
            summary.inventory = inventory()
            summary.snapshot = (TABLES, ["rev_fixture"])

        monkeypatch.setattr(restore, "_perform", perform)
        assert restore._attempt_drill(target, args, backup) == code
        assert not journals.ids()
    assert not status.drill_is_active(args.paths.status)
    record = status.read_recovery_drill(args.paths.status / status.DRILL_FILE)["kinds"][
        "backup_restore"
    ]
    assert record["last_attempt"]["result"] == result
    assert record["last_attempt"]["reason"] == (
        "inventory_missing" if reason == "legacy" else reason
    )
    assert record["last_passed_at"] == (
        record["last_attempt"]["finished_at"] if result == "passed" else BEFORE["finished_at"]
    )


VERIFIED_NONE = (
    b"Verified 3 raw records, 0 earlier versions, "
    b"0 stored Google responses and 0 identity aliases\n"
)
VERIFIED_TWO = (
    VERIFIED_NONE
    + (
        "Google: checked / denetlenen 1, unavailable / erişilemeyen 0, mismatches / uyuşmazlık 0, "
        "not tried, more than 8 respellable numbers / denenmedi, 8'den çok yeniden yazılabilir "
        "sayı 2\n"
        # healthos verify always lists these three after Google's line.
        "Garmin: checked / denetlenen 0, unavailable / erişilemeyen 0, mismatches / uyuşmazlık 0\n"
        "Apple: checked / denetlenen 0, unavailable / erişilemeyen 0, mismatches / uyuşmazlık 0\n"
        "Plugin/Eklenti: checked / denetlenen 0, unavailable / erişilemeyen 0, "
        "mismatches / uyuşmazlık 0\n"
        "The database may have stored numbers in its own form (-0.0 as 0.0, 1e+16 as "
        "10000000000000000); records holding more than 8 such numbers were not tried, so their "
        "digests are neither verified nor refused, and a changed record among them is counted "
        "there too. / Veritabanı sayıları kendi biçiminde saklamış olabilir (-0.0'ı 0.0, "
        "1e+16'yı 10000000000000000 olarak); böyle 8'den çok sayı taşıyan kayıtlar denenmedi, "
        "özetleri ne doğrulandı ne reddedildi; aralarındaki değişmiş bir kayıt da orada sayılır.\n"
    ).encode()
)
# What a passed drill printed before the count existed, for this attempt.
PASSED_DRILL = [
    "Source / Kaynak: 1000 / health",
    "Backup revisions / Yedek göçleri: rev_fixture",
    "Qualified table, expected, restored / Şemalı tablo, beklenen, yüklenen",
    '"public"."alembic_version"\t1\t1',
    '"public"."manual_measurements"\t0\t0',
    '"test ""schema"""."part"\t0\t0',
    "Plugin recovery / Eklenti kurtarması: not checked / denetlenmedi",
    "Duration / Süre: 0 s",
    "Restored, content verified / Geri yüklendi, içerik doğrulandı",
]


@pytest.mark.parametrize(
    ("verify_output", "extra"),
    [
        pytest.param(None, [], id="not-read"),
        pytest.param(VERIFIED_NONE, [], id="zero"),
        pytest.param(
            VERIFIED_TWO,
            ["Records not reproducible / Yeniden üretilemeyen kayıtlar: 2"],
            id="counted",
        ),
        pytest.param(
            b"\xff not the verify summary",
            ["Records not reproducible / Yeniden üretilemeyen kayıtlar: unknown / bilinmiyor"],
            id="unreadable",
        ),
    ],
)
def test_drill_prints_only_a_nonzero_or_unknown_unreproducible_count(
    recovery, monkeypatch, capsys, verify_output, extra
):
    args, _ = recovery
    with Journals.open(args.paths.state) as journals, ExitStack() as stack:
        attempt = Attempt(journals, journal_plan(args))
        backup = restore.open_backup(stack, args.paths, args)
        target = SimpleNamespace(
            attempt=attempt,
            engine=SimpleNamespace(id="engine", names=lambda *_: set()),
            reserve=lambda: None,
            identity=None,
        )

        def perform(target, backup, args, summary):
            summary.inventory = inventory()
            summary.snapshot = (TABLES, ["rev_fixture"])
            if verify_output is not None:
                summary.unreproducible = restore.unreproducible_count(verify_output)

        monkeypatch.setattr(restore, "_perform", perform)
        capsys.readouterr()
        code = restore._attempt_drill(target, args, backup)
    printed = capsys.readouterr()
    record = status.read_recovery_drill(args.paths.status / status.DRILL_FILE)["kinds"][
        "backup_restore"
    ]
    # The same exit code, record and status in every case; only one printed line differs.
    assert code == 0
    assert record["last_passed_at"] == record["last_attempt"]["finished_at"]
    assert set(record["last_attempt"]) == {
        "result",
        "reason",
        "backup_created_at",
        "duration_seconds",
        "finished_at",
    }
    assert (record["last_attempt"]["result"], record["last_attempt"]["reason"]) == ("passed", None)
    assert record["last_attempt"]["backup_created_at"] == STAMP
    assert printed.err == ""
    lines = printed.out.splitlines()
    assert lines == PASSED_DRILL[:7] + extra + PASSED_DRILL[7:]


@pytest.mark.parametrize("terminal", [False, True])
def test_reconcile_publishes_interruption_or_replays_exact_terminal(recovery, terminal):
    args, _ = recovery
    status.record_drill(args.paths.status, "backup_restore", BEFORE)
    with Journals.open(args.paths.state) as journals:
        attempt = Attempt(journals, journal_plan(args))
        if terminal:
            attempt.outcome = restore._outcome(restore.Summary(inventory=inventory()), 33, None)
        attempt.save()
        status.mark_drill_active(args.paths.status, attempt.plan.started_at)
        engine = SimpleNamespace(id="engine", names=lambda *_: set())
        assert restore.reconcile(journals, engine, args.paths.status) == 1
        assert restore.reconcile(journals, engine, args.paths.status) is None
        assert not journals.ids()
    record = status.read_recovery_drill(args.paths.status / status.DRILL_FILE)["kinds"][
        "backup_restore"
    ]
    if terminal:
        assert record["last_attempt"] == attempt.outcome
    else:
        assert record["last_attempt"]["reason"] == "interrupted"
        assert record["last_passed_at"] == BEFORE["finished_at"]


def test_make_passes_literal_value_and_rejects_legacy_options(tmp_path):
    binary = tmp_path / "python3"
    binary.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "assert not {'BACKUP_AGE_IDENTITY', 'BACKUP_KEY_FILE', 'HEALTHOS_RESTORE_FILE'} "
        "& os.environ.keys()\nprint(json.dumps(sys.argv[1:]))\n"
    )
    binary.chmod(0o700)
    forbidden = tmp_path / "expanded"
    name = f"""- $(shell touch {forbidden}) "quoted" $1 ';.dump"""
    identity = f"""identity $(shell touch {forbidden}) ' $2"""
    passphrase = f"""passphrase $(touch {forbidden}) ' $3"""
    env = os.environ | {
        "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
        "HEALTHOS_RESTORE_FILE": name,
        "BACKUP_AGE_IDENTITY": identity,
    }
    command = ["make", "--no-print-directory", "restore-drill"]
    result = subprocess.run(
        [*command, f"BACKUP_KEY_FILE={passphrase}"],
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(result.stdout) == [
        "-m",
        "scripts.restore_archive",
        "drill",
        f"--identity-file={identity}",
        f"--passphrase-file={passphrase}",
        "--",
        name,
    ]
    fallback = subprocess.run(
        command,
        env=env | {"BACKUP_AGE_IDENTITY": "", "BACKUP_KEY_FILE": passphrase},
        text=True,
        capture_output=True,
        check=True,
    )
    assert json.loads(fallback.stdout)[3:5] == [
        f"--identity-file={passphrase}",
        f"--passphrase-file={passphrase}",
    ]
    rejected = subprocess.run(
        [*command, f"ARGS=$(shell touch {forbidden})"],
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert rejected.returncode != 0
    assert "restore-drill accepts HEALTHOS_RESTORE_FILE" in rejected.stderr
    assert not forbidden.exists()


def test_mismatch_precedes_release_and_role_checks(recovery, monkeypatch):
    args, _ = recovery
    stages = []
    attempt = SimpleNamespace(backup_at=None, source_identity=None, save=lambda: None)
    target = SimpleNamespace(
        attempt=attempt,
        identity=("2000", "health", "1"),
        sql=lambda _: "unused",
        allocate=lambda: stages.append("allocate"),
        disk_space=lambda **_: 10 * restore.GIB,
        start=lambda _: stages.append("start"),
        restore=lambda *_: stages.append("restore"),
        analyze=lambda _: stages.append("analyze"),
    )
    monkeypatch.setattr(restore, "checked_inventory", lambda *_: inventory())
    monkeypatch.setattr(restore, "host_space", lambda *_: None)
    monkeypatch.setattr(restore, "spool_dump", lambda *_: stages.append("spool"))

    def compare(*_):
        stages.append("compare")
        raise RecoveryError("inventory_invalid")

    monkeypatch.setattr(restore, "check_snapshot", compare)
    monkeypatch.setattr(restore, "verify_core", lambda *_: stages.append("verify"))
    with pytest.raises(RecoveryError, match="inventory_invalid"):
        restore._perform(target, None, args, restore.Summary())
    assert stages == ["allocate", "spool", "start", "restore", "analyze", "compare"]


def test_cold_restore_collects_statistics_once_the_restore_is_recorded(recovery, monkeypatch):
    args, _ = recovery
    seen = []
    with Journals.open(args.paths.state) as journals:
        attempt = handoff.ColdAttempt(journals, journal_plan(args))
        target = SimpleNamespace(
            attempt=attempt,
            identity=None,
            sql=lambda _: "f",
            allocate=lambda: None,
            disk_space=lambda **_: 10 * restore.GIB,
            start=lambda _: None,
            restore=lambda *_: None,
            analyze=lambda capacity: seen.append((attempt.phase, capacity.limit("analyze"))),
        )
        monkeypatch.setattr(restore, "checked_inventory", lambda *_: inventory())
        monkeypatch.setattr(restore, "host_space", lambda *_: None)
        monkeypatch.setattr(restore, "spool_dump", lambda *_: None)

        def counted(*_):
            seen.append("counted")
            return TABLES, ["rev_fixture"]

        monkeypatch.setattr(restore, "check_snapshot", counted)
        monkeypatch.setattr(restore, "verify_core", lambda *_: 0)
        monkeypatch.setattr(restore, "inventory_plugin_companion", lambda _: False)
        args.compare_live = None
        restore._perform(target, None, args, restore.Summary())
    assert seen == [("restore_committed", restore.step_limit("analyze", 1000)), "counted"]


@pytest.mark.parametrize(
    "observation",
    ["matching", "divergent", "timeout", "same-target", "same-server", "writable", "tls-refused"],
)
def test_opt_in_live_comparison_is_read_only_and_informational(
    recovery, monkeypatch, capsys, observation
):
    args, source = recovery
    live = source.parent / "compare.json"
    live.write_text(
        json.dumps(
            {
                "host": "db.example",
                "port": 5432,
                "database": "health",
                "user": "observer",
                "password": "test-select-only",
            }
        )
    )
    live.chmod(0o600)
    monkeypatch.setenv("DATABASE_URL", "foreign-sentinel")
    monkeypatch.setenv("PGSSLROOTCERT", "foreign-sentinel")
    monkeypatch.setenv("PGSSLMODE", "disable")
    monkeypatch.setenv("PGHOSTADDR", "foreign-sentinel")
    target = SimpleNamespace(identity=("2000", "health", "1"))
    summary = restore.Summary(inventory=inventory(), snapshot=(TABLES, ["rev_fixture"]))

    def psql(argv, **kwargs):
        assert "test-select-only" not in repr(argv)
        assert kwargs["env"]["PGPASSWORD"] == "test-select-only"
        assert kwargs["env"]["PGHOST"] == "db.example"
        assert kwargs["env"]["PGSSLMODE"] == "verify-full"
        assert kwargs["env"]["PGGSSENCMODE"] == "disable"
        assert kwargs["env"]["PGSSLROOTCERT"] == str(restore.Path.home() / ".postgresql/root.crt")
        assert "foreign-sentinel" not in repr(kwargs["env"])
        assert b"BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY" in kwargs["input"]
        assert b":'target'" in kwargs["input"]
        assert "statement_timeout=960000 " in kwargs["env"]["PGOPTIONS"]
        assert kwargs["timeout"] == 975
        if observation == "timeout":
            raise subprocess.TimeoutExpired(argv, 975)
        if observation == "tls-refused":
            sentinel = b"psql: error: private sentinel certificate verify failed"
            raise subprocess.CalledProcessError(2, argv, stderr=sentinel)
        identifier = "2000" if observation == "same-target" else "1000"
        tables = [] if observation == "divergent" else TABLES
        access = observation if observation in ("same-server", "writable") else "allowed"
        lines = [json.dumps([identifier, "health", "1"]), access]
        if access == "allowed":
            # PostgreSQL's json_agg starts a new line for each record.
            lines.append("[" + ", \n ".join(json.dumps(table) for table in tables) + "]")
        return subprocess.CompletedProcess(argv, 0, stdout=("\n".join(lines) + "\n").encode())

    monkeypatch.setattr(restore.subprocess, "run", psql)
    restore.compare_live(live, target, summary, restore.Capacity(1, 1).limit("compare"))
    word = {
        "matching": "match",
        "divergent": "differ",
        "timeout": "the live row counts did not finish in 960 s",
        "same-target": "server identity could not be verified: it is the restored copy itself",
        "same-server": "server identity could not be verified: it is the restored copy itself",
        "writable": "access is not read-only: the login may change a table",
        "tls-refused": "server identity could not be verified: its certificate was not accepted",
    }[observation]
    output = capsys.readouterr().out
    assert word in output
    assert "sentinel" not in output
    assert restore._outcome(summary, 1, None)["result"] == "passed"


@pytest.mark.parametrize("same_counts", [True, False])
@pytest.mark.parametrize(
    ("source", "noted"),
    [
        (("1000", "health"), False),
        (("3000", "health"), True),
        (("1000", "other"), True),  # another database of the same server
        (None, False),
    ],
)
def test_live_comparison_says_when_the_server_is_not_the_source(
    monkeypatch, capsys, source, noted, same_counts
):
    names = ("source_system_identifier", "source_database_name")
    paired = None if source is None else inventory(**dict(zip(names, source, strict=True)))
    summary = restore.Summary(inventory=paired, snapshot=(TABLES, ["rev_fixture"]))
    answer = '["1000", "health", "1"]\nallowed\n' + json.dumps(TABLES if same_counts else [])

    def psql(argv, **_):
        return subprocess.CompletedProcess(argv, 0, stdout=answer.encode())

    monkeypatch.setattr(restore, "_comparison_env", lambda *_: {})
    monkeypatch.setattr(restore.subprocess, "run", psql)
    target = SimpleNamespace(identity=("2000", "health", "1"))
    restore.compare_live(None, target, summary, restore.Capacity(1, 1).limit("compare"))
    _, result, *note = capsys.readouterr().out.splitlines()
    # The result stands: the identity also changes when the source moves to a new server.
    assert result.startswith("Live counts match" if same_counts else "Live counts differ")
    assert (
        note
        == [
            "Note: this server or database is not the one the backup was made from, or it was "
            "set up anew since then / Not: bu sunucu ya da veritabanı yedeğin alındığı değil "
            "ya da o günden beri yeniden kurulmuş"
        ]
        * noted
    )


@pytest.mark.parametrize("retained", [False, True])
def test_publication_failure_keeps_terminal_receipt_for_replay(recovery, monkeypatch, retained):
    args, _ = recovery
    with Journals.open(args.paths.state) as journals:
        attempt = Attempt(journals, journal_plan(args, keep=retained))
        attempt.retained = retained
        attempt.outcome = restore._outcome(restore.Summary(inventory=inventory()), 4, None)
        attempt.save()
        status.mark_drill_active(args.paths.status, attempt.plan.started_at)
        with monkeypatch.context() as context:

            def failed(*args):
                raise OSError("test interrupted status write")

            context.setattr(restore, "record_drill", failed)
            with pytest.raises(OSError):
                restore._publish_terminal(attempt)
        assert status.drill_is_active(args.paths.status)
        assert journals.read(attempt.plan.nonce).outcome == attempt.outcome
        if retained:
            with pytest.raises(RecoveryError, match="cleanup_failed"):
                restore.reconcile(journals, SimpleNamespace(id="wrong"), args.paths.status)
            assert status.drill_is_active(args.paths.status)
            assert not (args.paths.status / status.DRILL_FILE).exists()
        engine = SimpleNamespace(id="engine", names=lambda *_: set())
        if not retained:
            monkeypatch.setattr(restore, "docker_engine", lambda *_: pytest.fail("engine accessed"))
            engine = None
        assert restore.reconcile(journals, engine, args.paths.status) == 1
        assert (
            status.read_recovery_drill(args.paths.status / status.DRILL_FILE)["kinds"][
                "backup_restore"
            ]["last_attempt"]
            == attempt.outcome
        )


def test_core_jobs_receive_only_the_credentials_they_consume(monkeypatch):
    roles = []
    owner, runtime = "test-generated-owner", "test-generated-runtime"
    credentials = restore.Credentials(owner, runtime)
    for name in ("APP_UI_TOKEN", "PGHOST", "GOOGLE_CLIENT_SECRET", "COMPOSE_FILE"):
        monkeypatch.setenv(name, "parent-environment-sentinel")

    events = []

    def job(task, **kwargs):
        roles.append(task)
        events.append(task.role)
        if task.role == "release":
            assert json.load(kwargs["stdin"]) == ["rev_fixture"]
            return json.dumps([["rev_fixture"], ["manual_measurements"], []]).encode()
        return b""

    def query(statement):
        if statement == restore.RELATIONS_SQL:
            return json.dumps([TABLES[1] | {"supported": True}])
        assert statement == restore.REVISION_SQL
        return '["rev_fixture"]'

    target = SimpleNamespace(
        job=job, sql=query, resume_autovacuum=lambda: events.append("autovacuum")
    )
    restore.verify_core(target, ["rev_fixture"], credentials)
    # Off for the whole of the migration job, and on again whether or not it had work to do.
    assert events == ["release", "role-check", "migrate", "autovacuum", "role", "verify"]
    assert [task.role for task in roles] == ["release", "role-check", "migrate", "role", "verify"]
    assert owner not in repr(roles[1].environment)
    assert runtime not in repr(roles[2].environment)
    assert roles[3].environment["PGHOSTADDR"] == "127.0.0.1"
    assert "@postgres:5432/health" in roles[3].environment["DATABASE_URL"]
    assert roles[3].user == "10002:10002"
    assert f"healthos_app:{runtime}@127.0.0.1:5432/health" in roles[4].environment["DATABASE_URL"]
    for task in roles:
        assert "parent-environment-sentinel" not in repr(task)
        assert not {owner, runtime}.intersection(task.arguments)


def test_loader_passes_the_same_fd_with_transaction_flags(monkeypatch):
    calls = []
    identifier = "3" * 64
    engine = SimpleNamespace(argv=lambda *args: ["docker", *args], env={"LC_ALL": "C"})

    @contextmanager
    def child(argv, env, **kwargs):
        assert identifier in argv
        assert env == {"LC_ALL": "C"}
        calls.append((argv, kwargs["stdin"]))
        yield object()

    target = SimpleNamespace(
        engine=engine,
        check=lambda: identifier,
        disk_space=lambda: 30 * restore.GIB,
        _monitor=lambda *_: None,
    )
    monkeypatch.setattr(restore, "_child", child)
    monkeypatch.setattr(restore, "host_space", lambda *_: None)
    with tempfile.TemporaryFile() as spool:
        restore.Target._load(target, spool, restore.Capacity(1234, 5678))
        argv, passed = calls[0]
        assert passed is spool
        assert tuple(argv[-4:]) == restore.RESTORE_FLAGS
        assert "--clean" not in argv and "--create" not in argv


def test_sealed_compose_model_uses_only_owned_mounts_and_labels(recovery):
    args, _ = recovery
    plan = journal_plan(args)
    attempt = SimpleNamespace(get=lambda _: SimpleNamespace(volume="a" * 64))
    target = SimpleNamespace(plan=plan, attempt=attempt)
    model = restore.Target._postgres_model(target)
    postgres = model["services"]["postgres"]
    assert set(model["services"]) == {"postgres"}
    assert postgres["image"] == plan.postgres_image and postgres["pull_policy"] == "never"
    assert postgres["container_name"] == plan.name("postgres")
    assert set(postgres["labels"]) == {"org.healthos.recovery.nonce", "org.healthos.recovery.role"}
    assert postgres["networks"] == {"isolated": {"aliases": ["postgres"]}}
    assert "ports" not in postgres and "env_file" not in postgres
    assert "POSTGRES_PASSWORD" not in postgres["environment"]
    assert "listen_addresses=127.0.0.1" in postgres["command"]
    # Automatic vacuum is off only by a file in the container's memory: an option of the command
    # could not be taken back while the server runs, and the data volume must never hold it.
    assert "config_file=" + restore.SERVER_CONFIG in postgres["command"]
    assert not [part for part in postgres["command"] if "autovacuum" in part]
    assert restore.SERVER_CONFIG.startswith("/tmp/")
    assert any(item.startswith("/tmp:") for item in postgres["tmpfs"])
    written = postgres["entrypoint"][2].split(";", 1)[0]
    assert "autovacuum = off" in written and written.endswith("> " + restore.SERVER_CONFIG)
    assert "$$POSTGRES_PASSWORD_FILE" in postgres["entrypoint"][2]
    assert model["volumes"] == {"pgdata": {"external": True, "name": "a" * 64}}
    assert model["networks"]["isolated"] == {"external": True, "name": plan.name("network")}
