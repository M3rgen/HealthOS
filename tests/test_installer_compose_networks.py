"""Check the same normalized Compose models through both installers."""

import json

import pytest
from test_installer_verification import config_and_up
from test_installer_verification import installer as installer
from test_installer_windows import checkout as checkout
from test_installer_windows import home as home


def port_model(**port):
    return json.dumps({"services": {"app": {"ports": [{"target": 8000, **port}]}}})


def service_model(mode, **peers):
    return json.dumps({"services": {"app": {"network_mode": mode}, **peers}})


def network_model(network="fixture-net", **spec):
    return json.dumps({"services": {"app": {}}, "networks": {network: spec}})


@pytest.mark.parametrize(
    ("model", "findings"),
    [
        pytest.param(
            port_model(published="8000", host_ip="0.0.0.0"),
            ("host binding 0.0.0.0:8000",),
            id="wildcard-ipv4",
        ),
        pytest.param(
            port_model(published="9000-9010"), ("host binding *:9000-9010",), id="port-range"
        ),
        pytest.param(
            port_model(published="8000", host_ip="::"),
            ("host binding [::]:8000",),
            id="wildcard-ipv6",
        ),
        pytest.param(
            port_model(published="8000", host_ip="::1", mode="host"), (), id="loopback-port-mode"
        ),
        pytest.param(
            '{"services":{"app":{"ports":[{"target":8000,'
            '"host_ip":"0.0.0.0","host_ip":"127.0.0.1"}]}}}',
            None,
            id="duplicate-host-field",
        ),
        pytest.param(
            r'{"services":{"app":{"ports":[{"target":8000,"host_\u0069p":"0.0.0.0"}]}}}',
            None,
            id="escaped-field-name",
        ),
        pytest.param(
            r'{"services":{"app":{"network_mode":"h\u006fst"}}}', None, id="escaped-host-mode"
        ),
        pytest.param('{"services":{"app":{"ports":["0.0.0.0:8000:8000"]}}}', None, id="short-form"),
        pytest.param(port_model(published=8000, host_ip="0.0.0.0"), None, id="numeric-published"),
        pytest.param(
            '{"services":{"app":{"network_mode":"host"}},"services":{}}',
            None,
            id="duplicate-services",
        ),
        pytest.param(
            '{"services":{}}{"services":{"app":{"network_mode":"host"}}}',
            None,
            id="trailing-document",
        ),
        pytest.param(
            service_model("service:gateway", gateway={"network_mode": "host"}),
            ("service gateway uses network_mode: host",),
            id="shared-host-namespace",
        ),
        pytest.param(
            service_model("container:external"),
            ("service app uses network_mode: container:external",),
            id="external-namespace",
        ),
        pytest.param(service_model("service:peer", peer={}), (), id="existing-target"),
        pytest.param(
            service_model("service:peer", Peer={}),
            ("service app uses network_mode: service:peer",),
            id="missing-target",
        ),
        pytest.param(service_model("bridge"), (), id="bridge-mode"),
        pytest.param(service_model("none"), (), id="none-mode"),
        pytest.param(service_model(""), (), id="empty-mode"),
        pytest.param(
            service_model("unrecognized"),
            ("service app uses network_mode: unrecognized",),
            id="unknown-mode",
        ),
        pytest.param(network_model(driver="bridge", external=False), (), id="local-bridge"),
        pytest.param(
            network_model(driver="macvlan"),
            ("network fixture-net uses driver: macvlan",),
            id="macvlan",
        ),
        pytest.param(
            network_model(driver="ipvlan"),
            ("network fixture-net uses driver: ipvlan",),
            id="ipvlan",
        ),
        pytest.param(
            network_model(driver="unrecognized"),
            ("network fixture-net uses driver: unrecognized",),
            id="unknown-driver",
        ),
        pytest.param(
            network_model(external=True),
            ("network fixture-net uses external: true",),
            id="external",
        ),
        pytest.param(
            network_model(external=True, name="host"),
            ("network fixture-net uses name: host", "network fixture-net uses external: true"),
            id="external-host",
        ),
        pytest.param(
            network_model("host"), ("network host uses network name: host",), id="host-alias"
        ),
        pytest.param(
            network_model(name="host"), ("network fixture-net uses name: host",), id="host-name"
        ),
        pytest.param(network_model(external="true"), None, id="nonboolean-external"),
        pytest.param(
            '{"services":{},"networks":{"fixture-net":{"driver":"macvlan","driver":"bridge"}}}',
            None,
            id="duplicate-driver",
        ),
        pytest.param(
            '{"services":{},"networks":{"fixture-net":{"external":true},"fixture-net":{}}}',
            None,
            id="duplicate-network",
        ),
        pytest.param('{"services":{},"networks":{},}', None, id="trailing-comma"),
        pytest.param(
            json.dumps(
                {
                    "services": {
                        "app": {
                            "environment": {"HTTP_PROXY": None, "http_proxy": None},
                            "ports": [{"target": 8000, "published": "8000", "host_ip": "::1"}],
                        }
                    },
                    "networks": {"fixture-net": {"labels": {"Tier": "a", "tier": "b"}}},
                }
            ),
            (),
            id="case-variant-environment-keys",
        ),
        pytest.param(
            json.dumps(
                {
                    "services": {
                        "app": {
                            "environment": {
                                "NO_PROXY": None,
                                "no_proxy": None,
                                "No_Proxy": None,
                                "healthos-case-key-0": None,
                            },
                            "ports": [{"target": 8000, "published": "8000", "host_ip": "0.0.0.0"}],
                        }
                    }
                }
            ),
            ("host binding 0.0.0.0:8000",),
            id="case-variant-keys-keep-port-findings",
        ),
        pytest.param(
            '{"services":{"app":{"environment":{"A":null,"a":null},'
            '"ports":[{"target":8000,"host_ip":"0.0.0.0","host_ip":"::1"}]}}}',
            None,
            id="case-variant-keys-keep-duplicate-refusal",
        ),
    ],
)
def test_compose_models_agree_on_ports_and_networks(installer, model, findings):
    installer.env["COMPOSE_FIXTURE_JSON"] = model
    flags = ("--allow-non-loopback-ports",) if findings is None else ()
    result = installer.run("--dir", str(installer.repo), "--no-start", *flags)
    assert result.returncode == (0 if findings == () else 1), result.stdout + result.stderr
    if findings is None:
        assert "unreadable Compose JSON or port model" in result.stderr
    elif findings:
        assert "Compose port check blocked startup" in result.stderr
        for finding in findings:
            assert finding in result.stdout
        assert result.stdout.count("(COMPOSE_FILE=") == len(findings)
    else:
        assert "Compose port check passed" in result.stdout
    expected = [["config", "--format", "json"]]
    if findings:
        expected.append(["config", "--environment"])
    assert [call[0] for call in config_and_up(installer)] == expected


@pytest.mark.parametrize(
    ("model", "finding"),
    [
        (service_model("container:external"), "service app uses network_mode: container:external"),
        (network_model(driver="macvlan"), "network fixture-net uses driver: macvlan"),
    ],
)
def test_explicit_override_allows_reported_networks(installer, model, finding):
    installer.env["COMPOSE_FIXTURE_JSON"] = model
    result = installer.run("--dir", str(installer.repo), "--allow-non-loopback-ports")
    assert result.returncode == 0, result.stdout + result.stderr
    assert finding in result.stdout
    assert [call[0] for call in config_and_up(installer)] == [
        ["config", "--format", "json"],
        ["config", "--environment"],
        ["up", "-d", "--build"],
    ]
