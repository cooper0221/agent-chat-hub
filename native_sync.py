"""
把一段对话写成目标智能体「原生」的会话，让它出现在目标应用同一工作区的会话列表里，点开即可继续对话。

支持目标：codex / workbuddy / claude（Claude 桌面端 Code 标签页）。
安全措施：
  * 只新增会话，绝不修改或删除已有会话；
  * 写数据库前先用 SQLite 备份接口整库备份到 ~/.agent-chat-hub/backups/；
  * 每次同步都记录到 ~/.agent-chat-hub/sync-log.jsonl，可一键撤销（删掉新增的文件和数据库行）。
目标应用正在运行时，通常要重启（或刷新）它才能看到新会话。
"""
import datetime as dt
import glob
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

HOME = os.path.expanduser("~")
HUB_DIR = os.path.join(HOME, ".agent-chat-hub")
LOG_PATH = os.path.join(HUB_DIR, "sync-log.jsonl")
BACKUP_DIR = os.path.join(HUB_DIR, "backups")

CODEX_HOME = os.path.join(HOME, ".codex")
CODEX_DB = os.path.join(CODEX_HOME, "state_5.sqlite")
WB_HOME = os.path.join(HOME, ".workbuddy")
WB_DB = os.path.join(WB_HOME, "workbuddy.db")
CLAUDE_PROJECTS = os.path.join(HOME, ".claude", "projects")
CLAUDE_APP_SESSIONS = os.path.join(HOME, "AppData", "Roaming", "Claude", "claude-code-sessions")

AGENT_NAMES = {"claude": "Claude", "codex": "Codex", "workbuddy": "WorkBuddy", "antigravity": "Antigravity"}
PROCESS_NAMES = {"codex": ["codex.exe"], "workbuddy": ["workbuddy-app.exe"], "claude": ["claude.exe"],
                 "antigravity": ["antigravity.exe"]}


# ---------------------------------------------------------------- language
def ui_lang():
    """界面语言：设置里选的；没选过就跟随系统（中文系统 → zh，其他 → en）。"""
    try:
        with open(os.path.join(HUB_DIR, "settings.json"), encoding="utf-8") as f:
            v = json.load(f).get("lang")
        if v in ("zh", "en"):
            return v
    except (OSError, ValueError, AttributeError):
        pass
    try:
        import ctypes
        return "zh" if ctypes.windll.kernel32.GetUserDefaultUILanguage() & 0x3FF == 0x04 else "en"
    except Exception:
        import locale
        return "zh" if (locale.getlocale()[0] or "").lower().startswith(("zh", "chinese")) else "en"


def tr(zh, en):
    return en if ui_lang() == "en" else zh


# ---------------------------------------------------------------- common helpers
def uuid7(ms=None):
    ms = int(ms if ms is not None else time.time() * 1000)
    rnd = random.getrandbits(74)
    v = (ms & ((1 << 48) - 1)) << 80 | 0x7 << 76 | ((rnd >> 62) & 0xFFF) << 64 | 0b10 << 62 | (rnd & ((1 << 62) - 1))
    return str(uuid.UUID(int=v))


def now_ms():
    return int(time.time() * 1000)


def iso(ms):
    return dt.datetime.fromtimestamp(ms / 1000, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + f"{ms % 1000:03d}Z"


def plain_path(p):
    """去掉 \\\\?\\ 前缀，统一反斜杠。"""
    p = (p or "").replace("/", "\\")
    if p.startswith("\\\\?\\"):
        p = p[4:]
    return p.rstrip("\\")


def same_path(a, b):
    return plain_path(a).lower() == plain_path(b).lower()


def canonical_cwd(cwd):
    """用磁盘上真实存在的大小写形式（盘符大写）。"""
    p = plain_path(cwd)
    if len(p) > 1 and p[1] == ":":
        p = p[0].upper() + p[1:]
    return p


def running(agent):
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, errors="replace",
                             timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.lower()
    except Exception:
        return False
    return any(f'"{n}"' in out for n in PROCESS_NAMES[agent])


def backup_db(path, tag):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    dst = os.path.join(BACKUP_DIR, f"{dt.datetime.now():%Y%m%d-%H%M%S}_{tag}_{os.path.basename(path)}")
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    out = sqlite3.connect(dst)
    src.backup(out)
    out.close()
    src.close()
    # 只保留最近 20 份
    olds = sorted(glob.glob(os.path.join(BACKUP_DIR, f"*_{tag}_*")))
    for f in olds[:-20]:
        try:
            os.remove(f)
        except OSError:
            pass
    return dst


def write_jsonl(path, records):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "x", encoding="utf-8", newline="\n") as f:  # "x"：绝不覆盖已有文件
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


def merge_turns(messages, lead="（以下是之前的对话）"):
    """把消息整理成 [(user_text, [assistant_texts], user_ts, end_ts)]，保证以用户消息开头。"""
    turns = []
    for m in messages:
        if m["role"] == "user":
            if turns and not turns[-1][1]:  # 连续两条用户消息：合并
                u, a, ts, _ = turns[-1]
                turns[-1] = (u + "\n\n" + m["text"], a, ts, m["ts"])
            else:
                turns.append((m["text"], [], m["ts"], m["ts"]))
        else:
            if not turns:
                turns.append((lead, [], m["ts"], m["ts"]))
            u, a, ts, _ = turns[-1]
            turns[-1] = (u, a + [m["text"]], ts, m["ts"])
    return turns


def synced_title(session):
    name = AGENT_NAMES[session["agent"]]
    # 来回同步时不要一层层叠加「[来自X] [来自Y]」
    title = re.sub(r"^(\[(来自|from )[^\]]*\]\s*)+", "", session["title"] or "") or tr("未命名", "Untitled")
    return (tr(f"[来自{name}] ", f"[from {name}] ") + title)[:120]


# ---------------------------------------------------------------- Codex
def codex_template():
    """找一个最近的 Codex Desktop 会话作模板（复用它的系统指令、工具定义等开场记录）。"""
    db = sqlite3.connect(f"file:{CODEX_DB}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    rows = db.execute("select * from threads where originator='Codex Desktop' and archived=0 "
                      "and source='vscode' order by updated_at desc limit 30").fetchall()
    db.close()
    for r in rows:
        p = plain_path(r["rollout_path"])
        if os.path.exists(p) and os.path.getsize(p) < 3_000_000:
            return dict(r), p
    raise RuntimeError(tr("找不到可作模板的 Codex Desktop 会话，请先在 Codex 里随便聊一句",
                          "No Codex Desktop session found to use as a template. Send any message in Codex first."))


def codex_header(tpl_path):
    """取模板 rollout 第一轮里真正的用户消息之前的记录（session_meta、系统指令、环境、设置）。"""
    header = []
    for line in open(tpl_path, encoding="utf-8"):
        d = json.loads(line)
        p = d.get("payload") or {}
        if d["type"] == "response_item" and p.get("type") == "message" and p.get("role") == "user":
            txt = "".join(c.get("text", "") for c in p.get("content", []))
            if not txt.lstrip().startswith("<"):  # environment_context 之类的上下文保留
                break
        if d["type"] == "event_msg" and p.get("type") == "item_completed":
            break
        header.append(d)
    if not header or header[0]["type"] != "session_meta":
        raise RuntimeError(tr("Codex 模板格式不认识", "Unrecognized Codex session format"))
    return header


def codex_turn_records(tid, turns, start_ordinal, start_ms, turn_ids=None, first_has_header=False):
    """把若干轮对话转成 Codex rollout 记录。first_has_header=True 时第一轮的 task_started 已在开场记录里。"""
    recs = []
    turn_ids = turn_ids or [uuid7(t[2] or None) for t in turns]

    def add(rec_type, payload, ms):
        recs.append({"timestamp": iso(ms), "ordinal": start_ordinal + len(recs), "type": rec_type, "payload": payload})

    for i, (utext, atexts, ts, end_ts) in enumerate(turns):
        turn = turn_ids[i]
        ts = ts or start_ms
        end_ts = end_ts or ts
        if i > 0 or not first_has_header:
            add("event_msg", {"type": "task_started", "turn_id": turn, "root_turn_id": turn,
                              "started_at": ts // 1000, "collaboration_mode_kind": "default"}, ts)
        uid = uuid7(ts)
        add("response_item", {"type": "message", "id": f"msg_{uid}", "role": "user",
                              "content": [{"type": "input_text", "text": utext}]}, ts)
        add("event_msg", {"type": "item_completed", "thread_id": tid, "turn_id": turn,
                          "item": {"type": "UserMessage", "id": uid, "client_id": str(uuid.uuid4()),
                                   "content": [{"type": "text", "text": utext, "text_elements": []}]},
                          "started_at_ms": ts, "completed_at_ms": ts}, ts)
        for j, a in enumerate(atexts):
            mid = f"msg_hub{uuid.uuid4().hex}"
            phase = "final_answer" if j == len(atexts) - 1 else "commentary"
            add("event_msg", {"type": "item_completed", "thread_id": tid, "turn_id": turn,
                              "item": {"type": "AgentMessage", "id": mid, "content": [{"type": "Text", "text": a}],
                                       "phase": phase}, "started_at_ms": end_ts, "completed_at_ms": end_ts}, end_ts)
            add("response_item", {"type": "message", "status": "completed", "id": mid, "role": "assistant",
                                  "content": [{"type": "output_text", "text": a, "annotations": [], "logprobs": []}],
                                  "phase": phase}, end_ts)
        add("event_msg", {"type": "task_complete", "turn_id": turn, "root_turn_id": turn,
                          "last_agent_message": atexts[-1] if atexts else None,
                          "started_at": ts // 1000, "completed_at": end_ts // 1000,
                          "duration_ms": max(0, end_ts - ts)}, end_ts)
    return recs


def inject_codex(session, cwd):
    tpl_row, tpl_path = codex_template()
    old_id = tpl_row["id"]
    old_cwd = plain_path(tpl_row["cwd"])
    header = codex_header(tpl_path)
    first_turn_old = header[1]["payload"].get("turn_id") if len(header) > 1 else None

    tid = uuid7()
    turns = merge_turns(session["messages"])
    turn_ids = [uuid7(t[2] or None) for t in turns]
    start_ms = now_ms()

    def sub(obj):
        s = json.dumps(obj, ensure_ascii=False)
        for a, b in ((old_id, tid), (first_turn_old, turn_ids[0])):
            if a:
                s = s.replace(a, b)
        # cwd 在 JSON 里是转义后的形式
        s = s.replace(json.dumps(old_cwd, ensure_ascii=False)[1:-1], json.dumps(cwd, ensure_ascii=False)[1:-1])
        return json.loads(s)

    recs = [sub(d) for d in header]
    recs[0]["payload"]["timestamp"] = iso(start_ms)
    ordinal = 0

    # 重新编号 header 的 ordinal 与时间戳
    for k, r in enumerate(recs):
        r["timestamp"] = iso(start_ms)
        r["ordinal"] = k
    recs += codex_turn_records(tid, turns, len(recs), start_ms, turn_ids, first_has_header=True)

    local = dt.datetime.fromtimestamp(start_ms / 1000)
    rollout = os.path.join(CODEX_HOME, "sessions", f"{local:%Y}", f"{local:%m}", f"{local:%d}",
                           f"rollout-{local:%Y-%m-%dT%H-%M-%S}-{tid}.jsonl")
    write_jsonl(rollout, recs)

    title = synced_title(session)
    first_user = turns[0][0][:500]
    end = now_ms()
    row = dict(tpl_row)
    row.update({
        "id": tid, "rollout_path": "\\\\?\\" + rollout, "cwd": "\\\\?\\" + cwd,
        "created_at": start_ms // 1000, "updated_at": end // 1000,
        "created_at_ms": start_ms, "updated_at_ms": end, "recency_at": end // 1000, "recency_at_ms": end,
        "title": first_user, "first_user_message": first_user, "preview": first_user, "name": title,
        "tokens_used": 0, "has_user_event": 0, "archived": 0, "archived_at": None, "is_pinned": 0,
        "git_sha": None, "git_branch": None, "git_origin_url": None,
        "thread_section_id": None, "section_position": None, "section_entered_at_ms": None,
        "attached_thread_parent_id": None, "agent_nickname": None, "agent_role": None, "agent_path": None,
        "thread_source": "user",
    })
    # 记在当前登录的账号名下（换了 Codex 账号后，同步过去的会话属于新账号，而不是模板会话的旧账号）
    row["creator_account_id"], row["creator_user_id"] = codex_current_account()
    backup = backup_db(CODEX_DB, "codex")
    db = sqlite3.connect(CODEX_DB, timeout=15)
    added_project = None
    try:
        with db:
            cols = [c[1] for c in db.execute("pragma table_info(threads)")]
            row = {k: v for k, v in row.items() if k in cols}
            # 工作区登记为 Codex 侧边栏里的项目（若还没有）
            roots = db.execute("select project_id, path from project_roots").fetchall()
            pid = next((p for p, path in roots if same_path(path, cwd)), None)
            if pid is None:
                pid = uuid7()
                pos = (db.execute("select coalesce(max(position),0)+1 from projects").fetchone()[0])
                db.execute("insert into projects(id,name,metadata,position,created_at_ms,updated_at_ms) values(?,?,?,?,?,?)",
                           (pid, os.path.basename(cwd), "{}", pos, end, end))
                db.execute("insert into project_roots(project_id,position,path) values(?,?,?)", (pid, 0, cwd))
                added_project = pid
            if "project_id" in cols and tpl_row.get("project_id") is not None:
                row["project_id"] = pid  # 只有模板本身就用 project_id 时才设置
            db.execute(f"insert into threads({','.join(row)}) values({','.join('?' * len(row))})", list(row.values()))
    finally:
        db.close()
    with open(os.path.join(CODEX_HOME, "session_index.jsonl"), "a", encoding="utf-8") as f:
        f.write(json.dumps({"id": tid, "thread_name": title,
                            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")},
                           ensure_ascii=False) + "\n")
    return {"target_id": tid, "target_session_id": tid, "files": [rollout], "backup": backup,
            "db": [{"path": CODEX_DB, "table": "threads", "key": "id", "value": tid}]
                  + ([{"path": CODEX_DB, "table": "project_roots", "key": "project_id", "value": added_project},
                      {"path": CODEX_DB, "table": "projects", "key": "id", "value": added_project}] if added_project else [])}


# ---------------------------------------------------------------- WorkBuddy
def wb_dir_name(cwd):
    p = cwd[0].lower() + cwd[1:] if len(cwd) > 1 and cwd[1] == ":" else cwd
    return re.sub(r"[\\/]+", "-", p.replace(":", ""))


def wb_message_records(sid, wb_cwd, turns, start, model=None):
    recs = []
    for utext, atexts, ts, end_ts in turns:
        ts = ts or start
        end_ts = end_ts or ts
        req = uuid.uuid4().hex
        uid = uuid7(ts)
        recs.append({"id": uid, "timestamp": ts, "type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": f"<user_query>{utext}</user_query>"}],
                     "providerData": {"startsNewUserRequest": True, "agent": "cli", "conversationRequestId": req},
                     "sessionId": sid, "cwd": wb_cwd})
        parent = uid
        for a in atexts:
            aid = uuid7(end_ts)
            pd = {"conversationRequestId": req, "agent": "cli"}
            if model:
                pd["model"] = model
            recs.append({"id": aid, "parentId": parent, "timestamp": end_ts, "type": "message", "role": "assistant",
                         "providerData": pd, "status": "completed",
                         "content": [{"providerData": {"annotations": []}, "type": "output_text", "text": a}],
                         "sessionId": sid, "cwd": wb_cwd})
            parent = aid
    return recs


def wb_current_user():
    """WorkBuddy 当前登录的用户 ID（只读 identity.userId，不碰加密的 token）。"""
    best = None
    for f in glob.glob(os.path.join(WB_HOME, "auth", "*.observation.json")):
        try:
            o = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        uid = (o.get("identity") or {}).get("userId")
        if uid:
            key = (bool(o.get("active")), o.get("updatedAt") or 0)
            if not best or key > best[0]:
                best = (key, uid)
    return best[1] if best else None


def inject_workbuddy(session, cwd):
    sid = str(uuid.uuid4())
    turns = merge_turns(session["messages"])
    wb_cwd = cwd[0].lower() + cwd[1:]  # WorkBuddy 记录里盘符是小写
    start = now_ms()
    model = "default"
    recs = [{"type": "session-meta", "id": uuid7(start), "sessionId": sid, "timestamp": start,
             "meta": {"codebuddy.ai/hostKind": "unopted"}}]
    recs += wb_message_records(sid, wb_cwd, turns, start)
    title = synced_title(session)
    recs.append({"id": str(uuid.uuid4()), "timestamp": now_ms(), "type": "ai-title", "aiTitle": title,
                 "sessionId": sid, "cwd": wb_cwd})
    path = os.path.join(WB_HOME, "projects", wb_dir_name(cwd), f"{sid}.jsonl")

    backup = backup_db(WB_DB, "workbuddy")
    db = sqlite3.connect(WB_DB, timeout=15)
    db.row_factory = sqlite3.Row
    added_space = None
    try:
        with db:
            uid = wb_current_user()
            tpl = (uid and db.execute("select * from sessions where deleted_at is null and is_playground=0 and user_id=? "
                                      "order by updated_at desc limit 1", (uid,)).fetchone()) \
                or db.execute("select * from sessions where deleted_at is null and is_playground=0 "
                              "order by updated_at desc limit 1").fetchone()
            if not tpl:
                raise RuntimeError(tr("找不到可作模板的 WorkBuddy 会话，请先在 WorkBuddy 里随便聊一句",
                                      "No WorkBuddy session found to use as a template. Send any message in WorkBuddy first."))
            # 找到该文件夹对应的「空间」，没有就照 WorkBuddy 的格式建一个
            space_id = None
            for sp in db.execute("select * from spaces where deleted_at=-1 or deleted_at is null"):
                if uid and sp["user_id"] and sp["user_id"] != uid:
                    continue  # 别的账号的空间
                if any(same_path(sp[k], cwd) for k in ("primary_folder_path", "create_folder_path") if sp[k]):
                    space_id = sp["id"]
                    break
            if not space_id:
                for sf in db.execute("select f.space_id, f.path, s.user_id from space_folders f "
                                     "left join spaces s on s.id=f.space_id"):
                    if same_path(sf["path"], cwd) and not (uid and sf["user_id"] and sf["user_id"] != uid):
                        space_id = sf["space_id"]
                        break
            end = now_ms()
            if not space_id:
                sp_tpl = db.execute("select * from spaces where source_kind='seed' order by updated_at desc limit 1").fetchone() \
                    or db.execute("select * from spaces order by updated_at desc limit 1").fetchone()
                if sp_tpl:
                    sp = dict(sp_tpl)
                    space_id = str(uuid.uuid4())
                    sp.update({"id": space_id, "name": os.path.basename(cwd), "primary_folder_path": None,
                               "create_folder_path": cwd, "pinned": 0,
                               "sort_order": db.execute("select coalesce(max(sort_order),0)+1 from spaces").fetchone()[0],
                               "status": "active", "deleted_at": -1, "created_at": end, "updated_at": end,
                               "source_kind": "seed", "last_activity_at": end, "primary_library_node_id": None})
                    if uid:
                        sp["user_id"] = uid
                    db.execute(f"insert into spaces({','.join(sp)}) values({','.join('?' * len(sp))})", list(sp.values()))
                    added_space = space_id
            row = dict(tpl)
            row.update({
                "id": sid, "cwd": cwd.replace("\\", "/"), "title": title, "custom_title": None,
                "status": "completed", "created_at": start, "updated_at": end, "last_activity_at": end,
                "deleted_at": None, "is_playground": 0, "unread": 0, "pin_order": 0,
                "space_id": space_id, "project_id": None, "group_id": None, "group_title": None,
                "goal_json": None, "buddy_snapshot_id": None, "buddy_binding_json": None,
                "released_from_automation_id": None, "is_background_automation": None,
                "agent_dirty": None, "agent_dirty_at": None, "agent_last_synced": None, "verified_at": None,
                "session_settings": None,
            })
            if uid:
                row["user_id"] = uid
            model = row.get("model") or model
            db.execute(f"insert into sessions({','.join(row)}) values({','.join('?' * len(row))})", list(row.values()))
            if not any(same_path(r[0], cwd) for r in db.execute("select path from workspaces")):
                db.execute("insert into workspaces(path,last_opened_at) values(?,?)", (cwd, end))
        for r in recs:
            if r.get("role") == "assistant":
                r["providerData"]["model"] = model
        write_jsonl(path, recs)
    except Exception:
        # 数据库已提交但文件写失败时，把行删掉
        with db:
            db.execute("delete from sessions where id=?", (sid,))
        raise
    finally:
        db.close()
    return {"target_id": sid, "target_session_id": sid, "files": [path], "backup": backup,
            "db": [{"path": WB_DB, "table": "sessions", "key": "id", "value": sid}]
                  + ([{"path": WB_DB, "table": "spaces", "key": "id", "value": added_space}] if added_space else [])}


# ---------------------------------------------------------------- Claude (desktop Code tab)
def claude_project_dir(cwd):
    return os.path.join(CLAUDE_PROJECTS, re.sub(r"[^A-Za-z0-9]", "-", cwd))


def claude_current_account():
    """Claude 桌面端当前登录的 (accountUuid, orgUuid)，读自 %APPDATA%\\Claude\\config.json。"""
    try:
        cfg = json.load(open(os.path.join(os.path.dirname(CLAUDE_APP_SESSIONS), "config.json"), encoding="utf-8"))
        acct, org = cfg.get("lastKnownAccountUuid"), cfg.get("lastActiveOrgUuid")
        if acct and org:
            return acct, org
    except Exception:
        pass
    return None, None


def claude_app_dir():
    """当前登录账号的 Claude 桌面会话目录（里面放 local_*.json）＋一个用来取默认设置的模板文件。"""
    files = glob.glob(os.path.join(CLAUDE_APP_SESSIONS, "*", "*", "local_*.json"))
    acct, org = claude_current_account()
    if acct:
        d = os.path.join(CLAUDE_APP_SESSIONS, acct, org)
        os.makedirs(d, exist_ok=True)  # 新账号第一次用：照 Claude 的结构建目录
        mine = [f for f in files if os.path.dirname(f) == d]
        tpl = max(mine or files, key=os.path.getmtime) if (mine or files) else None
        return d, tpl
    if not files:
        raise RuntimeError(tr("没找到 Claude 桌面端的会话目录，请先在 Claude 的 Code 标签页里开一个会话",
                              "Claude desktop session folder not found. Start a session in Claude's Code tab first."))
    latest = max(files, key=os.path.getmtime)
    return os.path.dirname(latest), latest


KEEP_DESKTOP_KEYS = [
    "model", "effort", "permissionMode", "chromePermissionMode", "classifierSummaryEnabled", "reportFindingsCard",
    "autoModeServerFallbackPrompt", "recordKind", "autoChosenInApp", "envScopeId",
]


def claude_version():
    for f in sorted(glob.glob(os.path.join(CLAUDE_PROJECTS, "*", "*.jsonl")), key=os.path.getmtime)[-1:]:
        for line in open(f, encoding="utf-8"):
            v = json.loads(line).get("version")
            if v:
                return v
    return "2.1.0"


def claude_records(base, turns, model, parent, start):
    recs, last_uuid = [], parent
    for utext, atexts, ts, end_ts in turns:
        ts = ts or start
        end_ts = end_ts or ts
        u = str(uuid.uuid4())
        recs.append({"parentUuid": parent, **base, "type": "user",
                     "message": {"role": "user", "content": utext}, "uuid": u, "timestamp": iso(ts)})
        parent = u
        a = str(uuid.uuid4())
        text = "\n\n".join(atexts) if atexts else "（这一轮没有回复）"
        recs.append({"parentUuid": parent, **base, "type": "assistant",
                     "message": {"id": f"msg_hub{uuid.uuid4().hex[:20]}", "type": "message", "role": "assistant",
                                 "model": model, "content": [{"type": "text", "text": text}],
                                 "stop_reason": "end_turn", "stop_sequence": None,
                                 "usage": {"input_tokens": 0, "output_tokens": 0}},
                     "uuid": a, "timestamp": iso(end_ts)})
        parent = last_uuid = a
    return recs, last_uuid


def inject_claude(session, cwd):
    app_dir, tpl_file = claude_app_dir()
    tpl = json.load(open(tpl_file, encoding="utf-8")) if tpl_file else {}
    version = claude_version()
    model = tpl.get("model") or "claude-opus-5-5"
    cli_id = str(uuid.uuid4())
    turns = merge_turns(session["messages"])
    base = {"isSidechain": False, "userType": "external", "cwd": cwd, "sessionId": cli_id,
            "version": version, "gitBranch": ""}
    start = now_ms()
    recs, last_uuid = claude_records(base, turns, model, None, start)
    title = synced_title(session)
    recs.append({"type": "custom-title", "customTitle": title, "sessionId": cli_id})
    jsonl = os.path.join(claude_project_dir(cwd), f"{cli_id}.jsonl")
    write_jsonl(jsonl, recs)

    end = now_ms()
    meta = {k: tpl[k] for k in KEEP_DESKTOP_KEYS if k in tpl}
    local_id = f"local_{uuid.uuid4()}"
    meta.update({
        "sessionId": local_id, "cliSessionId": cli_id, "cwd": cwd, "originCwd": cwd,
        "folderPlace": {"cwd": cwd, "realPath": cwd},
        "lastFocusedAt": end, "createdAt": start, "lastActivityAt": end, "lastTurnEdgeAt": end,
        "latestUserFrameAt": end, "isArchived": False, "title": title, "titleSource": "user",
        "completedTurns": len(turns), "lastAssistantUuid": last_uuid, "lastAssistantCliSessionId": cli_id,
        "remoteMcpServersConfig": [], "interruptedAwaitingPerson": None, "lastSpawnRootDetected": False,
        "startedFromEnvironmentId": None, "remoteControlAutoEligible": False, "steeredByRemoteClient": False,
        "alwaysAllowedReasons": [], "sessionPermissionUpdates": [], "spawnSeed": {},
    })
    meta_path = os.path.join(app_dir, f"{local_id}.json")
    with open(meta_path, "x", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return {"target_id": local_id, "target_session_id": cli_id, "files": [jsonl, meta_path], "backup": None, "db": []}


# ---------------------------------------------------------------- append to an existing synced session
def append_jsonl(path, records):
    with open(path, "rb") as f:  # 确保追加在新的一行开始
        f.seek(0, 2)
        need_nl = False
        if f.tell() > 0:
            f.seek(-1, 2)
            need_nl = f.read(1) != b"\n"
    with open(path, "a", encoding="utf-8", newline="\n") as f:
        if need_nl:
            f.write("\n")
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n")


def codex_current_account():
    """当前在 Codex 里登录的账号（account_id, user_id）；没登录 ChatGPT 账号时返回 (None, None)。
    只读取这两个 ID，不读取/不保存任何 token。"""
    try:
        import base64
        auth = json.load(open(os.path.join(CODEX_HOME, "auth.json"), encoding="utf-8"))
        tokens = auth.get("tokens") or {}
        acc = tokens.get("account_id")
        claims = json.loads(base64.urlsafe_b64decode(tokens["id_token"].split(".")[1] + "=="))
        info = claims.get("https://api.openai.com/auth") or {}
        return acc or info.get("chatgpt_account_id"), info.get("chatgpt_user_id") or info.get("user_id")
    except Exception:
        return None, None


def file_present(path):
    return os.path.exists(path) or os.path.exists(path + ".zst")


def ensure_plain(path):
    """Codex 会把不活跃的会话压缩成 .jsonl.zst；追加前先解压回 .jsonl（数据库里登记的就是 .jsonl 路径）。"""
    z = path + ".zst"
    if os.path.exists(path) or not os.path.exists(z):
        return
    import zstandard
    with open(z, "rb") as f:
        data = zstandard.ZstdDecompressor().stream_reader(f).read()
    with open(path + ".tmp", "wb") as f:
        f.write(data)
    os.replace(path + ".tmp", path)
    os.remove(z)


def append_codex(entry, turns):
    tid, rollout = entry["target_session_id"], entry["files"][0]
    ensure_plain(rollout)
    last = -1
    for line in open(rollout, encoding="utf-8"):
        try:
            last = max(last, int(json.loads(line).get("ordinal", -1)))
        except (ValueError, TypeError):
            pass
    start = now_ms()
    append_jsonl(rollout, codex_turn_records(tid, turns, last + 1, start))
    backup_db(CODEX_DB, "codex")
    end = now_ms()
    db = sqlite3.connect(CODEX_DB, timeout=15)
    with db:
        db.execute("update threads set updated_at=?, updated_at_ms=?, recency_at=?, recency_at_ms=? where id=?",
                   (end // 1000, end, end // 1000, end, tid))
    db.close()


def append_workbuddy(entry, turns):
    sid, path = entry["target_session_id"], entry["files"][0]
    wb_cwd = None
    for line in open(path, encoding="utf-8"):
        wb_cwd = json.loads(line).get("cwd") or wb_cwd
        if wb_cwd:
            break
    backup_db(WB_DB, "workbuddy")
    db = sqlite3.connect(WB_DB, timeout=15)
    row = db.execute("select model from sessions where id=?", (sid,)).fetchone()
    append_jsonl(path, wb_message_records(sid, wb_cwd, turns, now_ms(), model=row[0] if row else None))
    end = now_ms()
    with db:
        db.execute("update sessions set updated_at=?, last_activity_at=?, status='completed' where id=?", (end, end, sid))
    db.close()


def append_claude(entry, turns):
    jsonl, meta_path = entry["files"][0], entry["files"][1]
    last, model = None, None
    for line in open(jsonl, encoding="utf-8"):
        d = json.loads(line)
        if d.get("type") in ("user", "assistant") and not d.get("isSidechain") and d.get("uuid"):
            last = d
            if d["type"] == "assistant":
                model = (d.get("message") or {}).get("model") or model
    meta = json.load(open(meta_path, encoding="utf-8")) if os.path.exists(meta_path) else {}
    if not last:
        raise RuntimeError(tr("Claude 那边的会话记录不完整，无法追加", "The Claude session is incomplete; cannot append"))
    model = model if model and not model.startswith("<") else meta.get("model") or "claude-opus-5-5"
    base = {"isSidechain": False, "userType": "external", "cwd": last.get("cwd"),
            "sessionId": last.get("sessionId"), "version": claude_version(), "gitBranch": last.get("gitBranch", "")}
    recs, last_uuid = claude_records(base, turns, model, last["uuid"], now_ms())
    append_jsonl(jsonl, recs)
    if meta:
        end = now_ms()
        meta.update({"lastActivityAt": end, "lastTurnEdgeAt": end, "latestUserFrameAt": end,
                     "lastAssistantUuid": last_uuid,
                     "completedTurns": int(meta.get("completedTurns") or 0) + len(turns)})
        tmp = meta_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        os.replace(tmp, meta_path)


# ---------------------------------------------------------------- Antigravity
# Antigravity 的对话由它自己的后台（language_server.exe，只监听本机）管理，不能直接写文件。
# 写入办法：先建一个空对话，再把消息作为“附加步骤”放进去；给已有对话追加也是同一步，对话 id 不变。
# 这是未公开的内部接口，Antigravity 更新后可能变化；它必须正在运行。
AG_DAEMON = os.path.join(HOME, ".gemini", "antigravity", "daemon")
AG_PROJECTS = os.path.join(HOME, ".gemini", "config", "projects")


def ag_connection():
    """正在运行的 Antigravity 后台 (端口, 本机令牌)。令牌只用来访问 127.0.0.1，不保存、不输出。"""
    for f in sorted(glob.glob(os.path.join(AG_DAEMON, "hub_*.json")), key=os.path.getmtime, reverse=True)[:5]:
        try:
            with open(f, encoding="utf-8") as fh:
                d = json.load(fh)
            out = subprocess.run(["tasklist", "/fo", "csv", "/nh", "/fi", f"PID eq {int(d['pid'])}"],
                                 capture_output=True, text=True, errors="replace", timeout=10,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.lower()
            if '"language_server.exe"' in out and d.get("httpPort"):
                return int(d["httpPort"]), d["csrfToken"]
        except (OSError, ValueError, KeyError, subprocess.SubprocessError):
            continue
    raise RuntimeError(tr("Antigravity 没有在运行，请先打开它再试", "Antigravity isn't running. Open it and try again."))


def ag_call(method, body, timeout=60):
    port, token = ag_connection()
    req = urllib.request.Request(f"http://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/{method}",
                                 json.dumps(body).encode("utf-8"),
                                 {"Content-Type": "application/json", "x-codeium-csrf-token": token})
    try:  # 不走系统代理，请求只到本机
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Antigravity {method}: HTTP {e.code} {e.read()[:200].decode('utf-8', 'replace')}") from None


def ag_exists(cid):
    db = os.path.join(HOME, ".gemini", "antigravity", "conversations", cid)
    return os.path.exists(db + ".pb") or os.path.exists(db + ".db")


def ag_steps(cid):
    """这段对话现在有多少步；已经不存在时返回 None。"""
    if not ag_exists(cid):
        return None
    return int(ag_call("GetCascadeTrajectory", {"cascadeId": cid}).get("numTotalSteps") or 0)


def ag_delete(cid):
    if ag_exists(cid):
        ag_call("DeleteCascadeTrajectory", {"cascadeId": cid})


def ag_messages(cid):
    """这段对话的消息（和聊天中心显示的切分方式一致）、步数；不存在时返回 None。"""
    if not ag_exists(cid):
        return None
    steps = ag_call("GetCascadeTrajectory", {"cascadeId": cid}).get("trajectory", {}).get("steps", [])
    out = []
    for x in steps:
        if "userInput" in x:
            u = x["userInput"]
            role, text = "user", u.get("userResponse") or "".join(i.get("text", "") for i in u.get("items", []))
        elif "plannerResponse" in x:
            role, text = "assistant", x["plannerResponse"].get("modifiedResponse") or x["plannerResponse"].get("response", "")
        else:
            continue
        text = text.strip()
        if not text:
            continue
        if out and out[-1]["role"] == role == "assistant":
            out[-1]["text"] += "\n\n" + text
        else:
            out.append({"role": role, "text": text, "ts": ts_ms((x.get("metadata") or {}).get("createdAt"))})
    return out, len(steps)


def ts_ms(t):
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", t or "")
    return int(dt.datetime.fromisoformat(m.group(1) + "+00:00").timestamp() * 1000) if m else 0


def ag_new_steps(messages):
    steps, t = [], now_ms()
    for m in messages:
        base = {"status": "CORTEX_STEP_STATUS_DONE", "metadata": {"createdAt": iso(m.get("ts") or t)}}
        if m["role"] == "user":
            steps.append({"type": "CORTEX_STEP_TYPE_USER_INPUT", **base,
                          "userInput": {"items": [{"text": m["text"]}], "userResponse": m["text"]}})
        else:
            steps.append({"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE", **base, "plannerResponse": {"response": m["text"]}})
    return steps


def uri_path(uri):
    p = urllib.parse.unquote(uri or "")
    return p[8:].replace("/", "\\") if p.startswith("file:///") else ""


def ag_project(cwd):
    """工作区对应的 Antigravity 项目 id；还没有就建一个，这样对话才会出现在这个工作区下面。"""
    for f in glob.glob(os.path.join(AG_PROJECTS, "*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                p = json.load(fh)
        except (OSError, ValueError):
            continue
        for r in (p.get("projectResources") or {}).get("resources", []):  # git 仓库多包一层 gitFolder
            uri = r.get("folderUri") or (r.get("gitFolder") or {}).get("folderUri")
            if uri and same_path(uri_path(uri), cwd):
                return p["id"]
    pid = str(uuid.uuid4())
    uri = "file:///" + urllib.parse.quote(cwd[0].lower() + cwd[1:].replace("\\", "/"), safe="/")
    res = {"folderUri": uri}
    if os.path.exists(os.path.join(cwd, ".git")):
        res = {"gitFolder": res}
    ag_call("CreateProject", {"project": {"id": pid, "name": os.path.basename(cwd) or cwd,
                                          "projectResources": {"resources": [res]}}})
    return pid


AG_NO_MODEL = 9999  # 必须用数字：不认识的名字会被忽略并改用默认模型，不认识的数字会原样保留、报“找不到模型”


def ag_append(cid, messages):
    """把消息原样加到对话末尾，不让 Antigravity 的模型回复。返回加完后的步数。"""
    before = ag_call("GetCascadeTrajectory", {"cascadeId": cid})
    if "RUNNING" in str(before.get("status")):
        raise RuntimeError(tr("这段对话在 Antigravity 里正在运行，等它回复完再同步", "This conversation is still running in Antigravity. Sync after it finishes."))
    n = len(before["trajectory"].get("steps", []))
    steps = ag_new_steps(messages)
    want = n + len(steps)
    # 加完步骤后 Antigravity 会接着调用模型。这里指定一个不存在的模型，它在本机就会停下，不会把内容发出去；
    # 代价是末尾多一条报错步骤，随后去掉。
    try:
        ag_call("SendUserCascadeMessage", {"cascadeId": cid, "additionalSteps": steps, "blocking": True, "propagateError": True,
                                           "cascadeConfig": {"plannerConfig": {"requestedModel": {"model": AG_NO_MODEL}}}})
    except RuntimeError as e:
        if "model" not in str(e):
            raise
    now = ag_call("GetCascadeTrajectory", {"cascadeId": cid})["trajectory"].get("steps", [])
    if len(now) < want or [x.get("type") for x in now[n:want]] != [x["type"] for x in steps]:
        raise RuntimeError(tr(f"Antigravity 只写入了 {len(now) - n}/{len(steps)} 条", f"Antigravity stored only {len(now) - n}/{len(steps)} messages"))
    if len(now) > want:
        try:
            ag_call("RevertToCascadeStep", {"cascadeId": cid, "stepIndex": want - 1, "conversationOnly": True})
        except RuntimeError as e:  # 去不掉只是多一条提示，消息都在
            print("[Antigravity] 清理提示失败：", e)
    return want


def ag_create(messages, cwd, title):
    """新建一段对话，返回 (id, 步数)。没有工作区的放在 Antigravity 的「无项目」里。"""
    cid = str(uuid.uuid4())
    ag_call("StartCascade", {"cascadeId": cid, "source": "CORTEX_TRAJECTORY_SOURCE_CASCADE_CLIENT",
                             "trajectoryType": "CORTEX_TRAJECTORY_TYPE_CASCADE",
                             "projectEnvConfig": {"projectId": ag_project(cwd) if cwd else "outside-of-project",
                                                  "defaultProjectEnvironment": {}}})
    try:
        steps = ag_append(cid, messages)
        ag_call("UpdateConversationAnnotations",
                {"cascadeId": cid, "annotations": {"title": title}, "mergeAnnotations": True})
    except Exception:
        ag_delete(cid)
        raise
    return cid, steps


def inject_antigravity(session, cwd):
    cid, steps = ag_create(session["messages"], cwd, synced_title(session))
    return {"target_id": cid, "target_session_id": cid, "files": [], "backup": None, "db": [], "target_steps": steps}


APPENDERS = {"codex": append_codex, "workbuddy": append_workbuddy, "claude": append_claude}


INJECTORS = {"codex": inject_codex, "workbuddy": inject_workbuddy, "claude": inject_claude,
             "antigravity": inject_antigravity}


# ---------------------------------------------------------------- public API
def sync(session, target):
    if target not in INJECTORS:
        raise ValueError(tr("未知目标", "Unknown target"))
    if target == session["agent"]:
        raise ValueError(tr("不能同步给自己", "Cannot sync a session to its own agent"))
    if not session.get("messages"):
        raise ValueError(tr("这个会话没有内容", "This session has no messages"))
    if not session.get("cwd"):
        raise ValueError(tr("这个会话没有选择工作区，无法同步到其他 agent", "This session has no workspace, so it can't be synced"))
    cwd = canonical_cwd(session["cwd"])
    if not os.path.isdir(cwd):
        raise FileNotFoundError(tr(f"工作区文件夹不存在：{cwd}", f"Workspace folder not found: {cwd}"))
    result = INJECTORS[target](session, cwd)
    entry = {"at": now_ms(), "source": {"agent": session["agent"], "id": session["id"], "title": session["title"]},
             "target": target, "cwd": cwd, **result}
    os.makedirs(HUB_DIR, exist_ok=True)
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    entry["running"] = running(target)
    return entry


def current_account(target):
    if target == "claude":
        return claude_current_account()[0]
    if target == "codex":
        return codex_current_account()[0]
    if target == "workbuddy":
        return wb_current_user()
    return None


def owner_of(agent, sid):
    """这条会话属于对方 app 的哪个账号；查不到返回 None。"""
    try:
        if agent == "claude":
            m = claude_meta(sid)
            return os.path.basename(os.path.dirname(os.path.dirname(m))) if m else None
        if agent in ("codex", "workbuddy"):
            dbp, sql = (CODEX_DB, "select creator_account_id from threads where id=?") if agent == "codex" \
                else (WB_DB, "select user_id from sessions where id=?")
            db = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=5)
            r = db.execute(sql, (sid,)).fetchone()
            db.close()
            return r[0] if r else None
    except Exception:
        pass
    return None


def claude_meta(sid):
    """Claude 桌面端里对应这条会话的 local_*.json（优先当前账号）。"""
    cur, found = claude_current_account()[0], []
    for f in glob.glob(os.path.join(CLAUDE_APP_SESSIONS, "*", "*", "local_*.json")):
        try:
            with open(f, encoding="utf-8") as fh:
                if json.load(fh).get("cliSessionId") == sid:
                    found.append(f)
        except (OSError, ValueError):
            continue
    return next((f for f in found if cur and cur in f), found[0] if found else None)


def appendable(agent, session):
    """能不能直接往这条会话后面加：要属于当前账号，且格式是现在的格式。"""
    cur, owner = current_account(agent), owner_of(agent, session["id"])
    if cur and owner and cur != owner:
        return False
    if agent == "codex":
        ensure_plain(re.sub(r"\.zst$", "", session["path"]))
        with open(re.sub(r"\.zst$", "", session["path"]), encoding="utf-8") as f:
            return any('"item_completed"' in line for line in f)
    return True


def backup_file(path):
    d = os.path.join(BACKUP_DIR, "sessions")
    os.makedirs(d, exist_ok=True)
    shutil.copy2(path, os.path.join(d, f"{dt.datetime.now():%Y%m%d-%H%M%S-%f}_{os.path.basename(path)}"))
    for f in sorted(glob.glob(os.path.join(d, "*")))[:-60]:
        os.remove(f)


def append_to(agent, session, messages):
    """把 messages 追加到这条会话（不管它是同步出来的副本还是原对话）。追加前先备份对话文件。"""
    path = re.sub(r"\.zst$", "", session["path"])
    backup_file(path)
    files = [path] + ([claude_meta(session["id"]) or ""] if agent == "claude" else [])
    APPENDERS[agent]({"target_session_id": session["id"], "files": files},
                     merge_turns(messages, lead="（接上文）"))


def update_entry(target_id, /, **fields):
    entries = history()
    for x in entries:
        if x.get("target_id") == target_id:
            x.update(fields)
    _rewrite_log(entries)


def _rewrite_log(entries):
    tmp = LOG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for x in entries:
            f.write(json.dumps(x, ensure_ascii=False) + "\n")
    shutil.move(tmp, LOG_PATH)


def history():
    if not os.path.exists(LOG_PATH):
        return []
    out = []
    for line in open(LOG_PATH, encoding="utf-8"):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def undo(target_id):
    entries = history()
    e = next((x for x in entries if x.get("target_id") == target_id and not x.get("undone")), None)
    if not e:
        raise ValueError(tr("找不到这条同步记录", "Sync record not found"))
    if e["target"] == "antigravity":
        ag_delete(e.get("target_session_id") or e["target_id"])
    for f in e["files"]:
        for x in (f, f + ".zst"):
            if os.path.exists(x):
                os.remove(x)
    for d in e["db"]:
        db = sqlite3.connect(d["path"], timeout=15)
        with db:
            db.execute(f'delete from "{d["table"]}" where "{d["key"]}"=?', (d["value"],))
        db.close()
    for x in entries:
        if x.get("target_id") == target_id:
            x["undone"] = now_ms()
    _rewrite_log(entries)
    return {"ok": True, "running": running(e["target"]), "target": e["target"]}
