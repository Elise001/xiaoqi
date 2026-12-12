"""大肥鱼的"心"：她此刻的情绪、慢慢变的性格、对每个人的关系、对自己的认知、对每个群的印象。

注入块：context() 按 LINES 的顺序调各模块的 lines(ctx) -> list[str]，最后接上【这轮怎么说】。
每轮不变的用法说明（心情标签、各段怎么用）在 STATIC_RULES 里，由调用方拼进 system 提示词的静态部分。
钩子：observe 之后调 ON_OBSERVE 的 on_observe(ctx)，record_reply 之后调 ON_REPLY 的 on_reply(ctx)。
后台：start() 起一个线程，每分钟调一次 TICKERS 的 tick(now)。
ctx 是 dict：chat speaker kind incoming name group now state(=mood.current) budget。

公开接口（其他模块只用这些）：
- STATIC_RULES: str                                 每轮不变的说明，拼进 system 提示词静态部分（能命中前缀缓存）
- start() -> None                                   机器人启动时调一次：起后台线程（夜间反思、群像、口癖统计、备份）；重复调用无害
- enabled() -> bool                                 settings.json 的总开关；关掉后不注入，照常记账
- set_enabled(on) -> None                           改总开关（琴酒「情感 开启/关闭」）
- seen_group(chat, sender, text, now=None, name=None) -> None
      群里别人发的每条文字消息调一次（不管路由给不给她，在路由判断之前）。不调模型：
      计数、存样本、冷落检测、给群像攒素材。
- observe(chat, sender, content, kind, name="", directed=None) -> None
      路由给她的每条入站调一次。directed 默认 kind in ("private", "mention")；不冲她来的只给精力一点氛围。
- strip_tag(text) -> (text, (label, intensity) | None)   剥掉回复里的 [[心情:标签强度]]
- feel(chat, speaker, label, intensity=1, evidence="") -> None
      主回复旁带的心情标签落地。evidence 是对方那句话（她为什么有这个心情），原因写成「谁说「…」」。
- context(chat, speaker, kind, incoming="", serious=None) -> str  注入块（以"\\n\\n"开头），关掉时 ""
- budget(chat="", speaker="", kind="private", incoming="", serious=None) -> dict
      情绪 → 表达参数（send/rhythm/style/inbox 读它）。字段：
        label: str           当前快情绪标签（平静/犯困/开心…）
        intensity: int       0–3
        p, a, d: float       慢心情 PAD，[-1, 1]
        serious: bool        正事（非闲聊 kind、长问题、明显在问）：情绪不改说法
        bubbles_max: int     这轮最多几条（1–3，正事 2，刚被嫌话多 1）。是给模型的引导，不是要凑的数
        chars_per_bubble: int  每条目标字数（闲聊约 12–14，正事 60）
        sticker_prob: float  自动配图概率（闲聊 0.5–0.8，正事 0；对方在抱怨时由 style 置 0）
        sticker_cooldown: float  同一会话两张配图至少隔几秒（40–120）
        sticker_moods: str   挑表情包用的情绪词（可能为空）
        pace_factor: float   首条延迟系数（犯困 1.6，精神很足 0.7，其余 1.0）
        ambient_factor: float  群里插话/单独评图的放行系数（0.3 + 好奇/100，犯困减半，刚被嫌话多为 0）
- is_serious(incoming, kind="private") -> bool       这句是不是正事（同 budget 的 serious，不看心情）
- record_reply(chat, speaker="", text="", bubbles=1) -> None   一条回复真的发出去之后调
- valence() -> float                                愉悦度相对基线，给记忆检索轻推同色调
- on_episode(chat, valence, importance, text="") -> None   brain 整理出一段经历后回调
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

import xiaoqi_engagement as engagement

from . import (
    body,
    catchphrase,
    expressions,
    mood,
    portrait,
    reflect,
    relation,
    selfnotes,
    store,
)
from .appraise import LABELS, apology, appraise

ROOT = Path(__file__).resolve().parent
SETTINGS_FILE = ROOT / "settings.json"
DEFAULTS = {"enabled": True}

LINES = (mood, body, relation, selfnotes, portrait, expressions, catchphrase, reflect)
ON_OBSERVE = (relation,)
ON_REPLY = (relation,)
TICKERS = (reflect, portrait, expressions, catchphrase)
CHAT_KINDS = ("private", "mention", "ambient", "topic", "media")
LIVELY_RATE = 10  # 群里近 10 分钟约这么多条：聊得正热闹

STATIC_RULES = (
    "\n\n【心】下面这些段落每轮会变，是你心里有数的背景，别复述出来：\n"
    "- 【你此刻】【今天的你】【心事】：心情和处境，体现在语气里，别直接报心情。\n"
    "- 【你和他】：你和说话这个人的关系，照那里的分寸说话。\n"
    "- 【群像】：你对这个群最近的印象，帮你接上话、跟上节奏；别当新闻讲，别据此编具体的事。\n"
    "- 【学来的说法】：群友在那种场合会说的话，情境对上了可以借用；"
    "【这个群平时这么说话】只学长短和语气，不学内容。\n"
    "- 【最近老说】：最近用太多的说法，这轮换个说法。"
    "被挑错时也别说“我认”“是我的锅”“我说错了”，拿自己打个趣翻篇，别复述他纠正的话。\n"
    "- 【本场刚重复】：刚才在这个会话反复说的话题，除非眼前这句需要，否则别主动往那儿绕。\n"
    "- 【这轮怎么说】：这轮最多几条，是上限不是目标：能一条说完就一条，别为了凑条数拆句子。\n"
    "回复最后单独一行写[[心情:标签强度]]（强度1-3，程序会删掉，不会发出去），标签从："
    + " ".join(LABELS)
    + " 里选。"
)

_TAG = re.compile(r"\[\[\s*心情\s*[:：]\s*([^\]\d\s]{1,3})\s*([1-3])?\s*\]\]")
_TAG_ANY = re.compile(r"\[\[\s*心情[^\]]*\]\]")
_BARE_TAG = re.compile(r"\[\[\s*([^\]\d\s:：]{1,3})\s*[:：]?\s*([1-3])\s*\]\]")
# 正事：明确在要信息、要办事。「多少张」「哪个好看」这类闲聊里的疑问词不算
_SERIOUS = re.compile(
    r"怎么(?:弄|做|用|算|设置|配|装|写|改|查|打|玩|获得|拿|才能|解决)|如何|为什么|为啥|"
    r"是什么意思|什么区别|有什么区别|区别是|原理|攻略|步骤|教程|教我|"
    r"帮我(?:查|搜|看|算|写|找|翻译|总结|分析|改|做|想)|介绍一下|解释一下|总结一下|翻译一下|科普"
)
_ASK = re.compile(r"[？?]|吗|呢|怎么|什么|哪|几|多少|是不是|有没有")
# 只看对方自己打的字：引用块（截断了只剩半截的也去掉）、XML（引用图片时整段 XML 里的 md5 会撞上"666"）、
# 路由标签、@
_NOISE = re.compile(
    r"「引用.*?」|「引用[^」]*$|^[^「]*?」|<\?xml.*?(?:</msg>|$)|<msg.*?(?:</msg>|$)|【[^】]*】|<[^>]*>|@\S+",
    re.S,
)
_STICKER_MOODS = {
    "得意": "得意 自夸",
    "委屈": "委屈 讨饭",
    "害羞": "撒娇 害羞",
    "不服": "傲娇 不服气",
    "吃醋": "傲娇 不服气",
    "无语": "无语",
    "开心": "开心",
    "好奇": "疑惑 好奇",
    "馋": "馋 投喂 蹭饭",
    "犯困": "好困",
    "心虚": "心虚 尴尬",
}
# 闲聊自动配图的概率：基础 STICKER_BASE，越兴奋越高，这几种心情再加一点；正事 0
STICKER_BASE = 0.5
STICKER_MAX = 0.8
_STICKER_BOOST = ("得意", "无语", "委屈", "害羞", "开心", "馋")
_WORKER = None
_LOCK = threading.Lock()


def _settings() -> dict:
    try:
        return {**DEFAULTS, **json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))}
    except (OSError, ValueError):
        return dict(DEFAULTS)


def enabled() -> bool:
    return bool(_settings()["enabled"])


def set_enabled(on: bool) -> None:
    """琴酒的「情感 开启/关闭」：只改 settings.json 的 enabled，其他键原样留着。"""
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        data = {}
    data["enabled"] = bool(on)
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, SETTINGS_FILE)


def _each(mods, hook, ctx):
    out = []
    for mod in mods:
        try:
            out.append(getattr(mod, hook)(ctx))
        except Exception as exc:  # noqa: BLE001  一个模块坏了不拖累回复
            print("心模块跳过", mod.__name__, hook, type(exc).__name__, str(exc)[:120], flush=True)
    return out


def _owner() -> str:
    try:
        import xiaoqi_memory as memory

        return str(memory.OWNER_ID or "")
    except Exception:  # noqa: BLE001
        return ""


def _own_words(content) -> str:
    return re.sub(r"\s+", " ", _NOISE.sub(" ", str(content or ""))).strip()


def seen_group(chat, sender, text, now=None, name=None) -> None:
    now = time.time() if now is None else now
    chat, sender, raw = str(chat or ""), str(sender or ""), str(text or "")
    if not chat.endswith("@chatroom") or not sender or sender == chat:
        return
    relation.watch_snub(chat, sender, expressions.mentions_me(raw), now)
    # 「别记住我」的人：只数冷落，不存他的话
    learned = expressions.learnable(raw) if relation.allowed(chat, sender) else ""
    portrait.seen(chat, sender, learned, name, now)
    if learned:
        expressions.sample(chat, sender, learned, now)


def observe(chat, sender, content, kind, name="", directed=None, now=None) -> None:
    now = time.time() if now is None else now
    chat, sender = str(chat or ""), str(sender or "")
    if directed is None:
        directed = kind in ("private", "mention")
    text = _own_words(content)
    who = name or sender
    hit = appraise(text)
    if directed and sender:
        mood.seen(sender, now)
    if not directed:
        if hit:
            mood.ambience(hit[0], now)
    elif apology(text) and mood.soothe(chat, sender, text, now):
        pass
    elif hit:
        label, n, evidence = hit
        mood.apply(chat, sender, label, n, "rule", evidence, f"{who}说「{evidence[:24]}」", now)
    else:
        mood.neutral(chat, now)
    _each(
        ON_OBSERVE,
        "on_observe",
        _ctx(chat, sender, kind, text, name=who, now=now, directed=directed),
    )


def strip_tag(text):
    """剥掉 [[心情:…]]（坏格式也剥），返回 (正文, (标签, 强度) 或 None)。"""
    text = str(text or "")
    found = None
    for m in _TAG.finditer(text):
        if m.group(1) in LABELS:
            found = (m.group(1), int(m.group(2) or 1))
    # 模型偶尔漏写「心情:」，写成 [[无语:2]] / [[无语2]]：标签认得才算，[[表情:1]] 不动
    for m in _BARE_TAG.finditer(text):
        if m.group(1) in LABELS:
            found = (m.group(1), int(m.group(2)))
    text = _BARE_TAG.sub(lambda m: "" if m.group(1) in LABELS else m.group(0), text)
    clean = _TAG_ANY.sub("", text)
    clean = re.sub(r"[ \t]+\n", "\n", clean)
    return re.sub(r"\n{3,}", "\n\n", clean).strip(), found


def feel(chat, speaker, label, intensity=1, evidence="", now=None) -> None:
    if not chat or label not in LABELS or label in ("平静", "犯困"):
        return
    chat, speaker = str(chat), str(speaker or "")
    said = _own_words(evidence)
    who = portrait.names(chat).get(speaker) or "他" if speaker else ""
    cause = f"{who}说「{said[:24]}」" if said and who else ""
    mood.apply(chat, speaker, label, intensity, "tag", said, cause, now)


def _is_serious(kind, incoming, serious):
    """非闲聊任务、搜索/工具（调用方给 serious=True）、明确求信息、带问的长问题（≥60 字）。"""
    if serious is not None:
        return bool(serious)
    incoming = str(incoming or "")
    if kind not in CHAT_KINDS:
        return True
    if kind == "topic":
        return False  # 冒泡的「来消息」是程序写的提示，不是问题
    return bool(_SERIOUS.search(incoming)) or len(incoming) >= 60 and bool(_ASK.search(incoming))


def is_serious(incoming, kind="private") -> bool:
    """这句是不是正事（给表情清单之类不知道心情的地方用；规则同 budget 的 serious）。"""
    return _is_serious(kind, incoming, None)


def _lively(chat, now) -> bool:
    """聊得正热闹：群里近 10 分钟约 LIVELY_RATE 条以上，或者这个会话 10 分钟内她已经回了 3 条。"""
    if not chat:
        return False
    if portrait.rate(chat, now) >= LIVELY_RATE:
        return True
    with store.connect() as c:
        n = c.execute(
            "SELECT COUNT(*) FROM reply_log WHERE chat=? AND ts>?", (chat, now - 600)
        ).fetchone()[0]
    return n >= 3


def _neutral_state(now):
    return {
        **mood.CALM,
        "p": mood.BASE_P,
        "a": 0.0,
        "d": mood.BASE_D,
        "started": now,
        "a_base": 0.0,
    }


def _budget(s, kind, incoming, serious, chat="", speaker="", now=0.0):
    label, a = s["label"], s["a"]
    talk = store.trait("话痨")
    hushed = bool(chat) and engagement.hushed(chat, now)
    if _is_serious(kind, incoming, serious):
        serious, bubbles, chars = True, 2, 60
    else:
        serious = False
        # 闲聊基础 1 条（话痨到 60 才多一条）；私聊跟琴酒多一条，聊得正热闹少一条
        bubbles = 1 + (talk >= 60) + (a > 0.3)
        bubbles += (label in ("委屈", "吃醋", "开心")) - (label in ("犯困", "无语"))
        owner_chat = kind == "private" and speaker and speaker == _owner()
        bubbles += bool(owner_chat) - _lively(chat, now)
        bubbles, chars = max(1, min(3, bubbles)), round(8 + talk / 10)
    if hushed:  # 刚被这个群嫌话多（xiaoqi_engagement）：一条说完
        bubbles = 1
    boost = 0.1 if label in _STICKER_BOOST else 0.0
    sticker = 0.0 if serious else min(STICKER_MAX, STICKER_BASE + 0.25 * max(a, 0.0) + boost)
    # 插话（和单独评图）的放行系数：好奇心越重越爱凑，犯困减半；刚被这个群嫌话多（xiaoqi_engagement）
    # 就不凑。每句再乘它有没有梗（xiaoqi_inbox）
    if hushed:
        ambient = 0.0
    else:
        ambient = (0.3 + store.trait("好奇") / 100) * (0.5 if label == "犯困" else 1.0)
    return {
        "label": label,
        "intensity": int(s["intensity"] or 0),
        "p": round(s["p"], 3),
        "a": round(a, 3),
        "d": round(s["d"], 3),
        "serious": serious,
        "bubbles_max": int(bubbles),
        "chars_per_bubble": int(chars),
        "sticker_prob": round(sticker, 3),
        "sticker_cooldown": round(max(40.0, min(120.0, 120 - 80 * max(a, 0.0))), 1),
        "sticker_moods": "" if serious else _STICKER_MOODS.get(label, ""),
        "pace_factor": 1.6 if label == "犯困" else 0.7 if a > 0.4 else 1.0,
        "ambient_factor": round(ambient, 3),
    }


def _state(now):
    return mood.current(now) if enabled() else _neutral_state(now)


def budget(chat="", speaker="", kind="private", incoming="", serious=None, now=None) -> dict:
    now = time.time() if now is None else now
    return _budget(_state(now), kind, incoming, serious, chat, speaker, now)


def _ctx(chat, speaker, kind, incoming, name="", now=None, **extra):
    now = time.time() if now is None else now
    return {
        "chat": str(chat or ""),
        "speaker": str(speaker or ""),
        "kind": kind,
        "incoming": str(incoming or ""),
        "name": name,
        "group": str(chat or "").endswith("@chatroom"),
        "now": now,
        **extra,
    }


def _how(b, s) -> str:
    if b["serious"]:
        return f"【这轮怎么说】正事先讲清楚要紧的那点，最多{b['bubbles_max']}条，口语，别讲课；最后一句可以带情绪"
    n = b["bubbles_max"]
    parts = [f"能一条说完就一条，最多{n}条" if n > 1 else "一条说完，接住就停"]
    if s["label"] in ("得意", "害羞", "不服", "吃醋") and store.trait("傲娇") >= 60:
        parts.append("可以先嘴硬半句")
    return "【这轮怎么说】" + "；".join(parts)


def context(chat, speaker, kind, incoming="", serious=None, now=None) -> str:
    if not enabled():
        return ""
    now = time.time() if now is None else now
    s = mood.current(now)
    b = _budget(s, kind, incoming, serious, chat, speaker, now)
    ctx = _ctx(chat, speaker, kind, incoming, now=now, state=s, budget=b)
    lines = [line for chunk in _each(LINES, "lines", ctx) for line in chunk or () if line]
    lines.append(_how(b, s))
    return "\n\n" + "\n".join(lines)


def record_reply(chat, speaker="", text="", bubbles=1, now=None) -> None:
    now = time.time() if now is None else now
    text = str(text or "")
    with store.connect() as c:
        c.execute(
            "INSERT INTO reply_log(ts,chat,speaker,bubbles,chars) VALUES(?,?,?,?,?)",
            (now, str(chat or ""), str(speaker or ""), int(bubbles or 1), len(text)),
        )
    _each(ON_REPLY, "on_reply", _ctx(chat, speaker, "", "", now=now, text=text, bubbles=bubbles))


def valence() -> float:
    if not enabled():
        return 0.0
    return round(mood.current()["p"] - mood.BASE_P, 3)


def on_episode(chat, valence, importance, text="", now=None) -> None:
    delta = 0.1 * float(valence or 0) * float(importance or 0)
    if abs(delta) >= 0.005:
        mood.nudge_p(str(chat or ""), delta, source="episode", evidence=text, now=now)


def _loop():
    while True:
        time.sleep(60)
        for mod in TICKERS:
            try:
                mod.tick(time.time())
            except Exception as exc:  # noqa: BLE001
                print("心后台跳过", mod.__name__, type(exc).__name__, str(exc)[:120], flush=True)


def start() -> None:
    global _WORKER
    with _LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(target=_loop, name="heart-tick", daemon=True)
            _WORKER.start()
