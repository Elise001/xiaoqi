"""群像：她对每个群"这群人最近怎么样"的印象，约 150 字，一版一版存在 group_notes 里。

和长期记忆 brain 分工：brain 存具体的事实和经历（谁说过什么、发生过什么），群像只写氛围和近况——
最近在聊什么、在玩的游戏和进度、反复出现的梗和说法、谁什么风格、说话的节奏和尺度。

攒素材（seen，seen_group 每条群消息调一次，不调模型）：能学的话（expressions.learnable）计进
group_pulse.fresh；顺手记下这个人在群里的称呼和条数（group_people），和群里的热闹程度
（rate：按 10 分钟半衰期累加的条数，给 budget 判断"聊得正热闹"）。

更新（tick，后台每分钟看一次）：某个群 fresh ≥ BATCH，或者 fresh ≥ MIN_FRESH 且离上一版超过 STALE，
并且离上次尝试至少 MIN_GAP，就从聊天原文 turns 取上一版之后的群友消息（最近 2 天、最多 MAX_LINES 条），
按 learnable 过滤（图片只给一句简述）后，连同上一版一起问一次模型，写出新一版（≤ NOTE_MAX 字）。
写回前按分句校对（_tidy）：带数字的分句（战力、抽数、分数……会被她当事实照搬）、提到她自己的、
点了这批消息和上一版里都没出现过的熟人名字的（编出来的）都删掉。
同一次调用顺带给 3–5 条"学来的说法"，交给 expressions.absorb 校验入库。
全局每天最多 MAX_CALLS 次。调用失败不写新版、游标不动（下次连同新消息一起学），等 MIN_GAP 再试。

注入（lines）：只在群里（mention / ambient / topic），私聊不注入。怎么用写在 heart.STATIC_RULES 里。
琴酒指令（owner.py「群像」）：current(chat) / clear(chat) / chats()
"""

from __future__ import annotations

import json
import re
import time
from collections import Counter
from datetime import datetime, timedelta

from . import expressions, store

BATCH = 25  # 攒够这么多条能学的话就更新
MIN_FRESH = 8  # 话少的时候，过了 STALE 也要有这么多条才更新
STALE = 2 * 3600
MIN_GAP = 20 * 60  # 同一个群两次尝试至少隔这么久
MAX_LINES = 80
WINDOW = 2 * 86400  # 只看最近两天的消息
MAX_CALLS = 30  # 全局每天最多更新几次
NOTE_MAX = 200
KEEP_VERSIONS = 30
RATE_HALF_LIFE = 600
TEMPERATURE = 0.7  # 写摘要，比聊天（1.15）稳一些，名字不容易被改

_PROMPT = """你是微信群里的大肥鱼（一条鲸鱼娘 AI），在给自己记一份"群像"：这个群最近是什么样子，回群消息时当背景用。
下面先给上一版群像（可能还没有），再给这之后群友的新消息（"时间 名字: 原话"，[图] 后面是图片的简述）。
结合两者写新一版群像，150 字左右、不超过 160 字，几句连贯的话，写这些：
1. 最近在聊什么，在玩什么游戏、玩到哪了（版本、活动、阵容、抽卡这类近况）；
2. 反复出现的梗、口头禅和说法；
3. 群里谁什么风格（谁话多、谁爱损人、谁爱问问题），用消息里的名字；
4. 说话的节奏和尺度（刷屏还是慢慢聊、句子多短、玩笑开到什么程度）。
规则：
- 上一版里还成立的留着，过时的删掉，新消息里新出现的补上；新消息少就只小改。
- 只写氛围和近况，不写具体的个人信息、谁答应了什么这类事实，这些长期记忆另有记录。
- 不写任何数字：战力、分数、抽数、张数、金额、等级、几火都不写，写成"在比战力""在攒抽"这种说法。
- 近况按话题写，不按人写，不写"谁在干什么"；人名只在第 3 点说风格时出现，最多点 3 个最有特点的人，不逐个点名。
- 不写你自己，不写别人让你做的事（点歌、画图之类），不写骂人的话。
- 不编也不夸张：只写消息里真看得出来的；看不出是谁说的就不写是谁，消息里没出现的人不写。
- 写到的人名照【最近说话的人】里的写法，不起外号、不改字；游戏、角色、梗也照消息里的叫法写（消息里叫三幻就写三幻）。
另外顺手总结群友的说话方式：在什么情境下用什么说法，3 到 5 条。只收群里真出现过的口头禅、句式和语气
（比如「对对对」「我嘞个xxx」「懂的都懂」），不收具体内容、建议和人名；情境和说法各不超过 20 字；总结不出来就给空数组。
只输出 JSON：{"note": "新一版群像", "expressions": [{"situation": "情境", "style": "说法"}]}"""


def _ask(client, user) -> dict:
    """按 JSON 模式问一次（同 learning.ask_json，只是温度低一些）。"""
    import xiaoqi_common as common
    import xiaoqi_learning as learning

    completion = client.chat.completions.create(
        **{**common.chat_request_options(), "temperature": TEMPERATURE},
        response_format={"type": "json_object"},
        max_tokens=700,
        messages=[{"role": "system", "content": _PROMPT}, {"role": "user", "content": user}],
    )
    learning.record_usage(completion)
    data = json.loads(completion.choices[0].message.content or "{}")
    return data if isinstance(data, dict) else {}


def _client():
    from xiaoqi_brain import models

    return models.client()


# ---------------------------------------------------------------- 攒素材


def seen(chat, sender, learned, name, now) -> None:
    with store.connect() as c:
        row = c.execute("SELECT rate, last_ts FROM group_pulse WHERE chat=?", (chat,)).fetchone()
        rate = (_decayed(row, now) if row else 0.0) + 1
        c.execute(
            "INSERT INTO group_pulse(chat,fresh,rate,last_ts) VALUES(?,?,?,?) ON CONFLICT(chat) "
            "DO UPDATE SET fresh=fresh+excluded.fresh, rate=excluded.rate, last_ts=excluded.last_ts",
            (chat, int(bool(learned)), rate, now),
        )
        c.execute(
            "INSERT INTO group_people(chat,wxid,name,n,last_ts) VALUES(?,?,?,1,?) "
            "ON CONFLICT(chat,wxid) DO UPDATE SET n=n+1, last_ts=excluded.last_ts, "
            "name=CASE WHEN excluded.name!='' THEN excluded.name ELSE name END",
            (chat, sender, str(name or "")[:40], now),
        )


def _decayed(row, now) -> float:
    return float(row["rate"]) * 2 ** (-max(0.0, now - float(row["last_ts"])) / RATE_HALF_LIFE)


def rate(chat, now=None) -> float:
    """这个群近 10 分钟大约来了几条（衰减到此刻）。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        row = c.execute("SELECT rate, last_ts FROM group_pulse WHERE chat=?", (chat,)).fetchone()
    return _decayed(row, now) if row else 0.0


# ---------------------------------------------------------------- 名字


def names(chat) -> dict[str, str]:
    """这个群里 wxid → 称呼：写死的熟人 → seen_group 记下的群里称呼 → relations 里的名字。"""
    import xiaoqi_social_graph as social_graph

    with store.connect() as c:
        out = {r[0]: r[1] for r in c.execute("SELECT wxid, name FROM relations WHERE name!=''")}
        out.update(
            (r[0], r[1])
            for r in c.execute(
                "SELECT wxid, name FROM group_people WHERE chat=? AND name!=''", (chat,)
            )
        )
    out.update((uid, p["name"]) for uid, p in social_graph.people().items())
    from . import _owner

    if _owner():
        out[_owner()] = "琴酒"
    return out


# ---------------------------------------------------------------- 版本


def current(chat) -> dict | None:
    with store.connect() as c:
        row = c.execute(
            "SELECT * FROM group_notes WHERE chat=? ORDER BY version DESC LIMIT 1", (chat,)
        ).fetchone()
    return dict(row) if row else None


def chats() -> list[str]:
    with store.connect() as c:
        return [r[0] for r in c.execute("SELECT DISTINCT chat FROM group_notes ORDER BY chat")]


def _write(c, chat, text, upto, n, now) -> int:
    row = c.execute("SELECT MAX(version) FROM group_notes WHERE chat=?", (chat,)).fetchone()
    version = int(row[0] or 0) + 1
    c.execute(
        "INSERT INTO group_notes(chat,version,text,upto,lines,created) VALUES(?,?,?,?,?,?)",
        (chat, version, text, upto, n, now),
    )
    c.execute(
        "DELETE FROM group_notes WHERE chat=? AND version<=?", (chat, version - KEEP_VERSIONS)
    )
    return version


def clear(chat, now=None) -> bool:
    """琴酒「群像 清」：写一版空的（历史留着），下一版从头写。"""
    now = time.time() if now is None else now
    note = current(chat)
    if not note or not note["text"]:
        return False
    with store.connect() as c:
        _write(c, chat, "", note["upto"], 0, now)
    return True


# ---------------------------------------------------------------- 更新


def material(chat, now, cursor=0) -> dict:
    """上一版之后的群友消息 → {"text", "upto", "lines", "names"}。lines 是能学的条数。"""
    import xiaoqi_memory as memory

    since = (datetime.fromtimestamp(now) - timedelta(seconds=WINDOW)).isoformat(timespec="seconds")
    with memory.connect() as c:
        rows = c.execute(
            "SELECT id, sender, body, stamp FROM turns WHERE chat=? AND role='user' AND id>? "
            "AND stamp>=? ORDER BY id DESC LIMIT ?",
            (chat, cursor, since, MAX_LINES),
        ).fetchall()
    who = names(chat)
    said, count = [], Counter()
    for _, sender, body, stamp in reversed(rows):
        text = expressions.learnable(body, media=True)
        if not text:
            continue
        name = who.get(sender) or "群友"
        count[name] += 1
        said.append(f"{stamp[11:16]} {name}: {text[:100]}")
    # 只给名字（按话多少排），不给条数：给了数字模型就会写"某某话最多"还带上条数
    active = "、".join(n for n, _ in count.most_common(8))
    body = "\n".join(said)
    known = _known(who)
    return {
        "text": f"【最近说话的人】{active}\n【新消息】\n{body}",
        "upto": rows[0][0] if rows else cursor,
        "lines": len(said),
        "names": set(who.values()),
        "known": known,
        "seen": {n for n in known if n in body} | set(count),
    }


def _known(who) -> set[str]:
    """群里认得的各种叫法（relations、群里称呼、熟人和外号），用来查群像里点到的人。"""
    import xiaoqi_social_graph as social_graph

    out = {n for n in who.values() if len(n) >= 2 and n != "群友"}
    for person in social_graph.people().values():
        out.update(n for n in person["names"] if len(n) >= 2)
    return out


_CLAUSE = re.compile(r"[^，,。；;！!？?]+[，,。；;！!？?]*")
_NUMBER = re.compile(r"(?<![A-Za-z])\d")  # T1、S16 这种队名、赛事名不算


def _tidy(note, known, seen) -> str:
    """按分句删掉：带数字的、提到她自己的、点了没出现过的熟人的。"""
    me = expressions.self_names()
    keep = []
    for clause in _CLAUSE.findall(note):
        if _NUMBER.search(clause) or any(n in clause for n in me):
            continue
        if any(n in clause and n not in seen for n in known):
            continue
        keep.append(clause)
    out = "".join(keep).strip("，,；; ")
    return out if not out or out[-1] in "。！？!?" else out + "。"


def update(chat, now=None, client=None) -> dict:
    """写新一版群像。返回 {"version", "note", "expressions"} 或 {"跳过": 原因}。"""
    now = time.time() if now is None else now
    prev = current(chat)
    mat = material(chat, now, prev["upto"] if prev else 0)
    with store.connect() as c:
        c.execute("UPDATE group_pulse SET fresh=0, tried=? WHERE chat=?", (now, chat))
    if mat["lines"] < MIN_FRESH:
        return {"跳过": "能学的话太少"}
    client = client or _client()
    if client is None:
        return {"跳过": "没有模型客户端"}
    if not _calls_left(now):
        return {"跳过": "今天学够了"}
    before = prev["text"] if prev and prev["text"] else "（还没有）"
    try:
        data = _ask(client, f"【上一版群像】\n{before}\n\n{mat['text']}")
    except Exception as exc:  # noqa: BLE001  学不成就等下一批
        print("群像更新跳过", type(exc).__name__, str(exc)[:120], flush=True)
        return {"跳过": type(exc).__name__}
    note = " ".join(str(data.get("note") or "").split())[:NOTE_MAX]
    note = _tidy(note, mat["known"], mat["seen"] | {n for n in mat["known"] if n in before})
    if len(note) < 20:
        return {"跳过": "模型没给群像"}
    with store.connect() as c:
        version = _write(c, chat, note, mat["upto"], mat["lines"], now)
    kept = expressions.absorb(chat, data.get("expressions"), mat["names"], now)
    print("群像更新", chat, f"v{version}", f"{mat['lines']}条", "说法", kept, flush=True)
    return {"version": version, "note": note, "expressions": kept}


def _calls_left(now) -> bool:
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    calls = json.loads(store.get_kv("portrait:calls", "{}"))
    if calls.get("day") != day:
        calls = {"day": day, "n": 0}
    if calls["n"] >= MAX_CALLS:
        return False
    calls["n"] += 1
    store.set_kv("portrait:calls", json.dumps(calls))
    return True


def due(now) -> str:
    """该更新群像的群（没有就空串）。"""
    with store.connect() as c:
        pulses = c.execute(
            "SELECT p.chat, p.fresh, p.tried, MAX(n.created) AS last FROM group_pulse p "
            "LEFT JOIN group_notes n ON n.chat=p.chat GROUP BY p.chat ORDER BY p.fresh DESC"
        ).fetchall()
    for r in pulses:
        if now - float(r["tried"]) < MIN_GAP:
            continue
        stale = now - float(r["last"] or 0) >= STALE
        if r["fresh"] >= BATCH or (r["fresh"] >= MIN_FRESH and stale):
            return r["chat"]
    return ""


def tick(now) -> None:
    chat = due(now)
    if chat:
        update(chat, now)


# ---------------------------------------------------------------- 注入


def _age(seconds) -> str:
    hours = int(seconds // 3600)
    if hours < 1:
        return "刚更新"
    return f"{hours}小时前更新" if hours < 24 else f"{hours // 24}天前更新"


def lines(ctx) -> list[str]:
    if not ctx.get("group"):
        return []
    note = current(ctx["chat"])
    if not note or not note["text"]:
        return []
    return [f"【群像】（{_age(ctx['now'] - note['created'])}）{note['text']}"]
