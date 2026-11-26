#!/usr/bin/env bash
set -Eeuo pipefail

INSTALLER_DIR="${EXPRESSVPN_INSTALLER_DIR:-/installer}"
ACTIVATION_CODE_FILE="${EXPRESSVPN_ACTIVATION_CODE_FILE:-/run/secrets/expressvpn_activation_code}"
LOCATION="${EXPRESSVPN_LOCATION:-}"
PROTOCOL="${EXPRESSVPN_PROTOCOL:-lightwaytcp}"
DEDICATED_IP="${EXPRESSVPN_DEDICATED_IP:-false}"
DEDICATED_IP_ACCESS_CODE_FILE="${EXPRESSVPN_DEDICATED_IP_ACCESS_CODE_FILE:-/run/secrets/expressvpn-sidecar/dedicated_ip_access_code}"
DEDICATED_IP_UNLOCK_TIMEOUT="${EXPRESSVPN_DEDICATED_IP_UNLOCK_TIMEOUT:-45}"
DEDICATED_IP_READY_TIMEOUT="${EXPRESSVPN_DEDICATED_IP_READY_TIMEOUT:-1200}"
SOCKS_LISTEN_ADDR="${SOCKS_LISTEN_ADDR:-0.0.0.0}"
SOCKS_PORT="${SOCKS_PORT:-1080}"
PROXY_AUTH_REQUIRED="${PROXY_AUTH_REQUIRED:-true}"
PROXY_ACCOUNTS_FILE="${PROXY_ACCOUNTS_FILE:-/run/secrets/expressvpn-sidecar/proxy_accounts}"
PROXY_RUNTIME_DIR="${PROXY_RUNTIME_DIR:-/run/expressvpn-sidecar}"
PROXY_CONFIG_PATH="${PROXY_CONFIG_PATH:-${PROXY_RUNTIME_DIR}/3proxy.cfg}"
PROXY_USERS_PATH="${PROXY_USERS_PATH:-${PROXY_RUNTIME_DIR}/3proxy.users}"
PROXY_LOG_DIR="${PROXY_LOG_DIR:-/var/log/vpn-proxy}"
PROXY_LOG_FILE="${PROXY_LOG_FILE:-${PROXY_LOG_DIR}/access.log}"
PROXY_LOG_ROTATION="${PROXY_LOG_ROTATION:-D}"
PROXY_LOG_ROTATE_KEEP="${PROXY_LOG_ROTATE_KEEP:-30}"
CTL_TIMEOUT="${EXPRESSVPN_CTL_TIMEOUT:-30}"
CONNECT_TIMEOUT="${EXPRESSVPN_CONNECT_TIMEOUT:-240}"
NETWORK_LOCK_ENABLE_TIMEOUT="${EXPRESSVPN_NETWORK_LOCK_ENABLE_TIMEOUT:-15}"
NETWORK_LOCK_REQUIRED="${EXPRESSVPN_REQUIRE_NETWORK_LOCK:-false}"
NETWORK_LOCK_READY_FILE="${EXPRESSVPN_NETWORK_LOCK_READY_FILE:-/var/lib/expressvpn-sidecar/network-lock-ready}"

log() {
  printf '[expressvpn-sidecar] %s\n' "$*"
}

ensure_tun() {
  if [[ ! -c /dev/net/tun ]]; then
    log "missing /dev/net/tun; run with devices: /dev/net/tun:/dev/net/tun"
    exit 1
  fi
}

find_installer() {
  find "$INSTALLER_DIR" -maxdepth 1 -type f -iname 'expressvpn-linux*.run' | sort -V | tail -n 1
}

install_expressvpn() {
  if command -v expressvpnctl >/dev/null 2>&1; then
    return
  fi

  local installer
  installer="$(find_installer || true)"
  if [[ -z "$installer" ]]; then
    log "ExpressVPN installer not found in $INSTALLER_DIR"
    log "Place the official Linux Universal Installer at $INSTALLER_DIR/expressvpn-linux-*.run"
    exit 78
  fi

  log "installing ExpressVPN from $installer"
  sh "$installer" --accept --quiet --noprogress -- --no-gui --sysvinit
}

expressvpnctl_ok() {
  local output
  if ! output="$(expressvpnctl --timeout "$CTL_TIMEOUT" "$@" 2>&1)"; then
    printf '%s\n' "$output"
    return 1
  fi
  if grep -qi 'Timed out after' <<<"$output"; then
    printf '%s\n' "$output"
    return 1
  fi
  printf '%s\n' "$output"
}

is_truthy() {
  case "${1,,}" in
    1 | true | yes | y | on) return 0 ;;
    *) return 1 ;;
  esac
}

render_proxy_users() {
  install -d -m 700 "$PROXY_RUNTIME_DIR"
  : >"$PROXY_USERS_PATH"
  chmod 600 "$PROXY_USERS_PATH"

  if [[ ! -f "$PROXY_ACCOUNTS_FILE" ]]; then
    if is_truthy "$PROXY_AUTH_REQUIRED"; then
      log "proxy account file not found: $PROXY_ACCOUNTS_FILE"
      log "create it with one user:password entry per MCP before starting the sidecar"
      exit 78
    fi
    return
  fi

  local line username marker password count=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line//$'\r'/}"
    [[ -z "$line" || "$line" =~ ^[[:space:]]*# ]] && continue

    IFS=':' read -r username marker password <<<"$line"
    if [[ "$marker" == "CL" ]]; then
      :
    else
      password="$marker"
      marker="CL"
    fi

    if [[ -z "$username" || -z "$password" ]]; then
      log "invalid proxy account entry; expected user:password or user:CL:password"
      exit 78
    fi
    if [[ ! "$username" =~ ^[A-Za-z0-9_.@-]+$ ]]; then
      log "invalid proxy account username: $username"
      exit 78
    fi
    if [[ "$password" == *:* ]]; then
      log "invalid proxy account password for $username: ':' is not supported"
      exit 78
    fi

    printf '%s:CL:%s\n' "$username" "$password" >>"$PROXY_USERS_PATH"
    count=$((count + 1))
  done <"$PROXY_ACCOUNTS_FILE"

  if is_truthy "$PROXY_AUTH_REQUIRED" && [[ "$count" -eq 0 ]]; then
    log "proxy auth is required but no accounts were found in $PROXY_ACCOUNTS_FILE"
    exit 78
  fi

  log "loaded ${count} proxy account(s)"
}

render_proxy_config() {
  install -d -m 700 "$PROXY_RUNTIME_DIR"
  install -d -m 755 "$PROXY_LOG_DIR"
  touch "$PROXY_LOG_FILE"

  {
    printf 'nscache 65536\n'
    printf 'timeouts 1 5 30 60 180 1800 15 60\n'
    printf 'log %s %s\n' "$PROXY_LOG_FILE" "$PROXY_LOG_ROTATION"
    printf 'rotate %s\n' "$PROXY_LOG_ROTATE_KEEP"
    printf 'logformat "L%%Y-%%m-%%dT%%H:%%M:%%S.%%.%%z user=%%U service=%%N port=%%p error=%%E client=%%C:%%c target=%%R:%%r requested=%%n:%%q bytes_in=%%I bytes_out=%%O text=%%T"\n'
    if is_truthy "$PROXY_AUTH_REQUIRED"; then
      printf 'users $%s\n' "$PROXY_USERS_PATH"
      printf 'auth strong\n'
    else
      printf 'auth none\n'
    fi
    printf 'allow *\n'
    printf 'socks -i%s -p%s\n' "$SOCKS_LISTEN_ADDR" "$SOCKS_PORT"
  } >"$PROXY_CONFIG_PATH"

  chmod 600 "$PROXY_CONFIG_PATH"
}

vpn_tunnel_ready() {
  ip route | grep -Eq '^0\.0\.0\.0/1 .* dev tun[0-9]+'
  ip route | grep -Eq '^128\.0\.0\.0/1 .* dev tun[0-9]+'
}

network_lock_enabled() {
  local output
  if ! output="$(expressvpnctl --timeout "$CTL_TIMEOUT" get networklock 2>&1)"; then
    return 1
  fi
  grep -Fxiq 'true' <<<"$output"
}

clear_network_lock_marker() {
  rm -f "$NETWORK_LOCK_READY_FILE"
}

write_network_lock_marker() {
  install -d -m 700 "$(dirname "$NETWORK_LOCK_READY_FILE")"
  umask 077
  {
    printf 'networklock=true\n'
    printf 'ready_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  } >"$NETWORK_LOCK_READY_FILE"
}

start_expressvpn_daemon() {
  local service_name=""
  if [[ -f /etc/init.d/expressvpn-service ]]; then
    service_name="expressvpn-service"
  elif [[ -f /etc/init.d/expressvpn ]]; then
    service_name="expressvpn"
  else
    log "ExpressVPN init script not found"
    exit 1
  fi

  log "starting ExpressVPN daemon via ${service_name}"
  service "$service_name" stop >/dev/null 2>&1 || true
  service "$service_name" start

  for _ in $(seq 1 30); do
    if expressvpnctl_ok status >/tmp/expressvpn-status 2>&1; then
      return
    fi
    sleep 1
  done

  log "ExpressVPN daemon did not become ready"
  sed -n '1,120p' /tmp/expressvpn-status || true
  exit 1
}

login_expressvpn() {
  if [[ ! -f "$ACTIVATION_CODE_FILE" ]]; then
    log "activation code file not found: $ACTIVATION_CODE_FILE"
    exit 78
  fi
  if [[ -w "$ACTIVATION_CODE_FILE" ]]; then
    chmod 600 "$ACTIVATION_CODE_FILE" || true
  fi

  if expressvpnctl_ok status >/tmp/expressvpn-status 2>&1; then
    if ! grep -qi 'not.*logged\|sign.*in\|login' /tmp/expressvpn-status; then
      log "ExpressVPN appears to be logged in"
      return
    fi
  fi

  log "logging in with activation code file"
  expressvpnctl_ok login "$ACTIVATION_CODE_FILE"
}

dedicated_ip_available() {
  if expressvpnctl_ok dedicatedip ip >/tmp/expressvpn-dedicated-ip 2>&1; then
    return 0
  fi
  return 1
}

wait_for_dedicated_ip() {
  local waited=0
  while [[ "$waited" -lt "$DEDICATED_IP_READY_TIMEOUT" ]]; do
    if dedicated_ip_available; then
      return 0
    fi
    sleep 5
    waited=$((waited + 5))
  done
  return 1
}

setup_dedicated_ip() {
  if ! is_truthy "$DEDICATED_IP"; then
    return
  fi

  log "dedicated IP mode enabled"
  if dedicated_ip_available; then
    log "dedicated IP is already unlocked"
    return
  fi

  if [[ -f "$DEDICATED_IP_ACCESS_CODE_FILE" && -w "$DEDICATED_IP_ACCESS_CODE_FILE" ]]; then
    chmod 600 "$DEDICATED_IP_ACCESS_CODE_FILE" || true
  fi

  log "attempting dedicated IP unlock"
  if ! timeout "${DEDICATED_IP_UNLOCK_TIMEOUT}s" \
    expressvpnctl --timeout "$CTL_TIMEOUT" dedicatedip unlock \
    </dev/null >/tmp/expressvpn-dedicated-ip-unlock 2>&1; then
    log "dedicated IP unlock did not complete in headless CLI mode"
    sed -n '1,80p' /tmp/expressvpn-dedicated-ip-unlock || true
    log "the current ExpressVPN CLI exposes unlock without a non-interactive access-code argument"
    log "if ExpressVPN requires GUI unlock for this account, unlock once in a Linux app session and reuse the dedicated profile state"
    exit 78
  fi

  log "waiting for dedicated IP to become available"
  if ! wait_for_dedicated_ip; then
    log "dedicated IP did not become available within ${DEDICATED_IP_READY_TIMEOUT}s"
    sed -n '1,80p' /tmp/expressvpn-dedicated-ip || true
    exit 1
  fi
}

connect_expressvpn() {
  clear_network_lock_marker
  log "enabling background mode"
  expressvpnctl_ok background enable || true

  # Keep Network Lock off until the tunnel is established. In container
  # namespaces, enabling it too early can block ExpressVPN's own token refresh.
  log "temporarily disabling network lock for connection setup"
  expressvpnctl_ok set networklock false || true

  if [[ -n "$PROTOCOL" ]]; then
    log "setting protocol: $PROTOCOL"
    expressvpnctl_ok set protocol "$PROTOCOL" || true
  fi

  if [[ -n "$LOCATION" ]]; then
    log "connecting to location: $LOCATION"
    expressvpnctl_ok connect "$LOCATION"
  elif is_truthy "$DEDICATED_IP"; then
    log "connecting to dedicated IP/default location"
    expressvpnctl_ok connect
  else
    log "connecting to smart/recent location"
    expressvpnctl_ok connect
  fi

  log "waiting for VPN connection"
  for _ in $(seq 1 "$CONNECT_TIMEOUT"); do
    if vpn_tunnel_ready; then
      log "VPN connected"
      log "enabling network lock"
      if ! timeout "${NETWORK_LOCK_ENABLE_TIMEOUT}s" \
        expressvpnctl --timeout "$CTL_TIMEOUT" set networklock true >/tmp/expressvpn-networklock 2>&1; then
        log "network lock enable did not complete; continuing with VPN tunnel active"
        sed -n '1,80p' /tmp/expressvpn-networklock || true
        if is_truthy "$NETWORK_LOCK_REQUIRED"; then
          log "network lock is required for this sidecar; refusing to start"
          exit 1
        fi
      elif network_lock_enabled; then
        write_network_lock_marker
        log "network lock enabled"
      else
        log "network lock did not report enabled after configuration"
        if is_truthy "$NETWORK_LOCK_REQUIRED"; then
          log "network lock is required for this sidecar; refusing to start"
          exit 1
        fi
      fi
      return
    fi
    sleep 1
  done

  log "VPN did not connect within ${CONNECT_TIMEOUT}s"
  ip route || true
  exit 1
}

start_proxy() {
  render_proxy_users
  render_proxy_config
  log "starting SOCKS5 proxy on ${SOCKS_LISTEN_ADDR}:${SOCKS_PORT}"
  exec 3proxy "$PROXY_CONFIG_PATH"
}

ensure_tun
install_expressvpn
start_expressvpn_daemon
login_expressvpn
setup_dedicated_ip
connect_expressvpn
start_proxy
