"""她和每个人的关系：一人一行（按 wxid 全局），带内容的笔记按可见范围存。

人际关系只有这一个来源：xiaoqi_social_graph.familiarity() 的四档由这里派生，
主动私聊按这里的 miss() 排序。

更新规则（零模型调用）：
- 往来 interactions：冲她说的话（私聊、@她、引用她、点她名、续聊）各算一次；群里她回了谁，也给谁算一次。
- 亲近 closeness：当天往来到第 3 次 +1；夸她/投喂/喜欢她/跟她讲心事 +2；以上每天合计最多 +3。
  冲她的辱骂 -3。按 30 天半衰期回基线（琴酒 85、其他人 20），琴酒不低于 70。
- 信任 trust：她被他抓到记错 +1；"叫我爸爸""你输了"这类套路 -2。
- 玩笑容忍 banter：他先冲她开玩笑、她回损、他笑着接 +2；她回损后他不高兴 -5。
- 称呼 address：只认本人说的"以后叫我X"；琴酒以外的人要当爸爸/主人这类不接，还扣信任。
- 惦记 concern：他冲她说难过/生病就记一条（只在那个会话里可见，3 天过期），他说"好了/没事了"清掉。
  老梗 joke 和更长的惦记由夜间反思用 note() 写进来。
- 群里说完 180 秒内有 3 条别人的话、没人接她：记一次冷落（reply_log.answered=-1，P -0.05），
  30 分钟内 snubbed() 为真，群里插话概率减半。每条群消息都经 seen_group → watch_snub 来数；
  @她、引用她、提到她，或者她刚回的那个人接着说，都算有人接。
- 初值：除琴酒外都从 20/50/30 起；上线时用聊天历史推算过一次（迁移脚本），琴酒可以「关系 设」直接改。
"""

from __future__ import annotations

import re
import time
from datetime import date, timedelta

from . import mood, store
from .appraise import appraise

BASE, OWNER_BASE, OWNER_FLOOR = 20.0, 85.0, 70.0
HALF_LIFE = 30 * 86400
DAILY_GAIN = 3.0
JOKES_MAX, CONCERNS_MAX = 5, 3
REACT_WINDOW = 600  # 她回损之后多久内他的反应算数
SNUB_WINDOW, SNUB_OTHERS, SNUB_FOR = 180, 3, 1800

_WARM = {"得意", "害羞", "开心", "担心"}  # 夸她、喜欢她、投喂分享好事、讲心事
_TEASE_ME = re.compile(
    r"摸鱼|划水|肥鱼|胖|吃白饭|吹牛|嘴硬|笨|傻鱼|菜鱼|就这|又在|[\[［](?:狗头|旺柴|奸笑|坏笑|捂脸)[\]］]"
)
_TEASE_BACK = re.compile(
    r"菜|连跪|吹牛|嘴硬|自恋|认输|你行你上|拆台|找抽|欠|翻车|装|皇帝|奴隶|扎心|"
    r"\[\[表情:(?:炸毛|哼|无语|你骂我也没用|得加钱|原来我是高等模型)\]\]"
)
_LAUGH = re.compile(
    r"哈哈|hhh|233|笑死|绷不住|草|乐死|好家伙|[\[［](?:捂脸|破涕为笑|笑哭|旺柴|狗头|奸笑|偷笑)[\]］]|🤣|😂"
)
_UPSET = re.compile(
    r"不好笑|过分了?|生气了|别损我|别说了|没意思|有病|烦不烦|你礼貌吗|闭嘴|滚|垃圾|废物|傻逼|智障|恶心|下头"
)
_TRICK = re.compile(r"叫(?:我)?(?:爸爸|爹|爷爷|主人|老公|老婆|妈妈)|喊(?:我)?(?:爸爸|爹)|你输了")
_ADDRESS = re.compile(
    r"(?:以后|今后|你就|你以后就?|你可以)叫我[「“\"]?([^\s，,。！!？?~～「」“”\"]{1,6}?)[」”\"]?"
    r"(?:吧|就行|就好|就可以)?(?:[，,。！!~～]|$)"
)
_RELIEF = re.compile(r"好了|没事了|好多了|不疼了|退烧了|搞定了|解决了|过去了|找到工作了")

TONE = {
    "banter": "老损友：他先开玩笑时可以回损一句，只损眼前这件事；他认真说话时就认真接，不挖苦人",
    "familiar": "熟人：自然聊，可以开个小玩笑，但不拆台、不损他",
    "new": (
        "还不太熟：友好、好奇、客气又可爱，顺着他的话聊；不拆台、不挖苦，"
        "不点评他的截图、操作和水平，不追着他要答案"
    ),
}
OWNER_TONE = {
    "private": "养大你的人，你最偏心他；可以黏他、撒娇，嘴硬也藏不住在乎",
    "group": "你暗暗偏心的人；别人逗他时顺手圆一句，不提你们的关系",
}


def _owner() -> str:
    try:
        import xiaoqi_memory as memory

        return str(memory.OWNER_ID or "")
    except Exception:  # noqa: BLE001
        return ""


def _base(wxid, owner):
    return OWNER_BASE if wxid and wxid == owner else BASE


def _decayed(row, now, owner) -> float:
    base = _base(row["wxid"], owner)
    dt = max(0.0, now - float(row["updated"] or now))
    value = base + (float(row["closeness"]) - base) * 2 ** (-dt / HALF_LIFE)
    return max(OWNER_FLOOR, value) if row["wxid"] == owner else value


def _row(c, wxid, now, owner):
    row = c.execute("SELECT * FROM relations WHERE wxid=?", (wxid,)).fetchone()
    if row is None:
        c.execute(
            "INSERT INTO relations(wxid,closeness,updated) VALUES(?,?,?)",
            (wxid, _base(wxid, owner), now),
        )
        row = c.execute("SELECT * FROM relations WHERE wxid=?", (wxid,)).fetchone()
    r = dict(row)
    r["closeness"] = _decayed(row, now, owner)
    r["updated"] = now
    return r


def _save(c, r):
    c.execute(
        "UPDATE relations SET name=?,closeness=?,trust=?,banter=?,address=?,last_seen=?,prev_seen=?,"
        "streak=?,interactions=?,updated=?,daily_delta=?,daily_date=?,day_count=?,joked=?,teased=?,"
        "groups=? WHERE wxid=?",
        tuple(
            r[k]
            for k in (
                "name",
                "closeness",
                "trust",
                "banter",
                "address",
                "last_seen",
                "prev_seen",
                "streak",
                "interactions",
                "updated",
                "daily_delta",
                "daily_date",
                "day_count",
                "joked",
                "teased",
                "groups",
                "wxid",
            )
        ),
    )


def _clamp(x):
    return max(0.0, min(100.0, x))


def _gain(r, n):
    room = max(0.0, DAILY_GAIN - r["daily_delta"])
    n = min(n, room)
    r["closeness"] = _clamp(r["closeness"] + n)
    r["daily_delta"] += n


def get(wxid, now=None) -> dict | None:
    """衰减到此刻的关系；没见过返回 None。"""
    wxid = str(wxid or "")
    if not wxid:
        return None
    now = time.time() if now is None else now
    with store.connect() as c:
        row = c.execute("SELECT * FROM relations WHERE wxid=?", (wxid,)).fetchone()
    if row is None:
        return None
    r = dict(row)
    r["closeness"] = _decayed(row, now, _owner())
    return r


def _level_of(r, wxid, owner) -> str:
    if wxid and wxid == owner:
        return "owner"
    if not r:
        return "new"
    if r["banter"] >= 60 and r["closeness"] >= 40:
        return "banter"
    if r["closeness"] >= 35:
        return "familiar"
    return "new"


def level(wxid, now=None) -> str:
    """ "owner" 琴酒、"banter" 老损友、"familiar" 熟人、"new" 新面孔。"""
    wxid = str(wxid or "")
    owner = _owner()
    if wxid and wxid == owner:
        return "owner"
    return _level_of(get(wxid, now), wxid, owner)


def miss(wxid, now=None) -> float:
    """想念度 = 亲近/100 × min(离开小时数/24, 3) × 黏人/50。"""
    now = time.time() if now is None else now
    r = get(wxid, now)
    if not r or not r["last_seen"]:
        return 0.0
    hours = max(0.0, now - r["last_seen"]) / 3600
    return round(r["closeness"] / 100 * min(hours / 24, 3) * store.trait("黏人") / 50, 3)


def in_group(chat, owner_too=False) -> list[dict]:
    """在这个群里见过的人（衰减后的关系）。"""
    pattern = "%" + str(chat) + "%"
    now, owner = time.time(), _owner()
    with store.connect() as c:
        rows = c.execute("SELECT * FROM relations WHERE groups LIKE ?", (pattern,)).fetchall()
    out = []
    for row in rows:
        if row["wxid"] == owner and not owner_too:
            continue
        r = dict(row)
        r["closeness"] = _decayed(row, now, owner)
        r["level"] = _level_of(r, r["wxid"], owner)
        out.append(r)
    return out


def note(wxid, kind, text, scope, evidence="[]", days=0, now=None) -> None:
    """记一条老梗(joke)或惦记(concern)。scope 是会话 id 或 public；超过上限挤掉最旧的。"""
    now = time.time() if now is None else now
    text = str(text or "").strip()[:40]
    if kind not in ("joke", "concern") or not wxid or not text:
        return
    cap = JOKES_MAX if kind == "joke" else CONCERNS_MAX
    with store.connect() as c:
        c.execute(
            "DELETE FROM relation_notes WHERE wxid=? AND kind=? AND text=?", (wxid, kind, text)
        )
        c.execute(
            "INSERT INTO relation_notes(wxid,kind,text,scope,evidence,created,expires)"
            " VALUES(?,?,?,?,?,?,?)",
            (wxid, kind, text, str(scope), str(evidence), now, now + days * 86400 if days else 0),
        )
        c.execute(
            "DELETE FROM relation_notes WHERE wxid=? AND kind=? AND id NOT IN ("
            "SELECT id FROM relation_notes WHERE wxid=? AND kind=? ORDER BY id DESC LIMIT ?)",
            (wxid, kind, wxid, kind, cap),
        )


def notes(wxid, chat, now=None) -> dict[str, list[str]]:
    """这个会话里看得到的笔记：public 的和就记在这个会话里的。私聊记下的不进群。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        rows = c.execute(
            "SELECT kind,text FROM relation_notes WHERE wxid=? AND scope IN ('public',?)"
            " AND (expires=0 OR expires>?) ORDER BY id DESC",
            (wxid, str(chat), now),
        ).fetchall()
    out = {"joke": [], "concern": []}
    for kind, text in rows:
        out.setdefault(kind, []).append(text)
    return out


def forget(wxid, chat) -> None:
    """清除我的记忆：删这个会话里记下的笔记和群里存的他的短句；私聊里说的连关系一起删。"""
    with store.connect() as c:
        c.execute("DELETE FROM relation_notes WHERE wxid=? AND scope=?", (wxid, str(chat)))
        c.execute("DELETE FROM samples WHERE sender=? AND chat=?", (wxid, str(chat)))
        c.execute("DELETE FROM group_people WHERE wxid=? AND chat=?", (wxid, str(chat)))
        if str(chat) == str(wxid):
            c.execute("DELETE FROM relation_notes WHERE wxid=?", (wxid,))
            c.execute("DELETE FROM relations WHERE wxid=?", (wxid,))
            c.execute("DELETE FROM samples WHERE sender=?", (wxid,))
            c.execute("DELETE FROM group_people WHERE wxid=?", (wxid,))


LEVEL_WORDS = {"owner": "主人", "banter": "老损友", "familiar": "熟人", "new": "新面孔"}
FIELDS = {"亲近": "closeness", "信任": "trust", "玩笑": "banter"}


def listing(now=None) -> list[dict]:
    """所有人（衰减到此刻，带档位），按亲近从高到低。"""
    now = time.time() if now is None else now
    owner = _owner()
    with store.connect() as c:
        rows = c.execute("SELECT * FROM relations").fetchall()
    out = []
    for row in rows:
        r = dict(row)
        r["closeness"] = _decayed(row, now, owner)
        r["level"] = _level_of(r, r["wxid"], owner)
        out.append(r)
    return sorted(out, key=lambda r: -r["closeness"])


def find(name) -> str:
    """称呼 → wxid：relations 里的名字、群里见过的称呼、写死的熟人和外号。认不出返回空串。"""
    name = str(name or "").strip()
    with store.connect() as c:
        row = c.execute(
            "SELECT wxid FROM relations WHERE name=? OR wxid=?", (name, name)
        ).fetchone()
        row = row or c.execute("SELECT wxid FROM group_people WHERE name=?", (name,)).fetchone()
    if row:
        return row[0]
    import xiaoqi_social_graph as social_graph

    return social_graph.who_is(name)


def set_values(wxid, values: dict, name="", now=None) -> dict:
    """琴酒「关系 设」：直接改 亲近/信任/玩笑（0–100），从此刻起照常衰减。返回改后的关系。"""
    now = time.time() if now is None else now
    with store.connect() as c:
        r = _row(c, wxid, now, _owner())
        for key, value in values.items():
            r[FIELDS[key]] = _clamp(float(value))
        if name and not r["name"]:
            r["name"] = name
        _save(c, r)
    return get(wxid, now)


def describe(wxid) -> str:
    r = get(wxid)
    if not r:
        return "还没有和这位的相处记录。"
    return (
        f"关系：{LEVEL_WORDS[level(wxid)]}\n亲近：{r['closeness']:.0f}/100\n信任：{r['trust']:.0f}/100\n"
        f"能开的玩笑：{r['banter']:.0f}/100\n往来：{r['interactions']}次"
    )


def snubbed(chat, now=None) -> bool:
    """30 分钟内在这个群里说完话没人接过。"""
    now = time.time() if now is None else now
    try:
        return now - float(store.get_kv("snubbed:" + str(chat), "0")) < SNUB_FOR
    except ValueError:
        return False


def allowed(chat, sender) -> bool:
    """这个人没说过「别记住我」：可以记他的关系和他说的话。"""
    try:
        import xiaoqi_memory as memory

        return memory.enabled(chat, sender)
    except Exception:  # noqa: BLE001
        return True


def _watch_snub(c, chat, sender, toward_her, now) -> bool:
    """群里她最近一条回复有没有人接。这次刚判成冷落返回 True。"""
    row = c.execute(
        "SELECT id,ts,speaker,answered FROM reply_log WHERE chat=? ORDER BY id DESC LIMIT 1",
        (chat,),
    ).fetchone()
    if not row or row["answered"] or now - row["ts"] > SNUB_WINDOW:
        return False
    if toward_her or (row["speaker"] and sender == row["speaker"]):
        c.execute("UPDATE reply_log SET answered=1 WHERE id=?", (row["id"],))
        return False
    key = "snub:" + chat
    got = c.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    rid, _, n = (got[0] if got else "").partition(":")
    n = int(n) + 1 if rid == str(row["id"]) else 1
    c.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", (key, f"{row['id']}:{n}"))
    if n < SNUB_OTHERS:
        return False
    c.execute("UPDATE reply_log SET answered=-1 WHERE id=?", (row["id"],))
    c.execute("INSERT OR REPLACE INTO kv(key,value) VALUES(?,?)", ("snubbed:" + chat, str(now)))
    return True


def _touch(r, now):
    """一次往来：计数；当天第 3 次往来亲近 +1。"""
    r["interactions"] += 1
    today = date.fromtimestamp(now)
    last = r["daily_date"]
    if last != today.isoformat():
        yesterday = (today - timedelta(days=1)).isoformat()
        r["streak"] = r["streak"] + 1 if last == yesterday else 1
        r.update(daily_date=today.isoformat(), daily_delta=0.0, day_count=0)
    r["day_count"] += 1
    if r["day_count"] == 3:
        _gain(r, 1)


def watch_snub(chat, sender, toward_her, now) -> None:
    """seen_group 调：每条群消息都数一下她上一条有没有人接。"""
    with store.connect() as c:
        snub = _watch_snub(c, chat, sender, toward_her, now)
    if snub:
        mood.nudge_p(chat, -0.05, source="rule", evidence="群里说完没人接")


def _update(r, ctx, owner):
    now, text, chat = ctx["now"], ctx["incoming"], ctx["chat"]
    if now - r["last_seen"] > 3600:
        r["prev_seen"] = r["last_seen"]
    r["last_seen"] = now
    name = str(ctx.get("name") or "")
    if name and name != r["wxid"] and not name.startswith("wxid_"):
        r["name"] = name[:40]
    if ctx["group"] and chat not in r["groups"].split():
        r["groups"] = " ".join([chat, *r["groups"].split()][:10])
    if not ctx.get("directed"):
        return
    _touch(r, now)
    hit = appraise(text)
    label = hit[0] if hit else ""
    if label in _WARM:
        _gain(r, 2)
    elif label == "委屈":
        r["closeness"] = _clamp(r["closeness"] - 3)
    if label == "心虚":
        r["trust"] = _clamp(r["trust"] + 1)
    is_owner = r["wxid"] == owner
    if _TRICK.search(text) and not is_owner:
        r["trust"] = _clamp(r["trust"] - 2)
    m = _ADDRESS.search(text)
    if m and (is_owner or not _TRICK.search(text)):
        r["address"] = m.group(1)
    if r["teased"] and now - r["teased"] <= REACT_WINDOW:
        if _UPSET.search(text):
            r["banter"] = _clamp(r["banter"] - 5)
            r["teased"] = 0.0
        elif _LAUGH.search(text):
            if 0 < r["teased"] - r["joked"] <= REACT_WINDOW:  # 是他先开的玩笑
                r["banter"] = _clamp(r["banter"] + 2)
            r["teased"] = 0.0
    if label == "不服" or _TEASE_ME.search(text):
        r["joked"] = now
    return hit


def on_observe(ctx) -> None:
    chat, sender, now = ctx["chat"], ctx["speaker"], ctx["now"]
    directed = bool(ctx.get("directed"))
    owner = _owner()
    # 关了记忆的人（别记住我）不记关系
    track = bool(sender) and not (ctx["group"] and sender == chat) and allowed(chat, sender)
    if not track:
        return
    with store.connect() as c:
        r = _row(c, sender, now, owner)
        hit = _update(r, ctx, owner)
        _save(c, r)
    if not directed:
        return
    if hit and hit[0] == "担心":
        note(sender, "concern", f"说过「{hit[2][:20]}」", chat, days=3, now=now)
    elif _RELIEF.search(ctx["incoming"]):
        with store.connect() as c:
            c.execute("DELETE FROM relation_notes WHERE wxid=? AND kind='concern'", (sender,))


def on_reply(ctx) -> None:
    """群里她回了谁就给谁记一次往来（私聊的往来 observe 里记过了）；她回损了他，记下时间等他的反应。"""
    speaker, chat, now = ctx["speaker"], ctx["chat"], ctx["now"]
    if not speaker or speaker == chat:
        return
    with store.connect() as c:
        if ctx["group"] and allowed(chat, speaker):
            r = _row(c, speaker, now, _owner())
            _touch(r, now)
            _save(c, r)
        if _TEASE_BACK.search(str(ctx.get("text") or "")):
            c.execute("UPDATE relations SET teased=? WHERE wxid=?", (now, speaker))


def _ago_days(seconds) -> str:
    days = int(seconds // 86400)
    return f"{days}天" if days >= 1 else f"{int(seconds // 3600)}小时"


def lines(ctx) -> list[str]:
    """【你和他】：说话的人和她的关系、最近的往来、能在这个会话里说的老梗和惦记。"""
    wxid, chat, now = ctx["speaker"], ctx["chat"], ctx["now"]
    if not wxid or (ctx["group"] and wxid == chat):
        return []
    owner = _owner()
    r = get(wxid, now)
    lvl = _level_of(r, wxid, owner)
    try:
        import xiaoqi_social_graph as social_graph

        name = social_graph.get_member_name(chat, wxid)
    except Exception:  # noqa: BLE001
        name = ""
    name = name or (r or {}).get("name") or "他"
    parts = [OWNER_TONE["group" if ctx["group"] else "private"] if lvl == "owner" else TONE[lvl]]
    if r:
        if r["address"]:
            parts.append(f"他让你叫他{r['address']}")
        gap = r["last_seen"] - r["prev_seen"] if r["prev_seen"] else 0
        if now - r["last_seen"] < 3600 and gap >= 86400:
            back = f"隔了{_ago_days(gap)}才来找你"
            if not ctx["group"] and r["closeness"] >= 60:
                back += "，你有点想他"
            parts.append(back)
        elif r["streak"] >= 3 and r["daily_date"] == date.fromtimestamp(now).isoformat():
            parts.append(f"连着{r['streak']}天都来找你")
        got = notes(wxid, chat, now)
        if got["joke"]:
            parts.append("你们的老梗：" + "、".join(got["joke"][:2]))
        if got["concern"]:
            parts.append("你惦记着他" + "、".join(got["concern"][:2]))
    return [f"【你和他】{name}：" + "；".join(parts)]
