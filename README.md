# Agent Usage on HM HubX

[English](README.md) | [简体中文](README.zh-CN.md)

A local Windows monitor for Codex and Claude Desktop / Claude Code account usage. It reads quota snapshots from the current PC and uploads a `320 × 170` display image to HM HubX over USB serial. Requires Python 3.11+. Normal operation does not access the HM Lab website.

For other device functions, USB/HID capabilities and the separate read-only explorer, see [Hardware discovery](docs/hardware-discovery.md).

## Hardware and protocol

Confirmed against the HM Lab HubX web driver 1.3.7 and tested on a connected HubX:

- USB device: `VID C019 / PID B300`. The test PC uses `COM3`.
- Serial settings: 115200 baud, 8 data bits, 1 stop bit, no parity.
- Fixed 253-byte binary packets with CRC-8 and device-requested image chunks.
- Display image: `320 × 170` pixels, little-endian RGB565.

## Quick start

Close or disconnect any HM Lab browser page connected to the device so that it releases the serial port. In PowerShell:

```powershell
cd H:\hmhub
python -m pip install -r requirements.txt
python -m unittest discover -v
python hmhub.py once
python usage_image.py --output usage.png
python hubx_serial.py --port COM3 probe
```

`probe` sends only an identity handshake; it does not modify the screen or settings. Once the output identifies the device as `HM HubX`, test one image upload:

```powershell
python hubx_serial.py --port COM3 upload usage.png
```

Replace `H:\hmhub` and `COM3` with the project location and serial port on your PC.

## Refresh policy

The monitor normally waits for native filesystem notifications instead of continuously reading quota files:

- **Codex:** local session events identify active and completed turns. During an active turn, quota checks run every **15 seconds**. A completion event triggers another check without waiting for the next polling tick.
- **Claude Desktop / Claude Code:** a quota-cache change triggers a check. Claude Desktop has no conversation-completion integration here; fresh values depend on the client writing a new cache sample.
- **Idle:** no 15-second quota polling. The monitor waits for file changes, a pending upload/retry, or the periodic image refresh.

When a quota value or stale-data status changes, the display updates as soon as the minimum upload interval allows. Successful uploads remain at least **60 seconds** apart; changes during that interval are combined into the latest snapshot. A conversation ending does not force a flash write when the displayed values are unchanged.

If nothing changes, the monitor refreshes the image **6 hours** after the last successful upload (each refresh is a full Flash write, and it only updates the `Last update at` label). Clock-driven changes - the `old` marker after 30 minutes and expired 5h/7d windows - are scheduled for the exact moment they happen, so they do not depend on this refresh. Percentages are shown and compared in whole percent, so sub-1% noise does not cause uploads. Restarting preserves the last upload record and does not bypass the minimum interval.

Filesystem monitoring uses `watchdog` and native Windows directory notifications. If monitoring cannot start, the program falls back to continuous polling. Use `--poll-only` to select that fallback explicitly. Codex session-log event names are an internal client format verified on the test PC, not a guaranteed public API.

A new sample timestamp alone does not count as a quota change; the periodic refresh updates those timestamps. Images are rendered and converted only when an upload is due. Idle checks do not repeatedly regenerate the PNG.

The image upload channel writes to device **flash storage**. The one-minute interval is an application rate limit, not a verified flash-endurance guarantee; active use causes more writes than the previous 15-minute minimum. Increase `--min-upload-seconds` to reduce upload frequency. The polling and unchanged-screen refresh intervals are also configurable:

```powershell
python monitor.py --port COM3 --poll-seconds 15 --min-upload-seconds 60 --idle-refresh-seconds 21600
```

The top-right `Last update at HH:MM` label is the image generation time, not a live clock. The time beside each account is that account's sample time.

## Run in the background

Start, inspect, or stop the monitor from PowerShell:

```powershell
.\hubx-monitor.cmd start --port COM3
.\hubx-monitor.cmd status
.\hubx-monitor.cmd stop
```

You can also double-click `hubx-monitor.cmd` to start with automatic device detection.

The terminal does not need to stay open after startup. The monitor itself is not registered to start at Windows sign-in; an optional USB prompt listener is described below. Status files and rotating logs are stored in the project's `.runtime` directory. A process lock prevents duplicate instances. `status` shows the source mode, conversation activity, last check reason, and check count.

The monitor retries approximately once a minute if USB is disconnected or another program holds the serial port. The stop command requests a graceful exit from this project's monitor only.

To keep logs visible in a terminal instead:

```powershell
python monitor.py --port COM3
```

## Prompt when HubX is plugged in (Windows)

Install the optional listener once for the current Windows user:

```powershell
.\hubx-usb.cmd install
.\hubx-usb.cmd status
```

The listener waits for Windows USB-interface notifications for **C019:B300**. When exactly one HubX is connected and the monitor is not running, it asks whether to start the monitor. **Yes** starts it; **No** does nothing and suppresses repeated prompts until reconnection. An already-running monitor is never started again. Multiple matching devices require manual port selection.

Installation creates the current user's `AgentUsageHMHubXPrompt` value under `HKCU\Software\Microsoft\Windows\CurrentVersion\Run`, pointing to this project's `usb_prompt.py` through `pythonw.exe`. It starts the listener immediately and again after sign-in. Keep Python and the project at their installed paths. No administrator service or device firmware changes are involved.

To stop the listener for the current session, or remove its startup registration:

```powershell
.\hubx-usb.cmd stop
.\hubx-usb.cmd uninstall
```

These commands affect the prompt listener, not a monitor that is already running; use `hubx-monitor.cmd stop` for that. Listener logs are in `.runtime/usb-prompt.log`. A non-interactive registration check is available with `python usb_prompt.py check`.

Each PC needs its own one-time setup. Plugging the hub into an unconfigured PC does not run software automatically. A physical unplug/replug is needed to verify the complete arrival-and-prompt interaction on a particular PC.

## Usage data sources

### Codex

Reads recent local quota snapshots from sessions under the current Windows user's `CODEX_HOME`, which defaults to `~/.codex`. These logs do **not** include ordinary ChatGPT web-chat message quotas.

### Claude Desktop

Automatically searches:

- `%LOCALAPPDATA%/Claude-Data/*/plan-usage-history.json`
- `%APPDATA%/Claude/plan-usage-history.json`

The client's v1/v2 history formats have been checked locally: `fh` is the five-hour usage percentage and `sd` is the seven-day percentage. In v2, `t` is a timestamp in milliseconds and the values are under `u`. Only quota snapshots are read; cookies and login credentials are not read. Set `HMHUB_CLAUDE_HISTORY` to use a different history-file path.

Claude Desktop updates this file itself. The monitor cannot produce fresh account data when the client is not running, has not refreshed usage, or has paused its background sampling. Opening the client's usage panel can trigger a refresh. File-change notifications react to new cache samples; they do not force a fresh service query at the end of every conversation.

Samples older than 30 minutes are marked `old`. When a snapshot has no reset timestamp, its five-hour and seven-day values become `--` after five hours and seven days respectively. This is an internal client cache format and may change in future releases.

### Claude Code (optional)

To capture Claude Code's status-line input, merge the following into `~/.claude/settings.json`. This configuration is not required when using the Claude Desktop source:

```json
{
  "statusLine": {
    "type": "command",
    "command": "python H:/hmhub/hmhub.py claude-hook"
  }
}
```

After a Claude Code interaction, the hook writes a quota sample to `%LOCALAPPDATA%/agent-usage-hmhub/claude.json`. Initial input without `rate_limits` leaves the previous valid sample intact. See the [official Claude Code status-line documentation](https://code.claude.com/docs/en/statusline) for the fields.

The Claude desktop app's Code tab does not run `statusLine`; this hook only works with the `claude` CLI in a terminal.

### Claude CLI usage sampling (optional, off by default)

Claude Desktop only records usage when it starts or when its usage page is opened, so the Claude line can go stale. To keep it current in the background, let the monitor run the Claude Code CLI's `/usage` command:

```powershell
.\hubx-monitor.cmd start --port COM3 --claude-cli-usage
```

**Read this before enabling it:**

- Install the Claude Code CLI and run `claude` once to log in with your Claude subscription.
- Every 5 minutes by default (`--claude-cli-seconds`, minimum 120) the monitor runs `claude -p /usage --no-session-persistence` and reads the "Current session" and "Current week (all models)" percentages. `/usage` is answered locally by the CLI: no model call, no usage cost, and no saved session.
- This project never reads your credentials; the CLI manages its own login and token renewal. Results are cached in `%LOCALAPPDATA%/agent-usage-hmhub/claude-cli.json`.
- `/usage` prints text meant for people. If a CLI update changes that text, the monitor reports "could not read Claude /usage output" in `hubx-monitor.cmd status` instead of showing guessed numbers.
- The choice is remembered in `.runtime/options.json`, so later starts (including the USB plug-in prompt) keep it. Turn it off with `.\hubx-monitor.cmd stop` then `.\hubx-monitor.cmd start --no-claude-cli-usage`.
- Test once with `python claude_cli_usage.py`.
- The badge next to "Claude" on the screen shows the active source: `CLI`, `DESKTOP` or `CODE`.
- When the source provides it, the reset time is shown right of each percentage: `reset 20:50` within a day, `reset Sat 13:00` further out (shortened if it does not fit). Claude CLI times come from the "resets ..." text of `/usage`, Codex times from its session logs; the Claude Desktop usage file has no reset times, so none are shown in Desktop mode. Once a reset passes, that window shows `--` until the next sample.
- In CLI mode, if a CLI sample fails the screen falls back to Claude Desktop data: the badge turns amber `DESKTOP` and the top-right shows the reason plus the time of the last good CLI sample, e.g. `CLI login expired · last 19:19`. Reasons: `CLI login expired` (not signed in or session expired, including `/usage` printing only the "Total cost" summary), `CLI not found`, `CLI unavailable` (timeout or unrecognised output).
- Login failures are retried at the normal interval (5 minutes by default), so after you sign in again with `claude` the next good sample switches the screen back to CLI. Other failures back off longer. The reason is also in `claude_cli_usage_error_kind` in `monitor-status.json`.

When several Claude sources are available, the monitor uses the newest sample.

Run `python hmhub.py once` at any time to check values, sources, and sample times. All percentages mean **used**, not remaining. Checking more frequently does not make the clients produce fresh quota samples more frequently.

## Moving to another PC

Copy the project code, install the dependencies in `requirements.txt`, and sign in to the appropriate clients on that PC. Adjust paths and the serial port if necessary. Install the USB prompt listener separately on each PC if wanted.

Do not copy personal account credentials, session logs, usage caches, or `.runtime`. Without network access, saved snapshots can still be displayed; the clients need access to their respective services to obtain fresh account usage.
