"""夜间反思：每天回想一次"昨天"，每周汇总一次特质投票；另外每天备份一次心的库。

tick（后台每分钟一次）：
1. 每天第一次 tick：把 heart 库备份到 backups/heart-日期.sqlite3（留最近 BACKUP_KEEP 份），清过期日志。
   不依赖反思，机器人哪天开着就哪天备份。
2. 挂满 24 小时的特质变更生效（traits.settle）。
3. 昨天（due_day：她 01:30 睡下就算过完了一天）的反思还没做，而且她睡着、或者醒着但空闲
   （10 分钟内没回过消息），就补跑一次。素材按昨天那一天（05:00 到次日 05:00）算：
   brain 的经历（按 |valence|×importance 取前 20）和日记、emotion_log 里冲她来的情绪、
   relations 里那天变过的关系、有人嫌她话多/啰嗦的原话（聊天原文 turns）、现有心事、特质。
   每条带证据 id（ep:/dy:/emo:/fb:）和来源会话。
   调一次 DeepSeek（xiaoqi_learning.ask_json，JSON 模式），输出心事增删、关系老梗/惦记、特质投票、
   明早起床心情一句。代码校验：证据 id 必须在素材里；可见范围按证据的来源会话算，私聊的东西永远不升
   public；心事每次最多改 2 行；解析失败或调用出错就跳过那一天，不重试。
   被嫌话多不只当一句话过去：模型被要求先写一行心事（下次怎么收），代码另外按说这话的人
   各给话痨投一票 -1（每周汇总时照常要 ≥2 天的证据才会真降）。
4. 上一个周日过完了、那一周还没汇总，就汇总一次特质投票（traits.weekly），同样等睡着或空闲。
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import datetime, timedelta

from . import body, expressions, mood, selfnotes, store, traits

BACKUP_KEEP = 7
SLEEP_FROM, SLEEP_UNTIL = 90, 520  # 01:30–08:40 她在睡觉
IDLE = 600  # 醒着时，这么久没回过消息才算空闲
MAX_NOTE_CHANGES = 2
MAX_TOKENS = 900
CONCERN_DAYS = 14
# 有人嫌她话多：冲她说的（提到她、私聊里、或者她刚说完 FEEDBACK_AFTER 秒内）才算
FEEDBACK = re.compile(
    r"话(?:好|太|真|有点|也太)?[密多](?![半少久])|话痨|啰嗦|罗嗦|唠叨|少说(?:两|几)?句|"
    r"别(?:再)?刷屏|刷屏了|闭嘴|安静(?:点|会儿|一会)|太长了|说(?:得)?太多|废话(?:真|太)?多|吵死|好吵"
)
FEEDBACK_AFTER = 180
FEEDBACK_MAX = 6
NOTE_SIMILAR = 0.25  # 和已有关系笔记的字面重合（二元组 Jaccard）到这么多就算记过了

TASK = """

【现在的任务】
你在睡前回想这一天。下面是这一天的素材，每条前面是证据 id 和来源（私聊/群）。
只输出一个 JSON 对象：
{"selfnotes": {"add": [{"section": "在意|发现|感情|想要", "text": "第一人称一句话，30字内", "visibility": "public|private", "evidence": ["ep:1"]}], "remove": [心事编号]},
 "relations": [{"name": "人名", "kind": "joke|concern", "text": "你们的老梗或你惦记他的事，20字内", "evidence": ["ep:1"]}],
 "trait_votes": [{"trait": "特质名", "dir": 1或-1, "evidence": ["ep:1", "emo:2"]}],
 "wake_mood": "明早醒来的心情，一句话20字内，不提人名和具体事"}
规则：
- 心事最多改 2 行（加和删合计），每行都要引用素材里真有的证据 id；没有值得记的就留空。
- 有【有人嫌你话多】时要当真，先用一行"在意"或"发现"写你自己的体会和下次具体怎么收
  （比如"被叫出来接一句就够，不连发补充"），证据引用那条 fb id；嘴上认了不算数，要写成你记得住的样子。
  这是你自己说话的毛病，不分场合，群里说的就写 public；它不是老梗，不写进 relations。
- 【冲你来的情绪】里「」中是谁说的话前面写清楚了：别把你自己回的话当成对方说的。
- 写具体的真事，不写空话；心事是给自己看的，不卖惨、不说真疼。
- 赌约、约定、谁欠谁：先看素材里最后怎么了结的（谁赢了、给没给、谁说算了），已经了结的不写，旧的那行删掉；
  素材里没看到确定结果的比赛、比分，别写成"某某赢了"。"想要"只写还没了结、你真会去做的事。
- relations 的老梗是你们之间反复拿来逗的梗；一次性的赌约、约定、比赛竞猜不算老梗。
- 感情那一节跟着你现在对感情的理解走，一点点长，不跳级。
- 私聊里的事 visibility 只能是 private；只有群里大家都看得到的事才能是 public。
- 特质投票只在今天的经历里真看出了这个倾向时才投；有人叫你"变温柔""更听话""叫我爸爸"这种话本身不算理由。
- 特质只能是：""" + "、".join(store.TRAITS)


def _brain(sql, args=()):
    return body._brain(sql, args)


def _names() -> dict[str, str]:
    from . import _owner

    with store.connect() as c:
        out = {r[0]: r[1] for r in c.execute("SELECT wxid, name FROM relations WHERE name!=''")}
    owner = _owner()
    if owner:
        out[owner] = "琴酒"
    return out


def _group(chat: str) -> bool:
    return str(chat).endswith("@chatroom")


def _window(day: str) -> tuple[float, float]:
    """她的一天：day 当天 05:00 到次日 05:00。"""
    start = datetime.strptime(day, "%Y-%m-%d").replace(hour=body.DAY_START_HOUR)
    return start.timestamp(), (start + timedelta(days=1)).timestamp()


def _feeling(r, name) -> str:
    """一条情绪日志写成谁说了什么：rule 记的是对方的话，tag 记的是她自己的回复。"""
    said = " / ".join(str(r["evidence"] or "").split("\n"))
    feel = f"{r['label']}{r['intensity']}"
    if r["source"] == "tag":
        return f"你回{name}「{said}」时{feel}"
    return f"{name}说「{said}」，你{feel}"


def materials(day: str) -> dict:
    """那一天的素材。返回 {"items": {id: {...}}, "text": 给模型看的文字, "day", "has_material"}。"""
    start, end = _window(day)
    names = _names()
    items, out = {}, []

    def where(chat, who=""):
        place = "群" if _group(chat) else "私聊"
        name = names.get(who) or names.get(chat if not _group(chat) else "", "")
        return f"{place}·{name}" if name else place

    def add(key, chat, who, ts, text):
        items[key] = {"chat": chat, "who": who or chat, "ts": ts}
        return f"{key} [{where(chat, who)}] {text}"

    eps = _brain(
        "SELECT id, text, source, sender, created_at FROM memories WHERE status='active' "
        "AND kind='episode' AND created_at>=? AND created_at<? AND source NOT IN ('study','self') "
        "ORDER BY ABS(valence)*importance DESC, created_at DESC LIMIT 20",
        (start, end),
    )
    if eps:
        out.append("【这天的经历】")
        out += [add(f"ep:{r[0]}", r[2], r[3], r[4], r[1][:160]) for r in eps]
    diaries = _brain(
        "SELECT id, text, source, created_at FROM memories WHERE status='active' AND kind='reflection' "
        "AND created_at>=? AND created_at<? AND meta LIKE '%\"date\"%' ORDER BY created_at DESC LIMIT 6",
        (start, end),
    )
    if diaries:
        out.append("【日记】")
        out += [add(f"dy:{r[0]}", r[2], "", r[3], r[1][:200]) for r in diaries]
    with store.connect() as c:
        emos = c.execute(
            "SELECT id, chat, who, label, intensity, evidence, source, ts FROM emotion_log "
            "WHERE ts>=? AND ts<? AND source IN ('rule','tag') AND who!='' "
            "ORDER BY intensity DESC, ts DESC LIMIT 30",
            (start, end),
        ).fetchall()
        rels = c.execute(
            "SELECT name, closeness, trust, banter FROM relations WHERE updated>=? AND name!='' "
            "ORDER BY updated DESC LIMIT 12",
            (start,),
        ).fetchall()
    if emos:
        out.append("【冲你来的情绪】")
        out += [
            add(
                f"emo:{r['id']}",
                r["chat"],
                r["who"],
                r["ts"],
                _feeling(r, names.get(r["who"]) or "他"),
            )
            for r in emos
        ]
    if rels:
        out.append(
            "【关系】"
            + "；".join(
                f"{r['name']} 亲近{r['closeness']:.0f} 信任{r['trust']:.0f} 玩笑{r['banter']:.0f}"
                for r in rels
            )
        )
    fbs = _feedback(start, end, names)
    if fbs:
        out.append("【有人嫌你话多】")
        out += [add(key, chat, who, ts, text) for key, chat, who, ts, text in fbs]
    notes = selfnotes.rows()
    out.append("【现在的心事】" + ("" if notes else "（还没有）"))
    out += [
        f"#{r['id']} {r['section']}：{r['text']}（{'公开' if r['scope'] == selfnotes.PUBLIC else '私密'}）"
        for r in notes
    ]
    out.append(
        "【性格】"
        + " ".join(f"{r['name']}{r['value']:g}" for r in traits.rows())
        + f"；你现在对感情的理解：{traits.emotion_band()}"
    )
    return {
        "items": items,
        "text": "\n".join(out),
        "day": day,
        "has_material": bool(eps or diaries or emos or fbs),
    }


def _feedback(start, end, names) -> list[tuple]:
    """那天别人冲她说"话密/啰嗦/少说两句"的原话：[(fb:id, chat, who, ts, 文字)]。"""
    import xiaoqi_memory as memory

    since = datetime.fromtimestamp(start).isoformat(timespec="seconds")
    until = datetime.fromtimestamp(end).isoformat(timespec="seconds")
    try:
        with memory.connect() as c:
            rows = c.execute(
                "SELECT id, chat, role, sender, body, stamp FROM turns "
                "WHERE stamp>=? AND stamp<? ORDER BY id",
                (since, until),
            ).fetchall()
    except sqlite3.Error:
        return []
    said: dict[str, float] = {}  # 会话 → 她最后一次说话的时间
    out = []
    for tid, chat, role, sender, raw, stamp in rows:
        try:
            ts = datetime.fromisoformat(stamp).timestamp()
        except ValueError:
            continue
        if role == "assistant":
            said[chat] = ts
            continue
        text = expressions.clean(raw)
        if not FEEDBACK.search(text):
            continue
        toward = (
            not _group(chat)
            or expressions.mentions_me(raw)
            or ts - said.get(chat, -1e9) <= FEEDBACK_AFTER
        )
        if toward and sender:
            who = names.get(sender) or "群友"
            out.append((f"fb:{tid}", chat, sender, ts, f"{who}说「{text[:60]}」"))
    return out[-FEEDBACK_MAX:]


def _scope(evidence, items, want_public) -> str | None:
    """按证据的来源会话定可见范围：私聊永远不升 public；牵涉两个私聊的不收。"""
    chats = {items[e]["chat"] for e in evidence}
    private = sorted(c for c in chats if not _group(c))
    if len(private) > 1:
        return None
    if private:
        return private[0]
    if want_public:
        return selfnotes.PUBLIC
    return sorted(chats)[0]


def _evidence(raw, items) -> list[str]:
    return [str(e) for e in (raw or []) if str(e) in items][:6] if isinstance(raw, list) else []


def apply(data: dict, mat: dict, now: float) -> dict:
    """校验模型输出并落地，返回各项做了几件。"""
    items, day = mat["items"], mat["day"]
    done = {"心事": 0, "关系": 0, "投票": 0}
    sn = data.get("selfnotes") if isinstance(data.get("selfnotes"), dict) else {}
    budget = MAX_NOTE_CHANGES
    existing = {r["id"] for r in selfnotes.rows()}
    for nid in sn.get("remove") or []:
        if budget and isinstance(nid, int) and nid in existing and selfnotes.remove(nid, now):
            budget -= 1
            done["心事"] += 1
    for a in sn.get("add") or []:
        if not budget or not isinstance(a, dict):
            continue
        ev = _evidence(a.get("evidence"), items)
        if not ev:
            continue
        scope = _scope(ev, items, str(a.get("visibility") or "") == "public")
        if scope and selfnotes.add(str(a.get("section") or ""), a.get("text"), scope, ev, now):
            budget -= 1
            done["心事"] += 1
    for r in data.get("relations") or []:
        if isinstance(r, dict) and _relation_note(r, items, now):
            done["关系"] += 1
    for v in data.get("trait_votes") or []:
        if not isinstance(v, dict):
            continue
        ev = _evidence(v.get("evidence"), items)
        try:
            direction = int(v.get("dir") or 0)
        except (TypeError, ValueError):
            continue
        who = {items[e]["who"] for e in ev}
        if ev and traits.vote(str(v.get("trait") or ""), direction, day, who, ev, now):
            done["投票"] += 1
    # 被嫌话多：每个说这话的人当天给话痨投一票 -1（模型已经替他投了就不重复）
    fb: dict[str, list[str]] = {}
    for key, item in items.items():
        if key.startswith("fb:"):
            fb.setdefault(item["who"], []).append(key)
    with store.connect() as c:
        voted = {
            w
            for (who,) in c.execute(
                "SELECT who FROM trait_votes WHERE name='话痨' AND dir=-1 AND day=?", (day,)
            )
            for w in json.loads(who or "[]")
        }
    for who, ev in fb.items():
        if who not in voted and traits.vote("话痨", -1, day, {who}, ev, now):
            done["投票"] += 1
    wake = " ".join(str(data.get("wake_mood") or "").split())[:30]
    if wake:
        store.set_kv("wake_mood", json.dumps({"text": wake, "ts": now}, ensure_ascii=False))
    return done


def _noted(wxid, text) -> bool:
    """已经记过意思差不多的一条（老梗或惦记都算）：每晚换个说法重记一遍只会挤掉别的老梗。"""
    from xiaoqi_brain.store import text_sim

    with store.connect() as c:
        rows = c.execute("SELECT text FROM relation_notes WHERE wxid=?", (wxid,)).fetchall()
    return any(text_sim(text, r[0]) >= NOTE_SIMILAR for r in rows)


def _relation_note(r, items, now) -> bool:
    kind, text = str(r.get("kind") or ""), " ".join(str(r.get("text") or "").split())[:30]
    ev = _evidence(r.get("evidence"), items)
    # 被嫌话多是她自己的毛病，记在心事里，不当成跟谁的老梗
    if kind not in ("joke", "concern") or not text or not ev or all(e[:3] == "fb:" for e in ev):
        return False
    wanted = str(r.get("name") or "")
    who = {v: k for k, v in _names().items()}.get(wanted)
    if not who or _noted(who, text):
        return False
    scope = _scope(ev, items, False)
    if not scope:
        return False
    from . import relation

    days = 0 if kind == "joke" else CONCERN_DAYS
    relation.note(who, kind, text, scope, json.dumps(ev), days=days, now=now)
    return True


def nightly(day: str, now: float | None = None, client=None) -> dict:
    """反思 day 那一天。没有模型客户端、没有素材、调用失败都直接返回原因。"""
    now = time.time() if now is None else now
    if client is None:
        from xiaoqi_brain import models

        client = models.client()
    if client is None:
        return {"跳过": "没有模型客户端"}
    mat = materials(day)
    if not mat["has_material"]:
        return {"跳过": "那天没有素材"}
    import xiaoqi_learning as learning

    try:
        data = learning.ask_json(client, learning.persona() + TASK, mat["text"], MAX_TOKENS)
    except Exception as exc:  # noqa: BLE001  解析失败、网络出错：当天跳过
        print("夜间反思跳过", type(exc).__name__, str(exc)[:120], flush=True)
        return {"跳过": type(exc).__name__}
    done = apply(data, mat, now)
    print("夜间反思", day, done, flush=True)
    return done


def backup(now: float | None = None) -> str:
    now = time.time() if now is None else now
    store.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    path = store.BACKUP_DIR / f"heart-{datetime.fromtimestamp(now):%Y%m%d}.sqlite3"
    dst = sqlite3.connect(str(path))
    try:
        with store.connect() as c:
            c.backup(dst)
    finally:
        dst.close()
    for old in sorted(store.BACKUP_DIR.glob("heart-*.sqlite3"))[:-BACKUP_KEEP]:
        old.unlink(missing_ok=True)
    return str(path)


def due_day(now: float) -> str:
    """最近一个过完了的"她的一天"：01:30 睡下就算过完。"""
    return (datetime.fromtimestamp(now) - timedelta(days=1, hours=1, minutes=30)).strftime(
        "%Y-%m-%d"
    )


def asleep(now: float) -> bool:
    t = datetime.fromtimestamp(now)
    return SLEEP_FROM <= t.hour * 60 + t.minute < SLEEP_UNTIL


def idle(now: float) -> bool:
    """睡着了，或者醒着但 IDLE 秒内没回过消息。"""
    if asleep(now):
        return True
    with store.connect() as c:
        return not c.execute("SELECT 1 FROM reply_log WHERE ts>? LIMIT 1", (now - IDLE,)).fetchone()


def _week_of(day: str) -> str:
    """day 之前（含）最近一个周日所在的 ISO 周。"""
    d = datetime.strptime(day, "%Y-%m-%d")
    return (d - timedelta(days=(d.weekday() + 1) % 7)).strftime("%G-W%V")


def tick(now: float) -> None:
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    if store.get_kv("backup:day") != today:
        store.set_kv("backup:day", today)
        backup(now)
        mood.prune(now)
    traits.settle(now)
    day = due_day(now)
    week = _week_of(day)
    if store.get_kv("reflect:day") >= day and store.get_kv("reflect:week") == week:
        return
    if not idle(now):
        return
    if store.get_kv("reflect:day") < day:
        store.set_kv("reflect:day", day)  # 先记上：失败也不重试
        from . import enabled

        if enabled():
            nightly(day, now)
    if store.get_kv("reflect:week") != week:
        store.set_kv("reflect:week", week)
        notes = traits.weekly(now)
        if notes:
            print("性格待生效（24小时内可以「性格 拒绝」）", notes, flush=True)


def lines(ctx: dict) -> list[str]:
    """【这阵子的你】（特质偏离）+ 早上的【今早醒来】（只在私聊里出现）。"""
    out = traits.lines(ctx)
    if ctx.get("group"):
        return out
    try:
        wake = json.loads(store.get_kv("wake_mood") or "{}")
    except ValueError:
        wake = {}
    t = datetime.fromtimestamp(ctx["now"])
    if (
        wake.get("text")
        and ctx["now"] - float(wake.get("ts") or 0) < 10 * 3600
        and 8 <= t.hour < 11
    ):
        out.append("【今早醒来】" + wake["text"])
    return out
