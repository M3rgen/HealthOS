"""Invented release, DNS, and exchange fixtures shared by Y1 tests."""

import socket
import time
from dataclasses import dataclass, field
from io import BytesIO

from app.core.plugin_http import Address
from app.core.plugin_manifest import read_manifest
from app.core.plugin_read_http import ReadSourceNetworkPolicy
from app.models.plugins import InstalledPlugin, PluginVersion
from app.services.operations.plugin_configuration_files import SecretWrite
from app.services.operations.plugin_read_sources import (
    PluginReadSources,
    ReadSourceDeployment,
    ReadSourceRevision,
)
from tests.test_plugin_archives import MANIFEST as OLD_MANIFEST

ID = "example.daily"
RELEASE = "a" * 64
BASE = "https://source.example/intervals"
OTHER = "https://other.example/intervals"
TOKEN = "fixture-only-source-credential"
PEER = Address(socket.AF_INET, "100.72.7.7")
MANIFEST = (
    OLD_MANIFEST.replace(b"secrets = false", b"secrets = true")
    + b"""
[read_source]
name = "intervals"
purpose = {tr = "Araliklari oku", en = "Read intervals"}
secret = "source_token"

[[secrets]]
name = "source_token"
title = {tr = "Anahtar", en = "Token"}
min_length = 24
"""
)


async def seed(sessions, manifest=MANIFEST):
    manifest = read_manifest(manifest)
    async with sessions.begin() as session:
        session.add(
            InstalledPlugin(
                id=ID,
                current_version=manifest["version"],
                desired_version=manifest["version"],
                registry_identity="file:fixture",
                state="active",
                enabled=True,
            )
        )
        await session.flush()
        session.add(
            PluginVersion(
                plugin_id=ID,
                version=manifest["version"],
                repository=manifest["repository"],
                tag="v" + manifest["version"],
                commit="b" * 40,
                archive_sha256=RELEASE,
                manifest_sha256="b" * 64,
                manifest=manifest,
                migrations=[],
                publisher={},
                directory_generation=1,
                checker_version="fixture",
            )
        )


class Wire:
    def __init__(self, body=b"synthetic-result", status=200, headers=None):
        self.body = BytesIO(body)
        self.status_code = status
        self.headers = {"Content-Type": "application/json", "X-Internal": "omit"}
        self.headers.update(headers or {})

    def read(self, size):
        return self.body.read(size)

    def close(self):
        self.body.close()


@dataclass
class Network:
    answers: list = field(default_factory=lambda: [PEER])
    requests: list = field(default_factory=list)
    resolves: list = field(default_factory=list)
    respond: object = Wire
    policy: ReadSourceNetworkPolicy = ReadSourceNetworkPolicy(frozenset(), frozenset(), ())

    def resolve(self, host, deadline):
        self.resolves.append((host, deadline))
        return self.answers

    def open(self, request):
        self.requests.append(request)
        return self.respond()

    def deployment(self, clock=time.monotonic):
        return ReadSourceDeployment(lambda: self.policy, self.resolve, lambda: self, clock)


def revision(view, **values):
    return ReadSourceRevision(
        view["generation"],
        view["release_sha256"],
        **({"endpoint": view["endpoint"]} | values),
    )


async def prepare(sessions, root, *, approve=True):
    await seed(sessions)
    service, network = PluginReadSources(sessions, root), Network()
    service.deployment = network.deployment()
    await service.save(ID, ReadSourceRevision(0, RELEASE, BASE))
    await service.credential(ID, "source_token", SecretWrite(TOKEN, False), lambda binding: None)
    if approve:
        view, _ = await service.view(ID)
        await service.approve(ID, revision(view), lambda binding: None)
    return service, network


async def bound(service):
    return await service.bind(ID, RELEASE, 0, time.monotonic() + 30, lambda: True)
