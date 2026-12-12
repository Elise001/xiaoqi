"""g13：点歌拆歌名/歌手、点名歌手时不拿翻唱顶、群里「点歌」开头不用 @ 也接。"""

from unittest.mock import patch

from support import IsolatedCase

from xiaoqi_autosong_v1 import song_engine, song_fetch, xiaoqi_song_hook as song_hook


def song(name, artist, fee=8):
    return song_fetch._song(
        "netease", hash(name + artist) & 0xFFFF, name, [artist], 200, fee in (0, 8)
    )


class ParseTests(IsolatedCase):
    def test_title_and_artist_hints(self):
        for text, title, artist in (
            ("点歌，晴天，周杰伦版", "晴天", "周杰伦"),
            ("点歌 晴天、周杰伦", "晴天", "周杰伦"),
            ("点歌 小白-周柏豪", "小白", "周柏豪"),
            ("点歌 晴天 周杰伦版", "晴天", "周杰伦"),
            ("点歌 晴天（原唱 周杰伦）", "晴天", "周杰伦"),
            ("点歌 晴天 原唱：周杰伦", "晴天", "周杰伦"),
            ("点歌 晴天 周杰伦原唱", "晴天", "周杰伦"),
            ("点歌 周杰伦唱的晴天", "晴天", "周杰伦"),
            ("点歌 晴天 周杰伦唱的", "晴天", "周杰伦"),
            ("点歌 周杰伦版晴天", "晴天", "周杰伦"),
            ("点歌 原唱周杰伦的晴天", "晴天", "周杰伦"),
            ("来首《晴天》，周杰伦版", "晴天", "周杰伦"),
            # 只说要原版：歌手留空
            ("点歌 晴天 原唱", "晴天", ""),
            ("点歌 晴天原唱版", "晴天", ""),
            ("来首《晴天》原唱", "晴天", ""),
            # 「深情版」是版本不是歌手
            ("点歌 晴天(深情版)", "晴天(深情版)", ""),
            ("点歌 晴天 DJ版", "晴天 DJ版", ""),
            # 没提示词的还是整句当歌名，由 interpretations 两种读法都试
            ("点歌 周杰伦的晴天", "周杰伦的晴天", ""),
        ):
            self.assertEqual(
                song_engine.parse_request(text),
                {"title": title, "artist": artist},
                text,
            )


class MatchTests(IsolatedCase):
    ROWS = [
        {"title": "晴天(深情版)", "artist": "Lucky小爱"},
        {"title": "小白", "artist": "郑润泽 / 罗言"},
        {"title": "恋爱循环（Cover 花泽香菜）", "artist": "祈Inory"},
        {"title": "恋爱循环", "artist": "花泽香菜"},
    ]

    def test_named_artist_must_match(self):
        self.assertEqual(song_hook._match(self.ROWS, "晴天", "周杰伦"), [])
        self.assertEqual(song_hook._match(self.ROWS, "小白", "周柏豪"), [])
        self.assertEqual(song_hook._match(self.ROWS, "周杰伦的晴天"), [])
        self.assertEqual(song_hook._match(self.ROWS, "小白", "罗言")[0]["title"], "小白")
        self.assertEqual(song_hook._match(self.ROWS, "恋爱循环", "祈Inory")[0]["artist"], "祈Inory")

    def test_without_artist_original_first(self):
        self.assertEqual(song_hook._match(self.ROWS, "恋爱循环")[0]["artist"], "花泽香菜")
        rows = [
            {"title": "晴天(深情版)", "artist": "Lucky小爱"},
            {"title": "晴天(Live)", "artist": "周杰伦"},
        ]
        rows.append({"title": "晴天(女生版)", "artist": "某人"})
        rows.append({"title": "晴天 (2020)", "artist": "周杰伦"})
        self.assertEqual(song_hook._match(rows, "晴天")[0]["title"], "晴天 (2020)")
        # 只有翻唱时还是唱翻唱
        self.assertEqual(song_hook._match(self.ROWS, "晴天")[0]["artist"], "Lucky小爱")

    def test_fetch_rank_keeps_only_named_artist(self):
        songs = [
            song("晴天(深情版)", "Lucky小爱"),
            song("晴天 (原唱 周杰伦)", "某翻唱"),
            song("晴天", "周杰伦"),
        ]
        self.assertEqual(
            [s["artist"] for s in song_fetch.rank(songs, "晴天", "周杰伦")], ["周杰伦"]
        )
        songs = [song("晴天(深情版)", "Lucky小爱"), song("晴天 DJ版", "某DJ"), song("晴天", "某人")]
        self.assertEqual(song_fetch.rank(songs, "晴天")[0]["artist"], "某人")


class ImmediatePool:
    def submit(self, fn, *args):
        from concurrent.futures import Future

        future = Future()
        try:
            future.set_result(fn(*args))
        except Exception as exc:  # noqa: BLE001
            future.set_exception(exc)
        return future


class HookTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.enterContext(
            patch.object(
                song_hook,
                "settings",
                lambda: {"project": str(self.root), "controller_python": "python"},
            )
        )
        self.enterContext(patch.object(song_hook, "_POOL", ImmediatePool()))
        self.enterContext(
            patch.object(
                song_hook,
                "rows",
                lambda: [{"title": "晴天(深情版)", "artist": "Lucky小爱", "status": "可点歌"}],
            )
        )

    def test_cover_in_catalog_is_not_sung_for_named_artist(self):
        fetched = []
        vip = {
            "ok": False,
            "error": "这首在平台上要会员，拿不到音源",
            "reason": "这首在平台上要会员，拿不到音源",
        }
        with patch.object(song_hook, "_fetch", lambda *a: fetched.append(a[:2]) or vip):
            reply = song_hook.command("room@chatroom", "点歌 晴天-周杰伦")
        self.assertEqual(fetched, [("晴天", "周杰伦")])
        self.assertIn("周杰伦", reply)
        self.assertIn("《晴天》", reply)
        failed = song_hook._JOBS[0][1].exception()
        self.assertIsInstance(failed, song_hook.SongFailed)
        self.assertIn("唱不了：这首在平台上要会员", str(failed))
        self.assertIn("「点歌 晴天」", str(failed))

    def test_vip_link_html_is_not_audio(self):
        # 会员曲外链实际返回一百多 KB 的网页
        with patch.object(
            song_fetch, "_get", lambda url, *a, **k: b"<!DOCTYPE html>\n" + b"x" * 107000
        ):
            with self.assertRaises(song_fetch.FetchError):
                song_fetch.download({"source": "netease", "id": 31514959})

    def test_explicit_command_word(self):
        for text in (
            "wxid_demo_xiaohuo:\n点歌 小白-周柏豪",
            "@大肥鱼 点歌 晴天",
            "点歌，晴天，周杰伦版",
        ):
            self.assertTrue(song_hook.explicit(text), text)
        for text in ("来首晴天", "唱一首小幸运", "放首歌", "我想点歌", "整首歌都很好听"):
            self.assertFalse(song_hook.explicit(text), text)


class ClipLengthTests(IsolatedCase):
    def test_clip_defaults_to_55_and_cannot_exceed_it(self):
        for value, want in ((None, 55.0), (40, 40.0), (90, 55.0)):
            with patch.object(song_engine, "settings", lambda: {"clip_seconds": value}):
                self.assertEqual(song_engine.clip_seconds(), want)

    def test_segment_keeps_the_whole_55_seconds(self):
        import numpy as np
        import soundfile as sf

        wav = self.root / "done.wav"
        sf.write(str(wav), np.zeros(60 * 16000, dtype="float32"), 16000)
        (part,) = song_engine.segments({"wav": wav})
        self.assertAlmostEqual(sf.info(part).duration, 55.0, places=2)
