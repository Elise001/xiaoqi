"""翻聊天记录：对方让她收集、汇总、找这个会话里发过的东西时，把那段原文给她看，不靠记忆瞎答。

11-03 琴酒让她"从 e8z3x2d2K 开始收集群里发过的所有密令"，她只凭印象说"就这一条"，其实还有两条。
原文从长期记忆的 turns 表取（只记允许记忆的会话）；对方原话里有一长串字母数字（密令、单号）
并且记录里出现过，就从第一次出现那条开始，否则取最近 DAYS 天。
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

import xiaoqi_memory as memory

# "收集下群里发过的所有密令""翻一下聊天记录""群里都发过哪些链接"
ASK = re.compile(
    r"(?:收集|汇总|整理|统计|列一?下|列出|翻一?下|翻翻|翻一翻|找一?下|找找|找一找|查一?下|数一?下)"
    r"[^。？?！!\n]{0,24}(?:发过|说过|聊过|提过|群里|群聊|聊天|记录|消息)|"
    r"(?:群里|聊天记录|记录里)[^。？?！!\n]{0,12}(?:发过|说过|聊过|提过)[^。？?！!\n]{0,12}"
    r"(?:哪些|什么|所有|全部|几个|几条|多少)"
)
_ANCHOR = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{6,}(?![A-Za-z0-9])")
_XML = re.compile(r"<[^>]*>")
DAYS = 3
MAX_LINES = 240
LINE_CHARS = 90


def wanted(text: str) -> bool:
    return bool(ASK.search(str(text or "")))


def _rows(c, chat, text, now):
    where, args = (
        "chat=? AND stamp>=?",
        (chat, (now - timedelta(days=DAYS)).isoformat(timespec="seconds")),
    )
    span = f"最近 {DAYS} 天"
    for token in _ANCHOR.findall(str(text or "")):
        first = c.execute(
            "SELECT MIN(id) FROM turns WHERE chat=? AND body LIKE ?", (chat, f"%{token}%")
        ).fetchone()[0]
        if first is not None:
            where, args = "chat=? AND id>=?", (chat, first)
            span = f"从「{token}」第一次出现那条到现在"
            break
    sql = "SELECT role,body,sender,stamp FROM turns WHERE " + where
    latest = c.execute(sql + " ORDER BY id DESC LIMIT ?", (*args, MAX_LINES + 1)).fetchall()
    if len(latest) <= MAX_LINES:
        return latest[::-1], span
    first = c.execute(sql + " ORDER BY id LIMIT 1", args).fetchone()
    return [
        first,
        *reversed(latest[: MAX_LINES - 1]),
    ], span + "的节选（中间有省略，只能汇总可见片段）"


def excerpt(
    chat: str, text: str, sender: str = "", now: datetime | None = None, name_of=None
) -> str:
    """给模型的【聊天记录原文】；这个会话不让记、或者一条都没有返回空串。
    name_of(wxid) 给说话人的称呼，默认按群名片查。"""
    chat = str(chat or "")
    if not chat or not memory.enabled(chat, sender):
        return ""
    now = now or datetime.now()
    with memory.connect() as c:
        rows, span = _rows(c, chat, text, now)
    if not rows:
        return ""
    name_of = name_of or _namer(chat)
    lines = []
    for role, body, who, stamp in rows:
        said = re.sub(r"\s+", " ", _XML.sub(" ", str(body or ""))).strip()[:LINE_CHARS]
        if said:
            label = "你自己" if role == "assistant" else name_of(who)
            lines.append(f"{str(stamp)[5:16].replace('T', ' ')} {label}：{said}")
    return (
        f"【聊天记录原文】对方要你从聊天记录里找、收集东西。下面是这个会话{span}的原文"
        "（每行：时间 说话人：内容），只按这里有的答：要列的逐条列全，别漏，也别编；"
        "这里找不到就说这段里没找到。\n" + "\n".join(lines)
    )


def _namer(chat):
    import xiaoqi_social_graph as social_graph
    import xiaoqi_wechat_db as wechat_db

    db = wechat_db.current()
    owner = memory._config_value("owner_wxid")
    cache = {}

    def name(wxid):
        if wxid not in cache:
            value = ""
            if wxid and wxid == owner:
                value = "琴酒"
            elif wxid:
                try:
                    value = social_graph.get_member_name(chat, wxid, db=db) or ""
                except Exception:  # noqa: BLE001  认不出就用编号
                    value = ""
            if not value or value == wxid or value.startswith("wxid_"):
                value = f"群友{len(cache) + 1}"
            cache[wxid] = value.replace("🔥", "火")
        return cache[wxid]

    return name
