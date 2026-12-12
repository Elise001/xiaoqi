# -*- coding: utf-8 -*-
"""大肥鱼画图、改图（阿里云百炼万相 2.7）。

入口是 command()：认出是不是要画图/改图，找底图，调接口，返回要发的那段回复。
- 画图、改图：wan2.7-image 同步接口（文生图和"图+指令"改图是同一个接口），后台回复线程里等结果，
  下载后随回复一起发（回复里带 [[image:路径]]）。
- 视频不做了（11-01 主人定的）：有人要视频就回一句 NO_VIDEO。
- 底图：引用的那张（jobs.quote_media）、她刚画的那张（本库原图）、会话里最近一张（xiaoqi_tools 去微信里取）。
- 每个作品在库里记着要求、底图来源；发出去后 work_note(路径) 给出记进她聊天原文的那句话。
主人定过：这类特色功能不限次数、不设额度。
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import sqlite3
import time
import urllib.error
import urllib.request
from typing import Any, NamedTuple, Optional

ROOT = Path(__file__).resolve().parent
MEDIA_CACHE_DIR = ROOT / "xiaoqi4_media_cache" / "generated"
DB_PATH = ROOT / "xiaoqi_media_tasks.sqlite3"
SETTINGS_PATH = ROOT / "xiaoqi_final_settings.json"  # 只读 enable_image_gen 开关
CACHE_DAYS = 7  # 生成的图留这么多天（重发/改图只认 30 分钟内的那张）
FOLLOWUP_SECONDS = 1800  # 重发/重画/接着改/"刚才那张"只认这个会话这么久以内的
IMAGE_MODEL = "wan2.7-image"  # 0.2 元/张；1K 改图实测约 7 秒
# 有人要她做视频时回的那句（视频功能已删）
NO_VIDEO = "视频我不做了，这活儿别找我啦"


# ----------------------------------------------------------------------
# 任务库
# ----------------------------------------------------------------------

_SCHEMA = """
CREATE TABLE IF NOT EXISTS media_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT NOT NULL,
    media_type TEXT NOT NULL,
    chat TEXT NOT NULL,
    user_id TEXT NOT NULL,
    request TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT '',
    base_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    result_url TEXT,
    local_path TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""
# media_type 只有 image（10-28~10-30 那几条 video 是删视频前留下的，查询都只认 image）；
# request：对方要的是什么（去掉指令词的原话）；prompt：实际发给模型的提示词；
# source：底图从哪来（「玉玉了发的那张图」，凭空画的为空）；base_path：底图文件（重画用）。
_SCHEMA_READY = set()


def _get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    if str(DB_PATH) not in _SCHEMA_READY:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SCHEMA)
        _SCHEMA_READY.add(str(DB_PATH))
    return conn


@contextmanager
def _db():
    """用完就关的连接：sqlite3 自带的 with 只管提交不管关，Windows 上文件会一直被占着。"""
    conn = _get_db()
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def _now_str(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))


def _age_seconds(stamp: str) -> float:
    try:
        return time.time() - time.mktime(time.strptime(stamp, "%Y-%m-%d %H:%M:%S"))
    except (TypeError, ValueError):
        return 0.0


def _record(chat, user_id, model, request, prompt, source, base_path, **fields):
    now = _now_str()
    row = {
        "chat": chat,
        "user_id": user_id,
        "media_type": "image",
        "model": model,
        "request": request,
        "prompt": prompt,
        "source": source,
        "base_path": str(base_path or ""),
        "created_at": now,
        "updated_at": now,
        **fields,
    }
    with _db() as conn:
        conn.execute(
            "INSERT INTO media_tasks(%s) VALUES (%s)" % (",".join(row), ",".join("?" * len(row))),
            list(row.values()),
        )


def latest_work(chat: str) -> Optional[sqlite3.Row]:
    """这个会话 FOLLOWUP_SECONDS 内她最近画成的一张图（文件还在的），没有返回 None。"""
    with _db() as conn:
        row = conn.execute(
            "SELECT * FROM media_tasks WHERE chat=? AND media_type='image' AND status='SUCCEEDED'"
            " AND local_path IS NOT NULL ORDER BY id DESC LIMIT 1",
            (str(chat),),
        ).fetchone()
    if not row or not Path(row["local_path"]).is_file():
        return None
    return row if _age_seconds(row["updated_at"]) <= FOLLOWUP_SECONDS else None


def recorded_attachment(chat, kind, path):
    """发送队列里的作品路径须能对应到本会话成功生成的同类型作品。"""
    media_type = "image" if kind == "image" else "video"
    with _db() as conn:
        return (
            conn.execute(
                "SELECT 1 FROM media_tasks WHERE chat=? AND media_type=? AND status='SUCCEEDED' "
                "AND local_path=? LIMIT 1",
                (chat, media_type, path),
            ).fetchone()
            is not None
        )


def work_note(path) -> Optional[str]:
    """她发出去的图要记进聊天原文的那句话（C5 作品记账），不是她画的图返回 None。

    例：[我画了一张图：我坐在电脑前回你消息]、[我改了一张图：玉玉了发的那张图，背景换成海边]。
    """
    with _db() as conn:
        row = conn.execute(
            "SELECT request,source FROM media_tasks WHERE local_path=? AND media_type='image'"
            " ORDER BY id DESC LIMIT 1",
            (str(path),),
        ).fetchone()
    if not row:
        return None
    what = _her_words(row["request"], 40, whole=True)
    if row["source"]:
        return f"[我改了一张图：{row['source']}，{what or '换了个样子'}]"
    return f"[我画了一张图：{what or '随手画的'}]"


# ----------------------------------------------------------------------
# 百炼接口
# ----------------------------------------------------------------------


class MediaError(RuntimeError):
    """百炼返回的错误：code 是接口的错误码（网络问题记 Network），message 原文只进日志。"""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}"[:300])
        self.code = str(code or "Unknown")

    @property
    def blocked(self) -> bool:
        """内容审核没过（提示词或图）：换个说法才行，重试没用。"""
        return "Inspection" in self.code or "Infringement" in self.code

    @property
    def retryable(self) -> bool:
        return self.code == "Network" or self.code.startswith(
            ("Throttling", "InternalError", "ServiceUnavailable", "RequestTimeOut", "HTTP5")
        )


def _data_url(path) -> str:
    """底图 → data URL：取第一帧、去透明通道（接口不收透明 PNG），边长放进 [240, 2048]。"""
    from PIL import Image

    with Image.open(path) as im:
        im.seek(0)
        rgba = im.convert("RGBA")
    rgb = Image.new("RGB", rgba.size, "white")
    rgb.paste(rgba, mask=rgba.getchannel("A"))
    w, h = rgb.size
    scale = min(2048 / max(w, h), 1.0) if min(w, h) >= 240 else 240 / min(w, h)
    if scale != 1.0:
        rgb = rgb.resize((max(1, round(w * scale)), max(1, round(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    rgb.save(buf, "JPEG", quality=92)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


class Bailian:
    """阿里云百炼 DashScope（北京），复用 DASHSCOPE_API_KEY（launcher 从 private/secrets.json 读进环境变量）。"""

    BASE = "https://dashscope.aliyuncs.com/api/v1"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or os.environ.get("DASHSCOPE_API_KEY")
        if not self.api_key:
            raise MediaError("NoApiKey", "未配置 DASHSCOPE_API_KEY")

    def _once(self, path: str, body: dict, timeout: float) -> dict:
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(self.BASE + path, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                res = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "ignore")
            try:
                err = json.loads(raw)
            except ValueError:
                err = {}
            code = err.get("code") or ("HTTP5xx" if e.code >= 500 else f"HTTP{e.code}")
            raise MediaError(code, err.get("message") or raw[:200]) from e
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise MediaError("Network", str(e)) from e
        if res.get("code"):
            raise MediaError(res["code"], res.get("message", ""))
        return res

    def _call(self, path: str, body: dict, timeout: float = 60) -> dict:
        """一次请求；限流、服务端错误、网络抖动隔 3 秒再试一次。"""
        try:
            return self._once(path, body, timeout)
        except MediaError as ex:
            if not ex.retryable:
                raise
            print("百炼请求重试一次:", ex.code, flush=True)
            time.sleep(3)
            return self._once(path, body, timeout)

    def image(self, prompt: str, images=()) -> str:
        """文生图（images 为空）或在这几张图上按指令改/参考生成，返回结果图 URL（24 小时有效）。"""
        content = [{"image": _data_url(p)} for p in images] + [{"text": prompt}]
        res = self._call(
            "/services/aigc/multimodal-generation/generation",
            {
                "model": IMAGE_MODEL,
                "input": {"messages": [{"role": "user", "content": content}]},
                "parameters": {"size": "1K", "n": 1, "watermark": False},
            },
            timeout=150,
        )
        for choice in (res.get("output") or {}).get("choices") or []:
            for part in (choice.get("message") or {}).get("content") or []:
                if part.get("image"):
                    return part["image"]
        raise MediaError("NoImage", json.dumps(res, ensure_ascii=False)[:200])


def download_file(url: str, suffix: str = ".png") -> Path:
    """下载生成的图到 media_cache/generated；顺手删掉 CACHE_DAYS 天前的旧文件。"""
    from xiaoqi_media import prune_files

    name = f"{int(time.time())}_{hashlib.md5(url.encode('utf-8')).hexdigest()[:8]}{suffix}"
    MEDIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    prune_files(MEDIA_CACHE_DIR, CACHE_DAYS)
    out_path = MEDIA_CACHE_DIR / name
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        out_path.write_bytes(resp.read())
    return out_path


# ----------------------------------------------------------------------
# 提示词：画她自己时带上外形锚点；改图里"你"就是图里那个女孩
# ----------------------------------------------------------------------

# 大肥鱼/小鲸鱼拟人形象（10-29 老大定的：二次元可爱小女孩，参考网红 DeepSeek 萌娘）
PERSONA_VISUAL_ANCHOR = (
    "二次元Q版萌系可爱小女孩（网红DeepSeek萌娘拟人风格），"
    "蓝白渐变齐肩短发，头戴软萌可爱的小鲸鱼发饰或小鲸鱼兜帽，清澈灵动的海蓝色大眼睛，"
    "微红软萌脸颊，身着带科技与海洋元素的蓝白配色软萌宽松卫衣，"
    "身旁常伴随一只圆滚滚、软软糯糯的半透明浅蓝色Q版小鲸鱼吉祥物，"
    "精致细腻的二次元日漫插画风格，色彩明亮治愈，温暖光影"
)
# 要画的是她本人："你""你自己""大肥鱼"……（"给你画""帮你"里的"你"不算）
_ABOUT_HER = re.compile(
    r"(?<![给帮替为])你(?!们|家|见过|看过|想|喜欢|觉得)|自己|本人|大肥鱼|小鲸鱼|鲸鱼娘|本鱼|deepseek",
    re.I,
)

_REWRITE = {
    "image": "把对方的画图要求写成一段给文生图模型的画面描述（100字以内）：主体、动作、场景、光影、画风写清楚；"
    "对方没指定画风就用精致的二次元日漫插画风格。",
    "edit": "对方要在一张现成的图上改东西。把要求写成一句给图像编辑模型的指令（60字以内）："
    "只说图里哪里改、改成什么样，最后加一句“其余内容和画风保持不变”。",
}


def rewrite_prompt(client: Any, kind: str, request: str, hers: bool = False) -> str:
    """把对方的话改写成给万相的提示词。kind 见 _REWRITE；hers：底图里画的是她自己。

    没有模型或模型出错就按规则拼：画她自己补外形锚点，图里的"你"改成"图中的女孩"。
    """
    request = request.strip()
    if kind == "image":
        # 只在对方要画她本人时给外形，不然模型会把她塞进「画一条小蓝鲸」这种画面里
        her_note = (
            f"对方要画的“你”是大肥鱼本人（也叫小鲸鱼），角色必须是：{PERSONA_VISUAL_ANCHOR}，作为画面第一主角。"
            if _ABOUT_HER.search(request)
            else ""
        )
    else:
        her_note = (
            "图里的女孩就是你（大肥鱼）：对方说的“你”指的就是图里这个女孩，写成“图中的女孩”。"
            f"要求把她改回本来的样子时，她的样子是：{PERSONA_VISUAL_ANCHOR}。"
            if hers
            else ""
        )
    if client:
        try:
            import xiaoqi_common as common

            res = client.chat.completions.create(
                model=common.chat_model(),
                messages=[
                    {
                        "role": "system",
                        "content": "你是 AI 绘画的提示词助手。"
                        + _REWRITE[kind]
                        + her_note
                        + "只输出提示词本身，不要解释。",
                    },
                    {"role": "user", "content": f"对方的要求：{request or '（没提具体要求）'}"},
                ],
                temperature=0.7,
                max_tokens=240,
                extra_body={"thinking": {"type": "disabled"}},
            )
            text = (res.choices[0].message.content or "").strip()
            if len(text) >= 4:
                return text
        except Exception as ex:
            print("提示词改写跳过，按原话用:", type(ex).__name__, str(ex)[:80], flush=True)
    if kind == "image":
        return f"{request}，{PERSONA_VISUAL_ANCHOR}" if _ABOUT_HER.search(request) else request
    if hers:
        request = re.sub(r"你的?", "图中的女孩", request)
    return f"{request}，其余内容和画风保持不变"


# ----------------------------------------------------------------------
# 发图时配的那句话
# ----------------------------------------------------------------------

_CAPTION_POOL = {
    "image": (
        "{s}，来了",
        "照你说的画了：{s}",
        "{s}，看看像不像",
        "交作业，{s}",
        "{s}，这张我自己挺满意",
        "画完了，{s}",
    ),
    "edit": (
        "改完了，你看这回对不对",
        "照你说的又改了一版",
        "重新调过了，再瞅瞅",
        "{s}，改好了",
        "按你的意思弄了：{s}",
    ),
}
_CAPTION_WHAT = {
    "image": "刚按对方的要求画好了一张图，图会紧跟着这句话发出去。写一句发图时随口说的话",
    "edit": "刚照对方的意思把{src}改好了一版，图会紧跟着这句话发出去。写一句发图时随口说的话",
}


def _her_words(request: str, limit: int = 16, whole: bool = False) -> str:
    """对方的话换成她的口吻：「你坐在电脑前回我消息」→「我坐在电脑前回你消息」。

    配文只要第一句当主语；作品记账（whole）留整句。
    """
    s = re.sub(r"\s+", " ", str(request or "").strip())
    if not whole:
        s = re.split(r"[，,。；;！!？?]", s)[0]
    return s.replace("你", "\0").replace("我", "你").replace("\0", "我")[:limit]


def media_caption(client: Any, request: str, kind: str = "image", source: str = "") -> str:
    """发图时配的一句话：让模型按大肥鱼的口气现说一句，失败就从短句池里挑。kind 是 image/edit。"""
    if client:
        import xiaoqi_common as common

        src = source or "那张图"
        try:
            res = client.chat.completions.create(
                **common.chat_request_options(),
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是微信群里的大肥鱼，一条嘴贫又可爱的鲸鱼娘，画画是你自己的本事。"
                            f"你{_CAPTION_WHAT[kind].format(src=src)}：8到25个字，口语，可以调侃要求里的某个细节；"
                            "你没看过成品，只说要求里写了的，别编画面里的人是谁、长什么样、哪里没画好；"
                            "不加引号、emoji或[表情]，别说“画好啦”“搞定”“给你瞧瞧本鱼的手艺”这种套话。只输出这一句。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"对方的要求：{request[:120] or '（没提具体要求，你自由发挥）'}",
                    },
                ],
                max_tokens=60,
            )
            line = (res.choices[0].message.content or "").strip().splitlines()
            line = line[0].strip().strip('"“”「」') if line else ""
            if 2 <= len(line) <= 40:
                return line
        except Exception as ex:
            print("配图文案跳过:", type(ex).__name__, str(ex)[:80], flush=True)
    s = _her_words(request)
    pool = [p for p in _CAPTION_POOL[kind] if s or "{s}" not in p]
    return random.choice(pool).format(s=s)


_FAIL_LINES = {
    "blocked": ("这个过不了审，换个说法我再试", "审核那关没过去，换个内容吧"),
    "image": ("画到一半卡住了，等会儿再叫我画", "这张没画出来，过会儿再试试"),
    # 百炼账户欠费（Arrearage）：重试没用，得有人去充值
    "arrears": ("画画那边的账户欠费了，得老大去充一下才能接着画",),
}


def _fail(kind: str, ex: Exception) -> str:
    print(f"万相{kind}失败:", type(ex).__name__, str(ex)[:200], flush=True)
    code = ex.code if isinstance(ex, MediaError) else ""
    if code == "Arrearage":
        return _FAIL_LINES["arrears"][0]
    return random.choice(
        _FAIL_LINES["blocked" if isinstance(ex, MediaError) and ex.blocked else kind]
    )


# ----------------------------------------------------------------------
# 意图识别
# ----------------------------------------------------------------------


def clean_media_input(text: str) -> str:
    """去掉包装：引用块、程序加的【…】标签、wxid 前缀、昵称前缀、@，合成一行。"""
    s = str(text or "").strip()
    if "<appmsg>" in s and "<title>" in s:
        tm = re.search(r"<title>(.*?)</title>", s, re.DOTALL)
        if tm:
            import html

            s = html.unescape(tm.group(1)).strip()
    s = re.sub(r"【.*?】", "", s).strip()
    s = re.sub(r"\n?「引用.*?」", "", s, flags=re.DOTALL).strip()
    s = re.sub(r"^(?:wxid_[A-Za-z0-9_\-]+|[A-Za-z0-9_\-]{5,})[:：\s]*\n?", "", s).strip()
    for _ in range(3):
        before = s
        s = re.sub(
            r"^(?:用户|好友|群成员|对方|某人|小柒|大肥鱼|小鲸鱼|system|assistant|user|老大|琴酒|小火|大火|黑火|沐|兔)[:：]\s*",
            "",
            s,
        ).strip()
        if s == before:
            break
    s = re.sub(r"@(?:大肥鱼|小柒|小叽|小鲸鱼|天使心|琴酒|老大|\S+)[\s\u2005\u00a0]*", "", s).strip()
    s = re.sub(r"wxid_[a-zA-Z0-9_-]+[:：\s]*", "", s).strip()
    return " ".join(ln.strip() for ln in s.splitlines() if ln.strip())


class Intent(NamedTuple):
    action: str  # image 画图 / edit 改图 / redo 照上张再画 / resend 重发上张 / video 要视频(不做)
    prompt: str  # 对方要的内容（去掉了指令词和"以这张图为基础"这类话）；resend 时是那张图的路径
    base: str = ""  # 底图：quote 引用的那张 / mine 她刚画的 / latest 会话里最近一张；空=凭空画


# 量词：一张/两张/张/一段/几个…，后面还可以跟「5秒的」
_QUANTITY_PAT = (
    r"(?:\s*(?:[一两几]?(?:个|只|张|幅|段|条|支|部|副)|两|几)\s*)?"
    r"(?:\s*(?:\d+|几|两)\s*(?:秒|秒钟)(?:的)?)?"
)
# 「动图」不算视频：群里说「来张动图」是要表情包
_VID_NOUNS = r"(?:短视频|小视频|动态视频|视频|短片|录像)"
_IMG_NOUNS = r"(?:图片|照片|图|画|壁纸|头像|插画)"
_NAMES = r"^(?:(?:大肥鱼|小鲸鱼|鲸鱼娘|本鱼|小七|小叽)[，,：:\s]*)?"
_LEAD = _NAMES + r"(?:继续|再|那|就)?\s*(?:请?帮我?|给我|替我)?\s*"
# 「画」后面接这些是在聊画面/画风，不是让她画
_DRAW = r"画(?![面风质饼师家展技册廊工的])"
_IMG_TRIGGERS = [
    re.compile(
        _LEAD
        + r"(?:画|生成|做|来|生|创作)"
        + _QUANTITY_PAT
        + r"\s*"
        + _IMG_NOUNS
        + r"(?:吧|呗|呀|啦|哈)?[，,：:\s]*(.+)$",
        re.I,
    ),
    re.compile(_LEAD + _DRAW + _QUANTITY_PAT + r"\s*(?:吧|呗|呀|啦|哈)?\s*(.+)$", re.I),
    re.compile(
        _LEAD
        + r"(?:画图|画画|生张图|来张图|来张照片|生成图|生图|创作图片)(?:吧|呗|呀|啦|哈)?[，,：:\s]*(.+)$",
        re.I,
    ),
]
# 要视频（她不做了，认出来好回一句，别当成改图去改）：动词+（量词）+视频；「做成/变成视频」；「让它动起来」
_VID_TRIGGER = re.compile(
    r"(?:做成|变成|转成|拍成|弄成|整成|生成|创作|拍|做|录|整|弄|来|出|搞)"
    + _QUANTITY_PAT
    + r"\s*"
    + _VID_NOUNS
    + r"(?:吧|呗|呀|啦|哈|看)?"
    r"|(?:让|叫|使)(?:它|她|他|这张图?|那张图?|图|画面|这个|图里的?[^，,。？?！!]{0,6}?)动(?:起来|一动|一下)"
    r"|^动(?:起来|一动|一下)$"
)
# 底图：她自己刚画的 / 泛指刚才那张（谁发的都行）
_MINE_REF = re.compile(
    r"你(?:刚才?|之前|上次)?(?:画|生成|做)的|你(?:刚才?)?的(?:那张|这张)?(?:图|画)|刚才?(?:画|生成)的"
)
_ANY_REF = re.compile(
    r"(?:这|那|上一?)[张幅]|这个图|刚才(?:那|的)|上面(?:那|的)|(?:图片?|照片|画)(?:为基础|为底|做底)"
    r"|(?:让|叫|使|把|给)它"
)
# "以你刚才那张图为基础""用这张图""把它"这类说明底图的话，从提示词里去掉
# 「图里的猫」「画一张」「画面」里的图/画不是在指那张图
_PIC = r"(?:图片|照片|图|画)(?![里中上一个张只幅成面风])"
_REF_NOUN = (
    r"(?:(?:你?(?:刚才?|之前|上次)?(?:画|生成|做)的|刚才|上面|之前)\s*(?:的|那|这)?\s*[张幅个]?\s*"
    + _PIC
    + r"|(?:这|那|上一?)\s*[张幅个]\s*(?:"
    + _PIC
    + r")?|(?:这个|那个)?\s*"
    + _PIC
    + r")"
)
_REF_CLAUSE = re.compile(
    r"(?:以|用|拿|基于|照着?|根据|把|将)\s*(?:"
    + _REF_NOUN
    + r"|它|她)\s*(?:为基础|为底|做底|做参考)?"
    r"|" + _REF_NOUN + r"\s*(?:为基础|为底|做底)"
)
_FREE = re.compile(r"^(?:自由发挥|看着办|随便|随意|你看着来|它|她|他|吧|继续)?$")
# 改图：在一张现成的图上换/加/去
_EDIT_LEADERS = [
    re.compile(r"^(?:不对|不行|不好看|不是这样|不够|别这样)[，,。\s]*(.+)$", re.I),
    re.compile(r"^(?:把|将)?(.+?)(?:换成|改成|变成|调成|替换成|P成|p成)(.+)$", re.I),
    re.compile(r"^(?:给|帮)(?:她|他|它|图里的?\S{0,4}|这张图?)(?:加|戴|换|穿|画|P|p)(.+)$", re.I),
    re.compile(
        r"^(?:换个|换一个|换种|换一种)(?:背景|颜色|发型|衣服|表情|动作|姿势|场景)(.*)$", re.I
    ),
    re.compile(r"^(?:加上|增加|再加个?|带上|添加)(.+)$", re.I),
    re.compile(r"^(?:去掉|删掉|抠掉|不要|别要)(.+)$", re.I),
    re.compile(r"^(?:把|将)(.+?)(?:去掉|删掉|抠掉|擦掉|拿掉|P掉|p掉)吧?$", re.I),
    re.compile(r"^(?:你?的?形象|自身形象|自身|人设)?(?:应该|要|得)(?:是|带|改成|有)(.+)$", re.I),
    re.compile(r"^参考(.+?)(?:重新?画|重画|画)?$", re.I),
    re.compile(r"^(?:重新画|重画|再画一张|重新来一张)[，,：:\s]*(.+)$", re.I),
]
# 没引用、没说哪张图时，接着改她刚画的那张还得有这些改图的词，免得「不对，今天星期三」也去改图
_EDIT_CLUES = re.compile(
    r"形象|小女孩|女孩|少女|二次元|动漫|deepseek|小红书|换成|改成|去掉|删掉|加上|带上|增加|不要|别要|应该是|要像|参考|"
    r"重新画|重画|背景|风格|画风|衣服|头发|发型|光影|颜色|白天|黑夜|可爱|键盘|姿势|动作|桌面|帽子|眼镜|墨镜",
    re.I,
)
_STYLE_CHANGE = re.compile(r"^(?:换个|换一个|换种|换一种)(?:风格|画风)[，,：:\s]*(.*)$")
_RESEND_TRIGGERS = [
    re.compile(
        r"^(?:(?:没有|没收到|没看到|没发出来|没图|没动静)[啊呀哦吧呢\s]*[，,。\s]*)?"
        r"(?:你?重新?发(?:一[次遍下]|一下)?|再发(?:一[次遍下]|一下)|重发(?:一[次遍下]|一下)?|再给我?发(?:一[次遍下]|一下)?)$",
        re.I,
    ),
    re.compile(
        r"^(?:再发一次|再发一遍|重发一次|重发一遍|重新发一下|重新发一遍|再发下|重发下)$", re.I
    ),
    re.compile(
        r"^(?:图呢|图片呢|画呢|(?:我)?没收到(?:图|图片)?|(?:图|图片)没(?:收到|发出来|到|出来)|看不到图)"
        r"[啊呀哦吧呢？?！!。\s]*$",
        re.I,
    ),
]
_REDO = re.compile(
    r"^(?:再画|重新画|重画|再来|再做|重做)(?:一[张幅个遍次]|[张遍个])?[吧呗呀啊！!。\s]*$"
)
# 问能力（你会画画吗）不触发；但「你能帮我画只猫吗」是在提要求，剥掉客气话再认
_IGNORE_INQUIRY = re.compile(r"^(?:你会|你能|能不能|可以|怎么|为什么|什么叫).*(?:画|视频|图).*$")
_POLITE_LEAD = re.compile(
    r"^(?:你|那)?(?:能不能|可不可以|能|可以)(?=帮|给|替|画|生成|做|拍|来|把|让)"
)
_POLITE_TAIL = re.compile(r"(?:吗|嘛|么|呢|不)?[？?。！!~～\s]*$")
_QUESTION = re.compile(r"(?:吗|呢|么|嘛)[？?]?$|[？?]$")
# 光有名词没有内容，不算提示词
_EMPTY_PROMPT = re.compile(r"(?:画|画画|图|图片|照片|一下|看看|吧|呗|吗|嘛|呢|[，,。！!？?\s])*")


def _prompt(text: str) -> str:
    text = re.sub(r"^[，,。、；;：:！!？?\s]+", "", text.strip())
    return re.sub(r"[吧呗呀啦哈吗嘛呢～~！!。？?\s]+$", "", text)


def _strip_refs(text: str) -> str:
    """去掉说明底图的话和「继续」「自由发挥」这类空话，剩下的才是要怎么改。"""
    parts = [_prompt(x) for x in re.split(r"[，,。；;\s]+", _REF_CLAUSE.sub("，", text))]
    parts = [re.sub(r"^(?:继续|再|那|就|请?帮我?|给我|替我)+", "", x) for x in parts]
    return "，".join(x for x in parts if not _FREE.match(x))


def detect(text: str, chat: Optional[str] = None, quoted: bool = False) -> Optional[Intent]:
    """这句话要她画图/改图/重发吗，或者是要视频（action=video，她不做）。quoted：这条消息引用了一张图或表情。

    重发、重画、接着改只认这个会话 FOLLOWUP_SECONDS 内她自己画的那张。
    """
    clean = clean_media_input(text)
    polite = _POLITE_LEAD.sub("", clean)
    asking = polite != clean
    if asking:
        clean = _POLITE_TAIL.sub("", polite)  # 「你能帮我画只猫吗」：剥掉客气话当要求处理
    if not clean or len(clean) < 2 or _IGNORE_INQUIRY.search(clean):
        return None
    if chat and any(p.search(clean) for p in _RESEND_TRIGGERS):
        last = latest_work(chat)
        return Intent("resend", last["local_path"]) if last is not None else None
    recent = latest_work(chat) if chat else None
    if recent is not None:
        if _REDO.match(clean):
            return Intent("redo", "")
        style = _STYLE_CHANGE.match(clean)
        if style:
            tail = _prompt(style.group(1))
            return Intent(
                "edit",
                f"保持画面内容和构图，换一种完全不同的画风{('：' + tail) if tail else ''}",
                "mine",
            )
    if not asking and _QUESTION.search(clean):
        return None
    base = (
        "quote"
        if quoted
        else "mine"
        if _MINE_REF.search(clean)
        else "latest"
        if _ANY_REF.search(clean)
        else ""
    )

    m = _VID_TRIGGER.search(clean)
    # 「做视频」前面只能是说明底图的话或「继续」「给我」：「我在拍视频」是在说自己
    if m and re.fullmatch(r"(?:你|大肥鱼|小鲸鱼|鲸鱼娘)?", _strip_refs(clean[: m.start()])):
        return Intent("video", "")

    edit = any(p.search(clean) for p in _EDIT_LEADERS)
    if edit and base:
        return Intent("edit", _strip_refs(clean) or clean, base)
    if (
        edit
        and recent is not None
        and _EDIT_CLUES.search(clean)
        and not re.match(r"^(?:我|咱|他|你们)", clean)  # 「我把名字改成小火了」是在说自己的事
    ):
        return Intent("edit", clean, "mine")

    # 引用着一张图、或指着「这张」说「照着这张画一张Q版的」：在那张图上参考着画
    core = _strip_refs(clean) if base else clean
    for p in _IMG_TRIGGERS:
        m = p.search(core)
        if m:
            prompt = _prompt(m.group(1))
            if len(prompt) >= 2 and not _EMPTY_PROMPT.fullmatch(prompt):
                return Intent("edit", core, base) if base else Intent("image", prompt)
    return None


# ----------------------------------------------------------------------
# 入口
# ----------------------------------------------------------------------

_QUOTE_AUTHOR = re.compile(r"「引用\s*([^：:“”\"」]{1,24}?)\s*[：:]")
_RESEND_LINES = ("刚才那个再发你一次", "喏，再发一遍", "重新发了，这回收到没")


def _settings() -> dict:
    try:
        return (
            json.loads(SETTINGS_PATH.read_text(encoding="utf-8-sig"))
            if SETTINGS_PATH.is_file()
            else {}
        )
    except (OSError, ValueError):
        return {}


def _quote_source(text: str) -> str:
    """引用块里被引用的人 →「玉玉了发的那张图」；引用的是她自己 →「我自己发的那张图」。"""
    import xiaoqi_identity as identity

    m = _QUOTE_AUTHOR.search(str(text or ""))
    who = m.group(1).strip() if m else ""
    if who in identity.ALIASES or who == identity.name():
        return "我自己发的那张图"
    return f"{who}发的那张图" if who else "引用的那张图"


def _base_image(chat: str, base: str, ref: Optional[dict], text: str):
    """找底图：(本地文件, 来源说法)。没有这张图返回 (None, "")；有但取不下来（太旧、本机只有缩略图）
    返回 (None, 来源说法)；微信里取图出错照常抛出。"""
    import xiaoqi_tools as tools

    if base == "quote":
        return tools.chat_image(chat, ref), _quote_source(text)
    mine = latest_work(chat)
    if base == "latest":
        # 她自己发的图库里有原图；别人发的去微信里取。谁的更新用谁的
        other = tools.latest_media_ref(chat, others_only=True)
        if other and time.time() - other[1] <= FOLLOWUP_SECONDS:
            mine_ts = time.time() - _age_seconds(mine["updated_at"]) if mine else 0
            if other[1] > mine_ts:
                return tools.chat_image(chat, other[0]), "刚才那张图"
    if mine:
        return Path(mine["local_path"]), "我刚画的那张图"
    return None, ""


def command(
    chat: str, speaker: str, text: str, client: Any = None, quote: Any = None
) -> Optional[str]:
    """要画图/改图就去做，返回要发出去的回复（图片回复里带 [[image:路径]]）；要视频回 NO_VIDEO；
    不是这类请求返回 None。

    text 是这条消息去掉称呼后的原文（可带「引用 某人：“[图片]”」块）；
    quote 是这条任务的 jobs.quote_media（引用了图/表情时有，JSON 字符串或字典都行）。
    """
    import xiaoqi_tools as tools

    ref = tools.as_ref(quote)
    intent = detect(text, chat, quoted=ref is not None)
    if intent is None:
        return None
    if intent.action == "video":
        return NO_VIDEO
    user = speaker or chat
    if intent.action == "resend":
        return f"{random.choice(_RESEND_LINES)}\n[[image:{intent.prompt}]]"
    if intent.action == "redo":
        last = latest_work(chat)
        if last is None:
            return None
        base_path = Path(last["base_path"]) if last["base_path"] else None
        if base_path and not base_path.is_file():
            return "上回那张底图已经清掉了，重新发一下图吧"
        return draw(chat, user, last["request"], client, base_path, last["source"], last["prompt"])
    if not _settings().get("enable_image_gen", True):
        return None
    base = intent.base
    base_path, source, failed = None, "", False
    if base:
        try:
            base_path, source = _base_image(chat, base, ref, text)
        except Exception as ex:
            print("取底图失败", type(ex).__name__, str(ex)[:160], flush=True)
            failed = True
        if base_path is None:
            if failed or source:
                return "那张图我这边没取到原图，你直接把图发我、再说一遍要怎么弄"
            return "你说的是哪张？引用那张图再叫我"
    return draw(chat, user, intent.prompt, client, base_path, source)


def draw(chat, user_id, request, client=None, base_path=None, source="", prompt=None) -> str:
    """画一张（base_path 为空）或在底图上改一版，返回配文+[[image:路径]]；失败返回一句口语。"""
    edit = base_path is not None
    hers = source.startswith("我")
    prompt = prompt or rewrite_prompt(client, "edit" if edit else "image", request, hers)
    try:
        url = Bailian().image(prompt, [base_path] if edit else [])
        local = download_file(url, ".png")
    except Exception as ex:
        return _fail("image", ex)
    _record(
        chat,
        user_id,
        IMAGE_MODEL,
        request,
        prompt,
        source if edit else "",
        base_path,
        status="SUCCEEDED",
        result_url=url,
        local_path=str(local),
    )
    return (
        f"{media_caption(client, request, 'edit' if edit else 'image', source)}\n[[image:{local}]]"
    )
