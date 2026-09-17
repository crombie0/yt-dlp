import time
import unittest
from pathlib import Path

from ytdlp_mcp.errors import JobCancelledError
from ytdlp_mcp.jobs import JobStore
from ytdlp_mcp.policy import Policy


class RunningJobCancelTests(unittest.TestCase):
    def test_cancel_running_job_exposes_cancel_requested_until_worker_stops(self):
        store = JobStore(Policy(output_root=Path("/tmp/ytdlp-mcp-test"), max_concurrent_jobs=1))

        def run(context):
            for _ in range(50):
                time.sleep(0.02)
                context.check_cancelled()
            return {"ok": True}

        record = store.submit("video", run)
        time.sleep(0.05)
        cancelled = store.cancel(record.job_id)

        self.assertEqual(cancelled.status, "running")
        self.assertTrue(cancelled.public_dict()["cancel_requested"])
        with self.assertRaises(JobCancelledError):
            record.future.result(timeout=2)
        self.assertEqual(store.get(record.job_id).status, "cancelled")


if __name__ == "__main__":
    unittest.main()
