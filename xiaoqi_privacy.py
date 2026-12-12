# -*- coding: utf-8 -*-
"""每个人自己的开关：别记住我 / 恢复记忆 / 清除我的记忆、主动私聊许可，以及联系人最后出现时间。

情绪、关系在 xiaoqi_heart；聊天原文在 xiaoqi_memory 的 turns 表，事实在长期记忆（xiaoqi_brain）。
这里只存每个身份的记忆开关和主动私聊许可（profiles），群聊身份按（群ID，发送人ID）隔离。
数据还在 xiaoqi_emotion_data/（目录名是历史遗留，里面的库照旧用）。
"""

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path

import xiaoqi_identity as identity

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "xiaoqi_emotion_data"
DB = DATA / "emotion.sqlite3"
SETTINGS = DATA / "settings.json"
DEFAULT = {
    "private_memory_enabled": True,
    "group_memory_enabled": True,
    "private_proactive_enabled": True,
    "max_private_proactive_per_day": 3,
}
_LOCK = threading.RLock()
_INITIALIZED = False
_CONTROL = re.compile(
    r"^\s*(?:别记住我|忘记我|删除我的记忆|不记录我的聊天|恢复记忆|允许记忆|可以主动找我|不要主动找我|我的好感度|我的关系|我的记忆|清除我的记忆)\s*[。.!！]?\s*$"
)


def now():
    # 本地时间带时区：每天主动私聊次数在本地零点换天
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _local_day(stamp):
    try:
        return datetime.fromisoformat(str(stamp)).astimezone().date()
    except ValueError:
        return None


def setup():
    global _INITIALIZED
    if _INITIALIZED:
        return
    with _LOCK:
        if _INITIALIZED:
            return
        DATA.mkdir(parents=True, exist_ok=True)
        if not SETTINGS.exists():
            SETTINGS.write_text(json.dumps(DEFAULT, ensure_ascii=False, indent=2), encoding="utf-8")
        _conn = _db_raw()
        try:
            _conn.execute("PRAGMA journal_mode=WAL")
            _conn.executescript("""
            CREATE TABLE IF NOT EXISTS profiles (
              uid TEXT PRIMARY KEY, label TEXT NOT NULL DEFAULT '',
              first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
              opt_out INTEGER NOT NULL DEFAULT 0, scope TEXT NOT NULL DEFAULT 'private',
              proactive_opt_in INTEGER NOT NULL DEFAULT 0, last_proactive TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS audit (
              id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL,
              target TEXT NOT NULL DEFAULT '', created TEXT NOT NULL);
            """)
            _conn.commit()
        finally:
            _conn.close()
        _INITIALIZED = True


def _db_raw():
    c = sqlite3.connect(str(DB), timeout=15)
    c.execute("PRAGMA synchronous=NORMAL")
    return c


@contextmanager
def db():
    setup()
    c = _db_raw()
    try:
        yield c
        c.commit()
    except Exception:
        c.rollback()
        raise
    finally:
        c.close()


def config():
    setup()
    try:
        raw = json.loads(SETTINGS.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            return dict(DEFAULT)
        obj = {**DEFAULT, **{k: v for k, v in raw.items() if k in DEFAULT}}
        for k, v in DEFAULT.items():
            if type(obj[k]) is not type(v):
                obj[k] = v
        if not 0 <= obj["max_private_proactive_per_day"] <= 10:
            obj["max_private_proactive_per_day"] = DEFAULT["max_private_proactive_per_day"]
        return obj
    except (ValueError, OSError):
        return dict(DEFAULT)


def _identity(chat, sender, scope):
    chat = str(chat or "").strip()
    sender = str(sender or "").strip()
    if scope == "group":
        if not sender or sender == chat or sender in ("2", "system"):
            return None
        # 群聊记忆按（群ID，发送人ID）双重隔离，不把私聊秘密带入群。
        return chat + "::" + sender
    return chat or None


def _ensure(c, uid, scope, label=""):
    stamp = now()
    c.execute(
        "INSERT OR IGNORE INTO profiles(uid,label,first_seen,last_seen,scope) VALUES (?,?,?,?,?)",
        (uid, str(label or uid)[:80], stamp, stamp, scope),
    )


def memory_allowed(chat, sender=""):
    """这个人（群里按群+人）现在能不能被记：总开关开着、他自己没说过「别记住我」。"""
    group = str(chat).endswith("@chatroom")
    if not config()["group_memory_enabled" if group else "private_memory_enabled"]:
        return False
    uid = _identity(chat, sender, "group" if group else "private")
    if not uid:
        return not group or not sender
    with db() as c:
        row = c.execute("SELECT opt_out FROM profiles WHERE uid=?", (uid,)).fetchone()
    return not row or not row[0]


def seen(chat, speaker, kind="private", name=""):
    """有人冲她说话了：记下这个联系人和最后出现时间（主动私聊、群成员身份线索要用）。"""
    if kind not in ("private", "mention", "ambient"):
        return
    scope = "group" if str(chat).endswith("@chatroom") else "private"
    uid = _identity(chat, speaker, scope)
    if uid is None:
        return
    with _LOCK, db() as c:
        _ensure(c, uid, scope, name)
        c.execute(
            "UPDATE profiles SET last_seen=?,label=CASE WHEN ?<>'' THEN ? ELSE label END"
            " WHERE uid=? AND opt_out=0",
            (now(), str(name or "")[:80], str(name or "")[:80], uid),
        )


def contact_count():
    with db() as c:
        return c.execute("SELECT COUNT(*) FROM profiles").fetchone()[0]


def facts_text(source, head, empty):
    import xiaoqi_brain as brain

    facts = brain.facts_of(source)
    return head + "\n".join("· " + f for f in facts) if facts else empty


def profile_text(uid, wxid=""):
    """这个人的关系描述，加上他的记忆开关和主动私聊许可。"""
    from xiaoqi_heart import relation

    with db() as c:
        row = c.execute(
            "SELECT label,opt_out,proactive_opt_in FROM profiles WHERE uid=?", (uid,)
        ).fetchone()
    text = relation.describe(wxid or uid)
    if not row:
        return text
    return (
        f"{row[0] or '好友'}\n{text}\n记忆：{'已关闭' if row[1] else '正常'}\n"
        f"主动私聊：{'已同意' if row[2] else '未同意'}"
    )


def user_command(chat, speaker, text, kind="private"):
    """自己的数据可查询/删除。返回 None 表示不是指令。"""
    if kind not in ("private", "mention"):
        return None
    scope = "group" if str(chat).endswith("@chatroom") else "private"
    uid = _identity(chat, speaker, scope)
    if not uid:
        return None
    content = identity.strip_address(text)
    if not _CONTROL.fullmatch(content):
        return None
    if "我的好感度" in content or "我的关系" in content:
        return profile_text(uid, str(speaker or chat))
    if "我的记忆" in content and not any(w in content for w in ("清除", "删除")):
        if scope == "group":
            return "群里记下的事是大家共有的，私聊发「我的记忆」可以看我记住的你的事。"
        return facts_text(chat, "目前记住的：\n", "目前没有保存你的长期事实记忆。")
    with _LOCK, db() as c:
        _ensure(c, uid, scope)
        if "可以主动找我" in content:
            c.execute("UPDATE profiles SET proactive_opt_in=1 WHERE uid=?", (uid,))
            return "好呀！以后偶尔会主动找你聊聊，最多每天一次，不会在深夜打扰。发「不要主动找我」就能关闭。"
        if "不要主动找我" in content:
            c.execute("UPDATE profiles SET proactive_opt_in=0 WHERE uid=?", (uid,))
            return "收到，以后我等你来找我，不会主动私聊。"
        if "恢复记忆" in content or "允许记忆" in content:
            c.execute("UPDATE profiles SET opt_out=0 WHERE uid=?", (uid,))
            c.execute(
                "INSERT INTO audit(action,target,created) VALUES (?,?,?)", ("opt-in", uid, now())
            )
            return "好呀，之后只会记住与你聊天相关的必要信息。你随时可以说「别记住我」。"
        forget = "清除我的记忆" in content or "删除我的记忆" in content or "忘记我" in content
        if not forget and "别记住我" not in content and "不记录我的聊天" not in content:
            return None
        c.execute("UPDATE profiles SET opt_out=1,proactive_opt_in=0 WHERE uid=?", (uid,))
        c.execute(
            "INSERT INTO audit(action,target,created) VALUES (?,?,?)",
            ("forget-and-opt-out" if forget else "opt-out", uid, now()),
        )
    if not forget:
        return "收到，今后不再更新你的个人记忆。若也想删除已保存的内容，发送「清除我的记忆」。"
    # 开关已提交，再清聊天记录、长期记忆和关系笔记（不在这个库的事务里做）
    import xiaoqi_memory as memory
    from xiaoqi_heart import relation

    memory.clear(chat, speaker)
    relation.forget(str(speaker or chat), chat)
    if scope == "group":
        return "已清除你在本群的个人聊天原文和关系记录，之后也不会继续记。已经整理出的多人群聊摘要会保留。"
    return "已经清除我这里保存的个人记忆，并关闭后续记录；如果想恢复，可以发送「恢复记忆」。"


def _owner_default_opt_in(c):
    """琴酒默认同意主动私聊，只在第一次时替他打开一次；他说过「不要主动找我」就不再改回来。"""
    import xiaoqi_memory as memory

    owner = memory.OWNER_ID
    if (
        not owner
        or c.execute(
            "SELECT 1 FROM audit WHERE action='owner-default-opt-in' AND target=?", (owner,)
        ).fetchone()
    ):
        return
    done = c.execute(
        "UPDATE profiles SET proactive_opt_in=1 WHERE uid=? AND scope='private' AND opt_out=0",
        (owner,),
    ).rowcount
    if done:
        c.execute(
            "INSERT INTO audit(action,target,created) VALUES (?,?,?)",
            ("owner-default-opt-in", owner, now()),
        )


def proactive_candidates(available_chats):
    """同意过主动私聊、今天还没找过、上次主动找的已经回过的私聊好友。

    返回 [(uid, last_seen)]，last_seen 是带时区的 datetime。想不想找、先找谁由
    xiaoqi_heart.relation.miss 决定，什么时候真去找由 xiaoqi_proactive.private_gate 决定。
    琴酒默认同意；其他人要自己说「可以主动找我」。
    """
    conf = config()
    if not conf["private_proactive_enabled"]:
        return []
    today = date.today()
    with _LOCK, db() as c:
        _owner_default_opt_in(c)
        rows = c.execute(
            "SELECT uid,last_seen,last_proactive FROM profiles"
            " WHERE proactive_opt_in=1 AND scope='private' AND opt_out=0"
            " ORDER BY last_seen DESC LIMIT 300"
        ).fetchall()
        sent = [
            r[0] for r in c.execute("SELECT last_proactive FROM profiles WHERE last_proactive<>''")
        ]
    if sum(_local_day(x) == today for x in sent) >= conf["max_private_proactive_per_day"]:
        return []
    eligible = []
    for uid, last_seen, last_sent in rows:
        if uid not in available_chats:
            continue
        try:
            seen_at = datetime.fromisoformat(last_seen)
            sent_at = datetime.fromisoformat(last_sent) if last_sent else None
        except ValueError:
            continue
        if sent_at and (sent_at.astimezone().date() == today or sent_at > seen_at):
            continue  # 今天找过了，或者上次主动找的还没回，不追着发
        eligible.append((uid, seen_at))
    return eligible


def mark_proactive_queued(uid):
    with _LOCK, db() as c:
        c.execute(
            "UPDATE profiles SET last_proactive=? WHERE uid=? AND proactive_opt_in=1", (now(), uid)
        )
