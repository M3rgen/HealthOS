"""Each service package interface re-exports exactly the names its consumers use.

Other packages reach a package through its interface (``app.services.<package>``), never through
an implementation module; the interface's ``_CONTRACT`` lists those names and loads each with its
module on first access. MIM-04 counts the remaining deep imports (tests/test_service_packages.py).
"""

import ast
import importlib
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVICES = ROOT / "app" / "services"
PACKAGES = sorted(path.parent.name for path in SERVICES.glob("*/__init__.py"))


def used_interface_names(package: str) -> set[str]:
    """Imports and attributes used by other service packages and the context journal API."""
    interface = f"app.services.{package}"
    names = set()
    for path in [*SERVICES.rglob("*.py"), ROOT / "app" / "api" / "context_journal.py"]:
        if path.is_relative_to(SERVICES / package):
            continue
        module = ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
        base_package = module if path.stem == "__init__" else module.rpartition(".")[0]
        tree = ast.parse(path.read_text())
        bound = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom):
                continue
            base = resolve_name("." * node.level + (node.module or ""), base_package)
            for alias in node.names:
                if base == interface:
                    names.add(alias.name)
                elif base == "app.services" and alias.name == package:
                    bound.add(alias.asname or alias.name)
        names.update(
            node.attr
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in bound
        )
    return names


@pytest.mark.parametrize("package", PACKAGES)
def test_contract_is_exactly_what_other_packages_use(package):
    interface = importlib.import_module(f"app.services.{package}")
    contract = getattr(interface, "_CONTRACT", {})
    modules = set(interface.__all__)
    assert not set(contract) & modules, "a contract name would be shadowed by its module"
    assert set(contract) == used_interface_names(package) - modules


@pytest.mark.parametrize("package", PACKAGES)
def test_contract_names_are_the_implementing_objects(package):
    interface = importlib.import_module(f"app.services.{package}")
    for name, module in getattr(interface, "_CONTRACT", {}).items():
        implementation = importlib.import_module(f"app.services.{package}.{module}")
        assert getattr(interface, name) is getattr(implementation, name), name


@pytest.mark.parametrize("package", PACKAGES)
def test_type_checking_reexports_match_the_contract(package):
    # Pyright reads the TYPE_CHECKING imports; the runtime reads _CONTRACT. They must agree.
    tree = ast.parse((SERVICES / package / "__init__.py").read_text())
    declared = {
        alias.name: node.module
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module
        for alias in node.names
        if alias.asname == alias.name
    }
    interface = importlib.import_module(f"app.services.{package}")
    assert declared == getattr(interface, "_CONTRACT", {})


def test_contract_names_follow_the_module_attribute(monkeypatch):
    # A function-level ``from app.services.<package> import name`` reads the implementation's
    # current attribute, as the former ``from <module> import name`` did (monkeypatched seams).
    from app.services import identities
    from app.services.identities import identity_schema

    replacement = object()
    monkeypatch.setattr(identity_schema, "identity_tables_missing", replacement)
    assert identities.identity_tables_missing is replacement
    monkeypatch.undo()
    assert identities.identity_tables_missing is identity_schema.identity_tables_missing
