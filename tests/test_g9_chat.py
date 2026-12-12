"""今日聊天异常（2026-10-30）：代理、生成重试、检索清洗与空结果、时间感、队列库写锁。"""

import datetime as dt
import os
import sqlite3
import sys
import urllib.request
from datetime import datetime, timedelta
from unittest.mock import patch

from support import FakeModel, IsolatedCase

import xiaoqi_common as common
import xiaoqi_generate as generate
import xiaoqi_launcher as launcher
import xiaoqi_memory as memory
import xiaoqi_queue as queue
import xiaoqi_replies as replies
import xiaoqi_tools as tools
import xiaoqi_websearch as websearch

TODAY = dt.date.today().isoformat()

# logs/search_trace.jsonl 08:55:20 那次 DeepSeek 返回的头几条（摘要按页面补全）
OIL_RESULTS = {
    "results": [
        {
            "title": "油价调整通知（今晚24时）",
            "url": "https://www.example-news.cn/oil/1",
            "snippet": "国家发展改革委：自今日24时起，国内汽油、柴油价格每吨分别提高 120 元和 115 元。",
            "date": TODAY,
        },
        {
            "title": "今晚24时，油价将迎来新一轮调整",
            "url": "https://www.example-news.cn/oil/2",
            "snippet": "92号汽油每升上调约0.09元，加满一箱多花4.5元左右。",
            "date": TODAY,
        },
        {
            "title": "油价，大涨",
            "url": "https://www.example-news.cn/oil/3",
            "snippet": "国际油价连续第三个交易日上涨，布伦特原油站上每桶 80 美元。",
            "date": TODAY,
        },
    ]
}


class ProxyBypassTests(IsolatedCase):
    def test_domestic_hosts_bypass_proxy_and_keep_existing_no_proxy(self):
        base = {
            "HTTP_PROXY": "http://127.0.0.1:7890",
            "HTTPS_PROXY": "http://127.0.0.1:7890",
            "no_proxy": "corp.example",
        }
        env = launcher.runtime_environment(base)
        self.assertNotIn("no_proxy", env)
        hosts = env["NO_PROXY"].split(",")
        self.assertEqual(hosts[0], "corp.example")
        self.assertIn("deepseek.com", hosts)
        self.assertIn("aliyuncs.com", hosts)

        import httpx2
        from openai import OpenAI

        with patch.dict(os.environ, env, clear=True):
            client = OpenAI(api_key="fixture", base_url="https://api.deepseek.com")._client
            direct = client._transport
            for url in (
                "https://api.deepseek.com/chat/completions",
                "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
            ):
                self.assertIs(client._transport_for_url(httpx2.URL(url)), direct, url)
            google = client._transport_for_url(httpx2.URL("https://news.google.com/rss"))
            self.assertIsNot(google, direct)
            # websearch / 媒体等用的 urllib 也按同一个 NO_PROXY 走
            self.assertTrue(urllib.request.proxy_bypass_environment("api.deepseek.com"))
            self.assertTrue(urllib.request.proxy_bypass_environment("music.163.com"))
            self.assertFalse(urllib.request.proxy_bypass_environment("zh.wikipedia.org"))


class AIRetryTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 10, 30, 8, 58, 20).astimezone()
        self.started = (self.now - timedelta(hours=1)).timestamp()

    def update(self, attempt, received_ago, kind="mention", max_age_hours=24):
        received = (self.now - timedelta(seconds=received_ago)).isoformat()
        return generate.ai_retry_update(
            attempt, 4, kind, received, self.now, self.started, max_age_hours, "Connection error."
        )

    def test_backoff_grows_and_attempt_count_is_kept(self):
        waits = []
        for attempt in (1, 2, 3):
            status, next_try, detail = self.update(attempt, 5)
            self.assertEqual(status, "queued", detail)
            waits.append((datetime.fromisoformat(next_try) - self.now).total_seconds())
        self.assertEqual(waits, [10, 30, 60])
        status, next_try, detail = self.update(4, 5)
        self.assertEqual((status, next_try), ("failed", ""))
        self.assertIn("Connection error.", detail)

    def test_retry_that_would_land_after_freshness_window_expires_instead(self):
        # 直接回复 180 秒就过时：收到 150 秒了还要再等 30 秒，就不重试了
        status, next_try, detail = self.update(2, 150)
        self.assertEqual((status, next_try), ("expired", ""))
        self.assertIn("过时", detail)
        # 主动话题不受 180 秒限制，但受 max_queue_age
        self.assertEqual(self.update(3, 600, kind="topic")[0], "queued")
        self.assertEqual(self.update(3, 600, kind="topic", max_age_hours=0.1)[0], "expired")


class OilPriceSearchTests(IsolatedCase):
    def ds(self, payload=OIL_RESULTS):
        calls = []

        def post(path, body, timeout=websearch._SEARCH_TIMEOUT):
            calls.append((path, body, timeout))
            return payload

        self.stack.enter_context(patch.object(websearch, "_ds_post", post))
        return calls

    def test_filler_is_stripped_and_good_results_are_kept(self):
        self.assertEqual(websearch.normalize_query("来点最新油价"), "油价")
        self.assertEqual(websearch.normalize_query("大肥鱼，给我来个最新的金价"), "金价")
        self.assertTrue(websearch.time_sensitive("来点最新油价"))
        calls = self.ds()
        found = websearch.live_search("来点最新油价")
        self.assertEqual(found["kind"], "live")
        self.assertEqual(found["query"], "油价")
        self.assertIn("油价调整通知（今晚24时）", found["text"])
        self.assertEqual(calls[0][1]["query"], "油价")
        self.assertLessEqual(calls[0][2], websearch._SEARCH_TIMEOUT)

    def test_empty_results_are_not_cached(self):
        calls = self.ds({"results": []})
        self.assertEqual(websearch.live_search("来点最新油价")["kind"], "empty")
        first = len(calls)
        self.assertEqual(websearch.live_search("大肥鱼，来点最新油价")["kind"], "empty")
        self.assertGreater(len(calls), first)

    def test_failing_search_does_not_hold_the_reply(self):
        def down(*a, **k):
            raise TimeoutError("timed out")

        self.stack.enter_context(patch.object(websearch, "_ds_post", down))
        found = websearch.live_search("来点最新油价")
        self.assertEqual((found["kind"], found["text"]), ("empty", ""))
        self.assertEqual(
            [s["status"] for s in found["trace"] if s["step"] == "provider"], ["error"]
        )

    def test_trace_log_is_trimmed_keeping_newest_lines(self):
        self.stack.enter_context(patch.object(websearch, "TRACE_MAX_BYTES", 2000))
        for i in range(60):
            websearch._log_trace(f"q{i}", [])
        lines = websearch.TRACE_LOG.read_text(encoding="utf-8").splitlines()
        self.assertLess(websearch.TRACE_LOG.stat().st_size, 2200)
        self.assertIn('"raw": "q59"', lines[-1])
        self.assertTrue(all(line.startswith('{"ts"') for line in lines))

    def test_reply_says_search_already_ran_when_nothing_found(self):
        self.ds({"results": []})
        model = FakeModel()
        replies.generate_reply(memory.ROLE, "private", "来点最新油价", model, "alice", "alice")
        system = "\n".join(
            m["content"] for m in model.calls[-1]["messages"] if m["role"] == "system"
        )
        self.assertIn("已经搜过了，没搜到", system)
        self.assertIn("「油价」", system)
        self.assertIn("等我瞄一眼", system)  # 别答应回头再查：写在静态规矩里

    def test_reply_gets_results_when_found(self):
        self.ds()
        model = FakeModel()
        replies.generate_reply(memory.ROLE, "private", "来点最新油价", model, "alice", "alice")
        system = "\n".join(
            m["content"] for m in model.calls[-1]["messages"] if m["role"] == "system"
        )
        self.assertIn("【刚查到的，可以直接用】", system)
        self.assertIn("油价调整通知（今晚24时）", system)


class SearchIntentTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.calls = []
        self.stack.enter_context(
            patch.object(websearch, "_ds_post", lambda *a, **k: self.calls.append(a) or OIL_RESULTS)
        )

    def detect(self, text):
        return replies._detect_and_search_query(text, chat="room@chatroom")

    def test_only_the_senders_own_question_triggers_search(self):
        for text in (
            "其实al没有淘汰，他们32号要打淘汰赛的",
            "你的数据库有些污染了，我得去查一下\n【对方在群里精准@了你本人】",
            '五豆郭嘉吗，恐怖如斯\n「引用 猫头嘤：“<?xml version="1.0"?>\n<msg><appmsg>2026 世界赛 战报</appmsg></msg>”」',
        ):
            self.assertIsNone(self.detect(text)["kind"], text)
        self.assertEqual(self.calls, [])
        self.assertEqual(self.detect("小火: @大肥鱼 来点最新油价")["kind"], "live")
        weather = self.detect("帮我查一下西安明天天气")  # 假数据里只有油价，搜了但对不上
        self.assertEqual((weather["kind"], weather["query"]), ("empty", "西安明天天气"))

    def test_unknown_term_familiarity_question_triggers_search(self):
        result = self.detect("海克斯大乱斗 你了解吗")
        self.assertTrue(self.calls)
        self.assertIn(result["kind"], ("live", "empty"))

    def test_auto_search_is_rate_limited_per_chat(self):
        limit = tools.config()["max_auto_searches_per_chat_per_hour"]
        for _ in range(limit):
            self.assertEqual(self.detect("来点最新油价")["kind"], "live")
        limited = self.detect("来点最新油价")
        self.assertEqual(limited["kind"], "limited")
        self.assertIn("查不了", replies._search_note(limited))
        # 「搜索 xx」命令另算
        self.assertTrue(tools.take_search_quota("room@chatroom"))


class TimeSenseTests(IsolatedCase):
    def test_old_session_is_marked_and_scene_says_part_of_day(self):
        room, tu, owner = "room@chatroom", "tu", "owner"
        for stamp, sender, body in (
            ("2026-10-30T00:57:18", tu, "@大肥鱼 阳台的日语单词都有啥 区别是啥"),
            ("2026-10-30T08:00:35", owner, "大肥鱼呢"),
        ):
            memory.record(room, "user", body, "recv:" + stamp, sender=sender)
            with memory.connect() as c:
                c.execute("UPDATE turns SET stamp=? WHERE event_key=?", (stamp, "recv:" + stamp))
        fixed = datetime(2026, 10, 30, 8, 46, 21).astimezone()
        with patch.object(common, "now_local", lambda: fixed):
            prompt = memory.answer_prompt(room, "大肥鱼", sender=owner)
        self.assertIn("星期五 上午 08:46（北京时间，大家在上班上课", prompt)
        self.assertIn("（以下是昨晚 00:57 的聊天，距现在约 8 小时）", prompt)
        self.assertIn("（隔了约 7 小时，以下是今天上午 08:00 起的聊天）", prompt)
        self.assertLess(prompt.index("昨晚 00:57"), prompt.index("阳台的日语单词"))

    def test_continuous_chat_has_no_markers(self):
        now = datetime(2026, 10, 30, 21, 0)
        block = memory.recent_chat_block(
            [
                (now - timedelta(minutes=9), "[20:51] 琴酒：在吗"),
                (now - timedelta(minutes=2), "[20:58] 我：在"),
            ],
            now,
        )
        self.assertEqual(block, "【最近聊天】\n[20:51] 琴酒：在吗\n[20:58] 我：在")


class QueueLockTests(IsolatedCase):
    def test_ignored_insert_does_not_keep_the_queue_write_lock(self):
        main = queue.queue_connection()
        self.addCleanup(main.close)
        now = datetime.now().astimezone()
        self.assertTrue(queue.queue_add(main, "owner", "daily-news:x", "news", "最新", now))
        # 主循环每 2 秒都会再试一次同一个 key：插不进去，以前就开着写事务不提交
        self.assertFalse(queue.queue_add(main, "owner", "daily-news:x", "news", "最新", now))
        self.assertFalse(main.in_transaction)
        media_thread = sqlite3.connect(queue.QUEUE_DB, timeout=0.2)
        self.addCleanup(media_thread.close)
        media_thread.execute("INSERT INTO media_vision(md5,description,seen) VALUES('m','d','s')")
        media_thread.commit()


if __name__ == "__main__":
    sys.exit("用 python -m unittest discover -s tests -t tests 跑")
