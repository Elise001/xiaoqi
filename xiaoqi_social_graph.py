"""群友是谁、和她熟到什么程度。

- 名字：群名片 → 关系库里记下的昵称 → 微信库，查到的缓存，查不到的 10 分钟内不再翻。
- 人物别名（唯一来源）：_KNOWN_PROFILES 加上 private/aliases.json（wxid → [外号]，
  scripts/at_alias.py 维护）。@ 人解析、认出"在叫别人"、长期记忆的别名表都从 people() 取。
- 熟悉程度：由心的关系（xiaoqi_heart.relation）派生，这里只给四档名字和语气。
- @ 人频控：xiaoqi_social_graph.sqlite3 的 at_usage。
"""

from __future__ import annotations

import json
import re
import sqlite3
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# 熟人：wxid → 群里怎么叫他。默认留空；本机人物别名统一放到 private/aliases.json（scripts/at_alias.py 维护）
_KNOWN_PROFILES: dict[str, dict] = {}

ALIAS_FILE = ROOT / "private" / "aliases.json"


def people() -> dict[str, dict]:
    """认得的人：wxid → {"name": 主称呼, "names": 所有叫法}。写死的熟人加上外号文件里补的。"""
    out = {}
    for uid, prof in _KNOWN_PROFILES.items():
        names = [
            prof.get("name"),
            prof.get("alias"),
            prof.get("nick_name"),
            *prof.get("aliases", ()),
        ]
        out[uid] = {"name": prof["name"], "names": [x for x in names if x]}
    try:
        extra = json.loads(ALIAS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        extra = {}
    for uid, names in (extra if isinstance(extra, dict) else {}).items():
        if not isinstance(names, list):
            continue
        names = [str(x).strip() for x in names if str(x).strip()]
        if names:
            person = out.setdefault(str(uid), {"name": names[0], "names": []})
            person["names"] += [x for x in names if x not in person["names"]]
    return out


def name_notes(chat: str, db=None) -> list[str]:
    """这个群里容易认错的名字，每条一短句（给【当前相关人物】用）；私聊、读不到群名片时是空列表。

    - 几个人共用同一个群名片：「群名片「燎原火」是小火、黑火、沐三个人共用的…」
    - 熟人的群名片和大家叫的不一样，或者改过微信昵称：「群名片A就是张三（以前的微信昵称叫旧昵称，不是本名）」
    数据：群成员名片、_KNOWN_PROFILES、private/aliases.json（people()）。
    """
    chat = str(chat or "")
    if not chat.endswith("@chatroom"):
        return []
    cards = _group_cards(chat, db)
    known = people()
    by_card: dict[str, list[str]] = {}
    for uid, card in cards.items():
        by_card.setdefault(card, []).append(uid)
    notes = []
    for card, uids in by_card.items():
        if len(uids) < 2:
            continue
        names = [known[u]["name"] for u in uids if u in known]
        if len(names) < 2:
            continue
        others = len(uids) - len(names)
        who = "、".join(names) + (f"和另外{others}个人" if others else "")
        notes.append(
            f"群名片「{card}」是{who}共用的（{len(uids)}个人），聊天记录里看每行开头的称呼认人"
        )
    shared = {card for card, uids in by_card.items() if len(uids) > 1}
    for uid, card in cards.items():
        person = known.get(uid)
        if not person or card in shared:
            continue
        old = _KNOWN_PROFILES.get(uid, {}).get("old_nick")
        if card == person["name"] and not old:
            continue
        line = f"{card}就是{person['name']}" if card != person["name"] else person["name"]
        if old:
            line += f"（以前的微信昵称叫{old}，不是本名）"
        notes.append(line)
    return notes


def who_is(name: str) -> str:
    """叫法 → wxid；不认得返回空串。"""
    name = str(name or "").strip()
    return next((uid for uid, p in people().items() if name and name in p["names"]), "")


_NAME_CACHE: dict[str, str] = {}
# 查不到名字的人：(chat, wxid) → 时间。一段聊天里同一个人出现十几次，每次都去翻微信库太慢
_NAME_MISS: dict[tuple[str, str], float] = {}
NAME_MISS_TTL = 600.0
_GROUP_CARD_CACHE: dict[str, dict[str, str]] = {}
_GROUP_CARD_CACHE_TIME: dict[str, float] = {}


def _load_chatroom_cards(chatroom: str, db=None) -> dict[str, str]:
    conn = None
    if db is not None and hasattr(db, "_contact_conn"):
        try:
            conn = db._contact_conn()
        except Exception:
            conn = None
    if conn is None:
        temp_dir = Path(tempfile.gettempdir()) / "wechatauto_db"
        for p in temp_dir.glob("*/contact*contact*.db"):
            try:
                conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
                break
            except Exception:
                continue
    if not conn:
        return {}
    try:
        row = conn.execute(
            "SELECT ext_buffer FROM chat_room WHERE username=?", (chatroom,)
        ).fetchone()
        if not row or not row[0]:
            return {}
        buf = row[0]
        matches = re.finditer(b"(\x13|\x0d|\x0f|\x0c)([a-zA-Z0-9_\\-]+)\x12([\x00-\x7f])", buf)
        res = {}
        for m in matches:
            uid = m.group(2).decode("ascii")
            n_len = ord(m.group(3))
            start = m.end()
            name_bytes = buf[start : start + n_len]
            try:
                name = name_bytes.decode("utf-8").strip()
                if name:
                    res[uid] = name
            except Exception:
                pass
        return res
    finally:
        try:
            conn.close()
        except Exception:
            pass


def get_group_member_card(chatroom: str, sender: str, db=None) -> str:
    """Return in-group display name (群名片) for a member in a chatroom."""
    if not chatroom or not sender or not chatroom.endswith("@chatroom"):
        return ""
    return _group_cards(chatroom, db).get(sender, "")


def _group_cards(chatroom: str, db=None) -> dict[str, str]:
    """这个群所有人的群名片 {wxid: 名片}，缓存 60 秒。"""
    now_ts = time.time()
    if chatroom in _GROUP_CARD_CACHE and (now_ts - _GROUP_CARD_CACHE_TIME.get(chatroom, 0) < 60.0):
        return _GROUP_CARD_CACHE[chatroom]
    cards = _load_chatroom_cards(chatroom, db=db)
    _GROUP_CARD_CACHE[chatroom] = cards
    _GROUP_CARD_CACHE_TIME[chatroom] = now_ts
    return cards


def _get_owner_id() -> str:
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
        return str(cfg.get("owner_wxid") or "")
    except Exception:
        return ""


def _get_owner_name() -> str:
    try:
        cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8-sig"))
        return str(cfg.get("owner_name") or "").strip() or "琴酒"
    except Exception:
        return "琴酒"


def _wechat_db(db=None):
    """调用方给的微信库，没给就用机器人已经连上的那个；不在这里新开连接。"""
    import xiaoqi_wechat_db as wechat_db

    return db if db is not None else wechat_db.current()


def _usable(name, sender="") -> str:
    name = str(name or "").strip()
    return "" if not name or name == sender or name.startswith("wxid_") else name


def _profile_label(chat: str, sender: str) -> str:
    """关系库里记下的昵称：先看本群/本私聊的，再看别的群里的同一个人。"""
    import xiaoqi_privacy as privacy

    pattern = "%::" + re.sub(r"([\\%_])", r"\\\1", sender)
    try:
        with privacy.db() as c:
            rows = c.execute(
                "SELECT uid,label FROM profiles WHERE (uid=? OR uid=? OR uid LIKE ? ESCAPE '\\') "
                "AND label<>'' AND label<>uid ORDER BY (uid=?) DESC, last_seen DESC LIMIT 5",
                (sender, f"{chat}::{sender}", pattern, f"{chat}::{sender}"),
            ).fetchall()
    except sqlite3.Error:
        return ""
    return next((_usable(label, sender) for _, label in rows if _usable(label, sender)), "")


def _lookup_name(chat: str, sender: str, db=None) -> str:
    name = _profile_label(chat, sender)
    if name:
        return name
    db = _wechat_db(db)
    if db is None:
        return ""
    if chat.endswith("@chatroom"):
        try:
            for m in getattr(db, "get_group_members", lambda c: [])(chat) or []:
                if m.get("username") == sender:
                    name = _usable(m.get("remark") or m.get("nick_name"), sender)
                    if name:
                        return name
                    break
        except Exception:
            pass
    try:
        return _usable(getattr(db, "get_nickname", lambda s: "")(sender), sender)
    except Exception:
        return ""


def get_member_name(chat: str, sender: str, db=None) -> str:
    """群友/私聊对象的称呼；认不出返回空串。"""
    sender = str(sender or "").strip()
    if not sender:
        return ""
    owner = _get_owner_id()
    if owner and sender == owner:
        return _get_owner_name()
    if sender in _KNOWN_PROFILES:
        return _KNOWN_PROFILES[sender]["name"]
    chat = str(chat or "")
    # 群名片按群取：同一个人在不同群里名片不一样
    if chat.endswith("@chatroom"):
        card = get_group_member_card(chat, sender, db=db)
        if card:
            _NAME_CACHE[sender] = card
            return card
    if sender in _NAME_CACHE:
        return _NAME_CACHE[sender]
    if time.time() - _NAME_MISS.get((chat, sender), -NAME_MISS_TTL) < NAME_MISS_TTL:
        return ""
    name = _lookup_name(chat, sender, db)
    if name:
        _NAME_CACHE[sender] = name
    else:
        _NAME_MISS[(chat, sender)] = time.time()
    return name


def get_member_display_full(chat: str, sender: str, db=None) -> tuple[str, str]:
    """Return (friendly_name, nick_name) for a member in a group or private chat."""
    sender = str(sender or "").strip()
    if not sender:
        return ("", "")
    friendly = get_member_name(chat, sender, db=db) or "群友"
    nick = ""
    wdb = _wechat_db(db)
    if wdb is not None:
        try:
            nick = str(getattr(wdb, "get_nickname", lambda s: "")(sender) or "")
        except Exception:
            pass
    if not nick and sender in _KNOWN_PROFILES:
        nick = (
            _KNOWN_PROFILES[sender].get("nick_name") or _KNOWN_PROFILES[sender].get("alias") or ""
        )
    return friendly, nick or friendly


# ---------------------------------------------------------------------------
# @ 人频控的库
# ---------------------------------------------------------------------------

SOCIAL_DB_PATH = ROOT / "xiaoqi_social_graph.sqlite3"
_SCHEMA_VERSION = 2


@contextmanager
def get_social_db(db_path=None):
    """@ 人频控库的连接（WAL，短连接）；建表只在 PRAGMA user_version 落后时做一次。"""
    path = db_path or SOCIAL_DB_PATH
    conn = sqlite3.connect(str(path), timeout=15)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        if conn.execute("PRAGMA user_version").fetchone()[0] < _SCHEMA_VERSION:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS at_usage (chat TEXT NOT NULL, ts REAL NOT NULL)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS at_usage_chat_ts ON at_usage (chat, ts)")
            conn.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
            conn.commit()
        yield conn
    finally:
        conn.close()


def format_mention_hint(chat: str, at_list: list[str], my_wxid: str = "", db=None) -> str:
    """这句 @ 了谁：按 wxid 认出唯一的人，重名、改名都不会认错。"""
    names = [
        get_member_name(chat, uid, db=db) or "群友"
        for uid in (str(u).strip() for u in at_list or [])
        if uid and uid != my_wxid
    ]
    return f"（这句@了{'、'.join(names)}）" if names else ""


# ---------------------------------------------------------------------------
# 低频 GUI @人 频控
# ---------------------------------------------------------------------------

AT_HOURLY_LIMIT = 5
AT_MIN_INTERVAL = 60.0


def check_at_permission(chat: str, db_path=None) -> tuple[bool, str]:
    """检查当前会话是否允许触发官方 GUI @人。

    硬性频控安全规则（记录在社交图谱库里，重启不清零）：
    1. 单群每小时最多触发 5 次；
    2. 两次 @ 发送之间必须间隔至少 60 秒平滑冷却。
    """
    now = time.time()
    with get_social_db(db_path) as conn:
        stamps = [
            row[0]
            for row in conn.execute(
                "SELECT ts FROM at_usage WHERE chat=? AND ts>? ORDER BY ts",
                (str(chat or ""), now - 3600.0),
            )
        ]
    if stamps and now - stamps[-1] < AT_MIN_INTERVAL:
        return False, "cooldown"
    if len(stamps) >= AT_HOURLY_LIMIT:
        return False, "hourly_limit"
    return True, ""


def record_at_usage(chat: str, db_path=None):
    """记录一次已发生的官方 GUI @人时间戳。"""
    now = time.time()
    with get_social_db(db_path) as conn:
        conn.execute("DELETE FROM at_usage WHERE ts<=?", (now - 3600.0,))
        conn.execute("INSERT INTO at_usage (chat, ts) VALUES (?, ?)", (str(chat or ""), now))
        conn.commit()


def familiarity(chat: str, wxid: str) -> str:
    """ "owner" 琴酒、"banter" 老损友、"familiar" 熟人、"new" 还不熟。由心的关系派生。"""
    from xiaoqi_heart import relation

    wxid = str(wxid or "").strip()
    if wxid and wxid == _get_owner_id():
        return "owner"
    return relation.level(wxid) if wxid else "new"


_OWNER_WORDS = ("老大", "琴酒", "饲养员", "主心骨")


def get_group_social_context(chat: str, speaker: str, query: str = "", db=None) -> str:
    """这一轮点到的别人：引用、点名到的人；没人说话时是常互损的老朋友。
    说话的人自己和她什么关系由心的【你和他】说，这里不重复。"""
    from xiaoqi_heart import relation

    owner_id = _get_owner_id()
    chat = str(chat or "")
    speaker = str(speaker or "")
    query = str(query or "")
    talks_of_owner = speaker != owner_id and any(word in query for word in _OWNER_WORDS)
    if not chat.endswith("@chatroom"):
        if not talks_of_owner:
            return ""
        return (
            "\n【关系提示】说到了琴酒：你暗暗偏心他，可以小心维护，"
            "但先接住眼前的事，别把偏心说出口。\n"
        )

    members = relation.in_group(chat)
    focus = []
    if not speaker:
        # 自己起话头时，可以冲真常互损的老朋友去
        friends = sorted((r for r in members if r["level"] == "banter"), key=lambda r: -r["banter"])
        focus += [r["wxid"] for r in friends[:2]]
    if talks_of_owner:
        focus.append(owner_id)
    # 眼前这句（含引用）点到名字的熟人和本群见过的人
    focus += [uid for uid, p in people().items() if any(x in query for x in p["names"])]
    if query:
        focus += [r["wxid"] for r in members if len(r["name"]) >= 2 and r["name"] in query]
    focus = [uid for uid in dict.fromkeys(focus) if uid and uid != speaker][:3]
    lines = ["\n【当前相关人物】"]
    for uid in focus:
        name = get_member_name(chat, uid, db=db) or "群友"
        if str(name).startswith("wxid_") or name == uid:
            name = "群友"
        level = familiarity(chat, uid)
        if level == "owner":
            lines.append(f"- {name}：{relation.OWNER_TONE['group']}。")
        else:
            lines.append(f"- {name}：{relation.TONE[level]}。")
    if len(lines) == 1:
        return ""
    lines.append("只把这些当作语气参考；回复当前消息优先，不要朗读这段关系资料。")
    return "\n".join(lines) + "\n"
