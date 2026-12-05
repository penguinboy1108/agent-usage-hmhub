"""Local quota preview for Windows. Requires Python 3.8+."""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

CACHE = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "agent-usage-hmhub" / "claude.json"


def percentage(value):
    if type(value) in (float, int) and 0 <= value <= 100:
        return f"{value:g}%"
    return "--"


def window(data, field, reset_field):
    if not isinstance(data, dict):
        return "--"
    reset = data.get(reset_field)
    if isinstance(reset, (int, float)) and reset <= time.time():
        return "--"
    return percentage(data.get(field))


def capture():
    limits = json.load(sys.stdin).get("rate_limits") or {}
    record = {"timestamp": time.time()}
    for key in ("five_hour", "seven_day"):
        item = limits.get(key) or {}
        record[key] = {k: item.get(k) for k in ("used_percentage", "resets_at")}
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=CACHE.parent, delete=False) as out:
        json.dump(record, out)
    os.replace(out.name, CACHE)
    print(claude())


def claude():
    try:
        record = json.loads(CACHE.read_text())
        stamp = dt.datetime.fromtimestamp(record["timestamp"]).strftime("%m-%d %H:%M")
        values = [window(record[key], "used_percentage", "resets_at") for key in ("five_hour", "seven_day")]
        return f"Claude Code  5h {values[0]}  7d {values[1]}  (sample {stamp})"
    except (OSError, ValueError, TypeError, KeyError):
        return "Claude Code  --  (waiting for status line)"


def codex():
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    candidates = []
    for path in (home / "sessions").glob("*/*/*/*.jsonl"):
        try:
            candidates.append((path.stat().st_mtime, path))
        except OSError:
            continue
    latest = None
    for _, path in sorted(candidates, reverse=True)[:12]:
        try:
            with path.open("rb") as stream:
                start = max(0, stream.seek(0, 2) - 512 * 1024)
                stream.seek(start)
                if start:
                    stream.readline()
                for line in reversed(stream.readlines()):
                    if b'"rate_limits"' not in line:
                        continue
                    try:
                        event = json.loads(line)
                    except (UnicodeError, ValueError):
                        continue
                    payload = event.get("payload") or {}
                    if event.get("type") != "event_msg" or payload.get("type") != "token_count":
                        continue
                    limits = payload.get("rate_limits") or {}
                    if limits.get("limit_id") not in (None, "codex") or not limits.get("primary"):
                        continue
                    stamp = dt.datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).astimezone()
                    if latest is None or stamp > latest[0]:
                        latest = (stamp, limits)
                    break
        except (OSError, KeyError, ValueError):
            continue
    if latest is None:
        return "Codex        --  (no recent local quota sample)"
    stamp, limits = latest
    values = [window(limits.get(key), "used_percent", "resets_at") for key in ("primary", "secondary")]
    return f"Codex        primary {values[0]}  secondary {values[1]}  (sample {stamp:%m-%d %H:%M})"


def ports():
    if os.name != "nt":
        return "port detection requires Windows"
    command = ("Get-CimInstance Win32_SerialPort -ErrorAction Stop | "
               "Where-Object { $_.PNPDeviceID -like 'USB\\VID_C019&PID_B300&MI_00\\*' } | "
               "Select-Object -ExpandProperty DeviceID")
    try:
        result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
                                capture_output=True, timeout=10, check=True)
        return ", ".join(result.stdout.decode("ascii").split()) or "disconnected"
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return "port lookup failed"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["preview", "once", "claude-hook"], nargs="?", default="preview")
    mode = parser.parse_args().mode
    if mode == "claude-hook":
        capture()
    else:
        try:
            while True:
                print(f"HubX serial: {ports()}\n{codex()}\n{claude()}\n", flush=True)
                if mode == "once":
                    break
                time.sleep(15)
        except KeyboardInterrupt:
            pass
