# Upgrading to Stalwart 1.x

The kit stays on Stalwart 0.16 (`stalwart.tag: "v0.16.27-agpl"`, our AGPL-only build of upstream v0.16.27) for now. This page
records why and what an upgrade needs, so it can be planned when the blocker is
gone.

**Do not bump `stalwart.tag` to 1.x** (and do not merge a Renovate PR that
does). A tag bump alone breaks existing servers. The 1.x build also needs the
AGPL image recipe in `image/stalwart-agpl/` rechecked against upstream's 1.x
Dockerfile and feature list.

Last reviewed: 2026-11-30, against Stalwart v1.2.2.

## What blocks it: Nextcloud Mail

Nextcloud Mail signs in to IMAP and SMTP with a password. The workspace
provisions every account with Stalwart's master-user login
(`alice@example.com%admin` plus the recovery admin password, see
`nextcloud-easy-deploy/scripts/integration.py`).

Stalwart v1.2.1 changed password logins on a domain served by an OIDC
directory: they now fail as invalid credentials (`535 5.7.8` on SMTP) and count
toward the auto-ban. The kit uses the Kanidm OIDC directory for sign-in by
default, so Nextcloud Mail would likely stop working, and repeated failures
could get the Nextcloud server banned. Whether master-user logins are covered
by that change has not been tested.

The proper fix is Nextcloud Mail signing in with the user's OIDC token
(XOAUTH2 / OAUTHBEARER), which Stalwart 1.x accepts. As of 2026-11-30 the
OIDC support has been merged into Nextcloud Mail's main branch but is not in a
release yet. Wait for a Nextcloud Mail release that ships it and that runs on
the Nextcloud version the workspace uses.

### Fallback if the upgrade cannot wait

Set `identity.auth_directory: ldap`. Stalwart then checks passwords against
Kanidm over LDAP, so the domain is no longer served by OIDC and password and
master-user logins keep working. The cost is single sign-on into Stalwart's
own web interface. Bulwark is off on the platform path, so webmail users are
not affected. Test it on 1.x before relying on it.

## Other changes 1.x needs

- **Migration, not an in-place upgrade.** 1.x data has to be converted with
  `stalwart-migrate`, which requires the server to be on 0.16.27 first. Plan a
  backup, the migration and a rollback path per server.
- **WebUI 2.x.** `scripts/apply.py` pins WebUI v1.0.11 (`WEBUI_COMPAT_URL`)
  because WebUI 2.x needs an `oauthClientId` or CIMD, which neither 0.16 nor
  Kanidm provides. On 1.x, drop the pin and register a Kanidm OAuth client for
  the WebUI.
- **Management API.** `scripts/apply.py`, `scripts/dkim_records.py` and the
  platform's DKIM capture use the 0.16 JMAP objects (`x:Domain`,
  `x:DkimSignature`, `x:Bootstrap`). Check each one against the 1.x API.
- **DKIM.** After migrating, run `bash dkim-records.sh` and compare the
  selectors and keys with what is published in DNS.

## Upgrade checklist

1. A Nextcloud Mail release with OIDC sign-in is out and works with the
   workspace's Nextcloud version (or the LDAP fallback above is chosen).
2. Wire Nextcloud Mail's OIDC sign-in to Kanidm in `nextcloud-easy-deploy` and
   stop provisioning master-user logins.
3. On a test server: migrate a 0.16.27 copy with `stalwart-migrate`, then check
   Nextcloud Mail, app passwords in desktop and phone mail apps, the WebUI,
   DKIM records and the Microsoft 365 fallback (`docs/microsoft-fallback.md`).
4. Update `apply.py` for the 1.x API and WebUI, then bump `stalwart.tag`.
5. Roll out with a backup taken right before each server is migrated.

## Sources

- Stalwart releases and changelog: <https://github.com/stalwartlabs/stalwart/releases>
- Stalwart OIDC directory: <https://stalw.art/docs/auth/directories/oidc/>
- Stalwart LDAP directory: <https://stalw.art/docs/auth/directories/ldap/>
- Nextcloud Mail admin manual: <https://docs.nextcloud.com/server/latest/admin_manual/groupware/mail.html>
