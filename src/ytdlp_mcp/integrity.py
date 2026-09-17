"""Post-download integrity checks.

yt-dlp reports a download as finished even when it skipped unavailable
fragments, which leaves a truncated file behind and records the media in the
download archive so it is never retried. These helpers detect that case by
comparing the on-disk duration with the duration the extractor reported.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from .errors import IncompleteDownloadError

DurationProbe = Callable[[Path], float | None]

MEDIA_SUFFIXES = {
    ".mp4",
    ".mkv",
    ".webm",
    ".m4a",
    ".mp3",
    ".opus",
    ".flac",
    ".wav",
    ".mov",
    ".ogg",
    ".aac",
}
DEFAULT_MIN_RATIO = 0.95
DEFAULT_TOLERANCE_SECONDS = 5.0
INCOMPLETE_MARKER = ".incomplete"


def verify_media_duration(
    files: Iterable[str | Path],
    *,
    expected_duration: float | None,
    probe: DurationProbe,
    min_ratio: float = DEFAULT_MIN_RATIO,
    tolerance_seconds: float = DEFAULT_TOLERANCE_SECONDS,
) -> dict[str, Any]:
    """Compare each media file's duration with ``expected_duration``.

    Returns a report dict. Raises :class:`IncompleteDownloadError` after
    renaming every truncated file to ``<stem>.incomplete<suffix>`` so the
    partial output is never mistaken for a finished download.
    """
    report: dict[str, Any] = {
        "checked": False,
        "expected_duration": expected_duration,
        "min_ratio": min_ratio,
        "files": [],
    }
    if not expected_duration or expected_duration <= 0:
        report["reason"] = "expected duration unknown"
        return report

    media_files = [Path(item) for item in files if Path(item).suffix.lower() in MEDIA_SUFFIXES]
    if not media_files:
        report["reason"] = "no media files to check"
        return report

    threshold = max(0.0, expected_duration * min_ratio - tolerance_seconds)
    short: list[dict[str, Any]] = []
    probed_any = False
    for path in media_files:
        duration = probe(path)
        entry: dict[str, Any] = {"path": str(path), "duration": duration}
        report["files"].append(entry)
        if duration is None:
            entry["status"] = "unprobed"
            continue
        probed_any = True
        if duration < threshold:
            entry["status"] = "incomplete"
            short.append(entry)
        else:
            entry["status"] = "ok"

    report["checked"] = probed_any
    if not probed_any:
        report["reason"] = "ffprobe could not read any output file"
        return report
    if not short:
        return report

    renamed: list[str] = []
    for entry in short:
        path = Path(entry["path"])
        target = path.with_name(f"{path.stem}{INCOMPLETE_MARKER}{path.suffix}")
        try:
            path.replace(target)
            entry["renamed_to"] = str(target)
            renamed.append(str(target))
        except OSError as exc:
            entry["rename_error"] = str(exc)

    detail = "; ".join(
        f"{Path(item['path']).name}: {item['duration']:.0f}s of {expected_duration:.0f}s"
        for item in short
    )
    raise IncompleteDownloadError(
        detail=detail,
        renamed_files=renamed,
    )


def remove_archive_entries(
    path: Path | None,
    *,
    extractor_key: str | None,
    media_id: str | None,
) -> int:
    """Delete ``<extractor> <id>`` lines from a yt-dlp download archive.

    yt-dlp writes ``ie_key.lower() + " " + id``; both the lowercase key and
    the raw key are matched so the entry is found regardless of casing.
    """
    if path is None or not extractor_key or not media_id:
        return 0
    if not path.exists():
        return 0
    wanted = {
        f"{extractor_key.lower()} {media_id}",
        f"{extractor_key} {media_id}",
    }
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    kept = [line for line in lines if line.strip() not in wanted]
    removed = len(lines) - len(kept)
    if removed:
        try:
            path.write_text("".join(f"{line}\n" for line in kept), encoding="utf-8")
        except OSError:
            return 0
    return removed


def probe_media_duration(path: Path, *, ffmpeg_location: Path | None = None) -> float | None:
    """Return the container duration in seconds via ffprobe, or None."""
    executable = _ffprobe_executable(ffmpeg_location)
    if executable is None:
        return None
    try:
        result = subprocess.run(
            [
                str(executable),
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    value = result.stdout.strip().splitlines()
    if not value:
        return None
    try:
        return float(value[0])
    except ValueError:
        return None


def _ffprobe_executable(ffmpeg_location: Path | None) -> Path | None:
    if ffmpeg_location is not None:
        resolved = ffmpeg_location.expanduser().resolve()
        candidate = resolved / "ffprobe" if resolved.is_dir() else resolved.with_name("ffprobe")
        if candidate.exists():
            return candidate
    found = shutil.which("ffprobe")
    return Path(found) if found else None
