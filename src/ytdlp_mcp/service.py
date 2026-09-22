from __future__ import annotations

import importlib
import importlib.metadata
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from . import __version__
from .diagnostics import build_environment_diagnostics
from .egress_health import EgressHealthStore, classify_failure
from .errors import (
    DependencyError,
    DownloadError,
    IncompleteDownloadError,
    LiveNotReadyError,
    YtdlpMcpError,
)
from .integrity import (
    DurationProbe,
    probe_media_duration,
    remove_archive_entries,
    verify_media_duration,
)
from .jobs import JobContext
from .options import (
    build_download_options,
    build_probe_options,
    ensure_output_root,
    normalize_formats,
)
from .policy import Policy, validate_url

# live_status values for which fragments are not reliably available yet.
BLOCKED_LIVE_STATUSES = {"is_live", "post_live"}
LIVE_RETRY_AFTER_SECONDS = 6 * 3600


class YtdlpService:
    def __init__(
        self,
        policy: Policy,
        *,
        egress_health: EgressHealthStore | None = None,
        duration_probe: DurationProbe | None = None,
    ):
        self._policy = policy
        self._egress_health = egress_health
        self._duration_probe: DurationProbe = duration_probe or (
            lambda path: probe_media_duration(path, ffmpeg_location=policy.resolved_ffmpeg_location)
        )

    def versions(self) -> dict[str, Any]:
        yt_dlp_version: str | None = None
        try:
            yt_dlp = _load_yt_dlp()
            yt_dlp_version = yt_dlp.version.__version__
        except DependencyError:
            yt_dlp_version = None

        return {
            "server": __version__,
            "python": sys.version.split()[0],
            "mcp": _package_version("mcp"),
            "yt_dlp": yt_dlp_version,
            "ffmpeg": _ffmpeg_version(self._policy.resolved_ffmpeg_location),
            "js_runtimes": _js_runtime_versions(self._policy.js_runtimes),
        }

    def diagnostics(self) -> dict[str, Any]:
        return build_environment_diagnostics(self._policy, self.versions())

    def probe(self, url: str, *, playlist_items: str | None = None) -> dict[str, Any]:
        validated_url = validate_url(url, self._policy)
        self._enforce_egress_available(validated_url)
        yt_dlp = _load_yt_dlp()
        options = build_probe_options(self._policy, playlist_items=playlist_items)
        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(validated_url, download=False)
                return ydl.sanitize_info(info)
        except Exception as exc:
            self._record_egress_failure(validated_url, exc)
            raise DownloadError("yt-dlp failed while probing the URL.", detail=str(exc)) from exc

    def is_vod_ready(self, url: str, context: JobContext) -> bool:
        """Probe the URL and report whether it is safe to download now.

        Live (``is_live``) and just-ended (``post_live``) media return False and
        the job progress is updated so the user can see what is being waited
        for. Anything else (``was_live``, ``not_live``, unknown) returns True.
        """
        context.check_cancelled()
        info = self.probe(url)
        live_status = info.get("live_status")
        ready = live_status not in BLOCKED_LIVE_STATUSES
        previous = context.store.get(context.job_id).progress or {}
        checks = int(previous.get("checks") or 0) + 1
        first_check_at = float(previous.get("first_check_at") or time.time())
        now = time.time()
        progress: dict[str, Any] = {
            "status": "vod_ready" if ready else "waiting_for_vod",
            "live_status": live_status,
            "title": info.get("title"),
            "checks": checks,
            "first_check_at": first_check_at,
            "waited_seconds": int(now - first_check_at),
            "next_check_at": None
            if ready
            else now + float(self._policy.live_wait_interval_seconds),
        }
        context.store.update_progress(context.job_id, progress)
        if not ready:
            context.append_log(
                "info",
                f"live_status={live_status}; VOD not ready yet (check #{checks}). "
                f"Rechecking in {int(self._policy.live_wait_interval_seconds)}s.",
            )
        elif checks > 1:
            context.append_log(
                "info", f"live_status={live_status}; VOD is ready after {checks} checks."
            )
        return ready

    def list_formats(self, url: str, *, playlist_items: str | None = None) -> dict[str, Any]:
        info = self.probe(url, playlist_items=playlist_items)
        return {
            "webpage_url": info.get("webpage_url"),
            "title": info.get("title"),
            "formats": normalize_formats(info),
        }

    def validate_download_request(
        self,
        url: str,
        *,
        kind: str,
        format_selector: str | None = None,
        audio_format: str = "m4a",
        subtitle_languages: list[str] | None = None,
        subtitle_format: str = "best",
        output_template: str | None = None,
        playlist_items: str | None = None,
        allow_live: bool = False,
    ) -> None:
        validated_url = validate_url(url, self._policy)
        self._enforce_egress_available(validated_url)
        build_download_options(
            self._policy,
            kind=kind,
            format_selector=format_selector,
            audio_format=audio_format,
            subtitle_languages=subtitle_languages,
            subtitle_format=subtitle_format,
            output_template=output_template,
            playlist_items=playlist_items,
        )

    def download(
        self,
        url: str,
        context: JobContext,
        *,
        kind: str,
        format_selector: str | None = None,
        audio_format: str = "m4a",
        subtitle_languages: list[str] | None = None,
        subtitle_format: str = "best",
        output_template: str | None = None,
        playlist_items: str | None = None,
        allow_live: bool = False,
    ) -> dict[str, Any]:
        context.check_cancelled()
        validated_url = validate_url(url, self._policy)
        self._enforce_egress_available(validated_url)
        ensure_output_root(self._policy)
        yt_dlp = _load_yt_dlp()
        seen_files: set[str] = set()
        # yt-dlp reports progress per stream (video, then audio). Track every
        # stream so the job can also expose the running total across streams.
        stream_bytes: dict[str, tuple[float, float]] = {}

        def progress_hook(progress: dict[str, Any]) -> None:
            context.check_cancelled()
            filename = progress.get("filename") or progress.get("tmpfilename")
            if filename:
                seen_files.add(str(filename))
                downloaded = _number(progress.get("downloaded_bytes"))
                total = (
                    _number(progress.get("total_bytes"))
                    or _number(progress.get("total_bytes_estimate"))
                    or downloaded
                )
                stream_bytes[str(filename)] = (downloaded, total)
            snapshot = dict(progress)
            snapshot["cumulative_downloaded_bytes"] = sum(d for d, _ in stream_bytes.values())
            snapshot["cumulative_total_bytes"] = sum(t for _, t in stream_bytes.values())
            context.update_progress(snapshot)

        logger = _JobLogger(context)
        options = build_download_options(
            self._policy,
            kind=kind,
            format_selector=format_selector,
            audio_format=audio_format,
            subtitle_languages=subtitle_languages,
            subtitle_format=subtitle_format,
            output_template=output_template,
            playlist_items=playlist_items,
            progress_hook=progress_hook,
            logger=logger,
        )
        if not allow_live:
            options["match_filter"] = _reject_live_media

        try:
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(validated_url, download=True)
                sanitized = ydl.sanitize_info(info)
        except YtdlpMcpError:
            # Our own errors (cancellation, live gate) carry their own codes.
            raise
        except Exception as exc:
            self._record_egress_failure(validated_url, exc)
            raise DownloadError("yt-dlp failed while downloading media.", detail=str(exc)) from exc

        files = _discover_existing_files(
            self._policy,
            seen_files | _candidate_files_from_info(sanitized),
        )
        integrity = self._verify_integrity(context, kind, files, sanitized)
        file_sizes = _file_sizes(files)
        return {
            "ok": True,
            "kind": kind,
            "files": files,
            "file_sizes": file_sizes,
            "total_size_bytes": sum(file_sizes.values()),
            "info": _compact_info(sanitized),
            "integrity": integrity,
        }

    def _verify_integrity(
        self,
        context: JobContext,
        kind: str,
        files: list[str],
        info: dict[str, Any],
    ) -> dict[str, Any]:
        if kind not in {"video", "audio"}:
            return {"checked": False, "reason": "not media"}
        expected = info.get("duration")
        try:
            expected_duration = float(expected) if expected is not None else None
        except (TypeError, ValueError):
            expected_duration = None
        try:
            report = verify_media_duration(
                files,
                expected_duration=expected_duration,
                probe=self._duration_probe,
            )
        except IncompleteDownloadError as exc:
            removed = remove_archive_entries(
                self._policy.resolved_download_archive_path,
                extractor_key=info.get("extractor_key") or info.get("extractor"),
                media_id=info.get("id"),
            )
            context.append_log(
                "error",
                "Download is incomplete: "
                f"{exc.detail}. Renamed {len(exc.renamed_files)} file(s) with '.incomplete' "
                f"and removed {removed} archive entr{'y' if removed == 1 else 'ies'} so the "
                "media can be retried.",
            )
            raise
        if report.get("checked"):
            context.append_log(
                "debug",
                f"Integrity check passed: {len(report['files'])} file(s) match the "
                f"reported duration of {report['expected_duration']:.0f}s.",
            )
        return report

    def _enforce_egress_available(self, url: str) -> None:
        if self._egress_health is not None:
            self._egress_health.enforce_available(self._policy, url)

    def _record_egress_failure(self, url: str, exc: BaseException) -> None:
        if self._egress_health is None:
            return
        classification = classify_failure(str(exc))
        if classification is None:
            return
        self._egress_health.record_failure(
            self._policy,
            url,
            classification,
            message=str(exc),
        )


class _JobLogger:
    """yt-dlp logger that also honours cancellation.

    yt-dlp only invokes progress hooks when bytes move, so a worker stuck in a
    fragment-retry loop would never notice a cancel request. Every log line is
    another chance to stop.
    """

    def __init__(self, context: JobContext):
        self._context = context

    def debug(self, message: str) -> None:
        self._context.check_cancelled()
        self._context.append_log("debug", message)

    def warning(self, message: str) -> None:
        self._context.check_cancelled()
        self._context.append_log("warning", message)

    def error(self, message: str) -> None:
        self._context.check_cancelled()
        self._context.append_log("error", message)


def _reject_live_media(info: dict[str, Any], *, incomplete: bool = False) -> str | None:
    """yt-dlp match_filter: refuse live or post-live media before downloading."""
    if incomplete:
        return None
    live_status = info.get("live_status")
    if live_status in BLOCKED_LIVE_STATUSES:
        title = info.get("title") or info.get("id") or "media"
        raise LiveNotReadyError(
            f"'{title}' is not ready to download (live_status={live_status}). "
            "Live streams and just-finished streams are still being processed by the "
            "platform, so fragments are missing. Retry later (typically a few hours "
            "after the stream ended) or pass allow_live=true to force it.",
            detail=f"live_status={live_status}; retry_after_seconds={LIVE_RETRY_AFTER_SECONDS}",
        )
    return None


def _load_yt_dlp() -> Any:
    try:
        return importlib.import_module("yt_dlp")
    except ModuleNotFoundError as exc:
        raise DependencyError(
            "yt-dlp is not installed. Install with: python -m pip install -e '.[dev]'",
            detail=str(exc),
        ) from exc


def _ffmpeg_version(ffmpeg_location: Path | None = None) -> str | None:
    executable = _tool_executable("ffmpeg", ffmpeg_location)
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [str(executable), "-version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first_line = result.stdout.splitlines()[0] if result.stdout else ""
    return first_line or None


def _js_runtime_versions(runtimes: tuple[str, ...]) -> dict[str, str | None]:
    versions: dict[str, str | None] = {}
    for runtime in runtimes or ("deno",):
        name, _, location = runtime.partition(":")
        executable = _tool_executable(name, Path(location).expanduser() if location else None)
        versions[name.lower()] = _runtime_version(executable) if executable else None
    return versions


def _runtime_version(executable: Path) -> str | None:
    try:
        result = subprocess.run(
            [str(executable), "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first_line = result.stdout.splitlines()[0] if result.stdout else ""
    return first_line or None


def _tool_executable(name: str, location: Path | None) -> Path | None:
    if location is not None:
        resolved = location.expanduser().resolve()
        candidate = resolved / name if resolved.is_dir() else resolved
        return candidate if candidate.exists() else None
    path = shutil.which(name)
    return Path(path) if path else None


def _package_version(package: str) -> str | None:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return None


def _number(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _file_sizes(files: list[str]) -> dict[str, int]:
    sizes: dict[str, int] = {}
    for item in files:
        try:
            sizes[item] = Path(item).stat().st_size
        except OSError:
            continue
    return sizes


def _discover_existing_files(policy: Policy, candidates: set[str]) -> list[str]:
    root = policy.resolved_output_root
    files: list[str] = []
    for candidate in sorted(candidates):
        path = Path(candidate).expanduser()
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if not resolved.exists() or not resolved.is_file():
            continue
        if resolved != root and root not in resolved.parents:
            continue
        files.append(str(resolved))
    return files


def _candidate_files_from_info(info: dict[str, Any]) -> set[str]:
    candidates: set[str] = set()
    requested_downloads = info.get("requested_downloads")
    if isinstance(requested_downloads, list):
        for download in requested_downloads:
            if not isinstance(download, dict):
                continue
            for key in ("filepath", "filename"):
                value = download.get(key)
                if value:
                    candidates.add(str(value))
    return candidates


def _compact_info(info: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "id",
        "title",
        "webpage_url",
        "extractor",
        "extractor_key",
        "duration",
        "thumbnail",
        "playlist_count",
        "requested_downloads",
    )
    return {key: info.get(key) for key in keys if key in info}
