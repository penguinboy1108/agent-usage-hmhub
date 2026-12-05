"""Observe local quota files and Codex turn events without idle quota polling."""

from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
import json
import os
from pathlib import Path
import threading
import time
from typing import Any

from hmhub import CACHE, claude_history_paths


ACTIVE_TIMEOUT = 300
TAIL_BYTES = 512 * 1024


@dataclass
class Changes:
    refresh: bool = False
    reason: str = ""
    stop: bool = False


class CodexTurns:
    """Incrementally inspect event types, never retaining conversation text."""

    def __init__(self) -> None:
        self.cursors: dict[Path, tuple[int, int, bytes, bytes]] = {}
        self.sessions: dict[Path, tuple[bool, float]] = {}

    @property
    def active(self) -> bool:
        now = time.monotonic()
        return any(active and now - seen < ACTIVE_TIMEOUT
                   for active, seen in self.sessions.values())

    def read(self, path: Path, *, seed: bool = False) -> Changes:
        change = Changes()
        try:
            with path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                previous = self.cursors.get(path)
                carry = b""
                appended = bool(previous and previous[0] == stat.st_ino and previous[1] <= stat.st_size)
                if appended:
                    stream.seek(max(0, previous[1] - 32))
                    appended = stream.read(min(32, previous[1])) == previous[3]
                if appended:
                    offset, carry = previous[1], previous[2]
                    stream.seek(offset)
                else:
                    offset = max(0, stat.st_size - TAIL_BYTES)
                    stream.seek(offset)
                    if offset:
                        stream.readline()
                # If a writer produced an unusually large burst, resync at the
                # latest tail rather than loading an unbounded transcript.
                if stat.st_size - stream.tell() > TAIL_BYTES:
                    stream.seek(stat.st_size - TAIL_BYTES)
                    stream.readline()
                    carry = b""
                data = carry + stream.read(TAIL_BYTES)
                end = stream.tell()
                lines = data.split(b"\n")
                stream.seek(max(0, end - 32))
                marker = stream.read(min(32, end))
                self.cursors[path] = (stat.st_ino, end, lines.pop(), marker)
        except OSError:
            self.sessions.pop(path, None)
            return change

        now = time.monotonic()
        for line in lines:
            if b'"event_msg"' not in line:
                continue
            try:
                event = json.loads(line)
                if event.get("type") != "event_msg":
                    continue
                payload = event.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind = payload.get("type")
                stamp = dt.datetime.fromisoformat(str(event["timestamp"]).replace("Z", "+00:00"))
                age = max(0.0, time.time() - stamp.timestamp())
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                continue
            if kind in ("task_started", "turn_started", "user_message"):
                self.sessions[path] = (True, now - age)
            elif kind in ("task_complete", "turn_complete", "turn_aborted", "task_interrupted"):
                self.sessions[path] = (False, now)
                if not seed:
                    change.refresh, change.reason = True, "Codex turn finished"
            else:
                # Starting midway through a long turn may leave task_started
                # outside the bounded tail. A recent completed item is activity
                # evidence, unless an explicit completion has already been read.
                if path not in self.sessions and kind not in ("token_count", "item_completed", "agent_message"):
                    continue
                active, _ = self.sessions.get(path, (True, now))
                self.sessions[path] = (active, now - age)
                if kind == "token_count" and payload.get("rate_limits") and not seed and not active:
                    change.refresh, change.reason = True, "Codex quota sample changed"
        return change


class SourceEvents:
    def __init__(self, runtime: Path) -> None:
        self.runtime = runtime.resolve()
        self.codex_root = (Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions").resolve()
        self.turns = CodexTurns()
        self.wakeup = threading.Event()
        self.lock = threading.Lock()
        self.pending: set[Path] = set()
        self.observer: Any = None
        self.available = False
        self.last_fallback_scan = 0.0
        self.known_claude: set[Path] = set()

    @property
    def active(self) -> bool:
        return self.turns.active

    def _paths(self) -> set[Path]:
        return {p.resolve() for p in [CACHE, *claude_history_paths()]}

    def _is_codex(self, path: Path) -> bool:
        return path.suffix.lower() == ".jsonl" and path.is_relative_to(self.codex_root)

    def notify(self, path: str | Path) -> None:
        path = Path(path).resolve()
        if not (self._is_codex(path) or path in self.known_claude
                or path.name == "plan-usage-history.json"
                or path in (self.runtime / "stop.request", self.runtime / "rescan.request")):
            return
        with self.lock:
            self.pending.add(path)
            self.wakeup.set()

    def _seed(self) -> None:
        self.known_claude = self._paths()
        try:
            recent = sorted(self.codex_root.rglob("*.jsonl"),
                            key=lambda p: p.stat().st_mtime, reverse=True)[:24]
            for path in recent:
                self.turns.read(path.resolve(), seed=True)
        except OSError:
            pass

    def start(self) -> bool:
        self._seed()
        try:
            from watchdog.events import FileSystemEventHandler
            from watchdog.observers import Observer

            owner = self

            class Handler(FileSystemEventHandler):
                def on_any_event(self, event: Any) -> None:
                    if event.is_directory or event.event_type in ("opened", "closed", "closed_no_write"):
                        return
                    owner.notify(event.src_path)
                    if getattr(event, "dest_path", ""):
                        owner.notify(event.dest_path)

                def on_events_lost(self, event: Any) -> None:
                    owner.notify(owner.runtime / "rescan.request")

            # Last-access notifications would make our own reads wake us again.
            # Size changes also catch appends while a client's writer keeps its
            # file open and Windows has not updated LastWriteTime yet.
            self.observer = Observer(notify_filter=0x01 | 0x02 | 0x08 | 0x10) if os.name == "nt" else Observer()
            roots = {self.runtime, self.codex_root, *[p.parent for p in self.known_claude]}
            scheduled: set[Path] = set()
            for root in sorted(roots, key=lambda p: len(p.parts)):
                if not root.is_dir() or any(root.is_relative_to(parent) for parent in scheduled):
                    continue
                self.observer.schedule(Handler(), str(root), recursive=root == self.codex_root)
                scheduled.add(root)
            self.observer.start()
            self.available = True
        except (ImportError, OSError, TypeError):
            self.close()
        return self.available

    def drain(self) -> Changes:
        with self.lock:
            paths = self.pending
            self.pending = set()
            self.wakeup.clear()
        result = Changes()
        for path in paths:
            if path == self.runtime / "stop.request":
                result.stop = path.exists()
            elif path == self.runtime / "rescan.request":
                self._seed()
                result.refresh, result.reason = True, "source notifications resynced"
            elif self._is_codex(path):
                change = self.turns.read(path)
                if change.refresh:
                    result.refresh, result.reason = True, change.reason
            else:
                result.refresh, result.reason = True, "Claude quota cache changed"
        return result

    def wait(self, seconds: float) -> None:
        self.wakeup.wait(max(0.0, seconds))

    def close(self) -> None:
        if self.observer is not None:
            self.observer.stop()
            if self.observer.is_alive():
                self.observer.join(timeout=5)
        self.observer = None
        self.available = False


def next_check_delay(monitor: Any, active: bool, native_events: bool,
                     last_check: float) -> float:
    """Idle waits for events/periodic refresh; active turns retain 15s checks."""
    now, mono = time.time(), time.monotonic()
    if monitor.status.get("state") in ("device or data unavailable", "retry pending"):
        return max(0.0, monitor.retry_after - mono)
    deadlines = [max(0.0, monitor.last_upload + monitor.idle_refresh_seconds - now)]
    # Stale marker / window expiry change the screen with no file event.
    if getattr(monitor, "next_time_change", None) is not None:
        deadlines.append(max(0.0, monitor.next_time_change - now))
    if active or not native_events:
        deadlines.append(max(0.0, last_check + monitor.poll_seconds - mono))
    if monitor.status.get("state") == "waiting for upload interval":
        deadlines.append(max(0.0, monitor.last_upload + monitor.min_upload_seconds - now))
    return min(deadlines)
