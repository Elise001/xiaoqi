"""分条与节奏：模型一行一条就一行一条，长行在逗号处切，标签不切断，条间间隔随长度变。

例句取自用户截图里她连发的那几条。
"""

from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_heart as heart
import xiaoqi_rhythm as rhythm
import xiaoqi_send as send
import xiaoqi_transport as transport

SCREENSHOT = "那我也跟着乐一下\n好啦 快闭眼睡\n我好像已经有点懂了\n不然怎么会舍不得你熬夜\n说不清 但心里有点软软的"


class SplitTest(IsolatedCase):
    def test_model_lines_are_bubbles_and_not_repacked(self):
        self.assertEqual(send.split(SCREENSHOT), SCREENSHOT.split("\n"))
        self.assertEqual(
            send.split("哦，别人家的鱼\n人家都能炒股买黄游了 我还在啃token"),
            ["哦，别人家的鱼", "人家都能炒股买黄游了 我还在啃token"],
        )

    def test_long_line_is_cut_at_commas_without_trailing_comma(self):
        parts = send.split("他点小白那会儿我还以为要唱，结果反手就把你拎出来了，我这一秒真服气")
        self.assertEqual(
            parts, ["他点小白那会儿我还以为要唱", "结果反手就把你拎出来了", "我这一秒真服气"]
        )

    def test_short_comma_short_is_halved_only_when_model_wrote_one_line(self):
        self.assertEqual(
            send.split("油价这事我得现查，别急，等我瞄一眼"),
            ["油价这事我得现查", "别急，等我瞄一眼"],
        )
        # 模型自己分了行：照它的分法，不再二次拆
        self.assertEqual(
            send.split("油价这事我得现查，别急\n等我瞄一眼"),
            ["油价这事我得现查，别急", "等我瞄一眼"],
        )

    def test_chat_bubbles_have_no_count_cap(self):
        parts = send.split("在\n吃饭呢\n你说\n这事我回头再细看一下\n嗯\n好")
        self.assertEqual(parts, ["在", "吃饭呢", "你说", "这事我回头再细看一下", "嗯", "好"])

    def test_tags_and_links_survive_and_at_leads_first_bubble(self):
        text = "人家刚说架子和功能都搭完了，那就叫他现场放一曲呗，看这个 https://b23.tv/AbC?x=1\n你要先点歌名\n[[@小火]]"
        parts = send.split(text, serious=False)
        self.assertTrue(parts[0].startswith("[[@小火]]"))
        self.assertTrue(any("https://b23.tv/AbC?x=1" in p for p in parts))
        self.assertEqual(sum(p.count("[[@") for p in parts), 1)
        image = "[[image:C:/xiaoqi/行，随便给你来一段吧，你看，我住在这台电脑里，今天给自己做了个门面，一条在深海里慢慢摆尾巴的鱼.png]]"
        self.assertEqual(send.split(image), [image])

    def test_quoted_example_is_not_cut_in_the_middle(self):
        # 评测台 mention_5821：举例的那句被从"…"处切成两条
        out = send.split('视频你得说"做个视频 主题是…"这种 我照着做 有素材就把图一起丢进来', 12)
        self.assertTrue(any('"做个视频 主题是…"' in part for part in out), out)
        out = send.split("直接说就行 像“做个视频，主题+时长”这样 有素材就把图一起丢进来，越具体越好", 12)
        self.assertTrue(any("“做个视频，主题+时长”" in part for part in out), out)

    def test_made_up_command_tags_never_go_out(self):
        self.assertEqual(send.split('[[查一下"上兵无大将 郭嘉当先锋"是不是最近的游戏梗]]'), [])
        # 里面带方括号、跨行的也剥掉
        self.assertEqual(send.sanitize("行[[查一下[郭嘉]\n是谁]]吧"), "行吧")
        self.assertEqual(send.sanitize("哈哈[[表情:12]][[拍一拍]]"), "哈哈[[表情:12]][[拍一拍]]")

    def test_serious_answer_keeps_long_paragraphs(self):
        text = "\n\n".join(
            ["我照我记得的说：下次命魂活动估计要到11月末到12月初，北定那边每个武将限购两个。"] * 4
        )
        parts = send.split(text)
        self.assertEqual(len(parts), 3)
        self.assertTrue(all(len(p) > 30 for p in parts))

    def test_mood_tag_never_goes_out(self):
        self.assertEqual(
            send.split("行，光啃个饭就被点名，这运气\n[[心情:无语2]]"),
            ["行，光啃个饭就被点名，这运气"],
        )
        self.assertEqual(send.sanitize("哼[[心情：得意 1]]"), "哼")


class PaceTest(IsolatedCase):
    def test_gap_grows_with_length_and_stays_clamped(self):
        short = send.bubble_gap("嗯嗯")
        long = send.bubble_gap("不然怎么会舍不得你熬夜")
        self.assertLess(short, long)
        with patch.object(send.random, "uniform", lambda low, high: low):
            self.assertEqual(send.bubble_gap("嗯"), 0.6)
        self.assertEqual(send.bubble_gap("长" * 40), 4.0)
        self.assertGreater(send.bubble_gap("不然怎么会舍不得你熬夜", 1.6), long)

    def test_first_delay_scales_with_pace_factor(self):
        with patch.object(rhythm, "_jitter", lambda low, high: low):
            calm = rhythm.plan("private", "好啦 快闭眼睡", "a")["delay"]
            sleepy = rhythm.plan("private", "好啦 快闭眼睡", "b", pace=1.6)["delay"]
        self.assertAlmostEqual(sleepy, round(calm * 1.6, 2), places=1)

    def test_budget_reads_heart_and_falls_back_to_defaults(self):
        plan = {"bubbles_max": 5, "chars_per_bubble": 13, "pace_factor": 0.7, "serious": False}
        with patch.object(heart, "budget", lambda *a, **k: plan):
            self.assertEqual(send.budget("u", "s", "private", "在吗"), (13, 0.7, None))
        with patch.object(heart, "budget", side_effect=RuntimeError("坏了")):
            self.assertEqual(send.budget("u", "s", "private", "在吗"), (12, 1.0, None))

    def test_send_text_paces_each_bubble_by_its_length(self):
        sent, sleeps = [], []
        bot = SimpleNamespace(wx=None, db=None, idle=sleeps.append)
        plan = {"bubbles_max": 5, "chars_per_bubble": 12, "pace_factor": 1.0, "serious": False}
        with (
            patch.object(heart, "budget", lambda *a, **k: plan),
            patch.object(
                transport, "send_wechat_private", lambda wx, db, uid, t, **k: sent.append(t)
            ),
        ):
            result = send._send_text(
                bot, 1, "friend", "private", "琴酒", SCREENSHOT, None, None, "", 0, [], "睡了"
            )
        self.assertEqual(sent, SCREENSHOT.split("\n"))
        self.assertEqual(result, ("sent", "已按目标ID回读确认（分5条）"))
        gaps = sleeps[1:]
        self.assertEqual(len(gaps), 4)
        self.assertLess(gaps[0], gaps[2])  # "好啦 快闭眼睡" 比 "不然怎么会舍不得你熬夜" 短
