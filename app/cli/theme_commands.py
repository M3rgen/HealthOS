"""Install themes from a file, list them and remove them, without the interface.

``add`` serves a server that cannot reach the registry: its file is a ``themes.json`` as the
registry serves it, with the same checks and the same writer as in the interface. ``remove`` is the
way out of a theme that makes the page unusable. No database and no network are used.
"""

from __future__ import annotations

import json
import os
import stat
from collections.abc import Iterable
from typing import Annotated

import typer

from app.cli._context import context
from app.core.theme_package import LIST_BYTES, RuleBroken, ThemeError, ThemePackage, read_list
from app.core.version import app_version
from app.services.operations import themes

theme_app = typer.Typer(help="Manage downloaded themes.", no_args_is_help=True)


@theme_app.callback()
def theme_group() -> None:
    """Manage downloaded themes."""


def refuse(message: str, status: int = 1) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(status)


def described(error: ThemeError) -> str:
    """The code, then the rule's number in docs/plugins/THEMES.md or the themes it is about."""
    if isinstance(error, RuleBroken):
        return "\n".join(f"{error}: {each.sentence}" for each in error.all)
    if str(error) == "theme_storage_unavailable":
        done = f"changed before the failure: {', '.join(error.ids)}" if error.ids else ""
        return f"{error}: {done or 'nothing was changed'}"
    return f"{error}: {', '.join(error.ids)}" if error.ids else str(error)


def installed_themes() -> themes.InstalledThemes:
    return themes.InstalledThemes(context.settings().healthos_plugin_state_dir)


def versions(chosen: Iterable[ThemePackage]) -> list[dict[str, str]]:
    return [{"id": theme.id, "version": theme.version} for theme in chosen]


def read_source(source: str) -> bytes:
    if source == "-":
        return typer.get_binary_stream("stdin").read(LIST_BYTES + 1)
    try:
        with open(source, "rb") as stream:
            return stream.read(LIST_BYTES + 1)
    except OSError:
        raise refuse("theme_file_unavailable", 2) from None


def may_wait(source: str) -> bool:
    """Whether the input can keep the command waiting: anything but a file on disk."""
    try:
        return source == "-" or not stat.S_ISREG(os.stat(source).st_mode)
    except OSError:
        return False  # read_source reports it


def choose(listed: tuple[ThemePackage, ...], ids: list[str]) -> list[ThemePackage]:
    if not ids:
        return list(listed)
    known = {theme.id: theme for theme in listed}
    if missing := sorted(set(ids) - known.keys()):
        raise refuse(f"theme_not_listed: {', '.join(missing)}", 2)
    return [known[theme_id] for theme_id in dict.fromkeys(ids)]


@theme_app.command()
def add(
    source: Annotated[
        str, typer.Argument(metavar="FILE", help="A themes.json file, or - for standard input.")
    ],
    ids: Annotated[
        list[str] | None, typer.Argument(metavar="[ID]...", help="Only these themes.")
    ] = None,
    downgrade: Annotated[
        bool, typer.Option("--downgrade", help="Also replace a newer installed version.")
    ] = False,
) -> None:
    """Install every theme of a list file, or only the named ones.

    All of them are installed or none. A theme that breaks a rule, does not support this
    HealthOS version or is older than the installed one stops the command. Every broken rule of
    every theme is reported at once.
    """
    store = installed_themes()
    # A file is read under the lock, so the list written last is the one read last. A pipe or a
    # terminal has no such order: its bytes were chosen earlier, and waiting for them under the
    # lock would hold up every installation from the page.
    piped = read_source(source) if may_wait(source) else None
    try:
        with store.installing():
            raw = read_source(source) if piped is None else piped
            chosen = choose(read_list(raw), ids or [])
            refusals: list[str] = []
            for theme in chosen:
                try:
                    themes.check(theme, app_version())
                except ThemeError as error:
                    refusals += [f"{theme.id}: {line}" for line in described(error).splitlines()]
            if refusals:
                raise refuse("\n".join(refusals))
            store.write_all(chosen, downgrade=downgrade)
    except ThemeError as error:
        raise refuse(described(error)) from None
    typer.echo(json.dumps({"installed": versions(chosen)}, indent=2))


@theme_app.command("list")
def list_themes() -> None:
    """Show the installed themes, and the damaged copies that HealthOS no longer serves."""
    try:
        usable, unusable = installed_themes().inventory()
    except ThemeError as error:
        raise refuse(str(error)) from None
    typer.echo(json.dumps({"installed": versions(usable), "unusable": list(unusable)}, indent=2))


@theme_app.command()
def remove(
    ids: Annotated[list[str], typer.Argument(metavar="ID...", help="The themes to remove.")],
) -> None:
    """Remove installed themes. A page that uses one shows the default look when reloaded.

    Nothing is removed when one of them is not installed. The stored choice stays, so a theme
    that is installed again is back in use.
    """
    try:
        installed_themes().remove_all(ids)
    except ThemeError as error:
        status = 2 if str(error) == "theme_not_installed" else 1
        raise refuse(described(error), status) from None
    typer.echo(json.dumps({"removed": list(dict.fromkeys(ids))}, indent=2))
