import shutil
import unittest

from ytdlp_mcp.egress import _curl_command


@unittest.skipUnless(shutil.which("curl"), "curl is not installed")
class CurlCommandTests(unittest.TestCase):
    def test_does_not_follow_redirects(self):
        # Regression: following redirects would let a crafted URL bounce the
        # egress check to a local/internal address (SSRF), since validate_url
        # only vets the initial URL.
        command = _curl_command(
            "https://api.ipify.org?format=json", proxy=None, timeout=10
        )
        self.assertNotIn("--location", command)
        self.assertNotIn("-L", command)
        self.assertEqual(command[-1], "https://api.ipify.org?format=json")

    def test_proxy_is_passed_through(self):
        command = _curl_command(
            "https://api.ipify.org", proxy="socks5h://127.0.0.1:1080", timeout=5
        )
        self.assertIn("--proxy", command)
        self.assertEqual(command[command.index("--proxy") + 1], "socks5h://127.0.0.1:1080")


if __name__ == "__main__":
    unittest.main()
