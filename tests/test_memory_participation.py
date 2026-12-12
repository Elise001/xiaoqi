"""Confirmed memory and effective facts."""

import unittest
from support import IsolatedCase, FakeModel
import xiaoqi_brain as brain
import xiaoqi_memory as memory
import xiaoqi_privacy as privacy
import xiaoqi_replies as replies


class ConfirmedMemoryTests(IsolatedCase):
    def current(self, chat="alice"):
        with memory.connect() as c:
            return c.execute(
                "SELECT id,item,slot FROM memory_vault WHERE chat=? AND active=1 ORDER BY id",
                (chat,),
            ).fetchall()

    def test_confirmed_memory_survives_more_than_eighty_entries(self):
        memory.memory_command("alice", "记住：称呼：老赵")
        for i in range(110):
            memory.memory_command("alice", f"记住：项目编号{i}：测试项目{i}")
        self.assertEqual(len(self.current()), 111)
        self.assertIn("老赵", brain.get_memory_injection("alice", "我的称呼"))
        self.assertIn("老赵", memory.memory_command("alice", "记忆 查找 称呼"))

    def test_generic_keyed_corrections_are_isolated_by_contact(self):
        memory.memory_command("alice", "记住：工作地点：上海")
        memory.memory_command("bob", "记住：工作地点：上海")
        response = memory.memory_command("alice", "记忆 更新 工作地点：杭州")
        self.assertIn("杭州", response)
        self.assertEqual([r[1] for r in self.current()], ["工作地点：杭州"])
        self.assertEqual([r[1] for r in self.current("bob")], ["工作地点：上海"])
        with memory.connect() as c:
            self.assertEqual(
                c.execute('SELECT COUNT(*) FROM memory_vault WHERE chat="alice"').fetchone()[0], 2
            )

    def test_natural_negative_preference_replaces_the_matching_claim(self):
        memory.memory_command("alice", "记住：我喜欢喝咖啡")
        memory.memory_command("alice", "记住：我喜欢看电影")
        memory.memory_command("alice", "我现在不喜欢喝咖啡了")
        self.assertEqual(len(self.current()), 2)
        accept = memory.context_filter("alice")
        self.assertFalse(accept("喜好：喝咖啡"))
        self.assertTrue(accept("不喜欢：喝咖啡"))
        self.assertTrue(accept("我喜欢看电影"))

    def test_renaming_preserves_the_new_name_when_it_extends_the_old_one(self):
        memory.memory_command("alice", "以后叫我阿明")
        memory.memory_command("alice", "以后叫我阿明同学")
        accept = memory.context_filter("alice")
        self.assertFalse(accept("称呼：阿明"))
        self.assertTrue(accept("称呼：阿明同学"))

    def test_explicit_identifier_update_keeps_revision_history(self):
        memory.memory_command("alice", "记住：周三晚上复习")
        mid = self.current()[0][0]
        memory.memory_command("alice", f"记忆 修改 {mid}：周四晚上复习")
        history = memory.memory_command("alice", f"记忆 历史 {mid}")
        self.assertIn("周三", history)
        self.assertIn("周四", history)
        self.assertEqual([r[1] for r in self.current()], ["周四晚上复习"])

    def test_identifier_can_change_a_field_without_colliding_with_its_history(self):
        memory.memory_command("alice", "记住：工作地点：上海")
        mid = self.current()[0][0]
        memory.memory_command("alice", f"记忆 修改 {mid}：职业：摄影师")
        memory.memory_command("alice", "记住：工作地点：杭州")
        self.assertEqual({r[1] for r in self.current()}, {"职业：摄影师", "工作地点：杭州"})
        self.assertIn("摄影师", memory.memory_command("alice", f"记忆 历史 {mid}"))

    def test_exact_quote_updates_arbitrary_notes(self):
        memory.memory_command("alice", "记住：周三晚上复习")
        result = memory.memory_command("alice", "把“周三晚上复习”改成“周四晚上复习”，记住")
        self.assertIn("已更新", result)
        self.assertEqual(self.current()[0][1], "周四晚上复习")

    def test_ambiguous_replacement_and_foreign_identifiers_do_not_change_data(self):
        memory.memory_command("alice", "记住：周六公园散步")
        memory.memory_command("alice", "记住：周日操场散步")
        original = self.current()
        self.assertIn("唯一", memory.memory_command("alice", "把“散步”改成“跑步”，记住"))
        self.assertIn(
            "没有找到", memory.memory_command("bob", f"记忆 修改 {original[0][0]}：新内容")
        )
        self.assertEqual(self.current(), original)

    def test_provenance_is_preserved_and_retry_cannot_revert_a_later_correction(self):
        replies.generate_reply(
            memory.ROLE, "private", "记住：职业：开发者", None, "alice", "alice", source_key="msg-1"
        )
        memory.memory_command("alice", "记忆 更新 职业：摄影师", source_key="msg-2", sender="alice")
        memory.memory_command("alice", "记住：职业：开发者", source_key="msg-1")
        self.assertEqual(self.current()[0][1], "职业：摄影师")
        with memory.connect() as c:
            row = c.execute(
                "SELECT source_key,source_text,sender FROM memory_vault WHERE active=1"
            ).fetchone()
        self.assertEqual(row, ("msg-2", "记忆 更新 职业：摄影师", "alice"))

    def test_retry_of_an_unchanged_confirmation_cannot_revert_later_data(self):
        memory.memory_command("alice", "记住：职业：开发者", source_key="first")
        memory.memory_command("alice", "记住：职业：开发者", source_key="repeat")
        memory.memory_command("alice", "记忆 更新 职业：摄影师", source_key="new")
        memory.memory_command("alice", "记住：职业：开发者", source_key="repeat")
        self.assertEqual(self.current()[0][1], "职业：摄影师")

    def test_delayed_older_jobs_do_not_override_a_newer_confirmation(self):
        memory.memory_command(
            "alice", "记住：职业：开发者", source_key="a", source_time=100, source_order=1
        )
        memory.memory_command(
            "alice", "记住：职业：开发者", source_key="b", source_time=200, source_order=2
        )
        memory.memory_command(
            "alice", "记忆 更新 职业：摄影师", source_key="late", source_time=150, source_order=3
        )
        self.assertEqual(self.current()[0][1], "职业：开发者")
        memory.memory_command(
            "alice", "记忆 更新 职业：老师", source_key="new", source_time=200, source_order=4
        )
        self.assertEqual(self.current()[0][1], "职业：老师")

    def test_corrected_facts_do_not_return_through_other_memory_sources(self):
        memory.memory_command("alice", "记住：我在上海工作")
        memory.record("alice", "user", "我在上海工作", "old-turn", sender="alice")
        memory.memory_command("alice", "记忆 更新 工作地点：杭州")
        model = FakeModel()
        replies.generate_reply(memory.ROLE, "private", "我在哪工作", model, "alice", "alice")
        prompt = "\n".join(m["content"] for m in model.calls[0]["messages"])
        self.assertIn("杭州", prompt)
        self.assertNotIn("上海", prompt)

    def test_confirmed_memory_reaches_long_term_memory_only_for_its_owner(self):
        memory.memory_command("alice", "记住：我养了一只叫团子的猫")
        self.assertIn("团子", brain.get_memory_injection("alice", "团子最近怎么样"))
        self.assertNotIn("团子", brain.get_memory_injection("bob", "团子最近怎么样"))
        self.assertNotIn(
            "团子", brain.get_memory_injection("room@chatroom", "团子最近怎么样", sender="alice")
        )
        # 群里没有“记住”这条路，冒充别人写记忆也写不进去
        self.assertIsNone(memory.memory_command("room@chatroom", "记住：名字：冒充者"))

    def test_core_delete_removes_all_versions_and_user_forget_clears_both_stores(self):
        memory.memory_command("alice", "记住：职业：开发者")
        mid = self.current()[0][0]
        memory.memory_command("alice", "记忆 更新 职业：摄影师")
        memory.memory_command("alice", f"记忆 删除 {mid}")
        with memory.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM memory_vault").fetchone()[0], 0)
        memory.memory_command("alice", "记住：工作地点：杭州")
        memory.record("alice", "user", "私人记录", "turn")
        self.assertIn("清除", privacy.user_command("alice", "alice", "清除我的记忆"))
        with memory.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM memory_vault").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 0)
        self.assertFalse(memory.enabled("alice"))
        self.assertIn("关闭", memory.memory_command("alice", "记住：职业：老师"))

    def test_voice_correction_requires_a_fresh_text_confirmation(self):
        text = memory.VOICE_PREFIX + " 记住：职业：开发者"
        result = memory.memory_command("alice", text, source_key="voice-event", sender="alice")
        self.assertIn("确认记忆", result)
        self.assertEqual(self.current(), [])
        self.assertEqual(brain.facts_of("alice"), [])
        memory.memory_command("alice", "确认记忆")
        with memory.connect() as c:
            row = c.execute("SELECT item,source_text,source_key FROM memory_vault").fetchone()
        self.assertEqual(row, ("职业：开发者", text, "voice-event"))

    def test_expired_voice_confirmation_does_not_write_memory(self):
        memory.memory_command("alice", memory.VOICE_PREFIX + " 记住：职业：开发者")
        with memory.connect() as c:
            c.execute("UPDATE pending_memory SET expires=0")
        self.assertIn("过期", memory.memory_command("alice", "确认记忆"))
        self.assertEqual(self.current(), [])

    def test_a_new_text_confirmation_invalidates_a_pending_voice_change(self):
        memory.memory_command("alice", memory.VOICE_PREFIX + " 记住：职业：开发者")
        memory.memory_command("alice", "记住：职业：老师")
        self.assertIn("没有待确认", memory.memory_command("alice", "确认记忆"))
        self.assertEqual(self.current()[0][1], "职业：老师")


if __name__ == "__main__":
    unittest.main()
