"""Load this installation's local configuration and run the selected entry point."""

import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
STOP = ROOT / "STOP_XIAOQI"
# 关控制台窗口时守护写进 STOP_XIAOQI 的内容：只挡到第二天早上那轮自启（见 tools_scripts/autostart.py）。
# 别的内容（restart.py --stop、老大私聊停止）一直有效，直到手动启动
CONSOLE_STOP = "console"
RUN_CMD = ROOT / "RUN_XIAOQI.cmd"
BOT_SCRIPTS = ("xiaoqi_guardian.py", "xiaoqi_bot.py")
BRAIN_PORT = 5678  # 记忆面板
VK_RMENU, SCAN_RALT = 0xA5, 0x38  # 右 Alt，与 xiaoqi_voice_sender 一致

# 国内接口直连，不走本机代理（Clash 一抖，DeepSeek/通义就全挂）；谷歌新闻、维基照旧走代理。
# 写主域名即可：httpx 与 urllib 都按后缀匹配子域名（deepseek.com 覆盖 api.deepseek.com）。
DIRECT_HOSTS = (
    "localhost",
    "127.0.0.1",
    "deepseek.com",
    "aliyuncs.com",
    "cn.bing.com",
    "chinanews.com.cn",
    "163.com",
    "126.net",
    "baidu.com",
    "bdstatic.com",
    "weibo.com",
    "weibo.cn",
    "sinaimg.cn",
    "douyin.com",
    "bilibili.com",
    "bilivideo.com",  # B站音视频 CDN（upos-*.bilivideo.com），点歌取音轨
    "zhihu.com",
    "qq.com",  # QQ音乐搜索/取地址（u.y.qq.com）、音频和微信表情 CDN（*.tc.qq.com）
    "kugou.com",  # 酷狗搜索、播放地址和音频 CDN
    # 分享链接解析
    "hdslb.com",
    "bilivideo.cn",
    "b23.tv",
    "bili2233.cn",
    "douyinvod.com",
    "douyinpic.com",
    "snssdk.com",
    "iesdouyin.com",
    "weibocdn.com",
    "t.cn",
    "xiaohongshu.com",
    "xhscdn.com",
    "xhscdn.net",
    "xhslink.com",
)


def _no_proxy(env):
    """把 DIRECT_HOSTS 并进已有的 NO_PROXY（大小写两种写法都认），去重保序。"""
    current = env.pop("NO_PROXY", "") + "," + env.pop("no_proxy", "")
    hosts = []
    for host in [*current.split(","), *DIRECT_HOSTS]:
        host = host.strip()
        if host and host not in hosts:
            hosts.append(host)
    return ",".join(hosts)


def runtime_environment(base=None):
    env = dict(os.environ if base is None else base)
    secrets = ROOT / "private" / "secrets.json"
    if secrets.is_file():
        for key, value in json.loads(secrets.read_text(encoding="utf-8-sig")).items():
            if (
                key
                in {
                    "DEEPSEEK_API_KEY",
                    "DASHSCOPE_API_KEY",
                    "XIAOQI_VISION_MODEL",
                    "XIAOQI_TIEBA_STUDY",
                }
                and value
            ):
                env.setdefault(key, str(value))
    paths = ROOT / "private" / "runtime_paths.json"
    if paths.is_file():
        data = json.loads(paths.read_text(encoding="utf-8-sig"))
        keys = {
            "voice_profile": "XIAOQI_VOICE_PROFILE",
            "asr_python": "XIAOQI_ASR_PYTHON",
            "asr_model": "XIAOQI_ASR_MODEL",
            "voice_output_device": "XIAOQI_VOICE_OUTPUT_DEVICE",
        }
        for key, target in keys.items():
            if data.get(key):
                env.setdefault(target, str(data[key]))
        for key, target in {
            "voice_enable": "XIAOQI_VOICE_ENABLE",
            "voice_scope": "XIAOQI_VOICE_SCOPE",
            "voice_targets": "XIAOQI_VOICE_TARGETS",
        }.items():
            if key in data and data[key] is not None:
                val = "1" if data[key] is True else ("0" if data[key] is False else str(data[key]))
                env.setdefault(target, val)
        for key, target in {
            "voice_input_private": "XIAOQI8_VOICE_PRIVATE",
            "voice_input_group": "XIAOQI8_VOICE_GROUP",
        }.items():
            if key in data:
                env.setdefault(target, "1" if data[key] else "0")
    env.setdefault("XIAOQI_VOICE_ENABLE", "1")
    env.setdefault("XIAOQI_VOICE_SCOPE", "all")
    env.setdefault("XIAOQI_VOICE_TARGETS", "*")
    env.setdefault("XIAOQI_VOICE_OUTPUT_DEVICE", "CABLE Input")
    # numpy 的 OpenBLAS 默认按核数（32）开线程、每个线程预占缓冲：一 import 就是 750 MB。
    # 记忆检索只是几百条向量点积，单线程足够
    env.setdefault("OPENBLAS_NUM_THREADS", "1")
    env.setdefault("OMP_NUM_THREADS", "1")
    env["NO_PROXY"] = _no_proxy(env)
    env["PYTHONIOENCODING"] = "utf-8"
    env["WECHATAUTO_RHYTHM"] = "off"
    return env


def bot_processes():
    """正在跑的守护和机器人进程（看命令行前三个参数里的脚本名，不按子串，免得把别的算进去）。"""
    import psutil

    found = []
    for proc in psutil.process_iter(["cmdline"]):
        if proc.pid == os.getpid():
            continue
        args = [Path(a).name.lower() for a in (proc.info["cmdline"] or [])[:3]]
        if any(script in args for script in BOT_SCRIPTS):
            found.append(proc)
    return found


def port_open(port):
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


def release_right_alt():
    """机器人发语音时按住右 Alt；它被强杀就松不开，整个系统的右 Alt 一直按着。确实按着才补发松开。"""
    if sys.platform != "win32":
        return False
    import ctypes

    user32 = ctypes.windll.user32
    user32.GetAsyncKeyState.restype = ctypes.c_short
    if not user32.GetAsyncKeyState(VK_RMENU) & 0x8000:
        return False
    user32.keybd_event(VK_RMENU, SCAN_RALT, 0x0001 | 0x0002, 0)  # EXTENDEDKEY | KEYUP
    return True


def _copy_if_missing(src, dst):
    if dst.exists() or not src.is_file():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return True


def _is_placeholder(val):
    s = str(val or "").strip()
    return not s or s.startswith("请填写")


def _detect_wechat_account():
    try:
        from wechatauto import list_accounts

        accounts = list_accounts()
        return accounts[0] if accounts else None
    except Exception:
        return None


def ensure_initialized(interactive=False):
    """Create missing local config files from example templates and optionally prompt."""
    import xiaoqi_settings as settings

    created = []
    for src_rel, dst_rel in (
        ("config.example.json", "config.json"),
        ("private/secrets.example.json", "private/secrets.json"),
        ("xiaoqi_v4_send_allowlist.example.json", "xiaoqi_v4_send_allowlist.json"),
        ("xiaoqi_autosong_v1/autosong.example.json", "xiaoqi_autosong_v1/autosong.json"),
    ):
        if _copy_if_missing(ROOT / src_rel, ROOT / dst_rel):
            created.append(dst_rel)
    if not settings.SETTINGS_FILE.exists():
        data = {**settings.DEFAULT, "auto_send_enabled": True}
        settings.SETTINGS_FILE.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        created.append(settings.SETTINGS_FILE.name)
    if not settings.Q_OPTIONS.exists():
        settings.queue_settings()
        created.append(settings.Q_OPTIONS.name)
    if not settings.OWNER_CONTROL_FILE.exists():
        settings.set_owner_paused(False)
        created.append(settings.OWNER_CONTROL_FILE.name)

    cfg_path = ROOT / "config.json"
    if cfg_path.is_file():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        changed = False
        if _is_placeholder(cfg.get("db_account")) or _is_placeholder(
            cfg.get("approved_account_wxid")
        ):
            acc = _detect_wechat_account()
            if acc:
                if _is_placeholder(cfg.get("db_account")) and acc.get("account"):
                    cfg["db_account"] = acc["account"]
                    changed = True
                if _is_placeholder(cfg.get("approved_account_wxid")) and acc.get("wxid"):
                    cfg["approved_account_wxid"] = acc["wxid"]
                    changed = True
        if interactive and _is_placeholder(cfg.get("owner_wxid")):
            val = input("请输入主人微信 wxid（回车跳过，稍后在 config.json 填写）：").strip()
            if val:
                cfg["owner_wxid"] = val
                changed = True
        if changed:
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")

    sec_path = ROOT / "private" / "secrets.json"
    if interactive and sec_path.is_file():
        sec = json.loads(sec_path.read_text(encoding="utf-8-sig"))
        sec_changed = False
        if not str(sec.get("DEEPSEEK_API_KEY") or "").strip():
            val = input(
                "请输入 DEEPSEEK_API_KEY（回车跳过，稍后在 private/secrets.json 填写）："
            ).strip()
            if val:
                sec["DEEPSEEK_API_KEY"] = val
                sec_changed = True
        if not str(sec.get("DASHSCOPE_API_KEY") or "").strip():
            val = input("可选：请输入百炼 DASHSCOPE_API_KEY（识图/生图用，回车跳过）：").strip()
            if val:
                sec["DASHSCOPE_API_KEY"] = val
                sec_changed = True
        if sec_changed:
            sec_path.write_text(json.dumps(sec, ensure_ascii=False, indent=2), encoding="utf-8")
    return created


def open_console():
    """跟双击 RUN_XIAOQI.cmd 一样：新开一个控制台窗口跑守护和机器人。开机自启和重启脚本都走这里。"""
    subprocess.Popen(["cmd.exe", "/c", "start", "", str(RUN_CMD)], cwd=str(ROOT))


def main(argv=None):
    parser = argparse.ArgumentParser(description="本机微信机器人")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--init", action="store_true", help="初始化本机配置文件（含微信账号探测）")
    modes.add_argument("--check", action="store_true", help="离线检查环境、配置和模块导入")
    modes.add_argument("--status", action="store_true", help="离线显示运行配置和近两周任务统计")
    modes.add_argument("--brain", action="store_true", help="打开大肥鱼记忆大脑 Web 可视化控制台")
    modes.add_argument("--songs", action="store_true", help="打开本地点歌曲库")
    args = parser.parse_args(argv)
    if args.init:
        created = ensure_initialized(interactive=True)
        print(
            "初始化完成。" + (f"新建配置：{', '.join(created)}" if created else "配置文件已存在。")
        )
        return subprocess.call(
            [sys.executable, "-u", "xiaoqi_check.py"], cwd=ROOT, env=runtime_environment()
        )
    ensure_initialized(interactive=False)
    env = runtime_environment()
    if args.check:
        command = ["xiaoqi_check.py"]
    elif args.status:
        command = ["xiaoqi_bot.py", "--status"]
    elif args.songs:
        command = ["-m", "xiaoqi_autosong_v1.music_app"]
    elif args.brain:
        command = ["-m", "xiaoqi_brain.dashboard"]
    else:
        if not env.get("DEEPSEEK_API_KEY"):
            raise SystemExit("请在 private/secrets.json 或环境变量中填写 DEEPSEEK_API_KEY")
        # 走到这里的都是手动启动（双击 RUN_XIAOQI.cmd / 桌面"启动小鲸鱼.bat"，或 scripts/restart.py）：
        # 开机自启见到 STOP_XIAOQI 或已经在跑都不会调过来
        running = bot_processes()
        if running:
            print(
                f"小鲸鱼已经在运行（进程 {', '.join(str(p.pid) for p in running)}），不再启动第二个"
            )
            return 0
        # STOP_XIAOQI 只挡自动拉起，手动启动就是要跑
        if STOP.exists():
            STOP.unlink()
            print("手动启动：已删除 STOP_XIAOQI", flush=True)
        command = ["xiaoqi_guardian.py"]
    return subprocess.call([sys.executable, "-u", *command], cwd=ROOT, env=env)


if __name__ == "__main__":
    raise SystemExit(main())
