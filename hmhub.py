"""Read local Codex, Claude Desktop and Claude Code quota snapshots."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any


CACHE = (
    Path(os.environ.get("LOCALAPPDATA") or Path.home())
    / "agent-usage-hmhub"
    / "claude.json"
)
# Written by claude_cli_usage.py when opt-in CLI /usage sampling is enabled.
CLI_CACHE = CACHE.with_name("claude-cli.json")
STALE_SECONDS = 30 * 60

# Parsed results keyed by path and validated by (mtime_ns, size), so unchanged
# session/history files are not re-read on every 15-second check.
_CODEX_CACHE: dict[Path, tuple[tuple[int, int], tuple[dt.datetime, dict[str, Any]] | None]] = {}
_DESKTOP_CACHE: dict[Path, tuple[tuple[int, int], list[tuple[float, dict[str, Any]]]]] = {}


def _file_key(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


def _valid_percent(value: Any) -> float | None:
    if type(value) in (float, int) and 0 <= value <= 100:
        return float(value)
    return None


def _epoch(value: Any) -> float | None:
    if type(value) in (float, int) and math.isfinite(value):
        return float(value)
    if isinstance(value, str):
        try:
            return dt.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except (ValueError, OverflowError):
            pass
    return None


def _window(data: Any, percent_field: str, reset_field: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        return {"used": None, "resets_at": None}
    reset = _epoch(data.get(reset_field))
    if reset is not None and reset <= time.time():
        return {"used": None, "resets_at": reset}
    return {"used": _valid_percent(data.get(percent_field)), "resets_at": reset}


def _sample(name: str, source: str, stamp: float | None,
            short: dict[str, Any], long: dict[str, Any]) -> dict[str, Any]:
    age = max(0.0, time.time() - stamp) if stamp is not None else None
    # Without a reset timestamp, an old snapshot cannot establish the new quota.
    for window, max_age in ((short, 5 * 3600), (long, 7 * 86400)):
        if age is not None and age >= max_age and window["resets_at"] is None:
            window["used"] = None
    return {
        "name": name,
        "source": source,
        "sample_time": (dt.datetime.fromtimestamp(stamp).astimezone().isoformat()
                        if stamp is not None else None),
        "stale": age is not None and age >= STALE_SECONDS,
        "short": short,
        "long": long,
    }


def _tail_lines(path: Path, size: int = 512 * 1024) -> list[bytes]:
    with path.open("rb") as stream:
        end = stream.seek(0, 2)
        start = max(0, end - size)
        stream.seek(start)
        if start:
            stream.readline()
        return stream.readlines()


def _codex_file_limits(path: Path) -> tuple[dt.datetime, dict[str, Any]] | None:
    """Newest Codex quota snapshot in the tail of one session file."""
    try:
        for line in reversed(_tail_lines(path)):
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
            stamp = dt.datetime.fromisoformat(
                str(event["timestamp"]).replace("Z", "+00:00")
            ).astimezone()
            return stamp, limits
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        pass
    return None


def codex_usage() -> dict[str, Any]:
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    candidates: list[tuple[int, Path, tuple[int, int]]] = []
    try:
        for path in (home / "sessions").rglob("*.jsonl"):
            try:
                key = _file_key(path)
            except OSError:
                continue
            candidates.append((key[0], path, key))
    except OSError:
        pass

    latest: tuple[dt.datetime, dict[str, Any]] | None = None
    recent = sorted(candidates, key=lambda item: item[0], reverse=True)[:24]
    for _, path, key in recent:
        cached = _CODEX_CACHE.get(path)
        if cached is not None and cached[0] == key:
            found = cached[1]
        else:
            found = _codex_file_limits(path)
            _CODEX_CACHE[path] = (key, found)
        if found is not None and (latest is None or found[0] > latest[0]):
            latest = found
    keep = {path for _, path, _ in recent}
    for path in list(_CODEX_CACHE):
        if path not in keep:
            del _CODEX_CACHE[path]

    if latest is None:
        return _sample("Codex", "local session", None,
                       _window(None, "used_percent", "resets_at"),
                       _window(None, "used_percent", "resets_at"))
    stamp, limits = latest
    return _sample("Codex", "local session", stamp.timestamp(),
                   _window(limits.get("primary"), "used_percent", "resets_at"),
                   _window(limits.get("secondary"), "used_percent", "resets_at"))


def _claude_code_usage(path: Path | None = None,
                       source: str = "Claude Code") -> dict[str, Any] | None:
    try:
        record = json.loads((CACHE if path is None else path).read_text(encoding="utf-8"))
        stamp = _epoch(record.get("timestamp"))
        if stamp is None or not 0 < stamp <= time.time() + 300:
            return None
        return _sample("Claude", source, stamp,
                       _window(record.get("five_hour"), "used_percentage", "resets_at"),
                       _window(record.get("seven_day"), "used_percentage", "resets_at"))
    except (OSError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def claude_history_paths() -> list[Path]:
    override = os.environ.get("HMHUB_CLAUDE_HISTORY")
    if override:
        return [Path(override)]
    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
    roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData/Roaming")
    paths = [roaming / "Claude/plan-usage-history.json",
             local / "Claude/plan-usage-history.json"]
    try:
        paths.extend((local / "Claude-Data").glob("*/plan-usage-history.json"))
    except OSError:
        pass
    return paths


def _desktop_samples(path: Path) -> list[tuple[float, dict[str, Any]]]:
    record = json.loads(path.read_text(encoding="utf-8-sig"))
    version = record.get("version")
    if version not in (1, 2):
        return []
    samples = []
    for sample in record.get("samples", []):
        if not isinstance(sample, dict):
            continue
        stamp_ms = _epoch(sample.get("t"))
        if stamp_ms is None:
            continue
        values = sample.get("u") if version == 2 else sample
        if isinstance(values, dict):
            samples.append((stamp_ms / 1000, values))
    return samples


def _claude_desktop_usage() -> dict[str, Any] | None:
    latest: tuple[float, dict[str, Any]] | None = None
    seen: set[Path] = set()
    for path in claude_history_paths():
        seen.add(path)
        try:
            key = _file_key(path)
            cached = _DESKTOP_CACHE.get(path)
            if cached is not None and cached[0] == key:
                samples = cached[1]
            else:
                samples = _desktop_samples(path)
                _DESKTOP_CACHE[path] = (key, samples)
        except (OSError, ValueError, TypeError, AttributeError):
            _DESKTOP_CACHE.pop(path, None)
            continue
        limit = time.time() + 300
        for stamp, values in samples:
            if 0 < stamp <= limit and (latest is None or stamp > latest[0]):
                latest = (stamp, values)
    for path in list(_DESKTOP_CACHE):
        if path not in seen:
            del _DESKTOP_CACHE[path]
    if latest is None:
        return None
    stamp, values = latest
    return _sample("Claude", "Claude Desktop", stamp,
                   _window({"used": values.get("fh")}, "used", "resets_at"),
                   _window({"used": values.get("sd")}, "used", "resets_at"))


def claude_usage() -> dict[str, Any]:
    samples = [item for item in (_claude_code_usage(),
                                 _claude_code_usage(CLI_CACHE, "Claude CLI"),
                                 _claude_desktop_usage())
               if item is not None]
    if samples:
        return max(samples, key=lambda item: dt.datetime.fromisoformat(item["sample_time"]).timestamp())
    return _sample("Claude", "waiting", None,
                   _window(None, "used_percentage", "resets_at"),
                   _window(None, "used_percentage", "resets_at"))


def all_usage() -> dict[str, Any]:
    return {"generated_at": dt.datetime.now().astimezone().isoformat(),
            "codex": codex_usage(), "claude": claude_usage()}


def capture_claude() -> None:
    try:
        data = json.load(sys.stdin)
    except (OSError, ValueError):
        data = None
    # A malformed status-line payload must not print a traceback in the status bar.
    limits = data.get("rate_limits") if isinstance(data, dict) else None
    # Claude Code omits this field before its first response. Keep a valid sample.
    if not isinstance(limits, dict) or not limits:
        print(format_usage(claude_usage()))
        return
    record: dict[str, Any] = {"timestamp": time.time()}
    for key in ("five_hour", "seven_day"):
        item = limits.get(key)
        item = item if isinstance(item, dict) else {}
        record[key] = {
            field: item.get(field) for field in ("used_percentage", "resets_at")
        }
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=CACHE.parent, delete=False
    ) as out:
        json.dump(record, out)
        temp_name = out.name
    os.replace(temp_name, CACHE)
    print(format_usage(claude_usage()))


def _percent(value: float | None) -> str:
    return "--" if value is None else f"{value:g}%"


def format_usage(item: dict[str, Any]) -> str:
    stamp = item.get("sample_time")
    sample = "waiting for local sample"
    if stamp:
        try:
            sample = dt.datetime.fromisoformat(stamp).strftime("%m-%d %H:%M")
        except ValueError:
            sample = str(stamp)
    return (
        f"{item['name']:<12} 5h {_percent(item['short']['used']):>5}  "
        f"7d {_percent(item['long']['used']):>5}  ({sample}; "
        f"{item.get('source', 'local')}{'; stale' if item.get('stale') else ''})"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", choices=["preview", "once", "json", "claude-hook"],
        nargs="?", default="preview"
    )
    args = parser.parse_args()
    if args.mode == "claude-hook":
        capture_claude()
        return
    try:
        while True:
            usage = all_usage()
            if args.mode == "json":
                print(json.dumps(usage, ensure_ascii=False, indent=2))
                return
            print(format_usage(usage["codex"]))
            print(format_usage(usage["claude"]))
            print(flush=True)
            if args.mode == "once":
                return
            time.sleep(15)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
