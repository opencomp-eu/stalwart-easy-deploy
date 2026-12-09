#!/usr/bin/env python3
"""stalwart-easy-deploy configuration engine."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "easydeploy-lib" / "python"))
import backup_config  # noqa: E402
import hostfs  # noqa: E402
import edlog  # noqa: E402

COMPOSE_DIR = PROJECT_ROOT / "compose"
COMPOSE_PROJECT_NAME = "stalwart-easy-deploy"
STATE_DIR = PROJECT_ROOT / ".stalwart-easy-deploy"
SECRETS_PATH = STATE_DIR / "secrets.yaml"
COMPOSE_ENV_PATH = STATE_DIR / "compose.env"
DEPLOY_PATH = PROJECT_ROOT / "deploy.yaml"
CADDY_TEMPLATE = PROJECT_ROOT / "caddy" / "Caddyfile.template"
CADDYFILE = PROJECT_ROOT / "caddy" / "Caddyfile"
INTEGRATION_DIR = STATE_DIR / "integration"
INTEGRATION_CADDY_FRAGMENT = INTEGRATION_DIR / "caddy.caddy"
NETWORK_OVERLAY_PATH = STATE_DIR / "compose" / "network-fixups.yml"
OIDC_STATE_PATH = STATE_DIR / "oidc-live.json"
IDP_WAIT_FILE = "/etc/stalwart/easydeploy-idp-wait"
DEFAULT_INTEGRATE_NETWORK = "easydeploy-net"
# AGPL-only build of Stalwart (no `enterprise` cargo feature); see
# image/stalwart-agpl/ and the README. Keep in step with deploy.yaml.example
# and scripts/config_edit.py.
STALWART_DEFAULT_IMAGE = "ghcr.io/opencomp-eu/stalwart"
STALWART_DEFAULT_TAG = "v0.16.27-agpl"
STALWART_UPSTREAM_IMAGE = "stalwartlabs/stalwart"
# Docker user-defined bridges (172.16-31) plus other container/private ranges.
DOCKER_LAN = ipaddress.ip_network("172.16.0.0/12")
ALLOWED_DOCKER_LAN = "172.16.0.0/12"
PRIVATE_UNBAN_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
# Automatic bans are permanent unless a period is set. One hour is long enough
# to slow a scanner and short enough that a false positive (shared NAT, a
# password typo) does not lock the operator out until someone SSHes in.
BAN_PERIOD_MS = 3_600_000
# Stalwart scan-bans the reverse-proxy IP on the first matching exploit URL.
# Drop those paths in Caddy so internet scanners cannot lock Caddy out.
CADDY_SCAN_BAN_PATHS = (
    r"(?i)(\.php([/?]|$))|(\.cgi([/?]|$))|(\.asp([/?]|$))"
    r"|/wp-|/cgi-bin|xmlrpc|joomla|wordpress|drupal|\.\./"
)
STALWART_UID = 2000
# ghcr.io/bulwarkmail/webmail runs as USER nextjs (uid 1001, gid 1001)
BULWARK_UID = 1001
BULWARK_GID = 1001

PLACEHOLDER_HOSTS = frozenset({"mail.example.com", "example.com"})
PLACEHOLDER_WEBMAIL = frozenset({"webmail.example.com"})

SECRET_KEYS = (
    "RECOVERY_ADMIN_PASSWORD",
    "BULWARK_SESSION_SECRET",
)


def to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def load_yaml(path: Path) -> dict:
    with path.open() as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: root must be a mapping")
    return data


def save_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as handle:
        yaml.safe_dump(data, handle, default_flow_style=False, sort_keys=False)


def render_template(template: str, values: dict[str, str]) -> str:
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    if "{{" in rendered:
        missing = sorted({part.split("}")[0] for part in rendered.split("{{")[1:]})
        raise ValueError(f"Unresolved template placeholders: {', '.join(missing)}")
    return rendered


def load_config(path: Path = DEPLOY_PATH) -> dict:
    if not path.exists():
        raise FileNotFoundError(
            f"Missing {path.name}. Copy deploy.yaml.example to deploy.yaml or run wizard.sh."
        )
    return load_yaml(path)


def proxy_mode(config: dict) -> str:
    mode = str((config.get("proxy") or {}).get("mode") or "standalone").strip().lower()
    if mode not in {"standalone", "integrate"}:
        raise ValueError("proxy.mode must be 'standalone' or 'integrate'")
    return mode


def integrate_network_name(config: dict) -> str:
    integrate = (config.get("proxy") or {}).get("integrate") or {}
    name = str(integrate.get("network") or DEFAULT_INTEGRATE_NETWORK).strip()
    return name or DEFAULT_INTEGRATE_NETWORK


def bulwark_enabled(config: dict) -> bool:
    return to_bool((config.get("bulwark") or {}).get("enabled", True))


def backup_enabled(config: dict) -> bool:
    return to_bool((config.get("backup") or {}).get("enabled", False))


def backup_secret_keys(config: dict) -> tuple[str, ...]:
    """Secrets generated for the shared backup pipeline when it is enabled."""
    return ("BORG_PASSPHRASE",) if backup_enabled(config) else ()


def validate_backup_config(path: Path | None = None) -> None:
    """Validate the shared backup block when a deploy file is available."""
    path = path or DEPLOY_PATH
    if not path.exists():
        return
    backup_config.load_backup_settings(path)


def public_url(config: dict) -> str:
    hostname = str((config.get("stalwart") or {}).get("hostname") or "").strip()
    return f"https://{hostname}"


def stalwart_https_upstream(config: dict) -> bool:
    """Caddy terminates TLS. Stalwart HTTP :8080 is the reverse-proxy upstream.

    Post-wizard HTTPS :443 inside the container often resets Caddy (self-signed
    listener, Proxy Protocol, or TLS-on-TLS). Keep :8080 as primary unless the
    operator explicitly sets stalwart.caddy_upstream: https.
    """
    override = str((config.get("stalwart") or {}).get("caddy_upstream") or "http").strip().lower()
    return override in {"https", "443"}


def validate_config(config: dict) -> None:
    stalwart = config.get("stalwart") or {}
    if not isinstance(stalwart, dict):
        raise ValueError("stalwart section must be a mapping")

    hostname = str(stalwart.get("hostname") or "").strip()
    if not hostname or hostname in PLACEHOLDER_HOSTS:
        raise ValueError("stalwart.hostname must be set to your real mail hostname")

    domain = str(stalwart.get("domain") or "").strip()
    if not domain or domain in PLACEHOLDER_HOSTS:
        raise ValueError("stalwart.domain must be set to your real email domain")

    data_dir = str(stalwart.get("data_dir") or "").strip()
    if not data_dir:
        raise ValueError("stalwart.data_dir must be set")

    proxy_type = (config.get("proxy") or {}).get("type", "caddy")
    if proxy_type != "caddy":
        raise ValueError("proxy.type must be 'caddy' in v1")

    if bulwark_enabled(config):
        bulwark = config.get("bulwark") or {}
        webmail = str(bulwark.get("domain") or "").strip()
        if not webmail or webmail in PLACEHOLDER_WEBMAIL:
            raise ValueError("bulwark.domain must be set to your real webmail domain")
        if not str(bulwark.get("data_dir") or "").strip():
            raise ValueError("bulwark.data_dir must be set when bulwark is enabled")
        hostname = str(stalwart.get("hostname") or "").strip()
        if hostname.lower() == webmail.lower():
            raise ValueError(
                "bulwark.domain must differ from stalwart.hostname. "
                "Both apps serve /api and OAuth on the same paths, so they cannot "
                "share a host. Use e.g. webmail.example.com for Bulwark."
            )

    proxy_mode(config)


def derive_compose_files(config: dict) -> list[str]:
    files = ["docker-compose.yml"]
    if bulwark_enabled(config):
        files.append("bulwark.yml")
    if proxy_mode(config) == "integrate":
        files.append("integrate.yml")
        if bulwark_enabled(config):
            files.append("integrate-bulwark.yml")
    else:
        files.append("caddy.yml")
    return files


def compose_file_paths(config: dict) -> list[Path]:
    paths = [COMPOSE_DIR / name for name in derive_compose_files(config)]
    if NETWORK_OVERLAY_PATH.is_file():
        paths.append(NETWORK_OVERLAY_PATH)
    return paths


def idp_hostname(config: dict) -> str:
    """Hostname of the OIDC issuer, without a scheme or port."""
    origin = bulwark_idp_origin(config)
    if not origin:
        return ""
    host = origin.split("://", 1)[1]
    if host.startswith("["):
        return host
    return host.split(":", 1)[0]


def render_idp_hosts_overlay(config: dict) -> None:
    """Let Stalwart reach the public IdP name without changing Bulwark's DNS.

    Bulwark refuses OAuth metadata whose endpoints resolve to a private address,
    so this pin is only on Stalwart. host-gateway reaches Caddy's published
    443, the same route OpenCloud uses for the IdP.
    """
    host = idp_hostname(config)
    stalwart: dict[str, Any] = {}
    if host:
        stalwart["extra_hosts"] = [f"{host}:host-gateway"]
    NETWORK_OVERLAY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with NETWORK_OVERLAY_PATH.open("w") as handle:
        yaml.safe_dump({"services": {"stalwart": stalwart}}, handle, default_flow_style=False)


def random_secret(length: int = 32) -> str:
    return secrets.token_urlsafe(length)[:length]


def load_or_create_secrets(config: dict | None = None) -> dict:
    if SECRETS_PATH.is_file():
        data = load_yaml(SECRETS_PATH)
    else:
        data = {}

    operator_password = ""
    if config is not None:
        operator_password = str(
            (config.get("stalwart") or {}).get("recovery_admin_password") or ""
        ).strip()

    if operator_password:
        data["RECOVERY_ADMIN_PASSWORD"] = operator_password
    elif not str(data.get("RECOVERY_ADMIN_PASSWORD") or "").strip():
        data["RECOVERY_ADMIN_PASSWORD"] = random_secret(16)

    if not str(data.get("BULWARK_SESSION_SECRET") or "").strip():
        data["BULWARK_SESSION_SECRET"] = secrets.token_urlsafe(32)

    if config is not None:
        for key in backup_secret_keys(config):
            if not str(data.get(key) or "").strip():
                data[key] = secrets.token_urlsafe(32)

    save_yaml(SECRETS_PATH, data)
    SECRETS_PATH.chmod(0o600)
    return data


def chown_path(path: Path, uid: int, gid: int) -> None:
    try:
        hostfs.chown_path(path, uid, gid)
    except PermissionError:
        pass
    except OSError:
        pass


def chown_tree(path: Path, uid: int, gid: int) -> None:
    chown_path(path, uid, gid)
    for child in path.rglob("*"):
        chown_path(child, uid, gid)


def ensure_data_dirs(config: dict) -> None:
    stalwart = config["stalwart"]
    root = hostfs.ensure_writable_directory(stalwart["data_dir"])
    etc_dir = root / "etc"
    data_dir = root / "data"
    for path in (etc_dir, data_dir):
        path.mkdir(parents=True, exist_ok=True)
        chown_path(path, STALWART_UID, STALWART_UID)

    if bulwark_enabled(config):
        bulwark_root = hostfs.ensure_writable_directory(config["bulwark"]["data_dir"])
        for name in ("settings", "admin", "admin-state", "telemetry"):
            (bulwark_root / name).mkdir(parents=True, exist_ok=True)
        chown_tree(bulwark_root, BULWARK_UID, BULWARK_GID)


def _proxy_headers() -> str:
    return "header_up Host {host}"


# Credentialed JMAP (Authorization) cannot use ACAO * or Expose-Headers *.
# Stalwart usePermissiveCors emits * and no Allow-Credentials.
CORS_ALLOW_HEADERS = (
    "Authorization, Content-Type, Accept, X-Requested-With, Origin, "
    "X-JMAP-Prefix, X-JMAP-Request-Id, X-JMAP-Session-State"
)
CORS_ALLOW_METHODS = "GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS"


def _indent_block(text: str, spaces: int) -> str:
    pad = " " * spaces
    return "\n".join(f"{pad}{line}" if line.strip() else line for line in text.splitlines())


def _http_upstream(headers: str, proxy_cors: str) -> str:
    return f"""reverse_proxy stalwart:8080 {{
    {headers}{proxy_cors}
}}"""


def _https_upstream(hostname: str, headers: str, proxy_cors: str) -> str:
    return f"""reverse_proxy https://stalwart:443 {{
    {headers}{proxy_cors}
    transport http {{
        tls_insecure_skip_verify
        tls_server_name {hostname}
    }}
}}"""


def stalwart_caddy_block(
    hostname: str,
    cors_origin: str | None = None,
    *,
    https_upstream: bool = False,
) -> str:
    headers = _proxy_headers()
    cors = ""
    proxy_cors = ""
    if cors_origin:
        cors = f"""
    header {{
        Access-Control-Allow-Origin {cors_origin}
        Access-Control-Allow-Credentials true
        Access-Control-Allow-Methods "{CORS_ALLOW_METHODS}"
        Access-Control-Allow-Headers "{CORS_ALLOW_HEADERS}"
        Vary Origin
        defer
    }}
    @cors_preflight {{
        method OPTIONS
    }}
    handle @cors_preflight {{
        respond 204
    }}
"""
        # Strip Stalwart's ACAO: * so it cannot coexist with the deferred origin.
        # Do not delete Access-Control-Allow-Origin here after setting it —
        # Caddy's header_down delete wins over a later set of the same name.
        proxy_cors = """
    header_down -Access-Control-Allow-Origin
    header_down -Access-Control-Allow-Credentials
    header_down -Access-Control-Allow-Methods
    header_down -Access-Control-Allow-Headers
    header_down -Access-Control-Expose-Headers"""
    primary = (
        _https_upstream(hostname, headers, proxy_cors)
        if https_upstream
        else _http_upstream(headers, proxy_cors)
    )
    # One upstream only. Failing over 8080↔443 from Caddy looks like a port
    # scan and Stalwart bans the proxy IP (then /admin goes silent).
    proxy_indented = _indent_block(primary, 8)
    return f"""# stalwart-easy-deploy — mail admin + JMAP
{hostname} {{{cors}
    @scan_ban path_regexp {CADDY_SCAN_BAN_PATHS}
    handle @scan_ban {{
        respond 404
    }}
    handle {{
{proxy_indented}
    }}
    encode gzip
    log
}}"""


def https_origin(value: Any) -> str:
    """Origin of an https URL, or empty when the value is not an https URL."""
    text = str(value or "").strip()
    if "://" not in text:
        return ""
    scheme, rest = text.split("://", 1)
    if scheme.lower() != "https":
        return ""
    host = rest.split("/")[0].split("?")[0].split("#")[0].strip().lower()
    if not host or any(char in host for char in " @\\"):
        return ""
    return f"https://{host}"


def bulwark_idp_origin(config: dict) -> str:
    """Kanidm (or other OIDC issuer) origin embedded Element must be allowed to load."""
    identity = config.get("identity")
    if not isinstance(identity, dict):
        return ""
    oidc = identity.get("oidc")
    if not isinstance(oidc, dict):
        return ""
    return https_origin(str(oidc.get("issuer_url") or ""))


def bulwark_caddy_block(domain: str, *, idp_origin: str = "") -> str:
    headers = _proxy_headers()
    # Bulwark only puts sidebar-app origins in frame-src. Element's login
    # navigates that iframe to the IdP, which the parent policy then blocks.
    csp = ""
    if idp_origin:
        csp = (
            "\n"
            '        header_down Content-Security-Policy "frame-src \'self\' blob:" '
            f'"frame-src \'self\' blob: {idp_origin}"'
        )
    return f"""# stalwart-easy-deploy — webmail
{domain} {{
    reverse_proxy bulwark:3000 {{
        {headers}{csp}
    }}
    encode gzip
    log
}}"""


def site_blocks(config: dict) -> str:
    hostname = str(config["stalwart"]["hostname"]).strip()
    https_upstream = stalwart_https_upstream(config)
    if not bulwark_enabled(config):
        return stalwart_caddy_block(hostname, https_upstream=https_upstream)
    webmail = str(config["bulwark"]["domain"]).strip()
    cors_origin = f"https://{webmail}"
    return "\n\n".join(
        [
            stalwart_caddy_block(
                hostname, cors_origin=cors_origin, https_upstream=https_upstream
            ),
            bulwark_caddy_block(webmail, idp_origin=bulwark_idp_origin(config)),
        ]
    )


def render_caddyfile(config: dict) -> None:
    rendered = render_template(CADDY_TEMPLATE.read_text(), {"SITE_BLOCKS": site_blocks(config)})
    CADDYFILE.parent.mkdir(parents=True, exist_ok=True)
    CADDYFILE.write_text(rendered + "\n")


def render_integration_fragment(config: dict) -> None:
    INTEGRATION_DIR.mkdir(parents=True, exist_ok=True)
    INTEGRATION_CADDY_FRAGMENT.write_text(site_blocks(config) + "\n")


def bulwark_oauth_env_lines(config: dict) -> list[str]:
    """Kanidm OIDC for Bulwark. Password form is hidden; IMAP uses Stalwart app passwords."""
    identity = apply_engine_identity_sidecar(config)
    oidc = identity.get("oidc") if isinstance(identity.get("oidc"), dict) else {}
    issuer = str(oidc.get("issuer_url") or "").strip().rstrip("/")
    client_id = str(oidc.get("client_id") or "").strip()
    if not issuer or not client_id:
        return []
    return [
        "OAUTH_ENABLED=true",
        "OAUTH_ONLY=true",
        "AUTO_SSO_ENABLED=true",
        f"OAUTH_CLIENT_ID={client_id}",
        f"OAUTH_ISSUER_URL={issuer}",
        "OAUTH_SCOPES=openid profile email",
    ]


def write_compose_env(config: dict, secrets: dict) -> None:
    stalwart = config["stalwart"]
    image_name = str(stalwart.get("image") or STALWART_DEFAULT_IMAGE)
    image = f"{image_name}:{stalwart.get('tag') or STALWART_DEFAULT_TAG}"
    if image_name.rstrip("/").endswith(STALWART_UPSTREAM_IMAGE):
        print(
            f"  Note: stalwart.image is {image_name}, which includes Stalwart's proprietary "
            f"enterprise code. Set it to {STALWART_DEFAULT_IMAGE} (tag {STALWART_DEFAULT_TAG}) "
            "for the AGPL-only build; see README."
        )
    data_root = Path(str(stalwart["data_dir"]))
    ports = config.get("ports") or {}
    recovery_user = str(stalwart.get("recovery_admin_user") or "admin").strip() or "admin"
    lines = [
        f"STALWART_IMAGE={image}",
        f"STALWART_ETC_DIR={data_root / 'etc'}",
        f"STALWART_DATA_DIR={data_root / 'data'}",
        f"STALWART_PUBLIC_URL={public_url(config)}",
        f"STALWART_RECOVERY_ADMIN={recovery_user}:{secrets['RECOVERY_ADMIN_PASSWORD']}",
        f"SMTP_PORT={ports.get('smtp', 25)}",
        f"SUBMISSION_PORT={ports.get('submission', 587)}",
        f"SUBMISSIONS_PORT={ports.get('submissions', 465)}",
        f"IMAPS_PORT={ports.get('imaps', 993)}",
        f"SIEVE_PORT={ports.get('sieve', 4190)}",
    ]
    if bulwark_enabled(config):
        bulwark = config["bulwark"]
        bulwark_image = (
            f"{bulwark.get('image', 'ghcr.io/bulwarkmail/webmail')}:"
            f"{bulwark.get('tag', '1.9.2')}"
        )
        lines.extend(
            [
                f"BULWARK_IMAGE={bulwark_image}",
                f"BULWARK_DATA_DIR={Path(str(bulwark['data_dir']))}",
                f"BULWARK_APP_NAME={bulwark.get('app_name') or 'Webmail'}",
                f"BULWARK_SESSION_SECRET={secrets['BULWARK_SESSION_SECRET']}",
                f"JMAP_SERVER_URL={public_url(config)}",
            ]
        )
        lines.extend(bulwark_oauth_env_lines(config))
    if proxy_mode(config) == "standalone":
        lines.append(f"SED_CADDYFILE={CADDYFILE.resolve()}")
    COMPOSE_ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    COMPOSE_ENV_PATH.write_text("\n".join(lines) + "\n")
    COMPOSE_ENV_PATH.chmod(0o600)


def render_runtime_artifacts(config: dict, secrets: dict) -> None:
    # Identity must be merged before the Caddy site is rendered: embedded
    # Element navigates its iframe to the IdP, and that origin has to be in
    # Bulwark's frame-src.
    apply_engine_identity_sidecar(config)
    ensure_data_dirs(config)
    render_idp_hosts_overlay(config)
    if proxy_mode(config) == "integrate":
        render_integration_fragment(config)
    else:
        render_caddyfile(config)
    write_compose_env(config, secrets)


def stop_standalone_caddy() -> None:
    if subprocess.run(["docker", "inspect", "stalwart_caddy"], capture_output=True).returncode == 0:
        print("Stopping standalone stalwart_caddy (integrate mode uses easydeploy-engine Caddy)…")
        subprocess.run(["docker", "stop", "stalwart_caddy"], check=False)
        subprocess.run(["docker", "rm", "stalwart_caddy"], check=False)


def ensure_docker_network(name: str) -> None:
    result = subprocess.run(
        ["docker", "network", "inspect", name],
        capture_output=True,
    )
    if result.returncode != 0:
        subprocess.run(["docker", "network", "create", name], check=True)


def stack_network_names(config: dict) -> list[str]:
    """Networks the mail containers must share with each other and with Caddy."""
    names = ["stalwart-net"]
    if proxy_mode(config) == "integrate":
        names.append(DEFAULT_INTEGRATE_NETWORK)
    return names


def embedded_dns_missing(resolv_conf: str) -> bool:
    """True when a container is using the host stub resolver instead of Docker DNS.

    127.0.0.53 is systemd-resolved on the VPS loopback. It answers on the host
    and refuses connections from a container, so GitHub downloads and Stalwart's
    own DNS lookups fail with "Temporary failure in name resolution".
    """
    text = resolv_conf.strip()
    if not text:
        return False
    return "127.0.0.11" not in text


def release_host_smtp() -> None:
    """Stop Debian's Exim if it is holding port 25.

    Cloud images often enable exim4. Stalwart then cannot publish SMTP, and a
    failed bind has left the container up with no Docker network at all.
    """
    active = subprocess.run(
        ["systemctl", "is-active", "exim4.service"],
        capture_output=True,
        text=True,
    )
    enabled = subprocess.run(
        ["systemctl", "is-enabled", "exim4.service"],
        capture_output=True,
        text=True,
    )
    if (active.stdout or "").strip() != "active" and (enabled.stdout or "").strip() not in {
        "enabled",
        "enabled-runtime",
    }:
        return
    print("Stopping host Exim so Stalwart can bind SMTP ports…")
    subprocess.run(
        ["systemctl", "disable", "--now", "exim4.service", "exim4.socket"],
        check=False,
    )


def _inspect_container(name: str) -> dict | None:
    result = subprocess.run(
        ["docker", "inspect", name],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not (result.stdout or "").strip():
        return None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
        return None
    return payload[0]


def _attached_networks(info: dict) -> set[str]:
    networks = (info.get("NetworkSettings") or {}).get("Networks") or {}
    if not isinstance(networks, dict):
        return set()
    return set(networks)


def _read_resolv_conf(container: str) -> str:
    result = subprocess.run(
        ["docker", "exec", container, "cat", "/etc/resolv.conf"],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return ""
    return result.stdout or ""


def repair_stack_networks(config: dict) -> bool:
    """Attach mail containers to the proxy network. Return True if Stalwart needs a restart.

    A container with published mail ports can come up with an empty network
    list and the host resolver (127.0.0.53). Caddy is on easydeploy-net, so
    the name `stalwart` does not resolve and https://mail…/ is HTTP 502.
    """
    required = stack_network_names(config)
    targets = ["stalwart"]
    if bulwark_enabled(config):
        targets.append("bulwark")
    for name in targets:
        info = _inspect_container(name)
        if info is None:
            continue
        mode = str((info.get("HostConfig") or {}).get("NetworkMode") or "")
        attached = _attached_networks(info)
        if mode == "host":
            print(
                f"{name} is on the host network, so other containers cannot resolve it. "
                "Recreating it…"
            )
            run_compose("up", "-d", "--force-recreate", "--no-deps", "--wait", name)
            info = _inspect_container(name) or {}
            attached = _attached_networks(info)
        for network in required:
            if network in attached:
                continue
            print(f"Attaching {name} to {network}…")
            connected = subprocess.run(
                ["docker", "network", "connect", network, name],
                capture_output=True,
                text=True,
            )
            if connected.returncode != 0:
                detail = ((connected.stderr or connected.stdout) or "").strip()
                print(
                    f"Warning: could not attach {name} to {network}: {detail}",
                    file=sys.stderr,
                )
    if embedded_dns_missing(_read_resolv_conf("stalwart")):
        print(
            "Stalwart is using the host DNS stub. Restarting it so Docker DNS "
            "(127.0.0.11) is installed."
        )
        return True
    return False


def docker_compose_cmd() -> list[str]:
    if shutil.which("docker"):
        result = subprocess.run(
            ["docker", "compose", "version"],
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            return ["docker", "compose"]
    compose = shutil.which("docker-compose")
    if compose:
        return [compose]
    raise RuntimeError("Docker Compose v2 is required (docker compose)")


def print_stalwart_logs() -> None:
    if subprocess.run(["docker", "inspect", "stalwart"], capture_output=True).returncode != 0:
        return
    print("\n--- stalwart container logs (last 80 lines) ---", file=sys.stderr)
    subprocess.run(["docker", "logs", "stalwart", "--tail", "80"], check=False)


def run_compose(*args: str) -> None:
    cmd = docker_compose_cmd()
    for compose_file in compose_file_paths(load_config()):
        cmd.extend(["-f", str(compose_file)])
    cmd.extend(args)

    env = os.environ.copy()
    env["COMPOSE_PROJECT_NAME"] = COMPOSE_PROJECT_NAME
    if COMPOSE_ENV_PATH.is_file():
        for line in COMPOSE_ENV_PATH.read_text().splitlines():
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip()

    try:
        subprocess.run(cmd, cwd=COMPOSE_DIR, check=True, env=env)
    except subprocess.CalledProcessError:
        print_stalwart_logs()
        raise


def address_is_docker_lan(value: str) -> bool:
    """True if an IP or CIDR is in Docker/private ranges we must never ban."""
    raw = str(value or "").strip()
    if not raw:
        return False
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        try:
            ip = ipaddress.ip_address(raw.split("/")[0])
        except ValueError:
            return False
        net = ipaddress.ip_network(ip)
    return any(net.subnet_of(block) or net.overlaps(block) for block in PRIVATE_UNBAN_NETWORKS)


def _row_address(row: dict) -> str:
    """Best-effort IP/CIDR from a BlockedIp/AllowedIp JMAP object."""
    for key in ("address", "ip"):
        val = row.get(key)
        if isinstance(val, dict):
            val = val.get("address") or val.get("ip") or ""
        text = str(val or "").strip()
        if text:
            return text
    ident = str(row.get("id") or "").strip()
    try:
        ipaddress.ip_network(ident, strict=False)
        return ident
    except ValueError:
        return ""


def docker_allowlist_cidrs() -> list[str]:
    """172.16.0.0/12 covers 172.16–172.31 (so 172.19.0.0/16 is included)."""
    cidrs = [ALLOWED_DOCKER_LAN, "127.0.0.0/8"]
    listed = subprocess.run(
        [
            "docker",
            "inspect",
            "-f",
            "{{range $k, $v := .NetworkSettings.Networks}}{{$k}}\n{{end}}",
            "stalwart",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    for name in listed.stdout.splitlines():
        name = name.strip()
        if not name:
            continue
        subnets = subprocess.run(
            [
                "docker",
                "network",
                "inspect",
                "-f",
                "{{range .IPAM.Config}}{{.Subnet}}\n{{end}}",
                name,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        for line in subnets.stdout.splitlines():
            line = line.strip()
            if line:
                cidrs.append(line)
    return list(dict.fromkeys(cidrs))


JMAP_USING = ["urn:ietf:params:jmap:core", "urn:stalwart:jmap"]
JMAP_URLS = (
    "http://127.0.0.1:8080/jmap",
    "http://127.0.0.1:8080/api",
)
# Stalwart 0.16 ships WebUI 1.x (drop this pin on 1.x, see docs/stalwart-1x-upgrade.md). The default Application URL follows GitHub
# "latest", which became WebUI 2.x when Stalwart 1.0 shipped. That bundle
# refuses to sign in unless the provider advertises client-metadata documents,
# which neither 0.16 nor Kanidm does. Pin the last 1.x bundle instead.
WEBUI_COMPAT_URL = "https://github.com/stalwartlabs/webui/releases/download/v1.0.11/webui.zip"
WEBUI_FLOATING_LATEST = "https://github.com/stalwartlabs/webui/releases/latest/download/webui.zip"


def _jmap_ok(response: dict, call_id: str) -> dict:
    for entry in response.get("methodResponses") or []:
        if not isinstance(entry, list) or len(entry) < 3:
            continue
        name, payload, cid = entry[0], entry[1], entry[2]
        if cid != call_id:
            continue
        if name == "error" or str(name).endswith("/error"):
            detail = payload if isinstance(payload, dict) else {"description": payload}
            raise RuntimeError(
                detail.get("description") or detail.get("type") or str(payload)
            )
        if not isinstance(payload, dict):
            raise RuntimeError(f"unexpected JMAP payload for {call_id}: {payload!r}")
        return payload
    raise RuntimeError(f"no JMAP response for {call_id}")


def recovery_admin_user(config: dict) -> str:
    return str((config.get("stalwart") or {}).get("recovery_admin_user") or "admin").strip() or "admin"


def _jmap(
    config: dict,
    secrets: dict,
    method_calls: list,
    *,
    timeout: int = 15,
    username: str | None = None,
    using: list[str] | None = None,
) -> dict:
    """POST JMAP via curl already in the stalwart image (localhost, no extra container)."""
    user = username or recovery_admin_user(config)
    password = str(secrets.get("RECOVERY_ADMIN_PASSWORD") or "")
    payload = json.dumps({"using": using or JMAP_USING, "methodCalls": method_calls})
    last_error = "JMAP call failed"
    for url in JMAP_URLS:
        result = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                "stalwart",
                "curl",
                "-fsS",
                "--max-time",
                str(timeout),
                "-u",
                f"{user}:{password}",
                "-H",
                "Content-Type: application/json",
                "-H",
                "X-Forwarded-For: 127.0.0.1",
                "-d",
                payload,
                url,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        body = (result.stdout or "").strip()
        if result.returncode == 0 and body:
            try:
                data = json.loads(body)
            except json.JSONDecodeError:
                last_error = body[:400]
                continue
            if isinstance(data, dict):
                return data
            last_error = body[:400]
            continue
        last_error = ((result.stderr or result.stdout or "").strip() or last_error)[:400]
    raise RuntimeError(last_error)


def _jmap_list(config: dict, secrets: dict, type_name: str) -> list[dict]:
    prefix = type_name if type_name.startswith("x:") else f"x:{type_name}"
    queried = _jmap(config, secrets, [[f"{prefix}/query", {"limit": 500}, "q"]])
    ids = list(_jmap_ok(queried, "q").get("ids") or [])
    if not ids:
        return []
    got = _jmap(
        config,
        secrets,
        [[f"{prefix}/get", {"ids": ids}, "g"]],
    )
    return list(_jmap_ok(got, "g").get("list") or [])


def _is_bootstrap_error(exc: BaseException) -> bool:
    return "bootstrap mode" in str(exc).lower()


def bootstrap_update_fields(config: dict) -> dict:
    """Values for x:Bootstrap/set — Caddy owns TLS, Docker captures stdout."""
    stalwart = config.get("stalwart") or {}
    return {
        "serverHostname": str(stalwart.get("hostname") or "").strip(),
        "defaultDomain": str(stalwart.get("domain") or "").strip(),
        "requestTlsCertificate": False,
        "generateDkimKeys": True,
        "tracer": {
            "@type": "Stdout",
            "enable": True,
            "ansi": False,
            "buffered": True,
        },
    }


def complete_bootstrap(config: dict, secrets: dict) -> bool:
    """Finish first-boot setup without the WebUI (Caddy may already be banned)."""
    fields = bootstrap_update_fields(config)
    hostname = fields["serverHostname"]
    domain = fields["defaultDomain"]
    print(f"Stalwart is in bootstrap mode. Completing setup for {hostname} / {domain}…")
    try:
        payload = _jmap_ok(
            _jmap(
                config,
                secrets,
                [["x:Bootstrap/set", {"update": {"singleton": fields}}, "b"]],
                timeout=120,
            ),
            "b",
        )
    except RuntimeError as exc:
        print(f"Error: bootstrap failed: {exc}", file=sys.stderr)
        return False
    not_updated = payload.get("notUpdated") or {}
    if not_updated:
        print(f"Error: bootstrap rejected: {json.dumps(not_updated)[:600]}", file=sys.stderr)
        return False
    details = (payload.get("updated") or {}).get("singleton") or {}
    if isinstance(details, dict):
        user = str(details.get("username") or details.get("Username") or "").strip()
        secret = str(details.get("secret") or details.get("Secret") or "").strip()
        if secret:
            secrets["STALWART_ADMIN_USER"] = user or f"admin@{domain}"
            secrets["STALWART_ADMIN_PASSWORD"] = secret
            save_yaml(SECRETS_PATH, secrets)
            SECRETS_PATH.chmod(0o600)
            print(f"  administrator {secrets['STALWART_ADMIN_USER']} saved in {SECRETS_PATH}")
    print("  bootstrap written; restarting stalwart…")
    return True


def restart_stalwart_and_wait(config: dict, secrets: dict, *, attempts: int = 60) -> bool:
    subprocess.run(["docker", "restart", "stalwart"], check=False, capture_output=True)
    for _ in range(attempts):
        time.sleep(2)
        try:
            _jmap_list(config, secrets, "BlockedIp")
            print("  stalwart is up after restart")
            return True
        except RuntimeError as exc:
            if _is_bootstrap_error(exc):
                continue
            # Connection refused / curl errors while the process comes back.
            continue
    print(
        "Warning: stalwart did not become ready after bootstrap restart.",
        file=sys.stderr,
    )
    return False


@dataclass(frozen=True)
class SecurityReload:
    """Outcome of refreshing Stalwart's in-memory settings and blocklist.

    Truthy only when both reloads succeeded, so existing callers that restart
    on ``if not reload_stalwart_security(...)`` still do.
    """

    settings_ok: bool
    blocked_ok: bool

    def __bool__(self) -> bool:
        return self.settings_ok and self.blocked_ok


def security_ban_policy() -> dict[str, Any]:
    """Scan-path bans off, and every automatic ban expires after one hour."""
    return {
        "scanBanPaths": {},
        "scanBanRate": {"count": 1000000, "period": 86400000},
        "authBanPeriod": BAN_PERIOD_MS,
        "abuseBanPeriod": BAN_PERIOD_MS,
        "loiterBanPeriod": BAN_PERIOD_MS,
        "scanBanPeriod": BAN_PERIOD_MS,
    }


def value_mentions(value: Any, needle: str) -> bool:
    if isinstance(value, str):
        return needle in value
    if isinstance(value, dict):
        return any(value_mentions(item, needle) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(value_mentions(item, needle) for item in value)
    return False


def spam_dnsbl_validation_failed(error: str) -> bool:
    text = str(error or "")
    return "SpamDnsblServer" in text


def named_object_ids(error: str, object_name: str) -> list[str]:
    """Ids mentioned next to an object name in a JMAP validation error."""
    found: list[str] = []
    for match in re.finditer(re.escape(object_name), error or ""):
        window = error[match.start() : match.start() + 240]
        ident = re.search(r"""['"]id['"]\s*:\s*['"]([^'"]+)['"]""", window)
        if ident and ident.group(1) not in found:
            found.append(ident.group(1))
    return found


def dnsbl_ids_to_disable(servers: list[dict], error: str) -> list[str]:
    """Servers whose expressions break ReloadSettings.

    A named id is disabled on its own. Otherwise every server whose stored
    expressions use ``bit_and`` is disabled. If the error names the type but
    neither an id nor ``bit_and``, every enabled server is disabled so a
    settings reload can succeed.
    """
    known = {str(server.get("id") or "") for server in servers}
    named = [item for item in named_object_ids(error, "SpamDnsblServer") if item in known or not known]
    if named:
        return named
    bit_and: list[str] = []
    enabled: list[str] = []
    for server in servers:
        server_id = str(server.get("id") or "")
        if not server_id or server.get("enable") is False:
            continue
        enabled.append(server_id)
        if value_mentions(server, "bit_and"):
            bit_and.append(server_id)
    if bit_and:
        return bit_and
    if spam_dnsbl_validation_failed(error):
        return enabled
    return []


def repair_spam_dnsbl_for_reload(config: dict, secrets: dict, error: str) -> list[str]:
    """Disable SpamDnsblServer rows that make ReloadSettings refuse every object."""
    try:
        servers = _jmap_list(config, secrets, "SpamDnsblServer")
    except RuntimeError as exc:
        print(f"Warning: could not list SpamDnsblServer: {exc}", file=sys.stderr)
        return []
    disable = dnsbl_ids_to_disable(servers, error)
    if not disable:
        return []
    names = {
        str(server.get("id") or ""): str(server.get("name") or server.get("id") or "")
        for server in servers
    }
    updated = _jmap_ok(
        _jmap(
            config,
            secrets,
            [
                [
                    "x:SpamDnsblServer/set",
                    {"update": {server_id: {"enable": False} for server_id in disable}},
                    "d",
                ]
            ],
        ),
        "d",
    )
    not_updated = updated.get("notUpdated") or {}
    disabled = [server_id for server_id in disable if server_id not in not_updated]
    for server_id in disabled:
        label = names.get(server_id) or server_id
        print(
            f"  disabled SpamDnsblServer {label} ({server_id}); "
            "its expression fails validation on this Stalwart version"
        )
    if not_updated:
        print(f"Warning: could not disable some SpamDnsblServer rows: {not_updated}", file=sys.stderr)
    return disabled


def webui_url_is_incompatible(url: str) -> bool:
    """True when a 0.16 server would unpack a WebUI that cannot sign in."""
    value = url.strip().rstrip("/")
    if not value:
        return False
    lowered = value.lower()
    if lowered == WEBUI_FLOATING_LATEST.rstrip("/").lower():
        return True
    if "/stalwartlabs/webui/releases/latest/" in lowered:
        return True
    return "/stalwartlabs/webui/releases/download/v2" in lowered


def webui_pin_changes(applications: list[dict]) -> dict[str, dict[str, str]]:
    changes: dict[str, dict[str, str]] = {}
    for app in applications:
        if not isinstance(app, dict) or not app.get("id"):
            continue
        url = str(app.get("resourceUrl") or "")
        if not webui_url_is_incompatible(url):
            continue
        changes[str(app["id"])] = {"resourceUrl": WEBUI_COMPAT_URL}
    return changes


def pin_webui_bundle(config: dict, secrets: dict) -> None:
    """Keep the admin UI on the WebUI 1.x bundle this server can sign in with."""
    try:
        applications = _jmap_list(config, secrets, "Application")
    except RuntimeError as exc:
        if _is_bootstrap_error(exc):
            return
        raise RuntimeError(f"Could not list Stalwart applications: {exc}") from exc
    changes = webui_pin_changes(applications)
    if not changes:
        return
    updated = _jmap_ok(
        _jmap(
            config,
            secrets,
            [["x:Application/set", {"update": changes}, "u"]],
        ),
        "u",
    )
    if updated.get("notUpdated"):
        raise RuntimeError(f"Could not pin the Stalwart WebUI: {updated['notUpdated']}")
    _run_reload_action(config, secrets, "UpdateApps")
    print(f"  Pinned Stalwart WebUI to {WEBUI_COMPAT_URL}")


def _run_reload_action(config: dict, secrets: dict, action: str) -> None:
    result = _jmap_ok(
        _jmap(
            config,
            secrets,
            [
                [
                    "x:Action/set",
                    {"create": {f"reload-{action}": {"@type": action}}},
                    "r",
                ]
            ],
        ),
        "r",
    )
    not_created = result.get("notCreated") or {}
    if not_created:
        raise RuntimeError(str(not_created))


def _report_reload_failure(label: str, exc: BaseException, *, warn: bool) -> None:
    if warn:
        print(f"Warning: could not reload {label}: {exc}", file=sys.stderr)
    else:
        print(f"  could not reload {label}: {str(exc)[:300]}")


def reload_blocked_ips(config: dict, secrets: dict, *, warn: bool = True) -> bool:
    try:
        _run_reload_action(config, secrets, "ReloadBlockedIps")
    except RuntimeError as exc:
        _report_reload_failure("blocked/allowed IP caches", exc, warn=warn)
        return False
    print("  reloaded blocked/allowed IP caches")
    return True


def reload_stalwart_security(config: dict, secrets: dict, *, warn: bool = True) -> SecurityReload:
    """Reload settings and IP caches after API writes.

    Stalwart keeps the listener's settings and blocklist in memory.
    ReloadSettings activates scan-ban, ban periods and useXForwarded.
    ReloadBlockedIps drops deleted bans. It always runs, even when
    ReloadSettings is refused by an unrelated invalid object.
    """
    settings_ok = False
    try:
        _run_reload_action(config, secrets, "ReloadSettings")
        settings_ok = True
        print("  reloaded settings")
    except RuntimeError as exc:
        if spam_dnsbl_validation_failed(str(exc)):
            print(
                "  ReloadSettings refused a SpamDnsblServer expression; "
                "disabling the broken servers and retrying…",
                file=sys.stderr,
            )
            if repair_spam_dnsbl_for_reload(config, secrets, str(exc)):
                try:
                    _run_reload_action(config, secrets, "ReloadSettings")
                    settings_ok = True
                    print("  reloaded settings after disabling invalid DNSBL servers")
                except RuntimeError as retry_exc:
                    _report_reload_failure("settings", retry_exc, warn=warn)
            else:
                _report_reload_failure("settings", exc, warn=warn)
        else:
            _report_reload_failure("settings", exc, warn=warn)
    blocked_ok = reload_blocked_ips(config, secrets, warn=warn)
    return SecurityReload(settings_ok=settings_ok, blocked_ok=blocked_ok)


SUBMISSION_LISTENER = {
    "name": "submission",
    "bind": {"[::]:587": True},
    "protocol": "smtp",
    "useTls": True,
    "tlsImplicit": False,
}


def _listener_ports(listener: dict) -> set[int]:
    ports: set[int] = set()
    for address in (listener.get("bind") or {}):
        _, _, port = str(address).rpartition(":")
        if port.isdigit():
            ports.add(int(port))
    return ports


def submission_listener_plan(listeners: list[dict]) -> dict | None:
    """Payload for a STARTTLS submission listener on 587, or None if one exists.

    Stalwart's built-in listeners cover 25, 465, 993, 995, 4190, 443 and 8080
    but not 587, although compose publishes it. Its SMTP rules treat every
    port other than 25 as submission (auth required, offered only after TLS),
    so the listener needs no extra settings.
    """
    for listener in listeners:
        if isinstance(listener, dict) and 587 in _listener_ports(listener):
            return None
    payload = dict(SUBMISSION_LISTENER)
    names = {str(item.get("name")) for item in listeners if isinstance(item, dict)}
    if payload["name"] in names:
        payload["name"] = "submission-587"
    return payload


def smtp_banner_ok(port: int, *, host: str = "127.0.0.1", timeout: float = 5.0) -> bool:
    """True when something answers with an SMTP 220 greeting.

    Docker's port proxy accepts the connection even when nothing listens in
    the container, so connecting alone proves nothing.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout) as sock:
            sock.settimeout(timeout)
            return sock.recv(512).startswith(b"220")
    except OSError:
        return False


def ensure_submission_listener(config: dict, secrets: dict) -> None:
    try:
        payload = submission_listener_plan(_jmap_list(config, secrets, "NetworkListener"))
        if payload is None:
            return
        created = _jmap_ok(
            _jmap(config, secrets, [["x:NetworkListener/set", {"create": {"submission": payload}}, "l"]]),
            "l",
        )
        if created.get("notCreated"):
            raise RuntimeError(str(created["notCreated"]))
    except RuntimeError as exc:
        print(f"Warning: could not add the port 587 submission listener: {exc}", file=sys.stderr)
        return
    print("  Added SMTP submission listener on port 587 (STARTTLS)")
    host_port = int((config.get("ports") or {}).get("submission", 587))
    if smtp_banner_ok(host_port):
        return
    print("  Listener did not hot-load; restarting stalwart…")
    if restart_stalwart_and_wait(config, secrets) and not smtp_banner_ok(host_port):
        print(f"Warning: nothing answers SMTP on port {host_port} after restart", file=sys.stderr)


def protect_caddy_from_autoban(
    config: dict, secrets: dict, *, clear_all_blocks: bool = False
) -> None:
    """Unban proxy IPs, allowlist Docker networks, and make bans expire.

    ``clear_all_blocks`` deletes every BlockedIp (used by ``--unlock-proxy``).
    A normal apply only removes Docker and other private ranges, so a real
    spam ban is left alone.

    Uses curl inside the existing stalwart container against 127.0.0.1 so this
    still works while Caddy is banned. No extra container is started.
    """
    if subprocess.run(["docker", "inspect", "stalwart"], capture_output=True).returncode != 0:
        print("Skipping proxy allowlist: stalwart container is not running.", file=sys.stderr)
        return
    print("Allowlisting Docker networks in Stalwart so Caddy cannot be auto-banned…")
    try:
        blocked = _jmap_list(config, secrets, "BlockedIp")
    except RuntimeError as exc:
        if not _is_bootstrap_error(exc):
            print(
                f"Warning: could not query BlockedIp: {exc}. "
                "Re-run apply.sh --unlock-proxy once Stalwart is reachable.",
                file=sys.stderr,
            )
            return
        if not complete_bootstrap(config, secrets):
            return
        if not restart_stalwart_and_wait(config, secrets):
            return
        try:
            blocked = _jmap_list(config, secrets, "BlockedIp")
        except RuntimeError as exc2:
            print(f"Warning: could not query BlockedIp after bootstrap: {exc2}", file=sys.stderr)
            return
    if blocked:
        print(f"  BlockedIp entries: {len(blocked)}")
        for row in blocked:
            print(f"    {_row_address(row) or '?'} id={row.get('id')}")
    else:
        print("  BlockedIp entries: none returned by JMAP")
    banned_ids = []
    for row in blocked:
        addr = _row_address(row)
        row_id = str(row.get("id") or "")
        if not row_id:
            continue
        if clear_all_blocks or address_is_docker_lan(addr or row_id):
            banned_ids.append(row_id)
            print(f"  removing BlockedIp {addr or row_id} ({row_id})")
        else:
            print(f"  leaving BlockedIp {addr or row_id} ({row_id})")
    if banned_ids:
        try:
            destroyed = _jmap_ok(
                _jmap(
                    config,
                    secrets,
                    [["x:BlockedIp/set", {"destroy": banned_ids}, "d"]],
                ),
                "d",
            )
            not_destroyed = destroyed.get("notDestroyed") or {}
            if not_destroyed:
                print(f"Warning: failed to delete some BlockedIp entries: {not_destroyed}", file=sys.stderr)
        except RuntimeError as exc:
            print(f"Warning: failed to delete BlockedIp entries: {exc}", file=sys.stderr)
    try:
        allowed = _jmap_list(config, secrets, "AllowedIp")
    except RuntimeError as exc:
        print(f"Warning: could not query AllowedIp: {exc}", file=sys.stderr)
        allowed = []
    have_allow = {_row_address(row) for row in allowed}
    create_map: dict[str, dict] = {}
    for cidr in docker_allowlist_cidrs():
        if cidr in have_allow:
            print(f"  AllowedIp {cidr} already present")
            continue
        key = f"net{len(create_map)}"
        create_map[key] = {
            "address": cidr,
            "reason": "easydeploy docker networks (caddy)",
        }
    if create_map:
        try:
            created = _jmap_ok(
                _jmap(
                    config,
                    secrets,
                    [["x:AllowedIp/set", {"create": create_map}, "c"]],
                ),
                "c",
            )
            not_created = created.get("notCreated") or {}
            if not_created:
                print(f"Warning: failed to create AllowedIp: {not_created}", file=sys.stderr)
            else:
                for body in create_map.values():
                    print(f"  created AllowedIp {body['address']}")
        except RuntimeError as exc:
            print(f"Warning: failed to create AllowedIp: {exc}", file=sys.stderr)
    try:
        updated = _jmap_ok(
            _jmap(
                config,
                secrets,
                [["x:Http/set", {"update": {"singleton": {"useXForwarded": True}}}, "u"]],
            ),
            "u",
        )
        if updated.get("notUpdated"):
            raise RuntimeError(str(updated["notUpdated"]))
        print("  Http.useXForwarded=true")
    except RuntimeError as exc:
        print(f"Warning: could not set Http.useXForwarded=true: {exc}", file=sys.stderr)
    # An address on the allowed list is never blocked, but only after
    # ReloadSettings or a restart. A BlockedIp row that already exists is
    # still enforced until it is deleted and ReloadBlockedIps runs.
    # Immediate URL bans are also cleared, and every ban category expires.
    try:
        updated = _jmap_ok(
            _jmap(
                config,
                secrets,
                [
                    [
                        "x:Security/set",
                        {"update": {"singleton": security_ban_policy()}},
                        "s",
                    ]
                ],
            ),
            "s",
        )
        if updated.get("notUpdated"):
            raise RuntimeError(str(updated["notUpdated"]))
        print("  Security: scan-ban paths cleared; automatic bans expire after 1 hour")
    except RuntimeError as exc:
        print(f"Warning: could not update Security scan-ban: {exc}", file=sys.stderr)
    reloaded = reload_stalwart_security(config, secrets)
    if reloaded:
        return
    print("  Hot reload failed; restarting stalwart to flush stale IP caches…")
    if restart_stalwart_and_wait(config, secrets) and not reloaded.blocked_ok:
        reload_blocked_ips(config, secrets)


IDENTITY_SIDECAR = INTEGRATION_DIR / "identity-provider.yaml"
KANIDM_DIRECTORY_DESCRIPTION = "Kanidm"
KANIDM_OIDC_DIRECTORY_DESCRIPTION = "Kanidm OIDC"
# Fallback filters if the engine sidecar is missing. Keep in sync with
# easydeploy-engine/scripts/oidc_wire.py.
KANIDM_LDAP_FILTER_LOGIN = (
    "(&(|(objectclass=account)(objectclass=person))(|(name=?)(uid=?)(mail=?)(spn=?)))"
)
KANIDM_LDAP_FILTER_MAILBOX = (
    "(&(|(objectclass=account)(objectclass=person))(|(mail=?)(spn=?)))"
)  # legacy; build_ldap_directory replaces this with the mail-users filter


def managed_is_false(section: dict | None) -> bool:
    value = (section or {}).get("managed")
    if value is False:
        return True
    return str(value or "").strip().lower() in {"false", "no", "0"}


def apply_engine_identity_sidecar(config: dict, sidecar_path: Path | None = None) -> dict:
    """Merge Kanidm identity settings from the engine sidecar. Operator deploy.yaml wins."""
    path = sidecar_path or IDENTITY_SIDECAR
    identity = config.get("identity")
    if not isinstance(identity, dict):
        identity = {}
        config["identity"] = identity
    if managed_is_false(identity):
        return identity
    existing_provider = str(identity.get("provider") or "").strip().lower()
    if existing_provider and existing_provider != "kanidm":
        return identity
    if path is None or not path.is_file():
        return identity
    sidecar = load_yaml(path)
    for key, value in sidecar.items():
        if key == "managed":
            continue
        if key in {"ldap", "oidc"} and isinstance(value, dict):
            section = identity.setdefault(key, {})
            if not isinstance(section, dict):
                identity[key] = dict(value)
                continue
            for nested_key, nested_value in value.items():
                if section.get(nested_key) in (None, ""):
                    section[nested_key] = nested_value
            continue
        if identity.get(key) in (None, ""):
            identity[key] = value
    identity.setdefault("provider", "kanidm")
    return identity


def _sibling_kanidm_ldap_token() -> str:
    secrets_path = PROJECT_ROOT.parent / "kanidm-easy-deploy" / ".kanidm-easy-deploy" / "secrets.yaml"
    if not secrets_path.is_file():
        return ""
    return str(load_yaml(secrets_path).get("LDAP_TOKEN") or "").strip()


def build_ldap_directory(identity: dict, secrets: dict) -> dict | None:
    ldap = identity.get("ldap") if isinstance(identity.get("ldap"), dict) else {}
    bind_secret = str(
        ldap.get("bind_secret") or secrets.get("LDAP_TOKEN") or _sibling_kanidm_ldap_token() or ""
    ).strip()
    base_dn = str(ldap.get("base_dn") or "").strip()
    if not bind_secret or not base_dn:
        return None
    from scripts.mailboxes import mailbox_filter_for

    return {
        "@type": "Ldap",
        "description": KANIDM_DIRECTORY_DESCRIPTION,
        "url": str(ldap.get("url") or "ldaps://kanidm:3636").strip(),
        "baseDn": base_dn,
        "bindDn": str(ldap.get("bind_dn") or "dn=token").strip(),
        "bindSecret": {"@type": "Value", "secret": bind_secret},
        "bindAuthentication": True,
        "allowInvalidCerts": True,
        "useTls": True,
        "filterLogin": str(ldap.get("filter_login") or KANIDM_LDAP_FILTER_LOGIN),
        "filterMailbox": mailbox_filter_for(base_dn, str(ldap.get("filter_mailbox") or "")),
        "attrEmail": {str(ldap.get("attr_email") or "mail"): True, "emailprimary": True},
        "attrDescription": {str(ldap.get("attr_description") or "displayname"): True},
        "attrMemberOf": {str(ldap.get("attr_member_of") or "memberof"): True},
        "attrClass": {"objectclass": True},
        "groupClass": str(ldap.get("group_class") or "group"),
    }


def build_oidc_directory(identity: dict) -> dict | None:
    oidc = identity.get("oidc") if isinstance(identity.get("oidc"), dict) else {}
    issuer = str(oidc.get("issuer_url") or "").strip()
    if not issuer:
        return None
    client_id = str(oidc.get("client_id") or "stalwart-webui").strip() or "stalwart-webui"
    payload: dict[str, Any] = {
        "@type": "Oidc",
        "description": KANIDM_OIDC_DIRECTORY_DESCRIPTION,
        "issuerUrl": issuer,
        "requireAudience": str(oidc.get("require_audience") or client_id),
        "requireScopes": {"openid": True, "email": True, "profile": True},
        "claimUsername": str(oidc.get("claim_username") or "preferred_username"),
        "claimName": str(oidc.get("claim_name") or "name"),
        "claimGroups": str(oidc.get("claim_groups") or "groups"),
    }
    username_domain = str(oidc.get("username_domain") or "").strip()
    if username_domain:
        payload["usernameDomain"] = username_domain
    return payload


def _directory_matches(item: dict, payload: dict) -> bool:
    wanted = str(payload.get("description") or "").strip()
    have = str(item.get("description") or "").strip()
    if wanted and have == wanted:
        return True
    kind = str(payload.get("@type") or "").strip().lower()
    if kind == "ldap":
        url = str(item.get("url") or item.get("issuerUrl") or "")
        target = str(payload.get("url") or "")
        return bool(target) and (url == target or "kanidm:3636" in url)
    if kind == "oidc":
        issuer = str(item.get("issuerUrl") or item.get("url") or "")
        target = str(payload.get("issuerUrl") or "")
        return bool(target) and issuer == target
    return False


def _destroy_directories(config: dict, secrets: dict, ids: list[str]) -> None:
    leftover = [item for item in ids if item]
    if not leftover:
        return
    destroyed = _jmap_ok(
        _jmap(
            config,
            secrets,
            [["x:Directory/set", {"destroy": leftover}, "d"]],
        ),
        "d",
    )
    if destroyed.get("notDestroyed"):
        raise RuntimeError(str(destroyed["notDestroyed"]))


def _upsert_directory(
    config: dict,
    secrets: dict,
    directories: list[dict],
    payload: dict,
    create_key: str,
) -> str:
    matches = [item for item in directories if isinstance(item, dict) and _directory_matches(item, payload)]
    existing = next((item for item in matches if item.get("id")), None)
    extras = [str(item["id"]) for item in matches[1:] if item.get("id")]
    if existing and existing.get("id"):
        directory_id = str(existing["id"])
        updated = _jmap_ok(
            _jmap(
                config,
                secrets,
                [["x:Directory/set", {"update": {directory_id: payload}}, "d"]],
            ),
            "d",
        )
        if updated.get("notUpdated"):
            raise RuntimeError(str(updated["notUpdated"]))
        if extras:
            _destroy_directories(config, secrets, extras)
            print(f"  Removed {len(extras)} duplicate Stalwart director{'y' if len(extras) == 1 else 'ies'}")
        return directory_id
    created = _jmap_ok(
        _jmap(
            config,
            secrets,
            [["x:Directory/set", {"create": {create_key: payload}}, "d"]],
        ),
        "d",
    )
    if created.get("notCreated"):
        raise RuntimeError(str(created["notCreated"]))
    created_obj = (created.get("created") or {}).get(create_key) or {}
    directory_id = str(created_obj.get("id") or "")
    if not directory_id:
        raise RuntimeError("Directory/set did not return an id")
    if extras:
        _destroy_directories(config, secrets, extras)
    return directory_id


def apply_kanidm_directory(config: dict, secrets: dict) -> None:
    """Select Kanidm OIDC for browser SSO. LDAP stays registered; IMAP uses app passwords."""
    operator_identity = config.get("identity") if isinstance(config.get("identity"), dict) else {}
    operator_prefer = str(operator_identity.get("auth_directory") or "").strip().lower()
    identity = apply_engine_identity_sidecar(config)
    if str(identity.get("provider") or "").strip().lower() != "kanidm":
        return
    if managed_is_false(identity):
        return
    ldap_payload = build_ldap_directory(identity, secrets)
    if ldap_payload is None:
        raise RuntimeError(
            "Kanidm identity is enabled but Stalwart has no LDAP bind secret or base DN. "
            "Re-apply kanidm-easy-deploy (so LDAP_TOKEN exists), then re-apply Stalwart."
        )
    oidc_payload = build_oidc_directory(identity)
    try:
        directories = _jmap_list(config, secrets, "Directory")
    except RuntimeError as exc:
        raise RuntimeError(f"Could not list Stalwart directories for Kanidm: {exc}") from exc
    try:
        ldap_id = _upsert_directory(config, secrets, directories, ldap_payload, "kanidm")
        directories = _jmap_list(config, secrets, "Directory")
        oidc_id = ""
        if oidc_payload:
            oidc_id = _upsert_directory(config, secrets, directories, oidc_payload, "kanidmOidc")
        use_oidc = bool(oidc_id) and operator_prefer != "ldap"
        if use_oidc:
            directory_id = oidc_id
            kind = f"OIDC ({oidc_payload['issuerUrl']})"
        else:
            directory_id = ldap_id
            kind = f"LDAP ({ldap_payload['url']}, {ldap_payload['baseDn']})"
        auth = _jmap_ok(
            _jmap(
                config,
                secrets,
                [
                    [
                        "x:Authentication/set",
                        {"update": {"singleton": {"directoryId": directory_id}}},
                        "a",
                    ]
                ],
            ),
            "a",
        )
        if auth.get("notUpdated"):
            raise RuntimeError(str(auth["notUpdated"]))
    except RuntimeError as exc:
        raise RuntimeError(f"Could not apply Kanidm directory: {exc}") from exc
    secrets["KANIDM_DIRECTORY_ID"] = directory_id
    secrets["KANIDM_LDAP_DIRECTORY_ID"] = ldap_id
    if oidc_id:
        secrets["KANIDM_OIDC_DIRECTORY_ID"] = oidc_id
    save_yaml(SECRETS_PATH, secrets)
    print(f"  Stalwart authentication directory is Kanidm {kind}")
    if use_oidc:
        print("  Bulwark SSO uses Kanidm. IMAP/SMTP should use a Stalwart app password.")
    elif oidc_id:
        print("  Kanidm OIDC directory is registered but not selected (identity.auth_directory: ldap)")
    if not use_oidc:
        # v0.16 keeps Authentication.directoryId in memory until settings reload.
        if not reload_stalwart_security(config, secrets):
            print("  Directory change did not hot-reload; restarting stalwart…")
            if not restart_stalwart_and_wait(config, secrets):
                raise RuntimeError("Stalwart did not come back after the directory reload")
        ensure_oidc_directory_live(config, secrets, wait_seconds=0, strict=False)
        return
    # On a fresh engine run the IdP hostname is not served until shared Caddy
    # starts after this kit, so only one quick attempt is made here.
    ensure_oidc_directory_live(config, secrets, wait_seconds=0, strict=False)


def oidc_discovery_url(config: dict) -> str:
    identity = config.get("identity") if isinstance(config.get("identity"), dict) else {}
    oidc = identity.get("oidc") if isinstance(identity.get("oidc"), dict) else {}
    issuer = str(oidc.get("issuer_url") or "").strip().rstrip("/")
    if not issuer:
        return ""
    return f"{issuer}/.well-known/openid-configuration"


def stalwart_fetch(url: str) -> tuple[bool, str]:
    """GET ``url`` from inside the stalwart container, the same route Stalwart uses."""
    result = subprocess.run(
        [
            "docker",
            "exec",
            "stalwart",
            "curl",
            "-sS",
            "-o",
            "/dev/null",
            "-w",
            "%{http_code}",
            "--connect-timeout",
            "3",
            "--max-time",
            "8",
            url,
        ],
        capture_output=True,
        text=True,
    )
    status = (result.stdout or "").strip()
    if result.returncode == 0 and status == "200":
        return True, ""
    detail = (result.stderr or "").strip()
    if result.returncode == 0:
        detail = f"HTTP {status}"
    return False, detail or f"curl exited {result.returncode}"


def wait_for_discovery(url: str, wait_seconds: int) -> tuple[bool, str]:
    deadline = time.monotonic() + max(wait_seconds, 0)
    while True:
        ok, detail = stalwart_fetch(url)
        if ok or time.monotonic() >= deadline:
            return ok, detail
        time.sleep(3)


def stalwart_started_at() -> str:
    info = _inspect_container("stalwart") or {}
    return str((info.get("State") or {}).get("StartedAt") or "")


def _docker_time_to_epoch(value: str) -> int:
    """Whole seconds for a Docker RFC 3339 timestamp (nanoseconds are dropped)."""
    from datetime import datetime, timezone

    stamp = value.strip()[:19]
    try:
        parsed = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return 0
    return int(parsed.replace(tzinfo=timezone.utc).timestamp())


OIDC_BUILD_ERRORS = (
    "Discovery fetch failed",
    "Discovery HTTP error",
    "Discovery JSON parse error",
    "Issuer mismatch",
    "JWKS fetch failed",
    "JWKS HTTP error",
    "JWKS contains no usable keys",
    "Default directory with ID",
)


def stalwart_directory_error(started_at: str) -> str:
    """OIDC directory build error logged while the current container started."""
    start = _docker_time_to_epoch(started_at)
    if not start:
        return ""
    result = subprocess.run(
        [
            "docker",
            "logs",
            "--since",
            str(start - 1),
            "--until",
            str(start + 300),
            "stalwart",
        ],
        capture_output=True,
        text=True,
    )
    text = f"{result.stdout or ''}\n{result.stderr or ''}"
    for line in text.splitlines():
        if any(needle in line for needle in OIDC_BUILD_ERRORS):
            return line.strip()
    return ""


def _load_oidc_state() -> dict:
    if not OIDC_STATE_PATH.is_file():
        return {}
    try:
        data = json.loads(OIDC_STATE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _record_oidc_live(directory_id: str, started_at: str) -> None:
    OIDC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    OIDC_STATE_PATH.write_text(
        json.dumps({"directory_id": directory_id, "started_at": started_at}) + "\n"
    )


def set_startup_idp_wait(url: str) -> None:
    """Make Stalwart wait for ``url`` at startup (see compose entrypoint)."""
    if url:
        subprocess.run(
            ["docker", "exec", "-i", "stalwart", "sh", "-c", f"cat > {IDP_WAIT_FILE}"],
            input=url + "\n",
            capture_output=True,
            text=True,
        )
    else:
        subprocess.run(
            ["docker", "exec", "stalwart", "rm", "-f", IDP_WAIT_FILE],
            capture_output=True,
        )


def ensure_oidc_directory_live(
    config: dict, secrets: dict, *, wait_seconds: int, strict: bool
) -> bool:
    """Make the selected Kanidm OIDC directory the one Stalwart is actually using.

    Stalwart fetches OIDC discovery only while building its directories and
    never retries. ReloadSettings rebuilds them, but refuses to swap in the
    result if any object in the registry has a build error, even an unrelated
    one. A restart always rebuilds. So: confirm discovery is reachable from
    inside the container, try a reload, and fall back to a restart verified
    from the startup log.

    ``strict`` raises instead of warning. Kit apply is not strict because the
    IdP hostname may not be served yet; ``apply.sh --reload-identity`` is.
    """
    apply_engine_identity_sidecar(config)
    oidc_id = str(secrets.get("KANIDM_OIDC_DIRECTORY_ID") or "")
    selected = str(secrets.get("KANIDM_DIRECTORY_ID") or "")
    url = oidc_discovery_url(config)
    if _inspect_container("stalwart") is None:
        return True
    if not oidc_id or selected != oidc_id or not url:
        OIDC_STATE_PATH.unlink(missing_ok=True)
        set_startup_idp_wait("")
        return True

    def not_live(reason: str) -> bool:
        OIDC_STATE_PATH.unlink(missing_ok=True)
        message = (
            "Stalwart could not load the Kanidm OIDC directory, so webmail "
            f"cannot accept its tokens: {reason}"
        )
        if strict:
            raise RuntimeError(message)
        print(
            f"Warning: {message}\n"
            "  This is expected before shared Caddy serves the identity hostname. "
            "easydeploy-engine retries after Caddy starts "
            "(or run: bash apply.sh --reload-identity).",
            file=sys.stderr,
        )
        return False

    ok, detail = wait_for_discovery(url, wait_seconds)
    if not ok and strict:
        # Caddy can answer its reload and still reject TLS for a new name
        # (certificate not ready, or a handshake alert). Stalwart only fetches
        # this URL while building directories, so restart it with the startup
        # wait in place and try once more.
        print("  Identity endpoint is not reachable yet; restarting stalwart so it waits and retries…")
        set_startup_idp_wait(url)
        if restart_stalwart_and_wait(config, secrets):
            ok, detail = wait_for_discovery(url, wait_seconds)
    if not ok:
        return not_live(f"{url} is unreachable from the stalwart container ({detail})")
    set_startup_idp_wait(url)

    started = stalwart_started_at()
    state = _load_oidc_state()
    if state.get("directory_id") == oidc_id:
        if state.get("started_at") == started:
            return True
        # The directory was already selected before this container started,
        # so its startup build is authoritative.
        if started and not stalwart_directory_error(started):
            _record_oidc_live(oidc_id, started)
            return True

    print("Loading the Kanidm OIDC directory in Stalwart…")
    if reload_stalwart_security(config, secrets, warn=False):
        _record_oidc_live(oidc_id, started)
        return True
    print("  Settings reload was refused; restarting stalwart so the directory is rebuilt…")
    if not restart_stalwart_and_wait(config, secrets):
        return not_live("stalwart did not come back after the restart")
    started = stalwart_started_at()
    failure = stalwart_directory_error(started)
    if failure:
        return not_live(failure)
    _record_oidc_live(oidc_id, started)
    print("  Kanidm OIDC directory is loaded")
    return True


def apply_mail_fallback(config: dict, secrets: dict) -> None:
    """Relay unknown same-domain recipients to Microsoft, except mail Microsoft sent us."""
    from scripts.mail_fallback import MICROSOFT_ROUTE, plan_fallback

    try:
        domains = _jmap_list(config, secrets, "Domain")
        routes = _jmap_list(config, secrets, "MtaRoute")
    except RuntimeError as exc:
        raise RuntimeError(f"Could not read Stalwart mail routing: {exc}") from exc
    changes = plan_fallback(config, domains=domains, routes=routes)
    if not changes:
        return
    calls: list = []
    if "destroy_route_id" in changes:
        calls.append(["x:MtaRoute/set", {"destroy": [changes["destroy_route_id"]]}, "destroy"])
    if "create_route" in changes:
        calls.append(["x:MtaRoute/set", {"create": {MICROSOFT_ROUTE: changes["create_route"]}}, "create"])
    if "update_route" in changes:
        update = changes["update_route"]
        calls.append(["x:MtaRoute/set", {"update": {update["id"]: update["payload"]}}, "update"])
    if "domain" in changes:
        domain = changes["domain"]
        calls.append(
            ["x:Domain/set", {"update": {domain["id"]: {"allowRelaying": domain["allowRelaying"]}}}, "domain"]
        )
    if "route_expression" in changes:
        calls.append(
            [
                "x:MtaOutboundStrategy/set",
                {"update": {"singleton": {"route": changes["route_expression"]}}},
                "strategy",
            ]
        )
    for method, payload, call_id in calls:
        result = _jmap_ok(_jmap(config, secrets, [[method, payload, call_id]]), call_id)
        for key in ("notCreated", "notUpdated", "notDestroyed"):
            if result.get(key):
                raise RuntimeError(f"Could not apply Microsoft fallback ({key}): {result[key]}")
    if changes.get("domain", {}).get("allowRelaying"):
        host = str((changes.get("create_route") or changes.get("update_route", {}).get("payload") or {}).get("address") or "")
        print(f"  Microsoft fallback: unknown recipients relay to {host}, except mail from Microsoft")
    elif "destroy_route_id" in changes or changes.get("domain", {}).get("allowRelaying") is False:
        print("  Microsoft fallback is off")


def reload_identity() -> None:
    """Finish what needs the shared Caddy: the mail certificate and the Kanidm directory.

    easydeploy-engine runs this after it starts Caddy with this kit's site
    block. On a fresh deploy that is the first moment Caddy can hold a
    certificate for the mail hostname, so copy it now rather than leaving
    IMAPS and SMTPS without one until the hourly sync.
    """
    if not SECRETS_PATH.is_file() or _inspect_container("stalwart") is None:
        return
    config = load_config()
    secrets = load_or_create_secrets(config)
    from scripts.mail_tls import apply_mail_certificate

    try:
        apply_mail_certificate(config, secrets, wait_seconds=120)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"Mail TLS: {exc}", file=sys.stderr)
    ensure_oidc_directory_live(config, secrets, wait_seconds=60, strict=True)


def reconcile_runtime(skip_pull: bool = False) -> None:
    config = load_config()
    mode = proxy_mode(config)
    ensure_docker_network("stalwart-net")
    if mode == "integrate":
        net = integrate_network_name(config)
        if net != DEFAULT_INTEGRATE_NETWORK:
            print(
                f"Warning: custom integrate network {net!r} is not yet supported in compose/integrate.yml; "
                f"using {DEFAULT_INTEGRATE_NETWORK}",
                file=sys.stderr,
            )
        ensure_docker_network(DEFAULT_INTEGRATE_NETWORK)
        stop_standalone_caddy()
    release_host_smtp()
    if not skip_pull:
        print("Pulling Stalwart stack images…")
        run_compose("pull")
    print("Starting Stalwart stack…")
    try:
        run_compose("up", "-d", "--wait", "--remove-orphans")
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            "Docker Compose failed while starting the stack. "
            "If you see a network warning about stalwart-net, run: "
            "docker compose -p stalwart-easy-deploy -f compose/docker-compose.yml down "
            "&& docker network rm stalwart-net then re-run apply.sh"
        ) from exc
    secrets = load_or_create_secrets(config)
    if repair_stack_networks(config):
        restart_stalwart_and_wait(config, secrets)
    protect_caddy_from_autoban(config, secrets)
    ensure_submission_listener(config, secrets)
    apply_kanidm_directory(config, secrets)
    pin_webui_bundle(config, secrets)
    apply_mail_fallback(config, secrets)
    from scripts.groupware import sync_groupware_locked
    from scripts.mail_tls import apply_mail_certificate

    sync_groupware_locked(config, secrets)
    apply_mail_certificate(config, secrets, wait_seconds=30)


def print_summary(config: dict, secrets: dict) -> None:
    apply_engine_identity_sidecar(config)
    stalwart = config["stalwart"]
    hostname = stalwart["hostname"]
    domain = stalwart["domain"]
    data_dir = stalwart["data_dir"]
    recovery_user = str(stalwart.get("recovery_admin_user") or "admin")
    print()
    print("=== Deployment summary ===")
    print(f"Stalwart admin:  https://{hostname}/admin")
    print(f"JMAP:            https://{hostname}")
    print(f"Mail domain:     {domain}")
    print(f"Data directory:  {data_dir}")
    if stalwart_https_upstream(config):
        print("Caddy upstream:  https://stalwart:443")
    else:
        print("Caddy upstream:  http://stalwart:8080 (Caddy terminates TLS)")
    print(f"Secrets file:    {SECRETS_PATH}")
    print(f"Recovery admin:  {recovery_user} (password: RECOVERY_ADMIN_PASSWORD in {SECRETS_PATH})")
    identity = config.get("identity") if isinstance(config.get("identity"), dict) else {}
    if str(identity.get("provider") or "").strip().lower() == "kanidm":
        if str(identity.get("auth_directory") or "oidc").strip().lower() == "ldap":
            print("Identity:        Kanidm LDAP (IMAP/SMTP/WebUI password bind)")
            print("                 Log in as the Kanidm username with a Kanidm *password*.")
        else:
            print("Identity:        Kanidm OIDC (Bulwark / portal SSO)")
            print("                 Webmail signs in through Kanidm (passkey or session).")
            print("                 IMAP/SMTP: create a Stalwart app password in the admin UI.")
            print("                 Mailboxes are created for people in mail-users, before they sign in.")
            print("                 Webmail sign-in is limited to that group.")
    print("Calendar:        Calendar")
    print("Address book:    Address Book")
    from scripts.groupware import contacts_sync_enabled

    if contacts_sync_enabled(config):
        print("                 Kanidm people are added within 5 minutes, and removed with the account.")
    if bulwark_enabled(config):
        print(f"Webmail:         https://{config['bulwark']['domain']}")
    if proxy_mode(config) == "integrate":
        print(f"Proxy mode:      integrate (Caddy fragment: {INTEGRATION_CADDY_FRAGMENT})")
        print("                 Run easydeploy-engine apply.sh to refresh the shared Caddy.")
    else:
        print("Proxy mode:      standalone (local stalwart_caddy on :443)")
    print()
    print("First boot:")
    print(f"  1. Point DNS A/AAAA for {hostname} at this server.")
    if bulwark_enabled(config):
        print(f"     Also point {config['bulwark']['domain']} here.")
    print("  2. apply.sh completes the Stalwart bootstrap (hostname, domain,")
    print("     console logs, no ACME — Caddy already terminates HTTPS).")
    print(f"  3. Open https://{hostname}/admin with the recovery admin above")
    print("     (or STALWART_ADMIN_PASSWORD in the secrets file if printed).")
    print("     In integrate mode also run engine apply.sh --skip-kits.")
    print("  4. Publish MX / SPF / DKIM / DMARC from the Stalwart WebUI DNS zone.")
    print("  5. Mail ports 25/465/587/993/4190 are bound on the host, not via Caddy.")
    print("     apply.sh copies Caddy's certificate onto those ports, and an")
    print("     hourly timer repeats the copy after Caddy renews it.")
    print()


def apply_configuration(
    *, skip_runtime: bool = False, skip_pull: bool = False, unlock_proxy: bool = False
) -> None:
    config = load_config()
    validate_config(config)
    validate_backup_config(DEPLOY_PATH)
    secrets = load_or_create_secrets(config)
    if unlock_proxy:
        render_runtime_artifacts(config, secrets)
        protect_caddy_from_autoban(config, secrets, clear_all_blocks=True)
        if proxy_mode(config) == "integrate":
            print(
                "Caddy fragment updated. Reload shared Caddy with: "
                "easydeploy-engine apply.sh --skip-kits"
            )
        return
    render_runtime_artifacts(config, secrets)
    if not skip_runtime:
        reconcile_runtime(skip_pull=skip_pull)
        from scripts.update import record_current_lock

        record_current_lock()
    if not edlog.is_quiet():
        print_summary(config, secrets)
    reconcile_backup_schedule(config)
    from scripts.groupware import reconcile_contacts_schedule
    from scripts.mail_tls import reconcile_mail_tls_schedule

    reconcile_contacts_schedule(config)
    reconcile_mail_tls_schedule()


def reconcile_backup_schedule(config: dict) -> None:
    """Reconcile the timer through backup.sh, which uses the emitted plan name."""
    del config  # The script reloads deploy.yaml and emits the dynamic plan.
    try:
        result = subprocess.run(
            ["bash", str(PROJECT_ROOT / "backup.sh"), "--schedule"],
            cwd=PROJECT_ROOT,
            check=True,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", "") or str(exc)
        print(f"Backup schedule: {detail.strip()}", file=sys.stderr)
        return
    message = result.stdout.strip() or "Automatic backup timer reconciled."
    if result.stderr.strip():
        print(result.stderr.strip(), file=sys.stderr)
    print(f"Backup schedule: {message}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Apply stalwart-easy-deploy configuration")
    parser.add_argument(
        "--skip-runtime",
        action="store_true",
        help="Render configs and secrets only; do not run docker compose",
    )
    parser.add_argument(
        "--skip-pull",
        action="store_true",
        help="Skip docker compose pull before up",
    )
    parser.add_argument(
        "--unlock-proxy",
        action="store_true",
        help="Unban Docker/Caddy IPs and allowlist 172.16.0.0/12; do not re-apply compose",
    )
    parser.add_argument(
        "--reload-identity",
        action="store_true",
        help="Reload the saved Kanidm directory after shared Caddy is up",
    )
    parser.add_argument(
        "--sync-mail-tls",
        action="store_true",
        help="Copy Caddy's certificate into Stalwart and reload mail TLS",
    )
    args = parser.parse_args()
    try:
        if args.reload_identity:
            reload_identity()
            return
        if args.sync_mail_tls:
            config = load_config()
            from scripts.mail_tls import apply_mail_certificate

            apply_mail_certificate(config, load_or_create_secrets(config))
            return
        apply_configuration(
            skip_runtime=args.skip_runtime,
            skip_pull=args.skip_pull,
            unlock_proxy=args.unlock_proxy,
        )
    except (FileNotFoundError, ValueError, RuntimeError, PermissionError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
