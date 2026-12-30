# Development

Run commands from the repository root unless indicated otherwise. Python dependencies are locked with `uv`; frontend dependencies use `npm ci`.

## Native setup

Install Python 3.12 or 3.13, uv 0.13.12, PostgreSQL, and Node.js 26. Copy `.env.example` to `.env` and configure a private development database:

```dotenv
DATABASE_URL=postgresql+asyncpg://YOUR_USER:YOUR_URL_ENCODED_PASSWORD@127.0.0.1:5432/YOUR_DATABASE
```

Replace placeholders locally. Keep the development database separate from your real archive.

```sh
uv sync --frozen --extra dev
uv run --frozen --extra dev alembic upgrade head
```

Build the frontend:

```sh
cd frontend
npm ci
npm run build
cd ..
```

Start the application:

```sh
uv run --frozen --extra dev uvicorn app.main:app --reload --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
```

For frontend hot reload, run `npm run dev` from `frontend` while the backend is running. Vite proxies API requests to the local backend. Google credentials are optional for development; most tests create synthetic records in an in-memory database.

See [local UI authentication](UI_AUTH.md) for tokenless loopback access, Secure cookies and explicit proxy trust.

## Validation

`make verify` runs lint, format check, `scripts/verify_configuration.py`, the unit suite (pytest, parallel) and `pyright app`, in that order, and stops at the first failure. It needs no database or network. Everything CI runs:

| Command | What it runs |
| --- | --- |
| `make verify` | `ruff check`, `ruff format --check`, `scripts/verify_configuration.py`, `pytest -q -n auto`, `pyright app` |
| `make test` | The unit suite alone (`pytest -q -n auto`); `pytest -q -p no:xdist` runs it in one process |
| `make coverage` | Unit suite with line and branch coverage of `app/`; fails below `fail_under` (92.6, `pyproject.toml`) |
| `make coverage-security` | `coverage`, plus a 90 % floor on the authentication, credential, login and webhook-verification modules |
| `make test-postgres DATABASE_URL=postgresql+asyncpg://...` | `tests/integration`, then the whole unit suite against a migrated PostgreSQL (`HEALTHOS_TEST_BACKEND=postgres`). Needs a disposable server and a role with `CREATEDB`; fails, does not skip, without `DATABASE_URL`. Tests that describe SQLite itself are named in `tests/support/pg_backend.py`. `make test-postgres-integration` and `make test-postgres-unit` run one part each |
| `make test-clock` | Unit suite at eleven clock settings that break date arithmetic and on non-UTC hosts (`tests/support/clock_matrix.sh`; slow). `time-machine` is not a project dependency: each run installs it into a temporary directory, so it needs network or a populated `uv` cache |
| `make test-clock-preflight` | Under a minute: proves only that the clock harness can shift time and zone. Runs on every change in the `verify` job, so a broken harness fails a blocking job instead of the weekly `clock.yml` |
| `make compose-smoke` | `scripts/verify_compose.py`: builds and drills the production Compose file in its own temporary project and removes only that project. Under Colima, run it from a directory inside your home folder; elsewhere it stops at once with an error naming the path |
| `make test-backup-unit` | `scripts/verify_backup_unit.sh`: the shipped `healthos-backup.service` under real systemd, against a disposable PostgreSQL, with the ownership the deployment guide leaves behind. Needs systemd as PID 1, passwordless `sudo`, Docker with Compose, `python3`, `age` and `age-keygen` (on macOS, a running Colima VM). Exit 2 means this host cannot run it |
| `make test-browser` | `cd frontend && npm run test:browser`: type check, unit, build-budget and Playwright checks. Run `uv sync --frozen` at the repository root first. The browser policy check serves the built dashboard and Umay socket with the application runtime and synthetic data. |
| `make test-e2e` | `tests/e2e/run_journey.py`: the core dashboard journey. Builds the frontend into `app/static`, seeds a synthetic months-long archive, starts the real app in production mode and drives Chromium through login, the panel, a measurement written through the API and a reload, under the one-screen rule, then reads the value back from PostgreSQL. Needs `DATABASE_URL=postgresql+asyncpg://user:password@127.0.0.1/...` to a disposable local server whose role can create databases; the URL must carry a password (a local `trust` server accepts any) and a non-local host is refused. Also needs `npm ci` in `frontend` and Playwright's Chromium. It creates and drops only its own database and never reads `.env`. Fails, does not skip, without `DATABASE_URL` |
| `uv run --frozen --extra dev python tests/e2e/plugin_journey.py` | The managed plugin journey builds an isolated Compose stack with its own catalog, PostgreSQL and restricted app role. Playwright exercises install, restart, import and removal across browser tabs. |
| `uv run --frozen --extra dev python tests/support/plugin_deployment_probe.py --integrated` | Checks the composed receiver behind local TLS during grant and revocation, then the Compose restart adapter. Requires disposable PostgreSQL via `DATABASE_URL`, Docker, Caddy and cloudflared. |
| `make test-order [SEED=n]` | The unit suite in a random order (`tests/support/shuffled_order.py`); prints the seed, and `SEED=` repeats a run. `clock.yml` runs it weekly |
| `cd frontend && npm run lint` | ESLint (`no-unsanitized`) and the `checkJs` type check |
| `uv lock --check` | The lock matches `pyproject.toml` (separate from `make verify`; CI runs it) |

Every test has a 60-second timeout (`pytest-timeout`, `pyproject.toml`), so a hang fails instead of stalling the run. Tests that need a real loopback listener use the `local_sockets` fixture: it skips only where the environment refuses `bind`, and with `CI` set or `HEALTHOS_REQUIRE_SOCKETS=1` a refused bind fails. PostgreSQL tests skip unless `DATABASE_URL` points at PostgreSQL (each creates and drops its own `healthos_it_*` database); `HEALTHOS_REQUIRE_POSTGRES=1` turns the skip into a failure. The backup round-trip test also needs PostgreSQL client tools: `HEALTHOS_PG_DOCKER` names a container on the same server, or `HEALTHOS_PG_BIN` a directory of binaries; without either it skips, and `HEALTHOS_REQUIRE_PG_CLIENT=1` makes that a failure (CI sets it).

**Limits checked in tests and lint:** ESLint keeps frontend functions to 60 lines and complexity 10 (at most 5 parameters; files to 400 lines; lines to 180); `frontend/tsconfig.json` is fully `strict`, and `npm run lint` (and `npm run test:browser`) also run `frontend/scripts/check-strict.mjs`, a `tsc --strict` ratchet that allows no file more errors than `frontend/strict-baseline.json`; that baseline is empty, so no file may have a strict-mode error. Pyright `standard` mode on `app/`; Ruff `C901` complexity at most 16 (`max-complexity`, `pyproject.toml`); `tests/test_function_budgets.py` keeps every production function under 150 lines with at most two over 100; `tests/test_import_cycles.py` and `tests/test_private_imports.py` guard the import graph and the number of imports of private names. Split code rather than raising a limit.

Browser checks in `tests/browser` use Playwright's bundled Chromium (`cd frontend && npx playwright install chromium` once) and answer every backend route with synthetic fixtures. `npm run test:browser` builds the frontend into `frontend/.test-output/dist`, serves it with `vite preview` on a free port, runs each check and prints pass/fail/skip; `-- --dev` uses the Vite dev server instead, `-- --only job-csrf,appearance` runs a subset, and `HEALTHOS_TEST_URL=<url>` targets a server you started (a single check also runs as `HEALTHOS_TEST_URL=<url> node tests/browser/<name>.cjs`; default `http://127.0.0.1:5174`). The harness points the Vite proxy at a stub that answers 503, so a running backend and its archive are never reached. `HEALTHOS_TEST_THEME=<id>` runs a check under that theme instead of the default one. `HEALTHOS_TEST_ENGINE=webkit` or `firefox` runs it in that engine (`npx playwright install webkit firefox` once); every browser on an iPhone is WebKit. After a change to how themes are put on the page or switched off, run `plain-look`, `standing-notices`, `theme-boot`, `theme-journey` and `theme-installed` in all three; other checks may use what only Chromium has. Screenshots go to `frontend/.test-output/` (gitignored). `umay-chat.cjs` replaces the chat socket in the page; set `UMAY_BASE_URL` to run it against the app served by the backend instead, and it is skipped when nothing answers there. Never use a real archive for public screenshots. Validate desktop and mobile dimensions after interface changes: the main document must not scroll, and long content must remain reachable inside its panel.

**Fixture contract.** The browser checks trust the hand-written `frontend/preview/fixtures.cjs`, so `tests/test_preview_fixture_contract.py` (part of `make verify`; needs Node) runs the real FastAPI routes over a synthetic archive and compares each response with the fixture served for that route. A new field in a real response fails until someone decides: add it to the fixture, or, if the interface does not read it, to `NOT_IN_FIXTURE` (or `NOT_IN_FIXTURE_PREFIXES`) in that test, whose companion test fails if `frontend/src` does read a listed field.

### Known limit of the test engine

The unit suite runs on SQLite (the test engine) and needs a SQLite before 3.54.0. From 3.54.0 SQLite refuses a statement once expanding its common table expressions has opened about a thousand cursors (each reference to a CTE is a copy), with "VIEWs and/or subqueries nested too deep"; 3.55 replaced that with a cap on expansions ("too many CTEs"). Several archive ownership and plugin admission statements expand far beyond that, so about a hundred tests fail for the engine's reason. PostgreSQL, the production database, plans a CTE used more than once once and has no such limit. Python builds carry their own SQLite: python-build-standalone from 20261201 on, which `uv` installs for 3.12.16 since December 2026, holds 3.54.1, while the pinned builds hold 3.53.1. `tests/support/sqlite_engine.py` checks the version before any test runs (`tests/conftest.py`, and a step in every CI job that runs a suite) and names the way out:

```sh
UV_PYTHON_DOWNLOADS_JSON_URL=.github/python-builds.json uv python install --reinstall 3.12.16
rm -rf .venv && uv sync --frozen --extra dev
```

`.github/python-builds.json` lists 3.12.16 (build 20261026) and 3.13.16 (build 20261013) for Linux and macOS (x86_64 and arm64) and Windows (x86_64), each by URL and SHA-256; `uv` refuses an archive whose checksum differs. Every CI job that runs pytest uses them: it sets `UV_PYTHON_PREFERENCE=only-managed`, installs with `--reinstall` and keeps `setup-uv`'s `cache-python` off, so no cached or preinstalled interpreter takes the pinned one's place. The limit goes away when the statements are made flatter; until then, do not move the pin to a newer build.

## Continuous integration and releases

The public GitHub snapshot includes the application, migrations, the installers, deterministic dependency locks, automated tests and CI. Google access and available records vary by project and account.

`.github/workflows/ci.yml` runs on pull requests and on pushes to `main`. Its eighteen gates: `verify` (lock, the test engine's SQLite, `make test-clock-preflight`, lint, migrations and `alembic check`, configuration policy, Pyright, Compose model); the test suites in shards, `unit` (the unit suite on SQLite with coverage, `make coverage-shard`), `postgres_integration` (`make test-postgres-integration`) and `postgres_unit` (`make test-postgres-unit`), each shard with the PostgreSQL 17 service and keeping its coverage data and manifest as an artifact; and `coverage` (`make ci-coverage-report`: it refuses unless the shards of every suite are complete and disjoint, then enforces `fail_under` and the security-module floor on the SQLite shards together, as `make coverage-security` does, and both again on SQLite and PostgreSQL combined). Each of these five runs for Python 3.12.16, the gate, and 3.13.16, informational. The other gates: `bridge_boundary` (scripted CLI subprocess and JSON-RPC boundary), `installer`, `installer_lint` (ShellCheck and PSScriptAnalyzer), `installer_hosts` (macOS and Windows tests), `installer_linux_docker` (trial, full mode without Google, real encrypted backup), `installer_windows_ps51` (PowerShell 5.1 parsing and dry runs), `browser` (ESLint, Vite build with budgets, browser checks), `e2e` (`make test-e2e` against a PostgreSQL 17 service), `security` (pip-audit over locked runtime dependencies, `npm audit --omit=dev --audit-level=high`, image build and a reproducible second build, Trivy HIGH/CRITICAL fixable), `workflows` (actionlint 1.7.12 and ShellCheck 0.11.0, both verified by SHA-256), `secrets` (Gitleaks over all history), `codeql` (Python and JavaScript; `.github/scripts/codeql_gate.py` fails on severity 7.0 or above and error level, and upload alone never fails a job) and `smoke` (`make compose-smoke`, a real backup and restore, the image's file tree kept as the `smoke-image-manifest` artifact for `release.yml`, and `make test-backup-unit`). `summary` passes only when all eighteen pass; `tests/test_ci_gates.py` fails if a gate is removed or switched off. A finding judged acceptable goes in `.github/codeql-exceptions.json` with a reason; every entry is a maintainer decision.

**Shards.** A hosted runner (four vCPUs) needs hours for the suites in one job, beyond its limits, so `unit`, `postgres_integration` and `postgres_unit` run as 4, 4 and 6 jobs per Python entry. `scripts/ci_shards.py` plans them: after every other selection (`-m`, the PostgreSQL backend's SQLite-only tests) the collected tests are grouped by file, so a file's tests always share a process and its fixtures, and the files go, longest first, to the least loaded shard by the measured seconds in `tests/support/shard_durations.json` (a file without a measurement weighs its test count times a per-test fallback). The plan depends only on the collection and that table, so every shard and xdist worker computes the same one, and a new test file lands in exactly one shard. `HEALTHOS_TEST_SHARD=<suite>:<index>` selects a shard (`tests/support/shards.py`; for example `HEALTHOS_TEST_SHARD=sqlite:2 make coverage-shard` repeats one locally) and is removed from the environment once read, so a pytest a test starts runs whole. Each shard leaves a manifest; the `coverage` job's `python3 scripts/ci_shards.py verify` fails unless every suite's shards 1 to N are present, saw the same collection, do not overlap and together hold every collected test, before any floor is judged. A shard enforces no floor of its own (`--cov-fail-under=0`, a part cannot meet one); `tests/test_ci_gates.py` allows that only in `make coverage-shard` and the shard steps and requires the combined floors. To rebalance, download a run's `shard-*` artifacts into one directory and run `python3 scripts/ci_shards.py durations <directory> --source "<run>"`.

Scheduled workflows re-check code that has not changed: `audit.yml` runs the same dependency and image audits daily (06:17 UTC), `clock.yml` runs the unit suite at eleven clock settings weekly, one job per setting (`CLOCK_SETTING`), and in a random order in a job of its own (Mondays 05:41 UTC, `tests/support/clock_matrix.sh`), and `codeql.yml` re-scans weekly (Mondays 04:23 UTC). CI and the shipped image both pin Python 3.12.16; the pinned `uv` 0.13.12 supports installing that exact patch, and every job that runs a test suite installs it, and 3.13.16, from the builds named by SHA-256 in `.github/python-builds.json` (see Known limit of the test engine). `make compose-smoke` is what exercises the image itself.

`npm audit` has two levels. The gate, in `ci.yml` and `audit.yml`, is `npm audit --omit=dev --audit-level=high`: the runtime dependencies that ship to the browser. The full tree, build tooling included, runs in `audit.yml` alone and fails that scheduled audit on a high or critical advisory. The build tooling is not in the image, but Vite builds the bundle that ships, so an advisory in its tree can still reach users. A previous audit found six advisories, two high, in Vite's tree and none in the production tree; the Vite upgrade to 8.3.8 closed the two high ones (see the [changelog](../CHANGELOG.md)).

`THIRD_PARTY_LICENSES.md` holds the licence texts of every library in the browser build. After any change to `frontend/package-lock.json`, run `npm ci` in `frontend` and `python3 scripts/third_party_licenses.py` (`--check` only compares) and commit the result; `tests/test_third_party_licenses.py` (part of `make verify`) fails while the file and the lockfile disagree. The Vite build copies the file next to `index.html` (`frontend/third-party-licenses.js`), so it ships in `app/static` and in the image; the minified bundles keep no licence comments of their own. A package whose npm tarball has no licence text gets a verbatim upstream copy in `frontend/licenses/`.

This publication guard is only for the maintainer clone that publishes `github-main` to GitHub.
Install and update it with `make hooks`, always in this one way: from an up-to-date worktree of
the private `dev` branch, where `<private>` is the name of the private remote.

```sh
git fetch <private> refs/heads/dev:refs/remotes/<private>/dev &&
test "$(git rev-parse HEAD)" = "$(git rev-parse --verify 'refs/remotes/<private>/dev^{commit}')" &&
git config --local healthos.hookSource refs/remotes/<private>/dev &&
make hooks &&
git hook list pre-push
```

The equality check stops when that worktree must be updated first, and `make hooks` itself
refuses a worktree whose `HEAD` is not the commit `healthos.hookSource` names. Do not run
`make hooks` from an older checkout to install or update the shared copy: an older Makefile
cannot know the current rules. `make hooks` sets this clone's `core.hooksPath` to
`scripts/hooks`, replacing any existing hook path, and installs the shared copy described under
**Old worktrees and the shared copy** below; publish only after it succeeded. The list must
show `healthos-guard` and then `hook from hookdir`. The hook lets a push to GitHub through only
for `github-main:main` or a release tag `vMAJOR.MINOR.PATCH` or `vMAJOR.MINOR.PATCH.N` (interim, N ≥ 1) that matches the project version and is on
`github-main`, or the snapshot candidate `github-main:snapshot/vVERSION`, a branch named after the
project version of the pushed commit. The `main` ruleset refuses a commit without a passing hosted
`summary` check, so the snapshot goes up as the candidate first, a pull request from it to `main`
runs `ci.yml`, and the same commit is then pushed as `github-main:main` (a fast-forward; the
merge button would create a different commit). A merged candidate may be deleted with
`git push origin :snapshot/vVERSION`. All three pushes need a receipt from `make ci-gate` (runs `.github/workflows/ci.yml` for that
exact commit under `act` and Docker) and require `gitleaks git` to pass for the outgoing range; a
new remote branch or tag scans the entire reachable history. Last, each needs the protected
builder's signed snapshot receipt for the pushed commit and for every commit it brings that the
receiver does not have (see **Snapshot receipts** below). Install Gitleaks locally before
publishing; 8.30.1, the version CI uses, is known to work, and a scanner that reports an unknown
flag must be upgraded.
The hook decides by the address Git pushes to (after `url.*.insteadOf`, `url.*.pushInsteadOf`
and `remote.*.pushurl`). Recognised GitHub addresses get the publication checks under any remote
name, including direct HTTPS, SSH and helper-prefixed spellings. A private mirror can use any
name, including `origin`, when its exact push address is listed in this repository. Read each
address with `git remote get-url --push --all <name>` and list it with
`git config --local --add healthos.privatePushUrl <address>` (repeatable). Global, system and
command-line configuration cannot add entries. A value containing control characters is ignored
with a warning. A push to an unknown target or a listed remote with `remote.<name>.receivepack`
set is refused.

Listing never exempts a recognised GitHub address. For a listed SSH target the hook runs the
SSH command Git selected for this push via `GIT_SSH_COMMAND`, `core.sshCommand` (from any
configuration the push reads, `git -c` and `GIT_CONFIG_*` included) or the default `ssh` with
`-G -o BatchMode=yes` and the push's user, host and port. The lookup uses Python 3 to enforce a
ten-second deadline and a 64 KiB output limit. An SSH configuration that reports a GitHub hostname triggers the
publication checks. A failed or inconclusive lookup, a timeout, a `GIT_SSH` wrapper, or a
resolved `ProxyCommand` or `ProxyJump` other than `none` causes refusal. The private SSH
exemption requires a direct connection.

The hook reads and validates the ref lines Git supplies before any other helper runs. With
updates to GitHub, it queries the exact push address once with `git ls-remote`, terminal prompts
disabled and SSH in batch mode. The hook refuses a failed listing, a listing that exceeds the
15-second deadline or 1 MiB output limit, and pushes from shallow repositories. It treats locally
available objects from the receiver's branch and tag listing and Git's remote-side old IDs as
published. It checks availability without lazy fetching. Shared public ancestors are excluded
from the outgoing history.

Private history includes every local branch except `github-main` and all remote-tracking refs
outside remotes with a GitHub push address. The hook refuses outgoing commits reachable from
any of those private refs and reports their count. The name of one ref that reaches them never
goes to the terminal: it is written to a new owner-only file in
`<git-common-dir>/healthos-pre-push-diagnostics/`, which the refusal names.
A successful GitHub check with no private refs reports on stderr that it skipped ancestry.
The comparison depends on the private history available locally.

**Old worktrees and the shared copy**

`core.hooksPath` is relative, so each worktree runs `scripts/hooks/pre-push` from its own
checkout, and a worktree at an older revision would run that revision's rules (before the
address check, only a remote called `origin` was checked). `make hooks` therefore also installs
a shared copy in the common Git directory (`git rev-parse --git-common-dir`) and registers it in
the clone's `.git/config` as the configured hook `healthos-guard`
(`hook.healthos-guard.event = pre-push`). Every worktree of the clone shares that directory and
configuration, so a Git that runs configured hooks (2.54 or later; see below) runs the shared
copy before the worktree's own hook, and such a push passes only if both allow it. The shared
copy applies every check itself, so in an up-to-date
worktree a GitHub push is checked twice (two receiver listings, and every scan, a release tag's
annotation scan included, runs twice). In an old worktree the shared rules always apply; its own
older hook can add a refusal, never remove one. The hook decides from Git objects and
configuration; it reads the checkout's hook file only to compare it for a notice.

- **Source.** The installer reads the hook, `.gitleaks.toml` and `.gitleaksignore` from one
  reviewed commit, never from worktree files: the commit that the repository-local key
  `healthos.hookSource` names, on the maintainer's clone the remote-tracking ref of the private
  `dev` branch, and only from a worktree at exactly that commit. Only a first install into a
  clone with neither a shared copy nor its registration may use the checked-out `HEAD` when the
  key is unset; afterwards `make hooks` refuses until the key is set. A lane checkout therefore
  cannot replace the shared copy.
- **Contents.** Each install writes a new `healthos-hooks/version.*` directory with the hook,
  the scanner configuration and ignore file (Gitleaks's defaults and an empty ignore file when
  that commit has none), the snapshot receipt verifier `github_snapshot_receipt.py` and the
  source commit, then publishes it by renaming one pointer file,
  `healthos-hooks/current`. A lock directory, `healthos-hooks/lock`, keeps a second installer
  out. The shared copy passes its own scanner configuration and ignore file to both the history
  and the annotation scans and runs the scanner in its version directory, naming the pushing
  repository with `GIT_DIR`, so a `.gitleaksignore` in the pushing checkout is never read. A
  worktree's own hook keeps scanning with the checkout's files.
- **Registration.** The configured command finds the common Git directory when Git runs it and
  calls the current version with `--shared` before Git's two arguments, so moving or renaming
  the clone keeps it working. Shared mode needs exactly those three arguments; a remote may be
  called `--shared`. A missing, empty or dangling pointer, or a version without an executable
  hook, refuses every push and runs no other file.
- **New clone, or a clone after this change lands:** run the procedure above once, also in a
  clone that ran the earlier installer. `make hooks` needs a Git with configured hooks (2.54 or
  later) and refuses otherwise before changing anything. Every client that pushes from the
  clone, including an IDE or an agent with its own Git, needs that too: an older Git runs only
  the worktree's hook. If the source ref is missing or still names an older commit, fetch or
  correct it and repeat; publish nothing until `make hooks` has succeeded.
- **Existing old worktrees:** nothing to do in them. The `make hooks` of an old checkout only
  sets `core.hooksPath` again and leaves the shared copy and its registration in place.
- **A newer hook:** once its commit is on the private `dev` branch, repeat the procedure above
  in the updated `dev` worktree (from another worktree, `git -C <dev worktree> ...`). Content
  identical to the installed copy changes nothing, not even the recorded revision. A different
  copy is installed only from a source commit that contains the recorded one, so moving the ref
  back cannot downgrade it. Until then the shared copy notes on stderr when a checkout's hook
  differs from it.
- **Recovery.** If `make hooks` was killed and left a lock, once no installer is running, remove
  it with `rmdir "$(git rev-parse --path-format=absolute --git-common-dir)/healthos-hooks/lock"`
  and repeat the procedure. `make hooks` refuses an inconsistent
  installation (a registration without a store, a missing, empty or dangling pointer, a version
  without an executable hook, or unexpected files in the store) instead of starting over. To
  recover or deliberately replace the copy, wait until no installer is running and prepare the
  up-to-date private `dev` worktree as in the install procedure above, stopping before `make hooks`.
  Run this block from that worktree. Pushes are refused in every worktree until the repair is verified.

  ```sh
  (
    set -e
    common_dir="$(git rev-parse --path-format=absolute --git-common-dir)"
    store="$common_dir/healthos-hooks"
    deny='echo "pre-push: the shared hook is being repaired" >&2; exit 1;'
    git config --local --replace-all hook.healthos-repair.command "$deny"
    git config --local --replace-all hook.healthos-repair.enabled true
    git config --local --replace-all hook.healthos-repair.event pre-push
    hooks="$(git hook list pre-push)"
    printf '%s\n' "$hooks" | grep -qx healthos-repair
    if [ -e "$store" ] || [ -L "$store" ]; then
      aside="$(mktemp -d "$store.aside.XXXXXX")"
      mv "$store" "$aside/"
    fi
    if git config --local --get-regexp '^hook\.healthos-guard\.' >/dev/null; then
      git config --local --remove-section hook.healthos-guard
    elif [ "$?" -ne 1 ]; then
      exit 1
    fi
    make hooks
    hooks="$(git hook list pre-push)"
    printf '%s\n' "$hooks" | grep -qx healthos-guard
    git config --local --remove-section hook.healthos-repair
  )
  ```
- **No `make hooks`:** no HealthOS hook runs (a global hook or template of your own may). A
  clone that ran only the earlier `make hooks`, which set `core.hooksPath` alone, runs each
  worktree's own hook as before.

Rejected designs: `core.hooksPath` pointing at a dispatcher in the common Git directory works
with any Git, but the `make hooks` of an old checkout resets it to `scripts/hooks` and reopens
the gap. A minimum-version marker cannot be checked by a hook that predates it, so refusing old
hooks still needs a hook outside the checkout. Installing from the checkout that runs
`make hooks`, or copying a newer hook automatically when one runs, would let an unmerged
branch replace the shared copy for every worktree. Letting the shared copy step aside for an
identical checked-out file would hand its veto to a path that a checkout can change before Git
runs it.

**What the ancestry check cannot see**

- A rebase, squash, cherry-pick or fresh root can create a commit with no private ancestor.
  A fresh root carrying the complete private tree passes the ancestry check, a matching CI
  receipt and a clean Gitleaks result; the hook now refuses it because no snapshot receipt names
  that commit (**Snapshot receipts** below).
- Commits reachable only from a publication branch and from no private ref look like new public
  work to the ancestry check. This can happen when work is committed directly on the publication
  branch while every private ref is older. The content checks and the receipt check still apply.
- Git can omit ref lines for implicit deletions during `git push --mirror`. The receiver must
  enforce rules that prevent deletion of the published `main` branch and release tags.

The other publication checks cover the following.

- **CI receipt** — The per-commit receipt must record the Git tree ID of the pushed branch tip
  or the commit named by the tag.
- **Secret scan** — Gitleaks scans a branch update from the GitHub base to the new tip. A new
  branch or release tag scans all reachable commit history. The hook also scans every
  annotated tag object's text in the release tag chain.
- **Forbidden patterns and excluded paths** — The snapshot script checks the prepared tree's
  paths and contents against the configured patterns or built-in defaults. It removes
  `healthos.githubExclude` paths before overrides, then drops `docs/runbooks/` and
  `docs/BRANCHES.md`, and finally inspects the finished tree: an `--override` that brings back an
  excluded path stops the snapshot (exit 1). The hook does not repeat those checks; the snapshot
  receipt records that they passed for exactly the pushed commit.
- **Release tags** — The source and destination tag must match. The tag must be new, use the
  release version format, and match the tagged commit's project version. The commit must be
  on `github-main` and carry nonempty release notes if its tree has the release-notes directory.

Only the snapshot receipt says that `scripts/github_snapshot.sh` produced the commit after its
audits. The hook applies the same checks to `git push --dry-run`, which leaves the remote refs
unchanged.

**Snapshot receipts**

A content scanner does not recognise a health value inside a test file, and the ancestry check
cannot see a private tree under a new commit ID. So the hook finally asks for evidence that only
the protected snapshot builder can produce: a receipt signed with a key the publishing clone
cannot use, naming one exact commit.

- **The published history.** A commit pushed to GitHub is a snapshot whose parent, if any, is
  the previously published snapshot, never a commit of the private history; only the first
  snapshot of a new public history (`--initial-root`) has no parent. Each later snapshot has
  exactly one parent, the snapshot before it; the receipt signs that parent list.
- **What the builder signs.** A real (not `--dry-run`) build of `scripts/github_snapshot.sh`
  runs every audit first: excluded paths in the final tree after overrides, Alembic heads (or a
  positively absent `migrations/versions`), the message and source trace, forbidden patterns,
  data files and their reviewed allowances, locations, `gitleaks dir`, and references to excluded
  files (pass, or `waived-by-builder-option` with `--allow-references`). Gitleaks runs with the
  `.gitleaks.toml` and `.gitleaksignore` of the builder's own installation, never with the
  candidate's (the candidate's root `.gitleaksignore` is scanned under another name). A failed
  audit, a failed search and a dry run or no-op issue nothing.
  `scripts/github_snapshot_receipt.py issue` then creates the commit itself with
  `git commit-tree`, reads the stored object back, and signs only if its tree, parent and message
  are the audited ones. The receipt holds the commit, tree and parent IDs, the eight audit
  results, the policy revision, the builder release digest (the four builder scripts and the
  two scanner policy files of the installation that ran), the scanner version and the signing
  key's fingerprint; never a path, pattern, setting or finding. It is written owner-only and
  atomically, without replacing an existing record, to
  `<git-common-dir>/healthos-snapshot-audit/v1/<object format>/<commit>.json` before the
  branch moves under a builder lock and an expected-parent check. Temporary merge commits get no
  receipt. `--initial-root` creates the first, parentless snapshot of a new public history on a
  snapshot branch that does not exist yet. Every configuration value the builder reads, in the
  shell and in its checker (exclusions, extensions, identity, forbidden patterns, the data
  limit and extensions), is read completely or the build stops: a read that fails after partial
  output, a cut-off last value or a value with control characters all stop it. Two tree paths that one file system
  stores as one file (letters that differ only in case, Unicode normalisation) stop it before
  anything is scanned; Gitleaks then scans a directory proven to hold every tree path as its own
  file with the tree's content.
- **What each program prints.** Each of the four programs (the builder with its checker, the
  hook, the receipt tool and the transfer script) refuses only through one function, which prints
  one line per refusal from a fixed table in that program,
  `<program>: refused: <code>: <text>[; <state>]…[ [details: healthos-…-diagnostics/<file>]]`,
  where the text is fixed apart from a count or a position and each `<state>` is a fixed phrase
  from the program's own `STATES` table. This holds for the failures the programs handle: a
  refusal they detect and an unexpected error. The builder, the receipt tool and the transfer
  script also turn SIGINT, SIGTERM or SIGHUP into the refusal `interrupted` once their traps or
  handlers are set, and ignore further signals once they are committed to a refusal; the hook
  has no `interrupted` code (a signal ends its checks as a refusal). A signal that arrives before
  the traps or handlers are set, or SIGKILL, can end a program with no line at all; Git still
  pushes nothing when the hook exits non-zero.
  Everything a child program writes (Git, Gitleaks, `ssh`, the checker, the verifier) is
  captured as bytes, never passed through, until success; only the standard output a step needs
  is decoded, strictly (undecodable output refuses that step). A failure to clean up (the builder
  lock, the work folder, a half-staged file, a temporary record file) never replaces the reason
  or the status: it goes to the diagnostic file. `tests/test_snapshot_refusals.py` derives from
  each program's source every code it can raise and every place that writes to the terminal
  (Bash redirections to the terminal descriptors; in Python every `print()`, `sys.stdout`,
  `sys.stderr` and write to descriptor 1 or 2), requires the codes to match the table, stderr
  writes to lie in the one refusal function and other writes in the success report, and drives
  every entry,
  requiring the exact line, the exact status, the exact count or position, and no sentinel on
  either stream. The sentinel sits in these inputs: arguments and override paths, ref and branch
  names, remote addresses, commit messages, tree paths and file contents, receipt-record fields
  and record file names, one unknown environment variable, and the output of Git (stderr on every
  call, through a wrapper), Gitleaks, `ssh` and the receipt tool. Other inputs (the configured
  exclusions, the author identity, the trust directory's path) are not driven with it. That is
  what is established: the listed refusals, in the tested runs.
  - *What a state phrase means.* A program says something about state only after reading it back
    at the moment it refuses, never because an earlier step did not report success. Branches are
    read only as the exact raw ref `refs/heads/<name>` (the builder's, the transfer script's and
    the hook's tag check's one read: absence proven by `git show-ref --exists`; the ID and the
    symbolic target taken together from one exact-name `for-each-ref` row, so they describe one
    moment; a symbolic ref to a missing target, which lists no row, recognised by
    `git symbolic-ref`). The result is absent, present with the ID it holds (whether or not that
    object is available), symbolic, or unreadable. No name is resolved, so a tag or another ref
    named like the branch never stands in for it, and a symbolic branch (an unborn one too) is
    refused before anything moves. Writes use `update-ref --no-deref` with the expected old ID,
    creating a branch only where it was proven absent. The builder never moves a branch that is
    checked out in a worktree: such a build is refused (`branch-checked-out`) before any receipt
    is issued; switch that worktree to another branch first. Nor one that Git reserves for an
    operation in progress although no worktree has it checked out (`branch-in-use`): a rebase
    whose head-name (merge or apply backend) or pending update-refs name it, or a bisect started
    from it, in the main worktree or a linked one; finish or abort the operation first. Neither
    program trusts an inventory for this: `git worktree list --porcelain` exits 0 while leaving
    out a worktree whose admin record cannot be read, or listing it without its branch. Both run
    one scan (the same code in the builder's checker and in the transfer script) over every admin
    record themselves, the common directory and every entry under its `worktrees/`, names
    starting with a dot included, and require positive evidence from each: a HEAD that Git reads
    for that record (which also covers reftable) as a valid `refs/heads/` name or as the ID of an
    object that exists and is a commit (a tree, a missing object or a symbolic target elsewhere,
    such as `refs/tags/`, is refused), a readable `gitdir` record for each linked one, and
    in-progress state made of real directories and regular files (a link or another type is
    refused, and a lookup error is never taken for absence). State files are read as Git reads
    them: UTF-8, CRLF, CR or LF line ends, each line trimmed of space, tab, CR and LF only, as Git
    trims it (a Unicode space such as U+00A0 is part of a name), and no line may hold VT, FF or
    0x1c-0x1f, which Git neither trims nor accepts; `head-name` and `BISECT_START` must hold
    exactly one name and `update-refs` whole records of a ref and two IDs. Anything missing,
    unreadable, undecodable or ambiguous is `worktree-state-unreadable`. Branch
    names are compared case-insensitively and by Unicode normalisation form: on a
    case-insensitive volume the files backend stores `GITHUB-MAIN` and `github-main` as one
    loose ref, so a worktree on either spelling holds the branch. The same rule applies on
    reftable, where the two are distinct refs; there it only refuses more. A phrase saying the branch holds the
    ID it started from is its value now, not proof that it never moved in between; an ID the run
    did not write is called "another ID", since an ID alone does not say what object it names.
  - *Exclusive use of the clone.* Git offers no lock that other Git commands honour across
    separate commands, on either ref backend: the files backend locks one ref for one update, the
    reftable backend its table list for one transaction. And `update-ref --no-deref` checks the
    old ID, not that the ref is direct: a symbolic ref made just before the write and resolving to
    the expected ID is replaced by a direct ref (its target never moves). So a build needs the
    builder clone, and each transfer step its clone, to itself: no other process (another
    terminal, an editor, a scheduled job) may change refs, symbolic refs or worktree checkouts
    there until it ends. The builder lock serialises builds only. A change by another writer is
    reported from what is read back, never prevented; the read-back after the move is the final
    word, and the receipts are checked again by the hook before any push.
    - builder, from the moment it takes its lock: the snapshot branch against the ID it started
      from and the commit it made (`holds the ID this build started from`, `holds the ID of the
      commit this build made`, `holds another ID, one this build did not write`, `does not
      exist`, `is a symbolic ref`, `could not be read`), and the receipt ledger's files against
      their metadata when the lock was taken (names, inodes, sizes and times: `unchanged`,
      `metadata changed`, or `could not be read`; metadata only, not contents); before the lock it
      states nothing;
    - transfer `receive`, from the moment it read `github-main`: `holds the ID it held when this
      transfer started`, `holds the ID of the transferred tip`, `holds another ID, one this
      transfer did not write`, `does not exist`, `is a symbolic ref`, or `could not be read`;
      `stage`, from the moment it found the directory empty: `nothing staged`, `still holds
      files`, or `could not be read`;
    - receipt tool `import` and `issue`, from the moment they start storing: the store's entries
      (name, inode, size, time; metadata only, not contents) against their state then:
      `unchanged`, `metadata changed`, or `could not be read`;
    - the hook states nothing about the push: it cannot observe it, and Git does not push when
      the hook refuses.
  - *Builder, success* (a real build, a dry run or "nothing to do"): only at the end, its review
    on stdout: `merged: extension <n> @ <short id>` or `not merged (--no-extensions): extension
    <n>`, `excluded: <path>` for each configured exclusion found, `override: <path> from <rev>`
    (the operator's own arguments), the commit message, `diff <source> -> snapshot:` with
    `git diff --stat` (which names the excluded files too), then `dry run: tree <id>`, `<branch>
    already has this tree; nothing to do`, or `snapshot receipt: <commit>` and
    `<branch> -> <short id>`; on stderr, notes such as a count of absent exclusions and a waived
    reference count. Successful output therefore still names private paths, by design. "Nothing
    to do" is said only after reading the exact branch again (a real run under the lock), and a
    branch that moved meanwhile is refused. The move counts as done when the branch read back is
    the new commit; if the review of a finished run (a real build, a dry run or "nothing to do")
    cannot be printed, or a signal arrives after a done move, the builder exits 3 and prints no
    refusal.
  - *Builder, refusal*: nothing on stdout; on stderr one line `github_snapshot: refused: …`. An
    unguarded failure is the `unexpected-failure` line.
  - *Hook*: on approval, only its fixed notices (the skipped-ancestry note, the shared-copy note,
    ignored private-list values); on refusal, one `pre-push: refused: …` line (Git adds its own
    `error: failed to push some refs`).
  - *Receipt tool*: one line per commit without a valid receipt, by its position (`commit 2`),
    then the count, or one line for any other refusal; records by position (`record 1`). It never
    prints a commit ID or a file name in a refusal. `import` prints `stored:` or `present:` per
    record and, with `--tip`, `complete: …`; the builder's `issue` step prints the new commit's
    ID to the builder script.
  - *Transfer script*: one refusal line with the state it read back. The move counts as done only
    when `update-ref` succeeded and `github-main` read back is the tip; any other result is
    `update-unconfirmed` with the state read back, which exits 1 even when `github-main` holds
    the tip. Only after a done move does it print the import's lines and the new tip; if that
    report fails (or a signal arrives) it exits 3 without claiming anything, and so does `stage`
    when everything was staged but its report cannot be printed.

  The details a refusal leaves out go to owner-only files in the common Git directory, named in
  the refusal: `healthos-snapshot-diagnostics/` (builder), `healthos-pre-push-diagnostics/`
  (hook), `healthos-receipt-diagnostics/` (receipt tool), `healthos-transfer-diagnostics/`
  (transfer script), folders 0700, files 0600. Writing them
  is best effort and can be partial: a folder with another owner or mode, a full disk or an
  interruption leaves the detail missing or cut short, never the refusal. They are local metadata
  like the rest of the common Git directory, which must stay outside every tracked tree and be
  reachable by this account only; check its effective access during setup (step 2).
- **What the hook requires.** After every other check, for the batch: each pushed branch tip and
  release tag, peeled by the verifier itself from the raw IDs Git sends, and every commit
  reachable from them minus what the receiver's listing and Git's old IDs already cover (one
  full-parent walk, no lazy fetch, no replacement objects, no commit-graph, a shallow or grafted
  repository refused, each commit object re-hashed against its ID). Private, tracking and
  proposed refs never exempt a commit. Each needs a record that is a regular file, decodes as
  canonical JSON, carries a valid signature by an enrolled key over exactly its payload, an
  enrolled policy revision, an enrolled builder release, the complete audit roster with accepted
  outcomes, and the same commit, tree and parents as the object itself. One failure refuses the
  whole push and counts the commits without a valid receipt, each with a short reason; which
  commits they are goes to the receipt tool's diagnostic file. A new tag on an older commit without a
  receipt is refused. A candidate deletion needs nothing.
- **Trust.** The verifier reads the enrolled policy only from the directory that the
  repository-local `healthos.snapshotTrustDir` names: `allowed_signers` (lines
  `snapshot-builder namespaces="healthos-snapshot-audit-v1" ssh-ed25519 <key>`, nothing else),
  `policies` (one revision per line) and `builders` (one accepted builder release digest per
  line, `sha256:<64 hex digits>`). The directory, its files and every directory above them must
  belong to another account than the one pushing and be writable by no one else, judged against
  the account actually running the check; no environment variable or setting changes that. A
  directory of one's own named in that setting is therefore refused. A sticky shared folder such
  as `/tmp` is accepted only above the trust directory. A receipt cannot name its own trust
  anchor. Signatures are checked by `/usr/bin/ssh-keygen` only, which must belong to root
  (OpenSSH with `-Y verify`; tested with 10.5), and the protected `allowed_signers` file is
  passed to it directly; the verdict needs its exit status 0 and its exact `Good "…" signature
  for snapshot-builder with ED25519 key <fingerprint>` line.
- **Refusal by default, approval by one line.** The hook's first command is a trap that turns
  every exit into status 1. Its entry point runs the checks as a child, under a supervisor, and
  exits 0 only when the supervisor hands back one approval line for this push. The supervisor
  reads Git's ref list itself, hashes it (the batch digest) and approves only when the checked
  run exited 0 and wrote, on its own descriptor, exactly `healthos-pre-push-approved <digest>`,
  which only the receipt verifier writes, after every required commit had a valid receipt, or
  `healthos-pre-push-exempt <reason> <digest>` for one of the three exemptions listed in
  `HOOK_EXEMPT`: a listed private address that does not resolve to GitHub, an empty ref list,
  and a GitHub batch of snapshot candidate deletions only (the supervisor checks the last two
  against the ref list again). This holds where the hook runs at all: a Git that runs it,
  configured as described here. `tests/test_pre_push_approval.py` breaks each embedded program
  and each helper in turn (a syntax error, exit 1, exit 0 without an approval, a kill, a missing
  program), some in pairs, and gives some well-formed but partial output; each of those faults
  ends in refusal. Faults outside that list are not proven. The registered `healthos-guard`
  command adds no success of its own: it runs the hook with `exec` or exits 1.
- **Raw objects and a known environment.** The hook starts as `#!/bin/bash -p` (no `BASH_ENV`
  or `ENV` file, no imported functions) and runs its checks under an environment built from the
  allowlist in **The hook's environment** below, with a fixed `PATH` and the `C` locale;
  standard input and the arguments pass through unchanged. It exports
  `GIT_NO_REPLACE_OBJECTS=1`, so every check reads the objects `git push` sends; with a replaced
  tag or commit the hook judges the original, not the substitute. All its Python runs as
  `/usr/bin/python3 -I -S` (isolated, no site packages; the scripts need only the standard
  library). `git` and `gitleaks` are resolved once from the fixed `PATH`. A host without a
  working `/usr/bin/python3` cannot push through the hook, to GitHub or to the private mirror.
  After 600 seconds the supervisor refuses the push and tries to end the checked run: SIGTERM,
  then SIGKILL, to its whole process group, which holds the scans, Git reads, the verifier and
  their children (tested with a stalled scanner and its grandchild). A program that leaves that
  group, such as the SSH lookup the hook starts in its own session, is ended by its parent on
  SIGTERM; one that leaves on its own can outlive the hook, but cannot change the refusal. The
  verifier gives each Git call 120 seconds and each signature check 30 seconds, and the builder
  gives `gitleaks dir` 900 seconds; a stalled one refuses.
- **Publishing clone commands.** `python3 -I scripts/github_snapshot_receipt.py verify <rev>...`
  checks receipts; `... import <file>...` verifies each envelope completely (including that the
  commit is present and matches) and only then stores it; `... import --base <published>
  --tip <commit> <file>...` also requires the tip to descend from the base and every commit
  between them to have a valid receipt (supplied or already stored) and no record for any other
  commit, and otherwise stores nothing (records are stored one after another, so an
  interrupted import may leave some stored; running it again completes it, the stored ones are
  "present"); `scripts/github_snapshot_transfer.py receive` wraps this import (*Each release*
  below); `... builder-digest` prints the release
  digest of the installation it belongs to. None confers trust, and there is no command that
  signs a given commit.

*Setting up the protected builder (once, by the maintainer).* The publishing clone and every
agent working in it must not be able to read the signing key, the builder's clone or write the
trust directory.

1. Create a separate standard macOS account for building, for example
   `sudo sysadminctl -addUser <builder> -fullName "HealthOS snapshot builder" -password -`
   (it asks for the password). Do not give it administrator rights or add the publishing account
   to its group. Check `ls -ld /Users/<builder>`: the home must not be readable by others
   (`sudo chmod 700 /Users/<builder>`), because it will hold the private clone and the private
   publication settings.
2. Give that account its own read-only access to the private mirror (a deploy key or token that
   can only fetch, created for this account alone). As that account (`sudo -iu <builder>`), clone
   the private mirror into its home, for example `~/healthos`, and restore the publication
   settings there from your private records: `healthos.githubExclude`, `healthos.githubExtension`,
   `healthos.githubForbidPattern`, `healthos.githubAuthorName`, `healthos.githubAuthorEmail` and
   any data limits. Install Gitleaks there and keep its path fixed. Leave no branch checked out
   in that clone (`git -C ~/healthos switch --detach`), so that each release can update `dev`
   with `fetch … dev:dev`. Check what other accounts can actually reach: `ls -lde ~ ~/healthos
   ~/healthos/.git` must show no group or other access and no ACL entry granting any. The
   common Git directory holds the receipt ledger and the diagnostic files; the owner-only modes
   of those folders do not help if the folders above them are open. Do the same for the
   publishing clone's common Git directory (`git rev-parse --git-common-dir`) in its account.
3. Pin the builder: review the builder files of a private `dev` commit (`scripts/github_snapshot.sh`,
   `scripts/github_snapshot_checks.py`, `scripts/github_location_checks.py`,
   `scripts/github_snapshot_receipt.py`, `.gitleaks.toml`, `.gitleaksignore`) and check that commit
   out on its own: `git -C ~/healthos worktree add --detach ~/healthos-builder <reviewed commit>`.
   Record it with `git -C ~/healthos config --local healthos.builderSource <reviewed commit>`.
   Builds run only from `~/healthos-builder`; the builder code never comes from the freshly
   fetched `dev`, where agents merge. Print its digest with
   `python3 -I ~/healthos-builder/scripts/github_snapshot_receipt.py builder-digest`.
4. Still as that account, create the dedicated key and keep it owner-only:
   `ssh-keygen -t ed25519 -C healthos-snapshot-builder -f ~/.ssh/healthos-snapshot-builder`, then
   `chmod 700 ~/.ssh && chmod 600 ~/.ssh/healthos-snapshot-builder`. Back the private key up
   offline. With a passphrase, load it into that account's `ssh-agent` and name the `.pub` file
   below instead.
5. In the builder clone, as that account:
   `git -C ~/healthos config --local healthos.snapshotSigningKey "$HOME/.ssh/healthos-snapshot-builder"`
   and `git -C ~/healthos config --local healthos.snapshotPolicy <revision>`, where `<revision>`
   is a new name such as `2026-12-a` (lower-case letters, digits, `.`, `_`, `-`). Record privately
   what that revision approves: the checks, the publication settings above and the allowed
   outcomes. Give a new revision whenever any of them changes.
6. As an administrator, enroll the key, the revision and the builder digest in a root-owned
   trust directory, after comparing the fingerprint that `ssh-keygen -lf` shows in the builder
   account:

   ```sh
   trust="/Library/Application Support/HealthOS/snapshot-trust"
   sudo mkdir -p "$trust" && sudo chmod 755 "$trust"
   key="$(sudo cut -d' ' -f1,2 /Users/<builder>/.ssh/healthos-snapshot-builder.pub)"
   printf 'snapshot-builder namespaces="healthos-snapshot-audit-v1" %s\n' "$key" |
     sudo tee "$trust/allowed_signers" >/dev/null
   printf '%s\n' <revision> | sudo tee "$trust/policies" >/dev/null
   printf '%s\n' <builder digest from step 3> | sudo tee "$trust/builders" >/dev/null
   sudo chmod 644 "$trust/allowed_signers" "$trust/policies" "$trust/builders"
   ```

7. In the builder clone and in every publishing clone:
   `git config --local healthos.snapshotTrustDir "/Library/Application Support/HealthOS/snapshot-trust"`.
   Then update the hook with the `make hooks` procedure above, in each publishing clone, so that
   the shared copy carries the verifier.

The builder release digest is computed by the builder code it describes: it shows that a
receipt came from the enrolled, reviewed checkout, not that this code was not edited to report
another digest. It covers the six builder files only, not the interpreter, Git, the Gitleaks
program (its version is signed, not enforced) or the builder clone's private configuration;
those are covered by the policy revision, by hand.

*Moving the builder pin.* Only after reviewing what changed in the six builder files:
`git -C ~/healthos diff <old pin> <new commit> -- scripts/github_snapshot.sh scripts/github_snapshot_checks.py scripts/github_location_checks.py scripts/github_snapshot_receipt.py .gitleaks.toml .gitleaksignore`.
Then `git -C ~/healthos-builder checkout --detach <new commit>`, record it in
`healthos.builderSource`, print the new digest with `builder-digest`, and add that line to
`$trust/builders` as an administrator. Keep an older digest's line while receipts it made are
still needed; remove it when they are not. A changed check or allowed outcome also needs a new
policy revision.

*Operator notes: private-mirror pushes that worked before this hook may now be refused when*
(1) `/usr/bin/python3` is missing or cannot run (macOS: the Command Line Tools are missing or
their licence is not accepted); (2) no `git` is in the hook's fixed `PATH`, or `/usr/bin/git`
cannot read the repository (a repository format or extension newer than that Git); (3) the SSH
host lookup for a listed target depends on a program outside the fixed `PATH` (a
`GIT_SSH_COMMAND` or `core.sshCommand` naming a bare program found only elsewhere) or on
environment variables the hook drops (an `ssh_config` `Match exec` that reads them); or (4) the
caller already set `HEALTHOS_PRE_PUSH_CLEAN`. Each refuses with its own message; fix the cause
rather than the hook.

*Rollout.* Find the commit GitHub `main` shows and record it privately; keep unpublished work on
private refs. In the builder clone, start `github-main` at exactly that published commit. Do not
backfill receipts for old commits: already published ancestors are covered by the receiver's
listing, and unpublished legacy snapshots are rebuilt by the builder (new IDs, a new CI gate
run). If the receiver is empty, build with `--initial-root`. Then exercise one deliberate
refusal (a local commit without a receipt, `git push --dry-run`) and the candidate, hosted CI,
same-commit `main` and tag sequence before resuming routine releases.

*Each release.* In the builder account, fetch the private `dev` into the builder clone
(`git -C ~/healthos fetch <private> dev:dev`, with `dev` not checked out there), then build from
the pinned worktree: `cd ~/healthos-builder && bash scripts/github_snapshot.sh --source dev`.
It prints `snapshot receipt: <commit>` (exit 0; exit 3 means it finished but could not print its
review: check the exact branch and the ledger before anything else). Move the new objects and their receipts to the
publishing clone without giving it access to the builder account, through a transfer directory
that only the two accounts can reach: the bundle holds snapshot commits that are not public yet,
and a signature keeps nothing confidential. Once, as an administrator, with a group of just
those two accounts (the builder writes, the publishing account only reads; the setgid bit gives
new files the directory's group):

```sh
sudo dseditgroup -o create healthos-transfer
sudo dseditgroup -o edit -a <builder> -t user healthos-transfer
sudo dseditgroup -o edit -a <publisher> -t user healthos-transfer
sudo mkdir /Users/Shared/healthos-transfer
sudo chown <builder>:healthos-transfer /Users/Shared/healthos-transfer
sudo chmod 2750 /Users/Shared/healthos-transfer
```

Then one checked script does each side, `scripts/github_snapshot_transfer.py`. Record the full
commit ID that GitHub `main` shows from GitHub itself, independently of either clone, for
example from the repository page or the last successful push; call it `<published>`. That it is
published is the operator's assertion: no tool here can check what GitHub holds, they can only
refuse when the local branch disagrees with it. As the builder, with `<dir>` the transfer
directory, empty it first (the script refuses a directory that is not empty):

```sh
rm -f <dir>/*
cd ~/healthos-builder && python3 -I scripts/github_snapshot_transfer.py stage --published <published> --dir <dir>
```

It writes a bundle of `<published>..github-main` and a copy of each new commit's receipt, each
file mode 0640 in the directory's group, and refuses (removing what it wrote) when a receipt is
missing from the ledger or a file did not get that mode and group. The ledger itself stays
owner-only. Check, as an administrator, that the publishing account can read what was staged:
`sudo -u <publisher> test -r <dir>/snapshot.bundle && echo readable`. In the publishing clone:

```sh
python3 -I scripts/github_snapshot_transfer.py receive --published <published> --dir <dir>
```

Every step must succeed before the next, and only the last one moves a ref:
`github-main` must equal `<published>`, not be checked out in any worktree and not be held by a
rebase or bisect in progress in any worktree (as for the builder above); every staged file
must be readable by this account; `git bundle verify`; exactly one head,
`refs/heads/github-main`; `git bundle unbundle` (objects stored, no ref moved);
`github_snapshot_receipt.py import --base <published> --tip <tip>` must store every receipt and
print its `complete:` line (it stores nothing unless every new commit has a valid receipt); then
`git update-ref --no-deref refs/heads/github-main <tip> <published>`, which moves the exact branch
only if it still holds `<published>`. The move is done only when `update-ref` succeeded and the
exact ref read back holds the tip. Every refusal from the first read of `github-main` on says
what the exact ref was read back at when it refused (holding the ID it started from, the
transferred tip or another ID, absent, symbolic, or unreadable); it never infers that from an
earlier step. After any refusal, before running `receive` again or pushing, check the exact ref
(`git show-ref --verify refs/heads/github-main` and `git symbolic-ref -q
refs/heads/github-main`, which must exit with status 1: any other status is an error, not an
answer) and the receipts
(`python3 -I scripts/github_snapshot_receipt.py verify <tip>`); `update-unconfirmed` is a refusal
even when the branch holds the tip. If the import was interrupted after storing some records,
run `receive` again (after those checks): stored records are kept as `present` and the rest are
stored. For a first snapshot made with `--initial-root`, use `--initial` instead of
`--published` on both sides: every reachable commit then needs a receipt, and the branch is
created only if it does not exist. Then run `make ci-gate REV=<tip>` and push as described above;
the hook checks every receipt again.

*Recovery.* Before any retry, rebuild or push after a refusal, an interruption or an exit 3 of
the builder or the transfer script, check the exact branch ref (`git show-ref --verify
refs/heads/<branch>`, not symbolic) and the receipts of the commits it holds (`verify`); a
refusal line's state phrase is what was read at that moment, not what the branch held throughout.
A missing receipt is restored from the builder clone's ledger with `import`; if it
is lost there too, build a new snapshot from the published base. A new publishing clone needs
step 7, the imported receipts it will push, and its own CI gate receipts; it never needs the
key. To rotate the key, enroll the new public key line beside the old one before switching the
builder; keep a retired key's line while its receipts are still needed, and delete the line of
a compromised key at once, even though that blocks pushing anything only it signed. An
interrupted build may leave an authentic receipt for a commit no branch points at; it covers that
commit only.

*The hook's environment.* Everything not listed here as kept or set is dropped when the hook
re-runs itself, whatever its name; the dropped rows name the cases that matter.
`tests/test_pre_push_environment.py` checks that the kept rows are exactly the hook's
`HOOK_ENVIRONMENT` list, the destination rows its `HOOK_DESTINATION_CONFIG` list and numbered
pairs, and the set rows the values it sets.

| Variable | Treatment | Why |
| --- | --- | --- |
| `HOME` | kept | Git and `ssh` read the account's global configuration and `~/.ssh` from it, as `git push` does |
| `TMPDIR` | kept | the verifier's temporary signature file; nothing trusted is read back from there |
| `SSH_AUTH_SOCK` | kept | the receiver listing over SSH authenticates like the push |
| `GIT_DIR` | kept | names the repository `git push` uses; dropping it would make the hook judge another one |
| `GIT_COMMON_DIR` | kept | same reason as `GIT_DIR` |
| `GIT_WORK_TREE` | kept | same reason as `GIT_DIR` |
| `GIT_OBJECT_DIRECTORY` | kept | the hook must read the store the push sends from; relative values are refused |
| `GIT_ALTERNATE_OBJECT_DIRECTORIES` | kept | same reason; relative entries are refused |
| `GIT_GRAFT_FILE` | kept | a graft would change the history the push sends; kept so the verifier sees it and refuses |
| `GIT_SSH` | kept | the existing refusal of a listed private SSH target with `GIT_SSH` set depends on it |
| `GIT_SSH_COMMAND` | kept | the listed-target lookup and the receiver listing must use the SSH command the push uses |
| `GIT_SSH_VARIANT` | kept | the listed-target lookup refuses SSH variants it cannot verify |
| `GIT_ALLOW_PROTOCOL` | kept | it can only restrict which transports the receiver listing may use |
| `PATH` | set | fixed list above; `git` and `gitleaks` are resolved from it once |
| `LC_ALL` | set | `C` |
| `LANG` | set | `C` |
| `HEALTHOS_PRE_PUSH_CLEAN` | set | marks the second run; if that run still finds an unknown variable it refuses instead of looping |
| `HEALTHOS_PRE_PUSH_EXEC_PATH` | set | the `GIT_EXEC_PATH` Git gave the hook, kept only for comparison: a GitHub push is refused unless it is the real helper folder of a Git in `/usr/bin`, `/usr/local/bin` or `/opt/homebrew/bin` |
| `BASH_ENV`, `ENV` | dropped | startup files; `bash -p` ignores them already |
| `PYTHONPATH`, `PYTHONHOME`, other `PYTHON*` | dropped | interpreter search paths; `-I -S` ignore them as well |
| `DEVELOPER_DIR`, `TOOLCHAINS`, `SDKROOT` | dropped | choose what the macOS `xcrun` shims behind `/usr/bin/python3` and `/usr/bin/git` run |
| `LD_*`, `DYLD_*` | dropped | dynamic loader paths |
| `GIT_EXEC_PATH` | dropped | Git sets it to its helper folder for every hook; nothing runs from it in the hook, it is only compared (previous row) |
| `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_*`, `GIT_CONFIG_VALUE_*` | kept, destination calls only | the configuration given to this push (`git -c`, numbered pairs below the count). Seen only where the hook classifies where the push goes: `core.sshCommand`, `ssh.variant`, `remote.<name>.receivepack`, the `ls-remote --get-url` rewrite check and the receiver listing; otherwise `git -c core.sshCommand=…` could send a listed private push to GitHub unseen. Removed for every call that decides what is pushed or reads objects, for the scans and for the verifier |
| `GIT_CONFIG_GLOBAL`, `GIT_CONFIG_SYSTEM`, `GIT_CONFIG_NOSYSTEM`, `XDG_CONFIG_HOME` | kept, destination calls only | which configuration files the push reads; same split and reason |
| `GIT_REPLACE_REF_BASE` | dropped | replacement objects are off in the hook |
| `GIT_PREFIX`, `GIT_INDEX_FILE`, `GIT_PUSH_OPTION_*`, `GIT_QUARANTINE_PATH`, `GIT_NAMESPACE`, `GIT_CEILING_DIRECTORIES` | dropped | Git sets `GIT_PREFIX` for hooks; the hook reads none of these (the others are for other commands or the receiving side) |
| `GIT_TRACE*`, `GIT_ASKPASS`, `SSH_ASKPASS`, `GIT_TERMINAL_PROMPT` | dropped | tracing and prompts; the listing runs with prompts off and fails closed when it needs a password |
| `IFS`, `CDPATH`, `SHELLOPTS`, `BASHOPTS` | dropped | shell behaviour; `bash -p` resets or ignores them as well |
| `HEALTHOS_REQUIRE_*` | dropped | switches for the test suite and the gate; the hook reads none of them |

*What version 1 is for.* It stops accidents and reflexive workarounds that leave the hook
running: pushing the wrong branch, a private tree under a new commit ID, a commit the builder
did not make, a redirected or replaced object, an interpreter or helper chosen by the caller's
environment. It cannot stop someone who decides to get past it; only rules enforced by the
receiver (the rulesets, a trusted publisher) bind every client. The cheapest way past it that
still leaves the hook running needs no change to the hook, the verifier or any program: an SSH
command that answers `ssh -G` with the listed mirror's host but connects to GitHub. It fits in
one setting without any file (an inline `sh -c '…'` given as `git -c core.sshCommand=… push`,
in `GIT_SSH_COMMAND`, or in the account's own configuration), so it is one step. It predates
this hook's receipt check and cannot be closed from inside a hook, because the hook cannot
authenticate the receiver an SSH program reaches: a listed private SSH target is trusted on
that program's word, and its receipts and scans are not applied to it.

*What version 1 does not stop.* It does not stop:

- deliberate changes in the publishing clone: `git push --no-verify`, an edited or disabled hook,
  or an edited verifier. The same goes for configuration given only to one push, which keeps
  Git from starting either copy of the hook at all: `git -c core.hooksPath=<empty folder>
  -c hook.healthos-guard.enabled=false push`, or the same two settings in
  `GIT_CONFIG_PARAMETERS`. No check inside the hook can see a run that never starts.
  Both the shared copy's verifier
  (`<git-common-dir>/healthos-hooks/version.*/github_snapshot_receipt.py`) and the worktree's
  `scripts/github_snapshot_receipt.py` are files the publishing account can write;
- programs the account itself can replace. The hook's `PATH` is fixed
  (`/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin`), but on this platform
  `/opt/homebrew` belongs to the publishing account: Gitleaks lives there, and so does the
  Homebrew Git that usually runs `git push` itself (with its helpers in
  `/opt/homebrew/opt/git/libexec/git-core`). The hook uses `/usr/bin/git` first, root-owned on
  macOS, but `/usr/bin/git` and `/usr/bin/python3` are `xcrun` shims that also consult a cache in
  the account's own cache folder; whether that cache can redirect them is untested;
- the registration that starts the shared copy: Git runs its command with the caller's own
  environment and `PATH` (a `git` or `cat` found there chooses which file it starts) before the
  hook fixes its environment, so whoever controls that environment controls what runs, as with
  `--no-verify`;
- a different Git client. Git does not keep the hook out of its caller's reach: whoever chooses
  the program that runs `git push` (a `git` first on `PATH`, an edited Homebrew Git) can skip or
  change the hook, like `--no-verify`. `git --exec-path=<folder>` (or `GIT_EXEC_PATH`), which
  would let a chosen folder supply `pack-objects` and the other helpers of the push, is refused
  for GitHub pushes unless the folder is the real helper folder of an installed Git; editing the
  files in an account-owned helper folder itself is not detected;
- an SSH program that lies about where it connects (above);
- a push from another clone, another client or the receiver's own settings; receipts stay local
  and nothing about them reaches GitHub, so hosted CI cannot check them, and only applied
  receiver rules protect `main` and tags whatever the client does. Environment variables that
  name another repository (`GIT_DIR`, `GIT_COMMON_DIR`, `GIT_WORK_TREE`) make the push and the
  hook use that repository and its own trust setting: another clone;
- a tampered local object database: object files the publishing account rewrites are outside
  scope (each commit the verifier judges is re-hashed, and Git refuses mismatching objects it
  parses, but trees and blobs are taken as stored);
- the CI gate receipt (`healthos-ci-gate/<commit>`) is an unsigned file the publishing account can
  write; it records that the local workflow ran, not who ran it;
- private content in the builder's own source: a receipt says the builder audited and produced
  exactly these bytes, not that a scanner recognised every sensitive value. A health value in a
  test file of `dev` passes every audit and gets a receipt;
- identical bytes: Git stores identical commit bytes as one object, so a receipt cannot tell who
  first stored them;
- the trust check reads ownership, mode bits and the access the pushing account has; pushing as
  root is refused.

The hook protects against a person or automation accidentally pushing the wrong branch, using
the wrong remote or address, or publishing private history because a branch points at the wrong
commit. Someone who controls the local configuration can skip the hook with
`git push --no-verify`. The hook also cannot enforce a changed or overridden `core.hooksPath`
in a clone without the shared copy, `git send-pack`, a command-line `--receive-pack` (or `--exec`) override, or a mirror
configured on the server side. The shared copy guards older worktrees only in a clone where
`make hooks` ran, and only for pushes by a Git that runs configured hooks. It cannot enforce a
removed, disabled or edited `healthos-guard` copy or registration, `hook.pre-push.enabled =
false`, a `healthos.hookSource` pointed at an unreviewed commit, or another clone of the
repository, and until `make hooks` runs again older worktrees get the rules of the last
installed revision. Only the receiver applies its rules whatever the local clone does, and
only those rules that are configured there (see the rulesets below). The hook cannot authenticate the receiver that an SSH program
on PATH, proxy or jump host actually reaches, or detect intentional redirection through DNS,
the hosts file, an IP address, a custom transport helper or a look-alike name. Use the private
list only for trusted destinations.
Repository rulesets, CODEOWNERS and the release rules are in
[Continuous integration and releases](#continuous-integration-and-releases); the admin apply commands are in [`.github/rulesets/`](../.github/rulesets/). The snapshot
script accepts repeatable local `healthos.githubForbidPattern` values (case-insensitive
extended regular expressions) for the maintainer's own markers such as account names, home paths
and host names; they are never written into the repository. When none is set, only the built-in
generic private-network patterns apply. It checks
contents and paths, and runs `gitleaks dir` with `--dry-run`.
The snapshot also rejects data/export extensions, FIT, archive, database, OpenPGP/age,
Apple Health and Parquet signatures, and JSON files over 100,000 bytes. It reads the final
Git tree's blobs, reports reasons and counts (paths and byte counts go to the build's diagnostic
file), and stops even with
`--dry-run` or `--allow-references`. A synthetic fixture may pass only after review adds
its exact path, SHA-256 and provenance to `DATA_FILE_ALLOWLIST` in
`scripts/github_snapshot_checks.py`; changed bytes require a new review. Local
`healthos.githubDataJsonLimit` accepts only 1–100000 bytes and repeatable
`healthos.githubDataForbidExtension` values add forbidden extensions. Local settings
cannot add allowances or relax the built-in rules.
Coordinates in text files stop the snapshot as well (`scripts/github_location_checks.py`):
decimal latitude/longitude pairs, named (three decimals) or bare (four), FIT semicircle and E7
integers next to their field names, GeoJSON/KML `coordinates` and encoded polylines. Only
positions inside `FICTIONAL_REGION`, the invented-track box around 0° N 0° E, pass. Findings
name the kind and count on the terminal and the path, line and kind in the build's diagnostic
file, never the value; `make verify` runs the same check on the working
tree (`tests/test_github_location_publication.py`). An exception needs a reviewed path, SHA-256,
content summary and reason in `LOCATION_ALLOWLIST`; there is none.
Its default commit message is the first `##` version heading and its complete body from the
publication tree's `CHANGELOG.md`, preserving subheadings and bullet lists without the `##`
prefix. Explicit messages also reject private branch names and hexadecimal words of 7–64 digits.
`make ci-gate [REV=<rev>]` runs `ci.yml` for that exact commit under `act` and Docker and records the receipt in the common Git directory (`healthos-ci-gate/<commit>`), only when every job passes (Python 3.12 only, one job and one matrix entry at a time on one PostgreSQL port; check 3.13 with the same `act` command and `--matrix python:3.13.16`). `act` starts a job's matrix entries side by side whatever `--concurrent-jobs` says, so the gate runs a copy of `ci.yml` that differs only by `max-parallel: 1` in every strategy, and refuses if it differs in anything else. `act`'s artifact server cannot take `upload-artifact` v7 or `download-artifact` v8 (nektos/act#6022, #6114), so the gate replaces exactly those pinned refs with two small local actions that keep each artifact in one directory all job containers of the run share; the shards' data reaches the `coverage` job as on GitHub, by another transport. `workflows` runs under `act` on both x64 and arm64 using SHA-256-verified release archives and the runner's ShellCheck; its new job has not yet been exercised under `act`. CodeQL, smoke and the four hosted installer jobs skip their hosted checks under `act` (no Linux arm64 CodeQL; bind mounts resolve on the Docker host, not in the `act` container): they skip themselves and the receipt ends with `not-run-under-act codeql smoke installer_lint installer_hosts installer_linux_docker installer_windows_ps51`, so a receipt never claims them. That also skips `make test-backup-unit` and the manifest step. Run `make compose-smoke` and `make test-backup-unit` yourself. `act` runs on the Docker host's architecture, so on an Apple Silicon Mac a receipt is an `arm64` result while GitHub-hosted runners are `x64`.

The two files in [`.github/rulesets/`](../.github/rulesets/) (as checked in: required `summary` and CodeQL checks and code-owner review on `main`; `v*` tags that no one may update or delete) and [`.github/CODEOWNERS`](../.github/CODEOWNERS) are applied by a repository admin with the commands in that README. `release.yml` refuses a tag unless it is well-formed, matches `pyproject.toml`, is an ancestor of `origin/main` and that exact commit has a successful `ci.yml` on `main`; it then builds, refuses an image whose file tree differs (timestamps aside) from the one that commit's `smoke` job tested, scans, generates an SBOM, attests provenance and attaches the image archive. Do not create or push a tag outside this flow.

**Verification status, 14 November 2026:** `ci.yml` and `release.yml` ran on GitHub Actions for v0.2.2.1: the `release` environment exists with the maintainer as required reviewer, and the gate, build, attestation, provenance verification and publish jobs succeeded. After a release, anyone can verify its provenance with `gh attestation verify` ([rulesets README](../.github/rulesets/README.md#verifying-a-release)).

**Live differs from the checked-in template.** Both rulesets are applied and active on the live repository, with no bypass actors; the dates of that reading are in `CHANGELOG.md`. Live `main` has no pull-request or code-owner review rule and requires only the `summary` check (the two CodeQL checks run but are not required today); the "branch must be up to date" (strict) policy is off. Live `release-tags` additionally forbids non-fast-forward updates. A pull-request rule would not fit the current release flow, which promotes the same commit to `main` by a direct fast-forward push after the candidate's CI passes, and a single maintainer cannot approve their own pull request. The checked-in templates remain the intended target and are guarded by `tests/test_ci_gates.py`; applying them as written would first require the snapshot flow to support a reviewed pull request.

The `bridge_boundary` job runs `tests/test_codex_probe_decisions.py` and
`tests/test_codex_runtime_rpc.py`. The existing Python peer in `tests/support/probe_cli.py`
returns `--version` and bundled model metadata, exchanges initialize/config/thread/turn JSON-RPC
messages over real subprocess stdio, and scripts safe and unsafe outcomes. These tests check
attestation decisions, image/sub-agent rejection and callback ownership without an account or
model. They cannot prove OS sandbox enforcement by the real CLI. No real-CLI test is removed or
reclassified: `test_codex_bridge_runtime.py` and `test_codex_bridge_front_runtime.py` still require
an explicit `HEALTHOS_CODEX_CLI` absolute path and do not run against the stub.

### Release versions

Interim releases use `0.2.2.N` (tag `v0.2.2.N`); reaching the target advances the patch
version to `0.2.3`. The tag without `v` must equal the `pyproject.toml` version; the pre-push
hook and `release_gate` enforce that equality. Frontend manifests use `X.Y.Z+N` because npm
does not accept four release components; a target release uses plain `X.Y.Z`.

Before publishing, manually date the first CHANGELOG section (`YYYY-MM-DD`) when tagging, and
write the release note `docs/release-notes/vVERSION.md`: a short "what changed" text for readers
who have not upgraded ([format](release-notes/README.md)). `release.yml` publishes it as the
release description and appends the SHA-256 digests of `install.sh` and `install.ps1`, the full
commit ID and the signing key fingerprint, all read from the tagged tree. The pre-push hook and
`release_gate.py notes` refuse a tag without its note.
After the exact public snapshot commit passes hosted CI on `main`, the maintainer creates an
SSH-signed annotated tag on that commit and verifies it locally before pushing. Use Git 2.34
or newer and an SSH signature-capable `ssh-keygen` (OpenSSH 8.8 or later recommended).

```sh
git -c gpg.format=ssh -c user.signingkey='<path to release signing key>' \
  tag -s -m 'HealthOS release vVERSION' vVERSION '<public snapshot commit>'
git -c gpg.format=ssh -c gpg.ssh.program=ssh-keygen \
  -c gpg.ssh.allowedSignersFile="$(pwd)/deploy/release-signers" \
  verify-tag vVERSION
```

Use the checked-in signers file from a trusted checkout for the local release check. The
release notes carry the signing key fingerprint (`SHA256:wEgjtMg5onQ6RkklVwjmfLlY8UzMiRA9B2P+1jmbLrQ` for the
current key) with the bootstrap digests and commit ID; `release.yml` adds all three. Older releases
through v0.2.5 are unsigned. Tag verification in the installer remains opt-in until the
maintainer decides to enable it after the first signed release.

After the release, run `make bump-interim` to advance the counter, or
`make bump-target VERSION=0.2.3` for a greater three-part target. Both update the five release
files and add an Unreleased section with a placeholder bullet; an existing Unreleased section
blocks the command without changing any file. Only the healthos version line in `uv.lock` is
edited directly, without running `uv lock` or resolving dependencies.
With the guided installers in the tree, the same commands also move `HEALTHOS_INSTALLER_VERSION`
in `install.sh` and `install.ps1` and the release tag (`v<version>`) their install URLs and
`git clone --branch` lines pin in the installation documentation; a link to an already published release is left alone. A marker that does
not match the project version stops the command before any file changes.

`scripts/github_snapshot.sh` never changes the version; it uses the first CHANGELOG section
as the snapshot commit message. `tests/test_version_agreement.py` checks all five locations:
pyproject, uv.lock, package.json, package-lock (both fields), and the first CHANGELOG heading.

#### Rotating the release signing key

Update `deploy/release-signers`, the built-in public key and fingerprint in `install.sh`, the
built-in public key in `install.ps1`, and the published fingerprints in the installation guides
and this section. Publish the new fingerprint and preserve the old public key and fingerprint
with the old release notes. To verify an older signed tag, use that release's digest-checked
bootstrap with its original pin, or supply the independently obtained old public key via
`--signer-key` or `-SignerKey` with the older tag. Keep the existing tags intact.

### Release approval and credentials

Before enabling publication, an administrator must create the `release` environment with an
independent required reviewer, prevent self-review and disable administrator bypass as described
in the [rulesets README](../.github/rulesets/README.md#the-release-environment). The `publish` job
already declares `environment: release`; this declaration alone does not configure protection.
Both checked-in rulesets forbid bypass. The snapshot script and hook must first support a reviewed
branch and pull request; the old direct push would fail if the checked-in `main` template were applied as written (the live ruleset differs, see [rulesets README](../.github/rulesets/README.md#live-differs-from-the-checked-in-template)).

| Name | Source and use |
| --- | --- |
| `GITHUB_TOKEN` | GitHub's per-job token (`github.token`), passed to `gh` as `GH_TOKEN`; reads CI/artifacts and attestations, and has `contents: write` only in the reviewed `publish` job |
| `ACTIONS_ID_TOKEN_REQUEST_TOKEN`, `ACTIONS_ID_TOKEN_REQUEST_URL` | GitHub-provided OIDC credentials for the `attest` job with `id-token: write`; consumed by the provenance Action |

No manually stored repository/environment secret or personal access token is required by this
workflow. Do not store token values in the repository. Repository/environment configuration and
the first hosted approval and provenance check still require maintainer verification.

## Repository map

| Path | Responsibility |
| --- | --- |
| `app/api` | Local HTTP routes and Codex chat. |
| `app/google_health` | OAuth, pagination, data types, and webhook verification. |
| `app/sync` | Backfill, incremental sync, checkpoints, and reconciliation. |
| `app/services` | Storage, dashboard read models, scheduling, and optional AI tools. |
| `app/models` / `migrations` | Database schema and versioned migrations. |
| `frontend` | Dashboard interactions, the default theme and the theme gallery, and the Three.js body figure ([architecture](ARCHITECTURE.md#the-body-figure)). `frontend/public/assets/boot-guard.js` is a plain script outside the bundle, served from `/assets`, because the Content-Security-Policy blocks inline handlers: if a part of the bundle cannot load (an old tab after an update), it shows an error screen with a reload button. |
| `themes` | The project's own installable themes, not part of the image ([architecture](ARCHITECTURE.md#themes)). |
| `tests` | Unit, integration, and browser checks; `tests/support` holds the fixtures shared across them. |
| `scripts` | Operations, configuration verification, and bridge launcher. |

The installed CLI and the Python distribution are both named `healthos`. The layers and their import rules are described in [Architecture](ARCHITECTURE.md).
