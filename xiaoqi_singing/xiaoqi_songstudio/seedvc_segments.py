"""Seed-VC 分段转换，在 speech/.venv_seedvc 里、以 seed-vc 目录为工作目录运行（song_core 负责起它）。

Seed-VC 自己按 30 秒上下文窗（减去参考片段）切块，块与块接缝处会空掉约 40 ms。
这里先在主唱的停顿处把整段切成几段（不超过 20 秒，参考片段长时更短，见 segment_limit），
每段一次推理就能做完、没有内部接缝；
模型只加载一次。转完按原位置拼回去，总长和原主唱逐采样对齐（混音时还要拿原主唱当门限）。

参数与 seed-vc/inference.py 相同，输出一个 WAV 到 --output 目录。
"""

import argparse
import os
import sys
from pathlib import Path

import numpy as np
import soundfile as sf

SR = 44100  # 44k 音高条件模型的采样率
MAX_SEGMENT = 20.0
MIN_SEGMENT = 6.0  # 切点只在每段 6～20 秒之间找，免得切出零碎小段
CONTEXT = 30.0  # Seed-VC 一次推理的上下文（参考片段 + 这段原唱）
MAX_REFERENCE = 25.0  # inference 只用参考片段的前 25 秒
FRAME = 0.01
EDGE_FADE = 0.01
# 整体升八度后还高过这个音（约 A5）的乐句退回原调。实测（奇妙的约会，升八度后 1000 Hz 以上）
# Seed-VC 有声帧 99% 转不出音高，成了气声、怪音；原调她唱得了。只按整八度退，和伴奏不跑调
F0_CEILING = 900.0
SMOOTH_FRAMES = 51  # 按约半秒的中值判断，整句一起退，不在一个字里来回跳八度


def _bool(text):
    return str(text).strip().lower() in ("1", "true", "yes", "y", "t")


def segment_limit(reference_seconds):
    """每段原唱最长多少秒才能和参考片段一起放进一次推理：30 秒减参考，留 0.5 秒余量，最多 20 秒。"""
    return max(2.0, min(MAX_SEGMENT, CONTEXT - min(reference_seconds, MAX_REFERENCE) - 0.5))


def cut_points(audio, sr=SR, max_seconds=MAX_SEGMENT, min_seconds=MIN_SEGMENT):
    """在最安静处切段：返回 [(起, 止)] 采样位置，每段不超过 max_seconds。"""
    hop = int(FRAME * sr)
    n = len(audio) // hop
    if len(audio) <= max_seconds * sr or n == 0:
        return [(0, len(audio))]
    power = (audio[: n * hop].reshape(n, hop) ** 2).mean(axis=1)
    # 平滑 200 ms：找的是一段停顿，不是两个字之间的一个过零点
    smooth = np.convolve(power, np.ones(20) / 20, mode="same")
    spans, start = [], 0
    limit = int(max_seconds / FRAME)
    while n - start > limit:
        lo, hi = start + int(min_seconds / FRAME), start + limit
        cut = lo + int(np.argmin(smooth[lo:hi]))
        spans.append((start * hop, cut * hop))
        start = cut
    spans.append((start * hop, len(audio)))
    return spans


def assemble(pieces, spans, total, sr=SR):
    """把各段转换结果放回原位置：每段截齐/补零到原长，接口处 10 ms 淡入淡出（都落在停顿里）。"""
    out = np.zeros(total, dtype="float32")
    fade = int(EDGE_FADE * sr)
    for (a, b), y in zip(spans, pieces):
        y = np.asarray(y, dtype="float32")[: b - a]
        y = np.pad(y, (0, b - a - len(y)))
        k = min(fade, len(y) // 2)
        if k:
            if a > 0:
                y[:k] *= np.linspace(0.0, 1.0, k, dtype="float32")
            if b < total:
                y[-k:] *= np.linspace(1.0, 0.0, k, dtype="float32")
        out[a:b] = y
    return out


def fold_high(f0, semitones, ceiling=F0_CEILING, smooth=SMOOTH_FRAMES):
    """移调后的基频（只含有声帧，按时间顺序）：高过 ceiling 的乐句往回退整八度，最多退回原调。"""
    f0 = np.asarray(f0, dtype="float64")
    shifted = f0 * 2 ** (semitones / 12)
    most = max(0, int(semitones // 12))
    if not most or not len(f0):
        return shifted
    pad = smooth // 2
    padded = np.pad(np.log2(shifted), pad, mode="edge")
    level = np.median(np.lib.stride_tricks.sliding_window_view(padded, smooth), axis=1)
    octaves = np.clip(np.ceil(level - np.log2(ceiling)), 0, most)
    return shifted / 2**octaves


def _load_mono(path):
    audio, rate = sf.read(str(path), dtype="float32", always_2d=True)
    audio = audio.mean(axis=1)
    if rate != SR:
        import librosa

        audio = librosa.resample(audio, orig_sr=rate, target_sr=SR)
    return audio


def main(argv=None):
    p = argparse.ArgumentParser()
    p.add_argument("--source", required=True)
    p.add_argument("--target", required=True)
    p.add_argument("--output", required=True)
    p.add_argument("--diffusion-steps", type=int, default=30)
    p.add_argument("--length-adjust", type=float, default=1.0)
    p.add_argument("--inference-cfg-rate", type=float, default=0.7)
    p.add_argument("--f0-condition", type=_bool, default=True)
    p.add_argument("--auto-f0-adjust", type=_bool, default=False)
    p.add_argument("--semi-tone-shift", type=int, default=0)
    p.add_argument("--fp16", type=_bool, default=True)
    args = p.parse_args(argv)

    sys.path.insert(0, os.getcwd())  # seed-vc 目录
    import inference

    loaded = []
    original_load = inference.load_models

    def load_once(a):
        if not loaded:
            loaded.append(original_load(a))
        return loaded[0]

    inference.load_models = load_once

    def adjust(f0, semitones):  # inference 只拿它给有声帧移调
        import torch

        raw = f0.detach().cpu().numpy()
        folded = fold_high(raw, semitones)
        kept = int((folded < raw * 2 ** (semitones / 12) * 0.99).sum())
        if kept:
            print(f"太高的乐句退回原调：{kept}/{len(raw)} 帧")
        return torch.as_tensor(folded, dtype=f0.dtype, device=f0.device)

    inference.adjust_f0_semitones = adjust

    out_dir = Path(args.output)
    work = out_dir / "segments"
    work.mkdir(parents=True, exist_ok=True)
    audio = _load_mono(args.source)
    limit = segment_limit(sf.info(str(args.target)).duration)
    spans = cut_points(audio, max_seconds=limit, min_seconds=min(MIN_SEGMENT, limit / 2))
    print(f"分 {len(spans)} 段转换：" + "、".join(f"{(b - a) / SR:.1f}s" for a, b in spans))
    pieces = []
    for i, (a, b) in enumerate(spans):
        seg = work / f"seg{i:02d}.wav"
        sf.write(str(seg), audio[a:b], SR, subtype="FLOAT")
        seg_out = work / f"out{i:02d}"
        inference.main(
            argparse.Namespace(
                **{**vars(args), "source": str(seg), "output": str(seg_out)},
                checkpoint=None,
                config=None,
            )
        )
        result = sorted(seg_out.glob("*.wav"))
        if not result:
            raise SystemExit(f"第 {i + 1} 段没有生成 WAV")
        pieces.append(_load_mono(result[0]))
    joined = assemble(pieces, spans, len(audio))
    sf.write(str(out_dir / (Path(args.source).stem + "_vc.wav")), joined, SR, subtype="FLOAT")


if __name__ == "__main__":
    main()
