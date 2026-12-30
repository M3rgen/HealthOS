# HealthOS reference — Data safety

Part of the [technical reference](../REFERENCE.md).

## What is preserved where

Nothing received from Google, and nothing entered by hand, is deleted or overwritten. Storage cost
is not a concern; every guard below is a database trigger, so it holds for every code path, the
CLI and hand-written SQL alike (`healthos verify` checks that the guards are in place).

| What | Where | Guarantee |
|---|---|---|
| Exact HTTP response bodies from the Google Health API | `raw_api_responses` | append-only (no `UPDATE`/`DELETE`/`TRUNCATE`); SHA-256 checked by `verify` |
| Current payload of every record | `raw_health_data` | no `DELETE`/`TRUNCATE`/identity change; a changed payload (hash or text) is kept as a version first |
| Every earlier payload | `raw_health_data_versions` | append-only (renumbering only during an archive import) |
| Source-deletion marks set and cleared, identity merges | `raw_health_data_events` | append-only, written by trigger (merges by `identity-backfill`) |
| Record identities (v2 key → row) | `raw_health_data_identity` | append-only (no `UPDATE`/`DELETE`/`TRUNCATE`) |
| Duplicate row → row holding its record | `raw_health_data_supersessions` | append-only; the superseded row itself is unchanged |
| Source fingerprint → the same device after a rename | `raw_source_chains` | append-only (decisions with their evidence) |
| First/last sighting per source fingerprint | `raw_source_sightings` | widen-only (trigger), written by every page and by `identity-backfill` |
| Refuted source chains | `raw_source_chain_events` | append-only (trigger) |
| Evidence of two devices (a key returned with two values in one response, and when its fetch began) | `raw_source_pairs` | append-only (trigger) |
| The owner's decisions about sources | `raw_source_decisions` | append-only (trigger); the latest per question wins |
| Each chained source's device over time (what readers count supersessions by) | `raw_source_devices` | append-only (trigger); the latest per source is current |
| Per pair of sources with evidence of two devices and per key both hold: the same reading or not | `raw_source_agreements` | append-only (trigger); the latest per key is current, summed by `verify` |
| Main sleep choices and returns to automatic selection | `sleep_main_choice_events` | append-only (trigger); the latest event of the wake date for the selected source decides |
| Context journal statements, corrections and withdrawals | `context_journal_entries` | append-only. Each correction or withdrawal points to the preceding row. [Context journal](context-journal.md) |
| Reconciler checkpoints and counts, deferred deletions, fetch round starts | `identity_reconcile_state`, `identity_deferred_deletions`, `fetch_rounds` | bookkeeping (no row deleted) |
| Signed webhook bodies | `webhook_events.raw_body` | the exact bytes Google posted; `payload_hash` is their SHA-256, checked by `verify` |
| Webhook batches and elements | `webhook_events`, `webhook_notifications`, `webhook_batch_items` | no `DELETE`/`TRUNCATE`; the received payload (`payload_hash`, `raw_json`, a set `raw_body`) is frozen, processing state is not; batch items append-only. `raw_json` is NULL when jsonb cannot hold the signed body (U+0000, an unpaired surrogate, a non-finite number): the bytes are in `raw_body` and such an element is rejected |
| Google records jsonb cannot hold, set apart instead of stored ([below](#records-jsonb-cannot-hold)) | `raw_health_data_rejections` | append-only (trigger); one row per record of one stored exchange, linked to its `raw_api_responses` row, with the parsed record (`element_json`, ASCII escapes) |
| The maintainer's acknowledgement of rejected records; rejected records per retrieval page | `raw_rejection_acks`, `retrieval_event_rejections` | append-only (trigger) |
| Manual measurements and workouts | `manual_measurements`, `manual_workouts` | append-only: the UI only adds entries; a correction is a new entry (for the same measurement time the newest entry wins) |
| HTTP evidence from the Garmin Connect Personal API ([below](garmin.md#garmin-connect-personal-api)) | `garmin_api_responses` | append-only (trigger); SHA-256 of received bytes; JSON bodies preserved except credentials, token and original-file exchanges keep placeholder bodies. Token rows of before 8 November 2026 got theirs from a one-time migration, the only exception to append-only (next row) |
| Archive rows whose stored body was replaced / Saklanan gövdesi değiştirilen arşiv satırları | `archive_redactions` | append-only (trigger). Written only by [migration 0064](../MIGRATIONS.md#token-body-placeholder--20261227_0064_token_placeholder): the changed row's table and ID, time, revision, kept SHA-256 and size, reason. A row in it refuses downgrade. Backups from before the migration still hold the replaced bodies. / Yalnız 0064 göçü yazar; bir satır varsa göç geri alınamaz. Göçten önceki yedekler değiştirilen gövdeleri taşır |
| Every distinct payload of a Garmin record (per kind and calendar day or activity) | `garmin_raw_records` | append-only (trigger); a changed payload is a new row, the earlier row stays; readers take the newest |
| Original Garmin activity FIT versions and completed download/404/410/invalid evidence (a refused body keeps only a reason code, digest and size) | `garmin_activity_files`, `garmin_activity_file_results` | append-only (trigger); identical content reuses a version, changed content appends; included byte for byte in whole-database backup/restore; location traces are private |
| Garmin rows of the normalized tables (`provider = 'GARMIN'`, key `garmin:<kind>:<key>`) | `steps`, `heart_rate`, `sleep_sessions`, `exercise_sessions`, … | rebuilt from `garmin_raw_records` by comparison (unchanged rows untouched, changed rows updated in place); the raw archive stays the truth |
| Parsed Apple Health record versions and original phone payloads | `apple_raw_records`, `apple_payloads` | append-only (SQLite refuses UPDATE and DELETE, PostgreSQL also refuses TRUNCATE). File import stores parsed record bodies with their hashes and provenance. Phone delivery commits the exact bytes once per SHA-256 before processing. [Apple phone receiver](apple.md#phone-receiver) |
| Apple export digests and ZIP directory metadata | `apple_import_packages`, `apple_import_package_members` | append-only (SQLite refuses UPDATE and DELETE, PostgreSQL also refuses TRUNCATE). The original file bytes are discarded after processing. [Apple file digest and member list](apple.md#file-digest-and-member-list) |
| Full-period package import receipts / Tüm dönem paketi içe aktarma makbuzları | `package_imports` | Append-only local ID, import time, manifest SHA-256, format and source software/schema versions, compared row counts and passed result. Later packages carry these receipts; populated history refuses downgrade. / Yalnız eklenen yerel kimlik, içe aktarma zamanı, bildirim özeti, biçim ve kaynak yazılım/şema sürümleri, karşılaştırılan satır sayıları ve başarı sonucu. Sonraki paketler bu makbuzları taşır. Makbuz varsa göç geri alınamaz. [Receipt lifecycle and privacy](export.md) |
| Medication labels for the context journal | `context_journal_labels` | append-only. A label remains available to entries that reference it. |
| Apple import receipts and source inventory | `apple_imports`, `apple_sources` | mutable bookkeeping for import progress and outcome, and for the source's channels, data types and sightings |
| Apple normalized rows (`provider = 'APPLE'`, key `apple:<channel>:<kind>:<key>[:<part>…]`) | shared health tables | projections can be replayed from `apple_raw_records`. Comparisons leave unchanged rows in place, and updates are scoped to Apple rows |
| Test-entry flags on manual measurements (`mark` / `unmark`) | `manual_measurement_flag_events` | append-only (trigger); the latest per measurement is current, the measurement is unchanged |

Migration `20261125_0048_apple_core` refuses downgrade if any of the four Apple tables
contains rows. It also refuses offline downgrade SQL. [Migration notes](../MIGRATIONS.md#apple-archive--20261125_0048_apple_core)

With phone deliveries, `apple_payloads` retains `Automation-Name`, `Automation-Id`,
`Automation-Aggregation`, `Automation-Period`, `Session-Id`, `Content-Type` and
`User-Agent` when supplied. Each is truncated to 255 characters and the bearer
header is excluded. [Privacy](../PRIVACY.md)

### Verbatim Google responses

`raw_health_data.raw_json` is the *parsed* record (jsonb normalizes spacing, key order and some
number spellings). What Google actually sent is kept separately: every HTTP response the client
receives from the Google Health API, one row per exchange, in **`raw_api_responses`**:

- `body`: the body bytes exactly as they came off the wire. The client asks for
  `Accept-Encoding: identity`; should a response arrive compressed anyway, the compressed bytes
  are stored, its `content-encoding` header is kept (and shown as `content_encoding` by
  `healthos responses` / `export-response`), and only the parser sees the decoded JSON.
  PostgreSQL's TOAST compresses the column losslessly on disk. `body_sha256` and `body_size` are
  over exactly the stored bytes; `complete = false` and `error` (e.g. `ReadTimeout`) when the
  connection broke mid-body: what arrived is still stored. `export-response` writes the stored
  bytes unchanged (pipe a `gzip` one through `gzip -dc` to read it).
- The request: `method`, `path`, `query` (the query string as sent, including `pageToken`, a
  pagination cursor) and `request_body` (the JSON of rollUp requests). Request headers are never
  stored, so neither is the access token; a credential-like query parameter would be dropped.
- `status_code` and the response headers `content-type`, `content-encoding`, `content-length`,
  `date`, `retry-after`; `attempt` (0 for the first exchange, retries and token refreshes count
  up), `fetched_at`.
- Provenance: `source` (`sync`, `webhook`, `reconciliation`, `backfill`, `gap-repair`, `probe`,
  `identity`, `devices`), `context_id` (`sync:<uuid>` per run, `webhook:<element hash>` (the
  `webhook_notifications` row), `reconciliation:<uuid>`, `backfill:<job id>`, `probe:<uuid>`) and
  `data_type`.

Error responses (4xx/5xx, including the 503s that are retried) and the probe's, identity and
paired-device responses are stored too. A data page is stored **in the same transaction as its
records**: a crash keeps both or neither, and each new or changed payload in `raw_health_data`
and `raw_health_data_versions` carries `response_id`, the page it was first read from
(`raw_health_data_history` shows it). If storing the records fails, the responses are still kept
in a transaction of their own; also when the task is cancelled (a restart or deploy between
fetching and storing, or during a retry's back-off): the responses already received are then
stored, shielded and for at most 10 seconds, before the cancellation goes on. Not stored: requests that never got a response (connection
refused, timeout before headers), OAuth token exchanges with Google's OAuth server (they carry
credentials), and webhook calls that fail authentication or the signature check (untrusted).

Measured cost: about 4–9 ms more per 1,000-record page (≈ 6–15 %) for inserting the page body in
the same transaction; on disk, the bodies roughly match the raw records themselves, plus every
re-fetch of an overlap window or reconciliation adds its page again (check with
`SELECT pg_size_pretty(pg_total_relation_size('raw_api_responses'))`).

```sh
healthos responses --data-type heart-rate --since 2026-10-20 --limit 5   # metadata, newest first
healthos responses --context webhook:<element hash>
healthos export-response 12345 --output page.json   # the exact bytes; metadata on stderr
sha256sum page.json                                      # equals body_sha256
```

`export-response` refuses (exit 1) when the stored bytes no longer match their SHA-256.

### Records jsonb cannot hold

PostgreSQL `jsonb` holds neither U+0000 nor an unpaired surrogate nor a non-finite number, all of
which Google's JSON can carry (`\u0000`, `\ud800`, `NaN`, `1e400`). One such record used to fail
its page on every attempt, so its data type never advanced. `store_records` checks every
record first (the same check as the webhook ingest, `app/google_health/jsonb.py`) and sets such a
record apart, in the page's transaction, in **`raw_health_data_rejections`** (migration
`20261102_0023`): `data_type`, `source`, `context_id`, `response_id` (the page's
`raw_api_responses` row, which holds the bytes as sent; no foreign key), `ordinal` (its place
among the page's records), `reason` (`jsonb_unrepresentable`), `element_json` (the parsed record
with ASCII escapes: nothing replaced, `NaN`/`Infinity` written as such) and its SHA-256
`element_sha256`. The rest of the page is stored and the next page is requested. Nothing is
sanitized and nothing already archived is touched: a stored record whose new payload is rejected
keeps its stored payload. One row per record of one stored exchange (`UNIQUE (response_id,
ordinal)`); responses are never merged, so every re-fetch adds its exchange and its rejection.
Without an exchange (a caller with parsed records only) `(data_type, source, ordinal,
element_sha256)` keeps a repeat out. A page that rolls back takes its rejections with it.

- A round that rejected a record marks no source deletions: the rejected record may be an
  archived one sent again, and the round cannot show it was returned. The next round of the window
  without a rejection marks what Google no longer sends.
- Retrieval receipts: a rejected record stays in `returned_count` and `returned_times` (Google
  returned it, so coverage does not call its day empty) and is not added to `unplaced_count`; the
  number per page (or failed outcome) is in `retrieval_event_rejections`.
- `/health` is `degraded` with reason `rejected_google_records` while a rejected record is not
  acknowledged; `rejected_records` counts distinct records (data type and `element_sha256`) not
  yet acknowledged. It never hides a worse state.

```sh
healthos rejections                 # newest first, metadata only, with the ack in force (JSON)
healthos rejections --element 7     # the parsed record of rejection 7 on stdout
healthos export-response 12345      # the exchange it came from, byte for byte
healthos rejections --ack 7         # every rejection up to 7 was looked at
```

`--ack` appends to `raw_rejection_acks` (append-only; it only moves forward, a lower id writes
nothing). The same record rejected again later stays acknowledged; a new record turns `/health`
`degraded` again. A rejected record is not in `raw_health_data`: dashboards and Umay do not see it.
How to represent such a value in the archive is a separate decision (RUNBOOK).

### Source deletion events

`source_deleted_at` on a record is its current state. Every change of it is also appended, by
trigger, to **`raw_health_data_events`**: `source-deleted` (marked, with the mark's time, also when
an archive import restores a record as deleted) and `source-returned` (with the fetch that saw it
again and `previous_deleted_at`, the mark being cleared). A record that disappears and comes back
therefore keeps its whole timeline; `healthos history` lists the events next to the
versions. `identity-merged` is appended (by `healthos identity-backfill`, or by the page
that creates a row of a decided device and links it; not by a trigger) when a duplicate row is
linked to the row that holds its record now (see
[Record identity](identity-and-versions.md#record-identity)); it changes nothing on the row.

### Write paths (audit)

Every `UPDATE`, UPSERT and `DELETE` in `app/`, `scripts/` and `migrations/` that touches a table
above, and why it is allowed:

| Write | Table | Verdict |
|---|---|---|
| `store_records` UPSERT (`app/services/archive/storage.py`) | `raw_health_data`, `raw_health_data_seen` | onto the row that holds the record's identity (never re-keyed), and only when it changes; payload change → kept as a version by trigger first (with its last sighting); `last_seen_at`, `source_deleted_at` → `NULL` (logged as an event), `payload_received_at`/`payload_source`/`response_id` change only with the payload; derived `source_*_time`/`source_timezone`. A record returned unchanged is not rewritten: its sighting goes to `raw_health_data_seen` (bookkeeping, never a payload) |
| `store_records` aliases, evidence and links of its new rows (`app/services/identities/identity.py`, `source_chains.py`) | `raw_health_data_identity`, `raw_source_pairs`, `raw_health_data_supersessions`, `raw_health_data_events` (`identity-merged`) | `INSERT ... ON CONFLICT DO NOTHING` / inserts only |
| `store_records` sightings (`app/services/identities/source_chains.py`) | `raw_source_sightings` | first/last sighting widened in place (bookkeeping, no received data) |
| `identity-backfill`, the nightly `identity-reconcile` job and `identity-decide` (`app/services/identities/identity_backfill.py`, `identity_decisions.py`) | `raw_health_data_identity`, `raw_health_data_supersessions`, `raw_source_chains`, `raw_source_chain_events`, `raw_source_pairs`, `raw_source_decisions`, `raw_source_devices`, `raw_health_data_events`, `raw_source_sightings`, `identity_reconcile_state` | inserts only (sightings widened, marked complete); `raw_health_data` and its versions are only read |
| `mark_source_deletions` (`app/services/archive/source_deletions.py`) | `raw_health_data` | sets `source_deleted_at` only (logged as an event); nothing deleted |
| import-restored row takes a newer dump payload (`app/services/archive/raw_history.py`) | `raw_health_data` | only rows the import itself created; the old payload is kept as a version by trigger |
| version renumbering (`import-versions`) | `raw_health_data_versions` | `version` only, in a transaction with `healthos.renumber = '1'` |
| quarantine of rollup records (migration `0002`, applied long ago) | `raw_health_data` | flag columns only, payload untouched |
| batch/element processing (`app/sync/webhook_processing.py`) | `webhook_events`, `webhook_notifications` | operational: `status`, counters, `last_error`, `processed_at`, `failure_count`, `element_count`, filling a missing `raw_body`/`signature_verified_at` once; payload frozen by trigger |
| test-entry flag and its removal (`app/services/archive/manual_flags.py`) | `manual_measurement_flag_events` | inserts only; `manual_measurements` is only read |
| Main sleep selection or return to automatic (`app/services/archive/sleep_choices.py`) | `sleep_main_choice_events` | inserts only; raw, normalized and derived records are only read |
| Apple file package recording (`app/services/providers/apple_packages.py`) | `apple_import_packages`, `apple_import_package_members` | inserts only for fully read ZIP and XML uploads. Earlier import receipts stay intact. |
| Context journal statements and labels (`app/services/archive/context_journal.py`) | `context_journal_entries`, `context_journal_labels` | inserts only. Corrections and withdrawals retain every prior statement. |
| `signature_verified_at` backfill (migration `0003`) | `webhook_events` | operational, fills a NULL |
| OAuth connection, refresh-token replacement and key rotation (`app/services/providers/credentials.py`) | `oauth_credential_versions` | inserts only; migration `20261108_0026` blocks UPDATE/DELETE/TRUNCATE (PostgreSQL ENABLE ALWAYS triggers; SQLite UPDATE/DELETE guards) and refuses downgrade while versions exist. The highest ID for the subject is active; `oauth_tokens` is an untouched legacy fallback. Old versions are preserved. |
| sync state, backfill jobs, reliability state, appearance, display preferences | `sync_state`, `backfill_jobs`, `reliability_state`, `appearance_settings`, `display_preferences` | operational metadata, not received data |
| normalized UPSERTs | `heart_rate`, `steps`, … | derived, see below |
| `downgrade()` of migrations | — | a downgrade that would lose rows refuses ([details](../MIGRATIONS.md#downgrades-that-would-lose-data-are-refused)); versions, responses or events need `-x allow-version-loss=1` after a backup |

Outside the database: `scripts/restore.sh` drops and recreates only its scratch target (never
`health`), and `scripts/backup.sh` prunes old dump *files* by its retention setting (see
[Database backup and restore](#database-backup-and-restore)).

### Derived tables

Normalized tables (`heart_rate`, `steps`, `sleep_sessions`, `scalar_metrics`, …) hold
**derived** projections. Each provider's raw archive retains the original data for rebuilding
its projections, so their UPSERTs overwrite in place and that is acceptable: no received data
lives only there. The `analytics_*` views select projections backed by `raw_health_data`.
[Analytics compatibility](analytics.md#analytics-compatibility)
`garmin_tracks` (FIT track packages, [Garmin FIT tracks](garmin-tracks.md)) and
`garmin_track_sessions` (which upload produced which FIT workout) are derived in the same sense
from `garmin_activity_files` and manual FIT rows: they carry no guard and a downgrade may drop
them. The packages hold location traces, so they are as private as the originals.

A normalized Google row carries the key of its raw row, so a duplicate raw row has a duplicate
normalized row. Linking those rows preserves them. Readers apply Google supersession links
in `raw_health_data_supersessions` through shared eligibility rules
(`app/models/eligibility.py`: `raw_counted`, `normalized_counted` and its SQL text for the views). A
record counts when its raw row is live (not marked deleted at the source), neither its raw row nor
its normalized row is quarantined, and it is not superseded, through a link in force, by a row that
is neither marked deleted nor quarantined. A normalized Google row without a raw row never
counts, and a quarantine on either side hides the record from every reader of Google data. The
dashboard, workout list, Umay's archive tool and, on PostgreSQL, the `analytics_*` views (since
`20261024_0013`) share the underlying Google eligibility rules; the dashboard's
`valid_sources_only` flag, kept for older callers, is the default and changes nothing. A rebuild
of the Google normalized tables from `raw_health_data` therefore gives the same counts. The
dashboard and Umay's top-level daily values also have readers for direct Garmin and Apple
data. A renamed Google record written after `20261021_0012` updates
its existing normalized row using the same key, so no new duplicate appears.

**Which daily values count.** Google, Garmin and Apple daily values exclude negative readings.
Zero counts for steps and for measured time asleep in a positive interval. Resting heart rate,
HRV and SpO₂ must be above zero. The raw record stays unchanged in your archive.
(`app/core/daily_validity.py`)

#### Türkçe · Hangi günlük değerler sayılır

Google, Garmin ve Apple günlük değerlerinde negatif ölçümler hesaba katılmaz. Adımda ve süresi
pozitif bir aralıkta ölçülen uykuda sıfır geçerlidir. Dinlenme nabzı, HRV ve SpO₂ sıfırdan büyük
olmalıdır. Ham kayıt arşivinizde aynen kalır.

## Database backup and restore

Daily backups are automated by [`deploy/systemd/healthos-backup.timer`](../../deploy/systemd/healthos-backup.timer)
(03:30 UTC, `Persistent=true` so a missed run happens after boot), which starts
[`deploy/systemd/healthos-backup.service`](../../deploy/systemd/healthos-backup.service). The service
runs [`scripts/backup.sh`](../../scripts/backup.sh) on the Docker host:

1. On the bundled PostgreSQL deployment, `pg_dump` streams a compressed custom-format archive
   using the same exported snapshot as the inventory. Where the snapshot cannot be set up,
   `docker compose --profile backup run --rm -T backup` streams the ordinary standalone dump
   (the container refuses to write a dump to a terminal);
2. plaintext bytes are counted in memory (an empty `pg_dump` fails even if encryption emits
   a header); the stream is encrypted before it reaches the disk and written atomically as
   `BACKUP_HOST_DIR/health-<UTC stamp>.dump.age` (or `.dump.gpg`);
3. the result is written to `BACKUP_HOST_DIR/last-backup-status.json` on success and on failure.
   The successful dump and its status are published before the optional inventory queries.

The companion `inventory-<complete dump basename>.json.<age or gpg>` records the source database
identity, revision stamps, qualified table row counts and the plaintext dump's SHA-256 and length.
Copy it off-host beside the dump with both names intact, including any collision suffix. Store
the separate plugin recovery point too when applicable. Both files use the same decryption input.
Installed themes are not in the dump either ([what a restore leaves](../RUNBOOK.md#installed-themes-after-a-restore)).
The SHA-256 and length identify the exact plaintext dump bytes. The counts and stamps record what
the producer observed in the shared snapshot. Compare them after a scratch restore for evidence
that the table inventory, counts and stamps match. Equal counts cannot detect same-count changes
to row contents, and the inventory cannot authenticate who made the backup.
An `inventory unavailable` (`yedek envanteri oluşturulamadı`) message alongside a successful
backup means the dump can still be scratch-restored. Dumps made by older scripts remain readable.

**Backups are kept forever.** The script deletes nothing unless `BACKUP_RETENTION_DAYS` is
explicitly set to a positive whole number of days; then, and only after a successful new backup,
`health-*` dumps older than that are removed. Anything else deletes nothing: unset, empty, `0`,
`never`, a negative number or any other text (that last one is reported on stderr, and the backup
still runs). The environment wins over `.env` whenever the variable is set there, even to an empty
value; `.env` is read only when it is not. A large value such as `36500` also works.
The producer removes a companion after successfully removing its dump. It keeps the pair
when the companion cannot be removed, resumes interrupted pair removal, and cleans up expired
orphan companions on later runs. Use the updated producer as the sole retention owner when
sharing storage with the older producer, which prunes dumps without checking for companions.

**Free space.** Before dumping, the script checks the free space of `BACKUP_HOST_DIR`. If it is
below `BACKUP_MIN_FREE_MB` (default: twice the newest dump, at least 1 GiB; 5 GiB before the first
dump), it refuses to start with exit status 1, writes no file and deletes nothing; systemd marks the
unit failed. After each successful backup it prints the remaining free space. A dump interrupted by
a full disk or an error leaves no partial file. To make room, add disk or move old backups (see the
[runbook](../RUNBOOK.md#disk-space-for-backups)); `BACKUP_MIN_FREE_MB=0` disables the guard.

**Status file.** `last-backup-status.json` holds `timestamp` (UTC), `result` (`success` or
`failure`), `message`, `file`, `size_bytes`, `free_bytes`, `required_free_bytes`, `retention_days`
and `pruned_files`. It is replaced atomically on every run, so a stale `timestamp` means the timer
is not running. A failed run also starts
[`healthos-backup-failure.service`](../../deploy/systemd/healthos-backup-failure.service) via
`OnFailure=`, which logs at priority `crit` (`journalctl -p crit -t healthos-backup`) and
broadcasts with `wall`; nothing leaves the host.

The encryption key never lives in `.env` or next to the backups:

| Key source | Tool | Notes |
|---|---|---|
| `BACKUP_AGE_RECIPIENT=age1…` (in `/etc/healthos/backup.env`) | `age` | Preferred: the host holds only the public key; keep the identity offline. |
| `/etc/healthos/backup.key` containing `AGE-SECRET-KEY-…` | `age` | Identity on the host; mode `600`. |
| `/etc/healthos/backup.key` containing a passphrase | `gpg --symmetric` (AES256) | Fallback when `age` is not installed; mode `600`. |

`BACKUP_KEY_FILE` overrides the key path. The script refuses to run if the key file is readable by
group or others. **Store a copy of `/etc/healthos/backup.key` (or the age identity) off the host,
e.g. in a password manager.** Losing it makes every backup unreadable; nothing can recover it. Installation steps are at the top of the service file. Run a backup now with
`make backup` (or `bash scripts/backup.sh`); the path of the new file is printed. It reads the file the
systemd unit loads, `/etc/healthos/backup.env` (`BACKUP_ENV_FILE` to use another), and reruns itself
with `sudo` when that file or the backup directory is root-only.

**Restore drill (non-destructive to the live database):**

```sh
BACKUP_AGE_IDENTITY=/path/to/healthos-backup.age \
  make restore FILE=backups/health-20261020T033000Z.dump.age   # or: bash scripts/restore.sh FILE [db]
```

An `.age` file needs `BACKUP_AGE_IDENTITY` or a key file holding the identity; a server with only
the public key (the recommended setup) must be given the identity for the drill. When `backups/` is
root-only the script reruns itself with `sudo`.

Use the restore scripts only with backups you made. The archive's SQL runs in the live PostgreSQL
service as the database owner, a superuser in the bundled setup. Do not restore archives of
unknown origin.

[`scripts/restore.sh`](../../scripts/restore.sh) decrypts the file (age: `BACKUP_AGE_IDENTITY` or the
key file; gpg: the key file), drops and recreates a scratch database (default `health_restore`,
never `health`), restores into it with `pg_restore --exit-on-error --no-privileges`, and prints per-table row
counts next to the live database's counts plus the restored Alembic revision. Restore uses
`--single-transaction --exit-on-error`: any SQL error rolls back the entire restore.
Before reporting success it compares the restored and live Alembic revisions. A mismatch, missing
revision or failed revision query exits nonzero and keeps the scratch copy for inspection.
The scripts read the live database for comparison. Validate a mismatched dump with
matching application code and migrations in an isolated environment. Drop the scratch database
afterwards.

The [monthly isolated recovery drill](../RUNBOOK.md#monthly-isolated-recovery-drill) restores
the selected pair in a disposable PostgreSQL cluster. It checks the plaintext digest and length,
then counts and revision stamps before migration. The inventory proves the backup is complete
and consistent with itself, not who produced it. Use backups you made. A missing companion can
yield a successful core restore with unverified content. A present invalid companion fails
verification. The sanitized record retains the most recent verified pass across later failures
and unverified restores. The active marker surfaces unfinished work immediately. The drill
assesses plugin recovery separately. Use the paired plugin procedure to recover projections and
private volumes when needed.

### Cold recovery onto a new machine

Follow the [new-machine procedure](../RUNBOOK.md#recover-onto-a-new-machine) for the encrypted
dump, optional encrypted inventory, its ordinary decryption input and any separate plugin pair.
Use trusted backups you made. The CLI restores into a newly created cluster as PostgreSQL
owner and hands its exact PGDATA and helper credential volumes to the reviewed deployment.
Use a release with the CLI and the full migration path from the dump, and keep writers and
backup scheduling off. Lost age identities or GPG passphrases affect backups encrypted with
that key. Plaintext custom dumps need no decryption key, and a still-running source can make
a new backup with a new key. Preserve the current OAuth root for current-format refresh
tokens. Older formats may still require fresh consent.

The inventory proves the backup is complete and consistent with itself, not who produced it.
Missing evidence permits core restored with unverified content. Present invalid evidence
fails the attempt. The cold receipt records core, evidence and plugin recovery separately.
The cold command writes its receipt privately. Read the sanitized drill record or authenticated
health response for monthly drill results.

Use the runbook's pinned `check-handoff --action start-postgres` to reopen only
PostgreSQL and check its physical identity. For applicable plugins, close writer
sessions and match the source runtime and helper role names. Use the same handoff
selection with `--action restore-plugins` and the ordinary decryption input. This
action requires a verified core receipt and checks the encrypted dump and private
volume companion against the recorded digests before touching the projections.

Append the generated private plugin override and restore adopted private files.
Check the projection values and private file digests, receipts, owners, modes, settings
and revision stamps. Check DDL ownership, runtime DML and identity sequence rights on
the cold database and verify that runtime writes to revision tables are denied.
Review final mounts and use the pinned backup action with writers stopped to capture
the replacement dump, inventory and plugin companion together. See the
[new-machine procedure and missing-file table](../RUNBOOK.md#recover-onto-a-new-machine).

A dump contains private health data and Fernet-encrypted OAuth refresh tokens. Google access after
a restore requires the same current `GOOGLE_TOKEN_ENCRYPTION_KEY` and current token format; a different
root or pre-upgrade format requires fresh consent through "Connect Google". `GOOGLE_TOKEN_ENCRYPTION_KEYS_OLD`
is validated but not used to read tokens. Records and backups remain intact. Keep every old root and
the backup key in a safe place outside the backup directory.

**Destructive command requiring explicit confirmation:** replacing the live database deletes its
current objects. Prove a current backup with the drill above, require matching schema revisions,
and confirm the target before use. The Bash block stops on decryption or restore failure and keeps
the app stopped; PostgreSQL rolls back failed restores rather than leaving a partial replacement.

```sh
bash <<'RESTORE'
set -euo pipefail
docker compose stop app
age --decrypt --identity /path/to/identity 'backups/health-<stamp>.dump.age' \
  | docker compose exec -T postgres pg_restore -U health -d health --clean --if-exists \
      --no-owner --no-privileges --single-transaction --exit-on-error
docker compose run --rm --no-deps -T provision-app-role </dev/null   # reapplies the application role's grants
docker compose start app
docker compose exec -T app healthos verify </dev/null   # exit 0 after an honest restore
RESTORE
```

When `backups/` is root-only, run the `age` line with `sudo` as well. `pg_dump` and the server rewrite how triggers and views print, so `verify` compares them with what
the server itself makes of the expected definitions: a restored archive reports no tampering, and a
real change (say a trigger made `WHEN (false)`) still fails as `redefined`.

## Portable export packages

The **omit GPS files and tracks** option excludes FIT files, track packages and their dependent
rows. Retained provider payloads keep their original content. `MANIFEST.json` counts retained rows
with recognised position fields under `residual_location`. Garmin activity coordinates, route
summaries, raw exchanges, plugin bodies, time zones, notes and filenames can still disclose places.
The internal derived-data opt-out produces an incomplete recovery source until the package includes
the inputs needed to replay plugin projections.

**GPS dosyalarını ve rotaları dışarıda bırak** seçeneği FIT dosyalarını, rota paketlerini ve bunlara
bağlı satırları çıkarır. Kalan kaynak kayıtlarının özgün içeriği korunur. `MANIFEST.json` içindeki
`residual_location` bölümü, bilinen konum alanları içeren satırları sayar. Kalan Garmin etkinlik
koordinatları, rota özetleri, ham istek ve yanıtlar, eklenti içerikleri, saat dilimleri, notlar ve
dosya adları yer bilgisi içerebilir. Eklenti izdüşümlerini yeniden üretmek için gereken girdiler
pakete eklenene kadar türetilmiş verileri dışarıda bırakan iç seçenek eksik bir kurtarma kaynağı üretir.

## Integrity verification

**Verification-only command:**

```sh
healthos verify
```

This first checks that every protective trigger exists, is `ENABLE ALWAYS` and still calls its
original function body (a disabled or replaced guard would let deletes through unnoticed), then
recalculates every raw payload hash and every history payload hash, checks that each record has
exactly one current row, that its version numbers run 1..n without gaps, that history rows match
their record's key, and that no version repeats its neighbour's payload, and reports sync errors.
It then recomputes the SHA-256 of every stored Google response body and of every signed webhook
body, and checks that every `response_id` points to a stored response, and that every identity
alias and supersession link matches the rows it names: same data type and key, no cycle of links
of any length (in any state), no link hiding a record whose payload carries a Google id, every
link within one v2 key, its recorded fingerprints and the rows' forms now one or joined by
recorded chain links (at any time: a later rename may have given the holder a newer form), every
`identity-merged` event still with its link, live chains that never fork or cycle, the device log
(`raw_source_devices`, what readers count supersessions by) equal to what the live chains make,
every chain decided by the reconciler on evidence that satisfies the rule (or by the owner, naming
its `raw_source_decisions` row), with sightings for both of its sources that never narrowed since,
every owner decision naming sources that have sightings, the identity tables' keys and checks
unchanged (keys, checks and foreign keys only: NOT NULL constraints, which PostgreSQL 18 lists
too, are not compared), no rule, row-level security or policy on a guarded table, no guard on a
table that is not guarded, and the `analytics_*` views counting exactly as 0013 defines them
(compared on their own columns: a column added to a normalized table later, which `SELECT *`
views do not pick up, is no finding), and no row without a Google id holding payloads of more
than one source in its history (a payload written onto another source's row; a missing
`dataSource` and a JSON `null` one are the same source), and the agreement counts per pair equal to
the latest per-key rows of `raw_source_agreements` summed. Notes, not errors:
records counted more than once within one device (rows of one key and reading that no link in
force joins yet: before the first full run, or until the next one), records with more than one
counted row of one source (an older value beside the one returned last, until the next complete
fetch of their window marks it), the partial index of
source-deleted rows missing (a migration that left it for later next to a dump or transaction;
the note prints the statement), any invalid index on `raw_health_data` (an interrupted concurrent
build, `REINDEX INDEX CONCURRENTLY` to rebuild it, or a `..._ccnew` copy left by an interrupted
rebuild, `DROP INDEX CONCURRENTLY` removes it: it holds no data of its own; both printed, nothing
done by verify), chains refuted or rejected since (no
longer used: the rows they linked count on their own), supersessions no longer in force,
superseded rows that count again because every row holding them was marked deleted, holders that
are in turn superseded by another row (two-link chains), superseded rows holding an older value than their holder, and
superseded rows returned after their holder with another reading or end (hidden behind a stale
holder until a complete fetch of their window marks it), and readable current
`raw_health_data` rows stored under a name of the FIT import namespace without the structure FIT
import writes there. One possible cause is such a name once configured in `EXTRA_DATA_TYPES`
(refused since); the count does not tell the cause, and whether such a row is usable evidence is
decided by the checks that judge evidence, not by this note. FIT import's structure is the file
object (hex digest, `base64` encoding, body text) for
`garmin-fit-file`; for `garmin-fit-exercise` and `garmin-fit-heart-rate` a `FIT` or `GARMIN`
`dataSource` platform and a record with an `interval` and an `exerciseType`, or a `sampleTime`
and a numeric `beatsPerMinute`. One count each for those three names and one combined count for
every other name of the namespace, each printed only when not 0. Earlier versions are not
counted, and a body verify cannot read is an error of its own and not counted. This note itself
carries only those fixed names and the counts, never a row ID, a value or another configured
name; verify's other diagnostics are unchanged and can name a record (a `payload hash mismatch`
line names its type and ID). The rows remain unchanged in the archive; nothing re-types them.
Against a database still at 20261020_0011, or not yet at 20261024_0014 (without
`manual_measurement_flag_events`), it says so and names the upgrade instead of failing on
the missing tables. It exits 1 on any finding. For long-term preservation also monitor PostgreSQL disk health, retain multiple generations of dumps, and periodically restore a dump to a separate local PostgreSQL instance.

**What a digest check proves.** Each raw record keeps the digest its writer took before storage.
`healthos verify` judges the stored body from its text, never from numbers its database driver
decoded: a driver that reads a number as a double rounds `1.0000000000000003` to the same value as
`1.0000000000000002`, so a body changed in a digit past double precision would hash as the
original. Every retained-digest check reads stored text the same strict way before accepting a
digest (the package verifier's stream may hash part of a body before it refuses the rest): in `healthos verify` (Google records and earlier versions, Garmin, Apple and plugin
records, adopted legacy plugin evidence), in legacy plugin replay and in the package verifier
(record and webhook notification digests, at any body size). Text no writer stores is refused: a
floating-point token that is not exactly the decimal value of a double's shortest spelling, a
member name repeated after unescaping (`{"x": 18, "\u0078": 1.5}`), U+0000 or an unpaired
surrogate in a key or string, `NaN`, `Infinity` and invalid JSON (leading zeros, trailing
content). Such a body is a mismatch (exit 1; `source` in the package verifier, or `row` for
invalid JSON in a package row), whatever else it holds; it is never respelled or set apart as
described below, and its value is never printed. Key order, whitespace, escapes and an equal
decimal spelling (`1.50` for `1.5`) are forms a writer's value takes in storage and are read as
that value.

Two outcomes of `healthos verify` are errors (exit 1) like a mismatch but are not proof of
corruption, and are counted apart on the provider's line:

- "unsupported historical text / desteklenmeyen eski metin": the body holds U+0000 in a string,
  is otherwise the strict reading's, and with that one rule set aside it has the retained digest.
  Before PostgreSQL `jsonb` (migration 20261020_0010), the SQLite writer stored such strings;
  `jsonb` cannot hold U+0000, and converting to PostgreSQL requires `raw_json::jsonb`, so only a
  SQLite archive of that time can hold one. Such a record is not verified: this version refuses
  the text by design. The package verifier refuses it as `source` (no PostgreSQL export holds
  it).
- "reader limit / okuyucu sınırı": the body nests deeper than the reader's recursion limit (a
  value inside about ten thousand arrays; the depth depends on the interpreter's stack), so it
  was neither read nor refused. The package verifier's streamed scan has no such limit. Legacy
  plugin replay refuses such a body, and an envelope too deep to encode, with
  `archive_replay_record_limit`.

On the SQLite test engine a retained body is read as its stored bytes and decoded strictly per
row, so an invalid UTF-8 byte makes that body a mismatch; any other column keeps the driver's
strict decoding, and an invalid byte there fails the whole command (exit 1). A match shows that the stored body is consistent with the digest kept beside it. It
does not show who wrote either: the digest sits in the same database, so a change made to both is
not detected.

**Digests the database may have respelled.** PostgreSQL `jsonb` keeps numbers as values: a `-0.0`
the writer hashed reads back as `0.0`, and a float written with an exponent (`1e+16`) as
`10000000000000000`. The digest was taken before storage, so a sound record holding such a number
cannot reproduce it. In its record check, `healthos verify` counts such a record apart on its
provider's line (Google's line is printed only when it has such records), never in the plain
verified count and never as a finding; the exit code stays 0. The stored numbers keep their
values; only their original spelling (such as the sign of `-0.0`) is lost. Which records qualify,
and how they are counted, depends on the provider:

- **Google.** The line covers every row of `raw_health_data` and its earlier versions: Google
  records, FIT file imports and records imported from another HealthOS database. The body as
  stored is always hashed first; a direct match is plainly verified and nothing else is tried.
  Only after a miss, and only on PostgreSQL, are other writer spellings tried: each positive float
  zero as `-0.0`, and each whole number `n` with `|n|` of at least 10^16 as the float `float(n)`,
  but only if the decimal value of that float's shortest spelling is exactly `n` (the spelling
  `jsonb` would have kept). So `1000000000000000100` qualifies (its float is spelled
  `1.0000000000000001e+18`, whose decimal value is `n`), although its nearest double is
  `1000000000000000128`, and that number itself does not qualify. If one of these spellings
  reproduces the digest, the record is counted as
  "verified after respelling / yeniden yazımla doğrulanan" (shown only when not 0, with no further
  note). This proves consistency with the retained digest under a spelling a writer could have
  sent, no more: not that the writer sent it.
  Any other difference is a mismatch, including a value changed beside such a number and such a
  number added by the change. The search is bounded: at most 8 such numbers per record, so at most
  255 alternatives besides the direct hash. A record holding a ninth is not tried at all; whether
  it can be reproduced is left undecided, and it is counted under its own label,
  `not tried, more than 8 respellable numbers / denenmedi, 8'den çok yeniden yazılabilir sayı`,
  followed by a note of its own, with exit 0. A change to such a record, including one next to nine zeros, is
  therefore not detected. A whole number that does not qualify does not count toward the 8.
- **Garmin and Apple** (`garmin_raw_records`, `apple_raw_records`). Whatever the database, a record
  whose digest differs counts as "cannot be reproduced / yeniden üretilemez" if its body holds,
  anywhere, a float zero
  (`0.0`, `-0.0`, `0e0`) or a whole number of 17 or more digits; a plain integer `0` does not count.
  No respelling is tried, so nothing is proven for these records. The cost: a changed record
  holding such a number, including one changed by adding it, is counted there instead of as a
  mismatch.
- **Adopted legacy plugin evidence** over these tables and **the package verifier** (`raw_health_data`,
  its earlier versions, `garmin_raw_records` and `apple_raw_records`) try the same bounded writer
  spellings after a direct miss, but pass a record only when one reproduces its digest. It is then
  counted as verified after respelling: on the plugin family's line of `healthos verify`, and in
  the package verifier's line
  `Records verified after respelling / Yeniden yazımla doğrulanan kayıtlar N` (shown only when
  not 0). Nothing is set apart as not reproducible there: a
  record over the bound, or one no spelling reproduces, is a mismatch (`source` in the package
  verifier). Plugin records are stored as `json`, which keeps their text, and are not respelled.
- **Webhook notifications** are stored as `jsonb` but are not respelled either. The package
  verifier compares a notification with its element in the retained original batch body, read
  in the stored form both sides share; that comparison takes `jsonb`'s spelling into account.
  Without the original batch bytes, only the notification's own digest of its stored text is
  left, so a notification whose `-0.0` or `1e+16` was respelled fails with `source` there.

The restore drill and the cold recovery (`make restore-empty`) run `healthos verify` and pass with
such records. When the "cannot be reproduced" and "not tried" counts together are not 0 they print
`Records not reproducible / Yeniden üretilemeyen kayıtlar: N` (their sum), or
`unknown / bilinmiyor` in place
of N when it detects a line of verify's output that is not one verify prints: a summary
without all four of its counts, a count of more than 18 digits, an unknown, missing, repeated
or misplaced provider line (Garmin, Apple and Plugin/Eklenti are always listed, Google only
before them), or a sentence other than the complete notes after the provider lines (the
"cannot be reproduced" note, then the "not tried" note, each exactly when its count is not 0). A line that is cut or
changed into another valid line (a shorter number, a line cut just before its optional counts)
cannot be detected, so N is exact only up to such changes. Records verified after respelling are
not part of N. Their result, exit code and recorded
status stay the same. Run `healthos verify` for the counts per provider.
[Türkçe](data-safety.tr.md)
