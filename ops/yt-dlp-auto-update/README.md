# yt-dlp Auto Update

This installs a server-side `systemd` timer that upgrades the `yt-dlp` package
inside the Python environment used by the yt-dlp MCP server. It is intended for
the Hermes host, not for local development machines.

The default timer runs at 04:20 server-local time with up to 30 minutes of
jitter. Missed runs are not replayed at boot, so updates stay in the quiet
window. If `YTDLP_MCP_JOB_DB_PATH` points at the MCP job database and any job is
`queued` or `running`, the updater skips the run instead of restarting Hermes
mid-download.

## Install

Assumptions in the unit files:

- Repo path on the server: `/opt/yt-dlp-mcp`
- Python venv: `/opt/yt-dlp-mcp/.venv`
- Hermes service: `hermes-agent.service`

Adjust the paths if the server uses different names.

For a system service, this updater runs as root by default so it can restart the
Hermes unit. Keep the venv under a root-managed path such as `/opt/yt-dlp-mcp`.
If Hermes is a user service, install this as a user timer instead.

```bash
cd /opt/yt-dlp-mcp

sudo chmod 0755 ops/yt-dlp-auto-update/update-yt-dlp.sh
sudo chmod 0755 ops/yt-dlp-auto-update/rollback-yt-dlp.sh

sudo install -m 0644 \
  ops/yt-dlp-auto-update/ytdlp-mcp-yt-dlp-update.service \
  /etc/systemd/system/ytdlp-mcp-yt-dlp-update.service

sudo install -m 0644 \
  ops/yt-dlp-auto-update/ytdlp-mcp-yt-dlp-update.timer \
  /etc/systemd/system/ytdlp-mcp-yt-dlp-update.timer

sudo install -m 0644 \
  ops/yt-dlp-auto-update/ytdlp-mcp-yt-dlp-update.env.example \
  /etc/ytdlp-mcp-yt-dlp-update.env
```

Edit `/etc/ytdlp-mcp-yt-dlp-update.env` so it matches the Hermes server:

```bash
sudoedit /etc/ytdlp-mcp-yt-dlp-update.env
```

Then enable the timer:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now ytdlp-mcp-yt-dlp-update.timer
systemctl list-timers ytdlp-mcp-yt-dlp-update.timer
```

## Verify

Run the script directly without changing anything:

```bash
sudo env $(grep -v '^#' /etc/ytdlp-mcp-yt-dlp-update.env | xargs) \
  /opt/yt-dlp-mcp/ops/yt-dlp-auto-update/update-yt-dlp.sh --dry-run
```

Then run one real update pass and inspect the logs:

```bash
sudo systemctl start ytdlp-mcp-yt-dlp-update.service
sudo journalctl -u ytdlp-mcp-yt-dlp-update.service -n 80 --no-pager
```

## Roll Back

Each successful version change records the previous `yt-dlp` version in
`YTDLP_UPDATE_STATE_DIR`, which defaults to
`/var/lib/yt-dlp-mcp/yt-dlp-update`.

If the new `yt-dlp` release causes problems, roll back to the version used
before the last automatic update:

```bash
sudo env $(grep -v '^#' /etc/ytdlp-mcp-yt-dlp-update.env | xargs) \
  /opt/yt-dlp-mcp/ops/yt-dlp-auto-update/rollback-yt-dlp.sh
```

To preview the target without changing anything:

```bash
sudo env $(grep -v '^#' /etc/ytdlp-mcp-yt-dlp-update.env | xargs) \
  /opt/yt-dlp-mcp/ops/yt-dlp-auto-update/rollback-yt-dlp.sh --dry-run
```

To roll back to a specific known-good version:

```bash
sudo env $(grep -v '^#' /etc/ytdlp-mcp-yt-dlp-update.env | xargs) \
  /opt/yt-dlp-mcp/ops/yt-dlp-auto-update/rollback-yt-dlp.sh --to 2026.03.17
```

## Notes

- The default package source is the stable `yt-dlp` package available to `pip`.
- A changed package only affects an already-running MCP process after Hermes or
  the MCP process restarts.
- `systemctl try-restart` is used, so an inactive Hermes service is not started
  just because the updater ran.
- If Hermes is a user service, install the unit files under
  `~/.config/systemd/user/`, set `YTDLP_UPDATE_RESTART_USER_SERVICE=1`, and use
  `systemctl --user` for `daemon-reload` and timer commands.
