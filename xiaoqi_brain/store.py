"""记忆库：一张 SQLite，存记忆、向量、关键词索引、实体图谱和每日统计。

记忆状态：active 在用 / archived 归档（不参与检索，180 天后清理）/ superseded 被新事实更正。
可见性：private 只在来源私聊用；group 只在来源群用；public 哪里都能用。
meta 里的 expires_at（unix 秒）是有效期：过了就不再想起，每日维护时归档。
人物印象（profiles）按群写：scope 是群 id，或 "public"（只用公开记忆写的，私聊里用这份）。

一个进程只开一条连接（主线程回复、后台整理共用，靠锁串行）。连接是自动提交：
单条语句自己落盘，多条写放进 tx() 一次提交，出错整体回滚，不会留下挂着写锁的事务。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np


SCHEMA = """
CREATE TABLE IF NOT EXISTS memories(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    importance REAL NOT NULL DEFAULT 0.5,
    valence REAL NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    last_access REAL NOT NULL,
    access_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'active',
    source TEXT NOT NULL DEFAULT '',
    sender TEXT NOT NULL DEFAULT '',
    visibility TEXT NOT NULL DEFAULT 'private',
    pinned INTEGER NOT NULL DEFAULT 0,
    meta TEXT NOT NULL DEFAULT '{}',
    archived_at REAL
);
CREATE INDEX IF NOT EXISTS mem_status ON memories(status, kind);
CREATE INDEX IF NOT EXISTS mem_source ON memories(source, status, kind);
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(tokens);
CREATE TABLE IF NOT EXISTS vectors(memory_id INTEGER PRIMARY KEY, vector BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS entities(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    type TEXT NOT NULL DEFAULT 'thing',
    mention_count INTEGER NOT NULL DEFAULT 0,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS profiles(
    entity_id INTEGER NOT NULL, scope TEXT NOT NULL, text TEXT NOT NULL, updated REAL NOT NULL,
    PRIMARY KEY(entity_id, scope)
);
CREATE TABLE IF NOT EXISTS memory_entities(
    memory_id INTEGER NOT NULL, entity_id INTEGER NOT NULL, weight REAL NOT NULL DEFAULT 1,
    PRIMARY KEY(memory_id, entity_id)
);
CREATE INDEX IF NOT EXISTS me_entity ON memory_entities(entity_id);
CREATE TABLE IF NOT EXISTS relations(
    src INTEGER NOT NULL, dst INTEGER NOT NULL, relation TEXT NOT NULL,
    memory_id INTEGER, weight REAL NOT NULL DEFAULT 1, updated REAL NOT NULL,
    PRIMARY KEY(src, dst, relation)
);
CREATE INDEX IF NOT EXISTS relations_dst ON relations(dst);
CREATE TABLE IF NOT EXISTS working(
    id INTEGER PRIMARY KEY AUTOINCREMENT, session TEXT NOT NULL, text TEXT NOT NULL,
    created_at REAL NOT NULL, expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS working_session ON working(session, expires_at);
CREATE TABLE IF NOT EXISTS conflicts(
    a_id INTEGER NOT NULL, b_id INTEGER NOT NULL, reason TEXT NOT NULL DEFAULT '',
    resolved INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL,
    PRIMARY KEY(a_id, b_id)
);
CREATE TABLE IF NOT EXISTS daily_stats(day TEXT NOT NULL, key TEXT NOT NULL, value REAL NOT NULL,
    PRIMARY KEY(day, key));
CREATE TABLE IF NOT EXISTS cursors(session TEXT PRIMARY KEY, turn_id INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


# 问句里的虚词二元组：「沐是谁」的「是谁」会命中所有问过“谁是谁”的记忆
QUERY_STOP = {
    "是谁",
    "谁是",
    "什么",
    "怎么",
    "为什",
    "么样",
    "有没",
    "没有",
    "是不",
    "不是",
    "你是",
    "我是",
    "他是",
    "一下",
    "这个",
    "那个",
    "知道",
    "可以",
    "我们",
    "你们",
    "他们",
    "大家",
    "就是",
    "还是",
    "真的",
    "的吗",
    "了吗",
    "是吗",
    "了吧",
    "你的",
    "我的",
    "他的",
    "有啥",
    "是啥",
    "那你",
    "那我",
}


def bigrams(text: str) -> list[str]:
    """中文按二元切，英文数字按词。"""
    out: list[str] = []
    for seg in re.findall(r"[a-z0-9_]{2,}|[一-鿿]+", str(text or "").casefold()):
        if re.fullmatch(r"[一-鿿]+", seg) and len(seg) > 1:
            out.extend(seg[i : i + 2] for i in range(len(seg) - 1))
        else:
            out.append(seg)
    return out


def text_sim(a: str, b: str) -> float:
    x, y = set(bigrams(a)), set(bigrams(b))
    return len(x & y) / max(1, len(x | y))


def today(now: float | None = None) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(now or time.time()))


def _marks(n: int) -> str:
    return ",".join("?" * n)


def _chunks(ids: list, size: int = 500):
    for i in range(0, len(ids), size):
        yield ids[i : i + size]


class Store:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.con = sqlite3.connect(
            self.path, timeout=15, check_same_thread=False, isolation_level=None
        )
        self.con.row_factory = sqlite3.Row
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")
        self.con.execute("PRAGMA busy_timeout=15000")
        self.con.executescript(SCHEMA)
        # 检索用的向量矩阵和实体名表缓存：本连接改过记忆/图谱（_writes），
        # 或者别的进程（记忆面板）提交过（data_version），就作废重读
        self._writes = 0
        self._cache: dict[str, Any] = {}
        self._cache_stamp: tuple[int, int] | None = None

    def close(self) -> None:
        self.con.close()

    # ------------------------------------------------------------ 基础
    def q(self, sql: str, args: Iterable = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.con.execute(sql, tuple(args)).fetchall()

    def x(self, sql: str, args: Iterable = (), *, quiet: bool = False) -> sqlite3.Cursor:
        """单条写。quiet：只动统计、游标、访问次数这类不影响检索缓存的东西。"""
        with self._lock:
            cur = self.con.execute(sql, tuple(args))
            if not quiet:
                self._writes += 1
            return cur

    @contextmanager
    def tx(self):
        """多条写一次提交；嵌套时并进外层事务。"""
        with self._lock:
            if self.con.in_transaction:
                yield self.con
                return
            self.con.execute("BEGIN IMMEDIATE")
            try:
                yield self.con
            except BaseException:
                self.con.execute("ROLLBACK")
                raise
            self.con.execute("COMMIT")
            self._writes += 1

    def cached(self, key: str, build: Callable[[], Any]) -> Any:
        with self._lock:
            stamp = (self.con.execute("PRAGMA data_version").fetchone()[0], self._writes)
            if stamp != self._cache_stamp:
                self._cache.clear()
                self._cache_stamp = stamp
            if key not in self._cache:
                self._cache[key] = build()
            return self._cache[key]

    @staticmethod
    def row(r: sqlite3.Row | None) -> dict[str, Any] | None:
        if r is None:
            return None
        d = dict(r)
        try:
            d["meta"] = json.loads(d.get("meta") or "{}")
        except ValueError:
            d["meta"] = {}
        return d

    # ------------------------------------------------------------ 记忆
    def insert(
        self,
        text: str,
        kind: str,
        *,
        importance: float = 0.5,
        valence: float = 0.0,
        source: str = "",
        sender: str = "",
        visibility: str = "private",
        pinned: bool = False,
        meta: dict | None = None,
        now: float | None = None,
    ) -> int:
        now = now or time.time()
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO memories(kind,text,importance,valence,created_at,last_access,source,"
                "sender,visibility,pinned,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    kind,
                    text,
                    max(0.0, min(1.0, importance)),
                    valence,
                    now,
                    now,
                    source,
                    sender,
                    visibility,
                    int(pinned),
                    json.dumps(meta or {}, ensure_ascii=False),
                ),
            )
            mid = int(cur.lastrowid)
            c.execute(
                "INSERT INTO memories_fts(rowid,tokens) VALUES(?,?)", (mid, " ".join(bigrams(text)))
            )
        self.bump("新增记忆", now=now)
        return mid

    def get(self, mid: int) -> dict[str, Any] | None:
        rows = self.q("SELECT * FROM memories WHERE id=?", (mid,))
        return self.row(rows[0]) if rows else None

    def get_many(self, ids: Iterable[int]) -> dict[int, dict[str, Any]]:
        out: dict[int, dict[str, Any]] = {}
        for chunk in _chunks(list(dict.fromkeys(int(i) for i in ids))):
            for r in self.q(f"SELECT * FROM memories WHERE id IN ({_marks(len(chunk))})", chunk):
                out[int(r["id"])] = self.row(r)
        return out

    def update(self, mid: int, **fields) -> None:
        if not fields:
            return
        if isinstance(fields.get("meta"), dict):
            fields["meta"] = json.dumps(fields["meta"], ensure_ascii=False)
        cols = ",".join(f"{k}=?" for k in fields)
        with self.tx() as c:
            old = (
                c.execute("SELECT text FROM memories WHERE id=?", (mid,)).fetchone()
                if "text" in fields
                else None
            )
            c.execute(f"UPDATE memories SET {cols} WHERE id=?", (*fields.values(), mid))
            if old and old[0] != fields["text"]:
                c.execute("DELETE FROM memories_fts WHERE rowid=?", (mid,))
                c.execute(
                    "INSERT INTO memories_fts(rowid,tokens) VALUES(?,?)",
                    (mid, " ".join(bigrams(fields["text"]))),
                )
                c.execute("DELETE FROM vectors WHERE memory_id=?", (mid,))

    def set_status(self, ids: Iterable[int], status: str, now: float | None = None) -> int:
        ids = list(ids)
        when = None if status == "active" else (now or time.time())
        with self.tx() as c:
            for chunk in _chunks(ids):
                c.execute(
                    f"UPDATE memories SET status=?,archived_at=? WHERE id IN ({_marks(len(chunk))})",
                    (status, when, *chunk),
                )
        return len(ids)

    def delete(self, mid: int) -> None:
        with self.tx() as c:
            for sql in (
                "DELETE FROM relations WHERE memory_id=?",
                "DELETE FROM memories WHERE id=?",
                "DELETE FROM memories_fts WHERE rowid=?",
                "DELETE FROM vectors WHERE memory_id=?",
                "DELETE FROM memory_entities WHERE memory_id=?",
                "DELETE FROM conflicts WHERE a_id=? OR b_id=?",
            ):
                c.execute(sql, (mid,) * sql.count("?"))

    def touch(self, mid: int, now: float | None = None) -> None:
        self.x(
            "UPDATE memories SET last_access=?, access_count=access_count+1 WHERE id=?",
            (now or time.time(), mid),
            quiet=True,
        )

    def count(self, **filters) -> int:
        where = " AND ".join(f"{k}=?" for k in filters) or "1"
        return int(self.q(f"SELECT COUNT(*) FROM memories WHERE {where}", filters.values())[0][0])

    # ------------------------------------------------------------ 关键词 / 向量
    def keyword(self, query: str, limit: int = 60) -> list[tuple[int, float]]:
        terms = sorted(set(bigrams(query)) - QUERY_STOP)[:40]
        if not terms:
            return []
        match = " OR ".join('"' + t.replace('"', "") + '"' for t in terms)
        try:
            rows = self.q(
                # 被更正/归档的记忆不占名次，否则在用的那条会被挤到后面
                "SELECT rowid, bm25(memories_fts) FROM memories_fts WHERE memories_fts MATCH ? "
                "AND rowid IN (SELECT id FROM memories WHERE status='active') "
                "ORDER BY bm25(memories_fts) LIMIT ?",
                (match, limit),
            )
        except sqlite3.OperationalError:
            return []
        return [(int(r[0]), -float(r[1])) for r in rows]

    def set_vector(self, mid: int, vec: np.ndarray) -> None:
        self.x(
            "INSERT OR REPLACE INTO vectors(memory_id,vector) VALUES(?,?)",
            (mid, np.asarray(vec, dtype=np.float32).tobytes()),
        )

    @staticmethod
    def _stack(rows) -> tuple[list[int], np.ndarray]:
        if not rows:
            return [], np.zeros((0, 0), dtype=np.float32)
        return [int(r[0]) for r in rows], np.stack(
            [np.frombuffer(r[1], dtype=np.float32) for r in rows]
        )

    def vectors(self, ids: Iterable[int] | None = None) -> tuple[list[int], np.ndarray]:
        """ids 为 None 时是全部在用记忆的向量；每次回复都要用，缓存着。"""
        if ids is None:
            return self.cached(
                "vectors",
                lambda: self._stack(
                    self.q(
                        "SELECT v.memory_id, v.vector FROM vectors v JOIN memories m ON m.id=v.memory_id "
                        "WHERE m.status='active'"
                    )
                ),
            )
        rows = []
        for chunk in _chunks(list(ids)):
            rows += self.q(
                f"SELECT memory_id, vector FROM vectors WHERE memory_id IN ({_marks(len(chunk))})",
                chunk,
            )
        return self._stack(rows)

    # ------------------------------------------------------------ 图谱
    def entity(self, name: str, type_: str = "thing", now: float | None = None) -> int:
        now = now or time.time()
        name = name.strip()[:30]
        with self.tx() as c:
            row = c.execute("SELECT id FROM entities WHERE name=?", (name,)).fetchone()
            if row:
                c.execute(
                    "UPDATE entities SET mention_count=mention_count+1,last_seen=?,"
                    "type=CASE WHEN ?='person' THEN 'person' ELSE type END WHERE id=?",
                    (now, type_, row[0]),
                )
                return int(row[0])
            cur = c.execute(
                "INSERT INTO entities(name,type,mention_count,first_seen,last_seen) VALUES(?,?,1,?,?)",
                (name, type_, now, now),
            )
            return int(cur.lastrowid)

    def link(self, mid: int, eid: int) -> None:
        self.x("INSERT OR IGNORE INTO memory_entities(memory_id,entity_id) VALUES(?,?)", (mid, eid))

    def relate(self, src: int, dst: int, relation: str, mid: int | None, now=None) -> None:
        self.x(
            "INSERT INTO relations(src,dst,relation,memory_id,updated) VALUES(?,?,?,?,?) "
            "ON CONFLICT(src,dst,relation) DO UPDATE SET weight=weight+1,"
            "memory_id=excluded.memory_id,updated=excluded.updated",
            (src, dst, relation[:12], mid, now or time.time()),
        )

    def entity_names(self) -> dict[str, int]:
        """{名字: id}；每次检索都拿问句和全部名字比一遍，缓存着。"""
        return self.cached(
            "entity_names",
            lambda: {r["name"]: int(r["id"]) for r in self.q("SELECT id,name FROM entities")},
        )

    def entities_named(self, names: Iterable[str]) -> set[int]:
        table = self.entity_names()
        return {table[n] for n in names if n in table}

    def memories_of(self, eids: Iterable[int], limit: int = 40) -> list[int]:
        eids = list(eids)
        if not eids:
            return []
        rows = self.q(
            "SELECT me.memory_id FROM memory_entities me JOIN memories m ON m.id=me.memory_id "
            f"WHERE me.entity_id IN ({_marks(len(eids))}) AND m.status='active' "
            "ORDER BY m.importance DESC LIMIT ?",
            (*eids, limit),
        )
        return [int(r[0]) for r in rows]

    def memory_entity_map(self, mids: Iterable[int]) -> dict[int, set[int]]:
        mids = list(mids)
        out: dict[int, set[int]] = {m: set() for m in mids}
        for chunk in _chunks(mids):
            for r in self.q(
                "SELECT memory_id, entity_id FROM memory_entities "
                f"WHERE memory_id IN ({_marks(len(chunk))})",
                chunk,
            ):
                out[int(r[0])].add(int(r[1]))
        return out

    def delete_entities(self, eids: Iterable[int]) -> int:
        eids = list(eids)
        with self.tx() as c:
            for eid in eids:
                c.execute("DELETE FROM memory_entities WHERE entity_id=?", (eid,))
                c.execute("DELETE FROM relations WHERE src=? OR dst=?", (eid, eid))
                c.execute("DELETE FROM profiles WHERE entity_id=?", (eid,))
                c.execute("DELETE FROM entities WHERE id=?", (eid,))
        return len(eids)

    def merge_entity(self, alias_id: int, into_id: int) -> None:
        """把 alias 实体并进 into：记忆关联、关系、提及次数都搬过去，然后删掉 alias。"""
        if alias_id == into_id:
            return
        with self.tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO memory_entities(memory_id,entity_id,weight) "
                "SELECT memory_id,?,weight FROM memory_entities WHERE entity_id=?",
                (into_id, alias_id),
            )
            c.execute("DELETE FROM memory_entities WHERE entity_id=?", (alias_id,))
            for pick, col in (("?,dst", "src"), ("src,?", "dst")):
                c.execute(
                    f"INSERT OR IGNORE INTO relations(src,dst,relation,memory_id,weight,updated) "
                    f"SELECT {pick},relation,memory_id,weight,updated FROM relations WHERE {col}=?",
                    (into_id, alias_id),
                )
                c.execute(f"DELETE FROM relations WHERE {col}=?", (alias_id,))
            c.execute("DELETE FROM relations WHERE src=dst")
            # 印象下次每周重写时按合并后的记忆重写
            c.execute("DELETE FROM profiles WHERE entity_id=?", (alias_id,))
            c.execute(
                "UPDATE entities SET mention_count=mention_count+(SELECT mention_count FROM entities WHERE id=?),"
                "first_seen=MIN(first_seen,(SELECT first_seen FROM entities WHERE id=?)),"
                "last_seen=MAX(last_seen,(SELECT last_seen FROM entities WHERE id=?)) WHERE id=?",
                (alias_id, alias_id, alias_id, into_id),
            )
            c.execute("DELETE FROM entities WHERE id=?", (alias_id,))

    # ------------------------------------------------------------ 杂项
    def bump(self, key: str, n: float = 1, now: float | None = None) -> None:
        self.x(
            "INSERT INTO daily_stats(day,key,value) VALUES(?,?,?) "
            "ON CONFLICT(day,key) DO UPDATE SET value=value+excluded.value",
            (today(now), key, n),
            quiet=True,
        )

    def cursors(self) -> dict[str, int]:
        return {r[0]: int(r[1]) for r in self.q("SELECT session,turn_id FROM cursors")}

    def cursor(self, session: str) -> int:
        rows = self.q("SELECT turn_id FROM cursors WHERE session=?", (session,))
        return int(rows[0][0]) if rows else 0

    def set_cursor(self, session: str, turn_id: int) -> None:
        self.x(
            "INSERT INTO cursors(session,turn_id) VALUES(?,?) "
            "ON CONFLICT(session) DO UPDATE SET turn_id=MAX(turn_id,excluded.turn_id)",
            (session, turn_id),
            quiet=True,
        )

    def get_kv(self, key: str, default: str = "") -> str:
        rows = self.q("SELECT value FROM kv WHERE key=?", (key,))
        return rows[0][0] if rows else default

    def set_kv(self, key: str, value: str) -> None:
        self.x(
            "INSERT INTO kv(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
            quiet=True,
        )

    def add_working(self, session: str, text: str, hours: float = 24, now=None) -> None:
        now = now or time.time()
        self.x(
            "INSERT INTO working(session,text,created_at,expires_at) VALUES(?,?,?,?)",
            (session, text[:200], now, now + hours * 3600),
            quiet=True,
        )

    def working(self, session: str, now=None, since: float | None = None) -> list[str]:
        """这个聊天还没过期的工作记忆；since 之后记的还在最近聊天里看得到，不算。"""
        rows = self.q(
            "SELECT text FROM working WHERE session=? AND expires_at>? AND created_at<? "
            "ORDER BY id DESC LIMIT 3",
            (session, now or time.time(), since if since is not None else float("inf")),
        )
        return [r[0] for r in rows]
