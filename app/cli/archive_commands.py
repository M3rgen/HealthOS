"""Archive verification, record history, dump imports and response exports."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import typer

from app.cli._context import context
from app.services.archive.archive_verification import verify_archive
from app.services.archive.provider_verification import FamilyChecks

# Records past the respelling bound (RESPELLING_POSITIONS, 8): nothing was tried. The drill in
# scripts/restore_archive.py repeats this label and note (it runs alone, without the app).
UNTRIED = (
    "not tried, more than 8 respellable numbers / denenmedi, 8'den çok yeniden yazılabilir sayı"
)
UNTRIED_NOTE = (
    "The database may have stored numbers in its own form (-0.0 as 0.0, 1e+16 as "
    "10000000000000000); records holding more than 8 such numbers were not tried, so their "
    "digests are neither verified nor refused, and a changed record among them is counted there "
    "too. / Veritabanı sayıları kendi biçiminde saklamış olabilir (-0.0'ı 0.0, 1e+16'yı "
    "10000000000000000 olarak); böyle 8'den çok sayı taşıyan kayıtlar denenmedi, özetleri ne "
    "doğrulandı ne reddedildi; aralarındaki değişmiş bir kayıt da orada sayılır."
)


def verify() -> None:
    """Check archive guards, payload and body hashes, version history, and sync errors."""
    providers: dict[str, FamilyChecks] = {}

    async def command():
        async with context.sessions() as session:
            return await verify_archive(session, provider_counts=providers)

    count, versions, responses, aliases, errors, notes, failed = context.run(command())
    typer.echo(
        f"Verified {count} raw records, {versions} earlier versions, "
        f"{responses} stored Google responses and {aliases} identity aliases"
    )
    unreproducible = any(checks.unreproducible for checks in providers.values())
    untried = any(checks.untried for checks in providers.values())
    listed = any(
        checks.checked or checks.unavailable or checks.respelled for checks in providers.values()
    )
    if unreproducible or untried or listed:
        for family, checks in providers.items():
            line = (
                f"{family}: checked / denetlenen {checks.checked}, "
                f"unavailable / erişilemeyen {checks.unavailable}, "
                f"mismatches / uyuşmazlık {checks.mismatches}"
            )
            if checks.unreproducible:
                line += f", cannot be reproduced / yeniden üretilemez {checks.unreproducible}"
            if checks.untried:
                line += f", {UNTRIED} {checks.untried}"
            if checks.respelled:
                line += (
                    f", verified after respelling / yeniden yazımla doğrulanan {checks.respelled}"
                )
            # Errors like a mismatch, told apart from proven corruption (exit 1 either way).
            if checks.historical:
                line += (
                    f", unsupported historical text / desteklenmeyen eski metin {checks.historical}"
                )
            if checks.reader_limit:
                line += f", reader limit / okuyucu sınırı {checks.reader_limit}"
            typer.echo(line)
    if unreproducible:
        typer.echo(
            "The database may have stored some numbers in its own form (-0.0 as 0.0, 1e+16 as "
            "10000000000000000), so these digests cannot be reproduced; a changed record holding "
            "such numbers may be counted here too. / Veritabanı bazı sayıları kendi biçiminde "
            "saklamış olabilir (-0.0'ı 0.0, 1e+16'yı 10000000000000000 olarak); bu yüzden bu kayıt "
            "özetleri yeniden üretilemez; böyle sayılar taşıyan değişmiş bir kayıt da burada "
            "sayılabilir."
        )
    if untried:
        typer.echo(UNTRIED_NOTE)
    for note in notes:
        typer.echo(f"note: {note}", err=True)
    for error in errors:
        typer.echo(error, err=True)
    for state in failed:
        typer.echo(f"sync error: {state['data_type']}: {state['last_error']}", err=True)
    if errors or failed:
        raise typer.Exit(1)


SINCE_OPTION = typer.Option(
    None,
    "--since",
    formats=["%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"],
    help="Only records replaced at or after this UTC date/time.",
)


def history(
    data_type: str = typer.Option(..., "--data-type", help="Google data type, e.g. heart-rate."),
    google_id: str | None = typer.Option(
        None, "--id", help="One record's google_data_point_id (shown even with one version)."
    ),
    since: datetime | None = SINCE_OPTION,
    limit: int = typer.Option(20, min=1, max=10_000, help="Most recently changed records."),
    payload: bool = typer.Option(True, "--payload/--no-payload", help="Include raw payloads."),
) -> None:
    """List every stored version of raw records (oldest first) as JSON."""
    from app.services.archive.raw_history import record_history

    async def command():
        async with context.sessions() as session:
            return await record_history(
                session,
                data_type,
                google_id=google_id,
                since=since.replace(tzinfo=UTC) if since else None,
                limit=limit,
                include_payload=payload,
            )

    records = context.run(command())
    typer.echo(json.dumps(records, indent=2, ensure_ascii=False))
    if google_id is not None and not records:
        typer.echo(f"no record {data_type}/{google_id}", err=True)
        raise typer.Exit(1)


FROM_DB_OPTION = typer.Option(
    ...,
    "--from-db",
    help=(
        "Restored archive: a database name on the live server, or a full URL. "
        "Repeat for several dumps; they are imported newest first."
    ),
)


def import_versions(
    from_db: list[str] = FROM_DB_OPTION,
    batch_size: int = typer.Option(2_000, min=1, max=50_000),
    dry_run: bool = typer.Option(False, "--dry-run", help="Count only; write nothing."),
) -> None:
    """Add payload versions (and whole records) that only survive in old dumps."""
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    from app.services.archive.raw_history_import import import_versions as run_import
    from app.services.archive.raw_history_source import newest_sighting, source_database_url

    urls = [source_database_url(item, context.settings().database_url) for item in from_db]

    async def command():
        engines = [create_async_engine(url) for url in urls]
        try:
            # Newest first: each older sighting then lands at the old end of a record's
            # timeline, so a payload that left and came back (A, B, A) stays three versions.
            newest = [await newest_sighting(engine) for engine in engines]
            order = sorted(
                range(len(engines)),
                key=lambda i: newest[i] or datetime.min.replace(tzinfo=UTC),
                reverse=True,
            )
            results = []
            for index in order:
                stats = await run_import(
                    context.sessions, engines[index], batch_size=batch_size, dry_run=dry_run
                )
                results.append((make_url(urls[index]).database, stats))
            return results
        finally:
            for engine in engines:
                await engine.dispose()

    results = context.run(command())
    report = [{"database": name, **stats.as_dict()} for name, stats in results]
    typer.echo(json.dumps({"dry_run": dry_run, "sources": report}, indent=2))
    if any(stats.source_hash_mismatches or stats.unrepresentable for _, stats in results):
        typer.echo(
            "some dump rows were not imported (listed above); keep those dump files",
            err=True,
        )
        raise typer.Exit(1)


FETCHED_SINCE_OPTION = typer.Option(
    None, "--since", formats=["%Y-%m-%d", "%Y-%m-%dT%H:%M:%S"], help="Fetched at/after (UTC)."
)


OUTPUT_OPTION = typer.Option(
    None, "--output", "-o", help="Write the body here instead of standard output."
)


def responses(
    data_type: str | None = typer.Option(None, "--data-type"),
    context_id: str | None = typer.Option(
        None, "--context", help="A run id, e.g. webhook:<element hash> or backfill:<job id>."
    ),
    since: datetime | None = FETCHED_SINCE_OPTION,
    limit: int = typer.Option(20, min=1, max=10_000),
) -> None:
    """List stored Google responses (newest first, metadata only) as JSON."""
    from app.services.archive.responses import list_responses

    async def command():
        async with context.sessions() as session:
            return await list_responses(
                session,
                data_type=data_type,
                context_id=context_id,
                since=since.replace(tzinfo=UTC) if since else None,
                limit=limit,
            )

    typer.echo(json.dumps(context.run(command()), indent=2, ensure_ascii=False))


def export_response(
    response_id: int = typer.Argument(..., help="raw_api_responses.id"),
    output: Path | None = OUTPUT_OPTION,
) -> None:
    """Write one stored Google response body byte for byte (metadata goes to stderr)."""
    import hashlib

    from app.services.archive.responses import describe, load_response

    async def command():
        async with context.sessions() as session:
            return await load_response(session, response_id)

    response = context.run(command())
    if response is None:
        typer.echo(f"no stored response {response_id}", err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(describe(response), ensure_ascii=False), err=True)
    if hashlib.sha256(response.body).hexdigest() != response.body_sha256:
        typer.echo("the stored body no longer matches its SHA-256", err=True)
        raise typer.Exit(1)
    if output is not None:
        output.write_bytes(response.body)
    else:
        sys.stdout.buffer.write(response.body)
        sys.stdout.buffer.flush()


READINESS_EXIT_0 = (
    "Exit 0: at this one snapshot of the archive, no ID is marked 'cannot be sent' and none is "
    "unreadable, so no selection read can be refused for an ID's form. / Çıkış 0: arşivin bu "
    "tek anlık görüntüsünde hiçbir kimlik 'gönderilemez' diye işaretli ve okunamadı değil; "
    "hiçbir seçim okuması kimlik biçimi yüzünden reddedilemez."
)
READINESS_EXIT_1 = (
    "Exit 1, at this one snapshot: a read whose result would include an ID marked 'cannot be "
    "sent' is refused with evidence_form_unsupported; a record that no read ever includes causes "
    "nothing. For those IDs, run the read you care about; if it refuses with "
    "evidence_form_unsupported, rename or re-import the record. Other refusals (a missing key, a "
    "budget) are not what this command checks. / Çıkış 1, bu tek anlık görüntüde: sonucu "
    "'gönderilemez' diye işaretli bir kimliği içerecek bir okuma evidence_form_unsupported ile "
    "reddedilir; hiçbir okumanın içermediği bir kayıt bir şeye yol açmaz. Bu kimlikler için "
    "önemsediğin okumayı çalıştır; evidence_form_unsupported ile reddederse kaydı yeniden "
    "adlandır ya da yeniden içe aktar. Başka retler (eksik anahtar, bütçe) bu komutun denetlediği "
    "şey değildir."
)
READINESS_UNREADABLE = (
    "Unreadable means unknown: the form of these IDs could not be decided, so the check cannot "
    "say whether a read would refuse them; it does not say that one would. / Okunamadı, "
    "bilinmiyor demektir: bu kimliklerin biçimi belirlenemedi; denetim bir okumanın onları "
    "reddedip reddetmeyeceğini söyleyemez, reddedeceğini de söylemez."
)


def umay_readiness() -> None:
    """Count live record ids whose form a Umay selection reply cannot send (no values).

    One claim, at one read-only snapshot: the live Google record ids (of the types whose ids can
    appear as selection records) and the Garmin and Apple raw row ids whose form the selection's
    own classifier and bound refuse. Exit 0 proves no selection read can be refused for an id's
    form. Exit 1 means a known form refusal for an id marked 'cannot be sent' (a read that
    would include it is refused), or an unreadable id, which is unknown. Other refusals are not
    checked. It never runs a read or writes."""
    from app.services.umay.selection_readiness import selection_form_counts

    counts = context.run(selection_form_counts(context.sessions))
    typer.echo(
        f"Live Google record IDs checked / Denetlenen etkin Google kayıt kimliği: {counts.checked}"
    )
    for name, number in sorted(counts.accepted.items()):
        typer.echo(
            f"accepted Google record IDs / kabul edilen Google kayıt kimliği: {name}: {number}"
        )
    for (kind, category), number in sorted(counts.unsendable.items()):
        typer.echo(f"cannot be sent / gönderilemez: {kind}: {category}: {number}")
    if counts.unreadable:
        typer.echo(f"unreadable / okunamadı: {counts.unreadable}")
        typer.echo(READINESS_UNREADABLE)
    typer.echo(
        "Inactive Google record IDs (deleted, quarantined or superseded; not read while "
        "inactive) / Etkin olmayan Google kayıt kimliği (etkin değilken okunmaz): "
        f"{counts.inactive}"
    )
    for (kind, category), number in sorted(counts.inactive_unsendable.items()):
        typer.echo(
            "  inactive, form not sendable if it becomes live again / etkin değil, yeniden "
            f"etkinleşirse biçimi gönderilemez: {kind}: {category}: {number}"
        )
    typer.echo(
        "Raw rows of types never used as record IDs / Kayıt kimliği olarak hiç kullanılmayan "
        f"türlerin ham satırları: {counts.other_rows}"
    )
    typer.echo(READINESS_EXIT_0)
    typer.echo(READINESS_EXIT_1)
    if not counts.ready:
        raise typer.Exit(1)
