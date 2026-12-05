"""Observe quota/turn events, check active chats every 15s, and refresh idle screens."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

from hmhub import all_usage
from hubx_serial import HubX, image_to_rgb565
from usage_image import render


PROJECT = Path(__file__).resolve().parent
DEFAULT_RUNTIME = PROJECT / ".runtime"
LOG = logging.getLogger("hmhub")
DEFAULT_POLL_SECONDS = 15
DEFAULT_MIN_UPLOAD_SECONDS = 60
DEFAULT_IDLE_REFRESH_SECONDS = 900


def read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2)
        os.replace(temporary, path)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


class RuntimeLock:
    """An OS-held lock, automatically released if the process exits or crashes."""

    def __init__(self, runtime: Path) -> None:
        runtime.mkdir(parents=True, exist_ok=True)
        self.stream = (runtime / "monitor.lock").open("a+b")
        if self.stream.seek(0, 2) == 0:
            self.stream.write(b"0")
            self.stream.flush()
        self.stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.stream.close()
            raise RuntimeError("a HubX monitor is already running") from exc

    def close(self) -> None:
        if not self.stream.closed:
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            self.stream.close()

    def __enter__(self) -> "RuntimeLock":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


def is_running(runtime: Path) -> bool:
    try:
        with RuntimeLock(runtime):
            return False
    except RuntimeError:
        return True


def usage_signature(usage: dict[str, Any]) -> str:
    # Sample times do not count as quota changes; the idle timer refreshes them.
    values = {}
    for name in ("codex", "claude"):
        item = usage[name]
        values[name] = {
            "name": item["name"],
            "stale": bool(item.get("stale")),
            "values": [None if item[key]["used"] is None
                       else round(item[key]["used"], 1) for key in ("short", "long")],
        }
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


class UsageMonitor:
    def __init__(self, port: str | None, output: Path, runtime: Path,
                 min_upload_seconds: int = DEFAULT_MIN_UPLOAD_SECONDS,
                 idle_refresh_seconds: int = DEFAULT_IDLE_REFRESH_SECONDS,
                 poll_seconds: int = DEFAULT_POLL_SECONDS) -> None:
        self.port = port
        self.output = output
        self.runtime = runtime
        self.min_upload_seconds = min_upload_seconds
        self.idle_refresh_seconds = idle_refresh_seconds
        self.poll_seconds = poll_seconds
        saved = read_json(runtime / "display-state.json")
        self.last_signature = saved.get("signature")
        last_upload = saved.get("last_upload_at")
        self.last_upload = (float(last_upload)
                            if type(last_upload) in (int, float)
                            and 0 < last_upload <= time.time() else 0.0)
        self.retry_after = 0.0
        self.last_upload_reason = saved.get("upload_reason")
        self.source_mode = "polling"
        self.conversation_active = False
        self.last_check_reason = "startup"
        self.last_check_at: float | None = None
        self.check_count = 0
        self.status: dict[str, Any] = {}

    def set_status(self, state: str, error: str | None = None) -> str:
        if (state, error) != (self.status.get("state"), self.status.get("error")):
            if error:
                LOG.warning("%s: %s; will retry", state, error)
            else:
                LOG.info("%s", state)
        self.status = {
            "pid": os.getpid(), "state": state, "error": error,
            "heartbeat_at": time.time(), "last_upload_at": self.last_upload or None,
            "next_upload_after": (self.last_upload + self.min_upload_seconds
                                  if self.last_upload else None),
            "next_idle_refresh_at": (self.last_upload + self.idle_refresh_seconds
                                     if self.last_upload else None),
            "min_upload_seconds": self.min_upload_seconds,
            "idle_refresh_seconds": self.idle_refresh_seconds,
            "poll_seconds": self.poll_seconds,
            "last_upload_reason": self.last_upload_reason,
            "source_mode": self.source_mode,
            "conversation_active": self.conversation_active,
            "last_check_reason": self.last_check_reason,
            "last_check_at": self.last_check_at,
            "checks_since_start": self.check_count,
            "port": self.port or "auto", "preview": str(self.output.resolve()),
        }
        write_json(self.runtime / "monitor-status.json", self.status)
        return state

    def poll(self, reason: str = "scheduled check") -> str:
        self.last_check_reason = reason
        self.last_check_at = time.time()
        self.check_count += 1
        try:
            usage = all_usage()
            signature = usage_signature(usage)
            elapsed = time.time() - self.last_upload
            changed = signature != self.last_signature
            if not changed and elapsed < self.idle_refresh_seconds:
                return self.set_status("up to date")
            if elapsed < self.min_upload_seconds:
                return self.set_status("waiting for upload interval")
            if time.monotonic() < self.retry_after:
                return self.set_status("retry pending", self.status.get("error"))
            reason = "usage changed" if changed else "periodic refresh"
            render(self.output, usage=usage)
            frame = image_to_rgb565(self.output)
            with HubX(self.port) as hub:
                info = hub.probe()
                LOG.info("Updating %s on %s: %s", info.product, hub.port_name, reason)
                hub.upload_frame(frame)
            self.last_signature = signature
            self.last_upload = time.time()
            self.last_upload_reason = reason
            write_json(self.runtime / "display-state.json", {
                "version": 2, "signature": signature, "last_upload_at": self.last_upload,
                "upload_reason": reason,
            })
            return self.set_status("uploaded")
        except Exception as exc:
            self.retry_after = time.monotonic() + 60
            return self.set_status("device or data unavailable", str(exc))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="serial port; auto-detected by default")
    parser.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS,
                        help="local quota check interval; default 15 seconds")
    parser.add_argument("--min-upload-seconds", type=int, default=DEFAULT_MIN_UPLOAD_SECONDS,
                        help="minimum gap between uploads; default 60 seconds")
    parser.add_argument("--idle-refresh-seconds", type=int, default=DEFAULT_IDLE_REFRESH_SECONDS,
                        help="refresh unchanged screens after this interval; default 900 seconds")
    parser.add_argument("--output", type=Path, default=PROJECT / "usage.png")
    parser.add_argument("--runtime-dir", type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument("--once", action="store_true", help="one update attempt, then exit")
    parser.add_argument("--poll-only", action="store_true",
                        help="disable file events and use continuous polling")
    args = parser.parse_args()
    if args.poll_seconds < 5 or args.min_upload_seconds < 60:
        parser.error("poll must be >= 5 seconds and upload interval >= 60 seconds")
    if args.idle_refresh_seconds < args.min_upload_seconds:
        parser.error("idle refresh interval must be >= the minimum upload interval")

    try:
        lock = RuntimeLock(args.runtime_dir)
    except RuntimeError as exc:
        print(exc)
        return 1
    with lock:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                            datefmt="%Y-%m-%d %H:%M:%S", handlers=[
                                logging.StreamHandler(sys.stdout),
                                RotatingFileHandler(args.runtime_dir / "monitor.log",
                                                    maxBytes=1_000_000, backupCount=2,
                                                    encoding="utf-8"),
                            ])
        stop_file = args.runtime_dir / "stop.request"
        stop_file.unlink(missing_ok=True)
        monitor = UsageMonitor(args.port, args.output, args.runtime_dir,
                               args.min_upload_seconds, args.idle_refresh_seconds,
                               args.poll_seconds)
        monitor.set_status("starting")
        LOG.info("Local monitor started; poll=%ss, minimum upload interval=%ss, idle refresh=%ss",
                 args.poll_seconds, args.min_upload_seconds, args.idle_refresh_seconds)
        exit_code = 0
        events = None
        try:
            from source_events import SourceEvents, next_check_delay
            events = SourceEvents(args.runtime_dir)
            native = not args.once and not args.poll_only and events.start()
            monitor.source_mode = "filesystem events" if native else "polling"
            monitor.conversation_active = events.active
            LOG.info("Source mode: %s; idle quota polling %s", monitor.source_mode,
                     "disabled" if native else "enabled")
            state = monitor.poll("startup")
            last_check = time.monotonic()
            if args.once:
                exit_code = int(state in ("device or data unavailable", "retry pending"))
            while not args.once and not stop_file.exists():
                change = events.drain()
                if change.stop:
                    break
                active = events.active
                if active != monitor.conversation_active:
                    monitor.conversation_active = active
                    LOG.info("Conversation activity: %s", "active" if active else "idle")
                    monitor.set_status(monitor.status.get("state", "up to date"),
                                       monitor.status.get("error"))
                if change.refresh:
                    LOG.info("Quota check triggered: %s", change.reason)
                    monitor.poll(change.reason)
                    last_check = time.monotonic()
                delay = next_check_delay(monitor, active, native, last_check)
                if delay <= 0:
                    monitor.poll("active conversation" if active else "periodic or queued refresh")
                    last_check = time.monotonic()
                else:
                    events.wait(delay if native else min(1.0, delay))
        except KeyboardInterrupt:
            pass
        finally:
            if events is not None:
                events.close()
            monitor.set_status("stopped", monitor.status.get("error"))
            LOG.info("Local monitor stopped")
        return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
