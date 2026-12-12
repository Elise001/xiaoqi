"""XiaoQi 7.0 optional text tools + offline multimodal processors.

No implicit file-system browsing, shell execution or cross-chat data access.

All chat commands opt-in via exact prefix. Per-chat reminders stored locally.

"""

from contextlib import contextmanager

import datetime as dt

import hashlib

import json

import os

import subprocess

from pathlib import Path

import re

import sqlite3

import time

import xiaoqi_common as common

import xiaoqi_identity as identity
import xiaoqi_wechat_db as wechat_db

from xiaoqi_common import speech_environment
from xiaoqi_messages import message_media_type, parse_group_message

ROOT = Path(__file__).resolve().parent

DB = ROOT / "xiaoqi7_tasks.sqlite3"

CONFIG = ROOT / "xiaoqi7_config.json"

DEFAULT = {
    "enable_reminders": True,
    "max_searches_per_chat_per_hour": 6,
    "max_auto_searches_per_chat_per_hour": 12,
    "max_file_size_mb": 20,
    "enable_audio_processing": False,
}


def config():

    if not CONFIG.exists():
        return DEFAULT.copy()

    try:
        return {**DEFAULT, **json.loads(CONFIG.read_text(encoding="utf-8-sig"))}

    except (ValueError, OSError, TypeError):
        return DEFAULT.copy()


def _create_schema(con):

    con.execute("""CREATE TABLE IF NOT EXISTS reminders(id INTEGER PRIMARY KEY,chat TEXT NOT NULL,

      due TEXT NOT NULL,note TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'pending')""")

    con.execute("CREATE INDEX IF NOT EXISTS idx_due ON reminders(status,due)")

    con.execute("""CREATE TABLE IF NOT EXISTS searches(chat TEXT NOT NULL,stamp TEXT NOT NULL)""")


@contextmanager
def connect():

    con = sqlite3.connect(DB, timeout=10)

    con.execute("PRAGMA busy_timeout=10000")

    common.schema_once(con, DB, _create_schema)

    try:
        with con:
            yield con

    finally:
        con.close()


# 检索实现见 xiaoqi_websearch.py（查询清洗 / 相关性打分 / DeepSeek 搜索 / 诊断轨迹）。

from xiaoqi_websearch import search_text


def take_search_quota(chat, auto=False):
    """记一次联网搜索；这个会话一小时内已到上限就返回 False，不记。

    「搜索 xx」命令和聊天里自动触发的搜索各算各的（auto 的键前面加 auto:）。
    """
    cfg = config()
    limit = int(
        cfg["max_auto_searches_per_chat_per_hour" if auto else "max_searches_per_chat_per_hour"]
    )
    key = ("auto:" if auto else "") + str(chat)
    since = (dt.datetime.now() - dt.timedelta(hours=1)).isoformat()
    with connect() as con:
        used = con.execute(
            "SELECT count(*) FROM searches WHERE chat=? AND stamp>=?", (key, since)
        ).fetchone()[0]
        if used >= limit:
            return False
        con.execute("INSERT INTO searches VALUES(?,?)", (key, dt.datetime.now().isoformat()))
        con.execute("DELETE FROM searches WHERE stamp<?", (since,))
    return True


_EMOJI_CDN = re.compile(
    r"(?:cdnurl|cdnmidimgurl)\s*=\s*(?:&quot;|&apos;|['\"])(.+?)(?:&quot;|&apos;|['\"])", re.I
)


def fetch_emoji(content, save_dir):
    """原生表情（type 47）按 XML 里的 CDN 地址下原始文件（动图保持动画），存成 <表情md5>.gif。

    不走界面、不截图。XML 里没有 CDN 地址或下回来是空的返回 None；网络错误照常抛出。
    """
    import html

    import urllib.request

    from xiaoqi_media import media_md5

    m = _EMOJI_CDN.search(str(content or ""))

    if not m:
        return None

    req = urllib.request.Request(
        html.unescape(m.group(1)), headers={"User-Agent": "MicroMessenger Client"}
    )

    with urllib.request.urlopen(req, timeout=20) as resp:
        data = resp.read()

    if len(data) < 100:
        return None

    stem = media_md5(content) or hashlib.md5(data).hexdigest()

    path = Path(save_dir) / f"{stem}.gif"

    path.parent.mkdir(parents=True, exist_ok=True)

    path.write_bytes(data)

    return path


# ---------------------------------------------------------------------------
# 会话里的图：引用的那张、刚收到的那张、最近一张。存表情包、改图都从这里取。
# 引用信息就是队列 jobs.quote_media 里那个字典（xiaoqi_media_context.quote_media_ref 写的）。
# 注意 get_messages 的通用行里没有 server_id，引用给的 svrid 只能去 get_image_rows 里对。

MEDIA_DIR = ROOT / "xiaoqi4_media_cache"
PENDING_SAVE_SECONDS = 120  # 说了"再发一次我直接收"之后，等这人重发多久
_pending_save = {}  # (会话, 发送人) → (截止 monotonic 秒, 自定义名字)


def as_ref(quote):
    """jobs.quote_media（JSON 字符串或字典）→ 图片/表情的引用字典；是链接或没有就 None。"""
    if isinstance(quote, str):
        quote = json.loads(quote) if quote.strip() else None
    return quote if isinstance(quote, dict) and quote.get("kind") in ("image", "emoji") else None


def _is_emoji_xml(m):
    content = str(m.get("content") or "")
    return "emoji" in content and ("cdnurl" in content or "cdnmidimgurl" in content)


def media_ref(m):
    """一条图片/表情消息 → chat_image 认的引用字典；别的消息返回 None。"""
    if message_media_type(m) == 47 or _is_emoji_xml(m):
        return {"kind": "emoji", "xml": str(m.get("content") or "")}
    if message_media_type(m) == 3 and m.get("local_id") is not None:
        return {"kind": "image", "local_id": int(m["local_id"]), "shard": m.get("shard") or ""}
    return None


def latest_media_ref(chat, others_only=False, limit=20):
    """这个会话最近 limit 条里最新的一张图/表情：(引用字典, 发送时间 unix 秒)；没有返回 None。

    others_only：跳过她自己发的（她自己画的图在 xiaoqi_media_gen 库里有原图）。
    """
    db = wechat_db.current()
    if db is None:
        return None
    me = ""
    if others_only:
        import xiaoqi_memory as memory

        me = memory.SELF_ID
    rows = sorted(db.get_messages(chat, limit=limit), key=lambda m: int(m.get("sort_seq") or 0))
    for m in reversed(rows):
        if me and str(m.get("sender_username") or "") == me:
            continue
        ref = media_ref(m)
        if ref:
            return ref, float(m.get("create_time") or 0)
    return None


def chat_image(chat, ref, save_dir=MEDIA_DIR):
    """按引用字典把会话里那张图/表情取成本地文件。

    ref 是 {"kind": "image", "svrid"}（引用的图，在最近 300 张图里按服务器 ID 找）、
    {"kind": "image", "local_id", "shard"}（刚收到的图）、{"kind": "emoji", "md5"}（引用的表情，
    在最近 200 条里按 md5 找）或 {"kind": "emoji", "xml"}（刚收到的表情）。
    找不到、本机只有缩略图返回 None；微信库没绑上、解密或下载出错照常抛出。
    """
    from xiaoqi_media import media_md5

    db = wechat_db.current()
    if db is None:
        raise RuntimeError("微信数据库还没绑上")
    save_dir = Path(save_dir)
    save_dir.mkdir(parents=True, exist_ok=True)
    if ref["kind"] == "emoji":
        xml = ref.get("xml")
        if not xml and ref.get("md5"):
            xml = next(
                (
                    m.get("content")
                    for m in db.get_messages(chat, limit=200)
                    if media_md5(m.get("content")) == ref["md5"]
                ),
                None,
            )
        return fetch_emoji(xml, save_dir) if xml else None
    local_id, shard = ref.get("local_id"), ref.get("shard")
    if local_id is None and ref.get("svrid"):
        hit = next(
            (
                r
                for r in db.get_image_rows(chat, limit=300)
                if str(r.get("server_id") or "") == str(ref["svrid"])
            ),
            None,
        )
        if not hit:
            return None
        local_id, shard = hit["local_id"], hit.get("shard")
    if local_id is None:
        return None
    from wechatauto.media import MediaDownloader

    # full：原图或微信下发的那一份，不拿缩略图凑数（太糊，改图还过不了 240 像素的下限）
    path = MediaDownloader(db, save_dir=str(save_dir)).download_image(
        chat, int(local_id), str(save_dir), tier="full", shard=shard or None
    )
    return Path(path) if path and Path(path).is_file() else None


def pending_save(chat, sender, m):
    """这人刚被告知"再发一次我直接收"、两分钟内发来了图/表情：返回指向这条新消息的引用字典
    （多带一个 name 键），路由层拿它当 quote_media 排一条「收进表情包」；否则 None。"""
    hit = _pending_save.get((chat, sender))
    ref = media_ref(m) if hit and time.monotonic() < hit[0] else None
    if ref:
        del _pending_save[(chat, sender)]
        ref["name"] = hit[1]
    return ref


def _save_sticker(chat, sender, custom_name, ref, quoted):
    """存表情包：有引用字典就存那张；引用了图却没带引用信息就不猜；否则存最近一张。"""
    import xiaoqi_learning as learning

    custom_name = custom_name or (ref or {}).get("name")
    try:
        if ref is None and not quoted:
            found = latest_media_ref(chat)
            if not found:
                return "最近没看到图啊，先发图再叫我收"
            ref = found[0]
        path = chat_image(chat, ref) if ref else None
    except Exception as ex:
        print("存表情包取图失败", type(ex).__name__, str(ex)[:160], flush=True)
        if ref and ref["kind"] == "image":
            return "这张图我解不开，在电脑上的微信里随便点开一张大图，再叫我收"
        path = None
    if path is None:
        # 本机只有缩略图、太旧找不到、表情没下下来：这人两分钟内重发的那张直接收
        _pending_save[(chat, sender)] = (time.monotonic() + PENDING_SAVE_SECONDS, custom_name)
        return "这张原图我这边没拿到，你两分钟内再发一次，我直接收"
    return learning.save_image_as_expression(path, custom_label=custom_name)[1]


_SAVE_VERB = r"(?:存入|存进|存到|存成|存一下|存下|存个|存|保存|收录|收藏|收进|收入|收一下|收下|收起来|收了|添加|加进|加到|偷走|偷了|偷)"
_SAVE_CMD = re.compile(
    _SAVE_VERB + r"[^，,。！!？?\n]{0,6}?(?:表情包|表情库|表情|动图|gif|贴图)"
    r"|(?:表情包|表情|动图|gif|贴图|这张图|这张)[^，,。！!？?\n]{0,4}?" + _SAVE_VERB,
    re.I,
)
_LIST_CMDS = {"表情", "表情包", "表情库", "表情 查看", "表情 列表", "查看表情", "表情列表"}


def save_command(body):
    """识别"把这张存成表情包/引用图+存一下"，返回 (是否指令, 自定义名字)。"""
    quoted = "「引用" in body
    text = re.sub(r"「引用[^」]*」", "", str(body or "")).strip()
    if (
        len(text) > 30
        or re.search(
            r"(?:别|不要|不用|不许|没|(?<![帮给替])我(?:也|都|已经)?|已经)" + _SAVE_VERB, text
        )
        or re.search(r"(?:吗|没|么)[？?]?$|[？?]$", text)
    ):
        return False, None
    hit = _SAVE_CMD.search(text)
    if not hit and not (quoted and len(text) <= 14 and re.search(_SAVE_VERB, text)):
        return False, None
    name = re.search(
        r"(?:叫|名字(?:是|叫)?|命名为|标签为|取名|名为)[：:\s「“\"]*([^\s，,。！!？?」”\"]{1,12})",
        text,
    )
    if not name and hit:
        tail = re.sub(
            r"^(?:一下|下来|起来|下|吧|呗|啊|呀|表情包|表情库|表情|动图|贴图|里面|里|中)*[：:\s，,]*",
            "",
            text[hit.end() :],
        )
        tail = tail.strip('」”"。！! ')
        name = re.fullmatch(r"([^\s，,。！!？?]{1,12})", tail) if tail else None
    custom = name.group(1).strip() if name else None
    if custom in identity.ALIASES or custom in ("吧", "呗", "啊", "呀"):
        custom = None
    return True, custom


def is_command(content):
    """路由层用：这句是不是表情/热梗管理指令（不调模型、不碰数据库）。"""
    body = identity.strip_address(parse_group_message(content)).strip()
    if body in _LIST_CMDS or re.fullmatch(r"表情\s*删除\s+\S+", body):
        return True
    return save_command(body)[0]


def text_command(chat, message, private=True, sender="", quote=None):
    """Return None if not a special command, otherwise a reply string.

    Public groups cannot create personal reminders. No model interpretation.
    sender 是发这句的人；quote 是这条任务的 jobs.quote_media（引用的图/表情），存表情包用。
    """

    body = identity.strip_address(message)

    clean_body = body.strip()

    if clean_body in _LIST_CMDS:
        import xiaoqi_learning as learning

        return learning.list_expressions()

    m_del = re.fullmatch(r"表情\s*删除\s+([^\s]+)", clean_body)

    if m_del:
        import xiaoqi_learning as learning

        return learning.delete_expression(m_del.group(1))

    is_save, custom_name = save_command(clean_body)
    if is_save:
        return _save_sticker(chat, sender, custom_name, as_ref(quote), "「引用" in body)

    if clean_body in ("热梗", "热梗库", "热梗 列表", "查看热梗", "流行梗", "梗列表"):
        import xiaoqi_learning as learning

        return learning.list_memes()

    if clean_body in ("学习热梗", "刷新热梗", "冲浪学梗", "网络热梗", "学热梗"):
        import xiaoqi_learning as learning

        return learning.study_trending_memes()

    m_learn_meme = re.fullmatch(r"(?:学梗|这是什么梗|查梗|什么梗|了解梗)\s+(.+)", clean_body)

    if m_learn_meme:
        import xiaoqi_learning as learning

        return learning.learn_single_meme(m_learn_meme.group(1).strip())

    m_del_meme = re.fullmatch(r"热梗\s*删除\s+([^\s]+)", clean_body)

    if m_del_meme:
        import xiaoqi_learning as learning

        return learning.delete_meme(m_del_meme.group(1))

    cfg = config()

    if body.startswith(("百科 ", "百科：", "搜索 ", "搜索：")):
        query = re.split("[ ：]", body, 1)[-1].strip()

        if not query:
            return "搜啥呀，冒号后面跟上要查的词"

        try:
            if not take_search_quota(chat):
                return "这一小时搜太多回了，过会儿再让我查"

            return search_text(query)

        except Exception as exc:
            print("搜索命令失败", type(exc).__name__, str(exc)[:160], flush=True)
            return "搜索这会儿抽风了，等会儿再让我查"

    if body.startswith("提醒"):
        if not private:
            return "为保护隐私，提醒只能在私聊中设置。"

        if not cfg["enable_reminders"]:
            return "提醒功能暂未启用。"

        if body in ("提醒 查看", "提醒 列表"):
            with connect() as con:
                rows = con.execute(
                    'SELECT id,due,note FROM reminders WHERE chat=? AND status="pending" ORDER BY due LIMIT 12',
                    (chat,),
                ).fetchall()

            return (
                "你的待办提醒：\n" + "\n".join("%d. %s %s" % r for r in rows)
                if rows
                else "目前没有待办提醒。"
            )

        m = re.fullmatch(r"提醒 删除\s+(\d+)", body)

        if m:
            with connect() as con:
                n = con.execute(
                    'UPDATE reminders SET status="cancelled" WHERE chat=? AND id=? AND status="pending"',
                    (chat, int(m.group(1))),
                ).rowcount

            return "提醒已取消。" if n else "没有找到这条待办提醒。"

        m = re.fullmatch(r"提醒\s+(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})\s+(.{1,150})", body, re.S)

        if not m:
            return "格式：提醒 2026-10-15 08:00 交作业（使用电脑本地时间）"

        try:
            due = dt.datetime.strptime(m.group(1) + " " + m.group(2), "%Y-%m-%d %H:%M")

        except ValueError:
            return "日期时间格式不正确。"

        now = dt.datetime.now()

        if not now < due < now + dt.timedelta(days=366):
            return "提醒时间需要在未来一年内。"

        with connect() as con:
            if (
                con.execute(
                    'SELECT count(*) FROM reminders WHERE chat=? AND status="pending"', (chat,)
                ).fetchone()[0]
                >= 30
            ):
                return "这个聊天的待办提醒已达30条，请先删除一些。"

            cur = con.execute(
                "INSERT INTO reminders(chat,due,note) VALUES(?,?,?)",
                (chat, due.isoformat(timespec="minutes"), m.group(3).strip()),
            )

            id_ = cur.lastrowid

        return f"提醒已保存（编号{id_}）：{due:%Y-%m-%d %H:%M} {m.group(3).strip()}"

    return None


def dispatch_reminders(chat_ids, enqueue, max_count=5):
    """领取和入队一起交接。入队失败回滚领取，跨库提交间中断由队列事件键去重。"""
    ids = [str(chat) for chat in chat_ids if not str(chat).endswith("@chatroom")]
    if not ids or not config()["enable_reminders"]:
        return
    due = dt.datetime.now().isoformat(timespec="minutes")
    with connect() as con:
        for chat in ids:
            rows = con.execute(
                "SELECT id,note FROM reminders WHERE chat=? AND due<=? AND status='pending' "
                "ORDER BY due,id LIMIT ?",
                (chat, due, max_count),
            ).fetchall()
            for rid, note in rows:
                claimed = con.execute(
                    "UPDATE reminders SET status='claimed' WHERE id=? AND status='pending'", (rid,)
                )
                if claimed.rowcount:
                    enqueue(chat, rid, note)
                    con.commit()
                    max_count -= 1
                    if max_count == 0:
                        return


def safe_local_path(path):

    p = Path(path).expanduser().resolve(strict=True)

    if not p.is_file():
        raise ValueError("只能处理普通文件")

    if p.stat().st_size > int(config()["max_file_size_mb"]) * 1024 * 1024:
        raise ValueError("文件过大")

    return p


def transcribe_audio(path):

    if not config()["enable_audio_processing"]:
        raise RuntimeError("请先开启音频处理")

    p = safe_local_path(path)

    if p.suffix.lower() not in (".mp3", ".wav", ".m4a", ".ogg", ".flac", ".mp4"):
        raise ValueError("不支持的音频格式")

    python = Path(os.environ.get("XIAOQI_ASR_PYTHON", ""))

    model = Path(os.environ.get("XIAOQI_ASR_MODEL", ""))

    if not python.is_file() or not (model / "model.bin").is_file():
        raise RuntimeError("请先配置本地语音识别环境和模型")

    result = subprocess.run(
        [str(python), str(ROOT / "xiaoqi_asr.py"), "--model", str(model), "--audio", str(p)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=True,
        env=speech_environment(),
    )

    return str(json.loads(result.stdout.strip().splitlines()[-1])["text"]).strip()[:15000]
