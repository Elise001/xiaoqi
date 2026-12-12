"""Offline integration tests. WeChat, model calls and all persistent data are isolated."""

from concurrent.futures import Future
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import sys
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

from support import FakeModel, IsolatedCase
import xiaoqi_bot as bot
import xiaoqi_browse as browse
import xiaoqi_common as common
import xiaoqi_identity as identity
import xiaoqi_heart as heart
import xiaoqi_inbox as inbox
import xiaoqi_launcher as launcher
import xiaoqi_memory as memory
import xiaoqi_privacy as privacy
import xiaoqi_messages as messages
import xiaoqi_queue as queue
import xiaoqi_replies as replies
import xiaoqi_schedule as schedule
import xiaoqi_send as send
import xiaoqi_health as health
import xiaoqi_guardian as guardian
import xiaoqi_settings as settings
import xiaoqi_tools as tools
import xiaoqi_transport as transport
import xiaoqi_asr as asr
import xiaoqi_voice_sender as voice_sender
from xiaoqi_autosong_v1 import song_engine, xiaoqi_song_hook as song_hook
from xiaoqi_singing.xiaoqi_songstudio import song_core


class IdentityAndMemoryTests(IsolatedCase):
    def test_identity_tracks_renaming_and_literal_nickname_characters(self):
        for nickname in ("小鲸鱼", "蓝鲸", "鲸鱼+[测试]", "Blue Whale"):
            identity.bind({"nick_name": nickname})
            self.assertTrue(identity.mentioned("@" + nickname + "\u2005你是谁"))
            self.assertFalse(identity.mentioned("@" + nickname + "的朋友 你好"))
            self.assertEqual(
                identity.strip_address("@" + nickname + "\u2005记忆 查看"), "记忆 查看"
            )
            self.assertTrue(messages.is_news_command("@" + nickname + "\u2005今日新闻"))
            model = FakeModel()
            for kind in ("private", "mention", "ambient", "media", "link"):
                replies.generate_reply(
                    memory.ROLE,
                    kind,
                    "你是谁",
                    model,
                    "friend" if kind == "private" else "room@chatroom",
                    "friend",
                )
            self.assertEqual(len(model.calls), 5)
            for call in model.calls:
                system = "\n".join(m["content"] for m in call["messages"] if m["role"] == "system")
                self.assertIn(json.dumps(nickname, ensure_ascii=False), system)
                self.assertNotIn("小柒", system)
                self.assertNotIn("{nickname}", system)

    def test_memory_is_per_conversation_and_events_are_deduplicated(self):
        memory.record("a", "user", "喜欢蓝色", "event-a")
        memory.record("a", "user", "喜欢蓝色", "event-a")
        memory.record("b", "user", "喜欢红色", "event-b")
        with memory.connect() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 2)
        context = memory.answer_prompt("a", "喜欢什么颜色")
        self.assertIn("喜欢蓝色", context)
        self.assertNotIn("喜欢红色", context)
        self.assertEqual(memory._newest(context), "喜欢什么颜色")

    def test_current_message_survives_nested_context_wrappers(self):
        original = (
            "同一个微信会话的最近文字上下文：旧事\n当前最新文字，请优先回答此处的问题：今天吃什么"
        )
        wrapped = memory.answer_prompt("a", original)
        self.assertEqual(memory._newest(wrapped), "今天吃什么")

    def test_memory_transactions_commit_and_close(self):
        with memory.connect() as con:
            con.execute("INSERT INTO turns(chat,role,body,stamp) VALUES('a','user','hello','now')")
        with self.assertRaises(sqlite3.ProgrammingError):
            con.execute("SELECT 1")
        with memory.connect() as second:
            self.assertEqual(second.execute("SELECT COUNT(*) FROM turns").fetchone()[0], 1)

    def test_memory_command_bypasses_model_and_uses_current_name(self):
        reply = replies.generate_reply(
            memory.ROLE, "private", "@小鲸鱼\u2005记住：以后回答简短一点", None, "friend", "friend"
        )
        self.assertIn("记住", reply)
        self.assertIn("简短一点", memory.memory_command("friend", "小鲸鱼记忆 查看"))

    def test_emotion_commands_use_the_current_account_name(self):
        result = privacy.user_command("friend", "friend", "@小鲸鱼\u2005不要主动找我")
        self.assertIn("主动", result)
        import xiaoqi_owner as owner

        self.assertIn("情感 状态", owner.emotion_command("帮助"))


class QueueAndGuardTests(IsolatedCase):
    def test_recovery_report_is_sent_once_after_recovery(self):
        con = health.connect()
        try:
            sent = []
            health.failed(con, PermissionError("locked"))
            health.failed(con, PermissionError("locked"))
            self.assertFalse(health.deliver_one(con, sent.append))  # 还没恢复不报
            health.recovered(con)
            self.assertTrue(health.deliver_one(con, sent.append))
            self.assertFalse(health.deliver_one(con, sent.append))
            self.assertEqual(len(sent), 1)
            self.assertIn("失败次数：2", sent[0])
        finally:
            con.close()

    def test_guardian_normal_exit_does_not_restart(self):
        with (
            patch.object(guardian, "LOG", self.root / "guardian.log"),
            patch.object(guardian, "run_bot", return_value=(0, [])) as run,
        ):
            self.assertEqual(guardian.main(), 0)
            self.assertEqual(run.call_count, 1)
            self.assertIn("--send", run.call_args.args[0])

    def test_guardian_restarts_an_abnormal_exit(self):
        with (
            patch.object(guardian, "LOG", self.root / "guardian.log"),
            patch.object(guardian, "run_bot", side_effect=[(1, ["x"]), (0, [])]) as run,
            patch.object(guardian.time, "sleep") as sleep,
        ):
            self.assertEqual(guardian.main(), 0)
            self.assertEqual(run.call_count, 2)
            sleep.assert_called_once_with(15)

    def test_queue_preserves_speaker_and_exact_image_snapshot(self):
        con = queue.queue_connection()
        try:
            now = datetime.now().astimezone()
            self.assertTrue(
                queue.queue_add(
                    con, "room", "evt", "mention", "这是什么", now, "alice", "蓝色的杯子"
                )
            )
            self.assertFalse(
                queue.queue_add(con, "room", "evt", "mention", "重复", now, "bob", "红色的杯子")
            )
            self.assertEqual(
                con.execute("SELECT speaker,vision_snapshot FROM jobs").fetchone(),
                ("alice", "蓝色的杯子"),
            )
        finally:
            con.close()

    def test_freshness_rejects_old_messages_and_accepts_current_message(self):
        now = time.time()

        self.assertIsNone(queue.incoming_reason({"create_time": now}, now - 1, now))
        self.assertIsNotNone(queue.incoming_reason({"create_time": now - 300}, now - 1, now))
        self.assertIsNotNone(queue.job_reason("mention", now - 300, now - 400, now))

    def test_quiet_hours_cover_midnight_and_equal_endpoints_disable_them(self):
        for hour, expected in ((22, False), (23, True), (0, True), (7, True), (8, False)):
            self.assertEqual(common.in_quiet_hour(hour, 23, 8), expected)
        self.assertFalse(common.in_quiet_hour(12, 0, 0))
        self.assertTrue(common.in_quiet_hour(12, 10, 14))

        # 测试分钟级作息（01:30 到 08:40）
        from datetime import datetime

        self.assertFalse(common.in_quiet_hour(datetime(2026, 10, 29, 1, 29), "01:30", "08:40"))
        self.assertTrue(common.in_quiet_hour(datetime(2026, 10, 29, 1, 30), "01:30", "08:40"))
        self.assertTrue(common.in_quiet_hour(datetime(2026, 10, 29, 5, 0), "01:30", "08:40"))
        self.assertTrue(common.in_quiet_hour(datetime(2026, 10, 29, 8, 39), "01:30", "08:40"))
        self.assertFalse(common.in_quiet_hour(datetime(2026, 10, 29, 8, 40), "01:30", "08:40"))
        self.assertFalse(common.in_quiet_hour(datetime(2026, 10, 29, 8, 41), "01:30", "08:40"))

    def test_group_news_window_uses_beijing_time(self):
        from datetime import timezone

        for hour, minute, expected in (
            (0, 39, False),
            (0, 40, True),
            (2, 29, True),
            (2, 30, False),
        ):
            now = datetime(2026, 11, 10, hour, minute, tzinfo=timezone.utc)
            self.assertEqual(common.in_morning_news_window(now), expected)

    def test_rebinding_wechat_database_updates_media_reads(self):
        import xiaoqi_wechat_db as wechat_db

        def db(local_id):
            return SimpleNamespace(
                get_messages=lambda chat, limit: [
                    {"type": "图片", "local_id": local_id, "sort_seq": 1, "create_time": 2}
                ]
            )

        wechat_db.bind(db(1))
        self.assertEqual(tools.latest_media_ref("room")[0]["local_id"], 1)
        wechat_db.bind(db(2))
        self.assertEqual(tools.latest_media_ref("room")[0]["local_id"], 2)

    def test_permission_lists_are_reloaded(self):
        self.allow(["friend"])
        self.assertTrue(settings.send_allowed("friend"))
        self.assertFalse(settings.send_allowed("other"))
        self.allow([])
        self.assertFalse(settings.send_allowed("friend"))

    def test_reminder_handoff_recovers_after_queue_commit(self):
        qc = queue.queue_connection()
        self.addCleanup(qc.close)
        with tools.connect() as con:
            con.execute(
                "INSERT INTO reminders(chat,due,note) VALUES(?,?,?)",
                ("friend", (datetime.now() - timedelta(minutes=1)).isoformat(), "喝水"),
            )
        b = SimpleNamespace(
            qc=qc, chats={"friend": "朋友"}, timers={}, now=datetime.now().astimezone()
        )

        def interrupted(*args, **kwargs):
            queue.queue_job(*args, **kwargs)
            raise OSError("入队后中断")

        with patch.object(schedule, "queue_job", interrupted):
            schedule.reminders(b)
        with tools.connect() as con:
            self.assertEqual(con.execute("SELECT status FROM reminders").fetchone()[0], "pending")
        b.timers.clear()
        schedule.reminders(b)
        with tools.connect() as con:
            self.assertEqual(con.execute("SELECT status FROM reminders").fetchone()[0], "claimed")
        self.assertEqual(
            qc.execute("SELECT answer,status FROM jobs").fetchall(), [("提醒你：喝水", "ready")]
        )

    def test_owner_news_uses_beijing_window_on_tokyo_host(self):
        from datetime import timezone

        qc = queue.queue_connection()
        self.addCleanup(qc.close)
        b = SimpleNamespace(qc=qc, groups={}, chats={"owner": "主人"}, done_today=set(), s={})
        with patch.object(settings, "private_allowed", return_value=True):
            for hour, expected in [(8, 0), (9, 1), (10, 1)]:
                b.now = datetime(2026, 11, 19, hour, 40, tzinfo=timezone(timedelta(hours=9)))
                schedule.morning_news(b)
                self.assertEqual(qc.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], expected)
        self.assertTrue(common.in_quiet_hour(b.now.replace(hour=9, minute=0), "01:30", "08:40"))

    def test_launcher_keeps_environment_overrides(self):
        private = self.root / "private"
        private.mkdir(exist_ok=True)
        (private / "secrets.json").write_text(
            json.dumps({"DEEPSEEK_API_KEY": "local-fixture"}), encoding="utf-8"
        )
        with patch.object(launcher, "ROOT", self.root):
            self.assertEqual(
                launcher.runtime_environment({"DEEPSEEK_API_KEY": "process-fixture"})[
                    "DEEPSEEK_API_KEY"
                ],
                "process-fixture",
            )
            self.assertEqual(launcher.runtime_environment({})["DEEPSEEK_API_KEY"], "local-fixture")


class DeliveryReceiptTests(IsolatedCase):
    def test_attachment_outcomes_follow_only_confirmed_parts(self):
        import xiaoqi_media_gen as media_gen

        qc = queue.queue_connection()
        self.addCleanup(qc.close)
        now = datetime.now().astimezone()
        bot = SimpleNamespace(
            qc=qc,
            now=now,
            started_wall=now.timestamp() - 60,
            wx=None,
            db=None,
            idle=lambda _: None,
            name_of=lambda _: "朋友",
            wechat_ready=lambda: None,
        )
        path = str(self.root / "picture.png")
        media_gen._record(
            "friend", "friend", "model", "画鱼", "鱼", "", "", status="SUCCEEDED", local_path=path
        )
        for caption, exc, expected in (
            ("", transport.SendNotDelivered("未发送"), "ready"),
            ("", RuntimeError("回执未知"), "uncertain"),
            ("画好了", transport.SendNotDelivered("未发送"), "partial"),
            ("画好了", RuntimeError("回执未知"), "uncertain"),
            ("画好了", None, "sent"),
        ):
            with self.subTest(caption=caption, exc=exc):
                qc.execute("DELETE FROM jobs")
                reply = f"{caption}[[image:{path}]]"
                queue.queue_job(qc, "friend", "event", "private", "画图", now, answer=reply)
                with (
                    patch.object(send, "_gate", return_value=None),
                    patch.object(send, "select_voice", return_value=True),
                    patch.object(send, "budget", return_value=(100, 1, False)),
                    patch.object(send.rhythm, "plan", return_value={"delay": 0, "skip": False}),
                    patch.object(transport, "send_wechat_private"),
                    patch.object(transport, "send_wechat_image", side_effect=exc),
                    patch.object(send, "record_media") as record_media,
                    patch.object(send, "after_delivery") as record_text,
                ):
                    send.send_next(bot)
                self.assertEqual(qc.execute("SELECT status FROM jobs").fetchone()[0], expected)
                self.assertEqual(record_media.call_count, int(exc is None))
                self.assertEqual(record_text.call_count, int(bool(caption)))
                if caption:
                    self.assertEqual(record_text.call_args.args[4], caption)

        for kind, chat in (("file", "friend"), ("image", "other")):
            qc.execute("DELETE FROM jobs")
            queue.queue_job(qc, chat, "key", "private", "图", now, answer=f"[[{kind}:{path}]]")
            send.send_next(bot)
            self.assertEqual(qc.execute("SELECT status FROM jobs").fetchone()[0], "held")

    def test_reminder_is_literal_text_at_transport(self):
        qc = queue.queue_connection()
        self.addCleanup(qc.close)
        now = datetime.now().astimezone()
        bot = SimpleNamespace(
            qc=qc, now=now, started_wall=now.timestamp() - 60, wx=None, db=None, name_of=str
        )
        text = "提醒你：文档里写 [[拍一拍]] 和 [[表情:1]]"
        queue.queue_job(qc, "friend", "event", "reminder", text, now, answer=text)
        with (
            patch.object(send, "_gate", return_value=None),
            patch.object(transport, "send_wechat_private") as send_message,
            patch.object(send, "after_delivery"),
        ):
            send.send_next(bot)
        send_message.assert_called_once_with(None, None, "friend", text)


class VoiceInboxTests(IsolatedCase):
    def test_slow_voice_preserves_cursor_and_other_chat_runs(self):
        from unittest.mock import Mock

        fresh = time.time()

        def row(seq, kind, sender):
            return dict(
                sort_seq=seq,
                local_id=seq,
                create_time=fresh,
                type=kind,
                sender_username=sender,
                sender_nickname=sender,
                content="午饭",
            )

        rows = {"a": [row(1, "语音", "a"), row(2, "文本", "a")], "b": [row(3, "文本", "b")]}
        future = Future()
        qc = queue.queue_connection()
        self.addCleanup(qc.close)
        b = SimpleNamespace(
            qc=qc,
            db=SimpleNamespace(
                get_new_messages=lambda uid, since_seq, limit: [
                    m for m in rows[uid] if m["sort_seq"] > since_seq
                ]
            ),
            now=datetime.now().astimezone(),
            my_wxid="me",
            stop_requested=False,
            sleeping=False,
            paused=False,
            groups={},
            chats={"a": "A", "b": "B"},
            name_of=str,
            s={**settings.DEFAULT, "private_allowed_ids": ["*"]},
            debouncer=Mock(),
            cursors={"a": 0, "b": 0},
            started_wall=fresh - 10,
            inbox_retry_after={},
            inbox_failures={},
            pending_voice={},
            voice_pool=Mock(),
        )
        b.set_cursor = b.cursors.__setitem__
        b.voice_pool.submit.return_value = future
        self.allow(["a", "b"])
        with (
            patch.object(inbox.voice_input, "voice_enabled", return_value=True),
            patch.object(inbox.voice_input, "voice_bytes", return_value=b"fixture"),
        ):
            inbox.scan(b)
            self.assertEqual(b.cursors, {"a": 0, "b": 3})
            future.set_result("语音第一句")
            inbox.scan(b)
            inbox.scan(b)
        self.assertEqual(b.cursors, {"a": 2, "b": 3})
        self.assertEqual(
            [call.kwargs["content"] for call in b.debouncer.add.call_args_list],
            ["午饭", "[对方的微信语音转写] 语音第一句", "午饭"],
        )
        b.voice_pool.submit.assert_called_once()


class SongHookTests(IsolatedCase):
    """点歌：曲库在临时目录里，取音源和制作进程都是桩。"""

    def setUp(self):
        super().setUp()
        song_engine.write(
            song_engine.CONFIG, {"project": str(self.root), "controller_python": sys.executable}
        )
        with song_engine.connect() as db:
            db.execute(
                "INSERT INTO songs VALUES(?,?,?,?,?,?,?,?)",
                ("s1", "晴天", "周杰伦", "vocals/s1.wav", "s1", "可点歌", "converted/s1.wav", ""),
            )

    def test_parser_reads_natural_requests_and_caps_to_a_clip(self):
        # 只唱副歌片段：即使说了“完整版”也按片段处理
        self.assertEqual(
            song_engine.parse_request(
                identity.strip_address("@小鲸鱼\u2005点歌 晴天 - 周杰伦 完整版")
            ),
            {"title": "晴天", "artist": "周杰伦"},
        )
        for text, title in (
            ("wxid_demo_xiaohuo:\n@小鲸鱼\u2005点歌 必杀技", "必杀技"),
            ("@大肥鱼 唱一首 晴天 可以吗？", "晴天"),
            ("来首 恋爱循环 谢谢", "恋爱循环"),
        ):
            self.assertEqual(song_engine.parse_request(text)["title"], title)

    def test_catalog_inquiry_lists_ready_songs(self):
        for text in ("曲库", "wxid_demo_xiaohuo:\n@小鲸鱼\u2005曲库"):
            reply = song_hook.command("room@chatroom", text)
            self.assertIn("【翻唱曲库】", reply)
            self.assertIn("《晴天》", reply)

    def test_unknown_song_tries_a_fetch_and_lists_the_catalog_on_failure(self):
        calls = []

        def fetch(title, artist, c):
            calls.append(title)
            return {"ok": False, "error": "没有免费音源"}

        with patch.object(song_hook, "_fetch", fetch):
            reply = song_hook.command("chat_user", "点歌 七里香")
            # 上网找歌在后台线程里做，先回一句；找不到的话由点歌调度发出去
            failure = str(song_hook._JOBS[0][1].exception(timeout=10))
        self.assertIn("原唱", reply)
        self.assertIn("《七里香》", reply)
        self.assertEqual(calls, ["七里香"])
        self.assertIn("没收录《七里香》", failure)
        self.assertIn("《晴天》", failure)

    def test_song_conversion_keeps_the_output_contract(self):
        source = self.root / "source.wav"
        reference = self.root / "reference.wav"
        source.write_bytes(b"fixture-source")
        reference.write_bytes(b"fixture-reference")
        seed = self.root / "seed"
        seed.mkdir()
        (seed / "inference.py").write_text("", encoding="utf-8")
        calls = []

        def convert(command, **kwargs):
            calls.append(command)
            out = Path(command[command.index("--output") + 1])
            (out / "generated.wav").write_bytes(b"fixture-converted-audio")

        with (
            patch.object(song_core, "OUT", self.root / "outputs"),
            patch.object(song_core, "converter_python", lambda: Path(sys.executable)),
            patch.object(song_core, "seed_path", lambda: seed),
            patch.object(song_core, "run_process", convert),
        ):
            result = song_core.convert(source, reference, name="fixture", emit=lambda text: None)
        self.assertEqual(result.read_bytes(), b"fixture-converted-audio")
        self.assertTrue(result.name.endswith("_小柒音色.wav"))
        self.assertEqual(len(calls), 1)


class TransportTests(IsolatedCase):
    def fixture(self, confirmed=True, duplicate=False, input_name="group"):
        contacts = [{"username": "room@chatroom", "nick_name": "group"}]
        if duplicate:
            contacts.append({"username": "other@chatroom", "nick_name": "group"})
        db = SimpleNamespace(
            search_contact=lambda query: contacts,
            get_self_info=lambda: {"username": "bot"},
            sent=False,
        )

        def rows(chat, limit):
            return (
                [{"sort_seq": 2, "local_id": 2, "sender_username": "bot", "content": "hello"}]
                if db.sent and confirmed
                else []
            )

        db.get_messages = rows

        def send(text):
            db.sent = True
            return True

        uia = SimpleNamespace(
            _chat_input=lambda: SimpleNamespace(AutomationId="chat_input_field", Name=input_name),
            send_text=send,
        )
        wx = SimpleNamespace(
            _gui=SimpleNamespace(
                _get_db=lambda: db,
                open_chat=lambda name, exact: True,
                _get_uia=lambda refresh=False: uia,
            )
        )
        return db, wx

    def test_success_requires_receipt_from_exact_target_database(self):
        self.allow(["room@chatroom"])
        db, wx = self.fixture()
        self.assertEqual(
            transport.send_wechat_group(wx, db, "room@chatroom", "hello"), {"status": "成功"}
        )

    def test_duplicate_names_stop_before_sending(self):
        self.allow(["room@chatroom"])
        db, wx = self.fixture(duplicate=True)
        with self.assertRaises(RuntimeError):
            transport.send_wechat_group(wx, db, "room@chatroom", "hello")
        self.assertFalse(db.sent)

    def test_wrong_input_target_stops_before_sending(self):
        self.allow(["room@chatroom"])
        db, wx = self.fixture(input_name="another-group")
        with self.assertRaises(RuntimeError):
            transport.send_wechat_group(wx, db, "room@chatroom", "hello")
        self.assertFalse(db.sent)

    def test_missing_receipt_is_uncertain_and_does_not_resend(self):
        self.allow(["room@chatroom"])
        db, wx = self.fixture(confirmed=False)
        with patch.object(transport.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "状态不确定"):
                transport.send_wechat_group(wx, db, "room@chatroom", "hello")
        self.assertTrue(db.sent)

    def at_fixture(self, inputter, fallback, popup=None):
        state = {"sent": False, "ops": [], "chip": False}
        popup = list(popup if popup is not None else [("兔兔", 10, 20, 30, 10)])

        def rows(chat, limit):
            if not state["sent"]:
                return []
            return [
                {
                    "sort_seq": 2,
                    "local_id": 2,
                    "sender_username": "bot",
                    "content": "@兔 别装潜水艇",
                }
            ]

        def send_text(text):
            state["sent"] = True
            fallback.append(text)
            return True

        def click_send():
            state["ops"].append(("send",))
            state["sent"] = True
            return True

        def value_pattern():
            # @ 选中人之后，输入框里只有那个 mention 对象（\ufffc）
            return SimpleNamespace(Value="\ufffc" if state["chip"] else "")

        db = SimpleNamespace(
            search_contact=lambda query: [{"username": "room@chatroom", "nick_name": "group"}],
            get_self_info=lambda: {"username": "bot"},
            get_messages=rows,
            get_group_members=lambda chat: [
                {"username": "tutu_01", "nick_name": "兔"},
                {"username": "fire_01", "nick_name": "大火"},
            ],
        )
        uia = SimpleNamespace(
            _chat_input=lambda: SimpleNamespace(
                AutomationId="chat_input_field",
                Name="group",
                GetValuePattern=value_pattern,
            ),
            send_text=send_text,
        )
        gui = SimpleNamespace(
            _get_db=lambda: db,
            open_chat=lambda name, exact: True,
            _get_uia=lambda: uia,
            focus_input=lambda: state["ops"].append(("focus",)) or True,
            get_input_box=lambda: (0, 100, 300, 200),
            ocr=lambda box: list(popup),
            wx_click=lambda x, y: state["ops"].append(("click", x, y)),
            set_clipboard=lambda text: state["ops"].append(("clip", text)) or True,
            click_send=click_send,
            origin_x=0,
            origin_y=0,
            right_pane_left=0,
            render_w=400,
            render_h=300,
            _input=inputter,
        )
        return db, SimpleNamespace(_gui=gui), state

    def test_group_at_without_picker_rows_aborts_before_sending(self):
        self.allow(["room@chatroom"])
        fallback = []

        class Input:
            def key(self, vk, ctrl=False, shift=False):
                pass  # 弹层里没人，绝不能回车

        db, wx, state = self.at_fixture(Input(), fallback, popup=[])
        with patch.object(transport.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "弹层里没人"):
                transport.send_wechat_group_at(wx, db, "room@chatroom", "tutu_01", "别装潜水艇")
        self.assertFalse(state["sent"])
        self.assertEqual(fallback, [])

    def test_group_at_duplicate_names_refuse_to_pick(self):
        self.allow(["room@chatroom"])
        fallback = []

        class Input:
            def key(self, vk, ctrl=False, shift=False):
                pass

        db, wx, state = self.at_fixture(Input(), fallback)
        db.get_group_members = lambda chat: [
            {"username": "wx1", "nick_name": "小白兔"},
            {"username": "wx2", "nick_name": "小白兔"},
        ]
        with patch.object(transport.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "2 个人叫"):
                transport.send_wechat_group_at(wx, db, "room@chatroom", "小白兔", "别装潜水艇")
        self.assertFalse(state["sent"])
        self.assertEqual(fallback, [])


class SpeechPreparationTests(IsolatedCase):
    def test_model_worker_environment_omits_chat_api_keys(self):
        with patch.dict(
            "os.environ", {"DEEPSEEK_API_KEY": "fixture-a", "DASHSCOPE_API_KEY": "fixture-b"}
        ):
            env = common.speech_environment()
        self.assertNotIn("DEEPSEEK_API_KEY", env)
        self.assertNotIn("DASHSCOPE_API_KEY", env)
        self.assertEqual(env["HF_HUB_OFFLINE"], "1")

    def test_launcher_preserves_pending_voice_activation(self):
        private = self.root / "private"
        private.mkdir(exist_ok=True)
        (private / "runtime_paths.json").write_text(
            json.dumps(
                {
                    "asr_python": "fixture-python",
                    "asr_model": "fixture-model",
                    "voice_input_private": False,
                    "voice_input_group": False,
                }
            ),
            encoding="utf-8",
        )
        with patch.object(launcher, "ROOT", self.root):
            env = launcher.runtime_environment({})
        self.assertEqual(env["XIAOQI_ASR_PYTHON"], "fixture-python")
        self.assertEqual(env["XIAOQI8_VOICE_PRIVATE"], "0")
        self.assertEqual(env["XIAOQI8_VOICE_GROUP"], "0")

    def model_folder(self):
        folder = self.root / "model"
        folder.mkdir()
        (folder / "model.bin").write_bytes(b"fixture")
        (folder / "cosyvoice2.yaml").write_text("fixture", encoding="utf-8")
        return folder

    def test_asr_uses_cpu_int8_and_local_model_only(self):
        folder = self.model_folder()
        module = ModuleType("faster_whisper")
        calls = []
        module.WhisperModel = lambda *a, **k: calls.append((a, k)) or SimpleNamespace()
        with patch.dict("sys.modules", {"faster_whisper": module}):
            asr.main(["--model", str(folder), "--check"])
        self.assertEqual(calls[0][1]["device"], "cpu")
        self.assertEqual(calls[0][1]["compute_type"], "int8")
        self.assertTrue(calls[0][1]["local_files_only"])

    def test_audio_tools_use_the_isolated_speech_worker(self):
        folder = self.model_folder()
        audio = self.root / "audio.wav"
        audio.write_bytes(b"fixture")
        env = {"XIAOQI_ASR_PYTHON": sys.executable, "XIAOQI_ASR_MODEL": str(folder)}
        with (
            patch.dict("os.environ", env),
            patch.object(
                tools, "config", lambda: {**tools.DEFAULT, "enable_audio_processing": True}
            ),
            patch.object(
                tools.subprocess, "run", return_value=SimpleNamespace(stdout='{"text":"你好"}')
            ) as run,
        ):
            self.assertEqual(tools.transcribe_audio(audio), "你好")
        self.assertEqual(run.call_args.args[0][0], sys.executable)
        self.assertIn("xiaoqi_asr.py", run.call_args.args[0][1])
        self.assertIn(str(folder), run.call_args.args[0])

    def test_output_device_is_selected_by_name_and_host_api(self):
        devices = [
            {"name": "CABLE Input", "max_output_channels": 2, "hostapi": 0},
            {"name": "CABLE Input", "max_output_channels": 2, "hostapi": 1},
        ]
        with (
            patch.dict("os.environ", {"XIAOQI_VOICE_OUTPUT_DEVICE": "CABLE Input"}),
            patch.object(voice_sender.sd, "query_devices", lambda: devices),
            patch.object(
                voice_sender.sd,
                "query_hostapis",
                lambda: [{"name": "MME"}, {"name": "Windows WASAPI"}],
            ),
        ):
            self.assertEqual(voice_sender.output_device(), 1)


class RuntimeIntegrationTests(IsolatedCase):
    def simulate_runtime(
        self,
        content="@小鲸鱼\u2005你是谁",
        *,
        q_changes=None,
        settings_changes=None,
        paused=False,
        private=False,
    ):
        # 拟人停顿和等回执不在这里测（test_o1_loop 测协作式等待）
        self.enterContext(patch.object(bot.Bot, "idle", lambda self, seconds: None))
        now = time.time()

        class FakeDB:
            account = "fixture"

            def get_self_info(self):
                return {"username": "fixture_bot", "nick_name": "小鲸鱼"}

            def get_groups(self):
                return [] if private else [{"username": "room@chatroom", "name": "测试群"}]

            def get_messages(self, uid, limit):
                return [{"sort_seq": 1}]

            def get_new_messages(self, uid, since_seq, limit):
                texts = content if isinstance(content, list) else [content]
                return [
                    {
                        "sort_seq": i + 2,
                        "local_id": i + 2,
                        "create_time": now,
                        "sender_id": 1,
                        "sender_username": "friend",
                        "type": "文本",
                        "content": text,
                    }
                    for i, text in enumerate(texts)
                    if i + 2 > since_seq
                ]

        class ImmediatePool:
            def __init__(self, **kwargs):
                pass

            def submit(self, fn, *args):
                future = Future()
                try:
                    future.set_result(fn(*args))
                except Exception as exc:
                    future.set_exception(exc)
                return future

            def shutdown(self, **kwargs):
                pass

        module = ModuleType("wechatauto")
        module.WeChatDB = lambda **kwargs: FakeDB()
        module.WeChat = lambda **kwargs: SimpleNamespace()
        runtime_settings = {
            **settings.DEFAULT,
            "auto_send_enabled": True,
            "private_reply_enabled": private,
            "quiet_hours_start": 0,
            "quiet_hours_end": 0,
            **(settings_changes or {}),
        }
        sent = []
        ticks = []

        def sleep(seconds):
            ticks.append(seconds)
            if len(ticks) >= 3:
                raise KeyboardInterrupt

        fake_openai = ModuleType("openai")
        model = FakeModel()
        fake_openai.OpenAI = lambda **kwargs: model
        with (
            patch.dict("sys.modules", {"wechatauto": module, "openai": fake_openai}),
            patch.dict("os.environ", {"DEEPSEEK_API_KEY": "fixture"}),
            patch.multiple(
                bot,
                STOP=self.root / "STOP",
                initialize_windows=lambda: None,
                acquire_instance_lock=lambda: None,
                get_chats=lambda db, known=None: {"friend": "Alice"} if private else {},
                ThreadPoolExecutor=ImmediatePool,
            ),
            patch.multiple(
                settings,
                load_settings=lambda: runtime_settings,
                queue_settings=lambda: {**settings.Q_DEFAULT, **(q_changes or {})},
                owner_paused=lambda: paused,
                send_allowed=lambda uid: True,
            ),
            patch.multiple(
                transport,
                rebind=lambda db: SimpleNamespace(),
                send_wechat_group=lambda wx, db, uid, text, batch=None: sent.append((uid, text)),
                send_wechat_private=lambda wx, db, uid, text, batch=None: sent.append((uid, text)),
            ),
            patch.object(send, "select_voice", lambda *args: False),
            patch.object(inbox, "_roll", lambda: 0.0),  # 插话概率不掷骰子（夜里犯困会减半）
            # 心的后台线程会抢走被换掉的 time.sleep，还可能在补丁撤掉后写真库
            patch.object(heart, "start", lambda: None),
            patch.object(schedule, "morning_news", lambda bot: None),
            patch.object(time, "sleep", sleep),
            patch.object(replies, "send_allowed", lambda uid: False),
            patch.object(browse, "maybe_tick", lambda *a, **k: 0),
            patch.object(browse, "study_tick", lambda *a, **k: 0),
            patch.object(browse, "hint", lambda *a, **k: ""),
        ):
            bot.run(auto_send_groups=True)
        con = sqlite3.connect(queue.QUEUE_DB)
        try:
            statuses = con.execute("SELECT status,COUNT(*) FROM jobs GROUP BY status").fetchall()
        finally:
            con.close()
        return sent, statuses, model.calls

    def test_full_runtime_reads_generates_and_confirms_one_reply(self):
        sent, statuses, _ = self.simulate_runtime()
        self.assertEqual(sent, [("room@chatroom", "我叫小鲸鱼")])
        self.assertEqual(statuses, [("sent", 1)])

    def test_mentions_have_their_own_route(self):
        sent, _, _ = self.simulate_runtime(q_changes={"group_unmentioned_replies": False})
        self.assertEqual(len(sent), 1)

    def test_disabled_mentions_do_not_fall_through_to_ambient_replies(self):
        sent, statuses, calls = self.simulate_runtime(settings_changes={"reply_to_mention": False})
        self.assertEqual((sent, statuses, calls), ([], [], []))

    def test_two_ambient_messages_respect_the_existing_cooldown(self):
        sent, statuses, calls = self.simulate_runtime(
            ["有人知道怎么解决蓝屏吗", "有人知道怎么解决网络问题吗"]
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(statuses, [("sent", 1)])
        self.assertEqual(len(calls), 1)

    def test_paused_bot_does_not_generate_or_send_replies(self):
        sent, statuses, calls = self.simulate_runtime(paused=True)
        self.assertEqual((sent, statuses, calls), ([], [], []))

    def test_private_confirmed_memory_receives_the_original_queue_event(self):
        sent, statuses, calls = self.simulate_runtime("记住：工作地点：杭州", private=True)
        self.assertIn("杭州", sent[0][1])
        self.assertEqual(statuses, [("sent", 1)])
        self.assertEqual(calls, [])
        with memory.connect() as c:
            row = c.execute(
                "SELECT source_key,source_text,sender FROM memory_vault WHERE active=1"
            ).fetchone()
        self.assertEqual(len(row[0]), 64)
        self.assertEqual(row[1:], ("记住：工作地点：杭州", "friend"))

    def test_image2_consecutive_messages_merged_into_single_reply(self):
        """第二张图复现：群友发送'你不给吃？没用的东西'，随后补'@小鲸鱼'。
        验证：
        1. 机器人只发送一条回复（严禁连环双发）；
        2. 任务状态只有 1 条 sent（无冲突残留）；
        3. 模型调用只发生 1 次；
        4. 传入模型的提示词完整包含了'你不给吃？没用的东西'。
        """
        texts = ["你不给吃？没用的东西", "@小鲸鱼"]
        sent, statuses, calls = self.simulate_runtime(texts)

        # 1. 严格只发一条回复
        self.assertEqual(len(sent), 1, f"应该只发送1条回复，实际发送了{len(sent)}条: {sent}")
        self.assertEqual(sent[0][0], "room@chatroom")

        # 2. 状态表只确认这1条 sent 任务
        self.assertEqual(statuses, [("sent", 1)])

        # 3. AI 模型只被调用1次
        self.assertEqual(len(calls), 1)

        # 4. 验证传入模型的 content 包含前一句吐槽正文
        call_messages = calls[0]["messages"]
        user_prompt = ""
        for m in call_messages:
            if m.get("role") == "user":
                user_prompt = m.get("content", "")
        self.assertIn("你不给吃？没用的东西", user_prompt)


class RhythmTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        import xiaoqi_rhythm as rhythm

        self.rhythm = rhythm

    def test_delay_is_relative_and_jittered(self):
        import random

        random.seed(42)
        plan = self.rhythm.plan("mention", "在呢。", "t")
        self.assertGreaterEqual(plan["delay"], 1.0)
        self.assertFalse(plan["skip"])
        long_plan = self.rhythm.plan("mention", "这一句写得长一点，" * 30, "t")
        self.assertGreater(long_plan["delay"], plan["delay"])

    def test_trivial_after_recent_reply_is_skipped(self):
        self.rhythm.mark_spoken("t")
        self.assertTrue(self.rhythm.plan("mention", "哈哈哈", "t")["skip"])
        self.assertFalse(self.rhythm.plan("mention", "哈哈哈", "other")["skip"])

    def test_substantive_message_is_never_skipped(self):
        self.rhythm.mark_spoken("t")
        self.assertFalse(self.rhythm.plan("private", "今天的金价多少", "t")["skip"])

    def test_topic_delay_stays_shallow(self):
        self.assertLessEqual(self.rhythm.plan("topic", "楼下烤红薯出摊了", "t")["delay"], 2.6)


class TiebaTests(IsolatedCase):
    """贴吧解析只测纯函数，不碰浏览器。"""

    def test_bar_topics_parses_items(self):
        import xiaoqi_tieba as tieba

        dom = (
            '<a href="/p/123?lp=5028&amp;mo_device=1" class="j_common ti_item ">'
            '<div class="ti_title"><span class="ti_title_icon">直播</span>'
            "<span>现在主流阵容是啥啊</span></div>"
            '<span class="ti_author">皆尽</span><span class="ti_time">19:44</span></a>'
        )
        with patch.object(tieba, "_dump", lambda *a, **k: dom):
            rows = tieba.bar_topics("三国志幻想大陆", limit=3)
        self.assertEqual(rows[0]["tid"], "123")
        self.assertIn("主流阵容", rows[0]["title"])
        self.assertEqual(rows[0]["author"], "皆尽")

    def test_thread_parses_floors_text_and_images(self):
        import xiaoqi_tieba as tieba

        dom = (
            "<title>浅谈版本趋势-百度贴吧</title>"
            '<li tid="1" class="list_item post_list_item">'
            '<a href="/home/main?un=a" class="user_name ">泡芙</a>'
            '<span class="list_item_time">2024-06-01</span>'
            '<div class="content" lz="1">蜀灭队伍<br>牢关体系还能打'
            '<img src="//tiebapic.baidu.com/forum/w%3D580/x.jpg"></div>'
            "</li>"
        )
        with patch.object(tieba, "_dump", lambda *a, **k: dom):
            data = tieba.thread("999", floors=3)
        self.assertTrue(data["title"].startswith("浅谈版本趋势"))
        self.assertEqual(data["floors"][0]["author"], "泡芙")
        self.assertIn("牢关体系还能打", data["floors"][0]["text"])
        self.assertTrue(data["floors"][0]["images"][0].startswith("https://tiebapic"))

    def test_read_requires_digit_id(self):
        import xiaoqi_tieba as tieba

        with self.assertRaises(tieba.TiebaError):
            tieba.read("https://tieba.baidu.com/f?kw=abc")

    def test_verify_page_raises(self):
        import xiaoqi_tieba as tieba

        with patch.object(tieba, "_dump", side_effect=tieba.TiebaError("撞上百度安全验证")):
            with self.assertRaises(tieba.TiebaError):
                tieba.thread("1")

    def test_bar_scan_filters_and_orders_by_tid(self):
        """翻页筛词要「全中」，结果按 tid 从新到旧（帖 id 自增，比时间文字可靠）。"""
        import xiaoqi_tieba as tieba

        page0 = (
            '<a href="/p/900" class="j_common ti_item ">'
            '<div class="ti_title">郭嘉版本魔将董阴张阵容投稿</div>'
            '<span class="ti_author">A</span><span class="ti_time">10:25</span></a>'
            '<a href="/p/950" class="j_common ti_item ">'
            '<div class="ti_title">纯女团阵容</div>'
            '<span class="ti_author">B</span><span class="ti_time">16:39</span></a>'
        )
        page1 = (
            '<a href="/p/990" class="j_common ti_item ">'
            '<div class="ti_title">霍去病魔将董阴张阵容投稿</div>'
            '<span class="ti_author">C</span><span class="ti_time">10-25</span></a>'
        )

        def fake_dump(url, *a, **k):
            return page1 if "pn=30" in url else page0

        with patch.object(tieba, "_dump", fake_dump):
            rows = tieba.bar_scan("三国志幻想大陆", pages=2, keyword="魔将 阵容", limit=5)
        # 两样都中的排前面，其余按「命中词数 → tid 新旧」
        self.assertEqual(rows[0]["tid"], "990")
        self.assertEqual([r["tid"] for r in rows[1:]], ["900", "950"])

    def test_core_terms_split_long_words(self):
        import xiaoqi_tieba as tieba

        # 「世界魔将」这种连写词要拆出「魔将」才匹配得上标题
        self.assertIn("魔将", tieba._core_terms(["世界魔将"]))
        self.assertIn("世界魔将", tieba._core_terms(["世界魔将"]))

    def test_tid_key(self):
        import xiaoqi_tieba as tieba

        self.assertGreater(tieba._tid_key("990"), tieba._tid_key("900"))
        self.assertEqual(tieba._tid_key("abc"), 0)


if __name__ == "__main__":
    unittest.main()
