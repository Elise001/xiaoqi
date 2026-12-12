"""o4：提示词与说话（续聊可跳过、看图回话、认错套话、插话只剩语气、索图用途、动图延续、心情原因、记账）。"""

from datetime import datetime, timedelta
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from support import IsolatedCase
import xiaoqi_heart as heart
import xiaoqi_learning as learning
import xiaoqi_memory as memory
import xiaoqi_replies as replies
import xiaoqi_style as style

ROOM = "room@chatroom"


class Model:
    def __init__(self, text):
        self.text, self.calls = text, []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **options):
        self.calls.append(options)
        message = SimpleNamespace(content=self.text, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def system_of(call):
    return "\n".join(m["content"] for m in call["messages"] if m["role"] == "system")


class ReplyPathTests(IsolatedCase):
    def test_followup_may_skip_and_says_so(self):
        model = Model("【跳过】")
        out = replies.generate_reply(
            memory.ROLE, "mention", "琴酒: 剩下的券囤到过年", model, ROOM, "owner", followup=True
        )
        self.assertIsNone(out)
        self.assertIn("转头跟别人说", model.calls[0]["messages"][-1]["content"])

    def test_media_path_uses_rules_and_can_skip(self):
        model = Model("跳过")
        out = replies.generate_reply(
            memory.ROLE, "media", "图片/视频内容：一张截图", model, ROOM, "u"
        )
        self.assertIsNone(out)
        self.assertIn("【我会的】", system_of(model.calls[0]))
        self.assertIn("【跳过】", model.calls[0]["messages"][-1]["content"])

    def test_rules_have_no_words_she_used_to_parrot(self):
        rules = replies._STYLE_RULES
        for word in ("程序", "指令", "这一轮", "想分几条说就换行", "直接指出来"):
            self.assertNotIn(word, rules)
        self.assertIn("[我唱了…]", rules)

    def test_morning_news_header_is_plain_speech(self):
        digest = "新闻速览（抓取时间：2026-11-01 08:40；标题来自 RSS，未经独立核实）：\n1. 标题（中新网）\nhttp://x"
        with patch("xiaoqi_media.news_answer", return_value=digest):
            out = replies.generate_reply(memory.ROLE, "morning_group_news", "", None, ROOM)
        self.assertNotIn("RSS", out)
        self.assertNotIn("～", out)
        self.assertIn("1. 标题（中新网）\nhttp://x", out)


class PolishTests(IsolatedCase):
    def test_own_up_half_sentences_are_dropped(self):
        cases = {
            "行行 是我的锅 我认\n那赔罪也得赔得像个样子": "行行\n那赔罪也得赔得像个样子",
            "哦 那是我的锅 把1级当成练度了 认。": "哦 把1级当成练度了",
            "到底是哪儿不对劲 你说 我改": "",
            "理解力你教我一句 我记下": "理解力你教我一句",
            "我认识他 我改天再说": "我认识他 我改天再说",
        }
        for text, want in cases.items():
            self.assertEqual(style.drop_own_up(text), want, text)

    def test_ambient_with_only_filler_is_skipped_not_a_sticker(self):
        for answer in ("哈哈", "[[表情:3]]", "嗯…"):
            self.assertEqual(style.polish(answer, "ambient", chat=ROOM, incoming="把bee干掉"), "")

    def test_mood_cause_is_their_words_not_her_reply(self):
        with patch.object(heart, "feel") as feel:
            style.polish(
                "唱得是有点离谱\n[[心情:心虚2]]",
                "mention",
                ROOM,
                "owner",
                incoming="大肥鱼的音色不行",
            )
        self.assertEqual(feel.call_args.kwargs["evidence"], "琴酒说「大肥鱼的音色不行」")

    def test_no_auto_sticker_when_consoling(self):
        plan = {"sticker_moods": "得意 自夸", "sticker_cooldown": 0, "sticker_prob": 1.0}
        with (
            patch.object(heart, "budget", return_value=plan),
            patch.object(learning, "pick_expression", return_value=60) as pick,
        ):
            out = style.polish("没事 钱还能再挣", "mention", ROOM, "u", incoming="安慰下万剑一")
        self.assertEqual(out, "没事 钱还能再挣")
        pick.assert_not_called()


class StickerRequestTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        rows = [
            (1, "大肥鱼摸头", "摸头杀、宠溺、别难过", ".png"),
            (2, "大肥鱼跳舞", "跳舞、开心", ".gif"),
        ]
        learning.EXPRESSIONS.mkdir(parents=True, exist_ok=True)
        with learning.connect() as c:
            for n, label, meaning, suffix in rows:
                p = learning.EXPRESSIONS / f"e{n}{suffix}"
                p.write_bytes(b"x")
                c.execute(
                    "INSERT INTO expressions(id,digest,fingerprint,label,meaning,path,created) VALUES(?,?,?,?,?,?,0)",
                    (n, f"d{n}", "0x0", label, meaning, str(p)),
                )

    def test_apology_sticker_needs_a_fitting_one(self):
        ask = "发个表情包赔罪一下"
        self.assertEqual(learning.ensure_requested_expression("对不起嘛", ask, ROOM), "对不起嘛")
        self.assertIn("库里没有贴题的", learning.expression_context(ask, ROOM))
        self.assertIsNone(learning.settle_expression("1", ROOM, ask, "对不起嘛"))
        # 不是在要图、但话里还是赔罪这件事：模型自己挑的摸头也换掉
        self.assertIsNone(learning.settle_expression("1", ROOM, "让你赔罪不是让你摸头", "行行"))
        # 没说用途照旧随便挑一张
        self.assertIn("[[表情:", learning.ensure_requested_expression("给", "发个表情包", ROOM))

    def test_gif_wish_carries_to_the_next_ask(self):
        self.assertIsNone(learning.sticker_request("有没有gif", ROOM))
        self.assertEqual(
            learning.sticker_request("来一张可爱的", ROOM), {"gif": True, "fresh": False}
        )
        self.assertIsNone(learning.sticker_request("来一张可爱的", "other"))


class MemoryBlockTests(IsolatedCase):
    def test_old_position_is_recalled_only_for_same_chat_and_before_the_question(self):
        reference = datetime(2026, 11, 8, 12, 0)
        with memory.connect() as c:
            c.executemany(
                "INSERT INTO turns(chat,role,body,stamp,sender) VALUES(?,?,?,?,?)",
                [
                    (ROOM, "assistant", "我押T1不改了", "2026-11-07T20:56:00", "owner"),
                    ("other@chatroom", "assistant", "我押隔壁队", "2026-11-08T10:00:00", "owner"),
                    (ROOM, "assistant", "我押未来队", "2026-11-08T12:01:00", "owner"),
                ]
                + [
                    (
                        ROOM,
                        "user",
                        f"聊天填充{i}",
                        (reference - timedelta(minutes=5) + timedelta(seconds=i)).isoformat(),
                        "owner",
                    )
                    for i in range(25)
                ],
            )
        prompt = memory.answer_prompt(
            ROOM, "你明天要押谁", "owner", source_time=reference.timestamp()
        )
        self.assertIn("【以前的相关表态】", prompt)
        self.assertIn("2026-11-07 20:56 你：我押T1不改了", prompt)
        self.assertNotIn("隔壁队", prompt)
        self.assertNotIn("未来队", prompt)
        unrelated = memory.answer_prompt(
            ROOM, "晚上吃什么", "owner", source_time=reference.timestamp()
        )
        self.assertNotIn("【以前的相关表态】", unrelated)
        with patch.object(memory, "enabled", return_value=False):
            opted_out = memory.answer_prompt(
                ROOM, "你明天要押谁", "owner", source_time=reference.timestamp()
            )
        self.assertNotIn("【以前的相关表态】", opted_out)

    def test_named_teams_filter_other_matches_before_limit(self):
        reference = datetime(2026, 11, 8, 12)
        with memory.connect() as c:
            for i, team in enumerate(["T1", "G2", "T10", "GEN", "ABC", "XYZ"]):
                c.execute(
                    "INSERT INTO turns(chat,role,body,stamp,sender) VALUES(?,?,?,?,?)",
                    (ROOM, "assistant", f"我押{team}", f"2026-11-08T10:0{i}:00", "u"),
                )
        out = memory.previous_positions(ROOM, "T1 那场你看好谁", reference, None, lambda _: True)
        self.assertIn("我押T1", out)
        for team in ["T10", "G2", "XYZ"]:
            self.assertNotIn(team, out)

    def test_lively_chat_shows_more_lines(self):
        t0 = datetime(2026, 10, 30, 23, 0)
        lively = [(t0 + timedelta(seconds=20 * i), f"l{i}") for i in range(30)]
        self.assertEqual(len(memory.visible_lines(lively, True)), memory.LIVELY_LINES)
        slow = [(t0 + timedelta(minutes=5 * i), f"l{i}") for i in range(30)]
        self.assertEqual(len(memory.visible_lines(slow, True)), memory.GROUP_LINES)

    def test_inbox_hints_sit_before_the_message(self):
        prompt = memory.answer_prompt(ROOM, "琴酒: 【他上一句：“发个表情包”】 那就这样", "owner")
        self.assertIn("【他上一句：“发个表情包”】\n\n【现在这句】现在说话的是 琴酒", prompt)
        self.assertEqual(memory._newest(prompt), "那就这样")

    def test_quote_of_herself(self):
        line = memory.attribute("琴酒", "继续「引用 你自己：“[图片]”」")
        self.assertEqual(line, "琴酒 引用了你自己发的图片，说：继续")

    def test_memory_block_keeps_only_items(self):
        block = "【你记得的事】跟眼前这句有关才用……\n- 今天·经历：点歌\n- 昨天·事实：旧的"
        out = memory._memory_lines(block, lambda body: "旧的" not in body)
        self.assertEqual(out, "【你记得的事】\n- 今天·经历：点歌")


class UsageTests(IsolatedCase):
    def test_cache_hits_are_recorded(self):
        usage = SimpleNamespace(
            prompt_tokens=1000, completion_tokens=50, prompt_cache_hit_tokens=800
        )
        learning.record_usage(SimpleNamespace(usage=usage))
        day = datetime.now().strftime("%Y-%m-%d")
        with learning.connect() as c:
            got = dict(
                c.execute("SELECT key,value FROM activity WHERE key LIKE 'usage:%'").fetchall()
            )
        self.assertEqual(got[f"usage:{day}:cache_hit"], 800)
        self.assertEqual(got[f"usage:{day}:prompt"], 1000)


if __name__ == "__main__":
    unittest.main()
