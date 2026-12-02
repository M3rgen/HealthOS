"""Plugin identifiers, declared files, frontend assets and migration inventories."""

import hashlib
import json
import os
from pathlib import Path

import pytest

from app.core import plugin_paths as paths
from app.core.plugin_validation import PluginValidationError


def code_of(call, *args, **kwargs) -> str:
    with pytest.raises(PluginValidationError) as caught:
        call(*args, **kwargs)
    return str(caught.value)


# ---- names ----------------------------------------------------------------------------------


def test_sql_prefix_maps_separators_injectively():
    assert paths.sql_prefix("acme.sample-one") == "plg_acme__sample_one_"
    assert code_of(paths.sql_prefix, "Acme.sample") == "invalid_plugin_id"
    assert code_of(paths.sql_prefix, "acme--x.sample") == "invalid_plugin_id"
    assert code_of(paths.sql_prefix, "acme") == "invalid_plugin_id"


def test_sql_name_enforces_suffix_form_and_the_63_byte_limit():
    assert paths.sql_name("acme.sample", "rows") == "plg_acme__sample_rows"
    assert code_of(paths.sql_name, "acme.sample", "Rows") == "invalid_sql_suffix"
    assert code_of(paths.sql_name, "acme.sample", "") == "invalid_sql_suffix"
    prefix = paths.sql_prefix("acme.sample")
    fits = "a" * (63 - len(prefix))
    assert len(paths.sql_name("acme.sample", fits)) == 63
    assert code_of(paths.sql_name, "acme.sample", fits + "a") == "sql_name_limit"


def test_tool_name_validation():
    assert paths.tool_name("acme.sample", "daily-sum") == "plg_acme__sample_daily_sum"
    for bad in ("", "Up", "a--b", "1abc", "a" * 49, "a_b"):
        assert code_of(paths.tool_name, "acme.sample", bad) == "invalid_local_id"
    plugin = "a" * 15 + "." + "b" * 15
    long_local = "c" * 47
    assert code_of(paths.tool_name, plugin, long_local) == "tool_name_limit"


def test_unique_names_detects_each_collision_kind():
    paths.unique_names(["acme.one", "acme.two"], {"acme.one": ["a", "b"]})
    assert code_of(paths.unique_names, ["acme.one", "acme.one"]) == "plugin_identity_collision"
    # "a-b.cc" and "a-b.cc" differ only by separator choice would collide on the SQL prefix.
    assert code_of(paths.unique_names, ["a-b.cc", "a-b.cc"]) == "plugin_identity_collision"
    assert (
        code_of(paths.unique_names, ["acme.one"], {"acme.one": ["x-y", "x-y"]})
        == "tool_identity_collision"
    )
    assert (
        code_of(paths.unique_names, ["acme.one"], {"acme.one": ["x-y", "x_y"]})
        == "invalid_local_id"
    )


@pytest.mark.parametrize(
    ("host", "code"),
    [
        ("api.example.com", None),
        ("xn--bcher-kva.example", None),
        ("a" * 64 + ".example", "invalid_hostname"),
        ("Example.com", "invalid_hostname"),
        ("localhost", "invalid_hostname"),
        ("-a.example.com", "invalid_hostname"),
        ("a-.example.com", "invalid_hostname"),
        ("a..example.com", "invalid_hostname"),
        ("exa mple.com", "invalid_hostname"),
        ("a." * 130 + "com", "invalid_hostname"),
        ("127.0.0.1", "numeric_hostname"),
        ("10.1", "numeric_hostname"),
        ("0x7f.1", "numeric_hostname"),
        ("example.123", "numeric_hostname"),
        ("0x10.0x20", "numeric_hostname"),
    ],
)
def test_validate_hostname(host, code):
    if code is None:
        assert paths.validate_hostname(host) == host
    else:
        assert code_of(paths.validate_hostname, host) == code


def test_repository_coordinates():
    assert paths.repository_coordinates("https://github.com/acme/tool.v2") == ("acme", "tool.v2")
    for bad in (
        "http://github.com/acme/tool",
        "https://gitlab.com/acme/tool",
        "https://github.com/acme/tool/",
        "https://github.com/-acme/tool",
        "https://github.com/acme/tool.git",
        "https://github.com/acme/tool.GIT",
        "https://github.com/acme/..",
        "https://github.com/acme/.",
        "https://github.com/acme",
    ):
        assert code_of(paths.repository_coordinates, bad) == "invalid_repository"
    assert code_of(paths.repository_coordinates, "x" * 513) == "repository_limit"


@pytest.mark.parametrize(
    "value",
    ["", "a//b", "./a", "a/../b", "a/.", "/abs", "a\\b", "a\x00b", "é" * 121, "a/"],
)
def test_relative_path_rejections(value):
    assert code_of(paths.relative_path, value) == "invalid_relative_path"


def test_relative_path_accepts_nested_and_exact_limit():
    assert str(paths.relative_path("a/b/c.py")) == "a/b/c.py"
    assert len(str(paths.relative_path("x" * 240))) == 240


# ---- directory walking ----------------------------------------------------------------------


def test_open_directory_creates_missing_parts_only_when_asked(tmp_path):
    parent = os.open(tmp_path, paths.DIRECTORY_FLAGS)
    try:
        with pytest.raises(FileNotFoundError):
            paths.open_directory("new", parent, False)
        child = paths.open_directory("new", parent, True)
        os.close(child)
        assert (tmp_path / "new").is_dir()
        assert oct((tmp_path / "new").stat().st_mode & 0o777) == "0o700"
        os.close(paths.open_directory("new", parent, True))
    finally:
        os.close(parent)


def test_open_directory_tolerates_losing_the_creation_race(tmp_path, monkeypatch):
    parent = os.open(tmp_path, paths.DIRECTORY_FLAGS)
    real_mkdir = os.mkdir

    def racing(name, mode=0o777, *, dir_fd=None):
        real_mkdir(name, mode, dir_fd=dir_fd)
        real_mkdir(name, mode, dir_fd=dir_fd)

    monkeypatch.setattr(paths.os, "mkdir", racing)
    try:
        os.close(paths.open_directory("raced", parent, True))
    finally:
        os.close(parent)


def test_pinned_directory_walks_creates_and_refuses_links(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")
    with paths.pinned_directory(tmp_path / "real") as descriptor:
        assert os.fstat(descriptor).st_ino == (tmp_path / "real").stat().st_ino
    with paths.pinned_directory(tmp_path / "made" / "deep", create=True):
        pass
    assert (tmp_path / "made" / "deep").is_dir()
    with pytest.raises(FileNotFoundError):
        with paths.pinned_directory(tmp_path / "absent" / "x"):
            pass
    with pytest.raises(OSError):
        with paths.pinned_directory(tmp_path / "link"):
            pass


def test_pinned_directory_accepts_an_open_descriptor_and_relative_paths(tmp_path, monkeypatch):
    descriptor = os.open(tmp_path, paths.DIRECTORY_FLAGS)
    try:
        with paths.pinned_directory(descriptor) as duplicate:
            assert duplicate != descriptor
            assert os.fstat(duplicate).st_ino == os.fstat(descriptor).st_ino
        os.fstat(descriptor)  # the caller's descriptor stays open
        (tmp_path / "inner").mkdir()
        with paths.pinned_directory(Path("inner"), dir_fd=descriptor) as inner:
            assert os.fstat(inner).st_ino == (tmp_path / "inner").stat().st_ino
    finally:
        os.close(descriptor)


def test_system_directory_parts_leaves_other_layouts_alone(monkeypatch):
    assert paths.system_directory_parts("", ("a", "b")) == ("a", "b")
    monkeypatch.setattr(paths.sys, "platform", "linux")
    assert paths.system_directory_parts("/", ("tmp", "x")) == ("tmp", "x")
    monkeypatch.setattr(paths.sys, "platform", "darwin")
    assert paths.system_directory_parts("/", ("etc", "x")) == ("etc", "x")
    monkeypatch.setattr(paths.os, "readlink", lambda _p: "private/tmp")
    assert paths.system_directory_parts("/", ("tmp", "x")) == ("private", "tmp", "x")
    monkeypatch.setattr(paths.os, "readlink", lambda _p: "/elsewhere")
    assert paths.system_directory_parts("/", ("tmp", "x")) == ("tmp", "x")

    def unreadable(_path):
        raise OSError

    monkeypatch.setattr(paths.os, "readlink", unreadable)
    assert paths.system_directory_parts("/", ("var", "x")) == ("var", "x")


# ---- reading files --------------------------------------------------------------------------


def test_read_regular_file_enforces_type_and_size(tmp_path):
    (tmp_path / "ok.bin").write_bytes(b"12345")
    assert paths.read_regular_file(tmp_path / "ok.bin", 5) == b"12345"
    assert code_of(paths.read_regular_file, tmp_path / "ok.bin", 4) == "input_size_limit"
    (tmp_path / "dir").mkdir()
    assert code_of(paths.read_regular_file, tmp_path / "dir", 10) == "non_regular_input"
    with pytest.raises(FileNotFoundError):
        paths.read_regular_file(tmp_path / "missing", 10)


def test_read_regular_file_notices_growth_after_the_size_check(tmp_path, monkeypatch):
    target = tmp_path / "grow.bin"
    target.write_bytes(b"abc")
    real_fstat = os.fstat

    class Metadata:
        st_mode = real_fstat(os.open(target, os.O_RDONLY)).st_mode
        st_size = 1

    monkeypatch.setattr(paths.os, "fstat", lambda _fd: Metadata)
    assert code_of(paths.read_regular_file, target, 1) == "input_size_limit"


def test_read_regular_file_refuses_symlinked_inputs(tmp_path):
    (tmp_path / "real.bin").write_bytes(b"x")
    (tmp_path / "alias.bin").symlink_to(tmp_path / "real.bin")
    with pytest.raises(OSError):
        paths.read_regular_file(tmp_path / "alias.bin", 10)


def test_pinned_project_maps_os_errors_to_fixed_codes(tmp_path):
    (tmp_path / "file").write_text("x")
    (tmp_path / "real").mkdir()
    (tmp_path / "link").symlink_to(tmp_path / "real")

    def enter(root):
        with paths.pinned_project(root):
            pass

    assert code_of(enter, tmp_path / "file") == "symlink_or_non_directory"
    assert code_of(enter, tmp_path / "link") == "symlink_or_non_directory"
    assert code_of(enter, tmp_path / "missing") == "missing_or_unreadable_file"
    enter(tmp_path / "real")


def test_read_project_file_reads_inside_the_project_only(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("print(1)")
    assert paths.read_project_file(tmp_path, "src/a.py", 100) == b"print(1)"
    assert code_of(paths.read_project_file, tmp_path, "../a.py", 100) == "invalid_relative_path"
    assert code_of(paths.read_project_file, tmp_path, "src/none.py", 100) == (
        "missing_or_unreadable_file"
    )
    (tmp_path / "linked").symlink_to(tmp_path / "src")
    assert code_of(paths.read_project_file, tmp_path, "linked/a.py", 100) == (
        "symlink_or_non_directory"
    )


# ---- frontend -------------------------------------------------------------------------------


def frontend(**overrides) -> dict:
    base = {
        "module": "frontend/app.js",
        "styles": ["frontend/app.css"],
        "assets": ["frontend/logo.png", "frontend/font.woff2"],
        "strings": {"en": "frontend/en.json", "tr": "frontend/tr.json"},
    }
    return {**base, **overrides}


def test_frontend_assets_returns_the_union_of_declared_paths():
    assert paths.frontend_assets(frontend()) == frozenset(
        {"frontend/app.js", "frontend/app.css", "frontend/logo.png", "frontend/font.woff2"}
    )
    assert paths.frontend_assets({"module": "frontend/m.js"}) == {"frontend/m.js"}


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"assets": ["frontend/A.PNG", "frontend/a.png"]}, "asset_collision_or_limit"),
        ({"assets": [f"frontend/{n}.png" for n in range(513)]}, "asset_collision_or_limit"),
        ({"assets": ["static/logo.png"]}, "invalid_asset_type"),
        ({"assets": ["frontend/logo.gif"]}, "invalid_asset_type"),
        ({"assets": ["frontend/../x.png"]}, "invalid_relative_path"),
        ({"module": "frontend/app.css", "styles": []}, "invalid_asset_type"),
        ({"styles": ["frontend/app.png"]}, "invalid_asset_type"),
    ],
)
def test_frontend_assets_rejections(changes, code):
    assert code_of(paths.frontend_assets, frontend(**changes)) == code


def test_frontend_descriptor_requires_json_locale_files():
    paths.validate_frontend_descriptor(frontend())
    bad = frontend(strings={"en": "frontend/en.txt", "tr": "frontend/tr.json"})
    assert code_of(paths.validate_frontend_descriptor, bad) == "invalid_locale_file"
    bad = frontend(strings={"en": "../en.json"})
    assert code_of(paths.validate_frontend_descriptor, bad) == "invalid_relative_path"


def write_frontend(root: Path, *, en=None, tr=None, skip=()):
    (root / "frontend").mkdir(exist_ok=True)
    files = {
        "app.js": b"export {}",
        "app.css": b"a{}",
        "logo.png": b"png",
        "font.woff2": b"font",
        "en.json": json.dumps(en if en is not None else {"hello": "Hello"}).encode(),
        "tr.json": json.dumps(tr if tr is not None else {"hello": "Merhaba"}).encode(),
    }
    for name, content in files.items():
        if name not in skip:
            (root / "frontend" / name).write_bytes(content)


def test_check_frontend_reads_every_asset_and_both_dictionaries(tmp_path):
    write_frontend(tmp_path)
    paths.check_frontend(tmp_path, frontend())
    assert paths.frontend_strings(tmp_path, frontend()) == {
        "en": {"hello": "Hello"},
        "tr": {"hello": "Merhaba"},
    }


def test_check_frontend_fails_for_missing_assets_and_expired_deadlines(tmp_path):
    write_frontend(tmp_path, skip={"logo.png"})
    assert code_of(paths.check_frontend, tmp_path, frontend()) == "missing_or_unreadable_file"
    write_frontend(tmp_path)
    assert code_of(paths.check_frontend, tmp_path, frontend(), deadline=0.0) == "document_deadline"


@pytest.mark.parametrize(
    ("en", "tr", "code"),
    [
        (["list"], {"a": "b"}, "invalid_locale_dictionary"),
        ({"a": 1}, {"a": "b"}, "invalid_locale_dictionary"),
        ({"a": "x", "constructor": "y"}, {"a": "x", "constructor": "y"}, "reserved_locale_key"),
        ({"__proto__": "y"}, {"__proto__": "y"}, "reserved_locale_key"),
        ({"a": "x"}, {"b": "x"}, "locale_key_mismatch"),
    ],
)
def test_frontend_strings_rejections(tmp_path, en, tr, code):
    write_frontend(tmp_path, en=en, tr=tr)
    assert code_of(paths.frontend_strings, tmp_path, frontend()) == code


def test_frontend_strings_verify_the_inventory_digest(tmp_path):
    write_frontend(tmp_path)
    inventory = {
        path: hashlib.sha256((tmp_path / path).read_bytes()).hexdigest()
        for path in ("frontend/en.json", "frontend/tr.json")
    }
    assert paths.frontend_strings(tmp_path, frontend(), inventory=inventory)["en"]
    inventory["frontend/tr.json"] = "0" * 64
    assert code_of(paths.frontend_strings, tmp_path, frontend(), inventory=inventory) == (
        "locale_file_changed"
    )


def test_check_deadline():
    paths.check_deadline(None)
    paths.check_deadline(paths.time.monotonic() + 100)
    assert code_of(paths.check_deadline, paths.time.monotonic() - 1) == "document_deadline"


# ---- migrations and entrypoint --------------------------------------------------------------


def make_migrations(root: Path) -> Path:
    folder = root / "migrations" / "versions"
    folder.mkdir(parents=True)
    (folder / "002_b.py").write_text("b = 2")
    (folder / "001_a.py").write_text("a = 1")
    (folder / "notes.txt").write_text("ignored")
    nested = folder / "extra"
    nested.mkdir()
    (nested / "003_c.py").write_text("c = 3")
    return folder


def test_migration_inventory_lists_python_files_sorted_with_digests(tmp_path):
    make_migrations(tmp_path)
    inventory = paths.migration_inventory(tmp_path, {"directory": "migrations/versions"})
    assert [item["path"] for item in inventory] == [
        "migrations/versions/001_a.py",
        "migrations/versions/002_b.py",
        "migrations/versions/extra/003_c.py",
    ]
    assert inventory[0]["sha256"] == hashlib.sha256(b"a = 1").hexdigest()
    assert paths.migration_inventory(tmp_path, None) == []


def test_migration_inventory_rejections(tmp_path):
    (tmp_path / "empty").mkdir()
    assert code_of(paths.migration_inventory, tmp_path, {"directory": "empty"}) == (
        "missing_migrations"
    )
    assert code_of(paths.migration_inventory, tmp_path, {"directory": "nowhere"}) == (
        "missing_migrations"
    )
    folder = make_migrations(tmp_path)
    (folder / "alias.py").symlink_to(folder / "001_a.py")
    assert code_of(paths.migration_inventory, tmp_path, {"directory": "migrations/versions"}) == (
        "invalid_migration_file"
    )


def test_migration_inventory_limits(tmp_path, monkeypatch):
    make_migrations(tmp_path)
    spec = {"directory": "migrations/versions"}
    monkeypatch.setattr(paths, "DEFAULT_BUDGETS", paths.DEFAULT_BUDGETS.__class__(code_entries=2))
    assert code_of(paths.migration_inventory, tmp_path, spec) == "migration_limit"
    monkeypatch.setattr(
        paths,
        "DEFAULT_BUDGETS",
        paths.DEFAULT_BUDGETS.__class__(code_uncompressed_bytes=7),
    )
    assert code_of(paths.migration_inventory, tmp_path, spec) == "migration_limit"
    monkeypatch.setattr(paths, "DEFAULT_BUDGETS", paths.DEFAULT_BUDGETS.__class__())
    assert code_of(paths.migration_inventory, tmp_path, spec, deadline=0.0) == ("document_deadline")


def test_check_entrypoint_requires_exactly_one_module_file(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "__init__.py").write_text("")
    paths.check_entrypoint(tmp_path, "pkg:run")
    (tmp_path / "solo.py").write_text("")
    paths.check_entrypoint(tmp_path, "solo:main")
    (tmp_path / "pkg.py").write_text("")
    assert code_of(paths.check_entrypoint, tmp_path, "pkg:run") == "missing_or_ambiguous_entrypoint"
    assert (
        code_of(paths.check_entrypoint, tmp_path, "ghost:run") == "missing_or_ambiguous_entrypoint"
    )


def test_check_entrypoint_refuses_a_symlinked_module(tmp_path):
    (tmp_path / "real.py").write_text("")
    (tmp_path / "linked.py").symlink_to(tmp_path / "real.py")
    assert code_of(paths.check_entrypoint, tmp_path, "linked:main") == "symlink_or_non_directory"
