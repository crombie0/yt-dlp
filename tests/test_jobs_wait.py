import time
import unittest
from pathlib import Path

from ytdlp_mcp.jobs import JobStore
from ytdlp_mcp.policy import Policy


def _wait_for(store, job_id, statuses, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        record = store.get(job_id)
        if record.status in statuses:
            return record
        time.sleep(0.01)
    raise AssertionError(f"job {job_id} stuck in {store.get(job_id).status}")


class WaitingJobTests(unittest.TestCase):
    def _policy(self, **overrides):
        base = dict(
            output_root=Path("/tmp/ytdlp-mcp-test"),
            max_concurrent_jobs=1,
            live_wait_interval_seconds=0.01,
            live_wait_timeout_seconds=5,
        )
        base.update(overrides)
        return Policy(**base)

    def test_waiting_job_runs_once_precondition_is_true(self):
        store = JobStore(self._policy())
        calls = []

        def ready(context):
            calls.append(time.time())
            return len(calls) >= 3

        record = store.submit("video", lambda context: {"ok": True}, wait_until=ready)

        self.assertEqual(record.status, "waiting")
        final = _wait_for(store, record.job_id, {"succeeded", "failed"})
        self.assertEqual(final.status, "succeeded")
        self.assertGreaterEqual(len(calls), 3)

    def test_waiting_job_does_not_occupy_a_download_slot(self):
        store = JobStore(self._policy(max_concurrent_jobs=1))
        waiting = store.submit(
            "video", lambda context: {"ok": True}, wait_until=lambda context: False
        )
        normal = store.submit("video", lambda context: {"ok": True})

        final = _wait_for(store, normal.job_id, {"succeeded", "failed"}, timeout=2.0)

        self.assertEqual(final.status, "succeeded")
        self.assertEqual(store.get(waiting.job_id).status, "waiting")
        self.assertEqual(store.active_count(), 0)
        store.cancel(waiting.job_id)

    def test_cancel_stops_a_waiting_job(self):
        store = JobStore(self._policy())
        record = store.submit(
            "video", lambda context: {"ok": True}, wait_until=lambda context: False
        )

        store.cancel(record.job_id)

        final = _wait_for(store, record.job_id, {"cancelled"})
        self.assertEqual(final.error["code"], "JOB_CANCELLED")

    def test_waiting_job_times_out(self):
        store = JobStore(self._policy(live_wait_timeout_seconds=0.05))
        record = store.submit(
            "video", lambda context: {"ok": True}, wait_until=lambda context: False
        )

        final = _wait_for(store, record.job_id, {"failed"})

        self.assertEqual(final.error["code"], "WAIT_TIMEOUT")

    def test_precondition_error_fails_the_job(self):
        store = JobStore(self._policy())

        def broken(context):
            raise RuntimeError("probe exploded")

        record = store.submit("video", lambda context: {"ok": True}, wait_until=broken)

        final = _wait_for(store, record.job_id, {"failed"})
        self.assertEqual(final.error["code"], "RuntimeError")

    def test_waiting_jobs_restore_as_interrupted(self):
        from tempfile import TemporaryDirectory

        from ytdlp_mcp.job_repository import SQLiteJobRepository

        with TemporaryDirectory() as root:
            db_path = Path(root) / "jobs.sqlite3"
            SQLiteJobRepository(db_path).save(
                {
                    "job_id": "job-w",
                    "kind": "video",
                    "status": "waiting",
                    "created_at": 1.0,
                    "updated_at": 2.0,
                    "progress": {},
                    "result": None,
                    "error": None,
                    "logs": [],
                    "files": [],
                    "info": None,
                }
            )
            restored = JobStore(Policy(output_root=Path(root), job_db_path=db_path))
            self.assertEqual(restored.get("job-w").status, "failed")
            self.assertEqual(restored.get("job-w").error["code"], "JOB_INTERRUPTED")


if __name__ == "__main__":
    unittest.main()
