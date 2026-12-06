"""Changed-quota updates, periodic refresh and reconnection without hardware."""

import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from monitor import (DEFAULT_IDLE_REFRESH_SECONDS, RuntimeLock, UsageMonitor, is_running,
                     next_time_change, usage_signature)
from source_events import next_check_delay


def quota():
    return {key: {"name": name, "sample_time": "2026-12-05T18:00:00+13:00",
                  "stale": False, "short": {"used": 0.0}, "long": {"used": 7.0}}
            for key, name in (("codex", "Codex"), ("claude", "Claude"))}


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.runtime = Path(self.temporary.name)
        self.data = quota()
        self.patches = [
            patch("monitor.all_usage", side_effect=lambda *_: copy.deepcopy(self.data)),
            patch("monitor.render_image"), patch("monitor.save_preview"),
            patch("monitor.frame_from_image", return_value=b"frame"),
            patch("monitor.HubX"),
        ]
        self.mocks = [p.start() for p in self.patches]
        for p in self.patches:
            self.addCleanup(p.stop)
        self.hub = self.mocks[-1]

    def create_monitor(self):
        return UsageMonitor("COM3", self.runtime / "preview.png", self.runtime)

    def test_sample_time_alone_does_not_trigger_flash_write(self):
        before = usage_signature(self.data)
        self.data["claude"]["sample_time"] = "2026-12-05T18:10:00+13:00"
        self.assertEqual(before, usage_signature(self.data))
        self.data["claude"]["stale"] = True
        self.assertNotEqual(before, usage_signature(self.data))

    def test_changed_usage_updates_after_one_minute_and_survives_restart(self):
        first = self.create_monitor()
        self.assertEqual(first.poll(), "uploaded")
        self.hub.reset_mock()
        restarted = self.create_monitor()
        self.assertEqual(restarted.poll(), "up to date")
        self.data["claude"]["short"]["used"] = 10.0
        self.assertEqual(restarted.poll(), "waiting for upload interval")
        self.hub.assert_not_called()
        with patch("monitor.time.time", return_value=first.last_upload + 61):
            self.assertEqual(restarted.poll(), "uploaded")
        self.hub.assert_called_once()
        self.assertEqual(restarted.last_upload_reason, "usage changed")

    def test_sub_percent_noise_does_not_trigger_flash_write(self):
        before = usage_signature(self.data)
        self.data["codex"]["long"]["used"] = 7.3
        self.assertEqual(before, usage_signature(self.data))
        self.data["codex"]["long"]["used"] = 7.6
        self.assertNotEqual(before, usage_signature(self.data))

    def test_time_driven_changes_are_scheduled_without_idle_refresh(self):
        now = 1_800_000_000.0
        sample = __import__("datetime").datetime.fromtimestamp(now - 60).astimezone().isoformat()
        for item in self.data.values():
            item.update(sample_time=sample)
            item["short"]["resets_at"] = None
            item["long"]["resets_at"] = None
        # Fresh sample: the next screen change is the 30-minute stale marker.
        self.assertAlmostEqual(next_time_change(self.data, now), now - 60 + 1800 + 1)
        self.data["codex"]["short"]["resets_at"] = now + 120
        self.assertAlmostEqual(next_time_change(self.data, now), now + 121)
        monitor = self.create_monitor()
        monitor.status = {"state": "up to date"}
        monitor.last_upload = now
        monitor.next_time_change = now + 121
        with patch("source_events.time.time", return_value=now):
            delay = next_check_delay(monitor, active=False, native_events=True, last_check=0)
        self.assertAlmostEqual(delay, 121)

    def test_unchanged_usage_refreshes_at_idle_interval_not_before(self):
        first = self.create_monitor()
        self.assertEqual(first.poll(), "uploaded")
        uploaded_at = first.last_upload
        self.hub.reset_mock()
        self.mocks[1].reset_mock()
        restarted = self.create_monitor()
        with patch("monitor.time.time", return_value=uploaded_at + DEFAULT_IDLE_REFRESH_SECONDS - 1):
            self.assertEqual(restarted.poll(), "up to date")
        self.hub.assert_not_called()
        self.mocks[1].assert_not_called()
        with patch("monitor.time.time", return_value=uploaded_at + DEFAULT_IDLE_REFRESH_SECONDS):
            self.assertEqual(restarted.poll(), "uploaded")
        self.assertEqual(restarted.last_upload_reason, "periodic refresh")
        self.mocks[1].assert_called_once()

    def test_multiple_changes_within_minute_are_combined_into_latest_sample(self):
        monitor = self.create_monitor()
        self.assertEqual(monitor.poll(), "uploaded")
        uploaded_at = monitor.last_upload
        self.hub.reset_mock()
        self.mocks[1].reset_mock()
        self.data["claude"]["short"]["used"] = 10.0
        with patch("monitor.time.time", return_value=uploaded_at + 20):
            self.assertEqual(monitor.poll(), "waiting for upload interval")
        self.data["claude"]["short"]["used"] = 12.0
        with patch("monitor.time.time", return_value=uploaded_at + 60):
            self.assertEqual(monitor.poll(), "uploaded")
        self.hub.assert_called_once()
        rendered_usage = self.mocks[1].call_args.kwargs["usage"]
        self.assertEqual(rendered_usage["claude"]["short"]["used"], 12.0)

    def test_disconnection_retries_without_marking_upload_successful(self):
        monitor = self.create_monitor()
        self.hub.side_effect = OSError("device unplugged")
        self.assertEqual(monitor.poll(), "device or data unavailable")
        self.assertEqual(monitor.last_upload, 0)
        self.assertEqual(monitor.poll(), "retry pending")
        self.hub.side_effect = None
        monitor.retry_after = 0
        self.assertEqual(monitor.poll(), "uploaded")

    def test_lock_prevents_duplicate_monitor_and_releases_on_close(self):
        self.assertFalse(is_running(self.runtime))
        with RuntimeLock(self.runtime):
            self.assertTrue(is_running(self.runtime))
            with self.assertRaises(RuntimeError):
                RuntimeLock(self.runtime)
        self.assertFalse(is_running(self.runtime))


if __name__ == "__main__":
    unittest.main()
