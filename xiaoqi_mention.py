"""群里 @ 人：名字 → 唯一成员 wxid → 选择器里搜得出且唯一的关键词。

一处解析，三处使用：给模型的提示、发送前的筛选词、发送后按 at_list 回读核对。
名字来源：群成员的昵称/备注/群名片，加上社交图谱的人物别名（xiaoqi_social_graph.people，
外号直接对 wxid）。重名分不清就拒绝，宁可不 @ 也不 @ 错人。
"""

from __future__ import annotations

import re

SELF_WORDS = {"我", "俺", "本人", "我自己"}


class MentionError(RuntimeError):
    pass


def _norm(text):
    return re.sub(r"[\s  @＠]+", "", str(text or "")).casefold()


def members(db, chat):
    """群成员及其所有可见称呼。"""
    from xiaoqi_social_graph import _load_chatroom_cards

    cards = _load_chatroom_cards(chat, db=db)
    out = []
    for m in db.get_group_members(chat) or []:
        uid = str(m.get("username") or "").strip()
        if not uid:
            continue
        out.append(
            {
                "uid": uid,
                "nick": str(m.get("nick_name") or "").strip(),
                "remark": str(m.get("remark") or "").strip(),
                "card": str(cards.get(uid) or "").strip(),
            }
        )
    return out


def _labels(member):
    return [x for x in (member["nick"], member["remark"], member["card"]) if x]


def resolve(db, chat, name, speaker="", my_wxid="", roster=None):
    """把模型/用户说的名字解析成唯一成员；分不清就抛 MentionError。roster 是已读好的 members()。"""
    from xiaoqi_social_graph import who_is

    raw = re.sub(r"^[@＠]+", "", str(name or "")).strip()
    if not raw:
        raise MentionError("没有点名对象")
    roster = [m for m in (members(db, chat) if roster is None else roster) if m["uid"] != my_wxid]
    by_uid = {m["uid"]: m for m in roster}
    if raw in SELF_WORDS:
        if speaker in by_uid:
            return by_uid[speaker]
        raise MentionError("找不到当前发言人")
    if raw in by_uid:
        return by_uid[raw]
    # 熟人外号直接对 wxid，最可靠
    known = who_is(raw)
    if known in by_uid:
        return by_uid[known]
    exact = [m for m in roster if _norm(raw) in {_norm(x) for x in _labels(m)}]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        raise MentionError(f"群里有 {len(exact)} 个人叫“{raw}”")
    fuzzy = [m for m in roster if any(_norm(raw) in _norm(x) for x in _labels(m))]
    if len(fuzzy) == 1:
        return fuzzy[0]
    if fuzzy:
        raise MentionError(f"群里有 {len(fuzzy)} 个名字带“{raw}”的人")
    raise MentionError(f"群里没找到“{raw}”")


_CJK = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]")


def _search_forms(label):
    """选择器能拿来匹配一个称呼的写法：原文、全拼、首字母（「张三」→ 张三 / zhangsan / zs）。"""
    from pypinyin import Style, lazy_pinyin

    key = _norm(label)
    return {
        key,
        "".join(lazy_pinyin(key)).casefold(),
        "".join(lazy_pinyin(key, style=Style.FIRST_LETTER)).casefold(),
    }


def picker_keyword(db, chat, member, my_wxid="", roster=None):
    """选一个粘进 @ 选择器后只剩这一个人的词。

    选择器对字母会按拼音/首字母匹配中文名（「zh」能筛出姓张、姓赵的），所以拿别人称呼的
    原文、全拼、首字母一起比；优先用带汉字的称呼。发送前还会按弹层再核对一次。
    """
    roster = members(db, chat) if roster is None else roster
    others = [m for m in roster if m["uid"] not in (member["uid"], my_wxid)]
    other_forms = [form for m in others for x in _labels(m) for form in _search_forms(x)]
    usable = []
    for label in (member["nick"], member["remark"], member["card"]):
        key = _norm(label)
        if not key or any(key in form for form in other_forms):
            continue
        usable.append((0 if _CJK.search(key) else 1, label))
    if usable:
        return min(usable, key=lambda item: item[0])[1]
    raise MentionError(f"“{display(member)}”的称呼和别人重叠，选择器里分不出来")


def _row_key(text):
    """OCR 文字的比较键：去掉「昵称：」这类前缀，只留字母数字和汉字（emoji OCR 不出来）。"""
    text = re.sub(r"^(?:群昵称|昵称|备注)[:：]", "", str(text or "").strip())
    return "".join(ch for ch in text if ch.isalnum()).casefold()


def picker_problem(rows, member, others):
    """核对选择器筛选后列出的行：必须认得出目标，且没有别人。没问题返回空串。

    rows 是 OCR 按行合并的文字列表；只有能对上某个群成员称呼的行才算「成员行」，
    认不出的杂字（表头、第二行小字）不管。
    """
    mine = {_row_key(x) for x in _labels(member)} - {""}
    theirs = {_row_key(x) for m in others for x in _labels(m)} - {""}
    people = [row for row in rows if any(_row_key(t) in mine | theirs for t in row)]
    if not people:
        return "弹层里没人" if not rows else "弹层里没认出目标成员"
    strangers = [row for row in people if not any(_row_key(t) in mine for t in row)]
    if strangers:
        return f"弹层里还有别人（{'、'.join(''.join(row) for row in strangers)}）"
    return ""


def display(member):
    return member["card"] or member["remark"] or member["nick"] or "群友"


_REQUEST = re.compile(
    r"(?:帮我|帮忙|给我|你|去|赶紧|快)?(?:@|＠|艾特|叫|喊|呼叫|召唤|点名)(?:一下|下)?\s*"
    r"([^\s，,。！!？?、@＠]{1,12}?)(?:出来|过来|一下|上线|冒泡|$|[\s，,。！!？?])"
    r"|把\s*([^\s，,。！!？?]{1,12}?)\s*(?:给我)?(?:叫|喊|艾特|@|呼叫|召唤)(?:出来|过来|一下)?"
)


def request_hint(db, chat, text, speaker="", my_wxid=""):
    """用户让她去 @ 某人时，提前解析好目标，告诉模型怎么写。"""
    if not str(chat).endswith("@chatroom") or db is None:
        return ""
    body = re.sub(r"@(?:大肥鱼|小鲸鱼|鲸鱼娘|大鲸鱼)[\s  ]*", "", str(text or ""))
    m = _REQUEST.search(body)
    if not m:
        return ""
    target = (m.group(1) or m.group(2) or "").strip()
    if not target or target in {"你", "她", "他", "大家", "人"}:
        return ""
    try:
        member = resolve(db, chat, target, speaker=speaker, my_wxid=my_wxid)
    except MentionError as exc:
        return f"\n【点名】对方想让你@“{target}”，但{exc}；这次别写[[@...]]，用一句话问清是谁。\n"
    except Exception:
        return ""
    return (
        f"\n【点名】对方要你@{display(member)}；照做，在回复开头写[[@{target}]]，"
        "后面接你想对他说的话，别反问。\n"
    )
