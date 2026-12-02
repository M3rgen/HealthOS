"""Approved revision bytes and the additive Alembic authoring grammar."""

from __future__ import annotations

import ast
import hashlib
import re
import warnings
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import ModuleType

import sqlalchemy as sa
from alembic.script import ScriptDirectory

from app.core.plugin_paths import migration_inventory, read_project_file, sql_prefix
from app.core.plugin_types import DEFAULT_BUDGETS, AppliedRevision, Manifest, Release

SCHEMA = "healthos_plugins"
REVISION = re.compile(r"[a-zA-Z0-9_]{1,32}")
IDENTIFIER = re.compile(r"[a-z][a-z0-9_]{0,62}")
TYPES = {
    "Integer",
    "BigInteger",
    "SmallInteger",
    "Boolean",
    "Text",
    "String",
    "Numeric",
    "Float",
    "Date",
    "DateTime",
    "Time",
    "LargeBinary",
    "JSON",
    "Uuid",
}


class MigrationRefused(ValueError):
    """A stable diagnostic safe to return across the helper boundary."""


def require(condition, reason="migration_syntax") -> None:
    if not condition:
        raise MigrationRefused(reason)


def literal(node):
    return ast.literal_eval(node)


def member(node, library: str) -> str:
    require(isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name))
    require(node.value.id == library)
    return node.attr


def keywords(call, allowed: set[str]) -> dict:
    require(all(kw.arg in allowed for kw in call.keywords))
    values = {kw.arg: literal(kw.value) for kw in call.keywords}
    require(len(values) == len(call.keywords))
    return values


def object_name(node, plugin: str) -> str:
    name = literal(node)
    require(
        isinstance(name, str) and IDENTIFIER.fullmatch(name) and name.startswith(sql_prefix(plugin))
    )
    require(not name.endswith("_alembic_version"))
    return name


def column(node, existing: bool) -> None:
    require(
        isinstance(node, ast.Call) and member(node.func, "sa") == "Column" and len(node.args) == 2
    )
    name, kind = node.args
    require(IDENTIFIER.fullmatch(literal(name)))
    if isinstance(kind, ast.Call):
        require(member(kind.func, "sa") in TYPES)
        options = keywords(kind, {"timezone", "length", "precision", "scale", "as_uuid"})
        require(all(type(v) in {bool, int} and 0 <= v <= 65535 for v in options.values()))
        require(all(type(literal(arg)) is int and 0 <= literal(arg) <= 65535 for arg in kind.args))
    else:
        require(member(kind, "sa") in TYPES)
    options = keywords(node, {"nullable", "primary_key", "autoincrement", "server_default"})
    require(all(type(v) is bool for k, v in options.items() if k != "server_default"))
    require("server_default" not in options or isinstance(options["server_default"], str))
    if existing:
        require(not options.get("primary_key") and options.get("nullable", True))


def operation(node, plugin: str) -> None:
    require(isinstance(node, ast.Expr) and isinstance(node.value, ast.Call))
    call = node.value
    name = member(call.func, "op")
    options = keywords(call, {"schema", "unique"} if name == "create_index" else {"schema"})
    require(options.get("schema") == SCHEMA, "migration_schema")
    require(len(call.args) >= 2)
    object_name(call.args[0], plugin)
    if name == "create_index":
        require(len(call.args) == 3 and options.get("unique", False) is False)
        object_name(call.args[1], plugin)
        names = literal(call.args[2])
        require(
            isinstance(names, (list, tuple))
            and names
            and all(IDENTIFIER.fullmatch(n) for n in names)
        )
    else:
        require(name == "create_table" or (name == "add_column" and len(call.args) == 2))
        for item in call.args[1:]:
            column(item, existing=name == "add_column")


def function(node: ast.FunctionDef, plugin: str) -> None:
    args = node.args
    require(not (node.decorator_list or node.type_params or node.type_comment))
    require(
        not (
            args.args
            or args.posonlyargs
            or args.kwonlyargs
            or args.vararg
            or args.kwarg
            or args.defaults
            or args.kw_defaults
        )
    )
    require(
        node.returns is None
        or isinstance(node.returns, ast.Constant)
        and node.returns.value is None
    )
    require(node.name in {"upgrade", "downgrade"})
    for stmt in node.body:
        if (
            isinstance(stmt, ast.Pass)
            or isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            continue
        if node.name == "upgrade":
            operation(stmt, plugin)
        else:
            # No downgrade is called. Its conventional Alembic calls have literal arguments only.
            require(isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call))
            call = stmt.value
            require(member(call.func, "op") in {"drop_table", "drop_column", "drop_index"})
            require(all(isinstance(literal(arg), str) for arg in call.args))
            require(keywords(call, {"schema", "table_name"}).get("schema") == SCHEMA)


@dataclass(frozen=True)
class ProjectionChanges:
    tables: frozenset[str]
    relations: frozenset[str]
    targets: frozenset[str]
    columns: tuple[tuple[str, ast.Call], ...]
    indexes: tuple[tuple[str, str, tuple[str, ...]], ...]


@dataclass(frozen=True)
class ApprovedScript:
    module: ModuleType
    changes: ProjectionChanges


def schema_column(call):
    """Rebuild a fresh SQLAlchemy Column solely from validated literal constructor arguments."""
    name, kind = call.args
    typename = member(kind.func if isinstance(kind, ast.Call) else kind, "sa")
    require(typename in TYPES)
    positional = [literal(v) for v in kind.args] if isinstance(kind, ast.Call) else []
    options = {v.arg: literal(v.value) for v in kind.keywords} if isinstance(kind, ast.Call) else {}
    return sa.Column(
        literal(name),
        getattr(sa, typename)(*positional, **options),
        **{v.arg: literal(v.value) for v in call.keywords},
    )


def projection_changes(module: ast.Module) -> ProjectionChanges:
    """Names from already validated calls, including PostgreSQL's derived identifiers."""
    tables, relations, targets = set(), set(), set()
    columns, indexes = [], []
    upgrade = next(n for n in module.body if isinstance(n, ast.FunctionDef) and n.name == "upgrade")
    for statement in upgrade.body:
        if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
            continue
        call = statement.value
        name = literal(call.args[0])
        operation = member(call.func, "op")
        if operation == "add_column":
            targets.add(name)
            columns.append((name, call.args[1]))
        elif operation == "create_index":
            target = literal(call.args[1])
            targets.add(target)
            indexes.append((name, target, tuple(literal(call.args[2]))))
            relations.add(name)
        else:
            tables.add(name)
            relations.add(name)
            declared = sa.Table(name, sa.MetaData(), *(schema_column(c) for c in call.args[1:]))
            columns.extend((name, col) for col in call.args[1:])
            if declared.primary_key.columns:
                relations.add(name + "_pkey")
            if (serial := declared.autoincrement_column) is not None:
                relations.add(f"{name}_{serial.name}_seq")
    require(all(len(n) <= 63 for n in relations), "migration_identifier_length")
    return ProjectionChanges(
        frozenset(tables), frozenset(relations), frozenset(targets), tuple(columns), tuple(indexes)
    )


def validated_module(raw: bytes, plugin: str):
    values, functions = {}, set()
    module = ast.parse(raw)
    for node in module.body:
        if isinstance(node, ast.Import):
            require([(n.name, n.asname) for n in node.names] == [("sqlalchemy", "sa")])
        elif isinstance(node, ast.ImportFrom):
            require(
                node.level == 0
                and node.module == "alembic"
                and [(n.name, n.asname) for n in node.names] == [("op", None)]
            )
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            require(isinstance(node.value.value, str))
        elif isinstance(node, ast.FunctionDef):
            require(node.name not in functions)
            function(node, plugin)
            functions.add(node.name)
        else:
            require(
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
            )
            key = node.targets[0].id
            require(
                key in {"revision", "down_revision", "depends_on", "branch_labels"}
                and key not in values
            )
            values[key] = literal(node.value)
    require(
        functions == {"upgrade", "downgrade"} and {"revision", "down_revision"} <= values.keys()
    )
    require(
        values.get("depends_on") is None and values.get("branch_labels") is None, "migration_graph"
    )
    revision, parents = values["revision"], values["down_revision"]
    parents = () if parents is None else (parents,) if isinstance(parents, str) else parents
    require(isinstance(revision, str) and REVISION.fullmatch(revision), "migration_graph")
    require(
        isinstance(parents, (tuple, list))
        and all(isinstance(p, str) and REVISION.fullmatch(p) for p in parents),
        "migration_graph",
    )
    require(len(parents) <= 8 and len(set(parents)) == len(parents), "migration_graph")
    return revision, tuple(parents), projection_changes(module)


def load_scripts(root: Path, versions: Path, release: Release, manifest: Manifest):
    inventory = migration_inventory(root, manifest.get("migrations"))
    require(
        inventory == sorted(release["migrations"], key=lambda item: item["path"]),
        "migration_inventory",
    )
    evidence: dict[str, AppliedRevision] = {}
    changes = {}
    for i, item in enumerate(inventory):
        raw = read_project_file(root, item["path"], DEFAULT_BUDGETS.code_file_bytes)
        require(hashlib.sha256(raw).hexdigest() == item["sha256"], "migration_inventory")
        revision, parents, objects = validated_module(raw, manifest["id"])
        require(revision not in evidence, "migration_graph")
        evidence[revision] = {**item, "revision": revision, "parents": list(parents)}
        changes[revision] = objects
        (versions / f"revision_{i}.py").write_bytes(raw)
    return evidence, changes


@contextmanager
def approved_graph(root: Path, release: Release, manifest: Manifest) -> Iterator[tuple]:
    with TemporaryDirectory(prefix="healthos-revisions-") as scratch:
        versions = Path(scratch) / "versions"
        versions.mkdir()
        try:
            evidence, changes = load_scripts(root, versions, release, manifest)
            directory = ScriptDirectory(scratch)
            with warnings.catch_warnings():
                warnings.simplefilter("error")
                expected = [manifest["migrations"]["head"]] if "migrations" in manifest else []
                require(directory.get_heads() == expected, "migration_graph")
                scripts = tuple(reversed(tuple(directory.walk_revisions())))
                require({s.revision for s in scripts} == evidence.keys(), "migration_graph")
                ancestors = {}
                for script in scripts:
                    objects = changes[script.revision]
                    own_tables = set(objects.tables)
                    for parent in evidence[script.revision]["parents"]:
                        own_tables.update(ancestors[parent])
                    ancestors[script.revision] = own_tables
                    require(objects.targets <= own_tables, "migration_object_owner")
                    require(
                        not script.dependencies
                        and not script._resolved_dependencies
                        and tuple(script._normalized_down_revisions)
                        == tuple(evidence[script.revision]["parents"]),
                        "migration_graph",
                    )
        except MigrationRefused:
            raise
        except Exception:
            raise MigrationRefused("migration_graph") from None
        yield tuple(
            (ApprovedScript(s.module, changes[s.revision]), evidence[s.revision]) for s in scripts
        )
