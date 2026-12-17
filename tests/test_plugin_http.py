"""Pinned wire tests: DNS rebinding, TLS identity, redirects, limits and no-network mode."""

import io
import ipaddress
import socket
import ssl
from unittest.mock import Mock

import pytest

from app.core.plugin_http import (
    Address,
    OfflineTransport,
    PinnedTlsTransport,
    PluginHttpClient,
    PluginHttpError,
    TlsResponse,
    validate_addresses,
)
from tests.support.host_clock import host_now

PUBLIC = str(ipaddress.IPv4Address(134744072))
OTHER = str(ipaddress.IPv4Address(16843009))
PRIVATE = str(ipaddress.IPv4Address(2130706433))


def addresses(value=PUBLIC):
    return (Address(socket.AF_INET, value),)


class Wire:
    def __init__(self, status=200, headers=None, body=b"ok"):
        self.status_code = status
        self.headers = headers or {}
        self.stream = io.BytesIO(body)
        self.closed = False

    def read(self, size):
        return self.stream.read(size)

    def close(self):
        self.closed = True


class Transport:
    def __init__(self, *responses):
        self.responses = list(responses) or [Wire()]
        self.requests = []

    def open(self, request):
        self.requests.append(request)
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


async def test_validated_address_is_the_only_connect_target_and_identity_encoding():
    resolver = Mock(return_value=addresses())
    transport = Transport()
    client = PluginHttpClient(["api.example.org"], transport=transport, resolver=resolver)
    assert (await client.request("GET", "https://api.example.org/data")).body == b"ok"
    resolver.assert_called_once_with("api.example.org")
    request = transport.requests[0]
    assert request.address.value == PUBLIC
    assert request.host == "api.example.org"
    assert (request.connect_timeout, request.read_timeout) == (5, 30)
    assert request.target == "/data"


@pytest.mark.parametrize(
    "url",
    [
        "http://api.example.org/data",
        "https://user:secret" + chr(64) + "api.example.org/data",
        "https://api.example.org:444/data",
        "https://api.example.org/#fragment",
        "https://api.example.org.evil.org/",
        "https://API.EXAMPLE.ORG/",
        "https://" + PRIVATE + "/",
        "https://api.example.org/\r\nInjected: x",
    ],
)
async def test_bad_url_never_reaches_resolver_or_transport(url):
    resolver, transport = Mock(), Transport()
    client = PluginHttpClient(["api.example.org"], transport=transport, resolver=resolver)
    with pytest.raises(PluginHttpError, match="forbidden_url"):
        await client.request("GET", url)
    resolver.assert_not_called()
    assert not transport.requests


@pytest.mark.parametrize(
    "value",
    [
        0,
        2130706433,
        2852039166,
        167772161,
        3232235777,
        3758096385,
        4294967295,
    ],
)
async def test_nonpublic_addresses_rejected(value):
    transport = Transport()
    client = PluginHttpClient(
        ["api.example.org"],
        transport=transport,
        resolver=lambda _: addresses(str(ipaddress.IPv4Address(value))),
    )
    with pytest.raises(PluginHttpError, match="forbidden_address"):
        await client.request("GET", "https://api.example.org/")
    assert not transport.requests


def test_mixed_dns_and_ipv6_transition_addresses_rejected():
    with pytest.raises(PluginHttpError):
        validate_addresses((*addresses(), *addresses(PRIVATE)))
    mapped = str(ipaddress.IPv6Address((65535 << 32) + int(ipaddress.IPv4Address(PUBLIC))))
    with pytest.raises(PluginHttpError):
        validate_addresses((Address(socket.AF_INET6, mapped),))
    with pytest.raises(PluginHttpError):
        validate_addresses((Address(socket.AF_INET6, PUBLIC),))


@pytest.mark.parametrize("other_answers", [(), addresses()])
async def test_site_local_ipv6_requires_an_exact_destination_grant(other_answers):
    site_local = Address(socket.AF_INET6, str(ipaddress.IPv6Address((0xFEC0 << 112) + 1)))
    granted = "https://api.example.org/granted"
    transport = Transport()
    client = PluginHttpClient(
        ["api.example.org"],
        transport=transport,
        resolver=lambda _: (*other_answers, site_local),
        local_destinations=[granted],
    )
    with pytest.raises(PluginHttpError, match="forbidden_address"):
        await client.request("GET", "https://api.example.org/ordinary")
    assert not transport.requests
    assert (await client.request("GET", granted)).body == b"ok"


async def test_offline_mode_never_even_resolves():
    resolver = Mock(side_effect=AssertionError("network"))
    client = PluginHttpClient(["api.example.org"], resolver=resolver, transport=OfflineTransport())
    with pytest.raises(PluginHttpError, match="network_disabled"):
        await client.request("GET", "https://api.example.org/")
    resolver.assert_not_called()


@pytest.mark.parametrize(
    "headers,body,error",
    [
        ({"content-length": "5"}, b"hello", "response_limit"),
        ({}, b"hello", "response_limit"),
        ({"content-encoding": "gzip"}, b"zip", "unexpected_content_encoding"),
        ({"content-length": "4"}, b"abc", "incomplete_response"),
        ({"content-length": "-1"}, b"", "response_limit"),
    ],
)
async def test_response_budgets_and_encoding(headers, body, error):
    wire = Wire(headers=headers, body=body)
    client = PluginHttpClient(
        ["api.example.org"],
        transport=Transport(wire),
        resolver=lambda _: addresses(),
        response_limit=4,
    )
    with pytest.raises(PluginHttpError, match=error):
        await client.request("GET", "https://api.example.org/")
    assert wire.closed


@pytest.mark.parametrize(
    "headers",
    [
        {"Host": "evil"},
        {"Authorization": "x\r\nInjected: y"},
        {"Accept-Encoding": "gzip"},
        {"X-Key": "a", "x-key": "b"},
    ],
)
async def test_header_smuggling_rejected_before_network(headers):
    resolver = Mock()
    client = PluginHttpClient(["api.example.org"], transport=Transport(), resolver=resolver)
    with pytest.raises(PluginHttpError, match="invalid_request_headers"):
        await client.request("GET", "https://api.example.org/", headers=headers)
    resolver.assert_not_called()


async def test_local_sender_requires_exact_operator_destination():
    transport = Transport()
    client = PluginHttpClient(
        ["receiver.example.org"],
        transport=transport,
        resolver=lambda _: addresses(PRIVATE),
        local_destinations=["https://receiver.example.org/approved"],
    )
    await client.post("https://receiver.example.org/approved", json={"synthetic": 1})
    with pytest.raises(PluginHttpError, match="forbidden_address"):
        await client.post("https://receiver.example.org/other", json={"synthetic": 1})


async def test_real_transport_keeps_tls_verification_and_sni_with_pinned_connect(monkeypatch):
    transport = PinnedTlsTransport()
    assert transport.context.check_hostname
    assert transport.context.verify_mode == ssl.CERT_REQUIRED
    raw = Mock()
    context = Mock()
    context.wrap_socket.side_effect = ssl.SSLCertVerificationError("sensitive certificate name")
    transport.context = context
    monkeypatch.setattr(socket, "socket", Mock(return_value=raw))
    client = PluginHttpClient(
        ["api.example.org"], transport=transport, resolver=lambda _: addresses()
    )
    with pytest.raises(PluginHttpError, match="transport_failed"):
        await client.request("GET", "https://api.example.org/")
    monkeypatch.undo()
    raw.connect.assert_called_once_with((PUBLIC, 443))
    context.wrap_socket.assert_called_once_with(
        raw, server_hostname="api.example.org", suppress_ragged_eofs=False
    )
    raw.close.assert_called_once()


async def test_peer_mismatch_is_refused_before_http_bytes(monkeypatch):
    transport = PinnedTlsTransport()
    raw, connection, context = Mock(), Mock(), Mock()
    context.wrap_socket.return_value = connection
    connection.getpeername.return_value = (OTHER, 443)
    transport.context = context
    monkeypatch.setattr(socket, "socket", Mock(return_value=raw))
    client = PluginHttpClient(
        ["api.example.org"], transport=transport, resolver=lambda _: addresses()
    )
    with pytest.raises(PluginHttpError, match="peer_address_mismatch"):
        await client.request("GET", "https://api.example.org/")
    monkeypatch.undo()
    connection.sendall.assert_not_called()
    connection.close.assert_called_once()


@pytest.mark.parametrize(
    "status, field",
    [(b"200 OK", b"Content-Length: 2"), (b"304 Not Modified", b'ETag: "cached"')],
)
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_tls_rejects_header_parser_defects_before_using_the_response(
    monkeypatch, method, status, field
):
    transport = PinnedTlsTransport()
    raw, connection, context = Mock(), Mock(), Mock()
    context.wrap_socket.return_value = connection
    transport.context = context
    monkeypatch.setattr(socket, "socket", Mock(return_value=raw))
    connection.getpeername.return_value = (PUBLIC, 443)
    client = PluginHttpClient(
        ["api.example.org"], transport=transport, resolver=lambda _: addresses()
    )
    body = b"ok" if status.startswith(b"200") else b""
    start = b"HTTP/1.1 " + status + b"\r\n" + field + b"\r\n"
    clean = io.BytesIO(start + b"\r\n" + (body if method == "GET" else b""))
    connection.recv_into.side_effect = clean.readinto
    url = "https://api.example.org/index"
    if status.startswith(b"304"):
        with pytest.raises(PluginHttpError, match="redirect_or_not_modified_refused"):
            client.perform(method, url, {}, None)
    else:
        response = client.perform(method, url, {}, None)
        assert response.status_code == 200
        assert response.body == (body if method == "GET" else b"")

    connection.reset_mock()
    bad_headers = (
        start,
        start + b"\r",
        start + b"\n" + body,
        start + b"X-Custom: value\rX-Other: value\r\n\r\n" + body,
        start + b"Malformed header\r\n" + field + b"\r\n\r\n" + body,
    )
    for malformed in bad_headers:
        connection.recv_into.side_effect = io.BytesIO(malformed).readinto
        with pytest.raises(PluginHttpError, match="^invalid_response_headers$"):
            client.perform(method, url, {}, None)
    assert connection.close.call_count == len(bad_headers)


@pytest.mark.parametrize(
    "head, error",
    [
        (b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\n", None),
        (b"HTTP/1.1 200 \r\nX-Token_1: \tcaf\xe9\r\n\r\n", None),
        (b"HTTP/1.1 100 Continue\r\nX-Interim: ok\r\n\r\n", None),
        (
            b"HTTP/1.1 100 Continue\r\nContent-Length: 0\r\nTransfer-Encoding: chunked\r\n",
            "forbidden_response_framing",
        ),
        (b"HTTP/1.1 +200 OK\r\n", "invalid_response_status"),
        (b"HTTP/1.1 0200 OK\r\n", "invalid_response_status"),
        (b"HTTP/1.1 2_00 OK\r\n", "invalid_response_status"),
        (b"HTTP/1.1 200\r\n", "invalid_response_status"),
        (b"HTTP/1.1\t200 OK\r\n", "invalid_response_status"),
        (b"HTTP/1.10 200 OK\r\n", "invalid_response_status"),
        (b"HTTP/1.1 200 OK\x00\r\n", "invalid_response_status"),
        (b"HTTP/1.1 200 OK\r\nX-Name : ok\r\n", "invalid_response_headers"),
        (b"HTTP/1.1 200 OK\r\nX-Name: a\x7fb\r\n", "invalid_response_headers"),
        (
            b"HTTP/1.1 100 Continue\r\nX-Name : ok\r\n",
            "invalid_response_headers",
        ),
        (
            b"HTTP/1.1 100 Continue\r\nX-Name: a\x01b\r\n",
            "invalid_response_headers",
        ),
        (
            b"HTTP/1.1 100 Continue\r\nX-Name: ok\r\n\tfolded\r\n",
            "invalid_response_headers",
        ),
        (
            b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 +200 OK\r\n",
            "invalid_response_status",
        ),
        (
            b"HTTP/1.1 200 OK\r\nLocation: /first\r\nlOcAtIoN: /second\r\n",
            "ambiguous_response_headers",
        ),
        (
            b"HTTP/1.1 100 Continue\r\nLocation: /first\r\nlOcAtIoN: /second\r\n",
            "ambiguous_response_headers",
        ),
    ],
)
def test_wire_validates_status_and_fields_before_the_standard_parser(monkeypatch, head, error):
    if error:
        payload = head + b"\r\nHTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    elif head.startswith(b"HTTP/1.1 100"):
        payload = head + b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    else:
        payload = head + b"ok"
    connection = Mock(recv_into=Mock(side_effect=io.BytesIO(payload).readinto))
    connection.getpeername.return_value = (PUBLIC, 443)
    transport = PinnedTlsTransport()
    transport.context = Mock(wrap_socket=Mock(return_value=connection))
    monkeypatch.setattr(socket, "socket", Mock(return_value=Mock()))
    client = PluginHttpClient(
        ["api.example.org"], transport=transport, resolver=lambda _: addresses()
    )
    url = "https://api.example.org/index"
    if error:
        with pytest.raises(PluginHttpError, match=f"^{error}$"):
            client.perform("GET", url, {}, None)
    else:
        assert client.perform("GET", url, {}, None).body == b"ok"
    connection.close.assert_called_once()


@pytest.mark.parametrize("status", [100, 101, 103, 199, 204])
@pytest.mark.parametrize("field", [b"cOntent-Length: 0", b"Transfer-Encoding: chunked"])
def test_wire_rejects_framing_fields_on_responses_that_cannot_have_a_body(
    monkeypatch, status, field
):
    head = f"HTTP/1.1 {status} Status\r\n".encode() + field + b"\r\n\r\n"
    body = (
        b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
        if status < 200
        else b"2\r\nok\r\n0\r\n\r\n"
    )
    client, connection = wire_client(monkeypatch, head + body)
    with pytest.raises(PluginHttpError, match="^forbidden_response_framing$"):
        client.perform("GET", "https://api.example.org/index", {}, None)
    connection.close.assert_called_once()


@pytest.mark.parametrize("length", [b"", b"Content-Length: 2\r\n"])
def test_wire_rejects_http_1_0_transfer_encoding_before_delivering_bytes(monkeypatch, length):
    head = b"HTTP/1.0 200 OK\r\ntRaNsFeR-eNcOdInG: chunked\r\n" + length + b"\r\n"
    client, connection = wire_client(monkeypatch, head + b"2\r\nok\r\n0\r\n\r\n")
    destination = io.BytesIO()
    with pytest.raises(PluginHttpError, match="^forbidden_response_framing$"):
        client.perform("GET", "https://api.example.org/index", {}, None, destination)
    assert destination.getvalue() == b""
    connection.close.assert_called_once()


def test_wire_accepts_a_204_without_framing(monkeypatch):
    client, connection = wire_client(monkeypatch, b"HTTP/1.1 204 No Content\r\n\r\n")
    response = client.perform("GET", "https://api.example.org/index", {}, None)
    assert (response.status_code, response.body) == (204, b"")
    connection.close.assert_called_once()


def wire_client(monkeypatch, payload, *, limit=16):
    connection = Mock(recv_into=Mock(side_effect=io.BytesIO(payload).readinto))
    connection.getpeername.return_value = (PUBLIC, 443)
    transport = PinnedTlsTransport()
    transport.context = Mock(wrap_socket=Mock(return_value=connection))
    monkeypatch.setattr(socket, "socket", Mock(return_value=Mock()))
    return (
        PluginHttpClient(
            ["api.example.org"],
            transport=transport,
            resolver=lambda _: addresses(),
            response_limit=limit,
        ),
        connection,
    )


def test_wire_exposes_only_final_response_after_early_hints(monkeypatch):
    hints = b"HTTP/1.1 103 Early Hints\r\nLink: </style.css>; rel=preload\r\n\r\n"
    interim = hints + b"HTTP/1.1 100 Continue\r\n\r\n" + hints
    final = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok"
    client, connection = wire_client(monkeypatch, interim + final)
    response = client.perform("GET", "https://api.example.org/index", {}, None)
    assert (response.status_code, response.headers, response.body) == (
        200,
        {"content-length": "2"},
        b"ok",
    )
    connection.sendall.assert_called_once()
    connection.close.assert_called_once()


@pytest.mark.parametrize("extra", [0, 1])
@pytest.mark.parametrize("placement", ["extension", "trailer"])
def test_wire_enforces_one_chunk_framing_budget(monkeypatch, extra, placement):
    limit = 16
    head = b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 100 Continue\r\n\r\n"
    head += b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    first = b"1;note=" + b"a" * 33000 + b"\r\no\r\n"
    second = {
        "trailer": b"1\r\nk\r\n0\r\nX-Note: %s\r\n\r\n",
        "extension": b"1;note=%s\r\nk\r\n0\r\n\r\n",
    }[placement]
    overhead = len(head + first + second % b"") - len(b"ok")
    value = b"a" * (limit + 64 * 1024 - overhead + extra)
    client, connection = wire_client(monkeypatch, head + first + second % value, limit=limit)
    if extra:
        with pytest.raises(PluginHttpError, match="^response_framing_limit$"):
            client.perform("GET", "https://api.example.org/index", {}, None)
    else:
        assert client.perform("GET", "https://api.example.org/index", {}, None).body == b"ok"
    connection.close.assert_called_once()


@pytest.mark.parametrize(
    "body, expected",
    [
        (b"1\r\no\r\n1;ext=value\r\nk\r\n0\r\n\r\n", b"ok"),
        (b'2 \t; flag; note = "one; \\"two\\""\r\nok\r\n0;done\r\n\r\n', b"ok"),
        (b"2\r\nok\r\n0\r\nServer-Timing: app\r\n\r\n", b"ok"),
        (b"2\r\nok!!0\r\n\r\n", None),
        (b"2\r\nok\n\n0\r\n\r\n", None),
        (b"2\r\nok\r", None),
        (b"2\nok\r\n0\r\n\r\n", None),
        (b"2;=value\r\nok\r\n0\r\n\r\n", None),
        (b"2;ext=\r\nok\r\n0\r\n\r\n", None),
        (b'2;ext="unterminated\r\nok\r\n0\r\n\r\n', None),
        (b'2;ext="value"garbage\r\nok\r\n0\r\n\r\n', None),
        (b"2\r\nok\r\n0;;\r\n\r\n", None),
        (b"2\r\nok\r\n0\r\n", None),
        (b"2\r\nok\r\n0\r\nServer-Timing: app\r\n", None),
        (b"2\r\nok\r\n0\r\nServer-Timing: app\r\n\n", None),
        (b"2\r\nok\r\n0\r\nMalformed trailer\r\n\r\n", None),
    ],
)
def test_real_wire_requires_complete_chunk_framing(monkeypatch, body, expected):
    message = io.BytesIO(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n" + body)
    connection = Mock(recv_into=Mock(side_effect=message.readinto))
    connection.getpeername.return_value = (PUBLIC, 443)
    transport = PinnedTlsTransport()
    transport.context = Mock(wrap_socket=Mock(return_value=connection))
    monkeypatch.setattr(socket, "socket", Mock(return_value=Mock()))
    client = PluginHttpClient(
        ["api.example.org"], transport=transport, resolver=lambda _: addresses()
    )
    url = "https://api.example.org/index"
    if expected is None:
        with pytest.raises(PluginHttpError, match="^invalid_chunk_framing$"):
            client.perform("GET", url, {}, None)
    else:
        assert client.perform("GET", url, {}, None).body == expected
    connection.close.assert_called()


@pytest.mark.parametrize("clean_close", [True, False])
def test_close_delimited_body_requires_clean_tls_termination(monkeypatch, clean_close):
    raw, connection, context = Mock(), Mock(), Mock()
    context.wrap_socket.return_value = connection
    connection.getpeername.return_value = (PUBLIC, 443)
    message = io.BytesIO(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\nok")

    def read_tls(buffer):
        size = message.readinto(buffer)
        if not size and not clean_close:
            raise ssl.SSLEOFError("unexpected EOF")
        return size

    connection.recv_into.side_effect = read_tls
    transport = PinnedTlsTransport()
    transport.context = context
    monkeypatch.setattr(socket, "socket", Mock(return_value=raw))
    client = PluginHttpClient(
        ["api.example.org"], transport=transport, resolver=lambda _: addresses()
    )
    url = "https://api.example.org/index"
    if clean_close:
        assert client.perform("GET", url, {}, None).body == b"ok"
    else:
        with pytest.raises(PluginHttpError, match="^transport_failed$"):
            client.perform("GET", url, {}, None)
    context.wrap_socket.assert_called_once_with(
        raw, server_hostname="api.example.org", suppress_ragged_eofs=False
    )
    connection.close.assert_called_once()


async def test_head_does_not_expect_response_body():
    client = PluginHttpClient(
        ["api.example.org"],
        transport=Transport(Wire(headers={"content-length": "100"}, body=b"")),
        resolver=lambda _: addresses(),
    )
    assert (await client.request("HEAD", "https://api.example.org/")).body == b""


def test_tls_ignores_inherited_key_logging_and_preserves_verification(monkeypatch, tmp_path):
    monkeypatch.delenv("SSLKEYLOGFILE", raising=False)
    expected_flags = ssl.create_default_context().verify_flags
    log = tmp_path / "tls-keys.log"
    monkeypatch.setenv("SSLKEYLOGFILE", str(log))
    context = PinnedTlsTransport().context
    assert context.keylog_filename is None
    assert not log.exists()
    assert context.check_hostname
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.verify_flags == expected_flags
    assert context.minimum_version == ssl.TLSVersion.TLSv1_2


@pytest.mark.parametrize(
    "name,trusted,accepted",
    [
        ("api.example.org", True, True),
        ("other.example.org", True, False),
        ("api.example.org", False, False),
    ],
)
def test_actual_tls_handshake_validates_certificate_chain_and_name(
    tmp_path, name, trusted, accepted
):
    """Real OpenSSL handshakes over memory BIOs; no listening port or network."""
    from datetime import timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic fixture")])
    now = host_now()
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("api.example.org")]), critical=False
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = certificate.public_bytes(serialization.Encoding.PEM)
    cert_file, key_file = tmp_path / "synthetic-cert.pem", tmp_path / "synthetic-key.pem"
    cert_file.write_bytes(pem)
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_file, key_file)
    transport = PinnedTlsTransport()
    if trusted:
        transport.context.load_verify_locations(cadata=pem.decode())
    incoming, outgoing, server_in, server_out = (ssl.MemoryBIO() for _ in range(4))
    client = transport.context.wrap_bio(incoming, outgoing, server_hostname=name)
    server = server_context.wrap_bio(server_in, server_out, server_side=True)
    finished = set()
    try:
        for _ in range(20):
            for peer in (client, server):
                try:
                    peer.do_handshake()
                    finished.add(peer)
                except ssl.SSLWantReadError:
                    pass
            server_in.write(outgoing.read())
            incoming.write(server_out.read())
            if len(finished) == 2:
                break
    except ssl.SSLCertVerificationError:
        assert not accepted
        return
    assert accepted and len(finished) == 2


@pytest.mark.parametrize("phase", ["headers", "early-hints", "chunk-size", "trailers"])
def test_real_transport_deadline_covers_dripping_headers_and_chunk_framing(monkeypatch, phase):
    from app.core import plugin_http

    now = [0.0]
    headers = b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
    if phase == "headers":
        blocks = [b"HTTP/1.1 200 OK\r\nX-Slow: ", *[b"a"] * 100]
    elif phase == "early-hints":
        blocks = [b"HTTP/1.1 103 Early Hints\r\n\r\n"] * 40
        blocks += [b"HTTP/1.1 200 OK\r\nX-Slow: ", *[b"a"] * 40]
    elif phase == "chunk-size":
        blocks = [headers, *[b"0"] * 100]
    else:
        blocks = [headers + b"0\r\nX-Slow: ", *[b"a"] * 100]

    class DripConnection:
        def __init__(self):
            self.timeouts = []
            self.closed = False

        def getpeername(self):
            return PUBLIC, 443

        def settimeout(self, seconds):
            self.timeouts.append(seconds)

        def sendall(self, data):
            pass

        def recv_into(self, buffer):
            now[0] += 1
            block = blocks.pop(0) if blocks else b""
            buffer[: len(block)] = block
            return len(block)

        def close(self):
            self.closed = True

    connection = DripConnection()
    transport = PinnedTlsTransport()
    transport.context = Mock(wrap_socket=Mock(return_value=connection))
    monkeypatch.setattr(socket, "socket", Mock(return_value=Mock()))
    monkeypatch.setattr(plugin_http.time, "monotonic", lambda: now[0])
    client = PluginHttpClient(
        ["api.example.org"], transport=transport, resolver=lambda _: addresses()
    )
    with pytest.raises(PluginHttpError, match="response_deadline"):
        client.perform("GET", "https://api.example.org/", {}, None)
    assert now[0] == 60
    assert min(connection.timeouts) <= 1
    assert connection.closed


@pytest.mark.parametrize(
    "headers,error",
    [
        (
            [("Transfer-Encoding", "chunked"), ("transfer-encoding", "chunked")],
            "ambiguous_response_headers",
        ),
        ([("Transfer-Encoding", "chunked"), ("Content-Length", "2")], "ambiguous_response_framing"),
        ([("Transfer-Encoding", "gzip, chunked")], "ambiguous_response_framing"),
        ([("Transfer-Encoding", "chunked, chunked")], "ambiguous_response_framing"),
        ([("Transfer-Encoding", "identity")], "ambiguous_response_framing"),
        ([("Content-Length", "2, 2")], "response_limit"),
        ([("Content-Length", "9" * 5000)], "response_limit"),
    ],
)
@pytest.mark.parametrize("status", [200, 304])
def test_real_wire_rejects_ambiguous_or_unsupported_framing(headers, error, status):
    raw, connection = Mock(status=status), Mock()
    raw.getheaders.return_value = headers
    with pytest.raises(PluginHttpError, match=error):
        TlsResponse(raw, connection)
    raw.close.assert_called_once()
    connection.close.assert_called_once()


def test_tiny_response_chunks_have_bounded_buffering_overhead():
    import time
    import tracemalloc

    class TinyWire(Wire):
        def read(self, size):
            return super().read(min(1, size))

    limit = 128 * 1024
    wire = TinyWire(body=b"x" * limit)
    client = PluginHttpClient(
        ["api.example.org"], transport=OfflineTransport(), response_limit=limit
    )
    tracemalloc.start()
    try:
        result = client.consume(wire, {}, deadline=time.monotonic() + 10)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert result.body == b"x" * limit
    assert peak < limit * 4 + 64 * 1024


def test_stalled_dns_worker_is_killed_and_reaped_within_the_shared_deadline(monkeypatch):
    import subprocess
    import sys
    import time

    from app.core import plugin_http

    original = subprocess.Popen
    workers = []

    def stalled_resolver(*args, **kwargs):
        process = original([sys.executable, "-I", "-c", "import time; time.sleep(30)"], **kwargs)
        workers.append(process)
        return process

    monkeypatch.setattr(plugin_http.subprocess, "Popen", stalled_resolver)
    start = time.monotonic()
    with pytest.raises(PluginHttpError, match="response_deadline"):
        plugin_http.resolve_addresses("api.example.org", deadline=start + 0.15)
    assert time.monotonic() - start < 2
    assert len(workers) == 1 and workers[0].poll() is not None


def test_default_dns_resolution_receives_the_request_deadline(monkeypatch):
    from app.core import plugin_http

    observed = []

    def resolver(host, *, deadline=None):
        observed.append((host, deadline))
        return addresses()

    monkeypatch.setattr(plugin_http, "resolve_addresses", resolver)
    client = PluginHttpClient(["api.example.org"], transport=Transport(), resolver=resolver)
    start = plugin_http.time.monotonic()
    assert client.perform("GET", "https://api.example.org/index", {}, None).status_code == 200
    assert start < observed[0][1] <= plugin_http.time.monotonic() + 60
    assert len(observed) == 1 and observed[0][1] is not None


def test_resolver_worker_failure_is_redacted_and_reaped(monkeypatch):
    import subprocess
    import sys

    from app.core import plugin_http

    original = subprocess.Popen
    workers = []

    def failed_resolver(*args, **kwargs):
        process = original(
            [sys.executable, "-I", "-c", "raise RuntimeError('private diagnostic')"], **kwargs
        )
        workers.append(process)
        return process

    monkeypatch.setattr(plugin_http.subprocess, "Popen", failed_resolver)
    with pytest.raises(PluginHttpError, match="^dns_resolution_failed$"):
        plugin_http.resolve_addresses("api.example.org")
    assert len(workers) == 1 and workers[0].poll() is not None


def test_dns_worker_deduplicates_before_limiting_addresses(monkeypatch, capsys):
    import json
    import sys

    from app.core import plugin_http

    def answer(address):
        return (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))

    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *args, **kwargs: [answer(PUBLIC)] * 65 + [answer(PRIVATE)]
    )
    monkeypatch.setattr(sys, "argv", ["-c", "trusted-code", "api.example.org"])
    plugin_http.resolver_worker()
    resolved = [Address(*entry) for entry in json.loads(capsys.readouterr().out)]
    assert len(resolved) == 2
    with pytest.raises(PluginHttpError, match="forbidden_address"):
        validate_addresses(resolved)


@pytest.mark.parametrize("status", [301, 302, 303, 304, 307, 308])
@pytest.mark.parametrize("method", ["GET", "HEAD", "POST"])
async def test_redirect_or_conditional_response_never_causes_another_request(status, method):
    wire = Wire(status, {"location": "https://cdn.example.org/next"})
    transport, resolver = Transport(wire), Mock(return_value=addresses())
    client = PluginHttpClient(
        ["api.example.org", "cdn.example.org"], transport=transport, resolver=resolver
    )
    with pytest.raises(PluginHttpError, match="redirect_or_not_modified_refused"):
        await client.request(method, "https://api.example.org/", idempotency_key="synthetic")
    assert wire.closed and len(transport.requests) == 1
    resolver.assert_called_once_with("api.example.org")


@pytest.mark.parametrize("method,key", [("GET", None), ("POST", None), ("POST", "reviewed-key")])
async def test_transport_failure_is_redacted_without_retry(method, key):
    resolver = Mock(return_value=addresses())
    transport = Transport(OSError("private path, header or health value"), Wire())
    client = PluginHttpClient(["api.example.org"], transport=transport, resolver=resolver)
    with pytest.raises(PluginHttpError, match="^transport_failed$"):
        await client.request(method, "https://api.example.org/", idempotency_key=key)
    assert len(transport.requests) == 1
    resolver.assert_called_once_with("api.example.org")


@pytest.mark.parametrize(
    "header", ["If-None-Match", "If-Modified-Since", "If-Match", "If-Range", "If-Unmodified-Since"]
)
async def test_conditional_headers_are_refused_before_dns(header):
    resolver = Mock()
    client = PluginHttpClient(["api.example.org"], transport=Transport(), resolver=resolver)
    with pytest.raises(PluginHttpError, match="invalid_request_headers"):
        await client.request("GET", "https://api.example.org/", headers={header: "synthetic"})
    resolver.assert_not_called()


@pytest.mark.parametrize(
    "status, headers, output, error",
    [
        (200, {}, b"ok", None),
        (200, {"content-length": "9"}, b"", "response_limit"),
        (
            200,
            {"transfer-encoding": "chunked", "content-length": "2"},
            b"",
            "ambiguous_response_framing",
        ),
        (404, {}, b"", None),
    ],
)
async def test_streaming_uses_bounds_and_only_writes_success(status, headers, output, error):
    sink, wire = io.BytesIO(), Wire(status, headers)
    client = PluginHttpClient(
        ["api.example.org"],
        transport=Transport(wire),
        resolver=lambda _: addresses(),
        response_limit=2,
    )
    if error:
        with pytest.raises(PluginHttpError, match=error):
            await client.request("GET", "https://api.example.org/", response_sink=sink)
    else:
        response = await client.request("GET", "https://api.example.org/", response_sink=sink)
        assert response.status_code == status and response.body == b""
    assert sink.getvalue() == output and wire.closed
