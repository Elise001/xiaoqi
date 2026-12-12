"""治理：衰减、归档、到期、清理、合并、冲突检测、上限、体检。

每一步都是一两条批量语句或一个事务，不再逐条提交：几千条记忆逐条 commit 时，
主线程回复要排在后台线程后面等锁。
"""

from __future__ import annotations
import time
from typing import Any
import numpy as np
from .engine import FACT_MERGE_COSINE, aliases, same_fact
from .store import Store, bigrams, text_sim

ANTONYMS = [
    ("喜欢", "讨厌"),
    ("爱", "恨"),
    ("能", "不能"),
    ("会", "不会"),
    ("是", "不是"),
    ("要", "不要"),
    ("可以", "不可以"),
    ("同意", "反对"),
]


class Governance:
    def __init__(self, store: Store, settings: dict[str, Any]):
        self.store, self.settings = store, settings

    def decay(self, rate: float | None = None, now: float | None = None) -> int:
        """所有 active 记忆 importance *= (1 - rate)；常用常新的衰减减半。"""
        rate = rate or float(self.settings.get("decay_rate", 0.01))
        now = now or time.time()
        cur = self.store.x(
            "UPDATE memories SET importance=importance*CASE "
            "WHEN access_count>=10 AND last_access>? THEN ? ELSE ? END "
            "WHERE status='active' AND pinned=0",
            (now - 30 * 86400, 1 - rate / 2, 1 - rate),
        )
        self.store.bump("衰减", now=now)
        return cur.rowcount

    def archive(
        self,
        below: float | None = None,
        older: int | None = None,
        protect: int | None = None,
        now: float | None = None,
    ) -> int:
        """importance < below 且创建 > older 天的归档；最近 protect 天碰过的保护。"""
        below = below or float(self.settings.get("archive_below", 0.3))
        older = older or int(self.settings.get("archive_days", 30))
        protect = protect or 30
        now = now or time.time()
        cur = self.store.x(
            "UPDATE memories SET status='archived',archived_at=? WHERE status='active' AND pinned=0 "
            "AND importance<? AND created_at<? AND last_access<?",
            (now, below, now - older * 86400, now - protect * 86400),
        )
        self.store.bump("归档", now=now)
        return cur.rowcount

    def expire(self, now: float | None = None) -> int:
        """过了有效期（meta.expires_at）的归档：眼下的状态、一次性计划只记几天。"""
        now = now or time.time()
        cur = self.store.x(
            "UPDATE memories SET status='archived',archived_at=? WHERE status='active' AND pinned=0 "
            "AND json_extract(meta,'$.expires_at') <= ?",
            (now, now),
        )
        return cur.rowcount

    def purge(self, keep: int | None = None, now: float | None = None) -> int:
        """删除归档 > keep 天的记忆。"""
        keep = keep or 180
        now = now or time.time()
        rows = self.store.q(
            "SELECT id FROM memories WHERE status='archived' AND archived_at<? AND archived_at>0",
            (now - keep * 86400,),
        )
        with self.store.tx():
            for r in rows:
                self.store.delete(r["id"])
        return len(rows)

    def merge_similar(self, threshold: float = 0.92, now: float | None = None) -> int:
        """合并说的是同一件事的同类记忆：只在同一个聊天、同一可见范围里合，钉住的不被合掉。
        事实按 engine.same_fact（余弦 ≥0.88 且字面重合 ≥0.3），其余种类按余弦 >= threshold。"""
        now = now or time.time()
        merged = 0
        for kind in ["fact", "episode", "reflection", "lesson", "skill"]:
            rows = {
                r["id"]: dict(r)
                for r in self.store.q(
                    "SELECT id,text,importance,source,visibility,created_at,pinned FROM memories "
                    "WHERE status='active' AND kind=? ORDER BY id",
                    (kind,),
                )
            }
            if len(rows) < 2:
                continue
            ids, mat = self.store.vectors(list(rows))
            if len(ids) < 2:
                continue
            unit = mat / (np.linalg.norm(mat, axis=1, keepdims=True) + 1e-8)
            sims = np.triu(unit @ unit.T, 1)
            gone: set[int] = set()
            floor = FACT_MERGE_COSINE if kind == "fact" else threshold
            for i, j in zip(*np.nonzero(sims >= floor)):
                ma, mb = rows[ids[i]], rows[ids[j]]
                if ma["id"] in gone or mb["id"] in gone:
                    continue
                if kind == "fact" and not same_fact(float(sims[i, j]), ma["text"], mb["text"]):
                    continue
                # 免得群里的记忆被私聊那条顶掉
                if (ma["source"], ma["visibility"]) != (mb["source"], mb["visibility"]):
                    continue
                # 钉住的总是留下（两条都钉住就都不动）；其余事实以新说法为准，别的留信息更全的
                if ma["pinned"] and mb["pinned"]:
                    continue
                if ma["pinned"] != mb["pinned"]:
                    keep_a = bool(ma["pinned"])
                elif kind == "fact":
                    keep_a = ma["created_at"] >= mb["created_at"]
                else:
                    keep_a = len(ma["text"]) >= len(mb["text"])
                keep, drop = (ma, mb) if keep_a else (mb, ma)
                with self.store.tx():
                    self.store.update(
                        keep["id"],
                        importance=max(ma["importance"], mb["importance"]),
                        last_access=now,
                    )
                    self.store.set_status([drop["id"]], "archived", now=now)
                keep["importance"] = max(ma["importance"], mb["importance"])
                gone.add(drop["id"])
                merged += 1
        self.store.bump("合并相似", now=now)
        return merged

    def merge_entities(self) -> int:
        """别名并到正名；只差大小写/空格的并到提及最多的那个。"""
        merged = 0
        for alias, name in aliases(self.settings).items():
            a = self.store.q("SELECT id FROM entities WHERE name=?", (alias,))
            if not a or alias == name:
                continue
            b = self.store.q("SELECT id FROM entities WHERE name=?", (name,))
            if b:
                self.store.merge_entity(a[0]["id"], b[0]["id"])
            else:
                self.store.x("UPDATE entities SET name=? WHERE id=?", (name, a[0]["id"]))
            merged += 1
        groups: dict[str, list] = {}
        for r in self.store.q("SELECT id,name FROM entities ORDER BY mention_count DESC"):
            groups.setdefault("".join(r["name"].split()).casefold(), []).append(r["id"])
        for ids in groups.values():
            for alias_id in ids[1:]:
                self.store.merge_entity(alias_id, ids[0])
                merged += 1
        return merged

    def prune_entities(self, generic=()) -> int:
        """删掉图谱里的杂项：话题类（旧提示词抽出来的短语）、泛称、过长的名字、没有在用记忆挂着的。"""
        rows = self.store.q(
            "SELECT e.id FROM entities e WHERE NOT EXISTS ("
            "SELECT 1 FROM memory_entities me JOIN memories m ON m.id=me.memory_id "
            "WHERE me.entity_id=e.id AND m.status='active')"
        )
        doomed = {r["id"] for r in rows}
        for r in self.store.q("SELECT id,name,type FROM entities"):
            if (
                r["type"] not in ("person", "place", "thing")
                or r["name"] in generic
                or len(r["name"]) > 12
            ):
                doomed.add(r["id"])
        return self.store.delete_entities(doomed)

    def detect_conflicts(self, now: float | None = None) -> int:
        """同实体 + 相似 + 反义词 → conflicts 表。"""
        now = now or time.time()
        detected = 0
        for e in self.store.q("SELECT id FROM entities WHERE mention_count>=2"):
            mids = self.store.memories_of([e["id"]])
            if len(mids) < 2:
                continue
            got = self.store.get_many(mids)
            rows = [got[m] for m in mids if m in got]
            for i, a in enumerate(rows):
                for b in rows[i + 1 :]:
                    if text_sim(a["text"], b["text"]) < 0.6:
                        continue
                    for w1, w2 in ANTONYMS:
                        if (w1 in a["text"] and w2 in b["text"]) or (
                            w2 in a["text"] and w1 in b["text"]
                        ):
                            self.store.x(
                                "INSERT OR IGNORE INTO conflicts(a_id,b_id,reason,resolved,created_at) VALUES(?,?,?,0,?)",
                                (a["id"], b["id"], f"矛盾：{w1}/{w2}", now),
                                quiet=True,
                            )
                            detected += 1
                            break
        return detected

    def trim_kind(self, kind: str, limit: int, now: float | None = None) -> int:
        """kind 数量超 limit，归档最不重要的。"""
        rows = self.store.q(
            "SELECT id FROM memories WHERE status='active' AND pinned=0 AND kind=? "
            "ORDER BY importance",
            (kind,),
        )
        if len(rows) <= limit:
            return 0
        return self.store.set_status(
            [r["id"] for r in rows[: len(rows) - limit]], "archived", now=now
        )

    def health(self) -> dict[str, Any]:
        """体检报告：重复、孤儿实体、僵尸事实、未处理冲突。"""
        rows = self.store.q("SELECT id,text FROM memories WHERE status='active'")
        grams = [(r["id"], set(bigrams(r["text"]))) for r in rows]
        duplicates = []
        checked = set()
        for i, (aid, a) in enumerate(grams):
            if aid in checked:
                continue
            for bid, b in grams[i + 1 :]:
                if bid in checked:
                    continue
                sim = len(a & b) / max(1, len(a | b))
                if sim >= 0.85:
                    duplicates.append((aid, bid, round(sim, 2)))
                    checked.add(bid)
        orphan_entities = [
            r["id"] for r in self.store.q("SELECT id FROM entities WHERE mention_count=0")
        ]
        zombie_facts = [
            r["id"]
            for r in self.store.q(
                "SELECT id FROM memories WHERE status='active' AND kind='fact' AND importance<0.2 AND access_count=0"
            )
        ]
        unresolved = [
            (r["a_id"], r["b_id"], r["reason"])
            for r in self.store.q("SELECT a_id,b_id,reason FROM conflicts WHERE resolved=0")
        ]
        return {
            "duplicates": duplicates,
            "orphan_entities": orphan_entities,
            "zombie_facts": zombie_facts,
            "unresolved_conflicts": unresolved,
        }
