# HealthOS reference — Sources

Part of the [technical reference](../REFERENCE.md).

## Sources

`HEALTHOS_SOURCES` selects which sources run. It is read once at startup; `active_sources` in
`/health` shows the result. The template in `.env.example` sets `none`.

| Value | What it does in this tree | What it needs | Availability |
|---|---|---|---|
| `none` | The archive, dashboard and manual entries work. Source-specific routes and jobs stay disabled. Google CLI commands exit 1, and Garmin CLI and Apple archive commands exit 2. | `POSTGRES_PASSWORD`, `POSTGRES_APP_PASSWORD`, `APP_UI_TOKEN` | Everyone |
| `garmin` | Pulls the owner's Garmin Connect account every two hours into its own raw tables, normalizes into the shared tables; the dashboard shows it | A Personal API key in a file, readable by the app ([quickstart](../../README.md#3-connect-garmin), [reference](garmin.md#garmin-connect-personal-api)) | You create the key yourself on [Garmin's Personal API page](https://developer.garmin.com/gc-developer-program/personal/personal-api) |
| `google` | OAuth, sync, reconciliation and webhooks against Google Health API v4 | An eligible Google Cloud project, an OAuth client, the Google values in `.env` | You can create a new Google Cloud project for the Google Health API. Google Health scopes are restricted and require Google's review. HealthOS has not tested whether Google accepts a new project. |
| `apple` | Enables Apple Health file import from My devices, the private API or the CLI. Phone delivery can be enabled separately. | A Health app ZIP or XML export for file import. See the [phone receiver](apple.md#phone-receiver) for phone delivery. | Anyone with an Apple Health export or a configured sender. [Apple Health](apple.md#apple-health) |

Sources combine, for example `HEALTHOS_SOURCES=garmin,google`. In production the app refuses to
start when a selected source is missing what it needs, and logs
`unsafe or missing production configuration: <names>`.

## Sample data (Örnek veri)

Without a Garmin or Google account you can still see what HealthOS shows: load about 90 days of
synthetic data for an invented person (steps, heart rate every ten minutes, sleep, resting heart
rate, HRV, SpO₂, weight and workouts). Nothing is read from an account or the network.

- **From the interface:** on an empty installation with no working source, the empty overview and
  Sistem › Bağlantı offer **Örnek veriyle dene** (*Try with sample data*). While the dashboard shows
  it, a banner on every page says so and has **Örnek veriyi kaldır** (*Remove sample data*).
- **From the command line:** `healthos demo` loads it (`--timezone Europe/Istanbul` fills that time
  zone's calendar days; the default is UTC) and `healthos demo --remove` deletes it again. The
  interface uses `POST` and `DELETE /api/demo` (with `X-HealthOS-Request: 1`); `GET /api/demo` says
  whether it is loaded.

It is labelled everywhere it appears: its own source code `DEMO` ("Örnek veri" / "Sample data"),
record keys starting `demo:`, and the device name "HealthOS sample data (synthetic)". It is written
to the shared normalized tables only, never to the raw archive, because no source returned it.
Loading is refused (exit 1, HTTP 409) when a Google or Garmin raw record exists or any sample
data table already holds a non-sample measurement, including an Apple projection. Manual entries
are left alone. Removing deletes exactly the rows marked
as sample data in both ways and refuses, deleting nothing, if any row carries only one of the two
marks. The same seed and day always give the same values, so loading again only adds the days that
are missing.


Umay's bounded inventory and records label every sample group and item as synthetic. Transfer
receipts identify the invented person and keep sample dates, source time zones and metadata
counts apart from the owner's: the owner's time zones list only owner records, and the owner's
metadata count is the handoff total minus the sample share.
