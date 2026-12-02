"""Interactive share opens a draft, with a printable link for headless use."""

import webbrowser
from unittest.mock import Mock

import pytest

from app.cli import plugin_commands


@pytest.mark.parametrize(
    "interactive, launched", [(True, True), (True, False), (True, OSError), (False, False)]
)
def test_share_browser_handoff_or_headless_link(
    tmp_path, monkeypatch, capsys, interactive, launched
):
    url = "https://github.com/example/registry/issues/new?template=share.yml"
    monkeypatch.setattr(plugin_commands.plugin_authoring, "share_project", lambda path, tag: url)
    open_tab = Mock(return_value=launched, side_effect=OSError() if launched is OSError else None)
    monkeypatch.setattr(webbrowser, "open_new_tab", open_tab)
    monkeypatch.setattr(plugin_commands.sys.stdout, "isatty", lambda: interactive)
    plugin_commands.share(tmp_path, tag="v0.1.0")
    captured = capsys.readouterr()
    if interactive:
        open_tab.assert_called_once_with(url)
    else:
        open_tab.assert_not_called()
    if interactive and launched is True:
        assert not captured.out and "submit" in captured.err
    else:
        assert captured.out.strip() == url and "submit" in captured.err
