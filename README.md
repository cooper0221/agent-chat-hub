# Agent Chat Hub

[中文说明](README.zh-CN.md)

**One place for all your coding-agent chats: Claude Code, Codex, WorkBuddy and Antigravity.**

If you open the same project folder in several coding agents, each one keeps its own chat
history and none of them knows what the others did. Agent Chat Hub reads the local history
of all three, groups it by workspace (project folder), and can copy any conversation into
another agent as a *native* session. You can then continue the same conversation in a
different agent, in the same workspace.

Everything runs locally. Nothing is uploaded anywhere.

> **Status:** personal tool, tested on Windows 11 only. It reads and writes the private
> storage formats of other apps, which can change with any update. Back up first and use at
> your own risk.

## Features

- **Unified viewer.** All sessions from all three agents, grouped by workspace, with filters by
  folder and by agent, search, and Markdown rendering (tables, code blocks with copy buttons).
- **Every account.** Shows history from every account you have used in each agent on this computer.
- **Sync to another agent.** Writes a conversation into Claude, Codex, WorkBuddy or Antigravity as a real
  session in the same workspace, so it shows up in that app's session list and you can keep chatting.
  - Synced sessions go to the account currently signed in to the target app.
  - Incremental, in both directions: a conversation has one entry in the hub and at most one session per agent.
    Syncing adds only the messages the other side is missing, to that same session, even if you continued on both sides.
  - Every sync can be undone.
- **Delete everywhere.** Deleting a session in the hub deletes it in its own app too (optionally
  its synced copies), using each app's own delete mechanism. Deleted sessions can be restored
  from "最近删除" (Recently deleted).
- **Handoff prompt.** Exports a conversation as Markdown into `<workspace>/.ai-history/` and copies
  a short prompt you can paste into any agent.
- **Desktop app.** Native window (WebView2), tray icon, single instance. Closing the window keeps it
  running in the tray.
- **Appearance.** Light, dark, eye-care (sepia) or follow-system theme; font, chat font size, line
  spacing, content width and UI zoom.
- **English / Chinese UI.** Switch with the globe button in the top bar. The default follows your
  system language.

## Supported agents

| Agent | Where it reads history | How sync writes |
|---|---|---|
| Claude Code (Claude desktop app, Code tab) | `~/.claude/projects/*/*.jsonl` | transcript + desktop session metadata in `%APPDATA%\Claude\claude-code-sessions\<account>\<org>\` |
| Codex (desktop / CLI / IDE) | `~/.codex/sessions/**/rollout-*.jsonl[.zst]`, `~/.codex/archived_sessions/` | rollout file + `state_5.sqlite` thread row + `session_index.jsonl` |
| WorkBuddy | `~/.workbuddy/projects/*/*.jsonl` | session file + `workbuddy.db` session/space rows |
| Antigravity | `~/.gemini/antigravity/conversation_summaries.db` (its search index) | through Antigravity's own local service (it must be running) |

Notes:

- **Claude:** the desktop app loads its session list only at startup, so restart it to see a synced
  session. It also rewrites its session files while running, so deleting a Claude session is queued
  and applied after Claude quits (the hub must be running at that moment).
- **Codex:** permanent delete goes through Codex's own `codex app-server` (`thread/delete`), so the
  `codex` command must be on your PATH. Sessions spawned internally by Codex (e.g. guardian
  sub-agents) are hidden.
- **WorkBuddy:** delete is WorkBuddy's own soft delete (`deleted_at`).
- **Antigravity:** sync, delete and restore go through its undocumented local service, so Antigravity must be running and an update may break them. Synced chats go into the Antigravity project for the same folder (created if missing). Restoring keeps message text only.

## Safety

- Before any database write, the whole database is backed up with SQLite's backup API to
  `~/.agent-chat-hub/backups/` (latest 20 kept).
- Syncs are logged to `~/.agent-chat-hub/sync-log.jsonl` and can be undone. Deletions are logged
  to `~/.agent-chat-hub/deleted.jsonl`, and the removed files go to `~/.agent-chat-hub/trash/`
  so they can be restored.
- The server listens on `127.0.0.1` only. Write requests require an `X-Hub: 1` header, so other web
  pages can't trigger them.
- To decide which account a synced session belongs to, the hub reads only the account/user **IDs**
  from each app's local config. It never reads, stores or sends tokens.

## Run from source

Requires Python 3.10+.

```powershell
pip install -r requirements.txt

# Web version: opens http://127.0.0.1:8765 in your browser
python agent_chat_hub.py
python agent_chat_hub.py --port 9000 --no-browser

# Desktop version: window + tray icon
python app.py
```

The web version only needs `zstandard`. The desktop version also needs `pywebview`, `pystray`
and `Pillow`, plus Microsoft Edge WebView2, which ships with Windows 11.

## Build the Windows app

```powershell
.\build.ps1 -InstallDeps
```

This produces `dist\AgentChatHub\AgentChatHub.exe`. Create a shortcut to it if you like.
`make_icon.py` regenerates `icon.ico` / `icon.png`.

## Project layout

| File | Purpose |
|---|---|
| `agent_chat_hub.py` | Parsers for the three agents, workspace index, local HTTP server and API |
| `hub_page.html` | The whole UI (single file, no build step) |
| `links.py` | Conversation index: which sessions are the same conversation, and which messages each one has |
| `native_sync.py` | Writes conversations as native sessions; incremental append; undo |
| `session_delete.py` | Delete / restore in each app |
| `app.py` | Desktop entry: pywebview window, tray icon, single instance |
| `make_icon.py` | Generates the app icon |
| `build.ps1` | PyInstaller build script |

User data (settings, logs, backups, trash) lives in `~/.agent-chat-hub/`.

## Limitations

- Only tested on Windows 11. The paths for the three agents are Windows-style, and macOS/Linux
  would need changes.
- Storage formats are undocumented and may change when the agents update. If sync breaks after
  an update, the viewer usually still works.
- Only user and assistant text messages are shown and synced. Tool calls, file diffs and images
  are not.

## Disclaimer

Not affiliated with or endorsed by Anthropic, OpenAI, Tencent or Google. Claude, Codex, WorkBuddy and Antigravity are
trademarks of their respective owners.

## License

[MIT](LICENSE)
