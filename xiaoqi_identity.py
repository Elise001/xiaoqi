"""Identity supplied by the verified, currently logged-in WeChat account."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent
_nickname = ""
ALIASES = ("大肥鱼", "小鲸鱼", "鲸鱼娘", "大鲸鱼")


def bind(self_info):
    global _nickname
    nickname = str(self_info.get("nick_name") or "").strip()
    if not nickname:
        raise ValueError("当前微信账号昵称为空，无法确定聊天身份")
    _nickname = nickname
    return nickname


def name():
    if not _nickname:
        raise RuntimeError("聊天身份尚未从已验证的微信账号加载")
    return _nickname


def prompt():
    return (
        "\n【当前微信身份】当前登录微信账号的昵称为"
        + json.dumps(name(), ensure_ascii=False)
        + "，这就是你在微信中的名字。大家也叫你"
        + json.dumps(list(ALIASES), ensure_ascii=False)
        + "，这些称呼都指你本人。用第一人称指代自己；"
        "别人用这些称呼或@这些称呼时，指的是你。"
        "自我介绍和身份判断以此账号信息为依据。\n"
    )


def role(template):
    return str(template).replace("{nickname}", name())


LOCAL_PERSONA = ROOT / "大肥鱼人设.md"


def load_role():
    """人设只认本项目原创的 大肥鱼人设.md。"""
    if LOCAL_PERSONA.is_file():
        return LOCAL_PERSONA.read_text(encoding="utf-8-sig").strip()
    return ""


def strip_address(text):
    text = str(text or "").strip()
    names_set = set(ALIASES)
    if _nickname:
        names_set.add(name())
    names = "|".join(re.escape(n) for n in sorted(names_set, key=len, reverse=True))
    return re.sub(r"^(?:@?(?:" + names + r")[\s\u2005\u00a0，,：:]*)+", "", text).strip()


def mentioned(text):
    names_set = set(ALIASES)
    if _nickname:
        names_set.add(name())
    names = "|".join(re.escape(n) for n in sorted(names_set, key=len, reverse=True))
    return bool(re.search(r"@(?:" + names + r")(?=$|[\s\u2005\u00a0，,：:。！？!?])", str(text)))
