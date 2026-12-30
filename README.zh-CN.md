# Agent Chat Hub（智能体聊天记录中心）

[English](README.md)

**把 Claude Code、Codex、WorkBuddy、Antigravity 的聊天记录放到一个地方看，还能互相同步。**

同一个项目文件夹在几个编程智能体里都打开过，但每个智能体的聊天记录是分开的，谁也不知道别人做了什么。
Agent Chat Hub 读取这三个智能体在本机的聊天记录，按工作区（项目文件夹）汇总显示；
还能把任意一段对话写成另一个智能体的**原生会话**，在同一工作区里换一个智能体接着聊。

全部在本机运行，不上传任何数据。

> **状态：** 个人工具，只在 Windows 11 上测试过。它会读写其他应用的内部存储格式，这些格式随时可能随应用更新而变化。
> 使用前请先备份，风险自负。

## 功能

- **统一查看**：三个智能体的所有会话按工作区分组；可按文件夹、按智能体筛选，支持搜索；
  Markdown 渲染（表格、带复制按钮的代码块）。
- **所有账号**：本机上每个智能体登录过的所有账号的记录都会显示。
- **同步到其他智能体**：把对话写成 Claude / Codex / WorkBuddy / Antigravity 同一工作区里的真实会话，在对方的会话列表里能看到，点开就能继续聊。
  - 写入目标应用**当前登录的账号**。
  - 双向增量同步：一段对话在聊天中心里只有一个编号，每个智能体最多对应一条会话。再次同步只把对方缺的消息加进原来那条会话；两边都接着聊过也可以。
  - 每次同步都可以撤销。
- **一处删除，处处删除**：在中心删除会话，会用对方应用自己的删除方式同步删除（可选连同步出去的副本一起删）；
  可以在“最近删除”里恢复。
- **交接提示**：把对话导出成 Markdown 存到 `<工作区>/.ai-history/`，并复制一句交接提示，粘贴到任意智能体即可。
- **桌面应用**：独立窗口（WebView2）、托盘图标、单实例；关闭窗口后缩到托盘继续运行。
- **外观**：白天 / 夜间 / 护眼 / 跟随系统主题；字体、聊天字号、行距、对话宽度、界面缩放。
- **中英文界面**：点顶部栏的地球图标切换；默认跟随系统语言。

## 支持的智能体

| 智能体 | 读取位置 | 同步时写入 |
|---|---|---|
| Claude Code（Claude 桌面端 Code 标签页） | `~/.claude/projects/*/*.jsonl` | 对话文件 + `%APPDATA%\Claude\claude-code-sessions\<账号>\<组织>\` 里的会话信息 |
| Codex（桌面端 / CLI / IDE 插件） | `~/.codex/sessions/**/rollout-*.jsonl[.zst]`、`~/.codex/archived_sessions/` | rollout 文件 + `state_5.sqlite` 会话行 + `session_index.jsonl` |
| WorkBuddy | `~/.workbuddy/projects/*/*.jsonl` | 会话文件 + `workbuddy.db` 的会话 / 空间行 |
| Antigravity | `~/.gemini/antigravity/conversation_summaries.db`（它的搜索索引） | 通过 Antigravity 自带的本机后台（需要它正在运行） |

说明：

- **Claude**：桌面端只在启动时读取会话列表，同步过去的会话要重启 Claude 才能看到。
  它运行时会把会话信息写回磁盘，所以删除 Claude 会话会先排队，等 Claude 退出后再执行（那时中心需要开着）。
- **Codex**：永久删除通过 Codex 自己的 `codex app-server`（`thread/delete`）完成，需要 `codex` 命令在 PATH 里。
  Codex 内部的子代理会话（如 guardian）不显示。
- **WorkBuddy**：删除使用 WorkBuddy 自己的软删除（`deleted_at`）。
- **Antigravity**：同步、删除、恢复都通过它未公开的本机后台接口，所以 Antigravity 必须正在运行，它更新后也可能失效。同步过去的对话会放进同一文件夹对应的项目，没有就新建。恢复只保留消息文字。

## 安全措施

- 写任何数据库之前，先用 SQLite 备份接口整库备份到 `~/.agent-chat-hub/backups/`（保留最近 20 份）。
- 同步记录在 `~/.agent-chat-hub/sync-log.jsonl`，可撤销；删除记录在 `~/.agent-chat-hub/deleted.jsonl`，
  被删的文件放进 `~/.agent-chat-hub/trash/`，可恢复。
- 服务只监听 `127.0.0.1`；写操作要求请求头 `X-Hub: 1`，其他网页无法跨站调用。
- 判断同步到哪个账号时，只读取各应用本地配置里的账号 / 用户 **ID**，不读取、不保存、不发送任何 token。

## 从源码运行

需要 Python 3.10 以上。

```powershell
pip install -r requirements.txt

# 网页版：在浏览器打开 http://127.0.0.1:8765
python agent_chat_hub.py
python agent_chat_hub.py --port 9000 --no-browser

# 桌面版：独立窗口 + 托盘图标
python app.py
```

网页版只需要 `zstandard`；桌面版还需要 `pywebview`、`pystray`、`Pillow`，以及 Windows 11 自带的 Microsoft Edge WebView2。

## 打包 Windows 应用

```powershell
.\build.ps1 -InstallDeps
```

生成 `dist\AgentChatHub\AgentChatHub.exe`，可以给它建一个快捷方式。`make_icon.py` 用来重新生成 `icon.ico` / `icon.png`。

## 文件说明

| 文件 | 作用 |
|---|---|
| `agent_chat_hub.py` | 三个智能体的记录解析、工作区索引、本地 HTTP 服务和接口 |
| `hub_page.html` | 全部界面（单文件，无需构建） |
| `links.py` | 对话索引：哪些会话是同一段对话、各自已有哪些消息 |
| `native_sync.py` | 把对话写成原生会话；增量追加；撤销 |
| `session_delete.py` | 在各应用里删除 / 恢复 |
| `app.py` | 桌面版入口：pywebview 窗口、托盘图标、单实例 |
| `make_icon.py` | 生成应用图标 |
| `build.ps1` | PyInstaller 打包脚本 |

用户数据（设置、日志、备份、回收站）在 `~/.agent-chat-hub/`。

## 局限

- 只在 Windows 11 上测试过；三个智能体的路径都是按 Windows 写的，macOS / Linux 需要改动。
- 存储格式没有公开文档，智能体更新后可能变化；如果同步失效，查看功能通常仍然可用。
- 只显示和同步用户与助手的文字消息，工具调用、文件改动、图片不包含在内。

## 声明

与 Anthropic、OpenAI、腾讯、Google 无关联，也未获其认可。Claude、Codex、WorkBuddy、Antigravity 是其各自所有者的商标。

## 许可证

[MIT](LICENSE)
