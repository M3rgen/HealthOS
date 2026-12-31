"""The mechanical checks of a theme's stylesheet: a security boundary (docs/plugins/THEMES.md).

A downloaded theme is the only styling HealthOS accepts from outside the project. A sheet passes
only when every token, rule, property and function in it is one this module knows; anything else
is refused, so a CSS feature nobody thought of here is refused too. Where this reader and a
browser could disagree about the text (escapes, comments inside a statement, unquoted addresses,
unbalanced brackets), the text itself is refused instead of interpreted.

Standard library only, and no other ``app`` module: the server, the command and the list builder
share it. It never says that a theme looks right; review does that.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from typing import Never
from urllib.parse import unquote_to_bytes
from xml.etree import ElementTree

SHEET_BYTES = 16 * 1024
MAX_PARENTHESES = 8
MAX_IMAGE_CHARACTERS = 1024

# The layer order the page itself declares (frontend/src/styles). The build's minifier writes the
# same order in two statements around the block, so both spellings are known, and no third.
LAYERS = ("base", "components", "theme", "overrides")
LAYERS_BEFORE = ("base", "components")

IDENT = r"(?:--[A-Za-z0-9_-]+|-?[A-Za-z_][A-Za-z0-9_-]*)"
TOKEN = re.compile(
    rf"""
    (?P<space>[ \t\n]+)
    | (?P<comment>/\*[^*]*\*+(?:[^/*][^*]*\*+)*/)
    | (?P<string>"[^"\n]*"|'[^'\n]*')
    | (?P<number>[+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+)(?:%|[A-Za-z_-][A-Za-z0-9_-]*)?)
    | (?P<function>{IDENT}\()
    | (?P<ident>{IDENT})
    | (?P<hash>\#[A-Za-z0-9_-]+)
    | (?P<at>@[A-Za-z-]+)
    | (?P<sign>[+-](?=[ \t\n]))
    | (?P<mark>/(?!\*)|[{{}}()\[\];:,.>~*=<])
    """,
    re.VERBOSE,
)
NUMBER = re.compile(r"([+-]?(?:[0-9]+(?:\.[0-9]+)?|\.[0-9]+))(.*)")
HEX_COLOUR = re.compile(r"#(?:[0-9a-fA-F]{3,4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})")
UNITS = frozenset({"", "%", "px", "em", "deg"})

# Printable to Python, yet nothing to see: fillers, blanks, joiners and variation selectors.
BLANK = re.compile(
    "[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164\ufe00-\ufe0f\uffa0"
    "\U0001d159\U000e0000-\U000e0fff]"
)
MAX_STACKED_MARKS = 2

PSEUDO = frozenset({"checked", "first-child", "hover", "root"})
PSEUDO_FUNCTIONS = frozenset({"has(", "not(", "nth-child("})
DRAWINGS = frozenset({"after", "before"})
TEXT_PARTS = frozenset({"placeholder", "selection"})
PSEUDO_ELEMENTS = DRAWINGS | TEXT_PARTS
ATTRIBUTES = frozenset(
    "aria-pressed aria-selected colspan data-model-loaded data-presence data-region".split()
)
# Every name the page itself can give to <html> or <body>. A drawing on them covers the page.
PAGE_NAMES = frozenset({"html", "body", ".metric-history-open"})

MEDIA_FEATURES = frozenset(
    "width min-width max-width height min-height max-height orientation "
    "prefers-contrast prefers-reduced-motion".split()
)
MEDIA_WORDS = MEDIA_FEATURES | frozenset(
    "and not only screen portrait landscape more less no-preference reduce".split()
)

COLOUR_FUNCTIONS = frozenset("color color-mix hsl hsla hwb lab lch oklab oklch rgb rgba".split())
COLOUR_WORDS = {"black": 1.0, "white": 1.0, "currentcolor": 1.0, "transparent": 0.0}
# A browser keeps a token with an unusable colour and drops it where it is used, so a ground would
# turn see-through. Each function therefore takes exactly its own three channels, by unit.
_SHARE, _HUE = frozenset({"", "%"}), frozenset({"", "deg"})
CHANNELS = {
    "rgb": (_SHARE, _SHARE, _SHARE),
    "hsl": (_HUE, _SHARE, _SHARE),
    "hwb": (_HUE, _SHARE, _SHARE),
    "lab": (_SHARE, _SHARE, _SHARE),
    "lch": (_SHARE, _SHARE, _HUE),
    "oklab": (_SHARE, _SHARE, _SHARE),
    "oklch": (_SHARE, _SHARE, _HUE),
    "color": (_SHARE, _SHARE, _SHARE),
}
OLD_NAMES = {"rgba": "rgb", "hsla": "hsl"}
# The older spelling with commas does not mix plain numbers and shares.
COMMA_CHANNELS = {
    "rgb": (("", "", ""), ("%", "%", "%")),
    "hsl": (("", "%", "%"), ("deg", "%", "%")),
}
COLOUR_SPACES = frozenset({"srgb", "srgb-linear", "display-p3", "rec2020", "xyz"})
MIX_SPACES = frozenset("srgb srgb-linear xyz lab oklab lch oklch hsl hwb".split())
GRADIENTS = frozenset({"linear-gradient", "radial-gradient", "repeating-linear-gradient"})
GRADIENT_WORDS = frozenset("at to circle ellipse center top right bottom left".split())
MATH = frozenset({"calc", "min"})
FILTERS = frozenset({"brightness", "contrast", "drop-shadow", "sepia"})
TRANSFORMS = frozenset({"skew", "skewx", "translate"})
FUNCTIONS = COLOUR_FUNCTIONS | GRADIENTS | MATH | FILTERS | TRANSFORMS | {"var"}

# The tokens a theme sets, by the kind of value the page expects in them. Nothing else in the page
# reads a theme's variable, and a size or a duration of the page is never one of them.
SOLID_TOKENS = frozenset(
    f"--{name}"
    for name in "page surface surface-2 inset text muted amber button-ink line border "
    "control-border success bad missing ongoing step-icon sleep-icon heart-icon step-chart "
    "heart-chart sleep-light sleep-dark today disabled-ink disabled-fill disabled-line".split()
)
TINT_TOKENS = frozenset({"--edge", "--edge-strong", "--veil", "--halo", "--mist"})
SHADOW_TOKENS = frozenset({"--shadow-1", "--shadow-2"})
# The longest corner each may have. --radius-pill rounds small labels; the others round what clips
# its content, where a large corner cuts controls away.
RADIUS_TOKENS = {"--radius-panel": 24, "--radius-control": 24, "--radius-pill": 999}
CORNER_TOKENS = frozenset({"--radius-panel", "--radius-control"})
WORD_TOKENS = {
    "--bg-blend": frozenset({"normal", "screen"}),
    "--surface-sheen": frozenset({"none"}),
    "--figure-floor-width": frozenset({"narrow", "full"}),
    # Written by the build's minifier beside `color-scheme`.
    "--lightningcss-light": frozenset({"", "initial"}),
    "--lightningcss-dark": frozenset({"", "initial"}),
}
# Read by one part of the page for its own ring or label, so they may be set on that part.
LOCAL_TOKENS = frozenset({"--focus", "--tag"})
# The figure's colours, as frontend/src/atlas-inks.js reads them: names, not the prefix, because the
# page publishes its own measurements under it (FIGURE_PLACES).
FIGURE_COLOURS = frozenset(
    f"--figure-{name}"
    for name in "model-light model-shadow floor contact streak-a streak-b streak-c streak-d "
    "streak-core screen-ink screen-peak steps-ink steps-core sleep-ink sleep-core heart-ink "
    "heart-core".split()
)
# The only form the figure reads. The build shortens six digits to three; four or eight carry an
# opacity, even a full one, and the figure would ignore them without a word.
FIGURE_COLOUR = re.compile(r"#(?:[0-9a-fA-F]{3}){1,2}")
# What the page tells a drawing about the figure, and the page's own dimming of its background.
FIGURE_PLACES = frozenset({"--figure-y", "--figure-h", "--guide-h"})
PAGE_DIMMING = "--bg-dim"

# What a theme may set on an element: colour, line, corner, shadow and letter shape.
ELEMENT = frozenset(
    "align-self background background-color background-image border border-bottom border-color "
    "border-radius border-width box-shadow color color-scheme filter font-family font-style "
    "font-weight letter-spacing min-height text-decoration text-shadow text-transform".split()
)
# What moves or resizes a thing is allowed only on these names, not on the page's structure: one
# such line on <main> put sixty buttons out of reach.
MENU = frozenset({".nav-button"})
LINED = MENU | {
    ".topbar",
    ".history-heading",
    ".panel",
    ".profile-panel",
    ".metric-card",
    ".panel-tab",
}
ONLY_ON = {
    "align-self": MENU,
    "min-height": MENU,
    "border": LINED,
    "border-bottom": LINED,
    "border-width": LINED,
}
GEOMETRY = frozenset({"position", "inset", "top", "left", "width", "height", "transform"})
BACKGROUNDS = frozenset({"background", "background-color", "background-image"})
# What it may set on each kind of drawing (`Rule.kind`), and on a selection or a placeholder.
DRAWN = {
    "page": GEOMETRY - {"transform"} | {"content", "z-index", "pointer-events"} | BACKGROUNDS,
    "backdrop": BACKGROUNDS,
    "guide": GEOMETRY
    | {"content", "pointer-events", "box-sizing", "mask-image", "-webkit-mask-image"}
    | {"border", "border-bottom", "border-color", "border-radius", "border-right"}
    | BACKGROUNDS,
    "heading": frozenset({"content"}),
    "part": frozenset({"content", "background-color"}),
    "text": frozenset({"color", "background", "background-color"}),
}
PROPERTIES = ELEMENT.union(*DRAWN.values())

# The limits. Each leaves the project's own themes some room and no more: a line, a shadow or a
# letter gap that stays below them cannot take clicks from, cover or move what stands beside it.
MAX_SELECTORS = 200
MAX_LAYERS = 4
MAX_ARGUMENTS = 12
MAX_LINE = 4
MAX_CORNER = 24
MAX_SPREAD = 1
MAX_SHADOW_OFFSET, MAX_SHADOW_BLUR, MAX_INNER_SHADOW = 6, 18, 40
MAX_TOKEN_SHADOW_OFFSET, MAX_TOKEN_SHADOW_BLUR = 24, 60
MAX_TEXT_SHADOW_OFFSET, MAX_TEXT_SHADOW_BLUR = 1, 8
MAX_SOFT_ALPHA = 0x80 / 255  # Of a text shadow and of a shadow token.
MAX_DROP_SHADOW = 12
MAX_PAGE_ALPHA = 0x20 / 255
COVER_TOGETHER = "Together, the background colour and image cover at most one eighth"
# Smaller repeats are drawn a million times over: a tile of a tenth of a pixel stops Firefox.
MIN_TILE, MIN_TILE_SHARE, MIN_REPEAT = 8, 5, 2

MARK = r"[ -!#-/:-@\[-`{-~]"  # ASCII punctuation and the space, without the double quote.
LITERAL = {
    "align-self": re.compile(r"center"),
    "box-sizing": re.compile(r"border-box"),
    "color-scheme": re.compile(r"light|dark"),
    "font-style": re.compile(r"italic|normal"),
    "font-weight": re.compile(r"[3-9][0-9]{2}|normal|bold"),
    "letter-spacing": re.compile(
        r"normal|0|0?\.(?:0[0-9]{0,3}|10{0,3})em|-0?\.0[0-7]?[0-9]?em|(?:0?\.[0-9]{1,2}|1)px"
    ),
    "min-height": re.compile(r"(?:[1-3]?[0-9]|4[0-4])px"),
    "pointer-events": re.compile(r"none"),
    "text-decoration": re.compile(r"underline"),
    "text-transform": re.compile(r"uppercase|none"),
    "z-index": re.compile(r"[0-9]{1,3}"),
}
EMPTY = re.compile(r"\"\"|''")
CONTENT = {
    "page": EMPTY,
    "guide": EMPTY,
    "part": re.compile(r"none"),
    # The second text is what a screen reader says: nothing.
    "heading": re.compile(
        rf"none|(?:\"{MARK}{{0,4}}\"|'(?:(?!'){MARK}){{0,4}}')(?:\s*/\s*(?:\"\"|''))?"
    ),
}
POSITION = {"page": "fixed", "guide": "absolute"}
FIGURE = "#body-model"

# What a refusal tells the author. docs/plugins/THEMES.md has the same words (a test compares them).
FORMS = {
    "background": "colours, gradients, places and sizes in px or %, center, no-repeat, none",
    "background-image": "gradients or none; on select also a picture",
    "mask-image": "gradients or none",
    "-webkit-mask-image": "gradients or none",
    "background-color": "one colour, not currentColor",
    "border-color": "one colour",
    "border": "a width up to 4px, one of solid, dashed, dotted, double, none, and a colour",
    "border-bottom": "a width up to 4px, one of solid, dashed, dotted, double, none, and a colour",
    "border-right": "a width up to 4px, one of solid, dashed, dotted, double, none, and a colour",
    "border-width": "one width up to 4px",
    "border-radius": "lengths up to 24px or var() of --radius-panel or --radius-control; on the "
    "figure's guide also shares in %",
    "box-shadow": "none, or at most two shadows: an outer one moved by at most 6px and blurred by "
    "at most 18px, an inset one by at most 40px each, a spread of at most 1px. For a larger one "
    "set --shadow-1 or --shadow-2",
    "text-shadow": "none, or one shadow moved by at most 1px, blurred by at most 8px and at least "
    "half clear",
    "letter-spacing": "normal, em from -0.079em to 0.1em, or px from 0 to 1px",
    "font-weight": "normal, bold or a number from 300 to 999",
    "font-style": "italic or normal",
    "font-family": "font names, at most twelve",
    "text-transform": "uppercase or none",
    "text-decoration": "underline",
    "min-height": "a length up to 44px",
    "align-self": "center",
    "color-scheme": "light or dark",
    "color": "one solid colour or inherit",
    "filter": "contrast() and brightness() from 0.8 to 1.25, sepia() up to 0.5, drop-shadow() with "
    "lengths up to 12px, each at most once",
    "z-index": "up to three digits",
    "box-sizing": "border-box",
    "pointer-events": "none",
    "position": "fixed over the page, absolute on the figure's stage",
    "content": "empty in a drawing over the page or on the stage; beside a heading at most four "
    'ASCII punctuation marks or spaces, optionally followed by / ""',
    "transform": "translate() and skew()",
} | dict.fromkeys(
    ("inset", "top", "left", "width", "height"),
    "px, %, auto, and calc() or min() with --figure-y, --figure-h and --guide-h",
)
TOKEN_FORMS = {
    "solid": "one solid colour, written out",
    "tint": "one colour, written out, also a see-through one",
    "shadow": "none, or up to four shadows that fall downwards by at most 24px, are blurred by at "
    "most 60px, spread by at most 1px and are at least half clear",
    "local": "one solid colour, or var() of a token with a solid colour",
    "figure": "one colour as #rgb or #rrggbb",
}
# Where an author's first idea is refused, the way that is open.
INSTEAD = {
    ":focus": "Set --focus for the colour of the ring",
    ":focus-visible": "Set --focus for the colour of the ring",
    ":focus-within": "Set --focus for the colour of the ring",
    ":disabled": "Set --disabled-ink, --disabled-fill and --disabled-line",
    "*": "Name what you style; for corners set --radius-panel and --radius-control",
    "outline": "Set --focus for the colour of the ring",
    "font-size": "Sizes belong to the page, which has to fit one screen",
    "opacity": "Give the colour itself an opacity",
    "border-style": "Write the style in border",
    "--line-soft": "It follows --line",
    "--amber-soft": "It follows --amber",
    "--amber-line": "It follows --amber",
    "--amber-glow": "It follows --amber",
    "--success-soft": "It follows --success",
}

IMAGE = re.compile(r"data:image/svg\+xml,([!-~ ]+)")
SVG = "{http://www.w3.org/2000/svg}"
SVG_ELEMENTS = frozenset(
    SVG + name for name in "svg g path circle ellipse line polygon polyline rect".split()
)
SVG_ATTRIBUTES = frozenset(
    "viewBox fill stroke stroke-width stroke-linecap stroke-linejoin fill-rule d cx cy r rx ry x "
    "y x1 y1 x2 y2 width height points".split()
)
SVG_VALUE = re.compile(r"[A-Za-z0-9 .,#+-]*")


# The numbered rules of the published standard. The number is a rule's place in this table: append,
# never reorder or reuse, once a list is published. docs/plugins/THEMES.md has one heading per rule
# with these exact words (tests/test_theme_package.py), so a refusal leads to its explanation.
RULES = {
    "package": "The package has every documented field, each in its documented form, and no other.",
    "size": "The sheet is at most 16 KiB.",
    "encoding": "The sheet is valid UTF-8 text.",
    "character": "Only visible characters, and only the ones the known CSS is written with.",
    "escape": "No backslash, not even in a comment or a string.",
    "comment": "A comment stands before a statement, never inside one.",
    "unclosed": "Every comment, string and block is closed.",
    "structure": "Every bracket has its pair, and no rule stands inside another rule.",
    "nesting": "Brackets are nested at most eight deep.",
    "layer": "The layer order comes first, then one theme layer that holds everything.",
    "at_rule": "No at-rule inside the theme layer but @media, and no @media inside another.",
    "media": "A media query asks only about the size, the orientation or a stated preference.",
    "selector": "A selector uses only the listed parts and names what it styles.",
    "important": "No exclamation mark outside a comment or a string, so no !important.",
    "property": "Only the listed properties are set.",
    "token": "Only the listed tokens are set, on :root, each with its own kind of value.",
    "placement": "A property is set only in the places listed for it.",
    "overlay": "A drawing lets clicks through.",
    "cover": "A drawing over the page is a single, nearly clear layer.",
    "value": "A value has the form and stays within the limits of its property.",
    "amount": "A sheet has at most 200 selectors, a value four layers and a function twelve parts.",
    "text": "The colour of text is solid.",
    "filter": "A filter changes only a canvas or an svg, and only a little.",
    "function": "Only the listed functions are used.",
    "string": "A quoted text is only a font name, a symbol, an attribute value or a picture.",
    "address": "The only address is a picture written out in the background-image of select.",
    "image": "A picture is a small SVG drawing made only of plain shapes.",
}
RULE_NUMBERS = {name: number for number, name in enumerate(RULES, 1)}


class ThemeSheetError(ValueError):
    """One broken rule: the line, the name it is about and what is allowed instead.

    ``about`` is a short CSS name, never a string or a value of the sheet.
    """

    def __init__(self, rule: str, line: int = 0, about: str = "", allowed: str = ""):
        self.rule, self.line, self.about, self.allowed = rule, line, about, allowed
        super().__init__(sentence(rule, line=line, about=about, allowed=allowed))


def sentence(rule: str, *, line: int = 0, about: str = "", allowed: str = "") -> str:
    name = f", {about}" if about else ""
    more = f" {allowed}." if allowed else ""
    return f"rule {RULE_NUMBERS[rule]}{name}: {RULES[rule]}{more}" + (
        f" (line {line})" if line else ""
    )


class Reported(Exception):
    """The reader met text whose problem is already on the list."""


@dataclass(frozen=True)
class Token:
    kind: str
    text: str
    line: int


END = Token("end", "", 0)


MAX_SHOWN = 40
MAX_PROBLEMS = 100


def shown(token: Token) -> str:
    """The token's name for a message; nothing for strings and long texts."""
    if token.kind not in {"ident", "function", "hash", "at", "mark"} or len(token.text) > MAX_SHOWN:
        return ""
    return token.text + ")" if token.kind == "function" else token.text


def refuse(rule: str, token: Token, allowed: str = "", *, about: str | None = None) -> Never:
    name = shown(token) if about is None else about
    raise ThemeSheetError(rule, token.line, name, allowed or INSTEAD.get(name, ""))


def tokens(css: str, problems: list[ThemeSheetError]) -> list[Token]:
    """The tokens; an unknown character is put on the list and stands in them as "bad"."""
    result: list[Token] = []
    position, line = 0, 1
    while position < len(css):
        match = TOKEN.match(css, position)
        if match is None or match.lastgroup is None:
            wrong = css[position]
            if css.startswith("/*", position) or wrong in "\"'":
                raise ThemeSheetError("unclosed", line)
            rule = {"!": "important", "\\": "escape"}.get(wrong, "character")
            problems.append(ThemeSheetError(rule, line, wrong if "!" <= wrong <= "~" else ""))
            result.append(Token("bad", wrong, line))
            position += 1
            continue
        result.append(Token(match.lastgroup, match[0], line))
        line += match[0].count("\n")
        position = match.end()
    return result


def visible(text: str) -> bool:
    """Whether a person reading ``text`` sees everything in it."""
    # Control characters, other line ends, a byte order mark and direction-changing characters are
    # unprintable; the blanks of BLANK are not.
    if not text.isprintable() or BLANK.search(text) is not None:
        return False
    marks = 0
    for character in text:
        marks = marks + 1 if unicodedata.category(character).startswith("M") else 0
        if marks > MAX_STACKED_MARKS:
            return False
    return True


def readable(css: str, problems: list[ThemeSheetError]) -> None:
    """Size, encoding and characters, before anything is read as CSS."""
    try:
        size = len(css.encode("utf-8"))
    except UnicodeEncodeError:
        raise ThemeSheetError("encoding") from None
    if size > SHEET_BYTES:
        raise ThemeSheetError("size")
    for number, text in enumerate(css.split("\n"), 1):
        if "\\" in text:
            problems.append(ThemeSheetError("escape", number))
        if not visible(text.replace("\t", " ")):
            problems.append(ThemeSheetError("character", number))


def sheet_problems(css: str) -> tuple[ThemeSheetError, ...]:
    """Every broken rule, in the order of the sheet; empty for a sheet that is fully understood.

    After a problem the reader goes on with the next declaration or rule, only to tell the author
    more. A sheet with one problem is refused whole, so nothing depends on how well it goes on.
    """
    problems: list[ThemeSheetError] = []
    try:
        readable(css, problems)
        SheetReader(tokens(css, problems), problems).sheet()
    except ThemeSheetError as error:
        problems.append(error)
    except Reported:
        pass
    found: dict[tuple[str, int, str], ThemeSheetError] = {}
    for error in problems:
        found.setdefault((error.rule, error.line, error.about), error)
    return tuple(sorted(found.values(), key=lambda error: error.line)[:MAX_PROBLEMS])


def check_sheet(css: str) -> None:
    """Refuse (``ThemeSheetError``) every sheet that is not fully understood and allowed."""
    problems = sheet_problems(css)
    if problems:
        raise problems[0]


@dataclass(frozen=True)
class PagePaint:
    """Upper bounds for a drawing's colour, image and their combined opacity."""

    colour: float = 0.0
    image: float = 0.0
    combined: float = 0.0
    at: Token = END

    def either(self, other: PagePaint) -> PagePaint:
        """A media query or a gradient the browser may ignore leaves two possible paints."""
        higher = self if self.combined >= other.combined else other
        return PagePaint(
            max(self.colour, other.colour), max(self.image, other.image), higher.combined, higher.at
        )

    def with_background(self, name: Token, node: Node, alpha: float) -> PagePaint:
        # A shorthand resets both layers. The two longhands leave the other layer in place.
        gradient = isinstance(node, Call) and node.name in GRADIENTS
        colour = self.colour if name.text == "background-image" else (0 if gradient else alpha)
        image = self.image if name.text == "background-color" else (alpha if gradient else 0)
        paint = PagePaint(colour, image, colour + image * (1 - colour), name)
        # A function can pass the limited value reader yet be ignored by a CSS engine.
        return paint.either(self) if isinstance(node, Call) else paint


class SheetReader:
    def __init__(self, items: list[Token], problems: list[ThemeSheetError]):
        self.items, self.position, self.problems = items, 0, problems
        self.selectors = 0
        self.page_paint = {"page": PagePaint(), "backdrop": PagePaint()}

    def note(self, error: ThemeSheetError | Reported) -> None:
        """Keep a problem and go on, unless the rest of the sheet cannot be told apart."""
        if isinstance(error, ThemeSheetError):
            if error.rule == "unclosed":
                raise error
            self.problems.append(error)

    def skip(self) -> None:
        """Past the rest of a statement: its ``;``, or the block it opens; not a closing ``}``."""
        depth = 0
        while self.token.kind != "end":
            if self.token.text == "}" and depth == 0:
                return
            token = self.take()
            if token.text == "{":
                depth += 1
            elif token.text == "}":
                depth -= 1
            if depth == 0 and token.text in {";", "}"}:
                return

    @property
    def token(self) -> Token:
        if self.position < len(self.items):
            return self.items[self.position]
        return Token("end", "", self.items[-1].line if self.items else 1)

    def take(self) -> Token:
        token = self.token
        self.position += 1
        return token

    def space(self) -> None:
        while self.token.kind == "space":
            self.position += 1

    def statement(self) -> Token:
        """The first token of the next statement: the only place a comment may stand before."""
        while self.token.kind in {"space", "comment"}:
            self.position += 1
        return self.token

    def until(self, ends: str) -> list[Token]:
        """The tokens before the first unnested mark in ``ends``, with every bracket paired."""
        found: list[Token] = []
        open_brackets: list[str] = []
        while True:
            token = self.token
            if token.kind == "end":
                refuse("unclosed", token)
            if token.kind == "bad":
                raise Reported
            if not open_brackets and token.kind == "mark" and token.text in ends:
                return trimmed(found)
            if token.kind == "comment":
                refuse("comment", token)
            if token.kind == "at" or token.kind == "mark" and token.text in "{};":
                refuse("structure", token)
            if token.kind == "function" or token.text == "(":
                open_brackets.append(")")
            elif token.text == "[":
                open_brackets.append("]")
            elif token.text in {")", "]"} and (
                not open_brackets or open_brackets.pop() != token.text
            ):
                refuse("structure", token)
            if len(open_brackets) > MAX_PARENTHESES:
                refuse("nesting", token)
            found.append(self.take())

    def sheet(self) -> None:
        start = self.statement()
        order = self.layer(";")
        if order not in (LAYERS, LAYERS_BEFORE):
            refuse("layer", start)
        start = self.statement()
        if self.layer("{") != ("theme",):
            refuse("layer", start)
        self.rules(media=True)
        start = self.statement()
        if order == LAYERS_BEFORE and self.layer(";") != ("overrides",):
            refuse("layer", start)
        if self.statement().kind != "end":
            refuse("layer", self.token)
        for paint in self.page_paint.values():
            if paint.combined > MAX_PAGE_ALPHA:
                self.note(ThemeSheetError("cover", paint.at.line, paint.at.text, COVER_TOGETHER))

    def layer(self, end: str) -> tuple[str, ...]:
        """The names of one ``@layer`` that ends with ``;`` (an order) or ``{`` (a block)."""
        if self.statement().text != "@layer":
            refuse("layer", self.token)
        self.take()
        names = split(self.until(end), ",")
        self.take()
        return tuple("".join(token.text for token in name) for name in names)

    def rules(self, *, media: bool) -> None:
        """Style rules up to the closing brace; ``@media`` once, and never inside itself."""
        while (token := self.statement()).text != "}":
            if token.kind == "end":
                refuse("unclosed", token)
            if token.kind == "at" and (token.text != "@media" or not media):
                self.note(ThemeSheetError("at_rule", token.line, shown(token)))
                self.skip()
            elif token.kind == "at":
                self.take()
                if self.prelude(lambda items, token=token: check_media(items, token))[0]:
                    previous = self.page_paint.copy()
                    self.rules(media=False)
                    for kind, paint in previous.items():
                        self.page_paint[kind] = self.page_paint[kind].either(paint)
            else:

                def read(items: list[Token], token: Token = token) -> Rule:
                    self.count(items, token)
                    return read_selectors(items, token)

                block, rule = self.prelude(read)
                if block:
                    self.declarations(rule or Rule(token), inside_media=not media)
        self.take()

    def count(self, items: list[Token], token: Token) -> None:
        """Every selector of the sheet, those inside :not() and :has() too: a browser compares each
        of them with each element."""
        before = self.selectors
        self.selectors += 1 + sum(item.text == "," for item in items)
        if before <= MAX_SELECTORS < self.selectors:
            self.note(
                ThemeSheetError("amount", token.line, "", "Selectors are what commas separate")
            )

    def prelude[T](self, read: Callable[[list[Token]], T]) -> tuple[bool, T | None]:
        """Whether a block follows, and what ``read`` made of the text before it. After a problem
        the block is still read; without one the statement is skipped."""
        start = self.position
        try:
            found = read(self.until("{"))
        except (ThemeSheetError, Reported) as error:
            self.note(error)
            found = None
            self.position = start
            while self.token.text not in {"{", "}", ";"} and self.token.kind != "end":
                self.take()
            if self.token.text != "{":
                self.position += self.token.text == ";"
                return False, None
        self.take()
        return True, found

    def declarations(self, rule: Rule, *, inside_media: bool) -> None:
        seen: set[str] = set()
        while (name := self.statement()).text != "}":
            if name.kind == "end":
                refuse("unclosed", name)
            start = self.position
            try:
                if name.kind == "bad":
                    raise Reported
                if name.kind != "ident":
                    refuse("structure", name)
                self.take()
                self.space()
                if self.token.text != ":":
                    refuse("structure", name)
                self.take()
                value = self.until(";}")
                paint = check_declaration(name, value, rule, inside_media=inside_media)
                if paint is not None:
                    node, alpha = paint
                    self.page_paint[rule.kind] = self.page_paint[rule.kind].with_background(
                        name, node, alpha
                    )
                seen.add(name.text)
                if self.token.text == ";":
                    self.take()
            except (ThemeSheetError, Reported) as error:
                self.note(error)
                seen.add(name.text)
                self.position = start
                self.skip()
        self.take()
        try:
            check_drawing(seen, rule)
        except ThemeSheetError as error:
            self.note(error)


def trimmed(items: list[Token]) -> list[Token]:
    start, end = 0, len(items)
    while start < end and items[start].kind == "space":
        start += 1
    while end > start and items[end - 1].kind == "space":
        end -= 1
    return items[start:end]


def check_media(items: list[Token], rule: Token) -> None:
    if not items:
        refuse("media", rule)
    for token in items:
        known = (
            token.kind == "space"
            or (token.kind == "ident" and token.text in MEDIA_WORDS)
            or (token.kind == "number" and unit(token) in UNITS)
            or (token.kind == "mark" and token.text in "():,<>=")
        )
        if not known:
            refuse("media", token)


def split(items: list[Token], mark: str) -> list[list[Token]]:
    """The parts between unnested commas (or another mark); brackets are already paired."""
    parts: list[list[Token]] = [[]]
    depth = 0
    for token in items:
        if token.kind == "function" or token.text in {"(", "["}:
            depth += 1
        elif token.text in {")", "]"}:
            depth -= 1
        if depth == 0 and token.text == mark:
            parts.append([])
        else:
            parts[-1].append(token)
    return [trimmed(part) for part in parts]


@dataclass(frozen=True)
class Rule:
    """What the selectors of one rule style. ``kind`` is a key of DRAWN, "element", or "unknown"
    for a refused selector, whose declarations are still read for the author's sake."""

    token: Token
    kind: str = "unknown"
    root: bool = False
    select: bool = False
    any_select: bool = False
    picture: bool = False
    after: bool = False
    # What each selector's last part has to be: its element name, ids and classes.
    subjects: tuple[frozenset[str], ...] = ()

    def only(self, names: frozenset[str]) -> bool:
        return all(subject & names for subject in self.subjects)


def read_selectors(items: list[Token], token: Token) -> Rule:
    check_selector_tokens(items)
    selectors = split(items, ",")
    if not all(selectors):
        refuse("selector", token)
    subjects = [compounds(selector) for selector in selectors]
    kinds = {kind_of(parts) for parts in subjects}
    if len(kinds) > 1:
        refuse("placement", token, "Write one rule for each kind of place")
    texts = ["".join(item.text for item in selector) for selector in selectors]
    return Rule(
        token,
        kinds.pop(),
        root=texts == [":root"],
        select=texts == ["select"],
        any_select="select" in texts,
        picture=all(parts[-1][0].text in {"canvas", "svg"} for parts in subjects),
        after=any(parts[-1][-1].text == "after" for parts in subjects),
        subjects=tuple(frozenset(own_names(parts[-1])) for parts in subjects),
    )


def compounds(selector: list[Token]) -> list[list[Token]]:
    """The parts between combinators. Each has to name an element, class, id or attribute, because
    `*`, or a state alone, would style everything at once."""
    parts: list[list[Token]] = [[]]
    depth = 0
    for item in selector:
        if depth == 0 and (item.kind == "space" or item.text == ">"):
            if parts[-1]:
                parts.append([])
            continue
        if item.kind == "function" or item.text == "[":
            depth += 1
        elif item.text in {")", "]"}:
            depth -= 1
        parts[-1].append(item)
    for part in parts:
        named = part and (part[0].kind in {"ident", "hash"} or part[0].text in {".", "["})
        root = len(part) > 1 and part[1].text == "root"
        text = len(part) == 3 and part[2].text in TEXT_PARTS
        if not named and not root and not text:
            refuse(
                "selector", part[0] if part else selector[0], "Begin with an element, class or id"
            )
    return parts


def kind_of(parts: list[list[Token]]) -> str:
    subject = parts[-1]
    if not draws(subject):
        return "element"
    if subject[-1].text in TEXT_PARTS:
        return "text"
    base = subject[:-2]
    if base[-1].text == ":":
        base = base[:-1]
    texts = [item.text for item in base]
    alone = len(parts) == 1
    if alone and texts == ["body"]:
        return "page" if subject[-1].text == "after" else "backdrop"
    if alone and texts[0] == FIGURE:
        return "guide"
    if texts[0] in {"h1", "h2"} or texts == [".", "brand-wordmark"]:
        return "heading"
    # Any other spelling that could match <html> or <body> would get around the limits of "page".
    if not own_names(base) - PAGE_NAMES:
        refuse("placement", subject[-1], "Write exactly body::after or body::before")
    return "part"


def draws(compound: list[Token]) -> bool:
    return len(compound) > 1 and compound[-1].text in PSEUDO_ELEMENTS and compound[-2].text == ":"


def own_names(compound: list[Token]) -> set[str]:
    """The element name, ids and classes a compound requires; not what :not() or :has() mention."""
    names: set[str] = set()
    depth = 0
    before = END
    for item in compound:
        if item.kind == "function" or item.text == "[":
            depth += 1
        elif item.text in {")", "]"}:
            depth -= 1
        elif depth == 0 and before.text == ".":
            names.add("." + item.text)
        elif depth == 0 and before.text != ":" and item.kind in {"ident", "hash"}:
            names.add(item.text)
        before = item
    return names


def check_selector_tokens(items: list[Token]) -> None:
    brackets: list[str] = []
    before, before_that = END, END
    for token in items:
        inside = brackets[-1] if brackets else ""
        if before.text == "[":
            known = token.kind == "ident" and token.text in ATTRIBUTES
        elif inside == "[":
            known = token.kind in {"ident", "string"} or token.text in {"=", "]"}
        elif inside == "nth-child(":
            known = (
                token.kind in {"space", "sign"}
                or token.text in {"odd", "even", "n", "-n", ")"}
                or (token.kind == "number" and unit(token) in {"", "n"})
            )
        elif before_that.text == ":" and before.text in PSEUDO_ELEMENTS:
            # `body::after:hover` would be read as an element and escape the limits of a drawing.
            known = token.text == "," and not brackets
        elif before.text == ":":
            known = pseudo(token, element=before_that.text == ":")
        elif before.text == ".":
            known = token.kind == "ident"
        else:
            # HTML ignores the case of an element name, so BODY would be <body> to a browser and
            # some other element here. Classes and ids are read letter by letter by both.
            if token.kind == "ident" and token.text != token.text.lower():
                refuse("selector", token, "Write element names in lower case")
            # A chain of siblings costs a browser the square of a table's rows.
            if token.kind == "sign" or token.text == "~":
                refuse("selector", token, "Name the element itself, not its neighbour")
            known = token.kind in {"ident", "hash", "space"} or (
                token.kind == "mark" and token.text in ".:,>[)"
            )
        if not known:
            state = before.text == ":" and before_that.text != ":"
            refuse("selector", token, about=(":" if state else "") + shown(token))
        if token.kind == "function" or token.text == "[":
            brackets.append(token.text)
        elif token.text in {")", "]"}:
            brackets.pop()
        before, before_that = token, before
    if before.text in {":", "."}:
        refuse("selector", before)


def pseudo(token: Token, *, element: bool) -> bool:
    if element:
        return token.kind == "ident" and token.text in PSEUDO_ELEMENTS
    if token.kind == "ident":
        return token.text in PSEUDO or token.text in DRAWINGS
    return token.text in PSEUDO_FUNCTIONS or token.text == ":"


def unit(token: Token) -> str:
    match = NUMBER.fullmatch(token.text)
    return match[2] if match else "?"


def amount(token: Token) -> float:
    match = NUMBER.fullmatch(token.text)
    return float(match[1]) if match else 0.0


# Declarations


def check_words(items: list[Token], *, strings: bool) -> None:
    """No address, no unknown function and no text, wherever the value may stand."""
    for token in items:
        function = token.text[:-1].lower() if token.kind == "function" else ""
        if function == "url":
            refuse("address", token)
        if function and function not in FUNCTIONS:
            refuse("function", token)
        if token.kind == "string" and not strings:
            refuse("string", token)


def check_declaration(
    name: Token, value: list[Token], rule: Rule, *, inside_media: bool
) -> tuple[Node, float] | None:
    if name.text == "background-image" and rule.select:
        value = without_images(value)
        if not value:
            return None
    custom = name.text.startswith("--")
    if not custom and name.text not in PROPERTIES:
        refuse("property", name)
    check_words(value, strings=name.text in {"font-family", "content"})
    if custom:
        check_token(name, value, rule, inside_media=inside_media)
        return None
    if rule.kind != "unknown":
        check_place(name, rule)
    if name.text in {"content", "position"} and rule.kind == "unknown":
        return None
    if name.text in BACKGROUNDS and rule.kind in {"page", "backdrop"}:
        return page_background(name, read_value(value, name), dimming=rule.kind == "backdrop")
    if not fits(name, value, rule):
        broken = {"color": "text", "filter": "filter"}.get(name.text, "value")
        refuse(broken, name, "Allowed: " + FORMS[name.text])
    return None


def check_place(name: Token, rule: Rule) -> None:
    if name.text not in (ELEMENT if rule.kind == "element" else DRAWN[rule.kind]):
        refuse("placement", name)
    if rule.kind == "element" and name.text in ONLY_ON and not rule.only(ONLY_ON[name.text]):
        refuse("placement", name, "Only on " + ", ".join(sorted(ONLY_ON[name.text])))
    if name.text == "color-scheme" and not rule.root:
        refuse("placement", name, "Only on :root")
    # The shorthand would undo the size and place the page gives to the picture of a select.
    if name.text == "background" and rule.any_select:
        refuse("placement", name, "On select use background-color")
    if name.text == "filter" and not rule.picture:
        refuse("filter", name, "Every selector ends in canvas or svg")


def fits(name: Token, value: list[Token], rule: Rule) -> bool:
    text = "".join(token.text for token in value)
    if name.text in LITERAL:
        return LITERAL[name.text].fullmatch(text) is not None
    if name.text == "content":
        if rule.kind == "part" and text != "none":
            refuse("placement", name, "Only beside h1, h2 and .brand-wordmark")
        return CONTENT[rule.kind].fullmatch(text) is not None
    if name.text == "position":
        return text == POSITION[rule.kind]
    layers = read_value(value, name)
    if name.text in BACKGROUNDS and rule.kind == "text":
        return ground(layers)
    if name.text == "border-radius":
        return corners(layers, shares=rule.kind in {"guide", "unknown"})
    return VALUES[name.text](layers)


def check_token(name: Token, value: list[Token], rule: Rule, *, inside_media: bool) -> None:
    token, text = name.text, "".join(part.text for part in value)
    figure = token in FIGURE_COLOURS or token == "--figure-floor-width"
    known = token in WORD_TOKENS or token in RADIUS_TOKENS or figure
    if not known and token not in (
        SOLID_TOKENS | TINT_TOKENS | SHADOW_TOKENS | LOCAL_TOKENS | {PAGE_DIMMING}
    ):
        refuse("token", name, INSTEAD.get(token, "") or "It is not one of the listed tokens")
    if token == PAGE_DIMMING or token not in LOCAL_TOKENS and not rule.root and rule.subjects:
        refuse("token", name, "The page sets it" if token == PAGE_DIMMING else "Set it on :root")
    if figure and inside_media:
        refuse(
            "token",
            name,
            "Set it outside @media: the figure reads it when the theme changes, not the window",
        )
    if token in WORD_TOKENS:
        words = sorted(WORD_TOKENS[token] - {""})
        valid, form = text in WORD_TOKENS[token], " or ".join(words)
    elif token in RADIUS_TOKENS:
        most = RADIUS_TOKENS[token]
        found = re.fullmatch(r"0|([0-9]{1,3})px", text)
        valid = found is not None and int(found[1] or 0) <= most
        form = f"0, or one length up to {most}px"
    elif token in FIGURE_COLOURS:
        valid, form = FIGURE_COLOUR.fullmatch(text) is not None, TOKEN_FORMS["figure"]
    else:
        valid, form = check_colour_token(name, value)
    if not valid:
        refuse("token", name, "Allowed: " + form)


def check_colour_token(name: Token, value: list[Token]) -> tuple[bool, str]:
    token = name.text
    layers = read_value(value, name)
    words = {part.text.lower() for part in value}
    # A token that names another could name itself, or double what it holds at every step, and
    # currentColor means another colour wherever the token is used.
    written_out = not words & {"var(", "currentcolor"}
    if token in LOCAL_TOKENS:
        return solid(layers) and "currentcolor" not in words, TOKEN_FORMS["local"]
    if token in SOLID_TOKENS:
        return solid(layers) and written_out, TOKEN_FORMS["solid"]
    if token in TINT_TOKENS:
        return tint(layers) and written_out, TOKEN_FORMS["tint"]
    fits_all = none(layers) or all(map(token_shadow, layers))
    return fits_all and written_out, TOKEN_FORMS["shadow"]


def check_drawing(seen: set[str], rule: Rule) -> None:
    """What the declarations of one rule owe each other."""
    clicks_pass = "pointer-events" in seen
    if rule.kind == "page":
        # Without its fixed place the drawing would be one more row in the page's own grid.
        if seen & (GEOMETRY | {"content", "z-index"}) and "position" not in seen:
            refuse("placement", rule.token, "body::after needs position: fixed", about="")
        if "position" in seen and not clicks_pass:
            refuse("overlay", rule.token, "Add pointer-events: none", about="")
    # The stage clips its guides. ::before stands behind everything else on it, ::after in front.
    if rule.kind == "guide" and rule.after and seen & GEOMETRY and not clicks_pass:
        refuse("overlay", rule.token, "Add pointer-events: none", about="")


# Values: each comma-separated layer is a list of plain tokens and function calls.


@dataclass(frozen=True)
class Call:
    name: str
    arguments: list[list[Node]]


type Node = Token | Call


def read_value(items: list[Token], name: Token) -> list[list[Node]]:
    if not items:
        refuse("token" if name.text.startswith("--") else "value", name, "The value is missing")
    layers = read_layers(iter(items))
    if len(layers) > MAX_LAYERS and name.text != "font-family":
        refuse("amount", name)
    return layers


def read_layers(items: Iterator[Token]) -> list[list[Node]]:
    """The layers up to a closing bracket or the end. ``until`` paired the brackets and limited
    their depth, so the recursion is bounded."""
    layers: list[list[Node]] = [[]]
    for token in items:
        if token.text == ")":
            break
        if token.kind == "function" or token.text == "(":
            arguments = read_layers(items)
            if len(arguments) > MAX_ARGUMENTS:
                refuse("amount", token)
            layers[-1].append(Call(token.text[:-1].lower(), arguments))
        elif token.text == ",":
            layers.append([])
        elif token.kind != "space":
            if token.kind == "number" and unit(token) not in UNITS:
                refuse("value", token, "The units are px, %, em and deg")
            layers[-1].append(token)
    return layers


def word(node: Node) -> str:
    return node.text.lower() if isinstance(node, Token) and node.kind == "ident" else ""


def mark(node: Node, text: str) -> bool:
    return isinstance(node, Token) and node.text == text


def number(node: Node, *units: str) -> bool:
    return isinstance(node, Token) and node.kind == "number" and unit(node) in units


def length(node: Node, most: float, *, least: float | None = None) -> bool:
    """A length in px, or 0, between ``least`` (by default ``-most``) and ``most``."""
    if not isinstance(node, Token) or node.kind != "number":
        return False
    size = amount(node)
    known = unit(node) == "px" or (unit(node) == "" and size == 0)
    return known and (-most if least is None else least) <= size <= most


def opacity(node: Node, *, ground: bool = False) -> tuple[float, float] | None:
    """The least and the greatest opacity a colour can have; None for anything else."""
    if isinstance(node, Token):
        if node.kind == "hash" and HEX_COLOUR.fullmatch(node.text) is not None:
            digits = node.text[1:]
            alpha = {4: digits[3:] * 2, 8: digits[6:]}.get(len(digits), "ff")
            return int(alpha, 16) / 255, int(alpha, 16) / 255
        colour = word(node)
        if ground and colour == "currentcolor":
            return None
        known = COLOUR_WORDS.get(colour)
        return None if known is None else (known, known)
    if node.name == "var":
        return variable_opacity(node)
    if node.name == "color-mix":
        return mixed_opacity(node, ground=ground)
    return function_opacity(node) if node.name in COLOUR_FUNCTIONS else None


def variable_opacity(call: Call) -> tuple[float, float] | None:
    if [len(argument) for argument in call.arguments] != [1]:
        return None
    node = call.arguments[0][0]
    name = node.text if isinstance(node, Token) else ""
    if name in SOLID_TOKENS:
        return 1, 1
    return (0, 1) if name in TINT_TOKENS else None


def mixed_opacity(call: Call, *, ground: bool) -> tuple[float, float] | None:
    if len(call.arguments) != 3:
        return None
    space = [word(node) for node in call.arguments[0]]
    if len(space) != 2 or space[0] != "in" or space[1] not in MIX_SPACES:
        return None
    for argument in call.arguments[1:]:
        shares = [node for node in argument if opacity(node, ground=ground) is None]
        if len(argument) - len(shares) != 1 or len(shares) > 1:
            return None
        if any(
            not (number(node, "%") and isinstance(node, Token) and 0 < amount(node) <= 100)
            for node in shares
        ):
            return None
    return 0, 1  # Shares below 100 % make a mixture see-through.


def function_opacity(call: Call) -> tuple[float, float] | None:
    """rgb() and its relatives with plain numbers only, so no other colour can lend its opacity."""
    name = OLD_NAMES.get(call.name, call.name)
    alpha: list[Node]
    if len(call.arguments) == 1:
        nodes = call.arguments[0]
        cut = next((at for at, node in enumerate(nodes) if mark(node, "/")), len(nodes))
        channels, alpha = nodes[:cut], nodes[cut + 1 :]
        if (cut < len(nodes)) != bool(alpha):
            return None
        if name == "color":
            if not channels or word(channels[0]) not in COLOUR_SPACES:
                return None
            channels = channels[1:]
        known = len(channels) == 3 and all(
            number(node, *units) for node, units in zip(channels, CHANNELS[name], strict=True)
        )
    else:
        if name not in COMMA_CHANNELS or any(len(argument) != 1 for argument in call.arguments):
            return None
        channels = [argument[0] for argument in call.arguments[:3]]
        alpha = [argument[0] for argument in call.arguments[3:]]
        units = tuple(unit(node) if isinstance(node, Token) else "?" for node in channels)
        known = units in COMMA_CHANNELS[name]
    if not known or len(alpha) > 1 or not all(number(node, "", "%") for node in alpha):
        return None
    share = 1.0
    if alpha and isinstance(alpha[0], Token):
        share = amount(alpha[0]) / (100 if unit(alpha[0]) == "%" else 1)
    return max(0.0, min(1.0, share)), max(0.0, min(1.0, share))


def solid(layers: list[list[Node]]) -> bool:
    return len(layers) == 1 and len(layers[0]) == 1 and opacity(layers[0][0]) == (1, 1)


def tint(layers: list[list[Node]]) -> bool:
    return len(layers) == 1 and len(layers[0]) == 1 and opacity(layers[0][0]) is not None


def text_colour(layers: list[list[Node]]) -> bool:
    return solid(layers) or (len(layers) == 1 and [word(n) for n in layers[0]] == ["inherit"])


def gradient(node: Node, colour: Callable[[Node], bool]) -> bool:
    return (
        isinstance(node, Call)
        and node.name in GRADIENTS
        and all(
            colour(part) or number(part, "", "%", "px", "deg") or word(part) in GRADIENT_WORDS
            for argument in node.arguments
            for part in argument
        )
        and all(node.arguments)
        and (node.name != "repeating-linear-gradient" or wide_repeat(node.arguments))
    )


def wide_repeat(arguments: list[list[Node]]) -> bool:
    """A repeat starts at 0 and ends at 2px or 2 % at least, or at the far edge."""
    places = [
        [node for node in argument if isinstance(node, Token) and node.kind == "number"]
        for argument in arguments
        if any(is_colour(node) for node in argument)
    ]
    if not places:
        return False
    first, last = places[0][:1], places[-1][-1:]
    return all(amount(node) == 0 for node in first) and all(
        unit(node) in {"px", "%"} and amount(node) >= MIN_REPEAT for node in last
    )


def wide_tile(layer: list[Node]) -> bool:
    """A repeated background has tiles of a size; one that is not repeated may be a thin line."""
    slashes = [at for at, node in enumerate(layer) if mark(node, "/")]
    if not slashes or any(word(node) == "no-repeat" for node in layer):
        return True
    sizes = [node for node in layer[slashes[0] + 1 :] if number(node, "", "%", "px")]
    return bool(sizes) and all(
        isinstance(node, Token)
        and amount(node) >= {"px": MIN_TILE, "%": MIN_TILE_SHARE}.get(unit(node), float("inf"))
        for node in sizes
    )


def is_colour(node: Node) -> bool:
    return opacity(node) is not None


def is_ground(node: Node) -> bool:
    """A colour for a ground. In the colour of the text it would hide the text for certain."""
    return opacity(node, ground=True) is not None


def ground(layers: list[list[Node]]) -> bool:
    return len(layers) == 1 and len(layers[0]) == 1 and is_ground(layers[0][0])


def background(layers: list[list[Node]]) -> bool:
    return all(layer and wide_tile(layer) for layer in layers) and all(
        is_ground(node)
        or gradient(node, is_ground)
        or number(node, "", "%", "px")
        or word(node) in {"none", "no-repeat", "center"}
        or mark(node, "/")
        for layer in layers
        for node in layer
    )


def gradients(layers: list[list[Node]]) -> bool:
    return all(
        len(layer) == 1 and (gradient(layer[0], is_ground) or word(layer[0]) == "none")
        for layer in layers
    )


def page_background(name: Token, layers: list[list[Node]], *, dimming: bool) -> tuple[Node, float]:
    """Read one background layer and bound the opacity that the theme adds to the page."""
    alphas: list[float] = []

    def faint(node: Node) -> bool:
        if dimming and isinstance(node, Call) and node.name == "var":
            given = [part[0] for part in node.arguments if len(part) == 1]
            return (
                len(given) == len(node.arguments) == 2
                and isinstance(given[0], Token)
                and given[0].text == PAGE_DIMMING
                and word(given[1]) == "transparent"
            )
        range_ = opacity(node)
        if range_ is None or range_[1] > MAX_PAGE_ALPHA:
            return False
        alphas.append(range_[1])
        return True

    if len(layers) == 1 and len(layers[0]) == 1:
        node = layers[0][0]
        if name.text != "background-image" and faint(node):
            return node, max(alphas, default=0)
        if name.text != "background-color":
            if word(node) == "none":
                return node, 0
            if gradient(node, faint):
                return node, max(alphas, default=0)
    refuse("cover", name, "Colours cover at most one eighth, as in #rrggbb20")


def line(layers: list[list[Node]]) -> bool:
    if len(layers) != 1 or not layers[0] or len(layers[0]) > 3:
        return False
    styles = {"solid", "dashed", "dotted", "double", "none"}
    return all(
        length(node, MAX_LINE, least=0) or word(node) in styles or is_colour(node)
        for node in layers[0]
    )


def width(layers: list[list[Node]]) -> bool:
    return len(layers) == 1 and len(layers[0]) == 1 and length(layers[0][0], MAX_LINE, least=0)


def corners(layers: list[list[Node]], *, shares: bool) -> bool:
    return (
        len(layers) == 1
        and 0 < len(layers[0]) <= 4
        and all(
            length(node, MAX_CORNER, least=0)
            or variable(node, CORNER_TOKENS)
            or (shares and number(node, "%"))
            for node in layers[0]
        )
    )


def variable(node: Node, names: frozenset[str]) -> bool:
    """`var()` of one of ``names``, with at most a plain length or share as its fallback."""
    if not isinstance(node, Call) or node.name != "var" or not 0 < len(node.arguments) < 3:
        return False
    if any(len(argument) != 1 for argument in node.arguments):
        return False
    first = node.arguments[0][0]
    fallback = [argument[0] for argument in node.arguments[1:]]
    known = isinstance(first, Token) and first.text in names
    # A fallback is for what the page measures; a corner token always has a value.
    return known and (not fallback or names is FIGURE_PLACES and number(fallback[0], "%", "px"))


def shadow(
    layer: list[Node], *, offset: float, blur: float, down: bool = False
) -> tuple[float, float] | None:
    """The opacity of one shadow whose offsets, blur and spread stay within the limits."""
    colours = [found for node in layer if (found := opacity(node)) is not None]
    sizes = [node for node in layer if opacity(node) is None]
    if len(colours) > 1 or not 2 <= len(sizes) <= 4:
        return None
    if colours and opacity(layer[0]) is None and opacity(layer[-1]) is None:
        return None  # Between two lengths a colour makes the whole shadow unusable.
    spread = MAX_SPREAD
    limits = [(-offset, offset), (0 if down else -offset, offset), (0, blur), (-blur, spread)]
    fits = all(
        length(node, most, least=least) for node, (least, most) in zip(sizes, limits, strict=False)
    )
    # Without a colour a shadow has the colour of the text.
    return (colours or [(1, 1)])[0] if fits else None


def none(layers: list[list[Node]]) -> bool:
    return len(layers) == 1 and [word(node) for node in layers[0]] == ["none"]


def box_shadow(layers: list[list[Node]]) -> bool:
    def fits(layer: list[Node]) -> bool:
        rest = [node for node in layer if word(node) != "inset"]
        inner = len(layer) - len(rest)
        if inner and word(layer[0]) != "inset" and word(layer[-1]) != "inset":
            return False
        most = (MAX_INNER_SHADOW,) * 2 if inner else (MAX_SHADOW_OFFSET, MAX_SHADOW_BLUR)
        return inner < 2 and shadow(rest, offset=most[0], blur=most[1]) is not None

    return none(layers) or (len(layers) <= 2 and all(map(fits, layers)))


def text_shadow(layers: list[list[Node]]) -> bool:
    if none(layers):
        return True
    if len(layers) != 1 or len(layers[0]) > 4:
        return False
    found = shadow(layers[0], offset=MAX_TEXT_SHADOW_OFFSET, blur=MAX_TEXT_SHADOW_BLUR)
    return found is not None and found[1] <= MAX_SOFT_ALPHA


def token_shadow(layer: list[Node]) -> bool:
    """The page puts these on its panels, so they fall downwards and are half clear at least."""
    found = shadow(layer, offset=MAX_TOKEN_SHADOW_OFFSET, blur=MAX_TOKEN_SHADOW_BLUR, down=True)
    return found is not None and found[1] <= MAX_SOFT_ALPHA


def picture_filter(layers: list[list[Node]]) -> bool:
    def fits(node: Node) -> bool:
        if not isinstance(node, Call) or len(node.arguments) != 1:
            return False
        given = node.arguments[0]
        if node.name == "drop-shadow":
            most = MAX_DROP_SHADOW
            return len(given) <= 4 and shadow(given, offset=most, blur=most) is not None
        limits = {
            "brightness": (0.8, 1.25),
            "contrast": (0.8, 1.25),
            "sepia": (0.0, 0.5),
        }.get(node.name)
        if limits is None or len(given) != 1 or not isinstance(given[0], Token):
            return False
        return number(given[0], "") and limits[0] <= amount(given[0]) <= limits[1]

    if none(layers):
        return True
    names = [node.name for node in layers[0] if isinstance(node, Call)]
    # Each at most once: a filter repeated often enough is a strong one, and slow.
    return len(layers) == 1 and len(set(names)) == len(layers[0]) and all(map(fits, layers[0]))


def extent(node: Node) -> bool:
    if isinstance(node, Token):
        return number(node, "px", "%") or node.text == "0" or word(node) == "auto"
    return variable(node, FIGURE_PLACES) or (
        node.name in MATH and all(map(formula, node.arguments))
    )


def formula(nodes: Iterable[Node]) -> bool:
    return all(
        extent(node)
        or number(node, "")
        or (isinstance(node, Token) and (node.kind == "sign" or node.text in {"*", "/"}))
        or (isinstance(node, Call) and node.name == "" and all(map(formula, node.arguments)))
        for node in nodes
    )


def place(layers: list[list[Node]]) -> bool:
    return len(layers) == 1 and 0 < len(layers[0]) <= 4 and all(map(extent, layers[0]))


def transform(layers: list[list[Node]]) -> bool:
    return len(layers) == 1 and all(
        isinstance(node, Call)
        and node.name in TRANSFORMS
        and all(
            len(argument) == 1 and (number(argument[0], "px", "%", "deg") or mark(argument[0], "0"))
            for argument in node.arguments
        )
        for node in layers[0]
    )


def fonts(layers: list[list[Node]]) -> bool:
    return len(layers) <= MAX_ARGUMENTS and all(
        layer
        and all(isinstance(node, Token) and node.kind in {"ident", "string"} for node in layer)
        for layer in layers
    )


VALUES: dict[str, Callable[[list[list[Node]]], bool]] = {
    "background": background,
    "background-color": ground,
    "background-image": gradients,
    "border": line,
    "border-bottom": line,
    "border-color": tint,
    "border-right": line,
    "border-width": width,
    "box-shadow": box_shadow,
    "color": text_colour,
    "filter": picture_filter,
    "font-family": fonts,
    "height": place,
    "inset": place,
    "left": place,
    "mask-image": gradients,
    "-webkit-mask-image": gradients,
    "text-shadow": text_shadow,
    "top": place,
    "transform": transform,
    "width": place,
}


def without_images(items: list[Token]) -> list[Token]:
    """The value with every checked built-in picture taken out."""
    rest: list[Token] = []
    position = 0
    while position < len(items):
        token = items[position]
        if token.text == "url(":
            closed = len(items) > position + 2 and items[position + 2].text == ")"
            if not closed or items[position + 1].kind != "string":
                refuse("address", token)
            check_image(items[position + 1])
            position += 3
        else:
            rest.append(token)
            position += 1
    return rest


def check_image(token: Token) -> None:
    """A small drawing written out in the sheet: shapes only, no text, link, style or script."""
    match = IMAGE.fullmatch(token.text[1:-1])
    if match is None or len(token.text) > MAX_IMAGE_CHARACTERS or "#" in token.text:
        refuse("address", token)
    try:
        source = unquote_to_bytes(match[1]).decode("ascii")
    except UnicodeDecodeError:
        refuse("image", token)
    # No declaration, entity, comment, CDATA or processing instruction reaches the XML parser.
    # The one colon belongs to the SVG namespace: no second address and no prefix fits.
    marked = any(mark in source for mark in ("<!", "<?", "&"))
    if not source.isprintable() or marked or source.count(":") != 1:
        refuse("image", token)
    try:
        root = ElementTree.fromstring(source)
    except ElementTree.ParseError:
        refuse("image", token)
    if root.tag != SVG + "svg":
        refuse("image", token)
    for element in root.iter():
        text = (element.text or "") + (element.tail or "")
        if element.tag not in SVG_ELEMENTS or text.strip():
            refuse("image", token)
        for name, value in element.attrib.items():
            if name not in SVG_ATTRIBUTES or SVG_VALUE.fullmatch(value) is None:
                refuse("image", token)
