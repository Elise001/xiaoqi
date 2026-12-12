"""q7：点歌按歌词找副歌、取音源时顺带存歌词、参考片段长时每段原唱切短。"""

import sys
import wave
from pathlib import Path
from unittest.mock import patch

from support import IsolatedCase

from xiaoqi_autosong_v1 import separator, song_engine, song_fetch

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "xiaoqi_singing" / "xiaoqi_songstudio")
)
import seedvc_segments  # noqa: E402

# 浮夸（网易云 34916314）的歌词节选：副歌「你当我是浮夸吧」71.96 秒和 154.38 秒各一遍
FUKUA = """[00:00.000] 作词 : 黄伟文
[00:00.555] 作曲 : C. Y. Kong
[00:29.105]有人问我我就会讲
[00:32.494]但是无人来
[01:07.534]有人来拍照要记住插袋
[01:11.956]你当我是浮夸吧
[01:15.508]夸张只因我很怕
[01:19.258]似木头似石头的话
[01:22.512]得到注意吗
[01:51.485]那年十八母校舞会
[02:29.973]搏人们看看我算病态么
[02:34.384]你当我是浮夸吧
[02:37.887]夸张只因我很怕
[02:41.546]似木头似石头的话
[02:44.848]得到注意吗
"""

# 雾里：带歌名的重复句前面紧挨着同样重复的引句「看这里一望无际」
WULI = """[00:44.78]就笑我神经病我在我领地
[00:48.58]看这里一望无际
[00:52.34]彩色的世界我在我的雾里多么清晰
[00:57.76]他们黑白的心
[02:04.93]又看了一场翻炒多次的电影
[02:08.75]看这里一望无际
[02:13.06]彩色的世界我在我的雾里多么清晰
[02:17.51]他们黑白的心
"""


class LyricChorus(IsolatedCase):
    def test_parse_skips_credits_and_blank_lines(self):
        lines = separator.parse_lrc(FUKUA + "[03:00.00]\n[03:01.00][03:40.00]啦啦啦\n")
        self.assertEqual(lines[0], (29.105, "有人问我我就会讲"))
        self.assertNotIn("作词", "".join(w for _, w in lines))
        self.assertEqual([t for t, w in lines if w == "啦啦啦"], [181.0, 220.0])

    def test_title_line_that_repeats_is_the_chorus(self):
        start, times = separator.lyric_chorus(separator.parse_lrc(FUKUA), "浮夸", 284.2, 55)
        self.assertAlmostEqual(start, 70.956)  # 副歌首句前留 1 秒
        self.assertIn(71.956, times)

    def test_lead_in_line_that_also_repeats_is_kept(self):
        start, _ = separator.lyric_chorus(separator.parse_lrc(WULI), "雾里", 252.1, 55)
        self.assertAlmostEqual(start, 47.58)

    def test_late_chorus_is_clamped_to_the_song(self):
        start, _ = separator.lyric_chorus(separator.parse_lrc(FUKUA), "浮夸", 100.0, 55)
        self.assertAlmostEqual(start, 45.0)

    def test_no_repeated_line_means_no_lyric_chorus(self):
        text = (
            "[00:04.93]我清早起床睡意浓\n[00:19.72]哈\n[00:38.46]我匆匆赶到公园口\n[00:53.54]哈\n"
        )
        self.assertIsNone(separator.lyric_chorus(separator.parse_lrc(text), "奇妙的约会", 174, 55))

    def test_without_title_match_the_most_repeated_line_wins(self):
        text = "[00:16]甲句子\n[00:20]乙句子\n[00:30]乙句子\n[00:40]甲句子\n[00:50]乙句子\n"
        start, _ = separator.lyric_chorus(separator.parse_lrc(text), "无关", 200, 55)
        self.assertAlmostEqual(start, 15.0)  # 乙句子 3 遍，4 秒前的甲也重复，并进来

    def test_lyric_start_needs_a_sidecar_and_matching_voice(self):
        source = self.root / "song.flac"
        vocal = self.root / "vocal.wav"
        with wave.open(str(vocal), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"\0\0" * 8000 * 300)
        self.assertIsNone(separator.lyric_start(source, vocal, 55, "浮夸"))  # 没有 .lrc
        source.with_suffix(".lrc").write_text(FUKUA, encoding="utf-8")
        with patch.object(separator, "_voiced_ratio", return_value=0.9):
            self.assertAlmostEqual(separator.lyric_start(source, vocal, 55, "浮夸"), 70.956)
        with patch.object(separator, "_voiced_ratio", return_value=0.2):  # 时间轴对不上人声
            self.assertIsNone(separator.lyric_start(source, vocal, 55, "浮夸"))


class LyricFetch(IsolatedCase):
    def test_netease_source_uses_its_own_lyric(self):
        calls = []

        def fake_json(url, source, **kwargs):
            calls.append(url)
            return {"lrc": {"lyric": FUKUA}}

        with patch.object(song_fetch, "_json", fake_json):
            got = {"source": "netease", "id": 34916314}
            self.assertEqual(song_fetch.lyric_for(got, "浮夸", ["陈奕迅"], 284), FUKUA)
        self.assertIn("id=34916314", calls[0])

    def test_other_source_borrows_lyric_of_same_length_netease_track(self):
        found = [
            song_fetch._song("netease", 1, "雾里", ["姚六一"], 200, True),  # 时长差太多
            song_fetch._song("netease", 2, "雾里", ["别人"], 252, True),  # 不是这位歌手
            song_fetch._song("netease", 3, "雾里", ["姚六一"], 253, True),
        ]
        urls = []

        def fake_json(url, source, **kwargs):
            urls.append(url)
            return {"lrc": {"lyric": WULI}}

        with (
            patch.object(song_fetch, "search_netease", return_value=found),
            patch.object(song_fetch, "_json", fake_json),
        ):
            got = {"source": "qq", "id": "x"}
            self.assertEqual(song_fetch.lyric_for(got, "雾里", ["姚六一"], 252.1), WULI)
        self.assertEqual(len(urls), 1)
        self.assertIn("id=3", urls[0])

    def test_lyric_errors_never_break_fetching(self):
        with patch.object(song_fetch, "_json", side_effect=OSError("offline")):
            got = {"source": "netease", "id": 1}
            self.assertEqual(song_fetch.lyric_for(got, "浮夸", [], 284), "")

    def test_add_stores_lyric_next_to_source(self):
        src = self.root / "in.wav"
        with wave.open(str(src), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"\1\0" * 8000)
        sid = song_engine.add(src, "浮夸", "陈奕迅", lyric=FUKUA)
        row = [r for r in song_engine.rows() if r["id"] == sid][0]
        lrc = (song_engine.HERE / row["source"]).with_suffix(".lrc")
        self.assertEqual(lrc.read_text(encoding="utf-8"), FUKUA)


class SegmentLimit(IsolatedCase):
    def test_longer_reference_means_shorter_segments(self):
        self.assertEqual(seedvc_segments.segment_limit(8.4), 20.0)
        self.assertAlmostEqual(seedvc_segments.segment_limit(19.26), 10.24)
        self.assertAlmostEqual(seedvc_segments.segment_limit(40), 4.5)  # 只用前 25 秒
