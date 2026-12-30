"""The operator and reader documents of the daily validity release say what the code does.

Every claim below is read from the code or the migration's own offline SQL, never restated as
a literal of this file alone: a change of a lock mode, a refusal message, a method name or a
backfill batch without the matching document change fails here.
"""

import json
import re
import shlex
from importlib import import_module
from pathlib import Path

import pytest
import yaml
from alembic import command
from alembic.config import Config

from app.core import daily_validity
from app.core.config import get_settings
from app.db.downgrade_guard import DISPOSABLE_TABLES
from app.models import derived_invalidation
from app.services.dashboard_views import sleep_sessions
from app.services.interpretation.canonical_daily import METHOD, SELECTED_METHOD

ROOT = Path(__file__).resolve().parents[1]
MIGRATION = import_module("migrations.versions.20261213_0063_daily_validity")
PREVIOUS = MIGRATION.down_revision
REVISION = MIGRATION.revision
HEADING = f"## Daily validity method generation — {REVISION}\n"
ANCHOR = "daily-validity-method-generation--20261213_0063_daily_validity"
UPGRADE_ANCHOR = "upgrade-to-0063-with-services-stopped"
ISOLATION_ANCHOR = "writes-of-daily-inputs-need-read-committed"
# A stated duration: a number followed by a unit of time, in either language.
DURATION = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(?:ms|s|sec|seconds?|minutes?|min|hours?|h|saniye|dakika|saat|sn|dk)\b"
)


def read(path: str) -> str:
    return (ROOT / path).read_text(encoding="utf-8")


def flat(text: str) -> str:
    return " ".join(text.split())


def section(text: str, heading: str) -> str:
    """The text under heading, up to the next heading of the same or a higher level."""
    assert text.count(heading) == 1, heading
    level = len(heading.split(" ", 1)[0])
    body = text.split(heading, 1)[1]
    return re.split(rf"\n#{{1,{level}}} ", body, maxsplit=1)[0]


def migrations_0063() -> str:
    text = read("docs/MIGRATIONS.md")
    assert text.count(HEADING) == 1
    return text.split(HEADING, 1)[1].split("\n## ", 1)[0]


def paragraph(text: str, label: str) -> str:
    return flat(text.split(label, 1)[1].split("\n\n", 1)[0])


def names(text: str) -> set[str]:
    return set(re.findall(r"`([a-z_]+)`", text))


@pytest.fixture(scope="module")
def offline_locks():
    """The LOCK statements 0063 itself emits, in order, for each direction on PostgreSQL."""
    import io

    statements = {}
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATABASE_URL", "postgresql+asyncpg://health:health@postgres/health")
        get_settings.cache_clear()
        try:
            for direction, run, span in (
                ("upgrade", command.upgrade, f"{PREVIOUS}:{REVISION}"),
                ("downgrade", command.downgrade, f"{REVISION}:{PREVIOUS}"),
            ):
                buffer = io.StringIO()
                run(Config("alembic.ini", output_buffer=buffer), span, sql=True)
                statements[direction] = re.findall(
                    r"LOCK TABLE public\.(\w+) IN ([A-Z ]+?) MODE NOWAIT", buffer.getvalue()
                )
        finally:
            get_settings.cache_clear()
    return statements


def test_0063_section_and_runbook_point_at_each_other():
    assert read("docs/MIGRATIONS.md").count(HEADING) == 1
    assert f"RUNBOOK.md#{UPGRADE_ANCHOR}" in migrations_0063()
    assert f"MIGRATIONS.md#{ANCHOR}" in read("docs/RUNBOOK.md")
    assert f"docs/RUNBOOK.md#{UPGRADE_ANCHOR}" in read("CHANGELOG.md")


def test_upgrade_locks_are_the_ones_the_migration_takes(offline_locks):
    upgrade = offline_locks["upgrade"]
    assert upgrade[0] == ("alembic_version", "EXCLUSIVE")
    tables = upgrade[1:]
    assert [table for table, _ in tables] == sorted(MIGRATION._LOCKED_TABLES)
    exclusive = {table for table, mode in tables if mode == "EXCLUSIVE"}
    share_row = {table for table, mode in tables if mode == "SHARE ROW EXCLUSIVE"}
    assert exclusive | share_row == set(MIGRATION._LOCKED_TABLES)
    text = paragraph(migrations_0063(), "**Locks and downtime.**")
    assert text.startswith(
        "On PostgreSQL the upgrade first takes the Alembic stamp table EXCLUSIVE, "
        "then, in name order,"
    )
    head, rest = text.split(" EXCLUSIVE and ", 1)
    assert names(head) == exclusive
    listed, tail = rest.split(" SHARE ROW EXCLUSIVE, each with NOWAIT", 1)
    assert names(listed) == share_row
    assert "holds them until it commits, the backfill included" in tail


def test_downgrade_locks_are_the_ones_the_migration_takes(offline_locks):
    upgrade = dict(offline_locks["upgrade"][1:])
    downgrade = offline_locks["downgrade"]
    assert downgrade[0] == ("alembic_version", "EXCLUSIVE")
    modes = dict(downgrade[1:])
    access = {table for table, mode in modes.items() if mode == "ACCESS EXCLUSIVE"}
    exclusive = {table for table, mode in modes.items() if mode == "EXCLUSIVE"}
    share_row = {table for table, mode in modes.items() if mode == "SHARE ROW EXCLUSIVE"}
    assert access == {"raw_health_data", "google_summary_discordant_days"}
    assert exclusive == {"derived_days"}
    assert share_row == {table for table, mode in upgrade.items() if mode == "SHARE ROW EXCLUSIVE"}
    text = paragraph(migrations_0063(), "**Downgrade.**")
    before_access, rest = text.split(" ACCESS EXCLUSIVE ", 1)
    assert names(before_access.split("takes the stamp table EXCLUSIVE,", 1)[1]) == access
    middle = rest.split("), ", 1)[1].split(" EXCLUSIVE and the other tables above SHARE ROW", 1)
    assert names(middle[0]) == exclusive and len(middle) == 2
    assert "each with NOWAIT" in text


def test_refusals_are_quoted_from_the_migration():
    text = flat(migrations_0063())
    pending = f"{MIGRATION._PENDING} holds <n> row(s); {MIGRATION._PENDING_GUIDANCE}"
    assert f"`{pending}`" in text
    source = (ROOT / "migrations/versions/20261213_0063_daily_validity.py").read_text()
    assert 'f"{_PENDING} holds {pending} row(s); {_PENDING_GUIDANCE}"' in source
    isolation = "<level>".join(MIGRATION._ISOLATION_REFUSAL)
    assert f"`{isolation}`" in text
    assert 'raise RuntimeError(f"{_ISOLATION_REFUSAL[0]}{level}{_ISOLATION_REFUSAL[1]}")' in source
    assert "READ UNCOMMITTED, which PostgreSQL runs as READ COMMITTED, is accepted" in text
    assert "With `--sql`, the isolation and pending checks are written into the script" in text
    assert "SQLSTATE `55P03`" in text and "NOWAIT" in text
    # One Alembic transaction on PostgreSQL, except revisions that commit on their own.
    env = (ROOT / "migrations/env.py").read_text()
    assert "transaction_per_migration" not in env
    assert "autocommit_block" in read("migrations/versions/20261116_0041_reader_indexes.py")
    assert "On an update from 0062 the database stays at 0062." in text
    assert "(such as `20261116_0041_reader_indexes`) may already be committed" in text
    assert "leaves the database at the revision it started from" not in text
    # A cause of a lock refusal nobody has observed yet is named only as possible.
    for page in (migrations_0063(), read("docs/RUNBOOK.md"), read("CHANGELOG.md")):
        text = flat(section_or_all(page, "### Upgrade to 0063 with services stopped\n"))
        for sentence in re.split(r"(?<=[.;])\s", text):
            if re.search(r"autovacuum|otomatik vacuum", sentence, re.IGNORECASE):
                assert re.search(r"\b(can|possible|olabilir)\b", sentence), sentence


def section_or_all(text: str, heading: str) -> str:
    return section(text, heading) if heading in text else text


def test_a_refused_upgrade_during_a_cold_restore_keeps_the_staged_target():
    source = read("scripts/restore_archive.py")
    committed = source.index('cold.advance("restore_committed")')
    # The restore is committed first; the core check that follows runs the migration.
    assert source.index("verify_core(target,", committed) > committed
    core = source.split("def verify_core(", 1)[1].split("\ndef ", 1)[0]
    migrated = core.index('with stage("migrate_failed"):')
    assert '("upgrade", "head")' in core[migrated : migrated + 400]
    handoff = read("scripts/recovery_handoff.py")
    assert "Cold receipt already exists" in handoff.split("def assert_new", 1)[1][:400]
    runbook = flat(section(read("docs/RUNBOOK.md"), "### Upgrade to 0063 with services stopped\n"))
    assert "a second `into-empty` into the same installation is refused" in runbook
    assert "Do not repeat the load" in runbook and "(#recover-onto-a-new-machine)" in runbook
    recover = flat(section(read("docs/RUNBOOK.md"), "### Recover onto a new machine\n"))
    assert "A failure after staging leaves a private cold journal" in recover
    assert "Choose a fresh project for any new restore attempt." in recover
    assert "RUNBOOK.md#recover-onto-a-new-machine" in migrations_0063()


def test_backfill_batches_and_log_line_match_the_migration():
    text = flat(migrations_0063())
    assert MIGRATION._BATCH == 10_000 and "batches of 10,000 raw rows in id order" in text
    source = (ROOT / "migrations/versions/20261213_0063_daily_validity.py").read_text()
    assert 'f"{revision}: {kind}: {scanned} rows read, {written} discordant, "' in source
    assert f"`{REVISION}: <data type>: <n> rows read, <m> discordant, <seconds>s`" in text
    assert MIGRATION._SIDE == "google_summary_discordant_days"
    assert MIGRATION._SIDE_INDEX in text and f"public.{MIGRATION._CIVIL_FUNCTION}" not in text
    assert f"`{MIGRATION._CIVIL_FUNCTION}(jsonb)`" in text
    assert all(f"`{name}`" in text for name in MIGRATION._SYNC_CONDITIONS)


def test_method_names_follow_the_code():
    text = flat(migrations_0063())
    assert MIGRATION._NEW_PREFIX == f"{SELECTED_METHOD}:" and METHOD == "source-daily/14"
    assert f"`{METHOD}`" in text and f"`{SELECTED_METHOD}:`" in text
    for historical in ("source-daily/12", MIGRATION._OLD_PREFIX):
        assert f"`{historical}`" in text
    architecture = flat(read("docs/ARCHITECTURE.md"))
    assert f"`derived` card with method `{SELECTED_METHOD}`" in architecture
    assert f"daily builder uses method `{METHOD}`" in architecture
    assert f"cached under `{SELECTED_METHOD}:`" in architecture
    assert "`source-daily/12` and `source-daily/13:` stay in the database" in architecture


@pytest.mark.parametrize("path", ["docs/UMAY_TRANSFER.md", "docs/PRIVACY.md", "docs/PRIVACY.tr.md"])
def test_umay_documents_name_the_current_and_historical_caches(path):
    text = flat(read(path))
    assert "`source-daily/12`" in text and "`source-daily/13`" in text
    assert "v13 " not in text and "v12 " not in text
    if not path.endswith(".tr.md"):
        assert f"`{SELECTED_METHOD}`" in text


MEASURED_0063 = (
    "On the maintainer's development machine the whole upgrade from v0.3.0 took 0.7 to 1.3 s on "
    "invented archives of one, three and six years and on one with 1.58 million step rows; "
    "slower disks were not measured"
)
MEASURED_0063_TR = (
    "Bakımcının geliştirme makinesinde v0.3.0'dan tüm yükseltme bir, üç ve altı yıllık uydurma "
    "arşivlerde ve 1,58 milyon adım satırlı bir arşivde 0,7 ile 1,3 sn sürdü; daha yavaş diskler "
    "ölçülmedi"
)


def lock_retry_seconds() -> int:
    """How long 0058 and 0059 retry their NOWAIT locks by default, read from their code."""
    counted = import_module("migrations.versions.20261024_0013_counted_views")
    caps = set()
    for name in ("20261204_0058_selected_dirty", "20261204_0059_selected_inputs"):
        source = read(f"migrations/versions/{name}.py")
        caps |= set(re.findall(r"timeout = min\(\S+_lock_timeout\(\)\), (\d+)\)", source))
        assert "could not lock the invalidation tables within {timeout}s" in source
    (cap,) = caps
    return int(min(counted._seconds(counted.LOCK_TIMEOUT), int(cap)))


def test_the_only_duration_stated_for_0063_is_the_measured_one():
    # Measured on 16 December 2026 (0053 -> 0063, invented archives, maintainer's development
    # machine). Any other duration, or this one without its limit, fails here.
    runbook = section(read("docs/RUNBOOK.md"), "### Upgrade to 0063 with services stopped\n")
    english, turkish = migrations_0063().split("### Türkçe ·", 1)
    assert DURATION.findall(english) == ["1.3 s"]
    assert MEASURED_0063 in flat(english)
    # The runbook also names the earlier revisions' lock retry, which a refusal from v0.3.0
    # usually shows; that duration and its quoted message come from 0058's and 0059's code.
    retry = lock_retry_seconds()
    assert sorted(DURATION.findall(runbook)) == sorted(["1.3 s", f"{retry} s", f"{retry}s"])
    assert MEASURED_0063 in flat(runbook)
    assert f"tries again for {retry} s and then stops" in flat(runbook)
    assert f"could not lock the invalidation tables within {retry}s" in flat(runbook)
    assert DURATION.findall(turkish) == ["1,3 sn"]
    assert MEASURED_0063_TR in flat(turkish)


def test_no_document_describes_a_repair_command():
    pages = [*sorted((ROOT / "docs").rglob("*.md")), ROOT / "CHANGELOG.md", ROOT / "README.md"]
    # The 0063 heading's own anchor is the only other spelling of the words.
    command_name = re.compile(r"daily-validity(?!-method-generation--20261213)")
    assert [p.name for p in pages if command_name.search(p.read_text(encoding="utf-8"))] == []


def test_upgrade_steps_match_compose():
    compose = yaml.safe_load(read("docker-compose.yml"))["services"]
    runbook = section(read("docs/RUNBOOK.md"), "### Upgrade to 0063 with services stopped\n")
    stopped = re.search(r"docker compose stop ([\w -]+?)\s+#", runbook)[1].split()
    assert stopped == ["app", "plugin-migrations"]
    assert all(name in compose for name in stopped)
    # The app waits for the migration: a failed migrate keeps it stopped.
    assert compose["app"]["depends_on"]["migrate"] == {
        "condition": "service_completed_successfully"
    }
    assert "alembic upgrade head" in " ".join(compose["migrate"]["command"])
    assert f"expect {PREVIOUS}" in runbook and f"expect {REVISION}" in runbook
    assert "nothing checks first that the services are stopped" in flat(runbook)


def test_isolation_refusal_is_quoted_from_the_triggers():
    live, frozen = derived_invalidation.FRESH_SNAPSHOT_FENCE, MIGRATION._FRESH_SNAPSHOT_FENCE
    assert live == frozen
    assert "NOT IN ('read committed', 'read uncommitted')" in live
    assert "ERRCODE = '25000'" in live
    prefix = "derived day inputs are written under read committed only (this transaction: "
    assert f"'{prefix}'" in live
    text = flat(section(read("docs/RUNBOOK.md"), "## Writes of daily inputs need READ COMMITTED\n"))
    assert f"SQLSTATE `25000` and the message `{prefix}repeatable read)`" in text
    assert "READ UNCOMMITTED, which PostgreSQL runs as READ COMMITTED, is accepted" in text
    assert "a value other than `read committed` or `read uncommitted` is a fixed default" in text
    # The fence's acceptance, said wherever its refusal is.
    accepted = "READ UNCOMMITTED, which PostgreSQL runs as READ COMMITTED, is accepted"
    english, turkish = flat(migrations_0063()).split("### Türkçe · ", 1)
    assert f"writes anything; {accepted}" in english
    kabul = "PostgreSQL'in READ COMMITTED olarak çalıştırdığı READ UNCOMMITTED kabul edilir"
    assert f"olmayan bir işlemi reddeder; {kabul}" in turkish
    changelog = flat(read("CHANGELOG.md"))
    assert f"read committed only (this transaction: …)`); {accepted}." in changelog
    assert f"(SQLSTATE `25000`); {kabul}." in changelog
    # The owner's SHOW and the role and database settings, the runtime login's included.
    assert "That shows the owner login `health` only" in text
    assert "FROM pg_db_role_setting s" in text
    assert "A row whose value is `read committed` or `read uncommitted` is harmless." in text
    assert "remove that setting for the login and database it names, and only there" in text
    # Three kinds of session. The candidate's migration child gets logging options only, so the
    # owner login's default reaches it; the two writer sessions pin read committed.
    from scripts import package_candidate

    assert "default_transaction_isolation" not in package_candidate._PRIVATE_SETTINGS
    assert 'environment["HEALTHOS_CANDIDATE_OPTIONS"] = _PRIVATE_SETTINGS' in read(
        "scripts/package_candidate.py"
    )
    for phrase in (
        "**The runtime login** (`POSTGRES_APP_USER`, the app)",
        "**The owner login** (`health`: `migrate`, `provision-app-role`, backups)",
        "Package loading migrates its private candidate, a new database, as this login with only "
        "logging options added",
        "**The package loader's two writer sessions**",
        "A setting on one login does not reach the other",
    ):
        assert phrase in text, phrase
    # A restore loads a whole dump in one transaction: data first, triggers in post-data.
    from scripts import restore_archive

    flags = restore_archive.RESTORE_FLAGS
    assert "--single-transaction" in flags
    assert not {"--data-only", "--section=data", "--disable-triggers"} & set(flags)
    assert "A restore is not refused, because `pg_restore` loads the data before it creates" in text
    assert f"RUNBOOK.md#{ISOLATION_ANCHOR}" in read("docs/MIGRATIONS.md")


def test_every_disposable_table_is_listed_with_downgrades_that_drop_rows():
    assert MIGRATION._SIDE in DISPOSABLE_TABLES
    listed = read("docs/MIGRATIONS.md").split("- Dropped even with rows", 1)[1].split("\n- ", 1)[0]
    assert sorted(name for name in DISPOSABLE_TABLES if f"`{name}`" not in listed) == []
    # 0053's downgrade drops its table with no check of its own: the guard alone decides.
    source = read("migrations/versions/20261128_0053_pending_misses.py")
    downgrade = source.split("def downgrade() -> None:", 1)[1]
    assert "op.drop_table(TABLE)" in downgrade and "count" not in downgrade.lower()
    assert 'TABLE = "raw_health_data_pending_misses"' in source


def test_daily_value_rule_matches_the_shared_sign_rule():
    assert daily_validity._ZERO_ALLOWED == {"steps", "sleep_seconds"}
    assert daily_validity._POSITIVE_ONLY == {"resting_bpm", "hrv_ms", "spo2"}
    text = flat(read("docs/reference/data-safety.md"))
    assert "Zero counts for steps and for measured time asleep in a positive interval." in text
    assert "Resting heart rate, HRV and SpO₂ must be above zero." in text
    assert "Dinlenme nabzı, HRV ve SpO₂ sıfırdan büyük olmalıdır." in text


def test_three_hours_qualify_for_main_sleep():
    assert sleep_sessions.MAIN_SLEEP_MIN_SECONDS == 3 * 3600
    source = Path(sleep_sessions.__file__).read_text()
    assert ">= MAIN_SLEEP_MIN_SECONDS" in source
    changelog = flat(read("CHANGELOG.md"))
    assert "Exactly three hours qualifies for automatic main sleep." in changelog
    assert "Tam üç saat otomatik ana uyku sayılır." in changelog


def test_known_midnight_limitation_is_the_strict_expected_failure():
    path, name = (
        "tests/test_daily_admission_members.py",
        "test_known_limitation_midnight_rollback_day_window",
    )
    architecture = flat(read("docs/ARCHITECTURE.md"))
    assert f"`{name}` in `{path}`" in architecture and "`America/Goose_Bay`" in architecture
    source = read(path)
    decorator = source.split(f"async def {name}(", 1)[0].rsplit("@pytest", 1)[1]
    assert decorator.startswith(".mark.xfail(") and "strict=True" in decorator
    from support.daily_admission import MIDNIGHT_FOLD_CASES

    # The zones the text calls unaffected are permanent passing cases of the same check.
    assert {"America/Goose_Bay", "Europe/Brussels", "UTC"} <= set(MIDNIGHT_FOLD_CASES)
    for text in (architecture, flat(read("CHANGELOG.md"))):
        assert "02:00 or 03:00" in text


EXPORT_HEADING = "### Packages written before 0063 (daily context /1)\n"
EXPORT_HEADING_TR = "### Türkçe · 0063'ten önce yazılan paketler (günlük bağlam /1)\n"
EXPORT_ANCHOR = "packages-written-before-0063-daily-context-1"


def export_guidance() -> tuple[str, str]:
    page = read("docs/reference/export.md")
    return section(page, EXPORT_HEADING), section(page, EXPORT_HEADING_TR)


def test_export_guidance_names_the_context_this_version_writes():
    import inspect

    from app.services.archive.package import writer
    from app.services.dashboard_views.package_checks import PackageDayContext

    written = re.search(r'"daily": "([^"]+)"', inspect.getsource(PackageDayContext.manifest))[1]
    assert written == "dashboard_selected_days/2"
    assert '"format_version": 1,' in inspect.getsource(writer)
    english, turkish = (flat(text) for text in export_guidance())
    for text in (english, turkish):
        assert f"`{written}`" in text and "`read_context.methods.daily`" in text
        assert "`format_version`" in text and "`1`" in text and "`replay_unsupported`" in text
    # The previous exporter's /1, exactly, is one of the preflight's refused contexts.
    from test_package_preflight import _CONTEXT_EDITS

    assert _CONTEXT_EDITS["parent_v1"] == [
        (("read_context", "methods", "daily"), "dashboard_selected_days/1")
    ]
    assert "`dashboard_selected_days/1`" in english and "`dashboard_selected_days/1`" in turkish


def test_no_published_package_restore_command():
    import typer.main

    from app.cli.main import app

    def walk(command, prefix=""):
        for name, sub in getattr(command, "commands", {}).items():
            yield prefix + name
            yield from walk(sub, prefix + name + " ")

    commands = set(walk(typer.main.get_command(app)))
    assert {name for name in commands if "package" in name} == {"export-package", "verify-package"}
    assert not {name for name in commands if re.search(r"restore|load|import-package", name)}
    for script in ("scripts/package_candidate.py", "scripts/package_target.py"):
        assert "__main__" not in read(script)
    english, turkish = (flat(text) for text in export_guidance())
    assert "has a published command that restores a package" in english
    assert "`export-package` and `verify-package`" in english
    assert "geri yükleyen yayımlanmış bir komut vardır" in turkish


def test_retained_methods_block_a_v2_replay_as_the_guidance_says():
    # The behaviour is the partition pair's (tests/support/g_method_partition.py); the text
    # names the same methods and the same declared reason.
    source = read("tests/support/g_method_partition.py")
    assert 'assert limitations == {"derived_day_method": 3}' in source
    assert "test_daily_retained_method_partition" in read("tests/test_daily_validity.py")
    english, turkish = (flat(text) for text in export_guidance())
    for text in (english, turkish):
        assert "`derived_day_method`" in text
        for method in ("`source-daily/12`", "`source-daily/13:…`", "`source-daily/15:…`"):
            assert method in text
    assert "Re-exporting does not guarantee a restore" in english
    assert "Yeniden dışa aktarmak geri yüklemeyi garanti etmez" in turkish


async def test_manifest_command_reads_both_versions_and_names_no_commit(
    sessions, monkeypatch, tmp_path
):
    import asyncio
    import subprocess
    import sys

    from support.g_method_partition import prepare_export
    from support.migration_chain import HEAD
    from test_package_options import archive_at

    from app.cli.package_checks import daily_checks
    from app.core.config import Settings
    from app.services.archive.package import export

    english, turkish = export_guidance()
    commands = [
        re.search(r"```sh\n(python3 -c .+?)\n```", text, re.S)[1] for text in (english, turkish)
    ]
    assert commands[0] == commands[1]
    await prepare_export(sessions, monkeypatch, tmp_path)
    checks = daily_checks(Settings(_env_file=None), timezone="Europe/Brussels")
    with await archive_at(sessions, export.ExportOptions(), checks) as package:
        manifest = json.loads(package.read("MANIFEST.json"))
        target = tmp_path / "history.zip"
        package.fp.seek(0)
        target.write_bytes(package.fp.read())
    # The manifest names the version, schema head and plugin revisions, never the commit that
    # wrote it; both guides name exactly those fields.
    assert set(manifest["application"]) == {"version", "alembic_heads", "plugin_revisions"}
    for text in (flat(english), flat(turkish)):
        assert set(re.findall(r"`application\.(\w+)`", text)) == set(manifest["application"])
    assert "names only `application" not in flat(english)
    assert "yalnız `application" not in flat(turkish)
    argv = shlex.split(commands[0].replace("/private/export/history.zip", str(target)))
    assert argv[0] == "python3"
    shown = await asyncio.to_thread(
        subprocess.run, [sys.executable, *argv[1:]], capture_output=True, text=True, check=True
    )
    version = manifest["application"]["version"]
    assert shown.stdout.split() == ["1", "dashboard_selected_days/2", version, HEAD]


def test_upgrade_note_records_the_writing_revision_before_the_update():
    runbook = section(read("docs/RUNBOOK.md"), "### Upgrade to 0063 with services stopped\n")
    steps = re.search(r"```sh\n(.+?)\n```", runbook, re.S)[1].splitlines()
    position = {line.split("#", 1)[0].strip(): index for index, line in enumerate(steps)}
    # The checkout moves to the release tag (an installer checkout has no branch to pull).
    (update,) = [step for step in position if step.startswith("git fetch --tags && git checkout v")]
    for before in (
        "git rev-parse HEAD",
        "docker image tag healthos-app:latest healthos-app:before-0063",
    ):
        assert position[before] < position[update]
        assert position[before] < position["docker compose build app"]
    # The build replaces the one image tag the app and the migration both run.
    compose = yaml.safe_load(read("docker-compose.yml"))["services"]
    assert compose["app"]["image"] == compose["migrate"]["image"]
    assert compose["app"]["image"].endswith("-app:latest") and "build" in compose["app"]
    assert f"reference/export.md#{EXPORT_ANCHOR}" in runbook
    # Today's checkout and image are candidates for the writer unless provenance is known.
    assert "they are only candidates for the writer" in flat(runbook)
    english, turkish = (flat(text) for text in export_guidance())
    assert "Today's checkout and image are only candidates for that revision" in english
    assert "(its provenance), record them as candidates, not as the writer" in english
    assert "Bugünkü çalışma kopyası ve imaj o sürüm için yalnız birer adaydır" in turkish


def test_the_one_off_migration_output_is_kept():
    runbook = section(read("docs/RUNBOOK.md"), "### Upgrade to 0063 with services stopped\n")
    steps = re.search(r"```sh\n(.+?)\n```", runbook, re.S)[1].splitlines()
    migrate = [line for line in steps if line.startswith("docker compose run --rm migrate")]
    assert [line.split("#", 1)[0].strip() for line in migrate] == [
        "docker compose run --rm migrate 2>&1 | tee migrate-0063.log"
    ]
    # The status line after it, not the pipe, says whether 0063 ran.
    after = steps[steps.index(migrate[0]) + 1]
    assert after.startswith("docker compose run --rm --no-deps -T migrate alembic current")
    assert f"expect {REVISION}" in after
    text = flat(runbook)
    assert "read `migrate-0063.log`" in text and "read `docker compose logs migrate`" not in text
    assert "`run --rm` removes the container with its log" in text
    for page in (migrations_0063(),):
        assert "(`docker compose logs migrate`)" not in page
    assert "which the runbook keeps in a file" in flat(migrations_0063())
    assert "runbook bu çıktıyı bir dosyada saklar" in flat(migrations_0063())


def test_the_civil_index_limits_and_the_extractor_replacement_are_stated():
    page = section(read("docs/RUNBOOK.md"), "## Civil-day index of Google daily summaries\n")
    text = flat(page)
    # verify reads the index and the raw records, never derived_days.
    source = read("app/services/archive/archive_verification.py")
    assert "derived_days" not in source and "DerivedDay" not in source
    assert "derived_days" not in read("app/services/archive/civil_index_verification.py")
    limits = paragraph(page, "**Limits.**")
    for phrase in (
        "are not meant to be edited by hand",
        "reports a wrong or missing key on the `civil-day index` line",
        "a key moved to another date makes that day read 59",
        "`healthos verify` does not read `derived_days`",
        "is not reported, and the day's old result stays current",
        "a stored result replaced by hand with one that is consistent with itself",
        "A result altered without that consistency is noticed when it is read",
        "after the block all three cases read the right value",
    ):
        assert phrase in limits, phrase
    notes = flat(read("CHANGELOG.md"))
    assert "does not notice every hand edit of its own derived tables" in notes
    assert "`changed:` line that names `result` or `arguments`" in text
    assert "`cannot change name of input parameter`" in text
    assert "first establish that the function is the one HealthOS installed" in text
    assert text.index("pg_get_userbyid(p.proowner)") < text.index("DROP FUNCTION public.")


def test_the_civil_index_repair_confirms_its_target_first():
    repair = section(read("docs/RUNBOOK.md"), "## Civil-day index of Google daily summaries\n")
    steps = repair.split("**Repair (operator SQL: HealthOS does not run it).**", 1)[1]
    first = flat(steps.split("\n2. ", 1)[0])
    assert "1. Before any DDL, confirm the target" in first
    assert "`docker compose ls`" in first and "system_identifier, current_database()" in first
    assert f"must print `{REVISION} (head)`, or a later revision" in first
    assert "Never run these steps on 0062" in first
    # The confirmation comes before the extractor install, the first DDL.
    assert steps.index("Before any DDL") < steps.index("civil-extractor.sql")
    assert f"docs/reference/export.md#{EXPORT_ANCHOR}" in read("CHANGELOG.md")


def test_package_loading_writers_set_read_committed(monkeypatch):
    """The sentence is about the two sessions that WRITE the candidate, read here as they are
    opened: the loader's owner connection and the rebuild engine's options."""
    import inspect

    from app.cli import package_rebuild
    from scripts import package_candidate

    seen = {}

    def connect(_url, **kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop before connecting")

    monkeypatch.setattr(package_candidate.psycopg, "connect", connect)
    made = type("Made", (), {"url": type("Url", (), {"render_as_string": lambda *_a, **_k: "x"})()})
    with pytest.raises(RuntimeError, match="stop before connecting"):
        with package_candidate.owner_connection(made()):
            pass
    isolation = r"-c default_transaction_isolation=read\ committed"
    assert isolation in seen["options"]
    assert isolation in package_rebuild.rebuild_session_options("example_loader")
    rebuild = inspect.getsource(package_rebuild._rebuild_on)
    assert "settings = rebuild_session_options(role)" in rebuild
    assert 'connect_args={"options": settings' in rebuild


CIVIL_HEADING = "## Civil-day index of Google daily summaries\n"


def test_civil_index_lines_are_the_ones_verify_prints():
    from app.models import google_civil_days
    from app.services.archive import civil_index_verification, raw_history_verification

    page = section(read("docs/RUNBOOK.md"), CIVIL_HEADING)
    (shown,) = re.findall(r"```text\n(.+?)\n```", page, re.S)
    prefix = f"damaged schema: civil-day extractor {google_civil_days.EXTRACTOR.signature}"
    name = google_civil_days.EXTRACTOR.name
    assert shown.splitlines() == [
        f"{prefix} missing",
        f"{prefix} not unique: <n> functions named {name}",
        f"{prefix} changed: <fields>",
        "civil-day index: <n> discordant daily summaries without their key, "
        "<m> obsolete or extra keys",
    ]
    source = inspect_source(raw_history_verification.civil_extractor_errors)
    for shape in (
        'f"{prefix} missing"',
        'f"{prefix} not unique: {len(rows)} functions named',
        'f"{prefix} changed: {',
        '.join(changed)}"',
    ):
        assert shape in source
    membership = inspect_source(civil_index_verification.verify_civil_index)
    assert 'f"civil-day index: {missing} discordant daily summaries without their key, "' in (
        membership
    )
    fields = flat(page).split("`<fields>` lists what differs among ", 1)[1].split(".", 1)[0]
    # At 0062 the table is absent: the line the check prints instead, quoted from its source.
    assert 'f"civil-day index {side.__tablename__} missing: "' in membership
    assert '"run `alembic upgrade head` before verifying"' in membership
    assert (
        f"civil-day index {google_civil_days.TABLE} missing: run `alembic upgrade head` "
        "before verifying"
    ) in flat(page)
    assert fields.replace(" and ", ", ").split(", ") == list(google_civil_days.EXTRACTOR_FIELDS)


def inspect_source(function) -> str:
    import inspect

    return inspect.getsource(function)


def test_civil_index_triggers_write_only_the_index():
    """ "Raw records are not affected": the sync body writes the index table and nothing else."""
    from app.models import google_civil_days

    body = google_civil_days.SYNC_BODY
    targets = set(re.findall(r"\b(?:INSERT INTO|UPDATE)\s+(?!SET\b)([\w.]+)", body))
    assert targets == {f"public.{google_civil_days.TABLE}"}
    page = flat(section(read("docs/RUNBOOK.md"), CIVIL_HEADING))
    assert "Raw records are not affected: the triggers write only the index" in page
    assert "even when `healthos verify` reports no `civil-day index` line" in page
    assert "The repair is proven only by a successful run (exit 0)" in page
    assert "the correct ones included; each is built again on its next read" in page
