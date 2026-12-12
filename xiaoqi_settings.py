"""Runtime configuration and recipient authorization."""

import json
import sys
from xiaoqi_common import ROOT

SETTINGS_FILE = ROOT / "xiaoqi_final_settings.json"
OWNER_CONTROL_FILE = ROOT / "xiaoqi_owner_control.json"
ALLOW_FILE = ROOT / "xiaoqi_v4_send_allowlist.json"
DEFAULT = {
    "discover_all_groups": True,
    "reply_to_mention": True,
    "proactive_enabled": True,
    "auto_send_enabled": False,
    "quiet_hours_start": "01:30",
    "quiet_hours_end": "08:40",
    "private_reply_enabled": True,
    "private_allowed_ids": ["*"],
    "status_secret": "大肥鱼出列",
    # 由 xiaoqi_media_gen 直接读（画图不限次数）
    "enable_image_gen": True,
}
Q_OPTIONS = ROOT / "xiaoqi_queue_settings.json"
Q_DEFAULT = {
    "group_unmentioned_replies": True,
    # 没人叫她时插嘴的频率：两次插嘴（含她任何一次开口之后）至少隔 10 分钟，每小时最多 5 次
    "group_unmentioned_min_interval_seconds": 600,
    "group_ambient_max_per_hour": 5,
    "topic_starter_enabled": True,
    "poll_seconds": 2,
    "max_parallel_ai": 3,
    "max_queue_age_hours": 24,
    "max_ai_retries": 4,
}


# 主循环每 2 秒就要读一次配置，按 mtime+大小 缓存，文件没动就不重新解析。
_JSON_CACHE = {}
_VALIDATED = {}


def _stamp(path):
    st = path.stat()
    return (st.st_mtime_ns, st.st_size)


def _read_json(path):
    key = _stamp(path)
    hit = _JSON_CACHE.get(path)
    if hit is not None and hit[0] == key:
        return hit[1]
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except ValueError:
        _JSON_CACHE.pop(path, None)
        raise
    _JSON_CACHE[path] = (key, value)
    return value


def send_allowed(uid):
    try:
        data = _read_json(ALLOW_FILE)
        ids = data.get("allowed_chat_ids", [])
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            return False
        return (
            bool(data.get("enabled", False))
            and bool(uid)
            and uid != "*"
            and ("*" in ids or uid in ids)
        )
    except (OSError, ValueError, TypeError):
        return False


def owner_paused():
    try:
        return bool(_read_json(OWNER_CONTROL_FILE).get("paused", False))
    except (OSError, ValueError, TypeError):
        return False


def set_owner_paused(value):
    tmp = OWNER_CONTROL_FILE.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"paused": bool(value)}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    tmp.replace(OWNER_CONTROL_FILE)


def _validate_time_value(val, field_name):
    if isinstance(val, int):
        if not 0 <= val <= 23:
            raise ValueError(f"{field_name} 小时必须在 0～23 之间")
        return f"{val:02d}:00"
    if isinstance(val, float):
        h = int(val)
        m = int(round((val - h) * 100))
        if not (0 <= h <= 23 and 0 <= m <= 59):
            raise ValueError(f"{field_name} 时间格式不合法")
        return f"{h:02d}:{m:02d}"
    if isinstance(val, str):
        v = val.strip().replace(".", ":")
        if ":" in v:
            parts = v.split(":")
            if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
                h, m = int(parts[0]), int(parts[1])
                if 0 <= h <= 23 and 0 <= m <= 59:
                    return f"{h:02d}:{m:02d}"
        elif v.isdigit():
            h = int(v)
            if 0 <= h <= 23:
                return f"{h:02d}:00"
    raise ValueError(f"{field_name} 必须是有效的时间格式，如 '01:30'、'8.40' 或整数小时")


def load_settings():
    if not SETTINGS_FILE.exists():
        SETTINGS_FILE.write_text(
            json.dumps(DEFAULT, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    key = _stamp(SETTINGS_FILE)
    hit = _VALIDATED.get(SETTINGS_FILE)
    if hit is not None and hit[0] == key:
        return dict(hit[1])
    raw = _read_json(SETTINGS_FILE)
    extra = set(raw) - set(DEFAULT)
    if extra:
        # 旧版留下的项（发送上限、冷却之类）早就不生效了，提示一下，不拦着启动
        print("忽略不再使用的配置项:", ", ".join(sorted(extra)), file=sys.stderr, flush=True)
    s = {**DEFAULT, **{k: v for k, v in raw.items() if k in DEFAULT}}
    for k in (
        "discover_all_groups",
        "reply_to_mention",
        "proactive_enabled",
        "auto_send_enabled",
        "private_reply_enabled",
    ):
        if type(s[k]) is not bool:
            raise ValueError(k + " 必须为 true/false")
    if not isinstance(s["private_allowed_ids"], list) or not all(
        isinstance(v, str) and v.strip() for v in s["private_allowed_ids"]
    ):
        raise ValueError("private_allowed_ids 必须是用户ID列表")
    secret = str(s.get("status_secret") or "").strip()
    if not 2 <= len(secret) <= 12:
        raise ValueError("status_secret 必须是 2～12 字的暗号")
    s["status_secret"] = secret
    s["quiet_hours_start"] = _validate_time_value(s["quiet_hours_start"], "quiet_hours_start")
    s["quiet_hours_end"] = _validate_time_value(s["quiet_hours_end"], "quiet_hours_end")
    _VALIDATED[SETTINGS_FILE] = (key, s)
    return dict(s)


def private_allowed(s, uid):
    # Explicit IDs; wildcard requires intentional user action.
    return uid in s["private_allowed_ids"] or "*" in s["private_allowed_ids"]


def queue_settings():
    if not Q_OPTIONS.exists():
        Q_OPTIONS.write_text(json.dumps(Q_DEFAULT, ensure_ascii=False, indent=2), encoding="utf-8")
    key = _stamp(Q_OPTIONS)
    hit = _VALIDATED.get(Q_OPTIONS)
    if hit is not None and hit[0] == key:
        return dict(hit[1])
    obj = _read_json(Q_OPTIONS)
    q = {**Q_DEFAULT, **obj}
    for name in ("group_unmentioned_replies", "topic_starter_enabled"):
        if type(q[name]) is not bool:
            raise ValueError(name)
    for name in (
        "group_unmentioned_min_interval_seconds",
        "group_ambient_max_per_hour",
        "poll_seconds",
        "max_parallel_ai",
        "max_queue_age_hours",
        "max_ai_retries",
    ):
        if type(q[name]) is not int or not 0 <= q[name] <= 10000:
            raise ValueError(name)
    q["max_parallel_ai"] = max(1, min(4, q["max_parallel_ai"]))
    q["poll_seconds"] = max(1, q["poll_seconds"])
    _VALIDATED[Q_OPTIONS] = (key, q)
    return dict(q)
