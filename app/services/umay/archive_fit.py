"""FIT device names in bounded archive records: only their keyed label leaves (P12a, D3).

A parsed FIT record names its device with ``fit.``/``garmin.fit.`` and an unkeyed hash of the
manufacturer, product and serial, so the name would confirm a guessed serial. The name is read
here, labelled with the installation's evidence key, and substituted inside the admitted SQL
before any byte is projected or hashed.
"""

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.archive_evidence import ArchiveEvidence
from app.core.config import Settings
from app.core.fit import FIT_EXERCISE, FIT_HEART_RATE
from app.db.dialect import database
from app.models.state import RawHealthData as Raw
from app.services.dashboard_views import ShownSource, shown_source
from app.services.identities import Chains, Span, joined_conflicts

from .archive_cursor import ArchiveRefusal, RecordOrder, archive_evidence

_NAMED = (FIT_EXERCISE.name, FIT_HEART_RATE.name)
# The parser's device name (fit_records._source); other sources never take this form.
_DEVICE_NAME = re.compile(r"(?:garmin\.)?fit\.[0-9a-f]{64}", re.IGNORECASE)


def device_label(signer: ArchiveEvidence | None, name: str) -> str | None:
    """The only public form of a FIT device name: its keyed label (None: no key material)."""
    return signer.label("device", name) if signer is not None else None


def device_signer(settings: Settings) -> ArchiveEvidence | None:
    """The evidence key for a read that withholds the name rather than fail without it."""
    try:
        return archive_evidence(settings)
    except ArchiveRefusal:
        return None


def is_fit_record(data_type: str | None) -> bool:
    return data_type in _NAMED


def labelled_record(payload: Any, signer: ArchiveEvidence | None) -> Any:
    """A FIT record's raw JSON with ``dataSource.application.packageName`` replaced by its
    label, or omitted without key material, as a body without a name has none; every other
    member stays as stored, in order."""
    source = payload.get("dataSource") if isinstance(payload, dict) else None
    application = source.get("application") if isinstance(source, dict) else None
    name = application.get("packageName") if isinstance(application, dict) else None
    if not isinstance(name, str) or not isinstance(application, dict) or source is None:
        return payload
    label = device_label(signer, name)
    kept = {
        key: label if key == "packageName" else value
        for key, value in application.items()
        if key != "packageName" or label is not None
    }
    return payload | {"dataSource": source | {"application": kept}}


# The fallback name of a source that shows nothing else (display_name's last resort). Umay
# never builds it from the stored description: that would stringify whatever is stored there.
_NO_NAME = "(empty dataSource)"


class InconsistentDevices(Exception):
    """The keyed chains join two forms the owner decided are distinct, or close a cycle of live
    links across data types: Umay's devices read refuses (value-free) instead of naming such a
    device."""


@dataclass(frozen=True)
class DeviceKeys:
    """How the device assembly's hidden inputs become public before it runs (only with the
    evidence key: without it Umay's ``devices`` read refuses).

    ``node`` maps a full source fingerprint (an unkeyed SHA-256 over the whole stored
    dataSource, members the reply never shows included) to the full hex of its keyed label:
    membership and grouping use the full value, the reply shows 12 characters of it (more where
    two devices' first 12 agree). ``name`` maps a host FIT device name (manufacturer, product
    and serial hashed unkeyed) to its keyed label."""

    node: Callable[[str], str]
    name: Callable[[str], str]


def device_keys(signer: ArchiveEvidence) -> DeviceKeys:
    def node(fingerprint: str) -> str:
        return signer.label("device", "fingerprint:" + fingerprint).removeprefix("device-")

    return DeviceKeys(node, lambda name: signer.label("device", name))


@dataclass(frozen=True)
class ProjectedChains:
    """One data type's chains as the device assembly reads them (``DeviceChains``), every
    fingerprint replaced by its projected node and every span carrying only the shown fields."""

    spans: Mapping[str, Span]
    links: Mapping[str, frozenset[str]]
    following: frozenset[str]

    def members(self, fingerprint: str) -> frozenset[str]:
        return self.links.get(fingerprint, frozenset((fingerprint,)))


def _public(source: object, fit: bool, keys: DeviceKeys) -> ShownSource:
    """What a host sighting may show: the dashboard's one normalisation step (shown_source:
    nonblank strings only, one package suffix removed), then every value of the FIT device-name
    form replaced by its keyed label, and a host FIT source's package always (fail closed:
    provenance or spelling, either suffices)."""
    shown = shown_source(source)

    def public(value: str | None, *, package: bool = False) -> str | None:
        if value is None:
            return None
        # Anywhere in the value and in any case; the whole value is then labelled.
        if (package and fit) or _DEVICE_NAME.search(value):
            return keys.name(value)
        return value

    return ShownSource(
        public(shown.display_name),
        public(shown.form_factor),
        public(shown.manufacturer),
        public(shown.package, package=True),
        public(shown.platform),
        public(shown.recording_method),
    )


def project_chains(
    chains_by_type: Mapping[str, Chains], keys: DeviceKeys
) -> dict[str, ProjectedChains]:
    """The device assembly's inputs as Umay may see them: every fingerprint keyed, every span
    reduced to the fields a row shows, the live links and continued forms carried over between
    the projected nodes. The assembly then runs unchanged, so each of its choices depends only on
    these values. A host FIT source is one sighted in a FIT data type of these chains. A
    fingerprint seen in no data type has no node and is left out, and so is every link to it.
    Which links are live is read between the nodes (``Chains.between``: every sighted form has
    its own keyed node, so this is the chains renamed, except that a relation to a form with no
    sighting, or from a form to itself, relates nothing the reply can show and is dropped, and a
    premise naming such a link fails). Before any device is
    grouped or named, a projected device that holds two forms the owner decided are distinct, or
    a cycle of live links across data types, refuses the whole read (``InconsistentDevices``,
    round 13): such a device would state what the owner contradicted."""
    sources: dict[str, object] = {}
    for chains in chains_by_type.values():
        for fingerprint, span in chains.spans.items():
            sources.setdefault(fingerprint, span.data_source)
    # Provenance from these same chains (one snapshot, no second query): a host FIT source is
    # one sighted in a FIT data type.
    fit = {
        fingerprint
        for data_type in _NAMED
        if data_type in chains_by_type
        for fingerprint in chains_by_type[data_type].spans
    }
    shown = {
        fingerprint: _public(source, fingerprint in fit, keys)
        for fingerprint, source in sources.items()
    }

    def node(fingerprint: str) -> str | None:
        # A form with no sighting has no node: a link to it relates nothing the reply can show
        # and cannot mark a sighted form as continued (round 12).
        if fingerprint not in shown:
            return None
        return keys.node(fingerprint)

    projected: dict[str, ProjectedChains] = {}
    graphs = {data_type: chains.between(node) for data_type, chains in chains_by_type.items()}
    if joined_conflicts(graphs.values()):
        raise InconsistentDevices
    for data_type, chains in chains_by_type.items():
        graph = graphs[data_type]
        spans: dict[str, Span] = {}
        links: dict[str, frozenset[str]] = {}
        for fingerprint, span in chains.spans.items():
            own = keys.node(fingerprint)
            view = shown[fingerprint]
            label = view.recording_method or _NO_NAME
            # One node per fingerprint: the key's labels are distinct.
            spans[own] = replace(span, stable="", label=label, data_source=view)
            links[own] = graph.members(own)
        projected[data_type] = ProjectedChains(spans, links, frozenset(graph.following))
    return projected


def device_projection(
    signer: ArchiveEvidence,
) -> Callable[[Mapping[str, Chains]], dict[str, ProjectedChains]]:
    keys = device_keys(signer)
    return lambda chains_by_type: project_chains(chains_by_type, keys)


def names_device(order: RecordOrder) -> bool:
    return order.provider == "fit" and order.data_type in _NAMED


async def device_labels(
    session: AsyncSession, signer: ArchiveEvidence | None, orders: Iterable[RecordOrder]
) -> dict[UUID, str]:
    """One statement for every FIT record of a page: its device name's keyed label."""
    identifiers = sorted({o.id for o in orders if names_device(o) and isinstance(o.id, UUID)})
    if not identifiers:
        return {}
    db = database(session)
    rows = await session.execute(
        select(Raw.id, db.archive_fit_device_name(Raw.raw_json)).where(
            db.among(Raw.id, identifiers)
        )
    )
    names = {identifier: name for identifier, name in rows if isinstance(name, str)}
    if not names:
        return {}
    if signer is None:
        raise ArchiveRefusal("archive_record_unavailable")
    return {
        identifier: label
        for identifier, name in names.items()
        if (label := device_label(signer, name)) is not None
    }


def device_admission(
    session: AsyncSession, order: RecordOrder, admitted: Select, labels: Mapping[UUID, str]
) -> Select:
    if not names_device(order) or not isinstance(order.id, UUID):
        return admitted
    return database(session).archive_fit_device_admission(admitted, labels.get(order.id))
