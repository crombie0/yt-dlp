#!/usr/bin/env bash
set -euo pipefail

LOG_FILE=/home/crombie/.hermes/logs/expressvpn-proxy-recover.log
JOBS_DB=/home/crombie/.hermes/mcp-cache/yt-dlp/jobs.sqlite3
# Containers report "starting" until a health probe succeeds; with the sidecar
# healthcheck at interval=90s / start_period=300s a freshly (re)started
# container can sit in "starting" for several minutes. Restarting it then
# would loop forever, so give new containers this long before intervening.
STARTING_GRACE_SECONDS="${RECOVER_STARTING_GRACE_SECONDS:-600}"
CONTAINERS=(
  expressvpn-proxy
  expressvpn-proxy-kr
  expressvpn-proxy-hk
  expressvpn-proxy-sg
)

mkdir -p "$(dirname "$LOG_FILE")"

log() {
  printf '%s %s\n' "$(date '+%F %T %Z')" "$*" >> "$LOG_FILE"
}

log_block() {
  sed 's/[[:cntrl:]]//g' | sed -E 's/(password|token|secret|auth)[^ ]*/REDACTED/Ig' >> "$LOG_FILE"
}

active_jobs() {
  if [[ ! -f "$JOBS_DB" ]]; then
    printf '0\n'
    return
  fi

  python3 - "$JOBS_DB" <<'PY'
import sqlite3, sys
try:
    con = sqlite3.connect(sys.argv[1], timeout=2)
    count = con.execute(
        "select count(*) from jobs where status in ('queued', 'running')"
    ).fetchone()[0]
except Exception:
    count = 0
print(count)
PY
}

diagnose_container() {
  local container="$1"

  log "diagnose $container: docker health"
  docker inspect --format='{{json .State.Health}}' "$container" 2>&1 \
    | python3 -m json.tool 2>&1 \
    | tail -n 120 \
    | log_block || true

  log "diagnose $container: process/route/status/healthcheck"
  docker exec "$container" bash -lc '
    echo "[process]"
    pgrep -a "3proxy|expressvpn" || true
    echo "[route]"
    ip route | sed -n "1,60p" || true
    echo "[expressvpnctl status]"
    timeout 8s expressvpnctl --timeout 5 status 2>&1 || true
    echo "[healthcheck]"
    timeout 12s /usr/local/bin/expressvpn-sidecar-healthcheck 2>&1
    echo "healthcheck_rc=$?"
  ' 2>&1 | log_block || true
}

bad_containers=()
for container in "${CONTAINERS[@]}"; do
  health="$(
    docker inspect \
      --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
      "$container" 2>/dev/null || true
  )"
  if [[ "$health" == "healthy" ]]; then
    continue
  fi

  if [[ "$health" == "starting" ]]; then
    started_at="$(docker inspect --format='{{.State.StartedAt}}' "$container" 2>/dev/null || true)"
    if [[ -n "$started_at" ]]; then
      uptime=$(( $(date +%s) - $(date -d "$started_at" +%s) ))
      if (( uptime < STARTING_GRACE_SECONDS )); then
        log "skip $container; still starting (${uptime}s < ${STARTING_GRACE_SECONDS}s grace)"
        continue
      fi
    fi
  fi

  bad_containers+=("$container:$health")
done

if [[ "${#bad_containers[@]}" -eq 0 ]]; then
  exit 0
fi

running="$(active_jobs)"
if [[ "$running" != "0" ]]; then
  log "skip restart; active yt-dlp jobs=$running; bad=${bad_containers[*]}"
  for item in "${bad_containers[@]}"; do
    diagnose_container "${item%%:*}"
  done
  exit 0
fi

for item in "${bad_containers[@]}"; do
  container="${item%%:*}"
  health="${item#*:}"
  diagnose_container "$container"
  log "restart $container; health=$health"
  docker restart "$container" >/dev/null
done
