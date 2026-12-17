#!/usr/bin/env bash
# Runs deploy/systemd/healthos-backup.service for real: a transient unit built from the shipped
# file and its custom-backup-path drop-in (installation paths rewritten to throwaway paths)
# against a disposable PostgreSQL, with the ownership DEPLOYMENT.md leaves behind.
#
#   make test-backup-unit        (Linux with systemd and sudo, or macOS through Colima)
#
# Needs: systemd as PID 1, a non-root deploy user with passwordless sudo,
# Docker with Compose, system Python 3.11+, age, age-keygen, gpg and gpgconf.
# Everything it creates is synthetic and removed afterwards: its own Compose project and
# volumes, the transient unit and one directory under /opt (or /srv, /var/lib; see below).
# Exit 0: passed. Exit 1: a check failed. Exit 2: this host cannot run the test.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"

if [ "$(uname -s)" = Darwin ]; then
  command -v colima >/dev/null || {
    echo "verify_backup_unit: on macOS this needs a running Colima VM" >&2
    exit 2
  }
  # The repository must sit under a path Colima shares (the home directory by default).
  exec colima ssh -- bash "$ROOT/scripts/verify_backup_unit.sh" "$@"
fi

die() {
  echo "verify_backup_unit: $*" >&2
  exit 2
}

for tool in systemd-run systemctl sudo docker python3 age age-keygen gpg gpgconf; do
  command -v "$tool" >/dev/null || die "$tool is required"
done
[ "$(ps -o comm= 1)" = systemd ] || die "systemd is not PID 1 on this host"
[ "$(id -u)" -ne 0 ] || die "run as the deploy user, with passwordless sudo"
sudo -n true 2>/dev/null || die "passwordless sudo is required"
docker compose version >/dev/null 2>&1 || die "the Docker Compose plugin is required"

# A current-only run cannot qualify as an upgrade-compatibility result. The older producer is a
# frozen copy in the checkout, so neither git history nor a full clone is needed.
BASELINE="$ROOT/tests/fixtures/pre_inventory_producer"
for file in backup.sh backup_env.sh backup_files.py write_backup_status.py; do
  [ -f "$BASELINE/$file" ] || die "the pre-inventory producer fixture is missing $BASELINE/$file"
done
id="$$-$(python3 -c 'import secrets; print(secrets.token_hex(4))')"
project="healthos-unit-$id"
unit="healthos-backup-test-$id"
# Not under a shared folder (the checks need real Linux ownership and modes) nor under /tmp or
# /var/tmp, which the unit's PrivateTmp hides. The unit refuses a checkout below any directory
# that is not root-owned or that group or others can write, and GitHub's Ubuntu image makes /opt
# mode 777, so take the first candidate whose whole path the unit would trust.
root_only() {
  local dir="$1" owner mode
  while :; do
    [ ! -L "$dir" ] || return 1
    read -r owner mode < <(stat -c '%u %a' -- "$dir") || return 1
    [ "$owner" = 0 ] || return 1
    case "$mode" in *[0145][0145]) ;; *) return 1 ;; esac
    [ "$dir" != / ] || return 0
    dir="$(dirname -- "$dir")"
  done
}
parent=""
for candidate in /opt /srv /var/lib; do
  if [ -d "$candidate" ] && root_only "$candidate"; then
    parent="$candidate"
    break
  fi
done
[ -n "$parent" ] || die "no root-only directory among /opt, /srv and /var/lib for the checkout"
base="$(sudo mktemp -d "$parent/healthos-unit.XXXXXX")"
sudo chown "$(id -u):$(id -g)" "$base"
chmod 755 "$base"
app="$base/healthos"
etc="$base/etc-healthos"
SOURCE_UNIT="$ROOT/deploy/systemd/healthos-backup.service"
SOURCE_OVERRIDE="$ROOT/deploy/systemd/healthos-backup-paths.conf.example"
failed=0

compose() { (cd "$app" && docker compose "$@"); }

cleanup() {
  local rc=$?
  trap - EXIT
  sudo systemctl stop "$unit.service" >/dev/null 2>&1 || true
  sudo systemctl reset-failed "$unit.service" >/dev/null 2>&1 || true
  if [ -f "$app/docker-compose.yml" ]; then
    compose down -v --remove-orphans --timeout 1 >/dev/null 2>&1 || true
  fi
  if sudo test -d "$etc/gpg-probe"; then
    sudo gpgconf --homedir "$etc/gpg-probe" --kill gpg-agent >/dev/null 2>&1 || true
  fi
  sudo rm -rf "$base"
  exit "$rc"
}
trap cleanup EXIT

note() { printf '\n=== %s\n' "$*"; }
ok() { printf 'ok: %s\n' "$*"; }
bad() {
  printf 'FAILED: %s\n' "$*" >&2
  failed=1
}

note "stage: repository files, .env and backup-status as the deploy user (DEPLOYMENT steps 2, 4)"
mkdir -p "$app"
tar -C "$ROOT" -cf - --exclude='__pycache__' app scripts docker-compose.yml docker-compose.garmin.yml \
  | tar -C "$app" -xf -
for file in backup.sh backup_env.sh backup_files.py write_backup_status.py; do
  cp -- "$BASELINE/$file" "$app/scripts/$file"
done
secret() { python3 -c 'import secrets; print(secrets.token_hex(32))'; }
cat >"$app/.env" <<EOF
COMPOSE_PROJECT_NAME=$project
HEALTHOS_SOURCES=none
POSTGRES_PASSWORD=$(secret)
POSTGRES_APP_USER=healthos_app
POSTGRES_APP_PASSWORD=$(secret)
APP_UI_TOKEN=$(secret)
EOF
chmod 600 "$app/.env"
install -d -m 755 "$app/backup-status"
ls -ld "$app/.env" "$app/backup-status"

note "stage: backup key material under $etc (DEPLOYMENT step 8)"
age-keygen -o "$base/identity.age" 2>/dev/null
chmod 600 "$base/identity.age"
recipient="$(age-keygen -y "$base/identity.age")"
sudo install -d -m 700 "$etc"
printf 'BACKUP_AGE_RECIPIENT=%s\nBACKUP_MIN_FREE_MB=1\n' "$recipient" \
  | sudo tee "$etc/backup.env" >/dev/null
sudo chmod 600 "$etc/backup.env"

note "stage: disposable PostgreSQL with one synthetic row"
compose up -d --wait postgres
compose exec -T postgres psql -U health -d health -v ON_ERROR_STOP=1 -q \
  -c "CREATE TABLE unit_probe (id integer PRIMARY KEY)" -c "INSERT INTO unit_probe VALUES (1)" \
  -c "CREATE TABLE manual_measurements (id integer PRIMARY KEY)" \
  -c "CREATE TABLE alembic_version (version_num varchar(32) PRIMARY KEY)" \
  -c "INSERT INTO alembic_version VALUES ('unit-test')"

note "stage: put the backup program and its ancestor directories under root ownership"
sudo chown root:root "$base" "$app"
sudo chmod go-w "$base" "$app"
sudo chown root:root "$app/scripts" "$app/scripts/"{backup.sh,backup_env.sh,backup_files.py,write_backup_status.py}
sudo chmod go-w "$app/scripts" "$app/scripts/"{backup.sh,backup_env.sh,backup_files.py,write_backup_status.py}
[ -w "$app/app/__init__.py" ] || die "the staged application should still be writable by the deploy user"

# The shipped unit, rewritten only where the paths differ. The test owns no copy of its options.
rewrite() {
  sed -e "s#/opt/healthos#$app#g" -e "s#/etc/healthos#$etc#g" \
    -e "s#/srv/healthos-backups#$base/custom-backups#g"
}
properties=()
exec_start=()
load_properties() {
  local line property name continued="" gnupg_home=""
  local kept=()
  while IFS= read -r line; do
    if [[ "$line" = *\\ ]]; then
      continued="$continued${line%\\} "
      continue
    fi
    line="$continued$line"
    continued=""
    case "$line" in
      '' | '#'* | '['*) continue ;;
      ExecStart=*) read -r -a exec_start <<<"${line#ExecStart=}" ;;
      Environment=GNUPGHOME=*)
        [[ "$line" = 'Environment=GNUPGHOME=%t/healthos-backup-gnupg' ]] \
          || die "GNUPGHOME must use %t/healthos-backup-gnupg"
        # The transient D-Bus Environment property takes literal values. This runs as a system unit.
        gnupg_home="Environment=GNUPGHOME=/run/healthos-backup-gnupg"
        properties+=(-p "$gnupg_home") ;;
      ExecCondition=*)
        # Transient command properties take literal argv; unit files escape percent signs.
        properties+=(-p "${line//%%/%}") ;;
      ExecStartPre= | ReadWritePaths=)
        # systemd empty assignments reset these lists when applying a drop-in.
        name="${line%=}"
        kept=()
        for property in "${properties[@]}"; do
          case "$property" in -p | "$name="*) continue ;; esac
          kept+=(-p "$property")
        done
        properties=("${kept[@]}") ;;
      *) properties+=(-p "$line") ;;
    esac
  done
  if [ "${1:-}" = backup ] && [ -z "$gnupg_home" ]; then die "no GNUPGHOME in $SOURCE_UNIT"; fi
}
load_properties backup < <(rewrite <"$SOURCE_UNIT")
[ "${#exec_start[@]}" -gt 0 ] || die "no ExecStart in $SOURCE_UNIT"

run_unit() {
  # run_unit SUFFIX COMMAND...: one transient run, under the unit's own options.
  local suffix="$1"
  shift
  sudo systemd-run --quiet --wait --collect --pipe --unit="$unit-$suffix" \
    "${properties[@]}" "$@"
}

journal_of() { sudo journalctl -q --no-pager -o cat -u "$unit-$1.service" | tail -n 30; }

check_status_published() {
  # read_backup_status is the function behind GET /health/backup.
  local report
  if report="$(python3 -I -c '
import sys
sys.path.insert(0, sys.argv[1])
from scripts.write_backup_status import read_backup_status
from pathlib import Path
status = read_backup_status(Path(sys.argv[2]))
assert status["status"] == "available", status
assert status["last_attempt"]["result"] == "success", status
assert status["last_success_at"] == status["last_attempt"]["timestamp"], status
print(status)
' "$app" "$app/backup-status/status.json" 2>&1)"; then
    ok "/health/backup would report: $report"
  else
    bad "status.json does not report a success: $report"
  fi
}

check_unit_restore() {
  local dump="$1" restored
  if restored="$(
    exec 2>&1
    cd "$app"
    case "$dump" in
      *.gpg) sudo env GNUPGHOME="$etc/gpg-probe" BACKUP_ENV_FILE="$etc/backup.env" \
        bash scripts/restore.sh "$dump" unit_restore ;;
      *) BACKUP_AGE_IDENTITY="$base/identity.age" BACKUP_ENV_FILE="$etc/backup.env" \
        bash scripts/restore.sh "$dump" unit_restore ;;
    esac
  )"; then
    printf '%s\n' "$restored" | grep -Eq '^unit_probe[[:space:]]+1[[:space:]]+1[[:space:]]+equal' \
      && ok "restored row count matches" || bad "restored data does not match: $restored"
  else
    bad "restore failed: $restored"
  fi
}

check_inventory_pair() {
  local dump="$1" companion dir basename identity
  case "$dump" in /*) ;; *) dump="$app/$dump" ;; esac
  basename="${dump##*/}"
  dir="${dump%/*}"
  companion="$dir/inventory-$basename.json.${dump##*.}"
  identity="$(compose exec -T postgres psql -U health -d health -XAt \
    -c 'SELECT system_identifier::text FROM pg_catalog.pg_control_system()')"
  if ! sudo python3 -I -B -S - "$app" "$base/identity.age" "$dump" "$companion" "$identity" "$etc" <<'PY'
import hashlib
import os
import runpy
import stat
import subprocess
import sys
from io import BytesIO
from pathlib import Path

app, key, dump, companion, identity, etc = sys.argv[1:]
read_inventory = runpy.run_path(os.path.join(app, "scripts", "backup_files.py"))["read_inventory"]

if dump.endswith(".age"):
    decrypt = ["age", "--decrypt", "--identity", key]
else:
    decrypt = [
        "gpg", "--homedir", os.path.join(etc, "gpg-probe"), "--batch", "--quiet",
        "--pinentry-mode", "loopback", "--passphrase-file", os.path.join(etc, "symmetric.key"),
        "--decrypt",
    ]
plaintext = subprocess.check_output([*decrypt, dump])
document = read_inventory(BytesIO(subprocess.check_output([*decrypt, companion])))
assert plaintext.startswith(b"PGDMP")
assert document["dump_bytes"] == len(plaintext)
assert document["dump_sha256"] == hashlib.sha256(plaintext).hexdigest()
assert document["source_system_identifier"] == identity
assert document["source_database_name"] == "health"
assert document["alembic_heads"] == ["unit-test"]
assert {(row["schema"], row["name"]): row["rows"] for row in document["tables"]} == {
    ("public", "alembic_version"): 1, ("public", "manual_measurements"): 0,
    ("public", "unit_probe"): 1,
}
assert all(stat.S_IMODE(os.stat(path).st_mode) == 0o600 for path in (dump, companion))
assert not list(Path(dump).parent.glob("*.partial"))
PY
  then
    bad "could not validate the encrypted dump and its inventory"
  else
    ok "same-snapshot pair decrypts and matches the disposable source"
  fi
}

note "run 1: first scheduled run, nothing but what the documentation prepared"
if run_unit runtime-directory /bin/sh -c '[ "$GNUPGHOME" = "$RUNTIME_DIRECTORY" ] && [ -d "$GNUPGHOME" ]'; then
  ok "GNUPGHOME matches the runtime directory"
else
  bad "GNUPGHOME does not match the runtime directory"
  journal_of runtime-directory >&2
fi
first_dump=""
if first_dump="$(run_unit first "${exec_start[@]}")"; then
  ok "unit exited 0"
else
  bad "unit failed"
  journal_of first >&2
fi
dumps="$(sudo find "$app/backups" -maxdepth 1 -name 'health-*.dump.age' 2>/dev/null | wc -l | tr -d ' ')"
[ "$dumps" = 1 ] && ok "one encrypted dump written" || bad "expected one dump, found $dumps"
check_status_published
sudo stat -c '%U %a %n' "$app/backups" "$app/backup-status" "$app/backup-status/status.json" 2>&1 || true
mode="$(stat -c '%a' "$app/backup-status/status.json" 2>/dev/null || echo unreadable)"
[ "$mode" = 644 ] && ok "status.json is readable by the app container" \
  || bad "status.json mode is $mode, the app (UID 10001) needs 644"
[ -n "$(stat -c '%U' "$app/.env" | grep -v '^root$')" ] && ok ".env stayed with the deploy user" \
  || bad ".env was given to root"
[ "$(stat -c '%a' "$app/.env")" = 600 ] && ok ".env is still mode 600" || bad ".env mode changed"

note "restore the first unit's dump with the existing scratch reader"
if [ -n "$first_dump" ]; then
  check_unit_restore "$first_dump"
else
  bad "the first unit did not print a dump path"
fi
dumps_expected=1
if [ -n "$first_dump" ]; then
  case "$first_dump" in /*) baseline_dump="$first_dump" ;; *) baseline_dump="$app/$first_dump" ;; esac
  first_companion="${baseline_dump%/*}/inventory-${baseline_dump##*/}.json.age"
  if sudo test -e "$first_companion"; then bad "the older producer emitted an inventory"; fi
fi
note "upgrade only the two checked scripts and run under the same unit properties"
sudo install -o root -g root -m 755 "$ROOT/scripts/backup.sh" "$app/scripts/backup.sh"
sudo install -o root -g root -m 644 "$ROOT/scripts/backup_files.py" "$app/scripts/backup_files.py"
if upgraded_dump="$(run_unit upgraded "${exec_start[@]}")"; then
  check_inventory_pair "$upgraded_dump"
  check_unit_restore "$upgraded_dump"
  check_status_published
  dumps_expected=2
else
  bad "the two-script upgrade failed under the original unit"
  journal_of upgraded >&2
fi

note "guard: root must refuse a group-writable or deploy-owned Python helper"
helper="$app/scripts/backup_files.py"
for problem in group-writable deploy-owned; do
  case "$problem" in
    group-writable)
      sudo chown "root:$(id -g)" "$helper"
      sudo chmod g+w "$helper" ;;
    deploy-owned) sudo chown "$(id -u):$(id -g)" "$helper" ;;
  esac
  [ -w "$helper" ] || die "the deploy user should be able to write the $problem helper"
  # With --pipe the condition's stderr reaches this script, not the journal; look in both.
  if output="$(run_unit "$problem" "${exec_start[@]}" 2>&1)"; then
    printf '%s\n' "$output"
    bad "unit accepted the $problem helper"
  # grep without -q reads to the end, so pipefail never sees an early-exit SIGPIPE.
  elif { printf '%s\n' "$output"; journal_of "$problem"; } \
    | grep -F "unsafe checkout path for $helper" >/dev/null; then
    ok "unit refused the $problem helper before running the backup"
  else
    bad "unit failed without the ownership guard diagnostic"
    printf '%s\n' "$output" >&2
    journal_of "$problem" >&2
  fi
  sudo chown root:root "$helper"
  sudo chmod go-w "$helper"
done
dumps="$(sudo find "$app/backups" -maxdepth 1 -name 'health-*.dump.age' | wc -l | tr -d ' ')"
[ "$dumps" = "$dumps_expected" ] && ok "neither rejected run wrote a dump" || bad "unexpected dump count: $dumps"

check_bare_unit_backup() {
  local fault="$1" report dump
  if report="$(run_unit "$fault" "${exec_start[@]}" 2>&1)"; then
    dump="$(printf '%s\n' "$report" | grep -Ex '(\./)?backups/health-[[:alnum:]-]+\.dump\.age' || true)"
    if [ -n "$dump" ] && printf '%s\n' "$report" | grep -F 'inventory unavailable' >/dev/null \
      && ! sudo test -e "$app/${dump%/*}/inventory-${dump##*/}.json.age"; then
      ok "inventory failure was reported and a standalone dump was published ($fault)"
    else
      bad "unexpected evidence after inventory failure ($fault)"
    fi
    [ -z "$dump" ] || check_unit_restore "$dump"
    check_status_published
  else
    bad "inventory failure prevented the ordinary dump ($fault)"
    printf '%s\n' "$report" >&2
  fi
}

note "evidence failures before and after the dump under the same unit"
sudo tee "$app/unit-standalone.yml" >/dev/null <<'YAML'
services:
  backup:
    command: ["unit-fallback-probe"]
YAML
printf 'COMPOSE_FILE=docker-compose.yml:unit-standalone.yml\n' | sudo tee -a "$etc/backup.env" >/dev/null
check_bare_unit_backup unsupported
printf 'BACKUP_AGE_RECIPIENT=%s\nBACKUP_MIN_FREE_MB=1\n' "$recipient" \
  | sudo tee "$etc/backup.env" >/dev/null

compose exec -T postgres psql -U health -d health -Xq -v ON_ERROR_STOP=1 \
  -c "ALTER SYSTEM SET log_statement = 'all'" -c 'SELECT pg_reload_conf()'
for ((attempt=0; attempt<50; attempt++)); do
  logging="$(compose exec -T postgres psql -U health -d health -XAt -c 'SHOW log_statement')"
  [ "$logging" != all ] || break
  sleep 0.1
done
[ "$logging" = all ] || die "disposable PostgreSQL did not enable statement logging"
query_count() {
  compose logs --no-color postgres | awk -v query="$1" 'index($0, query) { n++ } END { print n+0 }'
}
imports_before="$(query_count 'statement: SET TRANSACTION SNAPSHOT')"
reads_before="$(query_count 'statement: SELECT coalesce(json_agg(version_num)')"
compose exec -T postgres psql -U health -d health -Xq -v ON_ERROR_STOP=1 \
  -c "UPDATE alembic_version SET version_num = 'unit test!'"
check_bare_unit_backup invalid-inventory-revision
[ "$(query_count 'statement: SET TRANSACTION SNAPSHOT')" = "$((imports_before + 1))" ] \
  || bad "the post-dump fault did not import the snapshot with pg_dump"
[ "$(query_count 'statement: SELECT coalesce(json_agg(version_num)')" = "$((reads_before + 1))" ] \
  || bad "the post-dump fault did not reach the revision query"
compose exec -T postgres psql -U health -d health -Xq -v ON_ERROR_STOP=1 \
  -c "UPDATE alembic_version SET version_num = 'unit-test'"

note "repeat the upgraded unit backup and scratch restore with symmetric GPG"
sudo install -d -m 700 "$etc/gpg-probe"
sudo install -m 600 /dev/null "$etc/symmetric.key"
secret | sudo tee "$etc/symmetric.key" >/dev/null
printf 'BACKUP_KEY_FILE=%s\nBACKUP_MIN_FREE_MB=1\n' "$etc/symmetric.key" \
  | sudo tee "$etc/backup.env" >/dev/null
if gpg_dump="$(run_unit gpg "${exec_start[@]}")" && [[ "$gpg_dump" == *.dump.gpg ]]; then
  check_inventory_pair "$gpg_dump"
  check_unit_restore "$gpg_dump"
  check_status_published
else
  bad "the upgraded unit did not publish a symmetric GPG dump"
  journal_of gpg >&2
fi
printf 'BACKUP_AGE_RECIPIENT=%s\nBACKUP_MIN_FREE_MB=1\n' "$recipient" \
  | sudo tee "$etc/backup.env" >/dev/null

note "run 2: earlier backup made by the deploy user with make backup, then the timer"
sudo rm -rf "$app/backups" "$app/backup-status"
sudo install -d -o "$(id -u)" -g "$(id -g)" -m 700 "$app/backups"
sudo install -d -o "$(id -u)" -g "$(id -g)" -m 755 "$app/backup-status"
printf 'older synthetic dump\n' >"$app/backups/health-20200101T000000Z.dump.age"
chmod 600 "$app/backups/health-20200101T000000Z.dump.age"
printf '{"result":"success","timestamp":"2020-01-01T00:00:00Z"}\n' >"$app/backups/last-backup-status.json"
chmod 600 "$app/backups/last-backup-status.json"
: >"$app/backup-status/.writer.lock"
before="$(sha256sum "$app/backups/health-20200101T000000Z.dump.age" | cut -d' ' -f1)"
if run_unit second "${exec_start[@]}"; then
  ok "unit exited 0 with deploy-owned directories already in place"
else
  bad "unit failed on deploy-owned directories"
  journal_of second >&2
fi
after="$(sudo sha256sum "$app/backups/health-20200101T000000Z.dump.age" | cut -d' ' -f1)"
[ "$before" = "$after" ] && ok "the older dump is byte for byte unchanged" || bad "the older dump changed"
dumps="$(sudo find "$app/backups" -maxdepth 1 -name 'health-*.dump.age' 2>/dev/null | wc -l | tr -d ' ')"
[ "$dumps" = 2 ] && ok "the new dump sits beside it" || bad "expected two dumps, found $dumps"
check_status_published

note "probe: what the main process can and cannot reach under the same options"
probe='
set -u
grep -q "^CapEff:[[:space:]]*0000000000000000$" /proc/self/status && echo "ok: no effective capabilities" || { echo "FAILED: capabilities present"; exit 1; }
env_file="$PWD/.env"
if cat "$env_file" >/dev/null 2>&1; then echo "FAILED: the project .env is readable directly"; exit 1; fi
echo "ok: the deploy-owned .env is not readable directly"
test -r "$CREDENTIALS_DIRECTORY/healthos.env" && echo "ok: the private credential copy is readable" || { echo "FAILED: no credential copy"; exit 1; }
'
if run_unit probe /bin/sh -c "$probe"; then
  ok "sandbox holds"
else
  bad "sandbox probe failed"
fi

note "custom directory: apply the documented drop-in without weakening the sandbox"
custom="$base/custom-backups"
printf 'BACKUP_HOST_DIR=%s\n' "$custom" >>"$app/.env"
printf 'BACKUP_HOST_DIR=%s\n' "$custom" | sudo tee -a "$etc/backup.env" >/dev/null
load_properties < <(rewrite <"$SOURCE_OVERRIDE")
custom_probe="$probe"'
test -w "$1" || { echo "FAILED: the custom backup directory is not writable"; exit 1; }
if test -w "$2"; then echo "FAILED: the old backup directory is still writable"; exit 1; fi
echo "ok: only the custom backup directory is writable"
'
for attempt in custom-first custom-again; do
  if run_unit "$attempt" "${exec_start[@]}"; then
    ok "unit exited 0 with BACKUP_HOST_DIR outside the checkout ($attempt)"
  else
    bad "unit failed with the custom backup directory ($attempt)"
    journal_of "$attempt" >&2
  fi
  check_status_published
done
if run_unit custom-probe /bin/sh -c "$custom_probe" -- "$custom" "$app/backups"; then
  ok "custom-directory sandbox holds"
else
  bad "custom-directory sandbox probe failed"
fi
dumps="$(sudo find "$custom" -maxdepth 1 -name 'health-*.dump.age' 2>/dev/null | wc -l | tr -d ' ')"
[ "$dumps" = 2 ] && ok "both custom-directory dumps are retained" || bad "expected two custom dumps, found $dumps"
sudo python3 -c '
import json, sys
from pathlib import Path
directory = Path(sys.argv[1])
status = json.loads((directory / "last-backup-status.json").read_text())
assert status["result"] == "success", status
assert Path(status["file"]).parent == directory, status
' "$custom" && ok "detailed status points at the custom directory" || bad "custom status is invalid"
unchanged="$(sudo sha256sum "$app/backups/health-20200101T000000Z.dump.age" | cut -d' ' -f1)"
[ "$unchanged" = "$after" ] && ok "the original backup remains unchanged" || bad "the original backup changed"
dumps="$(sudo find "$app/backups" -maxdepth 1 -name 'health-*.dump.age' | wc -l | tr -d ' ')"
[ "$dumps" = 2 ] && ok "no further dump went to the old directory" || bad "the old backup directory was used"

echo
if [ "$failed" -ne 0 ]; then
  echo "verify_backup_unit: FAILED" >&2
  exit 1
fi
echo "verify_backup_unit: passed"
