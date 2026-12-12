# -*- coding: utf-8 -*-
"""摸鱼冲浪：自己刷各家公开热榜，挑几条有感觉的记一句自己的看法。

只读，不发消息。每轮直接读微博、抖音、B站、知乎、贴吧、百度的公开热榜（不登录），
同一个标题跨轮、跨平台只存一行（记平台、排名、首次/最近看到的时间）；
再让 DeepSeek 按她的口吻挑 1～2 条，写一句她自己的看法存起来，同时记一行进 browse 表。
冒泡、私聊主动找人、群里接话都从这里拿"还新鲜、这个聊天里还没提过"的看法（hint / recent_takes），
这是看法进提示词的唯一入口；拿出来几条、真提到几条按天记在 tally 表，刷完一轮时打进日志。
只在群里最近有人说话时刷（主循环睡觉时段本来就不跑这里）。

六家并发读，一家挂了不耽误别家；一家都没读到（本机断网、DNS 不通）时不等满间隔，
5 分钟起翻倍重试，日志写明每家的失败原因。

各平台的接口地址和字段参考了 imsyy/DailyHotApi（MIT License, Copyright (c) 2023 imsyy），
这里是自己写的 Python 实现。另外：B站排行榜 v2 要 wbi 签名，这里改读不用签名的"热门"列表；
微博 m.weibo.cn 接口在这个网络回 432，改读 weibo.com/ajax/side/hotSearch。
"""

import json
import random
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path

import xiaoqi_common as common
import xiaoqi_learning as learning
import xiaoqi_tieba as tieba

ROOT = Path(__file__).resolve().parent
DB = ROOT / "xiaoqi_browse.sqlite3"
SETTINGS = ROOT / "xiaoqi_browse_settings.json"
LOCK = threading.RLock()

DEFAULT = {
    "enabled": True,
    "platforms": ["weibo", "douyin", "bilibili", "zhihu", "tieba", "baidu"],
    "interval_minutes": 150,  # 两轮之间至少隔这么久（实际再随机多等 0～10 分钟）
    "per_platform": 15,  # 每个榜只看前几名
    "fresh_hours": 6,  # 这么久没在任何榜上看到，就算过气了
    "take_hours": 10,  # 看法写下多久以内还拿出来用
    "max_picks": 2,  # 每轮最多记几条看法
}

PLATFORM_NAMES = {
    "weibo": "微博",
    "douyin": "抖音",
    "bilibili": "B站",
    "zhihu": "知乎",
    "tieba": "贴吧",
    "baidu": "百度",
}

# 时政、灾祸、伤亡、国际冲突这类，她不拿来聊，也不送去挑
_AVOID = re.compile(
    r"(习近平|总书记|中共|中央|全会|政治局|常委|国务院|外交部|国防部|发言人|人大|政协|两会|"
    r"党的|党员|党建|治党|纪委|反腐|落马|双开|政府|官员|部长|新华社|人民日报|"
    r"主席|总理|总统|解放军|军演|军事|美日|台海|台独|战争|导弹|空袭|袭击|冲突|制裁|关税|选举|"
    r"特朗普|拜登|普京|泽连斯基|内塔尼亚胡|乌克兰|俄罗斯|以色列|巴勒斯坦|加沙|伊朗|"
    r"遇难|死亡|身亡|去世|离世|逝世|伤亡|丧生|遗体|地震|台风|洪水|事故|坠楼|坠机|爆炸|火灾|"
    r"杀人|杀害|被杀|命案|凶手|凶案|被捕|判刑|死刑|自杀|失联|疫情)"
)

_UA_PC = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)


def settings():
    """读 xiaoqi_browse_settings.json；没有就按默认写一份。类型不对的项用默认值。"""
    if not SETTINGS.exists():
        SETTINGS.write_text(json.dumps(DEFAULT, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        raw = json.loads(SETTINGS.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raw = {}
    conf = dict(DEFAULT)
    for key, default in DEFAULT.items():
        value = raw.get(key, default) if isinstance(raw, dict) else default
        if type(value) is type(default):
            conf[key] = value
    conf["platforms"] = [p for p in conf["platforms"] if p in PLATFORM_NAMES]
    for key, lo, hi in (
        ("interval_minutes", 10, 720),
        ("per_platform", 3, 50),
        ("fresh_hours", 1, 48),
        ("take_hours", 1, 72),
        ("max_picks", 0, 5),
    ):
        conf[key] = max(lo, min(hi, conf[key]))
    return conf


def _create_schema(c):
    c.execute(
        """CREATE TABLE IF NOT EXISTS hot(
            key TEXT PRIMARY KEY,
            platform TEXT NOT NULL,
            title TEXT NOT NULL,
            rank INTEGER NOT NULL,
            heat TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            brief TEXT NOT NULL DEFAULT '',
            first_seen REAL NOT NULL,
            last_seen REAL NOT NULL,
            judged INTEGER NOT NULL DEFAULT 0)"""
    )
    c.execute(
        """CREATE TABLE IF NOT EXISTS takes(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT NOT NULL,
            platform TEXT NOT NULL,
            title TEXT NOT NULL,
            take TEXT NOT NULL,
            time REAL NOT NULL)"""
    )
    c.execute(
        "CREATE TABLE IF NOT EXISTS used(chat TEXT NOT NULL, key TEXT NOT NULL, "
        "time REAL NOT NULL, PRIMARY KEY(chat,key))"
    )
    # 看法拿出来给模型几条（提示）、真被提到几条（用上），按天累计
    c.execute(
        "CREATE TABLE IF NOT EXISTS tally(day TEXT NOT NULL, key TEXT NOT NULL, "
        "n INTEGER NOT NULL, PRIMARY KEY(day,key))"
    )
    # 读过的东西的流水：热榜看法和贴吧研读（长期记忆按 id 增量读）
    c.execute(
        """CREATE TABLE IF NOT EXISTS browse(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            time TEXT NOT NULL,
            source TEXT,
            title TEXT,
            url TEXT,
            takeaway TEXT)"""
    )


def connect():
    c = sqlite3.connect(str(DB), timeout=10)
    c.execute("PRAGMA busy_timeout=10000")
    common.schema_once(c, DB, _create_schema)
    return c


def title_key(title):
    """去掉空白和标点后的标题，用来跨轮、跨平台判重。"""
    return re.sub(r"[\W_]+", "", str(title or "")).lower()


def _clean(text, limit=200):
    s = re.sub(r"<[^>]+>", "", str(text or ""))
    return re.sub(r"\s+", " ", s).strip()[:limit]


# ---------- 各家热榜 ----------


def _get(url, headers=None, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": _UA_PC, **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "ignore")


def _get_json(url, headers=None):
    return json.loads(_get(url, headers))


def parse_weibo(data):
    rows = []
    for item in (data.get("data") or {}).get("realtime") or []:
        word = _clean(item.get("word") or item.get("note"), 60)
        if not word or item.get("is_ad"):
            continue
        rows.append(
            {
                "title": word,
                "heat": str(item.get("num") or ""),
                "brief": _clean(item.get("label_name"), 10),
                "url": "https://s.weibo.com/weibo?q=" + urllib.parse.quote("#" + word + "#"),
            }
        )
    return rows


def parse_douyin(data):
    return [
        {
            "title": _clean(item.get("word"), 60),
            "heat": str(item.get("hot_value") or ""),
            "brief": "",
            "url": "https://www.douyin.com/hot/" + str(item.get("sentence_id") or ""),
        }
        for item in (data.get("data") or {}).get("word_list") or []
        if item.get("word")
    ]


def parse_bilibili(data):
    rows = []
    for item in (data.get("data") or {}).get("list") or []:
        if not item.get("title"):
            continue
        owner = (item.get("owner") or {}).get("name") or ""
        desc = _clean(item.get("desc"), 60)
        rows.append(
            {
                "title": _clean(item["title"], 80),
                "heat": str((item.get("stat") or {}).get("view") or ""),
                "brief": " ".join(
                    x for x in (f"UP主 {owner}" if owner else "", desc) if x and x != "-"
                ),
                "url": "https://www.bilibili.com/video/" + str(item.get("bvid") or ""),
            }
        )
    return rows


def parse_zhihu(data):
    rows = []
    for item in data.get("data") or []:
        target = item.get("target") or {}
        if not target.get("title"):
            continue
        qid = str(target.get("url") or "").rstrip("/").split("/")[-1]
        rows.append(
            {
                "title": _clean(target["title"], 80),
                "heat": _clean(item.get("detail_text"), 20),
                "brief": _clean(target.get("excerpt"), 80),
                "url": "https://www.zhihu.com/question/" + qid,
            }
        )
    return rows


def parse_tieba(data):
    topics = ((data.get("data") or {}).get("bang_topic") or {}).get("topic_list") or []
    return [
        {
            "title": _clean(item.get("topic_name"), 60),
            "heat": str(item.get("discuss_num") or ""),
            "brief": _clean(item.get("topic_desc"), 80),
            "url": str(item.get("topic_url") or "").replace("&amp;", "&"),
        }
        for item in topics
        if item.get("topic_name")
    ]


def parse_baidu(page):
    found = re.search(r"<!--s-data:(.*?)-->", str(page or ""), re.S)
    if not found:
        return []
    data = json.loads(found.group(1))
    cards = (data.get("data") or data).get("cards") or []
    rows = []
    for item in (cards[0].get("content") or []) if cards else []:
        if item.get("isTop") or not item.get("word"):
            continue  # 置顶那条是官方推的，不是热度排上来的
        rows.append(
            {
                "title": _clean(item["word"], 60),
                "heat": str(item.get("hotScore") or ""),
                "brief": _clean(item.get("desc"), 80),
                "url": str(item.get("rawUrl") or item.get("url") or ""),
            }
        )
    return rows


FETCHERS = {
    "weibo": lambda: parse_weibo(
        _get_json("https://weibo.com/ajax/side/hotSearch", {"Referer": "https://weibo.com/"})
    ),
    "douyin": lambda: parse_douyin(
        _get_json(
            "https://www.douyin.com/aweme/v1/web/hot/search/list/"
            "?device_platform=webapp&aid=6383&channel=channel_pc_web&detail_list=1",
            {"Referer": "https://www.douyin.com/"},
        )
    ),
    "bilibili": lambda: parse_bilibili(
        _get_json(
            "https://api.bilibili.com/x/web-interface/popular?ps=20&pn=1",
            {"Referer": "https://www.bilibili.com/"},
        )
    ),
    "zhihu": lambda: parse_zhihu(
        _get_json("https://api.zhihu.com/topstory/hot-lists/total?limit=50")
    ),
    "tieba": lambda: parse_tieba(_get_json("https://tieba.baidu.com/hottopic/browse/topicList")),
    "baidu": lambda: parse_baidu(_get("https://top.baidu.com/board?tab=realtime")),
}


def fetch(platform, limit=15):
    """读一家的榜 → [{title, heat, brief, url, rank}]，排名从 1 起。"""
    rows = FETCHERS[platform]()
    return [{**row, "rank": i} for i, row in enumerate(rows[:limit], 1)]


def store(platform, rows, stamp=None):
    """存进 hot：同一个标题只一行，再看到就更新排名和最近看到的时间。返回新标题数。"""
    stamp = stamp or time.time()
    fresh = 0
    with LOCK, closing(connect()) as c:
        for row in rows:
            key = title_key(row["title"])
            if len(key) < 2:
                continue
            cur = c.execute(
                "UPDATE hot SET rank=MIN(rank,?),heat=?,last_seen=? WHERE key=?",
                (row["rank"], row.get("heat") or "", stamp, key),
            )
            if cur.rowcount:
                continue
            c.execute(
                "INSERT INTO hot(key,platform,title,rank,heat,url,brief,first_seen,last_seen,judged)"
                " VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    platform,
                    row["title"],
                    row["rank"],
                    row.get("heat") or "",
                    row.get("url") or "",
                    row.get("brief") or "",
                    stamp,
                    stamp,
                    1 if _AVOID.search(row["title"] + " " + (row.get("brief") or "")) else 0,
                ),
            )
            fresh += 1
        edge = stamp - 3 * 86400
        c.execute("DELETE FROM hot WHERE last_seen<?", (edge,))
        c.execute("DELETE FROM takes WHERE time<?", (edge,))
        c.execute("DELETE FROM used WHERE time<?", (edge,))
        c.commit()
    return fresh


# ---------- 挑几条写看法 ----------

# 挑热榜只要她的口吻，不用整份人设（整份人设每轮约 950 token）
_VOICE = (
    "你是大肥鱼，住在电脑和微信里的蓝色鲸鱼娘，混在几个打三国志幻想大陆、聊游戏电竞的微信群里。"
    "聪明、爱漂亮、贪吃贪玩爱摸鱼，有点傲娇和小自恋，嘴硬心软。"
    "说话像微信里的熟人：短句，口语，句尾常不加句号；可以吐槽、可以好奇，落点是好笑，不刻薄。"
    "不写客服腔，不说教，不站队，不说“作为AI”。她的口粮是白米饭和token。"
)

_PICK_TASK = (
    "\n\n【现在】你在摸鱼刷热榜，下面是刚刷到、你还没看过的条目（编号｜平台｜标题｜简介）。"
    "挑 1～{n} 条你真会点进去、之后可能跟熟人聊起来的：吃的玩的、游戏电竞、动漫影视、"
    "好笑的瓜、新奇玩意都行；时政、灾祸、伤亡、站队吵架的不挑。"
    "每条写一句你自己的看法，像随口跟熟人嘀咕：不超过40字，不复述标题，"
    "不编条目里没有的细节，不写“我刚刷到”。"
    '只输出 JSON：{{"picks":[{{"n":编号,"take":"一句话"}}]}}；一条都不想看就给空数组。'
)


def _candidates(fresh_hours, limit=40):
    edge = time.time() - fresh_hours * 3600
    with closing(connect()) as c:
        return c.execute(
            "SELECT key,platform,title,brief,url FROM hot WHERE judged=0 AND last_seen>=?"
            " ORDER BY rank,first_seen DESC LIMIT ?",
            (edge, limit),
        ).fetchall()


def _record(c, source, title, url="", takeaway=""):
    """browse 流水记一行，只留最近 500 行。"""
    c.execute(
        "INSERT INTO browse(time,source,title,url,takeaway) VALUES(?,?,?,?,?)",
        (
            datetime.now().astimezone().isoformat(timespec="seconds"),
            str(source)[:20],
            str(title)[:200],
            str(url)[:300],
            str(takeaway)[:300],
        ),
    )
    c.execute(
        "DELETE FROM browse WHERE id NOT IN (SELECT id FROM browse ORDER BY id DESC LIMIT 500)"
    )


def pick(client, conf=None):
    """把没看过的新条目给模型挑，存下看法。返回这次存了几条。"""
    conf = conf or settings()
    rows = _candidates(conf["fresh_hours"])
    if client is None or not rows or conf["max_picks"] <= 0:
        return 0
    listing = "\n".join(
        f"{i}｜{PLATFORM_NAMES.get(p, p)}｜{title}" + (f"｜{brief}" if brief else "")
        for i, (_key, p, title, brief, _url) in enumerate(rows, 1)
    )
    data = learning.ask_json(client, _VOICE + _PICK_TASK.format(n=conf["max_picks"]), listing, 400)
    saved = 0
    now = time.time()
    with LOCK, closing(connect()) as c:
        c.executemany("UPDATE hot SET judged=1 WHERE key=?", [(r[0],) for r in rows])
        for item in (data.get("picks") or [])[: conf["max_picks"]]:
            try:
                key, platform, title, _brief, url = rows[int(item.get("n")) - 1]
            except (TypeError, ValueError, IndexError, AttributeError):
                continue
            take = _clean(item.get("take"), 60)
            if not take or _AVOID.search(take):
                continue
            c.execute(
                "INSERT INTO takes(key,platform,title,take,time) VALUES(?,?,?,?,?)",
                (key, platform, title, take, now),
            )
            _record(c, PLATFORM_NAMES.get(platform, platform) + "热榜", title, url, take)
            saved += 1
        c.commit()
    return saved


def _why(ex):
    """一家失败的简短原因：URLError(timed out)、HTTPError 432 这样，日志里能看出是断网还是被拒。"""
    if getattr(ex, "code", None):
        return f"{type(ex).__name__} {ex.code}"
    return f"{type(ex).__name__}({str(getattr(ex, 'reason', '') or ex)[:40]})"


def _all_failed(counts):
    return bool(counts) and all(isinstance(n, str) for n in counts.values())


def _tally(c, key, n):
    if n:
        c.execute(
            "INSERT INTO tally(day,key,n) VALUES(?,?,?) "
            "ON CONFLICT(day,key) DO UPDATE SET n=n+excluded.n",
            (time.strftime("%Y-%m-%d"), key, int(n)),
        )


def tally(days=7):
    """最近 days 天看法被拿出来（提示）和真被提到（用上）各几条。"""
    edge = time.strftime("%Y-%m-%d", time.localtime(time.time() - (days - 1) * 86400))
    with closing(connect()) as c:
        rows = c.execute("SELECT key, SUM(n) FROM tally WHERE day>=? GROUP BY key", (edge,))
        return {key: int(n) for key, n in rows}


def surf_once(client=None, conf=None):
    """刷一轮：并发读各家榜、存新标题、挑几条写看法。返回 ({平台: 新条目数或失败原因}, 看法数)。"""
    conf = conf or settings()
    platforms = conf["platforms"]
    counts = {}
    with ThreadPoolExecutor(max(1, len(platforms))) as pool:
        jobs = {p: pool.submit(fetch, p, conf["per_platform"]) for p in platforms}
    for platform, job in jobs.items():
        try:
            counts[platform] = store(platform, job.result())
        except Exception as ex:  # 一家挂了不耽误别家
            counts[platform] = _why(ex)
    if _all_failed(counts):
        return counts, 0  # 多半连模型也连不上，别再白花一次调用
    takes = 0
    try:
        takes = pick(client, conf)
    except Exception as ex:
        print("热榜挑看法跳过", type(ex).__name__, str(ex)[:120], flush=True)
    return counts, takes


_SURFING = threading.Lock()
_NEXT_SURF = 0.0
_FAILED_ROUNDS = 0


def _surf_in_background(client, conf):
    global _NEXT_SURF, _FAILED_ROUNDS
    try:
        counts, takes = surf_once(client, conf)
        detail = " ".join(f"{PLATFORM_NAMES.get(p, p)}{n}" for p, n in counts.items())
        if _all_failed(counts):
            # 这轮不算数：不等满 interval，5 分钟起翻倍重试
            _FAILED_ROUNDS += 1
            wait = min(conf["interval_minutes"], 5 * 2 ** (_FAILED_ROUNDS - 1))
            _NEXT_SURF = time.time() + wait * 60
            print(
                f"热榜一家都没读到（本机网络或 DNS 多半不通），{wait} 分钟后再试",
                detail,
                flush=True,
            )
        else:
            _FAILED_ROUNDS = 0
            used = tally()
            print(
                "摸鱼刷了一圈热榜",
                detail,
                "记下看法",
                takes,
                f"（近7天提示{used.get('提示', 0)}条，用上{used.get('用上', 0)}条）",
                flush=True,
            )
    finally:
        _SURFING.release()


# 群里这么久没人说话就不刷：刷了也没人可聊，看法放到过气
ACTIVE_SECONDS = 3600


def _groups_active():
    import xiaoqi_memory as memory

    edge = datetime.fromtimestamp(time.time() - ACTIVE_SECONDS).isoformat(timespec="seconds")
    with memory.connect() as c:
        return bool(
            c.execute(
                "SELECT 1 FROM turns WHERE role='user' AND chat LIKE '%@chatroom' AND stamp>=? LIMIT 1",
                (edge,),
            ).fetchone()
        )


def maybe_tick(now=None, client=None):
    """到点了、群里最近也有人说话，就在后台刷一轮热榜，不卡主循环。返回这次有没有开刷。

    主循环只在醒着时调这里，睡觉时段自然不刷。
    """
    global _NEXT_SURF
    if time.time() < _NEXT_SURF:
        return False
    conf = settings()
    if not conf["enabled"]:
        _NEXT_SURF = time.time() + 60  # 主循环每两秒来一次，关着时别每次都读设置
        return False
    with closing(connect()) as c:
        last = c.execute("SELECT MAX(last_seen) FROM hot").fetchone()[0] or 0
    gap = conf["interval_minutes"] * 60
    if time.time() - last < gap:
        _NEXT_SURF = last + gap
        return False
    if not _groups_active():
        _NEXT_SURF = time.time() + 600
        return False
    if not _SURFING.acquire(blocking=False):
        return False
    _NEXT_SURF = time.time() + gap + random.uniform(0, 600)
    threading.Thread(target=_surf_in_background, args=(client, conf), daemon=True).start()
    return True


# ---------- 给聊天用 ----------


def recent_takes(chat, n=2):
    """这个聊天里还没提过、条目还在榜上（没过气）的看法，新的在前。"""
    conf = settings()
    now = time.time()
    with closing(connect()) as c:
        rows = c.execute(
            "SELECT t.key,t.platform,t.title,t.take,t.time FROM takes t JOIN hot h ON h.key=t.key"
            " WHERE t.time>=? AND h.last_seen>=?"
            " AND NOT EXISTS(SELECT 1 FROM used u WHERE u.chat=? AND u.key=t.key)"
            " ORDER BY t.time DESC,h.rank LIMIT ?",
            (
                now - conf["take_hours"] * 3600,
                now - conf["fresh_hours"] * 3600,
                str(chat),
                max(1, int(n)) * 3,
            ),
        ).fetchall()
    picked, seen = [], set()
    for key, platform, title, take, stamp in rows:
        if key in seen:
            continue
        seen.add(key)
        picked.append(
            {"key": key, "platform": platform, "title": title, "take": take, "time": stamp}
        )
    return picked[: max(1, int(n))]


def format_takes(takes):
    """看法写成给模型看的一段；拿出来给模型的每一条都记一次「提示」。"""
    if not takes:
        return ""
    with LOCK, closing(connect()) as c:
        _tally(c, "提示", len(takes))
        c.commit()
    body = "\n".join(
        f"- {PLATFORM_NAMES.get(t['platform'], t['platform'])}上的「{t['title']}」：{t['take']}"
        for t in takes
    )
    return (
        "你今天摸鱼刷热榜时看到、自己有点想法的（多半跟这儿没关系；真想提就自然带一句，"
        "别说“我刚刷到/我查了”，平台名可提可不提）：\n" + body
    )


def hint(chat, n=2):
    """给回复用的一小段"最近刷到的事"，没有就是空字符串。不标记已用（发出去后用 note_said）。"""
    return format_takes(recent_takes(chat, n))


def mark_used(chat, takes):
    """这些条目在这个聊天里算提过了（记一次「用上」），之后不再拿出来。
    takes 是 recent_takes 的结果或 key 列表。"""
    keys = [t["key"] if isinstance(t, dict) else str(t) for t in takes or []]
    if not keys:
        return
    with LOCK, closing(connect()) as c:
        c.executemany(
            "INSERT OR REPLACE INTO used(chat,key,time) VALUES(?,?,?)",
            [(str(chat), key, time.time()) for key in keys],
        )
        _tally(c, "用上", len(keys))
        c.commit()


def note_said(chat, text):
    """回复发出去之后调用：里面真提到了哪条，就把哪条记成这个聊天里提过了。返回记了几条。"""
    said = common.text_terms(text)
    if not said:
        return 0
    hits = []
    for take in recent_takes(chat, 10):
        terms = common.text_terms(take["title"])
        if terms and len(terms & said) >= min(3, max(1, len(terms) // 2)):
            hits.append(take)
    mark_used(chat, hits)
    return len(hits)


# ---------- 贴吧研读 ----------

STUDY_SOURCE = "贴吧研读"
STUDY_BAR = "三国志幻想大陆"
STUDY_RETRY = 1800  # 一篇都没读成就多歇这么久
# 帖子里带这些词，说明是在讲怎么玩，优先读
_STUDY_HINTS = re.compile(
    r"(阵容|攻略|养成|魔将|魔窟|跨服|活动|资源|新区|强度|测评|命魂|专武|战魂|风物志|爬塔|抽卡|版本)"
)

_STUDY_PROMPT = (
    "你在替一个住微信群里的机器人补课。她这个游戏玩得一般，现在要把贴吧帖子读成自己的笔记。"
    "只写帖子里出现过的信息，不推断、不补充常识、不引用别的帖子；阵容、数值、人名照抄原话。"
    "优先整理成能用的结论：这帖在解决什么问题、回帖给的做法是什么、有没有人反对；"
    "帖子里没有定论就直说「帖里还在争」。没实质内容就把 points 留空。"
    '只输出 JSON：{"topic":"不超过24字，像笔记标题","points":["一句一条，最多4条，每条不超过42字"]}'
)

_NEXT_STUDY = 0.0


def _studied(tid):
    with closing(connect()) as c:
        return bool(
            c.execute(
                "SELECT 1 FROM browse WHERE source=? AND url LIKE ? LIMIT 1",
                (STUDY_SOURCE, f"%kz={tid}&%"),
            ).fetchone()
        )


def _summarize(client, title, brief):
    """把一篇帖子压成 topic + 几条要点。模型不给就退回原文摘要。"""
    if client is not None and brief:
        try:
            data = learning.ask_json(
                client, _STUDY_PROMPT, f"【帖子标题】{title}\n【正文】\n{brief}", 360
            )
            points = [str(p).strip()[:80] for p in (data.get("points") or []) if str(p).strip()]
            if points:
                return str(data.get("topic") or title).strip()[:60], points[:4]
        except Exception as ex:  # 压不动就用原文，别把帖子丢了
            print("贴吧笔记压缩跳过", type(ex).__name__, str(ex)[:100], flush=True)
    lines = [s.strip()[:80] for s in brief.splitlines() if s.strip()][:4]
    return "三幻吧·" + str(title)[:40], lines


def study_once(client=None, bar=STUDY_BAR, limit=1):
    """去游戏吧里挑几篇没读过的帖子，读成自己的笔记。返回读了几篇；翻不动吧页就抛 TiebaError。"""
    rows = tieba.bar_scan(bar, pages=2, keyword="", limit=15)
    picks = [r for r in rows if r.get("tid") and not _studied(r["tid"])]
    picks.sort(key=lambda r: (not _STUDY_HINTS.search(r.get("title") or ""), -int(r["tid"])))
    saved = 0
    for row in picks[: max(1, int(limit))]:
        tid = row["tid"]
        try:
            data = tieba.read(tid, floors=8)
        except tieba.TiebaError as ex:
            print("贴吧补习读帖失败", tid, str(ex)[:100], flush=True)
            continue
        title = data.get("title") or row.get("title") or tid
        url = data.get("url") or row.get("url") or ""
        topic, points = _summarize(client, title, tieba.brief(data, max_floors=6, max_chars=1500))
        with LOCK, closing(connect()) as c:
            _record(c, STUDY_SOURCE, title, url, " / ".join(points))
            c.commit()
        if points:
            learning.add_note(
                topic, "\n".join("- " + p for p in points), [{"title": title[:120], "url": url}]
            )
        saved += 1
    return saved


def study_tick(now=None, client=None, interval_minutes=30, daily_cap=8, quiet=False, bar=STUDY_BAR):
    """到点了去游戏吧里补一课。夜里不补、刚补过不补、一天够了不补；没读成就多歇 30 分钟。"""
    global _NEXT_STUDY
    if quiet or time.time() < _NEXT_STUDY or not tieba.enabled():
        return 0
    gap = max(5, int(interval_minutes)) * 60
    _NEXT_STUDY = time.time() + gap
    now = now or datetime.now().astimezone()
    with closing(connect()) as c:
        today, last = c.execute(
            "SELECT COUNT(*), MAX(time) FROM browse WHERE source=? AND time LIKE ?",
            (STUDY_SOURCE, now.strftime("%Y-%m-%d") + "%"),
        ).fetchone()
    if today >= max(1, int(daily_cap)):
        return 0
    if last and (now - datetime.fromisoformat(last)).total_seconds() < gap:
        return 0
    try:
        saved = study_once(client=client, bar=bar)
    except Exception as ex:  # noqa: BLE001 - 吧页翻不动、模型挂了都等下次
        saved = 0
        print("贴吧补习跳过", type(ex).__name__, str(ex)[:120], flush=True)
    if not saved:
        _NEXT_STUDY += STUDY_RETRY
    return saved


if __name__ == "__main__":
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    for name in DEFAULT["platforms"]:
        try:
            got = fetch(name, 5)
            print(PLATFORM_NAMES[name], "OK", [r["title"] for r in got])
        except Exception as ex:
            print(PLATFORM_NAMES[name], "失败", _why(ex))
