"""大肥鱼的长期记忆：对外入口。

六层里归记忆模块管的部分都在这里接线：
- 输入：聊天原文（含语音转写、图片描述）在 turns 表；自学笔记从 learning 的 knowledge 表导入。
  热榜看法不进记忆，只经 xiaoqi_browse.hint 进提示词。
- 记忆：后台线程按会话游标每 12 条（或停聊 20 分钟）整理成经历 + 事实 + 人物关系，写向量；
  缺向量的（当时接口歇着）每轮补 20 条。
  事实只从别人说的话里抽：她自己说的、作品记录和程序模板不算；about/said_by 必须是这段聊天里的人，
  said_by 的 wxid 记进 sender；眼下的状态和计划带有效期（meta.expires_at），到期归档。
- 情绪：情绪够强（|valence| ≥ 0.4）的经历才推心情；检索时按当前心情轻推同色调的记忆。
- 表达：只往提示词追加“你记得的事”一块（只有条目，用法写在静态规矩里），人设文件不动。
  最近聊天里还看得到的（同会话 created_at >= since）不再想起。
- 反馈：被说记错了就给刚想起的记忆降权 15% 并记一笔；每天（01:30 以后）提炼事实、日记、道理，
  每周写人物印象（按群）和周记。
每一项都有开关（settings.json），xiaoqi_memory 只用 is_enabled / ingest_message / get_memory_injection / remember / forget。
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from . import models
from .engine import MOOD_VALENCE, Engine, aliases, canon
from .governance import Governance
from .store import Store, text_sim

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
SETTINGS_FILE = ROOT / "settings.json"
DB_FILE = ROOT / "brain.db"
# 聊天原文在 xiaoqi_memory.DB（turns 表），经 _turn_rows 读
LEARNING_DB = PROJECT / "xiaoqi_learning.sqlite3"

WINDOW = 12  # 每次整理多少条
CONTEXT = 2  # 带上前面几条当上下文
QUIET_SECONDS = 20 * 60  # 聊天停下多久就把不满一窗的整理掉
MIN_QUIET_BATCH = 4

# 开关：键、名字、说明。面板按这个顺序展示
SWITCHES = [
    ("enabled", "记忆总开关", "关掉后她不写也不读长期记忆，人设和聊天照常"),
    ("write_enabled", "整理聊天", "把聊天整理成经历和事实"),
    ("inject_private", "私聊里想起", "私聊回复时带上相关记忆"),
    ("inject_group", "群里想起", "群聊回复时带上相关记忆"),
    ("notes_enabled", "收进笔记", "自学的资料进长期记忆，刷到的帖子记一天"),
    ("correction_enabled", "被纠正就改", "有人说她记错了，就给刚想起的记忆降权"),
    ("daily_facts_enabled", "每日提炼事实", "每天把前一天的经历再过一遍，补漏掉的事实"),
    ("reflection_enabled", "写日记", "每天给有料的聊天写一篇短日记"),
    ("lesson_enabled", "提炼道理", "从学到、看到的东西里提炼能照着做的道理"),
    ("profile_enabled", "人物印象", "每周按群给常聊的人写一两句印象，点到这个人时带上"),
    ("skill_enabled", "学做法", "有人教她步骤时记成做法"),
    ("weekly_enabled", "写周记", "每周回顾道理用上了没有"),
]
DEFAULTS: dict[str, Any] = {key: True for key, _, _ in SWITCHES}
DEFAULTS.update(
    {
        "private_recall_k": 2,
        "group_recall_k": 1,
        "private_min_score": 0.4,
        "group_min_score": 0.55,
        "recency_half_life_days": 14.0,
        "fact_max": 3000,
        "lesson_max": 500,
    }
)

CORRECT_RE = re.compile(
    r"记错|记混|记岔|记串|不是这样|不是这回事|没有这回事|不对不对|搞错了|弄错了|瞎说|乱说|胡说|别乱记|别瞎记"
)
WORK_RE = re.compile(
    r"以后都|以后(?:就|你)?(?:按|照)|下次(?:也|就)?(?:这样|这么)|就这么办|从今天起|从现在起"
)
SKILL_RE = re.compile(
    r"(?:步骤|流程|做法|方法)(?:是|如下|[:：])|第一步|记住这个做法|以后都这么|按这个步骤|照这个来"
)
# 她发出的作品记录（[我唱了…]）和程序模板回复（点歌回执、新闻速览、管理指令确认）：不参与提炼
TEMPLATE_RE = re.compile(r"^\s*(?:\[|【|收到《|收到！这就唱|曲库里还没有|新闻速览|画好啦)")
# 带这些词的事实说的是眼下：模型没给有效期就按 3 天算
RELATIVE_RE = re.compile(r"明天|今晚|今天|刚才|现在|这周")
RELATIVE_TTL_DAYS = 3
# 学习笔记里否定某件事存在或还在进行的结论，联网总结常搞错年份，不收
NEGATIVE_RE = re.compile(
    r"不存在|查不到|搜不到|还没举行|尚未举行|已解散|已停服|没有(?:叫|名为|这(?:个|支|款|种|位|项)|任何|相关)"
)
# 每日维护在静默时段（她 01:30 睡）之后跑；群里 00:00 还热闹，60 秒超时的提炼别占着
MAINTENANCE_AFTER = (1, 30)
PROFILE_DAYS = 7
# 问的是说话人自己（「你觉得我怎么样」「我是谁」）：带他的印象
ABOUT_ME_RE = re.compile(
    r"你(?:觉得|认为|眼里|眼中)的?我|我是(?:谁|什么样|个什么)|我(?:这人|这个人)|(?:记得|认识|了解)我|说说我|评价(?:一下)?我"
)

_LOCK = threading.RLock()
_STORE: Store | None = None
_ENGINE: Engine | None = None
_GOV: Governance | None = None
_SETTINGS: dict[str, Any] = dict(DEFAULTS)
_SETTINGS_STAMP = None
_WAKE = threading.Event()
_WORKER: threading.Thread | None = None
_LAST_INJECTED: dict[str, tuple[float, list[int]]] = {}
# 每个聊天最近带进提示词的记忆 {chat: {memory_id: 时间}}；冷却期内不再重复想起同一条
_INJECTED: dict[str, dict[int, float]] = {}
# 印象也守冷却：{(chat, 人名): 时间}
_PROFILE_SHOWN: dict[tuple[str, str], float] = {}
INJECT_COOLDOWN = 30 * 60


# ---------------------------------------------------------------- 配置
def load_settings() -> dict[str, Any]:
    """settings.json 改了就重读；面板改开关后机器人下一条消息就生效。"""
    global _SETTINGS_STAMP
    try:
        stamp = SETTINGS_FILE.stat().st_mtime_ns
    except OSError:
        return _SETTINGS
    if stamp != _SETTINGS_STAMP:
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8-sig"))
        except ValueError:
            return _SETTINGS
        _SETTINGS.clear()
        _SETTINGS.update({**DEFAULTS, **data})
        _SETTINGS_STAMP = stamp
    return _SETTINGS


def save_settings(changes: dict[str, Any]) -> dict[str, Any]:
    data = {**load_settings(), **changes}
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return load_settings()


def on(key: str) -> bool:
    s = load_settings()
    return bool(s.get("enabled", True)) and bool(s.get(key, True))


def is_enabled() -> bool:
    return bool(load_settings().get("enabled", True))


def init(data_dir: Path | None = None, db_file: Path | None = None) -> None:
    global _STORE, _ENGINE, _GOV
    with _LOCK:
        load_settings()
        _STORE = Store(db_file or (Path(data_dir) / "brain.db" if data_dir else DB_FILE))
        _ENGINE = Engine(_STORE, _SETTINGS)
        _GOV = Governance(_STORE, _SETTINGS)
        models.USAGE_HOOK = lambda key, n: _STORE.bump(key, n)


def _ready() -> tuple[Store, Engine, Governance]:
    # 主线程、媒体线程、后台整理线程都可能第一个来：加锁，免得各开一条连接
    with _LOCK:
        if _STORE is None:
            init()
    return _STORE, _ENGINE, _GOV


def visibility_for(chat: str) -> str:
    return "group" if str(chat).endswith("@chatroom") else "private"


# ---------------------------------------------------------------- 读聊天原文
def _query(db: Path, sql: str, args=()) -> list[sqlite3.Row]:
    """只读别的模块的库（学习笔记、刷到的帖子）；库还不存在就当没有。"""
    try:
        con = sqlite3.connect(f"file:{Path(db).as_posix()}?mode=ro", uri=True, timeout=15)
    except sqlite3.Error:
        return []
    con.row_factory = sqlite3.Row
    try:
        return con.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()


def _turn_rows(sql: str, args=()) -> list[sqlite3.Row]:
    import xiaoqi_memory as memory

    with memory.connect() as c:
        c.row_factory = sqlite3.Row
        return c.execute(sql, args).fetchall()


def _turns(chat: str, after_id: int, limit: int = 400) -> list[sqlite3.Row]:
    return _turn_rows(
        "SELECT id,role,body,stamp,sender FROM turns WHERE chat=? AND id>? ORDER BY id LIMIT ?",
        (chat, after_id, limit),
    )


def _before(chat: str, turn_id: int, n: int) -> list[sqlite3.Row]:
    rows = _turn_rows(
        "SELECT id,role,body,stamp,sender FROM turns WHERE chat=? AND id<=? ORDER BY id DESC LIMIT ?",
        (chat, turn_id, n),
    )
    return list(reversed(rows))


def _chats_with_new_turns() -> list[str]:
    """游标之后还有聊天的会话；每 2 分钟一轮，不用每个会话都去翻一遍 turns。"""
    store, _, _ = _ready()
    cursors = store.cursors()
    return [
        chat
        for chat, last in _turn_rows("SELECT chat, MAX(id) FROM turns GROUP BY chat")
        if last > cursors.get(chat, 0)
    ]


def _owner() -> str:
    try:
        import xiaoqi_memory as memory

        return memory.OWNER_ID
    except Exception:  # noqa: BLE001
        return ""


def _name(chat: str, sender: str, role: str) -> str:
    """说话人的称呼；认不出返回空串（不退回「群友」，免得几个人混成一个）。"""
    if role == "assistant":
        return "我"
    if sender and sender == _owner():
        return "琴酒"
    if not sender:
        return ""
    try:
        import xiaoqi_social_graph as social_graph
        import xiaoqi_wechat_db as wechat_db

        name = social_graph.get_member_name(chat, sender, db=wechat_db.current())
    except Exception:  # noqa: BLE001 - 取不到名字就当认不出
        name = ""
    if not name or name == sender or str(name).startswith("wxid_"):
        return ""
    return str(name)


def _self_names() -> set[str]:
    import xiaoqi_identity as identity

    return {*identity.ALIASES, "我", "小肥鱼"}


def _clean(body: str) -> str:
    import xiaoqi_memory as memory

    text = memory._newest(body)
    text = re.sub(r"^(?:wxid_[A-Za-z0-9_\-]+|[A-Za-z0-9_\-]{5,})[:：]\s*", "", text)
    text = re.sub(r"\[\[[^\]]+\]\]", "", text)
    return re.sub(r"\s+", " ", text).strip()[:300]


def _stamp(value: str) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return time.time()


def _day_range(now: float, back: int) -> tuple[str, float, float]:
    t = time.localtime(now - back * 86400)
    start = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    return time.strftime("%Y-%m-%d", t), start, start + 86400


# ---------------------------------------------------------------- 整理聊天
ENTITY_TYPES = ("person", "place", "thing")
# 泛称不是人：进了图谱会把不相干的记忆串成一团
GENERIC_NAMES = {
    "群友",
    "大家",
    "对方",
    "我",
    "你",
    "他",
    "她",
    "老板",
    "机器人",
    "群",
    "微信",
    "朋友",
    "燎原火",  # 小火、黑火、沐共用的群名片，不是一个人
}


def _entity_name(name) -> str:
    name = re.sub(r"\s+", "", str(name or ""))
    if not name or len(name) > 12 or name in GENERIC_NAMES or name.startswith("wxid_"):
        return ""
    return name


def _entities(items) -> list[tuple[str, str]]:
    out = []
    for e in items or []:
        if not isinstance(e, dict):
            continue
        name, etype = _entity_name(e.get("name")), str(e.get("type") or "")
        if name and etype in ENTITY_TYPES:
            out.append((name, etype))
    return out[:6]


def _mentioned(name: str, corpus: str) -> bool:
    """这个名字（或它的别名）在这段文字里出现过。"""
    table = aliases(_SETTINGS)
    return name in corpus or any(a in corpus for a, c in table.items() if c == name and len(a) > 1)


def _ttl_days(fact: dict, text: str) -> int:
    try:
        days = max(0, min(30, int(float(fact.get("ttl_days") or 0))))
    except (TypeError, ValueError):
        days = 0
    return days or (RELATIVE_TTL_DAYS if RELATIVE_RE.search(text) else 0)


def _write_facts(
    chat: str,
    facts,
    when: float,
    *,
    corpus: str,
    speakers: dict[str, str] | None = None,
    source_tag: str = "",
) -> int:
    """写提炼出的事实。corpus 是提炼用的原文；speakers 是 {称呼: wxid}（不含她自己和认不出的人），
    给了就要求 said_by 是其中一人。about 是她自己、或主语就是她的，一律不写（钉住的走 remember，不经过这里）。"""
    import xiaoqi_social_graph as social_graph

    _, engine, _ = _ready()
    me = _self_names()
    written = 0
    for fact in (facts or [])[:5]:
        if not isinstance(fact, dict):
            continue
        text = str(fact.get("text") or "").strip()
        if len(text) < 5 or float(fact.get("importance") or 0) < 0.45:
            continue
        raw_about = re.sub(r"\s+", "", str(fact.get("about") or ""))
        about = canon(raw_about, _SETTINGS) if raw_about else ""
        if raw_about in me or about in me or text.startswith(tuple(me)):
            continue
        sender = ""
        if speakers is not None:
            said_by = canon(re.sub(r"\s+", "", str(fact.get("said_by") or "")), _SETTINGS)
            if said_by not in speakers:
                continue
            sender = speakers[said_by]
        if about and about not in (speakers or {}) and not _mentioned(about, corpus):
            continue
        about = _entity_name(about)
        person = about in (speakers or {}) or bool(social_graph.who_is(about))
        days = _ttl_days(fact, text)
        meta = {"from": source_tag} if source_tag else {}
        if days:
            meta["expires_at"] = when + days * 86400
        engine.remember(
            text,
            "fact",
            importance=float(fact.get("importance") or 0.6),
            source=chat,
            sender=sender,
            visibility=visibility_for(chat),
            entities=[(about, "person" if person else "thing")] if about else [],
            meta=meta or None,
            now=when,
        )
        written += 1
    return written


def _write(
    chat: str, data: dict[str, Any], when: float, corpus: str, speakers: dict[str, str]
) -> int:
    _, engine, _ = _ready()
    entities = _entities(data.get("entities"))
    named = {name for name, _ in entities}
    rels = [
        (_entity_name(r.get("src")), _entity_name(r.get("dst")), str(r.get("relation") or ""))
        for r in data.get("relations") or []
        if isinstance(r, dict)
    ]
    rels = [r for r in rels if r[0] in named and r[1] in named]
    written = 0
    episode = str(data.get("episode") or "").strip()
    if len(episode) >= 8:
        importance = float(data.get("importance") or 0.4)
        valence = float(data.get("valence") or 0.0)
        engine.remember(
            episode,
            "episode",
            importance=importance,
            valence=valence,
            source=chat,
            visibility=visibility_for(chat),
            entities=entities,
            relations=rels,
            now=when,
        )
        written += 1
        try:
            import xiaoqi_heart as heart

            # 补整理积压的旧窗口（重启后、重建记忆时）不推她现在的心情；平平常常的经历也不推
            if time.time() - when < 6 * 3600 and abs(valence) >= MOOD_VALENCE:
                heart.on_episode(chat, valence, importance, text=episode)
        except Exception as exc:  # noqa: BLE001
            print("心情经历回调跳过", type(exc).__name__, str(exc)[:120], flush=True)
    return written + _write_facts(chat, data.get("facts"), when, corpus=corpus, speakers=speakers)


def _conversation(chat: str, rows, context=()) -> tuple[str, dict[str, str]]:
    """整理成「[时间] 谁：话」，返回 (正文, {称呼: wxid})。

    她自己记作「我」，不进称呼表；她的作品记录和程序模板回复不进正文。
    群里认不出名字的人按人记成「某人1」「某人2」（不进称呼表）；私聊里认不出就是「对方」。
    """
    group = str(chat).endswith("@chatroom")
    lines, speakers, unknown = [], {}, {}
    for r in list(context) + list(rows):
        text = _clean(r["body"])
        if not text:
            continue
        if r["role"] == "assistant":
            if TEMPLATE_RE.match(text):
                continue
            who = "我"
        else:
            sender = str(r["sender"] or "")
            who = _name(chat, sender, "user")
            if who:
                speakers[canon(who, _SETTINGS)] = sender
            elif group:
                who = unknown.setdefault(sender, f"某人{len(unknown) + 1}")
            else:
                who = "对方"
                speakers[who] = sender or chat
        lines.append(f"[{str(r['stamp'])[5:16]}] {who}：{text}")
    return "\n".join(lines), speakers


def digest(chat: str, *, force: bool = False, now: float | None = None) -> int:
    """把这个会话游标之后的聊天整理成记忆，返回写入条数。"""
    store, _, _ = _ready()
    now = now or time.time()
    total = 0
    while True:
        cursor = store.cursor(chat)
        rows = _turns(chat, cursor, limit=WINDOW)
        if not rows:
            break
        quiet = now - _stamp(rows[-1]["stamp"]) >= QUIET_SECONDS
        if len(rows) < WINDOW and not force and not (quiet and len(rows) >= MIN_QUIET_BATCH):
            break
        if len(rows) < 3:
            store.set_cursor(chat, rows[-1]["id"])
            break
        text, speakers = _conversation(chat, rows, _before(chat, cursor, CONTEXT) if cursor else [])
        scene = "微信群聊" if str(chat).endswith("@chatroom") else "和对方的一对一私聊"
        data = models.summarize_window(text, scene) if text else {}
        if data is None:
            store.set_kv("fail:" + chat, str(now))
            break
        total += _write(chat, data, _stamp(rows[-1]["stamp"]), text, speakers)
        store.set_cursor(chat, rows[-1]["id"])
        store.bump("整理窗口", now=now)
    return total


# ---------------------------------------------------------------- 输入：笔记
def import_notes(now: float | None = None) -> int:
    """自学的资料进长期记忆：私聊里查的只记在那个私聊名下，其余公开。"""
    store, engine, _ = _ready()
    now = now or time.time()
    added = 0
    last = int(store.get_kv("notes:knowledge", "0") or 0)
    rows = _query(
        LEARNING_DB,
        "SELECT id,topic,summary,sources,learned FROM knowledge WHERE id>? ORDER BY id LIMIT 40",
        (last,),
    )
    for i in range(0, len(rows), 8):
        batch = rows[i : i + 8]
        gists = models.note_gists(
            time.strftime("%Y-%m-%d", time.localtime(now)),
            [(r["topic"], str(r["summary"])) for r in batch],
        )
        if gists is None:
            break
        for j, r in enumerate(batch):
            gist = gists.get(j)
            # 提示词里已经要求否定式结论 keep=false，模型照样会漏：代码再挡一道
            if not gist or NEGATIVE_RE.search(gist):
                continue
            chat = str(json.loads(r["sources"] or "{}").get("chat") or "")
            private = bool(chat) and visibility_for(chat) == "private"
            engine.remember(
                f"查资料学了「{r['topic'][:30]}」：{gist}",
                "episode",
                importance=0.4,
                source=chat if private else "study",
                visibility="private" if private else "public",
                meta={"from": "knowledge", "id": r["id"]},
                now=float(r["learned"]),
            )
            added += 1
        store.set_kv("notes:knowledge", str(batch[-1]["id"]))
    return added


# ---------------------------------------------------------------- 反馈：被纠正
def _correction(chat: str, text: str, sender: str, now: float) -> bool:
    last = _LAST_INJECTED.get(chat)
    if not last or now - last[0] > 900 or not CORRECT_RE.search(text):
        return False
    store, engine, _ = _ready()
    recalled = [m for m in (store.get(i) for i in last[1]) if m]
    for m in recalled:
        store.update(m["id"], importance=round(float(m["importance"]) * 0.85, 4))
    if recalled:
        engine.remember(
            f"{_name(chat, sender, 'user') or '有人'}说我记错了：「{text[:60]}」，我当时想起的是「{recalled[0]['text'][:40]}」",
            "reflection",
            importance=0.6,
            source=chat,
            visibility=visibility_for(chat),
            meta={"corrected": [m["id"] for m in recalled]},
            now=now,
        )
        store.bump("被纠正", now=now)
    _LAST_INJECTED.pop(chat, None)
    return bool(recalled)


def _learn_skill(chat: str, now: float) -> int:
    store, engine, _ = _ready()
    rows = _turn_rows(
        "SELECT id,role,body,stamp,sender FROM turns WHERE chat=? ORDER BY id DESC LIMIT 12",
        (chat,),
    )
    data = models.skill(_conversation(chat, list(reversed(rows))))
    store.x("DELETE FROM kv WHERE key=?", ("skill:" + chat,), quiet=True)
    if not data:
        return 0
    steps = "；".join(f"{i}. {s}" for i, s in enumerate(data["steps"][:8], 1))
    when = f"（{data['when']}）" if data.get("when") else ""
    engine.remember(
        f"{data['name']}{when}：{steps}",
        "skill",
        importance=0.7,
        source=chat,
        visibility=visibility_for(chat),
        now=now,
    )
    store.bump("学会做法", now=now)
    return 1


# ---------------------------------------------------------------- 每天一次
def _episodes(start: float, end: float) -> dict[str, list[dict]]:
    store, _, _ = _ready()
    out: dict[str, list[dict]] = {}
    for r in store.q(
        "SELECT * FROM memories WHERE status='active' AND kind='episode' AND created_at>=? AND created_at<? "
        "AND source NOT IN ('study','self') ORDER BY created_at",
        (start, end),
    ):
        out.setdefault(r["source"], []).append(store.row(r))
    return out


def _daily_facts(day: str, by_source: dict[str, list[dict]]) -> int:
    store, _, _ = _ready()
    n = 0
    for src, eps in by_source.items():
        if len(eps) < 2 or store.get_kv(f"facts:{src}:{day}"):
            continue
        known = [
            r["text"]
            for r in store.q(
                "SELECT text FROM memories WHERE status='active' AND kind='fact' AND source=? "
                "ORDER BY created_at DESC LIMIT 40",
                (src,),
            )
        ]
        items = [e["text"] for e in eps]
        facts = models.daily_facts(day, items, known)
        n += _write_facts(
            src, facts, eps[-1]["created_at"], corpus="\n".join(items), source_tag="daily"
        )
        store.set_kv(f"facts:{src}:{day}", "1")
    return n


def _diaries(day: str, by_source: dict[str, list[dict]]) -> int:
    store, engine, _ = _ready()
    n = 0
    for src, eps in by_source.items():
        if len(eps) < 3 or store.get_kv(f"diary:{src}:{day}"):
            continue
        text = models.diary(day, [e["text"] for e in eps])
        store.set_kv(f"diary:{src}:{day}", "1")
        if len(text) >= 10:
            engine.remember(
                text,
                "reflection",
                importance=0.6,
                source=src,
                visibility=visibility_for(src),
                meta={"date": day},
                now=eps[-1]["created_at"],
            )
            n += 1
    return n


def _lessons(day: str, now: float) -> int:
    store, engine, _ = _ready()
    if store.get_kv("lessons:" + day):
        return 0
    store.set_kv("lessons:" + day, "1")
    notes = [
        r["text"]
        for r in store.q(
            "SELECT text FROM memories WHERE status='active' AND source='study' AND created_at>=? "
            "ORDER BY created_at DESC LIMIT 20",
            (now - 3 * 86400,),
        )
    ]
    if len(notes) < 2:
        return 0
    n = 0
    for item in models.lessons(notes):
        engine.remember(
            str(item["text"])[:80],
            "lesson",
            importance=float(item.get("importance") or 0.6),
            source="self",
            visibility="public",
            now=now,
        )
        n += 1
    return n


def _profiles(now: float) -> int:
    """每周按群写印象：每个群只用这个群里的记忆写一份，另用公开记忆写一份 "public" 给私聊用。
    这样 G1 的事不会经由印象带到 G2，私聊里的事也不会漏进群。"""
    store, _, _ = _ready()
    me = _self_names()
    n = 0
    for e in store.q(
        "SELECT id,name FROM entities WHERE type='person' ORDER BY mention_count DESC LIMIT 12"
    ):
        if e["name"] in me or e["name"] in GENERIC_NAMES:
            continue
        rows = store.q(
            "SELECT m.text, CASE WHEN m.visibility='public' THEN 'public' ELSE m.source END AS scope "
            "FROM memory_entities me JOIN memories m ON m.id=me.memory_id "
            "WHERE me.entity_id=? AND m.status='active' AND m.visibility IN ('group','public') "
            "ORDER BY m.kind='fact' DESC, m.importance DESC",
            (e["id"],),
        )
        by_scope: dict[str, list[str]] = {}
        for r in rows:
            by_scope.setdefault(r["scope"], []).append(r["text"])
        for scope, items in by_scope.items():
            key = f"profile:{e['id']}:{scope}"
            if len(items) < 3 or now - float(store.get_kv(key, "0") or 0) < PROFILE_DAYS * 86400:
                continue
            store.set_kv(key, str(now))
            text = models.profile(e["name"], items[:15])
            if text:
                store.x(
                    "INSERT INTO profiles(entity_id,scope,text,updated) VALUES(?,?,?,?) "
                    "ON CONFLICT(entity_id,scope) DO UPDATE SET text=excluded.text,updated=excluded.updated",
                    (e["id"], scope, text, now),
                )
                n += 1
    return n


def _weekly(now: float) -> int:
    store, engine, _ = _ready()
    if now - float(store.get_kv("last_weekly", "0") or 0) < 7 * 86400:
        return 0
    store.set_kv("last_weekly", str(now))
    lessons = [
        r["text"]
        for r in store.q(
            "SELECT text FROM memories WHERE status='active' AND kind='lesson' ORDER BY created_at DESC LIMIT 10"
        )
    ]
    if not lessons:
        return 0
    n = 0
    for src, eps in _episodes(now - 7 * 86400, now).items():
        if len(eps) < 5:
            continue
        text = models.weekly(lessons, [e["text"] for e in eps[-20:]])
        if len(text) >= 10:
            engine.remember(
                text,
                "reflection",
                importance=0.65,
                source=src,
                visibility=visibility_for(src),
                meta={"weekly": True},
                now=now,
            )
            n += 1
    return n


def _daily(now: float, force: bool = False) -> dict[str, int]:
    store, _, gov = _ready()
    t = time.localtime(now)
    day = time.strftime("%Y-%m-%d", t)
    if not force and (
        store.get_kv("last_maintenance") == day or (t.tm_hour, t.tm_min) < MAINTENANCE_AFTER
    ):
        return {}
    store.set_kv("last_maintenance", day)
    done: dict[str, int] = {}
    gov.decay(now=now)
    done["归档"] = gov.archive(now=now)
    done["到期"] = gov.expire(now=now)
    done["清理"] = gov.purge(now=now)
    done["合并"] = gov.merge_similar(now=now)
    done["合并人物"] = gov.merge_entities()
    done["清理图谱"] = gov.prune_entities(GENERIC_NAMES)
    done["矛盾"] = gov.detect_conflicts(now=now)
    gov.trim_kind("fact", int(_SETTINGS.get("fact_max", 3000)), now=now)
    gov.trim_kind("lesson", int(_SETTINGS.get("lesson_max", 500)), now=now)
    yday, start, end = _day_range(now, 1)
    by_source = _episodes(start, end)
    for key, label, task in (
        ("daily_facts_enabled", "提炼事实", lambda: _daily_facts(yday, by_source)),
        ("reflection_enabled", "日记", lambda: _diaries(yday, by_source)),
        ("lesson_enabled", "道理", lambda: _lessons(day, now)),
        ("profile_enabled", "人物印象", lambda: _profiles(now)),
        ("weekly_enabled", "周记", lambda: _weekly(now)),
    ):
        if on(key):
            try:
                done[label] = task()
            except Exception as exc:  # noqa: BLE001 - 一项失败不影响其它项
                print("记忆每日任务跳过", label, type(exc).__name__, str(exc)[:100], flush=True)
    return done


def fill_vectors(limit: int = 20) -> int:
    """给没有向量的在用记忆补上（写入时向量接口正歇着的那些）。返回补了几条。"""
    store, _, _ = _ready()
    rows = store.q(
        "SELECT id,text FROM memories WHERE status='active' "
        "AND id NOT IN (SELECT memory_id FROM vectors) ORDER BY id LIMIT ?",
        (limit,),
    )
    vecs = models.embed_batch([r["text"] for r in rows]) if rows else None
    if not vecs:
        return 0
    with store.tx():
        for r, vec in zip(rows, vecs):
            store.set_vector(r["id"], vec)
    store.bump("补向量", len(vecs))
    return len(vecs)


# ---------------------------------------------------------------- 后台线程
def tick(now: float | None = None) -> None:
    """后台每 2 分钟（或有新消息时）跑一轮。"""
    store, _, _ = _ready()
    now = now or time.time()
    fill_vectors()
    if on("write_enabled"):
        for chat in _chats_with_new_turns():
            failed = store.get_kv("fail:" + chat)
            if failed and now - float(failed) < 300:
                continue
            digest(chat, now=now)
    if on("skill_enabled"):
        for r in store.q("SELECT key FROM kv WHERE key LIKE 'skill:%'"):
            _learn_skill(r["key"][6:], now)
    if on("notes_enabled"):
        import_notes(now)
    store.x("DELETE FROM working WHERE expires_at<?", (now,), quiet=True)
    _daily(now)


def _loop() -> None:
    while True:
        _WAKE.wait(120)
        _WAKE.clear()
        if not is_enabled():
            continue
        try:
            tick()
        except Exception as exc:  # noqa: BLE001 - 后台整理出错不影响聊天
            print("记忆整理跳过", type(exc).__name__, str(exc)[:120], flush=True)


def _start_worker() -> None:
    global _WORKER
    with _LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(target=_loop, name="brain-digest", daemon=True)
            _WORKER.start()


# ---------------------------------------------------------------- 对外接口
def ingest_message(chat: str, role: str, text: str, sender: str = "") -> None:
    """原文刚写进 turns 表（turns.event_key 去重，同一条只会进来一次）；
    这里处理纠正、约定、教做法，然后叫醒后台整理。"""
    text = str(text or "").strip()
    if not is_enabled() or not text:
        return
    now = time.time()
    store, _, _ = _ready()
    if role == "user":
        if on("correction_enabled"):
            _correction(chat, text, sender, now)
        if WORK_RE.search(text):
            store.add_working(
                chat, f"{_name(chat, sender, 'user') or '有人'}说：{text[:100]}", hours=24, now=now
            )
        if on("skill_enabled") and SKILL_RE.search(text):
            store.set_kv("skill:" + chat, str(now))
    if on("write_enabled") or on("notes_enabled"):
        _start_worker()
        _WAKE.set()


def _mood() -> float:
    """她此刻的愉悦度（相对基线），检索时轻推同色调的记忆。"""
    try:
        import xiaoqi_heart as heart

        return heart.valence()
    except Exception:  # noqa: BLE001
        return 0.0


def _people_in(query: str, speaker: str) -> list[str]:
    """这句话点到的人（正名）；问的是说话人自己时也算上他。"""
    store, _, _ = _ready()
    table = aliases(_SETTINGS)
    names = [n for n in store.entity_names() if len(n) > 1 and n in query]
    names += [canon(a, _SETTINGS) for a in table if len(a) > 1 and a in query]
    if speaker and ABOUT_ME_RE.search(query):
        names.append(canon(speaker, _SETTINGS))
    me = _self_names()
    return [n for n in dict.fromkeys(names) if n not in me and n not in GENERIC_NAMES]


def _profile_notes(chat: str, query: str, speaker: str, now: float) -> list[str]:
    """点到谁、或问的是说话人自己，才带这个人的印象：群里用这个群的那份，私聊只用 public 那份。"""
    if not on("profile_enabled"):
        return []
    people = [
        n
        for n in _people_in(query, speaker)
        if now - _PROFILE_SHOWN.get((chat, n), 0) >= INJECT_COOLDOWN
    ]
    if not people:
        return []
    store, _, _ = _ready()
    scope = chat if chat.endswith("@chatroom") else "public"
    rows = store.q(
        "SELECT e.name, p.text FROM profiles p JOIN entities e ON e.id=p.entity_id "
        f"WHERE p.scope=? AND e.name IN ({','.join('?' * len(people))})",
        (scope, *people),
    )
    out = []
    for r in rows[:2]:
        out.append(f"你眼中的{r['name']}：{r['text']}")
        _PROFILE_SHOWN[(chat, r["name"])] = now
    return out


def _query_text(query: str) -> str:
    """叫她的名字不算话题：「大肥鱼」「@大肥鱼」会把半个库都匹配上。"""
    import xiaoqi_identity as identity

    text = re.sub(r"@\S+", " ", identity.strip_address(str(query or "")))
    for name in identity.ALIASES:
        text = text.replace(name, " ")
    return re.sub(r"\s+", " ", text).strip()


def get_memory_injection(
    chat: str, query: str, sender: str = "", *, since: float | None = None
) -> str:
    """回复时带的【你记得的事】，没有就是空串。

    since：【最近聊天】可见窗口最早一条的时间（unix 秒）。同一会话 created_at >= since 的记忆、
    约定，原文还在最近聊天里，不再想起（免得刚整理出的摘要又被当成记忆念一遍）。
    """
    chat = str(chat)
    group = chat.endswith("@chatroom")
    if not on("inject_group" if group else "inject_private"):
        return ""
    store, engine, _ = _ready()
    now = time.time()
    speaker = _name(chat, sender, "user") if sender else ""
    # 同一条记忆半小时内只在这个聊天里想起一次，免得一个梗被反复翻出来
    recent = {mid: t for mid, t in _INJECTED.get(chat, {}).items() if now - t < INJECT_COOLDOWN}
    echo = (
        {
            int(r[0])
            for r in store.q(
                "SELECT id FROM memories WHERE source=? AND created_at>=?", (chat, since)
            )
        }
        if since is not None
        else set()
    )
    memories = engine.recall(
        _query_text(query),
        chat,
        speaker_name=speaker,
        mood=_mood(),
        wide=not group and chat == _owner(),
        exclude=set(recent) | echo,
    )
    notes = [f"刚约定的：{t}" for t in store.working(chat, now, since=since)]
    notes += _profile_notes(chat, query, speaker, now)
    if memories:
        _LAST_INJECTED[chat] = (now, [m["id"] for m in memories])
        recent.update((m["id"], now) for m in memories)
        store.bump("想起记忆", len(memories), now=now)
    _INJECTED[chat] = recent
    return engine.block(memories, notes)


def _active_ids(source: str, texts) -> list[int]:
    store, _, _ = _ready()
    texts = [str(t) for t in texts if str(t or "").strip()]
    if not texts:
        return []
    rows = store.q(
        "SELECT id FROM memories WHERE source=? AND status='active' "
        f"AND text IN ({','.join('?' * len(texts))})",
        (source, *texts),
    )
    return [int(r[0]) for r in rows]


def remember(text: str, *, source: str = "", sender: str = "", replaces=()) -> int | None:
    """用户明确说"记住"的内容：直接写成钉住的事实；replaces 是被这条更正掉的旧说法。"""
    if not is_enabled() or not str(text or "").strip():
        return None
    _, engine, _ = _ready()
    return engine.remember(
        str(text),
        "fact",
        importance=0.85,
        source=str(source),
        sender=str(sender),
        visibility=visibility_for(source),
        pinned=True,
        replaces=_active_ids(str(source), replaces),
    )


def forget(source: str, texts=None) -> int:
    """删掉这个聊天里的指定记忆；texts 为 None 时删掉这个聊天的全部长期记忆。"""
    store, _, _ = _ready()
    source = str(source)
    if texts is None:
        ids = [int(r[0]) for r in store.q("SELECT id FROM memories WHERE source=?", (source,))]
    else:
        ids = _active_ids(source, texts)
    with store.tx():
        for mid in ids:
            store.delete(mid)
        if texts is None:
            # 整个聊天都忘：刚约定的、教的做法也一起清
            store.x("DELETE FROM working WHERE session=?", (source,))
            store.x("DELETE FROM kv WHERE key=?", ("skill:" + source,))
    _INJECTED.pop(source, None)
    _LAST_INJECTED.pop(source, None)
    return len(ids)


def facts_of(source: str, limit: int = 12) -> list[str]:
    """这个聊天里在用的长期事实，重要的在前；给「我的记忆」这类查询用。"""
    if not is_enabled():
        return []
    store, _, _ = _ready()
    rows = store.q(
        "SELECT text FROM memories WHERE source=? AND status='active' AND kind='fact' "
        "ORDER BY pinned DESC, importance DESC, id DESC LIMIT ?",
        (str(source), limit),
    )
    return [r[0] for r in rows]


def fact_count() -> int:
    if not is_enabled():
        return 0
    store, _, _ = _ready()
    return store.count(status="active", kind="fact")


__all__ = [
    "is_enabled",
    "ingest_message",
    "get_memory_injection",
    "remember",
    "forget",
    "facts_of",
    "fact_count",
    "digest",
    "tick",
    "fill_vectors",
    "text_sim",
]
