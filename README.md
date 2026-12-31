<div align="center">

<img src="docs/media/healthos-banner.jpg" alt="HealthOS — Your health, in your hands. A felt yurt on the steppe at sunset, with an eagle gliding above it." width="100%" />

<p><strong>A self-hosted, read-only archive of your own health data, with a calm dashboard on top.</strong></p>

[![CI](https://github.com/M3rgen/HealthOS/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/M3rgen/HealthOS/actions/workflows/ci.yml)
[![MIT License](https://img.shields.io/badge/license-MIT-d0ae70)](LICENSE)

[What it does](#what-it-does) · [Get started](#get-started) · [Install guide](docs/INSTALL.md) · [Privacy](#privacy-and-scope) · [Documentation](#documentation) · [Changelog](CHANGELOG.md)

</div>

> **Türkçe kurulum:** Kurulum sihirbazı Türkçe de konuşur. Adım adım Türkçe rehber: [docs/INSTALL.tr.md](docs/INSTALL.tr.md).

HealthOS copies your health and fitness records from your wearables' services into a PostgreSQL database you operate. It keeps source records before anything is normalized and shows daily movement, sleep, heart rate, HRV and oxygen saturation in a single-screen dashboard. It is built for one person keeping their own records on their own hardware: not a hosted or multi-user service, and not a medical device. The archive and dashboard need no AI subscription; an optional companion, **Umay**, can help you read the archive through a separate Codex conversation.

![HealthOS desktop dashboard with profile, data connection, daily cards and the last seven days, all synthetic](docs/media/dashboard-desktop.png)

![Step history dialog with a 30-day bar chart, daily values and pagination](docs/media/metric-history.png)

<sub>Actual interface with synthetic data from the preview harness in <code>frontend/preview</code>; no personal health records. The body figure is a generic athlete. Umay, the theme gallery, the 60-day view, the phone layout and more: <a href="docs/SCREENSHOTS.md">Screenshots</a>.</sub>

## What it does

- **Daily overview:** steps, sleep, resting heart rate, HRV and SpO₂ on one screen, with hourly charts where records exist and weekly and monthly history.
- **Body figure:** a 3D athlete whose head, chest and feet open the sleep, resting heart rate and step trends, and a [60-day view](docs/SCREENSHOTS.md#desktop) of height, weight, body fat and muscle. It is a representation, not a measurement of the body.
- **Themes:** HealthOS installs with one look, Nile. More can be installed from the plugin store (**System › Plugins › Themes**) or [from a file](docs/reference/cli.md#theme-commands) and tried on the page before applying one; the choice follows you across devices.
- **Raw-first archive:** source records and verbatim Google and Garmin responses are kept before normalization; record versions are preserved, never overwritten. Missing measurements stay missing; they never become zero.
- **Export and backup** are available as a CSV of up to 31 days of daily dashboard summaries, a byte-for-byte export of one stored Google response with `healthos export-response`, a [full-period archive package with offline verification](docs/reference/export.md), and an encrypted PostgreSQL database backup.
- **Reliable archiving:** resumable backfills, overlapping incremental sync, signed webhooks, daily reconciliation and a coverage report per data type and day.
- **Manual entries:** body measurements and workouts next to the archived source records, on one workout timeline.
- **Local operations:** encrypted backups, integrity checks, sync status and bounded automatic recovery.
- **Optional Umay chat:** read-only archive tools and a per-turn receipt of what was sent to the model.

The dashboard defaults to Turkish and can switch to English at **Sistem › Görünüm › Dil**. The login page is available in Turkish and English. Umay's voice and some CLI messages stay Turkish. Documentation is in English, with Turkish guides in `*.tr.md` files.

## What you can connect

Every source is optional, and several can run side by side (`HEALTHOS_SOURCES`; see [Sources](docs/reference/sources.md#sources)).

| Source | Status |
| --- | --- |
| **Garmin Connect** (Personal API) | **Start here.** You create the key yourself on [Garmin's Personal API page](https://developer.garmin.com/gc-developer-program/personal/personal-api); steps, sleep, resting heart rate, HRV, SpO₂ and workouts are pulled every two hours. |
| **Google Health API v4** (Fitbit, Pixel Watch) | You can create a new Google Cloud project for the Google Health API. Google Health scopes are restricted and require Google's review. HealthOS has not tested whether Google accepts a new project. The Fitbit Web API shutdown does not affect it ([details](docs/reference/overview.md)). |
| **Apple Health** (Apple Watch, iPhone) | Built-in file import for Health app exports. The archive keeps supported records from the main XML and does not retain the original export file or other ZIP members. No Apple account connection is required. [Apple Health reference](docs/reference/apple.md#apple-health) |
| **None** (the default) | An empty dashboard, manual entries, or 90 days of synthetic sample data (**Try with sample data**, or `healthos demo`). |

## Get started

The guided installer checks Docker, writes `.env` with fresh secrets, configures your data sources, schedules encrypted backups and autostart, and starts the stack; it asks in English or Turkish. **The default target is a Linux server**; it also covers Raspberry Pi, NAS, macOS, Windows and cloud VPS ([platforms](docs/INSTALL.md#platforms)).

**Linux, Raspberry Pi, VPS, macOS:**

```sh
curl -fsSL https://raw.githubusercontent.com/M3rgen/HealthOS/v0.3.1.1/install.sh | bash
```

**Windows 10/11** (PowerShell):

```powershell
irm https://raw.githubusercontent.com/M3rgen/HealthOS/v0.3.1.1/install.ps1 | iex
```

These commands target the installer at tag `v0.3.1.1`. Use the scripts in your checkout while developing the next release. When it finishes, open **[localhost:8000](http://localhost:8000)** and enter the access token it printed (on a server, through an SSH tunnel). Re-running it is safe: it backs up `.env` first and never replaces a secret, removes a volume or deletes a backup. Reading the script first with `--dry-run`, the development version, every option and per-platform details are in the [installation guide](docs/INSTALL.md); a coding agent can also install it for you by following [AI_INSTALL.md](https://raw.githubusercontent.com/M3rgen/HealthOS/v0.3.1.1/docs/AI_INSTALL.md).

For a verified installation, download the bootstrap to a file and compare its SHA-256
digest with the value in the chosen release notes. If it matches, run it with
`--expect-commit` or `-ExpectCommit` and the full commit ID from the same release.
Starting with the first signed release, also use `--verify-tag` or `-VerifyTag`.
Compare the signing key fingerprint `SHA256:wEgjtMg5onQ6RkklVwjmfLlY8UzMiRA9B2P+1jmbLrQ`
with the release notes outside the checkout.
[Verified installation steps](docs/INSTALL.md#quick-start)

### Manual setup

The installer automates the steps below; you can also do them by hand. Requirements for other setups are in [Setup](docs/reference/setup.md#requirements), and a production server behind an SSH tunnel is covered in [Deployment](docs/DEPLOYMENT.md).

### 1. Clone and configure

```sh
git clone --branch v0.3.1.1 https://github.com/M3rgen/HealthOS.git
cd HealthOS
make env
install -d -m 755 backup-status
```

`make env` writes a mode-600 `.env` with three generated secrets (`POSTGRES_PASSWORD`, `POSTGRES_APP_PASSWORD`, `APP_UI_TOKEN`) and refuses to replace an existing file. To configure by hand instead, run `cp .env.example .env && chmod 600 .env` and follow [Docker setup](docs/reference/setup.md#docker-setup). Create `backup-status` before starting Compose so the host user owns it instead of Docker. The template selects no source (`HEALTHOS_SOURCES=none`).

### 2. Start HealthOS

```sh
docker compose up -d --build
docker compose ps
```

Open **[healthos.localhost:8000](http://healthos.localhost:8000)** and enter your `APP_UI_TOKEN`. The first build takes a few minutes. You get an empty archive, the dashboard and manual entries; the app refuses to start only when a source you selected is missing what it needs. Updating an existing installation: follow the [runbook](docs/RUNBOOK.md#existing-installations-migrate-before-updating) first.

### 3. Connect Garmin

No approval process is involved. Create a key on [Garmin's Personal API page](https://developer.garmin.com/gc-developer-program/personal/personal-api) (Garmin shows it once), save it to a file, and install it for the container's user (UID 10001), readable by that user alone:

```sh
sudo install -d -m 700 -o 10001 -g 10001 /opt/healthos/secrets
sudo install -m 400 -o 10001 -g 10001 <downloaded-key-file> /opt/healthos/secrets/garmin-personal-api-key
sudo setpriv --reuid=10001 --regid=10001 --clear-groups test -r /opt/healthos/secrets/garmin-personal-api-key && echo ok
```

Add to `.env` (Compose reads `COMPOSE_FILE` from it, so no tracked file changes):

```dotenv
COMPOSE_FILE=docker-compose.yml:docker-compose.garmin.yml
HEALTHOS_SOURCES=garmin
GARMIN_API_KEY_HOST_FILE=/opt/healthos/secrets/garmin-personal-api-key
```

Apply it, check the key (this makes no request to Garmin), then pull your first data and as much history as you want:

```sh
docker compose up -d --force-recreate
docker compose run --rm app healthos garmin-status   # "enabled": true, "key_file_present": true
docker compose exec app healthos garmin-pull
docker compose exec app healthos garmin-backfill --since 2026-01-01 --dry-run   # counts requests; drop --dry-run to fetch
```

From then on `garmin-pull` runs every two hours. Errors, key renewal and every setting: [Garmin reference](docs/reference/garmin.md#garmin-connect-personal-api).

### 4. Connect Google Health

Sync requires Google Health API access. You need a **Web application** OAuth client whose redirect URI matches `GOOGLE_REDIRECT_URI` exactly (default `http://healthos.localhost:8000/auth/google/callback`), the client values and a `GOOGLE_TOKEN_ENCRYPTION_KEY` in `.env`, and `google` in `HEALTHOS_SOURCES`; production mode also requires the webhook values. The steps, a first run before webhooks are set up and importing history are in [Google Health with Docker](docs/reference/setup.md#google-health-with-docker).

### 5. Import Apple Health

Set `HEALTHOS_SOURCES=apple` or add `apple` to your existing source list in `.env`, then recreate
the app container. Export your data from the Health app. Import the ZIP or its main XML in
**System › My devices** (**Sistem › Cihazlarım**) or run `healthos apple-import PATH`.
The import covers records such as steps, heart rate and sleep, plus workouts and activity
summaries. Sleep stages from the same source and channel form one session across gaps
shorter than one hour. Each session counts on the local day it ends.
[Apple Health reference](docs/reference/apple.md#apple-health)

Optional phone delivery is off by default. The installer can prepare it with
`--apple-receiver yes` or `-AppleReceiver yes`. Apple must be selected, the receiver must be
enabled, and the app needs the exact HTTPS URL and its dedicated token file. Configure the
public ingress separately. [Apple phone receiver](docs/reference/apple.md#phone-receiver)

## Optional: Umay

Umay is a calm, mythology-inspired companion for exploring your health history. It requests the summaries or original records it needs to answer; its tools cannot modify the archive, and it does not diagnose or suggest medication or doses. It runs through a Codex bridge on the Docker host (`scripts/start_codex_bridge.py`; the installer can run it as a service with `--umay yes`) and needs **Codex CLI 0.161.0 exactly** and a ChatGPT login ([bridge setup](docs/DEPLOYMENT.md#9-optional-the-umay-bridge)).

**What leaves your machine:** when you use Umay, your questions (with your time zone) and the results of the `health_archive` tool are sent to OpenAI, in bounded slices; every turn shows a transfer receipt of what was handed to the bridge ([transfer receipts](docs/UMAY_TRANSFER.md), [Privacy](docs/PRIVACY.md#umay-and-openai)). The database itself, whole tables, OAuth tokens, secrets and backups are never sent. The core archive works without this feature.

## Privacy and scope

> [!WARNING]
> **Not a medical device.** HealthOS is not intended for diagnosis or treatment. HRV and SpO₂ values are estimates made by your devices, not clinical measurements; Umay's readings are informational.

- **Personal and single-user.** One access token, no accounts, no hosted database and no application telemetry.
- **Read-only towards Google and Garmin.** Only read access is requested; nothing is written back.
- **Raw data is preserved.** Corrections, test-entry flags and identity decisions are recorded alongside the data instead of overwriting it.
- **Nothing listens publicly.** The application binds to `127.0.0.1` behind `APP_UI_TOKEN`; a public deployment exposes only the webhook route, with request-size and rate limits.
- **Secrets stay local.** OAuth refresh tokens are encrypted in PostgreSQL; the Garmin key stays in a file.
- **Backups are encrypted and kept forever**, and they run daily once scheduled: the guided installer does it on every platform (`--backups yes`, the default in full mode; [backups per platform](docs/INSTALL.md#backups)), by hand it is the systemd timer ([deployment step 8](docs/DEPLOYMENT.md#8-encrypted-backups)); `docker compose up` alone takes none. **Keep a copy of the backup key off the host: if it is lost, every backup is unreadable.**

Details, including a GDPR/KVKK note, are in [Privacy](docs/PRIVACY.md) ([Türkçe](docs/PRIVACY.tr.md)).

## Documentation

| Guide | Use it for |
| --- | --- |
| [Installation](docs/INSTALL.md) | The installer and its options, every platform, data sources, backups per OS, updating, uninstalling without losing data, troubleshooting ([Türkçe](docs/INSTALL.tr.md), [with an AI agent](docs/AI_INSTALL.md)). |
| [Technical reference](docs/REFERENCE.md) | Sources, data types, scopes, configuration, APIs, record identity, archiving, backups and troubleshooting. |
| [Deployment](docs/DEPLOYMENT.md) | Installing on a Debian server: Compose, SSH-tunnel access, webhook tunnel, backups, Umay bridge. Also: [Cloudflare Tunnel](docs/CLOUDFLARE_TUNNEL.md), [image updates](docs/IMAGE_UPDATES.md), [Windows notes](docs/legacy/WINDOWS.md). |
| [Runbook](docs/RUNBOOK.md) | Updates, key rotation, restore drills, record-identity decisions and diagnosing a quiet webhook. |
| [Migration notes](docs/MIGRATIONS.md) | What each schema migration since `20261020_0010` changed, its locks and rollback; refused downgrades. |
| [Development](docs/DEVELOPMENT.md) | Native setup, validation and CI gates, releases and repository map. |
| [Architecture](docs/ARCHITECTURE.md) | Layers and import rules, data flow, and the reasons behind the raw tables and the identity layer. |
| [Privacy](docs/PRIVACY.md) | Medical scope, where the data lives, exactly what Umay sends to OpenAI, GDPR/KVKK. |
| [Umay](docs/UMAY_INTERPRETATION.md) | Umay's interpretation tools and budgets; what each turn sends is in [transfer receipts](docs/UMAY_TRANSFER.md). |
| [Screenshots](docs/SCREENSHOTS.md) | Every view captured with synthetic data, desktop and phone. |
| [Performance budget](docs/PERFORMANCE_BUDGET.md) | Initial JS/CSS size ceilings enforced after `vite build`. |

## Contributing

Contributions are welcome. Keep changes focused, use synthetic examples only and run the validation described in [CONTRIBUTING.md](CONTRIBUTING.md) and [Development](docs/DEVELOPMENT.md#validation). Never include real health records, tokens or `.env` contents in issues, pull requests or fixtures.

## Project status and license

**Latest published release: [v0.3.1.1](https://github.com/M3rgen/HealthOS/releases/tag/v0.3.1.1).** See the [changelog](CHANGELOG.md) for what changed, the [runbook](docs/RUNBOOK.md#upgrade-to-0063-with-services-stopped) for the upgrade from v0.3.0 (stop the services for its migration) and the [runbook](docs/RUNBOOK.md#upgrade-from-v022) for upgrades from v0.2.2.

Project code and assets are available under the [MIT License](LICENSE). The generic body figure, a male athlete, was made for HealthOS with AI image generation and Blender scripts and is covered by the same licence ([note](frontend/public/models/LICENSE.md), [provenance](frontend/public/models/PROVENANCE.md)). HealthOS is an independent project and is not affiliated with Apple, Google, Fitbit, Garmin or OpenAI.
