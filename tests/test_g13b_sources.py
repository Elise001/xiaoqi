"""g13b：多家音源一起排、B站兜底、各种音频头、网易云会员 cookie（假值）只发给网易云接口。"""

import json
from unittest.mock import patch

from support import IsolatedCase

from xiaoqi_autosong_v1 import song_fetch as fetch

FAKE_COOKIE = "00FAKEmusicU0123456789abcdef"
MP3 = b"ID3\x03" + b"\0" * 30000


def cand(source, name, artist, seconds=220, free=True, **extra):
    return fetch._song(source, name + artist, name, [artist], seconds, free, **extra)


def bili(title, seconds=223):
    song = fetch._song(
        "bilibili", "BV" + title, title, [title], seconds, True, titles=title.split()
    )
    song["artist"] = ""
    return song


class RankAcrossSources(IsolatedCase):
    def test_original_on_bilibili_beats_live_and_dj_on_platforms(self):
        songs = [
            cand("qq", "小白 (Live)", "周柏豪", 147),
            cand("kugou", "小白 (DJ 阿若版)", "周柏豪", 166),
            cand("netease", "小白", "周柏豪", free=False),  # 会员曲
            cand("kugou", "小白", "梁湘宁"),
            bili("周柏豪《小白》 “写的是猫”【Hi-Res无损】"),
            bili("小白 周柏豪 翻唱"),
        ]
        ranked = fetch.rank(songs, "小白", "周柏豪")
        self.assertEqual(ranked[0]["source"], "bilibili")
        self.assertNotIn("梁湘宁", [s["artist"] for s in ranked])
        self.assertNotIn(False, [s["free"] for s in ranked])

    def test_platform_beats_bilibili_when_equally_good(self):
        songs = [
            bili("周杰伦《晴天》"),
            cand("kugou", "晴天", "周杰伦"),
            cand("qq", "晴天", "周杰伦"),
        ]
        self.assertEqual(
            [s["source"] for s in fetch.rank(songs, "晴天", "周杰伦")], ["qq", "kugou", "bilibili"]
        )

    def test_traditional_artist_and_bracket_title(self):
        songs = [
            cand("netease", "恋愛サーキュレーション (双声道版)", "花澤香菜"),
            cand("qq", "恋愛サーキュレーション (恋爱循环)", "花澤香菜"),
        ]
        self.assertEqual(fetch.rank(songs, "恋爱循环", "花泽香菜")[0]["source"], "qq")

    def test_remix_under_the_exact_title_loses_to_usual_length(self):
        # 奇妙的约会（2026-11-01 实测）：酷狗把 305 秒的 iMoon 混音挂在一字不差的歌名下
        songs = [
            cand("netease", "奇妙的约会", "洪钟", 173, free=False),
            cand("netease", "奇妙的约会 (Wonderful Rendezvous)", "洪钟", 174),
            cand("qq", "奇妙的约会", "洪钟", 176, free=False),
            cand("kugou", "奇妙的约会", "iMoon / 洪钟", 305),
            cand("qq", "奇妙的约会 (iMoon Bootleg vip mix)", "iMoon / 洪钟", 305),
        ]
        self.assertEqual(fetch.usual_seconds(songs, "奇妙的约会", "洪钟"), 176)
        ranked = fetch.rank_original(songs, "奇妙的约会", "洪钟")
        self.assertEqual(ranked[0]["name"], "奇妙的约会 (Wonderful Rendezvous)")
        self.assertNotIn("奇妙的约会 (iMoon Bootleg vip mix)", [s["name"] for s in ranked])
        self.assertEqual(fetch.rank(songs, "奇妙的约会", "洪钟")[0]["duration_ms"], 174000)

    def test_length_is_not_judged_from_too_few_tracks(self):
        songs = [cand("kugou", "晴天", "周杰伦", 400), cand("qq", "晴天", "周杰伦", 269)]
        self.assertEqual(fetch.usual_seconds(songs, "晴天", "周杰伦"), 0)
        self.assertEqual(len(fetch.rank_original(songs, "晴天", "周杰伦")), 2)

    def test_compilation_and_drum_score_are_skipped(self):
        songs = [bili("周柏豪精选100首 小白", seconds=21976), bili("小白 周柏豪 动态鼓谱")]
        self.assertEqual(fetch.rank(songs, "小白", "周柏豪"), [])

    def test_catalog_accepts_traditional_artist(self):
        from xiaoqi_autosong_v1 import xiaoqi_song_hook as hook

        rows = [{"title": "恋爱循环", "artist": "花澤香菜"}]
        self.assertEqual(len(hook._match(rows, "恋爱循环", "花泽香菜")), 1)

    def test_audio_headers(self):
        for head in (b"ID3\x03", b"\xff\xfb\x90\x00", b"\0\0\0$ftypiso5", b"fLaC", b"OggS"):
            self.assertTrue(fetch.is_audio(head + b"\0" * 16), head)
        self.assertFalse(fetch.is_audio(b"<!DOCTYPE html>"))


class NeteaseLogin(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.secrets = self.root / "secrets.json"
        self.enterContext(patch.object(fetch, "SECRETS", self.secrets))
        self.sleeps = []
        self.enterContext(patch.object(fetch.time, "sleep", self.sleeps.append))
        self.calls = []
        self.logged_in = True

    def fake_get(self, url, referer="", size=None, data=None, headers=None):
        self.calls.append((url, dict(headers or {})))
        if "account/get" in url:
            return json.dumps(
                {"code": 200, "profile": {"nickname": "x"} if self.logged_in else None}
            ).encode()
        if "player/url" in url:
            ok = self.logged_in
            return json.dumps(
                {"data": [{"url": "http://m801.music.126.net/a.mp3" if ok else None}]}
            ).encode()
        if "api/search/get" in url:
            song = {
                "id": 1,
                "name": "小白",
                "artists": [{"name": "周柏豪"}],
                "duration": 222000,
                "fee": 1,
            }
            return json.dumps({"result": {"songs": [song]}}).encode()
        return MP3

    def use_cookie(self, value=FAKE_COOKIE):
        self.secrets.write_text(json.dumps({"NETEASE_MUSIC_U": value}), encoding="utf-8")

    def cookie_hosts(self):
        return {url.split("/")[2] for url, head in self.calls if "Cookie" in head}

    def test_vip_track_resolves_with_cookie_only_on_netease_api(self):
        self.use_cookie()
        with patch.object(fetch, "_get", self.fake_get):
            found = fetch.search_netease("小白 周柏豪")
            self.assertTrue(found[0]["free"])  # 会员曲登录后能放
            fetch.download(found[0])
            fetch.download(found[0])
        self.assertEqual(self.cookie_hosts(), {"music.163.com"})
        self.assertIn("MUSIC_U=" + FAKE_COOKIE, self.calls[0][1]["Cookie"])
        cdn = [head for url, head in self.calls if "126.net" in url]
        self.assertTrue(cdn and all("Cookie" not in head for head in cdn))
        self.assertEqual(self.sleeps, [])  # 不限速：老大自己控制
        self.assertEqual(fetch._WARNINGS, [])

    def test_expired_cookie_warns_once_and_acts_like_no_cookie(self):
        self.use_cookie()
        self.logged_in = False
        with patch.object(fetch, "_get", self.fake_get):
            found = fetch.search_netease("小白 周柏豪")
            fetch.netease_login()
        self.assertFalse(found[0]["free"])
        self.assertEqual(fetch._WARNINGS, [fetch.EXPIRED])
        self.assertNotIn(FAKE_COOKIE, fetch.EXPIRED)
        self.assertEqual(len([u for u, _ in self.calls if "account/get" in u]), 1)

    def test_vip_url_refused_while_logged_in_falls_back(self):
        self.use_cookie()
        with patch.object(fetch, "_get", self.fake_get):
            found = fetch.search_netease("小白 周柏豪")
            self.logged_in = False  # 会员到期：播放接口不给地址了
            with self.assertRaises(fetch.FetchError):
                fetch.download(found[0])
        self.assertEqual(fetch._WARNINGS, [fetch.EXPIRED])

    def test_no_cookie_is_unchanged(self):
        with patch.object(fetch, "_get", self.fake_get):
            found = fetch.search_netease("小白 周柏豪")
            fetch.download(cand("netease", "小白", "某人"))
        self.assertFalse(found[0]["free"])  # 会员曲照旧不排
        self.assertIn("/song/media/outer/url?id=", self.calls[-1][0])  # 还是老的外链
        self.assertEqual(self.cookie_hosts(), set())
        self.assertEqual(self.sleeps, [])
        self.assertFalse([u for u, _ in self.calls if "account/get" in u])

    def test_malformed_cookie_never_reaches_header(self):
        self.use_cookie("abc; other=1")
        with patch.object(fetch, "_get", self.fake_get):
            fetch.search_netease("小白")
        self.assertEqual(self.cookie_hosts(), set())
        self.assertEqual(fetch._WARNINGS, [fetch.EXPIRED])
