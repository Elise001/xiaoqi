"""群聊分寸：接话窗口只由别人叫她打开、纯表情不接、聊天记录写清谁说的、不熟的人不损。"""

import sys
import time
from datetime import datetime
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_common as common
import xiaoqi_engagement as engagement
import xiaoqi_memory as memory
import xiaoqi_social_graph as social_graph

ROOM = "10000000001@chatroom"
ME = "wxid_bot"
OWNER = "owner"  # support.CONFIG 里的 owner_wxid
XIAOHUO = "wxid_demo_xiaohuo"
WJY = "wxid_demo_wjy"
NAMES = ("大肥鱼", "小鲸鱼", "鲸鱼娘", "大鲸鱼")


def route(t, sender, text, stamp, at_me=False):
    return engagement.classify(
        t,
        ROOM,
        sender,
        text,
        has_mention=at_me,
        my_wxid=ME,
        aliases=NAMES,
        others=("琴酒", "小火", "万剑一"),
        stamp=stamp,
    )


class EngagementWindowTests(IsolatedCase):
    def test_her_own_interjection_opens_no_window(self):
        # 10-30 12:37 她插嘴回了万剑一（ambient），之后万剑一的话都不算冲她说的
        t = engagement.EngagementTracker()
        t.record_reply(ROOM, WJY, "ambient", stamp=0)
        self.assertEqual(route(t, WJY, "[发呆]", 50), ("trivial", False))
        self.assertEqual(route(t, WJY, "自己看图", 95), (None, False))
        self.assertEqual(route(t, XIAOHUO, "那你觉得呢", 95), (None, False))

    def test_explicit_call_opens_window_but_trivial_followups_are_skipped(self):
        t = engagement.EngagementTracker()
        self.assertEqual(route(t, WJY, "@大肥鱼 帮我看看这个", 0, at_me=True), ("mention", False))
        t.record_reply(ROOM, WJY, "mention", stamp=10)
        self.assertEqual(route(t, WJY, "[发呆]", 30), ("trivial", False))
        self.assertEqual(route(t, WJY, "哈哈哈哈", 40), ("trivial", False))
        self.assertEqual(route(t, WJY, "可以", 50), ("trivial", False))
        # 她回了他，他紧接着这句是在回她
        self.assertEqual(route(t, WJY, "自己看图", 60), ("mention", False))
        # 之后没明确冲她说的只算续聊，连着两句就关窗口，要重新叫她
        self.assertEqual(route(t, WJY, "今天抽到了", 70), ("mention", True))
        self.assertEqual(route(t, WJY, "保底还没到", 80), ("mention", True))
        self.assertEqual(route(t, WJY, "下个池子再说", 90), (None, False))

    def test_others_need_to_address_her_after_a_conversation(self):
        t = engagement.EngagementTracker()
        t.record_reply(ROOM, OWNER, "mention", stamp=0)
        self.assertEqual(route(t, XIAOHUO, "你觉得这版对吗", 60), ("mention", True))
        # 只是句末带问号，不是冲她问的
        self.assertEqual(route(t, XIAOHUO, "真有这个人的歌吗", 60), (None, False))
        self.assertEqual(route(t, XIAOHUO, "今天好热", 60), (None, False))


class AttributionTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        social_graph._NAME_CACHE[WJY] = "万剑一"
        for stamp, role, sender, body in (
            (
                "2026-10-30T12:37:27",
                "user",
                WJY,
                "我现在可以适当抽个本体吧\n「引用 琴酒：“单抽出来一个本体就可以领券”」",
            ),
            ("2026-10-30T12:37:38", "assistant", WJY, "先抽个本体就行\n\n后面慢慢拿"),
            ("2026-10-30T12:37:44", "user", WJY, "[发了图片/视频：背包截图，唤魂招募券：398]"),
            ("2026-10-30T12:38:00", "user", "wxid_stranger", "这是什么游戏"),
            ("2026-10-30T12:38:30", "user", XIAOHUO, "所以说版本不对\n「引用 大肥鱼：“[语音]”」"),
            (
                "2026-10-30T12:39:45",
                "user",
                OWNER,
                "@大肥鱼 398，小傻子\n「引用 万剑一：“[图片]”」",
            ),
        ):
            key = "k:" + stamp
            memory.record(ROOM, role, body, key, sender=sender)
            with memory.connect() as c:
                c.execute("UPDATE turns SET stamp=? WHERE event_key=?", (stamp, key))

    def prompt(self, payload, sender):
        fixed = datetime(2026, 10, 30, 12, 39, 50).astimezone()
        with patch.object(common, "now_local", lambda: fixed):
            return memory.answer_prompt(ROOM, payload, sender=sender)

    def test_every_line_names_its_speaker_and_quotes_are_spelled_out(self):
        text = self.prompt("琴酒: @大肥鱼 398，小傻子\n「引用 万剑一：“[图片]”」", OWNER)
        recent = text.split("【最近聊天】", 1)[1]
        self.assertIn(
            "万剑一 引用了 琴酒 的话：“单抽出来一个本体就可以领券”，说：我现在可以适当抽个本体吧",
            recent,
        )
        self.assertIn("小鲸鱼（你） 回 万剑一：先抽个本体就行 后面慢慢拿", recent)
        self.assertIn("万剑一 发了一张图片/视频（看图模型说：背包截图，唤魂招募券：398）", recent)
        self.assertIn("群友1：这是什么游戏", recent)
        self.assertIn("小火 引用了你自己发的语音，说：所以说版本不对", recent)
        self.assertNotIn("wxid_", text)
        # 当前这条只出现一次，说话人、引用、@ 都写在目标行
        self.assertEqual(text.count("398，小傻子"), 1)
        self.assertIn(
            "【现在这句】现在说话的是 琴酒，引用了 万剑一 发的图片，@了你。"
            "下面是 琴酒 自己打的字（不是 万剑一 说的）：",
            text,
        )
        self.assertEqual(memory._newest(text), "398，小傻子")

    def test_picture_is_described_not_his_words_and_listed_once(self):
        text = self.prompt("图片/视频内容：背包截图，唤魂招募券：398", WJY)
        self.assertIn(
            "【现在这句】万剑一 发了一张图片/视频，下面是看图模型的描述，不是他打的字：", text
        )
        self.assertEqual(text.count("唤魂招募券：398"), 1)

    def test_nickname_prefix_is_not_her_words(self):
        text = self.prompt("万剑一: [发呆]", WJY)
        self.assertEqual(memory._newest(text), "[发呆]")
        self.assertIn("现在说话的是 万剑一。", text)
        # 对说话人用什么语气由心的【你和他】说（在 system 里），这里不重复
        self.assertNotIn("还不太熟", text)

    def test_nested_quote_xml_is_reduced_to_its_title(self):
        line = memory.attribute(
            "琴酒",
            '留200抽就行\n「引用 万剑一：“<?xml version="1.0"?><msg><appmsg><title>抽个本体吧</title></appmsg></msg>”」',
        )
        self.assertEqual(line, "琴酒 引用了 万剑一 的话：“抽个本体吧”，说：留200抽就行")


class FamiliarityTests(IsolatedCase):
    def seed(self, wxid, name, closeness, banter):
        from xiaoqi_heart import store

        with store.connect() as c:
            c.execute(
                "INSERT OR REPLACE INTO relations(wxid,name,closeness,banter,groups,updated)"
                " VALUES (?,?,?,?,?,?)",
                (wxid, name, closeness, banter, ROOM, time.time()),
            )

    def test_levels_come_from_heart_relations(self):
        self.seed(WJY, "万剑一", 22, 30)  # 一天里说过几句
        self.seed("wxid_new", "猫头嘤", 30, 70)  # 爱开玩笑但还不熟
        self.seed(XIAOHUO, "小火", 55, 66)
        self.seed("wxid_demo_dahuo", "大火", 38, 30)
        self.assertEqual(social_graph.familiarity(ROOM, WJY), "new")
        self.assertEqual(social_graph.familiarity(ROOM, "wxid_new"), "new")
        self.assertEqual(social_graph.familiarity(ROOM, XIAOHUO), "banter")
        self.assertEqual(social_graph.familiarity(ROOM, "wxid_demo_dahuo"), "familiar")
        self.assertEqual(social_graph.familiarity(ROOM, "wxid_never_seen"), "new")
        self.assertEqual(social_graph.familiarity(ROOM, OWNER), "owner")

    def test_context_is_friendly_to_newcomers_and_names_the_quoted_person(self):
        self.seed(WJY, "万剑一", 20, 30)
        social_graph._NAME_CACHE[WJY] = "万剑一"
        text = social_graph.get_group_social_context(ROOM, OWNER, query="398，小傻子 万剑一 [图片]")
        self.assertIn("- 万剑一：还不太熟", text)
        self.assertIn("不挖苦", text)
        # 说话的人自己的关系由心的【你和他】说，这里不重复
        self.assertNotIn("琴酒", text)

    def test_spontaneous_topic_aims_at_real_banter_friends(self):
        self.seed(XIAOHUO, "小火", 55, 66)
        self.seed(WJY, "万剑一", 20, 30)
        text = social_graph.get_group_social_context(ROOM, "")
        self.assertIn("- 小火：老损友", text)
        self.assertNotIn("万剑一", text)


class ProgramTextTests(IsolatedCase):
    def test_reminder_is_delivered_as_written(self):
        # 以前「提醒你：…」被当成私聊外的提醒指令，回成「提醒只能在私聊中设置」
        import xiaoqi_replies as replies

        memory.record("friend", "user", "明天记得叫我", "k1")
        out = replies.generate_reply(memory.ROLE, "reminder", "提醒你：交作业", None, "friend")
        self.assertEqual(out, "提醒你：交作业")


if __name__ == "__main__":
    sys.exit("用 python -m unittest discover -s tests -t tests 跑")
