"""写入（合并/更正）、五路检索、注入块。"""

from __future__ import annotations
import re, time
from datetime import date
from functools import lru_cache
from typing import Any
import numpy as np
from . import models
from .store import Store, text_sim

DEFAULT_WEIGHTS = {
    "semantic": 0.45,
    "keyword": 0.25,
    "graph": 0.08,
    "importance": 0.12,
    "recency": 0.10,
}
KIND_LABEL = {
    "fact": "事实",
    "episode": "经历",
    "reflection": "日记",
    "lesson": "道理",
    "skill": "做法",
}
# DEDUP_TEXT：同一次想起的几条里，说的是同一件事（换了个说法）就只留分高的那条
MERGE_COSINE, MERGE_TEXT, DEDUP_TEXT = 0.92, 0.8, 0.5
# 事实换个说法很常见，text-embedding-v4 对这类中文短句的余弦普遍偏高：余弦够近、字面也有三成重合才算一件事
FACT_MERGE_COSINE, FACT_MERGE_TEXT = 0.88, 0.3
# 群聊里自学来的笔记（source=study）标题长、哪个群都能想起：关键词要沾边、语义也要够近，再轻压一点
STUDY_MIN_SEM, STUDY_TILT = 0.3, -0.05
# 情绪够强的记忆才跟着心情轻推
MOOD_VALENCE = 0.4
ASKED_BONUS = 0.25
# 只靠语义进候选的取最像的这么多条；再往后语义分太低，单靠语义过不了门槛
SEM_TOP = 80
# 问句在问哪一类记忆：「上次/那次/后来」问的是某回发生的事，「平时/一般/老是」问的是长期事实。
# 命中就给对口的种类加一点、给另一类减一点，只是在语义和关键词差不多时分个先后
EPISODE_CUE = re.compile(r"上次|上回|那次|那回|那天|那阵|当时|后来|有一次|有回")
HABIT_CUE = re.compile(r"平时|平常|一般|通常|总是|老是|经常|常常|总爱|习惯")
EPISODE_TILT, HABIT_TILT = 0.10, 0.05
SELF = "大肥鱼"
# 这里只补图谱才用得到的叫法：她自己的叫法来自 xiaoqi_identity.ALIASES，
# 熟人外号来自 xiaoqi_social_graph.people()（含 private/aliases.json，改了要重启）；
# settings.json 的 aliases 可以再补或覆盖
EXTRA_ALIASES = {"我": SELF, "小肥鱼": SELF, "LOL": "英雄联盟", "lol": "英雄联盟"}


@lru_cache(maxsize=1)
def _base_aliases() -> dict[str, str]:
    import xiaoqi_identity as identity
    import xiaoqi_social_graph as social_graph

    table = {name: SELF for name in identity.ALIASES}
    for person in social_graph.people().values():
        for name in person["names"]:
            table[name.replace("🔥", "火")] = person["name"]
    table.update(EXTRA_ALIASES)
    table.pop(SELF, None)
    return table


def aliases(settings: dict | None = None) -> dict[str, str]:
    return {**_base_aliases(), **((settings or {}).get("aliases") or {})}


def canon(name: str, settings: dict | None = None) -> str:
    # 群里把小火、大火写成小🔥、大🔥，一律当“火”
    name = re.sub(r"\s+", "", str(name or "")).replace("🔥", "火")[:30]
    return aliases(settings).get(name, name)


def same_fact(cosine: float, a: str, b: str) -> bool:
    """两条同源事实算不算一件事（写入时合并和每日合并共用）。"""
    sim = text_sim(a, b)
    return sim >= MERGE_TEXT or (cosine >= FACT_MERGE_COSINE and sim >= FACT_MERGE_TEXT)


def expired(memory: dict[str, Any], now: float) -> bool:
    return float((memory.get("meta") or {}).get("expires_at") or float("inf")) <= now


def _cos(vec: np.ndarray, mat: np.ndarray) -> np.ndarray:
    if vec is None or mat.size == 0:
        return np.zeros((0,), dtype=np.float32)
    v = vec / (np.linalg.norm(vec) + 1e-8)
    return (mat @ v) / (np.linalg.norm(mat, axis=1) + 1e-8)


def visible(memory: dict[str, Any], session: str, wide: bool = False) -> bool:
    """wide：琴酒私聊时群里的记忆也算（群聊他都在场），别人的私聊永远不算。"""
    vis = memory.get("visibility") or "private"
    return (
        vis == "public"
        or (bool(session) and memory.get("source") == session)
        or (wide and vis == "group")
    )


class Engine:
    def __init__(self, store: Store, settings: dict[str, Any]):
        self.store, self.settings = store, settings

    def remember(
        self,
        text: str,
        kind: str,
        *,
        importance=0.5,
        valence=0.0,
        source="",
        sender="",
        visibility="private",
        pinned=False,
        entities=(),
        relations=(),
        replaces=(),
        meta=None,
        now=None,
        vector=None,
    ) -> int:
        text = re.sub(r"\s+", " ", str(text or "")).strip()
        if not text:
            raise ValueError("空记忆")
        now = now or time.time()
        vec = vector if vector is not None else models.embed(text)
        same = self._near_duplicate(text, kind, source, visibility, vec)
        if same:
            old = self.store.get(same)
            # 事实以新说法为准（钉住的不被没钉住的改写）；经历留信息更全的那句
            if kind == "fact":
                keep = old["text"] if old["pinned"] and not pinned else text
            else:
                keep = text if len(text) > len(old["text"]) else old["text"]
            fields = {}
            if keep == text and kind == "fact":
                # 新说法的有效期、出处跟着换；新说法是长期的就去掉旧的有效期
                old_meta = {k: v for k, v in (old.get("meta") or {}).items() if k != "expires_at"}
                fields = {"meta": {**old_meta, **(meta or {})}, "sender": sender or old["sender"]}
            self.store.update(
                same,
                importance=max(old["importance"], importance),
                last_access=now,
                text=keep,
                pinned=int(old["pinned"] or pinned),
                **fields,
            )
            if keep != old["text"] and vec is not None:
                # 换了说法，向量也跟着换，不然语义检索还按旧句子找
                self.store.set_vector(same, vec)
            self.store.bump("合并记忆", now=now)
            mid = same
        else:
            mid = self.store.insert(
                text,
                kind,
                importance=importance,
                valence=valence,
                source=source,
                sender=sender,
                visibility=visibility,
                pinned=pinned,
                meta=meta,
                now=now,
            )
            if vec is not None:
                self.store.set_vector(mid, vec)
        ids = {}
        for name, etype in entities:
            name = canon(name, self.settings)
            if name:
                ids[name] = self.store.entity(name, etype or "thing", now=now)
                self.store.link(mid, ids[name])
        for src, dst, rel in relations:
            src, dst = canon(src, self.settings), canon(dst, self.settings)
            if src and dst and rel and src != dst:
                a = ids.get(src) or self.store.entity(src, now=now)
                b = ids.get(dst) or self.store.entity(dst, now=now)
                self.store.relate(a, b, rel, mid, now=now)
        for old_id in replaces:
            self.supersede(int(old_id), mid, now=now)
        return mid

    def _near_duplicate(self, text, kind, source, visibility, vec) -> int | None:
        rows = self.store.q(
            "SELECT id,text FROM memories WHERE status='active' AND kind=? AND source=? "
            "AND visibility=? ORDER BY id DESC LIMIT 300",
            (kind, source, visibility),
        )
        if not rows:
            return None
        for r in rows:
            if text_sim(text, r["text"]) >= MERGE_TEXT:
                return int(r["id"])
        if vec is None:
            return None
        ids, mat = self.store.vectors([int(r["id"]) for r in rows])
        if not ids:
            return None
        sims = _cos(vec, mat)
        if kind == "fact":
            texts = {int(r["id"]): r["text"] for r in rows}
            for i in np.argsort(-sims):
                if float(sims[i]) < FACT_MERGE_COSINE:
                    break
                if same_fact(float(sims[i]), text, texts[ids[i]]):
                    return ids[i]
            return None
        best = int(np.argmax(sims))
        return ids[best] if float(sims[best]) >= MERGE_COSINE else None

    def hubs(self) -> set[int]:
        """她自己，加上挂在 15% 以上在用记忆上的实体（至少 15 条）。"""

        def build() -> set[int]:
            total = self.store.count(status="active")
            rows = self.store.q(
                "SELECT me.entity_id FROM memory_entities me JOIN memories m ON m.id=me.memory_id "
                "WHERE m.status='active' GROUP BY me.entity_id HAVING COUNT(*)>?",
                (max(15, int(total * 0.15)),),
            )
            return {int(r[0]) for r in rows} | self.store.entities_named([SELF])

        return self.store.cached("hubs", build)

    def supersede(self, old_id: int, new_id: int, now=None):
        old = self.store.get(old_id)
        if not old or old_id == new_id or old["status"] != "active":
            return
        now = now or time.time()
        meta = dict(old.get("meta") or {})
        meta["superseded_by"] = new_id
        with self.store.tx():
            self.store.update(old_id, status="superseded", archived_at=now, meta=meta)
            self.store.x(
                "INSERT OR REPLACE INTO conflicts(a_id,b_id,reason,resolved,created_at) VALUES(?,?,?,1,?)",
                (old_id, new_id, "新事实更正旧事实", now),
            )
        self.store.bump("更正记忆", now=now)

    def recall(
        self,
        query: str,
        session: str,
        *,
        speaker_name="",
        k=None,
        min_score=None,
        now=None,
        touch=True,
        explain=False,
        mood: float = 0.0,
        wide: bool = False,
        exclude=(),
    ) -> list[dict[str, Any]]:
        query = str(query or "").strip()
        if not query:
            return []
        now = now or time.time()
        s = self.settings
        group = str(session).endswith("@chatroom")
        if k is None:
            k = int(s.get("group_recall_k" if group else "private_recall_k", 2))
        if min_score is None:
            min_score = float(s.get("group_min_score" if group else "private_min_score", 0.3))
        if k <= 0:
            return []
        w = {**DEFAULT_WEIGHTS, **(s.get("weights") or {})}
        half_life = float(s.get("recency_half_life_days", 14.0))
        kw = self.store.keyword(query)
        tilt = self._kind_tilt(query)
        # 按 BM25 分数和最高分的比值算：只沾一个词的不该和全中的差不多
        kw_top = max((v for _, v in kw), default=0.0) or 1.0
        kw_rank = {mid: v / kw_top for mid, v in kw}
        sem: dict[int, float] = {}
        sem_top: list[int] = []
        qvec = models.embed(query)
        if qvec is not None:
            ids, mat = self.store.vectors()
            if ids:
                scores = np.clip((_cos(qvec, mat) - 0.35) / 0.45, 0.0, 1.0)
                sem = dict(zip(ids, scores.tolist()))
                sem_top = [ids[i] for i in np.argsort(-scores)[:SEM_TOP] if scores[i] > 0.15]
        # 她自己和琴酒这种挂在一大半记忆上的人，拿来做图谱种子等于没筛
        hubs = self.hubs()
        speaker = canon(speaker_name, s) if speaker_name else ""
        alias_table = aliases(s)
        names = self.store.entity_names()
        named = [n for n in names if n != SELF and n in query]
        named += [canon(a, s) for a in alias_table if a in query and len(a) > 1]
        # 问句里点了名的人/东西：和他挂钩的记忆就是在问的那件事，单独加分
        asked = self.store.entities_named(named) - hubs
        # 整理时实体只挂在 about 上，正文里写了这个名字（或别名）却没挂上的也算
        asked_names = {n for n, eid in names.items() if eid in asked}
        asked_names |= {a for a, c in alias_table.items() if c in asked_names and len(a) > 1}
        direct = (asked | self.store.entities_named([speaker])) - hubs
        top_ids = [m for m, _ in kw[:5]] + sem_top[:5]
        # 顺着最像的几条记忆扩出去的人只算半个种子：一条记忆自己的人不该把自己的图谱分拉满
        expanded = (
            {e for ents in self.store.memory_entity_map(top_ids).values() for e in ents}
            - hubs
            - direct
        )
        seed_entities = direct | expanded
        candidates = set(kw_rank) | set(sem_top) | set(self.store.memories_of(seed_entities))
        candidates -= set(exclude)
        if not candidates:
            return []
        ent_map = self.store.memory_entity_map(candidates)
        rows = []
        for mid, m in self.store.get_many(candidates).items():
            if m["status"] != "active" or not visible(m, session, wide) or expired(m, now):
                continue
            # 周记是回顾道理用的，不拿来聊天
            if m["kind"] == "reflection" and (m.get("meta") or {}).get("weekly"):
                continue
            s_kw = kw_rank.get(mid, 0.0)
            s_sem = sem.get(mid, 0.0)
            study = group and m["source"] == "study"
            if study and not (s_kw > 0 and s_sem >= STUDY_MIN_SEM):
                continue
            ents = ent_map.get(mid, set())
            about_asked = bool(ents & asked) or any(n in m["text"] for n in asked_names)
            # 挂着被点名的人就满分；只沾到扩出来的人算一半，挂的人多不额外加分
            s_graph = 1.0 if ents & direct else 0.5 if ents & expanded else 0.0
            if not (s_kw or s_sem > 0.15 or s_graph):
                continue
            age = max(0.0, (now - m["created_at"]) / 86400)
            hot = m["access_count"] >= 10 and now - m["last_access"] < 30 * 86400
            s_rec = 0.5 ** (age / (half_life * (2 if hot else 1)))
            score = (
                w["semantic"] * s_sem
                + w["keyword"] * s_kw
                + w["graph"] * s_graph
                + w["importance"] * float(m["importance"])
                + w["recency"] * s_rec
                + (0.05 if m["pinned"] else 0)
                + (ASKED_BONUS if about_asked else 0)
                + tilt.get(m["kind"], tilt.get("", 0.0))
                + (STUDY_TILT if study else 0)
            )
            # 情绪一致：心情好时更容易想起开心的事，难过时反之；只是轻推一下
            valence = float(m.get("valence") or 0)
            if abs(valence) >= MOOD_VALENCE and mood * valence > 0.04:
                score += 0.04
            m["score"] = round(score, 4)
            if explain:
                m["detail"] = {
                    "语义": round(s_sem, 3),
                    "关键词": round(s_kw, 3),
                    "图谱": round(s_graph, 3),
                    "重要性": round(float(m["importance"]), 3),
                    "新鲜度": round(s_rec, 3),
                }
            rows.append(m)
        rows.sort(key=lambda r: (-r["score"], -r["id"]))
        picked = []
        for r in rows:
            if r["score"] < min_score and not explain:
                break
            if any(text_sim(r["text"], p["text"]) >= DEDUP_TEXT for p in picked):
                continue
            picked.append(r)
            if len(picked) >= k:
                break
        if touch and not explain:
            for r in picked:
                self.store.touch(r["id"], now=now)
        return picked

    @staticmethod
    def _kind_tilt(query: str) -> dict[str, float]:
        """按问句的时间提示给记忆种类的加减分；键 "" 是其余种类。"""
        if EPISODE_CUE.search(query):
            return {"episode": EPISODE_TILT, "fact": -EPISODE_TILT}
        if HABIT_CUE.search(query):
            return {"fact": HABIT_TILT, "": -HABIT_TILT}
        return {}

    @staticmethod
    def when(ts: float, now=None) -> str:
        # 按日历日算：昨晚 22 点的事到今早 8 点就是“昨天”，不是“今天”
        days = (date.fromtimestamp(now or time.time()) - date.fromtimestamp(ts)).days
        return (
            "今天"
            if days <= 0
            else "昨天"
            if days == 1
            else f"{days}天前"
            if days < 7
            else time.strftime("%m月%d日", time.localtime(ts))
        )

    def block(self, memories: list[dict[str, Any]], notes: list[str] = ()) -> str:
        """notes 是已经写好前缀的短句，比如“刚约定的：…”“你眼中的小火：…”。
        怎么用这一块写在 system 的静态规矩里（能命中前缀缓存），这里只放条目。"""
        if not memories and not notes:
            return ""
        lines = ["【你记得的事】"]
        for m in memories:
            lines.append(
                f"- {self.when(m['created_at'])}·{KIND_LABEL.get(m['kind'], '')}：{m['text']}"
            )
        lines.extend(f"- {n}" for n in notes)
        return "\n".join(lines)
