"""Shared paths, model options and local message helpers."""

import hashlib
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG = ROOT / "config.json"
STOP = ROOT / "STOP_XIAOQI"
SYSTEM_IDS = {"filehelper", "newsapp", "fmessage", "weixin", "medianote"}
BJ = timezone(timedelta(hours=8))  # 早报等按北京时间排
MORNING_NEWS_FROM, MORNING_NEWS_UNTIL = (8, 40), (10, 30)


def in_morning_news_window(now):
    local = now.astimezone(BJ)
    return MORNING_NEWS_FROM <= (local.hour, local.minute) < MORNING_NEWS_UNTIL


def in_daily_news_window(now):
    local = now.astimezone(BJ)
    return MORNING_NEWS_FROM <= (local.hour, local.minute) < (11, 0)


def text_terms(value):
    """Chinese character bigrams and Latin tokens for small local text collections."""
    terms = set()
    stop = {
        "今天",
        "现在",
        "这个",
        "那个",
        "什么",
        "怎么",
        "一下",
        "可以",
        "知道",
        "就是",
        "然后",
        "我们",
        "你们",
        "大家",
        "我的",
        "你的",
        "谢谢",
    }
    for segment in re.findall(r"[a-z0-9_]{2,}|[\u4e00-\u9fff]+", str(value).casefold()):
        if re.fullmatch(r"[\u4e00-\u9fff]+", segment):
            terms.update(segment[i : i + 2] for i in range(len(segment) - 1))
            if 2 <= len(segment) <= 8:
                terms.add(segment)
        else:
            terms.add(segment)
    return terms - stop


def speech_environment():
    """Local model workers receive their paths and offline mode, without chat API credentials."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"DEEPSEEK_API_KEY", "DASHSCOPE_API_KEY"}
    }
    env.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONIOENCODING="utf-8")
    return env


def now_local():
    return datetime.now().astimezone()


# 建表语句同一个库只跑一次：这些 connect() 每条消息都会开一次，重复 DDL 很浪费。
_SCHEMA_DONE = set()


def schema_once(con, path, create):
    """create(con) 只在该库第一次连上时执行，之后只做普通连接。"""
    key = str(Path(path).resolve())
    if key in _SCHEMA_DONE:
        return False
    create(con)
    con.commit()
    _SCHEMA_DONE.add(key)
    return True


def _to_minute_of_day(val):
    if hasattr(val, "hour") and hasattr(val, "minute"):
        return val.hour * 60 + val.minute
    if isinstance(val, (tuple, list)) and len(val) >= 2:
        return int(val[0]) * 60 + int(val[1])
    if isinstance(val, str):
        s = val.strip().replace(".", ":")
        if ":" in s:
            parts = s.split(":")
            if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
                return int(parts[0]) * 60 + int(parts[1])
        if s.isdigit():
            return int(s) * 60
    if isinstance(val, (int, float)):
        h = int(val)
        frac = val - h
        m = int(round(frac * 100)) if frac > 0 else 0
        return h * 60 + m
    return 0


def in_quiet_hour(curr, start, end):
    if isinstance(curr, datetime) and curr.tzinfo is not None:
        curr = curr.astimezone(BJ)
    c = _to_minute_of_day(curr)
    s = _to_minute_of_day(start)
    e = _to_minute_of_day(end)
    if s == e:
        return False
    if s < e:
        return s <= c < e
    return c >= s or c < e


def msg_key(message):
    fields = ("sort_seq", "local_id", "create_time", "sender_id", "content")
    return hashlib.sha256(
        "|".join(str(message.get(f, "")) for f in fields).encode("utf-8")
    ).hexdigest()


def is_text(m):
    if m.get("type") in ("文本", "text", 1) and bool(str(m.get("content") or "").strip()):
        return True
    # WeChat quote reply (refermsg / appmsg type 57)
    content = str(m.get("content") or "")
    if "<refermsg>" in content and "<appmsg>" in content:
        return True
    return False


def chat_model(cfg=None):
    """Return the configured text model."""
    if cfg is None:
        cfg = json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    model = str(cfg.get("chat_model") or "deepseek-flash").strip()
    if not model:
        raise ValueError("config.json chat_model must not be empty")
    return model


def chat_request_options(cfg=None, serious=False):
    """DeepSeek 聊天参数。温度 1.15 时群聊里常编事实；闲聊 0.9，正事（查资料、讲道理）0.6。"""
    return {
        "model": chat_model(cfg),
        "temperature": 0.6 if serious else 0.9,
        "presence_penalty": 0.2,
        "extra_body": {"thinking": {"type": "disabled"}},
    }


def get_chats(db, known=None):
    """有消息的私聊里、通讯录能唯一对上 ID 的那些：{uid: 名字}。

    known 是上次的结果：名字没变的不再查通讯录（每 45 秒刷新一次，逐个查很慢）。
    """
    known = known or {}
    chats = {}
    for x in db.list_message_chats():
        uid = str(x.get("username") or "").strip()
        name = str(x.get("name") or "")
        if not uid or uid.lower() in SYSTEM_IDS or uid.endswith("@chatroom") or not name:
            continue
        if known.get(uid) == name:
            chats[uid] = name
            continue
        try:
            matches = db.search_contact(name)
        except Exception as e:
            print("联系人检查失败，已跳过:", type(e).__name__, flush=True)
            continue
        if any(str(t.get("username") or "") == uid for t in matches):
            chats[uid] = name
    return chats
