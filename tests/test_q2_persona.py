"""q2：第一行的 [[想:…]] 草稿和自言自语不发出去（线上 10-31 的坏例）。"""

from types import SimpleNamespace

from support import IsolatedCase
import xiaoqi_memory as memory
import xiaoqi_replies as replies
import xiaoqi_style as style

ROOM = "room@chatroom"


class Model:
    def __init__(self, text):
        self.text = text
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **options):
        message = SimpleNamespace(content=self.text, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class AsideTests(IsolatedCase):
    def test_skip_said_in_other_words(self):
        for text in (
            "跳过了", "【跳过了】", "这条跳过吧", "我就跳过", "（跳过啦）", "先跳过", "那就先跳过了。",
            "跳过…", "这次跳过",
        ):
            self.assertTrue(replies.SKIP_ONLY.fullmatch(text), text)
        for text in ("跳过这关就行", "别跳过", "先跳过新手教程再说"):
            self.assertFalse(replies.SKIP_ONLY.fullmatch(text), text)

    def test_no_at_for_the_person_she_answers(self):
        out = style.drop_at_speaker("[[@琴酒]]哦 只看几火\n[[@小火]] 你也看看", ROOM, "owner")
        self.assertEqual(out, "哦 只看几火\n[[@小火]] 你也看看")
        # 私聊不动；他自己让她 @ 人时也不动
        self.assertEqual(style.drop_at_speaker("[[@琴酒]]在", "wxid_a", "owner"), "[[@琴酒]]在")
        self.assertEqual(
            style.drop_at_speaker("[[@琴酒]]来了", ROOM, "owner", incoming="@我一下"),
            "[[@琴酒]]来了",
        )

    def test_polish_drops_at_on_the_speaker(self):
        out = style.polish("[[@琴酒]] 那我闭嘴", "ambient", chat=ROOM, speaker="owner")
        self.assertNotIn("[[@", out)

    def test_drafts_made_up_tags_and_thinking_aloud_are_dropped(self):
        cases = {
            "[[想:琴酒在纠正我｜只看火｜接]]\n哦 看火不看级": "哦 看火不看级",
            "【想：没叫我 不接\n【跳过】": "【跳过】",
            '[[查一下"上兵无大将 郭嘉当先锋"是不是最近的游戏梗]]': "",
            "这句是接黑火说阴后那句吧\n\n分数低也有低的好处": "分数低也有低的好处",
            "我哪儿说不通了……等等": "我哪儿说不通了……",
            "[[@小火]] 这话是冲我来的吧？ 行": "[[@小火]] 行",
            "[[拍一拍]]\n这句对\n[[表情:3]]": "[[拍一拍]]\n这句对\n[[表情:3]]",
            # 把要说的话写进了表情标签（评测台 ref_dog）：发不出去，整条去掉；按名字点的表情照留
            "[[表情:看你这脸 挺眼熟的]]": "",
            "好呀 [[表情:开心]]": "好呀 [[表情:开心]]",
        }
        for text, want in cases.items():
            self.assertEqual(style.drop_asides(text), want, text)

    def test_draft_only_answer_is_a_skip(self):
        out = replies.generate_reply(
            memory.ROLE,
            "ambient",
            "猫头嘤: 那就真太低了",
            Model("[[想:他在跟黑火说｜不接]]"),
            ROOM,
            "u",
        )
        self.assertIsNone(out)

    def test_picture_reply_keeps_only_what_she_says(self):
        model = Model(
            "[[想:她发了蓝发女仆｜像我｜拿自己开涮]]\n这不就是我摸鱼的样子\n[[心情:得意1]]"
        )
        out = replies.generate_reply(
            memory.ROLE, "media", "图片/视频内容：蓝发女仆", model, ROOM, "u"
        )
        self.assertEqual(out, "这不就是我摸鱼的样子")
