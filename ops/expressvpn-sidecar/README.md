# ExpressVPN Sidecar Proxy

This sidecar keeps ExpressVPN out of the host network stack. It runs ExpressVPN
inside dedicated per-region containers, starts authenticated SOCKS5 proxies, and
lets MCP clients use country-specific local endpoints.

## Required private files

ExpressVPN distributes the Linux installer from the authenticated setup page.
Download the Linux Universal Installer from your account and place it here:

```bash
/home/crombie/expressvpn-sidecar/installer/expressvpn-linux-*.run
```

Then create the activation code file on the server. Do not paste the activation
code into chat or commit it to git.

```bash
install -d -m 700 /home/crombie/expressvpn-sidecar/secrets
printf '%s\n' 'YOUR_ACTIVATION_CODE' > /home/crombie/expressvpn-sidecar/secrets/activation_code
chmod 600 /home/crombie/expressvpn-sidecar/secrets/activation_code
```

Create one proxy account per MCP that should use this VPN. The username is what
appears in the proxy access log, so keep it stable and descriptive.

```bash
cd /home/crombie/expressvpn-sidecar
./create-proxy-account.sh healthcheck
./create-proxy-account.sh yt-dlp-mcp
./create-proxy-account.sh hermes-agent
```

The helper writes ignored credentials to:

```bash
/home/crombie/expressvpn-sidecar/secrets/proxy_accounts
```

## Start

```bash
cd /home/crombie/expressvpn-sidecar
docker compose up -d --build
```

Default proxy endpoints:

```text
JP  127.0.0.1:1080  japan-tokyo      expressvpn-proxy
KR  127.0.0.1:1081  south-korea-2    expressvpn-proxy-kr
HK  127.0.0.1:1082  hong-kong-1      expressvpn-proxy-hk
SG  127.0.0.1:1083  singapore-cbd    expressvpn-proxy-sg
DIP 127.0.0.1:1084  dedicated-ip     expressvpn-proxy-dip
```

Each running sidecar counts as its own ExpressVPN client session/device from the
provider's perspective. If the account limit is reached, one or more containers
may fail to connect and should be stopped or moved to another account.

## Authorized TCP SYN checks

The `scanner` profile is isolated from the MCP SOCKS endpoints. It creates a
Japan tunnel (`japan-tokyo` by default) with no host port and starts a separate
container only after the VPN sidecar is healthy. It is for infrastructure that
you own or are explicitly authorized to test.

The scanner refuses to start unless both values below are configured in the
sidecar `.env` file. Its target list is an allowlist, not a default: an empty
or malformed list exits without sending packets.

```dotenv
# Examples only: replace with your approved infrastructure range.
SCANNER_ALLOWED_CIDRS=203.0.113.10/32
SCANNER_PORTS=22,443
```

Start the tunnel, then run the one-shot scanner:

```bash
cd /home/crombie/expressvpn-sidecar
docker compose --profile scanner up -d --build expressvpn-scan
docker compose --profile scanner run --rm raw-syn-scanner
```

The guard requires the `tun0` split-default routes and a Network Lock readiness
marker written by the VPN sidecar. It accepts no runtime targets or extra
arguments, uses only the configured CIDR and TCP-port allowlists, and writes
Nmap output below `scan-results/` (ignored by git). The scanner has `NET_RAW`
but not `NET_ADMIN`, no host port, a read-only root filesystem, and no access to
the proxy credentials.

To choose another approved exit, use the location helper rather than editing
the file by hand, then recreate the scanner sidecar and verify the observed
egress before running a check:

```bash
./set-location.sh scan japan-tokyo
docker compose --profile scanner up -d --force-recreate expressvpn-scan
```

## Dedicated IP

The `expressvpn-proxy-dip` service is reserved for an ExpressVPN Dedicated IP
subscription and exposes a separate SOCKS5 endpoint on `127.0.0.1:1084`.

Current ExpressVPN Linux builds expose `expressvpnctl dedicatedip
status|unlock|ip`, but the headless CLI does not expose a documented
non-interactive access-code argument. The sidecar therefore starts in dedicated
IP mode, checks whether the dedicated IP is already unlocked, and otherwise
fails closed with a clear log message instead of silently falling back to a
shared VPN IP.

If your Linux app state is already unlocked, start the dedicated endpoint:

```bash
cd /home/crombie/expressvpn-sidecar
docker compose --profile dedicated-ip up -d --build expressvpn-proxy-dip
docker logs --tail 100 expressvpn-proxy-dip
```

Keep the Dedicated IP access code out of chat and git. If future ExpressVPN CLI
builds add a non-interactive unlock flow, store the code only in:

```bash
/home/crombie/expressvpn-sidecar/secrets/dedicated_ip_access_code
```

## Verify

```bash
docker logs --tail 100 expressvpn-proxy
curl --socks5-hostname 127.0.0.1:1080 \
  --proxy-user 'yt-dlp-mcp:<password>' \
  https://api.ipify.org?format=json

curl --socks5-hostname 127.0.0.1:1084 \
  --proxy-user 'yt-dlp-mcp:<password>' \
  https://ipinfo.io/json
```

After the proxy returns a VPN IP, verify and activate the MCP profile:

```bash
# via MCP:
# verify_egress_profile(profile_name="vpn-proxy", expected_ip="<observed-ip>")
# activate_egress_profile(profile_name="vpn-proxy")
```

Use the generated account in the MCP profile:

```json
{
  "proxy": "socks5h://yt-dlp-mcp:<password>@127.0.0.1:1080"
}
```

## Audit logs

3proxy writes per-request access logs to the mounted `logs` directory:

```bash
tail -f /home/crombie/expressvpn-sidecar/logs/access.log*
```

Each entry includes the authenticated MCP username, client address, requested
host, target address, port, bytes, and proxy error code. The format is:

```text
2026-05-25T04:12:10.123+0900 user=yt-dlp-mcp service=SOCKS port=1080 error=000 client=127.0.0.1:54321 target=142.250.207.14:443 requested=www.youtube.com:443 bytes_in=1234 bytes_out=5678 text=CONNECT www.youtube.com:443
```

Daily log rotation is enabled by 3proxy. `PROXY_LOG_ROTATE_KEEP` defaults to
`30`, so the sidecar keeps the 30 most recent rotated logs.

## Notes

- The proxy is bound to `127.0.0.1:1080` on the host, not exposed publicly.
- `PROXY_AUTH_REQUIRED` defaults to `true`; create `secrets/proxy_accounts`
  before starting the container.
- `EXPRESSVPN_PROTOCOL` defaults to `lightwaytcp` for more reliable container egress.
- The SOCKS proxy starts only after ExpressVPN reports `Connected`; Network Lock
  is enabled after that so later tunnel drops fail closed.
- Set `EXPRESSVPN_LOCATION_JP`, `EXPRESSVPN_LOCATION_KR`, `EXPRESSVPN_LOCATION_HK`,
  `EXPRESSVPN_LOCATION_SG`, or `EXPRESSVPN_LOCATION_SCAN` in `.env` to pin a
  region. Always choose the exact slug from `../../docs/expressvpn-regions.md`;
  prefer `./set-location.sh <profile> <region-slug>` so undocumented location
  names are rejected.
- Keep `YTDLP_MCP_REQUIRE_PROXY=true` in the MCP config.

## Logging map (added 2026-07-06)

Per-region logs under `logs/<jp|kr|hk|sg>/`:

| File | Content | Rotation |
| --- | --- | --- |
| `access.log.YYYY.MM.DD` | 3proxy per-connection access log | daily, keep 30 (3proxy) |
| `entrypoint.log` | container boot history (survives recreation) | >5MB -> `.1` at boot |
| `connectionstate.log` | every VPN state / network lock transition, timestamped | tiny, none |
| `expressvpn-daemon.log` | ExpressVPN daemon debug log copy (~1.5MB/day) | >50MB -> `.1` |

Host-side:

- `logs/status/status-YYYY-MM.log` — 10-min snapshot of health/state/region/vpnip per container (`vpn-status-snapshot.sh`, cron `*/10`, retention ~200 days)
- `~/.hermes/logs/expressvpn-proxy-recover.log` — auto-recovery actions + failure diagnostics (`recover-expressvpn-proxies.sh`, cron `*/5`, trimmed at 5MB)

Debug logging is enabled via `EXPRESSVPN_DEBUG_LOGGING=true` (compose env, default true; set false to quiet the daemon log).
