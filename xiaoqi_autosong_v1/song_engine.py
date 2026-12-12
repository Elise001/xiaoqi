"""点歌曲库、副歌片段转换调度、点歌指令解析、发送前切片。Python 3.11；读写音频用 soundfile。

数据目录（都在本目录下）：
    catalog.sqlite3      曲库
    vocals/<sha256>.flac 入库的整首音源，无损压缩（曲库 source 指向它，必需）
    vocals/<sha256>.lrc  同一版录音的带时间轴歌词（取音源时找得到才有），选副歌用
    vocals/<id>_<指纹>_* 副歌片段分离出的主唱和伴奏（指纹随模型变；可删，重转时重新分离；
                         总量超过 separator.CACHE_BYTES 按最久没用的删）
    converted/<id>.wav   做好的副歌成品（曲库 wav 指向它，必需）
    conversion_jobs/    每次转换的请求和日志；成功就删，失败留 7 天
    clips/              发送用的 16 kHz 片段；发完就删，残留 1 天后清
    jobs/               点歌记录（状态面板按它数今天点了几首），留 30 天
"""

from contextlib import contextmanager
import hashlib, json, os, re, subprocess, sys, time, uuid, sqlite3, shutil
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG = HERE / "autosong.json"


def read(p, default):
    return json.loads(Path(p).read_text(encoding="utf-8-sig")) if Path(p).is_file() else default


def write(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + "." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def settings():
    return read(CONFIG, {})


def norm(s):
    return re.sub(r"[^\w\u4e00-\u9fff]", "", s).casefold()


# \u5e73\u53f0\u4e0a\u6b4c\u624b\u3001\u6b4c\u540d\u5e38\u662f\u7e41\u4f53\uff08\u82b1\u6fa4\u9999\u83dc\u3001\u6200\u611b\uff09\uff0c\u8ddf\u70b9\u6b4c\u65f6\u6253\u7684\u7b80\u4f53\u6bd4\u4e4b\u524d\u5148\u8f6c\u4e00\u4e0b\uff08\u66f2\u5e93\u5339\u914d\u3001\u53d6\u97f3\u6e90\u90fd\u7528\uff09
TRAD = str.maketrans(
    "\u6fa4\u5f35\u9673\u5289\u694a\u9ec3\u83ef\u9127\u5091\u502b\u8b1d\u7f85\u99ae\u885b\u8607\u8449\u8d99\u5433\u912d\u937e\u8b5a\u8a31\u838a\u9f4a\u9f8d\u9cf3\u6771\u5049\u8aa0\u6a02\u9e97\u856d\u8cf4\u97d3\u76e7\u984f\u9112\u5b6b\u9322\u99ac\u5cf6\u908a\u5ee3\u6703\u611b\u6200\u74b0"
    "\u913a\u6eab\u8523\u7c21\u95dc\u8076\u9f94\u95bb\u7bc4\u842c\u9867\u8f1d\u8ce2\u9298\u570b\u5f37\u8208\u69ae\u5bf6\u9d6c\u9cf4\u9db4\u9ea5\u84ee\u9234\u975c\u5b0c\u85dd\u66c9\u8a9e\u8072\u5718\u968a\u98db\u98a8\u96f2\u9577\u9580\u958b\u70ba\u8207\u4f86\u6642\u9054\u6b61\u61b6"
    "\u5922\u71b1\u6230\u7d05\u7da0\u85cd\u8056\u9435\u528d\u5be7\u6182\u8070\u7a4e\u7469\u7dba\u8a69\u862d\u6b72\u6f22\u9678\u8cc8\u9b6f\u9b91\u56b4\u92d2\u6fe4\u8aaa\u8a71\u88e1\u5f8c\u5011\u500b\u9019\u55ce\u6c92\u8acb\u8b93\u898b\u89aa\u5c0d\u9084\u7121\u7de3\u50b7\u6dda",
    "\u6cfd\u5f20\u9648\u5218\u6768\u9ec4\u534e\u9093\u6770\u4f26\u8c22\u7f57\u51af\u536b\u82cf\u53f6\u8d75\u5434\u90d1\u949f\u8c2d\u8bb8\u5e84\u9f50\u9f99\u51e4\u4e1c\u4f1f\u8bda\u4e50\u4e3d\u8427\u8d56\u97e9\u5362\u989c\u90b9\u5b59\u94b1\u9a6c\u5c9b\u8fb9\u5e7f\u4f1a\u7231\u604b\u73af"
    "\u909d\u6e29\u848b\u7b80\u5173\u8042\u9f9a\u960e\u8303\u4e07\u987e\u8f89\u8d24\u94ed\u56fd\u5f3a\u5174\u8363\u5b9d\u9e4f\u9e23\u9e64\u9ea6\u83b2\u94c3\u9759\u5a07\u827a\u6653\u8bed\u58f0\u56e2\u961f\u98de\u98ce\u4e91\u957f\u95e8\u5f00\u4e3a\u4e0e\u6765\u65f6\u8fbe\u6b22\u5fc6"
    "\u68a6\u70ed\u6218\u7ea2\u7eff\u84dd\u5723\u94c1\u5251\u5b81\u5fe7\u806a\u9896\u83b9\u7eee\u8bd7\u5170\u5c81\u6c49\u9646\u8d3e\u9c81\u9c8d\u4e25\u950b\u6d9b\u8bf4\u8bdd\u91cc\u540e\u4eec\u4e2a\u8fd9\u5417\u6ca1\u8bf7\u8ba9\u89c1\u4eb2\u5bf9\u8fd8\u65e0\u7f18\u4f24\u6cea",
)


def fold(s):
    """\u6bd4\u8f83\u7528\uff1a\u7e41\u4f53\u8f6c\u7b80\u4f53\u518d norm\uff08\u66f2\u5e93 id \u4ecd\u7528 norm\uff0c\u4e0d\u53d7\u5f71\u54cd\uff09\u3002"""
    return norm(str(s or "").translate(TRAD))


@contextmanager
def connect():
    db = sqlite3.connect(HERE / "catalog.sqlite3", timeout=30)
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE IF NOT EXISTS songs(id TEXT PRIMARY KEY,title TEXT,artist TEXT,source TEXT,sha256 TEXT,status TEXT,wav TEXT,error TEXT)"
    )
    try:
        with db:
            yield db
    finally:
        db.close()


def rows():
    with connect() as db:
        return [dict(r) for r in db.execute("SELECT * FROM songs ORDER BY title")]


def update(sid, **fields):
    if set(fields) - {"status", "wav", "error"}:
        raise ValueError("未知字段")
    with connect() as db:
        db.execute(
            "UPDATE songs SET " + ",".join(k + "=?" for k in fields) + " WHERE id=?",
            (*fields.values(), sid),
        )


def validate(p):
    """单声道或双声道的音频（WAV/FLAC），返回时长（秒）。"""
    import soundfile as sf

    info = sf.info(str(p))
    if info.frames == 0 or info.channels not in (1, 2):
        raise ValueError("需要单声道或双声道音频")
    return info.frames / info.samplerate


def _to_flac(src, dest):
    """无损转成 FLAC（16/24 位照原样，浮点和 32 位存 24 位），分块转，不整首读进内存。"""
    import soundfile as sf

    tmp = dest.with_name(dest.name + "." + uuid.uuid4().hex + ".tmp")
    with sf.SoundFile(str(src)) as audio:
        subtype = audio.subtype if audio.subtype in ("PCM_16", "PCM_24") else "PCM_24"
        with sf.SoundFile(
            str(tmp), "w", audio.samplerate, audio.channels, subtype, format="FLAC"
        ) as out:
            for block in audio.blocks(blocksize=1 << 16, dtype="int32"):
                out.write(block)
    os.replace(tmp, dest)


def add(path, title, artist="", lyric=""):
    """整首音源入库：按内容摘要存成 vocals/<sha256>.flac（采样和原文件一样，比 16 位 WAV 小一半左右）。

    lyric 是同一版录音的 LRC 歌词，存在旁边的 <sha256>.lrc，转换时按它找副歌。"""
    p = Path(path)
    validate(p)
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    sid = hashlib.sha256((norm(title) + "|" + norm(artist)).encode()).hexdigest()[:24]
    folder = HERE / "vocals"
    folder.mkdir(exist_ok=True)
    dest = folder / (digest + ".flac")
    if not dest.exists():
        _to_flac(p, dest)
    if lyric:
        dest.with_suffix(".lrc").write_text(lyric, encoding="utf-8")
    with connect() as db:
        old = db.execute("SELECT * FROM songs WHERE id=?", (sid,)).fetchone()
        if old and old["sha256"] == digest:
            return sid
        db.execute(
            "INSERT OR REPLACE INTO songs VALUES(?,?,?,?,?,?,?,?)",
            (sid, title, artist, str(dest.relative_to(HERE)), digest, "待转换", "", ""),
        )
    return sid


def resolve(title, artist=""):
    found = [
        r
        for r in rows()
        if norm(r["title"]) == norm(title) and (not artist or norm(r["artist"]) == norm(artist))
    ]
    if not found:

        def base_title(s):
            return norm(re.sub(r"[\(（\[【][^\)）\]】]*[\)）\]】]", "", s))

        found = [
            r
            for r in rows()
            if base_title(r["title"]) == norm(title)
            and (not artist or norm(r["artist"]) == norm(artist))
        ]
    if len(found) > 1:
        raise RuntimeError("同名歌曲，请用：点歌 歌名 - 歌手")
    if not found:
        raise RuntimeError("曲库尚未收录这首歌，请上传音源补库。")
    return found[0]


def kill_tree(proc):
    """连孙进程一起杀：Windows 上 Popen.kill 只杀直接子进程，分离/转换的孙进程会一直占着显卡。"""
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False
        )
    proc.kill()


def run_tree(cmd, timeout, **kwargs):
    """subprocess.run 的替身，超时时杀整棵进程树再抛 TimeoutExpired。"""
    if kwargs.pop("capture_output", False):
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with subprocess.Popen(cmd, **kwargs) as proc:
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            proc.communicate()
            raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def utf8_env():
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["HF_HUB_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    return env


def publish(r, out, src, clip=None):
    duration = validate(out)
    limit = validate(src)
    if clip:
        limit = min(limit, float(clip))
    if duration < limit * 0.7:
        raise RuntimeError("转换结果明显短于音源，未保存为完整歌曲")
    folder = HERE / "converted"
    folder.mkdir(exist_ok=True)
    dest = folder / (r["id"] + ".wav")
    if Path(out).resolve() != dest.resolve():
        tmp = dest.with_suffix(".recover.tmp.wav")
        shutil.copy2(out, tmp)
        os.replace(tmp, dest)
    update(r["id"], status="可点歌", wav=str(dest.relative_to(HERE)), error="")
    return dict(title=r["title"], artist=r["artist"], id=r["id"], wav=str(dest), cached=False)


def prune(folder, days):
    """删 folder 下超过 days 天没动过的文件和子目录。"""
    cutoff = time.time() - days * 86400
    for p in Path(folder).glob("*"):
        try:
            if p.stat().st_mtime >= cutoff:
                continue
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
        except OSError:
            pass


# 微信语音最长 60 秒，发送器录音比音频多 1.2 秒（按键前后的留白），55 秒留出余量
MAX_CLIP = 55.0


def clip_seconds():
    """点歌只做一小段：默认 55 秒，可在 autosong.json 用 clip_seconds 改短。"""
    try:
        value = float(settings().get("clip_seconds") or 0)
    except (TypeError, ValueError):
        value = 0.0
    return min(value, MAX_CLIP) if value > 1 else MAX_CLIP


def get_song(title, artist="", emit=print):
    r = resolve(title, artist)
    p = HERE / r["wav"] if r["wav"] else None
    if p and p.is_file():
        validate(p)
        return dict(title=r["title"], artist=r["artist"], id=r["id"], wav=str(p), cached=True)
    c = settings()
    src = HERE / r["source"]
    if not src.is_file():
        raise RuntimeError("缺少完整人声音源")
    lock = HERE / "conversion.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise RuntimeError(
            "已有转换任务；请等待完成。如上次崩溃，请关闭转换进程后再处理 conversion.lock。"
        )
    os.close(fd)
    try:
        py = Path(c["controller_python"])
        studio = Path(c["studio"])
        if not py.is_file():
            raise RuntimeError("现有转换Python不存在：" + str(py))
        if not (studio / "song_core.py").is_file():
            raise RuntimeError("现有 song_core.py 不存在：" + str(studio))
        update(r["id"], status="转换中", error="")
        emit("转换副歌：" + r["title"])
        prune(HERE / "conversion_jobs", 7)
        job = HERE / "conversion_jobs" / uuid.uuid4().hex
        job.mkdir(parents=True)
        destination = job / "output.wav"
        result_file = job / "result.json"
        request = job / "request.json"
        clip = clip_seconds()
        write(
            request,
            dict(
                studio=str(studio),
                source=str(src.resolve()),
                reference=str(c.get("reference") or ""),
                name="xq_" + r["id"],
                title=r["title"],
                destination=str(destination.resolve()),
                result=str(result_file.resolve()),
                clip_seconds=clip,
                start=(CHORUS_MAP.get(r["id"]) or [None])[0],
            ),
        )
        log = job / "conversion.log"
        # Binary file handles avoid every Windows console codepage decoding dependency.
        with log.open("wb") as output:
            proc = run_tree(
                [str(py), "-X", "utf8", "-u", str(HERE / "conversion_worker.py"), str(request)],
                stdout=output,
                stderr=subprocess.STDOUT,
                env=utf8_env(),
                timeout=3600,  # 55 秒副歌：分离 + 转换平时几分钟
            )
        data = read(result_file, {})
        if proc.returncode or not data.get("ok"):
            reason = data.get("error") or log.read_bytes()[-3500:].decode("utf-8", errors="replace")
            raise RuntimeError(str(reason) + "\n详细日志：" + str(log))
        # Destination is known before starting; do not trust console output for paths.
        result = publish(r, destination, src, clip=clip)
        result["clip"] = clip
        shutil.rmtree(job, ignore_errors=True)  # 成品已复制到 converted/
        return result
    except Exception as exc:
        update(r["id"], status="失败", error=str(exc))
        raise
    finally:
        lock.unlink(missing_ok=True)


# 这些开头一定是在点歌，后面直接跟歌名。来/放/点/整（一）首 日常也说（来首诗、点首菜），
# 必须紧跟「歌」、《》或空格才算
_STRONG = r"点歌|唱一?首歌?|(?:来|放|点|整)一?首(?:歌|(?=\s*《)|\s+)"
# 这些说法日常也常用（来个表情包、我想听你说），必须带《》才算点歌
_WEAK = r"唱|唱个|唱一个|唱一下|唱下|来个|来一个|我要听|我想听|想听|听|放|放个|放一个"
_ASK = r"(?:请|麻烦|能不能|可不可以|可以|要不|你)?(?:给我|给大家|帮我|为我)?"
_TAIL = re.compile(
    r"(?:[\s,，]*(?:给(?:我|你|大家|我们|你们)?听听?|听听|听一下|来听听|可以吗|行吗|行不行|好不好|好吗|"
    r"谢谢|麻烦了|快点|吧|呀|啊|哦|嘛|呗|呢|叭)[！!。？?~～\s]*)+$"
)
# 没加《》的“歌名”里出现这些，是在聊天/提问（整首歌都很好听、点歌怎么用），不是歌名
_CHATTER = re.compile(r"怎么|什么|为什么|如何|啥|功能|吗|呢|了|都|太|好听|难听|是不是")
# 《》里是书、剧、节目（我想听《三体》有声书）
_NOT_SONG = re.compile(r"有声书|小说|广播剧|评书|相声|播客|电台|故事|电影|电视剧|节目|诗|书")
_GENERIC = {
    "",
    "歌",
    "一首",
    "一首歌",
    "首歌",
    "个",
    "一个",
    "什么",
    "啥",
    "什么歌",
    "点什么",
    "随便",
    "随便一首",
}


def _clean_name(s):
    return str(s or "").strip(" \t《》「」『』\"'“”：:，,、。.！!？?~～-—–－")


# 歌名里带这些的是翻唱或改过的版本：原版排在它们前面（曲库匹配、网上取音源都用）。
# 括号里写着「…版」的（双声道版、独唱版）也算改过的版本
COVER = re.compile(
    r"深情|翻唱|翻自|原唱|(?<![a-z])(?:cover|dj|remix|live)(?![a-z])|伴奏|女声版|男声版|女生版|男生版|现场|演唱会|改编|抖音"
    r"|[\(（\[【][^\)）\]】]*版",
    re.I,
)


# 只说要原版、没说是谁（晴天 原唱 / 晴天原唱版）：歌手留空，曲库和取音源本来就优先原版
_ORIGINAL = re.compile(r"[\s\(（\[【]*(?:原唱版?|原版|原声版?)[\)）\]】]?$")
# 歌手前后的提示词：原唱周杰伦 / 演唱：周杰伦 / 周杰伦版 / 周杰伦唱的 / 周杰伦原唱
_ARTIST_HEAD = re.compile(r"^(?:原唱|演唱|歌手)\s*[:：]?\s*")
_ARTIST_TAIL = re.compile(r"\s*(?:演?唱的?|原唱|的?版本?|的)$")
# 「深情版」「DJ版」「粤语版」说的是版本不是歌手，这种整句留作歌名（曲库里就叫「晴天(深情版)」）
_VERSION = re.compile(
    r"深情|翻唱|dj|remix|live|现场|伴奏|纯音乐|钢琴|吉他|加速|慢速|女生|男生|女声|男声|抖音|粤语|国语|日语|英文|中文|完整|新|老",
    re.I,
)


def _artist_hint(s):
    """「周杰伦版」「原唱：周杰伦」「（周杰伦唱的）」→ 周杰伦；只说「原唱」「原版」得空；说的是版本（深情版）得 None。"""
    s = _clean_name(re.sub(r"^[\s\(（\[【]+|[\s\)）\]】]+$", "", str(s or "")))
    s = _clean_name(_ARTIST_TAIL.sub("", _ARTIST_HEAD.sub("", s)))
    if s in ("原", "原版"):
        return ""
    return None if _VERSION.fullmatch(s) else s


def _split_title_artist(value):
    """拆歌名和歌手。没有分隔或提示词就整句当歌名（「周杰伦的晴天」「晴天 周杰伦」由 interpretations 两种都试）。"""
    tries = []
    # 晴天-周杰伦 / 晴天 by 周杰伦 / 晴天，周杰伦版 / 晴天、周杰伦
    parts = re.split(r"\s*[-—–－]+\s*|\s+by\s+|\s*[，,、]+\s*", value, maxsplit=1, flags=re.I)
    if len(parts) == 2 and _clean_name(parts[0]) and _clean_name(parts[1]):
        tries.append((parts[0], parts[1]))
    # 晴天 周杰伦版 / 晴天（原唱 周杰伦）/ 晴天 周杰伦唱的
    m = re.fullmatch(
        r"(.+?)[\s\(（\[【]+((?:原唱|演唱)\s*[:：]?\s*.+|.+?(?:版本?|演?唱的|原唱))[\)）\]】]?",
        value,
    )
    if m and _clean_name(m.group(1)):
        tries.append((m.group(1), m.group(2)))
    # 周杰伦唱的晴天 / 周杰伦版晴天 / 原唱周杰伦的晴天；带括号的不拆，「晴天(深情版)」整个是歌名
    m = re.fullmatch(
        r"(?:原唱)?([^\s\(（\[【]{2,}?)(?:演?唱的|版的?|原唱的)([^\(（\[【]+)", value
    ) or re.fullmatch(r"(?:原唱|演唱)[:：]?\s*([^\s\(（\[【]{2,}?)的([^\(（\[【]+)", value)
    if m:
        tries.append((m.group(2), m.group(1)))
    for title, who in tries:
        hint = _artist_hint(who)
        if hint is not None:
            return title, hint
    return value, ""


def parse_request(text):
    """识别点歌指令，返回 {title, artist}；不是点歌返回 None。

    支持：点歌 晴天 / 点歌 晴天-周杰伦 / 点歌，晴天，周杰伦版 / 点歌 周杰伦唱的晴天 /
    来首《晴天》周杰伦 / 唱一首周杰伦的《晴天》给我听吧。
    title 为空表示是在点歌但没说清唱哪首（含「点歌怎么用」这类提问），由调用方提示用法。
    """
    text = (
        str(text or "")
        .replace("\u200b", "")
        .replace("\ufeff", "")
        .replace("\u2005", " ")
        .replace("\u00a0", " ")
        .replace("\u3000", " ")
        .strip()
    )
    # Raw DB group text may retain sender-ID + colon/newline before the mention.
    text = re.sub(
        r"^(?:wxid_[A-Za-z0-9_-]+|[A-Za-z0-9_-]{3,}(?:@stranger)?)\s*[:：]\s*\n?",
        "",
        text,
    ).strip()
    text = re.sub(r"^(?:@\S+\s*)+", "", text).strip()
    try:
        import xiaoqi_identity as identity

        text = identity.strip_address(text).strip()
    except Exception:
        pass
    text = text.lstrip("，,、 ")
    m = re.fullmatch(_ASK + r"(" + _STRONG + r")[\s:：，,、]*(.*)", text, re.S)
    if not m:
        m = re.fullmatch(_ASK + r"(" + _WEAK + r")[\s:：，,、]*(.*《[^》]+》.*)", text, re.S)
    if not m:
        return None
    value = re.sub(r"完整版|完整首|完整|整首|全部|从头到尾|唱完", "", m.group(2)).strip()
    value = _TAIL.sub("", value).strip()
    if len(value) > 80:
        return None
    title, artist = value, ""
    quoted = re.search(r"《([^》]+)》", value)
    if quoted:
        title = quoted.group(1)
        rest = (value[: quoted.start()] + " " + value[quoted.end() :]).strip()
        if _NOT_SONG.search(rest):
            return None
        artist = _artist_hint(re.sub(r"^by\s", "", _clean_name(rest), flags=re.I)) or ""
    elif _CHATTER.search(value):
        # 「点歌」本身是在问这个功能：回用法；别的开头（放首歌我睡觉了）就是聊天
        return dict(title="", artist="") if m.group(1) == "点歌" else None
    else:
        title, artist = _split_title_artist(value)
    title, artist = _clean_name(_ORIGINAL.sub("", _clean_name(title))), _clean_name(artist)
    if title in _GENERIC or not norm(title):
        title = ""
    # 只唱副歌片段（最多 55 秒），整首转换不再提供
    return dict(title=title, artist=artist)


def interpretations(title, artist=""):
    """一句点歌可能的 (歌名, 歌手) 读法，按可能性排序。

    「周杰伦的晴天」「晴天 周杰伦」既可能整句就是歌名，也可能是歌手+歌名；先按原样，再按拆开的试。
    """
    out = [(title, artist)]
    if artist:
        return out
    if "的" in title:
        who, _, name = title.partition("的")
        if who.strip() and name.strip():
            out.append((name.strip(), who.strip()))
    if not title.isascii() and " " in title.strip():  # 英文歌名本身就带空格，不拆
        name, _, who = title.strip().rpartition(" ")
        out.append((name.strip(), who.strip()))
    return out


CHORUS_MAP = {
    # 恋爱循环: 71.5s ~ 99.0s (27.5s) is the iconic chorus ("demo sonnan ja dame, mou sonnan ja hora...")
    "7466306aa6266446ba9a9d29": [72.0],
    # Let Me Be With You: 53.5s ~ 81.0s (27.5s) is the iconic chorus ("Let me be with you...")
    "cee767bf0b1d686fbba072bb": [53.5],
}


def segments(result, limit=MAX_CLIP):
    """成品切成发微信语音用的单声道片段（最长 limit 秒，头尾淡入淡出防爆音），返回 [路径]。

    在机器人进程里跑；重采样交给发送器。
    """
    import numpy as np
    import soundfile as sf

    limit = min(limit, MAX_CLIP)
    info = sf.info(str(result["wav"]))
    audio, rate = sf.read(
        str(result["wav"]), frames=int(limit * info.samplerate), dtype="float32", always_2d=True
    )
    audio = audio.mean(axis=1)
    n_in, n_out = min(len(audio), int(0.3 * rate)), min(len(audio), int(0.8 * rate))
    audio[:n_in] *= np.linspace(0.0, 1.0, n_in, dtype="float32")
    audio[len(audio) - n_out :] *= np.linspace(1.0, 0.0, n_out, dtype="float32")
    clips = HERE / "clips"
    prune(clips, 1)  # 发完会删，这里只清崩溃留下的
    out = clips / uuid.uuid4().hex / "001.wav"
    out.parent.mkdir(parents=True)
    sf.write(str(out), audio, rate, subtype="PCM_16")
    return [str(out)]


if __name__ == "__main__":
    import argparse

    a = argparse.ArgumentParser()
    a.add_argument("--title", required=True)
    a.add_argument("--artist", default="")
    args = a.parse_args()
    try:
        print(
            json.dumps(
                {
                    "ok": True,
                    **get_song(args.title, args.artist, emit=lambda s: print(s, file=sys.stderr)),
                },
                ensure_ascii=True,
            )
        )
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=True))
        sys.exit(2)
