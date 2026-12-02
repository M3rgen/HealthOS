"""Reserve archive capacity before asking the worker to send a body."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from copy import copy
from typing import cast

from app.core.plugin_sdk_protocol import SdkError
from app.core.plugin_sdk_transfer import Pull, pull_bytes
from app.core.plugin_wire import Payload, is_integer
from app.core.plugin_wire_values import WireError
from app.plugin_sdk_broker_ports import HostPort
from app.services.archive.plugin_payloads import BYTE_LIMIT
from app.services.archive.plugin_records import PluginArchive
from app.services.providers.plugin_ingress import IngressArchive


@asynccontextmanager
async def admitted_payload(
    archive: object, descriptor: Payload, pull: Pull
) -> AsyncIterator[tuple[HostPort, bytes]]:
    length = descriptor["length"]
    if type(length) is int and length > BYTE_LIMIT:
        raise SdkError("archive_body_limit")
    if (
        descriptor["encoding"] != "bytes"
        or not is_integer(descriptor["stream"], 1)
        or not is_integer(length, 1, BYTE_LIMIT)
    ):
        raise WireError()
    if not isinstance(archive, PluginArchive):
        raise SdkError("sdk_unavailable")
    size = cast(int, length)
    reservation = archive.reservation
    if reservation is not None and size > reservation.limit:
        raise SdkError("archive_body_limit")
    if isinstance(archive, IngressArchive):
        archive.check()
        if archive.receipt is not None:
            # Capture already holds admission for this delivery. The port verifies the
            # received bytes and channel before returning the original receipt.
            if size != archive.receipt.size_bytes:
                raise SdkError("delivery_payload_mismatch")
            yield archive.append_payload, await pull_bytes(descriptor, BYTE_LIMIT, pull)
            return
        if reservation is None:
            raise SdkError("archive_capacity" if archive.fence else "import_closed")
    with (
        archive.admission.reserve(size) if reservation is None else nullcontext(reservation)
    ) as lease:
        if reservation is None and not isinstance(archive, IngressArchive):
            # Bind the lease on a CALL-local view of the port.
            archive = copy(archive)
            archive.reservation = lease
        with archive.admission.hold_payload(
            lease, size, started=isinstance(archive, IngressArchive) and archive.payload_started
        ):
            body = await pull_bytes(descriptor, BYTE_LIMIT, pull)
            yield archive.append_payload, body
