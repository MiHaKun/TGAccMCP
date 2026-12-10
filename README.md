# TGAccMCP

在 Codex 中连接本机 Telegram Desktop，支持多账号、消息和文件操作。

## 安装

需要 Windows、支持插件的 Codex、PATH 中可用的 `uv`，以及带 Tkinter/Tcl 的 Python 3.10+。Telegram Desktop 必须是提供 REST 接口的版本；普通官方客户端无法直接使用。本插件不包含 Telegram 客户端。

带 HTTP REST API 的客户端及安装说明：[Telegram 定制客户端](https://miha.uk/docs/tutor/telegram-customize-client/)。

克隆仓库后注册本地市场并安装：

```powershell
git clone https://github.com/MiHaKun/TGAccMCP.git
cd TGAccMCP
codex plugin marketplace add ./local-marketplace
codex plugin add tgaccmcp@tgacc-local
```

首次启动需要联网安装 Python 依赖。重启 Codex，在输入框选择 `@TGAccMCP`，发送「初始化配置」。在弹出的本机窗口填写 REST 地址和令牌并保存；可选由 MCP 启动客户端，选择 EXE 后工作目录自动设为 EXE 所在目录。

保存后发送「列出已授权账号」检查连接。配置保存于 `%LOCALAPPDATA%/TGAccMCP/config.json`，令牌由 Windows 按当前用户加密。
