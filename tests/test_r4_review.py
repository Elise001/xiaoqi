"""11-02~11-04 线上复盘：召唤口令、翻聊天记录、比分补主语、掉线记进【今天的你】。"""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_engagement as engagement
import xiaoqi_history as history
import xiaoqi_memory as memory
import xiaoqi_replies as replies
import xiaoqi_searchplan as searchplan
import xiaoqi_websearch as websearch
from xiaoqi_common import BJ
from xiaoqi_heart import body

ROOM = "10000000001@chatroom"


class SummonTests(IsolatedCase):
    def test_owner_summons_call_her(self):
        # 11-02 22:09 琴酒喊了三遍"鱼来""token来"她没应
        tracker = engagement.EngagementTracker()
        for text in ("鱼来", "token来 token来", "鱼来，鱼来", "TOKEN来"):
            route = engagement.classify(tracker, ROOM, "u", text, my_wxid="me")[0]
            self.assertEqual(route, "mention", text)
        route = engagement.classify(tracker, ROOM, "u2", "金鱼来了也没用", my_wxid="me")[0]
        self.assertNotEqual(route, "mention")


class HistoryTests(IsolatedCase):
    ASK = "@大肥鱼 鱼，从天堂飞飞猪发的密令e8z3x2d2K开始到现在，收集下群聊天发过的所有密令"

    def test_collects_from_the_named_message_on(self):
        lines = [
            ("a", "前面的闲聊"),
            ("b", "e8z3x2d2K"),
            ("c", "m7X2m2h5G"),
            ("d", "我也要 X7W5K2L3R"),
        ]
        for n, (who, said) in enumerate(lines):
            memory.record(ROOM, "user", said, event_key=f"k{n}", sender=who)
        self.assertTrue(history.wanted(self.ASK))
        out = history.excerpt(ROOM, self.ASK, name_of=lambda wxid: wxid)
        for code in ("e8z3x2d2K", "m7X2m2h5G", "X7W5K2L3R"):
            self.assertIn(code, out)
        self.assertNotIn("前面的闲聊", out)

    def test_truncated_history_labels_gap_and_retains_anchor(self):
        for i in range(7):
            memory.record(ROOM, "user", f"编号{i} ABC123", event_key=f"k{i}", sender="u")
        with patch.object(history, "MAX_LINES", 3):
            out = history.excerpt(ROOM, "从 ABC123 开始", name_of=str)
        self.assertIn("中间有省略", out)
        for i in (0, 5, 6):
            self.assertIn(f"编号{i}", out)
        self.assertNotIn("编号4", out)

    def test_ordinary_lines_are_not_lookups(self):
        for text in ("今天群里好热闹", "找一下感觉", "你收集表情包吗"):
            self.assertFalse(history.wanted(text), text)


class _Planner:
    """假模型：记下问了什么，按给定的 JSON 回。"""

    def __init__(self, answer):
        self.answer, self.asked = answer, []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kw):
        self.asked.append(kw["messages"][-1]["content"])
        message = SimpleNamespace(content=json.dumps(self.answer, ensure_ascii=False))
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


PAYLOAD = (
    "【最近聊天】\n小火：明天打绿龙\n小火：donk杀穿超威\n"
    f"{memory.NOW_HEAD}琴酒说：\n你自己去上上网，搜一下明天到底是谁打谁"
)


class SearchPlanTests(IsolatedCase):
    """11-04 22:54 "搜一下明天到底是谁打谁"被清洗成「明天 打谁」，没搜着。"""

    def test_planner_sees_the_chat_and_the_date(self):
        planner = _Planner({"queries": ["2026英雄联盟全球总决赛 11月5日 四分之一决赛 对阵"]})
        now = datetime(2026, 11, 4, 22, 54, tzinfo=BJ)
        got = searchplan.plan(planner, PAYLOAD, "搜一下明天到底是谁打谁", now=now)
        self.assertEqual(got, ["2026英雄联盟全球总决赛 11月5日 四分之一决赛 对阵"])
        self.assertIn("2026-11-04 22:54", planner.asked[0])
        self.assertIn("donk杀穿超威", planner.asked[0])

    def test_planned_queries_are_searched_as_written(self):
        planner = _Planner({"queries": ["2026英雄联盟全球总决赛 11月5日 四分之一决赛 对阵"]})
        sent = []
        hits = [
            ("2026 LoL Worlds Quarterfinals: Gen.G vs Anyone's Legend", "https://a.example/q", "Nov 5"),
            ("2026英雄联盟全球总决赛四分之一决赛：TES对阵IG", "https://b.example/q", "IG 53%"),
        ]

        def fake_search(query, want=8, timeout=8):
            sent.append(query)
            return hits

        with patch.object(websearch, "ds_search", fake_search):
            out = replies._detect_and_search_query(PAYLOAD, client=planner)
        self.assertEqual(sent, ["2026英雄联盟全球总决赛 11月5日 四分之一决赛 对阵"])
        self.assertEqual(out["kind"], "live")
        self.assertIn("Gen.G vs Anyone's Legend", out["text"])  # 英文结果不再被打分扔掉

    def test_planner_can_say_no_search(self):
        planner = _Planner({"queries": []})
        payload = f"{memory.NOW_HEAD}琴酒说：\n群里都有谁"
        with patch.object(websearch, "ds_search", lambda *a, **k: self.fail("不该搜")):
            self.assertIsNone(replies._detect_and_search_query(payload, client=planner)["kind"])

    def test_planner_searches_an_unfamiliar_named_term(self):
        planner = _Planner({"queries": ["海克斯大乱斗 英雄联盟 玩法"]})
        got = searchplan.plan(planner, "海克斯大乱斗 你了解吗", "海克斯大乱斗 你了解吗")
        self.assertEqual(got, ["海克斯大乱斗 英雄联盟 玩法"])


class OfflineTests(IsolatedCase):
    def test_offline_shows_up_in_today(self):
        now = datetime(2026, 11, 4, 12, 0).timestamp()
        body.note_offline(now - 3600)
        s = body.stats(now)
        self.assertEqual(s["offline"], 1)
        self.assertIn("掉线过1次", body.describe(s))
        self.assertIn("11:00", body.describe(s))
