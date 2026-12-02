# Cloudflare Tunnel for the webhook

The [deployment guide](DEPLOYMENT.md) keeps the dashboard and private API on loopback. The default
public route delivers Google's `POST /webhooks/google-health`. An operator can also enable
the core Apple receiver or approve a plugin receiver. Use one of two entry points for each
public hostname.

- The host-run cloudflared service connects outbound. Its generated configuration matches each
  public hostname and anchored literal path, forwards to the loopback application port and ends
  with `http_status:404`. Cloudflared matches the URL without checking the HTTP method. The origin
  checks the preserved Host including port, POST method, raw path and receiver configuration
  before dispatch.
- The Compose webhook profile runs Caddy. It checks the hostname, original HTTPS authority, POST
  method and original URI before forwarding to `app:8000`. Remaining paths and plain HTTP receive
  404. The application port stays published on loopback. Keep the original Host through either
  proxy. A Host override can discard the public authority on which origin validation depends.

Google verifies its configured authorization value, ECDSA signature and body limit. A plugin
receiver needs its own bearer file, byte/rate limits and an active release with the matching local
operator grant. The proxy can select a route before the application has granted it.

## Install cloudflared

Download the `cloudflared-linux-<arch>` binary for the server's architecture (`uname -m`) from the
official [Cloudflare releases](https://github.com/cloudflare/cloudflared/releases), verify the
published checksum, and install it as `/usr/local/bin/cloudflared`. Record the version. The systemd
unit runs it with `--no-autoupdate`, so updates are deliberate (see the [runbook](RUNBOOK.md#update-images-and-cloudflared)).

## Create the tunnel

Create a locally managed tunnel on an admin machine, not the server, so the account-wide `cert.pem`
never lands on the server:

```sh
cloudflared tunnel login
cloudflared tunnel create healthos-webhook          # writes <tunnel-id>.json
cloudflared tunnel route dns healthos-webhook webhook.example.com
```

Copy only `<tunnel-id>.json` to the server, for example as `/etc/cloudflared/<tunnel-id>.json`, owned by
root with mode 0600. Never commit it; `.gitignore` already excludes `deploy/cloudflare/*.json`.

## Configure the service

Render the template by replacing its four `${...}` placeholders (cloudflared does not expand
variables inside YAML) and store the result outside the repository:

```sh
sudo install -d -m 700 /etc/cloudflared
sudo cp deploy/cloudflare/config.example.yml /etc/cloudflared/config.yml
sudoedit /etc/cloudflared/config.yml     # tunnel id, credentials path, hostname, app port (8000)
sudo chmod 600 /etc/cloudflared/config.yml
echo 'CLOUDFLARED_CONFIG_FILE=/etc/cloudflared/config.yml' | sudo tee /etc/cloudflared/tunnel.env >/dev/null
sudo cloudflared tunnel --config /etc/cloudflared/config.yml ingress validate
sudo cloudflared tunnel --config /etc/cloudflared/config.yml ingress rule \
  https://webhook.example.com/health     # must match the 404 rule
```

Install the [systemd unit](../deploy/cloudflare/cloudflared.service.example), which reads
`/etc/cloudflared/tunnel.env`, waits for the network and Docker, and restarts on failure:

```sh
sudo install -m 644 deploy/cloudflare/cloudflared.service.example /etc/systemd/system/cloudflared.service
sudo systemctl daemon-reload
sudo systemctl enable --now cloudflared
systemctl status cloudflared
journalctl -u cloudflared --since '1 hour ago'
```

Running `cloudflared` on the host rather than in Compose keeps the tunnel's lifecycle and logs
independent of application rebuilds, and keeps tunnel credentials out of the Compose project.

## Stage the Apple phone receiver

Configure and enable the core receiver in the app first. Render the complete ingress using
`--apple-endpoint "$APPLE_RECEIVER_ENDPOINT_URI"`. Retain `--google-endpoint` when Google
is served by the same ingress, and retain any approved plugin entries through `--approved`.
The Apple endpoint is configured separately from the plugin list.
[Apple receiver settings](reference/config.md#apple-phone-receiver)

```sh
umask 077
uv run --frozen python -m scripts.render_receiver_ingress cloudflared \
  --apple-endpoint "$APPLE_RECEIVER_ENDPOINT_URI" \
  --tunnel-id "$CLOUDFLARE_TUNNEL_ID" --credentials-file "$CLOUDFLARED_CREDENTIALS_FILE" \
  --app-port "$APP_PORT" --file "$STAGED_CONFIG"
cloudflared tunnel --config "$STAGED_CONFIG" ingress validate
cloudflared tunnel --config "$STAGED_CONFIG" ingress rule "$APPLE_RECEIVER_ENDPOINT_URI"
```

The tunnel rule matches only the configured hostname and `^/webhooks/apple-health$`, and
unmatched routes reach the terminal 404. The app enforces POST and validates the preserved
authority and literal path. Run the renderer again with `--check` and the same arguments to
compare the staged file before applying it. For Caddy, pass `--apple-endpoint` to the Caddy
renderer and follow the validation and activation steps below.

Check that the configured Apple URL returns `401` for an unauthenticated POST and that a
different host, path, or method is rejected. To retire the route, disable the receiver
and restart the app, then stage and apply the ingress without the Apple endpoint. The
receiver has yet to be tested with a physical phone or a live tunnel.

## Stage an approved receiver

In the local plugin settings, review the installed identity, handler, approved method/path and
public HTTPS endpoint. Enable the handler, provision its dedicated bearer and grant that exact
endpoint. Keep the operator's approved list outside both application runtimes. Copy only these
four public routing fields from the reviewed release and settings. For example:

```json
[{"plugin_id":"example.hook","handler":"ingest","path":"/webhooks/example-hook","endpoint":"https://receiver.example.com/webhooks/example-hook"}]
```

Use a new staging file per change. With just `--google-endpoint`, the renderer generates
the default Google-only configuration. The renderer validates the same endpoint authority and
literal path as the origin. It rejects duplicate routes and reserves the Google and Apple paths. Keep the
token in the receiver's private file. The manifest, renderer and ingress file never need its value.

**Host-run cloudflared.** Route DNS for the approved hostname to the same tunnel. On the host,
stage the full config, compare it with the approved input and run the native matcher. Run from the
repository using its frozen Python environment. Set the shell variables below to deployment values.

```sh
umask 077
uv run --frozen python -m scripts.render_receiver_ingress cloudflared \
  --google-endpoint "$GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI" --approved "$APPROVED_RECEIVERS" \
  --tunnel-id "$CLOUDFLARE_TUNNEL_ID" --credentials-file "$CLOUDFLARED_CREDENTIALS_FILE" \
  --app-port "$APP_PORT" --file "$STAGED_CONFIG"
uv run --frozen python -m scripts.render_receiver_ingress cloudflared --check \
  --google-endpoint "$GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI" --approved "$APPROVED_RECEIVERS" \
  --tunnel-id "$CLOUDFLARE_TUNNEL_ID" --credentials-file "$CLOUDFLARED_CREDENTIALS_FILE" \
  --app-port "$APP_PORT" --file "$STAGED_CONFIG"
cloudflared tunnel --config "$STAGED_CONFIG" ingress validate
cloudflared tunnel --config "$STAGED_CONFIG" ingress rule https://receiver.example.com/webhooks/example-hook
cloudflared tunnel --config "$STAGED_CONFIG" ingress rule https://receiver.example.com/login
```

The approved URL selects the loopback upstream; login selects the terminal 404. Install the checked
file as `/etc/cloudflared/config.yml` with mode 0600 and restart the host's existing
`cloudflared` service to apply it.

**Compose Caddy.** Keep the default `WEBHOOK_HOST` as a bare DNS name. For explicit endpoints,
stage the selected Caddyfile under an absolute, operator-owned path that the Caddy service can read.
Validate it with the configured image before recreating that service:

```sh
uv run --frozen python -m scripts.render_receiver_ingress caddy \
  --google-endpoint "$GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI" --approved "$APPROVED_RECEIVERS" \
  --file "$STAGED_CADDYFILE"
uv run --frozen python -m scripts.render_receiver_ingress caddy --check \
  --google-endpoint "$GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI" --approved "$APPROVED_RECEIVERS" \
  --file "$STAGED_CADDYFILE"
export HEALTHOS_CADDYFILE="$STAGED_CADDYFILE"
docker compose --profile webhook config --quiet
docker compose --profile webhook run --rm --no-deps caddy \
  caddy validate --adapter caddyfile --config /etc/caddy/Caddyfile
docker compose --profile webhook up -d --no-deps --force-recreate caddy
```

Persist the selected `HEALTHOS_CADDYFILE` in the operator's Compose environment for subsequent
recreates. The file is read-only in Caddy and outside the app and migration helper. If an external
port is mapped to Caddy's HTTPS listener, the public authority must retain that port all the way to
the origin. Both proxies can serve receivers on Google's hostname or on a separate approved name.

To retire a route, revoke its grant in local settings first. The application closes admission on
the next request even while an older proxy rule still forwards it. Remove its entry from the
approved file, regenerate, check and apply the new proxy config. Retain Google's route. The receiver's
local grant and check of the deployed ingress have separate status in plugin settings.

## Verify the public surface

From any machine outside the server:

```sh
curl -s -o /dev/null -w '%{http_code}\n' https://webhook.example.com/              # 404
curl -s -o /dev/null -w '%{http_code}\n' https://webhook.example.com/health        # 404
curl -s -o /dev/null -w '%{http_code}\n' https://webhook.example.com/docs          # 404
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://webhook.example.com/webhooks/google-health  # 401
```

The 401 proves that Cloudflare, the tunnel and the app are connected and that authorization is
enforced. A 502 or 530 means the tunnel is up but cannot reach `127.0.0.1:8000`, or the connector
is down; a 400 `Invalid host` means `GOOGLE_HEALTH_WEBHOOK_ENDPOINT_URI` names a different hostname.
Do not send a test request with the real authorization header from a shell; it would end up in
shell history. Google's subscriber handshake (an authenticated verification body that must succeed
and an unauthenticated one that must fail) is the end-to-end test.

On the server, confirm the private side:

```sh
ss -ltn | grep -E ':8000|:5432'          # only 127.0.0.1:8000, no 5432
docker compose exec -T app healthos webhook-readiness
docker compose exec -T app healthos webhook-status
```

Never paste `cloudflared` logs, the rendered config or the credentials file into an issue: they
contain the tunnel ID and hostname. Running on Windows: see [legacy/WINDOWS.md](legacy/WINDOWS.md).
