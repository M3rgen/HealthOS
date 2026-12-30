"""What the undo record of a theme change relies on: the files it names are still the same ones, and
each step is on the disk before the next one counts on it. A stopped process alone shows neither."""

import os
import stat

import pytest
from support.theme_packages import entry, theme
from test_theme_transactions import interrupt

from app.core.theme_package import ThemeError, encoded
from app.services.operations import themes

OLD = theme()
NEW = theme(version="2.0.0")
KUM = theme("kum")
JOURNAL = ".theme-undo"
BACKUP = ".deniz.json.old.tmp"


@pytest.fixture
def store(tmp_path):
    """A folder whose last change stopped after the new Deniz had taken the old one's place."""
    store = themes.InstalledThemes(tmp_path)
    store.write_all((OLD, KUM))
    interrupt(store, ".deniz.json.new.tmp")
    return store


def put(path, content):
    """Another file under this name, as a restore from a backup leaves it."""
    copy = path.with_name("restored")
    copy.write_bytes(content)
    copy.chmod(0o600)
    os.replace(copy, path)


def contents(store):
    return {path.name: path.read_bytes() for path in store.folder.iterdir()}


def assert_nothing_is_touched(store):
    before = contents(store)
    with pytest.raises(ThemeError, match="theme_storage_unavailable"):
        store.inventory()
    with pytest.raises(ThemeError, match="theme_storage_unavailable"):
        store.write(theme("other"))
    left = contents(store)
    # Kum had not changed yet: its spare link and its staged copy may stay or go.
    for name in ("deniz.json", "kum.json", JOURNAL):
        assert left[name] == before[name]
    assert left.get(BACKUP) == before.get(BACKUP)


def test_a_file_the_record_does_not_know_is_never_replaced_by_the_backup(store):
    restored = encoded(entry(version="3.0.0"))
    put(store.folder / "deniz.json", restored)
    assert_nothing_is_touched(store)
    assert (store.folder / "deniz.json").read_bytes() == restored


@pytest.mark.parametrize("backup", ["gone", "another file"])
def test_a_backup_that_is_not_the_replaced_file_is_never_put_back(store, backup):
    new = (store.folder / "deniz.json").read_bytes()
    if backup == "gone":
        (store.folder / BACKUP).unlink()
    else:
        put(store.folder / BACKUP, encoded(entry(version="0.5.0")))
    assert_nothing_is_touched(store)
    assert (store.folder / "deniz.json").read_bytes() == new


@pytest.mark.parametrize("change", ["replace", "remove"])
def test_each_step_of_a_change_is_on_the_disk_before_the_next_one(tmp_path, monkeypatch, change):
    """A power cut keeps only what was synced. The record may not outlive the backups it names, a
    package may not change before the record is there, nor the record go before the change is."""
    store = themes.InstalledThemes(tmp_path)
    store.write_all((OLD, KUM))
    steps = []
    link, move, unlink, sync = os.link, os.replace, os.unlink, os.fsync

    def linked(source, target, **options):
        link(source, target, **options)
        steps.append(("backup", target))

    def moved(source, target, **options):
        move(source, target, **options)
        steps.append(("record" if target == JOURNAL else "package", target))

    def unlinked(name, **options):
        unlink(name, **options)
        if name == JOURNAL:
            steps.append(("commit", name))
        elif not name.startswith("."):
            steps.append(("package", name))

    def synced(fd):
        sync(fd)
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            steps.append(("sync", ""))

    with monkeypatch.context() as patch:
        for name, wrapped in (
            ("link", linked),
            ("replace", moved),
            ("unlink", unlinked),
            ("fsync", synced),
        ):
            patch.setattr(os, name, wrapped)
        if change == "replace":
            store.write_all([NEW, theme("kum", version="2.0.0")])
        else:
            store.remove("deniz")

    kinds = [kind for kind, name in steps if not name.endswith(".new.tmp")]
    order = [kind for at, kind in enumerate(kinds) if kinds[at - 1 : at] != [kind]]
    # Staging a copy syncs the folder as well; what counts is the sync after the last backup.
    start = len(order) - 1 - order[::-1].index("backup")
    assert order[start:] == [
        *("backup", "sync", "record", "sync", "package", "sync", "commit", "sync"),
    ]
