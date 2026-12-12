"""单条语音的合成（常驻 TTS 进程）、发送（机器人进程里复用已绑定的 GUI）和送达回读。"""

from concurrent.futures import Future
import json
import os
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from xiaoqi_common import speech_environment
import xiaoqi_voice_generate as tts

PROJECT = Path(__file__).resolve().parent
STOP = PROJECT / "STOP_XIAOQI"
MUTE = PROJECT / "MUTE_VOICE_XIAOQI"
WORKER_LOG = Path(tempfile.gettempdir()) / "xiaoqi_tts_worker.log"
_LAST_BY_TARGET = {}
_LAST_GLOBAL = 0.0


def _enabled(kind, target):
    if os.environ.get("XIAOQI_VOICE_ENABLE", "1") != "1":
        return False
    if kind not in ("group", "private"):
        return False
    if kind == "group" and os.environ.get("XIAOQI_VOICE_SCOPE", "all") not in ("all", "group"):
        return False
    allowed_str = os.environ.get("XIAOQI_VOICE_TARGETS", "*").strip()
    allowed = {x.strip() for x in allowed_str.split("|") if x.strip()}
    return bool(allowed and ("*" in allowed or target in allowed))


def _num_to_chinese(n):
    digits = "零一二三四五六七八九"
    if n == 0:
        return "零"
    if n < 10:
        return digits[n]
    if n < 20:
        return "十" + (digits[n % 10] if n % 10 != 0 else "")
    if n < 100:
        tens, ones = divmod(n, 10)
        return digits[tens] + "十" + (digits[ones] if ones != 0 else "")
    return "".join(digits[int(d)] for d in str(n))


def oralize_chinese(text):
    """Oralize numbers, acronyms, and format pauses naturally for TTS."""
    s = str(text or "")
    s = re.sub(
        r"(?<!\d)(20[2-3]\d)年",
        lambda m: "".join("零一二三四五六七八九"[int(d)] for d in m.group(1)) + "年",
        s,
    )
    s = re.sub(
        r"(?i)(?<![a-z0-9])S(\d{1,2})(?![a-z0-9])",
        lambda m: "S" + _num_to_chinese(int(m.group(1))),
        s,
    )
    s = re.sub(r"(?i)(?<![a-z0-9])OK(?![a-z0-9])", "欧克", s)
    s = re.sub(r"(?i)(?<![a-z0-9])AI(?![a-z0-9])", "哎爱", s)
    s = re.sub(r"(?i)(?<![a-z0-9])APP(?![a-z0-9])", "软件", s)
    s = re.sub(r"(\d+)%", lambda m: "百分之" + _num_to_chinese(int(m.group(1))), s)
    s = re.sub(
        r"(?<!\d)(\d{1,2})\s*(个|次|分|秒|点|支|把|位|张|盘|条|轮|小时|天)",
        lambda m: _num_to_chinese(int(m.group(1))) + m.group(2),
        s,
    )
    return s


def clean_for_speech(text):
    """清理多余括号旁白、提取台词、转为自然口语并保留停顿标点。"""
    s = str(text or "").strip()
    s = re.sub(r"\[\[[^\]]+\]\]", "", s)
    s = re.sub(r"\[[^\]]+\]", "", s)
    quoted = re.findall(r"[「“]([^」”]+)[」”]", s)
    if quoted:
        candidate = " ".join(q.strip() for q in quoted if q.strip())
        if len(candidate) >= 4:
            s = candidate
    s = re.sub(r"[\(（][^\)）]*[\)）]", "", s)
    s = re.sub(
        r"^(?:行|好|好的|好呀|没问题|那我就|我捏一捏嗓子)[，,……\.\s]*(?:来一段|发一段|说一段)?[，,：:\.\s]*",
        "",
        s,
    )
    s = re.sub(r"[#*`_~\[\]\^\\/<>{}]", "", s)
    s = oralize_chinese(s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:150]


class VoiceNotSent(RuntimeError):
    """语音一定没发出去（合成失败/超时/显卡被点歌占着/条件不满足），调用方可以改发文字。"""


# 显卡只有 8 GB：常驻合成进程（约 4.5 GB）和点歌分离/转换（几 GB）不能同时占着
GPU = threading.Lock()
IDLE_SECONDS = 300  # 合成进程空闲多久自己退出
IDLE_MARGIN = 15  # 离退出不到这么久就主动重启，免得请求撞上它正在退出
# 发完语音回读数据库确认送达：语音要编码上传，最多等这么久（只是晚点判定，不重发）
RECEIPT_SECONDS = 30.0
RECEIPT_POLL = 0.5


@contextmanager
def gpu_exclusive():
    """点歌独占显卡：等正在合成的那句说完，关掉常驻合成进程，用完再放开。"""
    with GPU:
        with _WORKER.lock:
            _WORKER.stop()
        yield


class _WorkerExited(Exception):
    """合成进程在回话前退出（多半是空闲超时正好退了），这句还没合成。"""


class _Worker:
    """常驻合成进程：模型只加载一次（约 15～20 秒），之后一句 2～3 秒。

    进程空闲 IDLE_SECONDS 自己退出释放显存；下次要用时重新拉起。
    """

    def __init__(self):
        self.proc = None
        self.lines = None
        self.key = None
        self.last = 0.0  # 进程最后一次回话的时刻（monotonic）
        self.seq = 0
        self.lock = threading.Lock()

    def _start(self, profile):
        cmd = [
            str(profile["python"]),
            str(PROJECT / "xiaoqi_voice_generate.py"),
            "--profile",
            str(profile["folder"]),
            "--serve",
            "--idle",
            str(IDLE_SECONDS),
        ]
        # 日志只留最近一段：超过 2 MB 就从头写
        big = WORKER_LOG.is_file() and WORKER_LOG.stat().st_size > 2 * 1024 * 1024
        log = WORKER_LOG.open("wb" if big else "ab")
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT),
            env=speech_environment(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        log.close()
        self.key = (str(profile["folder"]), str(profile["model"]))
        self.lines = queue.Queue()
        threading.Thread(target=self._pump, args=(self.proc, self.lines), daemon=True).start()
        try:
            ready = self._read(180, lambda r: r.get("ready"))
        except _WorkerExited:
            ready = None
        if not ready:
            self.stop()
            raise VoiceNotSent("语音合成进程没有就绪，详见 " + str(WORKER_LOG))

    @staticmethod
    def _pump(proc, lines):
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    def _read(self, timeout, wanted):
        """等一行 wanted(reply) 为真的 JSON；别的输出（库打印的杂行、对不上号的旧回话）跳过。

        超时返回 None；进程先退出了抛 _WorkerExited。
        """
        deadline = time.monotonic() + timeout
        while True:
            try:
                line = self.lines.get(timeout=max(0.0, deadline - time.monotonic()))
            except queue.Empty:
                return None
            if line is None:
                raise _WorkerExited
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            if isinstance(reply, dict) and wanted(reply):
                self.last = time.monotonic()
                return reply

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
        self.proc = None

    def _alive(self, key):
        return (
            self.proc is not None
            and self.proc.poll() is None
            and self.key == key
            and time.monotonic() - self.last < IDLE_SECONDS - IDLE_MARGIN
        )

    def _ask(self, text, out):
        self.seq += 1
        rid = self.seq
        try:
            request = {"id": rid, "text": text, "out": str(out)}
            self.proc.stdin.write(json.dumps(request, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except OSError as exc:
            raise _WorkerExited from exc
        return self._read(90, lambda r: r.get("id") == rid)

    def synthesize(self, profile, text, out):
        if not GPU.acquire(blocking=False):
            raise VoiceNotSent("显卡正被点歌占用")
        try:
            with self.lock:
                key = (str(profile["folder"]), str(profile["model"]))
                for attempt in range(2):
                    if not self._alive(key):
                        self.stop()
                        self._start(profile)
                    try:
                        reply = self._ask(text, out)
                        break
                    except _WorkerExited:
                        # 什么都还没发，重启一次再试是安全的
                        self.stop()
                        if attempt:
                            raise VoiceNotSent(
                                "语音合成进程意外退出，详见 " + str(WORKER_LOG)
                            ) from None
                if not reply:
                    self.stop()
                    raise VoiceNotSent("语音合成超时，详见 " + str(WORKER_LOG))
                if not reply.get("ok"):
                    error = str(reply.get("error"))
                    if re.search(r"CUDA|RuntimeError|OutOfMemory", error):
                        self.stop()  # 显卡状态坏了的进程留着只会接着失败
                    raise VoiceNotSent("语音合成失败：" + error)
                return Path(reply["out"])
        finally:
            GPU.release()


_WORKER = _Worker()


def _generate(spoken, out):
    return _WORKER.synthesize(tts.load_profile(), spoken, out)


def _synthesize(spoken, out, wait):
    """合成放进后台线程（冷启动要 15～20 秒），主线程用 wait 等它做完，等的时候照常收消息。"""
    job = Future()

    def run():
        try:
            job.set_result(_generate(spoken, out))
        except BaseException as exc:  # noqa: BLE001  原样交回主线程
            job.set_exception(exc)

    threading.Thread(target=run, daemon=True, name="tts").start()
    while not job.done():
        wait(0.2)
    return job.result()


def latest_seq(db, chat):
    """会话最新一条消息的 sort_seq，发语音前记下，回读时只认它之后的。"""
    return max((int(m.get("sort_seq") or 0) for m in db.get_messages(chat, limit=10)), default=0)


def voice_landed(db, chat, me, after_seq, seconds=RECEIPT_SECONDS, wait=time.sleep):
    """发送器只能报“录音键按过了”；回读数据库，确认 after_seq 之后真有一条我发的语音。"""
    deadline = time.monotonic() + seconds
    while True:
        for m in db.get_messages(chat, limit=10):
            if (
                int(m.get("sort_seq") or 0) > after_seq
                and str(m.get("sender_username") or "") == me
                and str(m.get("type")) in ("语音", "34")
            ):
                return True
        if time.monotonic() >= deadline:
            return False
        wait(RECEIPT_POLL)


def deliver(target, wav, wait=time.sleep):
    """用机器人已绑定的微信窗口发一段语音（语音回复和点歌共用）。wait 是放音期间的等待。

    按录音键之前就停了抛 VoiceNotSent（可以改发文字或重试）；按下之后出错抛 RuntimeError（结果不明，别重发）。
    """
    import xiaoqi_transport as transport
    import xiaoqi_voice_sender as sender

    wx, db = transport.bound()
    if wx is None:
        raise VoiceNotSent("还没绑定微信窗口")
    try:
        gui = transport._bound_gui(wx, db)
        with transport.sending(gui):
            sender.send(gui, target, wav, wait=wait)
    except (sender.NotPressed, transport.SendNotDelivered) as exc:
        raise VoiceNotSent(str(exc)) from exc
    except Exception as exc:
        raise RuntimeError(f"语音按过录音键后出错，结果不明，禁止重发：{exc}") from exc


def voice_ready(target, kind="private", is_requested=False):
    """Non-mutating eligibility check for the exclusive voice route."""
    if STOP.exists() or MUTE.exists() or not _enabled(kind, target):
        return False
    try:
        profile = tts.load_profile()
    except ValueError:
        return False
    if not profile["python"].is_file():
        return False
    from xiaoqi_voice_sender import output_device

    try:
        output_device()
    except (RuntimeError, OSError):
        return False
    now = time.monotonic()
    if not is_requested:
        # 自发语音冷却：全局 15 秒，同目标 45 秒，保持活人感
        if now - _LAST_GLOBAL < 15 or now - _LAST_BY_TARGET.get((kind, target), -1e9) < 45:
            return False
    elif now - _LAST_GLOBAL < 3:
        # 用户明确要语音，仅防止 3 秒内的重叠并发
        return False
    return True


def send_voice_only(job_id, target, text, kind="private", is_requested=False, wait=time.sleep):
    """GUI 线程里发送一条语音，这里不发文字。合成和放音期间都用 wait 等（机器人传协作式等待）。

    确定没发出去抛 VoiceNotSent（调用方可改发文字）；发送器跑过但结果不明抛 RuntimeError，不重发。
    返回 True 只表示录音键按过、松开了；送没送到由调用方用 voice_landed 回读。
    """
    global _LAST_GLOBAL
    if not voice_ready(target, kind, is_requested=is_requested):
        raise VoiceNotSent("语音开关/授权/冷却未允许发送")
    spoken_text = clean_for_speech(text)
    if not spoken_text:
        spoken_text = str(text or "").strip()[:150]
    if not spoken_text:
        raise VoiceNotSent("语音文字内容为空")
    folder = Path(tempfile.mkdtemp(prefix="xiaoqi_voice_exclusive_"))
    try:
        wav = _synthesize(spoken_text, folder / "voice.wav", wait)
        if STOP.exists():
            raise RuntimeError("语音合成期间收到停止指令")
        if not voice_ready(target, kind, is_requested=is_requested):
            raise VoiceNotSent("语音合成后开关/冷却/发送条件不满足")
        now = time.monotonic()
        _LAST_GLOBAL = now
        _LAST_BY_TARGET[(kind, target)] = now
        deliver(target, wav, wait)
        print("语音专属回复：发送器已按完录音键，等回读确认", job_id, repr(target), flush=True)
        return True
    finally:
        shutil.rmtree(folder, ignore_errors=True)
