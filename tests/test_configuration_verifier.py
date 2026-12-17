import os
from pathlib import Path

import pytest
import yaml

from scripts.verify_configuration import (
    check_apple_overlay,
    check_caddy_routes,
    check_compose_runtime,
    check_documentation_links,
    check_environment,
    check_plugin_registry_overlay,
    check_read_source_ca_overlay,
    check_read_source_overlay,
    check_repository,
    check_service_hardening,
    heading_anchors,
)


def test_repository_configuration_is_consistent():
    assert check_repository() == []


def test_apple_receiver_environment_checks_activation_and_redacts_values(tmp_path):
    from scripts.verify_configuration import check_apple_receiver, parse_env

    path = tmp_path / "deployment.env"
    path.write_text(
        "HEALTHOS_SOURCES=none\nAPPLE_RECEIVER_ENABLED=true\n"
        "APPLE_RECEIVER_ENDPOINT_URI=http://synthetic-canary.example/webhooks/apple-health\n"
        "APPLE_RECEIVER_MAX_BODY_BYTES=42\nAPPLE_RECEIVER_REQUESTS_PER_MINUTE=1001\n"
    )
    assert set(line.split(":")[0] for line in check_environment(path)) >= {
        "APPLE_RECEIVER_ENABLED",
        "APPLE_RECEIVER_ENDPOINT_URI",
        "APPLE_RECEIVER_TOKEN_FILE",
        "APPLE_RECEIVER_MAX_BODY_BYTES",
        "APPLE_RECEIVER_REQUESTS_PER_MINUTE",
    }
    assert all("synthetic-canary" not in entry for entry in check_environment(path))
    path.write_text(
        "APPLE_RECEIVER_ENABLED=true\nCOMPOSE_FILE=docker-compose.yml:docker-compose.apple.yml\n"
        "APPLE_RECEIVER_ENDPOINT_URI=https://phone.example/webhooks/apple-health\n"
        "APPLE_RECEIVER_TOKEN_HOST_FILE=/example/receiver\n"
    )
    assert check_apple_receiver(parse_env(path), ["apple"]) == []


@pytest.mark.parametrize("change", ["create", "write", "ports", "default"])
def test_overlay_checks_opt_in_and_private_mount(monkeypatch, tmp_path, change):
    from scripts import verify_configuration

    source = verify_configuration.ROOT / "docker-compose.apple.yml"
    document = yaml.safe_load(source.read_text())
    app = document["services"]["app"]
    if change == "create":
        app["volumes"][0]["bind"]["create_host_path"] = True
    elif change == "write":
        app["volumes"][0]["read_only"] = False
    elif change == "ports":
        app["ports"] = ["8000:8000"]
    else:
        app["environment"]["APPLE_RECEIVER_ENABLED"] = "true"
    (tmp_path / source.name).write_text(yaml.safe_dump(document))
    monkeypatch.setattr(verify_configuration, "ROOT", tmp_path)
    assert check_apple_overlay()


@pytest.mark.parametrize(
    "path",
    [
        "/*",
        "/webhooks/*",
        "/webhooks/google-health*",
        "/api/status",
        "/api/apple/import",
        "/api/apple/status",
        "/webhooks/google-health /api/status",
    ],
)
def test_caddy_rejects_paths_exposing_the_interface(path):
    base = (Path(__file__).resolve().parents[1] / "Caddyfile").read_text()
    assert check_caddy_routes(base.replace("path /webhooks/google-health", "path " + path))


def test_caddy_accepts_equivalent_matcher_name_quotes_and_comments():
    base = (Path(__file__).resolve().parents[1] / "Caddyfile").read_text()
    changed = base.replace("@google_health_webhook", "@delivery").replace(
        "path /webhooks/google-health", 'path "/webhooks/google-health" # exact path'
    )
    assert check_caddy_routes(changed) == []


@pytest.mark.parametrize("change", ["unguarded_proxy", "missing_deny", "wrong_guard"])
def test_caddy_requires_guarded_proxy_and_default_deny(change):
    config = (Path(__file__).resolve().parents[1] / "Caddyfile").read_text()
    if change == "unguarded_proxy":
        config = config.replace("respond 404", "reverse_proxy app:8000")
    elif change == "missing_deny":
        config = config.replace("respond 404", "")
    else:
        config = config.replace("handle @google_health_webhook", "handle @other")
    assert check_caddy_routes(config)


def test_environment_check_reports_names_not_values(tmp_path: Path):
    path = tmp_path / "deployment.env"
    path.write_text("POSTGRES_PASSWORD=health\n", encoding="utf-8")
    errors = check_environment(path)
    assert "POSTGRES_PASSWORD: known insecure default" in errors
    assert all("health" not in error for error in errors if "POSTGRES_PASSWORD" not in error)


def test_repository_documentation_has_no_broken_links():
    assert check_documentation_links() == []


def test_documentation_link_check_reports_missing_files_and_anchors(tmp_path: Path):
    docs = tmp_path / "docs"
    (docs / "media").mkdir(parents=True)
    (docs / "media" / "shot.png").write_bytes(b"")
    (docs / "GUIDE.md").write_text("# Guide\n\n## Back up `data` now\n", encoding="utf-8")
    (tmp_path / "README.md").write_text(
        "\n".join(
            [
                "[ok](docs/GUIDE.md) [anchor](docs/GUIDE.md#back-up-data-now)",
                "![img](docs/media/shot.png) [![badge](https://x.test/b.svg)](LICENSE)",
                '<img src="docs/media/missing.png" alt="x" />',
                "[gone](docs/MISSING.md) [bad anchor](docs/GUIDE.md#nope)",
                "[web](https://example.com/x.md) [local](#guide) [mail](mailto:a@example.com)",
                "`[code](docs/IGNORED.md)`",
                "```md",
                "[fenced](docs/IGNORED.md)",
                "```",
            ]
        ),
        encoding="utf-8",
    )
    errors = check_documentation_links(tmp_path)
    assert errors == [
        "broken documentation link in README.md: LICENSE",
        "broken documentation link in README.md: docs/MISSING.md",
        "broken documentation anchor in README.md: docs/GUIDE.md#nope",
        "broken documentation link in README.md: docs/media/missing.png",
    ]


def test_heading_anchors_follow_github_slugs():
    markdown = "# HealthOS — Reference\n## Setup\n## Setup\n### [Link](x) and `code`\n"
    anchors = heading_anchors(markdown)
    assert anchors == {"healthos--reference", "setup", "setup-1", "link-and-code"}


@pytest.fixture
def compose_models():
    root = Path(__file__).resolve().parents[1]
    return tuple(
        yaml.safe_load((root / filename).read_text())
        for filename in ("docker-compose.yml", "docker-compose.dev.yml")
    )


def test_hardened_compose_and_development_override_pass(compose_models):
    base, dev = compose_models
    assert check_compose_runtime(base, dev) == []
    # The development override changes APP_ENV and the loopback port only.
    for name in ("app", "postgres"):
        merged = {**base["services"][name], **dev["services"][name]}
        assert check_service_hardening(name, merged) == []


@pytest.mark.parametrize("change", ["base_enabled", "missing_path", "writable", "create_host"])
def test_read_source_overlay_requires_an_opt_in_read_only_inventory(compose_models, change):
    base, _ = compose_models
    setting = "HEALTHOS_PLUGIN_READ_SOURCE_INVENTORY"
    path = Path(__file__).resolve().parents[1] / "docker-compose.read-source.yml"
    overlay = yaml.safe_load(path.read_text())
    assert check_read_source_overlay(base, overlay) == []
    app = overlay["services"]["app"]
    if change == "base_enabled":
        base["services"]["app"]["environment"][setting] = app["environment"][setting]
    elif change == "missing_path":
        del app["environment"][setting]
    elif change == "writable":
        app["volumes"][0]["read_only"] = False
    else:
        app["volumes"][0]["bind"]["create_host_path"] = True
    assert check_read_source_overlay(base, overlay)


@pytest.mark.parametrize(
    "change", ["base_enabled", "missing_path", "writable", "create_host", "other_service"]
)
def test_read_source_ca_overlay_is_an_opt_in_read_only_app_file(compose_models, change):
    base, _ = compose_models
    setting = "HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE"
    path = Path(__file__).resolve().parents[1] / "docker-compose.read-source-ca.yml"
    overlay = yaml.safe_load(path.read_text())
    assert check_read_source_ca_overlay(base, overlay) == []
    app = overlay["services"]["app"]
    if change == "base_enabled":
        base["services"]["app"]["environment"][setting] = app["environment"][setting]
    elif change == "missing_path":
        del app["environment"][setting]
    elif change == "writable":
        app["volumes"][0]["read_only"] = False
    elif change == "create_host":
        app["volumes"][0]["bind"]["create_host_path"] = True
    else:
        overlay["services"]["plugin-migrations"] = {"environment": dict(app["environment"])}
    assert check_read_source_ca_overlay(base, overlay)


@pytest.mark.parametrize(
    "change", ["one_service", "writable", "create_host", "other_origin", "base_mount"]
)
def test_plugin_registry_overlay_mounts_one_read_only_origin(compose_models, change):
    base, _ = compose_models
    path = Path(__file__).resolve().parents[1] / "docker-compose.plugin-registry.yml"
    overlay = yaml.safe_load(path.read_text())
    assert check_plugin_registry_overlay(base, overlay) == []
    services = overlay["services"]
    if change == "one_service":
        del services["plugin-migrations"]
    elif change == "writable":
        services["plugin-migrations"]["volumes"][0]["read_only"] = False
    elif change == "create_host":
        services["app"]["volumes"][0]["bind"]["create_host_path"] = True
    elif change == "other_origin":
        services["app"]["environment"]["HEALTHOS_PLUGIN_REGISTRY"] = "/srv/other-registry"
    else:
        base["services"]["app"].setdefault("volumes", []).append(
            dict(services["app"]["volumes"][0])
        )
    assert check_plugin_registry_overlay(base, overlay)


def test_plugin_registry_environment_needs_a_safe_directory(tmp_path):
    from scripts.verify_configuration import check_plugin_registry

    host = "HEALTHOS_PLUGIN_REGISTRY_HOST_DIR"
    selected = "COMPOSE_FILE=docker-compose.yml:docker-compose.plugin-registry.yml"
    root = tmp_path / "registry"
    root.mkdir(mode=0o755)
    (root / "archives").mkdir(mode=0o755)

    def errors(*lines):
        path = _read_source_ca_env(tmp_path, lines)
        found = check_plugin_registry(parse_env(path))
        assert set(found) <= set(check_environment(path))
        return found

    from scripts.verify_configuration import parse_env

    assert errors(selected) == [f"{host}: missing or empty"]
    assert errors(selected, f"{host}=registry") == [f"{host}: must be an absolute path"]
    assert errors(selected, f"{host}={root}") == [f"{host}: index.json is missing or unreadable"]
    (root / "index.json").write_text("{}")
    (root / "index.json").chmod(0o644)
    assert errors(selected, f"{host}={root}") == []
    root.chmod(0o777)
    assert errors(selected, f"{host}={root}")
    root.chmod(0o755)
    (root / "index.json").chmod(0o666)
    assert errors(selected, f"{host}={root}")
    (root / "index.json").chmod(0o644)
    link = tmp_path / "linked-registry"
    link.symlink_to(root)
    assert errors(selected, f"{host}={link}")
    assert errors("COMPOSE_FILE=docker-compose.yml", f"{host}={root}") == [
        f"{host}: select docker-compose.plugin-registry.yml or remove it"
    ]
    assert errors("COMPOSE_FILE=docker-compose.yml") == []


def _read_source_ca_env(tmp_path, lines):
    path = tmp_path / "deployment.env"
    path.write_text("HEALTHOS_SOURCES=none\n" + "".join(f"{line}\n" for line in lines))
    return path


def _synthetic_ca(tmp_path, *, mode=0o644):
    from datetime import UTC, datetime, timedelta

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic verifier CA")])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / "synthetic-ca.pem"
    path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    path.chmod(mode)
    return path


def test_read_source_ca_environment_is_checked_and_named(tmp_path, capsys, monkeypatch):
    from scripts import verify_configuration
    from scripts.verify_configuration import parse_env, read_source_ca

    host = "HEALTHOS_PLUGIN_READ_SOURCE_CA_HOST_FILE"
    both = "COMPOSE_FILE=docker-compose.yml:docker-compose.read-source.yml:"
    overlay = "docker-compose.read-source-ca.yml"
    ca = _synthetic_ca(tmp_path)
    # The test runner plays the app's UID here; owner refusal is tested separately.
    monkeypatch.setattr(verify_configuration, "APP_UID", os.geteuid())

    def errors(*lines):
        path = _read_source_ca_env(tmp_path, lines)
        found = read_source_ca(parse_env(path))[0]
        assert set(found) <= set(check_environment(path))
        return found

    assert errors(both + overlay) == [f"{host}: missing or empty"]
    assert errors(f"COMPOSE_FILE=docker-compose.yml:{overlay}", f"{host}={ca}") == [
        f"{overlay}: select docker-compose.read-source.yml as well"
    ]
    assert errors(both.rstrip(":"), f"{host}={ca}") == [f"{host}: select {overlay} or remove it"]
    ca.chmod(0o666)
    assert errors(both + overlay, f"{host}={ca}") == [f"{host}: read_source_ca_writable"]
    ca.chmod(0o644)
    assert errors(both + overlay, f"{host}={ca}") == []
    assert errors(f"HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE={tmp_path / 'absent.pem'}") == [
        "HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE: read_source_ca_missing"
    ]
    assert errors(both.rstrip(":")) == []
    complete = _read_source_ca_env(tmp_path, [both + overlay, f"{host}={ca}"])
    # Production settings are checked elsewhere; here only the notice of an accepted file.
    monkeypatch.setattr(verify_configuration, "REQUIRED_PRODUCTION", set())
    monkeypatch.setattr("sys.argv", ["verify_configuration.py", "--env-file", str(complete)])
    assert verify_configuration.main() == 0
    out = capsys.readouterr().out
    assert f"NOTICE: {host}: 1 CA certificate(s), sha256 " in out
    assert "approved plugin read sources only" in out


@pytest.mark.parametrize("name", ["app", "postgres"])
@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("read_only", None, "read_only"),
        ("read_only", False, "read_only"),
        ("read_only", "false", "read_only"),
        ("security_opt", None, "no-new-privileges"),
        ("security_opt", ["no-new-privileges:false"], "no-new-privileges"),
        ("security_opt", ["no-new-privileges=false"], "no-new-privileges"),
        ("security_opt", ["label:disable"], "no-new-privileges"),
        (
            "security_opt",
            ["no-new-privileges:true", "no-new-privileges=false"],
            "no-new-privileges",
        ),
        ("cap_drop", None, "cap_drop"),
        ("cap_drop", ["NET_RAW"], "cap_drop"),
        ("tmpfs", None, "/tmp"),
    ],
)
def test_removed_or_relaxed_runtime_protections_fail(compose_models, name, field, value, reason):
    base, dev = compose_models
    if value is None:
        del base["services"][name][field]
    else:
        base["services"][name][field] = value
    errors = check_compose_runtime(base, dev)
    assert any(name in error and reason in error for error in errors), errors


@pytest.mark.parametrize(
    ("name", "target"), [("app", "/tmp"), ("postgres", "/tmp"), ("postgres", "/var/run/postgresql")]
)
@pytest.mark.parametrize("failure", ["missing", "ro", "permissions", "bind", "readonly_long"])
def test_required_tmpfs_cannot_be_removed_or_made_unusable(compose_models, name, target, failure):
    base, dev = compose_models
    service = base["services"][name]
    service["tmpfs"] = [entry for entry in service["tmpfs"] if entry.split(":")[0] != target]
    if failure in {"ro", "permissions"}:
        service["tmpfs"].append(target + (":ro" if failure == "ro" else ":mode=0555"))
    elif failure == "bind":
        service.setdefault("volumes", []).append(f"./scratch:{target}")
    elif failure == "readonly_long":
        service.setdefault("volumes", []).append(
            {"type": "tmpfs", "target": target, "read_only": "true"}
        )
    errors = check_compose_runtime(base, dev)
    assert any(name in error and target in error for error in errors), errors


@pytest.mark.parametrize(
    "volume",
    [
        None,
        "postgres_data:/var/lib/postgresql/data:ro",
        "./scratch:/var/lib/postgresql/data",
        "other_data:/var/lib/postgresql/data",
        "postgres_data:/other",
        {
            "type": "volume",
            "source": "postgres_data",
            "target": "/var/lib/postgresql/data",
            "read_only": "true",
        },
        {
            "type": "volume",
            "source": "postgres_data",
            "target": "/var/lib/postgresql/data",
            "volume": {"subpath": "other"},
        },
    ],
)
def test_postgres_requires_the_original_writable_data_volume(compose_models, volume):
    base, dev = compose_models
    base["services"]["postgres"]["volumes"] = [volume] if volume else []
    errors = check_compose_runtime(base, dev)
    assert any("postgres" in error and "writable postgres_data" in error for error in errors)


@pytest.mark.parametrize("name", ["app", "postgres"])
@pytest.mark.parametrize("volume", ["./scratch:/other", "./scratch:/tmp/child:ro"])
def test_additional_mounts_cannot_bypass_the_writable_path_policy(compose_models, name, volume):
    base, dev = compose_models
    base["services"][name].setdefault("volumes", []).append(volume)
    assert any(
        name in error and "unexpected mount" in error for error in check_compose_runtime(base, dev)
    )


@pytest.mark.parametrize(
    "security", ["no-new-privileges:true", "no-new-privileges=true", "no-new-privileges"]
)
@pytest.mark.parametrize("long_mounts", [False, True])
def test_equivalent_yaml_representations_pass(compose_models, security, long_mounts):
    base, dev = compose_models
    for name in ("app", "postgres"):
        service = base["services"][name]
        service["read_only"] = "true"
        service["security_opt"] = [security]
        if long_mounts:
            app_mounts = service["volumes"] if name == "app" else []
            service["tmpfs"] = []
            service["volumes"] = yaml.safe_load("""
- type: tmpfs
  target: /tmp
  tmpfs:
    mode: 01777
""")
            service["volumes"].extend(app_mounts)
            if name == "postgres":
                service["volumes"] += yaml.safe_load("""
- type: tmpfs
  target: /var/run/postgresql
  tmpfs:
    mode: "03775"
- type: volume
  source: postgres_data
  target: /var/lib/postgresql/data
  read_only: "false"
""")
        elif name == "app":
            service["tmpfs"] = "/tmp:rw,mode=1777"
    assert check_compose_runtime(base, dev) == []


@pytest.mark.parametrize("tmpfs", [True, {"/tmp": "rw"}])
def test_invalid_tmpfs_shape_reports_missing_mount_instead_of_crashing(compose_models, tmpfs):
    base, dev = compose_models
    base["services"]["app"]["tmpfs"] = tmpfs
    assert "app service requires a writable tmpfs at /tmp" in check_compose_runtime(base, dev)


@pytest.mark.parametrize("name", ["APPLE_IMPORT_MAX_UPLOAD_BYTES", "APPLE_IMPORT_MAX_UNCOMPRESSED"])
@pytest.mark.parametrize("value", ["0", "68719476737", "synthetic-invalid-limit"])
def test_apple_import_env_limits_are_checked_by_name(tmp_path, name, value):
    path = tmp_path / "limits.env"
    path.write_text(f"HEALTHOS_SOURCES=apple\n{name}={value}\n")
    errors = check_environment(path)
    assert f"{name}: must be a byte count from 1 MiB through 64 GiB" in errors
    assert not any(f"={value}" in line for line in errors)


def _ca_env(tmp_path, ca, *, overlay=True):
    both = "COMPOSE_FILE=docker-compose.yml:docker-compose.read-source.yml"
    if overlay:
        return _read_source_ca_env(
            tmp_path,
            [
                both + ":docker-compose.read-source-ca.yml",
                f"HEALTHOS_PLUGIN_READ_SOURCE_CA_HOST_FILE={ca}",
            ],
        )
    return _read_source_ca_env(tmp_path, [f"HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE={ca}"])


def test_verifier_applies_the_app_owner_rule_to_the_compose_file(tmp_path):
    """Follow-up 1: a host file the container app would refuse is not reported as trusted."""
    from support.foreign_owner import owned_by_another_user

    from scripts.verify_configuration import APP_UID, parse_env, read_source_ca

    ca = _synthetic_ca(tmp_path)
    # Run as root, the operator's file is root's, which the image trusts: another user's here.
    with owned_by_another_user(ca):
        assert os.stat(ca).st_uid not in {0, APP_UID}
        errors, notices = read_source_ca(parse_env(_ca_env(tmp_path, ca)))
    assert (errors, notices) == (
        ["HEALTHOS_PLUGIN_READ_SOURCE_CA_HOST_FILE: read_source_ca_owner"],
        [],
    )
    assert os.stat(ca).st_uid == os.geteuid()
    # Without Compose the app runs as the operator, so the operator's own file is accepted.
    errors, notices = read_source_ca(parse_env(_ca_env(tmp_path, ca, overlay=False)))
    assert errors == [] and len(notices) == 1


def test_verifier_and_app_share_one_owner_rule():
    """The rule lives in plugin_read_trust; the verifier's UID is the image's runtime UID."""
    import inspect
    import re

    from app.core import plugin_read_trust
    from scripts import verify_configuration

    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    image_uid = int(re.search(r"useradd [^\n]*--uid (\d+)", dockerfile).group(1))
    assert verify_configuration.APP_UID == image_uid
    assert plugin_read_trust.trusted_owners(image_uid) == {0, image_uid}
    # The verifier never builds its own owner set; it names the reader and the loader decides.
    verifier = inspect.getsource(verify_configuration.read_source_ca)
    assert "runtime_uid=reader" in verifier and "owners" not in verifier
    assert "trusted_owners(" in inspect.getsource(plugin_read_trust.read_source_trust)


@pytest.mark.parametrize("kind", ["expired", "intermediate"])
def test_verifier_refuses_files_that_can_never_verify(tmp_path, monkeypatch, kind):
    """Follow-up 2: an expired CA, or an intermediate without its root, is a named refusal."""
    from scripts import verify_configuration
    from scripts.verify_configuration import parse_env, read_source_ca
    from tests.test_plugin_read_source_ca import authority, ca_file

    monkeypatch.setattr(verify_configuration, "APP_UID", os.geteuid())
    if kind == "expired":
        pem, code = authority("Synthetic expired CA", expired=True).pem, "read_source_ca_expired"
    else:
        root = authority("Synthetic root CA")
        pem = authority("Synthetic intermediate CA", issuer=root).pem
        code = "read_source_ca_no_root"
    errors, notices = read_source_ca(parse_env(_ca_env(tmp_path, ca_file(tmp_path, pem))))
    assert (errors, notices) == ([f"HEALTHOS_PLUGIN_READ_SOURCE_CA_HOST_FILE: {code}"], [])


def _as_root(monkeypatch, gid=0):
    """Report every inode as root-owned with group `gid`, as a privileged checker sees it."""
    real_fstat, real_lstat = os.fstat, os.lstat

    def rooted(info):
        return os.stat_result((info.st_mode, *info[1:4], 0, gid, *info[6:]))

    monkeypatch.setattr("app.core.plugin_read_trust.os.fstat", lambda fd: rooted(real_fstat(fd)))
    monkeypatch.setattr(
        "app.core.plugin_read_trust.os.lstat", lambda *a, **k: rooted(real_lstat(*a, **k))
    )


@pytest.mark.parametrize(
    ("mode", "gid", "accepted"),
    [(0o644, 0, True), (0o640, 10001, True), (0o600, 0, False), (0o640, 0, False)],
)
def test_verifier_judges_the_app_users_access_not_its_own(
    tmp_path, monkeypatch, mode, gid, accepted
):
    """Review A class 2: a root checker reads a root:root 0600 CA that UID 10001 cannot."""
    from scripts.verify_configuration import parse_env, read_source_ca

    ca = _synthetic_ca(tmp_path, mode=mode)
    _as_root(monkeypatch, gid)
    errors, notices = read_source_ca(parse_env(_ca_env(tmp_path, ca)))
    if accepted:
        assert errors == [] and len(notices) == 1
    else:
        assert (errors, notices) == (
            ["HEALTHOS_PLUGIN_READ_SOURCE_CA_HOST_FILE: read_source_ca_unreadable_by_reader"],
            [],
        )


def test_a_root_checker_without_compose_says_the_apps_access_is_unverified(tmp_path, monkeypatch):
    from scripts.verify_configuration import parse_env, read_source_ca

    ca = _synthetic_ca(tmp_path)
    _as_root(monkeypatch)
    monkeypatch.setattr("os.geteuid", lambda: 0)
    errors, notices = read_source_ca(parse_env(_ca_env(tmp_path, ca, overlay=False)))
    assert errors == []
    assert notices[0].endswith("read access for the app's own user is unverified")


@pytest.mark.parametrize(
    ("directory", "index", "readable"),
    [
        (0o755, 0o644, True),
        (0o700, 0o600, False),
        (0o755, 0o600, False),
        (0o750, 0o640, False),
        (0o711, 0o644, False),
    ],
)
def test_plugin_registry_must_be_readable_by_both_services(tmp_path, directory, index, readable):
    """Review A class 2: neither UID 10001 nor 10002 reads a 0700 registry or a 0600 index."""
    from scripts.verify_configuration import check_plugin_registry

    if os.geteuid() in {10001, 10002}:
        pytest.skip("the runner is one of the service users; the other bits decide nothing")
    root = tmp_path / "example-label"
    root.mkdir()
    (root / "index.json").write_text("{}")
    (root / "index.json").chmod(index)
    root.chmod(directory)
    values = {
        "COMPOSE_FILE": "docker-compose.yml:docker-compose.plugin-registry.yml",
        "HEALTHOS_PLUGIN_REGISTRY_HOST_DIR": str(root),
    }
    found = check_plugin_registry(values)
    root.chmod(0o755)
    if readable:
        assert found == []
    else:
        # The configured directory name is the operator's own: no message repeats it.
        assert "example-label" not in "".join(found)
        name = "registry directory" if directory != 0o755 else "index.json"
        assert found == [
            f"HEALTHOS_PLUGIN_REGISTRY_HOST_DIR: {name} must be readable by UIDs 10001 and 10002"
        ]


def test_one_verifier_run_reads_the_ca_once_and_reports_that_read(tmp_path, capsys, monkeypatch):
    """Review A class 2: the notice and the errors come from one check, not a second read."""
    from app.core.plugin_read_trust import ReadSourceTrustError
    from scripts import verify_configuration

    ca = _synthetic_ca(tmp_path)
    real = verify_configuration.read_source_trust
    calls = []

    def first_read_only(path, **options):
        calls.append(path)
        if len(calls) > 1:
            # A file replaced by a missing one between two reads.
            raise ReadSourceTrustError("read_source_ca_missing")
        return real(path, **options)

    monkeypatch.setattr(verify_configuration, "read_source_trust", first_read_only)
    monkeypatch.setattr(verify_configuration, "REQUIRED_PRODUCTION", set())
    env = _ca_env(tmp_path, ca, overlay=False)
    monkeypatch.setattr("sys.argv", ["verify_configuration.py", "--env-file", str(env)])
    assert verify_configuration.main() == 0
    out = capsys.readouterr().out
    assert len(calls) == 1
    assert "NOTICE: HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE: 1 CA certificate(s)" in out
    assert "ERROR" not in out


def test_environment_check_refuses_an_extra_type_the_fit_path_reserves(tmp_path: Path):
    path = tmp_path / "deployment.env"
    path.write_text("EXTRA_DATA_TYPES=test-distance,garmin-fit-file\n", encoding="utf-8")
    errors = check_environment(path)
    assert any(
        error.startswith("EXTRA_DATA_TYPES: garmin-fit-file is reserved") for error in errors
    )
    assert not any("test-distance" in error for error in errors)
