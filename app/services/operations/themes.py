"""Downloaded themes: the installed copies, and the list they come from.

An installed theme is one private file in ``<HEALTHOS_PLUGIN_STATE_DIR>/themes``. It is not a
plugin: it runs no code and needs no database table, worker, restart or activation, and plugin
safe mode does not concern it. The list is ``themes.json`` beside the configured plugin index,
read with the plugins' HTTP client; the ``off`` setting and a local registry directory mean here
what they mean for plugins (docs/plugins/THEMES.md).
"""

from __future__ import annotations

import asyncio
import errno
import fcntl
import logging
import os
import stat
from collections.abc import AsyncIterator, Iterable, Iterator, Sequence
from contextlib import ExitStack, asynccontextmanager, contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from app.core.plugin_http import PluginHttpClient
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_types import PluginStateError
from app.core.theme_package import (
    LIST_BYTES,
    LIST_NAME,
    MAX_INSTALLED,
    THEME_ID,
    ListRefused,
    RuleBroken,
    ThemeError,
    ThemePackage,
    encoded,
    read_list,
    read_package,
    require_sheet,
)

from .plugin_catalog import CatalogError, await_worker, read_local, remote_origin
from .plugin_state_storage import private_directory, read_private_file
from .theme_transaction import recover, remove_without_record, replace_all

logger = logging.getLogger(__name__)
# A sheet at its size limit, escaped for JSON, with every text at its own limit.
PACKAGE_BYTES = 64 * 1024
# One read of the list at a time and two callers waiting for it, as for the plugin catalog.
MAX_READERS = 3


def unavailable(error: OSError | PluginStateError) -> ThemeError:
    """The error for the caller; the log gets a fixed category or an error code, never a path."""
    code = errno.errorcode.get(error.errno or 0) if isinstance(error, OSError) else None
    reason = code or (str(error) if isinstance(error, PluginStateError) else "OSError")
    logger.warning(
        "The storage of the installed themes cannot be used (%s).",
        reason,
        extra={"event": "THEME_STORAGE_UNAVAILABLE", "reason": reason},
    )
    return ThemeError("theme_storage_unavailable")


class InstalledThemes:
    """The private folder of installed themes. Every method blocks: call it in a thread."""

    def __init__(self, state_root: Path):
        self.state_root = state_root
        self.folder = state_root / "themes"

    def _require_owner(self) -> None:
        """An operator command run as another account would leave files the server cannot open, so
        nothing is touched unless this account owns the state directory."""
        try:
            owner = self.state_root.stat().st_uid
        except OSError as error:
            raise unavailable(error) from None
        if owner != os.geteuid():
            raise unavailable(PluginStateError("other_account"))

    @contextmanager
    def installing(self, *, wait: bool = True) -> Iterator[None]:
        """Reserve the list read through publication. Leave sheet reads available meanwhile.

        The operator and the server open the same parent directory, even on a first install.
        This lock always precedes the shorter lock on the package directory itself.
        """
        self._require_owner()
        try:
            root = os.open(self.state_root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as error:
            raise unavailable(error) from None
        try:
            try:
                fcntl.flock(root, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError:
                raise
            except OSError as error:
                raise unavailable(error) from None
            yield
        finally:
            os.close(root)

    @asynccontextmanager
    async def reserving(self) -> AsyncIterator[None]:
        # A command may hold it for a while. Do not tie up a pool thread or delay cancellation.
        with ExitStack() as stack:
            while True:
                try:
                    lock = self.installing(wait=False)
                    await await_worker(asyncio.to_thread(stack.enter_context, lock))
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            yield

    @contextmanager
    def _locked(self, *, create: bool) -> Iterator[int]:
        """Read a consistent folder. Recovery and writers also exclude readers."""
        self._require_owner()
        opened = False
        try:
            with private_directory(self.folder, create=create) as directory:
                opened = True
                fcntl.flock(directory, fcntl.LOCK_EX)
                recover(directory)
                yield directory
        except (OSError, PluginStateError) as error:
            if not opened and not create and isinstance(error, FileNotFoundError):
                raise ThemeError("theme_not_installed") from None
            raise unavailable(error) from None

    def read(self, theme_id: str) -> ThemePackage | None:
        """An installed theme, or None when absent or unusable. Never expose a partial batch."""
        if THEME_ID.fullmatch(theme_id) is None:
            return None
        try:
            with self._locked(create=False) as directory:
                return usable(directory, theme_id)
        except ThemeError:
            return None

    def inventory(self) -> tuple[tuple[ThemePackage, ...], tuple[str, ...]]:
        """The usable themes and the ids of the unusable ones; an error without usable storage."""
        try:
            with self._locked(create=False) as directory:
                ids = theme_ids(os.listdir(directory))
                found = {theme_id: usable(directory, theme_id) for theme_id in ids}
        except ThemeError as error:
            if str(error) == "theme_not_installed":
                return (), ()
            raise
        available = tuple(theme for theme in found.values() if theme is not None)
        return available, tuple(theme_id for theme_id, theme in found.items() if theme is None)

    def list(self) -> tuple[ThemePackage, ...]:
        """The usable themes; without usable storage nothing is installed."""
        try:
            return self.inventory()[0]
        except ThemeError:
            return ()

    def write(self, theme: ThemePackage, *, downgrade: bool = False) -> None:
        self.write_all((theme,), downgrade=downgrade)

    def write_all(self, themes: Sequence[ThemePackage], *, downgrade: bool = False) -> None:
        """Install every theme or none. ``ids`` of a storage error names the themes of this call
        that stayed installed because undoing them failed as well."""
        for theme in themes:
            require_sheet(theme)
        with self._locked(create=True) as directory:
            present = set(theme_ids(os.listdir(directory)))
            wanted = present | {theme.id for theme in themes}
            if len(wanted) > max(MAX_INSTALLED, len(present)):
                raise ThemeError("theme_limit")
            older = [
                theme.id
                for theme in themes
                if theme.id in present
                and (kept := installed_copy(directory, theme.id)) is not None
                and kept.newer_than(theme)
            ]
            if older and not downgrade:
                raise ThemeError("theme_older", older)
            replace_all(directory, {f"{t.id}.json": encoded(t.entry()) for t in themes})

    def remove(self, theme_id: str) -> bool:
        """Delete the installed copy, a damaged one included."""
        try:
            self.remove_all((theme_id,))
        except ThemeError as error:
            if str(error) == "theme_not_installed":
                return False
            raise
        return True

    def remove_all(self, ids: Iterable[str]) -> None:
        """Delete installed copies; none when one is not installed. ``ids`` of a storage error
        names the ones already gone."""
        wanted = tuple(dict.fromkeys(ids))
        self._require_owner()
        if not os.path.lexists(self.folder):
            raise ThemeError("theme_not_installed", wanted)
        with self._locked(create=False) as directory:
            present = set(theme_ids(os.listdir(directory)))
            if missing := [theme_id for theme_id in wanted if theme_id not in present]:
                raise ThemeError("theme_not_installed", missing)
            if len(wanted) == 1:
                # The page must be able to retry a failed deletion before forgetting its choice.
                try:
                    replace_all(directory, {f"{wanted[0]}.json": None})
                except OSError as error:
                    # Raised before any change, for want of room for the undo record.
                    if error.errno not in (errno.ENOSPC, errno.EDQUOT):
                        raise
                    remove_without_record(directory, f"{wanted[0]}.json")
                return
            gone: list[str] = []
            try:
                for theme_id in wanted:
                    os.unlink(f"{theme_id}.json", dir_fd=directory)
                    gone.append(theme_id)
                os.fsync(directory)
            except OSError:
                raise ThemeError("theme_storage_unavailable", gone) from None


def theme_ids(names: Iterable[str]) -> list[str]:
    ids = (name.removesuffix(".json") for name in names if name.endswith(".json"))
    return sorted(theme_id for theme_id in ids if THEME_ID.fullmatch(theme_id) is not None)


def installed_copy(directory: int, theme_id: str) -> ThemePackage | None:
    """Only proven content damage allows repair without a version comparison.

    Even a missing-file error for an entry we just listed is a storage failure. Never infer
    corruption from permissions, an unsafe path, or a temporarily unreadable file.
    """
    name = f"{theme_id}.json"
    try:
        raw = read_private_file(directory, name, PACKAGE_BYTES)
    except PluginStateError:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if (
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600
            and info.st_size > PACKAGE_BYTES
        ):
            return None
        raise
    try:
        theme = read_package(raw, PACKAGE_BYTES)
    except RuleBroken:
        return None
    return theme if theme.id == theme_id else None


def usable(directory: int, theme_id: str) -> ThemePackage | None:
    """Recheck the sheet on every read. A host version change alone never takes a look away."""
    try:
        theme = installed_copy(directory, theme_id)
        if theme is not None:
            require_sheet(theme)
            return theme
    except FileNotFoundError:
        return None
    except (OSError, PluginStateError, ThemeError):
        pass
    logger.warning(
        "An installed theme cannot be used; install it again.",
        extra={"event": "THEME_UNUSABLE", "theme": theme_id},
    )
    return None


def read_local_list(directory: str) -> bytes:
    return read_local(Path(os.path.abspath(directory)), LIST_NAME, LIST_BYTES)


class ThemeRegistry:
    """The list of themes that may be downloaded, read anew for every question."""

    def __init__(self, origin: str, *, http: PluginHttpClient | None = None):
        self.origin, self.http = origin, http
        self._lock = asyncio.Lock()
        self._readers = 0

    async def read(self) -> tuple[ThemePackage, ...]:
        async with self.listed() as themes:
            return themes

    @asynccontextmanager
    async def listed(
        self, *, installing: InstalledThemes | None = None
    ) -> AsyncIterator[tuple[ThemePackage, ...]]:
        """The list, read now. No other read starts before the block ends, so an install that
        writes inside it cannot be overtaken by one that saw a later list."""
        if self.origin == "off":
            raise ThemeError("registry_off")
        if self._readers >= MAX_READERS:
            raise ThemeError("theme_list_busy")
        self._readers += 1
        try:
            async with self._lock, installing.reserving() if installing else nullcontext():
                yield await self._themes()
        finally:
            self._readers -= 1

    async def _themes(self) -> tuple[ThemePackage, ...]:
        try:
            raw = await self._bytes()
        except (CatalogError, PluginHttpError) as error:
            logger.warning(
                "The list of themes cannot be read (%s).",
                error,  # A fixed category: no address, header or body.
                extra={"event": "THEME_LIST_UNAVAILABLE", "reason": str(error)},
            )
            raise ThemeError("registry_unavailable") from None
        try:
            return await asyncio.to_thread(read_list, raw)
        except RuleBroken as error:
            # The registry's fault, not the request's: one bad entry refuses the whole list.
            raise ListRefused(error.rule, field=error.field) from None

    async def _bytes(self) -> bytes:
        if not self.origin.startswith("https://"):
            if "://" in self.origin:
                raise CatalogError("invalid_registry_origin")
            return await await_worker(asyncio.to_thread(read_local_list, self.origin))
        index, host = remote_origin(self.origin)
        http = self.http or PluginHttpClient([host], response_limit=LIST_BYTES)
        address = index.rsplit("/", 1)[0] + "/" + LIST_NAME
        response = await await_worker(http.request("GET", address))
        if response.status_code != 200:
            raise CatalogError(f"status_{response.status_code}")
        return response.body


@dataclass(frozen=True)
class Offer:
    """A listed theme beside the installed one, and why it cannot be installed here."""

    theme: ThemePackage
    installed: ThemePackage | None
    problem: ThemeError | None


def install_problem(theme: ThemePackage, host_version: str) -> ThemeError | None:
    try:
        check(theme, host_version)
    except ThemeError as error:
        return error
    return None


def compare(
    listed: Iterable[ThemePackage], installed: InstalledThemes, host_version: str
) -> tuple[Offer, ...]:
    present = {theme.id: theme for theme in installed.list()}
    return tuple(
        Offer(theme, present.get(theme.id), install_problem(theme, host_version))
        for theme in listed
    )


async def offers(
    registry: ThemeRegistry, installed: InstalledThemes, host_version: str
) -> tuple[Offer, ...]:
    listed = await registry.read()
    return await asyncio.to_thread(compare, listed, installed, host_version)


def check(theme: ThemePackage, host_version: str) -> None:
    """What a new installation needs, whichever way the theme arrived."""
    if not theme.supports(host_version):
        raise ThemeError("theme_incompatible")
    require_sheet(theme)


async def install(
    registry: ThemeRegistry,
    installed: InstalledThemes,
    theme_id: str,
    digest: str,
    host_version: str,
    *,
    downgrade: bool = False,
) -> ThemePackage:
    """Install the listed theme only while everything about it is what was shown."""

    def put(theme: ThemePackage) -> None:
        check(theme, host_version)
        installed.write(theme, downgrade=downgrade)

    async with registry.listed(installing=installed) as listed:
        theme = next((theme for theme in listed if theme.id == theme_id), None)
        if theme is None:
            raise ThemeError("theme_not_listed")
        if theme.digest != digest:
            raise ThemeError("theme_changed")
        # A caller that goes away must not let the next install in before this write has ended.
        await await_worker(asyncio.to_thread(put, theme))
    return theme
