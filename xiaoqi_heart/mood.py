"""她自己的情绪：一个快情绪标签（带强度、原因、来源会话、到期）+ 慢心情 PAD。

PAD 三维 [-1,1] 按时间向基线指数回归：s = base + (s - base) × 2^(-Δt/T½)。
快情绪落地时 PAD 加 Δ×强度/2（单次 |Δ|≤0.25；同一个人一天内累计 |ΔP|≤0.6）。
"""

from __future__ import annotations

import time
from datetime import datetime

from . import store
from .appraise import EFFECTS, LABELS, NEGATIVE, POSITIVE, PRIORITY

BASE_P, BASE_D = 0.15, 0.25
HALF_LIFE = {"p": 3 * 3600, "a": 1.5 * 3600, "d": 6 * 3600}
STEP_MAX = 0.25
DAILY_P_MAX = 0.6
QUIET_RESET = 3  # 来源会话连续几条有指向的中性消息就回平静
REPEAT_DAMP = 4  # 同一会话同一标签连续几次以上，强度压到 1
LOG_DAYS = 30

CALM = {"label": "平静", "intensity": 0, "cause": "", "cause_chat": "", "cause_who": "", "quiet": 0}
_DEGREE = {1: "有点", 2: "挺", 3: "特别"}
# 换到别的会话时只给泛化原因，不带内容
_ELSEWHERE = {
    "担心": "心里还挂着别处的一件事",
    "委屈": "刚在别处受了点委屈",
    "不服": "刚在别处被挑了错",
    "心虚": "刚在别处被抓了个错",
    "吃醋": "刚在别处听人夸别家的AI",
    "害羞": "刚在别处被夸了",
    "得意": "刚在别处被夸了",
    "开心": "刚在别处遇到点开心事",
    "好奇": "刚在别处看到个新鲜东西",
    "馋": "刚在别处聊到吃的",
    "无语": "刚在别处被整无语了",
}


def _clamp(x, lo=-1.0, hi=1.0):
    return max(lo, min(hi, x))


def energy_base(now: float) -> float:
    """精力曲线（A 的基线）。01:30–08:40 她在睡觉。"""
    t = datetime.fromtimestamp(now)
    m = t.hour * 60 + t.minute
    if 90 <= m < 520:
        return -0.5
    if 520 <= m < 600:
        return -0.2
    if 600 <= m < 720 or 900 <= m < 1320:
        return 0.1
    if 600 <= m < 1380:
        return 0.0
    if m >= 1380 or m < 30:
        return -0.1
    return -0.3  # 00:30–01:30


def _busy(c, now) -> bool:
    """近 1 小时回了 20 条以上：被榨干了。"""
    return c.execute("SELECT COUNT(*) FROM reply_log WHERE ts>?", (now - 3600,)).fetchone()[0] > 20


def _decay(row, now, c):
    s = dict(row)
    dt = max(0.0, now - float(s["updated"]))
    a_base = energy_base(now) - (0.1 if _busy(c, now) else 0.0)
    for key, base in (("p", BASE_P), ("a", a_base), ("d", BASE_D)):
        s[key] = base + (float(s[key]) - base) * 2 ** (-dt / HALF_LIFE[key])
    s["a_base"] = a_base
    if s["label"] != "平静" and now >= float(s["expires"]):
        s.update(CALM)
    s["updated"] = now
    return s


def _load(c, now):
    row = c.execute("SELECT * FROM mood WHERE id=1").fetchone()
    if row is None:
        c.execute(
            "INSERT INTO mood(id,p,a,d,updated) VALUES(1,?,?,?,?)",
            (BASE_P, energy_base(now), BASE_D, now),
        )
        row = c.execute("SELECT * FROM mood WHERE id=1").fetchone()
    return _decay(row, now, c)


def _save(c, s):
    c.execute(
        "UPDATE mood SET p=?,a=?,d=?,label=?,intensity=?,cause=?,cause_chat=?,cause_who=?,"
        "started=?,expires=?,quiet=?,updated=? WHERE id=1",
        (
            s["p"],
            s["a"],
            s["d"],
            s["label"],
            s["intensity"],
            s["cause"],
            s["cause_chat"],
            s["cause_who"],
            s["started"],
            s["expires"],
            s["quiet"],
            s["updated"],
        ),
    )


def current(now: float | None = None) -> dict:
    """衰减到此刻的状态：p a d label intensity cause cause_chat cause_who started expires a_base。
    没有快情绪、精力曲线又在低谷时，label 显示成犯困（时间驱动，不落库）。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        s = _load(c, now)
        _save(c, s)
    if s["label"] == "平静" and s["a"] <= -0.25:
        s.update(label="犯困", intensity=2 if s["a"] <= -0.4 else 1)
    return s


def _push(c, s, who, label, intensity, now):
    """按表里的 Δ 推 PAD，返回实际的 ΔP。"""
    dp, da, dd, _ = EFFECTS[label]
    k = intensity / 2
    dp, da, dd = (_clamp(x * k, -STEP_MAX, STEP_MAX) for x in (dp, da, dd))
    if who and dp:
        day = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0).timestamp()
        used = c.execute(
            "SELECT COALESCE(SUM(ABS(dp)),0) FROM emotion_log WHERE who=? AND ts>=?", (who, day)
        ).fetchone()[0]
        room = max(0.0, DAILY_P_MAX - used)
        dp = _clamp(dp, -room, room)
    s["p"] = _clamp(s["p"] + dp)
    s["a"] = _clamp(s["a"] + da)
    s["d"] = _clamp(s["d"] + dd)
    return dp


def _log(c, now, chat, who, label, intensity, source, evidence, dp=0.0):
    c.execute(
        "INSERT INTO emotion_log(ts,chat,who,label,intensity,source,evidence,dp) VALUES(?,?,?,?,?,?,?,?)",
        (now, chat, who, label, intensity, source, str(evidence or "")[:80], dp),
    )


def _damped(c, chat, label, intensity):
    rows = c.execute(
        "SELECT label FROM emotion_log WHERE chat=? AND source IN ('rule','tag') ORDER BY id DESC LIMIT ?",
        (chat, REPEAT_DAMP),
    ).fetchall()
    if len(rows) >= REPEAT_DAMP and all(r[0] == label for r in rows):
        return 1
    return intensity


def apply(chat, who, label, intensity, source, evidence="", cause="", now=None) -> bool:
    """落一个快情绪。返回标签有没有换成它（PAD 和日志无论如何都记）。"""
    if label not in LABELS or label in ("平静", "犯困"):
        return False
    now = time.time() if now is None else now
    intensity = max(1, min(3, int(intensity or 1)))
    with store.connect() as c:
        s = _load(c, now)
        intensity = _damped(c, chat, label, intensity)
        dp = _push(c, s, who, label, intensity, now)
        _log(c, now, chat, who, label, intensity, source, evidence, dp)
        take = s["label"] == "平静" or intensity >= s["intensity"]
        if take and source == "tag" and s["label"] != "平静" and now - s["started"] < 300:
            # 回复尾的标签和这轮入站规则判出来的撞了：按优先级，攻击类先于夸奖类
            take = PRIORITY[label] <= PRIORITY[s["label"]]
        if take:
            ttl = EFFECTS[label][3]
            s.update(
                label=label,
                intensity=intensity,
                cause=cause or str(evidence or "")[:40],
                cause_chat=chat,
                cause_who=who,
                started=now,
                expires=now + ttl,
                quiet=0,
            )
        _save(c, s)
    return take


def soothe(chat, who, evidence="", now=None) -> bool:
    """道歉或哄：委屈/不服转成害羞 1（傲娇的"哼 这还差不多"）。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        s = _load(c, now)
        if s["label"] not in ("委屈", "不服"):
            return False
        _log(c, now, chat, who, "害羞", 1, "rule", evidence)
        s.update(
            label="害羞",
            intensity=1,
            cause="被哄了一下",
            cause_chat=chat,
            cause_who=who,
            started=now,
            expires=now + EFFECTS["害羞"][3],
            quiet=0,
        )
        s["d"] = _clamp(s["d"] + 0.1)
        _save(c, s)
    return True


def seen(who, now=None) -> None:
    """担心的那个人隔了半小时以上又出现了：放下心来。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        s = _load(c, now)
        if s["label"] == "担心" and s["cause_who"] == who and now - s["started"] >= 1800:
            s.update(CALM)
        _save(c, s)


def neutral(chat, now=None) -> None:
    """来源会话里一条有指向、没情绪信号的消息；连续 QUIET_RESET 条就回平静。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        s = _load(c, now)
        if s["label"] != "平静" and s["cause_chat"] == chat:
            s["quiet"] += 1
            if s["quiet"] >= QUIET_RESET:
                s.update(CALM)
        _save(c, s)


def ambience(label, now=None) -> None:
    """群友之间的情绪不冲她来：只给精力 ±0.05 的氛围，最多带离基线 0.15。"""
    now = time.time() if now is None else now
    step = 0.05 if label in POSITIVE else -0.05 if label in NEGATIVE else 0.0
    if not step:
        return
    with store.connect() as c:
        s = _load(c, now)
        if step > 0:
            s["a"] = min(s["a"] + step, max(s["a"], s["a_base"] + 0.15))
        else:
            s["a"] = max(s["a"] + step, min(s["a"], s["a_base"] - 0.15))
        _save(c, s)


def nudge_p(chat, delta, label="平静", source="episode", evidence="", now=None) -> None:
    now = time.time() if now is None else now
    with store.connect() as c:
        s = _load(c, now)
        delta = _clamp(delta, -STEP_MAX, STEP_MAX)
        s["p"] = _clamp(s["p"] + delta)
        _log(c, now, chat, "", label, 1, source, evidence, delta)
        _save(c, s)


def prune(now=None) -> None:
    now = time.time() if now is None else now
    with store.connect() as c:
        c.execute("DELETE FROM emotion_log WHERE ts<?", (now - LOG_DAYS * 86400,))
        c.execute("DELETE FROM reply_log WHERE ts<?", (now - 7 * 86400,))


def _ago(seconds):
    m = int(seconds // 60)
    if m < 1:
        return "刚才"
    if m < 60:
        return f"{m}分钟前"
    return f"{m // 60}小时前"


def _energy_words(a):
    if a > 0.3:
        return "精神很足"
    if a > 0.05:
        return "精神不错"
    if a > -0.15:
        return "精力一般"
    if a > -0.35:
        return "有点困"
    return "困得不行"


def lines(ctx: dict) -> list[str]:
    """注入块里的【你此刻】。原因只在来源会话写全；别的会话只给泛化说法。"""
    s = ctx["state"]
    now, chat = ctx["now"], ctx["chat"]
    label, n = s["label"], int(s["intensity"] or 0)
    parts = []
    if label in ("平静", "犯困"):
        if s["p"] > 0.4:
            parts.append("心情挺好")
        elif s["p"] < -0.2:
            parts.append("心里有点闷")
        else:
            parts.append("心情平平")
    else:
        head = f"{_DEGREE.get(n, '有点')}{label}"
        if s["cause_chat"] == chat and s["cause"]:
            head += f"（{_ago(now - s['started'])}{s['cause']}）"
        elif s["cause_chat"] and s["cause_chat"] != chat:
            head += f"（{_ELSEWHERE.get(label, '刚在别处有点事')}）"
        parts.append(head)
    parts.append(_energy_words(s["a"]))
    t = datetime.fromtimestamp(now)
    m = t.hour * 60 + t.minute
    if label != "馋" and (690 <= m < 750 or 1050 <= m < 1110):
        parts.append("快到饭点有点馋")
    return ["【你此刻】" + "；".join(parts)]
