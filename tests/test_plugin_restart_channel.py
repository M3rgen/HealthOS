"""Managed supervisor channel replies and restart arming refusals."""

import os
import socket
import threading
import time
from uuid import UUID

import pytest
from test_plugin_restart_auth import OPERATION, Supervisor, host  # noqa: F401

from app.services.operations.plugin_restart import (
    CHANNEL_ENV,
    Boot,
    ManagedSupervisor,
    RestartUnavailable,
)


class Peer:
    """Plays the supervisor end of the inherited datagram socket."""

    def __init__(self, answer, kind=socket.SOCK_DGRAM):
        self.answer = answer
        self.requests = []
        self.left, self.right = socket.socketpair(socket.AF_UNIX, kind)
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        self.right.settimeout(5)
        try:
            packet = self.right.recv(512).decode()
        except OSError:
            return
        nonce, request = packet.split(" ", 1)
        self.requests.append(request)
        reply = self.answer(nonce, request)
        if reply is not None:
            self.right.send(reply.encode())

    def close(self):
        self.thread.join(5)
        self.left.close()
        self.right.close()


@pytest.fixture
def peer():
    peers = []

    def make(answer, kind=socket.SOCK_DGRAM):
        created = Peer(answer, kind)
        peers.append(created)
        return created

    yield make
    for created in peers:
        created.close()


def test_probe_parses_supervisor_boot(peer):
    channel = peer(lambda nonce, _: f"{nonce} ok 4 {OPERATION} 1 1900000000.5 77.25")
    boot = ManagedSupervisor(channel.left.fileno()).probe()
    assert boot == Boot(4, OPERATION, True, 1900000000.5, 77.25)
    assert channel.requests == ["probe"]


@pytest.mark.parametrize(
    "fields",
    ["4 - 1 1.0", "four - 1 1.0 2.0", "4 not-a-uuid 1 1.0 2.0", "4 - 1 1.0 later"],
    ids=["missing-field", "generation", "operation", "clock"],
)
def test_malformed_probe_reply_is_unsupported(peer, fields):
    channel = peer(lambda nonce, _: f"{nonce} ok {fields}")
    with pytest.raises(RestartUnavailable, match="^unsupported_runtime$"):
        ManagedSupervisor(channel.left.fileno()).probe()


@pytest.mark.parametrize(
    "reply",
    [lambda nonce: f"{'0' * 24} ok", lambda nonce: f"{nonce} refused", lambda nonce: nonce],
    ids=["other-nonce", "refused", "bare-nonce"],
)
def test_unmatched_or_refused_reply_makes_restart_unavailable(peer, reply):
    channel = peer(lambda nonce, _: reply(nonce))
    with pytest.raises(RestartUnavailable, match="^restart_unavailable$"):
        ManagedSupervisor(channel.left.fileno()).restart(OPERATION, 3)
    assert channel.requests == [f"restart 3 {OPERATION}"]


def test_stream_socket_is_not_a_supervisor_channel(peer):
    channel = peer(lambda nonce, _: f"{nonce} ok", kind=socket.SOCK_STREAM)
    with pytest.raises(RestartUnavailable, match="^unsupported_runtime$"):
        ManagedSupervisor(channel.left.fileno()).probe()
    channel.right.close()


def test_non_ascii_reply_is_unsupported(peer):
    def answer(nonce, _):
        channel.right.send(f"{nonce} ok ".encode() + "é".encode())

    channel = peer(answer)
    with pytest.raises(RestartUnavailable, match="^unsupported_runtime$"):
        ManagedSupervisor(channel.left.fileno()).probe()


@pytest.mark.parametrize(
    ("reported", "expected"),
    [("0", None), ("-3", None), ("inf", None), ("nan", None), ("text", None)],
)
def test_shutdown_deadline_ignores_unusable_values(peer, reported, expected):
    channel = peer(lambda nonce, _: f"{nonce} ok {reported}")
    assert ManagedSupervisor(channel.left.fileno()).shutdown_remaining() is expected
    assert channel.requests == ["shutdown-deadline"]


def test_shutdown_deadline_reports_remaining_time(peer):
    deadline = time.monotonic() + 30
    channel = peer(lambda nonce, _: f"{nonce} ok {deadline}")
    remaining = ManagedSupervisor(channel.left.fileno()).shutdown_remaining()
    assert remaining is not None and 0 < remaining <= 30
    assert ManagedSupervisor(None).shutdown_remaining() is None


@pytest.mark.parametrize(
    ("ready", "uid"),
    [("0", 1234), ("1", 0), ("1", None)],
    ids=["not-ready", "root-helper", "same-user-helper"],
)
def test_activation_requires_ready_boot_and_separate_helper_user(peer, tmp_path, ready, uid):
    channel = peer(lambda nonce, _: f"{nonce} ok 4 - {ready} 1.0 2.0")
    helper_uid = os.geteuid() if uid is None else uid
    supervisor = ManagedSupervisor(channel.left.fileno())
    assert not supervisor.activation_supported(tmp_path / "helper.sock", helper_uid)


def test_activation_requires_reachable_helper(peer, tmp_path):
    channel = peer(lambda nonce, _: f"{nonce} ok 4 - 1 1.0 2.0")
    supervisor = ManagedSupervisor(channel.left.fileno())
    assert not supervisor.activation_supported(tmp_path / "missing.sock", os.geteuid() + 1)


@pytest.mark.parametrize(
    ("value", "managed", "expected"),
    [("7", "auto", 7), ("2", "auto", None), ("x7", "auto", None), ("7", "off", None)],
)
def test_channel_descriptor_comes_only_from_managed_environment(
    monkeypatch, value, managed, expected
):
    monkeypatch.setenv(CHANNEL_ENV, value)
    monkeypatch.setenv("HEALTHOS_PLUGIN_MANAGED_RESTART", managed)
    assert ManagedSupervisor.from_environment().descriptor == expected


class NotReady(Supervisor):
    def probe(self):
        return Boot(5, None, False, 1900000000, 4000)


class Refusing(Supervisor):
    def restart(self, operation, generation):
        raise RestartUnavailable("restart_unavailable")


async def test_restart_needs_ready_boot(host):  # noqa: F811
    with pytest.raises(RestartUnavailable, match="^unsupported_runtime$"):
        await host.old.restart(NotReady(), OPERATION, host.actor)
    assert host.old.armed_digest is None


async def test_restart_needs_pending_operation(host):  # noqa: F811
    other = UUID("00000000-0000-4000-8000-000000000001")
    with pytest.raises(RestartUnavailable, match="^restart_not_pending$"):
        await host.old.restart(Supervisor(), other, host.actor)


async def test_refused_supervisor_restart_revokes_armed_handoff(host):  # noqa: F811
    with pytest.raises(RestartUnavailable, match="^restart_unavailable$"):
        await host.old.restart(Refusing(), OPERATION, host.actor)
    assert host.old.armed_digest is None
    successor = host.start()
    assert not await successor.restore(host.boot)
    assert not successor.sessions.valid(host.cookie)


async def test_empty_logout_changes_nothing(host):  # noqa: F811
    await host.arm()
    await host.old.logout([])
    assert host.old.armed_digest == host.actor
