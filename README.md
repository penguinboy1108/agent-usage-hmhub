# Agent usage on HM HubX

Windows 本地原型，Python 3.8+，仅使用标准库。每 15 秒在终端显示本机最近一次可用的 Codex 和 Claude Code 配额快照，并按 USB VID/PID 和串口接口检测 HubX。当前未实现物理屏幕输出。串口枚举本身不能确认屏幕使用哪个接口。

## 运行

将 hmhub.py 下载到 H:\hmhub，或放到任意目录。打开 PowerShell：

```powershell
cd H:\hmhub
py -3 hmhub.py once
py -3 hmhub.py preview
```

Ctrl+C 退出。换电脑时只需复制脚本，在新电脑上用自己的工作账号使用相应 CLI。脚本不访问 HM 网站。

## 数据来源

- Codex 读取当前 Windows 用户 CODEX_HOME（默认 ~/.codex）下 sessions 里的 token_count 事件，仅检查最近修改的 12 个会话文件各自最后 512 KiB，取时间最新的默认 Codex 配额样本。这里的用量属于产生日志时的登录会话。切换账号后先在新会话里使用一次 Codex，核对样本时间。普通 ChatGPT 网页聊天的消息配额没有接入。
- Claude Code 可在状态栏命令中调用此脚本。若还没有自定义状态栏，将以下字段合并到 ~/.claude/settings.json。已有命令可在原脚本中将同一份标准输入传给本脚本，再输出原状态栏。请按本机安装路径调整 command。

```json
{
  "statusLine": {
    "type": "command",
    "command": "py -3 H:/hmhub/hmhub.py claude-hook"
  }
}
```

在 Claude Code 中完成一次交互后检查预览。只有客户端提供 rate_limits 时才有百分比。程序仅把两个窗口的百分比、重置时间与采样时间写入当前 Windows 用户的 LocalAppData/agent-usage-hmhub/claude.json。换电脑不用复制这个文件或任何登录凭据。

数值均为已使用百分比。缺失或已过重置时间的窗口显示 --。样本时间为本机时间，终端刷新不会触发账号查询。暂未验证 Windows 实机或 HubX 绘屏。
