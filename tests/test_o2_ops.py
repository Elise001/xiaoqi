"""o2 守护与自启：心跳卡死检测、守护退出记录、面板单实例、自启点不了登录照常起机器人。"""

from contextlib import redirect_stdout
from datetime import datetime, timedelta
import importlib.util
import io
import os
from pathlib import Path
import runpy
import socket
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from support import PROJECT, IsolatedCase

import pywintypes
import psutil

import xiaoqi_brain
import xiaoqi_guardian as guardian
import xiaoqi_launcher as launcher

_spec = importlib.util.spec_from_file_location(
    "autostart", PROJECT / "tools_scripts" / "autostart.py"
)
autostart = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(autostart)


def _health_db(path, last_ok):
    with sqlite3.connect(path, isolation_level=None) as con:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE health (component TEXT PRIMARY KEY, status TEXT, last_ok REAL)")
        con.execute("INSERT INTO health VALUES ('bot','ok',?)", (last_ok,))
    con.close()


class HeartbeatWatchTests(unittest.TestCase):
    """真起一个假机器人进程，心跳库放临时目录，检查间隔和超时缩到秒级。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "xiaoqi_runtime.db"
        for name, value in (
            ("RUNTIME_DB", self.db),
            ("LOG", self.root / "guardian.log"),
            ("WATCH_SECONDS", 0.2),
            ("STALL_SECONDS", 1.5),
        ):
            patcher = patch.object(guardian, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_fake_bot(self, script):
        env = dict(os.environ, PYTHONIOENCODING="utf-8")
        cmd = [sys.executable, "-c", script, str(self.db)]
        return guardian.run_bot(cmd, env, log_dir=self.root / "logs")

    def guardian_log(self):
        path = self.root / "guardian.log"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_stalled_heartbeat_kills_the_whole_tree(self):
        _health_db(self.db, time.time() - 3600)
        script = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print('grandchild', child.pid, flush=True)\n"
            "time.sleep(60)\n"
        )
        started = time.monotonic()
        with patch.object(sys, "stdout", Mock()) as out:
            code, _tail = self.run_fake_bot(script)
        self.assertLess(time.monotonic() - started, 20)
        self.assertNotIn(code, guardian.NORMAL_EXIT)  # 走异常退出的退避重启
        self.assertIn("心跳停了", self.guardian_log())
        printed = "".join(c.args[0] for c in out.write.call_args_list)
        grandchild = int(printed.split("grandchild")[1].split()[0])
        self.assertFalse(psutil.pid_exists(grandchild) and psutil.Process(grandchild).is_running())

    def test_fresh_heartbeat_keeps_the_bot(self):
        _health_db(self.db, time.time())
        script = (
            "import sqlite3, sys, time\n"
            "for _ in range(15):\n"
            "    con = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
            "    con.execute(\"UPDATE health SET last_ok=? WHERE component='bot'\", (time.time(),))\n"
            "    con.close()\n"
            "    time.sleep(0.2)\n"
        )
        code, tail = self.run_fake_bot(script)  # 跑约 3 秒，超过 STALL_SECONDS
        self.assertEqual((code, tail), (0, []))
        self.assertEqual(self.guardian_log(), "")  # 没超时，也没有读不到库


class GuardianExitTests(IsolatedCase):
    def test_missing_exit_line_is_noted_once(self):
        guardian.LOG.write_text(
            "2026-10-31 14:09:12 启动机器人；正常退出/老大停止后不会重启\n", encoding="utf-8"
        )
        guardian.STOP.write_text("1")
        with patch.object(launcher, "release_right_alt", lambda: False):
            self.assertEqual(guardian.main(), 0)
            self.assertEqual(guardian.main(), 0)
        lines = guardian.LOG.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sum("上次守护没有留下退出记录" in x for x in lines), 1)
        self.assertIn("14:09:12", lines[1])
        self.assertIn(guardian.END + "：有 STOP_XIAOQI", lines[-2])


class ConsoleCloseTests(IsolatedCase):
    """老大的用法：双击桌面"启动小鲸鱼.bat"启动，直接关控制台窗口停机。"""

    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(launcher, "release_right_alt", lambda: False))

    def test_closing_the_window_is_a_soft_stop(self):
        self.assertFalse(guardian._console_event(guardian.CTRL_CLOSE_EVENT))
        self.assertEqual(guardian.STOP.read_text(encoding="utf-8"), launcher.CONSOLE_STOP)
        self.assertIn("控制台窗口被关闭", guardian.LOG.read_text(encoding="utf-8"))

    def test_ctrl_break_does_not_write_stop(self):
        guardian._console_event(1)
        self.assertFalse(guardian.STOP.exists())

    def test_double_click_starts_once_and_clears_stop(self):
        launcher.STOP.write_text(launcher.CONSOLE_STOP, encoding="utf-8")
        call = Mock(return_value=0)
        with (
            patch.dict(os.environ, {"DEEPSEEK_API_KEY": "fixture"}),
            patch.object(launcher.subprocess, "call", call),
            redirect_stdout(io.StringIO()) as out,
        ):
            with patch.object(launcher, "bot_processes", lambda: [SimpleNamespace(pid=4242)]):
                self.assertEqual(launcher.main([]), 0)
            self.assertIn("小鲸鱼已经在运行", out.getvalue())
            call.assert_not_called()
            self.assertTrue(launcher.STOP.exists())  # 已经在跑：什么都不动
            with patch.object(launcher, "bot_processes", lambda: []):
                self.assertEqual(launcher.main([]), 0)
        self.assertFalse(launcher.STOP.exists())
        self.assertIn("xiaoqi_guardian.py", call.call_args.args[0])


class DashboardSingleInstanceTests(unittest.TestCase):
    def test_port_probe(self):
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen()
            port = server.getsockname()[1]
            self.assertTrue(launcher.port_open(port))
        self.assertFalse(launcher.port_open(port))

    def test_second_panel_exits_before_loading_anything(self):
        cwd = os.getcwd()
        with (
            patch.object(launcher, "port_open", lambda port: True),
            patch.object(xiaoqi_brain, "init", Mock(side_effect=AssertionError("不该加载记忆库"))),
            patch.object(sys, "stdout", Mock()) as out,
            self.assertRaises(SystemExit) as stopped,
        ):
            runpy.run_module("xiaoqi_brain.dashboard", run_name="__main__")
        self.assertEqual(stopped.exception.code, 0)
        self.assertEqual(os.getcwd(), cwd)
        self.assertIn("记忆面板已经在跑", "".join(c.args[0] for c in out.write.call_args_list))


class AutostartTests(IsolatedCase):
    """不碰真窗口：微信窗口、按键、鼠标全换成桩，重放 10-31 08:32 那次 SetCursorPos 报错。"""

    def run_autostart(self, windows):
        self.keys, self.clicks = [], []

        def no_cursor(_pos):
            raise pywintypes.error(0, "SetCursorPos", "No error message is available")

        fake_api = SimpleNamespace(
            keybd_event=lambda *a: self.keys.append(a),
            SetCursorPos=no_cursor,
            mouse_event=lambda *a: self.clicks.append(a),
        )
        fake_gui = SimpleNamespace(
            ShowWindow=lambda *a: None,
            SetForegroundWindow=lambda *a: None,
            GetWindowRect=lambda hwnd: (1104, 531, 1454, 1006),
        )
        fake_dpi = SimpleNamespace(
            windll=SimpleNamespace(shcore=SimpleNamespace(SetProcessDpiAwareness=lambda v: 0))
        )
        self.console = Mock()
        log = self.root / "autostart.log"
        with (
            patch.object(autostart, "LOG", log),
            patch.object(autostart, "running", lambda *names: True),
            patch.object(autostart, "weixin_windows", lambda: windows),
            patch.object(autostart, "wait", lambda check, seconds: check()),
            patch.object(autostart, "win32api", fake_api),
            patch.object(autostart, "win32gui", fake_gui),
            patch.object(autostart, "ctypes", fake_dpi),
            patch.dict(sys.modules, {"uiautomation": None}),  # UIA 那步直接失败
            patch.object(launcher, "bot_processes", lambda: []),
            patch.object(launcher, "open_console", self.console),
            patch.object(launcher, "port_open", lambda port: True),
        ):
            autostart.main()
        return log.read_text(encoding="utf-8") if log.exists() else ""

    def test_cursor_error_skips_click_and_still_starts_bot(self):
        text = self.run_autostart([(263692, 350, 475)])  # 只有登录小窗
        self.assertTrue(self.keys)  # 回车试过
        self.assertEqual(self.clicks, [])
        self.assertIn("SetCursorPos", text)
        self.assertIn("启动了机器人", text)
        self.console.assert_called_once()

    def test_console_stop_lasts_until_next_morning(self):
        today = datetime(2026, 11, 1)

        def stop(text, written):
            launcher.STOP.write_text(text, encoding="utf-8")
            os.utime(launcher.STOP, (written.timestamp(), written.timestamp()))

        evening = today - timedelta(hours=0, minutes=12)  # 10-31 23:48 关的窗口
        stop(launcher.CONSOLE_STOP, evening)
        self.assertFalse(autostart.console_stop_expired(today.replace(hour=8)))  # 08:00 还挡着
        self.assertTrue(autostart.console_stop_expired(today.replace(hour=8, minute=33)))
        stop(launcher.CONSOLE_STOP, today.replace(hour=10))  # 白天关的：挡到明早
        self.assertFalse(autostart.console_stop_expired(today.replace(hour=23)))
        stop("restart", evening)  # restart.py --stop、老大停止：一直有效
        self.assertFalse(autostart.console_stop_expired(today.replace(hour=8, minute=33)))

        class Morning(datetime):
            @classmethod
            def now(cls, tz=None):
                return today.replace(hour=8, minute=33)

        stop(launcher.CONSOLE_STOP, evening)
        with patch.object(autostart, "datetime", Morning):
            text = self.run_autostart([(66980, 952, 1510)])
        self.assertFalse(launcher.STOP.exists())
        self.assertIn("删掉照常启动", text)
        self.console.assert_called_once()

    def test_logged_in_wechat_is_left_alone(self):
        text = self.run_autostart([(66980, 952, 1510), (5, 400, 700)])  # 主窗口在，另有一个竖窄窗
        self.assertEqual((self.keys, self.clicks), ([], []))
        self.assertNotIn("进入微信", text)
        self.console.assert_called_once()


if __name__ == "__main__":
    unittest.main()
