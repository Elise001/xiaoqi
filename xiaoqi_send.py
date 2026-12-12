"""发送执行（主线程）：取一条待发回复，过时/许可检查，按节奏分条发出，回读确认后记账。

拟人停顿、条间间隔、等回执都用 bot.idle（协作式等待）：等的时候主线程照常收消息、收模型结果，
但不发送、不碰界面。
"""

import random
import re
from datetime import timedelta

import xiaoqi_browse as browse
import xiaoqi_heart as heart
import xiaoqi_learning as learning
import xiaoqi_media as media
import xiaoqi_memory as memory
import xiaoqi_media_gen as media_gen
import xiaoqi_mention as mention
import xiaoqi_rhythm as rhythm
import xiaoqi_settings as settings
import xiaoqi_social_graph as social_graph
import xiaoqi_transport as transport
from xiaoqi_common import in_daily_news_window, in_morning_news_window
from xiaoqi_messages import wants_voice
from xiaoqi_queue import job_reason, parse_date

# 明确没发出去（SendNotDelivered）的回复：短退避后重发，最多 3 次
SEND_MAX_ATTEMPTS = 3
SEND_RETRY_SECONDS = (5, 15)
# 微信界面整个不可用时多久再试一次（不算次数；过时的由发送前的新鲜度和队列最长保留时间作废）
UI_DOWN_RETRY_SECONDS = 30
# 回复里的 @ 协议标签 [[@名字]]
AT_TAG = re.compile(r"\[\[@([^\]]+)\]\]\s*")
_ATTACHMENT = re.compile(r"\[\[(image|file):([^\]]+)\]\]\s*")
# 程序认得的标记之外（模型自己编的 [[查一下…]]、[[无语:2]]、心情标签、[[表情:一句话]]），一律剥掉；
# 里面带方括号或换行的也算
_UNKNOWN_TAG = re.compile(
    r"\[\[(?!@[^\[\]\n]+\]\]|拍一拍\]\]|image:|file:|表情[:：]\s*[^\s\[\]]+\s*\]\]).*?\]\]\s*", re.S
)
# 发出去前最后一道：到这一步还剩的 [[…]] 都不该出现在聊天里
_ANY_TAG = re.compile(r"\[\[.*?\]\]\s*", re.S)
# 不是聊天内容的回复：状态卡、点歌回执、早报，不记进记忆/情感/社交
SERVICE_KINDS = ("status", "song", "morning_group_news")
# 这些回复按行拆成几条短气泡发，像真人连着说
CHAT_KINDS = ("private", "mention", "ambient", "topic")
PROACTIVE_PREFIX = "[情感系统主动问候]"
# delivered 里代表媒体的占位（不算气泡数）
_MEDIA_MARKS = ("[表情]", "[图片]", "[文件]")
# 她自己做的作品送达后记进聊天原文（约定 C5）
STATUS_NOTE = "[我发了一张状态卡]"


def undelivered_update(send_attempts, delivered_count, reason, now, ui_down=False):
    """明确没送达时任务怎么改：返回 (status, send_attempts, next_try, detail)。

    前几条气泡已经发出去就不重发（会重复），记成部分送达并写明断在哪；
    微信界面本身不可用时不算次数，每 UI_DOWN_RETRY_SECONDS 秒再试；
    其余一条都没发出去就短退避重发，满 SEND_MAX_ATTEMPTS 次记 failed。
    """
    reason = str(reason)[:200]
    tries = int(send_attempts or 0) + 1
    if delivered_count:
        return (
            "partial",
            tries,
            "",
            f"分条发送中断：已发出{delivered_count}条，其余未送达（{reason}）",
        )
    if ui_down:
        return (
            "ready",
            tries - 1,
            (now + timedelta(seconds=UI_DOWN_RETRY_SECONDS)).isoformat(),
            f"微信界面暂不可用，{UI_DOWN_RETRY_SECONDS}秒后再试：{reason}",
        )
    if tries < SEND_MAX_ATTEMPTS:
        delay = SEND_RETRY_SECONDS[min(tries, len(SEND_RETRY_SECONDS)) - 1]
        return (
            "ready",
            tries,
            (now + timedelta(seconds=delay)).isoformat(),
            f"第{tries}次未送达，{delay}秒后重发：{reason}",
        )
    return "failed", tries, "", f"连续{tries}次未送达：{reason}"


def wechat_window_alive(wx):
    """微信重启后主窗口的进程号会变，旧的 WeChat 对象就发不出消息了。"""
    gui = getattr(wx, "_gui", None)
    if gui is None:
        return False
    try:
        pid = gui._get_pid(gui.main_hwnd)
    except Exception:
        return False
    return bool(pid) and pid == getattr(gui, "pid", None)


def select_voice(uid, name, kind, original):
    """对方明确要语音、语音也可用时才走语音。"""
    if kind not in ("private", "mention", "ambient") or not settings.send_allowed(uid):
        return False
    if str(original or "").startswith(PROACTIVE_PREFIX) or not wants_voice(
        memory._newest(original)
    ):
        return False
    from xiaoqi_voice import voice_ready

    channel = "group" if str(uid).endswith("@chatroom") else "private"
    return bool(voice_ready(name, channel, is_requested=True))


# ---------- 作品记账：她自己唱的歌、画的图、做的视频、状态卡 ----------


def record_work(chat, note, key):
    """作品送达后记一条她自己说的聊天原文（同一个 key 只记一次）。"""
    try:
        memory.record(chat, "assistant", note, event_key="work:" + key)
    except Exception as ex:
        print("作品记账跳过", type(ex).__name__, str(ex)[:120], flush=True)


def record_media(chat, path):
    """她画的图送达后记一条她自己的作品（[我画了一张图：…]、[我改了一张图：…]）。

    在 send_next 调；描述由 media_gen.work_note 按生成记录给。
    """
    import xiaoqi_media_gen as media_gen

    note = media_gen.work_note(path)
    if note:
        record_work(chat, note, str(path))


# ---------- 分条：模型写的一行就是一条，长行在逗号处切，链接和 [[标签]] 不切断 ----------

# 默认值按设计 5.2 用特质基线算（话痨 45、精力平常）；xiaoqi_heart 在时由 budget() 给
BUBBLE_CHARS = 12
# 模型只写了一句"短句，短句"、两边字数都在这个范围内就拆两条（"哦，别人家的鱼"这种短起头不拆）
HALVE_RANGE = (4, 12)
# 正事（长回答、带链接、列条目）不按短句切：最多 3 条、每条可长
SERIOUS_LIMIT = 3
SERIOUS_CHARS = 60
SERIOUS_LEN = 90
GAP_RANGE = (0.6, 4.0)  # 条间间隔上下限（秒）

_KEEP = re.compile(r"https?://[!-~]+|\[\[[^\[\]\n]*\]\]")
# 引号里的一段（"做个视频，主题是…"这种举例）分条时不从中间切开
_QUOTED = re.compile(r"“[^“”\n]{1,40}”|\"[^\"\n]{1,40}\"|「[^「」\n]{1,40}」")
_URL = re.compile(r"https?://")
_LIST = re.compile(r"^\s*(?:\d+[.、)）]|[-·•])", re.M)
_LINE = re.compile(r"\s*(?:\n|<m>)\s*")
_ENDS = "。！？!?…~～；;"
_CLAUSE = re.compile(rf"[{_ENDS}]+|[，,]")
_SPACE = re.compile(r"\s+")
_LEAD_ACTION = re.compile(r"^[（\(][^）\)\n]{1,35}[）\)]\s*")
_TAIL_ACTION = re.compile(r"\s*[（\(][^）\)\n]{1,35}[）\)]\s*$")


def sanitize(text):
    """去掉程序不认识的 [[…]] 标记（含心情标签）、句首/句尾的舞台动作括号（"（探出头）"），收掉末尾连续句号。"""
    s = _UNKNOWN_TAG.sub("", str(text or "")).strip()
    for pattern in (_LEAD_ACTION, _TAIL_ACTION):
        while True:
            cleaned = pattern.sub("", s, count=1).strip()
            if cleaned == s:
                break
            s = cleaned
    return re.sub(r"[。\.]{2,}$", "。", s)


def is_serious(text):
    """长回答、带链接、列条目的算正事，不切成短句。"""
    plain = _KEEP.sub("", text)
    return bool(_URL.search(text) or _LIST.search(text)) or len(plain) > SERIOUS_LEN


def _breaks(line, pattern):
    """按分隔符切成 [文字, 切掉的分隔符]；句末标点留在文字里，逗号和空格并回去时还原。"""
    out, start = [], 0
    for m in pattern.finditer(line):
        ends = m.group()[0] in _ENDS
        piece = line[start : m.end() if ends else m.start()].strip()
        if piece:
            out.append([piece, "" if ends else m.group()[:1]])
        start = m.end()
    if line[start:].strip():
        out.append([line[start:].strip(), ""])
    return out


def _join(a, b):
    return [a[0] + a[1] + b[0], b[1]]


def _cut(line, chars):
    """超过目标字数两倍的一行：在句末/逗号处切（单句还太长再看空格），再按 1.5 倍目标字数打包。"""
    units = []
    for unit in _breaks(line, _CLAUSE):
        sub = _breaks(unit[0], _SPACE) if len(unit[0]) > chars * 2 else [unit]
        sub[-1][1] = unit[1]
        units += sub
    out = []
    for unit in units:
        if out and len(out[-1][0]) + len(out[-1][1]) + len(unit[0]) <= chars * 3 // 2:
            out[-1] = _join(out[-1], unit)
        else:
            out.append(unit)
    return out


def _halve(piece):
    """闲聊里"短句，短句"拆成两条，挑最靠中间的断点；拆不了返回 None。"""
    text, low, high = piece[0], *HALVE_RANGE
    best = None
    for m in _CLAUSE.finditer(text):
        ends = m.group()[0] in _ENDS
        left, right = text[: m.end() if ends else m.start()].strip(), text[m.end() :].strip()
        if low <= len(left) <= high and low <= len(right) <= high:
            if best is None or abs(len(left) - len(right)) < abs(len(best[0][0]) - len(best[1][0])):
                best = [[left, "" if ends else m.group()], [right, piece[1]]]
    return best


def _merge(pieces, limit):
    """超过条数上限：把最短的相邻两条并起来，最后一条不动。"""
    while len(pieces) > max(limit, 1):
        last = len(pieces) - 2 if len(pieces) > 2 else 1
        i = min(range(last), key=lambda k: len(pieces[k][0] + pieces[k + 1][0]))
        pieces[i : i + 2] = [_join(pieces[i], pieces[i + 1])]
    return pieces


def split(text, chars=BUBBLE_CHARS, serious=None):
    """返回要依次发送的若干条。闲聊不限条数（主人定过一次回复拆几条不限制）。

    模型写的换行（或 <m>）就是分条；单行超过目标字数两倍才在逗号处切；模型只写了一句
    "短句，短句"时拆成两条，自己分了行就不再拆。正事每条可长，合成最多 SERIOUS_LIMIT 条。
    [[@…]] 一律挪到第一条开头。
    """
    raw = sanitize(text)
    if not raw:
        return []
    ats = "".join(f"[[@{n}]]" for n in dict.fromkeys(n.strip() for n in AT_TAG.findall(raw)))
    raw = AT_TAG.sub("", raw).strip()
    if serious is None:
        serious = is_serious(raw)
    if serious:
        chars = SERIOUS_CHARS
    kept = []

    def keep(match):  # 引号里套着的链接/标签先还原，整段一起留
        kept.append(re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], match.group()))
        return f"\x00{len(kept) - 1}\x00"

    pieces = []
    for line in _LINE.split(_QUOTED.sub(keep, _KEEP.sub(keep, raw))):
        if line:
            cut = _cut(line, chars) if len(line) > chars * 2 else [[line, ""]]
            cut[-1][1] = "\n" if serious else " "
            pieces += cut
    if serious:
        pieces = _merge(pieces, SERIOUS_LIMIT)
    elif len(pieces) == 1:
        pieces = _halve(pieces[0]) or pieces
    parts = [
        sanitize(re.sub(r"\x00(\d+)\x00", lambda m: kept[int(m.group(1))], p[0])) for p in pieces
    ]
    parts = [p for p in parts if p]
    return [ats + (parts[0] if parts else "")] + parts[1:] if ats else parts


def budget(uid, speaker, kind, incoming):
    """这一轮怎么说：(每条目标字数, 节奏系数, 是否正事)。

    读 heart.budget()；心模块出错时用默认值。心没判成正事时给 None，交给 split 按回复本身再判一次。
    """
    try:
        b = heart.budget(uid, speaker, kind, incoming)
        return b["chars_per_bubble"], b["pace_factor"], b["serious"] or None
    except Exception as ex:
        print("表达参数用默认值", type(ex).__name__, str(ex)[:80], flush=True)
        return BUBBLE_CHARS, 1.0, None


def bubble_gap(part, pace=1.0):
    """条间间隔：下一条越长打字越久。"""
    low, high = GAP_RANGE
    typing = 0.25 * len(AT_TAG.sub("", part)) + random.uniform(0.2, 0.8)
    return round(min(high, max(low, typing * pace)), 2)


# ---------- 发送 ----------


def after_delivery(bot, uid, kind, jid, answer, speaker, bubbles=1):
    """确认发出去之后的记账：群活跃、接话窗口、聊天原文、心（含气泡数）、热榜已用。"""
    if uid.endswith("@chatroom"):
        bot.qc.execute(
            "INSERT INTO group_activity(chat,spoken) VALUES (?,?)"
            " ON CONFLICT(chat) DO UPDATE SET spoken=excluded.spoken",
            (uid, bot.now.isoformat()),
        )
        if kind in ("mention", "ambient", "topic"):
            bot.engagement.record_reply(uid, speaker, kind)
    if kind in SERVICE_KINDS:
        if kind == "status":
            record_work(uid, STATUS_NOTE, f"status:{jid}")
        return
    memory.record(uid, "assistant", answer, event_key="sent:" + str(jid), sender=speaker)
    try:
        heart.record_reply(uid, speaker, answer, bubbles)
    except Exception as ex:
        print("心的回复记账跳过", type(ex).__name__, flush=True)
    if kind in ("ambient", "mention", "private"):
        try:
            browse.note_said(uid, answer)
        except Exception as ex:
            print("热榜已用记录跳过", type(ex).__name__, flush=True)


def _expression_note(mid):
    with learning.connect() as c:
        row = c.execute("SELECT label,meaning FROM expressions WHERE id=?", (mid,)).fetchone()
    return f"「{row[0]}」，{row[1]}" if row else "表情"


def _gate(bot, uid, kind, received, name):
    """发之前最后一道检查：返回 (status, detail)；可以发返回 None。"""
    now = bot.now
    if kind == "morning_group_news":
        if not in_morning_news_window(now):
            return "expired", "已错过北京时间08:40–10:30早报发送窗口"
    if kind == "daily_news" and not in_daily_news_window(now):
        return "expired", "已错过上午的每日新闻"
    if (now - parse_date(received)).total_seconds() > bot.q["max_queue_age_hours"] * 3600:
        return "expired", "超过队列最长保留时间"
    if not settings.send_allowed(uid):
        return "held", "会话不在发送许可名单（xiaoqi_v4_send_allowlist.json）"
    if not uid.endswith("@chatroom") and not settings.private_allowed(bot.s, uid):
        return "held", "私聊对象不在 private_allowed_ids"
    if not name:
        return "held", "会话名无法唯一确认（通讯录里查不到或重名）"
    if kind in ("ambient", "topic") and not bot.s["proactive_enabled"]:
        return "skipped", "主动发言已关闭"
    return None


def _send_part(bot, uid, part, speaker, at_allowed, delivered, batch):
    """发一条气泡；群里第一个 [[@名字]] 尽量真 @，其余写成文字。返回之后还能不能真 @。"""
    if not uid.endswith("@chatroom"):
        text = _ANY_TAG.sub("", part).strip()
        if text:
            transport.send_wechat_private(bot.wx, bot.db, uid, text, batch=batch)
            delivered.append(text)
        return at_allowed
    tag = AT_TAG.search(part)
    if tag and at_allowed:
        kw = tag.group(1).strip()
        body = AT_TAG.sub(r"@\1 ", part[: tag.start()] + part[tag.end() :])
        body = _ANY_TAG.sub("", body).strip()
        try:
            transport.send_wechat_group_at(
                bot.wx, bot.db, uid, kw, body, speaker=speaker, batch=batch
            )
        except (mention.MentionError, transport.SendNotDelivered) as ex:
            # 点不准就不真 @，名字照写；会话本身的问题由下面的普通发送再报
            print("@ 没点成，改发文字", ex, flush=True)
        else:
            delivered.append(body)
            try:
                social_graph.record_at_usage(uid)  # @ 额度只在真 @ 成功后才算
            except Exception as ex:
                print("@ 额度记账跳过", ex, flush=True)
            return False
        at_allowed = False
    text = _ANY_TAG.sub("", AT_TAG.sub(r"@\1 ", part)).strip()
    if text:
        transport.send_wechat_group(bot.wx, bot.db, uid, text, batch=batch)
        delivered.append(text)
    return at_allowed


def _send_voice(bot, jid, uid, name, answer):
    """只发语音：确定没发出去返回 None（改发文字），否则返回 (status, detail)。"""
    from xiaoqi_voice import VoiceNotSent, latest_seq, send_voice_only, voice_landed

    before = latest_seq(bot.db, uid)
    channel = "group" if uid.endswith("@chatroom") else "private"
    try:
        send_voice_only(str(jid), name, answer, channel, is_requested=True, wait=bot.idle)
    except VoiceNotSent as ex:
        print("语音没发出去，改发文字", jid, ex, flush=True)
        return None
    if voice_landed(bot.db, uid, bot.my_wxid, before, wait=bot.idle):
        return "sent", "仅发送语音；已回读到这条语音"
    return "uncertain", "仅发送语音；发送器报成功，但数据库没回读到这条语音"


def _send_text(
    bot,
    jid,
    uid,
    kind,
    name,
    answer,
    expression,
    attachment,
    speaker,
    engaged,
    delivered,
    original="",
):
    """文字 + 表情 + 附件。返回 (status, detail)。"""
    is_group = uid.endswith("@chatroom")
    poke = "[[拍一拍]]" in answer
    answer = answer.replace("[[拍一拍]]", "").strip()
    chars, factor, serious = budget(uid, speaker, kind, memory._newest(original))
    parts = (split(answer, chars, serious) if kind in CHAT_KINDS else [answer]) if answer else []
    batch = transport.Batch()  # 这一次回复的几条共用会话名、wxid 和水位
    if parts:
        # 节奏：先等一会儿再开口；纯语气又刚回过就不接
        pace = rhythm.plan(
            kind, AT_TAG.sub("", answer).strip(), uid, engaged=bool(engaged), pace=factor
        )
        if pace["skip"]:
            print("节奏跳过", jid, kind, pace["reason"], flush=True)
            return "skipped", "节奏：" + pace["reason"]
        bot.idle(pace["delay"])
        at_allowed = False
        if is_group and "[[@" in answer:
            try:
                at_allowed = social_graph.check_at_permission(uid)[0]
            except Exception as ex:
                print("@ 额度检查跳过:", ex, flush=True)
        if len(parts) > 1:
            print("分条发送", jid, kind, len(parts), flush=True)
        for i, part in enumerate(parts):
            if i:
                bot.idle(bubble_gap(part, factor))
            at_allowed = _send_part(bot, uid, part, speaker, at_allowed, delivered, batch)
        rhythm.mark_spoken(uid)
    if poke:
        with transport.sending(getattr(bot.wx, "_gui", None)):
            rhythm.poke(bot.wx, name)
    if expression:
        transport.send_wechat_image(bot.wx, bot.db, uid, expression[1], batch, bot.idle)
        delivered.append("[表情]")
        try:
            learning.expression_sent(expression[0])
            media.remember_vision(
                bot.qc,
                media.file_md5(expression[1]),
                "我自己发的表情包：" + _expression_note(expression[0]),
            )
        except Exception as ex:
            print("表情记账跳过", type(ex).__name__, flush=True)
    if attachment:
        what, path = attachment
        send = transport.send_wechat_image if what == "image" else transport.send_wechat_file
        send(bot.wx, bot.db, uid, path, batch, bot.idle)
        delivered.append("[图片]" if what == "image" else "[文件]")
    if not delivered:
        return "skipped", "回复只剩动作描写，没有可发的内容"
    count = len(delivered)
    return "sent", "已按目标ID回读确认" + (f"（分{count}条）" if count > 1 else "")


def send_next(bot):
    """发一条到点的待发回复（主线程；停顿和等回执时照常收消息，发完才返回）。"""
    qc, now = bot.qc, bot.now
    row = qc.execute(
        "SELECT id,chat,kind,answer,received,payload,speaker,engaged,send_attempts"
        " FROM jobs WHERE status='ready' AND (next_try='' OR next_try<=?)"
        " ORDER BY received,id LIMIT 1",
        (now.isoformat(),),
    ).fetchone()
    if not row:
        return
    jid, uid, kind, answer, received, original, speaker, engaged, send_attempts = row

    def finish(status, detail=""):
        qc.execute("UPDATE jobs SET status=?,detail=? WHERE id=?", (status, detail, jid))

    # 主动私聊是她先开口、排队时故意延后 1～10 分钟，不按"回复别人"的新鲜期作废
    proactive = str(original or "").startswith(PROACTIVE_PREFIX)
    stale = None if proactive else job_reason(kind, received, bot.started_wall)
    if stale:
        print("已取消历史/过期回复", jid, stale, flush=True)
        return finish("expired", stale)
    attachment = expression = None
    if kind != "reminder":
        answer, expression = learning.split_expression(str(answer or "").strip())
        found = _ATTACHMENT.search(answer)
        if found:
            attachment = (found.group(1), found.group(2).strip())
            if not media_gen.recorded_attachment(uid, *attachment):
                return finish("held", "附件没有对应到本会话的已生成作品")
        answer = _UNKNOWN_TAG.sub("", _ATTACHMENT.sub("", answer)).strip()
    if not answer and expression is None and attachment is None:
        return finish("skipped")
    name = bot.name_of(uid)
    blocked = _gate(bot, uid, kind, received, name)
    if blocked:
        if blocked[0] == "held":
            print("回复已扣下", jid, kind, blocked[1], flush=True)
        return finish(*blocked)

    if kind != "reminder" and not uid.endswith("@chatroom"):
        answer = AT_TAG.sub(r"@\1 ", answer).strip()  # 私聊点不了名，名字照写
    finish("sending")
    delivered = []  # 已经确认发出去的气泡
    try:
        result = None
        if kind == "reminder":
            transport.send_wechat_private(bot.wx, bot.db, uid, answer)
            delivered.append(answer)
            result = ("sent", "提醒已按目标ID回读确认")
        elif (
            answer and not attachment and not expression and select_voice(uid, name, kind, original)
        ):
            result = _send_voice(bot, jid, uid, name, answer)
        if result is None:
            result = _send_text(
                bot,
                jid,
                uid,
                kind,
                name,
                answer,
                expression,
                attachment,
                speaker,
                engaged,
                delivered,
                original,
            )
        status, detail = result
        finish(status, detail)
        recorded = answer if status == "sent" else ""
        if status == "sent":
            print("队列发送成功", jid, kind, repr(name), flush=True)
        elif status == "uncertain":
            print("语音发送结果待核实", jid, repr(name), flush=True)
    except transport.SendNotDelivered as ex:
        status, tries, next_try, detail = undelivered_update(
            send_attempts,
            len(delivered),
            str(ex),
            now,
            ui_down=isinstance(ex, transport.WeChatUIDown),
        )
        qc.execute(
            "UPDATE jobs SET status=?,send_attempts=?,next_try=?,detail=? WHERE id=?",
            (status, tries, next_try, detail, jid),
        )
        recorded = "\n".join(delivered)
        print("消息未送达", jid, repr(name), detail, flush=True)
        bot.wechat_ready()  # 微信重启过的话立刻重新绑定，别等下一轮
    except Exception as ex:
        status = "uncertain"
        detail = f"已确认{len(delivered)}条，后续送达不确定：{type(ex).__name__}: {str(ex)[:180]}"
        finish(status, detail)
        recorded = "\n".join(delivered)
        print("发送结果不确定，禁止自动重发", jid, repr(name), type(ex).__name__, flush=True)
    # 记账放在发送判定之后：记账出错不能把已发出的回复改成"不确定"
    if recorded:
        try:
            bubbles = sum(1 for d in delivered if d not in _MEDIA_MARKS) or 1
            after_delivery(bot, uid, kind, jid, recorded, speaker, bubbles)
        except Exception as ex:
            print("发送后记账出错", jid, type(ex).__name__, str(ex)[:120], flush=True)
    if attachment and "[图片]" in delivered:
        record_media(uid, attachment[1])
