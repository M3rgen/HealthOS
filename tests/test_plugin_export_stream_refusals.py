"""Export selections and download streams fail with fixed, value-free codes."""

import pytest

from app.core.plugin_dispatch_errors import WorkerUnavailable
from app.core.plugin_sdk import Download
from app.core.plugin_wire import WorkerCode
from app.services.operations.plugin_export import (
    ExportError,
    ExportLimits,
    ExportStream,
    filters,
    open_attachment,
    selection,
)

BASE = {"start_date": "2026-11-01", "end_date": "2026-11-02", "timezone": "UTC"}


@pytest.mark.parametrize(
    "value",
    ["steps", ["x"] * 129, ["-leading"], [7], ["steps", "steps"]],
    ids=["text", "too-many", "pattern", "type", "duplicate"],
)
def test_filters_are_bounded_unique_names(value):
    with pytest.raises(ExportError, match="^invalid_selection$"):
        filters(value)


@pytest.mark.parametrize(
    "value",
    [
        [],
        {**BASE, "unknown": 1},
        {"start_date": "2026-11-01", "end_date": "2026-11-02"},
        {**BASE, "start_date": 20261101},
        {**BASE, "start_date": "2026-11-1"},
        {**BASE, "end_date": "2026-10-31"},
        {**BASE, "timezone": "Not/AZone"},
        {**BASE, "metrics": "steps"},
    ],
    ids=[
        "not-mapping",
        "unknown",
        "missing",
        "number",
        "short-date",
        "reversed",
        "zone",
        "metrics",
    ],
)
def test_export_selection_refuses_ambiguous_ranges(value):
    with pytest.raises(ExportError, match="^invalid_selection$"):
        selection(value)


def test_export_selection_normalizes_filters_to_tuples():
    assert selection({**BASE, "metrics": ["steps"]}) == {
        **BASE,
        "metrics": ("steps",),
        "sources": (),
    }


@pytest.mark.parametrize(("total", "chunk"), [(10, 0), (10, 11)])
def test_export_limits_require_positive_chunks_within_total(total, chunk):
    with pytest.raises(ValueError, match="invalid_export_limits"):
        ExportLimits(total_bytes=total, chunk_bytes=chunk)


async def read_all(stream):
    chunks = []
    try:
        async for chunk in stream:
            chunks.append(chunk)
    finally:
        await stream.close()
    return chunks


async def generator(*items, error=None):
    for item in items:
        yield item
    if error is not None:
        raise error


async def test_stream_splits_bytes_and_stops_after_close():
    stream = ExportStream(b"abcdefg", ExportLimits(16, 3), lambda: True)
    assert await read_all(stream) == [b"abc", b"def", b"g"]
    with pytest.raises(StopAsyncIteration):
        await anext(stream)


@pytest.mark.parametrize(
    ("body", "limits", "current", "code"),
    [
        (generator(b"a", b""), ExportLimits(16, 4), lambda: True, "invalid_download"),
        (generator(b"a", "text"), ExportLimits(16, 4), lambda: True, "invalid_download"),
        (generator(b"abcd", b"efgh"), ExportLimits(6, 4), lambda: True, "export_limit"),
        (b"abc", ExportLimits(16, 4), lambda: False, "invalid_download"),
        (
            generator(b"a", error=RuntimeError("private")),
            ExportLimits(16, 4),
            lambda: True,
            "export_failed",
        ),
        (
            generator(b"a", error=ExportError("private")),
            ExportLimits(16, 4),
            lambda: True,
            "export_failed",
        ),
    ],
    ids=["empty-chunk", "text-chunk", "limit", "withdrawn", "callback-error", "unknown-code"],
)
async def test_stream_failures_have_fixed_codes(body, limits, current, code):
    stream = ExportStream(body, limits, current)
    with pytest.raises(ExportError, match=f"^{code}$") as failure:
        await read_all(stream)
    assert "private" not in str(failure.value)


async def test_stream_withdrawn_between_chunk_slices_is_unavailable():
    states = iter([True, True, False])
    stream = ExportStream(b"abcdef", ExportLimits(16, 3), lambda: next(states))
    with pytest.raises(ExportError, match="^export_unavailable$"):
        await read_all(stream)


@pytest.mark.parametrize(("worker", "expected"), [(True, WorkerUnavailable), (False, ExportError)])
async def test_worker_failures_pass_through_only_for_worker_dispatch(worker, expected):
    failure = WorkerUnavailable(WorkerCode.CRASHED)
    stream = ExportStream(
        generator(b"a", error=failure), ExportLimits(16, 4), lambda: True, worker=worker
    )
    with pytest.raises(expected):
        await read_all(stream)


class ClosingBody:
    def __init__(self, error):
        self.error = error

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration

    async def aclose(self):
        raise self.error


@pytest.mark.parametrize(
    ("error", "worker", "expected"),
    [
        (WorkerUnavailable(WorkerCode.CRASHED), True, WorkerUnavailable),
        (WorkerUnavailable(WorkerCode.CRASHED), False, ExportError),
        (RuntimeError("private"), False, ExportError),
    ],
)
async def test_body_close_failures_are_reported(error, worker, expected):
    stream = ExportStream(ClosingBody(error), ExportLimits(16, 4), lambda: True, worker=worker)
    with pytest.raises(expected):
        await stream.close()


@pytest.mark.parametrize(
    "download",
    [
        Download(b"x", media_type="text plain", filename="summary.txt"),
        Download(b"x", media_type="text/plain", filename="../summary.txt"),
        Download(b"x", media_type="text/plain", filename=""),
    ],
    ids=["media", "filename", "empty-filename"],
)
async def test_attachment_metadata_must_be_safe(download):
    with pytest.raises(ExportError, match="^invalid_download$"):
        async with open_attachment(download, ExportLimits(16, 4), lambda: True):
            pytest.fail("unsafe attachment opened")


async def test_attachment_headers_prevent_caching_and_sniffing():
    download = Download(b"payload", media_type="text/plain", filename="summary.txt")
    async with open_attachment(download, ExportLimits(16, 4), lambda: True) as attachment:
        assert attachment.headers == {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": 'attachment; filename="summary.txt"',
        }
        assert [chunk async for chunk in attachment.body] == [b"payl", b"oad"]
