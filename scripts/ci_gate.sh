#!/usr/bin/env bash
# Run every job of .github/workflows/ci.yml for one exact commit under act and Docker, and record
# the receipt scripts/hooks/pre-push requires before anything reaches the public remote.
#
#   bash scripts/ci_gate.sh [<rev>]      (default: healthos.githubBranch, else github-main)
#
# The commit is fetched into an empty temporary repository, so uncommitted files and private
# branches cannot influence the run, and it runs as a push to main. A receipt is written only
# when act reports that every job passed. A rerun for the same commit overwrites its receipt.
# CodeQL and the Compose smoke test cannot run under act (no Linux arm64 CodeQL; bind mounts resolve
# on the Docker host, not in the act container); those steps skip themselves and the receipt says so.
# The installer gates (lint, macOS, Windows, Windows PowerShell 5.1, Docker installs) skip
# the same way (no macOS or Windows runner under act; their labels map to the Linux image only so
# that each can announce its skip).
# The workflows job runs on both architectures (verified actionlint and ShellCheck archives).
# Only the blocking Python entry of each matrix runs here, and one job at a time: every test
# shard has its own PostgreSQL service on the same published port of one Docker host. Python 3.13
# is informational on GitHub too; check it alone with --matrix python:3.13.16.
# act differs from GitHub in two ways the shards meet; the gate adapts only the schedule and the
# transport, never what runs. act starts a job's matrix entries side by side (up to
# strategy.max-parallel, 4 by default; --concurrent-jobs limits separate jobs only), so act runs a
# copy of ci.yml with `max-parallel: 1` added to every strategy, and the gate refuses if the copy
# differs in anything else. act's artifact server cannot take upload-artifact v7 or
# download-artifact v8 (an unknown request field, then a refused signature; nektos/act#6022 and
# #6114), so exactly the refs ci.yml pins are replaced by two small local actions that keep each
# artifact in one directory every job container of the run shares: the coverage job reads what
# each shard left, as on GitHub.
# The action cache starts empty on every run: a cache from another run restores tools, such as
# Trivy, into a workspace path that no longer exists, and the job fails for that reason alone.
#
# Exit 0: gate passed. Exit 1: a CI job failed. Exit 2: missing tool or bad revision.
set -euo pipefail

# Same image digest for every run; `act` resolves the architecture from this index.
RUNNER_IMAGE="ghcr.io/catthehacker/ubuntu:act-24.04@sha256:62d572b92f9f32d3427b6d220ad1f9dca9c7b6ffad37d295425037dbff78abaf"

die() {
  echo "ci_gate: $*" >&2
  exit 2
}

cd "$(git rev-parse --show-toplevel)"
repo="$PWD"
rev="${1:-$(git config --get healthos.githubBranch || echo github-main)}"
commit="$(git rev-parse --verify --quiet "$rev^{commit}")" || die "unknown revision: $rev"
tree="$(git rev-parse "$commit^{tree}")"

command -v act >/dev/null || die "act is required (https://nektosact.com)"
command -v docker >/dev/null || die "docker is required"
docker info >/dev/null 2>&1 || die "no running Docker daemon"
: "${DOCKER_HOST:=$(docker context inspect --format '{{.Endpoints.docker.Host}}')}"
export DOCKER_HOST
case "$(docker info --format '{{.Architecture}}')" in
  aarch64 | arm64) architecture=linux/arm64 ;;
  x86_64 | amd64) architecture=linux/amd64 ;;
  *) die "unsupported Docker architecture" ;;
esac

receipts="$(git rev-parse --git-common-dir)/healthos-ci-gate"
remote_url="$(git remote get-url origin 2>/dev/null || echo https://github.com/example/healthos.git)"
work="$(mktemp -d "${TMPDIR:-/tmp}/healthos-ci-gate.XXXXXX")"
trap 'rm -rf "$work"' EXIT

git init -q "$work/tree"
git -C "$work/tree" fetch -q --no-tags "$repo" "$commit:refs/heads/main"
git -C "$work/tree" symbolic-ref HEAD refs/heads/main
git -C "$work/tree" reset -q --hard main
git -C "$work/tree" remote add origin "$remote_url"

workflow="$work/tree/.github/workflows/ci.yml"
sequential="$work/ci-sequential.yml"
awk '{ print } /^    strategy:$/ { print "      max-parallel: 1" }' "$workflow" > "$sequential"
strategies="$(grep -c '^    strategy:$' "$workflow" || :)"
if grep -q 'max-parallel' "$workflow" ||
  [ "$(grep -c '^      max-parallel: 1$' "$sequential" || :)" != "$strategies" ] ||
  ! grep -v '^      max-parallel: 1$' "$sequential" | cmp -s - "$workflow"; then
  die "could not make the sequential copy of ci.yml"
fi

# The artifact actions' stand-ins: the same inputs as far as ci.yml uses them, and the same
# refusals (a missing upload with if-no-files-found: error, an artifact name used twice).
mkdir -p "$work/artifacts" "$work/act-actions/upload" "$work/act-actions/download"
cat > "$work/act-actions/upload/action.yml" <<'ACTION'
name: upload-artifact under make ci-gate
description: Keeps the artifact in the directory every job container of the gate shares.
inputs:
  name:
    required: true
  path:
    required: true
  if-no-files-found:
    default: warn
  retention-days:
    default: ""
runs:
  using: composite
  steps:
    - shell: bash
      env:
        NAME: ${{ inputs.name }}
        SOURCE: ${{ inputs.path }}
        MISSING: ${{ inputs.if-no-files-found }}
      run: |
        target="/healthos-gate-artifacts/$NAME"
        if [ -e "$target" ]; then echo "::error::artifact $NAME exists already"; exit 1; fi
        if [ -z "$(find "$SOURCE" -type f 2>/dev/null | head -n 1)" ]; then
          if [ "$MISSING" = error ]; then echo "::error::no files found at $SOURCE"; exit 1; fi
          echo "::warning::no files found at $SOURCE"
          exit 0
        fi
        mkdir -p "$target"
        if [ -d "$SOURCE" ]; then cp -R "$SOURCE"/. "$target"/; else cp "$SOURCE" "$target"/; fi
        echo "kept artifact $NAME: $(find "$target" -type f | wc -l) files"
ACTION
cat > "$work/act-actions/download/action.yml" <<'ACTION'
name: download-artifact under make ci-gate
description: Copies the matching artifacts, one directory each, as download-artifact does.
inputs:
  pattern:
    default: "*"
  path:
    default: .
runs:
  using: composite
  steps:
    - shell: bash
      env:
        PATTERN: ${{ inputs.pattern }}
        DEST: ${{ inputs.path }}
      run: |
        mkdir -p "$DEST"
        found=0
        for dir in /healthos-gate-artifacts/*/; do
          [ -d "$dir" ] || continue
          name="$(basename "$dir")"
          case "$name" in $PATTERN) ;; *) continue ;; esac
          mkdir -p "$DEST/$name"
          cp -R "$dir". "$DEST/$name"/
          found=$((found + 1))
        done
        echo "downloaded $found artifacts matching $PATTERN"
ACTION
replace=()
while read -r ref; do
  case "$ref" in
    actions/upload-artifact@*) replace+=(--local-repository "$ref=$work/act-actions/upload") ;;
    actions/download-artifact@*) replace+=(--local-repository "$ref=$work/act-actions/download") ;;
  esac
done < <(grep -Eo 'actions/(upload|download)-artifact@[0-9a-f]{40}' "$workflow" | sort -u)

mkdir -p "$receipts"
if [ -f "$receipts/$commit" ]; then
  mv -f "$receipts/$commit" "$receipts/.$commit.previous"
fi
echo "ci_gate: running ci.yml for $commit"
status=0
(
  cd "$work/tree"
  act push -W "$sequential" --concurrent-jobs 1 --matrix python:3.12.16 \
    -P "ubuntu-24.04=$RUNNER_IMAGE" -P "macos-15=$RUNNER_IMAGE" -P "windows-2025=$RUNNER_IMAGE" \
    --container-architecture "$architecture" \
    --container-daemon-socket /var/run/docker.sock \
    --container-options "-v $work/artifacts:/healthos-gate-artifacts" \
    ${replace[@]+"${replace[@]}"} \
    --cache-server-path "$work/actcache" \
    --rm
) || status=$?
if [ "$status" -ne 0 ]; then
  echo "ci_gate: ci.yml failed for $commit; no receipt written" >&2
  exit 1
fi

workflow_id="$(git rev-parse "$commit:.github/workflows/ci.yml")"
act_version="$(act --version)"
pending="$(mktemp "$receipts/.$commit.XXXXXX")"
{
  echo "tree $tree"
  echo "workflow $workflow_id"
  echo "$act_version"
  echo "not-run-under-act codeql smoke installer_lint installer_hosts installer_linux_docker installer_windows_ps51"
} > "$pending"
mv -f "$pending" "$receipts/$commit"
echo "ci_gate: passed; receipt for $commit"
