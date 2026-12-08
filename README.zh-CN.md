# Agent Usage on HM HubX

[English](README.md) | [简体中文](README.zh-CN.md)

Windows 本地监控器，使用 Python 3.11+：读取本机 Codex 与 Claude Desktop / Claude Code 的用量，把 `320 × 170` 画面通过 HubX 的 USB 串口上传。日常运行不访问 HM Lab 官网。

设备的其他功能、USB/HID 能力和独立只读探测工具见[硬件能力探测记录](docs/hardware-discovery.zh-CN.md)。

已从 HM Lab HubX 网页驱动 1.3.7 确认：

- 设备：`VID C019 / PID B300`，本机目前为 `COM3`
- 串口：115200、8 数据位、1 停止位、无校验
- 固定 253 字节二进制帧，CRC-8，多包请求式图片传输
- 屏幕画面：`320 × 170`、RGB565 小端序

## 第一次测试

先关闭已连接设备的 HM Lab 网页，否则网页会占用 COM3。PowerShell 中运行：

```powershell
cd H:\hmhub
python -m pip install -r requirements.txt
python -m unittest discover -v
python hmhub.py once
python usage_image.py --output usage.png
python hubx_serial.py --port COM3 probe
```

`probe` 只发送设备身份握手，不修改屏幕或配置。确认输出是 `HM HubX` 后，再执行一次实际写屏：

```powershell
python hubx_serial.py --port COM3 upload usage.png
```

监控器默认使用系统文件变化通知，而不是一直读取用量文件：

- **Codex：**从本机会话日志识别对话开始、结束；对话期间每 15 秒检查，结束事件触发一次检查，不必等下一轮轮询。
- **Claude Desktop / Claude Code：**用量缓存写入新采样时触发检查。当前没有接入 Claude Desktop 的对话结束事件，能否获得新数据仍取决于客户端何时更新缓存。
- **空闲：**不做 15 秒用量轮询，只等待文件变化、待处理写屏/重试或定时画面刷新。

用量数值或过期状态变化时，在满足最小写入间隔后更新屏幕；没有变化时，距离上次成功写屏满 6 小时才刷新一次画面时间（每次刷新都是一次完整的 Flash 写入，只为更新 `Last update at` 时间）。30 分钟后的 `old` 标记、5h/7d 窗口过期这类随时间发生的变化，会精确地安排到发生时刻检查，不依赖定时刷新。百分比按整数显示和比较，不足 1% 的波动不会触发写屏。两次成功写屏至少间隔 60 秒，期间变化会合并为最新值；重启保留上次写屏记录，不会绕过间隔。对话结束只触发重新读取，数值不变时不会因此强制写 Flash。

文件监听通过 `watchdog` 使用 Windows 原生目录通知；监听无法启动时自动回退到持续轮询，也可以用 `--poll-only` 显式选择轮询。Codex 日志事件名是本机版本验证过的内部格式，并非承诺稳定的公共 API。

单纯的采样时间变化不计为用量变化，由定时刷新更新。仅在确实需要写屏时才绘图和转换像素，空闲检查不重复生成 PNG。顶部 `Last update at HH:MM` 表示上次画面生成时间，不是实时钟表。

当前仍通过图片下载通道写设备 FLASH；这个一分钟间隔是程序的限流策略，不是已验证的 Flash 寿命保证，活跃使用时写入次数会比旧版 15 分钟间隔更多。可以用 `--min-upload-seconds` 增大最小间隔，或用 `--poll-seconds`、`--idle-refresh-seconds` 调整检查与无变化刷新周期：

```powershell
python monitor.py --port COM3 --poll-seconds 15 --min-upload-seconds 60 --idle-refresh-seconds 21600
```

后台启动、查看状态、停止（PowerShell 或双击启动文件均可）：

```powershell
.\hubx-monitor.cmd start --port COM3
.\hubx-monitor.cmd status
.\hubx-monitor.cmd stop
```

启动后不需要保持终端打开。监控器本身不在登录时直接自启；下文提供可选的 USB 插入提示监听器。状态和轮转日志保存在本目录 `.runtime`，程序使用进程锁避免重复启动。`status` 会显示监听模式、对话是否活跃、上次检查原因和检查次数。USB 断开或端口被网页占用时，每分钟自动重试。停止操作只通知本项目进程退出。

如果希望在终端看实时日志：

```powershell
python monitor.py --port COM3
```

## 插入 HubX 后询问是否启动（Windows）

在当前 Windows 用户下安装一次可选监听器：

```powershell
.\hubx-usb.cmd install
.\hubx-usb.cmd status
```

监听器等待 **C019:B300** 的 Windows USB 接口通知。连接一个 HubX 且监控器尚未运行时，询问是否启动；点击“是”才启动，点击“否”则不执行，并在这次连接期间不重复询问。监控器已运行时不重复启动；多个匹配设备需要手动指定端口。

安装会在当前用户的 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 中创建 `AgentUsageHMHubXPrompt`，通过 `pythonw.exe` 运行本项目的 `usb_prompt.py`；立即启动监听器，并在以后登录时启动。请保持 Python 和项目路径不变。无需管理员服务，也不修改设备固件。

停止当前会话的监听器，或移除其登录启动项：

```powershell
.\hubx-usb.cmd stop
.\hubx-usb.cmd uninstall
```

这两个命令只影响插入提示监听器；已经运行的用量监控器用 `hubx-monitor.cmd stop` 停止。监听日志在 `.runtime/usb-prompt.log`，可以用 `python usb_prompt.py check` 无交互检查设备通知注册。

每台电脑都需要单独配置一次；插到未配置的电脑不会自动执行程序。完整的插入与弹窗交互仍需要在对应电脑实际拔插验证。

## 用量来源

- Codex：读取当前 Windows 用户 `CODEX_HOME`（默认 `~/.codex`）最近会话里的本地配额快照。普通 ChatGPT 网页消息额度不在这些日志中。
- Claude Desktop：自动查找 `%LOCALAPPDATA%/Claude-Data/*/plan-usage-history.json` 和 `%APPDATA%/Claude/plan-usage-history.json`。已核对本机客户端的 v1/v2 历史格式：`fh` 为五小时百分比、`sd` 为七天百分比；v2 的 `t` 是毫秒时间戳，数值位于 `u`。仅读取用量快照，不读取 Cookie 或登录凭据。可通过 `HMHUB_CLAUDE_HISTORY` 指定其他路径。
- 该文件由 Claude Desktop 自己更新；客户端未运行、未刷新用量或暂停后台采样时，本监控器无法生成新数据。打开客户端的用量面板可触发其刷新。文件通知只响应新采样，不会强制客户端在每次对话结束后查询服务。屏幕行尾显示采样时间，超过 30 分钟标为 `old`；没有重置时间的旧快照，五小时/七天后分别显示 `--`。这是本机客户端内部缓存格式，后续版本可能变化。
- Claude Code：作为另一个可选来源，把状态栏输入交给本脚本。在 `~/.claude/settings.json` 合并（不需要为使用 Claude Desktop 而额外配置）：

```json
{
  "statusLine": {
    "type": "command",
    "command": "python H:/hmhub/hmhub.py claude-hook"
  }
}
```

Claude Code 完成一次交互后会写入当前用户的 `%LOCALAPPDATA%/agent-usage-hmhub/claude.json`；初始输入缺少 `rate_limits` 时保留上一条有效采样。官方字段说明见 [Claude Code 状态栏文档](https://code.claude.com/docs/en/statusline)。桌面 App 的 Code 标签页不运行 `statusLine`，这个钩子只在终端的 `claude` 命令行里有效。

- Claude CLI 用量采样（可选，默认关闭）：Claude Desktop 只在启动或打开用量页面时记录用量，Claude 那一行容易过时。需要后台自动更新时，让监控器运行 Claude Code 命令行的 `/usage`：

```powershell
.\hubx-monitor.cmd start --port COM3 --claude-cli-usage
```

**开启前请了解：**

- 需要先安装 Claude Code 命令行，运行一次 `claude` 并用 Claude 订阅账号登录。
- 默认每 5 分钟（`--claude-cli-seconds`，最少 120 秒）运行一次 `claude -p /usage --no-session-persistence`，读取 "Current session" 和 "Current week (all models)" 两个百分比。`/usage` 由命令行在本地处理：不调用模型、不消耗用量、不保存会话。
- 本项目不读取任何凭据，登录和令牌续期都由 Claude Code 命令行自己负责。结果缓存在 `%LOCALAPPDATA%/agent-usage-hmhub/claude-cli.json`。
- `/usage` 输出的是给人看的文字；如果命令行更新后格式变了，`hubx-monitor.cmd status` 会显示"could not read Claude /usage output"，不会显示猜测的数字。
- 开关会记在 `.runtime/options.json`，之后的启动（包括插入 HubX 时的提示）都会沿用；关闭时先 `.\hubx-monitor.cmd stop`，再 `.\hubx-monitor.cmd start --no-claude-cli-usage`。
- 可以先用 `python claude_cli_usage.py` 测试一次。
- 屏幕上 Claude 名字旁的标签显示当前数据来源：`CLI`、`DESKTOP` 或 `CODE`。
- 来源提供重置时间时，百分比右侧显示重置时间：一天内显示 `reset 20:50`，更远显示 `reset Sat 13:00`（放不下时自动缩短）。Claude CLI 从 `/usage` 的 "resets ..." 文字解析，Codex 来自本地会话日志；Claude Desktop 的用量文件没有重置时间，所以 Desktop 模式下不显示。重置时间一过，该窗口显示 `--`，直到下一次采样。
- CLI 模式下查询失败时，自动改用 Claude Desktop 的数据，标签变为琥珀色 `DESKTOP`，右上角显示原因和最后一次 CLI 成功查询的时间，例如 `CLI login expired · last 19:19`。原因分为：`CLI login expired`（未登录或登录过期，包括 `/usage` 只返回 "Total cost" 汇总的情况）、`CLI not found`、`CLI unavailable`（超时或输出格式无法识别）。
- 登录过期时仍按正常间隔（默认 5 分钟）重试；用户重新运行 `claude` 登录后，下一次成功查询会自动切回 CLI 并刷新屏幕。其他错误的重试间隔更长。`hubx-monitor.cmd status` 和 `monitor-status.json` 里的 `claude_cli_usage_error_kind` 会显示原因。

多个 Claude 来源同时存在时使用采样时间最新的一个。

`python hmhub.py once` 可随时核对当前采样值、来源与时间。图顶端 `Last update at` 时间是画面生成时间，行尾时间是账号数据采样时间。所有百分比均表示“已用”，不是剩余。检查频率提高不会让客户端产生更频繁的新采样。

换到公司电脑时复制本目录的代码、安装 `requirements.txt` 中的依赖，在那台电脑登录对应客户端；需要插入提示时，在新电脑单独安装监听器。不要复制个人账号凭据、会话、用量缓存或 `.runtime`。没有网络时可以显示已保存的快照；客户端取得最新账号用量仍需要访问相应服务。
