"""One operator CA file for plugin read sources: accepted only there, never by environment.

Every certificate and authority here is generated in the test; no real host name is used.
"""

import hashlib
import logging
import os
import secrets
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from support.foreign_owner import owned_by_another_user

from app.core.config import Settings
from app.core.plugin_http import Address, PinnedTlsTransport
from app.core.plugin_http_types import PluginHttpError
from app.core.plugin_read_http import ReadExchange, ReadSourceTarget, exchange
from app.core.plugin_read_trust import (
    CA_CERTIFICATES,
    CA_FILE_BYTES,
    ReadSourceTrustError,
    read_source_trust,
)
from app.plugin_runtime import PluginHost
from app.services.operations.plugin_read_sources import (
    read_source_transport,
    system_trust_transport,
)
from tests.support.host_clock import both_clocks

ROOT = Path(__file__).resolve().parents[1]
SOURCE = "source.example"
BASE = f"https://{SOURCE}/intervals"
PEM = serialization.Encoding.PEM


def _name(label: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, label)])


@dataclass(frozen=True)
class Authority:
    key: ec.EllipticCurvePrivateKey
    certificate: x509.Certificate

    @property
    def pem(self) -> bytes:
        return self.certificate.public_bytes(PEM)


def authority(
    label: str = "Synthetic read-source CA",
    *,
    ca: bool = True,
    issuer: Authority | None = None,
    expired: bool = False,
) -> Authority:
    key = ec.generate_private_key(ec.SECP256R1())
    earlier, later = both_clocks()
    start, end = (
        (earlier - timedelta(days=10), earlier - timedelta(days=1))
        if expired
        else (earlier - timedelta(days=1), later + timedelta(days=30))
    )
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(label))
        .issuer_name(issuer.certificate.subject if issuer else _name(label))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=ca,
                crl_sign=ca,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
    )
    if issuer is not None:
        builder = builder.add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.key.public_key()),
            critical=False,
        )
    certificate = builder.sign(issuer.key if issuer else key, hashes.SHA256())
    return Authority(key, certificate)


def leaf(issuer: Authority, name: str = SOURCE, *, expired: bool = False) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    earlier, later = both_clocks()
    start, end = (
        (earlier - timedelta(days=10), earlier - timedelta(days=1))
        if expired
        else (earlier - timedelta(days=1), later + timedelta(days=10))
    )
    certificate = (
        x509.CertificateBuilder()
        .subject_name(_name(name))
        .issuer_name(issuer.certificate.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer.key.public_key()),
            critical=False,
        )
        .sign(issuer.key, hashes.SHA256())
    )
    private = key.private_bytes(
        PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    return certificate.public_bytes(PEM), private


def server_context(tmp_path: Path, chain: tuple[bytes, bytes]) -> ssl.SSLContext:
    folder = tmp_path / f"server-{secrets.token_hex(4)}"
    folder.mkdir()
    (folder / "chain.pem").write_bytes(chain[0])
    (folder / "server-key.pem").write_bytes(chain[1])
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(folder / "chain.pem", folder / "server-key.pem")
    return context


def ca_file(tmp_path: Path, payload: bytes, mode: int = 0o644) -> Path:
    path = tmp_path / f"ca-{secrets.token_hex(4)}.pem"
    path.write_bytes(payload)
    path.chmod(mode)
    return path


def handshake(client: ssl.SSLContext, server: ssl.SSLContext, name: str = SOURCE) -> bool:
    """A real OpenSSL handshake over memory BIOs: no socket, no network."""
    incoming, outgoing, server_in, server_out = (ssl.MemoryBIO() for _ in range(4))
    near = client.wrap_bio(incoming, outgoing, server_hostname=name)
    far = server.wrap_bio(server_in, server_out, server_side=True)
    finished: set[int] = set()
    try:
        for _ in range(20):
            for index, peer in enumerate((near, far)):
                try:
                    peer.do_handshake()
                    finished.add(index)
                except ssl.SSLWantReadError:
                    pass
            server_in.write(outgoing.read())
            incoming.write(server_out.read())
            if len(finished) == 2:
                return True
    except ssl.SSLError:
        return False
    return False


@pytest.fixture
def private_ca():
    return authority()


@pytest.fixture
def private_server(tmp_path, private_ca):
    return server_context(tmp_path, leaf(private_ca))


@pytest.fixture
def trusted_file(tmp_path, private_ca):
    return ca_file(tmp_path, private_ca.pem)


class TlsServer:
    """One loopback TLS listener answering each request with a fixed JSON body."""

    def __init__(self, context: ssl.SSLContext):
        self.context = context
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.listener.settimeout(0.2)
        self.port = self.listener.getsockname()[1]
        self.stop = threading.Event()
        self.attempts = self.served = 0
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                raw, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            self.attempts += 1
            raw.settimeout(10)
            try:
                with self.context.wrap_socket(raw, server_side=True) as connection:
                    request = b""
                    while b"\r\n\r\n" not in request:
                        block = connection.recv(4096)
                        if not block:
                            break
                        request += block
                    connection.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: 2\r\nConnection: close\r\n\r\n{}"
                    )
                    self.served += 1
            except (ssl.SSLError, OSError):
                raw.close()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=10)
        self.listener.close()


def read_through(transport, monkeypatch, port: int) -> bytes:
    original = socket.socket

    class Redirect(original):
        def connect(self, address):
            assert address == ("127.0.0.1", 443)
            super().connect(("127.0.0.1", port))

    with monkeypatch.context() as patch:
        patch.setattr("app.core.plugin_http.socket.socket", Redirect)
        pending = ReadExchange(
            ReadSourceTarget.parse(BASE),
            "/intervals",
            Address(socket.AF_INET, "127.0.0.1"),
            secrets.token_urlsafe(24),
            time.monotonic() + 30,
            lambda: True,
        )
        return exchange(pending, transport).body


def test_private_ca_source_is_read_only_with_the_setting(
    monkeypatch, tmp_path, private_server, trusted_file
):
    """The real read-source exchange: refused by default, by environment, accepted by setting."""
    with TlsServer(private_server) as server:
        with pytest.raises(PluginHttpError, match="^transport_failed$"):
            read_through(system_trust_transport(), monkeypatch, server.port)
        monkeypatch.setenv("SSL_CERT_FILE", str(trusted_file))
        monkeypatch.setenv("SSL_CERT_DIR", str(trusted_file.parent))
        with pytest.raises(PluginHttpError, match="^transport_failed$"):
            read_through(system_trust_transport(), monkeypatch, server.port)
        monkeypatch.delenv("SSL_CERT_FILE")
        monkeypatch.delenv("SSL_CERT_DIR")
        configured = read_source_transport(trusted_file)
        assert read_through(configured(), monkeypatch, server.port) == b"{}"
    # Both refusals reached the listener and failed in TLS, not before connecting.
    assert (server.attempts, server.served) == (3, 1)


def test_environment_cannot_add_read_source_trust(monkeypatch, private_server, trusted_file):
    monkeypatch.setenv("SSL_CERT_FILE", str(trusted_file))
    monkeypatch.setenv("SSL_CERT_DIR", str(trusted_file.parent))
    assert not handshake(PinnedTlsTransport(system_trust_only=True).context, private_server)
    # The same environment does widen a default context: the narrow transport is what differs.
    assert handshake(ssl.create_default_context(), private_server)


def test_no_other_transport_in_the_process_trusts_the_file(private_server, trusted_file):
    environment, paths = dict(os.environ), ssl.get_default_verify_paths()
    configured = read_source_transport(trusted_file)()
    assert handshake(configured.context, private_server)
    others = {
        "read source without the setting": PinnedTlsTransport(system_trust_only=True).context,
        "plugin egress, catalog and sender": PinnedTlsTransport().context,
        "provider and webhook clients (httpx)": httpx.create_ssl_context(),
        "standard library default": ssl.create_default_context(),
    }
    for label, context in others.items():
        assert not handshake(context, private_server), label
    # The configured transport is still accepted afterwards; nothing global was touched.
    assert handshake(configured.context, private_server)
    assert dict(os.environ) == environment
    assert ssl.get_default_verify_paths() == paths


def test_the_setting_keeps_name_validity_and_protocol_checks(tmp_path, private_ca, trusted_file):
    configured = read_source_transport(trusted_file)().context
    plain = PinnedTlsTransport(system_trust_only=True).context
    assert configured.check_hostname and configured.verify_mode == ssl.CERT_REQUIRED
    assert configured.verify_flags == plain.verify_flags
    assert configured.minimum_version == plain.minimum_version == ssl.TLSVersion.TLSv1_2
    assert configured.keylog_filename is None
    assert handshake(configured, server_context(tmp_path, leaf(private_ca)))
    assert not handshake(configured, server_context(tmp_path, leaf(private_ca, "other.example")))
    assert not handshake(configured, server_context(tmp_path, leaf(private_ca, expired=True)))
    assert not handshake(configured, server_context(tmp_path, leaf(authority("Unrelated CA"))))


def test_extra_ca_data_is_refused_without_system_trust_only(private_ca):
    with pytest.raises(ValueError, match="additional_cadata_requires_system_trust_only"):
        PinnedTlsTransport(additional_cadata=private_ca.pem.decode())


def test_a_short_chain_of_ca_certificates_is_accepted(tmp_path, private_ca):
    second = authority("Synthetic second CA")
    path = ca_file(tmp_path, private_ca.pem + b"\n" + second.pem.replace(b"\n", b"\r\n"))
    trust = read_source_trust(path)
    assert trust.certificates == 2
    assert handshake(trust.transport().context, server_context(tmp_path, leaf(second)))


def _payloads(private_ca: Authority) -> dict[str, bytes]:
    key = private_ca.key.private_bytes(
        PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    body = private_ca.pem.decode().splitlines()
    damaged = "\n".join([body[0], body[1], *body[3:]]).encode() + b"\n"
    return {
        "empty": b"",
        "blank": b" \n\t\n",
        "not_pem": b"not a certificate\n",
        "der": private_ca.certificate.public_bytes(serialization.Encoding.DER),
        "private_key": key,
        "certificate_and_key": private_ca.pem + key,
        "trailing_text": private_ca.pem + b"# trusted\n",
        "damaged": damaged,
        "not_ca": authority("Synthetic leaf", ca=False).pem,
        "too_many": private_ca.pem * (CA_CERTIFICATES + 1),
        "too_large": b"\n" * (CA_FILE_BYTES + 1),
    }


CONTENT_REFUSALS = {
    "empty": "read_source_ca_empty",
    "blank": "read_source_ca_empty",
    "not_pem": "read_source_ca_not_pem",
    "der": "read_source_ca_not_pem",
    "private_key": "read_source_ca_not_pem",
    "certificate_and_key": "read_source_ca_not_pem",
    "trailing_text": "read_source_ca_not_pem",
    "damaged": "read_source_ca_not_pem",
    "not_ca": "read_source_ca_not_ca",
    "too_many": "read_source_ca_too_many",
    "too_large": "read_source_ca_too_large",
}


def _refused_file(case: str, tmp_path: Path, private_ca: Authority) -> Path:
    if case in CONTENT_REFUSALS:
        return ca_file(tmp_path, _payloads(private_ca)[case])
    good = ca_file(tmp_path, private_ca.pem)
    if case == "missing":
        return tmp_path / "absent-ca.pem"
    if case == "relative":
        return Path(good.name)
    if case == "symlink":
        link = tmp_path / "linked-ca.pem"
        link.symlink_to(good)
        return link
    if case == "directory":
        folder = tmp_path / "ca-directory"
        folder.mkdir()
        return folder
    if case == "unreadable":
        good.chmod(0o200)
    elif case == "group_writable":
        good.chmod(0o664)
    elif case == "world_writable":
        good.chmod(0o646)
    return good


FILE_REFUSALS = {
    "missing": "read_source_ca_missing",
    "relative": "read_source_ca_not_absolute",
    "symlink": "read_source_ca_not_regular",
    "directory": "read_source_ca_not_regular",
    "unreadable": "read_source_ca_unreadable",
    "group_writable": "read_source_ca_writable",
    "world_writable": "read_source_ca_writable",
}


@pytest.mark.parametrize("case", [*FILE_REFUSALS, *CONTENT_REFUSALS])
def test_every_unusable_file_is_refused_without_fallback(
    case, tmp_path, private_ca, caplog, monkeypatch
):
    if case == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads a mode 0200 file")
    path = _refused_file(case, tmp_path, private_ca)
    code = {**FILE_REFUSALS, **CONTENT_REFUSALS}[case]
    with pytest.raises(ReadSourceTrustError, match=f"^{code}$"):
        read_source_trust(path)
    built = []
    monkeypatch.setattr(
        "app.services.operations.plugin_read_sources.PinnedTlsTransport",
        lambda **options: built.append(options),
    )
    with caplog.at_level(logging.ERROR):
        factory = read_source_transport(path)
    assert f"PLUGIN_READ_SOURCE_CA_REFUSED code={code}" in caplog.text
    # No fallback: neither system trust alone nor any other transport is built.
    with pytest.raises(PluginHttpError, match="^transport_failed$"):
        factory()
    assert built == []


def test_a_file_owned_by_another_user_is_refused(trusted_file):
    # Owned by neither root nor the reader (as root: given to another user first).
    with owned_by_another_user(trusted_file) as owner:
        with pytest.raises(ReadSourceTrustError, match="^read_source_ca_owner$"):
            read_source_trust(trusted_file, runtime_uid=owner + 1)


def test_the_accepted_file_is_named_in_the_log(trusted_file, caplog):
    with caplog.at_level(logging.WARNING):
        read_source_transport(trusted_file)
    trust = read_source_trust(trusted_file)
    assert trust.certificates == 1
    assert f"PLUGIN_READ_SOURCE_CA_ADDED certificates=1 sha256={trust.sha256}" in caplog.text


def test_the_host_wires_the_setting_into_the_read_source_deployment_only(
    tmp_path, private_server, trusted_file
):
    inventory = tmp_path / "inventory.json"
    host = SimpleNamespace(
        settings=Settings(
            _env_file=None,
            healthos_plugin_read_source_inventory=inventory,
            healthos_plugin_read_source_ca_file=trusted_file,
        ),
        management=SimpleNamespace(read_sources=SimpleNamespace(deployment=None)),
    )
    PluginHost.configure_read_sources(host)  # type: ignore[arg-type]
    configured = host.management.read_sources.deployment.transport()
    assert handshake(configured.context, private_server)
    host.settings = Settings(_env_file=None, healthos_plugin_read_source_inventory=inventory)
    PluginHost.configure_read_sources(host)  # type: ignore[arg-type]
    assert host.management.read_sources.deployment.transport is system_trust_transport


def test_the_setting_is_unset_by_default_and_empty_means_unset():
    assert Settings(_env_file=None).healthos_plugin_read_source_ca_file is None
    empty = Settings(_env_file=None, healthos_plugin_read_source_ca_file="")
    assert empty.healthos_plugin_read_source_ca_file is None


ALLOWED_READERS = {
    "app/core/config.py",
    "app/core/plugin_http.py",
    "app/core/plugin_read_trust.py",
    "app/services/operations/plugin_read_sources.py",
    "app/plugin_runtime.py",
}


def test_only_the_read_source_path_can_reach_the_file():
    """Static evidence: no other module names the setting, the loader or the extra CA data."""
    names = (
        "healthos_plugin_read_source_ca_file",
        "HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE",
        "additional_cadata",
        "read_source_trust",
        "ReadSourceTrust",
        "read_source_transport",
    )
    readers = {
        path.relative_to(ROOT).as_posix()
        for path in (ROOT / "app").rglob("*.py")
        if any(name in path.read_text(encoding="utf-8") for name in names)
    }
    assert readers == ALLOWED_READERS
    runtime = (ROOT / "app/plugin_runtime.py").read_text(encoding="utf-8")
    assert runtime.count("read_source_transport(") == 1
    assert runtime.count("healthos_plugin_read_source_ca_file") == 1
    http = (ROOT / "app/core/plugin_http.py").read_text(encoding="utf-8")
    assert http.count("cadata=additional_cadata") == 1


def test_file_hard_link_and_unsafe_parents_are_refused(tmp_path, private_ca):
    """Follow-up 6: O_NOFOLLOW guards only the last component; the parent must be safe too."""
    folder = tmp_path / "ca-folder"
    folder.mkdir(mode=0o755)
    good = ca_file(folder, private_ca.pem)
    assert read_source_trust(good).certificates == 1
    linked = folder / "second-name.pem"
    os.link(good, linked)
    with pytest.raises(ReadSourceTrustError, match="^read_source_ca_linked$"):
        read_source_trust(good)
    linked.unlink()
    alias = tmp_path / "alias-folder"
    alias.symlink_to(folder)
    with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
        read_source_trust(alias / good.name)
    with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
        read_source_trust(folder / ".." / folder.name / good.name)
    for mode in (0o775, 0o757):
        folder.chmod(mode)
        with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
            read_source_trust(good)
    folder.chmod(0o755)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.core.plugin_read_trust.os.fstat", _foreign_owner(folder))
        with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
            read_source_trust(good)
    assert read_source_trust(good).certificates == 1


def _foreign_owner(*paths: Path):
    """An `os.fstat` that reports `paths` as owned by another user (no root needed)."""
    real_fstat = os.fstat
    targets = {(os.stat(path).st_dev, os.stat(path).st_ino) for path in paths}

    def fstat(descriptor):
        info = real_fstat(descriptor)
        if (info.st_dev, info.st_ino) in targets:
            return os.stat_result((info.st_mode, *info[1:4], os.geteuid() + 1, *info[5:]))
        return info

    return fstat


def _two_ca_directories(tmp_path: Path) -> tuple[Path, Path, Path, str, str]:
    """`grand/ca/ca.pem` and a spare `grand/other/ca.pem`: two distinct, valid, well-owned CAs."""
    grand = tmp_path / "grand"
    grand.mkdir(mode=0o755)
    digests = []
    for name, label in (("ca", "Synthetic CA one"), ("other", "Synthetic CA two")):
        (grand / name).mkdir(mode=0o755)
        digests.append(
            hashlib.sha256(ca_file_named(grand / name, authority(label).pem)).hexdigest()
        )
    return grand, grand / "ca" / "ca.pem", grand / "other", digests[0], digests[1]


def ca_file_named(folder: Path, payload: bytes) -> bytes:
    (folder / "ca.pem").write_bytes(payload)
    (folder / "ca.pem").chmod(0o644)
    return payload


def test_a_replaceable_ancestor_is_refused_not_only_the_parent(tmp_path):
    """Review A class 1: a 0755 parent under a non-sticky 0777 grandparent can be swapped."""
    grand, path, other, first, second = _two_ca_directories(tmp_path)
    assert first != second
    assert read_source_trust(path).sha256 == first
    for mode in (0o777, 0o775, 0o757):
        grand.chmod(mode)
        with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
            read_source_trust(path)
        # The substitution that mode allows: another directory, another valid CA, same name.
        (grand / "ca").rename(grand / "was-ca")
        other.rename(grand / "ca")
        with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
            read_source_trust(path)
        (grand / "ca").rename(other)
        (grand / "was-ca").rename(grand / "ca")
    grand.chmod(0o755)
    assert read_source_trust(path).sha256 == first
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.core.plugin_read_trust.os.fstat", _foreign_owner(grand))
        with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
            read_source_trust(path)
    link = tmp_path / "grand-link"
    link.symlink_to(grand)
    with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
        read_source_trust(link / "ca" / "ca.pem")


def test_a_root_owned_sticky_ancestor_is_accepted_and_nothing_looser(tmp_path):
    """/tmp layouts: only root and an entry's owner can rename inside a root sticky directory."""
    grand, path, _, first, _ = _two_ca_directories(tmp_path)
    grand.chmod(0o1777)
    real_fstat = os.fstat
    grand_id = (grand.stat().st_dev, grand.stat().st_ino)

    def root_grand(descriptor):
        info = real_fstat(descriptor)
        if (info.st_dev, info.st_ino) == grand_id:
            return os.stat_result((info.st_mode, *info[1:4], 0, *info[5:]))
        return info

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr("app.core.plugin_read_trust.os.fstat", root_grand)
        assert read_source_trust(path).sha256 == first
    # Sticky but owned by the reader, not root: refused, as in configured_directory. (Run as
    # root, the reader would be root: the directory goes to another reader for this step.)
    with owned_by_another_user(grand) as reader:
        with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
            read_source_trust(path, runtime_uid=reader)
    grand.chmod(0o755)
    # The file's own directory never relies on the sticky bit.
    (grand / "ca").chmod(0o1777)
    with pytest.raises(ReadSourceTrustError, match="^read_source_ca_parent_unsafe$"):
        read_source_trust(path)


def test_the_file_is_opened_in_the_directory_that_was_checked(tmp_path, monkeypatch):
    """Swapping the directory after the walk passed it changes nothing: the bytes come from it."""
    grand, path, other, first, second = _two_ca_directories(tmp_path)
    real_open = os.open
    swapped = []

    def swap_before_the_file(name, *args, **kwargs):
        if Path(name).name == "ca.pem" and not swapped:
            (grand / "ca").rename(grand / "was-ca")
            other.rename(grand / "ca")
            swapped.append(True)
        return real_open(name, *args, **kwargs)

    monkeypatch.setattr("app.core.plugin_read_trust.os.open", swap_before_the_file)
    trust = read_source_trust(path)
    assert swapped and trust.sha256 == first != second
    assert hashlib.sha256((grand / "ca" / "ca.pem").read_bytes()).hexdigest() == second


def test_unusable_but_accepted_files_are_named(tmp_path, private_ca):
    """Follow-up 2: an expired CA or a lone intermediate can never anchor on the image."""
    from app.core.plugin_read_trust import read_source_problems

    assert read_source_problems(read_source_trust(ca_file(tmp_path, private_ca.pem))) == []
    expired = authority("Synthetic expired CA", expired=True)
    trust = read_source_trust(ca_file(tmp_path, expired.pem))
    assert read_source_problems(trust) == ["read_source_ca_expired"]
    intermediate = authority("Synthetic intermediate CA", issuer=private_ca)
    lone = read_source_trust(ca_file(tmp_path, intermediate.pem))
    assert read_source_problems(lone) == ["read_source_ca_no_root"]
    chain = read_source_trust(ca_file(tmp_path, intermediate.pem + private_ca.pem))
    assert read_source_problems(chain) == []


def test_the_app_logs_but_does_not_change_trust_for_named_problems(tmp_path, caplog):
    expired = authority("Synthetic expired CA", expired=True)
    path = ca_file(tmp_path, expired.pem)
    with caplog.at_level(logging.WARNING):
        factory = read_source_transport(path)
    assert "PLUGIN_READ_SOURCE_CA_WARNING code=read_source_ca_expired" in caplog.text
    assert "PLUGIN_READ_SOURCE_CA_ADDED certificates=1" in caplog.text
    # Run-time trust is unchanged: OpenSSL itself refuses the expired anchor.
    assert not handshake(factory().context, server_context(tmp_path, leaf(expired)))


def test_a_ca_file_without_an_inventory_is_named_as_unused(tmp_path, trusted_file, caplog):
    host = SimpleNamespace(
        settings=Settings(_env_file=None, healthos_plugin_read_source_ca_file=trusted_file),
        management=SimpleNamespace(read_sources=SimpleNamespace(deployment=None)),
    )
    with caplog.at_level(logging.WARNING):
        PluginHost.configure_read_sources(host)  # type: ignore[arg-type]
    assert "PLUGIN_READ_SOURCE_CA_UNUSED" in caplog.text
    assert host.management.read_sources.deployment is None


def test_only_one_consumer_calls_the_deployment_transport():
    """Follow-up 4: data flow, not only names; one call site reads the configured transport."""
    calls = {
        path.relative_to(ROOT).as_posix(): text.count(".transport(")
        for path in (ROOT / "app").rglob("*.py")
        if ".deployment.transport" in (text := path.read_text(encoding="utf-8"))
        or "deployment.transport" in text
    }
    assert calls == {"app/services/operations/plugin_read_sources.py": 1}
    source = (ROOT / "app/services/operations/plugin_read_sources.py").read_text(encoding="utf-8")
    assert source.count("call.deployment.transport()") == 1
