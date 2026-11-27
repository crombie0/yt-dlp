#!/usr/bin/env bash
# Periodic one-line status snapshot per VPN sidecar container so that when
# something breaks there is a record of what the fleet looked like before.
# All values come from docker / the local daemon socket; no external requests.
# Deliberately no `set -e`: one hung container must not block the others.
set -uo pipefail

SNAP_DIR="${SNAPSHOT_DIR:-/home/crombie/expressvpn-sidecar/logs/status}"
RECOVER_LOG=/home/crombie/.hermes/logs/expressvpn-proxy-recover.log
CONTAINERS=(
  expressvpn-proxy
  expressvpn-proxy-kr
  expressvpn-proxy-hk
  expressvpn-proxy-sg
)
RETENTION_DAYS="${SNAPSHOT_RETENTION_DAYS:-200}"

mkdir -p "$SNAP_DIR"
snap_file="${SNAP_DIR}/status-$(date +%Y-%m).log"
ts="$(date -Is)"

ctl_get() {
  local container="$1" key="$2" value
  value="$(timeout 12 docker exec "$container" \
    expressvpnctl --timeout 8 get "$key" 2>/dev/null | tail -n 1)"
  value="${value:-?}"
  printf '%s' "${value// /_}"
}

for c in "${CONTAINERS[@]}"; do
  meta="$(docker inspect "$c" --format \
    '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}} restarts={{.RestartCount}} started={{.State.StartedAt}}' \
    2>/dev/null)"
  if [[ -z "$meta" ]]; then
    printf '%s %s inspect-failed (container missing?)\n' "$ts" "$c" >>"$snap_file"
    continue
  fi

  printf '%s %s health=%s state=%s region=%s vpnip=%s pubip=%s\n' \
    "$ts" "$c" "$meta" \
    "$(ctl_get "$c" connectionstate)" \
    "$(ctl_get "$c" region)" \
    "$(ctl_get "$c" vpnip)" \
    "$(ctl_get "$c" pubip)" \
    >>"$snap_file"
done

# Housekeeping: drop old monthly snapshots; keep the recover log bounded
# (it has no logrotate entry and its diagnose blocks can be large).
find "$SNAP_DIR" -name 'status-*.log' -type f -mtime +"$RETENTION_DAYS" -delete 2>/dev/null || true
if [[ -f "$RECOVER_LOG" && "$(stat -c %s "$RECOVER_LOG" 2>/dev/null || echo 0)" -gt 5242880 ]]; then
  tail -n 4000 "$RECOVER_LOG" >"${RECOVER_LOG}.tmp" && mv -f "${RECOVER_LOG}.tmp" "$RECOVER_LOG"
fi
