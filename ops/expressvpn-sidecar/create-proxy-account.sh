#!/usr/bin/env bash
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ACCOUNTS_FILE="${PROXY_ACCOUNTS_FILE:-${SCRIPT_DIR}/secrets/proxy_accounts}"
USERNAME="${1:-}"
PASSWORD="${2:-}"

usage() {
  printf 'Usage: %s <username> [password]\n' "$(basename "$0")" >&2
}

generate_password() {
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -base64 32 | tr '+/' '-_' | tr -d '=\n' | cut -c1-32
    return
  fi
  LC_ALL=C tr -dc 'A-Za-z0-9_.-' </dev/urandom | head -c 32
}

if [[ -z "$USERNAME" ]]; then
  usage
  exit 64
fi

if [[ ! "$USERNAME" =~ ^[A-Za-z0-9_.@-]+$ ]]; then
  printf 'Invalid username: %s\n' "$USERNAME" >&2
  printf 'Allowed characters: A-Z a-z 0-9 _ . @ -\n' >&2
  exit 64
fi

if [[ -z "$PASSWORD" ]]; then
  PASSWORD="$(generate_password)"
fi

if [[ "$PASSWORD" == *:* ]]; then
  printf "Invalid password: ':' is not supported by this account file format\n" >&2
  exit 64
fi

install -d -m 700 "$(dirname "$ACCOUNTS_FILE")"
touch "$ACCOUNTS_FILE"
chmod 600 "$ACCOUNTS_FILE"

tmp_file="$(mktemp)"
trap 'rm -f "$tmp_file"' EXIT

if [[ -s "$ACCOUNTS_FILE" ]]; then
  awk -F: -v user="$USERNAME" '$1 != user { print }' "$ACCOUNTS_FILE" >"$tmp_file"
fi

printf '%s:%s\n' "$USERNAME" "$PASSWORD" >>"$tmp_file"
cat "$tmp_file" >"$ACCOUNTS_FILE"
chmod 600 "$ACCOUNTS_FILE"

printf 'Updated %s\n' "$ACCOUNTS_FILE"
printf 'Proxy URL: socks5h://%s:%s@127.0.0.1:1080\n' "$USERNAME" "$PASSWORD"
