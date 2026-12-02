"""Approved migration bytes, additive grammar and Alembic-resolved ancestry."""

import pytest
from support.plugin_migration_bundle import ADD, CREATE, package, revision

from scripts.plugin_migration_graph import MigrationRefused, approved_graph


def load(root, files, head):
    with approved_graph(root, *package(root, files, head)) as graph:
        return [entry for _, entry in graph]


def test_approved_graph_accepts_branch_and_merge_in_dependency_order(tmp_path):
    graph = load(
        tmp_path,
        {
            "zero": revision("p0", ddl=CREATE),
            "one": revision("p1", "p0", ADD),
            "two": revision("p2", "p0"),
            "merge": revision("p3", ("p1", "p2")),
        },
        "p3",
    )
    assert graph[0]["revision"] == "p0" and graph[-1]["revision"] == "p3"
    assert {item["revision"] for item in graph[1:3]} == {"p1", "p2"}
    assert graph[-1]["parents"] == ["p1", "p2"]
    assert graph[-1]["path"] == "versions/merge.py"


@pytest.mark.parametrize(
    ("files", "head"),
    [
        ({"a": revision("p1"), "b": revision("p1")}, "p1"),
        ({"a": revision("p1", "missing")}, "p1"),
        ({"a": revision("p1", "p2"), "b": revision("p2", "p1")}, "p2"),
        ({"a": revision("p1"), "b": revision("p2")}, "p2"),
        ({"a": revision("p1")}, "other"),
        ({"a": revision("p1"), "b": revision("p2", ("p1", "p1"))}, "p2"),
        ({"a": revision("p1", tuple(f"r{i}" for i in range(9)))}, "p1"),
        ({"a": revision("p1", extra="depends_on = 'another'")}, "p1"),
    ],
)
def test_reject_unsupported_revision_graph(tmp_path, files, head):
    with pytest.raises(MigrationRefused, match="migration_graph"):
        load(tmp_path, files, head)


@pytest.mark.parametrize(
    "source",
    [
        revision("p1", extra="import math"),
        revision("p1", extra="release = 'sample'"),
        revision("p1").replace("def upgrade():", "@staticmethod\ndef upgrade():"),
        revision("p1").replace("def upgrade():", "def upgrade(enabled=True):"),
        revision("p1").replace("def upgrade():", "def upgrade() -> str:"),
        revision(
            "p1",
            ddl=CREATE.replace("plg_example__daily_daily_steps", "out_of_namespace"),
        ),
        revision("p1", ddl=ADD.replace("healthos_plugins", "public")),
        revision("p1", ddl=ADD.replace("sa.Text()", "sa.Text(), nullable=False")),
    ],
)
def test_unsupported_module_or_nonadditive_operation_refused_before_import(tmp_path, source):
    with pytest.raises(MigrationRefused):
        load(tmp_path, {"one": source}, "p1")


def test_bytes_and_paths_must_still_match_inventory(tmp_path):
    args = package(tmp_path, {"one": revision("p1")}, "p1")
    (tmp_path / "versions" / "one.py").write_text(revision("p1") + "\n")
    with (
        pytest.raises(MigrationRefused, match="migration_inventory"),
        approved_graph(tmp_path, *args),
    ):
        pytest.fail("changed bytes were accepted")
    (tmp_path / "versions" / "one.py").write_text(revision("p1"))
    (tmp_path / "versions" / "extra.py").write_text(revision("p0"))
    with (
        pytest.raises(MigrationRefused, match="migration_inventory"),
        approved_graph(tmp_path, *args),
    ):
        pytest.fail("additional path was accepted")
