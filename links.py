# -*- coding: utf-8 -*-
"""
对话索引：聊天中心里一段对话只有一个编号，绑定一个工作区，每个智能体最多对应一条会话。

  log      这段对话的全部消息，按被聊天中心看到的先后排列
  members  每个智能体对应的会话 id，以及它已经有了 log 里的哪几条（has）、已经读到它自己的第几条（seen）

同步 A→B：先把 A、B 各自新聊的内容记进 log，再把 B 缺的那些追加到 B 原来那条会话里。
所以无论从哪边同步、来回几次、有几个智能体，都落在同一条对话上，也不会重复。
"""
import copy
import glob
import hashlib
import json
import os
import threading
import uuid

import native_sync as ns

LOCK = threading.RLock()
_cache = None  # uid -> link


def _dir():
    return os.path.join(ns.HUB_DIR, "links")


def _all():
    global _cache
    if _cache is None:
        _cache = {}
        for p in glob.glob(os.path.join(_dir(), "*.json")):
            try:
                with open(p, encoding="utf-8") as f:
                    d = json.load(f)
                _cache[d["uid"]] = d
            except (OSError, ValueError, KeyError) as e:
                print(f"[对话索引] 读不了 {p}: {e}")
    return _cache


def save(link):
    os.makedirs(_dir(), exist_ok=True)
    p = os.path.join(_dir(), link["uid"] + ".json")
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(link, f, ensure_ascii=False)
    os.replace(p + ".tmp", p)
    _all()[link["uid"]] = link


def find(agent, sid):
    for link in _all().values():
        m = link["members"].get(agent)
        if m and m["id"] == sid:
            return link
    return None


def _hash(t):
    return hashlib.sha1(t.encode("utf-8")).hexdigest()


def _mark(m, msgs):
    m["seen"] = len(msgs)
    m["last"] = [len(msgs[-1]["text"]), _hash(msgs[-1]["text"])] if msgs else None


def create(session):
    link = {"uid": str(uuid.uuid4()), "cwd": session["cwd"], "title": session.get("title") or "",
            "log": [], "members": {}}
    link["members"][session["agent"]] = {"id": session["id"], "seen": 0, "last": None, "has": []}
    absorb(link, session["agent"], session["messages"])
    return link


def absorb(link, agent, msgs):
    """把 agent 那边新聊的内容记进 log，返回新增条数。"""
    m = link["members"][agent]
    if len(msgs) < m["seen"]:  # 读到的比上次少（比如搜索索引还没更新完）：不动，免得以后重复收
        return 0
    new = []
    if len(msgs) >= m["seen"] and m["seen"] and m.get("last"):
        n, h = m["last"]
        x = msgs[m["seen"] - 1]
        if x["role"] == "assistant" and len(x["text"]) > n and _hash(x["text"][:n]) == h:
            new.append({**x, "text": x["text"][n:].strip()})  # 上次同步时这条回复还没写完
    new += msgs[m["seen"]:]
    new = [x for x in new if x["text"]]
    for x in new:
        m["has"].append(len(link["log"]))
        link["log"].append({"role": x["role"], "text": x["text"], "ts": x.get("ts") or 0, "from": agent})
    _mark(m, msgs)
    return len(new)


def missing(link, agent):
    has = set(link["members"][agent]["has"])
    return [i for i in range(len(link["log"])) if i not in has]


def add_member(link, agent, sid, msgs, has=None):
    """sid 现在的内容就是 log 里的 has 这些（默认全部）。"""
    m = {"id": sid, "has": list(range(len(link["log"]))) if has is None else list(has)}
    _mark(m, msgs)
    link["members"][agent] = m


def drop(agent, sid):
    with LOCK:
        link = find(agent, sid)
        if not link:
            return
        link["members"].pop(agent)
        if len(link["members"]) > 1:
            return save(link)
        _all().pop(link["uid"], None)
        p = os.path.join(_dir(), link["uid"] + ".json")
        if os.path.exists(p):
            os.remove(p)


def rename(agent, old, new):
    """恢复删除等操作让会话换了 id。"""
    with LOCK:
        link = find(agent, old)
        if link:
            link["members"][agent]["id"] = new
            save(link)


def migrate(get_session):
    """把旧的「从谁同步到谁」记录并进索引（每条只处理一次）。"""
    with LOCK:
        done_path = os.path.join(ns.HUB_DIR, "links-migrated.json")
        try:
            with open(done_path, encoding="utf-8") as f:
                done = set(json.load(f))
        except (OSError, ValueError):
            done = set()
        changed = False
        for e in ns.history():
            tid = e.get("target_session_id")
            if e["target_id"] in done or e.get("undone") or e.get("target_deleted") or not tid \
                    or not e.get("synced_msgs") or not e.get("target_msgs"):
                continue
            sa, si, ta = e["source"]["agent"], e["source"]["id"], e["target"]
            s, t = get_session(sa, si), get_session(ta, tid)
            if not s or not t or find(ta, tid):
                continue
            head = {**s, "messages": s["messages"][:e["synced_msgs"]]}
            link = find(sa, si)
            if link:
                if link["members"][sa]["seen"] < len(head["messages"]):
                    absorb(link, sa, head["messages"])
            else:
                link = create(head)
            if ta not in link["members"]:  # 已经有对应会话的（来回同步产生的重复副本）不收，以最早那条为准
                add_member(link, ta, tid, t["messages"][:e["target_msgs"]], link["members"][sa]["has"])
            save(link)
            done.add(e["target_id"])
            changed = True
        if changed:
            with open(done_path, "w", encoding="utf-8") as f:
                json.dump(sorted(done), f)


def status(agent, sid, get_session):
    """给页面看的：这段对话还对应哪些智能体，两边各差几条。只算不改。"""
    with LOCK:
        link = find(agent, sid)
        if not link:
            return []
        c = copy.deepcopy(link)
        alive = []
        for a, m in list(c["members"].items()):
            s = get_session(a, m["id"])
            if s:
                absorb(c, a, s["messages"])
                alive.append((a, s))
        mine = set(c["members"][agent]["has"])
        return [{"agent": a, "id": s["id"], "title": s["title"] or link["title"], "to_send": len(missing(c, a)),
                 "to_receive": len(set(c["members"][a]["has"]) - mine)} for a, s in alive if a != agent]
