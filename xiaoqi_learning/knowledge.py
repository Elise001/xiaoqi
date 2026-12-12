"""学习笔记、空闲学习和热梗库。

笔记不直接进提示词：长期记忆（xiaoqi_brain.import_notes）按 id 增量读走，整理成带向量的学习记忆再参与召回。
sources 存 {"chat": 来源会话, "links": [{"title", "url"}]}：私聊里查的笔记只在那个私聊里想起，
空闲自学、贴吧研读、群里查的 chat 为空串，哪里都能想起。
联网只走 DeepSeek 官方搜索（xiaoqi_websearch）；学到的梗也记一条笔记，聊天时由长期记忆想起。
"""

import json
import time

from .core import ask_json, connect, settings

KEEP_NOTES = 1000  # 长期记忆按 id 增量读走；再旧的删掉


def add_note(topic, summary, links, chat=""):
    """记一条学习笔记。links 是 [{"title", "url"}]，chat 是在哪个会话里查的（空串 = 公开）。"""
    with connect() as c:
        c.execute(
            "INSERT INTO knowledge(topic,summary,sources,learned) VALUES(?,?,?,?)",
            (
                str(topic)[:60],
                summary,
                json.dumps({"chat": str(chat or ""), "links": links}, ensure_ascii=False),
                time.time(),
            ),
        )
        c.execute(
            "DELETE FROM knowledge WHERE id <= (SELECT MAX(id) FROM knowledge) - ?", (KEEP_NOTES,)
        )


def search_web(topic, chat=""):
    """联网查一个公开话题并记成学习笔记（只记真实网页的标题、摘要和链接）。

    和聊天里的自动搜索走同一个 DeepSeek 官方搜索。检索词是模型自己写的（聊天工具 web_search、空闲自学），
    原样搜（planned_search），不再按聊天口吻清洗。
    """
    import xiaoqi_websearch as websearch

    found = websearch.planned_search([topic], raw=topic)
    if found["kind"] != "live":
        return f"没搜到「{found['query'] or topic}」的相关结果。"
    results = found["results"]
    add_note(
        topic,
        "\n".join(f"- {r['title']}：{r['snippet']}" for r in results)[:1500],
        [{"title": r["title"], "url": r["link"]} for r in results],
        chat=chat,
    )
    return found["text"]


_STUDY_TASK = (
    "\n现在是你自己的空闲时间。结合近期公共话题和已经学过的内容，自己决定想查点什么，也可以休息。"
    "搜索主题应抽象为公开知识，保留聊天成员的隐私。"
    '只输出JSON：{"topic":"想了解的公开问题，休息时留空"}。'
)


def study(client, persona):
    """空闲学习：到点了按近期群话题自己挑一个公开问题去查；不想查就去学两个热梗。"""
    import xiaoqi_memory as memory

    now = time.time()
    with connect() as c:
        c.execute("INSERT OR IGNORE INTO activity VALUES('next_study',0)")
        claimed = c.execute(
            "UPDATE activity SET value=? WHERE key='next_study' AND value<=?",
            (now + settings()["study_interval_hours"] * 3600, now),
        ).rowcount
        recent = c.execute("SELECT topic FROM knowledge ORDER BY id DESC LIMIT 8").fetchall()
    if not claimed:
        return
    with memory.connect() as c:
        rows = c.execute(
            "SELECT body FROM turns WHERE chat LIKE '%@chatroom' AND role='user'"
            " ORDER BY id DESC LIMIT 35"
        ).fetchall()
    data = ask_json(
        client,
        persona + _STUDY_TASK,
        json.dumps(
            {"recent_group_topics": [r[0][:120] for r in rows], "studied": [r[0] for r in recent]},
            ensure_ascii=False,
        ),
        180,
    )
    topic = str(data.get("topic") or "").strip()
    if topic:
        search_web(topic)
    else:
        study_trending_memes(count=2)


# ---------------------------------------------------------------- 热梗

_MEME_EXPERT = (
    "你是中文互联网流行文化与亚文化梗研究专家。只依据给你的搜索结果作答，"
    "搜索结果里没有的含义和出处不要编。网络角色与当前微信机器人即使同名也不能认定为同一身份。只输出 JSON。"
)

_MEME_ONE = (
    "下面是搜索「{term}」这个网络梗得到的网页标题和摘要：\n{results}\n\n"
    "提取它的核心内涵，并给一位性格松弛、爱嘴硬自嘲、住在微信群里的赛博大肥鱼写用法建议。"
    "搜索结果说不清这个梗是什么，就把 meaning 留空。\n"
    '只输出 JSON：{{"name":"标准梗名（2-8字）","meaning":"核心含义与表达情绪（35字以内）",'
    '"origin":"起源与出处（50字以内）","usage_tip":"大肥鱼性格的用法建议（35字以内）",'
    '"examples":"典型简短对话例句（40字以内）"}}'
)

_MEME_TRENDING = (
    "下面是搜索近期中文互联网流行热梗得到的网页标题和摘要：\n{results}\n\n"
    "从里面挑出最多 {count} 个近期真在流行、搜索结果里讲清了含义的梗，"
    "给住在微信群里的赛博大肥鱼（性格松弛、爱嘴硬自嘲、喜欢拆台）写结构化解析。\n"
    '只输出 JSON：{{"memes":[{{"name":"标准梗名（2-8字）",'
    '"meaning":"核心含义与情绪态度（30字以内）","origin":"出处简述（45字以内）",'
    '"usage_tip":"大肥鱼风格的用法建议（30字以内）"}}]}}'
)


def _search(query, want):
    """DeepSeek 官方搜索 → (给模型看的结果清单, 链接列表)。"""
    import xiaoqi_websearch as websearch

    rows = websearch.ds_search(query, want=want)
    listing = "\n".join(f"- {title}：{snippet[:160]}" for title, _url, snippet in rows)
    return listing, [{"title": title[:120], "url": url} for title, url, _ in rows]


def _ask(prompt, max_tokens):
    from xiaoqi_brain import models

    client = models.client()
    if client is None:
        raise RuntimeError("没有 DEEPSEEK_API_KEY")
    return ask_json(client, _MEME_EXPERT, prompt, max_tokens)


def _save_meme(c, item, fallback_name=""):
    """入库一条梗，同名覆盖（这次没给例句就保留旧的）。返回 (编号, 名字)，没名字返回 None。"""
    name = str(item.get("name") or fallback_name).strip()[:30]
    if not name:
        return None
    c.execute(
        "INSERT INTO memes(name,meaning,origin,usage_tip,examples,learned) VALUES(?,?,?,?,?,?)"
        " ON CONFLICT(name) DO UPDATE SET meaning=excluded.meaning, origin=excluded.origin,"
        " usage_tip=excluded.usage_tip, learned=excluded.learned,"
        " examples=CASE WHEN excluded.examples<>'' THEN excluded.examples ELSE memes.examples END",
        (
            name,
            str(item.get("meaning") or "").strip()[:200],
            str(item.get("origin") or "").strip()[:240],
            str(item.get("usage_tip") or "").strip()[:200],
            str(item.get("examples") or "").strip()[:200],
            time.time(),
        ),
    )
    return c.execute("SELECT id FROM memes WHERE name=?", (name,)).fetchone()[0], name


def _note_meme(item, links):
    """学到的梗记一条笔记，长期记忆读走以后聊天时才想得起来。"""
    add_note(
        f"网络梗「{item['name']}」",
        f"含义：{item.get('meaning') or ''}\n出处：{item.get('origin') or ''}"
        f"\n用法：{item.get('usage_tip') or ''}",
        links[:4],
    )


def learn_single_meme(term):
    """「学梗 X」：联网学一个指定的梗。"""
    term = str(term or "").strip()
    if not term:
        return "请告诉我你想让我了解什么梗呀？比如「学梗 硬控」"
    try:
        listing, links = _search(f"{term} 梗 是什么意思 出处", 6)
        if not listing:
            return f"网上没搜到「{term}」这个梗，可能太新了，过两天我再去翻翻~"
        data = _ask(_MEME_ONE.format(term=term, results=listing), 600)
        if not str(data.get("meaning") or "").strip():
            return f"搜了一圈，没人讲清楚「{term}」到底是什么梗，先不乱记了~"
        data["name"] = str(data.get("name") or term).strip()[:30]
        with connect() as c:
            mid, name = _save_meme(c, data, term)
        _note_meme(data, links)
    except Exception as ex:
        return f"学这个梗的时候走神了：{type(ex).__name__}，等会儿我再去贴吧翻翻~"
    return (
        f"💡 刚在网上刷到了！【{name}】（编号 {mid}）\n📖 含义：{data.get('meaning') or ''}\n"
        f"🌱 出处：{data.get('origin') or ''}\n🐟 大肥鱼用法：{data.get('usage_tip') or ''}\n"
        "下次群里聊天看我怎么用它！"
    )


def study_trending_memes(count=3):
    """「学习热梗」/空闲时不想查东西：联网学几个近期热梗。"""
    try:
        listing, links = _search("最近 网络热梗 流行梗 是什么梗", 10)
        memes = []
        if listing:
            data = _ask(_MEME_TRENDING.format(count=count, results=listing), 800)
            memes = [
                m
                for m in data.get("memes") or []
                if isinstance(m, dict) and str(m.get("meaning") or "").strip()
            ][:count]
        with connect() as c:
            saved = [_save_meme(c, m) for m in memes]
        for m, s in zip(memes, saved):
            if s:
                _note_meme({**m, "name": s[1]}, links)
    except Exception as ex:
        return f"冲浪学梗时网线被绊了一下：{type(ex).__name__}"
    names = [s[1] for s in saved if s]
    if not names:
        return "去网上晃了一圈，没发现什么特别好玩的新梗，先摸会儿鱼~"
    lines = [f"🌊 刚才去网上冲浪摸鱼，顺手学会了 {len(names)} 个热门热梗："]
    lines += [f"{i}. 【{name}】" for i, name in enumerate(names, 1)]
    lines.append("想看具体用法可以发「热梗 列表」，随时可以拿来聊天对线了！")
    return "\n".join(lines)


def list_memes():
    with connect() as c:
        rows = c.execute("SELECT id, name, meaning, usage_tip FROM memes ORDER BY id").fetchall()
    if not rows:
        return "当前热梗库还是空的呢。发送「学习热梗」或「学梗 <词>」让我去网上学学吧！"
    lines = [f"【小鲸鱼热梗库】（共掌握 {len(rows)} 个梗）："]
    lines += [
        f"{mid}. 【{name}】：{meaning[:30]} | 用法：{usage_tip[:30]}"
        for mid, name, meaning, usage_tip in rows
    ]
    lines.append("\n可以在群里发「学梗 <名称>」让我深入学习新梗，或「热梗 删除 <编号/名称>」清理。")
    return "\n".join(lines)


def delete_meme(target):
    target = str(target or "").strip()
    with connect() as c:
        column = "id" if target.isdigit() else "name"
        row = c.execute(
            f"SELECT id, name FROM memes WHERE {column}=?",
            (int(target) if target.isdigit() else target,),
        ).fetchone()
        if not row:
            return f"未在热梗库找到「{target}」。发「热梗 列表」可查看当前已学的梗。"
        c.execute("DELETE FROM memes WHERE id=?", (row[0],))
    return f"已将热梗【{row[1]}】（编号 {row[0]}）移出热梗库。"
