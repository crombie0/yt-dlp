#!/usr/bin/env python3
"""Run an authorization-scoped SYN check only after the VPN is fail-closed."""

from __future__ import annotations

import ipaddress
import os
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

CONFIGURATION_ERROR = 78
PORT_PATTERN = re.compile(r"[1-9][0-9]{0,4}(?:-[1-9][0-9]{0,4})?")
INTERFACE_PATTERN = re.compile(r"[A-Za-z0-9_.-]{1,15}")


def fail(message: str) -> None:
    print(f"[raw-syn-scanner] {message}", file=sys.stderr)
    raise SystemExit(CONFIGURATION_ERROR)


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        fail(f"{name} is required; refusing to run without an explicit allowlist")
    return value


def allowed_networks() -> list[ipaddress.IPv4Network]:
    parsed: list[ipaddress.IPv4Network] = []
    for value in required_env("SCANNER_ALLOWED_CIDRS").split(","):
        candidate = value.strip()
        if not candidate:
            fail("SCANNER_ALLOWED_CIDRS contains an empty entry")
        try:
            network = ipaddress.ip_network(candidate, strict=False)
        except ValueError:
            fail(f"invalid allowed CIDR: {candidate}")
        if network.version != 4:
            fail(f"only IPv4 CIDRs are supported: {candidate}")
        if network not in parsed:
            parsed.append(network)
    return parsed


def allowed_ports() -> str:
    value = required_env("SCANNER_PORTS")
    for candidate in value.split(","):
        candidate = candidate.strip()
        if not PORT_PATTERN.fullmatch(candidate):
            fail(f"invalid TCP port expression: {candidate}")
        start, _, end = candidate.partition("-")
        if int(start) > 65535 or (end and int(end) > 65535):
            fail(f"TCP port is outside 1-65535: {candidate}")
        if end and int(start) > int(end):
            fail(f"invalid descending TCP port range: {candidate}")
    return value


def tunnel_is_ready(interface: str, marker: Path) -> None:
    if not INTERFACE_PATTERN.fullmatch(interface):
        fail(f"invalid tunnel interface: {interface}")
    if not marker.is_file() or "networklock=true" not in marker.read_text(encoding="utf-8"):
        fail("Network Lock readiness marker is absent; refusing to run")

    link = subprocess.run(
        ["ip", "link", "show", "dev", interface],
        check=False,
        capture_output=True,
        text=True,
    )
    if link.returncode != 0:
        fail(f"tunnel interface is unavailable: {interface}")

    routes = subprocess.run(
        ["ip", "-4", "route", "show"],
        check=False,
        capture_output=True,
        text=True,
    )
    required_routes = (
        re.compile(rf"^0\.0\.0\.0/1(?:\s+via\s+\S+)?\s+dev\s+{re.escape(interface)}(?:\s|$)"),
        re.compile(rf"^128\.0\.0\.0/1(?:\s+via\s+\S+)?\s+dev\s+{re.escape(interface)}(?:\s|$)"),
    )
    if routes.returncode != 0 or not all(
        any(pattern.match(line) for line in routes.stdout.splitlines())
        for pattern in required_routes
    ):
        fail("VPN split-default routes are missing; refusing to run")


def main() -> int:
    if len(sys.argv) != 1:
        fail("runtime arguments are disabled; configure the audited environment values instead")

    networks = allowed_networks()
    ports = allowed_ports()
    interface = os.environ.get("SCANNER_TUN_INTERFACE", "tun0").strip()
    marker = Path(os.environ.get("SCANNER_NETWORK_LOCK_MARKER", "/vpn-state/network-lock-ready"))
    tunnel_is_ready(interface, marker)

    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    output = Path("/results") / f"authorized-syn-{timestamp}"
    output.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    command = [
        "nmap",
        "-sS",
        "-Pn",
        "-n",
        "--send-ip",
        "-e",
        interface,
        "-p",
        ports,
        "-oA",
        str(output),
        *(str(network) for network in networks),
    ]
    print(
        "[raw-syn-scanner] starting authorized scan for "
        f"{', '.join(str(network) for network in networks)} on TCP {ports}",
        flush=True,
    )
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    raise SystemExit(main())
