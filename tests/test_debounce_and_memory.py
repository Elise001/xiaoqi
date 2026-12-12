"""Tests for message debouncing, mention preemption, and contextual traceback."""

from datetime import datetime
import sqlite3
import unittest

from support import IsolatedCase
import xiaoqi_debounce as debounce
import xiaoqi_identity as identity
import xiaoqi_memory as memory
import xiaoqi_queue as queue


class TestDebounceAndMemory(IsolatedCase):
    def setUp(self):
        super().setUp()
        identity.bind({"nick_name": "大肥鱼"})
        self.debouncer = debounce.MessageDebouncer(debounce_seconds=1.8, max_burst_seconds=4.0)

    def test_single_complete_mention_flushes_immediately(self):
        """单条包含@且有实质性提问的消息，立即合流就绪，无需额外等待。"""
        m = {"sort_seq": 101, "sender_username": "wx_user_1", "content": "@大肥鱼 今天吃什么"}
        self.debouncer.add(
            chat="group_1@chatroom",
            sender="wx_user_1",
            content="@大肥鱼 今天吃什么",
            m=m,
            seq=101,
            key="101",
            sender_label="小李",
            now=100.0,
        )
        bursts = self.debouncer.get_ready_bursts(now=100.0)
        self.assertEqual(len(bursts), 1)
        self.assertEqual(bursts[0]["chat"], "group_1@chatroom")
        self.assertEqual(bursts[0]["content"], "@大肥鱼 今天吃什么")
        self.assertTrue(bursts[0]["has_mention"])
        self.assertEqual(bursts[0]["count"], 1)

    def test_multi_part_sentence_then_mention_merges_into_single_mention(self):
        """核心场景：先发正文吐槽，紧接着补发@，合流为单次@提问，不触发插话。"""
        m1 = {"sort_seq": 102, "sender_username": "wx_user_2", "content": "你不给吃？没用的东西"}
        m2 = {"sort_seq": 103, "sender_username": "wx_user_2", "content": "@大肥鱼"}

        # 连发两句：先发正文，再补@
        self.debouncer.add(
            chat="group_1@chatroom",
            sender="wx_user_2",
            content="你不给吃？没用的东西",
            m=m1,
            seq=102,
            key="102",
            sender_label="张三",
            now=100.0,
        )
        # 单条未@消息在未超时前不就绪
        self.assertEqual(len(self.debouncer.get_ready_bursts(now=100.2)), 0)

        # 补发 @大肥鱼
        self.debouncer.add(
            chat="group_1@chatroom",
            sender="wx_user_2",
            content="@大肥鱼",
            m=m2,
            seq=103,
            key="103",
            sender_label="张三",
            now=100.5,
        )

        # 现在既有@又有正文，立即闭环合流！
        bursts = self.debouncer.get_ready_bursts(now=100.5)
        self.assertEqual(len(bursts), 1)
        b = bursts[0]
        self.assertEqual(b["chat"], "group_1@chatroom")
        self.assertTrue(b["has_mention"])
        self.assertEqual(b["count"], 2)
        # @ 前缀统一在最前，正文包含全部原意
        self.assertIn("@大肥鱼", b["content"])
        self.assertIn("你不给吃？没用的东西", b["content"])

    def test_ambient_messages_respect_debounce_window(self):
        """单条无@的群聊消息在防抖窗口内等待（避免对方即将补@），超时后才就绪。"""
        m1 = {"sort_seq": 104, "sender_username": "wx_user_3", "content": "今天天气好冷"}

        self.debouncer.add(
            chat="group_1@chatroom",
            sender="wx_user_3",
            content="今天天气好冷",
            m=m1,
            seq=104,
            key="104",
            sender_label="王五",
            now=100.0,
        )

        # 1.0秒时还未到 1.8 秒防抖期
        self.assertEqual(len(self.debouncer.get_ready_bursts(now=101.0)), 0)

        # 2.0秒时已超过 1.8 秒防抖期
        bursts = self.debouncer.get_ready_bursts(now=102.0)
        self.assertEqual(len(bursts), 1)
        self.assertFalse(bursts[0]["has_mention"])
        self.assertEqual(bursts[0]["content"], "今天天气好冷")

    def test_preemption_cancels_pending_ambient_jobs(self):
        """测试@提及到来时，严格撤销未完成的 ambient 插话任务。"""
        qc = sqlite3.connect(queue.QUEUE_DB)
        try:
            qc.execute(
                """CREATE TABLE IF NOT EXISTS jobs(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, chat TEXT NOT NULL, event_key TEXT NOT NULL,
                    kind TEXT NOT NULL, payload TEXT NOT NULL, received TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued', answer TEXT DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
                    next_try TEXT NOT NULL DEFAULT '', detail TEXT DEFAULT '',
                    speaker TEXT NOT NULL DEFAULT '',vision_snapshot TEXT NOT NULL DEFAULT '',UNIQUE(chat,event_key))"""
            )
            # 插入一个排队中的 ambient 任务
            qc.execute(
                "INSERT INTO jobs(chat, event_key, kind, payload, received, status) VALUES (?,?,?,?,?,?)",
                (
                    "group_1@chatroom",
                    "evt_1",
                    "ambient",
                    "这风刮得脸疼",
                    "2026-10-28T12:00:00",
                    "queued",
                ),
            )
            # 插入一个生成中的 ambient 任务
            qc.execute(
                "INSERT INTO jobs(chat, event_key, kind, payload, received, status) VALUES (?,?,?,?,?,?)",
                (
                    "group_1@chatroom",
                    "evt_2",
                    "ambient",
                    "这风刮得脸疼2",
                    "2026-10-28T12:00:01",
                    "generating",
                ),
            )
            qc.commit()

            # 调用压制
            cancelled = debounce.suppress_ambient_jobs(qc, "group_1@chatroom")
            self.assertEqual(cancelled, 2)

            # 验证所有 ambient 任务均被标记为 skipped
            rows = qc.execute(
                "SELECT status, detail FROM jobs WHERE chat=?", ("group_1@chatroom",)
            ).fetchall()
            for status, detail in rows:
                self.assertEqual(status, "skipped")
                self.assertIn("抢占压制", detail)
        finally:
            qc.close()

    def test_contextual_traceback_finds_recent_speech_and_injects_prompt(self):
        """测试单独发@时，智能向前追溯 45 秒内该用户的发言并注入语境。"""
        chat = "group_test@chatroom"
        sender = "user_abc"
        now = datetime.now()

        # 刚刚用户说了话
        memory.record(chat, "user", "你不给吃？没用的东西", event_key="k1", sender=sender)

        # 此时用户发送了单纯的 @大肥鱼
        current_msg = "@大肥鱼"
        enriched = debounce.contextual_traceback(
            chat,
            sender,
            current_msg,
            max_age_seconds=45.0,
            reference_time=now,
        )

        self.assertIn("@大肥鱼", enriched)
        self.assertIn("你不给吃？没用的东西", enriched)


if __name__ == "__main__":
    unittest.main()
