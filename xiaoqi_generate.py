"""后台生成：把排队的任务交给线程池里的模型，收结果，失败按退避重试。"""

from datetime import timedelta

from xiaoqi_media_context import quoted_vision
from xiaoqi_queue import job_reason, parse_date, timestamp
from xiaoqi_replies import generate_reply

# 模型调用失败（多是网络抖动）后第 N 次重试前等多久：越等越久，给代理/网络留出恢复时间
AI_RETRY_SECONDS = (10, 30, 60, 120)
AI_RETRY_MARGIN = 15  # 重试本身生成要花的时间，算过期时一并留出
# 同优先级按 ID 先来后到；表情收录这类后台活排最后
_PRIORITY = "CASE kind WHEN 'private' THEN 0 WHEN 'mention' THEN 1 WHEN 'ambient' THEN 2 ELSE 3 END"


def ai_retry_update(attempt, max_retries, kind, received, now, started, max_age_hours, error):
    """模型生成失败后任务怎么改：返回 (status, next_try, detail)。

    次数用完记 failed；退避后再试时回复已经过时（按新鲜度和 max_queue_age）
    就直接 expired，不拖到很久以后再发一条过时的话。
    """
    error = str(error)[:150]
    if attempt >= max_retries:
        return "failed", "", error
    delay = AI_RETRY_SECONDS[min(attempt, len(AI_RETRY_SECONDS)) - 1]
    retry_at = now + timedelta(seconds=delay)
    ready_at = (retry_at + timedelta(seconds=AI_RETRY_MARGIN)).timestamp()
    stale = job_reason(kind, received, started, now=ready_at)
    if not stale and (ready_at - timestamp(received)) > max_age_hours * 3600:
        stale = "超过队列最长保留时间"
    if stale:
        return "expired", "", f"等{delay}秒再试就过时了（{stale}）：{error}"
    return "queued", retry_at.isoformat(), f"第{attempt}次生成失败，{delay}秒后重试：{error}"


def generate_job(
    bot,
    jid,
    chat,
    kind,
    payload,
    speaker,
    vision_snapshot,
    source_key,
    received,
    quote_media,
    engaged,
):
    """后台线程：引用了图片/表情、发了分享链接，就先补上视觉描述，再交给模型。

    engaged=1 是续聊窗口里没明确叫她的一句（xiaoqi_inbox 定），按 followup 生成：可以跳过。
    """
    if quote_media:
        try:
            seen = quoted_vision(bot.db, chat, speaker, quote_media, bot.now)
            if seen:
                vision_snapshot = f"{seen}\n{vision_snapshot}".strip()
        except Exception as ex:
            print("引用图片/链接识别跳过", type(ex).__name__, str(ex)[:120], flush=True)
    return generate_reply(
        bot.persona,
        kind,
        payload,
        bot.client,
        chat,
        speaker,
        vision_snapshot,
        source_key,
        parse_date(received).timestamp(),
        jid,
        followup=bool(engaged),
        quote_media=quote_media,
    )


def collect(bot):
    """收已经算完的结果。任务在算的时候被暂停/抢占取消了，结果就丢掉（只改仍在 generating 的）。"""
    qc = bot.qc
    for jid, (future, _chat) in list(bot.active.items()):
        if not future.done():
            continue
        del bot.active[jid]
        try:
            answer = future.result()
        except Exception as ex:
            attempt, kind, received = qc.execute(
                "SELECT attempts,kind,received FROM jobs WHERE id=?", (jid,)
            ).fetchone()
            status, next_try, detail = ai_retry_update(
                attempt,
                bot.q["max_ai_retries"],
                kind,
                received,
                bot.now,
                bot.started_wall,
                bot.q["max_queue_age_hours"],
                ex,
            )
            qc.execute(
                "UPDATE jobs SET status=?,next_try=?,detail=? WHERE id=? AND status='generating'",
                (status, next_try, detail, jid),
            )
            print("AI生成异常", jid, type(ex).__name__, detail[:60], flush=True)
            continue
        qc.execute(
            "UPDATE jobs SET answer=?,status=? WHERE id=? AND status='generating'",
            (answer or "", "ready" if answer else "skipped", jid),
        )
        print("AI完成", jid, "已生成" if answer else "决定跳过", flush=True)


def dispatch(bot):
    """线程池有空位就取下一条到点的任务；同一会话同时只算一条。"""
    if bot.client is None:
        return
    qc = bot.qc
    busy = {chat for _future, chat in bot.active.values()}
    while len(bot.active) < bot.q["max_parallel_ai"]:
        sql = (
            "SELECT id,chat,kind,payload,speaker,vision_snapshot,event_key,received,quote_media,engaged"
            " FROM jobs WHERE status='queued' AND (next_try='' OR next_try<=?)"
        )
        params = [bot.now.isoformat()]
        if busy:
            sql += " AND chat NOT IN (%s)" % ",".join("?" * len(busy))
            params += sorted(busy)
        row = qc.execute(sql + f" ORDER BY {_PRIORITY},id LIMIT 1", params).fetchone()
        if not row:
            return
        jid, chat = row[0], row[1]
        qc.execute("UPDATE jobs SET status='generating',attempts=attempts+1 WHERE id=?", (jid,))
        bot.active[jid] = (bot.pool.submit(generate_job, bot, jid, chat, *row[2:]), chat)
        busy.add(chat)
