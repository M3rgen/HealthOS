"""A theme folder is shared by the operator's command and the web process."""

import asyncio
import errno
import fcntl
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException
from support.theme_packages import PLAIN, ROOT, entry, theme, theme_list

from app.api import themes as api
from app.cli import theme_commands
from app.core.theme_package import ThemeError
from app.models.settings import AppearanceSettings
from app.services.operations import themes
from app.services.operations.settings import get_appearance

OLD = theme()
NEW = theme(version="2.0.0")
CHANGE = PLAIN.replace("#102030", "#203040")


@pytest.fixture
def store(tmp_path):
    return themes.InstalledThemes(tmp_path)


@pytest.mark.parametrize("error", [OSError(5, "io"), PermissionError(), FileNotFoundError()])
def test_a_failed_read_of_an_existing_file_cannot_authorize_a_downgrade(store, monkeypatch, error):
    store.write(NEW)
    original = themes.read_private_file

    def broken(directory, name, limit):
        if name == "deniz.json":
            raise error
        return original(directory, name, limit)

    with monkeypatch.context() as patch:
        patch.setattr(themes, "read_private_file", broken)
        with pytest.raises(ThemeError, match="theme_storage_unavailable"):
            store.write_all([theme("other"), OLD])
    assert store.list() == (NEW,)
    with pytest.raises(ThemeError, match="theme_older"):
        store.write(OLD)
    store.write(OLD, downgrade=True)
    assert store.list() == (OLD,)


def test_wrong_permissions_do_not_turn_a_newer_version_into_a_missing_copy(store):
    store.write(NEW)
    path = store.folder / "deniz.json"
    path.chmod(0o640)
    with pytest.raises(ThemeError, match="theme_storage_unavailable"):
        store.write(OLD)
    path.chmod(0o600)
    assert store.read("deniz") == NEW


async def test_failed_directory_sync_after_removal_keeps_the_choice_and_the_package(
    store, sessions, monkeypatch
):
    store.write(OLD)
    original = {"theme": "deniz", "logo": "dial"}
    async with sessions.begin() as session:
        session.add(AppearanceSettings(id=1, selection=original, updated_at=datetime.now(UTC)))
    real_sync = os.fsync
    package = store.folder / "deniz.json"
    calls = []

    def fail_after_unlink(fd):
        if not package.exists():
            calls.append(fd)
            raise OSError(5, "disk")
        real_sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_after_unlink)
        async with sessions() as session:
            with pytest.raises(HTTPException) as failed:
                await api.remove("deniz", store, session)
        assert failed.value.status_code == 503
        assert calls
    assert store.read("deniz") == OLD
    async with sessions() as session:
        assert (await get_appearance(session))["selection"] == original
        assert await api.remove("deniz", store, session) == {"removed": "deniz"}
    store.write(NEW)
    async with sessions() as session:
        assert (await get_appearance(session))["selection"] == {"logo": "dial"}


# Abruptly exit a separate process. Python exception cleanup would mask this failure.
INTERRUPT = """
import os, sys
from pathlib import Path
sys.path.insert(0, "tests")
from support.theme_packages import theme
from app.services.operations.themes import InstalledThemes
store = InstalledThemes(Path(sys.argv[1]))
stop = sys.argv[2]
move = os.replace
unlink = os.unlink

def replace(source, target, **kw):
    move(source, target, **kw)
    if source == stop:
        os._exit(22)

def remove(name, **kw):
    unlink(name, **kw)
    if name == stop:
        os._exit(22)

os.replace, os.unlink = replace, remove
if stop == "deniz.json":
    store.remove("deniz")
else:
    store.write_all([theme(i, version="2.0.0") for i in ("deniz", "new", "kum")])
"""


def interrupt(store, stop):
    proc = subprocess.run(
        [sys.executable, "-c", INTERRUPT, str(store.state_root), stop],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 22


@pytest.mark.parametrize(
    "stop", [".deniz.json.new.tmp", ".new.json.new.tmp", ".kum.json.new.tmp", "deniz.json"]
)
def test_a_fresh_reader_rolls_back_an_interrupted_change_before_showing_any_copy(store, stop):
    before = (OLD, theme("kum"))
    store.write_all(before)
    interrupt(store, stop)
    reopened = themes.InstalledThemes(store.state_root)
    assert reopened.read("deniz") == OLD
    assert reopened.inventory() == (before, ())
    assert sorted(os.listdir(reopened.folder)) == ["deniz.json", "kum.json"]
    reopened.write_all([NEW, theme("new"), theme("kum", version="2.0.0")])
    assert reopened.list() == (NEW, theme("kum", version="2.0.0"), theme("new"))


def test_a_writer_recovers_before_sweeping_or_comparing_versions(store):
    store.write_all((OLD, theme("kum")))
    interrupt(store, ".new.json.new.tmp")
    themes.InstalledThemes(store.state_root).write(theme("other"))
    assert store.list() == (OLD, theme("kum"), theme("other"))


async def test_command_and_page_read_their_sources_inside_the_same_install_lock(store, monkeypatch):
    registry = themes.ThemeRegistry("registry")
    started, release = asyncio.Event(), asyncio.Event()
    entered, read = threading.Event(), threading.Event()

    async def listed():
        started.set()
        await release.wait()
        return (OLD,)

    def cli_read(_):
        read.set()
        return theme_list(entry(css=CHANGE))

    def command():
        entered.set()
        theme_commands.add("themes.json", None, False)

    monkeypatch.setattr(registry, "_themes", listed)
    monkeypatch.setattr(theme_commands, "installed_themes", lambda: store)
    monkeypatch.setattr(theme_commands, "read_source", cli_read)
    page = asyncio.create_task(themes.install(registry, store, "deniz", OLD.digest, "1.0.0"))
    await asyncio.wait_for(started.wait(), 5)
    cli = asyncio.create_task(asyncio.to_thread(command))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        overtook = await asyncio.to_thread(read.wait, 0.3)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(cli, page), 10)
    assert not overtook
    assert read.is_set()
    assert store.read("deniz") == theme(css=CHANGE)


@pytest.mark.parametrize("by_path", [False, True])
def test_a_command_waiting_for_its_input_holds_up_no_installation(store, by_path):
    """Standard input, and a pipe given as a path, may stay open for as long as the caller likes."""
    code = """
import sys
from pathlib import Path
from app.cli import theme_commands
from app.services.operations.themes import InstalledThemes
theme_commands.installed_themes = lambda: InstalledThemes(Path(sys.argv[1]))
print("ready", flush=True)
theme_commands.add(sys.argv[2], None, False)
"""
    source = "/dev/stdin" if by_path else "-"
    with subprocess.Popen(
        [sys.executable, "-c", code, str(store.state_root), source],
        cwd=ROOT,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as command:
        try:
            assert command.stdout.readline() == b"ready\n"
            for _ in range(20):  # it has the time to reach its lock while its input is open
                with store.installing(wait=False):
                    store.write(theme("other"))
                time.sleep(0.02)
        except BaseException:
            command.kill()
            raise
        out, _ = command.communicate(theme_list(entry()), timeout=30)
    assert command.returncode == 0
    assert json.loads(out) == {"installed": [{"id": "deniz", "version": OLD.version}]}
    assert store.list() == (OLD, theme("other"))


def no_space(monkeypatch):
    """The disk is full: no file can be created, names can still be changed or removed."""
    real_open = os.open

    def opened(path, flags, *args, **options):
        if flags & os.O_CREAT:
            raise OSError(errno.ENOSPC, "no space")
        return real_open(path, flags, *args, **options)

    monkeypatch.setattr(os, "open", opened)


def test_a_full_disk_does_not_keep_a_single_theme_installed(store, monkeypatch):
    store.write_all((OLD, theme("kum")))
    with monkeypatch.context() as patch:
        no_space(patch)
        with pytest.raises(ThemeError, match="theme_storage_unavailable"):
            store.write(NEW)
        assert store.list() == (OLD, theme("kum"))
        assert store.remove("deniz")
        assert store.list() == (theme("kum"),)
        assert sorted(os.listdir(store.folder)) == ["kum.json"]
    store.write(OLD)
    assert store.list() == (OLD, theme("kum"))


@pytest.mark.parametrize("error", [OSError(5, "io"), KeyboardInterrupt()])
def test_a_removal_on_a_full_disk_that_is_not_durable_is_taken_back(store, monkeypatch, error):
    store.write_all((OLD, theme("kum")))
    real_sync, package = os.fsync, store.folder / "deniz.json"

    def fail_once_gone(fd):
        if not package.exists():
            raise error
        real_sync(fd)

    with monkeypatch.context() as patch:
        no_space(patch)
        patch.setattr(os, "fsync", fail_once_gone)
        expected = ThemeError if isinstance(error, OSError) else KeyboardInterrupt
        with pytest.raises(expected) as caught:
            store.remove("deniz")
        if expected is ThemeError:
            assert (str(caught.value), caught.value.ids) == ("theme_storage_unavailable", ())
    assert store.list() == (OLD, theme("kum"))
    assert sorted(os.listdir(store.folder)) == ["deniz.json", "kum.json"]


@pytest.mark.parametrize("fault", ["listdir", "unlink"])
def test_a_removal_on_a_full_disk_never_claims_what_it_did_not_do(store, monkeypatch, fault):
    """The spare link of the refused undo record cannot be swept: both names are one file then,
    and renaming one to the other does nothing and succeeds."""
    store.write_all((OLD, theme("kum")))
    spare = ".deniz.json.old.tmp"
    real, failed = getattr(os, fault), []

    def once(*args, **options):
        if not failed and spare in os.listdir_(store.folder):
            failed.append(args)
            raise OSError(5, "io")
        return real(*args, **options)

    monkeypatch.setattr(os, "listdir_", os.listdir, raising=False)
    with monkeypatch.context() as patch:
        no_space(patch)
        patch.setattr(os, fault, once)
        try:
            removed = store.remove("deniz")
        except ThemeError as error:
            assert (str(error), error.ids) == ("theme_storage_unavailable", ())
            removed = False
    assert failed
    assert store.list() == ((theme("kum"),) if removed else (OLD, theme("kum")))
    assert store.remove("deniz") is not removed  # tried again, it is gone
    assert sorted(os.listdir(store.folder)) == ["kum.json"]


def test_a_removal_that_cannot_clear_the_spare_name_says_so(store, monkeypatch):
    store.write_all((OLD, theme("kum")))
    real_unlink = os.unlink

    def stuck(name, **options):
        if name == ".deniz.json.old.tmp":
            raise OSError(5, "io")
        real_unlink(name, **options)

    with monkeypatch.context() as patch:
        no_space(patch)
        patch.setattr(os, "unlink", stuck)
        with pytest.raises(ThemeError, match="theme_storage_unavailable") as refused:
            store.remove("deniz")
        assert refused.value.ids == ()
    assert store.list() == (OLD, theme("kum"))


def test_a_full_disk_never_passes_over_a_pending_recovery(store, monkeypatch):
    store.write_all((OLD, theme("kum")))
    interrupt(store, ".kum.json.new.tmp")
    moved = copied(store)
    with monkeypatch.context() as patch:
        no_space(patch)
        with pytest.raises(ThemeError, match="theme_storage_unavailable"):
            moved.remove("deniz")
    assert (moved.folder / ".theme-undo").exists()
    assert (moved.folder / ".deniz.json.old.tmp").exists()


def copied(store):
    """The state directory as a restore onto another disk gives it back: with new inodes."""
    root = store.state_root.with_name(store.state_root.name + "-copy")
    shutil.copytree(store.state_root, root)
    return themes.InstalledThemes(root)


def test_a_moved_unfinished_change_is_reported_and_left_by_setting_the_folder_aside(store, caplog):
    """The undo record names inodes, which a copied volume does not keep. Nothing is guessed."""
    store.write_all((OLD, theme("kum")))
    interrupt(store, ".kum.json.new.tmp")
    moved = copied(store)
    files = {path.name: path.read_bytes() for path in moved.folder.iterdir()}
    for silent in (moved.list, lambda: moved.read("deniz")):
        caplog.clear()
        assert not silent()
        [record] = [each for each in caplog.records if each.event == "THEME_STORAGE_UNAVAILABLE"]
        assert record.reason == "theme_recovery_pending"
        assert str(moved.state_root) not in record.getMessage()
    for refused in (lambda: moved.remove("deniz"), lambda: moved.write(NEW)):
        with pytest.raises(ThemeError, match="theme_storage_unavailable"):
            refused()
    assert {path.name: path.read_bytes() for path in moved.folder.iterdir()} == files
    # The way out in docs/plugins/THEMES.md.
    moved.folder.rename(moved.folder.with_name("themes.stuck"))
    assert moved.inventory() == ((), ())
    moved.write(OLD)
    assert moved.list() == (OLD,)


@pytest.mark.parametrize("reason", ["other_account", "ENOENT"])
def test_an_unusable_state_directory_is_reported_with_its_reason(
    store, monkeypatch, caplog, reason
):
    store.write(OLD)
    if reason == "other_account":
        owner = os.geteuid()
        monkeypatch.setattr(os, "geteuid", lambda: owner + 1)
    else:
        shutil.rmtree(store.state_root)

    def refused(act):
        with pytest.raises(ThemeError, match="theme_storage_unavailable"):
            act()

    def reserve():
        with store.installing():
            pass

    for act in (
        lambda: store.list() == (),
        lambda: store.read("deniz") is None,
        lambda: refused(lambda: store.write(NEW)),
        lambda: refused(lambda: store.remove("deniz")),
        lambda: refused(reserve),
    ):
        caplog.clear()
        assert act() in (True, None)
        [record] = caplog.records
        assert (record.event, record.reason) == ("THEME_STORAGE_UNAVAILABLE", reason)
        assert str(store.state_root) not in record.getMessage()


def test_a_failed_restore_blocks_reads_and_preserves_every_remaining_backup(store, monkeypatch):
    original = (OLD, theme("kum"))
    store.write_all(original)
    interrupt(store, ".kum.json.new.tmp")
    move = os.replace

    def broken(source, target, **kw):
        if source == ".deniz.json.old.tmp":
            raise OSError(5, "io")
        move(source, target, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", broken)
        with pytest.raises(ThemeError, match="theme_storage_unavailable"):
            store.inventory()
        assert store.read("kum") is None
        with pytest.raises(ThemeError, match="theme_storage_unavailable"):
            store.write(theme("other"))
        # Kum was already restored. The next recovery must be able to resume here.
        assert not (store.folder / ".kum.json.old.tmp").exists()
        assert (store.folder / ".deniz.json.old.tmp").exists()
    assert store.inventory() == (original, ())
    assert sorted(os.listdir(store.folder)) == ["deniz.json", "kum.json"]


def test_a_corrupt_recovery_record_never_triggers_cleanup_or_an_unrelated_change(store):
    store.write_all((OLD, theme("kum")))
    interrupt(store, ".deniz.json.new.tmp")
    journal = store.folder / ".theme-undo"
    saved = journal.read_bytes()
    journal.write_bytes(b'{"../other.json":[0,1]}')
    with pytest.raises(ThemeError, match="theme_storage_unavailable"):
        store.write(NEW)
    assert (store.folder / ".deniz.json.old.tmp").exists()
    assert store.list() == ()
    journal.write_bytes(saved)
    assert store.read("deniz") == OLD


def test_exit_after_the_commit_point_keeps_the_complete_new_batch(store):
    store.write_all((OLD, theme("kum")))
    interrupt(store, ".theme-undo")
    expected = (NEW, theme("kum", version="2.0.0"), theme("new", version="2.0.0"))
    assert store.list() == expected
    store.write(theme("other"))
    assert store.list() == (*expected, theme("other"))
    assert not any(path.name.endswith(".tmp") for path in store.folder.iterdir())


@pytest.mark.parametrize("stop", ["before commit", "after commit", "during cleanup"])
def test_keyboard_interrupt_rolls_back_only_before_the_journal_is_removed(store, monkeypatch, stop):
    before = (OLD, theme("kum"))
    after = (NEW, theme("kum", version="2.0.0"))
    store.write_all(before)
    unlink = os.unlink
    interrupted = False

    def interrupt_once(name, **kwargs):
        nonlocal interrupted
        if not interrupted and name == ".theme-undo" and stop == "before commit":
            interrupted = True
            raise KeyboardInterrupt
        unlink(name, **kwargs)
        if not interrupted and (
            (name == ".theme-undo" and stop == "after commit")
            or (name.endswith(".old.tmp") and stop == "during cleanup")
        ):
            interrupted = True
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupt_once)
        with pytest.raises(KeyboardInterrupt):
            store.write_all(after)
    reopened = themes.InstalledThemes(store.state_root)
    expected = before if stop == "before commit" else after
    assert [item.version for item in reopened.list()] == [item.version for item in expected]
    reopened.write(theme("other"))
    assert reopened.list() == (*expected, theme("other"))
    assert not any(path.name.endswith(".tmp") for path in store.folder.iterdir())


async def test_cancel_while_the_command_owns_the_reservation_does_not_read_or_leak(
    store, monkeypatch
):
    registry = themes.ThemeRegistry("registry")
    reads = []
    waiting = threading.Event()
    real_lock = fcntl.flock

    async def listed():
        reads.append(1)
        return (OLD,)

    def signal(fd, flags):
        if flags & fcntl.LOCK_NB:
            waiting.set()
        real_lock(fd, flags)

    monkeypatch.setattr(registry, "_themes", listed)
    monkeypatch.setattr(fcntl, "flock", signal)
    with store.installing():
        page = asyncio.create_task(themes.install(registry, store, "deniz", OLD.digest, "1.0.0"))
        assert await asyncio.to_thread(waiting.wait, 5)
        page.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(page, 5)
        assert not reads
    assert await asyncio.wait_for(themes.install(registry, store, "deniz", OLD.digest, "1.0.0"), 5)
    assert reads == [1]
    assert store.list() == (OLD,)


def test_failed_backup_of_the_last_file_never_removes_an_earlier_package(store, monkeypatch):
    store.write_all((OLD, theme("kum")))
    real_move = os.replace

    def fail(source, target, **options):
        if source in (".kum.json.new.tmp", ".deniz.json.old.tmp"):
            raise OSError(5, "storage temporarily unavailable")
        real_move(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail)
        with pytest.raises(ThemeError, match="theme_storage_unavailable") as caught:
            store.write_all([NEW, theme("kum", version="2.0.0")])
        assert caught.value.ids == ("deniz",)
        assert (store.folder / ".deniz.json.old.tmp").exists()
    assert store.list() == (OLD, theme("kum"))
