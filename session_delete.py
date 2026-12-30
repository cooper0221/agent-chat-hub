"""
删除 / 恢复会话 —— 照各应用自己的「删除」方式做，删掉后对方 App 里的表现和你在 App 里手动删的一样，并且都能恢复：

  * Claude 桌面端：移走 local_*.json 和对话文件（放进 ~/.agent-chat-hub/trash/），并写入它自己的 deleted_<id> 删除标记。
                   Claude 桌面端运行时会把内存里的会话信息写回磁盘，所以运行中只做标记（pending），
                   等它退出后再真正执行（apply_pending，由聊天记录中心在后台定时调用）。
  * WorkBuddy    ：数据库 sessions.deleted_at 设为删除时间（WorkBuddy 自己的软删除），文件保留
  * Codex        ：调用 Codex 自己的 thread/delete 接口永久删除；删除前把对话文件和数据库行备份到回收站，便于恢复

所有操作记录在 ~/.agent-chat-hub/deleted.jsonl，可一键恢复。
"""
import glob
import json
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid

import links
import native_sync as ns

DEL_LOG = os.path.join(ns.HUB_DIR, "deleted.jsonl")
TRASH = os.path.join(ns.HUB_DIR, "trash")


def _log_all():
    if not os.path.exists(DEL_LOG):
        return []
    out = []
    for line in open(DEL_LOG, encoding="utf-8"):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


def _log_write(entries):
    os.makedirs(ns.HUB_DIR, exist_ok=True)
    tmp = DEL_LOG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for e in entries:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")
    os.replace(tmp, DEL_LOG)


def _move(src, dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.move(src, dst)


# ---------------------------------------------------------------- per agent
def claude_desktop_running():
    """只看 Claude 桌面端主程序（不算它启动的命令行子进程）。"""
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command",
                              "Get-Process claude -ErrorAction SilentlyContinue | ForEach-Object { $_.Path }"],
                             capture_output=True, text=True, timeout=20,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        return ns.running("claude")
    for line in out.splitlines():
        p = line.strip().lower()
        if p.endswith("claude.exe") and "\\claude-code\\" not in p and "winget" not in p:
            return True
    return False


def _unique(dst):
    base, n = dst, 2
    while os.path.exists(dst):
        dst = f"{base}.{n}"
        n += 1
    return dst


def _delete_claude(sid, path, trash_dir):
    moves = []
    # 桌面端的会话元数据（可能没有：纯命令行会话）
    for meta in glob.glob(os.path.join(ns.CLAUDE_APP_SESSIONS, "*", "*", "local_*.json")):
        try:
            if json.load(open(meta, encoding="utf-8")).get("cliSessionId") != sid:
                continue
        except (OSError, json.JSONDecodeError):
            continue
        dst = _unique(os.path.join(trash_dir, os.path.basename(meta)))
        _move(meta, dst)
        moves.append([meta, dst])
        tomb = os.path.join(os.path.dirname(meta), "deleted_" + os.path.basename(meta)[len("local_"):-len(".json")])
        with open(tomb, "w", encoding="utf-8") as f:
            f.write(str(ns.now_ms()))
        moves.append([None, tomb])  # 恢复时删掉这个删除标记
    # 对话文件，以及同名的附属文件夹（子任务、工具结果）
    for p in (path, os.path.splitext(path)[0]):
        if os.path.exists(p):
            dst = _unique(os.path.join(trash_dir, os.path.basename(p)))
            _move(p, dst)
            moves.append([p, dst])
    return {"moves": moves}


def _delete_workbuddy(sid, path, trash_dir):
    if not os.path.exists(ns.WB_DB):
        raise RuntimeError(ns.tr("找不到 WorkBuddy 数据库", "WorkBuddy database not found"))
    db = sqlite3.connect(ns.WB_DB, timeout=15)
    try:
        exists = db.execute("select 1 from sessions where id=?", (sid,)).fetchone()
        if exists:
            ns.backup_db(ns.WB_DB, "workbuddy")
            now = ns.now_ms()
            with db:
                db.execute("update sessions set deleted_at=?, updated_at=? where id=?", (now, now, sid))
            return {"db": True}
    finally:
        db.close()
    # 数据库里没有这条（WorkBuddy 界面里本来就不显示）：把文件移进回收站
    dst = os.path.join(trash_dir, os.path.basename(path))
    _move(path, dst)
    return {"moves": [[path, dst]]}


def codex_rpc(method, params, timeout=60):
    """临时启动一个 Codex app-server，调用一次它自己的接口。"""
    exe = shutil.which("codex.cmd") or shutil.which("codex")
    if not exe:
        raise RuntimeError(ns.tr("找不到 codex 命令，无法调用 Codex 的删除接口", "The codex command was not found, so Codex's delete API cannot be called"))
    p = subprocess.Popen([exe, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, encoding="utf-8", cwd=os.path.expanduser("~"),
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    result = {}

    def reader():
        for line in p.stdout:
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("id") in (1, 2):
                result[d["id"]] = d

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    try:
        def call(i, m, prm):
            p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": prm}) + "\n")
            p.stdin.flush()
            end = time.time() + timeout
            while i not in result and time.time() < end and p.poll() is None:
                time.sleep(0.05)
            r = result.get(i)
            if not r:
                raise RuntimeError(ns.tr(f"Codex 没有响应 {m}", f"Codex did not respond to {m}"))
            if "error" in r:
                raise RuntimeError(ns.tr("Codex 返回错误：", "Codex returned an error: ") + str(r['error'].get('message', r['error'])))
            return r.get("result")
        call(1, "initialize", {"clientInfo": {"name": "agent_chat_hub", "version": "1.0"}})
        p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "initialized"}) + "\n")
        p.stdin.flush()
        return call(2, method, params)
    finally:
        try:
            p.stdin.close()
        except OSError:
            pass
        p.terminate()


def _delete_codex(sid, path, trash_dir):
    # 先备份（恢复用），再调用 Codex 自己的永久删除
    os.makedirs(trash_dir, exist_ok=True)
    backup_file = os.path.join(trash_dir, os.path.basename(path))
    shutil.copy2(path, backup_file)
    db = sqlite3.connect(ns.CODEX_DB, timeout=15)
    db.row_factory = sqlite3.Row
    row = db.execute("select * from threads where id=?", (sid,)).fetchone()
    db.close()
    row = dict(row) if row else None
    name = None
    for line in open(os.path.join(ns.CODEX_HOME, "session_index.jsonl"), encoding="utf-8"):
        if sid in line:
            try:
                name = json.loads(line).get("thread_name") or name
            except json.JSONDecodeError:
                pass
    if row:
        codex_rpc("thread/delete", {"threadId": sid})
    elif os.path.exists(path):  # Codex 数据库里没有这条：只移走文件
        os.remove(path)
    return {"codex_backup": {"file": backup_file, "path": path, "row": row, "name": name}}


def _delete_antigravity(session, trash_dir):
    """用 Antigravity 自己的接口删除。删前把消息备份下来，恢复时重新导入（工具调用细节不保留）。"""
    ns.ag_connection()  # 没运行就先报错
    os.makedirs(trash_dir, exist_ok=True)
    bak = os.path.join(trash_dir, "antigravity.json")
    with open(bak, "w", encoding="utf-8") as f:
        json.dump({k: session.get(k) for k in ("id", "cwd", "title", "messages")}, f, ensure_ascii=False)
    ns.ag_delete(session["id"])
    return {"ag_backup": bak}


def _restore_antigravity(e, hist):
    with open(e["ag_backup"], encoding="utf-8") as f:
        b = json.load(f)
    cid, steps = ns.ag_create(b["messages"], b.get("cwd"), b.get("title") or "")
    e["restored_id"] = cid
    links.rename("antigravity", e["id"], cid)
    for h in hist:  # 恢复后是新的对话 ID，同步记录跟着改
        if h.get("target_deleted") == e["del_id"]:
            h.update(target_id=cid, target_session_id=cid, target_steps=steps, target_msgs=steps)


DELETERS = {"claude": _delete_claude, "workbuddy": _delete_workbuddy, "codex": _delete_codex}


# ---------------------------------------------------------------- public
def delete(session):
    agent, sid, path = session["agent"], session["id"], session["path"]
    del_id = str(uuid.uuid4())
    trash_dir = os.path.join(TRASH, del_id)
    if agent == "claude" and claude_desktop_running():
        info = {"pending": True, "path": path, "moves": []}  # 等 Claude 退出后再删
    elif agent == "antigravity":
        info = _delete_antigravity(session, trash_dir)
    else:
        info = DELETERS[agent](sid, path, trash_dir)
    entry = {"del_id": del_id, "at": ns.now_ms(), "agent": agent, "id": sid, "title": session.get("title"),
             "cwd": session.get("cwd"), **info}
    entries = _log_all()
    entries.append(entry)
    _log_write(entries)
    # 这个会话若是同步出来的副本，以后不再往里追加
    hist = ns.history()
    changed = False
    for e in hist:
        if e.get("target") == agent and not e.get("undone") and \
                (e.get("target_session_id") or e.get("target_id")) == sid:
            e["target_deleted"] = del_id
            changed = True
    if changed:
        ns._rewrite_log(hist)
    return {"del_id": del_id, "agent": agent, "running": ns.running(agent), "pending": bool(info.get("pending"))}


def apply_pending():
    """Claude 桌面端已退出时，执行等待中的 Claude 删除。返回执行了几条。"""
    entries = _log_all()
    todo = [e for e in entries if e["agent"] == "claude" and e.get("pending") and not e.get("restored")]
    if not todo or claude_desktop_running():
        return 0
    for e in todo:
        info = _delete_claude(e["id"], e.get("path") or "", os.path.join(TRASH, e["del_id"]))
        e["moves"] = e.get("moves", []) + info["moves"]
        e["pending"] = False
        e["applied_at"] = ns.now_ms()
    _log_write(entries)
    return len(todo)


def hidden_keys():
    """已删除（含等待中）的会话，聊天记录中心不再显示。"""
    return {(e["agent"], e["id"]) for e in _log_all() if not e.get("restored")}


def restore(del_id):
    entries = _log_all()
    e = next((x for x in entries if x["del_id"] == del_id and not x.get("restored")), None)
    if not e:
        raise ValueError(ns.tr("找不到这条删除记录", "Deletion record not found"))
    if e.get("ag_backup"):
        hist = ns.history()
        _restore_antigravity(e, hist)
        ns._rewrite_log(hist)
    restored_src = set()
    for src, dst in reversed(e.get("moves", [])):
        if src is None:  # Claude 的删除标记
            if os.path.exists(dst):
                os.remove(dst)
        elif os.path.exists(dst):
            if os.path.exists(src) or src in restored_src:
                continue  # 原位置已经有了（比如被 App 重新写回），保留现有的
            _move(dst, src)
            restored_src.add(src)
    cb = e.get("codex_backup")
    if cb:
        if not os.path.exists(cb["path"]):
            os.makedirs(os.path.dirname(cb["path"]), exist_ok=True)
            shutil.copy2(cb["file"], cb["path"])
        if cb.get("row"):
            ns.backup_db(ns.CODEX_DB, "codex")
            db = sqlite3.connect(ns.CODEX_DB, timeout=15)
            cols = [c[1] for c in db.execute("pragma table_info(threads)")]
            row = {k: v for k, v in cb["row"].items() if k in cols}
            with db:
                if not db.execute("select 1 from threads where id=?", (e["id"],)).fetchone():
                    db.execute(f"insert into threads({','.join(row)}) values({','.join('?' * len(row))})",
                               list(row.values()))
            db.close()
        if cb.get("name"):
            with open(os.path.join(ns.CODEX_HOME, "session_index.jsonl"), "a", encoding="utf-8") as f:
                f.write(json.dumps({"id": e["id"], "thread_name": cb["name"],
                                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
                                   ensure_ascii=False) + "\n")
    if e["agent"] == "workbuddy" and e.get("db"):
        db = sqlite3.connect(ns.WB_DB, timeout=15)
        with db:
            db.execute("update sessions set deleted_at=NULL, updated_at=? where id=?", (ns.now_ms(), e["id"]))
        db.close()
    if e["agent"] == "codex" and e.get("codex_old_rollout"):  # 旧版本（归档方式）的删除记录
        db = sqlite3.connect(ns.CODEX_DB, timeout=15)
        with db:
            db.execute("update threads set archived=0, archived_at=NULL, rollout_path=? where id=?",
                       (e["codex_old_rollout"], e["id"]))
        db.close()
    e["restored"] = ns.now_ms()
    _log_write(entries)
    hist = ns.history()
    for h in hist:
        if h.get("target_deleted") == del_id:
            h.pop("target_deleted")
    ns._rewrite_log(hist)
    trash_dir = os.path.join(TRASH, del_id)
    if os.path.isdir(trash_dir) and not os.listdir(trash_dir):
        os.rmdir(trash_dir)
    return {"ok": True, "agent": e["agent"], "running": ns.running(e["agent"])}


def recent(limit=50):
    return [e for e in reversed(_log_all()) if not e.get("restored")][:limit]
