"""开机、每天 8:33 起每 15 分钟，把小鲸鱼需要的东西拉起来，已经在跑的不动。

顺序：微信 → 只有登录小窗、没有主窗口时点“进入微信” → 等主窗口 → 机器人（RUN_XIAOQI.cmd，
带控制台窗口；有 STOP_XIAOQI 不起）→ 记忆面板（后台）。
关控制台窗口留下的 STOP_XIAOQI（内容 console）只挡到第二天：8:30 以后看到 8:30 以前写的就删掉照常起。
点不了“进入微信”（锁屏时鼠标动不了等）就跳过，照常往下起。
由计划任务 XiaoqiAutostart 用 pythonw 调用；日志在 tools_scripts/autostart.log，什么都没做的一轮不记。
"""

from __future__ import annotations

import ctypes
from datetime import datetime
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import win32api
import win32con
import win32gui
import win32process

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import xiaoqi_launcher as launcher  # noqa: E402  找进程、开控制台跟 scripts/restart.py 共用

LOG = Path(__file__).with_name("autostart.log")


def _find_weixin() -> Path:
    candidates = [
        os.environ.get("WEIXIN_PATH", ""),
        r"C:\software\Weixin\Weixin.exe",
        r"C:\Program Files\Tencent\Weixin\Weixin.exe",
        r"C:\Program Files (x86)\Tencent\Weixin\Weixin.exe",
    ]
    for item in candidates:
        if item and Path(item).is_file():
            return Path(item)
    return Path(r"C:\software\Weixin\Weixin.exe")


WEIXIN = _find_weixin()
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
DETACHED = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
MORNING = (8, 30)  # 关窗口停机挡到第二天这个点（每天 8:30 定时开机，8:33 那轮自启）


def log(msg: str) -> None:
    with LOG.open("a", encoding="utf-8") as f:
        f.write(f"{time.strftime('%m-%d %H:%M:%S')} {msg}\n")


def running(*scripts: str) -> bool:
    """有没有进程正在跑这些脚本/程序（看命令行里的参数，不是子串，免得把自己算进去）。"""
    for p in psutil.process_iter(["cmdline"]):
        if p.pid == psutil.Process().pid:
            continue
        args = [Path(a).name.lower() for a in (p.info["cmdline"] or [])[:3]]
        if any(s.lower() in args for s in scripts):
            return True
    return False


def weixin_windows() -> list[tuple[int, int, int]]:
    """可见的微信顶层窗口：(hwnd, 宽, 高)。"""
    pids = {
        p.pid
        for p in psutil.process_iter(["name"])
        if (p.info["name"] or "").lower() == "weixin.exe"
    }
    out = []

    def visit(hwnd, _):
        if (
            win32gui.IsWindowVisible(hwnd)
            and win32process.GetWindowThreadProcessId(hwnd)[1] in pids
        ):
            left, top, right, bottom = win32gui.GetWindowRect(hwnd)
            if right - left > 150 and bottom - top > 150:
                out.append((hwnd, right - left, bottom - top))

    win32gui.EnumWindows(visit, None)
    return out


def main_window() -> bool:
    return any(w >= 600 for _, w, _ in weixin_windows())


def login_window() -> int | None:
    small = [h for h, w, hgt in weixin_windows() if w < 600 and hgt > w]
    return small[0] if small else None


def click_enter(hwnd: int) -> None:
    """先按回车；不行再按 UIA 找“进入微信”；最后点按钮的大致位置。"""
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001 - 后台进程抢不到前台时照样往下试
        pass
    win32api.keybd_event(win32con.VK_RETURN, 0, 0, 0)
    win32api.keybd_event(win32con.VK_RETURN, 0, win32con.KEYEVENTF_KEYUP, 0)
    if wait(main_window, 8):
        log("回车进入了微信")
        return
    try:
        import uiautomation as auto
        from wechatauto.accessibility import AccessibilityGate

        AccessibilityGate._hot_activate_accessibility(hwnd)
        button = auto.ControlFromHandle(hwnd).ButtonControl(Name="进入微信")
        if button.Exists(3):
            button.Click(simulateMove=False)
            if wait(main_window, 8):
                log("UIA 点到了“进入微信”")
                return
    except Exception as exc:  # noqa: BLE001
        log(f"UIA 没找到按钮：{type(exc).__name__}")
    left, top, right, bottom = win32gui.GetWindowRect(hwnd)
    x, y = (left + right) // 2, top + int((bottom - top) * 0.70)
    win32api.SetCursorPos((x, y))
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTDOWN, 0, 0)
    win32api.mouse_event(win32con.MOUSEEVENTF_LEFTUP, 0, 0)
    log(f"按位置点了 ({x},{y})")


def console_stop_expired(now: datetime | None = None) -> bool:
    """关控制台窗口写的 STOP_XIAOQI：今天 8:30 以后、而它是 8:30 以前写的，就作废了。"""
    try:
        if launcher.STOP.read_text(encoding="utf-8").strip() != launcher.CONSOLE_STOP:
            return False
        written = launcher.STOP.stat().st_mtime
    except FileNotFoundError:
        return False
    now = now or datetime.now()
    morning = now.replace(hour=MORNING[0], minute=MORNING[1], second=0, microsecond=0)
    return now >= morning and written < morning.timestamp()


def wait(check, seconds: float) -> bool:
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return True
        time.sleep(1)
    return check()


def main() -> None:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # 坐标按物理像素算
    if not running("Weixin.exe"):
        subprocess.Popen([str(WEIXIN)], cwd=str(WEIXIN.parent))
        log("启动了微信")
        wait(lambda: login_window() or main_window(), 60)
    # 主窗口在就是登录着：每 15 分钟一轮，别去按别的竖窄窗口（图片查看、弹出的聊天窗）
    hwnd = None if main_window() else login_window()
    if hwnd:
        try:
            click_enter(hwnd)
        except Exception as exc:  # noqa: BLE001 - 锁屏时鼠标动不了、窗口刚被关掉，都不能挡住后面启动机器人
            log(f"点“进入微信”没成功，跳过：{type(exc).__name__}: {exc}")
        if not wait(main_window, 120):
            log("两分钟没看到微信主窗口，机器人照常启动，它会自己重试；15 分钟后再点一次")
    if console_stop_expired():
        launcher.STOP.unlink()
        log("关控制台窗口留下的 STOP_XIAOQI 到第二天早上了，删掉照常启动")
    # 有 STOP_XIAOQI 不起也不记：每 15 分钟一轮，停着的那一夜会记满屏
    if not launcher.bot_processes() and not launcher.STOP.exists():
        launcher.open_console()
        log("启动了机器人")
    if not launcher.port_open(launcher.BRAIN_PORT):
        subprocess.Popen(
            [str(PYTHONW), "xiaoqi_launcher.py", "--brain"], cwd=str(ROOT), creationflags=DETACHED
        )
        log("启动了记忆面板")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        log(f"出错：{type(exc).__name__}: {exc}")
        sys.exit(1)
