"""Keep HubX in sync with local quota snapshots, with flash-write throttling."""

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
    # Sample times are excluded: clock changes alone must not cause flash writes.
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
                 min_upload_seconds: int = 900) -> None:
        self.port = port
        self.output = output
        self.runtime = runtime
        self.min_upload_seconds = min_upload_seconds
        saved = read_json(runtime / "display-state.json")
        self.last_signature = saved.get("signature")
        last_upload = saved.get("last_upload_at")
        self.last_upload = (float(last_upload)
                            if type(last_upload) in (int, float)
                            and 0 < last_upload <= time.time() else 0.0)
        self.retry_after = 0.0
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
            "port": self.port or "auto", "preview": str(self.output.resolve()),
        }
        write_json(self.runtime / "monitor-status.json", self.status)
        return state

    def poll(self) -> str:
        try:
            usage = all_usage()
            render(self.output, usage=usage)
            signature = usage_signature(usage)
            if signature == self.last_signature:
                return self.set_status("up to date")
            if time.time() - self.last_upload < self.min_upload_seconds:
                return self.set_status("waiting for flash cooldown")
            if time.monotonic() < self.retry_after:
                return self.set_status("retry pending", self.status.get("error"))
            frame = image_to_rgb565(self.output)
            with HubX(self.port) as hub:
                info = hub.probe()
                LOG.info("Updating %s on %s", info.product, hub.port_name)
                hub.upload_frame(frame)
            self.last_signature = signature
            self.last_upload = time.time()
            write_json(self.runtime / "display-state.json", {
                "version": 1, "signature": signature, "last_upload_at": self.last_upload,
            })
            return self.set_status("uploaded")
        except Exception as exc:
            self.retry_after = time.monotonic() + 60
            return self.set_status("device or data unavailable", str(exc))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", help="serial port; auto-detected by default")
    parser.add_argument("--poll-seconds", type=int, default=15)
    parser.add_argument("--min-upload-seconds", type=int, default=900,
                        help="flash protection interval; default 15 minutes")
    parser.add_argument("--output", type=Path, default=PROJECT / "usage.png")
    parser.add_argument("--runtime-dir", type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument("--once", action="store_true", help="one update attempt, then exit")
    args = parser.parse_args()
    if args.poll_seconds < 5 or args.min_upload_seconds < 300:
        parser.error("poll must be >= 5 seconds and flash upload interval >= 300 seconds")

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
        monitor = UsageMonitor(args.port, args.output, args.runtime_dir, args.min_upload_seconds)
        monitor.set_status("starting")
        LOG.info("Local monitor started; poll=%ss, minimum flash interval=%ss",
                 args.poll_seconds, args.min_upload_seconds)
        exit_code = 0
        try:
            while not stop_file.exists():
                state = monitor.poll()
                if args.once:
                    exit_code = int(state in ("device or data unavailable", "retry pending"))
                    break
                until = time.monotonic() + args.poll_seconds
                while not stop_file.exists() and time.monotonic() < until:
                    time.sleep(min(1.0, max(0.0, until - time.monotonic())))
        except KeyboardInterrupt:
            pass
        finally:
            monitor.set_status("stopped", monitor.status.get("error"))
            LOG.info("Local monitor stopped")
        return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
