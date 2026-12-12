"""上网搜之前先想清楚搜什么：读懂这一句（结合最近聊天补主语、把"明天"换成具体日期），写一两条检索词。

以前检索词是从这一句里机械剥出来的：11-04 晚"鱼，预测下明天世界赛谁能赢"搜成「鱼 预测下明天世界赛谁能赢 2026」，
"你自己去上上网，搜一下明天到底是谁打谁"搜成「明天 打谁」，都没用。这里问一次 deepseek-flash（JSON，约 1k token），
它也能判断这句其实不用上网（返回空）。出错时返回 None，调用方退回老办法。
"""

from __future__ import annotations

from datetime import datetime

import xiaoqi_memory as memory
from xiaoqi_common import BJ

_WEEK = "一二三四五六日"
SYSTEM = """你替微信群里的 AI 大肥鱼想上网搜什么。先读懂"这一句"到底在问什么：结合最近聊天补全省略掉的主语
（"谁赢了""去查""GG里都有谁"问的是哪场、哪个队），把"今天/明天/昨晚"换成具体日期。然后写 1–2 条搜索引擎检索词：
- 写成搜索引擎能搜到的样子：具体名称 + 年份/日期 + 要查的点，比如「2026英雄联盟全球总决赛 11月5日 四分之一决赛 对阵」
  「Gen.G 2026 世界赛 首发名单」。聊天里的简称、外号能确定是谁就换成正式名称（geng/GG=Gen.G，ig=iG）。
- 第二条换个角度（另一种说法、英文），不重复第一条；一条够用就只写一条。
- 如果是“X你了解吗/知道X吗/听说过X吗”，而 X 是游戏、玩法、人物、版本或其他专有名词，不要把它当成问大肥鱼自己；检索 X 的含义或当前资料。
- 这句不用上网（闲聊、玩笑、问她自己、问群里聊过的事）就返回空数组。
只输出 JSON：{"queries": ["..."]}"""


def plan(client, payload: str, said: str, now: datetime | None = None) -> list[str] | None:
    """返回检索词列表（可能为空：不用搜）；模型不可用或出错返回 None。"""
    if client is None:
        return None
    from xiaoqi_learning import ask_json

    now = (now or datetime.now(BJ)).astimezone(BJ)
    raw = str(payload or "")
    recent = raw.rsplit(memory.NOW_HEAD, 1)[0][-1500:] if memory.NOW_HEAD in raw else ""
    user = (
        f"现在是北京时间 {now:%Y-%m-%d %H:%M}（周{_WEEK[now.weekday()]}）。\n"
        f"最近聊天：\n{recent.strip() or '（没有）'}\n\n这一句：{said}"
    )
    try:
        data = ask_json(client, SYSTEM, user, 160)
    except Exception as exc:  # noqa: BLE001
        print("检索词规划跳过", type(exc).__name__, str(exc)[:100], flush=True)
        return None
    queries = data.get("queries") if isinstance(data, dict) else None
    if not isinstance(queries, list):
        return None
    return [str(q).strip()[:80] for q in queries if str(q or "").strip()][:2]
