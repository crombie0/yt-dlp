import unittest
from pathlib import Path

from ytdlp_mcp.options import build_download_options
from ytdlp_mcp.policy import Policy


class FragmentPolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = Policy(output_root=Path("/tmp/ytdlp-mcp-test"))

    def test_video_download_aborts_on_unavailable_fragments(self):
        options = build_download_options(self.policy, kind="video", playlist_items="1")
        self.assertFalse(options["skip_unavailable_fragments"])
        self.assertGreaterEqual(options["fragment_retries"], 5)

    def test_audio_download_aborts_on_unavailable_fragments(self):
        options = build_download_options(self.policy, kind="audio", playlist_items="1")
        self.assertFalse(options["skip_unavailable_fragments"])


if __name__ == "__main__":
    unittest.main()
