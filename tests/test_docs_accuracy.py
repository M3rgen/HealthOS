"""Recurring documentation errors that are cheap to prevent."""

import re
import subprocess
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from app.core.config import Settings
from scripts.check_documentation import missing_migration_notes, missing_repository_paths
from scripts.verify_configuration import parse_env

ROOT = Path(__file__).resolve().parents[1]


def test_bridge_runbook_uses_readiness_notification():
    text = (ROOT / "docs/RUNBOOK.md").read_text(encoding="utf-8")
    section = text.split("## Restart the Umay bridge\n", 1)[1].split("\n## ", 1)[0]
    assert "Type=simple" not in section
    assert "Type=notify" in section
    assert "READY=1" in section


@pytest.mark.parametrize("name", ["docs/RUNBOOK.md", "docs/DEPLOYMENT.md"])
def test_bridge_login_uses_device_auth_and_service_home(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    command = (
        "sudo -u healthos-bridge env HOME=/var/lib/healthos-bridge "
        "CODEX_HOME=/var/lib/healthos-bridge /usr/local/bin/codex login "
        "-c cli_auth_credentials_store=file"
    )
    lines = {line.strip() for line in text.splitlines()}
    assert f"{command} --device-auth" in lines
    assert f"{command} status" in lines


def test_bridge_uv_installation_refers_to_project_requirement():
    text = (ROOT / "docs/DEPLOYMENT.md").read_text(encoding="utf-8")
    section = text.split("## 9. Optional: the Umay bridge\n", 1)[1].split("\n## ", 1)[0]
    assert "required-version" in section
    assert "[tool.uv]" in section
    assert "[pyproject.toml](../pyproject.toml)" in section


def test_publication_hook_installation_is_only_in_maintainer_guide():
    contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    development = (ROOT / "docs/DEVELOPMENT.md").read_text(encoding="utf-8")
    publication = development.split("## Continuous integration and releases\n", 1)[1]
    assert "make hooks" not in contributing
    assert "make hooks" in publication
    assert "only for the maintainer clone that publishes `github-main` to GitHub" in publication
    # The rule is the hook's, not a property of GitHub: the sentence says who applies it.
    assert (
        "The hook lets a push to GitHub through only\nfor `github-main:main` or a release tag"
        in publication
    )
    assert "decides by the address Git pushes to" in publication
    assert "git config --local --add healthos.privatePushUrl <address>" in publication
    assert (
        "A push to an unknown target or a listed remote with `remote.<name>.receivepack`"
        in publication
    )


@pytest.mark.parametrize("name", ["README.md", "docker-compose.garmin.yml"])
def test_garmin_key_check_needs_no_host_account(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    assert "sudo -u '#10001'" not in text
    assert "sudo setpriv --reuid=10001 --regid=10001 --clear-groups test -r " in text
    assert "docker compose run --rm app healthos garmin-status" in text
    assert '"key_file_present": true' in text


def test_security_policy_links_to_private_vulnerability_reporting():
    text = (ROOT / "SECURITY.md").read_text(encoding="utf-8")
    reporting = text.split("## Reporting a vulnerability\n", 1)[1].split("\n## ", 1)[0]
    assert "https://github.com/M3rgen/HealthOS/security/advisories/new" in reporting


@pytest.mark.parametrize(
    "name",
    [
        "docs/reference/data-safety.md",
        "docs/RUNBOOK.md",
        "SECURITY.md",
        "scripts/restore.sh",
        "scripts/restore.ps1",
    ],
)
def test_restore_guidance_limits_the_drill_to_backups_the_operator_made(name):
    lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
    if name == "scripts/restore.sh":
        lines = [line.removeprefix("# ") for line in lines[: lines.index("set -euo pipefail")]]
    elif name == "scripts/restore.ps1":
        lines = lines[: lines.index("#>")]
    text = " ".join(" ".join(lines).split())
    assert "backups you made" in text
    assert "live PostgreSQL service as the database owner, a superuser" in text
    assert "Do not restore archives of unknown origin" in text
    assert "live database is untouched" not in text


@pytest.mark.parametrize(
    "name", ["README.md", "CONTRIBUTING.md", "docs/DEVELOPMENT.md", "docs/DEPLOYMENT.md"]
)
def test_guides_keep_dated_status_in_changelog(name):
    text = (ROOT / name).read_text(encoding="utf-8")
    stale_status = re.compile(
        r"\b(?:on|as\s+of|since)\s+\d{1,2}\s+[A-Za-z]+\s+\d{4}\b|\bNot\s+yet\s+proven\b",
        re.IGNORECASE,
    )
    matches = [
        (text.count("\n", 0, match.start()) + 1, match.group())
        for match in stale_status.finditer(text)
    ]
    assert matches == [], f"{name}: move dated status to CHANGELOG.md: {matches}"


# Letters that occur in Turkish words but not in English ones.
TURKISH_LETTERS = re.compile(r"[ğşıİĞŞ]")
MAX_TURKISH_LINES = 8
TURKISH_FILES = ("app/personas/",)  # The persona's own text is Turkish by design.


def turkish_prose_lines(text: str) -> list[int]:
    """Line numbers with Turkish outside code, quotes and bold UI strings, and outside a
    deliberately labelled Turkish section."""
    lines: list[int] = []
    fenced = in_turkish_section = False
    for number, line in enumerate(text.splitlines(), 1):
        if line.strip().startswith("```"):
            fenced = not fenced
            continue
        if fenced:
            continue
        if line.startswith("#"):
            in_turkish_section = "Türkçe" in line
            continue
        if in_turkish_section:
            continue
        prose = re.sub(r"`[^`]*`|\"[^\"]*\"|\*\*[^*]*\*\*", "", line)
        if TURKISH_LETTERS.search(prose):
            lines.append(number)
    return lines


# Directory patterns from .gitignore, kept explicit so archives need no Git metadata.
MARKDOWN_EXCLUDED_DIRS = (
    ".git",
    ".venv",
    "node_modules",
    ".pytest_cache",
    "backups",
    "backup-status",
    "reports",
    "sast",
    "secrets",
    ".docker-public",
    ".test-tmp*",
    ".compose-smoke-*",
    ".uv-tool",
    ".python",
    ".uv-cache",
    ".venv-runtime-test",
    "__pycache__",
    ".ruff_cache",
    "dist",
    "*.egg-info",
    "htmlcov",
)
MARKDOWN_EXCLUDED_PATHS = (
    "deploy/cloudflare/credentials",
    "docs/design",
    "frontend/.test-output",
    "app/static",
)


def tracked_markdown(root: Path = ROOT) -> list[str]:
    try:
        listed = subprocess.run(
            ["git", "ls-files", "--", "*.md"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.split()
    except (FileNotFoundError, subprocess.CalledProcessError):
        listed = []
        for path in root.rglob("*.md"):
            relative = path.relative_to(root)
            if any(
                fnmatchcase(part, pattern)
                for part in relative.parts[:-1]
                for pattern in MARKDOWN_EXCLUDED_DIRS
            ) or any(
                relative.as_posix().startswith(f"{prefix}/") for prefix in MARKDOWN_EXCLUDED_PATHS
            ):
                continue
            if path.is_file():
                listed.append(relative.as_posix())
    return [
        name
        for name in listed
        if not name.endswith(".tr.md") and not name.startswith(TURKISH_FILES)
    ]


def test_turkish_prose_detection_ignores_literal_ui_strings():
    assert turkish_prose_lines('The **Cihazlarım** panel, `Eşitleme` and "Sağlık" stay.') == []
    assert turkish_prose_lines("Kapsama raporu tamamlandı, doğrulama bakımcıda.") == [1]
    assert turkish_prose_lines("## Türkçe özet\n\nBu bölüm bilerek Türkçedir.") == []


def test_documentation_outside_tr_md_files_is_english():
    problems = {
        name: found
        for name in tracked_markdown()
        if len(found := turkish_prose_lines((ROOT / name).read_text(encoding="utf-8")))
        > MAX_TURKISH_LINES
    }
    assert problems == {}, "Translate to English, or rename the file *.tr.md"


def test_every_setting_and_template_variable_is_documented():
    documented = (ROOT / "docs/reference/config.md").read_text(encoding="utf-8")
    tokens = set(re.findall(r"`([A-Z][A-Z0-9_]+\*?)`", documented))
    prefixes = tuple(token[:-1] for token in tokens if token.endswith("*"))
    names = {name.upper() for name in Settings.model_fields} | set(parse_env(ROOT / ".env.example"))
    missing = sorted(name for name in names if name not in tokens and not name.startswith(prefixes))
    assert missing == []


@pytest.mark.parametrize(
    "setting,default,label",
    [
        ("APPLE_IMPORT_MAX_UPLOAD_BYTES", 8 * 1024**3, "8 GiB"),
        ("APPLE_IMPORT_MAX_UNCOMPRESSED", 16 * 1024**3, "16 GiB"),
    ],
)
def test_apple_import_limits_match_settings_template_and_reference(setting, default, label):
    documented = (ROOT / "docs/reference/config.md").read_text(encoding="utf-8")
    row = next(line for line in documented.splitlines() if f"`{setting}`" in line)
    assert f"default {label}, range 1 MiB–64 GiB" in row
    field = Settings.model_fields[setting.lower()]
    assert field.default == default
    assert parse_env(ROOT / ".env.example")[setting] == str(default)


def test_every_openapi_path_is_documented(monkeypatch):
    from app import main

    monkeypatch.setenv("HEALTHOS_SOURCES", "google,garmin,apple")
    settings = Settings(_env_file=None, app_env="test")
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    paths = main.create_app().openapi()["paths"]
    documented = (ROOT / "docs/reference/api.md").read_text(encoding="utf-8")

    def normalize(path):
        return re.sub(r"\{[^}]+\}", "{}", path)

    mentioned = {normalize(path) for path in re.findall(r"`[A-Z]+ (/[^`?\s]+)", documented)}
    missing = sorted(path for path in paths if normalize(path) not in mentioned)
    assert missing == [], f"Undocumented OpenAPI paths ({len(paths)} total): {missing}"


def test_every_reconciliation_setting_is_documented_by_full_name():
    documented = (ROOT / "docs/reference/config.md").read_text(encoding="utf-8")
    tokens = set(re.findall(r"\b[A-Z][A-Z0-9_]+\b", documented))
    names = {name.upper() for name in Settings.model_fields if name.startswith("reconciliation_")}
    assert names <= tokens, sorted(names - tokens)


def test_every_migration_revision_is_documented():
    assert missing_migration_notes(ROOT) == []


def test_inline_repository_paths_resolve():
    assert missing_repository_paths(ROOT) == []


def test_archive_import_recipe_uses_owner_role():
    text = (ROOT / "docs/RUNBOOK.md").read_text(encoding="utf-8")
    section = text.split("## Import payload versions from archive dumps\n", 1)[1]
    section = section.split("\n## ", 1)[0]
    assert "exec -T app healthos import-versions" not in section
    command = "docker compose run --rm --no-deps -T migrate healthos import-versions"
    for options in (" --dry-run", ""):
        assert f"{command} --from-db health_archive{options} </dev/null" in section


def test_architecture_does_not_place_sqlite_ownership_in_runtime():
    text = (ROOT / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
    sentences = re.split(r"(?<=[.!?])\s+", text)
    assert not any(
        "app/sync/ownership.py" in sentence and "sqlite" in sentence.lower()
        for sentence in sentences
    )


def test_architecture_service_module_count_matches_implementations():
    text = (ROOT / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
    counts = re.findall(r"\b(\d+)\s+implementation modules\b", text)
    actual = sum(path.stem != "__init__" for path in (ROOT / "app/services").glob("*/*.py"))
    assert all(int(count) == actual for count in counts), (counts, actual)


@pytest.mark.parametrize("error", [FileNotFoundError, subprocess.CalledProcessError(128, "git")])
def test_markdown_fallback_excludes_generated_directories(tmp_path, monkeypatch, error):
    for directory in (
        ".git",
        ".venv",
        "nested/node_modules",
        "nested/.venv",
        ".pytest_cache",
        "frontend/.test-output",
        "backups",
        "backup-status",
        "reports",
        "sast",
        "docs/design",
        "deploy/cloudflare/credentials",
        "app/static",
        "secrets",
        ".test-tmp-example",
        ".compose-smoke-example",
        "package.egg-info",
        ".uv-cache",
    ):
        path = tmp_path / directory / "generated.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("generated", encoding="utf-8")
    for name in ("README.md", "README.tr.md", "app/personas/umay.md"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("documentation", encoding="utf-8")

    def unavailable(*args, **kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", unavailable)
    assert tracked_markdown(tmp_path) == ["README.md"]


def test_markdown_archive_matches_git_listing(tmp_path):
    repository, archive_root = tmp_path / "repository", tmp_path / "archive"
    repository.mkdir()
    archive_root.mkdir()

    def git(*args):
        return subprocess.run(["git", *args], cwd=repository, check=True, capture_output=True)

    git("init")
    for name in ("README.md", "docs/guide.md", "README.tr.md", "app/personas/umay.md"):
        path = repository / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("documentation", encoding="utf-8")
    git("add", ".")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        "Archive fixture",
    )
    archive = tmp_path / "source.tar"
    git("archive", "HEAD", "-o", str(archive))
    subprocess.run(["tar", "-xf", str(archive), "-C", str(archive_root)], check=True)
    assert not (archive_root / ".git").exists()
    assert set(tracked_markdown(archive_root)) == set(tracked_markdown(repository))
    generated = archive_root / "nested/node_modules/generated.md"
    generated.parent.mkdir(parents=True)
    generated.write_text("generated", encoding="utf-8")
    assert set(tracked_markdown(archive_root)) == set(tracked_markdown(repository))


def test_metric_history_standard_distinguishes_entry_and_cumulative_limits():
    standard = (ROOT / "docs/plugins/STANDARD.md").read_text(encoding="utf-8")
    paragraph = next(
        block for block in standard.split("\n\n") if "128 KiB" in block and "16,384" in block
    )
    sentences = " ".join(paragraph.split()).split(". ")
    assert any(
        "128 KiB" in sentence and "`metric_output_budget`" in sentence for sentence in sentences
    )
    assert any(
        "16,384" in sentence and "65,536" in sentence and "`history_quota`" in sentence
        for sentence in sentences
    )


def test_combined_health_standard_documents_the_daily_contract():
    from app.core.plugin_health_contract import DAILY_METRICS, MEASURES

    standard = (ROOT / "docs/plugins/STANDARD.md").read_text(encoding="utf-8")
    health = standard.split("### Combined health reads", 1)[1].split("### Core scheduler", 1)[0]
    signature = next(line for line in health.splitlines() if "call.health.daily(" in line)
    assert all(f'"{metric}"' in signature for metric in DAILY_METRICS)
    for metric in ("steps", "spo2"):
        unit, definitions = MEASURES[metric]
        assert all(f"`{value}`" in health for value in (unit, *definitions))
    assert "`oxygen_saturation`" in health and "`unsupported_metric`" in health
    assert "projection witness" in health and "physical raw record" in health
    assert "every accepted record that enters the selection" in health
    publication = standard.split("A top-level receipt selects", 1)[1].split(
        "The database is the source", 1
    )[0]
    assert "SpO₂" in publication and '`missing_reason="mixed_definition"`' in publication
    testkit = standard.split("For health fixtures", 1)[1].split("Run `pytest -q`", 1)[0]
    assert "`steps`" in testkit and "`spo2`" in testkit


def test_combined_health_standard_states_the_safe_integer_range():
    standard = (ROOT / "docs/plugins/STANDARD.md").read_text(encoding="utf-8")
    health = standard.split("### Combined health reads", 1)[1].split("### Core scheduler", 1)[0]
    assert "integer with magnitude greater than 2^53" in " ".join(health.split())


def test_plugin_standard_matches_sql_reply_limits():
    from app.core.plugin_sql_result import SQL_BYTES, SQL_COLUMNS, SQL_ROWS
    from app.core.plugin_wire_values import MAX_CHUNK

    standard = (ROOT / "docs/plugins/STANDARD.md").read_text(encoding="utf-8")
    sql = standard.split("### Bounded SQL results\n", 1)[1].split("\n\n### ", 1)[0]
    for bound in (
        f"{SQL_ROWS} rows",
        f"{SQL_COLUMNS} columns",
        f"{SQL_BYTES // 1024**2} MiB",
        f"{MAX_CHUNK // 1024} KiB",
    ):
        assert bound in sql


@pytest.mark.parametrize("name", ["docs/RUNBOOK.md", "docs/plugins/STANDARD.md"])
def test_plugin_docs_document_local_safe_mode_refusal(name):
    host = (ROOT / "app/cli/plugin_host.py").read_text(encoding="utf-8")
    documented = (ROOT / name).read_text(encoding="utf-8")
    assert 'raise PluginCommandError("safe_mode_active", 1)' in host
    assert "`safe_mode_active`" in documented


def test_plugin_recovery_documents_worker_failure_marker_directory(tmp_path):
    from app.services.operations.plugin_worker_ownership import WorkerFailureMarkers

    markers = WorkerFailureMarkers(tmp_path / "active")
    runbook = (ROOT / "docs/RUNBOOK.md").read_text(encoding="utf-8")
    recovery = runbook.split("## Plugin recovery point\n", 1)[1].split("\n## ", 1)[0]
    assert f"`{markers.root.relative_to(tmp_path).as_posix()}/`" in recovery


def test_plugin_runbook_does_not_describe_per_plugin_worker_lock_files():
    runbook = (ROOT / "docs/RUNBOOK.md").read_text(encoding="utf-8")
    assert not re.search(r"\.worker-\S*\.lock\b", runbook)


def test_monthly_isolated_restore_explains_literal_cli_and_evidence():
    runbook = (ROOT / "docs/RUNBOOK.md").read_text()
    reference = (ROOT / "docs/reference/data-safety.md").read_text()
    section = runbook.split("### Monthly isolated recovery drill", 1)[1].split(
        "### Scratch restore for comparison", 1
    )[0]
    assert "python3 -m scripts.restore_archive drill" in section
    assert "-- '/media/example/a $1.dump.age'" in section
    assert "HEALTHOS_RESTORE_FILE='/media/example/a $1.dump.age'" in section
    assert "--compare-live" in section and "SELECT-only" in section
    assert all(f"`{code}`" in section for code in range(4))
    sentence = (
        "The inventory proves the backup is complete and consistent with itself, "
        "not who produced it."
    )
    assert all(sentence in " ".join(page.split()) for page in (section, reference))


def test_cold_recovery_documents_ownership_evidence_and_writer_order():
    runbook = (ROOT / "docs/RUNBOOK.md").read_text()
    reference = (ROOT / "docs/reference/data-safety.md").read_text()
    section = runbook.split("### Recover onto a new machine", 1)[1].split(
        "### Scratch restore for comparison", 1
    )[0]
    assert "Do not restore archives of unknown origin." in section
    assert "database owner" in section and "superuser" in section
    assert "python3 -m scripts.restore_archive into-empty" in section
    assert "python3 -m scripts.restore_archive check-handoff" in section
    assert "-- '/media/example/a $1.dump.age'" in section
    assert all(f"`{code}`" in section for code in range(3))
    assert "rows committed" in section and "`ready.json`" in section
    expected = (
        "The inventory proves the backup is complete and consistent with itself, "
        "not who produced it."
    )
    for page in (section, reference):
        assert expected in " ".join(page.split())
        assert page.index("--action start-postgres") < page.index("--action restore-plugins")
        assert 'plugin_volume_backup.py restore "$dump"' not in page
        assert "verified core receipt" in page
    assert section.index("--running") < section.index("--action restore-plugins")
    assert section.index("--action restore-plugins") < section.index("--action backup")
    assert section.index("--action backup") < section.index("--action start-writers")
    assert not re.search(r"^\s*docker compose\s", section, re.MULTILINE)
    assert "Plaintext dumps need no key" in section
    assert "Older token formats" in section and "fresh consent" in section


def test_figure_provenance_describes_the_included_athlete_only():
    models = ROOT / "frontend/public/models"
    provenance = " ".join((models / "PROVENANCE.md").read_text(encoding="utf-8").split())
    licence = " ".join((models / "LICENSE.md").read_text(encoding="utf-8").split())
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    # How the included athlete was made stays documented, in the same words everywhere.
    assert "December 12, 2026, from a text description of a fictional person" in provenance
    assert "the texture is the athlete's crop of the generated image" in provenance
    assert "No asset library, base body or 3D generation service is in this file." in provenance
    assert "A female Atlas athlete is not included in this repository yet." in provenance
    for page in (licence, readme):
        assert "AI image generation" in page and "Blender scripts" in page
    # The page describes the shipped file, not the working files around it.
    for page in (provenance, licence):
        assert not re.search(r"\bsheet\b|\bhalf of\b|other figure|\bcolumns \d", page)
