"""重启或停止机器人。

先写 STOP_XIAOQI 让机器人自己收尾退出（守护见它正常退出也会走）；等不到就强制结束，
在守护日志里记一行，并补发右 Alt 松开（机器人发语音时按着它）。
最后把守护、启动器和停在“按任意键继续”的控制台窗口按进程树一起结束。
重启时跟双击 RUN_XIAOQI.cmd 一样新开控制台，启动器会删掉 STOP_XIAOQI。

    .venv\\Scripts\\python.exe scripts\\restart.py            重启
    .venv\\Scripts\\python.exe scripts\\restart.py --stop     只停（留着 STOP_XIAOQI，开机自启也不会拉起来）
    .venv\\Scripts\\python.exe scripts\\restart.py --dry-run  只列出会动哪些进程
"""

import argparse
import os
from pathlib import Path
import sys
import time

import psutil

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import xiaoqi_guardian as guardian  # noqa: E402
import xiaoqi_launcher as launcher  # noqa: E402


def _args(proc):
    try:
        return [a.lower() for a in proc.cmdline()]
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return []


def _is_bot(proc):
    return "xiaoqi_bot.py" in [Path(a).name for a in _args(proc)[:3]]


def _ours(proc):
    """启动链上的进程：跑启动器/守护/机器人的 python，或者跑批处理的 cmd /c（关了就是关掉那个控制台窗口）。"""
    args = _args(proc)
    if not args:
        return False
    if Path(args[0]).name == "cmd.exe":
        return "/c" in args
    names = [Path(a).name for a in args[:3]]
    if "xiaoqi_launcher.py" in names:
        # 只认不带模式参数的（--brain 记忆面板之类不动）
        return not any(a.startswith("--") for a in args[1:])
    return any(script in names for script in launcher.BOT_SCRIPTS)


def consoles(procs):
    """每个守护/机器人往上找到启动链的最顶上那个进程（不含自己和自己的祖先）。"""
    mine = {os.getpid(), *(p.pid for p in psutil.Process().parents())}
    tops = {}
    for proc in procs:
        top = proc
        try:
            parent = top.parent()
            while parent is not None and parent.pid not in mine and _ours(parent):
                top, parent = parent, parent.parent()
        except psutil.NoSuchProcess:
            pass
        if top.pid not in mine:
            tops[top.pid] = top
    return list(tops.values())


def _tree(proc):
    try:
        return [*proc.children(recursive=True), proc]
    except psutil.NoSuchProcess:
        return []


def _describe(proc):
    return f"{proc.pid} {' '.join(_args(proc))[:120]}"


def stop(timeout, dry_run=False):
    """停掉机器人和守护。返回 True 表示现在没有机器人在跑。"""
    procs = launcher.bot_processes()
    if not procs:
        print("机器人没在跑")
        return True
    tops = consoles(procs)
    print("会结束这些进程树：")
    for top in tops:
        for proc in _tree(top):
            print("   ", _describe(proc))
    if dry_run:
        return False
    launcher.STOP.write_text("restart", encoding="utf-8")
    bots = [p for p in procs if _is_bot(p)]
    print(f"已写 STOP_XIAOQI，等机器人收尾退出（最多 {timeout} 秒）……")
    _gone, alive = psutil.wait_procs(bots, timeout=timeout)
    if alive:
        print("机器人没按时退出，强制结束")
    else:
        # 守护看到正常退出会自己走，给它几秒
        psutil.wait_procs([p for p in procs if not _is_bot(p)], timeout=10)
    leftover = [p for top in tops for p in _tree(top) if p.is_running()]
    for proc in leftover:
        try:
            proc.kill()
        except psutil.NoSuchProcess:
            pass
    psutil.wait_procs(leftover, timeout=10)
    if alive:  # 守护是被直接杀掉的，自己记不了
        guardian.log(
            f"{guardian.END}：scripts/restart.py 强制结束（机器人 {timeout} 秒没自己退出）"
        )
    if launcher.release_right_alt():
        print("右 Alt 还按着，已补发松开")
    still = launcher.bot_processes()
    for proc in still:
        print("还没结束：", _describe(proc))
    return not still


def start(wait=30):
    launcher.open_console()
    print("已新开控制台启动 RUN_XIAOQI.cmd（启动器会删掉 STOP_XIAOQI）")
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if any(_is_bot(p) for p in launcher.bot_processes()):
            print("机器人进程已起来，启动日志看新窗口或 logs/bot_日期.log")
            return True
        time.sleep(1)
    print(f"{wait} 秒内没看到机器人进程，去新窗口看看出了什么错")
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="重启/停止微信机器人")
    parser.add_argument("--stop", action="store_true", help="只停，不重新启动")
    parser.add_argument("--dry-run", action="store_true", help="只列出会结束的进程")
    parser.add_argument("--timeout", type=int, default=90, help="等机器人自己退出的秒数")
    args = parser.parse_args(argv)
    stopped = stop(args.timeout, args.dry_run)
    if args.dry_run:
        print(
            "（dry-run：什么都没动）"
            + ("" if args.stop else "；之后会启动 RUN_XIAOQI.cmd（启动器删掉 STOP_XIAOQI）")
        )
        return 0
    if not stopped:
        print("还有机器人进程没结束，不启动新的")
        return 1
    if args.stop:
        print("已停止；STOP_XIAOQI 留着，重启用 scripts/restart.py")
        return 0
    return 0 if start() else 1


if __name__ == "__main__":
    raise SystemExit(main())
