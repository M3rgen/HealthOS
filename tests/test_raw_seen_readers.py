"""No reader takes a raw record's last sighting from its raw row alone.

A record returned unchanged keeps its sighting in raw_health_data_seen (app/models/raw_seen.py)
and leaves ``raw_health_data.last_seen_at`` behind. A reader of the raw column alone would
think it unseen: deletion marking would mark a record Google still returns, and the "returned
last" order would pick a stale row. Every reader goes through ``seen_since``, ``unseen_since``
or ``last_seen``; the history view and the dump reader take the later value in SQL text.

The scan is per function, so an exemption covers one function, not a file. It finds the model,
its aliases (assigned, annotated, ``aliased``/cast, imported under another name), its table
(``__table__``, ``metadata.tables["raw_health_data"]``) and their column collections (``.c``,
``.columns``, by attribute or key, ``getattr``), ``literal_column``/``column`` naming the
column, and string literals naming both the table and the column. It does not follow function
parameters, ORM instances or table names put together at run time; review covers those.
Migrations are not scanned (they create, fold and drop the column's data).
"""

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COLUMN = "last_seen_at"
# (module, function) -> why it may name the raw row's own last_seen_at in Python. "*": the
# whole module.
ALLOWED = {
    ("app/models/raw_seen.py", "*"): "the sightings module: the predicates, last_seen, the folds",
    ("app/services/archive/storage.py", "_upsert_raw_many"): "a rewrite never moves it back",
}
# (module, function) -> why its SQL text may read raw_health_data's last_seen_at.
ALLOWED_SQL = {
    ("app/models/raw_seen.py", "*"): "folded_last_seen names the upsert target literally",
    ("app/models/raw_versions.py", "<module>"): "the history view takes the later sighting",
    ("app/services/archive/raw_history_source.py", "newest_sighting"): "a dump's sightings too",
}
RAW_SQL = re.compile(r"\braw_health_data\b(?!_)")
COLLECTIONS = {"c", "columns"}


def _scopes(tree: ast.Module):
    """(name, node) of the module and of every top-level function or class method."""
    yield "<module>", tree
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            yield node.name, node


def _own_nodes(scope: ast.AST):
    """The nodes of one scope, without those of functions nested in it."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            stack.extend(ast.iter_child_nodes(node))


def _is_raw(value: ast.AST | None, names: set[str]) -> bool:
    """The model, an alias, a cast of it, its table or a column collection of either."""
    if isinstance(value, ast.Name):
        return value.id in names
    if isinstance(value, ast.Call):
        function = ast.unparse(value.func)
        wraps = function.endswith(("aliased", "cast", "cast_type"))
        return wraps and any(_is_raw(arg, names) for arg in value.args)
    if isinstance(value, ast.Attribute) and value.attr in {"__table__", *COLLECTIONS}:
        return _is_raw(value.value, names)
    if isinstance(value, ast.Subscript):
        key = value.slice
        named = isinstance(key, ast.Constant) and key.value == "raw_health_data"
        return named and isinstance(value.value, ast.Attribute) and value.value.attr == "tables"
    return False


def _bindings(nodes, names: set[str]) -> set[str]:
    names = set(names)
    changed = True
    while changed:
        changed = False
        for node in nodes:
            pairs = []
            if isinstance(node, ast.ImportFrom):
                pairs = [
                    (ast.Name(alias.asname), ast.Name("RawHealthData"))
                    for alias in node.names
                    if alias.name == "RawHealthData" and alias.asname
                ]
            elif isinstance(node, ast.AnnAssign):
                pairs = [(node.target, node.value)]
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
                        pairs.extend(zip(target.elts, node.value.elts, strict=False))
                    else:
                        pairs.append((target, node.value))
            for target, value in pairs:
                if isinstance(target, ast.Name) and target.id not in names:
                    if _is_raw(value, names):
                        names.add(target.id)
                        changed = True
    return names


def _names_column(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and COLUMN in node.value


def _reads(node: ast.AST, names: set[str]) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr == COLUMN and _is_raw(node.value, names)
    if isinstance(node, ast.Subscript):  # table.c["last_seen_at"]
        return _names_column(node.slice) and _is_raw(node.value, names)
    if isinstance(node, ast.Call):
        function = ast.unparse(node.func)
        if function == "getattr" and len(node.args) >= 2:
            return _is_raw(node.args[0], names) and _names_column(node.args[1])
        if function.endswith(("literal_column", "column")) and node.args:
            return _names_column(node.args[0])
    return False


def raw_column_reads(source: str) -> list[tuple[str, int]]:
    """(function, line) of every Python spelling of the raw row's own last_seen_at."""
    tree = ast.parse(source)
    module = _bindings(list(_own_nodes(tree)), {"RawHealthData"})
    found = set()
    for name, scope in _scopes(tree):
        nodes = list(_own_nodes(scope))
        names = module if scope is tree else _bindings(nodes, module)
        found.update((name, node.lineno) for node in nodes if _reads(node, names))
    return sorted(found, key=lambda item: item[1])


def raw_sql_reads(source: str) -> list[tuple[str, int]]:
    """(function, line) of string literals (not docstrings) naming the table and the column."""
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    found = set()
    for name, scope in _scopes(tree):
        found.update(
            (name, node.lineno)
            for node in _own_nodes(scope)
            if _names_column(node) and id(node) not in docstrings and RAW_SQL.search(node.value)
        )
    return sorted(found, key=lambda item: item[1])


def _unexempted(scan, allowed) -> dict[str, list]:
    found = {}
    for directory in ("app", "scripts"):
        for path in sorted((ROOT / directory).rglob("*.py")):
            module = path.relative_to(ROOT).as_posix()
            if (module, "*") in allowed:
                continue
            hits = [hit for hit in scan(path.read_text()) if (module, hit[0]) not in allowed]
            if hits:
                found[module] = hits
    return found


def test_only_the_sightings_module_and_the_writer_name_the_raw_column():
    found = _unexempted(raw_column_reads, ALLOWED)
    assert not found, f"read the last sighting through app/models/raw_seen.py: {found}"
    assert all(reason.strip() for reason in (*ALLOWED.values(), *ALLOWED_SQL.values()))


def test_only_the_view_and_the_dump_reader_read_the_column_in_sql():
    found = _unexempted(raw_sql_reads, ALLOWED_SQL)
    assert not found, f"SQL text reading raw_health_data.last_seen_at: {found}"


def test_every_exemption_is_still_used():
    for allowed, scan in ((ALLOWED, raw_column_reads), (ALLOWED_SQL, raw_sql_reads)):
        for module, function in allowed:
            hits = scan((ROOT / module).read_text())
            assert any(function in {"*", hit[0]} for hit in hits), (module, function)


GUARDED = """
from sqlalchemy import column, literal_column, select
from sqlalchemy.orm import aliased
from app.db.base import Base
from app.models.state import RawHealthData
from app.models.state import RawHealthData as Raw

holder = aliased(RawHealthData)
old_row, new_row = aliased(Raw), aliased(RawHealthData)
table = RawHealthData.__table__
same = RawHealthData
typed: type = RawHealthData
a = RawHealthData.last_seen_at
b = Raw.last_seen_at
c = holder.last_seen_at
d = new_row.last_seen_at
e = table.c.last_seen_at
f = same.last_seen_at
g = "SELECT max(last_seen_at) FROM raw_health_data"
h = typed.last_seen_at
i = getattr(RawHealthData, "last_seen_at")
j = RawHealthData.__table__.c["last_seen_at"]
k = RawHealthData.__table__.columns.last_seen_at
l = Base.metadata.tables["raw_health_data"].c.last_seen_at
m = select(literal_column("last_seen_at")).select_from(RawHealthData)

def reader():
    local = aliased(RawHealthData)
    return local.last_seen_at, column("raw_health_data.last_seen_at")
"""
NOT_GUARDED = '''
from app.models.raw_seen import RawHealthDataSeen

def sightings():
    table = RawHealthDataSeen.__table__
    return table.c.last_seen_at, other.last_seen_at, getattr(other, "last_seen_at")

def versions():
    """Reads raw_health_data last_seen_at in prose only."""
    return "SELECT last_seen_at FROM raw_health_data_versions"
'''


def test_the_scan_finds_every_spelling_it_guards():
    lines = [*range(13, 19), *range(20, 26)]
    assert raw_column_reads(GUARDED) == [*(("<module>", line) for line in lines), ("reader", 29)]
    assert raw_sql_reads(GUARDED) == [("<module>", 19), ("reader", 29)]


def test_the_scan_leaves_other_tables_and_prose_alone():
    assert raw_column_reads(NOT_GUARDED) == []
    assert raw_sql_reads(NOT_GUARDED) == []
