"""@ 解析、接话窗口、回复润色。"""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase
import xiaoqi_engagement as engagement
import xiaoqi_mention as mention
import xiaoqi_style as style

ROOM = "room@chatroom"
MEMBERS = [
    {"username": "bot", "nick_name": "小鲸鱼"},
    {"username": "wxid_demo_xiaohuo", "nick_name": "路人"},
    {"username": "wxid_demo_heihuo", "nick_name": "dz"},
    {"username": "wxid_demo_mu", "nick_name": "小火龙"},
    {"username": "u_rabbit", "nick_name": "兔"},
    {"username": "u_rabbit2", "nick_name": "小白兔"},
]
CARDS = {
    "wxid_demo_xiaohuo": "燎原火",
    "wxid_demo_heihuo": "燎原火",
    "wxid_demo_mu": "燎原火",
}


class MentionTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.db = SimpleNamespace(get_group_members=lambda chat: MEMBERS)
        patcher = patch("xiaoqi_social_graph._load_chatroom_cards", return_value=CARDS)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_nicknames_resolve_to_unique_member(self):
        self.assertEqual(
            mention.resolve(self.db, ROOM, "小火", my_wxid="bot")["uid"], "wxid_demo_xiaohuo"
        )
        self.assertEqual(
            mention.resolve(self.db, ROOM, "黑火", my_wxid="bot")["uid"], "wxid_demo_heihuo"
        )
        self.assertEqual(mention.resolve(self.db, ROOM, "沐", my_wxid="bot")["uid"], "wxid_demo_mu")
        self.assertEqual(
            mention.resolve(self.db, ROOM, "我", speaker="u_rabbit")["uid"], "u_rabbit"
        )

    def test_shared_group_card_is_refused(self):
        with self.assertRaises(mention.MentionError):
            mention.resolve(self.db, ROOM, "燎原火", my_wxid="bot")

    def test_picker_keyword_is_unique_substring(self):
        rabbit = mention.resolve(self.db, ROOM, "兔", my_wxid="bot")
        # “兔”是“小白兔”的子串，选择器里会出来两个人
        with self.assertRaises(mention.MentionError):
            mention.picker_keyword(self.db, ROOM, rabbit, my_wxid="bot")
        fire = mention.resolve(self.db, ROOM, "小火", my_wxid="bot")
        self.assertEqual(mention.picker_keyword(self.db, ROOM, fire, my_wxid="bot"), "路人")

    def test_request_hint(self):
        hint = mention.request_hint(self.db, ROOM, "@大肥鱼 帮我@一下小火", my_wxid="bot")
        self.assertIn("[[@小火]]", hint)
        hint = mention.request_hint(self.db, ROOM, "把燎原火叫出来", my_wxid="bot")
        self.assertIn("问清", hint)


class EngagementTests(IsolatedCase):
    def test_conversation_continues_without_at(self):
        t = engagement.EngagementTracker()

        def route(sender, text, stamp, at_me=False):
            return engagement.classify(t, ROOM, sender, text, has_mention=at_me, stamp=stamp)

        self.assertEqual(route("a", "@大肥鱼 在吗", 90, at_me=True), ("mention", False))
        t.record_reply(ROOM, "a", stamp=100)
        self.assertEqual(route("b", "你觉得呢", 150), ("mention", True))
        self.assertEqual(route("b", "今天好热", 150), (None, False))
        self.assertEqual(route("a", "@兔 你来", 150), ("elsewhere", False))
        # 跟别人说过一句，他的窗口就关了，只剩"她刚开过口"的热度
        self.assertEqual(route("a", "那你呢", 200), ("mention", True))
        self.assertEqual(route("b", "今天好热", 400), (None, False))

    def test_name_call(self):
        self.assertTrue(engagement.explicit_name_call("大肥鱼你在吗"))
        self.assertFalse(engagement.explicit_name_call("讨论大肥鱼的暗号"))


class StyleTests(IsolatedCase):
    def test_owner_vocative_removed(self):
        self.assertEqual(style.tame_owner("老大你又来了", True), "你又来了")
        self.assertNotIn("老大", style.tame_owner("在呢 老大", False))

    def test_wechat_emoji_becomes_sticker(self):
        with (
            patch("xiaoqi_learning.pick_expression", return_value=7),
            patch("random.random", return_value=0.0),
        ):
            out = style.polish("你又来 [捂脸] 🐋", "mention", chat="s1")
        self.assertEqual(out, "你又来\n[[表情:7]]")


if __name__ == "__main__":
    unittest.main()
