#!/usr/bin/env bash
set -Eeuo pipefail

SOCKS_HEALTHCHECK_ADDR="${SOCKS_HEALTHCHECK_ADDR:-127.0.0.1}"
SOCKS_PORT="${SOCKS_PORT:-1080}"
SOCKS_HEALTHCHECK_USERNAME="${SOCKS_HEALTHCHECK_USERNAME:-}"
SOCKS_HEALTHCHECK_PASSWORD="${SOCKS_HEALTHCHECK_PASSWORD:-}"
SOCKS_HEALTHCHECK_PASSWORD_FILE="${SOCKS_HEALTHCHECK_PASSWORD_FILE:-}"
PROXY_AUTH_REQUIRED="${PROXY_AUTH_REQUIRED:-true}"
PROXY_ACCOUNTS_FILE="${PROXY_ACCOUNTS_FILE:-/run/secrets/expressvpn-sidecar/proxy_accounts}"
CHECK_URL="${EXPRESSVPN_HEALTHCHECK_URL:-https://api.ipify.org?format=json}"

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
  --max-time 10 \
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

curl "${curl_args[@]}" "$CHECK_URL" | grep -q '"ip"'
