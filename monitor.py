"""Observe quota/turn events, check active chats every 15s, and refresh screens only on change."""

from __future__ import annotations

import argparse
import datetime as dt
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

from hmhub import STALE_SECONDS, all_usage
from hubx_serial import HubX, frame_from_image
from usage_image import display_percent, render_image, save_preview


PROJECT = Path(__file__).resolve().parent
DEFAULT_RUNTIME = PROJECT / ".runtime"
LOG = logging.getLogger("hmhub")
DEFAULT_POLL_SECONDS = 15
DEFAULT_MIN_UPLOAD_SECONDS = 60
DEFAULT_IDLE_REFRESH_SECONDS = 6 * 3600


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


def next_time_change(usage: dict[str, Any], now: float | None = None) -> float | None:
    """Earliest future time at which the screen changes without new samples.

    The stale marker and expired windows are derived from the clock, so the
    monitor schedules a check for that moment instead of relying on a frequent
    idle refresh (each refresh is a full Flash write).
    """
    now = time.time() if now is None else now
    moments: list[float] = []
    for name in ("codex", "claude"):
        item = usage.get(name) or {}
        stamp = None
        if item.get("sample_time"):
            try:
                stamp = dt.datetime.fromisoformat(item["sample_time"]).timestamp()
            except (TypeError, ValueError):
                stamp = None
        if stamp is not None and not item.get("stale"):
            moments.append(stamp + STALE_SECONDS)
        for key, max_age in (("short", 5 * 3600), ("long", 7 * 86400)):
            window = item.get(key) or {}
            if window.get("used") is None:
                continue
            if window.get("resets_at") is not None:
                moments.append(float(window["resets_at"]))
            elif stamp is not None:
                moments.append(stamp + max_age)
    future = [moment + 1 for moment in moments if moment + 1 > now]
    return min(future) if future else None


def usage_signature(usage: dict[str, Any]) -> str:
    # Sample times do not count as quota changes; time-driven changes (stale
    # marker, expired windows) are scheduled through next_time_change().
    values = {}
    for name in ("codex", "claude"):
        item = usage[name]
        values[name] = {
            "name": item["name"],
            "stale": bool(item.get("stale")),
            "values": [display_percent(item[key]["used"]) for key in ("short", "long")],
            # Reset times are drawn too; minute precision matches the screen.
            "resets": [None if item[key].get("resets_at") is None
                       else int(item[key]["resets_at"] // 60) for key in ("short", "long")],
            # Source switches (CLI <-> Desktop fallback) must redraw the screen.
            "mode": item.get("mode"),
            "notice": item.get("notice"),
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
        self.next_time_change: float | None = None
        self.claude_cli = False
        self.claude_cli_error: str | None = None
        # UsagePoller.state() when CLI mode is on; passed to all_usage() so a
        # failing CLI falls back to Desktop with an on-screen notice.
        self.claude_cli_state: dict[str, Any] | None = None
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
            "next_time_change_at": self.next_time_change,
            "claude_cli_usage": self.claude_cli,
            "claude_cli_usage_error": self.claude_cli_error,
            "claude_cli_usage_error_kind": (self.claude_cli_state or {}).get("kind"),
            "port": self.port or "auto", "preview": str(self.output.resolve()),
        }
        write_json(self.runtime / "monitor-status.json", self.status)
        return state

    def poll(self, reason: str = "scheduled check") -> str:
        self.last_check_reason = reason
        self.last_check_at = time.time()
        self.check_count += 1
        try:
            usage = all_usage(self.claude_cli_state)
            self.next_time_change = next_time_change(usage)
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
            image = render_image(usage=usage)
            save_preview(image, self.output)
            frame = frame_from_image(image)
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
                        help="refresh unchanged screens after this interval; default 21600 seconds (6 h)")
    parser.add_argument("--output", type=Path, default=PROJECT / "usage.png")
    parser.add_argument("--runtime-dir", type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument("--once", action="store_true", help="one update attempt, then exit")
    parser.add_argument("--poll-only", action="store_true",
                        help="disable file events and use continuous polling")
    parser.add_argument("--claude-cli-usage", action="store_true",
                        help="opt-in: sample Claude usage by running `claude -p /usage` "
                             "(local CLI command, no model call)")
    parser.add_argument("--claude-cli-seconds", type=int, default=300,
                        help="Claude CLI usage sampling interval; default 300, minimum 120")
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
        cli = None
        if args.claude_cli_usage:
            from claude_cli_usage import UsagePoller
            cli = UsagePoller(args.claude_cli_seconds)
            monitor.claude_cli = True
            monitor.claude_cli_state = cli.state()
            LOG.info("Claude CLI usage sampling enabled; interval=%ss", cli.interval)

        def sample_cli() -> bool:
            """Sample once; True when the screen needs a check (new data or CLI state change)."""
            fresh = cli.run()
            changed = cli.last_error != monitor.claude_cli_error
            if changed:
                if cli.last_error:
                    LOG.warning("Claude CLI usage (%s): %s; showing Desktop until CLI works",
                                cli.last_error_kind, cli.last_error)
                else:
                    LOG.info("Claude CLI usage sampling working; showing CLI")
            monitor.claude_cli_error = cli.last_error
            monitor.claude_cli_state = cli.state()
            return fresh or changed

        try:
            from source_events import SourceEvents, next_check_delay
            events = SourceEvents(args.runtime_dir)
            native = not args.once and not args.poll_only and events.start()
            monitor.source_mode = "filesystem events" if native else "polling"
            monitor.conversation_active = events.active
            LOG.info("Source mode: %s; idle quota polling %s", monitor.source_mode,
                     "disabled" if native else "enabled")
            if cli is not None:
                sample_cli()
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
                if cli is not None and cli.delay() <= 0:
                    if sample_cli():
                        monitor.poll("Claude CLI usage")
                        last_check = time.monotonic()
                    else:
                        monitor.set_status(monitor.status.get("state", "up to date"),
                                           monitor.status.get("error"))
                delay = next_check_delay(monitor, active, native, last_check)
                if cli is not None:
                    delay = min(delay, cli.delay())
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
