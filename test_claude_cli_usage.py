"""Opt-in Claude CLI /usage sampling, without running the real CLI."""

import datetime
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import claude_cli_usage
import hmhub


# Reset dates are generated relative to today: a fixed date would pass and the
# (correctly) expired window would read as "--".
_TOMORROW = datetime.datetime.now() + datetime.timedelta(days=1)
_NEXT_WEEK = datetime.datetime.now() + datetime.timedelta(days=6)
OUTPUT = f"""You are currently using your subscription to power your Claude Code usage

Current session: 17% used · resets {_TOMORROW:%b} {_TOMORROW.day}, 5:50am
Current week (all models): 9% used · resets {_NEXT_WEEK:%b} {_NEXT_WEEK.day}, 1pm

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
        with patch("subprocess.run", return_value=completed("Something new\n")):
            self.assertFalse(poller.run())
        self.assertIn("Something new", poller.last_error)
        self.assertEqual(poller.last_error_kind, "format")
        self.assertFalse(self.cache.exists())
        self.assertGreaterEqual(poller.delay(), 899)

    def test_login_problems_are_classified_and_retried_at_normal_interval(self):
        # Observed with an expired subscription login: cost summary only, exit 0.
        expired = "Total cost:            $0.0000\nTotal duration (API):  0s\n"
        for output in ("Please run /login\n", expired):
            poller = claude_cli_usage.UsagePoller()
            with patch("subprocess.run", return_value=completed(output)):
                self.assertFalse(poller.run())
            self.assertEqual(poller.last_error_kind, "login")
            self.assertLessEqual(poller.delay(), poller.interval)
            self.assertEqual(poller.state()["kind"], "login")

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

    def test_failing_cli_falls_back_to_desktop_with_notice_then_recovers(self):
        poller = claude_cli_usage.UsagePoller()
        with patch("subprocess.run", return_value=completed(OUTPUT)):
            self.assertTrue(poller.run())
        last_ok = hmhub.claude_usage(poller.state())
        self.assertEqual((last_ok["mode"], last_ok["notice"]), ("CLI", None))

        desktop = hmhub._sample("Claude", "Claude Desktop", hmhub.time.time() - 60,
                                {"used": 6.0, "resets_at": None}, {"used": 1.0, "resets_at": None})
        with patch("hmhub._claude_desktop_usage", return_value=desktop):
            with patch("subprocess.run", return_value=completed("Please run /login\n")):
                self.assertFalse(poller.run())
            item = hmhub.claude_usage(poller.state())
            # Desktop is older than the cached CLI sample, but CLI is failing.
            self.assertEqual(item["mode"], "Desktop")
            self.assertEqual(item["notice"], "CLI login expired")
            self.assertEqual(item["cli_last_ok"], last_ok["sample_time"])
            self.assertEqual(item["short"]["used"], 6.0)
            self.assertIn("CLI login expired, last CLI sample", hmhub.format_usage(item))

            with patch("subprocess.run", return_value=completed(OUTPUT)):
                self.assertTrue(poller.run())
            item = hmhub.claude_usage(poller.state())
            self.assertEqual((item["mode"], item["notice"]), ("CLI", None))
            self.assertEqual(item["short"]["used"], 17.0)

    def test_missing_cli_notice(self):
        poller = claude_cli_usage.UsagePoller()
        with patch("claude_cli_usage.find_claude",
                   side_effect=claude_cli_usage.UsageUnavailable("not found", 1800, "missing")):
            poller.run()
        self.assertEqual(hmhub.claude_usage(poller.state())["notice"], "CLI not found")

    def test_mode_and_notice_change_the_screen_signature(self):
        import monitor
        base = hmhub.all_usage()
        changed = hmhub.all_usage()
        changed["claude"]["notice"] = "CLI login expired"
        self.assertNotEqual(monitor.usage_signature(base), monitor.usage_signature(changed))

    def test_fallback_screen_renders(self):
        import usage_image
        usage = hmhub.all_usage()
        usage["claude"].update(mode="Desktop", notice="CLI login expired",
                               cli_last_ok=hmhub.dt.datetime.now().astimezone().isoformat())
        image = usage_image.render_image(usage=usage)
        self.assertEqual(image.size, (usage_image.WIDTH, usage_image.HEIGHT))

    def test_reset_times_are_parsed(self):
        import datetime as dt
        zone = dt.timezone(dt.timedelta(hours=13))
        now = dt.datetime(2026, 12, 6, 19, 32, tzinfo=zone).timestamp()
        text = ("Current session: 18% used \u00b7 resets Dec 6, 8:50pm (Etc/GMT-13)\n"
                "Current week (all models): 3% used \u00b7 resets Dec 13, 1pm (Etc/GMT-13)\n")
        with patch("claude_cli_usage._zone", return_value=zone):
            record = claude_cli_usage.parse_usage(text, now)
        self.assertEqual(record["five_hour"]["resets_at"],
                         dt.datetime(2026, 12, 6, 20, 50, tzinfo=zone).timestamp())
        self.assertEqual(record["seven_day"]["resets_at"],
                         dt.datetime(2026, 12, 13, 13, 0, tzinfo=zone).timestamp())

    def test_reset_year_rollover_and_missing_reset(self):
        import datetime as dt
        zone = dt.timezone(dt.timedelta(hours=13))
        now = dt.datetime(2026, 12, 31, 22, 0, tzinfo=zone).timestamp()
        text = ("Current session: 5% used \u00b7 resets Jan 2, 9am (Etc/GMT-13)\n"
                "Current week (all models): 3% used\n")
        with patch("claude_cli_usage._zone", return_value=zone):
            record = claude_cli_usage.parse_usage(text, now)
        self.assertEqual(record["five_hour"]["resets_at"],
                         dt.datetime(2027, 1, 2, 9, 0, tzinfo=zone).timestamp())
        self.assertIsNone(record["seven_day"]["resets_at"])

    def test_reset_is_drawn_and_changes_signature(self):
        import monitor
        import usage_image
        soon = hmhub.time.time() + 3600
        self.assertTrue(usage_image._reset_candidates(soon)[0].startswith("reset "))
        self.assertEqual(usage_image._reset_candidates(None), [])
        self.assertEqual(usage_image._reset_candidates(hmhub.time.time() - 60), [])
        base = hmhub.all_usage()
        later = hmhub.all_usage()
        later["claude"]["short"]["resets_at"] = soon
        self.assertNotEqual(monitor.usage_signature(base), monitor.usage_signature(later))
        image = usage_image.render_image(usage=later)
        self.assertEqual(image.size, (usage_image.WIDTH, usage_image.HEIGHT))

    def test_interval_has_a_floor(self):
        self.assertEqual(claude_cli_usage.UsagePoller(10).interval, claude_cli_usage.MIN_INTERVAL)


if __name__ == "__main__":
    unittest.main()
