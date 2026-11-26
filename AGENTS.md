# Repository Instructions

## ExpressVPN Location Changes

- Before changing the ExpressVPN sidecar location, read `docs/expressvpn-regions.md`.
- Use the exact region slug from `docs/expressvpn-regions.md` for `EXPRESSVPN_LOCATION` and MCP egress profile `region` metadata.
- Prefer `ops/expressvpn-sidecar/set-location.sh <profile> <region-slug>` instead of editing `.env` by hand.
- After a location change, recreate/restart the sidecar, update the MCP profile `country` and `country_code`, restart Hermes if needed, then verify with `verify_egress_profile`.
