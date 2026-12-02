# HealthOS reference — Local API

Part of the [technical reference](../REFERENCE.md).

## Local API

With Google, Garmin and Apple selected, the app registers 69 OpenAPI paths. The paths and their methods,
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
  profile and cards; `days` 1–31, no future `end_date`)
- `GET /api/dashboard/export.csv` (same parameters; the overview's days as CSV with a BOM,
  `no-store`)
- `GET /api/dashboard/history?metric=steps|sleep|heart&page=1&timezone=<zone>` (thirty civil days
  per page, newest first, through the whole archive)
- `GET /api/dashboard/measurements` and `POST /api/dashboard/measurements` (manual entries; body
  `metric` (`height`, `weight`, `body_fat`, `muscle`), `value`, `measured_at`)
- `POST /api/dashboard/measurements/{measurement_id}/flag` (UUID id; optional JSON body:
  `flag` defaults to `"test"` and accepts only that value, optional `reason`; returns
  `id`, `flags`, `changed`: `201` for a new event, `200` if already flagged, `404` if absent).
- `POST /api/dashboard/measurements/{measurement_id}/unflag` (same body and response; `201` for
  a new event, `200` if already unflagged, `404` if absent). Both require a login session or bearer
  token and `X-HealthOS-Request: 1`; decisions append events and leave the entry unchanged
  ([Architecture](../ARCHITECTURE.md)).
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
- `GET /api/settings/appearance`, `PUT /api/settings/appearance` (the shared look; last write
  wins, body at most 4 KiB)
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
