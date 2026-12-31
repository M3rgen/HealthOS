"""scripts/release_gate.py: the tag, version, ancestry and CI checks behind release.yml."""

import base64
import hashlib
import json
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from support.release_tags import RELEASE_TAGS

from scripts import release_gate as gate

COMMIT = "a" * 40
OTHER = "b" * 40
PYPROJECT = '[project]\nname = "healthos"\nversion = "1.2.3"\n'


@pytest.mark.parametrize("tag, accepted", RELEASE_TAGS)
def test_release_tag_format(tag, accepted):
    if accepted:
        gate.check_tag(tag, PYPROJECT.replace("1.2.3", tag[1:]))
    else:
        with pytest.raises(gate.GateError, match="interim, N ≥ 1"):
            gate.check_tag(tag, PYPROJECT)


@pytest.mark.parametrize("tag", ["v1.2.4", "v1.2.3.4"])
def test_mismatched_tag_is_refused(tag):
    with pytest.raises(gate.GateError, match="does not match project version"):
        gate.check_tag(tag, PYPROJECT)


def _git_result(returncode, stderr=""):
    return subprocess.CompletedProcess([], returncode, "", stderr)


def test_commit_must_be_on_main():
    gate.check_on_main(COMMIT, lambda *_: _git_result(0))
    with pytest.raises(gate.GateError, match="not on main"):
        gate.check_on_main(COMMIT, lambda *_: _git_result(1, "fatal"))


def run(status="completed", conclusion="success", sha=COMMIT):
    return {
        "status": status,
        "conclusion": conclusion,
        "event": "push",
        "head_branch": "main",
        "head_sha": sha,
        "html_url": "https://example.invalid/run/1",
        "url": "https://example.invalid/api/run/1",
    }


def fake_github(runs, jobs=None):
    jobs = [{"name": "summary", "conclusion": "success"}] if jobs is None else jobs

    def fetch(url, token):
        assert token == "synthetic-token"
        if url.endswith("/jobs?per_page=100"):
            return {"jobs": jobs}
        assert "head_sha=" + COMMIT in url
        assert "event=push" in url and "branch=main" in url
        assert "/actions/workflows/ci.yml/runs" in url
        return {"workflow_runs": runs}

    return fetch


def require(runs, jobs=None, now=lambda: 0.0, sleeps=None):
    sleeps = [] if sleeps is None else sleeps
    return gate.require_green_ci(
        api="https://example.invalid",
        repository="owner/repo",
        commit=COMMIT,
        token="synthetic-token",
        fetch=fake_github(runs, jobs),
        now=now,
        sleep=sleeps.append,
    )


def test_green_ci_passes_only_with_a_successful_summary_job():
    assert require([run()]) == "https://example.invalid/run/1"
    # A successful workflow whose summary job did not run or failed is not a green release.
    for jobs in (
        [],
        [{"name": "summary", "conclusion": "skipped"}],
        [{"name": "verify", "conclusion": "success"}],
    ):
        with pytest.raises(gate.GateError, match="did not succeed"):
            require([run()], jobs=jobs)


def test_failed_cancelled_or_foreign_runs_are_refused():
    for conclusion in ("failure", "cancelled", "timed_out", "skipped"):
        with pytest.raises(gate.GateError, match="did not succeed"):
            require([run(conclusion=conclusion)])
    # A run for another commit must not satisfy this commit's gate even if the API returns it.
    clock = iter([0.0, 1e9])
    with pytest.raises(gate.GateError, match="no successful CI run"):
        require([run(sha=OTHER)], now=lambda: next(clock))


@pytest.mark.parametrize(
    "change", [{"event": "pull_request"}, {"head_branch": "candidate"}, {"head_branch": None}]
)
def test_foreign_event_or_branch_cannot_satisfy_the_query(change):
    clock = iter([0.0, 1e9])
    with pytest.raises(gate.GateError, match="no successful CI run"):
        require([run() | change], now=lambda: next(clock))


def test_pending_ci_is_awaited_and_never_passes_on_deadline():
    sleeps = []
    clock = iter([0.0, 1.0, 1e9])
    with pytest.raises(gate.GateError, match="no successful CI run"):
        require(
            [run(status="in_progress", conclusion=None)], now=lambda: next(clock), sleeps=sleeps
        )
    assert sleeps == [gate.POLL_SECONDS]


def test_pending_then_green_passes():
    sequence = iter([[run(status="in_progress", conclusion=None)], [run()]])
    jobs = [{"name": "summary", "conclusion": "success"}]

    def fetch(url, token):
        if url.endswith("/jobs?per_page=100"):
            return {"jobs": jobs}
        return {"workflow_runs": next(sequence)}

    url = gate.require_green_ci(
        api="https://example.invalid",
        repository="owner/repo",
        commit=COMMIT,
        token="synthetic-token",
        fetch=fetch,
        now=lambda: 0.0,
        sleep=lambda _: None,
    )
    assert url.endswith("/run/1")


def test_no_run_yet_does_not_pass():
    clock = iter([0.0, 1.0, 1e9])
    with pytest.raises(gate.GateError, match="no successful CI run"):
        require([], now=lambda: next(clock))


def test_fetch_json_over_real_http(local_sockets):
    seen = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - http.server API
            seen["auth"] = self.headers.get("Authorization")
            seen["path"] = self.path
            body = json.dumps({"workflow_runs": []}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/runs"
        assert gate.fetch_json(url, "synthetic-token") == {"workflow_runs": []}
    finally:
        server.shutdown()
        server.server_close()
    assert seen == {"auth": "Bearer synthetic-token", "path": "/runs"}


def test_main_preflight_reports_refusal(tmp_path, monkeypatch, capsys):
    (tmp_path / "pyproject.toml").write_text(PYPROJECT)
    monkeypatch.chdir(tmp_path)
    assert gate.main(["preflight", "--tag", "v9.9.9", "--commit", COMMIT]) == 1
    assert "does not match project version" in capsys.readouterr().err


def test_main_ci_refuses_when_no_run_exists(monkeypatch, capsys):
    monkeypatch.setenv("GH_REPO", "owner/repo")
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    monkeypatch.setenv("RELEASE_CI_WAIT_SECONDS", "0")
    monkeypatch.setattr(gate, "fetch_json", lambda url, token: {"workflow_runs": []})
    assert gate.main(["ci", "--commit", COMMIT]) == 1
    assert "no successful CI run" in capsys.readouterr().err


def test_green_ci_run_exposes_the_run_id_for_the_smoke_manifest_download(
    monkeypatch, tmp_path, capsys
):
    jobs = [{"name": "summary", "conclusion": "success"}]

    def fetch(url, token):
        if url.endswith("/jobs?per_page=100"):
            return {"jobs": jobs}
        return {"workflow_runs": [run() | {"id": 987654}]}

    monkeypatch.setattr(gate, "fetch_json", fetch)
    output = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GH_REPO", "owner/repo")
    assert gate.main(["ci", "--commit", COMMIT]) == 0
    assert output.read_text() == "run_id=987654\n"


# A synthetic ed25519 public key blob: type string and 32 key bytes, not a real key.
KEY_BLOB = b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20" + bytes(range(32))


def notes_tree(tmp_path, body="Short summary.\n\n## Highlights\n\n- One thing.\n"):
    (tmp_path / "docs/release-notes").mkdir(parents=True)
    if body is not None:
        (tmp_path / "docs/release-notes/v1.2.3.md").write_text(body, encoding="utf-8")
    (tmp_path / "install.sh").write_bytes(b"#!/bin/sh\necho synthetic\n")
    (tmp_path / "install.ps1").write_bytes(b"Write-Output synthetic\r\n")
    (tmp_path / "deploy").mkdir()
    key = base64.b64encode(KEY_BLOB).decode()
    (tmp_path / "deploy/release-signers").write_text(
        f'# comment\nhealthos-release namespaces="git" ssh-ed25519 {key}\n', encoding="utf-8"
    )
    return tmp_path


def test_offline_inputs_match_the_commit_and_require_a_dated_heading(tmp_path, monkeypatch):
    root = notes_tree(tmp_path)
    monkeypatch.chdir(root)
    (root / "scripts").mkdir()
    (root / "scripts/release_gate.py").write_text("# synthetic\n")
    (root / "pyproject.toml").write_text(PYPROJECT)
    changelog = root / "CHANGELOG.md"
    changelog.write_text("## [1.2.3] - 2026-10-12\n")
    files = (path for path in root.rglob("*") if path.is_file())
    blobs = {path.relative_to(root).as_posix(): path.read_bytes() for path in files}

    def show(argv, capture_output):
        assert capture_output and argv[:2] == ["git", "show"]
        assert argv[2].startswith(COMMIT + ":")
        return subprocess.CompletedProcess(argv, 0, stdout=blobs[argv[2].split(":", 1)[1]])

    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: COMMIT)
    monkeypatch.setattr(subprocess, "run", show)
    assert gate.main(["inputs"]) == 0
    changelog.write_text("## [1.2.3] - Unreleased\n")
    with pytest.raises(gate.GateError, match="different from HEAD"):
        gate.check_inputs()
    blobs["CHANGELOG.md"] = changelog.read_bytes()
    with pytest.raises(gate.GateError, match="dated changelog"):
        gate.check_inputs()


def test_signer_fingerprint_matches_the_openssh_format():
    key = base64.b64encode(KEY_BLOB).decode()
    expected = base64.b64encode(hashlib.sha256(KEY_BLOB).digest()).decode().rstrip("=")
    line = f'healthos-release namespaces="git" ssh-ed25519 {key}'
    assert gate.signer_fingerprint(line) == f"SHA256:{expected}"
    with pytest.raises(gate.GateError, match="without a public key"):
        gate.signer_fingerprint('healthos-release namespaces="git"')


def test_release_notes_append_what_the_tagged_tree_says(tmp_path):
    root = notes_tree(tmp_path)
    notes = gate.release_notes("v1.2.3", COMMIT, root)
    assert notes.startswith(
        "Short summary.\n\n## Highlights\n\n- One thing.\n\n## Verify this release\n"
    )
    for name in ("install.sh", "install.ps1"):
        digest = hashlib.sha256((root / name).read_bytes()).hexdigest()
        assert f"| `{name}` | `{digest}` |" in notes
    assert f"Commit: `{COMMIT}`" in notes
    fingerprint = gate.signer_fingerprint(
        (root / "deploy/release-signers").read_text().splitlines()[1]
    )
    assert f"Release signing key: `{fingerprint}`" in notes
    assert notes.endswith("\n") and not notes.endswith("\n\n")


@pytest.mark.parametrize(
    ("body", "message"), [(None, "no release notes for v1.2.3"), (" \n\n", "is empty")]
)
def test_missing_or_empty_release_notes_refuse_the_release(tmp_path, body, message):
    root = notes_tree(tmp_path, body)
    with pytest.raises(gate.GateError, match=message):
        gate.release_notes("v1.2.3", COMMIT, root)


def test_main_notes_writes_the_file_or_refuses(tmp_path, monkeypatch, capsys):
    root = notes_tree(tmp_path)
    monkeypatch.chdir(root)
    assert gate.main(["notes", "--tag", "v1.2.3", "--commit", COMMIT, "--output", "out.md"]) == 0
    assert (root / "out.md").read_text(encoding="utf-8") == gate.release_notes(
        "v1.2.3", COMMIT, root
    )
    assert gate.main(["notes", "--tag", "v1.2.4", "--commit", COMMIT, "--output", "other.md"]) == 1
    assert "no release notes for v1.2.4" in capsys.readouterr().err
    assert not (root / "other.md").exists()
