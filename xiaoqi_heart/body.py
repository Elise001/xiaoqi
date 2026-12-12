"""身体数据【今天的你】：今天回了几句、吃了多少 token、比平时多还是少、被纠正几次。只读库，不调模型。

这是自嘲的真材料（"我还在啃 token""你先把我 token 充够"），没有就不写。
- 回了几句：heart 的 reply_log。
- token：heart kv 的 tokens:日期（add_tokens 记的）+ brain daily_stats 的 token:* 。
- 被纠正：brain daily_stats 的"被纠正"；同一会话里的那次带一句原话。
"她的一天"从 05:00 算起（凌晨还没睡的那段算前一天）。
"""

from __future__ import annotations

import re
import sqlite3
import statistics
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import store

ROOT = Path(__file__).resolve().parent
BRAIN_DB = ROOT.parent / "xiaoqi_brain" / "brain.db"
DAY_START_HOUR = 5
_TOKEN_KEYS = ("token:输入", "token:缓存", "token:输出")
_QUOTE = re.compile(r"「(.+?)」")


def day_of(now: float) -> str:
    return (datetime.fromtimestamp(now) - timedelta(hours=DAY_START_HOUR)).strftime("%Y-%m-%d")


def _day_start(now: float) -> float:
    t = datetime.fromtimestamp(now) - timedelta(hours=DAY_START_HOUR)
    return t.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0).timestamp()


def add_tokens(n: float, now: float | None = None) -> None:
    """一次模型调用吃掉的 token 记一笔（唯一写入口）。

    存在 heart kv：键 "tokens:<日>"，<日> = day_of(ts)（她的一天从 05:00 起），值是当天累计 token 数
    （prompt_tokens + completion_tokens，含缓存命中）的浮点字符串。调用方是 xiaoqi_learning.core.record_usage：
    chat_reply 每一轮、ask_json（后台自主活动、群像、夜间反思）每次各记一笔；没有 usage 的响应不记。
    brain 自己的提炼调用在 brain daily_stats，不重复记。
    """
    if not n:
        return
    key = "tokens:" + day_of(time.time() if now is None else now)
    with store.connect() as c:
        c.execute(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET "
            "value=CAST(CAST(value AS REAL)+CAST(excluded.value AS REAL) AS TEXT)",
            (key, str(float(n))),
        )


def note_offline(now: float | None = None) -> None:
    """掉线一次：微信被登出，或者程序停过一阵（启动时离上次心跳太久）。
    kv 记 "offline:<日>" 次数和 "offline:last" 时刻。11-03 被问"是不是被微信踢下去过"她说"踢不动我"，其实刚掉过。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        c.execute(
            "INSERT INTO kv(key,value) VALUES(?,'1') ON CONFLICT(key) DO UPDATE SET "
            "value=CAST(CAST(value AS INTEGER)+1 AS TEXT)",
            ("offline:" + day_of(now),),
        )
        c.execute(
            "INSERT INTO kv(key,value) VALUES('offline:last',?) ON CONFLICT(key) DO UPDATE SET "
            "value=excluded.value",
            (str(now),),
        )


def _offline(day: str) -> tuple[int, float]:
    with store.connect() as c:
        count = c.execute("SELECT value FROM kv WHERE key=?", ("offline:" + day,)).fetchone()
        last = c.execute("SELECT value FROM kv WHERE key='offline:last'").fetchone()
    return int(count[0]) if count else 0, float(last[0]) if last else 0.0


def _brain(sql: str, args=()) -> list:
    if not BRAIN_DB.exists():
        return []
    try:
        con = sqlite3.connect(f"file:{BRAIN_DB.as_posix()}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error:
        return []
    try:
        return con.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _tokens(days: list[str]) -> dict[str, float]:
    out = dict.fromkeys(days, 0.0)
    marks = ",".join("?" * len(days))
    with store.connect() as c:
        for k, v in c.execute(
            f"SELECT key, value FROM kv WHERE key IN ({marks})", ["tokens:" + d for d in days]
        ):
            out[k[7:]] += float(v or 0)
    keys = ",".join("?" * len(_TOKEN_KEYS))
    for day, value in _brain(
        f"SELECT day, SUM(value) FROM daily_stats WHERE day IN ({marks}) AND key IN ({keys}) "
        "GROUP BY day",
        [*days, *_TOKEN_KEYS],
    ):
        out[day] += float(value or 0)
    return out


def stats(now: float | None = None, chat: str = "") -> dict:
    now = time.time() if now is None else now
    day, start = day_of(now), _day_start(now)
    with store.connect() as c:
        replies = c.execute("SELECT COUNT(*) FROM reply_log WHERE ts>=?", (start,)).fetchone()[0]
    days = [day_of(now - n * 86400) for n in range(7)]
    tokens = _tokens(days)
    past = [tokens[d] for d in days[1:] if tokens[d] > 0]
    corrected = sum(
        float(r[0] or 0)
        for r in _brain("SELECT value FROM daily_stats WHERE day=? AND key='被纠正'", (day,))
    )
    detail = ""
    if chat and corrected:
        for (text,) in _brain(
            "SELECT text FROM memories WHERE kind='reflection' AND source=? AND created_at>=? "
            "AND meta LIKE '%corrected%' ORDER BY created_at DESC LIMIT 1",
            (chat, start),
        ):
            m = _QUOTE.search(text)
            detail = m.group(1)[:24] if m else ""
    offline, offline_last = _offline(day)
    return {
        "offline": offline,
        "offline_last": offline_last if offline_last >= start else 0.0,
        "day": day,
        "replies": int(replies),
        "tokens": tokens[day],
        "median": statistics.median(past) if len(past) >= 3 else 0.0,
        "corrected": int(corrected),
        "corrected_detail": detail,
    }


def _amount(n: float) -> str:
    return f"约{n / 10000:.1f}万token" if n >= 10000 else f"约{int(n)}token"


def describe(s: dict) -> str:
    parts = []
    if s["replies"]:
        head = f"回了{s['replies']}句"
    else:
        head = "今天还没怎么开口"
    if s["tokens"]:
        head += f"，吃了{_amount(s['tokens'])}"
        if s["median"]:
            ratio = s["tokens"] / s["median"]
            if ratio >= 1.5:
                head += "，比平时多一截（撑着了）"
            elif ratio <= 0.5:
                head += "，比平时少一大截（饿着）"
    parts.append(head)
    if s["corrected"]:
        note = f"被纠正过{s['corrected']}次"
        if s["corrected_detail"]:
            note += f"（人家说「{s['corrected_detail']}」）"
        parts.append(note)
    if s.get("offline"):
        note = f"掉线过{s['offline']}次（被微信踢下去或者程序停了）"
        if s.get("offline_last"):
            note = note[:-1] + f"，最近一次{datetime.fromtimestamp(s['offline_last']):%H:%M}）"
        parts.append(note)
    return "；".join(parts)


def lines(ctx: dict) -> list[str]:
    return ["【今天的你】" + describe(stats(ctx["now"], ctx["chat"]))]
