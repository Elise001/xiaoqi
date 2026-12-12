"""对话节奏：回不回、隔多久回、要不要拍一下。

借 clone-chat 的决策协议（`prompts/agent/persona-agent.md`）里那几条——
延迟是相对间隔、回不回是明确选择、不按对方条数对等——但落地成一个
可测试的小模块，不引入那套 Agent 框架。

三条原则：
1. 秒回不像人：没人盯着微信等消息，延迟带抖动，长句多等一点。
2. 不必每句都接：回出来只剩语气（哈哈/？/好/彳亍……）的，刚回过或者这条只是续聊就不发。
3. 不按条数对等：这里只管"发之前等多久"，发几条、条间隔多久由 xiaoqi_send 决定。

节流状态只在进程内存里，重启后从零开始——这符合"人刚睡醒也要反应一会儿"。
"""

from __future__ import annotations

import random
import re
import time

# 各场景的起始等待区间（秒）：私聊最有耐心，插话最快
_BASE = {
    "private": (1.6, 3.2),
    "mention": (1.1, 2.6),
    "ambient": (0.8, 2.0),
    "topic": (0.5, 1.4),
    "morning_group_news": (0.3, 0.9),
}
_FALLBACK = (0.8, 1.8)

# 纯语气、没有信息量的回复，刚回过就不必再接
_TRIVIAL = re.compile(
    r"^(?:[\s\W_]*|"
    r"(?:哈|呵|嘿|嘻|嗯|哦|嗷|呃|额|好|行|彳亍|在|收到|ok|OK|Ok|1|111|\+)+|"
    r"[？?！!。.…~～]+)$"
)

# 同一会话里"刚回过"的窗口：这期间再遇到纯语气就不再开口
_RECENT_WINDOW = 120.0
# 同一会话连续开口的冷却：短时间说得太密就多等一会儿
_BURST_WINDOW = 90.0
_BURST_MAX = 3

_SPOKEN: dict[str, list[float]] = {}


def _jitter(low: float, high: float) -> float:
    return random.uniform(low, high)


def _recent(chat: str, now: float, window: float) -> int:
    stamps = _SPOKEN.get(chat) or []
    stamps = [t for t in stamps if now - t < window]
    if stamps:
        _SPOKEN[chat] = stamps
    else:
        _SPOKEN.pop(chat, None)
    return len(stamps)


def mark_spoken(chat: str, when: float | None = None) -> None:
    """记下这个会话刚开过口。"""
    now = time.time() if when is None else when
    stamps = _SPOKEN.setdefault(chat, [])
    stamps.append(now)
    if len(stamps) > 20:
        del stamps[:-10]


def is_trivial(text: str) -> bool:
    """这句是不是只有语气、没有内容。"""
    return bool(_TRIVIAL.match((text or "").strip()))


def plan(
    kind: str,
    text: str,
    chat: str,
    now: float | None = None,
    searched: bool = False,
    engaged: bool = False,
    pace: float = 1.0,
) -> dict:
    """给出这次回复的节奏：要不要开口、先等多久。pace 是她此刻的快慢系数（heart.budget 的 pace_factor）。"""
    now = time.time() if now is None else now
    text = text or ""
    low, high = _BASE.get(kind, _FALLBACK)
    delay = (_jitter(low, high) + min(len(text) * 0.02, 3.0)) * pace
    if searched:
        # 翻了一下再回，总得花点时间
        delay += _jitter(1.2, 3.0)
    if kind == "topic":
        # 自己挑起的话头，不用装犹豫
        delay = min(delay, 2.2)

    recent = _recent(chat, now, _BURST_WINDOW)
    if recent >= _BURST_MAX:
        delay += _jitter(2.0, 5.0)

    skip = False
    reason = ""
    if kind in ("mention", "private") and is_trivial(text):
        # 续聊（engaged）本来就不一定冲她说，回出来只剩语气就不发
        if engaged:
            skip, reason = True, "续聊里只回了语气"
        elif _recent(chat, now, _RECENT_WINDOW) > 0:
            skip, reason = True, "刚回过，这句只有语气"
    return {
        "delay": round(delay, 2),
        "skip": skip,
        "reason": reason,
        "recent": recent,
    }


def poke(wx, who: str) -> bool:
    """拍一拍对方（微信里那个"拍了拍"），失败就安静放过。"""
    if not who:
        return False
    try:
        result = wx.Poke(who)
    except Exception as exc:  # 拍一拍靠 OCR 找菜单，找不到就会抛
        print("拍一拍跳过", type(exc).__name__, str(exc)[:80], flush=True)
        return False
    ok = bool(getattr(result, "is_success", None) or getattr(result, "success", False))
    if not ok:
        print("拍一拍未成功", repr(who), flush=True)
    return ok


def reset() -> None:
    """清空节奏状态（测试用）。"""
    _SPOKEN.clear()
