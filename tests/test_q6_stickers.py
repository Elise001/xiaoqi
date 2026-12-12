"""q6：表情库的本人标记、按情绪挑图、单张冷却、「我的表情」清单、配图闸门（全离线、全临时目录）。"""

import sqlite3
import time
import unittest
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_heart as heart
import xiaoqi_learning as learning
import xiaoqi_style as style
from xiaoqi_learning import core

ROOM = "room@chatroom"
# (名字, 用途, 是否本人, 主情绪, 后缀)
LIBRARY = [
    ("指着笑", "笑死、嘲笑时", 1, "笑死", ".gif"),
    ("熊猫头狂笑", "笑死、嘲笑时", 0, "笑死", ".png"),
    ("要米", "要饭、饿了时", 1, "馋", ".gif"),
    ("找一车肥鱼吃你家白饭", "蹭饭、组团来吃白饭时", 1, "馋", ".png"),
    ("准备睡了", "打哈欠、晚安时", 1, "晚安", ".gif"),
    ("得加钱", "被派活时开玩笑要报酬", 1, "要钱", ".png"),
    ("token太多用不完啦", "说到token、暴富时炫耀", 1, "得意", ".png"),
    ("哭哭", "委屈难过时", 1, "委屈", ".gif"),
    ("猫猫问号", "啥？没懂时", 0, "疑惑", ".png"),
    ("问号", "啊？没听懂时", 1, "疑惑", ".gif"),
]


class Q6Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        style._LAST_STICKER.clear()
        learning.EXPRESSIONS.mkdir(parents=True, exist_ok=True)
        self.ids = {}
        with learning.connect() as c:
            for n, (label, meaning, me, mood, suffix) in enumerate(LIBRARY, start=1):
                p = learning.EXPRESSIONS / f"e{n}{suffix}"
                p.write_bytes(b"x")
                c.execute(
                    "INSERT INTO expressions(id,digest,fingerprint,label,meaning,path,created,uses,"
                    "is_self,mood) VALUES(?,?,?,?,?,?,?,0,?,?)",
                    (n, f"d{n}", "0x0", label, meaning, str(p), 1000.0 + n, me, mood),
                )
                self.ids[label] = n
        self.selfs = {n for n, row in enumerate(LIBRARY, start=1) if row[2]}

    @staticmethod
    def sticker_of(out):
        tail = str(out).rsplit("[[表情:", 1)
        return int(tail[1].rstrip("]")) if len(tail) == 2 else None


class SchemaTests(IsolatedCase):
    def test_old_table_gets_new_columns(self):
        con = sqlite3.connect(core.DB)
        con.execute(
            "CREATE TABLE expressions(id INTEGER PRIMARY KEY, digest TEXT UNIQUE NOT NULL,"
            " fingerprint TEXT NOT NULL, label TEXT NOT NULL, meaning TEXT NOT NULL,"
            " path TEXT NOT NULL, created REAL NOT NULL, uses INTEGER NOT NULL DEFAULT 0)"
        )
        con.execute("INSERT INTO expressions VALUES(1,'d','0x0','无语','无语时','p',0,0)")
        con.commit()
        con.close()
        with learning.connect() as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(expressions)")}
            row = c.execute("SELECT is_self, mood FROM expressions").fetchone()
        self.assertLessEqual({"is_self", "mood"}, cols)
        self.assertEqual(row, (0, ""))


class PickTests(Q6Case):
    def test_self_images_preferred_when_equally_relevant(self):
        picks = [
            learning.choose_expressions("", "", moods="笑死", min_score=5)[0][0] for _ in range(400)
        ]
        mine = picks.count(self.ids["指着笑"])
        self.assertGreater(mine, 400 * 0.7)  # 权重 4:1，期望 80%
        self.assertLess(mine, 400)

    def test_mood_column_and_text_match(self):
        # 「好困」对得上主情绪「犯困/晚安」那组；回复里说到「白饭」对得上「馋」
        self.assertEqual(
            learning.choose_expressions("", "", moods="晚安 睡了", min_score=5)[0][1], "准备睡了"
        )
        got = {
            learning.choose_expressions("今天又来吃白饭", "", min_score=5)[0][1] for _ in range(30)
        }
        self.assertLessEqual(got, {"要米", "找一车肥鱼吃你家白饭"})

    def test_same_image_cools_down_in_this_chat(self):
        learning.note_expression(ROOM, self.ids["指着笑"])
        for _ in range(50):
            pick = learning.choose_expressions("", ROOM, moods="笑死", min_score=5)
            self.assertNotEqual(pick[0][0], self.ids["指着笑"])
        # 冷却过了（把记录挪到 5 小时前）、又不在最近 4 张里：可以再发
        with learning.connect() as c:
            c.execute("UPDATE expression_sends SET ts=?", (time.time() - 5 * 3600,))
            for n in (3, 5, 6, 7):
                c.execute(
                    "INSERT INTO expression_sends(chat,eid,ts) VALUES(?,?,?)",
                    (ROOM, n, time.time() - 5 * 3600 + n),
                )
        seen = {
            learning.choose_expressions("", ROOM, moods="笑死", min_score=5)[0][0]
            for _ in range(80)
        }
        self.assertIn(self.ids["指着笑"], seen)


class MenuTests(Q6Case):
    def test_menu_lists_only_self_images_grouped_and_short(self):
        menu = learning.expressions.my_stickers(ROOM)
        self.assertTrue(menu.startswith("【我的表情】"))
        self.assertIn("[[表情:编号]]", menu)
        self.assertIn("馋：", menu)
        self.assertNotIn("熊猫头", menu)
        self.assertNotIn("猫猫问号", menu)
        self.assertLess(len(menu), 400)

    def test_menu_skips_images_cooling_here(self):
        learning.note_expression(ROOM, self.ids["得加钱"])
        for _ in range(10):
            self.assertNotIn(f"{self.ids['得加钱']}得加钱", learning.expressions.my_stickers(ROOM))

    def test_context_carries_menu_in_chitchat_only(self):
        self.assertIn("【我的表情】", learning.expression_context("哈哈今天又摸鱼", ROOM))
        for q in ("我今天好难过", "你能不能别闹了 说正经的", "这个怎么设置才能开语音"):
            self.assertEqual(learning.expression_context(q, ROOM), "", q)
        # 对方点名要图时照旧给要图的提示
        self.assertIn("带1个[[表情:编号]]", learning.expression_context("发个表情包", ROOM))

    def test_old_sends_do_not_empty_the_menu(self):
        # 一个月里发过的不全拉黑：只避开冷却中和最近 SOFT_RECENT 张，久远的照样列
        with learning.connect() as c:
            for n in range(1, 11):
                c.execute(
                    "INSERT INTO expression_sends(chat,eid,ts) VALUES(?,?,?)",
                    (ROOM, n, time.time() - 5 * 86400 - n),
                )
            for n in range(20):
                c.execute(
                    "INSERT INTO expression_sends(chat,eid,ts) VALUES(?,?,?)",
                    (ROOM, 999, time.time() - 5 * 3600 + n),
                )
        self.assertIn("馋：", learning.expressions.my_stickers(ROOM))

    def test_no_self_marks_no_menu(self):
        with learning.connect() as c:
            c.execute("UPDATE expressions SET is_self=0")
        self.assertEqual(learning.expressions.my_stickers(ROOM), "")


class GateTests(Q6Case):
    def test_budget_probability(self):
        calm = heart.budget("p1", "u", "private", "嗯")
        self.assertGreaterEqual(calm["sticker_prob"], heart.STICKER_BASE)
        self.assertEqual(
            heart.budget("p1", "u", "private", "这个怎么设置才能开语音")["sticker_prob"], 0
        )

    def test_model_sticker_dropped_when_sad_or_serious(self):
        for incoming in ("我今天好难过", "你能不能别闹了"):
            out = style.polish("抱抱\n[[表情:哭哭]]", "mention", ROOM, "u", incoming=incoming)
            self.assertIsNone(self.sticker_of(out), incoming)
        # 被批评照样能甩表情（11-04 主人定）
        out = style.polish(
            "核心在充值那栏\n[[表情:哭哭]]", "mention", ROOM, "u", incoming="你还缺一点核心"
        )
        self.assertIsNotNone(self.sticker_of(out))

    def test_model_sticker_respects_cooldown_unless_asked(self):
        first = style.polish("哈哈\n[[表情:指着笑]]", "mention", ROOM, "u", incoming="你真逗")
        self.assertIsNotNone(self.sticker_of(first))
        again = style.polish("嘿嘿\n[[表情:问号]]", "mention", ROOM, "u", incoming="再逗一个")
        self.assertIsNone(self.sticker_of(again))
        asked = style.polish("给\n[[表情:问号]]", "mention", ROOM, "u", incoming="发个表情包")
        self.assertIsNotNone(self.sticker_of(asked))

    def test_sticker_answers_a_sticker_in_media(self):
        with patch("random.random", return_value=0.0):
            meme = style.polish(
                "饿了就直说",
                "media",
                ROOM,
                "u",
                incoming="图片/视频内容：这是表情包图片＋蓝发女仆装角色抱着空碗，配文“没吃饱”",
            )
            self.assertIn(self.sticker_of(meme), self.selfs)
            # 对方发的就是库里那张：不原样回给他
            for _ in range(20):
                style._LAST_STICKER.clear()
                with learning.connect() as c:
                    c.execute("DELETE FROM expression_sends")
                echo = style.polish(
                    "这车我包了 白饭管够",
                    "media",
                    ROOM,
                    "u",
                    incoming="图片/视频内容：这是表情包＋蓝发女仆装角色，配文“找一车肥鱼吃你家白饭”",
                )
                self.assertNotEqual(self.sticker_of(echo), self.ids["找一车肥鱼吃你家白饭"])
            style._LAST_STICKER.clear()
            shot = style.polish(
                "这阵容能打", "media", ROOM, "u", incoming="图片/视频内容：这是游戏截图，伤害统计"
            )
            self.assertIsNone(self.sticker_of(shot))

    def test_auto_sticker_prefers_self(self):
        hits = []
        for _ in range(60):
            style._LAST_STICKER.clear()
            with learning.connect() as c:
                c.execute("DELETE FROM expression_sends")
            with patch("random.random", return_value=0.0):
                out = style.polish("哈哈哈笑死", "mention", ROOM, "u", incoming="你看这个")
            hits.append(self.sticker_of(out))
        self.assertTrue(all(hits))
        self.assertGreater(sum(h in self.selfs for h in hits), 60 * 0.6)


if __name__ == "__main__":
    unittest.main()
