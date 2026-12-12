"""长问题的检索门槛、聊天工具 web_search 的额度和去重、学习库 WAL、贴吧读帖超时杀进程树。"""

import sqlite3
import subprocess
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_learning as learning
import xiaoqi_tieba as tieba
import xiaoqi_tools as tools
import xiaoqi_websearch as websearch
from xiaoqi_learning import tools as chat_tools

# logs/search_trace.jsonl 里空闲学习的那个长话题：命中 9 个词的结果按旧算法 0.59 被丢
LONG = "模拟经营手游里体力 抽卡券和囤资源的设计逻辑 为什么玩家愿意长期囤资源"
GOOD = (
    "为啥手游里总感觉攒资源跟上班似的，不肝就啥也干不了？ - 问答详情",
    "2026-10-12 手游里的体力和抽卡券都是设计好的，玩家囤资源是怕错过活动",
)
CHATTY = "告诉你个秘密，其实al没有淘汰，他们32号要打淘汰赛"
OFF_TOPIC = (
    "不设淘汰赛，U15世界杯总冠军为何只看小组头名？ - 今日头条",
    "2026-10-20 U15世界杯没有淘汰赛，小组头名直接夺冠",
)
OIL = {
    "results": [
        {
            "title": "油价调整通知（今晚24时）",
            "url": "https://www.example-news.cn/oil/1",
            "snippet": "国家发展改革委：自今日24时起，国内汽油、柴油价格每吨分别提高 120 元。",
        }
    ]
}


class LongQueryTests(IsolatedCase):
    def score(self, query, item, scale=None):
        with patch.object(websearch, "LONG_QUERY_SCALE", scale or websearch.LONG_QUERY_SCALE):
            return websearch.relevance(websearch.normalize_query(query), *item)[0]

    def test_long_question_keeps_result_hitting_many_words(self):
        self.assertLess(self.score(LONG, GOOD, scale=99), websearch.KEEP_SCORE)  # 旧算法
        self.assertGreaterEqual(self.score(LONG, GOOD), websearch.KEEP_SCORE)

    def test_long_chatter_still_drops_off_topic_result(self):
        self.assertLess(self.score(CHATTY, OFF_TOPIC), websearch.KEEP_SCORE)

    def test_short_query_is_unchanged(self):
        item = ("油价调整通知（今晚24时）", "国内汽油、柴油价格每吨分别提高 120 元")
        self.assertEqual(self.score("油价", item), self.score("油价", item, scale=99))
        weather = self.score("西安明天天气", item)
        self.assertEqual(weather, self.score("西安明天天气", item, scale=99))
        self.assertLess(weather, websearch.KEEP_SCORE)


class ToolSearchTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.stack.enter_context(
            patch.object(websearch, "_ds_post", lambda *a, **k: self.calls.append(a) or OIL)
        )

    def test_question_already_searched_this_turn_is_not_searched_again(self):
        websearch.live_search("来点最新油价")  # 本轮的自动搜索
        before = len(self.calls)
        result = chat_tools._web_search("油价", "room@chatroom", 1)
        self.assertIn("油价调整通知", result)
        self.assertEqual(len(self.calls), before)

    def test_empty_auto_search_tells_model_not_to_retry(self):
        self.stack.enter_context(
            patch.object(websearch, "_ds_post", lambda *a, **k: {"results": []})
        )
        websearch.live_search("西安明天天气")
        self.assertIn("没搜到", chat_tools._web_search("西安 天气", "room@chatroom", 1))

    def test_tool_search_shares_the_auto_search_quota(self):
        limit = tools.config()["max_auto_searches_per_chat_per_hour"]
        for _ in range(limit):
            self.assertTrue(tools.take_search_quota("room@chatroom", auto=True))
        result = chat_tools._web_search("金价", "room@chatroom", 1)
        self.assertIn("次数已满", result)
        self.assertEqual(self.calls, [])

    def test_one_reply_searches_at_most_twice(self):
        result = chat_tools._web_search("金价", "room@chatroom", 3)
        self.assertIn("别再搜", result)
        self.assertEqual(self.calls, [])


class LearningDbTests(IsolatedCase):
    def test_learning_db_uses_wal(self):
        with learning.connect() as c:
            c.execute("SELECT count(*) FROM activity").fetchone()
        with sqlite3.connect(learning.DB) as raw:
            self.assertEqual(raw.execute("PRAGMA journal_mode").fetchone()[0], "wal")


class TiebaTimeoutTests(IsolatedCase):
    def test_edge_timeout_kills_the_whole_tree(self):
        killed = []

        def hung(cmd, timeout, **kwargs):
            killed.append(cmd[0])
            raise subprocess.TimeoutExpired(cmd, timeout)

        with (
            patch.dict("os.environ", {"XIAOQI_TIEBA_STUDY": "on"}),
            patch.object(tieba.os.path, "isdir", lambda p: True),
            patch.object(tieba, "_edge", lambda: "msedge.exe"),
            patch.object(tieba, "run_tree", hung),
        ):
            with self.assertRaisesRegex(tieba.TiebaError, "超时"):
                tieba._dump("https://tieba.baidu.com/p/1")
        self.assertEqual(killed, ["msedge.exe"])


if __name__ == "__main__":
    import unittest

    unittest.main()
