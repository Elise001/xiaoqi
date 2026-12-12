"""Message classification without WeChat or model I/O."""

import re
import xiaoqi_identity as identity


def clean_text(s):
    s = re.sub(r"(?i)https?://\S+", "", str(s))
    return s.strip()[:1000]


def parse_group_message(content):
    # Some WeChatDB group messages begin with an ID prefix (wxid_... or custom ID).
    return re.sub(
        r"^(?:wxid_[A-Za-z0-9_-]+|[A-Za-z0-9_-]{3,}(?:@stranger)?)\s*[:：]\s*\n?",
        "",
        str(content or ""),
    ).strip()


def is_news_command(content):
    """Only classify the current raw user message, never accumulated chat context."""
    body = identity.strip_address(parse_group_message(content))
    body = re.sub(r"[\s。！!？?～~]+$", "", body).strip()
    return bool(
        re.fullmatch(
            r"(?:新闻|今日新闻|每日新闻|今日要闻|今天(?:有|都)什么新闻|今天的新闻|"
            r"(?:播报|说说|讲讲)(?:一下)?(?:今天|今日)的?新闻)",
            body,
        )
    )


_NO_VOICE = re.compile(
    r"发文字|打字|文字回复|文字回|用文字|别发语音|不要发语音|别说|不要语音|关(?:闭|掉)语音"
)
# 引用块（「引用 大肥鱼：“[语音]”」）和 [语音] 这类占位不是他说的话
_NOT_SAID = re.compile(r"「引用.*?」|\[[^\[\]]{1,12}\]", re.S)
# 动词得是独立的一个词，不是"引用""转发""撤回""原来"的后半截；和"语音"之间最多隔个量词、时长
_GAP = r"(?:一?[个段条句声]|几句)?(?:\d+\s*秒(?:左右|钟)?的?)?"
_VOICE = re.compile(
    r"(?<![引使作费有没采利借应通常适试调运信实占享套动不])用(?:你的)?(?:语音|声音)|"
    rf"(?<![出头开批收散蒸爆激引打沙转])发{_GAP}(?:语音|音频)|"
    rf"(?<![原后起出本过回看将未近从向进下上])来{_GAP}(?:语音|音频)|"
    rf"(?<![这来收撤退返挽驳])回{_GAP}(?:语音|音频)|"
    rf"(?<![记目收抄])录{_GAP}(?:语音|音频)|"
    r"(?:语音|声音)(?:回|说|讲|聊)|"
    r"别打字|不要打字|用嘴说|亲口说|说句话|发个声|开麦|连麦|"
    r"(?:模仿|(?<![引使作费有没采利借应通常适试调运信实占享套动不])用)[^，,。！!？?]{0,8}"
    r"(?:小叽|小柒|大肥鱼|天使心)[^，,。！!？?]{0,8}(?:声音|说话|语音)|"
    r"(?:唱|哼)(?:一?[首段句个]|两句|几句)?(?:歌|儿歌|童谣|小曲)(?!模块|功能|的)|"
    r"(?:唱|哼)(?:一?[首段句个]|两句|几句)|"
    r"voice\s*(?:reply|message)",
    re.I,
)


def wants_voice(text):
    """这句是不是在要她发语音。只看他自己打的字，引用的那条语音不算。"""
    text = _NOT_SAID.sub(" ", str(text or ""))
    return not _NO_VOICE.search(text) and bool(_VOICE.search(text))


def message_media_type(m):
    """WeChatDB may expose either numeric local_type or Chinese type labels."""
    for field in ("local_type", "type", "msg_type", "message_type"):
        value = m.get(field)
        if value is None:
            continue
        label = str(value).strip().lower()
        if label in ("3", "图片", "图像", "image", "photo", "picture"):
            return 3
        if label in ("43", "视频", "video", "短视频"):
            return 43
        if label in ("47", "11000", "动画表情", "表情", "sticker", "emotion"):
            return 47
    return 0
