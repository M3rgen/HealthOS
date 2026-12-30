"""Responses of the theme routes (app/api/themes.py). No response repeats a stylesheet."""

from typing import TypedDict


class ThemeRefusal(TypedDict):
    """One broken rule by its number in docs/plugins/THEMES.md. ``about`` is the CSS name it
    concerns and ``allowed`` what may stand there instead, both in English for the author."""

    rule: int | None
    message: str | None
    line: int | None
    field: str | None
    about: str | None
    allowed: str | None


class ThemeProblem(ThemeRefusal):
    """Why a theme is refused: the first broken rule, and all of them in ``refusals``. ``rule`` is
    null and the list empty when no rule is broken (another HealthOS version is needed)."""

    code: str
    refusals: list[ThemeRefusal]


class ThemeText(TypedDict):
    tr: str
    en: str


class ThemeInfo(TypedDict):
    """``sha256`` is of the whole package entry, not of the stylesheet alone."""

    id: str
    version: str
    name: ThemeText
    style: ThemeText
    swatches: list[str]
    light: bool
    changes: ThemeText
    healthos_min: str
    healthos_max_exclusive: str
    author: str
    license: str
    sha256: str


class InstalledThemeList(TypedDict):
    themes: list[ThemeInfo]


class ListedTheme(ThemeInfo):
    installed_version: str | None
    update: bool
    problem: ThemeProblem | None


class ThemeStoreList(TypedDict):
    themes: list[ListedTheme]


class ThemeRemoval(TypedDict):
    removed: str
