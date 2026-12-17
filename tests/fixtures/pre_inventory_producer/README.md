# Pre-inventory backup producer (frozen)

The four files the backup unit's allowlist names (`backup.sh`, `backup_env.sh`,
`backup_files.py`, `write_backup_status.py`), copied byte for byte from `scripts/` of the
0.3.0 release line, the last producer that writes no inventory companion.

They stand for an installation whose systemd unit still runs the older copy:
`make test-backup-unit` stages them first and then upgrades in place, and
`tests/test_backup_inventory.py` compares the current producer's fallback with them. Both
therefore work without git history.

Never edit these files, not even to satisfy a linter or a style change: they are evidence of
what is already installed. `tests/test_backup_inventory.py` pins their SHA-256 digests. To
test against a later producer, add a new frozen directory instead.
