from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Any

from .policy import Policy


def archive_summary(policy: Policy, *, limit: int = 50) -> dict[str, Any]:
    path = policy.resolved_download_archive_path
    if path is None:
        return {
            "enabled": False,
            "path": None,
            "exists": False,
            "entry_count": 0,
            "recent_entries": [],
        }

    exists = path.exists()
    bounded_limit = max(0, min(int(limit), 500))
    entry_count, recent_entries = (
        _read_entries_tail(path, bounded_limit) if exists else (0, [])
    )
    return {
        "enabled": True,
        "path": str(path),
        "exists": exists,
        "entry_count": entry_count,
        "recent_entries": recent_entries,
    }


def _read_entries_tail(path: Path, limit: int) -> tuple[int, list[str]]:
    """Return (total non-empty entries, last ``limit`` entries).

    Streams the file line by line and keeps only a bounded window in memory, so
    a large download archive cannot blow up server memory.
    """
    count = 0
    tail: deque[str] = deque(maxlen=limit if limit > 0 else 0)
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                count += 1
                if limit > 0:
                    tail.append(stripped)
    except OSError:
        return 0, []
    return count, list(tail)
