"""Exact-host HTTPS with validated DNS addresses pinned through TLS connection.

The transport is injected, including an explicit network-refusing offline transport.
No httpx proxy/environment/redirect defaults can weaken address or hostname checks.
"""

import asyncio
import http.client
import io
import ipaddress
import json as json_module
import re
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Buffer, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol, cast
from urllib.parse import urlsplit

from app.core.plugin_http_types import PluginHttpError, Response
from app.core.plugin_paths import validate_hostname
from app.core.plugin_types import DEFAULT_BUDGETS, JsonValue
from app.core.plugin_validation import PluginValidationError

FORBIDDEN_HEADERS = frozenset(
    {
        "host",
        "accept-encoding",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "proxy-authorization",
        "proxy-connection",
        "trailer",
        "te",
        "if-match",
        "if-unmodified-since",
        "if-none-match",
        "if-modified-since",
        "if-range",
    }
)
MAX_ARCHIVE_BYTES = DEFAULT_BUDGETS.code_compressed_bytes
EXCHANGE_TIMEOUT_SECONDS = 60
RESPONSE_FRAMING_ALLOWANCE = 64 * 1024
HTTP_TOKEN = rb"[!#$%&'*+.^_`|~0-9a-zA-Z-]+"
FIELD_VALUE = rb"[\t\x20-\x7e\x80-\xff]*"
STATUS_LINE = re.compile(rb"(HTTP/1\.[0-9]) ([1-5][0-9]{2}) " + FIELD_VALUE)
FIELD_LINE = re.compile(rb"(" + HTTP_TOKEN + rb"):" + FIELD_VALUE)
FRAMING_HEADERS = frozenset({"content-length", "transfer-encoding"})
SINGLETON_RESPONSE_HEADERS = FRAMING_HEADERS | {"content-encoding", "location"}
QUOTED_CHUNK_VALUE = rb'"(?:[\t\x20-\x21\x23-\x5b\x5d-\x7e\x80-\xff]|\\[\t\x20-\x7e\x80-\xff])*"'
CHUNK_SIZE_LINE = re.compile(
    rb"([0-9a-fA-F]+)(?:[ \t]*;[ \t]*"
    + HTTP_TOKEN
    + rb"(?:[ \t]*=[ \t]*(?:"
    + HTTP_TOKEN
    + rb"|"
    + QUOTED_CHUNK_VALUE
    + rb"))?)*"
)


@dataclass(frozen=True)
class Address:
    family: int
    value: str


@dataclass(frozen=True)
class PinnedRequest:
    method: str
    host: str
    target: str
    address: Address
    headers: Mapping[str, str]
    body: bytes | None
    connect_timeout: float = 5
    read_timeout: float = 30
    deadline: float | None = None
    response_limit: int = DEFAULT_BUDGETS.http_response_bytes
    guard: Callable[[], None] | None = None


class WireResponse(Protocol):
    @property
    def status_code(self) -> int: ...
    @property
    def headers(self) -> Mapping[str, str]: ...
    def read(self, size: int) -> bytes: ...
    def close(self) -> None: ...


class HttpTransport(Protocol):
    def open(self, request: PinnedRequest) -> WireResponse: ...


class OfflineTransport:
    def open(self, request: PinnedRequest) -> WireResponse:
        raise PluginHttpError("network_disabled")


def resolver_worker() -> None:
    """Resolve only in a killable helper; never leave an orphan DNS thread."""
    results = socket.getaddrinfo(
        sys.argv[2], 443, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
    )
    addresses = dict.fromkeys((family, str(address[0])) for family, _, _, _, address in results)
    # A 65th distinct address guarantees rejection; never truncate before deduplication.
    print(json_module.dumps(list(addresses)[:65]))


def resolve_addresses(host: str, *, deadline: float | None = None) -> Sequence[Address]:
    deadline = time.monotonic() + EXCHANGE_TIMEOUT_SECONDS if deadline is None else deadline
    remaining_time(deadline)
    bootstrap = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from app.core.plugin_http import resolver_worker; resolver_worker()"
    )
    with subprocess.Popen(
        [sys.executable, "-I", "-c", bootstrap, str(Path(__file__).parents[2]), host],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    ) as worker:
        try:
            output, _ = worker.communicate(timeout=remaining_time(deadline, 60))
            remaining_time(deadline)
            if worker.returncode:
                raise PluginHttpError("dns_resolution_failed")
            return tuple(dict.fromkeys(Address(*entry) for entry in json_module.loads(output)))
        except subprocess.TimeoutExpired:
            raise PluginHttpError("response_deadline") from None
        finally:
            if worker.poll() is None:
                worker.kill()
            worker.communicate()


def validate_addresses(addresses: Sequence[Address], *, local_approved: bool = False) -> None:
    if not addresses or len(addresses) > 64:
        raise PluginHttpError("dns_address_limit")
    for address in addresses:
        try:
            parsed = ipaddress.ip_address(address.value)
        except ValueError:
            raise PluginHttpError("invalid_dns_address") from None
        if address.family != (socket.AF_INET if parsed.version == 4 else socket.AF_INET6):
            raise PluginHttpError("dns_family_mismatch")
        if parsed.is_multicast or parsed.is_unspecified or parsed.is_reserved:
            raise PluginHttpError("forbidden_address")
        if not local_approved and not parsed.is_global:
            raise PluginHttpError("forbidden_address")
        if isinstance(parsed, ipaddress.IPv6Address) and (
            (parsed.is_site_local and not local_approved)
            or parsed.ipv4_mapped is not None
            or parsed.sixtofour is not None
            or parsed.teredo is not None
        ):
            raise PluginHttpError("forbidden_address")


class TlsResponse:
    def __init__(self, response: http.client.HTTPResponse, connection: ssl.SSLSocket):
        self.response = response
        self.connection = connection
        self.status_code = response.status
        try:
            self.headers = response_headers(response.getheaders(), self.status_code)
        except PluginHttpError:
            self.close()
            raise

    def read(self, size: int) -> bytes:
        return self.response.read1(size)

    def close(self) -> None:
        self.response.close()
        self.connection.close()


def validate_framing_field(status: int, name: str, *, version: bytes | None = None) -> None:
    if name in FRAMING_HEADERS and (
        100 <= status < 200
        or status == 204
        or (version == b"HTTP/1.0" and name == "transfer-encoding")
    ):
        raise PluginHttpError("forbidden_response_framing")


def response_headers(items: Sequence[tuple[str, str]], status: int) -> dict[str, str]:
    fields: dict[str, str] = {}
    for key, value in items:
        key = key.lower()
        validate_framing_field(status, key)
        if key in SINGLETON_RESPONSE_HEADERS and key in fields:
            raise PluginHttpError("ambiguous_response_headers")
        if "\r" in value or "\n" in value or "\x00" in value:
            raise PluginHttpError("invalid_response_headers")
        fields[key] = value
    if "transfer-encoding" in fields and (
        "content-length" in fields or fields["transfer-encoding"].lower() != "chunked"
    ):
        raise PluginHttpError("ambiguous_response_framing")
    if "content-length" in fields:
        length = fields["content-length"]
        if not length.isascii() or not length.isdigit() or len(length) > 20:
            raise PluginHttpError("response_limit")
    return fields


def remaining_time(deadline: float, idle_timeout: float = 30) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise PluginHttpError("response_deadline")
    return min(remaining, idle_timeout)


class DeadlineReader(io.RawIOBase):
    """HTTPResponse's header/chunk loops must share the total wire deadline."""

    def __init__(self, connection: ssl.SSLSocket, deadline: float, idle_timeout: float):
        self.connection = connection
        self.deadline = deadline
        self.idle_timeout = idle_timeout

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Buffer, /) -> int:
        self.connection.settimeout(remaining_time(self.deadline, self.idle_timeout))
        size = self.connection.recv_into(buffer)
        remaining_time(self.deadline, self.idle_timeout)
        return size


@dataclass
class FramingBudget:
    remaining: int

    def spend(self, size: int) -> None:
        self.remaining -= size
        if self.remaining < 0:
            raise PluginHttpError("response_framing_limit")


class HttpHeadReader(io.BufferedReader):
    """Validate raw lines, including interim headers discarded by HTTPResponse."""

    reading_head = True
    expect_status = True
    status: int
    version: bytes
    seen: set[str]

    def __init__(self, raw: DeadlineReader, framing: FramingBudget):
        super().__init__(raw)
        self.framing = framing

    def readline(self, size: int | None = -1, /) -> bytes:
        size = -1 if size is None else size
        if not self.reading_head:
            return super().readline(size)
        remaining = self.framing.remaining + 1
        line = super().readline(remaining if size < 0 else min(size, remaining))
        self.framing.spend(len(line))
        if not line.endswith(b"\r\n") or b"\r" in line[:-2]:
            raise PluginHttpError("invalid_response_headers")
        if self.expect_status:
            match = STATUS_LINE.fullmatch(line[:-2])
            if match is None:
                raise PluginHttpError("invalid_response_status")
            self.version, self.status = match[1], int(match[2])
            self.expect_status = False
            self.seen = set()
            if self.version == b"HTTP/1.1" and self.status == 103:
                # HTTPResponse.begin skips 100 blocks and bounds their count. Use its
                # same loop for hints, retaining the wire status for field validation.
                return line.replace(b" 103 ", b" 100 ", 1)
        elif line == b"\r\n":
            self.expect_status = True
        else:
            self.validate_field(line[:-2])
        return line

    def validate_field(self, line: bytes) -> None:
        field = FIELD_LINE.fullmatch(line)
        if field is None:
            raise PluginHttpError("invalid_response_headers")
        name = field[1].decode("ascii").lower()
        validate_framing_field(self.status, name, version=self.version)
        if name in SINGLETON_RESPONSE_HEADERS:
            if name in self.seen:
                raise PluginHttpError("ambiguous_response_headers")
            self.seen.add(name)


class DeadlineSocket:
    def __init__(self, connection: ssl.SSLSocket, deadline: float, request: PinnedRequest):
        self.framing = FramingBudget(request.response_limit + RESPONSE_FRAMING_ALLOWANCE)
        self.reader = HttpHeadReader(
            DeadlineReader(connection, deadline, request.read_timeout), self.framing
        )

    def makefile(self, mode: str) -> io.BufferedReader:
        if mode != "rb":
            raise PluginHttpError("invalid_wire_mode")
        return self.reader


class StrictHttpResponse(http.client.HTTPResponse):
    def __init__(self, wire: DeadlineSocket, method: str):
        super().__init__(cast(socket.socket, wire), method=method)
        self.framing = wire.framing

    def chunk_line(self, stream: BinaryIO) -> bytes:
        line = stream.readline(min(65537, self.framing.remaining + 1))
        self.framing.spend(len(line))
        if (
            len(line) > 65536
            or not line.endswith(b"\r\n")
            or re.search(rb"[\x00-\x08\x0a-\x1f\x7f]", line[:-2])
        ):
            raise PluginHttpError("invalid_chunk_framing")
        return line[:-2]

    def _get_chunk_left(self) -> int | None:
        # Keep HTTPResponse's bounded streaming, but validate framing that it discards.
        if self.chunk_left:
            return self.chunk_left
        stream = self.fp
        if stream is None:
            return None
        if self.chunk_left == 0:
            separator = stream.read(2)
            self.framing.spend(len(separator))
            if separator != b"\r\n":
                raise PluginHttpError("invalid_chunk_framing")
        size_line = CHUNK_SIZE_LINE.fullmatch(self.chunk_line(stream))
        if size_line is None:
            raise PluginHttpError("invalid_chunk_framing")
        self.chunk_left = int(size_line[1], 16)
        if self.chunk_left == 0:
            self.discard_trailers(stream)
            self.close()
            self.chunk_left = None
        return self.chunk_left

    def discard_trailers(self, stream: BinaryIO) -> None:
        for _ in range(101):
            line = self.chunk_line(stream)
            if not line:
                return
            if FIELD_LINE.fullmatch(line) is None:
                break
        raise PluginHttpError("invalid_chunk_framing")


class PinnedTlsTransport:
    def __init__(
        self, *, system_trust_only: bool = False, additional_cadata: str | None = None
    ) -> None:
        # System trust only means the compiled-in store: SSL_CERT_FILE and SSL_CERT_DIR are not
        # read, so the process environment cannot change whom this transport trusts. The only
        # addition is explicit, already validated CA data, and only on top of that store.
        if additional_cadata is not None and not system_trust_only:
            raise ValueError("additional_cadata_requires_system_trust_only")
        # The default factory also opts in to key logging through SSLKEYLOGFILE.
        # Built in a local first: CodeQL follows minimum_version on a local, not on self.context.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        if sys.version_info >= (3, 13):
            context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN | ssl.VERIFY_X509_STRICT
        if system_trust_only:
            defaults = ssl.get_default_verify_paths()
            cafile = defaults.openssl_cafile if Path(defaults.openssl_cafile).is_file() else None
            capath = defaults.openssl_capath if Path(defaults.openssl_capath).is_dir() else None
            context.load_verify_locations(cafile=cafile, capath=capath)
            if additional_cadata is not None:
                context.load_verify_locations(cadata=additional_cadata)
        else:
            context.load_default_certs()
        self.context = context

    def open(self, request: PinnedRequest) -> WireResponse:
        if request.guard is not None:
            request.guard()
        raw = socket.socket(request.address.family, socket.SOCK_STREAM)
        connection = None
        deadline = (
            request.deadline
            if request.deadline is not None
            else time.monotonic() + EXCHANGE_TIMEOUT_SECONDS
        )
        try:
            raw.settimeout(remaining_time(deadline, request.connect_timeout))
            if request.guard is not None:
                request.guard()
            # Already numeric, with the selected address family: never a second DNS lookup.
            raw.connect((request.address.value, 443))
            raw.settimeout(remaining_time(deadline, request.connect_timeout))
            connection = self.context.wrap_socket(
                raw, server_hostname=request.host, suppress_ragged_eofs=False
            )
            if ipaddress.ip_address(connection.getpeername()[0]) != ipaddress.ip_address(
                request.address.value
            ):
                raise PluginHttpError("peer_address_mismatch")
            connection.settimeout(remaining_time(deadline, request.read_timeout))
            fields = {
                **request.headers,
                "Host": request.host,
                "Accept-Encoding": "identity",
                "Connection": "close",
                "Content-Length": str(len(request.body or b"")),
            }
            head = (
                f"{request.method} {request.target} HTTP/1.1\r\n"
                + "".join(f"{key}: {value}\r\n" for key, value in fields.items())
                + "\r\n"
            )
            if request.guard is not None:
                request.guard()
            connection.sendall(head.encode("ascii") + (request.body or b""))
            wire = DeadlineSocket(connection, deadline, request)
            response = StrictHttpResponse(wire, request.method)
            response.begin()
            wire.reader.reading_head = False
            if response.headers.defects:
                # The parser can omit every field after the malformed line.
                response.close()
                raise PluginHttpError("invalid_response_headers")
            return TlsResponse(response, connection)
        except BaseException:
            if connection is not None:
                connection.close()
            raw.close()
            raise


def validate_url(url: str, allowed_hosts: frozenset[str]) -> tuple[str, str]:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        validate_hostname(host)
        if (
            parsed.scheme != "https"
            or parsed.port not in {None, 443}
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or host not in allowed_hosts
            or parsed.netloc not in {host, host + ":443"}
            or any(ord(char) <= 32 or ord(char) >= 127 for char in url)
            or "\\" in url
        ):
            raise PluginHttpError("forbidden_url")
        return host, (parsed.path or "/") + ("?" + parsed.query if parsed.query else "")
    except (ValueError, PluginValidationError):
        raise PluginHttpError("forbidden_url") from None


def request_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    result = dict(headers or {})
    lowered = [key.lower() for key in result]
    if len(set(lowered)) != len(lowered) or len(result) > 100:
        raise PluginHttpError("invalid_request_headers")
    for key, value in result.items():
        if (
            key.lower() in FORBIDDEN_HEADERS
            or not key
            or not key.replace("-", "").isalnum()
            or not key.isascii()
            or not value.isascii()
            or any(ord(x) < 32 or ord(x) == 127 for x in value)
            or len(key) + len(value) > 8192
        ):
            raise PluginHttpError("invalid_request_headers")
    return result


class PluginHttpClient:
    def __init__(
        self,
        allowed_hosts: Sequence[str],
        *,
        transport: HttpTransport | None = None,
        resolver: Callable[[str], Sequence[Address]] = resolve_addresses,
        local_destinations: Sequence[str] = (),
        response_limit: int = DEFAULT_BUDGETS.http_response_bytes,
    ):
        self.allowed_hosts = frozenset(validate_hostname(host) for host in allowed_hosts)
        if not 0 < response_limit <= MAX_ARCHIVE_BYTES:
            raise PluginHttpError("invalid_http_budget")
        self.transport = transport if transport is not None else PinnedTlsTransport()
        self.resolver = resolver
        self.local_destinations = frozenset(local_destinations)
        self.response_limit = response_limit
        for destination in self.local_destinations:
            validate_url(destination, self.allowed_hosts)

    async def request(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        json: JsonValue = None,
        idempotency_key: str | None = None,
        response_sink: BinaryIO | None = None,
    ) -> Response:
        fields = request_headers(headers)
        if json is not None:
            if body is not None:
                raise PluginHttpError("ambiguous_request_body")
            try:
                body = json_module.dumps(json, allow_nan=False, separators=(",", ":")).encode()
            except (ValueError, TypeError):
                raise PluginHttpError("invalid_request_json") from None
            fields["Content-Type"] = "application/json"
        if idempotency_key is not None:
            fields["Idempotency-Key"] = idempotency_key
        fields = request_headers(fields)
        if method not in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}:
            raise PluginHttpError("invalid_http_method")
        return await asyncio.to_thread(self.perform, method, url, fields, body, response_sink)

    async def post(self, url: str, *, json: JsonValue) -> Response:
        return await self.request("POST", url, json=json)

    def perform(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        destination: BinaryIO | None = None,
    ) -> Response:
        try:
            deadline = time.monotonic() + EXCHANGE_TIMEOUT_SECONDS
            host, target = validate_url(url, self.allowed_hosts)
            if isinstance(self.transport, OfflineTransport):
                raise PluginHttpError("network_disabled")
            addresses = (
                resolve_addresses(host, deadline=deadline)
                if self.resolver is resolve_addresses
                else self.resolver(host)
            )
            validate_addresses(addresses, local_approved=url in self.local_destinations)
            remaining_time(deadline)
            request = PinnedRequest(
                method,
                host,
                target,
                addresses[0],
                headers,
                body,
                deadline=deadline,
                response_limit=self.response_limit,
            )
            response = self.transport.open(request)
            try:
                remaining_time(deadline)
                status = response.status_code
                fields = response_headers(list(response.headers.items()), status)
                if 300 <= status < 400:
                    raise PluginHttpError("redirect_or_not_modified_refused")
                if not 200 <= status < 600:
                    raise PluginHttpError("invalid_response_status")
                if fields.get("content-encoding", "identity").lower() != "identity":
                    raise PluginHttpError("unexpected_content_encoding")
                if method == "HEAD" or status == 204 or destination is not None and status != 200:
                    return Response(status, fields, b"")
                return self.consume(response, fields, deadline=deadline, destination=destination)
            finally:
                response.close()
        except PluginHttpError:
            raise
        except Exception:
            raise PluginHttpError("transport_failed") from None

    def consume(
        self,
        response: WireResponse,
        headers: dict[str, str],
        *,
        deadline: float,
        destination: BinaryIO | None = None,
    ) -> Response:
        return consume_response(
            response, headers, self.response_limit, lambda: remaining_time(deadline), destination
        )


def consume_response(
    response: WireResponse,
    headers: dict[str, str],
    limit: int,
    check: Callable[[], object],
    destination: BinaryIO | None = None,
) -> Response:
    length = int(headers["content-length"]) if "content-length" in headers else None
    if length is not None and length > limit:
        raise PluginHttpError("response_limit")
    buffer = io.BytesIO()
    sink = buffer if destination is None else destination
    size = 0
    while True:
        check()
        chunk = response.read(min(64 * 1024, limit + 1 - size))
        check()
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise PluginHttpError("response_limit")
        if sink.write(chunk) != len(chunk):
            raise PluginHttpError("incomplete_download_write")
    if length is not None and size != length:
        raise PluginHttpError("incomplete_response")
    return Response(response.status_code, headers, buffer.getvalue())
