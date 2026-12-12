"""口癖刹车：她自己最近老说的 3–6 字片段，比群友多用太多就提醒这轮别用。不调模型。这是唯一的防复读块。

统计（tick：每天 04:00 以后算一次；进程起来后第一次 tick 先算一次）：
近 7 天她发出的回复 vs 同期别人发来的消息，都从聊天原文 xiaoqi_memory.turns 读。
- 她的回复里去掉程序模板（点歌回执、早报、提醒、"画好啦"、状态卡…）和方括号开头的作品记录
  （"[我唱了…]""[我画了一张图：…]"，约定 C5），那些不是她自己说的话。
- 片段只取 3–6 个汉字（或 3 个以上字母），按"出现在几条里"计；还要在 ≥2 个会话里都出现过，
  只在一个群里反复出现的多半是那个群正在聊的话题本身。
- 不算口癖：人名和实体名（relations、群里见过的称呼、写死的熟人和外号、她自己的名字、brain 图谱里的
  实体）、全由虚字和停用词拼成的（"反正我""这次就"）。
- 她用了 ≥ MIN_MINE 条、她的比例（按字数归一）是别人的 ≥ RATIO 倍 → 禁 BAN_DAYS 天。
  包含关系的片段只留一个；禁过的片段解禁后只数禁令开始之后的用量，不会因为 7 天窗口里的旧账马上又禁。

注入（lines）："【最近老说】本鱼、显存里翻"，没在禁的就不出这一行。怎么用写在 heart.STATIC_RULES 里，
被挑错时的固定套话（我认、认了、是我的锅）也在那里常驻提醒。只提醒，不拦截发送。
另看本会话近 1 小时的最近 10 条回复，同一说法出现 3 次时提示别再主动绕回去；当前话题需要时仍可用。

琴酒指令（owner.py「口癖」）：listing() / ban(phrase, days=BAN_DAYS) / unban(phrase)
回放：scan(mine, others, names) 纯函数，mine 是 [(会话, 她的回复)]，返回超标片段。
"""

from __future__ import annotations

import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from . import body, store
from .expressions import clean, self_names

MIN_MINE = 6
MIN_CHATS = 2
RATIO = 5.0
BAN_DAYS = 3
WINDOW = 7 * 86400
SCAN_HOUR = 4
TOP = 8
LOCAL_WINDOW = 3600
LOCAL_REPLIES = 10
LOCAL_MIN = 3

_SEG = re.compile(r"[一-鿿]{3,}|[a-z]{3,}")
# 全由这些虚字/代词拼成的片段（"就是了""我还要"）不算口癖：群友消息短、样本小，比不出来
_FUNCTION = set(
    "我你他她它们这那哪谁是的了在有不就也都还要会能想说个一么吗吧呢啊呀哦嘛没很太真好让给把被"
    "和跟对从到来去上下里出过着得地之所以但而又再才先刚已经可种事儿边回条位些点么样多少几第"
    "怎什为自己别其实倒正问看做弄拿用"
)
# 停用词：去掉这些和虚字以后什么都不剩的片段不算（"反正我""这次就""收到了"）
STOP = (
    "反正",
    "这次",
    "说法",
    "收到",
    "我记",
    "老大",
    "不敢",
    "知道",
    "一下",
    "感觉",
    "时候",
    "现在",
)
# 程序替她发的模板回复和作品记录
_TEMPLATE = re.compile(
    r"^\[(?!\[)|^【|^收到《|^收到！这就唱|^曲库里还没有|^画好啦|^视频我不做了|^收到！本鱼去显存|"
    r"^新闻速览（|^早安～今天的新闻|^提醒你：|^这张引用图暂时没取到"
)

_NEXT_CHECK = 0.0


def _trivial(g) -> bool:
    for w in STOP:
        g = g.replace(w, "")
    return set(g) <= _FUNCTION


def _grams(text, names=None) -> set[str]:
    text = clean(text).casefold()
    if names:
        text = names.sub(" ", text)  # 名字把句子断开，"小火就是"不会剩下"火就是"
    out = set()
    for seg in _SEG.findall(text):
        if seg.isascii():
            out.add(seg)
            continue
        for n in range(3, 7):
            out.update(seg[i : i + n] for i in range(len(seg) - n + 1))
    return {g for g in out if not _trivial(g)}


def scan(mine, others, names=(), min_mine=MIN_MINE, ratio=RATIO, top=TOP):
    """[(片段, 她用了几条, 别人每千字几次, 倍数)]，按 条数×倍数 从大到小，最多 top 个。

    mine 是 [(会话, 她的回复)]，others 是别人的话。频率按字数归一（她一条四十来字，群友一条七八个字，
    按条数比会把虚词都比出来）。names 里的名字先从句子里挖掉，不会成为片段的一部分。
    """
    names = sorted({n.casefold() for n in names if len(n) >= 2}, key=len, reverse=True)
    cut = re.compile("|".join(map(re.escape, names))) if names else None
    mine_c, chats = Counter(), defaultdict(set)
    for chat, text in mine:
        for g in _grams(text, cut):
            mine_c[g] += 1
            chats[g].add(chat)
    others_c = Counter(g for t in others for g in _grams(t, cut))
    chars_mine = max(1, sum(len(clean(t)) for _, t in mine))
    chars_others = max(1, sum(len(clean(t)) for t in others))
    hits = {}
    for g, n in mine_c.items():
        if n < min_mine or len(chats[g]) < MIN_CHATS:
            continue
        r = (n / chars_mine) / ((others_c[g] + 0.5) / chars_others)
        if r >= ratio:
            hits[g] = (n, round(1000 * others_c[g] / chars_others, 2), round(r, 1))
    # 长的能解释短的（次数差不多）就去掉短的；短的明显更常见就去掉长的
    for g in sorted(hits, key=len, reverse=True):
        for s in [s for s in hits if s != g and s in g]:
            if hits[s][0] <= hits[g][0] * 1.25:
                hits.pop(s)
    for g in sorted(hits, key=len, reverse=True):
        if any(s != g and s in g and hits[s][0] > hits[g][0] * 1.25 for s in hits):
            hits.pop(g)
    ranked = sorted(hits.items(), key=lambda kv: -kv[1][0] * kv[1][2])[:top]
    return [(g, *v) for g, v in ranked]


def recent_repetitions(chat, speaker, now):
    """只看本会话近一小时的回复，提醒短时间内反复提起的说法。"""
    import xiaoqi_memory as memory

    if not chat or not memory.enabled(chat, speaker):
        return []
    start = datetime.fromtimestamp(now - LOCAL_WINDOW).isoformat(timespec="seconds")
    end = datetime.fromtimestamp(now).isoformat(timespec="seconds")
    with memory.connect() as c:
        rows = c.execute(
            "SELECT body FROM turns WHERE chat=? AND role='assistant' AND stamp>=? AND stamp<=? "
            "ORDER BY stamp DESC,id DESC LIMIT 20",
            (str(chat), start, end),
        ).fetchall()
    replies = [body for (body,) in rows if not _TEMPLATE.search(body.strip())][:LOCAL_REPLIES]
    if len(replies) < LOCAL_MIN:
        return []
    known = sorted({n.casefold() for n in names() if len(n) >= 2}, key=len, reverse=True)
    cut = re.compile("|".join(map(re.escape, known))) if known else None
    counts = Counter(g for body in replies for g in _grams(body, cut))
    repeated = sorted(
        ((g, n) for g, n in counts.items() if n >= LOCAL_MIN),
        key=lambda item: (-item[1], -len(item[0]), item[0]),
    )
    picked = []
    for phrase, _ in repeated:
        if not any(phrase in old or old in phrase for old in picked):
            picked.append(phrase)
        if len(picked) == 3:
            break
    return picked


def lines(ctx):
    now = ctx.get("now") or time.time()
    with store.connect() as c:
        rows = c.execute(
            "SELECT phrase FROM catchphrases WHERE ban_until>? ORDER BY mine_7d DESC LIMIT 5",
            (now,),
        ).fetchall()
    result = ["【最近老说】" + "、".join(r[0] for r in rows)] if rows else []
    repeated = recent_repetitions(ctx.get("chat", ""), ctx.get("speaker", ""), now)
    if repeated:
        result.append("【本场刚重复】" + "、".join(repeated))
    return result


def tick(now):
    global _NEXT_CHECK
    if now < _NEXT_CHECK:
        return
    _NEXT_CHECK = now + 600
    t = datetime.fromtimestamp(now)
    day = t.strftime("%Y-%m-%d")
    done = store.get_kv("catch:day")
    if done == day or (done and t.hour < SCAN_HOUR):
        return
    store.set_kv("catch:day", day)
    refresh(now)


def _turns(now):
    import xiaoqi_memory as memory

    since = (datetime.fromtimestamp(now) - timedelta(seconds=WINDOW)).isoformat(timespec="seconds")
    with memory.connect() as c:
        rows = c.execute(
            "SELECT chat, role, body, stamp FROM turns WHERE stamp>=?", (since,)
        ).fetchall()
    mine = [
        (datetime.fromisoformat(s).timestamp(), chat, b)
        for chat, r, b, s in rows
        if r == "assistant" and not _TEMPLATE.search(b.strip())
    ]
    return mine, [b for _, r, b, _ in rows if r == "user"]


def names() -> set[str]:
    """不算口癖的名字：认识的人、群里见过的称呼、她自己、brain 图谱里的实体。"""
    import xiaoqi_social_graph as social_graph

    with store.connect() as c:
        out = {r[0] for r in c.execute("SELECT name FROM relations WHERE name!=''")}
        out |= {r[0] for r in c.execute("SELECT name FROM group_people WHERE name!=''")}
    out |= {n for p in social_graph.people().values() for n in p["names"]}
    out |= self_names()
    out |= {r[0] for r in body._brain("SELECT name FROM entities")}
    return out


def refresh(now=None):
    """按近 7 天聊天原文重算并下禁令，返回这次超标的片段（scan 的格式）。"""
    now = time.time() if now is None else now
    mine, others = _turns(now)
    hits = scan([(chat, b) for _, chat, b in mine], others, names())
    with store.connect() as c:
        bans = dict(c.execute("SELECT phrase, ban_until FROM catchphrases").fetchall())
        for phrase, n, rate, ratio in hits:
            until = bans.get(phrase, 0)
            if until > now:
                banned = True  # 还在禁着，不续
            else:
                start = until - BAN_DAYS * 86400 if until else 0
                n = sum(phrase in b for ts, _, b in mine if ts >= start) if until else n
                banned = n >= MIN_MINE
            c.execute(
                "INSERT INTO catchphrases(phrase,mine_7d,others_rate,ratio,ban_until,updated) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(phrase) DO UPDATE SET mine_7d=excluded.mine_7d,"
                " others_rate=excluded.others_rate, ratio=excluded.ratio, updated=excluded.updated,"
                " ban_until=excluded.ban_until",
                (
                    phrase,
                    n,
                    rate,
                    ratio,
                    until if until > now else now + BAN_DAYS * 86400 if banned else until,
                    now,
                ),
            )
        c.execute(
            "DELETE FROM catchphrases WHERE ban_until<? AND updated<?",
            (now - 30 * 86400, now - 86400),
        )
    return hits


def listing():
    with store.connect() as c:
        return [
            dict(r)
            for r in c.execute(
                "SELECT phrase, mine_7d, others_rate, ratio, ban_until FROM catchphrases "
                "ORDER BY ban_until DESC, mine_7d DESC"
            )
        ]


def ban(phrase, days=BAN_DAYS, now=None):
    now = time.time() if now is None else now
    with store.connect() as c:
        c.execute(
            "INSERT INTO catchphrases(phrase,ban_until,updated) VALUES(?,?,?) "
            "ON CONFLICT(phrase) DO UPDATE SET ban_until=excluded.ban_until, updated=excluded.updated",
            (str(phrase).strip(), now + days * 86400, now),
        )


def unban(phrase) -> bool:
    with store.connect() as c:
        return bool(
            c.execute(
                "UPDATE catchphrases SET ban_until=0 WHERE phrase=?", (str(phrase).strip(),)
            ).rowcount
        )
