from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SIDECAR_DIR = REPO_ROOT / "ops" / "expressvpn-sidecar"


def read_sidecar_file(name: str) -> str:
    return (SIDECAR_DIR / name).read_text(encoding="utf-8")


def test_sidecar_shell_scripts_parse() -> None:
    for name in ("entrypoint.sh", "healthcheck.sh", "create-proxy-account.sh", "set-location.sh"):
        subprocess.run(
            ["bash", "-n", str(SIDECAR_DIR / name)],
            check=True,
            cwd=REPO_ROOT,
        )
    subprocess.run(
        [sys.executable, "-m", "py_compile", str(SIDECAR_DIR / "scanner-guard.py")],
        check=True,
        cwd=REPO_ROOT,
    )


def test_sidecar_uses_3proxy_for_authenticated_audit_logs() -> None:
    dockerfile = read_sidecar_file("Dockerfile")
    entrypoint = read_sidecar_file("entrypoint.sh")

    assert "3proxy" in dockerfile
    assert "microsocks" not in dockerfile
    assert "auth strong" in entrypoint
    assert "PROXY_ACCOUNTS_FILE" in entrypoint
    assert "user=%%U" in entrypoint
    assert "exec 3proxy" in entrypoint


def test_compose_persists_proxy_accounts_and_logs() -> None:
    compose = read_sidecar_file("docker-compose.yml")

    assert "PROXY_AUTH_REQUIRED" in compose
    assert "./secrets:/run/secrets/expressvpn-sidecar:ro" in compose
    for region in ("jp", "kr", "hk", "sg", "dip"):
        assert f"./logs/{region}:/var/log/vpn-proxy" in compose
        assert f"./state/{region}:/var/lib/expressvpn-sidecar" in compose
    assert "SOCKS_HEALTHCHECK_USERNAME" in compose
    assert "127.0.0.1:${SOCKS_PORT_KR:-1081}:1080/tcp" in compose
    assert "127.0.0.1:${SOCKS_PORT_HK:-1082}:1080/tcp" in compose
    assert "127.0.0.1:${SOCKS_PORT_SG:-1083}:1080/tcp" in compose
    assert "127.0.0.1:${SOCKS_PORT_DIP:-1084}:1080/tcp" in compose
    assert "dedicated-ip" in compose
    assert 'EXPRESSVPN_DEDICATED_IP: "true"' in compose
    assert 'EXPRESSVPN_LOCATION: "${EXPRESSVPN_LOCATION_SCAN:-japan-tokyo}"' in compose
    assert 'network_mode: "service:expressvpn-scan"' in compose
    assert "NET_RAW" in compose
    assert "SCANNER_ALLOWED_CIDRS" in compose


def test_sidecar_docs_include_account_and_log_workflow() -> None:
    readme = read_sidecar_file("README.md")

    assert "./create-proxy-account.sh yt-dlp-mcp" in readme
    assert "logs/access.log" in readme
    assert "socks5h://yt-dlp-mcp:<password>@127.0.0.1:1080" in readme
    assert "KR  127.0.0.1:1081" in readme
    assert "DIP 127.0.0.1:1084" in readme
    assert "dedicated_ip_access_code" in readme
    assert "./set-location.sh <profile> <region-slug>" in readme
    assert "SCANNER_ALLOWED_CIDRS" in readme
    assert "raw-syn-scanner" in readme


def test_create_proxy_account_helper_writes_account_file(tmp_path: Path) -> None:
    accounts_file = tmp_path / "proxy_accounts"
    env = os.environ | {"PROXY_ACCOUNTS_FILE": str(accounts_file)}

    result = subprocess.run(
        [
            str(SIDECAR_DIR / "create-proxy-account.sh"),
            "yt-dlp-mcp",
            "testpass",
        ],
        check=True,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert accounts_file.read_text(encoding="utf-8") == "yt-dlp-mcp:testpass\n"
    assert "socks5h://yt-dlp-mcp:testpass@127.0.0.1:1080" in result.stdout


def test_set_location_supports_the_scanner_profile(tmp_path: Path) -> None:
    sidecar_dir = tmp_path / "sidecar"
    env = os.environ | {"EXPRESSVPN_SIDECAR_DIR": str(sidecar_dir)}

    subprocess.run(
        [str(SIDECAR_DIR / "set-location.sh"), "scan", "japan-tokyo"],
        check=True,
        cwd=REPO_ROOT,
        env=env,
    )

    assert (sidecar_dir / ".env").read_text(encoding="utf-8") == (
        "EXPRESSVPN_LOCATION_SCAN=japan-tokyo\n"
    )


def test_scanner_guard_refuses_to_run_without_a_cidr_allowlist() -> None:
    env = os.environ | {"SCANNER_ALLOWED_CIDRS": "", "SCANNER_PORTS": "22"}

    result = subprocess.run(
        [sys.executable, str(SIDECAR_DIR / "scanner-guard.py")],
        check=False,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 78
    assert "SCANNER_ALLOWED_CIDRS is required" in result.stderr
