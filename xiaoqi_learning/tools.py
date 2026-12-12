"""聊天里模型可以调用的工具：联网学习、找表情、回忆、贴吧。"""

import json
import re

import xiaoqi_common as common

from .core import record_usage
from .expressions import find_expressions
from .knowledge import search_web


def _tool(name, description, properties, required):
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": properties, "required": required},
        },
    }


_TEXT = {"type": "string"}

TOOLS = [
    _tool(
        "web_search",
        "联网查公开资料，会记成学习笔记。问到真实世界的队伍、选手、比赛、新闻、价格，你拿不准就先查，"
        "别让对方去查，也别说“我去查”。query 写成搜索引擎能搜到的样子：正式名称+年份/具体日期+要查的点"
        "（「Gen.G 2026 世界赛 首发名单」），只写公开主题。",
        {"query": _TEXT},
        ["query"],
    ),
    _tool(
        "find_expression",
        "按情绪找自己收藏的表情包，返回编号；要发就在回复末尾写[[表情:编号]]。",
        {"query": _TEXT},
        ["query"],
    ),
    _tool(
        "recall_chat",
        "翻这个会话以前的聊天原文找往事。",
        {"query": _TEXT},
        ["query"],
    ),
    _tool(
        "read_tieba",
        "读百度贴吧的帖子（默认三国志幻想大陆吧，也叫三幻）。问到这游戏的攻略、阵容、魔将、活动、"
        "版本更新时先用它，别用泛泛的网页搜索。query 填关键词，会在最近被顶起来的帖子里筛、读最相关那篇；"
        "tid 填帖子编号只读那一篇。一次二十秒上下，别连着调。",
        {"query": _TEXT, "tid": _TEXT, "bar": _TEXT},
        [],
    ),
    _tool(
        "find_tieba",
        "按关键词列贴吧帖子的标题、日期和摘要，不读正文，比 read_tieba 快。问到这游戏里的人名、外号、梗、"
        "吧内往事时先列几篇，挑两三篇说法不同的再用 read_tieba 读。",
        {"keyword": _TEXT, "bar": _TEXT, "limit": {"type": "integer"}},
        ["keyword"],
    ),
]
_TIEBA_TOOLS = ("read_tieba", "find_tieba")
# 聊到这些才带贴吧两个工具：说明长，每轮都带白占提示词
_TIEBA_TOPIC = re.compile(r"三幻|三国志幻想|贴吧|吧里|阵容|魔将|魔窟|跨服|攻略|爬塔|武将")


def _tools(topic):
    """贴吧工具只在这句聊到三幻/贴吧/阵容这类事时给；读帖没开时不给 read_tieba（给了也只拿回一句「没开」）。"""
    if not _TIEBA_TOPIC.search(str(topic or "")):
        return [t for t in TOOLS if t["function"]["name"] not in _TIEBA_TOOLS]
    import xiaoqi_tieba as tieba

    if tieba.enabled():
        return TOOLS
    return [t for t in TOOLS if t["function"]["name"] != "read_tieba"]


def _find_tieba(args):
    """find_tieba：只列帖子（标题/日期/摘要），不读正文。新的在前。"""
    import xiaoqi_tieba as tieba

    bar = str(args.get("bar") or "").strip() or tieba.DEFAULT_BAR
    keyword = str(args.get("keyword") or "").strip()
    if not keyword:
        return "关键词是空的，给个词再找。"
    try:
        limit = max(1, min(int(args.get("limit") or 6), 10))
    except (TypeError, ValueError):
        limit = 6
    rows = tieba.search_threads(keyword, bar=bar, limit=limit)
    if not rows:
        return f"「{bar}吧」没搜到跟「{keyword}」相关的帖子。"
    lines = [f"【贴吧·{bar}吧｜关键词：{keyword}】共 {len(rows)} 篇，新的在前："]
    for i in rows:
        snippet = str(i.get("snippet") or "").replace("\n", " ")[:120]
        lines.append(
            f"- id {i['tid']}｜{i.get('date') or '日期未标'}｜{i.get('title', '')[:60]}\n"
            f"  摘要：{snippet}"
        )
    return "\n".join(lines)


def _read_tieba(args):
    """read_tieba：没给关键词列吧首页；给了先翻吧首页按词筛（拿最近被顶的），搜不到再走站外搜索。"""
    import xiaoqi_tieba as tieba

    bar = str(args.get("bar") or "").strip() or tieba.DEFAULT_BAR
    tid = str(args.get("tid") or "").strip()
    query = str(args.get("query") or "").strip()
    if tid.isdigit():
        return tieba.brief(tieba.read(tid, floors=6), max_floors=4, max_chars=1200)
    if not query:
        items = tieba.bar_topics(bar, limit=6)
        if not items:
            return f"「{bar}吧」这会儿没抓到帖子。"
        lines = [f"【贴吧·{bar}吧 最新】"]
        lines += [f"- {i['title']}（{i['author']} {i['time']}，id {i['tid']}）" for i in items]
        return "\n".join(lines)
    # 站内搜索偏爱陈年高赞帖（问「最新世界魔将阵容」它给 2021 年的），只当兜底
    try:
        hits = tieba.bar_scan(bar, pages=3, keyword=query, limit=6)
    except tieba.TiebaError:
        hits = []
    if hits:
        head = f"【贴吧·{bar}吧 最近被顶的】" + "；".join(
            f"{i['title']}（{i['time'] or '时间未标'}，id {i['tid']}）" for i in hits[:3]
        )
    else:
        hits = tieba.search_threads(query, bar=bar, limit=3)  # 已按帖子 id 从新到旧
        if not hits:
            return f"「{bar}吧」没搜到跟「{query}」相关的帖子。"
        head = f"【贴吧·{bar}吧】搜到：" + "；".join(
            f"{i['title']}（{i.get('date') or '日期未标'}）" for i in hits[:3]
        )
    data = tieba.read(hits[0]["tid"], floors=6)
    return head + "\n" + tieba.brief(data, max_floors=4, max_chars=1200)


MAX_SEARCHES_PER_REPLY = 2


def _web_search(query, chat, n):
    """web_search 工具：本轮自动搜索刚搜过的不再搜；和自动搜索共用一小时额度；一次回复最多搜两次。"""
    import xiaoqi_tools as tools
    import xiaoqi_websearch as websearch

    done = websearch.recent_outcome(query)
    if done is not None:
        if done["kind"] == "live":
            return done["text"]
        return f"刚才已经搜过「{done['query'] or query}」，没搜到相关结果，别再搜了，直接回答。"
    if n > MAX_SEARCHES_PER_REPLY:
        return "这次回复已经搜过好几次了，别再搜，按手上的资料回答。"
    if chat and not tools.take_search_quota(chat, auto=True):
        return "这个会话一小时内联网搜索次数已满，这次不搜了，按已知的说。"
    return search_web(query, chat=chat)


def chat_reply(client, messages, chat, sender, topic="", serious=False):
    """带工具的回复：最多 4 轮工具调用，第 5 轮强制直接回答。

    topic 是对方这句原话（决定带不带贴吧工具）；serious 是正事，温度调低。
    """
    import xiaoqi_memory as memory

    tools = _tools(topic)
    searches = 0
    for step in range(5):
        completion = client.chat.completions.create(
            **common.chat_request_options(serious=serious),
            messages=messages,
            tools=tools,
            tool_choice="auto" if step < 4 else "none",
            max_tokens=400,
        )
        record_usage(completion)
        message = completion.choices[0].message
        if not message.tool_calls:
            return (message.content or "").strip()
        messages.append(message.model_dump(exclude_none=True))
        for call in message.tool_calls:
            name = call.function.name
            try:
                args = json.loads(call.function.arguments or "{}")
                if not isinstance(args, dict):
                    args = {}
                query = str(args.get("query") or "")
                if name == "web_search":
                    searches += 1
                    result = _web_search(query, chat, searches)
                elif name == "find_expression":
                    result = find_expressions(query, chat)
                elif name == "recall_chat":
                    result = memory.recall_chat(chat, query, sender=sender)
                elif name == "read_tieba":
                    result = _read_tieba(args)
                elif name == "find_tieba":
                    result = _find_tieba(args)
                else:
                    result = "没有这个工具。"
            except Exception as exc:
                result = "这次工具调用没有完成：" + type(exc).__name__ + " " + str(exc)[:100]
            messages.append(
                {"role": "tool", "tool_call_id": call.id, "content": str(result)[:2400]}
            )
    return ""
