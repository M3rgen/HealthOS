#!/usr/bin/env python3
"""Gate a release tag: format, project version, main ancestry and CI on that exact commit.

  release_gate.py inputs                                  # offline, before tagging: files at HEAD
  release_gate.py preflight --tag vX.Y.Z[.N] --commit <sha> # needs a clone with origin/main
  release_gate.py ci --commit <sha>                       # needs GH_TOKEN and GH_REPO
  release_gate.py notes --tag vX.Y.Z[.N] --commit <sha> --output <file>

Standard library only: it runs before any dependency is installed.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

TAG = re.compile(r"v(?P<version>(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(\.[1-9]\d*)?)")
WORKFLOW = "ci.yml"
REQUIRED_JOB = "summary"
WAIT_SECONDS = 100 * 60
POLL_SECONDS = 30.0
NOTES_DIR = "docs/release-notes"
INSTALLERS = ("install.sh", "install.ps1")
SIGNERS = "deploy/release-signers"
KEY_TYPE = re.compile(r"(ssh|ecdsa|sk)-[a-z0-9@.-]+")

Fetch = Callable[[str, str], dict[str, Any]]


class GateError(Exception):
    """The release must not proceed; the message says why."""


def check_tag(tag: str, pyproject: str) -> None:
    """Accept a target or interim release tag whose version is the project's own version."""
    match = TAG.fullmatch(tag)
    if match is None:
        raise GateError(
            f"release tag {tag!r} is not vMAJOR.MINOR.PATCH or "
            "vMAJOR.MINOR.PATCH.N (interim, N ≥ 1)"
        )
    version = tomllib.loads(pyproject)["project"]["version"]
    if match["version"] != version:
        raise GateError(f"tag {tag} does not match project version {version}")


def check_on_main(commit: str, git: Callable[..., subprocess.CompletedProcess[str]]) -> None:
    result = git("merge-base", "--is-ancestor", commit, "origin/main")
    if result.returncode != 0:
        raise GateError(f"commit {commit} is not on main: {result.stderr.strip()}")


def fetch_json(url: str, token: str) -> dict[str, Any]:
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, headers=headers)  # noqa: S310 - fixed https API
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
        return json.load(response)


def summary_passed(run: dict[str, Any], token: str, fetch: Fetch) -> bool:
    jobs = fetch(f"{run['url']}/jobs?per_page=100", token)["jobs"]
    return any(j["name"] == REQUIRED_JOB and j["conclusion"] == "success" for j in jobs)


def green_ci_run(
    *,
    api: str,
    repository: str,
    commit: str,
    token: str,
    fetch: Fetch = fetch_json,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    wait_seconds: float = WAIT_SECONDS,
) -> dict[str, Any]:
    """Return a successful ci.yml push run on main for ``commit``; never pass without one."""
    query = urllib.parse.urlencode(
        {"head_sha": commit, "event": "push", "branch": "main", "per_page": 100}
    )
    url = f"{api}/repos/{repository}/actions/workflows/{WORKFLOW}/runs?{query}"
    deadline = now() + wait_seconds
    while True:
        runs = [
            run
            for run in fetch(url, token)["workflow_runs"]
            if run["head_sha"] == commit
            and run.get("event") == "push"
            and run.get("head_branch") == "main"
        ]
        for run in runs:
            if (
                run["status"] == "completed"
                and run["conclusion"] == "success"
                and summary_passed(run, token, fetch)
            ):
                return run
        pending = [run for run in runs if run["status"] != "completed"]
        if runs and not pending:
            details = ", ".join(f"{run['html_url']}: {run['conclusion']}" for run in runs)
            raise GateError(f"CI did not succeed for {commit}: {details}")
        if now() >= deadline:
            raise GateError(f"no successful CI run for {commit} within {wait_seconds:.0f} s")
        sleep(POLL_SECONDS)


def require_green_ci(**arguments: Any) -> str:
    """Return the URL of the green run; see ``green_ci_run``."""
    return green_ci_run(**arguments)["html_url"]


def signer_fingerprint(line: str) -> str:
    """OpenSSH SHA256 fingerprint of one allowed-signers line (``ssh-keygen -l`` format)."""
    fields = line.split()
    for index, field in enumerate(fields[:-1]):
        if KEY_TYPE.fullmatch(field):
            blob = base64.b64decode(fields[index + 1], validate=True)
            digest = base64.b64encode(hashlib.sha256(blob).digest()).decode("ascii")
            return "SHA256:" + digest.rstrip("=")
    raise GateError(f"{SIGNERS} has a line without a public key")


def release_notes(tag: str, commit: str, root: Path) -> str:
    """The tagged tree's hand-written notes plus what the reader needs to verify the release.

    Digests, commit ID and signing key fingerprint come from the tagged tree itself, so nobody
    copies them by hand. A missing or empty notes file refuses the release.
    """
    name = f"{NOTES_DIR}/{tag}.md"
    try:
        body = (root / name).read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise GateError(f"no release notes for {tag}: commit {name} before tagging") from None
    if not body:
        raise GateError(f"{name} is empty")
    lines = [body, "", "## Verify this release", ""]
    installers = [path for path in INSTALLERS if (root / path).is_file()]
    if installers:
        lines += ["| File | SHA-256 |", "|---|---|"]
        lines += [
            f"| `{path}` | `{hashlib.sha256((root / path).read_bytes()).hexdigest()}` |"
            for path in installers
        ]
        lines.append("")
    lines.append(f"Commit: `{commit}`")
    if (root / SIGNERS).is_file():
        keys = [
            signer_fingerprint(line)
            for line in (root / SIGNERS).read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        if keys:
            listed = ", ".join(f"`{key}`" for key in keys)
            lines += ["", f"Release signing key: {listed} (`{SIGNERS}`)."]
    return "\n".join(lines) + "\n"


def check_inputs() -> None:
    """Check release files at HEAD without writing a note or contacting a remote."""
    project = Path("pyproject.toml").read_text(encoding="utf-8")
    tag = "v" + tomllib.loads(project)["project"]["version"]
    check_tag(tag, project)
    commit = subprocess.check_output(["git", "rev-parse", "--verify", "HEAD"], text=True).strip()
    release_notes(tag, commit, Path())
    paths = [
        "pyproject.toml",
        "CHANGELOG.md",
        "scripts/release_gate.py",
        f"{NOTES_DIR}/{tag}.md",
        *INSTALLERS,
        SIGNERS,
    ]
    for name in paths:
        result = subprocess.run(["git", "show", f"{commit}:{name}"], capture_output=True)
        path = Path(name)
        if result.returncode or not path.is_file() or path.read_bytes() != result.stdout:
            raise GateError(f"{name} missing or different from HEAD")
    changelog = Path("CHANGELOG.md").read_text(encoding="utf-8")
    heading = next((line for line in changelog.splitlines() if line.startswith("## ")), "")
    prefix = f"## [{tag[1:]}] - "
    if not re.fullmatch(re.escape(prefix) + r"[0-9]{4}-[0-9]{2}-[0-9]{2}", heading):
        raise GateError(f"expected a dated changelog heading for {tag}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("inputs", help="check the current release files offline against HEAD")
    preflight = commands.add_parser("preflight")
    preflight.add_argument("--tag", required=True)
    preflight.add_argument("--commit", required=True)
    ci = commands.add_parser("ci")
    ci.add_argument("--commit", required=True)
    notes = commands.add_parser("notes")
    notes.add_argument("--tag", required=True)
    notes.add_argument("--commit", required=True)
    notes.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "inputs":
            check_inputs()
            print("Release inputs match HEAD")
        elif args.command == "preflight":
            check_tag(args.tag, Path("pyproject.toml").read_text(encoding="utf-8"))
            check_on_main(
                args.commit,
                lambda *a: subprocess.run(["git", *a], capture_output=True, text=True, check=False),
            )
            print(f"release preflight passed: {args.tag} at {args.commit}")
        elif args.command == "notes":
            args.output.write_text(release_notes(args.tag, args.commit, Path()), encoding="utf-8")
            print(f"release notes for {args.tag} written to {args.output}")
        else:
            run = green_ci_run(
                api=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                repository=os.environ["GH_REPO"],
                commit=args.commit,
                token=os.environ.get("GH_TOKEN", ""),
                fetch=fetch_json,
                wait_seconds=float(os.environ.get("RELEASE_CI_WAIT_SECONDS", WAIT_SECONDS)),
            )
            print(f"CI gate passed: {run['html_url']}")
            if output := os.environ.get("GITHUB_OUTPUT"):
                # release.yml downloads this run's record of the smoke-tested image.
                with open(output, "a", encoding="utf-8") as stream:
                    print(f"run_id={run['id']}", file=stream)
    except GateError as error:
        print(f"release gate refused: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
