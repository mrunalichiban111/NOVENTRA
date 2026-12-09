"""Configuration assertions for M4B site-volume isolation and safe defaults.

Static checks of the repository's Compose files and Dockerfile (no Docker needed). They pin:
only the worker mounts the generated sites read-write; Caddy and the API mount them read-only
(the API only reads the live release for ZIP export); everything else not at all;
/srv/sites belongs to the worker uid; deployment is off by default;
the production Caddyfile is not turned into a wildcard/on-demand config by accident.
"""

import os
import re
import stat
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SITES = "/srv/sites"
WORKER_UID = 10001


def compose(name: str) -> dict:
    return yaml.safe_load((ROOT / name).read_text())


def sites_mounts(service: dict) -> list[str]:
    return [v for v in service.get("volumes", []) if str(v).split(":")[1:2] == [SITES]]


@pytest.mark.parametrize("name", ["docker-compose.yml", "docker-compose.override.yml"])
def test_only_the_worker_mounts_sites_read_write(name: str) -> None:
    services = compose(name)["services"]
    worker = sites_mounts(services["worker"])
    assert len(worker) == 1 and not worker[0].endswith(":ro")
    caddy = sites_mounts(services["caddy"])
    assert len(caddy) == 1 and caddy[0].endswith(":ro")
    # The API may read the live release (ZIP export) but only read-only; nobody else mounts it.
    api = sites_mounts(services["api"])
    assert len(api) == 1 and api[0].endswith(":ro"), "api may mount sites only read-only"
    for other in set(services) - {"worker", "caddy", "api"}:
        assert sites_mounts(services[other]) == [], f"{other} must not mount {SITES}"
    writable = [
        n for n, svc in services.items() if any(not m.endswith(":ro") for m in sites_mounts(svc))
    ]
    assert writable == ["worker"]


def test_production_api_reads_the_same_named_volume_read_only() -> None:
    services = compose("docker-compose.yml")["services"]
    assert "sites" in compose("docker-compose.yml")["volumes"]  # the existing named volume
    assert sites_mounts(services["api"]) == ["sites:/srv/sites:ro"]
    assert services["api"]["environment"]["SITES_ROOT"] == SITES
    assert services["worker"]["environment"]["SITES_ROOT"] == SITES
    # API, worker and Caddy all use the one named volume (same persistent release storage).
    sources = {n: sites_mounts(services[n])[0].split(":")[0] for n in ("api", "worker", "caddy")}
    assert sources == {"api": "sites", "worker": "sites", "caddy": "sites"}


def test_local_override_keeps_api_bind_mount_read_only_with_sites_root() -> None:
    api = compose("docker-compose.override.yml")["services"]["api"]
    assert sites_mounts(api) == ["./sites:/srv/sites:ro"]
    assert api["environment"]["SITES_ROOT"] == SITES


def test_local_compose_file_adds_no_sites_mounts() -> None:
    services = compose("docker-compose.local.yml")["services"]
    assert all(sites_mounts(s) == [] for s in services.values())


def test_dockerfile_creates_sites_dir_owned_by_the_worker_uid() -> None:
    text = (ROOT / "backend" / "Dockerfile").read_text()
    assert re.search(rf"useradd .*--uid {WORKER_UID} appuser", text)
    assert f"mkdir -p {SITES}" in text
    assert f"chown {WORKER_UID}:{WORKER_UID} {SITES}" in text
    assert f"chmod 0755 {SITES}" in text  # ReleaseStore refuses group/world-writable roots
    assert "USER appuser" in text  # the services run as uid 10001, not root


@pytest.mark.skipif(not os.path.isdir(SITES), reason="not running in the built backend image")
def test_image_sites_dir_ownership() -> None:  # pragma: no cover - only inside the new image
    st = os.stat(SITES)
    assert st.st_uid == WORKER_UID and stat.S_IMODE(st.st_mode) == 0o755


def env(service: str) -> dict:
    return compose("docker-compose.yml")["services"][service]["environment"]


def test_deployment_is_off_by_default_and_secrets_have_no_defaults() -> None:
    for service in ("api", "worker"):
        e = env(service)
        assert e["DEPLOY_PROVIDER"] == "${DEPLOY_PROVIDER:-}"
        assert e["SITE_DNS_MODE"] == "${SITE_DNS_MODE:-skip}"
        assert e["SITE_HTTP_CHECK"] == "${SITE_HTTP_CHECK:-}"
        assert e["APP_ENV"] == "${APP_ENV:-production}"  # production guards unless overridden
    assert env("api")["INTERNAL_TLS_ASK_TOKEN"] == "${INTERNAL_TLS_ASK_TOKEN:-}"
    assert "INTERNAL_TLS_ASK_TOKEN" not in env("worker")  # only the API checks it
    assert env("worker")["SITES_ROOT"] == SITES
    assert env("api")["SITES_ROOT"] == SITES  # read-only access for ZIP export (see mount test)


def test_production_caddyfile_is_unchanged_by_m4b() -> None:
    text = (ROOT / "infra" / "Caddyfile").read_text()
    assert "on_demand" not in text and "/srv/sites" not in text and "internal" not in text


def test_caddy_proxies_only_the_two_waitlist_paths_and_keeps_tls_protections() -> None:
    text = (ROOT / "infra" / "Caddyfile").read_text()
    # Generated sites may post only to themselves; nothing allows 'none' or another origin.
    assert "form-action 'self'" in text and "form-action 'none'" not in text
    site = text.split("https:// {", 1)[1]
    assert site.count("path /api/public/waitlist\n") == 1
    assert site.count("path /api/public/waitlist/thanks\n") == 1
    assert "/api/*" not in site and "path /api/public/contact" not in site
    assert "method POST" in site and "method GET HEAD" in site
    assert "max_size 8KB" in site
    # The on-demand TLS ask endpoint stays token-protected and internal.
    assert "permission http http://127.0.0.1:2020/internal/sites/tls-allowed" in text
    assert 'header_up Authorization "Bearer {env.INTERNAL_TLS_ASK_TOKEN}"' in text
    assert "bind 127.0.0.1" in text and "@noventra host *.noventras.biz" in text
