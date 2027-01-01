# Privacy and medical scope

HealthOS is self-hosted software for keeping **your own** health records on **your own**
hardware. This page says what it is not, where your data lives and exactly what leaves the
machine. A Turkish summary is in [PRIVACY.tr.md](PRIVACY.tr.md).

## Not a medical device

HealthOS is not a medical device. It is not intended for diagnosis, treatment, monitoring of a
disease or any other medical decision. It shows what your wearables and apps recorded:

- **HRV and SpO₂ are device estimates**, computed by the wearable's own algorithms, not clinical
  measurements. Different devices define them differently (for example RMSSD and SDNN for HRV);
  HealthOS keeps them apart and does not convert one into the other.
- Sleep stages, resting heart rate, stress and body battery are also device estimates.
- Missing measurements stay missing; they never become zero.

The optional companion, Umay, gives informational readings of your archive. It does not
diagnose and does not suggest medication or doses. Talk to a health professional about anything
that concerns your health.

## Where your data lives

- **On your server only.** The archive is a PostgreSQL database you operate. There is no
  hosted service, no account with the project, no application telemetry, and the authors of
  HealthOS receive nothing.
- **Package import receipts stay local.** A verified restore will append one receipt after the
  archive and rebuilt results pass comparison. The database and later plaintext ZIP exports
  retain a local receipt ID, import time, manifest SHA-256, format and source software/schema
  versions, compared per-table counts (including zero) and the passed result. These fields can
  link exports and reveal what kinds of data exist. The receipt contains no measurements,
  source row IDs, owner/device/account identifiers, location, filenames, paths, package or
  manifest bodies, secrets, invocation tokens, free text, errors or per-record digests. There is
  no remote destination or expiry job. Planning, exporting and offline verification create no
  receipt. A populated receipt table prevents downgrade.
- **Private interface.** The dashboard and the API listen on `127.0.0.1` behind one access
  token. The default public ingress admits the Google webhook route. Operators can explicitly
  enable the Apple phone receiver or grant a plugin receiver at an exact endpoint.
- **Secrets stay local.** Google refresh tokens are encrypted in the database; the Garmin key is
  read from a file and never stored in `.env`, the database or a log.
- **Backups** are encrypted (`age` or `gpg`) on your host and kept forever unless you opt into
  retention.
- **Nothing personal in the repository.** Real health records, secrets, logs, backups and local
  verification outputs are excluded from this repository; screenshots and fixtures are synthetic.
- **No real location in the repository.** A workout track is the most sensitive record HealthOS
  keeps. No real coordinate, track, FIT/GPX/TCX file, workout time series or place name enters
  the code, tests, fixtures, documentation or commit messages, and logs name no coordinate. Tests
  use invented positions inside a small box around 0° N 0° E, in open sea. The public snapshot and
  `make verify` stop on any other coordinate in a text file: decimal latitude/longitude pairs, FIT
  semicircle or E7 integers next to their field names, GeoJSON/KML `coordinates` and encoded
  polylines ([details](DEVELOPMENT.md#continuous-integration-and-releases)).

## What leaves your machine

| Destination | When | What is sent |
| --- | --- | --- |
| Google Health API | Synchronization, if you connect Google | OAuth tokens and read requests (data types, time windows, page tokens). Nothing is written back. |
| Google (webhook) | If you configure webhooks | Nothing: Google sends change notifications to your endpoint, and HealthOS answers with a status code and then reads the changed data as above. |
| Garmin Connect Personal API | If `HEALTHOS_SOURCES` includes `garmin` | Your Personal API key (to exchange it for a short-lived token) and read requests by data kind and date. Nothing is written back. |
| Approved plugin read source | When a plugin uses its separately approved HTTPS endpoint | A GET with the query values supplied by the plugin (for example, a date range) and the bearer credential added by HealthOS. |
| Plugin and theme registry (`HEALTHOS_PLUGIN_REGISTRY`, by default `raw.githubusercontent.com`) | When you refresh the plugin list or open a plugin release to review it before installing; when the list of themes is opened or a theme installed. Never with `off`, a local directory or plugins disabled | A GET for `index.json` or `themes.json` without account, cookie or parameters. It does not name the theme or plugin you look at. Like any web request it shows your server's IP address to the host, GitHub by default. |
| GitHub (`codeload.github.com`) | When you open a plugin release to review it before installing or updating | A GET for that plugin's archive, which names its repository and commit. Themes are inside the list and need no second request. |
| OpenAI, through the Umay bridge | Only while you chat with Umay | See below. |

HealthOS imports Apple Health files locally. If you enable phone delivery, the sender posts to
your configured HTTPS endpoint through the ingress you operate. HealthOS archives the exact
admitted bytes once per SHA-256 digest, including bodies that later fail parsing. It retains
selected metadata headers up to 255 characters each. The body archive excludes the
`Authorization` header. The dedicated bearer is read from a local file.
[Apple phone receiver](reference/apple.md#phone-receiver)

If you use Umay, its existing archive tools can include Apple readings in the data sent to
OpenAI as described below. [Apple Health](reference/apple.md#apple-health)

## Umay and OpenAI

Umay is off unless you run the Codex bridge on your host and connect it. It uses your own
ChatGPT account through the local Codex CLI, so what is sent is processed by OpenAI under that
account's terms. Health data from tool results leaves only during a turn you start.

**Umay has no access limit on your archive.** This is the maintainer's deliberate choice (3 December
2026), not an oversight. While Umay is off, it sends nothing, and none of your health records
leave the machine through the connections in the table above. While Umay is on, the model decides
which `health_archive` calls to make, and everything those calls read to answer your question is
sent to OpenAI: daily values, original records with their full payloads, device names, the
content of imported FIT activity and heart-rate records, and the tracks of imported FIT files,
**including the workout route (GPS coordinates)**. There is no exclusion list, no
per-field filter and no confirmation step before a call. The only protection is that Umay is
optional and that you can see what was handed over in each turn's receipt. What OpenAI does with
the data afterwards, including how long it keeps it, is governed by OpenAI's own terms.

For each conversation and turn, the bridge sends to OpenAI:

- **Instructions:** Umay's persona (`app/personas/umay/soul.md`) and the tool and health rules
  (`app/services/umay/codex_chat.py`). They contain no personal data.
- **Your message**, prefixed with your time zone and the local date and time.
- **A short context block** (at most 8 KiB) quoting what you wrote in the same connection, the
  current message included (topics, explicit preferences, recent and unanswered requests), with
  each request's outcome (for example answered, no response, interrupted or failed) and whether a
  quote was shortened. It is kept in memory and dropped when the connection closes.
- **Results of the read-only `health_archive` tool**, which the model calls as it needs:
  - Unmarked `inventory`: data types in the raw archive (including FIT file imports), with counts and first
    and last dates;
  - `daily`: dashboard values and hourly charts (including Garmin and supported direct
    Apple values when Apple is enabled), the latest body measurements and a separate
    `derived` card, at most 366 days per call. OpenAI receives the 16-character
    `selection_key` for precedence and ordered core archives. The `source-daily/15` card includes
    selected values and alternatives, separate Google, Garmin, enabled Apple and demo streams,
    contributor IDs, sleep intervals and roles, and the latest manual profile. It reports the input
    row count, rounded input size and provider scope. Each day is built with a 50,000-row and 16 MiB
    input limit. Selected cell evidence lists up to 64 IDs with a digest over the full set.
    The selected sleep list holds up to 256 sessions. FIT has no daily reader. Each day's selection summary can send the source, provider, value, unit,
    definition, method, missing reason, evidence count and digest to OpenAI without the ID list.
    A live plugin value can appear in the dashboard fields with `plugin_reader_not_cached`
    and no core evidence attributed to it. The card and selection summaries share 64 KiB.
    A summarized card keeps digests and counts, while omitted detail prompts a narrower
    range. A single day keeps its available selection digests when the card is omitted.
    Umay reads the new selected daily results. Older `source-daily/12` and `source-daily/13`
    cache entries stay local and outside active reads and rebuilds.
    The CSV export file stays local. In the fields HealthOS builds for `daily` and the
    interpretation actions, Garmin and Apple contributor IDs, evidence digests, the `record` of a
    stream with several contributors and sleep session IDs reach OpenAI only as installation-keyed
    tags of the same length, never as the plain digests of the CSV evidence column; the local
    verifier matches the two. A plugin tool builds its own result (see enabled plugin tools
    below).
    Umay receives `derived.days[].result.input_bytes` rounded up to a multiple of 65,536 bytes.
    Zero and exact multiples stay unchanged. A recipient who knows the other inputs can still
    distinguish guesses of different lengths when they cross a bucket boundary. The local count
    stays exact. The rounded value can change which detail fits the 64 KiB reply budget.
    [Transfer receipts](UMAY_TRANSFER.md)
  - Unmarked `records`: original raw-archive records (Google records, and imported FIT activity and
    heart-rate records) with their full payload, including the data source (device name and
    platform), at most 31 days and 200 records per call;
  - Marked `inventory` and `records`: bounded archive pages, including undated FIT descriptors,
    reversible slices of oversized native JSON and the track sections of an imported FIT file
    (summary with route bounds, samples with latitude and longitude, laps, pause and resume
    events), as described below;
  - `coverage`: which days were retrieved and why a day has no value;
  - `devices`: your devices with their names (also earlier names), platforms, data types and
    when each first and last delivered data (an imported FIT device's app name only as its keyed
    `device-` label);
  - `context_journal`: your current context journal statements, with a search window of at
    most 31 days. The [journal fields](#context-journal-transfer) include the medication
    label names you typed;
  - interpretation actions (`baseline`, `analyze`, `sleep`, `intraday`, `sessions`,
    `physiology`, `longitudinal`, `relationship`): summaries and evidence computed from the same
    records, for a requested range of at most 90 days (`relationship`: 180); `baseline` and
    `analyze` also read up to 90 earlier days as the personal baseline.

  For `baseline`, `analyze` and `relationship`, the default reply can also send the cached
  dashboard selection to OpenAI. Each reproduced cell includes its date, metric, value, source,
  provider, definition, and the digest and count of its evidence. The enclosing field carries
  the selection key and provider scope. With `basis=selected`, baseline and analyze qualify the
  entire lookback. A day's unestablished selection or live plugin winner ends the run. A refusal of an input that could win,
  unavailable reader that could win, or unverifiable evidence in the evaluated day's lookback
  results in its date, metric and reason without a number. `basis=streams` keeps provider
  series separate. Both explicit bases can send
  contributor IDs and evidence digests for either side of a relationship. A live plugin winner,
  a timeout from a reader that could win, or a scoped input refusal can leave a cell with just
  its date, metric, and reason. Selected-basis results can also send these unavailable cells.
  Selection metadata shares the 64 KiB response
  limit and can be omitted when the page fills it.

  The default `sleep` action sends Google source timelines. Only `sleep` with
  `basis=selected` sends the qualified main and additional core sleep intervals to OpenAI
  during your Umay turn. The page can reveal your sleep schedule and whether a choice you made
  selected the main interval. It includes local wake dates, the query zone, the selection key,
  source/provider, definition, the separately labeled wake-day total and its evidence, and each
  interval's exact UTC endpoints, nullable asleep estimate, method, assumptions, role, choice
  key, session ID, and matched timed stages where available. Evidence exposes up to 64 member IDs,
  full count and digest, and whether the list is complete. The effective choice can include a
  stale indicator. Choice history and choice-event IDs stay local. Core archives supply the
  interval data. Covering plugin readers only qualify the selection and appear in a separate
  scope part. When a plugin wins or the choice or evidence cannot be verified, the page sends a
  wake date and reason without a value. Empty, total-only, and over-limit groups keep their
  state. Empty days send `summaries[].sessions_state` with the value `none`. Days that
  exceed the interval ceiling send `summaries[].session_limit` with the value `256`.
  The request covers up to 90 days, with 1–200 entries and 64 KiB per page, a 256-session
  daily limit, and at most 50,000 input rows and 16 MiB across the request.

  Each call returns a bounded slice; Umay may make several calls per question, and earlier
  results stay in that conversation's context until you start a new chat.

- **Enabled plugin tools.** Their descriptions enter the thread catalogue sent to OpenAI.
  When you connect the optional bridge and start a turn, read tools can run without a separate
  confirmation for each call. Their results go to OpenAI and can include selected health data
  and exact intervals or labels from an approved external source, up to 64 KiB per call.
  OpenAI's terms govern its retention. If a tool uses the source, the approved endpoint receives
  at most one bounded HTTPS GET per tool call, with any query values supplied by the plugin (for example,
  a date range). The source receives these values when the GET is made, even if the tool result
  is later refused. The host adds the source credential to that request and excludes it from
  the tool context and result. A result that contains a record ID, digest or sleep session ID
  that the host's health reads issued to that call (in any letter case, also inside a longer
  string) is refused: OpenAI receives the fixed refusal `plugin_result_evidence_refused` instead,
  and the local log names only the tool. Only a result that is otherwise valid and within its
  64 KiB budget gets this refusal. A value the plugin transforms (hashes, re-encodes or truncates)
  or obtained outside the call is not reliably detected: a result is still refused whenever it
  holds, anywhere, the 64-hex core of a value issued in this call (also after a changed prefix
  or when that same value was issued again), and is otherwise trusted plugin behaviour.
  Accessing a plugin route alone never starts a provider turn.
  The in-memory receipt shows the tool name, outcome, destination and serialized byte count for
  the local bridge handoff. The operational log records only numeric totals.

What each action sends and where it stops (verified against `app/services/umay/codex_health.py`
and `app/services/interpretation/`):

| Action | What goes to OpenAI | Limit per call |
| --- | --- | --- |
| Unmarked `inventory` | Data type names, record counts, first and last dates. Type names of imported FIT files appear with a count; no file content. | One row per data type |
| `daily` | Daily steps, sleep, resting heart rate, HRV and SpO₂, latest body measurements, hourly charts, and a `derived` card: observations, sleep timelines, record ids and each record's data source (`source_metadata`, which holds the device and app name). | 366 days; selection summaries and `derived` share 64 KiB (full, then summary, then omitted) |
| Unmarked `records` | Original records with their full payload and data source (device name, platform, app package). | 31 days, 200 records per page, paged by `offset`; no byte limit of its own (the bridge frame limit is 8 MiB) |
| `coverage` | Per metric: days with and without a value, source streams, excluded-record counts, gap periods. | 366 days |
| `devices` | Each device's name (also earlier names), manufacturer, platform, app package, form factor, data types, first and last sighting, status, source precedence. Google's own paired-device list is not queried. | No range; one entry per device |
| `context_journal` | [Current self-reported statements and their query metadata](#context-journal-transfer). | 31 search days, 200 statements per page, paged by `offset` |
| `baseline`, `analyze`, `sleep`, `intraday`, `sessions`, `physiology`, `longitudinal`, `relationship` | Summaries and the evidence rows behind them (record ids, times, values, time zones). | 90 days (`relationship`: 180) plus up to 90 earlier baseline days; 64 KiB per page; input at most 50,000 records and 16 MiB |

**Bounded archive pages.** With Umay enabled, each `archive_protocol="bounded/1"` tool result
in your turn goes via the local bridge to OpenAI, including `action`, `timezone` (UTC by default),
optional `data_type` (1–128 case-sensitive characters) and `provider` filters (null if
unrestricted), optional `type_match` when requested, `provider_scope`, `next_offset` and
`next_cursor`. The default covers Google including relays, Connect, FIT imports, direct Apple
export and HAE, manual entries, sample projections and stored plugin records. Ingestion settings
and the dashboard's choice do not restrict these pages. A provider filter selects one channel.
The five metric aliases include matching direct and sample types. Manual and plugin types are
literal. `type_match="native"` requests literal-only search. Explicit Google and FIT profiles
always search native types.

Inventory sends `today` and groups with provider, native type, count, actual UTC start extrema,
undated count, aliases on widened inventory and nullable civil extrema for direct groups. Records
send `date_basis` and date bounds (1–31 civil days through today, or null for undated); each entry
includes provider, native type, UTC start/end with microseconds or null, stored source zone or
null, evidence ID, representation and payload. Direct entries include nullable `source_day` and
`projection_quarantined`. Apple adds its archive channel and kind. Multiple possible owners of a
quarantined projection are withheld. A single direct owner remains labelled.

When many quarantined cells match a request, HealthOS checks ownership inside the database query.
The read can take longer. The same records remain eligible. A uniquely attributable direct record
may carry a quarantined-projection flag. Ambiguous owners are withheld. The number of quarantined
cells alone never refuses a read.

Native JSON can include health measurements, nulls, units, source/app/device identifiers and
location if present, with no enrichment from local account, transport, configuration, response,
package or device tables. Apple export file names and paths stay local. Such a delivered Apple
body is filtered before transfer and labelled `filtered_json` inline. It carries
`payload_policy="apple_file_references_omitted"` inline and on its descriptor and chunks.
The evidence ID is separate from the transfer digest over permitted bytes. An Apple export record
with more than 512 reference occurrences, a reference longer than 640 UTF-8 bytes, or a type or
kind that would reveal a reference makes the whole page and inventory that contain it refuse with
`archive_record_unavailable`; nothing of that page is sent. The record's internal export key can
be derived from its content and stays local. A refusal sends only `archive_protocol`, `error` and
a fixed `code`. [Fields and examples](UMAY_TRANSFER.md#bounded-archive-pages)

**Protected evidence.** For a filtered Garmin or Apple record and for every plugin record, the
evidence ID keeps the record's integer ID or UUID, but its last part is a keyed tag
(HMAC-SHA-256) instead of the stored digest. The key is derived from your UI token and this
database. OpenAI can use the tag to match the pages and chunks of one stored version, but without
the key cannot test a guessed omitted filename, account ID or private plugin label against it.
Private plugin kinds and channels are sent as keyed codes for the same reason. You can reproduce
a tag locally from the archived version with the same token. Changing the token starts a new key
epoch: tags and codes change and an old tag can be verified only with the old token. A record
sent whole carries its stored body SHA-256, which covers exactly the body it sends.
`daily` and interpretation evidence use the same key: a Garmin or Apple contributor ID is the
protected witness of its stored version, and every evidence digest, multi-contributor
`record` and sleep session ID is a keyed tag of the same length. Every member, `record`, session
`overlaps` entry, evidence digest, session ID and sleep choice key in these replies is checked
against the forms HealthOS produces, and a value of another form is not sent.
HealthOS checks each sleep choice key and sends `sleep.` followed by 32 lowercase hexadecimal
characters from an installation-keyed HMAC. The same choice remains linkable across chats under
the same key. The label alone cannot confirm guessed start and end times. Detailed replies still
show them. Without key material the read is refused.
Other hashes in these replies are not checked or keyed and stay plain: the 16-hex
`selection_key` over the precedence policy, the `kaynak-` and `cihaz-` source fingerprints (the
latter over a linked-device decision and recording method), and the method hash a `definition`
can end with; each can confirm a guessed value of what it hashes. For a value of another form the whole read answers
`evidence_form_unsupported` with a fixed `form_category` and the text "The read ran but its result
was not delivered: an archive record in this range has a form this version cannot send safely (its
kind is in form_category).", and the local log notes only the field, the kind of form and the
action, not the value or its length. Before an upgrade, `healthos umay-readiness` counts, at one
read-only snapshot held for the scan, the live Google record IDs whose form the selection cannot
send (the selection's own classifier and bound, no prediction of which reads include them, a row
live when some reader of its type counts it) and every Garmin or Apple raw row whose ID is outside
that bound, even one no reader uses. Exit 0 proves no selection read can be refused for an ID's form; for an ID marked
"cannot be sent", a read that would include it is refused. An unreadable ID is unknown, not a
known refusal, and other refusals (a missing key, a budget) are not what it checks. A Google `synthetic:v2s:` record
id hashes the data source that first stored the record, so after a device rename a guessed
earlier device name can be tested against it (as before these changes). The integer record number inside a contributor ID is
sent in clear. The same set gives the same tag within one key epoch, so OpenAI can
tell same from different but cannot test a guessed account ID or file name against a tag. That
holds for the fields HealthOS builds. An enabled read plugin still receives the plain values (its
interface is unchanged); HealthOS refuses its tool result when it contains a record ID, digest or
sleep session ID issued to that call, in any letter case or inside a longer string, but a plugin
that transforms what it read (hashes, re-encodes or truncates it) or returns a value it obtained
outside the call is trusted and not reliably detected, so such a result can still let a recipient
test a guess. Google, projection, demo and manual contributor IDs stay as they are: their content is sent
or is a normalized value Umay may read (a guessed value or time can be checked against such a
hash, but Umay may read the value anyway). An interpretation paging cursor issued before this
change or under another token returns `stale_cursor` once. The dashboard, the CSV export and the local cache keep the plain values.
[Selection evidence](UMAY_TRANSFER.md#selection-evidence) When a plugin reader supplies a selected value and its source or provider name is not
one HealthOS knows, the selection names it as `OTHER.` followed by the first 16 hex characters of
an unkeyed SHA-256 over the canonical JSON (sorted keys, no spaces, UTF-8) of the domain, version
and name: `["source",1,"<name>"]` or `["provider",1,"<name>"]`. The source code hides nothing:
the same reply sends the source name in clear too (`days[].sources.<metric>.source`, and an
unknown Google platform's `source_metadata.platform`), so such a source name goes to OpenAI as it
is. A plugin's own provider name can reach OpenAI in clear too: in
`days[].sources.<metric>.provider` when an Apple value competes for the same cell, and in a plugin
reader's `devices` entry. Where it is not sent in clear, a guessed provider name can be checked
against the provider code (an open owner decision). Bounded pages send an imported FIT file only under a keyed `file_id`. An
extracted FIT record stores its source package name as `fit.` or `garmin.fit.` followed by an
unkeyed hash of the device's identity: the SHA-256 of the canonical JSON of an object holding the
FIT manufacturer, product and serial number (`null` when absent). Without a serial, the object also
holds the file's FIT creation time, or the SHA-256 of the FIT file when it records none. That name
never leaves as stored: bounded pages, the unmarked `records` action and `devices` send it only as
the keyed `device-` label, and without key material `records` leaves it out (`records`
omits `packageName`) and `devices` refuses with `archive_record_unavailable`. A FIT device's `id` and
`fingerprints` in `devices` hash a description that holds that name, so Umay receives them keyed
too, from the keyed label of `fingerprint:` and the full source fingerprint (not of the name): each
`fingerprints` entry is its first 12 hex characters, and so is `id`, longer where two devices' first
12 agree; stable within one key epoch (a UI token change starts a new epoch and changes every label); an `id` is the device's smallest keyed fingerprint, so it can change when a form joins or leaves the device, and its length depends on prefix ties. The dashboard's own device ids are unchanged. A Google or Health Connect device's `id` and `fingerprints` hash its whole stored `dataSource`, including members the reply does not show, so Umay receives them keyed the same way. Keying hides a Google or Health Connect source fingerprint only within `devices` and `coverage` (whose `metrics[].source_regimes[].source` is `kaynak-` and 8 characters of the same keyed label; without key material `coverage` refuses with `archive_record_unavailable`). It is not hidden from Umay as a whole: an unmarked `records` reply sends a Google or Health Connect record's body whole, from which the same fingerprint can be computed (the SHA-256 of its `dataSource`), and a full `daily` reply names the plain source digest (`kaynak-` and the whole fingerprint) in `streams[].source`, beside `source_metadata`. Apple, Garmin and plugin device ids hash nothing that is not sent. Umay's `devices` list is assembled by the dashboard's own code from projected inputs: every source fingerprint and FIT device name is replaced by its keyed form and every other `dataSource` member the reply does not show is dropped before devices are grouped, named, given an id (the smallest keyed fingerprint), merged with plugin reports and ordered, so no choice depends on a hidden value. Every value is admitted only as a nonblank string, in one normalisation step shared with the dashboard (absent, null, blank or non-text values render alike); a host FIT source's package, and any host value that contains a FIT device name (in any case, anywhere in the value), is labelled whole whatever else is known about the source. A link to or from a form with no sighting in any data type, and a link from a form to itself, is ignored, and a premise that needs such a link fails; every other link, owner decision, refutation and premise is carried to the keyed forms as stored. Fingerprints are keyed whole; ids show 12 characters, more where two devices' first 12 agree: all devices that share their first 12 then show one common width, the shortest at which they all differ. The whole read is one database snapshot. Without the installation's evidence key (in production: no UI token, or the key cannot be derived) Umay gets no device list: the `devices` action refuses with `archive_record_unavailable` before any data is read, and the reply, its transfer receipt and the log carry no device name, count or id. The dashboard's own device list is unaffected. When the keyed chains would join two forms the owner decided are distinct into one device, or close a cycle of live links across data types, `devices` refuses with the fixed code `device_chains_inconsistent` instead of naming such a device; the dashboard still shows its own list. The database and its diagnostics are inside the installation's trust boundary for data the
database itself stores, such as the stored body digest bound to admit a record; evidence key
material is not sent to the database.

**Local verification and its limits.** Checking a delivered witness locally reports two things
apart: whether its tag authenticates the stored version, and whether the stored body still
reproduces that version's digest. Only both together verify. The body check reads the stored JSON
text: a number with a fraction or exponent must have exactly the decimal value of the double its
writer spelled, an integer token is compared exactly, and no object may repeat a member. A read
proves a retained plugin body by its decoded value instead (a number with a fraction or exponent
through double precision, an integer token exactly, the last of a repeated member). Both deliver or
attest the same value, so an edited number is never served as a different number, but a retained
body that reads normally reports a body mismatch in the verifier when its stored spelling is not the
writer's: a different decimal value that rounds to the same double, or a repeated member. A body the
text decoder cannot read at all (nesting too deep, an integer longer than 4,300 digits) reports an
authentic tag with a body mismatch. Admitting a returned plugin record ranks that record's own
stored versions, so the database work of that one statement grows with the superseded versions of a
record you receive. The same holds for the first record a page attempts but does not return because
its budget ran out, and for every chunk read, which ranks its record again. That ranking work does
not depend on a requested kind or on versions of records the read neither returns nor attempts.
Proving retained bodies is shared work outside that bound: every such statement also digests every
retained record, not only that record's versions, so it grows with the retained archive.
The owner runs it as described in [the transfer guide](UMAY_TRANSFER.md)
(`check_archive_evidence`; `fit_file` for a FIT file).

Garmin records may include measurements, location and device, app or source identifiers present
in the stored health record. Before sending the record, HealthOS removes the Garmin account and
profile ID fields and the activity owner's display name, full name and profile-image links. A
changed body is labelled as filtered inline and on its descriptor and chunks. Its evidence ID
identifies the stored version with a protected tag. The transfer digest and byte count describe
the delivered bytes.

Manual inputs send the measurement metric, fixed-scale value and unit, or workout times,
your activity label, calories and distance. Flag reasons and flag history stay local. Sample groups
and records carry `synthetic: true`. They describe an invented person. The transfer receipt shows
their dates, source time zones and metadata count separately from yours: your time zones list
only your records, the metadata total covers both origins, and your share is that total minus the
sample share. Sample projections send the stored measurement fields without device
identifiers or generator keys.

Stored plugin records remain discoverable after a plugin is disabled, withdrawn or removed.
A host-approved quantity view can send a finite numeric value, ordered numeric samples and a unit
from its closed list. Other bodies yield record metadata with a null payload. The reply contains
the owner ID, reviewed or keyed channel and type codes, source times, a valid IANA zone when
present, the protected version witness and the payload policy. Settings, credentials, source URLs, operator
notes, device labels, delivery bodies and import receipts stay local. Unapproved payload fields stay
local. These results reach OpenAI through the local bridge only when you use Umay.

Each page allows 1–200 items (default 100), at most 65,536 UTF-8 bytes including scope and
continuations, and a bridge frame under 8 MiB. Use the same filters and the sealed cursor
(up to 2,048 ASCII characters), or a mutable offset from 0 to 1,000,000. The outer cursor
advances past the whole item and null ends the listing. Changing the UI token or the eligible
population requires a new listing. An unauthenticatable cursor returns `invalid_cursor`.
Large records send a `json_descriptor` with `record_id` (the versioned evidence ID),
`content_sha256`, `total_bytes`, `byte_offset` and `chunk_cursor`. That cursor requests
one `json_chunk` with the same fields and `chunk_base64`, up to 24,576 decoded bytes. OpenAI
can reassemble the transmitted JSON. A null inner cursor ends the byte walk. The local receipt
counts items by provider and representation and shows response bytes and decoded chunk bytes.

**Imported FIT files and workout routes.** A FIT file you import by hand is stored whole in the
archive (data type `garmin-fit-file`, the file body as base64), and it can contain a GPS track.
Bounded undated records can send the `fit_file` descriptor with an installation-keyed `file_id`
and `parser_version`, with no invented source start and no file SHA-256. Extracted records
(`garmin-fit-exercise`, `garmin-fit-heart-rate`) can send sport, times, duration, distance,
calories and heart-rate samples with their native payload; on bounded pages the device name is
replaced by a keyed label (`payload_policy="fit_device_names_keyed"`).

**Workout routes can reach OpenAI.** With Umay on, the model can read the track of an imported FIT
file by its `file_id` or by a FIT workout's evidence ID: a summary (durations, distance, speeds,
ascent, descent, sample count, file size and the route's bounding box) and unthinned pages of
samples (time, **latitude and longitude**, altitude, speed, heart rate, distance, cadence, power,
temperature), laps and pause/resume events. Whatever it reads goes to OpenAI during your turn,
so your workout routes and the places they pass can leave the machine. There is no setting that
sends health values but keeps routes local: turning Umay off is the only switch. The file body
(binary bytes) is not sent. A track is withheld entirely while a quarantined FIT-related exercise
or heart-rate row overlaps its time span. Each turn's receipt counts the track rows and the rows
that carried a coordinate, and says "Location (GPS route) sent" when one did.

**Never sent:** the database itself, whole tables, OAuth tokens, the Garmin key, the access
token, the bridge token, `.env`, backups or logs.

Every turn shows a **transfer receipt** with the record counts, date ranges and field names
that were handed to the bridge ([details](UMAY_TRANSFER.md)). The receipt describes what
HealthOS handed over, not a confirmation from OpenAI.

**Links in Umay's answers.** A model's answer can be steered by text that came from a data
source, and a link is a way out: one click on `https://elsewhere/?hrv=41` would hand that value to
another site. So the chat keeps a link only when it points to this HealthOS site itself (it opens
in a new tab, without a handle on this one); a link to any other site loses its target and stays
as plain text (`frontend/src/chat-format.js`).

### Context journal transfer

Each `entries` page contains the current statements. Each row sends its category
(`kind`), reported value, absence or uncertainty (`answer`), optional restedness rating
from 1 to 5 (`score`), and optional owner-typed medication label name (`label`). It sends
the UTC event time (`event_at`) or original UTC interval bounds (`window_start`,
`window_end`), with a null end for an open interval. It includes the event's exact or
approximate qualifier (`precision`), recorded IANA time zone (`entry_timezone`), UTC
offset in minutes at the statement's time anchor (`utc_offset_minutes`), UTC recording
time of this version (`entered_at`), and whether it is a correction (`corrected`).

The reply also sends the inclusive search dates (`start_date`, `end_date`) and their
`timezone`, the `next_offset` for another page or null, a fixed explanatory `note`, and
the `provider_scope` schema `version` and `parts`. Each part names its read `surface`,
the `included` providers and `excluded` providers with their `provider` and `reason`.

The 31-day limit applies to the search window. Original interval endpoints and recording
times can fall outside it. Superseded and withdrawn statements, withdrawal markers, entry
and label IDs, and chain links stay local. Medication label names are the only owner-defined
text in the result. Corrections and withdrawals affect future reads. Data already sent may
remain in the ongoing conversation. [Transfer field reference](UMAY_TRANSFER.md#context-journal-fields-sent-to-openai)

## GDPR and KVKK

HealthOS gives you a copy of your own data under your own control; it does not make anyone a
processor of it. The person who runs an installation is responsible for the data in it. Health
data is a special category of personal data under the GDPR (Art. 9) and "özel nitelikli kişisel
veri" under the Turkish KVKK (Art. 6). Keeping your own records for personal use is the
intended case. If you store anyone else's data, or turn on Umay, you decide on a transfer of
health data to a third party (OpenAI, which may process it outside your country); make that
decision knowingly. This note is not legal advice.
