"""q5：回话前按这句话字面找梗（不靠向量），命中的以【这句里的梗】注入提示词。"""

import sqlite3
import time
from types import SimpleNamespace

from support import IsolatedCase
import xiaoqi_learning as learning
import xiaoqi_memory as memory
import xiaoqi_replies as replies

ROOM = "room@chatroom"
OTHER = "other@chatroom"


class Model:
    def __init__(self, text):
        self.text, self.calls = text, []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **options):
        self.calls.append(options)
        message = SimpleNamespace(content=self.text, tool_calls=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def add(name, meaning, tip="", aliases="", kind="web", chats=""):
    with learning.connect() as c:
        c.execute(
            "INSERT INTO memes(name,meaning,origin,usage_tip,examples,learned,aliases,kind,chats)"
            " VALUES(?,?,?,?,?,?,?,?,?)",
            (name, meaning, "出处", tip, "", time.time(), aliases, kind, chats),
        )


class MemeMatchTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        add("关处", "关云长是同服玩家名，关处=关畜", "跟着损阵容", "关畜|关云长", "group", ROOM)
        add("V我50", "讨钱玩笑", "反要回去", "v我50")
        add("bee", "同服玩家", "不是蜜蜂", "", "group", ROOM)
        add("几火", "无双1-5阶", "说几火别说几级", "1-5火|五火|3火", "group", ROOM)
        add("硬控", "被吸引住", "", "被硬控")
        add("疯狂星期四", "肯德基周四梗", "")
        add("token", "她的口粮", "哭穷", "口粮", "self")

    def test_hits_alias_and_quote_with_meaning_and_tip(self):
        ctx = learning.meme_context("没，只是「引用 琴酒：“有个玩家叫关云长，关畜”」", ROOM)
        lines = ctx.splitlines()
        self.assertTrue(lines[0].startswith("【这句里的梗】"))
        self.assertEqual(len(lines), 2)  # 同一个梗的几个写法只算一条
        self.assertIn("关云长是同服玩家名", lines[1])
        self.assertIn("接法：跟着损阵容", lines[1])

    def test_no_hit_means_empty(self):
        self.assertEqual(learning.meme_context("今天天气不错，去吃饭吧", ROOM), "")
        self.assertEqual(learning.meme_context("", ROOM), "")

    def test_group_memes_stay_in_their_chat(self):
        self.assertEqual(learning.meme_context("关处是谁", OTHER), "")
        self.assertIn("关处", learning.meme_context("关处是谁", ROOM))
        self.assertIn("V我50", learning.meme_context("v我50", OTHER))  # 网络梗哪里都能用

    def test_ascii_names_need_whole_word_and_ignore_case(self):
        self.assertEqual(learning.meme_context("beef 好吃吗", ROOM), "")
        self.assertIn("同服玩家", learning.meme_context("把BEE干掉", ROOM))
        self.assertIn("无双1-5阶", learning.meme_context("只看1-5火", ROOM))

    def test_at_most_three_group_first(self):
        ctx = learning.meme_context("bee 3火 被硬控了 疯狂星期四 V我50 token", ROOM)
        lines = ctx.splitlines()[1:]
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].startswith("bee") and lines[1].startswith("3火"), lines)

    def test_old_table_gets_new_columns(self):
        path = self.root / "old.sqlite3"
        con = sqlite3.connect(path)
        con.execute(
            "CREATE TABLE memes(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, meaning TEXT NOT NULL,"
            " origin TEXT NOT NULL, usage_tip TEXT NOT NULL, examples TEXT NOT NULL DEFAULT '',"
            " learned REAL NOT NULL, uses INTEGER NOT NULL DEFAULT 0)"
        )
        learning.core.add_meme_columns(con)
        cols = {r[1] for r in con.execute("PRAGMA table_info(memes)")}
        con.close()
        self.assertTrue({"aliases", "kind", "chats"} <= cols)

    def test_reply_prompt_carries_meme_block_only_when_hit(self):
        model = Model("V你个头")
        replies.generate_reply(memory.ROLE, "mention", "小火: @大肥鱼 V我50", model, ROOM, "u")
        systems = [m["content"] for m in model.calls[0]["messages"] if m["role"] == "system"]
        self.assertTrue(any(s.startswith("【这句里的梗】") and "讨钱玩笑" in s for s in systems))
        model = Model("嗯")
        replies.generate_reply(memory.ROLE, "mention", "小火: @大肥鱼 吃了吗", model, ROOM, "u")
        self.assertFalse(any("【这句里的梗】" in m["content"] for m in model.calls[0]["messages"]))
