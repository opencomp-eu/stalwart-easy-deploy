"""Tests for scripts/apply.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from scripts.apply import (
    COMPOSE_PROJECT_NAME,
    STALWART_DEFAULT_IMAGE,
    STALWART_DEFAULT_TAG,
    _docker_time_to_epoch,
    address_is_docker_lan,
    apply_engine_identity_sidecar,
    apply_kanidm_directory,
    bootstrap_update_fields,
    build_ldap_directory,
    build_oidc_directory,
    bulwark_oauth_env_lines,
    pin_webui_bundle,
    webui_pin_changes,
    webui_url_is_incompatible,
    WEBUI_COMPAT_URL,
    WEBUI_FLOATING_LATEST,
    _directory_matches,
    derive_compose_files,
    compose_file_paths,
    embedded_dns_missing,
    ensure_oidc_directory_live,
    idp_hostname,
    render_idp_hosts_overlay,
    ensure_data_dirs,
    repair_stack_networks,
    stack_network_names,
    load_or_create_secrets,
    protect_caddy_from_autoban,
    dnsbl_ids_to_disable,
    reload_stalwart_security,
    security_ban_policy,
    SecurityReload,
    public_url,
    render_caddyfile,
    render_template,
    site_blocks,
    stalwart_https_upstream,
    validate_config,
    write_compose_env,
    _jmap_ok,
)


def _base_config(**overrides) -> dict:
    config = {
        "stalwart": {
            "hostname": "mail.test.example",
            "domain": "test.example",
            "image": "docker.io/stalwartlabs/stalwart",
            "tag": "v0.16.20",
            "data_dir": "/var/lib/stalwart",
        },
        "bulwark": {
            "enabled": True,
            "domain": "webmail.test.example",
            "image": "ghcr.io/bulwarkmail/webmail",
            "tag": "1.9.2",
            "data_dir": "/var/lib/bulwark",
            "app_name": "Webmail",
        },
        "ports": {
            "smtp": 25,
            "submission": 587,
            "submissions": 465,
            "imaps": 993,
            "sieve": 4190,
        },
        "proxy": {"type": "caddy", "mode": "standalone", "integrate": {"network": "easydeploy-net"}},
    }
    for key, value in overrides.items():
        if isinstance(value, dict) and key in config and isinstance(config[key], dict):
            config[key].update(value)
        else:
            config[key] = value
    return config


def test_validate_config_rejects_placeholder_hostname():
    with pytest.raises(ValueError, match="stalwart.hostname"):
        validate_config(
            _base_config(stalwart={"hostname": "mail.example.com", "domain": "real.example", "data_dir": "/x"})
        )


def test_validate_config_rejects_placeholder_domain():
    with pytest.raises(ValueError, match="stalwart.domain"):
        validate_config(
            _base_config(stalwart={"hostname": "mail.real.example", "domain": "example.com", "data_dir": "/x"})
        )


def test_validate_config_requires_webmail_domain():
    config = _base_config(bulwark={"enabled": True, "domain": "webmail.example.com", "data_dir": "/var/lib/bulwark"})
    with pytest.raises(ValueError, match="bulwark.domain"):
        validate_config(config)


def test_validate_config_allows_disabled_bulwark():
    validate_config(_base_config(bulwark={"enabled": False, "domain": "webmail.example.com", "data_dir": ""}))


def test_compose_project_name_is_unique():
    assert COMPOSE_PROJECT_NAME == "stalwart-easy-deploy"
    assert COMPOSE_PROJECT_NAME != "compose"


def test_public_url():
    assert public_url(_base_config()) == "https://mail.test.example"


def test_address_is_docker_lan():
    assert address_is_docker_lan("172.19.0.5") is True
    assert address_is_docker_lan("172.16.0.0/12") is True
    assert address_is_docker_lan("10.0.0.1") is True
    assert address_is_docker_lan("8.8.8.8") is False


def test_parse_jmap_ok():
    payload = _jmap_ok(
        {
            "methodResponses": [
                ["x:BlockedIp/query", {"ids": ["ban1"]}, "q"],
            ]
        },
        "q",
    )
    assert payload["ids"] == ["ban1"]


def test_bootstrap_update_fields():
    fields = bootstrap_update_fields(_base_config())
    assert fields["serverHostname"] == "mail.test.example"
    assert fields["defaultDomain"] == "test.example"
    assert fields["requestTlsCertificate"] is False
    assert fields["generateDkimKeys"] is True
    assert fields["tracer"]["@type"] == "Stdout"


def test_derive_compose_files_standalone():
    assert derive_compose_files(_base_config()) == ["docker-compose.yml", "bulwark.yml", "caddy.yml"]


def test_derive_compose_files_no_bulwark():
    assert derive_compose_files(_base_config(bulwark={"enabled": False})) == ["docker-compose.yml", "caddy.yml"]


def test_derive_compose_files_integrate():
    config = _base_config(proxy={"type": "caddy", "mode": "integrate", "integrate": {"network": "easydeploy-net"}})
    assert derive_compose_files(config) == [
        "docker-compose.yml",
        "bulwark.yml",
        "integrate.yml",
        "integrate-bulwark.yml",
    ]


def test_idp_hostname_strips_scheme_and_path():
    config = _base_config(
        identity={
            "provider": "kanidm",
            "oidc": {"issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui"},
        }
    )
    assert idp_hostname(config) == "idm.test.example"
    assert idp_hostname(_base_config()) == ""


def test_idp_hosts_overlay_pins_issuer_on_stalwart_only(tmp_path, monkeypatch):
    overlay = tmp_path / "network-fixups.yml"
    monkeypatch.setattr("scripts.apply.NETWORK_OVERLAY_PATH", overlay)
    config = _base_config(
        identity={
            "provider": "kanidm",
            "oidc": {"issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui"},
        }
    )
    render_idp_hosts_overlay(config)
    data = yaml.safe_load(overlay.read_text())
    assert data["services"]["stalwart"]["extra_hosts"] == ["idm.test.example:host-gateway"]
    assert "bulwark" not in data["services"]
    assert overlay in compose_file_paths(config)


def _isolate_oidc_activation(monkeypatch, tmp_path: Path) -> Path:
    """Keep directory tests off the real state file and the local Docker daemon."""
    state = tmp_path / "oidc-live.json"
    monkeypatch.setattr("scripts.apply.OIDC_STATE_PATH", state)
    monkeypatch.setattr("scripts.apply._inspect_container", lambda _name: None)
    return state


OIDC_SECRETS = {"KANIDM_OIDC_DIRECTORY_ID": "oidc-1", "KANIDM_DIRECTORY_ID": "oidc-1"}


def _oidc_config() -> dict:
    return _base_config(
        identity={
            "provider": "kanidm",
            "oidc": {"issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui"},
        }
    )


class FakeStalwart:
    """Container state seen by ensure_oidc_directory_live."""

    def __init__(self, monkeypatch, tmp_path: Path, *, reachable=True, reload_ok=False):
        self.state_path = tmp_path / "oidc-live.json"
        self.started = "2026-10-05T21:00:00.123456789Z"
        self.reachable = reachable
        self.reload_ok = reload_ok
        self.build_error = ""
        self.restart_error = ""
        self.calls: list[str] = []
        self.wait_file: list[str] = []
        monkeypatch.setattr("scripts.apply.OIDC_STATE_PATH", self.state_path)
        monkeypatch.setattr("scripts.apply._inspect_container", lambda _name: {"State": {}})
        monkeypatch.setattr("scripts.apply.stalwart_started_at", lambda: self.started)
        monkeypatch.setattr("scripts.apply.stalwart_fetch", self._fetch)
        monkeypatch.setattr("scripts.apply.time.sleep", lambda _seconds: None)
        monkeypatch.setattr("scripts.apply.reload_stalwart_security", self._reload)
        monkeypatch.setattr("scripts.apply.restart_stalwart_and_wait", self._restart)
        monkeypatch.setattr("scripts.apply.stalwart_directory_error", self._directory_error)
        monkeypatch.setattr("scripts.apply.set_startup_idp_wait", self.wait_file.append)

    def _fetch(self, url):
        self.calls.append(f"fetch {url}")
        return (True, "") if self.reachable else (False, "Failed to connect to idm.test.example")

    def _reload(self, *_args, **_kwargs):
        self.calls.append("reload")
        return self.reload_ok

    def _restart(self, *_args, **_kwargs):
        self.calls.append("restart")
        self.started = "2026-10-05T21:05:00.5Z"
        self.build_error = self.restart_error
        return True

    def _directory_error(self, started_at):
        self.calls.append(f"logs {started_at}")
        return self.build_error

    def record(self, directory_id="oidc-1", started_at=None):
        self.state_path.write_text(
            json.dumps({"directory_id": directory_id, "started_at": started_at or self.started})
        )


def test_kit_apply_warns_when_discovery_is_unreachable(tmp_path, monkeypatch, capsys):
    fake = FakeStalwart(monkeypatch, tmp_path, reachable=False)
    assert not ensure_oidc_directory_live(
        _oidc_config(), dict(OIDC_SECRETS), wait_seconds=0, strict=False
    )
    err = capsys.readouterr().err
    assert "unreachable from the stalwart container" in err
    assert "Failed to connect" in err
    assert "reload" not in fake.calls and "restart" not in fake.calls
    assert fake.wait_file == []


def test_reload_identity_restarts_once_when_discovery_is_unreachable(tmp_path, monkeypatch):
    fake = FakeStalwart(monkeypatch, tmp_path, reachable=False)
    with pytest.raises(RuntimeError, match="could not load the Kanidm OIDC directory"):
        ensure_oidc_directory_live(_oidc_config(), dict(OIDC_SECRETS), wait_seconds=0, strict=True)
    assert fake.calls.count("restart") == 1
    assert fake.wait_file[0].endswith("/.well-known/openid-configuration")


def test_reload_identity_recovers_when_discovery_works_after_restart(tmp_path, monkeypatch):
    fake = FakeStalwart(monkeypatch, tmp_path, reachable=False)

    def fetch(_url):
        fake.calls.append("fetch")
        if fake.calls.count("restart"):
            fake.reachable = True
        return (fake.reachable, "") if fake.reachable else (False, "tlsv1 alert internal error")

    fake._fetch = fetch
    monkeypatch.setattr("scripts.apply.stalwart_fetch", fetch)
    assert ensure_oidc_directory_live(_oidc_config(), dict(OIDC_SECRETS), wait_seconds=0, strict=True)
    assert "restart" in fake.calls
    assert json.loads(fake.state_path.read_text())["directory_id"] == "oidc-1"


def test_reload_identity_installs_mail_certificate_before_directory(tmp_path, monkeypatch):
    import scripts.apply as kit_apply
    import scripts.mail_tls as mail_tls

    secrets_path = tmp_path / "secrets.yaml"
    secrets_path.write_text("RECOVERY_ADMIN_PASSWORD: x\n")
    order = []
    monkeypatch.setattr(kit_apply, "SECRETS_PATH", secrets_path)
    monkeypatch.setattr(kit_apply, "_inspect_container", lambda name: {"Name": name})
    monkeypatch.setattr(kit_apply, "load_config", lambda: {"stalwart": {"hostname": "mail.acme.test"}})
    monkeypatch.setattr(kit_apply, "load_or_create_secrets", lambda config: {})
    monkeypatch.setattr(
        mail_tls, "apply_mail_certificate",
        lambda config, secrets, wait_seconds=0: order.append(("tls", wait_seconds)),
    )
    monkeypatch.setattr(
        kit_apply, "ensure_oidc_directory_live",
        lambda config, secrets, wait_seconds=0, strict=False: order.append(("oidc", strict)),
    )
    kit_apply.reload_identity()
    assert order == [("tls", 120), ("oidc", True)]


def test_verified_directory_for_this_container_is_left_alone(tmp_path, monkeypatch):
    fake = FakeStalwart(monkeypatch, tmp_path)
    fake.record()
    assert ensure_oidc_directory_live(_oidc_config(), dict(OIDC_SECRETS), wait_seconds=0, strict=True)
    assert "reload" not in fake.calls and "restart" not in fake.calls
    assert fake.wait_file == ["https://idm.test.example/oauth2/openid/stalwart-webui/.well-known/openid-configuration"]


def test_restarted_container_with_clean_startup_is_trusted(tmp_path, monkeypatch):
    fake = FakeStalwart(monkeypatch, tmp_path)
    fake.record(started_at="2026-10-04T08:00:00Z")
    assert ensure_oidc_directory_live(_oidc_config(), dict(OIDC_SECRETS), wait_seconds=0, strict=True)
    assert "reload" not in fake.calls and "restart" not in fake.calls
    assert json.loads(fake.state_path.read_text())["started_at"] == fake.started


def test_startup_build_error_triggers_reload(tmp_path, monkeypatch):
    fake = FakeStalwart(monkeypatch, tmp_path, reload_ok=True)
    fake.record(started_at="2026-10-04T08:00:00Z")
    fake.build_error = "Discovery fetch failed: error sending request"
    assert ensure_oidc_directory_live(_oidc_config(), dict(OIDC_SECRETS), wait_seconds=0, strict=True)
    assert "reload" in fake.calls and "restart" not in fake.calls


def test_refused_reload_falls_back_to_restart(tmp_path, monkeypatch):
    fake = FakeStalwart(monkeypatch, tmp_path, reload_ok=False)
    assert ensure_oidc_directory_live(_oidc_config(), dict(OIDC_SECRETS), wait_seconds=0, strict=True)
    assert fake.calls.index("reload") < fake.calls.index("restart")
    saved = json.loads(fake.state_path.read_text())
    assert saved == {"directory_id": "oidc-1", "started_at": "2026-10-05T21:05:00.5Z"}


def test_restart_that_still_fails_discovery_raises(tmp_path, monkeypatch):
    fake = FakeStalwart(monkeypatch, tmp_path, reload_ok=False)
    fake.restart_error = "Discovery fetch failed: error sending request"
    with pytest.raises(RuntimeError, match="Discovery fetch failed"):
        ensure_oidc_directory_live(_oidc_config(), dict(OIDC_SECRETS), wait_seconds=0, strict=True)
    assert not fake.state_path.exists()


def test_ldap_selection_clears_oidc_state_and_startup_wait(tmp_path, monkeypatch):
    fake = FakeStalwart(monkeypatch, tmp_path)
    fake.record()
    secrets = {"KANIDM_OIDC_DIRECTORY_ID": "oidc-1", "KANIDM_DIRECTORY_ID": "ldap-1"}
    assert ensure_oidc_directory_live(_oidc_config(), secrets, wait_seconds=0, strict=True)
    assert not fake.state_path.exists()
    assert fake.wait_file == [""]
    assert fake.calls == []


def test_docker_time_to_epoch_drops_nanoseconds():
    assert _docker_time_to_epoch("2026-10-05T21:00:00.123456789Z") == 1791234000
    assert _docker_time_to_epoch("") == 0


def test_compose_waits_for_idp_before_starting_stalwart():
    compose = yaml.safe_load((Path(__file__).resolve().parent.parent / "compose" / "docker-compose.yml").read_text())
    service = compose["services"]["stalwart"]
    script = service["entrypoint"][2]
    assert "/etc/stalwart/easydeploy-idp-wait" in script
    assert "date +%s) + 180" in script
    assert 'exec /usr/local/bin/stalwart "$$@"' in script
    assert service["command"] == ["--config", "/etc/stalwart/config.json"]


def test_stack_networks_include_proxy_in_integrate_mode():
    standalone = _base_config()
    assert stack_network_names(standalone) == ["stalwart-net"]
    integrate = _base_config(proxy={"type": "caddy", "mode": "integrate"})
    assert stack_network_names(integrate) == ["stalwart-net", "easydeploy-net"]


def test_embedded_dns_missing_detects_host_stub():
    host_stub = "nameserver 127.0.0.53\noptions edns0 trust-ad\n"
    docker_dns = "nameserver 127.0.0.11\noptions edns0 trust-ad ndots:0\n"
    assert embedded_dns_missing(host_stub) is True
    assert embedded_dns_missing(docker_dns) is False
    assert embedded_dns_missing("") is False


def test_repair_stack_networks_attaches_missing_proxy_network(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "inspect"] and cmd[2] == "stalwart":
            payload = [
                {
                    "HostConfig": {
                        "NetworkMode": "none",
                        "PortBindings": {"25/tcp": [{"HostIp": "", "HostPort": "25"}]},
                    },
                    "NetworkSettings": {"Networks": {}},
                }
            ]
            return type("R", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()
        if cmd[:2] == ["docker", "inspect"] and cmd[2] == "bulwark":
            payload = [
                {
                    "HostConfig": {"NetworkMode": "stalwart-net"},
                    "NetworkSettings": {
                        "Networks": {"stalwart-net": {}, "easydeploy-net": {}}
                    },
                }
            ]
            return type("R", (), {"returncode": 0, "stdout": json.dumps(payload), "stderr": ""})()
        if cmd[:3] == ["docker", "network", "connect"]:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if cmd[:2] == ["docker", "exec"]:
            return type(
                "R",
                (),
                {"returncode": 0, "stdout": "nameserver 127.0.0.53\n", "stderr": ""},
            )()
        raise AssertionError(cmd)

    monkeypatch.setattr("scripts.apply.subprocess.run", fake_run)
    config = _base_config(
        proxy={"type": "caddy", "mode": "integrate"},
        bulwark={"enabled": True, "domain": "webmail.test.example", "data_dir": "/var/lib/bulwark"},
    )
    assert repair_stack_networks(config) is True
    connects = [cmd for cmd in calls if cmd[:3] == ["docker", "network", "connect"]]
    assert ["docker", "network", "connect", "stalwart-net", "stalwart"] in connects
    assert ["docker", "network", "connect", "easydeploy-net", "stalwart"] in connects
    assert not any(cmd[4] == "bulwark" for cmd in connects)


def test_derive_compose_files_integrate_without_bulwark():
    config = _base_config(
        bulwark={"enabled": False},
        proxy={"type": "caddy", "mode": "integrate"},
    )
    assert derive_compose_files(config) == ["docker-compose.yml", "integrate.yml"]


def test_site_blocks_include_both_hosts():
    text = site_blocks(_base_config())
    assert "mail.test.example" in text
    assert "reverse_proxy stalwart:8080" in text
    assert "proxy_protocol" not in text
    assert "webmail.test.example" in text
    assert "reverse_proxy bulwark:3000" in text
    assert "Access-Control-Allow-Origin https://webmail.test.example" in text
    assert "Access-Control-Allow-Credentials true" in text
    assert "defer" in text
    assert "Access-Control-Expose-Headers *" not in text
    assert "header_down Access-Control-Allow-Origin " not in text
    assert "@scan_ban" in text
    assert "handle @scan_ban" in text
    assert "handle_errors" not in text
    assert "https://stalwart:443" not in text
    assert "frame-src" not in text


def test_site_blocks_allow_idp_in_bulwark_frame_src():
    config = _base_config(
        identity={
            "provider": "kanidm",
            "oidc": {"issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui"},
        }
    )
    text = site_blocks(config)
    assert (
        'header_down Content-Security-Policy "frame-src \'self\' blob:" '
        '"frame-src \'self\' blob: https://idm.test.example"'
    ) in text
    assert "mail.test.example" in text


def test_site_blocks_stay_on_http_after_wizard(tmp_path):
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "config.json").write_text("{}")
    config = _base_config(stalwart={"data_dir": str(tmp_path)})
    assert stalwart_https_upstream(config) is False
    text = site_blocks(config)
    assert "reverse_proxy stalwart:8080" in text
    assert "handle_errors" not in text
    assert "https://stalwart:443" not in text


def test_caddy_upstream_override_https():
    config = _base_config(stalwart={"caddy_upstream": "https"})
    assert stalwart_https_upstream(config) is True
    text = site_blocks(config)
    assert "https://stalwart:443" in text
    assert "stalwart:8080" not in text
    assert "handle_errors" not in text


def test_caddy_upstream_override_http(tmp_path):
    etc = tmp_path / "etc"
    etc.mkdir()
    (etc / "config.json").write_text("{}")
    config = _base_config(stalwart={"data_dir": str(tmp_path), "caddy_upstream": "http"})
    assert stalwart_https_upstream(config) is False
    text = site_blocks(config)
    assert "reverse_proxy stalwart:8080" in text
    assert "handle_errors" not in text
    assert "https://stalwart:443" not in text


def test_site_blocks_omit_bulwark_when_disabled():
    text = site_blocks(_base_config(bulwark={"enabled": False, "domain": "webmail.test.example"}))
    assert "mail.test.example" in text
    assert "webmail.test.example" not in text
    assert "bulwark:3000" not in text


def test_validate_config_rejects_shared_hostname():
    config = _base_config(bulwark={"enabled": True, "domain": "mail.test.example", "data_dir": "/var/lib/bulwark"})
    with pytest.raises(ValueError, match="must differ from stalwart.hostname"):
        validate_config(config)


def test_render_integration_fragment(tmp_path, monkeypatch):
    from scripts.apply import render_integration_fragment

    monkeypatch.setattr("scripts.apply.INTEGRATION_DIR", tmp_path)
    monkeypatch.setattr("scripts.apply.INTEGRATION_CADDY_FRAGMENT", tmp_path / "caddy.caddy")
    render_integration_fragment(_base_config())
    text = (tmp_path / "caddy.caddy").read_text()
    assert "mail.test.example" in text
    assert "webmail.test.example" in text


def test_render_caddyfile(tmp_path, monkeypatch):
    caddy_dir = tmp_path / "caddy"
    caddy_dir.mkdir()
    template = caddy_dir / "Caddyfile.template"
    template.write_text("{{SITE_BLOCKS}}\n")
    caddyfile = caddy_dir / "Caddyfile"
    monkeypatch.setattr("scripts.apply.CADDY_TEMPLATE", template)
    monkeypatch.setattr("scripts.apply.CADDYFILE", caddyfile)

    render_caddyfile(_base_config())
    text = caddyfile.read_text()
    assert "mail.test.example" in text
    assert "reverse_proxy stalwart:8080" in text


def test_render_template_missing_placeholder():
    with pytest.raises(ValueError, match="Unresolved"):
        render_template("{{A}}", {})


def test_load_or_create_secrets_preserves_existing(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    secrets_path = state / "secrets.yaml"
    secrets_path.write_text(yaml.safe_dump({"RECOVERY_ADMIN_PASSWORD": "keep-me"}))
    monkeypatch.setattr("scripts.apply.STATE_DIR", state)
    monkeypatch.setattr("scripts.apply.SECRETS_PATH", secrets_path)

    data = load_or_create_secrets()
    assert data["RECOVERY_ADMIN_PASSWORD"] == "keep-me"
    assert data["BULWARK_SESSION_SECRET"]


def test_load_or_create_secrets_uses_operator_password(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    secrets_path = state / "secrets.yaml"
    monkeypatch.setattr("scripts.apply.STATE_DIR", state)
    monkeypatch.setattr("scripts.apply.SECRETS_PATH", secrets_path)

    data = load_or_create_secrets(_base_config(stalwart={"recovery_admin_password": "from-wizard"}))
    assert data["RECOVERY_ADMIN_PASSWORD"] == "from-wizard"


def test_write_compose_env(tmp_path, monkeypatch):
    env_path = tmp_path / "compose.env"
    monkeypatch.setattr("scripts.apply.COMPOSE_ENV_PATH", env_path)
    monkeypatch.setattr("scripts.apply.CADDYFILE", tmp_path / "Caddyfile")
    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", tmp_path / "missing-identity.yaml")
    secrets = {"RECOVERY_ADMIN_PASSWORD": "pw", "BULWARK_SESSION_SECRET": "sess"}
    write_compose_env(_base_config(), secrets)
    text = env_path.read_text()
    assert "STALWART_IMAGE=docker.io/stalwartlabs/stalwart:v0.16.20" in text
    assert "STALWART_PUBLIC_URL=https://mail.test.example" in text
    assert "STALWART_RECOVERY_ADMIN=admin:pw" in text
    assert "JMAP_SERVER_URL=https://mail.test.example" in text
    assert "BULWARK_SESSION_SECRET=sess" in text
    assert "SMTP_PORT=25" in text
    assert "OAUTH_ENABLED=" not in text



def test_write_compose_env_defaults_to_agpl_image(tmp_path, monkeypatch, capsys):
    env_path = tmp_path / "compose.env"
    monkeypatch.setattr("scripts.apply.COMPOSE_ENV_PATH", env_path)
    monkeypatch.setattr("scripts.apply.CADDYFILE", tmp_path / "Caddyfile")
    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", tmp_path / "missing-identity.yaml")
    config = _base_config()
    config["stalwart"].pop("image")
    config["stalwart"].pop("tag")
    write_compose_env(config, {"RECOVERY_ADMIN_PASSWORD": "pw", "BULWARK_SESSION_SECRET": "sess"})
    text = env_path.read_text()
    assert f"STALWART_IMAGE={STALWART_DEFAULT_IMAGE}:{STALWART_DEFAULT_TAG}" in text
    assert STALWART_DEFAULT_IMAGE == "ghcr.io/opencomp-eu/stalwart"
    assert STALWART_DEFAULT_TAG.endswith("-agpl")
    assert "enterprise code" not in capsys.readouterr().out


def test_write_compose_env_warns_on_upstream_image(tmp_path, monkeypatch, capsys):
    env_path = tmp_path / "compose.env"
    monkeypatch.setattr("scripts.apply.COMPOSE_ENV_PATH", env_path)
    monkeypatch.setattr("scripts.apply.CADDYFILE", tmp_path / "Caddyfile")
    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", tmp_path / "missing-identity.yaml")
    write_compose_env(_base_config(), {"RECOVERY_ADMIN_PASSWORD": "pw", "BULWARK_SESSION_SECRET": "sess"})
    assert "enterprise code" in capsys.readouterr().out


def test_stalwart_image_defaults_agree():
    from scripts import config_edit

    example = yaml.safe_load((Path(__file__).resolve().parent.parent / "deploy.yaml.example").read_text())
    assert example["stalwart"]["image"] == STALWART_DEFAULT_IMAGE
    assert example["stalwart"]["tag"] == STALWART_DEFAULT_TAG
    assert config_edit.STALWART_DEFAULT_IMAGE == STALWART_DEFAULT_IMAGE
    assert config_edit.STALWART_DEFAULT_TAG == STALWART_DEFAULT_TAG

def test_bulwark_oauth_env_lines_from_sidecar(tmp_path, monkeypatch):
    sidecar = tmp_path / "identity-provider.yaml"
    sidecar.write_text(
        yaml.safe_dump(
            {
                "provider": "kanidm",
                "oidc": {
                    "issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui",
                    "client_id": "stalwart-webui",
                },
            }
        )
    )
    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", sidecar)
    lines = bulwark_oauth_env_lines(_base_config())
    assert "OAUTH_ENABLED=true" in lines
    assert "OAUTH_ONLY=true" in lines
    assert "AUTO_SSO_ENABLED=true" in lines
    assert "OAUTH_CLIENT_ID=stalwart-webui" in lines
    assert "OAUTH_ISSUER_URL=https://idm.test.example/oauth2/openid/stalwart-webui" in lines


def test_webui_pin_changes_only_floating_or_v2_bundles():
    assert webui_url_is_incompatible(WEBUI_FLOATING_LATEST)
    assert webui_url_is_incompatible(
        "https://github.com/stalwartlabs/webui/releases/download/v2.0.5/webui.zip"
    )
    assert not webui_url_is_incompatible(WEBUI_COMPAT_URL)
    assert not webui_url_is_incompatible("https://example.com/custom-webui.zip")
    changes = webui_pin_changes(
        [
            {"id": "app-1", "resourceUrl": WEBUI_FLOATING_LATEST},
            {"id": "app-2", "resourceUrl": WEBUI_COMPAT_URL},
            {"resourceUrl": WEBUI_FLOATING_LATEST},
        ]
    )
    assert changes == {"app-1": {"resourceUrl": WEBUI_COMPAT_URL}}


def test_pin_webui_bundle_updates_and_unpacks(monkeypatch):
    calls: list[str] = []

    def fake_list(_config, _secrets, type_name):
        assert type_name == "Application"
        return [{"id": "app-1", "resourceUrl": WEBUI_FLOATING_LATEST}]

    def fake_jmap(_config, _secrets, method_calls, **_kwargs):
        method, payload, cid = method_calls[0]
        calls.append(method)
        if method == "x:Application/set":
            assert payload["update"]["app-1"]["resourceUrl"] == WEBUI_COMPAT_URL
            return {"methodResponses": [[method, {"updated": {"app-1": None}}, cid]]}
        return {"methodResponses": [[method, {"created": {"reload-UpdateApps": {"id": "a"}}}, cid]]}

    monkeypatch.setattr("scripts.apply._jmap_list", fake_list)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    pin_webui_bundle({}, {})
    assert calls == ["x:Application/set", "x:Action/set"]


def test_pin_webui_bundle_skips_a_compatible_url(monkeypatch):
    def fake_list(_config, _secrets, type_name):
        return [{"id": "app-1", "resourceUrl": WEBUI_COMPAT_URL}]

    def fake_jmap(*_args, **_kwargs):
        raise AssertionError("compatible WebUI must not be rewritten")

    monkeypatch.setattr("scripts.apply._jmap_list", fake_list)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    pin_webui_bundle({}, {})


def test_ensure_data_dirs_creates_bulwark_layout(tmp_path):
    config = _base_config(
        stalwart={"data_dir": str(tmp_path / "stalwart")},
        bulwark={
            "enabled": True,
            "domain": "webmail.test.example",
            "data_dir": str(tmp_path / "bulwark"),
        },
    )
    ensure_data_dirs(config)
    assert (tmp_path / "stalwart" / "etc").is_dir()
    assert (tmp_path / "stalwart" / "data").is_dir()
    for name in ("settings", "admin", "admin-state", "telemetry"):
        assert (tmp_path / "bulwark" / name).is_dir()


def test_protect_caddy_unbans_docker_lan_and_enables_forwarded(monkeypatch):
    inspect = type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
    calls: list[list] = []

    def fake_run(cmd, **_kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            fmt = " ".join(cmd)
            if "Networks" in fmt:
                return type("R", (), {"returncode": 0, "stdout": "easydeploy-net\n", "stderr": ""})()
            return inspect
        if cmd[:3] == ["docker", "network", "inspect"]:
            return type("R", (), {"returncode": 0, "stdout": "172.19.0.0/16\n", "stderr": ""})()
        raise AssertionError(cmd)

    def fake_jmap(_config, _secrets, method_calls):
        calls.append(method_calls)
        method = method_calls[0][0]
        cid = method_calls[0][2]
        if method == "x:BlockedIp/query":
            return {"methodResponses": [[method, {"ids": ["ban1", "ban2"]}, cid]]}
        if method == "x:BlockedIp/get":
            return {
                "methodResponses": [
                    [
                        method,
                        {
                            "list": [
                                {"id": "ban1", "address": "172.19.0.5"},
                                {"id": "ban2", "address": "8.8.8.8"},
                            ]
                        },
                        cid,
                    ]
                ]
            }
        if method == "x:BlockedIp/set":
            return {"methodResponses": [[method, {"destroyed": ["ban1"]}, cid]]}
        if method == "x:AllowedIp/query":
            return {"methodResponses": [[method, {"ids": []}, cid]]}
        if method == "x:AllowedIp/get":
            return {"methodResponses": [[method, {"list": []}, cid]]}
        if method == "x:AllowedIp/set":
            return {"methodResponses": [[method, {"created": method_calls[0][1]["create"]}, cid]]}
        if method == "x:Http/set":
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Security/set":
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Action/set":
            key = next(iter(method_calls[0][1]["create"]))
            return {
                "methodResponses": [
                    [method, {"created": {key: {"id": f"action-{key}"}}}, cid]
                ]
            }
        raise AssertionError(method)

    monkeypatch.setattr("scripts.apply.subprocess.run", fake_run)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)

    protect_caddy_from_autoban(_base_config(), {"RECOVERY_ADMIN_PASSWORD": "pw"})
    destroy = next(c[0][1] for c in calls if c[0][0] == "x:BlockedIp/set")
    assert destroy["destroy"] == ["ban1"]
    create = next(c[0][1] for c in calls if c[0][0] == "x:AllowedIp/set")
    created_addrs = {body["address"] for body in create["create"].values()}
    assert "172.16.0.0/12" in created_addrs
    assert "172.19.0.0/16" in created_addrs
    http_update = next(c[0][1] for c in calls if c[0][0] == "x:Http/set")
    assert http_update["update"]["singleton"]["useXForwarded"] is True
    security = next(c[0][1] for c in calls if c[0][0] == "x:Security/set")
    assert security["update"]["singleton"] == security_ban_policy()
    assert security["update"]["singleton"]["authBanPeriod"] == 3_600_000
    actions = [
        next(iter(c[0][1]["create"].values()))["@type"]
        for c in calls
        if c[0][0] == "x:Action/set"
    ]
    assert actions == ["ReloadSettings", "ReloadBlockedIps"]


def test_protect_caddy_completes_bootstrap(tmp_path, monkeypatch):
    secrets_path = tmp_path / "secrets.yaml"
    list_calls = {"n": 0}

    def fake_run(cmd, **_kwargs):
        if cmd[:2] == ["docker", "inspect"] or cmd[:2] == ["docker", "restart"]:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if cmd[:3] == ["docker", "network", "inspect"]:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        raise AssertionError(cmd)

    def fake_list(_config, _secrets, type_name):
        list_calls["n"] += 1
        if list_calls["n"] == 1:
            raise RuntimeError(
                "The server is in bootstrap mode. Only the 'Bootstrap' object type "
                "can be accessed until the bootstrap process is complete."
            )
        if type_name == "BlockedIp":
            return [{"id": "ban1", "address": "172.19.0.5"}]
        return []

    def fake_jmap(_config, _secrets, method_calls, **_kwargs):
        method = method_calls[0][0]
        cid = method_calls[0][2]
        if method == "x:Bootstrap/set":
            body = method_calls[0][1]["update"]["singleton"]
            assert body["serverHostname"] == "mail.test.example"
            assert body["requestTlsCertificate"] is False
            return {
                "methodResponses": [
                    [
                        method,
                        {
                            "updated": {
                                "singleton": {
                                    "username": "admin@test.example",
                                    "secret": "genpw",
                                }
                            }
                        },
                        cid,
                    ]
                ]
            }
        if method == "x:BlockedIp/set":
            return {"methodResponses": [[method, {"destroyed": ["ban1"]}, cid]]}
        if method == "x:AllowedIp/set":
            return {"methodResponses": [[method, {"created": {"docker-lan": {"id": "a1"}}}, cid]]}
        if method == "x:Http/set":
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Security/set":
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Action/set":
            key = next(iter(method_calls[0][1]["create"]))
            return {
                "methodResponses": [
                    [method, {"created": {key: {"id": f"action-{key}"}}}, cid]
                ]
            }
        raise AssertionError(method)

    monkeypatch.setattr("scripts.apply.subprocess.run", fake_run)
    monkeypatch.setattr("scripts.apply._jmap_list", fake_list)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    monkeypatch.setattr("scripts.apply.time.sleep", lambda *_a, **_k: None)
    monkeypatch.setattr("scripts.apply.SECRETS_PATH", secrets_path)

    protect_caddy_from_autoban(_base_config(), {"RECOVERY_ADMIN_PASSWORD": "pw"})
    saved = yaml.safe_load(secrets_path.read_text())
    assert saved["STALWART_ADMIN_PASSWORD"] == "genpw"
    assert saved["STALWART_ADMIN_USER"] == "admin@test.example"


def test_unlock_proxy_clears_public_blocked_ips(monkeypatch):
    calls: list[list] = []

    def fake_run(cmd, **_kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if cmd[:3] == ["docker", "network", "inspect"]:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        raise AssertionError(cmd)

    def fake_jmap(_config, _secrets, method_calls):
        calls.append(method_calls)
        method = method_calls[0][0]
        cid = method_calls[0][2]
        if method == "x:BlockedIp/query":
            return {"methodResponses": [[method, {"ids": ["ban1", "ban2"]}, cid]]}
        if method == "x:BlockedIp/get":
            return {
                "methodResponses": [
                    [
                        method,
                        {
                            "list": [
                                {"id": "ban1", "address": "172.19.0.5"},
                                {"id": "ban2", "address": "93.34.238.40"},
                            ]
                        },
                        cid,
                    ]
                ]
            }
        if method == "x:BlockedIp/set":
            return {"methodResponses": [[method, {"destroyed": method_calls[0][1]["destroy"]}, cid]]}
        if method == "x:AllowedIp/query":
            return {"methodResponses": [[method, {"ids": []}, cid]]}
        if method == "x:AllowedIp/get":
            return {"methodResponses": [[method, {"list": []}, cid]]}
        if method == "x:AllowedIp/set":
            return {"methodResponses": [[method, {"created": method_calls[0][1]["create"]}, cid]]}
        if method in {"x:Http/set", "x:Security/set"}:
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Action/set":
            key = next(iter(method_calls[0][1]["create"]))
            return {
                "methodResponses": [
                    [method, {"created": {key: {"id": f"action-{key}"}}}, cid]
                ]
            }
        raise AssertionError(method)

    monkeypatch.setattr("scripts.apply.subprocess.run", fake_run)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)

    protect_caddy_from_autoban(
        _base_config(), {"RECOVERY_ADMIN_PASSWORD": "pw"}, clear_all_blocks=True
    )
    destroy = next(c[0][1] for c in calls if c[0][0] == "x:BlockedIp/set")
    assert destroy["destroy"] == ["ban1", "ban2"]


def test_reload_still_flushes_blocklist_when_settings_fail(monkeypatch):
    actions: list[str] = []
    restarts: list[str] = []

    def fake_jmap(_config, _secrets, method_calls):
        method = method_calls[0][0]
        cid = method_calls[0][2]
        action = next(iter(method_calls[0][1]["create"].values()))["@type"]
        actions.append(action)
        if action == "ReloadSettings":
            return {
                "methodResponses": [
                    [
                        method,
                        {
                            "notCreated": {
                                "reload-ReloadSettings": {
                                    "type": "validationFailed",
                                    "description": "Invalid variable or constant 'bit_and'",
                                    "objectId": {"object": "Queue"},
                                }
                            }
                        },
                        cid,
                    ]
                ]
            }
        return {"methodResponses": [[method, {"created": {"reload": {"id": "1"}}}, cid]]}

    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    result = reload_stalwart_security(_base_config(), {"RECOVERY_ADMIN_PASSWORD": "pw"})
    assert result == SecurityReload(settings_ok=False, blocked_ok=True)
    assert actions == ["ReloadSettings", "ReloadBlockedIps"]

    monkeypatch.setattr(
        "scripts.apply.restart_stalwart_and_wait", lambda *_a, **_k: restarts.append("restart") or True
    )
    calls = {"blocked": 0}

    def count_blocked(config, secrets, *, warn=True):
        del config, secrets, warn
        calls["blocked"] += 1
        return True

    monkeypatch.setattr("scripts.apply.reload_blocked_ips", count_blocked)
    monkeypatch.setattr(
        "scripts.apply.reload_stalwart_security",
        lambda *_a, **_k: SecurityReload(settings_ok=False, blocked_ok=False),
    )

    def fake_run(cmd, **_kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        if cmd[:3] == ["docker", "network", "inspect"]:
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()
        raise AssertionError(cmd)

    def empty_jmap(_config, _secrets, method_calls):
        method = method_calls[0][0]
        cid = method_calls[0][2]
        if method.endswith("/query"):
            return {"methodResponses": [[method, {"ids": []}, cid]]}
        if method.endswith("/get"):
            return {"methodResponses": [[method, {"list": []}, cid]]}
        if method.endswith("/set"):
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        raise AssertionError(method)

    monkeypatch.setattr("scripts.apply.subprocess.run", fake_run)
    monkeypatch.setattr("scripts.apply._jmap", empty_jmap)
    protect_caddy_from_autoban(_base_config(), {"RECOVERY_ADMIN_PASSWORD": "pw"})
    assert restarts == ["restart"]
    assert calls["blocked"] == 1


def test_dnsbl_repair_disables_bit_and_then_reloads(monkeypatch):
    calls: list[str] = []

    def fake_list(_config, _secrets, type_name):
        assert type_name == "SpamDnsblServer"
        return [
            {
                "id": "bl1",
                "name": "STWT_SPAMHAUS",
                "enable": True,
                "tag": "if(bit_and(octets[3], 4) != 0, 'listed', false)",
            },
            {"id": "bl2", "name": "STWT_OK", "enable": True, "tag": "octets[3] == 2"},
        ]

    def fake_jmap(_config, _secrets, method_calls):
        method = method_calls[0][0]
        cid = method_calls[0][2]
        calls.append(method)
        if method == "x:SpamDnsblServer/set":
            assert method_calls[0][1]["update"] == {"bl1": {"enable": False}}
            return {"methodResponses": [[method, {"updated": {"bl1": None}}, cid]]}
        action = next(iter(method_calls[0][1]["create"].values()))["@type"]
        calls.append(action)
        if action == "ReloadSettings" and calls.count("ReloadSettings") == 1:
            return {
                "methodResponses": [
                    [
                        method,
                        {
                            "notCreated": {
                                "reload-ReloadSettings": {
                                    "type": "validationFailed",
                                    "description": (
                                        "Error parsing 'if' expression in condition #3: "
                                        "Invalid variable or constant 'bit_and'"
                                    ),
                                    "objectId": {"object": "SpamDnsblServer"},
                                }
                            }
                        },
                        cid,
                    ]
                ]
            }
        return {"methodResponses": [[method, {"created": {"reload": {"id": "1"}}}, cid]]}

    monkeypatch.setattr("scripts.apply._jmap_list", fake_list)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    result = reload_stalwart_security(_base_config(), {"RECOVERY_ADMIN_PASSWORD": "pw"})
    assert result.settings_ok is True
    assert result.blocked_ok is True
    assert calls.count("ReloadSettings") == 2


def test_dnsbl_ids_follow_named_id_or_every_server():
    servers = [
        {"id": "a", "enable": True, "tag": "bit_and(octets[3], 4)"},
        {"id": "b", "enable": True, "tag": "true"},
        {"id": "c", "enable": False, "tag": "bit_and(octets[3], 1)"},
    ]
    assert dnsbl_ids_to_disable(servers, "object SpamDnsblServer") == ["a"]
    named = "{'object': 'SpamDnsblServer', 'id': 'b'}"
    assert dnsbl_ids_to_disable(servers, named) == ["b"]
    assert dnsbl_ids_to_disable(servers, "SpamDnsblServer validationFailed") == ["a"]
    plain = [{"id": "b", "enable": True, "tag": "true"}]
    assert dnsbl_ids_to_disable(plain, "SpamDnsblServer validationFailed") == ["b"]


def test_apply_engine_identity_sidecar_fills_kanidm(tmp_path):
    sidecar = tmp_path / "identity-provider.yaml"
    sidecar.write_text(
        yaml.safe_dump(
            {
                "provider": "kanidm",
                "domain": "idm.test.example",
                "ldap": {
                    "url": "ldaps://kanidm:3636",
                    "base_dn": "dc=idm,dc=test,dc=example",
                    "bind_dn": "dn=token",
                    "bind_secret": "ldap-token",
                },
                "oidc": {
                    "issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui",
                    "client_id": "stalwart-webui",
                },
            }
        )
    )
    config = {"identity": {}}
    identity = apply_engine_identity_sidecar(config, sidecar)
    assert identity["provider"] == "kanidm"
    assert identity["ldap"]["base_dn"] == "dc=idm,dc=test,dc=example"
    assert identity["ldap"]["bind_secret"] == "ldap-token"


def test_apply_engine_identity_sidecar_respects_external_provider(tmp_path):
    sidecar = tmp_path / "identity-provider.yaml"
    sidecar.write_text(yaml.safe_dump({"provider": "kanidm", "domain": "idm.test.example"}))
    config = {"identity": {"provider": "internal"}}
    identity = apply_engine_identity_sidecar(config, sidecar)
    assert identity["provider"] == "internal"
    assert "ldap" not in identity


def test_build_ldap_directory_payload():
    identity = {
        "provider": "kanidm",
        "ldap": {
            "url": "ldaps://kanidm:3636",
            "base_dn": "dc=idm,dc=test,dc=example",
            "bind_secret": "token",
        },
    }
    payload = build_ldap_directory(identity, {})
    assert payload is not None
    assert payload["@type"] == "Ldap"
    assert payload["baseDn"] == "dc=idm,dc=test,dc=example"
    assert payload["bindSecret"] == {"@type": "Value", "secret": "token"}
    assert payload["bindAuthentication"] is True
    assert "objectclass=account" in payload["filterLogin"]
    assert "spn=?" in payload["filterLogin"]
    assert "mail=?" in payload["filterMailbox"]
    assert "memberof=spn=mail-users@idm.test.example,dc=idm,dc=test,dc=example" in payload["filterMailbox"]


def test_build_oidc_directory_payload():
    identity = {
        "provider": "kanidm",
        "oidc": {
            "issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui",
            "client_id": "stalwart-webui",
            "username_domain": "test.example",
        },
    }
    payload = build_oidc_directory(identity)
    assert payload is not None
    assert payload["@type"] == "Oidc"
    assert payload["issuerUrl"].endswith("/oauth2/openid/stalwart-webui")
    assert payload["requireAudience"] == "stalwart-webui"
    assert payload["usernameDomain"] == "test.example"
    assert payload["claimUsername"] == "preferred_username"


def test_apply_kanidm_directory_creates_and_selects(tmp_path, monkeypatch):
    sidecar = tmp_path / "identity-provider.yaml"
    sidecar.write_text(
        yaml.safe_dump(
            {
                "provider": "kanidm",
                "ldap": {
                    "url": "ldaps://kanidm:3636",
                    "base_dn": "dc=idm,dc=test,dc=example",
                    "bind_secret": "token",
                },
            }
        )
    )
    secrets_path = tmp_path / "secrets.yaml"
    calls: list[str] = []

    def fake_list(_config, _secrets, type_name):
        assert type_name == "Directory"
        return []

    def fake_jmap(_config, _secrets, method_calls, **_kwargs):
        method = method_calls[0][0]
        calls.append(method)
        cid = method_calls[0][2]
        if method == "x:Directory/set":
            return {
                "methodResponses": [
                    [method, {"created": {"kanidm": {"id": "dir-kanidm"}}}, cid]
                ]
            }
        if method == "x:Authentication/set":
            assert method_calls[0][1]["update"]["singleton"]["directoryId"] == "dir-kanidm"
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Action/set":
            return {"methodResponses": [[method, {"created": {"reload": {"id": "1"}}}, cid]]}
        raise AssertionError(method)

    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", sidecar)
    monkeypatch.setattr("scripts.apply.SECRETS_PATH", secrets_path)
    monkeypatch.setattr("scripts.apply._jmap_list", fake_list)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    _isolate_oidc_activation(monkeypatch, tmp_path)

    secrets: dict = {}
    apply_kanidm_directory(_base_config(), secrets)
    assert "x:Directory/set" in calls
    assert "x:Authentication/set" in calls
    assert secrets["KANIDM_DIRECTORY_ID"] == "dir-kanidm"


def test_apply_kanidm_directory_selects_oidc_for_sso(tmp_path, monkeypatch):
    sidecar = tmp_path / "identity-provider.yaml"
    sidecar.write_text(
        yaml.safe_dump(
            {
                "provider": "kanidm",
                "auth_directory": "oidc",
                "ldap": {
                    "url": "ldaps://kanidm:3636",
                    "base_dn": "dc=idm,dc=test,dc=example",
                    "bind_secret": "token",
                },
                "oidc": {
                    "issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui",
                    "client_id": "stalwart-webui",
                    "username_domain": "test.example",
                },
            }
        )
    )
    secrets_path = tmp_path / "secrets.yaml"
    created: list[str] = []
    selected: list[str] = []
    directories: list[dict] = []

    def fake_list(_config, _secrets, type_name):
        assert type_name == "Directory"
        return list(directories)

    def fake_jmap(_config, _secrets, method_calls, **_kwargs):
        method = method_calls[0][0]
        cid = method_calls[0][2]
        if method == "x:Directory/set":
            create = method_calls[0][1].get("create") or {}
            key = next(iter(create))
            created.append(key)
            new_id = f"dir-{key}"
            directories.append({"id": new_id, "description": create[key]["description"]})
            return {"methodResponses": [[method, {"created": {key: {"id": new_id}}}, cid]]}
        if method == "x:Authentication/set":
            selected.append(method_calls[0][1]["update"]["singleton"]["directoryId"])
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Action/set":
            created_action = next(iter(method_calls[0][1]["create"].values()))
            reloads.append(created_action["@type"])
            return {"methodResponses": [[method, {"created": {"reload": {"id": "1"}}}, cid]]}
        raise AssertionError(method)

    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", sidecar)
    monkeypatch.setattr("scripts.apply.SECRETS_PATH", secrets_path)
    monkeypatch.setattr("scripts.apply._jmap_list", fake_list)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    _isolate_oidc_activation(monkeypatch, tmp_path)
    activations: list[dict] = []
    monkeypatch.setattr(
        "scripts.apply.ensure_oidc_directory_live",
        lambda _config, _secrets, **kwargs: activations.append(kwargs) or False,
    )

    secrets: dict = {}
    reloads: list[str] = []
    apply_kanidm_directory(_base_config(), secrets)
    assert created == ["kanidm", "kanidmOidc"]
    assert reloads == []
    assert activations == [{"wait_seconds": 0, "strict": False}]
    assert selected == ["dir-kanidmOidc"]
    assert secrets["KANIDM_DIRECTORY_ID"] == "dir-kanidmOidc"
    assert secrets["KANIDM_LDAP_DIRECTORY_ID"] == "dir-kanidm"
    assert secrets["KANIDM_OIDC_DIRECTORY_ID"] == "dir-kanidmOidc"


def test_apply_kanidm_directory_defaults_to_oidc_when_present(tmp_path, monkeypatch):
    sidecar = tmp_path / "identity-provider.yaml"
    sidecar.write_text(
        yaml.safe_dump(
            {
                "provider": "kanidm",
                "ldap": {
                    "url": "ldaps://kanidm:3636",
                    "base_dn": "dc=idm,dc=test,dc=example",
                    "bind_secret": "token",
                },
                "oidc": {
                    "issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui",
                    "client_id": "stalwart-webui",
                },
            }
        )
    )
    secrets_path = tmp_path / "secrets.yaml"
    selected: list[str] = []
    directories: list[dict] = []

    def fake_list(_config, _secrets, type_name):
        return list(directories)

    def fake_jmap(_config, _secrets, method_calls, **_kwargs):
        method = method_calls[0][0]
        cid = method_calls[0][2]
        if method == "x:Directory/set":
            create = method_calls[0][1].get("create") or {}
            key = next(iter(create))
            new_id = f"dir-{key}"
            directories.append({"id": new_id, "description": create[key]["description"]})
            return {"methodResponses": [[method, {"created": {key: {"id": new_id}}}, cid]]}
        if method == "x:Authentication/set":
            selected.append(method_calls[0][1]["update"]["singleton"]["directoryId"])
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Action/set":
            return {"methodResponses": [[method, {"created": {"reload": {"id": "1"}}}, cid]]}
        raise AssertionError(method)

    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", sidecar)
    monkeypatch.setattr("scripts.apply.SECRETS_PATH", secrets_path)
    monkeypatch.setattr("scripts.apply._jmap_list", fake_list)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    _isolate_oidc_activation(monkeypatch, tmp_path)

    secrets: dict = {}
    apply_kanidm_directory(_base_config(), secrets)
    assert selected == ["dir-kanidmOidc"]
    assert secrets["KANIDM_DIRECTORY_ID"] == "dir-kanidmOidc"


def test_directory_matches_ldap_by_url_when_description_is_generic():
    payload = {"@type": "Ldap", "description": "Kanidm", "url": "ldaps://kanidm:3636"}
    assert _directory_matches({"url": "ldaps://kanidm:3636", "description": "LDAP Directory"}, payload)
    assert _directory_matches({"issuerUrl": "ldaps://kanidm:3636"}, payload)
    assert not _directory_matches({"url": "ldaps://other:3636"}, payload)


def test_directory_matches_oidc_by_issuer():
    payload = {
        "@type": "Oidc",
        "description": "Kanidm OIDC",
        "issuerUrl": "https://auth.opencomp.eu/oauth2/openid/stalwart-webui",
    }
    assert _directory_matches(
        {"issuerUrl": "https://auth.opencomp.eu/oauth2/openid/stalwart-webui"},
        payload,
    )
    assert not _directory_matches(
        {"issuerUrl": "https://auth.opencomp.eu/oauth2/openid/other"},
        payload,
    )


def test_apply_kanidm_directory_reuses_url_and_destroys_duplicates(tmp_path, monkeypatch):
    sidecar = tmp_path / "identity-provider.yaml"
    sidecar.write_text(
        yaml.safe_dump(
            {
                "provider": "kanidm",
                "ldap": {
                    "url": "ldaps://kanidm:3636",
                    "base_dn": "dc=idm,dc=test,dc=example",
                    "bind_secret": "token",
                },
                "oidc": {
                    "issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui",
                    "client_id": "stalwart-webui",
                },
            }
        )
    )
    secrets_path = tmp_path / "secrets.yaml"
    destroyed: list[str] = []
    created: list[str] = []
    directories = [
        {"id": "ldap-1", "url": "ldaps://kanidm:3636", "description": "LDAP Directory"},
        {"id": "ldap-2", "url": "ldaps://kanidm:3636", "description": "LDAP Directory"},
        {"id": "ldap-3", "issuerUrl": "ldaps://kanidm:3636"},
        {
            "id": "oidc-1",
            "issuerUrl": "https://idm.test.example/oauth2/openid/stalwart-webui",
            "description": "Kanidm OIDC",
        },
    ]

    def fake_list(_config, _secrets, type_name):
        return list(directories)

    def fake_jmap(_config, _secrets, method_calls, **_kwargs):
        method = method_calls[0][0]
        args = method_calls[0][1]
        cid = method_calls[0][2]
        if method == "x:Directory/set":
            if args.get("destroy"):
                destroyed.extend(args["destroy"])
                keep = set(args["destroy"])
                directories[:] = [item for item in directories if item.get("id") not in keep]
                return {"methodResponses": [[method, {"destroyed": args["destroy"]}, cid]]}
            if args.get("update"):
                return {"methodResponses": [[method, {"updated": args["update"]}, cid]]}
            create = args.get("create") or {}
            key = next(iter(create))
            created.append(key)
            new_id = f"dir-{key}"
            directories.append({"id": new_id, "description": create[key]["description"]})
            return {"methodResponses": [[method, {"created": {key: {"id": new_id}}}, cid]]}
        if method == "x:Authentication/set":
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Action/set":
            return {"methodResponses": [[method, {"created": {"reload": {"id": "1"}}}, cid]]}
        raise AssertionError(method)

    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", sidecar)
    monkeypatch.setattr("scripts.apply.SECRETS_PATH", secrets_path)
    monkeypatch.setattr("scripts.apply._jmap_list", fake_list)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    _isolate_oidc_activation(monkeypatch, tmp_path)

    secrets: dict = {}
    apply_kanidm_directory(_base_config(), secrets)
    assert created == []
    assert set(destroyed) == {"ldap-2", "ldap-3"}
    assert secrets["KANIDM_DIRECTORY_ID"] == "oidc-1"
    assert secrets["KANIDM_OIDC_DIRECTORY_ID"] == "oidc-1"
    assert secrets["KANIDM_LDAP_DIRECTORY_ID"] == "ldap-1"


def test_apply_kanidm_directory_operator_can_keep_ldap(tmp_path, monkeypatch):
    sidecar = tmp_path / "identity-provider.yaml"
    sidecar.write_text(
        yaml.safe_dump(
            {
                "provider": "kanidm",
                "auth_directory": "oidc",
                "ldap": {
                    "url": "ldaps://kanidm:3636",
                    "base_dn": "dc=idm,dc=test,dc=example",
                    "bind_secret": "token",
                },
                "oidc": {
                    "issuer_url": "https://idm.test.example/oauth2/openid/stalwart-webui",
                    "client_id": "stalwart-webui",
                },
            }
        )
    )
    secrets_path = tmp_path / "secrets.yaml"
    selected: list[str] = []
    directories: list[dict] = []

    def fake_list(_config, _secrets, type_name):
        return list(directories)

    def fake_jmap(_config, _secrets, method_calls, **_kwargs):
        method = method_calls[0][0]
        cid = method_calls[0][2]
        if method == "x:Directory/set":
            create = method_calls[0][1].get("create") or {}
            key = next(iter(create))
            new_id = f"dir-{key}"
            directories.append({"id": new_id, "description": create[key]["description"]})
            return {"methodResponses": [[method, {"created": {key: {"id": new_id}}}, cid]]}
        if method == "x:Authentication/set":
            selected.append(method_calls[0][1]["update"]["singleton"]["directoryId"])
            return {"methodResponses": [[method, {"updated": {"singleton": None}}, cid]]}
        if method == "x:Action/set":
            return {"methodResponses": [[method, {"created": {"reload": {"id": "1"}}}, cid]]}
        raise AssertionError(method)

    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", sidecar)
    monkeypatch.setattr("scripts.apply.SECRETS_PATH", secrets_path)
    monkeypatch.setattr("scripts.apply._jmap_list", fake_list)
    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    _isolate_oidc_activation(monkeypatch, tmp_path)

    secrets: dict = {}
    apply_kanidm_directory(_base_config(identity={"auth_directory": "ldap"}), secrets)
    assert selected == ["dir-kanidm"]
    assert secrets["KANIDM_DIRECTORY_ID"] == "dir-kanidm"


def test_apply_kanidm_directory_missing_bind_secret_raises(tmp_path, monkeypatch):
    sidecar = tmp_path / "identity-provider.yaml"
    sidecar.write_text(
        yaml.safe_dump(
            {
                "provider": "kanidm",
                "ldap": {
                    "url": "ldaps://kanidm:3636",
                    "base_dn": "dc=idm,dc=test,dc=example",
                },
            }
        )
    )
    monkeypatch.setattr("scripts.apply.IDENTITY_SIDECAR", sidecar)
    monkeypatch.setattr("scripts.apply._sibling_kanidm_ldap_token", lambda: "")
    with pytest.raises(RuntimeError, match="LDAP bind secret"):
        apply_kanidm_directory(_base_config(), {})



def _listener(name, port, implicit=False):
    return {"id": f"id-{name}", "name": name, "bind": {f"[::]:{port}": True}, "protocol": "smtp", "tlsImplicit": implicit}


def test_submission_listener_plan_adds_587_when_missing():
    from scripts.apply import submission_listener_plan

    payload = submission_listener_plan([_listener("smtp", 25), _listener("submissions", 465, True)])
    assert payload == {
        "name": "submission",
        "bind": {"[::]:587": True},
        "protocol": "smtp",
        "useTls": True,
        "tlsImplicit": False,
    }


def test_submission_listener_plan_keeps_existing_587():
    from scripts.apply import submission_listener_plan

    assert submission_listener_plan([_listener("mine", 587)]) is None
    assert submission_listener_plan([{"name": "x", "bind": {"0.0.0.0:587": True}}]) is None


def test_submission_listener_plan_avoids_name_clash():
    from scripts.apply import submission_listener_plan

    payload = submission_listener_plan([_listener("submission", 2525)])
    assert payload["name"] == "submission-587"


def test_smtp_banner_ok(tmp_path):
    import socket
    import threading

    from scripts.apply import smtp_banner_ok

    def serve(greeting):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)

        def run():
            conn, _ = server.accept()
            if greeting:
                conn.sendall(greeting)
            conn.close()
            server.close()

        threading.Thread(target=run, daemon=True).start()
        return server.getsockname()[1]

    assert smtp_banner_ok(serve(b"220 mail.test ESMTP\r\n"), timeout=2)
    # Docker's proxy accepts, then closes without a greeting.
    assert not smtp_banner_ok(serve(b""), timeout=2)


def test_ensure_submission_listener_creates_and_restarts_once(monkeypatch):
    from scripts.apply import ensure_submission_listener

    calls: list = []
    banners = iter([False, True])
    monkeypatch.setattr("scripts.apply._jmap_list", lambda *_a: [_listener("smtp", 25)])

    def fake_jmap(_config, _secrets, method_calls, **_kwargs):
        calls.append(method_calls[0][:2])
        return {"methodResponses": [[method_calls[0][0], {"created": {"submission": {"id": "l1"}}}, "l"]]}

    monkeypatch.setattr("scripts.apply._jmap", fake_jmap)
    monkeypatch.setattr("scripts.apply.smtp_banner_ok", lambda port: next(banners))
    restarts: list = []
    monkeypatch.setattr("scripts.apply.restart_stalwart_and_wait", lambda *_a: restarts.append(1) or True)
    ensure_submission_listener(_base_config(), {})
    assert calls[0][0] == "x:NetworkListener/set"
    assert calls[0][1]["create"]["submission"]["bind"] == {"[::]:587": True}
    assert restarts == [1]


def test_ensure_submission_listener_noop_when_present(monkeypatch):
    from scripts.apply import ensure_submission_listener

    monkeypatch.setattr("scripts.apply._jmap_list", lambda *_a: [_listener("submission", 587)])

    def fail(*_a, **_k):
        raise AssertionError("no write expected")

    monkeypatch.setattr("scripts.apply._jmap", fail)
    monkeypatch.setattr("scripts.apply.restart_stalwart_and_wait", fail)
    ensure_submission_listener(_base_config(), {})
