"""本地语音合成工作进程（faster-qwen3-tts，Qwen3-TTS Base 模型 + CUDA graph）。

音色来自「音色档案」目录 private/voices/<名字>/：
    voice.json     {"model": 模型目录, "python": 合成用解释器, "reference_text": 参考片段原文, ...}
    reference.wav  用 Qwen3-TTS VoiceDesign 按文字描述设计出来的原创参考片段（不是任何真人/角色）

每句都用同一个参考片段做 ICL 克隆，所以句与句之间音色一致。

用法（--profile 不给时取 XIAOQI_VOICE_PROFILE）：
    python xiaoqi_voice_generate.py --profile DIR --serve   常驻：stdin 每行一个 {"id","text","out"}，
                                                            stdout 每行回一个 {"id","ok",...}；空闲超时自动退出
    python xiaoqi_voice_generate.py --profile DIR --check   只加载模型检查环境
"""

import argparse
import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

MAX_TEXT = 160


def load_profile(folder=None):
    """读音色档案（默认 XIAOQI_VOICE_PROFILE）；相对路径按档案目录解析。缺文件抛 ValueError，不加载模型。"""
    folder = folder or os.environ.get("XIAOQI_VOICE_PROFILE")
    if not folder:
        raise ValueError("没有配置音色档案（runtime_paths.json 的 voice_profile）")
    folder = Path(folder)
    meta = folder / "voice.json"
    if not meta.is_file():
        raise ValueError(f"音色档案不存在：{meta}")
    data = json.loads(meta.read_text(encoding="utf-8-sig"))

    def resolve(key, default=""):
        p = Path(str(data.get(key) or default))
        return p if p.is_absolute() else (folder / p).resolve()

    profile = dict(
        data,
        folder=folder,
        model=resolve("model"),
        python=resolve("python"),
        reference=resolve("reference", "reference.wav"),
        reference_text=str(data.get("reference_text") or "").strip(),
        language=str(data.get("language") or "Chinese"),
    )
    if not profile["reference"].is_file():
        raise ValueError(f"缺少参考片段：{profile['reference']}")
    if not profile["reference_text"]:
        raise ValueError("voice.json 缺少 reference_text")
    if not (profile["model"] / "config.json").is_file():
        raise ValueError(f"模型目录不完整：{profile['model']}")
    return profile


def load_model(profile):
    import torch
    from faster_qwen3_tts import FasterQwen3TTS

    if not torch.cuda.is_available():
        raise RuntimeError("本机语音合成需要可用的 CUDA GPU")
    return FasterQwen3TTS.from_pretrained(str(profile["model"]), local_files_only=True)


def _finish(wav, sr):
    """去掉首尾静音，响度拉到微信语音合适的水平（RMS 约 -20 dBFS，峰值不超过 -1 dBFS）。"""
    import numpy as np

    wav = np.asarray(wav, dtype="float32").reshape(-1)
    loud = np.flatnonzero(np.abs(wav) > 0.01)
    if len(loud):
        pad = int(0.08 * sr)
        wav = wav[max(0, loud[0] - pad) : loud[-1] + pad]
    rms = float(np.sqrt(np.mean(wav**2))) if len(wav) else 0.0
    if rms > 1e-5:
        wav = wav * (0.1 / rms)
    peak = float(np.abs(wav).max()) if len(wav) else 0.0
    if peak > 0.89:
        wav = wav * (0.89 / peak)
    fade = min(len(wav) // 2, int(0.01 * sr))
    if fade:
        ramp = np.linspace(0.0, 1.0, fade, dtype="float32")
        wav[:fade] *= ramp
        wav[-fade:] *= ramp[::-1]
    return wav


def synthesize(model, profile, text, out):
    import soundfile as sf

    text = str(text or "").strip()
    if not 1 <= len(text) <= MAX_TEXT:
        raise ValueError(f"text 长度必须为 1～{MAX_TEXT} 字符")
    started = time.time()
    # 采样偶尔会“跑音色”（实测软糯音色约三成句子变成别的嗓音）：用模型自带的说话人编码器
    # 和参考片段比相似度，低于门槛就重来，最多 3 次取最像的一条
    floor = float(profile.get("min_similarity", 0.975))
    best = None
    for _ in range(3):
        wavs, sr = model.generate_voice_clone(
            text=text,
            language=profile["language"],
            ref_audio=str(profile["reference"]),
            ref_text=profile["reference_text"],
            temperature=float(profile.get("temperature", 0.8)),
            # 防跑飞：中文一字约 3 个 12Hz 码，留近三倍余量
            max_new_tokens=min(2048, 48 + 8 * len(text)),
        )
        score = _similarity(model, profile, wavs[0], sr)
        if best is None or score > best[0]:
            best = (score, wavs[0])
        if score >= floor:
            break
    score, wav = best
    wav = _finish(wav, sr)
    if len(wav) < sr * 0.3:
        raise RuntimeError("模型没有生成有效语音")
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out), wav, sr)
    return dict(
        ok=True,
        out=str(out),
        seconds=round(len(wav) / sr, 2),
        cost=round(time.time() - started, 2),
        similarity=round(score, 3),
    )


_REF_EMBEDDING = {}


def _similarity(model, profile, wav, sr):
    """Qwen3-TTS 说话人编码器下，这句和参考片段的余弦相似度（24 kHz）。"""
    import numpy as np
    import soundfile as sf
    import torch

    encoder = model.model.model
    key = str(profile["reference"])
    if key not in _REF_EMBEDDING:
        ref, ref_sr = sf.read(key, dtype="float32", always_2d=True)
        ref = ref.mean(axis=1)
        if ref_sr != sr:
            import librosa

            ref = librosa.resample(ref, orig_sr=ref_sr, target_sr=sr)
        _REF_EMBEDDING[key] = encoder.extract_speaker_embedding(ref.astype("float32"), sr).float()
    emb = encoder.extract_speaker_embedding(np.asarray(wav, dtype="float32"), sr).float()
    return float(torch.nn.functional.cosine_similarity(_REF_EMBEDDING[key], emb, dim=0))


def serve(model, profile, idle):
    """常驻模式：一行一个请求；空闲 idle 秒后退出，把显存还给唱歌等别的任务。"""
    lines = queue.Queue()

    def pump():
        for line in sys.stdin:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    print(json.dumps({"ready": True}), flush=True)
    while True:
        try:
            line = lines.get(timeout=idle)
        except queue.Empty:
            return
        if line is None:
            return
        if not line.strip():
            continue
        req = {}
        try:
            req = json.loads(line)
            reply = synthesize(model, profile, req["text"], req["out"])
        except Exception as exc:  # noqa: BLE001 - 单句失败不拖垮常驻进程
            reply = dict(ok=False, error=f"{type(exc).__name__}: {exc}"[:300])
        # 回话带上请求的 id，父进程据此对号，不会把上一句的迟到回话当成这一句的
        reply["id"] = req.get("id") if isinstance(req, dict) else None
        print(json.dumps(reply, ensure_ascii=False), flush=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="本地 Qwen3-TTS 语音合成")
    parser.add_argument("--profile", type=Path, help="音色档案目录，默认取 XIAOQI_VOICE_PROFILE")
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check", action="store_true", help="只加载模型检查环境")
    modes.add_argument("--serve", action="store_true", help="常驻模式，stdin/stdout 逐行 JSON")
    parser.add_argument("--idle", type=float, default=300.0, help="常驻模式空闲多少秒后退出")
    args = parser.parse_args(argv)
    try:
        profile = load_profile(args.profile)
    except ValueError as exc:
        parser.error(str(exc))
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    model = load_model(profile)
    if args.serve:
        serve(model, profile, args.idle)
        return
    import torch

    print(
        json.dumps(
            {
                "ready": True,
                "device": torch.cuda.get_device_name(0),
                "voice": profile["folder"].name,
                "cuda_peak_mib": round(torch.cuda.max_memory_allocated() / 2**20),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
