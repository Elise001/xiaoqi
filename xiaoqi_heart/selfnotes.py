"""心事笔记：她对自己的认知，常驻注入【心事】（≤600 字，类似 Letta 的人设记忆块）。

四节：在意（最近在意的事，3 行）、发现（对自己的新发现，3 行）、感情（我理解的"感情"，1 行）、
想要（想要的东西，2 行）。每行带可见范围 scope（来源会话 id 或 public）和证据 id。
注入时只放 public 行和 scope 等于当前会话的行：私聊里的心事不进群，也不进别人的私聊。
只在夜间反思里改（每天最多 2 行），琴酒指令可以直接增删。每次改动存一份快照到 selfnote_versions。
"""

from __future__ import annotations

import json
import time

from . import store

SECTIONS = {"在意": 3, "发现": 3, "感情": 1, "想要": 2}
MAX_CHARS = 600
LINE_CHARS = 60
WANT_DAYS = 2
PUBLIC = "public"


def rows(chat: str | None = None) -> list[dict]:
    """全部心事（chat=None），或这个会话能看到的那些。"""
    with store.connect() as c:
        out = [dict(r) for r in c.execute("SELECT * FROM selfnotes ORDER BY id")]
    if chat is not None:
        out = [r for r in out if r["scope"] in (PUBLIC, chat)]
    order = list(SECTIONS)
    return sorted(
        out, key=lambda r: (order.index(r["section"]) if r["section"] in order else 9, r["id"])
    )


def _snapshot(c, now):
    data = [dict(r) for r in c.execute("SELECT * FROM selfnotes ORDER BY id")]
    c.execute(
        "INSERT INTO selfnote_versions(snapshot,ts) VALUES(?,?)",
        (json.dumps(data, ensure_ascii=False), now),
    )


def add(section, text, scope, evidence=(), now=None) -> int | None:
    """加一行；这一节满了就挤掉最旧的那行。返回新行 id。"""
    text = " ".join(str(text or "").split())[:LINE_CHARS]
    if section not in SECTIONS or not text or not scope:
        return None
    now = time.time() if now is None else now
    with store.connect() as c:
        same = c.execute(
            "SELECT id FROM selfnotes WHERE section=? ORDER BY updated, id", (section,)
        ).fetchall()
        for r in same[: max(0, len(same) - SECTIONS[section] + 1)]:
            c.execute("DELETE FROM selfnotes WHERE id=?", (r[0],))
        cur = c.execute(
            "INSERT INTO selfnotes(section,text,scope,evidence,created,updated) VALUES(?,?,?,?,?,?)",
            (section, text, scope, json.dumps(list(evidence), ensure_ascii=False), now, now),
        )
        _snapshot(c, now)
        return cur.lastrowid


def remove(note_id: int, now=None) -> bool:
    now = time.time() if now is None else now
    with store.connect() as c:
        gone = c.execute("DELETE FROM selfnotes WHERE id=?", (int(note_id),)).rowcount
        if gone:
            _snapshot(c, now)
    return bool(gone)


def versions(limit=5) -> list[dict]:
    with store.connect() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT version, ts, length(snapshot) AS size FROM selfnote_versions "
                "ORDER BY version DESC LIMIT ?",
                (limit,),
            )
        ]


def restore(version: int, now=None) -> bool:
    """恢复到某个快照（恢复本身也存一份新快照）。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        row = c.execute(
            "SELECT snapshot FROM selfnote_versions WHERE version=?", (int(version),)
        ).fetchone()
        if not row:
            return False
        c.execute("DELETE FROM selfnotes")
        for r in json.loads(row[0]):
            c.execute(
                "INSERT INTO selfnotes(id,section,text,scope,evidence,created,updated) "
                "VALUES(?,?,?,?,?,?,?)",
                (
                    r["id"],
                    r["section"],
                    r["text"],
                    r["scope"],
                    r["evidence"],
                    r["created"],
                    r["updated"],
                ),
            )
        _snapshot(c, now)
    return True


def clear(now=None) -> int:
    now = time.time() if now is None else now
    with store.connect() as c:
        n = c.execute("DELETE FROM selfnotes").rowcount
        _snapshot(c, now)
    return n


def lines(ctx: dict) -> list[str]:
    from . import traits

    seen = rows(ctx["chat"])
    # "想要"多是眼下的事（"明早去讨早饭"）：两天没更新就不再想着，免得事过了还去催
    stale = float(ctx.get("now") or time.time()) - WANT_DAYS * 86400
    seen = [r for r in seen if r["section"] != "想要" or float(r["updated"] or 0) >= stale]
    parts = [r["text"] for r in seen if r["section"] != "感情"]
    feeling = next((r["text"] for r in seen if r["section"] == "感情"), "")
    parts.append("感情这件事：" + (feeling or traits.emotion_band()))
    out, used = [], 0
    for p in parts[::-1]:  # 超长时先丢最前面（最旧的在意）
        if used + len(p) > MAX_CHARS:
            break
        out.insert(0, p)
        used += len(p) + 1
    return ["【心事】" + "；".join(out)]
