# Runbook

Routine operations for the deployment in [DEPLOYMENT.md](DEPLOYMENT.md). Commands run on the server in
`/opt/healthos` unless stated otherwise. API calls need the UI token:

```sh
TOKEN="$(sed -n 's/^APP_UI_TOKEN=//p' .env)"
api() { printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" | curl --config - -fsS "http://127.0.0.1:8000$1"; }
```

Before anything that rebuilds or migrates: take a backup (`make backup`; it reads
`/etc/healthos/backup.env` and reruns itself with `sudo` when that file or `backups/` is root-only,
so it may ask for your password) and note the current Alembic revision
(`docker compose exec app alembic current`). On macOS or a Linux installation under your own
user, `make backup` needs your key file
([how](#upgrade-to-0063-with-services-stopped)). Examples assume `APP_PORT=8000`; only
the host side of the published port changes when you set another.

## Update the application

Read the release's CHANGELOG entry first: an update can need extra steps, as the update from
v0.3.0 does ([Upgrade to 0063 with services stopped](#upgrade-to-0063-with-services-stopped)).
Run the Git update with `sudo` on a root-owned checkout. A checkout made by the installer or with
`git clone --branch` sits on a release tag, where `git pull` refuses: check out the new tag. A
checkout on a branch pulls.

```sh
make backup
git symbolic-ref -q --short HEAD         # prints the branch; nothing on a tag checkout
git fetch --tags && git checkout vX.Y.Z  # a tag checkout: the release you update to
git pull --ff-only                       # a branch checkout instead
docker compose up -d --build        # migrate must exit 0 before app starts
docker compose ps
api /health
```

Recreating the app interrupts the webhook for a few seconds; Google retries failed deliveries.

**After every update, on a host that uses them:**

```sh
# Backup timer: the units live outside the checkout. Needs systemd 247+.
sudo install -m 644 deploy/systemd/healthos-backup.service deploy/systemd/healthos-backup.timer \
  deploy/systemd/healthos-backup-failure.service /etc/systemd/system/
sudo systemctl daemon-reload

# Umay bridge: its project dependencies, then its process.
sudo env UV_PYTHON_INSTALL_DIR=/opt/healthos/.python uv sync --frozen --no-dev
sudo systemctl restart healthos-bridge
```

Without the service, stop and relaunch the bridge by hand ([Restart the Umay bridge](#restart-the-umay-bridge)).
The bridge fixes its policy, RPC filter and persona when it starts and they are fingerprinted, so a bridge
left running from older code does not match the updated app: Umay refuses to chat and the log
says `refused: bridge not verified under the current policy; restart the bridge with scripts/start_codex_bridge.py`. The rest of HealthOS
is unaffected.

Updating a deployment that predates the backup metadata mount (`BACKUP_STATUS_HOST_DIR`,
default `./backup-status`): create the directory once before `docker compose up`, so it
starts with the deploy user and is not created by Docker:

```sh
sudo install -d -m 755 -o "$(id -u)" backup-status
```

Use the absolute `BACKUP_STATUS_HOST_DIR` if it differs. If the directory is missing, Compose
creates it owned by root (`create_host_path`) and the app still
starts. The backup unit takes both `backups` and `backup-status` for root before every run
([details](DEPLOYMENT.md#8-encrypted-backups)), so no `chown` is needed either way. `GET /health/backup`
reports `missing` until the next backup run.

### Existing installations: migrate before updating

An installation from before the application database role and the `healthos.localhost` login
address needs these steps once, in this order:

1. Run `make backup`, then check the current database role ([Application database role](#application-database-role)).
2. Set `POSTGRES_APP_USER=healthos_app` and a generated `POSTGRES_APP_PASSWORD` in `.env`; remove any
   owner/privileged role membership before provisioning.
3. Validate existing secrets against the [production requirements](DEPLOYMENT.md#3-fill-in-env).
   Keep the previous service and configuration until restricted credentials are available.
4. Build and start (`docker compose build app`, `docker compose up -d`); confirm the app uses
   `healthos_app` and `/health` has no `database_role_*` reason.
5. Reopen `healthos.localhost:8000` and log in, keep an explicit existing `GOOGLE_REDIRECT_URI` in
   `.env` or register the new `http://healthos.localhost:8000/auth/google/callback` default in
   Google Cloud Console first, and restart the host bridge after the update
   ([Restart the Umay bridge](#restart-the-umay-bridge)).

The managed `migrate` service checks both restricted role settings before starting Alembic.
Missing or invalid settings stop the service before any schema or revision change. Correct
them in `.env` and rerun `docker compose up -d`. Role creation and database privilege
checks run after migration in `provision-app-role`.

### Upgrade from v0.2.2

After upgrading from v0.2.2 (to 0.2.2.1 or later), Google sync pauses until you use "Connect Google" once for fresh offline
consent. Pre-upgrade tokens cannot be read even with the same root. Records and backups are preserved.

Existing installations also need both restricted login settings for managed Compose. Check the
[application database role](#application-database-role) before cutover, then
[restart the Umay bridge](#restart-the-umay-bridge).

Before upgrading, check the [application login](#application-database-role). Production rejects
owner or privileged role membership (including manual `GRANT health TO healthos_app`) and
privileged attributes. Compose provisioning rejects those memberships and resets the attributes
on every `up`.

#### Upgrade from v0.2.2–v0.2.5

Before switching releases, take a backup and check the current revision using the installed
release:

```sh
make backup
docker compose exec app alembic current
```

These releases carry an Apple revision even on installations that never imported Apple
Health data. Run the regular online upgrade. It translates a single historical Apple stamp
from `a001` through `a009` to its corresponding core revision after checking the archive.
The migration log shows both revision IDs. [Historical stamp mapping](MIGRATIONS.md#historical-apple-stamps)

The four Apple tables must have their original definitions and append-only guards.
On PostgreSQL, all three Apple ID sequences must be logged. Only
`20261107_a001` also accepts an entirely absent archive because older installations used
that ID for an empty placeholder. If a historical stamp is unknown, shares the version table
with another row, or has an incomplete or changed archive, the upgrade stops before writing.
Keep the existing installation and backup if the upgrade stops. Do not manually change the stamp.

A database on the core bridge `20261109_p001` or the merged core line follows the same online
procedure. If its online upgrade plan includes `20261125_0048_apple_core`, the upgrade checks
the archive before the first write or commit. It refuses a partial or changed archive
with the starting revision, schema and rows intact. Revision `0048` repeats the check before
adopting an intact archive and creates the four tables if all are absent. Upgrades to earlier
targets, downgrades, read-only commands and offline SQL skip this preflight.
[Apply migrations](#apply-migrations) · [Apple archive migration](MIGRATIONS.md#apple-archive--20261125_0048_apple_core)

## Apply migrations

Migrations in `migrations/versions/` run once in the `migrate` service on `compose up`, as the
schema owner; app restarts do not migrate, and they log to `docker compose logs migrate`, not `app`
(`Running upgrade ...`). `migrate` has `restart: "no"`, so a failed attempt is retried only when you
run `docker compose up -d` again. Standalone images can opt into the old behavior with
`HEALTHOS_MIGRATE_ON_START=1`, which needs an owner-role `DATABASE_URL`. To inspect revisions or retry a failed
update (the app's role can read the revision, but only the owner can change the schema, so run
`upgrade` and `downgrade` through `migrate`):

```sh
docker compose exec app alembic current
docker compose exec app alembic heads
docker compose run --rm migrate
```

If migration fails, app startup is blocked; inspect `docker compose logs migrate`, then retry.
Online PostgreSQL migration commands that can write are serialized per database. If another
migration is running, wait for it to finish before retrying. An overlapping invocation
gives up after 30 seconds without writing.
Migrations are additive (no destructive `DROP` outside `downgrade()`); some downgrades cannot fully
undo PostgreSQL enum additions, so roll back with a restore rather than `alembic downgrade` on the
live archive ([Going back to v0.3.0](#going-back-to-v030) shows one). A downgrade that would lose rows [refuses](MIGRATIONS.md#downgrades-that-would-lose-data-are-refused).

### Upgrade to 0063 with services stopped

The update path above runs every pending migration on `docker compose up`, and nothing checks
first that the services are stopped: no setting or automatic check keeps a normal update from
starting
[`20261213_0063_daily_validity`](MIGRATIONS.md#daily-validity-method-generation--20261213_0063_daily_validity)
on a serving installation. With a rebuilt image, Compose replaces the `app` and
`plugin-migrations` containers before it starts `migrate`, so those two are stopped by then. It
does not stop anything else that holds a connection: a container left from an earlier
`COMPOSE_FILE` selection (an orphan), a standalone container of the image, or another client
such as an open `psql`. For the update that brings this revision, stop the services and run
the migration by hand, in this order. From v0.3.0 this update runs `0054` to `0063` in one
transaction. If you keep packages exported by `healthos export-package`,
record first which software wrote them: this version refuses to replay a package with daily
context `/1`, the package names no commit, and `git pull` and `docker compose build app` replace
both the checkout and the app image
([packages written before 0063](reference/export.md#packages-written-before-0063-daily-context-1)).
The first two lines below record today's checkout and image: they are only candidates for the
writer, unless you know that nothing was pulled or rebuilt since the packages were exported.

```sh
git rev-parse HEAD                             # if you keep packages: a candidate for their writer
docker image tag healthos-app:latest healthos-app:before-0063   # its image (your project name)
make backup                                    # the way back from this revision; key: see below
docker compose exec app alembic current        # expect 20261128_0053_pending_misses (v0.3.0)
docker compose stop app plugin-migrations      # nothing may write while 0063 runs
git fetch --tags && git checkout v0.3.1         # a checkout on a branch: git pull --ff-only
docker compose build app
docker compose run --rm migrate 2>&1 | tee migrate-0063.log   # runs every pending revision; keeps its output
docker compose run --rm --no-deps -T migrate alembic current   # expect 20261213_0063_daily_validity
docker compose up -d --wait                    # returns once the app answers
api /health
```

`make backup` finds its key only in `/etc/healthos/backup.env` or `/etc/healthos/backup.key`,
where a system installation on Linux keeps it. On macOS, and on Linux when HealthOS was installed
under your own user, the installer put the key elsewhere and `make backup` stops with
`backup: no backup key: …`; nothing is written. Give it the key file listed for your platform in
[Backups](INSTALL.md#backups), for example on macOS:

```sh
BACKUP_KEY_FILE="$HOME/Library/Application Support/HealthOS/backup.key" make backup
```

If you never set up backups, create a key first (`age-keygen -o <file>`, kept with a copy off the
host) and pass that file the same way. Do not go on without a backup: once 0063 has run it is
the only way back ([Going back to v0.3.0](#going-back-to-v030)).

A checkout made by the installer or with `git clone --branch` sits on a release tag, where
`git pull` refuses; check out the new tag instead. On a development build
expect 20261211_0062_plugin_no_replace before the stop; then `migrate` runs 0063 alone. Re-run the
installer afterwards only if you want its other steps (new `.env` settings, scheduled jobs); its
`docker compose up -d --build` then finds nothing left to migrate.

**From v0.2.2 to v0.2.5** three things differ. These releases have no `plugin-migrations` service,
so the stop line above fails with `no such service: plugin-migrations`: run
`docker compose stop app` instead. `alembic current` shows an older revision (on v0.2.2
`20261107_a001`). And `migrate` needs the application role first: set `POSTGRES_APP_USER` and
`POSTGRES_APP_PASSWORD` in `.env` as in
[Existing installations: migrate before updating](#existing-installations-migrate-before-updating);
without them it stops with `provision-app-role: managed deployments require a separate application
role and password` and changes nothing. With them, the same run goes through every revision up to
0063 and translates the old Apple stamp
([Upgrade from v0.2.2–v0.2.5](#upgrade-from-v022v025)).

Its table locks are requested with NOWAIT: any session holding a conflicting lock (a locking
read, a maintenance command such as `VACUUM` or `ANALYZE`, a lock taken by hand) makes the upgrade
fail instead of waiting. Plain reads (ACCESS SHARE) do not
conflict. Autovacuum can be such a holder: its lock on one of these tables conflicts, and a NOWAIT
request does not wait for it to give way, so a refusal right after the services stop is possible
on a busy archive. From v0.3.0 the message depends on which table is locked:

- Most of these tables (steps, sleep sessions, resting heart rate, HRV, oxygen saturation, the
  Garmin tables, manual measurements, the raw archive) are locked first by
  `20261204_0058_selected_dirty` or `20261204_0059_selected_inputs`. That revision tries again for
  30 s and then stops; the last line of the long error is
  `RuntimeError: 20261204_0058_selected_dirty could not lock the invalidation tables within 30s`
  (or the same line naming `20261204_0059_selected_inputs`).
- A lock on `derived_days` is met by 0063 itself, which stops at once with SQLSTATE `55P03`:
  `could not obtain lock on relation "public.derived_days"`.

On this update either refusal changes nothing: wait a minute and run
`docker compose run --rm migrate` again; `SELECT pid, query FROM pg_stat_activity WHERE datname =
'health'` (in `docker compose exec postgres psql -U health -d health`) shows who still holds a
session. On an upgrade across several revisions, a revision that commits on its own (such as
`20261116_0041_reader_indexes`) may already be committed; the next run continues from there.
During a cold restore it is different: the restore is committed before the migration runs, so a
refused upgrade stops the recovery with the staged target and its private journal kept, and a
second `into-empty` into the same installation is refused. Do not repeat the load: follow the
failure paragraph of [Recover onto a new machine](#recover-onto-a-new-machine) and start any new
attempt in a fresh project. A failed recovery drill cleans up its own copy. Neither
meets automatic vacuum as the holder: a recovery keeps it off until its migrations end ([what the
terminal says about a lock](#size-time-and-the-spool-directory)).

While 0063 runs, writes and the first read of an uncached day wait for it. On the maintainer's
development machine the whole upgrade from v0.3.0 took 0.7 to 1.3 s on invented archives of one,
three and six years and on one with 1.58 million step rows; slower disks were not measured, so
keep the services stopped until `alembic current` shows the new revision. `migrate` writes one
line per backfill batch, and on failure its error, to the terminal only: `run --rm` removes the container with its log, so
`docker compose logs migrate` does not show this run, and the pipe hides its exit status. Keep
`migrate-0063.log`; the `alembic current` line after it tells whether 0063 ran. If `migrate`
fails, the database is unchanged at the revision it started from (`0053` from v0.3.0, `0062`
from a development build) and the app stays stopped; read `migrate-0063.log` and
[A refused upgrade](MIGRATIONS.md#daily-validity-method-generation--20261213_0063_daily_validity),
then run `docker compose run --rm migrate` again. After the upgrade every day is built again
under the new methods on its first read, and a Umay `baseline`, `analyze`, `relationship`,
`sleep` or `intraday` cursor (other than a heart-rate-only `intraday` one) issued before it
returns `stale_cursor`: start that read again.

### Going back to v0.3.0

**After a refused migration** the database is still at `20261128_0053_pending_misses`, so v0.3.0
runs on it as it is:

```sh
git checkout v0.3.0
docker compose up -d --build
docker compose exec app alembic current        # expect 20261128_0053_pending_misses
docker compose exec app healthos verify        # exit status 0
```

**After a successful migration** v0.3.0 cannot run on the upgraded database: its `migrate` stops
with `Can't locate revision identified by '20261213_0063_daily_validity'` and the app does not
start. The only way back is the backup you took before the upgrade; a backup taken after it is at
0063 as well. Going back loses everything written after that backup: synced records, imports,
manual entries, sleep choices and journal entries. HealthOS has no command for this; these are
the steps that were rehearsed. They never delete the upgraded database.

```sh
docker compose stop app plugin-migrations      # nothing may write
bash scripts/restore.sh backups/health-<stamp>.dump.age health_v030   # the backup from before the upgrade
docker compose exec -T postgres psql -U health -d postgres \
  -c 'ALTER DATABASE health RENAME TO health_0063' -c 'ALTER DATABASE health_v030 RENAME TO health'
git checkout v0.3.0
docker compose up -d --build
docker compose exec app alembic current        # expect 20261128_0053_pending_misses
docker compose exec app healthos verify        # exit status 0
```

- `restore.sh` loads the backup into a new database, `health_v030`, beside the live one. It needs
  the backup key the same way as `make backup` (on macOS, for example,
  `BACKUP_KEY_FILE="$HOME/Library/Application Support/HealthOS/backup.key" bash scripts/restore.sh …`)
  and free disk of at least the live database's size. It then stops with an error, which is
  expected here: `schema version mismatch: restored [20261128_0053_pending_misses], live
  [20261213_0063_daily_validity]. … Scratch database 'health_v030' was kept; live data was not
  changed.` Go on with the next line.
- The two renames put the restored copy in place and keep the upgraded database as `health_0063`.
- Check v0.3.0 before anything else: `alembic current` and `healthos verify` as above, then open
  the Overview and look at a few days you know. Keep `health_0063` at least until then: it holds
  everything written since the backup and is your way forward again. It stays in the same Docker
  volume and takes disk space until you drop it.

### Migration notes by revision

Notes on every revision from `20261020_0010` on (what it changed, locks, rollback), and on the [refusal of downgrades that lose data](MIGRATIONS.md#downgrades-that-would-lose-data-are-refused), are in [Migration notes](MIGRATIONS.md). Old links to this page still land here:

| Revision and topic | Notes |
| --- | --- |
| <a id="20261020_0010-raw_json-json--jsonb"></a>20261020_0010 (raw_json json → jsonb) | [20261020_0010](MIGRATIONS.md#20261020_0010-raw_json-json--jsonb) |
| <a id="20261020_0011-raw-versions-verbatim-responses-delete-guards"></a>20261020_0011 (raw versions, verbatim responses, delete guards) | [20261020_0011](MIGRATIONS.md#20261020_0011-raw-versions-verbatim-responses-delete-guards) |
| <a id="rolling-back-the-application-after-20261020_0011"></a>Rolling back the application after 20261020_0011 | [Rolling back the application after 20261020_0011](MIGRATIONS.md#rolling-back-the-application-after-20261020_0011) |
| <a id="20261021_0012-record-identity-source-chains-superseded-duplicates"></a>20261021_0012 (record identity, source chains, superseded duplicates) | [20261021_0012](MIGRATIONS.md#20261021_0012-record-identity-source-chains-superseded-duplicates) |
| <a id="20261024_0013-analytics-views-count-what-every-reader-counts"></a>20261024_0013 (analytics views count what every reader counts) | [20261024_0013](MIGRATIONS.md#20261024_0013-analytics-views-count-what-every-reader-counts) |
| <a id="20261024_0014-test-entry-flags-on-manual-measurements"></a>20261024_0014 (test-entry flags on manual measurements) | [20261024_0014](MIGRATIONS.md#20261024_0014-test-entry-flags-on-manual-measurements) |
| <a id="coverage-and-retrieval-receipts--20261025_0015"></a>Coverage and retrieval receipts — 20261025_0015 | [Coverage and retrieval receipts — 20261025_0015](MIGRATIONS.md#coverage-and-retrieval-receipts--20261025_0015) |
| <a id="reconciliation-difference-history--20261025_0016"></a>Reconciliation difference history — 20261025_0016 | [Reconciliation difference history — 20261025_0016](MIGRATIONS.md#reconciliation-difference-history--20261025_0016) |
| <a id="signed-webhook-bodies-jsonb-cannot-hold--20261031_0021"></a>Signed webhook bodies jsonb cannot hold — 20261031_0021 | [Signed webhook bodies jsonb cannot hold — 20261031_0021](MIGRATIONS.md#signed-webhook-bodies-jsonb-cannot-hold--20261031_0021) |
| <a id="google-records-jsonb-cannot-hold--20261102_0023"></a>Google records jsonb cannot hold — 20261102_0023 | [Google records jsonb cannot hold — 20261102_0023](MIGRATIONS.md#google-records-jsonb-cannot-hold--20261102_0023) |
| <a id="deferred-derived-day-invalidation--20261108_0028"></a>Deferred derived-day invalidation — 20261108_0028 | [Deferred derived-day invalidation — 20261108_0028](MIGRATIONS.md#deferred-derived-day-invalidation--20261108_0028) |
| Google heart chart packets — 20261114_0036 | [Google heart chart projection](reference/heart-projection.md#maintenance) |
| Google step packets — 20261128_0050 | [Google step packets](reference/heart-projection.md#google-step-packets) |
| Raw record sightings — 20261128_0051 | [Raw record sightings](MIGRATIONS.md#raw-record-sightings--20261128_0051_raw_seen), then the one-time [reorganization](#reorganize-the-raw-archive-once) |

Applying a revision needs nothing beyond [Update the application](#update-the-application) unless its notes say otherwise; `20261020_0011` and `20261031_0021` stop after 30 seconds, changing nothing, when a nightly `pg_dump` is running, so update outside the backup window. `20261114_0036` waits at most 5 seconds for an open sync, and its packets are used only after the [initial heart fill](reference/heart-projection.md#maintenance), which you start by hand: until then the dashboard reads the raw archive as before. `20261128_0050` waits at most 5 seconds the same way; its step packets fill themselves in the `derived-refresh` job. `20261128_0051` waits at most 5 seconds as well; the one-time [reorganization](#reorganize-the-raw-archive-once) of the raw table follows it after at least one night. `20261128_0053` waits at most 5 seconds too; for a day after it no record without a Google id is marked deleted (the first miss is only noted).

## Guards and the database superuser

Production's `health` role (`POSTGRES_USER` of the official image) is a **superuser** and owns
every table. It is used by `migrate`, `provision-app-role` and `backup`; the app itself connects as
the non-superuser role described in [Application database role](#application-database-role).
Triggers stop `DELETE`, `TRUNCATE`, `UPDATE` and `session_replication_role = replica`
from any role, but no trigger can stop the owner's or a superuser's DDL: `DROP TABLE`, `ALTER TABLE
... DISABLE TRIGGER`, `DROP TRIGGER`, `CREATE OR REPLACE FUNCTION`, or a trigger recreated with
`WHEN (false)`. `healthos verify` detects every change to the guards (missing, disabled,
redefined, extra triggers, replaced functions) and the backups recover dropped data. The
application role cannot issue that DDL. Before upgrading an older owner-operated installation,
configure both restricted role settings as described in [Existing installations](#existing-installations-migrate-before-updating).

If `verify` reports a guard as `disabled` or `enabled (not ALWAYS)` (for example after a
`pg_restore --disable-triggers` data-only restore), re-enable it with the `ALTER TABLE ... ENABLE
ALWAYS TRIGGER ...` statement it prints. A *missing* trigger, a *redefined* one (`was redefined`:
other events, timing, level, columns or `WHEN` than migration 0011 created, e.g. `WHEN (false)`),
an *unexpected trigger on a guarded table* or a *changed* function means the schema was altered by
hand: restore from a backup rather than patching it.

## Writes of daily inputs need READ COMMITTED

Since `20261213_0063_daily_validity`, on PostgreSQL every write that can change a cached day's
inputs must run in a READ COMMITTED transaction: raw Google records and their sightings,
supersessions, device decisions, the normalized step, sleep, resting heart rate, HRV and SpO₂
rows, Apple and Garmin records and projections, Garmin observations, sleep choices, manual
measurements and their flags. In REPEATABLE READ or SERIALIZABLE the write is refused with
SQLSTATE `25000` and the message
`derived day inputs are written under read committed only (this transaction: repeatable read)`
(or `serializable`), and nothing is written. READ UNCOMMITTED, which PostgreSQL runs as READ
COMMITTED, is accepted.

A session's default comes from `default_transaction_isolation` as set for the server
(`postgresql.conf`, `ALTER SYSTEM`), for its database, for its login, or for its login in that
database; a value other than `read committed` or `read uncommitted` is a fixed default. Three
kinds of session are concerned, each with its own default:

- **The runtime login** (`POSTGRES_APP_USER`, the app): HealthOS sets no isolation level for its
  writes. Under a fixed default, ingestion, sync, imports and manual entries fail with that
  message and write nothing.
- **The owner login** (`health`: `migrate`, `provision-app-role`, backups): under a fixed
  default `migrate` refuses 0063 before any change
  ([A refused upgrade](MIGRATIONS.md#daily-validity-method-generation--20261213_0063_daily_validity)).
  Package loading migrates its private candidate, a new database, as this login with only
  logging options added, so a fixed default from the server or from the login itself makes the
  load fail at that migration.
- **The package loader's two writer sessions** (the loader's owner session and the rebuild's
  sessions) set `default_transaction_isolation` to `read committed` themselves; no default
  changes them.

A setting on one login does not reach the other: a fixed default on the runtime login alone
leaves `migrate` running, and one on the owner login alone leaves the app's writes running. A
restore is not refused, because `pg_restore` loads the data before it creates the triggers; the
first write after it under a fixed default is. Check the owner login's own default:

```sh
docker compose exec postgres psql -U health -d health -c "SHOW default_transaction_isolation"
```

It must print `read committed` (or `read uncommitted`). That shows the owner login `health`
only: the app connects as `POSTGRES_APP_USER`, and a setting made on that role (or on that role in
this database) applies to the app's writes alone. List every role and database setting of it,
the runtime login's included:

```sh
docker compose exec postgres psql -U health -d health -c "SELECT r.rolname, d.datname, s.setconfig FROM pg_db_role_setting s LEFT JOIN pg_roles r ON r.oid = s.setrole LEFT JOIN pg_database d ON d.oid = s.setdatabase WHERE array_to_string(s.setconfig, ' ') LIKE '%default_transaction_isolation%'"
```

A row whose value is `read committed` or `read uncommitted` is harmless. For any other row,
remove that setting for the login and database it names, and only there: `ALTER ROLE <login>
IN DATABASE <database> RESET default_transaction_isolation` for a row with both, `ALTER ROLE
<login> RESET default_transaction_isolation` for a login alone, `ALTER DATABASE <database> RESET
default_transaction_isolation` for a database alone. If the `SHOW` above printed a fixed value
and no row explains it, the server sets it: change `postgresql.conf` (or `ALTER SYSTEM RESET
default_transaction_isolation`) and reload. Then run both checks again.

## Civil-day index of Google daily summaries

Since `20261213_0063_daily_validity`, daily reads take a Google daily summary whose civil date
differs from the UTC date of its start (a remote-stamped summary) only from the index table
`google_summary_discordant_days`, whose keys the raw-record triggers compute with the function
`public.healthos_google_summary_day(jsonb)`. `healthos verify` checks both and, on a problem,
prints one of these lines on standard error (counts only, no record) and exits 1:

```text
damaged schema: civil-day extractor public.healthos_google_summary_day(jsonb) missing
damaged schema: civil-day extractor public.healthos_google_summary_day(jsonb) not unique: <n> functions named healthos_google_summary_day
damaged schema: civil-day extractor public.healthos_google_summary_day(jsonb) changed: <fields>
civil-day index: <n> discordant daily summaries without their key, <m> obsolete or extra keys
```

`<fields>` lists what differs among schema, arguments, result, language, volatility, parallel,
security, strict, settings and body. On a database still at revision 0062 it prints instead, beside
the missing-trigger lines,
`` civil-day index google_summary_discordant_days missing: run `alembic upgrade head` before verifying ``:
upgrade first. What it means: until repaired, daily reads of remote-stamped Google
summaries (resting heart rate, HRV and SpO₂), cached days and days built on first read alike, can
miss a summary or count one on the wrong day, so a day can show a wrong value or none. Raw
records are not affected: the triggers write only the index, and the repair below rebuilds the
index from them.

**Limits.** The derived tables (`derived_days`, `derived_day_pending`,
`google_summary_discordant_days`) are written by HealthOS and its triggers and are not meant to
be edited by hand. `healthos verify` compares every index key with the raw records and reports a
wrong or missing key on the `civil-day index` line; until the repair, the affected day can show
another record's value: with an aligned summary of 59 and a remote one of 61 for the same day, a
key moved to another date makes that day read 59. `healthos verify` does not read `derived_days`:
a revision counter edited by hand there (for example `revision` set back to `built_revision`
after an input changed) is not reported, and the day's old result stays current. The same holds
for a stored result replaced by hand with one that is consistent with itself (for example an
earlier result of the same day put back under the current revision, with a budget refusal for
the input it lacks): the day can keep the earlier value, or show none, as current. A result
altered without that consistency is noticed when it is read, and the day is marked stale. The
repair block's last statement expires every cached canonical and selected day past both
counters, so each is built again from its inputs on its next read: after the block all three
cases read the right value.

**Repair (operator SQL: HealthOS does not run it).** Do it after any known damage to the
extractor, even when `healthos verify` reports no `civil-day index` line: a summary seen again
while the extractor was damaged leaves no trace in the keys, and a day cached from it stays wrong
until it is expired. Stop the services (`docker compose stop app plugin-migrations`) and take a
fresh `make backup`, then:

1. Before any DDL, confirm the target, from the installation's own directory: the Compose
   project (`docker compose ls`), the cluster and database
   (`docker compose exec postgres psql -U health -d health -Atc "SELECT system_identifier, current_database() FROM pg_control_system()"`,
   the identifier of the installation you mean), and the revision
   (`docker compose run --rm --no-deps -T migrate alembic current` must print
   `20261213_0063_daily_validity (head)`, or a later revision such as
   `20261227_0066_weight_provider (head)`). Never run these steps on 0062: the index does not
   exist there, and the extractor install below would commit on its own before the block fails.
   Another installation at 0063 accepts every step, so a wrong target is not refused.
2. Make the extractor known-good first. If `healthos verify` printed a `civil-day extractor` line,
   reinstall it from migration 0063's own definition:

   ```sh
   docker compose run --rm --no-deps -T -e PYTHONIOENCODING=utf-8 migrate python -c 'from importlib import import_module; print(import_module("migrations.versions.20261213_0063_daily_validity").CIVIL_FUNCTION_DDL + ";")' > civil-extractor.sql
   docker compose exec -T -e PGCLIENTENCODING=UTF8 postgres psql -U health -d health -v ON_ERROR_STOP=1 < civil-extractor.sql
   ```

   The definition holds non-ASCII and control characters: keep the file as written and do not
   open or re-save it in an editor. `CREATE OR REPLACE` cannot change a function's result type
   or the name of its argument, or remove another function of the same name, so those are
   removed explicitly first. For a `changed:` line that names `result` or `arguments` (or a
   reinstall that fails with `cannot change return type` or `cannot change name of input
   parameter`), first establish that the function is the one HealthOS installed and nothing else
   uses it: list every function of that name with its owner,

   ```sh
   docker compose exec postgres psql -U health -d health -c "SELECT p.oid::regprocedure, pg_get_userbyid(p.proowner) AS owner FROM pg_proc p WHERE p.proname = 'healthos_google_summary_day'"
   ```

   which must show `healthos_google_summary_day(jsonb)` owned by `health`; one owned by another
   role, or in another schema, was installed by something else: find what before dropping
   anything. Then drop the wrong function and reinstall:

   ```sql
   DROP FUNCTION public.healthos_google_summary_day(jsonb);
   ```

   For `not unique`, another function of that name exists in another schema or with other
   arguments. HealthOS does not install it: find what did (the owner list above, or
   `\df *.healthos_google_summary_day` in psql) and, once nothing else needs it, drop that one
   function by its exact signature before reinstalling. The
   extractor is known-good when a full `healthos verify` prints no `civil-day extractor` line.
3. Recompute every key and expire the cached days, in one transaction. Save this block as
   `civil-index.sql` and run
   `docker compose exec -T -e PGCLIENTENCODING=UTF8 postgres psql -U health -d health -v ON_ERROR_STOP=1 < civil-index.sql`:

```sql
BEGIN;
LOCK TABLE public.raw_health_data, public.google_summary_discordant_days,
           public.derived_days, public.derived_day_pending IN EXCLUSIVE MODE NOWAIT;
-- Every key is recomputed and every row takes its raw record's type; rows are kept.
UPDATE public.google_summary_discordant_days AS s
SET civil_day = NULL, data_type = r.data_type
FROM public.raw_health_data AS r
WHERE r.id = s.raw_id
  AND (s.civil_day IS NOT NULL OR s.data_type IS DISTINCT FROM r.data_type);
-- 0063's own backfill statement, with one added ON CONFLICT clause (the rows exist now).
INSERT INTO public.google_summary_discordant_days (raw_id, data_type, civil_day) SELECT b.id, b.data_type, b.civil FROM (SELECT r.id, r.data_type, r.source_start_time, public.healthos_google_summary_day(CASE r.data_type WHEN 'daily-resting-heart-rate' THEN COALESCE(r.raw_json -> 'dailyRestingHeartRate', r.raw_json -> 'daily_resting_heart_rate', r.raw_json -> 'daily-resting-heart-rate') WHEN 'daily-heart-rate-variability' THEN COALESCE(r.raw_json -> 'dailyHeartRateVariability', r.raw_json -> 'daily_heart_rate_variability', r.raw_json -> 'daily-heart-rate-variability') WHEN 'daily-oxygen-saturation' THEN COALESCE(r.raw_json -> 'dailyOxygenSaturation', r.raw_json -> 'daily_oxygen_saturation', r.raw_json -> 'daily-oxygen-saturation') END) AS civil FROM public.raw_health_data r WHERE r.data_type IN ('daily-resting-heart-rate','daily-heart-rate-variability','daily-oxygen-saturation')) b WHERE b.civil IS NOT NULL AND (b.source_start_time IS NULL OR to_char((b.source_start_time) AT TIME ZONE 'UTC', 'YYYY-MM-DD') <> b.civil)
ON CONFLICT (raw_id) DO UPDATE SET civil_day = EXCLUDED.civil_day, data_type = EXCLUDED.data_type;
-- 0063's own expiry: every canonical and selected cached day is rebuilt on next read.
UPDATE public.derived_days AS d SET revision = greatest(revision, built_revision) + 1
WHERE d.method = 'source-daily/14' OR substr(d.method, 1, 16) = 'source-daily/15:';
COMMIT;
```

4. Run `docker compose run --rm --no-deps -T migrate healthos verify`. The repair is proven only
   by a successful run (exit 0); a failed run without one of the two lines proves nothing. Then
   `docker compose up -d`.

The block refuses with SQLSTATE `55P03` and changes nothing if any session still holds a
conflicting lock; run it again. Every run expires every cached canonical and selected day of the
current methods, in every time zone, the correct ones included; each is built again on its next
read. A second run leaves the keys as they are.

## Import payload versions from archive dumps

Payload versions overwritten before `20261020_0011` survive only in older dumps. Import them one dump at a
time, **newest first** (that order keeps a payload that came back, A → B → A, as three versions): restore into
a scratch database, import, drop the scratch database. The live archive keeps running; each batch of 2,000
records is locked for a moment while its versions are added. A restored dump needs free disk of roughly the
live database's size; check `df -h` first. (With disk for several, restore them all and pass `--from-db` once
per database: the command orders them newest first itself.) Imports run as the owner because the application
role has no table privileges in the scratch database.

```sh
make backup                                          # a fresh backup of the live archive first
for dump in $(ls -r /path/to/encrypted/archive-*.dump.gpg); do   # newest first (timestamped names)
  bash scripts/restore.sh "$dump" health_archive     # decrypts (BACKUP_KEY_FILE) into a scratch DB
  docker compose run --rm --no-deps -T migrate healthos import-versions --from-db health_archive --dry-run </dev/null
  docker compose run --rm --no-deps -T migrate healthos import-versions --from-db health_archive </dev/null || break
  docker compose exec -T postgres dropdb -U health health_archive
done
docker compose exec app healthos verify
docker compose exec app healthos history --data-type heart-rate-variability --no-payload
```

`restore.sh` restores into a scratch database and reads `health` for comparison. Use it only
with backups you made, following the [restore drill precautions](#backup-verify-and-restore-drill).
It decrypts `.gpg` files with the passphrase in
`BACKUP_KEY_FILE` (default `/etc/healthos/backup.key`) and `.age` files with
`BACKUP_AGE_IDENTITY`; the decrypted dump is streamed into `pg_restore` and never written to disk.
Each import prints JSON per source database: `imported` versions added, `already_present`,
`renumbered` existing history rows, `restored_records` (records only the dump had, now rows of
their own marked source-deleted), `source_hash_mismatches` and `unrepresentable` (skipped; the
command exits 1 and the loop stops, so keep that dump file and report the listed keys). A repeated
import adds nothing. Expect about 30 seconds per million dump rows for the scan, plus the
`pg_restore` time.

## Audit what Google sent

Every Google response is in `raw_api_responses` (see
[Verbatim Google responses](reference/data-safety.md#verbatim-google-responses)). To check a record against
the exact page it came from:

```sh
docker compose exec app healthos history --data-type steps --id 'users/me/dataTypes/steps/dataPoints/…' --no-payload
# each version shows response_id; export that page byte for byte:
docker compose exec -T app healthos export-response <response_id> > page.json
sha256sum page.json            # equals body_sha256 in the metadata printed on stderr
docker compose exec app healthos responses --context webhook:<element hash>   # all pages of one run
```

`healthos verify` recomputes every stored body's SHA-256; run it after restores and in the
backup drill.

## Application database role

Runtime access uses `POSTGRES_APP_USER` and `POSTGRES_APP_PASSWORD`; `health` owns the schema.
The provisioned login cannot disable triggers, truncate, alter tables, change `session_replication_role` or use `COPY ... PROGRAM`. Passwords reach PostgreSQL as SCRAM verifiers.
`provision-app-role` runs additively on every `docker compose up`, without changing data.
Managed Compose requires both settings for existing and new databases. If either is missing,
stop the rollout and restore the previous service and configuration, or correct the restricted
credentials and rerun provisioning. The owner login is reserved for trusted administration.

For standalone core deployments, production refuses superusers (`DATABASE_ROLE_SUPERUSER_REFUSED`).
A direct non-superuser owner stays warning-only: `DATABASE_ROLE_UNRESTRICTED`,
`database_role_schema_owner`; status is unchanged.
Production also refuses direct or indirect membership of an owner or privileged role, regardless
of `INHERIT`, and logins with `CREATEROLE`, `CREATEDB`, `REPLICATION` or `BYPASSRLS`
(`DATABASE_ROLE_PRIVILEGED_REFUSED`). Fix memberships with `REVOKE <role> FROM <login>;` or
attributes with `ALTER ROLE <login> NOCREATEROLE NOCREATEDB NOREPLICATION NOBYPASSRLS;`, then
run `docker compose up -d`; revoke the membership leading to an indirect dangerous role too.
`HEALTHOS_ALLOW_SUPERUSER_UNTIL=<YYYY-MM-DD>` accepts either risk through that date, at most 30
days ahead. Warnings: `DATABASE_ROLE_SUPERUSER_GRACE` or `DATABASE_ROLE_PRIVILEGED_GRACE`.
`/health` reasons: `database_role_superuser` and `database_role_superuser_grace`, or
`database_role_privileged_role` and `database_role_privileged_role_grace`.
Before upgrading, run this startup policy as the application login in `psql`; expect no rows:
```sql
SELECT r.rolname FROM pg_roles r WHERE r.rolname = current_user AND (
  r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolreplication OR r.rolbypassrls
  OR EXISTS (SELECT 1 FROM pg_roles b WHERE b.rolname <> current_user
    AND pg_has_role(current_user, b.oid, 'MEMBER') AND (
      b.rolname = (SELECT pg_get_userbyid(relowner) FROM pg_class
                  WHERE oid = to_regclass('public.raw_health_data'))
      OR b.rolsuper OR b.rolcreaterole OR b.rolcreatedb OR b.rolreplication OR b.rolbypassrls
      OR b.rolname IN ('pg_execute_server_program', 'pg_read_server_files',
                      'pg_write_server_files', 'pg_database_owner')
      OR b.oid IN (SELECT relowner FROM pg_class WHERE relnamespace = 'public'::regnamespace))));
```
After a backup, set both values in the private `.env` before running the managed stack.
For rotation, stop the app and helper, update the password, and run the owner provisioning job
before restarting. After restoring a database with plugin projections, also restore their
[per-object permissions and file volumes](#plugin-recovery-point).
```sh
pw="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
printf 'POSTGRES_APP_USER=healthos_app\nPOSTGRES_APP_PASSWORD=%s\n' "$pw" >> .env
```

## Plugin recovery point

Make a paired recovery point before changing the core schema, migrating a legacy source or
removing a plugin. Record the trusted core revision, the installed plugin IDs and release
digests, their settings generations and applied migration revisions. Record the external paths of
operator-adopted secret files. Preserve those files, the private environment, encryption keys,
and the service/proxy configuration in the existing protected operator backup.

1. Quiesce every writer. Stop the legacy phone sender/receiver and scheduled imports or syncs.
   Revoke outside delivery at the origin and remove its ingress rule. Stop the web app and
   migration helper, including native systemd instances or independent workers. Keep PostgreSQL
   running for the dump. A pre-plugin Compose release only has the app to stop.
2. Capture the database with the normal encrypted procedure. On a plugin installation,
   capture its three named volumes while the same writers remain stopped. Use a trusted host
   account with Docker access and read access to the private backup configuration.

   ```sh
   docker compose stop app plugin-migrations
   dump="$(bash scripts/backup.sh)"
   python3 scripts/plugin_volume_backup.py save "$dump"
   ```

   The companion archive sits beside the dump and is bound to its encrypted bytes by SHA-256.
   It preserves numeric owners, file modes, promoted release trees and receipts, the private
   state directory and managed secrets. Pair both encrypted files when transferring or retiring
   a recovery point. The regular database timer and its retention rules continue independently.
   Size the destination for both archives. Socket files are recreated at startup. The web app
   and helper have no mount for the backups or their decryption key.
   Use the same database and private plugin state directory for the web app and all local
   plugin commands. Never connect a second installation with a copy of the state directory
   to the same database. There is no shared serving-worker claim across installations, so
   both can start a worker for the same plugin. A running worker holds a lease on its verified
   executable tree. Wait for exit before retiring that tree.
3. On an isolated trusted restore host with the matching core image and role names, verify the
   recovery point before cutover. Bring up PostgreSQL, run the matching core migrations and
   `provision-app-role` to create the runtime and DDL logins. The bootstrap writes a fresh private
   helper credential into its own volume on a new cluster. When keeping an existing cluster,
   provision using its matching private helper credential. A standalone deployment should copy
   its protected code, state and secret directories with numeric ownership during the same
   quiesced interval and separately secure its helper credential.
4. On the trusted host run the scratch restore. Check the core Alembic head and per-table counts.
   The general restore deliberately omits object ownership and grants. Replay the projection
   schema from the **same trusted dump**, then recover the file archive into fresh named volumes.

   ```sh
   bash scripts/restore.sh "$dump" health_restore
   python3 scripts/plugin_volume_backup.py restore-projection "$dump" --database health_restore
   python3 scripts/plugin_volume_backup.py restore "$dump"
   ```

   The projection command verifies the target schema and restricted logins before replacing
   the dumped projection objects in one PostgreSQL transaction. For the live target, stop the
   app, the helper and other holders of their volumes, and close their database sessions.
   It restores the DDL role's ownership, per-table runtime DML, identity sequence usage and
   read-only version tables. It then reapplies the two schema grants. For an actual cold
   replacement follow the [database restore procedure](reference/data-safety.md), using the
   reviewed target name in the projection command once the core database is restored and before
   any writer starts. Run `docker compose run --rm --no-deps provision-app-role` on the restored
   stack. Preserve the same OAuth encryption key for stored refresh tokens.
5. The file restore prints the three new volume names. In a private Compose override, assign
   each printed name to its matching top-level volume as `external: true` with `name: <name>`.
   Validate the combined files with `docker compose config --quiet` and inspect the restored
   container's mounts with `docker inspect --format '{{json .Mounts}}' <container-id>`.
   Keep the previous volumes for rollback. Check release tree receipts/owners, settings and
   applied revisions, actual projection ownership/role rights, and private secret readability.
   Restore and remount each adopted host file at the same private path. A reference inside the
   settings volume does not contain that external file's bytes.
   Check the durable activation operation, boot generation and active pointer together
   after restore or upgrade. Failed upgrades can leave additive migrations applied.
   Recovery to an earlier trusted artifact requires the matching core and a compatible
   schema or restoration of the paired recovery point.
   Back up and restore `worker-failures/` with the plugin state directory and its matching
   database dump. A valid marker that does not match an active database publication is
   discarded without changing the database. If the database records the plugin as active
   and the matching marker is missing, ordinary startup can load the failed release again.
6. Start in safe mode, run `healthos verify` and check the loopback health API, archive counts,
   installed inventory and startup operations. Restore a legacy sender or old writers only when
   rolling back the whole matched recovery point. For a core upgrade, keep legacy writers
   quiesced until the supported migration has completed and a single selected writer has been
   tested with synthetic data. Re-enable the public receiver only after verifying its rotated
   token, active handler, limits, approved host/path and current ingress rule.

### A stopped plugin or an incomplete reader response

When the host detects a terminal fault in a serving worker, it withdraws the plugin's public
receivers, private extensions and browser assets. The core continues serving. After the
failure is recorded, the installed list shows **Plugin stopped (failed)** and the code.
The failed plugin is disabled. There is no automatic worker restart. Inspect **Operation
status** when available, fix the cause,
then use **Installed → Enable** to review the same version and request a managed restart.
Resolve required settings, secrets, compatibility and release eligibility checks before
confirming. Keep the archived data when repairing or disabling the plugin.

The host writes a small owner-only file in `worker-failures/` under the plugin state directory
before trying to record the failure in the database. The marker contains only the plugin and
operation IDs, generation, boot generation, fencing token, release version, archive and
manifest digests, and a fixed fault code. It contains no health data or secrets. At the next
managed startup, a matching marker blocks plugin loading. The host records `failed` and
removes the marker after the database transaction succeeds. A marker with a valid name and
unreadable contents is handled by its name: the host records `worker_crashed` for the active
installation with that operation ID, or removes the marker when a newer operation owns the
plugin. **Do not delete markers by hand.**
Deleting one before reconciliation can let the failed plugin start without approval.

| Diagnostic | What to check |
| --- | --- |
| `worker_crashed` | The child exited unexpectedly. Check the recorded operation and application logs. |
| `worker_timeout` | Startup or an in-flight call exceeded its deadline. Check the workload or hook that stalled. |
| `worker_limit` | A resource limit was reached or a required Linux limit could not be applied. A kill signal alone does not identify an out-of-memory exit. |
| `worker_protocol` | The child and host could not exchange valid messages. Check the core and approved plugin versions. |
| `worker_start_failed` | Launch or startup failed. Check the reviewed release and its startup requirements. |
| `stop_failed` | The audit records an unconfirmed stop. Check completion before retiring code or restoring state. |
| `outcome_unknown` | A durable write or external effect may have happened. Reconcile before retrying. |
| `sdk_unavailable` | The requested SDK operation is unavailable in the current call. Check its registration and scope. |
| `worker_in_use` | The same application process already holds a worker claim for this plugin and state directory. Check for duplicate host composition in that process. |

The dashboard and devices responses can include `unavailable_readers`, a list of
`{plugin_id, reason}` items describing incomplete plugin reads for this response.
`unavailable` means the selected reader could not be used, `capacity` means admission
was refused and `timeout` means the reader deadline was reached. The screen reports the
affected IDs while available data remains visible. Missing measurements stay missing.
A later request can omit a withdrawn plugin entirely. Check **Installed** for its
durable status. History and workout response formats are unchanged.

### Reconcile an uncertain plugin outcome

Use `healthos plugin outcome-unknown <id>` to list retained uncertain outcomes. Use the
exact `kind`, `receipt_id` and, when required, `scope` from the listing. Check retained
archive evidence and the destination before reopening. Reopening can repeat a side
effect that already happened. Neither starting the app nor re-enabling the plugin
automatically reopens a recorded uncertain outcome.

```sh
healthos plugin outcome-unknown <id>
healthos plugin reopen-outcome <id> <kind> <receipt-id>
healthos plugin reopen-outcome <id> <kind> <receipt-id> --scope <scope>
```

| Kind | Receipt identity | What reopening allows |
| --- | --- | --- |
| `import` | File operation UUID. Omit `--scope`. | The old receipt stays incomplete with `operator_reopened`. Its evidence remains. Select the original file for a new `healthos plugin import` operation. |
| `webhook` | Full `id:` or `body:` delivery key from the listing. Use the handler ID as `--scope`. | The same delivery can resume on an authorized redelivery that meets the normal receiver checks. |
| `job` | Job-run UUID. Omit `--scope`. | The same receipt returns to the pending queue. |
| `event` | Event UUID. Use the subscriber ID as `--scope`. | That subscriber's delivery returns to the pending queue. |

The command records an audit entry for one matching uncertain receipt. If the app exits
before recording an outcome, a receipt can still be running. An expired job or event
lease can then allow another delivery. Retain stable deduplication keys across retries.

`healthos plugin status <id>` reads recorded state through the core without running plugin
Python. Local `import` and `replay` open their own short-lived worker for a ready release
while the web app can continue serving its published plugin. The worker runs as the same
user with the same full access. See the [plugin trust notice](plugins/STANDARD.md#1-scope-trust-and-stability).

`healthos plugin import <id> <handler> <path>` exits with a fixed code on stderr for a
worker failure. When a valid file receipt exists, the diagnostic includes
`operation_id=<uuid>`. Match it to recent imports in `healthos plugin status <id>`.
`worker_unavailable` means the worker is no longer available to the import. `runtime_capacity` indicates temporary
admission or checkout refusal. `callback_timeout` means the caller's time budget expired.
`outcome_unknown` means processing may have committed. Check the receipt and effects
before retrying incomplete work. Only a successful import prints a final summary on stdout.
Replay reports `replay_unavailable` for worker admission or checkout failure and
`outcome_unknown` when its commit result cannot be confirmed.

### Stalled restart or suspected plugin compromise

Inspect the operation ID, stage, boot generation and last heartbeat from a private terminal.
For a stuck child stop its managed Compose service or systemd unit and wait for termination.
The supervisor forwards the graceful stop signal only to the server. The app closes admissions
and sends `STOP` to its workers during orderly shutdown. The app shares up to 10 seconds across
all worker stops and respects an earlier supervisor deadline. Uvicorn has 5 seconds for graceful
request shutdown. At its 15-second stop deadline the supervisor kills the serving process group
if it is still running. Compose allows the app 20 seconds and the systemd app unit 25 seconds.
Healthy plugins stay enabled after an orderly stop or a planned restart. A forced exit or a
database interruption can prevent the app from recording a `stop_failed` audit warning.
The Linux runtime applies a worker address-space limit of 768 MiB or the lower inherited
limit.
When verifying a managed stop, check both the service exit and worker cleanup. A zero
container exit code alone does not establish that a plugin's stop hook completed.
Use `HEALTHOS_PLUGINS_SAFE_MODE=true` for recovery and recreate the service with the operator's
trusted configuration. An independent CLI reads the shared `safe-mode` marker and checks
its own `HEALTHOS_PLUGINS_SAFE_MODE` setting. In safe mode local `import` and `replay` return
`safe_mode_active`. Core commands `healthos plugin status <id>`, `healthos plugin disable <id>`
and `healthos plugin remove <id>` remain available. Confirm the operation result and the
preserved archive before clearing safe mode. Respect an ambiguous legacy Alembic stamp.
Only enable normal startup once the cause of the hang has been addressed.

A worker fault can go unrecorded if the app dies before observing it or if the marker and
database writes cannot complete. An abruptly killed standalone CLI can leave the worker's
working directory in temporary storage. Compose mounts `/tmp` on tmpfs and the systemd app
unit uses `PrivateTmp=true`. Native macOS plugin workers have no memory ceiling.

For a suspected compromise, stop the app and helper, suspend external ingress, and retain a
private copy for investigation. Restore a pre-incident pair on a trusted host from the matching
reviewed image. Generate fresh runtime, UI, per-handler and external provider credentials.
Create the helper role and its private credential together on the clean cluster. If retaining
that role, the administrator must rotate its PostgreSQL password and update the matching
helper-only connection file as UID 10002 with mode 0600 while both processes are stopped.
Keep the core-owner login exclusively in the trusted migration/bootstrap. Rotate each adopted
secret at its protected host source and recreate the read-only mount after an atomic file
replacement. Verify the restricted PostgreSQL roles and raw-data guards, then confirm that
older bearer credentials and public routes are inactive before resuming delivery.

## Update images and cloudflared

Base images are pinned by tag and digest; follow [IMAGE_UPDATES.md](IMAGE_UPDATES.md) and change one
component at a time. Never change the PostgreSQL major version by editing the tag.

`cloudflared` runs with `--no-autoupdate`. To update: download the new release for the server's
architecture, verify its checksum, replace `/usr/local/bin/cloudflared`, then
`sudo systemctl restart cloudflared` and repeat the public-surface checks in
[CLOUDFLARE_TUNNEL.md](CLOUDFLARE_TUNNEL.md#verify-the-public-surface).

## Rotate secrets

| Secret | Supported? | Procedure |
| --- | --- | --- |
| `APP_UI_TOKEN` | Yes | Put a new value in `.env`, then `docker compose up -d --force-recreate app`. The restart ends every login session (sessions are kept in memory); log in again. |
| `GOOGLE_HEALTH_WEBHOOK_AUTHORIZATION` | Yes, with a gap | The app accepts exactly one value; there is no overlap period. Update the subscriber's authorization with Google and `.env` back to back, then recreate the app. Deliveries in between get 401; Google retries them and reconciliation covers anything lost. Run `healthos webhook-readiness` afterwards. |
| Apple phone receiver bearer file | Yes | Run `healthos apple-token --file PATH --rotate` on the host file, restore the app's read access, recreate the app for a Compose file bind, and update the sender's header. The receiver accepts one token at a time. [Receiver settings](reference/config.md#apple-phone-receiver) |
| `GOOGLE_TOKEN_ENCRYPTION_KEY` | Yes, requires consent | Take a backup. Generate a new Fernet-format root, set it as `GOOGLE_TOKEN_ENCRYPTION_KEY`, then `docker compose up -d --force-recreate app`. The stored Google connection becomes unreadable; use "Connect Google" once to grant fresh offline consent. Retired roots are never read, even when listed in `GOOGLE_TOKEN_ENCRYPTION_KEYS_OLD`. |
| `CODEX_BRIDGE_TOKEN` | Yes | Stop the bridge (below). For systemd, change the private service environment and app `.env` to the same new value, then restart the service and recreate the app. Manual mode: remove the old token file and configured token, rerun the launcher, then recreate the app. |
| `POSTGRES_PASSWORD` | Manual | The image only reads it when the data directory is first created. Change the role first, `docker compose exec postgres psql -U health -d health -c '\password health'`, then update `.env` and run `docker compose up -d` (the app needs it only without `POSTGRES_APP_*`). |
| `POSTGRES_APP_PASSWORD` | Yes | Change it in `.env`, then `docker compose up -d`: `provision-app-role` sets the new password and the app is recreated with it. |
| Backup key | Yes | Point `BACKUP_AGE_RECIPIENT` (or `/etc/healthos/backup.key`) at the new key. New backups use it. Backups are kept forever, so keep the old identity (in the password manager) for as long as any backup made with it exists. |

After reconnecting, verify that Google sync succeeds. `GOOGLE_TOKEN_ENCRYPTION_KEYS_OLD` is validated
but never reads tokens. Restart pending OAuth states after rotation. Records, credential versions and backups remain; keep archived roots securely.

### If a root key or database dump leaks

Revoke HealthOS access on your Google account's third-party access page, generate and configure a
new root as above, then use "Connect Google" to grant fresh offline consent. Old refresh tokens
remain in append-only credential history and backups: treat them as valid until revoked at Google.

## Backup, verify and restore drill

```sh
make backup                          # prints backups/health-<stamp>.dump.age
sudo ls -l backups/                  # sudo: after a timer run the directory is root's
sudo cat backups/last-backup-status.json  # detailed sizes; may be stale after a write failure
sudo cat backup-status/status.json   # "last_attempt" and "last_success_at" read by the app
systemctl list-timers healthos-backup.timer
sudo journalctl -u healthos-backup.service -n 20
sudo journalctl -p crit -t healthos-backup   # failures reported by healthos-backup-failure.service
```

Each run streams ciphertext into its own private temporary file. A stdlib Python helper
publishes the complete dump with an atomic hard link that cannot replace an existing name;
same-second collisions add a unique suffix before `.dump.age` or `.dump.gpg`. The backup
filesystem must support hard links, otherwise publication fails and old backups stay intact.
Discovery, restore and explicitly enabled retention accept both naming forms.
The database dump includes retained plugin metrics (`plugin_metric_results`), even after a
plugin is removed. Treat any separately exported JSON or NDJSON as private health data.

On the bundled PostgreSQL deployment, the backup also attempts an encrypted inventory from the
same database snapshot. Copy both files off-host with their exact basenames, for example
`health-20310102T030405Z.dump.age` and `inventory-health-20310102T030405Z.dump.age.json.age`.
Keep the separate plugin recovery point with the pair when applicable. The same age identity or
GPG passphrase opens both files. The SHA-256 and length identify the exact plaintext dump bytes.
The inventory records the source's qualified table row counts and revision stamps in the dump's
snapshot. A scratch restore can compare those counts and stamps. Equal counts cannot detect
same-count changes to row contents, and the inventory cannot authenticate who made the backup.
If the journal reports `inventory unavailable` (`yedek envanteri oluşturulamadı`), a successful
dump can still be restored with the usual scratch command. Older backup scripts produce
standalone dumps. The producer publishes the dump and records success before reading the inventory.
The read-only exporter holds the snapshot through the dump and the bounded inventory queries.
A long snapshot can delay vacuum cleanup. Inventory reads take immediate read locks after the dump
releases its locks. These allow ordinary writes but can delay exclusive DDL until the counts end.
All inventory queries together have 910 seconds plus 60 seconds for each GiB started of the
database: 45 minutes at 30 GiB, 75 at 60 GiB, 105 at 90 GiB. When that limit or a shorter one after
the dump runs out, the journal names it on a `time limit reached` (`Süre sınırı aşıldı`) line
before `inventory unavailable`.

Use the updated producer as the sole retention owner when old and new producers share storage.
The older producer can prune dumps without their inventories. With retention enabled the updated
producer retries expired orphan cleanup, including after an older producer prunes a dump.

The timer runs daily at 03:30 UTC, with up to five minutes of random delay, regardless of the
host's time zone. Check backup status weekly and after any failure: start with the protected
`/health` (`backup_failed`, `backup_missing`, `backup_status_unreadable`) and
`backup-status/status.json` (`last_attempt.result`, `last_attempt.timestamp`, `last_success_at`).
The metadata directory is `BACKUP_STATUS_HOST_DIR` (default `/opt/healthos/backup-status`),
mounted at `/run/healthos-backup`. Use `sudo journalctl` above for the failure reason; an account
outside `adm`/`systemd-journal` may otherwise see no entries.

Detailed `BACKUP_HOST_DIR/last-backup-status.json` includes `free_bytes` and a failure `message`
when it can be written. If the backup disk is unwritable, it can retain an old `success`:
never use that result alone to decide that the latest attempt succeeded. If the unit fails before
the script starts, even `status.json` may be stale; compare its time with the journal and timer.

The protected `GET /health/backup` reads only status metadata, without database access.
Its `status` is `available`, `legacy`, `missing`, `invalid`, `unreadable` or `unconfigured`.
`last_attempt` contains `result` (`success`/`failure`) and UTC `timestamp`;
`last_success_at` is UTC or `null` when there is no evidence. A failure preserves the
previous success across app recreation. Success is published only after encryption
and final artifact placement. No paths, keys or raw error messages enter this response.
The old detailed `last-backup-status.json` remains compatible. On first publication,
only a valid legacy **success** proves an earlier success; a legacy failure cannot.
Back up the metadata directory along with operational state to retain that history.
`/health` repeats `last_success_at` as `last_backup_success`, which the Sistem page shows as
**Son yedek**, and lists `backup_missing`, `backup_failed` or `backup_status_unreadable` among its
`reasons` without changing `status` ([Local API](reference/api.md#local-api)).

### Installed themes after a restore

Installed themes are files under `themes/` in the plugin state directory (the `plugin_state` volume),
not rows in the database. The regular database backup holds which theme was chosen, but no theme. A
database restored beside its old volumes loses nothing. With a new or empty state volume the page shows
the default look, Nile; the stored choice stays, the logo, Umay and background choices are not affected,
and the gallery names the missing theme by its id. `healthos theme list` shows what is installed. To
bring the themes back, use one of these:

- Install them again at System › Plugins › Themes. A chosen theme is back on that page at once and on
  other open pages after a reload.
- Install them from a file and reload the page. This needs no network. For the project's own themes,
  from the checkout:

  ```sh
  python3 scripts/build_theme_index.py themes themes.json
  docker compose exec -T app healthos theme add - < themes.json
  ```

- Restore the paired [plugin recovery point](#plugin-recovery-point), whose state volume contains them.

A theme that the store no longer lists comes back only from a file or a recovery point, so keep the
`themes.json` of a theme you installed from a file.

If the restored volume was copied in the middle of a theme change, no theme is served and none can be
installed: [set the folder aside](plugins/THEMES.md#when-every-theme-is-gone-and-nothing-can-be-installed).

### Watch the disk

Nothing here ever deletes data to save space: every Google response (`raw_api_responses`), every
payload version and every backup dump is kept forever, so the disk only fills. There is no
`healthos` command for disk usage; check monthly, and before imports or migrations:

```sh
df -h /var/lib/docker backups/                    # database volume; backups (or BACKUP_HOST_DIR)
docker compose exec -T postgres psql -U health -d health -c "SELECT pg_size_pretty(pg_database_size('health'))"
docker compose exec -T postgres psql -U health -d health -c \
  "SELECT relname, pg_size_pretty(pg_total_relation_size(oid)) FROM pg_class
   WHERE relname IN ('raw_api_responses', 'raw_health_data', 'raw_health_data_versions')"
sudo du -sh backups/                              # or BACKUP_HOST_DIR
sudo cat backups/last-backup-status.json          # size_bytes, free_bytes, required_free_bytes
```

When free space trends towards the backup guard (`required_free_bytes`, twice the newest dump),
grow the disk or move old dumps as below; never delete data or responses to make room.

### Disk space for backups

Backups are kept forever and nothing deletes them automatically. When free space falls below the
guard (twice the newest dump, at least 1 GiB; or `BACKUP_MIN_FREE_MB`), the backup refuses to start
and the unit fails; it never deletes old backups to make room. Fix it by adding space:

- **Grow the disk.** Enlarge the server disk in the hosting environment, then grow the partition and filesystem
  (e.g. `sudo growpart /dev/sda 1 && sudo resize2fs /dev/sda1`; check names with `lsblk`).
- **Add a disk for backups.** Format and mount a new disk (e.g. at `/srv/healthos-backups`, listed
  in `/etc/fstab`), copy the existing backups there (`sudo rsync -a backups/ /srv/healthos-backups/`),
  and set `BACKUP_HOST_DIR=/srv/healthos-backups` in `/etc/healthos/backup.env` (edit the existing
  file with `sudoedit`; keep its key settings and mode 600). Use that file for this setting in
  both manual and timer runs, as in [deployment](DEPLOYMENT.md#8-encrypted-backups).
  The systemd sandbox must follow the new directory: install the shipped drop-in, which replaces
  the unit's write access and ownership preparation with the new disk and the metadata directory:

  ```sh
  sudo install -d -m 755 /etc/systemd/system/healthos-backup.service.d
  sudo install -m 644 deploy/systemd/healthos-backup-paths.conf.example \
    /etc/systemd/system/healthos-backup.service.d/backup-paths.conf
  sudo systemctl daemon-reload
  make backup
  sudo systemctl start healthos-backup.service
  sudo journalctl -u healthos-backup.service -n 20
  sudo cat backup-status/status.json
  ```

  For another disk, checkout or `BACKUP_STATUS_HOST_DIR`, edit the installed file before
  `daemon-reload` and replace every `/srv/healthos-backups` and `/opt/healthos/backup-status`.
  Its empty `ExecStartPre=` and `ReadWritePaths=` lines reset the shipped lists, so the unit no
  longer prepares or writes the old backup directory; keep the metadata directory separate from
  the backups, and leave `ProtectSystem=strict` and the empty capability set as they are.
  The `|| echo` tolerates an inaccessible `lost+found` on a mounted disk; the backup still fails
  if its destination is unwritable. A manual backup alone does not test the timer's sandbox.
  Check `/health` and the metadata's latest attempt after the unit run, then perform a restore
  drill from the new disk. Keep the old copies until that drill succeeds.
- **Move old backups to other storage, by hand.** They are encrypted, so any storage will do. Copy,
  verify, and only then remove the local copy:

  ```sh
  (
    cd backups || exit 1
    files=()
    for dump in health-2026*.dump health-2026*.dump.age health-2026*.dump.gpg; do
      [ -f "$dump" ] || continue
      files+=("$dump")
      case "$dump" in
        *.age|*.gpg)
          inventory="inventory-$dump.json.${dump##*.}"
          if [ -e "$inventory" ] || [ -L "$inventory" ]; then files+=("$inventory"); fi
          ;;
      esac
    done
    [ "${#files[@]}" -gt 0 ] || exit 1
    rsync -a --checksum -- "${files[@]}" /mnt/archive/healthos/ &&
      sha256sum -- "${files[@]}" > /tmp/healthos-moved.sha256
  ) && (cd /mnt/archive/healthos && sha256sum -c /tmp/healthos-moved.sha256)
  # Check that every dump and its inventory verified before removing local copies.
  ```

  Keep at least the newest backups on the host, and keep the backup key with the archive.

### Monthly isolated recovery drill

Run this from a trusted checkout of a release that can migrate the archived revision. Prepare
that release's app image locally and make the checkout's pinned PostgreSQL image available on the
chosen Docker engine. Use only backups you made. The drill runs archive SQL as the owner of its
own disposable database. Do not drill archives of unknown origin.

```sh
sudo /usr/bin/python3 -m scripts.restore_archive drill --install-dir /srv/example \
  --identity-file /media/private/example-id -- '/media/example/a $1.dump.age'
```

With no filename, the command selects the newest supported regular dump starting with `health-`
in the backup directory.
Use `--passphrase-file` for GPG. Plain custom dumps need no key. The dump and its inventory
use the same input. Losing a key affects the backups encrypted with it. If the source is
still running, take a fresh backup with a new key. Use `--backup-dir` and `--status-dir` for paths
set only in a live deployment environment, and `--app-image` if your prepared image uses another
local tag. By default the drill runs entirely against its disposable database.
It checks space for the unnamed spool and the new PGDATA volume, conservatively assuming
shared storage. It checks the plaintext dump size plus 2 GiB for the spool and 120% of the
database estimate plus 2 GiB for PGDATA. The inventory supplies the estimate for a paired
backup. For a legacy backup, the estimate is four times the plaintext size or 1 GiB, whichever
is larger. You can raise it with `--legacy-database-bytes`.

The inventory proves the backup is complete and consistent with itself, not who produced it.
Compare an independently known source cluster ID or database name with
`--expect-source-system-identifier` or `--expect-source-database`. The drill checks the plaintext
length and digest, then the qualified tables, counts and stamps before migrations run.
Right after the restore it runs `ANALYZE`, because `pg_restore` brings no planner statistics and
`healthos verify` is much slower without them; after a migration it runs it once more.
Automatic vacuum is off in the drill's PostgreSQL from its start until the migrations and that second
`ANALYZE` have ended, because a migration stops at once when a vacuum worker holds one of its tables.
Then it is on again, also in a copy kept with `--keep`.
An absent companion can produce a successful core restore with unverified content. A present
invalid companion fails the drill. Recover a sound copy of the exact pair before retrying.

Read authenticated `/health` or `/api/status` and `backup-status/recovery-drill.json` for the
sanitized outcome. `backup-status/recovery-drill-active.json` shows an unfinished attempt.
A later invocation reconciles an interruption, including interrupted retained cleanup, and
exits before starting another drill. Use interactive CLI output for drill
diagnostics and the backup service's systemd journal for producer diagnostics. Keep the same
operator, installation path and Docker endpoint for cleanup. `--keep` retains a completed copy
with private data and prints the command to clean it up. Plugin recovery is reported
separately. Use the paired plugin recovery procedure above to verify projections and private
volumes when applicable.

The direct CLI exits `0` for verified content, `1` for failure or interruption, `2` for refusal
before the attempt, and `3` for a successful core restore with unverified content. The Make wrapper
reports success or failure. Pass the decryption file path and optionally a literal dump filename.

```sh
BACKUP_AGE_IDENTITY=/media/private/example-id \
  HEALTHOS_RESTORE_FILE='/media/example/a $1.dump.age' make restore-drill
BACKUP_KEY_FILE=/media/private/example-passphrase \
  HEALTHOS_RESTORE_FILE='/media/example/a $1.dump.gpg' make restore-drill
```

For age, `BACKUP_KEY_FILE` can also name the identity when `BACKUP_AGE_IDENTITY` is unset.
The decryption file must be a private, single-link regular file owned by the operator running
the drill. Use the direct CLI for options, sudo or scheduling.

A live observation is opt-in. Pass `--compare-live` a private JSON file with `host`, `port`,
`database`, `user` and `password`. Use a separate SELECT-only login with access to the relevant
tables and permission to read `pg_control_system()`. Put the trusted CA certificate in
`~/.postgresql/root.crt` for the operator running the drill. The observation checks the TLS
chain and configured host before authenticating, uses a read-only transaction, and leaves
the drill result independent of the observation. It needs `psql` on the machine that runs the drill
and PostgreSQL 14 or newer on the live server.

The observation starts after the drill has recorded its result, printed its summary and removed its
copy (`--keep` keeps it). A line then says that the live rows are being counted and for how long at
most. Whatever happens to the count, the status file keeps the result of the drill. You can stop the
count with Ctrl-C; the exit code stays that of the drill and the live server stops counting within
about 10 s. If the terminal itself is gone, for example after a dropped ssh session, the exit code can
be `120`, because the last lines could not be written: read the result from the status file. The time
of the count has a line of its own and is not part of `duration_seconds`. A drill that failed is not
compared.

Until the count ends or is stopped, the installation stays locked: the cleanup command that `--keep`
printed and a new drill are refused with `Recovery could not proceed`. Run them again afterwards.

The CLI prints whether the live row counts match those of the restored copy, table by table. The
live archive goes on growing after the backup, so counts that differ are normal on a server in use
and are no fault of the backup. If the server's cluster ID or the database name is not the
one in the backup's inventory, a note under the result says so: the connection file names another
server or database, or the source was set up anew since the backup, for example by recovery onto a
new machine.

The count reads every live table in one transaction. It takes about as long as counting the restored
rows and loads the live disk; until it ends, a migration of the live database has to wait and vacuum
cannot remove newer dead rows. While a statement that changes a table (`ALTER TABLE`, a migration)
waits for the count, the application's own queries on that table queue behind it: change no table by
hand during the count. The limit grows with the database, see
[Size, time and the spool directory](#size-time-and-the-spool-directory). `--time-limit-factor`,
meant for a slow recovery machine, raises it too and so lengthens the time the live server can be
held like this. The count waits 3 s for a table lock, which is a fixed limit.

Without a result the CLI prints `Live comparison unavailable` and the cause: the time limit, a table
lock, a server older than PostgreSQL 14, a server identity it could not verify (certificate,
`pg_control_system()` or the restored copy itself), a login whose access is not read-only, a table
the login may not read, a lost connection, an unusable connection file, a missing `psql`, an answer
it could not read or an interruption. The status file does not record the observation.

#### Size, time and the spool directory

These apply to the drill and to [recovery onto a new machine](#recover-onto-a-new-machine).

**Space.** The spool directory and Docker's storage must each have the whole reserve free, because
they often share a disk: 120% of the database, the plaintext dump, and 2 GiB for each of the two. A
30 GiB database with a 6 GiB dump needs 36 + 6 + 4 = 46 GiB. The sizes come from the
backup's inventory.

A backup without an inventory is estimated at four times its dump, which can be too little: the
6 GiB dump above gives 24 GiB instead of 30. Read the size of the source
(`SELECT pg_database_size('health')`) and pass it, in bytes:

```sh
sudo /usr/bin/python3 -m scripts.restore_archive drill --install-dir /srv/example \
  --identity-file /media/private/example-id --legacy-database-bytes 32212254720 \
  -- '/media/example/a $1.dump.age'
```

**Spool directory.** The plaintext dump goes to an unnamed private file in `--spool-dir`, else in
the directory `TMPDIR` names, else in `/var/tmp`. Do not point it at `/tmp` where that is a memory
filesystem (the default since Debian 13, about half of the RAM). When space is short, the command
prints the directory, the need and the free space.

**Duration.** Measured with 2 cores, a database of about 30 GiB, an encrypted dump of about 6 GiB
and the application running. The last column is the default limit at that size.

| Step | Measured | Limit | Default limit there |
|---|---|---|---|
| Decrypt into the spool | 2-4 min | 1 h + 10 min per GiB of backup file | 2 h |
| Restore (`pg_restore`, one transaction) | 73-130 min | 1 h + 1000 s per GiB of database | 9 h 20 min |
| Collect planner statistics (`ANALYZE`; again after a migration) | not measured | 15 min + 1 min per GiB of database, each time | 45 min |
| Count the restored rows | 286-475 s | 15 min + 1 min per GiB of database | 45 min |
| Count the live rows (only with `--compare-live`) | not measured | 15 min + 1 min per GiB of database | 45 min |
| Migrate | not measured | 1 h + 30 min per GiB of database | 16 h |
| `healthos verify` | 128 min to 4 h 15 min | 1 h + 30 min per GiB of database | 16 h |
| Create one container | 28-75 s | 5 min | 5 min |

One complete run took 4 h 42 min: restore 73 min, count 286 s and `healthos verify` 3 h 22 min,
which is 72% of the whole. Allow four to seven hours at this size.

A drill loads the disk and both cores. Run it after the nightly backup (03:30 UTC, up to five
minutes later) has finished and so that it ends before the next daily reconciliation
(`RECONCILIATION_DAILY_HOUR_UTC`, 02:00 UTC by default). Beside the backup, both take longer. Beside
the reconciliation, the seven-day heart-rate reread can take hours instead of minutes and holds
its data type for that long: webhook notifications of every type wait behind it and `/health`
reports `webhook_backlog`. They are processed within minutes after it ends and nothing is lost,
but readings arrive hours late.

A step that reaches its limit is stopped, and the terminal names the step and the limit in seconds;
the status file keeps the reason of the step (for example `restore_failed`). On a slower machine
multiply every limit in the table with `--time-limit-factor`, a whole number up to 100. The option
belongs to `drill`, `into-empty` and `check-handoff`:

```sh
sudo /usr/bin/python3 -m scripts.restore_archive drill --install-dir /srv/example \
  --identity-file /media/private/example-id --time-limit-factor 2 \
  -- '/media/example/a $1.dump.age'
```

If Docker does not finish creating a container in time, the command keeps looking for it for two
minutes and removes it. If it was not seen, the drill reports `cleanup_failed` and the next run looks
again before it does anything else.

When `healthos verify` fails, the terminal shows its counts for each source and the names of the
errors with how often each occurred, for example `Garmin exchange-placeholder: 10`. Record
identifiers, values and unrecognized lines are never shown, only counted. Run `healthos verify`
against a retained or running copy for the full lines.

When the restore, `ANALYZE`, the migration, a role step or the release check fails, the terminal
names the cause if it is a known one and says whether a new attempt can pass. A migration refused by a table
lock reads:

```text
Migration, exit 1: a table it needs is locked by another session
Temporary: a new attempt can pass
Recovery keeps automatic vacuum off until the migrations end, so a session opened on this copy by hand most likely held the lock; open none before the recovery ends
```

Each line is followed by its Turkish text. A new attempt costs the whole restore again: a failed
drill removes its copy, and `into-empty` needs a fresh project. So connect to the copy only after the
command has ended. `Temporary` marks the causes that end by themselves.
Everything else the step wrote is only counted, because it can hold stored values; a
Python error alone is about 80 such lines. A dump crafted for it can make a wrong one of the fixed
causes appear, but never text of its own. `into-empty` also keeps the named lines in its private
journal.

In the status file `analyze_failed` means that `ANALYZE` failed or reached its limit, and
`counts_timeout` means that the restored rows were not counted within the limit.
Neither says that the backup is damaged; `inventory_invalid` means that the inventory could not be
verified or that the restored data differs from it.
A release from before one of these reasons cannot read a status file that holds it. After going back
to such a release every drill stops with `Recovery could not proceed`; move `recovery-drill.json` out of the
backup status directory and run the drill again. Only the record of earlier drills is lost with it.

### Recover onto a new machine

Bring the off-host dump, its optional encrypted inventory with the original basename, and
the usual age identity or GPG passphrase file for an encrypted dump. Bring the matching
plugin-volume companion and any adopted private host files if the source used plugins.
Without the companion, [installed themes](#installed-themes-after-a-restore) have to be installed again.
Use only trusted backups you made. PostgreSQL executes archive SQL as the database owner,
a superuser in the bundled setup. Do not restore archives of unknown origin.

1. Install a release containing this CLI and the full migration path from the archive's
   stamped revision. Use compatible PostgreSQL tools and Docker Compose, Python 3.11+
   and the relevant decryptor. In the trusted release checkout, configure
   `./install.sh --mode full --no-start --backups no` with the intended source and OAuth
   settings. Keep native services, receivers, external schedulers and writers stopped.
   Use only the bundled Compose base for staging. Review any installer-selected or
   conventional override and defer optional integration overrides until the handoff is
   checked. The private installer `.env` must be the one for this installation, with
   separate generated database passwords and the intended runtime role.
2. Choose a new Compose project on the selected Docker engine. Make the release app
   image available locally as `example-recovery-app:latest` and prepare the pinned
   PostgreSQL and Caddy images from the same release. For the example below, prepare
   them with the explicit local context, installer environment, project and bundled base.

   ```sh
   docker --context default compose --env-file /srv/example/.env \
     --project-name example-recovery --file /srv/example/docker-compose.yml build app
   docker --context default compose --env-file /srv/example/.env \
     --project-name example-recovery --file /srv/example/docker-compose.yml pull postgres caddy
   ```

   Use a local Docker socket on the machine that will publish the app port. The CLI
   refuses occupied project resources, another deployment in the installation directory,
   an occupied app port or an existing handoff. After transfer, the stopped reservation
   holds the project on that daemon even from a different checkout or user account.
   The cold command selects the installer environment explicitly. Use `--docker-context`
   for a named local context or `--docker-host` for an explicit local Unix socket.
   Supply the ordered `--compose-file` list if selecting files explicitly. The supported
   initial selection is the release's bundled base. Record the observed first-run
   duration. The spool needs the plaintext dump size plus 2 GiB and PostgreSQL needs
   about 120% of the estimated source database size plus 2 GiB. Allow for both on shared
   storage. The inventory supplies estimates. Without one, the initial database estimate
   is the larger of four times the dump size and 1 GiB. Use `--legacy-database-bytes`
   to reserve more for a large legacy archive.

   For the space rule with an example, the spool directory, measured durations and
   `--time-limit-factor`, see [Size, time and the spool directory](#size-time-and-the-spool-directory).
3. Run the direct CLI from that checkout. Pass `--passphrase-file` for GPG, or omit
   the decryptor option for a plaintext custom dump. Use a private, single-link key
   file owned by the operator who runs the command.

   ```sh
   python3 -m scripts.restore_archive into-empty --install-dir /srv/example \
     --project example-recovery --docker-context default \
     --identity-file /media/private/example-id \
     -- '/media/example/a $1.dump.age'
   ```

   The inventory proves the backup is complete and consistent with itself, not who produced it.
   Use `--expect-source-system-identifier` or `--expect-source-database` if you have an
   independently known source coordinate. The private receipt includes the recorded source
   and the new physical target. The next backup records the new cluster as its source.
   The direct cold CLI exits `0` for core restored with a storage handoff, with or without
   inventory, `1` for a failed or interrupted attempt, and `2` for refusal. The Make wrapper
   reports success or failure. From the installation directory set
   `HEALTHOS_RESTORE_PROJECT`, `HEALTHOS_RESTORE_FILE` and `BACKUP_AGE_IDENTITY` or
   `BACKUP_KEY_FILE` in the environment and run `make restore-empty`. The project and dump
   are required. The core command reports plugin recovery separately. Use
   `--plugins-present` or `--no-plugins` to record what you know of the source; with
   the Make wrapper set `HEALTHOS_RESTORE_PLUGINS=present` or `none`. A source without
   a plugin-volume companion needs `none` once you have confirmed it used no plugins.
   Plugin recovery left `not checked` blocks the backup and writer steps below, and a
   new attempt then needs a fresh project.
4. Replace the existing Compose selectors in the installation's private `.env` with
   the values from the private receipt, using the actual absolute paths in order.

   ```dotenv
   COMPOSE_PROJECT_NAME=example-recovery
   COMPOSE_FILE=/srv/example/docker-compose.yml:/private/recovery/example/recovery.volumes.yml
   COMPOSE_PATH_SEPARATOR=:
   ```

   Run the following from the trusted release checkout as the same operator. Clear
   stale exported Compose and Docker settings. The command refuses shell selectors
   that disagree with the receipt. Each action checks the release files, model,
   image IDs, engine, reservation and storage before acting. PostgreSQL startup also
   checks the running system identifier and database OID before returning.

   ```sh
   handoff() {
     python3 -m scripts.restore_archive check-handoff --install-dir /srv/example \
       --project example-recovery --docker-context default "$@"
   }
   handoff
   handoff --action start-postgres
   handoff --running
   ```

5. If plugin recovery is pending or file-only state is possible, keep writers stopped.
   Close writer sessions and match the source runtime and helper role names. Run the
   pinned replay with the same decryption input. It accepts a verified core receipt
   with the recorded encrypted dump and companion. If either digest differs, restore
   the original files at the recorded paths before proceeding.

   A backup with a plugin companion but without an inventory cannot reach
   `start-writers` through the pinned commands. Keep writers stopped. Recover the
   matching dump, inventory and plugin companion, or make a new paired backup
   with an inventory on the original source while its writers are stopped. Start
   the recovery again with that set in a fresh project.

   ```sh
   handoff --action restore-plugins --identity-file /media/private/example-id
   ```

   Use `--passphrase-file` for GPG. Append the printed private plugin-volume override
   after the core override in the installer file. Restore adopted private files.
   On this database compare expected projection values and private file digests with
   the original recovery evidence. Check receipts, numeric owners, modes, settings,
   applied revisions, helper DDL ownership, restricted runtime insert/update/delete,
   identity sequence usage and denied writes to revision tables. Review the final
   volume mappings and run `handoff --running` before authorizing writers. Missing
   pairing or credentials leave plugin recovery pending. If you have confirmed the
   source used no plugins, declare `--no-plugins` (or `HEALTHOS_RESTORE_PLUGINS=none`)
   during the initial restore.
6. Append any needed bundled Apple, Garmin, map or read-source overrides after the
   handoff files and rerun `handoff --running`. The final model check verifies that
   the integrations preserve the database routes, service images and storage bindings.
   `docker-compose.read-source-ca.yml` and `docker-compose.plugin-registry.yml` are not admitted
   during a handoff (the model check and `--action backup` refuse them with `target_changed`):
   finish the handoff and the first replacement backup without them, then add them to the
   installer file and to the backup configuration (same selectors) and recreate the stack.
   Keep the app and plugin helper stopped while making the first replacement backup.

   ```sh
   handoff --action backup --backup-config /srv/example/private-backup.env \
     --identity-file /media/private/example-id
   ```

   Use a private backup configuration with your encryption settings and the same three
   Compose selectors as the installer file; the action refuses a configuration without
   them, because the scheduled backup later reads this file too.

   ```dotenv
   BACKUP_AGE_RECIPIENT=age1example
   COMPOSE_PROJECT_NAME=example-recovery
   COMPOSE_FILE=/srv/example/docker-compose.yml:/private/recovery/example/recovery.volumes.yml
   COMPOSE_PATH_SEPARATOR=:
   ```

   Include the plugin-volume override in `COMPOSE_FILE` when step 5 printed one. The
   recovery operator needs write access to the installation's `backups` and
   `backup-status` directories. The action checks that
   the inventory identifies the reopened cluster and, for recovered plugins, saves
   its paired private-volume archive in the same quiescent interval. Copy the dump,
   encrypted inventory and any plugin companion and adopted private files off-host.
   Run the replacement's isolated `drill` with `--app-image example-recovery-app:latest`
   and the matching decryption input; verify the drill and plugin evidence before
   retiring the original recovery set.

   On Linux, configure the backup unit with its timer disabled. For the stock system
   unit, the Docker endpoint must be the same local daemon. Its service identity is
   root with an empty capability set. If the cold operator owns the private override
   under a user-only state directory, install a root-owned, mode-0600 copy of each
   generated override under a root-owned, mode-0700 directory in `/etc/healthos`.
   Verify the copy byte for byte. Set the private `/etc/healthos/backup.env` to the exact
   project and absolute, ordered file list with those equivalent copies. Leave the
   original handoff files in the installer selection for the pinned commands. For a
   checkout outside `/opt/healthos`, configure the documented unit drop-in for all
   absolute checkout, command, credential and writable paths. Use
   `systemctl show healthos-backup.service` to check `WorkingDirectory`, `ExecStart`
   and `EnvironmentFiles`. Run the actual service with
   `sudo systemctl start healthos-backup.service` during this same quiescent interval.
   Verify it ran, produced a new inventory for this cluster and left a usable backup.
   If retaining its dump as a replacement, pair its plugin volumes during the same
   stopped-writer interval. Keep the timer off until this check succeeds.

   ```sh
   handoff --action start-writers
   ```

   For an intended webhook deployment, add `--webhook` to the writer action so its
   ports are checked before Caddy starts. After you verify the app, enable the tested
   timer and secure or remove temporary key copies.

A failure after staging leaves a private cold journal and may leave an identified partial
target. A failed restore transaction rolls back its own writes. A later unknown revision,
failed role setup or failed verification can leave restored rows committed. For inspection,
read the private phase, engine ID, recorded container/network IDs and keeper volume
references.

The staged PostgreSQL can be left running in three cases: the command was killed (`SIGKILL`), Docker
could not stop the container, or a second interruption (Ctrl-C twice) arrived while the command was
stopping it. In the last two the terminal says `Check whether staged PostgreSQL stopped`. Unless the
command had already turned automatic vacuum on again, that server runs without it until it is
stopped. Compare its ID and recovery labels with the journal, then stop it:

```sh
docker --context default container inspect \
  --format '{{.Id}} {{.State.Running}} {{json .Config.Labels}}' example-recovery-postgres
docker --context default container stop --time 60 example-recovery-postgres
```

The setting is only in the memory of that container, never in the data volume: a server started on
the volume later has automatic vacuum.

A crash before `ready.json` leaves an incomplete handoff. Inspect the journal and any handoff receipt
together. For disposal on the new machine, independently verify each resource's engine, ID, recovery
labels and mounts, then remove only those confirmed disposable resources. Keep storage referenced by a
completed handoff. Choose a fresh project for any new restore attempt.

| Missing or damaged input | Consequence and action |
| --- | --- |
| Dump | Recover a sound off-host copy or take a new backup on a still-running source. |
| Inventory | Absent can mean core restored with unverified content. Present and invalid fails. Recover the exact sound pair. |
| Age identity or GPG passphrase | Backups encrypted with that key are lost if it cannot be recovered. Plaintext dumps need no key. A still-running source can produce a new backup with a new key. |
| Installer environment and OAuth root | Recreate private settings and keep the original current `GOOGLE_TOKEN_ENCRYPTION_KEY` for current-format tokens. Older token formats or a missing original root can require fresh consent. |
| Garmin credential | Recover the separately protected key file before enabling Garmin pulls. |
| Apple receiver token | Restore or replace the separate token and sender configuration before enabling that receiver. |
| Plugin companion or adopted files | Recover the matching files and credentials before enabling the affected plugin. |
| Backup status directory | Recreate the configured status directory with the documented permissions. Backup and drill status repopulate on subsequent runs. |

### Scratch restore for comparison

Use the scratch restore to compare with the live database. Use only backups you made.
The archive's SQL runs in the live PostgreSQL service as the database owner, a superuser
in the bundled setup. Do not restore archives of unknown origin.

Both `scripts/restore.sh` and `scripts/restore.ps1` drop and recreate a scratch database and
read the live `health` database for comparison. Before reporting success they require
the complete Alembic revision lists to match. If they differ, the command fails and leaves the
scratch copy for inspection. Use a matching application and migrations in an isolated environment.
After a match, the scripts print the revision and row counts across the union of tables. Each table is
`equal`, `different`, `restored_only` or `live_only`; query/invalid-output errors and a
restored copy without tables fail the command instead of appearing equal. Count differences are informational: an old
snapshot and a changing live archive normally differ, and equal counts alone do not
prove content integrity. The isolated Compose drill freezes synthetic data and fails
unless every table matches. Both scripts check for free space equal to the live database size
on the PostgreSQL data volume before touching the scratch database.

```sh
BACKUP_AGE_IDENTITY=/path/to/healthos-backup.age \
  make restore FILE=backups/health-<stamp>.dump.age          # default target: health_restore
docker compose exec -T postgres dropdb -U health health_restore
docker compose exec app healthos verify                 # live archive hash check
```

If the age identity lives only off the server (recommended), copy it in for the drill and remove it
afterwards. Replacing the live database is a separate, destructive procedure; see the
[backup reference](reference/data-safety.md#database-backup-and-restore).

## Reorganize the raw archive once

Before migration `20261128_0051` every sync rewrote each raw row it received, and every rewrite
moved the row to a random free place in `raw_health_data`: the rows of recent days lie scattered
over the whole table, and a cold read of one week touches thousands of pages. `0051` stops the
rewrites ([raw record sightings](MIGRATIONS.md#raw-record-sightings--20261128_0051_raw_seen)) but
leaves the existing rows where they are. One `CLUSTER` puts them in data type and time order.
It is an operator step in a maintenance window, not a migration; nothing is deleted or changed.

**Order.** Deploy `0051` first and let at least one night pass with it (the nightly
reconciliation and backup, ideally a weekly 90-day reconciliation too), and check that the
deletion marks look as before (`healthos status`, the `SOURCE_DELETIONS_MARKED` events). Only
then cluster: with the old write path the rows a sync returns would scatter again within days.

**Window.** `CLUSTER` holds `ACCESS EXCLUSIVE` on the table for its whole run, so reads wait too
and the app must be stopped. Its time grows with the table: measured on copies of a 10 GB table,
17 to 32 minutes for `CLUSTER` and about 2 minutes for the `VACUUM`; plan a 60-minute window.
Start it after the nightly backup (03:30 UTC, see above) has finished and been checked and after
the nightly reconciliation, for example at 04:30 UTC. Never start it on a Sunday morning: the
weekly 90-day reconciliation starts at 03:00 UTC and can run into the afternoon, and the app
must not be stopped under it. Pick another weekday and check the reconciliation and backup
have ended (`healthos status`, `docker compose logs app`). It needs free disk of about twice
the size `pg_total_relation_size('raw_health_data')` reports (new table, sort files and new
indexes before the old ones are dropped); it is transactional, so a failure or an interruption
leaves the table exactly as it was.

Run it detached. A run of 17 to 32 minutes over a plain ssh session is cancelled when the
connection drops. Put the commands in a script on the host and start it with `setsid`, then
follow the log.

```sh
# Before: last night's backup is complete and copied off the host, and the disk has room.
sudo cat "$BACKUP_HOST_DIR/last-backup-status.json"   # result "success", timestamp from last night
df -h /var/lib/docker
docker compose exec -T postgres psql -U health -d health -c \
  "SELECT pg_size_pretty(pg_total_relation_size('raw_health_data'))"

docker compose stop app
docker compose exec -T postgres psql -U health -d health -c \
  "SELECT count(*) FROM pg_stat_activity WHERE datname = 'health' AND pid <> pg_backend_pid()"

cat > cluster-raw.sh <<'SCRIPT'
#!/bin/bash
# lock_timeout: fail fast if something still holds the table. statement_timeout = 0: the
# CLUSTER must not be cut off by a configured limit.
date -u +'start %FT%TZ'
docker compose exec -T postgres psql -X -U health -d health -v ON_ERROR_STOP=1 < /dev/null \
  -c "SET statement_timeout = 0" \
  -c "SET lock_timeout = '10s'" \
  -c "SET maintenance_work_mem = '512MB'" \
  -c "SELECT 'before', pg_relation_filenode('raw_health_data'), pg_relation_size('raw_health_data')" \
  -c '\timing on' \
  -c "CLUSTER raw_health_data USING ix_raw_health_data_type_start" \
  -c "SELECT 'after', pg_relation_filenode('raw_health_data'), pg_relation_size('raw_health_data')"
rc=$?
date -u +"end %FT%TZ rc=$rc"
echo "$rc" > cluster-raw.rc
SCRIPT
setsid -f nohup bash cluster-raw.sh > cluster-raw.log 2>&1 < /dev/null

tail -f cluster-raw.log    # "end ... rc=0" and cluster-raw.rc holding 0 mean it finished
docker compose start app   # only after rc=0, or after an abort
# Online (reads and writes go on); refreshes the statistics and the visibility map. Run it
# detached the same way if you do not want to wait for it.
docker compose exec -T postgres psql -U health -d health \
  -c "SET statement_timeout = 0" -c "VACUUM (ANALYZE) raw_health_data"
```

**Abort.** To stop a run that takes too long, cancel the backend; do not kill the process or the
container:

```sh
docker compose exec -T postgres psql -U health -d health -c \
  "SELECT pg_cancel_backend(pid) FROM pg_stat_activity
   WHERE datname = 'health' AND query LIKE 'CLUSTER raw_health_data%' AND pid <> pg_backend_pid()"
```

This is safe because `CLUSTER` is one transaction: it writes the new copy beside the old table
and swaps them only at the end, so a cancel rolls back and the table stays as it was and is
fully usable. Check that: `pg_relation_filenode('raw_health_data')` must equal the value printed
as `before` in the log (the swap changes it), and the row count is unchanged. The half-written
copy is dropped by the rollback and its disk space is freed (see `df -h /var/lib/docker`).
Then start the app again. The reorganization is only postponed; run it later in a new window.

Afterwards `relallvisible` is close to `relpages`, and the pages holding the last week of steps
drop to a small fraction:

```sh
docker compose exec -T postgres psql -U health -d health -c \
  "SELECT relpages, relallvisible FROM pg_class WHERE relname = 'raw_health_data'"
docker compose exec -T postgres psql -U health -d health -c \
  "SELECT count(DISTINCT (ctid::text::point)[0]) FROM raw_health_data
   WHERE data_type = 'steps' AND source_start_time >= now() - interval '7 days'"
```

If something is wrong after the window, restore that night's backup. New rows are appended in
the order they arrive from then on and no longer move; a second `CLUSTER` (the same window) is
optional, at most yearly.

## Restart the Umay bridge

The host bridge can use [`deploy/systemd/healthos-bridge.service`](../deploy/systemd/healthos-bridge.service). Paths assume `/opt/healthos`, dependencies installed with `sudo env UV_PYTHON_INSTALL_DIR=/opt/healthos/.python uv sync --frozen --no-dev`, and CLI `/usr/local/bin/codex`.
Install **Codex CLI 0.161.0 exactly**: the full platform package archive with companion executables from the official release page, or npm package `@openai/codex@0.161.0` (`npm install -g @openai/codex@0.161.0`); see [deployment step 9.1](DEPLOYMENT.md#9-optional-the-umay-bridge).
The single-binary `codex-x86_64-unknown-linux-musl.tar.gz` omits `codex-code-mode-host`. Without it, startup refuses the CLI: `exec did not report its nested tools; codex-code-mode-host may be missing: install the full Codex package`.
Check `ls -l /usr/local/bin/codex /usr/local/bin/codex-code-mode-host`: both must be executable, side by side. Keep all companion executables together. For npm, check these names with `ls -l` in the package's native binary directory, not beside `codex.js`; retain the full package.
Adjust the unit's explicit paths for your installation (for npm, `CODEX_BRIDGE_CLI` must name the native `codex` binary); no dependency upgrade is needed.

1. Stop any manually launched bridge using its recorded `bridge.pid` before enabling the unit.
   Provision a dedicated account and private home (once):

   ```sh
   sudo useradd --system --user-group --home-dir /var/lib/healthos-bridge --shell /usr/sbin/nologin healthos-bridge
   sudo install -d -m 700 -o healthos-bridge -g healthos-bridge /var/lib/healthos-bridge
   sudo install -d -m 700 /etc/healthos
   ```

2. Sign in on the headless server as this account with the unit's `HOME` and `CODEX_HOME`; the file-store override ensures the launcher finds `$CODEX_HOME/auth.json`.
   Complete the code entry in another device's browser; if disabled, enable device code login in your ChatGPT account's security settings (or ask the workspace admin).
   An existing login can instead be provisioned privately as `/var/lib/healthos-bridge/auth.json`, owner `healthos-bridge`, mode 0600; never put credentials in the checkout or the unit:

   ```sh
   sudo -u healthos-bridge env HOME=/var/lib/healthos-bridge CODEX_HOME=/var/lib/healthos-bridge /usr/local/bin/codex login -c cli_auth_credentials_store=file --device-auth
   sudo -u healthos-bridge env HOME=/var/lib/healthos-bridge CODEX_HOME=/var/lib/healthos-bridge /usr/local/bin/codex login -c cli_auth_credentials_store=file status
   sudoedit /etc/healthos/bridge.env
   sudo chmod 600 /etc/healthos/bridge.env
   ```

   In that root-owned environment file, set `CODEX_BRIDGE_TOKEN` to the backend's existing
   private token (or provision one random value in both places). Do not paste it into shell
   arguments or logs. The service also reuses an existing private `bridge.token` when no
   environment token is supplied; if neither exists, startup fails instead of rotating it.
   Set `CODEX_BRIDGE_BIND_HOST` only to override address selection. The default remains the
   `docker0` gateway on Linux Docker Engine, loopback elsewhere. Only loopback, `docker0` and Compose
   `br-*` bridge addresses are accepted; another address needs `CODEX_BRIDGE_ALLOW_NON_LOCAL_BIND=1`
   (a warning at every start; restrict port 8766 with the firewall), and `0.0.0.0` is always refused.
   A token that only passes the earlier 16-character strength rule is refused unless
   `HEALTHOS_ALLOW_LEGACY_SECRETS=1` is set ([strength](reference/config.md#secret-strength)). The app's existing
   `host.docker.internal:host-gateway` mapping needs no change. Keep the backend's explicit
   `CODEX_BRIDGE_URL`; for a native backend use `wss://127.0.0.1:8766` and a loopback bind.
   Service mode never writes `.env` and does not need to read it: the checkout's mode 600
   `.env` stays unreadable to this account, so service settings belong in `bridge.env`.
   Recreate the app only after a token or URL change.

3. Apply the existing [`deploy/firewall/`](../deploy/firewall/) nftables or UFW instructions
   before starting. Only loopback and Docker bridges may reach port 8766. UI/API stays on
   `127.0.0.1`; the default public tunnel forwards only `POST /webhooks/google-health`.
   The account needs read/execute access to the checkout and Python environment, not write access.
   The virtualenv's Python interpreter and CLI must live outside `/home` (`ProtectHome=true`). If
   `uv` downloaded Python into your home directory, the unit's `ExecStartPre=` check stops it with
   a journal line naming the fix instead of a bare `203/EXEC`; rebuild the environment inside the
   checkout:

   ```sh
   cd /opt/healthos && sudo rm -rf .venv
   sudo env UV_PYTHON_INSTALL_DIR=/opt/healthos/.python uv sync --frozen --no-dev
   ```

   ```sh
   sudo install -m 644 deploy/systemd/healthos-bridge.service /etc/systemd/system/healthos-bridge.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now healthos-bridge
   ```

The bridge terminates TLS itself: port 8766 is `scripts/codex_bridge_front.py`, which holds the key
derived from the token, checks the bearer, proves the app-server it forwards to by asking it for the
launcher's random directory, and replaces the bearer with a throw-away inner token. The app-server
listens on a private loopback port. An old plain bridge left running is refused with a clear message:
stop it and start the launcher or the service again, with `.env` unchanged.

The WebSocket ends at the front, which passes only the chat's seven RPCs in their exact shape
([list](ARCHITECTURE.md#local-codex-chat-umay-bridge)). Restart the bridge after every update and
whenever `app/personas/umay/soul.md`, the filter or the chat's thread definition changes: the front
reads them once at start, and the launcher and the chat both refuse a bridge verified under
another version. A manual launcher run says so and tells you which PID to stop.

Routine operations and diagnostics:

```sh
sudo systemctl stop healthos-bridge
sudo systemctl start healthos-bridge
sudo systemctl restart healthos-bridge
sudo systemctl status healthos-bridge --no-pager
sudo journalctl -u healthos-bridge -n 80 --no-pager
ss -ltn | grep 8766
```

`Type=notify` makes `systemctl start` wait for the runtime checks and an authenticated TLS front response before the launcher sends `READY=1`.
After a successful start, open Umay on the local dashboard. The supervisor stops the process group, waits up to five seconds,
then kills leftovers; systemd also owns the entire cgroup with a 15-second stop limit.
Unexpected exits fail the service, including a spontaneous exit 0. Restarts wait 10 seconds,
with at most five starts per 300 seconds. After fixing a login, executable, port conflict or
configuration problem, use `sudo systemctl reset-failed healthos-bridge`, then start it again.
Identity stays in `/var/lib/healthos-bridge/healthos-bridge/`, directory 0700 and private files
0600. Service output goes to the journal; no detached PID is adopted. Enablement survives reboot.
The first service start copies the source login; later starts keep credentials refreshed inside the isolated home.
To renew that login, stop the service and repeat the login command above with `CODEX_HOME=/var/lib/healthos-bridge/healthos-bridge`, then start the service.

Without systemd, the manual launcher remains available; its files are under
`~/.codex/healthos-bridge/` (or `CODEX_HOME`), including `bridge.pid` and `bridge.log`:

```sh
kill "$(cat ~/.codex/healthos-bridge/bridge.pid)"
uv run --frozen --no-dev python scripts/start_codex_bridge.py
docker compose up -d --force-recreate app      # only if token or URL changed
```

Older bridges might still listen on `0.0.0.0`: stop them explicitly before relaunching, since
manual mode reuses a healthy instance. Manual mode alone does not restart after reboot.
In the panel, missing settings, refusal, timeout and disconnect show safe Umay messages;
five retries use increasing waits, then **Yeniden bağlan** resets the budget. Sending is disabled
while waiting. Reconnecting starts a new ephemeral conversation; there is no persistent memory.
Requested health records still go to OpenAI through the signed-in account for interpretation.
Synthetic process/WebSocket tests do not validate server systemd, Docker routing or firewall rules;
the maintainer must verify start/stop/reboot, allowed Docker access and denied LAN access there.

## Recover pending Apple phone deliveries

Run `healthos apple-status` locally. A positive `pending_payloads` count means the
receiver stored complete bodies that still await a processing receipt. Use the same
installation and database as the receiver.

```sh
healthos apple-replay-pending
healthos apple-status
```

If the command reports the Apple archive is busy, wait for the current Apple operation
to finish and retry. The command reports how many bodies it processed and how many had
an invalid format. Confirm the pending count reaches zero after recovery. If a database
error interrupts the command, resolve it and run the command again. Completed receipts
are kept, and deliveries added during replay can be picked up on the next run.
[Apple Health receiver](reference/apple.md#phone-receiver)

## The webhook went quiet

**Sistem → Durum → Google bildirimleri → Bildirim ayrıntıları** shows the same diagnostics as the
read-only endpoint below (it needs UI authentication and cannot be reached from the public webhook host):

```sh
api /api/webhooks/status | python3 -m json.tool
```

- `last_notification_at`: the last delivery received with a valid signature and at least one
  valid notification element, not counted as an old replay. It is neither processing success
  nor the latest data write. In the older archive, only the verification time of a delivery that
  has its raw bytes and a valid element counts as evidence.
- `silence`: the service computes the seven-day threshold. The state `missed` (with `warning`)
  means notifications stopped while the scheduled catch-up kept finding new records
  ([criterion](reference/webhooks.md#silence-while-google-holds-data)); the counter
  `catch_up_found` counts the catch-up rounds that found new records. The first configured application
  start begins the waiting period; a new installation is not immediately treated as silent. An
  unconfigured receiver, no delivery received yet, the threshold being exceeded and the status
  endpoint being unreachable are shown separately in the panel. A challenge, malformed traffic,
  a body whose elements were all rejected and an old replay do not reset the time.
- `counters.scope=persistent_diagnostic_events`: events are only added to the separate
  `webhook_status_events` table added by `20261025_0017`; the webhook archive is not changed.
  `since` is the time of the first diagnostic observation; the counters are shared across
  processes and survive a restart. No counters are derived from the earlier archive; during a
  database outage observations can be missed.
- `reasons` separates authorization, missing/malformed/invalid signature, key download error,
  challenge, duplicate delivery, old replay and processing errors. `units` states the counting
  units. One request can produce more than one event; `valid` is cryptographic success only.
  `invalid` sums missing/malformed/invalid signatures; authorization and key errors stay separate.
  If Google's keyset cannot be fetched (`key_download_failed`), the response is `503`, not `401`:
  it is no verdict on the signature, and Google retries the delivery later.
- Pre-authorization rejections (`authorization_rejected`, `receiver_unconfigured`) can be triggered
  by anyone and their diagnostic rows are not deleted; therefore at most one row per reason per
  minute is persisted. The `counters` value of these two reasons can be lower than the number of
  requests. Reasons at the authorized stage and deliveries are written completely.
- `process_local` is held in memory only since the start of this process (`since`); it resets on
  restart and is not shared between workers. `unpersisted` counts, per reason, the
  pre-authorization rejection rows skipped by sampling. `rate_limited.authorized` and
  `rate_limited.unauthorized` count the requests the two webhook budgets rejected with `429`;
  rate rejections are never persisted ([limits](#webhook-and-manual-write-limits)).
- `expired` is not the signature's expiry: the format has no such field. The local
  `SIGNED_REPLAY_MAX_AGE` rule prevents reprocessing an archived body whose first verification was
  **more than 24 hours** ago. Such a request can count as both `valid` and `expired`;
  the response stays 204. A delivery at exactly 24 hours is accepted under the current rule.
- Because there is no subscription and renewal evidence or client, `subscription.status` and
  `renewal_status` are always `unknown`; configuration readiness is not renewal success.
  The GET call does not go to Google and neither creates nor renews a subscription. `last_error`
  contains only a fixed code, the verification/processing stage and a time; it contains no
  signature, body or health value.

Symptoms: the dashboard's newest records lag by hours, or `/health` reports `stale`/`degraded`.
Since the [scheduled catch-up](reference/sync.md#scheduled-catch-up) fetches every data type on a
timer, silent notifications no longer delay the data by hours; they show up as the `/health`
reason `webhook_silent` (no notification for `WEBHOOK_SILENT_AFTER_MINUTES`, while the catch-up
keeps finding new records) and as the state `missed` in the panel
([criterion](reference/webhooks.md#silence-while-google-holds-data)). On 15 November 2026
notifications that had arrived several times an hour stopped at once for more than six hours
while the endpoint stayed reachable (an unauthenticated POST got 401) and Google held new records;
the cause is unknown, and the subscription lives on Google's side, where HealthOS cannot query it.

1. **App state.**

   ```sh
   api /health | python3 -m json.tool
   docker compose exec -T app healthos webhook-status
   ```

   Look at `last_webhook_received`, `last_webhook_processed`, `pending_notifications`,
   `failed_notifications`, `stale_streams` and `reasons`. `webhook_silent` in `reasons` (and
   `webhook_silent.silent: true` with its `last_notification_at`, `catch_up_rounds_with_new_records`
   and `last_found_at` in `webhook-status`) means Google holds data it did not announce: go on
   with steps 3 and 4; the catch-up keeps the data current meanwhile. `stale` means every frequent stream
   (heart rate, steps, activity, energy) is older than `PIPELINE_STALE_THRESHOLD_MINUTES`.
   Received but not processed points at the app or Google API; not received points at the path
   from Google.
2. **Logs.**

   ```sh
   docker compose logs --since 24h app | grep -E 'WEBHOOK_|WATCHDOG_|RECONCILIATION_|SCHEDULED_CATCH_UP_|TOKEN_REFRESHED|RATE_LIMITED'
   ```

   `SCHEDULED_CATCH_UP_COMPLETED` with `records` above 0 while no `WEBHOOK_ELEMENT_PROCESSED`
   appears is the silence itself. `SCHEDULED_CATCH_UP_PAUSED` with `reason=credentials` means the
   Google connection needs a new consent (step 4); with `reason=google`, Google answered 429/5xx
   or could not be reached, and the catch-up retries after a doubling pause.

   `WEBHOOK_SIGNATURE_INVALID` with `reason=authorization` means the subscriber's secret and `.env`
   differ. `WEBHOOK_VERIFICATION_UNAVAILABLE` means Google's public keyset could not be fetched:
   the delivery got 503 and Google retries it, so check the app's outbound network rather than the
   secret. A rising `process_local.rate_limited.authorized` means real deliveries are hitting 429
   (`WEBHOOK_REQUESTS_PER_MINUTE`). `WEBHOOK_REPLAY_IGNORED` means a signed body older than 24 hours arrived again and was
   deliberately not reprocessed.
3. **Tunnel.** `systemctl status cloudflared`, `journalctl -u cloudflared --since '6 hours ago'`,
   then the external checks in [CLOUDFLARE_TUNNEL.md](CLOUDFLARE_TUNNEL.md#verify-the-public-surface):
   an unauthenticated POST must return 401.
4. **Google side.** Check that the subscriber still exists and points at the same URI. Testing-mode
   OAuth refresh tokens expire after seven days, which stops both webhook follow-up reads and syncs.
   HealthOS has no command that queries or renews the subscription. If it is gone or points
   elsewhere, register it again as at installation: `healthos webhook-readiness`, then the
   subscriber registration in [DEPLOYMENT.md](DEPLOYMENT.md#7-webhook-through-cloudflare-tunnel)
   (step 4) and [CLOUDFLARE_TUNNEL.md](CLOUDFLARE_TUNNEL.md). The first verified delivery
   afterwards clears `webhook_silent`.
5. **Recover.** Retry stored but unprocessed notifications, then fill the gap from Google:

   ```sh
   docker compose exec -T app healthos webhook-replay-pending
   docker compose exec -T app healthos reconcile --days 7
   ```

   The watchdog (every `WATCHDOG_INTERVAL_SECONDS`, default 15 minutes) also starts one bounded
   reconciliation by itself when all frequent streams are stale, at most once per
   `RECOVERY_COOLDOWN_MINUTES`. Reconciliation runs daily (7 days back) and weekly (90 days back)
   regardless.

## Abandoned backfill windows

Backfill downloads history in windows (`BACKFILL_WINDOW_DAYS`, default 31) per data type. A window
that fails five times is retried only after every other window; on its tenth failure it is marked
`abandoned` and the app logs `BACKFILL_WINDOW_ABANDONED`. An abandoned window is skipped from then
on, so it no longer blocks newer windows of the same type, but **its date range is missing from the
archive** until you act.

```sh
api /backfill/status | python3 -m json.tool    # rows with "status": "abandoned" and last_error
docker compose exec app healthos backfill  # also lists abandoned windows and exits 1
```

`last_error` holds a short error class and code (for example a 403 for one range). Fix the cause
first, then requeue the abandoned windows with a fresh retry count and run the backfill again in
one step (leave out `--data-type` to requeue every type's abandoned windows):

```sh
docker compose exec app healthos backfill --reset-abandoned --data-type steps
```

A requeued window resumes from its saved page token; if it keeps failing it is abandoned again
after ten more attempts.

If Google simply has no accessible data for that range, leaving the window abandoned is harmless.

### Re-fetching a period whose windows are already completed

A plain `healthos backfill` never re-reads a range whose windows are `completed`; it only
plans before the first and after the last window. To fetch such a period again with retrieval
receipts, add new `pending` windows for it and run `backfill --data-type`. A one-off backfill of a
past period (prerequisites, window SQL, monitoring, stop/resume, verification) follows a separate
maintainer runbook that is not part of the published tree.

## Identity review and decisions

The steps below follow `healthos identity-backfill` (the `identity-reconcile` job runs it nightly). What the migration that introduced it changed and how to roll that back are in the [migration notes](MIGRATIONS.md#20261021_0012-record-identity-source-chains-superseded-duplicates).

Review the dry run before writing anything. Per data type:

- `chains`: every link it would record, `from` → `to` (labels: platform / device or package /
  recording method; `fingerprints`: the first 12 characters of each source's fingerprint) with
  `gap_seconds` between the old form's last and the new form's first sighting. Expect one chain
  per device rename or package-suffix change you know of, in each data type that device writes.
  A chain between two devices you know are different (a band replaced by a watch of the same
  platform, worn one after the other) is wrong: reject it after the run
  (`identity-decide reject`, below); it only ever merges rows with equal readings, so nothing is
  lost meanwhile.
- `review`: the chains decided by the reconciler that you have not confirmed or rejected yet
  (all of them, after the first run). `healthos status` lists them too
  (`identity_review_suggested`) until you decide.
- `ambiguous`: sources the rule left open, each with `why` and the `candidates`: `a source of its
  class ended less than five minutes before` (a rename in the middle of a fetch), `more than one
  source of its class ended before it`, `another source of its class appeared in between`,
  `its predecessor has more than one successor candidate`, `another source of its class was seen
  alongside` / `seen alongside another source of its class` (a second device of the same platform
  and recording method around the rename, not yet known to be another device), `history
  incomplete`. **Nothing is linked for them**: both sources keep their rows, the readings are
  visible (counted twice where they are the same records), and deletion marks between them stay
  deferred. That is the safe side; decide each with `identity-decide`.
- `kept_apart`: pairs of sources of one class that stay separate; `established: true` when
  Google returned different values for the same record under both, for three records in at least
  two fetches, the later one with records newer than the first (two devices recording side by
  side: your second watch belongs here, against both names of the band), or you decided them
  distinct; `false` when nothing decided them (see `ambiguous`).
- `review_distinct`: pairs established distinct by that evidence alone although it looks like a
  rename: one source began as the other ended (and no form of one was worn alongside a form of the
  other for more than a day), or most records both hold came back with the same reading (Google
  reprocessed old records under the new name, a few with other values). Nothing is merged and no
  deletion is marked because of them; confirm with `identity-decide distinct`, or, if it was a
  rename, decide `not-distinct` and `link`.
- A device field Google adds to a source's records (`formFactor`, `manufacturer`: e.g. a band
  sent until then by its name alone, now with `formFactor: "FITNESS_BAND"`, sometimes without the
  name) makes a new form of that source, like a rename: it appears under `chains`/`review` (or
  `ambiguous` when Google sends both forms side by side), and is decided the same way. Two
  different values of such a field (a phone and a watch) are never one device, through whatever
  forms: `identity-decide` refuses a link that would make them one (`ambiguous` says so: "its
  earlier form belongs to a device with another value of a device field").
  Two forms are only taken for one source when every other `dataSource` field is byte for byte
  the same (platform, recording method, the whole `application`, any field Google adds outside
  `device`). If a dry run (`identity-backfill --dry-run`) after Google added a device field shows
  the old form's rows under `deletions_kept` instead of a chain, `ambiguous` or
  `deletions_suspicious`, Google changed another field as well, and the two forms are treated
  as two sources (`identity-decide` refuses to link them, and their deletions are marked like
  any other's): compare the two forms' `dataSource` in what Google sent
  ([Audit what Google sent](#audit-what-google-sent)) and report the difference (its shape, no
  values) so the rule can be extended.
- `deferred_deletions`: rows complete fetches did not mark because another source, that may be
  their device renamed, returned the same reading (`rows_of`, `returned_by`, how many, since
  when; one row each in `identity_deferred_deletions` until a later complete fetch of their
  window decides them).
  Decide that pair: `distinct` (two devices: the next complete fetch marks them) or `not-distinct`
  and `link` (one device: they stay, counted once; the pair leaves this list at once, and the next
  complete fetch of the data type resolves its rows).
- `refuted`: chains whose two forms turned out to be two devices (no longer used: the rows they
  linked count on their own again); a chain in state `lapsed` was decided by the reconciler only
  because another chain made a rival source continue elsewhere, and that chain is no longer live
  (it is live again when that one is); `returned`: chains whose old form was seen again (a name
  changed back: still one device, its records get rows of their own, linked to the device's).
- `linked` (rows that would be superseded, by reason) should be in the order of the chains above;
  `superseded_marked` of those carried a deletion mark (it stays, as history); `deletions_kept`
  the deleted records with no other source at their instant (genuine deletions; expect a few per
  data type), `deletions_suspicious` deleted records whose instant another, undecided source still
  holds live (possibly a rename nobody decided: look at `ambiguous`); `kept_differing` rows of a
  chained source that measured something else than the row holding the record (kept, both
  count); `distinct_sources` the records (match keys) held by two devices; `conflicts` (rows of
  one device left double because linking them would close a cycle of links, or would join two
  values of a device field; listed in `status`) should be 0;
  `start_mismatches` rows with a stale stored start (settled last); `agreement` per pair of
  sources with evidence of two devices, how many records this run settled that both hold with
  the same reading and how many with two (the counts over every record both hold, kept per
  record in `raw_source_agreements`, decide whether the pair is two devices; a chain is refuted
  only when all of them were counted).

Then:

```sh
docker compose exec -T app healthos identity-backfill > /tmp/identity.json
docker compose exec app healthos verify     # exit 0: guards, keys, links, chains, views
docker compose exec app healthos status     # identity_reconcile per data type; review list
docker compose logs app | grep SCHEDULER_STARTED # identity_reconcile_enabled: true
api /health
```

**Deciding what the reconciler left open** (`healthos identity-decide`). Each decision is
recorded append-only in `raw_source_decisions` (with the time and your `--note`), applied at once,
and `verify` checks that every chain you linked names its decision. Always run it with
`--dry-run` first: it writes nothing and prints the effect (links it would make, chains, open
cases afterwards). Fingerprints are given as the reports print them (12 characters; any unique
prefix of at least 6); `healthos identity-sources --data-type <type>` lists every source of a
data type with its fingerprint, sightings, device, the sources it is established distinct from,
the chains with their review state and what the rule leaves open.

```sh
# A rename the rule left open (e.g. within five minutes): FROM is the earlier form.
docker compose exec app healthos identity-decide link --data-type <type> \
    --from <fingerprint> --to <fingerprint> --note "renamed in the app" --dry-run
# A chain you checked: off the review list. A wrong one: no longer used.
docker compose exec app healthos identity-decide confirm --data-type <type> --from … --to …
docker compose exec app healthos identity-decide reject  --data-type <type> --from … --to …
# Two devices whatever the evidence, or a stray duplicate that is not a second device.
docker compose exec app healthos identity-decide distinct     --data-type <type> --from … --to …
docker compose exec app healthos identity-decide not-distinct --data-type <type> --from … --to …
```

Every decision settles again exactly the rows whose devices it changes: after `link`,
`not-distinct` or a `confirm` that makes a rejected chain live again, every row written since the
later of the two sources was first seen (rows of both forms are linked where they hold the same
reading); after `reject` or `distinct`, every row of a link between the two sides (also rows
archived before 20261020_0011). The links made across the two sources stop hiding anything at once
(both count again in the dashboard, Umay and the `analytics_*` views, each device once; `verify`
notes the links as no longer in force), and both sources are free for another chain - so after a
wrong `link`, `reject` it and `link` the right pair. The latest decision per question wins, so
every decision is undone by the opposite one, exactly in what is counted (`link` or `confirm`
after `reject` uses the chain again, and a chain the reconciler decided because of it is live again
with it; `not-distinct` after `distinct`). There is no decision that forgets one: return to "what
the evidence says" by deciding what it says. **`distinct` has a permanent consequence**: from then
on a row of one source whose reading comes back only under the other is marked deleted by the next
complete fetch, and a mark is never removed by a decision (the outcome and `--dry-run` say so in
capitals); undoing it with `not-distinct` restores what is counted, not the marks. Decide it only
for two devices. An owner's `distinct` reaches the other forms of a device only through chains you
linked or confirmed (a chain only the reconciler suggested may be wrong). A decision that would
make one source continue as two (or close a cycle) is refused, naming the chain to reject first.
A deletion left undecided between two sources is decided by the next complete fetch of its window
after your decision (the daily deletion check, or a `backfill` of that window); the decision itself
fetches nothing. A decision records only itself: a chain it makes possible (say `distinct` leaves
a retired watch the only candidate before a new name) is listed under `left_to_reconciler` and
decided by the next nightly run, listed for review like any other. For a chain the reconciler
suggested, `confirm` after `reject` restores what is counted but marks the chain reviewed
(`confirmed`); if the reconciler linked one of the freed sources elsewhere meanwhile, `confirm` is
refused naming that chain (reject it first). A decision waits up to a minute while a reconciler
batch run holds the single-run lock, then is refused naming it; run it again after
`healthos status` shows the run finished. If a decision or a nightly run fails after devices
changed, the rows still to settle are kept (`pending_settle`) and the next run settles them (a
`--dry-run` shows them among what it would settle).

The next morning, `healthos status` shows `last_mode: incremental` with a fresh
`last_finished_at` per data type, its `last_result` with the counts and an `open` section
(chains to review, ambiguous sources, pairs kept apart that nothing decided, pairs that look like
a rename although evidence made them two devices, refuted chains, deferred deletions), and
`identity_deferred_deletions` lists the deletions waiting for a decision; the log has
`IDENTITY_RECONCILE_COMPLETED` (and one `IDENTITY_RECONCILE_DATA_TYPE` per data type). Check
`open` after every rename you notice; anything listed there is counted twice (never hidden) until
you decide it. A data type that never had a full run gets its first full pass from the nightly
job (`skipped: no full identity-backfill of this data type yet: ran its first full pass`).
`IDENTITY_RECONCILE_LOCK_BUSY` (and `retrying in … s` on stderr) means a batch met a long sync, a
deletion check, an import or the watchdog's recovery after a restart and backed off. The run then
goes on with the other data types (`IDENTITY_RECONCILE_DATA_TYPE_DEFERRED`) and tries the busy one
again: the nightly job until the window ends (03:55 UTC, `IDENTITY_RECONCILE_UNTIL_HOUR_UTC`/
`_MINUTE`), a later run and `identity-backfill` by hand for `IDENTITY_RECONCILE_LOCK_WAIT_MINUTES`
(60; printing each retry; `0` gives up after 8 attempts).
`error: … could not get the identity lock` in that data type's `last_error` (and
`IDENTITY_RECONCILE_DATA_TYPE_FAILED` in the log) means it gave up: nothing of that batch was
written, the other data types still ran, and the next run resumes from the checkpoint.
`failed_nights` beside it in `status`, and `identity_lock_contention` in `/health` (a warning, the
status stays as it is), count the nights it has gone unsettled. More than one: run
`identity-backfill --incremental` by hand during the day (not right after a restart, while the
watchdog's recovery fetches: `WATCHDOG_RECOVERY_STARTED` in the log; the run waits for it up to
the minutes above), and check `docker compose logs app | grep -E 'RECONCILIATION_COMPLETED|IDENTITY_RECONCILE_'` for
a reconciliation that ran past 03:55 UTC. By hand, `identity-backfill` then exits 1 after printing the report. Run the incremental pass by hand with `identity-backfill --incremental [--dry-run]`.

Duration: the first pass (timelines) reads every row once, the second links in batches of 5,000
rows, each its own transaction with `statement_timeout` 120 s. On a synthetic archive of 1.4
million rows (PostgreSQL 16, developer laptop) a full run took 2 min 19 s (≈ 10,000 rows/s); an
incremental run right after under a second. Scale by your row count (`healthos status`
prints `raw_records`) and allow several times longer on a small server. It prints its progress per
batch on stderr and is idempotent: if it is interrupted (or a batch times out), run it again, or
resume the second pass where it stopped with the `--data-type ... --after ...` that the last
progress line names (the first pass always reads the whole data type, and rows with a stale start
before `--after` are still settled), then once more without them. `--batch-size` (default 5,000;
inserts are chunked for any size) and `--statement-timeout` tune it.

## Retrying failed derived days

After the computation error has been fixed, without changing `METHOD` or the source records:

```sh
python -m app.cli.derived_retry 2026-09-01 2026-09-30 Europe/Istanbul --dry-run
python -m app.cli.derived_retry 2026-09-01 2026-09-30 Europe/Istanbul
```

Both dates are inclusive and the range is 1–366 days; the time zone must be given explicitly. Only
the current method's existing `build_error` days in that range and time zone are candidates; no
cold day is created. If the source has changed, the current revision is computed under the lock.
Each day is committed in its own transaction and the lock is released between days. An interruption
rolls back only the day in progress; running again skips the successful days. Normal reads and the
scheduler do not retry failed days on their own unless the source revision changes.

The report contains the numbers of candidate, processed, successful, failed, source-changed and
skipped days; it contains no health value. Skipped days are days that are not candidates
(missing/healthy) and candidates another builder fixed while waiting for the lock. A source-changed
day is one whose source changed while it was being recomputed; the refresh queue rebuilds it and it
is not counted as failed. `--dry-run` only reads, so processed/successful/failed are zero; the
candidate count shows the work to be done. The exit code is 1 if a retry leaves a day with an error
record, 2 for invalid input, and 0 for success or a read-only run. On a database error that day's
previous error record is kept and the following days are still tried. Raw, manual and history
records do not change.

## Webhook and manual write limits

- The POST bodies of creating a manual measurement or workout, of flagging or unflagging a
  measurement and of the job starts are limited by `MANUAL_WRITE_MAX_BODY_BYTES` (default 4096 bytes, 1024–65536).
  Even when the header is absent or understated, the real bytes are counted before JSON is parsed;
  exceeding the limit returns `413`, a malformed or multiple `Content-Length` returns `400`.
- The webhook keeps its existing `GOOGLE_HEALTH_WEBHOOK_MAX_BODY_BYTES` limit and the signed
  original bytes; the body of an unauthorized webhook is not read.
- There are three separate per-application budgets with a fixed 60-second window: manual writes
  and job starts (`MANUAL_WRITE_REQUESTS_PER_MINUTE=60`) and two webhook budgets, each with a capacity of
  `WEBHOOK_REQUESTS_PER_MINUTE=120` (each setting 1–10000). Requests whose `Authorization` value
  matches in a constant-time comparison (challenges included) spend the authorized budget; those
  that do not match and those reaching an unconfigured receiver spend the unauthorized budget. The
  authorized budget is spent after this comparison, before the body is read and the signature
  verified; an unauthorized flood cannot push Google's deliveries down to `429`. Client address,
  UUID and proxy headers do not change the budget. Job starts (`POST /sync/all`,
  `POST /sync/{data_type}`, `POST /backfill/start`) spend the manual-write budget before their
  body is read. GET, chat, health checks and static files do not consume these budgets.
- A full budget returns `429` and a positive `Retry-After` in seconds without reading the body.
  A rate rejection writes no persistent diagnostics and does not advance the last verified
  delivery. The counters live only in process memory and reset on restart; multiple workers are
  independent of each other. The rejection counts appear in `/api/webhooks/status` under
  `process_local.rate_limited`. Short bursts on either side of the window boundary are possible.

## Mark a manual entry as a test entry

Marking an entry: on the **Ölçümler** page, "Test olarak işaretle" on its row ("İşareti kaldır" clears
it), or on the host (loopback, with the UI token):

```sh
printf 'header = "Authorization: Bearer %s"\n' "$APP_UI_TOKEN" | curl --config - -sS -X POST -H 'X-HealthOS-Request: 1' \
  http://127.0.0.1:8000/api/dashboard/measurements/<id>/flag     # .../unflag clears it
```

`GET /api/dashboard/measurements` lists the ids with their `flags`. A flagged entry stays listed with a "Test kaydı" badge; the profile card, the 3D body and Umay's daily data use the entry before it.

## Rejected Google records

Rejected records are the ones Google returned with a value jsonb cannot hold; why they exist and how the migration behaves are in the [migration notes](MIGRATIONS.md#google-records-jsonb-cannot-hold--20261102_0023).

`/health` shows `degraded` and `rejected_google_records` while an unacknowledged rejected record
exists; `rejected_records` is the number of distinct unacknowledged records. Maintenance:

```sh
docker compose exec app healthos rejections                 # last 20 records, metadata only (JSON)
docker compose exec -T app healthos rejections --element 7 > kayit.json   # record number 7 itself
docker compose exec -T app healthos export-response <response_id> > page.json   # the response it came from, byte for byte
docker compose exec app healthos rejections --ack 7         # looked at up to and including 7
```

An acknowledgement is appended to the `raw_rejection_acks` table (also append-only), cannot be
undone and only moves forward: a lower number writes nothing. After an acknowledgement, if the same
record (same data type and `element_sha256`) is rejected again, health stays green; when a new record
is rejected it becomes `degraded` again. An acknowledgement neither removes records from the archive
nor adds them to it: a rejected record does not enter `raw_health_data`, and the dashboard and Umay
do not see it. To recover a record, get its source with `export-response`; how the value is to be
represented (e.g. a non-jsonb column) is a separate maintainer decision.
