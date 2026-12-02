# HealthOS reference — Sync

Part of the [technical reference](../REFERENCE.md).

## Current Google Health API constraints

The implementation follows the official [v4 REST reference](https://developers.google.com/health/reference/rest), [data-type table](https://developers.google.com/health/data-types), [endpoint guide](https://developers.google.com/health/endpoints), and [webhook guide](https://developers.google.com/health/webhooks).

- Data can be queried as far back as it was recorded, but every page must be followed through `nextPageToken`.
- Most list endpoints allow up to 10,000 points per page; `sleep` and `exercise` are capped at 25.
- Endpoint type names use kebab case while filter message fields use snake case.
- Google Health OAuth scopes are Restricted. A personal project still needs the Google configuration and consent flow required by Google; broader distribution can require Google's verification/security review.
- Subscriber endpoints must be publicly reachable over HTTPS with TLS 1.2+.
- Subscriber creation performs an authenticated success handshake and an unauthenticated rejection challenge.
- Notification payloads are signed using a Tink-prefixed ECDSA P-256/SHA-256 signature. Google rotates keys and publishes the public keyset at a stable `gstatic.com` URL.
- Notifications can be retried for up to seven days, so periodic reconciliation remains necessary.
- As of 11 November 2026, the API does not provide a schema-enumeration endpoint. A versioned registry based on the official data-type table covers list, reconciled-stream, and rollup-only types; `EXTRA_DATA_TYPES` permits additions while the API evolves, while `ENABLED_DATA_TYPES` can deliberately limit consent and synchronization.
- The built-in registry includes every data type with a current read operation. Resource-schema types that are write-only as of 11 November 2026 (`menstrual-period`, `moods`, `ovulation-test`, and `symptoms`) are deliberately excluded so the mirror never requests write scopes or calls write endpoints.
- Read-only food and food-measurement-unit catalogs have no time filter. They are fetched once per backfill run, paginated, and retained raw like every other source resource.

## Historical backfill

**Starts a persisted backfill through the local API:**

```bash
printf 'header = "Authorization: Bearer %s"\n' "$APP_UI_TOKEN" | curl --config - -X POST -H 'X-HealthOS-Request: 1' \
  'http://127.0.0.1:8000/backfill/start?data_type=steps'
printf 'header = "Authorization: Bearer %s"\n' "$APP_UI_TOKEN" | curl --config - http://127.0.0.1:8000/backfill/status
```

**Starts a persisted backfill and waits:**

```bash
healthos backfill --data-type steps
healthos backfill
healthos backfill --reset-abandoned   # requeue abandoned windows, then run
```

One backfill runs per selection (a data type, or all types). A `POST /backfill/start` while the same selection is running joins that run instead of starting another, so a burst of requests spends one run's page budget; the answer is the same `202`, and a request after the run has finished starts a new one. All types and a single type are separate selections and can run side by side.

The default attempts history from 2010 in 31-day windows. Empty windows are valid and become completed checkpoints. Recent windows run first. On interruption, rerunning resumes the saved window and `pageToken`; completed windows are skipped. A window that keeps failing is moved behind the others after five failures and marked `abandoned` after ten, so it cannot stall its data type; see the [runbook](../RUNBOOK.md#abandoned-backfill-windows). Use a conservative start date to maximize completeness—the official API permits queries back to the earliest recorded data.

The `food` and `food-measurement-unit` resource catalogs remain discoverable but are not included in automatic mirror jobs. Google returns the global public food reference catalog through these unfiltered types; it is not personal health history. Personal `nutrition-log` records remain fully mirrored. Any reference rows already fetched remain preserved in the raw archive.

## Incremental sync

**Writes retrieved records to the configured database:**

```bash
healthos sync sleep
healthos sync
printf 'header = "Authorization: Bearer %s"\n' "$APP_UI_TOKEN" | curl --config - -X POST -H 'X-HealthOS-Request: 1' http://127.0.0.1:8000/sync/sleep
printf 'header = "Authorization: Bearer %s"\n' "$APP_UI_TOKEN" | curl --config - -X POST -H 'X-HealthOS-Request: 1' http://127.0.0.1:8000/sync/all
printf 'header = "Authorization: Bearer %s"\n' "$APP_UI_TOKEN" | curl --config - http://127.0.0.1:8000/sync/status
```

A completed webhook notification runs the same window for its data type at most once per 30
minutes ([webhook catch-up](webhooks.md#webhooks)); the [scheduled catch-up](#scheduled-catch-up)
runs it on a timer, whether notifications arrive or not. Default overlaps are 60 minutes for heart rate, 12 hours for steps/activity streams, 72 hours for sleep/temperature derivations, seven days for daily metrics, and 24 hours otherwise. UPSERT makes every replay safe; a changed payload keeps the previous one as a [version](identity-and-versions.md#raw-record-versions).

### Scheduled catch-up

Webhooks only speed things up; freshness does not depend on them. On 15 November 2026 Google
stopped notifying for hours while it held new records (a manual `healthos sync sleep` found a new
night, `healthos sync heart-rate` thousands of samples), and only the nightly reconciliation would
have fetched them. The job `scheduled-catch-up` (every 5 minutes, `CATCH_UP_ENABLED`,
`app/sync/scheduled_catch_up.py`) therefore catches every Google data type up on a timer: the
incremental window above, from the last successful sync minus the type's overlap up to now.

- **Interval.** The frequent types (heart rate, sleep, steps, distance, activity level, active
  energy, total calories, active minutes, exercise) every `CATCH_UP_FREQUENT_MINUTES` (15), the
  others (daily summaries, weight, ECG, ...) every `CATCH_UP_OTHER_MINUTES` (120). The types are
  staggered over their interval and caught up one at a time, never in a burst.
- **No extra requests while notifications work.** A type is skipped without a request when a
  complete fetch that reached back to the window's start and up to the recent past began within
  its interval, and at least within 45 minutes: a notification's catch-up (at most every
  30 minutes, so every 42 minutes with notifications every 14), a reconciliation, `healthos sync`
  or an earlier round. While a type's notifications arrive at least every 15 minutes the timer
  only reads the retrieval receipts; it fetches what no notification announced. A frequent type
  is therefore fetched every 45 minutes when its notifications stop (worst case about an hour
  from upload), another type every 2 hours. With every type fetched (notifications silent, the
  37 built-in types: 9 frequent, 28 others) that is about 620 list requests a day (288 + 336),
  a few per tick; types that send no notifications at all (for example total calories, active
  energy) cost the same while notifications work. Google's published per-user limit is
  300 requests a minute.
- **Busy types are not waited for.** A type whose sync lock another run holds (a reconciliation
  window, a backfill window, a notification, the identity reconciler) is skipped and tried on the
  next tick; nothing queues. A reconciliation fetches a type in windows of
  `RECONCILIATION_SLICE_DAYS` (7) and, between two windows, lets a due catch-up of that type run,
  so recent records do not wait for the whole 90-day pass ([Reconciliation](reconciliation.md#reconciliation)).
- **Failures.** A Google connection that needs a new consent (or any credential failure) and
  transient Google failures (429, 5xx, network) pause every type: 5 minutes, doubling up to an
  hour, one `SCHEDULED_CATCH_UP_PAUSED` warning at the start and `SCHEDULED_CATCH_UP_RESUMED` at
  the end. The credentials are checked before a fetch changes any sync state, so a lost
  connection leaves the sync states as they were. Any other failure backs off its own type (twice
  its interval, doubling up to a day; `SCHEDULED_CATCH_UP_FAILED` once, a failed sync state until
  the next success).
- **Evidence.** Each round logs `SCHEDULED_CATCH_UP_COMPLETED` with the number of new or changed
  records (`SCHEDULED_CATCH_UP_BUSY` for a skipped busy type); its responses and records carry the
  source `catch-up`. A round that found new records also adds the value-free diagnostic event
  `catch_up_found`, the evidence of [`webhook_silent`](webhooks.md#silence-while-google-holds-data).

### Source deletions

Google's list responses carry no tombstones; a deleted record simply stops appearing. When a window
was fetched from its first page to its last (an incremental run, a webhook re-fetch, or a
reconciliation), archived records that the same filter must have matched but that were not returned
get `source_deleted_at`. Nothing is deleted; dashboards and Umay skip marked records, and a record
that comes back is unmarked. The marked range is derived from exactly the bounds sent to Google
(UTC, whole seconds); rollup and reconcile types (aggregates) and catalogs without a time filter are
never marked.

- Session filters use civil start times (sleep: physical end time, exclusive). A webhook re-fetch
  of one sleep or exercise session therefore widens its window (sleep: one second past the
  session's end; other sessions: 12 hours before and 14 hours after, the range of UTC offsets) so
  the deleted session is inside both the query and the marked range. Outside webhooks, a
  scheduled window only marks sessions that started at least 12 hours after its start and 14 hours
  before its end; the rest is covered by the daily 7-day reconciliation.
- A round that set a record apart as unstorable ([records jsonb cannot hold](data-safety.md#records-jsonb-cannot-hold))
  marks nothing; the next round of the window without one does.
- A round whose last page holds Google's response maximum (5,000 records) without a continuation
  marks nothing either: Google cut the list there and left out records it still holds (such a
  page may lack a continuation, and marking it flagged the older records as deleted). Its records are stored, its receipt ends `failed` with
  `ResponseCutShort` (never coverage or catch-up evidence), and its window is fetched again as two
  halves (`SYNC_WINDOW_SPLIT`), each a round of its own, recursively down to one hour and at most
  32 extra requests per round. A half that comes back whole is a complete fetch: it marks and
  unmarks in its own range. A part that cannot be split further keeps the cut round's outcome
  (`SOURCE_DELETIONS_UNVERIFIABLE`).
- A source stream (its stable fields: platform, recording method, form factor, manufacturer,
  package; a renamed device stays one stream) that a complete fetch did not return at all is not marked
  (`SOURCE_DELETIONS_SOURCE_SILENT`): Google left a watch's distance out of a twelve-hour answer
  for hours and returned it again. Its rows stay unmarked while the source
  was returned anywhere within the last 3 days; a source that answers has its missing rows marked
  as before, and a source silent for longer is marked by the next complete fetch. Every record of a
  live source deleted across a whole window is therefore marked only by a later complete fetch of a
  window where that source still returns records (the nightly seven-day window while the device
  uploads), or once the source has been silent for 3 days.
- A record without its own Google id (minute and sample records: activity level, steps, distance,
  heart rate and the like) is marked only on its **second** complete miss: two complete fetches
  that began at least 24 hours apart both left it out, and nothing returned it in between. Google
  leaves records it still holds out of complete, paginated answers too (a complete, paginated
  answer sometimes omits minute records, spread through the answer, that a later fetch returns). The first miss is noted in
  `raw_health_data_pending_misses` (the row, its data type and the start of that fetch;
  `SOURCE_DELETIONS_FIRST_MISS` counts noted and still-waiting rows); a fetch begun less than 24
  hours later leaves the note as it is, one begun later marks the row (`source_deleted_at` is that
  pass's time, like every mark) and removes the note. Any later sighting of the record (a page of
  any fetch that returned it, or the identity rules keeping it as returned under another row) voids
  the note, and the next miss starts over; a note older than 15 days is dropped. Nothing on the
  writing path touches the notes: a page stores exactly what it stored before. Rounds that mark
  nothing (cut, rejected, resumed) note nothing, and rows held back above (silent stream, deferred,
  skipped) are not noted. Notes are written under the same per-data-type lock as deferrals: a
  complete fetch that finds another one of its data type deciding notes and marks nothing
  (`SOURCE_DELETIONS_MISSES_BUSY`). Records with their own Google id (sleep, exercise) are still
  marked on the first complete miss: their deletion is the owner's act, announced by a `DELETE`
  notification whose re-fetch must mark it at once. A deleted minute record therefore stays
  counted until the first complete fetch of its window a day after its first miss (for records
  older than the catch-up window, the second nightly reconciliation).
- A record whose time was moved upstream out of the window that is re-fetched looks deleted from
  that window and is marked until a fetch covering its new time returns it again (and unmarks it).
  For a move of more than 7 days that is the weekly 90-day reconciliation.
- "Not returned" is decided per [record identity](identity-and-versions.md#record-identity), not per row. A row is not
  marked while the same fetch returned its v2 key **with the same reading** under **the same
  device** (its own fingerprint, or one joined to it by a live chain: a duplicate of the record
  under another id; every link in force joins two such rows) - for a growing interval, either
  by a row it is hidden behind (a link in force) with the same end or a later one (the period
  grew, under either form, however the two forms were linked meanwhile: its start is returned,
  so it is not gone), or with the same end by another fingerprint of its device. A growing row
  that would otherwise count beside the end returned now is marked: a longer end than the one
  returned (stale; it would hide the one Google returns), an end its device returned under
  another form while nothing hides this row, or a copy its own fingerprint holds in another row
  (written while this one was hidden behind another end). Otherwise a row whose reading the
  fetch returned under a fingerprint that is not *certainly* another device is *deferred*
  (`SOURCE_DELETIONS_DEFERRED` in the log; one row per deferred raw row in
  `identity_deferred_deletions`, kept until a later complete fetch of a window that holds it
  decides it - marks it, keeps it, or sees it returned - so a fetch of another window never
  drops what an earlier one deferred; listed per pair of sources by `healthos status`
  under `identity_deferred_deletions` and by every reconciler run under
  `deferred_deletions`), never guessed - also when the row's own device returned another value,
  since the chain that makes it one device may be the wrong one. *Certainly another device*: the
  owner decided the two `distinct` (a form of each, joined to it only by chains the owner linked
  or confirmed), or the two fingerprints themselves are established distinct by evidence while
  their sightings do not merely touch and the keys they share do not mostly agree - judged on
  every key both hold, all counted (below), never on part of them - and the keys
  this fetch returned under the other fingerprint did not mostly come back with the rows'
  readings (records reprocessed under a new name). A mark is permanent, so it is never made on the
  strength of evidence the owner may still overturn. Otherwise (not returned at all, or only with
  another value by its own device, or the same reading only by a source certainly another device)
  the row is marked: of two devices that recorded at one instant, one can be deleted alone. Only a fetch from page 1 marks (a resumed fetch does not,
  whatever its pages returned). Superseded rows are candidates too (a superseded row counts again
  when its holder is marked, so it must be marked itself when its record is gone), except one
  whose holder this fetch saw unchanged since they were linked with the same reading: that is the
  holder's record, and it is not read again on every complete fetch. Candidates are read, decided
  and marked in chunks of 2,000, so a long window is never held in memory; whether a chunk's rows
  are held that way is looked up for its ids (by the links' primary key), so the work grows with
  the window, never with its square. A row another
  transaction holds (a page writing it, so it is being seen) is skipped (`SKIP LOCKED`), never
  waited for, so marking and a page never wait for each other in a circle; a deferral of a
  skipped row stays open, since nothing was decided about it. Deferrals are written under a
  per-data-type transaction lock taken only when free: while another complete fetch of the data
  type is writing them (until it commits), a fetch writes none (`SOURCE_DELETIONS_DEFERRALS_BUSY`)
  rather than queue behind it; the next complete fetch of the window records them. Marking records
  nothing else (no evidence of two devices: that comes only from Google responses). A deletion
  deferred between two sources is decided by the next complete fetch of its window after the
  owner's or the reconciler's decision (the decision fetches nothing itself); a pair the owner or
  the reconciler joined into one device is no longer listed at once, and the next complete fetch
  of the data type, of any window, resolves its deferrals.
