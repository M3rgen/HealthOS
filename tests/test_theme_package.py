"""The theme package format, its numbered rules and the script that builds the list."""

import errno
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from support.theme_packages import BUILT, PLAIN, ROOT, entry, theme, theme_list

from app.core import theme_sheet as sheet_rules
from app.core.theme_package import (
    DEFAULT_NAMES,
    LIST_BYTES,
    LOOK_ALIKES,
    MAX_THEMES,
    NAME_FORM,
    SCHEME_FORM,
    RuleBroken,
    read_list,
    read_theme,
    require_sheet,
    write_list,
)
from app.core.theme_sheet import RULES, SHEET_BYTES, SVG
from scripts import build_theme_index as builder

STANDARD = (ROOT / "docs/plugins/THEMES.md").read_text(encoding="utf-8")


def refused(read, value) -> RuleBroken:
    with pytest.raises(RuleBroken) as caught:
        read(value)
    return caught.value


def test_a_list_reads_back_as_it_was_written():
    themes = read_list(theme_list(entry("kum"), entry("deniz")))
    raw = write_list(themes)
    assert [item.id for item in read_list(raw)] == ["deniz", "kum"]
    assert raw == write_list(reversed(themes))
    assert read_list(raw) == (themes[1], themes[0])


@pytest.mark.parametrize(
    "changes, field",
    [
        ({"id": "nil"}, "id"),  # The default look is not a package.
        ({"id": "../x"}, "id"),
        ({"id": "Deniz"}, "id"),
        ({"id": "deniz\n"}, "id"),
        ({"id": "a" * 49}, "id"),
        ({"version": "1.0"}, "version"),
        ({"version": 1}, "version"),
        ({"name": {"tr": "Deniz"}}, "name"),
        ({"name": {"tr": "Deniz", "en": "Sea", "de": "See"}}, "name"),
        ({"name": {"tr": "Deniz", "en": ""}}, "name"),
        ({"name": {"tr": "Deniz", "en": "x" * 41}}, "name"),
        ({"name": {"tr": "Deniz", "en": "a\nb"}}, "name"),
        ({"name": {"tr": "Deniz", "en": "a\u202eb"}}, "name"),
        ({"name": {"tr": "\u3164", "en": "\u3164"}}, "name"),
        ({"name": {"tr": "Deniz", "en": "Sea\ufe0f"}}, "name"),
        ({"name": {"tr": "Deniz", "en": "..."}}, "name"),
        ({"author": "Z" + "\u0301" * 79}, "author"),
        ({"style": "blue"}, "style"),
        ({"changes": {"tr": "x", "en": " x"}}, "changes"),
        ({"swatches": ["#102030"]}, "swatches"),
        ({"swatches": ["#102030", "#405060", "red"]}, "swatches"),
        ({"swatches": ["#102030", "#405060", "#ABCDEF"]}, "swatches"),
        ({"light": 0}, "light"),
        ({"healthos_min": "1"}, "healthos_min"),
        ({"healthos_min": None}, "healthos_min"),
        ({"healthos_max_exclusive": "x"}, "healthos_max_exclusive"),
        ({"healthos_max_exclusive": "0.3.0"}, "healthos_max_exclusive"),
        ({"author": ""}, "author"),
        ({"license": "All rights reserved"}, "license"),
        ({"sha256": "0" * 64}, "sha256"),
        ({"sha256": entry()["sha256"].upper()}, "sha256"),
        ({"css": 3}, "css"),
        ({"preview": "https://a.example/x.png"}, "unknown field"),
    ],
)
def test_a_package_is_read_strictly(changes, field):
    error = refused(read_theme, entry() | changes)
    assert (error.rule, error.number, error.field) == ("package", 1, field)
    assert field in error.sentence


@pytest.mark.parametrize("key", entry())
def test_every_field_is_required(key):
    value = entry()
    del value[key]
    assert refused(read_theme, value).field == key


def test_a_sheet_over_the_limit_or_that_is_not_text_is_refused_by_its_own_rule():
    assert refused(read_theme, entry(css="/*" + "x" * 17_000 + "*/")).rule == "size"
    assert refused(read_theme, entry() | {"css": "\ud800"}).rule == "encoding"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xff",
        b"[]",
        b"null",
        b"[" * 100_000,
        b"\xef\xbb\xbf" + theme_list(),
        b'{"schema_version": 2, "themes": []}',
        b'{"schema_version": true, "themes": []}',
        b'{"schema_version": 1.0, "themes": []}',
        b'{"schema_version": NaN, "themes": []}',
        b'{"schema_version": 1, "schema_version": 1, "themes": []}',
        b'{"schema_version": 1, "themes": [], "extra": 1}',
        b'{"schema_version": 1, "themes": {}}',
        b'{"schema_version": 1, "themes": [3]}',
        theme_list(entry(), entry()),
        theme_list(*[entry(f"t{number}") for number in range(65)]),
        theme_list() + b" " * LIST_BYTES,
    ],
)
def test_a_damaged_list_is_refused_whole(raw):
    assert refused(read_list, raw).rule == "package"


def test_the_version_range_is_half_open_and_an_unknown_host_fits_nothing():
    item = theme(healthos_min="0.3.1", healthos_max_exclusive="0.4.0")
    assert [item.supports(host) for host in ("0.3.0", "0.3.1", "0.3.1.1", "0.3.9", "0.4.0")] == [
        False,
        True,
        True,
        True,
        False,
    ]
    assert item.supports("0+unknown") is False


def test_a_refused_sheet_names_its_number_its_words_and_the_line():
    error = refused(require_sheet, theme(css=PLAIN.replace("--page: #102030", "display: none")))
    assert (error.rule, error.number, error.line) == ("property", 15, 4)
    assert error.sentence == ("rule 15, display: Only the listed properties are set. (line 4)")


# The published standard.


def test_the_standard_explains_every_rule_under_its_number_and_exact_words():
    headings = re.findall(r"^#### Rule (\d+)\. (.+)$", STANDARD, re.MULTILINE)
    assert headings == [(str(number), text) for number, text in enumerate(RULES.values(), 1)]


def test_every_rule_is_raised_somewhere():
    source = "".join(
        (ROOT / f"app/core/{name}.py").read_text(encoding="utf-8")
        for name in ("theme_sheet", "theme_package")
    )
    body = source.replace(source[source.index("RULES = {") : source.index("RULE_NUMBERS")], "")
    assert [name for name in RULES if f'"{name}"' not in body] == []


@pytest.mark.parametrize(
    "words",
    [
        sheet_rules.PROPERTIES,
        sheet_rules.FUNCTIONS,
        {name[:-1] for name in sheet_rules.PSEUDO_FUNCTIONS},
        sheet_rules.PSEUDO | sheet_rules.PSEUDO_ELEMENTS,
        sheet_rules.ATTRIBUTES,
        sheet_rules.MEDIA_FEATURES,
        sheet_rules.UNITS - {""},
        sheet_rules.SOLID_TOKENS | sheet_rules.TINT_TOKENS | sheet_rules.SHADOW_TOKENS,
        set(sheet_rules.RADIUS_TOKENS) | sheet_rules.LOCAL_TOKENS | set(sheet_rules.WORD_TOKENS),
        sheet_rules.FIGURE_COLOURS | sheet_rules.WORD_TOKENS["--figure-floor-width"],
        {name.removeprefix(SVG) for name in sheet_rules.SVG_ELEMENTS},
        sheet_rules.SVG_ATTRIBUTES,
    ],
)
def test_the_standard_lists_every_allowed_word(words):
    listed = set(re.findall(r"`:{0,2}([^`\s]+?)(?:\(\))?`", STANDARD))
    assert sorted(set(words) - listed) == []


def test_the_standard_says_what_the_refusals_say():
    words = " ".join(STANDARD.replace("`", "").split())
    forms = [*sheet_rules.FORMS.values(), *sheet_rules.TOKEN_FORMS.values(), SCHEME_FORM, NAME_FORM]
    assert [form for form in forms if form not in words] == []


def test_the_standard_lists_every_look_alike_and_no_other():
    table = STANDARD.split("| Read as | Also written |")[1].split("\n\n")[0].replace("&#124;", "|")
    rows = [re.findall(r"(?:`|<code>)(.)(?:`|</code>)", line) for line in table.split("\n")[2:]]
    listed = {(sign, letter) for letter, *signs in rows for sign in signs}
    folded = {(chr(sign), letter) for sign, letter in LOOK_ALIKES.items()}
    # The one sign with two readings: the second is written into DEFAULT_WORDS.
    assert listed == folded | {("\u03bd", "v")}


def test_the_example_in_the_standard_passes():
    package, sheet = (
        re.search(rf"```{language}\n(.+?)```", STANDARD, re.DOTALL)[1]
        for language in ("json", "css")
    )
    item = entry("deniz", sheet) | json.loads(package)
    require_sheet(read_theme(item))


SCHEMES = [  # The package's ``light``, what the sheet says, and whether rule 1 is kept.
    (True, "color-scheme: light;", True),
    (False, "color-scheme:dark;", True),
    (False, "", False),
    (True, "", False),
    (True, "color-scheme: dark;", False),
    (False, "color-scheme : light;", False),
    (True, "/* color-scheme: light; */", False),
    (True, "color-scheme: light; color-scheme: dark;", False),
]
DISAGREES = (
    "rule 1, color-scheme: The package has every documented field, each in its documented form, "
    f"and no other. Allowed: {SCHEME_FORM}. (light)"
)


@pytest.mark.parametrize("light, scheme, agrees", SCHEMES)
def test_a_package_is_as_light_as_its_sheet_says(light, scheme, agrees):
    item = theme(css=PLAIN.replace("color-scheme: dark;", scheme), light=light)
    if agrees:
        require_sheet(item)
        return
    error = refused(require_sheet, item)
    assert (error.number, error.field, error.about) == (1, "light", "color-scheme")
    assert error.sentence == DISAGREES


@pytest.mark.parametrize(
    "name",
    [
        *("Nil", "Nile", "NİL", "nıl", "N i l", "Nìl", "Nil.", "NiI", "Nl1", "Nіl", "Νile", "Nilе"),
        *("Nil 1", "Nil2", "Nil²", "NİL (yeni)", "Nil – yeni", "Nil_x", "Nile Delta", "Ｎｉｌ 2"),
        *("(Nil) 2", "Nìl 2", "Varsayılan", "VARSAYILAN tema", "Default", "Deniz (default)"),
        # Twins from other alphabets: Cyrillic, then Greek.
        *("Defаult", "Vаrsayılan", "Vаrѕауılаn", "ԁеfаuӏт", "Vaгsayılan", "ѵarsayılan"),
        *("defαυlτ", "ΝΙL", "ηile", "\u03bdarsayılan", "Varsaγılan", "Varsaυılan"),
        # What ends the word, and spaces and signs inside a name that is nothing else.
        *("Nil™", "Nil℠", "Nilᵀᴹ", "Nil尼", "Nil|Deniz", "Nıł", "Nił 2", "N-11", "D e f a u l t"),
        "NII Teal",  # A harmless one; the standard prepares its author.
    ],
)
@pytest.mark.parametrize("language", ["tr", "en"])
def test_no_theme_takes_the_default_themes_name(name, language):
    item = theme(name={"tr": "Deniz", "en": "Sea"} | {language: name})
    error = refused(require_sheet, item)
    assert (error.number, error.field, error.allowed) == (1, "name", f"Allowed: {NAME_FORM}")


def test_names_that_only_share_letters_with_it_are_fine():
    shared = (
        "Nilüfer",
        "Nilu\u0308fer",
        "Vanil",
        "Mavi Nil",
        "White Nile 2",
        "Lin",
        "Nihil",
        "Nila 2",
    )
    apart = ("N-11 Night", "Ni l'Art", "Jade Fault Line", "Teal NII", "Vile", "Nilя", "Nilα")
    for name in (*shared, *apart):
        require_sheet(theme(name={"tr": name, "en": name}))
    words = (ROOT / "frontend/src/i18n/themes.js").read_text(encoding="utf-8")
    assert re.search(r"name: \{ tr: '(\w+)', en: '(\w+)' \}", words).groups() == DEFAULT_NAMES


def test_a_wrong_scheme_is_named_beside_the_sheets_other_problems():
    css = PLAIN.replace("color-scheme: dark;", "opacity: 0;")
    assert [each.number for each in refused(require_sheet, theme(css=css)).all] == [15, 1]


# scripts/build_theme_index.py


def run(*arguments):
    return subprocess.run(
        [sys.executable, "scripts/build_theme_index.py", *map(str, arguments)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.fixture
def source(tmp_path):
    """The project's own six themes, each with its finished sheet beside its metadata."""
    for name, sheet in BUILT.items():
        folder = tmp_path / "themes" / name
        folder.mkdir(parents=True)
        (folder / "theme.json").write_bytes((ROOT / f"themes/{name}/theme.json").read_bytes())
        (folder / "theme.css").write_bytes(sheet.read_bytes())
    return tmp_path / "themes"


def test_the_builder_lists_every_theme_pist_included(source, tmp_path):
    output = tmp_path / "themes.json"
    result = run(source, output)
    assert result.returncode == 0, result.stderr
    themes = read_list(output.read_bytes())
    assert [item.id for item in themes] == list(BUILT)
    assert "pist" in BUILT
    for item in themes:
        require_sheet(item)
        assert item.css == BUILT[item.id].read_text(encoding="utf-8")
    first = output.read_bytes()
    assert run(source, output).returncode == 0
    assert output.read_bytes() == first


def test_the_builder_finds_the_sheets_of_a_frontend_build(source, tmp_path):
    sheets = tmp_path / "assets"
    sheets.mkdir()
    for name in BUILT:
        (source / name / "theme.css").rename(sheets / f"theme-{name}-a1B2_c-4.css")
    (sheets / "theme-pist-other-a1B2c3d4.css").write_text("not pist")
    assert run(source, tmp_path / "out.json", "--sheets", sheets).returncode == 0
    (sheets / "theme-pist-aaaaaaaa.css").write_text("a second one")
    result = run(source, tmp_path / "out.json", "--sheets", sheets)
    assert result.returncode == 1
    assert "pist: expected one built sheet, found 2" in result.stderr


@pytest.mark.parametrize(
    "file, change, message",
    [
        (
            "theme.css",
            lambda text: text + "body{color:red}",
            "kobalt: rule 10, body: The layer order",
        ),
        ("theme.css", lambda text: text.replace("scheme:dark", "scheme:light"), DISAGREES),
        ("theme.css", lambda text: text.replace("color-scheme:dark;", ""), DISAGREES),
        ("theme.json", lambda text: text.replace('"Kobalt"', '"Nil"'), f"{NAME_FORM}. (name)"),
        ("theme.json", lambda text: text.replace('"MIT"', '"MIT", "url": "x"'), "exactly"),
        ("theme.json", lambda text: text.replace("1.0.0", "1"), "kobalt: rule 1: The package"),
        ("theme.json", lambda text: "{", "kobalt: rule 1: The package"),
    ],
)
def test_the_builder_refuses_and_writes_nothing(source, tmp_path, file, change, message):
    path = source / "kobalt" / file
    path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")
    result = run(source, tmp_path / "out.json")
    assert result.returncode == 1
    assert message in result.stderr and "Traceback" not in result.stderr
    assert not (tmp_path / "out.json").exists()


def test_the_builder_names_every_problem_of_every_theme_at_once(source, tmp_path):
    for name in ("fosfor", "kobalt"):
        path = source / name / "theme.css"
        css = path.read_text(encoding="utf-8")
        path.write_text(css.replace("dialog,", "dialog::part,", 1).replace("--page:", "--pag:"))
    path = source / "kobalt" / "theme.json"
    path.write_text(path.read_text(encoding="utf-8").replace("1.0.0", "1"), encoding="utf-8")
    result = run(source, tmp_path / "out.json")
    lines = [line.removeprefix("build_theme_index: ") for line in result.stderr.splitlines()]
    assert [line.partition(": ")[0] + line.partition(":")[2][:9] for line in lines] == [
        "fosfor rule 16,",
        "fosfor rule 13,",
        "kobalt rule 16,",
        "kobalt rule 13,",
        "kobalt rule 1: ",
    ]


def test_the_builder_needs_every_file_and_at_least_one_theme(source, tmp_path):
    (source / "fosfor" / "theme.css").unlink()
    result = run(source, tmp_path / "out.json")
    assert (result.returncode, result.stderr) == (
        1,
        "build_theme_index: fosfor: cannot read theme.css\n",
    )
    (tmp_path / "empty").mkdir()
    assert run(tmp_path / "empty", tmp_path / "out.json").returncode == 1


def write_source_theme(source, name):
    folder = source / name
    folder.mkdir(parents=True)
    metadata = {key: value for key, value in entry().items() if key not in builder.COMPUTED}
    (folder / "theme.json").write_text(json.dumps(metadata), encoding="utf-8")
    (folder / "theme.css").write_text(PLAIN, encoding="utf-8")
    return folder


@pytest.mark.parametrize("failure", ["write", "replace"])
def test_failed_publication_preserves_the_previous_index(tmp_path, monkeypatch, capsys, failure):
    source = tmp_path / "source"
    write_source_theme(source, "deniz")
    registry = tmp_path / "registry"
    registry.mkdir()
    output = registry / "themes.json"
    previous = theme_list(entry("kum"))
    output.write_bytes(previous)
    output.chmod(0o640)
    monkeypatch.setattr(sys, "argv", ["build_theme_index", str(source), str(output)])
    open_path = Path.open

    def open_with_partial_write(path, mode="r", *args, **kwargs):
        stream = open_path(path, mode, *args, **kwargs)
        if path.name == output.name and mode == "wb":
            write = stream.write

            def partial(raw):
                write(raw[:16])
                stream.flush()
                raise OSError(errno.ENOSPC, "disk full")

            monkeypatch.setattr(stream, "write", partial)
        return stream

    def failed_replace(path, target):
        assert target == output
        assert [item.id for item in read_list(path.read_bytes())] == ["deniz"]
        raise OSError(errno.EIO, "rename failed")

    with monkeypatch.context() as fault:
        if failure == "write":
            fault.setattr(Path, "open", open_with_partial_write)
        else:
            fault.setattr(Path, "replace", failed_replace)
        assert builder.main() == 1
    out, err = capsys.readouterr()
    assert not out
    assert (
        err
        == "build_theme_index: " + {"write": "disk full\n", "replace": "rename failed\n"}[failure]
    )
    assert output.read_bytes() == previous
    assert list(registry.iterdir()) == [output]

    assert builder.main() == 0
    assert [item.id for item in read_list(output.read_bytes())] == ["deniz"]
    assert stat.S_IMODE(output.stat().st_mode) == 0o640
    assert list(registry.iterdir()) == [output]


@pytest.mark.parametrize(
    "filename, limit, message",
    [
        ("theme.json", builder.METADATA_BYTES, "(file size)"),
        ("theme.css", SHEET_BYTES, "rule 2: The sheet is at most 16 KiB."),
    ],
)
@pytest.mark.parametrize("grew_after_stat", [False, True])
def test_the_builder_bounds_reads_before_decoding(
    tmp_path, monkeypatch, filename, limit, message, grew_after_stat
):
    source = tmp_path / "source"
    path = write_source_theme(source, "deniz") / filename
    path.write_bytes(b"\xff" * (4 * limit))
    inode = path.stat().st_ino
    fstat, fdopen = os.fstat, os.fdopen
    reads = []

    def observed_stat(fd):
        info = fstat(fd)
        if grew_after_stat and info.st_ino == inode:
            return SimpleNamespace(st_mode=info.st_mode, st_size=limit)
        return info

    def observed_open(fd, mode):
        stream = fdopen(fd, mode)
        if fstat(fd).st_ino == inode:
            read = stream.read1

            def observed_read(size):
                assert 0 < size <= limit + 1
                chunk = read(size)
                reads.append(len(chunk))
                return chunk

            monkeypatch.setattr(stream, "read1", observed_read)
        return stream

    monkeypatch.setattr(os, "fstat", observed_stat)
    monkeypatch.setattr(os, "fdopen", observed_open)
    with pytest.raises(builder.BuildError) as error:
        builder.build(source)
    (line,) = error.value.lines
    assert line.startswith("deniz: rule ") and line.endswith(message)
    assert sum(reads) == (limit + 1 if grew_after_stat else 0)


@pytest.mark.parametrize("kind", ["directory", "link", "fifo"])
def test_the_builder_requires_regular_input_files(tmp_path, kind):
    source = tmp_path / "source"
    path = write_source_theme(source, "deniz") / "theme.css"
    other = tmp_path / "other.css"
    path.rename(other)
    if kind == "link":
        path.symlink_to(other)
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
    result = run(source, tmp_path / "themes.json")
    assert (result.returncode, result.stderr) == (
        1,
        "build_theme_index: deniz: theme.css must be a regular file\n",
    )


def test_the_builder_enforces_the_server_theme_count(tmp_path):
    source = tmp_path / "source"
    output = tmp_path / "themes.json"
    for index in range(MAX_THEMES):
        write_source_theme(source, f"tema-{index:02}")
    result = run(source, output)
    assert result.returncode == 0, result.stderr
    original = output.read_bytes()
    assert len(read_list(original)) == MAX_THEMES

    write_source_theme(source, "son-tema")
    result = run(source, output)
    assert result.returncode == 1
    assert result.stderr == (
        f"build_theme_index: too many themes: found {MAX_THEMES + 1}, the limit is {MAX_THEMES}\n"
    )
    assert result.stdout == ""
    assert output.read_bytes() == original


def test_the_builder_accepts_valid_files_at_both_byte_limits(tmp_path):
    source = tmp_path / "source"
    folder = write_source_theme(source, "deniz")
    for filename, limit in [("theme.json", builder.METADATA_BYTES), ("theme.css", SHEET_BYTES)]:
        path = folder / filename
        path.write_bytes(path.read_bytes().ljust(limit))
    output = tmp_path / "themes.json"
    result = run(source, output)
    assert result.returncode == 0, result.stderr
    (listed,) = read_list(output.read_bytes())
    assert listed.css.encode("utf-8") == (folder / "theme.css").read_bytes()


@pytest.mark.parametrize(
    "rule, body, number, property_name",
    [
        (
            "value",
            ".form-error { background-color: color-mix(in srgb, currentColor, currentColor); }",
            20,
            "background-color",
        ),
        (
            "cover",
            "body::before { background-color: #00000020;"
            " background-image: linear-gradient(#00000020, #00000020); }",
            19,
            "background-image",
        ),
    ],
)
def test_the_builder_enforces_the_package_check_before_publishing(
    tmp_path, rule, body, number, property_name
):
    source = tmp_path / "source"
    folder = write_source_theme(source, "deniz")
    css = PLAIN.rsplit("}", 1)[0] + body + "\n}\n"
    (folder / "theme.css").write_text(css, encoding="utf-8")
    error = refused(require_sheet, theme(css=css))
    assert (error.rule, error.number, error.about, error.line) == (rule, number, property_name, 6)
    output = tmp_path / "themes.json"
    result = run(source, output)
    assert result.returncode == 1
    assert result.stderr == f"build_theme_index: deniz: {error.sentence}\n"
    assert not output.exists()
