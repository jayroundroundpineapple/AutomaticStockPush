"""Bark secret may be a full endpoint URL or just the pasted device key."""
import os
import unittest
from unittest.mock import patch

from src.notifier import configured_targets, normalize_bark_url


class BarkUrlTests(unittest.TestCase):
    def test_full_url_is_kept(self):
        self.assertEqual(normalize_bark_url("https://api.day.app/abc123XYZ"),
                         "https://api.day.app/abc123XYZ")
        self.assertEqual(normalize_bark_url("  http://bark.local/key  "), "http://bark.local/key")

    def test_bare_device_key_builds_default_endpoint(self):
        self.assertEqual(normalize_bark_url("abc123XYZ_-"), "https://api.day.app/abc123XYZ_-")

    def test_invalid_value_is_ignored_instead_of_failing_every_run(self):
        self.assertEqual(normalize_bark_url(""), "")
        self.assertEqual(normalize_bark_url("not a url / with spaces"), "")
        self.assertEqual(normalize_bark_url("ftp://example.org"), "")

    def test_configured_targets_accepts_bare_key_and_drops_garbage(self):
        with patch.dict(os.environ, {"BARK_URL": "abc123XYZ", "PUSHPLUS_TOKEN": "t"}, clear=True):
            targets = configured_targets("intraday", None)
            self.assertEqual(targets["bark"].url, "https://api.day.app/abc123XYZ")
        with patch.dict(os.environ, {"BARK_URL": "bad url", "PUSHPLUS_TOKEN": "t"}, clear=True):
            targets = configured_targets("intraday", None)
            self.assertNotIn("bark", targets)
        with patch.dict(os.environ, {"BARK_URL": "abc123XYZ"}, clear=True):
            self.assertNotIn("bark", configured_targets("daily", None))


if __name__ == "__main__":
    unittest.main()
