"""xiaoqi_debounce.py - 微信消息防抖合流、任务压制与语境追溯核心模块

核心职责：
1. MessageDebouncer:
   针对微信用户的分段打字习惯（如先发正文再补@，或者连发两三句吐槽），
   在时间窗口内按 (chat, sender) 进行防抖与合流，合并为单次完整的对话意图。
2. suppress_ambient_jobs:
   当用户在群里明确@大肥鱼时，严格压制并撤销该群中仍在排队、生成或待发的插话（ambient/topic）任务，
   从底层杜绝连环双发、情绪割裂与人格分裂。
3. contextual_traceback:
   针对空白@、短@或只有标点符号的@提及，向前找该用户 45 秒内说的上一句，
   附一行【他上一句：“…”】，让她知道他 @ 她是想接哪句。
"""

from __future__ import annotations

from datetime import datetime
import re
import time
from typing import Any

import xiaoqi_identity as identity
import xiaoqi_memory as memory


class MessageDebouncer:
    """按 (chat, sender) 进行消息入队防抖与合流聚合器。"""

    def __init__(
        self,
        debounce_seconds: float = 1.8,
        max_burst_seconds: float = 4.0,
    ):
        self.debounce_seconds = float(debounce_seconds)
        self.max_burst_seconds = float(max_burst_seconds)
        self._buffers: dict[tuple[str, str], dict] = {}

    def current_time(self) -> float:
        """获取防抖用的单调时钟。"""
        return time.monotonic()

    def add(
        self,
        chat: str,
        sender: str,
        content: str,
        m: dict,
        seq: int,
        key: Any,
        sender_label: str = "",
        now: float | None = None,
        my_wxid: str = "",
    ) -> None:
        """缓冲来自同一会话、同一发言者的单条文字消息。"""
        if now is None:
            now = self.current_time()
        buf_key = (str(chat), str(sender))
        content = (content or "").strip()
        m_at_list = list((m.get("at_list") or []) if isinstance(m, dict) else [])
        has_at = False
        if my_wxid and m_at_list:
            has_at = my_wxid in m_at_list
        if not has_at:
            has_at = identity.mentioned(content)

        if buf_key not in self._buffers:
            self._buffers[buf_key] = {
                "chat": chat,
                "sender": sender,
                "sender_label": sender_label,
                "items": [],
                "first_time": now,
                "last_time": now,
                "has_mention": has_at,
                "quote_targets": [],
            }
        buf = self._buffers[buf_key]
        buf["last_time"] = now
        if sender_label:
            buf["sender_label"] = sender_label
        if has_at:
            buf["has_mention"] = True
        quote_target = str((m or {}).get("_quote_chatusr") or "") if isinstance(m, dict) else ""
        if quote_target and quote_target not in buf["quote_targets"]:
            buf["quote_targets"].append(quote_target)

        buf["items"].append(
            {
                "content": content,
                "m": m,
                "seq": seq,
                "key": key,
                "time": now,
                "has_at": has_at,
                "at_list": m_at_list,
            }
        )

    def is_burst_ready(self, buf: dict, now: float) -> bool:
        """判断该用户的消息缓冲是否已达到合流并可处理的条件。"""
        items = buf["items"]
        if not items:
            return False

        chat = str(buf.get("chat") or "")
        is_private = not chat.endswith("@chatroom")

        # 规则 1：私聊场景（非群聊）
        # 私聊直接面向大肥鱼，不存在路过插话与被@的区别；单条或多条已合流消息均可即刻就绪
        if is_private:
            return True

        # 规则 2：群聊中多条消息合流（例如先发话再补@，或者同一个人连发多句）
        # 只要已汇聚多条消息，表明已形成完整输入段落，可即刻就绪
        if len(items) > 1:
            return True

        # 规则 3：超过最大等待时间，强制合流
        if now - buf["first_time"] >= self.max_burst_seconds:
            return True

        contents = [it["content"] for it in items if it["content"]]
        joined = "\n".join(contents)
        stripped = identity.strip_address(joined)

        # 规则 4：群聊单条明确@且带有实质性提问（例如：@大肥鱼 今天吃什么）
        if buf["has_mention"] and len(stripped) > 0:
            return True

        # 规则 5：群聊单条未@普通消息（可能随时补发@），或空白@（还在打字）：等待满防抖窗口
        return (now - buf["last_time"]) >= self.debounce_seconds

    def get_ready_bursts(self, now: float | None = None) -> list[dict]:
        """轮询并弹出所有已就绪合流的消息包。"""
        if now is None:
            now = self.current_time()

        ready_keys = []
        for key, buf in list(self._buffers.items()):
            if self.is_burst_ready(buf, now):
                ready_keys.append(key)

        bursts = []
        for key in ready_keys:
            buf = self._buffers.pop(key)
            items = buf["items"]
            if not items:
                continue

            text_parts = [it["content"] for it in items if it["content"]]
            if not text_parts:
                continue

            has_mention = buf["has_mention"]
            # 智能重组：如果多段消息中有 @提及，将消息自然合流
            # 例如: "你不给吃？没用的东西" + "@大肥鱼" -> "@大肥鱼 你不给吃？没用的东西"
            merged_content = "\n".join(text_parts)
            if has_mention and not text_parts[0].startswith("@"):
                clean_parts = []
                for part in text_parts:
                    clean_p = identity.strip_address(part)
                    if clean_p:
                        clean_parts.append(clean_p)
                nickname = identity.name() or "大肥鱼"
                merged_content = f"@{nickname} " + "\n".join(clean_parts)

            last_item = items[-1]
            all_at_list = []
            for it in items:
                for uid_at in it.get("at_list", []):
                    if uid_at not in all_at_list:
                        all_at_list.append(uid_at)
            bursts.append(
                {
                    "chat": buf["chat"],
                    "sender": buf["sender"],
                    "sender_label": buf["sender_label"],
                    "content": merged_content,
                    "has_mention": has_mention,
                    "first_time": buf["first_time"],
                    "last_time": buf["last_time"],
                    "items": items,
                    "key": last_item["key"],
                    "seq": last_item["seq"],
                    "raw_m": last_item["m"],
                    "count": len(items),
                    "at_list": all_at_list,
                    "quote_targets": list(buf.get("quote_targets") or []),
                }
            )
        return bursts

    def clear(self) -> None:
        """清空所有缓冲。"""
        self._buffers.clear()


def suppress_ambient_jobs(qc, chat: str) -> int:
    """当用户明确@提及大肥鱼时，严格压制撤销该群中尚未发送的 ambient 或 topic 插话任务。
    杜绝左右互搏与连环双发。返回被撤销的任务数。
    """
    cur = qc.execute(
        """UPDATE jobs 
           SET status='skipped', detail='被群内最新@提及抢占压制' 
           WHERE chat=? AND kind IN ('ambient', 'topic') 
             AND status IN ('queued', 'generating', 'ready')""",
        (str(chat),),
    )
    qc.commit()
    return cur.rowcount


def contextual_traceback(
    chat: str,
    sender: str,
    current_content: str,
    max_age_seconds: float = 45.0,
    reference_time: datetime | None = None,
) -> str:
    """针对空白@、短@或只有问号/语气词的@提及，向前追溯该发言人在该会话中最近的历史发言。
    45 秒内他说过话，就在后面附一行他的上一句。
    """
    stripped = identity.strip_address(current_content)
    is_empty_or_trivial = len(stripped) == 0 or (
        bool(
            re.fullmatch(
                r"^[\s\u2005\u00a0？?！!。，,~\-—在呢吗么呀哈呵呵呼叫在不在出来的有在吗]+$",
                stripped,
            )
        )
    )
    if not is_empty_or_trivial:
        return current_content

    # 查阅 turns 数据库，向前寻找同一个 sender 在同一个 chat 里的最新发言
    try:
        with memory.connect() as c:
            rows = c.execute(
                """SELECT body, stamp FROM turns 
                   WHERE chat=? AND sender=? AND role='user' 
                   ORDER BY id DESC LIMIT 5""",
                (str(chat), str(sender)),
            ).fetchall()
    except Exception:
        return current_content

    if not rows:
        return current_content

    now = reference_time or datetime.now()
    recent_speech = None

    for body, stamp in rows:
        clean_prev = identity.strip_address(body)
        if not clean_prev:
            continue
        if clean_prev == stripped or re.fullmatch(
            r"^[\s\u2005\u00a0？?！!。，,~\-—在呢吗么呀哈呵呵呼叫在不在出来的有在吗]+$",
            clean_prev,
        ):
            continue

        try:
            msg_time = datetime.fromisoformat(stamp).replace(tzinfo=None)
        except (TypeError, ValueError):
            continue
        if abs((now.replace(tzinfo=None) - msg_time).total_seconds()) <= max_age_seconds:
            recent_speech = clean_prev
        break

    if not recent_speech:
        return current_content

    # 只给一行中性的上下文；放在【】里，指令识别、检索词、要不要语音都不把它当成他这句说的
    return f"{current_content}\n【他上一句：“{recent_speech}”】"
