"""Compose H1 admission, the private candidate and H2 loading. Not a registered command.

Order: verify and admit the pinned input, reserve the virgin target, create and migrate the
private candidate to the package's exact source revision, load insert-only, reseed and read
back at the source revision, upgrade only the candidate to head, read back again, then run
the shipped guard and identity verifiers on the candidate. The caller receives evidence only
while the candidate exists; it is discarded on exit until K can publish it.
"""

import asyncio
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp
from types import MappingProxyType

import psycopg
from psycopg import sql
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.cli.package_preflight import preflight_package
from app.services.archive import civil_index_verification, raw_history_verification
from app.services.archive.package.admission import PreflightError, VerifiedPackage
from app.services.archive.package.load import (
    CandidateBinding,
    LoadError,
    LoadResult,
    LoadTarget,
    TableReadback,
    candidate_identity,
    check_inert_owners,
    check_new_sequences,
    expected_tables,
    generator_state,
    key_generators,
    load_archive,
    readback,
)
from app.services.archive.package.receipts import RECEIPT_TABLES
from app.services.identities import verify_identities
from scripts.package_candidate import (
    PRIVATE_LOGGING,
    Candidate,
    CandidateError,
    candidate,
    migrate,
    owner_connection,
)
from scripts.package_target import (
    JournalRecord,
    OfflineInstallation,
    Reservation,
    TargetRefusal,
)

HEAD = max(RECEIPT_TABLES)
STAGING_SCHEMA = "healthos_package_load"
_FIXED_CODES = (LoadError, TargetRefusal, CandidateError, PreflightError)
_ENGINE_NAME = "healthos_package_verify"
CONNECT_SECONDS = 10
_PRIVATE_LOGGERS = (
    f"sqlalchemy.engine.Engine.{_ENGINE_NAME}",
    f"sqlalchemy.pool.impl.NullPool.{_ENGINE_NAME}",
)


@dataclass(frozen=True, slots=True)
class LoadedCandidate:
    """Private evidence for I/J/K. The candidate is unpublished and holds no new receipt."""

    candidate: Candidate
    source: LoadResult
    head: Mapping[str, TableReadback]
    identity_aliases: int
    # Still live inside the handoff: I/J/K read the pinned inputs and recheck ownership.
    package: VerifiedPackage
    reservation: Reservation


def _stamp(connection: psycopg.Connection) -> list:
    return connection.execute("SELECT version_num FROM ONLY public.alembic_version").fetchall()


def _next_value(state: tuple[int, bool]) -> int:
    """What nextval() returns next for a step-1 generator in this state."""
    last, called = state
    return last + 1 if called else last


def _check_sequences_continue(connection: psycopg.Connection, source: LoadResult) -> None:
    """At head: the loaded tables' generated keys are still exactly those reseeded at the
    source, each drawing from its own owned sequence with the shipped parameters. Each may
    have advanced (a head migration's own rows), never back below the reseeded floor: its next
    value lies between the source's next value and the type's maximum, so no loaded key can be
    issued again and the sequence is not exhausted."""
    generators = key_generators(connection, source.tables)
    if set(generators) != set(source.sequences):
        raise LoadError("sequence")
    for name, generator in generators.items():
        following = _next_value(generator_state(connection, generator))
        if not _next_value(source.sequences[name]) <= following <= generator.high:
            raise LoadError("sequence")


def _closed_quietly(stack: ExitStack, journal: JournalRecord | None) -> bool:
    """Run the lifecycle teardown. A failure there (driver or server text included) is not
    raised: the caller gets the fixed recovery outcome, the recorded objects stay for it.

    Whichever layer absorbed a failure, only a journal record that H1 confirmed retired means
    no recovery is required: a record left in phase candidate, or in phase reserved after the
    holder was lost before any candidate intent, needs it.
    """
    try:
        stack.close()
    except Exception:
        return False
    return journal is None or journal.retired


def _held(reservation: Reservation) -> None:
    if not reservation.holds():
        raise TargetRefusal("lock_lost")


def head_parity(
    connection: psycopg.Connection,
    package: VerifiedPackage,
    source: LoadResult,
    *,
    alive: Callable[[], bool] | None = None,
    beside_rebuilt: frozenset[str] = frozenset(),
) -> Mapping[str, TableReadback]:
    """Source→head parity vector: every loaded table unchanged, every newer table empty.

    ``beside_rebuilt``: tables where I has added rebuilt rows next to the restored sole
    measurements (``--no-derived``). Their whole-table readback is not compared here; the
    caller proves the restored rows unchanged row by row.
    """
    if _stamp(connection) != [(HEAD,)]:
        raise LoadError("candidate")
    # The expected set comes from the package, not from what the source step returned.
    expected = expected_tables(package)
    if set(source.tables) != set(expected):
        raise LoadError("readback")
    found = {}
    for name in expected:
        if alive is not None and not alive():
            raise TargetRefusal("lock_lost")
        if name not in beside_rebuilt:
            found[name] = readback(connection, package, name)
    if found != {
        name: value for name, value in source.tables.items() if name not in beside_rebuilt
    }:
        raise LoadError("readback")
    deliveries = connection.execute(
        "SELECT EXISTS (SELECT 1 FROM ONLY public.plugin_webhook_deliveries)"
    ).fetchone()
    if deliveries != (False,):
        raise LoadError("readback")
    check_inert_owners(connection, package)
    for name in sorted(RECEIPT_TABLES[HEAD] - RECEIPT_TABLES[source.source_head]):
        if connection.execute(
            sql.SQL("SELECT EXISTS (SELECT 1 FROM ONLY {})").format(sql.Identifier("public", name))
        ).fetchone() != (False,):
            raise LoadError("readback")
    _check_sequences_continue(connection, source)
    check_new_sequences(
        connection, sorted(RECEIPT_TABLES[HEAD] - RECEIPT_TABLES[source.source_head])
    )
    return MappingProxyType(found)


async def _verify_at_head(made: Candidate) -> int:
    # libpq, like every other candidate session: the pinned host, port, hostaddr and the
    # operator's TLS options in the URL reach the verifier unchanged.
    options = " ".join(
        f"-c {name}={value}"
        for name, value in (("jit", "off"), ("TimeZone", "UTC"), *PRIVATE_LOGGING)
    )
    # SQLAlchemy logs statements and result rows at INFO/DEBUG even with hide_parameters: this
    # engine's own loggers stay at WARNING whatever the process's logging configuration.
    for logger in _PRIVATE_LOGGERS:
        logging.getLogger(logger).setLevel(logging.WARNING)
    engine = create_async_engine(
        made.url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False),
        # Bounded like every other candidate session (owner_connection, the Alembic child).
        connect_args={"options": options, "connect_timeout": CONNECT_SECONDS},
        hide_parameters=True,
        logging_name=_ENGINE_NAME,
        pool_logging_name=_ENGINE_NAME,
        poolclass=NullPool,
    )
    try:
        async with AsyncSession(engine) as session, session.begin():
            if await candidate_identity(session) != made.identity:
                raise LoadError("candidate")
            guards: list[str] = []
            errors: list[str] = []
            aliases = 0
            failed = False
            try:
                guards = await raw_history_verification.verify_guards(session)
                aliases, errors, _notes = await verify_identities(session)
                errors = [*errors, *await civil_index_verification.verify_civil_index(session)]
            except Exception:
                # Driver and verifier messages can quote statements and row values.
                failed = True
            if failed:
                raise LoadError("verify")
            if guards:
                raise LoadError("producer")
            if errors:
                raise LoadError("readback")
            return aliases
    finally:
        await engine.dispose()


def _load(reservation: Reservation, made: Candidate, package: VerifiedPackage, scratch: Path):
    journal = reservation.journal
    if journal is None:
        raise LoadError("candidate")
    # Inside H1's recorded run directory, so recovery after a crash finds and removes it.
    directory = Path(mkdtemp(prefix="load-", dir=scratch / journal.directory))
    with owner_connection(made) as owner:
        binding = CandidateBinding(
            made.database_oid, reservation.identity.oid, journal.manifest_sha256, made.identity
        )
        target = LoadTarget(owner, made.role, STAGING_SCHEMA, directory, reservation.holds, binding)
        return load_archive(target, package, package.adapter.head)


@contextmanager
def loaded_candidate(
    path: Path,
    installation: OfflineInstallation,
    scratch: Path,
    *,
    expected_manifest_sha256: str | None = None,
) -> Iterator[LoadedCandidate]:
    """Run H1 and H2. Nothing is written to the reserved virgin target.

    A failure before the handoff leaves as a fresh fixed-code error, raised after cleanup and
    outside any handler, so no driver or server text (which can quote row values) travels
    with it as its cause or context.
    """
    with ExitStack() as stack:
        failure: tuple[type, str] | None = None
        # H1 left its own record unretired before handing anything over (lost holder).
        kept = False
        journal: JournalRecord | None = None
        handoff: LoadedCandidate | None = None
        try:
            package, reservation = stack.enter_context(
                preflight_package(
                    path, installation, scratch, expected_manifest_sha256=expected_manifest_sha256
                )
            )
            journal = reservation.journal
            made = stack.enter_context(candidate(reservation, installation, package.adapter.head))
            source = _load(reservation, made, package, scratch)
            _held(reservation)
            migrate(reservation, made, HEAD)
            with owner_connection(made) as owner:
                head = head_parity(owner, package, source, alive=reservation.holds)
            _held(reservation)
            aliases = asyncio.run(_verify_at_head(made))
            handoff = LoadedCandidate(made, source, head, aliases, package, reservation)
            # Recovery may drop a candidate whose holder is gone: never hand one over.
            _held(reservation)
        except _FIXED_CODES as error:
            failure = (type(error), error.code)
            kept = getattr(error, "record_kept", False) is True
        except Exception:
            failure = (LoadError, "load")
        if failure is not None or handoff is None:
            kind, code = failure or (LoadError, "load")
            if not _closed_quietly(stack, journal) or kept:
                raise LoadError("recovery", phase=code)
            raise kind(code)
        caller_error: BaseException | None = None
        try:
            yield handoff
        except BaseException as error:
            caller_error = error
        cleaned = _closed_quietly(stack, journal)
        if caller_error is not None:
            # The caller's own exception; a teardown failure never replaces it, it only adds
            # the fixed recovery note.
            if not cleaned:
                caller_error.add_note(str(LoadError("recovery")))
            raise caller_error
        if not cleaned:
            raise LoadError("recovery")
