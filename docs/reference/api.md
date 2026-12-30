# HealthOS reference — Local API

Part of the [technical reference](../REFERENCE.md).

## Local API

With Google, Garmin and Apple selected, the app registers 70 OpenAPI paths. The paths and their methods,
plus the WebSocket, are listed below, from the routers in `app/api/` as `app/main.py` includes them.
Paths take query parameters as shown; JSON bodies are described where they matter.

**Always present**

- `GET /health/live` (no database, no token; used by the container health check)
- `GET /health` and `GET /api/status` (same response; `active_sources` lists the selected sources,
  `last_backup_success` the last proven backup, see below)
- `GET /health/backup` (result of the last backup attempts)
- `GET /login`, `POST /login` (exchange `APP_UI_TOKEN` for a session cookie)
- `POST /logout` (same-origin form; revokes the session cookie)
- `GET /api/dashboard?days=7&end_date=YYYY-MM-DD&timezone=<zone>` (the overview: daily values,
  profile and cards; `days` 1–31, no future `end_date`). Its `selection_key` is a 16-character
  lowercase hexadecimal fingerprint of the precedence policy and ordered core archives.
  Each `profile.<metric>` item (height, weight, body fat, muscle) has `value`, `measured_at`,
  `source` (a display label) and `origin`: `manual`, `device` (Google or Apple) or `sample`
  (the sample data); a conflict has a null value and `uncertainties: ["conflicting_values"]`.
  Each displayed value has `days[].sources[metric].selected` with the winning `source`
  and `provider` codes used by the selected-day read, including its `OTHER.` aliases for
  unrecognized codes. The field appears for measured values, including zero. Reproducible core
  values also include an `evidence_digest` and an opaque `observation_id`. It binds the civil
  date, timezone, metric, origin, decoded field or method, displayed number and evidence digest.
  Send the entire object as the metric's entry in baseline `displayed_sources`. An explicit
  `X-HealthOS-Explain: 1` returns the same JSON and sets `Cache-Control: private, no-store`.
  The `X-HealthOS-Board` response header carries a random 32-character lowercase hexadecimal
  reference for this board, or `capture_unavailable` if it could not be retained.
- `GET /api/dashboard/explanation?day=YYYY-MM-DD&timezone=<zone>&metric=<metric>&selection_key=<key>&offset=0`
  requires the board reference in the `X-HealthOS-Board` request header. Use the exact IANA zone
  spelling and selection key of that board. Supported metrics are `steps`, `sleep_seconds`,
  `resting_bpm`, `hrv_ms` and `spo2`, in count, seconds, beats per minute, milliseconds and
  percent. The reference binds the original dates, values, methods, sources, provider alternatives
  and available evidence and history. The selection key alone fingerprints ordering and archives.
  A JSON null means no value was displayed. Zero is a measurement. Sources use the health order
  and original source codes. Matching priorities and codes retain read order, including a Google
  relay and direct Apple with the same source code. The response preserves the displayed value
  when evidence is uncertain or the winner was a live plugin.
  Alternatives page in groups of 16 using `next_offset`, with 0 as the first index. Evidence shows
  up to 64 sorted witness IDs and the full set count and digest when verified. The history prefix
  carries up to 32 entries with separate coverage for corrections, quarantine, sleep choices and
  budgets. An opt-in read allows up to 50,000 inputs and 16 MiB of additional evidence and history
  work. The lookup uses in-memory board snapshots for five minutes and evicts whole boards above
  16 boards or 32 MiB of serialized data. The reference stays in the same private UI session or
  admitted bearer or loopback mode; a cross-site request gets no reference and no lookup. Every
  reply of an opted-in board and of the lookup, including errors and a 504 read timeout, uses
  `Cache-Control: private, no-store`. Malformed input, including a missing or repeated reference
  header, returns 422 with a fixed message before any reference is looked up. An unknown, expired,
  evicted or foreign reference returns 410 `board_unavailable`. A key, zone or day mismatch returns 409
  `displayed_selection_changed`. An out-of-range nonzero offset returns 422 `invalid_page`.
  After a restart or process change, refresh the dashboard for a new reference. The explanation is
  independent of the source-checked baseline, which compares a measurement with its prior stream.
  The explanation stays between this HealthOS server and its own interface: Umay, plugins, exports,
  transfer receipts and stored browser data never receive the reference or the explanation.
- `GET /api/dashboard/export.csv` (same parameters; the overview's days as CSV with a BOM,
  `no-store`). The default export has eight columns. `provenance=1` adds `source` and `provider`,
  JSON objects keyed by metric in CSV order. Missing values have JSON null origins.
  `evidence=1` includes the provenance columns and appends an
  `evidence_digest` object keyed by the same metrics. A missing measurement has the empty-set
  digest. A live plugin's sleep total includes its value and origin with
  `{"digest":null,"reason":"reader_scope_unsupported"}` in the evidence map. If a selected plugin
  HRV or SpO₂ value has no measurement definition, the traced export returns HTTP 503 with
  `reader_scope_unsupported`. A traced result identifies the archive inputs used in the read,
  including the intervals considered for sleep and any legacy Garmin raw validation record.
- `GET /api/dashboard/body?days=60&end_date=YYYY-MM-DD&timezone=<zone>` (the body
  measurements of the civil days; `days` 1–366, default 60, no future `end_date`). For each of
  `height`, `weight`, `body_fat` and `muscle`: `points`, oldest first, each
  `{measured_at, value, source, origin, uncertainties}`, and `before`, the newest point earlier
  than the window or null. A point is a record the profile counts, chosen by the profile's
  rules (test entries and quarantined weights left out, Apple only when its archive is read,
  the newest measurement time wins and a manual entry wins a tie); nothing is interpolated or
  estimated. When Google delivers records of several devices for one instant, one device counts, as
  in the profile: the first with a valid value in the `health` order of the
  [source precedence](source-precedence.md), and among devices of one platform the one whose
  record name sorts last. Records of the others at that instant
  are left out; differing values of the counted device are a conflict with a null value.
  `unreadable`, oldest first, lists the times at which no counted record has a readable
  value, each `{measured_at, source, origin, profile}`. They remove no earlier or later point:
  they say that from that time until the next point the profile leaves the older values of that source out and shows
  `profile`, an older point of another source, or nothing (null). So the newest entry of `before`,
  `points` and `unreadable` at the end of a day in the window is that day's profile of
  `GET /api/dashboard`: the point itself, or the entry's `profile`. The first `unreadable` entry
  may be earlier than the window, when it is newer than `before`. At most `point_limit` (1000)
  measurement times in the window are listed per metric, points and unreadable ones together
  (`before` and an `unreadable` entry earlier than the window are not counted): beyond it the
  newest are listed, `truncated` is true and `before` is null. The rule above then holds only from
  the first listed entry on: an earlier time is not known, it does not mean "nothing". The same happens, with fewer
  times listed, when one device source has more than about 4000 rows of the metric in the window.
- `GET /api/dashboard/history?metric=steps|sleep|heart&page=1&timezone=<zone>` (thirty civil days
  per page, newest first, through the whole archive)
- `GET /api/dashboard/sleep?days=7&end_date=YYYY-MM-DD&timezone=<zone>` (the selected source's
  sleep sessions, including start, end and main or additional role, the day's `choice_stale`,
  each session's `choosable` and `unchoosable_reason`, grouped by wake date,
  newest first; `days` 1–31, no future `end_date`)
- `POST /api/dashboard/sleep/main` (body `date`, `timezone`, session `key`, and `choice` of
  `"main"` or `"auto"`; requires a login session or bearer token and `X-HealthOS-Request: 1`).
  Returns `changed` and the updated `day`. A new choice event returns `201`, an unchanged
  choice returns `200`, an unlisted session returns `404`, a session that cannot be chosen
  (`choosable: false`) returns `409`, and invalid input or a source name too long to store
  returns `422`. Nothing is stored unless the response is `201`.
- `GET /api/dashboard/baseline?end_date=YYYY-MM-DD&timezone=<zone>` returns the shown date and
  zone, readiness or refusal, method, p10–p90 band, lookback and required days, per-series rows
  with support and deviation, and provider scope. It fills the disposable derived cache for
  the shown day and the 56 previous days and works without Umay. For a source-checked request,
  send both `selection_key` and `displayed_sources` (a JSON object keyed by metric, with
  the dashboard's `source`, `provider` and, for reproducible core values, `evidence_digest`
  and `observation_id` from each `days[].sources[metric].selected` entry). Each checked row
  compares the displayed value with the same source's own previous days. Legacy rows within the
  checked input scope keep their order and any verified direct-provider rows follow them.
  The `X-HealthOS-Baseline-Rows` header maps metrics to the zero-based indices of their verified rows.
  The checked response is byte-identical to the parameterless response when every named winner
  is a verified legacy row and every parameterless row belongs to a named metric, while
  parameterless rows for unnamed metrics cause the checked response to use the envelope with the
  named legacy rows in their original order.
  The envelope includes `basis: "streams"`, the current selection key and any per-metric
  `not_comparable` reasons. A metric in that map has no row or statistics.
  `displayed_selection_changed` covers a different key, origin, evidence digest or observation
  identity, including missing verification fields. `plugin_reader_not_cached` means the live plugin winner has no cached core series.
  `input_budget_exceeded` and `selected_evidence_unavailable` describe an unreproducible core winner.
- `GET /api/dashboard/measurements` and `POST /api/dashboard/measurements` (manual entries; body
  `metric` (`height`, `weight`, `body_fat`, `muscle`), `value`, `measured_at`)
- `POST /api/dashboard/measurements/{measurement_id}/flag` (UUID id; optional JSON body:
  `flag` defaults to `"test"` and accepts only that value, optional `reason`; returns
  `id`, `flags`, `changed`: `201` for a new event, `200` if already flagged, `404` if absent).
- `POST /api/dashboard/measurements/{measurement_id}/unflag` (same body and response; `201` for
  a new event, `200` if already unflagged, `404` if absent). Both require a login session or bearer
  token and `X-HealthOS-Request: 1`; decisions append events and leave the entry unchanged
  ([Architecture](../ARCHITECTURE.md)).
- `POST /api/context-journal/entries` appends a statement (201) or returns an identical
  retry (200). See [context journal](context-journal.md) for the shapes and limits.
- `POST /api/context-journal/entries/{entry_id}/correct` appends a replacement of the
  same kind. The body uses a new UUID v4.
- `POST /api/context-journal/entries/{entry_id}/withdraw` appends a withdrawal. The body
  has a new UUID v4 in `id` and an IANA `timezone`.
- `GET /api/context-journal/entries?start=<instant>&end=<instant>&history=false` reads
  current entries for a range of up to 92 days. Set `history=true` to include whole chains.
- `GET /api/context-journal/labels` lists the owner's medication labels.
- `POST /api/context-journal/labels` accepts `kind: "medication"` and `name`, returning a
  new label (201) or the existing case-folded match (200). Journal writes require
  `X-HealthOS-Request: 1` and private API access. Journal responses use `Cache-Control: no-store`.
- `GET /api/dashboard/workouts?month=YYYY-MM-DD&timezone=<zone>` and
  `POST /api/dashboard/workouts` (manual workouts; body `exercise_type`, `start_time`,
  `end_time`, optional `calories_kcal`, `distance_meters`). Every row has `has_track`: `true`
  when the track endpoint below returns a track for its `id`.
- `GET /api/dashboard/workouts/{workout_id}/track?max_points=<n>` (a listed Garmin or FIT
  workout's track: summary, laps and columnar samples in SI units, optionally thinned to
  100–50,000 points; `{"track": null}` without a track, `404` for another source or an unknown
  id, `no-store`, streamed; [track API](garmin-tracks.md#track-api))
- `GET /api/map/tiles.pmtiles` (the operator's own PMTiles basemap for the workout map, the file
  `MAP_TILES_FILE` names and no other: one HTTP byte range `206`, no `Range` the whole file, both
  streamed; several ranges or one past the end `416`; `404` (`no-store`) without the file;
  `Cache-Control: private, max-age=3600` with an `ETag`; [workout map](maps.md#the-endpoint))
- `GET /api/settings/appearance`, `PUT /api/settings/appearance` (the shared look: preset ids for
  `logo`, `umay` and `background`, and `theme`, the id of a [theme](../ARCHITECTURE.md#themes): 1 to
  48 lower-case letters, digits and hyphens. A theme need not be installed to be stored, and one that
  is not installed costs none of the other choices; a missing key means the default (for `theme`,
  `nil`). `PUT` replaces the whole selection, so a client that leaves `theme` out clears it; last
  write wins, body at most 4 KiB)
- `GET /api/themes` (the installed [themes](../plugins/THEMES.md): `{"themes": […]}` with every
  field of the package but its stylesheet; `sha256` here and in the calls below is of the whole
  package entry, not of the stylesheet alone; empty without a usable `HEALTHOS_PLUGIN_STATE_DIR`)
- `GET /api/themes/{theme_id}.css` (an installed theme's stylesheet as `text/css`, at most 16 KiB. It is
  checked again and sent whole for every request: `Cache-Control: no-store`, no `ETag`, no `304`, so
  that a withdrawn theme does not come back from a browser's copy. Firefox reuses a sheet of the same
  address in one tab all the same; a client that asks a second time adds any query, which the route
  ignores. `404` `theme_not_installed`, also
  `no-store`, when it is absent, damaged or no longer allowed)
- `POST /api/themes/store` (no body; reads `themes.json` beside `HEALTHOS_PLUGIN_REGISTRY` now and
  returns the listed themes. Each also has `installed_version`, `update`, `true` when the listed
  version is newer, and `problem`: `null`, or why this HealthOS refuses it)
- `PUT /api/themes/{theme_id}` (installs or updates a listed theme; body `{"sha256": …}`, the value
  the store list gave, at most 1 KiB, so a theme of which anything changed since then is refused.
  `"downgrade": true` lets it replace a newer installed version. Returns the theme and does not
  choose it)
- `DELETE /api/themes/{theme_id}` (removes the installed copy and, if it is the stored `theme`,
  clears that choice alone; `{"removed": <id>}`, `404` when it is not installed)

  The three theme calls that ask the registry or write are admitted like plugin writes: a configured
  login (`403` `plugin_authentication_required` without one, also from the same computer),
  `X-HealthOS-Request: 1` and, with a login cookie, this page's own `Origin` (`403`
  `plugin_same_origin_required`). They spend the manual write budget. Their `detail` is a code:
  `registry_off`, `registry_unavailable` or `theme_storage_unavailable` (`503`), `theme_list_busy`
  (`429`), `theme_not_listed` (`404`), `theme_changed`, `theme_older`, `theme_incompatible` or
  `theme_limit`, 64 installed themes (`409`), `theme_not_installed` (`404`), `invalid_theme_request`
  (`422`), `theme_body_timeout` (`408`). A broken rule is an object instead, as in
  `problem`: `code` (`theme_refused`, `422`; `theme_list_refused`, `502`), `rule`, its number in the
  [theme standard](../plugins/THEMES.md#the-rules), `message`, its words, `line` or `field`, `about`,
  the CSS name it concerns, and `allowed`, what may stand there instead (both in English). These are
  the first broken rule; `refusals` lists up to 20 with the same fields
- `GET /api/settings/display`, `PUT /api/settings/display` (shared display preferences; same
  limit, `409` when the stored row was written by a newer version)
- `GET /api/profile`, `PUT /api/profile` (the person's own profile answers, shared by every
  device: `{"sex": "male" | "female" | null, "updated_at": …}`; `null` is "not set" and stays so
  until it is answered, nothing guesses it. `PUT` replaces the whole profile (last write wins),
  needs `X-HealthOS-Request: 1` and a body of at most 1 KiB with `sex` present; `null` clears it.
  `HEALTHOS_PROFILE_SEX` can answer it once at deployment ([configuration](config.md)))
- `GET /api/plan`, `PUT /api/plan/state` (the private plan document and its replaceable state:
  start date and checked shopping item ids; `GET` returns `{"plan": null}` while no plan has been
  imported, `PUT` body at most 128 KiB and refuses unknown item ids with `422`; both `no-store`,
  require a login session or bearer token, and `PUT` also `X-HealthOS-Request: 1`;
  [plan document](plan.md))
- `GET /api/devices` (**Cihazlarım**: the archive's devices with their freshness status, and
  `groups`, one card per physical device; see [Devices](identity-and-versions.md#devices))
- `GET /api/identity/rules` (how often each identity rule took effect, counted on request from the
  identity tables, `no-store`; see [Rule counters](identity-and-versions.md#rule-counters))
- `GET /api/demo`, `POST /api/demo?timezone=<zone>`, `DELETE /api/demo` (no request body;
  `GET` returns `loaded`, `rows`, `first_day`, `last_day`; `POST` loads synthetic data into an
  archive without device data and adds an `added` count map; `DELETE` removes only synthetic
  data and adds a `removed` count map. Success is `200`; refused writes return `409`.
  All require a login session or bearer token; writes also need `X-HealthOS-Request: 1`.)
- `POST /api/imports/garmin-fit` (raw FIT body, at most 8 MiB; `application/octet-stream` or
  `application/vnd.ant.fit`, no multipart or ZIP; returns `200` with `sha256`, `records`,
  `inserted`, `updated`, `unchanged`, `no-store`; `413` oversized, `415` unsupported media type,
  `422` invalid FIT. Requires a login session or bearer token and `X-HealthOS-Request: 1`;
  works without Garmin selected or an API key.)
- `POST /api/umay/plugin-confirmations` confirms a pending plugin action from the Umay chat.
  Send the proposal’s `operation_id` as JSON with the same live browser session cookie,
  same-origin `Origin` and `X-HealthOS-Request: 1`. A valid approval returns `200` and
  `{"confirmed": true}`. A missing browser authorization or origin check can return `403`.
  An expired, consumed or unavailable proposal returns `409`.
- `WS /api/codex/chat` (Umay's chat; same-origin WebSocket with the login cookie or bearer token,
  [bridge](../ARCHITECTURE.md#local-codex-chat-umay-bridge))

**Only when Google is selected**

- `GET /sync/status`
- `GET /sync/status/{data_type}`
- `POST /sync/{data_type}`
- `POST /sync/all`
- `POST /backfill/start` (optional `?data_type=`; while a backfill of the same selection runs, the
  request joins it: the running job is left alone, the answer is the same `202`, and only a request
  after it finished starts another. "All types" and a single type are separate selections)
- `GET /backfill/status`
- `GET /api/sync/reconciliation?offset=0&limit=20` (recent reconciliation runs)
- `GET /api/sync/coverage?start_date=…&end_date=…&timezone=<zone>` (optional `data_type`,
  `offset`, `limit` 1–4; at most 31 days; which days were retrieved and why a day has no value)
- `GET /api/webhooks/status` (receiver readiness and counters, `no-store`)
- `POST /webhooks/google-health`
- `GET /auth/google/start` and `GET /auth/google/callback`
- `GET /auth/google/handoff?ticket=…` (no body, no UI session or `X-HealthOS-Request` header;
  requires the configured callback origin and a single-use ticket issued by an authenticated
  start, valid for 120 seconds. Sets the OAuth binding cookie and redirects to Google with
  `307`, `no-store`; `400` for an invalid, expired or spent ticket or wrong origin;
  `503` when OAuth credentials or state storage are unavailable.)
- `GET /google-health/capabilities` (metadata-only one-record probes)
- `GET /google-health/devices` (sanitized paired-device metadata)

**Only when Garmin is selected**

- `GET /api/garmin/status` and `GET /api/garmin/daily?from=YYYY-MM-DD&to=YYYY-MM-DD` ([Garmin Connect Personal API](garmin.md#garmin-connect-personal-api)); `daily` says per metric whether Garmin is the primary or a secondary source ([Source precedence](source-precedence.md#source-precedence))

**Only when Apple Health is selected**

- `POST /api/apple/import` streams a raw ZIP or XML body and returns the import receipt. It
  requires `X-HealthOS-Request: 1` and returns `409` while another Apple import or replay
  holds the lock. [Apple Health local API](apple.md#local-api)
- `GET /api/apple/status` returns committed progress and up to ten recent file imports.
  [Apple Health local API](apple.md#local-api)
- `GET /api/apple/imports/{import_id}/package` returns the file digest, package summary and
  a page of ZIP members. [Apple file digest and member list](apple.md#file-digest-and-member-list)

`GET /health` and `GET /api/status` include an `apple` summary when Apple Health is selected
and the archive can be read. It contains `enabled`, `last_import_at` and `raw_records`.

**Only when the Apple phone receiver is configured and enabled**

- `POST /webhooks/apple-health` uses the configured HTTPS authority, exact path and a
  dedicated bearer. Returns `200` with `status: ok` or `status: duplicate`, `400` for malformed
  input, `401` for missing or invalid authorization, `413` for an oversized body, `429` with
  `Retry-After` for the attempt limit, or `503` for an unavailable token file or archive, or
  when busy. Archive and busy responses include `Retry-After: 30`. The route is excluded
  from OpenAPI. [Apple phone receiver](apple.md#phone-receiver)

Which sources are selected is described in [Sources](sources.md#sources). The built interface is
served at `/` with its files under `/assets` (and `/models` for the 3D body), outside the API.

The job-start and write routes (`POST /sync/*`, `POST /backfill/start`, the `POST` dashboard routes
and FIT import, `POST`/`DELETE /api/demo`, and the `PUT` settings routes) need the header
`X-HealthOS-Request: 1` and refuse cross-site requests; the `POST` ones and `DELETE /api/demo`
share the manual-write budget (`429` when it is spent, see
[configuration](config.md#configuration)). A Google account change is not an API route: the OAuth
callback refuses a different account with `409`, and `healthos google-rebind
--confirm-account-change` changes it from the command line ([CLI](cli.md)).

`/health` also reports the backups among its `reasons`, without changing `status`, because the
container health check and the interface read `status` as "the service works":
`backup_missing` (no status file yet, for example before the first timer run),
`backup_failed` (the last attempt failed) and `backup_status_unreadable` (the file cannot be read or
parsed). They appear only when a status file is configured, as Compose does.

`/health` and `/api/status` also report `recovery_drill` with a `status` (`available`, `missing`,
`invalid`, `unreadable` or `unconfigured`) and `kinds`. A recorded `backup_restore` kind contains
its `last_attempt` and `last_passed_at`. The `reason` of a failed attempt is a fixed code;
`analyze_failed` means that PostgreSQL could not collect planner statistics after the restore or a
migration, and `counts_timeout` that counting the restored rows reached its time limit, not that the
backup is damaged. These reasons leave the service `status` unchanged.

- `backup_stale` means the last backup attempt is older than 48 hours.
- `recovery_drill_missing` means a backup has succeeded and no restore drill attempt is recorded.
- `recovery_drill_failed` means the last restore drill failed.
- `recovery_drill_stale` means the last restore drill passed more than 35 days ago.
- `recovery_drill_status_unreadable` means the drill record cannot be read or parsed.

Interactive OpenAPI documentation (`/docs`, `/redoc`, `/openapi.json`) is served only outside
production (`APP_ENV` other than `production`, e.g. with `docker-compose.dev.yml` or `make run`):
its page needs inline scripts and the jsDelivr CDN, an exception the login-cookie origin should not
carry in production. Every route except
`/health/live`, the login page and `POST /login`, `POST /logout`, the OAuth callback and handoff,
and the webhook requires a login session or bearer UI token when `APP_UI_TOKEN` is configured.

## Plugin API

Open **System → Plugins** to browse the catalog, review a candidate or manage an installation.
The local management routes require a configured UI token and an authenticated request.
For writes, send `X-HealthOS-Request: 1`. Cookie-authenticated writes also require a
matching Origin. The loopback setup probe `GET /api/plugins/setup` reports whether
authentication has been configured.

| Operation | Routes |
| --- | --- |
| List installed plugins, optional source availability and event intake | `GET /api/plugins` |
| Browse the catalog, refresh it or inspect a release | `GET /api/plugins/catalog`, `POST /api/plugins/catalog/refresh`, `GET /api/plugins/{plugin_id}/releases/{version}` |
| Inspect or discard a candidate for the current session | `POST /api/plugins/{plugin_id}/preflight`, `DELETE /api/plugins/{plugin_id}/preflight` |
| Apply a selected candidate | `POST /api/plugins/{plugin_id}/install`, `POST /api/plugins/{plugin_id}/update`, `POST /api/plugins/{plugin_id}/enable` |
| Disable or remove installed code and follow the operation | `POST /api/plugins/{plugin_id}/disable`, `POST /api/plugins/{plugin_id}/remove`, `GET /api/plugins/operations/{operation_id}` |
| Read and update settings | `GET /api/plugins/{plugin_id}/settings`, `PUT /api/plugins/{plugin_id}/settings` |
| Set, generate or clear a named secret | `PUT /api/plugins/{plugin_id}/secrets/{name}`, `POST /api/plugins/{plugin_id}/secrets/{name}/generate`, `DELETE /api/plugins/{plugin_id}/secrets/{name}` |
| Inspect receiver and source status, or inspect and change a handler's public grant | `GET /api/plugins/{plugin_id}/receiver-status`, `GET /api/plugins/{plugin_id}/receivers/{handler}`, `POST /api/plugins/{plugin_id}/receivers/{handler}/grant`, `POST /api/plugins/{plugin_id}/receivers/{handler}/revoke` |
| Inspect, configure, approve or revoke an installed plugin's HTTPS read source in a browser session | `GET /api/plugins/{plugin_id}/settings/read-source`, `PUT /api/plugins/{plugin_id}/settings/read-source`, `POST /api/plugins/{plugin_id}/settings/read-source/grant`, `POST /api/plugins/{plugin_id}/settings/read-source/revoke` |
| Invoke a private webhook or stream an import and read its progress | `POST /api/plugins/{plugin_id}/webhooks/{handler}`, `POST /api/plugins/{plugin_id}/imports/{handler}`, `GET /api/plugins/{plugin_id}/operations/{operation_id}` |
| Read the active release and its verified dashboard slot files and translations | `GET /api/plugins/{plugin_id}/assets` |
| Request an export | `POST /api/plugins/{plugin_id}/exports/{exporter}` |
| Authorize, revoke or invoke a sender | `POST /api/plugins/{plugin_id}/senders/{sender}/enable`, `POST /api/plugins/{plugin_id}/senders/{sender}/revoke`, `POST /api/plugins/{plugin_id}/send/{sender}` |
| Preview and confirm a purge of retained settings, secrets and cache | `POST /api/plugins/{plugin_id}/purge/preview`, `DELETE /api/plugins/{plugin_id}/purge` |

When a local development checkout is active, the inventory includes its ID, version,
generation and content digest under `development`. The Installed view requests
`GET /api/plugins?include_share=true` to check the working tree and release tag locally.
For a verified checkout, `development.share` contains the public repository, tag and version.

A private webhook also requires its dedicated handler token. A public receiver uses
its separately granted host, port and path and its own bearer token.
