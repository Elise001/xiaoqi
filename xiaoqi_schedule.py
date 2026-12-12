"""定时与主动任务：提醒、早报、每日新闻、主动私聊、群里冒泡，以及刷热榜/自学/视频/点歌这些后台轮询。

主循环每 2 秒跑一遍，这里的活大多读盘或查库，按各自的间隔节流，不每轮都做。
要调模型、开浏览器的慢活（贴吧补课、"要不要主动开口"）放进后台线程，照 browse.maybe_tick 的写法，
主线程不等。
"""

import json
from contextlib import closing
import threading
import time
from datetime import timedelta

import xiaoqi_browse as browse
import xiaoqi_privacy as privacy
import xiaoqi_identity as identity
import xiaoqi_learning as learning
import xiaoqi_memory as memory
import xiaoqi_proactive as proactive
import xiaoqi_settings as settings
import xiaoqi_tools as tools
import xiaoqi_transport as transport
from xiaoqi_common import BJ, STOP, in_daily_news_window, in_morning_news_window
from xiaoqi_queue import PENDING, parse_date, prune_jobs, queue_add, queue_connection, queue_job

STUDY_INTERVAL = 300
# 群早报目标群（可在 config.json 的 morning_news_rooms 配置，也可留空）
MORNING_NEWS_ROOMS: set[str] = set()


def _morning_news_rooms():
    rooms = set(MORNING_NEWS_ROOMS)
    try:
        cfg = json.loads((memory.ROOT / "config.json").read_text(encoding="utf-8-sig"))
        for room in cfg.get("morning_news_rooms") or ():
            if str(room).strip():
                rooms.add(str(room).strip())
    except Exception:
        pass
    return rooms


# 停机后（心跳断档超过 xiaoqi_health.OUTAGE_SECONDS）先安分十分钟再自己起话头，主动私聊要等半小时；
# 只是重启的话在线时间接着算，不重新等
TOPIC_GRACE = 10 * 60
PRIVATE_GRACE = 30 * 60
# 同一时间只问一次模型"要不要主动开口"、只开一个贴吧补课
_DECIDING = threading.Lock()
_STUDYING = threading.Lock()


def _due(bot, name, seconds):
    """这项活离上次做满 seconds 秒了没有；到了就记下这次。"""
    now = time.monotonic()
    if now < bot.timers.get(name, 0):
        return False
    bot.timers[name] = now + seconds
    return True


def collect_study(bot):
    if bot.study_future is not None and bot.study_future.done():
        try:
            bot.study_future.result()
        except Exception as ex:
            print("自主学习本轮未完成", type(ex).__name__, flush=True)
        bot.study_future = None


def start_study(bot):
    """空闲学习在单独线程跑，上一轮没完就不开新的。"""
    if bot.client is None or bot.study_future is not None or not _due(bot, "study", STUDY_INTERVAL):
        return
    bot.study_future = bot.study_pool.submit(learning.study, bot.client, identity.role(bot.persona))


def reminders(bot):
    if not _due(bot, "reminders", 15) or not tools.config()["enable_reminders"]:
        return

    def enqueue(chat, rid, note):
        text = ("提醒你：" + note)[:300]
        if queue_job(bot.qc, chat, f"x7-reminder-{rid}", "reminder", text, bot.now, answer=text):
            print("提醒任务排队", rid, repr(bot.chats.get(chat)), flush=True)

    try:
        tools.dispatch_reminders(bot.chats.keys(), enqueue)
    except Exception as ex:
        print("提醒调度暂不可用", type(ex).__name__, str(ex)[:140], flush=True)


def morning_news(bot):
    """北京时间 08:40–10:30 给三幻群排一条早报（她 08:40 不在线、微信登出了，回来后补）；
    08:40 起给老大排每日新闻。每天各一次。"""
    bj = bot.now.astimezone(BJ)
    day = bj.date().isoformat()
    if in_morning_news_window(bot.now):
        rooms = _morning_news_rooms()
        for gid, gname in bot.groups.items():
            if gid not in rooms:
                continue
            key = "morning-group-news:" + day
            if (gid, key) in bot.done_today or transport.resolve_group_name(bot.db, gid) is None:
                continue
            if queue_add(bot.qc, gid, key, "morning_group_news", day, bot.now):
                print("八点四十群早报已排队", repr(gname), day, flush=True)
            bot.done_today.add((gid, key))
    now = bot.now
    owner = str(memory.OWNER_ID)
    key = "daily-news:" + day
    if (
        in_daily_news_window(now)
        and (owner, key) not in bot.done_today
        and owner in bot.chats
        and settings.private_allowed(bot.s, owner)
    ):
        # 单独一种 kind：不按"回复别人 180 秒就过时"作废（11-05 微信 08:50 才回来，这条就过期了）
        if queue_add(bot.qc, owner, key, "daily_news", "最新", now):
            print("给老大排队每日新闻", day, flush=True)
        bot.done_today.add((owner, key))


def withdraw_stale_proactive(bot):
    """主动消息排队后会随机等一会儿再发；等的时候对方先开口了，就不发了。"""
    now = bot.now.isoformat()
    withdrawn = bot.qc.execute(
        "UPDATE jobs SET status='skipped',detail='等着发的时候群里有人说话了'"
        " WHERE kind='topic' AND status='queued' AND next_try>? AND EXISTS("
        "SELECT 1 FROM group_activity g WHERE g.chat=jobs.chat AND g.seen>jobs.received)",
        (now,),
    ).rowcount
    withdrawn += bot.qc.execute(
        "UPDATE jobs SET status='skipped',detail='等着发的时候对方先来消息了'"
        " WHERE kind='private' AND status='queued' AND next_try>?"
        " AND payload LIKE '[情感系统主动问候]%' AND EXISTS("
        "SELECT 1 FROM jobs j WHERE j.chat=jobs.chat AND j.id>jobs.id)",
        (now,),
    ).rowcount
    if withdrawn:
        print("对方先说话了，撤回待发的主动消息", withdrawn, flush=True)


def _has_pending(qc, chat):
    return qc.execute(
        "SELECT 1 FROM jobs WHERE chat=? AND status IN (?,?,?,'sending') LIMIT 1", (chat, *PENDING)
    ).fetchone()


def _in_background(lock, work, *args):
    """慢活放进后台线程，lock 管同一时间只跑一个；没抢到锁返回 False（这轮不做）。"""
    if not lock.acquire(blocking=False):
        return False

    def run():
        try:
            work(*args)
        except Exception as ex:
            print("后台任务出错", work.__name__, type(ex).__name__, str(ex)[:150], flush=True)
        finally:
            lock.release()

    threading.Thread(target=run, daemon=True, name=work.__name__).start()
    return True


MISS_MIN = 1.2  # 想念度到这儿才主动找


def _missed(candidates):
    """按想念度从高到低，只留想到 MISS_MIN 的。"""
    from xiaoqi_heart import relation

    scored = [(relation.miss(uid), uid, seen) for uid, seen in candidates]
    return [(uid, seen) for score, uid, seen in sorted(scored, reverse=True) if score >= MISS_MIN]


def _queue_private(qc, friend, name, now, last_seen, lines, takes, note, why, conf):
    key = "emotion-proactive:" + friend + ":" + now.date().isoformat()
    payload = proactive.private_payload(now, last_seen, lines, note)
    if queue_add(qc, friend, key, "private", payload, now, speaker=friend):
        send_at = now + timedelta(seconds=proactive.delay(conf, "private"))
        qc.execute(
            "UPDATE jobs SET next_try=? WHERE chat=? AND event_key=?",
            (send_at.isoformat(), friend, key),
        )
        privacy.mark_proactive_queued(friend)
        browse.mark_used(friend, takes)
        print("主动私聊已排队", repr(name), f"{send_at:%H:%M:%S} 发", why, flush=True)


def _decide_private(client, friend, name, now, last_seen, lines, takes, note, why, conf):
    """后台线程：问模型要不要主动私聊，要的话自己排队（用自己的队列连接）。"""
    speak, next_minutes, reason = proactive.decide(
        client,
        f"你在想要不要主动私聊{name or '这位朋友'}，{why}。",
        lines,
        note,
        proactive.PRIVATE_NEXT_MINUTES,
    )
    if not speak:
        proactive.snooze(friend, now, next_minutes)
        return
    with closing(queue_connection()) as qc:
        if _has_pending(qc, friend):  # 问的这会儿对方先来消息了
            return
        _queue_private(
            qc, friend, name, now, last_seen, lines, takes, note, why + "；" + reason, conf
        )


def proactive_private(bot, conf):
    """找一位最想的朋友主动私聊；一轮最多一个人。要问模型的话放到后台问。"""
    if _DECIDING.locked():
        return
    now = bot.now
    for friend, last_seen in _missed(privacy.proactive_candidates(set(bot.chats))):
        if not settings.send_allowed(friend) or not settings.private_allowed(bot.s, friend):
            continue
        if _has_pending(bot.qc, friend):
            continue
        ok, why = proactive.private_gate(friend, now, last_seen, conf)
        if not ok:
            continue
        lines = proactive.recent_lines(friend)
        takes = browse.recent_takes(friend, 2)
        note = browse.format_takes(takes)
        args = (friend, bot.chats.get(friend), now, last_seen, lines, takes, note, why, conf)
        if conf["model_decides"]:
            _in_background(_DECIDING, _decide_private, bot.client, *args)
        else:
            _queue_private(bot.qc, *args)
        return


def _queue_topic(qc, uid, name, now, today_topics, takes, note, conf):
    day = now.date().isoformat()
    key = "topic:" + day + ":" + str(today_topics)
    if queue_add(qc, uid, key, "topic", proactive.topic_payload(name, now, note), now):
        send_at = now + timedelta(seconds=proactive.delay(conf, "group"))
        qc.execute(
            "UPDATE jobs SET next_try=? WHERE chat=? AND event_key=?",
            (send_at.isoformat(), uid, key),
        )
        qc.execute(
            "UPDATE group_activity SET topic_date=?,topics=? WHERE chat=?",
            (day, today_topics + 1, uid),
        )
        browse.mark_used(uid, takes)
        print("主动话题排队", repr(name), f"{send_at:%H:%M:%S} 发", flush=True)


def _decide_topic(client, uid, name, why, now, today_topics, takes, note, conf):
    """后台线程：问模型要不要在群里冒泡，要的话自己排队。

    排队时 received 记的是开始问的时刻：问的这会儿群里有人说话了，withdraw_stale_proactive 会撤掉。
    """
    speak, next_minutes, reason = proactive.decide(
        client,
        f"你在微信群【{name}】里潜水，{why}，在想要不要冒个泡。",
        proactive.recent_lines(uid),
        note,
        proactive.GROUP_NEXT_MINUTES,
    )
    if not speak:
        proactive.snooze(uid, now, next_minutes)
        print("主动冒泡按住", repr(name), reason, f"{next_minutes} 分钟后再看", flush=True)
        return
    with closing(queue_connection()) as qc:
        if _has_pending(qc, uid):
            return
        _queue_topic(qc, uid, name, now, today_topics, takes, note, conf)


def group_topics(bot, conf):
    """群里冷场一阵子了，自己起个话头；每群每天有上限，模型可以决定先不说（放到后台问）。"""
    now, qc = bot.now, bot.qc
    day = now.date().isoformat()
    for uid, name in bot.groups.items():
        if _DECIDING.locked():
            return  # 后台还在问上一个，别的群下一轮再看
        activity = qc.execute(
            "SELECT seen,spoken,topic_date,topics FROM group_activity WHERE chat=?", (uid,)
        ).fetchone()
        if not activity or not activity[0]:
            continue
        seen, spoken, topic_date, topics = activity
        today_topics = topics if topic_date == day else 0
        ok, why = proactive.gate(
            uid, now, parse_date(seen), parse_date(spoken), day_count=today_topics, conf=conf
        )
        if not ok:
            if "念头" in why:
                print("主动冒泡按住", repr(name), why, flush=True)
            continue
        if transport.resolve_group_name(bot.db, uid) is None or _has_pending(qc, uid):
            continue
        takes = browse.recent_takes(uid, 2)
        note = browse.format_takes(takes)
        if conf["model_decides"]:
            args = (uid, name, why, now, today_topics, takes, note, conf)
            _in_background(_DECIDING, _decide_topic, bot.client, *args)
        else:
            _queue_topic(qc, uid, name, now, today_topics, takes, note, conf)


def _study_tieba(now, client):
    studied = browse.study_tick(now, client=client, interval_minutes=30)
    if studied:
        print("去三幻吧补了课", studied, flush=True)


def surf(bot):
    """刷热榜（自己开后台线程）、去贴吧补课（要开浏览器、调模型，放后台；自己控制频率）。"""
    try:
        browse.maybe_tick(bot.now, client=bot.client)
    except Exception as ex:
        print("刷热榜跳过", type(ex).__name__, str(ex)[:100], flush=True)
    if _due(bot, "tieba", 60):
        _in_background(_STUDYING, _study_tieba, bot.now, bot.client)


def prune(bot):
    """每天一次：删掉 30 天前就已了结的任务。"""
    if not _due(bot, "prune_jobs", 86400):
        return
    removed = prune_jobs(bot.qc, bot.now)
    if removed:
        print("清理了30天前的旧任务", removed, flush=True)


def songs(bot):
    """点歌做好了就发一段（发送函数走主程序的许可检查）。"""
    try:
        from xiaoqi_autosong_v1.xiaoqi_song_hook import dispatch_one

        dispatch_one(
            allowed=lambda uid: (
                not settings.owner_paused()
                and not STOP.exists()
                and settings.send_allowed(uid)
                and (uid in bot.groups or settings.private_allowed(bot.s, uid))
            ),
            resolve_name=bot.name_of,
            send_text=bot.send_text,
            paused=False,
            wait=bot.idle,
        )
    except Exception as ex:
        print("点歌调度暂不可用:", str(ex)[:200], flush=True)


def tick(bot, gui):
    """醒着、没暂停时每轮调一次。gui：微信窗口这轮能用（点歌、视频要发东西）。"""
    collect_study(bot)
    start_study(bot)
    if not bot.auto_send:
        return
    if gui:
        songs(bot)
    morning_news(bot)
    reminders(bot)
    withdraw_stale_proactive(bot)
    prune(bot)
    if not STOP.exists():
        surf(bot)
    online = time.time() - bot.online_since
    if bot.client is None:
        return
    conf = None
    if online >= PRIVATE_GRACE and bot.wx is not None and _due(bot, "proactive_private", 60):
        conf = proactive.settings()
        try:
            proactive_private(bot, conf)
        except Exception as ex:
            print("主动私聊调度跳过", type(ex).__name__, str(ex)[:150], flush=True)
    if (
        online >= TOPIC_GRACE
        and bot.q["topic_starter_enabled"]
        and bot.s["proactive_enabled"]
        and _due(bot, "topics", 30)
    ):
        group_topics(bot, conf or proactive.settings())
