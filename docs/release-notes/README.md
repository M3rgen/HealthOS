# Release notes

Each published release has a short note here, `v<version>.md`, written before the tag so readers
can see what changed without upgrading. Commit it with the release (the file is part of the
tagged tree). Keep it short: a one-line summary, the highlights, and what to do before
upgrading. Link the full list in `CHANGELOG.md` at the tag.

`release.yml` publishes the note as the GitHub release description. It appends a "Verify this
release" section itself: the SHA-256 of `install.sh` and `install.ps1` and the commit ID, all
taken from the tagged tree, and the fingerprint of the release signing key in
`deploy/release-signers`. Do not write those values by hand.

A tag without its note is refused twice: by the pre-push hook before the tag leaves the machine,
and by `scripts/release_gate.py notes` in the release workflow. Check a note locally with
`python3 scripts/release_gate.py notes --tag vVERSION --commit "$(git rev-parse HEAD)" --output /dev/stdout`.
