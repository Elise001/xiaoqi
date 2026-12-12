"""g3：表情包挑选/去重、polish 标签位置、配图文案、存表情包链路（全离线、全临时目录）。"""

from collections import Counter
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
import xiaoqi_media_gen as mg  # noqa: E402
import xiaoqi_style as style  # noqa: E402

# 取自真实表情库的名字/用途（文件用假的）
LIBRARY = [
    ("敲碗大肥鱼", "敲铁盆/敲碗卖萌/求投喂/干饭/抗议的动态表情", ".gif"),
    ("大肥鱼一切都好", "强装镇定、假装没事、一切尽在掌握", ".gif"),
    ("大肥鱼吃·爆米花", "吃瓜、看戏、看热闹", ".gif"),
    ("大肥鱼笑·指", "指着笑、笑死、嘲笑、哈哈哈", ".gif"),
    ("大肥鱼哭", "哭哭、委屈、难过", ".gif"),
    ("大肥鱼害羞", "害羞、被夸了、不好意思", ".gif"),
    ("大肥鱼睡觉·普通", "睡觉、晚安、困了", ".gif"),
    ("大肥鱼问号", "问号、疑惑、啊？、没听懂", ".gif"),
    ("大肥鱼点赞", "点赞、好评、厉害、干得漂亮", ".gif"),
    ("大肥鱼要米", "要饭、讨米、求投喂、饿了", ".gif"),
    ("大肥鱼生气", "生气、炸毛、哼", ".gif"),
    ("大肥鱼跳舞", "跳舞、开心、庆祝", ".gif"),
    ("笑到打滚", "笑死我了", ".png"),
    ("无语", "无语到不想说话", ".png"),
    ("喝奶茶", "摸鱼、享受一下", ".png"),
    ("吃鲸", "吃东西、被投喂", ".png"),
    ("得加钱", "开玩笑要报酬", ".png"),
    ("晚安", "睡前道别", ".png"),
]


class StickerCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.tmp = self.root
        self.expr = (
            learning.EXPRESSIONS
        )  # IsolatedCase 已指到临时目录；表情库目录是运行数据，这里自己建
        self.expr.mkdir(parents=True, exist_ok=True)
        style._LAST_STICKER.clear()
        self.ids = {}
        with learning.connect() as c:
            for n, (label, meaning, suffix) in enumerate(LIBRARY, start=1):
                p = self.expr / f"e{n}{suffix}"
                p.write_bytes(b"x")
                c.execute(
                    "INSERT INTO expressions(id,digest,fingerprint,label,meaning,path,created,uses)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (n, f"d{n}", "0x0", label, meaning, str(p), 1000.0 + n, 0),
                )
                self.ids[label] = n
        self.gifs = {n for n, (_, _, s) in enumerate(LIBRARY, start=1) if s == ".gif"}

    @staticmethod
    def sticker_of(out):
        tail = out.rsplit("[[表情:", 1)
        return int(tail[1].rstrip("]")) if len(tail) == 2 else None


class SelectionTests(StickerCase):
    def test_model_insisting_on_one_sticker_still_varies(self):
        # 10-29：模型连着六次写「敲碗大肥鱼」
        sent = []
        for _ in range(40):
            out = style.polish("[[表情:敲碗大肥鱼]]", "mention", chat="room", incoming="发张gif图")
            sent.append(self.sticker_of(out))
        self.assertTrue(all(sent))
        self.assertTrue(set(sent) <= self.gifs)
        for i in range(len(sent)):
            self.assertNotIn(sent[i], sent[max(0, i - 4) : i], f"第{i}张重复了最近的")
        self.assertGreaterEqual(len(set(sent)), 10)
        self.assertLessEqual(sent.count(self.ids["敲碗大肥鱼"]), 6)

    def test_distribution_over_many_requests(self):
        counts = Counter(
            learning.choose_expressions("", "", k=1, gif=True, any_ok=True)[0][0]
            for _ in range(600)
        )
        self.assertEqual(set(counts), self.gifs)
        self.assertLess(max(counts.values()), 600 * 0.25)

    def test_unused_request_excludes_everything_sent_here(self):
        for label in ("敲碗大肥鱼", "大肥鱼哭", "大肥鱼点赞"):
            learning.note_expression("room", self.ids[label])
        learning.note_expression("other", self.ids["大肥鱼跳舞"])
        used = {self.ids[x] for x in ("敲碗大肥鱼", "大肥鱼哭", "大肥鱼点赞")}
        for q in ("大肥鱼，发张没用过的gif图", "@大肥鱼 发张新的表情包"):
            req = learning.sticker_request(q, "room")
            self.assertTrue(req["fresh"])
            for _ in range(50):
                out = style.polish(
                    "考我库存是吧\n[[表情:敲碗大肥鱼]]", "mention", chat="room", incoming=q
                )
                self.assertNotIn(self.sticker_of(out), used)
                # 别把这次的也算进「用过的」干扰下一轮断言
                with learning.connect() as c:
                    c.execute(
                        "DELETE FROM expression_sends WHERE rowid=(SELECT MAX(rowid) FROM expression_sends)"
                    )

    def test_gif_request_never_gets_png(self):
        self.assertEqual(learning.sticker_request("随便发个GIF图"), {"gif": True, "fresh": False})
        self.assertTrue(learning.sticker_request("把你藏起来的gif图发出来")["gif"])
        for _ in range(30):
            out = style.polish("给你\n[[表情:笑到打滚]]", "mention", chat="r", incoming="发张gif图")
            self.assertIn(self.sticker_of(out), self.gifs)
        for pick in learning.choose_expressions("开心", "r", k=5, gif=True, any_ok=True):
            self.assertTrue(pick[3].endswith(".gif"))

    def test_change_one_after_a_gif_stays_gif_and_new(self):
        learning.note_expression("room", self.ids["敲碗大肥鱼"])
        self.assertEqual(learning.sticker_request("换一张", "room"), {"gif": True, "fresh": True})
        self.assertIsNone(learning.sticker_request("换一张", "empty-room"))
        out = style.polish("换了换了\n[[表情:吃鲸]]", "mention", chat="room", incoming="换一张")
        self.assertIn(self.sticker_of(out), self.gifs - {self.ids["敲碗大肥鱼"]})

    def test_relevance_beats_random(self):
        picks = Counter(
            learning.choose_expressions("", "", moods="笑死", min_score=5)[0][1] for _ in range(100)
        )
        self.assertLessEqual(set(picks), {"大肥鱼笑·指", "笑到打滚"})

    def test_requested_sticker_added_when_model_forgot(self):
        out = learning.ensure_requested_expression("来了", "大肥鱼，发张gif图")
        self.assertIn(self.sticker_of(out), self.gifs)
        self.assertEqual(learning.ensure_requested_expression("好", "别发表情包了"), "好")

    def test_prompt_context_has_no_first_item_bias_or_memes(self):
        ctx = learning.expression_context("把你藏起来的gif图发出来", chat="room")
        self.assertIn("带1个[[表情:编号]]", ctx)
        self.assertNotIn("优先", ctx)
        # 平时闲聊里只有真贴题的才列
        self.assertEqual(learning.expression_context("两天吃我3亿token", chat="room"), "")
        self.assertIn("吃瓜", learning.expression_context("我先吃瓜看戏", chat="room"))


class PolishTests(StickerCase):
    def test_at_tag_stays_at_line_start(self):
        out = style.polish(
            "[[@小火]] 你要先点歌名\n[[表情:无语]]", "mention", chat="g", incoming=""
        )
        self.assertTrue(out.startswith("[[@小火]] 你要先点歌名"), out)
        self.assertTrue(out.endswith("]]") and "[[表情:" in out.splitlines()[-1])

    def test_owner_rewrite_does_not_touch_tags(self):
        out = style.polish("[[@老大]] 老大你看这个", "mention", chat="g", speaker_is_owner=True)
        self.assertTrue(out.startswith("[[@老大]]"), out)

    def test_voice_keeps_tags_in_place_and_drops_sticker(self):
        out = style.polish("先 [[@小火]] 再说 [[表情:无语]]", "mention", voice=True)
        self.assertEqual(out, "先 [[@小火]] 再说")

    def test_no_auto_sticker_when_user_is_annoyed(self):
        with patch("random.random", return_value=0.0):
            out = style.polish(
                "这语气 听着像刚救了条鱼还在抱怨 [笑哭]",
                "ambient",
                chat="g",
                incoming="是不是傻，我给她关了你们怎么@",
            )
        self.assertNotIn("[[表情", out)

    def test_auto_sticker_needs_a_real_match(self):
        with patch("random.random", return_value=0.0):
            out = style.polish("哈哈哈笑死", "mention", chat="g1", incoming="你看这个")
            self.assertIn(self.sticker_of(out), {self.ids["大肥鱼笑·指"], self.ids["笑到打滚"]})
            style._LAST_STICKER.clear()
            out = style.polish("行吧 [让我看看]", "mention", chat="g2", incoming="发张gif图")
            self.assertTrue(self.sticker_of(out) is None or self.sticker_of(out) in self.gifs)


class CaptionTests(IsolatedCase):
    def test_caption_varies_and_uses_model(self):
        lines = {mg.media_caption(None, "一只海豚在跳", "image") for _ in range(40)}
        self.assertGreater(len(lines), 3)
        self.assertFalse(any("手艺" in x for x in lines))
        self.assertTrue(any("海豚" in x for x in lines))

        class FakeClient:
            class chat:
                class completions:
                    @staticmethod
                    def create(**kw):
                        msg = type("M", (), {"content": "海豚尾巴我画得超用力"})
                        return type("R", (), {"choices": [type("C", (), {"message": msg})]})

        with patch("xiaoqi_common.chat_request_options", return_value={"model": "m"}):
            self.assertEqual(mg.media_caption(FakeClient, "一只海豚"), "海豚尾巴我画得超用力")


class SaveStickerTests(StickerCase):
    def make_gif(self, path, frames=3):
        imgs = [Image.new("RGB", (40, 40), (i * 80, 20, 200)) for i in range(frames)]
        imgs[0].save(path, save_all=True, append_images=imgs[1:], duration=100, loop=0)
        return path

    def test_gif_stays_animated(self):
        src = self.make_gif(self.tmp / "in.gif")
        vision = json.dumps({"label": "测试动图", "meaning": "开心转圈"})
        with patch("xiaoqi_media.visual_answer", return_value=vision):
            ok, msg = learning.save_image_as_expression(src)
            again = learning.save_image_as_expression(src)
        self.assertTrue(ok, msg)
        self.assertIn("【测试动图】", again[1])
        with learning.connect() as c:
            path = c.execute("SELECT path FROM expressions WHERE label='测试动图'").fetchone()[0]
        self.assertTrue(path.endswith(".gif"))
        with Image.open(path) as im:
            self.assertGreater(im.n_frames, 1)

    def test_animated_gif_saved_under_png_name_still_animated(self):
        src = self.make_gif(self.tmp / "wechat_cache.png")
        with patch("xiaoqi_media.visual_answer", side_effect=RuntimeError("offline")):
            ok, _ = learning.save_image_as_expression(src, custom_label="缓存动图")
        self.assertTrue(ok)
        with learning.connect() as c:
            path = c.execute("SELECT path FROM expressions WHERE label='缓存动图'").fetchone()[0]
        with Image.open(path) as im:
            self.assertTrue(path.endswith(".gif") and im.n_frames > 1)

    def test_save_command_end_to_end(self):
        import xiaoqi_tools as tools
        import xiaoqi_wechat_db as wechat_db

        gif_bytes = self.make_gif(self.tmp / "cdn.gif").read_bytes()
        quoted = self.make_gif(self.tmp / "quoted.gif", frames=4)

        class FakeDB:
            # 形状照 wechatauto：get_messages 的通用行没有 server_id，引用的 svrid 要去 get_image_rows 里对
            def get_messages(self, chat, limit=20):
                return [
                    {
                        "type": "47",
                        "local_id": 5,
                        "sort_seq": 5,
                        "content": '<msg><emoji md5="0123456789abcdef0123456789abcdef" cdnurl="http://cdn/x.gif"/></msg>',
                    },
                    {"type": "3", "local_id": 3, "sort_seq": 3, "content": "<img/>", "shard": "m0"},
                ]

            def get_image_rows(self, chat, limit=300):
                return [{"local_id": 3, "server_id": 777, "shard": "m0"}]

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return gif_bytes

        class FakeDownloader:
            def __init__(self, db, save_dir=None):
                pass

            def download_image(self, chat, local_id, save_dir=None, tier=None, shard=None):
                return str(quoted) if (local_id, shard) == (3, "m0") else None

        vision = json.dumps({"label": "群友动图", "meaning": "开心"})
        with (
            patch.object(wechat_db, "current", return_value=FakeDB()),
            patch("urllib.request.urlopen", return_value=FakeResp()),
            patch("wechatauto.media.MediaDownloader", FakeDownloader, create=True),
            patch("xiaoqi_media.visual_answer", return_value=vision),
        ):
            self.assertEqual(tools.save_command("存表情包"), (True, None))
            newest = tools.text_command("room", "存表情包", private=True)
            self.assertIn("【群友动图】", newest)
            quote = tools.text_command(
                "room",
                "存一下 「引用 老大：“[图片]”」",
                private=True,
                quote='{"kind": "image", "md5": "", "svrid": "777"}',
            )
            self.assertIn("【群友动图】", quote)
        with learning.connect() as c:
            paths = [r[0] for r in c.execute("SELECT path FROM expressions WHERE label='群友动图'")]
        self.assertEqual(len(paths), 2)
        for p in paths:
            with Image.open(p) as im:
                self.assertTrue(p.endswith(".gif") and im.n_frames > 1, p)


if __name__ == "__main__":
    unittest.main()
