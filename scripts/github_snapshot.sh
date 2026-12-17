#!/usr/bin/env bash
# Build the GitHub `main` snapshot: one commit whose tree is a source revision's tree merged
# with every GitHub-only extension branch, minus the paths listed in the local git config, on
# top of the snapshot branch. The published history is a chain of such snapshots: a commit
# pushed to GitHub is a snapshot whose parent, if any, is the previously published snapshot,
# never a commit of the private history; only the first snapshot of a new public history
# (--initial-root) has no parent.
#
#   bash scripts/github_snapshot.sh [options]
#
#   --source <rev>          tree to publish (default: healthos.sourceBranch, else dev)
#   --branch <name>         snapshot branch, fast-forwarded to the new commit
#                           (default: healthos.githubBranch, else github-main)
#   --no-extensions         publish the source tree alone, without the GitHub-only extensions
#   --override <path>=<rev> take <path> from <rev> instead of the merged tree (repeatable);
#                           a stopgap until the change reaches the source branch
#   -m, --message <text>    commit message
#                           (default: first CHANGELOG.md version section, heading and body)
#   --allow-references      update the branch even if the tree still names an excluded file
#                           (recorded in the receipt as waived-by-builder-option)
#   --dry-run               build the tree, run the checks and print the diff, but create no commit
#   --initial-root          create the first snapshot of a new public history: a commit without a
#                           parent on a snapshot branch that must not exist yet
#
# Messages retain a matching dev <sha7> source trace, append it if absent, and reject mismatches.
# The working tree and the real index are never touched: extensions are merged with
# `git merge-tree --write-tree` (git 2.38 or later) and the tree is assembled in a temporary
# index. Excluded paths, GitHub-only extensions and the commit identity live only in the local
# clone:
#   git config --add healthos.githubExclude <path>       # once per path, files or directories
#   git config --add healthos.githubExtension <branch>   # once per GitHub-only extension branch
#   git config --local --add healthos.githubForbidPattern <regex>  # case-insensitive ERE, repeatable
#   # If unset, the checker's built-in private-marker patterns apply; configured values win.
#   git config --local healthos.githubDataJsonLimit <bytes>  # 1..100000; only tightens the limit
#   git config --local --add healthos.githubDataForbidExtension <extension>  # adds a ban
#   git config healthos.githubAuthorName  <name>
#   git config healthos.githubAuthorEmail <address>
#
# Each GitHub-only extension branch is merged in turn (source + ext1, then + ext2, ...); a
# conflict stops the script: merge the source into the extension branch and resolve it there.
# A directory exclusion (written with or without a trailing slash) excludes everything under
# it. The reference check looks for a file's name and, as a whole word, its name without the
# extension (so `import helper` of an excluded `helper.py` is caught); for a directory it looks
# for its path. The final tree must have exactly one Alembic head in migrations/versions/.
#
# A real build runs only in the protected builder clone (docs/DEVELOPMENT.md): after every audit
# passed, scripts/github_snapshot_receipt.py creates the final commit itself, reads it back, signs a
# receipt for exactly that commit with the key named by the repository-local
# healthos.snapshotSigningKey under policy revision healthos.snapshotPolicy, and stores it in
# <git-common-dir>/healthos-snapshot-audit/. Only then, under a builder lock and an expected-parent
# check, the branch moves, only ever by a guarded `update-ref --no-deref`: a build whose snapshot
# branch is checked out in any worktree is refused before issuance (switch that worktree away),
# and so is one held by a rebase or bisect in progress in any worktree (`refuse_if_held`: every
# worktree admin record proves its state; names compare case- and normalisation-insensitively).
# Nothing is pushed. Dry runs, no-ops, failed audits and the temporary merge commits get no receipt.
#
# A refusal prints reason codes and counts only. Matching lines, tree paths, Alembic revisions and
# conflicts go to an owner-only file, <git-common-dir>/healthos-snapshot-diagnostics/<time>-<pid>.log,
# whose place the message names; GitHub-only extensions are named by their position in
# `git config --get-all healthos.githubExtension`. Every configuration value is read completely
# or the build stops. Two tree paths that one file system stores as one file (case, Unicode
# normalisation) stop it before anything is scanned.
#
# Maintainer runbooks and branch documentation are always excluded, including after path overrides.
# Gitleaks must be installed. Content and message checks also run with --dry-run.
# Data/export extensions, binary/envelope signatures and JSON over 100000 bytes stop publication.
# Coordinates in text files outside the invented-track box stop it too (github_location_checks.py).
# Only reviewed path + SHA-256 + provenance entries in github_snapshot_checks.py may pass;
# no option (including --allow-references) bypasses the data check or adds an allowance.
# Exit 0: branch updated, or nothing to do. Exit 1: a publication check rejected the tree/message,
# including an --override that brings back an excluded path. Exit 2: missing configuration, bad
# argument, missing extension branch, merge conflict, more than one Alembic head, an unreadable
# migrations or reference check, a failed receipt issuance, a branch that moved meanwhile or is
# symbolic, or an interruption. Exit 3: the run finished (a real build whose moved branch was read
# back, a dry run, or "nothing to do") but its review could not be printed; nothing is refused then.
# The snapshot branch is only ever read and written as the exact raw ref refs/heads/<branch>
# (`read_branch`, `update-ref --no-deref`): no name is resolved, a symbolic branch (unborn ones
# included) is refused, and a new root is created only where the branch was proven absent. After
# any refusal, check the exact ref (git show-ref --verify refs/heads/<branch>) and the receipt
# ledger before building again or pushing.
# Exclusive use: Git offers no lock that other Git commands honour across separate commands (on
# either ref backend), so a build needs the builder clone to itself: no other process may change
# its refs, symbolic refs or worktree checkouts until the build ends. The builder lock serialises
# builds only. A change by another writer is reported from what is read back, never prevented;
# the read-back after the move (the ID and the symbolic target in one row) is the final word.
set -euo pipefail
# Replacement objects never shape what is built, checked or signed.
export GIT_NO_REPLACE_OBJECTS=1

# --- Refusals ----------------------------------------------------------------------------------
# Every refusal goes through `refuse <code> [<number>]`, which prints one line from this fixed
# table, `github_snapshot: refused: <code>: <text>` ({n} in the text is the number) and, when it
# could write them, where the details are. Nothing a child program wrote, and nothing taken from
# an argument, a path, a ref, a commit or a file reaches stdout or stderr on the way: from the
# first command on, this script's own stdout and stderr go to its private work folder, and the
# details go to an owner-only file in the common Git directory. The review of a successful build
# is printed by `finish` only. tests/test_snapshot_refusals.py drives every entry.
# What a refusal says about state comes from STATES below, and only from what `observed_states`
# reads back when the line is printed: from the builder lock on, the snapshot branch against the
# commit this build started from (and the commit it made), and the receipt ledger against its
# files when the lock was taken. Before the lock no state is claimed. A signal (INT, TERM, HUP) is
# the refusal `interrupted`; a signal before the traps are set, or SIGKILL, may leave no line.
# Cleanup that fails after a refusal (the lock, the work folder) never changes its status or
# line: it is appended to the diagnostic file (best effort).
#   <code> <exit status> <text>
REFUSALS='
work-folder 2 cannot create a private work folder in TMPDIR
not-a-repository 2 run the builder inside its Git clone
python3-missing 2 python3 is needed to build a snapshot
bad-argument 2 an argument is unknown or lacks its value; see --help
setting-unreadable 2 a publication setting cannot be read completely
setting-has-control-characters 2 a publication setting holds control characters
no-exclusions 2 no healthos.githubExclude configured; refusing to publish the full tree
no-identity 2 set healthos.githubAuthorName and healthos.githubAuthorEmail
unknown-source 2 the source revision does not name a commit
unknown-branch 2 the snapshot branch does not exist; --initial-root starts a new one
branch-symbolic 2 the snapshot branch is a symbolic ref; it must be a branch of its own
initial-root-branch-exists 2 --initial-root needs a snapshot branch that does not exist yet
extension-missing 2 healthos.githubExtension entry {n} names no branch of its own with a readable commit
extension-conflict 2 extension {n} conflicts with the source; merge the source into extension {n} first and resolve there
extension-merge-failed 2 extension {n} cannot be merged into the source
git-read-failed 2 a Git read of the source or the snapshot failed
override-invalid 2 --override {n} is not <path>=<revision>
override-not-found 2 the path of --override {n} is not in its revision
excluded-path-reintroduced 1 an --override brought back {n} excluded path(s)
alembic-heads 2 the snapshot tree has {n} Alembic heads; add a merge migration on the extension branch whose down_revision is the tuple (<extension head>, <source head>); never edit an existing migration'"'"'s down_revision
alembic-check-failed 2 the Alembic heads check could not read the snapshot tree
changelog-unusable 2 the publication tree needs a readable CHANGELOG.md whose first version section has a heading and bullet list
message-rejected 1 the commit message holds a private branch name, a hash-shaped word or a dev trace that does not match the source
colliding-paths 1 {n} tree path(s) that would land on the file of another path (case, Unicode normalisation) or cannot be a file name
forbidden-pattern-invalid 2 a forbidden pattern is not a valid regular expression
forbidden-pattern 1 forbidden pattern in publication tree (content or path), {n} file(s)
data-setting-invalid 2 healthos.githubDataJsonLimit or healthos.githubDataForbidExtension is not valid
data-files 1 data files in publication tree, {n} finding(s)
locations 1 coordinates outside the fictional region in publication tree, {n} finding(s)
submodule-in-tree 1 the publication tree contains a submodule
scan-directory-mismatch 1 the scan directory does not hold every tree path as its own file
gitleaks-missing 2 gitleaks is required; install it before building a snapshot
gitleaks-rejected 1 gitleaks rejected the publication tree
gitleaks-timeout 2 gitleaks did not finish within its deadline
checker-failed 2 the publication checks stopped without a listed reason
reference-search-failed 2 cannot search the snapshot tree for references to excluded files
excluded-references 1 the snapshot still names an excluded file ({n} search(es) matched); fix the source or pass --allow-references
builder-locked 2 another snapshot build holds healthos-snapshot-audit/builder.lock; if none is running, remove it with rmdir
ledger-unusable 2 the receipt ledger folder healthos-snapshot-audit cannot be prepared
branch-moved 2 the snapshot branch moved during this build, or its move was not confirmed: check the exact branch ref and the ledger before anything else
branch-appeared 2 the snapshot branch appeared during this build, or its creation was not confirmed: check the exact branch ref and the ledger before anything else
initial-root-checked-out 2 --initial-root: the unborn snapshot branch is checked out in a worktree; switch that worktree away first
branch-checked-out 2 the snapshot branch is checked out in a worktree; switch that worktree to another branch first
branch-in-use 2 a rebase or bisect in progress in a worktree holds the snapshot branch; finish or abort it first
worktree-state-unreadable 2 the rebase or bisect state of a worktree cannot be read; check the worktrees before anything else
receipt-issuance-failed 2 receipt issuance failed
interrupted 2 the build was interrupted
unexpected-failure 2 the build stopped at an unexpected failure
'
#   <key> <text>
STATES='
branch-at-start the snapshot branch holds the ID this build started from (its value now, not proof that it never moved)
branch-at-new the snapshot branch holds the ID of the commit this build made
branch-elsewhere the snapshot branch holds another ID, one this build did not write
branch-absent the snapshot branch does not exist
branch-symbolic the snapshot branch is a symbolic ref
branch-unknown the snapshot branch could not be read: check it before building again
ledger-unchanged the files of the receipt ledger have the names, inodes, sizes and times they had at the lock (metadata only, not contents)
ledger-changed the metadata of the receipt ledger files (names, inodes, sizes or times) changed during this build
ledger-unknown the receipt ledger could not be read
'

exec 8>&1 9>&2
finished=0
moved=0          # set right after the move is read back: from then on only reporting can fail
watching=0       # set when the lock is taken: from then on refusals report observed state
work=""
lock=""
diagnostic=""
checks=""
branch=""
branch_start=""  # the snapshot branch as this build found it ("" for a new root)
commit=""        # the commit this build made, once issued
ledger=""
ledger_start=""

# One refusal line from the table; the details, if any, to the diagnostic file.
refusal_line() {
  local code="$1" number="${2-}" line status="" text="" where="" state=""
  while IFS= read -r line; do
    [ "${line%% *}" = "$code" ] || continue
    line="${line#* }"
    status="${line%% *}"
    text="${line#* }"
    break
  done <<< "$REFUSALS"
  [ -n "$status" ] || { code=unexpected-failure; status=2; text="the build stopped at an unexpected failure"; }
  [[ "$number" =~ ^[0-9]{1,9}$ ]] || number=0
  text="${text//\{n\}/$number}"
  state="$(observed_states)" || state=""
  where="$(details)" || where=""
  # In a subshell: a write that fails leaves nothing in this shell's output buffer.
  ( printf 'github_snapshot: refused: %s: %s%s%s\n' "$code" "$text" "$state" "$where" ) >&9 || :
  refusal_status="$status"
}
state_text() {
  local line
  while IFS= read -r line; do
    [ "${line%% *}" != "$1" ] || { printf '; %s' "${line#* }"; return 0; }
  done <<< "$STATES"
}
# Every file under the ledger with its inode, size and modification time; fails if any part of it
# cannot be read.
ledger_listing() {
  python3 -I -c '
import os, sys
def fail(error):
    raise error
for root, folders, files in os.walk(sys.argv[1], onerror=fail):
    folders.sort()
    for name in sorted(files):
        info = os.lstat(os.path.join(root, name))
        print(os.path.join(root, name), info.st_ino, info.st_size, info.st_mtime_ns)
' "$1"
}
# The state phrases for what is read back now; nothing before the lock was taken.
observed_states() {
  local listing
  [ "$watching" = 1 ] || return 0
  read_branch "$branch"
  case "$ref_state" in
    absent) state_text branch-absent ;;
    symbolic) state_text branch-symbolic ;;
    present)
      if [ -n "$branch_start" ] && [ "$ref_oid" = "$branch_start" ]; then state_text branch-at-start
      elif [ -n "$commit" ] && [ "$ref_oid" = "$commit" ]; then state_text branch-at-new
      else state_text branch-elsewhere
      fi
      ;;
    *) state_text branch-unknown ;;
  esac
  if [ "$ledger_start" = unreadable ] || ! listing="$(ledger_listing "$ledger")"; then
    state_text ledger-unknown
  elif [ "$listing" = "$ledger_start" ]; then state_text ledger-unchanged
  else state_text ledger-changed
  fi
}
# The only way this script reads a branch: the exact raw ref refs/heads/<name>, no name resolved,
# no symbolic ref followed, no object needed. Sets ref_state (absent: proven by show-ref --exists;
# present, with ref_oid the ID it holds; symbolic; unreadable) and never fails itself. The ID and
# the symbolic target come from one exact-name for-each-ref row, so they describe one moment; a
# symbolic ref whose target does not exist lists no row and is recognised by symbolic-ref.
read_branch() {
  local ref="refs/heads/$1" status=0 listed line rest count=0 oid="" target=""
  ref_state=unreadable
  ref_oid=""
  git show-ref --exists "$ref" || status=$?
  case "$status" in
    0) ;;
    2) ref_state=absent; return 0 ;;
    *) return 0 ;;
  esac
  listed="$(git for-each-ref --format='%(refname) %(objectname) %(symref)' "$ref" && printf '.')" ||
    return 0
  while IFS= read -r line; do
    [ "${line%% *}" = "$ref" ] || continue
    count=$((count + 1))
    rest="${line#* }"
    oid="${rest%% *}"
    target="${rest#* }"
  done <<< "${listed%.}"
  if [ "$count" -eq 0 ]; then
    status=0
    git symbolic-ref -q "$ref" > /dev/null || status=$?
    [ "$status" -ne 0 ] || ref_state=symbolic
    return 0
  fi
  [ "$count" -eq 1 ] || return 0
  if [ -n "$target" ]; then
    ref_state=symbolic
    return 0
  fi
  [[ "$oid" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]] || return 0
  ref_state=present
  ref_oid="$oid"
}
# The only way this script writes a branch: the exact ref, without following a symbolic ref, from
# the expected old ID (all zeros: created only where it was proven absent).
write_branch() {
  git update-ref --no-deref "refs/heads/$branch" "$1" "$2"
}
refuse() {
  # Committed to this refusal: further signals change nothing (a handler, not an ignore, so the
  # programs it still runs keep their default signal handling).
  trap ':' INT TERM HUP
  refusal_line "$@"
  finished=1
  # Also called inside $(...): the mark tells the main shell that its line was printed.
  [ -z "$work" ] || : > "$work/refused" 2>/dev/null || :
  exit "$refusal_status"
}
# What the run and its children wrote, and what callers recorded, to the owner-only diagnostic
# file (best effort); prints " [details: <place>]" when written.
details() {
  local name where
  [ -n "$work" ] && [ -n "$diagnostic" ] && [ -n "$checks" ] || return 0
  where="$(
    for name in details errors output review notes; do
      [ ! -s "$work/$name" ] || printf '== %s\n%s\n' "$name" "$(< "$work/$name")"
    done | python3 "$checks" --witness "$diagnostic" 2>/dev/null
  )" || return 0
  [ -z "$where" ] || printf ' [details: %s]' "${where% in the common Git directory}"
}
detail() { [ -z "$work" ] || printf '%s\n' "$@" >> "$work/details"; }
# A cleanup failure goes to the diagnostic file (best effort), never into the status or the line.
# shellcheck disable=SC2329  # invoked from the exit trap
cleanup_note() {
  [ -n "$diagnostic" ] && [ -n "$checks" ] || return 0
  printf 'cleanup: %s\n' "$1" | python3 "$checks" --witness "$diagnostic" >/dev/null 2>&1 || :
}
# shellcheck disable=SC2329  # invoked by the exit trap
on_exit() {
  local status=$?
  trap ':' INT TERM HUP
  set +e
  if [ "$finished" -ne 1 ] && { [ -z "$work" ] || [ ! -e "$work/refused" ]; }; then
    if [ "$moved" = 1 ]; then
      status=3  # the move was read back; only reporting it failed
    else
      # Neither a refusal nor a success: an unexpected failure, still refused with a listed code.
      refusal_line unexpected-failure
      status="$refusal_status"
    fi
  fi
  if [ -n "$lock" ] && [ -d "$lock" ] && ! rmdir "$lock" 2>/dev/null; then
    cleanup_note "the builder lock was not removed"
  fi
  if [ -n "$work" ] && ! rm -rf "$work" 2>/dev/null; then
    cleanup_note "the private work folder was not removed"
  fi
  exit "$status"
}
trap on_exit EXIT
# shellcheck disable=SC2329  # invoked by the signal traps
on_signal() {
  trap ':' INT TERM HUP
  if [ "$moved" = 1 ]; then
    finished=1
    exit 3
  fi
  refuse interrupted
}
trap on_signal INT TERM HUP

work="$(mktemp -d "${TMPDIR:-/tmp}/github-snapshot.XXXXXX" 2>/dev/null)" || refuse work-folder
exec >"$work/output" 2>"$work/errors"
: > "$work/details"

scripts_dir="$(cd "$(dirname "$0")" && pwd)" || refuse not-a-repository
toplevel="$(git rev-parse --show-toplevel)" || refuse not-a-repository
cd "$toplevel" || refuse not-a-repository
command -v python3 >/dev/null || refuse python3-missing
checks="$scripts_dir/github_snapshot_checks.py"
receipt_tool="$scripts_dir/github_snapshot_receipt.py"

# Refusals name reason codes and counts, never source lines, tree paths, revisions or private
# branch names: those go to this build's owner-only diagnostic file in the common Git directory
# (github_snapshot_checks.py --witness), and the refusal says where.
common_dir="$(git rev-parse --path-format=absolute --git-common-dir)" || refuse not-a-repository
stamp="$(python3 -c 'import time; print(time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))')" ||
  refuse python3-missing
diagnostic="$common_dir/healthos-snapshot-diagnostics/$stamp-$$.log"

# One configuration value, or the default when the key is absent; any other failure stops.
config_value() {
  local value status=0
  value="$(git config --get "$1" && printf '.')" || status=$?
  case "$status" in
    0) value="${value%$'\n.'}" ;;
    1) [ "$value" = "" ] || refuse setting-unreadable; value="$2" ;;
    *) refuse setting-unreadable ;;
  esac
  [[ "$value" != *[[:cntrl:]]* ]] || refuse setting-has-control-characters
  printf '%s' "$value"
}

# Every value of a repeatable key, read completely: the whole NUL-separated output is kept in a
# file first and used only when git config succeeded (or found no value at all, status 1, with
# no output). A value with control characters stops the build.
config_values() {
  local file="$1" key="$2" status=0 value=""
  git config --null --get-all "$key" > "$file" || status=$?
  case "$status" in
    0) ;;
    1) [ ! -s "$file" ] || refuse setting-unreadable ;;
    *) refuse setting-unreadable ;;
  esac
  while IFS= read -r -d '' value; do
    [[ "$value" != *[[:cntrl:]]* ]] || refuse setting-has-control-characters
  done < "$file"
  # A value without its terminating NUL is a cut-off read.
  [ -z "$value" ] || refuse setting-unreadable
}

source_rev="$(config_value healthos.sourceBranch dev)"
branch="$(config_value healthos.githubBranch github-main)"
message=""
allow_references=0
dry_run=0
initial_root=0
use_extensions=1
overrides=()

# An option that takes a value refuses when the value is missing; values are never printed.
# (No command substitution here: it would strip trailing newlines from a message.)
need_value() { [ "$#" -ge 2 ] && [ -n "$2" ] || refuse bad-argument; }
while [ "$#" -gt 0 ]; do
  case "$1" in
    --source) need_value "$@"; source_rev="$2"; shift 2 ;;
    --branch) need_value "$@"; branch="$2"; shift 2 ;;
    --no-extensions) use_extensions=0; shift ;;
    --override) need_value "$@"; overrides+=("$2"); shift 2 ;;
    -m | --message) need_value "$@"; message="$2"; shift 2 ;;
    --allow-references) allow_references=1; shift ;;
    --dry-run) dry_run=1; shift ;;
    --initial-root) initial_root=1; shift ;;
    -h | --help)
      awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$scripts_dir/github_snapshot.sh" >&8
      finished=1
      exit 0
      ;;
    *) detail "unknown argument at position $#"; refuse bad-argument ;;
  esac
done

excludes=()
config_values "$work/excludes" healthos.githubExclude
while IFS= read -r -d '' path; do [ -n "$path" ] && excludes+=("$path"); done < "$work/excludes"
[ "${#excludes[@]}" -gt 0 ] || refuse no-exclusions

extensions=()
config_values "$work/extensions" healthos.githubExtension
while IFS= read -r -d '' name; do [ -n "$name" ] && extensions+=("$name"); done < "$work/extensions"

author_name="$(config_value healthos.githubAuthorName "")"
author_email="$(config_value healthos.githubAuthorEmail "")"
[ -n "$author_name" ] && [ -n "$author_email" ] || refuse no-identity
export GIT_AUTHOR_NAME="$author_name" GIT_AUTHOR_EMAIL="$author_email"
export GIT_COMMITTER_NAME="$author_name" GIT_COMMITTER_EMAIL="$author_email"

source_commit="$(git rev-parse --verify --quiet "$source_rev^{commit}")" || refuse unknown-source
source_short="$(git rev-parse --short=7 "$source_commit")" || refuse git-read-failed
git check-ref-format "refs/heads/$branch" || refuse unknown-branch
read_branch "$branch"
case "$ref_state" in
  symbolic) refuse branch-symbolic ;;
  unreadable) refuse git-read-failed ;;
esac
if [ "$initial_root" -eq 1 ]; then
  [ "$ref_state" = absent ] || refuse initial-root-branch-exists
  parent=""
else
  [ "$ref_state" = present ] || refuse unknown-branch
  parent="$ref_oid"
  [ "$(git cat-file -t "$parent")" = commit ] || refuse git-read-failed
fi

# The review of a build (extensions merged, paths excluded and overridden, the message and the diff
# stat) is kept until the build has succeeded, dry runs included; a run that ends in a refusal
# prints only its refusal line. `finish` prints it and ends the run successfully.
: > "$work/review"
: > "$work/notes"
review() { printf '%s\n' "$@" >> "$work/review"; }
note() { printf '%s\n' "$@" >> "$work/notes"; }
# Ends a finished build. A review that cannot be printed is exit 3, never a refusal: the build is
# done. Each write is a subshell, so a failed one leaves nothing in this shell's output buffer.
finish() {
  local reported=0
  finished=1
  if [ -s "$work/review" ]; then ( printf '%s\n' "$(< "$work/review")" ) >&8 || reported=3; fi
  if [ -s "$work/notes" ]; then ( printf '%s\n' "$(< "$work/notes")" ) >&9 || reported=3; fi
  exit "$reported"
}
# The move counts as done only when the branch read back is the new commit.
moved_to() {
  read_branch "$branch"
  [ "$ref_state" = present ] && [ "$ref_oid" = "$commit" ] || refuse "$1"
  moved=1
}
# Every worktree record proves its state, in the checker's shared scan (worktree_hold, word for
# word as in github_snapshot_transfer.py): each admin record (the common directory, every entry
# under worktrees/, dot names included) needs a readable HEAD that is a branch or a detached
# commit, a readable gitdir record when linked, and readable in-progress state (rebase head-name
# of both backends, pending update-refs, BISECT_START) made of real directories and regular
# files. Branch names compare case-insensitively and by Unicode normalisation form. A branch a
# worktree holds is refused; a record that proves nothing is worktree-state-unreadable.
refuse_if_held() {
  local status=0
  python3 "$checks" --worktree-hold "refs/heads/$branch" || status=$?
  case "$status" in
    0) ;;
    3)
      [ -n "$parent" ] || refuse initial-root-checked-out
      refuse branch-checked-out
      ;;
    4) refuse branch-in-use ;;
    *) refuse worktree-state-unreadable ;;
  esac
}
# The no-op and the move are decided under the lock, against the exact branch read again there.
take_lock() {
  ledger="$common_dir/healthos-snapshot-audit"
  mkdir -p "$ledger" || refuse ledger-unusable
  chmod 700 "$ledger" || refuse ledger-unusable
  mkdir "$ledger/builder.lock" || refuse builder-locked
  lock="$ledger/builder.lock"
  # From here on every refusal reports the branch and the ledger as read back.
  branch_start="$parent"
  ledger_start="$(ledger_listing "$ledger")" || ledger_start=unreadable
  watching=1
  still_at_parent
}
# The exact branch still holds the commit this build started from (absent for a new root).
still_at_parent() {
  read_branch "$branch"
  if [ -z "$parent" ]; then
    [ "$ref_state" = absent ] || refuse branch-appeared
  else
    [ "$ref_state" = present ] && [ "$ref_oid" = "$parent" ] || refuse branch-moved
  fi
}

# Completed audits, each bound to the final tree; scripts/github_snapshot_receipt.py signs them.
audits="$work/audits"
: > "$audits"
record() { printf 'audit %s %s %s\n' "$1" "$2" "$tree" >> "$audits"; }

# Merge the GitHub-only extensions into the source, one after another. Each intermediate
# result becomes a throwaway commit object (no ref points at it) so that the next merge-tree
# call finds the right merge base; only the final tree is used.
merged="$source_commit"
merged_tree="$(git rev-parse "$source_commit^{tree}")" || refuse git-read-failed
# Extensions are private branches: output names them by their position in
# `git config --get-all healthos.githubExtension` (1, 2, ...), never by name.
index=0
if [ "$use_extensions" -eq 0 ]; then
  for name in "${extensions[@]+"${extensions[@]}"}"; do
    index=$((index + 1))
    review "not merged (--no-extensions): extension $index"
  done
else
  for name in "${extensions[@]+"${extensions[@]}"}"; do
    index=$((index + 1))
    # The exact branch, like the snapshot branch: no tag or other ref named like it stands in.
    git check-ref-format "refs/heads/$name" || refuse extension-missing "$index"
    read_branch "$name"
    [ "$ref_state" = present ] && [ "$(git cat-file -t "$ref_oid")" = commit ] ||
      refuse extension-missing "$index"
    ext="$ref_oid"
    status=0
    output="$(git merge-tree --write-tree --name-only "$merged" "$ext")" || status=$?
    if [ "$status" -eq 1 ]; then
      detail "extension $index conflicts with the source:" "$output"
      refuse extension-conflict "$index"
    elif [ "$status" -ne 0 ]; then
      detail "$output"
      refuse extension-merge-failed "$index"
    fi
    merged_tree="$(printf '%s\n' "$output" | head -n 1)"
    merged="$(git commit-tree "$merged_tree" -p "$merged" -p "$ext" -m "snapshot merge $name")" ||
      refuse extension-merge-failed "$index"
    review "merged: extension $index @ $(git rev-parse --short "$ext")"
  done
fi

export GIT_INDEX_FILE="$work/index"

git read-tree "$merged_tree" || refuse git-read-failed
absent=0
for path in "${excludes[@]}"; do
  listed="$(git ls-files -- "$path")" || refuse git-read-failed
  if [ -z "$listed" ]; then
    absent=$((absent + 1))
    continue
  fi
  git rm --cached -r -f -q -- "$path" || refuse git-read-failed
  review "excluded: $path"
done
[ "$absent" -eq 0 ] || note "note: $absent excluded path(s) not in the merged source tree"
index=0
for item in "${overrides[@]+"${overrides[@]}"}"; do
  index=$((index + 1))
  path="${item%=*}"
  rev="${item##*=}"
  [ -n "$path" ] && [ -n "$rev" ] && [ "$path" != "$item" ] || refuse override-invalid "$index"
  entry="$(git ls-tree "$rev" -- "$path")" || refuse override-not-found "$index"
  [ -n "$entry" ] || refuse override-not-found "$index"
  mode="${entry%% *}"
  blob="$(git rev-parse "$rev:$path")" || refuse override-not-found "$index"
  git update-index --add --cacheinfo "$mode,$blob,$path" || refuse override-invalid "$index"
  review "override: $path from $rev"
done
# These maintainer paths are never published, even if not listed in local exclusions.
git rm --cached -r -f -q --ignore-unmatch -- docs/runbooks/ docs/BRANCHES.md || refuse git-read-failed
tree="$(git write-tree)" || refuse git-read-failed
unset GIT_INDEX_FILE

# Inspect the final tree itself, after every override: no excluded or maintainer path may remain.
reintroduced=0
GIT_INDEX_FILE="$work/final-index" git read-tree "$tree" || refuse git-read-failed
for path in "${excludes[@]}" docs/runbooks/ docs/BRANCHES.md; do
  found="$(GIT_INDEX_FILE="$work/final-index" git ls-files -- "$path")" || refuse git-read-failed
  if [ -n "$found" ]; then
    detail "excluded path in the snapshot tree after overrides: $path"
    reintroduced=$((reintroduced + 1))
  fi
done
[ "$reintroduced" -eq 0 ] || refuse excluded-path-reintroduced "$reintroduced"
record excluded-paths pass

# Alembic must see exactly one head. Read migrations/versions/*.py from the tree's objects
# (never from the working tree) and find revisions no other migration names as down_revision.
# Exit 3 means the tree positively has no migrations/versions directory; any read error stops.
heads_status=0
python3 - "$tree" 2> "$work/heads" <<'PY' || heads_status=$?
import ast
import subprocess
import sys

tree = sys.argv[1]
entry = subprocess.run(
    ["git", "ls-tree", "-z", tree, "--", "migrations/versions"],
    capture_output=True, check=False,
)
if entry.returncode != 0:
    print("cannot read migrations/versions in the snapshot tree", file=sys.stderr)
    sys.exit(1)
if not entry.stdout:
    sys.exit(3)  # no migrations directory in this tree
if not entry.stdout.split(b"\0")[0].split(b"\t")[0].split()[1:2] == [b"tree"]:
    print("migrations/versions in the snapshot tree is not a directory", file=sys.stderr)
    sys.exit(1)
listing = subprocess.run(
    ["git", "ls-tree", "-z", f"{tree}:migrations/versions"],
    capture_output=True, check=False,
)
if listing.returncode != 0:
    print("cannot list migrations/versions in the snapshot tree", file=sys.stderr)
    sys.exit(1)
blobs = []
for entry in listing.stdout.split(b"\0"):
    if not entry:
        continue
    meta, name = entry.split(b"\t", 1)
    kind, oid = meta.split()[1:3]
    if kind == b"blob" and name.endswith(b".py"):
        blobs.append((name.decode(), oid.decode()))

revisions = {}
parents = set()
for name, oid in blobs:
    source = subprocess.run(["git", "cat-file", "blob", oid], capture_output=True, check=True).stdout
    try:
        module = ast.parse(source, filename=name)
    except SyntaxError as exc:
        print(f"cannot parse migrations/versions/{name}: {exc}", file=sys.stderr)
        sys.exit(1)
    values = {}
    for node in module.body:
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            targets, value = [node.target], node.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in ("revision", "down_revision"):
                try:
                    values[target.id] = ast.literal_eval(value)
                except ValueError:
                    print(f"migrations/versions/{name}: {target.id} is not a literal", file=sys.stderr)
                    sys.exit(1)
    if not isinstance(values.get("revision"), str):
        continue
    revisions[values["revision"]] = name
    down = values.get("down_revision")
    if isinstance(down, str):
        parents.add(down)
    elif isinstance(down, (tuple, list)):
        parents.update(item for item in down if isinstance(item, str))

heads = sorted(rev for rev in revisions if rev not in parents)
if len(heads) > 1:
    for rev in heads:
        print(f"alembic head: {rev} (migrations/versions/{revisions[rev]})", file=sys.stderr)
    sys.exit(1)
PY
case "$heads_status" in
  0) record migration-heads no-multiple-heads ;;
  3) record migration-heads no-migrations-directory ;;
  *)
    # Revisions and file names come from the tree: diagnostic file only.
    detail "$(< "$work/heads")"
    heads="$(grep -c '^alembic head: ' "$work/heads" || :)"
    [ "$heads" -lt 2 ] || refuse alembic-heads "$heads"
    refuse alembic-check-failed
    ;;
esac

# The checker writes its refusal code (and a number) to $work/refusal; its findings go to the
# diagnostic file. The sentinel preserves trailing newlines in a supplied message.
checker_status=0
message="$(python3 "$checks" "$tree" "$message" "$source_short" "$audits" "$diagnostic" "$work/refusal" && printf '.')" ||
  checker_status=$?
if [ "$checker_status" -ne 0 ]; then
  read -r code number < "$work/refusal" 2>/dev/null || code=checker-failed
  case "$code" in
    changelog-unusable | message-rejected | colliding-paths | forbidden-pattern-invalid | \
      forbidden-pattern | setting-unreadable | setting-has-control-characters | \
      data-setting-invalid | data-files | locations | submodule-in-tree | \
      scan-directory-mismatch | gitleaks-missing | gitleaks-rejected | gitleaks-timeout)
      refuse "$code" "${number-}" ;;
    *) refuse checker-failed ;;
  esac
fi
message="${message%.}"

# git grep: 0 found, 1 none; anything else is a failed search, never a clean result. Matching
# lines may hold private values beside the excluded name: they go to the diagnostic file only.
referenced=0
search() {
  local status=0
  git grep "$@" >> "$work/details" || status=$?
  case "$status" in
    0) referenced=$((referenced + 1)) ;;
    1) ;;
    *) refuse reference-search-failed ;;
  esac
}
for path in "${excludes[@]}"; do
  path="${path%/}"
  # Tooling may name this mandatory exclusion; public documentation must not link to it.
  [ "$path" != docs/BRANCHES.md ] || continue
  # An absent path lists nothing with status 0; a failed object read is a failed check.
  entry="$(git ls-tree "$merged_tree" -- "$path")" || refuse git-read-failed
  if [[ "$entry" =~ ^[0-7]+\ tree\  ]]; then
    search -n -F -e "$path" "$tree" --
    continue
  fi
  name="${path##*/}"
  stem="${name%.*}"
  search -n -F -e "$name" "$tree" --
  if [ -n "$stem" ] && [ "$stem" != "$name" ]; then
    search -n -w -F -e "$stem" "$tree" --
  fi
done
if [ "$referenced" -ne 0 ]; then
  [ "$allow_references" -eq 1 ] || refuse excluded-references "$referenced"
  where="$(details)" || where=""
  : > "$work/details"
  note "warning: the snapshot still names an excluded file ($referenced search(es) matched); waived by --allow-references$where"
  record excluded-references waived-by-builder-option
else
  record excluded-references pass
fi

review "commit message:" "$message" "diff $source_rev -> snapshot:"
git diff --stat "$source_commit" "$tree" >> "$work/review" || refuse git-read-failed
parent_tree=""
[ -z "$parent" ] || parent_tree="$(git rev-parse --verify "$parent^{tree}")" || refuse git-read-failed
if [ -n "$parent" ] && [ "$parent_tree" = "$tree" ]; then
  # "Nothing to do" only for the branch as it is now: a dry run reads it again, a real run under
  # the lock.
  if [ "$dry_run" -eq 1 ]; then still_at_parent; else take_lock; fi
  review "$branch already has this tree; nothing to do"
  finish
fi
[ "$dry_run" -eq 0 ] || { review "dry run: tree $tree"; finish; }

# One builder at a time; the branch must still be where this build started.
take_lock

worktree=""
current=""
worktrees="$(git worktree list --porcelain && printf '.')" || refuse git-read-failed
while IFS= read -r line; do
  case "$line" in
    "worktree "*) current="${line#worktree }" ;;
    "branch refs/heads/$branch") worktree="$current" ;;
  esac
done <<< "${worktrees%.}"

# A checked-out snapshot branch is never moved: its worktree's index and files would be left
# behind, and moving it there (merge) depends on that worktree's HEAD, which another writer can
# switch. Refused before any receipt is issued.
if [ -n "$worktree" ]; then
  [ -n "$parent" ] || refuse initial-root-checked-out
  refuse branch-checked-out
fi
refuse_if_held

# Create, read back and sign the final commit; the receipt is durable before any ref moves.
printf '%s' "$message" > "$work/message"
issue=(issue --tree "$tree" --message-file "$work/message" --outcomes "$audits")
[ -z "$parent" ] || issue+=(--parent "$parent")
commit="$(python3 -I "$receipt_tool" "${issue[@]}")" || refuse receipt-issuance-failed
[[ "$commit" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]] || refuse receipt-issuance-failed
review "snapshot receipt: $commit"

if [ -z "$parent" ]; then
  absent="$(printf '%0*d' "${#commit}" 0)"
  write_branch "$commit" "$absent" || refuse branch-appeared
  moved_to branch-appeared
  review "$branch -> $(git rev-parse --short "$commit") (initial root)"
  finish
else
  write_branch "$commit" "$parent" || refuse branch-moved
  moved_to branch-moved
fi
review "$branch -> $(git rev-parse --short "$commit") (parent $(git rev-parse --short "$parent"))"
finish
