# HealthOS reference — Command-line interface

Part of the [technical reference](../REFERENCE.md).

Run `healthos` inside the container (`docker compose exec app healthos …`) or in the native
environment. The deprecated former name of the command is described in
[DEVELOPMENT.md](../DEVELOPMENT.md#repository-map).

This page lists only the commands this reference documents, in the reference's own words, with a
link to where each one is described. It is not a complete option reference.

An unexpected failure prints only `Komut tamamlanamadı. Hata türü: <class>` on stderr and exits 1; the
log entry goes through the same secret redaction as the server's logs. Google commands stop with
`Bu kurulumda Google kaynağı kapalı.` (exit 1) and the Garmin commands with
`Garmin entegrasyonu bu çalışma zamanında yok.` (exit 2) when their source is not in `HEALTHOS_SOURCES`.

| Command | What the reference says | Described in |
|---|---|---|
| `healthos probe --days 30` | Metadata-only capability probe: requests at most one recent point per configured type and reports accessibility, timestamps and top-level field names without returning health values or writing health records; the raw response is kept in the response archive | [OAuth and Google Health setup](setup.md#oauth-and-google-health-setup) |
| `healthos sync`, `healthos sync <data type>` (for example `sync steps`, `sync sleep`) | Writes retrieved records to the configured database | [OAuth and Google Health setup](setup.md#oauth-and-google-health-setup), [Incremental sync](sync.md#incremental-sync) |
| `healthos status` | Local status: lists, among others, what the identity reconciler leaves to the owner (`identity_reconcile`, `identity_review_suggested`, deferred deletions) and `failed_nights` | [Record identity](identity-and-versions.md#record-identity), [Reconciliation](reconciliation.md#reconciliation) |
| `healthos backfill` (`--data-type <type>`, `--reset-abandoned`) | Starts a persisted backfill and waits; `--reset-abandoned` requeues abandoned windows, then runs | [Historical backfill](sync.md#historical-backfill) |
| `healthos reconcile --days N` | Runs reconciliation manually, for example `--days 7` or `--days 90` | [Reconciliation](reconciliation.md#reconciliation) |
| `healthos verify` | Integrity verification: checks the protective triggers, recalculates payload hashes and checks versions, links and chains; exits 1 on any finding | [Integrity verification](data-safety.md#integrity-verification) |
| `healthos identity-backfill` (`--incremental`, `--dry-run`, `--batch-size`, `--after`) | The reconciler: the only place that decides chains, and it links what it decided | [Record identity](identity-and-versions.md#record-identity) |
| `healthos identity-decide` (`link`, `reject`, `confirm`, `distinct`, `not-distinct`; `--dry-run`, `--data-type`) | Deciding by hand; each decision is appended to `raw_source_decisions` and applied at once | [Record identity](identity-and-versions.md#record-identity) |
| `healthos identity-sources --data-type <type>` | Lists the sources with their fingerprints, spans, devices, chains, decisions and open cases | [Record identity](identity-and-versions.md#record-identity) |
| `healthos history` (`--data-type <type>`, `--since`, `--limit`, `--id`, `--no-payload`) | Lists versions from the command line (JSON, oldest version first; no secrets; payloads are included unless `--no-payload`), with source-deletion events next to the versions | [Raw record versions](identity-and-versions.md#raw-record-versions), [Source deletion events](data-safety.md#source-deletion-events) |
| `healthos import-versions --from-db <database>` | Reads a restored dump and merges each record's dump rows into its timeline; `--dry-run` reports what it would skip | [Recovering versions from old dumps](identity-and-versions.md#recovering-versions-from-old-dumps) |
| `healthos responses` (`--data-type`, `--since`, `--limit`, `--context`) | Lists stored Google responses: metadata, newest first | [Verbatim Google responses](data-safety.md#verbatim-google-responses) |
| `healthos export-response <id>` (`--output <file>`) | Writes the exact stored bytes of a response, metadata on stderr; refuses (exit 1) when the bytes no longer match their SHA-256 | [Verbatim Google responses](data-safety.md#verbatim-google-responses) |
| `healthos rejections` (`--element <id>`, `--ack <id>`) | Lists rejected records (newest first, metadata only, with the ack in force), prints the parsed record of a rejection, or acknowledges rejections up to an id | [Records jsonb cannot hold](data-safety.md#records-jsonb-cannot-hold) |
| `healthos webhook-readiness` | Run before subscriber registration; reports only booleans and never prints the endpoint authorization value | [Webhooks](webhooks.md#webhooks) |
| `healthos webhook-status` | Part of the local status checks of the tunnel receiver; `webhook_silent` tells whether notifications stopped while the scheduled catch-up kept finding data | [Cloudflare Tunnel receiver](webhooks.md#cloudflare-tunnel-receiver-deployed), [silence](webhooks.md#silence-while-google-holds-data) |
| `healthos webhook-replay-pending` | Retries stored `pending` and `failed` webhook elements; completed elements are not re-fetched | [Cloudflare Tunnel receiver](webhooks.md#cloudflare-tunnel-receiver-deployed) |
| `healthos google-rebind --confirm-account-change` | Deliberately changes the Google account: prompts for the new account's refresh token (hidden), verifies it and appends a credential version and, for a different account, a `google_account_rebind_events` row; the archive is kept. Without the flag it exits 2 | [OAuth and Google Health setup](setup.md#oauth-and-google-health-setup) |
| `healthos garmin-status` | Enabled, key file present, last success/error, per kind | [Garmin Connect Personal API](garmin.md#garmin-connect-personal-api) |
| `healthos garmin-pull` (`--kind <kind>`) | One incremental run | [Garmin Connect Personal API](garmin.md#garmin-connect-personal-api) |
| `healthos garmin-backfill --since <date>` (`--until`, `--dry-run`, `--kind`) | Chunks the range per kind by its limits and keeps a checkpoint per kind | [Garmin Connect Personal API](garmin.md#garmin-connect-personal-api) |
| `healthos apple-import PATH` | Import the Health app's export ZIP or XML | [Apple Health CLI](apple.md#cli) |
| `healthos apple-status` | Show Apple Health file import and phone receiver status as JSON | [Apple Health CLI](apple.md#cli) |
| `healthos apple-normalize` (`--since YYYY-MM-DD`) | Replay the latest record versions from the Apple archive | [Apple Health CLI](apple.md#cli) |
| `healthos apple-replay-pending` | Process stored Apple phone deliveries awaiting a receipt | [Apple Health CLI](apple.md#cli) |
| `healthos apple-token [--file PATH] [--rotate]` | Create a mode-0600 phone receiver token file without printing the token. With no `--file`, use `APPLE_RECEIVER_TOKEN_FILE`. `--rotate` atomically replaces the file. | [Apple phone receiver](apple.md#phone-receiver) |

## Plugin commands

Run `healthos plugin --help` for the command group. The authoring commands work offline
with the installed HealthOS CLI. Creating and sharing projects use local Git. See the [plugin standard](../plugins/STANDARD.md).

| Command | Effect |
|---|---|
| `plugin new PLUGIN DESTINATION --repository URL` | Creates a starter project with tests and a local Git release tag. |
| `plugin check PATH` and `plugin check INDEX.json` | Checks a plugin project or a registry index against the host contract. |
| `plugin share PATH --tag TAG` | Opens a prefilled issue for the author to review and submit. Prints the link when piped or when a browser is unavailable. |
| `plugin token PLUGIN SECRET` | Generates a token and prints it once. Use `--file PATH` to adopt a private source file and `--rotate` to rotate. |
| `plugin import PLUGIN HANDLER PATH` | Streams a local file to its registered importer, with progress on stderr and a JSON summary on stdout. |
| `plugin status PLUGIN` and `plugin replay PLUGIN --since YYYY-MM-DD` | Shows receiver and import status, or rebuilds projections from archived records starting at the given UTC date. |
| `plugin umay-catalog` | Prints the exact Umay tool catalog of the active plugin releases on stdout and its `sha256=` on stderr, for `HEALTHOS_UMAY_PLUGIN_CATALOG` and its pin ([deployment](../DEPLOYMENT.md#9-optional-the-umay-bridge)). Refused in safe mode. |
| `plugin safe-mode`, `plugin disable PLUGIN` and `plugin remove PLUGIN` | Selects safe boot or requests recovery through the core lifecycle. |
| `plugin serve` and `plugin dev PATH` | Requests a loopback server from the supervisor. Development mode accepts a trusted local project. |

The operator and server commands require a configured plugin runtime or supervisor.
Without that binding they exit with `plugin_runtime_unavailable`.

## Theme commands

| Command | Effect |
|---|---|
| `theme add FILE [ID]...` | Installs every theme of a `themes.json` file, or only the named ones, without a network or the database; `-` reads standard input. The checks are the store's. All are installed or none: one refused theme stops the run, and a storage failure undoes it or names the themes that stayed changed. `--downgrade` also replaces a newer installed version. Prints the installed ids and versions as JSON; a refusal names every broken rule by its number in the [theme standard](../plugins/THEMES.md#the-rules). |
| `theme list` | Prints the installed themes with their versions as JSON, and under `unusable` the ids of damaged copies that are not served. |
| `theme remove ID...` | Removes installed themes, damaged copies included; the [way out](../plugins/THEMES.md#when-a-theme-makes-the-page-unusable) of a theme that makes the page unusable. None is removed when one is not installed (exit 2). The stored choice in the database stays. |

Run these commands as the service's own user; another account is refused with
`theme_storage_unavailable` (exit 1) and changes nothing.
