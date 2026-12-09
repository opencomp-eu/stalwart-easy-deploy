# Stalwart Easy Deploy

Opinionated, wizard-driven [Stalwart](https://stalw.art/) mail server plus [Bulwark](https://bulwarkmail.org/) webmail for a single VPS: Docker Compose, `deploy.yaml` configuration, and generated secrets.

Caddy terminates HTTPS for the admin UI, JMAP, and webmail. Mail protocols (SMTP/IMAP/Sieve) bind directly on the host.

## Requirements

- Linux host with Docker Engine and Docker Compose v2
- DNS `A`/`AAAA` for the mail hostname (e.g. `mail.example.com`) and webmail domain
- Ports **25, 465, 587, 993, 4190** open in addition to 80/443
- [uv](https://docs.astral.sh/uv/) (installed automatically by `ensure-dependencies.sh`)

### Proxy modes

- **`proxy.mode: standalone`** (default) — this repo runs `stalwart_caddy` on ports 80/443.
- **`proxy.mode: integrate`** — no local Caddy; emits a fragment for [easydeploy-engine](../easydeploy-engine/) (multi-service VPS). See [docs/integrating-engine.md](docs/integrating-engine.md).

## Quick start

```bash
git clone --recurse-submodules https://github.com/opencomp-eu/stalwart-easy-deploy.git
cd stalwart-easy-deploy
bash ensure-dependencies.sh
bash wizard.sh
```

Or manually:

```bash
cp deploy.yaml.example deploy.yaml
# edit deploy.yaml — set hostname, domain, and webmail domain
bash apply.sh
```

After the stack is up:

1. Point DNS `A`/`AAAA` for the mail hostname (and webmail domain) at this server.
2. `bash apply.sh` (or `--unlock-proxy`) **completes Stalwart bootstrap** from `deploy.yaml`: hostname, domain, console logging, ACME off (Caddy already terminates HTTPS). You do not need the `/admin` wizard for first boot.
3. Re-run `bash apply.sh` and, in integrate mode, `easydeploy-engine` `apply.sh --skip-kits` so Caddy keeps proxying HTTP to `stalwart:8080`.
4. Open `https://mail.example.com/admin` with the **recovery admin** from `.stalwart-easy-deploy/secrets.yaml` (or `STALWART_ADMIN_PASSWORD` if bootstrap printed one).
5. Publish MX / SPF / DKIM / DMARC. `python scripts/dns_records.py --config deploy.yaml` prints the records as JSON. Pass `--dkim-txt` once Stalwart has generated the key. `bash dkim-records.sh` prints the DKIM records (RSA and Ed25519) as JSON, read from Stalwart's own keys. To share the domain with Microsoft 365 while people move one at a time, see [docs/microsoft-fallback.md](docs/microsoft-fallback.md).
6. Sign in to Bulwark at `https://webmail.example.com` with a mailbox created in Stalwart, or with a Kanidm user when the engine wired LDAP identity. The Kanidm portal **Webmail** tile lands on that origin.

**Bulwark must use a different hostname** than Stalwart (`webmail.example.com` vs `mail.example.com`). Both apps serve `/api` and OAuth on the same paths, so they cannot share a host.

## Configuration

- **`deploy.yaml`** — operator settings (hostname, domains, image tags, ports).
- **`.stalwart-easy-deploy/secrets.yaml`** — generated recovery password and Bulwark session secret (do not commit).
- **Kanidm** (via easydeploy-engine) is the organisation directory. Bulwark signs in through Kanidm OIDC. IMAP/SMTP clients should use a Stalwart app password (`bash app-password.sh alice@example.com`, or from the engine `bash app-password.sh alice`). People with an email address are copied into each mailbox address book every five minutes (and on `apply.sh`). Deleting the Kanidm person removes that contact. Contacts someone added by hand are left alone. Set `identity.contacts: false` to turn the sync off.
- The default calendar is named **Calendar** and the default address book is named **Address Book**. Existing auto-created collections that still use the Stalwart names are renamed on the same pass.
- **`/var/lib/stalwart`** (default) — Stalwart config (`etc/`) and mail data (`data/`).
- **`/var/lib/bulwark`** (default) — Bulwark settings, admin config, and telemetry.

Pin image tags in `deploy.yaml` (`stalwart.tag`, `bulwark.tag`) instead of floating `latest` for production. Stalwart comes from our own AGPL-only build; see [Why our own Stalwart image](#why-our-own-stalwart-image).

Stalwart stays on 0.16 for now. Moving to 1.x is a migration, and it waits on Nextcloud Mail supporting OIDC sign-in. See [docs/stalwart-1x-upgrade.md](docs/stalwart-1x-upgrade.md).

Set `bulwark.enabled: false` to run Stalwart without webmail.

## Backups

The optional `backup:` block in `deploy.yaml` configures Borg backups. The
dynamic plan follows `stalwart.data_dir` and includes Bulwark data when
`bulwark.enabled` is true, as well as `deploy.yaml` and generated state.
Set `backup.enabled: true`, choose an absolute local repository path (or an
SFTP repository), and run:

```bash
bash apply.sh
bash backup.sh
```

Use `bash backup.sh --cold` when a consistent file-store snapshot is required.
Portable exports are available with `bash backup.sh --export PATH`; add
`--encrypt` to protect the export. Restore with
`bash restore.sh --file PATH --yes` or from Borg with `--latest`/`--archive`.
`bootstrap-from-backup.sh` installs dependencies and restores a portable file
on a fresh VPS. Automatic backups use the configured `backup.schedule` systemd
timer and are reconciled by `apply.sh`.

## TLS for IMAP/SMTP

Caddy owns ports 80 and 443, so Stalwart cannot complete an ACME challenge of its own. `apply.sh` turns Stalwart's ACME off and copies Caddy's certificate for the mail hostname into Stalwart. That certificate is what IMAPS, SMTPS and STARTTLS present, including to clients that send no server name.

Until Caddy has issued the certificate (DNS must already point here), those ports still present Stalwart's self-signed certificate. `apply.sh` retries for about 30 seconds. After that, an hourly systemd timer copies the certificate again, including when Caddy renews it. Run `bash apply.sh --sync-mail-tls` to copy it immediately.

Check the certificate clients actually see:

```bash
echo | openssl s_client -connect mail.example.com:993 -servername mail.example.com 2>/dev/null | openssl x509 -noout -issuer -subject -dates
```

The issuer should be a public certificate authority. A subject of `CN = rcgen self signed cert` means the fallback is still in place.

## Troubleshooting

### `https://mail…/admin` returns 502

Caddy is up but cannot reach the Stalwart container. Webmail may still load; JMAP then looks like a CORS error because OPTIONS is answered by Caddy while GET/POST to `mail…` is 502.

First check whether Stalwart is running:

```bash
docker ps -a --filter name=stalwart
docker logs stalwart --tail 80
docker exec easydeploy_caddy wget -S --timeout=5 http://stalwart:8080/admin -O /dev/null
docker exec stalwart bash -c 'echo >/dev/tcp/127.0.0.1/8080 && echo 8080-ok'
```

Do **not** probe both `stalwart:8080` and `stalwart:443` from Caddy. Stalwart treats
that as a port scan and bans Caddy's IP.

If the container exited or is restarting, `docker restart stalwart` often brings it back. If `config.json` is missing under `{data_dir}/etc`, the wizard did not persist and Stalwart is in bootstrap again (`chown 2000:2000` that directory).

If `127.0.0.1:8080` inside Stalwart returns HTTP 302 while Caddy receives
`Connection reset by peer`, or `https://mail…/admin` is HTTP 403
`application/problem+json`, or IMAPS/SMTPS accept the socket and close it
before a ServerHello, Stalwart has auto-banned an address. A ban is enforced
the moment the TCP connection is accepted, before TLS. With
`Http.useXForwarded=true`, a banned browser IP is answered **403**; a banned
Docker bridge address (often `172.19.0.x`) drops every mail client at once.
That is not the Docker healthcheck (healthchecks come from `127.0.0.1`).

Addresses on the allowed list are never banned, but only after settings reload
or a restart. A `BlockedIp` row that already exists is still enforced until it
is deleted and the blocklist is reloaded. Stalwart’s own ban periods default
to “forever”; this kit sets them to one hour so a false positive expires.

Clear every ban (including your own public IP) and refresh the policy:

```bash
cd /root/stalwart-easy-deploy
bash apply.sh --unlock-proxy
```

A normal `apply.sh` only removes Docker and other private `BlockedIp` rows, so
it does not wipe a real spam ban. `--unlock-proxy` deletes **all** of them,
allowlists `172.16.0.0/12`, clears immediate URL scan-bans, and sets
`authBanPeriod`, `abuseBanPeriod`, `loiterBanPeriod` and `scanBanPeriod` to
one hour.

`ReloadBlockedIps` runs even when `ReloadSettings` is refused. A stored
`SpamDnsblServer` whose expression this Stalwart version cannot parse (for
example `bit_and` in a condition) refuses every settings reload. Unlock
disables those servers, logs their names, and retries. Spam coverage for the
disabled lists stays off until the rules match `stalwart.tag`.

If the blocklist reload still fails, unlock restarts the existing container
and reloads the blocklist again. `Http.useXForwarded=true` stays on so later
HTTP bans apply to the client, not Caddy. `SystemSettings.proxyTrustedNetworks`
must stay empty (this kit does not use Proxy Protocol). Caddy proxies plain
HTTP to `stalwart:8080`.

Then re-apply so Caddy drops scanner paths and talks to a single upstream:

```bash
bash apply.sh
# integrate mode: also refresh shared Caddy
cd /root/easydeploy-engine && bash apply.sh --skip-kits
```

Mail ports are published directly by Docker, so this deployment does not need
Proxy Protocol on any listener.

Confirm the live Caddyfile uses `reverse_proxy stalwart:8080` first:

```bash
sed -n '/^mail.opencomp.eu {/,/^}/p' /root/easydeploy-engine/caddy/Caddyfile
```

### Bulwark CORS errors against `mail…`

Stalwart’s “permissive CORS” sends `Access-Control-Allow-Origin: *` and does not send `Allow-Credentials`. Bulwark’s browser JMAP calls are credentialed, so the browser still blocks them.

Caddy on the mail host must:

- answer OPTIONS itself (204)
- replace Stalwart’s `*` with `https://<webmail-host>`
- set `Access-Control-Allow-Credentials: true`
- never send `Access-Control-Expose-Headers: *` together with credentials

After changing Caddy, re-apply this kit and the engine (`apply.sh --skip-kits`). Permissive CORS in the Stalwart WebUI can stay on or off; Caddy overrides the origin header.

Check with:

```bash
curl -sSI -H 'Origin: https://webmail.example.com' https://mail.example.com/.well-known/jmap
```

The 307 to `/jmap/session` must include `access-control-allow-origin: https://webmail.example.com` (not `*`). `curl -I` (HEAD) returns 404 here; use GET as above.

### Element inside Bulwark never finishes login

Bulwark allows the embedded app origin in `frame-src`, then Element redirects that iframe to Kanidm. The browser blocks `https://<identity-host>/ui/oauth2` until this kit rewrites Bulwark's policy to include the OIDC issuer, and Kanidm allows the webmail origin to frame the login page. Re-run engine `apply.sh` (or apply Stalwart and Kanidm, then the engine with `--skip-kits`).

### Bulwark: “Write permission denied on settings data directory”

The image runs as UID **1001** (`nextjs`). `apply.sh` chowns `bulwark.data_dir` to that user. If you created the directory by hand as root, fix it once:

```bash
chown -R 1001:1001 /var/lib/bulwark
docker restart bulwark
```

### Sending mail does nothing

Finish the Stalwart setup wizard at `https://<mail-host>/admin` (disable HTTP-01 ACME; Caddy already terminates HTTPS). Until the default domain exists, JMAP login can work while outbound submission does not. Then publish MX/SPF/DKIM/DMARC from Management → Domains.

## Day-to-day

```bash
bash apply.sh              # re-render config and reconcile stack
bash apply.sh --skip-runtime   # render only, no docker
bash update.sh             # git pull + images; prints "Nothing to update" if unchanged
bash start.sh              # compose up (via apply, skip pull)
bash stop.sh               # compose down
```

## Backups

Back up:

- `stalwart.data_dir` (config + mail store)
- `bulwark.data_dir` (webmail settings)
- `.stalwart-easy-deploy/secrets.yaml`

## Development

```bash
uv sync --dev
uv run pytest
```

## Why our own Stalwart image

The kit runs `ghcr.io/opencomp-eu/stalwart:<version>-agpl` by default, not the official `docker.io/stalwartlabs/stalwart`. The official image is compiled with Stalwart's `enterprise` cargo feature, which links in code under the proprietary Stalwart Enterprise License. That code stays in the binary even when no licence key is set. The OpenComp workspace promises to run only open-source software, so we build the same upstream release from source without that feature. The result contains only AGPL-3.0 code.

- Recipe: [image/stalwart-agpl/Dockerfile](image/stalwart-agpl/Dockerfile) is the upstream Dockerfile with the feature list `sqlite postgres mysql rocks s3 redis azure nats` (upstream's list minus `enterprise`). The build fails if `enterprise` is requested or enterprise licence code ends up in the binary.
- CI: [.github/workflows/stalwart-image.yml](.github/workflows/stalwart-image.yml) builds `linux/amd64` and `linux/arm64` and pushes the multi-arch tag. It runs when `stalwart.tag` in `deploy.yaml.example` changes (`v0.16.27-agpl` builds upstream `v0.16.27`), or by hand with a version input.
- To upgrade Stalwart: change `stalwart.tag` in `deploy.yaml.example` and the `STALWART_DEFAULT_TAG` constants in `scripts/apply.py` and `scripts/config_edit.py`, merge, and wait for the image before running `update.sh`. Renovate does not see upstream releases for this image.
- Nothing the kit uses needs the enterprise feature. Without a licence key the official image already runs as the community edition. The features that are missing are multi-tenancy, SCIM provisioning, the LLM spam classifier and AI APIs, stored traces and metrics with live telemetry and alerts, masked email, undelete and retention policies, per-domain directories, and custom logos.
- To use the official image anyway, set `stalwart.image: docker.io/stalwartlabs/stalwart` and `stalwart.tag: "v0.16.27"` in `deploy.yaml`. `apply.sh` prints a note when you do.

## Licence

Copyright (C) 2026 OpenComp ApS.

This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version. See [LICENSE](LICENSE).

SPDX-License-Identifier: AGPL-3.0-or-later

This repository contains deployment tooling only. The software it installs (container images) is licensed by its own authors under their own terms.
