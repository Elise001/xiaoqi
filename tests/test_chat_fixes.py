"""10-31 聊天记录里查出的问题：存表情包漏认、裸「跳过」、漏写「心情:」的标签、群图连回。"""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_heart as heart
import xiaoqi_media_context as media_context
import xiaoqi_replies as replies
import xiaoqi_tools as tools
from xiaoqi_queue import queue_add, queue_connection

ROOM = "123@chatroom"
NOW = datetime(2026, 10, 31, 12, 0, tzinfo=timezone(timedelta(hours=8)))


class SaveStickerCommandTests(IsolatedCase):
    def test_collect_phrasings(self):
        for body in (
            "这张图你收进表情包里\n「引用 玉玉了：“[图片]”」",
            "这个表情收一下\n「引用 a：“[图片]”」",
        ):
            self.assertEqual(tools.save_command(body), (True, None), body)
        self.assertEqual(tools.save_command("帮我把这张加到表情包"), (True, None))
        self.assertEqual(tools.save_command("存进表情包 小猫"), (True, "小猫"))

    def test_received_is_not_collect(self):
        for body in ("收到表情包了吗", "表情收到了", "你收了表情包吗"):
            self.assertEqual(tools.save_command(body), (False, None), body)


class ReplyMarkerTests(IsolatedCase):
    def test_bare_skip(self):
        for text in ("跳过", "[跳过]", "（跳过）", "跳过。"):
            self.assertTrue(replies.SKIP_ONLY.fullmatch(text), text)
        self.assertFalse(replies.SKIP_ONLY.fullmatch("跳过这个话题吧"))

    def test_mood_tag_without_prefix(self):
        self.assertEqual(
            heart.strip_tag("我哪敢 听着呢\n[[无语:2]]"), ("我哪敢 听着呢", ("无语", 2))
        )
        self.assertEqual(heart.strip_tag("哈哈[[表情:1]]")[0], "哈哈[[表情:1]]")


class GroupMediaThrottleTests(IsolatedCase):
    def pending(self, qc, sender, n, seen):
        qc.execute(
            "INSERT INTO pending_media_sender(chat,sender,event_key,description,seen) VALUES (?,?,?,?,?)",
            # 有梗的图才考虑单独回（没梗的截图见 test_q3_pace）
            (ROOM, sender, f"img:{sender}:{n}", "表情包：猫说“今天也不想上班”", seen.isoformat()),
        )

    def test_one_image_reply_per_burst(self):
        with (
            closing(queue_connection()) as qc,
            patch.object(media_context.random, "random", lambda: 0.0),
        ):
            self.pending(qc, "wxid_a", 0, NOW - timedelta(seconds=30))
            self.assertEqual(len(media_context.flush_uncaptioned(qc, NOW)), 1)
            # 同一串里接着发的图（同一人、别人都算）不再单独回
            for n, sender in enumerate(("wxid_a", "wxid_b", "wxid_a"), 1):
                later = NOW + timedelta(seconds=30 * n)
                self.pending(qc, sender, n, later - timedelta(seconds=20))
                self.assertEqual(media_context.flush_uncaptioned(qc, later), [])
            later = NOW + timedelta(seconds=media_context.GROUP_MEDIA_GAP_SECONDS + 60)
            self.pending(qc, "wxid_b", 9, later - timedelta(seconds=20))
            self.assertEqual(len(media_context.flush_uncaptioned(qc, later)), 1)

    def test_private_images_always_answered(self):
        with (
            closing(queue_connection()) as qc,
            patch.object(media_context.random, "random", lambda: 0.99),
        ):
            queue_add(qc, "friend", "x", "media", "图", NOW)
            qc.execute(
                "INSERT INTO pending_media_sender(chat,sender,event_key,description,seen) VALUES (?,?,?,?,?)",
                ("friend", "friend", "img:1", "一张图", (NOW - timedelta(seconds=30)).isoformat()),
            )
            self.assertEqual(media_context.flush_uncaptioned(qc, NOW), [("friend", "friend")])
