"""
Agent Chat Hub — 智能体聊天记录中心

本地 HTTP 服务 + 网页：把 Claude Code、Codex、WorkBuddy 在本机的聊天记录按「工作区」汇总查看，
并能把一段对话同步成另一个智能体的原生会话（native_sync.py）、删除/恢复会话（session_delete.py）。

  * 读取：只读各智能体的记录文件和数据库（Codex 的 .jsonl.zst 压缩记录会在内存里解压）。
  * 写入：只在你点「同步」「删除」「恢复」时发生；写数据库前先整库备份到 ~/.agent-chat-hub/backups/，
          每次操作都记日志，可撤销 / 恢复。
  * 只监听 127.0.0.1；写操作要求请求头 X-Hub: 1，防止其他网页跨站调用。

用法：  python agent_chat_hub.py            （默认端口 8765，自动打开浏览器）
        python agent_chat_hub.py --port 9000 --no-browser
桌面版入口见 app.py。
"""
import argparse
import datetime as dt
import glob
import json
import os
import re
import sqlite3
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import links
import native_sync
import session_delete
from native_sync import tr, ui_lang

HOME = os.path.expanduser("~")
CLAUDE_DIR = os.path.join(HOME, ".claude", "projects")
CODEX_DIR = os.path.join(HOME, ".codex", "sessions")
CODEX_INDEX = os.path.join(HOME, ".codex", "session_index.jsonl")
WB_DIR = os.path.join(HOME, ".workbuddy", "projects")
WB_DB = os.path.join(HOME, ".workbuddy", "workbuddy.db")

NO_WS_KEY = "__no_workspace__"
AGENT_NAMES = {"claude": "Claude", "codex": "Codex", "workbuddy": "WorkBuddy", "antigravity": "Antigravity"}
HISTORY_DIRNAME = ".ai-history"


# ---------------------------------------------------------------- helpers
def norm_ws(path):
    """把工作区路径规整成可比较的 key（Windows 下不区分大小写、统一斜杠）。"""
    if not path:
        return ""
    p = path.replace("/", "\\").rstrip("\\")
    return p.lower()


def to_ms(ts):
    if ts is None:
        return 0
    if isinstance(ts, (int, float)):
        return int(ts if ts > 1e12 else ts * 1000)
    try:
        return int(dt.datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return 0


SR_RE = re.compile(r"<system-reminder[^>]*>.*?</system-reminder>", re.S)
TAG_NOISE_RE = re.compile(
    r"<(environment_context|user_info|identity_context|command-[a-z-]+|local-command-[a-z]+)[^>]*>.*?</\1>", re.S)


def clean_text(text):
    text = SR_RE.sub("", text or "")
    text = TAG_NOISE_RE.sub("", text)
    m = re.search(r"<user_query>(.*?)</user_query>", text, re.S)
    if m:
        text = m.group(1)
    m = re.match(r"# Files mentioned by the user:(.*?)\n## My request(?: for Codex)?:\s*", text, re.S)
    if m:  # Codex 附件：只保留文件名 + 用户真正的请求
        files = re.findall(r"^## (.+?): ", m.group(1), re.M)
        text = "".join(f"[附件] {f}\n" for f in files) + "\n" + text[m.end():]
    elif "## My request for Codex:" in text:
        text = text.split("## My request for Codex:", 1)[1]
    return text.strip()


def open_text(path):
    """打开 jsonl；Codex 会把旧会话压缩成 .jsonl.zst，这里透明解压。"""
    if path.endswith(".zst"):
        import io
        import zstandard
        with open(path, "rb") as f:
            data = zstandard.ZstdDecompressor().stream_reader(f).read()
        return io.StringIO(data.decode("utf-8", errors="replace"))
    return open(path, encoding="utf-8", errors="replace")


def iter_jsonl(path):
    try:
        with open_text(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    continue
    except Exception as e:  # 文件读不了/解压失败：跳过
        print(f"[读取失败] {path}: {e}")
        return


def texts_from_content(content, kinds):
    if isinstance(content, str):
        return content
    out = []
    for c in content or []:
        if isinstance(c, dict) and c.get("type") in kinds and isinstance(c.get("text"), str):
            out.append(c["text"])
    return "\n".join(out)


# ---------------------------------------------------------------- parsers
# 每个 parser 返回 dict: agent, id, cwd, title, messages[{role, text, ts}]
def parse_claude(path):
    cwd, title, msgs = "", "", []
    for d in iter_jsonl(path):
        t = d.get("type")
        if t == "custom-title" and d.get("customTitle"):
            title = d["customTitle"]
        elif t == "summary" and d.get("summary") and not title:
            title = d["summary"]
        if t not in ("user", "assistant") or d.get("isSidechain") or d.get("isMeta"):
            continue
        cwd = cwd or d.get("cwd", "")
        m = d.get("message") or {}
        content = m.get("content")
        if t == "user":
            if isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
                continue
            text = clean_text(texts_from_content(content, ("text",)))
        else:
            text = texts_from_content(content, ("text",)).strip()
        if text:
            msgs.append({"role": t, "text": text, "ts": to_ms(d.get("timestamp"))})
    return {"agent": "claude", "id": os.path.splitext(os.path.basename(path))[0], "cwd": cwd,
            "title": title, "messages": msgs}


_codex_titles = {}


def load_codex_titles():
    _codex_titles.clear()
    for d in iter_jsonl(CODEX_INDEX):
        if d.get("id") and d.get("thread_name"):
            _codex_titles[d["id"]] = d["thread_name"]


CODEX_INJECTED = ("<environment_context", "<user_instructions", "# AGENTS.md", "<permissions", "<turn_aborted",
                  "<subagent_notification", "<user_shell_command")


def parse_codex(path):
    sid, cwd, msgs, fallback, sub = "", "", [], [], False
    for d in iter_jsonl(path):
        p = d.get("payload") or {}
        typ = d.get("type")
        if typ == "session_meta":
            sid = p.get("id") or p.get("session_id") or sid
            cwd = p.get("cwd") or cwd
            src = p.get("source")
            if isinstance(src, dict) and "subagent" in src:  # Codex 内部子代理（如 guardian 审查），不是用户会话
                sub = True
        elif typ == "event_msg" and p.get("type") == "item_completed":
            item = p.get("item") or {}
            it = item.get("type")
            if it == "UserMessage":
                text = clean_text(texts_from_content(item.get("content"), ("text",)))
                role = "user"
            elif it == "AgentMessage":
                text = texts_from_content(item.get("content"), ("Text", "text")).strip()
                role = "assistant"
            else:
                continue
            if text:
                msgs.append({"role": role, "text": text, "ts": to_ms(d.get("timestamp"))})
        elif typ == "response_item" and p.get("type") == "message" and p.get("role") in ("user", "assistant"):
            # 旧版本 rollout 没有 item_completed，只能从 response_item 取
            if p["role"] == "user":
                text = texts_from_content(p.get("content"), ("input_text", "text"))
                if text.lstrip().startswith(CODEX_INJECTED):
                    continue
                text = clean_text(text)
            else:
                text = texts_from_content(p.get("content"), ("output_text", "text")).strip()
            if text:
                fallback.append({"role": p["role"], "text": text, "ts": to_ms(d.get("timestamp"))})
    sid = sid or os.path.basename(path).split(".")[0]
    s = {"agent": "codex", "id": sid, "cwd": cwd, "title": _codex_titles.get(sid, ""), "messages": msgs or fallback}
    if sub:
        s["messages"] = []
    return s


def codex_files():
    # 压缩的放前面：同一会话若同时有 .jsonl，以未压缩的（较新）为准
    zst = glob.glob(os.path.join(CODEX_DIR, "**", "rollout-*.jsonl.zst"), recursive=True)
    plain = glob.glob(os.path.join(CODEX_DIR, "**", "rollout-*.jsonl"), recursive=True)
    arch = os.path.join(HOME, ".codex", "archived_sessions")
    archived = glob.glob(os.path.join(arch, "rollout-*.jsonl.zst")) + glob.glob(os.path.join(arch, "rollout-*.jsonl"))
    return archived + zst + plain


_wb_titles = {}
_wb_deleted = set()


def load_wb_titles():
    _wb_titles.clear()
    _wb_deleted.clear()
    if not os.path.exists(WB_DB):
        return
    try:
        db = sqlite3.connect(f"file:{WB_DB}?mode=ro", uri=True, timeout=2)
        for sid, title, custom, deleted in db.execute("select id, title, custom_title, deleted_at from sessions"):
            _wb_titles[sid] = custom or title or ""
            if deleted:  # 在 WorkBuddy 里已删除
                _wb_deleted.add(sid)
        db.close()
    except sqlite3.Error:
        pass


def parse_workbuddy(path):
    sid = os.path.splitext(os.path.basename(path))[0]
    cwd, title, msgs = "", "", []
    for d in iter_jsonl(path):
        t = d.get("type")
        cwd = cwd or d.get("cwd", "")
        if t == "ai-title" and d.get("aiTitle"):
            title = d["aiTitle"]
        if t != "message" or d.get("role") not in ("user", "assistant"):
            continue
        if d["role"] == "user":
            text = clean_text(texts_from_content(d.get("content"), ("input_text", "text")))
        else:
            text = texts_from_content(d.get("content"), ("output_text", "text")).strip()
        if text:
            msgs.append({"role": d["role"], "text": text, "ts": to_ms(d.get("timestamp"))})
    t2 = _wb_titles.get(sid)
    if t2 and t2 != "开始新会话":
        title = t2
    return {"agent": "workbuddy", "id": sid, "cwd": cwd, "title": title, "messages": msgs}


SOURCES = [
    ("claude", lambda: glob.glob(os.path.join(CLAUDE_DIR, "*", "*.jsonl")), parse_claude),
    ("codex", codex_files, parse_codex),
    ("workbuddy", lambda: glob.glob(os.path.join(WB_DIR, "*", "*.jsonl")), parse_workbuddy),
]


# ---------------------------------------------------------------- Antigravity (Google)
# 对话本体格式不公开（.pb 加密，新版是 .db）；但它自己的搜索索引
# conversation_summaries.db 里存了用户/助手的明文和每一步的字节位置，用它还原对话。


def antigravity_dbs():
    return glob.glob(os.path.join(HOME, ".gemini", "antigravity*", "conversation_summaries.db"))


def _ag_ms(s):
    if not s:
        return 0
    m = re.match(r"(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d)(\.\d+)?(.*)", str(s))
    if not m:
        return 0
    frac = (m.group(2) or ".0")[:7]
    try:
        return int(dt.datetime.fromisoformat(m.group(1).replace(" ", "T") + frac + (m.group(3) or "+00:00"))
                   .timestamp() * 1000)
    except ValueError:
        return 0


def _ag_cwd(uris):
    try:
        lst = json.loads(uris or "[]")
    except ValueError:
        return ""
    for u in lst:
        if isinstance(u, str) and u.startswith("file:///"):
            p = unquote(u[len("file:///"):]).replace("/", "\\")
            return p[0].upper() + p[1:] if len(p) > 1 and p[1] == ":" else p
    return ""


def _ag_steps(body, offs):
    if not body or not offs:
        return []
    try:
        offs = json.loads(offs)
    except ValueError:
        return []
    b, out = body.encode("utf-8"), []
    for i, (step, o) in enumerate(offs):
        e = offs[i + 1][1] if i + 1 < len(offs) else len(b)
        out.append((step, b[o:e].decode("utf-8", "replace").strip()))
    return out


def load_antigravity(dbp):
    out = {}
    try:
        db = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=2)
        meta = {r[0]: r[1:] for r in db.execute(
            "select conversation_id, title, workspace_uris, last_modified_time, last_user_input_time, "
            "nesting_depth, killed from conversation_summaries")}
        chunks = {}
        for cid, ci, uo, ao, title, ub, ab in db.execute(
                "select c0, c1, c8, c9, c10, c13, c14 from conversations_fts_content order by c0, c1"):
            chunks.setdefault(cid, []).append((ci, uo, ao, title, ub, ab))
        db.close()
    except sqlite3.Error as e:
        print(f"[Antigravity] 读不了 {dbp}: {e}")
        return {}
    for cid, rows in chunks.items():
        m = meta.get(cid, ("", "", "", "", 0, 0))
        if m[4]:  # 子任务（嵌套对话）不单独显示
            continue
        title, steps = m[0], []
        for ci, uo, ao, t, ub, ab in rows:
            if ci is not None and int(ci) < 0:
                title = title or t
                continue
            steps += [(st, "user", x) for st, x in _ag_steps(ub, uo)]
            steps += [(st, "assistant", x) for st, x in _ag_steps(ab, ao)]
        steps.sort(key=lambda x: x[0])
        end = _ag_ms(m[2]) or _ag_ms(m[3])
        msgs, last = [], None
        for st, role, text in steps:
            if not text:
                continue
            if last == (st, role):  # 同一步太长时会被索引切成几段
                msgs[-1]["text"] += text
                continue
            last = (st, role)
            if msgs and msgs[-1]["role"] == role == "assistant":
                msgs[-1]["text"] += "\n\n" + text  # 同一轮的多段回复合成一条
                continue
            msgs.append({"role": role, "text": text, "ts": end})
        if msgs:
            out[cid] = {"agent": "antigravity", "id": cid, "cwd": _ag_cwd(m[1]), "title": title or "",
                        "messages": msgs, "path": dbp}
    return out


# ---------------------------------------------------------------- index with mtime cache
class Index:
    def __init__(self):
        self.loaded = False
        self.lock = threading.Lock()
        self.cache = {}  # path -> (mtime, size, session)
        self.sessions = {}  # (agent, id) -> session

    def refresh(self):
        with self.lock:
            load_codex_titles()
            load_wb_titles()
            hidden = session_delete.hidden_keys()
            seen, sessions = set(), {}
            for agent, lister, parser in SOURCES:
                for path in lister():
                    try:
                        st = os.stat(path)
                    except OSError:
                        continue
                    seen.add(path)
                    c = self.cache.get(path)
                    if not c or c[0] != st.st_mtime or c[1] != st.st_size:
                        try:
                            s = parser(path)
                        except Exception as e:  # 单个文件坏了不影响整体
                            print(f"[跳过] {path}: {e}")
                            continue
                        s["path"] = path
                        c = (st.st_mtime, st.st_size, s)
                        self.cache[path] = c
                    s = c[2]
                    if agent == "codex":  # 标题可能后来才写入索引
                        s["title"] = _codex_titles.get(s["id"], s["title"])
                    if not s["title"] and s["messages"]:
                        first = next((m["text"] for m in s["messages"] if m["role"] == "user"), "")
                        s["title"] = first.splitlines()[-1][:40] if first else ""
                    if agent == "codex" and "archived_sessions" in path and not s["title"].startswith("[已归档]"):
                        s["title"] = "[已归档] " + s["title"]
                    if (agent == "workbuddy" and s["id"] in _wb_deleted) or (agent, s["id"]) in hidden:
                        continue
                    if s["messages"] and s["cwd"]:
                        sessions[(agent, s["id"])] = s
            for dbp in antigravity_dbs():
                for sid, ag in load_antigravity(dbp).items():
                    if ("antigravity", sid) in hidden:
                        continue
                    if not ag["title"]:
                        first = next((m["text"] for m in ag["messages"] if m["role"] == "user"), "")
                        ag["title"] = first.splitlines()[0][:40] if first else ""
                    sessions[("antigravity", sid)] = ag
            for p in list(self.cache):
                if p not in seen:
                    del self.cache[p]
            self.sessions = sessions
            self.loaded = True

    def workspaces(self):
        ws = {}
        for s in self.sessions.values():
            key = norm_ws(s["cwd"]) or NO_WS_KEY
            w = ws.setdefault(key, {"key": key, "path": s["cwd"] or tr("未选择工作区的会话", "Sessions without a workspace"),
                                    "nocwd": not s["cwd"], "sessions": [], "agents": {}})
            first_user = next((m["text"] for m in s["messages"] if m["role"] == "user"), "")
            start = s["messages"][0]["ts"]
            end = s["messages"][-1]["ts"]
            w["sessions"].append({
                "agent": s["agent"], "id": s["id"],
                "title": s["title"] or first_user[:40] or "(无标题)",
                "preview": first_user[:120], "count": len(s["messages"]),
                "start": start, "end": end,
            })
            w["agents"][s["agent"]] = w["agents"].get(s["agent"], 0) + 1
        out = []
        for w in ws.values():
            w["sessions"].sort(key=lambda x: x["end"], reverse=True)
            w["last"] = w["sessions"][0]["end"]
            out.append(w)
        out.sort(key=lambda w: w["last"], reverse=True)
        return out

    def get(self, agent, sid):
        return self.sessions.get((agent, sid))


INDEX = Index()


# ---------------------------------------------------------------- export / handoff
def fmt_time(ms):
    return dt.datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M") if ms else ""


def safe_name(s, n=40):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", s).strip()
    return (s[:n].strip() or "untitled")


def session_markdown(s):
    name = AGENT_NAMES[s["agent"]]
    lines = [
        f"# [{name}] {s['title'] or tr('(无标题)', '(untitled)')}",
        "",
        tr(f"- 来源智能体：{name}", f"- Agent: {name}"),
        tr(f"- 会话 ID：{s['id']}", f"- Session ID: {s['id']}"),
        tr(f"- 工作区：{s['cwd']}", f"- Workspace: {s['cwd']}"),
        tr("- 时间：", "- Time: ") + f"{fmt_time(s['messages'][0]['ts'])} ~ {fmt_time(s['messages'][-1]['ts'])}",
        "",
        tr("> 本文件由 Agent Chat Hub 自动导出，只包含用户与智能体的对话正文（不含工具调用细节）。",
           "> Exported by Agent Chat Hub. Contains only the user/assistant messages (no tool-call details)."),
        "",
    ]
    for m in s["messages"]:
        who = tr("用户", "User") if m["role"] == "user" else name
        lines += [f"## {who} · {fmt_time(m['ts'])}", "", m["text"], ""]
    return "\n".join(lines)


def export_session(s):
    folder = os.path.join(s["cwd"], HISTORY_DIRNAME)
    if not os.path.isdir(s["cwd"]):
        raise FileNotFoundError(tr(f"工作区文件夹不存在：{s['cwd']}", f"Workspace folder not found: {s['cwd']}"))
    os.makedirs(folder, exist_ok=True)
    day = dt.datetime.fromtimestamp(s["messages"][0]["ts"] / 1000).strftime("%Y%m%d-%H%M")
    fname = f"{day}_{s['agent']}_{safe_name(s['title'])}_{s['id'][:8]}.md"
    path = os.path.join(folder, fname)
    with open(path, "w", encoding="utf-8") as f:
        f.write(session_markdown(s))
    write_history_index(s["cwd"])
    return path, f"{HISTORY_DIRNAME}/{fname}"


def write_history_index(cwd):
    folder = os.path.join(cwd, HISTORY_DIRNAME)
    files = sorted((f for f in os.listdir(folder) if f.endswith(".md") and f != "INDEX.md"), reverse=True)
    lines = ["# 共享聊天记录索引", "",
             "这里是 Claude / Codex / WorkBuddy 在本工作区的对话导出，最新的在最上面。", ""]
    lines += [f"- [{f}]({f})" for f in files]
    with open(os.path.join(folder, "INDEX.md"), "w", encoding="utf-8") as fp:
        fp.write("\n".join(lines) + "\n")


def handoff_prompt(s, rel, target):
    src = AGENT_NAMES[s["agent"]]
    if ui_lang() == "en":
        return (f"I previously worked on \"{s['title'] or 'Untitled'}\" in this workspace with {src}. "
                f"The full conversation is exported to `{rel}` (relative to this workspace). "
                f"Please read it to get the context and progress, briefly summarize the current state, then help me continue.")
    return (f"我之前在 {src} 里处理过这个工作区的任务「{s['title'] or '未命名'}」。"
            f"完整对话记录已导出到 `{rel}`（相对当前工作区）。"
            f"请先阅读这个文件了解上下文和进度，然后简要说明你理解到的当前状态，再接着帮我继续。")


# ---------------------------------------------------------------- smart sync
def live_session(agent, sid):
    """这条会话现在的样子。Antigravity 的搜索索引更新有延迟，所以它开着时直接问它自己。"""
    s = INDEX.get(agent, sid)
    if agent != "antigravity":
        return s
    try:
        r = native_sync.ag_messages(sid)
    except RuntimeError:
        return s
    return {**(s or {"agent": agent, "id": sid, "cwd": "", "title": ""}), "messages": r[0], "steps": r[1]} if r else None


def smart_sync(s, target):
    """一段对话在每个智能体里只对应一条会话（见 links.py）。同步＝把对方缺的消息补进对方那条会话；对方还没有才新建。"""
    with links.LOCK:
        INDEX.refresh()
        links.migrate(INDEX.get)
        s = live_session(s["agent"], s["id"]) or s
        if target == s["agent"]:
            raise ValueError(tr("不能同步给自己", "Cannot sync a session to its own agent"))
        if target == "antigravity":
            native_sync.ag_connection()  # 没运行就先提示
        link = links.find(s["agent"], s["id"])
        if link:
            link = json.loads(json.dumps(link))  # 改副本，全部成功才保存
            links.absorb(link, s["agent"], s["messages"])
        else:
            link = links.create(s)
        mine = set(link["members"][s["agent"]]["has"])
        out = {"target": target, "cwd": s["cwd"], "running": native_sync.running(target)}
        m = link["members"].get(target)
        t = live_session(target, m["id"]) if m else None
        if t:
            links.absorb(link, target, t["messages"])
        if t and native_sync.appendable(target, t):
            todo = links.missing(link, target)
            out["reverse"] = len(set(link["members"][target]["has"]) - mine)  # 对方有、这边没有的
            if not todo:
                links.save(link)
                return {**out, "status": "up_to_date"}
            msgs = [link["log"][i] for i in todo]
            has = link["members"][target]["has"] + todo
            if target == "antigravity":
                native_sync.ag_append(t["id"], msgs)
                links.add_member(link, target, t["id"], native_sync.ag_messages(t["id"])[0], has)
            else:
                path = t["path"]
                if os.path.getmtime(path) != m.get("mtime") and time.time() - os.path.getmtime(path) < 10:
                    raise RuntimeError(tr("对方正在这段对话里回复，等它停下来再同步", "The other agent is still replying in this conversation. Sync after it finishes."))
                native_sync.append_to(target, t, msgs)
                INDEX.refresh()
                t = INDEX.get(target, t["id"])
                links.add_member(link, target, t["id"], t["messages"], has)
                link["members"][target]["mtime"] = os.path.getmtime(t["path"])
            links.save(link)
            native_sync.update_entry(link["members"][target]["id"], appended_at=native_sync.now_ms())
            INDEX.refresh()
            return {**out, "status": "appended", "appended": len(msgs)}
        r = native_sync.sync({**s, "messages": link["log"]}, target)
        INDEX.refresh()
        sid = r["target_session_id"]
        links.add_member(link, target, sid, live_session(target, sid)["messages"])
        links.save(link)
        native_sync.update_entry(r["target_id"], synced_msgs=len(link["log"]), target_msgs=link["members"][target]["seen"])
        return {**out, "status": "created", "target_id": r["target_id"], "reverse": 0}


# ---------------------------------------------------------------- delete
def live_copies(agent, sid):
    """这段对话同步到其他智能体、且仍然存在的副本。"""
    out, seen = [], set()
    for e in native_sync.history():
        if e.get("undone") or e.get("target_deleted") or e["source"]["agent"] != agent or e["source"]["id"] != sid:
            continue
        key = (e["target"], e.get("target_session_id") or e["target_id"])
        if key in seen:
            continue
        t = INDEX.get(*key)
        if t:
            seen.add(key)
            out.append({"agent": key[0], "id": key[1], "title": t["title"]})
    return out


def delete_with_copies(agent, sid, copies=False):
    INDEX.refresh()
    s = INDEX.get(agent, sid)
    if not s:
        raise ValueError(tr("会话不存在或已删除", "Session not found or deleted"))
    targets = [s] + ([INDEX.get(c["agent"], c["id"]) for c in live_copies(agent, sid)] if copies else [])
    done = [session_delete.delete(t) for t in targets if t]
    INDEX.refresh()
    return {"deleted": done}


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/":
            with open(PAGE_PATH, encoding="utf-8") as f:  # 每次现读，改了页面刷新即可
                page = f.read()
            # 把外观设置直接写进页面，打开时不会先闪一下默认样式（< 转义防止注入）
            sets = json.dumps(load_settings(), ensure_ascii=False).replace("<", "\\u003c")
            body = page.replace("<!--HUB_SETTINGS-->", f"<script>window.HUB_SETTINGS={sets}</script>", 1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/api/ping":
            self.send_json({"app": "agent_chat_hub"})
        elif u.path == "/api/show":
            if ON_SHOW:
                ON_SHOW()
            self.send_json({"ok": True})
        elif u.path == "/api/workspaces":
            if q.get("refresh") or not INDEX.loaded:
                INDEX.refresh()
            self.send_json(INDEX.workspaces())
        elif u.path == "/api/deleted":
            self.send_json(session_delete.recent())
        elif u.path == "/api/sync_history":
            self.send_json(native_sync.history()[::-1])
        elif u.path == "/api/session":
            s = INDEX.get(q.get("agent"), q.get("id"))
            self.send_json(s if s else {"error": "not found"}, 200 if s else 404)
        else:
            self.send_error(404)

    def do_POST(self):
        u = urlparse(self.path)
        # 只接受本页面发起的请求，防止其他网站跨站调用
        if self.headers.get("X-Hub") != "1":
            return self.send_error(403)
        n = int(self.headers.get("Content-Length") or 0)
        try:
            data = json.loads(self.rfile.read(n) or b"{}")
        except json.JSONDecodeError:
            return self.send_json({"error": "bad json"}, 400)
        try:
            if u.path == "/api/settings":
                return self.send_json(save_settings(data))
            if u.path == "/api/native_sync":
                s = INDEX.get(data.get("agent"), data.get("id"))
                if not s:
                    return self.send_json({"error": tr("会话不存在", "Session not found")}, 404)
                return self.send_json(smart_sync(s, data.get("target")))
            if u.path == "/api/delete":
                return self.send_json(delete_with_copies(data.get("agent"), data.get("id"), bool(data.get("copies"))))
            if u.path == "/api/restore":
                r = session_delete.restore(data.get("del_id"))
                INDEX.refresh()
                return self.send_json(r)
            if u.path == "/api/copies":
                return self.send_json(live_copies(data.get("agent"), data.get("id")))
            if u.path == "/api/undo":
                e = next((x for x in native_sync.history() if x.get("target_id") == data.get("target_id")), None)
                r = native_sync.undo(data.get("target_id"))
                links.drop(e["target"], e.get("target_session_id") or e["target_id"])
                return self.send_json(r)
            if u.path == "/api/link":
                links.migrate(INDEX.get)
                return self.send_json(links.status(data.get("agent"), data.get("id"), live_session))
            if u.path == "/api/handoff":
                s = INDEX.get(data.get("agent"), data.get("id"))
                if not s:
                    return self.send_json({"error": tr("会话不存在", "Session not found")}, 404)
                path, rel = export_session(s)
                self.send_json({"file": path, "rel": rel,
                                "prompt": handoff_prompt(s, rel, data.get("target"))})
            elif u.path == "/api/export_all":
                key = data.get("workspace")
                ss = [s for s in INDEX.sessions.values() if (norm_ws(s["cwd"]) or NO_WS_KEY) == key]
                files = [export_session(s)[0] for s in ss]
                self.send_json({"count": len(files),
                                "folder": os.path.join(ss[0]["cwd"], HISTORY_DIRNAME) if ss else ""})
            else:
                self.send_error(404)
        except Exception as e:  # 把错误原样告诉页面
            self.send_json({"error": f"{type(e).__name__}: {e}"}, 500)


SETTINGS_PATH = os.path.join(native_sync.HUB_DIR, "settings.json")
SETTINGS_KEYS = {"theme": str, "font": str, "fs": (int, float), "lh": str, "width": str, "zoom": (int, float), "lang": str}


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if k in SETTINGS_KEYS and isinstance(v, SETTINGS_KEYS[k])}
    except (OSError, ValueError):
        return {}


def save_settings(d):
    clean = {k: v for k, v in (d or {}).items() if k in SETTINGS_KEYS and isinstance(v, SETTINGS_KEYS[k])
             and (not isinstance(v, str) or len(v) <= 20)}
    os.makedirs(native_sync.HUB_DIR, exist_ok=True)
    with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
        json.dump(clean, f, ensure_ascii=False)
    return clean


PAGE_PATH = os.path.join(getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__))), "hub_page.html")


ON_SHOW = None  # 桌面版设置：另一个实例请求显示窗口时调用


def start_server(port=8765):
    """启动后台服务（在后台线程里运行），返回 server 对象。"""
    def pending_worker():  # Claude 桌面端退出后，执行等待中的删除
        while True:
            try:
                if session_delete.apply_pending():
                    INDEX.refresh()
            except Exception as e:
                print("[等待删除] 执行失败：", e)
            time.sleep(20)

    threading.Thread(target=pending_worker, daemon=True).start()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def main():
    ap = argparse.ArgumentParser(description="Agent Chat Hub")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args()
    print("正在读取 Claude / Codex / WorkBuddy 的聊天记录…")
    INDEX.refresh()
    print(f"共 {len(INDEX.sessions)} 个会话，{len(INDEX.workspaces())} 个工作区")
    start_server(a.port)
    url = f"http://127.0.0.1:{a.port}/"
    print(f"已启动：{url}   （按 Ctrl+C 退出）")
    if not a.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
