"""联调：冲她说的话，她只写了第一行草稿（和心情标签）就停了，不当跳过，同样的消息再问一次；
插话、看图、续聊里没叫她的、写了【跳过】的、刚被嫌话多的照旧。例子取自评测台 followup_5784、mention_5805。"""

from types import SimpleNamespace

from support import IsolatedCase

import xiaoqi_engagement as engagement
import xiaoqi_memory as memory
import xiaoqi_replies as replies

ROOM = "room@chatroom"
DRAFT = "[[想:琴酒问我｜DQ HD1+2混乱怎么解｜认真问，直接答]]\n[[心情:平静2]]"


class Script:
    """按顺序给出回复，最后一条用完就一直给它。"""

    def __init__(self, *texts):
        self.texts, self.calls = list(texts), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **options):
        self.calls.append(options)
        text = self.texts[min(len(self.calls), len(self.texts)) - 1]
        message = SimpleNamespace(content=text, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    def asked(self, n):
        return [m for m in self.calls[n]["messages"] if m["role"] == "user"][-1]["content"]


def reply(model, kind, payload, chat=ROOM, speaker="owner", **kw):
    return replies.generate_reply(memory.ROLE, kind, payload, model, chat, speaker, **kw)


class DraftOnlyRetryTests(IsolatedCase):
    def test_called_by_name_and_only_drafted_asks_again(self):
        model = Script(DRAFT, "[[想:同上｜同上｜接]]\n混乱等它自己消 或者挨一下就醒")
        out = reply(model, "mention", "琴酒: @大肥鱼 勇者斗恶龙hd1+2的混乱debuff到底怎么解")
        self.assertEqual(len(model.calls), 2)
        self.assertIn("混乱等它自己消", out)
        self.assertNotIn(replies.RETRY_NUDGE, model.asked(0))
        self.assertTrue(model.asked(1).endswith(replies.RETRY_NUDGE))
        self.assertEqual(model.asked(1), model.asked(0) + "\n\n" + replies.RETRY_NUDGE)

    def test_second_empty_answer_is_a_skip(self):
        model = Script(DRAFT)
        self.assertIsNone(reply(model, "mention", "琴酒: @大肥鱼 你还缺一点核心"))
        self.assertEqual(len(model.calls), 2)

    def test_private_chat_also_asks_again(self):
        model = Script(DRAFT, "在呢")
        self.assertEqual(reply(model, "private", "在吗", chat="wxid_friend", speaker="wxid_friend"), "在呢")
        self.assertEqual(len(model.calls), 2)

    def test_followup_only_when_she_is_named(self):
        model = Script(DRAFT, "我觉得帮琴酒")
        reply(model, "mention", "琴酒: 剩下的券囤到过年", followup=True)
        self.assertEqual(len(model.calls), 1)  # 续聊里没叫她：只写草稿就是不接
        model = Script(DRAFT, "我觉得帮琴酒")
        self.assertIn("帮琴酒", reply(model, "mention", "琴酒: 大肥鱼你帮谁", followup=True))
        self.assertEqual(len(model.calls), 2)

    def test_written_skip_hush_ambient_and_media_are_left_alone(self):
        for kind, payload, answer in (
            ("mention", "琴酒: @大肥鱼 哈哈", "[[想:逗我玩｜没梗｜不接]]\n【跳过】"),
            ("mention", f"琴酒: @大肥鱼 又说话了\n{engagement.HUSH_HINT}", DRAFT),
            ("ambient", "小火: 今晚打谁", DRAFT),
            ("media", "图片/视频内容：一张游戏截图", DRAFT),
        ):
            model = Script(answer, "不该有第二次")
            self.assertIsNone(reply(model, kind, payload), (kind, payload))
            self.assertEqual(len(model.calls), 1, (kind, payload))
