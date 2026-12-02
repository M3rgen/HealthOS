"""Generate the same tagged starter project as the installed HealthOS CLI."""

from pathlib import Path

from app.cli.plugin_authoring import new_project


def create_project(
    destination: Path, plugin_id: str = "example.daily", *, repository: str | None = None
) -> Path:
    return new_project(plugin_id, destination, repository=repository)
