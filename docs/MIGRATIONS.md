# Migration notes

An index of the early revisions, then detailed notes from `20261020_0010` on: what changed, how long it holds which locks and how to roll it back. These notes moved here from the [runbook](RUNBOOK.md), which keeps the operations; each section keeps the heading it had there. Migrations run themselves on `docker compose up` (see [Apply migrations](RUNBOOK.md#apply-migrations)): this page is for upgrading across one of them with care, or for finding out why an old revision behaves as it does.

Commands that say `git pull --ff-only` show the update as it was done when the revision was new; for an installation the general update path in the [runbook](RUNBOOK.md#update-the-application) applies, including the [v0.2.2 path](RUNBOOK.md#upgrade-from-v022) where `git pull` cannot fast-forward.

## Downgrades that would lose data are refused

`migrations/env.py` installs [`app/db/downgrade_guard.py`](../app/db/downgrade_guard.py) in every
Alembic run. It wraps Alembic's own `drop_table` and `drop_column`, so it also covers revisions
written without a check of their own; no migration was edited. Upgrades never drop a table, so they
do not reach it. Restoring a backup remains the way to go back on a live archive
([Apply migrations](RUNBOOK.md#apply-migrations)).

- A table with rows is not dropped, and neither is a column that holds evidence nothing else can
  rebuild (`raw_body`, `is_quarantined`, `quarantine_reason`). The downgrade stops with
  `<table> holds rows; downgrade refused: it would lose data that cannot be rebuilt`.
- A refusal rolls the whole downgrade back. `20261017_0007` commits partway (its `DROP INDEX
  CONCURRENTLY`), so the revisions below it are checked before the first step runs: a refused
  `alembic downgrade base` changes nothing. Tested on PostgreSQL in
  `tests/integration/test_pg_downgrade_refusal.py`.
- Dropped even with rows, because they are rebuilt or are bookkeeping: `derived_days`,
  `reliability_state`, `garmin_pull_state`, `display_preferences`, `google_heart_hours`, `google_heart_projection_state`, `google_step_hours`, `google_step_projection_state`, `coverage_hours`, `coverage_sources`, `coverage_dirty`, `coverage_projection_state`, `garmin_tracks`, `garmin_track_sessions`, `google_summary_discordant_days` (an index the next upgrade rebuilds from the raw archive), `raw_health_data_pending_misses` (first misses of records not yet marked deleted; the previous revision marks on the first complete miss) and `raw_health_data_seen` (its downgrade first copies the sightings back onto the raw rows).
- The older per-revision consent flags still work, for their own tables only, and should follow a
  backup: `-x allow-version-loss=1` (`raw_api_responses`, `raw_health_data_events`,
  `raw_health_data_versions`), `-x allow-identity-loss=1` (the identity tables of `20261021_0012`) and
  `-x allow-flag-loss=1` (`manual_measurement_flag_events`). No flag reaches `raw_health_data`.
- Offline (`--sql`), revisions that must count rows refuse outright, and on PostgreSQL the
  guard writes its check into the script, so the script refuses when it runs.

**Limit.** The guard sees only those two Alembic operations. SQL a revision runs through `op.execute`
is invisible to it, and only the listed columns count as evidence: the
`raw_health_data.response_id`, `payload_source` and `payload_received_at` columns that the
downgrade of `20261020_0011` drops are protected only by that revision's own check, which
`-x allow-version-loss=1` lifts.

## Early revision index

| Revision | Change |
| --- | --- |
| `20260818_0001` | Initial raw-first schema and normalized tables |
| `20260818_0002` | Quarantine columns, pre-fix rollup flags and filtered analytics views |
| `20260818_0003` | Webhook body and verification fields, notifications and batch membership |
| `20260819_0004` | Persistent reliability state and raw update-time index |
| `20260930_0005` | Separate manual body measurements |
| `20261001_0006` | Separate manual workouts |
| `20261017_0007` | Raw stream freshness index |
| `20261020_0008` | The `abandoned` backfill job status |
| `20261020_0009` | Shared appearance settings |

## `20261020_0010` (raw_json json → jsonb)

This one rewrites `raw_health_data`, `webhook_events` and `webhook_notifications` (and rebuilds
their indexes) under an exclusive lock. It runs before the app serves, so the app is down until it
finishes: expect seconds to a few minutes for a few hundred thousand raw rows, during which
webhooks fail and Google retries them. The rewrite needs free disk of roughly the size of those
tables. It first reads every row both ways and aborts, converting nothing, if any payload would
read back differently as jsonb (`-0.0`, a float written as `1e+16`, a `\u0000` escape).

```sh
docker compose exec app alembic current          # expect 20261020_0009
docker compose exec postgres psql -U health -d health \
  -c "SELECT pg_size_pretty(pg_total_relation_size('raw_health_data'))"
df -h /var/lib/docker
make backup                                       # mandatory: the only exact rollback
git pull --ff-only
docker compose up -d --build
docker compose logs -f migrate                    # wait for "Running upgrade ... 20261020_0010"
docker compose exec app alembic current          # expect 20261020_0010 (or a later head)
docker compose exec app healthos verify     # payload hashes still match
api /health
```

If the log shows `raw_json -> jsonb would change ...` or `unsupported Unicode escape sequence`,
nothing was converted and the database is still on `20261020_0009`; check out the previous commit,
rebuild, and report the listed row keys. `alembic downgrade 20261020_0009` converts back to `json`
with every value kept, but the stored text is jsonb's spelling, not the original; restore the
backup if the original text is needed.

## `20261020_0011` (raw versions, verbatim responses, delete guards)

Adds `raw_health_data_versions`, `raw_api_responses` (exact Google response bodies),
`raw_health_data_events` (source-deletion timeline), three nullable columns on `raw_health_data`
(`payload_received_at`, `payload_source`, `response_id` with a `NOT VALID` foreign key), the
version, event and guard triggers (no `DELETE`/`TRUNCATE`/identity change on `raw_health_data`,
append-only history, responses and events) and the `raw_health_data_history` view (see
[What is preserved where](reference/data-safety.md#what-is-preserved-where)). It copies and rewrites no rows:
existing records become version 1 implicitly, and the foreign key is added `NOT VALID`, so the
upgrade is catalog-only: measured 0.02 s on a synthetic 500,000-row, 393 MB `raw_health_data`
(PostgreSQL 16), independent of table size; no extra disk; the exclusive lock on
`raw_health_data` lasts only that moment. The app restarts as for any update (a few seconds;
Google retries webhooks). From then on `raw_api_responses` grows by every page fetched (see the
size query in the reference).

**Do not deploy while the nightly backup runs** (the timer starts it at 03:30 UTC; it takes as long as
the dump). `pg_dump` holds a lock on every table until it finishes, and the upgrade needs an
`ACCESS EXCLUSIVE` lock on `raw_health_data` (and locks on the webhook and manual tables). The
upgrade sets `lock_timeout = 30s`: if it cannot get a lock within 30 seconds it stops with
`20261020_0011 could not lock its tables within 30s ... retry`, changes nothing (the database stays
on `20261020_0010`), and readers were blocked for at most those 30 seconds instead of until the dump
ends. The one-shot `migrate` service then exits and has `restart: "no"`, so nothing retries it and
the app does not start: run `docker compose up -d` again once the backup has finished. To wait
instead, check first:

```sh
systemctl is-active healthos-backup.service      # "inactive" (not "activating"): no backup running
systemctl list-timers healthos-backup.timer      # next run not within the next minutes
```

```sh
make backup
docker compose exec app alembic current          # expect 20261020_0010
git pull --ff-only
docker compose up -d --build
docker compose logs migrate | grep 20261020_0011 # "Running upgrade 20261020_0010 -> 20261020_0011"
docker compose exec app alembic current          # expect 20261020_0011 (head)
docker compose exec app healthos verify     # exit 0: guards in place, hashes match
api /health
# After the next scheduled sync (or `docker compose exec app healthos sync heart-rate`):
docker compose exec app healthos responses --limit 3   # pages are being kept
```

### Rolling back the application after `20261020_0011`

Do **not** downgrade the schema. `alembic downgrade 20261020_0010` refuses as soon as
`raw_api_responses` (or the history or event tables) holds a row, which is minutes after the first
sync, by design: downgrading would drop exactly the data this revision keeps. (`-x
allow-version-loss=1` would force it; never use it on the live archive. An offline `alembic
downgrade --sql` script contains the same check as a `DO` block.) The previous image cannot simply
be started either: its container command is `alembic upgrade head && uvicorn ...`, and its
`alembic upgrade head` fails with `Can't locate revision identified by '20261020_0011'`, so the app
never starts.

Roll back by running the previous image **with only the uvicorn command** (no Alembic), against the
0011 schema as it is:

```sh
cat > /tmp/healthos-no-migrate.yml <<'YAML'
services:
  app:
    command: ["sh", "-c", "exec uvicorn app.main:app --host $${APP_HOST:-127.0.0.1} --port $${APP_PORT:-8000} --no-access-log --no-proxy-headers"]
YAML
git checkout <previous commit>                   # the one running before the update
docker compose -f docker-compose.yml -f /tmp/healthos-no-migrate.yml up -d --build app   # plus your usual -f overrides
docker compose exec app alembic current          # still 20261020_0011: nothing was dropped
api /health
```

The previous code works against the 0011 schema: the new columns are nullable, nothing it does is
refused by the guards (it never deletes or truncates raw, webhook or manual rows), and the version
trigger still keeps every replaced payload. Verified on 2026-10-20 (PostgreSQL 16) with the release
before 0011 (commit `0b08a27`) on a database migrated to `20261020_0011`: its `alembic upgrade
head` fails as described, `uvicorn` alone starts and serves `/health/live`, its PostgreSQL
integration tests for storage, sync, dashboard and freshness pass (only its migration tests fail,
because they expect `20261020_0010` as head), and its `healthos verify` passes. While it runs,
Google responses are not stored in `raw_api_responses` and new payloads carry no `payload_source`
or `response_id`, so roll forward: check out the fixed release and run a plain `docker compose
up -d --build` (without the override; the 0011 migration is already applied, so Alembic has nothing
to do). Keep using the override file for every restart until then; a plain `up` of the old code
fails at Alembic.

## `20261021_0012` (record identity, source chains, superseded duplicates)

Adds `raw_health_data_identity` (fingerprint-specific v2 key → raw row), `raw_health_data_supersessions`
(duplicate row → the row holding its record now), `raw_source_chains` (source fingerprint → the
same device after a rename or a dropped package suffix), `raw_source_chain_events` (a chain that
turned out to join two devices), `raw_source_pairs` (evidence of two devices: one response
returned a key under two sources with two values), `raw_source_decisions` (your decisions,
`identity-decide`) and `raw_source_devices` (each chained source's device, what readers count
duplicates by), all append-only with `ENABLE ALWAYS` guards; `raw_source_sightings`
(first/last sighting per source, widen-only guard); the bookkeeping tables
`identity_reconcile_state` and `fetch_rounds`; and one partial index on `raw_health_data` (its
source-deleted rows). It replaces the `analytics_*` views so they count what the dashboard counts
(no source-deleted rows, no rows superseded by a live row through a link in force). See
[Record identity](reference/identity-and-versions.md#record-identity). It copies no rows and alters no existing table.
The partial index of source-deleted rows is built first, `CONCURRENTLY` and outside any
transaction: writers are never blocked by it, however large the table. A concurrent build that
fails (a timeout, a cancel) leaves an invalid index behind, so the upgrade starts it only while no
other client session of the database (autovacuum does not count) holds a transaction or snapshot
open (however briefly: a `pg_dump` just begun counts) or a lock on `raw_health_data` beyond reading
it, and gives it no timeout (no lock or statement timeout, whatever the role or database sets: a
dump started during the build is waited for; writers are not). Otherwise it prints
`ix_raw_health_data_source_deleted is left for later` with the statement that builds it, and goes
on without it (the `analytics_*` views are only slower); `healthos verify` notes it until you
run that statement (`CREATE INDEX CONCURRENTLY IF NOT EXISTS ...`, also with the app running, when
no dump runs). An index left invalid by an interrupted build is not touched by the upgrade; verify
names it with `REINDEX INDEX CONCURRENTLY ix_raw_health_data_source_deleted`, and names any other
invalid index on `raw_health_data` (a `..._ccnew` copy of an interrupted rebuild: `DROP INDEX
CONCURRENTLY` it, it holds no data) - run those yourself when nothing else runs.
The foreign keys need a SHARE ROW EXCLUSIVE lock on `raw_health_data`, which a running `pg_dump`
does **not** block (tested), but a writing transaction does, and replacing the `analytics_*` views
needs each view for a moment (a long reader of a view holds it). The upgrade creates its tables
first, then in one attempt replaces the views (waiting at most 100 ms for a reader of each) and
takes the lock with `NOWAIT`; a failed attempt releases everything and is retried every few hundred
milliseconds for up to `lock_timeout` (30 s, `-x lock-timeout=...`), so no writer queues behind the
upgrade; once both are held, the foreign keys are added and it commits (writers wait
milliseconds). When no attempt succeeds it fails with `20261021_0012 could not lock its tables
within 30s`, changing nothing: stop a CLI `backfill`/`import-versions` first.

**The model.** The live write path never decides that two `dataSource` forms are one renamed
device, and it writes a record only onto a row of **its own** fingerprint (a changed payload is a
version): no row ever holds another source's payload. A record of a fingerprint joined to another
by a decided chain gets a row of its own that is linked at once to the device's row showing the
same reading (counted once); any other fingerprint gets rows of its own (`synthetic:v2s:…`). So a
rename nobody decided yet is **counted twice** (both rows visible) until the reconciler links the
rows, and a genuinely distinct device is never hidden. No returned Google record is ever
hidden: a superseded row counts again when the row holding it is marked deleted, and a returned
value that differs from what the row hiding its own shows gets a row of its own. A complete fetch
does not mark a row as deleted while another source that may be its device renamed returns the
same reading (the mark is deferred, never guessed, and listed under `identity_deferred_deletions`
in `status`). A duplicate is hidden only while the two sources it was linked across are one device:
rejecting a wrong chain (or deciding two sources distinct) counts both sides again at once, each
device once, and the opposite decision undoes that exactly. The **reconciler** (`healthos identity-backfill`) decides
chains only when every
fingerprint's whole sighting history leaves no doubt, and links the duplicates; it runs once in
full after the deploy and then **nightly** as the scheduler job `identity-reconcile`, started when
the scheduled Google reconciliations of the night have ended (incremental: rows changed since its
last run; `IDENTITY_RECONCILE_ENABLED`; with `RECONCILIATION_ENABLED=false` at
`IDENTITY_RECONCILE_HOUR_UTC`:`IDENTITY_RECONCILE_MINUTE`, 02:30 UTC). Everything it leaves open, and every
chain it decided, is listed in its report and in `healthos status`; **you** decide those with
`healthos identity-decide` (below). Double counting after a rename therefore lasts until the
next night, or until you decide a case the rule leaves open.

Order: **backup → deploy → `identity-backfill --dry-run` → review → `identity-backfill` → verify →
review the chains and open cases, decide them (`identity-decide`) → check that the nightly job is
active**. The scheduler, webhooks and manual syncs can keep running throughout: a page being
stored and a deletion check hold a shared lock per data type, each reconciler batch the exclusive
one (it tries for it without queueing writers behind it, waits in the queue at most 1 s, and once
it holds it at most 2 s for any row another transaction holds, then backs off and retries, saying
so on stderr, so no sync waits behind it for long), and a second run refuses at once with
`identity-backfill refused: another identity-backfill is running`. A `--dry-run` takes no lock.

```sh
make backup
docker compose exec app alembic current          # expect 20261020_0011
git pull --ff-only
docker compose up -d --build
docker compose exec app alembic current          # expect 20261021_0012 (or a later head)
df -h /var/lib/docker                            # room for the aliases (below)
docker compose exec -T app healthos identity-backfill --dry-run > /tmp/identity-dry.json
```

The alias table holds about one row per raw row without a Google id, a few hundred bytes each
with its index: check that the volume has room for that beside the archive before the full run.

The dry-run report's fields, deciding what the reconciler left open, the morning-after checks and the run's duration moved to [Identity review and decisions](RUNBOOK.md#identity-review-and-decisions).

Rolling back the application: as for 0011, never downgrade the schema (`alembic downgrade
20261020_0011` refuses while the append-only tables or the sightings hold rows;
`-x allow-identity-loss=1` would drop the links, chains, decisions and sightings, never on the
live archive; a re-upgrade and backfill afterwards links the same rows again without repeating
their `identity-merged` events, while your decisions would have to be made again). The previous
image runs against the 0012 schema with the no-migrate override above; it ignores aliases, chains
and links (and does not run the nightly job), so its dashboard counts the duplicates again and new
renames duplicate again until you roll forward.

## `20261024_0013` (analytics views count what every reader counts)

Replaces the `analytics_*` views (`CREATE OR REPLACE`, same columns; no table, row or index
changes): a normalized row also needs a live, unquarantined raw row with its key, as the
dashboard, its history, Umay's tools and the workout list require (docs/reference/data-safety.md, Derived
tables). It waits at most 100 ms per attempt for a reader of a view and retries until
`lock_timeout` (30 s, `-x lock-timeout=...`); when no attempt succeeds it fails with
`20261024_0013 could not replace the analytics_* views`, changing nothing: retry once the reader
(a long analytics query) has finished.

```sh
make backup
git pull --ff-only
docker compose up -d --build
docker compose exec app alembic current          # expect 20261024_0013 (head)
docker compose exec app healthos verify     # exit 0: the views are the ones of 0013
```

`alembic downgrade 20261021_0012` restores the views of 0012 the same way; the previous image
then runs against them unchanged.

## `20261024_0014` (test-entry flags on manual measurements)

Adds `manual_measurement_flag_events`: one row per decision to mark a manual measurement as a test
entry (`mark`) or to clear that (`unmark`); the latest row per measurement is its state. The
measurement rows are never changed (`manual_measurements` stays append-only). The table refuses
`UPDATE`, `DELETE` and `TRUNCATE` like the 0011 tables, and `healthos verify` checks its
triggers. Fast and lock-free for existing tables: an empty table, its index and its triggers (no
foreign key, so `manual_measurements` is not locked).

Marking an entry, what a flagged entry does, and the API are in [Mark a manual entry as a test entry](RUNBOOK.md#mark-a-manual-entry-as-a-test-entry). `alembic downgrade 20261024_0013` refuses while the table has rows (`-x allow-flag-loss=1` would drop the decisions, never on the live archive).

## Coverage and retrieval receipts — 20261025_0015

Run `alembic upgrade head` first. The migration adds the `retrieval_receipts`, `retrieval_events`
and operational `retrieval_checkpoints` tables, their indexes and the receipt guards; it does not
touch existing raw and manual records. UPDATE/DELETE and PostgreSQL TRUNCATE are refused on the
receipt/event tables; the guards are checked by
`healthos verify`. While receipts exist, a downgrade refuses the data loss.
No receipts are backfilled for the past; old successful jobs and `fetch_rounds` are not proof of
completeness.

Incremental (including webhook and reconciliation) and backfill fetches record every attempt.
The page event is committed in the same transaction as the records and the checkpoint. The
operational receipt pointer can change and is not historical evidence; it ties the token to a
specific page event. An earlier receipt is not inferred from the same token. The returned count of a rolled-back page stays in the failure event; that event does not prove the records were persisted. After the last page, a
result event is added; the receipt is not updated. Resumption is bound to the token digest of the
saved page; an old token without a receipt does not prove completeness even if it reaches the
last page. When the token is reset, a separate first-page attempt is opened. A failure, a
cancellation or a process interruption does not turn a partial attempt into a success.
If Google returns a `nextPageToken` it already gave in the same attempt (a cyclic page),
that page's records and responses are stored like a normal page, but no page event is written and
the checkpoint and `last_successful_sync` do not advance; the fetch fails with `RepeatedPageTokenError
(repeated_page_token)` and the returned count stays in the failure event. The next fetch
resumes from the same token; records that arrive again are not duplicated. Once Google is fixed, the
chain can reach the last page and prove the day.

The period and data type are selected under **Sistem → Durum → Google kapsaması → Ayrıntıları aç**. Long content
scrolls inside the window. `GET /api/sync/coverage` uses the existing session/bearer authentication:

```text
/api/sync/coverage?start_date=2026-09-01&end_date=2026-09-07&timezone=Europe/Istanbul&data_type=steps
```

Dates are inclusive, at most 31 days; `timezone` is required. `data_type` is optional. Types are
paginated alphabetically: `limit` 1–4, `offset` 0–1000; follow `next_offset` in the response. The
server reduces a page to at most 62 type/day cells. The summary counts only that page's closed
type/days. 12 KiB per response; at most 2000 receipts, 5000 event metadata records, 8 MiB of time data from pages overlapping the period and
100000 period records per type are read. Exceeding a limit returns a structured 413 instead of a
truncated success.

`has_value` uses the existing eligibility/exclusion rules; sources stay on separate rows.
For types with `presence_basis=eligible_record` it means a non-excluded record exists; it does not
prove the accuracy of the scalar or of the measurement frequency. `retrieval` is independent of it:
`completed_with_records`, `completed_empty`, `incomplete`, `not_attempted`, `unknown`. Returned records include
excluded records; it is not a count of inserted or updated rows. `returned_records` counts the
day's proven return observations (re-fetches included); it is null when the day cannot be determined.
A window's total is not distributed across days. History without receipts is not called "never
fetched": `not_attempted` is only a closed day that no attempt touched and that begins after the
first receipt (`receipts_since`, allowing for the civil UTC-offset margin); since then every Google
read leaves a receipt. An older day without receipts stays `unknown`.

Daily filters are evaluated by civil date, sleep by its end time, and other sessions by the
UTC-offset bounds of a civil start. Physical days can be 23 or 25 hours long in the selected time
zone; second precision and rollup minute alignment are preserved. Today does not count as a closed
day; the evidence horizon is the start of the first page attempt. A query that crosses midnight or
continues into the next day does not show as completed a day that was still in the future when its
first page began. Catalogs without a time
filter have no daily value or retrieval evidence (`no_time_filter`). Umay's coverage
card (schema 2, 12 KiB) uses the same receipt reader: for each metric it counts closed days by
retrieval state and separates days without a value under `without_value` into `empty_response`,
`returned_without_value`, `not_retrieved`, `incomplete` and `unknown`; when a single metric is
requested it lists consecutive gap periods (`gaps`, at most 31). A period exceeding the receipt
budget is read in smaller parts; if a single day still exceeds it, the day becomes `unknown` with `retrieval_evidence_limit`.

## Reconciliation difference history — 20261025_0016

The migration only adds the `reconciliation_runs` and `reconciliation_results` tables.
The daily/weekly job, `healthos reconcile` and the watchdog use the same reporting path.
No estimated difference report is produced from history without receipts or reports. On a
database that holds reports, a downgrade is refused; the raw archive, the versions and the
immutable retrieval receipts are preserved.

`GET /api/sync/reconciliation?offset=0&limit=20` is read with the existing session/bearer
authentication; it starts no new job. `limit` 1–100, `offset` 0–10000; invalid values return 422.
The response contains `runs`, `total`, `offset`, `limit`; for an empty history `runs=[]`, `total=0`.
Runs are ordered `started_at DESC, id DESC`, and each run's `types` results `data_type ASC`.
Pages are per run; a run's type results are never split across pages.

Each run keeps the requested range, its id, start/end, status and a safe error type. Type results
have `inserted`, `updated`, `unchanged`, `source_deleted` and
`pages_committed`. These are operations committed during that run;
no raw value, token or exception message is copied into the report. The counters are in the same
transaction as the record/page/checkpoint or deletion operation. A rollback is not counted; even if
a later page or window fails, earlier commits stay in the report. The same content arriving again
is not counted as new or changed. A token resumption from another, earlier window is not added to
this request's differences.

`completed` is written when every type's fetch has completed, `partial` when at least one requested
page or type completed before the failure, and `failed` when a failure occurred without such
progress. A cancellation is `cancelled`. Types stay `pending` before they start and `running` while
they run. If the process is interrupted before it can write a result, the report stays `running`
with a null end; reading does not turn that into success. The watchdog accepts as a successful
recovery only a finished persistent report under its own id with every type completed; the
cooldown, live sync and conflict locks are preserved.
A successful token resumption does not mean the whole range was fetched again from the first page;
the proof of completeness is still in the retrieval receipts. A source deletion is marked with
`source_deleted_at` only within the scope of the existing complete fetch; identity deferrals do
not change.

## Webhook diagnostics table — 20261025_0017

Adds `webhook_status_events` (a `reason` and a time, no value from the request) and one index, for
the causes behind [The webhook went quiet](RUNBOOK.md#the-webhook-went-quiet). A new table only: no
existing row is read or changed, and duration does not depend on the size of the archive. Downgrade
refuses while the table holds a row, and refuses `--sql` outright.

## Derived days and invalidation triggers — 20261025_0018

Adds `derived_days`, the versioned daily read model behind Umay's interpretation tools, and triggers
that mark a day as needing a rebuild when the records behind it change. Nothing from the archive
lives only in `derived_days`, so it is safe to rebuild, and no archive row, manual row or existing
guard is changed. `CREATE TRIGGER` takes a `SHARE ROW EXCLUSIVE` lock on each source table: writers wait for
it, a running `pg_dump` does not block it. The migration waits at most 5 s for a lock
(`SET LOCAL lock_timeout`), then fails with nothing changed; run `docker compose up -d` again.
Duration does not depend on the size of the archive. Downgrade drops the triggers, their functions
and `derived_days`.

SQLite gets equivalent triggers from this revision and keeps them; `20261025_0020` and the trigger
changes of `20261108_0028` are PostgreSQL only.

## Guards on the webhook diagnostics — 20261025_0019

Makes `webhook_status_events` append-only with guard triggers (UPDATE, DELETE and, on PostgreSQL,
TRUNCATE are refused). No row is changed. Downgrade removes only the guards; the rows stay, and
`20261025_0017` still refuses to drop them.

## Derived triggers fenced by data type — 20261025_0020

Narrows the PostgreSQL triggers on `raw_health_data`, `raw_health_data_supersessions` and
`raw_source_devices` to the five data types that feed derived days, so writes of other types no
longer take the advisory fence or dirty a day. No source row and no other function changes. PostgreSQL
only; a no-op on SQLite. Downgrade restores the triggers of `20261025_0018`.

## Signed webhook bodies jsonb cannot hold — 20261031_0021

PostgreSQL jsonb cannot hold U+0000 (`\u0000`), an unpaired surrogate (`\ud800`) or the
non-finite numbers (`NaN`, `Infinity`, `1e400`) that Python accepts. Such a signed body used to
fail on the write to `webhook_events.raw_json` and roll back the whole intake; the raw bytes were
never stored. This migration makes two columns nullable and adds two constraints: a row has
`raw_json` or `raw_body`; an element whose `raw_json` is NULL has been rejected. Existing rows are
neither read, changed nor deleted. Dropping NOT NULL requires an ACCESS EXCLUSIVE lock on two
tables; unlike 0012–0020, a running `pg_dump` blocks it. The migration waits at most 30 s for the
lock (changed with `-x lock-timeout=2min`); if it cannot get it, it stops with the error
`20261031_0021 could not lock ... retry`, changing nothing; run it again when the backup has
finished.

Such a body is stored byte for byte in `raw_body` (`payload_hash` remains the SHA-256 of those
bytes), and `raw_json` stays NULL. An element that cannot be held is rejected with `raw_json` NULL
and its derived columns empty; its original is in the batch's `raw_body`, in
`webhook_batch_items` order. Clean sibling elements are processed. Unstorable elements can get the
same `element_hash` for different spellings that `json.loads` reduces to one value (`1e400`, `2e999`
and `Infinity` all become inf). No data is lost: each element's bytes are in its own batch's
`raw_body` and `webhook_batch_items` order, and the element is rejected anyway. While a row with
NULL `raw_json` exists, `alembic downgrade 20261025_0020` is refused, changing nothing.

## Shared display preferences — 20261102_0022

Adds the single-row `display_preferences` table (`id = 1`, a `schema_version` and a JSON value), so
the time zone choice and body model rotation (`motion`, since called figure animation) apply on every device instead of one browser. A new
table only: no lock on an existing table. Downgrade drops it even when the row exists: it is one display setting,
not received data.

## Google records jsonb cannot hold — 20261102_0023

The sync side of the webhook-body problem (0021): if a single record Google returned carried a
value jsonb cannot hold (`\u0000`, an unpaired surrogate, `NaN`/`Infinity`/`1e400`), the page was
rolled back on every attempt and that data type never advanced. Now such a record is set apart
into the `raw_health_data_rejections` table before the page is stored, in the same transaction; the
rest of the page is stored, the next page is requested and the type advances. No value is sanitized
or changed, and no row in the archive is overwritten. The bytes Google sent are, as always, in the
page's `raw_api_responses` row (one row per exchange; responses are not deduplicated); the
rejection row links to it with `response_id` and `ordinal` (the place in the page), and also keeps
a parsed copy of the record with ASCII escapes in `element_json`.

The migration only adds three new tables, their indexes and guard triggers; there is no ALTER of or
foreign key to an existing table, so it takes no lock on existing tables and can also run during the
nightly backup (`pg_dump`). All three tables are append-only (UPDATE/DELETE/TRUNCATE are refused;
`healthos verify` checks them). While one of the tables holds a row, `alembic downgrade 20261102_0022`
is refused, changing nothing.

A round with a rejection marks no source deletion (the rejected record may be a new form of an
archived record; the round cannot show it). Marking waits for the first round without
a rejection; that happens by itself once the record is fixed at Google or leaves the window. In the
retrieval receipt a rejected record stays in `returned_count` and `returned_times` (Google returned
it; coverage does not count that day as empty) and is not added to `unplaced_count`; its number is
kept separately in `retrieval_event_rejections`.

Day-to-day handling (the `/health` reason, the `healthos rejections` commands and acknowledgements) is in [Rejected Google records](RUNBOOK.md#rejected-google-records).

## Garmin raw archive — 20261107_0024

Adds `garmin_api_responses` (every HTTP exchange) and `garmin_raw_records` (one row per kind, key and
distinct payload), both append-only by guard trigger, and `garmin_pull_state` (bookkeeping per kind;
see [Garmin](reference/garmin.md#garmin-connect-personal-api)). Only new tables, their indexes and guards: no lock on
anything that exists, so a running `pg_dump` neither blocks nor fails it, and no existing row is
read. Downgrade refuses while either archive table holds a row, and refuses `--sql` outright.

## Provider of normalized rows — 20261107_0025

Adds `provider` (`NOT NULL DEFAULT 'GOOGLE'`) and `source_record_id` to each of the fifteen normalized
tables. Only `ADD COLUMN`: on PostgreSQL a constant default is a catalog change with no rewrite, so
duration does not grow with the row count (2 ms for 20,000 rows on SQLite; not timed on PostgreSQL).
No index is added and every existing row reads `GOOGLE` through the default. `ADD COLUMN` still takes a
brief `ACCESS EXCLUSIVE` lock on each table, and this revision sets no `lock_timeout`, so by
PostgreSQL's lock rules it waits for a running `pg_dump` (not measured): update outside the backup
window. Downgrade refuses while any table holds a non-Google row, whose provider would otherwise be
lost; otherwise it drops the two columns.

## Placeholder for v0.2.2 — 20261109_p001

An empty bridge with its own identity, separate from the Apple extension's `20261107_a001`.
Older core releases translated a stored `20261107_a001` stamp to `20261109_p001` when the
Apple revision was absent. The current online upgrade translates an eligible `20261107_a001`
stamp to its core parent `20261107_0025` and runs the empty bridge normally. The bridge changes
no schema or records and joins the main line at `20261109_0029`.
See [Upgrade from v0.2.2](RUNBOOK.md#upgrade-from-v022).

## Append-only OAuth credentials — 20261108_0026

Adds `oauth_credential_versions`: every connection, refresh-token replacement and key rotation is a
new row, the highest id for a subject is active, and guards refuse UPDATE, DELETE and (on PostgreSQL)
TRUNCATE. `oauth_tokens` is left untouched as the fallback for credentials written earlier. A new table
only. Downgrade refuses while the table holds a row, and refuses `--sql` outright.

## Recorded Google account changes — 20261108_0027

Adds `google_account_rebind_events`, append-only, one row per deliberate change of the Google account
(old and new health user id), with a unique foreign key to the credential version that made it. A new
table only; its foreign key points at the table `20261108_0026` added. Downgrade refuses while the table holds a row, and
refuses `--sql` outright.

## Deferred derived-day invalidation — 20261108_0028

Writers used to bump `derived_days` once per row inside their own transaction, so two syncs over
overlapping days could deadlock. Since this migration, triggers record each dirty day in
`derived_day_pending` (per transaction) and a deferred constraint trigger bumps the days once at
commit, in key order, so a day's `revision` changes when the writing transaction commits and is
not visible inside it. Garmin rows, which never join a Google raw row, no longer invalidate or take
the fence. A page transaction that PostgreSQL still aborts for a deadlock or serialization conflict
(`40P01`, `40001`) is retried, four attempts in total, and logged as
`DATABASE_CONFLICT_RETRY`; a remaining conflict is reported as `database_deadlock` or
`database_serialization` and is transient. Downgrading restores the previous triggers and refuses
if a pending row exists (none exists outside a writing transaction). SQLite keeps its earlier triggers.

Locks: `CREATE OR REPLACE TRIGGER` takes `SHARE ROW EXCLUSIVE` on each source table, so writers wait
and a running `pg_dump` does not block it; the migration waits at most 5 s for a lock (`lock_timeout`), then
fails with nothing changed. Duration does not depend on the size of the archive.

## Merge of the v0.2.2 line — 20261109_0029

A merge revision with parents `20261108_0028` (installs of `main`) and `20261109_p001` (the bridge for
v0.2.2 stamps). Its own identity is unchanged. It runs no SQL in either direction.
`alembic upgrade head` from either line passes through it, and
`alembic current` then prints `20261227_0066_weight_provider (head)` ([Weight ranges by provider](#weight-ranges-by-provider--20261227_0066_weight_provider)). The preceding step is the [table rewrite after the placeholder](#table-rewrite-after-the-placeholder--20261227_0065_token_rewrite). [Token body placeholder](#token-body-placeholder--20261227_0064_token_placeholder) was added in `0064`. [Daily validity method generation](#daily-validity-method-generation--20261213_0063_daily_validity) was added in `0063`. [Plugin append-only insert guards](#plugin-append-only-insert-guards--20261211_0062_plugin_no_replace) were added in `0062`. [Package import receipts](#package-import-receipts--20261208_0061_package_imports) were added in `0061`. [Context journal](#context-journal--20261203_0056_context_journal) was added in `0056`. [Apple file packages](#apple-file-packages--20261203_0055_apple_packages) were added in `0055`. [Main sleep choices](#main-sleep-choices--20261203_0054_sleep_main_choices) were added in `0054`. [Pending source misses](#pending-source-misses--20261128_0053_pending_misses) were added in `0053`. [Coverage hour cells](#coverage-hour-cells--20261128_0052_coverage_cells) were added in `0052`. [Raw record sightings](#raw-record-sightings--20261128_0051_raw_seen) were added in `0051`. [Google step packets](#google-step-packets--20261128_0050_step_projection) were added in `0050`. [Plugin metric history](#plugin-metric-history--20261126_0049_metric_history) was added in `0049`. [Apple archive](#apple-archive--20261125_0048_apple_core) was added in `0048`. [Plugin sending](#plugin-sending--20261122_0047) was added in `0047`. [Managed plugin work](#managed-plugin-work--20261122_0046) was added in `0046`. Earlier revisions widen [projection providers](#plugin-provider-width--20261121_0045) and record [receiver grant evidence](#receiver-grant-evidence--20261121_0044). Earlier revisions add [plugin state and archive](#plugin-state-and-archive--20261121_0043) and the [user profile](#user-profile--20261120_0042); [reader indexes](#reader-indexes--20261116_0041) documents `20261116_0041`; [FIT workout track links](#fit-workout-track-links--20261115_0040) documents `20261115_0040`; [Garmin FIT tracks](reference/garmin-tracks.md) documents `20261115_0039`; [Garmin original activity files](#garmin-original-activity-files--20261115_0038) documents `20261115_0038`; [plan document](#plan-document--20261115_0037) documents the preceding `20261115_0037`; [Google heart projection](reference/heart-projection.md) documents the preceding `20261114_0036` with its disposable packets and resumable fill; [Garmin time evidence](reference/garmin.md#time-evidence-and-recovery) documents `20261112_0035`.


## Garmin record observations — 20261111_0030

Adds append-only `garmin_record_observations`: each observation links a raw record version to
the HTTP response that returned it, with `observed_at`, a unique response/record pair and an
index on record, observation time and id. Foreign keys point to `garmin_raw_records` and
`garmin_api_responses`. UPDATE/DELETE are refused on SQLite and PostgreSQL; PostgreSQL also
refuses TRUNCATE and enables the guards in replica mode.

Only a new table, index and guards: no existing record is rewritten and no historical observation
is inferred. Downgrade refuses `--sql` outright and refuses while the table holds any row;
only an empty table is dropped.

## Garmin daily heart sample sets — 20261111_0031

Adds append-only `garmin_heart_sets` (source record id, raw record foreign key and membership
SHA-256) and `garmin_heart_members` (set foreign key and sample key, together the primary key),
plus a source/id index on the sets. These tables hold daily normalization membership separately
from the raw archive. UPDATE/DELETE are refused on SQLite and PostgreSQL; PostgreSQL also
refuses TRUNCATE and enables the guards in replica mode.

Only new tables, an index and guards: no existing row is changed and no old membership is inferred.
Downgrade refuses `--sql` outright and checks both tables before dropping either: if either holds
a row, it refuses. When both are empty, it drops members first, then sets.

## Completed Garmin daily projections — 20261111_0032

Adds `garmin_daily_projections`, append-only with UPDATE/DELETE and PostgreSQL TRUNCATE guards.
Each changed normalization records the selected raw ids per input kind and the prepared row key
(NULL when no row can be produced) for steps, distance, resting heart rate, sleep, HRV, SpO₂,
stress and body battery. The latest committed outcome controls daily reads independently of
quarantine. Inputs that were never archived produce no outcome; an empty or failed fetch does
not mean source deletion. Existing converter precedence and fallback rules are unchanged.

Values and evidence commit together, including bounded backfill chunks. Reprocessing an identical
outcome appends nothing. Existing v1/v2 archives stay readable until their window is reprocessed
by the existing bounded normalization; migration infers no evidence and rewrites no data.
Downgrade refuses while the table holds evidence and refuses `--sql` outright.

## Completed Garmin activity conversions — 20261111_0033

Adds append-only `garmin_activity_results`, with a foreign key to the selected raw activity
version and the prepared exercise key (NULL when conversion is invalid). Results commit in
the same transaction as normalized values. The latest completed result governs sports lists
and heart-rate activity windows; merely archiving a correction does not change them. Valid
activities outside the normalization window and absent records publish no result. No old
raw or normalized row is rewritten, and user quarantine stays independent. Archives without
results retain v1/v2 fallback. UPDATE/DELETE and PostgreSQL TRUNCATE are guarded, including
replica mode; downgrade refuses to discard evidence.

## Garmin normalization health — 20261112_0034

Adds `garmin_normalization_state`, separate from HTTP kind checkpoints. The singleton records
normalization attempt/success/error times and only the fixed `garmin_normalization_failed`
code; successful normalization clears the code. No existing row is rewritten and no prior
normalization outcome is inferred. Raw archives and completed chunks remain untouched.

## Plan document — 20261115_0037

Adds append-only `plan_versions` (the validated document, its SHA-256, import time and schema
version; the digest is unique, so the same content is never stored twice) and the singleton
`plan_state` (programme start date and checked shopping item ids, replaced on each write).
UPDATE/DELETE on `plan_versions` are refused on SQLite and PostgreSQL; PostgreSQL also refuses
TRUNCATE and enables the guards in replica mode. `plan_state` is not guarded: it is replaceable
interface state.

Only new tables and guards: no existing table is read, locked or changed, so the upgrade's
duration does not depend on the archive. Downgrade takes `ACCESS EXCLUSIVE` on both new tables
(waiting at most 5 s) and refuses while either holds a row; it is not a disposable table.
Schema, limits, import and backup notes: [plan document](reference/plan.md).

## Garmin original activity files — 20261115_0038

Adds `garmin_activity_files` (original FIT bytes and content metadata, linked to the raw list
record) and `garmin_activity_file_results` (the checked raw version and file, permanent
404/410 evidence, or an `invalid` refusal with reason code and, when complete, the received
body's digest and size, never its bytes). Content versions are unique by full activity-id digest and FIT digest;
the original activity id stays intact while indexes remain bounded. No existing data is read,
rewritten or inferred. Both tables refuse UPDATE/DELETE and PostgreSQL TRUNCATE, also in replica
mode. Downgrade refuses `--sql`; online it locks both tables with a five-second lock timeout,
checks both before dropping either and refuses while either contains evidence. Whole-database
backup/restore includes the bytes and results. See [original files](reference/garmin.md#original-activity-files).

## FIT workout track links — 20261115_0040

Adds `garmin_track_sessions`: which uploaded FIT content (`source_sha256`) produced which FIT
workout (`exercise_sessions.source_record_id`, `fit:<record key>`), with an index on the
digest. A manual upload's workout row does not carry its file digest; the link is derived by
parsing the archived upload again, so like `garmin_tracks` it is a disposable read model: no
guard, and a downgrade drops it even with rows. No existing table is read, locked or changed;
`python -m app.cli.garmin_tracks --rebuild` fills the links of uploads archived before this
revision. Garmin API workouts need no link (they reach their file through
`garmin_activity_file_results`). See [track API](reference/garmin-tracks.md#track-api).

## Reader indexes — 20261116_0041

Adds six partial indexes and changes no data, so the past-week, month, coverage and history
views stop reading rows they then drop when the database is cold:

| Index | Rows | For |
| --- | --- | --- |
| `ix_raw_health_data_long_steps` | step rows longer than a day, or with a bound missing, infinite or outside the years 1–9999 (only bounds within them are subtracted, so no write can fail on the predicate; every constant is in the statement, so generic plans use it too) | a step window bounded on both sides (the rest ends within a day after it, on the freshness index) |
| `ix_raw_health_data_supersessions_type_keys` | links of every type but heart rate | supersession probes by type and key, index-only |
| `ix_heart_rate_provider_time` | non-Google heart rate | Garmin, FIT and sample heart rate by time |
| `ix_steps_provider_record`, `ix_oxygen_saturation_provider_record`, `ix_heart_rate_variability_provider_record` | non-Google rows | the provider daily values by key |

Each is built `CONCURRENTLY`, one at a time and the long-step index first, outside a
transaction: writers are not blocked, but every build reads its whole table twice, and it waits
for every transaction older than itself. No lock or statement timeout applies, so a role's
`statement_timeout` cannot cancel a build half way.

So that no build waits for a dump, none is started while another client session of the
database holds a transaction or snapshot open (autovacuum does not count: a build does not wait
for it). The upgrade waits up to ten seconds for a moment when none does (the running
application's transactions are short), then leaves the remaining indexes for later and goes on
without them, printing a `WARNING 20261116_0041: indexes left for later ...` followed by their
statements, one per line. **Do not deploy while the nightly backup runs.**

Until an index is built the views it serves stay as slow as before this revision, no slower:
without a valid long-step index the step reader keeps the old one-part window. `healthos
verify` names every missing or invalid index of this revision, with its statements. Run each
statement on its own, in interactive `psql` or one `-c` per statement (`psql -c` runs a
multi-statement string in one transaction, which `CONCURRENTLY` refuses), when no backup runs:

```sh
docker compose exec postgres psql -U health -d health \
  -c "DROP INDEX CONCURRENTLY IF EXISTS ix_heart_rate_provider_time"
docker compose exec postgres psql -U health -d health \
  -c "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_heart_rate_provider_time ON heart_rate (provider, timestamp) WHERE provider <> 'GOOGLE'"
```

A build that stops half way (the container stopped, a deadlock, a cancel) leaves an invalid
index under its name. The upgrade keeps a valid index, drops an invalid one with
`DROP INDEX CONCURRENTLY` (an index holds no data, as `20261017_0007` drops its ad-hoc index)
and builds it again; a failed build is retried twice, and after the last failure its leftover is
dropped and the upgrade stops with `20261116_0041: <index> could not be built ... Run the
upgrade again`. Entering the concurrent build commits earlier migrations, including any
historical Apple stamp translation in that transaction. Index builds that have already
succeeded also remain in place. Run `docker compose up -d` again (outside the backup) to
retry the failed build. To see whether one is missing or invalid, `healthos verify`, or:

```sh
docker compose exec postgres psql -U health -d health -c \
  "SELECT c.relname, i.indisvalid FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid \
   WHERE c.relname LIKE 'ix_%_provider_%' OR c.relname LIKE 'ix_raw_health_data_%_steps' \
   OR c.relname = 'ix_raw_health_data_supersessions_type_keys'"
```

Last, the upgrade creates statistics on the long-step expression
(`raw_health_data_long_steps`) and runs `ANALYZE raw_health_data` once (a sample of the table;
reads and writes go on). Without them the planner guesses that a third of the step rows are
long and, for a past window, may scan the raw and step tables whole; autovacuum analyzes this
table only after a tenth of it has changed, weeks later. `healthos verify` names the statistics
when they are missing. If the upgrade ran without the `ANALYZE` (an offline script run in
parts, for instance), run `ANALYZE raw_health_data` once.

`downgrade()` drops the six indexes and the statistics in its own transaction (a 5 s lock timeout; a later refusal
keeps them). SQLite (tests only) builds them as plain indexes; the long-step predicate there
covers every step row.

## User profile — 20261120_0042

Adds the single-row `user_profile` table (`id = 1`, a nullable `sex` limited to `male` or
`female` by a check, and the usual timestamps): the person's own profile answers, shared by every
device, read and written through `/api/profile`. A new table only, plain types and checks that
PostgreSQL and SQLite both run; no existing table is locked or read, and no row is written.
After the upgrade the profile reads as not set until it is answered in the dashboard, or at the
next start when `HEALTHOS_PROFILE_SEX` is set ([configuration](reference/config.md)); that seed
writes only while the table has no row. Downgrade drops the table only while it is empty: once
the person has answered, `alembic downgrade 20261116_0041` is refused like any table holding data
someone entered ([refused downgrades](#downgrades-that-would-lose-data-are-refused)).

## Plugin state and archive — 20261121_0043

Adds tables for plugin installation state, versions, audit history and archived evidence.
Plugins start disabled. Database triggers protect the append-only evidence tables and enforce
stream ownership when payload chunks are written or finalized. Existing core tables and rows
are preserved.

Downgrade to `20261120_0042` requires an online database. It takes a write lock and checks
every plugin table for rows before dropping any of them. PostgreSQL requires a READ COMMITTED
transaction for this check. If any table holds data, the downgrade refuses and names the table.

## Receiver grant evidence — 20261121_0044

Adds a nullable SHA-256 digest to the append-only plugin audit table. A new receiver consent
records the digest of the exact grant and its activation epoch. Existing audit rows keep their
original values. A receiver whose latest grant has no digest needs fresh operator consent.
Revocations continue to apply. Downgrade to `20261121_0043` requires an online check and
refuses if any recorded digest would be lost.

## Plugin provider width — 20261121_0045

PostgreSQL's fifteen normalized tables accept provider identifiers of up to 40 characters.
The migration preserves existing rows and the shipped indexes, views and trigger definitions.
It adds `plugin_projection_outputs` to bind normalized rows and supplemental fields to their
raw input and plugin owner. SQLite
already stores these values in its variable-length text columns. On either database, the
online downgrade refuses while a provider identifier exceeds the previous 16-character width or
the projection table contains provenance.


## Managed plugin work — 20261122_0046

Adds per-subscriber skip cursors, bounded job receipts and a shared intake reservation.
The migration accounts for existing outbox and delivery rows. It reads those two tables once and indexes pending work by subscriber and by job.
Downgrade takes writer locks and refuses to discard subscriber cursors or job receipts.

## Plugin sending — 20261122_0047

This revision adds operator grants for sender destinations and a delivery ledger for
idempotent requests. Existing installations start with no sender grant. Delivery evidence
is retained across process restarts so the host can distinguish a completed attempt
from one whose remote outcome is unknown.

## Apple archive — 20261125_0048_apple_core

Adds the four tables from the historical Apple archive. A database without any of these
tables gets the original columns, keys, indexes and guards. The guards refuse UPDATE and
DELETE on the two evidence tables and also refuse TRUNCATE on PostgreSQL. PostgreSQL
runs these guards even in replica sessions.

When an online upgrade plan includes `0048`, the upgrade checks the Apple archive before
its first write or commit. It locks and validates a complete archive, and refuses a partial
or changed archive without changing the starting revision, schema or rows. An absent
archive passes this check. On PostgreSQL, the three owned Apple ID sequences must be logged.
Revision `0048` checks again before adopting the archive in place or creates it if absent.

This preflight applies to online upgrade plans that run `0048`. Downgrades, read-only
commands, offline SQL and upgrades to an earlier target skip it. Historical stamps have
their own check before translation, described below. Offline upgrade SQL creates the
archive and is intended for databases where it is absent.

Downgrade requires all four tables to be empty and refuses `--sql`. The online
downgrade checks all four tables before dropping any of them.

### Historical Apple stamps

Before Alembic plans an online upgrade, a historical Apple stamp can be translated if it is
the sole version-table row and its revision is absent from the active graph. All four archive
tables must pass the same definition and guard checks as revision `0048`. The empty
`a001` placeholder is also accepted with all four tables absent. An unknown stamp, a
historical stamp alongside another version row, or an incomplete or mismatched archive
stops the upgrade before any writes.

The single-row requirement applies to retired stamps. If the table contains the two
known heads `20261108_0028` and `20261109_p001`, Alembic joins them at `20261109_0029`,
whose migration body is empty. This is a normal intermediate state of the v0.2.2
upgrade path, so an interrupted upgrade can resume from both heads.

Translation changes only the version row and logs the old and new revision. Alembic then
runs its regular upgrade in the same invocation. The mapping follows the original core
`down_revision` in each Apple migration. The first revision created the archive and the
eight later merge revisions performed no SQL.

| Historical Apple stamp | Core revision |
| --- | --- |
| `20261107_a001` | `20261107_0025` |
| `20261111_a002` | `20261109_0029` |
| `20261112_a003` | `20261111_0033` |
| `20261112_a004` | `20261112_0034` |
| `20261114_a005` | `20261114_0036` |
| `20261115_a006` | `20261115_0039` |
| `20261115_a007` | `20261115_0040` |
| `20261116_a008` | `20261116_0041` |
| `20261120_a009` | `20261120_0042` |

[Upgrade from v0.2.2–v0.2.5](RUNBOOK.md#upgrade-from-v022v025)

### SQLite archive definition checks

The validator compares the stored SQL text for the Apple tables, indexes and triggers
in `sqlite_schema` with the frozen definitions, ignoring only leading and trailing
whitespace. Renaming a table away and back can change how SQLite quotes its name and
cause a refusal even when the columns and records are the same.

The check covers definitions. It does not inspect record contents, recompute payload
hashes or check whether existing rows satisfy their foreign keys. At stamp `a001`,
an archive with all four tables absent is indistinguishable from the empty placeholder.

Open the database read-only with `sqlite3 -readonly <database-file>`. Run
`SELECT type, name, sql FROM sqlite_schema WHERE tbl_name = 'apple_sources';`
with the affected table name to inspect its stored definitions. Use
`PRAGMA integrity_check;` for database consistency and `PRAGMA foreign_key_check;`
for existing foreign-key violations. If the upgrade refuses the archive, restore a
known-good backup and retry from its recorded revision. Keep the rejected database
for inspection and avoid manually restamping it.

### Historical Apple graph and the current core

The historical core revision `20261120_0042` creates 78 tables in offline SQL, including
Alembic's version table. Its paired Apple graph at `a009` creates 82. Their SQLite trigger
counts are 102 and 106 respectively. The Apple branch adds four PostgreSQL triggers.
The Apple archive revision `20261125_0048_apple_core` creates 106 tables, including Alembic's
version table, and has 127 SQLite triggers. The plugin and Apple declarations add 18
and four PostgreSQL triggers respectively.


## Plugin metric history — 20261126_0049_metric_history

Revision `0049` follows `20261125_0048_apple_core`. It creates an empty
`plugin_metric_results` table with a generated identity, per-owner and per-window keys,
an owner/metric history index and append-only guards. It does not scan or rewrite existing
health records. The previous in-memory metric cache supplies no historical rows.

Revision `0049` creates 107 tables, including Alembic's version table. The new table adds
two PostgreSQL ALWAYS triggers (row UPDATE/DELETE and statement TRUNCATE) and three
SQLite triggers (UPDATE, DELETE and replacement through INSERT), for 130 SQLite triggers
at `0049`.

Online downgrade to `0048` takes a write lock and drops the table only when empty.
With rows present, the downgrade refuses before changing the table or revision stamp.
In SQLite a longer downgrade can complete the empty `0049` step before a later revision's
independent loss guard refuses. Use a compatible backup when rolling back a populated archive.

## Google step packets — 20261128_0050_step_projection

Revision `0050` follows `20261126_0049_metric_history`. It adds three disposable tables and
their PostgreSQL trigger functions, and changes no existing row:

- `google_step_hours` (UTC hour, revision, built revision, method, packet, SHA-256): each
  packet copies the current raw document of every eligible Google step row that touches the
  hour (see [Google step packets](reference/heart-projection.md#google-step-packets)).
- `google_step_projection_state` (one row: the fill cursor `filled_from` and `ready`).
- `google_step_pending` (transaction id, hour): empty outside a writing transaction.

The 27 triggers are the heart packets' pattern for steps: before-row fences and after-row
triggers on `raw_health_data` (step rows only), `steps` (non-Garmin rows),
`raw_health_data_supersessions` and `raw_source_devices` (step links and devices), a statement
trigger on `steps` truncation, the deferred drain of the pending table, and a statement trigger
that forgets the fill when packets are deleted or truncated by hand. A raw-row UPDATE bumps hours only when `data_type`,
`raw_json`, `source_start_time`, `source_end_time`, `source_deleted_at` or `is_quarantined`
changes, so the `last_seen_at`/`updated_at` refresh of every sync bumps nothing. The
before-row fence is an advisory lock that writers take shared (unlike `0036`'s exclusive one,
writers never wait for each other on it) and a build takes exclusively, tried and never queued
for, only for its short packet write: without it a writer bumping hours in its rows' order and
a build writing them in its own could deadlock and abort the writer. Builds read a snapshot
without it and record that snapshot's revisions.
All triggers are `ENABLE ALWAYS` (they also fire in replica sessions). SQLite gets the tables
only, as for `0036`; packets are built and read on PostgreSQL only.

**Locks and duration.** Creating the triggers takes `SHARE ROW EXCLUSIVE` on
`raw_health_data`, `steps`, `raw_health_data_supersessions`, `raw_source_devices` and the new
packet table (writers wait, readers and `pg_dump` do not), with `lock_timeout = 5s`: behind an
open sync transaction the upgrade fails with nothing changed; run it again. Its duration does
not depend on the archive size. The packets are filled afterwards by the `derived-refresh` job
(every five minutes, newest hours first, about 20 seconds of reading per run); until an hour is
filled and current, its reads use the raw archive exactly as before. No manual step.

**Downgrade.** Removes the triggers, their functions and the three tables, also when the
packets hold rows (`app/db/downgrade_guard.py` lists them as disposable); it takes the same
five-second lock limit. Every raw, normalized and history row stays. Upgrading again refills
the packets from the archive.

With `0050` the schema has 110 tables on PostgreSQL, including Alembic's version table, and
no new SQLite trigger (130).

## Raw record sightings — 20261128_0051_raw_seen

Revision `0051` follows `20261128_0050_step_projection`. A sync used to rewrite every raw row it
received, changed or not, only to move `last_seen_at` (and `updated_at`). With `updated_at`
indexed no such update stayed on its page, so every sync moved the rows of recent days to
random places in the heap and cold reads of a week of data touched thousands of pages. From
this revision on `store_records` rewrites a raw row only when it changes (a new payload or
source times, a cleared deletion mark) and notes the sighting of a record returned unchanged in
a new narrow table:

- `raw_health_data_seen` (`raw_id` → `raw_health_data.id`, `last_seen_at`), `fillfactor = 70`
  on PostgreSQL and no index on `last_seen_at`, so its updates stay on their page. It is empty
  after the upgrade (no backfill): a record without a row here was last seen at the raw row's
  own `last_seen_at`. A record's last sighting is the later of the two values.
- The `raw_health_data_history` view shows that later value as a current row's `last_seen_at`
  (`CREATE OR REPLACE VIEW` on PostgreSQL, the same columns; SQLite recreates the view).

Every reader of a last sighting takes the later value (`app/models/raw_seen.py`): source-deletion
marking and its holders, identity presence and resolution, the identity backfill and its
verification, the daily summary order, FIT uploads, archive imports and dump reads.
`tests/test_raw_seen_readers.py` fails when other code reads the raw column alone, which would
mark a record Google still returns as deleted. No raw payload, deletion mark or version changes
meaning; a replaced payload's version still carries its last sighting. The connection panel's
latest write (`latest_health_write`) is the later of the newest raw write and the newest
retrieval page event that returned records (`retrieval_events`, written with every Google page
in its transaction and read backwards along its primary key): unchanged pages still count, also
for records with a Google name (sleep, exercise) that have no source sightings.

**Locks and duration.** The foreign key takes `SHARE ROW EXCLUSIVE` on `raw_health_data` and the
view an exclusive lock on itself, with `lock_timeout = 5s`: behind an open sync transaction the
upgrade fails with nothing changed; run it again. Its duration does not depend on the archive
size. The rows already scattered stay where they are until a one-time
[reorganization](RUNBOOK.md#reorganize-the-raw-archive-once), which should follow this revision,
not precede it.

**Downgrade.** Restores the previous view, copies every later sighting onto its raw row and drops
the table, also when it holds rows (`app/db/downgrade_guard.py` lists it as disposable), with the
same five-second lock limit. The copy rewrites every sighted raw row once (and scatters them
again); restoring the backup taken before the upgrade is the cheaper way back.

With `0051` the schema has 111 tables on PostgreSQL, including Alembic's version table,
and no new SQLite trigger (130).

## Coverage hour cells — 20261128_0052_coverage_cells

Revision `0052` follows `20261128_0051_raw_seen`. It adds four
disposable tables and their PostgreSQL trigger functions, and changes no existing row:

- `coverage_hours` (data type, UTC hour of the raw start, source digest; the earliest counted
  start and the rows counted, quarantined, marked deleted at the source and superseded): the
  coverage report's per-row facts for every data type without a metric adapter (see
  [Coverage hour cells](reference/heart-projection.md#coverage-hour-cells)).
- `coverage_sources` (digest, the `dataSource` jsonb exactly as stored).
- `coverage_dirty` (transaction id, data type, hour): the hours a committed write changed since
  their cells were built; emptied by the builder.
- `coverage_projection_state` (one row per data type: the fill cursor `filled_from` and `ready`).

The 54 triggers are after-row triggers on `raw_health_data`, `raw_health_data_supersessions`,
`raw_source_devices` and the ten normalized tables whose quarantine can hide a projected
row, a statement trigger on each of their truncations, and statement triggers that forget the
fill when cells or sources are deleted or truncated by hand. Each appends the affected (type,
hour)s to `coverage_dirty` under the writing transaction's id: no trigger locks or updates a
shared row, so writers never wait for each other or for a build. Their `WHEN` clause keeps
every event out of the queue that cannot matter: a raw-row UPDATE that changes none of
`data_type`, `google_data_point_id`, `source_start_time`, `source_deleted_at`,
`is_quarantined` or the `dataSource` member (a sighting folded onto a raw row changes only
`last_seen_at` and appends nothing; since `0051` an unchanged record is not rewritten at all), an unprojected data type (`steps`, `sleep`, `heart-rate`, the daily summaries
with a metric, `weight`, `height`, `body-fat`, `respiratory-rate-sleep-summary`), a normalized row
that is not and was not quarantined. All triggers are `ENABLE ALWAYS`. SQLite gets the tables
only; cells are built and read on PostgreSQL only.

**Locks and duration.** Creating the triggers takes `SHARE ROW EXCLUSIVE` on those tables and
the new ones (writers wait, readers and `pg_dump` do not), with `lock_timeout = 5s`: behind an
open sync transaction the upgrade fails with nothing changed; run it again. Its duration does
not depend on the archive size. The cells are filled afterwards by the `derived-refresh` job
(every five minutes, per data type, newest hours first, about 20 seconds of reading per run);
until a window's hours are filled and current, the coverage report reads the raw archive
exactly as before. No manual step.

**Downgrade.** Removes the triggers, their functions and the four tables, also when they hold
rows (`app/db/downgrade_guard.py` lists them as disposable); it takes the same five-second lock
limit. Every raw, normalized and history row stays. Upgrading again refills the cells.

With `0052` the schema has 115 tables on PostgreSQL, including Alembic's version table, and no
new SQLite trigger (130).

## Pending source misses — 20261128_0053_pending_misses

Revision `0053` follows `20261128_0052_coverage_cells`. Google leaves records it still holds out
of complete answers (a complete, paginated answer sometimes omits minute records that a later fetch
returns), so a record without its own Google id is now marked deleted at the source only on its
second complete miss, at least 24 hours after the first, with nothing returning it in between
([source deletions](reference/sync.md#source-deletions)). The first miss is noted in a new narrow
table:

- `raw_health_data_pending_misses` (`raw_id` → `raw_health_data.id`, `data_type`,
  `first_missed_at`: the start of the complete fetch that missed the record) and an index on
  (`data_type`, `first_missed_at`), which drops notes older than 15 days.

Only the deletion marker writes it; storing a page writes nothing here and rewrites no raw row.
It is empty after the upgrade (no backfill): a record missed after the upgrade is noted first and
marked by a complete fetch a day later, so for the first day no record without a Google id is
marked. Records already marked stay marked until Google returns them, as before.

**Locks and duration.** The foreign key takes `SHARE ROW EXCLUSIVE` on `raw_health_data`, with
`lock_timeout = 5s`: behind an open sync transaction the upgrade fails with nothing changed; run it
again. Its duration does not depend on the archive size.

**Downgrade.** Drops the table, also when it holds rows (`app/db/downgrade_guard.py` lists it as
disposable), with the same five-second lock limit. No raw row changes; the previous revision
marks on the first complete miss again.

At `0053` the schema has 116 tables on PostgreSQL, including Alembic's version table, and 130
SQLite triggers; `0053` adds no SQLite trigger.

## Main sleep choices — 20261203_0054_sleep_main_choices

Revision `0054` follows `20261128_0053_pending_misses`. It creates
`sleep_main_choice_events` for the user's `main` and `auto` decisions. The table stores
provider, source, the session's method (`method_version`) and its UTC bounds. Sessions are read
from the archive and the table has no foreign key. The index `ix_sleep_main_choice_events_end` covers
`(end_time, id)`. The table is empty after upgrade and the upgrade locks no existing tables.

PostgreSQL uses `ENABLE ALWAYS` triggers for `UPDATE`, `DELETE` and `TRUNCATE`.
SQLite refuses `UPDATE` and `DELETE` through two triggers. The schema at `0054` has 117
PostgreSQL tables including Alembic's version table, and 132 SQLite triggers.

**Downgrade.** Drops the table, its index and guards when it is empty. The downgrade is
refused while choice events exist. Restore a backup to return to a revision before choices
were stored.

## Apple file packages — 20261203_0055_apple_packages

Revision `0055` follows `20261203_0054_sleep_main_choices`. It creates two empty tables
for [Apple export file packages](reference/apple.md#file-digest-and-member-list).
`apple_import_packages` links a file digest and summary to one import receipt and indexes
`(sha256, import_id)` for repeat detection. `apple_import_package_members` retains ZIP
directory metadata for the package. Existing import receipts stay intact.

PostgreSQL uses `ENABLE ALWAYS` triggers for `UPDATE`, `DELETE` and `TRUNCATE`. SQLite
refuses `UPDATE` and `DELETE`. At `0055` the schema has 119 PostgreSQL tables including
Alembic's version table, and 136 SQLite triggers.

**Locks and downgrade.** The foreign key takes `SHARE ROW EXCLUSIVE` on `apple_imports`.
PostgreSQL sets `lock_timeout = '5s'` for both migration directions. Downgrade requires
`READ COMMITTED` on PostgreSQL and locks both package tables before checking them. The
online downgrade checks both tables before dropping either. If either holds rows, both
tables and the revision stamp stay in place. When both are empty it drops the member table
first, then the package table. Restore a compatible backup to return to a revision before
packages were recorded.

## Context journal — 20261203_0056_context_journal

Revision `0056` follows `20261203_0055_apple_packages`. It creates
`context_journal_entries` and `context_journal_labels` for the
[context journal](reference/context-journal.md). Both tables start empty. They have
no foreign keys and the upgrade locks no existing tables.

PostgreSQL uses `ENABLE ALWAYS` triggers. Both engines check journal references on
insert and refuse `UPDATE` and `DELETE`. PostgreSQL also refuses `TRUNCATE`, and
SQLite refuses conflicting inserts that could replace rows. The schema has 121
PostgreSQL tables including Alembic's version table, and 143 SQLite triggers.

**Downgrade.** PostgreSQL requires `READ COMMITTED` and locks both journal tables
before checking them. The revision sets no lock timeout. The online downgrade checks
both tables before dropping either and refuses if either holds rows. When both are
empty, it drops entries first and labels second.
If a multistep downgrade removes the empty journal at `0056` and is then refused because Apple packages exist, the database remains at `0055`.

## Plugin read source grants — 20261203_0057_plugin_read_src

Revision `0057` follows `20261203_0056_context_journal`. It creates an empty
`plugin_read_source_grants` configuration table and adds the nullable
`plugin_audit.read_source_host` column. Existing audit rows and triggers stay in place.
PostgreSQL sets a five-second local lock timeout in both directions. An online downgrade
counts grants and non-null audit hosts before changing the schema, and refuses while
either count is positive.

## Selected-day invalidation — 20261204_0058_selected_dirty

Revision 0058 follows 0057 and adds seven invalidation triggers. It extends the
existing normalized-row triggers for `source-daily/13:` keys. These keys follow
direct archives, sleep choices, and Google sightings that can reorder competing
summaries. The migration changes no archive rows or table definitions.

PostgreSQL acquires table locks in fixed order, retrying short attempts for up
to 30 seconds. Writers retain the shared build fence and defer one ordered
revision bump per day, timezone, and method to commit. Apple raw inserts resolve
matching projections once per PostgreSQL statement. SQLite bumps revisions in
the writing transaction. Each upgrade expires every selected-day cache key.
Online downgrade takes access-exclusive locks on PostgreSQL within the same
deadline, checks the pending table before any trigger change, and restores the
former definitions when it is empty.

## Selected-day input dependencies — 20261204_0059_selected_inputs

Revision 0059 follows 0058 and expires each `source-daily/13:` key once. Apple
invalidation follows the step reader's two-day margin for daily buckets and
the sleep reader's previous-day reach, one-hour lookahead, and expanded
attempts. It follows the raw versions each reader charges, including versions
linked to quarantined projections. Garmin invalidation follows civil keys for
scalars, wake windows for sleep, and published and legacy input versions for
all candidates. Google projection changes also follow the linked raw windows.
Corrections can invalidate evidence even without changing the displayed value.
This includes a late historical Apple night version changing witness uniqueness and
a Google daily sighting being removed or moved backward.
Manual measurements and flags expire the days whose latest eligible group or
input budget can change.

PostgreSQL retains the shared build fence and ordered bumps at commit. Apple raw matching
uses the incoming statement, and Garmin outcome invalidation compares the final projection
with the latest projection preceding the whole statement. A raw-row update that really moves
a Google daily summary's effective rank (its latest sighting) waits for a running day build
on the shared fence, as the ordinary sync's sighting write does: a rival made eligible by a
still-uncommitted write is invisible to its rival check, so the check runs under the fence
and only a move past a visible rival expires the day. Downgrade checks the pending table
and restores 0058's trigger definitions. No archive rows or table definitions change.

Both directions take SHARE ROW EXCLUSIVE on the tables whose triggers they
replace (including `raw_health_data`) with NOWAIT, retrying for at most the
`-x lock-timeout` value (30 s by default). Every trigger and function change
runs under a lock taken in that one attempt, so the migration either holds every
table lock it needs or gives up with nothing changed. A NOWAIT attempt never
queues: neither readers nor writers wait behind a migration that is still
retrying, and an open sync transaction makes it give up, so run it again once
the sync is done. The upgrade never blocks a reader. Its final expiry of the
`source-daily/13:` keys updates `derived_days` rows and can wait for a builder
that is writing one of them (one day's build); writers of the locked tables
stay held meanwhile, readers do not.

The downgrade drops the sightings delete trigger, which needs ACCESS EXCLUSIVE
on `raw_health_data_seen`; it takes that lock (NOWAIT) in the same attempt, so a
transaction that has read the sightings table and is still open also makes the
attempt fail and retry. Once the attempt succeeds, readers of
`raw_health_data_seen` (only that table) wait until the downgrade commits: the
pending-table check and the trigger replacements that follow (about 30 ms
locally; catalog work only, independent of the archive size), never the retry
time. Readers of every other table are never blocked.

## Append-only insert guards — 20261208_0060_no_replace

Revision 0060 refuses conflicting inserts on older append-only tables in the
SQLite test engine. Its downgrade drops the added triggers and preserves the
rows. PostgreSQL changes only the Alembic revision.

## Package import receipts — 20261208_0061_package_imports

Run `alembic upgrade head` from `20261208_0060_no_replace`. The migration creates the empty
`package_imports` table, its primary key and owned PostgreSQL sequence, append-only guards and
the revision stamp. It reads no archive rows and adds no foreign key to existing tables.
Once the migration has started, PostgreSQL limits each lock wait to 2 s. The read of the
revision stamp that precedes it has no such limit: it waits for as long as another session
holds an exclusive lock on `alembic_version`. Before scheduling a live upgrade, rehearse on an
authorized, matched-size private copy and record revision, hardware, archive size, lock wait,
execution after lock acquisition and total duration. Check that the migration scans, rewrites and
holds locks on zero raw relations, and finishes within 5 s after acquisition. Exercise contention
and verify the schema and stamp after timeout. A per-lock limit does not predict total downtime.
Give the owner the measured duration, expected live duration and maintenance window before any
live run. An unknown duration or missed threshold stops rollout.

For an empty receipt table, run `alembic downgrade 20261208_0060_no_replace` online.
The migration counts the receipt rows under write exclusion. PostgreSQL uses READ COMMITTED and
a 2 s local lock timeout. If any row exists, the command refuses and preserves the stamp, rows,
sequence and guards. Offline downgrade is refused. Later exports include receipt provenance
even when the table is empty. Stage II import and restore are pending.

### Türkçe · Paket içe aktarma makbuzları

`20261208_0060_no_replace` üzerinden `alembic upgrade head` çalıştırın. Göç boş makbuz
tablosunu, birincil anahtarını, tabloya ait PostgreSQL dizisini, yalnız eklemeye izin veren
korumaları ve revizyon kaydını oluşturur. Ham arşivi okumaz ve mevcut tablolara yabancı anahtar
eklemez. Göç başladıktan sonra PostgreSQL her kilit için en fazla 2 saniye bekler. Ondan önce
gelen revizyon kaydı okumasında bu sınır yoktur: başka bir oturum `alembic_version` tablosunda
dışlayıcı kilit tuttuğu sürece bekler. Canlıya geçmeden önce izinli,
benzer boyuttaki özel bir kopyada revizyonu, donanımı, arşiv boyutunu, kilit bekleme süresini,
kilit alındıktan sonraki yürütmeyi ve toplam süreyi kaydedin. Ham tablolarda tarama, yeniden
yazma ve kilit olmadığını, yürütmenin kilit alındıktan sonra 5 saniyede bittiğini doğrulayın.
Kilit çakışmasını sınayın ve zaman aşımından sonra şemayı ve revizyon kaydını inceleyin.
Kilit başına bekleme sınırı toplam kesinti süresini göstermez. Ölçülen süreyi, canlıda beklenen
süreyi ve bakım penceresini uygulamadan önce sahibine iletin. Süre bilinmiyorsa veya eşik
aşılırsa canlıya geçişi durdurun.

Tablo boşsa çevrimiçi olarak `alembic downgrade 20261208_0060_no_replace` çalıştırılabilir.
Göç, yazmaları engelleyen kilit altında makbuzları sayar. PostgreSQL, READ COMMITTED ve
2 saniyelik kilit bekleme sınırı kullanır. Bir makbuz varsa komut durur ve revizyonu,
satırları, diziyi ve korumaları muhafaza eder. Çevrimdışı geri alma reddedilir. Tablo boşken
bile sonraki paketler makbuz tablosunu taşır. Aşama II içe aktarma ve geri yükleme beklemededir.

## Plugin append-only insert guards — 20261211_0062_plugin_no_replace

Revision 0062 gives five plugin evidence tables the same conflicting-insert guard that 0060
gave the older append-only tables, in the SQLite test engine only: `plugin_applied_revisions`,
`plugin_audit`, `plugin_event_outbox`, `plugin_payload_chunks` and `plugin_versions`. An
`INSERT OR REPLACE` that conflicts on a stored row's declared primary key is now refused before
it can delete the row, also from a connection with recursive triggers off. The guard does not
cover a conflict through the implicit `rowid` alone (the statement names the row's `rowid` with
new key values): there only the DELETE guard stops the replacement, and SQLite fires DELETE
triggers for a REPLACE only with recursive triggers on. The application's connections turn them
on; an independent connection (the `sqlite3` shell, another tool) has them off by default and
can replace such a row. PostgreSQL changes only the Alembic revision: it
already refuses the update and delete a replacement would need. The downgrade drops only the
five added triggers and keeps every row. A SQLite downgrade runs one revision at a time: if a
later step refuses (0061 with receipt rows), the stamp stays at 0061 without these five guards,
and `alembic upgrade head` restores them.

### Türkçe · Eklenti tablolarında yalnız ekleme korumaları

0062, 0060'ın eski yalnız-eklenir tablolara verdiği çakışan ekleme korumasını yalnız SQLite
test motorunda beş eklenti kanıt tablosuna da verir: `plugin_applied_revisions`,
`plugin_audit`, `plugin_event_outbox`, `plugin_payload_chunks` ve `plugin_versions`. Saklı bir
satırın bildirilmiş birincil anahtarıyla çakışan `INSERT OR REPLACE` artık satırı silemeden
reddedilir; özyinelemeli tetikleyicileri kapalı bir bağlantıda da. Koruma yalnız örtük `rowid`
üzerinden gelen bir çakışmayı (deyim satırın `rowid` değerini yeni anahtar değerleriyle verir)
kapsamaz: orada yerine yazmayı yalnız DELETE koruması durdurur ve SQLite bir REPLACE için DELETE
tetikleyicilerini yalnız özyinelemeli tetikleyiciler açıkken çalıştırır. Uygulamanın bağlantıları
onları açar; bağımsız bir bağlantıda (`sqlite3` kabuğu, başka bir araç) varsayılan olarak
kapalıdır ve böyle bir satır yerine yazılabilir. PostgreSQL'de yalnız Alembic revizyonu
değişir: yerine yazmanın gerektirdiği güncelleme ve silmeyi zaten reddeder. Geri alma yalnız
eklenen beş tetikleyiciyi kaldırır, hiçbir satıra dokunmaz. SQLite geri almayı revizyon
revizyon yürütür: sonraki bir adım reddederse (makbuz satırı olan 0061), revizyon kaydı bu beş
koruma olmadan 0061'de kalır; `alembic upgrade head` onları geri getirir.

## Daily validity method generation — 20261213_0063_daily_validity

Revision 0063 follows 0062. It moves the cached daily results to a new method generation and
adds an index of Google daily summaries whose civil date differs from their UTC start date. It
changes no raw record and no normalized row: rows written by earlier versions stay as they are.
Before upgrading, follow [Upgrade to 0063 with services stopped](RUNBOOK.md#upgrade-to-0063-with-services-stopped).

**What it changes.**

- Cached canonical days now use the method `source-daily/14`, cached selected days
  `source-daily/15:` followed by the 16 lowercase hexadecimal digits of the selection key. The
  invalidation triggers that expire cached days are redefined for the new names: on PostgreSQL
  their trigger functions, in the SQLite test engine the triggers. They are the triggers 0058 and
  0059 wrote for the selected method, and the raw-record, supersession and device-decision
  triggers, which now also expire the civil days of Google daily summaries. Rows of the earlier
  methods `source-daily/12` and `source-daily/13:` stay in `derived_days`; the application no
  longer reads or rebuilds them, and none is converted. A day of the new generation is built on
  its first read.
- Every redefined PostgreSQL function refuses a transaction that is not READ COMMITTED before it
  writes anything; READ UNCOMMITTED, which PostgreSQL runs as READ COMMITTED, is accepted ([Writes of daily inputs need READ COMMITTED](RUNBOOK.md#writes-of-daily-inputs-need-read-committed)).
- New table `google_summary_discordant_days` (`raw_id`, primary key and foreign key to
  `raw_health_data.id`; `data_type`; `civil_day`) with the index
  `ix_google_summary_discordant_type_day` (`data_type`, `civil_day`, `raw_id`), on PostgreSQL the
  function `healthos_google_summary_day(jsonb)` that reads a summary's civil date, and two
  triggers on `raw_health_data`, `google_summary_discordant_insert` and
  `google_summary_discordant_update`, that keep the table current. It lists the Google daily
  summaries of resting heart rate, HRV and oxygen saturation whose payload date differs from the
  UTC date of their start time, or that have no start time. The migration fills it from the
  archive, per data type in batches of 10,000 raw rows in id order, and logs one line per batch
  (in the terminal output of `docker compose run --rm migrate`, which the runbook keeps in a
  file: `run --rm` removes the container and its log; `docker compose logs migrate` shows only a
  migration that ran within `docker compose up`):
  `20261213_0063_daily_validity: <data type>: <n> rows read, <m> discordant, <seconds>s`.
- Last, it expires every stored day of `source-daily/14` and `source-daily/15:`. A first upgrade
  finds none; after a downgrade and a second upgrade, days built in between are built again.

**Locks and downtime.** On PostgreSQL the upgrade first takes the Alembic stamp table EXCLUSIVE,
then, in name order, `derived_days` and `raw_health_data` EXCLUSIVE and `apple_raw_records`,
`derived_day_pending`, `garmin_daily_projections`, `garmin_raw_records`,
`garmin_record_observations`, `heart_rate_variability`, `manual_measurement_flag_events`,
`manual_measurements`, `oxygen_saturation`, `raw_health_data_seen`,
`raw_health_data_supersessions`, `raw_source_devices`, `resting_heart_rate`,
`sleep_main_choice_events`, `sleep_sessions` and `steps` SHARE ROW EXCLUSIVE, each with NOWAIT,
and holds them until it commits, the backfill included. Plain reads continue. Every write to these
tables and every locking read (`FOR UPDATE`, `FOR SHARE`) of `derived_days` or `raw_health_data`
waits until the migration commits, and so does a read of a day that has to be built and stored
first: for ingestion, sync, imports, manual entries and uncached days the upgrade is downtime. On
the maintainer's development machine the whole upgrade from v0.3.0 took 0.7 to 1.3 s on invented
archives of one, three and six years and on one with 1.58 million step rows; slower disks were not
measured. Plan it as downtime with the services stopped.

**A refused upgrade.** A NOWAIT lock request never queues. If any session holds a conflicting
lock on one of these tables (a running app or sync, an open import, a locking read of a cached
day or of a raw record, a maintenance command such as `VACUUM` or `ANALYZE`; autovacuum can be one too), the upgrade fails
at once with SQLSTATE `55P03` (`could not obtain lock on relation "<table>"`). From v0.3.0 such a
lock is usually met earlier: [0058](#selected-day-invalidation--20261204_0058_selected_dirty) and
[0059](#selected-day-input-dependencies--20261204_0059_selected_inputs) lock most of these tables
themselves, try again until their lock timeout runs out, and then stop with
`<revision> could not lock the invalidation tables within <n>s`. The outcome is the same as for
0063's own refusal below. Only a lock on a table that 0063 alone takes, such as `derived_days`,
reaches 0063. Before the locks it
refuses a migration transaction that is not READ COMMITTED (READ UNCOMMITTED, which PostgreSQL
runs as READ COMMITTED, is accepted): such a transaction keeps the snapshot it took when the
stamp was read, before the locks, and its backfill would miss a summary committed in between.
The message is `20261213_0063_daily_validity runs under read committed only (this transaction:
<level>): set default_transaction_isolation to read committed for the migrating login (server,
database or role) and run it again`. After the locks it
refuses when `derived_day_pending` holds rows: `derived_day_pending holds <n> row(s); stop
writers, investigate the drain, and reconcile pending keys under maintenance before retrying.`
These refusals come before the first change of 0063: no new table, function or trigger, the
previous trigger definitions, and unchanged cached days and pending rows. On an update from 0062
the database stays at 0062. From v0.3.0 it stays at 0053, because no revision from 0054 to 0063
commits on its own. On an upgrade across several revisions, a revision that commits on
its own (such as `20261116_0041_reader_indexes`) may already be committed, and the next run
continues from there. The `migrate` service exits with an error and the app, which waits for it
to complete, does not start. Run `docker compose run --rm migrate` again once nothing holds the
lock; 0063 makes one attempt and does not retry. With `--sql`, the isolation and pending checks
are written into the script, which refuses when it runs (the isolation check with SQLSTATE
`25000`). During a cold restore the restored rows are committed
before the migration runs: a refusal stops the recovery and keeps the staged target and its
journal, and the same installation refuses a second load
([Recover onto a new machine](RUNBOOK.md#recover-onto-a-new-machine)).

**Downgrade.** `alembic downgrade 20261211_0062_plugin_no_replace` takes the stamp table
EXCLUSIVE, `raw_health_data` and `google_summary_discordant_days` ACCESS EXCLUSIVE (so plain reads
of the raw archive wait while it runs), `derived_days` EXCLUSIVE and the other tables above SHARE
ROW EXCLUSIVE, each with NOWAIT. It refuses a non-empty pending queue in the same way, restores
the 0062 trigger definitions, drops the two index triggers and their functions, the index, the
table (even with rows: the next upgrade rebuilds it) and the civil-date function, and expires
every `source-daily/12` and `source-daily/13:` day so that the older application builds them
again on read. Days of `source-daily/14` and `source-daily/15:` stay until a later upgrade
expires them. As for every revision, the way back on a live archive is the backup taken before
the upgrade ([Going back to v0.3.0](RUNBOOK.md#going-back-to-v030)).

The SQLite test engine runs the same change in one `BEGIN IMMEDIATE` transaction.

### Türkçe · Günlük geçerlilik yöntem kuşağı

0063, 0062'den sonra gelir. Önbellekteki günlük sonuçları yeni bir yöntem kuşağına taşır ve
sivil tarihi UTC başlangıç tarihinden farklı olan Google günlük özetleri için bir dizin ekler.
Hiçbir ham kayda ve normalize satıra dokunmaz: önceki sürümlerin yazdığı satırlar olduğu gibi
kalır. Yükseltmeden önce [Upgrade to 0063 with services stopped](RUNBOOK.md#upgrade-to-0063-with-services-stopped)
adımlarını izleyin.

**Neyi değiştirir.** Kanonik günler artık `source-daily/14`, seçili günler `source-daily/15:`
ve ardından seçim anahtarının 16 küçük onaltılık hanesi yöntemini kullanır. Önbellekteki günleri
eskiten tetikleyiciler yeni adlarla yeniden tanımlanır (PostgreSQL'de tetikleyici işlevleri,
SQLite test motorunda tetikleyiciler). `source-daily/12` ve `source-daily/13:` satırları
`derived_days` tablosunda kalır; uygulama onları artık okumaz ve yeniden kurmaz, hiçbiri
dönüştürülmez. Yeni kuşağın bir günü ilk okunduğunda kurulur. Yeniden tanımlanan her PostgreSQL
işlevi, bir şey yazmadan önce READ COMMITTED olmayan bir işlemi reddeder; PostgreSQL'in READ
COMMITTED olarak çalıştırdığı READ UNCOMMITTED kabul edilir. Yeni
`google_summary_discordant_days` tablosu, `ix_google_summary_discordant_type_day` dizini,
PostgreSQL'de `healthos_google_summary_day(jsonb)` işlevi ve `raw_health_data` üzerindeki iki
tetikleyici (`google_summary_discordant_insert`, `google_summary_discordant_update`), yük tarihi
başlangıç saatinin UTC tarihinden farklı olan ya da başlangıç saati olmayan dinlenme nabzı, HRV ve
oksijen doygunluğu özetlerini listeler. Göç tabloyu arşivden, veri türü başına kimlik sırasıyla
10.000 ham satırlık partilerle doldurur ve her parti için bir satır yazar: `docker compose run
--rm migrate` komutunun uçbirim çıktısına; runbook bu çıktıyı bir dosyada saklar, çünkü `run
--rm` kabı günlüğüyle birlikte siler (`docker compose logs migrate` yalnız `docker compose up`
içinde çalışan bir göçü gösterir). En sonda saklı her `source-daily/14` ve `source-daily/15:` gününü eskitir.

**Kilitler ve kesinti.** PostgreSQL'de yükseltme önce Alembic sürüm tablosunu EXCLUSIVE, sonra ad
sırasıyla `derived_days` ve `raw_health_data` tablolarını EXCLUSIVE, yukarıda sayılan diğer
tabloları SHARE ROW EXCLUSIVE kipinde, her birini NOWAIT ile alır ve doldurma dahil işlem bitene
kadar tutar. Düz okumalar sürer. Bu tablolara her yazma, `derived_days` ya da `raw_health_data`
üzerindeki her kilitli okuma ve önce kurulup saklanması gereken bir günün okunması göç bitene kadar
bekler: alım, eşitleme, içe aktarma, elle giriş ve önbellekte olmayan günler için yükseltme bir
kesintidir. Bakımcının geliştirme makinesinde v0.3.0'dan tüm yükseltme bir, üç ve altı yıllık
uydurma arşivlerde ve 1,58 milyon adım satırlı bir arşivde 0,7 ile 1,3 sn sürdü; daha yavaş diskler
ölçülmedi. Hizmetler kapalıyken bir kesinti olarak planlayın.

**Reddedilen yükseltme.** NOWAIT kilit isteği sıraya girmez. Başka bir işlem bu tablolardan
birinde çakışan bir kilit tutuyorsa (kilitli bir okuma, `VACUUM` ya da `ANALYZE` gibi bir bakım
komutu; otomatik vacuum da olabilir) yükseltme hemen SQLSTATE `55P03` ile durur. v0.3.0'dan
güncellemede böyle bir kilide genellikle daha önce rastlanır:
[0058](#selected-day-invalidation--20261204_0058_selected_dirty) ve
[0059](#selected-day-input-dependencies--20261204_0059_selected_inputs) bu tabloların çoğunu kendileri
kilitler, kilit bekleme süreleri dolana kadar yeniden dener ve sonra
`<revision> could not lock the invalidation tables within <n>s` iletisiyle durur. Sonuç 0063'ün
aşağıdaki retleriyle aynıdır. Yalnız 0063'ün aldığı bir tablodaki kilit, örneğin `derived_days`,
0063'e ulaşır. Kilitlerden önce, göçün işlemi READ
COMMITTED değilse durur (PostgreSQL'in READ COMMITTED olarak çalıştırdığı READ UNCOMMITTED kabul
edilir): böyle bir işlem sürüm satırını okuduğu andaki, kilitlerden önceki anlık görüntüyü korur
ve doldurma arada işlenen bir özeti kaçırabilir. İleti
`20261213_0063_daily_validity runs under read committed only (this transaction: <level>): …`
biçimindedir; göçü çalıştıran girişin `default_transaction_isolation` ayarını (sunucu, veritabanı
ya da rol) `read committed` yapıp yeniden çalıştırın. Kilitlerden sonra
`derived_day_pending` satır taşıyorsa da durur (`derived_day_pending holds <n> row(s); …`). Bu
retlerin hepsi 0063'ün ilk değişikliğinden önce gelir: yeni tablo, işlev ya da tetikleyici yoktur, önceki
tetikleyici tanımları, önbellek günleri ve bekleyen satırlar değişmez. 0062'den güncellemede
veritabanı 0062'de kalır; v0.3.0'dan güncellemede 0053'te kalır, çünkü 0054 ile 0063 arasında
kendi başına işlenen bir revizyon yoktur. Birkaç revizyonu aşan bir yükseltmede kendi başına işlenen bir revizyon
(örneğin `20261116_0041_reader_indexes`) işlenmiş olabilir; sonraki koşu oradan sürer. Soğuk
kurtarmada geri yüklenen satırlar göçten önce işlenir: ret kurtarmayı durdurur, hazırlanan hedefi ve
günlüğünü saklar, aynı kurulum ikinci yüklemeyi reddeder
([Recover onto a new machine](RUNBOOK.md#recover-onto-a-new-machine)). `migrate`
hizmeti hatayla çıkar ve onu bekleyen uygulama başlamaz. Kilidi tutan işi durdurup
`docker compose run --rm migrate` komutunu yeniden çalıştırın; 0063 tek deneme yapar, kendisi
yeniden denemez.

**Geri alma.** `alembic downgrade 20261211_0062_plugin_no_replace` sürüm tablosunu EXCLUSIVE,
`raw_health_data` ve `google_summary_discordant_days` tablolarını ACCESS EXCLUSIVE (çalıştığı
sürece ham arşivin düz okumaları da bekler), `derived_days` tablosunu EXCLUSIVE, diğerlerini SHARE
ROW EXCLUSIVE kipinde NOWAIT ile alır. Dolu bekleme kuyruğunu aynı biçimde reddeder, 0062
tetikleyici tanımlarını geri kurar, dizin tablosunu (satır olsa da; sonraki yükseltme onu yeniden
kurar) ve ona bağlı nesneleri kaldırır ve eski uygulamanın okurken yeniden kurması için her
`source-daily/12` ve `source-daily/13:` gününü eskitir. Canlı bir arşivde geri dönüş yolu, her
revizyonda olduğu gibi, yükseltmeden önce alınan yedektir
([Going back to v0.3.0](RUNBOOK.md#going-back-to-v030)).

## Token body placeholder — 20261227_0064_token_placeholder

Until 8 November 2026 HealthOS stored the answer of a Garmin token exchange, the bearer token, in
`garmin_api_responses`. Later rows keep `[redacted: garmin bearer token]` instead. Revision 0064
gives the earlier rows the same placeholder and records each one. It is the only time a stored
body was replaced (maintainer decision, 27 December 2026).

- **Which rows.** `kind = 'token'` rows whose body is not the placeholder and is proven to be what
  was received: its length is `body_size` and its SHA-256 is `body_sha256`. Only `body` changes.
  `body_sha256` and `body_size` still describe the bytes Garmin sent. A token row without that
  proof stays as it is and `healthos verify` keeps reporting it as `exchange-placeholder`. No row
  of another kind is touched.
- **The trace.** The new append-only table `archive_redactions` holds one row per changed row: table
  name, row ID, time, revision, the kept digest and size, and the reason. The application never
  writes to it. Exported packages carry it. An import leaves token exchanges out, so in an imported
  archive the row IDs name rows that are not there.
- **The guard.** On PostgreSQL the trigger `garmin_api_responses_append_only` is off only inside the
  migration's transaction, only when there is a row to change, and is `ENABLE ALWAYS` again before
  the transaction ends; the migration checks this and fails otherwise. No guard definition
  changes. The SQLite test engine drops and restores its UPDATE trigger in the same way.
- **Locks.** The migration waits at most 2 s for a SHARE ROW EXCLUSIVE lock on
  `garmin_api_responses` and keeps it until it commits: writers wait, readers and `pg_dump` do not.
  Only the token rows' bodies are read.
- **If it fails**, everything is rolled back: no body changed, no table, the trigger on. Run
  `docker compose run --rm migrate` again. The migration prints one line with the number of
  replaced bodies, and `0` when there was none.
- **The old bytes.** No query returns a replaced body any more, but PostgreSQL keeps the previous
  version of the row in the table's files. The next revision removes it:
  [Table rewrite after the placeholder](#table-rewrite-after-the-placeholder--20261227_0065_token_rewrite).
- **Downgrade.** The bodies cannot be brought back. `alembic downgrade
  20261213_0063_daily_validity` changes no archive row; it drops an empty `archive_redactions` and
  refuses while the table holds a row. Offline downgrade is refused.

### Türkçe · Belirteç gövdesi yer tutucusu

HealthOS 8 Kasım 2026'ya kadar Garmin belirteç alışverişinin yanıtını, yani belirtecin kendisini
`garmin_api_responses` tablosunda saklıyordu. Sonraki satırlar onun yerine
`[redacted: garmin bearer token]` tutar. 0064 eski satırlara da aynı yer tutucuyu koyar ve her
birini kaydeder. Saklanan bir gövdenin değiştirildiği tek yer budur (bakımcı kararı, 27 Aralık 2026).

- **Hangi satırlar.** Gövdesi yer tutucu olmayan ve alındığı gibi durduğu kanıtlanan
  `kind = 'token'` satırları: gövdenin uzunluğu `body_size`, SHA-256 özeti `body_sha256` ile
  aynıdır. Yalnız `body` değişir; `body_sha256` ve `body_size` Garmin'in gönderdiği baytları
  göstermeyi sürdürür. Bu kanıtı taşımayan belirteç satırı olduğu gibi kalır ve `healthos verify`
  onu `exchange-placeholder` olarak bildirmeye devam eder. Başka türden hiçbir satıra dokunulmaz.
- **İz.** Yalnız eklenen yeni `archive_redactions` tablosu değişen her satır için bir kayıt tutar:
  tablo adı, satır kimliği, zaman, revizyon, korunan özet ve boyut, neden. Uygulama bu tabloya
  yazmaz. Dışa aktarılan paketler tabloyu taşır. İçe aktarma belirteç alışverişlerini almaz; içe
  aktarılmış bir arşivde bu kimliklerin gösterdiği satırlar bulunmaz.
- **Koruma.** PostgreSQL'de `garmin_api_responses_append_only` tetikleyicisi yalnız göçün işlemi
  içinde ve yalnız değişecek satır varsa kapanır, işlem bitmeden yeniden `ENABLE ALWAYS` olur; göç
  bunu denetler, değilse hata verir. Hiçbir koruma tanımı değişmez.
- **Kilit.** Göç `garmin_api_responses` için SHARE ROW EXCLUSIVE kilidini en çok 2 saniye bekler ve
  işlem bitene kadar tutar: yazanlar bekler, okuyanlar ve `pg_dump` beklemez.
- **Hata olursa** her şey geri alınır: gövdeler değişmez, tablo oluşmaz, tetikleyici açık kalır.
  `docker compose run --rm migrate` komutunu yeniden çalıştırın. Göç, değiştirdiği gövde sayısını
  tek satırla yazar.
- **Eski baytlar.** Değiştirilen gövdeyi artık hiçbir sorgu döndürmez, ama PostgreSQL satırın önceki
  sürümünü tablonun dosyalarında tutar. Onu bir sonraki revizyon kaldırır:
  [Table rewrite after the placeholder](#table-rewrite-after-the-placeholder--20261227_0065_token_rewrite).
- **Geri alma** gövdeleri geri getiremez ve arşiv satırı değiştirmez; boş `archive_redactions`
  tablosunu kaldırır, tabloda satır varsa reddeder.

## Table rewrite after the placeholder — 20261227_0065_token_rewrite

If 0064 replaced a body, 0065 runs `VACUUM FULL garmin_api_responses`. The table, its TOAST table and
its indexes are written to new files without the previous row versions, so the replaced tokens are
no longer in the live database files. If 0064 changed nothing, nothing is rewritten.

- **Why a revision of its own.** `VACUUM FULL` cannot run in a transaction. The step first commits
  everything before it, 0064 with its stamp included. If the upgrade stops during the rewrite, the
  database stays at `20261227_0064_token_placeholder` with every body replaced and recorded once;
  run `docker compose run --rm migrate` again and only the rewrite is repeated.
- **What it waits for.** PostgreSQL copies the previous versions as well while a transaction from
  before the change is open. The step waits for such transactions without holding a lock, with two
  limits. A session (a backup, an open `psql`, a long read; also a writing one in another database
  of the same server), a prepared transaction or a replication slot may never end: after 10 s the
  step fails with a message that says so. Do not upgrade while the nightly backup runs. If only
  autovacuum workers are left, for example while they analyze the new tables after a restore, they
  end by themselves: the step waits up to 30 minutes and prints one line after 30 s. Then it waits at
  most 2 s for the table's ACCESS EXCLUSIVE lock. While the table is rewritten, its readers wait
  too. The rewrite needs free disk space for a second copy of this one table.
- **The guards** stay on throughout. The step checks afterwards that both append-only triggers of the
  table are unchanged and `ENABLE ALWAYS`, and that the table really has a new file.
- **What it does not reach.** Backups taken before the upgrade still hold the bodies, in their
  encrypted dumps. WAL segments can hold them until PostgreSQL recycles them. The disk blocks of the
  old files are only freed: until something is written over them, someone with access to the raw
  disk could read them. Each of these tokens expired 24 hours after it was issued.
- **SQLite.** Not done in the SQLite test engine: its upgrade is one transaction, in which `VACUUM`
  cannot run, and no installation keeps its archive there.
- **Offline script.** `alembic upgrade --sql` cannot look at the rows, so it always contains the
  `VACUUM FULL`, without the wait for older transactions and without the checks.
- **Downgrade.** `alembic downgrade 20261227_0064_token_placeholder` changes nothing but the stamp.

### Türkçe · Yer tutucudan sonra tablonun yeniden yazılması

0064 bir gövde değiştirdiyse 0065 `VACUUM FULL garmin_api_responses` çalıştırır. Tablo, TOAST tablosu ve
dizinleri satırların önceki sürümleri olmadan yeni dosyalara yazılır; değiştirilen belirteçler
veritabanının canlı dosyalarında kalmaz. 0064 hiçbir şey değiştirmediyse yeniden yazma olmaz.

- **Neden ayrı revizyon.** `VACUUM FULL` işlem içinde çalışmaz. Adım önce kendinden öncekileri,
  0064'ü damgasıyla birlikte işler. Yükseltme yeniden yazma sırasında durursa veritabanı
  `20261227_0064_token_placeholder` sürümünde kalır: gövdeler değişmiş ve birer kez kaydedilmiştir.
  `docker compose run --rm migrate` komutunu yeniden çalıştırın; yalnız yeniden yazma yinelenir.
- **Neyi bekler.** Değişiklikten eski bir işlem açıkken PostgreSQL önceki sürümleri de kopyalar.
  Adım böyle işlemleri kilit tutmadan, iki ayrı sınırla bekler. Bir oturum (yedek, açık bir `psql`,
  uzun bir okuma; aynı sunucunun başka bir veritabanındaki yazma işlemi de), hazırlanmış bir işlem
  ya da çoğaltma yuvası hiç bitmeyebilir: 10 saniye sonra adım nedenini söyleyen bir hatayla
  durur. Gece yedeği çalışırken yükseltmeyin. Geriye yalnız autovacuum işçileri kaldıysa (örneğin
  geri yüklemeden sonra yeni tabloları çözümlerken) onlar kendiliğinden biter: adım en çok 30
  dakika bekler ve 30 saniyeden sonra tek satır yazar. Ardından tablonun ACCESS EXCLUSIVE kilidini
  en çok 2 saniye bekler. Yeniden yazma sürerken tabloyu okuyanlar da bekler. Diskte bu tablonun
  ikinci bir kopyası kadar boş yer gerekir.
- **Korumalar** hiç kapanmaz. Adım sonunda iki tetikleyicinin aynı ve `ENABLE ALWAYS` olduğunu,
  tablonun gerçekten yeni bir dosyaya geçtiğini denetler.
- **Ulaşmadığı yerler.** Yükseltmeden önce alınan yedekler gövdeleri şifreli dökümlerinde taşır. WAL
  parçaları PostgreSQL onları geri dönüştürene kadar taşıyabilir. Eski dosyaların disk blokları
  yalnız serbest bırakılır: üzerine yazılana kadar ham diske erişen biri okuyabilir. Bu
  belirteçlerin her biri verildikten 24 saat sonra geçersiz oldu.
- **SQLite'ta yapılmaz.** SQLite test motorunda yükseltme tek işlemdir ve `VACUUM` işlem içinde
  çalışmaz; hiçbir kurulum arşivini orada tutmaz.
- **Çevrimdışı betik.** `alembic upgrade --sql` satırlara bakamaz; `VACUUM FULL` betikte her zaman yer
  alır, eski işlemleri beklemez ve denetim yapmaz.
- **Geri alma** yalnız sürüm damgasını değiştirir.

## Weight ranges by provider — 20261227_0066_weight_provider

After the token rewrite, this revision creates `ix_weight_provider_timestamp` on
`weight (provider, timestamp)`. The dashboard can look up an interval for one provider even
when that provider has no measurements. The migration changes no row, trigger or exportable
table.

**Locks.** PostgreSQL's regular index build takes a `SHARE` lock on `weight` until the migration
commits: writers wait, readers and `pg_dump` do not. The migration waits at most 2 s for that lock.
Behind a transaction that has written to the table and is still open (a sync page, an import, a
forgotten `psql`) it fails with `canceling statement due to lock timeout` and nothing of it is kept:
the database stays at `20261227_0065_token_rewrite`, or at the revision the upgrade started from
when 0065 had nothing to rewrite. Writers that queued behind it waited those 2 s at most. The
one-shot `migrate` service then exits and the app does not start: let the transaction end, then run
`docker compose run --rm migrate` and `docker compose up -d` again.

A downgrade to `20261227_0065_token_rewrite` drops only this index. It needs an `ACCESS EXCLUSIVE`
lock, for which readers of the table count too, with the same 2 s limit.

### Türkçe

Bu adım, 0065 tamamlanınca `weight` tablosuna sağlayıcı ve zaman sütunlarıyla bir dizin ekler.
Pano, seçilen sağlayıcının ölçümü olmayan dönemleri de bu dizinden arayabilir. PostgreSQL dizini
oluştururken tabloyu okuyanlar ve `pg_dump` çalışmaya devam eder, yazanlar bekler. Kayıtlar,
tetikleyiciler ve dışa aktarılan tablolar değişmez.

Göç bu kilidi en çok 2 saniye bekler. Tabloya yazmış ve hâlâ açık bir işlem varsa (bir eşitleme
sayfası, içe aktarma, unutulmuş bir `psql`) `canceling statement due to lock timeout` hatasıyla durur
ve geride bir şey bırakmaz: veritabanı `20261227_0065_token_rewrite` sürümünde, 0065'in yeniden
yazacağı bir şey yoksa yükseltmenin başladığı sürümde kalır. Arkasında bekleyen yazıcılar en çok bu 2
saniyeyi bekler. `migrate` hizmeti o zaman çıkar ve uygulama başlamaz: işlem bitince
`docker compose run --rm migrate` ve `docker compose up -d` komutlarını yeniden çalıştırın.

0065'e geri dönmek yalnızca bu dizini kaldırır. Bunun için tabloyu okuyanların da bitmesi gerekir;
sınır yine 2 saniyedir.
