#!/usr/bin/env bash
set -Eeuo pipefail

SOCKS_HEALTHCHECK_ADDR="${SOCKS_HEALTHCHECK_ADDR:-127.0.0.1}"
SOCKS_PORT="${SOCKS_PORT:-1080}"
SOCKS_HEALTHCHECK_USERNAME="${SOCKS_HEALTHCHECK_USERNAME:-}"
SOCKS_HEALTHCHECK_PASSWORD="${SOCKS_HEALTHCHECK_PASSWORD:-}"
SOCKS_HEALTHCHECK_PASSWORD_FILE="${SOCKS_HEALTHCHECK_PASSWORD_FILE:-}"
PROXY_AUTH_REQUIRED="${PROXY_AUTH_REQUIRED:-true}"
PROXY_ACCOUNTS_FILE="${PROXY_ACCOUNTS_FILE:-/run/secrets/expressvpn-sidecar/proxy_accounts}"
# Space-separated fallback list; a single-provider outage must not mark the
# container unhealthy. EXPRESSVPN_HEALTHCHECK_URL (singular) is honored first
# for backward compatibility.
CHECK_URLS="${EXPRESSVPN_HEALTHCHECK_URLS:-https://api.ipify.org https://ifconfig.me/ip https://icanhazip.com}"
if [[ -n "${EXPRESSVPN_HEALTHCHECK_URL:-}" ]]; then
  CHECK_URLS="${EXPRESSVPN_HEALTHCHECK_URL} ${CHECK_URLS}"
fi

is_truthy() {
  case "${1,,}" in
    1 | true | yes | y | on) return 0 ;;
    *) return 1 ;;
  esac
}

account_password_from_file() {
  local wanted_username="$1"
  local line username marker password

  [[ -f "$PROXY_ACCOUNTS_FILE" ]] || return 1

  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line//$'\r'/}"
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue

    IFS=':' read -r username marker password <<<"$line"
    if [[ "$marker" == "CL" ]]; then
      :
    else
      password="$marker"
    fi

    if [[ -z "$wanted_username" || "$username" == "$wanted_username" ]]; then
      printf '%s:%s\n' "$username" "$password"
      return 0
    fi
  done <"$PROXY_ACCOUNTS_FILE"

  return 1
}

curl_args=(
  --fail \
  --silent \
  --show-error \
  --max-time 8 \
  --socks5-hostname "${SOCKS_HEALTHCHECK_ADDR}:${SOCKS_PORT}" \
)

if is_truthy "$PROXY_AUTH_REQUIRED"; then
  if [[ -n "$SOCKS_HEALTHCHECK_PASSWORD_FILE" && -f "$SOCKS_HEALTHCHECK_PASSWORD_FILE" ]]; then
    SOCKS_HEALTHCHECK_PASSWORD="$(<"$SOCKS_HEALTHCHECK_PASSWORD_FILE")"
  fi

  if [[ -z "$SOCKS_HEALTHCHECK_PASSWORD" ]]; then
    account_entry="$(account_password_from_file "$SOCKS_HEALTHCHECK_USERNAME")"
    SOCKS_HEALTHCHECK_USERNAME="${account_entry%%:*}"
    SOCKS_HEALTHCHECK_PASSWORD="${account_entry#*:}"
  fi

  [[ -n "$SOCKS_HEALTHCHECK_USERNAME" && -n "$SOCKS_HEALTHCHECK_PASSWORD" ]]
  curl_args+=(--proxy-user "${SOCKS_HEALTHCHECK_USERNAME}:${SOCKS_HEALTHCHECK_PASSWORD}")
fi

looks_like_ip() {
  # Accept a bare IPv4 or IPv6 address anywhere in the response body so plain
  # (ifconfig.me) and JSON (ipify ?format=json) endpoints both pass.
  grep -Eq '([0-9]{1,3}\.){3}[0-9]{1,3}|([0-9A-Fa-f]{0,4}:){2,}[0-9A-Fa-f]{0,4}'
}

for url in $CHECK_URLS; do
  if response="$(curl "${curl_args[@]}" "$url" 2>/dev/null)" && looks_like_ip <<<"$response"; then
    exit 0
  fi
done

echo "healthcheck failed: no IP echo service reachable via SOCKS ${SOCKS_HEALTHCHECK_ADDR}:${SOCKS_PORT} (tried: ${CHECK_URLS})" >&2
exit 1
