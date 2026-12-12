"""长期记忆是事实的唯一来源：记忆账本同步、去重、冷却、复读提醒、日期。"""

import unittest
from datetime import datetime
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_brain as brain
import xiaoqi_common as common
import xiaoqi_memory as memory

OWNER = "owner"
ROOM = "room@chatroom"


class LongTermMemoryTests(IsolatedCase):
    def prompt(self, chat, text, sender):
        return memory.answer_prompt(chat, text, sender=sender)

    def test_legacy_fact_paths_are_gone(self):
        for name in ("remember_fact", "relevant_facts", "memory_relevant"):
            self.assertFalse(hasattr(memory, name), name)
        with memory.connect() as c:
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn("important_facts", tables)

    def test_correction_replaces_the_old_fact_in_long_term_memory(self):
        memory.memory_command("alice", "记住：工作地点：上海")
        memory.memory_command("alice", "记忆 更新 工作地点：杭州")
        prompt = self.prompt("alice", "我在哪工作", "alice")
        self.assertIn("杭州", prompt)
        self.assertNotIn("上海", prompt)
        mid = memory.memory_command("alice", "记忆 查看").split("\n")[1].split(".")[0]
        memory.memory_command("alice", f"记忆 删除 {mid}")
        brain._INJECTED.clear()
        self.assertNotIn("杭州", brain.get_memory_injection("alice", "我在哪工作"))

    def test_turn_is_ingested_once_per_event_key(self):
        with patch.object(brain, "ingest_message") as ingest:
            memory.record("alice", "user", "今天去爬山", "recv:1", sender="alice")
            memory.record("alice", "user", "今天去爬山", "recv:1", sender="alice")
        self.assertEqual(ingest.call_count, 1)

    def test_owner_private_chat_recalls_group_memories_others_do_not(self):
        _, engine, _ = brain._ready()
        engine.remember(
            "黑火是另一个燎原火，群名片带黑火",
            "fact",
            importance=0.6,
            source=ROOM,
            visibility="group",
            entities=[("黑火", "person")],
        )
        self.assertIn("燎原火", brain.get_memory_injection(OWNER, "那黑火是谁", sender=OWNER))
        self.assertEqual(brain.get_memory_injection("bob", "那黑火是谁", sender="bob"), "")

    def test_same_memory_is_not_injected_twice_within_cooldown(self):
        _, engine, _ = brain._ready()
        engine.remember(
            "大火战力最高，是带飞大哥",
            "fact",
            importance=0.6,
            source=ROOM,
            visibility="group",
            entities=[("大火", "person")],
        )
        self.assertIn("带飞", brain.get_memory_injection(ROOM, "大火厉害吗", sender="x"))
        self.assertNotIn("带飞", brain.get_memory_injection(ROOM, "大火厉害吗", sender="x"))

    def test_scene_line_has_weekday_and_month_length(self):
        fixed = datetime(2026, 10, 29, 10, 20).astimezone()
        with patch.object(common, "now_local", lambda: fixed):
            prompt = self.prompt(OWNER, "AL还有32号的复活赛要打", OWNER)
        self.assertIn("2026-10-29 星期四 上午 10:20", prompt)
        self.assertIn("10月只有31天", prompt)

    def test_extraction_keeps_only_real_entities(self):
        data = {
            "episode": "琴酒让大肥鱼@小火，点歌功能出了问题",
            "entities": [
                {"name": "小火", "type": "person"},
                {"name": "点歌功能", "type": "topic"},
                {"name": "群友", "type": "person"},
            ],
            "relations": [
                {"src": "琴酒", "dst": "小火", "relation": "调侃"},
                {"src": "小火", "dst": "点歌功能", "relation": "使用"},
            ],
        }
        brain._write(ROOM, data, 0, "", {})
        store, _, gov = brain._ready()
        self.assertEqual([r[0] for r in store.q("SELECT name FROM entities")], ["小火"])
        self.assertEqual(store.q("SELECT COUNT(*) FROM relations")[0][0], 0)
        store.entity("改备注", "topic")
        self.assertEqual(gov.prune_entities(brain.GENERIC_NAMES), 1)


if __name__ == "__main__":
    unittest.main()
