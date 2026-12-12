"""回复要带的视觉上下文：引用的图/表情/链接、新发的图片视频、发图人最近一张图。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta
import html
import json
import random
import re
import time

import xiaoqi_media as media
import xiaoqi_memory as memory
import xiaoqi_sharelink as sharelink
from xiaoqi_common import ROOT
from xiaoqi_queue import PENDING, parse_date, queue_add, queue_connection

MEDIA_CACHE = ROOT / "xiaoqi4_media_cache"
SENDER_VISION_SECONDS = 600  # 发图人最近一张图在这么久内都算"刚发的"
# 图发出后等这么久没配文，就单独回这张图（先发图再打字配文，常常要七八秒以上）
CAPTION_WAIT_SECONDS = 12
CAPTION_MERGE_SECONDS = 120  # 图发出后这么久内的配文和图一起回
# 识图从收到图起算的截止时间：过了还没结果就不再单独回这张图
VISION_DEADLINE_SECONDS = 90
# 群里没配文的图：图上有梗（梗图、表情包、配文）才考虑单独接；同一个群这么久内只单独回一张
# （连发一串图只接一次），其余按概率放行。普通截图、游戏界面、立绘不评，被问到时走文字那边
GROUP_MEDIA_GAP_SECONDS = 300
GROUP_MEDIA_CHANCE = 0.5
# 看图描述里说明图上有梗的词
_MEME = re.compile(r"表情包|梗图|气泡|配文|标语|自述|对话框")
# 截图、界面这类：只有明说有梗才接，截到的聊天字、道具名不算
_PLAIN = re.compile(r"截图|界面|统计|战报|立绘|背包|属性|详情|登录|二维码|UI")
# 描述里引出来的一整句图上的字（‘token太多用不完啦！’）
_SAYING = re.compile(r"[“‘「][^”’」\n]{6,}[”’」]")
# 识图失败（欠费、额度用完、超时、报错）时当作这张图的描述：她当没看清，不编内容
UNSEEN = "没看清（这次看图出了问题），图里有什么不知道"

_VISION_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="vision")
# 在跑的识图：future -> (截止时刻 monotonic, 会话名, local_id)。只在主线程里增删
_VISION_RUNNING: dict = {}

_SENDER_UPSERT = (
    "INSERT INTO media_memory_sender(chat,sender,description,seen) VALUES (?,?,?,?)"
    " ON CONFLICT(chat,sender) DO UPDATE SET description=excluded.description,seen=excluded.seen"
)


def quote_media_ref(raw_content):
    """引用的是图片/表情/分享链接时，取出被引用那条的 md5、服务器 ID 或链接；否则 None。"""
    m = re.search(r"<refermsg>(.*?)</refermsg>", str(raw_content or ""), re.DOTALL)
    if not m:
        return None
    refer = m.group(1)
    typ = re.search(r"<type>(\d+)</type>", refer)
    typ = typ.group(1) if typ else ""
    body = re.search(r"<content>(.*?)</content>", refer, re.DOTALL)
    inner = html.unescape(html.unescape(body.group(1))) if body else ""
    if typ == "3" or "<img" in inner:
        kind = "image"
    elif typ == "47" or "<emoji" in inner:
        kind = "emoji"
    else:
        link = sharelink.find_link(inner)
        return {"kind": "link", "url": link} if link else None
    svrid = re.search(r"<svrid>(\d+)</svrid>", refer)
    return {"kind": kind, "md5": media.media_md5(inner), "svrid": svrid.group(1) if svrid else ""}


def describe_quoted_media(db, con, chat, ref, cache_dir):
    """被引用的图片/表情/分享链接的视觉描述。

    图片先按 md5 和服务器 ID 查识别过的，没有就按服务器 ID 找回原图再识别一次；
    表情只查缓存（收录评审时记过）；链接交给 sharelink（自带缓存和额度）。
    """
    if ref.get("kind") == "link":
        return sharelink.describe(ref["url"], con)
    keys = [ref.get("md5"), "svr:%s" % ref["svrid"] if ref.get("svrid") else ""]
    seen = media.recall_vision(con, keys)
    if seen or ref.get("kind") != "image" or not ref.get("svrid") or db is None:
        return seen
    hit = next(
        (
            r
            for r in db.get_image_rows(chat, limit=300)
            if str(r.get("server_id") or "") == str(ref["svrid"])
        ),
        None,
    )
    if not hit:
        return ""
    description = media.cached_media_answer(
        db,
        chat,
        {"type": "图片", "local_id": hit["local_id"], "shard": hit.get("shard")},
        cache_dir,
        con,
    )
    media.remember_vision(con, keys, description)
    return description or ""


def quoted_vision(db, chat, speaker, quote_media, now):
    """后台线程：引用了图片/表情、发了分享链接时，返回要放进 vision_snapshot 的那段描述。

    识图出错时返回「没看清」那句（UNSEEN），她照实说没看清，不编。
    """
    ref = json.loads(quote_media)
    label = {"emoji": "被引用的表情", "link": "分享链接"}.get(ref.get("kind"), "被引用的图片")
    if ref.get("sent"):
        label = "他发的表情"
    try:
        with closing(queue_connection()) as con:
            seen = describe_quoted_media(db, con, chat, ref, MEDIA_CACHE)
            if seen and ref.get("kind") == "link" and speaker:
                # 接下来几句聊这个链接时也看得到（sender_vision 读这张表）
                con.execute(_SENDER_UPSERT, (chat, speaker, seen, now.isoformat()))
    except Exception as ex:
        print("引用图片/链接识别失败，当没看清", type(ex).__name__, str(ex)[:120], flush=True)
        return f"{label}的内容：{UNSEEN}"
    if not seen:
        return ""
    return f"{label}的内容：{seen[:1000]}"


def _age(since):
    return (datetime.now(since.tzinfo) - since).total_seconds()


def submit_new_media(db, chat, m, now, key, sender, name):
    """新图片/视频交给识图线程池（最多两张同时识别）。"""
    future = _VISION_POOL.submit(describe_new_media, db, chat, m, now, key, sender, name)
    _VISION_RUNNING[future] = (time.monotonic() + VISION_DEADLINE_SECONDS, name, m.get("local_id"))


def reap_vision():
    """主线程每轮看一眼：过了截止时间还没回来的识图打一行日志，之后不再盯着它。"""
    now = time.monotonic()
    for future, (deadline, name, lid) in list(_VISION_RUNNING.items()):
        if future.done():
            del _VISION_RUNNING[future]
        elif now >= deadline:
            del _VISION_RUNNING[future]
            print(
                "识图超时：%d秒还没结果" % VISION_DEADLINE_SECONDS,
                repr(name),
                "local_id",
                lid,
                flush=True,
            )


def describe_new_media(db, chat, m, now, key, sender, name):
    """识图线程里跑：新图片/视频识别（先查缓存、再占额度），结果记进聊天原文和发图人的视觉上下文。

    开始、结束都打日志。从收到图起过了截止时间才出结果的，只记不单独回。
    """
    lid = m.get("local_id")
    waited = _age(now)
    if waited > VISION_DEADLINE_SECONDS:
        print("识图放弃：排队%.0f秒" % waited, repr(name), "local_id", lid, flush=True)
        return
    print("识图开始", repr(name), "local_id", lid, "排队%.1f秒" % waited, flush=True)
    try:
        with closing(queue_connection()) as qc:
            description = media.cached_media_answer(db, chat, m, MEDIA_CACHE, qc)
            spent = _age(now)
            if not description:
                print(
                    "识图结束：描述为空", repr(name), "local_id", lid, "%.1f秒" % spent, flush=True
                )
                return
            if sender:
                qc.execute(_SENDER_UPSERT, (chat, sender, description, now.isoformat()))
            late = spent > VISION_DEADLINE_SECONDS
            if not late:
                qc.execute(
                    "INSERT INTO pending_media_sender(chat,sender,event_key,description,seen) VALUES (?,?,?,?,?)"
                    " ON CONFLICT(chat,sender) DO UPDATE SET event_key=excluded.event_key,"
                    "description=excluded.description,seen=excluded.seen",
                    (chat, sender or "unknown:" + str(key), key, description, now.isoformat()),
                )
        # 图片/视频的描述也记进聊天原文，长期记忆整理时能看到
        memory.record(
            chat,
            "user",
            "[发了图片/视频：" + str(description)[:400] + "]",
            event_key="media:" + chat + ":" + str(key),
            sender=sender,
        )
        if late:
            print(
                "识图超时：%.0f秒才出结果，只记不回" % spent,
                repr(name),
                "local_id",
                lid,
                flush=True,
            )
        else:
            print(
                "识图结束，视觉上下文已保存",
                repr(name),
                "local_id",
                lid,
                "%.1f秒" % spent,
                flush=True,
            )
    except Exception as ex:
        print(
            "识图失败，当没看清",
            repr(name),
            "local_id",
            lid,
            type(ex).__name__,
            str(ex)[:220],
            flush=True,
        )
        _record_unseen(chat, m, now, key, sender)


def _record_unseen(chat, m, now, key, sender):
    """识图失败：聊天原文和发图人的视觉上下文里记成「没看清」。有人接着问这张图，她照实说没看清，
    不会拿这人上一张图的描述来答；也不单独回这张图（不进 pending_media_sender）。"""
    try:
        if sender:
            with closing(queue_connection()) as qc:
                qc.execute(_SENDER_UPSERT, (chat, sender, UNSEEN, now.isoformat()))
        memory.record(
            chat,
            "user",
            "[发了图片/视频：" + UNSEEN + "]",
            event_key="media:" + chat + ":" + str(key),
            sender=sender,
        )
    except Exception as ex:
        print("没看清的图记录跳过", type(ex).__name__, str(ex)[:120], flush=True)


def sender_vision(qc, chat, sender, now):
    """这个人十分钟内发过的最近一张图/视频的描述，没有返回空串。"""
    if chat.endswith("@chatroom") and not sender:
        return ""
    row = qc.execute(
        "SELECT description,seen FROM media_memory_sender WHERE chat=? AND sender=?",
        (chat, sender),
    ).fetchone()
    if not row or (now - parse_date(row[1])).total_seconds() > SENDER_VISION_SECONDS:
        return ""
    return "最近一张图片/视频的视觉内容：" + row[0][:1000]


def take_caption(qc, chat, sender, now):
    """这人刚发的图还在等配文：配文到了就和图一起回，图不再单独回。返回是否合并了。"""
    if not sender:
        return False
    row = qc.execute(
        "SELECT seen FROM pending_media_sender WHERE chat=? AND sender=?", (chat, sender)
    ).fetchone()
    if not row or (now - parse_date(row[0])).total_seconds() > CAPTION_MERGE_SECONDS:
        return False
    qc.execute("DELETE FROM pending_media_sender WHERE chat=? AND sender=?", (chat, sender))
    return True


def settle_image_reply(qc, chat, sender, now):
    """文字回复绑定了这人刚发的那张图：图那条单独回复还没发就作废，图和字一起回；
    已经发了（图发出后 CAPTION_MERGE_SECONDS 内），返回发出去的那句，文字这边别再说一遍。"""
    row = qc.execute(
        "SELECT seen FROM media_memory_sender WHERE chat=? AND sender=?", (chat, sender)
    ).fetchone()
    if not row:
        return ""
    job = qc.execute(
        "SELECT id,status,answer FROM jobs WHERE chat=? AND speaker=? AND kind='media'"
        " AND received>=? ORDER BY id DESC LIMIT 1",
        (chat, sender, row[0]),
    ).fetchone()
    if not job:
        return ""
    jid, status, answer = job
    if status in PENDING:
        qc.execute(
            "UPDATE jobs SET status='skipped',detail='配文到了，图和字一起回' WHERE id=?", (jid,)
        )
        print("图片单独回复已作废：配文到了", jid, flush=True)
        return ""
    if status == "sent" and (now - parse_date(row[0])).total_seconds() <= CAPTION_MERGE_SECONDS:
        return re.sub(r"\s+", " ", re.sub(r"\[\[[^\]]*\]\]", "", str(answer or ""))).strip()
    return ""


def flush_uncaptioned(qc, now):
    """等了几秒还没配文的图，单独排一条回复。返回排上的 (chat, sender) 列表。"""
    queued = []
    for chat, sender, evt, desc, seen in qc.execute(
        "SELECT chat,sender,event_key,description,seen FROM pending_media_sender"
    ).fetchall():
        if (now - parse_date(seen)).total_seconds() < CAPTION_WAIT_SECONDS:
            continue
        qc.execute(
            "DELETE FROM pending_media_sender WHERE chat=? AND sender=? AND event_key=?",
            (chat, sender, evt),
        )
        if str(chat).endswith("@chatroom") and not _group_media_ok(qc, chat, now, desc):
            continue
        queue_add(qc, chat, evt, "media", "图片/视频内容：" + desc, now, speaker=sender)
        queued.append((chat, sender))
    return queued


def has_hook(description):
    """没配文的图值不值得单独接一句：描述里说图上有梗/配文，或者不是截图界面、又认出了整句的字。
    看不清的行不算。"""
    lines = [x.strip() for x in str(description or "").splitlines() if "看不清" not in x]
    text = "\n".join(lines)
    if _MEME.search(text):
        return True
    if not lines or _PLAIN.search(lines[0]):
        return False
    if _SAYING.search(text):
        return True
    # 描述第一行之后是图上认出来的字；有一行像句话（不是"名称：数值"）就算有字可接
    return any(len(x) >= 6 and not re.search(r"[：:]", x) for x in lines[1:])


def _group_media_ok(qc, chat, now, description):
    """图上没梗不单独回；群里刚单独回过图就不再回；冲她来的（点名、token）照回；
    其余按插话的心情系数掷一次。"""
    if not has_hook(description):
        print("群图片回复跳过：图上没什么可接的", chat, flush=True)
        return False
    since = (now - timedelta(seconds=GROUP_MEDIA_GAP_SECONDS)).isoformat()
    if qc.execute(
        "SELECT 1 FROM jobs WHERE chat=? AND kind='media' AND received>=? LIMIT 1", (chat, since)
    ).fetchone():
        print("群图片回复跳过：刚回过图", chat, flush=True)
        return False
    import xiaoqi_engagement as engagement

    if engagement.ambient_interest(description) >= 1.0:
        return True  # 图上点了她的名、说到 token：是在逗她，不掷
    try:
        import xiaoqi_heart as heart

        factor = heart.budget(chat, kind="ambient")["ambient_factor"]
    except Exception as ex:
        print("图片回复概率读取跳过", type(ex).__name__, flush=True)
        factor = 1.0
    if random.random() >= GROUP_MEDIA_CHANCE * factor:
        print("群图片回复跳过：这张不接", chat, flush=True)
        return False
    return True
