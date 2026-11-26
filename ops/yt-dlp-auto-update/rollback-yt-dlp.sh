#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: rollback-yt-dlp.sh [--dry-run] [--force] [--to VERSION]

Rolls yt-dlp back to the version recorded before the last automatic update.

Environment:
  YTDLP_MCP_VENV                         Virtualenv path. Default: /opt/yt-dlp-mcp/.venv
  YTDLP_MCP_PYTHON                       Python executable. Overrides YTDLP_MCP_VENV.
  YTDLP_MCP_JOB_DB_PATH                  Optional yt-dlp-mcp jobs sqlite database.
  YTDLP_UPDATE_STATE_DIR                 Rollback state directory. Default: /var/lib/yt-dlp-mcp/yt-dlp-update
  YTDLP_UPDATE_LOCK_FILE                 Lock file. Default: /tmp/ytdlp-mcp-yt-dlp-update.lock
  YTDLP_UPDATE_IDLE_CHECK_CMD            Optional shell command. Non-zero means skip.
  YTDLP_UPDATE_SKIP_PROCESS_PATTERN      Optional pgrep -f pattern. Match means skip.
  YTDLP_UPDATE_RESTART_SERVICE           Optional systemd service to try-restart after rollback.
  YTDLP_UPDATE_RESTART_USER_SERVICE      Set to 1 for systemctl --user.
  YTDLP_UPDATE_RESTART_COMMAND           Optional custom restart command.
  YTDLP_UPDATE_RESTART_ALWAYS            Set to 1 to restart even when version did not change.
  YTDLP_ROLLBACK_VERSION                 Optional explicit rollback version.
EOF
}

log() {
  printf '%s %s\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')" "$*"
}

die() {
  log "ERROR: $*"
  exit 1
}

dry_run=0
force=0
target_version="${YTDLP_ROLLBACK_VERSION:-}"
while [[ "$#" -gt 0 ]]; do
  case "$1" in
    --dry-run)
      dry_run=1
      shift
      ;;
    --force)
      force=1
      shift
      ;;
    --to)
      shift
      [[ "$#" -gt 0 ]] || die "--to requires a version"
      target_version="$1"
      shift
      ;;
    --to=*)
      target_version="${1#--to=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      usage >&2
      die "unknown argument: $1"
      ;;
  esac
done

lock_file="${YTDLP_UPDATE_LOCK_FILE:-/tmp/ytdlp-mcp-yt-dlp-update.lock}"
if command -v flock >/dev/null 2>&1; then
  exec 9>"$lock_file"
  if ! flock -n 9; then
    log "another updater is already running; skipping"
    exit 0
  fi
else
  lock_dir="${lock_file}.d"
  if ! mkdir "$lock_dir" 2>/dev/null; then
    log "another updater is already running; skipping"
    exit 0
  fi
  trap 'rmdir "$lock_dir"' EXIT
fi

venv="${YTDLP_MCP_VENV:-/opt/yt-dlp-mcp/.venv}"
python_bin="${YTDLP_MCP_PYTHON:-$venv/bin/python}"
state_dir="${YTDLP_UPDATE_STATE_DIR:-/var/lib/yt-dlp-mcp/yt-dlp-update}"
state_file="$state_dir/last-update.env"

[[ -x "$python_bin" ]] || die "python is not executable: $python_bin"

if [[ -z "$target_version" ]]; then
  [[ -f "$state_file" ]] || die "rollback state not found: $state_file"
  # shellcheck disable=SC1090
  source "$state_file"
  target_version="${PREVIOUS_VERSION:-}"
fi

[[ -n "$target_version" ]] || die "rollback target version is empty"
[[ "$target_version" != "not-installed" ]] || die "previous state says yt-dlp was not installed"
if [[ ! "$target_version" =~ ^[0-9A-Za-z_.!+-]+$ ]]; then
  die "unsupported yt-dlp version string: $target_version"
fi

if [[ "$force" != 1 ]]; then
  if [[ -n "${YTDLP_UPDATE_IDLE_CHECK_CMD:-}" ]]; then
    if ! bash -lc "$YTDLP_UPDATE_IDLE_CHECK_CMD"; then
      log "idle check command returned non-zero; skipping"
      exit 0
    fi
  fi

  if [[ -n "${YTDLP_UPDATE_SKIP_PROCESS_PATTERN:-}" ]]; then
    if pgrep -af "$YTDLP_UPDATE_SKIP_PROCESS_PATTERN" >/dev/null; then
      log "matching process is active; skipping"
      exit 0
    fi
  fi

  if [[ -n "${YTDLP_MCP_JOB_DB_PATH:-}" && -f "$YTDLP_MCP_JOB_DB_PATH" ]]; then
    active_jobs="$("$python_bin" - "$YTDLP_MCP_JOB_DB_PATH" <<'PY'
import sqlite3
import sys

path = sys.argv[1]
try:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        count = connection.execute(
            "SELECT count(*) FROM jobs WHERE status IN ('queued', 'running')"
        ).fetchone()[0]
    finally:
        connection.close()
except sqlite3.Error as exc:
    print(f"warning: could not inspect job database: {exc}", file=sys.stderr)
    count = 0
print(count)
PY
)"
    if [[ "$active_jobs" != "0" ]]; then
      log "yt-dlp-mcp has $active_jobs queued/running job(s); skipping"
      exit 0
    fi
  fi
fi

version_before="$("$python_bin" -m yt_dlp --version 2>/dev/null || true)"
if [[ -z "$version_before" ]]; then
  version_before="not-installed"
fi
log "current yt-dlp version: $version_before"
log "rollback target version: $target_version"

if [[ "$dry_run" == 1 ]]; then
  log "dry run: would run pip install yt-dlp==$target_version"
  exit 0
fi

"$python_bin" -m pip install \
  --disable-pip-version-check \
  "yt-dlp==$target_version"

version_after="$("$python_bin" -m yt_dlp --version)"
log "rolled back yt-dlp version: $version_after"

if [[ "$version_after" != "$target_version" ]]; then
  die "rollback finished with unexpected version: $version_after"
fi

mkdir -p "$state_dir"
tmp_state="$(mktemp "$state_dir/last-rollback.env.XXXXXX")"
{
  printf 'ROLLED_BACK_FROM=%q\n' "$version_before"
  printf 'ROLLED_BACK_TO=%q\n' "$version_after"
  printf 'ROLLED_BACK_AT=%q\n' "$(date '+%Y-%m-%dT%H:%M:%S%z')"
  printf 'PYTHON_BIN=%q\n' "$python_bin"
} >"$tmp_state"
chmod 0600 "$tmp_state"
mv "$tmp_state" "$state_dir/last-rollback.env"

if [[ "$version_before" == "$version_after" && "${YTDLP_UPDATE_RESTART_ALWAYS:-0}" != 1 ]]; then
  log "version unchanged; restart not needed"
  exit 0
fi

if [[ -n "${YTDLP_UPDATE_RESTART_COMMAND:-}" ]]; then
  log "running custom restart command"
  bash -lc "$YTDLP_UPDATE_RESTART_COMMAND"
elif [[ -n "${YTDLP_UPDATE_RESTART_SERVICE:-}" ]]; then
  command -v systemctl >/dev/null || die "systemctl not found; set YTDLP_UPDATE_RESTART_COMMAND instead"
  if [[ "${YTDLP_UPDATE_RESTART_USER_SERVICE:-0}" == 1 ]]; then
    log "restarting user service: $YTDLP_UPDATE_RESTART_SERVICE"
    systemctl --user try-restart "$YTDLP_UPDATE_RESTART_SERVICE"
  else
    log "restarting system service: $YTDLP_UPDATE_RESTART_SERVICE"
    systemctl try-restart "$YTDLP_UPDATE_RESTART_SERVICE"
  fi
else
  log "no restart configured; rollback applies when Hermes/MCP starts a fresh process"
fi
