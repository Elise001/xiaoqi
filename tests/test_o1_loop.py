"""第二轮 o1：协作式等待、登录小窗不换绑定、作品记账、未知标记、任务清理、点歌缓存。"""

from datetime import datetime, timedelta
from pathlib import Path
import time
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_bot as bot
import xiaoqi_generate as generate
import xiaoqi_health as health
import xiaoqi_inbox as inbox
import xiaoqi_memory as memory
import xiaoqi_queue as queue
import xiaoqi_schedule as schedule
import xiaoqi_send as send
import xiaoqi_transport as transport
import xiaoqi_voice_sender as voice_sender
from xiaoqi_autosong_v1 import separator
from xiaoqi_autosong_v1 import song_engine
from xiaoqi_autosong_v1 import xiaoqi_song_hook as song_hook

ROOM = "room@chatroom"


def _bare_bot(**extra):
    b = bot.Bot.__new__(bot.Bot)
    b.pumping, b.next_pump, b.deferred = False, 0.0, []
    b.holding, b.stop_requested = False, False
    b.next_beat = time.monotonic() + 999
    b.groups, b.chats = {ROOM: "测试群"}, {}
    b.wx = b.db = None
    vars(b).update(extra)
    return b


def _turns(chat):
    with memory.connect() as c:
        return [
            r[0]
            for r in c.execute("SELECT body FROM turns WHERE chat=? AND role='assistant'", (chat,))
        ]


class IdleTests(IsolatedCase):
    def test_idle_scans_and_collects_but_never_touches_the_gui(self):
        b = _bare_bot(qc=queue.queue_connection())
        self.addCleanup(b.qc.close)
        seen, blocked = [], []

        def scan(bot_):
            seen.append("scan")
            # 收消息时想截图/发东西（表情截图、老大指令的回复）：界面关着
            try:
                transport.send_wechat_group(None, None, ROOM, "插一句")
            except transport.GuiClosed:
                blocked.append("gui")
            bot_.send_text(ROOM, "收到老大指令")
            bot_.idle(0.01)  # 重入：直接睡，不再套一层收消息

        with (
            patch.object(inbox, "scan", scan),
            patch.object(inbox, "route_bursts", lambda bot_: seen.append("route")),
            patch.object(generate, "collect", lambda bot_: seen.append("collect")),
            patch.object(generate, "dispatch", lambda bot_: seen.append("dispatch")),
            patch.object(bot, "flush_uncaptioned", lambda qc, now: []),
        ):
            b.idle(1.8)
        self.assertEqual(seen[:4], ["scan", "route", "collect", "dispatch"])
        self.assertGreaterEqual(seen.count("scan"), 2)  # 1.8 秒里每秒一轮
        self.assertEqual(set(blocked), {"gui"})
        self.assertEqual(b.deferred[0], (ROOM, "收到老大指令"))
        self.assertFalse(b.pumping)
        self.assertFalse(transport._GUI_CLOSED)

        sent = []
        with patch.object(transport, "send_wechat_group", lambda wx, db, uid, t: sent.append(t)):
            b.flush_deferred()  # 这轮发送做完再发
        self.assertEqual(set(sent), {"收到老大指令"})
        self.assertEqual(b.deferred, [])

    def test_voice_plays_while_waiting_and_always_releases_right_alt(self):
        keys, waits = [], []
        gui = SimpleNamespace(open_chat=lambda name, exact: True)

        def broken_wait(seconds):
            waits.append(seconds)
            if len(waits) == 2:
                raise RuntimeError("等待里出错")

        with (
            patch.object(voice_sender, "load_wav", lambda wav: [[0.0, 0.0]] * 48000 * 10),
            patch.object(voice_sender, "output_device", lambda: 1),
            patch.object(voice_sender, "assert_target", lambda gui, target: target),
            patch.object(voice_sender.time, "sleep", lambda s: None),
            patch.object(voice_sender.sd, "play", lambda *a, **k: None),
            patch.object(voice_sender.sd, "wait", lambda: None),
            patch.object(voice_sender.sd, "stop", lambda: keys.append("stop")),
            patch.object(voice_sender.USER32, "keybd_event", lambda *a: keys.append(a[2])),
        ):
            voice_sender.send(gui, "测试群", "a.wav", wait=waits.append)
            self.assertEqual(waits, [0.7, 10 - voice_sender.PLAY_TAIL])
            waits.clear()
            with self.assertRaises(RuntimeError):
                voice_sender.send(gui, "测试群", "a.wav", wait=broken_wait)
        up = voice_sender.KEYEVENTF_EXTENDEDKEY | voice_sender.KEYEVENTF_KEYUP
        down = voice_sender.KEYEVENTF_EXTENDEDKEY
        self.assertEqual(keys, [down, "stop", up, down, "stop", up])


class LoginWindowTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.windows = [(11, 350, 475, "微信")]  # 登出后只剩竖着的登录小窗
        built = []
        wechatauto = ModuleType("wechatauto")
        wechatauto.WeChat = lambda db, gui: SimpleNamespace(_gui=gui, built=built.append(gui))
        guia = ModuleType("wechatauto.guia")
        guia.WeChatGUI = lambda hwnd: SimpleNamespace(main_hwnd=hwnd)
        self.built = built
        self.check = lambda wx, db: None
        self.enterContext(
            patch.dict("sys.modules", {"wechatauto": wechatauto, "wechatauto.guia": guia})
        )
        self.enterContext(patch.object(transport, "wechat_windows", lambda: self.windows))
        self.enterContext(patch.object(transport, "_attach_db", lambda wx, db: None))
        self.enterContext(patch.object(transport, "_bound_gui", lambda wx, db: self.check(wx, db)))
        self.health = health.connect()
        self.addCleanup(self.health.close)
        self.old = SimpleNamespace(_gui=None)  # 原来那个（已经失效的）绑定
        self.bot = _bare_bot(
            auto_send=True, db=object(), wx=self.old, wx_retry_after=0.0, login_screens=0
        )
        self.bot.health = self.health

    def ready(self):
        self.bot.wx_retry_after = 0.0  # 跳过 30 秒退避
        return self.bot.wechat_ready()

    def test_login_window_is_never_bound_and_recovery_is_reported(self):
        for _ in range(bot.LOGIN_SCREEN_LIMIT):
            self.assertFalse(self.ready())
        self.assertIs(self.bot.wx, self.old)
        self.assertEqual(self.built, [])  # 连 WeChatGUI 都没往小窗上建
        self.assertEqual(
            self.health.execute("SELECT component,send_state FROM recovery_incidents").fetchall(),
            [(health.LOGIN, "open")],
        )
        # 主窗口回来了，但回读库对不上账号：照样不换
        self.windows = [(11, 350, 475, "微信"), (22, 1200, 800, "微信")]

        def wrong_account(wx, db):
            raise transport.SendNotDelivered("GUI 回读数据库没有绑定已验证账号")

        self.check = wrong_account
        self.assertFalse(self.ready())
        self.assertIs(self.bot.wx, self.old)
        # 账号也对上：换绑宽的那个，记成恢复，给老大的报告说的是登出
        self.check = lambda wx, db: None
        self.assertTrue(self.ready())
        self.assertEqual(self.bot.wx._gui.main_hwnd, 22)
        self.assertEqual(self.bot.login_screens, 0)
        reports = []
        self.assertTrue(health.deliver_one(self.health, reports.append))
        self.assertIn("退出了登录", reports[0])

    def test_wide_chat_window_loses_to_the_main_window(self):
        self.windows = [(33, 1600, 900, "测试群"), (22, 1200, 800, "微信")]
        self.assertTrue(self.ready())
        self.assertEqual(self.bot.wx._gui.main_hwnd, 22)


class WorkLedgerTests(IsolatedCase):
    def test_song_and_status_are_recorded_as_her_own_turns(self):
        import soundfile as sf

        # 点歌：唱完回读到语音，记一条 [我唱了…]
        part = self.root / "clips" / "x" / "001.wav"  # 发完整个片段目录会被删
        part.parent.mkdir(parents=True)
        sf.write(str(part), [0.0] * 16000 * 3, 16000)
        future = song_hook.concurrent.futures.Future()
        future.set_result({"wav": str(part), "title": "奇妙的约会", "artist": "洪钟"})
        job = dict(
            id="j1",
            chat=ROOM,
            request={"title": "奇妙的约会"},
            created=time.time(),
            status="queued",
            parts=None,
            next=0,
        )
        song_hook._JOBS.append((job, future))
        rows = [{"sort_seq": 5, "sender_username": "me", "type": "文本"}]
        db = SimpleNamespace(
            get_messages=lambda chat, limit=10: rows,
            get_self_info=lambda: {"username": "me"},
        )

        def deliver(target, wav, wait=None):
            rows.append({"sort_seq": 6, "sender_username": "me", "type": "语音"})

        import xiaoqi_wechat_db as wechat_db
        import xiaoqi_voice as voice

        with (
            patch.object(song_hook, "settings", lambda: {"project": str(self.root)}),
            patch.object(song_hook, "segments", lambda result: [str(part)]),
            patch.object(wechat_db, "current", lambda: db),
            patch.object(voice, "deliver", deliver),
        ):
            song_hook.dispatch_one(lambda uid: True, lambda uid: "测试群", lambda uid, t: None)
        self.assertEqual(job["status"], "sent")

        # 状态卡
        b = SimpleNamespace(qc=queue.queue_connection(), now=datetime.now().astimezone())
        self.addCleanup(b.qc.close)
        send.after_delivery(b, ROOM, "status", 7, "【大肥鱼出列】在岗", "owner")
        self.assertEqual(
            _turns(ROOM), ["[我唱了《奇妙的约会》（洪钟版）副歌，约3秒语音]", send.STATUS_NOTE]
        )


class TagTests(IsolatedCase):
    def test_unknown_tags_are_stripped_right_before_sending(self):
        sent = []
        b = SimpleNamespace(wx=None, db=None)
        with patch.object(
            transport, "send_wechat_group", lambda wx, db, uid, t, **k: sent.append(t)
        ):
            for part in ("行[[无语:2]]", "[[表情:abc]]", "[[@小火]] 看[[查一下[梗]是啥]]这个"):
                send._send_part(b, ROOM, part, "", False, [], transport.Batch())
        self.assertEqual(sent, ["行", "@小火 看这个"])


class BatchTests(IsolatedCase):
    def test_second_bubble_reuses_name_me_and_previous_receipt(self):
        calls = {"resolve": 0, "me": 0, "window": 0}
        rows = []

        class DB:
            def get_self_info(self):
                calls["me"] += 1
                return {"username": "me"}

            def get_messages(self, chat, limit=50):
                if limit == 30:
                    calls["window"] += 1
                return list(rows)

        def typed(gui, uia, name, text, what):
            rows.append(
                {
                    "sort_seq": 10 + len(rows),
                    "local_id": len(rows),
                    "content": text,
                    "sender_username": "me",
                }
            )

        def resolve(db, chat):
            calls["resolve"] += 1
            return "测试群"

        batch = transport.Batch()
        with (
            patch.object(transport, "send_allowed", lambda uid: True),
            patch.object(transport, "resolve_group_name", resolve),
            patch.object(transport, "_bound_gui", lambda wx, db: object()),
            patch.object(transport, "_open_input", lambda gui, name, what: (None, None)),
            patch.object(transport, "_uia_send_text", typed),
            patch.object(transport, "RELEASE_AFTER", 0),
        ):
            for text in ("哈哈", "哈哈"):  # 连着两条一样的也各认各的
                transport.send_wechat_group(None, DB(), ROOM, text, batch=batch)
        self.assertEqual(calls, {"resolve": 1, "me": 1, "window": 1})
        self.assertEqual(batch.watermark(None, ROOM), ({(11, 1)}, 11))


class RetentionTests(IsolatedCase):
    def test_finished_jobs_older_than_30_days_are_pruned(self):
        qc = queue.queue_connection()
        self.addCleanup(qc.close)
        now = datetime.now().astimezone()
        old = now - timedelta(days=31)
        for i, status in enumerate(queue.FINISHED + ("ready",)):
            queue.queue_add(qc, ROOM, f"old{i}", "mention", "x", old)
            qc.execute("UPDATE jobs SET status=? WHERE event_key=?", (status, f"old{i}"))
        queue.queue_add(qc, ROOM, "new", "mention", "x", now)
        qc.execute("UPDATE jobs SET status='sent' WHERE event_key='new'")
        self.assertEqual(queue.prune_jobs(qc, now), len(queue.FINISHED))
        left = qc.execute("SELECT event_key FROM jobs ORDER BY id").fetchall()
        self.assertEqual(left, [(f"old{len(queue.FINISHED)}",), ("new",)])


class SongDiskTests(IsolatedCase):
    def test_source_is_stored_as_flac_and_cache_is_trimmed_oldest_first(self):
        import soundfile as sf

        src = self.root / "src.wav"
        sf.write(str(src), [[0.1, -0.1]] * 4800, 48000, subtype="PCM_16")
        sid = song_engine.add(src, "晴天", "周杰伦")
        row = next(r for r in song_engine.rows() if r["id"] == sid)
        stored = song_engine.HERE / row["source"]
        self.assertEqual(stored.suffix, ".flac")
        self.assertEqual(
            sf.read(str(stored), dtype="int16")[0].tolist(),
            sf.read(str(src), dtype="int16")[0].tolist(),
        )  # 无损
        self.assertAlmostEqual(song_engine.validate(stored), 0.1, places=3)

        cache = self.root / "vocals"
        cache.mkdir()
        files = []
        for i, song in enumerate(("a", "b", "c")):
            p = cache / f"{song}_{separator.TAG}_10_55_lead.wav"
            p.write_bytes(b"x" * 100)
            stamp = time.time() - 1000 + i
            separator.os.utime(p, (stamp, stamp))
            files.append(p)
        stale = cache / "a_oldtag_10_55_lead.wav"
        stale.write_bytes(b"x")
        (cache / "deadbeef.flac").write_bytes(b"x")
        with patch.object(separator, "CACHE_BYTES", 150):
            separator._prune_cache(cache, "a")
        # 别的模型指纹立刻删；超量从最久没用的删（这首自己的 a 不删）；入库音源不动
        self.assertEqual(
            sorted(p.name for p in cache.iterdir()),
            sorted([files[0].name, files[2].name, "deadbeef.flac"]),
        )
        self.assertFalse(Path(stale).exists())


class ProactiveFreshnessTests(IsolatedCase):
    def test_delayed_proactive_private_is_not_expired_like_a_reply(self):
        qc = queue.queue_connection()
        self.addCleanup(qc.close)
        now = datetime.now().astimezone()
        asked = now - timedelta(minutes=5)  # 排队时随机延后了 5 分钟
        for key, payload in (("p", send.PROACTIVE_PREFIX + "素材"), ("r", "在吗")):
            queue.queue_job(qc, "friend", key, "private", payload, asked, answer="好久不见")
        b = SimpleNamespace(qc=qc, now=now, started_wall=time.time() - 3600)
        with (
            patch.object(send, "_gate", lambda *a: None),
            patch.object(send, "select_voice", lambda *a: False),
            patch.object(send, "_send_text", lambda *a: ("sent", "ok")),
            patch.object(send, "after_delivery", lambda *a: None),
        ):
            b.name_of = lambda uid: "Alice"
            send.send_next(b)
            send.send_next(b)
        rows = dict(qc.execute("SELECT event_key,status FROM jobs").fetchall())
        self.assertEqual(rows, {"p": "sent", "r": "expired"})


class BackgroundDecideTests(IsolatedCase):
    def test_model_decides_in_background_and_queues_by_itself(self):
        import threading

        import xiaoqi_browse as browse
        import xiaoqi_proactive as proactive

        qc = queue.queue_connection()
        self.addCleanup(qc.close)
        now = datetime.now().astimezone()
        qc.execute(
            "INSERT INTO group_activity(chat,seen) VALUES (?,?)",
            (ROOM, (now - timedelta(hours=3)).isoformat()),
        )
        go, asked = threading.Event(), []

        def decide(client, scene, lines, note, bounds):
            asked.append(scene)
            go.wait(5)  # 模型慢慢想，主线程不等
            return True, 30, "想聊"

        b = SimpleNamespace(now=now, qc=qc, groups={ROOM: "测试群"}, db=None, client=object())
        with (
            patch.object(proactive, "gate", lambda *a, **k: (True, "想说")),
            patch.object(proactive, "decide", decide),
            patch.object(proactive, "recent_lines", lambda chat: []),
            patch.object(proactive, "delay", lambda conf, kind: 0),
            patch.object(transport, "resolve_group_name", lambda db, uid: "测试群"),
            patch.object(browse, "recent_takes", lambda chat, n: []),
            patch.object(browse, "mark_used", lambda chat, takes: None),
        ):
            schedule.group_topics(b, proactive.settings())
            self.assertEqual(qc.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)
            schedule.group_topics(b, proactive.settings())  # 上一个还没问完：不再开新的
            go.set()
            with schedule._DECIDING:  # 等后台问完、排好队
                pass
        self.assertEqual(len(asked), 1)
        self.assertEqual(
            qc.execute("SELECT kind,status FROM jobs").fetchall(), [("topic", "queued")]
        )
