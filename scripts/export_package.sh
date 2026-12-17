#!/usr/bin/env bash
# Stream the full archive from an existing Compose app to private host storage.
set -euo pipefail
umask 077

fail() {
  printf '%s\n' "$2" >&2
  exit "$1"
}

usage() {
  fail 2 'Usage / Kullanım: export_package.sh OUTPUT [--age-recipient RECIPIENT] [--no-location] [--no-derived] [--reserve-bytes N]'
}

printf '%s\n' 'This package contains all your personal data. / Bu paket tüm kişisel verilerinizi içerir.' >&2
[[ $# -gt 0 && $1 != -* && $1 != */ ]] || usage
output=$1
shift
recipient=
reserve=
flags=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --no-location|--no-derived)
      flags+=("$1")
      shift
      ;;
    --age-recipient)
      [[ $# -ge 2 && -n $2 && $2 != -* && -z $recipient ]] || usage
      recipient=$2
      shift 2
      ;;
    --reserve-bytes)
      [[ $# -ge 2 && $2 =~ ^0*[1-9][0-9]*$ && -z $reserve ]] || usage
      reserve=$2
      shift 2
      ;;
    *) usage ;;
  esac
done

name=${output##*/}
[[ -n $name && $name != . && $name != .. ]] || usage
directory=$(CDPATH='' cd -- "$(dirname -- "$output")" 2>/dev/null && pwd -P) ||
  fail 1 'Destination directory is unavailable. / Hedef dizine erişilemiyor.'
output=${directory%/}/$name
[[ ! -e $output && ! -L $output ]] ||
  fail 1 'Destination already exists. / Hedef zaten var.'
command -v python3 >/dev/null ||
  fail 1 'python3 is required on the host. / Ana makinede python3 gerekli.'
if [[ -n $recipient ]]; then
  command -v age >/dev/null ||
    fail 1 'age is required on the host. / Ana makinede age gerekli.'
  age -r "$recipient" </dev/null >/dev/null 2>&1 ||
    fail 2 'Invalid age recipient. / age alıcısı geçersiz.'
  printf '%s\n' 'Output encryption: age. / Çıktı şifrelemesi: age.' >&2
else
  printf '%s\n' 'Output is an unencrypted ZIP. / Çıktı şifrelenmemiş ZIP dosyasıdır.' >&2
fi

worker=
temporary=
token=
stop_container_export() {
  python3 - "$token" <<'PY' >/dev/null 2>&1 || true
import subprocess
import sys

stop = r"""
import os
import signal
import sys
from pathlib import Path

token = sys.argv[1].encode()
command = [b"/app/.venv/bin/python", b"/app/.venv/bin/healthos", b"export-package"]
for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
    try:
        fd = os.pidfd_open(int(cmdline.parent.name))
        try:
            argv = cmdline.read_bytes().split(b"\x00")
            option = 4 if argv[3:4] == [b"--plan"] else 3
            if argv[:3] == command and argv[option:option + 2] == [b"--run-token", token]:
                signal.pidfd_send_signal(fd, signal.SIGTERM)
        finally:
            os.close(fd)
    except OSError:
        pass
"""
try:
    subprocess.run(
        ["docker", "compose", "exec", "-T", "app", "python", "-c", stop, sys.argv[1]],
        stdin=subprocess.DEVNULL, timeout=3, check=False,
    )
except (OSError, subprocess.TimeoutExpired):
    pass
PY
}
cleanup() {
  local status=$?
  trap '' HUP INT TERM
  if [[ $status != 0 && -n $token ]]; then
    stop_container_export
  fi
  if [[ -n $temporary ]]; then
    rm -f -- "$temporary"
  fi
  return "$status"
}
stop_worker() {
  trap '' HUP INT TERM
  # Before the fork, nothing runs to stop. During it, signals wait until worker is set.
  local group=$worker
  if [[ -n $group ]]; then
    kill -TERM -- "-$group" 2>/dev/null || true
    kill -CONT -- "-$group" 2>/dev/null || true
    wait "$group" 2>/dev/null || true
  fi
}
interrupted() {
  stop_worker
  fail "$1" 'Export interrupted. / Dışa aktarım kesildi.'
}
stream_failed() {
  fail 1 'Export stream failed. / Dışa aktarım akışı başarısız oldu.'
}
defer() {
  deferred=$1
}
# The handler named by $1 is fixed when the trap is set, on purpose.
# shellcheck disable=SC2064
on_signals() {
  trap "$1 129" HUP
  trap "$1 130" INT
  trap "$1 143" TERM
}
trap cleanup EXIT
on_signals interrupted

produce() {
  set +m
  local plan
  plan=$(docker compose exec -T app healthos export-package --plan --run-token "$token" "${flags[@]+"${flags[@]}"}" </dev/null) ||
    fail 2 'Export plan failed. / Dışa aktarım planı alınamadı.'
  python3 -c '
import json
import os
import subprocess
import sys

directory, reserve = sys.argv[1:]
try:
    upper = json.load(sys.stdin)["upper_disk_bytes"]
    if upper is not None and (type(upper) is not int or upper < 0):
        raise ValueError
    available = int(subprocess.check_output(
        ["df", "-Pk", directory], env={**os.environ, "LC_ALL": "C"}
    ).splitlines()[-1].split(maxsplit=5)[3]) * 1024
    reserved = int(reserve or "0")
except (KeyError, IndexError, OSError, TypeError, ValueError, subprocess.SubprocessError):
    sys.exit("Cannot read the disk estimate or free space. / Disk tahmini veya boş alan okunamadı.")
if upper is None and not reserved:
    sys.exit("Unknown estimate. Supply --reserve-bytes. / Tahmin bilinmiyor. --reserve-bytes verin.")
if available <= max(upper or 0, reserved) + 1024**3:
    sys.exit("Insufficient free space on the destination. / Hedefte yeterli boş alan yok.")
' "$directory" "$reserve" <<< "$plan" || return 1
  if [[ -n $recipient ]]; then
    exec python3 -c '
import subprocess
import sys

temporary, recipient, *command = sys.argv[1:]
status = 1
try:
    with open(temporary, "wb") as output, subprocess.Popen(
        command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
    ) as producer:
        try:
            with subprocess.Popen(
                ["age", "-r", recipient], stdin=producer.stdout, stdout=output,
            ) as encryptor:
                producer.stdout.close()
                if encryptor.wait() == 0:
                    status = producer.wait()
        finally:
            # Stop a quiet producer before Popen waits for it on context exit.
            if producer.returncode is None:
                producer.kill()
except OSError as error:
    print(error, file=sys.stderr)
sys.exit(int(status != 0))
' "$temporary" "$recipient" docker compose exec -T app healthos export-package --run-token "$token" "${flags[@]+"${flags[@]}"}"
  else
    docker compose exec -T app healthos export-package --run-token "$token" "${flags[@]+"${flags[@]}"}" </dev/null > "$temporary"
  fi || return 1
}

temporary=$(mktemp "${directory%/}/.healthos-export.partial.XXXXXXXX") ||
  fail 1 'Could not create a private temporary file. / Özel geçici dosya oluşturulamadı.'
python3 - "$temporary" <<'PY' 2>/dev/null ||
import os
import sys

temporary = sys.argv[1]
probe = temporary + ".link"
os.link(temporary, probe)
os.unlink(probe)
PY
  fail 1 'Hard links are required on the destination. / Hedefte sabit bağlantı desteği gerekli.'
token=$(python3 -c 'import secrets; print(secrets.token_hex(16))') ||
  fail 1 'Could not create an export run token. / Dışa aktarım işlem belirteci oluşturulamadı.'
# Put the producer and encryptor in a separate process group so a trap can stop both.
# Bash forms a job's group from both sides of the fork. When the child's own setpgid
# loses that race (macOS under load) it prints "child setpgid (PID to PID): Operation not
# permitted" although the parent's call has formed the group. So job control covers this
# fork only, the child forks with a silent stderr and takes the real one back before
# produce runs, and a signal in that window is handled once stderr is back.
deferred=
on_signals defer
{
  set -m
  produce 2>&3 3>&- &
  worker=$!
  set +m
} 3>&2 2>/dev/null
on_signals interrupted
[[ -z $deferred ]] || interrupted "$deferred"
wait "$worker" || {
  # A plan failure already reported its own message.
  [[ $? != 2 ]] || exit 1
  stream_failed
}
worker=

python3 - "$temporary" "$output" <<'PY' ||
import os
import sys

temporary, output = sys.argv[1:]
try:
    with open(temporary, "r+b") as file:
        if not os.fstat(file.fileno()).st_size:
            raise OSError
        os.fsync(file.fileno())
    os.link(temporary, output)
except FileExistsError:
    sys.exit("Destination already exists. / Hedef zaten var.")
except OSError:
    sys.exit("Could not publish the package. / Paket kaydedilemedi.")
try:
    directory_fd = os.open(os.path.dirname(output), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
except OSError:
    print(
        "Package written, but its directory entry could not be confirmed on disk. / "
        "Paket yazıldı ancak dizin kaydının diske yazıldığı doğrulanamadı.",
        file=sys.stderr,
    )
PY
  exit 1

printf '%s\n' 'Package saved. / Paket kaydedildi.' >&2
printf '%s\n' "$output"
