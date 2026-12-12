"""回复队列：表结构、入队去重、消息与任务的新鲜度判断。"""

import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timedelta

from xiaoqi_common import ROOT, schema_once

QUEUE_DB = ROOT / "xiaoqi_v33_queue.sqlite3"
# 还没发出去的任务状态：暂停、作息、抢占时一起取消
PENDING = ("queued", "generating", "ready")
# 直接回复别人的任务：过了新鲜期就不发（主动话题、早报不受限）
DIRECT = {"private", "mention", "ambient", "media", "link", "weather", "news"}
# 群冒泡到点没发出去（停机了），过了这么久就不补发
TOPIC_KEEP_SECONDS = 30 * 60
# 消息超过这么久才读到就算过期，不回：收消息和启动补读用同一个值
FRESH_SECONDS = 120
# 直接回复的任务从消息到达算起，超过这么久还没发出去就不发（留一分钟给生成和发送）
REPLY_FRESH_SECONDS = FRESH_SECONDS + 60
# 任务的终态：这些状态的任务 JOB_KEEP_DAYS 天后自动删掉
FINISHED = ("sent", "partial", "uncertain", "held", "dropped", "skipped", "failed", "expired")
JOB_KEEP_DAYS = 30

# 后来加的列：老库没有就补上（新库建表时直接带上）
JOB_COLUMNS = {
    "engaged": "INTEGER NOT NULL DEFAULT 0",
    "send_attempts": "INTEGER NOT NULL DEFAULT 0",
    "quote_media": "TEXT NOT NULL DEFAULT ''",
}


def parse_date(v):
    return datetime.fromisoformat(v) if v else None


def _create_schema(c):
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("""CREATE TABLE IF NOT EXISTS jobs(
        id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT NOT NULL, event_key TEXT NOT NULL,
        kind TEXT NOT NULL, payload TEXT NOT NULL, received TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'queued', answer TEXT DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
        next_try TEXT NOT NULL DEFAULT '', detail TEXT DEFAULT '',
        speaker TEXT NOT NULL DEFAULT '',vision_snapshot TEXT NOT NULL DEFAULT '',
        engaged INTEGER NOT NULL DEFAULT 0, send_attempts INTEGER NOT NULL DEFAULT 0,
        quote_media TEXT NOT NULL DEFAULT '',UNIQUE(chat,event_key))""")
    have = {row[1] for row in c.execute("PRAGMA table_info(jobs)")}
    for column, decl in JOB_COLUMNS.items():
        if column not in have:
            c.execute(f"ALTER TABLE jobs ADD COLUMN {column} {decl}")
    c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_ready ON jobs(status,next_try,id)")
    # 插话频率按会话查最近的 ambient/topic（xiaoqi_inbox._ambient_ok）
    c.execute("CREATE INDEX IF NOT EXISTS idx_jobs_chat_kind ON jobs(chat,kind,received)")
    c.execute("""CREATE TABLE IF NOT EXISTS media_memory_sender(
        chat TEXT NOT NULL, sender TEXT NOT NULL, description TEXT, seen TEXT,
         PRIMARY KEY(chat,sender))""")
    c.execute("""CREATE TABLE IF NOT EXISTS pending_media_sender(
        chat TEXT NOT NULL, sender TEXT NOT NULL, event_key TEXT, description TEXT, seen TEXT,
         PRIMARY KEY(chat,sender))""")
    c.execute("CREATE TABLE IF NOT EXISTS cursors(chat TEXT PRIMARY KEY, seq INTEGER NOT NULL)")
    c.execute(
        "CREATE TABLE IF NOT EXISTS group_activity(chat TEXT PRIMARY KEY, seen TEXT, spoken TEXT, topic_date TEXT, topics INTEGER DEFAULT 0)"
    )
    # 图片 md5 → 视觉描述：引用旧图时直接拿来用
    c.execute(
        "CREATE TABLE IF NOT EXISTS media_vision("
        "md5 TEXT PRIMARY KEY, description TEXT NOT NULL, seen TEXT NOT NULL)"
    )


def queue_connection():
    # 自动提交：每条语句自己落盘。主循环的连接常驻不关，隐式事务模式下
    # 一条没插进去的 INSERT OR IGNORE 也会开着写事务，把写锁带进慢活，
    # 媒体识别线程写队列就等满 15 秒报 database is locked。
    c = sqlite3.connect(QUEUE_DB, timeout=15, isolation_level=None)
    c.execute("PRAGMA busy_timeout=15000")
    schema_once(c, QUEUE_DB, _create_schema)
    return c


def queue_add(c, chat, key, kind, payload, now, speaker="", vision_snapshot=""):
    return queue_job(c, chat, key, kind, payload, now, speaker, vision_snapshot) is not None


def queue_job(
    c,
    chat,
    key,
    kind,
    payload,
    when,
    speaker="",
    vision_snapshot="",
    engaged=False,
    quote_media=None,
    answer=None,
):
    """入队并写上结构化字段；给了 answer 就直接待发送，不经模型。返回新任务 ID，重复时返回 None。"""
    cur = c.execute(
        "INSERT INTO jobs(chat,event_key,kind,payload,received,status,speaker,vision_snapshot,"
        "engaged,quote_media,answer) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(chat,event_key) DO NOTHING",
        (
            chat,
            key,
            kind,
            payload,
            when.isoformat(),
            "queued" if answer is None else "ready",
            str(speaker or "")[:120],
            str(vision_snapshot or "")[:1800],
            int(bool(engaged)),
            json.dumps(quote_media, ensure_ascii=False) if quote_media else "",
            answer or "",
        ),
    )
    return cur.lastrowid if cur.rowcount else None


def queue_stats(c):
    return dict(c.execute("SELECT status,COUNT(*) FROM jobs GROUP BY status").fetchall())


def recent_job_outcomes():
    """按入队时间比较两个七天窗口，返回任务的当前状态；离线查看不创建队列库。"""
    now = datetime.now().astimezone()
    periods = {"last_7_days": {}, "previous_7_days": {}}
    if QUEUE_DB.is_file():
        recent = now - timedelta(days=7)
        start = now - timedelta(days=14)
        with closing(sqlite3.connect(QUEUE_DB.resolve().as_uri() + "?mode=ro", uri=True)) as c:
            rows = c.execute(
                "SELECT CASE WHEN julianday(received) > julianday(?) THEN 'last_7_days' "
                "ELSE 'previous_7_days' END AS period, kind, status, COUNT(*) FROM jobs "
                "WHERE julianday(received) > julianday(?) AND julianday(received) <= julianday(?) "
                "GROUP BY period,kind,status ORDER BY period,kind,status",
                (recent.isoformat(), start.isoformat(), now.isoformat()),
            )
            for period, kind, status, count in rows:
                periods[period].setdefault(kind, {})[status] = count
    return {"as_of": now.isoformat(timespec="seconds"), **periods}


def recover_on_start(c, started, now=None):
    """进程刚起来，收拾上次留下的任务；返回作废的条数。

    发送途中断掉的记 uncertain，不知道发没发出去，不再发；算到一半的放回队列重算；
    排在以后发的（主动消息的随机延后）照旧；其余按新鲜度判断，过时的才作废。
    """
    now = time.time() if now is None else now
    c.execute(
        "UPDATE jobs SET status='uncertain',detail='上次运行发送中断，需人工核对' WHERE status='sending'"
    )
    c.execute("UPDATE jobs SET status='queued' WHERE status='generating'")
    c.execute("DELETE FROM pending_media_sender")
    rows = c.execute(
        "SELECT id,kind,received,next_try FROM jobs WHERE status IN (?,?,?)", PENDING
    ).fetchall()
    dropped = 0
    for jid, kind, received, next_try in rows:
        if (timestamp(next_try) or 0) > now:
            continue
        stale = job_reason(kind, received, started, now)
        if not stale and kind == "topic" and now - (timestamp(received) or 0) > TOPIC_KEEP_SECONDS:
            stale = "停机前就该发的冒泡"
        if stale:
            c.execute(
                "UPDATE jobs SET status='skipped',detail=? WHERE id=?",
                ("启动时作废：" + stale, jid),
            )
            dropped += 1
    return dropped


def prune_jobs(c, now, days=JOB_KEEP_DAYS):
    """删掉 days 天前就已经了结的任务，返回删了几条。now 带时区（received 按同样格式存）。"""
    cutoff = (now - timedelta(days=days)).isoformat()
    return c.execute(
        "DELETE FROM jobs WHERE status IN (%s) AND received<?" % ",".join("?" * len(FINISHED)),
        (*FINISHED, cutoff),
    ).rowcount


def cancel_pending(c, detail):
    """暂停、入睡时把没发的任务全部取消，等发图配文的也一起清掉。"""
    c.execute(
        "UPDATE jobs SET status='skipped',detail=? WHERE status IN (?,?,?)", (detail, *PENDING)
    )
    c.execute("DELETE FROM pending_media_sender")


# ---------- 新鲜度：按消息自带的时间判断，不看什么时候读到 ----------


def timestamp(value):
    if value is None or isinstance(value, bool):
        return None
    try:
        x = float(value)
        while x > 100000000000:
            x /= 1000
        return x if 946684800 < x < 4102444800 else None
    except (TypeError, ValueError):
        pass
    try:
        d = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).strip())
        return d.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def message_time(message):
    for key in ("create_time", "createTime", "createtime", "timestamp", "msg_time", "time"):
        result = timestamp(message.get(key))
        if result is not None:
            return result
    return None


def incoming_reason(message, started, now=None):
    """新消息不该处理的原因；能处理返回 None。"""
    now = time.time() if now is None else now
    received = message_time(message)
    if received is None:
        return "消息时间无法核实"
    if received < started - 2:
        return "本次启动前的历史消息"
    if now - received > FRESH_SECONDS:
        return f"新消息已超过{FRESH_SECONDS}秒"
    if received - now > 30:
        return "消息时间超前，请核对电脑时间"
    return None


def job_reason(kind, received, started, now=None):
    """直接回复的任务已经过时的原因；还能发返回 None。"""
    if kind not in DIRECT:
        return None
    now = time.time() if now is None else now
    ts = timestamp(received)
    if ts is None:
        return "回复任务时间无法核实"
    if ts < started - 2:
        return "本次启动前的旧回复任务"
    if now - ts > REPLY_FRESH_SECONDS:
        return f"回复任务已超过{REPLY_FRESH_SECONDS}秒"
    if ts - now > 30:
        return "回复任务时间异常"
    return None
