"""回话前按这句话找梗：名字、别名字面命中热梗库（memes 表），不靠向量。

群里自己的黑话、网上的流行梗、她自己的人设梗都在一张表里（kind = group / web / self）。
群梗的 chats 列写了只在哪些会话里用，别的会话里不会冒出来。
命中的最多三条，拼成一段【这句里的梗】放进提示词；没命中返回空串，提示词不变。
"""

import re

from .core import connect

MAX_HITS = 3
_KIND_RANK = {"group": 0, "self": 1, "web": 2}  # 超过三条时先留群里自己的梗
_ASCII = re.compile(r"[0-9a-z]")

_HEAD = (
    "【这句里的梗】这句话里有下面这些说法，意思先弄懂再接；"
    "接法只是方向，用不用、怎么用你自己看，别给人讲解梗，也别照抄这里的字。"
)
_LURKING = "没人叫你：这只是帮你听懂，不是开口的理由。"


def _keys(name, aliases):
    """名字和别名，去重，单字的不算（太容易误中）。"""
    out = []
    for key in [name, *str(aliases or "").split("|")]:
        key = key.strip().lower()
        if len(key) >= 2 and key not in out:
            out.append(key)
    return out


def _find(key, text):
    """key 在 text 里第一次出现的位置；英文数字开头/结尾的要整词，免得 bee 命中 beef。"""
    pattern = re.escape(key)
    if _ASCII.match(key[0]):
        pattern = r"(?<![0-9a-z])" + pattern
    if _ASCII.match(key[-1]):
        pattern += r"(?![0-9a-z])"
    m = re.search(pattern, text)
    return (m.start(), m.end()) if m else None


def _rows(chat):
    with connect() as c:
        rows = c.execute(
            "SELECT id, name, aliases, meaning, usage_tip, kind, chats FROM memes"
            " WHERE meaning<>''"
        ).fetchall()
    return [r for r in rows if not r[6].strip() or str(chat or "") in r[6].split()]


def match_memes(text, chat=""):
    """这句话里命中的梗：[(命中的写法, 名字, 意思, 接法)]，按在句子里出现的先后，最多三条。"""
    text = str(text or "").lower()
    if not text.strip():
        return []
    hits = []
    for mid, name, aliases, meaning, tip, kind, _chats in _rows(chat):
        found = [(span, key) for key in _keys(name, aliases) if (span := _find(key, text))]
        if found:
            # 同一个梗取最长的那个写法
            span, key = max(found, key=lambda f: (f[0][1] - f[0][0], -f[0][0]))
            hits.append((span, key, mid, name, meaning, tip, kind))
    # 长的先占位：「关云长」命中了，就不再让它里面的短词另算一条；一样长的群梗优先
    hits.sort(key=lambda h: (-(h[0][1] - h[0][0]), _KIND_RANK.get(h[6], 3), h[0][0]))
    taken, kept = [], []
    for h in hits:
        (a, b) = h[0]
        if any(x <= a and b <= y for x, y in taken):
            continue
        taken.append((a, b))
        kept.append(h)
    kept.sort(key=lambda h: (_KIND_RANK.get(h[6], 3), -(h[0][1] - h[0][0])))
    kept = sorted(kept[:MAX_HITS], key=lambda h: h[0][0])
    return [(key, name, meaning, tip) for _span, key, _mid, name, meaning, tip, _kind in kept]


def meme_context(text, chat="", lurking=False):
    """【这句里的梗】一段：每条一行「梗名：意思；接法：…」。没命中返回空串。

    text 是对方这句话（含引用的内容）。lurking：她在潜水（插话机会），提醒懂了不等于要开口。
    查库出错不影响回话，当没命中。
    """
    try:
        hits = match_memes(text, chat)
    except Exception as exc:  # noqa: BLE001  梗库坏了也照常回话
        print("梗库匹配跳过", type(exc).__name__, str(exc)[:80], flush=True)
        return ""
    if not hits:
        return ""
    lines = [_HEAD + (_LURKING if lurking else "")]
    for key, name, meaning, tip in hits:
        label = name if key == name.lower() or key in name.lower() else f"{key}（{name}）"
        line = f"{label}：{meaning.strip()}"
        if tip.strip():
            line += f"；接法：{tip.strip()}"
        lines.append(line[:160])
    return "\n".join(lines)
