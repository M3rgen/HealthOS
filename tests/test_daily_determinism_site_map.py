"""Map each of the 23 determinism sites to typed, independently expected observations.

A red is the parent's typed mismatch between an independent expectation and a completed
observation. For every row the parent starts a clean observer interpreter and one that installs
the row's complete historical reducers (``python -B -m test_daily_determinism_site_map
--observe <plan>``). Each child calls the product entry points directly, observes all 23 rows'
probes and prints one complete versioned JSON frame after teardown. Imports, setup, exits,
signals and timeouts are infrastructure failures, never reds.

Child and item ceilings in seconds. They are ceilings, not performance targets; the same table
is in tests/test_daily_replay_determinism.py.

| Work | Attempt | Lock wait | Reserve | Child total | Serial children | Pytest item |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| SQLite replay | 90 | 120 | 30 | 330 | 3 | 1080 |
| SQLite corruption with two cold fixtures | 90 | 120 | 30 | 330 | 2 | 1080 |
| Map observer (no inner pytest or replay child) | 100 | 140 | 30 | 370 | 2 | 840 |
| PostgreSQL replay including heap control | 140 | 200 | 60 | 540 | 4 | 2400 |
| Other focused tests, injected faults with scaled clocks | - | - | - | - | 0 | 60 |

Child total = twice the attempt + lock wait allowance + reserve. Only a first child execution
timeout is retried, once, exclusively after the active peers drain.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import gettempdir
from time import monotonic, sleep
from typing import Any, cast

import pytest

# tests/conftest.py registers this module for every run, also for the installer tests on Windows,
# which has no fcntl. Only the watched children take these locks, and they run on POSIX.
if sys.platform != "win32":
    import fcntl

ROOT = Path(__file__).resolve().parents[1]
MODULE = "test_daily_determinism_site_map"
SCHEMA = 1
ROWS = tuple(f"{index:02d}" for index in range(1, 24))
T_PATH = "tests/test_daily_replay_determinism.py"
M_PATH = "tests/test_daily_determinism_site_map.py"
PG_PATH = "tests/integration/test_pg_daily_replay_determinism.py"


@dataclass(frozen=True)
class Limit:
    attempt: float
    lock: float
    reserve: float
    serial: int
    item: float

    @property
    def child(self) -> float:
        return 2 * self.attempt + self.lock + self.reserve


LIMITS = {
    "replay": Limit(90, 120, 30, 3, 1080),
    "corruption": Limit(90, 120, 30, 2, 1080),
    "map": Limit(100, 140, 30, 2, 840),
    "postgres": Limit(140, 200, 60, 4, 2400),
}


# ---------------------------------------------------------------------------------------------
# Manifest. Every vector is an ordered list of JSON literals: floats keep their binary64 value
# and type, internal ratios are reduced [numerator, denominator], Decimals are canonical
# fixed-point strings, an absent value is [False, None]. No expected value is read back from a
# run. Unmentioned cases of a variant equal the clean vector.


@dataclass(frozen=True)
class Case:
    fields: tuple[str, ...]
    clean: tuple
    old: tuple
    variants: tuple[tuple[str, tuple], ...] = ()


@dataclass(frozen=True)
class Row:
    number: str
    cases: dict[str, Case]
    # Isolated or neighbouring installs, keyed "<row>/<name>", each with the patched modules.
    variants: tuple[str, ...] = ()
    modules: frozenset[str] = frozenset()

    def bundle(self, name: str | None) -> dict[str, list]:
        """The expected case bundle under no install, the row's old install or one variant."""
        result = {}
        for key, case in self.cases.items():
            vector = case.clean
            if name == "old":
                vector = case.old
            elif name is not None:
                vector = dict(case.variants).get(name, case.clean)
            result[key] = list(vector)
        return result


MANIFEST: dict[str, Row] = {}
PAIRS = (("16", "18"), ("02", "10"), ("06", "07"), ("21", "23"))


def row(number: str, *, modules: tuple[str, ...], variants: Any = (), **cases: Any):
    assert number not in MANIFEST
    MANIFEST[number] = Row(number, dict(cases), variants, frozenset(modules))


def wire(value: object) -> bytes:
    """T.wire: compact sorted-key UTF-8 JSON, nonfinite numbers refused."""
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def matches(number: str, bundle: dict[str, list]) -> str | None:
    """Which registered old vector of row ``number`` this complete observed bundle equals.

    Only the row's own fixture/operation tuples enter: no site tag, installer, exception text,
    hit counter or process metadata.
    """
    entry = MANIFEST[number]
    if set(bundle) != set(entry.cases):
        raise MapError("inventory", f"row {number} cases {sorted(bundle)} != {sorted(entry.cases)}")
    observed = wire(bundle)
    for name in ("old", *entry.variants):
        if observed == wire(entry.bundle(name)):
            return name
    return None


class MapError(AssertionError):
    """A typed map failure: the category is the first argument."""

    def __init__(self, category: str, detail: str):
        super().__init__(f"{category}: {detail}")
        self.category = category


def _changed(expected: dict, observed: dict) -> list[str]:
    paths = []
    for key in sorted(set(expected) | set(observed)):
        left, right = expected.get(key), observed.get(key)
        if left is None or right is None:
            paths.append(f"{key}:missing")
            continue
        for index, (a, b) in enumerate(zip(left, right, strict=False)):
            if wire(a) != wire(b):
                paths.append(f"{key}[{index}]")
        if len(left) != len(right):
            paths.append(f"{key}:length")
    return paths


# ---------------------------------------------------------------------------------------------
# Child side. Nothing below imports product code at module scope; the observer child imports
# lazily after the dotenv bootstrap.

INSTALLERS: dict[str, Callable] = {}
# Observer instrumentation bound before any install in every scope, clean included, so that
# clones (which copy module globals) carry it too. It only delegates and records.
PRE_HOOKS: list[Callable] = []
OBSERVERS: dict[str, Callable] = {}


def installer(name: str):
    def register(function):
        assert name not in INSTALLERS
        INSTALLERS[name] = function
        return function

    return register


def observer(number: str):
    def register(function):
        assert number not in OBSERVERS
        OBSERVERS[number] = function
        return function

    return register


class AnchorNotFound(AssertionError):
    pass


class Kit:
    """Install test-only historical operations with identity, signature and branch receipts."""

    def __init__(self, stack, name: str):
        self.stack, self.name = stack, name
        self.receipts: dict[str, int] = {}
        self.targets: list[str] = []
        self.installed: list[object] = []
        self.required: set[str] = set()

    def hit(self, branch: str) -> None:
        self.receipts[branch] = self.receipts.get(branch, 0) + 1

    def need(self, *branches: str) -> None:
        self.required.update(branches)

    def substitute(self, owner, attribute: str, make: Callable, *, scope=None):
        """Replace ``owner.attribute`` and every identity-equal alias in app modules.

        ``make(original)`` returns the replacement; its parameters must equal the original's.
        ``scope`` restricts the aliases to the given modules (a private global used by one
        clone is injected by ``clone`` instead).
        """
        import inspect

        original = inspect.getattr_static(owner, attribute)
        if isinstance(original, property):
            function = original.fget
        elif isinstance(original, (staticmethod, classmethod)):
            function = original.__func__
        else:
            function = original
        replacement = make(function)
        _same_shape(function, replacement, f"{_qualified(owner)}.{attribute}")
        target = f"{_qualified(owner)}.{attribute}"
        counted = _counted(replacement, lambda: self.hit(target))
        counted.__signature__ = inspect.signature(function, follow_wrapped=False)  # type: ignore[attr-defined]
        if isinstance(original, property):
            installed = property(counted)
        elif isinstance(original, staticmethod):
            installed = staticmethod(counted)
        elif isinstance(original, classmethod):
            installed = classmethod(counted)
        else:
            installed = counted
        holders = [(owner, attribute)]
        if not inspect.isclass(owner):
            holders = _aliases(original, scope) or holders
            assert (owner, attribute) in holders, target
        for holder, name in holders:
            assert inspect.getattr_static(holder, name) is original, (target, holder, name)
        self.installed.append(installed)
        for holder, name in holders:
            setattr(holder, name, installed)
            self.stack.callback(_restore, holder, name, original, installed)
        for holder, name in holders:
            bound = inspect.getattr_static(holder, name)
            assert bound is installed, (target, holder, name)
            self.targets.append(f"{_qualified(holder)}.{name}")
        self.required.add(target)
        return function

    def clone(
        self,
        owner,
        attribute: str,
        *,
        inject: dict | None = None,
        edits=(),
        helpers=None,
        scope=None,
    ):
        """Recompile one live function with AST edits and/or a copied globals dict."""
        return self.substitute(
            owner,
            attribute,
            lambda function: _recompiled(
                function, edits, {**(inject or {}), **(helpers or {})}, self
            ),
            scope=scope,
        )


def _qualified(owner) -> str:
    return (
        getattr(owner, "__module__", "") + "." + getattr(owner, "__qualname__", owner.__name__)
        if (isinstance(owner, type))
        else owner.__name__
    )


def _restore(holder, name, original, installed) -> None:
    import inspect

    assert inspect.getattr_static(holder, name) is installed, (holder, name)
    setattr(holder, name, original)
    assert inspect.getattr_static(holder, name) is original, (holder, name)


def _aliases(original, scope) -> list[tuple[object, str]]:
    holders = []
    for module_name, module in sorted(sys.modules.items()):
        if module is None or not module_name.startswith("app."):
            continue
        if scope is not None and module_name not in scope:
            continue
        for name, value in list(vars(module).items()):
            if value is original:
                holders.append((module, name))
    return holders


def _kind(function) -> str:
    import inspect

    if inspect.isasyncgenfunction(function):
        return "asyncgen"
    if inspect.iscoroutinefunction(function):
        return "coroutine"
    if inspect.isgeneratorfunction(function):
        return "generator"
    return "function"


def _same_shape(original, replacement, target: str) -> None:
    import inspect

    expected = [
        (p.name, p.kind)
        for p in inspect.signature(original, follow_wrapped=False).parameters.values()
    ]
    actual = [
        (p.name, p.kind)
        for p in inspect.signature(replacement, follow_wrapped=False).parameters.values()
    ]
    if expected != actual or _kind(original) != _kind(replacement):
        raise MapError(
            "signature",
            f"{target}: {expected} {_kind(original)} != {actual} {_kind(replacement)}",
        )


def _counted(function, count):
    kind = _kind(function)
    if kind == "asyncgen":

        async def counted_asyncgen(*args, **kwargs):
            count()
            async for item in function(*args, **kwargs):
                yield item

        return counted_asyncgen
    if kind == "coroutine":

        async def counted_coroutine(*args, **kwargs):
            count()
            return await function(*args, **kwargs)

        return counted_coroutine
    if kind == "generator":

        def counted_generator(*args, **kwargs):
            count()
            return (yield from function(*args, **kwargs))

        return counted_generator

    def counted_function(*args, **kwargs):
        count()
        return function(*args, **kwargs)

    return counted_function


@dataclass(frozen=True)
class Splice:
    """Replace exactly one AST node whose unparsed text is ``old`` with the expression ``new``.

    ``branch`` names the receipt recorded each time the spliced node is evaluated.
    """

    old: str
    new: str
    branch: str
    # "expr", "stmt", "for-iter" (the iterable of one for statement) or "unscale" (every
    # X / 10**6 of the function becomes X)
    kind: str = "expr"
    count: int = 1  # the number of indicated sites; each is replaced


def _recompiled(function, edits, namespace_extra: dict, kit: Kit):
    import ast
    import inspect
    import textwrap
    import types

    if function.__closure__:
        raise MapError("anchor", f"{function.__qualname__} has a closure")
    path = inspect.getsourcefile(function)
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    [definition] = tree.body
    assert isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef))
    definition.decorator_list = []
    for edit in edits:
        if edit.kind == "for-iter":
            found = [
                node
                for node in ast.walk(definition)
                if isinstance(node, ast.For) and ast.unparse(node.iter) == edit.old
            ]
        elif edit.kind == "unscale":
            # Every exact division by 10**6 of the named function returns to its operand.
            found = [
                node
                for node in ast.walk(definition)
                if isinstance(node, ast.BinOp)
                and isinstance(node.op, ast.Div)
                and isinstance(node.right, ast.Constant)
                and node.right.value == 1_000_000
            ]
        else:
            found = [
                node
                for node in ast.walk(definition)
                if isinstance(node, ast.expr if edit.kind == "expr" else ast.stmt)
                and ast.unparse(node) == edit.old
            ]
        if len(found) != edit.count:
            raise AnchorNotFound(
                f"anchor not found: {path} {function.__qualname__} expected {edit.count} "
                f"{edit.kind} {edit.old!r}, found {len(found)} at {_stack_sha()}"
            )
        for node in cast(list[Any], found):
            if edit.kind == "for-iter":
                node.iter = ast.parse(
                    f"(__e3_hit__({edit.branch!r}), ({edit.new}))[1]", mode="eval"
                ).body
                continue
            if edit.kind == "unscale":
                replacement = ast.parse(
                    f"(__e3_hit__({edit.branch!r}), ({ast.unparse(node.left)}))[1]", mode="eval"
                ).body
            elif edit.kind == "expr":
                replacement = ast.parse(
                    f"(__e3_hit__({edit.branch!r}), ({edit.new}))[1]", mode="eval"
                ).body
            else:
                body = ast.parse(textwrap.dedent(edit.new)).body if edit.new else []
                replacement = [ast.parse(f"__e3_hit__({edit.branch!r})").body[0], *body]
            _replace(definition, node, replacement)
        kit.need(edit.branch)
    ast.fix_missing_locations(tree)
    namespace = dict(function.__globals__)
    namespace.update(namespace_extra)
    namespace["__e3_hit__"] = kit.hit
    code = compile(tree, path or "<e3>", "exec")
    exec(code, namespace)  # noqa: S102 - recompiles one named live function
    compiled = namespace[function.__name__]
    clone = types.FunctionType(
        compiled.__code__, namespace, function.__name__, function.__defaults__, None
    )
    clone.__kwdefaults__ = function.__kwdefaults__
    clone.__qualname__ = function.__qualname__
    clone.__module__ = function.__module__
    return clone


def _replace(tree, old, new) -> None:
    import ast

    for parent in ast.walk(tree):
        for name, value in ast.iter_fields(parent):
            if value is old:
                setattr(parent, name, new)
                return
            if isinstance(value, list) and any(item is old for item in value):
                index = next(i for i, item in enumerate(value) if item is old)
                value[index : index + 1] = new if isinstance(new, list) else [new]
                return
    raise AnchorNotFound("anchor not found: parent")


_SHA: list[str] = []


def _stack_sha() -> str:
    if not _SHA:
        _SHA.append(
            subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True
            ).stdout.strip()
        )
    return _SHA[0]


def _disable_dotenv():
    """Pydantic settings read no .env file in this gate. Returns the restore function."""
    from pydantic_settings.sources import DotEnvSettingsSource

    original = DotEnvSettingsSource.__dict__["_read_env_files"]

    def no_files(self):
        return {}

    DotEnvSettingsSource._read_env_files = no_files

    def restore():
        DotEnvSettingsSource._read_env_files = original

    return restore


def _check_module_files() -> dict[str, str]:
    """Every imported app module resolves inside this worktree."""
    located = {}
    for name, module in sorted(sys.modules.items()):
        if name.startswith("app.") and module is not None and getattr(module, "__file__", None):
            path = Path(str(module.__file__)).resolve()
            if ROOT.resolve() not in path.parents:
                raise MapError("revision", f"{name} resolves outside the worktree: {path}")
            located[name] = str(path.relative_to(ROOT.resolve()))
    return located


async def _observe_rows(rows: list[str]) -> dict[str, dict[str, list]]:
    import decimal

    image: dict[str, dict[str, list]] = {}
    for number in rows:
        with decimal.localcontext(decimal.Context()) as context:
            context.clear_flags()
            image[number] = await OBSERVERS[number]()
    return image


def _run_plan(plan: dict) -> dict:
    import asyncio
    from contextlib import ExitStack

    import conftest  # noqa: F401 - installs the SQLite dialect before any product read

    revision = _stack_sha()
    _import_product()
    scopes = []
    for scope in plan["scopes"]:
        name = scope["install"]
        with ExitStack() as stack:
            kit = Kit(stack, name or "clean")
            for hook in PRE_HOOKS:
                hook(stack)
            if name is not None:
                INSTALLERS[name](kit)
            installed = sorted(kit.targets)
            image = asyncio.run(_observe_rows(scope["rows"]))
            receipts = dict(sorted(kit.receipts.items()))
            required = sorted(kit.required)
        _require_restored(kit, name)
        scopes.append(
            {
                "install": name,
                "rows": scope["rows"],
                "targets": installed,
                "required": required,
                "receipts": receipts,
                "image": image,
            }
        )
    if _stack_sha() != revision or (
        subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True
        ).stdout.strip()
        != revision
    ):
        raise MapError("revision", "worktree revision changed during observation")
    return {
        "schema": SCHEMA,
        "nonce": plan["nonce"],
        "plan": plan,
        "revision": revision,
        "modules": _check_module_files(),
        "scopes": scopes,
    }


_PRODUCT_PACKAGES = (
    "app.core",
    "app.parsers",
    "app.models",
    "app.apple",
    "app.google_health",
    "app.db",
    "app.services",
)


def _import_product() -> None:
    """Import defining and consuming modules before any installation, so that no module
    imported later binds a test-only reducer under its own name."""
    import importlib
    import pkgutil

    for name in _PRODUCT_PACKAGES:
        package = importlib.import_module(name)
        for info in pkgutil.walk_packages(package.__path__, name + "."):
            importlib.import_module(info.name)
    importlib.import_module("test_daily_replay_determinism")


def _require_restored(kit: Kit, name: str | None) -> None:
    """After teardown no app module may still hold an installed object."""
    if not kit.installed:
        return
    for module_name, module in sorted(sys.modules.items()):
        if module is None or not module_name.startswith("app."):
            continue
        for attribute, value in list(vars(module).items()):
            if any(value is item for item in kit.installed):
                raise MapError("restore", f"{name}: {module_name}.{attribute} kept after teardown")


def main(argv: list[str]) -> int:
    if argv[:1] != ["--observe"] or len(argv) != 2:
        print(
            "usage: python -m test_daily_determinism_site_map --observe <plan.json>",
            file=sys.stderr,
        )
        return 2
    # Under -m this file runs as __main__; T imports it by name.
    sys.modules.setdefault(MODULE, sys.modules["__main__"])
    restore = _disable_dotenv()
    try:
        plan = json.loads(Path(argv[1]).read_text())
        fault = plan.get("fault")
        if fault:
            _child_fault(fault, "start")
        frame = _run_plan(plan)
        if fault:
            frame = _child_fault(fault, "frame", frame)
    finally:
        restore()
    sys.stdout.write(json.dumps(frame, allow_nan=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return 0


def _child_fault(fault: str, stage: str, frame: dict | None = None):
    """Injected child faults for the rejection tests; never used by an ordinary plan."""
    if stage == "start":
        if fault == "exit-1":
            raise SystemExit(1)
        if fault == "exit-42":
            raise SystemExit(42)
        if fault == "sigkill":
            os.kill(os.getpid(), signal.SIGKILL)
        if fault == "import":
            raise ImportError("injected import fault")
        if fault == "assertion":
            raise AssertionError("injected unexpected assertion")
        if fault == "sleep":
            sleep(float(os.environ.get("HEALTHOS_E3_FAULT_SLEEP", "5")))
        return None
    assert frame is not None
    text = json.dumps(frame, allow_nan=False, separators=(",", ":"))
    if fault == "truncated":
        sys.stdout.write(text[: len(text) // 2])
        sys.stdout.flush()
        os._exit(0)
    if fault == "duplicate":
        sys.stdout.write(text + "\n")
    if fault == "nonce":
        frame = {**frame, "nonce": "0" * 32}
    if fault == "red-then-stall-once":
        # An intermittent red: the first attempt of a plan family flushes a complete frame
        # with one observed value changed, then stalls at exit; later attempts are ordinary.
        marker = Path(os.environ["TMPDIR"]).parent / "stalled-once"
        if not marker.exists():
            marker.write_text("1")
            [scope] = frame["scopes"]
            number = next(iter(scope["image"]))
            case = next(iter(scope["image"][number]))
            vector = list(scope["image"][number][case])
            vector[0] = "changed by the fault"
            scope["image"][number][case] = vector
            sys.stdout.write(json.dumps(frame, allow_nan=False, separators=(",", ":")) + "\n")
            sys.stdout.flush()
            sleep(float(os.environ.get("HEALTHOS_E3_FAULT_SLEEP", "120")))
    return frame


# ---------------------------------------------------------------------------------------------
# Watchdog: one monotonic budget per logical child, both attempts included.

EVENTS: list[dict] = []


class ChildInfrastructureError(RuntimeError):
    """The child could not be completed: never a determinism red."""


@dataclass
class Clock:
    """Injected for the watchdog contract; the defaults are the real ones."""

    now: Callable[[], float] = monotonic
    pause: Callable[[float], None] = sleep


def _run_uid() -> str:
    return os.environ.setdefault(
        "HEALTHOS_E3_RUN", os.environ.get("PYTEST_XDIST_TESTRUNUID", uuid.uuid4().hex)
    )


def _lock_dir() -> Path:
    path = Path(gettempdir()) / f"healthos-e3-{_run_uid()}"
    path.mkdir(exist_ok=True)
    return path


@dataclass
class Locks:
    """Turnstile and active lock shared by T and M children of one run."""

    clock: Clock
    allowance: float
    waited: float = 0.0
    turnstile: object = None
    active: object = None

    def _take(self, handle, mode: int) -> None:
        started = self.clock.now()
        while True:
            try:
                fcntl.flock(handle, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if self.waited + self.clock.now() - started >= self.allowance:
                    self.waited += self.clock.now() - started
                    raise ChildInfrastructureError(
                        f"infrastructure: lock wait exhausted after {self.waited:.1f} s"
                    ) from None
                self.clock.pause(0.05)
        self.waited += self.clock.now() - started

    @contextmanager
    def shared(self) -> Iterator[None]:
        directory = _lock_dir()
        with (
            (directory / "turnstile").open("a") as turnstile,
            (directory / "active").open("a") as active,
        ):
            self._take(turnstile, fcntl.LOCK_EX)
            try:
                self._take(active, fcntl.LOCK_SH)
            finally:
                fcntl.flock(turnstile, fcntl.LOCK_UN)
            try:
                yield
            finally:
                fcntl.flock(active, fcntl.LOCK_UN)

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        directory = _lock_dir()
        with (
            (directory / "turnstile").open("a") as turnstile,
            (directory / "active").open("a") as active,
        ):
            self._take(turnstile, fcntl.LOCK_EX)
            try:
                self._take(active, fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(active, fcntl.LOCK_UN)
            finally:
                fcntl.flock(turnstile, fcntl.LOCK_UN)


def _attempt(command, directory, env, timeout: float):
    """One child attempt in its own process group. Timeout: kill the group, reap, verify, and
    keep every byte the child wrote: a timed-out attempt carries its output for judging."""
    child = subprocess.Popen(
        command,
        cwd=directory,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = child.communicate(timeout=timeout)
    except BaseException as exc:
        finished = child.poll()
        stdout, stderr = _kill_group(child)
        if isinstance(exc, subprocess.TimeoutExpired):
            if finished not in (None, 0):
                # A late failure beats the timeout.
                return subprocess.CompletedProcess(command, finished, stdout, stderr)
            raise subprocess.TimeoutExpired(command, timeout, output=stdout, stderr=stderr) from exc
        raise
    return subprocess.CompletedProcess(command, child.returncode, stdout, stderr)


def _kill_group(child) -> tuple[bytes, bytes]:
    from support.process_state import group_running

    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    # Reap and drain: communicate returns every byte read before and after the timeout.
    stdout, stderr = child.communicate()
    # A killed member whose parent is gone may stay a zombie under a PID 1 that never reaps
    # (act's job container); it has ended. A member that still runs has survived.
    if not group_running(child.pid):
        return stdout or b"", stderr or b""
    raise ChildInfrastructureError(f"infrastructure: process group {child.pid} survived its kill")


def complete_output(stdout: bytes | None) -> bool:
    """A child's whole answer: exactly one newline-terminated JSON line (T's image and M's
    frame alike). Anything shorter is an incomplete attempt."""
    if not stdout or not stdout.endswith(b"\n"):
        return False
    lines = [line for line in stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        return False
    try:
        json.loads(lines[0])
    except ValueError:
        return False
    return True


def watched_child(
    command, directory, env, *, layer: str, label: str, attempt=_attempt, clock=None, fresh=None
):
    """Run a child; retry once, exclusively, only after a first execution timeout that left an
    incomplete output. A timed-out attempt that already wrote its complete output is never
    retried: that output is returned (``returncode`` None, ``timed_out`` set) and judged by
    the caller like any other, so a complete red cannot be discarded. ``fresh(n)`` gives the
    n-th attempt its own (command, directory, env): a new scratch and nonce."""
    limit = LIMITS[layer]
    clock = clock or Clock()
    locks = Locks(clock, limit.lock)
    started = clock.now()
    attempts: list[str] = []
    for exclusive in (False, True):
        guard = locks.exclusive() if exclusive else locks.shared()
        number = len(attempts) + 1
        if fresh is not None:
            command, directory, env = fresh(number)
        try:
            with guard:
                begun = clock.now()
                try:
                    child = attempt(command, directory, env, limit.attempt)
                except subprocess.TimeoutExpired as timeout:
                    if complete_output(timeout.output):
                        EVENTS.append(
                            {
                                "label": label,
                                "attempt": number,
                                "outcome": "judged at timeout",
                                "seconds": round(clock.now() - begun, 1),
                            }
                        )
                        # No exit status: the output alone is judged.
                        kept = subprocess.CompletedProcess(
                            command, cast(int, None), timeout.output, timeout.stderr or b""
                        )
                        setattr(kept, "timed_out", True)  # noqa: B010
                        setattr(kept, "attempt", number)  # noqa: B010
                        return kept
                    attempts.append(f"attempt {number} timeout {limit.attempt:g} s")
                    EVENTS.append(
                        {
                            "label": label,
                            "attempt": number,
                            "outcome": "timeout",
                            "seconds": round(clock.now() - begun, 1),
                        }
                    )
                    continue
        except BaseException as exc:
            outcome = "terminal" if isinstance(exc, ChildInfrastructureError) else "outer alarm"
            EVENTS.append(
                {
                    "label": label,
                    "attempt": len(attempts) + 1,
                    "outcome": outcome,
                    "seconds": round(clock.now() - started, 1),
                }
            )
            raise
        EVENTS.append(
            {
                "label": label,
                "attempt": number,
                "outcome": "completed" if not attempts else "retry completed alone",
                "seconds": round(clock.now() - begun, 1),
            }
        )
        setattr(child, "attempt", number)  # noqa: B010
        return child
    EVENTS.append(
        {
            "label": label,
            "attempt": 2,
            "outcome": "terminal",
            "seconds": round(clock.now() - started, 1),
        }
    )
    raise ChildInfrastructureError(
        f"infrastructure: child exceeded {limit.attempt:g} s under load ({label}; "
        + "; ".join(attempts)
        + ")"
    )


# ---------------------------------------------------------------------------------------------
# Parent side: one plan per observer child, a validated frame, then the typed oracle.


def _child_env(scratch: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "TMPDIR": str(scratch),
        "PYTHONPATH": os.pathsep.join(map(str, (ROOT / "tests", ROOT))),
        "PYTHONHASHSEED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONTZPATH": "",
        "TZ": "UTC",
        "APP_ENV": "test",
        "HEALTHOS_TEST_BACKEND": "sqlite",
        "HEALTHOS_E3_RUN": _run_uid(),
    }


def observe(scopes: list[dict], scratch: Path, *, label: str, fault: str = "") -> dict:
    """Run one observer child over ``scopes`` and return its validated frame. Each attempt
    has its own scratch, nonce and plan; the frame is validated against its own plan."""
    plans: dict[int, dict] = {}

    def fresh(number: int):
        nonce = uuid.uuid4().hex
        plan = {"nonce": nonce, "scopes": scopes}
        if fault:
            plan["fault"] = fault
        directory = scratch / f"attempt-{number}"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"plan-{nonce}.json"
        path.write_text(json.dumps(plan))
        plans[number] = plan
        return (
            [sys.executable, "-B", "-m", MODULE, "--observe", str(path)],
            directory,
            _child_env(directory),
        )

    child = watched_child(None, scratch, None, layer="map", label=label, fresh=fresh)
    return validate_frame(child, plans[getattr(child, "attempt", 1)])


def validate_frame(child, plan: dict) -> dict:
    stderr = child.stderr.decode(errors="replace")
    # A complete frame kept from a timed-out attempt has no exit status: it is judged.
    if child.returncode != 0 and not getattr(child, "timed_out", False):
        raise MapError("exit", f"observer exit {child.returncode}\n{stderr[-4000:]}")
    text = child.stdout.decode()
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) != 1 or not text.endswith("\n"):
        raise MapError("frame", f"expected one complete frame, got {len(lines)} lines")
    try:
        frame = json.loads(lines[0], parse_constant=_refuse_constant)
    except ValueError as exc:
        raise MapError("frame", f"truncated or invalid frame: {exc}") from None
    keys = {"schema", "nonce", "plan", "revision", "modules", "scopes"}
    if not isinstance(frame, dict) or set(frame) != keys:
        raise MapError("frame", f"frame keys {sorted(frame) if isinstance(frame, dict) else frame}")
    if frame["schema"] != SCHEMA or frame["nonce"] != plan["nonce"]:
        raise MapError("frame", "schema or nonce")
    if frame["plan"] != plan or frame["revision"] != _stack_sha():
        raise MapError("frame", "plan or revision")
    if len(frame["scopes"]) != len(plan["scopes"]):
        raise MapError("frame", "scope count")
    for scope, asked in zip(frame["scopes"], plan["scopes"], strict=True):
        _validate_scope(scope, asked)
    return frame


def _validate_scope(scope: dict, asked: dict) -> None:
    if set(scope) != {"install", "rows", "targets", "required", "receipts", "image"}:
        raise MapError("frame", f"scope keys {sorted(scope)}")
    if scope["install"] != asked["install"] or scope["rows"] != asked["rows"]:
        raise MapError("frame", "scope identity")
    if list(scope["image"]) != asked["rows"]:
        raise MapError("inventory", f"observed rows {list(scope['image'])} != {asked['rows']}")
    for number in asked["rows"]:
        expected = list(MANIFEST[number].cases)
        if list(scope["image"][number]) != expected:
            raise MapError(
                "inventory", f"row {number} cases {list(scope['image'][number])} != {expected}"
            )
        for case, vector in scope["image"][number].items():
            fields = MANIFEST[number].cases[case].fields
            if not isinstance(vector, list) or len(vector) != len(fields):
                raise MapError("inventory", f"row {number} {case} has {vector!r} for {fields}")
    missing = sorted(set(scope["required"]) - set(scope["receipts"]))
    if scope["install"] is not None and (not scope["targets"] or missing):
        raise MapError("receipt", f"{scope['install']}: no hit on {missing or 'any target'}")


def _refuse_constant(name: str):
    raise ValueError(f"nonfinite number {name} in frame")


def evaluate(frame: dict) -> list[dict]:
    """Per scope: the bitmask of rows whose own old vectors the observation equals."""
    results = []
    for scope in frame["scopes"]:
        bits = {}
        for number, bundle in scope["image"].items():
            bits[number] = matches(number, bundle)
        results.append({"install": scope["install"], "bits": bits, "image": scope["image"]})
    return results


def require_clean(frame: dict) -> None:
    [scope] = frame["scopes"]
    assert scope["install"] is None
    for number, bundle in scope["image"].items():
        expected = MANIFEST[number].bundle(None)
        if wire(bundle) != wire(expected):
            raise MapError(
                "clean",
                f"row {number} clean differs at {_changed(expected, bundle)}: "
                f"{_diff(expected, bundle)}",
            )


def _diff(expected: dict, observed: dict) -> str:
    parts = []
    for path in _changed(expected, observed)[:6]:
        key = path.split("[")[0].split(":")[0]
        parts.append(f"{key}: expected {expected.get(key)} observed {observed.get(key)}")
    return "; ".join(parts)


def require_install(result: dict, owner: str, variant: str) -> None:
    """The install's own row equals its vector; every other observed row is not its failure."""
    for number, found in result["bits"].items():
        if number == owner:
            expected = MANIFEST[number].bundle(variant)
            if found != variant:
                raise MapError(
                    "own",
                    f"{result['install']} row {number} matched {found}; differs from {variant} at "
                    f"{_changed(expected, result['image'][number])}: "
                    f"{_diff(expected, result['image'][number])}",
                )
        elif found is not None:
            raise MapError("off-diagonal", f"{result['install']} also matched row {number} {found}")


def related(owner: str, install: str) -> list[str]:
    """The owner, every row sharing a patched module, and the owner's pair partner."""
    patched = INSTALL_MODULES.get(install, frozenset())
    rows = {owner}
    for number, entry in MANIFEST.items():
        if entry.modules & patched:
            rows.add(number)
    for left, right in PAIRS:
        if owner in (left, right):
            rows.update((left, right))
    return [number for number in ROWS if number in rows and number in MANIFEST]


# Modules each install patches, declared statically so the parent can choose related rows.
INSTALL_MODULES: dict[str, frozenset[str]] = {}


def declare(install: str, *modules: str) -> None:
    INSTALL_MODULES[install] = frozenset(modules)


# ---------------------------------------------------------------------------------------------
# Plugin: tests/conftest.py registers this module for every pytest run (the release gate and CI
# use no option); ``-p test_daily_determinism_site_map`` registers the same module once. Every
# hook acts on the E3 items (T, M and the PostgreSQL twin) only: other items keep their
# timeouts, order, reports and exit status, and a run without E3 items prints nothing.

PLUGIN = {"active": False, "restore": None}
E3_PATHS = (T_PATH, M_PATH, PG_PATH)


def _ours(nodeid: str) -> bool:
    return nodeid.split("::", 1)[0] in E3_PATHS


ITEM_LIMITS = {
    T_PATH: (
        ("test_daily_replay_bytes_by_rank_scan_seed", LIMITS["replay"].item),
        ("test_daily_replay_rejects_", LIMITS["corruption"].item),
    ),
    M_PATH: (("test_daily_determinism_site[", LIMITS["map"].item),),
    PG_PATH: (("test_pg_daily_replay_bytes_by_rank_scan_seed", LIMITS["postgres"].item),),
}


def pytest_configure(config):
    PLUGIN["active"] = True


def pytest_collection_modifyitems(config, items):
    for item in items:
        path = item.nodeid.split("::", 1)[0]
        for prefix, seconds in ITEM_LIMITS.get(path, ()):
            if item.name.startswith(prefix):
                item.add_marker(pytest.mark.timeout(seconds), append=False)
                marker = item.get_closest_marker("timeout")
                assert marker is not None and marker.args == (seconds,), (item.nodeid, marker)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    if not _ours(item.nodeid):
        return (yield)
    # No .env file is read while an E3 item (and the session fixtures it sets up) runs.
    restore = _disable_dotenv()
    EVENTS.clear()
    try:
        return (yield)
    finally:
        EVENTS.clear()
        restore()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    # Injected contract probes use scaled clocks; only real children enter the accounting.
    events = [dict(event) for event in EVENTS if event["label"] != "probe"]
    if events:
        report.user_properties.append(("e3_events", events))
    EVENTS.clear()
    return report


SUMMARY: dict[str, list] = {"events": [], "matrix": [], "nodes": [], "pg": []}
# The node IDs the run must report: the controller's own collection, or under xdist every
# worker's collection as the controller receives it (never what happens to be visible).
EXPECTED: set[str] = set()


def pytest_sessionstart(session):
    # Per session: an earlier session in this process (pytest.main) leaves nothing behind.
    EXPECTED.clear()
    for entries in SUMMARY.values():
        entries.clear()


def pytest_collection_finish(session):
    # The items this session selected, saved once collection (and every deselection) is
    # done: an item lost afterwards is still expected.
    EXPECTED.update(item.nodeid for item in session.items)


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_node_collection_finished(node, ids):
    EXPECTED.update(ids)


def _pg_needs_pair(node: str) -> bool:
    """A PostgreSQL replay item of the mixture with reversed load: its receipt carries the
    heap pair. Read from the node's own parameters, as the twin spells them."""
    return (
        node.startswith(PG_PATH + "::test_pg_daily_replay_bytes_by_rank_scan_seed[")
        and ("-mixture-" in node or "[mixture-" in node)
        and node.split("[", 1)[1].split("-")[2] == "True"
    )


def pytest_runtest_logreport(report):
    # Only E3 items, and items that ran an E3 child (the summary probe's own items).
    if not _ours(report.nodeid) and not any(
        name == "e3_events" for name, _ in report.user_properties
    ):
        return
    seen = {(entry[0], entry[1]) for entry in SUMMARY["nodes"]}
    key = (report.nodeid, report.when)
    if key in seen:
        return
    SUMMARY["nodes"].append((report.nodeid, report.when, report.outcome))
    for name, value in report.user_properties:
        if name == "e3_events":
            SUMMARY["events"].extend({**event, "node": report.nodeid} for event in value)
        elif name == "e3_matrix" and report.when == "call" and report.passed:
            SUMMARY["matrix"].append(value)
        elif name == "e3_pg" and report.when == "call" and report.passed:
            SUMMARY["pg"].append({**value, "node": report.nodeid})


def pytest_terminal_summary(terminalreporter):
    if not any(_ours(node) for node, _, _ in SUMMARY["nodes"]) and not SUMMARY["events"]:
        return
    write = terminalreporter.write_line
    events = SUMMARY["events"]
    counts = {
        outcome: sum(1 for event in events if event["outcome"] == outcome)
        for outcome in (
            "completed",
            "timeout",
            "retry completed alone",
            "terminal",
            "outer alarm",
            "judged at timeout",
        )
    }
    passed = {
        node for node, when, outcome in SUMMARY["nodes"] if when == "call" and outcome == "passed"
    }
    recovered = sum(
        1
        for event in events
        if event["outcome"] == "retry completed alone" and event["node"] in passed
    )
    write(
        "E3 children: "
        + ", ".join(f"{name} {count}" for name, count in counts.items())
        + f", recovered {recovered}"
    )
    for event in events:
        if event["outcome"] != "completed":
            status = event["outcome"]
            if status == "retry completed alone":
                # Recovery counts only once the item's payload and comparisons passed.
                status = "recovered" if event["node"] in passed else "retried, item failed"
            write(
                f"{event['label']} | attempt {event['attempt']} | {event['seconds']} s | {status}"
                f" | {event['node']}"
            )
    for receipt in SUMMARY["pg"]:
        line = (
            f"E3 PostgreSQL | {receipt['node'].split('::', 1)[1]} | server {receipt['server']}"
            f" | clones {receipt['clones']} | plans {receipt['plans']}"
        )
        if receipt["pair"]:
            line += (
                f" | control server {receipt['control_server']} | control clones"
                f" {receipt['control_clones']} | reversed {receipt['heap_lengths']}"
                f" | Garmin tail {receipt['garmin_tail']}"
            )
        write(line)
    if SUMMARY["matrix"]:
        diagonal = sum(1 for entry in SUMMARY["matrix"] if entry["mask"][entry["row"]] == "old")
        negatives = sum(
            1
            for entry in SUMMARY["matrix"]
            for number, bit in entry["mask"].items()
            if number != entry["row"] and bit is None
        )
        write(
            f"E3 matrix: {len(SUMMARY['matrix'])} rows, {diagonal} diagonal hits, "
            f"{negatives} explicit negatives"
        )


def completeness_problems(expected: set[str], nodes: list, matrix: list, pg: list) -> list[str]:
    """Every expected E3 node reported its phases; every passed site item its matrix receipt
    (all 23 when all 23 were expected); every passed PostgreSQL replay item its receipt,
    with the heap pair where its parameters require one."""
    ours = {node for node in expected if node.split("::", 1)[0] in (T_PATH, M_PATH, PG_PATH)}
    phases: dict[str, dict[str, str]] = {}
    for node, when, outcome in nodes:
        phases.setdefault(node, {})[when] = outcome
    problems = []
    for node in sorted(ours):
        seen = phases.get(node, {})
        if "setup" not in seen or "teardown" not in seen:
            problems.append(f"missing phase reports for {node}: {sorted(seen)}")
        elif seen["setup"] == "passed" and "call" not in seen:
            problems.append(f"missing call report for {node}")
    passed = {node for node in ours if phases.get(node, {}).get("call") == "passed"}
    sites = {node for node in ours if node.startswith(M_PATH + "::test_daily_determinism_site[")}
    rows = sorted(entry["row"] for entry in matrix)
    wanted = sorted(node.split("[", 1)[1].rstrip("]") for node in sites & passed)
    if len(sites) == len(ROWS):
        wanted = list(ROWS)
    if rows != wanted:
        problems.append(f"matrix receipts for {rows}, expected {wanted}")
    twins = {
        node
        for node in passed
        if node.startswith(PG_PATH + "::test_pg_daily_replay_bytes_by_rank_scan_seed[")
    }
    received = {receipt["node"]: receipt for receipt in pg}
    for node in sorted(twins):
        receipt = received.get(node)
        if receipt is None:
            problems.append(f"no PostgreSQL receipt for {node}")
        elif receipt["pair"] != _pg_needs_pair(node):
            problems.append(f"PostgreSQL receipt for {node} has pair={receipt['pair']}")
    return problems


def pytest_sessionfinish(session, exitstatus):
    # Collection only checks inventory and marks; a worker reports to its controller.
    if session.config.option.collectonly or hasattr(session.config, "workerinput"):
        return
    expected = set(EXPECTED) | {item.nodeid for item in getattr(session, "items", [])}
    problems = completeness_problems(expected, SUMMARY["nodes"], SUMMARY["matrix"], SUMMARY["pg"])
    if problems:
        # An existing nonzero status (an interruption, a usage error) is kept as it is.
        if session.exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        terminal = session.config.pluginmanager.get_plugin("terminalreporter")
        if terminal is not None:
            for problem in problems:
                terminal.write_line(f"E3 incomplete: {problem}", red=True)


# ---------------------------------------------------------------------------------------------
# Tests.


@pytest.mark.parametrize("number", ROWS)
def test_daily_determinism_site(number, tmp_path, record_property):
    """Clean equals C0 on all 23 rows; the row's old reducers hit exactly its own old vector."""
    assert PLUGIN["active"], "register the map: pytest -p test_daily_determinism_site_map"
    entry = MANIFEST[number]
    clean = observe(
        [{"install": None, "rows": list(ROWS)}], tmp_path / "clean", label=f"site {number} clean"
    )
    require_clean(clean)
    scopes = [{"install": number, "rows": list(ROWS)}]
    scopes += [{"install": name, "rows": related(number, name)} for name in entry.variants]
    historical = observe(scopes, tmp_path / "old", label=f"site {number} historical")
    results = evaluate(historical)
    record_property(
        "e3_matrix",
        {
            "row": number,
            "mask": results[0]["bits"],
            "receipts": historical["scopes"][0]["receipts"],
            "variants": {result["install"]: result["bits"] for result in results[1:]},
        },
    )
    require_install(results[0], number, "old")
    for result in results[1:]:
        require_install(result, number, result["install"])


# ---------------------------------------------------------------------------------------------
# Child observation helpers. Observers call product entry points and record ordered vectors;
# none of them asserts a value.


def _T():
    import test_daily_replay_determinism

    return test_daily_replay_determinism


def ratio(value) -> list[int] | None:
    from fractions import Fraction

    if value is None:
        return None
    value = Fraction(value)
    return [value.numerator, value.denominator]


def decimal_text(value) -> str | None:
    """Canonical fixed point: fractional trailing zeros stripped, zero is "0"."""
    from decimal import Decimal

    if value is None:
        return None
    text = format(Decimal(value), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def instant(value) -> str | None:
    if value is None:
        return None
    return _T()._instant(value)


def clause_shape(term) -> list:
    """A structural description of one ORDER BY term: columns, collation, null and direction
    operators and expression kinds; never SQL text."""
    from sqlalchemy.sql import elements, operators

    if hasattr(term, "__clause_element__"):
        term = term.__clause_element__()
    if isinstance(term, elements.UnaryExpression):
        modifier = term.modifier or term.operator
        names = {
            operators.nulls_last_op: "nulls_last",
            operators.nulls_first_op: "nulls_first",
            operators.desc_op: "desc",
            operators.asc_op: "asc",
        }
        return [names.get(cast(Any, modifier), str(modifier)), clause_shape(term.element)]
    if isinstance(term, elements.BinaryExpression) and term.operator is operators.collate:
        return ["collate", str(term.right.collation), clause_shape(term.left)]
    if isinstance(term, elements.CollationClause):
        return ["collation", term.collation]
    if isinstance(term, elements.Label):
        return clause_shape(term.element)
    if isinstance(term, elements.Grouping):
        return clause_shape(term.element)
    if isinstance(term, elements.ColumnClause):
        from sqlalchemy.sql.selectable import Alias, Subquery

        table = getattr(term, "table", None)
        if isinstance(table, (Alias, Subquery)):
            inner = getattr(table, "element", None)
            name = ["alias", getattr(inner, "name", type(inner).__name__)]
        else:
            name = getattr(table, "name", None)
        return ["column", name, term.name]
    if isinstance(term, elements.Case):
        return ["case", len(term.whens)]
    if hasattr(term, "name") and isinstance(getattr(term, "name", None), str):
        return [type(term).__name__, term.name]
    return [type(term).__name__]


@contextmanager
def trace_frames(match: Callable, record: Callable):
    """Observe frames whose code ``match`` accepts: ``record(frame, event, arg)`` per event."""

    def local(frame, event, arg):
        record(frame, event, arg)
        return local

    def tracer(frame, event, arg):
        return local if match(frame.f_code) else None

    previous = sys.gettrace()
    sys.settrace(tracer)
    try:
        yield
    finally:
        sys.settrace(previous)


def _codes_named(target, name: str) -> list:
    """The code objects of ``name`` reachable from a binding: through counted wrappers'
    closures to a clone or the live function."""
    found, seen, pending = [], set(), [target]
    while pending:
        item = pending.pop()
        if id(item) in seen or not callable(item):
            continue
        seen.add(id(item))
        code = getattr(item, "__code__", None)
        if code is not None and code.co_name == name:
            found.append(code)
        for cell in getattr(item, "__closure__", None) or ():
            pending.append(cell.cell_contents)
    return found


@contextmanager
def watch_lines(codes: list, record: Callable):
    """Per-line and return events of exactly these code objects (sys.monitoring): no cost
    anywhere else. ``record(frame, event)`` reads the monitored frame's locals."""
    monitoring = sys.monitoring
    tool = 4
    monitoring.use_tool_id(tool, "e3-observer")
    events = monitoring.events

    def line(code, number):
        record(sys._getframe(1), "line")

    def returned(code, offset, value):
        record(sys._getframe(1), "return")

    monitoring.register_callback(tool, events.LINE, line)
    monitoring.register_callback(tool, events.PY_RETURN, returned)
    for code in codes:
        monitoring.set_local_events(tool, code, events.LINE | events.PY_RETURN)
    try:
        yield
    finally:
        for code in codes:
            monitoring.set_local_events(tool, code, 0)
        monitoring.register_callback(tool, events.LINE, None)
        monitoring.register_callback(tool, events.PY_RETURN, None)
        monitoring.free_tool_id(tool)


@contextmanager
def capture_statements(session, method: str = "stream"):
    """Record the ORDER BY shape of every statement the session streams or executes."""
    shapes: list[list] = []
    original = getattr(session, method)
    own = method in vars(session)

    async def record(statement, *args, **kwargs):
        clauses = getattr(statement, "_order_by_clauses", ())
        shapes.append([clause_shape(term) for term in clauses])
        return await original(statement, *args, **kwargs)

    setattr(session, method, record)
    try:
        yield shapes
    finally:
        if own:
            setattr(session, method, original)
        else:
            delattr(session, method)


def public_sleep(pairs) -> tuple:
    """(estimate, timeline) folded by the accumulators the public reads use: the canonical
    chain's SleepEvidenceAccumulator (SleepAccumulator.add_measure of each sleep_measure, and
    SleepTimelineAccumulator.add with the point as tie-breaker and admission from the
    measure). The convenience wrappers sleep_estimate() and sleep_timeline() are outside
    the public chain."""
    from app.services.interpretation.canonical_sleep import SleepEvidenceAccumulator

    accumulator = SleepEvidenceAccumulator()
    for row, payload in pairs:
        accumulator.add(row, payload)
    return accumulator.result()


def datetime_at(civil):
    from datetime import UTC, datetime

    return datetime.combine(civil, datetime.min.time(), UTC)


def _utc():
    from zoneinfo import ZoneInfo

    return ZoneInfo("UTC")


_DAY_SPAN = __import__("datetime").timedelta(days=1)


def _A():
    from support import daily_replay_archive

    return daily_replay_archive


# ---------------------------------------------------------------------------------------------
# 01 · Apple stage order and binary64 uncovered tails (P/apple_sleep).

_STAGE_ORDER = [
    ["column", "sleep_sessions", "start_time"],
    ["column", "sleep_sessions", "end_time"],
    ["nulls_last", ["collate", "BINARY", ["case", 1]]],
    ["nulls_last", ["collate", "BINARY", ["column", "sleep_sessions", "device"]]],
    ["nulls_last", ["collate", "BINARY", ["case", 5]]],
    ["nulls_last", ["collate", "BINARY", ["column", "sleep_sessions", "source_record_id"]]],
    ["collate", "BINARY", ["column", "sleep_sessions", "google_data_point_id"]],
]
_STAGE_ORDER_OLD = [
    ["column", "sleep_sessions", "start_time"],
    ["column", "sleep_sessions", "id"],
]
_T1 = "sleep.b0e81ba33d4c64daadf4e9dbbf5ed004"
_T2 = "sleep.798a8e29a1a3dac27e20d0bbfb47bf31"
_TAIL1 = [
    ["core", "2026-09-29T01:00:00.000000Z", "2026-09-29T02:44:59.422000Z"],
    ["deep", "2026-09-29T01:00:00.000000Z", "2026-09-29T03:46:31.582000Z"],
    ["rem", "2026-09-29T01:00:00.000000Z", "2026-09-29T04:00:00.000000Z"],
]
_TAIL2 = [
    ["core", "2026-09-29T01:00:00.000000Z", "2026-09-29T02:00:00.001000Z"],
    ["deep", "2026-09-29T01:00:00.000000Z", "2026-09-29T05:00:00.005000Z"],
]
_TAIL_FIELDS = (
    "stage order",
    "consumed stage points",
    "session value",
    "day total",
    "role",
    "main key",
    "main by",
    "choice stale",
    "selected value",
    "stream value and observations",
)


def _tail(order, points, value, role, key):
    return (
        order,
        points,
        value,
        value,
        role,
        key,
        "rule" if role == "main" else None,
        False,
        value,
        [value, [value]],
    )


_T1_DRIFT = 10799.999999999998
_T2_DRIFT = 14400.005000000001
row(
    "01",
    modules=("app.services.providers.apple_sleep",),
    variants=("01/order", "01/float"),
    **{
        "tail1-forward": Case(
            _TAIL_FIELDS,
            _tail(_STAGE_ORDER, _TAIL1, 10800.0, "main", _T1),
            _tail(_STAGE_ORDER_OLD, _TAIL1, _T1_DRIFT, "additional", None),
            (
                ("01/order", _tail(_STAGE_ORDER_OLD, _TAIL1, 10800.0, "main", _T1)),
                ("01/float", _tail(_STAGE_ORDER, _TAIL1, _T1_DRIFT, "additional", None)),
            ),
        ),
        "tail1-reverse": Case(
            _TAIL_FIELDS,
            _tail(_STAGE_ORDER, _TAIL1, 10800.0, "main", _T1),
            _tail(_STAGE_ORDER_OLD, _TAIL1[::-1], 10800.0, "main", _T1),
            (
                ("01/order", _tail(_STAGE_ORDER_OLD, _TAIL1[::-1], 10800.0, "main", _T1)),
                ("01/float", _tail(_STAGE_ORDER, _TAIL1, _T1_DRIFT, "additional", None)),
            ),
        ),
        "tail2-forward": Case(
            _TAIL_FIELDS,
            _tail(_STAGE_ORDER, _TAIL2, 14400.005, "main", _T2),
            _tail(_STAGE_ORDER_OLD, _TAIL2, _T2_DRIFT, "main", _T2),
            (
                ("01/order", _tail(_STAGE_ORDER_OLD, _TAIL2, 14400.005, "main", _T2)),
                ("01/float", _tail(_STAGE_ORDER, _TAIL2, _T2_DRIFT, "main", _T2)),
            ),
        ),
        "tail2-reverse": Case(
            _TAIL_FIELDS,
            _tail(_STAGE_ORDER, _TAIL2, 14400.005, "main", _T2),
            _tail(_STAGE_ORDER_OLD, _TAIL2[::-1], 14400.005, "main", _T2),
            (
                ("01/order", _tail(_STAGE_ORDER_OLD, _TAIL2[::-1], 14400.005, "main", _T2)),
                ("01/float", _tail(_STAGE_ORDER, _TAIL2, _T2_DRIFT, "main", _T2)),
            ),
        ),
    },
)
for _name in ("01", "01/order", "01/float"):
    declare(_name, "app.services.providers.apple_sleep")


def _install_stage_order(kit: Kit) -> None:
    from app.models.health import SleepSession
    from app.services.providers import apple_sleep

    # Before the change, app/services/providers/apple_sleep.py:293, sleep_sessions:
    #     query.order_by(SleepSession.start_time, SleepSession.id)
    def make(original):
        def _stage_order(session):
            kit.hit("01.order")
            return (SleepSession.start_time, SleepSession.id)

        return _stage_order

    kit.substitute(apple_sleep, "_stage_order", make)
    kit.need("01.order")


def _install_float_tails(kit: Kit) -> None:
    from fractions import Fraction

    from app.services.providers import apple_sleep

    # Before the change, app/services/providers/apple_sleep.py:56-62, AppleSleep.add_stage:
    #     covered = max(start, self.asleep_until or start)
    #     self.seconds += max(0.0, (end - covered).total_seconds())
    # The float accumulator is kept exactly in micros as Fraction.from_float(seconds) * 10**6.
    def make(original):
        def add_stage(self, start, end, *, asleep):
            self.end = max(self.end, end)
            if asleep:
                kit.hit("01.float-tail")
                seconds = float(Fraction(self.micros) / 1_000_000)
                covered = max(start, self.asleep_until or start)
                seconds += max(0.0, (end - covered).total_seconds())
                self.micros = Fraction.from_float(seconds) * 1_000_000
                self.asleep_until = max(covered, end)

        return add_stage

    kit.substitute(apple_sleep.AppleSleep, "add_stage", make)
    kit.need("01.float-tail")

    # The day and session publish the old float seconds after the division.
    def seconds(original):
        def seconds(self):
            return float(Fraction(self.micros) / 1_000_000)

        return seconds

    kit.substitute(apple_sleep.AppleSleep, "seconds", seconds)
    kit.clone(
        apple_sleep,
        "_sleep_day",
        edits=(Splice("micros / 1000000", "float(micros / 1000000)", "01.publish", count=3),),
    )


@installer("01")
def _install_01(kit: Kit) -> None:
    _install_stage_order(kit)
    _install_float_tails(kit)


installer("01/order")(_install_stage_order)
installer("01/float")(_install_float_tails)


async def _tail_vector(fixture: str, reverse: bool) -> list:
    import time_machine
    from support import daily_replay_archive as A

    from app.services.dashboard_views.selected_build import selected_build_context
    from app.services.providers import apple_sleep
    from app.services.readers import ArchiveTrace

    T = _T()
    async with T._sqlite_sessions() as sessions:
        with time_machine.travel(A.SNAPSHOT, tick=False):
            await A.load_archive(
                sessions,
                A.invented(fixture),
                A.Replay(fixture, reverse_rank=reverse),
                choices=False,
            )
        async with sessions() as session:
            trace = ArchiveTrace()
            start = datetime_at(A.day(0))
            with capture_statements(session) as shapes:
                await apple_sleep.sleep_days(session, start, start + _DAY_SPAN, _utc(), trace=trace)
            [inputs] = trace.sleeps.values()
            [item] = inputs
            points = [
                [stage, instant(left), instant(right)] for left, right, stage, _ in item.fragments
            ]
            result = await selected_build_context(A.settings()).build(session, A.day(0), "UTC")
        sleep = result.sleep
        [picked] = sleep.sessions
        [stream] = [s for s in result.streams if s.metric == "sleep_seconds"]
        return [
            shapes[0],
            points,
            picked.value,
            sleep.total_seconds,
            picked.role,
            sleep.main_session_key,
            sleep.main_by,
            sleep.choice_stale,
            result.selected["sleep_seconds"].value,
            [stream.value, [obs.value for obs in stream.observations]],
        ]


@observer("01")
async def _observe_01() -> dict[str, list]:
    return {
        f"{fixture}-{'reverse' if reverse else 'forward'}": await _tail_vector(fixture, reverse)
        for fixture in ("tail1", "tail2")
        for reverse in (False, True)
    }


# ---------------------------------------------------------------------------------------------
# 02 · Apple group close/flush order (P/apple_sleep _sleep_day).
# Re-resolved at the end of the previous stage: recover_apple_sleep is still defined but no
# product path calls it; the selected sleep view takes the replay's own groups, which are
# _sleep_day's trace (selected_build._apple_inputs). One emission site remains, so the
# old install is the trace emission alone and the second field reads the replayed groups.

_TIE_ALPHA = [
    "Alpha",
    "2026-10-05T01:00:00.000000Z",
    "2026-10-05T04:00:00.000000Z",
    10800.0,
    [["core", "2026-10-05T01:00:00.000000Z", "2026-10-05T04:00:00.000000Z"]],
]
_TIE_BETA = [
    "Beta",
    "2026-10-05T01:00:00.000000Z",
    "2026-10-05T04:00:00.000000Z",
    10800.0,
    [
        ["core", "2026-10-05T01:00:00.000000Z", "2026-10-05T03:00:00.000000Z"],
        ["deep", "2026-10-05T03:00:00.000000Z", "2026-10-05T04:00:00.000000Z"],
    ],
]
_FLUSH_ALPHA = [
    "A",
    "2026-09-29T01:00:00.000000Z",
    "2026-09-29T01:00:01.000000Z",
    1.0,
    [["core", "2026-09-29T01:00:00.000000Z", "2026-09-29T01:00:01.000000Z"]],
]
_FLUSH_BETA = [
    "B",
    "2026-09-29T01:00:00.000000Z",
    "2026-09-29T01:00:02.000000Z",
    2.0,
    [["core", "2026-09-29T01:00:00.000000Z", "2026-09-29T01:00:02.000000Z"]],
]
_FLUSH_NEXT = [
    "B",
    "2026-09-29T03:00:00.000000Z",
    "2026-09-29T03:00:03.000000Z",
    3.0,
    [["core", "2026-09-29T03:00:00.000000Z", "2026-09-29T03:00:03.000000Z"]],
]
_ORDER_FIELDS = ("trace order", "replayed group order (the sleep view's)")
row(
    "02",
    modules=("app.services.providers.apple_sleep",),
    ties=Case(
        _ORDER_FIELDS,
        ([_TIE_ALPHA, _TIE_BETA], [_TIE_ALPHA, _TIE_BETA]),
        ([_TIE_BETA, _TIE_ALPHA], [_TIE_BETA, _TIE_ALPHA]),
    ),
    **{
        "stage-close-flush": Case(
            _ORDER_FIELDS,
            ([_FLUSH_ALPHA, _FLUSH_BETA, _FLUSH_NEXT], [_FLUSH_ALPHA, _FLUSH_BETA, _FLUSH_NEXT]),
            ([_FLUSH_BETA, _FLUSH_ALPHA, _FLUSH_NEXT], [_FLUSH_BETA, _FLUSH_ALPHA, _FLUSH_NEXT]),
        ),
    },
)
declare("02", "app.services.providers.apple_sleep")


def _emission_order(kit: Kit, branch: str):
    # Before the change, app/services/providers/apple_sleep.py:430 (trace) emitted groups in
    # close/flush order: a constant key keeps that order under the stable sort. (Its :341
    # twin in recover_apple_sleep has no product caller.)
    def _group_order(item):
        kit.hit(branch)
        return (True,)

    return _group_order


@installer("02")
def _install_02(kit: Kit) -> None:
    from app.services.providers import apple_sleep

    kit.clone(apple_sleep, "_sleep_day", inject={"_group_order": _emission_order(kit, "02.trace")})
    kit.need("02.trace")


def _apple_order(inputs) -> list:
    return [
        [
            item.identity[3],
            instant(item.start),
            instant(item.end),
            item.value,
            [[stage, instant(left), instant(right)] for left, right, stage, _ in item.fragments],
        ]
        for item in inputs
    ]


async def _replayed_apple(sessions, civil, settings) -> list:
    """The Apple groups the selected sleep view receives for ``civil``: since E1's closing
    round the replay's own, from its one paid fragment transfer (selected_build
    ``_apple_inputs`` → ``ReplayedWindow.apple_sleep`` → the sealed window's answer). No
    product path calls ``recover_apple_sleep`` any more."""
    from app.services.dashboard_views.selected_build import selected_build_context
    from app.services.interpretation import derived
    from app.services.interpretation.interpretation_series import (
        ScientificScope,
        scientific_range,
    )

    context = selected_build_context(settings)
    async with sessions.begin() as session:
        await derived.register_range(session, civil, civil, "UTC", context=context)
    await derived.build_range(sessions, civil, civil, "UTC", context=context)
    async with sessions() as session:
        answer = await scientific_range(
            session,
            civil,
            civil,
            "UTC",
            context=context,
            scope=ScientificScope(metrics=("sleep_seconds",), sleep_choice_inputs=True),
        )
    return [item for item in answer["apple_sleep"] if item.end.date() == civil]


async def _apple_orders(sessions, civil, settings) -> list:
    from app.core.providers import HEALTH_KIT
    from app.services.providers import apple_sleep
    from app.services.readers import ArchiveTrace

    start = datetime_at(civil)
    async with sessions() as session:
        trace = ArchiveTrace()
        await apple_sleep.sleep_days(session, start, start + _DAY_SPAN, _utc(), trace=trace)
    replayed = await _replayed_apple(sessions, civil, settings)
    return [_apple_order(trace.sleeps[civil, HEALTH_KIT]), _apple_order(replayed)]


@observer("02")
async def _observe_02() -> dict[str, list]:
    import time_machine
    from support import daily_replay_archive as A
    from support import daily_validity_sleep as V

    T = _T()
    result = {}
    async with T._sqlite_sessions() as sessions:
        with time_machine.travel(A.SNAPSHOT, tick=False):
            await A.load_archive(
                sessions,
                A.Archive({}, A._ties(), {}, (A.day(6),)),
                A.Replay("ties"),
                choices=False,
            )
        result["ties"] = await _apple_orders(sessions, A.day(6), A.settings())
    async with T._sqlite_sessions() as sessions:
        start, second = V.clock("01:00:00"), __import__("datetime").timedelta(seconds=1)
        hours = __import__("datetime").timedelta(hours=2)
        bounds = (
            ("alpha", "A", start, start + second),
            ("beta", "B", start, start + 2 * second),
            ("next", "B", start + hours, start + hours + 3 * second),
        )
        await V.add_projections(
            sessions,
            [
                V.projection(name, a, b, device=device, source_record_id=f"hae:{name}:core")
                for name, device, a, b in bounds
            ],
            False,
        )
        result["stage-close-flush"] = await _apple_orders(sessions, V.DAY, V.apple_settings())
    return result


# ---------------------------------------------------------------------------------------------
# 03 · Apple summary order (P/apple_sleep._sleep_summaries).

_SUMMARY_ORDER = [
    ["column", "sleep_sessions", "end_time"],
    ["nulls_last", ["desc", ["column", "apple_raw_records", "id"]]],
    ["column", "sleep_sessions", "start_time"],
    ["nulls_last", ["collate", "BINARY", ["column", "sleep_sessions", "source_record_id"]]],
    ["collate", "BINARY", ["column", "sleep_sessions", "google_data_point_id"]],
]
_SUMMARY_ORDER_OLD = [
    ["column", "sleep_sessions", "end_time"],
    ["desc", ["column", "apple_raw_records", "id"]],
]
_SUMMARY_ORDER_POINT = [_SUMMARY_ORDER[0], _SUMMARY_ORDER[1], _SUMMARY_ORDER[3], _SUMMARY_ORDER[4]]
_SUMMARY_FIELDS = ("summary statement order", "trace (K, value)", "replayed groups (K, value)")
_AB = [["a", 9.0], ["b", 8.0]]
_BA = _AB[::-1]
_ZA = [["z", 9.0], ["a", 8.0]]
_AZ = _ZA[::-1]


def _summary_case(insertion: str, clean_items, old_items, point_items):
    return Case(
        _SUMMARY_FIELDS,
        (_SUMMARY_ORDER, clean_items, clean_items),
        (_SUMMARY_ORDER_OLD, old_items, old_items),
        (("03/point", (_SUMMARY_ORDER_POINT, point_items, point_items)),),
    )


row(
    "03",
    modules=("app.services.providers.apple_sleep",),
    variants=("03/point",),
    **{
        # V.ORDER "summary": a[1,10)=9, b[2,10)=8, unbound hae:n:night, reverse insertion and
        # opposite UUID rank; both scan PRAGMAs.
        f"unbound-{insertion}-{scan}": _summary_case(
            insertion, _AB, _BA if insertion == "reverse" else _AB, _AB
        )
        for insertion in ("forward", "reverse")
        for scan in ("ordered", "reversed-scan")
    },
    **{
        # Start alone dropped: z[1,10)=9 before a[2,10)=8 only through the start term.
        "start-before-point": _summary_case("forward", _ZA, _AZ, _AZ),
        # Two bound Watch nights with the same end: only the latest raw record survives.
        "bound-latest-raw": Case(
            ("trace values", "replayed group values"),
            ([6000.0], [6000.0]),
            ([6000.0], [6000.0]),
        ),
    },
)
for _name in ("03", "03/point"):
    declare(_name, "app.services.providers.apple_sleep")


class _ForwardingSession:
    """Forward every operation to the session; only the checked statement is rewritten."""

    def __init__(self, session, rewrite):
        self._session, self._rewrite = session, rewrite

    def __getattr__(self, name):
        return getattr(self._session, name)

    def get_bind(self, *args, **kwargs):
        return self._session.get_bind(*args, **kwargs)

    async def stream(self, statement, *args, **kwargs):
        return await self._session.stream(self._rewrite(statement), *args, **kwargs)

    async def execute(self, statement, *args, **kwargs):
        return await self._session.execute(self._rewrite(statement), *args, **kwargs)


def _checked_order(statement, expected: list, branch: str, kit: Kit) -> tuple:
    clauses = tuple(statement._order_by_clauses)
    shapes = [clause_shape(term) for term in clauses]
    if shapes != expected:
        raise AnchorNotFound(
            f"anchor not found: {branch} order {shapes} != {expected} at {_stack_sha()}"
        )
    kit.hit(branch)
    return clauses


def _summaries_install(kit: Kit, branch: str, keep) -> None:
    from contextlib import aclosing

    from app.services.providers import apple_sleep

    def rewrite(statement):
        if not getattr(statement, "_order_by_clauses", ()):
            return statement
        clauses = _checked_order(statement, _SUMMARY_ORDER, branch, kit)
        return statement.order_by(None).order_by(*keep(clauses))

    def make(original):
        async def _sleep_summaries(session, stop, since, *, traced=False, admitted=None):
            proxy = _ForwardingSession(session, rewrite)
            async with aclosing(
                original(proxy, stop, since, traced=traced, admitted=admitted)
            ) as inner:
                async for item in inner:
                    yield item

        return _sleep_summaries

    kit.substitute(apple_sleep, "_sleep_summaries", make)
    kit.need(branch)


@installer("03")
def _install_03(kit: Kit) -> None:
    # Before the change, app/services/providers/apple_sleep.py:189, _sleep_summaries:
    #     query.order_by(SleepSession.end_time, AppleRawRecord.id.desc())
    _summaries_install(kit, "03.order", lambda c: (c[0], c[1].element))


@installer("03/point")
def _install_03_point(kit: Kit) -> None:
    # Neighbour: drop the start term only; end, raw descending, source and K stay.
    _summaries_install(kit, "03.point", lambda c: (c[0], c[1], c[3], c[4]))


async def _summary_vectors(sessions, civil, *, scan: bool, shapes_wanted=True) -> list:
    from sqlalchemy import select
    from support import daily_validity_sleep as V

    from app.core.providers import HEALTH_KIT
    from app.models.health import SleepSession
    from app.services.providers import apple_sleep
    from app.services.readers import ArchiveTrace

    start = datetime_at(civil)
    async with sessions() as session:
        await V.scans(session, scan)
        trace = ArchiveTrace()
        with capture_statements(session) as shapes:
            await apple_sleep.sleep_days(session, start, start + _DAY_SPAN, _utc(), trace=trace)
        points = {
            str(identifier): key
            for identifier, key in await session.execute(
                select(SleepSession.id, SleepSession.google_data_point_id)
            )
        }
    recovered = await _replayed_apple(sessions, civil, V.apple_settings())
    traced = trace.sleeps.get((civil, HEALTH_KIT), [])
    summary = [shape for shape in shapes if shape and shape[0] == _SUMMARY_ORDER[0]]

    def owned(items):
        return [[_projection_key(item, points), item.value] for item in items]

    vector: list = [owned(traced), owned(recovered)]
    if shapes_wanted:
        vector.insert(0, summary[-1] if summary else None)
    return vector


def _projection_key(item, points: dict) -> str:
    """The projection K behind one Apple summary witness (its point is the K itself)."""
    return item.identity[4]


@observer("03")
async def _observe_03() -> dict[str, list]:
    from datetime import timedelta

    from support import daily_validity_sleep as V

    T = _T()
    result = {}
    second = timedelta(seconds=1)
    for insertion in ("forward", "reverse"):
        for scan in ("ordered", "reversed-scan"):
            async with T._sqlite_sessions() as sessions:
                start = V.clock("01:00:00")
                end = start + 10 * second
                rows = [
                    V.projection(
                        "a", start + second, end, source_record_id="hae:n:night", duration_seconds=9
                    ),
                    V.projection(
                        "b",
                        start + 2 * second,
                        end,
                        source_record_id="hae:n:night",
                        duration_seconds=8,
                    ),
                ]
                await V.add_projections(sessions, rows, insertion == "reverse")
                result[f"unbound-{insertion}-{scan}"] = await _summary_vectors(
                    sessions, V.DAY, scan=scan == "reversed-scan"
                )
    async with T._sqlite_sessions() as sessions:
        start = V.MIDNIGHT
        end = start + 10 * second
        rows = [
            V.projection(
                "z", start + second, end, source_record_id="hae:n:night", duration_seconds=9
            ),
            V.projection(
                "a", start + 2 * second, end, source_record_id="hae:n:night", duration_seconds=8
            ),
        ]
        await V.add_projections(sessions, rows, False)
        result["start-before-point"] = await _summary_vectors(sessions, V.DAY, scan=False)
    async with T._sqlite_sessions() as sessions:
        from test_apple_readers import ingest

        nights = [
            V.night(V.clock("01:00:00"), V.clock("04:00:00"), totalSleep=9000),
            V.night(V.clock("02:00:00"), V.clock("04:00:00"), totalSleep=6000),
        ]
        for record in V.records(nights, "s"):
            await ingest(sessions, record)
        result["bound-latest-raw"] = await _summary_vectors(
            sessions, V.DAY, scan=False, shapes_wanted=False
        )
        result["bound-latest-raw"] = [
            [value for _, value in result["bound-latest-raw"][0]],
            [value for _, value in result["bound-latest-raw"][1]],
        ]
    return result


# ---------------------------------------------------------------------------------------------
# 04 · Apple night_total Decimal fold (P/apple_normalize_values.night_total, rows and reader).

_NIGHT_FIELDS = ("raw sum", "Q via prepare_record", "session", "role", "Inexact", "Rounded")
row(
    "04",
    modules=("app.services.providers.apple_normalize_values",),
    **{
        "one-part": Case(
            _NIGHT_FIELDS,
            ("10799.9994999999999999999999999", "10799.999", 10799.999, "additional", False, False),
            ("10799.9995", "10800", 10800.0, "main", True, True),
        ),
        "two-part": Case(
            _NIGHT_FIELDS,
            ("10799.9994999999999999999999999", "10799.999", 10799.999, "additional", False, False),
            ("10799.9995", "10800", 10800.0, "main", True, True),
        ),
        # Controls: precision 60 stays exact; an explicit total wins and caps to the span.
        # Precision 60 keeps the value exact. sleep_part returns a zero-padded coefficient
        # longer than 60 digits, so the old Decimal addition signals Rounded, not Inexact.
        "precision-60": Case(
            ("raw sum", "Inexact", "Rounded"),
            ("10799.9994999999999999999999999", False, False),
            ("10799.9994999999999999999999999", False, True),
        ),
        "explicit-total": Case(("raw sum", "session"), ("12600", 12000.0), ("12600", 12000.0)),
    },
)
declare("04", "app.services.providers.apple_normalize_values")


@installer("04")
def _install_04(kit: Kit) -> None:
    from app.services.providers import apple_normalize_values

    # Before the change, app/services/providers/apple_normalize_rows.py:247 and
    # apple_sleep.py:79-95:
    #     total = sum(known, Decimal(0)) if known else None
    kit.clone(
        apple_normalize_values,
        "night_total",
        edits=(
            Splice(
                "numeric.terminating_decimal(sum(map(Fraction, known), Fraction()))",
                "sum(known, Decimal(0))",
                "04.sum",
            ),
        ),
        inject={"Decimal": __import__("decimal").Decimal},
    )


_CORE = "10799.9994999999999999999999999"
_TWO_PARTS = {"core": "10799.9994999999999999999999998", "deep": "0.0000000000000000000000001"}


async def _night_vector(parts: dict, *, precision: int = 28, written: bool = True) -> list:
    import decimal

    from support import daily_validity_sleep as V
    from test_apple_readers import ingest

    from app.services.dashboard_views.selected_build import selected_build_context
    from app.services.providers import apple_normalize, apple_normalize_values

    with decimal.localcontext(decimal.Context(prec=precision)) as context:
        context.clear_flags()
        total = apple_normalize_values.night_total(parts, "s")
        inexact, rounded = (
            bool(context.flags[decimal.Inexact]),
            bool(context.flags[decimal.Rounded]),
        )
    if not written:
        return [decimal_text(total), inexact, rounded]
    [record] = V.records([V.night(V.clock("01:00:00"), V.clock("04:20:00"), **parts)])
    with decimal.localcontext(decimal.Context(prec=precision)):
        [(_, values)], _ = apple_normalize.prepare_record(record)
    T = _T()
    async with T._sqlite_sessions() as sessions:
        with decimal.localcontext(decimal.Context(prec=precision)):
            await ingest(sessions, record)
        async with sessions() as session:
            result = await selected_build_context(V.apple_settings()).build(session, V.DAY, "UTC")
    [picked] = result.sleep.sessions
    return [
        decimal_text(total),
        decimal_text(values["duration_seconds"]),
        picked.value,
        picked.role,
        inexact,
        rounded,
    ]


@observer("04")
async def _observe_04() -> dict[str, list]:
    explicit = await _night_vector({"totalSleep": "12600", "core": _CORE})
    return {
        "one-part": await _night_vector({"core": _CORE}),
        "two-part": await _night_vector(dict(_TWO_PARTS)),
        "precision-60": await _night_vector({"core": _CORE}, precision=60, written=False),
        "explicit-total": [explicit[0], explicit[2]],
    }


# ---------------------------------------------------------------------------------------------
# 05 · Apple sleep disjoint DP weights (P/apple_coverage DP as bound in P/apple_sleep).

row(
    "05",
    modules=("app.services.providers.apple_sleep", "app.services.providers.apple_coverage"),
    variants=("05/bisect",),
    # The DP's own return before any unit conversion: int micros now, binary64 seconds then
    # (traced and untraced day, in that order).
    disjoint=Case(
        ("session values", "day total", "DP returns"),
        ([0.002, 89.996, 0.002], 90.0, [90000000, 90000000]),
        ([0.002, 89.996, 0.002], 89.99999999999999, [89.99999999999999, 89.99999999999999]),
    ),
    touching=Case(("day total",), (5.0,), (5.0,), (("05/bisect", (3.0,)),)),
)
declare("05", "app.services.providers.apple_sleep", "app.services.providers.apple_coverage")
declare("05/bisect", "app.services.providers.apple_sleep", "app.services.providers.apple_coverage")
_APPLE_SLEEP_ONLY = {"app.services.providers.apple_sleep"}


@installer("05")
def _install_05(kit: Kit) -> None:
    from fractions import Fraction

    from app.services.providers import apple_sleep

    # Before the change, app/services/providers/apple_sleep.py:432 and apple_coverage.py:35:
    #     largest_disjoint_total((item.start, item.end, item.seconds) for item in items)
    # with best = [0.0]: the real DP over float second weights; its float result is kept
    # losslessly in micros and the day is published as float once.
    def make(original):
        def largest_disjoint_total(items, *, zero=0.0, chosen=None):
            kit.hit("05.seconds")
            seconds = original(
                ((start, end, weight / 1_000_000) for start, end, weight in items),
                zero=0.0,
                chosen=chosen,
            )
            return Fraction.from_float(seconds) * 1_000_000

        return largest_disjoint_total

    kit.substitute(apple_sleep, "largest_disjoint_total", make, scope=_APPLE_SLEEP_ONLY)
    kit.need("05.seconds")
    kit.clone(
        apple_sleep,
        "_sleep_day",
        edits=(Splice("micros / 1000000", "float(micros / 1000000)", "05.publish", count=3),),
    )


@installer("05/bisect")
def _install_05_bisect(kit: Kit) -> None:
    from bisect import bisect_left

    from app.services.providers import apple_sleep

    # Neighbour: touching endpoints treated as overlapping, bound only into apple_sleep.
    def counted_left(*args, **kwargs):
        kit.hit("05.bisect")
        return bisect_left(*args, **kwargs)

    kit.clone(
        apple_sleep,
        "largest_disjoint_total",
        inject={"bisect_right": counted_left},
        scope=_APPLE_SLEEP_ONLY,
    )
    kit.need("05.bisect")


@observer("05")
async def _observe_05() -> dict[str, list]:
    from datetime import timedelta
    from decimal import Decimal

    from support import daily_validity_sleep as V

    from app.core.providers import HEALTH_KIT
    from app.services.providers import apple_sleep
    from app.services.readers import ArchiveTrace

    T = _T()
    result = {}
    async with T._sqlite_sessions() as sessions:
        rows = [
            V.projection(
                str(i),
                V.MIDNIGHT + timedelta(minutes=5 * i),
                V.MIDNIGHT + timedelta(minutes=5 * i + 2),
                source_record_id=f"hae:{i}:night",
                duration_seconds=Decimal(value),
            )
            for i, value in enumerate(("0.002", "89.996", "0.002"))
        ]
        await V.add_projections(sessions, rows, False)
        returns: list = []

        def dp(code) -> bool:
            # The coverage module's DP itself, cloned or not; never a unit adapter.
            return code.co_name == "largest_disjoint_total" and code.co_filename.endswith(
                "apple_coverage.py"
            )

        def record(frame, event, arg):
            if event == "return":
                returns.append(arg)

        async with sessions() as session:
            trace = ArchiveTrace()
            with trace_frames(dp, record):
                await apple_sleep.sleep_days(session, V.MIDNIGHT, V.STOP, V.ZONE, trace=trace)
                days = await apple_sleep.sleep_days(session, V.MIDNIGHT, V.STOP, V.ZONE)
        result["disjoint"] = [
            [item.value for item in trace.sleeps[V.DAY, HEALTH_KIT]],
            days.get(V.DAY),
            returns,
        ]
    async with T._sqlite_sessions() as sessions:
        second = timedelta(seconds=1)
        rows = [
            V.projection(
                "t1",
                V.MIDNIGHT,
                V.MIDNIGHT + 3 * second,
                source_record_id="hae:t1:night",
                duration_seconds=3,
            ),
            V.projection(
                "t2",
                V.MIDNIGHT + 3 * second,
                V.MIDNIGHT + 5 * second,
                source_record_id="hae:t2:night",
                duration_seconds=2,
            ),
        ]
        await V.add_projections(sessions, rows, False)
        async with sessions() as session:
            days = await apple_sleep.sleep_days(session, V.MIDNIGHT, V.STOP, V.ZONE)
        result["touching"] = [days.get(V.DAY)]
    return result


# ---------------------------------------------------------------------------------------------
# 06 · Google sleep query order (I/google_daily_readers._sleep_query).

_RAW = ["alias", "raw_health_data"]
_GOOGLE_SLEEP_ORDER = [
    ["column", _RAW, "source_end_time"],
    ["nulls_last", ["column", _RAW, "source_start_time"]],
    ["collate", "BINARY", ["column", _RAW, "google_data_point_id"]],
    ["column", _RAW, "id"],
]
_GOOGLE_SLEEP_OLD = _GOOGLE_SLEEP_ORDER[:1]
_GOOGLE_SLEEP_POINT = [_GOOGLE_SLEEP_ORDER[0], *_GOOGLE_SLEEP_ORDER[2:]]
_GZ = [
    "synthetic/sleep/z",
    "synthetic/sleep/z",
    "2026-09-29T00:00:01.000000Z",
    "2026-09-29T00:00:10.000000Z",
    9.0,
]
_GA = [
    "synthetic/sleep/a",
    "synthetic/sleep/a",
    "2026-09-29T00:00:02.000000Z",
    "2026-09-29T00:00:10.000000Z",
    8.0,
]
_GOOGLE_FIELDS = ("sleep statement order", "trace (K, raw link K, start, end, value)", "day")
row(
    "06",
    modules=("app.services.interpretation.google_daily_readers",),
    variants=("06/point",),
    **{
        f"wake-index-{direction}": Case(
            _GOOGLE_FIELDS,
            (_GOOGLE_SLEEP_ORDER, [_GZ, _GA], 9.0),
            (_GOOGLE_SLEEP_OLD, [_GA, _GZ] if direction == "desc" else [_GZ, _GA], 9.0),
            (("06/point", (_GOOGLE_SLEEP_POINT, [_GA, _GZ], 9.0)),),
        )
        for direction in ("asc", "desc")
    },
)
for _name in ("06", "06/point"):
    declare(_name, "app.services.interpretation.google_daily_readers")


def _google_sleep_install(kit: Kit, branch: str, keep) -> None:
    from app.services.interpretation import google_daily_readers

    def make(original):
        def _sleep_query(window, sources, *, traced=False, session=None, paid_ids=None):
            statement = original(window, sources, traced=traced, session=session, paid_ids=paid_ids)
            clauses = _checked_order(statement, _GOOGLE_SLEEP_ORDER, branch, kit)
            return statement.order_by(None).order_by(*keep(clauses))

        return _sleep_query

    kit.substitute(google_daily_readers, "_sleep_query", make)
    kit.need(branch)


@installer("06")
def _install_06(kit: Kit) -> None:
    # Before the change, app/services/interpretation/google_daily_readers.py:175-204, _sleep_query:
    #     .order_by(sleep_raw.source_end_time)
    _google_sleep_install(kit, "06.order", lambda c: c[:1])


@installer("06/point")
def _install_06_point(kit: Kit) -> None:
    # Neighbour: start removed, K and raw ID kept.
    _google_sleep_install(kit, "06.point", lambda c: (c[0], c[2], c[3]))


@observer("06")
async def _observe_06() -> dict[str, list]:
    from datetime import timedelta

    from derived_records import sleep, store
    from sqlalchemy import select, text
    from support import daily_validity_sleep as V

    from app.models.state import RawHealthData
    from app.services.interpretation.google_daily_readers import read_sleep
    from app.services.readers import ArchiveTrace, DashboardSources

    T = _T()
    result = {}
    for direction in ("asc", "desc"):
        async with T._sqlite_sessions() as sessions:
            one, two, end = [V.MIDNIGHT + timedelta(seconds=n) for n in (1, 2, 10)]
            await store(sessions, "sleep", sleep("z", one, end), sleep("a", two, end))
            async with sessions() as session:
                await session.execute(
                    text(
                        "CREATE INDEX test_sleep_wake ON raw_health_data "
                        f"(data_type, source_end_time, source_start_time {direction.upper()})"
                    )
                )
                trace, reads = ArchiveTrace(), {}
                with (
                    capture_statements(session) as streamed,
                    capture_statements(session, "execute") as executed,
                ):
                    await read_sleep(session, V.WINDOW, V.ZONE, DashboardSources(), reads, trace)
                raw = {
                    str(identifier): key
                    for identifier, key in await session.execute(
                        select(RawHealthData.id, RawHealthData.google_data_point_id)
                    )
                }
            [listed] = trace.sleeps.values()
            order = [
                shape
                for shape in streamed + executed
                if shape and shape[0] == _GOOGLE_SLEEP_ORDER[0]
            ]
            result[f"wake-index-{direction}"] = [
                order[-1] if order else None,
                [
                    [
                        item.identity[0],
                        raw.get(item.identity[1]),
                        instant(item.start),
                        instant(item.end),
                        item.value,
                    ]
                    for item in listed
                ],
                reads["FITBIT"].days[V.DAY]["sleep_seconds"].value,
            ]
    return result


# ---------------------------------------------------------------------------------------------
# 07 · Garmin sleep query order (P/garmin_sleep_values._query).


def _garmin_item(key, source, start, value):
    return [key, source, f"2026-09-29T00:00:0{start}.000000Z", "2026-09-29T00:00:10.000000Z", value]


_VZ, _VA = _garmin_item("z", "sleep:z", 1, 9.0), _garmin_item("a", "sleep:a", 2, 8.0)
_EQ_A, _EQ_Z = _garmin_item("a", "sleep:a", 1, 9.0), _garmin_item("z", "sleep:z", 1, 8.0)
_SP_Z, _SP_A = _garmin_item("z", "sleep:a", 1, 9.0), _garmin_item("a", "sleep:z", 1, 8.0)
_GARMIN_FIELDS = ("trace (K, source, start, end, value)", "day")
row(
    "07",
    modules=("app.services.providers.garmin_sleep_values",),
    variants=("07/uuid",),
    forward=Case(_GARMIN_FIELDS, ([_VZ, _VA], 9.0), ([_VA, _VZ], 9.0)),
    reverse=Case(_GARMIN_FIELDS, ([_VZ, _VA], 9.0), ([_VZ, _VA], 9.0)),
    # DEMO, the B finding: sleep:p 8 s and sleep:q 9 s over the same [1 s, 10 s), reverse
    # rank (q holds UUID 1). Logical order p, q; the old (end, ID) order and the UUID
    # neighbour put q first. Day: the overlap's least fraction once, 8/9 x 9 s = 8.
    **{
        "demo-equal-interval": Case(
            _GARMIN_FIELDS,
            ([_garmin_item("p", "sleep:p", 1, 8.0), _garmin_item("q", "sleep:q", 1, 9.0)], 8.0),
            ([_garmin_item("q", "sleep:q", 1, 9.0), _garmin_item("p", "sleep:p", 1, 8.0)], 8.0),
            (
                (
                    "07/uuid",
                    (
                        [
                            _garmin_item("q", "sleep:q", 1, 9.0),
                            _garmin_item("p", "sleep:p", 1, 8.0),
                        ],
                        8.0,
                    ),
                ),
            ),
        )
    },
    **{
        "equal-starts": Case(
            _GARMIN_FIELDS,
            ([_EQ_A, _EQ_Z], 8.0),
            ([_EQ_Z, _EQ_A], 8.0),
            (("07/uuid", ([_EQ_Z, _EQ_A], 8.0)),),
        ),
        "source-not-point": Case(
            _GARMIN_FIELDS,
            ([_SP_Z, _SP_A], 8.0),
            ([_SP_A, _SP_Z], 8.0),
            (("07/uuid", ([_SP_A, _SP_Z], 8.0)),),
        ),
    },
)
for _name in ("07", "07/uuid"):
    declare(_name, "app.services.providers.garmin_sleep_values")


def _garmin_sleep_install(kit: Kit, branch: str, keep) -> None:
    from app.services.providers import garmin_sleep_values

    def make(original):
        def _query(start, stop, provider, *, traced=False, session=None, scope=None):
            arguments = {"traced": traced, "session": session}
            if scope is not None:
                arguments["scope"] = scope
            statement = original(start, stop, provider, **arguments)
            clauses = tuple(statement._order_by_clauses)
            shapes = [clause_shape(term) for term in clauses]
            # Every provider since the sort-order change: end, start, source, point, then the row
            # ID.
            if len(shapes) != 5 or [shapes[0][-1], shapes[1][-1], shapes[4][-1]] != [
                "end_time",
                "start_time",
                "id",
            ]:
                raise AnchorNotFound(f"anchor not found: 07 order {shapes} at {_stack_sha()}")
            kit.hit(branch)
            row = statement.column_descriptions[0]["entity"]
            return statement.order_by(None).order_by(*keep(clauses, row))

        return _query

    kit.substitute(garmin_sleep_values, "_query", make)
    kit.need(branch)


@installer("07")
def _install_07(kit: Kit) -> None:
    # Before the change, app/services/providers/garmin_sleep_values.py:48-113, _query, for every
    # provider (Garmin, and DEMO until the sort-order change): query.order_by(row.end_time, row.id)
    _garmin_sleep_install(kit, "07.order", lambda c, row: (c[0], row.id))


@installer("07/uuid")
def _install_07_uuid(kit: Kit) -> None:
    # Neighbour: start kept, then the UUID instead of source and K.
    _garmin_sleep_install(kit, "07.uuid", lambda c, row: (c[0], c[1], row.id))


@observer("07")
async def _observe_07() -> dict[str, list]:
    from contextlib import aclosing
    from datetime import timedelta

    from support import daily_validity_sleep as V

    from app.services.providers import garmin_sleep_values
    from app.services.readers import ArchiveTrace

    T = _T()
    second = timedelta(seconds=1)
    fixtures = {
        "forward": ((("z", "sleep:z", 1, 9), ("a", "sleep:a", 2, 8)), False, "GARMIN"),
        "reverse": ((("z", "sleep:z", 1, 9), ("a", "sleep:a", 2, 8)), True, "GARMIN"),
        "demo-equal-interval": ((("p", "sleep:p", 1, 8), ("q", "sleep:q", 1, 9)), True, "DEMO"),
        "equal-starts": ((("z", "sleep:z", 1, 8), ("a", "sleep:a", 1, 9)), True, "GARMIN"),
        "source-not-point": ((("z", "sleep:a", 1, 9), ("a", "sleep:z", 1, 8)), False, "GARMIN"),
    }
    result = {}
    for name, (rows, reverse, provider) in fixtures.items():
        async with T._sqlite_sessions() as sessions:
            await V.add_projections(
                sessions,
                [
                    V.projection(
                        key,
                        V.MIDNIGHT + start * second,
                        V.MIDNIGHT + 10 * second,
                        provider=provider,
                        source_record_id=source,
                        duration_seconds=value,
                        awake_seconds=0,
                    )
                    for key, source, start, value in rows
                ],
                reverse,
            )
            async with sessions() as session:
                trace = ArchiveTrace()
                async with aclosing(
                    garmin_sleep_values.iter_sleep_days(
                        session, V.MIDNIGHT, V.STOP, V.ZONE, provider, trace=trace
                    )
                ) as days:
                    totals = dict([item async for item in days])
            [listed] = trace.sleeps.values()
            result[name] = [
                [
                    [
                        item.identity[2],
                        item.identity[1],
                        instant(item.start),
                        instant(item.end),
                        item.value,
                    ]
                    for item in listed
                ],
                totals.get(V.DAY),
            ]
    return result


# ---------------------------------------------------------------------------------------------
# 08 · Sleep parser Decimal arithmetic (L = app/parsers/sleep).

_MINUTES = "0.123456789012345678901234567891"
_MIN_EXACT = "7.40740734074074073407407407346"
_MIN_OLD = "7.407407340740740734074074073"
_AWAKE_EXACT = "1.0000000000000000000000000008"
_ERROR = ["numeric_overflow:sleep_estimate"]
_ELAPSED_EXACT = "9467020800.000001"
_ELAPSED_OLD = "9467020800.000002"
_PARSER_VARIANTS = ("08/minutes", "08/labels", "08/subtract", "08/elapsed")


def _parser_case(fields, clean, old, **variants):
    """Unlisted isolated installs leave the case at its clean vector."""
    return Case(
        fields, clean, old, tuple((f"08/{name}", value) for name, value in variants.items())
    )


row(
    "08",
    modules=("app.parsers.sleep",),
    variants=_PARSER_VARIANTS,
    minutes=_parser_case(
        ("direct at 60", "direct at 28", "stagesSummary deep at 60", "stagesSummary deep at 28"),
        (_MIN_EXACT,) * 4,
        (_MIN_OLD,) * 4,
        minutes=(_MIN_OLD,) * 4,
        labels=(_MIN_EXACT, _MIN_EXACT, _MIN_OLD, _MIN_OLD),
    ),
    **{
        "awake-forward": _parser_case(
            ("awake total", "estimate"),
            (_AWAKE_EXACT, None),
            ("1", 0.0),
            labels=("1", 0.0),
            subtract=(_AWAKE_EXACT, -8e-28),
        ),
        "awake-reverse": _parser_case(
            ("awake total", "estimate"),
            (_AWAKE_EXACT, None),
            ("1.000000000000000000000000001", -1e-27),
            labels=("1.000000000000000000000000001", None),
            subtract=(_AWAKE_EXACT, -8e-28),
        ),
        "cancel-awake": _parser_case(
            ("seconds", "period", "assumptions"),
            (None, None, _ERROR),
            ("0", "1", []),
            subtract=("0", "1", []),
        ),
        "cancel-wake": _parser_case(
            ("seconds", "period", "assumptions"),
            (None, None, _ERROR),
            ("0", "1", []),
            subtract=("0", "1", []),
        ),
        "elapsed": _parser_case(
            ("period", "timed deep total"),
            (_ELAPSED_EXACT, _ELAPSED_EXACT),
            (_ELAPSED_OLD, _ELAPSED_OLD),
            elapsed=(_ELAPSED_OLD, _ELAPSED_OLD),
        ),
    },
)
for _name in ("08", *_PARSER_VARIANTS):
    declare(_name, "app.parsers.sleep")

_BOUNDED = """
with localcontext(Context()) as context:
    context.traps[Underflow] = True
    {}
"""


def _bounded_names() -> dict:
    from decimal import Context, Underflow, localcontext

    return {"Context": Context, "Underflow": Underflow, "localcontext": localcontext}


@installer("08/minutes")
def _install_08_minutes(kit: Kit) -> None:
    from app.parsers import sleep

    # Before the change, app/parsers/sleep.py:35-67, sleep_minutes_seconds:
    #     with localcontext(Context()) as context: context.traps[Underflow] = True
    #         _finite_seconds(nonnegative_sleep_duration(minutes) * 60)
    kit.clone(
        sleep,
        "sleep_minutes_seconds",
        edits=(
            Splice(
                "seconds = numeric.terminating_decimal("
                "Fraction(nonnegative_sleep_duration(minutes)) * 60)",
                _BOUNDED.format("seconds = nonnegative_sleep_duration(minutes) * 60"),
                "08.minutes",
                kind="stmt",
            ),
        ),
        inject=_bounded_names(),
    )


@installer("08/labels")
def _install_08_labels(kit: Kit) -> None:
    from app.parsers import sleep

    # Before the change, app/parsers/sleep.py:90-112, sleep_stages.add:
    #     with localcontext(Context()) as context: ...
    #         total = totals.get(name, Decimal(0)) + duration
    kit.clone(
        sleep,
        "sleep_stages",
        edits=(
            Splice(
                "total = numeric.terminating_decimal(Fraction(previous) + Fraction(duration))",
                _BOUNDED.format("total = previous + duration"),
                "08.labels",
                kind="stmt",
            ),
        ),
        inject=_bounded_names(),
    )


@installer("08/subtract")
def _install_08_subtract(kit: Kit) -> None:
    from app.parsers import sleep

    # Before the change, app/parsers/sleep.py:124-157, sleep_asleep_seconds:
    #     asleep = _finite_seconds(period - awake - restless) in the bounded context
    kit.clone(
        sleep,
        "sleep_asleep_seconds",
        edits=(
            Splice(
                "remainder = Fraction(period) - "
                "Fraction(finite_sleep_seconds(awake or Decimal(0)))",
                _BOUNDED.format(
                    "asleep = finite_sleep_seconds(period - finite_sleep_seconds(awake or "
                    "Decimal(0)) - finite_sleep_seconds(restless or Decimal(0)))"
                ),
                "08.subtract",
                kind="stmt",
            ),
            Splice(
                "remainder -= Fraction(finite_sleep_seconds(restless or Decimal(0)))",
                "",
                "08.subtract-restless",
                kind="stmt",
            ),
            Splice(
                "asleep = finite_sleep_seconds("
                "nonnegative_sleep_duration(numeric.terminating_decimal(remainder)))",
                "",
                "08.subtract-publish",
                kind="stmt",
            ),
        ),
        inject=_bounded_names(),
    )


@installer("08/elapsed")
def _install_08_elapsed(kit: Kit) -> None:
    from decimal import Decimal

    from app.parsers import sleep

    # Before the change, app/parsers/sleep.py:124-157: Decimal(str((end - start).total_seconds()))
    def make(original):
        def _elapsed_seconds(start, end):
            kit.hit("08.elapsed")
            return Decimal(str((end - start).total_seconds()))

        return _elapsed_seconds

    kit.substitute(sleep, "_elapsed_seconds", make)
    kit.need("08.elapsed")


@installer("08")
def _install_08(kit: Kit) -> None:
    for name in _PARSER_VARIANTS:
        INSTALLERS[name](kit)


@observer("08")
async def _observe_08() -> dict[str, list]:
    import decimal
    from datetime import UTC, datetime, timedelta

    from support import daily_validity_sleep as V

    from app.parsers import sleep as parser

    def at_precision(precision, function, *args):
        with decimal.localcontext(decimal.Context(prec=precision)):
            return function(*args)

    summary = {"summary": {"stagesSummary": [{"type": "deep", "minutes": _MINUTES}]}}
    minutes = [
        decimal_text(at_precision(60, parser.sleep_minutes_seconds, _MINUTES)),
        decimal_text(at_precision(28, parser.sleep_minutes_seconds, _MINUTES)),
        decimal_text(at_precision(60, parser.sleep_stages, summary)["deep"]),
        decimal_text(at_precision(28, parser.sleep_stages, summary)["deep"]),
    ]
    row_ = V.projection("parser", V.MIDNIGHT, V.MIDNIGHT + timedelta(seconds=1))
    result: dict[str, list] = {"minutes": minutes}
    for name, values in (
        ("awake-forward", ("1s", "4e-28s", "4e-28s")),
        ("awake-reverse", ("4e-28s", "4e-28s", "1s")),
    ):
        stages = [{"stage": "awake", "duration": value} for value in values]
        awake = parser.sleep_stages({"stages": stages})["awake"]
        estimate, _ = public_sleep([(row_, {"stages": stages})])
        result[name] = [decimal_text(awake), estimate.seconds]
    for name, label in (("cancel-awake", "awake"), ("cancel-wake", "wake")):
        payload = {
            "stages": [
                {"stage": label, "duration": "1e-29s"},
                {"stage": "restless", "duration": "1s"},
            ]
        }
        measured = parser.sleep_asleep_seconds(
            payload, V.MIDNIGHT, V.MIDNIGHT + timedelta(seconds=1)
        )
        result[name] = [
            decimal_text(measured.seconds),
            decimal_text(measured.period),
            list(measured.assumptions),
        ]
    start = datetime(2026, 9, 29, tzinfo=UTC)
    end = datetime(2326, 9, 29, 0, 0, 0, 1, tzinfo=UTC)
    period, _ = parser.sleep_period_seconds({}, start, end)
    deep = parser.sleep_stages(
        {"stages": [{"stage": "deep", "startTime": start.isoformat(), "endTime": end.isoformat()}]}
    )["deep"]
    result["elapsed"] = [decimal_text(period), decimal_text(deep)]
    return result


# ---------------------------------------------------------------------------------------------
# 09 · Sleep estimate ratio, sweep and singleton reconstruction (I/sleep_estimate, C, Google
# and Garmin traces, I/canonical_sleep).

_D = 10799.999999999998  # binary64 16601.0 * (10800.0 / 16601.0)
_F = 0.19999999999999998  # binary64 0.3 - 0.1
_S = 0.30000000000000004  # binary64 0.1 * 1.0 + 0.2 * 1.0
_ESTIMATE_VARIANTS = (
    "09/ratio",
    "09/fold",
    "09/normalized",
    "09/canonical",
    "09/google",
    "09/garmin",
    "09/conflict",
)


def _estimate_case(fields, clean, old, **variants):
    return Case(
        fields, clean, old, tuple((f"09/{name}", value) for name, value in variants.items())
    )


_G_FIELDS = (
    "canonical observation",
    "canonical day",
    "trace session",
    "trace day",
    "same-wake loser observation",
)
row(
    "09",
    modules=(
        "app.services.interpretation.sleep_estimate",
        "app.services.interpretation.canonical_daily",
        "app.services.interpretation.canonical_sleep",
        "app.services.interpretation.google_daily_readers",
        "app.services.providers.garmin_sleep_values",
    ),
    variants=_ESTIMATE_VARIANTS,
    **{
        "google-boundary": _estimate_case(
            _G_FIELDS,
            (10800.0, 10800.0, 10800.0, 10800.0, 7200.0),
            (_D, _D, _D, _D, 7200.0),
            ratio=(10800.0, _D, 10800.0, _D, 7200.0),
            fold=(10800.0, _D, 10800.0, _D, 7200.0),
            canonical=(_D, 10800.0, 10800.0, 10800.0, 7200.0),
            google=(10800.0, 10800.0, _D, 10800.0, 7200.0),
        ),
        "garmin-boundary": _estimate_case(
            ("trace session", "day"),
            (10800.0, 10800.0),
            (_D, _D),
            ratio=(10800.0, _D),
            fold=(10800.0, _D),
            garmin=(_D, 10800.0),
        ),
        "tenth": _estimate_case(
            ("trace session", "day"), (0.2, 0.2), (_F, _F), normalized=(_F, _F)
        ),
        "adjacent": _estimate_case(("day",), (0.3,), (_S,), fold=(_S,), normalized=(_S,)),
        "overlap-controls": _estimate_case(
            ("half/full", "zero/full"), (7200.0, 3600.0), (7200.0, 3600.0)
        ),
        "duplicate-span": _estimate_case(
            ("observations", "conflicting_session_totals"),
            ([10800.0, 10800.0], True),
            ([10800.0, 10800.0], False),
            conflict=([10800.0, 10800.0], False),
        ),
    },
)
for _name in ("09", *_ESTIMATE_VARIANTS):
    declare(
        _name,
        "app.services.interpretation.sleep_estimate",
        "app.services.interpretation.canonical_daily",
        "app.services.interpretation.canonical_sleep",
        "app.services.interpretation.google_daily_readers",
        "app.services.providers.garmin_sleep_values",
    )


@installer("09/ratio")
def _install_09_ratio(kit: Kit) -> None:
    from app.services.interpretation import sleep_estimate

    # Before the change, app/services/interpretation/sleep_estimate.py:48-112, SleepAccumulator.add:
    #     fraction = finite_scale(max(0, min(seconds, asleep)), 1.0, seconds)
    # The live legacy branch performs exactly that operation.
    def make(original):
        def add_measure(self, row, measure, *, legacy=False):
            kit.hit("09.ratio")
            return original(self, row, measure, legacy=True)

        return add_measure

    kit.substitute(sleep_estimate.SleepAccumulator, "add_measure", make)
    kit.need("09.ratio")


@installer("09/fold")
def _install_09_fold(kit: Kit) -> None:
    from dataclasses import replace
    from fractions import Fraction

    from app.services.interpretation import sleep_estimate

    # Before the change, sleep_estimate.py, sleep_estimate: total += (right - left).total_seconds()
    # * fraction
    # The live legacy fold; its float result is carried losslessly as exact_seconds.
    def make(original):
        def result(self, *, legacy=False):
            kit.hit("09.fold")
            estimate = original(self, legacy=True)
            exact = Fraction.from_float(estimate.seconds) if estimate.seconds is not None else None
            return replace(estimate, exact_seconds=exact)

        return result

    kit.substitute(sleep_estimate.SleepAccumulator, "result", make)
    kit.need("09.fold")


@installer("09/normalized")
def _install_09_normalized(kit: Kit) -> None:
    from app.services.interpretation import sleep_estimate

    # Before the change, sleep_estimate.py: the normalized columns subtracted in binary64.
    def make(original):
        def _normalized_measure(row, elapsed):
            kit.hit("09.normalized")
            return sleep_estimate._legacy_normalized_measure(row, float(elapsed))

        return _normalized_measure

    kit.substitute(sleep_estimate, "_normalized_measure", make)
    kit.need("09.normalized")


def _legacy_singleton(measure, row):
    """The historical one-session estimate of an admitted measure, as an exact envelope."""
    from dataclasses import replace
    from fractions import Fraction

    from app.services.interpretation.sleep_estimate import SleepAccumulator

    single = SleepAccumulator()
    single.add_measure(row, measure, legacy=True)
    estimate = single.result(legacy=True)
    if estimate.seconds is None:
        return measure
    return replace(measure, seconds=Fraction.from_float(estimate.seconds))


def _singleton_wrapper(kit: Kit, branch: str, originals: dict):
    from app.services.interpretation.sleep_estimate import sleep_measure as live_measure

    def sleep_measure(row, payload, *, legacy=False, retain_facts=False):
        measure = live_measure(row, payload, legacy=legacy, retain_facts=retain_facts)
        if measure.seconds is None:
            return measure
        kit.hit(branch)
        old = _legacy_singleton(measure, row)
        originals[id(row)] = measure  # saved after the singleton, consumed once
        return old

    return sleep_measure


@installer("09/canonical")
def _install_09_canonical(kit: Kit) -> None:
    from app.services.interpretation import canonical_daily, canonical_sleep

    # Before the change, app/services/interpretation/canonical_daily.py:335-363:
    #     estimate = sleep_estimate([(item, payload)]); observation value estimate.seconds
    originals: dict[int, Any] = {}
    kit.clone(
        canonical_daily,
        "_sleep_observation",
        inject={"sleep_measure": _singleton_wrapper(kit, "09.canonical", originals)},
    )

    def make(original):
        def add(self, row, payload, *, measure=None):
            measure = originals.pop(id(row), measure)
            return original(self, row, payload, measure=measure)

        return add

    kit.substitute(canonical_sleep.SleepEvidenceAccumulator, "add", make)
    kit.need("09.canonical")


@installer("09/google")
def _install_09_google(kit: Kit) -> None:
    from app.services.interpretation import google_daily_readers
    from app.services.interpretation.sleep_estimate import SleepAccumulator

    # Before the change, app/services/interpretation/google_daily_readers.py:242-267: the traced
    # session
    # value was a one-session sleep_estimate; the day sweep keeps the original measure.
    originals: dict[int, Any] = {}

    class DayAccumulator(SleepAccumulator):
        def add_measure(self, row, measure, *, legacy=False):
            return super().add_measure(row, originals.pop(id(row), measure), legacy=legacy)

    kit.clone(
        google_daily_readers,
        "_sleep_days",
        inject={
            "sleep_measure": _singleton_wrapper(kit, "09.google", originals),
            "SleepAccumulator": DayAccumulator,
        },
    )
    kit.need("09.google")


@installer("09/garmin")
def _install_09_garmin(kit: Kit) -> None:
    from app.core.providers import GARMIN
    from app.services.interpretation.sleep_estimate import sleep_measure
    from app.services.providers import garmin_sleep_values

    # Before the change, app/services/providers/garmin_sleep_values.py:97-123:
    #     accumulator.add(row, None); estimate = accumulator.result()
    def make(original):
        def _session_input(row, origin, *, measure=None):
            if row.provider == GARMIN:
                measure = measure if measure is not None else sleep_measure(row, None)
                if measure.seconds is not None:
                    kit.hit("09.garmin")
                    measure = _legacy_singleton(measure, row)
            return original(row, origin, measure=measure)

        return _session_input

    kit.substitute(garmin_sleep_values, "_session_input", make)
    kit.need("09.garmin")


@installer("09/conflict")
def _install_09_conflict(kit: Kit) -> None:
    from app.core.daily_validity import publish_ratio
    from app.services.interpretation import canonical_sleep

    # Before the change, canonical_daily.py:510-517: duplicate spans compared by published
    # estimates.
    def make(original):
        def add(self, row, payload, *, measure=None):
            measure = measure or canonical_sleep.sleep_measure(row, payload)
            self.estimate.add_measure(row, measure)
            self.timeline.add(
                row,
                payload,
                tie_breaker=row.google_data_point_id,
                admitted=measure.seconds is not None,
            )
            if measure.seconds is None:
                return
            kit.hit("09.conflict")
            published = publish_ratio(measure.seconds)
            span = row.start_time, row.end_time
            if self.totals_by_span.setdefault(span, published) != published:
                self.conflicting_totals = True

        return add

    kit.substitute(canonical_sleep.SleepEvidenceAccumulator, "add", make)
    kit.need("09.conflict")


@installer("09")
def _install_09(kit: Kit) -> None:
    for name in (
        "09/conflict",
        "09/ratio",
        "09/fold",
        "09/normalized",
        "09/canonical",
        "09/google",
        "09/garmin",
    ):
        INSTALLERS[name](kit)


@observer("09")
async def _observe_09() -> dict[str, list]:
    from contextlib import aclosing
    from datetime import timedelta
    from decimal import Decimal

    import time_machine
    from derived_records import sleep, store
    from support import daily_replay_archive as A
    from support import daily_validity_sleep as V

    from app.services.interpretation.canonical_daily import canonical_day
    from app.services.interpretation.google_daily_readers import read_sleep
    from app.services.providers import garmin_readers, garmin_sleep_values
    from app.services.readers import ArchiveTrace, DashboardSources, daily_window

    T = _T()
    result = {}
    archive = A.invented("mixture")
    points = [
        p
        for p in archive.google["sleep"]
        if p["sleep"]["interval"]["endTime"].startswith(str(A.day(1)))
    ]
    async with T._sqlite_sessions() as sessions:
        with time_machine.travel(A.SNAPSHOT, tick=False):
            await A.load_archive(
                sessions,
                A.Archive({"sleep": points}, [], {}, (A.day(1),)),
                A.Replay("sleep"),
                choices=False,
            )
        async with sessions() as session:
            card = await canonical_day(session, A.day(1), "UTC")
            trace, reads = ArchiveTrace(), {}
            await read_sleep(
                session,
                daily_window(A.day(1), 1, _utc()),
                _utc(),
                DashboardSources(),
                reads,
                trace,
            )
        streams = {
            row["source_metadata"]["platform"]: row
            for row in card["streams"]
            if row["metric"] == "sleep_seconds"
        }
        [fitbit] = trace.sleeps[A.day(1), "FITBIT"]
        result["google-boundary"] = [
            streams["FITBIT"]["observations"][0]["value"],
            streams["FITBIT"]["value"],
            fitbit.value,
            reads["FITBIT"].days[A.day(1)]["sleep_seconds"].value,
            streams["HEALTH_KIT"]["observations"][0]["value"],
        ]
    async with T._sqlite_sessions() as sessions:
        garmin = {kind: [value] for kind, value in A._garmin(2).items()}
        with time_machine.travel(A.SNAPSHOT, tick=False):
            await A.load_archive(
                sessions,
                A.Archive({}, [], garmin, (A.day(2),)),
                A.Replay("garmin"),
                choices=False,
            )
        async with sessions() as session:
            trace = ArchiveTrace()
            days = await garmin_readers.read_daily_values(
                session,
                A.day(2),
                A.day(2),
                _utc(),
                garmin_readers.DailyReading(("sleep_seconds",), "GARMIN", trace),
            )
        [item] = trace.sleeps[A.day(2), "GARMIN"]
        result["garmin-boundary"] = [item.value, days[A.day(2)]["sleep_seconds"]]

    async def garmin_sessions(rows):
        async with T._sqlite_sessions() as sessions:
            await V.add_projections(sessions, rows, False)
            async with sessions() as session:
                trace = ArchiveTrace()
                async with aclosing(
                    garmin_sleep_values.iter_sleep_days(
                        session, V.MIDNIGHT, V.STOP, V.ZONE, trace=trace
                    )
                ) as days:
                    totals = dict([item async for item in days])
        return [item.value for items in trace.sleeps.values() for item in items], totals

    start = V.clock("01:00:00")
    values, totals = await garmin_sessions(
        [
            V.projection(
                "tenth",
                start,
                start + timedelta(seconds=1),
                provider="GARMIN",
                source_record_id="sleep:tenth",
                duration_seconds=Decimal("0.300"),
                awake_seconds=Decimal("0.100"),
            )
        ]
    )
    result["tenth"] = [values[0], totals.get(V.DAY)]
    tenth, third = timedelta(milliseconds=100), timedelta(milliseconds=300)
    _, totals = await garmin_sessions(
        [
            V.projection(
                "s1",
                start,
                start + tenth,
                provider="GARMIN",
                source_record_id="sleep:s1",
                duration_seconds=Decimal("0.1"),
                awake_seconds=Decimal(0),
            ),
            V.projection(
                "s2",
                start + tenth,
                start + third,
                provider="GARMIN",
                source_record_id="sleep:s2",
                duration_seconds=Decimal("0.2"),
                awake_seconds=Decimal(0),
            ),
        ]
    )
    result["adjacent"] = [totals.get(V.DAY)]
    middle, end, late = (V.clock(value) for value in ("02:00:00", "03:00:00", "04:00:00"))
    half, full = V.projection("half", start, end), V.projection("full", middle, late)
    result["overlap-controls"] = [
        public_sleep([(half, {"summary": {"minutesAsleep": minutes}}), (full, {})])[0].seconds
        for minutes in (60, 0)
    ]
    async with T._sqlite_sessions() as sessions:
        await store(
            sessions,
            "sleep",
            sleep("p", start, V.clock("05:00:00"), summary={"minutesAsleep": "180"}),
            sleep(
                "q",
                start,
                V.clock("05:00:00"),
                summary={"minutesAsleep": "179.999999999999999999999999"},
            ),
        )
        async with sessions() as session:
            card = await canonical_day(session, V.DAY, "UTC")
        [stream] = [row for row in card["streams"] if row["metric"] == "sleep_seconds"]
        result["duplicate-span"] = [
            [obs["value"] for obs in stream["observations"]],
            "conflicting_session_totals" in stream["uncertainties"],
        ]
    return result


# ---------------------------------------------------------------------------------------------
# 10 · Sleep roles: tie order and main threshold (D/sleep_sessions).

_ALPHA_WINS = [["Alpha"], ["z"], "rule", False]
_BETA_WINS = [["Beta"], ["a"], "rule", False]
_BELOW = [10800.0, "additional", None, None]
_PROMOTED = [10800.0, "main", "rule", True]
row(
    "10",
    modules=("app.services.dashboard_views.sleep_sessions",),
    variants=("10/tie", "10/threshold", "10/key"),
    **{
        "equal-rank": Case(
            ("AB winner", "BA winner"),
            (_ALPHA_WINS, _ALPHA_WINS),
            (_BETA_WINS, _BETA_WINS),
            (("10/tie", (_BETA_WINS, _BETA_WINS)), ("10/key", (_ALPHA_WINS, _BETA_WINS))),
        ),
        "threshold": Case(
            ("below (value, role, main by, main key is own)", "exact"),
            (_BELOW, _PROMOTED),
            (_PROMOTED, _PROMOTED),
            (("10/threshold", (_PROMOTED, _PROMOTED)),),
        ),
    },
)
for _name in ("10", "10/tie", "10/threshold", "10/key"):
    declare(_name, "app.services.dashboard_views.sleep_sessions")
_TIE_SORT = (
    "sorted(ranked, key=lambda item: (item.key, item.method, item.start, item.end, item.identity))"
)


@installer("10/tie")
def _install_10_tie(kit: Kit) -> None:
    from app.services.dashboard_views import sleep_sessions

    # Before the change, app/services/dashboard_views/sleep_sessions.py:160:
    #     ordered = sorted(ranked, key=lambda item: (item.key, item.evidence_ids))
    kit.clone(
        sleep_sessions,
        "assign_roles",
        edits=(
            Splice(
                _TIE_SORT,
                "sorted(ranked, key=lambda item: (item.key, item.evidence_ids))",
                "10.tie",
            ),
        ),
    )


@installer("10/key")
def _install_10_key(kit: Kit) -> None:
    from app.services.dashboard_views import sleep_sessions

    # Neighbour: the session key alone, input order otherwise.
    kit.clone(
        sleep_sessions,
        "assign_roles",
        edits=(Splice(_TIE_SORT, "sorted(ranked, key=lambda item: item.key)", "10.key"),),
    )


@installer("10/threshold")
def _install_10_threshold(kit: Kit) -> None:
    from app.core.timeutil import as_utc
    from app.services.dashboard_views import sleep_sessions

    # Before the change, sleep_sessions.py:137-140, _main_rank:
    #     measure = item.asleep if item.asleep is not None else duration (float seconds)
    def make(original):
        def _main_rank(item):
            kit.hit("10.threshold")
            duration = sleep_sessions.elapsed(item)
            measure = item.asleep if item.asleep is not None else duration
            return item.asleep is not None, measure, duration, as_utc(item.end)

        return _main_rank

    kit.substitute(sleep_sessions, "_main_rank", make)
    kit.need("10.threshold")


@installer("10")
def _install_10(kit: Kit) -> None:
    _install_10_threshold(kit)  # before the clone copies the module globals
    _install_10_tie(kit)


@observer("10")
async def _observe_10() -> dict[str, list]:
    from dataclasses import replace
    from datetime import timedelta

    from support import daily_validity_sleep as V

    from app.services.dashboard_views import sleep_sessions

    alpha = sleep_sessions.SleepItem(
        "same",
        "APPLE",
        "HEALTH_KIT",
        V.MIDNIGHT,
        V.MIDNIGHT + timedelta(hours=3),
        10800.0,
        (),
        "fixture",
        ("z",),
        identity=("Alpha",),
    )
    beta = replace(alpha, evidence_ids=("a",), identity=("Beta",))
    winners = []
    for items in ((alpha, beta), (beta, alpha)):
        roles = sleep_sessions.assign_roles(items, None)
        main = roles.main
        winners.append(
            None
            if main is None
            else [list(main.identity), list(main.evidence_ids), roles.main_by, roles.choice_stale]
        )
    # The threshold items are fixed inputs, independent of how row 09 produces a session's
    # exact seconds: one below 3 h by 6e-23 s with its published float 10800.0, one exact.
    from fractions import Fraction

    rows = []
    for name, exact in (
        ("below", Fraction("10799.99999999999999999999994")),
        ("exact", Fraction(10800)),
    ):
        item = sleep_sessions.SleepItem(
            name,
            "GOOGLE",
            "FITBIT",
            V.clock("01:00:00"),
            V.clock("05:00:00"),
            10800.0,
            (),
            "google/sleep/estimate/1",
            (name,),
            exact_seconds=exact,
            identity=(name,),
        )
        roles = sleep_sessions.assign_roles((item,), None)
        main = roles.main
        rows.append(
            [
                item.asleep,
                "main" if main is item else "additional",
                roles.main_by,
                None if main is None else main.key == item.key,
            ]
        )
    return {"equal-rank": winners, "threshold": rows}


# ---------------------------------------------------------------------------------------------
# 11 · Sleep timeline arithmetic, detail order and C._finish_sleep (I/sleep_timeline, C).

_X, _Y = 0.3, 0.30000000000000004
_E = 5.551115123125783e-17  # binary64 0.30000000000000004 - 0.3
_E2 = 4.4408920985006264e-17  # exact 0.30000000000000004 - 3/10, published once
_TIMELINE_VARIANTS = ("11/timeline", "11/supplied", "11/detail", "11/canonical")


def _cell(left: str, right: str, state: str) -> list:
    return [f"2026-09-29T00:00:{left}Z", f"2026-09-29T00:00:{right}Z", state]


_SPLIT_CELLS = [_cell("00.000000", "00.100000", "known"), _cell("00.100000", "00.300000", "known")]
# Each gap session carries one whole timed Deep stage, so its cells are published.
_GAP_CELLS = [
    _cell("00.000000", "01.000000", "known"),
    _cell("01.000000", "01.100000", "between_sessions"),
    _cell("01.100000", "02.000000", "known"),
    _cell("02.000000", "02.200000", "between_sessions"),
    _cell("02.200000", "03.000000", "known"),
]


def _timeline_case(fields, clean, old, **variants):
    return Case(
        fields, clean, old, tuple((f"11/{name}", value) for name, value in variants.items())
    )


row(
    "11",
    modules=(
        "app.services.interpretation.sleep_timeline",
        "app.services.interpretation.canonical_daily",
    ),
    variants=_TIMELINE_VARIANTS,
    **{
        "deep-split": _timeline_case(
            ("deep", "known", "covered", "interval total", "deep difference", "cells"),
            (_X, _X, _X, _X, 0.0, _SPLIT_CELLS),
            (_Y, _Y, _Y, _X, _E, _SPLIT_CELLS),
            timeline=(_Y, _Y, _Y, _X, _E2, _SPLIT_CELLS),
        ),
        "deep-rem-conflict": _timeline_case(
            ("conflict", "stage overlap", "covered", "known"),
            (_X, _X, _X, 0),
            (_Y, _Y, _Y, 0),
            timeline=(_Y, _Y, _Y, 0),
        ),
        "adjacent-unknown": _timeline_case(
            ("unknown", "covered", "session total"),
            (_X, _X, _X),
            (_Y, _Y, _Y),
            timeline=(_Y, _Y, _Y),
        ),
        "session-overlap": _timeline_case(("session overlap",), (_X,), (_Y,), timeline=(_Y,)),
        "gaps": _timeline_case(
            ("between sessions", "cells"),
            (_X, _GAP_CELLS),
            (_Y, _GAP_CELLS),
            timeline=(_Y, _GAP_CELLS),
        ),
        "supplied-tiny": _timeline_case(
            ("timed deep", "deep difference"),
            (_X, -1e-17),
            (_X, 0.0),
            supplied=(_X, 0.0),
            timeline=(_X, -2.1102230246251565e-17),
        ),
        "wake-awake": _timeline_case(
            ("awake difference",), (0.0,), (0.0,), supplied=(-_E,), timeline=(_E2,)
        ),
        "detail-order": _timeline_case(
            ("deep totals in session order",),
            ([2.0, 10.0],),
            ([10.0, 2.0],),
            detail=([10.0, 2.0],),
        ),
        "canonical-stages": _timeline_case(
            ("timed asleep", "estimate minus timed"),
            (_X, 0.0),
            (_Y, -_E),
            canonical=(_Y, -_E),
        ),
        "canonical-subtract": _timeline_case(
            ("estimate", "timed asleep", "estimate minus timed"),
            (_X, 0.1, 0.2),
            (_X, 0.1, 0.19999999999999998),
            canonical=(_X, 0.1, 0.19999999999999998),
        ),
    },
)
for _name in ("11", *_TIMELINE_VARIANTS):
    declare(
        _name,
        "app.services.interpretation.sleep_timeline",
        "app.services.interpretation.canonical_daily",
    )


@installer("11/timeline")
def _install_11_timeline(kit: Kit) -> None:
    from fractions import Fraction

    from app.services.interpretation import sleep_timeline

    # Before the change, app/services/interpretation/sleep_timeline.py:63-112, _sweep and
    # _finish_timeline:
    #     duration = (right - left).total_seconds(); counters and totals float +=;
    #     "interval_seconds": (end - start).total_seconds(); published without division.
    # The supplied difference keeps its exact operation on the float timed total.
    # Callees first: each clone copies the module globals it sees at installation.
    kit.clone(
        sleep_timeline,
        "_session_evidence",
        edits=(
            Splice("microseconds(end - start)", "(end - start).total_seconds()", "11.interval"),
        ),
    )
    kit.clone(
        sleep_timeline,
        "_publish_detail",
        edits=(Splice("", "", "11.detail-publish", kind="unscale"),),
    )
    kit.clone(
        sleep_timeline,
        "_sweep",
        edits=(
            Splice(
                "duration = microseconds(right - left)",
                "duration = (right - left).total_seconds()",
                "11.cell",
                kind="stmt",
            ),
            Splice(
                "unknown = conflict = covered = overlap = session_overlap = gaps = 0",
                "unknown = conflict = covered = overlap = session_overlap = gaps = 0.0",
                "11.counters",
                kind="stmt",
            ),
            Splice(
                "cells, totals = ([], defaultdict(int))",
                "cells, totals = ([], defaultdict(float))",
                "11.totals",
                kind="stmt",
            ),
        ),
    )
    kit.clone(
        sleep_timeline,
        "_finish_timeline",
        edits=(
            Splice("", "", "11.publish", kind="unscale", count=9),
            Splice(
                "_stage_difference(totals.get(label, 0), values)",
                "_stage_difference(Fraction.from_float(float(totals.get(label, 0))) * 1000000, "
                "values)",
                "11.units",
            ),
        ),
        inject={"Fraction": Fraction},
    )


@installer("11/supplied")
def _install_11_supplied(kit: Kit) -> None:
    from fractions import Fraction

    from app.services.interpretation import sleep_timeline
    from app.services.shared import finite_difference, finite_number
    from app.services.shared.finite_math import finite_sum

    # Before the change, sleep_timeline.py: total = finite_sum(values) if None not in values else
    # None
    #     difference = finite_difference(totals.get(label, 0), total)
    def make(original):
        def _stage_difference(micros, values):
            kit.hit("11.supplied")
            if None in values:
                return None
            total = finite_sum(cast(list[float], [finite_number(value) for value in values]))
            if total is None:
                return None
            return finite_difference(float(Fraction(micros) / 1_000_000), total)

        return _stage_difference

    kit.substitute(sleep_timeline, "_stage_difference", make)
    kit.need("11.supplied")


@installer("11/detail")
def _install_11_detail(kit: Kit) -> None:
    from app.services.interpretation import sleep_timeline
    from app.services.shared import finite_number

    # Before the change, sleep_timeline.py: details.sort(key=lambda item: (item["start"],
    # item["end"],
    #     str(item["stage_totals_seconds"]))) over float totals.
    def make(original):
        def _detail_order(entry):
            kit.hit("11.detail")
            _, detail = entry
            totals = {
                label: finite_number(value) if value is not None else None
                for label, value in detail["stage_totals_seconds"].items()
            }
            return detail["start"], detail["end"], str(totals)

        return _detail_order

    kit.substitute(sleep_timeline, "_detail_order", make)
    kit.need("11.detail")


@installer("11/canonical")
def _install_11_canonical(kit: Kit) -> None:
    from app.services.interpretation import canonical_daily

    # Before the change, app/services/interpretation/canonical_daily.py:363-386, _finish_sleep:
    #     timed_asleep = sum(timed.get(stage, 0) for stage in ("asleep", "light", "deep", "rem"))
    #     estimate_minus_timed_asleep_seconds = estimate.seconds - timed_asleep
    kit.clone(
        canonical_daily,
        "_finish_sleep",
        edits=(
            Splice(
                "timed_asleep = None if cells is None else Fraction(sum((microseconds("
                "datetime.fromisoformat(cell['end']) - datetime.fromisoformat(cell['start'])) "
                "for cell in cells if cell['state'] == 'known' and cell['stages'][0] in "
                "{'asleep', 'light', 'deep', 'rem'})), 1000000)",
                "timed = timeline.get('timeline_stage_seconds')\n"
                "timed_asleep = sum((timed.get(stage, 0) for stage in "
                "('asleep', 'light', 'deep', 'rem'))) if timed is not None else None",
                "11.timed-sum",
                kind="stmt",
            ),
            Splice(
                "timeline.update(estimated_asleep_seconds=estimate.seconds, timed_asleep_seconds="
                "publish_ratio(timed_asleep) if timed_asleep is not None else None, "
                "estimate_minus_timed_asleep_seconds=publish_ratio(estimate.exact_seconds - "
                "timed_asleep) if estimate.exact_seconds is not None and timed_asleep is not "
                "None else None)",
                "timeline.update(estimated_asleep_seconds=estimate.seconds, "
                "timed_asleep_seconds=timed_asleep, estimate_minus_timed_asleep_seconds="
                "estimate.seconds - timed_asleep if estimate.seconds is not None and "
                "timed_asleep is not None else None)",
                "11.subtract",
                kind="stmt",
            ),
        ),
    )


@installer("11")
def _install_11(kit: Kit) -> None:
    # The timeline clones copy module globals, so their callees are installed first.
    for name in ("11/supplied", "11/detail", "11/canonical", "11/timeline"):
        INSTALLERS[name](kit)


@observer("11")
async def _observe_11() -> dict[str, list]:
    from datetime import datetime, timedelta

    from derived_records import sleep, store
    from support import daily_validity_sleep as V

    from app.services.interpretation.canonical_daily import canonical_day

    base = V.MIDNIGHT

    def at(seconds: float) -> datetime:
        return base + timedelta(microseconds=round(seconds * 1_000_000))

    def stage(label, left, right, **extra):
        return {
            "stage": label,
            "startTime": at(left).isoformat(),
            "endTime": at(right).isoformat(),
            **extra,
        }

    def session(name, left, right):
        return V.projection(name, at(left), at(right))

    def timeline(*pairs):
        return public_sleep(list(pairs))[1]

    def cells(result):
        return [
            [
                instant(datetime.fromisoformat(cell["start"])),
                instant(datetime.fromisoformat(cell["end"])),
                cell["state"],
            ]
            for cell in result["timeline"] or []
        ]

    result = {}
    split = timeline(
        (session("t", 0, 0.3), {"stages": [stage("deep", 0, 0.1), stage("deep", 0.1, 0.3)]})
    )
    result["deep-split"] = [
        split["timeline_stage_seconds"]["deep"],
        split["known_seconds"],
        split["covered_session_seconds"],
        split["session_total_seconds"],
        split["stage_total_differences_seconds"]["deep"],
        cells(split),
    ]
    conflict = timeline(
        (
            session("t", 0, 0.3),
            {"stages": [stage("deep", 0, 0.1), stage("deep", 0.1, 0.3), stage("rem", 0, 0.3)]},
        )
    )
    result["deep-rem-conflict"] = [
        conflict["conflict_seconds"],
        conflict["stage_overlap_seconds"],
        conflict["covered_session_seconds"],
        conflict["known_seconds"],
    ]
    adjacent = timeline((session("u", 0, 0.1), None), (session("v", 0.1, 0.3), None))
    result["adjacent-unknown"] = [
        adjacent["unknown_seconds"],
        adjacent["covered_session_seconds"],
        adjacent["session_total_seconds"],
    ]
    doubled = timeline(
        (session("u", 0, 0.1), None),
        (session("v", 0.1, 0.3), None),
        (session("u2", 0, 0.1), None),
        (session("v2", 0.1, 0.3), None),
    )
    result["session-overlap"] = [doubled["session_overlap_seconds"]]
    gaps = timeline(
        *(
            (session(name, left, right), {"stages": [stage("deep", left, right)]})
            for name, left, right in (("g1", 0, 1), ("g2", 1.1, 2), ("g3", 2.2, 3))
        )
    )
    result["gaps"] = [gaps["between_sessions_seconds"], cells(gaps)]
    tiny = timeline(
        (session("t", 0, 0.3), {"stages": [stage("deep", 0, 0.3, duration="0.30000000000000001s")]})
    )
    result["supplied-tiny"] = [
        tiny["timeline_stage_seconds"]["deep"],
        tiny["stage_total_differences_seconds"]["deep"],
    ]
    wake = timeline(
        (session("u", 0, 0.1), {"stages": [stage("wake", 0, 0.1, duration="0.1s")]}),
        (session("v", 0.1, 0.3), {"stages": [stage("awake", 0.1, 0.3, duration="0.2s")]}),
    )
    result["wake-awake"] = [wake["stage_total_differences_seconds"]["awake"]]
    detail = timeline(
        (session("z", 0, 12), {"stages": [stage("deep", 0, 2)]}),
        (session("a", 0, 12), {"stages": [stage("deep", 0, 10)]}),
    )
    result["detail-order"] = [[item["stage_totals_seconds"]["deep"] for item in detail["sessions"]]]
    T = _T()
    for name, record in (
        (
            "canonical-stages",
            sleep(
                "c",
                at(0),
                at(0.3),
                stages=[
                    {
                        "type": "deep",
                        "startTime": at(0).isoformat(),
                        "endTime": at(0.1).isoformat(),
                    },
                    {
                        "type": "light",
                        "startTime": at(0.1).isoformat(),
                        "endTime": at(0.3).isoformat(),
                    },
                ],
            ),
        ),
        (
            "canonical-subtract",
            sleep(
                "c",
                at(0),
                at(1),
                summary={"minutesAsleep": "0.005"},
                stages=[
                    {"type": "deep", "startTime": at(0).isoformat(), "endTime": at(0.1).isoformat()}
                ],
            ),
        ),
    ):
        async with T._sqlite_sessions() as sessions:
            await store(sessions, "sleep", record)
            async with sessions() as session_:
                card = await canonical_day(session_, V.DAY, "UTC")
        [stream] = [row for row in card["streams"] if row["metric"] == "sleep_seconds"]
        sleep_card = stream["sleep"]
        values = [
            sleep_card["timed_asleep_seconds"],
            sleep_card["estimate_minus_timed_asleep_seconds"],
        ]
        if name == "canonical-subtract":
            values.insert(0, sleep_card["estimated_asleep_seconds"])
        result[name] = values
    return result


# ---------------------------------------------------------------------------------------------
# 12 · Apple scalar sample order (P/apple_readers._samples).

row(
    "12",
    modules=("app.services.providers.apple_readers",),
    variants=("12/desc",),
    forward=Case(
        ("short window (id index, value)", "full window (id index, value)"),
        ([1, 61.0], [3, 63.0]),
        ([1, 61.0], [3, 63.0]),
        (("12/desc", ([2, 62.0], [3, 63.0])),),
    ),
    reverse=Case(
        ("short window (id index, value)", "full window (id index, value)"),
        ([1, 61.0], [3, 63.0]),
        ([2, 62.0], [3, 63.0]),
    ),
)
for _name in ("12", "12/desc"):
    declare(_name, "app.services.providers.apple_readers")


def _samples_install(kit: Kit, branch: str, order) -> None:
    from app.services.providers import apple_readers

    def make(original):
        async def _samples(session, model, column, span, *, evidence=None, ids=None):
            table = model.__tablename__
            expected = [
                ["column", table, "timestamp"],
                ["nulls_last", ["collate", "BINARY", ["column", table, "source_record_id"]]],
                ["collate", "BINARY", ["column", table, "google_data_point_id"]],
            ]

            def rewrite(statement):
                clauses = _checked_order(statement, expected, branch, kit)
                return statement.order_by(None).order_by(*order(clauses, model))

            proxy = _ForwardingSession(session, rewrite)
            return await original(proxy, model, column, span, evidence=evidence, ids=ids)

        return _samples

    kit.substitute(apple_readers, "_samples", make)
    kit.need(branch)


@installer("12")
def _install_12(kit: Kit) -> None:
    # Before the change, app/services/providers/apple_readers.py:70-109, _samples:
    #     .order_by(model.timestamp, model.source_record_id, model.id)
    _samples_install(kit, "12.order", lambda c, model: (c[0], model.source_record_id, model.id))


@installer("12/desc")
def _install_12_desc(kit: Kit) -> None:
    # Neighbour: the UUID in descending order after the source.
    _samples_install(kit, "12.desc", lambda c, model: (c[0], c[1], model.id.desc()))


def _ranked_index(witness: str, reverse: bool, count: int) -> int | None:
    from support.daily_determinism import ranked

    found = [index for index in range(count) if str(ranked(index, reverse)) in witness]
    return found[0] if len(found) == 1 else None


@observer("12")
async def _observe_12() -> dict[str, list]:
    from dataclasses import replace
    from datetime import timedelta

    from support.daily_determinism import ranked
    from test_apple_readers import DAY, ZONE, at

    from app.models.health import RestingHeartRate
    from app.services.providers import apple_readers
    from app.services.readers import ArchiveTrace, daily_window

    T = _T()
    result = {}
    for reverse in (False, True):
        async with T._sqlite_sessions() as sessions:
            first, later = at(7), at(8)
            values = (("0", first, 0), ("a", first, 61), ("b", first, 62), ("c", later, 63))
            async with sessions() as session, session.begin():
                for index, (mark, stamp, bpm) in enumerate(values):
                    session.add(
                        RestingHeartRate(
                            id=ranked(index, reverse),
                            provider="APPLE",
                            google_data_point_id=f"apple:legacy:{mark}",
                            source_record_id="legacy",
                            timestamp=stamp,
                            bpm=bpm,
                        )
                    )
            vector = []
            async with sessions() as session:
                short = replace(daily_window(DAY, 1, ZONE), stop=later)
                for window in (short, daily_window(DAY, 2, ZONE)):
                    trace = ArchiveTrace()
                    days, _ = await apple_readers.daily_values(
                        session, window, ZONE, ("resting_bpm",), trace=trace
                    )
                    [witness] = trace.scalars[DAY, "resting_bpm", "HEALTH_KIT"].ids
                    vector.append([_ranked_index(witness, reverse, 4), days[DAY]["resting_bpm"]])
            result["reverse" if reverse else "forward"] = vector
    del timedelta
    return result


# ---------------------------------------------------------------------------------------------
# 13 · Apple exact scalar means (P/apple_readers._scalar_days).

row(
    "13",
    modules=("app.services.providers.apple_readers",),
    variants=("13/hrv", "13/oxygen"),
    means=Case(
        ("HRV value", "HRV evidence", "oxygen value", "oxygen evidence", "previous day HRV"),
        (None, [], 97.0, [2, 3], 1.25),
        (0.001, [0, 1], 97.001, [2, 3], 1.25),
        (
            ("13/hrv", (0.001, [0, 1], 97.0, [2, 3], 1.25)),
            ("13/oxygen", (None, [], 97.001, [2, 3], 1.25)),
        ),
    ),
)
for _name in ("13", "13/hrv", "13/oxygen"):
    declare(_name, "app.services.providers.apple_readers")


def _scalar_days_install(kit: Kit, metrics: frozenset[str]) -> None:
    from app.services.providers import apple_readers
    from app.services.shared import finite_mean

    # Before the change, app/services/providers/apple_readers.py:188-215, _scalar_days:
    #     values[day].append(value)
    #     value = values_on_day[-1] if last else finite_mean(values_on_day); round(value, 3)
    clone = _recompiled(
        apple_readers._scalar_days,
        (
            Splice(
                "totals: dict[date, Fraction] = defaultdict(Fraction)",
                "totals = defaultdict(list)",
                "13.list",
                kind="stmt",
            ),
            Splice(
                "totals[day] = Fraction(value) if last else totals[day] + Fraction(value)",
                "totals[day].append(float(value))",
                "13.append",
                kind="stmt",
            ),
            Splice(
                "value = total if last else total / counts[day]",
                "value = total[-1] if last else finite_mean(total)",
                "13.mean",
                kind="stmt",
            ),
        ),
        {"finite_mean": finite_mean},
        kit,
    )

    def make(original):
        def _scalar_days(samples, zone, metric, days, evidence, trace):
            chosen = clone if metric in metrics else original
            return chosen(samples, zone, metric, days, evidence, trace)

        return _scalar_days

    kit.substitute(apple_readers, "_scalar_days", make)


installer("13")(lambda kit: _scalar_days_install(kit, frozenset({"hrv_ms", "spo2"})))
installer("13/hrv")(lambda kit: _scalar_days_install(kit, frozenset({"hrv_ms"})))
installer("13/oxygen")(lambda kit: _scalar_days_install(kit, frozenset({"spo2"})))


@observer("13")
async def _observe_13() -> dict[str, list]:
    from datetime import timedelta

    from support.daily_determinism import ranked
    from test_apple_readers import DAY, ZONE, at

    from app.models.health import HeartRateVariability, OxygenSaturation
    from app.services.providers import apple_readers
    from app.services.readers import ArchiveTrace, daily_window

    T = _T()
    first, later = at(7), at(8)
    previous = first - timedelta(days=1)
    values = (
        (HeartRateVariability, "a", first, {"metrics": {"sdnn_ms": 0.0004}}),
        (HeartRateVariability, "b", later, {"metrics": {"sdnn_ms": 0.0006}}),
        (OxygenSaturation, "a", first, {"spo2": "97.0004"}),
        (OxygenSaturation, "b", later, {"spo2": "97.0006"}),
        (HeartRateVariability, "c", previous, {"metrics": {"sdnn_ms": 1.25}}),
    )
    async with T._sqlite_sessions() as sessions:
        async with sessions() as session, session.begin():
            for index, (model, mark, stamp, fields) in enumerate(values):
                session.add(
                    model(
                        id=ranked(index, False),
                        provider="APPLE",
                        google_data_point_id=f"apple:legacy:{mark}",
                        source_record_id="legacy",
                        timestamp=stamp,
                        **fields,
                    )
                )
        async with sessions() as session:
            trace = ArchiveTrace()
            days, _ = await apple_readers.daily_values(
                session,
                daily_window(DAY, 2, ZONE),
                ZONE,
                ("resting_bpm", "hrv_ms", "spo2"),
                trace=trace,
            )

    def owners(metric):
        evidence = trace.scalars.get((DAY, metric, "HEALTH_KIT"))
        return [] if evidence is None else [_ranked_index(i, False, 5) for i in evidence.ids]

    today = days.get(DAY, {})
    return {
        "means": [
            today.get("hrv_ms"),
            owners("hrv_ms"),
            today.get("spo2"),
            owners("spo2"),
            days.get(previous.date(), {}).get("hrv_ms"),
        ]
    }


# ---------------------------------------------------------------------------------------------
# 14 · Garmin daily binding collision (P/garmin_daily_input.DailyBindings via garmin_steps and
# garmin_daily_values).

_AMBIGUOUS = "ValueError: Ambiguous Garmin daily binding"
_BINDING_FIELDS = ("publications", "outcome", "day value", "trace owner index")
_GARMIN_METRICS = ("resting_bpm", "steps", "hrv_ms", "spo2")
row(
    "14",
    modules=("app.services.providers.garmin_daily_input",),
    **{
        f"collision-{metric}-{rank}": Case(
            _BINDING_FIELDS,
            ([], _AMBIGUOUS, None, None),
            ([61.0, 62.0], "returned", 62.0, 1),
        )
        for metric in _GARMIN_METRICS
        for rank in ("forward", "reverse")
    },
    **{
        f"sole-{metric}-{rank}": Case(
            _BINDING_FIELDS, ([61.0], "returned", 61.0, 0), ([61.0], "returned", 61.0, 0)
        )
        for metric in ("resting_bpm", "steps")
        for rank in ("forward", "reverse")
    },
    **{
        f"missing-{metric}": Case(
            _BINDING_FIELDS, ([], "returned", None, None), ([], "returned", None, None)
        )
        for metric in ("resting_bpm", "steps")
    },
)
declare("14", "app.services.providers.garmin_daily_input")


@installer("14")
def _install_14(kit: Kit) -> None:
    from app.services.providers import garmin_daily_input

    # Before the change, app/services/providers/garmin_daily_values.py:124-199, scalar_values (and
    # the
    # step reader): every eligible row was published at once, so a later row overwrote it.
    def make(original):
        def add(self, binding):
            kit.hit("14.publish")
            return self._publish(binding)

        return add

    kit.substitute(garmin_daily_input.DailyBindings, "add", make)
    kit.need("14.publish")


async def _binding_vector(metric: str, state: str, reverse: bool) -> list:
    from datetime import timedelta

    from support.daily_determinism import ranked
    from test_apple_readers import DAY, ZONE, at

    from app.models.health import Steps
    from app.services.providers import garmin_daily_input, garmin_readers
    from app.services.readers import ArchiveTrace

    first, last = DAY - timedelta(days=1), DAY + timedelta(days=1)
    if metric == "steps":
        model, kind, value_field = Steps, "steps", "count"
        times = {"start_time": at(7), "end_time": at(8)}
    else:
        model, column, kind, _ = garmin_readers.SCALARS[metric]
        value_field, times = column.key, {"timestamp": at(7)}
    invalid = -1 if metric == "steps" else 0
    points = {
        "a": (DAY.isoformat(), 61 if state != "missing" else -1),
        "b": (DAY.isoformat(), 62 if state == "collision" else invalid),
        "c": (first.isoformat() + ":alias", 70),
    }
    publications: list[float] = []
    bindings = garmin_daily_input.DailyBindings
    add, finish = bindings.__dict__["add"], bindings.__dict__["finish"]

    def spy(function):
        def record(self, *args):
            published = function(self, *args)
            if published is not None:
                publications.append(published[1])
            return published

        return record

    T = _T()
    async with T._sqlite_sessions() as sessions:
        async with sessions() as session, session.begin():
            for index, (mark, (civil, value)) in enumerate(points.items()):
                session.add(
                    model(
                        id=ranked(index, reverse),
                        provider="GARMIN",
                        google_data_point_id=f"garmin:legacy:{mark}",
                        source_record_id=f"{kind}:{civil}",
                        **times,
                        **{value_field: value},
                    )
                )
        async with sessions() as session:
            trace = ArchiveTrace()
            reading = garmin_readers.DailyReading((metric,), "GARMIN", trace)
            spied: Any = bindings
            spied.add, spied.finish = spy(add), spy(finish)
            try:
                days = await garmin_readers.read_daily_values(session, first, last, ZONE, reading)
                outcome = "returned"
            except ValueError as error:
                if error.args != ("Ambiguous Garmin daily binding",):
                    raise
                days, outcome = {}, f"ValueError: {error.args[0]}"
            finally:
                spied.add, spied.finish = add, finish
    evidence = trace.scalars.get((DAY, metric, "GARMIN"))
    owner = None if evidence is None else _ranked_index(evidence.ids[0], reverse, 3)
    return [publications, outcome, days.get(DAY, {}).get(metric), owner]


@observer("14")
async def _observe_14() -> dict[str, list]:
    result = {}
    for metric in _GARMIN_METRICS:
        for rank in ("forward", "reverse"):
            result[f"collision-{metric}-{rank}"] = await _binding_vector(
                metric, "collision", rank == "reverse"
            )
    for metric in ("resting_bpm", "steps"):
        for rank in ("forward", "reverse"):
            result[f"sole-{metric}-{rank}"] = await _binding_vector(
                metric, "sole", rank == "reverse"
            )
    for metric in ("resting_bpm", "steps"):
        result[f"missing-{metric}"] = await _binding_vector(metric, "missing", False)
    return result


# ---------------------------------------------------------------------------------------------
# 15 · Google step shares and folds (R/measurement_windows, I/step_totals, C).
# Canonical share and total sit in C (_step_observation, _finish_steps); the selected fold sits
# in StepTotals. Neither changed in E1's closing round; final.

_H = 0.5000000000000001  # binary64 3.0 * 0.003 / 0.018
_S3 = 0.30000000000000004
_STEP_VARIANTS = (
    "15/canonical-share",
    "15/canonical-total",
    "15/selected-day",
    "15/selected-hour",
    "15/count",
)
_HALF_FIELDS = (
    "observation",
    "canonical total",
    "selected day",
    "bucket hour value",
    "bucket hour label",
    "sweep day",
)


def _half(before, day):
    return (before, day)


_HALF_CLEAN = ([0.5, 0.5, 0, 0.5, 23, 0], [2.5, 2.5, 2, 2.5, 0, 2])
row(
    "15",
    modules=(
        "app.services.interpretation.canonical_daily",
        "app.services.interpretation.step_totals",
        "app.services.readers.measurement_windows",
    ),
    variants=_STEP_VARIANTS,
    **{
        "half-shares": Case(
            ("before midnight", "after midnight"),
            _HALF_CLEAN,
            ([_H, _H, 1, _H, 23, 1], _HALF_CLEAN[1]),
            (
                ("15/canonical-share", ([_H, _H, 0, 0.5, 23, 0], _HALF_CLEAN[1])),
                ("15/selected-day", ([0.5, 0.5, 1, 0.5, 23, 1], _HALF_CLEAN[1])),
                ("15/selected-hour", ([0.5, 0.5, 0, _H, 23, 0], _HALF_CLEAN[1])),
            ),
        ),
        "tenths": Case(
            ("observations", "canonical total", "selected day"),
            ([0.1, 0.2], 0.3, 0),
            ([0.1, 0.2], _S3, 0),
            (
                ("15/canonical-share", ([0.1, 0.2], _S3, 0)),
                ("15/canonical-total", ([0.1, 0.2], _S3, 0)),
            ),
        ),
        "coprime": Case(
            ("forward day", "forward hour", "reverse day", "reverse hour"),
            (65536, 65536.00000000003, 65536, 65536.00000000003),
            (65536, 65536.00000000001, 65536, 65536.00000000003),
            (("15/selected-hour", (65536, 65536.00000000001, 65536, 65536.00000000003)),),
        ),
        "large-count": Case(
            ("allocation count digits",),
            ("10000000000000003",),
            ("10000000000000004",),
            (("15/count", ("10000000000000004",)),),
        ),
        # The packet reader with only its document source replaced by the same raw document,
        # and a partial packet that ends in PacketsUnusable: the fallback counts once.
        "packed": Case(
            ("packets used", "before midnight", "after midnight", "bucket hour 0"),
            (True, 0, 2, 2.5),
            (True, 1, 2, 2.5),
            (("15/selected-day", (True, 1, 2, 2.5)),),
        ),
        "packet-fallback": Case(
            ("packet source entered", "before midnight", "after midnight"),
            (True, 0, 2),
            (True, 1, 2),
            (("15/selected-day", (True, 1, 2)),),
        ),
    },
)
for _name in ("15", *_STEP_VARIANTS):
    declare(
        _name,
        "app.services.interpretation.canonical_daily",
        "app.services.interpretation.step_totals",
        "app.services.readers.measurement_windows",
    )


def _old_share(term):
    from fractions import Fraction

    from app.services.shared import finite_scale

    count, included, duration = term
    if count is None or count < 0 or duration <= 0 or included <= 0:
        return None
    value = finite_scale(float(count), included / 1_000_000, duration / 1_000_000)
    return Fraction.from_float(value) if value is not None else None


@installer("15/canonical-share")
def _install_15_share(kit: Kit) -> None:
    from app.services.interpretation import canonical_daily

    # Before the change, app/services/interpretation/canonical_daily.py:292-334, _step_observation:
    #     value = finite_scale(count, seconds, duration); carried exactly downstream.
    kit.clone(
        canonical_daily,
        "_step_observation",
        edits=(Splice("admitted_step_share(term)", "_e3_old_share(term)", "15.share"),),
        inject={"_e3_old_share": _old_share},
    )


@installer("15/canonical-total")
def _install_15_total(kit: Kit) -> None:
    from app.services.interpretation import canonical_daily
    from app.services.shared.finite_math import finite_sum

    # Before the change, canonical_daily.py:388-397, _finish_steps: values.sort(key=row[:2]) ...
    #     group["value"] = finite_sum([value for _, _, value in values])
    kit.clone(
        canonical_daily,
        "_finish_steps",
        edits=(
            Splice(
                "publish_ratio(sum((Fraction(operand) for _, operand, _ in members), Fraction()))",
                "finite_sum([float(operand) for _, operand, span in sorted(members, "
                "key=lambda member: member[2] or ())])",
                "15.total",
            ),
        ),
        inject={"finite_sum": finite_sum},
    )


def _old_step_state(totals) -> tuple:
    """Per StepTotals instance: FiniteScaledSum per source/day and per source/bucket hour."""
    from collections import defaultdict

    from app.services.shared.finite_math import FiniteScaledSum

    state = totals.__dict__.get("_e3_old")
    if state is None:
        state = totals.__dict__["_e3_old"] = (
            defaultdict(lambda: defaultdict(FiniteScaledSum)),
            defaultdict(lambda: defaultdict(FiniteScaledSum)),
        )
    return state


def _old_step_add(kit: Kit, totals, source, local, term, hours, *, days: bool, buckets: bool):
    count, included, duration = term
    old_days, old_hours = _old_step_state(totals)
    if days:
        kit.hit("15.selected-day")
        old_days[local.date()][source].add(float(count), included / 1e6, duration / 1e6)
    if buckets and local.date() == totals.bucket_day:
        kit.hit("15.selected-hour")
        pieces = {local.hour: included} if hours is None else hours
        for hour, micros in pieces.items():
            old_hours[source][hour].add(float(count), micros / 1e6, duration / 1e6)


def _selected_steps(kit: Kit, *, days: bool, hours: bool) -> None:
    from app.services.interpretation import step_totals
    from app.services.readers import DailyRead

    # Before the change, app/services/interpretation/step_totals.py:49-99,114-end, StepTotals:
    #     totals[source].add(value, multiplier, divisor) per day and per bucket hour with
    #     float(count), included and duration in seconds; value = totals.pop(source).result()
    # The exact live state is kept alongside; only the reverted outputs read the old one.
    def make_add(original):
        def add(self, source, local, term, *, platform=None, hours=None):
            original(self, source, local, term, platform=platform, hours=hours)
            _old_step_add(kit, self, source, local, term, hours, days=days, buckets=buckets)

        return add

    buckets = hours

    def make_finish(original):
        def finish(self, before):
            old_days, _ = _old_step_state(self)
            for day, source, _ in original(self, before):
                result = old_days[day].pop(source).result()
                yield day, source, round(result) if result is not None else None

        return finish

    def make_publish(original):
        def publish(self, reads, note=None):
            original(self, reads, note)
            _, old_hours = _old_step_state(self)
            for source, folds in old_hours.items():
                reads[source] = DailyRead(
                    reads[source].days,
                    [folds[h].result() if h in folds else None for h in range(24)],
                )

        return publish

    kit.substitute(step_totals.StepTotals, "add", make_add)
    if days:
        kit.substitute(step_totals.StepTotals, "finish", make_finish)
        kit.need("15.selected-day")
    if hours:
        kit.substitute(step_totals.StepTotals, "publish", make_publish)
        kit.need("15.selected-hour")


installer("15/selected-day")(lambda kit: _selected_steps(kit, days=True, hours=False))
installer("15/selected-hour")(lambda kit: _selected_steps(kit, days=False, hours=True))


@installer("15/count")
def _install_15_count(kit: Kit) -> None:
    from decimal import Decimal

    from app.services.readers import measurement_windows
    from app.services.shared import finite_number

    # Before the change, app/services/readers/current_steps.py: count = finite_number(parsed); the
    # raw
    # field read stays separate.
    def make(original):
        def read_exact_current_steps_with_field(record):
            left, right, count, field_name = original(record)
            if count is not None:
                kit.hit("15.count")
                converted = finite_number(count)
                count = Decimal(converted) if converted is not None else None
            return left, right, count, field_name

        return read_exact_current_steps_with_field

    kit.substitute(
        measurement_windows,
        "read_exact_current_steps_with_field",
        make,
        scope={"app.services.readers.measurement_windows"},
    )
    kit.need("15.count")


@installer("15")
def _install_15(kit: Kit) -> None:
    _install_15_count(kit)
    _install_15_total(kit)
    _install_15_share(kit)
    _selected_steps(kit, days=True, hours=True)


async def _packet_vectors() -> dict[str, list]:
    from datetime import timedelta

    from derived_records import T0, steps, store

    from app.services.interpretation import google_daily_readers, google_step_packets
    from app.services.readers import CalendarRead, DashboardSources, PacketsUnusable, daily_window

    zone = _utc()
    before, day = (T0 - timedelta(days=1)).date(), T0.date()
    cross = steps("a", 3, T0 - timedelta(milliseconds=3), T0 + timedelta(milliseconds=15))
    calendar = CalendarRead(day, zone, DashboardSources(metrics=("steps",)))
    window = daily_window(day, 2, zone)
    entered: list[str] = []
    source = google_step_packets.packed_documents

    async def whole(*args, **kwargs):
        entered.append("whole")
        yield cross

    async def partial(*args, **kwargs):
        entered.append("partial")
        yield cross
        raise PacketsUnusable

    T = _T()
    result = {}
    async with T._sqlite_sessions() as sessions:
        await store(sessions, "steps", cross)
        async with sessions() as session:
            packed: dict = {}
            google_step_packets.packed_documents = whole
            try:
                used = await google_step_packets.packed_steps(session, window, packed, calendar)
            finally:
                google_step_packets.packed_documents = source
            read = packed.get("FITBIT")
            result["packed"] = [
                used and entered == ["whole"],
                read.days[before]["steps"].value if read else None,
                read.days[day]["steps"].value if read else None,
                (read.step_hours or [None])[0] if read else None,
            ]
            google_step_packets.packed_documents = partial
            try:
                reads = await google_daily_readers.daily_values(
                    session, window, day, zone, DashboardSources(metrics=("steps",))
                )
            finally:
                google_step_packets.packed_documents = source
            [fallback] = [r for r in reads if "steps" in next(iter(r.days.values()), {})]
            result["packet-fallback"] = [
                entered[-1:] == ["partial"],
                fallback.days[before]["steps"].value,
                fallback.days[day]["steps"].value,
            ]
    return result


@observer("15")
async def _observe_15() -> dict[str, list]:
    from datetime import timedelta
    from decimal import Decimal
    from fractions import Fraction

    from derived_records import T0, steps, store

    from app.services.interpretation import canonical_daily, google_daily_readers, step_totals
    from app.services.readers import (
        CalendarRead,
        DailyRead,
        DashboardSources,
        daily_window,
        step_window,
    )

    zone = _utc()
    T = _T()
    result = {}
    before, day = (T0 - timedelta(days=1)).date(), T0.date()
    cross = steps("a", 3, T0 - timedelta(milliseconds=3), T0 + timedelta(milliseconds=15))
    async with T._sqlite_sessions() as sessions:
        await store(sessions, "steps", cross)
        sides = []
        async with sessions() as session:
            for target in (before, day):
                card = await canonical_daily.canonical_day(session, target, "UTC")
                [stream] = [r for r in card["streams"] if r["metric"] == "steps"]
                reads: dict = {}
                calendar = CalendarRead(target, zone, DashboardSources(metrics=("steps",)))
                await google_daily_readers.read_steps(
                    session, daily_window(target, 1, zone), reads, calendar=calendar
                )
                hours = reads["FITBIT"].step_hours
                [label] = [hour for hour, value in enumerate(hours) if value is not None]
                sides.append(
                    [
                        stream["observations"][0]["value"],
                        stream["value"],
                        reads["FITBIT"].days[target]["steps"].value,
                        hours[label],
                        label,
                    ]
                )
        sweep = step_totals.StepSweep(zone)
        allocation = step_window(cross, T0 - timedelta(days=1), T0 + timedelta(days=1))
        assert allocation is not None
        sweep.add("FITBIT", allocation)
        swept = {civil: value for civil, _, value in sweep.advance(None)}
        sides[0].append(swept.get(before))
        sides[1].append(swept.get(day))
        result["half-shares"] = sides
    async with T._sqlite_sessions() as sessions:
        second = timedelta(seconds=1)
        await store(
            sessions,
            "steps",
            steps("first", 1, T0 - 9 * second, T0 + second),
            steps(
                "last", 1, T0 + timedelta(days=1) - 2 * second, T0 + timedelta(days=1) + 8 * second
            ),
        )
        async with sessions() as session:
            card = await canonical_daily.canonical_day(session, day, "UTC")
            [stream] = [r for r in card["streams"] if r["metric"] == "steps"]
            reads = {}
            calendar = CalendarRead(day, zone, DashboardSources(metrics=("steps",)))
            await google_daily_readers.read_steps(
                session, daily_window(day, 1, zone), reads, calendar=calendar
            )
        result["tenths"] = [
            [obs["value"] for obs in stream["observations"]],
            stream["value"],
            reads["FITBIT"].days[day]["steps"].value,
        ]
    coprime = []
    terms = [
        (Decimal(65536), 1, 1),
        (Decimal(1), 1, 137438953555),
        (Decimal(1), 1, 137438953494),
        (Decimal(1), 1, 137438953367),
    ]
    for ordered in (terms, terms[::-1]):
        totals = step_totals.StepTotals(T0.date())
        for term in ordered:
            totals.add("FITBIT", T0, term)
        sources = {"FITBIT": DailyRead({})}
        totals.publish(sources)
        coprime += [
            sources["FITBIT"].days[T0.date()]["steps"].value,
            (sources["FITBIT"].step_hours or [None])[0],
        ]
    result["coprime"] = coprime
    large = step_window(steps("large", 10_000_000_000_000_003, T0), T0, T0 + timedelta(hours=1))
    result["large-count"] = [None if large is None else str(Fraction(cast(Any, large.count)))]
    result.update(await _packet_vectors())
    return result


# ---------------------------------------------------------------------------------------------
# 16 · Apple timed step terms (P/apple_steps._timed_terms).

_IANA_DAY = (
    24,
    [1.0] * 24,
    [
        ["2026-09-29T00:00:00.000000Z", "2026-09-29T01:00:00.000000Z"],
        ["2026-09-29T23:00:00.000000Z", "2026-09-30T00:00:00.000000Z"],
    ],
    86400.0,
    24.0,
)
_EXPORT_SPLIT_CLEAN = ([["2026-10-07", 23, 1.5]], 2.0, [["2026-10-08", 0, 145.5]], 146.0)
_EXPORT_SPLIT_OLD = (
    [["2026-10-07", 23, 1.4999999999999998]],
    1.0,
    [["2026-10-08", 0, 145.5]],
    146.0,
)
row(
    "16",
    modules=("app.services.providers.apple_steps",),
    variants=("16/split",),
    **{
        "midnight-split": Case(
            ("d8 terms (date, hour, share)", "d8 total", "d9 terms", "d9 total"),
            _EXPORT_SPLIT_CLEAN,
            _EXPORT_SPLIT_OLD,
            (("16/split", _EXPORT_SPLIT_OLD),),
        ),
        "same-day": Case(
            ("terms (date, hour, share)", "day total"),
            ([["2026-09-29", 0, 1.5], ["2026-09-29", 1, 145.5]], 147.0),
            ([["2026-09-29", 0, 1.4999999999999998], ["2026-09-29", 1, 145.5]], 147.0),
        ),
        "instant": Case(
            ("terms (date, hour, share)", "day total"),
            ([["2026-09-29", 11, 3.0]], 3.0),
            ([["2026-09-29", 11, 3.0]], 3.0),
        ),
        # An IANA daily bucket (UTC, 24 steps): 24 one-hour terms of 1, 86400 s in all; the
        # old share is 24.0 * (3600.0 / 86400.0) == 1.0, so this is a control.
        "iana-day": Case(
            ("term count", "shares", "first and last term", "term seconds", "day total"),
            _IANA_DAY,
            _IANA_DAY,
        ),
        # Secondary: the d11 winner's chart, with the hourly slots through the term shares.
        "d11-chart": Case(
            ("day total", "chart (hour, value)"),
            (0.0, [[11, 0.3]]),
            (0.0, [[8, 0.1], [9, 0.2]]),
        ),
    },
)
for _name in ("16", "16/split"):
    declare(_name, "app.services.providers.apple_steps")


def _timed_terms_install(kit: Kit, *, split_only: bool) -> None:
    from datetime import timedelta
    from fractions import Fraction

    from app.services.providers import apple_steps

    # Before the change, app/services/providers/apple_steps.py:252-261, _timed_terms:
    #     _StepTerm(..., (left, left + timedelta(seconds=seconds)),
    #               step.count * (seconds / duration), ...) with a float count; the binary
    #     result is carried as Fraction.from_float for the exact folds downstream.
    def old_share(step, span, included_us, duration_us):
        if split_only and span[0].date() == span[1].date():
            return step.count * included_us / duration_us
        kit.hit("16.share")
        seconds, duration = included_us / 1_000_000, duration_us / 1_000_000
        return Fraction.from_float(float(step.count) * (seconds / duration))

    def old_end(left, span, included_us):
        if split_only and span[0].date() == span[1].date():
            return left + timedelta(microseconds=included_us)
        return left + timedelta(seconds=included_us / 1_000_000)

    kit.clone(
        apple_steps,
        "_timed_terms",
        edits=(
            Splice(
                "step.count * included_us / duration_us",
                "_e3_share(step, span, included_us, duration_us)",
                "16.term",
            ),
            Splice(
                "left + timedelta(microseconds=included_us)",
                "_e3_end(left, span, included_us)",
                "16.endpoint",
            ),
        ),
        inject={"_e3_share": old_share, "_e3_end": old_end},
    )
    kit.need("16.share")


installer("16")(lambda kit: _timed_terms_install(kit, split_only=False))
# Neighbour: only a term split at a date boundary takes the old operation.
installer("16/split")(lambda kit: _timed_terms_install(kit, split_only=True))


async def _apple_step_records(records, civil_days) -> list:
    import time_machine

    from app.services.providers import apple_steps
    from app.services.readers import daily_window

    A, T = _A(), _T()
    zone = _utc()
    vector = []
    async with T._sqlite_sessions() as sessions:
        with time_machine.travel(A.SNAPSHOT, tick=False):
            await A.load_archive(
                sessions,
                A.Archive({}, list(records), {}, tuple(civil_days)),
                A.Replay("steps"),
                choices=False,
            )
        for civil in civil_days:
            terms: list = []
            timed = apple_steps._timed_terms

            def recorded(*args, _timed=timed, _terms=terms, **kwargs):
                for item in _timed(*args, **kwargs):
                    _, hour, term = item
                    _terms.append([hour[1].isoformat(), hour[2], float(term.count)])
                    yield item

            apple_steps._timed_terms = recorded
            try:
                async with sessions() as session:
                    totals, _ = await apple_steps.step_days(
                        session, daily_window(civil, 1, zone), zone
                    )
            finally:
                apple_steps._timed_terms = timed
            vector += [[t for t in terms if t[0] == civil.isoformat()], totals.get(civil)]
    return vector


@observer("16")
async def _observe_16() -> dict[str, list]:
    from datetime import timedelta

    from apple_norm_records import quantity

    A = _A()
    second = timedelta(seconds=1)
    midnight = A.at(9)
    one = A.at(0, 1)
    return {
        "midnight-split": await _apple_step_records(
            A._copy_export(
                quantity("StepCount", 147, "count", midnight - second, midnight + 97 * second)
            ),
            (A.day(8), A.day(9)),
        ),
        "same-day": await _apple_step_records(
            A._copy_export(quantity("StepCount", 147, "count", one - second, one + 97 * second)),
            (A.day(0),),
        ),
        "instant": await _apple_step_records(
            A._copy_export(quantity("StepCount", 3, "count", A.at(0, 11))), (A.day(0),)
        ),
        "iana-day": await _iana_day(),
        "d11-chart": await _d11_chart(),
    }


async def _iana_day() -> list:
    from apple_norm_records import hae_metric, stamp
    from test_apple_readers import ingest

    from app.services.providers import apple_steps
    from app.services.readers import daily_window

    A, T = _A(), _T()
    zone = _utc()
    point = {"date": stamp(A.at(0)), "qty": 24, "source": "Band", "timeZone": "UTC"}
    terms: list = []
    timed = apple_steps._timed_terms

    def recorded(*args, **kwargs):
        for item in timed(*args, **kwargs):
            terms.append([float(item[2].count), instant(item[2].span[0]), instant(item[2].span[1])])
            yield item

    async with T._sqlite_sessions() as sessions:
        await ingest(sessions, hae_metric("step_count", "count", point, aggregation="days"))
        apple_steps._timed_terms = recorded
        try:
            async with sessions() as session:
                totals, _ = await apple_steps.step_days(
                    session, daily_window(A.day(0), 1, zone), zone
                )
        finally:
            apple_steps._timed_terms = timed
    seconds = sum(
        (
            datetime_at(A.day(0)).fromisoformat(end.replace("Z", "+00:00"))
            - datetime_at(A.day(0)).fromisoformat(start.replace("Z", "+00:00"))
        ).total_seconds()
        for _, start, end in terms
    )
    edges = [terms[0][1:], terms[-1][1:]] if terms else []
    return [len(terms), [share for share, *_ in terms], edges, seconds, totals.get(A.day(0))]


async def _d11_chart() -> list:
    import time_machine
    from apple_norm_records import quantity

    from app.services.providers import apple_readers
    from app.services.readers import daily_window

    A, T = _A(), _T()
    zone = _utc()
    records = [
        *A._step_literal("Band", 0.3, A.at(11), "days"),
        *A._step_literal("Phone", 0.1, A.at(11, 8), "hours"),
        *A._step_literal("Phone", 0.2, A.at(11, 9), "hours"),
        *A._copy_export(quantity("StepCount", 0.3, "count", A.at(11, 11))),
    ]
    async with T._sqlite_sessions() as sessions:
        with time_machine.travel(A.SNAPSHOT, tick=False):
            await A.load_archive(
                sessions, A.Archive({}, records, {}, (A.day(11),)), A.Replay("chart"), choices=False
            )
        async with sessions() as session:
            values, chart = await apple_readers.daily_values(
                session, daily_window(A.day(11), 1, zone), zone, ("steps",)
            )
    return [
        values.get(A.day(11), {}).get("steps"),
        [[hour, value] for hour, value in enumerate(chart or []) if value is not None],
    ]


# ---------------------------------------------------------------------------------------------
# 17 · Apple device arithmetic (P/apple_steps _daily_step, _device_max, _hour_count,
# _traced_hour; P/apple_coverage merged_stream and DP as bound in apple_steps).

_HALF_UP = 0.5000000000000001
_R3 = [3, 10]
_R3_OLD = [1351079888211149, 4503599627370496]  # Fraction(0.30000000000000004)
_R3_FLOAT = [5404319552844595, 18014398509481984]  # Fraction(0.3)
_R_HALF_UP = [4503599627370497, 9007199254740992]  # Fraction(0.5000000000000001)
_DEVICE_VARIANTS = ("17/undivided", "17/device", "17/sum", "17/merge", "17/dp")
_HOUR_FIELDS = ("hour count", "exact hour count", "day total", "chart at 08")
_R2_FLOAT = [3602879701896397, 18014398509481984]  # Fraction(0.2)
_FIFTH = [1, 5]
_SELECTED_FIELDS = (
    "selected day steps",
    "traced hour counts (hour, exact)",
    "traced hour inputs (hour, device, start, end, exact count)",
    "day contributors (device, start, value)",
)
# The selected build's traced hourly route (apple_steps._traced_hour), 11 Oct: one-minute
# StepCount records as (value, start, minutes, device); 09:00 0.2 on the Watch in each case.
_SELECTED_STEPS = {
    "one-device": (("0.1", "08:00", 1, "Watch"), ("0.2", "08:01", 1, "Watch")),
    "merge": (
        ("0.1", "08:00", 2, "Watch"),
        ("0.2", "08:01", 2, "Watch"),
        ("0.25", "08:00", 3, "Phone"),
    ),
    "dp": (("0.1", "08:00", 1, "Watch"), ("0.2", "08:01", 1, "Phone")),
}


def _selected_vector(case: str, day_steps: float, eight: list[int], nine: list[int]) -> tuple:
    """Expected from the fixture: hour 8 and hour 9 counts as given, every record an input of
    its own hour and a contributor of the day."""
    from datetime import datetime, timedelta

    records = [*_SELECTED_STEPS[case], ("0.2", "09:00", 1, "Watch")]

    def span(start: str, minutes: int) -> list:
        # Literal UTC instants in T's wire form, without importing T at module scope.
        left = datetime.fromisoformat(f"2026-10-11T{start}:00+00:00")
        return [
            moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            for moment in (left, left + timedelta(minutes=minutes))
        ]

    inputs = sorted(
        [
            int(start[:2]),
            [device, None],
            *span(start, minutes),
            ratio(__import__("fractions").Fraction(value)),
        ]
        for value, start, minutes, device in records
    )
    contributors = sorted([device, span(start, 1)[0], value] for value, start, _, device in records)
    return (day_steps, [[8, eight], [9, nine]], inputs, contributors)


def _arith_case(fields, clean, old, **variants):
    return Case(
        fields, clean, old, tuple((f"17/{name}", value) for name, value in variants.items())
    )


row(
    "17",
    modules=("app.services.providers.apple_steps",),
    variants=_DEVICE_VARIANTS,
    **{
        "band2-undivided": _arith_case(
            ("pre-round winner", "day total", "undivided", "chart"),
            ([1, 2], 0.0, True, []),
            (_HALF_UP, 1.0, True, []),
            undivided=(_HALF_UP, 1.0, True, []),
        ),
        "untimed-max": _arith_case(
            _HOUR_FIELDS,
            (0.5, [1, 2], 0.0, 0.5),
            (_HALF_UP, _R_HALF_UP, 1.0, 0.5),
            device=(_HALF_UP, _R_HALF_UP, 1.0, 0.5),
        ),
        "untimed-reverse": _arith_case(
            _HOUR_FIELDS, (0.5, [1, 2], 0.0, 0.5), (0.5, [1, 2], 0.0, 0.5)
        ),
        "timed-one-device": _arith_case(
            _HOUR_FIELDS,
            (0.3, _R3, 0.0, 0.3),
            (0.30000000000000004, _R3_OLD, 0.0, 0.3),
            sum=(0.30000000000000004, _R3_OLD, 0.0, 0.3),
        ),
        "timed-merge": _arith_case(
            _HOUR_FIELDS,
            (0.3, _R3, 0.0, 0.3),
            (0.30000000000000004, _R3_OLD, 0.0, 0.3),
            merge=(0.30000000000000004, _R3_OLD, 0.0, 0.3),
            dp=(0.3, _R3_FLOAT, 0.0, 0.3),
        ),
        "timed-dp": _arith_case(
            _HOUR_FIELDS,
            (0.3, _R3, 0.0, 0.3),
            (0.30000000000000004, _R3_OLD, 0.0, 0.3),
            dp=(0.30000000000000004, _R3_OLD, 0.0, 0.3),
        ),
        # Exact 3/10 + 1/5 ties at 1/2 and rounds to 0; a binary 0.30000000000000004 or
        # Fraction(0.2) pushes the day past 1/2 and it rounds to 1.
        "selected-one-device": _arith_case(
            _SELECTED_FIELDS,
            _selected_vector("one-device", 0.0, _R3, _FIFTH),
            _selected_vector("one-device", 1.0, _R3_OLD, _R2_FLOAT),
            sum=_selected_vector("one-device", 1.0, _R3_OLD, _R2_FLOAT),
        ),
        "selected-merge": _arith_case(
            _SELECTED_FIELDS,
            _selected_vector("merge", 0.0, _R3, _FIFTH),
            _selected_vector("merge", 1.0, _R3_OLD, _R2_FLOAT),
            sum=_selected_vector("merge", 1.0, _R3, _R2_FLOAT),
            merge=_selected_vector("merge", 1.0, _R3_OLD, _FIFTH),
            dp=_selected_vector("merge", 0.0, _R3_FLOAT, _FIFTH),
        ),
        "selected-dp": _arith_case(
            _SELECTED_FIELDS,
            _selected_vector("dp", 0.0, _R3, _FIFTH),
            _selected_vector("dp", 1.0, _R3_OLD, _R2_FLOAT),
            sum=_selected_vector("dp", 1.0, _R3, _R2_FLOAT),
            dp=_selected_vector("dp", 1.0, _R3_OLD, _FIFTH),
        ),
    },
)
for _name in ("17", *_DEVICE_VARIANTS):
    declare(_name, "app.services.providers.apple_steps")


@installer("17/undivided")
def _install_17_undivided(kit: Kit) -> None:
    from app.services.providers import apple_steps

    # Before the change, app/services/providers/apple_steps.py:274-301, _daily_step:
    #     buckets.undivided[day, step.channel][step.device] += step.count over float counts
    kit.clone(
        apple_steps,
        "_daily_step",
        edits=(
            Splice(
                "totals = sweep.undivided[day].setdefault("
                "(day, step.channel), defaultdict(Fraction))",
                "totals = sweep.undivided[day].setdefault((day, step.channel), defaultdict(float))",
                "17.undivided-zero",
                kind="stmt",
            ),
            Splice(
                "totals[step.device] += step.count",
                "totals[step.device] += float(step.count)",
                "17.undivided",
                kind="stmt",
            ),
        ),
    )


@installer("17/device")
def _install_17_device(kit: Kit) -> None:
    from collections import defaultdict
    from fractions import Fraction

    from app.services.providers import apple_steps

    # Before the change, apple_steps.py:464-483, _device_max: counts = defaultdict(float); +=
    def make(original):
        def _device_max(terms, traced):
            kit.hit("17.device")
            counts = defaultdict(float)
            for term in terms:
                counts[term.device] += float(term.count)
            winner = max(counts, key=counts.__getitem__)
            proof = (
                apple_steps._first_proof(term.origin for term in terms if term.device == winner)
                if traced
                else None
            )
            return Fraction.from_float(counts[winner]), proof

        return _device_max

    kit.substitute(apple_steps, "_device_max", make)
    kit.need("17.device")


def _hour_install(kit: Kit, *, total: bool, merge: bool, dp: bool) -> None:
    from collections import defaultdict
    from fractions import Fraction

    from app.services.providers import apple_steps
    from app.services.providers.apple_coverage import largest_disjoint_total

    # Before the change, apple_steps.py:464-483, _hour_count: sum(term.count for term in terms) for
    # one
    # device, else largest_disjoint_total(merged_stream(sorted(device))) over float weights.
    def merged(spans):
        """apple_coverage.merged_stream, with its overlap += in binary64 when reverted."""
        left, right, total = spans[0]
        for start, stop, count in spans[1:]:
            if start >= right:
                yield left, right, total
                left, right, total = start, stop, count
            else:
                right = max(right, stop)
                if merge:
                    kit.hit("17.merge")
                    total = Fraction.from_float(float(total) + float(count))
                else:
                    total += count
        yield left, right, total

    def reduce(devices):
        intervals = [span for spans in devices.values() for span in merged(sorted(spans))]
        if dp:
            kit.hit("17.dp")
            return Fraction.from_float(
                largest_disjoint_total([(a, b, float(w)) for a, b, w in intervals])
            )
        return largest_disjoint_total(intervals, zero=Fraction())

    def one_device(terms):
        if total:
            kit.hit("17.sum")
            return Fraction.from_float(sum(float(term.count) for term in terms))
        return sum((term.count for term in terms), Fraction())

    def make(original):
        def _hour_count(terms, traced):
            if any(not term.timed for term in terms):
                return apple_steps._device_max(terms, traced)
            devices = defaultdict(list)
            for term in terms:
                devices[term.device].append((*term.span, term.count))
            if traced:
                return original(terms, traced)
            if len(devices) == 1:
                return one_device(terms), None
            return reduce(devices), None

        return _hour_count

    kit.substitute(apple_steps, "_hour_count", make)
    _traced_install(kit, one_device, merged, dp=dp)
    kit.need(*(name for name, on in (("17.sum", total), ("17.merge", merge), ("17.dp", dp)) if on))


def _traced_install(kit: Kit, one_device, merged, *, dp: bool) -> None:
    from collections import defaultdict
    from fractions import Fraction

    from app.services.providers import apple_steps
    from app.services.providers.apple_coverage import largest_disjoint_total

    # The selected build's traced route, apple_steps._traced_hour 625-645: the same
    # three operations, the proofs kept as the product keeps them.
    def make_traced(original):
        from bisect import bisect_left

        def _traced_hour(terms):
            devices = defaultdict(list)
            for term in terms:
                devices[term.device].append(term)
            if len(devices) == 1:
                return one_device(terms), apple_steps._first_proof(term.origin for term in terms)
            intervals, proofs = [], []
            for device in devices.values():
                ordered = sorted(device, key=lambda term: (*term.span, term.count))
                first = 0
                starts = [term.span[0] for term in ordered]
                for span in merged([(*term.span, term.count) for term in ordered]):
                    last = bisect_left(starts, span[1], lo=first)
                    intervals.append(span)
                    proofs.append(
                        apple_steps._first_proof(term.origin for term in ordered[first:last])
                    )
                    first = last
            chosen: list[int] = []
            if dp:
                kit.hit("17.dp")
                total_ = Fraction.from_float(
                    largest_disjoint_total(
                        [(a, b, float(w)) for a, b, w in intervals], chosen=chosen
                    )
                )
            else:
                total_ = largest_disjoint_total(intervals, zero=Fraction(), chosen=chosen)
            return total_, apple_steps._first_proof(proofs[index] for index in chosen)

        return _traced_hour

    kit.substitute(apple_steps, "_traced_hour", make_traced)


installer("17/sum")(lambda kit: _hour_install(kit, total=True, merge=False, dp=False))
installer("17/merge")(lambda kit: _hour_install(kit, total=False, merge=True, dp=False))
installer("17/dp")(lambda kit: _hour_install(kit, total=False, merge=False, dp=True))


@installer("17")
def _install_17(kit: Kit) -> None:
    _install_17_undivided(kit)
    _install_17_device(kit)
    _hour_install(kit, total=True, merge=True, dp=True)


def _step_term(device, start, end, count, *, timed=True):
    from fractions import Fraction

    from app.services.providers import apple_steps

    return apple_steps._StepTerm((device, None), (start, end), Fraction(count), timed, False)


@observer("17")
async def _observe_17() -> dict[str, list]:
    from datetime import timedelta

    import time_machine

    from app.apple.records import HAE
    from app.services.providers import apple_readers, apple_steps
    from app.services.readers import ArchiveTrace, daily_window

    A, T = _A(), _T()
    zone = _utc()
    result = {}
    band2 = [
        record
        for i, count in ((2, 0.281), (1, 0.171), (0, 0.048))
        for record in A._step_literal("Band2", count, A.at(10, i), "days")
    ]
    async with T._sqlite_sessions() as sessions:
        with time_machine.travel(A.SNAPSHOT, tick=False):
            await A.load_archive(
                sessions, A.Archive({}, band2, {}, (A.day(10),)), A.Replay("band2"), choices=False
            )
        winners: list = []
        original = apple_steps._daily_bucket_winners

        def recorded(*args):
            found = original(*args)
            winners.append(found.get(A.day(10)))
            return found

        apple_steps._daily_bucket_winners = recorded
        try:
            async with sessions() as session:
                trace = ArchiveTrace()
                values, chart = await apple_readers.daily_values(
                    session, daily_window(A.day(10), 1, zone), zone, ("steps",), trace=trace
                )
        finally:
            apple_steps._daily_bucket_winners = original
        pre = winners[-1][0] if winners and winners[-1] is not None else None
        result["band2-undivided"] = [
            ratio(pre) if isinstance(pre, __import__("fractions").Fraction) else pre,
            values.get(A.day(10), {}).get("steps"),
            A.day(10) in trace.undivided_steps,
            [[hour, value] for hour, value in enumerate(chart or []) if value is not None],
        ]

    eight = A.at(0, 8)
    second = timedelta(seconds=1)

    def hour_vector(terms):
        count, _ = apple_steps._hour_count(terms, False)
        key = (HAE, A.day(0), 8, 0)
        totals, chart = apple_steps._choose_days({key: terms}, {}, A.day(0))
        return [float(count), ratio(count), totals.get(A.day(0)), chart[8]]

    instants = [
        _step_term("Band2", eight + i * second, eight + i * second, value, timed=False)
        for i, value in enumerate(("0.281", "0.171", "0.048"))
    ]
    other = _step_term("Other", eight + 3 * second, eight + 3 * second, "0.4", timed=False)
    result["untimed-max"] = hour_vector([*instants, other])
    reversed_instants = [
        _step_term("Band2", eight + i * second, eight + i * second, value, timed=False)
        for i, value in enumerate(("0.048", "0.171", "0.281"))
    ]
    result["untimed-reverse"] = hour_vector([*reversed_instants, other])
    result["timed-one-device"] = hour_vector(
        [
            _step_term("Band2", eight, eight + second, "0.1"),
            _step_term("Band2", eight + second, eight + 2 * second, "0.2"),
        ]
    )
    result["timed-merge"] = hour_vector(
        [
            _step_term("Band2", eight, eight + 2 * second, "0.1"),
            _step_term("Band2", eight + second, eight + 3 * second, "0.2"),
            _step_term("Other", eight, eight + 3 * second, "0.25"),
        ]
    )
    result["timed-dp"] = hour_vector(
        [
            _step_term("Band2", eight, eight + second, "0.1"),
            _step_term("Other", eight + second, eight + 2 * second, "0.2"),
        ]
    )
    for case in _SELECTED_STEPS:
        result[f"selected-{case}"] = await _selected_traced_steps(case)
    return result


async def _selected_traced_steps(case: str) -> list:
    """The real selected build of 11 Oct; every traced hour decision it takes is recorded
    (inputs and count, resolved to fixture fields), and the cell's evidence resolved to its
    records."""
    from datetime import datetime, timedelta

    import time_machine
    from apple_norm_records import quantity
    from sqlalchemy import select

    from app.models.apple import AppleRawRecord
    from app.services.dashboard_views.selected_build import selected_build_context
    from app.services.providers import apple_steps

    A, T = _A(), _T()
    records = [*_SELECTED_STEPS[case], ("0.2", "09:00", 1, "Watch")]
    exports = [
        quantity(
            "StepCount",
            value,
            "count",
            datetime.fromisoformat(f"2026-10-11T{start}:00+00:00"),
            datetime.fromisoformat(f"2026-10-11T{start}:00+00:00") + timedelta(minutes=minutes),
            source=device,
        )
        for value, start, minutes, device in records
    ]
    hours: list = []
    inputs: list = []
    traced = apple_steps._traced_hour

    def recorded(terms, _traced=traced):
        count, proof = _traced(terms)
        hour = min(term.span[0] for term in terms).hour
        hours.append([hour, ratio(count)])
        inputs.extend(
            [
                hour,
                list(term.device),
                instant(term.span[0]),
                instant(term.span[1]),
                ratio(term.count),
            ]
            for term in terms
        )
        return count, proof

    async with T._sqlite_sessions() as sessions:
        with time_machine.travel(A.SNAPSHOT, tick=False):
            await A.load_archive(
                sessions,
                A.Archive({}, A._copy_export(*exports), {}, (A.day(12),)),
                A.Replay(f"selected-{case}"),
                choices=False,
            )
            apple_steps._traced_hour = recorded
            try:
                async with sessions() as session:
                    result = await selected_build_context(A.settings()).build(
                        session, A.day(12), "UTC"
                    )
            finally:
                apple_steps._traced_hour = traced
            async with sessions() as session:
                bodies = {
                    f"raw.apple.{identifier}.{sha}": body
                    for identifier, sha, body in await session.execute(
                        select(AppleRawRecord.id, AppleRawRecord.body_sha256, AppleRawRecord.body)
                    )
                }
    cell = result.selected["steps"]
    contributors = sorted(
        [
            bodies[ref].get("sourceName"),
            instant(datetime.fromisoformat(bodies[ref]["startDate"].replace(" +0000", "+00:00"))),
            bodies[ref].get("value"),
        ]
        for ref in cell.evidence.ids
    )
    return [cell.value, sorted(hours), sorted(inputs), contributors]


# ---------------------------------------------------------------------------------------------
# 18 · Apple daily bucket winners and day choice (P/apple_steps _daily_bucket_winners and
# _choose_days).

_WINNER_FIELDS = ("winning channel", "winner total", "chart (hour, value)")
_EXPORT_WINS = ("export", 0.3, [[11, 0.3]])
_HAE_WINS = ("hae", 0.30000000000000004, [[8, 0.1], [9, 0.2]])
_SLOTS_WIN = ("hae", 0.8, [[8, 0.1], [9, 0.7]])
_UNDIVIDED_WINS = ("hae", 0.8, [])
_WINNER_VARIANTS = ("18/winners", "18/days", "18/ge", "18/priority")
row(
    "18",
    modules=("app.services.providers.apple_steps",),
    variants=_WINNER_VARIANTS,
    **{
        # Prepared exact slot counts enter the channel comparison directly (rows 16 and 17
        # change only how those counts are produced).
        "export-tie": Case(_WINNER_FIELDS, _EXPORT_WINS, _HAE_WINS, (("18/winners", _HAE_WINS),)),
        "undivided-competition": Case(
            _WINNER_FIELDS,
            _SLOTS_WIN,
            _UNDIVIDED_WINS,
            (("18/winners", _UNDIVIDED_WINS), ("18/ge", _UNDIVIDED_WINS)),
        ),
        "tenth-rounding": Case(
            ("day total", "chart (hour, value)"),
            (0.0, [[11, 0.2]]),
            (0.0, [[11, 0.1]]),
            (("18/days", (0.0, [[11, 0.1]])),),
        ),
        "explicit-priority": Case(
            ("winning channel",), ("export",), ("export",), (("18/priority", ("archive",)),)
        ),
        # Europe/Brussels 2026-10-25: label 02 twice (fold 0 = UTC 00, fold 1 = UTC 01), a
        # rival of .05 in the first fold, with and without an HAE daily of .25.
        "fold-bucket": Case(
            _WINNER_FIELDS,
            ("hae", 0.3, [[2, 0.3]]),
            ("hae", 0.30000000000000004, [[2, 0.30000000000000004]]),
            (("18/winners", ("hae", 0.30000000000000004, [[2, 0.30000000000000004]])),),
        ),
        "fold-nonbucket": Case(
            ("day total", "chart (hour, value)", "values reaching round"),
            (0.0, [[2, 0.3]], [[3, 10], [3, 10]]),
            (0.0, [[2, 0.3]], [0.30000000000000004, 0.30000000000000004]),
            (("18/days", (0.0, [[2, 0.3]], [0.30000000000000004, 0.30000000000000004])),),
        ),
        "nonbucket-tenths": Case(
            ("day total", "chart (hour, value)", "values reaching round"),
            (0.0, [[8, 0.1], [9, 0.2]], [[3, 10], [1, 10], [1, 5]]),
            (0.0, [[8, 0.1], [9, 0.2]], [0.30000000000000004, 0.1, 0.2]),
            (("18/days", (0.0, [[8, 0.1], [9, 0.2]], [0.30000000000000004, 0.1, 0.2])),),
        ),
    },
)
for _name in ("18", *_WINNER_VARIANTS):
    declare(_name, "app.services.providers.apple_steps")


@installer("18/winners")
def _install_18_winners(kit: Kit) -> None:
    from collections import defaultdict

    from app.apple.records import EXPORT
    from app.services.providers import apple_steps

    # Before the change, app/services/providers/apple_steps.py:484-513, _daily_bucket_winners: float
    # per-channel hour folds, set traversal, sum(chart.values()), (total, export, channel)
    # comparison; every competing operand, undivided weights included, as binary64.
    def make(original):
        def _daily_bucket_winners(hours, counts, undivided):
            kit.hit("18.winners")
            bucket_days = {day for day, _ in undivided} | {
                day for (_, day, _, _), terms in hours.items() if any(t.daily for t in terms)
            }
            by_channel = defaultdict(lambda: defaultdict(float))
            for (channel, day, hour, _), count in counts.items():
                if day in bucket_days:
                    by_channel[day, channel][hour] += float(count)
            winners = {}
            for day, channel in by_channel.keys() | undivided.keys():
                chart = by_channel.get((day, channel), {})
                total = sum(chart.values())
                daily = undivided.get((day, channel))
                if daily and (not chart or max(map(float, daily.values())) > total):
                    total, chart = max(map(float, daily.values())), {}
                current = winners.get(day)
                if current is None or (total, channel == EXPORT, channel or "") > (
                    current[0],
                    current[1] == EXPORT,
                    current[1] or "",
                ):
                    winners[day] = total, channel, chart
            return winners

        return _daily_bucket_winners

    kit.substitute(apple_steps, "_daily_bucket_winners", make)
    kit.need("18.winners")


@installer("18/days")
def _install_18_days(kit: Kit) -> None:
    from app.services.providers import apple_steps

    # Before the change, apple_steps.py:515-543, _choose_days: float chart folds, float day sums and
    # round(total), round(hour, 1) on binary64 values.
    kit.clone(
        apple_steps,
        "_choose_days",
        edits=(
            Splice(
                "charts: dict[date, dict[int, Fraction]] = "
                "defaultdict(lambda: defaultdict(Fraction))",
                "charts = defaultdict(lambda: defaultdict(float))",
                "18.chart-zero",
                kind="stmt",
            ),
            Splice(
                "charts[day][hour] += counts[key]",
                "charts[day][hour] += float(counts[key])",
                "18.chart",
                kind="stmt",
            ),
            Splice(
                "totals = {day: sum(chart.values(), Fraction()) for day, chart in charts.items()}",
                "totals = {day: sum(map(float, chart.values())) for day, chart in charts.items()}",
                "18.day-sum",
                kind="stmt",
            ),
        ),
    )


@installer("18/ge")
def _install_18_ge(kit: Kit) -> None:
    from app.services.providers import apple_steps

    # Neighbour: an undivided total also wins an exact tie with the slots.
    kit.clone(
        apple_steps,
        "_daily_bucket_winners",
        edits=(Splice("max(daily.values()) > total", "max(daily.values()) >= total", "18.ge"),),
    )


@installer("18/priority")
def _install_18_priority(kit: Kit) -> None:
    from app.services.providers import apple_steps

    # Neighbour: no explicit Export priority, so an earlier channel keeps an exact tie.
    kit.clone(
        apple_steps,
        "_daily_bucket_winners",
        edits=(
            Splice(
                "(total, channel == EXPORT) > (current[0], current[1] == EXPORT)",
                "total > current[0]",
                "18.priority",
            ),
        ),
    )


@installer("18")
def _install_18(kit: Kit) -> None:
    _install_18_winners(kit)  # before the _choose_days clone copies the module globals
    _install_18_days(kit)


ROUND_SEEN: list = []


def _round_spy(stack) -> None:
    """A delegating round bound in apple_steps before any install (clones copy it)."""
    import builtins

    from app.services.providers import apple_steps

    def round(number, *digits):  # noqa: A001 - shadows the builtin in apple_steps only
        ROUND_SEEN.append(number)
        return builtins.round(number, *digits)

    assert "round" not in vars(apple_steps)
    apple_steps.round = round  # type: ignore[attr-defined]
    stack.callback(delattr, apple_steps, "round")


PRE_HOOKS.append(_round_spy)


def _exact_hour_count(terms, traced):
    """Prepared one-term hours: their exact count, independently of rows 16 and 17."""
    from fractions import Fraction

    return sum((term.count for term in terms), Fraction()), None


@observer("18")
async def _observe_18() -> dict[str, list]:
    from fractions import Fraction

    from support import daily_validity_sleep as V

    from app.apple.records import EXPORT, HAE
    from app.services.providers import apple_steps

    day = V.DAY
    eight = V.clock("08:00:00")
    hour = __import__("datetime").timedelta(hours=1)

    def term(device, start, end, count, timed=True):
        return apple_steps._StepTerm((device, None), (start, end), Fraction(count), timed, False)

    def winners_on(civil, counts, undivided):
        hours = {key: [term("Phone", eight, eight + hour, value)] for key, value in counts.items()}
        found = apple_steps._daily_bucket_winners(hours, counts, undivided)
        total, channel, chart = found[civil]
        chart_pairs = [[h, float(v)] for h, v in sorted(chart.items())]
        return [channel, float(total), chart_pairs]

    def winners(counts, undivided):
        return winners_on(day, counts, undivided)

    band = {("Band", None): Fraction(3, 10)}
    result = {
        "export-tie": winners(
            {
                (HAE, day, 8, 0): Fraction(1, 10),
                (HAE, day, 9, 0): Fraction(2, 10),
                (EXPORT, day, 11, 0): Fraction(3, 10),
            },
            {(day, HAE): band},
        ),
        "undivided-competition": winners(
            {(HAE, day, 8, 0): Fraction(1, 10), (HAE, day, 9, 0): Fraction(7, 10)},
            {(day, HAE): {("Band", None): Fraction(8, 10)}},
        ),
    }
    hour_count = apple_steps._hour_count
    apple_steps._hour_count = _exact_hour_count
    try:
        totals, chart = apple_steps._choose_days(
            {(EXPORT, day, 11, 0): [term("Watch", eight, eight, "0.15", timed=False)]}, {}, day
        )
    finally:
        apple_steps._hour_count = hour_count
    result["tenth-rounding"] = [
        totals.get(day),
        [[h, v] for h, v in enumerate(chart) if v is not None],
    ]
    daily: Any = {
        (day, "archive"): {("invented", None): Fraction(3, 10)},
        (day, EXPORT): {("invented", None): Fraction(3, 10)},
    }
    result["explicit-priority"] = [apple_steps._daily_bucket_winners({}, {}, daily)[day][1]]
    fold = __import__("datetime").date(2026, 10, 25)
    rival = "phone"
    result["fold-bucket"] = winners_on(
        fold,
        {
            (HAE, fold, 2, 0): Fraction(1, 10),
            (HAE, fold, 2, 1): Fraction(2, 10),
            (rival, fold, 2, 0): Fraction(5, 100),
        },
        {(fold, HAE): {("Band", None): Fraction(25, 100)}},
    )

    def chosen(civil, slots):
        hours = {key: [term("Band", eight, eight + hour, value)] for key, value in slots.items()}
        hour_count = apple_steps._hour_count
        apple_steps._hour_count = _exact_hour_count
        ROUND_SEEN.clear()
        try:
            totals, chart = apple_steps._choose_days(hours, {}, civil)
        finally:
            apple_steps._hour_count = hour_count
        reached = [ratio(value) if isinstance(value, Fraction) else value for value in ROUND_SEEN]
        return [
            totals.get(civil),
            [[h, v] for h, v in enumerate(chart) if v is not None],
            reached,
        ]

    result["fold-nonbucket"] = chosen(
        fold,
        {(HAE, fold, 2, 0): "0.1", (HAE, fold, 2, 1): "0.2", (rival, fold, 2, 0): "0.05"},
    )
    result["nonbucket-tenths"] = chosen(day, {(HAE, day, 8, 0): "0.1", (HAE, day, 9, 0): "0.2"})
    return result


# ---------------------------------------------------------------------------------------------
# 19 · Google summary candidate order (I/google_summary_values._summary_order, both the live
# candidate stream and the paid replay ranks).

# E2's civil candidates are a union subquery.
_CIVIL = ["column", ["alias", "CompoundSelect"], "civil_day"]
_SUMMARY_KEY = ["column", "raw_health_data", "google_data_point_id"]
_RECENCY = ["case", 1]
_GOOGLE_SUMMARY_ORDER = [
    _CIVIL,
    ["nulls_last", _RECENCY],
    ["nulls_last", ["collate", "BINARY", _SUMMARY_KEY]],
    ["column", "raw_health_data", "id"],
]
_GOOGLE_SUMMARY_OLD = [_CIVIL, _RECENCY, _SUMMARY_KEY]
_GOOGLE_SUMMARY_COLLATION = [
    _CIVIL,
    ["nulls_last", _RECENCY],
    ["nulls_last", _SUMMARY_KEY],
    ["column", "raw_health_data", "id"],
]
_GOOGLE_SUMMARY_NOCASE = [
    _CIVIL,
    ["nulls_last", _RECENCY],
    ["nulls_last", ["collate", "NOCASE", _SUMMARY_KEY]],
    ["column", "raw_health_data", "id"],
]


def _summary_order_case(order, sighting_eligible, sighting_winner):
    """(order, eligible values, winner, rivals, winner owner) at equal sighting, then after
    the Z refetch, for the raw and the projected path."""
    paths = []
    for _ in ("raw", "projected"):
        paths.append([order, sighting_eligible, sighting_winner[0], 2, sighting_winner[1]])
        paths.append([order, [62.0, 61.0], 61.0, 2, 0])
    return tuple(paths)


_SIGHTING = ([61.0, 62.0], (62.0, 1))
_NOCASE = ([62.0, 61.0], (61.0, 0))
row(
    "19",
    modules=("app.services.interpretation.google_summary_values",),
    variants=("19/collation", "19/nocase"),
    **{
        rank: Case(
            (
                "raw equal sighting",
                "raw after refetch",
                "projected equal sighting",
                "projected after refetch",
            ),
            _summary_order_case(_GOOGLE_SUMMARY_ORDER, *_SIGHTING),
            _summary_order_case(_GOOGLE_SUMMARY_OLD, *_SIGHTING),
            (
                ("19/collation", _summary_order_case(_GOOGLE_SUMMARY_COLLATION, *_SIGHTING)),
                ("19/nocase", _summary_order_case(_GOOGLE_SUMMARY_NOCASE, *_NOCASE)),
            ),
        )
        for rank in ("forward", "reverse")
    },
)
for _name in ("19", "19/collation", "19/nocase"):
    declare(_name, "app.services.interpretation.google_summary_values")


def _summary_order_install(kit: Kit, branch: str, rebuild) -> None:
    from app.models.state import RawHealthData
    from app.services.interpretation import google_summary_values

    def make(original):
        def _summary_order(session, raw, day_key):
            terms = original(session, raw, day_key)
            shapes = [clause_shape(term) for term in terms]
            if (
                [shape[0] for shape in shapes] != ["column", "nulls_last", "nulls_last", "column"]
                or shapes[2] != ["nulls_last", ["collate", "BINARY", _SUMMARY_KEY]]
                and shapes[2] != ["nulls_last", ["collate", "C", _SUMMARY_KEY]]
            ):
                raise AnchorNotFound(f"anchor not found: 19 order {shapes} at {_stack_sha()}")
            kit.hit(branch)
            return rebuild(terms, RawHealthData.google_data_point_id)

        return _summary_order

    kit.substitute(google_summary_values, "_summary_order", make)
    kit.need(branch)


@installer("19")
def _install_19(kit: Kit) -> None:
    # Before the change, app/services/interpretation/google_summary_values.py:143-147: civil day,
    # recency
    # and the bare K, without the raw ID; E2's civil candidate relation is kept.
    _summary_order_install(kit, "19.order", lambda t, key: (t[0], t[1].element, key))


@installer("19/collation")
def _install_19_collation(kit: Kit) -> None:
    # Only the explicit K collation is removed; null policy and raw ID stay.
    _summary_order_install(kit, "19.collation", lambda t, key: (t[0], t[1], key.nulls_last(), t[3]))


@installer("19/nocase")
def _install_19_nocase(kit: Kit) -> None:
    # Neighbour: a case-insensitive K.
    _summary_order_install(
        kit, "19.nocase", lambda t, key: (t[0], t[1], key.collate("NOCASE").nulls_last(), t[3])
    )


@observer("19")
async def _observe_19() -> dict[str, list]:
    from contextlib import asynccontextmanager
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    import time_machine
    from derived_records import DAY as google_day
    from derived_records import store, summary
    from support.daily_determinism import ranked

    from app.services.archive import storage
    from app.services.interpretation import google_daily_readers
    from app.services.interpretation.google_daily_readers import read_summaries
    from app.services.readers import ArchiveTrace, DashboardSources, daily_window

    kind, metric, source = "daily-resting-heart-rate", "resting_bpm", "FITBIT"
    T = _T()
    result = {}
    for rank in ("forward", "reverse"):
        reverse = rank == "reverse"
        upper = summary(kind, "Z", beatsPerMinute=61)
        lower = summary(kind, "a", beatsPerMinute=62)
        rejected = summary(kind, "z", beatsPerMinute=0)
        records = (upper, lower, rejected)
        ranks = {record["name"]: ranked(index, reverse) for index, record in enumerate(records)}
        make = storage._raw_row

        def build(spec, item, *args, _make=make, _ranks=ranks, **kwargs):
            return {**_make(spec, item, *args, **kwargs), "id": _ranks[item.record["name"]]}

        vectors: dict[tuple[str, bool], list] = {}
        async with T._sqlite_sessions() as sessions:
            with time_machine.travel(_A().SNAPSHOT, tick=False) as clock:
                storage._raw_row = build
                try:
                    await store(sessions, kind, *(reversed(records) if reverse else records))
                finally:
                    storage._raw_row = make
                window = daily_window(google_day, 1, ZoneInfo("UTC"))
                for refetch in (False, True):
                    if refetch:
                        clock.shift(timedelta(seconds=1))
                        storage._raw_row = build
                        try:
                            await store(sessions, kind, upper)
                        finally:
                            storage._raw_row = make
                    for projected in (False, True):
                        async with sessions() as session:
                            sources = DashboardSources(
                                metrics=(metric,), project_google_summaries=projected
                            )
                            trace = ArchiveTrace(decoded_summaries={})
                            reads: dict = {}
                            yielded: list[float] = []
                            candidates = google_daily_readers.summary_candidates

                            async def recorded(
                                *args, _candidates=candidates, _yielded=yielded, **kwargs
                            ):
                                async for item in _candidates(*args, **kwargs):
                                    _yielded.append(float(item[2].value))
                                    yield item

                            google_daily_readers.summary_candidates = recorded
                            try:
                                with capture_statements(session) as shapes:
                                    await read_summaries(
                                        session, window, sources, reads, trace=trace
                                    )
                            finally:
                                google_daily_readers.summary_candidates = candidates
                            key = google_day, metric, source
                            [witness] = trace.scalars[key].ids
                            order = [
                                shape for shape in shapes if shape and shape[0][-1] == "civil_day"
                            ]
                            vectors[("projected" if projected else "raw"), refetch] = [
                                order[-1] if order else None,
                                yielded,
                                reads[source].days[google_day][metric].value,
                                cast(dict, trace.decoded_summaries)[key],
                                _ranked_index(witness, reverse, 3),
                            ]
        result[rank] = [
            vectors["raw", False],
            vectors["raw", True],
            vectors["projected", False],
            vectors["projected", True],
        ]
    del asynccontextmanager
    return result


# ---------------------------------------------------------------------------------------------
# 20 · Consumer order: input index, Apple scalar loops, retry order and the duplicate-size rule
# (R/health_evidence.DailyInputBudget, P/apple_readers, D/dashboard_daily).

_SCALAR_ORDER = ["resting_bpm", "hrv_ms", "spo2"]
_SCALAR_ORDER_SEED1 = ["hrv_ms", "resting_bpm", "spo2"]  # set intersection at PYTHONHASHSEED=1
_RETRY = ["steps", "resting_bpm", "hrv_ms"]
_RETRY_SEED1 = ["hrv_ms", "steps", "resting_bpm"]  # list(set(...)) at PYTHONHASHSEED=1
_INCONSISTENT = "DailyInputLimit: input_budget_exceeded: inconsistent_input_size"
_ORDER_VARIANTS = ("20/index", "20/preflight", "20/read", "20/retry", "20/size")
_PAIR = [["sleep_sessions", "a", 5, []], ["steps", "z", 3, []]]
_TRIAL = [["raw", "1", 10, ["apple.hrv_ms", "apple.steps"]], ["raw", "2", 10, ["apple.steps"]]]
_RETRY_CLEAN = (
    _RETRY,
    ["hrv_ms", "steps"],
    _RETRY,
    ["steps", "resting_bpm"],
    ["resting_bpm", "steps"],
    _RETRY,
    ["resting_bpm", "steps"],
)
_RETRY_OLD = (
    _RETRY_SEED1,
    ["hrv_ms", "steps"],
    _RETRY_SEED1,
    ["hrv_ms", "steps"],
    ["hrv_ms", "steps"],
    _RETRY_SEED1,
    ["hrv_ms", "steps"],
)


def _order_case(fields, clean, old, *names, partial=()):
    variants = [(name, old) for name in names] + list(partial)
    return Case(fields, clean, old, tuple(variants))


row(
    "20",
    modules=(
        "app.services.readers.health_evidence",
        "app.services.providers.apple_readers",
        "app.services.dashboard_views.dashboard_daily",
    ),
    variants=_ORDER_VARIANTS,
    **{
        "index-pair": _order_case(
            ("member rows", "count", "bytes"), (_PAIR, 2, 8), (_PAIR[::-1], 2, 8), "20/index"
        ),
        "committed-trial": _order_case(
            ("member rows", "count", "bytes"), (_TRIAL, 2, 20), (_TRIAL[::-1], 2, 20), "20/index"
        ),
        "repeated-size": _order_case(
            ("outcome", "count", "bytes"), (_INCONSISTENT, 2, 20), ("accepted", 2, 20), "20/size"
        ),
        "apple-visits": _order_case(
            (
                "preflight visits",
                "read visits",
                "exact admission",
                "one row short refused",
                "one byte short refused",
            ),
            (_SCALAR_ORDER, _SCALAR_ORDER, [6, True], True, True),
            (_SCALAR_ORDER_SEED1, _SCALAR_ORDER_SEED1, [6, True], True, True),
            partial=(
                ("20/preflight", (_SCALAR_ORDER_SEED1, _SCALAR_ORDER, [6, True], True, True)),
                ("20/read", (_SCALAR_ORDER, _SCALAR_ORDER_SEED1, [6, True], True, True)),
            ),
        ),
        "retry": _order_case(
            (
                "set order",
                "tuple order",
                "admission single trials",
                "admission accepted",
                "admission inputs",
                "scoped Apple single trials",
                "scoped Apple inputs",
            ),
            _RETRY_CLEAN,
            _RETRY_OLD,
            "20/retry",
        ),
    },
)
for _name in ("20", *_ORDER_VARIANTS):
    declare(
        _name,
        "app.services.readers.health_evidence",
        "app.services.providers.apple_readers",
        "app.services.dashboard_views.dashboard_daily",
    )


@installer("20/index")
def _install_20_index(kit: Kit) -> None:
    from app.services.readers import health_evidence

    # Before the change, app/services/interpretation/canonical_daily.py:712-720: member rows in the
    # budget's insertion order, scopes sorted.
    def make(original):
        def member_rows(self):
            kit.hit("20.index")
            return tuple(
                (
                    table,
                    str(identifier),
                    size,
                    tuple(sorted(self.memberships.get((table, identifier), ()))),
                )
                for (table, identifier), size in self.inputs.items()
            )

        return member_rows

    kit.substitute(health_evidence.DailyInputBudget, "member_rows", make)
    kit.need("20.index")


@installer("20/size")
def _install_20_size(kit: Kit) -> None:
    from app.services.readers import health_evidence

    # Before the change, app/services/readers/health_evidence.py:214-230, DailyInputBudget.add: a
    # key
    # already charged only gained the scope; a different repeated size was ignored.
    def make(original):
        def add(self, table, identifier, size, *, scope=None):
            key = table, identifier
            if key not in self.inputs:
                return original(self, table, identifier, size, scope=scope)
            kit.hit("20.size")
            if scope := scope or self._active_scope:
                self.memberships.setdefault(key, set()).add(scope)
            return None

        return add

    kit.substitute(health_evidence.DailyInputBudget, "add", make)
    kit.need("20.size")


def _scalar_loop(kit: Kit, name: str, branch: str) -> None:
    from app.services.providers import apple_readers

    # Before the change, app/services/providers/apple_readers.py:134,154:
    #     for metric in _SCALARS.keys() & set(metrics):
    kit.clone(
        apple_readers,
        name,
        edits=(Splice("_SCALARS", "_SCALARS.keys() & set(metrics)", branch, kind="for-iter"),),
    )


installer("20/preflight")(lambda kit: _scalar_loop(kit, "preflight_daily", "20.preflight"))
installer("20/read")(lambda kit: _scalar_loop(kit, "daily_values", "20.read"))


@installer("20/retry")
def _install_20_retry(kit: Kit) -> None:
    from app.services.dashboard_views import dashboard_daily

    # Before the change, app/services/dashboard_views/dashboard_daily.py:195-208,245-249:
    #     for metric in calendar.sources.metrics (a set in its own iteration order)
    def make(original):
        def _metric_retry_order(metrics):
            kit.hit("20.retry")
            return metrics

        return _metric_retry_order

    kit.substitute(dashboard_daily, "_metric_retry_order", make)
    kit.need("20.retry")


@installer("20")
def _install_20(kit: Kit) -> None:
    for name in _ORDER_VARIANTS:
        INSTALLERS[name](kit)


async def _priced_archive_trials(entry: str) -> list:
    """Three synthetic 10-byte rows (table raw, identifier equal to the metric), budget 2/20."""
    from dataclasses import replace

    from app.services.dashboard_views import dashboard_daily
    from app.services.readers import (
        CalendarRead,
        DailyInputBudget,
        DashboardSources,
        TracedArchiveReaders,
        daily_window,
    )

    trials: list[list[str]] = []

    async def preflight(session, window, calendar, budget):
        metrics = list(calendar.sources.metrics)
        trials.append(sorted(metrics) if len(metrics) > 1 else metrics)
        for metric in metrics:
            budget.add("raw", metric, 10)

    async def traced(session, window, calendar, *, trace):
        return []

    archive = TracedArchiveReaders(name="priced", traced_daily=traced, preflight_daily=preflight)
    zone = _utc()
    day = __import__("datetime").date(2026, 9, 29)
    calendar = CalendarRead(day, zone, DashboardSources(metrics=set(_RETRY)))
    budget = DailyInputBudget(2, 20)
    trace = dashboard_daily.DailyTrace(budget=budget, scope_budget=True)
    window = daily_window(day, 1, zone)
    if entry == "admit":
        admitted = await dashboard_daily._admit_archive(
            cast(Any, None), archive, window, calendar, trace
        )
        accepted = list(admitted.sources.metrics)
    else:
        await dashboard_daily._read_scoped_apple(
            cast(Any, None), archive, window, calendar, trace, budget
        )
        accepted = None
    assert trials[0] == sorted(_RETRY), trials  # the initial combined trial
    inputs = sorted(str(identifier) for _, identifier in budget.inputs)
    del replace
    return [[metric for [metric] in trials[1:]], accepted, inputs]


@observer("20")
async def _observe_20() -> dict[str, list]:
    import time_machine
    from sqlalchemy import select

    from app.models.apple import AppleRawRecord
    from app.services.dashboard_views import dashboard_daily
    from app.services.providers import apple_readers
    from app.services.readers import (
        ArchiveTrace,
        CalendarRead,
        DailyInputBudget,
        DailyInputLimit,
        DashboardSources,
        daily_window,
    )

    result = {}
    budget = DailyInputBudget(2, 8)
    budget.add("steps", "z", 3)
    budget.add("sleep_sessions", "a", 5)
    result["index-pair"] = [
        [list(item[:3]) + [list(item[3])] for item in budget.member_rows()],
        len(budget.inputs),
        budget.size,
    ]
    parent = DailyInputBudget(2, 20)
    trial = DailyInputBudget(2, 20, parent)
    with trial.scope("apple", "steps"):
        trial.add("raw", "2", 10)
        trial.add("raw", "1", 10)
    trial.commit()
    second = DailyInputBudget(2, 20, parent)
    with second.scope("apple", "hrv_ms"):
        second.add("raw", "1", 10)
    second.commit()
    result["committed-trial"] = [
        [list(item[:3]) + [list(item[3])] for item in parent.member_rows()],
        len(parent.inputs),
        parent.size,
    ]
    repeated = DailyInputBudget(2, 20)
    with repeated.scope("apple", "steps"):
        repeated.add("raw", "2", 10)
        repeated.add("raw", "1", 10)
        try:
            repeated.add("raw", "1", 11)
            outcome = "accepted"
        except DailyInputLimit as error:
            outcome = f"DailyInputLimit: {error.args[0]}"
    result["repeated-size"] = [outcome, len(repeated.inputs), repeated.size]

    A, T = _A(), _T()
    metrics = ("resting_bpm", "hrv_ms", "spo2")
    async with T._sqlite_sessions() as sessions:
        archive = A.Archive({}, A._apple_scalars(0, (19, 63, 31, 96)), {}, (A.day(0),))
        with time_machine.travel(A.SNAPSHOT, tick=False):
            await A.load_archive(sessions, archive, A.Replay("scalars"), choices=False)
        sizes = await T._expected_charges(sessions)
        async with sessions() as session:
            scalar_raw = {
                str(identifier)
                for identifier, body in await session.execute(
                    select(AppleRawRecord.id, AppleRawRecord.body)
                )
                if not str(body.get("type", "")).endswith("StepCount")
            }
        tables = {"resting_heart_rate", "heart_rate_variability", "oxygen_saturation"}
        keys = [
            key
            for key in sizes
            if key[0] in tables or (key[0] == "apple_raw_records" and key[1] in scalar_raw)
        ]
        exact = sum(sizes[key] for key in keys)
        zone = _utc()
        window = daily_window(A.day(0), 1, zone)
        calendar = CalendarRead(A.day(0), zone, DashboardSources(metrics=frozenset(metrics)))
        visits: list[str] = []

        class VisitedBudget(DailyInputBudget):
            """Records the Apple metric scopes in the order the preflight enters them."""

            def scope(self, archive, metric):
                visits.append(metric)
                return super().scope(archive, metric)

        async with sessions() as session:
            admitted = VisitedBudget(len(keys), exact)
            await apple_readers.preflight_daily(session, window, calendar, admitted)
            preflight_visits = [metric for metric in visits if metric in metrics]
            refusals = []
            for smaller in (
                DailyInputBudget(len(keys) - 1, exact),
                DailyInputBudget(len(keys), exact - 1),
            ):
                try:
                    await apple_readers.preflight_daily(session, window, calendar, smaller)
                    refusals.append(False)
                except DailyInputLimit:
                    refusals.append(True)
            # The read publishes each scalar's trace entry in its visit order.
            trace = ArchiveTrace()
            await apple_readers.daily_values(session, window, zone, metrics, trace=trace)
            reads = [metric for (_, metric, _) in trace.scalars if metric in metrics]
        result["apple-visits"] = [
            preflight_visits,
            reads,
            [len(admitted.inputs), admitted.size == exact],
            *refusals,
        ]
    admit = await _priced_archive_trials("admit")
    scoped = await _priced_archive_trials("scoped")
    order = dashboard_daily._metric_retry_order
    result["retry"] = [
        list(order(set(_RETRY))),
        list(order(("hrv_ms", "steps"))),
        admit[0],
        admit[1],
        admit[2],
        scoped[0],
        scoped[2],
    ]
    return result


# ---------------------------------------------------------------------------------------------
# 21 · Legacy day coverage (S legacy_series).
# Re-resolved at the end of the previous stage (final): the legacy coverage decision is still
# taken in interpretation_series.legacy_series, now over the sealed members' spans
# (_member_spans(group["sealed"])); callers S.interpretation_series and dashboard_baseline.
# Evidence: baseline reason incomplete_interval_coverage on the default and streams bases.

_COVERAGE_FIELDS = (
    "default (value, incomplete)",
    "streams (value, incomplete)",
    "selected (value, incomplete)",
    "default covered seconds before its comparison",
)
row(
    "21",
    modules=("app.services.interpretation.interpretation_series",),
    variants=("21/complete",),
    **{
        "three-records": Case(
            _COVERAGE_FIELDS,
            ([3.0, False], [3.0, False], [3.0, False], [86400.0]),
            ([3.0, True], [3.0, True], [3.0, False], [86399.99999999999]),
            (("21/complete", ([3.0, False], [3.0, False], [3.0, False], [86400.0])),),
        ),
        "one-microsecond-short": Case(
            _COVERAGE_FIELDS,
            ([1.0, True], [1.0, True], [1.0, True], [86399.999999]),
            ([1.0, True], [1.0, True], [1.0, True], [86399.999999]),
            (("21/complete", ([1.0, False], [1.0, False], [1.0, True], [86399.999999])),),
        ),
        "sorted-union-gap": Case(
            _COVERAGE_FIELDS,
            ([2.0, True], [2.0, True], [2.0, True], [86399.0]),
            ([2.0, True], [2.0, True], [2.0, True], [86399.0]),
            (("21/complete", ([2.0, False], [2.0, False], [2.0, True], [86399.0])),),
        ),
    },
)
for _name in ("21", "21/complete"):
    declare(_name, "app.services.interpretation.interpretation_series")


@installer("21")
def _install_21(kit: Kit) -> None:
    from app.services.interpretation import interpretation_series

    # Before the change, app/services/interpretation/interpretation_series.py:320-326, legacy
    # series:
    #     covered += max(0, (min(b, stop) - max(a, left)).total_seconds())
    #     if covered < (stop - left).total_seconds()
    kit.clone(
        interpretation_series,
        "legacy_series",
        edits=(
            Splice(
                "covered += max(0, microseconds(min(b, stop) - max(a, left)))",
                "covered += max(0, (min(b, stop) - max(a, left)).total_seconds())",
                "21.fold",
                kind="stmt",
            ),
            Splice(
                "covered < microseconds(stop - left)",
                "covered < (stop - left).total_seconds()",
                "21.compare",
            ),
        ),
    )


@installer("21/complete")
def _install_21_complete(kit: Kit) -> None:
    from app.services.interpretation import interpretation_series

    # Neighbour: every legacy day counts as complete.
    kit.clone(
        interpretation_series,
        "legacy_series",
        edits=(Splice("covered < microseconds(stop - left)", "False", "21.complete"),),
    )


async def _store_steps(sessions, records) -> None:
    from derived_records import store

    await store(sessions, "steps", *records)


def _three_records():
    from datetime import timedelta

    from derived_records import T0, steps

    first_cut = T0 + timedelta(milliseconds=2)
    last_cut = T0 + timedelta(seconds=86399, milliseconds=998)
    return (
        steps("first", 1, T0, first_cut),
        steps("middle", 1, first_cut, last_cut),
        steps("last", 1, last_cut, T0 + timedelta(days=1)),
    )


async def _baselines(sessions) -> list:
    from interpretation_records import call

    # Final: the local ``covered`` of legacy_series, read at each line of that
    # function, is the integer microsecond fold over the sealed members' spans.
    from app.services.interpretation import interpretation_series

    finals: list = []
    state: dict[int, Any] = {}
    codes = _codes_named(interpretation_series.legacy_series, "legacy_series")

    def record(frame, event):
        key, value = id(frame), frame.f_locals.get("covered")
        previous = state.get(key)
        if value is not None:
            if value == 0 and previous:
                finals.append(previous)
            state[key] = value
        if event == "return" and state.get(key):
            finals.append(state.pop(key))

    vector: list = []
    for args in ({}, {"basis": "streams"}, {"basis": "selected"}):
        with watch_lines(codes, record) if not args else nullcontext():
            # The API's shortest lookback (14 days): every fixture record lies on the one
            # queried day, so the 42 further empty days of the default 56 add only builds.
            [baseline] = (
                await call(sessions, "baseline", metric="steps", lookback_days=14, **args)
            )["summaries"]
        vector.append(
            [baseline["value"], "incomplete_interval_coverage" in baseline["reason_codes"]]
        )
    # Integer microseconds now are converted once; the old fold's float seconds as they are.
    vector.append([value / 1_000_000 if isinstance(value, int) else value for value in finals])
    return vector


@observer("21")
async def _observe_21() -> dict[str, list]:
    from datetime import timedelta

    import time_machine
    from derived_records import T0, steps

    T = _T()
    result = {}
    later = T0 + timedelta(days=3)
    for name, records in (
        ("three-records", _three_records()),
        (
            "one-microsecond-short",
            (steps("short", 1, T0 + timedelta(microseconds=1), T0 + timedelta(days=1)),),
        ),
        (
            "sorted-union-gap",
            (
                steps("left", 1, T0, T0 + timedelta(seconds=43200)),
                steps("right", 1, T0 + timedelta(seconds=43201), T0 + timedelta(days=1)),
            ),
        ),
    ):
        async with T._sqlite_sessions() as sessions:
            with time_machine.travel(later, tick=False):
                await _store_steps(sessions, records)
                result[name] = await _baselines(sessions)
    return result


# ---------------------------------------------------------------------------------------------
# 22 · Selected sleep intervals with equal ends (J._sleep_intervals).
# Re-resolved (final): _sleep_intervals still orders the published group's
# sessions for display, called once from _verified_sleep_day after the gate compared the
# whole group with the replay's own. Evidence: the session order and main index of
# read_health action=sleep basis=selected (not the Umay daily transfer).

_INTERVAL_FIELDS = ("owners in interpretation order", "main owner")
row(
    "22",
    modules=("app.services.interpretation.interpretation_intraday",),
    **{
        # The group's sessions are fed in the fixed order x, y to the live callable, so an
        # upstream producer order (rows 02, 03, 10) cannot stand in for this ordering.
        "equal-ends-forward": Case(_INTERVAL_FIELDS, (["x", "y"], "x"), (["x", "y"], "x")),
        "equal-ends-reverse": Case(_INTERVAL_FIELDS, (["x", "y"], "x"), (["y", "x"], "x")),
        "distinct-starts-forward": Case(_INTERVAL_FIELDS, (["z", "a"], "z"), (["z", "a"], "z")),
        "distinct-starts-reverse": Case(_INTERVAL_FIELDS, (["z", "a"], "z"), (["z", "a"], "z")),
    },
)
declare("22", "app.services.interpretation.interpretation_intraday")


@installer("22")
def _install_22(kit: Kit) -> None:
    from app.services.interpretation import interpretation_intraday

    # Before the change, app/services/interpretation/interpretation_intraday.py:282-321:
    #     sorted(group.sessions, key=lambda row: (row.end, row.start, row.session_id))
    kit.clone(
        interpretation_intraday,
        "_sleep_intervals",
        edits=(
            Splice(
                "sorted(group.sessions, key=lambda row: (as_utc(datetime.fromisoformat(row.end)), "
                "as_utc(datetime.fromisoformat(row.start))))",
                "sorted(group.sessions, key=lambda row: (row.end, row.start, row.session_id))",
                "22.order",
            ),
        ),
    )


@observer("22")
async def _observe_22() -> dict[str, list]:
    from datetime import timedelta
    from uuid import UUID

    from derived_records import T0
    from interpretation_records import QUERY
    from support import daily_validity_sleep as V

    from app.services.interpretation import interpretation_intraday
    from app.services.umay.codex_health import read_health

    T = _T()
    result = {}
    one, two, four = (T0 + timedelta(hours=h) for h in (1, 2, 4))
    for name, rows in (
        ("equal-ends", (("x", one, 10800), ("y", one, 14400))),
        ("distinct-starts", (("a", two, 7200), ("z", one, 10800))),
    ):
        for rank in ("forward", "reverse"):
            reverse = rank == "reverse"
            keys = sorted((key for key, *_ in rows), reverse=reverse)
            owner_of = {str(UUID(int=index)): key for index, key in enumerate(keys, start=1)}
            calls: list = []
            live = interpretation_intraday._sleep_intervals

            def capture(*args, _calls=calls, _live=live):
                _calls.append(args)
                return _live(*args)

            async with T._sqlite_sessions() as sessions:
                await V.add_projections(
                    sessions,
                    [
                        V.projection(
                            key,
                            start,
                            four,
                            source_record_id=f"hae:{key}:night",
                            duration_seconds=value,
                        )
                        for key, start, value in rows
                    ],
                    reverse,
                )
                interpretation_intraday._sleep_intervals = capture
                try:
                    await read_health(
                        sessions,
                        {"action": "sleep", "basis": "selected", **QUERY},
                        settings=V.apple_settings(),
                    )
                finally:
                    interpretation_intraday._sleep_intervals = live
            if not calls:
                result[f"{name}-{rank}"] = [None, None]
                continue
            group, *rest = calls[0]

            def owner(session, _owner_of=owner_of):
                found = {
                    key
                    for uuid, key in _owner_of.items()
                    if any(uuid in item for item in session.evidence.ids)
                }
                return found.pop() if len(found) == 1 else None

            fixed = sorted(group.sessions, key=lambda session: owner(session) or "")
            by_id = {session.session_id: owner(session) for session in fixed}
            intervals = (
                interpretation_intraday._sleep_intervals(
                    group.model_copy(update={"sessions": tuple(fixed)}), *rest
                )
                or []
            )
            result[f"{name}-{rank}"] = [
                [by_id.get(item.session_id) for item in intervals],
                next(
                    (by_id.get(item.session_id) for item in intervals if item.role == "main"), None
                ),
            ]
    return result


# ---------------------------------------------------------------------------------------------
# 23 · Intraday step cells (J _step_rate, _step_cells, _intraday_plans; I/interpretation_cells).
# Re-resolved (final): _intraday_plans sorts the step rows before they are
# offered; _step_rate decides each offer's rate before the seal and the sealed term carries
# it to _activate (details["rate"]); _step_cells reduces the activated plan. Evidence:
# read_health action=intraday step summaries and direct _step_cells on prepared plans.

_INTRADAY_FIELDS = ("day", "supported", "conflict", "gap", "mean", "evidence records")
_FMLE = ["synthetic/steps/first", "synthetic/steps/middle", "synthetic/steps/last"]
_FULL_CLEAN = (86400.0, 86400.0, 0.0, 0.0, 3.472222222222222e-05, _FMLE)
_FULL_SUPPORT = (
    86400.0,
    86399.99999999999,
    0.0,
    1.4551915228366852e-11,
    3.472222222222222e-05,
    _FMLE,
)
_INTRADAY_VARIANTS = ("23/support", "23/weighted", "23/rate", "23/order")
_TINY_FIELDS = ("cell value", "mean", "supported", "gap")
row(
    "23",
    modules=("app.services.interpretation.interpretation_intraday",),
    variants=_INTRADAY_VARIANTS,
    **{
        "full-day": Case(
            _INTRADAY_FIELDS,
            _FULL_CLEAN,
            (
                86400.0,
                86399.99999999999,
                0.0,
                1.4551915228366852e-11,
                3.472222222222223e-05,
                _FMLE[::-1],
            ),
            (("23/support", _FULL_SUPPORT), ("23/order", (*_FULL_CLEAN[:5], _FMLE[::-1]))),
        ),
        "positive-conflict": Case(
            ("duration", "supported", "conflict", "gap", "mean"),
            (0.3, 0.0, 0.3, 0.0, None),
            (0.3, 0.0, 0.30000000000000004, -5.551115123125783e-17, None),
            (("23/support", (0.3, 0.0, 0.30000000000000004, -5.551115123125783e-17, None)),),
        ),
        "seven-one": Case(
            ("duration", "supported", "conflict", "gap", "mean"),
            (8.0, 8.0, 0.0, 0.0, 3.75),
            (8.0, 8.0, 0.0, 0.0, 3.7500000000000004),
            (("23/weighted", (8.0, 8.0, 0.0, 0.0, 3.7500000000000004)),),
        ),
        "tiny-rate": Case(
            _TINY_FIELDS,
            (90.9090909090909, 90.9090909090909, 0.011, 86399.989),
            (90.90909090909092, 90.90909090909092, 0.011, 86399.989),
            (("23/rate", (90.90909090909092, 90.90909090909092, 0.011, 86399.989)),),
        ),
    },
)
for _name in ("23", *_INTRADAY_VARIANTS):
    declare(_name, "app.services.interpretation.interpretation_intraday")


def _step_cells_install(kit: Kit, *, support: bool, weighted: bool) -> None:
    from fractions import Fraction

    from app.core.daily_validity import publish_ratio
    from app.core.timeutil import microseconds
    from app.services.interpretation import interpretation_intraday
    from app.services.shared import finite_calculation

    # Before the change, app/services/interpretation/interpretation_intraday.py:567-600, the step
    # summary:
    #     seconds = (b - a).total_seconds(); supported += seconds; conflict += seconds;
    #     weighted += value * seconds; gap = duration - supported - conflict;
    #     mean = finite_calculation(weighted / supported, exact)
    def make(original):
        def _step_cells(plan, left, stop):
            cells = []
            supported = conflict = 0.0 if support else 0
            exact_supported = 0
            total: Any = 0.0 if weighted else Fraction()
            for a, b, state, rate in plan.cells():
                micros = microseconds(b - a)
                measure = (b - a).total_seconds() if support else micros
                if isinstance(rate, Fraction):
                    if support:
                        kit.hit("23.support")
                    supported += measure
                    exact_supported += micros
                    if weighted:
                        kit.hit("23.weighted")
                        total += float(rate) * measure
                    else:
                        total += rate * micros
                if state == "conflict":
                    conflict += measure
                cells.append(
                    dict(
                        start=a.isoformat(),
                        end=b.isoformat(),
                        state=state,
                        value=float(rate) if rate is not None else None,
                    )
                )
            if support:
                duration = (stop - left).total_seconds()
                published = (duration, supported, conflict, duration - supported - conflict)
            else:
                duration = microseconds(stop - left)
                published = tuple(
                    value / 1_000_000
                    for value in (duration, supported, conflict, duration - supported - conflict)
                )
            if not supported:
                mean = None
            elif weighted:
                operands = (total, supported)
                mean = finite_calculation(
                    total / supported, lambda: Fraction(operands[0]) / Fraction(operands[1])
                )
            else:
                mean = publish_ratio(total / exact_supported)
            return (cells, *published, mean)

        return _step_cells

    kit.substitute(interpretation_intraday, "_step_cells", make)
    kit.need(*(name for name, on in (("23.support", support), ("23.weighted", weighted)) if on))


installer("23/support")(lambda kit: _step_cells_install(kit, support=True, weighted=False))
installer("23/weighted")(lambda kit: _step_cells_install(kit, support=False, weighted=True))


@installer("23/rate")
def _install_23_rate(kit: Kit) -> None:
    from fractions import Fraction

    from app.services.interpretation import interpretation_intraday
    from app.services.shared import finite_scale

    # Before the change, interpretation_intraday.py:603, _day_plan:
    #     rate = finite_scale(value, 1, (b - a).total_seconds()) over the float count;
    # eligibility stays the live rule, the binary rate enters the plan exactly.
    def make(original):
        def _step_rate(value, included, duration):
            rate, code = original(value, included, duration)
            if rate is None:
                return rate, code
            kit.hit("23.rate")
            old = finite_scale(float(value), 1, duration / 1_000_000)
            return (Fraction.from_float(old) if old is not None else None), code

        return _step_rate

    kit.substitute(interpretation_intraday, "_step_rate", make)
    kit.need("23.rate")


@installer("23/order")
def _install_23_order(kit: Kit) -> None:
    from app.services.interpretation import interpretation_intraday

    # The step rows keep their loaded order: the one steps rows.sort statement is removed.
    kit.clone(
        interpretation_intraday,
        "_intraday_plans",
        edits=(
            Splice(
                "rows.sort(key=lambda raw: (raw.source_start_time, raw.source_end_time or "
                "raw.source_start_time, raw.google_data_point_id, raw.id))",
                "",
                "23.order",
                kind="stmt",
            ),
        ),
    )


@installer("23")
def _install_23(kit: Kit) -> None:
    _install_23_rate(kit)
    _step_cells_install(kit, support=True, weighted=True)
    _install_23_order(kit)


_LOADED_ORDER = {"synthetic/steps/last": 0, "synthetic/steps/middle": 1, "synthetic/steps/first": 2}


async def _intraday_summary(sessions) -> dict:
    from dataclasses import replace

    from interpretation_records import call

    from app.services.interpretation import interpretation_intraday

    plans = interpretation_intraday._intraday_plans

    def loaded_last_first(inputs, query, budget, *, builder=None):
        """Feed the loaded rows at the plan entry as last, middle, first."""
        rows = sorted(inputs.rows, key=lambda raw: _LOADED_ORDER.get(raw.google_data_point_id, 3))
        return plans(replace(inputs, rows=rows), query, budget, builder=builder)

    interpretation_intraday._intraday_plans = loaded_last_first
    try:
        [summary] = (await call(sessions, "intraday", data_type="steps"))["summaries"]
    finally:
        interpretation_intraday._intraday_plans = plans
    return summary


@observer("23")
async def _observe_23() -> dict[str, list]:
    from datetime import timedelta
    from fractions import Fraction

    import time_machine
    from derived_records import T0, steps

    from app.services.interpretation import interpretation_intraday
    from app.services.interpretation.interpretation_cells import CellPlan, IntradayBudget

    T = _T()
    later = T0 + timedelta(days=3)
    result = {}
    async with T._sqlite_sessions() as sessions:
        with time_machine.travel(later, tick=False):
            await _store_steps(sessions, _three_records())
            summary = await _intraday_summary(sessions)
    result["full-day"] = [
        summary["day_seconds"],
        summary["supported_seconds"],
        summary["conflict_seconds"],
        summary["gap_seconds"],
        summary["time_weighted_mean"],
        [row["record"] for row in summary["evidence"]],
    ]
    start = T0
    middle, stop = start + timedelta(milliseconds=100), start + timedelta(milliseconds=300)
    plan = CellPlan(start, stop, IntradayBudget(max_summaries=1))
    plan.add_span(start, stop, Fraction(1))
    plan.add_span(start, middle, Fraction(2))
    plan.add_span(middle, stop, Fraction(2))
    _, *values = interpretation_intraday._step_cells(plan, start, stop)
    result["positive-conflict"] = values
    eight = start + timedelta(seconds=8)
    plan = CellPlan(start, eight, IntradayBudget(max_summaries=1))
    plan.add_span(start, start + timedelta(seconds=7), Fraction(29, 7))
    plan.add_span(start + timedelta(seconds=7), eight, Fraction(1))
    _, *values = interpretation_intraday._step_cells(plan, start, eight)
    result["seven-one"] = values
    async with T._sqlite_sessions() as sessions:
        with time_machine.travel(later, tick=False):
            await _store_steps(sessions, (steps("tiny", 1, T0, T0 + timedelta(milliseconds=11)),))
            summary = await _intraday_summary(sessions)
    [cell] = (
        [cell for cell in summary["cells"] if cell["value"] is not None]
        if "cells" in summary
        else [None]
    )
    result["tiny-rate"] = [
        cell["value"] if cell else None,
        summary["time_weighted_mean"],
        summary["supported_seconds"],
        summary["gap_seconds"],
    ]
    return result


# ---------------------------------------------------------------------------------------------
# Wrong-credit installers: each must be rejected with its own category, never credited.


@installer("fault/06-correct-order")
def _fault_06_correct(kit: Kit) -> None:
    """The right order, but both Google trace values 8.0."""
    from dataclasses import replace

    from app.services.readers import ArchiveTrace

    def make(original):
        def add_sleep(self, day, source, item):
            kit.hit("fault.06")
            return original(self, day, source, replace(item, value=8.0))

        return add_sleep

    kit.substitute(ArchiveTrace, "add_sleep", make)


@installer("fault/14-no-publication")
def _fault_14_none(kit: Kit) -> None:
    """DailyBindings.add publishes nothing: no exception, but no historical overwrite either."""
    from app.services.providers import garmin_daily_input

    def make(original):
        def add(self, binding):
            kit.hit("fault.14")
            return None

        return add

    kit.substitute(garmin_daily_input.DailyBindings, "add", make)


@installer("fault/09-trace-suppressed")
def _fault_09_trace(kit: Kit) -> None:
    """Row 09's install with the Google trace callback suppressed."""
    from app.services.readers import ArchiveTrace

    INSTALLERS["09"](kit)

    def make(original):
        def add_sleep(self, day, source, item):
            if source != "FITBIT":
                return original(self, day, source, item)
            kit.hit("fault.09")
            return None

        return add_sleep

    kit.substitute(ArchiveTrace, "add_sleep", make)


@installer("fault/02-replay-only")
def _fault_02_replay(kit: Kit) -> None:
    """Row 02's order changed only where the replay hands its groups to the sleep view, not
    at the emission: the trace field stays clean, so the row is not credited."""
    from app.services.dashboard_views import selected_build

    def make(original):
        def _apple_inputs(result):
            kit.hit("02.replay-only")
            return tuple(reversed(original(result)))

        return _apple_inputs

    kit.substitute(selected_build, "_apple_inputs", make)
    kit.need("02.replay-only")


@installer("fault/unused-alias")
def _fault_unused_alias(kit: Kit) -> None:
    """A substitution on a binding nobody calls during observation."""
    from app.services.providers import apple_readers

    kit.substitute(apple_readers, "heart_rate_samples", lambda original: original)


@installer("fault/disconnected-branch")
def _fault_disconnected(kit: Kit) -> None:
    """Row 01's stage order with a required branch that is never reached."""
    INSTALLERS["01/order"](kit)
    kit.need("01.never-reached")


@installer("fault/anchor-missing")
def _fault_anchor_missing(kit: Kit) -> None:
    from app.services.providers import apple_steps

    kit.clone(
        apple_steps,
        "_choose_days",
        edits=(Splice("totals = None", "totals = {}", "fault.anchor", kind="stmt"),),
    )


@installer("fault/anchor-duplicate")
def _fault_anchor_duplicate(kit: Kit) -> None:
    from app.services.interpretation import sleep_timeline

    kit.clone(
        sleep_timeline,
        "_finish_timeline",
        edits=(Splice("", "", "fault.anchor", kind="unscale", count=1),),
    )


@installer("fault/wrong-signature")
def _fault_signature(kit: Kit) -> None:
    from app.services.providers import apple_sleep

    def make(original):
        def _stage_order(session, extra):
            return ()

        return _stage_order

    kit.substitute(apple_sleep, "_stage_order", make)


@installer("fault/16+18")
def _fault_double(kit: Kit) -> None:
    """An off-diagonal double installation."""
    INSTALLERS["16"](kit)
    INSTALLERS["18"](kit)


SWAPS = (
    ("16", "18"),
    ("18", "16"),
    ("02", "10"),
    ("10", "02"),
    ("06", "07"),
    ("07", "06"),
    ("21", "23"),
    ("23", "21"),
)


# ---------------------------------------------------------------------------------------------
# Oracle, rejection and watchdog contracts.


def test_map_contract():
    """Every row is declared, distinguishable and checked by a pure predicate."""
    assert sorted(MANIFEST) == list(ROWS) and sorted(OBSERVERS) == list(ROWS)
    for number, entry in MANIFEST.items():
        assert number in INSTALLERS and number in INSTALL_MODULES, number
        clean, old = entry.bundle(None), entry.bundle("old")
        assert wire(clean) != wire(old), f"row {number}: old equals clean"
        for case in entry.cases.values():
            assert len(case.clean) == len(case.old) == len(case.fields)
            for name, vector in case.variants:
                assert name in entry.variants and len(vector) == len(case.fields), (number, name)
        for name in entry.variants:
            assert name in INSTALLERS and name in INSTALL_MODULES, name
            bundle = entry.bundle(name)
            assert wire(bundle) not in (wire(clean), wire(old)), f"{name} is not distinct"
            assert matches(number, bundle) == name
        assert matches(number, clean) is None and matches(number, old) == "old"
        # One changed field of the old vector is not credit.
        first = next(iter(old))
        damaged = {**old, first: [*old[first][:-1], ["damaged"]]}
        assert matches(number, damaged) is None
        with pytest.raises(MapError, match="inventory"):
            matches(number, {key: value for key, value in old.items() if key != first})
    for left, right in PAIRS:
        assert left in MANIFEST and right in MANIFEST


def _frame_child(frame: dict | str, *, returncode: int = 0, stdout: bytes | None = None):
    text = frame if isinstance(frame, str) else json.dumps(frame) + "\n"
    return subprocess.CompletedProcess(
        [], returncode, stdout if stdout is not None else text.encode(), b""
    )


def _plan_frame(plan: dict, image: dict, receipts: dict) -> dict:
    return {
        "schema": SCHEMA,
        "nonce": plan["nonce"],
        "plan": plan,
        "revision": _stack_sha(),
        "modules": {},
        "scopes": [
            {
                "install": scope["install"],
                "rows": scope["rows"],
                "targets": ["t"],
                "required": ["t"],
                "receipts": receipts,
                "image": image,
            }
            for scope in plan["scopes"]
        ],
    }


def test_map_frame_validation_fails_closed():
    """Truncated, duplicate, foreign and incomplete frames are typed rejections."""
    plan = {"nonce": "n" * 32, "scopes": [{"install": "01", "rows": ["01"]}]}
    good = _plan_frame(plan, {"01": MANIFEST["01"].bundle("old")}, {"t": 1})
    frame = validate_frame(_frame_child(good), plan)
    assert evaluate(frame)[0]["bits"] == {"01": "old"}
    # Receipts never enter the predicate: relabelled receipts give the same bits.
    relabelled = json.loads(json.dumps(good))
    relabelled["scopes"][0]["receipts"] = {"t": 1, "other-site": 9}
    assert evaluate(validate_frame(_frame_child(relabelled), plan))[0]["bits"] == {"01": "old"}
    text = json.dumps(good)
    cases = {
        "frame": [
            _frame_child(text[: len(text) // 2]),
            _frame_child(text + "\n" + text + "\n"),
            _frame_child({**good, "nonce": "x" * 32}),
            _frame_child({**good, "extra": 1}),
        ],
        "exit": [
            _frame_child(good, returncode=1),
            _frame_child(good, returncode=42),
            _frame_child(good, returncode=-9),
        ],
        "receipt": [_frame_child(_plan_frame(plan, {"01": MANIFEST["01"].bundle("old")}, {}))],
        "inventory": [
            _frame_child(_plan_frame(plan, {"01": {}}, {"t": 1})),
            _frame_child(_plan_frame(plan, {}, {"t": 1})),
        ],
    }
    for category, children in cases.items():
        for child in children:
            with pytest.raises(MapError) as error:
                validate_frame(child, plan)
            assert error.value.category == category, (category, str(error.value))
    nan = text.replace("10800.0", "NaN", 1)
    with pytest.raises(MapError, match="frame"):
        validate_frame(_frame_child(nan + "\n"), plan)


def _categorise(scopes: list[dict], scratch: Path, *, fault: str = "") -> str:
    try:
        frame = observe(
            scopes, scratch, label=f"rejection {fault or scopes[0]['install']}", fault=fault
        )
        results = evaluate(frame)
        for result in results:
            owner = (
                result["install"].split("/")[0] if "/" in result["install"] else result["install"]
            )
            if result["install"].startswith("fault/"):
                owner = FAULT_OWNERS[result["install"]]
            require_install(result, owner, "old")
    except MapError as error:
        if error.category == "exit" and "anchor not found" in str(error):
            return "anchor"
        if error.category == "exit" and "signature:" in str(error):
            return "signature"
        return error.category
    except ChildInfrastructureError:
        return "infrastructure"
    return "credited"


FAULT_OWNERS = {
    "fault/06-correct-order": "06",
    "fault/14-no-publication": "14",
    "fault/09-trace-suppressed": "09",
    "fault/02-replay-only": "02",
    "fault/unused-alias": "12",
    "fault/disconnected-branch": "01",
    "fault/anchor-missing": "18",
    "fault/anchor-duplicate": "11",
    "fault/wrong-signature": "01",
    "fault/16+18": "16",
}
REJECTIONS = {
    "fault/06-correct-order": "own",
    "fault/14-no-publication": "own",
    "fault/09-trace-suppressed": "exit",
    "fault/02-replay-only": "own",
    "fault/unused-alias": "receipt",
    "fault/disconnected-branch": "receipt",
    "fault/anchor-missing": "anchor",
    "fault/anchor-duplicate": "anchor",
    "fault/wrong-signature": "signature",
    "fault/16+18": "off-diagonal",
}
PROCESS_FAULTS = {
    "import": "exit",
    "assertion": "exit",
    "exit-1": "exit",
    "exit-42": "exit",
    "sigkill": "exit",
    "truncated": "frame",
    "duplicate": "frame",
    "nonce": "frame",
}


@pytest.mark.parametrize("fault", sorted(REJECTIONS))
def test_map_rejects_wrong_credit(fault, tmp_path):
    """The real harness rejects each wrong installation with its exact category."""
    owner = FAULT_OWNERS[fault]
    rows = sorted(
        {owner, *related(owner, owner), "16", "18"}
        if fault == "fault/16+18"
        else {owner, *related(owner, owner)}
    )
    assert _categorise([{"install": fault, "rows": rows}], tmp_path) == REJECTIONS[fault]


def test_map_rejects_swapped_installers(tmp_path):
    """Each paired row's old reducers never earn the partner's credit."""
    scopes = [{"install": theirs, "rows": sorted({mine, theirs})} for mine, theirs in SWAPS]
    frame = observe(scopes, tmp_path, label="swapped installers")
    for (mine, theirs), result in zip(SWAPS, evaluate(frame), strict=True):
        assert result["bits"][theirs] == "old" and result["bits"][mine] is None, (mine, theirs)
        with pytest.raises(MapError) as error:
            require_install({**result, "install": theirs}, mine, "old")
        assert error.value.category in ("own", "off-diagonal")


@pytest.mark.parametrize("fault", sorted(PROCESS_FAULTS))
def test_map_rejects_process_faults(fault, tmp_path):
    """Imports, assertions, exits, signals and broken frames are never reds."""
    assert _categorise([], tmp_path, fault=fault) == PROCESS_FAULTS[fault]


class _ScaledClock:
    def __init__(self):
        self.value = 0.0

    def now(self):
        return self.value

    def pause(self, seconds):
        self.value += seconds


def _attempts(*outcomes):
    results = iter(outcomes)

    def attempt(command, directory, env, timeout):
        outcome = next(results)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, timeout)
        if outcome == "cancel":
            raise KeyboardInterrupt
        if outcome == "unreaped":
            raise ChildInfrastructureError("infrastructure: process group 1 survived its kill")
        return subprocess.CompletedProcess(command, outcome, b"", b"")

    return attempt


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        ((0,), "completed"),
        (("timeout", 0), "retry completed alone"),
        (("timeout", "timeout"), "infrastructure: child exceeded 100 s under load"),
        (("timeout", 1), "exit 1"),
        (("timeout", -9), "exit -9"),
        ((1,), "exit 1"),
        (("cancel",), "outer alarm"),
        (("unreaped",), "survived its kill"),
    ],
)
def test_watchdog_contract(outcomes, expected, monkeypatch, tmp_path):
    """Only a first execution timeout is retried, once; no other outcome is retried."""
    monkeypatch.setenv("HEALTHOS_E3_RUN", f"contract-{uuid.uuid4().hex}")
    monkeypatch.setattr(sys.modules[__name__], "gettempdir", lambda: str(tmp_path))
    EVENTS.clear()
    clock = Clock(_ScaledClock().now, lambda seconds: None)
    try:
        child = watched_child(
            ["probe"],
            tmp_path,
            {},
            layer="map",
            label="probe",
            attempt=_attempts(*outcomes),
            clock=clock,
        )
    except (ChildInfrastructureError, KeyboardInterrupt) as error:
        assert expected in str(error) or expected == "outer alarm", (expected, error)
        assert EVENTS[-1]["outcome"] in ("terminal", "outer alarm")
        return
    if expected.startswith("exit"):
        assert child.returncode == int(expected.split()[1])
    assert EVENTS[-1]["outcome"] == (
        "retry completed alone" if "timeout" in outcomes else "completed"
    )
    assert len(EVENTS) == len(outcomes)


_SUMMARY_PROBE = """
import subprocess

import pytest
import test_daily_determinism_site_map as M


def _fake(*outcomes):
    results = iter(outcomes)

    def attempt(command, directory, env, timeout):
        outcome = next(results)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, timeout)
        return subprocess.CompletedProcess(command, outcome, b"", b"")

    return attempt


def test_recovered(tmp_path):
    M.watched_child(["x"], tmp_path, {}, layer="map", label="summary-recovered",
                    attempt=_fake("timeout", 0))


def test_terminal(tmp_path):
    with pytest.raises(M.ChildInfrastructureError, match="exceeded 100 s"):
        M.watched_child(["x"], tmp_path, {}, layer="map", label="summary-terminal",
                        attempt=_fake("timeout", "timeout"))
"""


@pytest.mark.parametrize("workers", ["0", "2"])
def test_terminal_summary_probe(workers, tmp_path):
    """A dedicated tiny pytest run with plugin M reports retries in its terminal summary."""
    assert "HEALTHOS_E3_SUMMARY_PROBE" not in os.environ, "the probe must not run itself"
    probe = tmp_path / "test_summary_probe.py"
    probe.write_text(_SUMMARY_PROBE)
    env = {
        **_child_env(tmp_path),
        "HEALTHOS_E3_SUMMARY_PROBE": "1",
        "HEALTHOS_E3_RUN": f"summary-{uuid.uuid4().hex}",
    }
    nodes = [f"{probe}::test_recovered", f"{probe}::test_terminal"]
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-p",
            MODULE,
            "-p",
            "no:cacheprovider",
            "-c",
            str(ROOT / "pyproject.toml"),
            "--rootdir",
            str(tmp_path),
            "-q",
            "-n",
            workers,
            *nodes,
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=50,
        check=False,
    )
    output = result.stdout
    assert result.returncode == 0, output + result.stderr
    assert "2 passed" in output, output
    assert (
        "E3 children: completed 0, timeout 3, retry completed alone 1, terminal 1, "
        "outer alarm 0, judged at timeout 0, recovered 1"
    ) in output, output
    assert "summary-recovered | attempt 1 |" in output and "| timeout |" in output, output
    assert "summary-recovered | attempt 2 |" in output and "| recovered |" in output, output
    assert "summary-terminal | attempt 2 |" in output and "| terminal |" in output, output


@pytest.mark.parametrize(
    ("output", "attempts", "outcome"),
    [
        (b'{"complete": true}\n', 1, "judged at timeout"),
        (b'{"complete": tr', 2, "retry completed alone"),
        (b"", 2, "retry completed alone"),
        (b'{"a": 1}\n{"b": 2}\n', 2, "retry completed alone"),
    ],
)
def test_watchdog_keeps_complete_output_at_timeout(
    output, attempts, outcome, monkeypatch, tmp_path
):
    """A timed-out attempt with its whole output is returned for judging, never retried; only
    an incomplete one is retried, and with its own fresh command."""
    monkeypatch.setenv("HEALTHOS_E3_RUN", f"keep-{uuid.uuid4().hex}")
    monkeypatch.setattr(sys.modules[__name__], "gettempdir", lambda: str(tmp_path))
    EVENTS.clear()
    calls: list = []

    def attempt(command, directory, env, timeout):
        calls.append(command)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command, timeout, output=output, stderr=b"")
        return subprocess.CompletedProcess(command, 0, b'{"retry": true}\n', b"")

    child = watched_child(
        None,
        tmp_path,
        None,
        layer="map",
        label="probe",
        attempt=attempt,
        clock=Clock(_ScaledClock().now, lambda seconds: None),
        fresh=lambda number: ([f"attempt-{number}"], tmp_path / str(number), {}),
    )
    assert calls == [[f"attempt-{n}"] for n in range(1, attempts + 1)]
    assert EVENTS[-1]["outcome"] == outcome and len(EVENTS) == attempts
    if attempts == 1:
        assert child.returncode is None and child.stdout == output
        assert getattr(child, "timed_out", False) and getattr(child, "attempt", None) == 1
    else:
        assert child.returncode == 0 and getattr(child, "attempt", None) == 2


@pytest.mark.timeout(240)
def test_watchdog_judges_a_complete_red_that_stalls(monkeypatch, tmp_path):
    """The review's case through the real child and harness: the first attempt flushes a
    complete frame with a changed value and stalls at exit. The red is judged; switching the
    judging off shows the retry would have returned a clean frame and swallowed it."""
    monkeypatch.setenv("HEALTHOS_E3_RUN", f"stall-{uuid.uuid4().hex}")
    monkeypatch.setitem(LIMITS, "map", Limit(60, 140, 30, 2, 840))
    scopes = [{"install": None, "rows": ["20"]}]
    EVENTS.clear()
    frame = observe(scopes, tmp_path / "judged", label="probe", fault="red-then-stall-once")
    assert [event["outcome"] for event in EVENTS] == ["judged at timeout"]
    with pytest.raises(MapError) as red:
        require_clean(frame)
    assert red.value.category == "clean" and "changed by the fault" in str(red.value)
    EVENTS.clear()
    monkeypatch.setattr(sys.modules[__name__], "complete_output", lambda stdout: False)
    swallowed = observe(scopes, tmp_path / "swallowed", label="probe", fault="red-then-stall-once")
    assert [event["outcome"] for event in EVENTS] == ["timeout", "retry completed alone"]
    require_clean(swallowed)


def test_completeness_at_the_controller():
    """The controller judges completeness from the expected node set it received, not from
    items it happens to hold: phases, matrix receipts and PostgreSQL receipts."""
    site = [f"{M_PATH}::test_daily_determinism_site[{number}]" for number in ROWS]
    pair = f"{PG_PATH}::test_pg_daily_replay_bytes_by_rank_scan_seed[mixture-True-True-2-1]"
    plain = f"{PG_PATH}::test_pg_daily_replay_bytes_by_rank_scan_seed[single-False-False-1-1]"
    other = "tests/test_daily_validity.py::test_other"
    expected = {*site, pair, plain, other}

    def phases(*nodes):
        return [(node, when, "passed") for node in nodes for when in ("setup", "call", "teardown")]

    matrix = [{"row": number} for number in ROWS]
    receipts = [{"node": pair, "pair": True}, {"node": plain, "pair": False}]
    assert completeness_problems(expected, phases(*site, pair, plain), matrix, receipts) == []
    # A controller that saw nothing, or one worker's share only, is incomplete.
    assert completeness_problems(expected, [], [], []) != []
    assert any(
        "missing phase" in problem
        for problem in completeness_problems(
            expected, phases(*site[:-1], pair, plain), matrix, receipts
        )
    )
    assert any(
        "matrix receipts" in problem
        for problem in completeness_problems(
            expected, phases(*site, pair, plain), matrix[:-1], receipts
        )
    )
    assert any(
        "no PostgreSQL receipt" in problem
        for problem in completeness_problems(
            expected, phases(*site, pair, plain), matrix, receipts[1:]
        )
    )
    assert any(
        "pair=False" in problem
        for problem in completeness_problems(
            expected,
            phases(*site, pair, plain),
            matrix,
            [{"node": pair, "pair": False}, receipts[1]],
        )
    )
    # A focused run of two sites needs exactly their two receipts.
    two = set(site[:2])
    assert completeness_problems(two, phases(*site[:2]), matrix[:2], []) == []
    assert completeness_problems(two, phases(*site[:2]), matrix[:1], []) != []


_CONTROL_PLUGIN = """
import os
import pytest


class Control:
    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session):
        if os.environ.get("E3_CONTROL") == "drop":
            lost = session.items.pop()
            assert lost.nodeid.endswith("::test_daily_determinism_site[04]"), lost.nodeid

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_call(self, item):
        if os.environ.get("E3_CONTROL") == "interrupt" and "test_daily_validity.py" in item.nodeid:
            raise KeyboardInterrupt


def pytest_configure(config):
    config.pluginmanager.register(Control(), "e3-control")
"""


@pytest.mark.parametrize(
    ("control", "selection", "status", "line"),
    [
        # A selected site lost after collection: red, the site named.
        ("drop", ["test_map_contract", "test_daily_determinism_site[04]"], 1, "site[04]"),
        # A genuine -k deselection of that site: green.
        (
            "none",
            ["test_map_contract", "test_daily_determinism_site[04]", "-k", "map_contract"],
            0,
            None,
        ),
        # Another test's interruption keeps its own status (2), E3 items unrun.
        ("interrupt", ["test_map_contract", "test_daily_determinism_site[04]"], 2, None),
    ],
)
def test_reporter_judges_the_selected_items(control, selection, status, line, tmp_path):
    """A plain pytest run (the reporter registered by tests/conftest.py, no xdist): the IDs
    selected at collection are expected; a deselection is not a loss; and a nonzero status
    set before the reporter judges is kept."""
    assert "HEALTHOS_E3_SUMMARY_PROBE" not in os.environ, "the control must not run itself"
    (tmp_path / "e3_control.py").write_text(_CONTROL_PLUGIN)
    nodes = [f"{M_PATH}::{name}" if name.startswith("test_") else name for name in selection]
    if control == "interrupt":
        nodes.insert(
            0, "tests/test_daily_validity.py::test_daily_operand_spelling_cap_includes_padding"
        )
    env = {
        **_child_env(tmp_path),
        "PYTHONPATH": os.pathsep.join(map(str, (tmp_path, ROOT / "tests", ROOT))),
        "HEALTHOS_E3_SUMMARY_PROBE": "1",
        "HEALTHOS_E3_RUN": f"control-{uuid.uuid4().hex}",
        "E3_CONTROL": control,
    }
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-p",
            "e3_control",
            *nodes,
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=200,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == status, output
    if line is not None:
        assert "E3 incomplete" in output and line in output, output
    else:
        assert "E3 incomplete" not in output or status == 2, output


def test_watchdog_lock_exhaustion(monkeypatch, tmp_path):
    """A held exclusive lock exhausts the wait allowance as infrastructure, not a red."""
    monkeypatch.setenv("HEALTHOS_E3_RUN", f"locks-{uuid.uuid4().hex}")
    monkeypatch.setattr(sys.modules[__name__], "gettempdir", lambda: str(tmp_path))
    scaled = _ScaledClock()
    clock = Clock(scaled.now, scaled.pause)
    with (_lock_dir() / "active").open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(ChildInfrastructureError, match="lock wait exhausted"):
            watched_child(
                ["probe"],
                tmp_path,
                {},
                layer="map",
                label="probe",
                attempt=_attempts(0),
                clock=clock,
            )
    assert scaled.value >= LIMITS["map"].lock


def test_watchdog_kills_the_process_group(tmp_path):
    """A real sleeper with one grandchild is gone, group and all, before a retry starts."""
    from support.process_state import running

    marker = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, time\n"
        f"child = subprocess.Popen(['sleep', '30'])\n"
        f"open({str(marker)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(30)\n"
    )
    started = monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        _attempt([sys.executable, "-c", script], tmp_path, {"PATH": os.environ["PATH"]}, 2)
    assert monotonic() - started < 30
    grandchild = int(marker.read_text())
    # Gone, or a zombie that a non-reaping PID 1 keeps listed: either way it no longer runs.
    for _ in range(50):
        if not running(grandchild):
            break
        sleep(0.1)
    else:
        pytest.fail(f"the grandchild {grandchild} still runs")


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
