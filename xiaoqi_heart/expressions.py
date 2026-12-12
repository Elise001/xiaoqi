"""学来的说法：群友在什么情境下用什么说法，回复时挑 2–3 条给她参考；外加本群真人短句当长短语气样本。

借 MaiBot learn_style 的格式："当「情境」时，可以「说法」"，各 ≤20 字。

素材过滤 learnable()（群像 portrait 和这里共用）：只要群友自己打的字（引用块、XML、链接、@、表情去掉）；
冲她下的指令（点歌、生成、画、出列、用语音…）、@她或提到她的、带敌意词的整句不学。
她自己的话本来就不在素材里（只读群友的消息）。

学习：群像每更新一次（portrait.tick，约每 25 条能学的话一次），同一次模型调用顺带给 3–5 条说法，
交给 absorb() 校验入库：
- 情境/说法 2–20 字；不含人名（本群见过的人、relations 里的名字、她自己的名字）、@、敌意词；
  说法本身不能是冲她下的指令；在她自己最近的回复里出现过的不算学来的。
- 同一群里同一说法再出现就 count+1；count≥2 自动 active。
- 每天清一次（tick）：30 天没再出现、也没被用过的 count=1 条目删掉；每群最多 KEEP 条。

样本：seen_group 每来一条能学的 4–20 字中文短句就存进 samples，每群留 SAMPLES 条。
冲她说的不算这个群平时的说话方式，不存：@她/提到她的（learnable 已经去掉）、问她能不能做什么的
（"你能联网吗""你有表情包吗"）、她在这个群刚说完 TO_HER_AFTER 秒内带"你"的（多半是在回她）。

注入（lines）：正事轮不注入。候选只取 active 的（本群的，加别的群的）；
权重 = min(count,5) ×（1 + 2×与这句话的字面重合数）×（别的群 0.5）×（30 分钟内用过 0.2），
不放回抽 2 条（重合的有 3 条以上就 3 条），抽中的记 last_used。
群里再附 4 条本群 samples；私聊不给（不把群友原话带出群）。怎么用写在 heart.STATIC_RULES 里。

琴酒指令（owner.py「说法」）：listing(chat="", limit=20) / reject(eid)
"""

from __future__ import annotations

import random
import re
import time
from datetime import datetime

from xiaoqi_common import text_terms

from . import store

SAMPLES = 120
KEEP = 200

# 只留对方自己打的字：引用块、XML、【…】、[[…]]、[表情]、图片描述、链接、@名字、旧格式的"wxid:"前缀
_NOISE = re.compile(
    r"「引用.*?」|<\?xml.*?(?:</msg>|$)|<msg.*?(?:</msg>|$)|\[\[[^\]]*\]\]|【[^】]*】"
    r"|\[发了(?:图片|视频)[^\]]*\]?|\[[^\]]{1,8}\]|https?://\S+|<[^>]*>|^[A-Za-z0-9_\-]{5,}:\s*\n",
    re.S,
)
_AT = re.compile(r"@([^\s @]{1,16})")
_MEDIA = re.compile(r"\[发了(?:图片|视频)[^：:\]]*[：:]\s*([^\]]*)")
_CODE = re.compile(r"(?<![A-Za-z])[A-H](?:[:：说问]|$)")  # 代号漏进来（"B站"不算）
_QUOTES = "「」『』\"'“”‘’ "
# 冲她下的指令：开头就是这些动作，或者"xx出列"
ORDER = re.compile(
    r"^(?:点歌|来首|来一首|唱一?首|唱个|唱段|生成|画(?:一张|张|个|一个|幅)|重画|再画|"
    r"做(?:个|一个|一段)?视频|来(?:一)?张|发(?:一)?张|用语音|语音说|发语音|收藏|收进|表情\s|"
    r"搜(?:一)?下|查(?:一)?下|提醒我)|出列$"
)
HOSTILE = re.compile(r"想死|去死|滚|(?<![A-Za-z])sb(?![A-Za-z])|傻逼|傻b|煞笔", re.I)
# 问她能不能做什么："你能联网吗""那你能看到昵称吗""你有表情包吗"
ASK_HER = re.compile(r"^(?:那|那么)?你(?:能|会|可以|有)[^，,。]{0,14}(?:吗|嘛|么|[?？])$")
TO_HER_AFTER = 120


def self_names() -> set[str]:
    """她的各种叫法（"肥鱼""鲸鱼"兜住大肥鱼、小肥鱼、小鲸鱼、鲸鱼娘）。"""
    import xiaoqi_identity as identity

    names = {*identity.ALIASES, "肥鱼", "鲸鱼"}
    if identity._nickname:
        names.add(identity._nickname)
    return names


def mentions_me(raw) -> bool:
    """这句 @了她、引用了她、或者提到了她。"""
    raw = str(raw or "")
    return any(n in raw for n in self_names())


def clean(text) -> str:
    text = _NOISE.sub(" ", str(text or ""))
    text = _AT.sub(" ", text)
    return re.sub(r"\s+", " ", text).strip()


def _gist(desc) -> str:
    """图片描述的头一句，去掉"这是"，最多 24 字。"""
    head = re.split(r"[。；;]| / ", str(desc or ""), maxsplit=1)[0]
    return re.sub(r"^这是", "", head).strip()[:24]


def learnable(raw, media=False) -> str:
    """群友这句能不能拿来学：能就返回清理后的原话，不能返回 ""。

    media=True 时图片也算一句（"[图]游戏截图：角色详情界面"），给群像看大家在发什么。
    """
    raw = str(raw or "")
    if mentions_me(raw) or HOSTILE.search(raw):
        return ""
    text = clean(raw)
    if ORDER.search(text):
        return ""
    if media:
        m = _MEDIA.search(raw)
        if m and _gist(m.group(1)):
            text = (text + " " if text else "") + "[图]" + _gist(m.group(1))
    return text if len(text) >= 2 else ""


# ---------------------------------------------------------------- 样本


def sample(chat, sender, text, now) -> None:
    """seen_group 调：能学的 4–20 字中文短句存进本群样本。"""
    if not 4 <= len(text) <= 20 or not re.search(r"[一-鿿]", text) or ASK_HER.search(text):
        return
    with store.connect() as c:
        if (
            "你" in text
            and c.execute(
                "SELECT 1 FROM reply_log WHERE chat=? AND ts>=? LIMIT 1", (chat, now - TO_HER_AFTER)
            ).fetchone()
        ):
            return
        c.execute(
            "INSERT INTO samples(chat,text,ts,sender) VALUES(?,?,?,?)", (chat, text, now, sender)
        )
        c.execute(
            "DELETE FROM samples WHERE chat=? AND id NOT IN "
            "(SELECT id FROM samples WHERE chat=? ORDER BY id DESC LIMIT ?)",
            (chat, chat, SAMPLES),
        )


# ---------------------------------------------------------------- 注入


def _when(situation) -> str:
    """模型给的情境常以"时/时候"结尾，拼成"当…时"前先去掉。"""
    return re.sub(r"(?:的)?时(?:候)?$", "", situation)


def lines(ctx):
    budget = ctx.get("budget") or {}
    chat = ctx.get("chat") or ""
    if budget.get("serious") or not chat:
        return []
    out = []
    picked = pick(chat, ctx.get("incoming") or "", ctx.get("now"))
    if picked:
        out.append("【学来的说法】" + "；".join(f"当{_when(s)}时，说「{t}」" for s, t in picked))
    if ctx.get("group"):
        with store.connect() as c:
            rows = c.execute(
                "SELECT text FROM samples WHERE chat=? ORDER BY id DESC LIMIT 30", (chat,)
            ).fetchall()
        if rows:
            texts = list(dict.fromkeys(r[0] for r in rows))
            out.append(
                "【这个群平时这么说话】" + "｜".join(random.sample(texts, min(4, len(texts))))
            )
    return out


def pick(chat, incoming="", now=None):
    """从 active 的说法里挑 2–3 条 (情境, 说法) 并记 last_used。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        rows = c.execute(
            "SELECT id, situation, style, count, last_used, chat FROM expressions "
            "WHERE status='active'"
        ).fetchall()
        if not rows:
            return []
        terms = text_terms(incoming)
        pool, weights, relevant = [], [], 0
        for r in rows:
            rel = len(terms & text_terms(r["situation"]))
            relevant += rel > 0
            w = min(r["count"], 5) * (1 + 2 * rel)
            w *= (1.0 if r["chat"] == chat else 0.5) * (0.2 if now - r["last_used"] < 1800 else 1)
            pool.append(r)
            weights.append(w)
        picks = []
        while pool and len(picks) < (3 if relevant >= 3 else 2):
            i = random.choices(range(len(pool)), weights)[0]
            picks.append(pool.pop(i))
            weights.pop(i)
        c.executemany(
            "UPDATE expressions SET last_used=? WHERE id=?", [(now, r["id"]) for r in picks]
        )
    return [(r["situation"], r["style"]) for r in picks]


# ---------------------------------------------------------------- 学习


def _bodies(chat):
    import xiaoqi_memory as memory

    with memory.connect() as c:
        return [
            r[0]
            for r in c.execute(
                "SELECT body FROM turns WHERE chat=? AND role='assistant' ORDER BY id DESC LIMIT 200",
                (chat,),
            )
        ]


def absorb(chat, items, names, now=None):
    """模型给的 [{"situation","style"}] 校验后入库，返回入库的 [(情境, 说法)]。names 是这批里的人名。"""
    now = time.time() if now is None else now
    names = {n for n in set(names) | self_names() if len(n) >= 2}
    mine = _bodies(chat)
    kept = []
    for item in (items or [])[:5]:
        if not isinstance(item, dict):
            continue
        situation = str(item.get("situation") or "").strip(_QUOTES)
        style = str(item.get("style") or "").strip(_QUOTES)
        if not (2 <= len(situation) <= 20 and 2 <= len(style) <= 20):
            continue
        both = situation + style
        if any(n in both for n in names) or "@" in both or _CODE.search(both):
            continue
        if HOSTILE.search(both) or ORDER.search(style) or "点歌" in both:
            continue
        core = style.replace("xxx", "").replace("XXX", "").strip("…. ")
        if len(core) >= 2 and any(core in b for b in mine):
            continue  # 她自己说过的不算学来的
        _upsert(chat, situation, style, now)
        kept.append((situation, style))
    return kept


def _upsert(chat, situation, style, now):
    with store.connect() as c:
        row = c.execute(
            "SELECT id FROM expressions WHERE chat=? AND style=?", (chat, style)
        ).fetchone()
        if row:
            c.execute(
                "UPDATE expressions SET count=count+1, created=?, status=CASE "
                "WHEN status='pending' AND count+1>=2 THEN 'active' ELSE status END WHERE id=?",
                (now, row[0]),
            )
        else:
            c.execute(
                "INSERT OR IGNORE INTO expressions(situation,style,source,chat,created) "
                "VALUES(?,?,'human',?,?)",
                (situation, style, chat, now),
            )


def tick(now):
    day = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    if store.get_kv("expr:pruned") != day:
        store.set_kv("expr:pruned", day)
        prune(now)


def prune(now):
    with store.connect() as c:
        c.execute(
            "DELETE FROM expressions WHERE count=1 AND status!='rejected' AND created<? "
            "AND last_used<?",
            (now - 30 * 86400, now - 30 * 86400),
        )
        c.execute(
            "DELETE FROM expressions WHERE status!='rejected' AND id NOT IN (SELECT id FROM "
            "(SELECT id, ROW_NUMBER() OVER (PARTITION BY chat ORDER BY count DESC, created DESC)"
            " AS n FROM expressions WHERE status!='rejected') WHERE n<=?)",
            (KEEP,),
        )


# ---------------------------------------------------------------- 琴酒指令


def listing(chat="", limit=20):
    with store.connect() as c:
        rows = c.execute(
            "SELECT id, situation, style, count, status, chat FROM expressions "
            "WHERE status!='rejected' AND (?='' OR chat=?) ORDER BY count DESC, created DESC LIMIT ?",
            (chat, chat, limit),
        ).fetchall()
    return [dict(r) for r in rows]


def reject(eid) -> bool:
    with store.connect() as c:
        return bool(
            c.execute("UPDATE expressions SET status='rejected' WHERE id=?", (int(eid),)).rowcount
        )
