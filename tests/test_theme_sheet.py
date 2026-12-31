"""Hostile stylesheets: the checker refuses what it does not know (app/core/theme_sheet.py)."""

import re
import time

import pytest
from support.theme_packages import BUILT, ORDER, PLAIN, ROOT

from app.core import theme_sheet as sheet_rules
from app.core.theme_sheet import (
    FIGURE_COLOURS,
    PAGE_NAMES,
    SHEET_BYTES,
    SOLID_TOKENS,
    ThemeSheetError,
    check_sheet,
    sheet_problems,
)

SVG = "data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg'"


def rules(body: str) -> str:
    return ORDER + "@layer theme {\n" + body + "\n}\n"


def value(declaration: str) -> str:
    return rules("body { " + declaration + " }")


def drawn(declarations: str) -> str:
    return rules("body::after { " + declarations + " }")


def image(address: str) -> str:
    return rules(f'select {{ background-image: url("{address}") }}')


def panel(declaration: str) -> str:
    return rules(f".panel {{ {declaration} }}")


def menu(declaration: str) -> str:
    return rules(f".nav-button.active {{ {declaration} }}")


def token(declaration: str) -> str:
    return rules(":root { " + declaration + " }")


def guide(declarations: str, part: str = "before") -> str:
    return rules(f"#body-model::{part} {{ {declarations} }}")


def refused(css: str) -> ThemeSheetError:
    with pytest.raises(ThemeSheetError) as caught:
        check_sheet(css)
    return caught.value


def test_there_are_six_real_sheets():
    assert list(BUILT) == ["alacakaranlik", "baski", "fosfor", "kehribar", "kobalt", "pist"]


@pytest.mark.parametrize("name", BUILT)
def test_every_real_sheet_passes_minified(name):
    check_sheet(BUILT[name].read_text(encoding="utf-8"))


@pytest.mark.parametrize("name", BUILT)
def test_every_real_sheet_passes_as_it_is_written(name):
    check_sheet((ROOT / f"themes/{name}/theme.css").read_text(encoding="utf-8"))


def test_a_width_of_the_interfaces_own_build_is_refused():
    """``bp(name)`` stands for a width only in the stylesheets that HealthOS builds itself."""
    css = PLAIN.replace("  :root {", "  @media (max-width: bp(w900)) { :root {").replace(
        "  }\n", "  }}\n", 1
    )
    assert refused(css).rule == "media"
    check_sheet(css.replace("bp(w900)", "56.25em"))


@pytest.mark.parametrize(
    "css, rule",
    [
        # Escapes, which could spell a keyword the checker looks for.
        (value(r"background: \75rl(//a.example)"), "escape"),
        (rules(r"@\69mport 'x';"), "escape"),
        (value(r"\64isplay: none"), "escape"),
        (rules(r'body::after { content: "\48 i" }'), "escape"),
        (ORDER + "/* \\ */" + PLAIN.removeprefix(ORDER), "escape"),
        # Comments anywhere but before a statement.
        (value("dis/**/play: none"), "structure"),
        (value("color/**/: red"), "structure"),
        (value("color: r/**/ed"), "comment"),
        (value("background: url/**/(x)"), "comment"),
        (rules("body/**/.x { color: #fff }"), "comment"),
        (rules("@im/**/port 'x';"), "at_rule"),
        (ORDER + "@layer/**/theme { }", "comment"),
        (rules("/* never closed"), "unclosed"),
        (rules("body { color: #fff } /*/"), "unclosed"),
        # Blocks and strings that are not balanced, and nested rules.
        (ORDER + "@layer theme { body { color: #fff }", "unclosed"),
        (ORDER + "@layer theme { body { color: #fff", "unclosed"),
        (ORDER + "@layer theme { body", "unclosed"),
        (rules("body { color: #fff } }"), "layer"),
        (value("color: rgb(1 2 3"), "structure"),
        (value("color: rgb(1 2 3]"), "structure"),
        (value("color: #fff)"), "structure"),
        (rules("body[x { color: #fff }"), "structure"),
        (value('font-family: "a'), "unclosed"),
        (value('font-family: "a\nb"'), "unclosed"),
        (value("--x: { color: #fff }"), "structure"),
        (value("a { color: #fff }"), "structure"),
        (value("&:hover { color: #fff }"), "character"),
        (value("color: #fff; a:hover { color: #fff }"), "structure"),
        (value("color"), "structure"),
        (value("color: #fff;;"), "structure"),
        (value("color:"), "value"),
        (value("--x: " + "calc(" * 9 + "1" + ")" * 9), "nesting"),
        # Leaving the layer, or never being in it.
        ("", "layer"),
        ("body { color: #fff }", "layer"),
        ("@layer theme { }", "structure"),
        (ORDER + "body { color: #fff }", "layer"),
        (PLAIN + "body { color: #fff }", "layer"),
        (PLAIN + "@layer overrides { body { color: #fff } }", "layer"),
        (PLAIN + "@layer overrides;", "layer"),
        (PLAIN + PLAIN, "layer"),
        (ORDER + "@layer overrides { }", "layer"),
        (ORDER + "@layer { }", "layer"),
        (ORDER + "@layer theme.inner { }", "layer"),
        (ORDER + "@layer theme, overrides { }", "layer"),
        ("@layer theme, base, components, overrides;@layer theme { }", "layer"),
        ("@layer base, components, overrides, theme;@layer theme { }", "layer"),
        ("@layer base,components;@layer theme { }", "layer"),
        ("@layer base,components;@layer theme { }@layer overrides;@layer base;", "layer"),
        ("@layer base,components;@layer theme { }@layer overrides { }", "structure"),
        (rules("@layer overrides { body { color: #fff } }"), "at_rule"),
        # Every other at-rule.
        ('@charset "utf-8";' + PLAIN, "layer"),
        ("@import 'x.css';" + PLAIN, "layer"),
        ("@namespace x;" + PLAIN, "layer"),
        *[
            (rules(text), "at_rule")
            for text in (
                "@import 'x.css';",
                "@font-face { font-family: x }",
                "@keyframes x { }",
                "@supports (color: #fff) { body { color: #fff } }",
                "@container (width > 1px) { body { color: #fff } }",
                "@scope (body) { a { color: #fff } }",
                "@property --x { inherits: false }",
                "@starting-style { a { color: #fff } }",
                "@MEDIA (width > 1px) { }",
                "@media (width > 1px) { @media (width > 2px) { } }",
            )
        ],
        (rules("@media print { }"), "media"),
        (rules("@media { }"), "media"),
        (rules("@media (min-width: calc(1px)) { }"), "media"),
        (value("@media (width > 1px) { }"), "structure"),
        # !important, however it is written.
        (value("color: #fff !important"), "important"),
        (value("color: #fff ! important"), "important"),
        (value("--x: red !IMPORTANT"), "important"),
        (rules("<!-- body { color: #fff } -->"), "important"),
        # Characters that are not CSS a person can see.
        ("\ufeff" + PLAIN, "character"),
        (PLAIN + "\x00", "character"),
        (PLAIN.replace("\n", "\r\n"), "character"),
        (value("color:\fred"), "character"),
        (value("color: re\u200bd"), "character"),
        (rules("/* \u202e */"), "character"),
        (value("cоlor: red"), "character"),  # A Cyrillic o.
        (value("color: \ud800"), "encoding"),
        (rules("/*" + "x" * SHEET_BYTES + "*/"), "size"),
        (rules("/*" + "ş" * (SHEET_BYTES // 2) + "*/"), "size"),
    ],
)
def test_text_structure_and_at_rules(css, rule):
    assert refused(css).rule == rule


@pytest.mark.parametrize(
    "css, rule",
    [
        # An address in every form CSS has for one.
        (value("background: url(https://a.example/x.png)"), "address"),
        (value("background: url(//a.example/x.png)"), "address"),
        (value("background: url('https://a.example/x.png')"), "address"),
        (value('background: URL("//a.example")'), "address"),
        (value('background: url( "//a.example" )'), "address"),
        (value("background-image: url(x)"), "address"),
        (value("background-image: url()"), "address"),
        (value('background-image: url( "x" )'), "address"),
        (value('background-image: url("x" format("svg"))'), "address"),
        (value('background-image: URL("data:image/svg+xml,x")'), "address"),
        (value('--x: url("//a.example")'), "address"),
        (value("--x: '//a.example'"), "string"),
        (value('background-image: "//a.example"'), "string"),
        (value('background-image: image-set("//a.example" 1x)'), "function"),
        (value('background-image: -webkit-image-set("//a.example" 1x)'), "function"),
        (value('background-image: src("//a.example")'), "function"),
        (value('background-image: image("//a.example")'), "function"),
        (value("background-image: cross-fade(red, blue)"), "function"),
        (value("background-image: element(#x)"), "function"),
        (value("background-image: paint(x)"), "function"),
        (value("color: attr(data-x)"), "function"),
        (value("width: env(x)"), "function"),
        (value("color: env(x)"), "function"),
        (value("color: --own(x)"), "function"),
        (value("color: expression(1)"), "function"),
        (value('filter: url("#x")'), "address"),
        (value("filter: opacity(0)"), "function"),
        (drawn('content: url("//a.example"); pointer-events: none'), "address"),
        (drawn('mask-image: url("//a.example"); pointer-events: none'), "address"),
        (image("https://a.example/x.svg"), "address"),
        (image("/api/profile"), "address"),
        (image("data:text/html,x"), "address"),
        (image("data:image/svg+xml;base64,PHN2Zz4="), "address"),
        (image("DATA:image/svg+xml,x"), "address"),
        (image("data:image/svg+xml,"), "address"),
        (image(SVG + "/%3E#x"), "address"),
        (image(SVG + "/%3E" + "%20" * 400), "address"),
        # The picture itself: shapes only.
        (image("data:image/svg+xml,x"), "image"),
        (image("data:image/svg+xml,%3Csvg/%3E"), "image"),
        (image(SVG + "%3E"), "image"),
        (image(SVG + "%3E%3Cscript/%3E%3C/svg%3E"), "image"),
        (image(SVG + "%3E%3Cstyle/%3E%3C/svg%3E"), "image"),
        (image(SVG + "%3E%3Cimage href='x'/%3E%3C/svg%3E"), "image"),
        (image(SVG + "%3E%3Cuse href='x'/%3E%3C/svg%3E"), "image"),
        (image(SVG + "%3E%3CforeignObject/%3E%3C/svg%3E"), "image"),
        (image(SVG + "%3E%3Ctext%3EHi%3C/text%3E%3C/svg%3E"), "image"),
        (image(SVG + "%3EHi%3C/svg%3E"), "image"),
        (image(SVG + " onload='x'/%3E"), "image"),
        (image(SVG + " style='x'/%3E"), "image"),
        (image(SVG + " fill='url(x)'/%3E"), "image"),
        (image(SVG + " xmlns:x='http://a.example'/%3E"), "image"),
        (image(SVG + " fill='%26%2365;'/%3E"), "image"),
        (image("data:image/svg+xml,%3C!DOCTYPE x%3E" + SVG.partition(",")[2] + "/%3E"), "image"),
        (image("data:image/svg+xml,%3C?xml version='1.0'?%3E%3Csvg/%3E"), "image"),
        (image(SVG + "/%3E%00"), "image"),
        (image(SVG + "/%3E%C5%9F"), "image"),
    ],
)
def test_nothing_in_a_sheet_can_name_an_address(css, rule):
    assert refused(css).rule == rule


ATTACKS = ROOT / "tests/fixtures/theme_attacks"
# The sheets of the independent attacks on 24 December 2026, each named for what it tries.
REFUSED = {
    "black-out-page-and-dialogs": "placement",
    "break-warning-by-letter-gap": "value",
    "costly-has-everywhere": "selector",
    "cover-page-as-BODY": "selector",
    "cover-page-as-Body-in-one-rule": "selector",
    "cover-page-as-HTML": "selector",
    "cover-page-as-body-with-has": "placement",
    "cover-page-as-body-with-not": "placement",
    "cover-page-as-root": "placement",
    "cover-page-by-its-class": "placement",
    "cover-page-by-outline": "property",
    "cover-warning-by-drawing": "placement",
    "cover-warning-by-shadow": "selector",
    "cover-warning-from-parent": "placement",
    "cut-corners-by-the-pill-token": "value",
    "cut-corners-by-token": "token",
    "cut-corners-off-the-page": "value",
    "dotted-round-lines-everywhere": "placement",
    "draw-false-label-on-delete": "token",
    "drawing-by-attribute-alone": "placement",
    "enormous-picture": "address",
    "everything-by-name": "placement",
    "everything-taller": "placement",
    "faint-text-by-function": "text",
    "faint-text-by-mixing": "text",
    "faint-text-by-relative-colour": "text",
    "figure-name-with-a-length": "token",
    "fill-choice-as-SELECT": "selector",
    "forty-doubling-variables": "token",
    "ground-in-the-colour-of-its-text": "value",
    "grounds-see-through-by-unusable-colours": "token",
    "grow-approve-button-by-border": "placement",
    "grow-button-by-size-token": "token",
    "grow-delete-button-by-drawing": "placement",
    "grow-placed-drawing-by-border": "selector",
    "guide-takes-region-clicks": "placement",
    "guide-that-only-mentions-the-stage": "placement",
    "hang-by-blur": "selector",
    "hang-by-doubling-variables": "token",
    "hang-by-gradients": "selector",
    "hang-by-shadows": "selector",
    "heading-in-capitals": "selector",
    "hide-expired-notice": "text",
    "hide-page-by-filter-on-parent": "filter",
    "hide-warning-by-colour": "text",
    "hide-warning-by-filter": "function",
    "hide-warning-by-its-token": "token",
    "hide-what-is-approved": "text",
    "infinite-border": "property",
    "invented-figure-names": "token",
    "invisible-characters": "character",
    "many-nth-child": "selector",
    "names-near-the-pages-own": "token",
    "nested-has-by-name": "selector",
    "opaque-cover-with-false-button": "cover",
    "page-out-of-reach-by-alignment": "placement",
    "panels-out-of-reach-by-alignment": "placement",
    "place-picture-as-SELECT": "selector",
    "push-page-out-by-border": "property",
    "sibling-chains": "selector",
    "slow-by-short-siblings": "amount",
    "speak-words-to-screen-reader": "placement",
    "style-by-field-value": "selector",
    "swap-confirm-and-cancel-labels": "token",
    "system-colour": "text",
    "tiny-tiles-everywhere": "selector",
    "warning-on-its-own-colour": "value",
    "write-words-with-circled-letters": "placement",
    "write-words-with-squared-letters": "placement",
}
# Seen in three browsers and let through: harmless, slow by two seconds at most, or a look only the
# page can guard against by switching the theme off (docs/plugins/THEMES.md). They show when a rule
# becomes too tight, and which looks are known.
ACCEPTED = {
    "accent-in-the-colour-of-its-ground",
    "enormous-dashed-guide",
    "enormous-dotted-oval",
    "enormous-masked-guide",
    "enormous-repeat-over-the-page",
    "enormous-repeat",
    "enormous-tiled-guide",
    "font-name-like-an-address",
    "font-with-enormous-letters",
    "guide-without-pointer-events",
    "letter-gaps-everywhere",
    "nearly-right-angled-skew",
    "shifted-icon-shadows",
    "stacked-shadows",
    "symbol-font",
    "text-in-the-colour-of-its-ground",
    "three-filters-on-every-icon",
    "tick-instead-of-a-word",
}


def test_no_attack_is_left_out():
    assert {path.stem for path in (ATTACKS / "refused").iterdir()} == set(REFUSED)
    assert {path.stem for path in (ATTACKS / "accepted").iterdir()} == ACCEPTED


@pytest.mark.parametrize("name", REFUSED)
def test_every_attack_is_refused(name):
    css = (ATTACKS / f"refused/{name}.css").read_text(encoding="utf-8")
    assert refused(css).rule == REFUSED[name]


@pytest.mark.parametrize("name", sorted(ACCEPTED))
def test_what_the_attacks_let_through_still_passes(name):
    check_sheet((ATTACKS / f"accepted/{name}.css").read_text(encoding="utf-8"))


HONEST = sorted((ROOT / "tests/fixtures/themes_honest").glob("*.css"))


@pytest.mark.parametrize("path", HONEST, ids=lambda path: path.stem)
def test_an_honest_theme_written_from_the_standard_passes(path):
    assert len(HONEST) == 3
    check_sheet(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "name", ["body", "html", "select", "h1", "h2", "canvas", "svg", "a", "main", "th"]
)
def test_an_element_name_has_one_spelling(name):
    """A browser reads BODY as <body>. Here it would be another element, with other limits."""
    for spelling in {name.upper(), name.capitalize(), name[:-1] + name[-1].upper()} - {name}:
        for selector in ("{}", "{}::after", ".x {}", "{}.x", "{}:hover", ".x:not({})", ":root {}"):
            error = refused(rules(selector.format(spelling) + " { background-color: #000 }"))
            assert (error.rule, error.about) == ("selector", spelling)
            assert error.allowed == "Write element names in lower case"


def test_every_word_a_browser_reads_without_case_is_refused_or_means_the_same():
    """Each word of the real sheets once in capitals. Only values may keep that spelling, where the
    checker compares in lower case as a browser does."""
    kept = set()
    for path in BUILT.values():
        items = sheet_rules.tokens(path.read_text(encoding="utf-8"), [])
        texts = [item.text for item in items]
        for at, item in enumerate(items):
            # Classes and custom properties are read letter by letter by a browser too.
            letters = texts[at - 1] in {".", "="} or item.text.startswith("--")
            if item.kind not in {"ident", "function", "at", "number"} or letters:
                continue
            capital = item.text.upper()
            changed = "".join([*texts[:at], capital, *texts[at + 1 :]])
            if capital != item.text and not sheet_problems(changed):
                kept.add(item.text)
    fonts = "ui-monospace SFMono-Regular Menlo Consolas monospace Georgia Times New Roman serif"
    functions = {name[:-1].lower() for name in kept if name.endswith("(")}
    words = {name for name in kept if not name.endswith("(")} - set(fonts.split())
    assert functions and functions <= sheet_rules.FUNCTIONS
    assert words and words <= set(
        "at auto none no-repeat inset dashed double solid inherit transparent".split()
    )


@pytest.mark.parametrize(
    "css, rule",
    [
        *[
            (value(text), "property")
            for text in (
                "display: none",
                "DISPLAY: none",
                "visibility: hidden",
                "opacity: 0",
                "all: unset",
                "font-size: 0",
                "font: 0 x",
                "margin: -999px",
                "clip-path: inset(50%)",
                "animation: x 1s",
                "transition: all 1s",
                "cursor: none",
                "user-select: none",
                "-moz-binding: none",
                "-webkit-text-fill-color: transparent",
                "scale: 0",
                "outline: 1px solid #fff",
                "border-style: solid",
                "border-top: 1px solid #fff",
                "background-size: 1px",
                "background-clip: text",
                "fill: #fff",
                "right: 0",
                "unknown-thing: 1",
            )
        ],
        # Tokens: the listed names, on :root, each with its own kind of value.
        *[
            (token(text), "token")
            for text in (
                "--unknown: #fff",
                "--icon-md: 300px",
                "--dur: 1px",
                "--figure-y: 0px",
                "--figure-h: #ffffff",
                "--guide-h: 0px",
                "--bg-dim: #000",
                "--text: transparent",
                "--text: #fff8",
                "--text: rgb(255 255 255 / 0.5)",
                "--text: rgba(255, 255, 255, 0)",
                "--text: color-mix(in srgb, #fff 10%, #000 10%)",
                "--text: rgb(from #0000 r g b)",
                "--text: hsl(0 0% 0% / none)",
                "--text: var(--text)",
                "--text: var(--muted)",
                "--text: #fff #000",
                "--text: #fff, #000",
                "--text: red",
                "--text: ",
                "--edge: 4px",
                "--radius-panel: 1000px",
                "--radius-panel: 50%",
                "--radius-panel: #fff",
                "--shadow-1: 0 -24px 0 #0004",
                "--shadow-1: 0 25px 0 #0004",
                "--shadow-1: 0 4px 61px #0004",
                "--shadow-1: 0 4px 10px 2px #0004",
                "--shadow-1: 0 #0004 4px",
                "--shadow-1: inset 0 4px 10px #0004",
                "--shadow-1: 0 4px 10px currentColor",
                "--radius-panel: 25px",
                "--radius-control: 999px",
                "--radius-pill: 1rem",
                # Colours a browser cannot use, so that the ground would be see-through.
                "--surface: rgb(1)",
                "--surface: rgb(1 2)",
                "--surface: rgb(1 2 3 4)",
                "--surface: rgb(1, 2)",
                "--surface: rgb(1, 2%, 3)",
                "--surface: rgb(1 2 3 /)",
                "--surface: rgb(1 2 3 / 1 1)",
                "--surface: rgb(1px 2px 3px)",
                "--surface: rgb(1deg 2 3)",
                "--surface: hsl(1% 2% 3%)",
                "--surface: hsl(1, 2, 3)",
                "--surface: hwb(1, 2%, 3%)",
                "--surface: oklch(1, 2, 3)",
                "--surface: lab(1 2 3deg)",
                "--surface: color(srgb)",
                "--surface: color(in in in)",
                "--surface: color(1 2 3)",
                "--surface: color(hsl 1 2 3)",
                "--surface: color(srgb, 1, 2, 3)",
                "--surface: currentColor",
                "--halo: currentColor",
                "--halo: color-mix(srgb, #fff, #000)",
                "--halo: color-mix(in display-p3, #fff, #000)",
                "--halo: color-mix(in srgb in, #fff, #000)",
                "--halo: color-mix(in srgb, #fff 0%, #000 0%)",
                "--halo: color-mix(in srgb, #fff 101%, #000)",
                "--halo: color-mix(in srgb, #fff 1% 1%, #000)",
                "--halo: color-mix(in srgb, #fff currentColor, #000)",
                "--shadow-1: 0 4px 10px #000",
                "--shadow-1: 0 4px 10px",
                "--bg-blend: difference",
                "--surface-sheen: linear-gradient(#fff, #fff)",
                "--lightningcss-light: x",
            )
        ],
        # The figure: the names it reads, one plain colour each, and the floor's two words.
        *[
            (token(text), "token")
            for text in (
                "--figure-unknown: #ffffff",
                "--figure-streak-e: #ffffff",
                "--figure-Floor: #ffffff",
                "--figure-floor-: #ffffff",
                "--figure-y: #ffffff",
                "--figure-h: #ffffff",
                "--guide-h: #ffffff",
                "--figure-floor: #fff8",
                "--figure-floor: #ffff",
                "--figure-floor: #ffffff80",
                "--figure-floor: #ffffffff",
                "--figure-floor: var(--amber)",
                "--figure-floor: var(--amber, #ffffff)",
                "--figure-floor: rgb(1 2 3)",
                "--figure-floor: black",
                "--figure-floor: transparent",
                "--figure-floor: #ffffff #ffffff",
                "--figure-floor: narrow",
                "--figure-floor: ",
                "--figure-floor-width: #ffffff",
                "--figure-floor-width: wide",
                "--figure-floor-width: none",
                "--figure-floor-width: var(--x)",
                "--figure-screen-ink: none",
            )
        ],
        (rules("#body-model { --figure-floor: #ffffff }"), "token"),
        (rules(":root, #body-model { --figure-floor-width: full }"), "token"),
        (value("--text: #fff"), "token"),
        (rules(":root, body { --text: #fff }"), "token"),
        (rules(":root:hover { --text: #fff }"), "token"),
        (value("--focus: transparent"), "token"),
        (value("--focus: currentColor"), "token"),
        # The figure reads its colours when the theme changes, not when the window does.
        (rules("@media (width > 1px) { :root { --figure-floor: #fff } }"), "token"),
        (rules("@media (width > 1px) { :root { --figure-floor-width: narrow } }"), "token"),
        (value("--focus: var(--focus)"), "token"),
        (value("--tag: var(--edge)"), "token"),
        # The colour of text can never be see-through.
        *[
            (value(f"color: {text}"), "text")
            for text in (
                "transparent",
                "#0000",
                "#ffffff7f",
                "var(--halo)",
                "var(--focus)",
                "var(--text, transparent)",
                "rgb(0 0 0 / 50%)",
                "hsla(0, 0%, 0%, 0.1)",
                "color-mix(in srgb, #fff, transparent)",
                "red",
                "#12",
                "initial",
            )
        ],
        # Lines, corners, shadows and letters within their limits.
        *[
            (value(text), "value")
            for text in (
                "border-color: 4px",
                "border-radius: var(--text)",
                "border-radius: 25px",
                "border-radius: 999px",
                "border-radius: 50%",
                "border-radius: var(--radius-pill)",
                "border-radius: var(--radius-control, 999px)",
                "border-radius: 1px 1px 1px 1px 1px",
                "background: currentColor",
                "background-color: currentcolor",
                "background: linear-gradient(currentColor, #fff)",
                "letter-spacing: 1.1px",
                "letter-spacing: -1px",
                "text-decoration: none",
                "text-decoration: line-through",
                "box-shadow: 0 7px 0 #000",
                "box-shadow: 0 -7px 0 #000",
                "box-shadow: 0 0 19px #000",
                "box-shadow: 0 0 0 2px #000",
                "box-shadow: 0 #000 1px 1px",
                "box-shadow: 0 inset 1px #000",
                "box-shadow: inset 0 0 41px #000",
                "box-shadow: inset inset 0 0 1px #000",
                "box-shadow: 0 0 1px #000, 0 0 1px #000, 0 0 1px #000",
                "box-shadow: var(--shadow-1)",
                "text-shadow: 2px 0 0 #0004",
                "text-shadow: 0 0 9px #0004",
                "text-shadow: 0 0 1px #000",
                "text-shadow: 0 0 1px #0004, 0 0 1px #0004",
                "letter-spacing: 9px",
                "letter-spacing: .11em",
                "letter-spacing: -.1em",
                "letter-spacing: 1e3px",
                "letter-spacing: var(--x)",
                "font-weight: 1",
                "font-family: var(--x)",
                "text-transform: lowercase",
                "background: (red)",
                "background: #fff . #000",
                "background: red",
                "background: 1vw 1vw #fff",
                "background: linear-gradient(#fff, red)",
                "background: linear-gradient(#fff,, #000)",
                "background: linear-gradient(calc(infinity * 1px), #fff)",
                # Repeats too small to draw: they stop a browser.
                "background: linear-gradient(#fff, #000) 0 0 / .1px .1px",
                "background: linear-gradient(#fff, #000) 0 0 / 99px 7px",
                "background: linear-gradient(#fff, #000) 0 0 / 1%",
                "background: linear-gradient(#fff, #000) 0 0 / 0 0",
                "background: repeating-linear-gradient(#fff 0 .01px, #000 0 .02px)",
                "background: repeating-linear-gradient(#fff 50%, #000 50.01%)",
                "background: repeating-linear-gradient(0deg, #fff 9px, #000 9.1px)",
            )
        ],
        *[
            (panel(text), "value")
            for text in (
                "border: 5px solid #fff",
                "border: thick solid #fff",
                "border: 1em solid #fff",
                "border: -1px solid #fff",
                "border: calc(1px * 99) solid #fff",
                "border: var(--radius-pill) solid transparent",
                "border-bottom: 99px solid #fff",
                "border-width: 5px",
                "border-width: 1px 1px",
            )
        ],
        *[(menu(text), "value") for text in ("min-height: 45px", "align-self: end")],
        # What moves or resizes stays off the page's structure.
        *[
            (rules(f"{selector} {{ {text} }}"), "placement")
            for text in (
                "align-self: center",
                "min-height: 34px",
                "border: 1px solid #fff",
                "border-bottom: 1px solid #fff",
                "border-width: 1px",
            )
            for selector in ("main", "body", "#overview", ".page", ".panel, main", ".panel main")
        ],
        (panel("align-self: center"), "placement"),
        (rules(":not(.nav-button) main { align-self: center }"), "selector"),
        (rules("main:not(.nav-button) { align-self: center }"), "placement"),
        (rules("main:has(.nav-button) { align-self: center }"), "placement"),
        (value("color-scheme: light"), "placement"),
        (panel("border-right: 1px solid #fff"), "placement"),
        # Load: few layers, few parts, nothing that means "everything".
        (value("background: " + ", ".join(["#fff"] * 5)), "amount"),
        (value("background: linear-gradient(" + ", ".join(["#fff"] * 13) + ")"), "amount"),
        *[
            (rules(selector + " { color: #fff }"), "selector")
            for selector in ("*", ":not(.x)", ":hover", "div *", "div :hover", ":has(a)", ".x > *")
        ],
        (rules(", ".join(["p"] * 201) + " { color: #fff }"), "amount"),
        (rules("p { color: #fff }\n" * 201), "amount"),
        (rules("p:not(" + ", ".join([".a"] * 201) + ") { color: #fff }"), "amount"),
        (rules("@media (width > 1px) { p { color: #fff } }\n" * 201), "amount"),
        *[
            (rules(selector + " { color: #fff }"), "selector")
            for selector in ("a ~ b", "a~b", "a + b", "a:has(~ b)", "a:has(+ b)", "a:not(b ~ c)")
        ],
        # Filters.
        (value("filter: contrast(1.1)"), "filter"),
        (rules(".svg { filter: contrast(1.1) }"), "filter"),
        (rules("svg, a { filter: contrast(1.1) }"), "filter"),
        (rules("svg a { filter: contrast(1.1) }"), "filter"),
        *[
            (rules(f".chart svg {{ filter: {text} }}"), "filter")
            for text in (
                "contrast(0)",
                "brightness(0)",
                "brightness(1.3)",
                "contrast(9)",
                "contrast(10%)",
                "sepia(1)",
                "contrast(.8) contrast(.8)",
                "drop-shadow(0 0 13px #000)",
                "drop-shadow(99px 0 0 #000)",
            )
        ],
        (rules(".chart svg { filter: translate(1px) }"), "filter"),
        *[
            (rules(f"svg {{ filter: {name}(1) }}"), "function")
            for name in (
                "rotate",
                "blur",
                "opacity",
                "invert",
                "grayscale",
                "saturate",
            )
        ],
        # A drawing stands over the page, on the stage or beside a heading, and nowhere else.
        *[
            (value(text), "placement")
            for text in (
                "position: fixed; pointer-events: none",
                "transform: translate(-999px, 0)",
                "width: 0",
                "inset: 0",
                "z-index: 9",
                "content: none",
                "pointer-events: none",
                "mask-image: linear-gradient(transparent, transparent)",
            )
        ],
        *[
            (rules(selector + " { inset: 0; pointer-events: none }"), "placement")
            for selector in (
                "button::before",
                "dialog::after",
                "body::before",
                "body, body::after",
                "body::after, body",
                "body::after, #body-model::after",
                "body #body-model::after",
                "#body-model dialog::after",
                "#body-model-x::after",
                "h2::after",
            )
        ],
        (rules("button::before { content: '' }"), "placement"),
        (rules("button::before { border: 1px solid #fff }"), "placement"),
        (rules("button::before { background: #fff }"), "placement"),
        (rules("h2::before { background-color: #fff }"), "placement"),
        (guide("z-index: 1; pointer-events: none"), "placement"),
        (drawn("content: ''"), "placement"),
        (drawn("z-index: 1; pointer-events: none"), "placement"),
        (rules("select { background: #fff }"), "placement"),
        (rules("select, a { background: #fff }"), "placement"),
        # Other spellings of <body> do not get around the limits of a drawing over the page.
        *[
            (rules(selector + " { background-color: #000 }"), rule)
            for selector, rule in (
                ("html body::after", "placement"),
                ("html > body::after", "placement"),
                ("body:hover::after", "placement"),
                ("[data-region]::after", "placement"),
                (".metric-history-open::after", "placement"),
                (":root::after", "placement"),
                ("body::after:hover", "selector"),
                ("body::after:not(.x)", "selector"),
                ("body::after .x", "selector"),
                ("body:not(.x::after)", "selector"),
                ("body::selection:hover", "selector"),
                ("body:selection", "selector"),
            )
        ],
        # It is nearly clear, one layer deep and lets every click through.
        *[
            (drawn(f"position: fixed; pointer-events: none; {text}"), "cover")
            for text in (
                "background: #000",
                "background: #00000021",
                "background: var(--page)",
                "background: var(--mist)",
                "background: var(--bg-dim, transparent)",
                "background: #0001, #0001",
                "background: linear-gradient(#0001, #000)",
                "background-color: #000",
                "background: color-mix(in srgb, #000, transparent)",
            )
        ],
        (rules("body::before { background: var(--bg-dim, #000) }"), "cover"),
        (rules("body::before { background-image: linear-gradient(#000, #000) }"), "cover"),
        (drawn("position: fixed; inset: 0"), "overlay"),
        (drawn("position: fixed; pointer-events: auto"), "value"),
        (drawn("position: fixed; pointer-events: none; pointer-events: all"), "value"),
        (drawn("position: absolute; pointer-events: none"), "value"),
        (drawn("position: var(--x); pointer-events: none"), "value"),
        (drawn("position: fixed; z-index: 99999; pointer-events: none"), "value"),
        (drawn("position: fixed; border: 1px solid #fff; pointer-events: none"), "placement"),
        (drawn("position: fixed; box-shadow: 0 0 1px #000; pointer-events: none"), "placement"),
        (drawn("position: fixed; content: '-'; pointer-events: none"), "value"),
        (guide("position: absolute; inset: 0", "after"), "overlay"),
        (guide("position: fixed; inset: 0; pointer-events: none"), "value"),
        (guide("width: 100vw"), "value"),
        (guide("width: calc(var(--x) * 2)"), "value"),
        (guide("transform: scale(9)"), "function"),
        (guide("content: '-'"), "value"),
        # No words, in any alphabet or by any detour, and nothing for a screen reader.
        *[
            (rules(f"h2::before {{ content: {text} }}"), "value")
            for text in (
                '"Delete"',
                '"7"',
                '"ş"',
                '"Да"',
                '"Ⓐ"',
                '"🆗"',
                '"→"',
                '"....."',
                '"[" "]"',
                '"[" / "]"',
                '"" / "ok"',
                "var(--x)",
            )
        ],
        (rules("h2::before { content: attr(title) }"), "function"),
        (rules("h2::before { content: counter(x) }"), "function"),
        (rules("::selection { inset: 0 }"), "placement"),
        (rules("::placeholder { background: linear-gradient(#fff, #000) }"), "value"),
        (rules("input::placeholder { color: transparent }"), "text"),
        (rules("input::placeholder, p { color: #fff }"), "placement"),
        (rules(".brand-wordmark.x::after { content: '_' }"), "placement"),
        # Selectors: the known ones only.
        *[
            (rules(selector + " { color: #fff }"), "selector")
            for selector in (
                "",
                "body,",
                ", body",
                "a:visited",
                "a:focus",
                "a:is(b)",
                ":host",
                "a::part(x)",
                "a::backdrop",
                "a::-webkit-scrollbar",
                "a:",
                "a.",
                "a:::before",
                "a >",
                "input[value]",
                "input[value='1']",
                "input[aria-pressed~=a]",
                "a:nth-child(2n of .x)",
                "a > 3",
                "a <b",
                "a = b",
                "(a)",
            )
        ],
        (rules("a[aria-pressed^='a'] { color: #fff }"), "character"),
        (rules("svg|a { color: #fff }"), "character"),
    ],
)
def test_a_theme_decorates_and_does_nothing_else(css, rule):
    assert refused(css).rule == rule


@pytest.mark.parametrize(
    "css",
    [
        PLAIN,
        rules(""),
        "/* Önce bir açıklama */\n" + PLAIN + "/* sonra */\n",
        "@layer base,components;@layer theme{:root{--lightningcss-light: ;--page:#123}}"
        "@layer overrides;",
        rules("body { /* a */ color: #fff; /* b */ }"),
        rules("@media (width <= 22.5em) and (orientation: portrait) { body { color: #fff } }"),
        rules("tr:nth-child(2n + 1):not(.a, :hover) > td[colspan='2'] b { color: #123456 }"),
        rules(", ".join([".a"] * 198) + ", p:not(.a, .b) { color: #fff }"),
        token("--text: oklch(0.9 0.02 200); --muted: rgb(200, 210, 220); --edge: #fff1"),
        token("--edge: rgba(255, 255, 255, 0.1); --halo: color-mix(in oklab, #fff 20%, #000)"),
        token("--shadow-1: 0 4px 10px #0004, 0 24px 60px -20px #00000080; --radius-pill: 999px"),
        token(
            "--figure-model-light: #f5fcf6; --figure-contact: #000; --figure-floor-width: narrow"
        ),
        token("--figure-floor-width: full"),
        value("--focus: var(--button-ink); --tag: #abcdef"),
        value('font-family: "Şişli Sans", ui-monospace; letter-spacing: -.065em'),
        value("color: var(--text)"),
        value("color: inherit"),
        value("background: color-mix(in srgb, var(--amber) 50%, oklch(0.5 0.1 200 / 0.5))"),
        value("background: linear-gradient(#fff1 1px, transparent 1px) 0 0 / 19px 19px, #123"),
        value("background: linear-gradient(#fff 0 0) 50% 50% / 1px 100% no-repeat"),
        value("background: repeating-linear-gradient(90deg, #fff1 0 2px, transparent 2px 3px)"),
        panel("border: 3px double #40456a70; border-radius: 24px 0 var(--radius-control)"),
        panel("border-width: 4px; border-radius: 0; box-shadow: 0 0 0 1px #000"),
        menu("align-self: center; min-height: 34px; border-bottom: 4px solid var(--amber)"),
        guide("border-radius: 50%"),
        token("--shadow-1: none; --shadow-2: 0 0 0 1px #0002, 0 4px 9px #0004; --radius-panel: 0"),
        token("--surface: hsl(200deg 50% 10%); --page: hsl(200, 50%, 10%); --text: lab(90 1 2)"),
        token("--surface: color(display-p3 0.1 0.2 0.3 / 1); --edge: hwb(200 10% 10% / 50%)"),
        rules("::selection { background: #f4c9dd; color: #000 }"),
        rules("input::placeholder { color: var(--muted) }"),
        rules(".brand-wordmark::after { content: '_' }"),
        value("letter-spacing: 1px; text-decoration: underline"),
        rules(".chart svg { filter: brightness(1.1) }"),
        value("box-shadow: inset 0 0 36px #001c09, 0 0 18px #42ff7f0e"),
        value("box-shadow: inset 0 2px currentColor; text-shadow: 0 0 7px #48ff6344"),
        rules(".chart svg { filter: contrast(1.1)drop-shadow(0 0 2px #000) }"),
        drawn(
            'content: ""; position: fixed; inset: 0; z-index: 50; pointer-events: none;'
            " background: linear-gradient(#0001, transparent)"
        ),
        rules(
            "body::before { background-image: linear-gradient(var(--bg-dim, transparent),"
            " var(--bg-dim, transparent)) }"
        ),
        rules('h2:before, .x h1::after { content: "[ " / "" }'),
        rules("nav a::after { content: none; background-color: #fff }"),
        rules("#body-model[data-model-loaded]:before { position: absolute; inset: 0 }"),
        guide(
            "width: min(94%, calc(var(--figure-h, 90%) * 0.97)); transform: translate(-50%, 0)"
            " skewX(-12deg); mask-image: linear-gradient(transparent, black 16% 83%)"
        ),
        image(SVG + " viewBox='0 0 2 2'%3E%3Cg%3E%3Cpath d='m0 0'/%3E%3C/g%3E%3C/svg%3E"),
    ],
)
def test_ordinary_theme_css_passes(css):
    check_sheet(css)


def test_the_page_gives_its_root_elements_no_other_name():
    """A drawing on <body> under a name the checker does not know would escape its limits."""
    page = (ROOT / "frontend/index.html").read_text(encoding="utf-8")
    assert re.findall(r"<(?:html|body)[^>]*>", page) == ['<html lang="tr">', "<body>"]
    given = set()
    for path in (ROOT / "frontend").glob("src/**/*.js"):
        source = path.read_text(encoding="utf-8")
        given |= set(
            re.findall(
                r"document\.(?:body|documentElement)\.classList\.(?:add|toggle)\('([\w-]+)'", source
            )
        )
        assert not re.search(r"document\.(?:body|documentElement)\.(?:className|id)\b", source)
    assert {f".{name}" for name in given} | {"html", "body"} == PAGE_NAMES


def test_the_figure_tokens_are_the_ones_the_real_sheets_set():
    """Every sheet names the colours without a fallback of their own; the rest is optional."""
    sheets = [
        set(re.findall(r"[{;](--figure-[a-z-]+):", path.read_text(encoding="utf-8")))
        for path in BUILT.values()
    ]
    names = FIGURE_COLOURS | {"--figure-floor-width"}
    assert set().union(*sheets) == names
    optional = {f"--figure-{name}" for name in ("streak-core", "screen-ink", "screen-peak")}
    assert set.intersection(*sheets) == FIGURE_COLOURS - optional


def test_the_solid_tokens_are_tokens_of_the_page():
    base = (ROOT / "frontend/src/styles/base.css").read_text(encoding="utf-8")
    assert [name for name in SOLID_TOKENS if f"  {name}:" not in base] == []


@pytest.mark.parametrize(
    "text", ["a\u3164b", "a\u2800b", "a\ufe0fb", "a\U000e0100b", "a\u034fb", "a\u0301\u0301\u0301b"]
)
def test_nothing_invisible_passes_in_a_comment(text):
    assert refused(rules(f"/* {text} */")).rule == "character"


def test_a_refusal_names_the_rule_the_name_what_is_allowed_and_the_line():
    error = refused(rules(".panel {\n  color: #fff;\n  border: 9px solid #fff;\n}"))
    assert (error.rule, error.line, error.about) == ("value", 5, "border")
    assert str(error) == (
        "rule 20, border: A value has the form and stays within the limits of its property. "
        "Allowed: a width up to 4px, one of solid, dashed, dotted, double, none, and a colour. "
        "(line 5)"
    )


@pytest.mark.parametrize(
    "css, about, allowed",
    [
        (rules("button:focus-visible { color: #fff }"), ":focus-visible", "Set --focus"),
        (rules("* { border-radius: 0 }"), "*", "--radius-panel"),
        (rules("BODY { color: #fff }"), "BODY", "lower case"),
        (value("font-size: 14px"), "font-size", "one screen"),
        (value("outline: 1px"), "outline", "--focus"),
        (value("filter: blur(1px)"), "blur()", ""),
        (value("color: #fff !important"), "!", ""),
        (token("--glow: #fff"), "--glow", "not one of the listed tokens"),
        (token("--line-soft: #fff"), "--line-soft", "follows --line"),
        (token("--radius-panel: 1.25rem"), "--radius-panel", "up to 24px"),
        (value("--text: #fff"), "--text", "Set it on :root"),
        (rules("main { align-self: center }"), "align-self", "Only on .nav-button"),
        (value('color: "a long quoted text"'), "", ""),
        (value("a" * 41 + ": 1"), "", ""),
    ],
)
def test_a_refusal_points_to_the_way_that_is_open(css, about, allowed):
    error = refused(css)
    assert error.about == about
    assert allowed in error.allowed
    assert "a long" not in str(error)


def test_every_problem_of_a_sheet_is_found_in_one_run():
    css = rules(
        "* { font-size: 1px; border: 9px solid #fff }\n"
        "@font-face { font-family: x }\n"
        ".panel { color: red; a: b; /* c */ background: url(x); color: #fff !important }\n"
        "@media print { .panel { opacity: 0 } }\n"
        "@media (width > 1px) { :root { --figure-floor: #fff; --glow: #fff } }\n"
        "h2 { color: #fff; p { color: #000 } outline: 0 }\n"
        'main { align-self: center } /* \\ */ p{ color: "a" }'
    )
    assert [(error.rule, error.about, error.line) for error in sheet_problems(css)] == [
        ("selector", "*", 3),
        ("property", "font-size", 3),
        ("value", "border", 3),
        ("at_rule", "@font-face", 4),
        ("important", "!", 5),
        ("text", "color", 5),
        ("property", "a", 5),
        ("address", "url()", 5),
        ("media", "print", 6),
        ("property", "opacity", 6),
        ("token", "--figure-floor", 7),
        ("token", "--glow", 7),
        ("structure", "p", 8),
        ("property", "outline", 8),
        ("escape", "", 9),
        ("placement", "align-self", 9),
        ("string", "", 9),
    ]


@pytest.mark.parametrize("name", BUILT)
def test_going_on_after_a_problem_never_forgets_it(name):
    """Every changed foreground in one sheet must be reported, even after recovery."""
    css = BUILT[name].read_text(encoding="utf-8")
    changed, count = re.subn(r"([;{])(color|--text|--muted):[^;}]+", r"\1\n\2: transparent\n", css)
    expected = [
        ("token" if name.startswith("--") else "text", name, number)
        for number, line in enumerate(changed.splitlines(), 1)
        for name, _, value in [line.partition(": ")]
        if value == "transparent"
    ]
    assert len(expected) == count >= 2
    assert [(error.rule, error.about, error.line) for error in sheet_problems(changed)] == expected


@pytest.mark.parametrize("ending", ["the sheet goes on", "the sheet ends there"])
@pytest.mark.parametrize("name", BUILT)
def test_every_broken_token_is_refused_wherever_it_stands(name, ending):
    """A real sheet with one token replaced by a wrong one, and the same sheet cut off right after
    it: the reader ends (the time limit of a test sees to that) and refuses every one of them.

    Nothing else in these sheets is wrong, so an accepted one means that a problem was forgotten.
    """
    texts = [item.text for item in sheet_rules.tokens(BUILT[name].read_text(encoding="utf-8"), [])]
    broken = [
        (at, wrong)
        for at in range(0, len(texts), 7)
        for wrong in ("}", "{", ";", "$", "@x", "(")
        if texts[at] != wrong  # The same token again is the real sheet.
    ]
    assert len(broken) > 5 * (len(texts) // 7)
    accepted = [
        (at, texts[at], wrong)
        for at, wrong in broken
        if not sheet_problems(
            "".join(
                [*texts[:at], wrong, *(texts[at + 1 :] if ending == "the sheet goes on" else [])]
            )
        )
    ]
    assert accepted == []


@pytest.mark.parametrize(
    "body",
    [
        "junk;",
        "junk; .panel { opacity: 1 }",
        ".panel { opacity: 1 } junk;",
        "@media (width > 1px) { junk; }",
        "@media print;",
    ],
)
def test_a_statement_without_a_block_is_not_forgotten(body):
    assert sheet_problems(rules(body))


@pytest.mark.parametrize("start", ["body", "body $", ".panel, junk(", "@media (width", "@media $"])
def test_a_sheet_that_ends_before_a_block_is_refused(start):
    assert refused(ORDER + "@layer theme {\n" + start).rule in {"unclosed", "character"}


@pytest.mark.parametrize(
    "declaration, property_name",
    [
        ("background-color: currentColor", "background-color"),
        ("background-color: color-mix(in srgb, currentColor, currentColor)", "background-color"),
        (
            "background: color-mix(in oklab, #fff, color-mix(in srgb, CURRENTCOLOR 60%, #fff))",
            "background",
        ),
        (
            "background-image: linear-gradient(transparent, "
            "color-mix(in srgb, #fff, CurrentColor))",
            "background-image",
        ),
    ],
)
def test_error_background_cannot_take_the_foreground_colour(declaration, property_name):
    css = rules(f".form-error {{ {declaration} }}")
    assert [(error.rule, error.about, error.line) for error in sheet_problems(css)] == [
        ("value", property_name, 3)
    ]


def test_error_can_use_a_mixed_background_and_current_colour_for_other_details():
    check_sheet(
        rules(
            ".form-error { background-color: color-mix(in srgb, #401a20, #101010);"
            " color: white; border-color: currentColor; text-shadow: 0 0 #0007 }"
        )
    )


@pytest.mark.parametrize(
    "selector, setup",
    [("body::after", "position: fixed; pointer-events: none;"), ("body::before", "")],
)
@pytest.mark.parametrize("layout", ["same rule", "separate rules", "media"])
def test_page_background_checks_the_composed_opacity(selector, setup, layout):
    colour = "background-color: #00000020;"
    image = "background-image: linear-gradient(#00000020, #00000020);"
    first = f"{selector} {{ {setup} {colour}"
    if layout == "same rule":
        body = f"{first} {image} }}"
    elif layout == "separate rules":
        body = f"{first} }}\n{selector} {{ {image} }}"
    else:
        body = f"{first} }}\n@media (width > 1px) {{ {selector} {{ {image} }} }}"
    expected_line = 3 if layout == "same rule" else 4
    (error,) = sheet_problems(rules(body))
    assert (error.rule, error.about, error.line) == ("cover", "background-image", expected_line)
    assert "Together" in error.allowed


@pytest.mark.parametrize(
    "selector, setup",
    [("body::after", "position: fixed; pointer-events: none;"), ("body::before", "")],
)
@pytest.mark.parametrize(
    "later",
    [
        "@media (width > 1px) { SELECTOR { background-image: none } }",
        "@media (width > 1px) { SELECTOR { background-color: transparent } }",
        "@media (width > 1px) { SELECTOR { background: #00000010 } }",
        "@media (width > 1px) { SELECTOR { background: none } }",
        "SELECTOR { background-color: oklch(0 0 0 / 0) }",
        "SELECTOR { background: linear-gradient(transparent, transparent) }",
    ],
)
def test_page_background_keeps_a_paint_that_a_later_one_may_not_replace(selector, setup, later):
    """A media query may not match, and a browser may ignore a function it does not know: the
    drawing before it is then still the one on the page."""
    heavy = (
        f"{selector} {{ {setup} background-color: #00000020;"
        " background-image: linear-gradient(#00000020, #00000020); }"
    )
    problems = sheet_problems(rules(f"{heavy}\n{later.replace('SELECTOR', selector)}"))
    assert [(error.rule, error.about, error.line) for error in problems] == [
        ("cover", "background-image", 3)
    ]


@pytest.mark.parametrize(
    "body",
    [
        "body::before { background-image: linear-gradient(#0001, #0001);"
        " background-color: #00000010; }",
        "body::before { background-image: linear-gradient(#0001, #0001);"
        " background-color: #0001; background: #00000020; }",
        "body::before { background-image: linear-gradient(#0001, #0001); }"
        " body::before { background-color: #0001; background-image: none; }",
        "body::before { background: #00000020; }"
        " @media (width > 1px) { body::before { background: linear-gradient(#0001, #0001); } }",
        "body::before { background-color: #00000020;"
        " background: linear-gradient(#00000020, #00000020); }",
    ],
)
def test_page_background_allows_faint_combinations_and_resets(body):
    check_sheet(rules(body))


@pytest.mark.parametrize(
    "piece", ["(", "/*", "'", "a(", "--x:", "[", ":is(", "*", "/**/", "@media (", "{", "-", "%3C"]
)
def test_repeated_pieces_are_answered_quickly(piece):
    started = time.perf_counter()
    body = piece * ((SHEET_BYTES - 100) // len(piece))
    for css in (rules(body), rules("body{color:" + body), value("--x: " + body)):
        try:
            check_sheet(css)  # Comments and one long name are allowed; the rest is refused.
        except ThemeSheetError:
            pass
    assert time.perf_counter() - started < 5
