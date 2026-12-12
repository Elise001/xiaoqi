"""摸鱼冲浪（直读热榜、记看法、按聊天去重）和主动开口（群冒泡、私聊主动找人）。"""

import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_browse as browse
import xiaoqi_privacy as privacy
import xiaoqi_proactive as proactive
import xiaoqi_tieba as tieba

TZ = timezone(timedelta(hours=8))


class JsonModel:
    """假模型：每次调用按顺序吐出一段 JSON。"""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **options):
        self.calls.append(options)
        content = json.dumps(self.replies.pop(0), ensure_ascii=False)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def row(title, rank=1, brief=""):
    return {"title": title, "rank": rank, "heat": "1", "brief": brief, "url": ""}


class HotListTests(IsolatedCase):
    def test_parsers_skip_ads_and_pinned_rows(self):
        weibo = browse.parse_weibo(
            {"data": {"realtime": [{"word": "广告位", "is_ad": 1}, {"word": "西甲致歉", "num": 9}]}}
        )
        self.assertEqual([r["title"] for r in weibo], ["西甲致歉"])
        page = (
            "<!--s-data:"
            + json.dumps(
                {
                    "data": {
                        "cards": [
                            {
                                "content": [
                                    {"word": "置顶通稿", "isTop": True},
                                    {
                                        "word": "河南景区水上女飞人",
                                        "hotScore": "5",
                                        "desc": "帅出圈",
                                    },
                                ]
                            }
                        ]
                    }
                },
                ensure_ascii=False,
            )
            + "-->"
        )
        self.assertEqual(
            [(r["title"], r["brief"]) for r in browse.parse_baidu(page)],
            [("河南景区水上女飞人", "帅出圈")],
        )
        tb = browse.parse_tieba(
            {
                "data": {
                    "bang_topic": {
                        "topic_list": [
                            {
                                "topic_name": "表情包大赛32强",
                                "topic_desc": "收官之战",
                                "discuss_num": 3,
                            }
                        ]
                    }
                }
            }
        )
        self.assertEqual(tb[0]["brief"], "收官之战")

    def test_same_title_is_one_row_across_rounds_and_platforms(self):
        self.assertEqual(browse.store("weibo", [row("TES 晋级 S16！", 5)]), 1)
        self.assertEqual(browse.store("tieba", [row("TES晋级S16", 2)]), 0)
        with browse.connect() as c:
            rows = c.execute("SELECT platform,rank FROM hot").fetchall()
        self.assertEqual(rows, [("weibo", 2)])

    def test_politics_and_disasters_never_reach_the_model(self):
        browse.store("baidu", [row("中共中央举行新闻发布会"), row("重庆悬崖火锅", 2)])
        self.assertEqual([r[2] for r in browse._candidates(6)], ["重庆悬崖火锅"])


class TakeTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        browse.store("bilibili", [row("重庆悬崖火锅", 1), row("影之刃零真实评价", 2)])
        model = JsonModel(
            {"picks": [{"n": 1, "take": "这火锅吃的是胆量吧"}, {"n": 9, "take": "x"}]}
        )
        self.assertEqual(browse.pick(model), 1)
        self.assertIn("影之刃零真实评价", model.calls[0]["messages"][1]["content"])
        # 挑热榜只带一小段口吻，不带整份人设
        self.assertLess(len(model.calls[0]["messages"][0]["content"]), 700)

    def test_takes_are_per_chat_and_not_repeated(self):
        takes = browse.recent_takes("a@chatroom", 2)
        self.assertEqual([t["take"] for t in takes], ["这火锅吃的是胆量吧"])
        self.assertIn("重庆悬崖火锅", browse.format_takes(takes))
        browse.mark_used("a@chatroom", takes)
        self.assertEqual(browse.recent_takes("a@chatroom", 2), [])
        self.assertEqual(browse.tally(), {"提示": 1, "用上": 1})
        self.assertEqual(len(browse.recent_takes("b@chatroom", 2)), 1)
        # 看过的条目不会再送去挑
        self.assertEqual(browse._candidates(6), [])

    def test_note_said_marks_only_what_was_mentioned(self):
        self.assertEqual(browse.note_said("b@chatroom", "今天吃啥"), 0)
        self.assertEqual(browse.note_said("b@chatroom", "那个重庆悬崖火锅我是不敢去"), 1)
        self.assertEqual(browse.hint("b@chatroom"), "")

    def test_off_the_list_items_are_not_fresh(self):
        with browse.connect() as c:
            c.execute("UPDATE hot SET last_seen=?", (time.time() - 7 * 3600,))
            c.commit()
        self.assertEqual(browse.recent_takes("a@chatroom", 2), [])

    def test_surf_runs_in_background_only_when_groups_talk_and_not_twice(self):
        import xiaoqi_memory as memory

        done = []
        with patch.object(browse, "surf_once", lambda client, conf: done.append(1) or ({}, 0)):
            # 刚存过条目（setUp 里），还没到间隔
            self.assertFalse(browse.maybe_tick())
            with browse.connect() as c:
                c.execute("UPDATE hot SET last_seen=0")
                c.commit()
            browse._NEXT_SURF = 0
            # 群里一小时没人说话：不刷，十分钟后再看
            self.assertFalse(browse.maybe_tick())
            self.assertGreater(browse._NEXT_SURF - time.time(), 500)
            with memory.connect() as c:
                c.execute(
                    "INSERT INTO turns(chat,role,body,stamp,sender) VALUES(?,?,?,?,?)",
                    (
                        "a@chatroom",
                        "user",
                        "在吗",
                        datetime.now().isoformat(timespec="seconds"),
                        "u",
                    ),
                )
            browse._NEXT_SURF = 0
            self.assertTrue(browse.maybe_tick())
            self.assertFalse(browse.maybe_tick())
            with browse._SURFING:  # 等后台那轮跑完
                pass
        self.assertEqual(done, [1])

    def test_all_platforms_down_retries_soon_and_skips_the_model(self):
        import urllib.error

        def down(platform, limit):
            raise urllib.error.URLError("getaddrinfo failed")

        model = JsonModel()
        with patch.object(browse, "fetch", down):
            counts, takes = browse.surf_once(model)
            self.assertEqual((takes, model.calls), (0, []))
            self.assertEqual(counts["weibo"], "URLError(getaddrinfo failed)")
            browse._SURFING.acquire()
            browse._surf_in_background(model, browse.settings())
        # 不等满 30 分钟间隔，5 分钟后再试
        self.assertLessEqual(browse._NEXT_SURF - time.time(), 300)


class GroupGateTests(IsolatedCase):
    conf = dict(proactive.DEFAULT, group_chance=1.0)

    def test_silence_threshold_is_random_per_episode_and_stable_within_it(self):
        seen = datetime(2026, 10, 27, 9, 0, tzinfo=TZ)
        a = proactive.silence_need("a@chatroom", seen.isoformat(), 40, 120)
        self.assertEqual(a, proactive.silence_need("a@chatroom", seen.isoformat(), 40, 120))
        self.assertNotEqual(a, proactive.silence_need("b@chatroom", seen.isoformat(), 40, 120))
        later = (seen + timedelta(minutes=3)).isoformat()
        self.assertNotEqual(a, proactive.silence_need("a@chatroom", later, 40, 120))
        self.assertTrue(40 <= a <= 120)

    def test_gate_checks_night_silence_cap_and_snooze(self):
        seen = datetime(2026, 10, 27, 17, 0, tzinfo=TZ)
        ok, why = proactive.gate(
            "a@chatroom", seen.replace(hour=3), seen - timedelta(days=1), conf=self.conf
        )
        self.assertFalse(ok)
        now = seen + timedelta(minutes=30)
        self.assertFalse(proactive.gate("a@chatroom", now, seen, conf=self.conf)[0])
        now = seen + timedelta(hours=3)
        self.assertFalse(proactive.gate("a@chatroom", now, seen, day_count=3, conf=self.conf)[0])
        self.assertTrue(proactive.gate("a@chatroom", now, seen, conf=self.conf)[0])
        proactive.snooze("a@chatroom", now, 60)
        ok, why = proactive.gate("a@chatroom", now, seen, conf=self.conf)
        self.assertFalse(ok)
        self.assertIn("再看", why)

    def test_failed_roll_waits_before_trying_again(self):
        seen = datetime(2026, 10, 27, 17, 0, tzinfo=TZ)
        now = seen + timedelta(hours=3)
        conf = dict(self.conf, group_chance=0.0)
        self.assertIn("念头", proactive.gate("a@chatroom", now, seen, conf=conf)[1])
        self.assertIn("再看", proactive.gate("a@chatroom", now, seen, conf=self.conf)[1])


class PrivateGateTests(IsolatedCase):
    def test_private_gate_hours_silence_and_upper_bound(self):
        conf = dict(proactive.DEFAULT, private_silence_min_hours=3, private_silence_max_hours=4)
        last = datetime(2026, 10, 27, 0, 0, tzinfo=timezone.utc)  # 北京 08:00

        def at(hours):
            return proactive.private_gate(
                "u", (last + timedelta(hours=hours)).astimezone(TZ), last, conf
            )

        self.assertIn("不主动", at(15)[1])  # 北京 23 点
        self.assertFalse(at(2)[0])
        self.assertTrue(at(7)[0])
        self.assertIn("贸然", at(80)[1])

    def test_decide_reads_model_and_clamps_interval(self):
        model = JsonModel({"speak": False, "next_minutes": 5000, "why": "他在忙"})
        self.assertEqual(
            proactive.decide(model, "", ["[10-27 10:00] 琴酒：忙完了"], "", (60, 720)),
            (False, 720, "他在忙"),
        )
        self.assertIn("忙完了", model.calls[0]["messages"][1]["content"])
        self.assertIn("【现在】", model.calls[0]["messages"][1]["content"])
        broken = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=lambda **k: 1 / 0))
        )
        self.assertTrue(proactive.decide(broken, "", [], "", (60, 720))[0])

    def test_private_payload_keeps_marker_and_context(self):
        now = datetime(2026, 10, 27, 15, 0, tzinfo=TZ)
        text = proactive.private_payload(
            now, now - timedelta(hours=5), ["[10-27 10:00] 琴酒：晚点聊"], "看法"
        )
        self.assertTrue(text.startswith("[情感系统主动问候]"))
        self.assertIn("5 小时前", text)
        self.assertIn("晚点聊", text)


class OwnerOptInTests(IsolatedCase):
    def add(self, uid, hours_ago=5, last_proactive=""):
        seen = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat(
            timespec="seconds"
        )
        with privacy.db() as c:
            c.execute(
                "INSERT INTO profiles(uid,label,first_seen,last_seen,scope,last_proactive)"
                " VALUES(?,?,?,?,?,?)",
                (uid, uid, seen, seen, "private", last_proactive),
            )

    def test_owner_is_opted_in_once_others_are_not(self):
        self.add("owner")
        self.add("friend")
        found = privacy.proactive_candidates({"owner", "friend"})
        self.assertEqual([uid for uid, _seen in found], ["owner"])
        with privacy.db() as c:
            c.execute(
                "UPDATE profiles SET proactive_opt_in=0 WHERE uid='owner'"
            )  # 他说了「不要主动找我」
        self.assertEqual(privacy.proactive_candidates({"owner"}), [])

    def test_unanswered_ping_is_not_followed_up(self):
        pinged = (datetime.now(timezone.utc) - timedelta(hours=26)).isoformat(timespec="seconds")
        self.add("owner", hours_ago=30, last_proactive=pinged)
        self.assertEqual(privacy.proactive_candidates({"owner"}), [])


class TiebaGateTests(IsolatedCase):
    def test_browser_reads_are_off_unless_enabled(self):
        self.assertFalse(tieba.enabled())
        with self.assertRaises(tieba.TiebaError):
            tieba.read("123")
        self.assertEqual(browse.study_tick(), 0)
