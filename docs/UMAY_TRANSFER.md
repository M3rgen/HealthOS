# Umay transfer receipts

Each accepted Umay turn has a live, expandable transfer receipt beside its question
and answers. It describes the exact serialized tool results successfully handed to
the local bridge, **not confirmation of receipt by OpenAI**. Earlier turns' health
data may remain in the same model conversation's context. New chats/reconnections
start separate model conversations; older visible receipts are never carried forward.

The `daily` reply can send up to 366 days to OpenAI. The top-level dashboard fields include
the live reader value when it wins. The `source-daily/15` cache covers Google, archived Garmin,
enabled Apple, demo and the latest manual profile. FIT has no daily reader and the cache skips live
plugin callbacks. A plugin winner has `plugin_reader_not_cached` and no core digest in the
selection summary. Umay reads the new selected daily results. Older `source-daily/12` and
`source-daily/13` cache entries stay local and outside active reads. A measured zero can support
steps or a positive-length sleep session when the other eligibility checks pass; missing data adds
no support. Restart a daily comparison if its cursor has expired.

The 16-character `selection_key` identifies precedence and core archive order. Each
`days[].selection` entry can send the source, provider, value, unit, definition, method, missing
reason, evidence digest and count. The full `derived` card sends core selected cells and their
displayed IDs, alternatives, separate source streams and observations, bounded sleep evidence
and session roles, manual profile, provider scope, input row count and rounded input size. The
daily build allows 50,000 input rows and 16 MiB per day. Selected cell digests cover every contributor,
with up to 64 IDs displayed. Selected sleep evidence lists up to 256 sessions.
When a provider's daily metric would exceed the day's limit, the derived card records
`input_budget_exceeded` under `scope.skipped` for that archive and metric (for example
`garmin.resting_bpm`). The selection summary uses the remaining eligible core and live plugin
sources for that metric. The dashboard fields still report the live selection.
Selection summaries and the card share 64 KiB. Summary
detail keeps values, evidence digests/counts and observation counts. If the summary exceeds
the limit, `suggested_range` requests a narrower read. Available single-day selection digests
stay in the reply even when the rest of the card is omitted. The CSV export file stays local.
In the fields HealthOS builds for the reply, Garmin and Apple contributor IDs, every evidence
digest and every sleep session ID are installation-keyed tags of the same length (see
[Selection evidence](#selection-evidence)),
so the reply never carries the plain digests of the CSV evidence column; the local verifier
matches one with the other.

Every successful answer carries `provider_scope`, which uses codes to list the providers read and
the reasons for exclusions in each result part. The receipt shows this scope. With Umay enabled, health data returned in the owner's turn goes through the local bridge to
OpenAI. See [Privacy](PRIVACY.md#umay-and-openai) for consent and the legacy actions. When `coverage` includes steps or sleep, it has
two parts covering record presence and retrieval, and dashboard value days.

Receipt counts are representations, with no combined "unique source records" total:
- `records`: only the transmitted page's raw rows; repeated pages count again.
- `context_journal`: counts the current statements sent on each page. The receipt's data
  dates cover the event, interval endpoints and recording time in the query zone. Its
  source zones list the recorded entry zones on that page.
- `daily`: days with at least one non-null legacy metric, profile entries, non-null
  hourly chart points, derived stream/profile summaries plus non-null core selected cells,
  and their observation entries plus listed selected sleep sessions are counted separately. Zero is a value; empty day placeholders are not summaries.
  Null-valued observations still transmit source evidence; sleep timelines belong to
  their derived summary. Daily HRV values and alternatives carry their measurement definition
  (`RMSSD`, `SDNN` or `null` when unknown). Definitions count as fields on the existing
  summaries, and repeated HRV definitions/profile observations are not unique rows.
  The receipt lists fixed paths for the selection key, digest and evidence counts. It contains
  no digest, record ID or measurement value.
- `inventory`/`coverage`: stream/metric metadata rows only. Archive/sample counts inside
  those results are never counted as transmitted raw records. Refusals send error metadata.

Requested bounds, actual data dates, profile dates (including before the requested
window), and dates described by metadata are separate. Timestamps are expressed as
days in the query timezone; civil dates stay civil dates. Empty results have no actual
data range. Field paths include null/empty fields; `[]` merges array indices, `*` masks
unknown map keys, and `**` covers arbitrary JSON deeper than twenty levels.
The local transfer log contains numeric category counts, the tool-call count and the
failed-send count, and nothing else: payload and measurement values, source and device
identifiers, conversation text, credentials and exception details are excluded. Receipts stay
in the relay/browser memory; no chat storage or database archive is added. Failed bridge sends
do not increase counts. Completion, cancellation, failure, timeout and disconnect finalize the
receipt.

## Bounded archive pages

Use `archive_protocol="bounded/1"` with `inventory` or `records`. The unmarked actions keep
their existing reply and receipt formats. Unmarked records require a native data type and a
dated range, and continue by mutable offset.

| Fields sent to OpenAI | Meaning |
| --- | --- |
| `archive_protocol`, `action`, `timezone`, `provider`, `data_type` | Protocol, action, effective IANA zone (UTC by default), and the requested channel and type filter (null for unrestricted). The optional `type_match` is echoed only when supplied. Google includes relays, Garmin means Connect, FIT means manually imported FIT, and Apple includes export and HAE. The default also includes demo, manual and persisted plugin records. A provider selector restricts the reply to that channel. |
| `provider_scope.version`, `provider_scope.parts[].surface`, `included[]`, `excluded[].provider`, `excluded[].reason` | Exhaustive scope for the adapters consulted, including eligible empty reads. Exclusion codes are `not_read_by_surface`, `outside_requested_provider` and `outside_requested_data_type`. |
| `next_offset`, `next_cursor` | Mutable offset when available and sealed continuation past the last item. A null cursor ends the listing. A null offset can also mean the offset limit was reached. |
| `today`, `streams[].provider`, `data_type`, `count`, `first`, `last`, `undated_count` | Inventory's civil today and nonempty groups of eligible dated and undated records. First/last are min/max source start, UTC or null. Widened inventory adds sorted, unique `metric_aliases`. Direct groups add nullable `first_source_day` and `last_source_day`. |
| `date_basis`, `start_date`, `end_date` | Records use inclusive civil dates with `source` (default), or `undated` with both dates null. Undated means no source start and no source day. A stored end may still be available. |
| `records[].provider`, `data_type`, `start`, `end`, `source_timezone`, `evidence_id`, `representation`, `payload` | The original times as UTC ISO strings with six fractional digits or null, the stored zone or null, and a versioned raw witness. Google and FIT use `raw.google`; a FIT file descriptor, every FIT workout (`garmin-fit-exercise`, with or without a device name, since its witness selects a track) and a FIT record whose device name was replaced by its label keep that prefix and the raw ID, but end in a protected tag. A direct record delivered whole uses `raw.garmin` or `raw.apple` with its integer ID and stored body SHA-256. A filtered direct record keeps that prefix and integer ID, but its last part is a protected tag (see [Evidence, labels and keys](#evidence-labels-and-keys)). Direct records include nullable `source_day` and Boolean `projection_quarantined`. Apple also includes `apple_channel` (`export` or `hae`) and `apple_kind`. |
| `raw` | A raw entry carries native JSON, including measurements, arrays, nulls and any device, app or source identifiers and location already present. Garmin account/profile ID fields and activity owner names and profile-image links are removed before delivery. |
| `filtered_json` | Apple export JSON with route member names and paths removed. The filter removes route references and nested FileReference paths, then removes members and string array elements containing a removed path or basename. `payload_policy="apple_file_references_omitted"` identifies filtered inline, descriptor and chunk entries. The evidence ID names the stored version with a protected tag. Transfer hash and length cover the delivered bytes. A changed Garmin body uses filtered_json inline and carries garmin_account_fields_omitted inline, on its descriptor and on every chunk. The evidence ID identifies the stored version with a protected tag. Transfer SHA-256 and length cover the delivered bytes. The Garmin policy applies to named fields. Free text can still contain identifying details. A parsed FIT exercise or heart-rate record names its device with `fit.` or `garmin.fit.` and an unkeyed hash of manufacturer, product and serial; that name (`dataSource.application.packageName`) is replaced by a keyed `device-<tag>` label, and the record carries `payload_policy="fit_device_names_keyed"` inline, on its descriptor and on every chunk, with a protected evidence ID. |
| `fit_file` | `payload.file_id` (`fit.<raw uuid>.<tag>`, an installation-keyed tag over the stored binary SHA-256) and `parser_version`; the `evidence_id` is a protected tag too. No binary SHA-256 is sent. Discovery reads stored metadata. File bodies, binary slices and filesystem paths stay local; the file's track is read by section (below). FIT exercise and heart-rate records use `filtered_json` (device label) or `raw`, or the JSON byte representations. |
| `section`, `file_id`, `workout_id`, `available`, `reason`, `open_routes` | A track section read: `records` with exactly one selector and a `section` (`track_summary`, `samples`, `laps` or `events`), no dates, type, `type_match`, offset or limit, and provider `fit` or none. `file_id` is the descriptor's; `workout_id` is a FIT exercise record's `evidence_id`, never a dashboard workout ID. The reply echoes both (null when unused), has null dates and one record. A file that is not listed, has no ready track, whose time span overlaps a quarantined FIT-related exercise or heart-rate row, or one of whose linked workouts is quarantined (raw record or normalized session, whatever its time) or can no longer be resolved, answers `available: false` with one `reason` (`anchor_not_listed`, `no_verified_file_link`, `track_not_ready`, `withheld_quarantine_overlap`) and the `open_routes` still open. A workout uses its newest listed upload with a ready package. A listed file whose stored body is not a JSON string of strict base64 that decodes to at most 8 MiB and to its stored SHA-256 (checked inside the database for the selected file only, before and whether or not it has a ready package), or whose package is not exactly the method's top-level columns with their value kinds on every row (a time on every sample and event; a lap's may be null), every time offset and the elapsed time naming a representable instant, and numeric summary fields, is refused with `archive_record_unavailable`. Every choice in the `devices` list (grouping, current name, id, order of names and rows, merges) is made on keyed values only. |
| `track_summary` | `method_version`, `status`, `sample_count`, `time_origin` (the track's UTC start), `summary` (elapsed and moving seconds, distance, average and maximum speed, ascent, descent and the route's `bounds` as `[south, west, north, east]` in degrees), `file` (`file_id`, `byte_size`, `parser_version`), the listed `workouts` witnesses and the readable `sections`. |
| `track_samples`, `track_laps`, `track_events` | Unthinned columns of the stored track: `first_index`, `row_count`, `total_rows`, `next_index`, `time_origin`, `time_unit` (`s`, relative to `time_origin`), `units`, `columns` and an empty `withheld_columns`. Samples carry time, **latitude and longitude** (degrees, the workout route), altitude, speed, heart rate, distance, cadence, power and temperature where recorded. Laps add `start_index` and `end_index` in the samples. Events are pause and resume times. Follow `next_cursor` with the same request; a page holds whole rows, at most 65,536 bytes and 2,000 rows. |
| `manual_entry` | `metric`, fixed-scale `value`, and `unit`, or stored workout times and `exercise_type` (the owner’s activity label), `calories_kcal` and `distance_meters`. Each has a versioned `record.manual` witness. Flag reasons and history stay local. |
| `sample_projection` | `synthetic: true` on every demo group and item. Steps send count; heart and resting rate send bpm and motion context or calculation method; HRV sends rmssd and only Boolean metrics.sample; oxygen, sleep, activity and weight send their normalized measurement fields. Numeric columns use fixed-scale strings. The evidence ID names the sample projection. Device metadata, generator keys and row keys stay local. |
| `plugin_health_fields`, `plugin_metadata` | `plugin_id`, `plugin_channel`, `payload_policy="plugin_health_fields_only"`, source interval, valid IANA zone or null and the protected version witness `record.plugin.<uuid>.<tag>`. A reviewed quantity schema permits a finite numeric `value`, an all-numeric `samples` array, or both, and optional `unit` from `count,bpm,ms,%,kg,cm,m,s,kcal`. Other bodies send null. Only the kind `quantity` and the channels `default`, `delivery` and `export` are sent as stored. Other native labels become keyed codes, `kind-<tag>` or `channel-<tag>`. Use the returned kind for literal discovery and filtering. Settings, credentials, URLs, notes, identifiers beyond the listed fields, imports and deliveries stay local. Chunks and descriptors retain the origin and policy. |
| `json_descriptor` | `payload.record_id` (same as `evidence_id`), `content_sha256`, `total_bytes`, `byte_offset` (zero) and `chunk_cursor`. The digest covers compact, key-sorted UTF-8 JSON with no trailing newline. It is separate from the FIT binary hash, raw version hash and any selection digest. |
| `json_chunk` | The same descriptor fields plus padded `chunk_base64`. `byte_offset` is the starting byte position. `chunk_cursor` points to the first unread byte or is null at EOF. Both outer continuations are null. |
| `archive_protocol`, `error`, `code` | A refused reply carries only these fields. `error` is `archive_page_refused`. Codes are `invalid_query`, `invalid_cursor`, `cursor_query_mismatch`, `stale_cursor`, `archive_record_unavailable`, `inputs_changed_retry`, and `response_budget_exceeded`. A successful empty page still has its scope and filters. |

The receipt counts delivered groups, bodies, descriptors and chunks once each by provider and
representation. Manual entries and approved plugin fields count as health data, and null plugin
payloads count as metadata. The bridge sends these representations to OpenAI during your Umay turn.

Sample rows describe an invented person, so the receipt attributes them by provider before it
collects dates, zones or metadata. Their dates go to `sample_data_dates` and
`sample_metadata_dates`. Their valid source time zones go to `sample_source_timezones` and never
to `source_timezones`, which lists the owner's records only. `counts.metadata_items` stays the
handoff total across origins. `sample_metadata_items` is the invented person's share. The owner's
share is the total minus that share, for each call and for the sum over the turn's calls. Each
emitted inventory group is one metadata item, however many records it describes. These sample
fields appear only on marked calls that returned sample rows. An older receipt without them shows
its available counts and dates and no subtotal. Sample rows alone never show the owner's
health-data notice. An owner's chunk does, even in a call that also carries sample rows. Only
acknowledged handoffs count.

The Apple export filter recognises the stored lowercase path field on an exact FileReference tag.
It matches paths and basenames case-sensitively within that record. A different attribute spelling,
case variant or a reference present only in another record can remain. A filtered record's
evidence ID ends in a protected tag instead of the stored body digest, so an omitted filename
cannot be tested against it without the installation key. The record's internal export key can
be derived from its content. That key stays local.

A current Apple export record is unsafe when its public type or kind would reveal one of its
references, when it has more than 512 original reference occurrences, or when one occurrence is
longer than 640 UTF-8 bytes. Both limits count each original occurrence (route paths and nested
FileReference paths) before deduplication, slash normalization and basename extraction. An
unsafe record makes the whole page that would contain it and every marked inventory that contains
it refuse with `archive_record_unavailable` while the condition remains. No part of that page or
inventory is sent, including a safe group listed before it. 640 bytes is a conservative ceiling
on one reference path, not a measured maximum of real exports. HAE records are not filtered and
have neither limit.

When a quarantined projection has several possible archive owners, all are withheld across
inventory, lists and byte reads. A uniquely attributable direct record remains with
`projection_quarantined=true`. That flag describes the projection's state. It carries no
quarantine reason and makes no claim that the current raw version supplied the normalized value.
Quarantining a Garmin resting-heart-rate projection can withhold both the day's daily summary
and its entire heart-rate record when both are possible inputs.

When many quarantined cells match a request, HealthOS checks ownership inside the database query.
The read can take longer. The same records remain eligible. A uniquely attributable direct record
may carry a quarantined-projection flag. Ambiguous owners are withheld. The number of quarantined
cells alone never refuses a read.

#### Evidence, labels and keys

A protected tag is the lowercase hexadecimal HMAC-SHA-256 of a record version (provider, store,
ID and stored digest) or of one private plugin label. Its key is derived from the UI token
(`APP_UI_TOKEN`) and this database, with separate domains for versions, kinds and channels and
for the native and retained plugin stores. Three values allow different checks:

- The protected witness (`raw.garmin.<id>.<tag>`, `raw.apple.<id>.<tag>`,
  `record.plugin.<uuid>.<tag>`) identifies one stored version. It is identical in the inline item,
  the descriptor, every chunk and `payload.record_id`. It changes when the stored version changes,
  even if the delivered bytes stay equal. A recipient can use it to correlate pages, but cannot
  test a guessed omitted field, filename, account ID or label against it without the key. The
  owner can reproduce it locally from the archived version with the same token and database.
- An opaque label (`kind-<tag>`, `channel-<tag>`) is a stable code for one private plugin kind or
  channel. It names the label without revealing it. Use it exactly as returned.
- `content_sha256` and `total_bytes` cover only the delivered, permitted bytes. They verify
  reassembly and say nothing about omitted content.

The same token and database reproduce the same tags and codes. Changing the UI token starts a new
key epoch: new reads carry new tags and plugin codes, old cursors return `invalid_cursor`, and an
old tag can be verified only with the old token. In tokenless loopback development each process
restart is a new epoch. Missing or invalid key material refuses a read that needs it with
`archive_record_unavailable`. A bounded Google page needs it too, although it carries no tag;
the unmarked `records` action for Google data does not.

A record delivered whole still carries its stored body SHA-256, which covers exactly the
delivered body.

#### Selection evidence

`daily` and the interpretation actions
(`baseline`, `analyze`, `relationship`, `sleep` and the others) use the same key on the way out;
the dashboard, the CSV export, the plugin host and the local derived cache keep the plain values.
A Garmin or Apple contributor ID (`evidence.ids[]`, `record`, `evidence_id`,
`evidence_members[]`, `x_records[]`, `y_records[]`, a session's `overlaps[]`) is the protected witness of its stored
version: when that record's archive page filters it, the two are the same string; a record its
page delivers whole matches by `raw.<provider>.<id>`. Every evidence digest (`evidence.digest`,
`evidence_digest`, `x_evidence_digest`, `y_evidence_digest`, `total_evidence.digest`) is 64
lowercase hex characters of HMAC-SHA-256 over the plain set digest, and every sleep `session_id`
and `main_session_id` is `s.` followed by the same kind of tag over its plain digest. A stream
with more than one contributor names its observation's `record` `evidence.` followed by the
keyed tag of its set, the same tag as that observation's `evidence.digest`. Tag substitution
preserves length. Each sleep choice label is the prefix `sleep.` plus the first 32 hex digits
of HMAC-SHA-256 over ASCII `digest`, NUL, `sleep-choice`, NUL and the local key’s 32 lowercase
hex digits.
HealthOS checks each sleep choice key and sends `sleep.` followed by 32 lowercase hexadecimal
characters from an installation-keyed HMAC. The same choice remains linkable across chats under
the same key. The label alone cannot confirm guessed start and end times. Detailed replies still
show them. Without key material the read is refused.
Every member, `record` and `overlaps[]` value is checked against the list of forms HealthOS produces. That check is a second line: the first is
that every place that builds these values is reviewed, and a test lists them. The known forms
are tried first, in this order: a direct Garmin or Apple member `raw.garmin|apple.<id>.<64 hex>`
(keyed), a Google member `raw.google.<UUID>.<64 hex>`, a projection id, a set record
`evidence.<64 hex>` (keyed), a row UUID, and a Google record id `synthetic:<64 hex>` or
`synthetic:v2s:<64 hex>`, all in lower case. Only a value that is none of these falls back to a
Google name, so a Google name that happens to equal a known form is treated as that form (and
re-keyed where that form is keyed), not passed as written. The fallback takes a name of 1 to 1,024
characters without C0 control characters (U+0000 to U+001F; U+007F and other characters pass), as
Google wrote it, because it is part of the Google body
the archive pages deliver whole; a hollow Google name (`…/dataPoints/`) is stored with `@` and
the record's own time appended and passes the same way. A name is refused when the whole name, in
any letter case, has a shape HealthOS itself generates: 64 hex characters (a digest or tag);
`raw.<word>.<word>.<64 hex>`; `projection.<archive>.<kind>.<UUID>.<64 hex>`;
`record.plugin|manual.<UUID>.<64 hex>`; `reader.` or `declared.<64 hex>`; `evidence.<64 hex>`;
`s.<64 hex>`; `sleep.<32 hex>`; `kind-`, `channel-` or `device-<64 hex>`; `kaynak-<64 or 8 hex>`;
`cihaz-<64 hex>`; `OTHER.<16 hex>`; the FIT forms `fit.<UUID>.<64 hex>`, `fit.` or
`garmin.fit.<64 hex>`, `garmin-fit:file:<64 hex>` and `fit:synthetic:[v2s:]<64 hex>`; and
`synthetic:` ids other than the two accepted forms. Some of these are reservations wider than
what HealthOS builds today: the `raw.` shape takes any archive word and id (for example
`raw.fitbit.1.<64 hex>`), and the upper-case spellings of the known forms are refused rather than
read as them. The case-insensitive match applies to the shapes listed here only: an upper-case
UUID, for example, is none of them and passes as a Google name. Hex of another length, or a HealthOS-looking part inside a longer name (for example
`…/dataPoints/com.example.fit.<32 hex>`), is Google's and passes, so no Google name passes
unchanged in a shape HealthOS generates. A value of any other form is not sent. The whole `daily` or interpretation read then answers the structured refusal
`evidence_form_unsupported` with a fixed `form_category` (one of `not_text`, `empty`,
`bare_digest`, `healthos_shape`, `too_long`, `control_characters`, `digest`, `session_id`,
`input_size`, `sleep_choice`, `summary_kind`, `unclassified`) and the text "Okuma
yapıldı ama sonucu gönderilmedi: bu aralıkta, bu sürümün güvenle gönderemeyeceği biçimde bir
arşiv kaydı var (türü form_category alanında). The read ran but its result was not delivered: an
archive record in this range has a form this version cannot send safely (its kind is in
form_category)." Every read whose reply holds that record answers the same until a release
classifies the form. The local application log records the field path (metric names replaced by
`{metric}`), a description of the form (for example `archive member`) and the action, never the
value or its length; nothing of it goes to Umay. Before upgrading, `healthos umay-readiness`
makes one claim and makes it exactly, at one repeatable, read-only snapshot of the archive held
for the duration of the scan: it counts the live Google record ids, of the types whose ids can
appear as selection records, whose form the selection cannot send, decided by the same classifier
and direct-id bound the signer uses. A row counts as live when some reader of its type counts it
(each type's own single-type eligibility filter), so no row a reader can emit is left out. Garmin
and Apple raw row ids, from which direct members are built, are checked against the same bound
and reported as `direct_id_out_of_range`: every such row counts, even one no reader uses,
regardless of eligibility. It prints the live Google ids checked and accepted, the counts marked
"cannot be sent" per data type and fixed form category, the inactive Google ids (deleted,
quarantined or superseded; not read while inactive, so an inactive id of a refused form is listed
apart as "form not sendable if it becomes live again" and does not change the exit status) and
the raw rows of types never used as record ids, and no value. Exit status 0 holds if and only if no id is marked "cannot be sent" and
none is unreadable, and proves that no selection read can be refused for an id's form. For an id
marked "cannot be sent", a read whose result would include it is refused with
`evidence_form_unsupported`; a record that no read ever includes causes nothing. For those ids,
run the read you care about; if it refuses with `evidence_form_unsupported`, rename or re-import
the record. "Unreadable" means unknown: the form of that id could not be decided, so the command
cannot say whether a read would refuse it, and exit status 1 then does not say that one would.
Other refusals (a missing key, a budget) are not what this command checks. The command does not
say which reads, dates or windows include a record. It only reads (one query over the raw archive
and three counts): it writes nothing, takes no advisory lock and works with a read-only database
role. It checks the archive at that moment; records synced later are not covered. The integer part of `raw.garmin.<id>` and `raw.apple.<id>` is the
archive's own row number, sent in clear: it shows how many records were stored and in which
order, and the same record keeps it across a UI-token change.
Umay receives `derived.days[].result.input_bytes` rounded up to a multiple of 65,536 bytes. Zero
and exact multiples stay unchanged. A recipient who knows the other inputs can still distinguish
guesses of different lengths when they cross a bucket boundary. The local count stays exact. The
rounded value can change which detail fits the 64 KiB reply budget.
Within one key epoch the same set
gives the same tag on every surface, so Umay can tell same from different; it cannot test a
guessed account ID or file name against a tag. That holds for the fields HealthOS builds; a
plugin tool's result is the plugin's own (see Plugin tools below). Google, projection, demo and
manual contributor IDs are unchanged: Google bodies are delivered whole and a projection ID hashes
normalized values Umay may read (a guessed value or time can be checked against such a hash). A Google record's own id (its resource name or a `synthetic:` hash of its delivered
fields) and a normalized row's UUID are unchanged too, except that a name equal to a known form
is read as that form (see above). A `synthetic:v2s:` id hashes the
record's fields and the data source that first stored it. After that source is renamed, the id
stays while the delivered data source shows the new name, so a guessed earlier device or source
name can be tested against the id. This was already so before these changes; it can reveal an
earlier Google device label, not an account, file path or serial number. The interpretation cursor's internal snapshot is keyed as well. An interpretation cursor issued
before this change or under another UI token returns `stale_cursor` once; start the listing
again. Without key material these reads refuse with `archive_record_unavailable` before any data
is read. To match a tag with a plain digest shown by the dashboard explanation or the CSV
evidence column, use the local verifier (`verify_selection_tag`; member IDs:
`check_selection_member`).

Bounded pages send an imported FIT file only under its keyed `file_id`. An extracted
FIT record stores its source package name as `fit.` or `garmin.fit.` followed by an unkeyed hash of
the device's identity: the SHA-256 of the canonical JSON (sorted keys, no spaces, UTF-8) of an object
holding the FIT manufacturer, product and serial number (`null` when absent). Without a serial, the
object also holds the file's FIT creation time, or the SHA-256 of the FIT file when it records none.
That name never leaves as stored: bounded pages, the unmarked `records` action and `devices` send it
only as the keyed `device-<tag>` label (one function for all three). Without key material `records`
withholds it instead of failing (`records` omits the `packageName` member) and `devices` refuses
with `archive_record_unavailable`. A FIT device's `id` and `fingerprints` in `devices` hash a
description that holds the stored name, so they are sent keyed, from the keyed label of
`fingerprint:` and the full source fingerprint (not of the name): each `fingerprints` entry is its
first 12 hex characters, and so is `id`, longer where two devices' first 12 agree; stable within one key epoch (a UI token change starts a new epoch and changes every label); an `id` is the device's smallest keyed fingerprint, so it can change when a form joins or leaves the device, and its length depends on prefix ties. Without key material the unmarked FIT records' receipt path also changes from `records[].payload.dataSource.*.*` to `records[].payload.dataSource.*`, because `packageName` is omitted. The dashboard keeps its ids. A Google or Health Connect device's `id` and `fingerprints` hash its whole stored `dataSource`, including members the reply does not show (such as a package name's per-install suffix), so Umay receives them keyed the same way: 12 hex characters of the keyed label per fingerprint (an `id` longer where two devices' first 12 agree), stable within one key epoch (a UI token change starts a new epoch and changes every label); an `id` is the device's smallest keyed fingerprint, so it can change when a form joins or leaves the device, and its length depends on prefix ties. Keying hides a Google or Health Connect source fingerprint only within `devices` and `coverage` (whose `metrics[].source_regimes[].source` is `kaynak-` and 8 characters of the same keyed label; without key material `coverage` refuses with `archive_record_unavailable`). It is not hidden from Umay as a whole: an unmarked `records` reply sends a Google or Health Connect record's body whole, from which the same fingerprint can be computed (the SHA-256 of its `dataSource`), and a full `daily` reply names the plain source digest (`kaynak-` and the whole fingerprint) in `streams[].source`, beside `source_metadata`. Apple (a hash of the source name it sends), Garmin (a constant) and plugin devices (the plugin's own record id) are sent as they are. Umay's `devices` list is assembled by the dashboard's own code from projected inputs: every source fingerprint and FIT device name is replaced by its keyed form and every other `dataSource` member the reply does not show is dropped before devices are grouped, named, given an id (the smallest keyed fingerprint), merged with plugin reports and ordered, so no choice depends on a hidden value. Every value is admitted only as a nonblank string, in one normalisation step shared with the dashboard (absent, null, blank or non-text values render alike); a host FIT source's package, and any host value that contains a FIT device name (in any case, anywhere in the value), is labelled whole whatever else is known about the source. A link to or from a form with no sighting in any data type, and a link from a form to itself, is ignored, and a premise that needs such a link fails; every other link, owner decision, refutation and premise is carried to the keyed forms as stored. Fingerprints are keyed whole; ids show 12 characters, more where two devices' first 12 agree: all devices that share their first 12 then show one common width, the shortest at which they all differ. The whole read is one database snapshot. Without the installation's evidence key (in production: no UI token, or the key cannot be derived) Umay gets no device list: the `devices` action refuses with `archive_record_unavailable` before any data is read, and the reply, its transfer receipt and the log carry no device name, count or id. The dashboard's own device list is unaffected. When the keyed chains would join two forms the owner decided are distinct into one device, or close a cycle of live links across data types, `devices` refuses with the fixed code `device_chains_inconsistent` instead of naming such a device; the dashboard still shows its own list. When a plugin reader supplies a selected value and its source or provider name is not
one HealthOS knows, the selection names it as `OTHER.` followed by the first 16 hex characters of an
unkeyed SHA-256 over the canonical JSON of the domain, version and name: `["source",1,"<name>"]` or
`["provider",1,"<name>"]`. The source code protects nothing: the same reply also sends the source
name in clear (the dashboard field `days[].sources.<metric>.source`, and for an unknown Google
platform the stream's `source_metadata.platform`), so a plugin reader's or an unknown device's
source name goes to Umay as it is. A plugin's own provider name can go in clear too: in
`days[].sources.<metric>.provider` when an Apple value competes for the same cell, and in a plugin
reader's `devices` entry. Where it is not sent in clear, a guessed provider name can be checked
against the provider code (an open owner decision). A protected tag cannot revoke a digest already sent elsewhere. The database and its diagnostics are inside the installation's trust boundary for data
the database itself stores, such as the stored body digest bound to admit a record; evidence key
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

**How to run it.** HealthOS has no separate command for this; the owner runs the verifier where
HealthOS runs, with the same settings (the UI token is the key material, so an old token verifies
only old tags):

```sh
python - '<witness>' '<policy>' <<'PY'
import asyncio, sys
from app.core.config import get_settings
from app.db.session import SessionLocal, initialize_sessions
from app.services.umay.archive_evidence_verification import check_archive_evidence

async def main(witness, policy):
    settings = get_settings()
    initialize_sessions(settings, SessionLocal)
    async with SessionLocal() as session:
        print(await check_archive_evidence(session, settings, witness, policy=policy))

asyncio.run(main(*sys.argv[1:]))
PY
```

`check_archive_evidence(session, settings, witness, policy=policy)` prints `tag` and `body` apart
(`verify_archive_evidence` returns only their conjunction). Pass the delivered item's
`payload_policy` as the policy: `garmin_account_fields_omitted`, `apple_file_references_omitted`,
`plugin_health_fields_only` or `fit_device_names_keyed`. A FIT file descriptor carries no
`payload_policy`: pass `fit_file` for both its `payload.file_id` and its `evidence_id`. A FIT
workout without a device name carries none either: pass `fit_device_names_keyed`.

Inventory has no date filter. Source records cover 1–31 civil days through today in the query
zone. Timed records use interval overlap with the requested local midnights. Garmin's valid native
calendar keys match the same civil dates in every zone. Its activities use GMT starts and valid
later GMT ends or a usable duration. In source pages timed entries precede civil-day entries.
Apple uses stored starts and ends. Ingestion settings and selection do not restrict archive reads.

A case-sensitive native name can have 1–128 characters. Exact matches are combined with compatible
direct and sample candidates for `steps`, `sleep`, `daily-resting-heart-rate`,
`daily-heart-rate-variability` and `daily-oxygen-saturation`. The listing returns the native
names. Use `type_match="native"` with `data_type` for literal-only matching. Explicit Google
and FIT requests always match literally and reject the override. An unknown type can match a
stored raw-only type. Limit is a strict integer from 1 to 200 (default 100), offset is 0–1,000,000
(default 0), and a cursor is at most 2,048 ASCII characters. Omit offset when supplying a cursor.
Scope is at most 2,048 serialized bytes. Each UTF-8 reply is at most 65,536 bytes including
continuations and scope. The escaped bridge frame is under 8 MiB.

The tool validates the request before opening a session, then checks cursor authentication and
structure, query identity, applicable archive revision, scope size and actual cursor position or
body availability. It checks the packed response and escaped frame last.

Start with `{"action":"inventory","archive_protocol":"bounded/1"}`. If it lists
`("fit","garmin-fit-file")`, use
`{"action":"records","archive_protocol":"bounded/1","provider":"fit","data_type":"garmin-fit-file","date_basis":"undated"}`
for file descriptors. For a dated list, for example use
`{"action":"records","archive_protocol":"bounded/1","start_date":"2020-03-01","end_date":"2020-03-03","limit":1}`.
For a Connect civil-day example, add `"provider":"garmin","data_type":"steps"` to that dated
request. A day-total entry can have `"source_day":"2020-03-01","start":null,"end":null` with
a zero in its native body. For an Apple example, add `"provider":"apple"` to the dated request.
If an export workout returns a descriptor with `payload_policy="apple_file_references_omitted"`,
repeat the same filters using its `payload.chunk_cursor` and verify the digest of the filtered
bytes after reassembly. Its `evidence_id` ends in a protected tag: use it to match the chunks to
the record, not to check content. For plugin records,
`{"action":"inventory","archive_protocol":"bounded/1","provider":"plugin"}` can return a group
whose `data_type` is `kind-` followed by 64 hexadecimal digits. Send that exact code as
`data_type` with `"provider":"plugin"` to list its records.

#### Aktarım alanları (Türkçe)

Apple dışa aktarımındaki dosya ve rota adları yerelde kalır. İzinli JSON
`payload_policy="apple_file_references_omitted"` ile işaretlenir. Bu işaret satırda ve
büyük kayıt parçalarında görünür. Aktarım özeti yalnız gönderilen baytları doğrular. Dayanak
kimliği saklanan ham sürüme aittir. Filtrelenmiş Garmin ve Apple kayıtlarında ve her eklenti
kaydında dayanak kimliğinin son parçası, saklanan özet değil, kuruluma özgü anahtarla üretilen
korumalı bir etikettir (HMAC-SHA-256). Anahtar arayüz erişim anahtarından (`APP_UI_TOKEN`) ve bu
veritabanından türetilir. Alıcı bu etiketle aynı kaydın sayfalarını eşleştirebilir. Anahtar
olmadan çıkarılan bir dosya adını, hesap kimliğini ya da etiketi tahmin edip sınayamaz. Sen aynı
anahtarla etiketi yerelde yeniden üretebilirsin. Eklentinin özel tür ve kanal adları da
`kind-<etiket>` ve `channel-<etiket>` kodlarıyla gönderilir. Erişim anahtarı değişince yeni
etiketler ve kodlar üretilir, eski imleçler `invalid_cursor` döndürür. Tam gönderilen kayıtlar
bu korumanın dışındadır; gövdeleri zaten gönderilir. `daily` ve yorum eylemlerinin seçim
dayanakları da Umay'a aynı anahtarla gider: Garmin ve Apple katkı kimlikleri saklı sürümün
korumalı tanığıdır, her dayanak özeti ve her uyku oturum kimliği aynı uzunlukta anahtarlı bir
etikettir. Birden çok katkısı olan bir akışın `record` alanı da `evidence.` ve kümenin
anahtarlı etiketidir. Aynı küme aynı etiketi verir, tahmin sınanamaz.
HealthOS her uyku seçim anahtarının biçimini denetler. Umay’a `sleep.` önekinden sonra kuruluma
özgü anahtarla hesaplanan HMAC’in ilk 32 onaltılık basamağını küçük harflerle gönderir. Aynı
anahtar kullanıldıkça aynı seçim farklı sohbetlerde eşleştirilebilir. Etiket tek başına tahmin
edilen başlangıç ve bitiş saatlerini doğrulamaz. Ayrıntılı yanıtlar bu saatleri gösterir. Anahtar
yoksa okuma reddedilir.
Üretilen biçimler listesinde olmayan bir değer (oturumların `overlaps[]` girdileri dahil) gönderilmez: okumanın
tamamı `evidence_form_unsupported` koduyla, sabit bir `form_category` ile ve "Okuma yapıldı ama
sonucu gönderilmedi: bu aralıkta, bu sürümün güvenle gönderemeyeceği biçimde bir arşiv kaydı var
(türü form_category alanında)." metniyle reddedilir; yerel uygulama günlüğüne değer ve uzunluğu
değil, yalnız alanın yolu (metrik adları yerine `{metric}`), biçimin tanımı ve eylem yazılır.
Bir ad yalnız adın tamamı, harf büyüklüğü fark etmeksizin, HealthOS'un kendi ürettiği ve burada
sayılan biçimlerden birindeyse reddedilir (büyük harfli bir UUID bunlardan biri değildir ve geçer) (64 onaltılık karakter, `raw.`, `projection.`, `record.`, `reader.`/`declared.`,
`evidence.`, `s.`, `sleep.<32>`, `kind-`/`channel-`/`device-`, `kaynak-<64 ya da 8>`,
`cihaz-<64>`, `OTHER.<16>`, FIT adları ve kabul edilen iki biçim dışındaki `synthetic:`
kimlikleri; bunların bir kısmı bugün üretilenden geniş ayırmalardır, örneğin `raw.fitbit.1.<64>`;
ayrıntısı İngilizce bölümde). Bilinen biçimler önce denenir: bunlardan birine eşit bir Google adı
o biçim sayılır (anahtarlıysa yeniden anahtarlanır), olduğu gibi geçmez. Geri kalan ad 1-1024
karakter ve C0 denetim karakteri (U+0000-U+001F) içermiyorsa Google adı olarak geçer (U+007F
geçer); içi boş bir Google adı
(`…/dataPoints/`) `@` ve kaydın kendi zamanı eklenerek saklanır ve aynı yoldan geçer. Başka uzunlukta onaltılık bir ad ya da daha uzun bir adın içindeki HealthOS'a benzeyen bir
parça Google'ındır ve geçer. Yükseltmeden önce `healthos umay-readiness` tek bir
iddiada bulunur ve onu, tarama süresince tutulan tek bir tekrarlanabilir, salt okunur anlık
görüntüde tam olarak söyler: seçim kaydı olarak görünebilen türlerin, biçimini seçimin gönderemediği
etkin Google kayıt kimliklerini, imzalayıcının kullandığı sınıflandırıcı ve sayı sınırıyla sayar. Bir satır, türünün bir okuyucusu onu sayıyorsa etkindir (türün kendi tek tür uygunluk
süzgeci). Doğrudan üyelerin yapıldığı Garmin ve Apple ham satır kimlikleri aynı sınırla denetlenir
ve `direct_id_out_of_range` diye bildirilir: böyle her satır, hiçbir okuyucunun kullanmadığı
bile, uygunluktan bağımsız sayılır. Çıkış durumu 0, ancak hiçbir kimlik "gönderilemez"
diye işaretli ve hiçbiri okunamadı değilse verilir ve hiçbir seçim okumasının bir kimliğin biçimi
yüzünden reddedilemeyeceğini kanıtlar. "Gönderilemez" diye işaretli bir kimliği içerecek bir
okuma `evidence_form_unsupported` ile reddedilir; hiçbir okumanın içermediği bir kayıt bir şeye yol
açmaz. Bu kimlikler için önemsediğin okumayı çalıştır; `evidence_form_unsupported` ile reddederse
kaydı yeniden adlandır ya da yeniden içe aktar. "Okunamadı" bilinmiyor demektir: biçim
belirlenemedi; komut bir okumanın onu reddedip reddetmeyeceğini söyleyemez, çıkış durumu 1 de o
zaman reddedileceğini söylemez. Başka retler (eksik anahtar, bütçe) bu komutun denetlediği şey
değildir. Komut hangi okumaların, tarihlerin ya da aralıkların bir kaydı içerdiğini söylemez ve
yalnız okur: hiçbir şey yazmaz, danışma kilidi almaz, salt okunur bir veritabanı rolüyle çalışır. Etkin olmayan Google kimlikleri (etkin değilken okunmaz;
biçimi uygunsuz olanlar "yeniden etkinleşirse biçimi gönderilemez" diye ayrı listelenir ve çıkış
durumunu değiştirmez) ve kayıt kimliği olarak hiç kullanılmayan türlerin ham satırları ayrı
bildirilir; o anki arşivi denetler. `synthetic:v2s:` kimliği kaydı ilk
saklayan veri kaynağını da özetler; kaynak yeniden adlandırılınca tahmin edilen eski cihaz adı
bu kimlikle sınanabilir (önceden de böyleydi; hesap, dosya yolu ya da seri numarası değil, eski
bir Google cihaz adı).
Umay’a gönderilen `derived.days[].result.input_bytes` değeri 65.536 baytın katına yukarı
yuvarlanır. Sıfır ve tam katlar değişmez. Diğer girdileri bilen bir alıcı, farklı uzunluktaki
tahminleri farklı aralıklara düştüklerinde hâlâ ayırt edebilir. Yerel sayım kesinliğini korur.
Yuvarlama, 64 KiB yanıt sınırına hangi ayrıntıların sığacağını değiştirebilir.
Bu güvenceler HealthOS'un kurduğu alanlar
içindir; eklenti aracının sonucu için Etkin eklenti araçları bölümüne bak. Pano, CSV ve yerel önbellek düz değerleri korur; eşleştirmeyi yerel doğrulayıcı
yapar. Yorum imleci de anahtarlıdır: bu
değişiklikten önce ya da başka bir erişim anahtarıyla verilmiş imleç bir kez `stale_cursor`
döndürür. Sınırlı sayfalar içe aktarılan
FIT dosyasını yalnız anahtarlı `file_id` ile gönderir (`fit.<ham kimlik>.<etiket>`, SHA-256 parmak izi
gönderilmez) ve dosyadan çıkarılan kaydın cihaz adını anahtarlı `device-<etiket>` koduyla değiştirir
(`payload_policy="fit_device_names_keyed"`). İşaretsiz `records` ve `devices` de FIT cihazından
türetilen kaynak paket adını yalnız bu kodla gönderir; anahtar malzemesi yoksa `records` okuması başarısız
olmaz, ad bırakılır (`records` `packageName` üyesini göndermez); `devices` ise
`archive_record_unavailable` ile reddedilir ve hiçbir cihaz bilgisi göndermez.
HealthOS'un tanımadığı eklenti okuyucusu kaynak ve sağlayıcı adlarının `OTHER.` kodu anahtarsız
özettir. Kaynak kodu bir koruma değildir: aynı yanıt kaynak adını açıkça da gönderir (pano alanı
`days[].sources.<metrik>.source`, tanınmayan Google platformu için akışın
`source_metadata.platform` alanı). Eklentinin kendi sağlayıcı adı da açıkça gidebilir: aynı hücre
için bir Apple değeri yarıştığında `days[].sources.<metrik>.provider` alanında ve eklenti
okuyucusunun `devices` girdisinde. Açıkça gönderilmediği yerde tahmin edilen bir sağlayıcı adı
sağlayıcı koduyla sınanabilir (açık bir sahip kararı). FIT cihazının `devices` içindeki `id` ve
`fingerprints` alanları saklı adı kapsayan bir özet olduğundan anahtarlı gider: adın değil,
`fingerprint:` ile kaynak parmak izinin tamamının anahtarlı kodundan; `fingerprints` içindeki her değer
bu kodun ilk 12 onaltılık karakteridir, `id` de öyle, iki cihazın ilk 12 karakteri aynıysa daha uzun;
bir anahtar döneminde aynı kalır (arayüz erişim anahtarı değişince yeni dönem başlar ve her kod değişir); `id` cihazın en küçük anahtarlı parmak izidir, bu yüzden cihaza bir biçim katılınca ya da ayrılınca değişebilir, uzunluğu da ön ek çakışmalarına bağlıdır. Anahtar malzemesi yoksa işaretsiz FIT kayıtlarının fiş yolu da `records[].payload.dataSource.*.*` yerine `records[].payload.dataSource.*` olur, çünkü `packageName` gönderilmez. Pano kimliklerini korur. Google ya da Health Connect cihazının `id` ve `fingerprints` alanları saklı `dataSource` nesnesinin, yanıtta görünmeyen üyeleri (paket adının kuruluma özgü eki gibi) de dahil, özetidir; bu yüzden Umay'a onlar da aynı biçimde gider: parmak izi başına anahtarlı kodun 12 onaltılık karakteri (iki cihazın ilk 12 karakteri aynıysa `id` daha uzun), bir anahtar döneminde aynı kalır (arayüz erişim anahtarı değişince yeni dönem başlar ve her kod değişir); `id` cihazın en küçük anahtarlı parmak izidir, bu yüzden cihaza bir biçim katılınca ya da ayrılınca değişebilir, uzunluğu da ön ek çakışmalarına bağlıdır. Anahtarlama bir Google ya da Health Connect kaynak parmak izini yalnız `devices` ve `coverage` okumalarında gizler (`coverage` içinde `metrics[].source_regimes[].source`, `kaynak-` ve aynı anahtarlı kodun 8 karakteridir; anahtar malzemesi yoksa `coverage` `archive_record_unavailable` ile reddedilir). Umay'dan bütünüyle gizli değildir: işaretsiz `records` yanıtı Google ya da Health Connect kaydının gövdesini bütün gönderir, aynı parmak izi bundan hesaplanabilir (`dataSource` nesnesinin SHA-256 özeti); tam `daily` yanıtı da düz kaynak özetini (`kaynak-` ve parmak izinin tamamı) `streams[].source` alanında, `source_metadata` yanında gönderir. Apple (gönderdiği kaynak adının özeti), Garmin (sabit) ve eklenti cihazları (eklentinin kendi kayıt kimliği) olduğu gibi gider. `OTHER.` kodu, alanı, sürümü ve adı tutan kanonik JSON dizisinin (sıralı anahtarlar,
boşluksuz, UTF-8; `["source",1,"<ad>"]` ya da `["provider",1,"<ad>"]`) SHA-256 özetinin ilk 16
onaltılık karakteridir. Paket adı `fit.` ya da `garmin.fit.` ve ardından FIT üreticisinin, ürününün
ve seri numarasının (yoksa `null`) bulunduğu nesnenin kanonik JSON'unun SHA-256 özetidir; seri
numarası yoksa nesne dosyanın FIT oluşturma zamanını, o da yoksa FIT dosyasının SHA-256 özetini de
tutar. Veritabanı ve tanılama çıktıları, veritabanının kendi sakladığı veriler için kurulumun güven
sınırı içindedir (kabul için bağlanan saklı gövde özeti de böyledir). Dayanak
anahtarı malzemesi veritabanına gönderilmez.

**Yerel doğrulama ve sınırları.** Teslim edilen bir dayanağı yerelde denetlemek iki sonucu ayrı
bildirir: etiketin saklı sürümü doğrulayıp doğrulamadığı ve saklı gövdenin o sürümün özetini hâlâ
üretip üretmediği. Doğrulama yalnız ikisi birlikteyken geçer. Gövde denetimi saklı JSON metnini
okur: kesirli ya da üslü bir sayının ondalık değeri, yazanın yazdığı çift duyarlıklı değerinkiyle
tam aynı olmalı, tamsayılar tam olarak karşılaştırılır ve hiçbir nesne bir üyeyi tekrarlamamalıdır.
Okuma ise eski eklenti tablolarından devralınan (retained) bir gövdeyi çözülmüş değeriyle kanıtlar
(kesirli ya da üslü sayılar çift duyarlıklı değere çevrilir, tamsayılar tam olarak kalır,
tekrarlanan üyenin sonuncusu geçerlidir). İkisi de aynı değeri teslim eder ya da onaylar;
düzenlenmiş bir sayı hiçbir zaman başka bir sayı olarak sunulmaz. Ama normal okunan devralınan bir
gövde, saklı yazımı yazanınki değilse (aynı çift duyarlıklı değere yuvarlanan farklı bir ondalık
değer ya da tekrarlanan bir üye) doğrulamada gövde uyuşmazlığı bildirir. Metin çözücünün hiç
okuyamadığı bir gövde (çok derin iç içelik, 4.300 basamaktan uzun bir tamsayı) doğru etiketle
birlikte gövde uyuşmazlığı bildirir. Dönen bir eklenti kaydını kabul etmek o kaydın kendi saklı
sürümlerini sıralar; bu tek sorgunun veritabanı işi, sana gelen bir kaydın eski sürümleriyle büyür.
Aynısı, bütçesi dolduğu için bir sayfanın deneyip döndürmediği ilk kayıt ve kaydını yeniden
sıralayan her parça okuması için de geçerlidir. Bu sıralama işi istenen türe ya da okumanın ne
döndürdüğü ne de denediği kayıtların sürümlerine bağlı değildir. Devralınan gövdeleri kanıtlamak ise
bu sınırın dışında kalan ortak bir iştir: her böyle sorgu yalnız o kaydın sürümlerini değil,
devralınan bütün kayıtları da özetler; bu iş devralınan arşivle büyür.

**Nasıl çalıştırılır.** HealthOS'ta bunun için ayrı bir komut yoktur; doğrulayıcıyı HealthOS'un
çalıştığı yerde, aynı ayarlarla (anahtar malzemesi arayüz erişim anahtarıdır; eski anahtar yalnız
eski etiketleri doğrular) sen çalıştırırsın:

```sh
python - '<witness>' '<policy>' <<'PY'
import asyncio, sys
from app.core.config import get_settings
from app.db.session import SessionLocal, initialize_sessions
from app.services.umay.archive_evidence_verification import check_archive_evidence

async def main(witness, policy):
    settings = get_settings()
    initialize_sessions(settings, SessionLocal)
    async with SessionLocal() as session:
        print(await check_archive_evidence(session, settings, witness, policy=policy))

asyncio.run(main(*sys.argv[1:]))
PY
```

`check_archive_evidence(session, settings, witness, policy=policy)` etiket (`tag`) ve gövde
(`body`) sonucunu ayrı yazar (`verify_archive_evidence` yalnız ikisinin birlikte geçip geçmediğini
döndürür). Politika olarak teslim edilen öğenin `payload_policy` değerini ver:
`garmin_account_fields_omitted`, `apple_file_references_omitted`, `plugin_health_fields_only` ya da
`fit_device_names_keyed`. FIT dosyası tanımı `payload_policy` taşımaz: hem `payload.file_id` hem
`evidence_id` için `fit_file` ver. Cihaz adı olmayan FIT antrenman kaydı da politika taşımaz: onun
için `fit_device_names_keyed` ver.

Bir Apple dışa aktarım kaydında 512'den fazla özgün dosya başvurusu varsa, bir başvuru 640 UTF-8
baytından uzunsa ya da türü veya çeşidi bir başvuruyu açığa vuruyorsa, o kaydı içeren sayfanın
ve envanterin tamamı `archive_record_unavailable` ile reddedilir. Sayfanın hiçbir parçası
gönderilmez.

İstekle eşleşen karantina hücresi çoksa HealthOS sahipliği veritabanı sorgusunda denetler. Okuma
daha uzun sürebilir. Okunabilecek kayıtlar aynı kalır. Tek bir doğrudan kayda bağlanabilen
izdüşümün karantina işareti gösterilebilir. Sahiplik belirsizse olası sahiplerin kayıtları
verilmez. Yalnızca karantinadaki hücre sayısı yüzünden okuma reddedilmez.

**Antrenman izleri ve rotalar.** Umay açıkken içe aktarılan bir FIT dosyasının izi, dosyanın
`file_id`'si ya da FIT antrenman kaydının `evidence_id`'si (`workout_id`) ve bir bölümle
(`section`: `track_summary`, `samples`, `laps`, `events`) okunabilir. Özet; süreleri, mesafeyi,
hızları, tırmanış ve inişi, örnek sayısını, dosya boyutunu ve rotanın sınır kutusunu (`bounds`)
gönderir. Örnek sayfaları seyreltilmemiş sütunlardır: zaman, **enlem ve boylam (GPS rotası)**,
yükseklik, hız, nabız, mesafe, ritim, güç ve sıcaklık. Tur ve duraklat/sürdür sayfaları da
gönderilebilir. Yani antrenman rotan bu okumalarla OpenAI'ye gidebilir; rota için ayrı bir kapatma
ayarı yoktur, yalnız Umay'ı bütünüyle kapatabilirsin. Dosyanın kendisi (ikili baytlar) gönderilmez.
Dosyanın zaman aralığına denk gelen karantinadaki bir FIT antrenman ya da nabız kaydı varsa, ya da
dosyaya bağlı bir antrenman (zamanı ne olursa olsun) karantinadaysa veya artık çözülemiyorsa iz hiç
gönderilmez (`withheld_quarantine_overlap`). Antrenman, hazır paketi olan en yeni listelenmiş
yüklemeyi kullanır. Fiş, gönderilen iz satırlarını (`track_rows`) ve
konum taşıyan satırları (`location_rows`) sayar ve konum gittiyse "Konum (GPS rotası) gönderildi"
der; değerleri, etiketleri ve imleçleri yazmaz.

Örnek kayıtlar kurgusal bir kişiye aittir ve her öğede `synthetic: true` taşır.
Aktarım fişi örnek veri ile kayıt bilgisi tarihlerini ayrı gösterir. Örnek kayıtların saat
dilimleri `sample_source_timezones` alanına yazılır, senin `source_timezones` listene girmez.
`counts.metadata_items` tüm kaynakların aktarım toplamıdır. `sample_metadata_items` kurgusal
kişinin payıdır, senin payın toplamdan bu payın çıkarılmasıyla bulunur. Fiş bu üç sayıyı ayrı
etiketlerle gösterir. Bu alanları taşımayan eski fişlerde ara toplam gösterilmez. Elle girilen ölçümün
türü, sabit ondalıklı değeri ve birimi veya antrenmanın saatleri, etkinlik etiketi,
kalorisi ve mesafesi gönderilir. Eklenti kaydında yalnız onaylı sayısal sağlık alanları,
izinli birim ve güvenli kayıt bilgileri gönderilir. Ayarlar, anahtarlar, adresler,
notlar ve alım gövdeleri yerelde kalır.

#### Archive continuation

Repeat its filters with the outer `next_cursor` as `cursor` to continue the list, even if an
item's bytes have yet to be read. Use that item's `payload.chunk_cursor` as `cursor` with the
same filters to read the item instead. `limit` may change and has no effect on a byte slice.
Each slice carries at most 24,576 decoded bytes. Join the decoded base64 pieces as bytes, verify
the length and SHA-256, then decode UTF-8 and parse JSON. The list and byte walk each end at
their own null cursor. Restart if the input population changed. Archive cursors are sealed
with a key derived from the UI token and survive process restarts with that same token,
while changing the token requires a fresh listing and an unauthenticatable cursor returns
`invalid_cursor`.
In tokenless loopback development, a process restart requires a fresh listing.

All returned fields, including reversible slices, go to OpenAI during the owner's turn. The
local receipt counts each emitted object in `by_provider` and `by_representation` (`inventory`,
`raw`, `filtered_json`, `fit_file`, `json_descriptor`, `json_chunk`, `track_summary`,
`track_samples`, `track_laps`, `track_events`), the complete inner `response_bytes` and decoded
`chunk_bytes`. Only complete native bodies count as raw records. A call that delivered a track
section also counts `track_rows` (rows on its samples, laps or events page) and `location_rows`
(sample rows that carried a coordinate, plus one for a summary with route bounds); the browser
then shows "Location (GPS route) sent". Calls without a section keep their earlier keys.

Track sections send the workout route: with Umay on, the latitude and longitude of every sample
the model reads go to OpenAI, as do the route's bounds in the summary. There is no separate route
switch; turning Umay off is the only way to keep routes local. A track section follows its own
`next_cursor` like a list; the cursor binds the file, section, package method, content and row
position, and a changed track, membership or quarantine overlap returns `stale_cursor`.
Inventory and both kinds of descriptor are metadata. A filtered body or chunk counts once in
its representation. Repeats count again. The unique record total is null.
The receipt shows requested civil bounds or null, observed data and metadata dates separately,
valid source time zones of the owner's records (sample zones separately), actual scope and fixed
field paths. Arbitrary JSON names use wildcards.
A refusal counts zero items, and failed sends do not enter delivered counts. Receipts omit
values, IDs, hashes, cursors and base64. Only numeric aggregates enter the operational log.

## Daily selection fields sent to OpenAI

The `*` in these paths stands for a daily metric key.

| Field | Meaning |
| --- | --- |
| `days[].selection` | Selection summaries for the day, when included. |
| `days[].selection.*` | Selection summary for one metric. |
| `days[].selection.*.selected` | Winning source and provider, or null. |
| `days[].selection.*.selected.source` | Winning source code. |
| `days[].selection.*.selected.provider` | Winning provider code. |
| `days[].selection.*.value` | Value or null when unavailable. |
| `days[].selection.*.unit` | Measurement unit. |
| `days[].selection.*.definition` | Measurement definition, or null when unknown. |
| `days[].selection.*.method_version` | Selection method, when available. |
| `days[].selection.*.missing_reason` | Reason a value or its core evidence is unavailable, or null. |
| `days[].selection.*.evidence` | Evidence summary, or null when unavailable. |
| `days[].selection.*.evidence.digest` | Keyed tag of the evidence members' digest. |
| `days[].selection.*.evidence.count` | Number of evidence members. |
| `days[].selection.*.selection_key` | Key identifying the core archives and precedence used. |

## Daily derived fields sent to OpenAI

| Field | Meaning |
| --- | --- |
| `derived.days[].result.input_bytes` | Day's input size rounded up to a 65,536-byte multiple. |
| `derived.days[].result.sleep.main_session_key` | Installation-keyed label for the main interval, or null. |
| `derived.days[].result.sleep.sessions[].key` | Installation-keyed label for an interval in full detail. |

## Interpretation selection fields sent to OpenAI

`baseline`, `analyze` and `relationship` keep their usual summaries by default. The added
selection describes dashboard winners within the requested period. A cell carries a reason
when a live plugin winner, a timeout from a reader that could win, a scoped input budget refusal
or unavailable evidence prevents the
cache from reproducing it. Each cell
counts as one derived summary. Selection fields share the interpretation page's 64 KiB
budget. In a full page, `omitted_for_budget` asks for a narrower query or smaller page.
A page with no room for that marker omits the field.

| Field | Meaning |
| --- | --- |
| `selected_interpretation` | Selection in the default result, or unavailable cells in a selected-basis result. |
| `selected_interpretation.selection_key` | Key identifying policy and core archive order. |
| `selected_interpretation.state` | Complete or omitted for budget. |
| `selected_interpretation.cells` | Selected cells in the requested date range. |
| `selected_interpretation.cells[].date` | Measurement's civil day. |
| `selected_interpretation.cells[].metric` | Core daily metric. |
| `selected_interpretation.cells[].selected` | Winning source and provider. |
| `selected_interpretation.cells[].selected.source` | Winning source code. |
| `selected_interpretation.cells[].selected.provider` | Winning provider code. |
| `selected_interpretation.cells[].value` | Selected measurement value. |
| `selected_interpretation.cells[].definition` | Measurement definition or null. |
| `selected_interpretation.cells[].evidence_digest` | Keyed tag of the full selected evidence set's digest. |
| `selected_interpretation.cells[].evidence_count` | Count of selected evidence members. |
| `selected_interpretation.cells[].missing_reason` | `plugin_reader_not_cached`, `input_budget_exceeded` or `selected_evidence_unavailable` when a winner cannot be reproduced. |
| `selected_interpretation.provider_scope` | Scope of the cached selection. |
| `selected_interpretation.provider_scope.version` | Provider scope schema version. |
| `selected_interpretation.provider_scope.parts` | Read surfaces covered by this scope. |
| `selected_interpretation.provider_scope.parts[].surface` | Dashboard selection in interpretations. |
| `selected_interpretation.provider_scope.parts[].included` | Provider codes read. |
| `selected_interpretation.provider_scope.parts[].excluded` | Providers excluded from this surface. |
| `selected_interpretation.provider_scope.parts[].excluded[].provider` | Excluded provider code. |
| `selected_interpretation.provider_scope.parts[].excluded[].reason` | Exclusion reason code. |

With `basis=selected`, baseline and analyze qualify the entire lookback. Statistics use runs
of the same selected source and definition. A run ends when a different source or method is
selected, a plugin wins, or the day's selection cannot be established. An established empty
day leaves the run open. If the evaluated day or its lookback contains a refusal of an input that could win, an unavailable
reader that could win, or unreproducible selected evidence, the result reports the evaluated
date, metric and most recent reason without a number. Relationships qualify the requested
window and report each unavailable day for its own cell. With `basis=streams`, the archive's
provider streams stay separate. Both
explicit bases can send the basis, selection key, summary providers, contributor references
and evidence digests for the evaluated day or each side of a relationship pair. The read
limits are 90 requested days (180 for relationships), up to 90 prior baseline days,
50,000 input rows, 16 MiB of inputs and 64 KiB per response. Resume with `next_cursor`
and the same filters. If cached references cannot verify a selected cell's digest, its
measurement is unavailable with reason `selected_evidence_unavailable`. Selected reads omit
these days from statistics and relationship pairs and can send the affected dates, metrics and
reasons. Live plugin reader values stay outside the scientific cache.

## Explicit relationship fields sent to OpenAI

| Field | Meaning |
| --- | --- |
| `summaries[].other_provider` | Provider of the second series in the relationship. |
| `summaries[].pairs[].x_evidence_digest` | Keyed tag of the first observation's contributor digest. |
| `summaries[].pairs[].y_evidence_digest` | Keyed tag of the second observation's contributor digest. |

## Selected sleep sent to OpenAI

The default `sleep` action sends Google stream timelines. An explicit `action=sleep` with
`basis=selected` sends the following fields to OpenAI during the owner's Umay turn. Use
`sleep_seconds` or omit the metric. Source and definition filters apply after qualification.

| Field | Meaning |
| --- | --- |
| `timezone`, `selection_key`, `provider_scope` | Civil zone, core selection key, numeric archive scope and separate plugin qualification scope. |
| `summaries[].date`, `kind`, `state` | Local wake date and outcome. `empty` has no measurement. `listed` can have no automatic main. `daily_total_only` has no intervals. `over_limit` reports the 256-interval limit and withholds the interval list. |
| `summaries[].sessions_state` | An empty day sends `none`. |
| `summaries[].session_limit` | A day over the interval ceiling sends the limit, `256`. |
| `summaries[].reason` | A displaced or uncertain day carries its date and reason, with no sleep values or witnesses. Reasons include `plugin_reader_not_cached`, `input_budget_exceeded`, and `selected_evidence_unavailable`. |
| `summaries[].source`, `provider`, `definition`, `method_version` | Qualified daily source, channel, definition and method. |
| `summaries[].total_seconds`, `total_evidence` | Wake-day total and its own trace. |
| `summaries[].asleep_seconds`, `main_session_id`, `main_by`, `choice_stale` | The main interval's nullable asleep estimate, identity and effective choice. Choice events and their IDs stay local. |
| `summaries[].main_session_key` | Installation-keyed label for the main interval, or null. |
| `summaries[].sessions[].session_key` | Installation-keyed label for a listed interval. |
| `summaries[].sessions[]` | Evidence-bound session ID, original UTC start and end, source/provider, role, method, assumptions and nullable asleep estimate. Timed stage intervals are included when tied to the exact witness. |
| `total_evidence`, `sessions[].evidence` | Up to 64 displayed IDs, full-set count and keyed digest tag, and completeness. |

The request window is at most 90 days. A page holds up to 200 wake days when they fit the 64 KiB
reply budget, detailed nights usually fit about 10 to 15 per page, and the typed refusal
`response_budget_exceeded` means to ask for a smaller page. Each day lists at most 256 intervals.
The 50,000-row and 16 MiB input limits cover the whole request.
The receipt counts delivered measured days as summaries, delivered intervals as observations
and distinct displayed evidence IDs as metadata once per page. Empty and value-free day entries
are metadata. Receipts show fixed field paths, date bounds, counts and scope with no witness
values, choice history, or stage labels.

## Context journal fields sent to OpenAI

| Field | Meaning |
| --- | --- |
| `timezone` | Query time zone used to interpret the requested dates. |
| `start_date` | First requested civil date, inclusive. |
| `end_date` | Last requested civil date, inclusive. |
| `entries` | Page of current self-reported statements, up to 200. |
| `entries[].kind` | Caffeine, meal, alcohol, medication, restedness or illness. |
| `entries[].answer` | A reported value, explicit absence (`absent`), or explicit uncertainty (`unknown`). A missing statement produces no row. |
| `entries[].event_at` | UTC time of a point event, or null. |
| `entries[].window_start` | Original UTC start of a statement interval, or null. |
| `entries[].window_end` | Original UTC end of a statement interval, or null if open or inapplicable. |
| `entries[].score` | Owner-reported restedness rating from 1 to 5, or null. |
| `entries[].label` | Owner-typed medication label name, normalized to at most 40 characters, or null. |
| `entries[].precision` | Exact or approximate event time, or null. |
| `entries[].entry_timezone` | IANA time zone recorded with the statement. |
| `entries[].utc_offset_minutes` | UTC offset in minutes at the statement's time anchor in the recorded zone. |
| `entries[].entered_at` | UTC time this version of the statement was recorded. |
| `entries[].corrected` | Whether the current statement replaces an earlier record. |
| `next_offset` | Offset of the next page, or null. |
| `note` | Fixed explanation of journal semantics and medication handling. |
| `provider_scope` | Description of the archive sources read. |
| `provider_scope.version` | Provider-scope schema version. |
| `provider_scope.parts` | Parts of the response with their own read scope. |
| `provider_scope.parts[].surface` | Read surface described by this part. |
| `provider_scope.parts[].included` | Included providers, here the manual archive. |
| `provider_scope.parts[].excluded` | Exclusions for this part. |
| `provider_scope.parts[].excluded[].provider` | Provider excluded from this read. |
| `provider_scope.parts[].excluded[].reason` | Reason the provider was excluded. |

The 31-day limit applies to the search window. Original interval endpoints and recording
times can fall outside it. The action omits superseded and withdrawn statements, withdrawal
markers, entry and label IDs, and chain links. Label names are the only owner-defined text in
the result. Corrections and withdrawals affect future reads. Data already sent may remain in
the ongoing conversation.

**Plugin tools** ([Turkish](PRIVACY.tr.md#etkin-eklenti-araçları))

Enabled plugin tool descriptions enter the thread catalogue sent to OpenAI. With the optional
Umay bridge connected, a read tool can run during a turn you start without confirmation for
each call. Its serialized result goes to OpenAI and can include selected health data and exact
intervals or labels from an approved external source, up to 64 KiB per call. OpenAI's terms govern
its retention. When used, the approved source receives at most one bounded HTTPS GET per tool call,
including any query values supplied by the plugin (for example, a date range). The source
receives these values when the GET is made, even if the tool result is later refused. The host
adds the source credential to that GET and excludes it from the tool context and result.
A read tool still receives plain evidence IDs, set digests and sleep session IDs from its health
reads (the plugin interface is unchanged). A result that contains one of the values issued to
that call (in any letter case, also inside a longer string) is refused: Umay receives
`{"code": "plugin_result_evidence_refused", "reason_codes": ["plugin_result_evidence_refused"],
"error": "<fixed bilingual text>"}` instead, the call counts as refused, and the local log names
only the tool. Only a result that is otherwise valid and within its 64 KiB budget gets this
refusal; an invalid or oversized one is refused as before. A value the plugin transforms (hashes,
re-encodes, truncates) or obtained outside the call (for example stored earlier by a job or another
tool) is not reliably detected: a result is still refused whenever it holds, anywhere, the 64-hex
core of a value issued in this call (also after a changed prefix, or when that same value was
issued again), and it is otherwise trusted plugin behaviour; reviewed output schemas would be
needed for a stronger guarantee.
Accessing a plugin route alone never starts a provider turn.

The in-memory receipt shows the plugin tool's name, outcome, destination and serialized response
byte count after a successful send to the bridge. The local log records numeric totals for calls,
failed sends and health counts. The receipt measures the handoff to the local bridge.

Version 2 interpretation actions go through the same receipt. Every interpretation summary and
suggestion candidate sent counts as `türetilmiş özet`, every open evidence row or calendar pair as
`türetilmiş gözlem`. The `absent` placeholder is metadata; a summary carrying a value or a health
computation is not metadata. The date range covers the historical baseline evidence actually sent
and the candidate's date references. Page repeats count again. The receipt shows field names.
This health data goes to OpenAI over the existing bridge.

On every turn an additional context block also goes to OpenAI: at most 8 KiB, only quotations of
what the user wrote on this connection (topic, explicit presentation preference, recent requests
and unanswered requests; Umay's replies and tool data are not included). The block lives only in
the chat connection's memory and is dropped when the connection closes.
