# Google heart chart projection

This page describes the heart packets and, [below](#google-step-packets), the step packets.

`google_heart_hours` is disposable data, keyed by UTC hour. Each packet keeps every
validated original sample: raw row id, raw source time, parsed sample time, original
binary float (hexadecimal, including signed zero), and the complete platform value.
`current_heart_rate` is the only validator. Retained normalized BPM and timestamps
never supply a packet's measurement or bounds. The source/archive tables are unchanged.

The reader uses packets only after explicit initial maintenance has completed. A
method, revision or SHA-256 mismatch, corrupt packet, or missing hour uses the raw
reader for that hour. Source policy, sport windows, minute selection and finite means
remain read-time operations. SQL predicates other than the dashboard's marked default
(including source-deleted inclusion) retain the complete raw path.

## Maintenance

Until this fill completes, the dashboard reads raw data exactly as before (correct, and as
slow as before), while every write already pays for the invalidation triggers. Nothing starts
it on its own. During an authorized maintenance window, on the Compose host (the runtime image
has no `uv`; outside Compose use `python -m app.cli.heart_backfill` in the project venv):

```sh
docker compose exec -T app python -m app.cli.heart_backfill
```

Run it outside the nightly jobs (01:45–04:15 UTC) and never during a backup. The first
invocation captures the raw time horizon under the writer fence. The fill then reads the rest
of the horizon in one ordered pass from one `REPEATABLE READ` snapshot: sequential scans of the
raw, normalized and supersession tables, the dashboard eligibility applied as hash joins on
narrow rows, and one sort by raw source time that carries each payload once, so packets are
cut hour by hour in bounded memory. Its transaction forbids nested-loop, merge-join and plain
index-scan plans (per-row index probes are random reads on a rotating disk) and parallel
workers, and gives each hash or sort 64 MB. Vacuum cannot remove rows newer than that snapshot
while it runs. Hash joins and the sort use PostgreSQL temporary files; the command refuses to start
when the file system has less free space than about 1.4 times the raw table (in Compose its
own file system is the Docker disk that also holds the database volume; elsewhere check the
database's disk yourself).

Packets and the cursor commit about once per day of data, each in a short transaction that
tries the writer fence and polls a held one for up to two minutes. Each packet records the hour
revision seen in the reader's snapshot: a write that commits during the fill bumps its hours,
so their packets stay dirty, read raw data and are rebuilt by repair. Every 30 seconds it
prints hours read, packets written and elapsed seconds (counts only). Ctrl-C or `SIGTERM` stops
it after the current hour (or cancels the open transaction after 15 seconds); exit status 130.
Running it again resumes at the committed cursor, including a cursor left by the earlier
per-hour builder. `--hours N` bounds a run to N populated hours, but every run scans the whole
archive once, so a bounded loop is slower in total. Empty hours get no packet (their reader
reads the empty raw hour). It prints `İlk dolum tamamlandı.` once `ready` is committed; no
packet is used before that. A repeat on a completed horizon does nothing. No initial fill runs
in an HTTP request or the scheduler. Empty archives complete immediately. This command uses the
existing `DATABASE_URL`; it adds no settings, dependencies or network service.

The existing derived-refresh scheduler repairs at most sixteen dirty hours per run,
newest first (the dashboard reads recent hours), each in its own transaction. Raw/normalized corrections, quarantine, deletion/revival,
supersession and source-device changes dirty old/new affected hours in the writer's
transaction, including bulk SQL and history promotion/restore. Unchanged refetches
leave packets current. Hour revisions and changes roll back together.

Before-row PostgreSQL advisory fences serialize relevant heart writes and builds.
After-row triggers record each affected UTC hour once per transaction in
`google_heart_pending`; only that first touch bumps the hour's revision, so the dirty
hour is visible inside the writing transaction and rolls back with it (also with a
savepoint), and a page bumps each hour once. A deferred constraint trigger deletes the
transaction's pending rows at commit; no other transaction ever sees one. A builder tries the
fence once, never queues behind another builder/writer, and operates only at READ
COMMITTED. This deliberately conservative global heart fence also serializes writes
to different heart hours; a build holds it for one hour only. Other metric writes do
not acquire it. Non-default transaction isolation never builds packets.

The ingestion path writes one statement per record. Every trigger therefore filters with
a short `WHEN` (heart data type, or a non-Garmin normalized row): another data type calls
no trigger function, and PostgreSQL only evaluates those `WHEN` clauses, a few
microseconds per record. An UPDATE's value-change test runs inside the heart functions,
because a long `WHEN` is compiled for every statement. On a local 2.7-million-row
synthetic archive (PostgreSQL 16, medians of three) a 7,084-record heart batch took
0.65 s instead of 0.60 s without these triggers, a correction batch 1.01 s instead of
0.82 s, a 7,084-record steps batch 0.63 s instead of 0.60 s, and 100,000 heart records
in pages of 1,000 took 9.9 s instead of 9.2 s.

Migration 0036 adds only the three derived tables (packets, fill cursor, per-transaction
pending hours) and their trigger functions. It takes
`SHARE ROW EXCLUSIVE` on `raw_health_data`, `heart_rate`, `raw_health_data_supersessions`
and `raw_source_devices` (writers wait, readers and `pg_dump` do not), and waits at most
5 s for them (`lock_timeout`), then fails with nothing changed; run it again once the open
sync has committed. Its duration does not depend on the archive size. Its
downgrade removes these reproducible tables and their own triggers, preserving every
raw, normalized and history record. A method change requires maintenance/repair;
unmatched packets never silently omit measurements.

## Performance gate

Local PostgreSQL measurements do not establish the production HDD target. Publishing
that claim requires the separately authorized isolated PostgreSQL 17 / two-core /
2.8 GB / HDD experiment, including real cold-cache disclosure and twenty repetitions.
Until that experiment has run, the production performance target remains unverified. No query
timeout is introduced here.

Local synthetic validation on PostgreSQL 16.2 used 37,000 samples per UTC day and
30/365-day archives (1,110,000/13,505,000 raw and normalized rows). All original samples
were retained. On the 365-day archive the actual `days=7` dashboard took 0.734 s from
raw data and 0.283 s with packets after a PostgreSQL restart; direct seven-day scans
consumed 259,000 samples in 6.465/0.712 s. Three 7,084-record correction batches each
refreshed only five hours, in 0.281–0.296 s, without changing raw or normalized row counts;
normal history grew by the expected 21,252 versions.

These are local macOS measurements with 18 logical CPUs, 64 GiB RAM, 128 MiB PostgreSQL
buffers, `fsync=off` in temporary databases and concurrent tests. Only PostgreSQL's
buffers were cold; OS/disk caches were not cleared. The local packet table used
836,321,280 bytes for all 13,505,000 samples before correction batches. This neither
estimates production capacity nor establishes the separate production HDD gate.

## Google step packets

`google_step_hours` (migration `20261128_0050_step_projection`) applies the same idea to the
dashboard's step reads, which on a cold cache spent most of their time reading one random heap
page of `raw_health_data` per step record. It is disposable data, keyed by UTC hour. A packet
holds `[raw id, key, start, end, current raw document]` for every step row that the default
dashboard eligibility counts (`DashboardSources().normalized(Steps, "steps")`: live raw row,
neither side quarantined, not held elsewhere) and whose raw interval touches the hour: every
hour that `[source_start_time, source_end_time)` overlaps, or the start's hour when the end is
not after the start. The document is copied as jsonb, so a packet read decodes exactly what a
raw read decodes; payload validation, hourly allocation and sums run unchanged at read time,
and parser changes need no rebuild. Entries are in the raw reader's (start, key) order. Rows
longer than 31 days or with bounds outside the years 1-9999 are never packed.

**Reads.** The dashboard's step read (`daily_values`) and the newest windows of the step
archive bounds read packets in one statement whose gate checks, in the same snapshot, that the
fill has reached the window's first hour, that no hour of the window is dirty (revision,
method, missing body), that no unpacked step row can reach the window, and that the long
steps' index is valid; each packet also proves its SHA-256. Otherwise the read uses the raw
reader, as before. A known hour without a packet holds no packed row: any later write that
touches it creates the hour (dirty). Source-deleted inclusion and traced reads (archive
evidence) always use the raw reader; `read_steps` itself is the raw reader. SQLite never
builds or reads packets.

**Maintenance.** No command: the existing `derived-refresh` job (every five minutes) first
repairs up to 48 dirty known hours, newest first, then fills: one chunk of about a day per
snapshot, at least one chunk and then more for about 20 seconds per run, newest hours first, so
the recent weeks serve the dashboard long before the oldest hours are filled. Hours that no
step row can touch (no row starts in them and none reaches them from an earlier start within
31 days) are skipped through index lookups, so an outlying timestamp does not stretch the fill.
Every build reads a `REPEATABLE READ, READ ONLY` snapshot with the eligibility predicates of
the step reader (index ranges, no sequential scan) and writes its packets with the hour
revisions of that snapshot in a short transaction (`lock_timeout` 2 s) that holds the step
writer fence exclusively; the fence is tried, never queued for, and polled for about 2 s while
writers hold it, then the run gives up until the next one. A change committed after the
snapshot leaves its hours dirty for the next repair. A failed run is logged by
exception type only and retried five minutes later.

**Invalidation.** As for heart packets: after-row triggers record each affected hour once per
transaction (both the old and the new bounds of a changed row, every hour a long row touches)
in `google_step_pending` and bump its revision; corrections, quarantine on either side,
deletion and revival, supersession and source-device decisions dirty their hours in the
writer's transaction, including bulk SQL. Before its first bump a writer takes the step fence
shared (before-row triggers with the same `WHEN`), so it never holds an hour row a build's
write waits for, and writers never wait for each other on it. A raw UPDATE that changes none of `data_type`,
`raw_json`, the two source times, `source_deleted_at` or `is_quarantined` bumps nothing. Since
`20261128_0051` a record returned unchanged does not update its raw row at all (its sighting goes
to `raw_health_data_seen`), so no packet trigger runs for it; folding a sighting onto a row
before its payload changes moves `last_seen_at` alone and bumps nothing either. Deleting or truncating packets by hand
forgets the fill (the reads use raw data and the job fills again).

**Differences from the heart packets.** The fill runs in the scheduler, chunked, instead of a
one-pass maintenance command; writers take the fence shared and builds read without it (they
rely on snapshot revisions), so only a build's short write makes a writer wait; a read uses packets for the whole window
or not at all (rows span hours; a mixed read would need deduplication against raw data); the
fill cursor moves from the newest hour down; packets keep the raw documents, not validated
samples.

**Cost.** Each known hour is one packet row; the documents are TOAST-compressed (a
measurement copy held 120 days of steps in about 3 MB). Each trigger call costs a few index
probes on step writes only; other data types evaluate only the `WHEN` clause. The first fill
reads every step row once through the step reader's index ranges, a day per chunk; its
duration on the production disk has not been measured.

## Coverage hour cells

`coverage_hours` (migration `20261128_0052_coverage_cells`) serves the coverage report
(`GET /api/sync/coverage`) for every data type without a metric adapter. That report reads, per
type and window, each raw row: its exclusion class (counted, quarantined, marked deleted at the
source, superseded; `EXCLUSION_POLICY`) and, for the counted rows, the `dataSource` and the local
day of the start. On a cold cache that was one random heap page per row (and a normalized-table
probe per row). A cell holds the same facts per data type, UTC hour of `source_start_time` and
source: the rows of each class and the earliest counted start; `coverage_sources` keeps each
source's jsonb as stored, keyed by the SHA-256 of its text (grouping by text keeps apart values
that decode differently, such as `1` and `1.0`). The classes come from the very expressions the
raw reader uses (`record_classes` in `app/models/coverage_projection.py`). Types with a metric adapter
(`steps`, `sleep`, the daily summaries with a metric, `weight`, `height`, `body-fat`), the
wake-dated `respiratory-rate-sleep-summary` and `heart-rate` (tens of thousands of rows a day:
a window of a few days exceeds the report's record limit, counted from an index, while its
cells would cost most of the fill and a trigger call on the most written rows) are not
projected. Starts outside the years 1-9999
are never kept (no window reaches them).

**Reads.** One statement decides and reads: the type's fill has reached the window's first hour
and no hour of the window is dirty; otherwise, or when a counted cell's source is missing, the
report reads the raw archive as before. Cells answer only windows whose bounds are whole UTC
hours and whose cell hours each fall on one local date (no offset change inside the hour, one
date at both ends): every row of such an hour has that hour's local day. That holds for every
zone with whole-hour offsets, across daylight saving changes; daily types count on UTC dates
and always qualify; other windows (a `+05:30` zone, say) read raw data. The record limit
(`coverage_record_limit`) counts the same rows from the cells. Both readers list a type's source
regimes in one order: by the source's earliest counted start, then by fingerprint (the raw
reader used to emit them in whatever order its plan met the rows).

**Maintenance.** No command: the `derived-refresh` job (every five minutes), after the heart and
step packets, repairs up to 720 dirty known (type, hour)s, newest first, then fills: per data
type, newest hours first, a span of hours per transaction (six at first, halved after a slow
chunk and doubled after a quick one, between one hour and eight days), at least one chunk and then more for
about 20 seconds per run; the type with the newest unfilled hours goes first, so recent windows
of every type become readable long before the oldest hours are filled. Each build is one
`REPEATABLE READ` transaction holding a try-lock (a second builder gives up): it rewrites the
cells of its hours from its snapshot (a cell whose rows all moved keeps zeros; the builder never
deletes cells) and deletes only the dirty rows that snapshot saw. A write committed after the
snapshot keeps its own dirty row, so its hour stays unreadable until the next build. A failed
run is logged by exception type only and retried five minutes later.

**Invalidation.** After-row triggers on `raw_health_data`, `raw_health_data_supersessions`,
`raw_source_devices` and the normalized tables whose quarantine can hide a projected row append
the affected (type, hour)s to `coverage_dirty`, before and after the change, once per
transaction and hour: a row's own hour, the rows a changed holder holds, the old row of a link,
the rows a device decision brings in or out of force, and the raw row of a normalized row whose
quarantine changed. Every key starts with the writing transaction's id, so writers never wait for
each other or for a build, and nothing is locked. A raw UPDATE that changes none of `data_type`,
`google_data_point_id`, `source_start_time`, `source_deleted_at`, `is_quarantined` or the
`dataSource` member appends nothing (the `WHEN` clause filters it before any event is queued).
Since migration `20261128_0051_raw_seen` a record returned unchanged is not rewritten at all
(its sighting goes to `raw_health_data_seen`, which no cell reads); a sighting folded back onto
the raw row (`last_seen_at` only) appends nothing either. Truncating an input table, or deleting or
truncating cells or sources by hand, forgets every type's fill.

**Steps.** `steps` keeps the raw reader, now on the step window's closed index ranges
(`step_window_parts`, as the dashboard's step reader): the record limit, the source streams and
the normalized exclusions each read the intervals that meet the window, instead of every older
step row from the first one.
