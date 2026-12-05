"""Incremental turn detection and idle scheduling without account access."""

import datetime as dt
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from source_events import CodexTurns, SourceEvents, next_check_delay


def event(kind, **fields):
    return (json.dumps({"type": "event_msg", "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
                        "payload": {"type": kind, **fields}}) + "\n").encode()


class TurnTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.path = Path(self.temporary.name) / "session.jsonl"
        self.turns = CodexTurns()

    def test_completion_stops_active_checks_and_requests_refresh(self):
        self.path.write_bytes(event("task_started"))
        self.turns.read(self.path)
        self.assertTrue(self.turns.active)
        with self.path.open("ab") as stream:
            stream.write(event("token_count", rate_limits={"primary": {"used_percent": 3}}))
            stream.write(event("task_complete"))
        change = self.turns.read(self.path)
        self.assertFalse(self.turns.active)
        self.assertTrue(change.refresh)
        self.assertEqual(change.reason, "Codex turn finished")
        self.assertFalse(self.turns.read(self.path).refresh)

    def test_partial_append_and_truncated_log(self):
        record = event("task_started")
        self.path.write_bytes(record[:35])
        self.turns.read(self.path)
        self.assertFalse(self.turns.active)
        with self.path.open("ab") as stream:
            stream.write(record[35:])
        self.turns.read(self.path)
        self.assertTrue(self.turns.active)
        self.path.write_bytes(event("task_complete"))
        self.assertTrue(self.turns.read(self.path).refresh)
        self.assertFalse(self.turns.active)

    def test_seeding_old_completion_does_not_trigger_refresh(self):
        self.path.write_bytes(event("task_started") + event("task_complete"))
        self.assertFalse(self.turns.read(self.path, seed=True).refresh)
        self.assertFalse(self.turns.active)

    def test_starting_mid_turn_recognizes_activity_without_reopening_completed_turn(self):
        self.path.write_bytes(event("thread_settings_applied") + event("item_completed"))
        self.turns.read(self.path, seed=True)
        self.assertTrue(self.turns.active)
        with self.path.open("ab") as stream:
            stream.write(event("task_complete"))
            stream.write(event("token_count", rate_limits={"primary": {"used_percent": 3}}))
        self.assertTrue(self.turns.read(self.path).refresh)
        self.assertFalse(self.turns.active)

    def test_long_turn_remains_active_when_its_start_is_old_but_items_are_recent(self):
        old = json.loads(event("task_started"))
        old["timestamp"] = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)).isoformat()
        self.path.write_bytes(json.dumps(old).encode() + b"\n" + event("item_completed"))
        self.turns.read(self.path, seed=True)
        self.assertTrue(self.turns.active)


class SchedulingTests(unittest.TestCase):
    def monitor(self, state="up to date"):
        return SimpleNamespace(last_upload=1000, idle_refresh_seconds=900,
                               min_upload_seconds=60, poll_seconds=15,
                               retry_after=560, status={"state": state})

    def test_idle_waits_for_periodic_refresh_instead_of_fifteen_second_checks(self):
        with patch("source_events.time.time", return_value=1100), patch("source_events.time.monotonic", return_value=500):
            self.assertEqual(next_check_delay(self.monitor(), False, True, 499), 800)
            self.assertEqual(next_check_delay(self.monitor(), True, True, 499), 14)
            self.assertEqual(next_check_delay(self.monitor(), False, False, 499), 14)

    def test_pending_upload_wakes_at_minimum_interval(self):
        with patch("source_events.time.time", return_value=1015), patch("source_events.time.monotonic", return_value=500):
            self.assertEqual(next_check_delay(self.monitor("waiting for upload interval"), False, True, 500), 45)

    def test_first_upload_failure_waits_for_retry_instead_of_busy_loop(self):
        monitor = self.monitor("device or data unavailable")
        monitor.last_upload = 0
        with patch("source_events.time.time", return_value=1100), patch("source_events.time.monotonic", return_value=500):
            self.assertEqual(next_check_delay(monitor, False, True, 500), 60)


class NativeNotificationTests(unittest.TestCase):
    def test_native_file_change_wakes_watcher_and_detects_completed_turn(self):
        with tempfile.TemporaryDirectory() as directory:
            runtime = Path(directory) / "runtime"
            sessions = Path(directory) / "sessions"
            runtime.mkdir()
            sessions.mkdir()
            path = sessions / "session.jsonl"
            path.write_bytes(event("task_started"))
            watcher = SourceEvents(runtime)
            watcher.codex_root = sessions.resolve()
            with patch.object(watcher, "_paths", return_value=set()):
                self.assertTrue(watcher.start())
            try:
                self.assertTrue(watcher.active)
                with path.open("ab") as stream:
                    stream.write(event("task_complete"))
                    stream.flush()
                    until = time.monotonic() + 4
                    completed = False
                    while time.monotonic() < until and not completed:
                        watcher.wait(0.2)
                        completed = watcher.drain().refresh
                self.assertTrue(completed)
                self.assertFalse(watcher.active)
            finally:
                watcher.close()


if __name__ == "__main__":
    unittest.main()
