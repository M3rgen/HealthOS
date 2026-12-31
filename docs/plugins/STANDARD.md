# HealthOS plugin authoring standard — version 1

Status: API 1 is implemented in this source tree, including the SDK, authoring and operator
commands, and local plugin API. Plugin installation shipped in HealthOS 0.3.0.
The compatibility range `0.3.0`–`0.4.0` is an example for manifest authors and makes no
release commitment.

## 1. Scope, trust and stability

API 1 supports dashboard cards and plugin pages, data sources, export and sending,
and analysis and Umay tools. Each enabled plugin runs in a separate Python child process in
the same container and under the same user. This contains ordinary import, hook and callback
failures. It is not a security boundary. A plugin can access **all health data and secrets**
with the application's privileges. Manifest permissions describe intended use; they are not
a sandbox, filesystem boundary or database access control. Registry approval and an archive
hash establish reviewed provenance, not safety. A malicious plugin can bypass SDK policy and,
as the same user, can still stop or tamper with the main application. Review the code before
granting trust. Safe mode prevents all plugin imports, assets, jobs and migrations.

The installation screen must always show, even for a plugin declaring no permissions:

- TR: **“Bu eklenti tüm sağlık verilerine ve sırlara erişebilir. Bildirilen izinler erişimi sınırlamaz.”**
- EN: **“This plugin can access all health data and secrets. Declared permissions do not limit access.”**

It also shows the author, repository, exact version, declared data use, destinations,
settings/secrets, requested public receivers with their body/rate defaults, registry origin and approval status. The host builds this view from the non-executing preflight in §9.
Once that detail is visible, one
**Yükle / Install** action performs installation and activation. No automatic updates.
An update is another deliberate action and displays changes in declarations first. Below the
full-access warning, the preview identifies the installed and candidate versions and lists
changes in health data access, use of secrets, outbound hosts, purposes, extensions, required
packages, declared receivers, setting names and required status, the migration head,
compatibility, and publisher and repository identity. It flags expanded declarations of
access and changes to publisher or repository identity. It shows a message when declarations
are unchanged. It does not show saved setting values or secret values, and the comparison
conveys no consent to install, update, or enable a receiver. First installation and same-version
previews have no comparison.

The comparison identifies an older candidate with a direction warning. The eligibility rules
in §9 still apply. If a candidate introduces a new migration head, the preview explains that
reverting the code alone after migration is insufficient. Returning to the earlier release
requires evidence of schema compatibility.

API 1 public contracts are implemented in `app.core.plugin_sdk`. Existing internal modules
are not a stable plugin API. Additive optional members may ship within API 1; changing
required members, callback semantics or persisted identities requires API 2. A host advertises
its supported API versions and exact runtime package versions. A plugin must satisfy both
its HealthOS version interval and its API version; matching only one is insufficient.
There is no promise to support an old API forever: withdrawal requires a documented major
HealthOS release and migration guidance. No implicit change of a plugin's API version.

## 2. Repository, identity and artifact

A plugin lives in its author's public GitHub repository, with this layout:

```text
healthos-plugin.toml
LICENSE
README.md
PROVENANCE.md                 # attribution and vendored-code licences
my_plugin/__init__.py         # setup(ctx)
my_plugin/readers.py          # optional implementation modules
my_plugin/vendor/             # optional pure-Python, appropriately licensed code
frontend/main.js              # optional prebuilt ES module; no install-time build
frontend/style.css            # optional scoped CSS
locales/tr.json               # optional frontend strings, required with frontend
locales/en.json
migrations/versions/          # optional independent Alembic graph
  p001_initial.py
tests/                       # synthetic fixtures only
```

Plugin IDs have exactly two components, `namespace.name`. Each component has 2–16 lowercase
ASCII letters, digits or hyphens, starts with a letter and ends with a letter or digit.
Consecutive hyphens are forbidden in either component. The registry allocates a stable
namespace to a verified publisher. An owner with a longer GitHub login may reserve a short
namespace. Case changes, aliases, renames and transfers require ownership evidence, a
separately reviewed entry change and a recorded link between old and new publisher identities
in registry history. Verify the same owner across entries under one namespace; a namespace-wide
transfer requires separate human review of every affected entry. A repository recreated at an old URL is a new identity. Preserve the
installation ID, SQL prefix, historical releases and data. The core reserves `m3rgen.apple`.

SQL names encode each hyphen as a single underscore and the component separator as two.
Since each component starts and ends with an alphanumeric and contains no consecutive hyphens
or underscores, the component separator can be recovered uniquely. For example, the prefix for
`example.hook` is `plg_example__hook_`. Reject collisions and overlong SQL and tool names.

Every plugin table, index, sequence, constraint, trigger and plugin-specific SQL function
must use that prefix. Full SQL identifiers must fit PostgreSQL's 63-byte limit. The longest
ID leaves 24 bytes for a table suffix. Never truncate identifiers to resolve collisions.

Plugin versions use SemVer 2.0.0 and allow at most 127 ASCII characters, including any
prerelease or build identifiers. Tags are exactly `v` plus the manifest version and allow
at most 128 characters. Registry versions and tag/commit/hash tuples are
immutable after publication. Prereleases appear only when the user opts in; build metadata
cannot distinguish two releases of otherwise equal precedence. There are no plugin-to-plugin
dependencies in API 1; compose capabilities through the host instead.

The distributable is a gzip tar source archive of the tagged commit, fetched by full commit
ID. It contains exactly one repository-root directory; after stripping that directory the
manifest must be at the root. The registry pins repository, tag, commit and SHA-256 of the
**compressed bytes**. The host checks the hash before extracting or executing anything.
GitHub can change compressed archive bytes even for unchanged contents; a mismatch fails
closed, with no automatic hash refresh or fallback to a tag/branch. A replacement artifact
requires a newly reviewed version and tag even if the old source contents still match. See [GitHub archive guarantees](https://docs.github.com/en/repositories/working-with-files/using-files/downloading-source-code-archives).

## 3. Manifest reference

`healthos-plugin.toml` uses TOML 1.0. Decode with Python `tomllib`, then validate the resulting
JSON-compatible object against [manifest.schema.json](manifest.schema.json), JSON Schema
2020-12. Dates, times, non-finite numbers and values with no JSON equivalent are rejected.
Accept UTF-8 only. Cap the input before decoding (64 KiB manifest, 4 MiB index or entry).
Use the standard JSON and TOML decoders in a resource-bounded worker off the request loop.
Reject duplicate keys, non-finite values, invalid UTC dates and inexact integer conversions.
Before schema traversal or persistence enforce a maximum depth of 32, 8 KiB per string,
10,000 members per collection and 100,000 total values and object keys. The byte and worker
limits protect allocation during decoding. These structural limits apply to the resulting tree.
Registry, host and CLI share the same corpus, date-time assertions and closed schema.
Both the schema and the semantic checks below are mandatory. The [manifest example](examples/manifest.json) is the normalized JSON equivalent.
It and the [registry example](examples/registry-index.json) are synthetic, non-installable
examples: the repository, commit and archive digest are placeholders.

| Field | Required | Meaning / example |
| --- | --- | --- |
| `manifest_version` | yes | Integer `1`; document format, separate from API version. |
| `id` | yes | Namespaced ID, e.g. `example.daily`. |
| `name` | yes | `{tr = "Günlük özet", en = "Daily summary"}`. |
| `description` | yes | TR/EN plain-text summary, e.g. `"A daily summary from the local archive."`. |
| `version` | yes | SemVer string of at most 127 characters, e.g. `"0.1.0"`. |
| `repository` | yes | Canonical public `https://github.com/owner/repository`, at most 512 characters; no `.git`, query, fragment or credentials. The same bound applies to registry entry and publication-time publisher coordinates. |
| `license` | yes | SPDX identifier or valid SPDX expression, e.g. `"MIT"`; include licence text. |
| `authors` | yes | Nonempty list of display names, e.g. `["Example project"]`; no contact secrets. |
| `entrypoint` | yes | Importable package/module and setup callable, e.g. `"daily_plugin:setup"`. |
| `compatibility.healthos_min` | yes | Inclusive minimum, e.g. `"0.3.0"`. |
| `compatibility.healthos_max_exclusive` | yes | Exclusive maximum, e.g. `"0.4.0"`; must exceed minimum. |
| `compatibility.plugin_api` | yes | Integer `1`. |
| `extensions` | yes | Nonempty unique list: `routes`, `sources`, `jobs`, `imports`, `webhooks`, `exporters`, `senders`, `metrics`, `umay_tools`, `frontend`. |
| `permissions.health_data` | yes | `none`, `read` or `write`: intended use, not enforced privilege. |
| `permissions.secrets` | yes | Boolean: intends to read plugin or host secrets. |
| `permissions.outbound_hosts` | yes | Unique exact lowercase DNS hosts, e.g. `["api.example.org"]`; no wildcards, IP literals, ports or URLs. `[]` for offline plugins. |
| `permissions.purposes` | yes | TR/EN explanation of data and destination use. |
| `requires_packages` | no | List of distribution names already shipped by HealthOS, e.g. `["httpx"]`; absence means `[]`. No versions, dependency resolution or installation. Use compatibility bounds for host package requirements. |
| `settings_schema` | no | Flat form schema described below; absence means no settings. |
| `secrets` | no | List of secret descriptors; absence means `[]`. |
| `public_receivers` | no | Up to 32 unique closed receiver descriptors; absence means `[]`. Operator endpoints and grants are never manifest fields. |
| `read_source` | no | A single object with local `name`, TR/EN `purpose` (nonblank, up to 256 characters each) and `secret` naming a dedicated host-only secret. Requires `permissions.secrets = true` and routes or a registered read-effect Umay tool. |
| `migrations.directory` | with migrations | Relative directory, e.g. `"migrations/versions"`. |
| `migrations.head` | with migrations | Single target revision, e.g. `"p001"`, 1–32 alphanumeric/underscore characters. |
| `frontend.module` | with frontend | Relative `.js` module, e.g. frontend/main.js in the plugin repository. |
| `frontend.assets` | no | Extra browser-served paths under `frontend/`, default `[]`. Module, styles and extras together allow at most 512 distinct paths. |
| `frontend.styles` | no | Relative `.css` files, e.g. an array containing frontend/style.css; defaults to `[]`. |
| `frontend.slots` | with frontend | Unique subset of `overview.card`, `system.panel`, `plugin.page`. |
| `frontend.strings.tr`, `.en` | with frontend | Relative JSON dictionaries, e.g. `"locales/tr.json"`, `"locales/en.json"`. |

All localized objects require both `tr` and `en`, with nonempty strings up to 512 characters.
Paths are relative POSIX paths with no parent/current-directory segments, backslashes,
absolute paths, symlinks or escapes. Semantic checks require existing regular files, the
correct extension, and containment after resolution. A `frontend` block is present exactly
when `extensions` contains `frontend`. Setup may register only declared extension kinds;
all declared kinds must have at least one registration. IDs of registrations are local
lowercase identifiers and unique within their kind; the host qualifies them with plugin ID.
Private webhook IDs retain the local identifier grammar (no underscores or consecutive
hyphens) and the 64-character qualified-name limit. Public receiver handlers use the
explicit handler grammar below; that exception requires a matching public descriptor.

`read_source` carries a purpose and secret name for review. The operator supplies the URL
separately after installation. Keep its secret separate from ordinary SDK-readable and
receiver credentials. The read-source secret cannot be required for activation.

HealthOS versions currently have either three or four numeric components. Compare integer
components with a missing fourth component padded with zero; never use lexical comparison
or silently parse a four-part version as SemVer. For example `0.2.5.1` is newer than `0.2.5`
and older than `0.2.6`. Plugin SemVer and HealthOS version comparison are separate algorithms.

`settings_schema` supports only: root `type = "object"`, `properties`, optional `required`,
and `additionalProperties = false`; optional `$schema` must be the 2020-12 URI. Property
names match `[a-z][a-z0-9_]{0,47}`. Each property has required `type` (`string`, `integer`,
`number`, `boolean`) and `x-labels` (TR/EN). Optional keys are plain-string `title` and
`description` (tooling), localized `x-descriptions` (UI), `default`, `enum`, `minimum`,
`maximum`, `minLength`, `maxLength`. There are no remote references, executable widgets or
nested forms. Defaults/enum members must match type and bounds; numeric keywords apply only
to numbers, length keywords only to strings; minimum must not exceed maximum. Required
names must exist. The host applies valid defaults before checking required values. No secret
value or secret default belongs here. Absent defaults do not make required settings optional.
Numeric settings must be finite. The checker compares decimal tokens before conversion
and rejects fractional defaults, bounds and enum values that would change when stored.

Each `secrets` element requires `name` (same identifier syntax), `title` (TR/EN), and
`min_length` (1–4096); optional `description` is TR/EN. Set optional
`required_for_activation` to true for a startup prerequisite (default false). A disabled
receiver can keep its token unset until the operator enables it. Names must be unique and disjoint
from settings. Nonempty secret descriptors require `permissions.secrets = true`. The host
retains the hosts passed to `ctx.senders.add` with each registration. Admission requires at
least one host and checks that every host appears in `permissions.outbound_hosts`.

The receiver token example declares one secret.

```toml
[[secrets]]
name = "receiver_token"
title = { tr = "Alıcı belirteci", en = "Receiver token" }
min_length = 32
required_for_activation = false
```

Each optional `[[public_receivers]]` entry requires exactly `handler`, `method`, `path`,
`secret`, `max_body_bytes` and `requests_per_minute`. Handler and secret match
`^[a-z][a-z0-9_]{0,47}$`; method is exactly `POST`; the literal path matches
`^/webhooks/[a-z][a-z0-9-]{0,62}$`. Body bytes are an integer from 1 to 268435456;
requests/minute is an integer from 1 to 1000. Both are required configuration defaults,
subject to validated operator settings and tighter host ceilings. The checker normalizes
schema-valid integral numeric values (such as JSON `30.0`) to integers before SDK use;
fractional values and booleans remain invalid. Require the `webhooks`
extension, `permissions.secrets=true` and a declared secret with `min_length >= 32`.
Handler IDs, paths and secret names are each unique across receivers. A receiver secret
is exclusive to its handler, including local webhook registrations. Setup must register
that handler with exactly the same secret, body limit and rate default before publication.
The core reserves `/webhooks/google-health` and `/webhooks/apple-health`. The host rejects
retained path ownership collisions even after disable/removal. Descriptors cannot supply a
hostname, router, proxy directive or exemption.
An old manifest with no receivers retains its private-only behavior.
The [synthetic receiver example](examples/manifest-receiver.json) declares:

```toml
[[public_receivers]]
handler = "ingest"
method = "POST"
path = "/webhooks/example-hook"
secret = "receiver_token"
max_body_bytes = 33554432
requests_per_minute = 30
```

The example's operator settings use these validated scalar defaults and bounds (byte units):

| Setting | Default | Bounds |
| --- | --- | --- |
| `receiver_enabled` | false | boolean; independent of public grant |
| `receiver_max_body_bytes` | 33554432 | 1048576–268435456 |
| `receiver_requests_per_minute` | 30 | 1–1000 per budget |

The token is optional while disabled and must contain at least 32 characters when enabled.
Adopting an owner-selected legacy token file is read-only; endpoint/grant configuration
is operator-owned outside the manifest. ZIP limits retain the 100:1 ratio with 64 MiB grace.

A minimal complete TOML manifest equivalent to the core fields of the JSON example:

```toml
manifest_version = 1
id = "example.daily"
name = { tr = "Günlük özet", en = "Daily summary" }
description = { tr = "Yerel arşivden günlük özet.", en = "A daily summary from the local archive." }
version = "0.1.0"
repository = "https://github.com/example/healthos-daily"
license = "MIT"
authors = ["Example project"]
entrypoint = "daily_plugin:setup"
extensions = ["routes"]

[compatibility]
healthos_min = "0.3.0"
healthos_max_exclusive = "0.4.0"
plugin_api = 1

[permissions]
health_data = "read"
secrets = false
outbound_hosts = []
purposes = { tr = "Günlük özeti gösterir.", en = "Displays a daily summary." }
```

## 4. Lifecycle and callback conventions

Entrypoint `setup(ctx)` is synchronous. It declares registrations into a private candidate
set and returns an optional lifecycle object with async `start()` and `stop()` methods.
Import and setup must not connect to a database, start a thread/job, send HTTP or mutate
persistent state. All host resources are injected. Core migration and plugin migrations run
before `start`; registrations become visible atomically only after successful start.
A lifecycle example (requires the corresponding manifest extension declarations):

```python
class Lifecycle:
    async def start(self):
        pass  # acquire host-managed resources here

    async def stop(self):
        pass  # release resources here


def setup(ctx):
    async def status(call):
        return {"enabled": True}

    ctx.routes.add("GET", "/status", status)
    return Lifecycle()
```

The child imports the plugin and runs `setup`, `start` and `stop`. Callback signatures stay
the same. Arguments and results cross as bounded values. Python object identity, module
globals and main-application memory are not shared. Resources added with `ctx.resources`
stay in the child.

Startup has one 30-second deadline. The default callback deadline is 30 seconds unless a
specialized stream, job or reader contract applies. The host uses an absolute monotonic
deadline. It terminates and reaps a worker that exceeds a call deadline. Cancellation allows
up to 250 ms for cooperative cleanup and can terminate the worker if cleanup stalls.
Shutdown shares up to 10 seconds across all workers or the supervisor's earlier deadline.
The last second of that budget is reserved for process termination and collection.

CPU-bound parsing must use `ctx.work.run(callable, *args)` or the corresponding `call.work.run`
inside a callback. The callable runs in a managed thread in the child. Runtime work takes
a capacity lease from the host. The lease stays held through the thread's exit or the child's
termination. Do not rely on cancellation of an await to interrupt Python in that thread.

| Event | Behavior |
| --- | --- |
| install / update | Stage and validate; migrate; restart into the desired version; start and publish; mark installed only after readiness. Previous active version stays recorded until success. |
| enable | Validate settings/compatibility, restart, then start. |
| disable | Stop accepting plugin operations, drain managed work, stop jobs/hooks, restart without importing that plugin. Retain settings, secrets and data. |
| remove | Disable, drain and restart; remove executable files only once no process uses them. Retain data, settings, secrets, version evidence and audit. |
| failed startup or terminal worker fault | Discard or withdraw the registrations and record a value-free error in the core repair UI. There is no automatic worker restart. Re-enable the reviewed version deliberately after addressing the cause. See §9 for recovery. |
| safe mode | Skip plugin imports, migrations, hooks, UI assets and jobs; management/status and retained data remain accessible through core operations. |

When a candidate update fails at startup, recovery can restore the previous ready release's
pointer for a restart only if its identity and applied schema are still proven. Applied
additive migrations stay in place. If the candidate's `START` fails and its `STOP` also
fails, the lifecycle audit records a `stop_failed` warning under the same operation ID.

At boot the loader checks the helper-owned receipt against the installed manifest and file
digests. For an installation published before receipts existed, replay the approved helper
verification against the original archive. A matching installed tree can then receive its
receipt. During removal the helper retains code referenced by another installation and waits
for processes holding the executable tree to release it.

Plugin async functions receive a host-owned call context as their first parameter. Unless
explicitly called from a unit of work, they do not receive an open transaction. Use
`async with call.db.transaction() as tx:` for plugin bookkeeping or projection writes; the
host commits on success and rolls back on failure. The child receives a call-scoped proxy.
The main application owns every database connection and commit. Webhook delivery and replay
can lend their existing transaction to supported SDK operations under the host's ownership.
Never retain a transaction handle beyond its scope or manage its commit yourself.
A callback must not open untracked tasks or run its own scheduler. Resources registered with
`ctx.resources` close on orderly cleanup. A hard worker exit can skip Python cleanup. Long imports use persistent operation IDs
and progress, short transactions and bounded batches; they are exempt from the generic
30-second total deadline but retain idle/body limits and cancellation.

### Worker diagnostics

| Code | Meaning |
| --- | --- |
| `worker_crashed` | The worker exited unexpectedly. |
| `worker_timeout` | Startup or a running call exceeded its deadline. |
| `worker_limit` | The worker reported a resource limit or could not apply a required limit. A kill signal alone does not establish memory exhaustion. |
| `worker_protocol` | The worker channel carried invalid or inconsistent messages. |
| `worker_start_failed` | The worker could not launch or finish startup. |
| `stop_failed` | The host could not confirm orderly shutdown. Read the lifecycle audit. |
| `outcome_unknown` | A durable write or external effect may already have happened. Reconcile by receipt before retrying. |
| `sdk_unavailable` | The SDK operation has no matching binding in this call or its scope has closed. |

Worker diagnostics carry fixed codes without health values, secrets, exception text or frame
contents. An ordinary callback error can leave the worker active. Callers map worker faults
to their own API errors. Private routes report a failed plugin callback as `route_failed`.
Non-route consumers that expose SDK diagnostics can retain a known SQL error code.
Shutdown requires the worker's STOP acknowledgement. Exit before acknowledgement can
produce a worker error. A cancelled stop hook can produce `stop_failed`. The host waits
for process and tree-lease release before returning the stop result.

## 5. API 1 extension points

The following snippets are independent bodies of `setup(ctx)` in separate plugins; add the
corresponding manifest `extensions` entries. `ctx` is the public `PluginContext` protocol.
`call` is a `CallContext`. Metric callbacks, managed jobs and private routes expose
the health capabilities described by `HealthCallContext`. Private read routes retain their
read-only restrictions. Read-effect Umay tools use `ReadToolContext`. All IDs below are local
to the plugin. `ctx.settings` is a validated
read-only snapshot; changes take effect on the next activation. The registrations are:

### Routes

```python
def setup(ctx):
    async def status(call):
        return {"enabled": True}

    ctx.routes.add("GET", "/status", status)
```

Served at `/api/plugins/<id>/status`. Use relative paths, named path parameters and explicit
methods, never a router mount, middleware replacement, global exception handler or arbitrary
ASGI app. Callback receives validated `call.path`, `call.query`, `call.json` and a bounded
`call.body`; returns JSON-compatible data or a host `Download`. The default JSON limit is
64 KiB. Configure an input schema using the same safe schema subset as settings, and optional
bounded query fields, in `routes.add(..., input_schema=..., max_body_bytes=...)`.
GET/HEAD are read-only and use the core read timeout. Every mutation gets authentication,
Host/Origin checks, `X-HealthOS-Request: 1`, a request budget and a pre-parse body bound.
Defaults: 1 MiB JSON input, 30 writes/minute per plugin; tighter deployment limits win.
Plugin and management writes require a valid core session or bearer. When dashboard login
is disabled, expose local setup and core-only recovery, and refuse plugin writes until
authentication is configured. Ordinary plugin routes remain private. Only the exact public
receiver tuples below can use the dedicated public admission policy.

### Operator-approved read source

When an installed release has an active read-source grant, its GET callbacks and
read-effect Umay tools receive
`call.read_source_url` and an HTTP port accepting only `await call.http.request("GET", url)`.
Check for the field before using it. Use the exact base and append an optional ASCII query
of at most 2,048 encoded bytes. The base is a canonical HTTPS DNS name with a literal path
and implicit port 443. HEAD, mutation routes, jobs, metrics, readers, setup, development
callbacks and write-effect Umay tools do not receive this port.

Installed Python and JavaScript plugins are trusted code. The separate Python process
contains faults and provides no security boundary. Python code has the host's file and
network access. JavaScript runs with the operator's dashboard session. A grant records the
operator's explicit consent and helps honest plugins avoid accidental requests. Approving a
source does not confine the plugin. Install only plugins you trust.

The host supplies the endpoint-bound bearer and resolves DNS again for each request. It
connects only to a numeric address it resolved and pinned at approval. All answers must pass
the private-address and protected-stack checks. TLS trusts only the system certificate store
(`SSL_CERT_FILE` and `SSL_CERT_DIR` are ignored), verifies the hostname and connected peer,
and requires TLS 1.2 or later. An operator can add one private CA file for read sources alone
with `HEALTHOS_PLUGIN_READ_SOURCE_CA_FILE`
([configuration](../reference/config.md#private-ca-for-a-read-source)); no other connection
trusts it, and a refused file stops source reads instead of falling back. Each request uses a fresh connection, with no redirects,
caller headers, body, retry, proxy or cache. Only a successful 200 body and a safe content
type reach the callback. The full exchange, including DNS and authorization, has at most
five seconds or the callback's remaining time, whichever is shorter. The body limit is
1 MiB. Failures use fixed codes and no upstream error body.

The read-source port was added on 3 December 2026 and no released plugin uses it yet.
`response.headers["content-type"]` is `media-type` or `media-type; charset=token`, with
exactly one space after the semicolon. `media-type` is one of `application/json`,
`application/octet-stream`, `text/csv` or `text/plain`. A missing or unsupported media type
becomes bare `application/octet-stream`. The charset token uses lowercase ASCII letters,
digits and the HTTP token punctuation `` !#$%&'*+-.^_`|~ ``. Quoted values can supply a token
after unquoting. Other parameters are omitted. For a header accepted by HTTP framing, an
absent charset, malformed parameters such as duplicate charsets or a quoted control
character, or a Content-Type value longer than 4,096 bytes leaves the bare media type. The
body reaches the plugin as bytes so the plugin can decide whether and how to decode it.

The deployment must provide a host-owned `HEALTHOS_PLUGIN_READ_SOURCE_INVENTORY` file before
an operator can approve a source. The JSON file contains `services` (protected names and
aliases mapped to numeric addresses) and `networks` (private stack CIDRs). Include the
configured database and bridge endpoints, host gateway, and any sibling service aliases.
Confirm the inventory against the actual container network before enabling it and keep it
current with topology changes. The host also reads its interface, route and resolver
addresses. Missing or invalid inventory prevents reads. The application requires no
container-inspection privileges for this feature.

### Local operator HTTP API

This tree implements the private API under `/api/plugins`. The table abbreviates paths below
that prefix. Browser writes use the existing login cookie,
a matching Origin and `X-HealthOS-Request: 1`. A local CLI can use a core bearer and the
same marker. A receiver's delivery token grants no dashboard access.

| Task | Request |
| --- | --- |
| Check local setup | `GET /setup` returns whether authentication is configured. |
| Inspect the installation | `GET /api/plugins` returns safe-mode and installation status. `GET /<id>/releases/<version>` reads a retained release. |
| Browse catalog | `GET /catalog` shows the retained snapshot and its age. `POST /catalog/refresh` requests a refresh. A catalog that contradicts accepted history returns 409 with its reason: `changed_release_history` (a published version was changed or removed), `lost_entry_history`, `lost_security_history`, `catalog_rollback` (lower generation, or other bytes at the same generation) or `future_catalog` (dated ahead of this clock). |
| Review a version | `POST /<id>/preflight` with `{"version":"1.2.3"}` returns the verified manifest, receiver disclosures, configuration requirements, an expiring handle and, when comparing distinct releases, a server-calculated `changes` object. |
| Configure or cancel a preview | Pass the handle in `X-HealthOS-Candidate` on settings and secret requests or `DELETE /<id>/preflight`. The draft belongs to the initiating session. |
| Apply an action | `POST /<id>/install`, `/update` or `/enable` with `handle` and `idempotency_key`. Disable and remove under the same ID take only `idempotency_key`. Poll `GET /operations/<operation_id>` for the outcome, including a pending restart. |
| Edit configuration | `GET /<id>/settings` reads settings and secret presence. `PUT` settings with a `values` object. Use `PUT` or `DELETE /<id>/secrets/<name>` to set or clear a secret. `POST /<id>/secrets/<name>/generate` returns the generated token once. |
| Manage a receiver | `GET /<id>/receivers/<handler>` shows readiness and, when available, a confirmation. Pass it to `POST /<id>/receivers/<handler>/grant` in the same session. Use `POST /<id>/receivers/<handler>/revoke` to withdraw approval. |
| Manage a read source | `GET /<id>/settings/read-source` shows the saved URL, approval, generation, release digest, descriptor, credential presence and review confirmation. `PUT` saves `endpoint`, `generation` and `release_sha256`. `POST /<id>/settings/read-source/grant` requires those fields and the short-lived `confirmation` from the same browser session. `POST /<id>/settings/read-source/revoke` requires the generation and release digest. |
| Inspect transfers | `GET /<id>/receiver-status` shows active progress, recent imports and source metadata. `GET /<id>/operations/<operation_id>` reads one transfer. A plugin may separately declare its own `/status` route. |
| Send or download | Configure the sender through `POST /<id>/senders/<sender>/enable` or `/revoke`. Use `POST /<id>/send/<sender>` with a stable `Idempotency-Key` for a retryable manual request. `POST /<id>/exports/<exporter>` downloads the selected data. |
| Purge retained state | Review `POST /<id>/purge/preview` and pass its confirmation to `DELETE /<id>/purge` in the same session. |

An update preview inherits compatible settings from the installed version. Preview edits
take effect when the selected release activates. Deleting a draft secret override reveals
the inherited credential, if present. Rotate an adopted secret at its owner-selected source.
The comparison uses the retained installed declaration and the verified candidate declaration.
If the installed declaration cannot be read, preflight returns `installed_manifest_unavailable`.

Read-source controls require an authenticated browser session. The usual write marker,
origin and Host checks apply. Inspection never probes the destination. Approval resolves
the address set without an HTTP request. To set or remove the source credential on the
existing secret route, pass the current review confirmation in a quoted `If-Match` header.
The host checks that it matches the exact saved endpoint and generation.

### Sources and archival writing

```python
def setup(ctx):
    async def pull(call):
        body = b'{"steps":123}'  # synthetic source response
        receipt = await call.archive.append_payload(body, media_type="application/json")
        await call.archive.append_records(
            [
                {
                    "key": "day-2026-11-20",
                    "kind": "steps",
                    "body": {"steps": 123},
                    "payload_id": receipt.id,
                }
            ]
        )

    ctx.sources.add("daily", pull=pull, label={"tr": "Örnek", "en": "Example"})
```

These SDK calls own and commit short transactions, returning durable receipts. For raw plus
projection atomicity, use `call.archive.batch()` and its `batch.append_records(...)` and
`batch.project(...)`; it commits both on successful exit. Store exact response bytes before
parsing, including authenticated malformed bodies; allowlist descriptive headers, never
Authorization/Cookie. Record envelope: required `key`, `kind`, `body` (JSON value), optional
`payload_id`, `channel`, `source_name`, `device`, `start_time`, `end_time`, `source_timezone`.
Times are timezone-aware ISO 8601 strings. Every distinct content hash for `(plugin, channel,
kind, key)` is an append-only version. Duplicate deliveries are concurrency-safe no-ops;
observations and `source_deleted_at` marks are separate metadata/events. Never delete or
rewrite a raw payload or record. Unknown/unusable measurements remain archived with reasons.

`batch.project(kind, values, record_id=..., key=...)` accepts a `ProjectionKind` and
`ProjectionValues`. Every output has its own stable `key` and durable raw-version `record_id`;
one raw record may produce several `ProjectionOutput` values, even of the same kind. The
host supplies provider, source and provenance; a plugin cannot inject them in `values`.
Updates are scoped by (source, provider, kind, key) and use the latest raw version. Default
provider is `PLUGIN:<id>` and keys have the plugin namespace. A `legacy_alias` on source/reader
registration is rejected by default. Only an injected host-reviewed `LegacySourceBinding`
for that installing plugin can preserve its historical provider, key prefix or source code.
The core reserves the `APPLE` provider and `apple:` key prefix for built-in Apple records,
which use `HEALTH_KIT` as their source code. Neither manifest text nor setup grants a legacy binding.

All fourteen projection kinds have timezone-aware `start_time`. The interval kinds `steps`,
`distance`, `energy_expenditure`, `sleep_sessions` and `exercise_sessions` also require
timezone-aware `end_time` at or after `start_time`. Activity intervals retain their required
`value` and `unit`. Accepted scalar fields are `value` and `unit`, plus `metric_type` where indicated:

| Kind | Unit / additional accepted fields |
| --- | --- |
| `steps` | interval, `count` |
| `distance` | interval, `m` |
| `energy_expenditure` | interval, `kcal` |
| `heart_rate`, `resting_heart_rate` | `bpm` |
| `heart_rate_variability` | `ms`; `value` represents RMSSD; SDNN is preserved separately in `metrics.sdnn_ms`, never relabeled as RMSSD |
| `oxygen_saturation` | `percent` (0–100) |
| `respiratory_rate` | `breaths/min`, optional `metric_type` retaining the measurement type |
| `vo2_max` | `ml/kg/min`, optional `metric_type` retaining the measurement type |
| `weight` | `kg` |
| `temperature` | `degC`, optional `metric_type` retaining the measurement type |
| `sleep_sessions` | interval and `stage` (`awake`, `asleep`, `core`, `deep`, `rem`, `in_bed`, `unknown`, `night`); optional `duration_seconds`, `deep_sleep_seconds`, `light_sleep_seconds`, `rem_sleep_seconds`, `awake_seconds`, `efficiency` |
| `exercise_sessions` | interval, `exercise_type`, `duration_seconds`, `calories_kcal`, `distance_meters`, `metrics`, `scalar_summary`, `activity_summary` |
| `scalar_metrics` | required `value`, `unit`, `metric_type`; optional bounded JSON `attributes` |

Numeric values must be finite; unknown fields, units or unsupported values fail projection
validation while their raw evidence remains preserved. Metric/summary mappings contain
bounded JSON, with SDNN in milliseconds. Host adapters own row preparation and persistence.
The SDK checks the following per-field bounds before projection rows reach the persistence sink.
For `NUMERIC(p,s)`, the absolute value must be at most `10^(p-s) - 10^(-s)`;
values beyond that bound are rejected even if rounding to the column scale would fit.
Integers are compared exactly; floats use their decimal string representation. Extra
fractional digits within the bound may be rounded to the column scale by storage.

| Kind | Numeric field(s) | Storage precision and scale |
| --- | --- | --- |
| `heart_rate`, `resting_heart_rate` | `value` | `NUMERIC(10,3)` |
| `heart_rate_variability`, `vo2_max` | `value` | `NUMERIC(12,4)` |
| `oxygen_saturation` | `value` | `NUMERIC(8,4)`; the tighter 0–100 range still applies |
| `steps` | `value` | `NUMERIC(20,3)` |
| `distance`, `energy_expenditure` | `value` | `NUMERIC(18,5)` |
| `temperature`, `respiratory_rate` | `value` | `NUMERIC(10,4)` |
| `weight` | `value` | `NUMERIC(12,5)` |
| `scalar_metrics` | `value` | `NUMERIC(24,8)` |
| `sleep_sessions` | `duration_seconds`, `deep_sleep_seconds`, `light_sleep_seconds`, `rem_sleep_seconds`, `awake_seconds` | `NUMERIC(14,3)` |
| `sleep_sessions` | `efficiency` | `NUMERIC(8,3)` |
| `exercise_sessions` | `duration_seconds` | `NUMERIC(14,3)` |
| `exercise_sessions` | `calories_kcal` | `NUMERIC(14,4)` |
| `exercise_sessions` | `distance_meters` | `NUMERIC(16,4)` |

For example, heart rate accepts `9999999.999` and rejects `10000000` (and `1e30`).
Non-null strings must be nonempty. Scalar `unit` and VO₂ `metric_type` accept at most
64 characters; scalar, temperature and respiratory `metric_type`, and exercise
`exercise_type`, accept at most 128 characters. These limits count characters, not UTF-8
bytes. Canonical units and the sleep stage vocabulary remain restricted as above.
The projection `key` and `record_id` each accept 1–512 characters. Nested JSON mappings,
including SDNN, retain the bounded JSON contract rather than SQL numeric column limits.
All projection identifiers and text, including nested JSON keys and strings, reject NUL
and unpaired Unicode surrogates before persistence. Valid supplementary characters remain
accepted within the character limits.
Each complete projection shares a 10,000-node and 1 MiB JSON byte budget across its
identifiers, fields and nested summaries, using conservative byte accounting and counting
every occurrence even when Python containers are shared. Keys count as nodes; UTF-8 strings
include JSON escaping in the byte budget. JSON integers have at most 256 magnitude bits,
checked before decimal serialization.

An HRV output may omit `value` when it supplies finite numeric `metrics.sdnn_ms`; `unit`
may then be omitted because the metric key specifies milliseconds, or explicitly be `ms`.
An HRV output with `value` requires `unit = "ms"`. Sleep stage `night` represents a summarized
night; `duration_seconds` retains total sleep and the separate stage durations remain in
seconds. Missing sleep duration/efficiency measurements may be omitted or null. Segment
rows use the same duration fields; an absent summary never becomes a fabricated zero.
Exercise `calories_kcal` and `distance_meters` may likewise be omitted or null when the
workout has no such measurement; supplied numbers must remain finite. These nulls never
become fabricated zeroes and do not relax numeric validation for other projection kinds.
Generic scalar measurements allow null `value` and `unit`: a text category keeps its
original value in `attributes["value"]` instead of inventing a numeric measurement. For
example, `metric_type = "example:standing-category"` has `value = null`,
`unit = null` and `attributes = {"value": "standing"}`. Numeric
scalar values remain finite numbers. These nulls and `attributes` are accepted only for
`scalar_metrics`; dedicated measurements retain their numeric value and canonical unit.
`archive.query` and `archive.daily` merge retained legacy and new projections with the same
provenance-aware shapes. `archive.replay(kind, since="YYYY-MM-DD", transaction=tx,
page_size=5000)` yields bounded pages of latest raw versions across both stores from UTC
midnight. Page size is 1–5000; the caller owns one transaction for the complete replay.
Projection changes and bookkeeping commit once on success, roll back on failure; retries
are idempotent. Replay pages contain `ArchivedRecord` envelopes including durable `record_id`,
source, provider and content hash. Use `archive.batch(transaction=tx)` to project within
that caller-owned transaction; a nested batch neither commits nor rolls it back itself.
No replay rewrites raw evidence.
Use `ctx.normalizers.add(local_id, callback)` (part of `sources`) for replay from receipts.
`ctx.readers.add(...)` (also `sources`) registers `daily`, `heart_rate`, `workouts`,
`archive_bounds` and `devices` callbacks, plus localized source labels, a stable source code,
and optional duplicate/source-match policy. The reader's source code must equal its plugin
ID, or match the code in an explicitly requested host-approved legacy binding owned by that
plugin. Their typed SDK shapes mirror the existing
`ArchiveReaders`, `DailyRead`, `HeartRead`, `WorkoutRecord` and `ArchiveBounds` contracts;
the SDK re-exports equivalents without authors importing service implementations.
Readers need no live source credentials. Return alternatives, never sums of competing sources.
A registration with `daily` may declare a nonempty `daily_metrics` sequence drawn from
`resting_bpm`, `hrv_ms`, `steps`, `spo2` and `sleep_seconds`. Empty sequences,
duplicates, unknown names and declarations without a `daily` callback return
`invalid_daily_metrics` during registration. The host calls a declared reader when the
requested measures intersect its declaration and ignores cells outside the declaration.
Omitting it keeps the reader eligible for all five measures. A `DailyValue` can carry
an optional `definition`. Use `RMSSD` or `SDNN` for `hrv_ms`, and `daily_average`
or `mean_distinct_timestamps` for `spo2`. Omit the field for other measures. Combined
reads use the fixed definitions `daily_step_total` for `steps` and `resting_heart_rate`
for `resting_bpm`. Existing reader values without a definition still appear on the dashboard.
A duplicate policy is a pure function over `SourceCandidate` values. Candidate identity is
`CandidateKey(source, provider, record_id)`, never a bare ID; candidates are ordered by
start time then record ID, with source/provider as deterministic final ties. `SourceSelection`
returns selected/secondary keys and `(secondary, primary)` holder pairs. Follow the actual
primary holder, including a third provider, exactly once; reject cycles, unknown keys and
multiple holders. It cannot delete evidence. `HeartRead.resolve_minutes` asks the host to
retain every timestamp-deduplicated sample from the preferred reader within each minute,
then fill only missing minutes from later readers in precedence order. A minute can retain
multiple distinct timestamps from its selected reader; preserve source alternatives instead
of summing competing readers.
`DeviceCandidate` carries a qualified key, current/previous names, model/form factor,
first/last import, latest data, channels and counts. `merge_devices` returns `DeviceMerge`
(primary key, member keys, providers, newest data), retaining standalone candidates and
original source metadata in deterministic order. Matching is pure and host-validated.
`availability` returns `SourceAvailability(source, provider, available, bounds, reason)`;
reasons are `empty`, `disabled` or `unavailable`, not credentials or health values.
The host alone maps known source codes to interpretation metadata. Plugins cannot supply
arbitrary Umay prompt text; refresh thread definitions with a new immutable catalog after
activation changes. Registry review checks cross-provider matching explicitly.

```python
def setup(ctx):
    async def daily(call, window):
        return await call.archive.daily("steps", window=window)

    ctx.readers.add(
        "daily-view",
        source_code="example.daily",
        daily=daily,
        daily_metrics=("steps",),
        label={"tr": "Örnek", "en": "Example"},
    )
```

Combine this setup body with the source setup above to register both in one plugin.
Readers and pull sources share the `sources` registration namespace, so their local IDs
must be distinct (`daily-view` and `daily` here).

`archive.daily` is a simple normalized projection reader; complex overlap/sleep rules use
`call.archive.query` with bounded filters or plugin readers. Query rows are ordered by measurement start and normalized key. They carry
`kind`, the local output `key`, normalized row `id` and `normalized_key`, exact raw
`record_id`, `source_record_id`, `source`, `provider`, `channel`, `raw_kind`, `source_key`,
`content_hash`, `device`, `source_timezone` and a `values` mapping with UTC ISO timestamps.
The half-open query window includes overlapping intervals. Daily sleep reads use wake day.
Queries and daily reads exclude quarantined rows and outputs from superseded raw versions,
including when the latest raw version produced no normalized measurement. Measurements from
different channels and devices remain separate daily alternatives. Archive reads use the
default 90-day, 50,000-record and 16 MiB input budgets. The SDK's archive reads are scoped
to the calling plugin's source and its approved legacy binding, if any. For selected dashboard readings across core providers, use `call.health`.

Source selection is stored per
plugin; `HEALTHOS_SOURCES` continues to mean built-in sources. A migration adapter can map a
legacy source selector onto a plugin, without hard-coding a particular plugin into the SDK.


### Combined health reads

Use `call.health.daily("resting_bpm" | "hrv_ms" | "steps" | "spo2", window=window)`,
`call.health.sleep_sessions(window=window)` or
`call.health.coverage(metric, window=window)`. All accept `contract_version=1`.
`CivilWindow(first, until, timezone)` takes ISO civil dates and an IANA timezone. The first
day is inclusive and the until day exclusive. **Known limit (plugin API 1):** routes, jobs and
Umay tools do not receive the installation's selected timezone; only the page has it, as
`host.timezone`. Take the zone as an explicit request or tool argument (the page can pass
`host.timezone`), and refuse a call without one, for example with a `timezone_required` error,
instead of assuming UTC or the server's zone. A Umay tool gets the zone only if the model
passes it, so say in the tool description that it is required. Adding the zone to the call
context would change the SDK contract and is deferred. A local day can span 23 or 25 hours. A
window can contain today's partial day, with a maximum of 31 days and no future days.
Each call uses its own read-only transaction (PostgreSQL REPEATABLE READ READ ONLY).
`cutoff_at` is the host's UTC time as that transaction opens. Successive calls can see
different commits. The callback uses one captured reader generation, archive list and
source-precedence policy for all of its reads.

- Daily rows carry `date`, selected `source` and `provider`, `value`, `unit`,
  `definition`, `method_version`, `missing_reason`, `evidence` and `ref`. Resting
  heart rate is in bpm and HRV in ms. Compare HRV within its definition, RMSSD or SDNN.
  A measured zero remains zero. An unselected day keeps its unit and has a null value and
  `no_selected_measurement`.
- `steps` uses `count` and `daily_step_total`. The dashboard apportions Google intervals
  by elapsed time, reads Garmin daily totals and selects among Apple device and delivery
  channel records. Apple step evidence includes every accepted record that enters the selection,
  including losing device and channel candidates and metadata used to determine coverage.
- `spo2` uses `percent`. `daily_average` is the provider's reported daily average.
  `mean_distinct_timestamps` is the direct Apple mean of selected samples at distinct
  times in the local day. These definitions do not imply all-day measurement.
- Both measures return the dashboard's selected value. Today's row gives the value
  visible at the read cutoff and is marked partial in coverage. No projection to a full
  day is made. If a selected value cannot be represented in binary64 or is an integer with
  magnitude greater than 2^53, the read returns `read_context_unavailable`.
- Known source and provider codes keep their spelling, and unknown values in selections
  or the source order use `OTHER.<16 lowercase hex digits>` derived from the canonical digest.
- Sleep rows carry `session_id`, the original UTC `start` and `end`, `wake_date`,
  the same selection/value/evidence fields and `assumptions`. The window filters by
  wake day in its timezone, including daytime sleep. A session can start before the
  window. `value` is the estimated seconds asleep. The same day can have several
  sessions and they can overlap, so their sum can differ from the dashboard daily total.
  Coverage counts each wake day with a measured session once.
- HealthOS 0.3.0.1 first accepts `sleep_sessions(window=window, include_roles=True)`.
  With the flag, `role` is `main` or `additional`, following the dashboard's choice for
  that wake day. Each row repeats `main_by`, which is `rule` for automatic selection,
  `user` for a manual choice and null when there is no main session. For records tied in
  every field the rule compares, it assigns the main role to one record deterministically.
  The plugin can identify that record by its session ID and evidence. The wire omits
  both fields by default and the SDK decodes them as null. Older hosts refuse the flag
  as an unknown request field through the worker protocol. The SDK propagates that
  failure and plugins that require roles must treat it as roles unavailable.
  Roles are part of the opted-in receipt members and their input digest. Cite `page.ref`
  when the calculation uses the wake day's assignment across sessions. Session IDs
  and evidence IDs stay the same when the choice changes.
  A metric published from a role-aware page stores those roles in its input record.
  On hosts older than 0.3.0.1, summary history remains readable and full history fails to decode.
- Each response carries its contract version, metric, window, cutoff, reader scope,
  source-precedence policy, coverage and top-level receipt. The scope lists archives
  actually called in reader order plus skipped archives and reasons. Core readers use the
  Google archive (including relayed platforms), stored Garmin data, DEMO and direct Apple
  when enabled. FIT has no daily reader. A disabled direct Apple archive is reported as
  skipped. A called archive can contribute zero selected rows. Each call evaluates the
  eligible plugin readers once with the same single-measure window and precedence as
  dashboard history. Core winners retain their receipts and evidence. A reader that wins
  `hrv_ms` or `spo2` must supply the definition. If that winner omits it, the daily or
  coverage call returns `reader_scope_unsupported` for the whole window without receipts.
  When a plugin wins `sleep_seconds`, the same error applies to `sleep_sessions()` and
  `coverage("sleep_sessions")` because those methods require individual sessions.
- Coverage counts days with a selected value, lists closed days without one and marks
  today's partial day and value presence. It describes selected values only. The coverage
  method also returns groups by source, provider, reader origin when present, definition,
  method and unit, and evidence
  for the contributing rows. Evidence gives up to 64 sorted unique, versioned IDs plus a
  digest, count and completeness flag for the full set. A projection witness identifies the
  accepted normalized input. It does not prove a link to a physical raw record. This also
  allows reads from DEMO, which has only normalized inputs.
- A selected plugin daily value carries `selected.origin` with `kind: "plugin_reader"`,
  `plugin_id`, `reader_id` and `release_digest` from the host's verified release. The row
  uses `plugin/daily/1` and carries a `reader.<64 lowercase hex digits>` witness that
  binds the plugin's declared value and definition to that release. The witness supplies
  no proof of a physical measurement. Reader-backed receipts use `host_read` provenance
  when published, and retained history keeps the origin in its selection groups.
- API 1 covers resting heart rate, HRV, steps, SpO₂ and sleep sessions.
  Other measures have no combined read in this version. `oxygen_saturation` is a
  projection type. Combined reads return `unsupported_metric` for that name.

Health methods are available in metric callbacks, managed jobs, private routes and
read-effect Umay tools.
Setup, lifecycle hooks, source readers, event subscribers, imports, receivers, exporters,
senders and write-effect Umay tools do not receive them. A refresh inherits these restrictions across
nested metric callbacks. In a restricted refresh, health reads and metric history return
`read_context_unavailable` while legacy metric publications remain available. The manifest
must declare `health_data` as `read` or `write`. A call with `none` returns
`health_declaration_required`. This is a contract check and the full-access notice in §1
applies to all three declarations. The `write` declaration still uses a read-only
transaction here.

A response covers the whole window, up to 256 sleep rows and 256 KiB. There are no health
cursors. A callback may start up to 32 reads, including reads that later fail. In a metric
callback the read window must fit inside the metric's window. Delivered rows and encoded
bytes share the metric input budget with archive and history reads. The receipt ledger
keeps a separate memory limit. A budget failure blocks publication even when the
callback catches it. Codes are `unsupported_contract`, `unsupported_metric`, `invalid_window`,
`window_outside_metric`, `health_declaration_required`, `read_context_unavailable`,
`reader_scope_unsupported`, `recursive_call`, `metric_input_budget` and `metric_output_budget`. Runtime
admission and timeout codes still apply.

Worker readers share up to one second for a dashboard or device request. If a reader
cannot contribute to that response, the host can report it in `unavailable_readers`.
Core and completed reader data can still be shown. A combined health read uses the
calling callback's remaining time. If a required reader cannot be evaluated because of
time, capacity or availability, the entire read returns `read_context_unavailable`
without a receipt. A successful empty reader response is evaluated normally.
If the calling plugin owns a required reader, the host returns `recursive_call`
before dispatching any readers. Use `call.archive` to read the plugin's own data.

### Core scheduler and after-sync events

```python
def setup(ctx):
    async def refresh(call):
        await call.metrics.refresh("daily-score")

    ctx.jobs.add("refresh", refresh, interval_seconds=300)

    async def after_sync(call, event):
        await call.jobs.enqueue("refresh", dedupe_key=event.id)

    ctx.events.subscribe("sync.completed", after_sync)
```

`jobs` covers managed jobs and event subscriptions. Alternatively supply `cron` as a mapping
of UTC `minute`, `hour`, `day_of_week` to validated APScheduler-compatible field strings.
Exactly one of interval/cron is allowed; minimum interval 60 seconds. Defaults match core:
`max_instances=1`, coalesce, misfire grace 3600 seconds. Job IDs are qualified with plugin ID.
Callbacks are tracked/drained by the core runtime. Job total timeout defaults to 300 seconds.
After-sync events originate **after** successful commit, include ID/source/window/counts,
and contain no raw health values. An outbox makes delivery at least once across restart;
handlers deduplicate event IDs. Callback failure never rolls back a completed sync. Enqueueing
work is bounded. Reserve queue and disk capacity before admission, aggregate skipped disabled
deliveries with a cursor and count, and suspend new plugin intake with a visible capacity
status at the high-water mark. Preserve accepted evidence and keep core sync independent.

Jobs and event deliveries that record `outcome_unknown` leave the automatic retry queue.
Capacity refusal can leave work eligible for retry without a callback having run. If the
main application exits before recording a final outcome, an expired running lease can
allow another attempt. Deduplicate durable side effects using the job or event identity.

### File import and inbound webhooks

```python
def setup(ctx):
    async def import_file(call, chunks, operation):
        await call.archive.append_stream(chunks, operation=operation)
        return {"status": "complete", "records": 0, "new": 0, "rows": 0, "skipped": 0, "invalid": 0}

    ctx.imports.add(
        "file",
        import_file,
        media_types=["application/octet-stream"],
        max_upload_bytes=8388608,
        max_uncompressed_bytes=16777216,
    )

    async def receive(call, body):
        await call.archive.append_payload(body, media_type="application/json")
        return {"status": "complete", "records": 0, "new": 0, "rows": 0, "skipped": 0, "invalid": 0}

    ctx.webhooks.add(
        "inbox",
        receive,
        secret="receiver_token",
        max_body_bytes=1048576,
        requests_per_minute=30,
    )
```

These minimal callbacks archive bytes only and return an `ImportSummary` with zero record
and projection counts. A parser must report its actual processed, new, projected, skipped
and invalid record counts in the same shape after processing completes.

Import URL: `/api/plugins/<id>/imports/file`. `chunks` is an async bytes iterator;
`operation` supplies ID, progress and cancellation. Raw-file MIME types are explicit registration
allowlists. An XML/ZIP import can declare
`application/xml`, `text/xml`, `application/zip` and `application/octet-stream`.
The host decodes a percent-encoded basename from `X-HealthOS-Export-Filename` into
`call.filename`, rejecting paths, invalid escapes and control characters. It handles filename sanitization,
concurrent-import exclusion and status, available at `/api/plugins/<id>/operations/<op>`.
The final HTTP response is 200 with `ImportSummary`: `status`, `records`, `new`, `rows`,
`skipped`, `invalid`; counts are nonnegative integers. Duplicates return the same summary
shape with no repeated writes. `ImportProgress` has `operation_id`, stage (`transfer`,
`processing`, `complete`, `failed`, `cancelled`), `completed`, nullable `total` and optional
final `summary`. Counts refer to bytes during transfer and records during processing;
unknown totals remain null. Distinguish transfer completion from processing completion.
HTTP upload limits apply to streamed uploads; an explicitly owner-selected CLI file has
no HTTP size ceiling, while decompression/ratio/capacity and cancellation limits still apply.
Plugins must enforce format, decompression/ratio/entry-count and XML/entity limits appropriate
to their format. The import callback can await
`operation.parse(chunks, parser, consume, encoding="raw", member=None)`. The synchronous
`parser` receives a byte iterator on a managed worker and yields raw records. The host
awaits each bounded batch through `consume` before admitting another batch and returns
the processed record count. Supported encodings are `raw`, `xml`, `gzip`, `gzip-xml`,
`zip` and `zip-xml`. Supply the exact member name for a multi-file ZIP. XML mode
refuses DTDs and entities declared by the document. Cancellation waits for an in-flight
batch to release its resources. Earlier committed batches remain available.
For large files `archive.append_stream` stores chunked byte evidence with a final digest;
partial streams are marked incomplete and preserved, never served as a complete receipt.

The host owns the file or HTTP upload and the import lease. The worker pulls byte
chunks of up to 64 KiB as it consumes them. A local file's path stays with the host. Archive reservation or
worker checkout can be refused before the first archive chunk is accepted. Retry HTTP
`503/runtime_capacity` according to the caller's delivery rules. An HTTP
`503/outcome_unknown` requires reconciliation before redelivery. File recovery starts
a fresh intake from the owner-selected file after opening the old receipt for recovery.
See the [operator procedure](../RUNBOOK.md#reconcile-an-uncertain-plugin-outcome).

Local webhook URL: `/api/plugins/<id>/webhooks/inbox`. It still requires UI
authentication, plus a rotating per-plugin bearer secret in `X-HealthOS-Webhook-Token`.
The host validates exactly one such header, compares constant-time, applies separate
unauthorized/authorized budgets (`requests_per_minute`, integer 1–1000, default 30 each), then reads the bounded body. The
host checks timestamp/nonce freshness when supported by the source, and atomically records
the delivery key (source ID or stable payload digest) and processing outcome before acknowledging
a duplicate. A normal retry can resume an eligible incomplete receipt. A receipt marked
`outcome_unknown` requires review and an explicit reopen before it can resume. Deduplicate
external effects using the stable delivery identity. Require
bounded parsers, safe decoding, parameterized SQL and synthetic malformed inputs. Reserve
space before accepting evidence, including malformed input and incomplete streams. The extra
header avoids collision with `Authorization` used for the UI token. Inbound clients send
`X-HealthOS-Request: 1`; browser cross-origin writes remain rejected. A missing secret gives
503, invalid auth 401, disabled handler 404, oversized body 413, bad data 400, duplicate 200.

A declared public receiver adds an optional phone transport to the same handler. Setup only
binds a callback by name. Public delivery is off after installation and registry approval.
The effective allowlist intersects an active verified registration with an independent
operator grant bound to plugin identity, descriptor digest and exact HTTPS endpoint. Enabling
a plugin, selecting a source or setting an endpoint grants no public access. The operator
provisions the dedicated file secret, confirms the endpoint and applies/reloads exact ingress
rules. Endpoint/owner/descriptor changes or removal invalidate the grant. Disable/revoke closes
admission immediately even with stale ingress; safe mode, failed activation and restart
before publication have no active receiver. Report local grant and deployment verification
separately. No new listener or port is allowed; UI and private APIs remain on loopback.

Host validation, both UI-token modes and dispatch share one request-stable host-owned policy.
Match HTTP POST, canonical literal raw path, no query, and exactly one valid Host matching
the operator's external HTTPS authority (DNS case/default-port normalization only). Reject
local authorities, duplicate/conflicting Host, port mismatch, encoded aliases, redirects,
trailing slashes, other verbs and WebSocket upgrades. Ingress preserves Host; forwarded
headers never establish authority. Public hosts reach only enabled tuples, even with UI auth.
The phone sends exactly one `Authorization: Bearer <handler token>`; cookies, UI tokens,
write markers and custom webhook headers are neither required nor sufficient. Never issue
sessions, redirect to login, expose status or pass credentials/session handles to callbacks.
Local imports and management keep core auth, Origin and deliberate-write checks.

Before the first ASGI body read, read the private token file afresh (live rotation), compare
bearer bytes in constant time and charge separate authorized/unauthorized per-handler budgets.
Return 401 for invalid credentials, 503 for missing/unreadable/short secrets, 429 for an
exhausted bucket, 404 for disabled handlers, 409 for busy imports and 415 for unsupported
input MIME where applicable. Reject excessive
Content-Length before reading; count all streamed bytes, including absent-length requests.
Malformed/mismatched length gives 400; overflow gives 413. Only admitted bytes reach the
archive/parser; authenticated malformed data is preserved and returns 400. Completed or
duplicate imports return 200 and the summary. Receiver successes/errors use app CSP, nosniff
and no-store. App/proxy diagnostics contain only handler ID, status, counts and safe reason
codes, never headers, credentials, bodies, query strings or health values.

`call.headers` and the byte archive accept only `automation-name`, `automation-id`,
`automation-aggregation`, `automation-period`, `session-id`, `content-type`, `user-agent`,
case-insensitively, with each value truncated to 255 characters. All other headers are
stripped, including Authorization and Cookie.
These metadata remain private archive evidence. `call` contains no UI session handle.

### Exporters and senders

```python
def setup(ctx):
    async def export(call, selection):
        return call.download(
            b"metric,value\nsteps,123\n", media_type="text/csv", filename="summary.csv"
        )

    ctx.exporters.add("summary", export)

    async def send(call, selection):
        body = {"steps": 123}  # synthetic example
        await call.http.post("https://api.example.org/health", json=body)

    ctx.senders.add("summary", send, hosts=["api.example.org"])
```

Export request is a guarded POST under `/api/plugins/<id>/exports/summary`, returning a
no-store attachment; large results stream with bounded chunks and cancellation. The HTTP
owner holds admission, call context and the published generation through final response
sending or cancellation. The host requests the next chunk when it can send it. Ready
bytes also travel on demand. Their known length can be sent as `Content-Length`. A route's
`HEAD` response sends headers and closes the download without reading its body. Iterator
cleanup is acknowledged by the worker. Worker downloads have a 128 MiB ceiling.
Keep large payloads on the declared byte-stream paths and use structured JSON only within
the callback limits. Selection is
a validated object containing start/end dates, timezone and metric/source filters. Sending
is a guarded POST under `/api/plugins/<id>/send/summary` or an explicitly configured job/event
subscription; installing a plugin never starts health-data sending. It requires declared
hosts, an operator-enabled destination, and the project's authorization for that external
service. The registry exception covers GitHub, not arbitrary health-data destinations.
Until the maintainer defines a broader destination policy, enable each new service only after
a named maintainer decision. The implementation still ships the full sender extension.

The SDK HTTP client enforces exact declared/approved hosts, HTTPS port 443, TLS verification,
no URL credentials, explicit connect/read timeouts (5/30 seconds), 8 MiB response limit
and value-free failures. Use one request to the configured final URL. Never follow redirects,
reuse validators, accept a 304, use proxy environment settings or automatically retry a send.
Bound the whole exchange, including DNS and a slow body, to 60 seconds. Resolve once, reject
the entire result if any address is disallowed, dial an approved IP and verify the original
hostname with SNI and certificate validation. Ordinary egress requires public unicast IPs.
Exclude IPv6 site-local, mapped and transition addresses as well as private, reserved,
loopback, link-local and metadata destinations. Use the shipped HTTP implementation's
framing parser, require unambiguous framing, and bound actual bytes even without a length.
Reject Content-Length and Transfer-Encoding on informational and 204 responses. Limit
combined response headers, chunk metadata and delimiters to the body limit plus 64 KiB.
Never pass exception text, URLs with credentials, headers or bodies to diagnostics.

A local sender requires a separately configured exact operator destination and explicit local
approval. SDK checks are guardrails; full-privilege Python can open its own network connections. Plugins must not
bypass them to conceal undeclared communication. Retries for non-idempotent sends require a
receiver-supported idempotency key. Audit includes destination and counts, never payloads.

### Derived metrics and Umay tools

```python
def setup(ctx):
    async def score(call, window):
        return {
            "value": 1.0,
            "unit": "score",
            "method_version": "example/1",
            "evidence": ["synthetic-record-1"],  # Example of an input record ID.
        }

    ctx.metrics.add("daily-score", score, unit="score", method_version="example/1")

    async def explain(call, arguments):
        return {"method": "example/1", "meaning": "Synthetic demonstration"}

    ctx.umay.add(
        "explain",
        explain,
        description={"tr": "Yöntemi açıkla", "en": "Explain method"},
        input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
```

`metrics` and `umay_tools` are separate manifest kinds. An accepted metric publication
stores the method, evidence, uncertainty and missing-data state. A legacy numeric value
requires at least one nonempty string reference, such as an archive `record_id`. A missing
value (`None`) with a `missing_reason` may have an empty evidence list. Legacy publications
are stored as `declared`. The host hashes declared references and shows only approved codes
or `plugin_reported_*` for their reason text.

`await call.metrics.refresh(local_id, window=window)` builds the result for a civil window.
Explicit publication windows and exact history filters use the metric day limit (90 days
by default). Without a window, refresh keeps the original rolling 24 hours. A metric
callback may return `call.metrics.result(value=value, inputs=(page.ref,), parameters={})`. Only receipts from
that same metric invocation are valid. A top-level receipt selects the entire read and row
receipts select a subset. The host stores the read window, cutoff, scope, coverage,
precedence and selected input evidence. Numeric output with empty evidence is refused.
If the selected receipts mix RMSSD and SDNN for HRV, or `daily_average` and
`mean_distinct_timestamps` for SpO₂, only an absent value with
`missing_reason="mixed_definition"` is accepted. The check uses all members behind those
receipts. A subset can select rows of one definition. Different step methods share
`daily_step_total`. Parameters allow up to 16 versioned names with boolean or numeric
values. They carry no strings or settings objects.

The database is the source of metric history and a new publication is accepted after commit.
The host adds a version within each metric and logical window for different inputs. An
identical host-read publication returns the existing version, including at the storage
quota. A different result for the same verified input raises `result_conflict`.
Independent `declared` publications can create new versions because their inputs are
unknown. Value is stored in binary64. Integer/float type and the sign of zero are not
preserved. Integers outside ±2^53 are rejected. Publication keeps the process-local limit
of 30 writes per minute per plugin and the callback timeout. A cancelled or expired
callback cannot start a new publication. Withdrawal waits for a write already accepted
into its commit section. A record that still exceeds 128 KiB after reducing the sample
members returns `metric_output_budget`. The cumulative limits of 16,384 rows or 64 MiB
per metric and 65,536 rows or 256 MiB per owner return `history_quota`. Past versions are
preserved.

`call.metrics.history(local_id, *, window=None, limit=20, cursor=None, detail="full")`
returns a page in descending ID order for the verified owner. A civil window filters to
versions of that exact window, with the latest version first. It requires `read` or
`write` in a metric callback, managed job or private route. Up to 64 items fit on a page.
Use `next_cursor`, the last delivered
identity as a positive decimal string of at most 20 digits, to continue. Full pages are
bounded at 256 KiB. Summary pages are bounded at 64 KiB and keep input digests and counts
without the sample members. Each page is read from stored values. Removing or disabling a
plugin, safe mode and release rollback preserve the rows. Reinstalling under the same
verified owner recovers access. An unrelated owner using the same plugin ID has its own
history. Development trees have separate ownership. There is a local CLI (§8). This
version has no history screen, HTTP API or deletion command.

Key publication and history diagnostics are `invalid_ref`, `invalid_metric_result`,
`mixed_definition`, `invalid_cursor`, `result_conflict`, `history_quota`, `history_busy`,
`plugin_write_budget`, `metric_input_budget` and `metric_output_budget`. The application
also reports `plugin_unavailable`, `runtime_capacity` and `callback_timeout` through its
existing callback limits.
Storage admission can also return `archive_capacity` when the local reservation fails.

Existing core method versions and source semantics do not change when a metric is registered.
Default metric limits are 90 days, 50,000 records, 16 MiB input and 64 KiB result. Tighter
built-in action limits still apply. Tool arguments use the
safe schema subset above and results must be JSON within 64 KiB. Names on the model side
are `plg_<namespace>__<name>_<tool>` with hyphens encoded as underscores, total at most 64
characters. Registry and host reject collisions or overlong names.

Tools reuse the ephemeral Umay session, concurrency/cancellation limits and transfer receipts.
Descriptions of enabled plugin tools enter the thread's immutable catalogue sent to OpenAI
through the optional bridge. The catalogue binds the bridge policy/probe digest. A new thread
is needed after enable/update. No persistent memory, chat relocation, arbitrary shell bridge
tools or weakened bridge allowlist. The interface must disclose transfers to OpenAI.
Tools declare `effect="read"` (default) or `effect="write"` at registration.

A read-effect tool uses `ReadToolContext`, with settings, read-only DB transactions,
archive queries, managed work and the selected daily, sleep session and coverage reads
described above. Health reads use the calling release, selected sources, callback deadline
and route health budgets. Metric history and refresh, enqueueing jobs, archive append and
secret reads are unavailable. With an active source grant, `ApprovedReadTool` adds the
approved base and the bounded GET port. The host adds the source credential to that GET
and excludes it from the tool context and result.

During a user-started turn, read tools run without per-call confirmation. Their
results go to OpenAI and can include selected health data and exact external intervals or
labels, within the 64 KiB serialized result limit. OpenAI's terms govern retention.
Accessing a plugin route alone never starts a provider turn. The in-memory receipt shows
the tool name, outcome, destination and response byte count after handoff to the bridge.
The operational log records numeric totals only. [Transfer receipts](../UMAY_TRANSFER.md)

Exporting, sending or changing settings requires a guarded core confirmation showing the
exact tool, normalized arguments and destination. Store a single-use server grant bound to
their digest, session, thread, catalog and operation, expiring after 120 seconds. Consume it
atomically at dispatch, check configured destinations, and invalidate on logout, cancellation
or catalog change. Treat model text, tool descriptions/results and imported text as untrusted.
Only an authenticated UI action can issue a grant. Core `health_archive` can consume registered read capabilities without
renaming its tool or changing existing no-plugin JSON responses.

### Frontend cards and pages

The host discovers the manifest module/styles/strings and calls its exported `mount` only
for a visible assigned slot. One module can implement multiple declared slots:

```javascript
export function mount(root, host) {
  const heading = document.createElement('h2');
  heading.textContent = host.t('summary');
  root.append(heading);
  return () => root.replaceChildren();
}
```

`mount(root, host)` returns cleanup; host catches rejected mounts and displays a local error.
`host.slot` identifies `overview.card`, `system.panel` or `plugin.page`; `host.locale` is
`tr`/`en`; `host.t(key)` reads matched dictionary keys; `host.api(path, options)` addresses
only the plugin's API prefix and applies core auth/CSRF/error handling. Settings, secrets,
receiver and sender approvals, and installation actions are reserved for the core management UI.
`host.subscribe(callback)` delivers date/source/locale changes and returns an unsubscribe
function. `host.operation(id)` asks the host to track a long operation by its ID.
`host.requestLayout()` asks for a bounded remeasure.
`host.upload(path, file, {onProgress, signal})` sends a same-origin authenticated raw-file
upload to the plugin API, encoding its basename header and applying core write/Origin guards.
`onProgress({completed, total})` reports transferred bytes (nullable total); the returned
promise resolves to the final import summary after processing. Cancellation uses the supplied
AbortSignal. Session expiry rejects with `code="session_expired"`, stops polling and invokes
the core sign-in flow without retrying a write. `host.timezone` is the selected IANA timezone;
`host.formatDate(value, options)` uses it and the selected locale; `host.formatNumber(value,
options)` uses the selected locale. No browser-default timezone assumptions. Upload/status
polling must not overlap and must stop on cleanup or page hide. Cleanup must remove event
listeners, timers, observers and owned DOM. No imports from core frontend internals.

Installed same-origin JavaScript has the user's application authority, including direct calls
to core APIs. Review browser storage, navigation, bundled code and exports. The host owns
installation, approval and recovery DOM. It renders labels and catalog content as text with
prototype-safe form maps. Reject reserved prototype keys in generated settings forms. A catalog preview never imports plugin code or renders active assets.

The authenticated asset route serves the union of the declared module, styles and extra assets,
all regular files under `frontend/`, at `/api/plugins/<id>/assets/<sha256>/…`. Check the active
digest and enabled state on every request. Allow only JS, CSS, PNG, WebP and WOFF2 with their
fixed MIME types and nosniff. The host parses locale dictionaries separately. Unlisted paths,
HTML, SVG and source maps are never served by this route. Authors may use computed imports
and CSS URLs. An omitted dependency under this route fails when requested. The checker verifies
declarations and files, without inferring dependencies or interpreting JavaScript or CSS.

The dashboard document supplies the following policy for plugin modules. A CSP on a module
response cannot replace the embedding document's policy.

```text
default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; style-src 'self';
style-src-elem 'self' 'sha256-HR6/MuuYfB8aijiNP5MPm3YOR8WqVmL7UkE3Q8OslTs=';
style-src-attr 'unsafe-inline'; img-src 'self' blob: data:; font-src 'self' data:;
worker-src 'self' blob:; object-src 'none'; base-uri 'none'; form-action 'self';
frame-ancestors 'none'; connect-src 'self' blob:
```

For a single validated Host of localhost, healthos.localhost or the IPv4 loopback address,
the server appends
`ws://<lowercase-authority>` to connect-src, preserving the port. IPv6 loopback, missing,
duplicate and untrusted Host values add nothing. CSP uses the browser's source-matching
rules, including secure-scheme upgrades where applicable.

| From a dashboard module | Browser behavior |
| --- | --- |
| Script element, static import, computed `import()` | App scripts can load. Off-site, blob and data scripts/modules, inline script and JS string evaluation are blocked. The WebAssembly exception permits compilation. |
| Fetch, XHR, WebSocket | App APIs and local blob reads are allowed. Off-site HTTP and WebSocket destinations are blocked. The explicit loopback WS source supports Umay on the dashboard port. Cookie, Origin and endpoint authorization checks still apply. |
| Images, fonts, CSS | Images allow self/blob/data and fonts self/data. Stylesheets and CSS `@import` allow self. Inline style attributes are allowed, inline style elements are blocked. A CSS `url()` uses the directive for its destination, including image and font restrictions. |
| Workers, forms, navigation | Worker creation allows self/blob. Direct form targets must match self. The policy does not restrict ordinary top-level links, location changes or new-window destinations. Frame ancestors controls who may embed HealthOS. |

Plugin authors must avoid external requests, off-site navigations, source-map fetches and persistent
workers. CSP enforces the listed subresource and connection controls. Same-origin JavaScript
can call other authenticated app routes and import other same-origin modules. The asset list
limits only the plugin asset endpoint. Browser and developer-tool traffic outside the listed
controls falls outside the guarantee. Review navigation and browser behavior with the release.
The host Share action is an explicit navigation without opener or referrer. No additional CSP
directive is needed for these resource classes. CSP has no interoperable general outbound
navigation allowlist. [CSP Level 3](https://www.w3.org/TR/CSP3/)

API 1 forbids plugin service workers. Reject worker-script registration requests outside a
fixed core allowlist across all routes, including plugin API responses. Do not widen worker
scope. Plugin browser state may use only host-managed, plugin-namespaced storage. On activation
change the host invalidates that namespace and its caches, broadcasts the new generation and
reloads every open shell. Recheck generation before dispatch and on reconnect, visibility
change and back/forward-cache restoration so sleeping tabs reload too.

Slots have an allocated rectangle. Cards replace a selected slot; installing plugins must
not stack more rows onto the dashboard or reduce existing card/chart/history floors. Overflow
uses a visible internal scroll region or a reachable drill-in page, never clipping. Plugin
pages use the existing app shell and replace its content area. Use container sizing, `min-height:0`,
`min-width:0` and internally scrolling panels; never change global html/body/navigation/history
styles. Scoped styles must be applied inside the host's ShadowRoot; they provide styling
separation, not a security sandbox. The history drag remains proportional and retains its
released height. Keyboard focus cannot jump into hidden pages. Forms have labels, errors and
live progress; buttons have accessible names and adequate touch targets; dialogs return focus
and content remains usable at 200% text size. Supply equal TR/EN keys; use “Eşitleme” and
“Umay” in Turkish. Support reduced motion and core theme tokens. The host chooses occupied
slots; the plugin cannot seize focus, expand the page or take over navigation.

## 6. Storage, settings, secrets and migrations

Plugin code and state live in a persistent directory outside the application image. Secrets
are individual owner-only files in a separate non-served root, never in manifests, `.env`,
the registry, plain database settings or logs. `call.secrets.read(name)` reads a declared
secret afresh; `ctx.secrets` is the setup descriptor interface and cannot read values during
registration. Management supports write-only set/rotate, generating a token, presence status
and explicit removal; never returns secret contents. Import tokens are shown once only on
explicit generation. Settings reads return validated non-secret data; audit records changed
key names only. A settings/secret change has its own audit event as well as lifecycle events.
Removal retains both; a separate explicit cleanup decision is required to erase retained data.

The read-source credential uses its own private file namespace, with an endpoint digest and
installed-release binding. The host's management API accepts operator input and reports
credential presence only. The host attaches the bearer on its approved request path, excludes
it from SDK secret reads and provides no generation or readback action. Editing the endpoint
invalidates approval and clears the credential binding. A release change or retirement
invalidates authorization and the stored bearer: after an update the operator enters the bearer
again and approves the source again
([configuration](../reference/config.md#plugin-read-sources)). The configuration table retains the URL, digests, generation and
approved numeric addresses. The append-only audit records approval, revocation and
invalidation using the hostname and administrative metadata. Requests, responses and
credentials are excluded from that audit.

Core records installed versions, desired/current state, registry and digest evidence, operation
progress and an append-only audit of install, update, enable, disable and removal, including
attempt, success or failure. Scope each idempotency key to authenticated actor, action and plugin. Replays of an identical
candidate/request return the original operation, conflicting reuse fails. Before any migration,
promotion or restart, claim a durable singleton activation slot (operation, candidate, boot
generation) under transaction-scoped database locks, global first and then per plugin.
The persisted slot fences other operations across restart until recovery of the
recorded owner succeeds or quarantines it. Same ordering applies to CLI and safe-mode repair.
A restart cannot turn an unfinished attempt into an invented success. Retained raw data remain
verifiable even when the code is disabled or removed; core archival guards do not depend on
loading plugin modules.

The core table `plugin_metric_results` retains accepted metric publications in the database
backup alongside the archive. Its append-only guards and migration belong to the core.
The local history command can read retained values after the executable plugin files are removed.

### Bounded SQL results

`await tx.execute(statement, parameters)` runs a single parameterized statement in the host.
It returns `SqlResult` with `columns` (ordered names), `rows` (tuples of values) and
`rowcount` (integer where known, otherwise `None`). Use `all()` to get a list of rows.
`scalar_one()` requires exactly one row and one column and otherwise raises
`sql_expected_one_scalar`. The result has no SQLAlchemy cursor or `Result` methods.

The host fetches in batches and enforces 500 rows (including zero-column rows), 32 columns
and 1 MiB for the encoded result. Text and byte cells and encoded collection cells have a
64 KiB limit. Give columns unique names. Cast unsupported SQL types to supported values,
for example convert a timezone-less timestamp to an explicit instant or to text. A limit
breach raises `sql_result_budget` and rolls back the affected transaction. No partial
result is returned. The encoded-result limit measures the reply, separately from memory
used by PostgreSQL, its driver and result conversion.

If a commit acknowledgement is lost, the host can return `outcome_unknown`. Use the
original durable operation or delivery identity to check the effect before attempting
another write. Read or write authority, live transactions and metric health receipts
are scoped to the invocation that received them.

Optional migrations use one independent Alembic graph and `plg_<encoded-id>_alembic_version`.
Revision files define `revision`, `down_revision`, `upgrade`, `downgrade`, with a single head
matching the manifest. Do not import current plugin models from historical migrations. No
merge with the core graph and no rewrite of an applied revision. Declare every parent through
`down_revision`. Omit `depends_on` or set it to None. The helper requires an empty resolved
dependency set before running any upgrade function.
The registry pins each revision file's path and SHA-256. Preflight compares the exact set of
regular .py revision files under the declared directory to that inventory. It never imports
or parses migration Python. After approval and operator consent, the restricted helper loads
the exact bytes with Alembic. Reject external dependencies, duplicate IDs, more than eight
or duplicate parents, missing parents, disconnected components, cycles and a head other
than the declared head before running upgrade functions. Use the resolved graph to compare
every applied revision's ID, parents, path and digest with its immutable ledger. Record applied
evidence transactionally with the revision in the guarded core ledger. Give the helper read access to the required intent columns and SELECT/INSERT on that ledger,
with USAGE on its containing schema. The owner retains control of its append-only guards.
Deny ledger updates/truncation and application writes to migration history. Recheck host/API
compatibility on each boot. Upgrades are additive only: no DROP,
TRUNCATE, raw rewrite/deletion or disabling integrity guards. Downgrades are never automatic,
must refuse while affected tables contain evidence, and are not run on uninstall. The
owner provisioning step creates a separate schema `healthos_plugins` and a dedicated
helper login with CONNECT and USAGE/CREATE only there. It owns the objects it creates. The
app gets USAGE plus required DML/sequence rights and no membership in the helper role.
Neither login inherits or can assume owner, privileged or predefined server-file roles.
Deny superuser, role/database creation, replication and bypass-RLS. Keep helper credentials
in a helper-only private file. Plugin migrations never run through the core migration service.
Keep the Docker socket, backup keys and writable core code out of the app and helper.
Refuse plugin execution when the app itself uses a privileged/owner login.
Qualify application, ledger and migration object names. Set the privileged search path to
`pg_catalog, pg_temp`; keep public and plugin-writable schemas out of it and explicitly
qualify any relation or type used by privileged functions. Check effective grants, security-definer
functions, revision ancestry and before/after raw guard state on real PostgreSQL. A shared
projection schema gives the helper authority over other plugin projections. Review and diff
DDL accordingly. It grants no authority to modify core raw tables.

The API 1 helper accepts declarative Alembic files. Use literal top-level assignments for
`revision`, `down_revision` (None, one ID or a tuple/list of parents), and optional
`depends_on = None` and `branch_labels = None`. The supported imports are
`from alembic import op` and `import sqlalchemy as sa`. Define undecorated, parameterless
`upgrade()` and `downgrade()` functions. Docstrings, `pass` and the return annotation
`-> None` are supported. Other annotations, module-level calls and dynamic SQL are rejected
before Alembic loads any file. In `upgrade()`, use positional table/index/column arguments
and a literal `schema="healthos_plugins"` keyword on every call:

- `op.create_table` accepts `sa.Column(name, type, ...)` columns with optional Boolean
  `primary_key`, `nullable`, `autoincrement` and a literal string `server_default`.
- `op.add_column` accepts a nullable column without a primary key so the previous version
  can still insert rows without the new field. Column and index additions must target a table
  created in the same approved graph. The ledger and exact creation names establish ownership
  even when two encoded prefixes overlap. Recovery also compares the recorded tables, column
  types, defaults, primary keys and indexes against the applied declarations. `op.create_index`
  accepts a list/tuple of
  column names and an optional `unique=False`.
- Column types are `Integer`, `BigInteger`, `SmallInteger`, `Boolean`, `Text`, `String`,
  `Numeric`, `Float`, `Date`, `DateTime`, `Time`, `LargeBinary`, `JSON` and `Uuid`.
  Use the applicable literal width, precision, scale, timezone or UUID options. Use lower-case
  SQL identifiers. Reserve room for PostgreSQL's generated primary-key and sequence suffixes.
- A downgrade body may document the inverse with literal, schema-qualified `op.drop_table`,
  `op.drop_column` or `op.drop_index` calls. The installation helper never invokes it.

New-source raw payloads, record versions, observations, rejection evidence and import receipts
are written through the core archive SDK into core-managed plugin archive tables. Plugin-owned
projection/bookkeeping tables use the SQL prefix above. Raw byte streams are durable chunked
records. The core upgrade creates generic storage. Records can refer to adopted payload and
import mappings; observations also to record mappings. Each link has a checked evidence type
and owner. A native and a legacy reference for the same role cannot coexist.

Uninstall never deletes health evidence, projections or audit. **Purge is a separate explicit
action**, with a preview naming data classes/counts; it never includes core/legacy raw health
evidence, archival receipts or audit. API 1 purge may erase plugin cache/settings/secrets only
on explicit authorization. Erasing raw evidence would require a new maintainer decision;
there is no generic “delete everything” implementation or bypass of append-only triggers.

On failed migrations, keep failed operation evidence; transactional PostgreSQL DDL rolls back
where possible. Already committed additive migrations remain and are recorded. Do not restore
an old database, auto-downgrade, or assume old code can read the new schema. Reactivate an old
version only if tested against the applied revision; otherwise quarantine that plugin and
serve the core in safe mode or with the plugin off.

## 7. Imports, vendoring and forbidden behavior

Use the Python standard library, runtime distributions reported by `healthos plugin check
--runtime-packages`, and pure-Python code vendored within your package. The inventory includes
exact distributions/versions from the running installation, excludes development extras, and
is checked before installation. SDK import is `from app.core.plugin_sdk import PluginContext`;
setup may instead remain duck-typed in minimal examples. Vendored imports must be package-relative
and must not shadow a host module or another plugin. Include licences and provenance, scan for
secrets, and use synthetic test data. Native wheels, `.so`/`.dylib`/executables, install scripts,
network package fetches and pip/uv/npm at install or runtime are forbidden.

A conforming plugin does not modify host code, monkeypatch host modules, replace authentication,
relax CSP, listen on a network port, expand the tunnel, bypass raw guards, modify core migration
history, send undeclared telemetry or install persistent Umay memory. Importing private `app`
implementations or other plugins has no compatibility guarantee and fails registry review.
The child uses a fresh interpreter. Use package-relative imports for your own code. Keep
test stubs and host monkeypatches in the test environment. These rules govern authoring.
The worker runs with the full privileges described in §1.

## 8. Developer workflow, test kit and sharing

The following authoring and operator commands are implemented under the `healthos` entry point:

```sh
healthos plugin new example.daily ./healthos-daily
healthos plugin check ./healthos-daily
healthos plugin check --runtime-packages
healthos plugin dev ./healthos-daily
healthos plugin share ./healthos-daily --tag v0.1.0
healthos plugin token example.daily receiver_token
healthos plugin import example.daily file ./export.zip
healthos plugin status example.daily
healthos plugin replay example.daily --since 2026-11-20
healthos plugin metric-history example.daily daily-score --format json
```

The host provides these general-purpose operator commands.

- `token <id> <secret> [--rotate] [--file <owner-selected-file>]`: explicit generation or
  rotation, refuse overwrite without rotation, atomic mode-600 file in a private mode-700
  directory. Display a newly generated value once to the operator; never log it. Bind an
  existing legacy file read-only only after explicit owner selection, never copy its value
  into environment/database/manifests. Use `--rotate --file <same-source-path>` at the
  writable owner source to replace a bound token atomically. A read-only bind mount must
  expose the replacement to the receiver before the next delivery.
- `import <id> <handler> <path>`: explicit local file selection, stream ZIP/XML without temp
  files; byte/record progress goes to stderr, final `ImportSummary` JSON alone to stdout.
  No HTTP upload ceiling; decompressed output, ratio, capacity and exclusive lease still apply.
- `status <id>`: value-free JSON flags for installed/active state, handler enablement,
  public grant, ingress verification and token presence separately, plus ten latest imports
  with operation/progress and failed-import evidence. Reads recorded state without running
  plugin Python. Never print secret values or headers.
- `replay <id> --since YYYY-MM-DD`: strict calendar date at UTC midnight, latest versions in
  pages of at most 5000, one atomic successful commit; idempotent retry and rollback on error.
- `metric-history <id> <metric> [--owner KEY] [--first DATE --until DATE --timezone ZONE]
  [--limit N] [--cursor ID] [--format json|ndjson] [--detail full|summary]` opens a core
  read-only session without loading plugin code or requiring an active generation.
  Multiple owners require an explicit key.
  The diagnostic lists owner kinds and keys. The three window filters are supplied together.
  JSON returns one page. NDJSON streams one item per line through the remaining pages.
  The default `full` includes input members. `summary` keeps the selection groups and
  their origins while omitting the sampled input members.
  An interrupted stream exits with a failure status even if some complete lines were written.
- `outcome-unknown <id>` lists retained uncertain receipts without loading the plugin.
  `reopen-outcome <id> <kind> <receipt-id>` reopens one exact receipt after operator review.
  Webhook and event receipts require `--scope`. The [operator procedure](../RUNBOOK.md#reconcile-an-uncertain-plugin-outcome)
  describes which identifiers to use and when an effect may repeat.

Local `import` and `replay` run a short-lived worker for the ready release alongside the
server's publication. The worker runs as the same user with the full access described in §1.
Use the same database and plugin state directory as the web app. Safe mode rejects these
two commands with `safe_mode_active`. Status and core repair commands remain available.

Operational success exits 0; invalid arguments/configuration exit 2; execution/unavailable
failures exit 1 with a safe code on stderr and no partial success JSON. Interrupted imports
retain incomplete evidence and release their lease. Legacy command and local URL aliases
require a separate maintainer decision.

`new` writes a template only to an explicitly supplied destination. `check` is non-executing
by default. It checks the manifest and catalog, declared entrypoint file, assets and locales,
migration paths and hashes, required package inventory and presence of licence/provenance
files. A human reviews imports, vendoring, licensing and source behavior. Only a reviewed,
disposable runtime test loads code. A successful file check makes no claim about Python
imports, an executable Alembic graph or a complete browser dependency list.

The registry runs the same versioned validator artifact using the frozen runtime. The host can implement
this bounded schema's checks with shipped Pydantic/stdlib, with independent 2020-12 conformance
tests in development; it must not silently implement different validation rules.
On Linux, the 256 MiB document-validation budget checks the parser's own peak resident memory
(`VmHWM`). If it cannot read that measurement, it falls back to the conservative `ru_maxrss`
check. The kernel address-space, CPU, output and time limits still apply. On macOS the parser
applies the strongest available memory limit and relies on its own byte, count, depth, output
and time limits.
Run the worker tests in the frozen development environment on Linux and macOS.

The plugin runtime worker has a separate Linux address-space ceiling of 768 MiB or the
lower inherited limit. It applies the ceiling before plugin import and refuses startup if
it cannot apply it. This is a per-process address-space limit. Runtime workers have no
memory ceiling on macOS, which is for native development. Linux uses a parent-death signal.
On macOS the worker detects parent loss by socket EOF. The worker also caps open files at
64 or the lower inherited limit, disables core dumps and lowers its scheduling priority.
On Linux it tries to raise its out-of-memory kill score. If the host disallows that change,
startup continues with a limit diagnostic.

```sh
uv run --frozen --extra dev pytest -q tests/test_plugin_manifest.py \
  tests/test_plugin_sdk_contract.py tests/test_plugin_catalog.py tests/test_plugin_archives.py
```

`dev` explicitly enables a local directory in a non-production instance, marked
**Geliştirme eklentisi / Development plugin** with the same full-access notice. It is a
local trust exception, not a marketplace bypass for remote archives. Refuse world-writable
paths/symlink roots and never let registry content enable development mode. Restart to pick
up Python changes; no production hot reload. Safe mode overrides development mode.

This tree includes `healthos_plugin_testkit` as developer tooling. Install it in the separate
developer environment. It supplies a fake `PluginContext`, synthetic archive,
mock outbound HTTP, temp secret files, isolated scheduler, lifecycle probes and a frontend
host fixture. Minimal example (the fixture is provided by the kit's pytest plugin):

```python
pytest_plugins = ["healthos_plugin_testkit.pytest_plugin"]


async def test_status(plugin_host):
    host = await plugin_host.load(".")
    response = await host.request("GET", "/status")
    assert response.json() == {"enabled": True}
```

Use the fast `plugin_host` fixture for SDK behavior and synthetic data. For example,
`host.db.respond("SELECT 1 AS sample", columns=("sample",), rows=[(1,)])` supplies a
synthetic result for `await tx.execute("SELECT 1 AS sample", {})`. It checks the result
shape and size. It does not execute SQL or demonstrate database rollback.

Use `plugin_worker` for an executed child, installed-tree checks, registration, transport,
cancellation and shutdown. Its SDK stand-in is test-only. A job registered as `probe`
whose callback does not call the SDK can be exercised as follows.

```python
async def test_probe(plugin_worker):
    worker = await plugin_worker.load(".")
    await worker.call("jobs", "probe")
    await worker.stop()
```

For health fixtures, use `host.health.add(response, rows=..., evidence_ids=...)`. Provide
the underlying selected rows for a coverage response and the full per-row IDs when the
evidence sample is incomplete. Optional `validation_branches` match input rows in order.
For `steps` and `spo2`, use the daily units and definitions above and versioned IDs
from the selected provider. The test host checks the full ID set and accepts
`steps.totalSteps` and `spo2.averageSpO2` only for the corresponding Garmin input.
The test host issues the receipts and `host.metric(...)` resolves a prepared result so the
test can inspect its validated inputs. The test host charges delivered rows and encoded
bytes against the same metric input limits as production. The fake host has no durable history.

`await host.read_tool(local_id, arguments)` runs a read-effect Umay tool and applies the host's
evidence refusal after its JSON and 64 KiB checks. For the same issued evidence and an otherwise
valid plain-JSON result within that budget, a result that contains a record ID, its digest, a set
digest or a sleep session ID issued by this call's health reads (in any letter case, also inside
a longer string) is returned as the same fixed refusal
`{"code": "plugin_result_evidence_refused", ...}` that installed HealthOS sends Umay instead of
the result. `read_tool` returns that reply and does not raise, so the test must check the reply.
Passing the kit does not guarantee acceptance after installation: the worker's result codec has
checks the kit does not run, for example on dictionary subclasses. Summarise evidence instead of
echoing it: counts, dates, values, `complete` or the per-call `ref`. Install the kit and the
HealthOS wheel from the same checkout together
(`python -m pip install --force-reinstall . ./plugin_testkit`); the kit refuses to import beside a
host build that lacks the helpers it uses.

Run `pytest -q` in a separately prepared developer environment. Cover failed setup/start/stop,
missing settings/secrets, compatibility, repeated/concurrent deliveries, restart recovery,
read-only/no raw mutation, duplicate source selection, migration upgrade and refused downgrade,
no external browser traffic, TR/EN, keyboard/focus, 200% text, tiny phone/landscape/desktop and
history drag. Use PostgreSQL for real triggers/roles/locks and fixture exports for large imports;
SQLite alone is not evidence of production integrity. Core maintainers run `make verify`,
`make test-browser` and the frontend build plus deployment/PostgreSQL/e2e gates. Never lower
`tests/browser/viewport-floors.json` or performance ceilings to accommodate a plugin.

Sharing starts after the author has pushed their own public repository and tag. `share` checks
clean repository/tag/manifest agreement, then opens a prefilled issue URL in the registry
repository (or prints it when a browser cannot open). The development-plugin UI has the same
one-click **Paylaş / Share** action. HealthOS stores no GitHub token, performs no git push and
does not submit an issue behind the user's back. GitHub login, author review/submission and
registry-maintainer review remain GitHub interactions; one click means initiating this sharing
flow, not bypassing GitHub authentication or review. Prefill carries only ID, public repository,
tag and manifest version, never local paths/settings/secrets/health data.

The following intake and publication workflows are requirements for the separate registry.
Registry-side automation is not implemented in this tree.

Every new release uses the same human approval. Intake runs trusted default-branch code
on `issues` (opened, edited), with empty permissions (contents read if needed), no persisted
checkout credentials (`persist-credentials: false`), and trusted tools outside the candidate import path/working directory.
Pin Actions by full commit and the checker by digest. Parse the event file as bounded data,
validate typed fields, construct URLs/branch names,
pass argument arrays and serialize API bodies. Labels route work. Coalesce edits and cancel
superseded runs. Verify repository/owner numeric IDs and contributor authority; route
organization ambiguity to human review. Peel annotated tags to one full commit. A changed
issue revision, tag target or publisher invalidates pending evidence.

Static validation never imports, builds or runs candidate tests. Review the verified archive
and its previous approved artifact diff, including Python, JS, vendored code, migrations,
data use, destinations, licenses, Git export attributes, LFS and submodules. Require all
runtime files in the archive. Approved runtime tests run on disposable isolated runners with
synthetic data, enforced network denial, no credentials and no shared publisher caches.

The separate `workflow_run` publisher accepts only completed validation runs. It verifies
the expected upstream workflow, repository,
event, run ID, success, issue revision and candidate digest against trusted GitHub metadata.
It reads bounded JSON as untrusted input, independently rechecks the candidate and reconstructs
only the expected entry, publication metadata and deterministic index proposal. Never apply supplied patches.
Grant actions read, contents write and PR write only. No checkout persists credentials.
Read-only `pull_request` checks use trusted tools
and must actually complete against the final PR head, including bot-created PRs requiring
manual dispatch/approval. Changes invalidate approval. Protect default branch and workflow,
validator and ownership policy with required human CODEOWNERS reviews, strong authentication,
stale-review dismissal and no bot merge, direct/force push or bypass. Never execute the submission under `pull_request_target` or a privileged comment event. The maintainer compares generated index bytes to reviewed entries and snapshot
metadata. Every approval identifies the artifact and final head.

## 9. Registry and installation contract

The host defaults to an HTTPS index URL under `M3rgen/healthos-plugins`. This is the documented
21 November 2026 maintainer exception to the project's external-services rule. This document
does not assert that the repository already exists or what it contains.
Configure a fixed HTTPS index URL, a local directory for air-gapped operation, or `off`.
The server alone fetches metadata and archives;
the browser fetches only local HealthOS API/assets. No GitHub token is required for reads.
Themes are not plugins: they are listed in `themes.json` beside this index and have [a standard of their own](THEMES.md).

[registry-index.schema.json](registry-index.schema.json) defines both the generated index and
its reusable entry definition. Each `entries/<id>.json` is validated using `#/$defs/entry`
in the schema's root resource; `index.json` embeds those same entries in sorted ID order.
No second schema or unchecked entry format. Index fields:

| Field | Meaning |
| --- | --- |
| `schema_version` | Required integer `1`. Unsupported major versions fail closed. |
| `generated_at` | Required valid UTC timestamp `YYYY-MM-DDTHH:MM:SSZ`. |
| `generation` | Required positive monotonic snapshot sequence per configured registry identity. |
| `plugins` | Required list, maximum 10,000 unique plugin IDs. |
| entry `id`, `name`, `description`, `repository` | Required; same meaning as manifest. |
| entry `publisher` | Current verified GitHub numeric `owner_id`, `repository_id` and canonical `repository` URL. Entry repository must agree. |
| entry `listed` | Boolean directory visibility. An unlisted entry remains in the index for installed clients and security notices. |
| entry `security_status` | Mutable notices keyed by exact `version` and archive `sha256`. Each includes `state` (withdrawn or revoked), UTC `changed_at`, TR/EN `reason` and optional `replacement_version`. Absence denotes active. |
| entry `releases` | Required list, 1–100 immutable, uniquely versioned releases. |
| release `version` | Required SemVer matching the manifest. List releases in descending SemVer precedence. |
| release `tag` | Required `v` + exact version. |
| release `commit` | Required full lowercase 40-hex Git commit. |
| release `sha256` | Required lowercase 64-hex hash of archive bytes. |
| release `publisher` | Immutable identity at publication, same fields as entry publisher. Compare archive coordinates to this historical URL after transfers. |
| release `migrations` | Immutable list of unique relative revision-file paths and SHA-256 digests. Empty when there are no migrations. Alembic resolves ancestry after consent (§6). |
| release `compatibility` | Required; exact match with manifest, API 1 and numeric HealthOS bounds. |

Beyond the schema, validate `generated_at` as a real calendar timestamp (format assertions
are not universally enabled in JSON Schema validators), and reject duplicate IDs/versions (including equal SemVer precedence), unapproved namespace/publisher binding, a moved tag at registry intake, wrong manifest ID
or compatibility, and changed historical release pins. GitHub `.git` suffixes and `.`/`..`
repository names are invalid. Digests, commits and revision IDs match their entire strings.
Check generation and publisher IDs as exact integers before converting numeric tokens.
Apply the bounded decode and whole-document budget in §3. Archive paths/size/entry count are bounded; reject links, devices,
absolute/parent paths, duplicate/case-colliding paths and multiple roots. Download at most 32 MiB
compressed and extract at most 128 MiB or 10,000 files, maximum 100:1 ratio after 1 MiB output.
These are plugin **code archive** limits, distinct from source-data import limits. Extraction
is into a private staging directory; executable loading waits until all checks have passed.

Custom HTTPS registries use the same entry format and GitHub public source archives in API 1.
Local registries contain `index.json`, `entries/` and `archives/<sha256>.tar.gz`; the historical publisher repository and commit remain provenance metadata. Read the regular hash-addressed file under the configured
local root without following links outside it.
There is no network fallback in local or off mode. `off` disables marketplace reads and remote
install/update, while installed plugins, safe mode, removal and explicit local development
remain available. A compromised registry can substitute both code coordinates and digest on first use. A local copy is an explicit operator trust root; it does not become a new
public registry approval. Bind installations to their configured registry identity (canonical
URL or operator-configured local root). Changing that identity requires explicit re-enrollment
and fresh consent. On successful re-enrollment, receiver ownership uses the reviewed registry
and publisher of the ready release. Keep the highest accepted generation and digest per origin. Reject lower
generations or changed bytes at equal generation. Validate UTC issue time (up to five minutes
clock skew) and require a snapshot issued within 24 hours for install, update and re-enable.
Remote operations require a fresh unconditional HTTP 200 containing the validated index.
Air-gapped operators supply a fresh reviewed snapshot and archive locally. Stale, unreachable
or off catalogs allow browsing cached status and core repair/removal. Show age and last check.
Refresh before the 24-hour cutoff (target every 12 hours), including periods with no releases.
A freshness-only change must reproduce the index from unchanged reviewed entries.

Retain earlier compatible releases and security notices. Choose only listed, compatible,
active versions for new installs. Withdrawal blocks new installs/updates to the version and
warns existing users. Revocation also blocks re-enable and subsequent boot-time loading.
Display the reason and replacement guidance to installed users immediately upon refresh,
offer controlled disable/restart for running code, retain evidence and never auto-update.
Each notice binds one existing version and its exact hash. Its timestamp cannot exceed the
snapshot time. Optional replacement guidance must identify another active release of the same
plugin; check host compatibility before offering it. Reject duplicate or orphan notices,
lost release history, dropped revocations and any revoked-to-active transition. Extend the
schema before the registry outgrows its release-history limit.
Delisting alone hides discovery. Downgrading requires a distinct consented operation with
evidence that the older code supports the applied schema. That operation is not yet
implemented. The update path rejects older releases.

Opening details uses one non-executing preflight. Construct the archive URL from the
release publisher's validated repository and commit at
`https://codeload.github.com/<owner>/<repo>/tar.gz/<commit>`. Index entries cannot supply a
download URL. Use exact configured HTTPS origins, identity HTTP content encoding, bounded
reads and the address/TLS checks above. Verify SHA-256 of the compressed bytes before
decompression. Read the same private file for extraction.

Bound the whole decompressed tar stream including metadata and padding to 128 MiB, with
100:1 maximum expansion against compressed bytes consumed after 1 MiB output. Use one standard tar reader in a disposable,
resource-limited worker, validating the effective name, type and size it will use. Count
at most 10,000 effective files/directories including implicit parents. Require one root, paths
of at most 240 bytes, at most 16 MiB per regular file and a 60-second extraction deadline. Write only fresh ordinary files and
directories with private modes. Reject traversal, absolute names, links, sparse/special files,
ambiguous components and case/normalization or file-directory collisions. Never restore tar
owners, permissions or hooks. Bound actual copied bytes too. Extended-header syntax and
header count have no separate portability guarantee. All bytes count toward the stream cap.
Memory/CPU/deadline exhaustion rejects the archive. No partial tree becomes executable.
Known native/bytecode sidecars are disallowed packaging; review handles disguised code.

Each preview uses disposable scratch. One inspection per shared staging root may run at a
time. Busy callers retry. The server discards the tree before returning details and retains
only a short-lived opaque consent handle. Restart, expiry or cancellation requires reopening
details. On Install re-read and rehash the selected archive, from local storage in local-registry mode. Rebuild
only from those bytes in helper-owned storage. A stale preview directory can never authorize
promotion. After admission the durable operation and its recovery guarantees in §6 apply.

Display fields from those verified manifest bytes and issue an opaque server candidate handle
bound to session/actor, registry identity, snapshot generation/digest, ID, version, commit,
archive hash and SHA-256 of the root TOML bytes. On the guarded click recheck freshness,
status and bindings before migration, promotion and activation. At operation admission compare
the current durable catalog generation/digest and release eligibility in the same transaction
as the operation claim. A displayed preview conveys no authorization to execute. Reject changes and refresh
the displayed consent. The browser supplies only the handle and idempotency key. Before the click,
collect required settings without defaults and show which required secrets are missing.
A handler such as a disabled receiver may remain unconfigured. Report its status separately.
Read `required_for_activation` from the verified manifest before offering Install. Operation success requires the exact
candidate and generation ready with mandatory configuration and registrations published.

The existing HttpOnly, SameSite=Strict login cookie (existing Secure policy) stays in the
browser. At a planned restart arm a 120-second, single-generation transfer of only the
initiating session hash, operation, generation and original expiry, capped to remaining TTL.
Serialize arming, logout and consumption. Restore once transactionally on the intended boot,
reject expired/revoked/replayed records, and clear failed or abandoned transfers. Other tabs
sharing the cookie reconnect; unrelated sessions log in again. The operation ID is only a
polling identifier. An ordinary restart or failed handoff requires login. Never put credentials
in URLs or web storage. Umay threads and model turns remain ephemeral.

Catch ordinary plugin exceptions and expose value-free codes in core repair UI. Persist an
attempt marker before import. A worker startup timeout ends that worker. Startup proceeds
with the next plugin after the failure is recorded. If the serving process itself is stuck,
stop it, select safe mode in the supervisor, and start a fresh process with a higher boot generation.
Compose health status alone cannot restart a hang. After an interrupted restart, check the original operation
for `interrupted_start` and verify the affected plugin is disabled before resuming ordinary
service. Core can disable or remove it in safe mode without importing it or relying on its
hooks. Terminate/drain the old execution before deleting code. For suspected
malicious execution use clean trusted code/state, rotate exposed credentials and review the
audit and backups. Safe mode prevents future loading and cannot undo prior disclosure.
