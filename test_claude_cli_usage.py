"""Opt-in Claude CLI /usage sampling, without running the real CLI."""

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import claude_cli_usage
import hmhub


OUTPUT = """You are currently using your subscription to power your Claude Code usage

Current session: 17% used · resets Dec 6, 5:50am (Pacific/Auckland)
Current week (all models): 9% used · resets Dec 6, 1pm (Pacific/Auckland)

What's contributing to your usage?
"""


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class ClaudeCliUsageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.cache = root / "claude-cli.json"
        for target, value in (("claude_cli_usage.CLI_CACHE", self.cache),
                              ("hmhub.CLI_CACHE", self.cache),
                              ("hmhub.CACHE", root / "hook.json"),
                              ("hmhub.claude_history_paths", lambda: []),
                              ("claude_cli_usage.find_claude", lambda: "claude")):
            p = patch(target, value)
            p.start()
            self.addCleanup(p.stop)

    def test_usage_output_becomes_newest_claude_source(self):
        with patch("subprocess.run", return_value=completed(OUTPUT)) as run:
            self.assertTrue(claude_cli_usage.UsagePoller().run())
        command = run.call_args.args[0]
        self.assertEqual(command[1:], ["-p", "/usage", "--no-session-persistence"])
        item = hmhub.claude_usage()
        self.assertEqual(item["source"], "Claude CLI")
        self.assertEqual((item["short"]["used"], item["long"]["used"]), (17.0, 9.0))

    def test_unrecognised_output_is_an_error_not_a_number(self):
        poller = claude_cli_usage.UsagePoller()
        with patch("subprocess.run", return_value=completed("Please run /login\n")):
            self.assertFalse(poller.run())
        self.assertIn("Please run /login", poller.last_error)
        self.assertFalse(self.cache.exists())
        self.assertGreaterEqual(poller.delay(), 899)

    def test_cli_failure_and_timeout_back_off(self):
        poller = claude_cli_usage.UsagePoller()
        with patch("subprocess.run", return_value=completed(returncode=1, stderr="Not logged in")):
            self.assertFalse(poller.run())
        self.assertIn("Not logged in", poller.last_error)
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("claude", 60)):
            self.assertFalse(poller.run())
        self.assertIn("timed out", poller.last_error)
        self.assertGreaterEqual(poller.delay(), 299)

    def test_missing_cli_explains_how_to_install(self):
        with patch("claude_cli_usage.find_claude",
                   side_effect=claude_cli_usage.UsageUnavailable("Claude Code CLI not found", 1800)):
            poller = claude_cli_usage.UsagePoller()
            self.assertFalse(poller.run())
        self.assertIn("not found", poller.last_error)

    def test_interval_has_a_floor(self):
        self.assertEqual(claude_cli_usage.UsagePoller(10).interval, claude_cli_usage.MIN_INTERVAL)


if __name__ == "__main__":
    unittest.main()
