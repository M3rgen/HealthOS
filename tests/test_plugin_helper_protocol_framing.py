"""Migration helper protocol: request validation, framing limits, replies and the socket peer."""

import asyncio
import os
import socket
import threading
from dataclasses import asdict
from pathlib import Path

import pytest

from app.core import plugin_helper_protocol as protocol
from app.core.plugin_helper_protocol import (
    HelperError,
    MigrationRequest,
    RetirementRequest,
)
from app.core.plugin_types import ActivationLease

OPERATION = "6f1c1b0e-5b7f-4c5e-9d0a-0a1b2c3d4e5f"
DIGEST = "ab" * 32


def migration(**overrides) -> dict:
    fields = {
        "operation_id": OPERATION,
        "plugin_id": "acme.sample",
        "archive_hash": DIGEST,
        "manifest_hash": DIGEST,
        "target_revision": "r_1",
        "generation": 1,
        "boot_generation": 0,
        "fencing_token": 7,
    }
    return {**fields, **overrides}


def retirement(**overrides) -> dict:
    fields = {
        "operation_id": OPERATION,
        "plugin_id": "acme.sample",
        "generation": 2,
        "boot_generation": 1,
        "fencing_token": 3,
        "action": "remove",
    }
    return {**fields, **overrides}


def rejected(call, *args, **kwargs) -> str:
    with pytest.raises(HelperError) as caught:
        call(*args, **kwargs)
    return str(caught.value)


def test_decode_request_accepts_both_request_kinds():
    assert protocol.decode_request(migration()) == MigrationRequest(**migration())
    assert protocol.decode_request(migration(target_revision=None)).target_revision is None
    assert protocol.decode_request(retirement()) == RetirementRequest(
        OPERATION, "acme.sample", 2, 1, 3
    )


@pytest.mark.parametrize(
    "bad",
    [
        "text",
        [],
        {},
        {**migration(), "extra": 1},
        {k: v for k, v in migration().items() if k != "generation"},
        migration(archive_hash="AB" * 32),
        migration(archive_hash=DIGEST[:-1]),
        migration(manifest_hash=5),
        migration(target_revision="bad rev"),
        migration(target_revision=""),
        migration(target_revision=7),
        migration(operation_id="not-a-uuid"),
        migration(operation_id=OPERATION.upper()),
        migration(operation_id=7),
        migration(plugin_id="Acme.sample"),
        migration(plugin_id=None),
        migration(generation=0),
        migration(generation=True),
        migration(generation=2**63),
        migration(generation="1"),
        migration(boot_generation=-1),
        migration(fencing_token=0),
        retirement(action="install"),
        retirement(generation=0),
        retirement(plugin_id="x"),
    ],
)
def test_decode_request_rejections_use_one_fixed_code(bad):
    assert rejected(protocol.decode_request, bad) == "invalid_request"


def test_decode_request_boundaries_are_inclusive():
    top = 2**63 - 1
    request = protocol.decode_request(
        migration(generation=top, fencing_token=top, boot_generation=0)
    )
    assert request.generation == top


def test_unique_object_rejects_duplicate_keys():
    assert protocol.unique_object([("a", 1)]) == {"a": 1}
    assert rejected(protocol.unique_object, [("a", 1), ("a", 2)]) == "invalid_request"


def pair():
    left, right = socket.socketpair()
    left.settimeout(2)
    right.settimeout(2)
    return left, right


def frame(payload: bytes) -> bytes:
    return len(payload).to_bytes(4, "big") + payload


def test_frames_round_trip_and_enforce_the_send_limit():
    left, right = pair()
    with left, right:
        protocol.send(left, {"a": [1, "é"]}, 100)
        assert protocol.receive(right, 100) == {"a": [1, "é"]}
        assert rejected(protocol.send, left, {"a": "x" * 200}, 100) == "invalid_request"


def test_send_refuses_non_finite_numbers_before_writing():
    left, right = pair()
    with left, right, pytest.raises(ValueError, match="Out of range"):
        protocol.send(left, float("nan"), 100)


@pytest.mark.parametrize(
    ("raw", "limit"),
    [
        (frame(b"")[:4], 10),  # zero length
        (frame(b"x" * 11), 10),  # over the limit
        (frame(b"{bad"), 10),  # not JSON
        (frame(b'{"a":1,"a":2}'), 20),  # duplicate keys
        (b"\x00\x00", 10),  # truncated header then EOF
        (frame(b"12345")[:6], 10),  # truncated body then EOF
    ],
    ids=["zero", "oversize", "not-json", "duplicate", "short-header", "short-body"],
)
def test_receive_rejects_malformed_frames(raw, limit):
    left, right = pair()
    with left, right:
        left.sendall(raw)
        left.shutdown(socket.SHUT_WR)
        assert rejected(protocol.receive, right, limit) == "invalid_request"


def test_receive_times_out_without_data():
    left, right = pair()
    with left, right:
        assert rejected(protocol.receive, right, 10, 0) == "invalid_request"


def test_peer_uid_reports_the_socket_owner_and_refuses_non_unix_sockets():
    left, right = pair()
    with left, right:
        assert protocol.peer_uid(left) == os.getuid()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
        assert rejected(protocol.peer_uid, tcp) == "peer_denied"


def test_peer_uid_denies_when_no_credential_option_exists(monkeypatch):
    left, right = pair()
    with left, right:
        monkeypatch.delattr(protocol.socket, "SO_PEERCRED", raising=False)
        monkeypatch.delattr(protocol.socket, "LOCAL_PEERCRED", raising=False)
        assert rejected(protocol.peer_uid, left) == "peer_denied"


@pytest.mark.parametrize(
    ("path", "ok"),
    [
        ("versions/001_init.py", True),
        ("versions/001_init.sql", False),
        ("../x.py", False),
        ("/abs.py", False),
    ],
)
def test_valid_result_path(path, ok):
    assert protocol.valid_result_path(path) is ok


def entry(**overrides) -> dict:
    fields = {
        "revision": "r1",
        "parents": ["r0"],
        "path": "versions/r1.py",
        "sha256": DIGEST,
    }
    return {**fields, **overrides}


def test_response_graph_returns_applied_entries():
    assert protocol.response_graph({"applied": []}) == ()
    assert protocol.response_graph({"applied": [entry()]}) == (entry(),)


@pytest.mark.parametrize(
    "bad",
    [
        "x",
        {},
        {"applied": "x"},
        {"applied": [], "extra": 1},
        {"applied": [None] * 1025},
        {"applied": ["x"]},
        {"applied": [{"revision": "r"}]},
        {"applied": [entry(parents="r0")]},
        {"applied": [entry(parents=["r"] * 9)]},
        {"applied": [entry(parents=[3])]},
        {"applied": [entry(revision="bad rev")]},
        {"applied": [entry(sha256="short")]},
        {"applied": [entry(sha256=1)]},
        {"applied": [entry(path="data.txt")]},
        {"applied": [entry(path=3)]},
    ],
)
def test_response_graph_rejections(bad):
    assert rejected(protocol.response_graph, bad) == "helper_unavailable"


def test_response_graph_passes_known_error_codes_and_hides_unknown_ones():
    assert rejected(protocol.response_graph, {"error": "migration_refused"}) == "migration_refused"
    assert rejected(protocol.response_graph, {"error": "stack trace here"}) == "helper_unavailable"
    assert rejected(protocol.response_graph, {"error": 5}) == "helper_unavailable"


def reply(payload: bytes, *, retirement=False):
    left, right = pair()
    with left, right:
        left.sendall(frame(payload))
        return protocol.dispatched_result(right, retirement=retirement)


def test_dispatched_result_returns_the_applied_graph_or_empty_retirement():
    assert reply(b'{"applied":[]}') == ()
    assert reply(b'{"retired":true}', retirement=True) == ()


@pytest.mark.parametrize(
    ("payload", "retire", "code"),
    [
        (b'{"error":"candidate_mismatch"}', False, "candidate_mismatch"),
        (b'{"error":"candidate_in_use"}', True, "candidate_in_use"),
        (b'{"error":"made_up"}', False, "quarantine_required"),
        (b'{"applied":"x"}', False, "quarantine_required"),
        (b'{"retired":false}', True, "quarantine_required"),
        (b'{"retired":true}', False, "quarantine_required"),
        (b'{"applied":[]}', True, "quarantine_required"),
        (b"[]", True, "quarantine_required"),
        (b"not json", False, "quarantine_required"),
    ],
)
def test_dispatched_result_failures(payload, retire, code):
    left, right = pair()
    with left, right:
        left.sendall(frame(payload))
        assert rejected(protocol.dispatched_result, right, retirement=retire) == code


def test_dispatched_result_treats_a_lost_reply_as_quarantine():
    left, right = pair()
    with right:
        left.close()
        assert rejected(protocol.dispatched_result, right) == "quarantine_required"


class FakeHelper:
    """A tiny Unix-socket server speaking the helper side of the protocol."""

    def __init__(self, directory: Path, script):
        self.path = directory / "h.sock"
        self.script = script
        self.seen: list[object] = []
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(os.fspath(self.path.name))
        self.listener.listen(1)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        try:
            connection, _ = self.listener.accept()
        except OSError:
            return
        with connection:
            connection.settimeout(3)
            try:
                self.script(connection, self.seen)
            except OSError:
                pass

    def close(self):
        self.listener.close()
        self.thread.join(timeout=3)


@pytest.fixture
def helper(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    created: list[FakeHelper] = []

    def start(script):
        server = FakeHelper(tmp_path, script)
        created.append(server)
        return server

    yield start
    for server in created:
        server.close()


def greet(connection):
    connection.sendall(frame(b'{"ready":true}'))


def run_request(server, request):
    return protocol.request_migration(Path(server.path.name), request, helper_uid=os.getuid())


def test_migration_round_trip_against_a_helper(helper):
    def script(connection, seen):
        greet(connection)
        seen.append(protocol.receive(connection, protocol.REQUEST_BYTES))
        protocol.send(connection, {"applied": [entry()]}, protocol.RESULT_BYTES)

    server = helper(script)
    request = MigrationRequest(**migration())
    assert run_request(server, request) == (entry(),)
    assert server.seen == [asdict(request)]


def test_retirement_round_trip_against_a_helper(helper):
    def script(connection, seen):
        greet(connection)
        seen.append(protocol.receive(connection, protocol.REQUEST_BYTES))
        protocol.send(connection, {"retired": True}, 100)

    server = helper(script)
    request = RetirementRequest(**retirement())
    assert run_request(server, request) == ()
    assert server.seen[0]["action"] == "remove"


def test_request_migration_validates_before_connecting(tmp_path):
    bad = MigrationRequest(**migration(generation=0))
    assert rejected(protocol.request_migration, tmp_path / "missing", bad, helper_uid=0) == (
        "invalid_request"
    )


def test_missing_helper_socket_is_reported_as_unavailable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    request = MigrationRequest(**migration())
    assert (
        rejected(protocol.request_migration, Path("absent.sock"), request, helper_uid=os.getuid())
        == "helper_unavailable"
    )


def test_wrong_helper_uid_is_denied_before_any_consent_is_sent(helper):
    def script(connection, seen):
        greet(connection)
        seen.append(connection.recv(1))

    server = helper(script)
    request = MigrationRequest(**migration())
    code = rejected(
        protocol.request_migration, Path(server.path.name), request, helper_uid=os.getuid() + 1
    )
    assert code == "peer_denied"
    assert server.seen in ([], [b""])


@pytest.mark.parametrize(
    ("greeting", "code"),
    [
        (b'{"error":"peer_denied"}', "peer_denied"),
        (b'{"ready":false}', "helper_unavailable"),
        (b'{"hello":1}', "helper_unavailable"),
    ],
)
def test_helper_greeting_must_be_exactly_ready(helper, greeting, code):
    def script(connection, seen):
        connection.sendall(frame(greeting))

    server = helper(script)
    assert rejected(run_request, server, MigrationRequest(**migration())) == code


def test_a_helper_that_closes_before_replying_forces_quarantine(helper):
    def script(connection, seen):
        greet(connection)
        protocol.receive(connection, protocol.REQUEST_BYTES)

    server = helper(script)
    assert rejected(run_request, server, MigrationRequest(**migration())) == ("quarantine_required")


def test_a_failed_send_forces_quarantine(helper, monkeypatch):
    def script(connection, seen):
        greet(connection)

    server = helper(script)

    def broken(*_args):
        raise BrokenPipeError

    monkeypatch.setattr(protocol, "send", broken)
    assert rejected(run_request, server, MigrationRequest(**migration())) == ("quarantine_required")


def test_retirement_client_sends_only_the_lease(monkeypatch):
    captured = {}

    def fake(path, request, *, helper_uid):
        captured.update(path=path, request=request, uid=helper_uid)
        return ()

    monkeypatch.setattr(protocol, "request_migration", fake)
    retire = protocol.retirement_client(Path("sock"), helper_uid=42)
    lease = ActivationLease(OPERATION, "acme.sample", 2, 1, 3)
    assert asyncio.run(retire(lease)) is None
    assert captured["request"] == RetirementRequest(OPERATION, "acme.sample", 2, 1, 3)
    assert (captured["path"], captured["uid"]) == (Path("sock"), 42)
