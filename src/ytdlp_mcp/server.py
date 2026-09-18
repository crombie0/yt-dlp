from __future__ import annotations

import argparse
import ipaddress
import json
import time
from pathlib import Path
from typing import Any

from .artifacts import build_artifact_manifest
from .artifacts import preview_artifact as preview_artifact_payload
from .config import load_configured_policy
from .download_archive import archive_summary
from .egress import get_egress_status as build_egress_status
from .egress import list_egress_profiles as build_egress_profiles
from .egress import test_egress_ip as test_egress_ip_request
from .egress_config import activate_profile_in_config
from .egress_health import EgressHealthStore, classify_failure
from .egress_rotation import recommend_egress_profile as build_egress_recommendation
from .egress_selection import select_request_egress
from .egress_templates import (
    get_egress_template as get_egress_template_payload,
)
from .egress_templates import (
    list_egress_templates as list_egress_templates_payload,
)
from .egress_templates import (
    render_profile_from_template as render_egress_profile_template_payload,
)
from .errors import DependencyError, PolicyError, to_error_payload
from .jobs import JobStore
from .options import suggest_format as suggest_format_goal
from .policy import Policy, normalize_country_code, normalize_country_name
from .preflight import build_download_preflight
from .service import YtdlpService


def create_server(
    policy: Policy | None = None,
    *,
    config_source: dict[str, Any] | None = None,
) -> Any:
    try:
        from mcp.server.fastmcp import FastMCP
        from mcp.types import ToolAnnotations
    except ModuleNotFoundError as exc:
        raise DependencyError(
            "mcp is not installed. Install with: python -m pip install -e '.[dev]'",
            detail=str(exc),
        ) from exc

    loaded_config = None if policy else load_configured_policy()
    effective_policy = policy or loaded_config.policy
    effective_config_source = config_source or (
        loaded_config.source if loaded_config else {"config_loaded": False, "injected_policy": True}
    )
    egress_health = (
        EgressHealthStore(effective_policy.resolved_egress_state_path)
        if effective_policy.resolved_egress_state_path is not None
        else None
    )
    service = YtdlpService(effective_policy, egress_health=egress_health)
    jobs = JobStore(effective_policy)
    mcp = FastMCP("yt-dlp")
    read_only_network = ToolAnnotations(
        readOnlyHint=True,
        idempotentHint=True,
        openWorldHint=True,
    )
    read_only_local = ToolAnnotations(
        readOnlyHint=True,
        idempotentHint=True,
        openWorldHint=False,
    )
    writes_files = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
    mutates_jobs = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )
    mutates_network_state = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
    mutates_config = ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )

    def _reload_runtime_policy(config_path: str | Path) -> None:
        nonlocal effective_policy, effective_config_source, egress_health, service
        loaded = load_configured_policy(config_path)
        effective_policy = loaded.policy
        effective_config_source = loaded.source
        egress_health = (
            EgressHealthStore(effective_policy.resolved_egress_state_path)
            if effective_policy.resolved_egress_state_path is not None
            else None
        )
        service = YtdlpService(effective_policy, egress_health=egress_health)

    def _require_no_active_jobs() -> None:
        if jobs.active_count():
            raise PolicyError("Cannot change egress policy while jobs are queued or running.")

    def _require_recent_verification(
        profile_name: str,
        *,
        max_age_seconds: int,
        force: bool,
    ) -> dict[str, Any] | None:
        if force:
            return None
        if egress_health is None:
            raise PolicyError("egress_state_path is required before activating egress profiles.")
        latest = egress_health.latest_verification(profile_name)
        if latest is None:
            raise PolicyError(f"Egress profile has not been verified: {profile_name}")
        if not latest.get("verified"):
            raise PolicyError(f"Latest egress verification did not pass: {profile_name}")
        age = time.time() - float(latest.get("time", 0))
        if age > max_age_seconds:
            raise PolicyError(f"Latest egress verification is stale: {profile_name}")
        return latest

    def _activate_egress_profile(
        profile_name: str,
        *,
        max_verification_age_seconds: int,
        force: bool,
        allow_external_vpn_without_proxy: bool,
    ) -> dict[str, Any]:
        _require_no_active_jobs()
        # Activating an external VPN with allow_external_vpn_without_proxy will
        # persistently drop require_proxy. That downgrade must never ride on a
        # forced (unverified) activation, or an unverified route could silently
        # replace the proxy requirement. Require a passing verification in that
        # case regardless of force.
        verification = _require_recent_verification(
            profile_name,
            max_age_seconds=max(1, int(max_verification_age_seconds)),
            force=force and not allow_external_vpn_without_proxy,
        )
        activation = activate_profile_in_config(
            config_source=effective_config_source,
            policy=effective_policy,
            profile_name=profile_name,
            allow_external_vpn_without_proxy=allow_external_vpn_without_proxy,
        )
        _reload_runtime_policy(activation["config_path"])
        return {
            "ok": True,
            "activation": activation,
            "verification": verification,
            "egress": build_egress_status(effective_policy),
        }

    def _request_policy(
        *,
        egress_profile: str | None = None,
        country_code: str | None = None,
        country: str | None = None,
        url: str | None = None,
    ) -> tuple[Policy, dict[str, Any]]:
        return select_request_egress(
            effective_policy,
            profile_name=egress_profile,
            country_code=country_code,
            country=country,
            egress_health=egress_health,
            url=url,
        )

    def _request_service(policy: Policy) -> YtdlpService:
        if policy is effective_policy:
            return service
        return YtdlpService(policy, egress_health=egress_health)

    def _build_download_job(request: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]]:
        """Validate a download request and build its (run, wait_until, egress) closures.

        ``request`` is the plain dict of tool arguments; it is also what gets
        persisted with the job so a waiting job can be rebuilt after a restart.
        """
        url = str(request["url"])
        kind = str(request.get("kind") or "video")
        format_selector = request.get("format_selector")
        audio_format = str(request.get("audio_format") or "m4a")
        subtitle_languages = request.get("subtitle_languages")
        subtitle_format = str(request.get("subtitle_format") or "best")
        output_template = request.get("output_template")
        playlist_items = request.get("playlist_items")
        allow_live = bool(request.get("allow_live", False))
        wait_for_vod = bool(request.get("wait_for_vod", True))

        selected_policy, egress_selection = _request_policy(
            egress_profile=request.get("egress_profile"),
            country_code=request.get("country_code"),
            country=request.get("country"),
            url=url,
        )
        selected_service = _request_service(selected_policy)
        selected_service.validate_download_request(
            url,
            kind=kind,
            format_selector=format_selector,
            audio_format=audio_format,
            subtitle_languages=subtitle_languages,
            subtitle_format=subtitle_format,
            output_template=output_template,
            playlist_items=playlist_items,
            allow_live=allow_live,
        )

        def run(context):
            result = selected_service.download(
                url,
                context,
                kind=kind,
                format_selector=format_selector,
                audio_format=audio_format,
                subtitle_languages=subtitle_languages,
                subtitle_format=subtitle_format,
                output_template=output_template,
                playlist_items=playlist_items,
                allow_live=allow_live,
            )
            result["egress_selection"] = egress_selection
            return result

        wait_until = None
        if wait_for_vod and not allow_live:
            # Live / just-ended streams: poll until the VOD is processed, then download.
            def wait_until(context):
                return selected_service.is_vod_ready(url, context)

        return run, wait_until, egress_selection

    def _start_download_job(
        *,
        url: str,
        kind: str = "video",
        format_selector: str | None = None,
        audio_format: str = "m4a",
        subtitle_languages: list[str] | None = None,
        subtitle_format: str = "best",
        output_template: str | None = None,
        playlist_items: str | None = None,
        egress_profile: str | None = None,
        country_code: str | None = None,
        country: str | None = None,
        allow_live: bool = False,
        wait_for_vod: bool = True,
    ) -> dict[str, Any]:
        request = {
            "url": url,
            "kind": kind,
            "format_selector": format_selector,
            "audio_format": audio_format,
            "subtitle_languages": subtitle_languages,
            "subtitle_format": subtitle_format,
            "output_template": output_template,
            "playlist_items": playlist_items,
            "egress_profile": egress_profile,
            "country_code": country_code,
            "country": country,
            "allow_live": allow_live,
            "wait_for_vod": wait_for_vod,
        }
        run, wait_until, egress_selection = _build_download_job(request)
        record = jobs.submit(kind, run, wait_until=wait_until, request=request)
        return {
            "ok": True,
            "job_id": record.job_id,
            "status": record.status,
            "status_resource": f"ytdlp://jobs/{record.job_id}/status",
            "log_resource": f"ytdlp://jobs/{record.job_id}/log",
            "egress_selection": egress_selection,
            "live_policy": (
                "allow_live" if allow_live else "wait_for_vod" if wait_for_vod else "reject_live"
            ),
        }

    def _resume_waiting_jobs() -> None:
        """Re-arm wait threads for jobs that were waiting for a VOD when the
        previous server process stopped. Requests that no longer pass policy
        (blocked URL, missing egress profile, ...) are failed with their code."""
        for record in jobs.pending_resumes():
            try:
                run, wait_until, _ = _build_download_job(record.request or {})
                if wait_until is None:
                    # Stored request no longer asks to wait; just run it.
                    def wait_until(context):  # noqa: E306
                        return True
                jobs.resume(record.job_id, run, wait_until=wait_until)
            except Exception as exc:
                code = getattr(exc, "code", None) or exc.__class__.__name__
                jobs.fail_pending_resume(
                    record.job_id,
                    code,
                    f"Could not resume the waiting job after restart: {exc}",
                )

    _resume_waiting_jobs()

    @mcp.tool(annotations=read_only_local)
    def get_version() -> dict[str, Any]:
        """Return server, Python, yt-dlp, and ffmpeg versions."""
        return {"ok": True, "versions": service.versions()}

    @mcp.tool(annotations=read_only_local)
    def diagnose_environment() -> dict[str, Any]:
        """Return dependency, policy, and output-root diagnostics."""
        try:
            return {"ok": True, "diagnostics": service.diagnostics()}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def list_egress_profiles() -> dict[str, Any]:
        """Return configured egress profiles with secrets redacted."""
        try:
            return {"ok": True, "egress": build_egress_profiles(effective_policy)}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def get_egress_status() -> dict[str, Any]:
        """Return the active egress profile and blocking issues."""
        try:
            egress = build_egress_status(effective_policy)
            if egress_health is not None:
                egress["health"] = egress_health.status(effective_policy)
            return {"ok": True, "egress": egress}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def resolve_egress_profile(
        egress_profile: str | None = None,
        country_code: str | None = None,
        country: str | None = None,
        url: str | None = None,
    ) -> dict[str, Any]:
        """Resolve the profile that would be used for a request-level egress selection."""
        try:
            selected_policy, selection = _request_policy(
                egress_profile=egress_profile,
                country_code=country_code,
                country=country,
                url=url,
            )
            return {
                "ok": True,
                "egress_selection": selection,
                "egress": build_egress_status(selected_policy),
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def get_egress_health() -> dict[str, Any]:
        """Return persisted egress cooldowns and recent failure events."""
        try:
            if egress_health is None:
                return {
                    "ok": True,
                    "egress_health": {
                        "enabled": False,
                        "detail": "egress_state_path is not configured",
                    },
                }
            return {"ok": True, "egress_health": egress_health.status(effective_policy)}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def list_egress_templates(provider: str | None = None) -> dict[str, Any]:
        """Return provider-agnostic VPN/proxy profile templates."""
        try:
            return {"ok": True, **list_egress_templates_payload(provider)}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def get_egress_template(name: str) -> dict[str, Any]:
        """Return a VPN/proxy profile template with non-secret placeholders."""
        try:
            return {"ok": True, "template": get_egress_template_payload(name)}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def render_egress_profile_template(
        template_name: str,
        profile_name: str,
        proxy: str | None = None,
        provider: str | None = None,
        region: str | None = None,
        country: str | None = None,
        country_code: str | None = None,
    ) -> dict[str, Any]:
        """Render an egress profile config patch from a template."""
        try:
            return {
                "ok": True,
                "template": render_egress_profile_template_payload(
                    template_name,
                    profile_name=profile_name,
                    proxy=proxy,
                    provider=provider,
                    region=region,
                    country=country,
                    country_code=country_code,
                ),
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def get_download_archive(limit: int = 50) -> dict[str, Any]:
        """Return download archive status and recent recorded media IDs."""
        try:
            return {"ok": True, "archive": archive_summary(effective_policy, limit=limit)}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def preflight_download(
        url: str,
        kind: str = "video",
        format_selector: str | None = None,
        audio_format: str = "m4a",
        subtitle_languages: list[str] | None = None,
        subtitle_format: str = "best",
        output_template: str | None = None,
        playlist_items: str | None = None,
        egress_profile: str | None = None,
        country_code: str | None = None,
        country: str | None = None,
        allow_live: bool = False,
    ) -> dict[str, Any]:
        """Check local policy, egress, archive, and output readiness before downloading."""
        try:
            return build_download_preflight(
                effective_policy,
                url=url,
                egress_health=egress_health,
                kind=kind,
                format_selector=format_selector,
                audio_format=audio_format,
                subtitle_languages=subtitle_languages,
                subtitle_format=subtitle_format,
                output_template=output_template,
                playlist_items=playlist_items,
                egress_profile=egress_profile,
                country_code=country_code,
                country=country,
                allow_live=allow_live,
            )
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=mutates_jobs)
    def report_egress_failure(
        url: str,
        message: str,
    ) -> dict[str, Any]:
        """Record an egress failure and apply cooldown for block-like errors."""
        try:
            if egress_health is None:
                return {
                    "ok": False,
                    "error": {
                        "code": "EGRESS_HEALTH_DISABLED",
                        "message": "egress_state_path is not configured.",
                    },
                }
            classification = classify_failure(message)
            if classification is None:
                return {
                    "ok": True,
                    "classification": None,
                    "event": None,
                }
            event = egress_health.record_failure(
                effective_policy,
                url,
                classification,
                message=message,
            )
            return {
                "ok": True,
                "classification": classification.as_dict(),
                "event": event,
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=mutates_jobs)
    def clear_egress_cooldown(
        profile_name: str | None = None,
        domain: str | None = None,
    ) -> dict[str, Any]:
        """Clear persisted egress cooldowns by profile and/or domain."""
        try:
            if egress_health is None:
                return {
                    "ok": False,
                    "error": {
                        "code": "EGRESS_HEALTH_DISABLED",
                        "message": "egress_state_path is not configured.",
                    },
                }
            return {
                "ok": True,
                "result": egress_health.clear_cooldowns(
                    profile_name=profile_name,
                    domain=domain,
                ),
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_network)
    def test_egress_ip(
        profile_name: str | None = None,
        url: str = "https://api.ipify.org?format=json",
        timeout: int = 10,
        allow_disabled: bool = False,
        include_geo: bool = False,
        geo_url: str = "https://ipinfo.io/json",
    ) -> dict[str, Any]:
        """Check the public IP seen through an egress profile."""
        try:
            return {
                "ok": True,
                "egress": test_egress_ip_request(
                    effective_policy,
                    profile_name=profile_name,
                    url=url,
                    timeout=timeout,
                    allow_disabled=allow_disabled,
                    include_geo=include_geo,
                    geo_url=geo_url,
                ),
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=mutates_network_state)
    def verify_egress_profile(
        profile_name: str,
        expected_ip: str | None = None,
        expected_cidr: str | None = None,
        expected_country_code: str | None = None,
        expected_country: str | None = None,
        url: str = "https://api.ipify.org?format=json",
        geo_url: str = "https://ipinfo.io/json",
        timeout: int = 10,
    ) -> dict[str, Any]:
        """Verify and persist the exit IP for an egress profile before activation."""
        try:
            profile = effective_policy.egress_profile(profile_name)
            if profile is None:
                raise PolicyError(f"Egress profile does not exist: {profile_name}")
            country_code_to_verify = expected_country_code or profile.country_code
            country_to_verify = expected_country
            if country_to_verify is None and not country_code_to_verify:
                country_to_verify = profile.country
            result = test_egress_ip_request(
                effective_policy,
                profile_name=profile_name,
                url=url,
                timeout=timeout,
                allow_disabled=True,
                include_geo=bool(country_code_to_verify or country_to_verify),
                geo_url=geo_url,
            )
            verified, message = _verify_expected_ip(
                result.get("ip"),
                expected_ip=expected_ip,
                expected_cidr=expected_cidr,
            )
            if verified:
                verified, message = _verify_expected_country(
                    result.get("geo"),
                    expected_country_code=country_code_to_verify,
                    expected_country=country_to_verify,
                    success_prefix=message,
                )
            event = None
            if egress_health is not None:
                event = egress_health.record_verification(
                    profile_name=profile_name,
                    result=result,
                    verified=verified,
                    expected_ip=expected_ip,
                    expected_cidr=expected_cidr,
                    expected_country_code=country_code_to_verify,
                    expected_country=country_to_verify,
                    message=message,
                )
            return {
                "ok": True,
                "verified": verified,
                "message": message,
                "egress": result,
                "persisted": event is not None,
                "verification": event,
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=mutates_config)
    def activate_egress_profile(
        profile_name: str,
        max_verification_age_seconds: int = 86400,
        force: bool = False,
        allow_external_vpn_without_proxy: bool = False,
    ) -> dict[str, Any]:
        """Activate a recently verified egress profile in config and reload runtime policy."""
        try:
            return _activate_egress_profile(
                profile_name,
                max_verification_age_seconds=max_verification_age_seconds,
                force=force,
                allow_external_vpn_without_proxy=allow_external_vpn_without_proxy,
            )
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def recommend_egress_profile(
        url: str | None = None,
        require_verified: bool = True,
        max_verification_age_seconds: int = 86400,
        exclude_active: bool = False,
        country_code: str | None = None,
        country: str | None = None,
    ) -> dict[str, Any]:
        """Recommend the next verified egress profile that is not cooling down."""
        try:
            return build_egress_recommendation(
                effective_policy,
                egress_health=egress_health,
                url=url,
                require_verified=require_verified,
                max_verification_age_seconds=max(1, int(max_verification_age_seconds)),
                exclude_active=exclude_active,
                country_code=country_code,
                country=country,
            )
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=mutates_config)
    def rotate_egress_profile(
        url: str | None = None,
        activate: bool = False,
        max_verification_age_seconds: int = 86400,
        force: bool = False,
        allow_external_vpn_without_proxy: bool = False,
        country_code: str | None = None,
        country: str | None = None,
    ) -> dict[str, Any]:
        """Pick a non-cooling verified profile and optionally activate it."""
        try:
            recommendation = build_egress_recommendation(
                effective_policy,
                egress_health=egress_health,
                url=url,
                require_verified=not force,
                max_verification_age_seconds=max(1, int(max_verification_age_seconds)),
                exclude_active=True,
                country_code=country_code,
                country=country,
            )
            if not activate:
                return recommendation
            profile_name = recommendation.get("recommended_profile")
            if not profile_name:
                raise PolicyError("No verified egress profile is available for rotation.")
            activation = _activate_egress_profile(
                str(profile_name),
                max_verification_age_seconds=max_verification_age_seconds,
                force=force,
                allow_external_vpn_without_proxy=allow_external_vpn_without_proxy,
            )
            return {"ok": True, "recommendation": recommendation, **activation}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_network)
    def probe_url(
        url: str,
        playlist_items: str | None = None,
        egress_profile: str | None = None,
        country_code: str | None = None,
        country: str | None = None,
    ) -> dict[str, Any]:
        """Extract sanitized media metadata without downloading media."""
        try:
            selected_policy, egress_selection = _request_policy(
                egress_profile=egress_profile,
                country_code=country_code,
                country=country,
                url=url,
            )
            selected_service = _request_service(selected_policy)
            return {
                "ok": True,
                "egress_selection": egress_selection,
                "info": selected_service.probe(url, playlist_items=playlist_items),
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_network)
    def list_formats(
        url: str,
        playlist_items: str | None = None,
        egress_profile: str | None = None,
        country_code: str | None = None,
        country: str | None = None,
    ) -> dict[str, Any]:
        """Return a normalized list of formats for a URL."""
        try:
            selected_policy, egress_selection = _request_policy(
                egress_profile=egress_profile,
                country_code=country_code,
                country=country,
                url=url,
            )
            selected_service = _request_service(selected_policy)
            return {
                "ok": True,
                "egress_selection": egress_selection,
                **selected_service.list_formats(url, playlist_items=playlist_items),
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def suggest_format(goal: str) -> dict[str, Any]:
        """Convert a simple quality goal into a bounded yt-dlp selector."""
        try:
            return {"ok": True, **suggest_format_goal(goal)}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=writes_files)
    def start_download(
        url: str,
        kind: str = "video",
        format_selector: str | None = None,
        audio_format: str = "m4a",
        subtitle_languages: list[str] | None = None,
        subtitle_format: str = "best",
        output_template: str | None = None,
        playlist_items: str | None = None,
        egress_profile: str | None = None,
        country_code: str | None = None,
        country: str | None = None,
        allow_live: bool = False,
        wait_for_vod: bool = True,
    ) -> dict[str, Any]:
        """Start an asynchronous download job and return its job_id.

        Live streams and streams that just ended (live_status=post_live) have
        unreliable fragments until the platform finishes processing. By default
        (wait_for_vod=true) such a job starts in status "waiting", re-checks the
        video periodically and downloads automatically once it becomes a normal
        VOD; get_job_status shows progress.live_status and next_check_at.
        wait_for_vod=false fails fast with LIVE_NOT_READY; allow_live=true
        downloads immediately regardless (may be truncated).
        """
        try:
            return _start_download_job(
                url=url,
                kind=kind,
                format_selector=format_selector,
                audio_format=audio_format,
                subtitle_languages=subtitle_languages,
                subtitle_format=subtitle_format,
                output_template=output_template,
                playlist_items=playlist_items,
                egress_profile=egress_profile,
                country_code=country_code,
                country=country,
                allow_live=allow_live,
                wait_for_vod=wait_for_vod,
            )
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=writes_files)
    def download_audio(
        url: str,
        audio_format: str = "m4a",
        output_template: str | None = None,
        playlist_items: str | None = None,
        egress_profile: str | None = None,
        country_code: str | None = None,
        country: str | None = None,
        allow_live: bool = False,
        wait_for_vod: bool = True,
    ) -> dict[str, Any]:
        """Start an asynchronous audio-only download job (same live handling as start_download)."""
        try:
            return _start_download_job(
                url=url,
                kind="audio",
                audio_format=audio_format,
                output_template=output_template,
                playlist_items=playlist_items,
                egress_profile=egress_profile,
                country_code=country_code,
                country=country,
                allow_live=allow_live,
                wait_for_vod=wait_for_vod,
            )
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=writes_files)
    def download_subtitles(
        url: str,
        subtitle_languages: list[str] | None = None,
        subtitle_format: str = "best",
        output_template: str | None = None,
        playlist_items: str | None = None,
        egress_profile: str | None = None,
        country_code: str | None = None,
        country: str | None = None,
    ) -> dict[str, Any]:
        """Start an asynchronous subtitle-only download job."""
        try:
            return _start_download_job(
                url=url,
                kind="subtitles",
                subtitle_languages=subtitle_languages,
                subtitle_format=subtitle_format,
                output_template=output_template,
                playlist_items=playlist_items,
                egress_profile=egress_profile,
                country_code=country_code,
                country=country,
            )
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def list_jobs(include_logs: bool = False) -> dict[str, Any]:
        """Return all jobs known to this server process."""
        return {"ok": True, "jobs": jobs.list(include_logs=include_logs)}

    @mcp.tool(annotations=read_only_local)
    def get_job_status(job_id: str, include_logs: bool = False) -> dict[str, Any]:
        """Return progress, result, and errors for a job."""
        try:
            return {"ok": True, "job": jobs.get(job_id).public_dict(include_logs=include_logs)}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=mutates_jobs)
    def cancel_job(job_id: str) -> dict[str, Any]:
        """Request cancellation for a running or queued job."""
        try:
            record = jobs.cancel(job_id)
            return {"ok": True, "job": record.public_dict()}
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def get_job_artifacts(job_id: str) -> dict[str, Any]:
        """Return a manifest of files produced by a job."""
        try:
            record = jobs.get(job_id)
            return {
                "ok": True,
                "job_id": job_id,
                "artifacts": build_artifact_manifest(effective_policy, job_id, record.files),
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.tool(annotations=read_only_local)
    def preview_artifact(
        job_id: str,
        index: int,
        max_bytes: int = 16384,
    ) -> dict[str, Any]:
        """Return a bounded preview for a job artifact."""
        try:
            record = jobs.get(job_id)
            return {
                "ok": True,
                "artifact": preview_artifact_payload(
                    effective_policy,
                    job_id,
                    record.files,
                    index,
                    max_bytes=max_bytes,
                ),
            }
        except Exception as exc:
            return to_error_payload(exc)

    @mcp.resource("ytdlp://jobs/{job_id}/status")
    def job_status_resource(job_id: str) -> str:
        return _json(jobs.get(job_id).public_dict(include_logs=False))

    @mcp.resource("ytdlp://jobs/{job_id}/log")
    def job_log_resource(job_id: str) -> str:
        return _json({"job_id": job_id, "logs": jobs.get(job_id).logs})

    @mcp.resource("ytdlp://jobs/{job_id}/info")
    def job_info_resource(job_id: str) -> str:
        return _json({"job_id": job_id, "info": jobs.get(job_id).info})

    @mcp.resource("ytdlp://jobs/{job_id}/files")
    def job_files_resource(job_id: str) -> str:
        return _json({"job_id": job_id, "files": jobs.get(job_id).files})

    @mcp.resource("ytdlp://jobs/{job_id}/artifacts")
    def job_artifacts_resource(job_id: str) -> str:
        record = jobs.get(job_id)
        return _json(
            {
                "job_id": job_id,
                "artifacts": build_artifact_manifest(effective_policy, job_id, record.files),
            }
        )

    @mcp.resource("ytdlp://jobs/{job_id}/artifacts/{index}/preview")
    def artifact_preview_resource(job_id: str, index: str) -> str:
        record = jobs.get(job_id)
        return _json(preview_artifact_payload(effective_policy, job_id, record.files, int(index)))

    @mcp.resource("ytdlp://jobs")
    def jobs_resource() -> str:
        return _json({"jobs": jobs.list(include_logs=False)})

    @mcp.resource("ytdlp://config/effective-policy")
    def policy_resource() -> str:
        return _json(effective_policy.as_dict())

    @mcp.resource("ytdlp://config/source")
    def config_source_resource() -> str:
        return _json(effective_config_source)

    @mcp.resource("ytdlp://diagnostics/environment")
    def diagnostics_resource() -> str:
        return _json(service.diagnostics())

    @mcp.resource("ytdlp://egress/profiles")
    def egress_profiles_resource() -> str:
        return _json(build_egress_profiles(effective_policy))

    @mcp.resource("ytdlp://egress/status")
    def egress_status_resource() -> str:
        egress = build_egress_status(effective_policy)
        if egress_health is not None:
            egress["health"] = egress_health.status(effective_policy)
        return _json(egress)

    @mcp.resource("ytdlp://egress/health")
    def egress_health_resource() -> str:
        if egress_health is None:
            return _json(
                {
                    "enabled": False,
                    "detail": "egress_state_path is not configured",
                }
            )
        return _json(egress_health.status(effective_policy))

    @mcp.resource("ytdlp://download-archive")
    def download_archive_resource() -> str:
        return _json(archive_summary(effective_policy))

    @mcp.prompt()
    def plan_download(goal: str, url: str) -> str:
        """Help a user plan a safe yt-dlp download."""
        return (
            "Plan a safe yt-dlp MCP download.\n"
            f"URL: {url}\n"
            f"Goal: {goal}\n"
            "First call probe_url or list_formats. Only call start_download after the user "
            "has confirmed the desired media type, quality, and output behavior."
        )

    @mcp.prompt()
    def diagnose_error(error_log: str) -> str:
        """Analyze a yt-dlp MCP error log."""
        return (
            "Diagnose this yt-dlp MCP error. Separate likely causes from confirmed facts, "
            "and avoid asking for secrets such as cookies unless absolutely necessary.\n\n"
            f"{error_log}"
        )

    return mcp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the yt-dlp MCP server.")
    parser.add_argument("--config", help="Path to a JSON config file.")
    parser.add_argument("--transport", default="stdio", choices=["stdio", "streamable-http"])
    args = parser.parse_args(argv)

    loaded_config = load_configured_policy(args.config)
    server = create_server(loaded_config.policy, config_source=loaded_config.source)
    server.run(transport=args.transport)
    return 0


def _json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True)


def _verify_expected_ip(
    ip: object,
    *,
    expected_ip: str | None,
    expected_cidr: str | None,
) -> tuple[bool, str]:
    if not isinstance(ip, str) or not ip.strip():
        return False, "Egress check did not return an IP address."
    try:
        observed = ipaddress.ip_address(ip.strip())
    except ValueError:
        return False, f"Egress check returned an invalid IP address: {ip}"

    if expected_ip:
        try:
            expected = ipaddress.ip_address(expected_ip.strip())
        except ValueError as exc:
            raise PolicyError("expected_ip must be a valid IP address.") from exc
        if observed != expected:
            return False, f"Observed IP {observed} did not match expected IP {expected}."

    if expected_cidr:
        try:
            network = ipaddress.ip_network(expected_cidr.strip(), strict=False)
        except ValueError as exc:
            raise PolicyError("expected_cidr must be a valid CIDR range.") from exc
        if observed not in network:
            return False, f"Observed IP {observed} is outside expected range {network}."

    return True, f"Observed IP {observed} passed verification."


def _verify_expected_country(
    geo: object,
    *,
    expected_country_code: str | None,
    expected_country: str | None,
    success_prefix: str,
) -> tuple[bool, str]:
    expected_code = normalize_country_code(
        expected_country_code,
        key="expected_country_code",
    )
    expected_name = normalize_country_name(expected_country, key="expected_country")
    if not expected_code and not expected_name:
        return True, success_prefix
    if not isinstance(geo, dict):
        return False, "Egress country verification did not return geo metadata."

    observed_code = normalize_country_code(
        geo.get("country_code"),
        key="observed_country_code",
    )
    observed_name = normalize_country_name(geo.get("country"), key="observed_country")
    if expected_code and observed_code != expected_code:
        return (
            False,
            f"Observed country code {observed_code or 'unknown'} "
            f"did not match expected country code {expected_code}.",
        )
    if expected_name and (observed_name or "").casefold() != expected_name.casefold():
        return (
            False,
            f"Observed country {observed_name or 'unknown'} "
            f"did not match expected country {expected_name}.",
        )
    detail = f"{success_prefix} Observed country code {observed_code or 'unknown'}."
    return True, detail
