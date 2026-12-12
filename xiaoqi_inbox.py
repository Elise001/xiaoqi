"""收消息与路由：读每个会话的新消息、拆群前缀和引用、拦截管理/状态/点歌指令、
收图和表情，文字进防抖合流；合流好的一段再判断要不要回、按哪种回，排进队列。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import html
import json
import os
import random
import re
import time
import traceback

import xiaoqi_privacy as privacy
import xiaoqi_heart as heart
import xiaoqi_identity as identity
import xiaoqi_learning as learning
import xiaoqi_media as media
import xiaoqi_memory as memory
import xiaoqi_mention as mention
import xiaoqi_owner as owner
import xiaoqi_settings as settings
import xiaoqi_sharelink as sharelink
import xiaoqi_social as social
import xiaoqi_social_graph as social_graph
import xiaoqi_status as status_card
import xiaoqi_tools as tools
import xiaoqi_transport as transport
import xiaoqi_voice_input as voice_input
from xiaoqi_common import STOP, is_text, msg_key
from xiaoqi_debounce import contextual_traceback, suppress_ambient_jobs
from xiaoqi_engagement import (
    HUSH_HINT,
    ambient_interest,
    classify,
    explicit_name_call,
    hushed,
    looks_like_explaining_me,
    told_quiet,
)
from xiaoqi_media_context import (
    MEDIA_CACHE,
    quote_media_ref,
    reap_vision,
    sender_vision,
    settle_image_reply,
    submit_new_media,
    take_caption,
)
from xiaoqi_messages import clean_text, is_news_command, message_media_type
from xiaoqi_queue import PENDING, incoming_reason, message_time, parse_date, queue_add, queue_job

# 走模型聊天的三种回复；天气、新闻是固定格式的查询
CHAT_KINDS = ("private", "mention", "ambient")
MEMBER_NAMES_TTL = 600
_GROUP_PREFIX = re.compile(
    r"^(wxid_[A-Za-z0-9_-]+|[A-Za-z][A-Za-z0-9_-]{4,}(?:@stranger)?)[:：][ \t]*\n"
)
# 整句就是在问天气："西安天气怎么样""查一下明天的天气""天气 杭州"；句子里顺带提到天气的不算
_WEATHER = re.compile(
    r"^(?:天气\s+(?P<a>\S{2,12})"
    r"|(?:帮我)?查(?:一下|查)?(?P<b>[\u4e00-\u9fff]{2,8}?)?(?:今天|明天|现在)?的?天气"
    r"|(?P<c>[\u4e00-\u9fff]{2,8}?)(?:今天|明天|现在)?的?天气(?:怎么样|如何|咋样)?)"
    r"[？?！!。，,\s]*$"
)
_NOT_CITY = re.compile(r"^(?:今天|明天|现在|这边|外面|这里|那边)")
DEFAULT_CITY = "西安"
_roll = random.random  # 测试里换掉
# 原生表情按 CDN 地址下载（最长 20 秒）放后台；下完由主线程排评审或截图
_EMOJI_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="emoji")
_EMOJI_FETCHES: list = []  # (future, 会话, 消息, key, 发送者, md5)，只在主线程里增删


def split_group_prefix(content):
    """群消息原文是"发送者ID:\\n正文"，拆成 (发送者ID, 正文)；没有前缀时 ID 为空。"""
    text = str(content or "")
    m = _GROUP_PREFIX.match(text)
    if not m:
        return "", text
    return m.group(1), text[m.end() :]


def weather_city(text):
    """整句是在问天气就返回城市（没说城市用默认），否则 None。"""
    m = _WEATHER.match(str(text or "").strip())
    if not m:
        return None
    city = _NOT_CITY.sub("", m.group("a") or m.group("b") or m.group("c") or "").strip()
    return city or DEFAULT_CITY


def other_names(bot, chat):
    """群里别人的称呼（昵称/备注/群名片/熟人外号），用来认出"在叫别人"。十分钟刷新一次。"""
    hit = bot.member_names.get(chat)
    if hit and time.monotonic() - hit[0] < MEMBER_NAMES_TTL:
        return hit[1]
    names = set()
    try:
        roster = [m for m in mention.members(bot.db, chat) if m["uid"] != bot.my_wxid]
        present = {m["uid"] for m in roster}
        for m in roster:
            names.update(x for x in (m["nick"], m["remark"], m["card"]) if x)
        for uid, person in social_graph.people().items():
            if uid in present:
                names.update(person["names"])
    except Exception as ex:
        print("群成员称呼读取失败", type(ex).__name__, str(ex)[:100], flush=True)
    result = tuple(n for n in names - set(bot.my_names()) if re.search(r"\w", n))
    bot.member_names[chat] = (time.monotonic(), result)
    return result


def _calls_me(bot, m, content):
    return (
        bot.my_wxid in (m.get("at_list") or [])
        or identity.mentioned(content)
        or explicit_name_call(content, bot.my_names())
    )


def _split(bot, uid, m):
    """(发送者, 正文原文)：群消息原文带"发送者ID:\n"前缀，进入路由、记忆和模型前去掉。"""
    sender = str(m.get("sender_username") or "")
    raw = str(m.get("content") or "")
    if uid in bot.groups:
        prefix_id, raw = split_group_prefix(raw)
        sender = sender or prefix_id
    return sender, raw


def _from_others(bot, m, sender):
    return sender != bot.my_wxid and str(m.get("sender_id")) != "2"


def _record_text(uid, m, content, sender, when=None):
    memory.record(
        uid,
        "user",
        content,
        event_key="recv:" + uid + ":" + str(msg_key(m)),
        sender=sender,
        when=when,
    )


def _quote_author(bot, uid, wxid, shown):
    """被引用的人：和聊天记录里说话人的称呼用同一套（熟人外号、群名片），引用我自己的写"你自己"。"""
    if wxid and wxid == bot.my_wxid:
        return "你自己"
    if wxid:
        try:
            name = social_graph.get_member_name(uid, wxid, db=bot.db)
        except Exception as ex:
            print("引用作者称呼读取失败", type(ex).__name__, flush=True)
            name = ""
        if name and name != wxid and not name.startswith("wxid_"):
            return name.replace("🔥", "火")
    return shown or "对方"


def _content(bot, uid, m, raw):
    """消息正文：引用回复写成「引用 某人：“内容”」，并记下被引用的人和媒体。"""
    if "<refermsg>" in raw and "<appmsg>" in raw:
        try:
            refer = social.unpack_refer_msg(raw)
        except Exception as ex:
            print("引用消息解析失败", type(ex).__name__, flush=True)
            refer = None
        if not refer:
            return clean_text(raw)
        # 引用了我的消息就算冲我说的，哪怕 @ 列表是空的
        m["_quote_chatusr"] = str(refer.get("chatusr") or "")
        m["_quote_media"] = quote_media_ref(raw)
        who = _quote_author(bot, uid, m["_quote_chatusr"], refer["displayname"])
        quote = (
            f"「引用 {who}：“{refer['content']}”」"
            if refer["content"]
            else f"「引用了 {who} 的消息」"
        )
        return clean_text(f"{refer['title']}\n{quote}" if refer["title"] else quote)
    return clean_text(raw) if is_text(m) else ""


def _sender_label(bot, uid, sender, m):
    label = str(m.get("sender_nickname") or m.get("sender_name") or "").strip()
    if label or not sender:
        return label
    try:
        label = social_graph.get_member_name(uid, sender, db=bot.db)
    except Exception as ex:
        print("发送者称呼读取失败", type(ex).__name__, flush=True)
        label = ""
    if not label:
        try:
            label = getattr(bot.db, "get_nickname", lambda s: "")(sender) or ""
        except Exception as ex:
            print("发送者昵称读取失败", type(ex).__name__, flush=True)
            label = ""
    return label


def _voice_content(uid, m, sender, spoken):
    if not spoken:
        return ""
    memory.record(
        uid,
        "user",
        "[语音] " + spoken,
        event_key="voice:" + uid + ":" + str(msg_key(m)),
        sender=sender,
        when=message_time(m),
    )
    return "[对方的微信语音转写] " + spoken


def _observe_sticker(bot, uid, m, key, sender, label):
    """别人发的原生表情也是他说的一句话。看过的直接进防抖池；没看过的后台按 XML 里的 CDN 地址
    下原图、看一眼（顺带评审要不要收进表情库），看完再进，回复时就知道他发的是什么。"""
    md5 = media.media_md5(m.get("content"))
    seen = media.recall_vision(bot.qc, [md5])
    if seen or not os.getenv("DASHSCOPE_API_KEY") or not learning.reserve_review("sticker"):
        _sticker_turn(bot, uid, m, key, sender, label, md5, seen)
        return
    future = _EMOJI_POOL.submit(_fetch_and_review, m.get("content"), md5)
    _EMOJI_FETCHES.append((future, uid, m, key, sender, label, md5))


def _fetch_and_review(content, md5):
    """后台线程：下原图交给评审（描述记进 media_vision）。XML 里没有地址返回 False。"""
    path = tools.fetch_emoji(content, MEDIA_CACHE / "expressions")
    if path:
        learning.review_expression(json.dumps({"path": str(path), "md5": md5}))
    return bool(path)


def _finish_stickers(bot):
    """主线程里收后台看完的表情，当他说的一句进防抖池。XML 里没有地址的开窗口截图排进评审
    （截图会丢动画），这一句先不带描述。"""
    for item in [x for x in _EMOJI_FETCHES if x[0].done()]:
        _EMOJI_FETCHES.remove(item)
        future, uid, m, key, sender, label, md5 = item
        try:
            if not future.result() and bot.wx is not None:
                path = transport.capture_expression(bot.wx, bot.db, uid, m)
                if path:
                    payload = json.dumps({"path": str(path), "md5": md5})
                    queue_add(
                        bot.qc,
                        uid,
                        "learn:" + key,
                        "learn_expression",
                        payload,
                        bot.now,
                        speaker=sender,
                    )
        except Exception as ex:
            print("本次表情观察未完成", type(ex).__name__, flush=True)
        _sticker_turn(bot, uid, m, key, sender, label, md5, media.recall_vision(bot.qc, [md5]))


def _sticker_turn(bot, uid, m, key, sender, label, md5, seen):
    """他发的表情记成他说的一句（"（发了个表情：…）"），照常走路由；回复时按 md5 带上整段描述。"""
    what = re.sub(r"^群友发的表情：", "", str(seen or "")).strip()
    what = what.splitlines()[0][:60] if what else ""
    content = f"（发了个表情：{what}）" if what else "（发了个表情）"
    m["_quote_media"] = {"kind": "emoji", "md5": md5, "svrid": "", "sent": True}
    _record_text(uid, m, content, sender)
    if uid in bot.groups:
        _seen_group(uid, sender, content, label)
    bot.debouncer.add(
        chat=uid,
        sender=sender,
        content=content,
        m=m,
        seq=int(m.get("sort_seq") or 0),
        key=key,
        sender_label=label,
        now=bot.debouncer.current_time(),
        my_wxid=bot.my_wxid,
    )


def _seen_group(uid, sender, content, label, now=None):
    """群里别人说的每句话都给心看一眼（冷落、热闹程度、群像素材），不管是不是冲她说的。"""
    try:
        heart.seen_group(uid, sender, content, now=now, name=label)
    except Exception as ex:
        print("心看群消息跳过", type(ex).__name__, flush=True)


def handle_message(bot, uid, m, spoken=None):
    """处理一条新消息。文字进防抖池，指令和图片在这里就地处理。"""
    now, qc, is_group = bot.now, bot.qc, uid in bot.groups
    name = bot.name_of(uid)
    sender, raw = _split(bot, uid, m)
    content = _content(bot, uid, m, raw)
    label = _sender_label(bot, uid, sender, m)
    try:
        card_url, card_summary = social.unpack_card(m)
    except Exception as ex:
        print("不支持的微信卡片消息，跳过解析：", type(ex).__name__, flush=True)
        card_url, card_summary = "", ""
    if not content and card_url:
        content = card_summary[:420]
    key = msg_key(m)
    from_others = _from_others(bot, m, sender)
    allowed = settings.send_allowed(uid)
    if content and from_others and allowed:
        _record_text(uid, m, content, sender)
        if is_group:
            _seen_group(uid, sender, content, label)

    # 群里只有冲我说的（@我或点我名）才当管理指令，"继续""说话"这类常用词不误触发
    is_owner = from_others and sender == str(memory.OWNER_ID)
    if (
        is_owner
        and (not is_group or _calls_me(bot, m, content))
        and owner.handle(bot, uid, content)
    ):
        return
    if bot.paused or bot.sleeping:
        return

    if (
        from_others
        and allowed
        and voice_input.is_voice(m)
        and (voice_input.group_voice_enabled() if is_group else voice_input.voice_enabled())
    ):
        if spoken is None:
            silk = voice_input.voice_bytes(bot.db, uid, m)
            bot.pending_voice[uid] = (bot.voice_pool.submit(voice_input.transcribe, silk), m)
            return False  # 识别完成前保留游标，其他会话照常收消息
        content = _voice_content(uid, m, sender, spoken) or content

    if content and from_others:
        reply = None
        if status_card.is_secret(content, bot.s["status_secret"]) and status_card.cooldown_ok(uid):
            kind = "status"
            try:
                reply = status_card.card(uid, is_owner=is_owner)
            except Exception as ex:
                print("状态卡生成失败:", type(ex).__name__, str(ex)[:160], flush=True)
        else:
            kind = "song"
            try:
                from xiaoqi_autosong_v1 import xiaoqi_song_hook as song_hook

                # 群里「来首/唱一首」得冲她说，不然「整首歌都很好听」也会被接；「点歌」开头的不用 @
                if not is_group or song_hook.explicit(content) or _calls_me(bot, m, content):
                    reply = song_hook.command(uid, content)
            except Exception as ex:
                print("点歌指令拦截跳过:", type(ex).__name__, ex, flush=True)
        if reply:
            # 也走发送队列：发不出去会重试，不会把整个进程带崩
            if allowed and queue_job(
                qc, uid, key, kind, content, now, speaker=sender, answer=reply
            ):
                print(
                    "状态卡已排队" if kind == "status" else "点歌回执已排队", repr(name), flush=True
                )
            return

    if is_group:
        qc.execute(
            "INSERT INTO group_activity(chat,seen) VALUES (?,?) ON CONFLICT(chat) DO UPDATE SET seen=excluded.seen",
            (uid, now.isoformat()),
        )
    media_type = message_media_type(m)
    saving = None
    if allowed and from_others:
        # 她刚说了"再发一次我直接收"：这人两分钟内重发的图/表情排一条收表情包
        saving = tools.pending_save(uid, sender, m)
        if saving:
            queue_job(
                qc,
                uid,
                "save:" + str(key),
                "mention" if is_group else "private",
                "收进表情包",
                now,
                speaker=sender,
                quote_media=saving,
            )
    if allowed and from_others and media_type == 47 and not saving:
        _observe_sticker(bot, uid, m, key, sender, label)
    if allowed and media_type in (3, 43):
        print(
            "检测到新媒体消息",
            repr(name),
            "类型",
            media_type,
            "local_id",
            m.get("local_id"),
            flush=True,
        )
        if from_others and not os.getenv("DASHSCOPE_API_KEY"):
            print("媒体识别跳过：未读取到 DASHSCOPE_API_KEY", flush=True)
        elif from_others:
            submit_new_media(bot.db, uid, m, now, key, sender, name)
    # 分享链接（B站/抖音/微博/小红书）当成这条消息带的媒体：回复前在后台解析看图
    link = sharelink.find_link(raw) if allowed and from_others and not m.get("_quote_media") else ""
    if link:
        m["_quote_media"] = {"kind": "link", "url": link}
        if not content:
            # 纯分享卡片没有正文：拿卡片标题当这句话，照常走路由
            title = re.search(r"<title>(.*?)</title>", raw, re.S)
            content = (
                "[分享了链接：%s]"
                % clean_text(html.unescape(title.group(1)) if title else link)[:80]
            )

    # 文字进防抖合流池：连发的几句合成一次回复
    if content and from_others:
        bot.debouncer.add(
            chat=uid,
            sender=sender,
            content=content,
            m=m,
            seq=int(m.get("sort_seq") or 0),
            key=key,
            sender_label=label,
            now=bot.debouncer.current_time(),
            my_wxid=bot.my_wxid,
        )


def _read_new(bot, uid):
    """读一个会话的新消息；读失败按会话退避，返回 None。"""
    if time.monotonic() < bot.inbox_retry_after.get(uid, 0):
        return None
    try:
        incoming = bot.db.get_new_messages(uid, since_seq=bot.cursors[uid], limit=100)
    except Exception as ex:
        failures = bot.inbox_failures.get(uid, 0) + 1
        bot.inbox_failures[uid] = failures
        delay = min(300, 5 * 2 ** min(failures - 1, 6))
        bot.inbox_retry_after[uid] = time.monotonic() + delay
        print(
            "收件箱读取异常，延迟%d秒重试" % delay,
            repr(bot.name_of(uid)),
            type(ex).__name__,
            flush=True,
        )
        return None
    if bot.inbox_failures.pop(uid, 0):
        print("收件箱读取已恢复", repr(bot.name_of(uid)), flush=True)
    bot.inbox_retry_after.pop(uid, None)
    return sorted(incoming, key=lambda m: int(m.get("sort_seq") or 0))


def _remember_stale(bot, uid, m):
    """过期的消息不回，但别人发的、许可内的文字照样记进聊天原文。"""
    sender, raw = _split(bot, uid, m)
    if not _from_others(bot, m, sender) or not settings.send_allowed(uid):
        return
    content = _content(bot, uid, m, raw)
    if content:
        _record_text(uid, m, content, sender, when=message_time(m))
        if uid in bot.groups:
            label = _sender_label(bot, uid, sender, m)
            _seen_group(uid, sender, content, label, now=message_time(m))


def scan(bot):
    """读所有会话的新消息，逐条处理并推进游标。一条消息处理出错只跳过这一条。"""
    _finish_stickers(bot)
    reap_vision()
    for uid in list(bot.chats) + list(bot.groups):
        if STOP.exists() or bot.stop_requested:
            return
        if uid in bot.chats and not settings.private_allowed(bot.s, uid):
            continue
        if uid not in bot.cursors:
            continue
        spoken = None
        if uid in bot.pending_voice:
            future, message = bot.pending_voice[uid]
            if not future.done():
                continue
            del bot.pending_voice[uid]
            incoming = (message,)
            try:
                spoken = future.result()
            except Exception as ex:
                print("语音识别未完成", repr(bot.name_of(uid)), type(ex).__name__, flush=True)
                spoken = ""
        else:
            incoming = _read_new(bot, uid) or ()
        for m in incoming:
            seq = int(m.get("sort_seq") or 0)
            if seq <= bot.cursors[uid]:
                continue
            stale = incoming_reason(m, bot.started_wall)
            try:
                if stale:
                    print("过期消息只记不回", repr(bot.name_of(uid)), stale, flush=True)
                    _remember_stale(bot, uid, m)
                elif handle_message(bot, uid, m, spoken) is False:
                    break
            except Exception:
                print("这条消息处理出错，已跳过", repr(bot.name_of(uid)), seq, flush=True)
                traceback.print_exc()
            bot.set_cursor(uid, seq)
            if bot.stop_requested:
                return


# ---------- 合流后的路由 ----------


def _ambient_ok(bot, uid):
    """没人叫她时插嘴的频率：离上次开口和上次插嘴都够久、这小时插嘴次数没满。"""
    now, q, qc = bot.now, bot.q, bot.qc
    gap = timedelta(seconds=q["group_unmentioned_min_interval_seconds"])
    last = qc.execute("SELECT spoken FROM group_activity WHERE chat=?", (uid,)).fetchone()
    if last and last[0] and now - parse_date(last[0]) < gap:
        return False
    if qc.execute(
        "SELECT 1 FROM jobs WHERE chat=? AND kind IN ('ambient','topic') AND received>=? LIMIT 1",
        (uid, (now - gap).isoformat()),
    ).fetchone():
        return False
    hourly = qc.execute(
        "SELECT COUNT(*) FROM jobs WHERE chat=? AND kind IN ('ambient','topic')"
        " AND status IN ('sent','partial') AND received>=?",
        (uid, (now - timedelta(hours=1)).isoformat()),
    ).fetchone()[0]
    return hourly < q["group_ambient_max_per_hour"]


def _ambient_roll(uid, interest=1.0):
    """插话放行概率：心给的系数（好奇、犯困、刚被嫌话多）乘这句有没有梗可接（interest），
    群里刚被冷落过再减半。心出错时只按 interest 掷。"""
    try:
        from xiaoqi_heart import relation

        factor = heart.budget(uid, kind="ambient")["ambient_factor"]
        if relation.snubbed(uid):
            factor *= 0.5
    except Exception as ex:
        print("插话概率读取跳过", type(ex).__name__, str(ex)[:80], flush=True)
        factor = 1.0
    return _roll() < factor * interest


def _fold_pending(qc, uid, sender):
    """这人上一段我还没回出去（排队、在想、想好了没发）：那条作废，合进这一段一起回，免得一人连说几句
    她就回几次。正在发的不动。返回被合掉那条的 (kind, payload, engaged, quote_media, vision)，没有返回 None。"""
    if not sender:
        return None
    row = qc.execute(
        "SELECT id,kind,payload,engaged,quote_media,vision_snapshot FROM jobs"
        " WHERE chat=? AND speaker=? AND kind IN (%s) AND status IN (%s) ORDER BY id DESC LIMIT 1"
        % (",".join("?" * len(CHAT_KINDS)), ",".join("?" * len(PENDING))),
        (uid, sender, *CHAT_KINDS, *PENDING),
    ).fetchone()
    if not row:
        return None
    qc.execute("UPDATE jobs SET status='skipped',detail='合进他后一句一起回' WHERE id=?", (row[0],))
    print("同一人连说：上一条合进这一段一起回", row[0], flush=True)
    return row[1:]


def route_burst(bot, burst):
    """合流好的一段话：判断回不回、按哪种回，排进队列。"""
    uid, sender, content = burst["chat"], burst["sender"], burst["content"]
    m, key, label = burst["raw_m"], burst["key"], burst["sender_label"]
    at_list = burst.get("at_list", [])
    is_group = uid in bot.groups
    name = bot.name_of(uid)
    s, q, qc, now = bot.s, bot.q, bot.qc, bot.now
    quote_media = next(
        (it["m"]["_quote_media"] for it in burst["items"] if it["m"].get("_quote_media")), None
    )

    kind, engaged, route = None, False, None
    explaining = looks_like_explaining_me(content)
    if not is_group:
        kind = "private"
    else:
        route, engaged = classify(
            bot.engagement,
            uid,
            sender,
            content,
            has_mention=burst["has_mention"],
            at_list=at_list,
            quote_targets=burst.get("quote_targets", []),
            my_wxid=bot.my_wxid,
            aliases=bot.my_names(),
            others=other_names(bot, uid),
            is_command=tools.is_command(content),
            explaining_me=explaining,
        )
        if route == "mention" and told_quiet(content):
            # classify 已经记下：这个群收着一阵（续聊窗口关掉，只接明确叫她的，不插嘴不评图）
            print("被嫌话多，这个群先收着", repr(name), flush=True)
        if route == "mention" and s["reply_to_mention"]:
            kind = "mention"
        elif (
            route is None
            and not explaining
            and s["proactive_enabled"]
            and q["group_unmentioned_replies"]
            and _ambient_ok(bot, uid)
            and _ambient_roll(uid, ambient_interest(content, bot.my_names()))
        ):
            kind = "ambient"

    if kind == "mention":
        suppress_ambient_jobs(qc, uid)  # 有人叫她，没发的插话作废，免得连发两条
        content = contextual_traceback(
            uid, sender, content, max_age_seconds=45.0
        )  # 空 @ 往前找他刚说的
    if kind in CHAT_KINDS:
        try:
            who = (
                name
                if not is_group
                else str(m.get("sender_nickname") or m.get("sender_name") or label or sender)
            )
            privacy.seen(uid, sender, kind, name=who)
        except Exception as ex:
            print("联系人记录跳过", type(ex).__name__, flush=True)
        try:
            heart.observe(uid, sender, content, kind, name=who)
        except Exception as ex:
            print("心情观察跳过", type(ex).__name__, str(ex)[:120], flush=True)
    if is_group:
        print(
            "群接话判断",
            repr(name),
            "处理类型",
            kind
            or {"elsewhere": "在跟别人说话", "trivial": "只有语气/表情，不接"}.get(route)
            or ("在跟别人解释我" if explaining else "未入队"),
            "发送者标记",
            m.get("sender_id"),
            flush=True,
        )

    city = weather_city(identity.strip_address(content)) if kind in ("private", "mention") else None
    if is_news_command(content):
        kind, content = "news", "最新"
    elif city:
        kind, content = "weather", city
    if not kind:
        return

    payload, vision, said = content, "", ""
    if kind in CHAT_KINDS:
        vision = sender_vision(qc, uid, sender, now)
        if take_caption(qc, uid, sender, now):
            print("图片与配文已合并", repr(name), flush=True)
        elif vision:
            said = settle_image_reply(qc, uid, sender, now)
            if said and kind == "ambient":
                print("插话跳过：刚就这张图回过", repr(name), flush=True)
                return
        payload = content.strip()
        if is_group and label:
            payload = f"{label}: {payload}"
        if is_group and at_list:
            try:
                hint = social_graph.format_mention_hint(
                    uid, at_list, my_wxid=bot.my_wxid, db=bot.db
                )
                if hint:
                    payload = f"{payload}\n{hint}"
            except Exception as ex:
                print("@ 提示生成跳过", type(ex).__name__, flush=True)
        if said:
            payload += f"\n【你刚就这张图回过：“{said[:80]}”，这次别重复那个意思】"
        if is_group and hushed(uid):
            payload += f"\n{HUSH_HINT}"
        prior = _fold_pending(qc, uid, sender)
        if prior:
            p_kind, p_payload, p_engaged, p_quote, p_vision = prior
            if p_kind == "mention" and kind == "ambient":
                kind, engaged = "mention", bool(p_engaged)
            elif p_kind == kind == "mention":
                engaged = engaged and bool(p_engaged)
            payload = f"{p_payload}\n{payload}"
            vision = vision or p_vision
            quote_media = quote_media or (json.loads(p_quote) if p_quote else None)
    jid = queue_job(
        qc,
        uid,
        key,
        kind,
        payload,
        datetime.fromtimestamp(message_time(m), now.tzinfo),
        speaker=sender,
        vision_snapshot=vision,
        engaged=engaged,
        quote_media=quote_media if kind in CHAT_KINDS else None,
    )
    if jid:
        if vision:
            print("视觉结果已绑定回复任务", repr(name), "字符数", len(vision), flush=True)
        print("已排队", kind, repr(name), "队列ID", jid, flush=True)


def route_bursts(bot):
    for burst in bot.debouncer.get_ready_bursts():
        try:
            route_burst(bot, burst)
        except Exception:
            print("这段消息路由出错，已跳过", repr(bot.name_of(burst["chat"])), flush=True)
            traceback.print_exc()
