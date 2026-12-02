"""In-process archive inspection, staging and worker supervision refusals."""

import gzip
import io
import json
import signal
import sys
import tarfile
from dataclasses import replace
from pathlib import PurePosixPath
from types import SimpleNamespace

import pytest
from test_plugin_archives import (
    MANIFEST,
    archive_bytes,
    details,
    local_catalog,
    member,
    preflight,
    release_for,
)

from app.core.plugin_types import DEFAULT_BUDGETS
from app.services.operations import plugin_install
from app.services.operations.plugin_catalog import digest_bytes
from app.services.operations.plugin_install import (
    ArchiveError,
    ArchiveTree,
    archive_result,
    bounded_json,
    extract_tar,
    inflate,
    inspect_archive,
    locked_staging_directory,
    staging_lock,
    verified_archive,
    write_json,
)


def tar_only(*members):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for info, body in members:
            archive.addfile(info, io.BytesIO(body))
    return output.getvalue()


def extract_error(tmp_path, data, budgets=DEFAULT_BUDGETS):
    spool = tmp_path / "spool.tar"
    spool.write_bytes(data)
    with pytest.raises(ArchiveError) as failure:
        extract_tar(spool, tmp_path / "tree", budgets)
    return str(failure.value)


def repository(*extra):
    return tar_only(
        member("repository", kind=tarfile.DIRTYPE),
        member("repository/healthos-plugin.toml", MANIFEST),
        *extra,
    )


def work_with(tmp_path, raw):
    work = tmp_path / "work"
    work.mkdir()
    (work / "archive.gz").write_bytes(raw)
    return work


@pytest.fixture
def small_peak_memory(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        plugin_install.resource, "getrusage", lambda who: SimpleNamespace(ru_maxrss=1024)
    )


def test_in_process_inspection_verifies_manifest_and_renames_tree(tmp_path, small_peak_memory):
    raw = archive_bytes()
    work = work_with(tmp_path, raw)
    proof = inspect_archive(work, release_for(raw), "example.daily")
    assert proof["manifest_digest"] == digest_bytes(MANIFEST)
    assert proof["manifest"]["id"] == "example.daily"
    assert (work / "verified" / "healthos-plugin.toml").read_bytes() == MANIFEST
    assert (work / "verified" / "daily_plugin" / "__init__.py").exists()
    assert not (work / "tree" / "repository").exists()


def test_inspection_refuses_peak_memory_over_worker_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        plugin_install.resource,
        "getrusage",
        lambda who: SimpleNamespace(ru_maxrss=plugin_install.WORKER_MEMORY + 1),
    )
    raw = archive_bytes()
    work = work_with(tmp_path, raw)
    with pytest.raises(ArchiveError, match="^archive_memory_limit$"):
        inspect_archive(work, release_for(raw), "example.daily")
    assert not (work / "verified").exists()


def test_inspection_refuses_compressed_size_before_hashing(tmp_path, monkeypatch):
    raw = archive_bytes()
    monkeypatch.setattr(
        plugin_install, "DEFAULT_BUDGETS", replace(DEFAULT_BUDGETS, code_compressed_bytes=16)
    )
    work = work_with(tmp_path, raw)
    with pytest.raises(ArchiveError, match="^archive_compressed_limit$"):
        inspect_archive(work, release_for(raw), "example.daily")
    assert not (work / "archive.tar").exists()


def test_inspection_refuses_bytes_that_do_not_match_release_digest(tmp_path):
    raw = archive_bytes()
    work = work_with(tmp_path, raw)
    release = release_for(archive_bytes(member("repository/extra.txt", b"x")))
    with pytest.raises(ArchiveError, match="^archive_hash_mismatch$"):
        inspect_archive(work, release, "example.daily")
    assert not (work / "tree").exists()


def test_inspection_reports_unparseable_manifest_without_details(tmp_path):
    raw = archive_bytes(manifest=b"manifest_version = [")
    work = work_with(tmp_path, raw)
    with pytest.raises(ArchiveError, match="^invalid_archive_manifest$") as failure:
        inspect_archive(work, release_for(raw), "example.daily")
    assert failure.value.__suppress_context__
    assert not (work / "verified").exists()


def test_inspection_refuses_manifest_for_another_plugin_id(tmp_path):
    raw = archive_bytes()
    work = work_with(tmp_path, raw)
    with pytest.raises(ArchiveError, match="^invalid_archive_manifest$"):
        inspect_archive(work, release_for(raw), "example.other")


def test_valid_tar_extracts_files_and_explicit_directories(tmp_path):
    spool = tmp_path / "spool.tar"
    spool.write_bytes(
        repository(
            member("repository/docs/", kind=tarfile.DIRTYPE),
            member("repository/docs/guide.md", b"Synthetic guide"),
            member("repository/tool.py", b"print()\n", mode=0o755),
        )
    )
    root = extract_tar(spool, tmp_path / "tree", DEFAULT_BUDGETS)
    assert root == tmp_path / "tree" / "repository"
    assert (root / "docs" / "guide.md").read_bytes() == b"Synthetic guide"
    assert (root / "tool.py").read_bytes() == b"print()\n"


@pytest.mark.parametrize(
    "extra",
    [
        member("repository/link", kind=tarfile.SYMTYPE),
        member("repository/hard", kind=tarfile.LNKTYPE),
        member("repository/fifo", kind=tarfile.FIFOTYPE),
        member("repository/data.bin", b"x", pax={"GNU.sparse.size": "1"}),
        member("repository/data.bin", b"x", pax={"SCHILY.realsize": "1"}),
    ],
    ids=["symlink", "hardlink", "fifo", "gnu-sparse", "schily-sparse"],
)
def test_links_special_files_and_sparse_members_are_refused(tmp_path, extra):
    assert extract_error(tmp_path, repository(extra)) == "unsupported_archive_member"


@pytest.mark.parametrize(
    "extra",
    [
        member("repository/run.txt", b"x", mode=0o755),
        member("repository/__pycache__/cached.txt", b"x"),
        member("repository/native.dylib", b"x"),
        member("repository/libfoo.so.2.1", b"x"),
        member("repository/script.SH", b"x"),
    ],
    ids=["executable-bit", "pycache", "dylib", "versioned-so", "shell"],
)
def test_executable_sidecars_are_refused(tmp_path, extra):
    assert extract_error(tmp_path, repository(extra)) == "executable_sidecar"


@pytest.mark.parametrize(
    "name",
    ["repository/bad\x01name", "repository/" + "n" * 240, "repository/bell\x7f"],
    ids=["control", "long", "delete"],
)
def test_control_characters_and_long_names_are_refused(tmp_path, name):
    assert extract_error(tmp_path, repository(member(name, b"x"))) == "invalid_archive_path"


@pytest.mark.parametrize(
    "data",
    [
        tar_only(member("lonely.txt", b"x")),
        repository(member("other/file.txt", b"x")),
        tar_only(),
    ],
    ids=["root-file", "second-root", "empty"],
)
def test_archive_must_hold_exactly_one_root_directory(tmp_path, data):
    assert extract_error(tmp_path, data) == "archive_root"


@pytest.mark.parametrize(
    "extra",
    [
        (member("repository/Notes.txt", b"a"), member("repository/notes.txt", b"b")),
        (member("repository/notes.txt", b"a"), member("repository/notes.txt", b"b")),
        (member("repository/notes/child.txt", b"a"), member("repository/notes", b"b")),
        (
            member("repository/sub/child.txt", b"a"),
            member("repository/sub/", kind=tarfile.DIRTYPE),
            member("repository/sub/", kind=tarfile.DIRTYPE),
        ),
    ],
    ids=["case-fold", "duplicate", "directory-then-file", "directory-twice"],
)
def test_effective_path_collisions_are_refused(tmp_path, extra):
    assert extract_error(tmp_path, repository(*extra)) == "archive_path_collision"


def test_directory_member_with_payload_size_is_refused(tmp_path):
    tree = ArchiveTree(tmp_path, DEFAULT_BUDGETS)
    info = tarfile.TarInfo("repository/dir")
    info.type, info.size = tarfile.DIRTYPE, 1
    with pytest.raises(ArchiveError, match="^archive_member_size$"):
        tree.copy(None, info, PurePosixPath("repository/dir"))  # type: ignore[arg-type]
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"code_entries": 3}, "archive_entry_limit"),
        ({"code_file_bytes": 4}, "archive_member_size"),
        ({"code_uncompressed_bytes": 8}, "archive_copy_limit"),
    ],
)
def test_extraction_budgets_are_enforced_in_process(tmp_path, changes, code):
    data = repository(member("repository/sub/folder/file.txt", b"payload"))
    assert extract_error(tmp_path, data, replace(DEFAULT_BUDGETS, **changes)) == code


def test_manifest_member_has_its_own_size_ceiling(tmp_path, monkeypatch):
    monkeypatch.setattr(plugin_install, "MANIFEST_BYTES", 8)
    assert extract_error(tmp_path, repository()) == "archive_member_size"


def test_nonzero_bytes_after_tar_end_are_refused(tmp_path):
    data = repository() + b"\x00" * 1024 + b"tail"
    assert extract_error(tmp_path, data) == "invalid_tar_end"


def test_missing_end_padding_is_refused(tmp_path):
    output = io.BytesIO()
    info = tarfile.TarInfo("repository")
    info.type = tarfile.DIRTYPE
    output.write(info.tobuf(tarfile.USTAR_FORMAT))
    output.write(b"\x01" * 1024)
    assert extract_error(tmp_path, output.getvalue()) == "invalid_tar_end"


def test_oversized_extended_header_stops_before_allocation(tmp_path):
    data = repository(member("repository/x.txt", b"x", pax={"comment": "c" * 1_100_000}))
    assert extract_error(tmp_path, data) == "archive_metadata_limit"


def test_tar_input_refuses_unbounded_header_reads(tmp_path):
    path = tmp_path / "raw"
    path.write_bytes(b"x" * 16)
    with plugin_install.TarInput(io.FileIO(path, "r")) as source:
        with pytest.raises(ArchiveError, match="^archive_metadata_limit$"):
            source.read()
        source.headers = False
        assert source.read() == b"x" * 16


def test_truncated_gzip_stream_is_refused():
    raw = archive_bytes()
    with pytest.raises(ArchiveError, match="^truncated_gzip$"):
        inflate(io.BytesIO(raw[: len(raw) // 2]), io.BytesIO(), DEFAULT_BUDGETS)


@pytest.mark.parametrize("tail", [b"x", gzip.compress(b"second member", mtime=0)])
def test_bytes_after_gzip_member_are_refused(tail):
    output = io.BytesIO()
    with pytest.raises(ArchiveError, match="^trailing_gzip_data$"):
        inflate(io.BytesIO(archive_bytes() + tail), output, DEFAULT_BUDGETS)
    assert output.getvalue()


def test_worker_json_over_limit_is_a_message_limit(tmp_path):
    (tmp_path / "result").write_bytes(b'{"error": "archive_root"}')
    with pytest.raises(ArchiveError, match="^archive_worker_message_limit$"):
        bounded_json(tmp_path / "result", 4)
    (tmp_path / "deep").write_bytes(b"[" * 100_000 + b"]" * 100_000)
    with pytest.raises(ArchiveError, match="^archive_worker_failed$"):
        bounded_json(tmp_path / "deep", 300_000)


def test_worker_result_that_is_not_a_regular_file_is_refused(tmp_path):
    (tmp_path / "result").mkdir()
    with pytest.raises(ArchiveError, match="^archive_worker_failed$"):
        bounded_json(tmp_path / "result", 128)


def test_worker_result_writer_stops_at_its_byte_budget(tmp_path):
    with pytest.raises(ArchiveError, match="^archive_worker_message_limit$"):
        write_json(tmp_path / "result", {"error": "x" * 64}, 16)
    write_json(tmp_path / "small", ["ok"], 16)
    assert json.loads((tmp_path / "small").read_bytes()) == ["ok"]


@pytest.mark.parametrize(
    "result",
    [["not", "a", "dict"], {"manifest": {}}, {"manifest": "x", "manifest_digest": "d"}],
    ids=["list", "no-digest", "manifest-not-object"],
)
def test_malformed_worker_proofs_are_refused(tmp_path, result):
    with pytest.raises(ArchiveError, match="^archive_worker_failed$"):
        archive_result(result, tmp_path)


def test_well_formed_worker_proof_points_at_verified_tree(tmp_path):
    verified = archive_result(
        {"manifest": {"id": "example.daily"}, "manifest_digest": "d"}, tmp_path
    )
    assert verified.root == tmp_path / "verified"
    assert verified.manifest == {"id": "example.daily"}
    assert verified.manifest_digest == "d"


class WorkerHarness:
    def __init__(self, monkeypatch, work):
        self.calls = []
        self.monkeypatch = monkeypatch
        monkeypatch.setattr(plugin_install.signal, "signal", lambda *a: self.calls.append("sig"))
        monkeypatch.setattr(
            plugin_install.signal, "pthread_sigmask", lambda *a: self.calls.append("mask")
        )
        monkeypatch.setattr(
            plugin_install.signal, "alarm", lambda s: self.calls.append(("alarm", s))
        )
        monkeypatch.setattr(
            plugin_install,
            "limit_worker_resource",
            lambda kind, ceiling: self.calls.append(("limit", kind, ceiling)),
        )
        monkeypatch.setattr(
            plugin_install,
            "enforce_worker_memory_limit",
            lambda limit: self.calls.append(("memory", limit)),
        )
        monkeypatch.setattr(sys, "argv", ["worker", str(work), "7"])
        self.work = work

    def result(self):
        return json.loads((self.work / "result").read_bytes())


def test_worker_entry_writes_proof_after_installing_limits(
    tmp_path, monkeypatch, small_peak_memory
):
    raw = archive_bytes()
    work = work_with(tmp_path, raw)
    (work / "request").write_text(json.dumps([release_for(raw), "example.daily"]))
    harness = WorkerHarness(monkeypatch, work)
    plugin_install.archive_worker()
    result = harness.result()
    assert result["manifest_digest"] == digest_bytes(MANIFEST)
    assert ("alarm", 7) in harness.calls
    assert ("memory", plugin_install.WORKER_MEMORY) in harness.calls
    assert (
        "limit",
        plugin_install.resource.RLIMIT_FSIZE,
        DEFAULT_BUDGETS.code_uncompressed_bytes,
    ) in harness.calls


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ArchiveError("archive_root"), "archive_root"),
        (MemoryError(), "archive_memory_limit"),
        (OSError("synthetic"), "invalid_archive"),
        (tarfile.ReadError("synthetic"), "invalid_archive"),
    ],
)
def test_worker_entry_maps_inspection_failures_to_codes(tmp_path, monkeypatch, failure, code):
    work = work_with(tmp_path, b"")
    (work / "request").write_text(json.dumps([release_for(b""), "example.daily"]))
    harness = WorkerHarness(monkeypatch, work)

    def fail(*args):
        raise failure

    monkeypatch.setattr(plugin_install, "inspect_archive", fail)
    plugin_install.archive_worker()
    assert harness.result() == {"error": code}


def test_worker_entry_reports_unavailable_memory_ceiling_without_reading(tmp_path, monkeypatch):
    work = work_with(tmp_path, b"")
    harness = WorkerHarness(monkeypatch, work)

    def refuse(limit):
        raise OSError("synthetic denied")

    monkeypatch.setattr(plugin_install, "enforce_worker_memory_limit", refuse)
    plugin_install.archive_worker()
    assert harness.result() == {"error": "archive_memory_limit_unavailable"}


@pytest.mark.parametrize(
    ("soft", "ceiling", "expected"),
    [(None, 30, 30), (10, 30, 10), (50, 30, 30)],
    ids=["unlimited", "lower-soft-kept", "ceiling-applied"],
)
def test_worker_resource_limit_never_raises_existing_soft_limit(
    monkeypatch, soft, ceiling, expected
):
    applied = []
    infinity = plugin_install.resource.RLIM_INFINITY
    monkeypatch.setattr(
        plugin_install.resource,
        "getrlimit",
        lambda kind: (infinity if soft is None else soft, infinity),
    )
    monkeypatch.setattr(
        plugin_install.resource, "setrlimit", lambda kind, limits: applied.append((kind, limits))
    )
    plugin_install.limit_worker_resource(plugin_install.resource.RLIMIT_CPU, ceiling)
    assert applied == [(plugin_install.resource.RLIMIT_CPU, (expected, expected))]


@pytest.mark.parametrize(
    ("outcome", "code"),
    [
        (-signal.SIGALRM, "archive_timeout"),
        (-signal.SIGXCPU, "archive_timeout"),
        (3, "archive_worker_failed"),
        (OSError("synthetic"), "archive_worker_failed"),
    ],
)
def test_supervisor_maps_worker_exit_to_codes(tmp_path, monkeypatch, outcome, code):
    def run(command, **kwargs):
        if isinstance(outcome, BaseException):
            raise outcome
        return plugin_install.subprocess.CompletedProcess(command, outcome)

    monkeypatch.setattr(plugin_install.subprocess, "run", run)
    with staging_lock(tmp_path / "staging") as (lock, work):
        work.mkdir()
        with pytest.raises(ArchiveError) as failure:
            plugin_install.run_archive_worker(
                work, lock, release_for(archive_bytes()), "example.daily"
            )
        assert str(failure.value) == code
        assert json.loads((work / "request").read_bytes())[1] == "example.daily"


def test_staging_root_open_to_others_is_refused(tmp_path):
    root = tmp_path / "staging"
    root.mkdir(mode=0o700)
    root.chmod(0o755)
    with pytest.raises(ArchiveError, match="^unsafe_staging_root$"):
        with locked_staging_directory(root):
            pytest.fail("unsafe staging root was accepted")


def test_staging_lock_readable_by_others_is_refused(tmp_path):
    root = tmp_path / "staging"
    root.mkdir(mode=0o700)
    (root / "inspection.lock").touch()
    (root / "inspection.lock").chmod(0o644)
    with pytest.raises(ArchiveError, match="^unsafe_staging_lock$"):
        with locked_staging_directory(root):
            pytest.fail("unsafe staging lock was accepted")


def test_second_holder_of_staging_lock_is_busy(tmp_path):
    root = tmp_path / "staging"
    with staging_lock(root):
        with pytest.raises(ArchiveError, match="^archive_busy$"):
            with staging_lock(root):
                pytest.fail("two holders shared the staging lock")
    with staging_lock(root) as (_, work):
        assert work == root.absolute() / "inspection"


def test_staging_root_that_is_a_file_is_unavailable(tmp_path):
    root = tmp_path / "staging"
    root.write_bytes(b"")
    with pytest.raises(ArchiveError, match="^staging_unavailable$"):
        with staging_lock(root):
            pytest.fail("file staging root was accepted")


def test_scratch_cleanup_refuses_non_directory_scratch(tmp_path):
    root = tmp_path / "staging"
    with locked_staging_directory(root) as (directory, _, work):
        work.write_bytes(b"not a directory")
        with pytest.raises(ArchiveError, match="^staging_cleanup_failed$"):
            plugin_install.clear_scratch(directory)
        assert work.exists()


def test_scratch_cleanup_refuses_name_that_reappears(tmp_path, monkeypatch):
    root = tmp_path / "staging"
    with locked_staging_directory(root) as (directory, _, work):
        work.mkdir()

        def vanished(*args, **kwargs):
            raise FileNotFoundError

        monkeypatch.setattr(plugin_install.shutil, "rmtree", vanished)
        with pytest.raises(ArchiveError, match="^staging_cleanup_failed$"):
            plugin_install.clear_scratch(directory)
        monkeypatch.undo()
        plugin_install.clear_scratch(directory)
        assert not work.exists()
        plugin_install.clear_scratch(directory)


def test_new_scratch_refuses_existing_inspection(tmp_path):
    root = tmp_path / "staging"
    with locked_staging_directory(root) as (directory, _, work):
        work.mkdir()
        with pytest.raises(ArchiveError, match="^staging_unavailable$"):
            with plugin_install.new_scratch(directory):
                pytest.fail("existing inspection was reused")


def test_scratch_removal_keeps_replacement_directory(tmp_path):
    root = tmp_path / "staging"
    with locked_staging_directory(root) as (directory, _, work):
        with plugin_install.new_scratch(directory) as scratch:
            (work / "nested").mkdir()
            (work / "nested" / "file").write_bytes(b"x")
            (work / "loose").write_bytes(b"x")
            work.rename(root / "moved-aside")
            work.mkdir()
            (work / "replacement").write_bytes(b"keep")
            with pytest.raises(ArchiveError, match="^staging_cleanup_failed$"):
                plugin_install.remove_current_scratch(directory, scratch)
        assert (work / "replacement").read_bytes() == b"keep"
        assert list((root / "moved-aside").iterdir()) == []


async def test_archive_download_failure_reports_unavailable_staging(tmp_path, monkeypatch):
    catalog, release, _ = local_catalog(tmp_path)
    staging = tmp_path / "staging"

    async def broken(*args):
        raise OSError("synthetic write failure")

    monkeypatch.setattr(catalog, "archive", broken)
    with pytest.raises(ArchiveError, match="^staging_unavailable$"):
        async with verified_archive(catalog, release, "example.daily", staging):
            pytest.fail("failed download produced a tree")
    assert not (staging / "inspection").exists()


async def test_details_refuses_manifest_that_changed_after_worker_proof(tmp_path, monkeypatch):
    service, _ = preflight(tmp_path)
    monkeypatch.setattr(
        plugin_install, "read_project_file", lambda root, name, limit: MANIFEST + b"\n"
    )
    with pytest.raises(ArchiveError, match="^archive_manifest_mismatch$"):
        await details(service)
    assert service.previews._previews == {}
