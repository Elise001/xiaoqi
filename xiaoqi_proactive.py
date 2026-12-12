"""主动开口：群里冒泡、私聊主动找人。什么时候"想说话"，说点什么。

真人不是定时器：安静多久才想开口，每段沉默都不一样；有时候晚上话多，
一下午懒得吭声；想说之前先看看刚才在聊什么、自己最近刷到了什么，
没什么好说就过一阵再看。

这里只判断、凑素材，不发消息。发不发、什么时候发由主循环排队，
句子由 replies 按人设写。

- 沉默门槛：每段沉默随机抽一个 [min, max]，种子是"聊天 + 最后一条消息的时间"，
  同一段沉默里不会每 2 秒重摇一次，重启也不变；有人一说话就换一个。
- 夜里（安静时段由主循环判断）不开口；按钟点的兴致打个折扣再掷骰子。
- 每天上限：群看 group_activity 的计数；私聊看情感库（每人每天一次、全局上限）。
- 排队时随机延后几十秒到几分钟再发；延后期间有人说话了，主循环会把它撤掉。
- model_decides：门槛过了再问一次模型"现在开口合不合适、不合适多久后再看"。

设置在 xiaoqi_proactive_settings.json（没有就按 DEFAULT 写一份）。
"""

import hashlib
import json
import random
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import xiaoqi_health as health
import xiaoqi_learning as learning

SETTINGS = Path(__file__).resolve().parent / "xiaoqi_proactive_settings.json"
DEFAULT = {
    "group_silence_min_minutes": 40,
    "group_silence_max_minutes": 120,
    "group_max_per_day": 3,
    "group_chance": 0.6,
    "group_delay_seconds": [20, 150],
    "private_silence_min_hours": 3,
    "private_silence_max_hours": 20,
    "private_max_silence_hours": 72,
    "private_hours": [10, 22],
    "private_delay_seconds": [60, 600],
    "model_decides": True,
}

# 一天里各小时的"想说程度"。0 就是根本不想开口（凌晨），1.0 是最有兴致。
HOUR_WEIGHT = {
    0: 0.0,
    1: 0.0,
    2: 0.0,
    3: 0.0,
    4: 0.0,
    5: 0.1,
    6: 0.3,
    7: 0.6,
    8: 0.8,
    9: 1.0,
    10: 0.9,
    11: 0.7,
    12: 0.5,
    13: 0.3,
    14: 0.5,
    15: 0.7,
    16: 0.8,
    17: 0.7,
    18: 0.8,
    19: 1.0,
    20: 1.0,
    21: 0.9,
    22: 0.6,
    23: 0.2,
}

# 掷骰子没想说之后隔多久再动念头（分钟）；模型说"等会儿"时的上下限（分钟）
RETRY_MINUTES = (30, 60)
GROUP_NEXT_MINUTES = (20, 240)
PRIVATE_NEXT_MINUTES = (60, 720)

# 聊天 -> 到这个时间前不再动念头。存进运行库，重启后照旧算数
_SNOOZE = {}
_SNOOZE_LOADED = False


def settings():
    if not SETTINGS.exists():
        SETTINGS.write_text(json.dumps(DEFAULT, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        raw = json.loads(SETTINGS.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raw = {}
    conf = dict(DEFAULT)
    for key, default in DEFAULT.items():
        value = raw.get(key, default) if isinstance(raw, dict) else default
        if isinstance(default, list):
            ok = (
                isinstance(value, list)
                and len(value) == 2
                and all(type(v) in (int, float) for v in value)
                and 0 <= value[0] <= value[1]
            )
        elif isinstance(default, bool):
            ok = type(value) is bool
        elif isinstance(default, float):
            ok = type(value) in (int, float) and 0 <= value <= 1
        else:
            ok = type(value) is int and value >= 0
        if ok:
            conf[key] = value
    for lo, hi in (
        ("group_silence_min_minutes", "group_silence_max_minutes"),
        ("private_silence_min_hours", "private_silence_max_hours"),
    ):
        conf[hi] = max(conf[lo], conf[hi])
    return conf


def _rng(*parts):
    seed = hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).digest()
    return random.Random(int.from_bytes(seed[:8], "big"))


def silence_need(chat, since, lo, hi):
    """这段沉默（从 since 那条消息算起）要安静多久才考虑开口，单位同 lo/hi。"""
    return _rng(chat, since).uniform(float(lo), float(hi))


def mood(now):
    """此刻的想说程度，0~1。"""
    return HOUR_WEIGHT.get(int(now.hour), 0.4)


def _snoozes():
    global _SNOOZE_LOADED
    if not _SNOOZE_LOADED:
        _SNOOZE_LOADED = True
        try:
            for chat, until in health.snoozes().items():
                _SNOOZE[chat] = datetime.fromtimestamp(until).astimezone()
        except sqlite3.Error as ex:
            print("读取主动开口的等待时间失败", type(ex).__name__, flush=True)
    return _SNOOZE


def snooze(chat, now, minutes):
    until = now + timedelta(minutes=float(minutes))
    _snoozes()[chat] = until
    try:
        health.save_snooze(chat, until.timestamp())
    except sqlite3.Error as ex:
        print("保存主动开口的等待时间失败", type(ex).__name__, flush=True)


def _snoozed(chat, now):
    until = _snoozes().get(chat)
    if until is not None and now < until:
        return f"说好 {until:%H:%M} 再看"
    return ""


def delay(conf, kind):
    """排队后随机延后几秒再发。kind 是 "group" 或 "private"。"""
    lo, hi = conf[kind + "_delay_seconds"]
    return random.uniform(lo, hi)


def gate(chat, now, seen, spoken=None, day_count=0, conf=None, rng=None):
    """群里要不要现在冒泡。seen/spoken 是群里最后一条消息、自己最后一次说话的时间。

    返回 (ok, reason)：ok=False 时 reason 给日志看；ok=True 时是"想说"的依据。
    """
    conf = conf or settings()
    weight = mood(now)
    if weight <= 0:
        return False, f"{now.hour} 点这会儿不想说话"
    if day_count >= conf["group_max_per_day"]:
        return False, f"今天已经冒过 {day_count} 次"
    held = _snoozed(chat, now)
    if held:
        return False, held
    need = 60 * silence_need(
        chat,
        seen.isoformat(),
        conf["group_silence_min_minutes"],
        conf["group_silence_max_minutes"],
    )
    idle = (now - seen).total_seconds()
    if idle < need:
        return False, f"群里才安静 {int(idle // 60)} 分钟（这回要 {int(need // 60)}）"
    if spoken is not None and (now - spoken).total_seconds() < need * 0.8:
        return False, f"自己 {int((now - spoken).total_seconds() // 60)} 分钟前刚说过"
    p = max(0.0, min(1.0, float(conf["group_chance"]) * weight))
    roll = (rng or random).random()
    if roll > p:
        snooze(chat, now, random.uniform(*RETRY_MINUTES))
        return False, f"这会儿没那个念头（{roll:.2f} > {p:.2f}）"
    return True, f"想说（{now.hour} 点·{roll:.2f} ≤ {p:.2f}·安静 {int(idle // 60)} 分钟）"


def private_gate(uid, now, last_seen, conf=None):
    """私聊要不要现在主动找。last_seen 是两人最后一次来往的时间（带时区）。"""
    conf = conf or settings()
    start, end = conf["private_hours"]
    if not start <= now.hour < end:
        return False, f"{now.hour} 点不主动私聊"
    held = _snoozed(uid, now)
    if held:
        return False, held
    hours = (now - last_seen).total_seconds() / 3600
    if hours > conf["private_max_silence_hours"]:
        return False, f"已经 {int(hours)} 小时没来往，不贸然去找"
    need = silence_need(
        uid,
        last_seen.isoformat(),
        conf["private_silence_min_hours"],
        conf["private_silence_max_hours"],
    )
    if hours < need:
        return False, f"才 {hours:.1f} 小时没聊（这回要 {need:.1f}）"
    return True, f"{hours:.1f} 小时没聊了"


def recent_lines(chat, limit=10):
    """这个聊天最近几句（从聊天记录库里读），给"要不要开口"和私聊开场当素材。"""
    import xiaoqi_memory as memory

    owner = memory.OWNER_ID
    group = str(chat).endswith("@chatroom")
    with memory.connect() as c:
        rows = c.execute(
            "SELECT role,body,sender,stamp FROM turns WHERE chat=? ORDER BY id DESC LIMIT ?",
            (str(chat), int(limit)),
        ).fetchall()
    lines = []
    for role, body, sender, stamp in reversed(rows):
        text = re.sub(r"\s+", " ", memory._newest(body)).strip()[:120]
        if not text:
            continue
        if role == "assistant":
            who = "我"
        elif sender and sender == owner:
            who = "琴酒"
        else:
            who = "群友" if group else "对方"
        lines.append(f"[{str(stamp)[5:16]}] {who}：{text}")
    return lines


_DECIDE_TASK = (
    "\n\n【现在不是聊天，是你自己心里过一下】{scene}"
    "看看下面最近的聊天和你最近刷到的东西，想想现在开口合不合适：有没有你真想说的、"
    "会不会显得突兀或打扰人。合适就 speak=true；不合适就 speak=false，"
    "并给出大概多少分钟后再看看（{lo}～{hi}）。"
    '只输出 JSON：{{"speak":true或false,"next_minutes":整数,"why":"不超过20字"}}'
)


def decide(client, scene, lines, takes_note, bounds):
    """问模型现在要不要开口。返回 (speak, next_minutes, why)；模型给不出主意就按"说"。"""
    import xiaoqi_memory as memory

    lo, hi = bounds
    # 不给钟点，模型会按聊天里的旧时间戳猜成"半夜"，傍晚也不敢开口
    now = datetime.now().astimezone()
    part = memory.day_part(now.hour)
    body = f"【现在】{now:%m-%d %H:%M}（北京时间，{part}，{memory.DAY_PART_HINT[part]}）\n\n"
    body += "【最近聊天】\n" + ("\n".join(lines) if lines else "（最近没什么聊天记录）")
    if takes_note:
        body += "\n\n" + takes_note
    try:
        data = learning.ask_json(
            client, learning.persona() + _DECIDE_TASK.format(scene=scene, lo=lo, hi=hi), body, 120
        )
    except Exception as ex:
        return True, None, "没问出主意（" + type(ex).__name__ + "）"
    try:
        minutes = max(lo, min(hi, int(data.get("next_minutes") or lo)))
    except (TypeError, ValueError):
        minutes = lo
    return data.get("speak") is True, minutes, str(data.get("why") or "")[:40]


def topic_payload(name, now, takes_note):
    """群冒泡任务的素材（replies 会再接上最近聊天和记忆）。"""
    text = f"当前所在微信群：【{name}】。现在是 {now:%H:%M}。"
    return text + ("\n" + takes_note if takes_note else "")


def private_payload(now, last_seen, lines, takes_note):
    """私聊主动问候的素材。开头的标记 replies 和发送链路都认，别改。"""
    hours = max(0.0, (now - last_seen).total_seconds() / 3600)
    parts = [
        "[情感系统主动问候]",
        f"【场景】一对一私聊｜现在 {now:%m-%d %H:%M}，你们上次来往是 {hours:.0f} 小时前，这回是你先开口。",
    ]
    if lines:
        parts.append("【你们最近聊的】\n" + "\n".join(lines))
    if takes_note:
        parts.append(takes_note)
    parts.append(
        "挑一个你最想跟他说的点起个头：上次没聊完的、你最近刷到的，或者随口的近况都行。"
        "一两句，像随手发微信，别套问候模板。"
    )
    return "\n\n".join(parts)
