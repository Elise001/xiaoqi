"""g12：视觉识别的缓存/额度/并发、动图抽帧、隐私（照片不收表情库）、ffmpeg 路径、分享链接解析（全离线）。"""

from contextlib import closing
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from support import IsolatedCase  # noqa: E402

from PIL import Image  # noqa: E402

import xiaoqi_learning as learning  # noqa: E402
import xiaoqi_media as media  # noqa: E402
import xiaoqi_media_context as media_context  # noqa: E402
import xiaoqi_queue as queue  # noqa: E402
import xiaoqi_sharelink as sharelink  # noqa: E402
import xiaoqi_tools as tools  # noqa: E402
from xiaoqi_common import now_local  # noqa: E402

CHAT = "10000000002@chatroom"
XML_MD5 = "bc934a2ced2b70ee146e6a0245e9f988"


class FakeDB:
    """只有 get_message_row：新消息的通用行没有 server_id，得回读整行。"""

    def __init__(self, server_id=7311283913716393218):
        self.server_id = server_id

    def get_message_row(self, chat, local_id, local_type=None, shard=None):
        packed = b"\x12\x20" + ("%032x" % self.server_id).encode()[-32:]
        return {"server_id": self.server_id, "packed_info": packed, "local_type": local_type}


class Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.con = queue.queue_connection()
        self.addCleanup(self.con.close)
        self.photo = self.root / "photo.jpg"
        Image.new("RGB", (64, 48), (200, 30, 30)).save(self.photo)

    def settings(self, **kw):
        media.SETTINGS.write_text(json.dumps(kw), encoding="utf-8")

    def downloader(self, path, calls):
        class FakeDownloader:
            def __init__(self, db, save_dir=None):
                pass

            def download_image(self, chat, local_id, save_dir=None, shard=None):
                calls.append(local_id)
                return str(path)

            download_video = download_image

        return patch("wechatauto.media.MediaDownloader", FakeDownloader, create=True)


class CacheAndBudgetTests(Case):
    def test_second_sighting_hits_cache_before_download(self):
        calls = []
        msg = {"type": "图片", "local_id": 9, "content": "[图片]"}
        with (
            self.downloader(self.photo, calls),
            patch.object(media, "visual_answer", return_value="一只红色方块") as vision,
        ):
            first = media.cached_media_answer(FakeDB(), CHAT, msg, self.root, self.con)
            again = media.cached_media_answer(FakeDB(), CHAT, msg, self.root, self.con)
        self.assertEqual((first, again), ("一只红色方块", "一只红色方块"))
        self.assertEqual(calls, [9])  # 第二次连下载都没有
        vision.assert_called_once()
        keys = {r[0] for r in self.con.execute("SELECT md5 FROM media_vision")}
        self.assertIn("svr:7311283913716393218", keys)
        self.assertIn(media.file_md5(self.photo), keys)

    def test_quoted_image_uses_what_the_new_image_cached(self):
        calls = []
        with (
            self.downloader(self.photo, calls),
            patch.object(media, "visual_answer", return_value="红方块"),
        ):
            media.cached_media_answer(
                FakeDB(), CHAT, {"type": "图片", "local_id": 9}, self.root, self.con
            )
        ref = {"kind": "image", "md5": XML_MD5, "svrid": "7311283913716393218"}
        self.assertEqual(
            media_context.describe_quoted_media(None, self.con, CHAT, ref, self.root), "红方块"
        )

    def test_same_file_forwarded_elsewhere_skips_model(self):
        calls = []
        with (
            self.downloader(self.photo, calls),
            patch.object(media, "visual_answer", return_value="红方块") as vision,
        ):
            media.cached_media_answer(
                FakeDB(1), CHAT, {"type": "图片", "local_id": 1}, self.root, self.con
            )
            media.cached_media_answer(
                FakeDB(2), "other@chatroom", {"type": "图片", "local_id": 2}, self.root, self.con
            )
        self.assertEqual(len(calls), 2)
        vision.assert_called_once()

    def test_photo_budget_stops_model_calls(self):
        self.settings(photo_daily_budget=1)
        calls = []
        with (
            self.downloader(self.photo, calls),
            patch.object(media, "visual_answer", return_value="图"),
        ):
            media.cached_media_answer(
                FakeDB(1), CHAT, {"type": "图片", "local_id": 1}, self.root, self.con
            )
            other = self.root / "other.png"
            Image.new("RGB", (8, 8), "blue").save(other)
        with self.downloader(other, calls), patch.object(media, "visual_answer") as vision:
            with self.assertRaisesRegex(RuntimeError, "额度"):
                media.cached_media_answer(
                    FakeDB(2), CHAT, {"type": "图片", "local_id": 2}, self.root, self.con
                )
        vision.assert_not_called()

    def test_parallel_cap(self):
        self.settings(max_parallel=1, queue_wait_seconds=0)
        media._slots().acquire()
        try:
            with self.assertRaisesRegex(RuntimeError, "排队"):
                media._vision_call([{"type": "text", "text": "x"}])
        finally:
            media._slots().release()


class PrivacyTests(Case):
    def test_photo_is_described_never_collected(self):
        calls = []
        with (
            self.downloader(self.photo, calls),
            patch.object(media, "visual_answer", return_value="两个人在海边合影") as vision,
        ):
            media.cached_media_answer(
                FakeDB(), CHAT, {"type": "图片", "local_id": 3}, self.root, self.con
            )
        self.assertNotIn("keep", vision.call_args.kwargs["question"])
        with learning.connect() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM expressions").fetchone()[0], 0)

    def sticker_review(self, verdict):
        reply = json.dumps(
            {"description": "d", "keep": True, "label": "开心转圈", "meaning": "庆祝", **verdict}
        )
        with (
            patch.object(learning, "EXPRESSIONS", self.root / "expressions"),
            patch.object(media, "visual_answer", return_value=reply) as vision,
        ):
            payload = json.dumps({"path": str(self.photo), "md5": XML_MD5})
            learning.review_expression(payload)
            learning.review_expression(payload)
        # 引用这张表情（按 XML md5）能拿到描述
        ref = {"kind": "emoji", "md5": XML_MD5, "svrid": ""}
        self.assertTrue(media_context.describe_quoted_media(None, self.con, CHAT, ref, self.root))
        with learning.connect() as c:
            return c.execute("SELECT count(*) FROM expressions").fetchone()[0], vision.call_count

    def test_sticker_of_real_person_not_collected_and_not_rereviewed(self):
        self.assertEqual(self.sticker_review({"kind": "真人照片"}), (0, 1))

    def test_sticker_collected_once(self):
        self.assertEqual(self.sticker_review({"kind": "表情包"}), (1, 1))

    def test_save_command_refuses_screenshot(self):
        reply = json.dumps({"label": "聊天", "meaning": "x", "kind": "截图"})
        with patch.object(media, "visual_answer", return_value=reply):
            ok, msg = learning.save_image_as_expression(self.photo)
        self.assertFalse(ok)
        self.assertIn("隐私", msg)


class GifAndFfmpegTests(Case):
    def test_gif_goes_as_png_frames(self):
        gif = self.root / "anim.png"  # 微信缓存里动图常常不是 .gif 后缀
        frames = [Image.new("RGB", (900, 900), (i * 60, 0, 0)) for i in range(5)]
        frames[0].save(gif, save_all=True, append_images=frames[1:], duration=80, loop=0)
        with patch.object(media, "_vision_call", return_value="ok") as call:
            media.visual_answer(gif, "看看")
        images = [p for p in call.call_args.args[0] if p["type"] == "image_url"]
        self.assertEqual(len(images), 3)
        self.assertTrue(
            all(p["image_url"]["url"].startswith("data:image/png;base64,") for p in images)
        )

    def test_ffmpeg_resolution_order(self):
        bundled = self.root / "tools" / "ffmpeg-9.0.2-essentials_build" / "bin" / "ffmpeg.exe"
        bundled.parent.mkdir(parents=True)
        bundled.write_bytes(b"")
        with patch.object(media, "ROOT", self.root / "xiaoqi"):
            self.assertEqual(media.ffmpeg_path(), str(bundled))
            with patch.dict("os.environ", {"XIAOQI_FFMPEG": str(self.photo)}):
                self.assertEqual(media.ffmpeg_path(), str(self.photo))
        with (
            patch.object(media, "ROOT", self.root / "nowhere" / "xiaoqi"),
            patch("shutil.which", return_value=None),
        ):
            with self.assertRaisesRegex(RuntimeError, "ffmpeg"):
                media.ffmpeg_path()


class ShareLinkTests(Case):
    BILI_VIEW = {
        "code": 0,
        "data": {
            "title": "猫猫弹琴",
            "desc": "-",
            "duration": 125,
            "cid": 7,
            "pic": "https://i0.hdslb.com/c.jpg",
            "owner": {"name": "阿喵"},
        },
    }
    BILI_PLAY = {"code": 0, "data": {"durl": [{"url": "https://upos-sz.bilivideo.com/v.mp4"}]}}

    def test_find_link_in_text_and_card_xml(self):
        self.assertEqual(
            sharelink.find_link(
                "7.97 复制打开抖音，看看【猫】 https://v.douyin.com/iAbC12x/ 复制此链接"
            ),
            "https://v.douyin.com/iAbC12x/",
        )
        card = "<appmsg><title>猫猫</title><url>https://b23.tv/Xy12AbC</url></appmsg>"
        self.assertEqual(sharelink.find_link(card), "https://b23.tv/Xy12AbC")
        self.assertEqual(
            sharelink.find_link("看这个 https://www.bilibili.com/video/BV1GJ411x7h7?p=1"),
            "https://www.bilibili.com/video/BV1GJ411x7h7",
        )
        self.assertEqual(sharelink.find_link("https://example.com/video/BV1GJ411x7h7"), "")

    def test_short_link_must_land_on_platform(self):
        with patch.object(sharelink, "_location", return_value="https://evil.example/x"):
            with self.assertRaises(sharelink.Skip):
                sharelink.canonical("https://b23.tv/abc")
        with patch.object(
            sharelink, "_location", return_value="https://m.bilibili.com/video/BV1GJ411x7h7?s=1"
        ):
            self.assertEqual(
                sharelink.canonical("https://b23.tv/abc")[:2], ("bilibili", "BV1GJ411x7h7")
            )

    def run_describe(self, url="https://www.bilibili.com/video/BV1GJ411x7h7"):
        def fake_json(u, headers=None):
            return self.BILI_VIEW if "/view?" in u else self.BILI_PLAY

        def fake_frames(src, times, out_dir, headers=None):
            self.grabbed.append((src, times))
            frame = Path(out_dir) / "frame_00.jpg"
            Image.new("RGB", (8, 8)).save(frame)
            return [frame]

        with (
            patch.object(sharelink, "_get_json", side_effect=fake_json) as net,
            patch.object(media, "grab_frames", side_effect=fake_frames),
            patch.object(media, "_vision_call", return_value="一只猫在弹钢琴") as vision,
        ):
            text = sharelink.describe(url, self.con)
        return text, net.call_count, vision.call_count

    def test_bilibili_describe_is_cached(self):
        self.grabbed = []
        text, net, vision = self.run_describe()
        self.assertIn("【B站视频】《猫猫弹琴》", text)
        self.assertIn("一只猫在弹钢琴", text)
        self.assertEqual((net, vision), (2, 1))
        src, times = self.grabbed[0]
        self.assertEqual(src, "https://upos-sz.bilivideo.com/v.mp4")
        self.assertTrue(all(0 < t < 125 for t in times) and len(times) == 3)
        self.assertEqual(self.run_describe()[1:], (0, 0))

    def test_link_budget_gives_title_only(self):
        self.settings(link_daily_budget=0)
        self.grabbed = []
        text, _, vision = self.run_describe()
        self.assertTrue(text.startswith("【B站视频】") and "画面" not in text)
        self.assertEqual(vision, 0)

    def test_login_wall_is_skipped_quietly(self):
        with patch.object(sharelink, "_get_json", side_effect=sharelink.Skip("要登录")):
            self.assertEqual(
                sharelink.describe("https://m.weibo.cn/detail/5234367615996775", self.con), ""
            )

    def test_quote_of_card_and_job_path(self):
        raw = (
            "<msg><appmsg><title>这个好笑</title><refermsg><type>49</type><svrid>1</svrid>"
            "<content>&lt;appmsg&gt;&lt;url&gt;https://b23.tv/Xy12AbC&lt;/url&gt;&lt;/appmsg&gt;</content>"
            "</refermsg></appmsg></msg>"
        )
        ref = media_context.quote_media_ref(raw)
        self.assertEqual(ref, {"kind": "link", "url": "https://b23.tv/Xy12AbC"})
        with patch.object(sharelink, "describe", return_value="【B站视频】《x》") as d:
            self.assertEqual(
                media_context.describe_quoted_media(None, self.con, CHAT, ref, self.root),
                "【B站视频】《x》",
            )
        d.assert_called_once()


class NewMediaThreadTests(Case):
    def test_describe_new_media_saves_sender_context(self):
        calls = []
        now = now_local()
        with (
            self.downloader(self.photo, calls),
            patch.object(media, "visual_answer", return_value="红方块"),
        ):
            media_context.describe_new_media(
                FakeDB(), CHAT, {"type": "图片", "local_id": 5}, now, "k5", "wxid_a", "群"
            )
        with closing(queue.queue_connection()) as qc:
            self.assertEqual(
                qc.execute(
                    "SELECT description FROM media_memory_sender WHERE sender='wxid_a'"
                ).fetchone()[0],
                "红方块",
            )
            self.assertEqual(
                qc.execute("SELECT count(*) FROM media_vision").fetchone()[0] >= 2, True
            )


class ScreenshotTextTests(Case):
    def test_keeps_labelled_numbers_drops_bare_grid_counts(self):
        reply = "游戏截图，包裹界面。\n唤魂招募券：拥有数量：398\n金币：1333652\nx251\n x1096 \n398"
        with patch.object(media, "visual_answer", return_value=reply) as vision:
            text = learning.describe_image(self.photo)
        self.assertEqual(text, "游戏截图，包裹界面。\n唤魂招募券：拥有数量：398\n金币：1333652")
        self.assertIn("原样", vision.call_args.kwargs["question"])
        self.assertGreater(vision.call_args.kwargs["max_tokens"], 230)


class EmojiFetchTests(Case):
    def test_saves_under_emoji_md5(self):
        xml = '<emoji md5="%s" cdnurl="http://vweixinf.tc.qq.com/110/x" />' % XML_MD5

        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b"GIF89a" + b"\0" * 200

        with patch("urllib.request.urlopen", return_value=Resp()):
            path = tools.fetch_emoji(xml, self.root / "e")
        self.assertEqual(path.name, XML_MD5 + ".gif")


class FakeAPIError(Exception):
    """形状照 openai.APIStatusError：百炼兼容接口的错误码在 code，HTTP 状态在 status_code。"""

    def __init__(self, code, status=400):
        super().__init__(f"Error code: {status} - {{'error': {{'code': '{code}'}}}}")
        self.code, self.status_code = code, status


class VisionFailureTests(Case):
    """识图失败：连续三次给老大排一条提醒（同一原因一天一条），群里那张图当没看清。"""

    def client(self, *outcomes):
        outcomes = list(outcomes)

        def create(**kw):
            out = outcomes.pop(0)
            if isinstance(out, Exception):
                raise out
            msg = type("M", (), {"content": out})
            return type("R", (), {"choices": [type("C", (), {"message": msg})]})

        comp = type("Comp", (), {"create": staticmethod(create)})
        client = type("Cl", (), {"chat": type("Chat", (), {"completions": comp})})
        return patch.object(media, "_vision_client", lambda: client)

    def call(self, times=1):
        for _ in range(times):
            with self.assertRaises(Exception):
                media._vision_call([{"type": "text", "text": "x"}])

    def test_reasons(self):
        for ex, want in (
            (FakeAPIError("Arrearage"), "arrears"),
            (FakeAPIError("AllocationQuota.FreeTierOnly", 403), "quota"),
            (FakeAPIError("Throttling.RateQuota", 429), "quota"),
            (TimeoutError("Request timed out."), "timeout"),
            (FakeAPIError("InvalidApiKey", 401), "auth"),
            (FakeAPIError("InternalError", 500), "error"),
            (FakeAPIError("DataInspectionFailed"), ""),
        ):
            self.assertEqual(media.failure_reason(ex), want, ex)

    def test_alert_after_three_in_a_row_once_a_day(self):
        import xiaoqi_health as health

        arrears = FakeAPIError("Arrearage")
        timeout = TimeoutError("Request timed out.")
        con = health.connect()
        self.addCleanup(con.close)
        sent = []
        # 两次失败、一次成功（清零）、再两次失败：还不够连续三次
        with self.client(arrears, arrears, "ok", arrears, arrears):
            self.call(2)
            self.assertEqual(media._vision_call([{"type": "text", "text": "x"}]), "ok")
            self.call(2)
        self.assertFalse(health.deliver_one(con, sent.append))
        # 第三次、第四次：只排一条
        with self.client(arrears, arrears):
            self.call(2)
        self.assertTrue(health.deliver_one(con, sent.append))
        self.assertFalse(health.deliver_one(con, sent.append))
        self.assertEqual(len(sent), 1)
        self.assertIn("欠费", sent[0])
        self.assertIn("连续失败：3 次", sent[0])
        self.assertIn("当没看清", sent[0])
        # 同一天同一原因不再提醒；换了原因（超时）再提醒一次
        with self.client(arrears, arrears, arrears, timeout, timeout, timeout):
            self.call(6)
        self.assertTrue(health.deliver_one(con, sent.append))
        self.assertFalse(health.deliver_one(con, sent.append))
        self.assertIn("超时", sent[1])

    def test_failed_picture_is_unseen_not_described(self):
        now = now_local()
        with (
            self.downloader(self.photo, []),
            patch.object(media, "visual_answer", side_effect=FakeAPIError("Arrearage")),
        ):
            media_context.describe_new_media(
                FakeDB(), CHAT, {"type": "图片", "local_id": 5}, now, "k5", "wxid_a", "群"
            )
        with closing(queue.queue_connection()) as qc:
            seen = media_context.sender_vision(qc, CHAT, "wxid_a", now)
            # 不单独回这张图，也不缓存失败结果（下回能看了还会再看）
            self.assertIsNone(qc.execute("SELECT 1 FROM pending_media_sender").fetchone())
            self.assertIsNone(qc.execute("SELECT 1 FROM media_vision").fetchone())
        self.assertEqual(seen, "最近一张图片/视频的视觉内容：" + media_context.UNSEEN)

    def test_failed_quote_is_unseen(self):
        ref = json.dumps({"kind": "image", "md5": "ab", "svrid": "9"})
        with patch.object(media_context, "describe_quoted_media", side_effect=TimeoutError("x")):
            seen = media_context.quoted_vision(None, CHAT, "wxid_a", ref, now_local())
        self.assertEqual(seen, "被引用的图片的内容：" + media_context.UNSEEN)


if __name__ == "__main__":
    unittest.main()
