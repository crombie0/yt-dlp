#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
REGIONS_DOC="${EXPRESSVPN_REGIONS_DOC:-$REPO_ROOT/docs/expressvpn-regions.md}"
SIDECAR_DIR="${EXPRESSVPN_SIDECAR_DIR:-$SCRIPT_DIR}"
ENV_FILE="$SIDECAR_DIR/.env"

usage() {
  cat <<'USAGE'
Usage:
  set-location.sh <profile> <region-slug>
  set-location.sh <region-slug>  # shorthand for jp

Examples:
  set-location.sh jp japan-tokyo
  set-location.sh kr south-korea-2
  set-location.sh hk hong-kong-1
  set-location.sh sg singapore-cbd
  set-location.sh scan japan-tokyo

The region slug must exist in docs/expressvpn-regions.md.
Set EXPRESSVPN_SIDECAR_DIR to update a deployed sidecar directory.
USAGE
}

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi

profile="${1:-}"
location="${2:-}"
if [[ -z "$location" ]]; then
  location="$profile"
  profile="jp"
fi

if [[ -z "$location" ]]; then
  usage >&2
  exit 2
fi

case "$profile" in
  jp) env_key="EXPRESSVPN_LOCATION_JP" ;;
  kr) env_key="EXPRESSVPN_LOCATION_KR" ;;
  hk) env_key="EXPRESSVPN_LOCATION_HK" ;;
  sg) env_key="EXPRESSVPN_LOCATION_SG" ;;
  scan) env_key="EXPRESSVPN_LOCATION_SCAN" ;;
  *)
    echo "Unknown VPN profile: $profile" >&2
    echo "Supported profiles: jp, kr, hk, sg, scan" >&2
    exit 2
    ;;
esac

if [[ ! -f "$REGIONS_DOC" ]]; then
  echo "Region document not found: $REGIONS_DOC" >&2
  exit 1
fi

if ! grep -Fxq "$location" "$REGIONS_DOC"; then
  echo "Unknown ExpressVPN region slug: $location" >&2
  echo "Choose a value from: $REGIONS_DOC" >&2
  exit 1
fi

mkdir -p "$SIDECAR_DIR"
tmp="$(mktemp)"
if [[ -f "$ENV_FILE" ]]; then
  awk -v env_key="$env_key" -v location="$location" '
    BEGIN { updated = 0 }
    $0 ~ "^" env_key "=" {
      print env_key "=" location
      updated = 1
      next
    }
    { print }
    END {
      if (!updated) {
        print env_key "=" location
      }
    }
  ' "$ENV_FILE" >"$tmp"
else
  printf '%s=%s\n' "$env_key" "$location" >"$tmp"
fi

install -m 600 "$tmp" "$ENV_FILE"
rm -f "$tmp"
echo "Set $env_key=$location in $ENV_FILE"
