import socket
from dataclasses import asdict
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from app.core import plugin_helper_protocol as protocol
from app.services.operations.plugin_state import ActivationLease
from scripts.plugin_retirement import executable_inventory


def test_retirement_accepts_only_owner_tuple_and_its_own_ack():
    request = protocol.RetirementRequest(str(uuid4()), "example.plugin", 3, 2, 1)
    fields = asdict(request)
    assert protocol.decode_request(fields) == request
    for change in (
        {"archive_hash": "0" * 64},
        {"path": "/example"},
        {"action": "disable"},
        {"generation": False},
    ):
        with pytest.raises(protocol.HelperError, match="invalid_request"):
            protocol.decode_request(fields | change)
    for response, code in (
        ({"applied": []}, "quarantine_required"),
        ({"retired": 1}, "quarantine_required"),
        ({"error": "candidate_in_use"}, "candidate_in_use"),
    ):
        left, right = socket.socketpair()
        with left, right:
            protocol.send(left, response, protocol.RESULT_BYTES)
            with pytest.raises(protocol.HelperError, match=code):
                protocol.dispatched_result(right, retirement=True)


async def test_async_client_transmits_only_lease_fields(monkeypatch):
    calls = []

    def exchange(path, request, *, helper_uid):
        calls.append((path, request, helper_uid))
        return ()

    monkeypatch.setattr(protocol, "request_migration", exchange)
    lease = ActivationLease(str(uuid4()), "example.plugin", 3, 2, 1)
    path = Path("example.sock")
    await protocol.retirement_client(path, helper_uid=42)(lease)
    assert calls == [(path, protocol.RetirementRequest(**asdict(lease)), 42)]


def inventory(rows):
    conn = Mock()
    request = protocol.RetirementRequest(str(uuid4()), "example.plugin", 3, 2, 1)
    owner = Mock()
    owner.mappings.return_value.one_or_none.return_value = {
        "candidate": {},
        "slot_candidate": {"restart_boot_generation": 1},
    }
    conn.execute.side_effect = [owner, rows]
    return executable_inventory(conn, request)


def test_remove_skips_shared_trees_but_keeps_its_own_retirement_inventory():
    ours, shared, manifest = "a" * 64, "b" * 64, "c" * 64
    assert inventory([(ours, manifest, manifest, False), (shared, manifest, manifest, True)]) == (
        (ours, manifest),
    )


@pytest.mark.parametrize("shared", [False, True])
def test_inconsistent_archive_manifest_blocks_retirement_even_for_shared_trees(shared):
    with pytest.raises(protocol.HelperError, match="quarantine_required"):
        inventory([("a" * 64, "b" * 64, "c" * 64, shared)])
