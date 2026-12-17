UV_RUN = uv run --frozen --extra dev

.PHONY: env install hooks lint test test-order test-browser test-e2e test-clock test-clock-preflight test-postgres \
	test-postgres-integration test-postgres-unit typecheck verify-config verify coverage coverage-security coverage-shard migrate run compose-up compose-down compose-smoke backup restore test-backup-unit bump-interim bump-target
install:
	uv sync --frozen --extra dev
env:
	python3 scripts/init_env.py
bump-interim:
	python3 scripts/bump_version.py interim
bump-target:
	python3 scripts/bump_version.py target $(VERSION)
# `make hooks`: each worktree runs its own checked-out scripts/hooks/pre-push (core.hooksPath), and
# every worktree of the clone first runs a shared copy registered as the configured hook
# healthos-guard. The copy, with the scanner policy and the snapshot receipt verifier, comes from
# the commit that the local key healthos.hookSource names, and only a worktree at exactly that
# commit may install it (a first install into a clone with no trace of one may use HEAD); never
# from a worktree file (docs/DEVELOPMENT.md). The script is exported verbatim, so it is plain
# shell without make escapes.
define HEALTHOS_HOOKS_INSTALL
set -eu
fail() { printf 'make hooks: %s\n' "$*" >&2; exit 1; }
hook=scripts/hooks/pre-push
# Configured hooks (hook.<name>.event) arrived in Git 2.54. Probe before changing anything.
git -c hook.healthos-probe.event=pre-push -c hook.healthos-probe.command=true \
  hook list pre-push 2>/dev/null | grep -qx healthos-probe ||
  fail "this Git cannot run configured hooks (needs Git 2.54 or later), so older worktrees would push under their own hooks"
git config --local core.hooksPath scripts/hooks
store="$(git rev-parse --path-format=absolute --git-common-dir)/healthos-hooks"
recovery="$(cat <<'EOF'
once no make hooks is running, prepare the up-to-date private dev worktree as in the install
procedure in docs/DEVELOPMENT.md, stopping before make hooks. Run this block from that worktree:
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
EOF
)"
# The pointer must name one version directory holding an executable hook.
valid_version() {
  case "$1" in *[!A-Za-z0-9._-]*) return 1 ;; version.?*) ;; *) return 1 ;; esac
  [ -d "$store/$1" ] && [ -f "$store/$1/pre-push" ] && [ -x "$store/$1/pre-push" ]
}
source_ref="$(git config --local --get healthos.hookSource || :)"
if [ -n "$source_ref" ]; then
  source="$(git rev-parse --verify -q --end-of-options "$source_ref^{commit}")" ||
    fail "healthos.hookSource is '$source_ref', which does not name a commit in this clone; fetch or correct it"
  head="$(git rev-parse --verify -q 'HEAD^{commit}' || :)"
  [ "$head" = "$source" ] ||
    fail "this worktree is at ${head:-no commit}, but healthos.hookSource ($source_ref) is at $source; run make hooks in an up-to-date worktree of that branch, because an older Makefile cannot know the current rules (core.hooksPath is set; the shared copy is unchanged)"
fi
registered=no
if git config --local --get-regexp '^hook\.healthos-guard\.' >/dev/null 2>&1; then registered=yes; fi
existed=no
if [ -e "$store" ]; then existed=yes; fi
mkdir -p "$store"
mkdir "$store/lock" 2>/dev/null ||
  fail "$store/lock exists: another make hooks is running; if none is, remove it with rmdir and retry"
new=""
trap 'status=$?; if [ -n "$new" ]; then rm -rf "$new" || :; fi; rmdir "$store/lock" 2>/dev/null || :; rmdir "$store" 2>/dev/null || :; exit "$status"' EXIT
trap 'exit 1' HUP INT TERM
installed=""
previous=""
if [ "$registered" = yes ] || [ "$existed" = yes ] || [ -e "$store/current" ]; then
  # An earlier installation must be intact; only a clone with no trace of one may bootstrap.
  installed="$(cat "$store/current" 2>/dev/null)" || installed=""
  if valid_version "$installed"; then
    previous="$(sed -n 1p "$store/$installed/revision" 2>/dev/null || :)"
  fi
  case "$previous" in *[!0-9a-f]*) previous="" ;; esac
  if [ "${#previous}" -ne 40 ] && [ "${#previous}" -ne 64 ]; then
    fail "the shared hook installation in $store is inconsistent (missing, empty or dangling current pointer, or an unreadable revision); $recovery"
  fi
  for entry in "$store"/* "$store"/.[!.]*; do
    case "${entry##*/}" in '*' | '.[!.]*' | current | current.new | lock | version.*) ;;
      *) fail "the shared hook installation in $store holds an unexpected ${entry##*/}; $recovery" ;;
    esac
  done
  [ -n "$source_ref" ] ||
    fail "name the reviewed source of the shared hook first: git config --local healthos.hookSource <ref> (the remote-tracking ref of the private dev branch)"
elif [ -z "$source_ref" ]; then
  source="$(git rev-parse --verify -q 'HEAD^{commit}')" || fail "HEAD is not a commit"
fi
# Read the reviewed bytes from the commit: no checkout file, filter or uncommitted edit counts.
new="$(mktemp -d "$store/version.XXXXXX")"
git cat-file blob "$source:$hook" > "$new/pre-push" 2>/dev/null || fail "$source has no $hook"
if git cat-file -e "$source:.gitleaks.toml" 2>/dev/null; then
  git cat-file blob "$source:.gitleaks.toml" > "$new/gitleaks.toml"
else
  printf '[extend]\nuseDefault = true\n' > "$new/gitleaks.toml"
fi
if git cat-file -e "$source:.gitleaksignore" 2>/dev/null; then
  git cat-file blob "$source:.gitleaksignore" > "$new/gitleaksignore"
else
  : > "$new/gitleaksignore"
fi
# The snapshot receipt verifier the hook runs (absent from commits before it existed).
receipt_tool=scripts/github_snapshot_receipt.py
if git cat-file -e "$source:$receipt_tool" 2>/dev/null; then
  git cat-file blob "$source:$receipt_tool" > "$new/github_snapshot_receipt.py"
fi
same_receipt_tool() {
  if [ -e "$new/github_snapshot_receipt.py" ]; then
    cmp -s "$new/github_snapshot_receipt.py" "$store/$installed/github_snapshot_receipt.py"
  else
    [ ! -e "$store/$installed/github_snapshot_receipt.py" ]
  fi
}
if [ -n "$installed" ] && cmp -s "$new/pre-push" "$store/$installed/pre-push" &&
  cmp -s "$new/gitleaks.toml" "$store/$installed/gitleaks.toml" &&
  cmp -s "$new/gitleaksignore" "$store/$installed/gitleaksignore" && same_receipt_tool; then
  echo "make hooks: the shared copy already matches $source; it keeps revision $previous"
else
  if [ -n "$installed" ]; then
    git merge-base --is-ancestor "$previous" "$source" 2>/dev/null ||
      fail "$source does not contain the installed revision $previous; move healthos.hookSource forward, or, to replace the copy deliberately, $recovery"
  fi
  printf '%s\n' "$source" > "$new/revision"
  chmod 755 "$new/pre-push"
  # The version is complete: an interruption from here on may leave it unreferenced, but the
  # cleanup must never remove a version the pointer already names.
  published="${new##*/}"
  new=""
  printf '%s\n' "$published" > "$store/current.new"
  mv -f "$store/current.new" "$store/current"
  echo "make hooks: installed the shared copy from $source"
fi
# Resolved when Git runs it, so moving the clone keeps it working; Git appends its two arguments.
# A missing, empty or dangling pointer refuses the push and never runs another file.
git config --local hook.healthos-guard.command \
  'd="$(git rev-parse --path-format=absolute --git-common-dir)/healthos-hooks" && v="$(cat "$d/current" 2>/dev/null)" && case "$v" in *[!A-Za-z0-9._-]*) false ;; version.?*) test -d "$d/$v" && test -f "$d/$v/pre-push" && test -x "$d/$v/pre-push" ;; *) false ;; esac || { echo "pre-push: the shared hook installation in ${d:-the common Git directory} has no valid current version; follow docs/DEVELOPMENT.md, Recovery, in the up-to-date private dev worktree" >&2; exit 1; }; exec "$d/$v/pre-push" --shared'
git config --local --replace-all hook.healthos-guard.event pre-push
git hook list pre-push 2>/dev/null | grep -qx healthos-guard || {
  [ "$(git config --type=bool --get hook.healthos-guard.enabled || :)" != false ] ||
    fail "hook.healthos-guard.enabled is false; remove that setting and run make hooks again"
  fail "git hook list pre-push does not show healthos-guard; check the hook.healthos-guard settings"
}
endef
export HEALTHOS_HOOKS_INSTALL_SCRIPT := $(value HEALTHOS_HOOKS_INSTALL)
hooks:
	@$(SHELL) -c "$$HEALTHOS_HOOKS_INSTALL_SCRIPT"
lint:
	$(UV_RUN) ruff check .
	$(UV_RUN) ruff format --check .
# One worker per CPU (pytest-xdist); `pytest -q -p no:xdist` runs it in one process.
test:
	$(UV_RUN) pytest -q -n auto
# The unit suite in a random order and the given (default: this run's) seed: order dependence,
# which `test` cannot show. `make test-order SEED=123` repeats a run.
test-order:
	@seed=$${SEED:-$$(date +%s)}; echo "test-order: seed $$seed"; \
	PYTHONPATH=tests/support HEALTHOS_TEST_ORDER_SEED=$$seed $(UV_RUN) pytest -q -n auto -p shuffled_order
# The unit suite at clock settings that break date arithmetic and on non-UTC hosts (slow; see
# tests/support/clock_matrix.sh for what is covered).
test-clock:
	bash tests/support/clock_matrix.sh
# Under a minute: proves only that the clock harness can shift time; runs on every change (ci.yml).
test-clock-preflight:
	bash tests/support/clock_matrix.sh --preflight
# PostgreSQL decides what SQLite cannot: locking (skip-locked, advisory locks), triggers, numeric
# limits and time zones. DATABASE_URL must point at a disposable server: without it this fails,
# it does not skip. tests/integration, then the whole unit suite against a migrated database;
# the few tests that are about SQLite itself are named in tests/support/pg_backend.py. CI runs the
# two parts as shards of their own jobs (HEALTHOS_TEST_SHARD, scripts/ci_shards.py).
test-postgres: test-postgres-integration test-postgres-unit
test-postgres-integration:
	@test -n "$(DATABASE_URL)" || { echo "make $@ needs DATABASE_URL=postgresql+asyncpg://..." >&2; exit 2; }
	HEALTHOS_REQUIRE_POSTGRES=1 APP_ENV=test $(UV_RUN) pytest -q -n auto -m integration tests/integration
test-postgres-unit:
	@test -n "$(DATABASE_URL)" || { echo "make $@ needs DATABASE_URL=postgresql+asyncpg://..." >&2; exit 2; }
	HEALTHOS_REQUIRE_POSTGRES=1 HEALTHOS_TEST_BACKEND=postgres APP_ENV=test $(UV_RUN) pytest -q -n auto -m "not integration" --ignore=tests/integration
# Unit suite with line and branch coverage of app/; fails under fail_under (pyproject.toml).
# PostgreSQL integration tests stay out even when DATABASE_URL points at a server: they belong
# to make test-postgres. CI runs this suite in shards (make coverage-shard).
coverage:
	$(UV_RUN) pytest -q -n auto -m "not integration" --cov=app --cov-report=term
# Authentication, credentials, login and webhook verification: a floor of their own (IP-6),
# read from the data `make coverage` left behind.
SECURITY_MODULES = app/core/auth.py,app/services/providers/credentials.py,app/api/auth.py,app/api/login.py,app/api/webhooks.py,app/google_health/webhook.py
SECURITY_FLOOR = 90
coverage-security: coverage
	$(UV_RUN) coverage report --include=$(SECURITY_MODULES) --fail-under=$(SECURITY_FLOOR) \
		--show-missing
# One CI shard of `make coverage` (HEALTHOS_TEST_SHARD=sqlite:<i>, scripts/ci_shards.py): it
# measures its part of app/ and judges no floor, because a part cannot meet one.
# ci-coverage-report judges every floor on the data of all shards together.
coverage-shard:
	@test -n "$(HEALTHOS_TEST_SHARD)" || { echo "make $@ is one CI shard: set HEALTHOS_TEST_SHARD" >&2; exit 2; }
	$(UV_RUN) pytest -q -n auto -m "not integration" --cov=app --cov-report= --cov-fail-under=0
# CI's floors, judged once every shard is in (ci.yml, job coverage). The shards must be complete
# and disjoint; then the unit suite on SQLite alone must meet fail_under (pyproject.toml) and the
# security-module floor, as make coverage-security does, and SQLite and PostgreSQL together must
# meet both again. CI_COVERAGE holds one directory per shard, as the artifacts are downloaded.
CI_COVERAGE = .test-tmp-ci-coverage
.PHONY: ci-coverage-report
ci-coverage-report:
	python3 scripts/ci_shards.py verify $(CI_COVERAGE) --require coverage.data
	$(UV_RUN) coverage combine --keep --data-file=$(CI_COVERAGE)/sqlite.data $(CI_COVERAGE)/*-sqlite-*/coverage.data
	$(UV_RUN) coverage report --data-file=$(CI_COVERAGE)/sqlite.data
	$(UV_RUN) coverage report --data-file=$(CI_COVERAGE)/sqlite.data --include=$(SECURITY_MODULES) --fail-under=$(SECURITY_FLOOR) \
		--show-missing
	$(UV_RUN) coverage combine --keep --data-file=$(CI_COVERAGE)/all.data $(CI_COVERAGE)/*/coverage.data
	$(UV_RUN) coverage report --data-file=$(CI_COVERAGE)/all.data
	$(UV_RUN) coverage report --data-file=$(CI_COVERAGE)/all.data --include=$(SECURITY_MODULES) --fail-under=$(SECURITY_FLOOR) \
		--show-missing
test-browser:
	cd frontend && npm run test:browser
# One browser journey through the built frontend, the real app and PostgreSQL (login, panel, a
# measurement, a reload, the one-screen rule on a synthetic archive). DATABASE_URL must point at a
# disposable local server with a password; without one this fails, it does not skip. Needs Node
# and Playwright's Chromium.
test-e2e:
	$(UV_RUN) python tests/e2e/run_journey.py
typecheck:
	$(UV_RUN) pyright app
verify-config:
	$(UV_RUN) python scripts/verify_configuration.py
# Run .github/workflows/ci.yml for one commit under act and Docker, and record the receipt the
# pre-push hook requires. Default: the GitHub snapshot branch. `make ci-gate REV=<rev>`.
.PHONY: ci-gate
ci-gate:
	bash scripts/ci_gate.sh $(REV)
# Lint + format check, configuration/link verifier, unit tests and pyright, in that
# order; stops at the first failure. Browser tests are separate (make test-browser).
verify: lint verify-config test typecheck
migrate:
	$(UV_RUN) alembic upgrade head
run:
	$(UV_RUN) uvicorn app.main:app --reload --host 127.0.0.1 --port 8000 --no-access-log --no-proxy-headers
compose-up:
	docker compose up --build -d
compose-down:
	docker compose down
compose-smoke:
	$(UV_RUN) python scripts/verify_compose.py
backup:
	bash scripts/backup.sh
# The real healthos-backup.service under systemd (Linux, or the Colima VM on macOS), with the
# ownership DEPLOYMENT.md leaves behind; see scripts/verify_backup_unit.sh.
test-backup-unit:
	bash scripts/verify_backup_unit.sh
restore:
	@test -n "$(FILE)" || { echo "usage: make restore FILE=backups/health-<stamp>.dump.age [DB=health_restore]" >&2; exit 2; }
	bash scripts/restore.sh "$(FILE)" $(DB)

ifneq ($(filter restore-drill,$(MAKECMDGOALS)),)
ifneq ($(origin FILE) $(origin ARGS),undefined undefined)
$(error restore-drill accepts HEALTHOS_RESTORE_FILE, BACKUP_AGE_IDENTITY and BACKUP_KEY_FILE / restore-drill bu üç ayarı kabul eder)
endif
override HEALTHOS_RESTORE_FILE := $(value HEALTHOS_RESTORE_FILE)
export HEALTHOS_RESTORE_FILE
override BACKUP_AGE_IDENTITY := $(value BACKUP_AGE_IDENTITY)
override BACKUP_KEY_FILE := $(value BACKUP_KEY_FILE)
export BACKUP_AGE_IDENTITY BACKUP_KEY_FILE
endif

.PHONY: restore-drill
restore-drill:
	@set -- -m scripts.restore_archive drill; \
	identity="$${BACKUP_AGE_IDENTITY:-$$BACKUP_KEY_FILE}"; \
	if [ -n "$$identity" ]; then set -- "$$@" --identity-file="$$identity"; fi; \
	if [ -n "$$BACKUP_KEY_FILE" ]; then set -- "$$@" --passphrase-file="$$BACKUP_KEY_FILE"; fi; \
	if [ -n "$$HEALTHOS_RESTORE_FILE" ]; then set -- "$$@" -- "$$HEALTHOS_RESTORE_FILE"; fi; \
	unset BACKUP_AGE_IDENTITY BACKUP_KEY_FILE HEALTHOS_RESTORE_FILE MAKEFLAGS MAKEOVERRIDES MFLAGS; \
	exec python3 "$$@"

ifneq ($(filter restore-empty,$(MAKECMDGOALS)),)
ifneq ($(origin FILE) $(origin ARGS),undefined undefined)
$(error restore-empty accepts HEALTHOS_RESTORE_FILE, BACKUP_AGE_IDENTITY and BACKUP_KEY_FILE / restore-empty bu üç dosya ayarını kabul eder)
endif
ifneq ($(origin HEALTHOS_RESTORE_PROJECT),environment)
$(error set HEALTHOS_RESTORE_PROJECT in the environment / HEALTHOS_RESTORE_PROJECT ortamda ayarlanmalı)
endif
override HEALTHOS_RESTORE_PROJECT := $(value HEALTHOS_RESTORE_PROJECT)
override HEALTHOS_RESTORE_FILE := $(value HEALTHOS_RESTORE_FILE)
override HEALTHOS_RESTORE_PLUGINS := $(value HEALTHOS_RESTORE_PLUGINS)
override BACKUP_AGE_IDENTITY := $(value BACKUP_AGE_IDENTITY)
override BACKUP_KEY_FILE := $(value BACKUP_KEY_FILE)
export HEALTHOS_RESTORE_PROJECT HEALTHOS_RESTORE_FILE HEALTHOS_RESTORE_PLUGINS BACKUP_AGE_IDENTITY BACKUP_KEY_FILE
endif

.PHONY: restore-empty
restore-empty:
	@set -- -m scripts.restore_archive into-empty --install-dir . --project="$$HEALTHOS_RESTORE_PROJECT"; \
	identity="$${BACKUP_AGE_IDENTITY:-$$BACKUP_KEY_FILE}"; \
	if [ -n "$$identity" ]; then set -- "$$@" --identity-file="$$identity"; fi; \
	if [ -n "$$BACKUP_KEY_FILE" ]; then set -- "$$@" --passphrase-file="$$BACKUP_KEY_FILE"; fi; \
	case "$$HEALTHOS_RESTORE_PLUGINS" in \
	  "") ;; none) set -- "$$@" --no-plugins ;; present) set -- "$$@" --plugins-present ;; \
	  *) echo "HEALTHOS_RESTORE_PLUGINS must be none or present / HEALTHOS_RESTORE_PLUGINS none ya da present olmalı" >&2; exit 2 ;; \
	esac; \
	set -- "$$@" -- "$$HEALTHOS_RESTORE_FILE"; \
	unset HEALTHOS_RESTORE_PROJECT BACKUP_AGE_IDENTITY BACKUP_KEY_FILE HEALTHOS_RESTORE_FILE HEALTHOS_RESTORE_PLUGINS MAKEFLAGS MAKEOVERRIDES MFLAGS; \
	exec python3 "$$@"
