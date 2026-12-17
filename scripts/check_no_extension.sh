#!/usr/bin/env bash
# Local check that branches carry no trace of an extension branch that must not reach them.
#
#   bash scripts/check_no_extension.sh [--github-only] [rev ...]     # default: the working branch
#
# Two kinds of extension exist, configured once per clone and kept out
# of the repository so that the public tree never names them:
#   git config --add healthos.extensionMarker <word>          # private extensions (eklenti/*)
#   git config --add healthos.githubExtension <branch>        # GitHub-only extension branches
#   git config --add healthos.githubExtensionMarker <word>    # words of GitHub-only code
#   git config --add healthos.extensionFork <branch>=<full commit id>   # once per extension branch
#   git config healthos.sourceBranch <branch>                 # the working branch, default dev
#
# The fork point of an extension branch is the last commit in its history that holds nothing of
# the extension: where the branch started, or the core commit it merged before its first own
# commit. It is written down, as a full commit id so that it cannot move, because it cannot be
# worked out afterwards: once extension commits are merged into the working branch, every commit
# the two share looks like core history. It must be a commit of the working branch. The
# extension's own line is its first-parent history after the fork point. Its files are the files
# its own commits add, the files each merge on that line holds that the merged side lacks (what
# the extension kept or added while taking in core work), and the files a merge brings in from
# a branch that is not part of the working branch (a side branch of the extension).
#
# Private checks, per revision: every tracked file whose path or content contains a
# healthos.extensionMarker word (case-insensitive), every file of a private `eklenti/*` branch
# (one not listed in healthos.githubExtension) that exists in the revision (a copied file, also
# under the same name), and every commit of such a branch's own line that the revision contains
# (a merged or fast-forwarded extension, also after the extension has moved on).
#
# GitHub-only checks, per revision: the same file and commit checks for every
# healthos.githubExtension branch, and every file whose path or content contains a
# healthos.githubExtensionMarker word. They are skipped for the snapshot branch
# (healthos.githubBranch, default github-main) and for the GitHub-only extension branches
# themselves, where that code belongs; revisions are matched by branch name.
#
#   --github-only   run only the GitHub-only checks; use a deployment revision to check
#                   that no GitHub-only extension reached the maintainer's server
#
# Limits. Only local branches are read, and the local working branch must be current: a core
# commit it lacks is read as a side branch of the extension that merged it, and the files of
# that commit are then reported. A file copied under another name, or a change copied into an
# existing core file, is found by its marker words alone. A path the extension once added stays
# in its list after the extension deletes it: when such a file moves into the core tree, rename
# it or retire the branch. A working branch that once held extension commits reports them for
# good, because its history is not rewritten; the way out is a new fork point after the removal.
#
# Exit 0: clean. Exit 1: a trace was found. Exit 2: nothing configured for the checks that
# run (refusing to report clean), an extension branch without a usable fork point, unknown
# revision or extension branch, a git command that failed, or bad argument.
# Not part of CI: extension branches and markers exist only in the maintainer's clone.
set -euo pipefail

cd "$(git rev-parse --show-toplevel)"

stop() {
  echo "check_no_extension: $*" >&2
  exit 2
}

github_only=0
revs=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --github-only) github_only=1; shift ;;
    -h | --help) awk 'NR == 1 { next } /^#/ { sub(/^# ?/, ""); print; next } { exit }' "$0"; exit 0 ;;
    -*) echo "unknown argument: $1" >&2; exit 2 ;;
    *) revs+=("$1"); shift ;;
  esac
done
# The base of the comparison used to be one branch for every extension. A value left in the
# environment must not be mistaken for a setting that still applies.
[ -z "${EXTENSION_BASE+set}" ] ||
  stop "EXTENSION_BASE is no longer read; set healthos.extensionFork <branch>=<rev> per extension"
work_branch="$(git config --get healthos.sourceBranch || echo dev)"
[ "${#revs[@]}" -gt 0 ] || revs=("$work_branch")
snapshot_branch="$(git config --get healthos.githubBranch || echo github-main)"

read_config() { git config --get-all "$1" || true; }

markers=()
while IFS= read -r word; do [ -n "$word" ] && markers+=("$word"); done \
  < <(read_config healthos.extensionMarker)
github_markers=()
while IFS= read -r word; do [ -n "$word" ] && github_markers+=("$word"); done \
  < <(read_config healthos.githubExtensionMarker)
github_extensions=()
while IFS= read -r name; do [ -n "$name" ] && github_extensions+=("$name"); done \
  < <(read_config healthos.githubExtension)
forks=()
while IFS= read -r entry; do [ -n "$entry" ] && forks+=("$entry"); done \
  < <(read_config healthos.extensionFork)

if [ "$github_only" -eq 1 ]; then
  if [ "$((${#github_markers[@]} + ${#github_extensions[@]}))" -eq 0 ]; then
    echo "no healthos.githubExtension or healthos.githubExtensionMarker configured; refusing to report clean" >&2
    exit 2
  fi
elif [ "${#markers[@]}" -eq 0 ]; then
  echo "no healthos.extensionMarker configured; refusing to report clean" >&2
  exit 2
fi

for name in "${github_extensions[@]+"${github_extensions[@]}"}"; do
  git rev-parse --verify --quiet "refs/heads/$name^{commit}" >/dev/null || {
    echo "GitHub-only extension branch not found: $name (see healthos.githubExtension)" >&2
    exit 2
  }
done

is_github_extension() {
  local name
  for name in "${github_extensions[@]+"${github_extensions[@]}"}"; do
    [ "$1" = "$name" ] && return 0
  done
  return 1
}

private_extensions=()
if [ "$github_only" -eq 0 ]; then
  while IFS= read -r ref; do
    is_github_extension "$ref" || private_extensions+=("$ref")
  done < <(git for-each-ref --format='%(refname:short)' 'refs/heads/eklenti/*')
fi

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# Exit status of `git merge-base --is-ancestor`, with every other failure stopping the check.
contains() {
  local status=0
  git merge-base --is-ancestor "$1" "$2" 2>/dev/null || status=$?
  [ "$status" -le 1 ] || stop "cannot compare $1 with $2"
  return "$status"
}

# Print the configured fork point of <ext>; fail unless exactly one entry names the branch.
fork_of() {
  local entry found="" count=0
  for entry in "${forks[@]+"${forks[@]}"}"; do
    case "$entry" in
      "$1="*) found="${entry#"$1="}"; count=$((count + 1)) ;;
    esac
  done
  [ "$count" -eq 1 ] && [ -n "$found" ] || return 1
  printf '%s\n' "$found"
}

# Work out the own line and the files of extension number <index> once, into $work/<index>.*.
prepare_extension() {
  local index="$1" ext="$2" out="$work/$1" fork commit oldest merge first parents parent
  fork="$(fork_of "$ext")" ||
    stop "set exactly one fork point for $ext: git config --add healthos.extensionFork $ext=<rev>"
  commit="$(git rev-parse --verify --quiet "$fork^{commit}")" ||
    stop "unknown fork point of $ext: $fork (see healthos.extensionFork)"
  # A branch or tag name, or a short id, could come to mean another commit later.
  [ "$commit" = "$fork" ] ||
    stop "write the fork point of $ext as a full commit id: healthos.extensionFork $ext=$commit"
  contains "$commit" "refs/heads/$ext" ||
    stop "the fork point of $ext is not in the history of that branch"
  contains "$commit" "$work_commit" ||
    stop "the fork point of $ext is not a commit of the working branch $work_branch"
  git rev-list --first-parent "$commit..refs/heads/$ext" > "$out.commits" ||
    stop "cannot list the own line of $ext"
  [ -s "$out.commits" ] || echo "note: $ext has no commit after its fork point; nothing of it to find" >&2
  oldest="$(tail -n 1 "$out.commits")"
  printf '%s\n' "$oldest" > "$out.oldest"
  # File names are read NUL-separated: git quotes some of them otherwise.
  git log -z --first-parent --no-merges --no-renames --diff-filter=A \
    --name-only --format= "$commit..refs/heads/$ext" > "$out.raw" ||
    stop "cannot list the files added on the own line of $ext"
  git rev-list --first-parent --merges --parents "$commit..refs/heads/$ext" > "$out.merges" ||
    stop "cannot list the merges on the own line of $ext"
  # A merge line reads: <merge> <first parent> <merged parent>...
  while read -r merge first parents; do
    for parent in $parents; do
      if ! contains "$parent" "$work_commit"; then
        # Not core work: what a side branch brought is what the first parent lacked.
        git diff -z --no-renames --diff-filter=A --name-only "$first" "$merge" >> "$out.raw" ||
          stop "cannot compare a merge of $ext with its first parent"
      else
        git diff -z --no-renames --diff-filter=A --name-only "$parent" "$merge" >> "$out.raw" ||
          stop "cannot compare a merge of $ext with what it merged"
      fi
    done
  done < "$out.merges"
  LC_ALL=C sort -z -u "$out.raw" > "$out.paths" || stop "cannot sort the files of $ext"
}

work_commit="$(git rev-parse --verify --quiet "$work_branch^{commit}")" || {
  echo "unknown revision: $work_branch" >&2
  exit 2
}

index=0
for ext in "${private_extensions[@]+"${private_extensions[@]}"}" \
  "${github_extensions[@]+"${github_extensions[@]}"}"; do
  prepare_extension "$index" "$ext"
  index=$((index + 1))
done

# Report files of <rev> whose path or content contains one of the given words.
check_markers() {
  local rev="$1" word path
  shift
  for word in "$@"; do
    if git grep -il -F -e "$word" "$rev" --; then hit=1; fi
    while IFS= read -r path; do
      echo "$rev:$path (path)"
      hit=1
    done < <(git ls-tree -r --name-only "$rev" | grep -iF -e "$word" || true)
  done
}

# Report the files of extension number <index> that exist in <rev>, and <rev> itself when it
# contains commits of the extension's own line.
check_extension() {
  local rev="$1" index="$2" ext="$3" label="$4" kind="$5" out="$work/$2" path oldest
  while IFS= read -r -d '' path; do
    [ -n "$path" ] || continue
    if git cat-file -e "$rev:$path" 2>/dev/null; then
      echo "$rev:$path (added by $ext$label)"
      hit=1
    fi
  done < "$out.paths"
  # The own line is one chain: a revision holds a commit of it exactly when it holds the oldest.
  oldest="$(cat "$out.oldest")"
  if [ -n "$oldest" ] && contains "$oldest" "$rev"; then
    echo "$rev contains commits of the $kind extension branch $ext"
    hit=1
  fi
}

found_private=0
found_github=0
for rev in "${revs[@]}"; do
  git rev-parse --verify --quiet "$rev^{commit}" >/dev/null || {
    echo "unknown revision: $rev" >&2
    exit 2
  }
  index=0
  if [ "$github_only" -eq 0 ]; then
    hit=0
    check_markers "$rev" "${markers[@]}"
    for ext in "${private_extensions[@]+"${private_extensions[@]}"}"; do
      check_extension "$rev" "$index" "$ext" "" private
      index=$((index + 1))
    done
    [ "$hit" -eq 0 ] || found_private=1
  fi

  name="$(git rev-parse --symbolic-full-name "$rev" 2>/dev/null || true)"
  name="${name#refs/heads/}"
  if [ "$name" = "$snapshot_branch" ] || is_github_extension "$name"; then
    [ "$github_only" -eq 0 ] || echo "note: $rev may hold GitHub-only extension code; not checked" >&2
    continue
  fi
  hit=0
  check_markers "$rev" "${github_markers[@]+"${github_markers[@]}"}"
  for ext in "${github_extensions[@]+"${github_extensions[@]}"}"; do
    check_extension "$rev" "$index" "$ext" ", GitHub-only" GitHub-only
    index=$((index + 1))
  done
  [ "$hit" -eq 0 ] || found_github=1
done

if [ "$found_private" -ne 0 ]; then
  echo "private extension traces found; move them back to their eklenti/* branch" >&2
fi
if [ "$found_github" -ne 0 ]; then
  echo "GitHub-only extension traces found; they belong only on their branch and the GitHub snapshot" >&2
fi
[ "$((found_private + found_github))" -eq 0 ] || exit 1
echo "clean: ${revs[*]}"
