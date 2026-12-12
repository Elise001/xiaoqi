"""表情：看图描述、筛选收藏、按语境挑图、发送记录、给模型的「我的表情」清单。

图片在 expressions/，索引在学习库的 expressions 表；is_self=1 是画她本人的图（挑图优先），
mood 是这张图的主情绪（MOODS 里的一个词）。发送记录（expression_sends）用来避开同一会话刚发过的图。
"""

import hashlib
import json
import random
import re
import shutil
import time
from contextlib import closing
from pathlib import Path

from xiaoqi_common import ROOT, text_terms

from .core import connect

EXPRESSIONS = ROOT / "expressions"

TAG = re.compile(r"[\[【]{1,2}表情[：:]\s*([^\s\]】]+)\s*[\]】]{1,2}")


# ---------------------------------------------------------------- 入库


def _image_key(path):
    """一张图的入库指纹：(是否动图, dHash, digest, 320 缩略 RGB 图)。

    动图按原始字节算 digest：它和首帧静态图长得一样，按像素算会被当成重复而丢掉动画。
    """
    from PIL import Image

    with Image.open(path) as image:
        is_gif = path.suffix.lower() == ".gif" or bool(getattr(image, "is_animated", False))
        rgba = image.convert("RGBA")
    rgb = Image.new("RGB", rgba.size, "white")
    rgb.paste(rgba, mask=rgba.getchannel("A"))
    pixels = rgb.convert("L").resize((9, 8)).tobytes()
    fingerprint = sum(
        (pixels[y * 9 + x] > pixels[y * 9 + x + 1]) << (y * 8 + x)
        for y in range(8)
        for x in range(8)
    )
    rgb.thumbnail((320, 320))
    digest = (
        hashlib.sha256(path.read_bytes()).hexdigest()
        if is_gif
        else hashlib.sha256(rgb.tobytes() + str(rgb.size).encode()).hexdigest()
    )
    return is_gif, fingerprint, digest, rgb


def _duplicate(c, key, terms=None):
    """库里和这张重复的那条 (id, label)，没有返回 None。

    digest 相同算重复；给了 terms（新图名字+用途的词）时，同为动图/静态图且 dHash 差 ≤5、
    或用途词重合超过八成也算（群友表情只留一张同类的；用户点名要存的只按 digest）。
    """
    is_gif, fingerprint, digest, _ = key
    rows = c.execute("SELECT id, digest, fingerprint, label, meaning, path FROM expressions")
    for eid, old_digest, old_hash, label, meaning, path in rows:
        if digest == old_digest:
            return eid, label
        if not terms or is_gif != _is_gif(path):
            continue
        old = text_terms(label + meaning)
        if (fingerprint ^ int(old_hash, 16)).bit_count() <= 5 or len(terms & old) / max(
            1, len(terms | old)
        ) > 0.8:
            return eid, label
    return None


def _keep(c, path, key, label, meaning, is_self=False, mood=""):
    """把图落到 expressions/ 并入库：动图原样复制保住动画，静态图存 320 缩略 PNG。返回新编号。"""
    is_gif, fingerprint, digest, rgb = key
    EXPRESSIONS.mkdir(exist_ok=True)
    target = EXPRESSIONS / (digest + (".gif" if is_gif else ".png"))
    if is_gif:
        shutil.copy2(path, target)
    else:
        rgb.save(target)
    return c.execute(
        "INSERT INTO expressions(digest,fingerprint,label,meaning,path,created,is_self,mood)"
        " VALUES(?,?,?,?,?,?,?,?)",
        (
            digest,
            hex(fingerprint),
            label,
            meaning,
            str(target),
            time.time(),
            int(is_self is True),
            mood if mood in MOODS else "",
        ),
    ).lastrowid


# 看图只用来描述的两类东西：真人照片、聊天/文档截图不进表情库（隐私），
# 只有原生表情（type 47）和有人明确说"存表情包"才会入库。
_PRIVATE_KINDS = ("真人照片", "截图")
_KIND_FIELD = '"kind":"表情包/梗图/动漫/动物/真人照片/截图/其他 选一个"'
_PRIVATE_RULE = "普通人的自拍、合照、生活照算真人照片；聊天记录、网页、文档、订单之类的截图算截图。"
_BARE_NUMBER = re.compile(r"[x×X*]?\s*[\d.,，万亿kKwW%]+")
# 看图时顺带判断：是不是她本人、主情绪是哪个（见 MOODS）
_SELF_FIELD = (
    '"self":true或false（画的是不是「大肥鱼」本人：深蓝长发的Q版鲸鱼娘，女仆装，'
    "鲸鱼耳朵和尾巴，有时头顶不锈钢盆）,"
)


def _mood_field():
    return '"mood":"主情绪，从这些里选一个：' + " ".join(MOODS) + '",'


def _vision_json(reply):
    """视觉模型回的 JSON（可能裹着 ```json 代码块）。"""
    m = re.search(r"\{.*\}", reply or "", re.S)
    if not m:
        raise ValueError("视觉模型没有返回 JSON")
    return json.loads(m.group(0))


def describe_image(path):
    """普通图片：只描述，不收表情库。

    截图里看得清的字和数字要原样抄下来（群友常拿截图问"我这有多少"），
    描述里没有数字她就只能说看不清。真人照片和个人信息不复述。
    """
    import xiaoqi_media as media

    text = media.visual_answer(
        Path(str(path)),
        question=(
            "用中文描述这张图，紧凑，不写客套话。\n"
            "第一行：先说这是什么图（照片/游戏截图/聊天截图/网页/商品页/表情包…），再一两句说主要内容。\n"
            "如果图里有看得清的文字或数字，接着原样抄下关键信息，每条一行：\n"
            "界面上的数写成「名字：数值」，冒号前是图上的名字本身（如「元宝：83337万」「等级：16」），"
            "不要写“名称”“数值”这几个字；比如道具名和数量、价格、分数、等级、排名、总计、时间、标题、昵称。"
            "只抄能和名字对上的数（选中/放大/详情里的优先）；对不上名字的一排图标数字不要逐个列，"
            "最多一句话带过。\n"
            "聊天截图按顺序写「发言人：原话」，不同人的话别安到一个人头上；梗图、表情包上的配文整句照抄。\n"
            "总共不超过 10 行。数字照抄，不估算、不四舍五入；某项看不清就写「名字：看不清」，别编；"
            "图上没有的字一个都不要写。\n"
            "真人照片只说场景、动作和氛围，不猜是谁、不评价长相；"
            "手机号、住址、身份证、银行卡、订单号这类个人信息不抄。"
        ),
        max_tokens=420,
    )
    # 模型常把对不上名字的一排格子数字也列出来（"x251"），没法拿来回答，去掉；行数封顶
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return "\n".join([line for line in lines if not _BARE_NUMBER.fullmatch(line)][:11])


def review_expression(payload):
    """原生表情（type 47）：看一眼决定收不收，返回描述。

    payload 是队列里的 JSON 串 {"path": 文件, "md5": 表情 XML 里的 md5}。
    已在库里的不再看；看过的按文件 md5 和表情 md5 记在 media_vision，
    同一张再来、或有人引用这张表情时都不再花一次调用。
    """
    import xiaoqi_media as media
    from xiaoqi_queue import queue_connection

    job = json.loads(payload)
    path = Path(job["path"])
    if not path.is_file():
        return "图片文件不存在"
    key = _image_key(path)
    vision_keys = [media.file_md5(path), job.get("md5") or ""]
    with connect() as c:
        known = c.execute(
            "SELECT label,meaning FROM expressions WHERE digest=?", (key[2],)
        ).fetchone()
    with closing(queue_connection()) as qc:
        if known:
            # 库里已有：不再看，把名字挂到这张表情的键上，引用它时有话可说
            media.remember_vision(qc, vision_keys, "群友发的表情：【%s】%s" % known)
            return ""
        seen = media.recall_vision(qc, vision_keys)
    if seen:
        return seen
    result = _vision_json(
        media.visual_answer(
            path,
            question=(
                "这是群友发的微信表情。判断它适不适合收进自己的表情库：有明确情绪、聊天里能拿来接话的才收。"
                + _PRIVATE_RULE
                + "真人照片和截图一律不收。返回JSON："
                '{"description":"图中能确认的内容",'
                + _KIND_FIELD
                + ',"keep":true或false,'
                + _SELF_FIELD
                + _mood_field()
                + '"label":"简短名字(4-8字)；图上有字就用图上的字",'
                '"meaning":"什么情绪、什么场合发它(20字内)"}'
            ),
        )
    )
    description = str(result.get("description") or "")
    with closing(queue_connection()) as qc:
        media.remember_vision(qc, vision_keys, "群友发的表情：" + description)
    label = str(result.get("label") or "")[:60]
    meaning = str(result.get("meaning") or "")[:240]
    if result.get("keep") is not True or result.get("kind") in _PRIVATE_KINDS or not label:
        return description
    with connect() as c:
        if not _duplicate(c, key, text_terms(label + meaning)):
            _keep(c, path, key, label, meaning, result.get("self"), str(result.get("mood") or ""))
    return description


def save_image_as_expression(path, custom_label=None):
    """「存表情包」：按用户要求收一张图（动图保持动画），名字和用途让视觉模型看图起。

    看出来是真人照片或截图就不收；模型不可用时按用户给的名字照收。只按 digest 去重：
    用户点名要存的图，长得像也收。
    """
    import xiaoqi_media as media

    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        return False, "图片文件不存在或为空"
    label = (custom_label or "").strip()
    meaning = "由用户手动收录的表情包"
    data = {}
    try:
        data = _vision_json(
            media.visual_answer(
                path,
                question=(
                    "有人想把这张图存成表情包。看图起个名字、说说适合什么情绪语境，并判断图的类型。"
                    + _PRIVATE_RULE
                    + "返回JSON："
                    '{"label":"简短名字(4-8字)；图上有字就用图上的字",'
                    '"meaning":"什么情绪、什么场合发它(20字内)",'
                    + _SELF_FIELD
                    + _mood_field()
                    + _KIND_FIELD
                    + "}"
                ),
            )
        )
        if data.get("kind") in _PRIVATE_KINDS:
            return False, f"这张看着是{data['kind']}，为了大家的隐私就不收进表情库啦"
        label = label or str(data.get("label") or "自定义表情")[:60]
        meaning = str(data.get("meaning") or meaning)[:240]
    except Exception:
        label = label or "表情_" + str(int(time.time()))[-4:]
    key = _image_key(path)
    with connect() as c:
        existing = _duplicate(c, key)
        if existing:
            return True, random.choice(_SAVED_BEFORE).format(id=existing[0], label=existing[1])
        new_id = _keep(c, path, key, label, meaning, data.get("self"), str(data.get("mood") or ""))
    return True, random.choice(_SAVED).format(id=new_id, label=label)


# 收表情的回执：几种说法轮着用，不念用途、不写客服腔
_SAVED = (
    "收好了 叫【{label}】，{id}号",
    "存进表情库了：{id}号【{label}】",
    "这张归我了 【{label}】 {id}号",
    "收下了，记作{id}号【{label}】",
)
_SAVED_BEFORE = (
    "这张我早有了 {id}号【{label}】",
    "库里已经有这张啦：{id}号【{label}】",
    "这张存过了，是{id}号【{label}】",
)


# ---------------------------------------------------------------- 挑表情
# 先看贴不贴当下这句话，再避开这个会话最近发过的，最后在前几名里加权随机。
# 话题全部来自表情自己的名字和用途（meaning），不写死任何梗。

_ANIMATED = (".gif", ".webp")

# 名字/用途里的通用词：自家表情都叫"大肥鱼X"，不能因为这个就算贴题
_NAME_NOISE = re.compile(
    r"大肥鱼|小鲸鱼|鲸鱼娘|本鱼|动态表情|表情包|表情|梗图|适合表达|适合|表达|常用于|可作|用于|情绪|语境|场景|玩梗"
)
_TAG_SPLIT = re.compile(r"[\s、，,。；;：:/·‘’“”'\"（）()《》！!？?+&…~～\-]+|等|或")

# 索图句里的套话，不代表想要什么内容
_ASK_WORDS = re.compile(
    r"(?:随便|再|给我|帮我)?(?:发|来|甩|整|换|拿|交)(?:出来|给我)?(?:一|两|几)?[张个点套]?"
    r"|没用过的?|没发过的?|新的|别的|另一张|表情包?|gif|动图|动态图|图片?|看看|大肥鱼|小鲸鱼|鲸鱼娘",
    re.I,
)
_NO_STICKER = re.compile(
    r"(?:别|不要|不用|不许|少)再?.{0,4}(?:发|甩).{0,6}(?:表情|gif|动图)"
    r"|(?:表情|gif|动图).{0,4}(?:别|不要)再?发|存|收录|保存|删",
    re.I,
)
_ASK_STICKER = re.compile(
    r"(?:发(?!的|过|了)|来|甩|拿出|交出|斗).{0,14}(?:表情包|表情|gif|动图)"
    r"|(?:gif|动图|表情包)[^，。？?！!]{0,10}(?:发出来|发给我|拿出来|交出来|来一?[张个])",
    re.I,
)
# 刚发过表情之后的"换一张/再来一张"
_ASK_AGAIN = re.compile(
    r"^(?:换一?[张个]|再来一?[张个]|再发一?[张个]|下一张|还有别的吗?|还有吗)[吧呗嘛呀啊]?[!！。~～]*$"
)
_FRESH = re.compile(r"没用过|没发过|新的|别的|换一?[张个]|另一张|不一样|不重样|别老|又是这")
_GIF = re.compile(r"gif|动图|动态", re.I)
_QUOTE = re.compile(r"「引用[^」]*」")
# 刚说过要动图，下一句"来一张可爱的"也还是要动图
_ASK_ONE = re.compile(r"^(?:那|再|就)?(?:来|发|甩|整)(?:一|两|几)?[张个]")
GIF_CARRY_SECONDS = 180
_GIF_ASKED: dict[str, float] = {}
# 要图时说了用途：库里没有叫"赔罪"的图，按这些情绪找；找不到贴题的就不发，不从全库随便抽
_INTENT_MOODS = (
    (re.compile(r"赔罪|道歉|认错|赔礼|求原谅|对不起"), "委屈 心虚 可怜 认输 道歉 我错了 怂了"),
    (re.compile(r"安慰|哄哄|心疼|抱抱"), "摸头 安慰 摸摸头 别难过 体贴"),
    (re.compile(r"夸[夸一他她我你]|表扬|鼓励|加油"), "点赞 厉害 加油 鼓励 夸你"),
    (re.compile(r"庆祝|恭喜|祝贺"), "庆祝 撒花 干杯"),
    (re.compile(r"嘲笑|嘲讽"), "嘲笑 指着笑"),
    (re.compile(r"撒娇|卖萌"), "撒娇 卖萌 害羞"),
)


def intent_moods(query):
    return " ".join(m for p, m in _INTENT_MOODS if p.search(_QUOTE.sub("", str(query or ""))))


def _fits(meta, moods):
    """这张图（label, meaning）对不对得上这些情绪。"""
    return any(t in m or m in t for t in _tags(*meta) for m in moods.split())


def _requested(query, chat, req, k=1, text="", min_score=1):
    """对方点名要图时挑哪几张：说了用途就只挑贴题的（可能一张都没有），没说才全库里随便挑。"""
    moods = intent_moods(query)
    return choose_expressions(
        f"{text} {_strip_ask(query)}",
        chat,
        moods=moods,
        k=k,
        gif=req["gif"],
        fresh=req["fresh"],
        any_ok=not moods,
        min_score=5 if moods else min_score,
    )


HARD_RECENT = 4  # 同一会话最近这几张绝不重发
SOFT_RECENT = 12  # 再往前这些降权
COOLDOWN = 4 * 3600  # 同一张图在同一会话这么久之内不再发（全在冷却就退回只避开最近 HARD_RECENT 张）
SELF_WEIGHT = 4  # 贴题程度差不多时，画她本人的图被抽中的权重是别的图的这么多倍

# 每张图的主情绪（expressions.mood）和它在话里常见的说法：挑图时情绪词、回复原文对上这些就算贴题
MOODS = {
    "开心": "开心 高兴 快乐 好耶",
    "得意": "得意 自夸 嘚瑟 厉害 聪明",
    "傲娇": "傲娇 不服气 不服 嘴硬",
    "笑死": "笑死 爆笑 绷不住 哈哈哈",
    "害羞": "害羞 不好意思 脸红",
    "撒娇": "撒娇 卖萌 贴贴",
    "委屈": "委屈 可怜 呜呜 冤枉 讨饭",
    "生气": "生气 炸毛 发怒 火大",
    "嫌弃": "嫌弃 差评 鄙视",
    "拒绝": "拒绝 不行 打住 闭嘴",
    "无语": "无语 服了 离谱",
    "摆烂": "摆烂 躺平 寄了 罢工",
    "心虚": "心虚 尴尬 冒汗",
    "害怕": "害怕 吓死 怂了",
    "疑惑": "疑惑 好奇 没听懂 问号",
    "震惊": "震惊 惊了 啊这",
    "思考": "思考 想想 琢磨",
    "犯困": "犯困 好困 想睡",
    "晚安": "晚安 睡了 睡觉",
    "摸鱼": "摸鱼 偷懒 划水",
    "干活": "干活 加班 上班",
    "馋": "馋 饿了 投喂 蹭饭 吃饭 干饭 白饭",
    "要钱": "要钱 加钱 红包 token 发财",
    "吃瓜": "吃瓜 看戏 看热闹",
    "打招呼": "打招呼 早安 早上好 冒泡 来啦",
    "收到": "收到 遵命 照办",
    "感谢": "感谢 谢谢 道谢 多谢",
    "安慰": "安慰 摸头 辛苦",
    "鼓励": "鼓励 加油 点赞",
    "庆祝": "庆祝 恭喜 撒花 干杯",
    "期待": "期待 想要",
}


def _mood_hit(mood, mood_words):
    """这张图的主情绪对不对得上挑图用的情绪词（「好困」对得上「犯困」那组）。"""
    words = MOODS.get(mood, "").split()
    return any(w == m or (len(w) >= 2 and (w in m or m in w)) for w in words for m in mood_words)


def _mood_in_text(mood, text):
    """回复原文里直接说到了这组情绪（两个字以上的说法才算，单字太容易撞）。"""
    return any(len(w) >= 2 and w in text for w in MOODS.get(mood, "").split())


def _is_gif(path):
    return str(path or "").lower().endswith(_ANIMATED)


def _tags(label, meaning):
    """表情自己的话题词：『大肥鱼吃·爆米花』+『吃瓜、看戏』→ {爆米花, 吃瓜, 看戏}。"""
    parts = _TAG_SPLIT.split(_NAME_NOISE.sub(" ", f"{label} {meaning}"))
    return {p for p in parts if 2 <= len(p) <= 8}


def _strip_ask(text):
    return _ASK_WORDS.sub(" ", _QUOTE.sub("", str(text or "")))


def _cooling(c, chat, now=None):
    """这个会话 COOLDOWN 之内发过的表情编号。"""
    if not chat:
        return set()
    now = time.time() if now is None else now
    rows = c.execute(
        "SELECT eid FROM expression_sends WHERE chat=? AND ts>?", (str(chat), now - COOLDOWN)
    ).fetchall()
    return {eid for (eid,) in rows}


def _recent_ranks(c, chat, days=30):
    """{表情编号: 是这个会话倒数第几张(0=最近)}"""
    ranks = {}
    if not chat:
        return ranks
    rows = c.execute(
        "SELECT eid FROM expression_sends WHERE chat=? AND ts>? ORDER BY ts DESC",
        (str(chat), time.time() - days * 86400),
    ).fetchall()
    for i, (eid,) in enumerate(rows):
        ranks.setdefault(eid, i)
    return ranks


def note_expression(chat, eid):
    """记下这个会话发了这张，挑图时据此避开重复。"""
    if not chat or not eid:
        return
    now = time.time()
    with connect() as c:
        c.execute(
            "INSERT INTO expression_sends(chat,eid,ts) VALUES(?,?,?)", (str(chat), int(eid), now)
        )
        c.execute("DELETE FROM expression_sends WHERE ts<?", (now - 60 * 86400,))


def choose_expressions(
    text="", chat="", moods="", k=1, gif=False, fresh=False, any_ok=False, min_score=1, avoid=""
):
    """挑最多 k 张表情，返回 [(id, label, meaning, path)]。

    贴题分：表情的话题词出现在 text 里 +6，和 moods 里的情绪词对上 +5，主情绪（mood 列）对上情绪词 +5、
    在 text 里直接说到 +4，字面二元组重合每个 +1。
    同一会话 COOLDOWN 内发过的先不考虑（全在冷却就放开），最近 HARD_RECENT 张不发，再往前 SOFT_RECENT 张
    降权；fresh 时这个会话发过的都不发。画她本人的图权重 ×SELF_WEIGHT。
    够 min_score 的才算候选；any_ok（对方点名要图）时没有贴题的也从全库里随机挑。
    avoid：对方那张图的描述——名字（4 字以上）出现在里面的就是对方刚发的那张，不拿它原样回。
    """
    text = str(text or "")
    words = str(moods or "").split()
    mood_words = [m for m in words if len(m) >= 2]
    terms = text_terms(_NAME_NOISE.sub(" ", f"{text} {moods}"))
    with connect() as c:
        rows = c.execute(
            "SELECT id,label,meaning,uses,path,is_self,mood FROM expressions"
        ).fetchall()
        ranks = _recent_ranks(c, chat)
        cooling = _cooling(c, chat)
    rows = [
        r
        for r in rows
        if (not gif or _is_gif(r[4]))
        and Path(r[4]).is_file()
        and not (avoid and len(r[1]) >= 4 and r[1] in avoid)
    ]
    if fresh:
        rows = [r for r in rows if r[0] not in ranks] or [
            r for r in rows if ranks[r[0]] >= SOFT_RECENT
        ]
    rows = [r for r in rows if r[0] not in cooling] or rows
    rows = [r for r in rows if ranks.get(r[0], SOFT_RECENT) >= HARD_RECENT] or rows
    pool = []
    for eid, label, meaning, uses, path, is_self, mood in rows:
        tags = _tags(label, meaning)
        score = sum(6 for t in tags if t in text)
        score += sum(5 for t in tags if t not in text and any(t in m or m in t for m in mood_words))
        score += 5 * _mood_hit(mood, words) + 4 * _mood_in_text(mood, text)
        score += len(terms & text_terms(_NAME_NOISE.sub(" ", f"{label} {meaning}")))
        rank = ranks.get(eid)
        fade = 1.0 if rank is None or rank >= SOFT_RECENT else 0.25
        fade /= 1 + 0.05 * min(int(uses or 0), 40)
        fade *= SELF_WEIGHT if is_self else 1
        pool.append((score, fade, (eid, label, meaning, path)))
    relevant = [p for p in pool if p[0] >= min_score]
    if relevant:
        top = max(p[0] for p in relevant)
        pool = [p for p in relevant if p[0] >= top * 0.5]
        weights = [p[0] ** 2 * p[1] for p in pool]
    elif any_ok:
        weights = [p[1] for p in pool]
    else:
        return []
    picks = []
    while pool and len(picks) < k:
        i = random.choices(range(len(pool)), weights)[0]
        picks.append(pool.pop(i)[2])
        weights.pop(i)
    return picks


def sticker_request(query, chat=""):
    """对方是不是在要表情包。不是返回 None；是返回 {"gif": 要动图, "fresh": 要没发过的}。

    这个会话 GIF_CARRY_SECONDS 内提过动图（"有没有gif"），下一句"来一张可爱的"也算要动图。
    """
    q = _QUOTE.sub("", str(query or "")).strip()
    if _NO_STICKER.search(q):
        return None
    now = time.time()
    if chat and _GIF.search(q):
        _GIF_ASKED[str(chat)] = now
    gif_lately = bool(chat) and now - _GIF_ASKED.get(str(chat), 0.0) < GIF_CARRY_SECONDS
    if _ASK_STICKER.search(q) or (gif_lately and _ASK_ONE.search(q)):
        return {"gif": bool(_GIF.search(q)) or gif_lately, "fresh": bool(_FRESH.search(q))}
    if chat and _ASK_AGAIN.search(q):
        with connect() as c:
            last = c.execute(
                "SELECT e.path FROM expression_sends s JOIN expressions e ON e.id=s.eid "
                "WHERE s.chat=? AND s.ts>? ORDER BY s.ts DESC LIMIT 1",
                (str(chat), time.time() - 600),
            ).fetchone()
        if last:
            return {"gif": _is_gif(last[0]), "fresh": True}
    return None


def find_expressions(query, chat=""):
    """find_expression 工具：按语义列几张候选（已避开这个会话最近发过的）。"""
    picks = choose_expressions(query, chat, moods=query, k=5)
    return json.dumps(
        [{"id": eid, "name": label, "use_when": meaning} for eid, label, meaning, _ in picks],
        ensure_ascii=False,
    )


def count_expressions():
    with connect() as c:
        return c.execute("SELECT COUNT(*) FROM expressions").fetchone()[0]


def list_expressions():
    with connect() as c:
        rows = c.execute("SELECT id, label, meaning, uses FROM expressions ORDER BY id").fetchall()
    if not rows:
        return "当前表情包库为空。发图片时附带或回复「存入表情包 [名字]」即可收录～"
    lines = [f"【小鲸鱼表情库】（共收录 {len(rows)} 个表情）："]
    lines += [
        f"{mid}. {label}（已使用 {uses} 次）：{meaning[:35]}" for mid, label, meaning, uses in rows
    ]
    lines.append("\n可以在聊天时直接向我索要表情，或发图片时说「存入表情包 名字」添加新表情～")
    return "\n".join(lines)


def delete_expression(target):
    """按编号或名字删一张；没有别的条目指向同一文件时把图也删了。"""
    target = str(target or "").strip()
    with connect() as c:
        column = "id" if target.isdigit() else "label"
        row = c.execute(
            f"SELECT id, label, path FROM expressions WHERE {column}=?",
            (int(target) if target.isdigit() else target,),
        ).fetchone()
        if not row:
            return f"未找到表情「{target}」。可发送「表情 列表」查看当前表情。"
        mid, label, path = row
        c.execute("DELETE FROM expressions WHERE id=?", (mid,))
        c.execute("DELETE FROM expression_sends WHERE eid=?", (mid,))
        if not c.execute("SELECT 1 FROM expressions WHERE path=? LIMIT 1", (path,)).fetchone():
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:  # 微信正占着这张图：库里已删，文件留着无害
                pass
    return f"已成功删除表情包「{label}」（编号 {mid}）。"


def resolve_expression(target):
    """把模型写的 [[表情:X]] 解析成 (id, path)：编号 → 同名 → 名字互相包含 → 按语义挑。

    同名/近名有好几张时随机取一张，不按使用次数排（那样永远是同一张）。
    """
    target = str(target or "").strip()
    if not target:
        return None
    with connect() as c:
        if target.isdigit():
            row = c.execute(
                "SELECT id, path FROM expressions WHERE id=?", (int(target),)
            ).fetchone()
            if row and Path(row[1]).is_file():
                return row[0], row[1]
        for sql in (
            "SELECT id, path FROM expressions WHERE label=?",
            "SELECT id, path FROM expressions WHERE instr(label, ?) > 0 OR instr(?, label) > 0",
        ):
            rows = [
                r
                for r in c.execute(sql, (target,) * sql.count("?")).fetchall()
                if Path(r[1]).is_file()
            ]
            if rows:
                return tuple(random.choice(rows))
    picks = choose_expressions(target, moods=target, min_score=3)
    return (picks[0][0], picks[0][3]) if picks else None


def split_expression(answer):
    """回复里的 [[表情:X]] 摘掉，返回 (正文, 第一个能解析的 (id, path) 或 None)。"""
    raw = str(answer or "")
    clean_text = TAG.sub("", raw).strip()
    for m in TAG.findall(raw):
        resolved = resolve_expression(m)
        if resolved:
            return clean_text, resolved
    return clean_text, None


def ensure_requested_expression(answer, query, chat=""):
    """对方点名要表情、模型却没带标签时补一张（polish 还会再按会话去重过一遍）。"""
    raw = str(answer or "").strip()
    req = sticker_request(query, chat)
    if not req or any(resolve_expression(tag) for tag in TAG.findall(raw)):
        return raw
    picks = _requested(query, chat, req)
    if not picks:
        return raw  # 没有贴题的（或没有动图）：提示词里已经让她如实说没有
    return (raw + "\n" if raw else "") + f"[[表情:{picks[0][0]}]]"


def settle_expression(ref, chat="", incoming="", body=""):
    """模型点名的表情出门前过一关，返回最终编号（None 就不发），并记进这个会话的发送记录。

    - 对方要动图，就得是动图；要"没用过的/新的/换一张"，就不能是这个会话发过的；
    - 对方的话带着用途（赔罪、安慰…，比如"让你赔罪不是让你摸头"），图得对得上那几种情绪；
    - 这个会话最近 SOFT_RECENT 张里有它，换一张（平时换意思相近的，点名要图时随便换）；
    - 换不到：对方点名要图、又没说用途，就从全库挑一张，否则这次不带图。
    """
    req = sticker_request(incoming, chat)
    intent = intent_moods(incoming)
    hit = resolve_expression(ref)
    with connect() as c:
        ranks = _recent_ranks(c, chat)
        meta = (
            c.execute("SELECT label, meaning FROM expressions WHERE id=?", (hit[0],)).fetchone()
            if hit
            else None
        )
    eid = hit[0] if hit else None
    if eid and (
        ranks.get(eid, SOFT_RECENT) < SOFT_RECENT
        or (req and req["gif"] and not _is_gif(hit[1]))
        or (req and req["fresh"] and eid in ranks)
        or (intent and not (meta and _fits(meta, intent)))
    ):
        eid = None
    if eid is None and req:
        # 对方点名要图时不再照着被换掉那张的主题找（不然总在敲碗/要饭/干饭这几张里转）
        picks = _requested(incoming, chat, req, text=body, min_score=5)
        eid = picks[0][0] if picks else None
    elif eid is None and hit:
        moods = intent or (" ".join(_tags(*meta)) if meta else "")
        picks = choose_expressions(body, chat, moods=moods, min_score=5)
        eid = picks[0][0] if picks else None
    note_expression(chat, eid)
    return eid


def pick_expression(moods, text="", chat="", gif=False, avoid=""):
    """按回复自己的情绪自动配一张；得真对得上（话题词、主情绪命中）才配，返回编号或 None。"""
    picks = choose_expressions(text, chat, moods=moods, gif=gif, min_score=5, avoid=avoid)
    if not picks:
        return None
    note_expression(chat, picks[0][0])
    return picks[0][0]


def expression_sent(mid):
    with connect() as c:
        c.execute("UPDATE expressions SET uses=uses+1 WHERE id=?", (mid,))


# 对方难过、嫌她烦：这时候甩表情包是火上浇油。模型自己写的 [[表情]] 也拦（xiaoqi_style）。
# 被批评不算（琴酒 11-04：被批评也照样机灵接，甩张表情也行）
UPSET = re.compile(
    r"难过|伤心|心疼|委屈|哭|破防|心态崩|郁闷|唉|焦虑|失眠|失业|分手|生病|住院|去世|节哀|崩溃|"
    r"认真的|说正经|正经点|别闹了|闭嘴|滚|够了|有病|烦死|过分|别发表情|别发图|少发|话太多|你能不能"
)
# 「我的表情」按这几组列：(组名, 主情绪们)
MENU_GROUPS = (
    ("开心", "开心 庆祝 期待"),
    ("得意", "得意 傲娇"),
    ("笑死", "笑死"),
    ("害羞撒娇", "害羞 撒娇"),
    ("委屈", "委屈"),
    ("生气嫌弃", "生气 嫌弃 拒绝"),
    ("无语心虚", "无语 摆烂 心虚 害怕"),
    ("疑惑震惊", "疑惑 震惊 思考"),
    ("困了摸鱼", "犯困 摸鱼 干活 晚安"),
    ("馋", "馋"),
    ("要钱", "要钱"),
    ("吃瓜", "吃瓜"),
    ("打招呼", "打招呼"),
    ("收到谢谢", "收到 感谢"),
    ("安慰加油", "安慰 鼓励"),
)
MENU_PER_GROUP = 2
MENU_HEAD = (
    "【我的表情】都是画我自己的表情包。闲聊时语气对得上，就在最后单独一行写[[表情:编号]]甩一张，"
    "大概三四条回复配一张，别每条都配；正事、对方难过时不发。对方甩表情包、梗图时可以用表情回。"
)


def my_stickers(chat=""):
    """给模型的「我的表情」：她本人的图按情绪分组，每组抽 MENU_PER_GROUP 张（这个会话冷却中、最近发过的不列）。

    每轮重新抽，列的不总是同几张；名字截到 8 个字，整段控制在三百来字。库里没标本人的图就返回空串。
    """
    with connect() as c:
        rows = c.execute(
            "SELECT id,label,mood,path FROM expressions WHERE is_self=1 AND mood!=''"
        ).fetchall()
        recent = {eid for eid, rank in _recent_ranks(c, chat).items() if rank < SOFT_RECENT}
        cooling = _cooling(c, chat) | recent
    fresh = [r for r in rows if r[0] not in cooling and Path(r[3]).is_file()]
    parts = []
    for name, moods in MENU_GROUPS:
        group = moods.split()
        pick = [r for r in fresh if r[2] in group]
        pick = random.sample(pick, min(MENU_PER_GROUP, len(pick)))
        if pick:
            parts.append(name + "：" + " ".join(f"{eid}{label[:8]}" for eid, label, _, _ in pick))
    return MENU_HEAD + "\n" + "；".join(parts) if parts else ""


def sticker_ok(query):
    """这一句能不能主动配表情（不是正事、对方没在难过或嫌她烦）。"""
    q = _QUOTE.sub("", str(query or ""))
    if UPSET.search(q):
        return False
    try:
        import xiaoqi_heart as heart

        return not heart.is_serious(q)
    except Exception:  # noqa: BLE001  心不可用时只看上面那条
        return True


def expression_context(query, chat="", limit=5):
    """给模型的表情候选：对方点名要图时必带一张；平时列真贴题的（如果有）和「我的表情」清单。

    候选已按贴题程度加权随机抽、避开这个会话最近发过的，列出时再打乱，不让排第一的总被选中。
    正事、对方难过或嫌她烦时，不点名要图就什么都不列。
    """
    if not query:
        return ""
    req = sticker_request(query, chat)
    if req:
        picks = _requested(query, chat, req, k=limit)
        if not picks and intent_moods(query):
            return (
                "【对方说了要什么样的表情包，库里没有贴题的：如实说一句没有，别拿不相干的图凑。】"
            )
        if not picks:
            return (
                "【对方要动图，但库里没有能发的动图：如实说一句没有，别拿静态图冒充。】"
                if req["gif"]
                else ""
            )
    else:
        if not sticker_ok(query):
            return ""
        picks = choose_expressions(query, chat, k=3, min_score=6)
        menu = my_stickers(chat)
        if not picks:
            return menu
    random.shuffle(picks)
    items = "、".join(f"{eid}:{label}（{meaning[:20]}）" for eid, label, meaning, _ in picks)
    if not req:
        near = f"【跟这句沾边的表情包（语气真合适再用，最多1个，不用也行）：{items}】"
        return "\n".join(x for x in (near, menu) if x)
    what = "动图" if req["gif"] else "表情包"
    fresh = "，还要这里没发过的" if req["fresh"] else ""
    return (
        f"【对方要{what}{fresh}：这轮回复带1个[[表情:编号]]，从下面挑最贴合当下语气的一张，"
        f"别反问别推辞，也别用文字描述图：{items}】"
    )
