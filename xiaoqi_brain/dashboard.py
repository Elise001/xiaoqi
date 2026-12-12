"""记忆面板：http://127.0.0.1:5678

只读写 brain.db，不碰微信。机器人在跑时也可以打开。
"""

import json
import os
import sqlite3
import sys
import time
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from xiaoqi_launcher import BRAIN_PORT, port_open, runtime_environment  # noqa: E402

# 单实例：Windows 上 werkzeug 开着 SO_REUSEADDR，第二个面板照样能绑上同一个端口，白占一份内存。
# 在加载记忆库、连微信库之前就看端口
if __name__ == "__main__" and port_open(BRAIN_PORT):
    print(f"记忆面板已经在跑：http://127.0.0.1:{BRAIN_PORT} ，这个不再启动", flush=True)
    sys.exit(0)

os.chdir(PROJECT)

from flask import Flask, jsonify, request, send_from_directory  # noqa: E402

for _k, _v in runtime_environment(os.environ).items():
    os.environ.setdefault(_k, _v)

import xiaoqi_brain  # noqa: E402
from xiaoqi_brain import evaluate, models  # noqa: E402
from xiaoqi_brain.engine import DEFAULT_WEIGHTS  # noqa: E402

app = Flask(__name__, static_folder=str(Path(__file__).parent / "web"), static_url_path="")
xiaoqi_brain.init()
S = xiaoqi_brain._STORE
E = xiaoqi_brain._ENGINE
G = xiaoqi_brain._GOV


def _session_names() -> dict[str, str]:
    names = {}
    try:
        cfg = json.loads((PROJECT / "config.json").read_text(encoding="utf-8-sig"))
        if cfg.get("owner_wxid"):
            names[cfg["owner_wxid"]] = f"和{cfg.get('owner_name') or '老大'}的私聊"
        from wechatauto import WeChatDB

        db = WeChatDB(account=cfg["db_account"])
        for g in db.get_groups():
            if str(g.get("username", "")).endswith("@chatroom"):
                names[g["username"]] = str(g.get("name") or "群聊")
    except Exception:  # noqa: BLE001 - 取不到群名就显示原始 ID
        pass
    return names


NAMES = _session_names()


def name_of(source: str) -> str:
    if not source:
        return "未标来源"
    if source in ("study", "self"):
        return "自己学的" if source == "study" else "她自己想的"
    return NAMES.get(source) or ("某个群" if source.endswith("@chatroom") else "某个私聊")


def strength(m: dict, now: float) -> float:
    half = float(xiaoqi_brain.load_settings().get("recency_half_life_days", 14.0))
    age = max(0.0, (now - m["created_at"]) / 86400)
    return round(
        float(m["importance"]) * (0.5 ** (age / (half * 4))) + (0.15 if m["pinned"] else 0), 3
    )


def public(m: dict, now: float | None = None) -> dict:
    now = now or time.time()
    return {
        "id": m["id"],
        "kind": m["kind"],
        "text": m["text"],
        "importance": round(float(m["importance"]), 2),
        "pinned": bool(m["pinned"]),
        "status": m["status"],
        "visibility": m["visibility"],
        "source": m["source"],
        "source_name": name_of(m["source"]),
        "created_at": m["created_at"],
        "access_count": m["access_count"],
        "strength": strength(m, now),
        "score": m.get("score"),
        "detail": m.get("detail"),
    }


def _pending() -> list[dict]:
    import xiaoqi_memory as memory

    cursors = S.cursors()
    try:
        with memory.connect() as con:
            totals = con.execute("SELECT chat, COUNT(*) FROM turns GROUP BY chat").fetchall()
            out = [
                {
                    "source": chat,
                    "name": name_of(chat),
                    "turns": total,
                    "waiting": con.execute(
                        "SELECT COUNT(*) FROM turns WHERE chat=? AND id>?",
                        (chat, cursors.get(chat, 0)),
                    ).fetchone()[0],
                }
                for chat, total in totals
            ]
    except sqlite3.Error:
        return []
    return sorted(out, key=lambda r: -r["turns"])


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/overview")
def overview():
    kinds = dict(S.q("SELECT kind, COUNT(*) FROM memories WHERE status='active' GROUP BY kind"))
    statuses = dict(S.q("SELECT status, COUNT(*) FROM memories GROUP BY status"))
    sources = [
        {"source": r[0], "name": name_of(r[0]), "count": r[1]}
        for r in S.q(
            "SELECT source, COUNT(*) FROM memories WHERE status='active' GROUP BY source ORDER BY 2 DESC"
        )
    ]
    last = S.q("SELECT MAX(created_at) FROM memories")[0][0]
    return jsonify(
        {
            "kinds": kinds,
            "statuses": statuses,
            "total": sum(kinds.values()),
            "people": S.q("SELECT COUNT(*) FROM entities WHERE type='person'")[0][0],
            "relations": S.q("SELECT COUNT(*) FROM relations")[0][0],
            "vectors": S.q("SELECT COUNT(*) FROM vectors")[0][0],
            "last_memory": last,
            "last_maintenance": S.get_kv("last_maintenance"),
            "sources": sources,
            "pending": _pending(),
            "weights": {**DEFAULT_WEIGHTS, **(xiaoqi_brain.load_settings().get("weights") or {})},
            "thresholds": {
                "private": xiaoqi_brain.load_settings().get("private_min_score", 0.25),
                "group": xiaoqi_brain.load_settings().get("group_min_score", 0.45),
            },
        }
    )


@app.get("/api/memories")
def memories():
    kind = request.args.get("kind", "")
    status = request.args.get("status", "active")
    source = request.args.get("source", "")
    q = request.args.get("q", "").strip()
    page = max(1, int(request.args.get("page", 1)))
    per = min(100, int(request.args.get("per", 30)))
    where, args = ["status=?"], [status]
    for col, val in (("kind", kind), ("source", source)):
        if val:
            where.append(f"{col}=?")
            args.append(val)
    if q:
        where.append("instr(text, ?) > 0")
        args.append(q)
    w = " AND ".join(where)
    total = S.q(f"SELECT COUNT(*) FROM memories WHERE {w}", args)[0][0]
    rows = S.q(
        f"SELECT * FROM memories WHERE {w} ORDER BY pinned DESC, created_at DESC LIMIT ? OFFSET ?",
        (*args, per, (page - 1) * per),
    )
    now = time.time()
    return jsonify(
        {"total": total, "page": page, "per": per, "items": [public(S.row(r), now) for r in rows]}
    )


@app.patch("/api/memories/<int:mid>")
def edit_memory(mid):
    m = S.get(mid)
    if not m:
        return jsonify({"error": "这条记忆已经不在了"}), 404
    body = request.get_json(force=True) or {}
    fields = {}
    if "text" in body:
        text = str(body["text"]).strip()
        if not text:
            return jsonify({"error": "内容不能为空"}), 400
        fields["text"] = text
    if "importance" in body:
        fields["importance"] = max(0.0, min(1.0, float(body["importance"])))
    if "pinned" in body:
        fields["pinned"] = int(bool(body["pinned"]))
    if body.get("status") in ("active", "archived"):
        fields["status"] = body["status"]
        fields["archived_at"] = None if body["status"] == "active" else time.time()
    S.update(mid, **fields)
    if "text" in fields:
        vec = models.embed(fields["text"])
        if vec is not None:
            S.set_vector(mid, vec)
    return jsonify(public(S.get(mid)))


@app.delete("/api/memories/<int:mid>")
def delete_memory(mid):
    S.delete(mid)
    return jsonify({"ok": True})


@app.post("/api/recall")
def recall():
    body = request.get_json(force=True) or {}
    query = str(body.get("query") or "").strip()
    session = str(body.get("session") or "")
    if not query:
        return jsonify({"error": "先写一句话"}), 400
    group = session.endswith("@chatroom")
    k = int(xiaoqi_brain.load_settings().get("group_recall_k" if group else "private_recall_k", 2))
    floor = float(
        xiaoqi_brain.load_settings().get("group_min_score" if group else "private_min_score", 0.3)
    )
    rows = E.recall(query, session, k=12, touch=False, explain=True)
    now, picked = time.time(), 0
    items = []
    for r in rows:
        item = public(r, now)
        item["recalled"] = picked < k and r["score"] >= floor
        picked += item["recalled"]
        items.append(item)
    return jsonify({"items": items, "k": k, "threshold": floor})


@app.get("/api/people")
def people():
    rows = S.q(
        "SELECT e.id, e.name, e.type, e.mention_count, COUNT(m.id) AS memories "
        "FROM entities e LEFT JOIN memory_entities me ON me.entity_id=e.id "
        "LEFT JOIN memories m ON m.id=me.memory_id AND m.status='active' "
        "GROUP BY e.id ORDER BY (e.type='person') DESC, e.mention_count DESC LIMIT 200"
    )
    return jsonify([dict(r) for r in rows])


@app.get("/api/people/<int:eid>")
def person(eid):
    e = S.q("SELECT * FROM entities WHERE id=?", (eid,))
    if not e:
        return jsonify({"error": "找不到这个人"}), 404
    mids = [
        r[0]
        for r in S.q(
            "SELECT m.id FROM memory_entities me JOIN memories m ON m.id=me.memory_id "
            "WHERE me.entity_id=? AND m.status='active' ORDER BY m.kind='fact' DESC, m.created_at DESC LIMIT 40",
            (eid,),
        )
    ]
    rels = S.q(
        "SELECT a.id sid, a.name src, a.type stype, b.id did, b.name dst, b.type dtype, r.relation, r.weight "
        "FROM relations r "
        "JOIN entities a ON a.id=r.src JOIN entities b ON b.id=r.dst "
        "WHERE r.src=? OR r.dst=? ORDER BY r.weight DESC LIMIT 24",
        (eid, eid),
    )
    now = time.time()
    got = S.get_many(mids)
    entity = dict(e[0])
    entity["profile"] = "；".join(
        t for (t,) in S.q("SELECT text FROM profiles WHERE entity_id=?", (eid,))
    )
    return jsonify(
        {
            "entity": entity,
            "memories": [public(got[m], now) for m in mids if m in got],
            "relations": [dict(r) for r in rels],
        }
    )


@app.get("/api/timeline")
def timeline():
    days = min(60, int(request.args.get("days", 21)))
    since = time.time() - days * 86400
    rows = S.q(
        "SELECT * FROM memories WHERE status='active' AND created_at>=? ORDER BY created_at DESC",
        (since,),
    )
    out: dict[str, list] = {}
    now = time.time()
    for r in rows:
        m = S.row(r)
        day = time.strftime("%Y-%m-%d", time.localtime(m["created_at"]))
        out.setdefault(day, []).append(public(m, now))
    return jsonify([{"day": d, "items": items} for d, items in out.items()])


@app.get("/api/health")
def health():
    h = G.health()
    dup_pairs, conflict_pairs = h["duplicates"][:30], h["unresolved_conflicts"][:30]
    got = S.get_many([x for a, b, _ in dup_pairs + conflict_pairs for x in (a, b)])
    dups = [
        {"a": public(got[a]), "b": public(got[b]), "sim": sim}
        for a, b, sim in dup_pairs
        if a in got and b in got
    ]
    conflicts = [
        {"a": public(got[a]), "b": public(got[b]), "reason": reason}
        for a, b, reason in conflict_pairs
        if a in got and b in got
    ]
    stats = [
        dict(r)
        for r in S.q(
            "SELECT day, key, value FROM daily_stats WHERE day>=? ORDER BY day DESC",
            (time.strftime("%Y-%m-%d", time.localtime(time.time() - 7 * 86400)),),
        )
    ]
    return jsonify(
        {
            "duplicates": dups,
            "conflicts": conflicts,
            "orphans": len(h["orphan_entities"]),
            "zombies": len(h["zombie_facts"]),
            "pending": _pending(),
            "stats": stats,
            "last_maintenance": S.get_kv("last_maintenance"),
        }
    )


@app.post("/api/health/merge")
def merge_pair():
    body = request.get_json(force=True) or {}
    keep, drop = int(body["keep"]), int(body["drop"])
    E.supersede(drop, keep)
    S.x(
        "UPDATE conflicts SET resolved=1 WHERE (a_id=? AND b_id=?) OR (a_id=? AND b_id=?)",
        (keep, drop, drop, keep),
    )
    return jsonify({"ok": True})


@app.post("/api/health/orphans")
def clean_orphans():
    n = S.x(
        "DELETE FROM entities WHERE id NOT IN (SELECT entity_id FROM memory_entities) "
        "AND id NOT IN (SELECT src FROM relations) AND id NOT IN (SELECT dst FROM relations)"
    ).rowcount
    return jsonify({"removed": n})


@app.post("/api/health/maintain")
def maintain():
    done = xiaoqi_brain._daily(time.time(), force=True)
    return jsonify({"ok": True, "done": done, "last_maintenance": S.get_kv("last_maintenance")})


@app.post("/api/people/<int:eid>/merge")
def merge_person(eid):
    into = S.q(
        "SELECT id,name FROM entities WHERE name=?",
        (str((request.get_json(force=True) or {}).get("into") or "").strip(),),
    )
    if not into:
        return jsonify({"error": "没有叫这个名字的人"}), 404
    S.merge_entity(eid, into[0]["id"])
    return jsonify({"ok": True, "id": into[0]["id"]})


NUMBERS = [
    ("private_recall_k", "私聊每次最多想起几条", 0, 5, 1),
    ("group_recall_k", "群里每次最多想起几条", 0, 5, 1),
    ("private_min_score", "私聊想起的门槛", 0.1, 0.9, 0.05),
    ("group_min_score", "群里想起的门槛", 0.1, 0.9, 0.05),
]


def _settings_view() -> dict:
    s = xiaoqi_brain.load_settings()
    return {
        "switches": [
            {"key": k, "label": label, "desc": desc, "on": bool(s.get(k, True))}
            for k, label, desc in xiaoqi_brain.SWITCHES
        ],
        "numbers": [
            {"key": k, "label": label, "min": lo, "max": hi, "step": st, "value": s.get(k)}
            for k, label, lo, hi, st in NUMBERS
        ],
    }


@app.get("/api/settings")
def get_settings():
    return jsonify(_settings_view())


@app.patch("/api/settings")
def set_settings():
    body = request.get_json(force=True) or {}
    keys = {k for k, _, _ in xiaoqi_brain.SWITCHES}
    changes = {k: bool(v) for k, v in body.items() if k in keys}
    for k, _, lo, hi, step in NUMBERS:
        if k in body:
            v = max(lo, min(hi, float(body[k])))
            changes[k] = int(v) if step == 1 else round(v, 2)
    xiaoqi_brain.save_settings(changes)
    return jsonify(_settings_view())


@app.get("/api/eval")
def get_eval():
    raw = S.get_kv("eval:last")
    return jsonify(json.loads(raw) if raw else {})


@app.post("/api/eval")
def run_eval():
    return jsonify(evaluate.run())


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=BRAIN_PORT, debug=False)
