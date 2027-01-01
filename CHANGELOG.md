# Changelog

All notable changes to HealthOS are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Releases before 0.2.1 were not recorded
in this file when they were made; the 0.2 entry was written afterwards from the project history.

> **Version numbers were reset once.** From October 3, 2026 the project's early snapshots were
> labelled 0.5.0. On October 23, 2026 the numbering was restarted at 0.2 and 0.5.0 was retired.
> There is no 0.4 or 0.5 release: 0.2 is newer than every snapshot labelled 0.5.0, and the
> releases since are 0.2.1, 0.2.2 and so on up to 0.2.5, followed by 0.3.0 and 0.3.1.

## [0.3.1.1] - 2027-01-02

A new body figure on the overview that opens the trends, a 60-day change view, and themes. The
default look changes for everyone; the previous one can be installed as a theme.

New:

- Themes. HealthOS comes with one, **Nile** (`nil`, deep green and water blue); others are installed.
  The project's own are in the repository's `themes/` folder: **Twilight**
  (`alacakaranlik`), **Cobalt** (`kobalt`), **Phosphor** (`fosfor`), **Print** (`baski`, a light
  theme), **Amber** (`kehribar`, the look HealthOS had until now) and **Track** (`pist`, motorsport
  instruments). A theme covers the whole interface and the figure. Every theme but the
  default is one stylesheet, loaded only when chosen and in place before the first paint.
- A Themes tab in the plugin store (System › Plugins › Themes) lists the themes the registry offers
  and installs, updates and removes them. A theme runs no code and needs no restart. Installing one
  does not apply it; removing the chosen one there returns every device to Nile.
- A theme gallery in the Appearance dialog, opened with **Themes** in the top bar or System ›
  Appearance › Customise, with Nile and the installed themes. A theme is tried on the page first,
  with a bar to step to the previous or
  next one, apply it or go back; nothing is saved until it is applied, and applying needs the server.
- The choice is shared between devices: the appearance selection (`/api/settings/appearance`)
  accepts an optional `theme`, and the browser keeps it in its offline copy. While a stored theme is
  not installed the page shows Nile, and the logo, Umay and background choices are not affected.
- The server can install themes: `/api/themes` lists them, serves their sheets from HealthOS's own
  address and reads the list of downloadable ones beside the plugin index, and `healthos theme add`
  installs them from a file. `healthos theme list` and `healthos theme remove` are the way out of a
  theme that makes the page unusable. Asking for the list, installing and removing on the page need a
  configured login, as for plugins. Every theme has to pass numbered checks, which
  `docs/plugins/THEMES.md` explains to theme authors. One of them keeps the default theme's name: a
  name that starts with the word Nil or Nile ("Nil 2") or has "varsayılan" or "default" in a word is
  refused, also in the look-alike letters listed there.
- Whatever the theme, the plugin manager, Umay's request for an approval and the expired-login notice
  show the default look, and the warnings about a missing login, sample data, what Umay sends to OpenAI
  and errors keep fixed colours. Opening HealthOS with `/?theme=nil` leaves the stored theme out.
- The figure on the overview's profile panel is now the Atlas athlete, an unlit textured figure. It
  breathes, and about every 15 seconds stripes cover and uncover it; the transition waits while you
  read data or have a dialog open. It rests when the page is hidden or not focused, and stands still
  under reduced motion or with the setting off. The model
  (`frontend/public/models/atlas-male.<hash>.glb`, 1.39 MB) is served by HealthOS itself
  ([licence](frontend/public/models/LICENSE.md), [provenance](frontend/public/models/PROVENANCE.md)).
- The figure leads into the data. The head stands for sleep, the chest for the resting heart rate
  and the feet for steps: a metric card under the pointer or keyboard focus lights its region, and
  choosing a region (mouse, touch or keyboard) opens that metric's trend on the overview, over 7, 14
  or 30 days with the previous period. While the days of the step trend are inspected, the light on
  the shoes follows them. The card lies over the connection panel (over the history on small
  screens) until it is closed.
- A 60-day change view: "Change" under the figure enlarges the athlete, and a slider, play and the
  arrow keys walk through the 61 days up to the shown one, with a dot on every day that has a
  record. Height, weight, body fat and muscle each show their value, the change since the first day,
  and what the value is: recorded that day, the last record with its date, or an estimate marked ≈.
  Estimates are made in the browser, only in this view, only between two records at most 30 days
  apart; they never reach the profile panel, exports or Umay. An open view renews its records
  whenever the page does.
- The profile panel's note under each value says where it comes from (Manual, Device or Sample) and
  whether it was recorded on the shown day or is an older record carried forward with its date.
- The numbers on the steps, sleep and resting heart rate cards roll to a new value in about half a
  second instead of jumping. A first, missing or unchanged value does not move, and nothing moves
  under reduced motion. The dashboard's Content-Security-Policy names the one stylesheet this needs
  by its hash (`style-src-elem`).
- `GET /api/dashboard/body`: every counted height, weight, body fat and muscle record of up to 366
  civil days with the newest one before them, chosen by the profile's own rules. Each
  `GET /api/dashboard` profile value has an `origin` (`manual`, `device`, `sample`).

Changed:

- Nile is the default look, also for existing installations. To keep the previous dark grey and
  amber look, install the theme **Amber** and apply it once: from the plugin store, or from a file
  built from the repository's `themes/` folder ([commands](docs/plugins/THEMES.md#the-projects-own-themes)).
  The login page always shows Nile.
- "Reset all to default" in the Appearance dialog also returns the theme to Nile, with the logo, Umay
  and background. On short screens the dialog now scrolls as a whole, so its choices no longer
  shrink to a few pixels.
- The installers' closing summary says that HealthOS installs with the default theme, Nile, and that
  more themes are in the plugin store (System › Plugins › Themes).
- The figure's build is relative to your newest record. Today's figure is always the neutral
  athlete; on an earlier day height, weight, body fat and muscle change it slightly, within fixed
  limits (waist 21 %, pelvis 14 %, shoulders 9 %, height 3.2 %). The previous figure followed each
  day's values, today's included, in absolute terms. The newest record that counts is asked for again
  whenever an earlier day is refreshed, so a measurement saved or flagged as a test meanwhile counts
  at once. A missing value changes nothing. The figure is a representation, not a measurement of the
  body.
- Only a male athlete is included for now. A profile set to female, which had its own figure before,
  shows a plain silhouette and a line saying that there is no figure for this profile yet, until a
  female athlete is added. A profile that is not set still shows the male figure.
- The display setting "Rotate the body model automatically" is now "Figure animation". It is on when
  it was never set, and an earlier choice is kept: if you had switched the rotation off, the new
  figure stands still.

- When Google delivers a weight, height or body fat of several sources for the same instant, the
  profile and the body series show the one the `health` source precedence puts first (Fitbit by
  default). Until now the record name or the database's row order decided, so a shown value can
  change.
- The profile reads only the newest body measurements instead of the whole weight history.
- Migration `20261227_0066_weight_provider` adds an index on weight by provider and time. It waits at
  most two seconds for the table and otherwise fails with nothing changed; run it again
  ([details](docs/MIGRATIONS.md#weight-ranges-by-provider--20261227_0066_weight_provider)).
- `healthos verify` reads the archive in fewer passes: the duplicate-record check tests each row
  once, the sightings of superseded records are joined instead of looked up twice per link, and the
  aliases and both ends of every link are compared against one pass over the raw table. On a
  synthetic archive of 0.8 million records it takes 90 seconds instead of 164, with the same
  findings. It also reports a lost primary or foreign key of `raw_health_data_seen`.
- The recovery drill and the restore onto a new machine run `ANALYZE` right after the restore, and
  again after a migration, so `healthos verify` no longer starts without planner statistics; on the
  same synthetic archive that alone was 371 seconds against 164. A failure of this step is recorded
  as `analyze_failed`.
- The exclusion counts of `/api/sync/coverage` classify each record once. The counts are the same;
  on a large archive a week from the past answers in about a quarter of the time when nothing is
  cached.
- The plugin test kit requires HealthOS 0.3.1.1 or later (`healthos>=0.3.1.1,<0.4`); it asked for
  0.3.0.1 before.

Removed:

- The pose picker; the figure has one stance.
- The previous male and female figure models and their skin detail textures.

Fixed:

- The recovery drill and the restore onto a new machine no longer stop every long step after one
  hour. The limits grow with the size of the database and can be raised with `--time-limit-factor`,
  and a step that reaches its limit is named with it. A container that Docker creates too late is found and removed, a failed
  `healthos verify` shows its counts and the names of its errors, and the spool defaults to
  `/var/tmp` instead of a memory-backed `/tmp`
  ([runbook](docs/RUNBOOK.md#size-time-and-the-spool-directory)).
- On a phone with a very large browser font, a notice takes its height from the history instead of
  leaving the profile and the other cards no room.
- Changing the time zone or the figure animation before the server's first answer no longer
  overwrites the other display setting stored there.
- The keyboard focus ring of the skip link, an opened source toggle and the chosen answer in the sex
  menu can be seen; it had the colour of its background.
- `healthos verify`, and with it the recovery drill, no longer fails on an archive that holds Garmin
  token exchanges stored before 8 November 2026. Migration `20261227_0064_token_placeholder` replaces
  the token in those rows with the placeholder later rows carry, keeps their digest and size, and
  lists each changed row in the new append-only table `archive_redactions`. It is the only time a
  stored body was replaced ([details](docs/MIGRATIONS.md#token-body-placeholder--20261227_0064_token_placeholder)).
  Migration `20261227_0065_token_rewrite` then rewrites the table, so the expired tokens are not left
  in the live database files either. Earlier backups still hold them, and WAL segments and freed
  disk blocks can until they are reused
  ([details](docs/MIGRATIONS.md#table-rewrite-after-the-placeholder--20261227_0065_token_rewrite)). Do not
  upgrade while a backup runs: the rewrite gives up when an older transaction is still open after ten
  seconds. PostgreSQL's own maintenance gets up to 30 minutes.
- The recovery drill and the restore onto a new machine name why the database restore, the release
  check, a role step or the migration failed and what a new attempt can expect. Only known causes
  are named; every other line of the step is counted, not shown.
- The recovery drill and the restore onto a new machine keep automatic vacuum off until their
  migrations end. Otherwise a backup from before 0063 can stop at a table lock that autovacuum holds
  on the freshly loaded archive, on every new attempt. The restored database has automatic vacuum
  afterwards; the setting is never written to its volume.
- A drill whose row counts run out of time records `counts_timeout` instead of `inventory_invalid`,
  which looked like a damaged backup.
- `--compare-live` gives a result on a database with more than one table; before, it never did on a
  real one. Its limit grows with the database (15 min + 1 min per GiB) and `--time-limit-factor`
  raises it. The drill records its result before the comparison starts, so stopping the count no
  longer turns a verified drill into a failed one. Without a result it names the cause, for example
  the time limit, a server identity it could not verify or a login that is not read-only. A note
  says when the server or database is not the one the backup was made from.
- The time limit of the nightly backup's inventory now grows with the database: 910 seconds plus 60
  for each GiB started, instead of a fixed 910 seconds that would have run out near 57 GiB. When a
  time limit costs a backup its inventory after the dump, the journal names it. Installed systemd
  units need no change.
- Stopping the nightly backup while it counts rows for the inventory no longer leaves, in rare cases,
  a process that never ends. The finished dump was not affected.
- The drill counts a repeated version and a merge event without its link under their names; it
  expected a number where `healthos verify` writes the raw row's id.
- The store's Themes tab keeps Update and Remove when the list of installed themes cannot be read.
- A failed refresh no longer takes away the pinned value beside the figure while the same day is
  shown, and keyboard focus is no longer lost when a value goes.
- Changing the portrait, background or logo in one tab no longer undoes what another tab chose.
- `healthos theme add -` no longer holds up installations from the page while it waits for its
  input, a theme can be removed on a full disk, and the log says why the theme storage cannot be
  used.

## [0.3.1] - 2026-12-17

Correct daily values, full-period export with offline verification, a restore drill and recovery
onto a new machine, a private context journal, and a narrower, keyed Umay transfer. Daily
selection and rebuilt days follow exact rules (migration `0063`; stop the services for it), the
archive can be written to a verifiable ZIP package, and Umay receives keyed evidence instead of
stored digests. Everything here was merged after v0.3.0 was published; 0.3.0.1 was an unpublished
interim number and its changes are listed here. Upgrading from v0.3.0 runs migrations `0054` to
`0063`: follow the [runbook](docs/RUNBOOK.md#upgrade-to-0063-with-services-stopped).

- Fix daily selection for Google, Garmin and Apple. Negative readings and zero resting heart rate,
  HRV or SpO₂ no longer hide valid readings. Zero steps and measured zero sleep over a positive
  interval still count. Raw records stay unchanged.
- Rebuilt days use exact interval totals and consistent tie rules. Step counts, sleep duration,
  Apple HRV and oxygen averages, alternatives and completeness can change near rounding boundaries
  or when readings tie. Exactly three hours qualifies for automatic main sleep. Previously tied
  nights may show a different main session; a still-valid main sleep you chose stays in force.
- Cache daily results under new methods: canonical days `source-daily/14`, selected days
  `source-daily/15` (migration `20261213_0063_daily_validity`). Cached `source-daily/12` and
  `source-daily/13` rows stay in the database and are neither read nor converted; each day is built
  again on its first read. A Umay `baseline`, `analyze`, `relationship`, `sleep` or `intraday`
  cursor (other than a heart-rate-only `intraday` one) issued before the upgrade returns
  `stale_cursor`. Upgrade note: stop the services and run this migration by hand
  ([runbook](docs/RUNBOOK.md#upgrade-to-0063-with-services-stopped)); nothing checks this
  automatically. If you keep exported packages, record the Git commit and app image that wrote
  them before updating. Writes and uncached reads wait while it runs. On the maintainer's
  development machine the whole upgrade from v0.3.0 (`0053` to `0063`, one transaction) took 0.7 to
  1.3 s on invented archives of one, three and six years and on one with 1.58 million step rows;
  slower disks were not measured. A refused upgrade changes nothing: from v0.3.0 the database stays
  at `0053`, from a build at `0062` it stays at `0062`.
- Known limitation: the Overview's baseline comparison for a day with data is slower than in the
  development tree just before this change (v0.3.0 itself was not measured). On the maintainer's
  development machine, with invented archives of one, three and six years, its first read took 11
  to 16 s (before: 6 to 9 s) and a repeated read 4.4 to 5.7 s (before: about 0.65 s); on an archive
  with 1.58 million step rows 44 to 48 s and 16 to 17 s (before: 21 to 23 s and 1.6 s). Slower disks
  were not measured. An optimisation is planned.
- Known limitation: Umay's daily reads (`read_health`) are much slower than before this change when a
  question covers many days. On the maintainer's development machine, with other work running (so
  these are upper bounds), a 366-day read of a three-year invented archive took 286 s first and
  201 s repeated (before: 114 s and 2.3 s); on an archive with about 1,440 step rows a day a 90-day
  read took 483 s and 471 s (before: 33 s and 3.1 s). The chat gives up after 600 s without a
  message during a turn, and such a read sends none, so on a slower machine with dense data a
  question over a long period can fail. Ask about shorter periods. An optimisation is planned.
- Restore and recovery read a quoted `.env` value in linear time and one way only. A crafted line
  of repeated backslashes could stall them, and a value whose last quote is escaped, which Compose
  continues on the next line, was accepted; it is refused now (CodeQL `py/redos`).
- The installers say more on an existing installation. A failed `docker compose up` names
  `docker compose logs migrate` (the migration runs before the app) and then the app's log. A
  checkout whose version differs from the installer's is built as it is and its code is not
  changed; an older one is told how to move to the installer's tag, a newer one not to check out
  an older release. On Linux a Umay bridge that was already running is restarted when its unit
  changed; otherwise the installer prints the exact restart command. On Windows the warning after
  a failed bridge start names an older bridge still running as well as a missing `codex login`.
- Packages declare daily context `dashboard_selected_days/2` (`read_context.methods.daily` in
  `MANIFEST.json`; the ZIP `format_version` stays 1). A package written earlier by a development
  build (v0.3.0 had no package export), with daily context `/1`, keeps its integrity
  verification with the original digest; this version refuses to replay it before reserving any
  target. No version has a published restore command; how to
  keep a `/1` package recoverable is in the
  [export reference](docs/reference/export.md#packages-written-before-0063-daily-context-1).
- On PostgreSQL, refuse a write of a daily input in a transaction that is not READ COMMITTED
  (SQLSTATE `25000`, `derived day inputs are written under read committed only (this transaction:
  …)`); READ UNCOMMITTED, which PostgreSQL runs as READ COMMITTED, is accepted. Any other
  `default_transaction_isolation` for the app's login (from the server, the database or that
  login) makes ingestion, sync, imports and manual entries fail. For the owner login such a
  default from the server, the database or that login makes `migrate` refuse 0063; package
  loading, whose candidate is a new database, fails at the candidate's migration only under a
  default from the server or the owner login itself
  ([runbook](docs/RUNBOOK.md#writes-of-daily-inputs-need-read-committed)).
- `healthos verify` checks the civil-day index of Google daily summaries and the function that
  computes its keys, and reports a damaged function or missing, obsolete or extra keys as counts.
  The repair is operator SQL that HealthOS does not run
  ([runbook](docs/RUNBOOK.md#civil-day-index-of-google-daily-summaries)); run it after any
  known damage to that function, even when verification reports no index line.
- Known limitation: HealthOS does not notice every hand edit of its own derived tables. A civil-day
  index key moved to another date (reported by `healthos verify`), a revision counter set back, or
  a stored daily result replaced with one that is consistent with itself can leave a wrong day
  shown as current. Raw records are not affected, and ordinary use does not cause this; the
  [runbook](docs/RUNBOOK.md#civil-day-index-of-google-daily-summaries) has the repair.
- Known limitation: in a time zone whose clock goes back across local midnight (for example
  `America/Goose_Bay` in 2009), a single-day read misses the repeated hour of the earlier date,
  while a range of several days is right. Clock changes at 02:00 or 03:00 are not affected.
- Use the Google payload’s civil date in daily interpretation, coverage, correction history and
  package checks, including records with a distant or missing physical timestamp.
- Preserve the JSON type of oversized integers when grouping archive sources, and retain exact
  sleep measurements in timelines.
- Round Umay’s daily input size up to 64 KiB multiples and key sleep choice labels per
  installation. Local sizes and choices stay unchanged. Restart the Umay bridge after updating
  and obtain a fresh attestation for the matching front.
- Refuse location-omitting archive exports when a retained plugin output has position fields and no replay input.
- Refuse a Umay plugin tool result that echoes archive evidence its own call read: when a read
  tool's result holds a record id, stored-body digest, set digest or sleep session id that the
  host's health reads issued to that call (in any letter case, also inside a longer string),
  Umay receives the fixed refusal `plugin_result_evidence_refused` instead of the result, and the
  local log names only the tool. The plugin API and SDK are unchanged; a value the plugin
  transforms, or obtained outside the call, is not reliably detected and remains the plugin's
  responsibility.
- The plugin test kit applies the same evidence refusal, with the host's own rule: for the same
  issued evidence and an otherwise valid plain-JSON result within the 64 KiB budget,
  `PluginHost.read_tool` now returns the fixed `plugin_result_evidence_refused` reply that
  HealthOS sends Umay instead of the result. It returns the reply rather than raising, so the
  author's test must check what `read_tool` returns. Passing the kit does not guarantee that the
  installed host accepts the result: the worker's result codec has checks the kit does not run
  (for example, it refuses dictionary subclasses). Note for plugin authors: a test kit run that
  passed before can now fail where a read tool's result contains a record ID, digest, set digest
  or sleep session ID issued to its call; HealthOS already refuses such a result. Summarise the
  evidence instead (counts, dates, values, `complete` or the per-call `ref`). The kit and the
  HealthOS wheel must now be upgraded together: both can carry the same version string, so the
  kit checks at import that the host has the helpers it uses and otherwise stops with one fixed
  instruction. In the HealthOS checkout run
  `python -m pip install --force-reinstall . ./plugin_testkit`. The kit's dependency floor is now
  `healthos>=0.3.0.1`. The plugin API, manifests and tool schemas are unchanged.
- Refuse a configured extra data type in the FIT import namespace (`garmin-fit`, `garmin-fit-*`)
  in the settings, in every type set ingestion and the readers resolve, in `verify_configuration.py
  --env-file` and in `export-package` (which names the refusal instead of the generic failure).
  Upgrade note: an installation that configured such a name stops at start-up with that fixed
  message until it is removed; rows stored under it earlier stay untouched (owner decision).
  `healthos verify` counts the readable current rows stored under a name of this namespace
  without the structure FIT import writes (such a configuration is one possible cause; the count
  does not tell which), in read-only `note:` lines: one count each for `garmin-fit-file`,
  `garmin-fit-exercise` and `garmin-fit-heart-rate` and one combined count for every other
  reserved name, each only when not 0. The note holds only those names and counts; the exit code
  and verify's other output are unchanged.
- Send Umay's selection evidence keyed (P07/P08): in `daily` and the interpretation actions a
  Garmin or Apple contributor ID is the protected witness of its stored version, and every
  evidence digest and sleep session ID is an installation-keyed tag of the same length, so a
  recipient can tell same from different but cannot test a guessed account ID or file name
  against it. The interpretation cursor's snapshot is keyed too; a cursor issued earlier returns
  `stale_cursor` once. Tag substitution alone preserves field names, lengths and budget decisions.
  The dashboard, CSV export, plugin host and derived cache keep the plain values, and a local
  verifier matches the two. The privacy documents now also say that a plugin reader's or unknown
  device's source name reaches Umay in clear beside its `OTHER.` code, and that a plugin's
  provider name can be checked against its unkeyed provider code and is itself sent in clear
  beside a competing Apple value and in a plugin reader's device entry. A stream with several
  contributors sends its `record` as `evidence.` plus the keyed set tag. Member, record and session
  overlap values are matched against the known forms first, so a Google name equal to one is read
  as that form; any other Google name passes when it has 1 to 1,024 characters, no control
  characters and no whole-value shape HealthOS generates (in any letter case; a direct ID at or
  above 2^63 included). Any other value refuses the read with `evidence_form_unsupported`, a fixed
  `form_category` and a text saying the read ran but its result was not delivered; the local log
  records the field path (metric names as a placeholder), form class and action, never the value
  or its length. Before an upgrade, `healthos umay-readiness` counts, read-only,
  at one snapshot, the live Google record IDs whose form the selection cannot send, with the
  selection's own classifier (a row live when some reader of its type counts it), and every Garmin
  or Apple raw row whose ID is outside the signer's bound, even one no reader uses: exit 0 proves no selection read can be refused for an ID's form; for an ID
  marked "cannot be sent", a read that would include it is refused; an unreadable ID is unknown.
- Count a Google record whose digest differs as verified after respelling when a database respelling of
  its numbers reproduces the digest, as not reproducible only when it holds too many such numbers to try,
  and as a mismatch otherwise; say the database may have respelled the numbers.
- Document that `healthos import-versions` stores a dump payload as its decoded value, so digits
  a dump's number holds beyond that value are not kept; the stored body still matches its
  digest.
- Read every retained record digest's stored text one strict way before hashing it, never as
  numbers decoded to doubles: in `healthos verify` (Google records and earlier versions, Garmin,
  Apple and plugin records, adopted legacy evidence), legacy plugin replay and the package
  verifier at any body size, a body holding a number that only rounds to the writer's value, a
  repeated member, U+0000, an unpaired surrogate, `NaN` or invalid JSON is a mismatch, never
  respelled or "cannot be reproduced"; `healthos verify` tells two such errors apart from
  corruption, a pre-jsonb SQLite body holding U+0000 whose digest is intact ("unsupported
  historical text") and nesting past the reader's limit ("reader limit"). The package verifier
  and adopted evidence now accept a jsonb record whose `-0.0` or `1e+16` PostgreSQL respelled
  only when a bounded writer spelling reproduces its digest, serializing the body once, and count
  it apart; the restore drill reports its count as unknown when it detects a line of
  `healthos verify`'s output that is not one it prints.
- Print in the restore drill's and the cold recovery's output how many records `healthos verify` could
  not reproduce, when not 0.
- Add `healthos plugin umay-catalog`, which prints the exact Umay plugin tool catalog and its
  SHA-256 for the bridge, replacing the internal call the deployment guide described.
- Add the opt-in `docker-compose.plugin-registry.yml`, which mounts a local plugin registry
  read-only into the app and the migration helper; the configuration verifier checks it.
- Name a refused catalog refresh or review (`changed_release_history`, `lost_entry_history`,
  `lost_security_history`, `catalog_rollback`, `future_catalog`) with 409 instead of the generic
  400 `invalid_management_request`, and explain each in Turkish and English.
- Say in the plugin settings and the configuration reference that a plugin update needs the
  read-source bearer entered again before the source is approved again.
- Document that plugin routes and tools do not receive the installation's timezone (plugin API 1).
- Let an operator trust one private CA file for approved plugin read sources only, with
  `HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE` and the opt-in `docker-compose.read-source-ca.yml`, in
  addition to the system store. No other connection trusts it, `SSL_CERT_FILE` still cannot add
  trust, and a missing, writable, empty or non-CA file stops source reads instead of falling back.
- Assemble Umay's `devices` list from keyed inputs (fingerprints, FIT device names, shown fields
  only), so its grouping, names, ids, merges and order depend on no hidden value; a link to a
  form with no sighting is ignored. Without the installation's evidence key Umay gets no device
  list: `devices` refuses with `archive_record_unavailable` before reading anything; and it
  refuses with `device_chains_inconsistent` rather than name a device that joins two forms the
  owner decided are distinct, or that a cycle of live links across data types renames. The whole
  read is one database snapshot, fingerprints are keyed whole, shown fields are admitted only as
  nonblank strings, and FIT names are labelled by provenance or by their form.
- Key the source of each coverage stream Umay receives with the installation key and refuse
  Umay's `coverage`, and bounded Google pages, without it; the dashboard's coverage is unchanged.
  Only `devices` and `coverage` hide a Google or Health Connect source fingerprint: a whole
  unmarked record body and a full `daily` reply still carry the plain source.
- Refuse an owner decision (`healthos identity-decide`) only when it makes the devices worse,
  read across the live chains of all data types: when it joins into one device two sources the
  owner decided are distinct that were not joined before, or makes a chain live whose end
  already leads back to its start (a new cycle). A decision that only removes live chains, such
  as any `reject`, is never refused by this, so histories that already hold such a device stay
  readable and can be repaired (unless a chain's other source has no sighting in its data type,
  which `healthos verify` reports). A refused `distinct` says it was not saved and shows one path
  of chains, with their data types, that still joins the two sources.
- Send a Google or Health Connect device's `id` and `fingerprints` to Umay keyed too, since they
  hash the whole stored source description, members the reply does not show included; the
  dashboard keeps its ids.
- Let Umay read the track of an imported FIT file in the bounded archive protocol: a summary and
  unthinned pages of samples, laps and pause/resume events, by the file's keyed `file_id` or a
  FIT workout's evidence ID. The samples carry latitude and longitude, so workout routes go to
  OpenAI when Umay reads them; the receipt counts track rows and says when a location was sent.
- Send an imported FIT file under an installation-keyed `file_id` with no file SHA-256, and
  replace the device name of a FIT activity or heart-rate record with a keyed label on bounded
  pages, in unmarked `records` and in `devices`, so neither can confirm a guessed file or device
  serial; a FIT device's `id` and `fingerprints` in Umay's `devices` are keyed too. Without key
  material unmarked `records` leaves the name out and `devices` refuses.
- Add an opt-in private dashboard API for explaining the value, source and available evidence from a displayed day.
  Activate a day's number on a card or in the weekly or monthly table to see, in Turkish or English, why it shows
  that value: source and provider, the other sources and why they were not chosen, evidence and recorded corrections.
- Hovering, focusing or tapping a card's baseline mark shows its usual range in a small bubble; Escape, blur
  or a tap elsewhere closes it, and the card keeps its size.
- Prepare relevant quarantine ownership once per Umay archive read.
- When many quarantined cells match an Umay archive read, check ownership inside the database
  query instead of refusing the read. The same records remain eligible.
- Replace the stored digest in the evidence ID of filtered Garmin and Apple records and of every
  plugin record with an installation-keyed tag, and send private plugin kinds and channels as
  keyed codes, so omitted content cannot be tested against them.
- Report a keyed Umay evidence tag apart from the original-body check, so a Garmin or Apple
  version whose numbers PostgreSQL respelled (`-0.0`, `1e+16`) is not rejected.
- State in both privacy notes and the Umay guide that a read keeps a retained plugin body's
  integers exact and that proving retained bodies grows with the retained archive, whatever record
  a statement admits.
- Keep a retry button on an Umay turn whose transfer receipt view failed to load after the last frame.
- Disclose the unkeyed `OTHER.` source/provider code among the remaining public digests, and the
  database's place inside the installation's trust boundary.
- Refuse an Apple export record in Umay's archive pages when one reference path is longer than
  640 UTF-8 bytes, as already for more than 512 references.
- Keep sample time zones and metadata counts apart from the owner's in Umay transfer receipts.
- Filter Garmin account and activity owner fields from Umay's bounded archive transfers.
- Let Umay discover manual entries, clearly labelled sample data and permitted fields from persisted plugin records.
- Let Umay page through direct Garmin and Apple archive records, keeping Apple export file names local.
- Let Umay page through eligible Google and FIT records, discover undated FIT files, and read large JSON records in bounded chunks with transfer receipts.
- Apply quarantine and supersession consistently to Umay's bounded archive inventory, records, and continuations.
- Let Umay explicitly read qualified main and additional sleep intervals with their evidence and wake-day total.
- Name failed cold recovery and pinned handoff checks in Turkish and English.
- Recognize Apple and plugin archives as existing installations during legacy database role
  provisioning.
- Count Garmin and Apple record digests that cannot be reproduced after database number formatting.
- Verify retained Garmin, Apple and plugin archive evidence and count unavailable originals.

- Stage I adds full-period ZIP64 export, offline package verification and optional host-side age
  encryption. Standalone and offline verification check the retained evidence, reject missing or
  contradictory evidence, report whether the supplied manifest digest matched and return a
  distinct success code when no manifest digest is supplied. See the
  [bilingual export reference](docs/reference/export.md).

- Bind the personal baseline to the measurement the dashboard shows: the exact displayed field,
  with the source and provider shown, compared with that source's own history; legacy rows are
  preserved. Umay omits its statistics when the selected history is uncertain, reports when it
  cannot reproduce the dashboard winner or the winner is unavailable, and keeps unrelated
  metrics available when an input is refused.
- Add core daily winner evidence to Umay interpretation and allow source-checked baseline requests.
- Preserve eligible daily measurements and their evidence when a provider's metric exceeds
  the input budget.
- Added bounded daily selection evidence and separate core provider streams to Umay, backed by
  a cache keyed to the dashboard's source precedence and active archives.
- Label undivided Apple step totals as daily summaries and check the selected-day input budget
  for all archives before reading measurements, including excluded manual inputs.
- Bind post-restore actions to the verified recovery handoff and require quiescent paired plugin backups.

- Added new-machine recovery with a checked handoff of the restored database and helper credential.
- Added an isolated backup restore drill that verifies the encrypted inventory and reports
  unverified legacy restores and interruptions in health status.
- The recovery drill verifies the optional live server's certificate and hostname, accepts age
  identities and GPG passphrase files through Make, and resumes interrupted retained cleanup.
- The System page shows the last restore drill outcome and warns when the backup is over 48 hours old.

- Added a dashboard selection key. The dashboard CSV download requests per-metric source and
  provider columns with `provenance=1`. Use `evidence=1` to include archive evidence digests.
- Installed plugin GET routes can use one separately approved HTTPS read source. Approval uses
  the saved URL and installed release, and Compose has an opt-in inventory mount.
- Plugin read-source responses preserve a valid declared `charset` in `content-type`.
- SDK sleep reads can opt in to the dashboard's sleep role and main-selection provenance with
  `include_roles=True`. Opted-in metric receipts track corrections.
- Read-only Umay plugin tools can use selected health reads and an approved HTTPS source. Tool results go to OpenAI.
- Limit each Umay plugin tool call to one approved source request and recheck approval before handing its result to the bridge.
- Backups on bundled PostgreSQL can include an encrypted inventory from the dump's snapshot.
  Existing restore commands still accept standalone dumps.
- Documented plainly what Umay can send to OpenAI: it has no access limit on the archive (the
  maintainer's deliberate choice), the privacy page now lists what each archive action sends and
  where it stops, and it states how imported FIT files are treated.
- Added restore drill status and backup age warnings to the health and system status APIs.
- Stage I of full-period export classifies each database table and checks the catalogue against
  the model and migration inventories.
- Stage I of full-period export adds the internal v1 ZIP64 writer and archive integrity digests.
- Stage I of full-period export uses one read-only database snapshot and refuses matching
  credentials supplied by the running process.
- Full-period exports scan configured credentials across ordered chunks and supported encodings,
  include checks in disk estimates, and publish the manifest after the snapshot closes.
- Stage I of full-period export records daily source evidence and quarantine decisions, and can
  omit FIT files and track packages.
- GPS omissions declare retained positions and account for dependent rows. Package daily checks
  retain evidence across midnight clock rollbacks and mark unrepresentable days incomplete.
- GPS-omitting exports preserve webhook batches and count positions in their stored payloads.
- Stage I of full-period export records data-only plugin and sample replay inputs and versioned
  semantic proofs, including when derived snapshots are disabled.
- Full-period exports preserve stored rows when exact replay inputs are unavailable, preserve
  sample evidence IDs, and compare derived data with canonical semantic digests.
- Full-period exports refuse data containing a stored plugin read-source bearer.
- Stage I adds standalone offline verification of full-period ZIP packages and their retained
  source evidence.
- The export summary names settings with credentials under 12 bytes, which the scan skips.
  Database failures abort the export with the same error type across engines.
- The export catalogue limits Garmin token exchanges to receipt metadata and retains measurements
  without replay evidence, first-miss notes, webhook outcomes and reconciliation reports.
- The package writer enforces row exclusions and keeps historical device labels and other
  normalized fields when retained source records cannot reproduce them.
- Added a sleep session view API with start and end times, wake dates, and a documented rule
  that separates main and additional sleep. The correction API stores main-session choices
  and returns to automatic selection as append-only events without changing archive records.
  Sleep history lists those intervals and lets you change the main sleep or return to automatic selection.
- Corrected the Fitbit Web API support and shutdown dates. The source and setup guides, including
  the Turkish installation guide, now describe new Google Cloud projects, restricted scopes and
  Google's review. HealthOS has not tested new-project acceptance.
- Clarified which tag the README installer commands target and recorded in the plugin standard
  that plugin installation shipped in 0.3.0. Its example manifests (`docs/plugins/examples/`)
  still declare `0.4.0` as their exclusive upper compatibility bound, as an example only.
- Documented which FIT records and track data HealthOS reads and what the workout detail view
  displays. Removed the backend code-share estimate for the identity layer.
- Corrected the README to list both login languages, explain which Apple Health records the file
  import retains, and describe the 31-day CSV limit, CLI response export and database backup.
- Removed internal work labels from the appearance asset guides and source comments.
- Security: starting the Google connection no longer adopts an OAuth binding cookie the browser
  brings with it. The cookie is kept only when this process issued it for a still pending flow
  (two starts in one browser both finish); any other value, however well formed, is replaced, so
  a cookie planted from a sibling host cannot fix the binding (CodeQL `py/cookie-injection`).
- Dependencies: DOMPurify 3.5.0, marked 18.3.0, Vite 8.4.0, ESLint 10.16.0, FastAPI 0.165.0,
  Typer 0.29.3, uv 0.13.12 (image and CI), the rebuilt Python 3.12.16 base image, setup-uv 10.4.0,
  CodeQL Action 4.39.5 and sbom-action 0.24.4 (Dependabot #29–#35 and #37–#44, ported from GitHub).
- Dependencies: cross-spawn 7.1.2 in the frontend build tooling (it was 7.0.6, inside the range
  `npm audit` reports for GHSA-ghv9-86vm-4v8m, GHSA-m6qr-m48x-3xhh and GHSA-w3gc-668g-rf8f).
- The body figure can change its pose: relaxed stance (the new default; the A-pose is gone), flex,
  side profile, run and walk, picked from a small button beside the figure and kept in this browser.
  Poses ease in joint by joint (at once under reduced motion), the side profile stops the turn, and
  the figure stands on whichever foot is planted.
- Both figure models are rigged (31 joints, five poses, about 135 KB more per file); the figure
  asset budget rises from 2,680,000 to 2,960,000 bytes for them.
- The Apple import card now shows how many elements were skipped and how many archived records
  could not be turned into measurements for each file import. It also shows recent phone receiver
  receipts and deliveries waiting to be processed. Both read fields the status API already returns.
- Tests: a synthetic regression pack records how the dashboard, CSV export, history, Umay and the
  analytics views read six provider changes today (a correction, a duplicate, missing versus zero,
  a device rename, a switch of the winning source and a sleep across midnight).
- Umay's health tool answers and interpretation results now carry `provider_scope`: which
  providers' records they read and why the others were left out. The Umay transfer receipt
  shows it in Turkish and English, and `docs/reference/analytics.md` lists the providers each
  `analytics_*` view reads. Reading is unchanged.
- The dashboard API answers the personal baseline of the shown day
  (`GET /api/dashboard/baseline`) from the existing interpretation functions without Umay.
  It returns the p10–p90 band, percentile, support days and provider scope. Below the minimum
  support it reports the day counts instead of a band.
  The overview cards show it as a small range mark beside each card's number where the number
  leaves room (with the day's value marked once the day is complete), or the day counts while
  there is not enough data, with the full sentence in Turkish and English for
  screen readers, and the metric history dialog shows the method, the days it rests on and the
  providers read.
- On narrow, tall desktop windows (about 901 to 1340 px wide, 821 px tall or more) the sleep and
  heart numbers on the overview cards no longer make a card scroll sideways: the number keeps
  to the card's width, and the baseline mark stays beside the usual values.
- On a phone at a very large browser font, where the screen is at least 320 px but at most 10 root
  em wide (a 320 px phone at 200 %) and at least 10 root em tall, an error notice with a **Yeniden
  dene / Try again** button puts its words on their own row and the button below, so the button no
  longer squeezes or covers the words; the rest of the words scroll inside the notice. Its height
  cap is the side-by-side notice's, except that up to 14 root em of height it is raised to one
  whole line of words (96 px at 200 %), and Overview's cards then scroll below their whole tab
  row. Measured at 320 px and 200 % from 256 to 700 px tall in Turkish and English, the page does
  not scroll and every Overview and System control that was reachable before still is. Below 10
  root em of height (320x256 to 320x304 at 200 %), at smaller fonts and on wider screens the notice
  keeps its side-by-side layout.
- Apple file imports append the SHA-256 digest, ZIP member list and skipped-member counts
  to the archive after a complete upload. Import receipts identify earlier identical uploads.
- The Apple import card shows the file digest, flags repeat uploads, and lists ZIP contents
  on demand in Turkish and English. Routes and ECG files are marked as not imported.
- The System page counts identity rule outcomes on request, including chains, record links,
  reasons a rename was left open, owner decisions and deferred deletions. The counts stay local
  and are computed from the existing identity tables (`GET /api/identity/rules`).
- The private context journal API records owner statements and medication labels.
  Corrections and withdrawals preserve the full history.
- Keep medication labels out of diagnostics and enforce journal reference, rating and append-only
  rules on writes.
- The Measurements page opens a context journal on demand in Turkish and English. Record
  caffeine in two taps, add medication labels, and correct or withdraw recent statements.
- Umay can read current context journal statements, including medication label names.
  The statements it reads go to OpenAI and the transfer receipt counts them. Restart the
  Umay bridge after upgrading (its policy fingerprint changes).
- List every journal field sent to OpenAI, show entry dates and recorded zones in the
  receipt, shield Umay's journal read from SQL diagnostics, and place the medication
  rule in Umay's trusted instructions.
- Migration `20261211_0062_plugin_no_replace`: the SQLite test engine now also refuses a
  conflicting insert into plugin audit, release, applied-revision, event-outbox and
  payload-chunk evidence, so a replacement can no longer delete a stored row there.
  PostgreSQL, which already refused it, changes only its revision stamp.
- The dashboard's device list (`/api/devices`, **Cihazlarım**) ignores a link to or from a form with
  no sighting in any data type, as Umay's list already did (owner decision): such a link no
  longer reverses a rename when an old form is re-fetched, joins nothing through the unsighted
  form, and the unsighted form's fingerprint is no longer listed. Only archives that hold such a
  link (a damaged archive `healthos verify` reports) see a different name or device count.

### Fixes to features new in this release

Each entry fixes a development build made after v0.3.0, in a feature or change that v0.3.0 did not
have (package export and its verifiers, the selected-day record, cache and budget, the context
journal, the read-source CA file, the day explanation, the baseline mark and the
record-reproduction counts of `healthos verify`), so a v0.3.0 installation never had these faults.

- Give a Google record over the respelling bound its own label in `healthos verify`, "not tried,
  more than 8 respellable numbers", and its own note, instead of the "cannot be reproduced" that
  Garmin and Apple print for another case. The
  exit code stays 0; the restore drill and the cold recovery read the new label and add it to
  their `Records not reproducible` count.
- Check the read-source CA file as the app reads it: the configuration verifier uses the app's
  owner rule (root or UID 10001 in Compose) and refuses an expired CA or a file without its root;
  the app also refuses a hard-linked file or an unsafe parent directory, and names an unused file.
- Check every directory on the read-source CA file's path, from `/` down, through open directory
  handles and read the file through the directory just checked, so a directory someone else can
  rename can no longer swap in a different CA; `scripts/verify_configuration.py` applies the same
  walk to the host file, judges by mode bits whether UID 10001 can read it (and UIDs 10001 and
  10002 a local plugin registry) even when run as root, and reads the file once per run.
- Keep opted-in dashboard responses private on errors, and clarify alternative-source rules and gaps in their evidence.
- State an explanation's rule sentence once instead of repeating it on rows that share it, and name a plugin's
  source "Eklenti kaynağı" / "Plugin source" with its short alias instead of "Başka kaynak" / "Other source".
- Measure the baseline mark when focus reaches it, so a mark painted while its card was hidden behind
  another tab is never focused at zero size.
- Restore the journal's read timeout response, reuse labels safely when writes race, and allow
  closing older open illness intervals.
- Restate the export command's peak-memory budget in the docs as its import baseline plus at most 32 MiB, keeping the 16 MiB archive-size growth limit unchanged.
- Bound archive cursor cleanup and stop the export promptly if host encryption fails.
- Close PostgreSQL cursors during package planning and export, stop the container export on
  cancellation, validate age recipients before planning and warn if the published directory
  entry cannot be synced.
- Fix standalone package verification ending in `io` on a valid package whose signed webhook
  batch has more than one element or is followed by another batch; damaged batches still fail.
- Scoped selected-day budget refusals to the affected direct provider and metric, preserved
  live plugin measurement definitions, and disclosed which evidence summaries Umay can send.
- Fixed selected-day cache invalidation for repeated Google and Garmin sightings, Apple bulk
  imports, and upgrades back to migration 0058.
- Fixed the plugin sleep read's refusal order and kept the selected-day source alias consistent
  across trace modes and source rankings.

### Internal: package restore (no command yet)

Stage II loads a package into a private candidate database and rebuilds its derived state there. No
version has a published command for it yet ([export reference](docs/reference/export.md)); these
entries describe what that internal path does, refuses and reports. v0.3.0 had neither package
export nor Stage II, so where an entry says that something was refused or handled otherwise before,
or speaks of old v1 packages or earlier references, it means a development build made after v0.3.0.

- Add internal Stage II insert-only loading into a private candidate database: exact source revision,
  original keys and deletion history, read-back digests, head upgrade and crash reconciliation.
- Harden Stage II loading: every loaded generated key must draw from its own owned sequence, with
  the shipped start, step, bounds and no cycling, before reseeding and again at head, where it may
  have moved ahead of the loaded keys but never back; no other column may draw from a sequence;
  the per-revision table sets are frozen; the run directory is emptied marker-last on every exit, so an
  interrupted cleanup after a lost holder can be recovered and retried; a record the holder could
  not retire is reported as needing recovery; a run never changes the process umask, creates
  every file privately and runs its migration child without bytecode; a reservation waits for its own inspector session to end before checking
  for other sessions; and the head verifier's connection attempt is bounded.
- Add internal Stage II package admission and an exclusive empty-installation reservation.
- Bind the Stage II recovery journal to the installation, refuse targets with database settings,
  login event triggers or untrusted type handlers, and compare more of the target catalogue.
- Inspect a Stage II target first with described, operator-free reads of every base catalogue,
  compared to the clean reference with listed exclusions, bind the journal directory to the
  installation by a store record, serialise journal changes with a host lock, and retire only
  complete records.
- Resolve every Stage II target catalogue identifier in the catalog it refers to, with fixed
  natural keys, routine argument identities and only verified generated names; refuse unresolved
  or colliding keys, statistics left by earlier rows, non-UTF-8 targets and ambiguous journal
  files; never read other databases' or roles' settings; and let recovery retire a record only
  while it still proves its reservation lock.
  Refuse a normal exit if the reservation still owns its lock but its journal record has changed.
- Keep generated catalogue names apart from any literal name, never read foreign-column options
  or other databases' configuration, pin byte-array and float output for inspection, and refuse
  any PostgreSQL major other than 17.
- State the Stage II target threat model: the target PostgreSQL server and its superuser are
  trusted, and the preflight guards against accidents, not against a superuser attacker.
- Upgrade note: recapture the blank and supported-head Stage II schema references independently
  with this revision on the designated installation; references captured with an earlier
  revision cannot be reused, and digests must still match exactly. v0.3.0 had no Stage II, so
  only references captured with a later development build are affected.
- Refuse, before reserving a target, retained package values that PostgreSQL would reject or
  alter: NUL and unpaired surrogates in text, jsonb numbers outside numeric range, infinities in
  fixed-precision numbers, underflowing floats, short fixed-width strings and JSON nested beyond
  4,096 levels.
- Narrow the Stage II restore promise: masked Garmin token-exchange traces and plugin webhook
  delivery traces will not be restored and will be listed by table, count and reason as not
  restored in the import receipt and report. After a plugin is re-enabled, a webhook delivery
  that the sender repeats can be processed again.
- Prepare Stage II with append-only import receipt provenance in v1 exports. The updated
  verifier supports both old and new v1 packages. See the [bilingual export reference](docs/reference/export.md).
- Restrict import receipt source versions to ASCII letters, digits and `.`, `!`, `+`, `_`, `-`.
- Add internal Stage II rebuilding of core derived state in the private candidate: normalized
  measurements, quarantine, FIT routes, hour caches and days are derived again from the restored
  archive under a write-isolated role and compared with the package's semantic proofs; nothing
  derived is copied, and restored sole measurements stay exact.
- Add, to that internal Stage II rebuild, a separate replay step for recorded plugin outputs and
  sample rows: each packaged plugin projection input is written through the host's field conversion
  and projection writer, bound to the archived receipt it names (stale and corrected outputs keep
  their historical receipt), with every plugin owner left disabled and no plugin code, worker or
  grant involved; it reproduces the plugin's recorded decision, not its algorithm. Sample rows are
  regenerated at their recorded clock. Unknown forms, kinds, owners, generators and tables are
  refused with fixed codes, and the comparison of the core rebuild above then checks the rebuilt
  rows and ledger. The exporter's
  recipe check now compares by type (JSON `true` is not `1`, numbers as decimals), so a package
  without derived data keeps a row whose replay would differ only in type instead of dropping it.
- Refuse, in that internal rebuild, a package whose proofs disagree with its own rows: with derived
  snapshots the proofs of normalized rows, FIT routes and day caches are recomputed from the packaged rows
  (`snapshot_proof`), a rebuild-key line must name its own key's method (`member_line`), and the
  lines must name the keys rebuilt (`rebuild_keys`), not only as many: every key in a table's
  semantic digest exactly, while physical keys (the coverage source list, retired coverage hours
  outside the digest) and fills are matched and counted, not proven one by one; every effective
  rebuilt coverage hour needs its own line with its method, beside retired hours too. A line's
  readiness label must be one the exporter can give its table, a "retained" or "error" label must
  carry one of its declared reasons (a track pack is retained exactly for another method version),
  a coverage line's cell count must be possible (a ready hour lists at least one cell), and its
  method must be the table's own. A readiness label the rebuild cannot establish (projection
  state no package carries; without derived data every cache label except a step hour read raw by
  design) is counted per table (`labels_unverified`), and so are lines no row or rebuilt key backs
  (`lines_unverified`); a result with either above zero is a partial verification. A step hour's
  label covers the full hour, not the shorter windows that may read its packet; a result that is
  not partial still does not establish that every reader window returns the same values. The rebuild
  protects against accidents, not against a package rewritten together with its checksums and
  manifest digest: only the owner's separately kept manifest digest establishes authenticity.
- Hold heart-rate and step hour packets and coverage hours to the package's own rows too: a ready
  packet's structure, revision and checksum come from its row, a coverage hour's value from its
  packaged cells through the packaged source list, and the projection state no package carries is
  read from the lines' labels; a stale label only that state explains is counted as unverified,
  never as a confirmed refresh, and a refresh is confirmed key by key, only for a key whose stale
  label the row or evidence forces and that turned ready. Forced labels are tracked apart from
  transitions: a coverage hour with no cell or with an unresolved counted cell can only be stale,
  and a retired hour's forced label is established without counting as a refresh; retired
  coverage lines are matched one by one, so a ready retired hour no longer makes another hour's
  refresh uncertain. A candidate that cannot reproduce a consistent package is
  `semantic_digest`, never `snapshot_proof`. The coverage grouping's anonymous temporary files go
  to the run's private scratch and are closed on every exit; a close that fails still closes
  every other file and reports one fixed failure (`temporary_files`). The report names its units:
  `kept_rows` (restored sole rows, not derived again) and `kept_records` (their raw records). A coverage cell resolves when the packaged source
  list holds its digest, even with an SQL NULL or JSON null source, as the reader treats it.
- Refuse, before that rebuild writes anything, a restored measurement whose provider is neither
  one this release reads (Google, Garmin, FIT, Apple, sample) nor a plugin's (`unknown_provider`),
  and a restored plugin measurement no restored projection ledger row of its owner binds by kind,
  key, row and provider (`unbound_measurement`), instead of keeping it outside every reader.
- Refuse a location-omitted restore whose candidate holds a derived row the omission filters out
  of the comparison (`omitted_rows`), checked after every writer, so the filter cannot hide it.
- Write each normalized row with its own columns when one write mixes rows that supply different
  ones: a restore page holding Google and FIT rows of one table no longer turns the FIT rows into
  Google rows without their source key, or refuses the Google rows as a collision.
- Restore a package exported while a FIT upload's route pack or workout links were still deferred:
  the rebuild derives them from the retained file, checks each again from the file's bytes, exactly
  and under the package's typed semantic hash (`unverified_fill` otherwise), requires the
  candidate to hold exactly the current packs and links the retained files call for (a failed or
  lost fill is `route_set`), checks every listed pack against its retained file as a fill is
  (a pack holding another recording's samples is `cache_content`), counts uploads whose bytes do not read (`unreadable_uploads`: size,
  encoding or digest; the size guard stays) and uploads that no longer parse (`unparsed_uploads`),
  both partial and never passed over silently,
  and links that match no workout row (`unmatched_links`), counts it as filled and keeps every listed route's value check.
- Restore step hours a step row longer than the packed span reaches: the reader serves them from
  raw rows for good, so the rebuild accepts them still read that way when every packet of the hour
  is filled, current and intact and holds exactly the entries the raw rows give (a shorter window
  still reads it: `cache_content` otherwise; a packaged packet the source read that way must hold
  them too, `snapshot_proof` otherwise; the package must label such an hour stale, `proof_label`
  otherwise), compares their values and counts them; a failed fill still refuses.
- Stop that rebuild with `lock_lost` as soon as the target reservation is lost: it is checked
  immediately before the grants, before every transaction the rebuild begins (the candidate identity
  read included) and by the final readback, whose `lock_lost` is kept, not only after the last one.
- Name that rebuild's failures by what happened: a normalized write failing for another reason than
  a taken unique key (a CHECK violation included) is `normalized_write`, not a collision; a
  restored archive table changing or reading back otherwise is `archive_changed`, not the generic
  `rebuild`; two rows of one write rebuilding one key are a collision found before the write, and
  a rebuilt row count that still differs is `normalized_count`; and a stale cache key the package lists outside its
  digest is counted as uncertain, never as refreshed.
- Count, in that rebuild of a package without derived data, the step hours read from raw rows
  for the full hour (a step longer than 31 days reaches them) whose packet a shorter window would
  have read at the source (`shorter_reads_unverified`; the packet is not in the package), which
  makes the result partial. With derived data such a packaged packet that disagrees with the raw
  rows is refused (`snapshot_proof`), and the candidate's own packet is checked (`cache_content`).
  The export path is unchanged: it neither checks nor refuses such a packet.
- Reconcile heart-rate and step hours whose cache history differs in that rebuild: an hour the
  package lists that the candidate never touched (a packet emptied when its only point moved) is
  built from the restored raw rows and compared; an hour only the candidate holds is left out only
  when its packet is ready and gives exactly what the raw rows give, otherwise refused
  (`unlisted_cache`). Empty such hours are counted as `empty_unlisted`; non-empty ones (an
  archive upgraded through migration 0036, 0050 or 0052 while holding data and exported before
  its first fill, so no packet, cell or marker yields a proof line) as `prefilled`, which makes the
  result partial: the source's cache state for them is unverified. Effective coverage hours the
  package does not list are accepted the same way when ready and equal to the raw fallback, else
  `rebuild_keys`. Independently of the lines, every hour the restored raw records fill must be on
  the candidate: a heart packet for each hour holding a heart record, a step packet for each hour
  a packable step touches, and exactly the effective coverage hours whose raw cells hold a record
  (`incomplete_cache`), so a pre-fill hour the candidate lost or retired is not passed over. An
  unlisted hour read raw by design is such a fill: it stays out of the listed hours' refresh and
  label counts. One rule then holds for every derived table a reader serves from: what the reader
  returns from the candidate's cache equals what the same reader returns through the product's
  own raw read path, the one it takes without a cache (`cache_content`; `raw_checked` counts what
  was compared): the heart chart's packet samples against its raw samples, the daily step reader
  from packets against its raw read (including the shorter windows a packet still serves in an
  hour a long step forces raw), coverage presence from the hour cells against its raw path for
  every window reaching a ready hour, and each canonical day against a fresh build for its day
  and zone; each ready hour is also held to the exporter's raw fallback by its semantic hash (64
  bits kept). Every effective coverage cell, read or not, is bound to raw one by one: the same
  hours, digests, class counts and first counted times, and the fingerprint the reader serves for
  the source its dictionary entry resolves to, independent of windows, zones and the reader's
  limit. The rebuild trusts the
  product's code and not its stored state (the boundary is stated in the reference). A
  map states, for each of the catalogue's 23 derived tables, how it is verified or why the rule
  does not apply, and a test fails for a table without an entry. A fill error the source's
  maintenance made too is not taken on trust from the package. Every hour's exclusive stop is
  the fills' bounded one: the last representable hour (9999-12-31 23:00 UTC) ends at the largest
  datetime, so such an archive exports (the exporter refused it before, `cache_hour_bounds`) and
  restores.
- Read every verified part of a split check member in that rebuild (rebuild keys, digests,
  quarantine decisions, recipes), not only its first part: a valid package whose members the writer
  split at the part size was refused.
- Find raw records that share a key page by page in that rebuild, through the record type and key
  constraint, and check stale step hours as they are read, instead of holding every such key,
  record ID or hour in memory; listed hours are merged in their export order without a copy, and
  a coverage type's cells are grouped as compact tuples.

### Maintainer publication tooling

These change only the maintainer's path for publishing to GitHub: the snapshot builder, the receipt
tool, the transfer script, the pre-push hook and the release notes (`docs/DEVELOPMENT.md`). An
installation does not run them.

- Require a signed snapshot receipt before anything reaches GitHub. The snapshot builder, run in
  its own protected account, signs each snapshot commit it creates after all of its publication
  audits passed; the pre-push hook refuses every pushed commit, tag target and newly sent
  ancestor without a valid receipt from an enrolled key, so a private tree under a new commit ID
  is refused even when the ancestry check and the scans pass. An override that brings back an
  excluded path now stops the snapshot, a failed reference search or unreadable migrations
  directory no longer counts as clean, and `--initial-root` starts a new public history.
  The hook starts as `/bin/bash -p` and runs itself again under an allowlisted environment with
  a fixed `PATH`, so startup files, interpreter paths and developer-tool variables of the caller
  no longer reach it; it and the verifier read raw objects only (no replacement objects), run
  `/usr/bin/python3 -I -S` and `/usr/bin/ssh-keygen`, refuse a GitHub push whose Git helpers come
  from a folder of the caller's choosing, and accept only builder releases enrolled beside the
  trusted keys; the builder scans with its own pinned Gitleaks policy, never the candidate's.
- Tighten the snapshot guard after an independent review. Two tree paths that one file system
  stores as one file (case, Unicode normalisation) stop the build before anything is scanned,
  and Gitleaks scans a directory proven to hold every tree path as its own file. Exclusions,
  extensions and the other publication settings are read completely or the build stops; a
  failed object or worktree read is no longer taken for an absent one, in the builder and in
  the hook's release-notes check. Refusals of the builder and the hook print reason codes and
  counts only: matching lines, tree paths, Alembic revisions, private branch and ref names and
  unvalidated version text go to an owner-only diagnostic file in the common Git directory.
  `import --base <published> --tip <commit>` stores receipts only when every new commit has one,
  and the documented transfer moves `github-main` only after that, from the expected base,
  through a directory only the two accounts can reach. The hook runs under a 600-second
  supervisor that then refuses and tries to end the checks' process group, and the verifier
  bounds each Git call and signature check. The builder release digest now changes with these builder files; enroll the
  new digest when moving the pin. The ruleset guard also checks the scope of both rulesets and
  that `main` forbids deletion and non-fast-forward updates.
- Make the pre-push hook refuse by default. Its first command turns every exit into a refusal,
  and it exits 0 only when its supervisor relays one approval line for the exact ref list Git
  sent: written by the receipt verifier after every required commit had a valid receipt, or one
  of three listed exemptions (a listed private target, an empty list, candidate deletions only).
  Each fault the mutation test injects into an embedded program, the interpreter, the verifier,
  the signature program, Git or the scanner now ends in refusal (where Git runs the hook), and
  the signature check also needs ssh-keygen's exact `Good` line. Snapshots move to
  the publishing clone with `scripts/github_snapshot_transfer.py`: `stage` writes group-readable
  copies (mode 0640) and keeps the ledger private; `receive` checks the recorded published ID,
  the bundle and a complete receipt import before it moves `github-main`, and only from that ID.
  A refused build no longer prints its review; the review appears after success. The
  receipt tool names commits and record files by position, and the checker reads its own
  settings as completely as the builder script.
- Print every refusal of the builder, the hook, the receipt tool and the transfer script as one
  line from a fixed table in that program, through one function, with child programs' output
  captured; the details go to the owner-only diagnostic file. A test drives every table entry
  with an invented sentinel in the inputs listed in docs/DEVELOPMENT.md ("What each program
  prints": arguments, ref and branch names, remote addresses, commit messages, tree paths and
  contents, receipt-record fields and file names, one environment variable, and the output of
  Git, Gitleaks, `ssh` and the receipt tool) and requires the exact line, status, count and no
  sentinel on either stream. The transfer script shows the import's lines only after the move.
  The documents state the published history precisely: a commit pushed to GitHub is a snapshot
  whose parent, if any, is the previously published snapshot, never a commit of the private
  history.
- Report state only as read back. A refusal of the builder, the transfer script or the receipt
  tool's `import` and `issue` says what the snapshot branch, `github-main`, the receipt ledger or
  store, or the transfer directory is at that moment, from a fixed phrase table, and says nothing
  before it could know; the hook no longer claims that nothing was pushed. A move counts as done
  only when the branch read back is the new commit: a non-UTF-8 Git warning after a successful
  `update-ref` no longer turns the transfer into "unchanged", and a builder whose review cannot be
  printed after the move exits 3 instead of claiming that nothing moved. SIGINT, SIGTERM and
  SIGHUP are the refusal `interrupted` with the state read back. Cleanup failures no longer
  replace the reason or the status. The transfer script's four `update-refused-*` codes are one
  `update-unconfirmed` whose state says where the branch is; the receipt tool now prints the
  position of an unreadable pushed object.
- Read and write branches only as the exact raw ref. The builder and the transfer script read
  `refs/heads/<branch>` through one helper each (proven absent, present with the ID it holds,
  symbolic, unreadable) and write it with `update-ref --no-deref` from the expected old ID: a
  move whose commit object is momentarily unavailable is no longer called "unchanged", a deleted
  branch is reported absent, a tag named like the branch never stands in for it, and a symbolic
  branch (an unborn one too) is refused instead of moving its target. A builder no-op reads the
  exact branch again (under the lock for a real run) and refuses if it moved. Refusals no longer
  infer: an unreadable stored record, an unreadable ledger receipt, a CI receipt that does not
  record the tree and a failed tag ancestry read each have their own code, and a failed
  observation says its state is unknown. Signals are ignored once the builder has committed to a
  refusal or is cleaning up, so cleanup cannot print a second line or change the status.
- Refuse a build whose snapshot branch is checked out in a worktree, before any receipt is
  issued, instead of fast-forwarding it there: the builder now moves its branch only by the
  guarded `update-ref --no-deref`, so switching that worktree to another branch can no longer
  advance the other branch, and no merge hook runs. Read a branch's ID and symbolic target from
  one exact-name row in the builder, the transfer script and the hook's tag check, so a change
  between probes cannot be reported as the starting ID. A build or a transfer step needs its
  clone to itself (documented: Git offers no cross-command lock, and `--no-deref` does not
  require a direct old ref); the read-back after the move is the final word. A failed ancestry
  check or an empty count is `git-failed`, not a negative answer; an unwritten ID is "another
  ID", and ledger and store comparisons say they compare metadata only.
- Refuse to move a branch that Git reserves for an operation in progress, in the builder before
  issuance and in the transfer before the import: a rebase whose head-name (merge or apply
  backend) or pending update-refs name it, or a bisect started from it, in the main worktree or a
  linked one. Such a worktree is detached, so the checked-out check missed it and a later
  `rebase --abort` could put the branch back. The files Git itself reads for that reservation are
  read from each worktree's own Git directory, on both ref backends; unreadable state refuses
  (`worktree-state-unreadable`). Ledger and store phrases now say "metadata changed".
- Prove every worktree record instead of trusting an inventory. The builder and the transfer
  script share one scan over every admin record (dot names included): each needs a HEAD that Git
  reads for it as a branch or a detached commit, a readable gitdir record when linked, and
  in-progress state made of real directories and regular files; anything else is
  `worktree-state-unreadable`. Branch names compare case-insensitively and by Unicode
  normalisation form, so a worktree on `GITHUB-MAIN` holds `github-main` where one loose ref
  stores both. The write-site test also counts streams passed to any other call.
- Read worktree state files as Git reads them and prove HEAD. The shared scan decodes each
  state file as UTF-8 with CRLF, CR or LF line ends and trimmed lines, so a `head-name`,
  `update-refs` or `BISECT_START` with CRLF line ends still holds the branch; content that cannot
  be decoded or parsed as one name, or as whole update-refs records, is
  `worktree-state-unreadable`. A worktree HEAD must be a valid `refs/heads/` name or the ID of an
  existing commit; a tree, a missing object or a target under `refs/tags/` is refused.
- Trim worktree state lines of space, tab, CR and LF only, as Git does. The shared scan removed
  U+00A0 and other Unicode spaces too: a held `github-main` + U+00A0 blocked plain
  `github-main` while the builder's `--branch` with the suffixed name found it free, and a
  worktree on `topic.` + U+00A0 was refused as unreadable. It also removed VT, FF and
  0x1c-0x1f, which Git neither trims nor accepts, so an update-refs record whose old ID started
  with VT read as valid; a state line holding one of them is now `worktree-state-unreadable`.
  Git's output now loses only its final newline. The transfer splits `git worktree list --porcelain` only at LF, so a worktree on
  `github-main` + U+0085 (or U+2028, U+2029) is no longer read as github-main checked out.
- Security: the publication pre-push hook now decides by the address Git pushes to (Git's
  effective push address), not by the remote's name, and rejects GitHub pushes that would publish
  private history. A push to GitHub under another remote name, straight to a GitHub address in
  any spelling, or through `insteadOf`, `pushInsteadOf` or `pushurl`, gets the same checks as
  `origin`; a private mirror must be listed in an exact repository-local
  `healthos.privatePushUrl` entry, and any other target is refused. The hook verifies listed SSH
  targets with Git's SSH command and refuses listed remotes with a receive-pack override. It
  keeps Git's ref input away from helpers, bounds SSH lookups to ten seconds, and requires direct
  SSH connections for the private exemption. It compares GitHub pushes with the refs the receiver
  reports, checks GitHub ancestry against the advertised commits, eligible tracking refs and local
  private branches, refuses publication from shallow clones, and verifies that release tag
  annotations can be read and scanned.
- Security (maintainer's publishing clone only; installations are not affected): a worktree
  checked out at an older revision no longer pushes under its own, older pre-push hook.
  `make hooks`, run in the maintainer's up-to-date development worktree, installs the hook
  and the Gitleaks policy of the commit named by `healthos.hookSource` as a shared copy in the
  common Git directory and registers it as the configured hook `healthos-guard`, which every
  worktree of the clone runs before its own and which always applies every check. A damaged
  installation refuses pushes instead of falling back. Follow the procedure in
  `docs/DEVELOPMENT.md` once after this change (Git 2.54 or later for every pushing client) and
  again after the hook changes.
- Document that both GitHub rulesets are applied (the `main` ruleset was created on 16 November 2026; read from the live repository on 11 December 2026) and where the live `main` ruleset differs from the checked-in template (no pull-request rule, only `summary` required, strict off).
- Every release has a short note in `docs/release-notes/vVERSION.md`, committed before the tag.
  `release.yml` publishes it as the GitHub release description instead of a generated commit list
  and appends the installer digests, the commit ID and the signing key fingerprint from the tagged
  tree; the pre-push hook and `release_gate.py notes` refuse a tag without its note.
- CI: the test suites run in shards, so that every job ends well inside a hosted runner's limits
  (the single `verify` job needed hours). `unit`, `postgres_integration` and `postgres_unit` run
  4, 4 and 6 jobs per Python entry, planned by whole test file and measured duration
  (`scripts/ci_shards.py`); a new `coverage` job refuses unless each suite's shards are complete
  and disjoint, then enforces the unchanged floors on their combined data. `make ci-gate` runs the
  same jobs under `act` one matrix entry at a time, and hands the shards' data to the coverage job
  through a directory all job containers share (act's artifact server cannot take the pinned
  artifact actions). `clock.yml` runs one job per clock
  setting and the random order in its own job.
- Tests: the unit suite needs a SQLite before 3.54 (3.54 refuses its largest archive statements;
  PostgreSQL is not affected). CI installs Python 3.12.16 and 3.13.16 from builds pinned by
  SHA-256 in `.github/python-builds.json`, and the suite stops at once, with the reason and the way
  out, on an unsupported SQLite (`docs/DEVELOPMENT.md`, Known limit of the test engine).

### Türkçe · Yükseltme notları

v0.3.0'dan gelen bir kurulumun bu sürüme geçerken yapması gerekenler:

- Göçler: yükseltme `0054` ile `0063` arasındaki göçleri tek işlemde çalıştırır. Hizmetleri
  durdurun ve göçü elle çalıştırın; bunu kendiliğinden denetleyen bir şey yok
  ([runbook](docs/RUNBOOK.md#upgrade-to-0063-with-services-stopped); ayrıntılar aşağıda,
  «Günlük değerlerin geçerliliği» altında).
- Yalıtım düzeyi: uygulama girişi ve sahip girişi (`health`) için `default_transaction_isolation`
  `read committed` ya da `read uncommitted` olmalıdır. Başka bir değer uygulamanın yazımlarını
  durdurur ve `migrate` 0063'ü reddeder; denetim ve düzeltme
  [runbook](docs/RUNBOOK.md#writes-of-daily-inputs-need-read-committed) içinde.
- Umay: güncellemeden sonra Umay köprüsünü yeniden başlatın ve eşleşen ön yüz için yeni bir
  çalışma zamanı onayı (attestation) alın; köprünün politika parmak izi değişir
  ([runbook](docs/RUNBOOK.md#restart-the-umay-bridge)). Yükseltmeden önce verilmiş bir Umay
  imleci bir kez `stale_cursor` döndürebilir; o okumayı yeniden başlatın.
- Eklenti test kiti: kiti HealthOS paketiyle birlikte yükseltin. İkisi aynı sürüm dizgesini
  taşıyabildiği için kit, ana makinede kullandığı yardımcılar yoksa içe aktarmada tek bir sabit
  yönergeyle durur. HealthOS deposunda
  `python -m pip install --force-reinstall . ./plugin_testkit` çalıştırın; kitin bağımlılık
  tabanı artık `healthos>=0.3.0.1`.
- FIT ad alanı: ayarlarda FIT içe aktarma ad alanında (`garmin-fit`, `garmin-fit-*`) ek bir veri
  türü tanımladıysanız, HealthOS bu ad kaldırılana kadar başlangıçta sabit bir iletiyle durur; bu
  adla daha önce kaydedilmiş satırlar olduğu gibi kalır.
- Kurulum aracı: başarısız bir `docker compose up` önce `docker compose logs migrate`
  günlüğünü (göç uygulamadan önce çalışır), sonra uygulamanınkini gösterir. Kurulum aracının
  sürümünden farklı bir kopya olduğu gibi derlenir ve kodu değiştirilmez; eski bir kopyaya aracın
  etiketine nasıl geçileceği, daha yeni bir kopyaya eski bir sürüme geçmemesi söylenir. Linux'ta
  zaten çalışan Umay köprüsü birimi değiştiyse yeniden başlatılır; değişmediyse tam yeniden
  başlatma komutu yazdırılır. Windows'ta köprü başlamazsa uyarı, eksik `codex login` yanında hâlâ
  çalışan eski bir köprüyü de anar.
- Aşama II şema örneklerini yeniden alma notu yalnız v0.3.0'dan sonraki geliştirme yapılarını
  ilgilendirir; v0.3.0'dan gelen bir kurulumda bunun için yapılacak bir şey yok.

### Türkçe · Paket geri yükleme

- Aşama II için özel bir aday veritabanına yalnız ekleme yapan iç yüklemeyi ekle: kaynağın tam
  sürümü, özgün anahtarlar ve silme geçmişi, geri okunan özetler, son şema sürümüne yükseltme ve
  çökmeden sonra uzlaştırma.
- Aşama II yüklemesini sıkılaştır: yüklenen her üretilmiş anahtar, sürümle gelen başlangıç, artış
  ve sınırlarla, döngüsüz ve kendine ait bir diziden gelmelidir; bu, dizi yeniden ayarlanmadan önce
  ve son şema sürümünde yeniden denetlenir, orada dizi yüklenen anahtarların ilerisine geçmiş
  olabilir ama hiç gerisine düşmez. Başka hiçbir sütun bir diziden değer alamaz; her şema
  sürümünün tablo kümeleri sabittir; çalışma dizini her çıkışta işaret dosyası en son silinecek
  biçimde boşaltılır, böylece tutucusunu kaybettikten sonra yarıda kalan bir temizlik kurtarılıp
  yeniden denenebilir; tutucunun kaldıramadığı bir kayıt kurtarma gerektiren kayıt olarak
  bildirilir; bir çalışma sürecin umask değerini hiç değiştirmez, her dosyayı yalnız sahibine açık
  oluşturur ve göç alt sürecini bayt kodu yazmadan çalıştırır; bir ayırma, başka oturumlara
  bakmadan önce kendi denetleyici oturumunun bitmesini bekler; son şema sürümü doğrulayıcısının
  bağlantı denemesi süreyle sınırlıdır.
- Aşama II için paket ön denetimini ve boş kurulumu ayıran özel kilidi ekle.
- Aşama II kurtarma günlüğünü kuruluma bağla; veritabanı ayarı, oturum açma olay tetikleyicisi
  ya da güvenilmeyen tür işleyicisi olan hedefleri reddet ve hedef kataloğunun daha fazlasını karşılaştır.
- Aşama II hedefini önce her temel kataloğun işleçsiz, önceden tanımlanmış okumalarıyla denetle ve
  listelenmiş istisnalarla temiz örnekle karşılaştır; günlük dizinini bir depo kaydıyla kuruluma bağla,
  günlük değişikliklerini ana makinede bir dosya kilidiyle sıraya koy ve yalnız eksiksiz kayıtları kaldır.
- Aşama II hedef kataloğundaki her kimliği başvurduğu katalogda çöz: sabit doğal anahtarlar,
  yordam bağımsız değişken kimlikleri ve yalnız doğrulanmış üretilmiş adlarla. Çözülemeyen ya da
  çakışan anahtarları, önceki satırlardan kalan istatistikleri, UTF-8 olmayan hedefleri ve belirsiz
  günlük dosyalarını reddet; başka veritabanlarının ve rollerin ayarlarını hiç okuma; kurtarma bir
  kaydı yalnız ayırma kilidini hâlâ kanıtlarken kaldırsın.
  Oturum ayırma kilidini hâlâ tutuyorsa, değişmiş günlük kaydıyla olağan çıkışı reddet.
- Üretilmiş katalog adlarını her türlü düz addan ayrı tut, yabancı sütun seçeneklerini ve başka
  veritabanlarının yapılandırmasını hiç okuma, denetimde bayt dizisi ve kayan sayı çıktısını sabitle
  ve PostgreSQL 17 dışındaki her ana sürümü reddet.
- Aşama II hedefinin tehdit modelini yaz: hedef PostgreSQL sunucusuna ve süper kullanıcısına
  güvenilir; ön denetim kazalara karşı korur, süper kullanıcı olan bir saldırgana karşı değil.
- Yükseltme notu: Aşama II'nin boş ve desteklenen son şema örneklerini belirlenen kurulumda bu
  sürümle bağımsız olarak yeniden al; önceki bir sürümle alınan örnekler yeniden kullanılamaz ve
  özetler yine bire bir eşleşmelidir. v0.3.0'da Aşama II yoktu; bu yalnız sonraki bir geliştirme
  yapısıyla alınmış örnekleri etkiler.
- Hedefi ayırmadan önce, PostgreSQL'in reddedeceği ya da değiştireceği korunan paket değerlerini
  reddet: metinde NUL ve eşsiz vekil karakterler, sayısal aralık dışındaki jsonb sayıları, sabit
  duyarlıklı sayılarda sonsuzluk, sıfıra düşen kayan sayılar, kısa sabit genişlikli dizgeler ve 4.096
  düzeyden derin JSON.
- Aşama II geri yükleme sözünü daralt: maskelenmiş Garmin belirteç alışverişi izleri ile eklenti
  webhook teslimat izleri geri yüklenmeyecek; içe aktarma makbuzu ve raporu bunları her tablo için
  sayısı ve gerekçesiyle “geri yüklenmedi” olarak gösterecek. Eklenti yeniden etkinleştirildikten
  sonra gönderenin tekrarladığı bir webhook teslimatı yeniden işlenebilir.
- Aşama II'ye hazırlık olarak v1 dışa aktarmalarına yalnız eklenebilen içe aktarma makbuzu kökenini
  ekle. Güncellenen doğrulayıcı eski ve yeni v1 paketlerin ikisini de destekler (eski v1 paketleri
  v0.3.0'dan sonraki geliştirme yapıları yazdı). Ayrıntılar
  [dışa aktarma başvurusunda](docs/reference/export.md#türkçe--tüm-dönem-arşivini-dışa-aktarma).
- İçe aktarma makbuzundaki kaynak sürümlerini ASCII harfleri, rakamlar ve `.`, `!`, `+`, `_`, `-`
  karakterleriyle sınırla.
- Bağımsız paket doğrulayıcısı, imzalı webhook yığını birden çok öğe taşıyan ya da ardından başka
  bir yığın gelen geçerli bir pakette artık `io` ile bitmiyor; bozulmuş yığınlar yine reddedilir.
  Bu, v0.3.0'dan sonraki bir geliştirme yapısının hatasıydı; v0.3.0'da bu doğrulayıcı yoktu.

### Türkçe · Günlük değerlerin geçerliliği

- Google, Garmin ve Apple için günlük seçimi düzelt. Negatif ölçümler ve sıfır dinlenme nabzı, HRV
  ya da SpO₂ artık geçerli ölçümleri gizlemez. Sıfır adım ve pozitif bir aralıkta ölçülen sıfır
  uyku sayılmaya devam eder. Ham kayıtlar değişmez.
- Yeniden kurulan günler kesin aralık toplamlarını ve tutarlı eşitlik kurallarını kullanır. Adım
  sayıları, uyku süresi, Apple HRV ve oksijen ortalamaları, alternatifler ve tamlık, yuvarlama
  sınırlarının yakınında ya da ölçümler eşit olduğunda değişebilir. Tam üç saat otomatik ana uyku
  sayılır. Önceden eşit kalan gecelerde başka bir oturum ana uyku görünebilir; seçtiğiniz ve hâlâ
  geçerli olan ana uyku yerinde kalır.
- Günlük sonuçlar yeni yöntemlerle önbelleğe alınır: kanonik günler `source-daily/14`, seçili
  günler `source-daily/15` (`20261213_0063_daily_validity` göçü). Önceki `source-daily/12` ve
  `source-daily/13` satırları veritabanında kalır, okunmaz ve dönüştürülmez; her gün ilk
  okunduğunda yeniden kurulur. Yükseltmeden önce verilmiş bir Umay `baseline`, `analyze`,
  `relationship`, `sleep` ya da `intraday` imleci (yalnız nabız içeren bir `intraday` imleci
  dışında) `stale_cursor` döndürür. Yükseltme notu: hizmetleri durdurup bu göçü elle çalıştırın
  ([runbook](docs/RUNBOOK.md#upgrade-to-0063-with-services-stopped)); bunu kendiliğinden denetleyen
  bir şey yok. Dışa aktarılmış paket saklıyorsanız, onları yazan Git commit'ini ve uygulama imajını
  güncellemeden önce kaydedin. Göç sürerken yazmalar ve önbellekte olmayan okumalar bekler.
  Bakımcının geliştirme makinesinde v0.3.0'dan tüm yükseltme (`0053`'ten `0063`'e, tek işlem) bir,
  üç ve altı yıllık uydurma arşivlerde ve 1,58 milyon adım satırlı bir arşivde 0,7 ile 1,3 sn
  sürdü; daha yavaş diskler ölçülmedi. Reddedilen bir yükseltme hiçbir şeyi değiştirmez: v0.3.0'dan
  gelen veritabanı `0053`'te, bir geliştirme yapısından gelen `0062`'de kalır.
- Bilinen sınır: Genel Bakış'ın verisi olan bir gün için temel değer karşılaştırması bu
  değişiklikten hemen önceki geliştirme ağacına göre daha yavaştır (v0.3.0'ın kendisi ölçülmedi).
  Bakımcının geliştirme makinesinde, bir, üç ve altı yıllık uydurma arşivlerde ilk okuma 11 ile 16
  sn (önce 6 ile 9 sn), tekrarlanan okuma 4,4 ile 5,7 sn (önce yaklaşık 0,65 sn) sürdü; 1,58 milyon
  adım satırlı bir arşivde 44 ile 48 sn ve 16 ile 17 sn (önce 21 ile 23 sn ve 1,6 sn). Daha yavaş
  diskler ölçülmedi. Bir iyileştirme planlanıyor.
- Bilinen sınır: Umay'ın günlük okumaları (`read_health`), soru çok günü kapsadığında bu
  değişiklikten öncesine göre çok daha yavaştır. Bakımcının geliştirme makinesinde, yanında başka
  işler çalışırken (bu yüzden üst sınırlar), üç yıllık uydurma bir arşivde 366 günlük okuma ilk kez
  286 sn, tekrarda 201 sn sürdü (önce 114 sn ve 2,3 sn); günde yaklaşık 1.440 adım satırı olan bir
  arşivde 90 günlük okuma 483 sn ve 471 sn sürdü (önce 33 sn ve 3,1 sn). Sohbet bir tur içinde 600
  sn hiç ileti gelmezse vazgeçer ve böyle bir okuma ileti göndermez; bu yüzden daha yavaş bir
  makinede yoğun veriyle uzun bir dönem hakkındaki soru başarısız olabilir. Daha kısa dönemler
  hakkında sorun. Bir iyileştirme planlanıyor.
- Paketler günlük bağlamı `dashboard_selected_days/2` olarak bildirir (`MANIFEST.json` içinde
  `read_context.methods.daily`; ZIP `format_version` değeri 1 kalır). Daha önce bir geliştirme
  yapısıyla yazılan (v0.3.0'da paket dışa aktarma yoktu), günlük bağlamı `/1` olan paket özgün özetiyle bütünlük doğrulamasını korur; bu sürüm onu bir hedef
  ayırmadan önce yeniden üretmeyi reddeder. Hiçbir sürümde yayımlanmış bir geri yükleme komutu
  yok; `/1` paketin kurtarılabilir tutulması
  [dışa aktarma başvurusunda](docs/reference/export.md#türkçe--0063ten-önce-yazılan-paketler-günlük-bağlam-1).
- PostgreSQL'de günlük bir girdinin READ COMMITTED olmayan bir işlemdeki yazımını
  `derived day inputs are written under read committed only (this transaction: …)` iletisiyle
  reddet (SQLSTATE `25000`); PostgreSQL'in READ COMMITTED olarak çalıştırdığı READ UNCOMMITTED
  kabul edilir. Uygulamanın girişi için (sunucudan, veritabanından ya da o girişten gelen) başka bir
  `default_transaction_isolation` değeri alım, eşitleme, içe aktarma ve elle girişi bu hatayla
  durdurur. Sahip girişi için sunucudan, veritabanından ya da o girişten gelen böyle bir değerle
  `migrate` 0063'ü reddeder; adayı yeni bir veritabanı olan paket yükleme ise adayın göçünde
  yalnız değer sunucudan ya da sahip girişinin kendisinden geliyorsa durur
  ([runbook](docs/RUNBOOK.md#writes-of-daily-inputs-need-read-committed)).
- `healthos verify`, Google günlük özetlerinin sivil gün dizinini ve anahtarlarını hesaplayan
  işlevi denetler; bozulmuş işlevi ya da eksik, eskimiş veya fazla anahtarları sayı olarak
  bildirir. Onarım, HealthOS'un çalıştırmadığı operatör SQL'idir
  ([runbook](docs/RUNBOOK.md#civil-day-index-of-google-daily-summaries)); o işlevde bilinen her
  bozulmadan sonra, doğrulama dizin satırı göstermese bile çalıştırın.
- Bilinen sınır: HealthOS kendi türetilmiş tablolarında elle yapılan her değişikliği fark etmez.
  Başka bir tarihe taşınmış bir sivil gün dizini anahtarı (`healthos verify` bunu bildirir), geri
  alınmış bir sürüm sayacı ya da kendi içinde tutarlı bir sonuçla değiştirilmiş kayıtlı bir günlük
  sonuç, yanlış bir günü güncelmiş gibi gösterebilir. Ham kayıtlar etkilenmez ve olağan kullanım
  buna yol açmaz; onarım [runbook](docs/RUNBOOK.md#civil-day-index-of-google-daily-summaries)
  içinde.
- Bilinen sınır: saati yerel gece yarısını geriye aşan bir saat diliminde (örneğin 2009'da
  `America/Goose_Bay`) tek günlük okuma önceki tarihin tekrarlanan saatini kaçırır; birkaç günlük
  aralık doğrudur. 02:00 ya da 03:00'te yapılan saat değişiklikleri etkilenmez.

## [0.3.0] - 2026-11-29

Faster cold starts, one card per physical device, steadier Google deletion marks, Apple Health
as a built-in source and guided installers. Daily steps, the month table and the step history
read from hour packets of the raw step documents; the Overview's reads are warmed at start-up;
a sync notes unchanged records in a separate sightings table instead of rewriting their raw rows;
and the coverage report reads hour cells. **Cihazlarım** shows one card per physical device, and
the "Data types" panel left System › **Eşitleme**. A Google list cut at the response maximum no
longer marks records deleted and its window is fetched again in halves, a source stream that a
complete fetch left out entirely is held back, and a minute or sample record is marked deleted
only on its second complete miss a day later. Everything here was merged after v0.2.5 was
published; 0.2.5.1 was an unpublished interim number and its changes are listed here.

- A minute or sample record (activity level, steps, distance, heart rate) is marked deleted at
  the source only when two complete fetches at least 24 hours apart both left it out and nothing
  returned it in between. Google leaves records it still holds out of complete answers: a
  complete, paginated answer sometimes omits minute records that a later fetch returns, and each
  such answer marked them deleted until then. Migration
  `20261128_0053_pending_misses` adds `raw_health_data_pending_misses`, where the deletion check
  notes a first miss; storing a page writes nothing there. A real deletion of such a record now
  shows a day later; sleep and exercise records, which carry their own Google id, are still
  marked at once. The migration waits at most five seconds for an open sync and its downgrade
  drops only the notes ([source deletions](docs/reference/sync.md#source-deletions)).
- A Google list answer cut at the response maximum without a continuation no longer marks
  records deleted: Google returns at most 5,000 records per answer, and a last page of exactly
  that size may lack a continuation and leave older records out, which were then marked deleted
  although Google still held them. Such a window is now fetched again in halves, older first, down to one hour and at most
  32 extra requests per round; a half that comes back whole marks and unmarks in its own range,
  and the cut round's receipt ends failed (`ResponseCutShort`), so it never counts as coverage
  or catch-up evidence ([source deletions](docs/reference/sync.md#source-deletions)).
- A complete fetch that left out a whole source stream (a watch's records missing for hours,
  then back) no longer marks that stream's rows deleted while the stream was returned anywhere
  within three days (`SOURCE_DELETIONS_SOURCE_SILENT`); a stream silent for longer is marked by
  the next complete fetch. Records that carry a Google id are unaffected. No migration.
- At start-up and every `OVERVIEW_WARM_INTERVAL_MINUTES` (default 10, `0` turns it off) the app
  reads what the Overview asks for first and rolls the reads back, so the first visit after a
  restart or the nightly backup finds those pages warm. The first dashboard load waits up to
  75 s instead of failing at 20 s; the API read limit stays 60 s
  ([configuration](docs/reference/config.md)).
- **Cihazlarım** shows one card per physical device: the source records of one watch, of Apple
  Health relayed by Google and of the Google account join one card that names its connection
  and lists the records it holds. `GET /api/devices` adds `groups`; `devices` is unchanged.
- Removed the "Data types" table from System › **Eşitleme**, together with its tab; the sync
  endpoints are unchanged.
- Read the dashboard's daily steps, the month table and the step history from disposable UTC
  hour packets of the current raw step documents instead of one random archive page per
  record, the cause of slow cold starts on rotating disks. Migration
  `20261128_0050_step_projection` adds `google_step_hours`, its fill state and invalidation
  triggers; it changes no existing row, waits at most five seconds for an open sync and its
  downgrade drops only the packets. The `derived-refresh` job fills the packets newest hours
  first, about 20 seconds per run, and repairs hours that writes have changed; until an hour is
  filled and current, reads use the raw archive as before and return the same values. A record
  returned unchanged does not invalidate packets. The effect on the production disk has not
  been measured yet ([step packets](docs/reference/heart-projection.md#google-step-packets)).
- A sync no longer rewrites the raw rows of records Google returns unchanged. Each such rewrite
  only moved `last_seen_at` and `updated_at`, yet moved the row to a random place in
  `raw_health_data`, which scattered recent rows over the whole table (the main cost of cold
  reads) and wrote far more WAL. Migration `20261128_0051_raw_seen` adds `raw_health_data_seen`,
  where the writer notes such sightings; every reader of a last sighting (deletion marking,
  identity resolution and backfill, the daily summary order, FIT uploads, the history view,
  archive imports) takes the later of the two values, so what is marked deleted and which
  record counts as returned last do not change. The connection panel's latest write also counts
  pages returned unchanged. The migration waits at most five seconds for an open sync; a
  one-time `CLUSTER` in a maintenance window, after at least one night with this release, puts
  the existing rows in order ([runbook](docs/RUNBOOK.md#reorganize-the-raw-archive-once)).
- The coverage report (`GET /api/sync/coverage`, System › Kapsama) reads the data types without a
  metric adapter from disposable UTC-hour cells instead of one random archive page per record:
  a cold 7-day page fell from 110 to 12 seconds and a 31-day page from 288 to 11 seconds on a
  copy of the archive with a simulated rotating disk, with the same responses. Migration
  `20261128_0052_coverage_cells` adds `coverage_hours`, `coverage_sources`, `coverage_dirty`,
  their fill state and invalidation triggers that lock nothing; it changes no existing row,
  waits at most five seconds for an open sync and its downgrade drops only the cells. The
  `derived-refresh` job fills them newest hours first and rebuilds hours that writes changed;
  until a window is filled and current, and for zones whose day does not start on a whole UTC
  hour, the report reads the raw archive as before. Steps, sleep, heart rate and the metric
  types stay on the raw reader; the step coverage now reads only the step intervals that meet
  the window (127 to 58 seconds cold). Source regimes are listed by their earliest record, then
  by fingerprint ([coverage cells](docs/reference/heart-projection.md#coverage-hour-cells)).
- Documented where direct Apple Health data appears in the dashboard and Umay and which
  analytics and evidence queries use the Google archive.
- Updated the plugin standard to describe the SDK, commands and local API in this tree.
- Show the full-access warning before plugin installation and update approvals in Turkish
  and English, including for plugins that declare no access.
- Require a nonempty evidence list for numeric plugin metric results.
- Show what changes between the installed and candidate plugin declarations before update approval.
- Added SDK reads for selected resting heart rate, HRV and sleep sessions, with append-only
  metric versions readable through the SDK and local CLI after the plugin is removed.
- Added SDK reads for daily `steps` and `spo2` using the dashboard's selected values.
  SpO₂ distinguishes a reported daily average from the direct Apple mean at distinct times.
  Apple step evidence includes all records accepted into the selection. A projection
  witness identifies a normalized input when its physical raw version cannot be proven.
- Daily plugin readers can declare their measures. Combined health reads issue receipts
  for core winners and for supported plugin winners, with the reader's release origin
  and a witness for its declared value. An unlabelled HRV or SpO₂ winner, a plugin sleep
  total in a session read, an unavailable required reader or a required reader owned by
  the caller returns an error for the entire window.
- Run each enabled plugin in a child process for fault containment. The worker runs as the
  same user with full access. A terminal serving-worker fault withdraws the plugin and writes
  a marker for recovery on the next managed startup. Re-enabling a failed plugin requires
  operator approval. Orderly stops and planned restarts keep healthy plugins enabled.
  `healthos plugin status` reads recorded state without running plugin Python. Local `import`
  and `replay` use short-lived workers alongside the web app and return `safe_mode_active`
  in safe mode. Status and core repair remain available.
- Recheck the installed reader's recorded eligibility and release on each request. The
  measured warm history request used 9 database reads, up from 6.
- Return bounded SQL results through the plugin SDK. Oversized results roll back their transaction.
- Added `healthos plugin outcome-unknown` and `healthos plugin reopen-outcome` for retained
  receipts. Local imports report fixed worker diagnostics and the receipt ID when available.
- Show unavailable plugin readers in the dashboard and devices screens. Their API responses
  can include `unavailable_readers` with the affected plugin IDs and reason codes.
- Report terminal worker faults and unconfirmed stops with fixed codes. The installed view
  shows failed plugins and how to enable them again. A candidate that fails both `START`
  and `STOP` has a `stop_failed` audit warning under the same operation ID.
- Use the reviewed registry and publisher when binding receiver ownership after re-enrollment.

- Apple Health weight can fill the dashboard profile when it is newer than existing
  measurements. Apple steps and sleep can combine proven disjoint coverage across devices
  or delivery channels, while competing coverage is counted once.
  [Apple Health](docs/reference/apple.md#apple-health)
- The history table marks SDNN values in the HRV column and in the list of other sources.

- Added guided English and Turkish installers for Linux, Raspberry Pi, NAS, cloud VPS, macOS
  and Windows PowerShell 5.1 or 7. They set up Compose, select built-in sources with
  `HEALTHOS_SOURCES`, generate missing secrets and offer encrypted backups, autostart and
  the Umay bridge. They ask for the profile's sex, with skip as the default.
  [Installation](docs/INSTALL.md) · [Türkçe](docs/INSTALL.tr.md) · [Agent guide](docs/AI_INSTALL.md)

- Re-running either installer keeps existing secrets and saves an owner-only copy of a changed
  `.env`. Host jobs use systemd, launchd or Windows Task Scheduler. Earlier installations can
  keep their checkout and data while the installer copies legacy settings and keys and updates
  the host jobs. [Legacy installer paths](docs/INSTALL.md#updating-an-install-from-022-or-earlier-the-old-name-healtos)

- Installer CI checks Unix and PowerShell scripts, exercises macOS and Windows, and adds
  Linux Docker trial and full-mode checks and Windows PowerShell 5.1 dry runs.

- Both installers flag unverified sources in the source plan, including existing checkouts
  with a non-default or missing Git origin. On Windows the installer tightens an existing
  `.env` file's access list before replacing its contents.

- Commit and tag verification require a clean worktree, including for an existing checkout
  in a dry run. The Compose check also flags unsupported network modes and non-bridge,
  external or host-named networks. The installation guides explain how to rotate an Apple
  receiver token captured in a terminal recording.

- The systemd backup unit points GPG to the service runtime directory in system and user modes.
  The installer also rejects unsupported checkout paths when rendering units.
  Restore drill instructions cover the privileges used to run backup SQL and limit the drill to
  backups you made.

- System backups check every checkout script they execute and require a trusted
  system Python 3.11+ in `/usr/bin`. On upgrade, reinstall the system units and reload
  systemd. An existing installation with writable or non-root scripts, symlinks on
  the checked paths, or only a checkout Python can now be refused. Use a trusted
  root-owned installation with system Python, or use the user units.
  Both Unix status writers refuse unsafe lock files and preserve their contents.
  [Deployment](docs/DEPLOYMENT.md#8-encrypted-backups)

- Added Apple Health as a built-in source. With `HEALTHOS_SOURCES=apple`, import Health app
  ZIP or XML exports from My devices or the CLI. Reimporting preserves existing versions and
  adds missing records. An interrupted import keeps committed batches, and concurrent Apple
  imports and replay are serialized by a shared lock, with a busy upload returning HTTP 409.
  [Apple Health](docs/reference/apple.md#apple-health)

- Added an opt-in Apple Health phone receiver with a dedicated bearer file, exact HTTPS
  endpoint and per-worker limits. It archives the original body once and shares the Apple
  writer lock with file imports and replay. The receiver has yet to be tested with a physical
  phone or a live tunnel. [Apple phone receiver](docs/reference/apple.md#phone-receiver)

- Direct Apple Health readings share the `HEALTH_KIT` source code with the Google relay. The
  relay has priority within that source, and direct readings fill gaps. Sleep fragments from
  one Apple source and channel less than one hour apart form one session assigned to its
  local ending day. [Source precedence](docs/reference/source-precedence.md#apple-health)

- Heart charts keep every sample from the winning reader, including simultaneous observations
  from different devices. The configured source precedence applies with Apple enabled or
  disabled. Apple sleep summaries without an asleep quantity contribute no daily total.

- Apple replay and delivery reconcile obsolete projections after corrections. Daily phone
  step buckets use the source's civil day and replace overlapping timed readings from the
  same device. Revised sleep summaries with the same end count once. Apple SDNN uses
  milliseconds and is identified separately from RMSSD in dashboard responses. Workout
  alternatives require direct overlap with their primary.
  [Apple Health](docs/reference/apple.md#apple-health)

- Apple phone deliveries have separate authorized and unauthorized quotas. Private Apple
  status shows safe delivery counters. File imports reject excessively deep XML records
  and finalize failed receipts while preserving committed batches.

- Apple phone body reception times out after 120 seconds and releases its delivery slot.
  Private Apple status counts stored bodies awaiting processing. The local
  `healthos apple-replay-pending` command processes them using their original headers.
  [Apple phone receiver](docs/reference/apple.md#phone-receiver)

- Online upgrades from v0.2.2 through v0.2.5 translate recognized historical Apple stamps,
  including on installations without Apple Health data. The upgrade preserves intact archives
  in place and stops before writing if the historical stamp or archive fails validation.
  [Upgrade from v0.2.2–v0.2.5](docs/RUNBOOK.md#upgrade-from-v022v025)

- Online SQLite upgrades roll back schema and revision changes together on failure.
  PostgreSQL migration writers take a database-scoped session lock that survives
  concurrent index builds. Managed Compose now checks the restricted application role
  settings before running Alembic. SQLite archive refusals point to the stored definitions
  and the [migration guide](docs/MIGRATIONS.md#sqlite-archive-definition-checks).

- Online upgrades that run revision `0048` from a core or bridge stamp now refuse partial or
  changed Apple archives before writing. Historical translation and archive adoption on
  PostgreSQL now require all three Apple ID sequences to be logged.

- Cleaned up SQLAlchemy 2.1 usage in the Apple archive and readers. They use result rows
  directly, and archive writes prepare required fields before queries that may autoflush.

- Explicitly disabled FastAPI's built-in OpenTelemetry, including automatic exporter setup.

- Updated FastAPI 0.141.1 → 0.163.1, asyncpg 0.31.0 → 0.32.0, pytest-asyncio 0.26.0 → 1.5.0,
  ESLint 10.13.0 → 10.15.0, Playwright 1.64.1 → 1.65.1, Marked 18.0.14 → 18.2.1 and
  DOMPurify 3.4.17 → 3.4.18. The frontend build image and CI pin Node.js 24.22.2 → 26.13.1.
  The uv image and CI pin uv 0.13.6 → 0.13.9. Dependabot ignores Python image major and minor updates.

- The 3D body on the overview page is now one of two new realistic figures, male or female, in
  place of the MakeHuman figure; only the shown figure is downloaded (about 0.93 MB or 1.15 MB
  instead of 1.43 MB). Each figure maps height, weight, body fat and muscle onto its own basis, with
  each shape's weight taken from its measured volume; the mapping is approximate and keeps the
  lean-and-untrained corner and the woman's most muscular shape within believable limits. The
  figure casts a floor shadow but no shadow onto itself. The figure asset budget now counts both
  files (ceiling raised to 2,680,000 B). Both figures and their textures are covered by the
  project's MIT licence, including for commercial use ([licence note](frontend/public/models/LICENSE.md)).

- The profile has a sex field: `Kadın`, `Erkek` or `Belirtilmedi` (not set), under the body figure
  on the overview, stored on the server and shared by every device (`GET`/`PUT /api/profile`). A
  fresh installation has no answer and nothing guesses one. It picks the body figure (male while
  not set). `HEALTHOS_PROFILE_SEX=male|female` answers it at deployment, for an installer; it is
  applied at start-up only while the profile has never been answered, so a choice made in the
  dashboard is never replaced ([configuration](docs/reference/config.md)).

Upgrade notes:

- Migration `20261120_0042` adds the single-row `user_profile` table and nothing else: no
  existing table is read or locked, so it takes moments. Downgrading past it is refused once the
  profile has been answered ([notes](docs/MIGRATIONS.md#user-profile--20261120_0042)). The
  migration, its tests and the integration suite ran on PostgreSQL 17; the full unit suite did not
  run there.

## [0.2.5] - 2026-11-17

Past weeks, months and step history pages load far faster when the database is cold, and the step
history no longer times out on a large archive. Everything here was merged after v0.2.4 was
published.

Upgrade notes:

- Migration `20261116_0041` adds six small partial indexes, built `CONCURRENTLY` (writers are not blocked, each table is read twice; on a 10-million-row archive on rotating disks expect minutes). Then it adds statistics on the long-step expression and runs `ANALYZE raw_health_data` once (a minute or two on rotating disks). Do not deploy while the nightly backup runs: a build is never started while another client session holds a transaction open, and the upgrade then leaves the indexes for later with a `WARNING` and their statements, one per line; until they are built the views are as slow as before, and `healthos verify` names each one ([notes](docs/MIGRATIONS.md#reader-indexes--20261116_0041)).

- With the shipped Compose file, `docker compose up -d` stops the running app before the migration service starts, so the app and the webhook are down for as long as the migration takes. Plan the upgrade as downtime.

Not proven: migration `20261116_0041` was measured only on a copy of a production database (about 32 minutes of index builds there, with rotating disks simulated) and has since run once on a production database; its final form did not run end to end on that copy. The corrections made after review (the old one-part step window while the long-step index is missing or invalid, the long-step statistics and `ANALYZE`, the `healthos verify` notes for the six indexes) were not measured at full size. The full unit suite has not run on PostgreSQL 17: the integration suite and the related unit tests ran there before those corrections, the corrections on PostgreSQL 16 only.

- The maintainer's pre-push hook accepts the snapshot on a candidate branch named after its
  version (`github-main:snapshot/vVERSION`), with the same CI gate receipt and secret scan as a
  push to `main`. The `main` ruleset refuses a commit that hosted CI has not passed, so the direct
  push the hook allowed before could no longer publish a snapshot
  ([development notes](docs/DEVELOPMENT.md#continuous-integration-and-releases)).
- Step history (`GET /api/dashboard/history?metric=steps`) no longer times out on a large
  archive: its first and last valid days are found from windows at the two ends of the archive
  (four days, doubled until a valid day is complete inside them) instead of reading every step
  payload, which exceeded the 60 s statement limit on rotating disks. The bounds are unchanged; a
  row whose indexed interval disagrees with its payload falls back to the full read. No migration.
- Past weeks, months and step history pages read far fewer pages when the database is cold
  (`GET /api/dashboard` with a past `end_date` or `days=31`, `GET /api/dashboard/history`). A
  past step window is now a closed range of the freshness index, plus the few intervals longer
  than a day from an index of their own; before, it fetched every step row up to today and
  dropped most of them. Supersession probes of every type but heart rate use a covering index
  of that type's links, and the link's holder is found by its key; Garmin, FIT and sample rows
  of heart rate, steps, SpO2 and HRV come from partial indexes instead of a scan of the day's
  Google rows or of the whole table. On a copy of a 10-million-row archive with rotating disks
  simulated, cold: a past week about 51 s → 14 s, a month 66 s → 24 s, an older step history
  page 56 s → 14 s, today's dashboard 15 s → 8 s; the responses are unchanged. The coverage
  panel's exclusion counts use the same link index, but its first page still reads every
  record of four large types cold (about 77 s, no single statement over 18 s). Migration
  `20261116_0041`.
- `healthos verify` describes a holder row that is in turn superseded by another row as a two-link
  chain; the earlier wording ("superseded themselves") read like a row superseding itself. The
  check is unchanged.

## [0.2.4] - 2026-11-15

A personal plan page, Garmin workout tracks with a map and charts, and a location guard for the
public snapshot. 0.2.3.1 was an unpublished interim number; its changes are listed here.

Upgrade notes:

- Migrations `20261115_0037` to `20261115_0040` only add tables; the track tables are disposable read models rebuilt from the archived FIT files ([notes](docs/MIGRATIONS.md)).
- After upgrading, run `python -m app.cli.garmin_activity_files --limit N` to fetch the original files of earlier Garmin workouts and `python -m app.cli.garmin_tracks --rebuild` once to derive their tracks.
- The map basemap is optional and never downloaded for you: cut your own region to a PMTiles file and set `MAP_TILES_FILE` ([maps](docs/reference/maps.md)). Without it the route is drawn on its own.
- Import a plan with `python -m app.cli.plan_import <file.json>` ([plan](docs/reference/plan.md)); the repository ships only a fictional example.
- The initial heart projection fill is one ordered pass instead of one query per hour: `python -m app.cli.heart_backfill` now fills the whole horizon by default (`--hours N` still bounds a run), reads the archive sequentially, refuses to start without free space for PostgreSQL's temporary files (about 1.4 times the raw table), prints counts every 30 seconds and stops cleanly at a committed hour on Ctrl-C or `SIGTERM`; running it again resumes, also over packets written by 0.2.3. Run it outside the nightly jobs and the backup ([heart projection](docs/reference/heart-projection.md)). The 0.2.3 note said the fill runs newest hours first; it runs oldest first, and only the scheduler's repair takes the newest dirty hour first.
- The flat `app.services.<module>` import aliases (deprecated since 0.2.2.1) are removed. `scripts/backup.sh` and the systemd backup unit already use the package paths; your own scripts that import or run, for example, `app.services.backup_files` must switch to `app.services.operations.backup_files` ([architecture](docs/ARCHITECTURE.md)).

Not proven: the basemap with a real regional PMTiles file (tested with a synthetic one); Garmin file history older than 90 days; the webhook catch-up and the scheduled catch-up against the real Google API.

- Open a workout with a track on the Sports page in its own detail view: the route on a map with start,
  finish and lap boundaries, charts of speed or pace, heart rate and elevation (other channels
  only when recorded) on a time or distance axis with timer pauses, summary cards and the lap
  table; chart and route share one cursor, also from the keyboard. The basemap is the operator's
  own PMTiles file (`MAP_TILES_FILE`, `GET /api/map/tiles.pmtiles` with byte ranges, overlay
  `docker-compose.map.yml`); without it, outside it or without WebGL2 the route is drawn on its
  own. Adds MapLibre GL JS 6.18.0 and PMTiles 4.5.0, loaded only with the map; the Sports page
  now loads with its first visit, so the first page load is smaller (docs/reference/maps.md).

- Serve a workout's FIT track at `GET /api/dashboard/workouts/{id}/track`: summary, laps with
  sample positions, timer events and equal-length sample columns in SI units, streamed with
  `no-store`; `max_points` (100–50,000) thins deterministically with per-channel LTTB that keeps
  the ends and lap boundaries. Workout rows gain `has_track`; a listed workout without a track
  answers `{"track": null}`, another source `404`. Manual uploads are linked to their workouts
  in a disposable read model (migration `20261115_0040`); run
  `python -m app.cli.garmin_tracks --rebuild` once after upgrading to link earlier uploads.

- Derive Garmin FIT tracks (columnar samples, laps, timer events and summaries) once per
  FIT content and method from downloaded and manually imported originals, as a disposable
  read model (migration `20261115_0039`); a projection failure never undoes the archived
  file. Add a seeded synthetic track generator and the resumable, count-only
  `python -m app.cli.garmin_tracks --rebuild` command.

- Archive original Garmin activity FIT files after list pulls, with bounded ZIP validation,
  append-only content versions, permanent 404/410 evidence, per-list-version `invalid`
  results for refused bodies (reason, digest and size only) and paced, resumable downloads.
  Add the count-only `python -m app.cli.garmin_activity_files --limit N [--dry-run]` backfill;
  `/health`, Garmin status and device status expose downloaded/pending/unavailable/invalid counts.
  Migration `20261115_0038` and whole-database backups preserve every file and outcome.
- The public snapshot and `make verify` reject coordinates in text files: decimal
  latitude/longitude pairs (named or bare), FIT semicircle and E7 integers next to their field
  names, GeoJSON/KML `coordinates` and encoded polylines. Only invented positions inside a small
  box around 0° N 0° E pass; findings show the path, line and kind, never the value. PRIVACY and
  CONTRIBUTING state the location-data rule.

- Add a lazily loaded Plan page with daily meals, recipes, shopping totals and shared check marks,
  training progressions, measurement shortcuts and assumptions. Program dates and shopping state
  save optimistically with rollback on failure. Previews use only the fictional example document.

- After a processed Google webhook, HealthOS also fetches the data type's incremental window (the last successful sync minus the type's safety window, up to now), at most once per type per 30 minutes and only when no completed fetch already covered it. A record uploaded late, outside the range Google keeps naming, no longer waits for the six-hour reconciliation ([webhooks](docs/reference/webhooks.md)). A failed catch-up does not change the notification's outcome.
- Add a strictly validated private plan document, append-only version storage, local JSON import
  and authenticated plan/state API; migration `20261115_0037` preserves every earlier version.
- Devices (`GET /api/devices`) no longer times out on a large archive: the Garmin source's newest
  record time walks back from the newest rows of the last 30 days on the timestamp index and
  stops at the first current, non-quarantined row, instead of checking every Garmin heart sample
  (about 28 seconds on 10 million rows and rotating disks); the result is unchanged. A source
  silent for longer still gets the exact whole-archive maximum. No migration.
- The dashboard (`GET /api/dashboard`) answers in under a second once the database is warm, and
  reads about half as many pages when it is cold. The application's pool now opens its
  connections with JIT off: the readers' per-row eligibility subqueries pushed planner cost
  estimates past the JIT thresholds, and on two cores each such statement spent 0.6-1.0 s
  compiling for milliseconds of work (about 6 s of a 6.8 s request on a copy of a 10-million-row
  archive). The Google step and sleep windows also bound their raw rows from below through the
  existing `ix_raw_health_data_type_freshness` index instead of reading every older interval of
  the type; the selected rows are unchanged. The coverage panel (`GET /api/sync/coverage`)
  gains the same JIT saving. No migration.

- Google data no longer depends on webhooks for freshness. A scheduled catch-up (job
  `scheduled-catch-up`, every 5 minutes) fetches each data type's incremental window on a timer:
  frequent types (heart rate, sleep, steps, ...) every `CATCH_UP_FREQUENT_MINUTES` (15), the
  others every `CATCH_UP_OTHER_MINUTES` (120), staggered and one type at a time. A type covered by
  a recent fetch (a notification's catch-up, a reconciliation) costs no request, a busy type is
  tried on the next tick, and credential or transient Google failures pause it with a doubling
  delay instead of repeating. Reconciliation fetches each type in windows of
  `RECONCILIATION_SLICE_DAYS` (7) and releases the type's lock between them, so a notification
  waits for one window, not the 90-day pass, and a due catch-up runs between windows.
  `/health` reports `webhook_silent` (and `healthos webhook-status` its evidence, the panel the
  state `missed`) when no notification arrived for `WEBHOOK_SILENT_AFTER_MINUTES` (120) while the
  catch-up kept finding new records (docs/reference/sync.md#scheduled-catch-up).
- Ship third-party licence notices: `THIRD_PARTY_LICENSES.md` (licence, copyright lines and full
  text of every library in the interface build) is generated from the installed packages by
  `scripts/third_party_licenses.py`, checked against `frontend/package-lock.json` in `make verify`,
  and copied into the build and the Docker image. The workout map credits Protomaps beside
  OpenStreetMap.

## [0.2.3] - 2026-11-14

Everything merged since v0.2.2.1. This closes the fifth hardening pass; it follows the four-part
interim release and returns to a three-part version.

Upgrade notes:

- Migration `20261112_0035` adds Garmin time evidence and `20261114_0036` adds the Google heart projection (`google_heart_hours`, `google_heart_projection_state`, `google_heart_pending`). Both run in the `migrate` service, only add tables and triggers, change no existing row and refuse a downgrade that would discard their contents ([notes](docs/MIGRATIONS.md)). `20261114_0036` takes its locks with a five-second timeout and fails cleanly instead of queueing behind a long transaction.
- The heart projection is filled on request: `python -m app.cli.heart_backfill --hours 168` (resumable, oldest hours first). Until it reports `ready`, the dashboard reads heart rate from the raw archive exactly as before ([heart projection](docs/reference/heart-projection.md)). Its effect on PostgreSQL 17 with rotating disks has not been measured, so the production performance target remains unverified.
- Upgrading directly from v0.2.2 still pauses Google sync until you use "Connect Google" once for fresh consent; records and backups are kept ([steps](docs/RUNBOOK.md#upgrade-from-v022)).
- `/health` answers `503` with `HEALTH_DATABASE_UNAVAILABLE` (`error_type=read_timeout`) when its database read exceeds the limit. `/api/status` and the other browser read routes answer `504`.

Reading and performance:

- Browser read requests carry a database statement time limit; a streamed response that reaches it also ends as `504`. The limit lives in the database layer and the HTTP mapping in `app/api/read_limits.py`.
- The dashboard heart chart reads hourly packets of original samples instead of rescanning the raw archive. Measured write overhead with the projection triggers: steps +6 %, heart insert +8 %, heart correction +23 %.
- History bounds for steps, sleep and heart rate come from displayable daily values and are cached per archive snapshot, so they are recomputed only when the archive changes.
- Garmin daily, intraday heart, sleep and workout reads, Google daily, heart and sleep reads, Umay coverage, canonical day and manual profile reads no longer buffer whole archives or repeat per-day queries; memory use is bounded and tested on SQLite and PostgreSQL.

Correctness:

- Negative, non-finite and out-of-range values in Garmin, Google and Umay steps, sleep, heart rate, HRV, oxygen, respiration, VO₂, energy, distance, weight, height, body fat and workout durations are kept in the archive but no longer shown as valid measurements, and an invalid primary field is not replaced by an alias.
- The coverage panel judges invalid step and sleep records the way the dashboard does, counts weight from the raw table, judges sleep per day and reads only the Google archive for Google sleep.
- Google daily values and the heart chart choose platforms by source priority without mixing them; concurrent contradictory profile measurements are kept.
- The step chart distributes daylight-saving changes that do not fall on the hour; multi-day workouts join the heart source window; FIT compressed timestamps survive unknown messages; JSON number tokens keep their sign and very small negatives no longer render as zero.

Documentation and repository:

- The README went from 327 to 144 lines; setup, Garmin, troubleshooting and screenshot detail moved under `docs/`. New banner and social preview images replace the PNG files.
- Preview fixtures are consistent per date, and `frontend/preview/shoot.cjs --readme` takes the README frames (English, 2x).
- Published tests no longer import files that are excluded from the published tree.
- The Umay dialog breakpoint is aligned to 900 px.

Not proven: the heart projection on PostgreSQL 17 or rotating disks; any ruleset on `main` (none is applied); real phones, Safari and screen readers.

## [0.2.2.1] - 2026-11-13

The first interim release toward 0.2.3. It covers everything merged since v0.2.2; interim
releases use four-part versions (`0.2.2.N`, tag `v0.2.2.N`), and the frontend manifest writes the
same number as `0.2.2+N`.

### Fifth hardening pass, November 2026

Security and upgrade notes:

- Production refuses a PostgreSQL superuser connection unless `HEALTHOS_ALLOW_SUPERUSER_UNTIL` grants at most 30 days of migration time. Configure `POSTGRES_APP_USER` and `POSTGRES_APP_PASSWORD`; role provisioning rejects membership in owner or privileged roles. `/health` reports temporary superuser grace.
- The dashboard uses `healthos.localhost`. A page request on plain `localhost` or `127.0.0.1` is redirected there before the login form appears, so the key is entered once, unless `APP_PUBLIC_URL` explicitly selects another origin; a `POST /login` on the plain address returns `409` with a link, sets no cookie and records no login. API calls, health checks, static files and the Google OAuth paths are not redirected. The default `GOOGLE_REDIRECT_URI` is now `http://healthos.localhost:8000/auth/google/callback`: register it in the Google Cloud Console before relying on the default, or keep an explicit `localhost` value in `.env`. An explicit `localhost` callback still uses a single-use handoff without a second UI login.
- Tokenless development requires a loopback client peer. A loopback listener alone no longer admits a forwarded remote client.
- The Umay bridge permits account/config reads once per connection before thread creation and returns only required fields, excluding account details and host paths. Identical successfully processed webhook deliveries are suppressed for 24 hours without database writes.
- Production validates database password strength, the HTTPS Google API origin, Fernet roots and exact `APP_ENV` values at startup.
- The secret strength rule no longer rejects the random hexadecimal output of the documented key generators because of chance letter repeats; words repeated behind changing numbers or separators are still refused.
- Retired Google token roots in `GOOGLE_TOKEN_ENCRYPTION_KEYS_OLD` are validated but never used to read tokens, and startup warns when the setting is filled. After upgrading from v0.2.2, and after any change of `GOOGLE_TOKEN_ENCRYPTION_KEY`, Google sync pauses until you use "Connect Google" once; records and backups are kept. If a root key or database dump leaked, revoke HealthOS access at Google before rotating ([steps](docs/RUNBOOK.md#upgrade-from-v022)).
- A Garmin key file with looser permissions logs a startup warning and adds the `/health` reason `garmin_key_file_permissive`; a later release will refuse to start with it.
- Migrations `20261111_0030` to `20261112_0034` add append-only Garmin tables (record observations, heart sample sets, completed daily and activity results) and a singleton table for normalization status. They run in the `migrate` service, only add tables, change no existing row and refuse a downgrade that would discard their contents ([notes](docs/MIGRATIONS.md)).
- The removed command alias `health-mirror` and two unused Compose drafts, `docker-compose.windows.yml` and `docker-compose.linux.example.yml`, are gone. Before upgrading, run `grep '^COMPOSE_FILE=' .env` and drop those two file names from the value if present; otherwise Compose stops on the missing file. Scripts must call `healthos`. The unused `CLOUDFLARE_TUNNEL_TOKEN` line left `.env.example`.

Deployment and publication:

- Application, migration and role provisioning share one project image; only the application service builds it. Google setup preserves existing Compose overrides and Garmin key mounts.
- The backup timer runs at 03:30 UTC. Deployment documents the detailed and application-visible status files, Debian prerequisites, and a copyable systemd override for a separate backup disk.
- The deployment and backup path was verified on Debian 12 on 11 November 2026, including restore drills, Compose smoke and the real backup unit; Debian 13, Google consent, the public tunnel and Umay were outside that run.
- Windows instructions match the supported CLI, application-role password and empty compatibility override. The ufw example restricts Compose-source access to Docker bridge interfaces.
- Public snapshots exclude operational runbooks and the maintainer's branch guide regardless of renamed files. Built-in privacy checks work without local configuration, allow local pattern overrides, and report matching paths without file contents. Public references use contributor guidance, private plan filenames use a generic test pattern, and maintainer publication tools stay outside image builds.
- Releases no longer overwrite existing assets. Release guidance requires independent review and environment approval instead of permanent ruleset bypasses.
- Tool requirements: `uv` must be 0.13.6 or newer within 0.13 (`>=0.13.6,<0.14`; the image uses 0.13.6), and CI and the image share Python 3.12.16. The frontend build uses Vite 8.3.8, which closes the two high advisories in the build tooling, and the clock tests use the pinned `time-machine` package.
- `make env` creates a private `.env` (mode 600) from the template with three generated secrets and never overwrites an existing file; the quick start also prepares the backup status directory before Compose starts.
- `backup.sh` checks the host Python before running, and `restore.sh` reads the backup settings file (`BACKUP_ENV_FILE` or the default path), accepts a relative key path and refuses to start when the PostgreSQL volume lacks free space for a copy of the live database. When the backup helper cannot run, `/health` reports `backup_failed` instead of an old success.
- Release tags may have four parts (`v0.2.2.N`, N at least 1); `make bump-interim` and `make bump-target VERSION=X.Y.Z` advance the five version files and open a new Unreleased section, and refuse to run while one is open.
- CI checks workflows with actionlint and ShellCheck (a finding fails the required summary and stops publishing), and the scheduled audit fails on build-tool advisories. Publication checks stop on exported data files, known file signatures and JSON over 100 KB unless an exact reviewed path and SHA-256 allows it, and never print their contents.
- CI combines SQLite and PostgreSQL coverage under the existing total/security floors and preserves measurement copies. The required bridge boundary job exercises 24 transport cases with a synthetic CLI; real-CLI verification remains separate.

Added:

- `healthos import-fit PATH` and `POST /api/imports/garmin-fit` import a FIT activity file from Garmin or another maker (at most 8 MiB, no Garmin account needed); the result is counters only, importing the same file again adds no duplicate workouts, and an invalid file or failed write leaves nothing behind. A file whose field types do not match the FIT profile is refused.
- Sample data: `healthos demo` loads about 90 days of synthetic data for an invented person (`--remove` deletes it again). An installation without a working source offers **Örnek veriyle dene** in the overview and in Sistem; while it is shown a banner on every page says so and offers **Örnek veriyi kaldır**. Loading is refused once the archive holds Google or Garmin data ([details](docs/reference/sources.md#sample-data-örnek-veri)).

Garmin and data reliability:

- The metric history reaches every page of the Garmin archive. Corrected or re-appearing Garmin content updates the current view: a corrected heart-rate sample, daily value or activity no longer leaves the old value or sport visible. Days left half processed outside the normal window are completed in bounded transactions.
- Malformed Garmin responses (bad lists, JSON errors, repeated activity pages) are no longer counted as a successful pull; over-long durations, duplicate heart-rate timestamps, truncated activity ids and a malformed `Retry-After` header or token expiry no longer stop or corrupt a sync. Token exchange retries are bounded, and a response that echoes the bearer token or key is refused and archived with that value masked.
- After ownership of a data kind is lost, no further raw or normalized write is made. A normalization failure is stored in its own status and degrades `/health` and `/api/status` with `garmin_normalization_failed` until a later normalization succeeds.
- FIT activities from other makers are accepted as their own FIT source, and the activity history no longer runs an extra query per day.
- Webhook notification queries cover at most 256 windows, coverage evidence over long ranges is read in bounded pieces, and webhook key-set downloads are limited to one per 60 seconds and 64 KiB. Two different manual values for the same moment are shown as a conflict in the profile, not silently resolved.

Interface and frontend quality:

- Minute refresh preserves an open monthly history or coverage view and repeats only the submitted coverage selection; returning to a hidden tab refreshes immediately.
- Garmin-only connection and System panels show pull state, explain unavailable manual sync, and list Garmin data types. Source names and server error messages follow the interface language.
- Failed loads offer one retry, disable unavailable sync/export actions and clear stale profile values; initial loading has an explicit indicator.
- System status/count columns and mobile dates stay visible; history day labels, 200% text step cards, short-phone rows, pointer targets and the Umay button preserve usable space without page scrolling. Transfer and coverage text is simpler.
- Text overflow/collision checks measure visible text in both languages across viewport and text-size matrices. Build budgets document the baseline and 5% target headroom while retaining historical ceilings; shared width breakpoints preserve compiled CSS.
- The login page offers Turkish and English; without a saved choice the interface, too, uses the browser's language (Turkish or English, English for any other). A failed login keeps the chosen language and the safe return address.
- Forms record measurement and workout times in the time zone chosen under **Görünüm** (a skipped daylight-saving hour moves forward, a repeated hour takes the earlier one); **Kaydet** and **İptal** stay visible in the workout form; the measurement list says it shows the newest 100 entries.
- A dashboard load error is no longer hidden by a sync error in the same round, and cards that could not refresh show the time of their last good data.
- On phones the overview opens with the Steps card and the 3D body model loads only when Profil is shown; history rows fit narrow and landscape phones and at 200% text, and checkboxes and radio buttons have at least a 24 by 24 px target on desktop.
- Explicit JSDoc `any` escapes are replaced with data/DOM/figure contracts. Preview captures use fixed viewports, languages, clocks and preferences; hidden or stationary figures release their animation loop.

Documentation:

- Flat `app.services.<module>` imports raise a `DeprecationWarning` and are planned for removal in 0.2.4; use the sub-package paths. Contributors also have guards for layer directions, sub-package edges and session-lock cleanup.
- Security reports go to the private reporting form; public issues are for non-security bugs. Operational examples pass tokens through standard input instead of process arguments.
- A security policy records reporting, supported-source status, privacy and design boundaries. Architecture and bridge details share one canonical document with compatibility links; the layer map reflects implemented dependencies and guard coverage.
- Installation and runbook checks use current backup health metadata instead of relying on a potentially stale legacy success. README includes the existing-installation migration path, and verification status statements carry dates.

### Fourth hardening pass, November 2026

Upgrade notes:

- Production now wants secrets as strong as generated ones: `APP_UI_TOKEN`, `GOOGLE_HEALTH_WEBHOOK_AUTHORIZATION` and a configured `CODEX_BRIDGE_TOKEN` need at least 32 characters and no common password ([rule](docs/reference/config.md#secret-strength)). A secret that passed the previous 16-character rule stops startup with a message naming it; `HEALTHOS_ALLOW_LEGACY_SECRETS=true` keeps it, with a warning at every start, until you replace it. The bridge launcher applies the same rule.
- The bridge launcher accepts as `CODEX_BRIDGE_BIND_HOST` only loopback and Docker bridge addresses (`docker0`, Compose `br-*`); any other address needs `CODEX_BRIDGE_ALLOW_NON_LOCAL_BIND=1`.
- Bridge service: keep the Python that `uv` downloads inside the checkout, `UV_PYTHON_INSTALL_DIR=/opt/healthos/.python uv sync --frozen --no-dev`, and reinstall the unit. A copy in a home directory is hidden from the service; the new unit names this fix in the journal instead of failing with a bare `203/EXEC` ([steps](docs/DEPLOYMENT.md#9-optional-the-umay-bridge)).
- `/health` may list `backup_missing`, `backup_failed` or `backup_status_unreadable`; `status` does not change. `webhook_notifications.status` may hold the new value `interrupted` (no schema change), which `healthos webhook-status` counts.

Security:

- The bridge's connections ignore proxy environment variables. Connections that have not shown the bearer wait in their own queue of 16 (the oldest is dropped when it is full) for at most 5 seconds, and a TLS handshake gets 5 seconds, so they cannot lock the chat out.
- Garmin responses are read under byte and time budgets: 64 MiB on the wire, 32 MiB decompressed, 1 MiB for the token exchange, 120 seconds per body. A refused body is archived as incomplete, not parsed and not retried ([details](docs/reference/garmin.md#garmin-connect-personal-api)).
- Umay's answers keep a link only when it points to this site; a link elsewhere becomes plain text ([Privacy](docs/PRIVACY.md#umay-and-openai)).

Data and reliability:

- Flagging the same measurement concurrently records one event, not several.
- The history page reads only the metric it shows (heart rate: about 88 MB of reads down to 1.5 MB on a synthetic archive).
- `POST /backfill/start` while the same selection is running joins that run instead of starting another.
- The single-run lock no longer names a process that holds a lock in another database.
- Google and Garmin implement one typed provider contract; incremental sync and backfill share one page cycle; an interrupted webhook element has its own status and archive scans read in pages; the choice of database dialect lives in one module, and the application installs only the PostgreSQL adapter (SQLite stays a test fixture). Runner #336 to #339.

Deployment and backups:

- `make compose-smoke` does not read `.env` and removes only the images it built.
- PostgreSQL gets 60 seconds to stop.
- Upgrading an earlier install that is still empty no longer stops at `provision-app-role` when an app start is recorded in it.
- The Sistem page shows **Son yedek**; `/health` reports `last_backup_success`.

Interface:

- Error, empty-archive and notice states no longer make the main page scroll; the browser checks also measure `main` and the visible page.
- A part of the page that cannot load shows an error screen with a reload button; if the English text fails to load, the page opens in Turkish with a notice.
- At 200 % text the selected day stays in the top bar; **Ölçüm ekle** is visible in an empty archive.
- Without Google, the Sistem page hides the Google panels and the empty-state button matches the setup.
- The frontend type check runs in full `strict` mode with an empty baseline.

Quality:

- New `e2e` CI gate, required by `summary`: `make test-e2e` drives the built frontend against the real app and PostgreSQL ([development](docs/DEVELOPMENT.md#validation)).
- The release and CodeQL gate tests run the workflow steps themselves.
- A weekly run in random order (`make test-order`, in `clock.yml`).
- `audit.yml` and the development guide say that a Vite advisory can reach the shipped bundle.

Not proven: any GitHub-hosted or `x64` run (`e2e` ran under `act` on `arm64` only), `release.yml`, the fifteen opt-in real-CLI tests, the bridge's full start with the real CLI under the new unit, Debian, real phones, Safari and screen readers. The 200 % step of the viewport matrix failed once in three `act` runs and could not be reproduced.

### Final hardening pass, November 2026

Upgrade notes:

- Restart Umay's bridge after updating: its front now passes only the chat's seven RPCs, and an older front keeps forwarding everything until it is restarted (the chat refuses to use it). From now on a change to the persona, health-tool schema, filter or policy needs a restart: the bridge fixes them at start, and the chat refuses a bridge verified under another version ([steps](docs/RUNBOOK.md#update-the-application)).
- Reinstall the backup units and run `daemon-reload`: the new unit reads the deploy user's `.env` through `LoadCredential=` (systemd 247+) and takes `backups/` and `backup-status` for root on every run. After that, reading `backups/` needs `sudo`. Hosts with a custom checkout or backup paths must also adjust `LoadCredential=` and the `chown` ([details](docs/DEPLOYMENT.md#8-encrypted-backups)).
- A mistyped `GARMIN_API_KEY_HOST_FILE` now stops `docker compose up` instead of making Docker create a root-owned directory.
- `/health` may report `degraded` with a Garmin reason it did not report before; `garmin_pull_uninitialized` is expected until every kind has succeeded once.

Security:

- Umay's bridge front terminates the WebSocket and passes only the chat's seven RPCs, in their exact shape. `command/exec`, configuration writes and any other thread, reachable with the bearer before this (reproduced on the real CLI 0.161.0), are refused; replies to the app-server's requests are filtered too.
- Dashboard inputs with NUL, invalid Unicode, UTC overflow or oversized numbers get a `422` instead of a `500`. Login attempts log a fixed `LOGIN_ATTEMPT` event with only the client class and the result. The secret strength check catches repetition hidden behind changing numbers or separators.

Deployment and backups:

- The scheduled backup works with the documented `.env` ownership, its capability set still empty, and `/health/backup` updates after a timer run. `make test-backup-unit` runs the unit under real systemd.

Database and reliability:

- A data-losing downgrade is refused at one point for every revision, including `alembic downgrade base` with rows present ([notes](docs/MIGRATIONS.md#downgrades-that-would-lose-data-are-refused)).
- Webhook deliveries wait for a free slot instead of counting as running (six concurrent deliveries: all six finish, was two), and the new `webhook-unfinished` job finishes what a shutdown left behind, every five minutes.
- Each Garmin kind has its own PostgreSQL ownership: a first-row race and stale writers are gone, and a CLI backfill makes the scheduled pull wait for that kind. Garmin normalization runs in seven-day transactions.
- Garmin health is on `/health` and `/api/status` (last success, fixed error code, lag, three reasons). Failed pulls report; automatic recovery stays Google's.
- Sync and webhook errors carry a typed HTTP status and error code instead of parsing message text, and parameter stacks became value objects (runner #328, #329 added tests for uncaught mutations).

Interface:

- Polling keeps scroll position, open rows and focus; live regions are written only when they change.
- The Sistem page is four groups that fit the screen, with tabs on small screens. With desktop Umay open, Tab no longer stops on hidden controls.

Quality and repository:

- Preview fixtures are compared with real API responses, and a real drift (a measurement `value` that was a number in the fixture) was fixed. A release image is compared with the one the smoke job tested, and `publish` runs in the `release` environment.
- The clock matrix works again, and a broken harness now fails the blocking `verify` job (`make test-clock-preflight`). Event-loop tests count loop turns instead of wall-clock time; cancellation-budget tests wait for the archive write. `codex_runtime_rpc.py` counts toward coverage.
- Frontend functions are limited to 60 lines and complexity 10, and `tsc --strict` errors went from 469 to 9 (all three.js typings).

Not proven: any run on GitHub-hosted runners or `x64` (`act` is `arm64`, and skips CodeQL and `smoke`, which were run by hand on the host); `release.yml`, the `release` environment and attestation; a real ChatGPT turn through the filtered front (run with the real CLI and a synthetic provider); Linux and systemd for the bridge; the fifteen opt-in real-CLI tests in this combined tree; a real Garmin account; real screen readers and phones; Debian (the deployment guide was followed on Ubuntu 24.04). `npm audit` over the build tooling reported six advisories at the time (two high, vite); Vite 8.3.8 in the fifth pass closed them. The 8 MiB frame limit of the bridge front is a judgement, not a measurement.

### Second hardening pass, November 2026

Upgrade notes:

- Umay's bridge now needs one restart after updating: the app connects only over TLS 1.3 to a certificate pinned to `CODEX_BRIDGE_TOKEN`, and refuses an old plain bridge with a clear message. `.env` stays as it is (`ws://` is dialled as `wss://`). See [bridge upgrade](docs/DEPLOYMENT.md#9-optional-the-umay-bridge).
- A new, empty database now stops at `provision-app-role` without `POSTGRES_APP_USER` and `POSTGRES_APP_PASSWORD` (`POSTGRES_ALLOW_OWNER_RUNTIME=1` overrides it). Existing archives keep running as the owner, with a startup warning and a `/health` reason.
- Production now refuses weak secrets beyond length and one repeated character ([strength check](docs/reference/config.md#secret-strength)). A token that passed before can be refused now.
- Upgrading from v0.2.2 works: the empty revision `20261107_a001` and the merge `20261109_0029` join its database to this tree, and its `apple_*` data is untouched ([path](docs/RUNBOOK.md#upgrade-from-v022)).

Security:

- Umay's bridge proves its identity with TLS; an impostor on its port gets neither the bearer token nor a message.
- Login is throttled across the whole application (`429` with `Retry-After`); logging out closes an open Umay chat immediately; health responses are `no-store`.
- Plain `localhost` and `127.0.0.1` sessions last 24 hours, `healthos.localhost` and HTTPS stay at 30 days, because a cookie cannot be scoped to a port.
- The login redirect is rebuilt from validated parts so code scanning can see it, and a table of hostile `next` values (backslash, encoded and control-character spellings) is tested end to end.

Deployment and backups:

- `healthos verify` no longer reports tampering after an honest restore and still catches a real change; a false guard warning after restoring a live archive is gone.
- `make backup` reads `/etc/healthos/backup.env`, runs with `sudo` when it must, and matches the timer. `make restore` needs `BACKUP_AGE_IDENTITY` or a key file for `.age` files.
- The app container receives only the settings it reads; `.dockerignore` and `.gitignore` exclude `secrets`.
- The development override really publishes PostgreSQL on `127.0.0.1:5432`.

Reliability:

- A run waiting for its turn no longer holds up other data types' turns, and write collisions retry with jitter. The connection pool grew to `3 × SYNC_CONCURRENCY + 3` (9 at the default).
- A real backup and restore round trip is tested against PostgreSQL 17.

Interface:

- A server error is no longer shown as an empty archive; pages have their own address, so Back, Forward and reload work; about 456 KB less to download on a phone; heart rate is shown as "atım/dk".
- Layout follows the browser's font size; charts are at least 40 px tall on laptops; the history panel drags on landscape phones; one retry control per failure.
- ESLint size limits and a `tsc --strict` ratchet for the frontend.

Quality and repository:

- CodeQL and a Compose smoke run block CI; daily dependency audits, a weekly clock matrix; a release verifies its own provenance before publishing.
- The runbook keeps operations only; what each migration changed moved to [Migration notes](docs/MIGRATIONS.md). Facts checked against the code; `README` no longer says the interface is Turkish-only, and Turkish text moved to `*.tr.md`.

Not proven: a real ChatGPT login and turn through the bridge front (run with the real Codex CLI 0.161.0 and a fake login); any run of these workflows on GitHub Actions, the rulesets, `publish` and attestation; a real Garmin account in this pass; real phones, Safari, Firefox and screen readers. About 470 frontend strict-mode errors remain under the ratchet. The clock matrix and a few timing-budget tests failed once each at high machine load and passed alone.

### Hardening and verification, November 2026

Dependency and image upgrades: `certifi` 2026.7.22 → 2026.10.18; `cryptography` 46.0.7 → 50.0.0 (cap
now `<51`, resolving four pip-audit advisories; tokens written with 46.0.7 were read back on 50.0.0 and vice versa);
`dompurify` 3.4.16 → 3.4.17; new dev dependencies `pytest-timeout` and TypeScript 5.9.3; Node build
image 24.21.0 → 24.22.2; Python runtime image 3.12.13 → 3.12.16. Rebuild images and rerun `npm ci`.

Database:

- Migration `20261108_0028`: derived-day invalidation is deferred to commit and applied in key
  order, so concurrent syncs no longer deadlock on the same days; a page transaction aborted for a
  deadlock or serialization failure is retried, four attempts in total (tested on PostgreSQL 16.2, not 17; a
  three-party deadlock with the derived-day builder is still possible and only writers are retried). Large pages write about 12 times
  faster, and Garmin writes no longer invalidate Google days.
- Optional non-superuser application role (`POSTGRES_APP_USER`, `POSTGRES_APP_PASSWORD`, the new
  `provision-app-role` service): the schema owner still migrates, and the append-only triggers are out of the
  app's reach. New installs set it through `.env.example`; existing installs change only after adding both lines ([runbook](docs/RUNBOOK.md#application-database-role)).
  `docker compose exec app alembic upgrade` is no longer the path: use the `migrate` service.

Deployment and security:

- Production refuses a weak or placeholder `APP_UI_TOKEN`, `GOOGLE_HEALTH_WEBHOOK_AUTHORIZATION` or configured
  `CODEX_BRIDGE_TOKEN` (under 16 characters or one repeated character), and a `CODEX_BRIDGE_URL`
  outside loopback or the Docker gateway.
- Google OAuth uses PKCE (`S256`).
- `/backfill/start` and `/sync/*` spend the manual-write budget and return `429` when it is used up.
- CLI failures print only the error class; logs are redacted. Google and Garmin commands now say that
  their source is off (`HEALTHOS_SOURCES=none`), and selecting an uninstalled `apple` logs a warning, adds a `/health` reason and shows "Kurulu değil".
- Compose: `docker-compose.garmin.yml` enables Garmin without editing tracked files (key owned by UID
  10001); `APP_PORT` in `.env` no longer moves the container listener; the Docker user is
  `healthos` (UID 10001 unchanged) and `/health` reports `service: healthos`; Caddy is read-only with dropped capabilities; every
  service has memory and process limits; the backup unit creates `/opt/healthos/backups` itself; systemd units hardened (`backup` 1.9, bridge 3.9 by `systemd-analyze security`).

Interface:

- Every page fits one screen down to 320×256; type follows the browser's font-size preference; 44 px touch
  targets, 12 px minimum text, skip link; empty and error states for Measurements and Overview.
- Full-screen Umay sheet on phones (modal, focus kept inside); history panel resizes by keyboard.
- `main.js` split; a malformed response no longer locks the panel; notices offer **Yeniden dene**;
  WebGL context loss shows a silhouette; English translation complete; data types and dates
  localized; `checkJs` required in lint.

Quality gates:

- CI runs `make coverage-security` and `make test-postgres`, including the whole unit suite on PostgreSQL;
  gates are protected by mutation tests (`tests/test_ci_gates.py`). Release needs a tag matching the
  version, on `main`, with successful CI on that commit, then attests provenance. `make ci-gate`
  records a local receipt the pre-push hook requires; rulesets and CODEOWNERS ship in `.github/`.
- `pytest-timeout` fails a test after 60 seconds; `make test-postgres`, `make test-clock` and the
  `local_sockets` fixture (`HEALTHOS_REQUIRE_SOCKETS=1`) are new. Pyright is `standard`; Ruff `C901` ≤ 24 (lowered to 16 later this month).

Not yet proven: no run of these workflows on GitHub Actions, rulesets not applied, `publish` and
attestation never executed. `npm audit` over dev dependencies reported vite and source-map-js at the
time (production: none); neither is reported since Vite 8.3.8. Tested only in Chromium: real phones,
Safari and screen readers were not. The Apple importer's presence was stubbed.

### Documentation and first run

- `.env.example` now sets `HEALTHOS_SOURCES=none`: a fresh `.env` boots in production mode with
  only `POSTGRES_PASSWORD`, `POSTGRES_APP_PASSWORD` and `APP_UI_TOKEN`. An existing `.env` is not affected; a `.env` with
  the line removed still means `google`, plus Garmin with `GARMIN_ENABLED=true`.
- README: a tested Garmin-only quickstart, and production no longer described as requiring Google.
- New reference page, Sources: what each `HEALTHOS_SOURCES` value does, and what is not in this
  tree. Apple Health is labelled as absent from this tree; `HEALTHOS_SOURCES=apple` accepts the
  value and imports nothing.
- Corrected: migrations run in the one-shot `migrate` service, not at app start; the Umay bridge
  has a shipped systemd unit; `docs/reference/config.md` lists every setting and template variable.
- English: `docs/UI_AUTH.md`, `docs/UMAY_INTERPRETATION.md`, `docs/UMAY_TRANSFER.md`,
  `docs/PERFORMANCE_BUDGET.md` and project planning notes; the dated backfill guide is marked
  as Turkish documentation without changing its contents.

### Version

- `pyproject.toml` is the single version source, and the app reads its version from the
  installed project metadata (`app/core/version.py`); `tests/test_version_agreement.py` keeps
  `pyproject.toml`, `uv.lock`, `frontend/package.json` and `frontend/package-lock.json` in step. The
  declared version is now 0.2.2.1, the first interim release toward 0.2.3.

### Upgrade notes

- The Umay bridge now starts only with a Codex CLI release it has been verified against
  (0.161.0). Before it starts it measures the CLI in an isolated probe (about 15 seconds); with
  another release, or when the probe fails, the bridge stays off and the rest of HealthOS works
  as before. A bridge started by the earlier launcher is not reused: restart it once. The new
  optional `CODEX_BRIDGE_CLI` (absolute path) selects the CLI binary.
- After every HealthOS update, restart the Umay bridge. The chat now compares the running
  bridge's effective settings with the bridge policy (including a fingerprint of the policy and
  probe code) and refuses to open a thread on a bridge that does not match, so Umay stays off
  until the bridge is restarted. The bridge no longer inherits the operator's environment: only
  an allow-list plus proxy and CA variables reach it, and its home is `healthos-bridge/home`.
- Development: `pytest-cov` and `pytest-xdist` are new dev dependencies (`uv sync --extra dev`).
  `make test`, and so `make verify`, runs the unit tests in parallel; `pytest -q -p no:xdist`
  runs them in one process.
- Development: the interface has a linter, `cd frontend && npm run lint` (ESLint with
  `no-unsanitized`). The new pinned dev dependencies need Node ^20.19, ^22.13 or 24+; the
  Dockerfile and CI already use 24. `frontend/package-lock.json` changed, so cached
  `node_modules` keyed on it are rebuilt.

### Security

- Error logs no longer carry health records, source or device names, SQL parameters or the
  database's DETAIL text (CWE-532). Backfill and identity-reconciliation failures keep only the
  exception's class chain, SQLSTATE and code locations, in the log as in
  `identity_reconcile_state.last_error`. Every log record, APScheduler's and uvicorn's included,
  leaves without its traceback; background job failures log where they happened
  (`module:function:line`). Earlier log copies and stored error summaries are unchanged.
- Garmin: the token exchange's body (the bearer token, or an error answer that may echo the key)
  is no longer stored in `garmin_api_responses`; the row keeps `[redacted: garmin bearer token]`
  while `body_sha256` and `body_size` still describe the bytes Garmin sent (CWE-312). Response
  bodies that contain the token in use, and response headers that carry credentials, are masked
  too. Rows written earlier stay as they are (the archive is append-only); their tokens expired
  24 hours after they were issued. No schema change.
- Umay bridge: the model can no longer read files or images outside the health archive or start
  sub-agents, and the chat sends no text to a thread whose CLI release, model, approval policy
  or sandbox differs from the verified one. `healthos-bridge.service` hides `.env`, the backups
  and `/etc/healthos` from the bridge account.
- Umay bridge: every thread repeats all bridge limits (sub-agents capped, image viewing and the
  other disabled features off), and a bridge that cannot prove its settings through
  `config/read` gets no user text. The launcher measures and runs the same native Codex binary
  (shell shims are skipped; npm installs use the package's own binary) and reports a stale
  bridge or a busy port by PID instead of failing silently.
- Logs: a traceback embedded in a plain log message (as uvicorn does for lifespan errors) is cut
  to its first line and the exception class.

### Fixed

- Interface: a page restored with the browser's Back button no longer stays frozen; it fetches
  fresh data at once, restarts the 60-second refresh and brings the 3D model (or its silhouette)
  back.
- Interface: notices can be closed; success notices leave after 5 seconds instead of 20, and an
  error clears itself when the same request next succeeds. The notice box is smaller.
- Umay: a streaming answer is drawn at most once per frame and turns into Markdown when it ends;
  a malformed frame is skipped without dropping the connection; links in answers open in a new
  tab.
- Interface: a day with an unknown status reads "Bilinmiyor"; every value in the coverage and
  device panels is escaped.

### Changed

- Documentation: `docs/REFERENCE.md` is split by topic into `docs/reference/`; the old page is now
  a table of contents that keeps every old section anchor. The reference and `docs/RUNBOOK.md` are
  in English, and both use the `healthos` command name throughout.
- Tests: `make coverage` enforces a coverage floor for the unit suite (92.6%; 93.7% measured) and
  `make coverage-security` 90% for the security modules. PostgreSQL race tests wait for the
  observed lock instead of fixed sleeps, and tests that compute "today" run on a fixed clock.
  Identity test files are named after what they test; helpers shared by test modules live in
  `tests/support/`.
- The bridge's real-CLI regression runs with
  `HEALTHOS_CODEX_CLI=/path/to/codex pytest tests/test_codex_bridge_runtime.py`.
- Interface accessibility: the heart and sleep accent colours are lighter (at least 5:1 on small
  text), disabled buttons use their own colour tokens instead of fading, a finished Umay answer
  is announced to screen readers with a short summary, and the notice is a labelled status.
- Interface: up to 900 px wide the overview cards are tabs (Profil, Bağlantı, Adım, Uyku, Nabız)
  so neither the page nor the card column scrolls on phones and tablets.
- Interface code: the CSS is formatted one rule per line, its precedence comes from
  `@layer base, components, overrides` rather than import order, and 117 duplicate rules were
  merged without changing what is drawn. Shared state and formatters live in `state.js` and
  `format.js`. Umay's Markdown and sanitiser libraries load on the first connection, which cuts
  the initial JavaScript from about 58 KB to 38 KB (gzip).

### Added

- System › About: HealthOS is not a medical device; HRV and SpO₂ are device estimates; the data
  stays on your own server; what Umay sends to OpenAI when it is on (the Turkish summary of
  [Privacy](docs/PRIVACY.md)).
- The interface is ready for translation: all text is in one dictionary, and System › Appearance
  › Dil offers English (the main dashboard is translated, other pages fall back to Turkish).
  Turkish stays the default and its text is unchanged.

### Product name: HealthOS (prepared 2026-11-07)

One product name, HealthOS, everywhere. The rename itself needs no migration and changes nothing in
the database.

Upgrade notes:

- The command is now `healthos` (`docker compose exec app healthos status`). The old name,
  `health-mirror`, was a deprecated alias in this prerelease and has been removed; scripts must call `healthos`.
- The Python distribution is renamed from `personal-health-mirror` to `healthos`. Docker users
  rebuild the image as usual; a native install picks up the new name with `uv sync`.
- Names a running installation depends on are unchanged: the container user, the default
  webhook subscriber id (`GOOGLE_HEALTH_WEBHOOK_SUBSCRIBER_ID`), the `service` field of
  `/health`, and the systemd unit names in `deploy/systemd/` (always `healthos-*`). the guided
  installer replaces its old `org.healtos.*` launchd agents (below).

Changed:

- The misspelled product name is corrected to HealthOS (the repository was renamed to
  `M3rgen/HealthOS`; the old URLs redirect). Browser preferences and uploaded appearance images
  stored under the old `healtos` names are carried over automatically on first load; the old
  copies are left in place.
- Installations made with the guided installer are
  carried over by running the installer again: settings and key directories under the old name
  are copied to the new one and the originals kept, and the old `org.healtos.*` launchd agents are replaced, their plists
  kept as `.bak-<UTC stamp>` files.
- The CLI's help, the API title and the documentation use HealthOS and `healthos`; a test keeps
  the old names to the places that need them for compatibility or history.

Added:

- [Architecture](docs/ARCHITECTURE.md): the layers and their import rules, the data flow of
  every source, why each source keeps its own raw tables and why the record-identity layer is
  as large as it is.
- [Privacy](docs/PRIVACY.md): HealthOS is not a medical device (HRV and SpO₂ are device
  estimates); where the data lives; exactly what Umay sends to OpenAI; a GDPR/KVKK note. The
  README's privacy section carries the short version.

## [0.2.2] - 2026-11-07

### Upgrade notes

- Migrations `20261102_0022` and `20261102_0023` run automatically when the app starts and only
  add tables: no existing table is altered or referenced by a foreign key, so they take no lock on
  existing tables and a running `pg_dump` neither blocks nor fails them. No existing row is read or
  changed.
- `20261102_0022` adds the single-row `display_preferences` table (operational metadata, not
  received data); its downgrade drops it, and each browser falls back to its local copy.
- `20261102_0023` adds three append-only tables; its downgrade refuses while any of them holds a
  row.
- `20261107_0024` adds the three Garmin tables (`garmin_api_responses`, `garmin_raw_records`,
  `garmin_pull_state`); only new tables and their guards, no existing table is altered or
  referenced. Its downgrade refuses while either archive table holds a row. Nothing changes
  for a deployment without `GARMIN_ENABLED`.
- `20261107_0025` adds two columns to each of the fifteen normalized tables (`steps`,
  `heart_rate`, `sleep_sessions`, `exercise_sessions`, …): `provider` (`GOOGLE` for every existing
  row through the column default; `GARMIN` for rows normalized from the Garmin archive) and
  `source_record_id`. Only `ADD COLUMN`: on PostgreSQL a constant default is a catalog change
  (no table rewrite, a momentary lock per table), on SQLite the triggers and `analytics_*` views
  are kept (a table rebuild was measured to fail on them, so `google_data_point_id` keeps its NOT
  NULL and holds a Garmin row's `garmin:<kind>:<key>` key). No row is read or changed. Its
  downgrade drops the columns and refuses while a non-Google row exists. The two new settings
  `SOURCE_PRECEDENCE_ACTIVITY` and `SOURCE_PRECEDENCE_HEALTH` have defaults; nothing changes for
  a deployment without Garmin data except the new `sources`, `precedence`, `priority` and
  `alternatives` fields in the dashboard, workouts and devices responses.

### Fixed

- The nightly identity reconciler no longer gives up on a data type the daily Google
  reconciliation is still storing (#262). Started at a fixed 02:30 UTC, it met heart-rate's lock
  held for 20 to 60 minutes of the 7-day run and gave up after 8 attempts, three nights in a row,
  leaving heart-rate's renamed sources unlinked. It now starts when the scheduled reconciliations
  of the night have ended (the daily run, on Sunday also the weekly one; at
  `IDENTITY_RECONCILE_HOUR_UTC`:`IDENTITY_RECONCILE_MINUTE` only with `RECONCILIATION_ENABLED=false`),
  and a data type still busy (any long sync of it: a reconciliation, the watchdog's recovery
  after a restart, a sync by hand) is tried again after the others until the window ends
  (`IDENTITY_RECONCILE_UNTIL_HOUR_UTC`/`_MINUTE`, 03:55 UTC) or, for a run started later and for
  `identity-backfill` by hand, for `IDENTITY_RECONCILE_LOCK_WAIT_MINUTES` (60; `0` keeps the 8
  attempts), backing off up to 60 s; each attempt keeps the lock contract (0.1 s without
  queueing, 1 s in the queue, 2 s per row lock). A
  data type that still fails is listed in `/health` under `identity_lock_contention` with its
  `nights` (a warning; `status` is unchanged) and in `health-mirror status` as `failed_nights`.
  No migration
  ([docs/REFERENCE.md](docs/REFERENCE.md#reconciliation)).
- A page that repeats an earlier `nextPageToken` of the same fetch no longer loses its records:
  they are stored in `raw_health_data` with their Google responses, deduplicated as usual, while
  the repeated token is never saved as a checkpoint, `last_successful_sync` does not advance and
  the fetch still fails with `repeated_page_token`. Sync and backfill behave the same; no
  migration ([docs/RUNBOOK.md](docs/RUNBOOK.md), “Kapsama ve çekim fişleri”).
- One Google record that PostgreSQL `jsonb` cannot hold (`\u0000`, an unpaired surrogate,
  `NaN`/`Infinity`, an overflowing number) no longer blocks its whole data type. The page used to
  roll back on every attempt, so that type never advanced. Such a record is now set apart in
  `raw_health_data_rejections` (never sanitized, nothing already stored is touched; its bytes stay
  in the page's `raw_api_responses` row, one row per exchange as before), the rest of the page is
  stored and the next page is requested. A round with a rejected record marks no source
  deletions; the next round without one does. Retrieval receipts keep the number of rejected
  records apart from `unplaced_count`. `/health` reports `degraded` with
  `rejected_google_records` until the maintainer runs `health-mirror rejections --ack <id>`; a
  record rejected again later stays acknowledged, a new one turns it `degraded` again
  ([docs/RUNBOOK.md](docs/RUNBOOK.md), “jsonb'nin tutamadığı Google kayıtları”).
- Sleep summaries (`respiratory-rate-sleep-summary`) are no longer written onto one another.
  Google returns every such record under one name whose data point id is empty
  (`.../dataPoints/`), so each sleep overwrote the last and the archive held one row whose
  earlier sleeps were only versions. A record with such a hollow name is now identified by the
  name and its own time (the end of the sleep it describes): one row per sleep, never per
  calendar day, so sleep by day, sleep across midnight and two sleeps of one day are each a
  record. Coverage and Umay date them, like sleep, by the local day the sleep ended. The old row
  and its versions are kept unchanged; once the row of its own sleep holds the same payload,
  an append-only `hollow-name` supersession hides it, so the sleep counts once. No migration;
  the next complete fetch of a window (`health-mirror reconcile --days N`) stores every sleep
  Google still returns as its own row ([docs/REFERENCE.md](docs/REFERENCE.md#hollow-google-names)).

### Changed

- Durations under one hour read “45 dk” instead of “0 sa 45 dk” in the workout duration, the
  sleep card, the last-7-days table and the metric history.
- Clearer interface text in the appearance dialog (System › Appearance › Özelleştir): a shorter
  intro that says the presets are shared across devices, Umay presets without the repeated
  “Umay ·” prefix, “Klasik”, consistent hints and error messages; “Beden modeli otomatik dönsün”
  in the panel; a typo and an English leftover fixed in the coverage reasons.
- README screenshots retaken from the current interface with synthetic preview data: desktop and
  mobile dashboard, plus new images of Umay's chat (desktop and mobile), the metric history, the
  date picker and the appearance dialog.

### Added

- Source precedence (the maintainer's decision of 7 November 2026): when several devices report
  the same data, sport activities show Garmin first and every other health metric shows the
  Fitbit first; the other sources stay visible as alternatives and nothing is summed. The order
  per category is configuration (`SOURCE_PRECEDENCE_ACTIVITY=GARMIN,FITBIT,HEALTH_KIT`,
  `SOURCE_PRECEDENCE_HEALTH=FITBIT,GARMIN,HEALTH_KIT`; reverse a line to reverse the rule). The
  dashboard's day values, hourly heart chart, Umay's `daily` and `devices`, the workouts list and
  `GET /api/garmin/daily` go through the resolver (`app/services/source_precedence.py`) and return
  `source`/`alternatives`; the interface shows a text badge for the primary source, the secondary
  sources in a collapsed row or "diğer kaynaklar", and Cihazlarım says per device in which
  category it is primary ([docs/REFERENCE.md](docs/REFERENCE.md#source-precedence)).
- `garmin-backfill` normalizes every archived activity that begins in its `--since`/`--until`
  window, whenever it was first archived: an archive filled before normalization existed gets
  its activities into `exercise_sessions` from one backfill over their window (the periodic pull
  still normalizes only what it archived itself).
- Garmin phase 2: the Garmin raw archive is normalized into the shared normalized tables tagged
  `provider = 'GARMIN'` after every pull and backfill (steps and distance, heart-rate samples,
  resting heart rate, sleep, HRV, SpO₂, stress and body battery as scalar metrics, activities as
  exercise sessions), idempotently (unchanged rows are not written). Google's readers never see
  these rows (they join through `raw_health_data`), deletion marking never marks them, and the
  Cihazlarım panel lists the Garmin source (`GARMIN_DEVICE_NAME`) with its last pull, newest data
  and precedence ([docs/REFERENCE.md](docs/REFERENCE.md#garmin-connect-personal-api)).
- Cihazlarım (System): every device the archive has seen, one row per device, with its
  platform, a status in words and colour (`bagli` for a newest record within 48 hours,
  `gecikmeli` up to 7 days, `kopuk` beyond; `DEVICES_CONNECTED_HOURS`, `DEVICES_DELAYED_DAYS`),
  the age of its newest record with the exact time in the chosen zone, the number of its data
  types and an accessible details dialog (data types, first and last sighting, previous names).
  A device renamed by Google ("Google Fitbit Air" → "Fitbit Air") is one row, joined by the live
  source chain. Served by `GET /api/devices`, read-only from `raw_source_sightings` and
  `raw_source_chains`; no migration. Google's paired devices add "Google son eşitleme" when the
  call succeeds and never block the list when it fails (`google: unavailable`). Umay's
  `health_archive` gains the `devices` action
  ([docs/REFERENCE.md](docs/REFERENCE.md#devices)).
- Garmin Connect Personal API as a second, read-only source (maintainer's decision of
  7 November 2026; off by default). With `GARMIN_ENABLED=true` and the Personal API key in
  `GARMIN_API_KEY_FILE` (never in `.env`, the database or a log), the scheduler job `garmin-pull`
  fetches the last `GARMIN_LOOKBACK_DAYS` every `GARMIN_PULL_INTERVAL_MINUTES` outside the
  02:00–03:59 UTC window: daily summaries, steps, stress, body battery, sleep (per day and
  summaries), heart rate, SpO₂, HRV (per day and summaries) and activity summaries. Every HTTP
  exchange is kept byte for byte in `garmin_api_responses` and every distinct record payload in
  `garmin_raw_records` (append-only; a changed day is a new row, the earlier row stays).
  `health-mirror garmin-status`, `garmin-pull` and `garmin-backfill --since … [--until] [--dry-run]`
  (chunked by the endpoints' limits, checkpoint per kind, resumes); `GET /api/garmin/status` and
  `GET /api/garmin/daily?from&to`. Garmin data is not normalized into the Google tables or shown
  on the dashboard in this phase ([docs/REFERENCE.md](docs/REFERENCE.md#garmin-connect-personal-api)
  has the dependency map and the phase 2 options). No new dependency: a thin `httpx` client.
- Coverage says why a day has no value. Umay's `coverage` card (schema 2) reads the retrieval
  receipts: per metric it counts closed days by retrieval state and splits the days without a
  value into `empty_response` (Google returned nothing), `returned_without_value`,
  `not_retrieved` (never requested since receipts began), `incomplete` and `unknown`; narrowed
  to one metric it lists the gap periods. `GET /api/sync/coverage` and the Kapsama panel gain
  `not_attempted` (“Hiç çekilmedi”) and `receipts_since`. Older history stays `unknown`; no
  migration ([docs/RUNBOOK.md](docs/RUNBOOK.md), “Kapsama ve çekim fişleri”).
- The time zone choice and the body model rotation under System › Appearance (Görünüm) are
  shared across devices: they are read from and written to `GET`/`PUT /api/settings/display`
  (migration `20261102_0022`). The record carries a `schema_version`; a row written by a newer
  version is neither misread nor overwritten (409). The browser's `localStorage` stays an offline
  copy: the first paint does not wait for the server, and a change made while the server is
  unreachable applies in that browser and is sent on the next contact.

## [0.2.1] - 2026-10-31

Covers everything merged since 0.2, mainly two integration batches: the Umay interpretation
layer with the split of large modules and a series of reliability fixes, and Umay persona v7.

### Upgrade notes

- Database migrations `20261024_0013` to `20261031_0021` run automatically when the app starts
  (`alembic upgrade head`). They are additive; no record is deleted or rewritten. Per-revision
  notes are in [docs/RUNBOOK.md](docs/RUNBOOK.md).
- `20261031_0021` needs a short `ACCESS EXCLUSIVE` lock on the two webhook tables and cannot run
  while a `pg_dump` is in progress. Update outside the nightly backup window (around 03:30); if
  they overlap, the migration stops after about 30 seconds without changing anything and succeeds
  on the next start ([docs/DEPLOYMENT.md](docs/DEPLOYMENT.md)).
- Take a backup before updating, as always. Downgrades refuse when they would lose evidence
  written by the new revisions; roll back with a restore instead.
- Existing deployments: create the backup status directory (`install -d -m 755 backup-status`,
  or the `BACKUP_STATUS_HOST_DIR` you use) before `docker compose up`, so the backup account owns
  it. The backup script now needs Python 3.11+ on the host (standard library only).
- The PostgreSQL container now runs with a read-only root filesystem and tmpfs mounts for
  `/tmp` and `/var/run/postgresql`; data stays in the `postgres_data` volume.

### Security

- A signed webhook body that PostgreSQL `jsonb` cannot hold (`\u0000`, unpaired surrogates,
  `NaN`/`Infinity`, numbers that overflow) is no longer lost: the ingest used to roll back and
  the signed bytes were never stored. The body is now kept byte for byte in `raw_body` with
  `raw_json` left NULL, the affected item is rejected, and clean items in the same delivery are
  still processed. Existing rows are untouched (migration `20261031_0021`).
- Unauthorized webhook requests no longer use up the budget of authorized Google deliveries:
  authorized and unauthorized requests have separate rate budgets, a missing key set answers 503
  instead of 401, and pre-authorization rejections write at most one diagnostic row per reason per
  minute.
- Webhook and manual-entry endpoints enforce body size and rate limits
  (`MANUAL_WRITE_MAX_BODY_BYTES`, `MANUAL_WRITE_REQUESTS_PER_MINUTE`,
  `WEBHOOK_REQUESTS_PER_MINUTE`).
- OAuth token handling is stricter: redirects, HTTP 206, error envelopes, duplicate JSON keys,
  non-JSON numeric constants, invalid refresh-token types and access tokens that cannot travel in
  an HTTP header are refused instead of being cached or activated; token responses are read with
  memory limits.

### Added

- Umay interpretation layer: tool-based interpretation, a per-turn view of the health data sent
  to Umay, a source-separated derived daily data foundation with a 64 KiB budget per daily card,
  and a coverage action for `health_archive`.
- Umay persona v7: voice-focused persona, no scripted opening lines, reasoning effort `high`, and
  the real local date and time in every turn.
- Coverage report built on append-only retrieval receipts, with an API (`GET /api/sync/coverage`)
  and a panel under System › Coverage (migration `20261025_0015`).
- Durable reconciliation run reports, linked to the watchdog (`GET /api/sync/reconciliation`,
  migration `20261025_0016`).
- Webhook diagnostics in the service, API and panel, kept immutable in the database (migrations
  `20261025_0017`, `20261025_0019`).
- Test-entry flags on manual measurements as append-only events; a flagged entry is left out of
  the profile, the 3D body and Umay's daily data (migration `20261024_0014`).
- Bounded retry for failed derived days (`python -m app.cli.derived_retry`).
- Backup status exposed through the API (`GET /health/backup`) and a completed restore
  comparison; a restored copy without tables now fails the drill.
- Monthly timeline in the sports view; keyboard and accessibility behavior of the single-screen
  interface; an enforced first-load budget, with the body viewer loaded when it becomes visible.
- Linux service lifecycle for the Umay bridge (`deploy/systemd/healthos-bridge.service`).

### Changed

- Every analytics reader counts the same set of records (migration `20261024_0013`).
- Versioned local daily read models with transactional invalidation (migrations
  `20261025_0018`, `20261025_0020`).
- Large modules were split into smaller ones with unchanged behavior: identity resolution and
  backfill, source chains, raw history, identity models, the CLI, the body view and the
  stylesheet.
- Sleep totals: invalid sessions no longer count as a measured zero, restless time is subtracted
  and assumptions are shown.

### Fixed

- Google sync no longer reports a false completion or hangs on malformed responses: error
  objects, wrong or non-object collection items, duplicate JSON keys, non-JSON numeric constants,
  HTTP 206 and redirects, malformed page tokens, endless pagination, stalled bodies and
  `Retry-After` headers, truncated compressed bodies and trailing bytes after a deflate stream.
  Bytes already received are kept in the archive when a request fails or is cancelled.
- Memory use is bounded while reading and decompressing Google and OAuth responses.
- A malformed field (dates, numbers, heart-rate or text metadata, exercise type) no longer rolls
  back a whole retrieval page.
- Invalid step, sleep, heart-rate, weight and exercise corrections no longer bring back the old
  value.
- Backfill jobs and same-type syncs cannot run twice across processes; the watchdog recovery lock
  no longer blocks the database pool; live webhook work is not reclaimed during recovery.
- Webhook date boundaries no longer cause an endless retry loop, and broken webhook metadata no
  longer rolls back valid notifications.
- Numeric overflows in dashboard calculations and Umay's derived data are handled; dashboard date
  windows that overflow answer 422.
- Quadratic scans in Umay's calculations and sleep summaries were removed and their output is
  bounded.
- Backups made in the same second or concurrently no longer overwrite each other.
- The grain texture and the background chosen under System › Appearance show on the home page
  again.

## [0.2] - 2026-10-23

The first release under the current numbering (tag `v0.2`). Earlier snapshots were labelled
0.5.0 and are not described here.

### Added

- A self-hosted, read-only archive of the Google Health API v4: OAuth with read-only scopes,
  resumable backfills by data type and time window, overlapping incremental sync, signed
  webhooks that trigger retrieval, daily reconciliation and persisted checkpoints.
- Raw-first storage: every Google response kept byte for byte, every record's payload kept with
  all of its earlier versions, and database triggers that refuse deletes and rewrites;
  `verify` checks them (migrations `20261020_0010` and `20261020_0011`).
- Record identity for records without a Google id, so a renamed device or a reshaped interval is
  the same record; source chains decided by a nightly reconciler or by the owner, and
  duplicates superseded instead of deleted (migration `20261021_0012`).
- Source deletions are marked with `source_deleted_at` and an event; no row is deleted.
- A single-screen Turkish dashboard with daily cards, hourly charts, a 7-day history, CSV
  export, manual body measurements and workouts, a 3D body reference and an appearance panel
  whose choices are shared across devices.
- Umay, an optional chat companion through a local Codex bridge, with read-only archive tools.
- Encrypted, scheduled backups that are kept forever, with a free-space guard and a restore
  drill.

### Security

- The interface and API sit behind a single-user access token with server-side login
  sessions; security headers and a CSRF guard on manual entries; no interactive API
  documentation in production; the Umay bridge never listens on all interfaces.

### Changed

- Operations hardening: a production guard in Compose, log rotation, a scheduler misfire
  allowance, recovery of work left running at start-up, and backfill windows that keep failing
  are set aside after ten attempts instead of blocking the rest.
- CI runs PostgreSQL integration tests, browser checks of the single-screen rule and pyright;
  the documentation was reorganized into a deployment guide and a runbook.
