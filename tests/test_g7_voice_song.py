"""g7：语音合成进程和点歌抢显卡、语音失败改发文字、点歌误触发、点歌失败不漏报错。"""

import json
import queue
import subprocess
from concurrent.futures import Future
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from support import IsolatedCase

import xiaoqi_transport as transport
import xiaoqi_voice as voice
import xiaoqi_voice_sender as voice_sender
from xiaoqi_autosong_v1 import song_engine, xiaoqi_song_hook as song_hook

PROFILE = {"folder": "voice", "model": "model", "python": "python"}


class FakeWorker:
    """顶替 `xiaoqi_voice_generate.py --serve`：answer(req) 返回要回的行，返回 None 表示进程退出。"""

    started = []

    def __init__(self, answer):
        self.answer = answer
        self.out = queue.Queue()
        self.killed = False
        self.stdin = SimpleNamespace(write=self.write, flush=lambda: None)
        self.stdout = iter(self.out.get, None)
        self.out.put(json.dumps({"ready": True}) + "\n")
        FakeWorker.started.append(self)

    def write(self, line):
        lines = self.answer(json.loads(line))
        if lines is None:
            self.out.put(None)
            return
        for item in lines:
            self.out.put(item if isinstance(item, str) else json.dumps(item) + "\n")

    def poll(self):
        return 1 if self.killed else None

    def kill(self):
        self.killed = True
        self.out.put(None)


class WorkerTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        FakeWorker.started = []
        self.answers = []
        self.enterContext(patch.object(voice, "WORKER_LOG", self.root / "tts.log"))
        self.enterContext(patch.object(voice, "speech_environment", dict))
        self.enterContext(
            patch.object(subprocess, "Popen", lambda *a, **k: FakeWorker(self.answers.pop(0)))
        )
        self.worker = voice._Worker()

    def ok(self, req):
        return [{"id": req["id"], "ok": True, "out": req["out"]}]

    def test_skips_noise_and_stale_replies(self):
        def answer(req):
            stale = {"id": req["id"] - 1, "ok": True, "out": "旧的那句.wav"}
            return ["Loading weights...\n", "{坏行\n", stale, *self.ok(req)]

        self.answers = [answer]
        self.assertEqual(self.worker.synthesize(PROFILE, "你好", "a.wav"), Path("a.wav"))

    def test_exit_before_reply_restarts_once(self):
        self.answers = [lambda req: None, self.ok]
        self.assertEqual(self.worker.synthesize(PROFILE, "你好", "a.wav"), Path("a.wav"))
        self.assertEqual(len(FakeWorker.started), 2)

    def test_restarts_before_idle_exit(self):
        self.answers = [self.ok, self.ok]
        self.worker.synthesize(PROFILE, "一", "a.wav")
        self.worker.last -= voice.IDLE_SECONDS - 10
        self.worker.synthesize(PROFILE, "二", "b.wav")
        self.assertEqual(len(FakeWorker.started), 2)
        self.assertTrue(FakeWorker.started[0].killed)

    def test_cuda_failure_recycles_worker(self):
        self.answers = [
            lambda req: [
                {"id": req["id"], "ok": False, "error": "OutOfMemoryError: CUDA out of memory"}
            ]
        ]
        with self.assertRaises(voice.VoiceNotSent):
            self.worker.synthesize(PROFILE, "你好", "a.wav")
        self.assertIsNone(self.worker.proc)
        self.assertTrue(FakeWorker.started[0].killed)

    def test_gpu_busy_gives_up_at_once(self):
        with voice.GPU:
            with self.assertRaises(voice.VoiceNotSent):
                self.worker.synthesize(PROFILE, "你好", "a.wav")
        self.assertEqual(FakeWorker.started, [])

    def test_song_takes_gpu_and_stops_worker(self):
        self.answers = [self.ok]
        self.worker.synthesize(PROFILE, "你好", "a.wav")
        with patch.object(voice, "_WORKER", self.worker), voice.gpu_exclusive():
            self.assertTrue(FakeWorker.started[0].killed)
            self.assertTrue(voice.GPU.locked())
        self.assertFalse(voice.GPU.locked())


class SendVoiceTests(IsolatedCase):
    def send(self, outcome=None, generate=None):
        def press(gui, target, wav, wait=None):
            if outcome is not None:
                raise outcome

        with (
            patch.object(voice, "voice_ready", lambda *a, **k: True),
            patch.object(voice, "_generate", generate or (lambda text, out: out)),
            patch.object(transport, "bound", lambda: (SimpleNamespace(_gui=None), None)),
            patch.object(transport, "_bound_gui", lambda wx, db: SimpleNamespace()),
            patch.object(transport, "RELEASE_AFTER", 0),
            patch.object(voice_sender, "send", press),
        ):
            return voice.send_voice_only("1", "测试群", "你好呀", "group", is_requested=True)

    def test_nothing_sent_is_voice_not_sent(self):
        def busy(text, out):
            raise voice.VoiceNotSent("显卡正被点歌占用")

        with self.assertRaises(voice.VoiceNotSent):
            self.send(generate=busy)
        with self.assertRaises(voice.VoiceNotSent):
            self.send(voice_sender.NotPressed("会话名对不上"))  # 按录音键之前就停了
        self.assertTrue(self.send())

    def test_unclear_send_is_not_retried_as_text(self):
        with self.assertRaises(RuntimeError) as caught:
            self.send(OSError("声卡播放中断"))
        self.assertNotIsInstance(caught.exception, voice.VoiceNotSent)

    def test_sender_stops_before_pressing_when_target_differs(self):
        pressed = []
        gui = SimpleNamespace(
            open_chat=lambda name, exact: True,
            _get_uia=lambda: SimpleNamespace(current_chat=lambda: "别的群"),
        )
        with (
            patch.object(voice_sender, "load_wav", lambda wav: [[0.0, 0.0]] * 48000),
            patch.object(voice_sender, "output_device", lambda: 1),
            patch.object(voice_sender.time, "sleep", lambda s: None),
            patch.object(voice_sender.USER32, "keybd_event", lambda *a: pressed.append(a)),
            patch.object(voice_sender.USER32, "GetForegroundWindow", lambda: 0),
            patch.object(voice_sender.USER32, "GetWindowTextW", lambda *a: 0),
        ):
            with self.assertRaises(voice_sender.NotPressed):
                voice_sender.send(gui, "测试群", "a.wav")
        self.assertEqual(pressed, [])


class ParseTests(IsolatedCase):
    def test_chat_is_not_a_song_request(self):
        for text in (
            "整首歌都很好听",
            "整首歌太长了吧",
            "放首歌我睡觉了",
            "来首诗",
            "点首菜",
            "我想听《三体》有声书",
            "我想听你说话",
        ):
            self.assertIsNone(song_engine.parse_request(text), text)

    def test_questions_about_song_get_usage(self):
        for text in ("点歌怎么用", "点歌是什么功能", "来首歌吧"):
            self.assertEqual(song_engine.parse_request(text)["title"], "", text)
            self.assertEqual(song_hook.command("chat", text), song_hook.USAGE, text)

    def test_requests_still_work(self):
        for text, title, artist in (
            ("点歌 恋爱循环", "恋爱循环", ""),
            ("来首《晴天》", "晴天", ""),
            ("唱一首小幸运", "小幸运", ""),
            ("点歌 周杰伦的晴天", "周杰伦的晴天", ""),
            ("点歌 晴天-周杰伦", "晴天", "周杰伦"),
            ("来一首 Let Me Be With You", "Let Me Be With You", ""),
        ):
            self.assertEqual(
                song_engine.parse_request(text),
                {"title": title, "artist": artist},
                text,
            )


class ImmediatePool:
    def submit(self, fn, *args):
        future = Future()
        try:
            future.set_result(fn(*args))
        except Exception as exc:  # noqa: BLE001
            future.set_exception(exc)
        return future


class HookTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.cfg = {"project": str(self.root), "controller_python": "python"}
        self.enterContext(patch.object(song_hook, "settings", lambda: self.cfg))
        self.enterContext(patch.object(song_hook, "_POOL", ImmediatePool()))

    def test_fetch_runs_in_pool_after_duplicate_check(self):
        fetched = []
        with patch.object(song_hook, "_fetch", lambda *a: fetched.append(a) or {"ok": False}):
            first = song_hook.command("room@chatroom", "点歌 一首没收录的歌")
            again = song_hook.command("room@chatroom", "点歌 一首没收录的歌")
        title = "一首没收录的歌"
        self.assertIn(first, [r.format(t=title) for r in song_hook.RECEIPTS["find_original"]])
        self.assertEqual(again, "已收到，请等当前点歌完成。")
        self.assertEqual(len(fetched), 1)
        job, future = song_hook._JOBS[0]
        self.assertIsInstance(future.exception(), song_hook.SongFailed)

    def test_conversion_holds_gpu(self):
        seen = []
        sid = song_engine.add(self.wav(), "晴天", "周杰伦")
        # 没点名歌手：先认原唱，song_fetch 认出曲库里这条就是原唱
        with (
            patch.object(song_hook, "_fetch", lambda *a: {"ok": True, "id": sid, "cached": True}),
            patch.object(
                song_hook, "_generate", lambda req, c: seen.append(voice.GPU.locked()) or {}
            ),
        ):
            song_hook.command("chat", "点歌 晴天")
        self.assertEqual(seen, [True])
        self.assertFalse(voice.GPU.locked())

    def wav(self):
        import wave

        path = self.root / "src.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"\0\0" * 1600)
        return path

    def dispatch(self, exc):
        future = Future()
        future.set_exception(exc)
        job = dict(
            id="j",
            chat="chat",
            request={"title": "晴天"},
            created=song_hook.time.time(),
            status="queued",
            parts=None,
            next=0,
        )
        song_hook._JOBS.append((job, future))
        sent = []
        song_hook._LAST = 0  # 两次发送间隔 5 秒的节流
        song_hook.dispatch_one(
            lambda uid: True, lambda uid: "测试群", lambda uid, text: sent.append(text)
        )
        return sent

    def test_failure_reply_hides_errors(self):
        log = r"C:\speech\conversion_jobs\x\conversion.log"
        sent = self.dispatch(RuntimeError("CUDA out of memory\n详细日志：" + log))
        self.assertEqual(len(sent), 1)
        self.assertNotIn("CUDA", sent[0])
        self.assertNotIn("conversion", sent[0])
        self.assertIn("《晴天》", sent[0])
        self.assertEqual(self.dispatch(song_hook.SongFailed("没找到")), ["没找到"])

    def song_job(self):
        future = Future()
        future.set_result({"wav": str(self.wav())})
        job = dict(
            id="j",
            chat="chat",
            request={"title": "晴天"},
            created=song_hook.time.time(),
            status="queued",
            parts=None,
            next=0,
        )
        song_hook._JOBS.append((job, future))
        return job

    def dispatch_song(self):
        song_hook._LAST = 0
        song_hook.dispatch_one(lambda uid: True, lambda uid: "测试群", lambda uid, text: None)

    def test_sent_song_is_confirmed_by_db_readback(self):
        import functools

        import xiaoqi_wechat_db as wechat_db

        class FakeDB:
            rows = [{"sort_seq": 5, "sender_username": "me", "type": "文本"}]

            def get_messages(self, chat, limit=10):
                return self.rows

            def get_self_info(self):
                return {"username": "me"}

        db = FakeDB()

        def deliver(target, wav, wait=None):
            if landed:
                db.rows = db.rows + [{"sort_seq": 6, "sender_username": "me", "type": "语音"}]

        self.enterContext(patch.object(wechat_db, "current", lambda: db))
        self.enterContext(patch.object(voice, "deliver", deliver))
        self.enterContext(
            patch.object(voice, "voice_landed", functools.partial(voice.voice_landed, seconds=0))
        )
        for landed, status in ((True, "sent"), (False, "uncertain")):
            job = self.song_job()
            self.dispatch_song()
            self.assertEqual(job["status"], status)
            self.assertFalse(Path(job["parts"][0]).exists())  # 发完片段就删
            self.assertEqual(song_hook._JOBS, [])

    def test_song_not_sent_is_retried_then_failed_not_uncertain(self):
        def deliver(target, wav, wait=None):
            raise voice.VoiceNotSent("会话名对不上")

        self.enterContext(patch.object(voice, "deliver", deliver))
        job = self.song_job()
        for _ in range(song_hook.NOT_SENT_TRIES - 1):
            self.dispatch_song()
            self.assertEqual(job["status"], "queued")
            self.assertEqual(song_hook._JOBS[0][0], job)
        self.dispatch_song()
        self.assertEqual(job["status"], "not_sent")
        self.assertEqual(song_hook._JOBS, [])

    def test_song_error_after_pressing_is_uncertain(self):
        def deliver(target, wav):
            raise RuntimeError("按过录音键后出错")

        self.enterContext(patch.object(voice, "deliver", deliver))
        job = self.song_job()
        self.dispatch_song()
        self.assertEqual(job["status"], "uncertain")
        self.assertEqual(song_hook._JOBS, [])


class ProcessTreeTests(IsolatedCase):
    def test_timeout_kills_whole_tree(self):
        killed = []

        class Hung:
            pid = 4242
            args = ["python"]
            returncode = None

            def __init__(self, *a, **k):
                self.calls = 0

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def communicate(self, timeout=None):
                self.calls += 1
                if self.calls == 1:
                    raise subprocess.TimeoutExpired("python", timeout)
                return "", ""

            def kill(self):
                killed.append("kill")

        with (
            patch.object(subprocess, "Popen", Hung),
            patch.object(subprocess, "run", lambda cmd, **k: killed.append(cmd)),
            patch.object(song_engine.os, "name", "nt"),
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                song_engine.run_tree(["python"], timeout=1, capture_output=True)
        self.assertEqual(killed[0], ["taskkill", "/T", "/F", "/PID", "4242"])


if __name__ == "__main__":
    import unittest

    unittest.main()
