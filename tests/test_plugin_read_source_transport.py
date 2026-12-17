"""Exercise the exact outgoing request and all network refusal boundaries without sockets."""

import asyncio
import ipaddress
import json
import socket
import ssl
import time
from dataclasses import replace
from threading import Event

import pytest
from support.plugin_read_source import BASE, ID, PEER, TOKEN, Wire, bound, prepare, revision

from app.core.plugin_http import Address, PinnedTlsTransport
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_read_http import (
    READ_BYTES,
    ReadSourceNetworkPolicy,
    ReadSourceTarget,
    deployment_inventory,
)
from plugin_testkit.healthos_plugin_testkit.host import MockApprovedRead, MockHTTP


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://source.example",
        "HTTPS://source.example/intervals",
        "https://Source.example/intervals",
        "https://source.example:444/intervals",
        "https://source.example/intervals?",
        "https://source.example/intervals#",
        "https://name@source.example/intervals",
        "https://source.example./intervals",
        "https://*.example/intervals",
        "https://source.example/a/%2e",
        "https://source.example/a/..",
        "https://source.example/a//b",
        "https://source.example/a/",
        "https://source.example/a\\b",
        "https://source.example/a\t",
        "https://100.72.7.7/intervals",
        "https://[fd35::100]/intervals",
    ],
)
def test_configured_endpoint_is_exact(endpoint):
    with pytest.raises(PluginHttpError, match="forbidden_url"):
        ReadSourceTarget.parse(endpoint)
    assert ReadSourceTarget.parse(BASE.replace(".example", ".example:443")).endpoint == BASE


def test_incomplete_or_writable_stack_inventory_fails_closed(tmp_path, monkeypatch):
    inventory = tmp_path / "stack.json"
    stack_ip = ipaddress.ip_address("10.70.5.7")
    monkeypatch.setattr("app.core.plugin_read_http._system_addresses", lambda: {stack_ip})
    configured = frozenset({"db.example", "bridge.example"})
    raw = {"services": {"db.example": ["172.29.2.5"]}, "networks": ["172.29.2.0/24"]}
    inventory.write_text(json.dumps(raw))
    with pytest.raises(PluginHttpError, match="network_disabled"):
        deployment_inventory(inventory, configured)
    raw["services"]["bridge.example"] = ["100.72.7.8"]
    inventory.write_text(json.dumps(raw))
    policy = deployment_inventory(inventory, configured)
    assert policy.select("source.example", [PEER]) == (PEER,)
    for protected in ("10.70.5.7", "100.72.7.8", "172.29.2.29"):
        with pytest.raises(PluginHttpError, match="forbidden_address"):
            policy.select("alias.example", [Address(socket.AF_INET, protected)])
    inventory.chmod(0o666)
    with pytest.raises(PluginHttpError, match="network_disabled"):
        deployment_inventory(inventory, configured)


async def test_exact_get_only_before_dns(sessions, tmp_path):
    service, network = await prepare(sessions, tmp_path)
    call = await bound(service)
    for method, url, options in [
        ("POST", BASE, {}),
        ("HEAD", BASE, {}),
        ("get", BASE, {}),
        ("GET", BASE, {"headers": {}}),
        ("GET", BASE, {"body": b""}),
        ("GET", BASE, {"json": {}}),
        ("GET", BASE, {"idempotency_key": "fixture"}),
        ("GET", BASE, {"response_sink": object()}),
        ("GET", BASE.replace(".example", ".example:443"), {}),
        ("GET", BASE + "/", {}),
        ("GET", BASE + "?a=1#fragment", {}),
        ("GET", BASE + "?a=%N0", {}),
        ("GET", BASE + "?" + "a" * 2049, {}),
        ("GET", BASE + "?day=ş", {}),
    ]:
        with pytest.raises(PluginHttpError):
            await call.request(method, url, **options)
    assert len(network.resolves) == 1 and not network.requests
    assert (await call.request("GET", BASE + "?" + "a" * 2048)).status_code == 200
    [request] = network.requests
    assert request.method == "GET" and request.body is None
    assert request.headers == {"Authorization": f"Bearer {TOKEN}"}
    assert request.target == "/intervals?" + "a" * 2048 and request.address == PEER


async def test_percent_encoded_query_limit_counts_every_wire_byte(sessions, tmp_path):
    service, network = await prepare(sessions, tmp_path)
    call = await bound(service)
    query = "q=" + "%2F" * 682
    assert len(query.encode("ascii")) == 2048
    with pytest.raises(PluginHttpError, match="forbidden_url"):
        await call.request("GET", BASE + "?" + query + "a")
    assert len(network.resolves) == 1 and not network.requests
    assert (await call.request("GET", BASE + "?" + query)).status_code == 200
    assert [request.target for request in network.requests] == ["/intervals?" + query]


async def test_dns_all_answers_pinned_and_rechecked(sessions, tmp_path):
    service, network = await prepare(sessions, tmp_path, approve=False)
    view, _ = await service.view(ID)
    other = Address(socket.AF_INET6, "fd12:3456::42")
    network.answers = [PEER, other, Address(socket.AF_INET, "203.0.113.15")]
    with pytest.raises(ValueError, match="network_unavailable"):
        await service.approve(ID, revision(view), lambda binding: None)
    assert not network.requests
    network.answers.pop()
    await service.approve(ID, revision(view), lambda binding: None)
    call = await bound(service)
    network.answers[:] = [other]
    await call.request("GET", BASE)
    assert network.requests[0].address == other
    network.answers.append(Address(socket.AF_INET, "100.72.7.8"))
    with pytest.raises(PluginHttpError, match="forbidden_address"):
        await call.request("GET", BASE)
    assert len(network.requests) == 1


@pytest.mark.parametrize(
    "value",
    [
        "127.0.0.1",
        "0.0.0.0",
        "224.1.2.3",
        "255.255.255.255",
        "240.0.0.1",
        "169.254.169.254",
        "100.100.100.100",
        "100.100.100.200",
        "100.64.0.0",
        "2002:a00:701::",
        "fd00:ec2::254",
        "fd20:ce::254",
        "::ffff:10.0.7.1",
        "fe80::5%3",
        "fd32::11%13",
        "fd32::22",
        "10.10.70.42",
        "172.20.7.5",
    ],
)
async def test_local_metadata_and_stack_addresses_refused(sessions, tmp_path, value):
    service, network = await prepare(sessions, tmp_path, approve=False)
    network.policy = ReadSourceNetworkPolicy(
        frozenset({"stack.example"}),
        frozenset(map(ipaddress.ip_address, ("10.10.70.42", "fd32::22"))),
        (ipaddress.ip_network("172.20.7.0/24"),),
    )
    network.answers.append(Address(socket.AF_INET6 if ":" in value else socket.AF_INET, value))
    view, _ = await service.view(ID)
    with pytest.raises(ValueError, match="network_unavailable"):
        await service.approve(ID, revision(view), lambda binding: None)
    assert not network.requests
    network.answers = [PEER]
    await service.approve(ID, revision(view), lambda binding: None)
    assert (await (await bound(service)).request("GET", BASE)).body == b"synthetic-result"
    network.policy = replace(network.policy, hosts=frozenset({"source.example"}))
    calls = len(network.resolves)
    with pytest.raises(PluginHttpError, match="forbidden_address"):
        await (await bound(service)).request("GET", BASE)
    assert len(network.resolves) == calls and len(network.requests) == 1


@pytest.mark.parametrize("status", [300, 301, 302, 304, 399, 401, 500])
async def test_no_redirect_or_304(sessions, tmp_path, status):
    service, network = await prepare(sessions, tmp_path)
    response = Wire(status=status, headers={"Location": BASE + "/other"})
    network.respond = lambda: response
    with pytest.raises(PluginHttpError):
        await (await bound(service)).request("GET", BASE)
    assert len(network.requests) == 1 and response.body.closed


async def test_chain_name_peer_and_trust_mandatory(sessions, tmp_path, monkeypatch):
    service, network = await prepare(sessions, tmp_path)
    verified = PinnedTlsTransport()
    assert verified.context.verify_mode == ssl.CERT_REQUIRED and verified.context.check_hostname
    assert verified.context.minimum_version >= ssl.TLSVersion.TLSv1_2
    assert verified.context.keylog_filename is None
    use_tls = replace(network.deployment(), transport=lambda: verified)
    service.deployment = use_tls
    opened = []

    class Socket:
        def settimeout(self, value):
            assert 0 < value <= 5

        def connect(self, address):
            assert address == (PEER.value, 443)

        def getpeername(self):
            return ("100.72.7.8", 443)

        def sendall(self, value):
            pytest.fail("HTTP bytes reached an unverified peer")

        def close(self):
            opened.append("closed")

    def wrap(raw, *, server_hostname, suppress_ragged_eofs):
        assert server_hostname == "source.example" and not suppress_ragged_eofs
        return raw

    monkeypatch.setattr("app.core.plugin_http.socket.socket", lambda *args: Socket())
    verified.context.wrap_socket = wrap
    with pytest.raises(PluginHttpError, match="peer_address_mismatch"):
        await (await bound(service)).request("GET", BASE)
    for certificate_error in ("unknown CA", "expired certificate", "wrong SAN"):

        def reject(*args, certificate_error=certificate_error, **kwargs):
            raise ssl.SSLCertVerificationError(certificate_error)

        verified.context.wrap_socket = reject
        with pytest.raises(PluginHttpError, match="^transport_failed$"):
            await (await bound(service)).request("GET", BASE)
    assert opened


async def test_deadline_and_streamed_limit(sessions, tmp_path):
    service, network = await prepare(sessions, tmp_path)
    call = await bound(service)
    for response, code in [
        (Wire(headers={"Content-Length": str(READ_BYTES + 1)}), "response_limit"),
        (Wire(b"x" * (READ_BYTES + 1)), "response_limit"),
        (Wire(b"12", headers={"Content-Length": "1"}), "incomplete_response"),
        (Wire(headers={"Content-Encoding": "gzip"}), "unexpected_content_encoding"),
    ]:
        network.respond = lambda response=response: response
        with pytest.raises(PluginHttpError, match=code):
            await call.request("GET", BASE)
        assert response.body.closed
    network.respond = lambda: Wire(b"x" * READ_BYTES)
    assert len((await call.request("GET", BASE)).body) == READ_BYTES
    ticks = [time.monotonic()]
    service.deployment = network.deployment(lambda: ticks[0])
    call = await bound(service)

    class Late(Wire):
        def read(self, size):
            ticks[0] += 5.01
            return super().read(size)

    late = Late()
    network.respond = lambda: late
    with pytest.raises(PluginHttpError, match="response_deadline"):
        await call.request("GET", BASE)
    assert late.body.closed


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ('Application/JSON; note="a;b"; Charset="UTF-8"', "application/json; charset=utf-8"),
        (r'text/plain; charset="UTF\-8"', "text/plain; charset=utf-8"),
        ("application/json; version=1", "application/json"),
        ("text/csv; charset=ISO-8859-9", "text/csv; charset=iso-8859-9"),
        ("application/json; charset=utf-8; CHARSET=utf-8", "application/json"),
        ('application/json; charset="utf-\t8"', "application/json"),
        ('application/json; charset="utf-8', "application/json"),
        ('application/json; charset="two tokens"', "application/json"),
        ("application/json; charset=utf-8; other=" + "a" * 4057, "application/json; charset=utf-8"),
        ("application/json; charset=utf-8; other=" + "a" * 4058, "application/json"),
        ("text/html; charset=utf-8", "application/octet-stream"),
        (None, "application/octet-stream"),
    ],
)
async def test_read_source_content_type_matches_testkit(sessions, tmp_path, header, expected):
    service, network = await prepare(sessions, tmp_path)
    response = Wire()
    response.headers.pop("Content-Type")
    if header is not None:
        response.headers["cOnTeNt-TyPe"] = header
    network.respond = lambda: response
    mock = MockHTTP()
    mock.respond("GET", BASE, body=b"synthetic-result", headers=response.headers)
    kit = MockApprovedRead(ReadSourceTarget.parse(BASE), mock)

    actual = await (await bound(service)).request("GET", BASE)
    simulated = await kit.request("GET", BASE)

    assert actual.headers == simulated.headers == {"content-type": expected}
    assert actual.body == simulated.body == b"synthetic-result"


async def test_credential_never_crosses_broker(sessions, tmp_path):
    service, network = await prepare(sessions, tmp_path)
    call = await bound(service)
    network.respond = lambda: Wire(TOKEN.encode())
    with pytest.raises(PluginHttpError, match="^transport_failed$"):
        await call.request("GET", BASE)
    network.respond = lambda: Wire(headers={"Content-Type": f"text/plain; charset={TOKEN.upper()}"})
    with pytest.raises(PluginHttpError, match="^transport_failed$"):
        await call.request("GET", BASE)
    network.respond = lambda: Wire(headers={"Authorization": f"Bearer {TOKEN}"})
    result = await call.request("GET", BASE)
    assert result.headers == {"content-type": "application/json"} and TOKEN not in repr(result)


async def test_revoke_racing_open_discards_result(sessions, tmp_path, monkeypatch):
    service, network = await prepare(sessions, tmp_path)
    call = await bound(service)
    entered, finish = Event(), Event()
    withdrawn = asyncio.Event()
    withdraw = service.withdraw

    def signal(owner):
        withdraw(owner)
        withdrawn.set()

    monkeypatch.setattr(service, "withdraw", signal)

    def respond():
        entered.set()
        if not finish.wait(3):
            raise RuntimeError("fixture barrier elapsed")
        return Wire()

    network.respond = respond
    view, _ = await service.view(ID)
    pending = asyncio.create_task(call.request("GET", BASE))
    assert await asyncio.to_thread(entered.wait, 3)
    revoke = asyncio.create_task(service.revoke(ID, revision(view)))
    try:
        await asyncio.wait_for(withdrawn.wait(), 2)
    finally:
        finish.set()
    with pytest.raises(PluginHttpError, match="network_disabled"):
        await pending
    await revoke
    with pytest.raises(PluginHttpError, match="network_disabled"):
        await call.request("GET", BASE)
    assert len(network.requests) == 1
