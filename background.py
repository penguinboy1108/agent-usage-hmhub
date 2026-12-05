"""Start, stop or inspect the local HubX monitor without a console window."""

from __future__ import annotations

import argparse
import datetime as dt
import os
from pathlib import Path
import subprocess
import sys
import time

from monitor import DEFAULT_RUNTIME, PROJECT, is_running, read_json, write_json


def show_status(runtime: Path) -> None:
    running = is_running(runtime)
    data = read_json(runtime / "monitor-status.json")
    print("Running" if running else "Stopped", "-", data.get("state", "not started"))
    if running and data.get("last_upload_at"):
        print("Last upload:", dt.datetime.fromtimestamp(data["last_upload_at"]).astimezone().isoformat())
    if running and data.get("idle_refresh_seconds"):
        print("Policy: check every", data.get("poll_seconds"),
              "seconds; minimum upload gap:",
              data.get("min_upload_seconds"), "seconds; unchanged screen refresh:",
              data["idle_refresh_seconds"], "seconds")
    if running and data.get("source_mode"):
        print("Sources:", data["source_mode"], "- conversation",
              "active" if data.get("conversation_active") else "idle")
        print("Last check:", data.get("last_check_reason"),
              "- checks since start:", data.get("checks_since_start"))
    if running and data.get("next_idle_refresh_at"):
        print("Next periodic refresh:",
              dt.datetime.fromtimestamp(data["next_idle_refresh_at"]).astimezone().isoformat())
    if running and data.get("error"):
        print("Retrying:", data["error"])
    if running and data.get("claude_cli_usage"):
        print("Claude CLI usage sampling:",
              data.get("claude_cli_usage_error") or "enabled, working")
    print("Log:", runtime / "monitor.log")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "stop", "status"), nargs="?", default="start")
    parser.add_argument("--port", help="serial port; auto-detected by default")
    parser.add_argument("--runtime-dir", type=Path, default=DEFAULT_RUNTIME)
    parser.add_argument("--claude-cli-usage", action=argparse.BooleanOptionalAction, default=None,
                        help="opt-in: sample Claude usage with `claude -p /usage`; "
                             "the choice is remembered for later starts (including USB prompts)")
    args = parser.parse_args()
    runtime = args.runtime_dir.resolve()
    runtime.mkdir(parents=True, exist_ok=True)
    options_file = runtime / "options.json"
    options = read_json(options_file)
    options.pop("claude_oauth", None)  # superseded by claude_cli_usage
    if args.claude_cli_usage is not None:
        options["claude_cli_usage"] = args.claude_cli_usage
        write_json(options_file, options)
    if args.action == "status":
        show_status(runtime)
        return 0
    if args.action == "stop":
        if not is_running(runtime):
            show_status(runtime)
            return 0
        (runtime / "stop.request").touch()
        # An in-flight image upload may take up to its 150 s timeout to finish.
        start = time.monotonic()
        notified = False
        while is_running(runtime) and time.monotonic() - start < 170:
            if not notified and time.monotonic() - start > 5:
                print("Waiting for the current HubX upload to finish...", flush=True)
                notified = True
            time.sleep(0.2)
        show_status(runtime)
        return 0
    if is_running(runtime):
        show_status(runtime)
        return 0
    command = [sys.executable, "-u", str(PROJECT / "monitor.py"), "--runtime-dir", str(runtime)]
    if args.port:
        command.extend(("--port", args.port))
    if options.get("claude_cli_usage") is True:
        command.append("--claude-cli-usage")
    popen_options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    process = subprocess.Popen(command, cwd=PROJECT, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **popen_options)
    deadline = time.monotonic() + 5
    while process.poll() is None and time.monotonic() < deadline:
        if (is_running(runtime)
                and read_json(runtime / "monitor-status.json").get("pid") == process.pid):
            break
        time.sleep(0.2)
    if process.poll() is not None:
        print("Monitor could not start. Check:", runtime / "monitor.log")
        return 1
    show_status(runtime)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
