"""运行生命周期：重启后的任务收拾、心跳与在线时间、停机期间消息补记、守护重启策略、看门狗。"""

from datetime import datetime, timedelta
import time
import unittest
from unittest.mock import patch

from support import IsolatedCase
import xiaoqi_bot as bot
import xiaoqi_guardian as guardian
import xiaoqi_health as health
import xiaoqi_memory as memory
import xiaoqi_proactive as proactive
import xiaoqi_queue as queue
import xiaoqi_settings as settings


def _iso(ts):
    return datetime.fromtimestamp(ts).astimezone().isoformat()


class RecoverOnStartTests(IsolatedCase):
    def test_keeps_scheduled_and_fresh_jobs_drops_stale(self):
        now = time.time()
        c = queue.queue_connection()
        jobs = {
            "later": ("private", now - 600, now + 300, "queued"),  # 主动私聊排在以后发
            "fresh": ("mention", now - 30, 0, "ready"),
            "stale": ("mention", now - 900, 0, "queued"),
            "half": ("private", now - 20, 0, "generating"),
            "old_topic": ("topic", now - 3600, now - 1800, "queued"),
            "reminder": ("reminder", now - 3600, 0, "queued"),
            "mid_send": ("mention", now - 30, 0, "sending"),
        }
        for key, (kind, received, next_try, status) in jobs.items():
            c.execute(
                "INSERT INTO jobs(chat,event_key,kind,payload,received,status,next_try) VALUES (?,?,?,?,?,?,?)",
                ("c", key, kind, "x", _iso(received), status, _iso(next_try) if next_try else ""),
            )
        self.assertEqual(queue.recover_on_start(c, now - 180, now), 2)
        status = dict(c.execute("SELECT event_key,status FROM jobs"))
        self.assertEqual(
            status,
            {
                "later": "queued",
                "fresh": "ready",
                "stale": "skipped",
                "half": "queued",
                "old_topic": "skipped",
                "reminder": "queued",
                "mid_send": "uncertain",
            },
        )
        c.close()


class HeartbeatTests(IsolatedCase):
    def test_short_gap_keeps_online_time_long_gap_resets_it(self):
        con = health.connect()
        self.assertEqual(health.start_run(con, 1000.0), (None, 1000.0))
        health.beat(con, 4000.0)
        self.assertEqual(health.start_run(con, 4100.0), (4000.0, 1000.0))
        health.beat(con, 5000.0)
        self.assertEqual(health.start_run(con, 5000.0 + health.OUTAGE_SECONDS + 1)[1], 5601.0)
        con.close()

    def test_snooze_survives_restart(self):
        now = datetime.now().astimezone()
        proactive.snooze("g@chatroom", now, 60)
        with (
            patch.object(proactive, "_SNOOZE", {}),
            patch.object(proactive, "_SNOOZE_LOADED", False),
        ):
            self.assertIn("再看", proactive._snoozed("g@chatroom", now + timedelta(minutes=30)))
            self.assertEqual(proactive._snoozed("g@chatroom", now + timedelta(minutes=61)), "")


class FakeDB:
    def __init__(self, messages, sessions=()):
        self.messages = messages
        self.sessions = list(sessions)

    def get_messages(self, uid, limit=20):
        rows = sorted(self.messages.get(uid, []), key=lambda m: -m["sort_seq"])
        return rows[:limit]

    def get_sessions(self, limit=100):
        return self.sessions


def _bot(db, started):
    b = bot.Bot.__new__(bot.Bot)
    b.db, b.qc = db, queue.queue_connection()
    b.s = dict(settings.DEFAULT, private_allowed_ids=[])
    b.my_wxid = "fixture_bot"
    b.started_wall = started
    b.now = datetime.now().astimezone()
    b.groups, b.chats, b.cursors = {"g@chatroom": "群"}, {"friend": "Alice"}, {}
    b.sleeping, b.wx = False, None
    b.last_message, b.last_message_wall = time.monotonic(), time.time()
    return b


class CatchUpTests(IsolatedCase):
    def test_downtime_messages_to_her_go_to_memory_fresh_ones_wait_for_scan(self):
        now = time.time()

        def msg(seq, ago, text, sender="wxid_a", at=()):
            return {
                "sort_seq": seq,
                "create_time": now - ago,
                "content": text,
                "sender_username": sender,
                "type": 1,
                "local_type": 1,
                "at_list": list(at),
                "local_id": seq,
            }

        db = FakeDB(
            {
                "g@chatroom": [
                    msg(9, 9000, "三小时前的", at=["fixture_bot"]),
                    msg(10, 1200, "大家好"),
                    msg(11, 900, "鱼你在吗", at=["fixture_bot"]),
                    msg(12, 30, "刚说的", at=["fixture_bot"]),
                ],
                "friend": [msg(5, 600, "在吗", sender="friend")],
                "new@chatroom": [msg(3, 600, "没跟过的群", at=["fixture_bot"])],
            }
        )
        b = _bot(db, now - 180)
        b.qc.execute("INSERT INTO cursors(chat,seq) VALUES ('g@chatroom',8),('friend',4)")
        with (
            patch.object(settings, "send_allowed", lambda uid: True),
            patch.object(settings, "private_allowed", lambda s, uid: True),
        ):
            for uid in ("g@chatroom", "friend", "new@chatroom"):
                b.chats.setdefault(uid, uid)
                b._discover(uid, uid)
        self.assertEqual(b.cursors, {"g@chatroom": 11, "friend": 5, "new@chatroom": 3})
        with memory.connect() as c:
            bodies = [r[0] for r in c.execute("SELECT body FROM turns ORDER BY id")]
        self.assertEqual(bodies, ["鱼你在吗", "在吗"])
        b.qc.close()


class GuardianTests(IsolatedCase):
    def run_guardian(self, codes):
        sleeps = []
        with (
            patch.object(guardian, "LOG", self.root / "guardian.log"),
            patch.object(guardian, "run_bot", side_effect=[(c, []) for c in codes]) as run,
            patch.object(guardian.time, "sleep", sleeps.append),
        ):
            result = guardian.main()
        return result, run.call_count, sleeps

    def test_many_crashes_back_off_but_never_give_up(self):
        result, runs, sleeps = self.run_guardian([-1] * 8 + [0])
        self.assertEqual((result, runs), (0, 9))
        self.assertEqual(sleeps[-1], guardian.MAX_DELAY)

    def test_already_running_waits_without_counting_as_crash(self):
        result, runs, sleeps = self.run_guardian([75, 75, 1, 0])
        self.assertEqual((result, runs), (0, 4))
        self.assertEqual(sleeps, [60, 60, 15])

    def test_stop_file_means_no_start(self):
        with patch.object(guardian, "STOP", self.root / "STOP"):
            guardian.STOP.write_text("1")
            result, runs, _ = self.run_guardian([])
        self.assertEqual((result, runs), (0, 0))


class WatchdogTests(IsolatedCase):
    def test_reconnects_when_sessions_show_messages_never_read(self):
        b = _bot(FakeDB({}, [{"username": "g@chatroom", "last_time": int(time.time())}]), 0)
        b.cursors = {"g@chatroom": 1}
        b.last_message -= bot.WATCHDOG_SECONDS + 1
        b.last_message_wall -= bot.WATCHDOG_SECONDS + 1
        with patch.object(bot.Bot, "_reopen_db") as reopen:
            b.watchdog()
            reopen.assert_called_once()
            b.watchdog()  # 刚查过，不再查
            reopen.assert_called_once()
        b.qc.close()

    def test_quiet_but_healthy_does_nothing(self):
        b = _bot(FakeDB({}, [{"username": "g@chatroom", "last_time": 1}]), 0)
        b.cursors = {"g@chatroom": 1}
        b.last_message -= bot.WATCHDOG_SECONDS + 1
        with patch.object(bot.Bot, "_reopen_db") as reopen:
            b.watchdog()
        reopen.assert_not_called()
        b.qc.close()


if __name__ == "__main__":
    unittest.main()
