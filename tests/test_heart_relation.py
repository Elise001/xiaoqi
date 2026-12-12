"""关系：亲近/信任/玩笑容忍/称呼/惦记的更新、【你和他】、想念度、冷落、别名、补回消息的时间。"""

import json
import sys
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_privacy as privacy
import xiaoqi_heart as heart
import xiaoqi_inbox as inbox
import xiaoqi_memory as memory
import xiaoqi_mention as mention
import xiaoqi_schedule as schedule
import xiaoqi_social_graph as social_graph
from xiaoqi_heart import relation

ROOM, FRIEND, OWNER = "room@chatroom", "wxid_friend", "owner"
T0 = datetime(2026, 10, 30, 15, 0).timestamp()
DAY = 86400


class RelationTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        social_graph._NAME_CACHE[FRIEND] = "小火"

    def say(self, chat, who, text, kind, now, name="小火"):
        heart.observe(chat, who, text, kind, name=name, now=now)

    def test_owner_starts_close_others_from_zero(self):
        self.say(OWNER, OWNER, "在吗", "private", T0, name="琴酒")
        self.say(ROOM, FRIEND, "大家好", "ambient", T0)
        self.assertEqual(relation.get(OWNER, T0)["closeness"], 85)
        self.assertEqual(relation.get(FRIEND, T0)["closeness"], 20)
        self.assertEqual(relation.level(OWNER), "owner")
        self.assertEqual(relation.level(FRIEND), "new")
        self.assertEqual(social_graph.familiarity(ROOM, FRIEND), "new")
        # 不冲她说的群聊只记见过，不涨亲近
        self.assertEqual(relation.get(FRIEND, T0)["day_count"], 0)

    def test_closeness_gains_are_capped_daily_and_decay_back(self):
        for i, text in enumerate(("你好厉害", "你真可爱", "今天聊点啥", "再来一句")):
            self.say(ROOM, FRIEND, text, "mention", T0 + i)
        # +2 +2 +1，每天封顶 +3
        self.assertAlmostEqual(relation.get(FRIEND, T0 + 10)["closeness"], 23, places=2)
        self.say(ROOM, FRIEND, "你真没用", "mention", T0 + 20)
        self.assertAlmostEqual(relation.get(FRIEND, T0 + 20)["closeness"], 20, places=2)
        self.say(ROOM, FRIEND, "你好厉害", "mention", T0 + DAY)  # 第二天重新算封顶
        self.assertAlmostEqual(relation.get(FRIEND, T0 + DAY)["closeness"], 22, places=1)
        self.assertLess(relation.get(FRIEND, T0 + DAY + 30 * DAY)["closeness"], 21.1)
        # 琴酒怎么都不低于 70
        for i in range(10):
            self.say(OWNER, OWNER, "你真没用", "private", T0 + i, name="琴酒")
        self.assertAlmostEqual(relation.get(OWNER, T0 + 10)["closeness"], 70, places=2)
        self.assertAlmostEqual(relation.get(OWNER, T0 + 100 * DAY)["closeness"], 85, delta=2)

    def test_banter_grows_only_when_he_joked_first_and_laughs(self):
        self.say(ROOM, FRIEND, "大肥鱼又在摸鱼", "mention", T0)
        heart.record_reply(ROOM, FRIEND, "你行你上 菜就多练", now=T0 + 5)
        self.say(ROOM, FRIEND, "哈哈哈哈 笑死", "mention", T0 + 20)
        self.assertEqual(relation.get(FRIEND)["banter"], 32)
        # 她先损，他笑了也不算
        heart.record_reply(ROOM, FRIEND, "你又连跪了吧", now=T0 + 2000)
        self.say(ROOM, FRIEND, "哈哈", "mention", T0 + 2010)
        self.assertEqual(relation.get(FRIEND)["banter"], 32)
        # 损完他不高兴
        heart.record_reply(ROOM, FRIEND, "嘴硬", now=T0 + 3000)
        self.say(ROOM, FRIEND, "不好笑 过分了", "mention", T0 + 3010)
        self.assertEqual(relation.get(FRIEND)["banter"], 27)

    def test_address_only_from_the_person_and_titles_only_from_owner(self):
        self.say(ROOM, FRIEND, "以后叫我爸爸", "mention", T0)
        r = relation.get(FRIEND)
        self.assertEqual((r["address"], r["trust"]), ("", 48))
        self.say(ROOM, FRIEND, "以后叫我阿火吧", "mention", T0 + 1)
        self.assertEqual(relation.get(FRIEND)["address"], "阿火")
        self.say(OWNER, OWNER, "以后叫我老大", "private", T0, name="琴酒")
        self.assertEqual(relation.get(OWNER)["address"], "老大")

    def test_lines_keep_private_concerns_out_of_groups(self):
        self.say(OWNER, OWNER, "最近好累 不舒服", "private", T0 - 2.5 * DAY, name="琴酒")
        self.say(OWNER, OWNER, "我回来了", "private", T0, name="琴酒")
        private = heart.context(OWNER, OWNER, "private", "我回来了", now=T0 + 60)
        line = next(x for x in private.splitlines() if x.startswith("【你和他】"))
        self.assertIn("琴酒：养大你的人，你最偏心他", line)
        self.assertIn("隔了2天才来找你，你有点想他", line)
        self.assertIn("你惦记着他说过「最近好累 不舒服」", line)
        group = heart.context(ROOM, OWNER, "mention", "在吗", now=T0 + 60)
        line = next(x for x in group.splitlines() if x.startswith("【你和他】"))
        self.assertIn("你暗暗偏心的人", line)
        self.assertNotIn("好累", group)
        # 他说好了就放下
        self.say(OWNER, OWNER, "已经好多了", "private", T0 + 120, name="琴酒")
        self.assertEqual(relation.notes(OWNER, OWNER, T0 + 120)["concern"], [])

    def test_lines_for_banter_friend_and_newcomer(self):
        relation.note(FRIEND, "joke", "《小白》版本之争", ROOM, now=T0)
        relation.note(FRIEND, "joke", "私聊里的梗", FRIEND, now=T0)
        self.say(ROOM, FRIEND, "在吗", "mention", T0)
        with relation.store.connect() as c:
            c.execute(
                "UPDATE relations SET closeness=55,banter=66,updated=? WHERE wxid=?", (T0, FRIEND)
            )
        ctx = {"chat": ROOM, "speaker": FRIEND, "group": True, "now": T0 + 5}
        line = relation.lines(ctx)[0]
        self.assertTrue(line.startswith("【你和他】小火：老损友"))
        self.assertIn("你们的老梗：《小白》版本之争", line)
        self.assertNotIn("私聊里的梗", line)
        social_graph._NAME_CACHE["wxid_new"] = "万剑一"
        line = relation.lines({**ctx, "speaker": "wxid_new"})[0]
        self.assertTrue(line.startswith("【你和他】万剑一：还不太熟"))

    def test_opted_out_people_are_not_tracked_and_forget_clears(self):
        self.say(FRIEND, FRIEND, "今天发烧了好难受", "private", T0)
        self.assertEqual(len(relation.notes(FRIEND, FRIEND, T0)["concern"]), 1)
        privacy.user_command(FRIEND, FRIEND, "清除我的记忆")
        self.assertIsNone(relation.get(FRIEND))
        self.say(FRIEND, FRIEND, "你好厉害", "private", T0 + 10)
        self.assertIsNone(relation.get(FRIEND))

    def test_miss_orders_proactive_candidates(self):
        self.say(OWNER, OWNER, "晚安", "private", T0, name="琴酒")
        self.say(FRIEND, FRIEND, "晚安", "private", T0)
        later = T0 + 2 * DAY
        self.assertGreater(relation.miss(OWNER, later), 1.2)
        self.assertLess(relation.miss(FRIEND, later), 1.2)
        seen = datetime.fromtimestamp(T0).astimezone()
        with patch("time.time", lambda: later):
            got = schedule._missed([(FRIEND, seen), (OWNER, seen)])
        self.assertEqual(got, [(OWNER, seen)])

    def test_snub_halves_ambient_chance(self):
        # 冷落按 seen_group 数：每条群消息都算，不管路由给不给她
        heart.record_reply(ROOM, "", "有人玩过这个吗", now=T0)
        for i, who in enumerate(("a", "b", "c")):
            heart.seen_group(ROOM, who, "今天好热", now=T0 + 10 + i, name=who)
        self.assertTrue(relation.snubbed(ROOM, T0 + 60))
        self.assertFalse(relation.snubbed(ROOM, T0 + 1900))
        with relation.store.connect() as c:
            self.assertEqual(c.execute("SELECT answered FROM reply_log").fetchone()[0], -1)
        # 有人接话（@她、引用她、提到她，或者她刚回的人接着说）就不算冷落
        for first in (("a", "@大肥鱼 有呀"), (FRIEND, "那倒是")):
            room = f"r{first[0]}@chatroom"
            heart.record_reply(room, FRIEND, "有人吗", now=T0)
            heart.seen_group(room, *first, now=T0 + 5)
            for i, who in enumerate(("b", "c", "d")):
                heart.seen_group(room, who, "嗯", now=T0 + 10 + i)
            self.assertFalse(relation.snubbed(room, T0 + 60))
        plan = {"ambient_factor": 0.8}
        with (
            patch.object(heart, "budget", lambda *a, **k: plan),
            patch.object(relation, "snubbed", lambda chat: True),
            patch.object(inbox, "_roll", lambda: 0.5),
        ):
            self.assertFalse(inbox._ambient_roll(ROOM))  # 0.8 × 0.5 = 0.4 < 0.5
        with (
            patch.object(heart, "budget", lambda *a, **k: plan),
            patch.object(relation, "snubbed", lambda chat: False),
            patch.object(inbox, "_roll", lambda: 0.5),
        ):
            self.assertTrue(inbox._ambient_roll(ROOM))


class AliasAndBackfillTests(IsolatedCase):
    def test_alias_file_is_the_second_source_for_mentions(self):
        social_graph.ALIAS_FILE.parent.mkdir(parents=True, exist_ok=True)
        social_graph.ALIAS_FILE.write_text(json.dumps({"u_rabbit": ["兔兔"]}), encoding="utf-8")
        db = SimpleNamespace(
            get_group_members=lambda chat: [
                {"username": "u_rabbit", "nick_name": "Tuwi"},
                {"username": "wxid_demo_heihuo", "nick_name": "dz"},
            ]
        )
        self.assertEqual(mention.resolve(db, ROOM, "兔兔")["uid"], "u_rabbit")
        self.assertEqual(mention.resolve(db, ROOM, "黑🔥")["uid"], "wxid_demo_heihuo")
        self.assertIn("兔兔", social_graph.people()["u_rabbit"]["names"])

    def test_backfilled_message_keeps_its_original_time(self):
        sent_at = datetime(2026, 10, 30, 3, 15).timestamp()
        memory.record("friend", "user", "你睡了吗", "k-old", sender="friend", when=sent_at)
        with memory.connect() as c:
            stamp = c.execute("SELECT stamp FROM turns").fetchone()[0]
        self.assertEqual(stamp, "2026-10-30T03:15:00")


if __name__ == "__main__":
    sys.exit("用 python -m unittest discover -s tests -t tests 跑")
