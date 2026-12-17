# Context journal

The private [local API](api.md#local-api) records the owner's statements in
`context_journal_entries`. Each caffeine, meal, alcohol or medication intake is a separate
moment. The latest meal or intake can be found from those moments. Restedness is the
owner's 1–5 rating at a moment. Feeling ill has a start and an optional end. An open
interval can be closed by appending a correction. The journal stores self-reports.

- `value` carries a moment, a restedness rating or an interval, with `exact` or
  `approximate` time precision.
- `absent` means the owner said the event or condition did not occur in the stated window.
- `unknown` means the owner said they did not know whether it occurred in that window.

A period with no entry has no row. It carries no zero, negative answer or default rating.
Only `value` is available for restedness.

Each row has a client-generated UUID v4. Sending the same UUID with identical content
returns the stored row with HTTP 200. A different payload with that UUID returns 409
`id_reused`. A correction or withdrawal appends a row whose `supersedes_id` points to its
predecessor. A predecessor can have one successor, and the next correction targets the
head. A withdrawal has answer `withdrawn` and no event fields. A correction can restore
a withdrawn head. List queries return overlapping current heads, and `history=true`
also returns their complete chains and matching chains ending in a withdrawal.

The journal keeps `event_at` or `window_start` and `window_end`, with the entry time in
`entered_at`. Each row includes the supplied IANA `timezone` and an offset in minutes
calculated at `event_at`, at `window_start` for feeling ill, at `window_end` for other
windowed statements, or at the time of withdrawal. The API returns timestamps in UTC.
Event and window times may reach 366 days back and ten minutes ahead of the write.
Statement windows and requested list ranges are at most 92 days. A list includes
moments in `[start, end)` and windows that overlap it.
Closing an existing open illness interval preserves its start. The end must be after
that start and at or before the time of the correction, even if it is more than 366
days ago.

A medication value can refer to an optional label in `context_journal_labels`. The user
defines the name, up to 40 characters after normalization and trimming, and case-folded
duplicates reuse the original label. The label name is the only user-defined text.
Medication labels are the owner's own record. The export package's restore path must
validate that each label key agrees with its name on import.

PostgreSQL enforces the append-only guarantee for both journal tables. On the test
engine, an independent connection with recursive triggers off can still replace a
row through the table's implicit row ID. Closing this gap is tracked together with
the same gap in the older append-only tables.

HealthOS stores journal content in the database, includes it in backups and serves it
to the interface through the private local API. When Umay calls `health_archive` with
the `context_journal` action, each `entries` page goes to OpenAI. Each statement includes
its category (`kind`), reported value, absence or uncertainty (`answer`), optional 1–5
restedness rating (`score`) and owner-typed medication label name (`label`). It includes
the UTC event time (`event_at`) or the original UTC interval endpoints (`window_start`,
`window_end`, with null for an open end), and whether an event time is exact or approximate
(`precision`). It also sends the recorded IANA zone (`entry_timezone`), minutes offset from
UTC at the statement's time anchor (`utc_offset_minutes`), this version's UTC recording
time (`entered_at`), and whether the statement is a correction (`corrected`).

The page also sends inclusive search dates (`start_date`, `end_date`), query zone
(`timezone`), next page offset or null (`next_offset`), a fixed explanation (`note`), and
the provider scope (`provider_scope`). The scope names its schema `version` and read
`parts`, with each read `surface`, `included` providers, and `excluded` providers by
`provider` and `reason`.

The action searches at most 31 days and returns up to 200 statements per page. Original
interval endpoints and recording times can fall outside the search. Superseded and
withdrawn statements, withdrawal markers, entry and label IDs, and chain links stay local.
Medication label names are the only owner-defined text in the result. Corrections and
withdrawals affect future reads. Data already sent may remain in the conversation.
[Transfer field reference](../UMAY_TRANSFER.md#context-journal-fields-sent-to-openai)

The privacy guarantee for medication label names and their folded keys covers emitted
application log records, the database driver's and engine's emitted log records at
every level, error responses, and event records. Umay's journal read uses the same private
SQL scope for entries and labels, suppressing SQL diagnostics that could include statement
values and timestamps, including those from withdrawn entries. Journal validation and conflict
responses carry a machine-readable error code. The private SQL scope can also suppress
unrelated diagnostics from a session's autoflush or from SQLAlchemy operations in
child tasks that inherit the scope.

The guarantee excludes Python's own debugging modes. For example, asyncio debug can
print callback arguments. It excludes a PostgreSQL server configured to log statements
or bind values. It also excludes the internal validation exception object the framework
builds before the route answers. HealthOS never logs or returns that exception object.
