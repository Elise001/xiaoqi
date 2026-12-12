"""微信原生语音气泡：打开目标会话、核对会话名，按住右 Alt 把 WAV 放进虚拟声卡录成语音。

在机器人进程里复用已绑定的 WeChatGUI：以前每条语音起一个子进程、重新 WeChatGUI()，
每次多花 7～10 秒，还会重做布局校准、改写和机器人共用的校准文件。
这里只能确认按键录音做完了；有没有发出去，由调用方回读微信数据库确认。
"""

import ctypes
import os
import time

import numpy as np
import sounddevice as sd
import soundfile as sf

USER32 = ctypes.windll.user32
VK_RMENU = 0xA5
SCAN_RALT = 0x38
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
# 放音的最后这几秒不再交出去收消息：放完要马上松开右 Alt（微信语音最长 60 秒）
PLAY_TAIL = 2.0


class NotPressed(RuntimeError):
    """按录音键之前就停了：这条语音一定没发出去。"""


def output_device():
    selector = os.environ.get("XIAOQI_VOICE_OUTPUT_DEVICE", "CABLE Input").strip()
    if not selector:
        selector = "CABLE Input"
    apis = sd.query_hostapis()
    matches = [
        index
        for index, device in enumerate(sd.query_devices())
        if device["max_output_channels"] > 0
        and selector.casefold() in device["name"].casefold()
        and apis[device["hostapi"]]["name"] == "Windows WASAPI"
    ]
    if not matches:
        matches = [
            index
            for index, device in enumerate(sd.query_devices())
            if device["max_output_channels"] > 0
            and selector.casefold() in device["name"].casefold()
        ]
    if len(matches) < 1:
        raise RuntimeError(
            f"虚拟声卡播放设备无法匹配（期望包含 {selector!r}），请检查虚拟声卡设备与驱动"
        )
    return matches[0]


def current_chat(gui):
    uia = gui._get_uia()
    return uia.current_chat() if uia is not None else None


def assert_target(gui, target):
    if hasattr(gui, "bring_to_front"):
        try:
            gui.bring_to_front()
        except Exception:
            pass
    time.sleep(0.3)
    hwnd = USER32.GetForegroundWindow()
    titlebuf = ctypes.create_unicode_buffer(256)
    USER32.GetWindowTextW(hwnd, titlebuf, len(titlebuf))
    cur_title = titlebuf.value.strip()
    if not any(k in cur_title for k in ("微信", "WeChat", "Weixin", target)):
        if getattr(gui, "main_hwnd", None):
            USER32.SetForegroundWindow(gui.main_hwnd)
            time.sleep(0.3)
    name = current_chat(gui)
    if name is None or name != target:
        raise RuntimeError(f"聊天对象不匹配：期望 {target!r}，实际 {name!r}；已停止")
    return name


def load_wav(path):
    audio, rate = sf.read(str(path), dtype="float32", always_2d=True)
    if audio.size == 0 or rate <= 0:
        raise RuntimeError("无效或空白音频")
    mono = audio.mean(axis=1)
    try:
        import soxr

        resampled = soxr.resample(mono, rate, 48000)
    except Exception:
        count = int(round(len(mono) * 48000 / rate))
        resampled = np.interp(
            np.linspace(0, len(mono) - 1, count), np.arange(len(mono)), mono
        ).astype("float32")
    return np.column_stack([resampled, resampled])


def send(gui, target, wav, wait=time.sleep):
    """用机器人已绑定的 GUI 发一条语音：打开会话、核对会话名、按住右 Alt 把 WAV 放进虚拟声卡。

    放音不阻塞：按住右 Alt 期间用 wait 等（机器人传协作式等待，期间只收消息、不碰界面），
    最后 PLAY_TAIL 秒老实等放完，结束时一定松开右 Alt。
    按录音键之前出的错一律抛 NotPressed（一定没发出去）；按下之后出的错原样抛（结果不明）。
    返回只表示录音键按过、松开了，送没送到由调用方回读数据库。
    """
    try:
        audio = load_wav(wav)
        seconds = len(audio) / 48000
        # 录音 = 音频 + 1.2 秒留白，微信语音上限 60 秒
        if not 0.5 <= seconds <= 56:
            raise RuntimeError(f"安全限制：音频长度 {seconds:.1f} 秒，须为 0.5~56 秒")
        device = output_device()
        if not gui.open_chat(target, exact=True):
            raise RuntimeError("无法打开目标会话：" + repr(target))
        time.sleep(0.5)
        # 录音键是全局按键，落到前台窗口：按之前最后核对一次，拒绝模糊匹配
        assert_target(gui, target)
    except Exception as exc:
        raise NotPressed(f"{type(exc).__name__}: {exc}") from exc
    USER32.keybd_event(VK_RMENU, SCAN_RALT, KEYEVENTF_EXTENDEDKEY, 0)
    try:
        wait(0.7)
        sd.play(audio, 48000, device=device)
        wait(max(0.0, seconds - PLAY_TAIL))
        sd.wait()
        time.sleep(0.5)
    finally:
        try:
            sd.stop()  # 中途出错别让声卡接着放
        finally:
            USER32.keybd_event(VK_RMENU, SCAN_RALT, KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP, 0)
            time.sleep(0.1)
