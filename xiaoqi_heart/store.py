"""心的库：一个 SQLite（WAL，短连接）。表都在 SCHEMA 里，进程第一次连接时建好（只建缺的）。

情绪：mood（单行）、emotion_log、reply_log、kv
关系：relations、relation_notes
自我认知：traits、trait_log、trait_votes、selfnotes、selfnote_versions
群聊学习：expressions、samples、catchphrases、group_pulse、group_people、group_notes
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / "heart.sqlite3"
BACKUP_DIR = ROOT / "backups"

# 性格特质：名字 → (基线, 下限, 上限)。traits 表建好时按这里种下初值
TRAITS = {
    "傲娇": (70, 55, 85),
    "黏人": (55, 40, 80),
    "毒舌": (45, 30, 60),
    "话痨": (45, 30, 65),
    "自嘲": (40, 25, 60),
    "好奇": (60, 45, 75),
    "贪吃": (60, 45, 75),
    "情感觉察": (20, 10, 70),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS mood(
    id INTEGER PRIMARY KEY CHECK(id=1),
    p REAL NOT NULL, a REAL NOT NULL, d REAL NOT NULL,
    label TEXT NOT NULL DEFAULT '平静', intensity INTEGER NOT NULL DEFAULT 0,
    cause TEXT NOT NULL DEFAULT '', cause_chat TEXT NOT NULL DEFAULT '',
    cause_who TEXT NOT NULL DEFAULT '',
    started REAL NOT NULL DEFAULT 0, expires REAL NOT NULL DEFAULT 0,
    quiet INTEGER NOT NULL DEFAULT 0,          -- 来源会话里连续几条有指向、没情绪信号
    updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS emotion_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, chat TEXT NOT NULL, who TEXT NOT NULL DEFAULT '',
    label TEXT NOT NULL, intensity INTEGER NOT NULL,
    source TEXT NOT NULL,                      -- rule | tag | episode | owner
    evidence TEXT NOT NULL DEFAULT '',         -- 原话 ≤80 字
    dp REAL NOT NULL DEFAULT 0                 -- 这次把愉悦度推了多少（单人日封顶用）
);
CREATE INDEX IF NOT EXISTS emotion_log_ts ON emotion_log(ts);
CREATE INDEX IF NOT EXISTS emotion_log_who ON emotion_log(who, ts);
CREATE TABLE IF NOT EXISTS reply_log(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL, chat TEXT NOT NULL, speaker TEXT NOT NULL DEFAULT '',
    bubbles INTEGER NOT NULL DEFAULT 1, chars INTEGER NOT NULL DEFAULT 0,
    answered INTEGER NOT NULL DEFAULT 0        -- 群里说完后有人接了没有（冷落检测用）
);
CREATE INDEX IF NOT EXISTS reply_log_ts ON reply_log(ts);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS relations(
    wxid TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '',
    closeness REAL NOT NULL DEFAULT 20, trust REAL NOT NULL DEFAULT 50,
    banter REAL NOT NULL DEFAULT 30, address TEXT NOT NULL DEFAULT '',
    last_seen REAL NOT NULL DEFAULT 0,
    prev_seen REAL NOT NULL DEFAULT 0,          -- 上一段往来的最后一条（隔了一小时以上才换）
    streak INTEGER NOT NULL DEFAULT 0,          -- 连着几天冲她说过话
    interactions INTEGER NOT NULL DEFAULT 0, updated REAL NOT NULL DEFAULT 0,
    daily_delta REAL NOT NULL DEFAULT 0,        -- 今天亲近度已经涨了多少（日封顶）
    daily_date TEXT NOT NULL DEFAULT '',        -- 最近一次冲她说话的日期
    day_count INTEGER NOT NULL DEFAULT 0,       -- 那天冲她说了几次
    joked REAL NOT NULL DEFAULT 0,              -- 他上次冲她开玩笑的时间
    teased REAL NOT NULL DEFAULT 0,             -- 她上次回损他的时间（等他反应）
    groups TEXT NOT NULL DEFAULT ''             -- 在哪些群里见过（空格分隔）
);
CREATE TABLE IF NOT EXISTS relation_notes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    wxid TEXT NOT NULL, kind TEXT NOT NULL,     -- joke | concern
    text TEXT NOT NULL, scope TEXT NOT NULL,    -- 会话 id 或 public
    evidence TEXT NOT NULL DEFAULT '[]', created REAL NOT NULL, expires REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS relation_notes_wxid ON relation_notes(wxid, kind);

CREATE TABLE IF NOT EXISTS traits(
    name TEXT PRIMARY KEY, value REAL NOT NULL, baseline REAL NOT NULL,
    lo REAL NOT NULL, hi REAL NOT NULL, locked INTEGER NOT NULL DEFAULT 0,
    pending_delta REAL NOT NULL DEFAULT 0, pending_since REAL NOT NULL DEFAULT 0,
    updated REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS trait_log(
    version INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL, old REAL NOT NULL, new REAL NOT NULL,
    reason TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL, ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS trait_votes(        -- 夜间反思的特质投票，每周汇总
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL, dir INTEGER NOT NULL, day TEXT NOT NULL,
    who TEXT NOT NULL DEFAULT '[]',             -- 证据里涉及的人（群里的经历记群 id）
    evidence TEXT NOT NULL DEFAULT '[]', ts REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS trait_votes_ts ON trait_votes(ts);
CREATE TABLE IF NOT EXISTS selfnotes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    section TEXT NOT NULL,                      -- 在意 | 发现 | 感情 | 想要
    text TEXT NOT NULL, scope TEXT NOT NULL,    -- 会话 id 或 public
    evidence TEXT NOT NULL DEFAULT '[]', created REAL NOT NULL, updated REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS selfnote_versions(
    version INTEGER PRIMARY KEY AUTOINCREMENT, snapshot TEXT NOT NULL, ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS expressions(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    situation TEXT NOT NULL, style TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'human',       -- human | self
    chat TEXT NOT NULL DEFAULT '', count INTEGER NOT NULL DEFAULT 1,
    last_used REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',     -- pending | active | rejected
    created REAL NOT NULL DEFAULT 0,
    UNIQUE(situation, style, chat)
);
CREATE TABLE IF NOT EXISTS samples(              -- 本群真人短句，给【这个群平时这么说话】
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat TEXT NOT NULL, text TEXT NOT NULL, ts REAL NOT NULL,
    sender TEXT NOT NULL DEFAULT ''             -- 「清除我的记忆」时按人删
);
CREATE INDEX IF NOT EXISTS samples_chat ON samples(chat, id);
CREATE TABLE IF NOT EXISTS catchphrases(
    phrase TEXT PRIMARY KEY, mine_7d INTEGER NOT NULL DEFAULT 0,
    others_rate REAL NOT NULL DEFAULT 0, ratio REAL NOT NULL DEFAULT 0,
    ban_until REAL NOT NULL DEFAULT 0, updated REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS group_pulse(          -- seen_group 每条群消息记一笔
    chat TEXT PRIMARY KEY,
    fresh INTEGER NOT NULL DEFAULT 0,           -- 上次群像之后又来了几条能学的话
    rate REAL NOT NULL DEFAULT 0,               -- 近 10 分钟大约几条（按时间衰减）
    last_ts REAL NOT NULL DEFAULT 0,
    tried REAL NOT NULL DEFAULT 0               -- 上次试着更新群像的时间
);
CREATE TABLE IF NOT EXISTS group_people(
    chat TEXT NOT NULL, wxid TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
    n INTEGER NOT NULL DEFAULT 0, last_ts REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(chat, wxid)
);
CREATE TABLE IF NOT EXISTS group_notes(          -- 群像：每个群一版一版往下写
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat TEXT NOT NULL, version INTEGER NOT NULL,
    text TEXT NOT NULL,                         -- 空串 = 琴酒清掉了
    upto INTEGER NOT NULL DEFAULT 0,            -- 学到聊天原文 turns 的哪一条
    lines INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS group_notes_chat ON group_notes(chat, version);
"""

_READY = False


def _init(c):
    c.executescript(SCHEMA)
    now = time.time()
    c.executemany(
        "INSERT OR IGNORE INTO traits(name,value,baseline,lo,hi,updated) VALUES(?,?,?,?,?,?)",
        [(name, base, base, lo, hi, now) for name, (base, lo, hi) in TRAITS.items()],
    )


@contextmanager
def connect():
    """短连接：出块提交并关闭，出错回滚。"""
    global _READY
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(DB), timeout=10)
    c.row_factory = sqlite3.Row
    try:
        if not _READY:
            c.execute("PRAGMA journal_mode=WAL")
            _init(c)
            _READY = True
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def trait(name: str) -> float:
    """特质当前值；表里没有就用基线。"""
    with connect() as c:
        row = c.execute("SELECT value FROM traits WHERE name=?", (name,)).fetchone()
    return float(row[0]) if row else float(TRAITS[name][0])


def get_kv(key: str, default: str = "") -> str:
    with connect() as c:
        row = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_kv(key: str, value: str) -> None:
    with connect() as c:
        c.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (key, str(value)))
