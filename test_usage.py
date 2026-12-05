"""Quota ingestion regressions, without touching real account caches."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import hmhub


class ClaudeUsageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.history = Path(self.temporary.name) / "history.json"
        self.cache = Path(self.temporary.name) / "hook.json"
        self.paths = patch("hmhub.claude_history_paths", return_value=[self.history])
        self.paths.start()
        self.addCleanup(self.paths.stop)
        self.cache_patch = patch("hmhub.CACHE", self.cache)
        self.cache_patch.start()
        self.addCleanup(self.cache_patch.stop)
        cli_patch = patch("hmhub.CLI_CACHE", Path(self.temporary.name) / "cli.json")
        cli_patch.start()
        self.addCleanup(cli_patch.stop)

    def write_history(self, version, samples):
        self.history.write_text(json.dumps({"version": version, "samples": samples}), encoding="utf-8")

    def test_desktop_v2_uses_newest_timestamp_and_keeps_zero(self):
        now = time.time()
        self.write_history(2, [
            {"t": now * 1000, "u": {"fh": 0, "sd": 7}},
            {"t": (now - 100) * 1000, "u": {"fh": 12, "sd": 6}},
        ])
        item = hmhub.claude_usage()
        self.assertEqual(item["source"], "Claude Desktop")
        self.assertEqual((item["short"]["used"], item["long"]["used"]), (0.0, 7.0))
        self.assertFalse(item["stale"])

    def test_desktop_v1_and_expired_five_hour_snapshot(self):
        self.write_history(1, [{"t": (time.time() - 6 * 3600) * 1000, "fh": 80, "sd": 7}])
        item = hmhub.claude_usage()
        self.assertIsNone(item["short"]["used"])
        self.assertEqual(item["long"]["used"], 7.0)
        self.assertTrue(item["stale"])

    def test_newer_code_sample_wins_and_iso_reset_is_parsed(self):
        now = time.time()
        self.write_history(2, [{"t": (now - 60) * 1000, "u": {"fh": 0, "sd": 7}}])
        self.cache.write_text(json.dumps({
            "timestamp": now,
            "five_hour": {"used_percentage": 23, "resets_at": "2099-01-01T00:00:00Z"},
            "seven_day": {"used_percentage": 8},
        }), encoding="utf-8")
        item = hmhub.claude_usage()
        self.assertEqual(item["source"], "Claude Code")
        self.assertEqual(item["short"]["used"], 23.0)
        self.assertGreater(item["short"]["resets_at"], now)

    def test_initial_code_payload_does_not_erase_valid_cache(self):
        original = json.dumps({"timestamp": time.time(), "five_hour": {"used_percentage": 15}})
        self.cache.write_text(original, encoding="utf-8")
        with patch("sys.stdin", io.StringIO('{"model": {}}')), contextlib.redirect_stdout(io.StringIO()):
            hmhub.capture_claude()
        self.assertEqual(self.cache.read_text(encoding="utf-8"), original)

    def test_malformed_hook_input_prints_usage_instead_of_traceback(self):
        out = io.StringIO()
        with patch("sys.stdin", io.StringIO("not json")), contextlib.redirect_stdout(out):
            hmhub.capture_claude()
        self.assertIn("Claude", out.getvalue())
        self.assertFalse(self.cache.exists())

    def test_desktop_history_rereads_after_file_changes(self):
        now = time.time()
        self.write_history(2, [{"t": now * 1000, "u": {"fh": 10, "sd": 7}}])
        self.assertEqual(hmhub.claude_usage()["short"]["used"], 10.0)
        self.write_history(2, [{"t": now * 1000, "u": {"fh": 20, "sd": 7}},
                               {"t": (now + 1) * 1000, "u": {"fh": 42, "sd": 7}}])
        self.assertEqual(hmhub.claude_usage()["short"]["used"], 42.0)

    def test_corrupt_history_is_unknown_instead_of_zero(self):
        self.history.write_text("not json", encoding="utf-8")
        item = hmhub.claude_usage()
        self.assertIsNone(item["short"]["used"])
        self.assertIsNone(item["long"]["used"])

    def test_expired_iso_reset_discards_value(self):
        window = hmhub._window({"used": 91, "reset": "2020-01-01T00:00:00Z"}, "used", "reset")
        self.assertIsNone(window["used"])


if __name__ == "__main__":
    unittest.main()
