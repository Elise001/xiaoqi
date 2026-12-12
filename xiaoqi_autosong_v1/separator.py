# -*- coding: utf-8 -*-
"""点歌音频：RoFormer 分离人声/伴奏、拆主唱去混响 → 转换音色 → 去噪、按原主唱开门 → 混回伴奏。

分离模型（BS-RoFormer / Mel-Band RoFormer，pymss 实现）需要 torch>=2.4，跑在独立的
speech/.venv_sep 里；本文件既是 conversion_worker 调用的库，也是分离子进程的入口：
    python separator.py separate 原曲 人声输出 伴奏输出
    python separator.py lead 人声片段 伴奏片段 主唱输出 伴奏输出
    python separator.py denoise 转换后人声 输出
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_DIR = HERE.parent
SPEECH_DIR = PROJECT_DIR.parent / "speech"
SEP_PYTHON = SPEECH_DIR / ".venv_sep" / "Scripts" / "python.exe"
SEP_MODELS = SPEECH_DIR / "models" / "pymss"
# pymss 源码（MIT，KitsuneX07）没装进 .venv_sep，放在这里（RVC WebUI 的其余部分已删）
PYMSS_DIR = (
    PROJECT_DIR
    / "xiaoqi_singing"
    / "rvc_train"
    / "Retrieval-based-Voice-Conversion-WebUI-main"
    / "tools"
)
CACHE = HERE / "vocals"
SR = 44100
VOCALS_MODEL = "BS-Roformer-Resurrection.ckpt"  # 人声/伴奏
KARAOKE_MODEL = "mel_band_roformer_karaoke_becruily.ckpt"  # 主唱/和声
DEREVERB_MODEL = "dereverb_mel_band_roformer_less_aggressive_anvuew_sdr_18.8050.ckpt"
DENOISE_MODEL = "denoise_mel_band_roformer_aufr33_sdr_27.9959.ckpt"  # 去掉转换出来的气声/嘶声
# 主唱/和声模型分出的「和声」里常混着原唱主旋律：压低 13 dB 再并回伴奏；
# 和主唱同音高的帧超过一半，就说明它主要是原唱，不拆了，整轨人声拿去转换
BACKING_DB = -13.0
SAME_PITCH_MAX = 0.5
# 门限：原主唱帧能量低于其响段 -45 dB 就关门，保持 150 ms，开关各 10 ms 渐变。
# Seed-VC 会在静音处凭空生成气声，用原主唱的包络把这些地方关掉
GATE_DB = -45.0
GATE_HOLD = 0.15
GATE_FADE = 0.01
# 混音：人声比伴奏响 6 dB、整体 -18 dB。微信语音是 16k SILK 加自动增益，伴奏太响会被压糊
VOCAL_OVER_INST_DB = 6.0
MASTER_RMS_DB = -18.0
VOCAL_RMS_DB = -20.0  # 进压缩器前先把人声有声段拉到这个电平，阈值才有意义
CACHE_BYTES = 3 * 1024**3  # vocals/ 里分离缓存的总量上限，超了按最久没用的删
# 缓存文件名带上模型和拆分参数的指纹，换模型后不会误用旧的分离结果
TAG = hashlib.sha1(
    "|".join(
        (VOCALS_MODEL, KARAOKE_MODEL, DEREVERB_MODEL, str(BACKING_DB), str(SAME_PITCH_MAX))
    ).encode()
).hexdigest()[:8]


def _run_child(*args):
    if not SEP_PYTHON.is_file():
        raise RuntimeError(f"缺少分离环境：{SEP_PYTHON}")
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    r = subprocess.run(
        [str(SEP_PYTHON), "-X", "utf8", str(Path(__file__)), *map(str, args)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=1800,
    )
    if r.returncode:
        raise RuntimeError("人声分离失败：" + (r.stderr or r.stdout)[-1500:])
    return r.stdout


def separate_audio(input_path, vocal_path, inst_path):
    """整首分成人声与伴奏（44.1k 双声道）。"""
    Path(vocal_path).parent.mkdir(parents=True, exist_ok=True)
    _run_child("separate", input_path, vocal_path, inst_path)
    return str(vocal_path), str(inst_path)


def isolate_lead(vocal_path, inst_path, lead_out, inst_out):
    """人声片段里拆主唱/和声并去混响，返回和声与主唱同音高的比例（决定拆不拆）。"""
    out = _run_child("lead", vocal_path, inst_path, lead_out, inst_out)
    return json.loads(out.strip().splitlines()[-1])


def denoise(vocal_path, out_path):
    _run_child("denoise", vocal_path, out_path)
    return str(out_path)


# ---------- 分离子进程（.venv_sep） ----------


def _separator(model):
    sys.path.insert(0, str(PYMSS_DIR))
    import torch
    from pymss import create_separator

    return create_separator(
        model,
        model_dir=str(SEP_MODELS),
        device="cuda" if torch.cuda.is_available() else "cpu",
    )


def _stems(model, mix):
    """mix: (channels, samples) → {stem: (channels, samples)}；用完立刻释放显存。"""
    with _separator(model) as sep:
        out = sep.separate(mix, pbar=False)
    return {k.lower(): v.T if v.shape[-1] == 2 else v for k, v in out.items()}


def _split(model, mix, keep):
    """两轨模型：返回 (keep 那一轨, 另一轨)；另一轨各模型叫法不同（other/instrument/noise…）。"""
    stems = _stems(model, mix)
    return stems.pop(keep), next(iter(stems.values()))


def _load(path):
    import librosa

    audio, _ = librosa.load(str(path), sr=SR, mono=False)
    return audio if audio.ndim == 2 else audio[None].repeat(2, axis=0)


def _save(path, audio):
    import soundfile as sf

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), audio.T, SR, subtype="FLOAT")


def _f0(audio, sr=16000):
    """10 ms 一帧的基频（Hz，无声为 0）和帧能量（dB）。"""
    import numpy as np
    import pyworld as pw

    x = audio.astype("float64")
    f0, t = pw.dio(x, sr, f0_floor=70, f0_ceil=1100, frame_period=10)
    f0 = pw.stonemask(x, f0, t, sr)
    hop = sr // 100
    n = min(len(f0), len(x) // hop)
    rms = np.sqrt((x[: n * hop].reshape(n, hop) ** 2).mean(axis=1) + 1e-12)
    return f0[:n], 20 * np.log10(rms)


def same_pitch_ratio(lead, backing, sr=SR):
    """和声有声的帧里，和主唱音高相差不到半音的比例；和声几乎没声音时为 0。"""
    import librosa
    import numpy as np

    fl, _ = _f0(librosa.resample(lead.mean(axis=0), orig_sr=sr, target_sr=16000))
    fb, db = _f0(librosa.resample(backing.mean(axis=0), orig_sr=sr, target_sr=16000))
    n = min(len(fl), len(fb))
    fl, fb, db = fl[:n], fb[:n], db[:n]
    active = (fb > 0) & (db > db.max() - 35) & (fl > 0)
    if active.sum() < 100:  # 不到 1 秒
        return 0.0
    cents = 1200 * np.abs(np.log2(fb[active] / fl[active]))
    return float((cents < 100).mean())


def _child(argv):
    cmd, *paths = argv
    if cmd == "separate":
        src, vocal_out, inst_out = paths
        vocals, inst = _split(VOCALS_MODEL, _load(src), "vocals")
        _save(vocal_out, vocals)
        _save(inst_out, inst)
    elif cmd == "lead":
        vocal, inst, lead_out, inst_out = paths
        mix = _load(vocal)
        lead, backing = _split(KARAOKE_MODEL, mix, "vocals")
        ratio = same_pitch_ratio(lead, backing)
        split = ratio <= SAME_PITCH_MAX
        dry, _ = _split(DEREVERB_MODEL, lead if split else mix, "noreverb")
        _save(lead_out, dry)
        accomp = _load(inst)
        if split:
            n = min(accomp.shape[1], backing.shape[1])
            accomp = accomp[:, :n] + backing[:, :n] * 10 ** (BACKING_DB / 20)
        _save(inst_out, accomp)
        print(json.dumps({"same_pitch": round(ratio, 3), "split": split}))
    elif cmd == "denoise":
        src, out = paths
        clean, _ = _split(DENOISE_MODEL, _load(src), "dry")
        _save(out, clean)
    else:
        raise SystemExit("未知命令：" + cmd)


# ---------- 控制进程（speech/.venv） ----------


def _read_mono(path, sr=None):
    import librosa

    audio, rate = librosa.load(str(path), sr=sr, mono=True)
    return audio, rate


def _median_f0(path):
    import numpy as np

    audio, _ = _read_mono(path, 16000)
    f0, _ = _f0(audio)
    voiced = f0[f0 > 0]
    return float(np.median(voiced)) if len(voiced) >= 50 else None


def octave_shift(lead_path, reference):
    """原唱比她说话的音高低 4 个半音以上就升八度（低音区转出来发虚发薄），高一个八度以上就降。

    只按整八度移，和伴奏不跑调。
    """
    src, ref = _median_f0(lead_path), _median_f0(reference)
    if not src or not ref:
        return 0
    if src < ref * 2 ** (-4 / 12):
        return 12
    if src > ref * 2:
        return -12
    return 0


def _frame_db(x, frame):
    import numpy as np

    n = len(x) // frame
    if n == 0:
        return np.full(1, -120.0)
    frames = x[: n * frame].reshape(n, frame)
    return 20 * np.log10(np.sqrt((frames**2).mean(axis=1) + 1e-12))


def _active_rms_db(x):
    """只算有声音的部分（帧能量高于峰值帧 -35 dB），避免长静音把响度拉低。"""
    import numpy as np

    db = _frame_db(x, 2048)
    active = db[db > db.max() - 35]
    return float(10 * np.log10(np.mean(10 ** (active / 10))))


def gate_mask(lead, sr=SR):
    """按原主唱的包络算门限增益（0～1，逐采样）。

    帧能量低于原主唱响段（95 分位）GATE_DB 的地方关门；开门后保持 GATE_HOLD，
    开门提前 GATE_FADE，开关都用 GATE_FADE 的线性渐变。
    """
    import numpy as np

    hop = int(0.01 * sr)
    db = _frame_db(lead, hop)
    is_open = db > np.percentile(db, 95) + GATE_DB
    hold, lead_in = int(GATE_HOLD / 0.01), max(1, int(GATE_FADE / 0.01))
    # 保持：开过的帧往后延 hold 帧；提前：往前延 lead_in 帧
    spread = np.convolve(is_open.astype(float), np.ones(hold + lead_in + 1), mode="full")
    is_open = spread[lead_in : lead_in + len(is_open)] > 0
    gain = np.repeat(is_open.astype("float32"), hop)
    gain = np.pad(gain, (0, max(0, len(lead) - len(gain))), mode="edge")[: len(lead)]
    fade = max(1, int(GATE_FADE * sr))
    return np.convolve(gain, np.ones(fade, dtype="float32") / fade, mode="same")


def gate_vocal(converted, lead_path):
    """converted: 转换后人声（单声道 44.1k）；按原主唱 lead_path 的包络关掉停顿里的杂声。"""
    lead, _ = _read_mono(lead_path, SR)
    n = min(len(converted), len(lead))
    return converted[:n] * gate_mask(lead[:n])


def mix_vocal_and_inst(vocal, inst_path, out_destination):
    """vocal: 已开门的转换人声（单声道 44.1k）。高通、轻压缩、一点临场感和小房间混响，
    按响度比例压在伴奏上，再整体限幅。"""
    import numpy as np
    import soundfile as sf
    from pedalboard import Compressor, HighpassFilter, PeakFilter, Pedalboard, Reverb

    inst = _load(inst_path)
    vocal = vocal * 10 ** ((VOCAL_RMS_DB - _active_rms_db(vocal)) / 20)
    # 阈值在有声段电平之上：只压冲出来的字，不把停顿里的底噪抬上来
    vocal = Pedalboard(
        [
            HighpassFilter(cutoff_frequency_hz=100),
            Compressor(threshold_db=VOCAL_RMS_DB + 4, ratio=2.5, attack_ms=10, release_ms=120),
            PeakFilter(cutoff_frequency_hz=3500, gain_db=2.0, q=1.0),
            Reverb(room_size=0.3, damping=0.6, wet_level=0.12, dry_level=0.9, width=0.8),
        ]
    )(np.stack([vocal, vocal]).astype("float32"), SR)
    n = min(vocal.shape[1], inst.shape[1])
    vocal, inst = vocal[:, :n], inst[:, :n]
    gain_db = (
        _active_rms_db(inst.mean(axis=0)) + VOCAL_OVER_INST_DB - _active_rms_db(vocal.mean(axis=0))
    )
    mixed = vocal * 10 ** (gain_db / 20) + inst
    mixed *= 10 ** ((MASTER_RMS_DB - _active_rms_db(mixed.mean(axis=0))) / 20)
    # 只压偶发的尖峰再整体缩到 -1 dBFS；JUCE 的 Limiter 会自带补偿增益把整段推响，不用它
    mixed = Pedalboard([Compressor(threshold_db=-6, ratio=10, attack_ms=1, release_ms=60)])(
        mixed.astype("float32"), SR
    )
    mixed *= min(1.0, 0.89 / max(1e-6, float(np.abs(mixed).max())))
    Path(out_destination).parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out_destination), mixed.T, SR, subtype="PCM_16")
    return str(out_destination)


def _loudest_start(vocal_path, seconds):
    """在人声里找能量最强的一段当副歌，返回起点（秒）。"""
    import numpy as np
    import librosa

    data, sr = _read_mono(vocal_path)
    if len(data) <= int(seconds * sr):
        return 0.0
    frame = max(1, int(0.5 * sr))
    rms = librosa.feature.rms(y=data, frame_length=frame, hop_length=frame)[0]
    win = max(1, int(round(seconds / 0.5)))
    if win >= len(rms):
        return 0.0
    sums = np.convolve(rms, np.ones(win), mode="valid")
    return float(int(np.argmax(sums)) * frame / sr)


# 按歌词选副歌：副歌第一句前留 1 秒；往前最多并入 2 句、6 秒内同样重复的歌词（副歌的引句）
LYRIC_LEAD = 1.0
LYRIC_BACK_LINES = 2
LYRIC_BACK_SECONDS = 6.0
# 窗口里的歌词行至少这么多比例在分离出的人声里确实有声音，才信歌词的时间轴（防不同版本对不上）
LYRIC_VOICED_MIN = 0.6


def _plain(text):
    return re.sub(r"[^\w]", "", str(text or "")).casefold()


def parse_lrc(text):
    """LRC → [(秒, 去标点的歌词)]，按时间排；跳过空行和「作词 : 某某」这类署名行。"""
    lines = []
    for raw in str(text or "").splitlines():
        stamps = re.findall(r"\[(\d+):(\d+(?:\.\d+)?)\]", raw)
        words = re.sub(r"\[[^\]]*\]", "", raw).strip()
        if not stamps or not _plain(words) or re.search(r"[:：]", words):
            continue
        lines += [(int(m) * 60 + float(sec), _plain(words)) for m, sec in stamps]
    return sorted(lines)


def lyric_chorus(lines, title, seconds, clip):
    """按歌词找副歌，返回 (起点秒, 窗口里各句的时间)；找不到返回 None。

    副歌 = 重复出现、带歌名的那句（没有带歌名的重复句就取重复次数最多的）；
    取它第一次出现、往后还够 clip 秒的那一遍，往前并入紧挨着的重复引句，再留 LYRIC_LEAD 秒。
    """
    counts = {}
    for _, words in lines:
        counts[words] = counts.get(words, 0) + 1
    repeated = [len(w) >= 2 and counts[w] >= 2 for _, w in lines]
    key = _plain(re.sub(r"[\(（\[【].*?[\)）\]】]", "", str(title or "")))
    anchors = [i for i, (_, w) in enumerate(lines) if repeated[i] and key and key in w]
    if not anchors:
        top = max((counts[w] for i, (_, w) in enumerate(lines) if repeated[i]), default=0)
        anchors = [i for i, (_, w) in enumerate(lines) if repeated[i] and counts[w] == top]
    if not anchors:
        return None
    text = lines[anchors[0]][1]
    occurrences = [i for i, (_, w) in enumerate(lines) if w == text]
    for n, i in enumerate(occurrences):
        j = i
        while (
            j > 0
            and i - j < LYRIC_BACK_LINES
            and repeated[j - 1]
            and lines[i][0] - lines[j - 1][0] <= LYRIC_BACK_SECONDS
        ):
            j -= 1
        start = max(0.0, lines[j][0] - LYRIC_LEAD)
        if start + clip <= seconds or n == len(occurrences) - 1:
            start = max(0.0, min(start, seconds - clip))
            return start, [t for t, _ in lines if start <= t < start + clip]
    return None


def _voiced_ratio(vocal_path, times, window=1.0):
    """各句开头 window 秒内分离出的人声有没有声音（50 ms 帧能量高于全曲 95 分位 -30 dB）的比例。"""
    import numpy as np

    data, sr = _read_mono(vocal_path)
    hop = int(0.05 * sr)
    db = _frame_db(data, hop)
    loud = db > np.percentile(db, 95) - 30
    hits = [loud[int(t / 0.05) : int((t + window) / 0.05) + 1].any() for t in times]
    return float(np.mean(hits)) if hits else 0.0


def lyric_start(source_path, vocal_path, clip, title=""):
    """音源旁边有 .lrc 就按歌词找副歌起点；没有歌词、找不到或时间轴对不上人声返回 None。"""
    import soundfile as sf

    lrc = Path(source_path).with_suffix(".lrc")
    if not lrc.is_file():
        return None
    found = lyric_chorus(
        parse_lrc(lrc.read_text(encoding="utf-8", errors="replace")),
        title,
        sf.info(str(vocal_path)).duration,
        clip,
    )
    if not found or len(found[1]) < 3:
        return None
    start, times = found
    ratio = _voiced_ratio(vocal_path, times)
    if ratio < LYRIC_VOICED_MIN:
        print(f"歌词时间轴和人声对不上（{ratio:.0%} 的句子有声音），改按人声能量选段")
        return None
    return start


def _slice(src, dest, start, seconds):
    import soundfile as sf

    info = sf.info(str(src))
    a = max(0, int(start * info.samplerate))
    data, sr = sf.read(str(src), start=a, frames=int(seconds * info.samplerate), always_2d=True)
    Path(dest).parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(dest), data, sr, subtype="FLOAT")
    return str(dest)


def _prune_cache(folder, song_id):
    """分离缓存只为同一首重做时省时间：别的模型指纹的立刻删；其余总量超过 CACHE_BYTES 时，
    从最久没用的删起（这首歌自己的不删）。用到缓存时会更新修改时间。

    入库音源 <sha256>.flac 不是 wav、名字里也没有下划线，不动。
    """
    kept = []
    for p in folder.glob("*_*.wav"):
        parts = p.stem.split("_")
        if parts[1] != TAG:
            p.unlink(missing_ok=True)
        elif parts[0] != song_id:
            stat = p.stat()
            kept.append((stat.st_mtime, stat.st_size, p))
    total = sum(size for _, size, _ in kept)
    for _, size, p in sorted(kept):
        if total <= CACHE_BYTES:
            break
        p.unlink(missing_ok=True)
        total -= size


def _chorus(source_path, folder, song_id, clip, start, title=""):
    """副歌片段的主唱和伴奏（lead/accomp），返回它们共用的路径前缀。

    缓存里有这首歌的就直接用（换音色重做时不用再分一遍）；没有就整首分离、按歌词找副歌
    （没有歌词或对不上，退回找人声能量最强的窗）、
    人声和伴奏切同一个位置、拆主唱。整首的分离结果（每首约 200 MB）和切出来的片段用完就删。
    """
    known = (
        [folder / f"{song_id}_{TAG}_{int(float(start) * 10)}_{int(clip)}"]
        if start is not None
        else [
            Path(str(p)[: -len("_lead.wav")])
            for p in folder.glob(f"{song_id}_{TAG}_*_{int(clip)}_lead.wav")
        ]
    )
    for stem in known:
        lead, accomp = Path(f"{stem}_lead.wav"), Path(f"{stem}_accomp.wav")
        if lead.is_file() and accomp.is_file():
            os.utime(lead)
            os.utime(accomp)
            return stem
    vocal_clean = folder / f"{song_id}_{TAG}_vocal.wav"
    inst_clean = folder / f"{song_id}_{TAG}_inst.wav"
    try:
        separate_audio(source_path, vocal_clean, inst_clean)
        begin, how = (float(start), "指定") if start is not None else (None, "")
        if begin is None:
            begin, how = lyric_start(source_path, vocal_clean, clip, title), "歌词副歌"
        if begin is None:
            begin, how = _loudest_start(vocal_clean, clip), "人声能量"
        stem = folder / f"{song_id}_{TAG}_{int(begin * 10)}_{int(clip)}"
        vocal_src = _slice(vocal_clean, f"{stem}_vocal.wav", begin, clip)
        inst_src = _slice(inst_clean, f"{stem}_inst.wav", begin, clip)
    finally:
        vocal_clean.unlink(missing_ok=True)
        inst_clean.unlink(missing_ok=True)
    print(f"取副歌片段（{how}）：{round(begin, 1)}s 起 {int(clip)}s")
    try:
        info = isolate_lead(vocal_src, inst_src, f"{stem}_lead.wav", f"{stem}_accomp.wav")
    finally:
        Path(vocal_src).unlink(missing_ok=True)
        Path(inst_src).unlink(missing_ok=True)
    print(
        f"和声与主唱同音高 {info['same_pitch']:.0%}："
        + ("拆出主唱，和声压低并回伴奏" if info["split"] else "和声主要是原唱，整轨人声拿去转换")
    )
    return stem


def separate_convert_and_mix(
    source_path,
    song_id,
    song_core,
    destination,
    reference=None,
    clip_seconds=None,
    start=None,
    title="",
):
    """点歌只做副歌片段（clip_seconds 秒）：分离 → 转音色 → 去噪开门 → 混回伴奏，写到 destination。"""
    clip = float(clip_seconds or 0)
    if clip <= 1:
        raise ValueError("点歌只做副歌片段，clip_seconds 要大于 1 秒")
    folder = CACHE
    folder.mkdir(parents=True, exist_ok=True)
    _prune_cache(folder, song_id)
    stem = _chorus(source_path, folder, song_id, clip, start, title)
    lead, accomp = f"{stem}_lead.wav", f"{stem}_accomp.wav"
    shift = octave_shift(lead, reference) if reference else 0
    if shift:
        print(f"原唱音高离她的音域远，整体移 {shift} 个半音")
    converted = song_core.convert(lead, reference, name=f"xq_{song_id}", f0_up_key=shift)
    try:
        clean = denoise(converted, Path(converted).with_name("denoised.wav"))
        vocal, _ = _read_mono(clean, SR)
        return mix_vocal_and_inst(gate_vocal(vocal, lead), accomp, destination)
    finally:
        # song_core 每次转换建一个 outputs/<任务> 目录，混完就用不着了
        shutil.rmtree(Path(converted).parent, ignore_errors=True)


if __name__ == "__main__":
    _child(sys.argv[1:])
