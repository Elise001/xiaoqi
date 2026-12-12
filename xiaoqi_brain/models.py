"""模型调用：百炼 text-embedding-v4 做向量，DeepSeek 做摘要/提炼。

两边失败都不抛到聊天主流程：向量失败返回 None（语义分记 0），提炼失败返回 None。
"""

from __future__ import annotations

import json
import os
import re
import time
from functools import lru_cache
from typing import Any

import numpy as np

EMBED_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
EMBED_MODEL = "text-embedding-v4"
EMBED_DIM = 1024

_CLIENT = None
# 向量请求在回复路径上（get_memory_injection → recall → embed）：模块级客户端复用连接，省掉每次 TLS 握手
_EMBED_CLIENT = None
# 向量接口挂了以后先歇一会儿：每次回复都等满 6 秒超时，聊天就卡了
EMBED_BACKOFF = 60.0
_EMBED_DOWN_UNTIL = 0.0


def _embed_client():
    global _EMBED_CLIENT
    if _EMBED_CLIENT is None:
        from openai import OpenAI

        _EMBED_CLIENT = OpenAI(
            api_key=os.environ["DASHSCOPE_API_KEY"], base_url=EMBED_URL, timeout=6, max_retries=0
        )
    return _EMBED_CLIENT


def embed_batch(texts: list[str]) -> list[np.ndarray] | None:
    """一次请求给一批非空短句算向量；没配 key、接口歇着或调用失败返回 None。"""
    global _EMBED_DOWN_UNTIL
    if not texts or not os.environ.get("DASHSCOPE_API_KEY") or time.time() < _EMBED_DOWN_UNTIL:
        return None
    try:
        resp = _embed_client().embeddings.create(
            model=EMBED_MODEL, input=[t[:2000] for t in texts], dimensions=EMBED_DIM
        )
    except Exception as exc:  # noqa: BLE001 - 向量只是加分项
        print("记忆向量暂不可用", type(exc).__name__, flush=True)
        _EMBED_DOWN_UNTIL = time.time() + EMBED_BACKOFF
        return None
    _usage("token:向量", sum(len(t) for t in texts))
    return [
        np.asarray(d.embedding, dtype=np.float32) for d in sorted(resp.data, key=lambda d: d.index)
    ]


class _EmbedFailed(Exception):
    pass


@lru_cache(maxsize=512)
def _embed_cached(text: str) -> bytes:
    # 失败时抛出：lru_cache 不缓存异常，下次还会重试，不会把这句永久记成“没有向量”
    out = embed_batch([text])
    if not out:
        raise _EmbedFailed
    return out[0].tobytes()


def embed(text: str) -> np.ndarray | None:
    text = str(text or "").strip()
    if not text:
        return None
    try:
        return np.frombuffer(_embed_cached(text), dtype=np.float32)
    except _EmbedFailed:
        return None


# 记账：__init__ 会把它指向 store.bump，用量按天记进 daily_stats
USAGE_HOOK = None


def _usage(key: str, n: float) -> None:
    if USAGE_HOOK and n:
        try:
            USAGE_HOOK(key, n)
        except Exception:  # noqa: BLE001
            pass


def client():
    global _CLIENT
    if _CLIENT is None and os.environ.get("DEEPSEEK_API_KEY"):
        from openai import OpenAI

        _CLIENT = OpenAI(
            api_key=os.environ["DEEPSEEK_API_KEY"], base_url="https://api.deepseek.com", timeout=60
        )
    return _CLIENT


def ask_json(system: str, user: str, max_tokens: int = 900) -> Any:
    """让 DeepSeek 只回 JSON；解析失败返回 None。"""
    c = client()
    if c is None:
        return None
    from xiaoqi_common import chat_model

    try:
        resp = c.chat.completions.create(
            model=chat_model(),
            temperature=0.3,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            extra_body={"thinking": {"type": "disabled"}},
            messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        )
        text = resp.choices[0].message.content or ""
        u = getattr(resp, "usage", None)
        if u is not None:
            hit = getattr(u, "prompt_cache_hit_tokens", 0) or 0
            _usage("token:输入", (u.prompt_tokens or 0) - hit)
            _usage("token:缓存", hit)
            _usage("token:输出", u.completion_tokens or 0)
        _usage("调用:提炼", 1)
    except Exception as exc:  # noqa: BLE001
        print("记忆提炼调用失败", type(exc).__name__, str(exc)[:120], flush=True)
        _usage("错误:提炼", 1)
        return None
    text = re.sub(r"^```(?:json)?|```$", "", text.strip()).strip()
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        try:
            return json.loads(m.group(0)) if m else None
        except ValueError:
            return None


# ---------------------------------------------------------------- 提示词

SYSTEM = "你在帮一只叫大肥鱼的微信聊天角色整理她自己的长期记忆。只输出 JSON。"

WINDOW_PROMPT = """下面是一段微信聊天（“我”是大肥鱼本人）。整理成记忆，输出 JSON：
{{
  "episode": "一句话写清这段发生了什么，不超过80字；写具体的人和事，别写“大家聊了聊”这种空话；没有值得记的就留空",
  "importance": 0.0,
  "valence": 0.0,
  "facts": [{{"text": "一条以后用得上的事实，主语写清是谁，不超过40字", "about": "这条事实说的是谁", "said_by": "这是谁说的（照抄那行开头的称呼）", "ttl_days": 0, "importance": 0.0}}],
  "entities": [{{"name": "名字", "type": "person|place|thing"}}],
  "relations": [{{"src": "实体A", "dst": "实体B", "relation": "2-4字关系词"}}]
}}
规则：
- 只写聊天里真实出现的信息，不脑补；开玩笑、吹牛、明显的反话不当事实。起哄、复读、"某某说…所以退群了"这种转述的段子也不当事实：
  被说的人还在群里正常说话，就是在逗他。
- 猜测和玩笑只写成猜测或玩笑，不把未确认的故障原因、预测或承诺写成已发生的事实。
- 数字、日期、天数照原话写，原话说“两天”就写两天，不换算不取整。
- 每行开头是说这句话的人。事实只从别人说的话里找，said_by 写说这句话的人；我（大肥鱼）说的话一律不当事实，
  我答应、自称、解释过什么也不算；我说的俏皮话、比喻、自嘲，还有我说自己会不会做某件事，也别写进 episode。
  “某人1”“某人2”是没认出名字的人，他们说的和关于他们的都不进 facts。
- 别把一个人的话安到另一个人头上：A 说的观点就写 A，不写成接话的 B；称呼谁叫谁也别弄反。一次随口的叫法不算昵称。
- facts 只收以后用得上的：身份、喜好、习惯、关系、约定、计划、重要经历；寒暄、一次性的问答不收。最多5条，没有就空数组。
- ttl_days 是这条事实几天后就不作数：眼下的状态、进度和计划填 1-7；身份、喜好、习惯、关系填 0（长期有效）。
- 人名用聊天里的称呼（如“琴酒”“小火”），不要写 wxid。
- entities 最多6个，只收有名有姓的：person 是真实的人（群友、聊天里提到的真人），place 是地点，thing 是有专名的东西（游戏、歌、战队、App）。功能、事件、话题、口号、一句话都不算实体；大肥鱼自己不用写。
- relations 的两端都必须是 entities 里的名字。
- importance：寒暄0.2 日常0.4 偏好/约定0.6 重要事件或情绪波动0.8。valence：-1 很糟 到 1 很好。

聊天（{scene}）：
{conversation}"""

REFLECTION_PROMPT = """这是大肥鱼 {date} 这一天记住的事：
{items}

用她自己的口吻写一篇很短的日记（60-120字），挑一两件真让她在意的事，写她的感受；可以嘴硬、可以小得意，不编没发生的事。分清谁做了什么，别人做的事不能写成她做的；猜测和玩笑不能写成确定事实。
输出 JSON：{{"diary": "日记正文"}}"""

LESSON_PROMPT = """这是大肥鱼最近学到/看到的东西：
{items}

从里面提炼最多3条道理，每条是她在聊天或办事时能照着做的一句话（不超过40字），写成“遇到什么就怎么做”。
只说明原因、讲知识的不算（比如“视频模型动作容易崩是因为缺人体先验”）；
帖子里的琐碎规矩（删帖、组队、求助格式）和一次性的消息也不算；没有就输出空数组。
输出 JSON：{{"lessons": [{{"text": "道理", "importance": 0.0}}]}}"""

PROFILE_PROMPT = """关于「{name}」，大肥鱼记得这些：
{items}

用一两句话（不超过60字）写出这个人在她眼里是什么样的，只依据上面的内容。
写性格、爱好、和大家怎么相处这种长期的样子；不写会过期的进度和数字（练到几级几火、战力、抽数、余额、“明天就能…”），
不写大肥鱼自己会不会做什么。只写这个人自己的经历和说法，玩笑不当成真实身份，也不要把群里谈论的人写成实际参与聊天的群友。
输出 JSON：{{"profile": "..."}}"""


DAILY_FACTS_PROMPT = """这是大肥鱼 {date} 在同一个聊天里经历的事：
{items}

她已经知道的事实（别重复）：
{known}

从这一天的经历里找出以后还用得上的事实（身份、喜好、习惯、关系、约定、计划），最多5条，每条不超过40字，主语写清是谁。
已经知道的、一次性的、玩笑话不要；关于大肥鱼自己的（她答应、自称、会不会做什么）也不要。没有就输出空数组。
ttl_days 是这条事实几天后就不作数：眼下的状态、进度和计划填 1-7；身份、喜好、习惯、关系填 0（长期有效）。
输出 JSON：{{"facts": [{{"text": "...", "about": "说的是谁", "ttl_days": 0, "importance": 0.0}}]}}"""

SKILL_PROMPT = """下面是一段微信聊天（“我”是大肥鱼）。对方在教她以后怎么做某件事。
{conversation}

把这套做法整理成她能照着做的步骤。没有明确做法就把 steps 留空。
输出 JSON：{{"name": "这件事叫什么（不超过12字）", "steps": ["第一步", "第二步"], "when": "什么时候用（不超过20字）"}}"""

WEEKLY_PROMPT = """这是大肥鱼最近记下的道理：
{lessons}

这是她这一周经历的事：
{events}

用她自己的口吻写一小段周记（60-120字）：哪条道理这周真的用上了，哪条该用却没做到。
道理和这周的事不沾边就别硬扯，挑沾边的写；一条都不沾边就输出空字符串。只依据上面的内容，不编。
输出 JSON：{{"review": "..."}}"""


def summarize_window(conversation: str, scene: str) -> dict[str, Any] | None:
    data = ask_json(SYSTEM, WINDOW_PROMPT.format(conversation=conversation[-3500:], scene=scene))
    return data if isinstance(data, dict) else None


def _lines(items: list[str], limit: int = 2500) -> str:
    return "\n".join(f"- {t}" for t in items)[:limit]


def _field(data: Any, key: str) -> Any:
    return data.get(key) if isinstance(data, dict) else None


def diary(date: str, items: list[str]) -> str:
    out = _field(
        ask_json(SYSTEM, REFLECTION_PROMPT.format(date=date, items=_lines(items))), "diary"
    )
    return str(out or "").strip()


def lessons(items: list[str]) -> list[dict]:
    out = _field(ask_json(SYSTEM, LESSON_PROMPT.format(items=_lines(items))), "lessons")
    return [x for x in out or [] if isinstance(x, dict) and str(x.get("text") or "").strip()][:3]


def profile(name: str, items: list[str]) -> str:
    out = _field(
        ask_json(SYSTEM, PROFILE_PROMPT.format(name=name, items=_lines(items, 1800))), "profile"
    )
    return str(out or "").strip()[:120]


def daily_facts(date: str, items: list[str], known: list[str]) -> list[dict]:
    prompt = DAILY_FACTS_PROMPT.format(
        date=date, items=_lines(items), known=_lines(known, 1500) or "（暂无）"
    )
    out = _field(ask_json(SYSTEM, prompt), "facts")
    return [x for x in out or [] if isinstance(x, dict) and str(x.get("text") or "").strip()][:5]


def skill(conversation: str) -> dict | None:
    data = ask_json(SYSTEM, SKILL_PROMPT.format(conversation=conversation[-3000:]))
    if isinstance(data, dict) and data.get("steps") and data.get("name"):
        return data
    return None


def weekly(lesson_items: list[str], events: list[str]) -> str:
    prompt = WEEKLY_PROMPT.format(lessons=_lines(lesson_items, 1200), events=_lines(events, 2000))
    return str(_field(ask_json(SYSTEM, prompt), "review") or "").strip()


NOTES_PROMPT = """大肥鱼自己查资料、刷贴吧记了这些笔记（今天是 {date}）：
{items}

每条压成一句她以后聊天用得上的话（不超过60字，写具体结论，不写“本文介绍了”）。
这几种 keep 填 false：
- 空帖、组队/删帖之类的琐事；天气、几点钟这种过了今天就没用的。
- 联网搜索的总结经常搞错年份，把正在进行的事说成“还没举行/不存在/已停服/已解散/查不到”。凡是结论在否定某件事存在或还在进行的，一律 false。
输出 JSON：{{"notes": [{{"i": 序号, "gist": "...", "keep": true}}]}}"""


def note_gists(date: str, notes: list[tuple[str, str]]) -> dict[int, str] | None:
    """notes 是 (标题, 正文)；返回 {序号: 一句话}，不值得记的不返回；调用失败返回 None。"""
    flat = [(t, " ".join(str(b).split())) for t, b in notes]
    items = "\n".join(f"{i}. 「{t[:40]}」{b[:400]}" for i, (t, b) in enumerate(flat))
    data = ask_json(SYSTEM, NOTES_PROMPT.format(date=date, items=items), max_tokens=1500)
    if data is None:
        return None
    out = _field(data, "notes")
    return {
        int(x["i"]): str(x.get("gist") or "").strip()[:90]
        for x in out or []
        if isinstance(x, dict)
        and x.get("keep")
        and str(x.get("gist") or "").strip()
        and str(x.get("i", "")).isdigit()
    }
