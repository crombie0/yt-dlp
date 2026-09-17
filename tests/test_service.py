import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fake_yt_dlp import BASE_INFO, fake_yt_dlp_module

from ytdlp_mcp.errors import DownloadError, JobCancelledError
from ytdlp_mcp.jobs import JobContext, JobStore
from ytdlp_mcp.policy import Policy
from ytdlp_mcp.service import YtdlpService, _JobLogger


class JobLoggerCancellationTests(unittest.TestCase):
    def test_logger_raises_when_cancel_requested(self):
        store = JobStore(Policy(output_root=Path("/tmp/ytdlp-mcp-test")))
        record = store.submit("video", lambda context: {"ok": True})
        record.future.result(timeout=2)
        context = JobContext(job_id=record.job_id, cancel_event=record.cancel_event, store=store)
        logger = _JobLogger(context)

        logger.debug("[download] fragment not found; Skipping fragment 1 ...")
        record.cancel_event.set()

        with self.assertRaises(JobCancelledError):
            logger.debug("[download] fragment not found; Skipping fragment 2 ...")


def _setup(root: str, fake, info: dict, probe_duration: float):
    policy = Policy(
        output_root=Path(root) / "downloads",
        download_archive_path=Path(root) / "archive.txt",
        job_db_path=Path(root) / "jobs.sqlite3",
        allow_local_urls=True,
    )
    fake.info = dict(info)
    service = YtdlpService(policy, duration_probe=lambda path: probe_duration)
    store = JobStore(policy)
    # Register a real job so progress/log writes from the service land somewhere.
    record = store.submit("video", lambda context: {"ok": True})
    record.future.result(timeout=2)
    context = JobContext(job_id=record.job_id, cancel_event=threading.Event(), store=store)
    return policy, service, context


class ServiceDownloadTests(unittest.TestCase):
    def test_incomplete_download_fails_job_and_cleans_archive(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            policy, service, context = _setup(root, fake, BASE_INFO, 82.0)
            policy.resolved_download_archive_path.write_text("youtube abc\n", encoding="utf-8")

            with self.assertRaises(DownloadError) as caught:
                service.download("http://127.0.0.1/v", context, kind="video")

            self.assertEqual(caught.exception.code, "DOWNLOAD_INCOMPLETE")
            self.assertEqual(policy.resolved_download_archive_path.read_text(encoding="utf-8"), "")
            self.assertFalse((policy.resolved_output_root / "abc.mp4").exists())
            self.assertTrue((policy.resolved_output_root / "abc.incomplete.mp4").exists())

    def test_complete_download_succeeds_with_integrity_report(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            policy, service, context = _setup(root, fake, BASE_INFO, 3388.0)

            result = service.download("http://127.0.0.1/v", context, kind="video")

            self.assertTrue(result["ok"])
            self.assertTrue(result["integrity"]["checked"])
            self.assertEqual(len(result["files"]), 1)

    def test_post_live_video_is_rejected_by_default(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            info = dict(BASE_INFO, live_status="post_live")
            policy, service, context = _setup(root, fake, info, 3388.0)

            with self.assertRaises(DownloadError) as caught:
                service.download("http://127.0.0.1/v", context, kind="video")

            self.assertEqual(caught.exception.code, "LIVE_NOT_READY")
            self.assertIn("post_live", str(caught.exception))
            self.assertFalse((policy.resolved_output_root / "abc.mp4").exists())

    def test_post_live_video_downloads_when_allow_live(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            info = dict(BASE_INFO, live_status="post_live")
            policy, service, context = _setup(root, fake, info, 3388.0)

            result = service.download("http://127.0.0.1/v", context, kind="video", allow_live=True)

            self.assertTrue(result["ok"])


class VodReadinessTests(unittest.TestCase):
    def test_post_live_is_not_ready_and_records_waiting_progress(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            info = dict(BASE_INFO, live_status="post_live")
            policy, service, context = _setup(root, fake, info, 3388.0)

            ready = service.is_vod_ready("http://127.0.0.1/v", context)

            self.assertFalse(ready)
            progress = context.store.get(context.job_id).progress
            self.assertEqual(progress["status"], "waiting_for_vod")
            self.assertEqual(progress["live_status"], "post_live")
            self.assertEqual(progress["title"], "t")

    def test_is_live_is_not_ready(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            info = dict(BASE_INFO, live_status="is_live")
            policy, service, context = _setup(root, fake, info, 3388.0)

            self.assertFalse(service.is_vod_ready("http://127.0.0.1/v", context))

    def test_was_live_and_plain_videos_are_ready(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            policy, service, context = _setup(
                root, fake, dict(BASE_INFO, live_status="was_live"), 3388.0
            )
            self.assertTrue(service.is_vod_ready("http://127.0.0.1/v", context))

            fake.info = dict(BASE_INFO)  # no live_status at all
            self.assertTrue(service.is_vod_ready("http://127.0.0.1/v", context))


if __name__ == "__main__":
    unittest.main()
