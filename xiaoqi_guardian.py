"""独立 Python 守护启动器。仅对异常退出自动重启，正常/老大停止不重启。
不检测网络断线，不删除 wechatauto 缓存，不触碰聊天数据库。

机器人的标准输出/错误照常显示在控制台，同时按天写进 logs/bot_YYYYMMDD.log（保留 14 天），
异常退出时把退出码和最后几行错误输出记进 xiaoqi_guardian.log，崩溃现场不再丢。

- 异常退出按最近一小时的次数退避（15 秒起翻倍，最多 10 分钟），不会锁死不再重启。
- 机器人说已经有另一个在跑（单实例锁被占，多半是上次没杀干净的），等一分钟再试。
- 有 STOP_XIAOQI 文件就不启动。关控制台窗口算主动停机，写 STOP_XIAOQI（内容 console），
  开机自启到第二天 08:30 以后才把它作废。
- 进程还在但主循环卡住：每分钟只读看一眼 xiaoqi_runtime.db 里机器人的心跳（静默时段也照写），
  10 分钟没动就结束机器人进程树，按异常退出走退避重启。
- 守护自己进一个 Windows 作业对象：守护被结束时机器人跟着结束，不留占着单实例锁的孤儿。
- 每次退出都记一行"守护退出：原因"（含关控制台、Ctrl+Break、注销关机）；被直接强杀时记不了，
  下次启动看到上次没有这一行，会补记一句。
- 机器人结束后补发一次右 Alt 松开：它发语音时按住右 Alt，被强杀就松不开。
"""

import atexit
from collections import deque
from contextlib import closing
import datetime
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

import psutil

import xiaoqi_launcher as launcher
from xiaoqi_health import DB as RUNTIME_DB

HERE = Path(__file__).resolve().parent
MAIN = HERE / "xiaoqi_bot.py"
STOP = HERE / "STOP_XIAOQI"
LOG = HERE / "xiaoqi_guardian.log"
LOG_DIR = HERE / "logs"
KEEP_DAYS = 14
TAIL_LINES = 20
NORMAL_EXIT = (0, 130, 3221225786, -1073741510)  # 正常退出、Ctrl+C
ALREADY_RUNNING = 75  # 与 xiaoqi_bot.ALREADY_RUNNING_EXIT 一致
BUSY_RETRY_SECONDS = 60
CRASH_WINDOW = 3600
MAX_DELAY = 600
# 机器人主循环每 45 秒写一次心跳；最长的合法阻塞（唱歌、语音回复）约 90 秒
WATCH_SECONDS = 60
STALL_SECONDS = 600
END = "守护退出"
CTRL_CLOSE_EVENT = 2
CONSOLE_EVENTS = {
    1: "Ctrl+Break",
    CTRL_CLOSE_EVENT: "控制台窗口被关闭",
    5: "用户注销",
    6: "系统关机",
}
_JOB = None  # 作业对象句柄，守护活着就一直开着
_BOT = None  # 正在跑的机器人进程，守护退出时据此收尾
_ENDED = False
_END_LOCK = threading.Lock()


def die_with_me():
    """把守护自己放进"句柄关了就结束全部成员"的作业对象，之后启动的机器人自动在里面。"""
    global _JOB
    if sys.platform != "win32":
        return
    try:
        import win32api
        import win32job

        job = win32job.CreateJobObject(None, "")
        info = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, info)
        win32job.AssignProcessToJobObject(job, win32api.GetCurrentProcess())
        _JOB = job
    except Exception as ex:
        log(f"作业对象设置失败（守护被强杀时机器人可能留成孤儿）：{type(ex).__name__} {ex}")


def watch_console():
    """关控制台、Ctrl+Break、注销关机时系统只给几秒：记原因、结束机器人、松开右 Alt。
    Ctrl+C 不在这里处理，照常抛 KeyboardInterrupt 由主循环收尾。"""
    if sys.platform != "win32":
        return
    import win32api

    win32api.SetConsoleCtrlHandler(_console_event, True)


def _console_event(event):
    if event == CTRL_CLOSE_EVENT:
        # 老大关窗口就是要停：写 STOP_XIAOQI 挡住每 15 分钟的自启，到第二天早上那轮自启为止
        STOP.write_text(launcher.CONSOLE_STOP, encoding="utf-8")
        finish(CONSOLE_EVENTS[event] + "，已写 STOP_XIAOQI（明早 08:30 后的自启才会再拉起）")
    elif event in CONSOLE_EVENTS:
        finish(CONSOLE_EVENTS[event])
    return False


def _at_exit():
    error = getattr(sys, "last_value", None)  # 守护自己没接住的异常
    finish(f"守护自己出错 {type(error).__name__}: {error}" if error else "正常结束")


def finish(reason):
    """守护要走了：结束还在跑的机器人进程树，补发右 Alt 松开，记一行"守护退出：原因"。只做一次。
    整段持锁：控制台事件在别的线程里收尾时，主循环等它做完再看 _ended()，"守护退出"总是最后一行。"""
    global _ENDED
    with _END_LOCK:
        if _ENDED:
            return
        _ENDED = True
        if _BOT is not None and _BOT.poll() is None:
            kill_tree(_BOT.pid)
            reason += "，已结束机器人"
        launcher.release_right_alt()
        log(f"{END}：{reason}")


def _ended():
    with _END_LOCK:
        return _ENDED


def kill_tree(pid):
    """结束机器人和它拉起的子进程（语音合成、点歌制作、浏览器……）。先杀机器人，免得它再拉新的。"""
    try:
        root = psutil.Process(pid)
        procs = [root, *root.children(recursive=True)]
    except psutil.NoSuchProcess:
        return
    for proc in procs:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(procs, timeout=10)


def last_beat():
    """机器人最后一次心跳（health 表 component='bot' 的 last_ok），只读打开；还没有库就是 None。"""
    if not RUNTIME_DB.exists():
        return None
    uri = RUNTIME_DB.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as con:
        row = con.execute("SELECT last_ok FROM health WHERE component='bot'").fetchone()
    return row[0] if row else None


def watch_heartbeat(proc, done):
    """进程还活着、心跳却 STALL_SECONDS 秒没动：记一行，结束机器人进程树，交给主循环按异常退出重启。
    刚启动还没写心跳、电脑刚睡醒，都从那一刻起算；读不到库的那一轮不下结论。"""
    base = prev = time.time()
    warned = False
    while not done.wait(WATCH_SECONDS):
        now = time.time()
        if now - prev > 3 * WATCH_SECONDS:  # 一分钟一看却隔了好几分钟：电脑睡过，从醒来重新算
            base = now
        prev = now
        try:
            beat = last_beat()
        except sqlite3.Error as ex:
            if not warned:
                log(f"读不到机器人心跳（{type(ex).__name__}: {ex}），这一轮先不判断")
                warned = True
            continue
        stale = now - max(beat or 0, base)
        if stale > STALL_SECONDS and proc.poll() is None:
            log(f"机器人心跳停了 {int(stale)} 秒，强制重启")
            kill_tree(proc.pid)
            return


def _check_last_exit():
    """上次守护被直接强杀（任务管理器、结束进程树、断电）时什么都记不下：这里补一句。"""
    try:
        lines = LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return
    if lines and END not in lines[-1]:
        log(f"上次守护没有留下退出记录（被强制结束、断电或关机），最后一行：{lines[-1][:80]}")


def log(line):
    stamped = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S") + " " + line
    print(stamped, flush=True)
    with LOG.open("a", encoding="utf-8") as out:
        out.write(stamped + "\n")


class BotLog:
    """按天切文件；两个输出线程共用，写入加锁。"""

    def __init__(self, folder):
        self.folder = Path(folder)
        self._lock = threading.Lock()
        self._day = None
        self._file = None

    def write(self, text):
        now = datetime.datetime.now()
        with self._lock:
            day = now.strftime("%Y%m%d")
            if day != self._day:
                self._open(day)
            self._file.write(now.strftime("%H:%M:%S ") + text)
            self._file.flush()

    def _open(self, day):
        if self._file is not None:
            self._file.close()
        self.folder.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - KEEP_DAYS * 86400
        for old in self.folder.glob("bot_*.log"):
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
        self._file = (self.folder / f"bot_{day}.log").open("a", encoding="utf-8")
        self._day = day

    def close(self):
        with self._lock:
            if self._file is not None:
                self._file.close()
                self._file = None


def _pump(stream, console, botlog, tail=None):
    for raw in iter(stream.readline, b""):
        line = raw.decode("utf-8", errors="replace")
        if not line.endswith("\n"):
            line += "\n"
        console.write(line)
        console.flush()
        botlog.write(line)
        if tail is not None:
            tail.append(line.rstrip())
    stream.close()


def run_bot(cmd, env=None, log_dir=None):
    """运行一次机器人，输出同时进控制台和日志文件，旁边盯着心跳；返回 (退出码, 最后几行 stderr)。"""
    global _BOT
    botlog = BotLog(log_dir or LOG_DIR)
    tail = deque(maxlen=TAIL_LINES)
    proc = _BOT = subprocess.Popen(
        cmd, cwd=str(HERE), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    done = threading.Event()
    pumps = [
        threading.Thread(target=_pump, args=(proc.stdout, sys.stdout, botlog), daemon=True),
        threading.Thread(target=_pump, args=(proc.stderr, sys.stderr, botlog, tail), daemon=True),
    ]
    for t in [*pumps, threading.Thread(target=watch_heartbeat, args=(proc, done), daemon=True)]:
        t.start()
    try:
        code = proc.wait()
    finally:
        done.set()
        for t in pumps:
            t.join(timeout=5)
        botlog.close()
        launcher.release_right_alt()
    return code, list(tail)


def main():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):  # GBK 控制台遇到表情符号不至于让守护本身崩掉
            stream.reconfigure(errors="replace")
    _check_last_exit()
    log("启动已配置的微信机器人守护进程")
    crashes = deque()
    busy = False
    try:
        while True:
            if STOP.exists():
                finish("有 STOP_XIAOQI 文件，不启动机器人（删掉它或用 scripts/restart.py 重启）")
                return 0
            if not busy:
                log("启动机器人；正常退出/老大停止后不会重启")
            child_env = os.environ.copy()
            child_env.setdefault("XIAOQI_VOICE_ENABLE", "1")
            child_env.setdefault("XIAOQI_VOICE_SCOPE", "all")
            child_env.setdefault("XIAOQI_VOICE_TARGETS", "*")
            child_env["PYTHONIOENCODING"] = "utf-8"
            code, tail = run_bot([sys.executable, "-u", str(MAIN), "--send"], child_env)
            if _ended():  # 关控制台之类已经收过尾了，不再当成崩溃重启
                return 0
            if code in NORMAL_EXIT:
                finish(f"机器人正常停止或人工中断（退出码 {code}），不重启")
                return 0
            if code == ALREADY_RUNNING:
                if not busy:
                    log(f"已经有一个机器人在跑，每 {BUSY_RETRY_SECONDS} 秒再试，等它退出后接手")
                busy = True
                delay = BUSY_RETRY_SECONDS
            else:
                busy = False
                log(
                    f"机器人退出码 {code}，最后的错误输出：\n"
                    + ("\n".join("    " + x for x in tail) if tail else "    （没有错误输出）")
                )
                now = time.monotonic()
                crashes.append(now)
                while crashes and now - crashes[0] > CRASH_WINDOW:
                    crashes.popleft()
                delay = min(MAX_DELAY, 15 * 2 ** (len(crashes) - 1))
                log(
                    f"机器人意外退出（退出码 {code}），{delay}秒后尝试重启，一小时内第{len(crashes)}次"
                )
            time.sleep(delay)
    except KeyboardInterrupt:
        finish("控制台 Ctrl+C")
        return 0


if __name__ == "__main__":
    die_with_me()
    watch_console()
    atexit.register(_at_exit)
    sys.exit(main())
