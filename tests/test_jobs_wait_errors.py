import time
import unittest
from pathlib import Path

from ytdlp_mcp.errors import DownloadError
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


class WaitErrorHandlingTests(unittest.TestCase):
    def _store(self):
        return JobStore(
            Policy(
                output_root=Path("/tmp/ytdlp-mcp-test"),
                live_wait_interval_seconds=0.01,
                live_wait_timeout_seconds=5,
            )
        )

    def test_first_check_error_fails_with_public_code_and_detail(self):
        store = self._store()

        def broken(context):
            raise DownloadError("yt-dlp failed while probing the URL.", detail="not available")

        record = store.submit("video", lambda context: {"ok": True}, wait_until=broken)

        final = _wait_for(store, record.job_id, {"failed"})
        self.assertEqual(final.error["code"], "DOWNLOAD_FAILED")
        self.assertEqual(final.error["detail"], "not available")

    def test_transient_errors_after_a_good_check_are_tolerated(self):
        store = self._store()
        calls = []

        def flaky(context):
            calls.append(1)
            n = len(calls)
            if n == 1:
                return False  # first probe fine: still live
            if n in (2, 3):
                raise DownloadError("probe hiccup", detail="timeout")
            return True  # recovered

        record = store.submit("video", lambda context: {"ok": True}, wait_until=flaky)

        final = _wait_for(store, record.job_id, {"succeeded", "failed"})
        self.assertEqual(final.status, "succeeded")
        self.assertTrue(any("hiccup" in entry["message"] for entry in final.logs))

    def test_persistent_errors_eventually_fail(self):
        store = self._store()
        calls = []

        def dying(context):
            calls.append(1)
            if len(calls) == 1:
                return False
            raise DownloadError("probe broken", detail="gone")

        record = store.submit("video", lambda context: {"ok": True}, wait_until=dying)

        final = _wait_for(store, record.job_id, {"failed"})
        self.assertEqual(final.error["code"], "DOWNLOAD_FAILED")
        self.assertGreaterEqual(len(calls), 4)


if __name__ == "__main__":
    unittest.main()
