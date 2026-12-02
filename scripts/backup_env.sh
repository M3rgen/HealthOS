#!/usr/bin/env bash
# Shared backup settings reader; never execute the settings file.

file_value() {
  # Read settings without sourcing secrets. Compose comments in unquoted values
  # need preceding whitespace; a # inside quotes or inside a word is literal.
  [ -r "$1" ] || return 0
  awk -v key="$2" '
    match($0, "^[[:space:]]*(export[[:space:]]+)?" key "[[:space:]]*=") {
      raw = substr($0, RLENGTH + 1)
      value = raw
      sub(/^[[:space:]]+/, "", value)
      quote = substr(value, 1, 1)
      if (quote == "\047" || quote == "\042") {
        result = ""
        for (i = 2; i <= length(value); i++) {
          c = substr(value, i, 1)
          if (c == quote) break
          if (c == "\\" && substr(value, i + 1, 1) == quote) c = substr(value, ++i, 1)
          result = result c
        }
      } else {
        value = raw
        sub(/[[:space:]]+#.*$/, "", value)
        sub(/^[[:space:]]+/, "", value)
        sub(/[[:space:]]+$/, "", value)
        result = value
      }
      found = 1
    }
    END { if (found) printf "%s", result }
  ' "$1"
}

system_backup_python() {
  # Use the actual system executable. Debian's python3 symlink is skipped in
  # favor of its root-owned versioned binary. Never look in PATH or a venv.
  local candidate
  for candidate in /usr/bin/python3 /usr/bin/python3.[0-9]*; do
    [[ "${candidate##*/}" =~ ^python3(\.[0-9]+)?$ ]] || continue
    [ -x "$candidate" ] && backup_root_path "$candidate" -f || continue
    if "$candidate" -I -B -S -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  echo "healthos-backup: requires a root-owned system Python 3.11+ in /usr/bin, with no group or other write access" >&2
  return 1
}

backup_root_path() {
  local parent mode
  if [ "$1" != / ]; then
    parent="${1%/*}"
    backup_root_path "${parent:-/}" -d || return 1
  fi
  [ ! -L "$1" ] || return 1
  if [ "$2" = -d ]; then [ -d "$1" ] || return 1; else [ -f "$1" ] || return 1; fi
  mode="$(/usr/bin/stat -c '%u %a' -- "$1")" || return 1
  case "$mode" in "0 "*[0145][0145]) return 0 ;; *) return 1 ;; esac
}

backup_stat() {
  # UID, octal access mode and link count, without following symlinks.
  stat -c '%u %a %h' -- "$1" 2>/dev/null || stat -f '%u %OLp %l' "$1"
}

open_shell_status_lock() {
  # Run inside the status directory, pinned by the subshell's cwd. Only its
  # owner can replace the entry between the checks and the non-truncating open.
  local owner mode links listing
  read -r owner mode links < <(backup_stat .) || return 1
  [ "$owner" = "$EUID" ] || return 1
  case "$mode" in *[0145][0145]) ;; *) return 1 ;; esac
  if [ "$(uname -s)" = Darwin ]; then
    # macOS ACLs can grant writes even when the mode bits forbid them.
    listing="$(ls -lde .)" || return 1
    [[ "$listing" != *$'\n'* ]] || return 1
  fi
  chmod 755 . || return 1
  if [ ! -L .writer.lock ] && [ ! -e .writer.lock ]; then
    (set -C; : > .writer.lock) || { [ ! -L .writer.lock ] && [ -f .writer.lock ]; } || return 1
  fi
  [ ! -L .writer.lock ] && [ -f .writer.lock ] || return 1
  read -r owner mode links < <(backup_stat .writer.lock) || return 1
  [ "$owner" = "$EUID" ] && [ "$links" = 1 ] || return 1
  if command -v flock >/dev/null; then
    exec 9<>.writer.lock || return 1
    flock -x 9 || return 1
  fi
}
