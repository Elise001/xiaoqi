"""CPU speech recognition worker, run using the isolated speech interpreter."""

import argparse
import json
import os
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser(description="本地 CPU 语音识别")
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--audio", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    if not (args.model / "model.bin").is_file():
        parser.error("语音识别模型尚未下载完整")
    if not args.check and (args.audio is None or not args.audio.is_file()):
        parser.error("请提供存在的 --audio 文件")
    os.environ["HF_HUB_OFFLINE"] = "1"
    from faster_whisper import WhisperModel

    model = WhisperModel(
        str(args.model),
        device="cpu",
        compute_type="int8",
        cpu_threads=4,
        num_workers=1,
        local_files_only=True,
    )
    if args.check:
        result = {"ready": True, "device": "cpu", "compute_type": "int8", "model": str(args.model)}
    else:
        segments, info = model.transcribe(str(args.audio), beam_size=3, vad_filter=True)
        text = " ".join(segment.text.strip() for segment in segments).strip()
        result = {"text": text[:15000], "language": info.language}
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
