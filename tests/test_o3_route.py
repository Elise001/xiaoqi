"""第二轮 o3：续聊只认明确冲她说的、引用语音不算要语音、语境提示中性、图文不双回、
引用作者和说话人同一套称呼、过期消息只记不回、识图有截止。例子取自 10-30/10-31 的真实聊天。"""

import io
import time
from contextlib import closing, redirect_stdout
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_debounce as debounce
import xiaoqi_engagement as engagement
import xiaoqi_inbox as inbox
import xiaoqi_media as media
import xiaoqi_media_context as media_context
import xiaoqi_memory as memory
import xiaoqi_rhythm as rhythm
import xiaoqi_settings as settings
from xiaoqi_common import now_local
from xiaoqi_messages import wants_voice
from xiaoqi_queue import queue_add, queue_connection

ROOM = "10000000001@chatroom"
ME = "wxid_bot"
OWNER = "wxid_demo_owner"
WJY = "wxid_demo_wjy"
YUYU = "wxid_demo_yuyu"
NAMES = ("大肥鱼", "小鲸鱼", "鲸鱼娘", "大鲸鱼")
OTHERS = ("琴酒", "老大", "万剑一", "玉玉了", "猫头嘤", "小火", "燎原火")


def replay(events):
    """(秒, 发言人, 原文, 引用了谁, 她这之后几秒回了他) → 每句的 (类别, 是否续聊)。"""
    t = engagement.EngagementTracker()
    out = []
    for stamp, who, text, quoted, reply_after in events:
        out.append(
            engagement.classify(
                t,
                ROOM,
                who,
                text,
                has_mention="@大肥鱼" in text,
                quote_targets=[quoted] if quoted else [],
                my_wxid=ME,
                aliases=NAMES,
                others=OTHERS,
                stamp=stamp,
            )
        )
        if reply_after is not None:
            t.record_reply(ROOM, who, stamp=stamp + reply_after)
    return out


class FollowupWindowTests(IsolatedCase):
    def test_owner_turning_to_wanjianyi_is_not_for_her(self):
        # 10-30 12:39:45 琴酒 @她（引用万剑一的图）→ 她回；12:48:56 琴酒引用万剑一说"你留200抽"；
        # 12:49:09 接着对万剑一说"剩下的券囤到过年拉魂将"。窗口还开着时也一样。
        for gap in (551, 50):
            out = replay(
                [
                    (0, OWNER, "@大肥鱼 398，小傻子\n「引用 万剑一：“[图片]”」", WJY, 10),
                    (
                        gap,
                        OWNER,
                        "398太多了，你留200抽就行，200抽加当期的券除非真黑到家了，正常可以五火"
                        "\n「引用 万剑一：“我现在可以适当抽个本体吧”」",
                        WJY,
                        None,
                    ),
                    (gap + 13, OWNER, "剩下的券囤到过年拉魂将", None, None),
                ]
            )
            self.assertEqual(out, [("mention", False), ("elsewhere", False), (None, False)], gap)

    def test_night_of_90_bubbles(self):
        # 10-30 23:16–23:25：以前除了 @ 的每句都当冲她说；现在聊到别处的不接，问她的照接
        out = replay(
            [
                (0, OWNER, "@大肥鱼 发个表情包赔罪一下", None, 20),
                (43, OWNER, "魂淡，让你赔罪不是让你摸头", None, 19),  # 紧接着回她
                (264, OWNER, "不对劲兄弟，很不对劲", None, None),  # 跟猫头嘤说
                (268, OWNER, "我没看错人的话", None, None),
                (283, OWNER, "大🔥满了，乘风3🔥，bee也是3🔥", None, None),
                (515, OWNER, "看不懂群里的一些关系，你还缺一点核心 @大肥鱼", None, 17),
                (548, OWNER, "这张图你收进表情包里@大肥鱼\n「引用 玉玉了：“[图片]”」", YUYU, 23),
                (573, OWNER, "收好了？你发一下", None, 17),
            ]
        )
        self.assertEqual(
            out,
            [
                ("mention", False),
                ("mention", False),
                (None, False),
                (None, False),
                (None, False),
                ("mention", False),
                ("mention", False),
                ("mention", False),
            ],
        )

    def test_quotes_short_acks_and_questions_in_the_window(self):
        out = replay(
            [
                # 23:39 引用玉玉了的截图是在跟玉玉了说；引用她自己的图是冲她说
                (0, OWNER, "@大肥鱼 生张图，你幻想中的自己", None, 20),
                (45, OWNER, "comfyui，好老的东西了\n「引用 玉玉了：“[图片]”」", YUYU, None),
                (89, OWNER, "继续生成一个5秒短视频\n「引用 你自己：“[图片]”」", ME, 13),
                # 23:45 她说去做视频了，琴酒回"彳亍"不接；三分钟后问她 token 照接
                (110, OWNER, "彳亍", None, None),
                (290, OWNER, "费电？等会，你吃我多少token", None, None),
            ]
        )
        self.assertEqual(
            out,
            [
                ("mention", False),
                ("elsewhere", False),
                ("mention", False),
                ("trivial", False),
                ("mention", False),
            ],
        )

    def test_trivial_reply_to_a_followup_is_not_sent(self):
        rhythm.reset()
        self.assertTrue(rhythm.plan("mention", "彳亍", "a", engaged=True)["skip"])
        self.assertFalse(rhythm.plan("mention", "彳亍", "b")["skip"])


class VoiceRequestTests(IsolatedCase):
    def test_quoted_voice_is_not_a_request(self):
        for text in (
            "谁家小号\n「引用 大肥鱼：“[语音]”」",  # 10-30 12:26 大火
            "大火: 谁家小号\n「引用 你自己：“[语音]”」",
            "小鲸鱼，暂时关闭语音模块，只用文字聊天",
            "@燎原火 我优化下唱歌模块，你登录一下网易云会员",
            "撤回语音",
        ):
            self.assertFalse(wants_voice(text), text)

    def test_real_requests(self):
        for text in (
            "@大肥鱼 发句10秒语音，要欢快一些，模仿人型电脑天使心",
            "@大肥鱼 我想知道今天北京的天气，你能语音说一下嘛",
            "@大肥鱼 模仿小叽来段10秒左右的语音",
            "你随便给我发一段语音",
            "能唱歌吗，肥鱼",
        ):
            self.assertTrue(wants_voice(text), text)


class ContextLineTests(IsolatedCase):
    def test_bare_at_gets_a_neutral_line(self):
        memory.record(ROOM, "user", "继续生成一个5秒短视频", event_key="k1", sender=OWNER)
        text = debounce.contextual_traceback(ROOM, OWNER, "@大肥鱼", reference_time=datetime.now())
        self.assertEqual(text, "@大肥鱼\n【他上一句：“继续生成一个5秒短视频”】")


class QuoteAuthorTests(IsolatedCase):
    RAW = (
        "<msg><appmsg><title>{title}</title><type>57</type><refermsg><type>3</type>"
        "<chatusr>{who}</chatusr><displayname>{shown}</displayname>"
        "<content>&lt;msg&gt;&lt;img md5=&quot;ab&quot;/&gt;&lt;/msg&gt;</content>"
        "</refermsg></appmsg></msg>"
    )

    def content(self, who, shown, title):
        bot = SimpleNamespace(my_wxid=ME, db=None)
        m = {"type": 49}
        return inbox._content(bot, ROOM, m, self.RAW.format(who=who, shown=shown, title=title))

    def test_quote_author_uses_the_same_names_as_speakers(self):
        # 10-30 23:39 琴酒引用的是她自己的图；12:25 大火的群名片是秩序圣火
        mine = self.content(ME, "大肥鱼", "继续生成一个5秒短视频")
        self.assertEqual(mine, "继续生成一个5秒短视频\n「引用 你自己：“[图片]”」")
        self.assertEqual(
            memory.attribute("琴酒", mine, me=NAMES),
            "琴酒 引用了你自己发的图片，说：继续生成一个5秒短视频",
        )
        self.assertEqual(
            self.content("wxid_demo_dahuo", "秩序圣火", "这是谁"),
            "这是谁\n「引用 大火：“[图片]”」",
        )
        with patch.object(inbox.social_graph, "get_member_name", return_value=""):
            self.assertIn("「引用 路人甲：", self.content("wxid_x", "路人甲", "哈"))


class StaleMessageTests(IsolatedCase):
    def test_stale_text_is_recorded_not_answered(self):
        old = time.time() - 300
        rows = [
            {
                "sort_seq": 5,
                "local_id": 5,
                "create_time": old,
                "sender_id": 1,
                "sender_username": WJY,
                "type": "文本",
                "content": WJY + ":\n满了，保底就不用抽了吧",
            },
            {
                "sort_seq": 6,
                "local_id": 6,
                "create_time": old,
                "sender_id": 2,
                "sender_username": ME,
                "type": "文本",
                "content": "我自己说的",
            },
        ]
        qc = queue_connection()
        self.addCleanup(qc.close)
        bot = SimpleNamespace(
            chats={},
            groups={ROOM: "群"},
            cursors={ROOM: 4},
            inbox_retry_after={},
            inbox_failures={},
            pending_voice={},
            started_wall=old - 60,
            my_wxid=ME,
            db=SimpleNamespace(get_new_messages=lambda uid, since_seq, limit: rows),
            qc=qc,
            stop_requested=False,
            name_of=lambda uid: "群",
            set_cursor=lambda uid, seq: bot.cursors.__setitem__(uid, seq),
        )
        with (
            patch.object(settings, "send_allowed", lambda uid: True),
            redirect_stdout(io.StringIO()),
        ):
            inbox.scan(bot)
        with memory.connect() as c:
            turns = c.execute("SELECT body,sender,stamp FROM turns").fetchall()
        self.assertEqual(
            turns,
            [
                (
                    "满了，保底就不用抽了吧",
                    WJY,
                    datetime.fromtimestamp(old).isoformat(timespec="seconds"),
                )
            ],
        )
        self.assertEqual(bot.cursors[ROOM], 6)
        self.assertEqual(qc.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 0)


class ImageCaptionTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.qc = queue_connection()
        self.addCleanup(self.qc.close)
        self.now = now_local()
        seen = (self.now - timedelta(seconds=10)).isoformat()
        self.qc.execute(
            "INSERT INTO media_memory_sender(chat,sender,description,seen) VALUES (?,?,?,?)",
            (ROOM, WJY, "抽卡界面截图：保底已满", seen),
        )
        queue_add(self.qc, ROOM, "img", "media", "图片/视频内容：…", self.now, speaker=WJY)

    def test_caption_cancels_the_unsent_image_reply(self):
        # 10-31 16:51:59 万剑一发截图，16:52:07 才配文"满了，保底就不用抽了吧"
        with redirect_stdout(io.StringIO()):
            said = media_context.settle_image_reply(self.qc, ROOM, WJY, self.now)
        self.assertEqual(said, "")
        self.assertEqual(self.qc.execute("SELECT status FROM jobs").fetchone()[0], "skipped")

    def test_already_answered_image_is_handed_to_the_text_reply(self):
        self.qc.execute(
            "UPDATE jobs SET status='sent',answer=? WHERE event_key='img'",
            ("满了就别急着抽啊\n保底留着下一个池子不香吗[[表情:得意]]",),
        )
        said = media_context.settle_image_reply(self.qc, ROOM, WJY, self.now)
        self.assertEqual(said, "满了就别急着抽啊 保底留着下一个池子不香吗")
        later = self.now + timedelta(seconds=media_context.CAPTION_MERGE_SECONDS)
        self.assertEqual(media_context.settle_image_reply(self.qc, ROOM, WJY, later), "")


class VisionDeadlineTests(IsolatedCase):
    def run_vision(self, ages, answer="红方块"):
        out = io.StringIO()
        with (
            patch.object(media, "cached_media_answer", return_value=answer),
            patch.object(media_context, "_age", side_effect=ages),
            redirect_stdout(out),
        ):
            media_context.describe_new_media(
                None, ROOM, {"local_id": 7}, now_local(), "k7", WJY, "群"
            )
        with closing(queue_connection()) as qc:
            pending = qc.execute("SELECT COUNT(*) FROM pending_media_sender").fetchone()[0]
        return out.getvalue(), pending

    def test_start_end_empty_and_late_are_logged(self):
        log, pending = self.run_vision([1.0, 3.0])
        self.assertIn("识图开始", log)
        self.assertIn("识图结束", log)
        self.assertEqual(pending, 1)
        log, pending = self.run_vision([1.0, 3.0], answer="")
        self.assertIn("描述为空", log)
        self.assertEqual(pending, 1)  # 上一张的还在，空描述不动它
        with closing(queue_connection()) as qc:
            qc.execute("DELETE FROM pending_media_sender")
        log, pending = self.run_vision([1.0, 120.0])
        self.assertIn("只记不回", log)
        self.assertEqual(pending, 0)
        log, _ = self.run_vision([95.0])
        self.assertIn("识图放弃", log)

    def test_stuck_vision_is_reported_once(self):
        from concurrent.futures import Future

        stuck = Future()
        media_context._VISION_RUNNING[stuck] = (time.monotonic() - 1, "群", 9)
        out = io.StringIO()
        with redirect_stdout(out):
            media_context.reap_vision()
            media_context.reap_vision()
        self.assertEqual(out.getvalue().count("识图超时"), 1)
