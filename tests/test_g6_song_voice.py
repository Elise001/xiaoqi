"""g6：点歌解析、取音源相关度门槛、音色档案。"""

import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xiaoqi_autosong_v1 import song_engine, song_fetch, xiaoqi_song_hook
import xiaoqi_voice as voice
import xiaoqi_voice_generate as tts


def song(name, artist="某人", fee=8, seconds=200, trans=()):
    return {
        "id": hash(name + artist) & 0xFFFF,
        "name": name,
        "titles": [name, *trans],
        "artist": artist,
        "artist_names": [artist],
        "album": "",
        "duration_ms": seconds * 1000,
        "source": "netease",
        "free": fee in (0, 8),
    }


class ParseTests(unittest.TestCase):
    def check(self, text, title, artist=""):
        self.assertEqual(song_engine.parse_request(text), {"title": title, "artist": artist}, text)

    def test_forms(self):
        self.check("点歌 晴天-周杰伦", "晴天", "周杰伦")
        self.check("点歌 晴天 — 周杰伦", "晴天", "周杰伦")
        self.check("来首《晴天》周杰伦", "晴天", "周杰伦")
        self.check("唱一首周杰伦的《晴天》给我听吧", "晴天", "周杰伦")
        self.check("能不能给我唱首小幸运呀", "小幸运")
        self.check("@小鲸鱼 来一首 Let Me Be With You", "Let Me Be With You")
        self.check("我想听《小幸运》", "小幸运")
        self.check("点首歌：我的歌声里", "我的歌声里")

    def test_not_a_request(self):
        for text in ("来个表情包", "我想听你说话", "今天天气不错", "唱歌真好听"):
            self.assertIsNone(song_engine.parse_request(text), text)

    def test_empty_title_means_ask(self):
        for text in ("点歌", "唱首歌吧", "点歌 ★"):
            self.assertEqual(song_engine.parse_request(text)["title"], "", text)

    def test_interpretations(self):
        self.assertEqual(
            song_engine.interpretations("周杰伦的晴天"), [("周杰伦的晴天", ""), ("晴天", "周杰伦")]
        )
        self.assertEqual(song_engine.interpretations("晴天 周杰伦")[-1], ("晴天", "周杰伦"))
        self.assertEqual(
            song_engine.interpretations("Let Me Be With You"), [("Let Me Be With You", "")]
        )


class RankTests(unittest.TestCase):
    def test_threshold_rejects_unrelated_and_empty(self):
        songs = [song("Force of Nature"), song("晴天 阴天 雨天"), song("☆")]
        self.assertEqual(song_fetch.rank(songs, "★"), [])
        self.assertEqual(song_fetch.rank(songs, "晴天"), [])

    def test_prefers_exact_free_vocal_version(self):
        songs = [
            song("晴天 (钢琴版)"),
            song("晴天", "VIP歌手", fee=1),
            song("晴天(深情版)", "翻唱"),
            song("晴天", "Jay"),
            song("晴天 0.8x", "倍速"),
            song("晴天", "试听", seconds=30),
        ]
        names = [(s["name"], s["artist"]) for s in song_fetch.rank(songs, "晴天")]
        self.assertEqual(names[0], ("晴天", "Jay"))
        self.assertNotIn(("晴天 (钢琴版)", "某人"), names)  # 没人声
        self.assertNotIn(("晴天", "试听"), names)  # 太短
        self.assertNotIn(("晴天", "VIP歌手"), names)  # 会员曲拿不到，不排进来

    def test_artist_and_translated_title(self):
        songs = [
            song("恋爱循环（Cover）", "某翻唱"),
            song("恋愛サーキュレーション", "花澤香菜", trans=["恋爱循环"]),
        ]
        self.assertEqual(song_fetch.rank(songs, "恋爱循环")[0]["artist"], "花澤香菜")
        # 点名歌手只要这位唱的；「(原唱 周杰伦)」是别人翻唱
        songs = [song("晴天", "A"), song("晴天 (原唱 周杰伦)", "B"), song("晴天", "周杰伦")]
        self.assertEqual(
            [s["artist"] for s in song_fetch.rank(songs, "晴天", "周杰伦")], ["周杰伦"]
        )

    def test_fetch_never_downloads_unrelated(self):
        with (
            patch.object(song_fetch, "search", return_value=[song("完全无关的歌")]),
            patch.object(song_fetch, "download") as download,
        ):
            with self.assertRaises(song_fetch.FetchError):
                song_fetch.fetch("一首未收录的歌曲xyz")
        download.assert_not_called()


class HookTests(unittest.TestCase):
    def test_usage_for_empty_title(self):
        self.assertEqual(xiaoqi_song_hook.command("chat", "唱首歌吧"), xiaoqi_song_hook.USAGE)

    def test_catalog_match_uses_interpretations(self):
        rows = [{"title": "晴天", "artist": "周杰伦"}, {"title": "晴天(深情版)", "artist": "翻唱"}]
        self.assertEqual(xiaoqi_song_hook._match(rows, "周杰伦的晴天")[0]["artist"], "周杰伦")
        self.assertEqual(xiaoqi_song_hook._match(rows, "晴天", "翻唱")[0]["artist"], "翻唱")
        self.assertEqual(xiaoqi_song_hook._match(rows, "雨天"), [])


class VoiceProfileTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.model = self.root / "model"
        self.model.mkdir()
        (self.model / "config.json").write_text("{}", encoding="utf-8")

    def profile(self, reference=True):
        folder = self.root / "voice"
        folder.mkdir(exist_ok=True)
        (folder / "voice.json").write_text(
            json.dumps(
                {"model": str(self.model), "python": sys.executable, "reference_text": "你好"}
            ),
            encoding="utf-8",
        )
        if reference:
            (folder / "reference.wav").write_bytes(b"RIFF")
        return folder

    def test_profile_resolves_relative_paths(self):
        p = tts.load_profile(self.profile())
        self.assertEqual(p["reference"], (self.root / "voice" / "reference.wav").resolve())
        self.assertEqual(p["language"], "Chinese")

    def test_missing_reference_stops_before_loading_model(self):
        folder = self.profile(reference=False)
        with patch.object(tts, "load_model") as load, patch("sys.stderr", new=io.StringIO()):
            with self.assertRaises(SystemExit):
                tts.main(["--profile", str(folder), "--check"])
        load.assert_not_called()

    def test_voice_not_ready_without_profile(self):
        env = {"XIAOQI_VOICE_PROFILE": str(self.root / "nope"), "XIAOQI_VOICE_ENABLE": "1"}
        with patch.dict(os.environ, env):
            self.assertFalse(voice.voice_ready("fixture", "private", is_requested=True))


class OctaveFoldTests(unittest.TestCase):
    """升八度后太高的乐句退回原调（seedvc_segments.fold_high）。"""

    def setUp(self):
        sys.path.insert(
            0, str(Path(__file__).resolve().parents[1] / "xiaoqi_singing" / "xiaoqi_songstudio")
        )
        import numpy as np
        import seedvc_segments

        self.np, self.seg = np, seedvc_segments

    def test_high_phrase_goes_back_to_original_pitch_only(self):
        np = self.np
        low, high = np.full(200, 220.0), np.full(200, 500.0)  # 升八度后 440 / 1000 Hz
        out = self.seg.fold_high(np.r_[low, high, low], 12)
        np.testing.assert_allclose(out[:150], 440.0)
        np.testing.assert_allclose(out[230:370], 500.0)  # 退回原调，不会再往下
        np.testing.assert_allclose(out[-150:], 440.0)

    def test_no_upward_shift_leaves_pitch_alone(self):
        np = self.np
        f0 = np.full(100, 900.0)
        np.testing.assert_allclose(self.seg.fold_high(f0, 0), 900.0)
        np.testing.assert_allclose(self.seg.fold_high(f0, -12), 450.0)
        self.assertEqual(len(self.seg.fold_high(np.array([]), 12)), 0)

    def test_single_high_frame_in_a_low_phrase_is_not_folded(self):
        np = self.np
        f0 = np.full(101, 300.0)
        f0[50] = 420.0  # 升八度后 840 Hz，只是一帧：整句的中值不高，不单独退
        np.testing.assert_allclose(self.seg.fold_high(f0, 12)[50], 840.0)


class SongCoreTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(
            0, str(Path(__file__).resolve().parents[1] / "xiaoqi_singing" / "xiaoqi_songstudio")
        )
        import song_core

        self.core = song_core
        self.root = Path(tempfile.mkdtemp())
        self.seed = self.root / "seed"
        self.seed.mkdir()
        (self.seed / "inference.py").write_text("", encoding="utf-8")
        self.source = self.root / "lead.wav"
        self.source.write_bytes(b"RIFF")

    def patched(self, calls):
        def run(command, **kwargs):
            calls.append(command)
            (Path(command[command.index("--output") + 1]) / "vc.wav").write_bytes(b"out")

        return (
            patch.object(self.core, "OUT", self.root / "out"),
            patch.object(self.core, "converter_python", lambda: Path(sys.executable)),
            patch.object(self.core, "seed_path", lambda: self.seed),
            patch.object(self.core, "run_process", run),
        )

    def test_seedvc_uses_reference_and_octave_shift(self):
        ref = self.root / "ref.wav"
        ref.write_bytes(b"RIFF")
        calls = []
        a, b, c, d = self.patched(calls)
        with a, b, c, d:
            out = self.core.convert(self.source, ref, name="x", f0_up_key=12, emit=lambda s: None)
        cmd = [str(x) for x in calls[0]]
        self.assertEqual(cmd[cmd.index("--target") + 1], str(ref))
        self.assertEqual(cmd[cmd.index("--semi-tone-shift") + 1], "12")
        self.assertEqual(out.read_bytes(), b"out")

    def test_seedvc_requires_reference(self):
        calls = []
        a, b, c, d = self.patched(calls)
        with a, b, c, d:
            with self.assertRaises(self.core.SetupError):
                self.core.convert(self.source, None, name="x", emit=lambda s: None)
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
