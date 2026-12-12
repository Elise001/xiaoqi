"""o7：画图/改图的意图（真实聊天里的说法）、要视频只回一句、找底图、作品记账、引用图收表情包。全离线。"""

import json
from pathlib import Path
import time
from unittest.mock import patch

from PIL import Image

from support import IsolatedCase

import xiaoqi_media_gen as mg
import xiaoqi_tools as tools
import xiaoqi_wechat_db as wechat_db

ROOM = "10000000001@chatroom"


class FakeBailian:
    """顶替百炼：记下调用，画图返回假 URL。"""

    calls = []

    def __init__(self, *a, **k):
        pass

    def image(self, prompt, images=()):
        FakeBailian.calls.append(("image", prompt, [str(p) for p in images]))
        return "http://fake/result.png"


class Case(IsolatedCase):
    def setUp(self):
        super().setUp()
        FakeBailian.calls = []
        self.stack.enter_context(patch.object(mg, "Bailian", FakeBailian))
        self.n = 0

        def fake_download(url, suffix=".png"):
            self.n += 1
            out = mg.MEDIA_CACHE_DIR / f"out{self.n}{suffix}"
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"x")
            return out

        self.stack.enter_context(patch.object(mg, "download_file", fake_download))

    def seed(self, chat=ROOM, request="你坐在电脑前回我消息", age=0):
        path = mg.MEDIA_CACHE_DIR / f"seed-{chat}-{age}.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"png")
        mg._record(
            chat, "u", "m", request, "画她坐在电脑前", "", "",
            status="SUCCEEDED", local_path=str(path),
        )  # fmt: skip
        stamp = mg._now_str(time.time() - age)
        with mg._db() as c:
            c.execute(
                "UPDATE media_tasks SET created_at=?,updated_at=? WHERE local_path=?",
                (stamp, stamp, str(path)),
            )
        return path


class IntentTests(Case):
    def test_video_requests_are_recognised(self):
        # 视频不做了，但要认出来：不然「把这张做成5秒视频」会被当成改图
        self.seed()
        for text in (
            # 10-29 14:17 群里琴酒原话
            "老大: @大肥鱼 wxid_demo_owner:\n@大肥鱼 以你生成的图片为基础创作一段5秒短视频，自由发挥\n"
            "【对方在群里精准@了你本人 (大肥鱼)】",
            "生成一段短视频，以你刚生成的那张图片为基础",
            "生成一段短视频吧，以这张图片为基础，模仿真人在工位上的动作",
            "用刚才那张图做视频",
            "把这张做成5秒视频",
            "以这张图为基础做个视频",
            "让它动起来",
            "拍个视频：鲸鱼跃出水面",
            "做个视频 飞鸟掠过森林",
            "给我做个视频",
            "再来一段视频",
            "你能做视频吗",
        ):
            self.assertEqual(tuple(mg.detect(text, ROOM)), ("video", "", ""), text)

    def test_quoted_picture(self):
        for text, want in {
            # 10-30 23:39：引用了她自己的图说「继续生成一个5秒短视频，图中的你肆意做一些动作」
            "继续生成一个5秒短视频，图中的你肆意做一些动作": ("video", "", ""),
            "做成视频": ("video", "", ""),
            "让它动起来": ("video", "", ""),
            "把它改成黑白的": ("edit", "改成黑白的", "quote"),
            "给她加个墨镜": ("edit", "给她加个墨镜", "quote"),
            "换个背景，海边": ("edit", "换个背景，海边", "quote"),
            "照着这张画一张Q版的": ("edit", "画一张Q版的", "quote"),
        }.items():
            self.assertEqual(tuple(mg.detect(text, ROOM, quoted=True)), want, text)
        # 引用着图聊天、提问，不算
        for text in ("哈哈这张好笑", "这是改成什么了？", "收藏这张表情包", "这张你收进表情包里"):
            self.assertIsNone(mg.detect(text, ROOM, quoted=True), text)

    def test_text_to_image(self):
        for text, want in {
            "画一只可爱的小猫咪": ("image", "可爱的小猫咪"),
            "大肥鱼帮我画张深海鲸鱼": ("image", "深海鲸鱼"),
            "@大肥鱼 生成一张图片，你坐在电脑前回消息": ("image", "你坐在电脑前回消息"),
            "你能帮我画只戴墨镜的猫吗": ("image", "戴墨镜的猫"),
        }.items():
            got = mg.detect(text, ROOM)
            self.assertEqual((got.action, got.prompt, got.base), (*want, ""), text)
        for text in (
            "你会画画吗",
            "视频呢",
            "我在拍视频",
            "视频我看了",
            "视频我这真做不了",
            "画面太糊了",
            "画风不错",
            "来张动图",
            "做个总结",
            "今天天气怎么样",
        ):
            self.assertIsNone(mg.detect(text, ROOM), text)

    def test_follow_ups_on_her_last_work(self):
        img = self.seed()
        self.assertEqual(tuple(mg.detect("没有哦，再发一次", ROOM)), ("resend", str(img), ""))
        self.assertEqual(tuple(mg.detect("图呢？", ROOM)), ("resend", str(img), ""))
        self.assertEqual(mg.detect("再来一张", ROOM).action, "redo")
        self.assertEqual(mg.detect("换个风格", ROOM)[::2], ("edit", "mine"))
        for text in (
            "把背景换成白天",
            "加上一只软萌小猫咪",
            "不对，你没带着自身的形象，你的形象应该是可爱小女孩，参考小红书上的网红deepseek形象",
        ):
            self.assertEqual(tuple(mg.detect(text, ROOM)), ("edit", text, "mine"), text)
        for text in ("不对，今天星期三", "哈哈今天去吃火锅", "我把群名改成三幻了"):
            self.assertIsNone(mg.detect(text, ROOM), text)
        # 别的会话、半小时以前的不接着改
        self.assertIsNone(mg.detect("把背景换成白天", "other"))
        self.assertIsNone(mg.detect("再发一次", "other"))

    def test_old_video_rows_are_not_her_work(self):
        # 线上库里还有删视频前的 video 行：重发、作品记账都不认
        clip = mg.MEDIA_CACHE_DIR / "old.mp4"
        clip.parent.mkdir(parents=True, exist_ok=True)
        clip.write_bytes(b"mp4")
        now = mg._now_str()
        with mg._db() as c:
            c.execute(
                "INSERT INTO media_tasks(model,media_type,chat,user_id,prompt,status,local_path,"
                "created_at,updated_at) VALUES ('wan2.7-i2v','video',?,'u','p','SUCCEEDED',?,?,?)",
                (ROOM, str(clip), now, now),
            )
        self.assertIsNone(mg.latest_work(ROOM))
        self.assertIsNone(mg.detect("再发一次", ROOM))
        self.assertIsNone(mg.work_note(clip))


class CommandTests(Case):
    def quoted(self, kind="image"):
        q = self.root / "quoted.png"
        Image.new("RGB", (300, 300), "blue").save(q)
        self.stack.enter_context(patch.object(tools, "chat_image", lambda chat, ref: q))
        return q, json.dumps({"kind": kind, "md5": "ab", "svrid": "42"})

    def test_video_request_gets_one_line(self):
        _, ref = self.quoted()
        for text, quote in (
            ("做成视频，让她挥挥手\n「引用 玉玉了：“[图片]”」", ref),
            ("拍个视频：鲸鱼跃出水面", None),
            ("让它动起来", None),
        ):
            self.assertEqual(mg.command(ROOM, "wxid_owner", text, quote=quote), mg.NO_VIDEO, text)
        self.assertEqual(FakeBailian.calls, [])

    def test_edit_quoted_picture(self):
        q, ref = self.quoted()
        reply = mg.command(ROOM, "u", "给她加个墨镜\n「引用 大肥鱼：“[图片]”」", quote=ref)
        self.assertIn("[[image:", reply)
        kind, prompt, images = FakeBailian.calls[0]
        self.assertEqual((kind, images), ("image", [str(q)]))
        # 引用的是她自己的图：「她/你」就是图里的女孩
        out = reply.rsplit("[[image:", 1)[1].rstrip("]")
        self.assertEqual(mg.work_note(out), "[我改了一张图：我自己发的那张图，给她加个墨镜]")

    def test_text_to_image_carries_her_look(self):
        reply = mg.command(ROOM, "u", "生成一张图片，你坐在电脑前回消息")
        self.assertIn("[[image:", reply)
        self.assertIn("小鲸鱼", FakeBailian.calls[0][1])
        out = reply.rsplit("[[image:", 1)[1].rstrip("]")
        self.assertEqual(mg.work_note(out), "[我画了一张图：我坐在电脑前回消息]")
        # 再来一张：同一个要求再画
        mg.command(ROOM, "u", "再来一张")
        self.assertEqual(FakeBailian.calls[1][1], FakeBailian.calls[0][1])

    def test_no_picture_to_edit(self):
        self.assertIn("哪张", mg.command(ROOM, "u", "把这张背景换成海边"))
        self.assertEqual(FakeBailian.calls, [])

    def test_api_errors_stay_in_logs(self):
        class Blocked(FakeBailian):
            def image(self, prompt, images=()):
                raise mg.MediaError(
                    "DataInspectionFailed", "Input data may contain inappropriate content."
                )

        with patch.object(mg, "Bailian", Blocked):
            reply = mg.command(ROOM, "u", "画一只橘猫")
        self.assertIn("审", reply)
        self.assertNotIn("Inspection", reply)

    def test_switch_off(self):
        mg.SETTINGS_PATH.write_text(json.dumps({"enable_image_gen": False}), encoding="utf-8")
        self.assertIsNone(mg.command(ROOM, "u", "画一只橘猫"))
        self.assertEqual(FakeBailian.calls, [])


class FakeDB:
    """形状照 wechatauto：get_messages 的通用行没有 server_id，只有 get_image_rows 才有。"""

    def __init__(self, messages=(), images=()):
        self.messages, self.images = list(messages), list(images)

    def get_messages(self, chat, limit=20):
        return self.messages[:limit]

    def get_image_rows(self, chat, limit=300):
        return self.images[:limit]


class QuotedStickerTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.gif = self.root / "q.gif"
        frames = [Image.new("RGB", (40, 40), (i * 80, 20, 200)) for i in range(3)]
        frames[0].save(self.gif, save_all=True, append_images=frames[1:], duration=100, loop=0)
        test = self

        def fake_save(path, custom_label=None):
            assert Path(path).is_file()
            return True, f"收好了 {custom_label or ''}"

        self.stack.enter_context(patch("xiaoqi_learning.save_image_as_expression", fake_save))

        class Downloader:
            def __init__(self, db, save_dir=None):
                pass

            def download_image(self, chat, local_id, save_dir=None, tier=None, shard=None):
                test.downloads.append((local_id, shard, tier))
                return str(test.gif) if local_id in test.ready else None

        self.downloads, self.ready = [], {7}
        self.stack.enter_context(patch("wechatauto.media.MediaDownloader", Downloader, create=True))

    def test_quote_found_by_server_id(self):
        # 10-31 22:00：琴酒「@大肥鱼 收藏这张表情包」引用玉玉了 21:09 发的图（svrid 对得上 get_image_rows 的 server_id）
        db = FakeDB(
            images=[
                {"local_id": 9, "server_id": 1, "shard": "s"},
                {"local_id": 7, "server_id": 4284390166069160598, "shard": "s0"},
            ]
        )
        quote = json.dumps({"kind": "image", "md5": "308e8e4b", "svrid": "4284390166069160598"})
        with patch.object(wechat_db, "current", return_value=db):
            reply = tools.text_command(
                ROOM,
                "收藏这张表情包\n「引用 玉玉了：“[图片]”」",
                private=False,
                sender="owner",
                quote=quote,
            )
        self.assertEqual(reply, "收好了 ")
        self.assertEqual(self.downloads, [(7, "s0", "full")])

    def test_resend_within_two_minutes_is_saved(self):
        db = FakeDB(images=[{"local_id": 5, "server_id": 99, "shard": "s"}])  # 本机没有这张的原图
        quote = {"kind": "image", "svrid": "99"}
        with patch.object(wechat_db, "current", return_value=db):
            reply = tools.text_command(
                ROOM, "存进表情包 玉玉\n「引用 a：“[图片]”」", False, "owner", quote
            )
            self.assertIn("两分钟内再发一次", reply)
            # 别人发的图不算；他本人重发的那张直接排一条收表情包
            self.assertIsNone(tools.pending_save(ROOM, "someone", {"type": "3", "local_id": 7}))
            ref = tools.pending_save(ROOM, "owner", {"type": "3", "local_id": 7, "shard": "s1"})
            self.assertEqual(ref, {"kind": "image", "local_id": 7, "shard": "s1", "name": "玉玉"})
            self.assertIsNone(tools.pending_save(ROOM, "owner", {"type": "3", "local_id": 7}))
            reply = tools.text_command(ROOM, "收进表情包", False, "owner", ref)
        self.assertEqual(reply, "收好了 玉玉")

    def test_pending_expires(self):
        tools._pending_save[(ROOM, "owner")] = (time.monotonic() - 1, None)
        self.assertIsNone(tools.pending_save(ROOM, "owner", {"type": "3", "local_id": 7}))

    def test_newest_when_not_quoted(self):
        db = FakeDB(
            messages=[
                {"type": "3", "local_id": 7, "sort_seq": 2, "shard": "s"},
                {"type": "1", "local_id": 8, "sort_seq": 1},
            ]
        )
        with patch.object(wechat_db, "current", return_value=db):
            self.assertEqual(tools.text_command(ROOM, "存表情包", False, "owner"), "收好了 ")


class PayloadTests(IsolatedCase):
    """请求体照百炼文档（万相 2.7）：改图的格式 11-01 真调用跑通过，这里钉住别改坏。"""

    def setUp(self):
        super().setUp()
        self.sent = []
        test = self

        class Resp:
            def __init__(self, body):
                self.body = body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self.body).encode()

        def urlopen(req, timeout=None):
            test.sent.append((req.full_url, dict(req.header_items()), json.loads(req.data)))
            return Resp(
                {"output": {"choices": [{"message": {"content": [{"image": "http://r.png"}]}}]}}
            )

        self.stack.enter_context(patch("urllib.request.urlopen", urlopen))
        self.img = self.root / "a.png"
        Image.new("RGBA", (200, 100), (0, 0, 255, 128)).save(self.img)

    def test_bodies(self):
        b = mg.Bailian("k")
        self.assertEqual(b.image("给她戴帽子", [self.img]), "http://r.png")
        ((_, _, edit),) = self.sent
        self.assertEqual(edit["model"], "wan2.7-image")
        first, text = edit["input"]["messages"][0]["content"]
        self.assertTrue(first["image"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(text, {"text": "给她戴帽子"})
        # 透明、太小的图：去透明通道、短边放大到 240（接口下限）
        from base64 import b64decode
        import io

        with Image.open(io.BytesIO(b64decode(first["image"].split(",", 1)[1]))) as im:
            self.assertEqual((im.mode, min(im.size)), ("RGB", 240))
