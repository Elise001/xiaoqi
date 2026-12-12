"""Offline checks for the current installation; never connects to WeChat or models."""

import ast
import importlib
import importlib.metadata
import json
import os
from pathlib import Path
import sys
import time

ROOT = Path(__file__).resolve().parent


def main():
    if sys.version_info[:2] != (3, 11):
        raise RuntimeError("本项目使用 Python 3.11；语音转换依赖 audioop")
    source_dirs = (
        "xiaoqi_autosong_v1",
        "xiaoqi_brain",
        "xiaoqi_heart",
        "xiaoqi_learning",
        "xiaoqi_singing/xiaoqi_songstudio",
        "scripts",
        "tools_scripts",
    )
    sources = [*ROOT.glob("*.py")]
    for directory in source_dirs:
        sources.extend((ROOT / directory).glob("*.py"))
    for path in sources:
        ast.parse(path.read_text(encoding="utf-8-sig"), filename=str(path))
    for name in (
        "xiaoqi_bot",
        "xiaoqi_replies",
        "xiaoqi_transport",
        "xiaoqi_memory",
        "xiaoqi_voice",
        "xiaoqi_autosong_v1.xiaoqi_song_hook",
        "xiaoqi_guardian",
    ):
        importlib.import_module(name)
    from xiaoqi_guardian import last_beat
    from xiaoqi_settings import load_settings, queue_settings
    from xiaoqi_launcher import runtime_environment

    cfg_path = ROOT / "config.json"
    if not cfg_path.is_file():
        raise FileNotFoundError(
            "缺少 config.json，请先运行 INIT.cmd（或复制 config.example.json 为 config.json）"
        )
    cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    for key in ("db_account", "approved_account_wxid", "owner_wxid", "chat_model"):
        val = cfg.get(key)
        if not isinstance(val, str) or not val.strip() or val.strip().startswith("请填写"):
            raise ValueError(f"config.json 缺少有效字段：{key}（请填写真实值）")
    settings = load_settings()
    queue = queue_settings()
    env = runtime_environment()
    versions = {name: importlib.metadata.version(name) for name in ("openai", "wechatauto-replica")}
    beat = last_beat()  # 守护就是这样读心跳的：这里读得到，守护的卡死检测才看得见
    print("离线检查通过：Python 3.11、源码、模块导入和配置有效")
    print(
        json.dumps(
            {
                "dependencies": versions,
                "auto_send_enabled": settings["auto_send_enabled"],
                "allowlist_configured": (ROOT / "xiaoqi_v4_send_allowlist.json").is_file(),
                "max_parallel_ai": queue["max_parallel_ai"],
                "DeepSeek_key_configured": bool(env.get("DEEPSEEK_API_KEY")),
                "vision_key_configured": bool(env.get("DASHSCOPE_API_KEY")),
                "blas_threads": env.get("OPENBLAS_NUM_THREADS"),
                "heartbeat_seconds_ago": round(time.time() - beat) if beat else None,
                "windows": os.name == "nt",
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
