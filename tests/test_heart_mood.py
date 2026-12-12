"""情绪核心：规则评估、快情绪仲裁与清零、PAD、注入块、budget、心情标签。"""

import sys
import unittest
from datetime import datetime

from support import IsolatedCase

import xiaoqi_heart as heart
import xiaoqi_style as style
from xiaoqi_heart import mood, store
from xiaoqi_heart.appraise import appraise

ROOM, FRIEND, OWNER = "room@chatroom", "wxid_friend", "owner"
T0 = datetime(2026, 10, 30, 15, 0).timestamp()


class AppraiseTests(unittest.TestCase):
    def test_labels_and_priority(self):
        self.assertEqual(appraise("你好可爱")[0], "害羞")
        self.assertEqual(appraise("你唱得好好听")[0], "得意")
        self.assertEqual(appraise("你真没用")[0], "委屈")
        self.assertEqual(appraise("你又错了")[0], "不服")
        self.assertEqual(appraise("你又记错了")[0], "心虚")
        self.assertEqual(appraise("豆包比你聪明多了")[0], "吃醋")
        self.assertEqual(appraise("今天发烧了好难受")[0], "担心")
        # 攻击优先于夸奖
        self.assertEqual(appraise("可爱是可爱 就是你太笨了")[0], "不服")

    def test_everyday_words_are_not_emotions(self):
        for text in (
            "余额不足了",
            "额度用完了吗",
            "我没用过这个",
            "对不对啊",
            "对了 问你个事",
            "这个怎么弄",
            "牛肉面",
            "吃瓜",
            "过了一会儿",
            "好的",
            "1",
            "哈哈",
            "小火最熟悉琴酒 回答对不对",  # "答对"不算夸
            "你知道你现在还剩几碗大米饭能吃吗，敢这么跟我说话",  # 威胁口气不是好奇也不是馋
        ):
            self.assertIsNone(appraise(text), text)
        self.assertEqual(appraise("你答对了")[0], "得意")
        self.assertEqual(appraise("你知道这个梗吗")[0], "好奇")


class MoodTests(IsolatedCase):
    def label(self, now):
        return mood.current(now)["label"]

    def test_broken_quote_fragment_is_noise(self):
        heart.observe(ROOM, FRIEND, "“[图片]”」", "mention", name="小火", now=T0)
        self.assertEqual(self.label(T0 + 1), "平静")

    def test_owner_late_at_night_is_not_worry(self):
        late = datetime(2026, 10, 31, 0, 40).timestamp()
        heart.observe(OWNER, OWNER, "在干嘛", "private", name="琴酒", now=late)
        self.assertNotEqual(mood.current(late + 1)["label"], "担心")

    def test_tag_cause_is_what_they_said(self):
        heart.feel(ROOM, FRIEND, "得意", 2, evidence="「引用 X：“…”」你今天唱得真好", now=T0)
        s = mood.current(T0 + 1)
        self.assertEqual((s["label"], s["cause"]), ("得意", "他说「你今天唱得真好」"))
        with store.connect() as c:
            row = c.execute("SELECT source, evidence FROM emotion_log").fetchone()
        self.assertEqual(tuple(row), ("tag", "你今天唱得真好"))

    def test_undirected_group_chatter_does_not_change_her_label(self):
        heart.observe(ROOM, FRIEND, "你真没用", "ambient", name="小火", now=T0)
        self.assertEqual(self.label(T0 + 1), "平静")

    def test_label_expires_and_neutral_messages_calm_her(self):
        heart.observe(ROOM, FRIEND, "你唱得好好听", "mention", name="小火", now=T0)
        s = mood.current(T0 + 60)
        self.assertEqual((s["label"], s["intensity"]), ("得意", 1))
        self.assertGreater(s["d"], mood.BASE_D)
        self.assertEqual(self.label(T0 + 16 * 60), "平静")  # TTL 15 分钟

        heart.observe(ROOM, FRIEND, "你唱得好好听", "mention", name="小火", now=T0)
        for n in range(3):
            heart.observe(ROOM, FRIEND, "那首歌叫什么", "mention", now=T0 + 10 + n)
        self.assertEqual(self.label(T0 + 20), "平静")

    def test_apology_turns_grievance_into_shy(self):
        heart.observe("p1", FRIEND, "你真没用", "private", name="小火", now=T0)
        self.assertEqual(self.label(T0 + 1), "委屈")
        heart.observe("p1", FRIEND, "好啦好啦 对不起", "private", now=T0 + 30)
        s = mood.current(T0 + 31)
        self.assertEqual((s["label"], s["intensity"]), ("害羞", 1))

    def test_one_person_cannot_drag_her_mood_all_day(self):
        for n in range(20):
            heart.observe("p1", FRIEND, "你真没用!!", "private", now=T0 + n)
        with store.connect() as c:
            pushed = c.execute("SELECT SUM(ABS(dp)) FROM emotion_log WHERE who=?", (FRIEND,))
            self.assertLessEqual(pushed.fetchone()[0], mood.DAILY_P_MAX + 1e-9)
            last = c.execute("SELECT intensity FROM emotion_log ORDER BY id DESC LIMIT 1")
            self.assertEqual(last.fetchone()[0], 1)  # 同标签连发被压到强度 1

    def test_pad_decays_back_to_baseline(self):
        heart.observe("p1", FRIEND, "你真没用", "private", now=T0)
        p0 = mood.current(T0 + 1)["p"]
        p1 = mood.current(T0 + 3 * 3600)["p"]  # 一个半衰期
        self.assertAlmostEqual(p1 - mood.BASE_P, (p0 - mood.BASE_P) / 2, places=2)

    def test_episode_nudges_pleasure(self):
        before = mood.current(T0)["p"]
        heart.on_episode(ROOM, 0.8, 1.0, "大家一起夸她唱歌", now=T0)
        self.assertAlmostEqual(mood.current(T0)["p"] - before, 0.08, places=3)


class ExpressionTests(IsolatedCase):
    def test_cause_only_shown_in_its_own_chat(self):
        heart.observe("p1", FRIEND, "你唱得好好听", "private", name="小火", now=T0)
        here = heart.context("p1", FRIEND, "private", "嗯嗯", now=T0 + 15 * 60 - 60)
        self.assertIn("【你此刻】有点得意（14分钟前小火说「你唱得好好听」）", here)
        self.assertIn("【这轮怎么说】一条说完", here)
        # 每轮不变的说明在 STATIC_RULES 里，注入块里不再重复
        for fixed in ("[[心情:标签强度]]", "别直接报心情"):
            self.assertIn(fixed, heart.STATIC_RULES)
            self.assertNotIn(fixed, here)
        there = heart.context(ROOM, OWNER, "mention", "在吗", now=T0 + 60)
        self.assertIn("（刚在别处被夸了）", there)
        self.assertNotIn("好听", there)

    def test_serious_questions_skip_the_mood_style(self):
        text = heart.context("p1", FRIEND, "private", "这个军团分红怎么算", now=T0)
        self.assertIn("正事先讲清楚", text)
        b = heart.budget("p1", FRIEND, "private", "这个军团分红怎么算", now=T0)
        self.assertEqual((b["serious"], b["bubbles_max"], b["chars_per_bubble"]), (True, 2, 60))
        self.assertIn("最多2条", text)
        for chatty in ("你吃了多少碗饭", "哪个好看", "怎么办呜呜呜"):
            self.assertFalse(heart.budget("p1", FRIEND, "private", chatty, now=T0)["serious"])

    def test_budget_follows_her_state(self):
        calm = heart.budget("p1", FRIEND, "private", "嗯", now=T0)
        self.assertEqual((calm["bubbles_max"], calm["chars_per_bubble"]), (1, 12))
        self.assertEqual(calm["pace_factor"], 1.0)
        self.assertLess(calm["ambient_factor"], 1)  # 插话系数能小于 1
        self.assertEqual(heart.budget("p2", OWNER, "private", "嗯", now=T0)["bubbles_max"], 2)
        for n in range(12):  # 群里正热闹：条数减少
            heart.seen_group(ROOM, f"wxid_{n}", "冲冲冲", now=T0 - 60 + n)
        self.assertEqual(heart.budget(ROOM, FRIEND, "mention", "嗯", now=T0)["bubbles_max"], 1)
        heart.observe("p1", FRIEND, "你真没用", "private", now=T0)
        sad = heart.budget("p1", FRIEND, "private", "嗯", now=T0 + 1)
        self.assertEqual(sad["bubbles_max"], 2)
        self.assertEqual(sad["sticker_moods"], "委屈 讨饭")
        self.assertGreater(sad["sticker_prob"], calm["sticker_prob"])
        late = datetime(2026, 10, 31, 0, 50).timestamp()
        sleepy = heart.budget("p1", FRIEND, "private", "嗯", now=late)
        self.assertEqual((sleepy["label"], sleepy["pace_factor"]), ("犯困", 1.6))

    def test_mood_tag_is_stripped_and_felt(self):
        out = style.polish(
            "哼 才没有\n还行吧\n[[心情:害羞2]]", "private", chat="p1", speaker=FRIEND
        )
        self.assertNotIn("心情", out)
        self.assertEqual(mood.current()["label"], "害羞")
        out = style.polish("好的\n[[心情：乱写]]", "private", chat="p1", voice=True)
        self.assertEqual(out, "好的")

    def test_switch_off_stops_injection(self):
        heart.SETTINGS_FILE.write_text('{"enabled": false}', encoding="utf-8")
        self.assertEqual(heart.context("p1", FRIEND, "private", "嗯", now=T0), "")
        self.assertEqual(heart.valence(), 0.0)


if __name__ == "__main__":
    sys.exit("用 python -m unittest discover -s tests 跑")
