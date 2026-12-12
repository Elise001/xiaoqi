"""大肥鱼出列：一张谁都能喊、只念公开信息的状态卡。

公开区只说：在不在岗、醒了多久、今天回了多少条、手头在忙什么、
语音/点歌/检索开着没、表情库几张。
队列明细、会话名字、记忆、额度这些不进卡面，只有本人在私聊里发管理指令才碰得到。
"""

from contextlib import closing
import json
import re
import sqlite3
import time
from datetime import datetime

import xiaoqi_common as common
import xiaoqi_queue as queue
import xiaoqi_settings as settings

ROOT = common.ROOT
TRACE_LOG = ROOT / "logs" / "search_trace.jsonl"
SONG_DIR = ROOT / "xiaoqi_autosong_v1"

ALIASES = ("大肥鱼出列", "本鲸报数")
COOLDOWN_SECONDS = 10
_COOLDOWN = {}
MUTE_VOICE = ROOT / "MUTE_VOICE_XIAOQI"
SONG_SETTINGS = SONG_DIR / "autosong.json"
VOICE_ON = {"开语音", "打开语音", "开口说话"}
VOICE_OFF = {"关语音", "关掉语音", "别说话了"}
SONG_ON = {"开点歌", "打开点歌"}
SONG_OFF = {"关点歌", "关掉点歌"}


def voice_muted():
    return MUTE_VOICE.exists()


def _set_song_enabled(enabled):
    try:
        conf = json.loads(SONG_SETTINGS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        conf = {}
    conf["wechat_enabled"] = bool(enabled)
    SONG_SETTINGS.write_text(json.dumps(conf, ensure_ascii=False, indent=2), encoding="utf-8")


def owner_toggle(cmd):
    """本人专用的小开关：语音、点歌现开现关，不用重启。"""
    cmd = str(cmd or "").strip()
    if cmd in VOICE_ON:
        MUTE_VOICE.unlink(missing_ok=True)
        return "语音开回来了，被叫到我才开口。"
    if cmd in VOICE_OFF:
        MUTE_VOICE.write_text("1", encoding="utf-8")
        return "语音先关着，等你哪天说开。"
    if cmd in SONG_ON:
        _set_song_enabled(True)
        return "点歌开了，喊「点歌 歌名」就行。"
    if cmd in SONG_OFF:
        _set_song_enabled(False)
        return "点歌先关了，曲库还在，随时能开回来。"
    return None


def _norm(text):
    s = str(text or "").replace("@", "")
    return re.sub(r"[\s\W_]+", "", s)


def is_secret(text, secret=None):
    """喊暗号（设置里的 status_secret 或固定别名）就应答；前后带标点、@、多打几个字都不算错。"""
    body = _norm(text)
    if not body or len(body) > 40:
        return False
    return any(_norm(name) and _norm(name) in body for name in (secret, *ALIASES) if name)


def cooldown_ok(chat, now=None):
    """同一个群 10 秒内只应一次，免得有人拿暗号刷屏。"""
    now = time.time() if now is None else now
    last = _COOLDOWN.get(chat, 0)
    if now - last < COOLDOWN_SECONDS:
        return False
    _COOLDOWN[chat] = now
    return True


def _scalar(sql, args=()):
    try:
        with closing(sqlite3.connect(str(queue.QUEUE_DB), timeout=3)) as con:
            row = con.execute(sql, args).fetchone()
        return None if row is None else row[0]
    except (sqlite3.Error, OSError):
        return None


def _uptime_text():
    try:
        import psutil

        started = psutil.Process().create_time()
    except Exception:
        return None
    total = max(0, int(time.time() - started))
    hours, rest = divmod(total, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours} 小时 {minutes} 分"
    return f"{minutes} 分钟"


def _ago(iso_text):
    try:
        then = datetime.fromisoformat(str(iso_text))
    except (TypeError, ValueError):
        return None
    delta = (datetime.now(then.tzinfo) - then).total_seconds()
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    return f"{int(delta // 3600)} 小时前"


def _search_count_today(today):
    try:
        lines = TRACE_LOG.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    return sum(1 for line in lines if f'"ts": "{today}' in line)


def _song_state(today_start):
    try:
        from xiaoqi_autosong_v1.song_engine import rows, settings as song_settings

        conf = song_settings()
        catalog = rows()
    except Exception:
        return None
    available = [row for row in catalog if str(row.get("status")) == "可点歌"]
    today_plays = 0
    try:
        for path in (SONG_DIR / "jobs").glob("*.json"):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if float(job.get("created", 0)) >= today_start:
                today_plays += 1
    except OSError:
        pass
    return {
        "enabled": bool(conf.get("wechat_enabled", True)),
        "songs": len(available),
        "today": today_plays,
    }


def _voice_state(chat, kind):
    try:
        from xiaoqi_voice import voice_ready

        ready = bool(voice_ready(chat, kind=kind))
    except Exception:
        ready = False
    today_iso = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    sent = _scalar(
        "SELECT COUNT(*) FROM jobs WHERE detail LIKE '%仅发送语音%' AND received>=?",
        (today_iso,),
    )
    return {"ready": ready, "today": sent}


def card(chat, is_owner=False, now=None):
    """拼一张状态卡。任何一句取不到数就省掉那一行，不拿假数字撑场面。"""
    now = now or datetime.now()
    today_iso = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    kind = "group" if str(chat).endswith("@chatroom") else "private"
    paused = settings.owner_paused()

    lines = []
    head = "【大肥鱼出列】"
    head += "暂停中——回复先攒着，等老大放行" if paused else "在岗"
    uptime = _uptime_text()
    if uptime:
        head += f"，醒着 {uptime}"
    lines.append(head)

    sent_today = _scalar(
        "SELECT COUNT(*) FROM jobs WHERE status IN ('sent','partial') AND received>=?", (today_iso,)
    )
    pending = _scalar(
        "SELECT COUNT(*) FROM jobs WHERE status IN (%s)" % ",".join("?" * len(queue.PENDING)),
        queue.PENDING,
    )
    last_sent = _scalar("SELECT MAX(received) FROM jobs WHERE status IN ('sent','partial')")
    bits = []
    if sent_today is not None:
        bits.append(f"今天回过 {sent_today} 条")
    if pending:
        bits.append(f"手上还压着 {pending} 条")
    if bits:
        lines.append("，".join(bits))

    busy = None
    if pending:
        busy = "手头有没回完的消息"
    elif last_sent:
        ago = _ago(last_sent)
        if ago in ("刚刚",) or (ago and ago.endswith("分钟前") and int(ago.split()[0]) <= 5):
            busy = "刚在回消息"
    if busy:
        lines.append(f"刚在忙：{busy}")
    elif last_sent:
        lines.append(f"刚在忙：摸鱼中（上次开口 {_ago(last_sent)}）")

    voice = _voice_state(chat, kind)
    if voice_muted():
        voice_line = "语音 关（老大关了）"
    else:
        voice_line = "语音 " + ("开，被叫到才开口" if voice["ready"] else "开不了（缺模型或声卡）")
    if voice["today"]:
        voice_line += f"｜今天 {voice['today']} 条"
    lines.append(voice_line)

    song = _song_state(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    if song:
        lines.append(
            "点歌 "
            + ("开" if song["enabled"] else "关了")
            + f"｜曲库 {song['songs']} 首｜今天点了 {song['today']} 次"
        )

    search_today = _search_count_today(now.strftime("%Y-%m-%d"))
    search_line = "检索 开（DeepSeek 官方搜索）"
    if search_today is not None:
        search_line += f"｜今天查了 {search_today} 次"
    try:
        import xiaoqi_learning as learning

        search_line += f"｜表情库 {learning.count_expressions()} 张"
    except Exception:
        pass
    lines.append(search_line)

    if is_owner:
        lines.append("管理：『暂停回复』『恢复回复』『停止运行』只认本人私聊")
    return "\n".join(lines)
