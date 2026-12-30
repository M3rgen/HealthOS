# HealthOS theme standard

For anyone who wants to write and publish a theme. You need to know CSS; you do not need to know
the HealthOS code.

- [What a theme is](#what-a-theme-is)
- [The package](#the-package)
- [The sheet](#the-sheet): the tokens and selectors to set, and the ones to leave alone
- [The rules](#the-rules), numbered; a refusal names the number
- [Try it on your own installation](#try-it-on-your-own-installation)
- [When a theme makes the page unusable](#when-a-theme-makes-the-page-unusable)
- [Before you submit](#before-you-submit)
- [What the reviewer checks](#what-the-reviewer-checks)
- [How HealthOS stores and serves a theme](#how-healthos-stores-and-serves-a-theme)

## What a theme is

A theme changes how the interface looks. It is one stylesheet with a short description. It runs no
code, asks for no permission and is not a plugin: [the plugin standard](STANDARD.md) does not apply
to it.

The person who installs a theme chooses its look. If a theme makes the page hard to use, that is for its
author and its user to put right, and there is always a
[way back](#when-a-theme-makes-the-page-unusable). HealthOS does not promise that a theme is readable or
beautiful. That is the author's work, and this page is the list of what to get right. HealthOS itself refuses only what it can check by machine, because a
theme is styling from outside the project, shown beside health data.

Two words are used with one meaning each on this page:

- **Rule** (numbered): the product checks it. A sheet that breaks one cannot be listed, installed
  or served.
- **Guidance** (marked *not checked by the product*): nothing stops you, but the reviewer looks for
  it and a theme that ignores it is not listed.

## The package

A theme is one folder, named after the theme's id, with two files:

```text
themes/
  deniz/
    theme.json
    theme.css
```

The id is 1 to 48 lower-case letters, digits and hyphens, and starts with a letter or a digit.
`nil` is the built-in default look: a theme with this id can never be installed. `theme.json` has exactly these fields:

```json
{
  "version": "1.0.0",
  "name": { "tr": "Deniz", "en": "Sea" },
  "style": { "tr": "Gece mavisi", "en": "Night blue" },
  "swatches": ["#0c2030", "#7fc8e8", "#e8c87f"],
  "light": false,
  "changes": { "tr": "İlk sürüm.", "en": "First version." },
  "healthos_min": "0.3.1.1",
  "healthos_max_exclusive": "0.4.0",
  "author": "Example Author",
  "license": "MIT"
}
```

| Field | Form |
| --- | --- |
| `version` | Semantic version, `1.0.0`. Raise it with every change of the sheet. |
| `name` | Turkish and English, one line, at most 40 characters each: a name that does not start with the word Nil or Nile, the default theme's, has no word with varsayılan or default in it, and is none of the four with spaces or signs between its letters; the look-alike letters listed under rule 1 of the theme standard count as the letters they look like ([rule 1](#rule-1-the-package-has-every-documented-field-each-in-its-documented-form-and-no-other)). |
| `style` | A few words on the look, Turkish and English, at most 120 characters each. |
| `swatches` | Three colours as `#rrggbb` in lower case: ground, accent, second accent. |
| `light` | `true` for a light theme. The sheet says the same in `color-scheme` (rule 1). |
| `changes` | What is new in this version, Turkish and English, one line, at most 600 characters each. |
| `healthos_min`, `healthos_max_exclusive` | The HealthOS versions you tried it on: from the first, up to but not including the second. Installing and updating the theme check this; an installed theme stays after an upgrade of HealthOS. |
| `author` | The name to show, at most 80 characters. |
| `license` | An SPDX identifier such as `MIT` or `CC-BY-4.0`. |

The registry offers themes in one file, `themes.json`: `schema_version` (`1`) and `themes`, at most
64 entries and 1 MiB. An entry is `theme.json` plus three computed fields: `id`, `css` (the sheet
as text) and `sha256` (of the sheet's UTF-8 bytes). `scripts/build_theme_index.py` writes it; do not
write it by hand.

## The sheet

This is a complete theme. The first line and the block around everything are always the same:

```css
@layer base, components, theme, overrides;
@layer theme {
  :root {
    color-scheme: dark;
    --page: #0c2030;
    --surface: #14303f;
    --text: #f2f8fb;
    --muted: #b4cad6;
    --amber: #7fc8e8;
  }
  #overview .profile-panel {
    background: linear-gradient(120deg, #1d4358, var(--surface) 60%);
  }
}
```

A sheet that Vite's minifier has written is accepted too. There the first line is
`@layer base,components;` and `@layer overrides;` follows the block.

### Tokens to set

A token is a custom property that the whole interface reads. Set every colour token of the first
table; one you leave out keeps the default theme's colour, which was chosen for the default theme's
ground (*not checked by the product*). Tokens are set in the `:root` rule and hold a plain value, not
another token (rule 16).

These hold one solid colour, written out (rule 20 says how), not `currentColor`:

| Tokens | What they colour |
| --- | --- |
| `--page`, `--surface`, `--surface-2`, `--inset` | The page, a panel, a raised part of a panel, a field or a well |
| `--text`, `--muted` | Text and quieter text, on all four grounds above |
| `--amber` | The accent, whatever its hue. Plugins use it under this name |
| `--button-ink` | Text on an accent-coloured button |
| `--line`, `--border`, `--control-border` | Lines, and the edge of a control |
| `--success`, `--bad`, `--missing`, `--ongoing` | States: good, wrong, absent, still running. Keep them apart from each other |
| `--step-icon`, `--sleep-icon`, `--heart-icon`, `--step-chart`, `--heart-chart`, `--sleep-light`, `--sleep-dark` | The three measures and their charts |
| `--today` | Today's row |
| `--disabled-ink`, `--disabled-fill`, `--disabled-line` | Controls that cannot be used now |

The others:

| Tokens | Value |
| --- | --- |
| `--edge`, `--edge-strong`, `--veil`, `--halo`, `--mist` | one colour, written out, also a see-through one: two fine edges, a veil on raised parts, the light behind the figure, the mist behind the page |
| `--shadow-1`, `--shadow-2` | The shadow of a panel and of a window: none, or up to four shadows that fall downwards by at most 24px, are blurred by at most 60px, spread by at most 1px and are at least half clear. `none` for `--shadow-2` also removes the thin edge that the page adds to some windows itself |
| `--radius-panel`, `--radius-control` | `0`, or one length up to `24px`. A larger corner cuts off what stands in it |
| `--radius-pill` | `0`, or one length up to `999px`, for the page's own small labels |
| `--bg-blend` | `normal` or `screen` |
| `--surface-sheen` | `none` |
| `--focus`, `--tag` | The colour of a focus ring and of a region's label: one solid colour, or var() of a token with a solid colour. These two may be set on any element |

The figure of the athlete takes its colours from these. Each is one colour as `#rgb` or `#rrggbb`:
no opacity, not even a full one (`#rrggbbff`), no function and no `var()`. Each of them stands alone:
one you leave out has the default theme's value, unless the last column says otherwise.

| Token | What it colours | Value | Without it |
| --- | --- | --- | --- |
| `--figure-model-light` | The lit side of the figure | Colour | The default theme's |
| `--figure-model-shadow` | What its dark side reflects | Colour | The default theme's |
| `--figure-floor` | The ring and the glow on the floor | Colour | The default theme's |
| `--figure-contact` | The shadow under the feet | Colour | The default theme's |
| `--figure-streak-a` | The stripes on the left, the warm side | Colour | The default theme's |
| `--figure-streak-b` | The other stripes on the left, and the tint of the middle | Colour | The default theme's |
| `--figure-streak-c`, `--figure-streak-d` | The stripes on the right, the cool side | Colour | The default theme's |
| `--figure-steps-ink`, `--figure-steps-core` | The light on the feet: its edges and glow, and its deep tone on fabric and skin | Colour | The default theme's |
| `--figure-sleep-ink`, `--figure-sleep-core` | The same on the head | Colour | The default theme's |
| `--figure-heart-ink`, `--figure-heart-core` | The same on the chest | Colour | The default theme's |
| `--figure-streak-core` | The stripes down the middle of the body | Colour | This theme's `--figure-model-light` |
| `--figure-screen-ink`, `--figure-screen-peak` | The figure in one colour, like an old screen: the middle and the brightest tone | Colour | The figure keeps its colours. Set both or neither: one alone does nothing |
| `--figure-floor-width` | Whether the ring on the floor stays within the panel, for a theme whose guides frame the figure tightly | `narrow` or `full` | `full` |

Set them outside `@media`; rule 16 refuses them inside. The figure reads them when the theme changes,
not when the window does, so a value would stay as it was at one window size. `--figure-y`, `--figure-h` and `--guide-h` belong to the page: a drawing may
read them ([selectors](#selectors)), and rule 16 refuses a sheet that sets them.

`--lightningcss-light` and `--lightningcss-dark` appear in minified sheets; do not write them.

### Selectors

Themes reach these places without surprises: `.topbar`, `.brand-wordmark`, `h1`, `h2`, `.panel`,
`.profile-panel`, `.metric-card`, `.metric-top strong`, `.nav-button.active`, `.history th`,
`tbody tr`, `.panel-tab`, `select`, and the figure's stage, `#body-model`. Guides around the figure
are drawn on `#body-model[data-model-loaded]::before` and `::after`; the page tells them where the
figure stands in `--figure-y` (its centre), `--figure-h` (its height) and `--guide-h`.

### What to leave alone

*Not checked by the product.*

- `.plugin-warning`, `.notice`, `.form-error` and everything that warns, asks for consent or deletes:
  give them no rule of their own beyond the tokens.
- Anything that marks a control as pressed, chosen or disabled.
- Class names you found on a single element by looking at the page. The names above are used by the
  project's own themes; others may change in any release.

The page's own sizes, times and derived colours (`--icon-md`, `--dur`, `--amber-soft` and so on) are
not tokens for themes, and rule 16 refuses them. So is a token of your own: write the value where you
need it.

### What the product does whatever the theme

- The sign-in page always shows the default theme.
- HealthOS switches the theme off and shows the default look, the figure included, in the whole
  plugin manager (where plugins and themes are installed, updated and removed), while Umay waits
  for your approval of an action, and when the login has expired. No rule for a stylesheet can stop a
  theme from giving text and ground the same colour, so these steps do not depend on the theme at all.
  The theme is back when the step is over.
- Four warnings stand on the page while the theme is in force: no login is set, the data is a sample,
  what Umay sends to OpenAI, and an error message at the top of the page. They keep fixed colours and
  letters of HealthOS's own: a light pair of text and ground when the sheet says `color-scheme: light`,
  a dark one otherwise.
- A plugin's own content receives the tokens and none of your selectors.
- The Content-Security-Policy stops the browser from asking another address for anything, also if a
  rule below had a gap.

## The rules

HealthOS reads a sheet word by word and refuses what it does not know, so new CSS features are
refused until a HealthOS version learns them. A refusal gives the rule's number, the name it is about,
the rule's words, what is allowed instead, and the line in the sheet or the field in the package. The
list builder and the command name every problem of a sheet in one run, up to 100, so you can fix them
together. An unclosed comment, string or block and a sheet over 16 KiB hide the others.
The list builder, the `healthos theme add` command,
the store and the server that serves the sheet all use the same checks.

The lists hold what the project's own themes need, plus the colour functions. If your theme needs
something else that is harmless, ask for it: the rule is then extended with a reason. The limits are
there because a large border, shadow or drawing can take clicks meant for another control, cover what
a button says, or stop a browser.

### The package and the text

#### Rule 1. The package has every documented field, each in its documented form, and no other.

See [the package](#the-package). An entry is read by people before it is listed, so nothing
unexplained may travel with it. The texts follow rule 4 and contain at least one letter or digit. One
entry of the wrong form refuses the whole list, and so do rules 2 and 3.

The package and its sheet say the same about light and dark. The sheet always sets `color-scheme`: light
in a package with `light: true`, dark in one with `light: false`, always one of them, and the same one
wherever it stands. The browser's own controls and the colours of the
[standing warnings](#what-the-product-does-whatever-the-theme) follow it. The refusal names
`color-scheme` and the field `light`.

A theme also has a name of its own, in both languages: in the gallery the card with the default
theme's name is the way back. HealthOS refuses, in either language:

- a name whose first word is Nil or Nile, whatever follows it: "Nil 2", "Nil (new)", "Nil™", "Nile Green".
  A word goes on only with a plain Latin, Greek or Cyrillic letter, so "Nil2" and "Nil" followed directly
  by a Chinese character are refused too, and "Nilüfer" is fine;
- a name with "varsayılan" or "default" in one of its words;
- a name that is nothing but one of these four words once spaces and signs are dropped: "N i l", "N-il!".

Capitals, accents and the other forms Unicode has for the same letter (full-width, bold, raised) make no
difference. Beyond that, these count as the letter they look like, and no others do:

| Read as | Also written |
| --- | --- |
| `l` | `i` `ı` `1` <code>&#124;</code> `ł`, Cyrillic `і` `ӏ`, Greek `ι` |
| `a` | Cyrillic `а`, Greek `α` |
| `d` | Cyrillic `ԁ` |
| `e` | Cyrillic `е`, Greek `ε` |
| `n` | Greek `η` `ν` |
| `r` | Cyrillic `г` |
| `s` | Cyrillic `ѕ` |
| `t` | Cyrillic `т`, Greek `τ` |
| `u` | `y`, Cyrillic `у`, Greek `υ` `γ` |
| `v` | Cyrillic `ѵ`, Greek `ν` in "varsayılan" |

This also meets harmless names. "NII Teal" and "N11 Night" are refused because `I` and `1` read as `l`.
"N-11 Night" is fine, because its first word is "N". If your name is refused by accident, put another
word first: "Teal NII", "White Nile" and "Mavi Nil" are fine. Letters that are not in the table are not
noticed: the [reviewer](#what-the-reviewer-checks) looks for the rest. The refusal names the field `name`.

Like the rules from 4 on, these two refuse only that theme.

#### Rule 2. The sheet is at most 16 KiB.

The largest of the project's own themes needs 5 KiB.

#### Rule 3. The sheet is valid UTF-8 text.

Without a byte order mark (rule 4).

#### Rule 4. Only visible characters, and only the ones the known CSS is written with.

Comments and strings may hold letters of any language. Outside them, only the ASCII characters
that the rules below need. Tabs and line feeds are fine. Carriage returns, blank or invisible
characters, variation selectors, characters that change the writing direction and more than two
accents on one letter are not, because a reviewer could not see what is there. Save the file with
Unix line ends.

#### Rule 5. No backslash, not even in a comment or a string.

An escape can spell a forbidden word so that nobody recognises it.

#### Rule 6. A comment stands before a statement, never inside one.

Before a rule, a declaration or a closing brace. Inside a selector or a value it could split a word
in two for a reader and not for the browser.

### The structure

#### Rule 7. Every comment, string and block is closed.

A string ends on the line it starts on.

#### Rule 8. Every bracket has its pair, and no rule stands inside another rule.

Nested rules are refused: write each selector out. Every declaration is `name: value`, with one
semicolon between two of them.

#### Rule 9. Brackets are nested at most eight deep.

#### Rule 10. The layer order comes first, then one theme layer that holds everything.

The first line of [the example](#the-sheet), exactly. Styles outside the layer, or in another one,
could win over HealthOS itself.

#### Rule 11. No at-rule inside the theme layer but @media, and no @media inside another.

So no `@import`, `@font-face`, `@keyframes`, `@supports` or `@container`. A theme brings no font
and moves nothing. Name fonts that a device already has and end the list with a general family.

#### Rule 12. A media query asks only about the size, the orientation or a stated preference.

The features are `width`, `min-width`, `max-width`, `height`, `min-height`, `max-height`,
`orientation`, `prefers-contrast` and `prefers-reduced-motion`. Write lengths out; use `em`, so
that a larger text size moves the limit too.

### What a rule may say

#### Rule 13. A selector uses only the listed parts and names what it styles.

- Element names, `.class`, `#id` and these attributes, alone or with a value: `aria-pressed`,
  `aria-selected`, `colspan`, `data-model-loaded`, `data-presence`, `data-region`.
- The combinators: a space and `>`. Neighbours (`~` and `+`) are left out, because a chain of them
  takes a browser very long on a long table.
- `:checked`, `:first-child`, `:hover`, `:root`, `:has()`, `:not()`, `:nth-child()`.
- `::before`, `::after`, `::selection` and `::placeholder`, at the very end.

Element names are in lower case. A browser reads `BODY` as `body`; one spelling is enough, and two would
let a theme step around the rules for certain elements. The names of classes and ids keep their
capitals.

`::selection` and `::placeholder` may stand alone or after an element.

Every part between two combinators starts with an element name, a class, an id, an attribute or
`:root`. So no `*` and no `:hover` or `:not()` by itself: a rule for everything at once costs the
browser too much. For corners everywhere set the radius tokens, for focus rings `--focus`, and for
controls that cannot be used the `--disabled-` tokens: `:focus-visible` and `:disabled` belong to the
page.

#### Rule 14. No exclamation mark outside a comment or a string, so no !important.

HealthOS keeps `!important` for what must win over every theme.

#### Rule 15. Only the listed properties are set.

- On elements: `background`, `background-color`, `background-image`, `border-color`, `border-radius`,
  `box-shadow`, `color`, `filter`, `font-family`, `font-style`, `font-weight`, `letter-spacing`,
  `text-decoration`, `text-shadow`, `text-transform`.
- On some elements (rule 17): `align-self`, `min-height`, `border`, `border-bottom`, `border-width`,
  `color-scheme`.
- On drawings (rule 17) also `position`, `inset`, `top`, `left`, `width`, `height`, `transform`,
  `z-index`, `box-sizing`, `content`, `mask-image`, `-webkit-mask-image`, `pointer-events` and
  `border-right`.

Everything that hides, moves or resizes a part of the interface is missing on purpose: `display`,
`visibility`, `opacity`, `margin`, `padding`, `font-size`, `animation`, `transition`, `cursor`.
The interface fits one screen without scrolling, and it can only keep that if themes leave sizes
alone.

#### Rule 16. Only the listed tokens are set, on :root, each with its own kind of value.

[The tables above](#tokens-to-set) are the whole list. The selector is exactly `:root`, except for
`--focus` and `--tag`.

#### Rule 17. A property is set only in the places listed for it.

What moves or resizes things is not allowed on the page's structure: one such line on `main` can put a
whole page of buttons out of reach.

| Property | Every selector ends in a part with |
| --- | --- |
| `align-self`, `min-height` | `.nav-button` |
| `border`, `border-bottom`, `border-width` | `.topbar`, `.history-heading`, `.panel`, `.profile-panel`, `.metric-card`, `.nav-button` or `.panel-tab`. The colour of any other line is `border-color` |
| `color-scheme` | It is set on `:root` alone, and always (rule 1) |

A drawing is what `::before` or `::after` adds. Each place has its own properties:

| Selector | May set |
| --- | --- |
| `body::after`, spelled exactly so | `content` (empty), `position: fixed`, `inset`, `top`, `left`, `width`, `height`, `z-index`, `pointer-events`, the backgrounds. `position` is required |
| `body::before`, spelled exactly so | The backgrounds only: it is the page's own backdrop |
| `#body-model…::before` and `::after`, with nothing before the id | `content` (empty), `position: absolute`, `inset`, `top`, `left`, `width`, `height`, `transform`, `box-sizing`, `pointer-events`, the masks, backgrounds and borders |
| `h1…::before`, `h2…::before`, `.brand-wordmark::before` and the same with `::after` | `content` |
| Any other element's, which has to be named by an element, class or id | `content: none` and `background-color` |
| `::selection`, `::placeholder` | `color`, and one colour as `background` or `background-color` |

One rule does not mix two of these places. A `select` takes `background-color` and
`background-image` but not `background`, which would undo the size and place of its arrow.

#### Rule 18. A drawing lets clicks through.

`body::after`, and a guide on `#body-model…::after` with a place or a size, say
`pointer-events: none` in the same rule. Otherwise they could take the clicks of what lies below.

#### Rule 19. A drawing over the page is a single, nearly clear layer.

The backgrounds of `body::after` and `body::before` are one colour or one gradient, in colours that
cover at most one eighth (`#rrggbb20`). On `body::before` the page's own
`var(--bg-dim, transparent)` is allowed as well.

#### Rule 20. A value has the form and stays within the limits of its property.

The units of a sheet are `%`, `px`, `em` and `deg`; `0` needs none. Numbers are plain (`1.5`, not
`15e-1`). A refusal repeats the line of this table.

| Property | Allowed |
| --- | --- |
| `background` | colours, gradients, places and sizes in px or %, center, no-repeat, none |
| `background-image` | gradients or none; on select also a picture |
| `mask-image`, `-webkit-mask-image` | gradients or none |
| `background-color` | one colour, not currentColor |
| `border-color` | one colour |
| `border`, `border-bottom`, `border-right` | a width up to 4px, one of solid, dashed, dotted, double, none, and a colour |
| `border-width` | one width up to 4px |
| `border-radius` | lengths up to 24px or var() of --radius-panel or --radius-control; on the figure's guide also shares in % |
| `box-shadow` | none, or at most two shadows: an outer one moved by at most 6px and blurred by at most 18px, an inset one by at most 40px each, a spread of at most 1px. For a larger one set --shadow-1 or --shadow-2 |
| `text-shadow` | none, or one shadow moved by at most 1px, blurred by at most 8px and at least half clear |
| `letter-spacing` | normal, em from -0.079em to 0.1em, or px from 0 to 1px |
| `font-weight` | normal, bold or a number from 300 to 999 |
| `font-style` | italic or normal |
| `font-family` | font names, at most twelve |
| `text-transform` | uppercase or none |
| `text-decoration` | underline |
| `min-height` | a length up to 44px |
| `align-self` | center |
| `color-scheme` | light or dark |
| `color` | one solid colour or inherit |
| `filter` | contrast() and brightness() from 0.8 to 1.25, sepia() up to 0.5, drop-shadow() with lengths up to 12px, each at most once |
| `z-index` | up to three digits |
| `box-sizing` | border-box |
| `pointer-events` | none |
| `position` | fixed over the page, absolute on the figure's stage |
| `content` | empty in a drawing over the page or on the stage; beside a heading at most four ASCII punctuation marks or spaces, optionally followed by / "" |
| `transform` | translate() and skew() |
| `inset`, `top`, `left`, `width`, `height` | px, %, auto, and calc() or min() with --figure-y, --figure-h and --guide-h |

A repeated pattern has a size: tiles of at least `8px` or `5%` unless `no-repeat` stands beside them,
and a `repeating-linear-gradient()` that starts at `0` and repeats after `2px` or `2%` at the earliest.

A colour is hexadecimal, `black`, `white`, `transparent`, `currentColor`, a colour function, or `var()` of
a colour token without a fallback. A colour function has exactly three channels in plain numbers, and
an opacity after a slash if you want one: `rgb(10 20 30 / 50%)`. `hsl()`, `hwb()`, `lch()` and `oklch()`
take degrees for the hue; `color()` names `srgb`, `srgb-linear`, `display-p3`, `rec2020` or `xyz` first;
`rgb()` and `hsl()` may use commas. `color-mix()` mixes two colours, `in` one named space, each with at
most one share. A browser drops a colour it cannot use only where it is used, and a ground would turn
see-through.

#### Rule 21. A sheet has at most 200 selectors, a value four layers and a function twelve parts.

All three are what commas separate. Selectors inside `:not()` and `:has()` count too. The largest of
the project's own themes has about 50. Hundreds of any of them slow a browser down or stop it.

#### Rule 22. The colour of text is solid.

`color` is a solid colour or `inherit`. See-through text is text that somebody cannot read.

#### Rule 23. A filter changes only a canvas or an svg, and only a little.

The last part of every selector is `canvas` or `svg`. Each of these at most once: `contrast()` from
0.8 to 1.25, `brightness()` the same, `sepia()` up to 0.5, `drop-shadow()` with lengths up to `12px`.

#### Rule 24. Only the listed functions are used.

- Colours: `rgb()`, `rgba()`, `hsl()`, `hsla()`, `hwb()`, `lab()`, `lch()`, `oklab()`, `oklch()`,
  `color()`, `color-mix()`.
- Gradients: `linear-gradient()`, `radial-gradient()`, `repeating-linear-gradient()`.
- `var()`, `calc()` and `min()`, where rule 20 names them.
- In `filter`: `brightness()`, `contrast()`, `drop-shadow()`, `sepia()`.
- In `transform`: `translate()`, `skew()`, `skewx()`, in upper or lower case.

#### Rule 25. A quoted text is only a font name, a symbol, an attribute value or a picture.

So in `font-family`, in `content`, in a selector and in rule 26. Never in a token.

### Pictures

#### Rule 26. The only address is a picture written out in the background-image of select.

It is for the arrow of a choice field; the selector is exactly `select`. It starts with exactly
`url("data:image/svg+xml,` and has at most 1,024 characters. No other address of any kind: a theme
must not make the browser ask anyone for anything. Write `#` as `%23`, `<` as `%3C` and `>` as `%3E`,
and use single quotes inside.

#### Rule 27. A picture is a small SVG drawing made only of plain shapes.

- Elements: `svg`, `g`, `path`, `circle`, `ellipse`, `line`, `polygon`, `polyline`, `rect`.
- Attributes: `viewBox`, `width`, `height`, `fill`, `fill-rule`, `stroke`, `stroke-width`,
  `stroke-linecap`, `stroke-linejoin`, `d`, `points`, `cx`, `cy`, `r`, `rx`, `ry`, `x`, `y`, `x1`,
  `y1`, `x2`, `y2`, with values made of letters, digits, spaces and `.,#+-`.

No text, link, embedded image, style or script.

## Try it on your own installation

You need a copy of the HealthOS repository and Python 3.12 or newer; nothing has to be installed.

1. Put your folder into an otherwise empty folder, for example `my-themes/deniz/`.
2. Build a list file from it. This already applies every rule:

   ```sh
   python3 scripts/build_theme_index.py my-themes themes.json
   ```

   Refusals look like this, all of them in one run:

   ```text
   build_theme_index: deniz: rule 15, font-size: Only the listed properties are set. Sizes belong to the page, which has to fit one screen. (line 12)
   build_theme_index: deniz: rule 16, --radius-panel: Only the listed tokens are set, on :root, each with its own kind of value. Allowed: 0, or one length up to 24px. (line 20)
   ```

3. Install it from the file. No network is used, and HealthOS keeps running:

   ```sh
   docker compose exec -T app healthos theme add - < themes.json
   ```

   In a native installation run `healthos theme add themes.json` as the service's own user. Name
   ids after the file to install only those. Either every named theme is installed or none: if the
   storage fails halfway, the command undoes what it did. Should even that fail, it names the themes
   it changed. An installed theme is not replaced by an older version unless you add `--downgrade`.
4. Choose the theme in the gallery of the Appearance dialog, which the brush button in the top bar
   opens. After a change, repeat steps 2 and 3 and reload the page.

The store's Themes tab (System › Plugins › Themes, address `/#/system/plugins/themes`) shows your
theme too, also when the registry does not list it or cannot be reached, and can remove it. The tab
itself always has the default look.

Installing replaces the copy with the same id. At most 64 themes can be installed at a time.

### The project's own themes

The six themes of the project are in the repository's `themes/` folder and install the same way, also
where GitHub cannot be reached:

```sh
python3 scripts/build_theme_index.py themes themes.json
docker compose exec -T app healthos theme add - < themes.json
```

To install only some, name them after the `-`: `alacakaranlik` (Twilight), `baski` (Print), `fosfor`
(Phosphor), `kehribar` (Amber), `kobalt` (Cobalt), `pist` (Track).

## When a theme makes the page unusable

A theme can pass every rule and still leave you unable to find a button. There are three ways back.

**In the address**: open HealthOS with `/?theme=nil`. As long as the address says so, the page leaves
the stored theme out, tells you that, and offers the gallery. Your stored choice changes only when you
apply a theme there, which also takes `theme=nil` out of the address.

**In the store**: open `/#/system/plugins/themes`, which always has the default look, and remove the
theme. This also ends the stored choice of it. It needs a configured login.

**On the server**, without the page: look up the id, then remove the theme and reload the page; HealthOS keeps running:

```sh
docker compose exec -T app healthos theme list
docker compose exec -T app healthos theme remove deniz
```

In a native installation run `healthos theme list` and `healthos theme remove deniz` as the
service's own user. If the app does not run, use `docker compose run --rm --no-deps -T app` instead
of `docker compose exec -T app`.

The page then shows the default look. The command does not touch the database, so the choice of this
theme stays stored: choose another one in the gallery, or a later installation of the same theme
brings its look back. `theme list` also names copies that are damaged or no longer allowed; those are
not served, and they can be removed or installed again. Nothing is removed when one of the ids is not
installed.

### When every theme is gone and nothing can be installed

An installation or removal that was interrupted is undone at the next access. If that is not
possible, HealthOS leaves the files as they are, serves no theme, and every installation and removal
ends with `theme_storage_unavailable`. The log then holds `THEME_STORAGE_UNAVAILABLE` with the reason.
`theme_recovery_pending` or `invalid_theme_undo` on a disk that works does not end by itself. It can
happen when the state directory was copied or restored onto another disk in the middle of a change:
the unfinished change names files by their numbers on the old disk.

Set the folder aside and install the themes again, from the store or
[from a file](#try-it-on-your-own-installation); HealthOS keeps running. The stored choice of a theme
stays:

```sh
docker compose exec -T app sh -c 'mv "$HEALTHOS_PLUGIN_STATE_DIR/themes" "$HEALTHOS_PLUGIN_STATE_DIR/themes.stuck"'
```

In a native installation rename the same folder as the service's own user. Nothing is deleted: the
packages are still in `themes.stuck` (`<id>.json`, or `.<id>.json.old.tmp` for a replaced one). Delete
that folder when everything is back.

`other_account` means that the state directory belongs to another account than the one HealthOS runs
as, for example after a restore, and `ENOENT` that the directory is not there: put that right, not the
themes. For any other reason, an error code such as `ENOSPC` or `EIO`, look at the disk first. On a full
disk themes can still be removed, not installed.

## Before you submit

None of this is checked by the product. Go through it on a desktop and on a phone, with sample data
only (`healthos demo`), never with your own records in a screenshot.

- [ ] Text is readable on every ground: 4.5:1 for `--text`, `--muted` and `--amber` on `--page`,
      `--surface`, `--surface-2` and `--inset`; 3:1 for large text, for the edge of a control and
      for the focus ring. `--button-ink` on `--amber`, the text of a disabled control, and a table
      row under the pointer count too.
- [ ] `--success`, `--bad` and `--missing` can be told apart, also without colour vision.
- [ ] The four [standing warnings](#what-the-product-does-whatever-the-theme) are fully in view, and
      nothing of the theme lies over them. Their colours are not yours to choose.
- [ ] Every page has been opened, in Turkish and in English. No label is cut off with your font, and
      no page scrolls that did not scroll before.
- [ ] Nothing drawn covers text or a control.
- [ ] The font has been tried at phone sizes, 390 and 320 pixels wide, on every page. No rule can check
      a font: a sheet names it, and each device decides what it is. A tall or wide one can push buttons
      out of reach, and a symbol font turns words into pictures. Name fonts that are made for reading,
      and end the list with a general family for devices that lack them.
- [ ] No picture shows a person, a body figure, health data, or a brand or its logo.
- [ ] Everything in the sheet is your own work or its licence allows this use, and `license` says
      under which licence you publish it.
- [ ] `version` and `changes` describe this version, and the version range names only versions you
      tried.
- [ ] The comments in the sheet say what it is, and hold nothing private.

## What the reviewer checks

A theme is listed only by a reviewed commit to the registry, approved by the maintainer. HealthOS has
no command or form for submitting one; `healthos plugin share` is for plugins. The reviewer:

1. builds the list from the submitted folder, so every rule above is applied again, and reads the
   whole sheet, or for an update the whole difference;
2. runs the project's contrast browser check on those exact bytes: with the folder in `themes/`,
   `HEALTHOS_TEST_THEME=deniz node frontend/scripts/test-browser.mjs --dev --only theme-contrast`
   ([setup](../DEVELOPMENT.md#validation)). The figure guide check, `theme-guides`, expects no
   guide from a theme it does not name, so a new theme that draws one is added to its list. The
   reviewer also looks at the guide and at the gallery card;
3. looks at the four standing warnings, and that the consent, purge and expired login screens have the
   default look;
4. looks for a theme that passes as the default one: a name with look-alike letters that rule 1
   does not list or with spaced-out letters ("N i l 2"), one that calls the theme the original or built-in one, and a copy of the default's style line
   and swatches;
5. looks at every embedded picture and reads every text for people, body figures, health data and
   brands;
6. checks the licence and that the version range is honest.

Passing the rules does not mean that a theme is good or honest: text can still have the colour of its
ground, or a font that nobody can read. That is what the reading is for. A theme that turns
out to be harmful is taken off the list; copies that are already installed stay until their owners
remove them, or until a HealthOS version with a stricter rule stops serving them.

## How HealthOS stores and serves a theme

- The store reads `themes.json` from the folder of the configured plugin index
  (`HEALTHOS_PLUGIN_REGISTRY`), through the plugins' own HTTP client, and only when asked. With `off`,
  or with plugins disabled, nothing is asked. With a local registry directory the file is read from
  there.
- To install, the page sends back a digest of the whole entry it showed. HealthOS reads the list
  again and installs nothing if anything in the entry has changed since, the sheet, version, author
  or licence for example. As for plugins, this does not protect against a compromised registry.
- An older version does not replace a newer one unless that is asked for. Installations wait for each
  other, also between the page and the command, so the last list read decides. Only a list that comes
  through standard input or another pipe is read before the command takes its turn, so that a command
  waiting for its input holds up nobody.
- Asking the registry, installing and removing through the page need a configured login, as for
  plugins. The command needs access to the server instead.
- An installed theme is a private file under `themes/` in `HEALTHOS_PLUGIN_STATE_DIR`. The rules are
  applied again whenever it is read. The database backup does not contain it
  ([after a restore](../RUNBOOK.md#installed-themes-after-a-restore)).
- The browser gets the sheet from HealthOS itself, behind the login, and may not keep a copy: a theme
  that is removed, updated or no longer allowed changes at the next request. So the whole sheet is sent
  before the first paint of every page load, uncompressed like every answer of HealthOS. Keep it small.
  The Content-Security-Policy remains a second barrier against outside addresses.
- A stored choice of a theme that is not installed is kept and costs nothing else: the page shows
  the default look, and installing the theme brings it back. Removing a theme in the store ends a stored
  choice of it; the command does not.
