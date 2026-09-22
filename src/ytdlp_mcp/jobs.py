from __future__ import annotations

import re
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from .errors import JobCancelledError, JobNotFoundError, PolicyError
from .job_repository import SQLiteJobRepository
from .policy import Policy

JobCallable = Callable[["JobContext"], dict[str, Any]]
# Returns True once the job may start (e.g. a live stream's VOD is ready).
WaitCallable = Callable[["JobContext"], bool]
ACTIVE_STATUSES = {"queued", "running"}
UNFINISHED_STATUSES = {"waiting", "queued", "running"}
# Consecutive readiness-check failures tolerated while waiting for a VOD.
MAX_CONSECUTIVE_WAIT_ERRORS = 3


@dataclass(slots=True)
class JobContext:
    job_id: str
    cancel_event: threading.Event
    store: JobStore

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise JobCancelledError()

    def update_progress(self, progress: dict[str, Any]) -> None:
        self.store.update_progress(self.job_id, progress)

    def append_log(self, level: str, message: str) -> None:
        self.store.append_log(self.job_id, level, message)


@dataclass(slots=True)
class JobRecord:
    job_id: str
    kind: str
    status: str
    created_at: float
    updated_at: float
    progress: dict[str, Any] = field(default_factory=dict)
    result: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    logs: list[dict[str, Any]] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    info: dict[str, Any] | None = None
    # The original tool request (url, kind, options). Persisted so a job that is
    # still waiting for a VOD can be resumed after the server restarts.
    request: dict[str, Any] | None = None
    future: Future[dict[str, Any]] | None = field(default=None, repr=False)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def public_dict(self, *, include_logs: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "progress": self.progress,
            "files": self.files,
            "result": self.result,
            "error": self.error,
            "request": self.request,
            "cancel_requested": self.cancel_event.is_set() and self.status in UNFINISHED_STATUSES,
        }
        if include_logs:
            payload["logs"] = self.logs
        return payload


class JobStore:
    def __init__(self, policy: Policy):
        self._policy = policy
        self._lock = threading.RLock()
        self._records: dict[str, JobRecord] = {}
        self._executor = ThreadPoolExecutor(max_workers=policy.max_concurrent_jobs)
        self._repository = (
            SQLiteJobRepository(policy.resolved_job_db_path)
            if policy.resolved_job_db_path is not None
            else None
        )
        # Waiting jobs restored from the DB that still need their wait thread.
        self._pending_resume: list[str] = []
        self._restore()

    def submit(
        self,
        kind: str,
        fn: JobCallable,
        *,
        wait_until: WaitCallable | None = None,
        request: dict[str, Any] | None = None,
    ) -> JobRecord:
        """Queue ``fn`` as a job.

        With ``wait_until`` the job starts in status ``waiting`` and a
        lightweight thread polls the predicate (every
        ``live_wait_interval_seconds``) without occupying a download worker.
        Once it returns True the job is queued on the executor as usual.
        ``request`` is stored with the job so a waiting job can be rebuilt and
        resumed after a server restart (see :meth:`pending_resumes`).
        """
        job_id = uuid.uuid4().hex
        now = time.time()
        record = JobRecord(
            job_id=job_id,
            kind=kind,
            status="waiting" if wait_until is not None else "queued",
            created_at=now,
            updated_at=now,
            request=dict(request) if request else None,
        )

        with self._lock:
            self._records[job_id] = record
            self._persist(record)

        if wait_until is not None:
            self._start_wait_thread(job_id, fn, wait_until)
            return record

        self._queue(job_id, fn)
        return record

    def pending_resumes(self) -> list[JobRecord]:
        """Waiting jobs restored from the DB whose wait thread is not running yet."""
        with self._lock:
            return [self._records[job_id] for job_id in self._pending_resume]

    def resume(self, job_id: str, fn: JobCallable, *, wait_until: WaitCallable) -> JobRecord:
        """Restart the wait thread for a restored waiting job."""
        with self._lock:
            record = self.get(job_id)
            if record.status != "waiting":
                raise PolicyError(f"Job {job_id} is {record.status}, not waiting.")
            if job_id in self._pending_resume:
                self._pending_resume.remove(job_id)
        self.append_log(job_id, "info", "Resumed waiting for the VOD after a server restart.")
        self._start_wait_thread(job_id, fn, wait_until)
        return record

    def fail_pending_resume(self, job_id: str, code: str, message: str) -> None:
        """Mark a restored waiting job as failed when it cannot be rebuilt."""
        with self._lock:
            if job_id in self._pending_resume:
                self._pending_resume.remove(job_id)
        self._finish_wait(job_id, "failed", code, message)

    def _start_wait_thread(self, job_id: str, fn: JobCallable, wait_until: WaitCallable) -> None:
        thread = threading.Thread(
            target=self._wait_then_queue,
            args=(job_id, fn, wait_until),
            name=f"ytdlp-wait-{job_id[:8]}",
            daemon=True,
        )
        thread.start()

    def _queue(self, job_id: str, fn: JobCallable) -> None:
        with self._lock:
            record = self.get(job_id)
            record.status = "queued"
            record.updated_at = time.time()
            self._persist(record)
        future = self._executor.submit(self._run, job_id, fn)
        with self._lock:
            record.future = future

    def _wait_then_queue(self, job_id: str, fn: JobCallable, wait_until: WaitCallable) -> None:
        record = self.get(job_id)
        context = JobContext(job_id=job_id, cancel_event=record.cancel_event, store=self)
        interval = float(self._policy.live_wait_interval_seconds)
        # Counted from job creation so a restart does not extend the total wait.
        deadline = record.created_at + float(self._policy.live_wait_timeout_seconds)
        checks = 0
        consecutive_errors = 0
        while True:
            if record.cancel_event.is_set():
                self._finish_wait(
                    job_id, "cancelled", "JOB_CANCELLED", "The job was cancelled while waiting."
                )
                return
            checks += 1
            try:
                ready = bool(wait_until(context))
                consecutive_errors = 0
            except Exception as exc:
                consecutive_errors += 1
                code = getattr(exc, "code", None) or exc.__class__.__name__
                detail = getattr(exc, "detail", None)
                # A failure on the very first check means the URL itself is bad;
                # later failures are usually transient (network, rate limit) and
                # must not throw away a multi-hour wait unless they persist.
                if checks == 1 or consecutive_errors >= MAX_CONSECUTIVE_WAIT_ERRORS:
                    self._finish_wait(job_id, "failed", code, str(exc), detail=detail)
                    return
                self.append_log(
                    job_id,
                    "warning",
                    f"Readiness check #{checks} failed ({code}: {exc}); "
                    f"retrying ({consecutive_errors}/{MAX_CONSECUTIVE_WAIT_ERRORS}).",
                )
                ready = False
            if ready:
                self.append_log(
                    job_id, "info", f"Wait finished after {checks} check(s); queueing download."
                )
                self._queue(job_id, fn)
                return
            if time.time() >= deadline:
                self._finish_wait(
                    job_id,
                    "failed",
                    "WAIT_TIMEOUT",
                    f"Gave up waiting after {checks} check(s) "
                    f"({int(self._policy.live_wait_timeout_seconds)}s); "
                    "the media never became ready.",
                )
                return
            # Sleep in short slices so a cancel request is honoured promptly.
            wake_at = time.time() + interval
            while time.time() < wake_at:
                if record.cancel_event.is_set():
                    break
                time.sleep(min(1.0, max(0.0, wake_at - time.time())))

    def _finish_wait(
        self,
        job_id: str,
        status: str,
        code: str,
        message: str,
        *,
        detail: str | None = None,
    ) -> None:
        with self._lock:
            record = self.get(job_id)
            record.status = status
            record.error = {"code": code, "message": message}
            if detail:
                record.error["detail"] = _redact(str(detail))
            record.updated_at = time.time()
            self._persist(record)

    def get(self, job_id: str) -> JobRecord:
        with self._lock:
            record = self._records.get(job_id)
            if record is None:
                raise JobNotFoundError(f"No job exists for job_id={job_id}.")
            return record

    def list(self, *, include_logs: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            records = sorted(self._records.values(), key=lambda item: item.created_at)
            return [record.public_dict(include_logs=include_logs) for record in records]

    def cancel(self, job_id: str) -> JobRecord:
        with self._lock:
            record = self.get(job_id)
            record.cancel_event.set()
            if record.future and record.future.cancel():
                record.status = "cancelled"
                record.updated_at = time.time()
                self._persist(record)
            return record

    def active_count(self) -> int:
        with self._lock:
            return sum(
                1 for record in self._records.values() if record.status in {"queued", "running"}
            )

    def update_progress(self, job_id: str, progress: dict[str, Any]) -> None:
        with self._lock:
            record = self.get(job_id)
            record.progress = _compact_progress(progress)
            record.updated_at = time.time()
            self._persist(record)

    def append_log(self, job_id: str, level: str, message: str) -> None:
        line = {
            "time": time.time(),
            "level": level,
            "message": _redact(message),
        }
        with self._lock:
            record = self.get(job_id)
            record.logs.append(line)
            limit = self._policy.max_log_lines
            if len(record.logs) > limit:
                # Keep the first lines (extractor/format selection) as well as the
                # tail, so a flood of fragment messages cannot erase the setup.
                head = max(1, limit // 5) if limit >= 2 else 0
                record.logs = record.logs[:head] + record.logs[-(limit - head) :]
            record.updated_at = time.time()
            self._persist(record)

    def set_files(self, job_id: str, files: list[str]) -> None:
        with self._lock:
            record = self.get(job_id)
            record.files = files
            record.updated_at = time.time()
            self._persist(record)

    def set_info(self, job_id: str, info: dict[str, Any]) -> None:
        with self._lock:
            record = self.get(job_id)
            record.info = info
            record.updated_at = time.time()
            self._persist(record)

    def _run(self, job_id: str, fn: JobCallable) -> dict[str, Any]:
        context = JobContext(job_id=job_id, cancel_event=self.get(job_id).cancel_event, store=self)
        with self._lock:
            record = self.get(job_id)
            record.status = "running"
            record.updated_at = time.time()
            self._persist(record)

        try:
            result = fn(context)
        except JobCancelledError:
            with self._lock:
                record = self.get(job_id)
                record.status = "cancelled"
                record.error = {"code": "JOB_CANCELLED", "message": "The job was cancelled."}
                record.updated_at = time.time()
                self._persist(record)
            raise
        except Exception as exc:
            with self._lock:
                record = self.get(job_id)
                record.status = "failed"
                # Our own errors carry a stable public code (LIVE_NOT_READY, ...);
                # anything else falls back to the exception class name.
                error: dict[str, Any] = {
                    "code": getattr(exc, "code", None) or exc.__class__.__name__,
                    "message": str(exc),
                }
                detail = getattr(exc, "detail", None)
                if detail:
                    error["detail"] = _redact(str(detail))
                record.error = error
                record.updated_at = time.time()
                self._persist(record)
            raise

        with self._lock:
            record = self.get(job_id)
            record.status = "succeeded"
            record.result = result
            record.files = list(result.get("files", []))
            if isinstance(result.get("info"), dict):
                record.info = result["info"]
            record.updated_at = time.time()
            self._persist(record)
        return result

    def _restore(self) -> None:
        if self._repository is None:
            return

        now = time.time()
        with self._lock:
            for payload in self._repository.load_all():
                record = _record_from_payload(payload)
                if record.status == "waiting" and record.request:
                    # Nothing was downloaded yet; the caller rebuilds the job from
                    # its stored request and calls resume().
                    self._pending_resume.append(record.job_id)
                elif record.status in UNFINISHED_STATUSES:
                    record.status = "failed"
                    record.error = {
                        "code": "JOB_INTERRUPTED",
                        "message": "The server restarted before this job finished.",
                    }
                    record.updated_at = now
                    record.logs.append(
                        {
                            "time": now,
                            "level": "warning",
                            "message": "Job marked failed because the server restarted.",
                        }
                    )
                    self._persist(record)
                self._records[record.job_id] = record

    def _persist(self, record: JobRecord) -> None:
        if self._repository is not None:
            self._repository.save(_record_payload(record))


def _compact_progress(progress: dict[str, Any]) -> dict[str, Any]:
    keys = {
        "status",
        "filename",
        "downloaded_bytes",
        "total_bytes",
        "total_bytes_estimate",
        "speed",
        "eta",
        "elapsed",
        "tmpfilename",
        # running totals across video/audio streams (see YtdlpService.download)
        "cumulative_downloaded_bytes",
        "cumulative_total_bytes",
        # waiting-for-VOD bookkeeping (see YtdlpService.is_vod_ready)
        "live_status",
        "title",
        "checks",
        "first_check_at",
        "waited_seconds",
        "next_check_at",
    }
    compact = {key: _json_safe(progress.get(key)) for key in keys if key in progress}

    info = progress.get("info_dict")
    if isinstance(info, dict):
        safe_info = {
            key: _json_safe(info.get(key))
            for key in {
                "id",
                "title",
                "webpage_url",
                "extractor",
                "extractor_key",
                "playlist_index",
                "playlist_count",
                "playlist_title",
            }
            if key in info
        }
        if safe_info:
            compact["info"] = safe_info

    return compact


def _json_safe(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


_URL_CREDENTIALS_RE = re.compile(r"://[^/\s@]+@")
_SECRET_LABEL_RE = re.compile(
    r"(?i)(cookie|authorization|x-youtube-identity-token|netrc)\s*[:=]\s*[^\r\n]+"
)


def _redact(message: str) -> str:
    text = str(message)
    # Mask credentials embedded in URLs/proxies (e.g. socks5h://user:pass@host).
    text = _URL_CREDENTIALS_RE.sub("://<redacted>@", text)
    # Mask every "secret-label: value" pair, not only the first occurrence.
    text = _SECRET_LABEL_RE.sub(lambda m: f"{m.group(1)}=<redacted>", text)
    return text


def _record_payload(record: JobRecord) -> dict[str, Any]:
    return {
        "job_id": record.job_id,
        "kind": record.kind,
        "status": record.status,
        "created_at": record.created_at,
        "updated_at": record.updated_at,
        "progress": record.progress,
        "result": record.result,
        "error": record.error,
        "logs": record.logs,
        "files": record.files,
        "info": record.info,
        "request": record.request,
    }


def _record_from_payload(payload: dict[str, Any]) -> JobRecord:
    return JobRecord(
        job_id=str(payload["job_id"]),
        kind=str(payload["kind"]),
        status=str(payload["status"]),
        created_at=float(payload["created_at"]),
        updated_at=float(payload["updated_at"]),
        progress=dict(payload.get("progress") or {}),
        result=payload.get("result") if isinstance(payload.get("result"), dict) else None,
        error=payload.get("error") if isinstance(payload.get("error"), dict) else None,
        logs=list(payload.get("logs") or []),
        files=list(payload.get("files") or []),
        info=payload.get("info") if isinstance(payload.get("info"), dict) else None,
        request=payload.get("request") if isinstance(payload.get("request"), dict) else None,
    )
