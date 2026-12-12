"""第 2 组：消息路由、续聊、发送重试、进程守护。消息形状取自 10-28/10-29 的真实日志。"""

import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from concurrent.futures import Future
from datetime import datetime, timedelta
from types import ModuleType
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import wechatauto.db as real_wdb
import xiaoqi_transport as transport

import xiaoqi_bot as bot  # noqa: E402
import xiaoqi_browse as browse  # noqa: E402
import xiaoqi_inbox as inbox  # noqa: E402
import xiaoqi_media as media  # noqa: E402
import xiaoqi_media_context as media_context  # noqa: E402
import xiaoqi_schedule as schedule  # noqa: E402
import xiaoqi_send as sender  # noqa: E402
import xiaoqi_status as status_card  # noqa: E402
import xiaoqi_replies as replies  # noqa: E402
import xiaoqi_settings as settings  # noqa: E402
import xiaoqi_engagement as engagement  # noqa: E402
import xiaoqi_guardian as guardian  # noqa: E402
import xiaoqi_queue as queue  # noqa: E402
from tests.test_runtime import FakeModel, IsolatedCase  # noqa: E402

ROOM = "10000000001@chatroom"
ME = "wxid_bot"
OWNER = "wxid_demo_owner"
XIAOHUO = "wxid_demo_xiaohuo"
YUYU = "wxid_demo_yuyu"
HEIHUO = "wxid_demo_heihuo"
MY_NAMES = ("大肥鱼", "小鲸鱼", "鲸鱼娘", "大鲸鱼")
OTHERS = ("琴酒", "老大", "小火", "路人", "燎原火", "黑火", "dz", "兔", "蜀中豪杰", "玉玉了")


def route(tracker, sender, raw, at_list=(), stamp=0.0, quote_targets=()):
    """按 bot 的顺序：先去掉群消息前缀，再路由。"""
    _, body = inbox.split_group_prefix(raw)
    return engagement.classify(
        tracker,
        ROOM,
        sender,
        body,
        has_mention="@大肥鱼" in body,
        at_list=list(at_list),
        quote_targets=list(quote_targets),
        my_wxid=ME,
        aliases=MY_NAMES,
        others=OTHERS,
        stamp=stamp,
    )


class GroupPrefixTests(unittest.TestCase):
    def test_sender_prefix_is_split_off(self):
        self.assertEqual(
            inbox.split_group_prefix("wxid_demo_owner:\n哪里不行"), (OWNER, "哪里不行")
        )
        self.assertEqual(
            inbox.split_group_prefix("wxid_demo_xiaohuo:\n@大肥鱼 不是这一版"),
            (XIAOHUO, "@大肥鱼 不是这一版"),
        )

    def test_ordinary_text_is_untouched(self):
        for text in ("ok:好的", "http://example.com", "大肥鱼出列", "abc: 换行\n不算"):
            self.assertEqual(inbox.split_group_prefix(text), ("", text))


class NameCallTests(unittest.TestCase):
    def test_any_call_at_start_or_after_punctuation(self):
        for text in (
            "大肥鱼出列",
            "大肥鱼，发两张gif图看看",
            "@大肥鱼 大肥鱼出列",
            "鱼鱼出列",
            "好了，大肥鱼出来",
            "大肥鱼在嘛",
        ):
            self.assertTrue(engagement.explicit_name_call(text, MY_NAMES), text)

    def test_talking_about_her_is_not_a_call(self):
        for text in ("讨论大肥鱼的暗号", "关于大肥鱼的设定", "我们家大肥鱼"):
            self.assertFalse(engagement.explicit_name_call(text, MY_NAMES), text)

    def test_21_12_dafeiyu_chulie_routes_to_her(self):
        t = engagement.EngagementTracker()
        self.assertEqual(route(t, OWNER, "wxid_demo_owner:\n大肥鱼出列")[0], "mention")
        self.assertEqual(
            route(t, YUYU, "wxid_demo_yuyu:\n@大肥鱼 大肥鱼出列", at_list=[ME])[0],
            "mention",
        )
        self.assertNotEqual(
            route(engagement.EngagementTracker(), OWNER, "讨论大肥鱼的暗号")[0], "mention"
        )


class AddressedElsewhereTests(unittest.TestCase):
    def setUp(self):
        self.t = engagement.EngagementTracker()
        # 小火、玉玉了、黑火都刚叫过她：续聊窗口打开着，叫别人的话也不能插嘴
        for who in (XIAOHUO, YUYU, HEIHUO, OWNER):
            self.t.note_partner(ROOM, who, stamp=0)

    def test_calling_another_member_by_name(self):
        # 10-29 22:23 小火 → 琴酒
        self.assertEqual(
            route(self.t, XIAOHUO, "wxid_demo_xiaohuo:\n琴酒哥哥演示一下", stamp=30)[0], "elsewhere"
        )
        self.assertEqual(route(self.t, OWNER, "小火，你出来", stamp=30)[0], "elsewhere")

    def test_at_someone_else(self):
        # 10-29 21:41 玉玉了 "@琴酒"；10-28 18:41 黑火 @琴酒 约火锅
        self.assertEqual(
            route(self.t, YUYU, "wxid_demo_yuyu:\n@琴酒", at_list=[OWNER], stamp=30)[0],
            "elsewhere",
        )
        self.assertEqual(
            route(
                self.t,
                HEIHUO,
                "wxid_demo_heihuo:\n@琴酒 晚上火锅局，不请假[奸笑]",
                at_list=[OWNER],
                stamp=30,
            )[0],
            "elsewhere",
        )

    def test_talking_about_someone_is_still_for_her(self):
        # 讲别人不是叫别人：窗口里照样排给她，但不是明确冲她说的，标成续聊
        self.assertEqual(route(self.t, OWNER, "小火说你吃饭吃太多了", stamp=30), ("mention", True))
        self.assertEqual(route(self.t, XIAOHUO, "老大说了算", stamp=30), ("mention", True))

    def test_calling_her_too_wins(self):
        self.assertEqual(route(self.t, XIAOHUO, "琴酒，大肥鱼说她会唱歌", stamp=30)[0], "mention")
        self.assertEqual(
            route(self.t, XIAOHUO, "@琴酒 @大肥鱼 你俩聊", at_list=[OWNER, ME], stamp=30)[0],
            "mention",
        )


class FollowupTests(unittest.TestCase):
    """10-29 白天没回的那些追问，按 (时间, 发言人, 原文) 重放。"""

    def replay(self, events):
        t = engagement.EngagementTracker()
        out = {}
        for stamp, who, raw, at_list, replied in events:
            kind, engaged = route(t, who, raw, at_list=at_list, stamp=stamp)
            if replied:
                t.record_reply(ROOM, who, stamp=stamp + 10)
            out[raw] = (kind, engaged)
        return out

    def test_owner_followups_without_at(self):
        # 00:57:03 @她（那条没发出去）→ 00:57:44 追问 → 00:58:33 再问
        out = self.replay(
            [
                (0, OWNER, "wxid_demo_owner:\n@大肥鱼", [ME], False),
                (41, OWNER, "wxid_demo_owner:\n你能看到聊天上下文吗", [], True),
                (
                    90,
                    OWNER,
                    "wxid_demo_owner:\n那你能看到发消息的人的昵称，时间等信息吗",
                    [],
                    False,
                ),
            ]
        )
        # 第二人称问她，明确冲她说的
        self.assertEqual(out["wxid_demo_owner:\n你能看到聊天上下文吗"], ("mention", False))
        self.assertEqual(
            out["wxid_demo_owner:\n那你能看到发消息的人的昵称，时间等信息吗"],
            ("mention", False),
        )

    def test_daytime_examples(self):
        out = self.replay(
            [
                (0, OWNER, "wxid_demo_owner:\n@大肥鱼 大肥鱼在不在", [ME], True),
                (20, OWNER, "wxid_demo_owner:\n来成一张图片，你在工位敲键盘", [], False),
                (60, OWNER, "wxid_demo_owner:\n不改了不改了。你有GIF表情包吗", [], True),
                (80, OWNER, "wxid_demo_owner:\n来一张可爱的", [], True),
                (120, OWNER, "wxid_demo_owner:\n那我问你，哪个燎原火厉害", [], True),
                (150, OWNER, "wxid_demo_owner:\n帮我@一下小火，发个gif表情包", [], True),
                (180, OWNER, "wxid_demo_owner:\n都发出来", [], False),
            ]
        )
        for raw, got in out.items():
            self.assertEqual(got[0], "mention", raw)

    def test_other_member_followup_after_her_reply(self):
        # 14:06 猫头嘤 @她 → 她回 → 14:06:54 接着问
        out = self.replay(
            [
                (0, "wxid_demo_cat", "wxid_demo_cat:\n@大肥鱼", [ME], True),
                (31, "wxid_demo_cat", "wxid_demo_cat:\n哪个燎原火比较厉害", [], False),
            ]
        )
        self.assertEqual(out["wxid_demo_cat:\n哪个燎原火比较厉害"][0], "mention")

    def test_question_naming_her(self):
        t = engagement.EngagementTracker()
        self.assertEqual(route(t, YUYU, "那大肥鱼会画画吗")[0], "mention")

    def test_strangers_chatting_cold_is_not_for_her(self):
        t = engagement.EngagementTracker()
        self.assertEqual(route(t, "wxid_demo_stranger", "人物建模和肢体动作有点难绷")[0], None)
        self.assertEqual(route(t, OWNER, "帮我带份饭")[0], None)


class QuoteMediaTests(unittest.TestCase):
    RAW = (
        '<msg><appmsg appid=""><title>这是啥</title><type>57</type>'
        "<refermsg><type>3</type><svrid>7311283913716393218</svrid>"
        "<fromusr>10000000002@chatroom</fromusr><chatusr>wxid_bot</chatusr>"
        "<displayname>大肥鱼</displayname>"
        "<content>&lt;?xml version=&quot;1.0&quot;?&gt;&lt;msg&gt;&lt;img aeskey=&quot;2cd1&quot; "
        "md5=&quot;bc934a2ced2b70ee146e6a0245e9f988&quot; length=&quot;12125&quot;/&gt;&lt;/msg&gt;"
        "</content></refermsg></appmsg></msg>"
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(queue, "QUEUE_DB", Path(self.tmp.name) / "q.sqlite3")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.con = queue.queue_connection()
        self.addCleanup(self.con.close)

    def test_quote_ref_reads_md5_and_server_id(self):
        ref = media_context.quote_media_ref(self.RAW)
        self.assertEqual(
            ref,
            {
                "kind": "image",
                "md5": "bc934a2ced2b70ee146e6a0245e9f988",
                "svrid": "7311283913716393218",
            },
        )
        self.assertIsNone(
            media_context.quote_media_ref(
                "<msg><appmsg><refermsg><type>1</type><content>hi</content></refermsg></appmsg></msg>"
            )
        )

    def test_cached_description_is_used(self):
        media.remember_vision(self.con, "bc934a2ced2b70ee146e6a0245e9f988", "蓝发鲸鱼娘敲碗")
        ref = media_context.quote_media_ref(self.RAW)
        self.assertEqual(
            media_context.describe_quoted_media(None, self.con, ROOM, ref, Path(".")),
            "蓝发鲸鱼娘敲碗",
        )

    def test_missing_description_runs_vision_once_and_is_cached(self):
        ref = media_context.quote_media_ref(self.RAW)
        db = SimpleNamespace(
            get_image_rows=lambda chat, limit=300: [
                {"server_id": 1, "local_id": 5},
                {"server_id": 7311283913716393218, "local_id": 42, "message_content": b""},
            ]
        )
        with patch.object(media, "cached_media_answer", return_value="Q版女仆点头") as vision:
            self.assertEqual(
                media_context.describe_quoted_media(db, self.con, ROOM, ref, Path(".")),
                "Q版女仆点头",
            )
            self.assertEqual(
                media_context.describe_quoted_media(db, self.con, ROOM, ref, Path(".")),
                "Q版女仆点头",
            )
        vision.assert_called_once()
        self.assertEqual(vision.call_args.args[2]["local_id"], 42)


class QueueJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = patch.object(queue, "QUEUE_DB", Path(self.tmp.name) / "q.sqlite3")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.qc = queue.queue_connection()
        self.addCleanup(self.qc.close)

    def test_engaged_is_a_column_not_text(self):
        now = datetime.now()
        queue.queue_job(
            self.qc, ROOM, "k1", "mention", "琴酒: 来一张可爱的", now, speaker=OWNER, engaged=True
        )
        payload, engaged, status = self.qc.execute(
            "SELECT payload,engaged,status FROM jobs WHERE event_key='k1'"
        ).fetchone()
        self.assertEqual((payload, engaged, status), ("琴酒: 来一张可爱的", 1, "queued"))
        self.assertNotIn("连续接话", payload)

    def test_preset_answer_goes_straight_to_ready(self):
        queue.queue_job(
            self.qc, ROOM, "k2", "status", "大肥鱼出列", datetime.now(), answer="【状态卡】"
        )
        self.assertEqual(
            self.qc.execute("SELECT status,answer FROM jobs WHERE event_key='k2'").fetchone(),
            ("ready", "【状态卡】"),
        )


class SendRetryTests(unittest.TestCase):
    def test_not_delivered_retries_then_fails(self):
        now = datetime(2026, 10, 29, 21, 12, 20)
        first = sender.undelivered_update(0, 0, "UIA输入框与目标群不匹配", now)
        self.assertEqual(first[:2], ("ready", 1))
        self.assertEqual(first[2], "2026-10-29T21:12:25")
        second = sender.undelivered_update(1, 0, "UIA输入框与目标群不匹配", now)
        self.assertEqual(second[:3], ("ready", 2, "2026-10-29T21:12:35"))
        third = sender.undelivered_update(2, 0, "UIA输入框与目标群不匹配", now)
        self.assertEqual(third[:3], ("failed", 3, ""))
        self.assertIn("UIA输入框与目标群不匹配", third[3])

    def test_wechat_ui_down_waits_without_burning_attempts(self):
        # 10-30 凌晨：微信界面卡住，控件树取不到，三次重发全白费。过时由发送前的新鲜度检查作废
        received = datetime(2026, 10, 30, 3, 0, 0)
        held = sender.undelivered_update(2, 0, "got=None", received + timedelta(minutes=3), True)
        self.assertEqual(held[:3], ("ready", 2, "2026-10-30T03:03:30"))

    def test_partial_bubbles_are_not_resent(self):
        status, _, next_try, detail = sender.undelivered_update(0, 2, "输入框没了", datetime.now())
        self.assertEqual((status, next_try), ("partial", ""))
        self.assertIn("已发出2条", detail)

    def test_voice_only_needs_read_back(self):
        import xiaoqi_voice as voice

        rows = [{"sort_seq": 10, "sender_username": ME, "type": "语音"}]
        db = SimpleNamespace(get_messages=lambda chat, limit=10: rows)
        self.assertFalse(voice.voice_landed(db, ROOM, ME, after_seq=10, seconds=0))
        rows.append({"sort_seq": 11, "sender_username": ME, "type": "语音"})
        self.assertTrue(voice.voice_landed(db, ROOM, ME, after_seq=10, seconds=0))

    def test_window_change_is_detected(self):
        gui = SimpleNamespace(main_hwnd=460436, pid=1234, _get_pid=lambda hwnd: 1234)
        self.assertTrue(sender.wechat_window_alive(SimpleNamespace(_gui=gui)))
        gui._get_pid = lambda hwnd: 0  # 微信重启后旧句柄失效
        self.assertFalse(sender.wechat_window_alive(SimpleNamespace(_gui=gui)))


class GuardianLogTests(unittest.TestCase):
    def test_child_output_and_traceback_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = (
                "import sys\n"
                "print('机器人已启动 🐋', flush=True)\n"
                "raise RuntimeError('目标群数据库未确认本条新消息')\n"
            )
            env = dict(os.environ, PYTHONIOENCODING="utf-8")
            code, tail = guardian.run_bot([sys.executable, "-c", script], env, log_dir=tmp)
            self.assertEqual(code, 1)
            self.assertIn("RuntimeError: 目标群数据库未确认本条新消息", tail[-1])
            text = "".join(p.read_text(encoding="utf-8") for p in Path(tmp).glob("bot_*.log"))
            self.assertIn("机器人已启动 🐋", text)
            self.assertIn("Traceback", text)


class RuntimeG2Tests(IsolatedCase):
    """把 bot.run 整个跑一遍（假微信库、假发送），看路由和重发落到队列里是什么样。"""

    def run_bot(self, messages, send=None, sleeps=14):
        # 拟人停顿和等回执不在这里测（test_o1_loop 测协作式等待）
        self.enterContext(patch.object(bot.Bot, "idle", lambda self, seconds: None))
        now = time.time()

        class FakeDB:
            account = "fixture"

            def get_self_info(self):
                return {"username": "fixture_bot", "nick_name": "小鲸鱼"}

            def get_groups(self):
                return [{"username": "room@chatroom", "name": "测试群"}]

            def get_messages(self, uid, limit):
                return [{"sort_seq": 1}]

            def get_new_messages(self, uid, since_seq, limit):
                return [
                    {
                        "sort_seq": i + 2,
                        "local_id": i + 2,
                        "create_time": now,
                        "sender_id": 1,
                        "sender_username": who,
                        "type": "文本",
                        "content": f"{who}:\n{text}",
                        "at_list": list(at),
                    }
                    for i, (who, text, at) in enumerate(messages)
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
        config = self.root / "config.json"
        config.write_text(
            json.dumps({"db_account": "fixture", "approved_account_wxid": "fixture_bot"}),
            encoding="utf-8",
        )
        runtime_settings = {
            **settings.DEFAULT,
            "auto_send_enabled": True,
            "private_reply_enabled": False,
            "quiet_hours_start": 0,
            "quiet_hours_end": 0,
        }
        sent = []
        ticks = []

        def sleep(seconds):
            ticks.append(seconds)
            if len(ticks) >= sleeps:
                raise KeyboardInterrupt

        def group_send(wx, db, uid, text, batch=None):
            if send:
                send(wx, db, uid, text)
            sent.append((uid, text))

        fake_openai = ModuleType("openai")
        model = FakeModel()
        fake_openai.OpenAI = lambda **kwargs: model
        import xiaoqi_social_graph as social_graph
        from xiaoqi_autosong_v1 import xiaoqi_song_hook as song_hook

        with (
            patch.dict("sys.modules", {"wechatauto": module, "openai": fake_openai}),
            patch.dict("os.environ", {"DEEPSEEK_API_KEY": "fixture"}),
            patch.multiple(
                bot,
                CONFIG=config,
                STOP=self.root / "STOP",
                initialize_windows=lambda: None,
                acquire_instance_lock=lambda: None,
                get_chats=lambda db, known=None: {},
                ThreadPoolExecutor=ImmediatePool,
            ),
            patch.multiple(
                settings,
                load_settings=lambda: runtime_settings,
                queue_settings=lambda: dict(settings.Q_DEFAULT),
                owner_paused=lambda: False,
                send_allowed=lambda uid: True,
            ),
            patch.multiple(
                transport, rebind=lambda db: SimpleNamespace(), send_wechat_group=group_send
            ),
            patch.multiple(sender, select_voice=lambda *args: False, SEND_RETRY_SECONDS=(0, 0)),
            patch.object(schedule, "morning_news", lambda bot: None),
            patch.object(time, "sleep", sleep),
            patch.object(status_card, "card", lambda chat, is_owner=False: "【状态卡】在岗"),
            patch.object(replies, "send_allowed", lambda uid: False),
            patch.object(browse, "maybe_tick", lambda *a, **k: 0),
            patch.object(browse, "study_tick", lambda *a, **k: 0),
            patch.object(browse, "hint", lambda *a, **k: ""),
            patch.object(social_graph, "SOCIAL_DB_PATH", self.root / "social.sqlite3"),
            patch.object(song_hook, "command", lambda chat, text: None),
            patch.object(song_hook, "dispatch_one", lambda **k: None),
            # 社交图谱查不到名字时会自己去开真微信库/解密缓存：测试里一律堵死
            patch.object(social_graph, "_load_chatroom_cards", lambda chat, db=None: {}),
            patch.object(
                real_wdb,
                "WeChatDB",
                side_effect=AssertionError("真微信库禁止在测试里打开"),
                create=True,
            ),
            patch.object(
                real_wdb,
                "auto_detect_db_dir",
                side_effect=AssertionError("禁止探测微信目录"),
                create=True,
            ),
        ):
            bot.run(auto_send_groups=True)
        con = sqlite3.connect(queue.QUEUE_DB)
        try:
            jobs = con.execute(
                "SELECT kind,status,payload,engaged,send_attempts,detail FROM jobs ORDER BY id"
            ).fetchall()
        finally:
            con.close()
        return sent, jobs, model.calls

    def test_status_secret_is_queued_and_sent_without_crashing(self):
        sent, jobs, calls = self.run_bot([("owner", "大肥鱼出列", [])])
        self.assertEqual(sent, [("room@chatroom", "【状态卡】在岗")])
        self.assertEqual([j[:2] for j in jobs], [("status", "sent")])
        self.assertEqual(calls, [])

    def test_not_delivered_is_retried_then_sent(self):
        attempts = []

        def flaky(wx, db, uid, text):
            attempts.append(text)
            if len(attempts) == 1:
                raise transport.SendNotDelivered("UIA输入框与目标群不匹配，未发送")

        sent, jobs, _ = self.run_bot(
            [("friend", "@小鲸鱼\u2005你是谁", ["fixture_bot"])], send=flaky
        )
        self.assertEqual(len(attempts), 2)
        kind, status, payload, engaged, tries, detail = jobs[0]
        self.assertEqual((kind, status, tries), ("mention", "sent", 1))
        self.assertNotIn("wxid", payload)
        self.assertNotIn("连续接话", payload)

    def test_message_for_someone_else_gets_no_reply_at_all(self):
        sent, jobs, calls = self.run_bot([("heihuo", "@琴酒 晚上火锅局，不请假", ["owner"])])
        self.assertEqual((sent, jobs, calls), ([], [], []))


class RegressionTests(IsolatedCase):
    """10-30 拆分 xiaoqi_bot 时查出来的几处毛病。"""

    def fake_bot(self, **extra):
        qc = queue.queue_connection()
        self.addCleanup(qc.close)
        return SimpleNamespace(
            qc=qc,
            now=datetime.now().astimezone(),
            q=dict(settings.Q_DEFAULT),
            active={},
            started_wall=time.time() - 60,
            client=object(),
            paused=False,
            wx=None,
            **extra,
        )

    def test_weather_only_when_the_whole_message_asks_for_it(self):
        self.assertEqual(inbox.weather_city("西安天气怎么样"), "西安")
        self.assertEqual(inbox.weather_city("查一下明天的天气"), inbox.DEFAULT_CITY)
        self.assertEqual(inbox.weather_city("天气 杭州"), "杭州")
        for text in ("你觉得这天气适合出门吗", "今天天气真好", "天气"):
            self.assertIsNone(inbox.weather_city(text), text)

    def test_owner_emotion_command_keeps_its_argument_and_chat_is_not_swallowed(self):
        import xiaoqi_owner as owner

        got = []
        bot_ = SimpleNamespace(wx=object(), send_text=lambda uid, text: got.append(text))
        with patch.object(owner.privacy, "profile_text", side_effect=lambda w: "关系:" + w):
            self.assertTrue(owner.handle(bot_, "owner", "情感 好感度 wxid_abc"))
            self.assertFalse(owner.handle(bot_, "owner", "情感上我觉得这事不对"))
        self.assertEqual(got, ["关系:wxid_abc"])

    def test_failed_generation_of_a_cancelled_job_stays_cancelled(self):
        import xiaoqi_generate as generate

        b = self.fake_bot()
        jid = queue.queue_job(b.qc, ROOM, "k", "ambient", "x", b.now)
        b.qc.execute("UPDATE jobs SET status='skipped',attempts=1 WHERE id=?", (jid,))  # 被 @ 抢占
        failed = Future()
        failed.set_exception(ConnectionError("Connection error."))
        b.active[jid] = (failed, ROOM)
        generate.collect(b)
        self.assertEqual(b.qc.execute("SELECT status FROM jobs").fetchone()[0], "skipped")
        self.assertEqual(b.active, {})

    def test_chat_is_not_left_busy_after_a_pause(self):
        import xiaoqi_generate as generate

        b = self.fake_bot()
        pending = Future()
        b.pool = SimpleNamespace(submit=lambda fn, *a: pending)
        queue.queue_job(b.qc, ROOM, "k1", "mention", "x", b.now)
        generate.dispatch(b)
        queue.cancel_pending(b.qc, "睡眠时段")  # 算到一半入睡
        pending.set_result("早")
        generate.collect(b)
        queue.queue_job(b.qc, ROOM, "k2", "mention", "y", b.now)
        generate.dispatch(b)
        self.assertEqual(len(b.active), 1)  # 醒来后同一个群还能接着生成

    def test_at_tag_without_quota_keeps_the_name_as_text(self):
        sent = []
        b = SimpleNamespace(wx=None, db=None)
        with patch.object(
            transport, "send_wechat_group", lambda wx, db, uid, t, **k: sent.append(t)
        ):
            sender._send_part(b, ROOM, "[[@小火]] 出来发图", "", False, [], transport.Batch())
        self.assertEqual(sent, ["@小火 出来发图"])

    def test_retired_setting_keys_do_not_stop_the_bot(self):
        settings.SETTINGS_FILE.write_text(
            json.dumps({**settings.DEFAULT, "max_sends_per_run": 5}), encoding="utf-8"
        )
        self.assertNotIn("max_sends_per_run", settings.load_settings())


if __name__ == "__main__":
    unittest.main()
