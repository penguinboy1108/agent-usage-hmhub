"""Flash cooldown, reconnection and single-instance behavior without hardware."""

import copy
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from monitor import RuntimeLock, UsageMonitor, is_running, usage_signature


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
            patch("monitor.all_usage", side_effect=lambda: copy.deepcopy(self.data)),
            patch("monitor.render"), patch("monitor.image_to_rgb565", return_value=b"frame"),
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

    def test_success_persists_cooldown_across_restart(self):
        first = self.create_monitor()
        self.assertEqual(first.poll(), "uploaded")
        self.hub.reset_mock()
        restarted = self.create_monitor()
        self.assertEqual(restarted.poll(), "up to date")
        self.data["claude"]["short"]["used"] = 10.0
        self.assertEqual(restarted.poll(), "waiting for flash cooldown")
        self.hub.assert_not_called()
        with patch("monitor.time.time", return_value=first.last_upload + 901):
            self.assertEqual(restarted.poll(), "uploaded")
        self.hub.assert_called_once()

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
