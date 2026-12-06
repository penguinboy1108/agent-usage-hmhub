"""Opt-in Claude usage sampling through the Claude Code CLI's local /usage command.

Runs ``claude -p /usage --no-session-persistence`` and parses the percentages it
prints. The CLI handles its own login and token renewal; this project never
reads credentials. ``/usage`` is answered locally by the CLI, without a model
call. The output is meant for people, so a format change is reported as an
error instead of showing guessed numbers.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any

from hmhub import CLI_CACHE


DEFAULT_INTERVAL = 300
MIN_INTERVAL = 120
TIMEOUT = 60
_SESSION = re.compile(r"Current session:\s*(\d+(?:\.\d+)?)\s*%\s*used", re.IGNORECASE)
_WEEK = re.compile(r"Current week \(all models\):\s*(\d+(?:\.\d+)?)\s*%\s*used", re.IGNORECASE)
# Reset text after "N% used", e.g. "· resets Dec 6, 8:50pm (Pacific/Auckland)".
# The date part is optional so "resets 8:50pm (...)" is accepted too.
_RESET = re.compile(r"[^\n]*?resets\s+(?:(?P<month>[A-Za-z]{3})[a-z]*\s+(?P<day>\d{1,2}),?\s*)?"
                    r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[ap]m)"
                    r"(?:\s*\((?P<zone>[^)]+)\))?", re.IGNORECASE)
_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


# Why a sample failed. Shown on the screen so the user knows what to fix:
#   login   - CLI ran but is not signed in / session expired (re-run `claude`)
#   missing - CLI executable not found
#   timeout - CLI did not answer in time
#   format  - CLI answered but /usage output was not recognised
ERROR_KINDS = ("login", "missing", "timeout", "format")

# Text seen when the CLI login has lapsed. An expired subscription login makes
# `/usage` print only the session cost summary ("Total cost: ..."), with no
# plan percentages, so that summary is treated as a login problem too.
_LOGIN_HINTS = re.compile(r"/login|log ?in|logged|auth|expired|Total cost:", re.IGNORECASE)


class UsageUnavailable(RuntimeError):
    """The sample cannot be taken now; ``retry_after`` says when to try again."""

    def __init__(self, message: str, retry_after: float, kind: str = "format") -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.kind = kind if kind in ERROR_KINDS else "format"


def find_claude() -> str:
    found = shutil.which("claude")
    if found:
        return found
    # The monitor may have been started before the installer updated PATH.
    fallback = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    if fallback.exists():
        return str(fallback)
    raise UsageUnavailable("Claude Code CLI not found; install it and run `claude` once to log in",
                           1800, "missing")


def _zone(name: str | None) -> dt.tzinfo | None:
    """IANA zone from the CLI text; None means local time.

    Windows Python has no zone database unless the `tzdata` package is
    installed. The CLI prints the machine's own zone, so local time is the
    right fallback.
    """
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name.strip())
    except Exception:
        return None


def parse_reset(text: str, match: re.Match[str] | None, now: float) -> float | None:
    """Epoch seconds of the reset printed after a usage line, or None if absent/unreadable."""
    if match is None:
        return None
    reset = _RESET.match(text, match.end())
    if reset is None:
        return None
    hour = int(reset["hour"]) % 12 + (12 if reset["ampm"].lower() == "pm" else 0)
    minute = int(reset["minute"] or 0)
    zone = _zone(reset["zone"])
    current = dt.datetime.fromtimestamp(now, zone).replace(tzinfo=zone)
    candidates = []
    if reset["month"]:
        month = _MONTHS.get(reset["month"].lower())
        if month is None:
            return None
        # The text has no year: take the year that puts the reset closest to now
        # (handles a December sample with a January reset).
        for year in (current.year - 1, current.year, current.year + 1):
            try:
                candidates.append(current.replace(year=year, month=month, day=int(reset["day"]),
                                                  hour=hour, minute=minute, second=0, microsecond=0))
            except ValueError:
                pass
    else:
        today = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        candidates = [today, today + dt.timedelta(days=1)]
        candidates = [c for c in candidates if c.timestamp() > now - 60] or candidates
    if not candidates:
        return None
    best = min(candidates, key=lambda c: abs(c.timestamp() - now))
    return (best if zone else best.astimezone()).timestamp()


def parse_usage(text: str, now: float | None = None) -> dict[str, Any]:
    """Convert /usage output into the same record shape as the status-line cache."""
    session, week = _SESSION.search(text), _WEEK.search(text)
    if session is None and week is None:
        first = next((line.strip() for line in text.splitlines() if line.strip()), "no output")
        kind = "login" if _LOGIN_HINTS.search(text) else "format"
        raise UsageUnavailable(f"could not read Claude /usage output: {first[:120]}", 900, kind)
    now = time.time() if now is None else now
    return {
        "timestamp": now,
        "five_hour": {"used_percentage": float(session.group(1)) if session else None,
                      "resets_at": parse_reset(text, session, now)},
        "seven_day": {"used_percentage": float(week.group(1)) if week else None,
                      "resets_at": parse_reset(text, week, now)},
    }


def fetch_usage() -> dict[str, Any]:
    command = [find_claude(), "-p", "/usage", "--no-session-persistence"]
    workdir = CLI_CACHE.parent
    workdir.mkdir(parents=True, exist_ok=True)
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        result = subprocess.run(command, cwd=workdir, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, encoding="utf-8",
                                errors="replace", timeout=TIMEOUT, **options)
    except subprocess.TimeoutExpired as exc:
        raise UsageUnavailable("Claude /usage timed out", 300, "timeout") from exc
    except OSError as exc:
        raise UsageUnavailable(f"could not run Claude CLI: {exc}", 1800, "missing") from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        kind = "login" if _LOGIN_HINTS.search(result.stderr + result.stdout) else "format"
        raise UsageUnavailable(
            f"Claude /usage failed ({detail[0][:120] if detail else result.returncode}); "
            "run `claude` to check the login", 900, kind)
    return parse_usage(result.stdout)


def save(record: dict[str, Any], path: Path | None = None) -> None:
    path = CLI_CACHE if path is None else path
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                     delete=False) as out:
        json.dump(record, out)
        temp_name = out.name
    os.replace(temp_name, path)


class UsagePoller:
    """Schedules samples for the monitor loop, with backoff on failures."""

    def __init__(self, interval: int = DEFAULT_INTERVAL) -> None:
        self.interval = max(MIN_INTERVAL, interval)
        self.next_at = 0.0
        self.last_error: str | None = None
        self.last_error_kind: str | None = None

    def delay(self) -> float:
        return max(0.0, self.next_at - time.monotonic())

    def run(self) -> bool:
        """Sample once; returns True when a fresh sample was saved."""
        try:
            save(fetch_usage())
        except UsageUnavailable as exc:
            # A login problem is fixed by the user, so keep checking at the normal
            # interval: the screen switches back to CLI within one interval of the
            # user signing in again. Other failures back off longer.
            wait = self.interval if exc.kind == "login" else max(exc.retry_after, self.interval)
            self.next_at = time.monotonic() + wait
            self.last_error = str(exc)
            self.last_error_kind = exc.kind
            return False
        self.next_at = time.monotonic() + self.interval
        self.last_error = None
        self.last_error_kind = None
        return True

    def state(self) -> dict[str, Any]:
        """CLI mode state for hmhub.claude_usage(): enabled, plus the current failure."""
        return {"enabled": True, "error": self.last_error, "kind": self.last_error_kind}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    from hmhub import claude_usage, format_usage
    try:
        save(fetch_usage())
    except UsageUnavailable as exc:
        raise SystemExit(str(exc))
    print(format_usage(claude_usage()))


if __name__ == "__main__":
    main()
