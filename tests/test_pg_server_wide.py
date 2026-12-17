"""Integration tests that act on the whole PostgreSQL server take turns by role.

Package reservation tests end every reservation holder on the shared server by name, and the
candidate tests assert that no candidate exists anywhere on it. Under pytest-xdist an unmarked
test that holds a reservation or makes a candidate would be ended by, or fail, another worker's
test (two red PostgreSQL gates on 11 December 2026). See tests/support/pg_server_wide.py.
"""

import ast
import re
from pathlib import Path

from support import pg_server_wide as server_wide

ROOT = Path(__file__).resolve().parents[1]
INTEGRATION = ROOT / "tests" / "integration"
# Entry points that take the target-name reservation, make or recover a candidate, or name
# the reservation holder's session.
SIGNALS = (
    "reserve_target",
    "preflight_package",
    "loaded_candidate",
    "reconcile_reservation",
    "package_candidate",
    "package_rebuild",
    "healthos-package-reservation",
)
# Modules that use the entry points against a server of their own, never the shared one.
OWN_SERVER = {
    "test_package_compose.py": "runs the reservation inside its own Compose stack's PostgreSQL",
}
# Ends sessions chosen by a query (here: by application name), not one known backend.
ENDS_BY_QUERY = re.compile(r"pg_terminate_backend\(pid\b.*application_name", re.S)


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), str(path))


def _module_role(tree: ast.Module) -> str | None:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(name, ast.Name) and name.id == "pytestmark" for name in node.targets
        ):
            found = re.search(rf"mark\.{server_wide.MARKER}\('(\w+)'\)", ast.unparse(node.value))
            return found[1] if found else None
    return None


def _decorated_role(function: ast.FunctionDef | ast.AsyncFunctionDef) -> str | None:
    for decorator in function.decorator_list:
        found = re.search(rf"mark\.{server_wide.MARKER}\('(\w+)'\)", ast.unparse(decorator))
        if found:
            return found[1]
    return None


def _server_wide_modules() -> list[Path]:
    return [
        path
        for path in sorted(INTEGRATION.glob("test_*.py"))
        if any(signal in path.read_text() for signal in SIGNALS)
    ]


def _tests(tree: ast.Module):
    for node in tree.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name.startswith(
            "test_"
        ):
            yield node


def test_server_wide_modules_are_found():
    names = {path.name for path in _server_wide_modules()}
    assert {
        "test_pg_package_load.py",
        "test_pg_package_target.py",
        "test_pg_package_rebuild.py",
    } <= names


def test_every_server_wide_module_takes_turns():
    unmarked = [
        path.name
        for path in _server_wide_modules()
        if path.name not in OWN_SERVER and _module_role(_tree(path)) not in server_wide.ROLES
    ]
    assert unmarked == []


def test_every_test_that_ends_holders_by_query_runs_alone():
    """A test that ends sessions chosen by name, directly or through a module helper."""
    enders, alone = [], []
    for path in sorted(INTEGRATION.glob("test_*.py")):
        tree = _tree(path)
        helpers = {
            node.name
            for node in tree.body
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and ENDS_BY_QUERY.search(ast.unparse(node))
        }
        for test in _tests(tree):
            names = {node.id for node in ast.walk(test) if isinstance(node, ast.Name)}
            if names & helpers or ENDS_BY_QUERY.search(ast.unparse(test)):
                enders.append(f"{path.name}::{test.name}")
                if _decorated_role(test) == "ends_reservations":
                    alone.append(f"{path.name}::{test.name}")
    assert len(enders) >= 2  # the scan still finds the known ones
    assert alone == enders


def test_holder_session_is_not_a_package_session():
    """The lock session survives a test that ends package sessions by application name."""
    named = set()
    for module in ("package_target.py", "package_candidate.py"):
        source = (ROOT / "scripts" / module).read_text()
        named |= set(re.findall(r'application_name="([^"]+)"', source))
    assert "healthos-package-reservation" in named
    assert server_wide.APPLICATION_NAME not in named
