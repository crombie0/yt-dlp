import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fake_yt_dlp import BASE_INFO, fake_yt_dlp_module

from ytdlp_mcp.jobs import JobContext, JobStore
from ytdlp_mcp.policy import Policy
from ytdlp_mcp.service import YtdlpService


class CumulativeProgressTests(unittest.TestCase):
    def test_progress_accumulates_across_video_and_audio_streams(self):
        with TemporaryDirectory() as root, fake_yt_dlp_module() as fake:
            policy = Policy(
                output_root=Path(root) / "downloads",
                job_db_path=Path(root) / "jobs.sqlite3",
                allow_local_urls=True,
            )
            fake.info = dict(BASE_INFO)
            video = str(policy.resolved_output_root / "abc.f137.mp4")
            audio = str(policy.resolved_output_root / "abc.f251.webm")
            fake.hook_events = [
                {
                    "status": "downloading",
                    "filename": video,
                    "downloaded_bytes": 100,
                    "total_bytes": 1000,
                },
                {
                    "status": "finished",
                    "filename": video,
                    "downloaded_bytes": 1000,
                    "total_bytes": 1000,
                },
                {
                    "status": "downloading",
                    "filename": audio,
                    "downloaded_bytes": 50,
                    "total_bytes_estimate": 200,
                },
                {
                    "status": "finished",
                    "filename": audio,
                    "downloaded_bytes": 200,
                    "total_bytes": 200,
                },
            ]
            service = YtdlpService(policy, duration_probe=lambda path: 3388.0)
            store = JobStore(policy)
            record = store.submit("video", lambda context: {"ok": True})
            record.future.result(timeout=2)
            context = JobContext(job_id=record.job_id, cancel_event=threading.Event(), store=store)

            result = service.download("http://127.0.0.1/v", context, kind="video")

            progress = store.get(record.job_id).progress
            self.assertEqual(progress["downloaded_bytes"], 200)  # last stream, as yt-dlp reports
            self.assertEqual(progress["cumulative_downloaded_bytes"], 1200)
            self.assertEqual(progress["cumulative_total_bytes"], 1200)
            self.assertEqual(result["total_size_bytes"], 16)  # merged output written by the fake
            self.assertEqual(
                result["file_sizes"], {str(policy.resolved_output_root / "abc.mp4"): 16}
            )


if __name__ == "__main__":
    unittest.main()
