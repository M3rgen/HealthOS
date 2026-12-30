"""Recovery limits grow with the data, and a failure names its cause without leaking any of it."""

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.archive import provider_verification
from app.services.archive.raw_history_verification import REFUSAL_LINES
from scripts import recovery_drill_status as status
from scripts import recovery_limits as limits
from scripts import restore_archive as restore
from scripts.recovery_resources import Attempt, ChildFailed, Journals, Plan, RecoveryError

GIB = limits.GIB
# Measurements (docs/RUNBOOK.md): a database of about 30 GiB, a 6 GiB dump.
MEASURED = {
    "decrypt": (6 * GIB, 240),
    "restore": (30 * GIB, 130 * 60),
    "snapshot": (30 * GIB, 475),
    "verify": (30 * GIB, 255 * 60),
    "create": (0, 75),
}


@pytest.mark.parametrize("step", MEASURED)
@pytest.mark.parametrize("scale", [1, 3])
def test_defaults_carry_the_live_measurements_and_three_times_the_data(step, scale):
    size, seconds = MEASURED[step]
    grown = seconds if step == "create" else scale * seconds
    assert limits.step_limit(step, scale * size).seconds >= 3.5 * grown


def test_every_limit_is_finite_and_fits_the_millisecond_counters():
    for step in limits.STEPS:
        small, large = limits.step_limit(step), limits.step_limit(step, restore.MAX_DATABASE, 100)
        assert 0 < small.seconds <= large.seconds
        assert (large.seconds + restore.SQL_GRACE) * 1000 < 2**31
    assert limits.step_limit("verify", GIB + 1).seconds == 3600 + 2 * 1800
    assert limits.step_limit("verify", GIB + 1, 2).seconds == 2 * (3600 + 2 * 1800)


def test_a_step_names_its_own_limit_and_not_a_shorter_one_inside_it():
    limit = limits.step_limit("verify")
    with pytest.raises(limits.StepTimeout) as own, limit.enforce():
        raise subprocess.TimeoutExpired(["docker", "sentinel"], limit.seconds, b"sentinel")
    with pytest.raises(subprocess.TimeoutExpired) as inner, limit.enforce():
        raise subprocess.TimeoutExpired(["docker", "sentinel"], 30, b"sentinel")
    first, second = limits.explain(own.value), limits.explain(inner.value)
    assert first == [
        "Time limit reached: archive verification did not finish in 3600 s / "
        "Süre sınırı aşıldı: arşiv doğrulaması 3600 saniyede bitmedi",
        "Raise the limits with --time-limit-factor / Sınırları --time-limit-factor ile yükseltin",
    ]
    assert len(second) == 1 and "a short command did not finish in 30 s" in second[0]
    assert "sentinel" not in repr((first, second))


def test_unknown_failures_explain_nothing():
    try:
        try:
            raise OSError("sentinel at /outside/private")
        except OSError as exc:
            raise RecoveryError("restore_failed") from exc
    except RecoveryError as exc:
        assert limits.explain(exc) == []


def _sql_target(run):
    receipts = SimpleNamespace(get=lambda _role: SimpleNamespace(id="a" * 64))
    return restore.Target(SimpleNamespace(run=run), SimpleNamespace(plan=None, get=receipts.get))


@pytest.mark.parametrize("size", [0, 30 * GIB, 90 * GIB])
def test_both_limits_of_the_row_counts_grow_together(size):
    seen = []

    def run(*argv, data, timeout):
        seen.append((argv[3], timeout))
        return b"[1]\n"

    limit = restore.Capacity(1, size).limit("snapshot")
    assert _sql_target(run).sql("SELECT 1", checked=True, limit=limit) == "[1]"
    ((options, timeout),) = seen
    server = int(re.search(r"statement_timeout=([0-9]+)", options)[1])
    assert server == limit.seconds * 1000
    assert timeout * 1000 == server + restore.SQL_GRACE * 1000


@pytest.mark.parametrize("late", [True, False])
def test_statement_cancelled_by_the_server_is_a_time_limit(monkeypatch, late):
    clock = [0.0]
    limit = limits.step_limit("snapshot", 30 * GIB)

    def run(*argv, data, timeout):
        clock[0] += limit.seconds + 1 if late else 5
        raise subprocess.CalledProcessError(3, "psql")

    monkeypatch.setattr(restore, "monotonic", lambda: clock[0])
    expected = limits.StepTimeout if late else subprocess.CalledProcessError
    with pytest.raises(expected):
        _sql_target(run).sql("SELECT 1", checked=True, limit=limit)


def _monitored(monkeypatch, database, finish):
    """The simulated second at which the restore monitor returned or gave up."""
    clock = [0.0]

    def wait(timeout):
        clock[0] += 60
        if clock[0] >= finish:
            return 0
        raise subprocess.TimeoutExpired("pg_restore", timeout)

    monkeypatch.setattr(restore, "monotonic", lambda: clock[0])
    monkeypatch.setattr(restore, "host_space", lambda *_: None)
    target = SimpleNamespace(disk_space=lambda: 2**60)
    process = SimpleNamespace(wait=wait)
    try:
        restore.Target._monitor(target, process, None, restore.Capacity(1, database), 2**60)
    except limits.StepTimeout:
        return "limit", clock[0]
    return "finished", clock[0]


def test_restore_outlasts_an_hour_but_a_hung_one_still_ends(monkeypatch):
    assert _monitored(monkeypatch, 30 * GIB, 130 * 60) == ("finished", 130 * 60)
    assert _monitored(monkeypatch, 90 * GIB, 390 * 60) == ("finished", 390 * 60)
    outcome, seconds = _monitored(monkeypatch, 30 * GIB, float("inf"))
    allowed = limits.step_limit("restore", 30 * GIB).seconds
    assert outcome == "limit" and allowed <= seconds <= allowed + 60


def test_hung_decryptor_is_stopped_and_named(tmp_path, monkeypatch):
    archive = tmp_path / "health-20310102T030405Z.dump.age"
    archive.write_bytes(b"synthetic")
    script = "import os, time; print(os.getpid(), flush=True); time.sleep(600)"
    sizes = []

    def limit(step, size, factor):
        sizes.append((step, size, factor))
        return limits.StepLimit(step, 1)

    monkeypatch.setattr(restore, "step_limit", limit)
    monkeypatch.setattr(restore.Backup, "crypto", lambda self: ([sys.executable, "-c", script], ()))
    with archive.open("rb") as stream:
        backup = restore.Backup(-1, archive.name, stream, None, 4)
        with pytest.raises(limits.StepTimeout, match="decryption did not finish in 1 s"):
            with restore._plaintext(backup, stream) as chunks:
                pid = int(next(chunks))
                list(chunks)
    assert sizes == [("decrypt", len(b"synthetic"), 4)]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def _arguments(tmp_path, *extra):
    install = tmp_path / "install"
    (install / "backups").mkdir(parents=True, exist_ok=True)
    dump = install / "backups" / "health-20310102T030405Z.dump"
    dump.write_bytes(b"PGDMP synthetic material")
    config = tmp_path / "backup.conf"
    config.touch()
    return restore._options(
        ["drill", "--install-dir", str(install), "--backup-config", str(config), *extra]
    )


@pytest.fixture
def drill(tmp_path, monkeypatch):
    """Run one drill attempt whose work is ``perform``; returns its exit code and record."""
    monkeypatch.setattr(restore, "state_root", lambda _: tmp_path / "private" / "installation")

    def run(perform, *extra):
        args = _arguments(tmp_path, *extra)
        args.paths = restore.HostPaths.resolve(args)
        plan = Plan(
            "1" * 32,
            "engine",
            "healthos-drill-unit",
            "sha256:" + "a" * 64,
            "sha256:" + "b" * 64,
            restore.timestamp(),
            str(args.paths.status),
            False,
        )
        monkeypatch.setattr(restore, "_perform", perform)
        with Journals.open(args.paths.state) as journals, ExitStack() as stack:
            engine = SimpleNamespace(id="engine", names=lambda *_: set())
            target = restore.Target(engine, Attempt(journals, plan), args.time_limit_factor)
            monkeypatch.setattr(target, "reserve", lambda: None)
            backup = restore.open_backup(stack, args.paths, args)
            code = restore._attempt_drill(target, args, backup)
        document = json.loads((args.paths.status / status.DRILL_FILE).read_text())
        return code, document["kinds"]["backup_restore"]["last_attempt"]

    return run


def test_drill_names_the_limit_and_keeps_the_public_reason(drill, capsys):
    def perform(target, backup, args, summary):
        capacity = restore.capacity_for(
            backup, {"dump_bytes": 1, "source_database_bytes": 30 * GIB}, 0, args.time_limit_factor
        )
        with restore.stage("migrate_failed"), capacity.limit("migrate").enforce():
            raise subprocess.TimeoutExpired("sentinel", capacity.limit("migrate").seconds)

    code, record = drill(perform, "--time-limit-factor", "2")
    assert code == 1
    assert (record["result"], record["reason"]) == ("failed", "migrate_failed")
    assert set(record) == {
        "result",
        "reason",
        "backup_created_at",
        "duration_seconds",
        "finished_at",
    }
    err = capsys.readouterr().err
    seconds = 2 * (3600 + 30 * 1800)
    assert f"migration did not finish in {seconds} s" in err
    assert f"göç {seconds} saniyede bitmedi" in err
    assert err.splitlines()[-1] == restore.MESSAGES["migrate_failed"]
    assert "sentinel" not in err


@pytest.mark.parametrize("value", ["0", "-1", "101", "1.5"])
def test_time_limit_factor_only_raises_the_limits(tmp_path, value, capsys):
    assert _arguments(tmp_path).time_limit_factor == 1
    with pytest.raises(SystemExit):
        _arguments(tmp_path, f"--time-limit-factor={value}")


# --- `healthos verify` report --------------------------------------------------------------

PRIVATE = ("4711", "987654", "heart-rate", "people/me", "/srv/private", "SELECT", "72.5", "secret")
VERIFY_OUT = (
    "Verified 30 raw records, 2 earlier versions, 5 stored Google responses and "
    "1 identity aliases\n"
    "Garmin: checked / denetlenen 40, unavailable / erişilemeyen 3, mismatches / uyuşmazlık 11\n"
    "Apple: checked / denetlenen 0, unavailable / erişilemeyen 0, mismatches / uyuşmazlık 0\n"
    "Plugin/Eklenti: checked / denetlenen 0, unavailable / erişilemeyen 0, "
    "mismatches / uyuşmazlık 0\n"
    "secret 72.5 on standard output\n"
)
VERIFY_ERR = (
    "note: secret note about heart-rate\n"
    + "".join(f"Garmin exchange-placeholder #{n}\n" for n in range(4711, 4721))
    + "payload hash mismatch: heart-rate/people/me/4711\n"
    "payload hash mismatch: heart-rate/people/me/987654\n"
    "version payload hash mismatch: heart-rate/people/me version 4 (history id 987654)\n"
    "history id 987654 has no current row\n"
    "sync error: heart-rate: GET /srv/private failed: secret\n"
    "Garmin exchange-placeholder #4711 secret\n"
    "Garmin people/me #4711\n"
    "Traceback (most recent call last):\n"
    "  [SQL: SELECT 72.5]\n"
)


def test_failed_verification_reports_counts_and_names_only(drill, capsys):
    def job(task, **kwargs):
        if task.role == "release":
            return json.dumps([["rev_fixture"], [], []]).encode()
        if task.role != "verify":
            return b""
        for line in VERIFY_ERR.splitlines(keepends=True):
            kwargs["errors"](line.encode())
        raise ChildFailed(1, "secret", VERIFY_OUT.encode())

    def perform(target, backup, args, summary):
        def query(statement):
            return "[]" if statement == restore.RELATIONS_SQL else '["rev_fixture"]'

        fake = SimpleNamespace(job=job, sql=query, resume_autovacuum=lambda: None)
        restore.verify_core(fake, ["rev_fixture"], restore.Credentials("owner", "runtime"))

    code, record = drill(perform)
    assert (code, record["reason"]) == (1, "verify_failed")
    printed = capsys.readouterr()
    lines = printed.err.splitlines()
    assert lines == [
        "Archive verification report, exit 1 / Arşiv doğrulama özeti, çıkış 1",
        *VERIFY_OUT.splitlines()[:4],
        "Garmin exchange-placeholder: 10",
        "payload hash mismatch: 2",
        "version payload hash mismatch: 1",
        "history without a current row: 1",
        "sync error: 1",
        "Garmin: only the first 10 errors are named / yalnız ilk 10 hatanın türü yazılır",
        "Unrecognized lines, not shown / Tanınmayan, gösterilmeyen satır: 5",
        restore.MESSAGES["verify_failed"],
    ]
    assert not [word for word in PRIVATE if word in printed.err + printed.out]


def test_error_names_cover_what_verify_writes():
    tree = ast.parse(Path(provider_verification.__file__).read_text(encoding="utf-8"))
    codes = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.fullmatch(r"[a-z]+-[a-z]+", node.value)
    } - {"activity-files"}
    codes |= {provider_verification.HISTORICAL, provider_verification.READER}
    known = limits.VerifyErrors()
    for family in ("Garmin", "Apple", "Plugin/Eklenti"):
        for code in codes:
            known.add(f"{family} {code} #12\n".encode())
    assert len(codes) >= 12 and not known.unknown and len(known.names) == 3 * len(codes)
    assert provider_verification._DIAGNOSTIC_LIMIT == limits.PROVIDER_LIMIT

    for text in REFUSAL_LINES.values():
        known.add(f"{text}: type/id".encode())
        known.add(f"version {text}: type/id version 1 (history id 1)".encode())
    for line in (
        "civil-day index: 1 discordant daily summaries without their key, 0 obsolete",
        "protective trigger missing: raw_health_data.x",
        "signed webhook body of batch abc no longer matches its hash",
        "raw_health_data created_response_id refers to a missing Google response",
        "source chain of sleep a -> b names no owner decision to link them",
        "identity alias sleep/x does not match its raw row",
        "the database is at revision x, without the record identity tables",
        "3 raw row(s) of sleep hold payloads of more than one source in their history",
    ):
        known.add(line.encode())
    assert not known.unknown


# --- Spool directory ------------------------------------------------------------------------


@pytest.fixture
def directories(tmp_path, monkeypatch):
    for name in ("TMPDIR", "TEMP", "TMP"):
        monkeypatch.delenv(name, raising=False)
    disk, memory = tmp_path / "var-tmp", tmp_path / "tmp"
    disk.mkdir()
    memory.mkdir()
    monkeypatch.setattr(restore, "DISK_TMP", disk)
    monkeypatch.setattr(tempfile, "tempdir", str(memory))
    return disk, memory


def test_default_spool_prefers_the_disk_and_respects_an_explicit_directory(
    directories, monkeypatch
):
    disk, memory = directories
    assert restore.default_spool() == disk
    monkeypatch.setenv("TMPDIR", str(memory))
    assert restore.default_spool() == memory
    # An unusable TMPDIR was not what tempfile selected.
    monkeypatch.setenv("TMPDIR", str(memory / "absent"))
    assert restore.default_spool() == disk
    disk.rmdir()
    assert restore.default_spool() == memory


def _spooling(monkeypatch, *, free):
    monkeypatch.setattr(
        restore.os, "fstatvfs", lambda _fd: SimpleNamespace(f_bavail=free, f_frsize=1)
    )
    evidence = {
        "dump_bytes": 6 * GIB,
        "source_database_bytes": 30 * GIB,
        "backup_created_at": "2031-01-02T03:04:05Z",
        "source_system_identifier": "1000",
        "source_database_name": "health",
    }
    monkeypatch.setattr(restore, "checked_inventory", lambda *_: evidence)
    return restore._perform


def test_small_spool_names_the_directory_the_need_and_the_option(
    drill, directories, monkeypatch, capsys
):
    code, record = drill(_spooling(monkeypatch, free=2 * GIB))
    assert (code, record["reason"]) == (1, "space_failed")
    assert capsys.readouterr().err.splitlines() == [
        f"Spool directory {directories[0]}: 46.00 GiB needed, 2.00 GiB free / "
        f"Geçici dosya klasörü {directories[0]}: 46,00 GiB gerekli, 2,00 GiB boş",
        limits.SPOOL_HINT,
        restore.MESSAGES["space_failed"],
    ]


def test_unusable_spool_names_the_directory(drill, monkeypatch, capsys, tmp_path):
    absent = tmp_path / "absent"
    code, record = drill(_spooling(monkeypatch, free=0), "--spool-dir", str(absent))
    assert (code, record["reason"]) == (1, "space_failed")
    lines = capsys.readouterr().err.splitlines()
    assert f"Spool directory {absent} could not be used (ENOENT)" in lines[0]
    assert lines[1] == limits.SPOOL_HINT


def test_short_docker_storage_is_told_apart_from_the_spool(monkeypatch):
    with pytest.raises(RecoveryError, match="space_failed") as caught:
        restore.docker_space(GIB, 2 * GIB)
    (line,) = limits.explain(caught.value, Path("/spool"))
    assert line.startswith("Docker storage: 2.00 GiB needed, 1.00 GiB free")


@pytest.mark.parametrize("enough", [True, False])
def test_pinned_replay_checks_room_for_both_copies(tmp_path, monkeypatch, enough):
    monkeypatch.setattr(
        restore.os,
        "fstatvfs",
        lambda _fd: SimpleNamespace(f_bavail=18 if enough else 17, f_frsize=1),
    )
    copy = [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read())"]
    monkeypatch.setattr(restore.Backup, "crypto", lambda self: (copy, ()))
    archive = tmp_path / "health-20310102T030405Z.dump.age"
    archive.write_bytes(b"synthetic")
    digest = restore.hashlib.sha256(b"synthetic").hexdigest()

    @contextmanager
    def opened():
        with archive.open("rb") as stream, ExitStack() as stack:
            backup = restore.Backup(-1, archive.name, stream, None)
            yield restore._pinned_plaintext(stack, backup, digest, tmp_path)

    if enough:
        with opened() as plaintext:
            assert plaintext.read() == b"synthetic"
    else:
        with pytest.raises(RecoveryError, match="space_failed"), opened():
            pass
