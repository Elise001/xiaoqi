"""Confirmed personal memory, bounded conversational context and attributable corrections."""

import calendar
import json
import re
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import xiaoqi_common as common
import xiaoqi_identity as identity
import xiaoqi_wechat_db as wechat_db
from xiaoqi_common import text_terms

ROOT = Path(__file__).resolve().parent
DB = ROOT / "xiaoqi5_memory.sqlite3"
ROLE = identity.load_role()
VOICE_PREFIX = "[对方的微信语音转写]"
SENSITIVE = re.compile(
    r"密码|验证码|银行卡|身份证|token|api[_ -]?key|secret|私钥|住址|手机号|卡号", re.I
)
WXID_PREFIX = re.compile(r"^(?:wxid_[A-Za-z0-9_\-]+|[A-Za-z0-9_\-]{5,})[:：]\s*")
WEEKDAYS = "一二三四五六日"
NOW_HEAD = "【现在这句】"
MEDIA_PAYLOAD = "图片/视频内容："


def _newest(raw):
    text = str(raw or "")
    # 旧队列里的 payload 还带着这种前缀
    text = text.rsplit("当前最新文字，请优先回答此处的问题：", 1)[-1]
    if NOW_HEAD in text:
        # answer_prompt 的末段：【现在这句】谁在说那一行，下一行起才是他打的字
        text = text.rsplit(NOW_HEAD, 1)[-1].partition("\n")[2]
    return text.strip()[:1000]


def _terms(value):
    return text_terms(_newest(value))


def _clean_item(value):
    return re.sub(r"\s+", " ", str(value)).strip().strip('「」“”" 。！!')


def _fact_parts(item):
    """Recognize explicit fields and self-statements; arbitrary notes remain unkeyed."""
    text = _clean_item(item)
    if text.startswith("主动告知："):
        text = text[len("主动告知：") :]
    text = re.sub(r"^(?:请)?记住[：: ]*", "", text)
    match = re.fullmatch(
        r"(?:我(?:现在|目前|以后)?)?(更|最)?(不再喜欢|不喜欢|喜欢)(.+?)(?:了)?", text
    )
    if match:
        intensity, verb, subject = match.groups()
        subject = _clean_item(subject)
        if intensity and verb == "喜欢":
            return "首选喜好", subject
        return "喜好/" + subject.casefold(), "不喜欢" if verb != "喜欢" else "喜欢"
    match = re.fullmatch(r"(喜好|不喜欢)[：:](.+)", text)
    if match:
        return "喜好/" + _clean_item(match[2]).casefold(), "喜欢" if match[
            1
        ] == "喜好" else "不喜欢"
    for pattern, slot in (
        (r"(?:以后|今后)(?:请)?(?:叫我|称呼我)(.+)", "称呼"),
        (r"我(?:现在|目前)?(?:叫|的名字是|的昵称是)(.+)", "称呼"),
        (r"我(?:现在|目前)?在(.+?)(?:工作|上班)", "工作地点"),
        (r"我(?:现在|目前)?(?:住在|居住在)(.+)", "居住地"),
    ):
        match = re.fullmatch(pattern, text)
        if match:
            return slot, _clean_item(match[1])
    match = re.fullmatch(r"我(?:现在|目前|以后)?的(.{1,18}?)(?:改成|改为|更新为|是)(.+)", text)
    if match:
        return _clean_item(match[1]), _clean_item(match[2])
    match = re.fullmatch(r"([^：:，。！？]{1,18})[：:](.+)", text)
    if match:
        slot = _clean_item(match[1])
        if slot in {"昵称", "名字"}:
            slot = "称呼"
        return slot, _clean_item(match[2])
    return "", ""


def _vault_table(c):
    c.execute("""CREATE TABLE IF NOT EXISTS memory_vault(
        id INTEGER PRIMARY KEY AUTOINCREMENT,chat TEXT NOT NULL,item TEXT NOT NULL,
        category TEXT NOT NULL DEFAULT 'fact',created TEXT NOT NULL,
        slot TEXT NOT NULL DEFAULT '',active INTEGER NOT NULL DEFAULT 1,
        source_text TEXT NOT NULL DEFAULT '',source_key TEXT NOT NULL DEFAULT '',
        sender TEXT NOT NULL DEFAULT '',supersedes INTEGER,series INTEGER,
        updated TEXT NOT NULL DEFAULT '',source_time REAL NOT NULL DEFAULT 0,
        source_order INTEGER NOT NULL DEFAULT 0)""")
    c.execute("CREATE INDEX IF NOT EXISTS vault_current ON memory_vault(chat,active,id)")
    c.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS vault_current_slot ON memory_vault(chat,slot) WHERE active=1 AND slot<>''"
    )
    c.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS vault_source_event ON memory_vault(chat,source_key) WHERE source_key<>''"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS memory_receipts(chat TEXT NOT NULL,event_key TEXT NOT NULL,PRIMARY KEY(chat,event_key))"
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS pending_memory(chat TEXT PRIMARY KEY,command TEXT NOT NULL,source TEXT NOT NULL,event_key TEXT NOT NULL,sender TEXT NOT NULL,expires REAL NOT NULL)"
    )


def _create_schema(c):
    c.execute("PRAGMA journal_mode=WAL")  # 写进库文件，之后每条连接都是 WAL
    c.execute(
        "CREATE TABLE IF NOT EXISTS turns(id INTEGER PRIMARY KEY AUTOINCREMENT,chat TEXT NOT NULL,role TEXT NOT NULL,body TEXT NOT NULL,stamp TEXT NOT NULL,event_key TEXT UNIQUE,sender TEXT NOT NULL DEFAULT '')"
    )
    c.execute("CREATE INDEX IF NOT EXISTS turns_chat_id ON turns(chat,id)")
    c.execute("CREATE INDEX IF NOT EXISTS turns_stamp ON turns(stamp)")
    c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS turn_search USING fts5(tokens)")
    _vault_table(c)


@contextmanager
def connect():
    """短连接；块内是一个事务，块结束提交。块里别做联网这类慢事，否则一直占着写锁。"""
    c = sqlite3.connect(DB, timeout=15)
    try:
        c.execute("PRAGMA synchronous=NORMAL")
        common.schema_once(c, DB, _create_schema)
        with c:
            yield c
    finally:
        c.close()


def _config_value(key):
    return str(json.loads(common.CONFIG.read_text(encoding="utf-8-sig")).get(key) or "")


def __getattr__(name):
    # memory.OWNER_ID / memory.SELF_ID 用到时才读 config.json，import 本模块不依赖配置文件
    if name == "OWNER_ID":
        return _config_value("owner_wxid")
    if name == "SELF_ID":
        return _config_value("approved_account_wxid")
    raise AttributeError(name)


def _brain():
    """长期记忆（xiaoqi_brain）是事实的唯一来源；关掉时就是没有长期记忆，不退回别的表。"""
    import xiaoqi_brain

    return xiaoqi_brain if xiaoqi_brain.is_enabled() else None


def enabled(chat, sender=""):
    import xiaoqi_privacy as privacy

    return privacy.memory_allowed(chat, sender)


def record(chat, role, body, event_key=None, sender="", when=None):
    """写一条聊天原文。when 是原消息的时间戳（停机补回的消息用它，不用写入时刻）。"""
    if not chat or role not in {"user", "assistant"} or not enabled(chat, sender):
        return
    body = str(body or "").strip()[:1200]
    if not body:
        return
    sender = str(sender or (chat if role == "user" and not str(chat).endswith("@chatroom") else ""))
    with connect() as c:
        inserted = c.execute(
            "INSERT OR IGNORE INTO turns(chat,role,body,stamp,event_key,sender) VALUES(?,?,?,?,?,?)",
            (
                str(chat),
                role,
                body,
                (datetime.fromtimestamp(when) if when else datetime.now()).isoformat(
                    timespec="seconds"
                ),
                event_key,
                sender,
            ),
        )
        if not inserted.rowcount:
            # 同一个 event_key 已经记过：长期记忆也处理过了
            return
        c.execute(
            "INSERT INTO turn_search(rowid,tokens) VALUES(?,?)",
            (inserted.lastrowid, " ".join(sorted(_terms(body)))),
        )
    try:
        brain = _brain()
        if brain:
            brain.ingest_message(str(chat), role, body, sender=sender)
    except Exception as exc:
        print("长期记忆摄入跳过", type(exc).__name__, str(exc)[:120], flush=True)


def recall_chat(chat, query, sender="", limit=5):
    if not chat or not enabled(chat, sender):
        return "当前会话未启用记忆。"
    terms = sorted(_terms(query))[:30]
    if not terms:
        return "没有可检索的具体话题。"
    match = " OR ".join('"' + term + '"' for term in terms)
    with connect() as c:
        rows = c.execute(
            "SELECT turns.role,turns.body,turns.stamp,turns.sender FROM turn_search "
            "JOIN turns ON turns.id=turn_search.rowid WHERE turn_search MATCH ? AND turns.chat=? "
            "ORDER BY bm25(turn_search) LIMIT ?",
            (match, str(chat), limit * 2),
        ).fetchall()
    accept = context_filter(chat)
    lines = []
    for role, body, stamp, author in rows:
        if accept(body):
            label = "我" if role == "assistant" else "对方" if author == sender else "群友"
            lines.append(f"{stamp} {label}：{body[:240]}")
    return "\n".join(lines[:limit]) or "档案中暂时没有找到相关记录。"


def _safe_memory(value, limit=180):
    value = re.sub(r"\s+", " ", str(value or "")).strip()
    return bool(
        value
        and len(value) <= limit
        and not SENSITIVE.search(value)
        and not re.search(r"(?i)\b(?:sk-[A-Za-z0-9_-]{8,}|bearer\s+\S+)\b|https?://", value)
    )


def context_filter(chat):
    if str(chat).endswith("@chatroom") or not enabled(chat):
        return lambda text: True
    with connect() as c:
        rows = c.execute(
            "SELECT item,slot,active FROM memory_vault WHERE chat=? ORDER BY id", (str(chat),)
        ).fetchall()
    current = {slot: _fact_parts(item)[1] for item, slot, active in rows if active and slot}
    retired_slots = {slot for _, slot, active in rows if not active and slot} - current.keys()
    active_texts = {_clean_item(item) for item, _, active in rows if active}
    retired = [
        _clean_item(item)
        for item, slot, active in rows
        if not active and _clean_item(item) not in active_texts
    ]

    def accept(text):
        slot, value = _fact_parts(text)
        if slot in retired_slots:
            return False
        if slot and slot in current:
            return value == current[slot]
        cleaned = _clean_item(text)
        return not any(old and old in cleaned for old in retired)

    return accept


def _preferences(chat):
    """确认记忆里的回复偏好（私聊）；调用方已经确认过这个聊天开着记忆。"""
    if str(chat).endswith("@chatroom"):
        return ""
    with connect() as c:
        rows = c.execute(
            "SELECT item FROM memory_vault WHERE chat=? AND active=1 AND category='preference' ORDER BY id DESC LIMIT 5",
            (str(chat),),
        ).fetchall()
    return "\n".join("- " + row[0] for row in reversed(rows))


# 一天里的时段（到几点为止）和这个点大家一般在干嘛：让她知道早上八点是起床上班，不是“不睡觉”
DAY_PARTS = (
    (5, "凌晨"),
    (7, "清晨"),
    (11, "上午"),
    (13, "中午"),
    (17, "下午"),
    (19, "傍晚"),
    (23, "晚上"),
    (24, "深夜"),
)
DAY_PART_HINT = {
    "凌晨": "夜猫子的时间",
    "清晨": "大家刚起床",
    "上午": "大家在上班上课",
    "中午": "午饭午休的点",
    "下午": "大家在上班上课",
    "傍晚": "下班放学、吃晚饭",
    "晚上": "下班后的空闲时间",
    "深夜": "夜猫子的时间",
}
# 最近聊天里相邻两条隔了这么久，就算另起一段，标上时间
CHAT_GAP = timedelta(hours=3)


def day_part(hour):
    return next(name for end, name in DAY_PARTS if hour < end)


def _stamp_time(stamp):
    try:
        return datetime.fromisoformat(str(stamp)).replace(tzinfo=None)
    except ValueError:
        return None


def when_label(moment, now):
    """「昨晚 00:57」「今天上午 08:00」「10月28日晚上 21:15」这种说法。"""
    days = (now.date() - moment.date()).days
    part = day_part(moment.hour)
    if days == 0 and moment.hour < 5 <= now.hour:
        day = "昨晚"  # 今天凌晨的事，到了白天说起来就是“昨晚”
    elif days == 0:
        day = "今天" + part
    elif days == 1:
        day = "昨晚" if part in ("晚上", "深夜") else "昨天" + part
    else:
        day = f"{moment.month}月{moment.day}日{part}"
    return f"{day} {moment:%H:%M}"


def _span(delta):
    hours = delta.total_seconds() / 3600
    return f"约 {round(hours / 24)} 天" if hours >= 36 else f"约 {max(1, round(hours))} 小时"


def recent_chat_block(entries, now):
    """【最近聊天】：entries 是 [(时间, 行)]。隔了几个小时的旧段落前面标上是什么时候、距今多久。
    这段怎么读（每行开头是谁、旧段落只是背景）写在静态规矩里（xiaoqi_replies._STYLE_RULES）。"""
    out, prev = [], None
    for moment, line in entries:
        if moment and (prev is None or moment - prev >= CHAT_GAP):
            if now - moment >= CHAT_GAP:
                out.append(
                    f"（以下是{when_label(moment, now)} 的聊天，距现在{_span(now - moment)}）"
                )
            elif prev is not None:
                out.append(
                    f"（隔了{_span(moment - prev)}，以下是{when_label(moment, now)} 起的聊天）"
                )
        out.append(line)
        prev = moment or prev
    return "【最近聊天】\n" + "\n".join(out)


# 【最近聊天】给几行：群里平时 12 行；最近 12 行都在 10 分钟内（聊得正热闹）放到 20 行，
# 不然一来一回几分钟就翻过去，谁在回谁、谁是谁就接不上了
GROUP_LINES, LIVELY_LINES, PRIVATE_LINES = 12, 20, 10
LIVELY_SPAN = timedelta(minutes=10)


def visible_lines(lines, group):
    """lines 是 [(时间, 行)]，按时间从旧到新；返回要给她看的那几行。"""
    if not group:
        return lines[-PRIVATE_LINES:]
    shown = lines[-GROUP_LINES:]
    first, last = shown[0][0] if shown else None, lines[-1][0] if lines else None
    if len(lines) > GROUP_LINES and first and last and last - first < LIVELY_SPAN:
        return lines[-LIVELY_LINES:]
    return shown


# 问她之前或接下来押哪边时，近期聊天可能已被别的话题挤出上下文。
_POSITION_QUESTION = re.compile(
    r"(?:你|肥鱼|鲸鱼)[^。！？!?\n]{0,20}(?:押|压|赌|下注|看好|支持|预测)"
)
_OWN_POSITION = re.compile(r"(?:我|本鱼)[^。！？!?\n]{0,12}(?:押|压|赌|下注|看好|支持)")


def previous_positions(chat, topic, reference, before, accept):
    """找本会话以前的本人表态，供指向她立场的追问参考。"""
    if not _POSITION_QUESTION.search(topic):
        return ""
    start = (reference - timedelta(days=3)).isoformat(timespec="seconds")
    end = min(reference + timedelta(seconds=1), before or reference + timedelta(seconds=1))
    with connect() as c:
        rows = c.execute(
            "SELECT body,stamp FROM turns WHERE chat=? AND role='assistant' AND stamp>=? AND stamp<? "
            "AND (body LIKE '%押%' OR body LIKE '%压%' OR body LIKE '%赌%' "
            "OR body LIKE '%下注%' OR body LIKE '%看好%' OR body LIKE '%支持%') "
            "ORDER BY stamp DESC,id DESC LIMIT 30",
            (str(chat), start, end.isoformat(timespec="seconds")),
        ).fetchall()
    picked = [(body, stamp) for body, stamp in rows if _OWN_POSITION.search(body) and accept(body)]
    # 显式点到的战队、选手或赛事代号用完整词匹配，优先找回同一场的表态。
    named = set(re.findall(r"[a-z][a-z0-9]*", topic.casefold()))
    if named:

        def matches(row):
            return len(named.intersection(re.findall(r"[a-z][a-z0-9]*", row[0].casefold())))

        ranked = [(matches(row), row) for row in picked]
        picked = [row for score, row in sorted(ranked, key=lambda item: -item[0]) if score]
    picked = sorted(picked[:4], key=lambda row: row[1], reverse=True)
    if not picked:
        return ""
    lines = [
        f"- {stamp[:16].replace('T', ' ')} 你：{_one_line(body, 180)}"
        for body, stamp in reversed(picked)
    ]
    return "【以前的相关表态】\n" + "\n".join(lines)


# 收消息时把引用写成「引用 某人：“内容”」或「引用了 某人 的消息」（xiaoqi_bot）
_QUOTE = re.compile(
    r"「引用\s*([^：:\n「」]{1,30})[：:]“(.*?)”」|「引用了\s*(.+?)\s*的消息」", re.S
)
_MEDIA_WORD = re.compile(r"^\[(图片|动画表情|表情|视频|语音|文件|链接)\]$")
_MEDIA_TURN = re.compile(r"^\[发了图片/视频[：:](.*)\]$", re.S)
_AT_HINT = re.compile(r"（这句@了([^）]+)）")


def _one_line(text, limit=0):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[:limit] + "…" if limit and len(text) > limit else text


def _quoted(content):
    """被引用的那句：引用里套引用时微信给的是整段 XML，只留标题。"""
    content = str(content or "")
    if "<msg" in content or "<?xml" in content:
        title = re.search(r"<title>(.*?)</title>", content, re.S)
        content = title.group(1) if title else ""
    return _one_line(content, 80)


def split_message(text, me=()):
    """一条群消息拆成（自己打的字，[(被引用的人, 被引用的内容)]，开头 @ 了我没有）。"""
    quotes = []

    def take(m):
        quotes.append(((m.group(1) or m.group(3) or "").strip(), _quoted(m.group(2))))
        return " "

    said = _QUOTE.sub(take, str(text or ""))
    at_me = False
    names = "|".join(re.escape(n) for n in sorted(set(me), key=len, reverse=True) if n)
    if names:
        stripped = re.sub(rf"^\s*(?:[@＠](?:{names})[\s  ，,：:]*)+", "", said)
        at_me = stripped != said
        said = stripped
    return _one_line(said), quotes, at_me


# 收消息时引用她自己的消息写成「引用 你自己：“…”」（xiaoqi_inbox）；旧记录里是她的名字
SELF_QUOTE = "你自己"
# 收消息时加在正文里的提示行（xiaoqi_inbox）：程序写的，不是对方打的字，单独成行给她看
_INBOX_HINT = re.compile(r"【(?:他上一句|你刚就这张图回过|刚有人嫌你话多)[：:][^】]*】")


def strip_inbox_hints(text):
    """去掉【他上一句：…】【你刚就这张图回过：…】【刚有人嫌你话多：…】，返回 (正文, [提示行])。"""
    hints = _INBOX_HINT.findall(str(text or ""))
    return _INBOX_HINT.sub(" ", str(text or "")).strip(), hints


def _quote_phrase(who, content, me):
    """「引用了 万剑一 发的图片」；引用的是她自己就写「引用了你自己发的图片」。"""
    who = SELF_QUOTE if who in me or who == SELF_QUOTE else f" {who or '别人'} "
    kind = _MEDIA_WORD.match(content or "")
    if kind:
        return f"引用了{who}发的{kind.group(1)}"
    if content:
        return f"引用了{who}的话：“{content}”"
    return f"引用了{who}的一条消息"


def attribute(speaker, text, me=()):
    """聊天记录里的一行：谁说的、在引用谁、是不是在 @ 我，写明白不留歧义。"""
    media = _MEDIA_TURN.match(str(text or "").strip())
    if media:
        # 看图描述里抄了截图上的数字，留长一点
        return f"{speaker} 发了一张图片/视频（看图模型说：{_one_line(media.group(1), 400)}）"
    said, quotes, at_me = split_message(text, me)
    extras = [_quote_phrase(who, content, me) for who, content in quotes[:1]]
    if at_me:
        extras.append("@了你")
    if not extras:
        return f"{speaker}：{_one_line(said, 200)}"
    head = f"{speaker} " + "，".join(extras)
    return f"{head}，说：{_one_line(said, 200)}" if said else head


def answer_prompt(chat, original, sender="", accept=None, source_time=0, db=None):
    """Assemble one attributed conversation, then add only relevant memories."""
    latest = _newest(original)
    accept = accept or context_filter(chat)
    group = str(chat).endswith("@chatroom")
    import xiaoqi_social_graph as social_graph

    db = db or wechat_db.current()
    owner = _config_value("owner_wxid")
    me = tuple(identity.ALIASES) + ((identity.name(),) if identity._nickname else ())
    me_label = (identity.name() if identity._nickname else "大肥鱼") + "（你）"
    # 认不出名字的群友按出场顺序编号，同一个人在这段里始终是同一个称呼
    unnamed = {}

    def display(author):
        if author and author == owner:
            return "琴酒"
        value = social_graph.get_member_name(chat, author, db=db) if author else ""
        if value and value != author and not str(value).startswith("wxid_"):
            return value.replace("🔥", "火")
        if not group:
            return "对方"
        return unnamed.setdefault(author, f"群友{len(unnamed) + 1}")

    friendly = display(sender)
    # 正文前的「昵称: 」「@大肥鱼 wxid_xxx:」是原始格式，不是对方说的话
    raw_now = WXID_PREFIX.sub("", latest).strip()
    raw_now = re.sub(rf"^{re.escape(friendly)}[:：]\s*", "", raw_now).strip()
    if group:
        # 收消息时在正文前加了「群昵称: 」，群昵称不一定和上面的称呼一样
        raw_now = re.sub(r"^[^\n:：]{1,24}: ", "", raw_now, count=1).strip()
    raw_now = re.sub(
        r"(?m)^(?:[^\n:：]{1,24}[:：]\s*)?(?:@\S+\s+)?wxid_[A-Za-z0-9_\-]+[:：]\s*\n", "", raw_now
    ).strip()
    at_others = _AT_HINT.findall(raw_now)
    raw_now = _AT_HINT.sub("", raw_now).strip()
    raw_now, inbox_hints = strip_inbox_hints(raw_now)
    # 群里管小火、大火、黑火叫小🔥大🔥黑🔥；写成字，模型和记忆检索才认得是同一个人
    said_now = raw_now.replace("🔥", "火")
    quotes, at_me = [], False
    if group:
        said_now, quotes, at_me = split_message(said_now, me)
    # 看图任务（xiaoqi_media_context）：这句是看图描述，不是他打的字；【最近聊天】里同一张图不再列一遍
    seen_now = said_now[len(MEDIA_PAYLOAD) :] if said_now.startswith(MEDIA_PAYLOAD) else None
    # 路由提示（【对方在群里精准@了你本人】之类）留在消息里给模型看，但不拿来查记忆
    topic = re.sub(r"【[^】]*】", " ", said_now).strip()
    topic = " ".join([topic] + [f"{who} {content}" for who, content in quotes]).strip()

    allowed_memory = enabled(chat, sender)
    preferences = ""
    recent = []
    cutoff = (
        datetime.fromtimestamp(source_time + 1).isoformat(timespec="seconds")
        if source_time and source_time > 0
        else ""
    )
    if allowed_memory:
        preferences = _preferences(chat)
        with connect() as c:
            sql = "SELECT role,body,sender,stamp FROM turns WHERE chat=?"
            params = [str(chat)]
            if cutoff:
                sql += " AND stamp<=?"
                params.append(cutoff)
            # 多取几条：当前这句本身、被过滤的旧说法都会去掉
            recent = c.execute(
                sql + f" ORDER BY id DESC LIMIT {LIVELY_LINES + 4}", params
            ).fetchall()

    lines = []
    for role, body, author, stamp in reversed(recent):
        cleaned = WXID_PREFIX.sub("", _newest(body)).strip().replace("🔥", "火")
        if role == "assistant":
            # 旧回复里的（探头）（愣了半秒）不再给她看，免得照着学
            cleaned = re.sub(r"[（(][^（）()\n]{1,12}[）)]", "", cleaned).strip()
        if not cleaned or not accept(cleaned):
            continue
        # The current message is shown once, with its speaker at the end.
        if role == "user" and author == sender and cleaned in (latest, raw_now):
            continue
        seen = _MEDIA_TURN.match(cleaned) if seen_now and role == "user" else None
        if seen and author == sender and _one_line(seen.group(1))[:40] == _one_line(seen_now)[:40]:
            continue
        if role == "assistant":
            # 群里她的回复记着当时在回谁
            to = f" 回 {display(author)}" if group and author else ""
            line = f"{me_label}{to}：{_one_line(cleaned, 200)}"
        elif group:
            line = attribute(display(author), cleaned, me)
        else:
            # 看图描述里抄了截图上的数字，留长一点
            limit = 400 if cleaned.startswith("[发了图片/视频") else 200
            line = f"{display(author)}：{_one_line(cleaned, limit)}"
        time_tag = f"[{stamp[11:16]}] " if stamp and len(stamp) >= 16 else ""
        lines.append((_stamp_time(stamp), time_tag + line))
    shown = visible_lines(lines, group)

    brain_note = ""
    positions = ""
    if allowed_memory:
        reference = (
            datetime.fromtimestamp(source_time)
            if source_time
            else common.now_local().replace(tzinfo=None)
        )
        positions = previous_positions(
            chat, topic, reference, shown[0][0] if shown else None, accept
        )
        try:
            brain = _brain()
            if brain:
                brain_note = _memory_lines(
                    brain.get_memory_injection(
                        str(chat),
                        topic,
                        sender=str(sender or ""),
                        since=shown[0][0].timestamp() if shown and shown[0][0] else None,
                    ),
                    accept,
                    preferences,
                )
        except Exception as exc:
            print("长期记忆读取跳过", type(exc).__name__, str(exc)[:120], flush=True)

    social_context = social_graph.get_group_social_context(chat, sender, query=topic, db=db)
    notes = social_graph.name_notes(chat, db=db) if group else []
    if notes:
        head = social_context.rstrip() or "\n【当前相关人物】"
        social_context = head + "\n" + "\n".join("- " + n for n in notes) + "\n"
    at_hint = ""
    if group:
        import xiaoqi_mention as mention

        at_hint = mention.request_hint(
            db, chat, latest, speaker=sender, my_wxid=_config_value("approved_account_wxid")
        )
    now_dt = common.now_local().replace(tzinfo=None)  # turns.stamp 存的是本地时间，不带时区
    month_days = calendar.monthrange(now_dt.year, now_dt.month)[1]
    scene = "微信群聊" if group else "一对一私聊"
    part = day_part(now_dt.hour)
    parts = [
        f"【场景】{scene}｜{now_dt:%Y-%m-%d} 星期{WEEKDAYS[now_dt.weekday()]} "
        f"{part} {now_dt:%H:%M}（北京时间，{DAY_PART_HINT[part]}；{now_dt.month}月只有{month_days}天）",
        social_context,
    ]
    if preferences:
        parts.append("【对方的回复偏好】\n" + preferences)
    if brain_note:
        parts.append(brain_note[:650])
    if positions:
        parts.append(positions)
    if shown:
        parts.append(recent_chat_block(shown, now_dt))
    if at_hint:
        parts.append(at_hint)
    # 这一行会被 _newest 剥掉：检索、指令解析只看下面他自己打的字
    # 对他用什么语气在【当前相关人物】里，这里只写是谁
    if seen_now is not None:
        target = f"{friendly} 发了一张图片/视频，下面是看图模型的描述，不是他打的字："
        said_now = seen_now
    elif group:
        target = f"现在说话的是 {friendly}"
        for who, content in quotes[:1]:
            target += "，" + _quote_phrase(who, content, me)
        if at_me:
            target += "，@了你"
        if at_others:
            target += "，这句还@了" + "、".join(at_others)
        quoted = [
            who
            for who, _ in quotes[:1]
            if who and who not in me and who not in (SELF_QUOTE, friendly)
        ]
        if quoted:
            target += f"。下面是 {friendly} 自己打的字（不是 {quoted[0]} 说的）："
        else:
            target += f"。下面是 {friendly} 自己打的字："
    else:
        target = f"来自【{friendly}】"
    # 【他上一句：…】【你刚就这张图回过：…】【刚有人嫌你话多：…】是收消息时补的背景，放在当前消息前面，不混进他打的字
    parts.extend(dict.fromkeys(inbox_hints))  # 合进后一句一起回时同一行提示会有两份
    parts.append(f"{NOW_HEAD}{target}\n" + (said_now or "（没打字）"))
    return "\n\n".join(p for p in parts if p)


def _memory_lines(block, accept, preferences=""):
    """长期记忆块只留「- 」条目，标题统一写成【你记得的事】（怎么用写在静态规矩里，不每轮重复）；
    已更正的旧说法、和回复偏好重复的条目都去掉；一条都不剩就不带。"""
    kept = []
    for line in str(block or "").splitlines():
        if not line.startswith("- "):
            continue
        body = re.sub(r"^- (?:[^：]{1,12}：)?", "", line).strip()
        if accept(body) and not (body and body in preferences):
            kept.append(line.replace("🔥", "火"))
    return "【你记得的事】\n" + "\n".join(kept) if kept else ""


def _store_vault(
    chat,
    item,
    category="fact",
    *,
    target_id=None,
    source_text="",
    source_key="",
    sender="",
    source_time=0,
    source_order=0,
):
    slot, _ = _fact_parts(item)
    with connect() as c:
        if source_key:
            receipt = c.execute(
                "INSERT OR IGNORE INTO memory_receipts VALUES(?,?)", (str(chat), source_key)
            )
            if not receipt.rowcount:
                return False
        if target_id is not None:
            old = c.execute(
                "SELECT id,item,slot,series,source_time,source_order FROM memory_vault WHERE chat=? AND id=? AND active=1",
                (str(chat), target_id),
            ).fetchone()
            if old is None:
                raise ValueError("没有找到这条当前记忆，请先发送「记忆 查看」。")
            if not slot and old[2]:
                slot = old[2]
                item = slot + "：" + item
        else:
            old = c.execute(
                "SELECT id,item,slot,series,source_time,source_order FROM memory_vault WHERE chat=? AND active=1 AND "
                + ("slot=?" if slot else "item=?")
                + " ORDER BY id DESC LIMIT 1",
                (str(chat), slot or item),
            ).fetchone()
        effective_time = source_time or time.time()
        if old and (old[4], old[5]) > (effective_time, source_order):
            return False
        if old and _clean_item(old[1]) == _clean_item(item):
            c.execute(
                "UPDATE memory_vault SET source_time=?,source_order=? WHERE id=?",
                (effective_time, source_order, old[0]),
            )
            c.execute("DELETE FROM pending_memory WHERE chat=?", (str(chat),))
            return False
        stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        retired = [
            row[0]
            for row in c.execute(
                "SELECT item FROM memory_vault WHERE chat=? AND active=1 AND (series=? OR (slot<>'' AND slot=?))",
                (str(chat), old[3] if old else -1, slot),
            )
        ]
        if old:
            c.execute(
                "UPDATE memory_vault SET active=0 WHERE chat=? AND series=?", (str(chat), old[3])
            )
        if slot:
            c.execute(
                "UPDATE memory_vault SET active=0 WHERE chat=? AND slot=? AND active=1",
                (str(chat), slot),
            )
        inserted = c.execute(
            "INSERT INTO memory_vault(chat,item,category,created,slot,active,source_text,source_key,sender,supersedes,series,updated,source_time,source_order) VALUES(?,?,?,?,?,1,?,?,?,?,?,?,?,?)",
            (
                str(chat),
                item,
                category,
                stamp,
                slot,
                source_text[:1000],
                source_key,
                str(sender or chat),
                old[0] if old else None,
                old[3] if old else None,
                stamp,
                effective_time,
                source_order,
            ),
        )
        if not old:
            c.execute("UPDATE memory_vault SET series=id WHERE id=?", (inserted.lastrowid,))
        c.execute("DELETE FROM pending_memory WHERE chat=?", (str(chat),))
    # memory_vault 只是「记忆 查看/修改/删除」的账本；回复时想起的事实只从长期记忆来，
    # 所以账本里每次更正都要同步把长期记忆里的旧说法顶掉
    brain = _brain()
    if brain:
        try:
            brain.remember(item, source=str(chat), sender=str(sender or chat), replaces=retired)
        except Exception as exc:  # noqa: BLE001  账本已改好，长期记忆下次整理时补
            print("长期记忆写入跳过", type(exc).__name__, exc, flush=True)
    return True


def _forget_in_brain(chat, items=None):
    brain = _brain()
    if brain:
        try:
            brain.forget(str(chat), items)
        except Exception as exc:  # noqa: BLE001
            print("长期记忆删除跳过", type(exc).__name__, exc, flush=True)


def _write_spec(body):
    match = re.fullmatch(r"记忆\s*(?:修改|更新)\s+(\d+)[：: ]+(.+)", body)
    if match:
        return "id", int(match[1]), _clean_item(match[2])
    match = re.fullmatch(r"记忆\s*(?:修改|更新)\s+([^：:]{1,18})[：:]\s*(.+)", body)
    if match:
        return "add", None, _clean_item(match[1]) + "：" + _clean_item(match[2])
    match = re.fullmatch(r"(?:请)?(?:记住|记忆\s*添加)[：: ]*(.+)", body)
    if match and not re.match(r"(?:了[吗么]|什么|[吗么])", match[1]):
        return "add", None, _clean_item(match[1])
    match = re.fullmatch(
        r"(?:请)?把[「“\"]?(.+?)[」”\"]?(?:改成|改为|更新为|替换为)[「“\"]?(.+?)[」”\"]?(?:[，, ]*(?:以后)?记住(?:这个|这一点)?)?[。！!]?",
        body,
    )
    if match:
        return "replace", _clean_item(match[1]), _clean_item(match[2])
    if re.search(r"[？?]|[吗么]$", body):
        return None
    item = re.sub(r"[，, ]*(?:以后)?(?:请)?记住(?:这个|这一点)?[。！!]*$", "", body)
    slot, _ = _fact_parts(item)
    if slot and (
        item != body
        or re.match(r"(?:以后|今后)(?:请)?(?:叫我|称呼我)", body)
        or re.match(r"我(?:现在|目前|以后)", body)
        or re.match(r"我的.+(?:改为|改成|更新为)", body)
    ):
        return "add", None, _clean_item(item)
    return None


def _resolve_write(chat, body):
    spec = _write_spec(body)
    if spec or re.search(r"[？?]|[吗么]$|哪|哪里|哪儿|什么|谁|何时|几点|几号|怎么|如何", body):
        return spec
    slot, _ = _fact_parts(body)
    if slot:
        with connect() as c:
            existing = c.execute(
                "SELECT 1 FROM memory_vault WHERE chat=? AND slot=? AND active=1", (str(chat), slot)
            ).fetchone()
        if existing:
            return "add", None, _clean_item(body)
    return None


def clear(chat, sender=""):
    with connect() as c:
        c.execute(
            "DELETE FROM turn_search WHERE rowid IN (SELECT id FROM turns WHERE chat=?"
            + (" AND sender=?" if str(chat).endswith("@chatroom") else "")
            + ")",
            (str(chat), str(sender)) if str(chat).endswith("@chatroom") else (str(chat),),
        )
        if str(chat).endswith("@chatroom"):
            c.execute("DELETE FROM turns WHERE chat=? AND sender=?", (str(chat), str(sender)))
        else:
            for table in ("turns", "memory_vault", "pending_memory", "memory_receipts"):
                c.execute("DELETE FROM " + table + " WHERE chat=?", (str(chat),))
    # 群里整理出的经历是多人共有的，拆不出某一个人；私聊里的长期记忆整段删掉
    if not str(chat).endswith("@chatroom"):
        _forget_in_brain(chat)


def _list_memories(chat, query=""):
    with connect() as c:
        rows = c.execute(
            "SELECT id,item FROM memory_vault WHERE chat=? AND active=1 AND instr(lower(item),lower(?))>0 ORDER BY id DESC LIMIT 15",
            (str(chat), query),
        ).fetchall()
    return (
        ("当前确认的记忆（最多显示15条）：\n" + "\n".join("%d. %s" % row for row in rows))[:1000]
        if rows
        else "没有匹配的确认记忆。可以发送「记住：工作地点：杭州」。"
    )


def memory_command(
    chat, raw, *, source_key="", sender="", source_text="", source_time=0, source_order=0
):
    if not chat or str(chat).endswith("@chatroom"):
        return None
    body = identity.strip_address(_newest(raw)).strip()
    if body == "确认记忆":
        with connect() as c:
            pending = c.execute(
                "SELECT command,source,event_key,sender,expires FROM pending_memory WHERE chat=?",
                (str(chat),),
            ).fetchone()
            c.execute("DELETE FROM pending_memory WHERE chat=?", (str(chat),))
        if not pending:
            return "当前没有待确认的语音记忆。"
        if pending[4] < time.time():
            return "这条语音记忆确认已过期，请重新发送。"
        return memory_command(
            chat, pending[0], source_key=pending[2], sender=pending[3], source_text=pending[1]
        )
    if body.startswith(VOICE_PREFIX):
        spoken = identity.strip_address(body[len(VOICE_PREFIX) :].strip())
        spec = _resolve_write(chat, spoken)
        if spec and not _safe_memory(spec[2]):
            return "这条语音不适合长期保存，请改用简短、不含敏感信息的文字。"
        if spec:
            if not enabled(chat, sender):
                return "记忆记录已关闭，请先发送「恢复记忆」。"
            with connect() as c:
                c.execute(
                    "INSERT OR REPLACE INTO pending_memory VALUES(?,?,?,?,?,?)",
                    (str(chat), spoken, body, source_key, str(sender or chat), time.time() + 600),
                )
            return "语音转写为「" + spoken + "」。若内容准确，请在10分钟内用文字回复「确认记忆」。"
        return None
    if re.fullmatch(r"记忆\s*(?:查看|列表|清单)", body):
        return _list_memories(chat)
    match = re.fullmatch(r"记忆\s*查找[：: ]+(.{1,80})", body)
    if match:
        return _list_memories(chat, match[1].strip())
    match = re.fullmatch(r"记忆\s*历史\s+(\d+)", body)
    if match:
        with connect() as c:
            row = c.execute(
                "SELECT series FROM memory_vault WHERE chat=? AND id=?", (str(chat), int(match[1]))
            ).fetchone()
            rows = c.execute(
                "SELECT id,item,active FROM memory_vault WHERE chat=? AND series=? ORDER BY id DESC LIMIT 10",
                (str(chat), row[0] if row else -1),
            ).fetchall()
        return (
            "记忆版本：\n"
            + "\n".join(
                f"{mid}. {'当前' if active else '已更正'}：{item}" for mid, item, active in rows
            )
            if rows
            else "没有找到这条记忆。"
        )
    match = re.fullmatch(r"记忆\s*删除[：: ]*(\d+)", body)
    if match:
        with connect() as c:
            row = c.execute(
                "SELECT series FROM memory_vault WHERE chat=? AND id=?", (str(chat), int(match[1]))
            ).fetchone()
            if not row:
                return "没有找到这个记忆编号，请先发送「记忆 查看」。"
            items = [
                r[0]
                for r in c.execute(
                    "SELECT item FROM memory_vault WHERE chat=? AND series=?", (str(chat), row[0])
                )
            ]
            c.execute("DELETE FROM memory_vault WHERE chat=? AND series=?", (str(chat), row[0]))
            c.execute("DELETE FROM pending_memory WHERE chat=?", (str(chat),))
        _forget_in_brain(chat, items)
        return "已删除这条显式记忆及其历史版本。"
    if re.fullmatch(r"记忆\s*清空", body):
        return "请发送「记忆 确认清空」确认清空显式记忆。"
    if re.fullmatch(r"记忆\s*确认清空", body):
        with connect() as c:
            items = [
                r[0] for r in c.execute("SELECT item FROM memory_vault WHERE chat=?", (str(chat),))
            ]
            c.execute("DELETE FROM memory_vault WHERE chat=?", (str(chat),))
            c.execute("DELETE FROM pending_memory WHERE chat=?", (str(chat),))
        _forget_in_brain(chat, items)
        return "已清空显式记忆及其历史版本；普通聊天记录仍单独保留。"
    spec = _resolve_write(chat, body)
    if not spec:
        return None
    operation, target, item = spec
    if not _safe_memory(item):
        return "这条内容可能涉及敏感信息或过长，没有保存。"
    if not enabled(chat, sender):
        return "记忆记录已关闭，请先发送「恢复记忆」。"
    if operation == "replace":
        with connect() as c:
            rows = [
                (mid, old)
                for mid, old in c.execute(
                    "SELECT id,item FROM memory_vault WHERE chat=? AND active=1", (str(chat),)
                )
                if target in old
            ]
        if len(rows) != 1:
            return (
                "没有唯一匹配的记忆，请先发送「记忆 查看」，再用「记忆 修改 编号：新内容」。"
                if rows or "记忆" in body or "记住" in body
                else None
            )
        target = rows[0][0]
    cat = (
        "preference"
        if re.search(r"以后|每次|回答|回复|称呼|说话|语气|不要|别用|简短|详细", item)
        else "fact"
    )
    try:
        changed = _store_vault(
            chat,
            item,
            cat,
            target_id=target if operation in {"id", "replace"} else None,
            source_text=source_text or body,
            source_key=source_key,
            sender=sender,
            source_time=source_time,
            source_order=source_order,
        )
    except ValueError as exc:
        return str(exc)
    return (
        ("已更新记忆：" if operation in {"id", "replace"} or _fact_parts(item)[0] else "记住了：")
        + item
        if changed
        else "这条我已经记住了。"
    )
