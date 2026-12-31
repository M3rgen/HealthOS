"""The list builder reads theme folders of its own tree only (scripts/build_theme_index.py)."""

import pytest
from test_theme_package import run, write_source_theme


@pytest.mark.parametrize("inside", [True, False])
def test_the_builder_refuses_a_theme_folder_that_is_a_link(tmp_path, inside):
    source, output = tmp_path / "source", tmp_path / "themes.json"
    write_source_theme(source, "deniz")
    assert run(source, output).returncode == 0
    published = output.read_bytes()
    target = source / "deniz" if inside else write_source_theme(tmp_path / "elsewhere", "kum")
    (source / "kum").symlink_to(target, target_is_directory=True)
    result = run(source, output)
    assert (result.returncode, result.stdout, result.stderr) == (
        1,
        "",
        "build_theme_index: kum: the theme folder must not be a symbolic link\n",
    )
    assert output.read_bytes() == published
