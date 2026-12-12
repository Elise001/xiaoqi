"""点歌：认指令、后台取音源和制作（单线程池），主线程按段发语音并回读送达；结果不明不重发。

唱完记一条她自己的聊天原文（[我唱了《X》……]），她才知道那首是自己唱的。
"""

import concurrent.futures, hashlib, json, random, re, shutil, subprocess, threading, time
import xiaoqi_identity as identity
from pathlib import Path

HERE = Path(__file__).resolve().parent
from .song_engine import (
    parse_request,
    prune,
    rows,
    run_tree,
    segments,
    settings,
    utf8_env,
    write,
)
from .song_fetch import match_catalog as _match

_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=1)
_LOCK = threading.Lock()
_JOBS = []
_KNOWN = {}
_LAST = 0
NOT_SENT_TRIES = 3  # 一段语音确定没发出去时最多试这么多次
# 点歌回执：几种短的口语说法随机挑一句（{t} 歌名，{a} 歌手）
RECEIPTS = {
    "find_original": (
        "《{t}》是吧，我先去找原唱的版本",
        "行，《{t}》，我先查查原唱是谁",
        "《{t}》，等我翻翻原唱",
        "好，先找《{t}》的原唱版",
    ),
    "find_artist": (
        "{a}的《{t}》我还没唱过，去网上找找",
        "曲库里没有{a}唱的《{t}》，我去找一下",
        "{a}的《{t}》啊，等我找找音源",
    ),
    "ready": (
        "《{t}》，这就唱",
        "行，《{t}》副歌马上来",
        "《{t}》我会，稍等",
    ),
    "practice": (
        "《{t}》第一次唱，我先练一下",
        "《{t}》还没练过，练好就发",
        "好，《{t}》我先练练，等我一会儿",
    ),
}


def receipt(kind, title, artist=""):
    return random.choice(RECEIPTS[kind]).format(t=title, a=artist)


USAGE = (
    "想听哪首呀？这样点：\n• 点歌 晴天\n• 点歌 晴天-周杰伦\n• 来首《小幸运》\n"
    "我会挑最好听的那段副歌唱给你，最多 55 秒～发「曲库」看看我已经会的歌。"
)


def _strip(text):
    """去掉发送人前缀、@ 和开头叫她的名字，剩下真正的指令。"""
    clean = (
        str(text or "")
        .replace("\u200b", "")
        .replace("\ufeff", "")
        .replace("\u2005", " ")
        .replace("\u00a0", " ")
        .strip()
    )
    clean = re.sub(
        r"^(?:wxid_[A-Za-z0-9_-]+|[A-Za-z0-9_-]{3,}(?:@stranger)?)\s*[:：]\s*\n?",
        "",
        clean,
    ).strip()
    clean = identity.strip_address(clean).strip()
    return re.sub(r"^(?:@\S+[\s\u2005\u00a0]*)+", "", clean).strip()


def explicit(text):
    """以「点歌」开头就是明确的指令，群里不用 @ 也接；「来首/唱一首/放首歌」日常也说，群里仍要 @ 或点名。"""
    return _strip(text).startswith("点歌")


def command(chat, text):
    raw_clean = _strip(text)
    # Handle catalog inquiry
    if raw_clean in (
        "点歌曲库",
        "点歌歌单",
        "曲库",
        "歌单",
        "点歌列表",
        "听歌列表",
        "你会唱什么歌",
        "你会唱哪些歌",
        "你会唱什么",
        "点歌帮助",
        "怎么点歌",
    ):
        all_songs = rows()
        available = [r["title"] for r in all_songs if r.get("status") == "可点歌"]
        if not available:
            return "我现在的曲库还没有准备好的歌曲哦，可以稍后再来看看～"
        return (
            "【翻唱曲库】\n目前收录可点的歌：\n"
            + "\n".join(f"{i + 1}. 《{t}》" for i, t in enumerate(available))
            + "\n\n💡 点歌方式：\n• 点歌 歌名，或 点歌 歌名-歌手（如：点歌 恋爱循环）\n• 曲库没有的我会去网上找，挑最好听的那段副歌唱，最多 55 秒"
        )

    req = parse_request(raw_clean)
    if not req:
        return None
    if not req["title"]:
        return USAGE

    print(
        "点歌指令已识别",
        "群聊" if str(chat).endswith("@chatroom") else "私聊",
        req["title"],
        req["artist"],
        flush=True,
    )
    c = settings()
    if not c.get("wechat_enabled", True):
        return "点歌已关闭。"
    if (Path(c["project"]) / "STOP_XIAOQI").exists():
        return None

    # 点名了歌手：曲库里有这位唱的就直接用。没点名要先上网认出原唱，曲库里有原唱的才用（后台做）
    matched = _match(rows(), req["title"], req["artist"]) if req["artist"] else []
    # 同一句 30 秒内只认一次、队列满了就不接：都在上网找歌之前判断
    key = hashlib.sha256((str(chat) + "|" + str(text)).encode()).hexdigest()
    with _LOCK:
        now = time.time()
        for k in [k for k, t in _KNOWN.items() if now - t >= 30]:
            del _KNOWN[k]
        if key in _KNOWN:
            return "已收到，请等当前点歌完成。"
        if len(_JOBS) >= 3:
            return "点歌队列已满，请稍候。"
        _KNOWN[key] = now
        job = dict(
            id=hashlib.sha256((key + str(time.time())).encode()).hexdigest()[:20],
            chat=str(chat),
            request=req,
            created=time.time(),
            status="queued",
            parts=None,
            next=0,
        )
        _JOBS.append((job, _POOL.submit(_work, job, matched, c)))
        prune(HERE / "jobs", 30)
        write(HERE / "jobs" / (job["id"] + ".json"), job)

    if not req["artist"]:
        return receipt("find_original", req["title"])
    if not matched:
        return receipt("find_artist", req["title"], req["artist"])
    if matched[0].get("status") == "可点歌":
        return receipt("ready", matched[0]["title"])
    return receipt("practice", matched[0]["title"])


class SongFailed(RuntimeError):
    """点歌没成，str() 就是发进聊天的那句话（不带报错原文和路径）。"""


def cover_note(got, title):
    """原唱的版本拿不到、用了别人唱的：先照实说一声。"""
    if not got.get("cover_of"):
        return ""
    who = got.get("artist") or "网友"
    return (
        "先说一声：" + got["cover_of"] + "原唱的《" + title + "》这回没拿到，"
        "这次唱的是" + who + "翻唱的版本～"
    )


def _work(job, matched, c):
    """后台线程：曲库没有（或没点名歌手）就先上网认原唱、找音源，再制作。要转换时独占显卡。"""
    req = job["request"]
    if not matched:
        got = _fetch(req["title"], req["artist"], c)
        for warning in got.get("warnings") or []:  # 如「网易云登录凭证可能过期」，进机器人日志
            print(warning, flush=True)
        if not got.get("ok"):
            print("点歌取音源失败", req["title"], got.get("error"), flush=True)
            available = [r["title"] for r in rows() if r.get("status") == "可点歌"]
            tail = (
                ("要不先听听我会的：" + "、".join(f"《{t}》" for t in available[:8]))
                if available
                else ""
            )
            if req["artist"]:
                # 别的歌手的版本不拿来顶，照实说为什么唱不了
                raise SongFailed(
                    "呜，"
                    + req["artist"]
                    + "唱的《"
                    + req["title"]
                    + "》我这回唱不了："
                    + (got.get("reason") or "网上没找到能用的音源")
                    + "。不挑版本的话发「点歌 "
                    + req["title"]
                    + "」，我找个能唱的。"
                    + tail
                )
            raise SongFailed(
                "呜，曲库还没收录《"
                + req["title"]
                + "》，我去网上翻了一圈也没找到能唱的版本……换个写法试试？比如「点歌 歌名-歌手」。"
                + tail
            )
        print(
            "点歌取到音源",
            req["title"],
            "→",
            got.get("title"),
            got.get("artist"),
            got.get("source"),
            got.get("source_name"),
            str(got.get("kbps") or "") + "kbps" if got.get("kbps") else "",
            "原唱",
            got.get("original") or "（定不出）",
            got.get("votes"),
            "翻唱顶替" if got.get("cover_of") else "",
            flush=True,
        )
        job["note"] = cover_note(got, req["title"])
        matched = [r for r in rows() if r["id"] == got.get("id")]
        if not matched:
            raise SongFailed(
                "《" + req["title"] + "》拿下来了，但入库时没对上曲库条目，先记一笔，下次再试。"
            )
    # 使用实际入库的曲目名和歌手，确保制作进程能精确查找到对应歌曲
    job["request"] = dict(req, title=matched[0]["title"], artist=matched[0].get("artist") or "")
    wav = matched[0].get("wav") or ""
    if matched[0].get("status") == "可点歌" and wav and (HERE / wav).is_file():
        return _generate(job["request"], c)  # 已有成品，不碰显卡
    import xiaoqi_voice

    # 分离 + Seed-VC 要好几 GB 显存，和常驻语音合成进程（约 4.5 GB）挤不下 8 GB
    with xiaoqi_voice.gpu_exclusive():
        return _generate(job["request"], c)


def _fetch(title, artist, c):
    """song_fetch 子进程：认原唱，曲库有原唱的就直接给那一条，没有就上网取原唱音源入库。"""
    try:
        r = run_tree(
            [
                c["controller_python"],
                "-X",
                "utf8",
                "-m",
                "xiaoqi_autosong_v1.song_fetch",
                "--title",
                str(title),
                "--artist",
                str(artist or ""),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,  # 三家计票、找原唱、B站，再下几首试
            env=utf8_env(),
            cwd=HERE.parent,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": type(exc).__name__ + ": " + str(exc)[:160]}
    lines = [x for x in str(r.stdout).strip().splitlines() if x.strip()]
    if not lines:
        return {"ok": False, "error": (r.stderr or "取音源进程没有输出")[-200:]}
    try:
        return json.loads(lines[-1])
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": lines[-1][:200]}


def _generate(req, c):
    try:
        r = _run_engine(req, c)
    except subprocess.TimeoutExpired:
        # 整棵进程树已被杀，制作进程来不及删自己的锁
        (HERE / "conversion.lock").unlink(missing_ok=True)
        raise
    if not r.stdout.strip():
        raise RuntimeError(r.stderr[-800:] or "制作进程没有输出")
    result = json.loads(r.stdout.strip().splitlines()[-1])
    if not result.get("ok"):
        raise RuntimeError(result.get("error", "制作失败"))
    return result


def _run_engine(req, c):
    return run_tree(
        [
            c["controller_python"],
            "-X",
            "utf8",
            "-m",
            "xiaoqi_autosong_v1.song_engine",
            "--title",
            req["title"],
            "--artist",
            req["artist"],
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=3700,  # 比制作进程自己的 3600 秒多一点；超时杀整棵进程树，显卡不能一直被占
        env=utf8_env(),
        cwd=HERE.parent,
    )


def sung_note(result, seconds):
    """唱完记进聊天原文的那句（约定 C5）：[我唱了《奇妙的约会》（洪钟版）副歌，约55秒语音]。"""
    who = str(result.get("artist") or "").strip()
    version = f"（{who}版）" if who else ""
    return f"[我唱了《{result['title']}》{version}副歌，约{round(seconds)}秒语音]"


def _record_sung(uid, job):
    import soundfile as sf

    import xiaoqi_memory as memory

    try:
        seconds = sum(sf.info(str(part)).duration for part in job["parts"])
        result = dict(job["result"], title=job["result"].get("title") or job["request"]["title"])
        memory.record(
            uid, "assistant", sung_note(result, seconds), event_key="work:song:" + job["id"]
        )
    except Exception as exc:  # noqa: BLE001  记账出错不影响已经发出去的歌
        print("点歌作品记账跳过", type(exc).__name__, str(exc)[:120], flush=True)


def dispatch_one(allowed, resolve_name, send_text, paused=False, wait=time.sleep):
    """主线程每轮调一次：最前面那首做好了就发一段语音，发完回读数据库确认送达。

    wait 是放音和等回执时用的等待（机器人传协作式等待，期间照常收消息、不碰界面）。
    """
    global _LAST
    c = settings()
    root = Path(c["project"])
    with _LOCK:
        if paused or (root / "STOP_XIAOQI").exists() or not c.get("wechat_enabled", True):
            for job, fut in _JOBS:
                fut.cancel()
                job["status"] = "cancelled"
                write(HERE / "jobs" / (job["id"] + ".json"), job)
            _JOBS.clear()
            return
        if not _JOBS or time.time() - _LAST < 5:
            return
        job, future = _JOBS[0]
        if not future.done():
            return
    uid = job["chat"]
    finished = False
    try:
        if time.time() - job["created"] > 21600 or not allowed(uid):
            job["status"] = "expired_or_disallowed"
            finished = True
            return
        name = resolve_name(uid)
        if not name:
            job["status"] = "target_unresolved"
            finished = True
            return
        try:
            result = future.result()
        except Exception as exc:
            job["status"] = "failed"
            job["error"] = str(exc)
            finished = True
            _LAST = time.time()
            if isinstance(exc, SongFailed):
                reply = str(exc)
            else:
                # 报错原文和日志路径只进日志，聊天里说人话
                print(
                    "点歌制作失败",
                    job["id"],
                    job["request"]["title"],
                    type(exc).__name__,
                    str(exc)[-800:],
                    flush=True,
                )
                reply = (
                    "《" + job["request"]["title"] + "》这次没唱成，嗓子卡住了……晚点再点一次试试？"
                )
            send_text(uid, reply)
            return
        if job["parts"] is None:
            job["parts"] = segments(result)
            job["result"] = result
        if not allowed(uid) or (root / "STOP_XIAOQI").exists():
            job["status"] = "cancelled"
            finished = True
            return
        import xiaoqi_voice as voice
        import xiaoqi_wechat_db as wechat_db

        db = wechat_db.current()
        before = voice.latest_seq(db, uid) if db is not None else None
        i = job["next"]
        if i == 0 and job.get("note") and not job.get("note_sent"):
            job["note_sent"] = True  # 只说一次，语音重试时不再重复
            send_text(uid, job["note"])
        job["status"] = "sending"
        write(HERE / "jobs" / (job["id"] + ".json"), job)
        _LAST = time.time()
        try:
            voice.deliver(name, job["parts"][i], wait)
        except voice.VoiceNotSent as exc:
            # 确定没发出去：下一轮再试，连着失败几次就记失败，不会重复发
            job["tries"] = job.get("tries", 0) + 1
            job["error"] = str(exc)
            finished = job["tries"] >= NOT_SENT_TRIES
            job["status"] = "not_sent" if finished else ("part_sent" if i else "queued")
            print("点歌语音没发出去", job["id"], repr(name), job["tries"], exc, flush=True)
            return
        if db is None:
            print("点歌语音已按完录音键，但没有绑定的微信数据库，无法回读", job["id"], flush=True)
        elif not voice.voice_landed(db, uid, db.get_self_info()["username"], before, wait=wait):
            # 没回读到就不再发后面的段，也不重发，交给人工核对
            job["status"] = "uncertain"
            job["error"] = "发送器报成功，但数据库没回读到这段语音"
            finished = True
            print("点歌语音发送结果待核实", job["id"], repr(name), flush=True)
            return
        job["next"] += 1
        finished = job["next"] == len(job["parts"])
        job["status"] = "sent" if finished else "part_sent"
        if finished:
            print("点歌语音已送达", job["id"], job["request"]["title"], repr(name), flush=True)
            _record_sung(uid, job)
    except Exception as exc:
        job["status"] = "uncertain" if job["status"] == "sending" else "failed"
        job["error"] = str(exc)
        finished = True
        print(
            "点歌发送出错", job["id"], job["status"], type(exc).__name__, str(exc)[:200], flush=True
        )
    finally:
        write(HERE / "jobs" / (job["id"] + ".json"), job)
        if finished:
            with _LOCK:
                if _JOBS and _JOBS[0][0] is job:
                    _JOBS.pop(0)
            if job.get("parts"):
                shutil.rmtree(Path(job["parts"][0]).parent, ignore_errors=True)
