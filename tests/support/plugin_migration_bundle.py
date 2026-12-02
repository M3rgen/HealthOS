"""Synthetic project bytes for the helper migration tests."""

from hashlib import sha256

from test_plugin_models import OWNER

SCHEMA = "healthos_plugins"
PREFIX = "plg_example__daily_"
TABLE = PREFIX + "daily_steps"
VERSION = PREFIX + "alembic_version"
CREATE = (
    f'op.create_table("{TABLE}", sa.Column("id", sa.Integer(), primary_key=True), '
    f'schema="{SCHEMA}")'
)
ADD = f'op.add_column("{TABLE}", sa.Column("note", sa.Text()), schema="{SCHEMA}")'
INDEX = f'op.create_index("{PREFIX}note_idx", "{TABLE}", ["note"], schema="{SCHEMA}")'


def revision(name, parent=None, ddl="pass", extra=""):
    return (
        "from alembic import op\nimport sqlalchemy as sa\n"
        + f"revision = {name!r}\ndown_revision = {parent!r}\n{extra}\n"
        + f"def upgrade():\n    {ddl}\n\ndef downgrade():\n    pass\n"
    )


def package(root, files, head):
    folder = root / "versions"
    folder.mkdir(exist_ok=True)
    inventory = []
    for filename, src in files.items():
        path = folder / (filename + ".py")
        data = src.encode()
        path.write_bytes(data)
        inventory.append(
            {"path": path.relative_to(root).as_posix(), "sha256": sha256(data).hexdigest()}
        )
    return {"migrations": inventory}, {
        "id": OWNER,
        "migrations": {"directory": "versions", "head": head},
    }
