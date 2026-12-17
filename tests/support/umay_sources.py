"""Umay's keyed coverage source labels (P12a round 13), for tests that compare Umay's coverage
with the dashboard's or with pinned bytes. Invented values only."""

from sqlalchemy import select

from app.models.state import RawHealthData
from app.parsers.common import payload_hash

from .archive_evidence import opaque_label


def umay_source(data_source: object, settings=None) -> str:
    """``kaynak-`` and 8 characters of the keyed label of the source's full fingerprint: what
    Umay's coverage names a Google source by (the dashboard: ``kaynak-`` and 8 plain)."""
    fingerprint = payload_hash(data_source)
    return "kaynak-" + opaque_label("device", "fingerprint:" + fingerprint, settings=settings)[7:15]


def umay_order(row: dict) -> tuple:
    """The order Umay's coverage rows must come in, written here apart from the code."""
    texts = (row["origin"], row["device"], row["form_factor"], row["platform"])
    shown = (row["last_date"], row["value_days"], row["partial_today"], row["record_count"])
    return (row["first_date"], *shown, *((v is not None, v or "") for v in texts), row["source"])


async def as_plain(sessions, regimes: list[dict], settings=None) -> list[dict]:
    """Umay's ``source_regimes`` with every keyed label put back to the dashboard's plain one,
    in the dashboard's order (first date, then label). Umay's own order is checked first, and
    every Umay label must be the keyed label of a source the archive stores: a plain label left
    in Umay's reply, or rows out of Umay's order, fail here."""
    async with sessions() as session:
        bodies = (await session.scalars(select(RawHealthData.raw_json))).all()
    # Umay's own order first, before anything is put back (round 14): every shown field, a null
    # apart from an empty text, then the keyed label.
    assert regimes == sorted(regimes, key=umay_order), [row["source"] for row in regimes]
    keyed = {}
    for body in bodies:
        source = body.get("dataSource") if isinstance(body, dict) else None
        keyed[umay_source(source, settings)] = "kaynak-" + payload_hash(source)[:8]
    found = []
    for row in regimes:
        if row["source"] != "manuel":
            assert row["source"] in keyed, row["source"]
            row = row | {"source": keyed[row["source"]]}
        found.append(row)
    return sorted(found, key=lambda row: (row["first_date"], row["source"]))
