import sys
import threading
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ytdlp_mcp.errors import DownloadError, JobCancelledError
from ytdlp_mcp.jobs import JobContext, JobStore
from ytdlp_mcp.policy import Policy
from ytdlp_mcp.service import YtdlpService, _JobLogger


class _FakeYoutubeDL:
    """Minimal stand-in for yt_dlp.YoutubeDL driven by FAKE_YT_DLP.info."""

    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        info = dict(FAKE_YT_DLP.info)
        info["webpage_url"] = url
        if not download:
            return info
        match_filter = self.options.get("match_filter")
        if match_filter is not None:
            match_filter(info, incomplete=False)
        home = Path(self.options["paths"]["home"])
        home.mkdir(parents=True, exist_ok=True)
        target = home / f"{info['id']}.mp4"
        target.write_bytes(b"\x00" * 16)
        for hook in self.options.get("progress_hooks", []):
            hook({"status": "finished", "filename": str(target), "downloaded_bytes": 16})
        info["requested_downloads"] = [{"filepath": str(target)}]
        return info

    def sanitize_info(self, info):
        return info


FAKE_YT_DLP = types.SimpleNamespace(info={}, YoutubeDL=_FakeYoutubeDL)


class _FakeModuleContext:
    def __enter__(self):
        self._previous = sys.modules.get("yt_dlp")
        sys.modules["yt_dlp"] = FAKE_YT_DLP
        return FAKE_YT_DLP

    def __exit__(self, *exc):
        if self._previous is not None:
            sys.modules["yt_dlp"] = self._previous
        else:
            sys.modules.pop("yt_dlp", None)
        return False


BASE_INFO = {
    "id": "abc",
    "extractor_key": "Youtube",
    "extractor": "youtube",
    "duration": 3388,
    "title": "t",
}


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


class ServiceDownloadTests(unittest.TestCase):
    def _setup(self, root: str, fake, info: dict, probe_duration: float):
        policy = Policy(
            output_root=Path(root) / "downloads",
            download_archive_path=Path(root) / "archive.txt",
            job_db_path=Path(root) / "jobs.sqlite3",
            allow_local_urls=True,
        )
        fake.info = info
        service = YtdlpService(policy, duration_probe=lambda path: probe_duration)
        store = JobStore(policy)
        # Register a real job so progress/log writes from the service land somewhere.
        record = store.submit("video", lambda context: {"ok": True})
        record.future.result(timeout=2)
        context = JobContext(job_id=record.job_id, cancel_event=threading.Event(), store=store)
        return policy, service, context

    def test_incomplete_download_fails_job_and_cleans_archive(self):
        with TemporaryDirectory() as root, _FakeModuleContext() as fake:
            policy, service, context = self._setup(root, fake, BASE_INFO, 82.0)
            policy.resolved_download_archive_path.write_text("youtube abc\n", encoding="utf-8")

            with self.assertRaises(DownloadError) as caught:
                service.download("http://127.0.0.1/v", context, kind="video")

            self.assertEqual(caught.exception.code, "DOWNLOAD_INCOMPLETE")
            self.assertEqual(policy.resolved_download_archive_path.read_text(encoding="utf-8"), "")
            self.assertFalse((policy.resolved_output_root / "abc.mp4").exists())
            self.assertTrue((policy.resolved_output_root / "abc.incomplete.mp4").exists())

    def test_complete_download_succeeds_with_integrity_report(self):
        with TemporaryDirectory() as root, _FakeModuleContext() as fake:
            policy, service, context = self._setup(root, fake, BASE_INFO, 3388.0)

            result = service.download("http://127.0.0.1/v", context, kind="video")

            self.assertTrue(result["ok"])
            self.assertTrue(result["integrity"]["checked"])
            self.assertEqual(len(result["files"]), 1)

    def test_post_live_video_is_rejected_by_default(self):
        with TemporaryDirectory() as root, _FakeModuleContext() as fake:
            info = dict(BASE_INFO, live_status="post_live")
            policy, service, context = self._setup(root, fake, info, 3388.0)

            with self.assertRaises(DownloadError) as caught:
                service.download("http://127.0.0.1/v", context, kind="video")

            self.assertEqual(caught.exception.code, "LIVE_NOT_READY")
            self.assertIn("post_live", str(caught.exception))
            self.assertFalse((policy.resolved_output_root / "abc.mp4").exists())

    def test_post_live_video_downloads_when_allow_live(self):
        with TemporaryDirectory() as root, _FakeModuleContext() as fake:
            info = dict(BASE_INFO, live_status="post_live")
            policy, service, context = self._setup(root, fake, info, 3388.0)

            result = service.download("http://127.0.0.1/v", context, kind="video", allow_live=True)

            self.assertTrue(result["ok"])


if __name__ == "__main__":
    unittest.main()
