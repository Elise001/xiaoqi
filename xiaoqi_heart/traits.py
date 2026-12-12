"""长期性格特质：8 项 0–100 的参数，慢慢被经历推着变，琴酒可以直接改。

变更规则（自动的那条路）：
- 证据只来自夜间反思的投票（trait_votes）。每周汇总一次：7 天里要有 ≥2 天、≥2 个不同的人
  （或琴酒本人）的证据；每个人一周最多推 ±1，合计每项每周 |Δ|≤3。
- 自动变更不出范围 [lo, hi]，离基线不超过 10（30 天怎么推都推不过去）。
- 先挂"待生效"24 小时，琴酒可以"性格 拒绝"；到时没拒绝就生效。
- 连续 4 周没有新证据，每周向基线回 10% 的距离。锁住的项不动。
- 每次变更都写 trait_log（版本号、前后值、理由、证据、来源），"性格 回滚 N"恢复到版本 N 之后的样子。
普通群友的话只能经反思变成一票证据；任何单人指令（"你要更听话"）都改不了特质。
"""

from __future__ import annotations

import json
import time
from collections import defaultdict

from . import store

WEEK = 7 * 86400
PENDING_HOURS = 24
WEEKLY_MAX = 3
DRIFT_MAX = 10
QUIET_WEEKS = 4

# 偏离基线 ≥4 时注入的一句（高, 低）。话痨/好奇已经在 budget 里改气泡和插话，傲娇在"这轮怎么说"里
_DRIFT = {
    "傲娇": ("这阵子嘴更硬了", "这阵子没那么嘴硬，认账快了些"),
    "黏人": ("这阵子更黏琴酒一点", "这阵子没那么黏人"),
    "毒舌": ("对老损友嘴更损了点", "嘴软了些，少损人"),
    "自嘲": ("更爱拿自己开涮", "少拿自己开涮"),
    "好奇": ("更爱追问新鲜事", ""),
    "贪吃": ("更馋了", "没那么馋"),
}


def _clamp(x, lo, hi):
    return max(lo, min(hi, x))


def rows() -> list[dict]:
    with store.connect() as c:
        out = [dict(r) for r in c.execute("SELECT * FROM traits")]
    order = list(store.TRAITS)
    return sorted(out, key=lambda r: order.index(r["name"]) if r["name"] in order else 99)


def get(name: str) -> dict | None:
    with store.connect() as c:
        r = c.execute("SELECT * FROM traits WHERE name=?", (name,)).fetchone()
    return dict(r) if r else None


def emotion_band(value: float | None = None) -> str:
    """情感觉察 → 她谈到感情时的说法。"""
    v = store.trait("情感觉察") if value is None else value
    if v < 35:
        return "不太懂感情是什么 但会跟着乐"
    if v <= 55:
        return "好像有点懂了 只是说不清"
    return "说不清 但心里会软软的"


def _set(c, name, new, source, reason="", evidence=(), now=None, force=False) -> tuple:
    now = time.time() if now is None else now
    r = c.execute("SELECT * FROM traits WHERE name=?", (name,)).fetchone()
    old = float(r["value"])
    lo, hi = (0.0, 100.0) if force else (float(r["lo"]), float(r["hi"]))
    new = round(_clamp(float(new), lo, hi), 1)
    if new == old:
        return old, new, None
    c.execute("UPDATE traits SET value=?, updated=? WHERE name=?", (new, now, name))
    cur = c.execute(
        "INSERT INTO trait_log(name,old,new,reason,evidence,source,ts) VALUES(?,?,?,?,?,?,?)",
        (name, old, new, reason[:120], json.dumps(list(evidence), ensure_ascii=False), source, now),
    )
    return old, new, cur.lastrowid


def set_value(name, value, source="owner", reason="琴酒手动调", force=False, now=None):
    """直接改（琴酒指令用）。返回 (旧值, 新值, 版本号或 None)。"""
    with store.connect() as c:
        return _set(c, name, value, source, reason, now=now, force=force)


def lock(name: str, locked: bool = True) -> None:
    with store.connect() as c:
        c.execute("UPDATE traits SET locked=? WHERE name=?", (int(locked), name))


# ---------------------------------------------------------------- 投票与每周汇总
def vote(name, direction, day, who, evidence, now=None) -> bool:
    if name not in store.TRAITS or direction not in (-1, 1) or not who or not evidence:
        return False
    now = time.time() if now is None else now
    with store.connect() as c:
        c.execute(
            "INSERT INTO trait_votes(name,dir,day,who,evidence,ts) VALUES(?,?,?,?,?,?)",
            (
                name,
                direction,
                day,
                json.dumps(sorted(set(who)), ensure_ascii=False),
                json.dumps(list(evidence), ensure_ascii=False),
                now,
            ),
        )
    return True


def _owner() -> str:
    from . import _owner

    return _owner()


def _tally(votes, owner):
    """一周的票 → (Δ, 理由, 证据)；证据不够返回 (0, …)。"""
    days, people, per, evidence = set(), set(), defaultdict(int), []
    for v in votes:
        who = json.loads(v["who"] or "[]")
        days.add(v["day"])
        people.update(who)
        evidence += json.loads(v["evidence"] or "[]")
        for w in who:
            per[w] += int(v["dir"])
    if len(days) < 2 or not (len(people) >= 2 or owner in people):
        return 0, "", []
    net = sum((x > 0) - (x < 0) for x in per.values())  # 每人一周最多 ±1
    delta = _clamp(net, -WEEKLY_MAX, WEEKLY_MAX)
    return delta, f"7天里{len(days)}天、{len(people)}个人的经历", evidence[:12]


def weekly(now=None) -> list[str]:
    """每周汇总一次：生成待生效变更，没证据的项向基线回一点。返回人看的说明。"""
    now = time.time() if now is None else now
    owner, notes = _owner(), []
    with store.connect() as c:
        for t in [dict(r) for r in c.execute("SELECT * FROM traits")]:
            if t["locked"]:
                continue
            name, value, base = t["name"], float(t["value"]), float(t["baseline"])
            votes = c.execute(
                "SELECT * FROM trait_votes WHERE name=? AND ts>=?", (name, now - WEEK)
            ).fetchall()
            delta, reason, evidence = _tally(votes, owner)
            if delta:
                lo = max(float(t["lo"]), base - DRIFT_MAX)
                hi = min(float(t["hi"]), base + DRIFT_MAX)
                delta = round(_clamp(value + delta, lo, hi) - value, 1)
            if delta:
                c.execute(
                    "UPDATE traits SET pending_delta=?, pending_since=? WHERE name=?",
                    (delta, now, name),
                )
                c.execute(
                    "INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)",
                    (
                        "trait_pending:" + name,
                        json.dumps({"reason": reason, "evidence": evidence}, ensure_ascii=False),
                    ),
                )
                notes.append(f"{name} {delta:+g}（{reason}）")
                continue
            recent = c.execute(
                "SELECT COUNT(*) FROM trait_votes WHERE name=? AND ts>=?",
                (name, now - QUIET_WEEKS * WEEK),
            ).fetchone()[0]
            if not recent and value != base:
                back = base + (value - base) * 0.9
                new = base if abs(back - base) < 0.5 else back
                _set(c, name, new, "regress", f"{QUIET_WEEKS}周没有新证据，往基线回一点", now=now)
        c.execute("DELETE FROM trait_votes WHERE ts<?", (now - 8 * WEEK,))
    return notes


def _apply_pending(c, r, now, source="weekly"):
    meta = c.execute("SELECT value FROM kv WHERE key=?", ("trait_pending:" + r["name"],)).fetchone()
    meta = json.loads(meta[0]) if meta else {}
    base = float(r["baseline"])
    target = float(r["value"]) + float(r["pending_delta"])
    target = _clamp(target, base - DRIFT_MAX, base + DRIFT_MAX)
    out = _set(c, r["name"], target, source, meta.get("reason", ""), meta.get("evidence", ()), now)
    _clear(c, r["name"])
    return out


def _clear(c, name):
    c.execute("UPDATE traits SET pending_delta=0, pending_since=0 WHERE name=?", (name,))
    c.execute("DELETE FROM kv WHERE key=?", ("trait_pending:" + name,))


def settle(now=None) -> int:
    """挂满 24 小时、没被拒绝的变更生效。"""
    now = time.time() if now is None else now
    n = 0
    with store.connect() as c:
        for r in c.execute("SELECT * FROM traits WHERE pending_delta!=0").fetchall():
            if r["locked"]:
                _clear(c, r["name"])
            elif now - float(r["pending_since"]) >= PENDING_HOURS * 3600:
                n += bool(_apply_pending(c, r, now)[2])
    return n


def approve(now=None) -> int:
    now = time.time() if now is None else now
    with store.connect() as c:
        return sum(
            bool(_apply_pending(c, r, now)[2])
            for r in c.execute("SELECT * FROM traits WHERE pending_delta!=0").fetchall()
        )


def reject() -> int:
    with store.connect() as c:
        names = [r[0] for r in c.execute("SELECT name FROM traits WHERE pending_delta!=0")]
        for name in names:
            _clear(c, name)
    return len(names)


# ---------------------------------------------------------------- 版本
def log(limit=10) -> list[dict]:
    with store.connect() as c:
        return [
            dict(r)
            for r in c.execute("SELECT * FROM trait_log ORDER BY version DESC LIMIT ?", (limit,))
        ]


def rollback(version: int | None = None, now=None) -> list[str]:
    """恢复到版本 N 刚生效后的样子；不给 N 就撤掉最近一次变更（那一项回到改之前）。
    回滚本身也记版本。"""
    now = time.time() if now is None else now
    changed = []
    with store.connect() as c:
        if version is None:
            last = c.execute("SELECT * FROM trait_log ORDER BY version DESC LIMIT 1").fetchone()
            if not last:
                return []
            reason = f"撤掉版本{last['version']}"
            old, new, ver = _set(
                c, last["name"], last["old"], "rollback", reason, now=now, force=True
            )
            _clear(c, last["name"])
            return [f"{last['name']} {old:g}→{new:g}"] if ver else []
        for (name,) in c.execute("SELECT name FROM traits ORDER BY rowid").fetchall():
            before = c.execute(
                "SELECT new FROM trait_log WHERE name=? AND version<=? ORDER BY version DESC LIMIT 1",
                (name, version),
            ).fetchone()
            after = c.execute(
                "SELECT old FROM trait_log WHERE name=? AND version>? ORDER BY version LIMIT 1",
                (name, version),
            ).fetchone()
            target = before[0] if before else after[0] if after else None
            if target is None:
                continue
            old, new, ver = _set(
                c, name, target, "rollback", f"回滚到版本{version}", now=now, force=True
            )
            if ver:
                changed.append(f"{name} {old:g}→{new:g}")
            _clear(c, name)
    return changed


def reset(now=None) -> list[str]:
    """全部回基线、清掉待生效和锁（日志保留）。"""
    now = time.time() if now is None else now
    changed = []
    with store.connect() as c:
        for r in c.execute("SELECT name, baseline FROM traits").fetchall():
            old, new, ver = _set(
                c, r["name"], r["baseline"], "reset", "琴酒重置", now=now, force=True
            )
            if ver:
                changed.append(f"{r['name']} {old:g}→{new:g}")
            _clear(c, r["name"])
        c.execute("UPDATE traits SET locked=0")
    return changed


# ---------------------------------------------------------------- 表达
def lines(ctx: dict) -> list[str]:
    """偏离基线明显的特质给一句【这阵子的你】（traits 不在注册表里，由 reflect.lines 带出来）。"""
    parts = []
    for r in rows():
        hint = _DRIFT.get(r["name"])
        diff = float(r["value"]) - float(r["baseline"])
        if hint and abs(diff) >= 4:
            text = hint[0] if diff > 0 else hint[1]
            if text:
                parts.append(text)
    return ["【这阵子的你】" + "；".join(parts)] if parts else []
