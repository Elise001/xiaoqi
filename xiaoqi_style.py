"""回复出门前的最后一道：称呼、表情和贴图。

模型的口癖是稳定的：爱写 [旺柴][捂脸]、爱在句首喊"老大"、爱补一个 🐋。
提示词压不住，这里确定性地处理：
1. 微信小表情和 emoji 基本去掉；回复是短句、语气真对得上某张表情、对方也不是在抱怨时，
   才偶尔换成真实表情包；
2. 称呼"老大"的句首/句尾呼语删掉，对他本人说话时改成"你"，其它场合最多留一次；
3. 模型点名的表情过一遍 learning.settle_expression：要动图给动图、要新的给没发过的、
   同一会话最近发过的换掉；不是对方要图时，正事、对方难过或认真批评她、离上一张不够冷却时不发；
4. 自动配图的概率、冷却和挑哪种情绪的图读 heart.budget()：她越兴奋越爱甩图，冷却越短；
   对方在抱怨、诉苦、让她安慰人时不配；看图回话只在对方发的是表情包/梗图时配（用表情回表情）；
   插话只剩语气词就整句不发；
5. 回复尾的 [[心情:标签强度]] 在这里剥掉交给 heart.feel()（原因记成对方那句话），绝不发出去；
6. 被纠正时漏出来的认错套话（是我的锅、我认、你说我改、我记下）去掉那半句；
7. 第一行的 [[想:…]] 草稿、模型自己编的 [[查一下…]]、"这句是接…吧""等等"这类自言自语去掉。
"""

from __future__ import annotations

import random
import re
import time

from xiaoqi_rhythm import is_trivial

# 微信小表情 → 想表达的情绪（用来挑真实表情包）
EMOJI_MOOD = {
    "旺柴": "得意 坏笑 傲娇",
    "捂脸": "无语 尴尬 崩溃",
    "吃瓜": "看笑话 吐槽",
    "偷笑": "暗爽 得意 偷笑",
    "让我看看": "疑惑 好奇",
    "撇嘴": "傲娇 不服气",
    "机智": "得意 自夸",
    "奸笑": "得逞 狡黠",
    "坏笑": "得逞 狡黠",
    "翻白眼": "无语",
    "白眼": "无语",
    "哭": "委屈 难过",
    "流泪": "委屈 难过",
    "大哭": "委屈 哭",
    "委屈": "委屈",
    "发怒": "生气",
    "生气": "生气",
    "敲打": "生气",
    "疑问": "疑惑 没听懂",
    "嘿哈": "开心",
    "笑哭": "笑死",
    "破涕为笑": "笑死",
    "憨笑": "开心",
    "愉快": "开心",
    "抠鼻": "摆烂",
    "擦汗": "尴尬",
    "晕": "无语",
    "再见": "道别",
    "强": "得意",
    "666": "得意",
    "捂嘴": "偷笑",
    "害羞": "撒娇",
    "可怜": "委屈 讨饭",
    "睡": "好困",
    "困": "好困",
    "哼": "傲娇 不服气",
}

# 文字本身透出的情绪
TEXT_MOOD = (
    (r"哈哈哈|笑死|绷不住", "笑死"),
    (r"^哼|哼[，,。!！~～]|才不", "傲娇 不服气"),
    (r"呜+|委屈|冤枉", "委屈"),
    (r"饿|投喂|吃饭|干饭|蹭饭", "投喂 蹭饭"),
    (r"困|睡了|晚安", "好困 晚安"),
    (r"早安|早上好", "早上问候"),
    (r"谢谢|多谢", "道谢"),
    (r"收到|遵命|照办", "收到"),
    (r"加钱|token|红包|发财|V我", "加钱 要钱"),
    (r"摸鱼|偷懒|低功耗|罢工", "摸鱼"),
    (r"无语|服了|离谱|行吧|好吧|算了吧?$", "无语"),
    (r"得意|厉害吧|聪明吧|夸我|没想到吧|是吧$|对吧$|本鱼", "得意 自夸"),
    # 语气：嘴贫的反问、拿不准、做不到、夸人、认错（她的回复多半不带情绪词，靠这些配图）
    (r"(?:吗|呢|啥|谁|哪)[？?]?$|[？?]$", "疑惑"),
    (r"不确定|记混|说不清|没印象|不知道", "心虚 思考"),
    (r"我又不能|做不了|没开|不会弄", "摆烂"),
    (r"能打|真厉害|牛啊|稳了|气场", "鼓励 点赞"),
    (r"赔罪|我的锅|对不起", "心虚"),
)

_WX_EMOJI = re.compile(r"(?<!\[)\[([一-鿿A-Za-z0-9]{1,4})\](?!\])")
_MEDIA_WORDS = {"图片", "表情", "动画表情", "视频", "语音", "文件", "链接", "位置"}
_UNICODE_EMOJI = re.compile("[\U0001f300-\U0001faff\U00002600-\U000027bf\U0001f000-\U0001f2ff️‍]+")
_TAG = re.compile(r"\[\[[^\]]+\]\]")

_LAST_STICKER: dict[str, float] = {}


def _strip_emojis(text):
    moods = []

    def take(m):
        word = m.group(1)
        if word in _MEDIA_WORDS:
            return m.group(0)
        moods.append(EMOJI_MOOD.get(word, ""))
        return ""

    out = _WX_EMOJI.sub(take, text)
    out = _UNICODE_EMOJI.sub("", out)
    out = re.sub(r"[ \t]+\n", "\n", out)
    out = re.sub(r"[ \t]{2,}", " ", out)
    return out.strip(), [m for m in moods if m]


def tame_owner(text, speaker_is_owner):
    """去掉呼语"老大"；对他本人时改成"你"；其它场合最多留一次。"""
    s = str(text or "")
    if "老大" not in s:
        return s
    s = re.sub(r"老大(?=你)", "", s)
    s = re.sub(r"(^|[\n。！？!?…~～])\s*老大[，,、！!～~\s]+", r"\1", s)
    s = re.sub(r"[，,\s]*老大[呀啊呢嘛哦～~！!。]*(?=$|\n)", "", s)
    if speaker_is_owner:
        return s.replace("老大", "你")
    first = s.find("老大")
    if first >= 0:
        s = s[: first + 2] + s[first + 2 :].replace("老大", "他")
    return s


def text_moods(text):
    return [mood for pattern, mood in TEXT_MOOD if re.search(pattern, text or "")]


# 对方在抱怨/不爽、诉苦、让她安慰人时，不自动配图（配张笑到打滚、得意脸只会火上浇油）
_ANNOYED = re.compile(
    r"傻|烦|服了|无语|离谱|闭嘴|别闹|别发|滚|气死|生气|搞什么|怎么回事|怎么又|又是|又来|不对|错了|够了|有病|吵|过分"
    r"|[？?]{2,}|[!！]{2,}"
    r"|安慰|难过|伤心|心疼|委屈|哭|骗|亏|赔了|被坑|破防|心态崩|郁闷|唉|养老钱|失业|分手|生病|住院"
)

# 被纠正时的认错套话：提示词里只写正面要求，漏出来的在这里把那半句去掉
_OWN_UP = re.compile(
    r"我的锅|锅是我的|^(?:行吧?|好吧?|嗯|那)?我?认了?$|^认栽了?$|我改$|我记下|记下了|指出来"
)
# 同一行里跟着套话的"哪句错了""你说"也是在问对方哪里错了
_ASK_WRONG = re.compile(r"^你说$|哪[句儿里个点处]?.{0,3}(?:错|不对)")
_CLAUSE = re.compile(r"([\s，,。.！!？?~～…；;]+)")


def drop_own_up(text):
    """去掉"是我的锅""我认""你说我改""我记下""指出来"这类半句；整行只剩套话就整行去掉。"""
    out = []
    for line in str(text or "").split("\n"):
        parts = _CLAUSE.split(line)
        words = parts[0::2]
        if not any(_OWN_UP.search(w) for w in words):
            out.append(line)
            continue
        kept = "".join(
            w + (parts[2 * i + 1] if 2 * i + 1 < len(parts) else "")
            for i, w in enumerate(words)
            if w and not (_OWN_UP.search(w) or _ASK_WRONG.search(w))
        )
        kept = kept.strip(" ，,；;")
        if kept:
            out.append(kept)
    return "\n".join(out).strip()


# 程序认得的标记之外（第一行的 [[想:…]] 草稿、模型自己编的 [[查一下…]]、[[表情:一句话]]）都不是要说的话；和 xiaoqi_send 同一套
_UNKNOWN_TAG = re.compile(
    r"\[\[(?!@[^\[\]\n]+\]\]|拍一拍\]\]|image:|file:|表情[:：]\s*[^\s\[\]]+\s*\]\]).*?\]\]\s*", re.S
)
# 草稿没写完整（缺右括号、写成【想：…】）就整行去掉
_DRAFT_LINE = re.compile(r"(?m)^\s*(?:\[\[|【)想[:：].*$\n?")
# 把心里的琢磨说出口的半句："这句是接黑火那句吧""这话是冲我来的吧""等等"
_ASIDE = re.compile(
    r"^(?:[他她你]?这(?:句|话|条)话?(?:应该|大概|估计|多半)?(?:是在?|在)(?:接|回|冲|对|问)\S{0,20}|等等|等一下)$"
)


def drop_asides(text):
    """去掉不该发出去的：非协议的 [[…]] 标记和自言自语的半句；整行只剩这些就整行去掉。"""
    s = _DRAFT_LINE.sub("", _UNKNOWN_TAG.sub("", str(text or "")))
    out = []
    for line in s.split("\n"):
        parts = _CLAUSE.split(line)
        words = parts[0::2]
        if not any(_ASIDE.match(w) for w in words):
            out.append(line)
            continue
        kept = "".join(
            w + (parts[2 * i + 1] if 2 * i + 1 < len(parts) else "")
            for i, w in enumerate(words)
            if w and not _ASIDE.match(w)
        ).strip(" ，,；;")
        if kept:
            out.append(kept)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


_AT = re.compile(r"\[\[@([^\[\]\n]+)\]\]\s*")


def _fire(name):
    return str(name or "").strip().lstrip("@＠").replace("🔥", "火")


def drop_at_speaker(text, chat, speaker, incoming=""):
    """群里回的就是说话的人：[[@他]] 多余（插话时模型爱每条都点名），去掉；@别人的照留。

    他自己让她 @ 人（「@我一下」「把X叫出来」）时不动。
    """
    if not speaker or not str(chat).endswith("@chatroom") or "[[@" not in str(text or ""):
        return text
    import xiaoqi_mention as mention
    import xiaoqi_social_graph as social_graph

    if incoming and mention._REQUEST.search(str(incoming)):
        return text
    name = _fire(social_graph.get_member_name(chat, speaker))

    def is_speaker(tag):
        tag = _fire(tag)
        return bool(tag) and (tag == name or social_graph.who_is(tag) == speaker)

    return _AT.sub(lambda m: "" if is_speaker(m.group(1)) else m.group(0), text)


# 自动配图只给短句：长回复多半在讲正事
AUTO_STICKER_MAX = 60
# 看图回话（kind=media）时，对方发的是表情包/梗图、或者画的是她（群友常拿她的形象做图）才用表情回
_STICKER_IN = re.compile(r"表情包|梗图|表情图|动图|贴纸|蓝发女仆|女仆装|鲸鱼|大肥鱼")


# 占位符用私用区字符，不会和正文、emoji、称呼规则撞上
_MARK = chr(0xE000)
_SLOT = re.compile(_MARK + r"\d+" + _MARK)


def _slot(n):
    return f"{_MARK}{n}{_MARK}"


def _filler(words):
    """只有语气、没有内容（空串也算）。"""
    return is_trivial(words) or bool(
        re.fullmatch(r"[哼嘿哈呜嗯哦欸诶啊呀~～！!？?…。 ]{1,4}", words)
    )


def _cause(chat, speaker, incoming):
    """心情标签的原因：是对方哪句话惹的，不记她自己的回复。"""
    said = re.sub(r"\s+", " ", re.sub(r"「引用.*?」", " ", str(incoming or ""), flags=re.S)).strip()
    if not said:
        return ""
    import xiaoqi_social_graph as social_graph

    who = social_graph.get_member_name(chat, speaker) if speaker else ""
    return f"{who or '对方'}说「{said[:24]}」"


def polish(
    answer, kind, chat="", speaker="", speaker_is_owner=False, incoming="", voice=False, now=None
):
    """返回加工后的回复（可能带上 [[表情:编号]]）。

    只有表情标签会被挪到末尾；[[@名字]] 等其它协议标签原地不动（@ 要留在它那行开头）。
    """
    import xiaoqi_heart as heart
    import xiaoqi_learning as learning

    raw, felt = heart.strip_tag(answer)
    raw = drop_at_speaker(drop_asides(raw), chat, speaker, incoming)
    if felt and chat:
        try:
            heart.feel(chat, speaker, *felt, evidence=_cause(chat, speaker, incoming))
        except Exception as exc:  # noqa: BLE001  记不上心情也照常发
            print("心情标签记录跳过", type(exc).__name__, str(exc)[:120], flush=True)
    if not raw or kind not in ("private", "mention", "ambient", "topic", "media"):
        return raw
    stickers = learning.TAG.findall(raw)
    body = learning.TAG.sub("", raw)
    # 其它 [[...]] 先换成占位符，免得被去 emoji / 改称呼误伤
    keep = _TAG.findall(body)
    for n, tag in enumerate(keep):
        body = body.replace(tag, _slot(n), 1)
    body, emoji_moods = _strip_emojis(body.strip())
    body = drop_own_up(tame_owner(body, speaker_is_owner))

    def restore(text):
        for n, tag in enumerate(keep):
            text = text.replace(_slot(n), tag)
        return text.strip()

    if voice:
        return restore(body)

    now = time.time() if now is None else now
    words = _SLOT.sub("", body).strip()
    if kind == "ambient" and _filler(words):
        return ""  # 没人叫她时只剩语气词（或只想甩张图）：这句就不插了
    sticker = None
    plan = heart.budget(chat, speaker, kind, incoming)
    cooled = now - _LAST_STICKER.get(str(chat), 0.0) >= plan["sticker_cooldown"]
    if stickers:
        # 对方要图就照给；她自己想甩的，正事、对方难过/认真批评、刚甩过一张时不发
        if learning.sticker_request(incoming, chat) or (
            cooled and not plan.get("serious") and learning.expressions.sticker_ok(incoming)
        ):
            sticker = learning.settle_expression(stickers[0], chat, incoming, words)
    else:
        felt_moods = [plan["sticker_moods"]] if plan["sticker_moods"] else []
        # 对方在要她赔罪、夸人这类事时按这件事挑，不按她自己此刻得不得意
        intent = learning.expressions.intent_moods(incoming)
        moods = [intent] if intent else felt_moods + emoji_moods + text_moods(words)
        # 看图描述不是问题：media 不按「正事」拦，只在对方发的是表情包/梗图时配
        media_ok = bool(_STICKER_IN.search(str(incoming or "")))
        prob = (
            max(plan["sticker_prob"], heart.STICKER_BASE)
            if kind == "media"
            else plan["sticker_prob"]
        )
        if (
            cooled
            and (
                media_ok
                if kind == "media"
                else not plan.get("serious") and learning.expressions.sticker_ok(incoming)
            )
            and len(words) <= AUTO_STICKER_MAX
            and not _ANNOYED.search(str(incoming or ""))
            and random.random() < prob * (0.5 if kind == "topic" else 1.0)
        ):
            wants_gif = bool(re.search(r"gif|动图", str(incoming or ""), re.I))
            # 用表情回表情：按对方那张图的描述和她这句一起挑
            basis = f"{words} {incoming}" if kind == "media" else words
            sticker = learning.pick_expression(
                " ".join(moods),
                basis,
                chat=chat,
                gif=wants_gif,
                avoid=incoming if kind == "media" else "",
            )
            # 只剩语气的短句，干脆只回图（插话不会走到这里，上面已经跳过）
            if sticker and _filler(words):
                body = " ".join(_slot(n) for n in range(len(keep)))
        elif emoji_moods and random.random() < plan["sticker_prob"] / 3:
            # 偶尔留一个微信小表情，别完全没有
            word = next((w for w, m in EMOJI_MOOD.items() if m == emoji_moods[-1]), "")
            if word:
                body = f"{body} [{word}]".strip()
    if sticker:
        _LAST_STICKER[str(chat)] = now
    tail = f"[[表情:{sticker}]]" if sticker else ""
    return "\n".join(x for x in (restore(body), tail) if x).strip()
