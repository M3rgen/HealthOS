"""The Compose Apple receiver overlay stays scoped to the disposable app."""

import pytest

from scripts.compose_apple_receiver_probe import GIB, MOUNTED_TOKEN, SYNTHETIC, check_resolved


@pytest.fixture
def resolved_compose():
    limits = {
        "APPLE_IMPORT_MAX_UPLOAD_BYTES": str(5 * GIB),
        "APPLE_IMPORT_MAX_UNCOMPRESSED": str(9 * GIB),
    }
    return {
        "name": "healthos-smoke-example",
        "services": {
            "app": {
                "environment": limits.copy(),
                "ports": [{"host_ip": "127.0.0.1", "target": 8000, "published": "8001"}],
            },
            "migrate": {"environment": limits.copy()},
            "plugin-migrations": {},
        },
    }


def test_compose_verifier_allows_import_limits_without_receiver(resolved_compose):
    check_resolved(resolved_compose, source=None, host_port="8001")


@pytest.mark.parametrize("service", ["app", "migrate", "plugin-migrations"])
@pytest.mark.parametrize(
    "leak",
    [
        {"environment": {"APPLE_RECEIVER_FUTURE_SETTING": "synthetic"}},
        {"volumes": [{"target": MOUNTED_TOKEN}]},
    ],
    ids=["receiver-setting", "token-mount"],
)
def test_compose_verifier_rejects_receiver_leaks_without_overlay(resolved_compose, service, leak):
    check_resolved(resolved_compose, source=None, host_port="8001")
    target = resolved_compose["services"][service]
    if "environment" in leak:
        target.setdefault("environment", {}).update(leak["environment"])
    else:
        target.update(leak)
    with pytest.raises(RuntimeError, match="unexpected Apple receiver mount or setting"):
        check_resolved(resolved_compose, source=None, host_port="8001")


def test_compose_verifier_checks_binding_coverage_and_helper_isolation(resolved_compose):
    source = "/run/operator/test"
    mount = {
        "type": "bind",
        "target": MOUNTED_TOKEN,
        "source": source,
        "read_only": True,
        "bind": {"create_host_path": False},
    }
    app = resolved_compose["services"]["app"]
    app["environment"] = SYNTHETIC | {"APPLE_RECEIVER_TOKEN_FILE": MOUNTED_TOKEN}
    app["volumes"] = [mount]
    check_resolved(resolved_compose, source=source, host_port="8001")
    helper = resolved_compose["services"]["plugin-migrations"]
    for leak in [
        {"volumes": [mount]},
        {"environment": {"APPLE_RECEIVER_ENABLED": "true"}},
    ]:
        helper.update(leak)
        with pytest.raises(RuntimeError, match="unexpected Apple receiver mount or setting"):
            check_resolved(resolved_compose, source=source, host_port="8001")
        helper.clear()
    for unsafe_mount in [
        mount | {"read_only": False},
        mount | {"bind": {"create_host_path": True}},
    ]:
        app["volumes"] = [unsafe_mount]
        with pytest.raises(RuntimeError, match="incorrect resolved Apple receiver mount"):
            check_resolved(resolved_compose, source=source, host_port="8001")
    app["volumes"] = [mount]
    app["environment"].pop("APPLE_IMPORT_MAX_UPLOAD_BYTES")
    with pytest.raises(RuntimeError, match="incorrect resolved Apple receiver mount or settings"):
        check_resolved(resolved_compose, source=source, host_port="8001")
    app["environment"] = SYNTHETIC | {"APPLE_RECEIVER_TOKEN_FILE": MOUNTED_TOKEN}
    app["ports"][0]["host_ip"] = "0.0.0.0"
    with pytest.raises(RuntimeError, match="app port must remain on loopback"):
        check_resolved(resolved_compose, source=source, host_port="8001")
