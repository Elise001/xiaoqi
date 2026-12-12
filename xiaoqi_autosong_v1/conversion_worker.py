"""转换子进程入口（speech/.venv）：读 request.json，分离→转音色→混音，结果写 result.json。

路径只经 UTF-8 JSON 文件传递，不走控制台输出（Windows 代码页会把中文路径弄乱）。
"""

import json, os, sys, shutil, traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent


def save(path, data):
    path = Path(path)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=True), encoding="utf-8")
    os.replace(tmp, path)


def main(request_path):
    request_path = Path(request_path)
    req = json.loads(request_path.read_text(encoding="utf-8"))
    result = Path(req["result"])
    try:
        sys.path.insert(0, req["studio"])
        sys.path.insert(0, str(HERE))
        import song_core
        from separator import separate_convert_and_mix

        dest = Path(req["destination"])
        output = Path(
            separate_convert_and_mix(
                req["source"],
                req["name"].removeprefix("xq_"),
                song_core,
                dest,
                reference=req.get("reference") or None,
                clip_seconds=float(req.get("clip_seconds") or 0) or None,
                start=req.get("start"),
                title=req.get("title") or "",
            )
        )
        if not output.is_file():
            raise FileNotFoundError("转换器返回路径不存在：" + str(output))
        tmp = dest.with_suffix(".tmp.wav")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if output.resolve() != dest.resolve():
            shutil.copy2(output, tmp)
            os.replace(tmp, dest)
        save(result, {"ok": True, "wav": str(dest)})
    except Exception as exc:
        save(result, {"ok": False, "error": str(exc), "traceback": traceback.format_exc()})
        raise


if __name__ == "__main__":
    main(sys.argv[1])
