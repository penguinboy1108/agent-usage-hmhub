"""Opt-in Claude usage sampling through the Claude Code CLI's local /usage command.

Runs ``claude -p /usage --no-session-persistence`` and parses the percentages it
prints. The CLI handles its own login and token renewal; this project never
reads credentials. ``/usage`` is answered locally by the CLI, without a model
call. The output is meant for people, so a format change is reported as an
error instead of showing guessed numbers.
"""

from __future__ import annotations

import argparse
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


class UsageUnavailable(RuntimeError):
    """The sample cannot be taken now; ``retry_after`` says when to try again."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def find_claude() -> str:
    found = shutil.which("claude")
    if found:
        return found
    # The monitor may have been started before the installer updated PATH.
    fallback = Path.home() / ".local" / "bin" / ("claude.exe" if os.name == "nt" else "claude")
    if fallback.exists():
        return str(fallback)
    raise UsageUnavailable("Claude Code CLI not found; install it and run `claude` once to log in", 1800)


def parse_usage(text: str, now: float | None = None) -> dict[str, Any]:
    """Convert /usage output into the same record shape as the status-line cache."""
    session, week = _SESSION.search(text), _WEEK.search(text)
    if session is None and week is None:
        first = next((line.strip() for line in text.splitlines() if line.strip()), "no output")
        raise UsageUnavailable(f"could not read Claude /usage output: {first[:120]}", 900)
    return {
        "timestamp": time.time() if now is None else now,
        "five_hour": {"used_percentage": float(session.group(1)) if session else None,
                      "resets_at": None},
        "seven_day": {"used_percentage": float(week.group(1)) if week else None,
                      "resets_at": None},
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
        raise UsageUnavailable("Claude /usage timed out", 300) from exc
    except OSError as exc:
        raise UsageUnavailable(f"could not run Claude CLI: {exc}", 1800) from exc
    if result.returncode:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise UsageUnavailable(
            f"Claude /usage failed ({detail[0][:120] if detail else result.returncode}); "
            "run `claude` to check the login", 900)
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

    def delay(self) -> float:
        return max(0.0, self.next_at - time.monotonic())

    def run(self) -> bool:
        """Sample once; returns True when a fresh sample was saved."""
        try:
            save(fetch_usage())
        except UsageUnavailable as exc:
            self.next_at = time.monotonic() + max(exc.retry_after, self.interval)
            self.last_error = str(exc)
            return False
        self.next_at = time.monotonic() + self.interval
        self.last_error = None
        return True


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
