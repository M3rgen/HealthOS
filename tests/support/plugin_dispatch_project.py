"""Build a synthetic release without authoring or modifying any Git repository."""

from app.cli.plugin_authoring import project_files

RECEIVER = """
[[secrets]]
name = "sample_token"
title = {tr = "Test", en = "Test"}
min_length = 32
required_for_activation = false
"""


def project(tmp_path, source, *, extensions=None, receiver=False, plugin_id="fixture.worker"):
    owner, name = plugin_id.split(".")
    path = tmp_path / "source"
    path.mkdir()
    files = project_files(plugin_id, f"https://github.com/{owner}/healthos-{name}")
    for filename, content in files.items():
        dest = path / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        if filename == f"plugin_{owner}__{name.replace('-', '_')}/__init__.py":
            content = source
        elif filename == "healthos-plugin.toml":
            if extensions:
                names = ", ".join(f'"{item}"' for item in extensions)
                content = content.replace('["routes", "frontend"]', f"[{names}]")
            if receiver:
                content = (
                    content.replace("secrets = false", "secrets = true").replace(
                        "outbound_hosts = []", 'outbound_hosts = ["fixture.invalid"]'
                    )
                    + RECEIVER
                )
            content = content.replace(
                'slots = ["overview.card"]', 'slots = ["overview.card", "plugin.page"]'
            )
        dest.write_text(content, encoding="utf-8")
    return path


def lookup(registrations, interface, *, slot=None):
    [entry] = [item for item in registrations.descriptors if item.interface == interface]
    return entry.registration.callback if slot is None else entry.options[slot]
