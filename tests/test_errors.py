import unittest

from ytdlp_mcp.errors import PolicyError, to_error_payload


class ToErrorPayloadTests(unittest.TestCase):
    def test_known_error_keeps_its_public_message(self):
        payload = to_error_payload(PolicyError("URL is blocked.", detail="x"))

        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "POLICY_DENIED")
        self.assertEqual(payload["error"]["message"], "URL is blocked.")

    def test_unexpected_error_does_not_leak_internals(self):
        # Regression: raw exception text (paths, secrets, stack fragments) must
        # not reach the client for unhandled errors.
        secret = "/opt/data/secret/config token=abc123xyz"
        payload = to_error_payload(RuntimeError(secret))

        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "UNEXPECTED_ERROR")
        self.assertNotIn("abc123xyz", str(payload))
        self.assertNotIn("/opt/data/secret", str(payload))


if __name__ == "__main__":
    unittest.main()
