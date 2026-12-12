"""点歌音色转换：子进程跑 Seed-VC（零样本，按参考片段克隆音色），结果写在 outputs/<任务>/。

子进程入口是同目录的 seedvc_segments.py：在停顿处分段转换再拼回，避开 Seed-VC 内部切块的接缝。
"""

from __future__ import annotations
import os
import re
import time
import uuid
import shutil
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_DIR = HERE.parent.parent
OUT = HERE / "outputs"
SPEECH_DIR = PROJECT_DIR.parent / "speech"


class SetupError(RuntimeError):
    pass


def clean_name(value: str) -> str:
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(". ")
    return value[:80] or "song"


def converter_python():
    return SPEECH_DIR / ".venv_seedvc" / "Scripts" / "python.exe"


def seed_path():
    return SPEECH_DIR / "seed-vc"


def environment():
    env = os.environ.copy()
    env.update(
        PYTHONUTF8="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1"
    )
    return env


def run_process(command, env=None, cwd=None, echo=print):
    textcmd = " ".join((str(x) for x in command[:3]))
    echo("执行：" + textcmd)
    proc = subprocess.Popen(
        [str(c) for c in command],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        cwd=str(cwd) if cwd else None,
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    try:
        for line in proc.stdout:
            echo(line.rstrip())
    finally:
        proc.stdout.close()
    code = proc.wait()
    if code:
        raise SetupError(f"操作退出码 {code}，请查看上方最后一段错误信息。")


def convert(source, reference, name="清唱", steps=30, emit=print, f0_up_key=0):
    source = Path(source).expanduser().resolve()
    if not source.is_file():
        raise SetupError(f"找不到输入音频文件：{source}")

    OUT.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    task_dir = OUT / f"{clean_name(name)}_{stamp}_{uuid.uuid4().hex[:4]}"
    task_dir.mkdir(parents=True, exist_ok=True)

    py, seed = converter_python(), seed_path()
    if not py.is_file() or not (seed / "inference.py").is_file():
        raise SetupError(f"缺少 Seed-VC 环境：{py} / {seed}")
    if reference is None or not Path(reference).is_file():
        raise SetupError(f"缺少音色参考片段：{reference}")
    args = [
        py,
        HERE / "seedvc_segments.py",
        "--source",
        str(source),
        "--target",
        str(reference),
        "--output",
        str(task_dir),
        "--diffusion-steps",
        str(int(steps)),
        "--inference-cfg-rate",
        "0.7",
        "--semi-tone-shift",
        str(int(f0_up_key)),
    ]
    emit(f"Seed-VC 44k 音高条件模型，保留原旋律（移调 {f0_up_key}）。")
    run_process(args, env=environment(), cwd=seed, echo=emit)
    results = sorted(task_dir.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not results:
        raise SetupError("转换进程返回成功，但没有生成 WAV。")
    dest = task_dir / f"{clean_name(name)}_小柒音色.wav"
    shutil.copy2(results[0], dest)
    return dest
