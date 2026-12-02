"""Plugin import requests refused before an import lease: names, media and local files."""

import os
from types import SimpleNamespace

import pytest

from app.core.plugin_operation_errors import IngressError
from app.services.providers import plugin_imports as imports
from app.services.providers.plugin_imports import ImportLease, PluginImports

PLUGIN = "example.importer"


def _code(raised):
    return raised.value.status_code, str(raised.value)


class Host:
    def __init__(self, media_types=("application/zip",)):
        self.item = SimpleNamespace(options={"media_types": media_types, "max_upload_bytes": 1024})
        self.asked = []

    def handler(self, plugin_id, local_id, interface):
        self.asked.append((plugin_id, local_id, interface))
        return SimpleNamespace(dispatch=None), self.item


@pytest.mark.parametrize(
    ("raw", "name"),
    [(b"export.zip", "export.zip"), (b"caf%C3%A9.zip", "café.zip"), (b"a%20b", "a b")],
)
def test_filenames_are_percent_decoded(raw, name):
    assert imports.basename(raw) == name


@pytest.mark.parametrize(
    "raw",
    [b"", b".", b"..", b"a/b", b"a%2Fb", b"a\\b", b"a%00b", b"%zz", b"%FF", b"x" * 766, b"x" * 256],
)
def test_unsafe_filenames_are_refused(raw):
    with pytest.raises(IngressError) as raised:
        imports.basename(raw)
    assert _code(raised) == (400, "invalid_filename")


def test_import_leases_need_a_positive_duration():
    with pytest.raises(ValueError, match="invalid_lease_seconds"):
        PluginImports(Host(), lease_seconds=0)


@pytest.mark.parametrize(
    ("stop_code", "status"), [("import_stalled", 408), ("import_lease_lost", 409)]
)
def test_cancelled_leases_report_why_they_stopped(stop_code, status):
    lease = ImportLease(Host(), PLUGIN, "default", "op", "owner", 60, 10, 10)
    lease.check_cancelled()
    lease.cancelled, lease.stop_code = True, stop_code
    with pytest.raises(IngressError) as raised:
        lease.check_cancelled()
    assert _code(raised) == (status, stop_code)


async def _chunks():
    yield b"PK"


@pytest.mark.parametrize(
    ("headers", "status", "code"),
    [
        ([], 415, "unsupported_media"),
        ([(b"content-type", b"text/plain")], 415, "unsupported_media"),
        (
            [(b"content-type", b"application/zip"), (b"content-type", b"application/zip")],
            415,
            "unsupported_media",
        ),
        (
            [
                (b"content-type", b"application/zip"),
                (b"x-healthos-export-filename", b"a.zip"),
                (b"x-healthos-export-filename", b"b.zip"),
            ],
            400,
            "invalid_filename",
        ),
        (
            [(b"content-type", b"application/zip"), (b"content-length", b"2048")],
            413,
            "body_limit",
        ),
    ],
    ids=["no-type", "other-type", "two-types", "two-names", "too-long"],
)
async def test_uploads_with_wrong_media_names_or_length_are_refused(headers, status, code):
    host = Host()
    with pytest.raises(IngressError) as raised:
        await PluginImports(host).upload(PLUGIN, "archive", headers, _chunks())
    assert _code(raised) == (status, code)
    assert host.asked == [(PLUGIN, "archive", "imports")]


async def test_local_file_of_an_unsupported_type_is_refused(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("synthetic")
    with pytest.raises(IngressError) as raised:
        await PluginImports(Host()).file(PLUGIN, "archive", path)
    assert _code(raised) == (415, "unsupported_media")
    with pytest.raises(IngressError) as raised:
        await PluginImports(Host()).file(PLUGIN, "archive", path, media_type="text/plain")
    assert _code(raised) == (415, "unsupported_media")


async def test_local_import_must_be_a_regular_file(tmp_path):
    pipe = tmp_path / "export.zip"
    os.mkfifo(pipe)
    with pytest.raises(IngressError) as raised:
        await PluginImports(Host()).file(PLUGIN, "archive", pipe)
    assert _code(raised) == (400, "invalid_file")
