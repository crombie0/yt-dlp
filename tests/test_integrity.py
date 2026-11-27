import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from ytdlp_mcp.errors import IncompleteDownloadError
from ytdlp_mcp.integrity import remove_archive_entries, verify_media_duration


class RemoveArchiveEntriesTests(unittest.TestCase):
    def test_removes_only_matching_lines(self):
        with TemporaryDirectory() as root:
            archive = Path(root) / "archive.txt"
            archive.write_text("youtube abc\nyoutube def\nvimeo 123\n", encoding="utf-8")

            removed = remove_archive_entries(archive, extractor_key="Youtube", media_id="def")

            self.assertEqual(removed, 1)
            self.assertEqual(archive.read_text(encoding="utf-8"), "youtube abc\nvimeo 123\n")

    def test_missing_archive_is_a_noop(self):
        removed = remove_archive_entries(
            Path("/nonexistent/archive.txt"), extractor_key="Youtube", media_id="x"
        )
        self.assertEqual(removed, 0)


class VerifyMediaDurationTests(unittest.TestCase):
    def test_short_media_is_reported_incomplete_and_renamed(self):
        with TemporaryDirectory() as root:
            media = Path(root) / "video.mp4"
            media.write_bytes(b"x")

            with self.assertRaises(IncompleteDownloadError) as caught:
                verify_media_duration([media], expected_duration=3388, probe=lambda path: 82.0)

            self.assertFalse(media.exists())
            renamed = Path(root) / "video.incomplete.mp4"
            self.assertTrue(renamed.exists())
            self.assertIn("82", str(caught.exception.detail))
            self.assertEqual(caught.exception.renamed_files, [str(renamed)])

    def test_media_within_tolerance_passes(self):
        with TemporaryDirectory() as root:
            media = Path(root) / "video.mp4"
            media.write_bytes(b"x")

            report = verify_media_duration(
                [media], expected_duration=3388, probe=lambda path: 3380.0
            )

            self.assertTrue(report["checked"])
            self.assertTrue(media.exists())
            self.assertEqual(report["files"][0]["duration"], 3380.0)

    def test_unknown_expected_duration_skips_check(self):
        with TemporaryDirectory() as root:
            media = Path(root) / "video.mp4"
            media.write_bytes(b"x")

            report = verify_media_duration([media], expected_duration=None, probe=lambda path: 1.0)

            self.assertFalse(report["checked"])
            self.assertTrue(media.exists())

    def test_probe_failure_skips_check(self):
        with TemporaryDirectory() as root:
            media = Path(root) / "video.mp4"
            media.write_bytes(b"x")

            report = verify_media_duration([media], expected_duration=3388, probe=lambda path: None)

            self.assertFalse(report["checked"])
            self.assertTrue(media.exists())


if __name__ == "__main__":
    unittest.main()
