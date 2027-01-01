# HealthOS reference — Configuration

Part of the [technical reference](../REFERENCE.md).

## Configuration

Copy `.env.example` to `.env`; never commit `.env`.

HealthOS keeps FastAPI's built-in OpenTelemetry disabled. Neither `OTEL_*` nor
`FASTAPI_OTEL_AUTO_CONFIGURE` can enable it or configure its exporters.

| Variable | Purpose |
|---|---|
| `APP_ENV`, `APP_HOST` | `production` (or `prod`) turns on the startup guard and hides `/docs`; `development` and `test` are the other accepted values (any case), and anything else, including surrounding spaces or an empty value, is a startup error; `docker-compose.yml` forces `production` and binds `0.0.0.0` inside the container, published on `127.0.0.1` only. Default `development`, `127.0.0.1` |
| `APP_PORT` | Port Uvicorn binds (default 8000). Under Compose the container always listens on 8000; `APP_PORT` sets only the host port it is published on |
| `LOG_LEVEL` | Logging level of the app's JSON logs (default `INFO`) |
| `API_READ_STATEMENT_TIMEOUT_SECONDS` | PostgreSQL statement limit for HTTP GET/HEAD database sessions (dashboard, history, workouts, coverage and other API/status reads), in seconds; default `25`, `0` disables it without sending a control statement. Applied with `SET LOCAL statement_timeout` in every transaction; SQLite ignores it. Scheduler jobs (including reconciliation and identity backfill), CLI, migrations, backups, webhook ingestion and FIT/Apple imports are unaffected. A cancelled read rolls back and returns HTTP 504 with a short `detail`, except `GET /health`, which keeps its HTTP 503 report with `database` `unavailable`; the limit bounds each statement, not the total HTTP request. |
| `OVERVIEW_WARM_INTERVAL_MINUTES` | Minutes between the Overview warm-ups (default `10`, range `0`–`1440`; `0` switches them off). At startup and then on this interval (scheduler job `overview-warm`) the app reads what the Overview asks for first (the 7-day dashboard, the current month of the history panel and page 1 of the steps, sleep and heart histories) in the saved display time zone (UTC when it is `auto` or unknown), through the API's own read functions, and rolls every read back: it writes nothing. After a restart or the nightly backup, whose full read empties the page cache, the reader then finds those pages warm instead of waiting for a cold read. One warm-up runs at a time; each statement has its own 300 s limit, not `API_READ_STATEMENT_TIMEOUT_SECONDS`, so a statement that cold takes longer than the API allows still completes and is warm afterwards. Logs `OVERVIEW_WARMED` with `seconds` and `failed`, and `OVERVIEW_WARM_FAILED` (value-free) for a read that failed. Never runs with `APP_ENV=test`. |
| `POSTGRES_PASSWORD` | PostgreSQL owner password. Compose supplies the database, migration, provisioning and database backup services. The managed web application and plugin helper use distinct restricted logins. |
| `POSTGRES_APP_USER`, `POSTGRES_APP_PASSWORD` | Required together for managed Compose deployments. Provisioning creates or refreshes the application login after migrations. The owner retains the core schema. The migration helper gets its own private credential file. See [deployment](../DEPLOYMENT.md#plugin-runtime). |
| `HEALTHOS_ALLOW_SUPERUSER_UNTIL` | An upgrade aid, not a setting to keep: a date (`YYYY-MM-DD`) at most 30 days ahead until which production still starts while the database login is a superuser, with a warning and the `/health` reason `database_role_superuser_grace`. Unset (the default), a past date or a later one: production refuses a superuser login and names the `POSTGRES_APP_*` step |
| `HEALTHOS_PROFILE_SEX` | Optional answer to the profile's sex at deployment: `male` or `female` (any case; empty means not given), for example written by an installer. At every start it is stored only while the profile has never been answered (no `user_profile` row), so a choice made later in the dashboard, clearing it included, is never replaced; any other value is a startup error. It only picks the dashboard's 3D body figure (male while not set; only a male figure is included for now, so `female` shows a plain silhouette) and is never logged; the stored value is read and changed through `GET`/`PUT /api/profile` ([API](api.md)) |
| `POSTGRES_ALLOW_OWNER_RUNTIME` | Legacy standalone provisioning option. Managed Compose requires a restricted web login on every installation. |
| `APP_UI_TOKEN` | Single-user access key for the UI and API (32–512 printable characters; production also applies the [strength check](#secret-strength)). Required in production; empty disables login only outside production with loopback `APP_HOST`. Tokenless private requests require a loopback client address; a loopback listener alone is not enough. Sent as `Authorization: Bearer …` or exchanged for a cookie at `/login` Archive cursors are sealed with a key derived from this token, so changing it requires starting the listing again and an unauthenticatable cursor returns `invalid_cursor`. |
| `APP_PUBLIC_URL` | UI URL; default empty. Empty or `healthos.localhost`: page navigations on plain `localhost` move to `healthos.localhost`; any other address (for example `http://localhost:8000`) keeps the interface there. HTTPS forces Secure session cookies. Leave empty for local HTTP; never use the Cloudflare webhook tunnel URL (see [UI auth](../UI_AUTH.md)) |
| `APP_TRUST_PROXY_HEADERS` | Default `false`; trust `X-Forwarded-Proto` only behind a controlled proxy that replaces it. Run Uvicorn with `--no-proxy-headers` so the application owns this decision |
| `DATABASE_URL` | Async SQLAlchemy PostgreSQL URL |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google OAuth web client; leave blank until integration |
| `GOOGLE_REDIRECT_URI` | Must exactly match the authorized redirect URI; default `http://localhost:8000/auth/google/callback`. A start on another local host (`healthos.localhost`) moves to this origin with a single-use ticket, so no UI login is needed there |
| `GOOGLE_REFRESH_TOKEN` | Optional environment-only refresh token alternative |
| `GOOGLE_TOKEN_ENCRYPTION_KEY` | Fernet-format root key; HKDF derives separate refresh-token encryption and OAuth-state HMAC keys. With `google` in production a malformed key (or one in `GOOGLE_TOKEN_ENCRYPTION_KEYS_OLD`) stops startup instead of the first OAuth step |
| `GOOGLE_TOKEN_ENCRYPTION_KEYS_OLD` | Optional comma-separated previous root keys (default: empty); validated, but not used to read tokens. Changing the current root requires fresh Google consent through "Connect Google"; retired roots cannot restore access. See [Rotate secrets](../RUNBOOK.md#rotate-secrets) |
| `GOOGLE_API_MIN_REQUEST_INTERVAL_SECONDS` | Shared request pacing interval; defaults to `0.25` (4 requests/second) |
| `GOOGLE_CLOUD_PROJECT_NUMBER` | Numeric Google Cloud project number used by subscriber APIs; not the project ID |
| `GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI` | Public self-hosted HTTPS receiver URL ending in `/webhooks/google-health` |
| `GOOGLE_HEALTH_WEBHOOK_SUBSCRIBER_ID` | Stable 4–36 character subscriber ID; defaults to `personal-health-mirror` |
| `GOOGLE_HEALTH_WEBHOOK_AUTHORIZATION` | Exact secret header value configured for the subscriber, e.g. `Bearer …`. With `google` in production it must pass the [strength check](#secret-strength) |
| `GOOGLE_HEALTH_WEBHOOK_PUBLIC_KEY_URL` | Google's permanent public signing keyset URL |
| `GOOGLE_HEALTH_BASE_URL` | Google Health API root, default `https://health.googleapis.com/v4`. Production refuses anything but `https://` on a `*.googleapis.com` host (no user, port or query), because bearer access tokens go there |
| `GOOGLE_HEALTH_WEBHOOK_MAX_BODY_BYTES` | Largest accepted webhook body, verification payloads included; default 2 MiB (1 KiB to 16 MiB) |
| `WEBHOOK_REQUESTS_PER_MINUTE` | Capacity of each webhook rate budget, default 120; requests with and without the configured authorization count separately |
| `MANUAL_WRITE_MAX_BODY_BYTES`, `MANUAL_WRITE_REQUESTS_PER_MINUTE` | Limits on manual measurement, workout and flag POSTs and on job starts (`/sync/*`, `/backfill/start`): 4096 bytes per body (1024 to 65536) and 60 requests per minute application-wide |
| `CLOUDFLARED_CREDENTIALS_FILE`, `CLOUDFLARE_WEBHOOK_HOSTNAME` | Inputs of the Cloudflare Tunnel templates in `deploy/cloudflare/` ([Cloudflare Tunnel](../CLOUDFLARE_TUNNEL.md)); the application does not read them |
| `WEBHOOK_HOST` | Public DNS hostname used by the optional self-hosted Caddy TLS profile |
| `BACKUP_HOST_DIR`, `BACKUP_RETENTION_DAYS`, `BACKUP_MIN_FREE_MB` | Host directory for encrypted dumps; opt-in retention in days (default: empty, keep forever; only a positive whole number deletes, anything else keeps everything; set in the environment, even empty, it overrides `.env`); free-space guard in MiB (default: twice the newest dump, at least 1 GiB, or 5 GiB before the first dump); read by `scripts/backup.sh` |
| `BACKUP_STATUS_FILE`, `BACKUP_STATUS_HOST_DIR` | Path of the backup status metadata inside the app (Compose sets it to `/run/healthos-backup/status.json`) and its host directory (default `./backup-status`). The older `WINDOWS_BACKUP_HOST_DIR` and `LINUX_BACKUP_HOST_DIR` are ignored |
| `POSTGRES_MEM_LIMIT`, `APP_MEM_LIMIT`, `MIGRATE_MEM_LIMIT`, `BACKUP_MEM_LIMIT`, `POSTGRES_PIDS_LIMIT`, `APP_PIDS_LIMIT`, `MIGRATE_PIDS_LIMIT` | Compose container limits (defaults `4g`, `2g`, `2g`, `1g`, `256`, `256`, `128`); the `provision-app-role` and `caddy` containers are fixed at `256m`, `64` and the `backup` container's PID limit at `32` |
| `BACKFILL_START_DATE`, `BACKFILL_WINDOW_DAYS` | Earliest attempted history and checkpoint window size |
| `GOOGLE_API_PAGE_SIZE`, `GOOGLE_API_MAX_RETRIES` | Page and exponential retry policy |
| `SYNC_CONCURRENCY` | Data types synchronized at once, default 2 (1 to 10); also sizes the database connection pool (`3 × SYNC_CONCURRENCY + 3` connections, no overflow: 9 at the default) |
| `EXTRA_DATA_TYPES` | Comma-separated evolving v4 data types; defaults to interval filtering. A name in the FIT import namespace (`garmin-fit` or any `garmin-fit-*`) is refused: the application, `export-package` and `verify_configuration.py --env-file` stop with `EXTRA_DATA_TYPES: <name> is reserved for FIT file imports`. Upgrade note: an installation that configured such a name stops at start-up with that message until it is removed; rows stored under it earlier are kept as they are. `healthos verify` counts the readable current rows stored under a name of this namespace without the structure FIT import writes (such a configuration is one possible cause; the count does not tell which), in `note:` lines: one count each for `garmin-fit-file`, `garmin-fit-exercise` and `garmin-fit-heart-rate` and one combined count for every other reserved name, each only when not 0 (the note holds only those names and counts; exit code unchanged) |
| `ENABLED_DATA_TYPES` | Optional comma-separated allowlist; blank enables the complete built-in registry |
| `RECONCILIATION_DAILY_HOUR_UTC` | Integer, default `2` (0 to 23); UTC hour at which the daily reconciliation starts |
| `RECONCILIATION_WEEKLY_DAY` | String, default `sun`; APScheduler day-of-week expression for weekly reconciliation (`mon` to `sun`, or `0` to `6`, Monday = 0). Checked when scheduling; no Settings field validator |
| `RECONCILIATION_WEEKLY_HOUR_UTC` | Integer, default `3` (0 to 23); UTC hour at which the weekly reconciliation starts |
| `RECONCILIATION_DAILY_DAYS` | Integer, default `7` (at least 1); lookback in days for the daily reconciliation |
| `RECONCILIATION_WEEKLY_DAYS` | Integer, default `90` (at least 1); lookback in days for the weekly reconciliation |
| `RECONCILIATION_SLICE_DAYS` | Integer, default `7` (1 to 90); a reconciliation fetches each data type in windows of at most this many days and releases the type's lock between them, so a webhook or a catch-up of that type waits for one window instead of the whole pass. A rollup type keeps its 14-day API limit when that is smaller. Fewer days: shorter waits, one more Google request per window |
| `CATCH_UP_ENABLED` | Default `true`; the scheduled catch-up (job `scheduled-catch-up`, every 5 minutes): each Google data type's incremental window is fetched on a timer, independent of webhooks, unless a complete fetch covering it began within the type's interval. See [Sync](sync.md#scheduled-catch-up) |
| `CATCH_UP_FREQUENT_MINUTES`, `CATCH_UP_OTHER_MINUTES` | Catch-up interval of the frequent data types (heart rate, sleep, steps, distance, activity level, active energy, total calories, active minutes, exercise), default `15` (5 to 1440), and of every other type, default `120` (15 to 1440). A type is fetched only when no complete fetch covering its window began within its interval, and never more often than every 45 minutes (the notification catch-up's 30-minute limit plus one notification gap), so the frequent types are checked every 15 minutes and fetched at most every 45 |
| `WEBHOOK_SILENT_AFTER_MINUTES` | Default `120` (30 to 10080); `/health` reports `webhook_silent` (status `degraded`) when no notification arrived for this long and a scheduled catch-up that began at least this long after the last notification found new records at least 15 minutes ago. A quiet night without new data is no silence |
| `IDENTITY_RECONCILE_ENABLED`, `IDENTITY_RECONCILE_HOUR_UTC`, `IDENTITY_RECONCILE_MINUTE` | Nightly identity reconciler (default on; starts when the scheduled reconciliations have ended, at the hour and minute, default 02:30 UTC, only when `RECONCILIATION_ENABLED` is `false`; see [Reconciliation](reconciliation.md#reconciliation)) |
| `IDENTITY_RECONCILE_UNTIL_HOUR_UTC`, `IDENTITY_RECONCILE_UNTIL_MINUTE` | End of the nightly window up to which the identity reconciler retries a data type whose lock stays busy (default 03:55 UTC) |
| `IDENTITY_RECONCILE_LOCK_WAIT_MINUTES` | How long a run started after that window end, and `identity-backfill` by hand, retries a busy data type (default 60; `0`: 8 attempts only) |
| `WATCHDOG_ENABLED`, `WATCHDOG_INTERVAL_SECONDS` | Enable local pipeline checks; defaults to every 15 minutes |
| `PIPELINE_STALE_THRESHOLD_MINUTES` | Age at which frequently updated sync streams are stale; defaults to 120 minutes |
| `PIPELINE_FRESHNESS_REFRESH_SECONDS` | How often `/health` recomputes its data-freshness summary, default 3600 (60 to 86400); it serves the cached result in between |
| `STARTUP_GAP_THRESHOLD_MINUTES` | Minimum persisted sync/write gap that permits startup recovery; defaults to 120 minutes |
| `AUTOMATIC_RECOVERY_ENABLED`, `AUTOMATIC_RECOVERY_MAX_DAYS` | Enable bounded reconciliation recovery and cap its lookback; defaults to 7 days |
| `RECOVERY_COOLDOWN_MINUTES` | Minimum time between automatic recovery attempts; defaults to 360 minutes |
| `DEVICES_CONNECTED_HOURS`, `DEVICES_DELAYED_DAYS` | **Cihazlarım** status thresholds: a device whose newest record is at most `DEVICES_CONNECTED_HOURS` old (default 48) is `bagli`, older than `DEVICES_DELAYED_DAYS` (default 7) `kopuk`, `gecikmeli` in between |
| `HEALTHOS_PLUGINS_ENABLED` | Defaults to true. Exposes the authenticated local plugin API. A fresh installation has an empty plugin list. |
| `HEALTHOS_PLUGINS_SAFE_MODE` | Starts the host with an empty capability registry and permits core-only repair. Defaults to false. The managed supervisor also honors its persistent safe-mode marker. |
| `HEALTHOS_PLUGIN_REGISTRY` | Catalog origin. Defaults to the HealthOS plugins index in `.env.example`. An absolute local directory uses its own catalog and archives; for Compose, select `docker-compose.plugin-registry.yml` ([Local plugin registry](#local-plugin-registry)). The value `off` disables catalog refresh. The list of [themes](../plugins/THEMES.md#how-healthos-stores-and-serves-a-theme), `themes.json`, is read from the same place, and `off` applies to it too. |
| `HEALTHOS_PLUGIN_CODE_DIR`, `HEALTHOS_PLUGIN_STATE_DIR`, `HEALTHOS_PLUGIN_SECRETS_DIR` | Deployment-owned directories for promoted code, writable host state and private file secrets. The Compose defaults are the `code`, `state` and `secrets` directories under `/var/lib/healthos/plugins`. |
| `HEALTHOS_PLUGIN_MIGRATION_SOCKET`, `HEALTHOS_PLUGIN_HELPER_UID` | Unix socket and expected helper user. Defaults are `/run/healthos-plugins/migrate.sock` and UID 10002. Only the helper receives `HEALTHOS_PLUGIN_MIGRATION_DSN_FILE`. |
| `HEALTHOS_PLUGIN_MANAGED_RESTART` | `auto` enables a verified supervisor and helper to coordinate activation. `off` disables managed restarts. |
| `HEALTHOS_PLUGIN_DEV_DIR` | Local development directory passed by `healthos plugin dev`. Safe mode takes precedence. Production excludes development plugins. |
| `HEALTHOS_PLUGIN_READ_SOURCE_INVENTORY` | Optional application path to the host-owned inventory of protected stack services and network CIDRs. Approved plugin HTTPS reads require this inventory and separate operator approval. For Compose, select `docker-compose.read-source.yml` alongside the base file. See [Plugin read sources](#plugin-read-sources). |
| `HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE` | Optional application path to one PEM file of 1–8 CA certificates (at most 64 KiB) that approved plugin read sources trust in addition to the system store. Unset by default. No other connection uses it, and `SSL_CERT_FILE` or `SSL_CERT_DIR` cannot add trust to read sources. A missing, unreadable, empty, group- or world-writable file, a symbolic link, a second hard link, a directory on its path that anyone but root or the app's user could change, or content other than PEM CA certificates stops every read-source read instead of falling back. For Compose, select `docker-compose.read-source-ca.yml` after `docker-compose.read-source.yml`. See [Private CA for a read source](#private-ca-for-a-read-source). |
| `HEALTHOS_SOURCES` | Comma-separated `google`, `garmin`, `apple` (trimmed, duplicates ignored), or `none` alone. `.env.example` sets `none`. With the line removed the default is `google`, plus Garmin with the older `GARMIN_ENABLED=true`. Production always requires a non-default database password and `APP_UI_TOKEN`. Google secrets and an HTTPS webhook URI are required with `google`, and a readable `GARMIN_API_KEY_FILE` with `garmin`. The active list is `active_sources` in `/health` and `/api/status`. [Sources](sources.md#sources) |
| `APPLE_IMPORT_MAX_UPLOAD_BYTES` | Maximum Apple Health export file size in bytes (default 8 GiB, range 1 MiB–64 GiB) |
| `APPLE_IMPORT_MAX_UNCOMPRESSED` | Maximum Apple Health export XML size or total bytes decompressed by the ZIP reader (default 16 GiB, range 1 MiB–64 GiB) |
| `APPLE_RECEIVER_ENABLED` | Defaults to `false`. Enable the iPhone Health Auto Export REST receiver by selecting `apple` in `HEALTHOS_SOURCES` and configuring both settings below. |
| `APPLE_RECEIVER_TOKEN_FILE` | Dedicated bearer credential file. Defaults to unset. A configured file that is unavailable or invalid causes HTTP 503 on the active endpoint. |
| `APPLE_RECEIVER_ENDPOINT_URI` | Exact public HTTPS URL ending in `/webhooks/apple-health`. Defaults to unset. Requests must use this authority, the literal path and POST. |
| `APPLE_RECEIVER_MAX_BODY_BYTES` | Apple body limit in bytes, default 32 MiB (1–256 MiB). After authentication, the receiver checks the declared length and counts bytes as it reads the stream. Google settings have no effect on this limit. |
| `APPLE_RECEIVER_REQUESTS_PER_MINUTE` | Capacity of each per-worker Apple attempt budget, default 30 (1–1,000). Authorized and unauthorized attempts have separate fixed 60-second windows. The app returns 429 with `Retry-After` when the applicable budget fills. |
| `GARMIN_API_KEY_FILE`, `GARMIN_PULL_INTERVAL_MINUTES`, `GARMIN_LOOKBACK_DAYS` | Read-only pull from the Garmin Connect Personal API when `HEALTHOS_SOURCES` includes `garmin` (the key is read from a file, default `~/.config/garmin/connect-personal-api-key`; every 120 minutes outside 02:00–03:59 UTC; the last 3 days; see [Garmin Connect Personal API](garmin.md#garmin-connect-personal-api)) |
| `GARMIN_ACTIVITY_FILES_PER_RUN`, `GARMIN_ACTIVITY_FILE_INTERVAL_SECONDS` | Original activity-file downloads after each successful activity-list pull: at most this many activities per run (default `10`, 1–100) and this many seconds between two activities (default `5`, 1–300, on top of the client's one-second pacing); see [Original activity files](garmin.md#original-activity-files) |
| `GARMIN_ENABLED` | Older switch, read only when `HEALTHOS_SOURCES` is absent (default `false`); with `HEALTHOS_SOURCES` present it is ignored |
| `GARMIN_DEVICE_NAME` | What **Cihazlarım** calls the Garmin source (default `Garmin`; the Personal API exposes no device model) |
| `MAP_TILES_FILE` | Path of your own PMTiles basemap for the workout map, served from `GET /api/map/tiles.pmtiles` (default unset: the map draws the route without a basemap; read at start, the file itself can be replaced while running; Compose: `docker-compose.map.yml`; see [Workout map](maps.md#basemap)) |
| `SOURCE_PRECEDENCE_ACTIVITY`, `SOURCE_PRECEDENCE_HEALTH` | Which source is shown first when several report the same data: sport activities `GARMIN,FITBIT,HEALTH_KIT`, every other health metric `FITBIT,GARMIN,HEALTH_KIT` by default; the others stay visible as alternatives, nothing is summed; reverse a line to reverse the rule (see [Source precedence](source-precedence.md#source-precedence)) |
| `CODEX_BRIDGE_BIND_HOST`, `CODEX_BRIDGE_URL`, `CODEX_BRIDGE_TOKEN` | Optional Umay bridge address and token; manual launcher preserves configured URLs, service reads existing credentials. The launcher accepts as `CODEX_BRIDGE_BIND_HOST` only loopback, `docker0` and Compose `br-*` bridge addresses, never `0.0.0.0`. In production the URL must be `ws`/`wss` on loopback or the Docker host gateway, and a configured token must pass the [strength check](#secret-strength) (empty keeps Umay off). The URL is dialled as `wss://` to the bridge's TLS front ([details](../ARCHITECTURE.md#local-codex-chat-umay-bridge)) |
| `CODEX_BRIDGE_ALLOW_NON_LOCAL_BIND` | Read by the bridge launcher only (process environment or `.env`), default off. `1` lets `CODEX_BRIDGE_BIND_HOST` name an address that is neither loopback nor a Docker bridge, with a warning at every start; restrict port 8766 with the firewall. `0.0.0.0` stays refused |
| `HEALTHOS_ALLOW_LEGACY_SECRETS` | Default `false`. Keeps a secret that passes only the previous [strength](#secret-strength) rule, warning at every start, so an upgrade cannot stop an installation before its secrets are rotated. A secret below that rule is never accepted |

### Local plugin registry

A plugin that is not published in the public catalog, such as your own, can come from a local
directory. The directory holds `index.json` and `archives/<sha256>.tar.gz`, with the archive
digests the index names. Check the index with `healthos plugin check INDEX.json` first.

1. Make the directory, `archives/` and every file readable by UIDs 10001 (app) and 10002
   (migration helper), and unwritable by group and others, for example directories 0755 and
   files 0644. Do not use a symbolic link as the directory.
2. Set `HEALTHOS_PLUGIN_REGISTRY_HOST_DIR` in the deployment `.env` to its absolute host path and
   select `docker-compose.plugin-registry.yml` after `docker-compose.yml` and any other active
   overlays. `uv run python scripts/verify_configuration.py --env-file .env` checks the
   selection and the directory, including by mode bits that UIDs 10001 and 10002 (group 10001)
   can read the directory and `index.json` whoever runs it.
3. Recreate the stack. The overlay binds the directory read-only at
   `/srv/healthos-plugin-registry` into `app` and `plugin-migrations` and sets
   `HEALTHOS_PLUGIN_REGISTRY` to that path for both.

The catalog origin becomes the local directory; plugins already installed from another origin
need explicit re-enrollment under it ([plugin standard](../plugins/STANDARD.md#9-registry-and-installation-contract)). To publish a
new version, add its archive and write a new `index.json` with a higher `generation`; never
change or remove a version already listed (the refresh is refused with
`changed_release_history`). The directory is a trust root you choose: only put reviewed
archives in it.

### Plugin read sources

Create the inventory described in the [plugin standard](../plugins/STANDARD.md#operator-approved-read-source).
For Compose, set `HEALTHOS_PLUGIN_READ_SOURCE_INVENTORY_HOST_FILE` in the deployment `.env`
to the absolute host path of that regular file. The file must be owned by root or the app's
UID 10001, readable by UID 10001, and unwritable by group and others. For example, a root-owned
inventory can use mode 0644. Select `docker-compose.read-source.yml` alongside `docker-compose.yml`
and any other active overlays, then recreate the app. The overlay binds the existing inventory
read-only at `/run/healthos-read-source/inventory.json` and sets the application path to match.
Recreate the app after replacing the host file atomically. Save the canonical HTTPS source URL
in the plugin's Settings, enter its bearer, and approve the saved source.

The bearer belongs to the installed release. After a plugin update, or a removal and new
install, Settings shows the source as pending and the bearer as missing: enter the bearer again,
then approve the source again. Until then the plugin's source reads are refused.
Türkçe: Eklenti güncellendikten (ya da kaldırılıp yeniden kurulduktan) sonra Ayarlar kaynağı onay
bekliyor ve anahtarı eksik gösterir; anahtarı yeniden girin, sonra kaynağı yeniden onaylayın. O
zamana kadar eklentinin kaynak okumaları reddedilir.

#### Private CA for a read source

A read source trusts only the image's system certificate store. `SSL_CERT_FILE` and
`SSL_CERT_DIR` are ignored on purpose, so the environment cannot change whom it trusts. If the
source's certificate comes from your own certificate authority, give that CA to read sources
alone; do not replace the image's CA bundle, which would change trust for every HTTPS call.

1. Save the CA certificate (or a short chain of CA certificates, at most 8) as one PEM file with
   only `CERTIFICATE` blocks; no private key. Every certificate must be a CA certificate, and
   the file should contain the self-signed root of the source's chain and only currently valid
   certificates (see *What an intermediate alone does* below).
2. Make it owned by root or UID 10001, readable by UID 10001 (for example root-owned with mode
   0644) and unwritable by group and others, with a single name (no hard link). Every directory
   from `/` down to the file must be owned by root or UID 10001 and be reached without a
   symbolic link or `..`; the file's own directory must also be unwritable by group and others,
   and a directory above it may be writable by others only if root owns it and its sticky bit is
   set (as `/tmp` is). The checks walk the path one open directory at a time and read the file
   through the directory they checked, so nothing can be swapped in between. On Linux,
   `/etc/healthos/` qualifies. On macOS, `/etc`, `/tmp` and `/var` are symbolic links: use
   `/private/etc/healthos/`; a path in a home folder (owned by your own account) is refused for
   Compose.
3. Set `HEALTHOS_PLUGIN_READ_SOURCE_CA_HOST_FILE` in the deployment `.env` to its absolute host
   path, select `docker-compose.read-source-ca.yml` after `docker-compose.read-source.yml`, then
   recreate the app. Run `uv run python scripts/verify_configuration.py --env-file .env` before
   recreating it.

**Preflight refusal and run-time warning.** The verifier is the preflight. It applies the app's
own rules to the host file with UID 10001 as the reader, judges by mode bits whether UID 10001
(group 10001) can read the file even when you run it as root, reads the file once, and prints an
`ERROR` and exits non-zero for every refusal. It also refuses three conditions the app accepts:
an expired CA (`read_source_ca_expired`), one not yet valid (`read_source_ca_not_yet_valid`) and
a file without a self-signed root (`read_source_ca_no_root`). On acceptance it prints a `NOTICE`
with the certificate count and the file's SHA-256. Nothing records or compares that digest
later: compare it yourself with the `PLUGIN_READ_SOURCE_CA_ADDED` line the app logs at start.
Without Compose, run as root, the verifier cannot know the app's user and says that read access
is unverified. Access control lists are not evaluated, and only the image's own group (10001)
is counted: a file readable solely through a supplementary group that an overlay adds is refused.

**What an intermediate alone does.** A file holding an intermediate CA without its root is
refused by the preflight, but the app accepts it and only warns. With the image's Python 3.12
it then anchors a chain only if the intermediate's own root is in the system store (OpenSSL
completes the chain from there); otherwise every handshake whose chain needs that CA fails. With Python 3.13 or later
the transport sets partial-chain verification, so the intermediate becomes a trust anchor by
itself and vouches for every certificate it signs, without its root.

**How far the CA reaches.** A CA in this file can vouch for any host name, public ones
included, but only to the read-source transport; where that transport connects is still limited
by the approved endpoint, the stack inventory and the pinned private address. To limit the names
themselves, use a CA with name constraints, which OpenSSL enforces.
Türkçe: Bu dosyadaki bir CA, herkese açık olanlar dahil her ana bilgisayar adı için kefil
olabilir, ama yalnız okuma kaynağı taşıyıcısına; taşıyıcının nereye bağlandığını yine onaylı
adres, yığın envanteri ve sabitlenmiş özel adres sınırlar. Adları da sınırlamak için ad kısıtlı
(name constraints) bir CA kullanın; OpenSSL bu kısıtı uygular.

The app reads the file once at start. On acceptance it logs `PLUGIN_READ_SOURCE_CA_ADDED` with
the same count and digest; on refusal it logs `PLUGIN_READ_SOURCE_CA_REFUSED` with the reason,
and every read-source read fails with `transport_failed` until the file is fixed and the app is
recreated. An accepted file that is expired, not yet valid or lacks its root is a run-time
warning, not a refusal: the app logs `PLUGIN_READ_SOURCE_CA_WARNING` with the same codes and
keeps the file. An expired or not yet valid CA then fails every handshake whose chain needs it; a file without its
root behaves as described under *What an intermediate alone does*. If the inventory is not configured, the app does not read the file and logs
`PLUGIN_READ_SOURCE_CA_UNUSED`. Hostname, validity and chain checks are unchanged. Provider APIs, webhooks, the
plugin catalog, plugin egress and updates never use this file. Without Compose, set
`HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE` to the file's absolute path instead.

### Apple phone receiver

Create the bearer with `healthos apple-token --file <private-file>`. The command writes a
mode-0600 file and prints a confirmation. `--rotate` atomically replaces an existing file.
Set the Health Auto Export REST automation's `Authorization` header to `Bearer <token>`
using the contents of that file. The receiver rejects a file containing the UI credential
or the Google webhook credential.

For Compose, select `docker-compose.apple.yml` along with the base file. Set
`APPLE_RECEIVER_TOKEN_HOST_FILE` to the operator-owned file path and give the container user
read access. On Linux, a UID-10001-owned file can keep mode 0600. A host group can instead
have read access with mode 0640 and its numeric GID in `APPLE_RECEIVER_TOKEN_HOST_GID`.
The overlay sets `APPLE_RECEIVER_TOKEN_FILE` to `/run/secrets/apple-receiver-token`.
The bind is read-only and Compose must find the file at the configured host path.
Recreate the app container after atomic replacement of the host file so the bind sees the
new inode. Reapply group-readable ownership and mode if using a shared group.

Stage the exact HTTPS ingress with the same authority and path. The ingress renderer accepts
an explicit `--apple-endpoint`. Omit `--google-endpoint` when deploying only Apple.
Preserve the Host header. Cloudflared matches host and path, and the application
checks the method, exact path and authority. The default ingress stays closed to
phone deliveries. [Tunnel configuration](../CLOUDFLARE_TUNNEL.md#stage-the-apple-phone-receiver)

The [Apple phone receiver reference](apple.md#phone-receiver) describes the limits,
processing order and retry responses.

### Secret strength

In production the app refuses to start, naming the setting, when `APP_UI_TOKEN`, a configured
`CODEX_BRIDGE_TOKEN`, (with `google`) `GOOGLE_HEALTH_WEBHOOK_AUTHORIZATION` or the password in
`DATABASE_URL` (under Compose `POSTGRES_APP_PASSWORD`, or `POSTGRES_PASSWORD` while the app or
`migrate` connects as the owner) is weaker than a generated secret (`app/core/secret_strength.py`). Each must be at least 32 characters, not counting a
`Bearer ` or `Basic ` prefix; have at least 2.5 bits of entropy per character; not be one unit
repeated (`password` four times) or a word repeated behind changing numbers or separators; not be
mostly consecutive characters (`abcdef…`, `87654…`); and not contain a common password (`password`,
`passw0rd`, `qwerty`, `letmein`, `iloveyou`, `changeme`, in any case). `APP_UI_TOKEN` must also be
32–512 printable ASCII characters without spaces. The values are never printed.
`secrets.token_urlsafe(32)` and `secrets.token_hex(32)` pass, `token_hex(16)` (32 characters) is
the shortest generated value that can, and the 16 characters of `token_hex(8)` do not. A long password chosen by a person can still pass, so
generate the value.

The previous rule asked for 16 characters and had no password list. A secret that passes only that
rule stops startup with a message naming it and the option below; with
`HEALTHOS_ALLOW_LEGACY_SECRETS=true` it is kept, with a warning at every start, until you replace it.
A secret that fails the previous rule too is never accepted. The Umay bridge launcher applies the
same rule to `CODEX_BRIDGE_TOKEN` and reads the same option.

Generate an encryption key locally and put it only in `.env`.

**Cross-platform command (prints a new secret; store it immediately):**

```bash
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```
