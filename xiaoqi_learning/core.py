"""学习库连接、设置、视觉额度，自主活动共用的"问模型要 JSON"，以及主聊天的 token 记账。"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime

import xiaoqi_common as common
from xiaoqi_common import ROOT

DB = ROOT / "xiaoqi_learning.sqlite3"
SETTINGS = ROOT / "xiaoqi_learning_settings.json"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS knowledge(
    id INTEGER PRIMARY KEY, topic TEXT NOT NULL, summary TEXT NOT NULL,
    sources TEXT NOT NULL, learned REAL NOT NULL);
CREATE TABLE IF NOT EXISTS expressions(
    id INTEGER PRIMARY KEY, digest TEXT UNIQUE NOT NULL,
    fingerprint TEXT NOT NULL, label TEXT NOT NULL, meaning TEXT NOT NULL,
    path TEXT NOT NULL, created REAL NOT NULL, uses INTEGER NOT NULL DEFAULT 0,
    is_self INTEGER NOT NULL DEFAULT 0, mood TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS expression_sends(chat TEXT NOT NULL, eid INTEGER NOT NULL, ts REAL NOT NULL);
CREATE INDEX IF NOT EXISTS idx_expression_sends ON expression_sends(chat, ts);
CREATE TABLE IF NOT EXISTS activity(key TEXT PRIMARY KEY, value REAL NOT NULL);
CREATE TABLE IF NOT EXISTS memes(
    id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, meaning TEXT NOT NULL,
    origin TEXT NOT NULL, usage_tip TEXT NOT NULL, examples TEXT NOT NULL DEFAULT '',
    learned REAL NOT NULL, uses INTEGER NOT NULL DEFAULT 0,
    aliases TEXT NOT NULL DEFAULT '', kind TEXT NOT NULL DEFAULT 'web', chats TEXT NOT NULL DEFAULT '');
"""

# 梗库后加的列（别名、类别、限定会话）：老库补上，线上旧代码只写前几列，有默认值不受影响
MEME_COLUMNS = {
    "aliases": "TEXT NOT NULL DEFAULT ''",  # 同一个梗的别的写法，| 分隔
    "kind": "TEXT NOT NULL DEFAULT 'web'",  # group 群里自己的梗 / web 网络梗 / self 她自己的人设梗
    "chats": "TEXT NOT NULL DEFAULT ''",  # 只在这些会话里用（空格分隔）；空串 = 哪里都能用
}


def add_meme_columns(con):
    have = {row[1] for row in con.execute("PRAGMA table_info(memes)")}
    for name, decl in MEME_COLUMNS.items():
        if name not in have:
            con.execute(f"ALTER TABLE memes ADD COLUMN {name} {decl}")


def _create(con):
    # 每张表情看图都要占额度写这个库，WAL 让读不挡写；写进库文件，之后每条连接都是 WAL
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(_SCHEMA)
    add_meme_columns(con)
    # 表情的两列是后加的（q6）：is_self=画的是她本人，mood=主情绪（挑图、「我的表情」按它分组）
    cols = {row[1] for row in con.execute("PRAGMA table_info(expressions)")}
    for name, ddl in (
        ("is_self", "is_self INTEGER NOT NULL DEFAULT 0"),
        ("mood", "mood TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in cols:
            con.execute("ALTER TABLE expressions ADD COLUMN " + ddl)


def settings():
    """xiaoqi_learning_settings.json：只读 study_interval_hours。"""
    return json.loads(SETTINGS.read_text(encoding="utf-8"))


@contextmanager
def connect():
    c = sqlite3.connect(DB, timeout=15)  # timeout 就是 busy_timeout：被锁住时最多等 15 秒
    try:
        common.schema_once(c, DB, _create)
        with c:
            yield c
    finally:
        c.close()


def reserve_review(kind):
    """占一个今天的视觉识别额度。kind: sticker/photo/video/link，额度在视觉设置里。"""
    import xiaoqi_media as media

    budget = int(media.vision_settings()[kind + "_daily_budget"])
    today = datetime.now().strftime("%Y-%m-%d")
    key = f"reviews:{kind}:{today}"
    with connect() as c:
        c.execute("INSERT OR IGNORE INTO activity VALUES(?,0)", (key,))
        ok = c.execute(
            "UPDATE activity SET value=value+1 WHERE key=? AND value<?", (key, budget)
        ).rowcount
        # 往天的计数没用了，顺手清掉
        c.execute(
            "DELETE FROM activity WHERE key LIKE 'reviews:%' AND substr(key, -10) < ?", (today,)
        )
    return bool(ok)


def persona():
    """后台自主活动（刷热榜、想不想开口）用的人设，名字固定写大肥鱼。"""
    import xiaoqi_identity as identity

    return identity.load_role().replace("{nickname}", "大肥鱼")


def ask_json(client, system, user, max_tokens):
    """按 JSON 模式问一次聊天模型，返回 dict（模型给的不是对象就当空）。"""
    completion = client.chat.completions.create(
        **common.chat_request_options(),
        response_format={"type": "json_object"},
        max_tokens=max_tokens,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
    )
    record_usage(completion)
    data = json.loads(completion.choices[0].message.content or "{}")
    return data if isinstance(data, dict) else {}


def record_usage(completion):
    """一次模型调用吃掉的 token：总数记进心（【今天的你】用，见 xiaoqi_heart/body.add_tokens）；
    提示、前缀缓存命中、生成三项按天累计进学习库 activity 表（键 usage:<YYYY-MM-DD>:calls/prompt/
    cache_hit/completion），看提示词压缩和缓存的实际效果。

    没有 usage 的响应（假模型）不记；记账出错不影响回复。
    """
    usage = getattr(completion, "usage", None)
    if usage is None:
        return
    prompt = usage.prompt_tokens or 0
    done = usage.completion_tokens or 0
    hit = getattr(usage, "prompt_cache_hit_tokens", 0) or 0  # DeepSeek 的扩展字段
    day = datetime.now().strftime("%Y-%m-%d")
    try:
        from xiaoqi_heart import body

        body.add_tokens(prompt + done)
        with connect() as c:
            for name, n in (
                ("calls", 1),
                ("prompt", prompt),
                ("cache_hit", hit),
                ("completion", done),
            ):
                c.execute(
                    "INSERT INTO activity VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
                    (f"usage:{day}:{name}", n),
                )
    except Exception as exc:  # noqa: BLE001
        print("token 记账跳过", type(exc).__name__, str(exc)[:120], flush=True)
