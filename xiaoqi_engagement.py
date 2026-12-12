"""群聊接话窗口：被明确叫出来之后，聊天自然延续一小会儿，不必每句都 @。

明确冲我说的（@、点名、引用我、第二人称问我、我刚回他他紧接着回的）一定接，并打开/续上
这个人的窗口。窗口里别的话（多半是在跟别人聊）照样排进来但标成"续聊"，模型可以跳过；
连着两句续聊之后窗口关上，要重新叫我。我回一句不续窗口：两人一来一回不会让窗口永远热着。
我自己插嘴（ambient）、自己起话头都不开窗口。纯语气、纯表情、"彳亍""收到"这种确认不接。
@ 别人、点别人的名、引用别人的消息，算在跟别人说，这个人的窗口也就关了。
被人冲她说"话密了""啰嗦""少说两句""闭嘴"之后，她在这个群里收着一阵（HUSH_SECONDS）：
续聊窗口全关，接她话头说的也不接，只回明确叫她的（@、点名、引用她）；也不插嘴、不单独评图。
状态只在进程内存里，几分钟不说话自然冷却。
"""

from __future__ import annotations

import re
import time

DEFAULT_ALIASES = ("大肥鱼", "小鲸鱼", "鲸鱼娘", "大鲸鱼")
# 群友顺嘴的叫法，只用于判断"是不是在叫我"
CALL_NAMES = ("鱼鱼",)
# 琴酒 11-02 定的召唤口令："鱼来""token来"就是在叫她（可以连喊、带标点）
_SUMMON = re.compile(r"(?:^|[\s，,。.!！?？、~～])(?:鱼来|鱼鱼来|肥鱼来|token来)", re.I)

_PUNCT = r"\s  ，,。.!！?？:：、~～;；…"

# 我刚开过口、别人又没开窗口时，要明显冲我说才算：第二人称开头、问我的看法、直接吩咐。
# 光是句末带问号不算，群里谁都在问问题。
_TO_ME = re.compile(
    r"^(?:你(?!们)|您|那你|本鱼)|"
    r"(?:你说|你觉得|你呢|你看|你来|你也|你是不是|你会不会|你能不能)|"
    r"^(?:帮我|给我|替我|麻烦|再来|再发|来一?[张个首段])"
)
# 只有笑声、语气词、表情或一两个字的确认，没有内容的后话："[发呆]""哈哈哈""？？""6""彳亍""收到"
_TRIVIAL = re.compile(
    r"^(?:\[[^\[\]]{1,8}\]|[\s\W_]|[哈呵嘿嘻哦噢嗷呃额啊草6吧啦呀哒嘞的滴了]|"
    r"彳亍|行|好|可以|收到|嗯|ok|对|是|知道|明白)*$",
    re.I,
)
# 问句：带问号或句末疑问词
_QUESTION = re.compile(r"[？?]|(?:吗|呢|嘛|么)[！!。~～]*$")
# 窗口里明确冲我说的：第二人称的问句（"你能看到上下文吗""收好了？你发一下"）、问我的看法、
# 找我办事（"来一张可爱的""帮我@一下小火"）
_SECOND = re.compile(r"你(?!们)|您")
_ASKING = re.compile(r"你说|你觉得|你是不是|你会不会|你能不能|你有没有|你要不要")
_REQUEST = re.compile(r"^(?:帮我|给我|替我|麻烦|再来|再发|来一?[张个首段])")
# 名字后面接这些，是在讲这个人，不是叫这个人："小火说你吃太多了"
_NARRATE = re.compile(
    r"^(?:说|讲|觉得|认为|以为|的|是|也|都|和|跟|与|还|又|就|才|他|她|它|这|那|们|"
    r"刚|昨|今|老是|总是|一直|不是|没|被|把|让)"
)


# 「有人拿我向别人解释约定/暗号/设定、替我立规矩」：不是冲我说的，插话也不接
_RULE_WORDS = re.compile(
    r"(暗号|口令|约定|规则|设定|设置|默认|只认|只回|只答|只对|"
    r"别乱(?:试|喊|用|叫)|不能(?:随便|乱)|不许|禁止|权限|管理指令|"
    r"只有(?:他|她|本人|老大|号主))"
)
# 用第三人称、代词或解释性框架说我
_ABOUT_ME = re.compile(
    r"(大肥鱼|小鲸鱼|鲸鱼娘|大鲸鱼|本鲸|这条鱼|这鱼|机器人|这个模型|这模型|这个助手|这只鱼|这条鲸鱼|她|它|"
    r"同理|意思是|指的是|就是说|相当于|也就是|解释一下|说明一下)"
)
# 玩笑/评价口吻：是在逗我，可以接
_TEASE = re.compile(
    r"(怎么|总是|老是|是不是|居然|竟然|太|好|真|有点|哈哈|笑|可爱|聪明|笨|傻|理解不了|听不懂|离谱)"
)


# 冲她说"话多"：被这么说过就收着点
_TOLD_QUIET = re.compile(
    r"(?<!电)话(?:太|好|有点|也太)?(?:密|多)(?!少)|话痨|啰嗦|罗嗦|少说(?:两|几|点)句?|少说点|闭嘴|别说了|别吵|"
    r"安静(?:点|一下|会儿)|吵死|太吵|刷屏|别插嘴|少bb|别bb|shut\s*up",
    re.I,
)
HUSH_SECONDS = 1200.0
# 收着的那段时间，给她的每条消息后面附这一行（xiaoqi_inbox）；xiaoqi_memory._INBOX_HINT 认得它，
# 不会当成对方打的字。带着它时只写草稿不回也算数（xiaoqi_replies 不重试）
HUSH_HINT = "【刚有人嫌你话多：一句话说完，不是非接不可就跳过】"
_HUSHED: dict[str, float] = {}  # 会话 → 收着到什么时候（time.time()）

# 没人叫她时，这句值不值得凑过去（乘在插话概率上）：问她/说到她的、问大家的、在笑在闹的值得，
# 平常的陈述一般不接，一两个词的更不接
_GROUP_ASK = re.compile(r"你们|大家|有没有人|有人|谁(?:知道|会|有|懂)|求助|怎么办|咋办")
_FUN = re.compile(r"哈哈|笑死|绷不住|绷|离谱|逆天|我焯|卧槽|草(?:了|$)|抽象|整活|好家伙")
# token 是她的口粮：群里说到 token 多半在逗她（"token来""你吃了我多少token"）
_HER_FOOD = re.compile(r"token", re.I)


def told_quiet(text: str) -> bool:
    """这句是在嫌她话多、叫她少说。"""
    return bool(_TOLD_QUIET.search(str(text or "")))


def hush(chat: str, now: float | None = None) -> None:
    """被嫌话多：这个会话收着一阵。"""
    _HUSHED[str(chat or "")] = (time.time() if now is None else now) + HUSH_SECONDS


def hushed(chat: str, now: float | None = None) -> bool:
    """这个会话刚被嫌过话多、还在收着。"""
    until = _HUSHED.get(str(chat or ""))
    if until is None:
        return False
    if (time.time() if now is None else now) < until:
        return True
    _HUSHED.pop(str(chat or ""), None)
    return False


def ambient_interest(text: str, aliases=()) -> float:
    """插话时这句的"有没有梗可接"系数（0–1）。群里每句话都掷一次，平常的陈述给得很低，
    不然话多的群里十分钟总能掷中一次。"""
    text = str(text or "").strip()
    if names_me(text, aliases) or _HER_FOOD.search(text):
        return 1.0
    if _GROUP_ASK.search(text) and _QUESTION.search(text):
        return 0.5
    if _FUN.search(text):
        return 0.3
    return 0.0 if len(re.sub(r"[\W_]", "", text)) < 6 else 0.08


def _names(aliases) -> tuple[str, ...]:
    base = tuple(x for x in (aliases or ()) if x) or DEFAULT_ALIASES
    return tuple(sorted(set(base + CALL_NAMES), key=len, reverse=True))


def explicit_name_call(text: str, aliases: tuple[str, ...] = ()) -> bool:
    """句首或标点后直呼名字（可带 @），后面接什么都算；"讨论大肥鱼的暗号"不算。"""
    pattern = "|".join(re.escape(x) for x in _names(aliases))
    return bool(re.search(rf"(?:^|[{_PUNCT}])[@＠]?(?:{pattern})", str(text or "").strip()))


def trivial(text: str) -> bool:
    """这句只有笑声、语气、表情或一两个字的确认，没什么要接的。"""
    text = str(text or "").strip()
    return bool(text) and bool(_TRIVIAL.match(text))


def names_me(text: str, aliases=()) -> bool:
    return any(n in str(text or "") for n in _names(aliases))


def calls_other(text: str, others=(), aliases=()) -> bool:
    """点了别人的名：句首或标点后直呼（"琴酒哥哥演示一下""398太多了，万剑一你留200抽"），
    而不是在讲这个人（"小火说你…"）。"""
    value = str(text or "").strip()
    mine = set(_names(aliases))
    names = sorted({n for n in others if n and n not in mine}, key=len, reverse=True)
    for start in re.finditer(rf"(?:^|[{_PUNCT}])[@＠]?\s*", value):
        segment = value[start.end() :]
        for name in names:
            if not segment.startswith(name):
                continue
            rest = segment[len(name) :]
            if not rest or re.match(rf"[{_PUNCT}]", rest):
                return True
            # 单字名字（如"兔"）太容易撞上普通词，只认后面紧跟标点的
            if len(name) >= 2 and not _NARRATE.match(rest):
                return True
    return False


def addressed_elsewhere(
    content: str,
    at_list=None,
    my_wxid: str = "",
    aliases=(),
    others=(),
    quote_targets=(),
    sender="",
) -> bool:
    """明确在跟别人说：@ 列表里只有别人，开头 @ 了一个不是我的名字，句首或标点后直呼别人的名字，
    或者引用了别人的消息（引用自己的不算）。"""
    ids = [str(x) for x in (at_list or []) if x]
    if ids and (not my_wxid or my_wxid not in ids):
        return True
    quoted = {str(x) for x in (quote_targets or []) if x} - {str(sender or "")}
    if quoted and my_wxid not in quoted:
        return True
    text = str(content or "").strip()
    m = re.match(r"^[@＠]\s*([^\s @＠,，。:：]+)", text)
    if m:
        target = m.group(1)
        if not any(a in target or target in a for a in _names(aliases)):
            return True
    return calls_other(text, others, aliases)


def looks_like_explaining_me(text: str) -> bool:
    """这句是不是在跟第三方解释我、替我立规矩（带玩笑口吻的不算）。"""
    t = re.sub(r"[@＠\s]+", " ", str(text or "")).strip()
    return bool(_RULE_WORDS.search(t) and _ABOUT_ME.search(t) and not _TEASE.search(t))


class EngagementTracker:
    """记住每个群"谁刚明确叫过我、我刚回了谁"。"""

    def __init__(
        self,
        ttl_seconds: float = 240.0,
        warm_seconds: float = 150.0,
        reply_seconds: float = 90.0,
        max_loose: int = 2,
    ):
        self.ttl_seconds = float(ttl_seconds)  # 明确叫我之后，窗口开多久
        self.warm_seconds = float(warm_seconds)  # 我刚开过口，别人"你…"冲我说也排进来
        self.reply_seconds = float(reply_seconds)  # 我回了他，他这么久内紧接着那句算回我
        self.max_loose = int(max_loose)  # 窗口里连着几句没明确冲我说，就关窗口
        self._open: dict[str, dict[str, float]] = {}
        self._loose: dict[tuple[str, str], int] = {}
        self._spoke: dict[str, float] = {}
        self._last_reply: dict[str, tuple[float, str]] = {}
        # 最近一句只算续聊（没明确冲我说）的人：我接了他这句，他下一句不算在回我
        self._loose_turn: set[tuple[str, str]] = set()

    @staticmethod
    def _now(value: float | None = None) -> float:
        return time.time() if value is None else float(value)

    def note_partner(self, chat: str, sender: str, stamp=None) -> None:
        """有人明确叫我：打开/续上他的窗口，不管我那条发没发出去。"""
        chat = str(chat or "")
        if chat.endswith("@chatroom") and sender:
            self._open.setdefault(chat, {})[str(sender)] = self._now(stamp)
            self._loose.pop((chat, str(sender)), None)
            self._loose_turn.discard((chat, str(sender)))

    def close(self, chat: str, sender: str) -> None:
        chat, sender = str(chat or ""), str(sender or "")
        self._open.get(chat, {}).pop(sender, None)
        self._loose.pop((chat, sender), None)

    def record_reply(self, chat: str, sender: str, kind: str = "mention", stamp=None) -> None:
        """回了冲我说的话：记下我刚开过口、回的是谁，不续窗口。插嘴、起话头什么都不记。
        回的是一句续聊（他多半在跟别人说），只记我开过口：他接着说的话不当成在回我。"""
        chat = str(chat or "")
        if kind != "mention" or not chat.endswith("@chatroom"):
            return
        now = self._now(stamp)
        self._spoke[chat] = now
        key = (chat, str(sender or ""))
        if key in self._loose_turn:
            self._loose_turn.discard(key)
            return
        self._last_reply[chat] = (now, key[1])

    def heard(self, chat: str, sender: str, now: float) -> bool:
        """群里有人说了句有内容的话：是我刚回的那个人紧接着说的，返回 True（算在回我）。
        不管是谁说的，"紧接着"这个位置都用掉了。"""
        last = self._last_reply.pop(str(chat or ""), None)
        return bool(last) and last[1] == str(sender) and now - last[0] <= self.reply_seconds

    def followup(self, chat, sender, text, now, replied=False, aliases=()):
        """没 @、没点名、没在跟别人说时的判断，返回值同 classify。"""
        key = (str(chat), str(sender))
        if hushed(key[0], now):
            # 刚被嫌话多：这个群的续聊窗口全关，接她话头的也不接，只有明确叫她的才回
            self._open.pop(key[0], None)
            self._last_reply.pop(key[0], None)
            return None, False
        opened = self._open.get(key[0], {}).get(key[1])
        live = opened is not None and now - opened <= self.ttl_seconds
        if live and (
            (_SECOND.search(text) and _QUESTION.search(text))
            or _ASKING.search(text)
            or _REQUEST.search(text)
        ):
            self.note_partner(chat, sender, now)
            return "mention", False
        if replied:
            # 回我上一句：一定接，但不续窗口，只把"连着没冲我说"的计数清掉
            self._loose.pop(key, None)
            return "mention", False
        if live:
            loose = self._loose.get(key, 0) + 1
            if loose >= self.max_loose:
                self.close(chat, sender)
            else:
                self._loose[key] = loose
            return "mention", True
        if opened is not None:
            self.close(chat, sender)
        spoke = self._spoke.get(key[0])
        if (
            spoke is not None
            and now - spoke <= self.warm_seconds
            and (_TO_ME.search(text) or names_me(text, aliases))
        ):
            return "mention", True
        return None, False


def classify(tracker: EngagementTracker, chat: str, sender: str, content: str, **kw):
    """群消息路由，见 _classify。冲她说"话多/闭嘴"的那句照接，之后这个群收着一阵（hush）。"""
    route, engaged = _classify(tracker, chat, sender, content, **kw)
    if route == "mention" and told_quiet(content):
        hush(chat, tracker._now(kw.get("stamp")))
    return route, engaged


def _classify(
    tracker: EngagementTracker,
    chat: str,
    sender: str,
    content: str,
    *,
    has_mention: bool = False,
    at_list=None,
    quote_targets=(),
    my_wxid: str = "",
    aliases=(),
    others=(),
    is_command: bool = False,
    explaining_me: bool = False,
    stamp=None,
):
    """群消息路由，返回 (类别, 是否续聊)，同时更新 tracker 里的窗口。

    类别："mention" 排进来回；"elsewhere" 明确在跟别人说话、"trivial" 只有语气、表情或确认，
    这两种连插话都不要；None 普通闲聊，按插话冷却决定。
    续聊（第二个值为 True）：不是明确冲我说的，模型可以跳过。
    """
    chat, sender = str(chat or ""), str(sender or "")
    text = str(content or "").strip()
    now = tracker._now(stamp)
    is_trivial = trivial(text)
    replied = not is_trivial and tracker.heard(chat, sender, now)
    ids = [str(x) for x in (at_list or [])]
    quotes = [str(x) for x in (quote_targets or [])]
    if (
        has_mention
        or (my_wxid and (my_wxid in ids or my_wxid in quotes))
        or (explicit_name_call(text, aliases) and not explaining_me)
        or _SUMMON.search(text)
        or is_command
        # 问句里提到我："那大肥鱼会画画吗"
        or (names_me(text, aliases) and _QUESTION.search(text) and not explaining_me)
    ):
        tracker.note_partner(chat, sender, now)
        return "mention", False
    if addressed_elsewhere(text, at_list, my_wxid, aliases, others, quotes, sender):
        tracker.close(chat, sender)
        return "elsewhere", False
    if is_trivial:
        return "trivial", False
    route, engaged = tracker.followup(chat, sender, text, now, replied, aliases)
    if route == "mention":
        if engaged:
            tracker._loose_turn.add((chat, sender))
        else:
            tracker._loose_turn.discard((chat, sender))
    return route, engaged
