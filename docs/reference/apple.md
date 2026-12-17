# HealthOS reference — Apple Health

Part of the [technical reference](../REFERENCE.md).

## Apple Health

Apple Health is a built-in source. Add `apple` to `HEALTHOS_SOURCES` and restart
HealthOS, recreating the app container for Compose. Export your data from the Health app.
Open **System › My devices** (**Sistem › Cihazlarım**) in HealthOS, select the ZIP or its main
XML file in the Apple Health import card, and start the import. The card shows committed
progress and recent imports. File import requires no Apple credentials or network calls to
Apple. [Sources](sources.md#sources)

Upgrades from v0.2.2 through v0.2.5 preserve the original Apple archive in place after
verifying its tables and append-only guards. The upgrade applies even if the installation
never used Apple Health. [Upgrade from v0.2.2–v0.2.5](../RUNBOOK.md#upgrade-from-v022v025)

### What is imported

| XML element | What the record archive keeps |
|---|---|
| `Record` | Attributes, metadata, HRV beat lists and other nested elements |
| `Correlation` | Attributes and child record digests, with each child record archived separately |
| `Workout` | Attributes, metadata, events, statistics, route references and other nested elements |
| `ActivitySummary` | Summary attributes and nested elements, keyed by the date in `dateComponents` |

`ExportDate` sets the import's `export_date`. The parser counts skipped elements such as
`Me`, `ClinicalRecord`, `Audiogram` and `VisionPrescription`. The ZIP reader looks for the
first XML member other than `export_cda.xml` with a HealthData marker in its first 64 KiB,
so localized filenames work. It imports the main XML and retains workout route references
from that XML. The ZIP itself and separate files such as GPX or ECG files are outside the
record archive. See [File digest and member list](#file-digest-and-member-list) for the upload manifest.

File imports write the `export` channel. Phone deliveries write the `hae` (Health Auto
Export) channel. Channel is part of record identity.
[Record identity and versions](identity-and-versions.md#apple-record-identity-and-versions)

Recognized records project into the shared tables with `provider = 'APPLE'`.

| Data | Projection |
|---|---|
| Steps and distance | `steps` and `distance` (metres) |
| Active and basal energy | `energy_expenditure` (kcal), with the type in the source record ID |
| Heart rate and resting heart rate | `heart_rate` and `resting_heart_rate` |
| Heart rate variability | `heart_rate_variability`, with SDNN in `metrics.sdnn_ms` and `rmssd` left null |
| Oxygen saturation, respiratory rate and VO₂ max | `oxygen_saturation`, `respiratory_rate` and `vo2_max` |
| Weight and body or wrist temperature | `weight` (kg) and `temperature` (°C) |
| Sleep stages and retained sleep summaries | `sleep_sessions` |
| Workouts | `exercise_sessions` |
| Activity summaries and other supported measurements or categories | `scalar_metrics` with metric names of the form `apple:<type>[:<field>]` |

Records or parts without a valid projection stay in the raw archive. Correlation child records
are projected individually where supported. Dashboard readers apply the shared `HEALTH_KIT`
precedence rules to Apple readings. [Source precedence](source-precedence.md#apple-health)

With Apple enabled, imported weight can fill the dashboard profile's `weight` field.
The latest measurement before the end of the selected day supplies the value. For example,
an Apple measurement of 12.34 kg at 09:00 supersedes a Google measurement at 08:00.
An existing Google or manual measurement at 09:00 or later keeps its usual precedence.
The profile response labels the Apple value `Apple Sağlık` and excludes quarantined weights.

SDNN values in seconds or milliseconds are normalized to milliseconds. Missing or
unsupported units stay in the raw archive and count as skipped. The dashboard response
identifies direct Apple values as `SDNN`.

When Apple is enabled, Umay's full `health_archive daily` reply can send supported measurements
from direct imports and phone deliveries to OpenAI. These can appear in dashboard values and
charts, selected values and alternatives, separate Apple streams, sleep intervals and session
roles, and the associated evidence IDs, digests and counts. The reply also includes the latest
profile measurements and can send provider scope and input row and byte counts. The analytics views use the
Google archive. Umay's marked `inventory` and `records` also cover direct exports and HAE when
Apple is disabled. Member and route filenames stay local, including when Umay reads JSON chunks.
A filtered export record's evidence ID ends in an installation-keyed tag instead of its stored
digest, so an omitted filename cannot be tested against it. Its internal export key can be derived
from its content and stays local. An export record with more than 512 original reference
occurrences or with one reference longer than 640 UTF-8 bytes, or whose type or kind would reveal
a reference, refuses the whole page and inventory that contain it with
`archive_record_unavailable`. The daily reply's evidence digests and IDs are not keyed.
Apple data relayed by Google follows the Google archive's rules. [Analytics compatibility](analytics.md#analytics-compatibility) ·
[Umay transfer receipts](../UMAY_TRANSFER.md) · [Türkçe](apple.tr.md)

HealthOS checks Apple readings before it combines devices or averages samples. An invalid daily
step total cannot hide valid timed steps. A sleep interval with equal start and end times is
skipped. [Türkçe](apple.tr.md#günlük-değerlerden-önce-denetim)

For steps, a phone daily total takes precedence over timed samples from the same channel
and device within its source day. All representations remain in the archive. When the
point supplies a valid IANA zone in `timeZone` or `timezone`, the daily bucket runs from
local midnight to the next local midnight, including 23- and 25-hour days. The chart
allocates totals uniformly by elapsed time because the source supplies no timing within a
bucket. A dashboard in a different display zone can show portions of this known interval
on different dates. With only a UTC offset, the whole total stays on the date in the
sender's offset and has no hourly breakdown. For overlap with such totals, each timed
sample's own offset determines its civil day. An undivided daily value competes with the
channel's timed total. When a daily bucket participates, the strongest channel total
still supplies the day. With only finer-grained records, hours covered by either channel
contribute. For example, 1,000 from the file export at 08:00 and 1,500 from Health Auto
Export at 10:00 give 2,500 with both hours shown. If both channels report the 08:00 hour,
the chart and day use the larger count for that hour.

Within a channel and hour, 1,000 steps from a Watch at 08:00–08:30 and 1,000 from a phone
at 08:30–09:00 give 2,000. If the intervals overlap, the reader keeps the largest device
total for the overlapping observations. If a bucket gives no timing within the hour, the
largest device total for the hour supplies that value. The chart's uniform allocation
does not establish timing evidence.

The sleep reader groups stage fragments from the same source and channel when the gap is
less than one hour. A gap of one hour or more starts a new session. Each session counts on
the local day it ends. A phone summary with no asleep quantity stays in the archive and
contributes no daily value, even when it contains in-bed bounds or awake time. Overlapping
phone summaries with the same ending instant, source, channel, device and aggregation are
treated as revisions. The most recently archived version supplies the value. Independent
naps can contribute on the same day across devices and channels. A Watch session
from 00:00–07:00 and a phone nap from 13:00–14:00 give eight hours. Competing sessions
whose bounds overlap use the largest measured duration for that coverage. Within a
stage session, overlapping asleep intervals count once.

### Versions, retries and limits

`apple_raw_records` keeps one row per `(channel, kind, key, body_sha256)`. The digest is
SHA-256 of canonical JSON for the parsed record. Export records, correlations and workouts
use that digest as their key. An activity summary uses its day as identity, so changed
content for that day appends a version. Reimporting the same records creates a new import
receipt and leaves existing record versions and projections in place. Replay uses the
latest raw row ID for each identity. Delivery and replay reconcile the full set of
projections for that identity, removing obsolete unquarantined projections for rejected
versions or missing parts. Archived versions and manual quarantine are preserved. Replay
updates older stored projections using the current unit and bucket rules. [Data safety](data-safety.md#what-is-preserved-where)

HTTP and CLI imports stream the file and commit raw versions, projections and progress
together in batches of up to 2,000 records. A failed import keeps earlier committed batches.
Reimport the file to pick up records that were missed. An import error or cancellation
records failure when the archive and writer lock are available. After a process crash or
loss of the writer lock, an abandoned file import can show as
`running` until an Apple-enabled application startup or the next file import acquires the
import lock and marks it interrupted. An active import retains the lock.

| Limit | Default or ceiling |
|---|---|
| `APPLE_IMPORT_MAX_UPLOAD_BYTES` | 8 GiB of input, configurable from 1 MiB to 64 GiB |
| `APPLE_IMPORT_MAX_UNCOMPRESSED` | 16 GiB of XML or decompressed ZIP output, configurable from 1 MiB to 64 GiB |
| ZIP expansion ratio | 100:1 once decompressed output exceeds 64 MiB |
| Parsed records | 10,000,000 per import |
| Nested XML elements | 1,000,000 per top-level record. A larger record is rejected as malformed input |
| XML record depth | 64 levels including the top-level record. Deeper records are rejected as malformed input before their children are converted |

The ZIP reader supports stored and deflated members and ZIP64. It refuses encryption and
stored members with a data descriptor. XML may have an internal DTD with declarations such
as `ELEMENT` and `ATTLIST`. External DTDs and entity declarations are refused.
[Configuration](config.md#configuration)

### File digest and member list

When HealthOS reads the entire ZIP or XML upload, it records the SHA-256 digest and total
size of every uploaded byte, even if the import later fails. An upload cut off by a limit
or disconnect has no package summary. HealthOS reads the upload once and keeps no original
file bytes after processing.

For a ZIP, HealthOS reads the central directory from the last 4 MiB of the upload. The
manifest records each file member's name and declared compressed and uncompressed sizes.
The XML member chosen by the import reader is `main` and is the only member imported.
A filename ending in `.gpx` is `route`. A `.csv` file in an `electrocardiograms` folder is
`ecg`. Those checks ignore case. The remaining files are `other`. Directory entries are
excluded. The summary counts skipped `route`, `ecg` and `other` members by kind. The
archive also records the parser's skipped-element counts per XML tag.

A `complete` list contains every member. A `capped` list retains the first 10,000 rows
and the main member if it appears later, with totals for the whole directory. A `too_large`
list exceeds the 4 MiB window. An `unreadable` list has missing or inconsistent directory
data. In both cases the digest remains available and the member count is unknown. A single
XML file has list state `none`.

A repeat upload of the same bytes runs the import again and reports the earliest earlier
receipt and how many earlier uploads had the same digest. This includes fully read uploads
whose import failed. Member names stay in the local database and UI. The digest also appears
in local CLI receipts. Both `apple_import_packages` and `apple_import_package_members` are
append-only.

### CLI

```sh
healthos apple-import PATH
healthos apple-status
healthos apple-normalize [--since YYYY-MM-DD]
healthos apple-replay-pending
```

`apple-import` reads a local ZIP or XML file with the same limits as the upload. `apple-status`
prints the file import and receiver status as JSON. `apple-normalize` replays the latest raw record
versions into the normalized tables, optionally limiting replay to records starting at or after
midnight UTC on the supplied day. `apple-replay-pending` processes stored phone bodies still awaiting
a receipt. These commands require `apple` to be selected. Import and both kinds of replay share the
exclusive writer lock. On PostgreSQL this also excludes another process using the same database.

### Local API

The three routes are registered when `apple` is selected and require a login session or bearer UI
token when authentication is configured. Successful responses use `Cache-Control: no-store`.

| Route | Request and response |
|---|---|
| `POST /api/apple/import` | Raw ZIP or XML body with `X-HealthOS-Request: 1` and a same-origin request if an Origin is supplied. Accepts `application/zip`, `application/xml`, `text/xml` and `application/octet-stream`. Optional `X-Apple-Export-Filename` carries the percent-encoded filename. Returns HTTP 200 with the finished import receipt. |
| `GET /api/apple/status` | Returns `running` with committed progress or null, `imports` with up to ten recent web or CLI file receipts, `receiver` with up to ten recent completed phone receipts, newest first, and `pending_payloads` with the total number of phone bodies awaiting a receipt. |
| `GET /api/apple/imports/{import_id}/package` | Returns the package summary, import status and a page of members ordered by kind (`main`, `ecg`, `other`, `route`) and archive position. `offset` defaults to 0 and accepts 0–10,000. `limit` defaults to 200 and accepts 1–500. An import without a package returns `404`. |

An upload returns `400` for malformed input or an invalid Content-Length, `409` when another
Apple import or replay holds the lock, `413` for a size, expansion or record-count limit,
`415` for an unsupported media type and `503` if the archive cannot be written. The status
contains filenames, dates, counts and safe errors. The upload receipt and each file import
in the status response carry `package`, which is null when no summary was recorded. Member
names are returned by the package route. `/health` separately reports the latest
successful file import time and the count of retained raw record versions.
[Local API](api.md#local-api)

### Phone receiver

The receiver is off by default. Three conditions register the route at startup.

1. Select `apple` in `HEALTHOS_SOURCES`.
2. Set `APPLE_RECEIVER_ENABLED=true`.
3. Configure the exact public HTTPS URL in `APPLE_RECEIVER_ENDPOINT_URI` and a dedicated token
   file in `APPLE_RECEIVER_TOKEN_FILE`. With Compose, set `APPLE_RECEIVER_TOKEN_HOST_FILE`
   and select `docker-compose.apple.yml` to supply the app's file path.

Run `healthos apple-token --file <private-file>` to create the credential. The command
writes a private file and prints a confirmation. Use `--rotate` to replace an existing file
and update the sender with the new value. Set up the ingress and recreate the app when using
an atomic replacement on a Compose file bind. [Receiver configuration](config.md#apple-phone-receiver)

The installer displays a newly created bearer value once in a terminal. Terminal output
recording captures the value too, whether through `script`, PowerShell `Start-Transcript`,
in-session redirection, terminal logging or an assistant's transcript. If the installation
ran with recording, use `healthos apple-token --file <private-file> --rotate` and update the sender.

Send a REST `POST` to the exact configured authority and literal `/webhooks/apple-health`
path with one `Authorization: Bearer <token>` header. The parser accepts a UTF-8 JSON object
with a `data` object. It reads `data.metrics` as a list of objects with a nonempty `name`,
a `data` list of measurement objects and optional `units`. It reads `data.workouts` as a list
of objects with a nonempty `name`. The optional `Automation-Aggregation` header contributes
to metric identity. The parser skips unsupported sections and malformed list entries.

Each worker has separate fixed 60-second budgets for authorized and unauthorized attempts
(30 each by default, range 1–1,000). Missing or malformed bearer headers spend the
unauthorized budget before the token file is read. A well-formed bearer is refused before
file access when both budgets are full. Otherwise it is compared with the current token
to choose its budget. Replacing the token file takes effect on the next
request and preserves both budgets. An authorized request takes one delivery slot before
checking the declared length and counting the received bytes in the stream (default 32 MiB,
range 1–256 MiB). Body reception has a total deadline of 120 seconds. If it expires, the
receiver returns `408`, discards the partial body and releases the delivery slot. The slot
normally stays held through archive and processing. A spent budget yields
`429` with `Retry-After`. A busy slot yields `503` with `Retry-After: 30` before body reception.
An unavailable or invalid configured credential file yields `503`. [Settings](config.md#configuration)

HealthOS commits the exact admitted body to `apple_payloads` before parsing. Processing
takes the same Apple writer lock as a file import or CLI replay. If the lock is busy,
the body stays archived and the receiver returns `503` with `Retry-After: 30`. Resend the
same bytes after the delay or run `healthos apple-replay-pending` locally. The SHA-256 of
the exact body identifies a delivery and the first delivery's archived aggregation header
governs retries.
Successful processing returns `200 {"status":"ok"}`. A delivery already recorded as
finished, including one previously recorded as malformed, returns `200 {"status":"duplicate"}`.
The initial malformed document returns `400` and its body remains archived.

Local replay reads the original body and headers from the archive and processes pending
bodies in payload ID order. Each body commits independently with its receipt. The command
prints `processed` and `invalid` counts. A malformed body gets a finished receipt with
the `format` error. A repeat run skips completed bodies.
[Recover pending Apple phone deliveries](../RUNBOOK.md#recover-pending-apple-phone-deliveries)

Each entry in the private status response's `receiver` list contains a completion time,
status, a fixed error code when applicable, and summary counts. `accepted` counts parsed
records, `invalid` counts malformed parts (or one rejected envelope), and `skipped` counts
entries in unsupported sections. `normalization_skipped` counts newly archived records
skipped during projection. A repeat delivery preserves the original receipt and counts.
Older receipts can have an empty summary. See [Webhooks](webhooks.md#apple-health-receiver).

The receiver was tested with synthetic requests. It has yet to be tested with a physical
phone or a live tunnel. [Deployment](../DEPLOYMENT.md#apple-phone-receiver)
