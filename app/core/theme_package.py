"""The theme package: one closed JSON entry that carries its stylesheet as text.

A list (``themes.json``) holds several entries. Both are read strictly, and an unknown key refuses
the whole document: a theme is reviewed as text, so nothing unexplained may travel with it.
``docs/plugins/THEMES.md`` describes the format; ``app/core/theme_sheet.py`` checks the sheet.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from functools import lru_cache
from itertools import groupby
from typing import Any, Never

from app.core.plugin_versions import PluginVersion, healthos_version
from app.core.theme_sheet import RULE_NUMBERS, SHEET_BYTES, sentence, sheet_problems, visible

SCHEMA_VERSION = 1
LIST_NAME = "themes.json"
LIST_BYTES = 1024 * 1024
MAX_THEMES = 64
MAX_INSTALLED = 64
# Every sheet one request may look at: a whole list beside every installed copy. A smaller memory
# would forget each result just before it is needed again and check everything anew.
REMEMBERED_SHEETS = MAX_THEMES + MAX_INSTALLED
THEME_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,47}")
# The look without a sheet (frontend/src/styles/base.css); a package may not take its name.
DEFAULT_THEME = "nil"
DEFAULT_NAMES = ("Nil", "Nile")  # frontend/src/i18n/themes.js
# The second one starts with a Greek nu, which is drawn like a "v" when small and an "N" when not.
DEFAULT_WORDS = ("varsayılan", "\u03bdarsayılan", "default")
NAME_FORM = (
    "a name that does not start with the word Nil or Nile, the default theme's, has no word with "
    "varsayılan or default in it, and is none of the four with spaces or signs between its "
    "letters; the look-alike letters listed under rule 1 of the theme standard count as the "
    "letters they look like"
)
# What passes for a letter of those names and words; rule 1 in docs/plugins/THEMES.md lists the
# same. "y" and "u" are one letter here because a Greek upsilon is drawn like either.
LOOK_ALIKES = str.maketrans(
    {
        sign: letter
        for letter, signs in {
            "l": "iı1|łіӏι",
            "a": "аα",
            "d": "ԁ",
            "e": "еε",
            "n": "ην",
            "r": "г",
            "s": "ѕ",
            "t": "тτ",
            "u": "yуυγ",
            "v": "ѵ",
        }.items()
        for sign in signs
    }
)
LANGUAGES = ("tr", "en")
SHA256 = re.compile(r"[0-9a-f]{64}")
SWATCH = re.compile(r"#[0-9a-f]{6}")
COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
# What rule 1 asks of ``light``, in the words of docs/plugins/THEMES.md.
SCHEME_FORM = (
    "light in a package with light: true, dark in one with light: false, always one of them"
)
SCHEME = re.compile(r"color-scheme\s*:\s*(light|dark)\b")
LICENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+-]{0,63}")
NAME_LENGTH, STYLE_LENGTH, CHANGES_LENGTH, AUTHOR_LENGTH = 40, 120, 600, 80
KEYS = frozenset(
    "id version name style swatches light changes healthos_min healthos_max_exclusive author "
    "license sha256 css".split()
)


class ThemeError(ValueError):
    """A fixed code and, where they matter, theme ids; never the text of a package."""

    def __init__(self, code: str, ids: Iterable[str] = ()):
        super().__init__(code)
        self.ids = tuple(ids)


class RuleBroken(ThemeError):
    """A refusal by the checker: the numbered rule and where, never the author's own text."""

    code = "theme_refused"

    def __init__(
        self,
        rule: str,
        *,
        line: int | None = None,
        field: str | None = None,
        about: str = "",
        allowed: str = "",
    ):
        super().__init__(self.code)
        self.rule, self.line, self.field = rule, line, field
        self.about, self.allowed = about, allowed
        # Every problem of the sheet, this first one included, for an author to fix in one go.
        self.all: tuple[RuleBroken, ...] = (self,)

    @property
    def number(self) -> int:
        return RULE_NUMBERS[self.rule]

    @property
    def sentence(self) -> str:
        said = sentence(self.rule, line=self.line or 0, about=self.about, allowed=self.allowed)
        return f"{said} ({self.field})" if self.field else said


class ListRefused(RuleBroken):
    """The same refusal of an entry of the registry's list: its fault, not the request's."""

    code = "theme_list_refused"


@dataclass(frozen=True)
class ThemePackage:
    id: str
    version: str
    name: Mapping[str, str]
    style: Mapping[str, str]
    swatches: tuple[str, str, str]
    light: bool
    changes: Mapping[str, str]
    healthos_min: str
    healthos_max_exclusive: str
    author: str
    license: str
    sha256: str
    css: str

    def entry(self) -> dict[str, Any]:
        """The package as it stands in a list and in the server's own storage."""
        return {
            "id": self.id,
            "version": self.version,
            "name": dict(self.name),
            "style": dict(self.style),
            "swatches": list(self.swatches),
            "light": self.light,
            "changes": dict(self.changes),
            "healthos_min": self.healthos_min,
            "healthos_max_exclusive": self.healthos_max_exclusive,
            "author": self.author,
            "license": self.license,
            "sha256": self.sha256,
            "css": self.css,
        }

    @property
    def digest(self) -> str:
        """Of the whole entry, so that it stands for everything a person was shown."""
        text = json.dumps(self.entry(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def supports(self, host_version: str) -> bool:
        try:
            host = healthos_version(host_version)
        except ValueError:  # An unknown version of HealthOS promises nothing.
            return False
        return (
            healthos_version(self.healthos_min)
            <= host
            < healthos_version(self.healthos_max_exclusive)
        )

    def newer_than(self, other: ThemePackage) -> bool:
        return PluginVersion.parse(self.version) > PluginVersion.parse(other.version)


def fail(field: str) -> Never:
    """``field`` is a key of the format or a fixed word, never one the document brought."""
    raise RuleBroken("package", field=field)


def sheet_digest(css: str) -> str:
    return hashlib.sha256(css.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Problem:
    rule: str
    line: int
    about: str
    allowed: str


@lru_cache(maxsize=REMEMBERED_SHEETS)
def sheet_problem_list(css: str) -> tuple[Problem, ...]:
    return tuple(Problem(e.rule, e.line, e.about, e.allowed) for e in sheet_problems(css))


def require_sheet(theme: ThemePackage) -> None:
    require_css(theme.css, light=theme.light, names=theme.name.values())


def look_alike(name: str) -> str:
    """The name as a hurried eye reads it: no case, accents, spaces or marks, and one letter for
    those that look the same."""
    letters = unicodedata.normalize("NFKD", name).casefold().translate(LOOK_ALIKES)
    return "".join(letter for letter in letters if letter.isalnum())


def is_mark(sign: str) -> bool:
    return unicodedata.category(sign).startswith("M")


def goes_on(sign: str) -> bool:
    """Whether a word goes on with this: a mark on the letter before it, or a plain Latin, Greek or
    Cyrillic letter. A digit, a raised letter, "™" or a Chinese character ends the word."""
    return sign != "" and (
        is_mark(sign)
        or unicodedata.category(sign) in {"Lu", "Ll", "Lt"}
        and not {"LATIN", "GREEK", "CYRILLIC"}.isdisjoint(unicodedata.name(sign, "").split())
    )


def poses_as_default(name: str) -> bool:
    """A name that is one of the default theme's or DEFAULT_WORDS once spaces and signs are dropped,
    has a word with one of DEFAULT_WORDS in it, or starts with the default theme's as a word of its
    own: "Nil 2" and "Nil (new)" do, "Nilüfer" and "Mavi Nil" do not."""
    names, said = ({look_alike(word) for word in words} for words in (DEFAULT_NAMES, DEFAULT_WORDS))
    if look_alike(name) in names | said:
        return True
    runs = groupby(name, lambda sign: is_mark(sign) or look_alike(sign) != "")
    words = ["".join(run) for inside, run in runs if inside]
    if any(word in look_alike(each) for each in words for word in said):
        return True
    first = words[0] if words else ""
    return any(
        look_alike(first[:end]) in names and not goes_on(first[end : end + 1])
        for end in range(1, len(first) + 1)
    )


def require_css(css: str, *, light: bool, names: Iterable[str] = ()) -> None:
    """The sheet's own rules, and what the package says about it: light or dark as the sheet does,
    and a name of its own. The page knows only the sheet when it chooses the colours of its
    standing warnings, and a theme without a scheme would get the browser's controls of the default
    look (frontend/src/theme-ids.js). In the gallery the default theme is the way back."""
    refusals = tuple(
        RuleBroken(found.rule, line=found.line or None, about=found.about, allowed=found.allowed)
        for found in sheet_problem_list(css)
    )
    if set(SCHEME.findall(COMMENT.sub("", css))) != {"light" if light else "dark"}:
        allowed = f"Allowed: {SCHEME_FORM}"
        refusals += (RuleBroken("package", field="light", about="color-scheme", allowed=allowed),)
    if any(poses_as_default(name) for name in names):
        refusals += (RuleBroken("package", field="name", allowed=f"Allowed: {NAME_FORM}"),)
    if refusals:
        refusals[0].all = refusals
        raise refusals[0]


def line_of_text(value: object, limit: int, field: str) -> str:
    """One line in which everything can be seen, and something can be read."""
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= limit
        or not visible(value)
        or not any(character.isalnum() for character in value)
        or value != value.strip()
    ):
        fail(field)
    return value


def both_languages(value: object, limit: int, field: str) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != set(LANGUAGES):
        fail(field)
    return {language: line_of_text(value[language], limit, field) for language in LANGUAGES}


def matching(value: object, pattern: re.Pattern[str], field: str) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        fail(field)
    return value


def theme_version(value: object) -> str:
    try:
        if isinstance(value, str):
            PluginVersion.parse(value)
            return value
    except ValueError:
        pass
    fail("version")


def host_bound(value: object, field: str) -> str:
    try:
        if isinstance(value, str) and len(value) <= 40:
            healthos_version(value)
            return value
    except ValueError:
        pass
    fail(field)


def sheet_text(value: object) -> str:
    if not isinstance(value, str):
        fail("css")
    try:
        if len(value.encode("utf-8")) > SHEET_BYTES:
            raise RuleBroken("size")
    except UnicodeEncodeError:
        raise RuleBroken("encoding") from None
    return value


def read_theme(value: object) -> ThemePackage:
    """The entry's own shape and digest. The sheet's rules are ``require_sheet``'s."""
    if not isinstance(value, dict):
        fail("theme")
    if missing := sorted(KEYS - value.keys()):
        fail(missing[0])
    if len(value) != len(KEYS):
        fail("unknown field")
    theme_id = matching(value["id"], THEME_ID, "id")
    if theme_id == DEFAULT_THEME:
        fail("id")
    light, swatches = value["light"], value["swatches"]
    if type(light) is not bool:
        fail("light")
    if not isinstance(swatches, list) or len(swatches) != 3:
        fail("swatches")
    first, second, third = (matching(colour, SWATCH, "swatches") for colour in swatches)
    low = host_bound(value["healthos_min"], "healthos_min")
    high = host_bound(value["healthos_max_exclusive"], "healthos_max_exclusive")
    if healthos_version(low) >= healthos_version(high):
        fail("healthos_max_exclusive")
    css = sheet_text(value["css"])
    if matching(value["sha256"], SHA256, "sha256") != sheet_digest(css):
        fail("sha256")
    return ThemePackage(
        id=theme_id,
        version=theme_version(value["version"]),
        name=both_languages(value["name"], NAME_LENGTH, "name"),
        style=both_languages(value["style"], STYLE_LENGTH, "style"),
        swatches=(first, second, third),
        light=light,
        changes=both_languages(value["changes"], CHANGES_LENGTH, "changes"),
        healthos_min=low,
        healthos_max_exclusive=high,
        author=line_of_text(value["author"], AUTHOR_LENGTH, "author"),
        license=matching(value["license"], LICENCE, "license"),
        sha256=value["sha256"],
        css=css,
    )


def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        fail("repeated field")
    return result


def refuse_number(_: str) -> Never:
    fail("number")


def decode(raw: bytes, limit: int) -> object:
    if len(raw) > limit:
        fail("file size")
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique_keys,
            parse_float=refuse_number,
            parse_constant=refuse_number,
        )
    except ThemeError:
        raise
    except (ValueError, RecursionError):
        raise RuleBroken("package", field="JSON") from None


def read_package(raw: bytes, limit: int) -> ThemePackage:
    return read_theme(decode(raw, limit))


def read_list(raw: bytes) -> tuple[ThemePackage, ...]:
    value = decode(raw, LIST_BYTES)
    if not isinstance(value, dict) or set(value) != {"schema_version", "themes"}:
        fail("list")
    themes, version = value["themes"], value["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        fail("schema_version")
    if not isinstance(themes, list) or len(themes) > MAX_THEMES:
        fail("themes")
    result = tuple(read_theme(theme) for theme in themes)
    if len({theme.id for theme in result}) != len(result):
        fail("id")
    return result


def encoded(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def write_list(themes: Iterable[ThemePackage]) -> bytes:
    ordered = sorted(themes, key=lambda theme: theme.id)
    return encoded({"schema_version": SCHEMA_VERSION, "themes": [t.entry() for t in ordered]})
