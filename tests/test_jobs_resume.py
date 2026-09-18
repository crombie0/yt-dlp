import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ytdlp_mcp.job_repository import SQLiteJobRepository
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


REQUEST = {"url": "http://127.0.0.1/v", "kind": "video", "wait_for_vod": True}


class WaitingJobPersistenceTests(unittest.TestCase):
    def _policy(self, root: Path) -> Policy:
        return Policy(
            output_root=root / "downloads",
            job_db_path=root / "jobs.sqlite3",
            live_wait_interval_seconds=0.01,
            live_wait_timeout_seconds=5,
        )

    def test_request_is_persisted_with_the_job(self):
        with TemporaryDirectory() as root:
            policy = self._policy(Path(root))
            store = JobStore(policy)
            record = store.submit(
                "video", lambda c: {"ok": True}, wait_until=lambda c: False, request=REQUEST
            )
            store.cancel(record.job_id)
            _wait_for(store, record.job_id, {"cancelled"})

            payloads = {p["job_id"]: p for p in SQLiteJobRepository(policy.job_db_path).load_all()}
            self.assertEqual(payloads[record.job_id]["request"], REQUEST)
            self.assertEqual(store.get(record.job_id).public_dict()["request"], REQUEST)

    def test_waiting_job_with_request_survives_restart_and_can_resume(self):
        with TemporaryDirectory() as root:
            policy = self._policy(Path(root))
            # The "old" store polls slowly so it stays asleep for the rest of the test.
            first = JobStore(
                Policy(
                    output_root=policy.output_root,
                    job_db_path=policy.job_db_path,
                    live_wait_interval_seconds=60,
                    live_wait_timeout_seconds=5,
                )
            )
            record = first.submit(
                "video", lambda c: {"ok": True}, wait_until=lambda c: False, request=REQUEST
            )
            time.sleep(0.05)  # let the first check run and persist

            restored = JobStore(policy)  # simulates a server restart
            resumed = restored.get(record.job_id)
            self.assertEqual(resumed.status, "waiting")
            self.assertEqual([r.job_id for r in restored.pending_resumes()], [record.job_id])

            restored.resume(record.job_id, lambda c: {"ok": True}, wait_until=lambda c: True)

            final = _wait_for(restored, record.job_id, {"succeeded", "failed"})
            self.assertEqual(final.status, "succeeded")
            self.assertTrue(any("resum" in e["message"].lower() for e in final.logs))
            self.assertEqual(restored.pending_resumes(), [])

    def test_waiting_job_without_request_is_interrupted(self):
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

    def test_wait_deadline_counts_from_job_creation(self):
        with TemporaryDirectory() as root:
            policy = Policy(
                output_root=Path(root) / "downloads",
                job_db_path=Path(root) / "jobs.sqlite3",
                live_wait_interval_seconds=0.01,
                live_wait_timeout_seconds=0.2,
            )
            SQLiteJobRepository(policy.job_db_path).save(
                {
                    "job_id": "job-old",
                    "kind": "video",
                    "status": "waiting",
                    "created_at": time.time() - 100,  # created long before the timeout
                    "updated_at": time.time(),
                    "progress": {},
                    "result": None,
                    "error": None,
                    "logs": [],
                    "files": [],
                    "info": None,
                    "request": REQUEST,
                }
            )
            restored = JobStore(policy)
            restored.resume("job-old", lambda c: {"ok": True}, wait_until=lambda c: False)

            final = _wait_for(restored, "job-old", {"failed"})
            self.assertEqual(final.error["code"], "WAIT_TIMEOUT")


class LogHeadPreservationTests(unittest.TestCase):
    def test_truncation_keeps_the_first_lines(self):
        store = JobStore(Policy(output_root=Path("/tmp/ytdlp-mcp-test"), max_log_lines=10))
        record = store.submit("video", lambda c: {"ok": True})
        record.future.result(timeout=2)

        for i in range(30):
            store.append_log(record.job_id, "debug", f"L{i}")

        messages = [e["message"] for e in store.get(record.job_id).logs]
        self.assertEqual(len(messages), 10)
        self.assertEqual(messages[:2], ["L0", "L1"])
        self.assertEqual(messages[-8:], [f"L{i}" for i in range(22, 30)])


if __name__ == "__main__":
    unittest.main()
