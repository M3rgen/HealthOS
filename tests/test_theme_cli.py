"""``healthos theme``: add from a file, list and remove, without a network or a database."""

import json
import os

import pytest
from support.theme_packages import BUILT, PLAIN, entry, real_entry, theme, theme_list
from typer.testing import CliRunner

from app.cli import main as cli
from app.core.config import Settings
from app.core.theme_package import NAME_FORM, ThemeError
from app.services.operations.themes import InstalledThemes

RUNNER = CliRunner()


@pytest.fixture
def store(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    settings = Settings(_env_file=None, app_env="test", healthos_plugin_state_dir=state)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "SessionLocal", None)  # The command opens no database.
    return InstalledThemes(state)


def run(*arguments, **options):
    return RUNNER.invoke(cli.app, ["theme", *map(str, arguments)], **options)


def add(*arguments, **options):
    return run("add", *arguments, **options)


def test_every_real_theme_is_installed_from_standard_input(store):
    raw = theme_list(*map(real_entry, BUILT))
    result = add("-", input=raw)
    assert result.exit_code == 0, result.output
    assert [item["id"] for item in json.loads(result.stdout)["installed"]] == list(BUILT)
    assert [item.id for item in store.list()] == list(BUILT)


def test_named_themes_are_installed_from_a_file_and_replace_older_copies(store, tmp_path):
    path = tmp_path / "themes.json"
    path.write_bytes(theme_list(entry(), entry("kum")))
    assert add(path, "kum", "kum").exit_code == 0
    assert [item.id for item in store.list()] == ["kum"]
    path.write_bytes(theme_list(entry("kum", version="1.1.0")))
    assert add(path).exit_code == 0
    assert [item.version for item in store.list()] == ["1.1.0"]


@pytest.mark.parametrize(
    "raw, ids, status, message",
    [
        (
            theme_list(
                entry("deniz", PLAIN.replace("--page", "opacity")),
                entry("kum", PLAIN.replace("--page: #102030", "display: none; color: red")),
            ),
            [],
            1,
            "deniz: theme_refused: rule 15, opacity: Only the listed properties are set. Give the "
            "colour itself an opacity. (line 4)\n"
            "kum: theme_refused: rule 15, display: Only the listed properties are set. (line 4)\n"
            "kum: theme_refused: rule 22, color: The colour of text is solid. Allowed: one solid "
            "colour or inherit. (line 4)\n",
        ),
        *(
            (
                theme_list(entry(), entry("kum", PLAIN.replace("color-scheme: dark;", scheme))),
                [],
                1,
                "kum: theme_refused: rule 1, color-scheme: The package has every documented field, "
                "each in its documented form, and no other. Allowed: light in a package with "
                "light: true, dark in one with light: false, always one of them. (light)\n",
            )
            for scheme in ("", "color-scheme: light;")
        ),
        (
            theme_list(entry(), entry("kum", name={"tr": "Kum", "en": "NILE"})),
            [],
            1,
            "kum: theme_refused: rule 1: The package has every documented field, each in its "
            f"documented form, and no other. Allowed: {NAME_FORM}. (name)\n",
        ),
        (
            theme_list(entry(), entry("kum", healthos_min="8.0.0")),
            [],
            1,
            "kum: theme_incompatible\n",
        ),
        (
            theme_list(entry("nil"), entry("kum")),
            [],
            1,
            "theme_refused: rule 1: The package has every documented field, each in its "
            "documented form, and no other. (id)\n",
        ),
        (theme_list(entry()), ["deniz", "yok"], 2, "theme_not_listed: yok\n"),
        (
            theme_list(entry() | {"version": "x"}),
            [],
            1,
            "theme_refused: rule 1: The package has every documented field, each in its "
            "documented form, and no other. (version)\n",
        ),
        (b"", [], 1, None),
        (b"x" * 2_000_000, [], 1, None),
    ],
)
def test_one_refused_theme_installs_none(store, raw, ids, status, message):
    result = add("-", *ids, input=raw)
    assert result.exit_code == status
    assert result.stdout == ""
    assert message is None or result.stderr == message
    assert result.stderr.startswith(("deniz: ", "kum: ", "theme_"))
    assert store.list() == ()


def test_a_missing_file_and_unusable_storage_are_named(store, tmp_path):
    result = add(tmp_path / "absent.json")
    assert (result.exit_code, result.stderr) == (2, "theme_file_unavailable\n")
    store.state_root.rmdir()
    result = add("-", input=theme_list(entry()))
    assert (result.exit_code, result.stderr) == (
        1,
        "theme_storage_unavailable: nothing was changed\n",
    )


def test_an_older_version_needs_the_option_and_stops_the_whole_run(store):
    store.write(theme(version="2.0.0"))
    raw = theme_list(entry(), entry("kum"))
    result = add("-", input=raw)
    assert (result.exit_code, result.stderr) == (1, "theme_older: deniz\n")
    assert [item.version for item in store.list()] == ["2.0.0"]
    assert add("-", "--downgrade", input=raw).exit_code == 0
    assert [item.version for item in store.list()] == ["1.0.0", "1.0.0"]


def test_a_failed_run_says_what_it_left(store, monkeypatch):
    raw = theme_list(entry(), entry("kum"))

    def fail(ids):
        def write_all(*_, **__):
            raise ThemeError("theme_storage_unavailable", ids)

        monkeypatch.setattr(InstalledThemes, "write_all", write_all)
        return add("-", input=raw)

    result = fail(())
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == "theme_storage_unavailable: nothing was changed\n"
    result = fail(("deniz",))
    assert (result.exit_code, result.stdout) == (1, "")
    assert result.stderr == "theme_storage_unavailable: changed before the failure: deniz\n"


def test_list_shows_versions_and_damaged_copies(store):
    assert json.loads(run("list").stdout) == {"installed": [], "unusable": []}
    store.write_all([theme(), theme("kum", version="1.2.0")])
    (store.folder / "deniz.json").write_bytes(b"{")
    result = run("list")
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "installed": [{"id": "kum", "version": "1.2.0"}],
        "unusable": ["deniz"],
    }


def test_remove_deletes_the_named_themes_damaged_ones_included(store):
    store.write_all([theme(), theme("kum"), theme("yeni")])
    (store.folder / "deniz.json").write_bytes(b"{")
    result = run("remove", "deniz", "kum", "kum")
    assert (result.exit_code, json.loads(result.stdout)) == (0, {"removed": ["deniz", "kum"]})
    assert [item.id for item in store.list()] == ["yeni"]


@pytest.mark.parametrize("unknown", ["yok", "../state", "Deniz", ".."])
def test_remove_with_an_unknown_id_removes_nothing(store, unknown):
    result = run("remove", unknown)
    assert (result.exit_code, result.stderr) == (2, f"theme_not_installed: {unknown}\n")
    assert not store.folder.exists()
    store.write(theme())
    result = run("remove", "deniz", unknown)
    assert (result.exit_code, result.stderr) == (2, f"theme_not_installed: {unknown}\n")
    assert [item.id for item in store.list()] == ["deniz"]


def test_a_removal_that_fails_halfway_names_what_is_gone(store, monkeypatch):
    store.write_all([theme(), theme("kum")])
    unlink = os.unlink

    def fail(name, **options):
        if name == "kum.json":
            raise OSError
        unlink(name, **options)

    monkeypatch.setattr("app.services.operations.themes.os.unlink", fail)
    result = run("remove", "deniz", "kum")
    assert result.exit_code == 1
    assert result.stderr == "theme_storage_unavailable: changed before the failure: deniz\n"


def test_another_account_and_a_missing_directory_are_refused(store, monkeypatch):
    store.write(theme())
    with monkeypatch.context() as patch:
        owner = os.geteuid()
        patch.setattr("app.services.operations.themes.os.geteuid", lambda: owner + 1)
        for result in (run("list"), run("remove", "deniz"), add("-", input=theme_list(entry()))):
            assert result.exit_code == 1
            assert result.stderr.startswith("theme_storage_unavailable")
    assert [item.id for item in store.list()] == ["deniz"]
    store.state_root.rename(store.state_root.with_name("elsewhere"))
    for result in (run("list"), run("remove", "deniz")):
        assert result.exit_code == 1
        assert result.stderr.startswith("theme_storage_unavailable")
