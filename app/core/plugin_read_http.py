"""Network boundary for one operator-approved private HTTPS GET."""

import ipaddress
import json
import os
import re
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from app.core.plugin_http import (
    HTTP_TOKEN,
    Address,
    HttpTransport,
    PinnedRequest,
    consume_response,
    response_headers,
    validate_addresses,
)
from app.core.plugin_http_types import PluginHttpError, Response
from app.core.plugin_paths import validate_hostname

READ_SECONDS = 5
READ_BYTES = 1024 * 1024
_RFC1918 = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network((0xC0A80000, 16)),
)
_TAILNET = ipaddress.IPv4Network("100.64.0.0/10")
_ULA = ipaddress.IPv6Network("fc00::/7")
_LOCAL = (*_RFC1918, _TAILNET, _ULA)
_CONTROL_ADDRESSES = frozenset(
    ipaddress.ip_address(value)
    for value in (
        "100.100.100.100",
        "100.100.100.200",
        "169.254.169.254",
        "fd00:ec2::254",
        "fd20:ce::254",
    )
)
_CONTROL_HOSTS = frozenset(
    {
        "metadata.google.internal",
        "metadata",
        "localhost",
        "host.docker.internal",
        "gateway.docker.internal",
    }
)
_PATH_SEGMENT = re.compile(r"[A-Za-z0-9._~!$&'()*+,;=:@-]+")
_QUERY = re.compile(r"(?:[A-Za-z0-9._~!$&'()*+,;=:@/?-]|%[A-Fa-f0-9]{2})*")
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")
_MEDIA = frozenset({"application/json", "application/octet-stream", "text/csv", "text/plain"})
_CONTENT_TYPE_LIMIT = 4096
_TOKEN = HTTP_TOKEN.decode("ascii")
_PARAMETER = re.compile(
    rf';[ \t]*({_TOKEN})=({_TOKEN}|"(?:[\x20-\x21\x23-\x5b\x5d-\x7e\x80-\xff]|'
    r'\\[\x20-\x7e\x80-\xff])*")[ \t]*'
)

type IP = ipaddress.IPv4Address | ipaddress.IPv6Address
type Network = ipaddress.IPv4Network | ipaddress.IPv6Network


@dataclass(frozen=True)
class ReadSourceTarget:
    endpoint: str
    host: str
    path: str

    @classmethod
    def parse(cls, endpoint: str) -> "ReadSourceTarget":
        try:
            if (
                len(endpoint) > 2048
                or not endpoint.startswith("https://")
                or any(not 33 <= ord(char) <= 126 for char in endpoint)
                or any(char in endpoint for char in "\\?#%")
            ):
                raise ValueError
            url = urlsplit(endpoint)
            host = validate_hostname(url.hostname or "")
            if url.netloc not in {host, f"{host}:443"}:
                raise ValueError
            if url.path != "/" and (
                not url.path.startswith("/")
                or any(
                    part in {".", ".."} or not _PATH_SEGMENT.fullmatch(part)
                    for part in url.path[1:].split("/")
                )
            ):
                raise ValueError
            return cls(f"https://{host}{url.path}", host, url.path)
        except ValueError:
            raise PluginHttpError("forbidden_url") from None

    def request_target(self, url: str) -> str:
        base, separator, query = url.partition("?")
        # The syntax permits only ASCII, so character length equals encoded wire length.
        if base != self.endpoint or len(query) > 2048 or not _QUERY.fullmatch(query):
            raise PluginHttpError("forbidden_url")
        return self.path + separator + query


@dataclass(frozen=True)
class ReadSourceNetworkPolicy:
    """Protected destinations established by the host for the serving topology."""

    hosts: frozenset[str]
    addresses: frozenset[IP]
    networks: tuple[Network, ...]

    def permits_host(self, host: str) -> bool:
        return host not in self.hosts and host not in _CONTROL_HOSTS

    def select(self, host: str, answers: Sequence[Address]) -> tuple[Address, ...]:
        if not self.permits_host(host):
            raise PluginHttpError("forbidden_address")
        validate_addresses(answers, local_approved=True)
        selected = set()
        for answer in answers:
            address = ipaddress.ip_address(answer.value)
            if (
                "%" in answer.value
                or address in self.addresses
                or address in _CONTROL_ADDRESSES
                or any(address in network for network in self.networks)
                or not any(
                    address in network
                    and address != network.network_address
                    and (address.version != 4 or address != network.broadcast_address)
                    for network in _LOCAL
                )
            ):
                raise PluginHttpError("forbidden_address")
            selected.add(Address(answer.family, str(address)))
        return tuple(sorted(selected, key=lambda answer: answer.value))


def _route_gateways() -> set[IP]:
    v4 = [line.split() for line in Path("/proc/net/route").read_text().splitlines()[1:]]
    v6 = [line.split() for line in Path("/proc/net/ipv6_route").read_text().splitlines()]
    gateways: set[IP] = {
        ipaddress.IPv4Address(bytes.fromhex(fields[2])[::-1])
        for fields in v4
        if int(fields[3], 16) & 2
    }
    gateways.update(
        ipaddress.IPv6Address(bytes.fromhex(fields[4])) for fields in v6 if int(fields[8], 16) & 2
    )
    return gateways


def _system_addresses() -> set[IP]:
    routes = Path("/proc/net/fib_trie").read_text()
    addresses: set[IP] = {
        ipaddress.IPv4Address(match)
        for match in re.findall(r"\|-- (\S+)\n\s+/32 host LOCAL", routes)
    }
    addresses.update(
        ipaddress.IPv6Address(bytes.fromhex(line.split()[0]))
        for line in Path("/proc/net/if_inet6").read_text().splitlines()
    )
    if not any(not address.is_loopback and not address.is_link_local for address in addresses):
        raise ValueError
    addresses.update(_route_gateways())
    addresses.update(
        ipaddress.IPv4Address(match)
        for match in re.findall(r"\|-- (\S+)\n\s+/32 link BROADCAST", routes)
    )
    addresses.update(
        ipaddress.ip_address(match.partition("%")[0])
        for match in re.findall(r"(?m)^\s*nameserver\s+(\S+)", Path("/etc/resolv.conf").read_text())
    )
    return addresses


def deployment_inventory(path: Path, configured_hosts: frozenset[str]) -> ReadSourceNetworkPolicy:
    """Require a deployment-owned stack inventory as well as local kernel/resolver evidence."""
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid not in {0, os.geteuid()}
                or info.st_mode & 0o022
                or info.st_size > 32768
            ):
                raise ValueError
            payload = stream.read(32769)
        if len(payload) > 32768:
            raise ValueError
        raw = json.loads(payload)
        if type(raw) is not dict or set(raw) != {"services", "networks"}:
            raise ValueError
        services, networks = raw["services"], raw["networks"]
        if (
            type(services) is not dict
            or not services
            or not configured_hosts <= services.keys()
            or type(networks) is not list
            or not networks
        ):
            raise ValueError
        addresses = _system_addresses()
        for host, values in services.items():
            if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,252}", host) or not valid_inventory_values(
                values
            ):
                raise ValueError
            addresses.update(ipaddress.ip_address(value) for value in values)
        protected = tuple(ipaddress.ip_network(network) for network in networks)
        if any(
            not any(
                block.network_address in local and block.broadcast_address in local
                for local in (*_RFC1918, _ULA)
            )
            for block in protected
        ):
            raise ValueError
        return ReadSourceNetworkPolicy(frozenset(services), frozenset(addresses), protected)
    except (OSError, ValueError, TypeError, IndexError):
        raise PluginHttpError("network_disabled") from None


def valid_inventory_values(values: object) -> bool:
    return isinstance(values, list) and bool(values) and all(type(value) is str for value in values)


def valid_bearer(value: str) -> bool:
    return len(value) <= 4096 and _BEARER.fullmatch(value) is not None


def read_content_type(value: str) -> str:
    """Return the allowed media type and at most one validated charset token."""
    prefix = value.partition(";")[0]
    media = prefix.strip().lower()
    if media not in _MEDIA:
        return "application/octet-stream"
    if len(value) > _CONTENT_TYPE_LIMIT or prefix.strip(" \t").lower() != media:
        return media

    charset = None
    offset = len(prefix)
    while offset < len(value):
        parameter = _PARAMETER.match(value, offset)
        if parameter is None:
            return media
        name, raw = parameter.groups()
        if name.lower() == "charset":
            if charset is not None:
                return media
            charset = re.sub(r"\\(.)", r"\1", raw[1:-1]) if raw.startswith('"') else raw
            if re.fullmatch(_TOKEN, charset) is None:
                return media
        offset = parameter.end()
    return f"{media}; charset={charset.lower()}" if charset is not None else media


@dataclass(frozen=True)
class ReadExchange:
    target: ReadSourceTarget
    path: str
    address: Address
    token: str = field(repr=False)
    deadline: float
    active: Callable[[], bool]


def exchange(
    pending: ReadExchange, transport: HttpTransport, *, clock: Callable[[], float] = time.monotonic
) -> Response:
    def check() -> None:
        if clock() >= pending.deadline:
            raise PluginHttpError("response_deadline")
        if not pending.active():
            raise PluginHttpError("network_disabled")

    try:
        check()
        request = PinnedRequest(
            "GET",
            pending.target.host,
            pending.path,
            pending.address,
            {"Authorization": f"Bearer {pending.token}"},
            None,
            read_timeout=READ_SECONDS,
            deadline=pending.deadline,
            response_limit=READ_BYTES,
            guard=check,
        )
        response = transport.open(request)
        try:
            check()
            status = response.status_code
            if 300 <= status < 400:
                raise PluginHttpError("redirect_or_not_modified_refused")
            if status != 200:
                raise PluginHttpError("transport_failed")
            headers = response_headers(list(response.headers.items()), status)
            if headers.get("content-encoding", "identity").lower() != "identity":
                raise PluginHttpError("unexpected_content_encoding")
            body = consume_response(response, headers, READ_BYTES, check).body
            check()
            content_type = headers.get("content-type", "")
            safe = read_content_type(content_type)
            credential = pending.token.encode("ascii")
            # Normalization can reveal a credential hidden by case or quoting.
            if (
                credential in body
                or credential in content_type.encode("utf-8")
                or credential in safe.partition("; charset=")[2].encode("ascii")
            ):
                raise PluginHttpError("transport_failed")
            return Response(200, {"content-type": safe}, body)
        finally:
            response.close()
    except PluginHttpError:
        raise
    except Exception:
        raise PluginHttpError("transport_failed") from None
