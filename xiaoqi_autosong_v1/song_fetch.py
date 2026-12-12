# -*- coding: utf-8 -*-
"""点歌即取：先认出原唱，再找原唱的音源，解码成 48 kHz 双声道 16 位 PCM，无损存成 FLAC 入库。

1. 定原唱：点歌人说了歌手就是他；没说就拿歌名去网易云/QQ音乐/酷狗搜，歌名对得上的
   结果（会员曲也算，翻唱/DJ/伴奏/Live/remix 不算）按演唱者计票，票数 ≥3 且是第二名的 1.5 倍以上才算数。
2. 曲库里已有原唱的就直接用；没有就按顺序找原唱的音源：
   各平台标成免费的原唱曲目（配了网易云 MUSIC_U 时网易云会员曲也能放，320k 优先）
   → B站「歌名 原唱」视频（标题里得有原唱名字，AI/8D/现场/剪辑等一概不要）。
3. 原唱的都拿不到，才用别人唱的版本（点名了歌手的不用），结果里写明 cover_of，聊天里照实说是翻唱。
   票数不够定不出原唱时按老办法：各家候选合在一起挑最像原版的。

酷我没接：它几乎每首都标会员，播放接口却照样给会员曲地址，用了就是绕付费。

用法（在 speech 的 venv 里跑，因为要用 PyAV 解码 mp3/m4a/flac）：
    python -m xiaoqi_autosong_v1.song_fetch --title 茉莉花 [--artist ""] [--dry-run]
--dry-run 只搜、下载、解码，不读不写曲库。
输出最后一行 JSON：{"ok": true, "id": ..., "title": ..., "artist": ..., "source": ...,
    "kbps": ..., "original": ..., "votes": [...], "cover_of": ..., "cached": ...}
失败：{"ok": false, "error": "...", "reason": "..."}
"""

import argparse
import html
import io
import json
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from pathlib import Path

from .song_engine import COVER, TRAD, add, fold, interpretations, rows

HERE = Path(__file__).resolve().parent
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0 Safari/537.36"
)
# 计票和找原唱用这三家；同样好的版本按这个顺序挑
PLATFORMS = ("netease", "qq", "kugou")
# B站 是网友上传的视频，只在平台没有能唱的版本时用
SOURCES = (*PLATFORMS, "bilibili")
# 定原唱：票数至少这么多，且至少是第二名的这么多倍
MIN_VOTES = 3
VOTE_LEAD = 1.5
PAGE = 20  # 每家搜索取前这么多条（计票要够样本）
REFERER = {
    "netease": "https://music.163.com/",
    "qq": "https://y.qq.com/",
    "kugou": "https://m.kugou.com/",
    "bilibili": "https://www.bilibili.com/",
}
MIN_BYTES = 20000
MAX_BYTES = 40_000_000
TIMEOUT = 30
VIP = "这首在平台上要会员，拿不到音源"


class FetchError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """带登录 cookie 的请求不跟跳转：urllib 跟跳转会把 Cookie 头原样带去新地址。"""

    def redirect_request(self, *args, **kwargs):
        return None


_COOKIE_OPENER = urllib.request.build_opener(_NoRedirect)


def _get(url, referer="", size=MAX_BYTES, data=None, headers=None):
    head = {"User-Agent": UA, **({"Referer": referer} if referer else {}), **(headers or {})}
    req = urllib.request.Request(url, data=data, headers=head)
    opener = _COOKIE_OPENER if "Cookie" in head else urllib.request.build_opener()
    with opener.open(req, timeout=TIMEOUT) as r:
        return r.read(size)


def _json(url, source, **kwargs):
    return json.loads(_get(url, REFERER[source], **kwargs).decode("utf-8", "replace"))


# —— 网易云会员登录（可选）——
# 老大在 private/secrets.json 里填 NETEASE_MUSIC_U（浏览器里 music.163.com 的 MUSIC_U cookie），
# 会员曲就能取到。这个值只发给 music.163.com 的接口，不打印、不进日志；音频 CDN 下载不带它。
SECRETS = HERE.parent / "private" / "secrets.json"
EXPIRED = "网易云登录凭证可能过期，请重新复制 MUSIC_U"
_WARNINGS = []  # 要让机器人日志里看到的提醒，随结果 JSON 一起交出去
_LOGIN = None  # None：本次还没查过；""：没配或不能用；否则是查过还登录着的 MUSIC_U


def _warn(text):
    if text not in _WARNINGS:
        _WARNINGS.append(text)


def _netease_headers(cookie):
    return {"Cookie": "os=pc; MUSIC_U=" + cookie} if cookie else {}


def netease_login():
    """配了 MUSIC_U 且确实还登录着就返回它；过期了提醒一句，按没配处理。没配就是空串，一切照旧。"""
    global _LOGIN
    if _LOGIN is not None:
        return _LOGIN
    try:
        cookie = str(
            json.loads(SECRETS.read_text(encoding="utf-8-sig")).get("NETEASE_MUSIC_U") or ""
        ).strip()
    except (OSError, ValueError, AttributeError):
        cookie = ""
    if cookie and (";" in cookie or not re.fullmatch(r"[!-~]+", cookie)):
        _warn(EXPIRED)  # 复制时带进了空格、分号或别的字段，不拿去拼请求头
        cookie = ""
    if cookie:
        try:
            me = _json(
                "https://music.163.com/api/nuser/account/get",
                "netease",
                headers=_netease_headers(cookie),
            )
        except Exception:  # noqa: BLE001  网络不通：这次不用登录态，也不误报过期
            cookie = ""
        else:
            if not me.get("profile"):
                _warn(EXPIRED)
                cookie = ""
    _LOGIN = cookie
    return cookie


def _plain(s):
    return re.sub(r"[^\w一-鿿぀-ヿ]+", "", str(s or "").translate(TRAD)).lower()


def _base(s):
    """去掉括号里的版本说明：「晴天(深情版)」→「晴天」。"""
    return _plain(re.sub(r"[\(（\[【][^\)）\]】]*[\)）\]】]?", "", str(s or "")))


def _text(s):
    return html.unescape(re.sub(r"<[^>]+>", "", str(s or ""))).replace("\xa0", " ").strip()


# 这些版本没有人声，或根本不是这首歌本身（鼓谱、教学、reaction），直接不要
NO_VOCAL = re.compile(
    r"伴奏|纯音乐|instrumental|karaoke|ktv|off\s*vocal|钢琴|piano|beat|铃声|鼓谱|教学|教程|翻弹|reaction|解说",
    re.I,
)
ALTERED = re.compile(
    r"\d(?:\.\d+)?\s*x|倍速|加速|降调|升调|慢速|dj|remix|bootleg|mashup|片段|抖音", re.I
)
# 原唱那一步不要的：别人唱的、现场、改编过的（「晴天(深情版)」这类只往后放，见 COVER）
NOT_ORIGINAL = re.compile(
    r"翻唱|翻自|(?<![a-z])(?:cover|dj|live)(?![a-z])|remix|现场|演唱会|伴奏|深情|改编"
    r"|女声版|男声版|女生版|男生版",
    re.I,
)
# B站 视频标题里有这些的一律不要：AI 换声、8D/环绕/混响处理、剪辑/预告/解说、现场、伴奏、翻唱、DJ、片段
BILI_BAD = re.compile(
    r"(?<![a-z])ai(?![a-z])|(?<![\da-z])8d(?![a-z])|环绕|混响|剪辑|预告|解说|现场|(?<![a-z])live(?![a-z])"
    r"|演唱会|伴奏|翻唱|翻自|(?<![a-z])(?:cover|dj|cut)(?![a-z])|remix|片段|串烧",
    re.I,
)
MIN_SECONDS = 60
MAX_SECONDS = 600  # 再长就是合集、整场演唱会


def _song(source, sid, name, artists, seconds, free, **extra):
    name = _text(name)
    # 括号、书名号里常是另一种写法：恋愛サーキュレーション (恋爱循环)、周柏豪《小白》
    alts = re.findall(r"[\(（《]([^\)）》]+)[\)）》]", name)
    artists = [a for a in artists if a]
    return {
        "source": source,
        "id": sid,
        "name": name,
        "titles": [name, *alts, *extra.pop("titles", ())],
        "artist": " / ".join(artists),
        "artist_names": artists,  # 含别名，认歌手用
        # 计票用：每位演唱者一个名字，不含别名（网易云「周杰伦」和别名「Jay Chou」只算一票）
        "singers": [a for a in extra.pop("singers", artists) if a],
        "duration_ms": int(seconds or 0) * 1000,
        "free": bool(free),
        **extra,
    }


def search_netease(kw):
    login = netease_login()
    data = _json(
        f"https://music.163.com/api/search/get?s={urllib.parse.quote(kw)}&type=1&limit={PAGE}",
        "netease",
        headers=_netease_headers(login),
    )
    out = []
    for s in (data.get("result") or {}).get("songs") or []:
        artists = s.get("artists") or []
        out.append(
            _song(
                "netease",
                s.get("id"),
                s.get("name") or "",
                [n for a in artists for n in (a.get("name"), *(a.get("alias") or []))],
                (s.get("duration") or 0) // 1000,
                # 0/8 免费，1 会员（登录了会员就能放），4 付费专辑（会员也要单买）
                s.get("fee") in ((0, 8, 1) if login else (0, 8)),
                # 日文原名的歌，中文译名在 transNames（恋愛サーキュレーション → 恋爱循环）
                titles=s.get("transNames") or (),
                singers=[a.get("name") for a in artists],
            )
        )
    return out


def search_qq(kw):
    body = {
        "comm": {"ct": "19", "cv": "1859", "uin": "0"},
        "req": {
            "module": "music.search.SearchCgiService",
            "method": "DoSearchForQQMusicDesktop",
            "param": {"query": kw, "search_type": 0, "num_per_page": PAGE, "page_num": 1, "grp": 1},
        },
    }
    data = _json(
        "https://u.y.qq.com/cgi-bin/musicu.fcg",
        "qq",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    out = []
    for s in (((data.get("req") or {}).get("data") or {}).get("body") or {}).get("song", {}).get(
        "list"
    ) or []:
        out.append(
            _song(
                "qq",
                s.get("mid"),
                s.get("title") or s.get("name") or "",  # title 带版本：小白 (Live)
                [a.get("name") for a in s.get("singer") or []],
                s.get("interval"),
                (s.get("pay") or {}).get("pay_play") == 0,
                titles=[s.get("name") or ""],
                media=(s.get("file") or {}).get("media_mid") or s.get("mid"),
            )
        )
    return out


def search_kugou(kw):
    data = _json(
        "http://mobilecdn.kugou.com/api/v3/search/song?format=json&showtype=1&page=1&pagesize="
        + str(PAGE)
        + "&keyword="
        + urllib.parse.quote(kw),
        "kugou",
    )
    return [
        _song(
            "kugou",
            s.get("hash"),
            s.get("songname") or "",
            re.split(r"[、/]", _text(s.get("singername"))),
            s.get("duration"),
            s.get("privilege") in (0, 8),  # 10 是会员曲
        )
        for s in (data.get("data") or {}).get("info") or []
    ]


def _bili(url, **kwargs):
    """B站接口偶尔无故回 412，隔一下再试两次。"""
    for attempt in range(3):
        try:
            return _json(url, "bilibili", **kwargs)
        except urllib.error.HTTPError as exc:
            if exc.code != 412 or attempt == 2:
                raise
            time.sleep(1.5)


def _seconds(text):
    parts = [int(p) for p in re.findall(r"\d+", str(text or ""))]
    return sum(p * 60**i for i, p in enumerate(reversed(parts)))


def search_bilibili(kw):
    # 不带 cookie 时两条搜索接口都会时不时被风控（412，或只回一个 v_voucher 没有结果），轮着试
    results = None
    for path in ("search/type", "wbi/search/type"):
        try:
            data = _bili(
                f"https://api.bilibili.com/x/web-interface/{path}?search_type=video&page=1&keyword="
                + urllib.parse.quote(kw)
            )
        except urllib.error.HTTPError:
            continue
        results = (data.get("data") or {}).get("result")
        if results is not None:
            break
    if results is None:
        raise FetchError("B站搜索被风控拦了")
    out = []
    for v in results:
        title = _text(v.get("title"))
        # 视频标题里各段都可能是歌名：周柏豪-小白(蓝光) / 小白 —— 周柏豪 官方MV
        pieces = [p for p in re.split(r"[\s\-—–|｜_/【】\[\]「」]+", title) if p]
        # 上传的是网友，不是歌手：歌手名得出现在标题里才算这位歌手的
        song = _song(
            "bilibili",
            v.get("bvid"),
            title,
            [title],
            _seconds(v.get("duration")),
            True,
            titles=pieces,
            singers=(),
        )
        song["artist"] = ""
        out.append(song)
    return out


SEARCHERS = {
    "netease": search_netease,
    "qq": search_qq,
    "kugou": search_kugou,
    "bilibili": search_bilibili,
}


BILI_BLOCKED = "取音源：B站搜索失败（多半是风控/412），这次不用 B站 音源"


def search(title, artist="", sources=SOURCES):
    """各家一起搜；哪家挂了就跳过那家。B站 挂了要进机器人日志（常是风控）。"""
    kw = (str(title) + " " + str(artist)).strip()
    out = []
    for source in sources:
        try:
            out += SEARCHERS[source](kw)
        except Exception as exc:  # noqa: BLE001
            if source == "bilibili":
                _warn(BILI_BLOCKED)
            print(
                "取音源：",
                source,
                "搜索失败",
                type(exc).__name__,
                str(exc)[:120],
                file=sys.stderr,
                flush=True,
            )
    return out


def title_score(want, titles):
    """歌名相关度：3 完全一致，2 去掉版本括号后一致，1 互相包含且长度相近，0 不相关。"""
    want = _plain(want)
    if not want:
        return 0
    best = 0
    for raw in titles:
        t, base = _plain(raw), _base(raw)
        if not t:
            continue
        if t == want:
            return 3
        if base and base == want:
            best = max(best, 2)
        elif min(len(t), len(want)) >= 2 and (want in t or t in want):
            if min(len(t), len(want)) / max(len(t), len(want)) >= 0.6:
                best = max(best, 1)
    return best


def artist_hit(want, song):
    """只看演唱者（含别名）；「晴天 (原唱 周杰伦)」是别人翻唱，不算周杰伦的。"""
    want = _plain(want)
    names = [_plain(n) for n in song["artist_names"]]
    if song.get("source") == "bilibili":
        return bool(want) and any(want in n for n in names)  # 名字只在视频标题里
    return bool(want) and any(n and (want in n or n in want) for n in names)


def _relevant(s, title, artist):
    """歌名对得上、有人声、长度像一首歌、点了歌手就是这位唱的：返回歌名相关度，否则 0。"""
    t = title_score(title, s["titles"])
    if t == 0 or NO_VOCAL.search(s["name"]):
        return 0
    if s["duration_ms"] and not MIN_SECONDS * 1000 <= s["duration_ms"] <= MAX_SECONDS * 1000:
        return 0
    if _plain(artist) and not artist_hit(artist, s):
        return 0
    return t


def _bad_bili(s):
    return s["source"] == "bilibili" and bool(BILI_BAD.search(s["name"]))


# 翻唱曲名里注明的原唱：「晴天 (原唱 周杰伦)」「晴天 (钢琴版) [原唱: 周杰伦]」
_CREDIT = re.compile(r"原唱\s*[:：]?\s*([^\(（\)）\[\]【】/、,，]{2,})")


def vote(songs, title):
    """歌名对得上的平台结果（会员曲也算）按演唱者计票，返回 [(歌手, 票数)]，多的在前。

    每首普通版本 1 票；每家搜索里排最前的那首普通版本（平台按热度排，多半是原唱）再加 1 票；
    翻唱曲名里注明「原唱 X」给 X 1 票。翻唱/DJ/伴奏/Live/remix、变速、纯音乐、
    长度不像一首歌的本身不计票；B站 上传者不是歌手，也不算。繁简写法（花澤香菜/花泽香菜）算同一位。
    """
    counts, names, seen, ranked_first = {}, {}, set(), set()

    def credit(name, n):
        key = _plain(name)
        if key:
            counts[key] = counts.get(key, 0) + n
            names.setdefault(key, name.strip())

    for s in songs:
        if s["source"] == "bilibili" or (s["source"], s["id"]) in seen:
            continue
        if title_score(title, s["titles"]) < 2:
            continue
        seen.add((s["source"], s["id"]))
        for who in _CREDIT.findall(s["name"]):
            if not who.startswith("版"):
                credit(who, 1)
        if COVER.search(s["name"]) or ALTERED.search(s["name"]) or NO_VOCAL.search(s["name"]):
            continue
        if s["duration_ms"] and not MIN_SECONDS * 1000 <= s["duration_ms"] <= MAX_SECONDS * 1000:
            continue
        first = s["source"] not in ranked_first
        ranked_first.add(s["source"])
        for who in {_plain(n): n for n in s["singers"] if _plain(n)}.values():
            credit(who, 2 if first else 1)
    return sorted(((names[k], n) for k, n in counts.items()), key=lambda x: -x[1])


def winner(votes):
    """票数够多、又明显领先第二名的就是原唱；否则 ""（定不出来）。"""
    if not votes or votes[0][1] < MIN_VOTES:
        return ""
    if len(votes) > 1 and votes[0][1] < VOTE_LEAD * votes[1][1]:
        return ""
    return votes[0][0]


def _voted(who, votes):
    """「晴天 周杰伦」最后那段是不是这首歌的演唱者之一。"""
    who = _plain(who)
    return bool(who) and any(
        who == _plain(n) or (len(who) >= 2 and who in _plain(n)) for n, _ in votes
    )


def decide(title, artist=""):
    """定歌名和原唱：{title, artist(点名的), original, votes, found(平台搜索结果)}。

    点名了歌手就是他；没点名先按整句歌名计票，定不出来再看「晴天 周杰伦」「周杰伦的晴天」
    这种拆法：拆出来的歌手确实在这首歌的票里，就当点名了这位歌手。都不行 original 为空。
    """
    if _plain(artist):
        return dict(
            title=title,
            artist=artist,
            original=artist,
            votes=[],
            found=search(title, artist, PLATFORMS),
        )
    found = search(title, "", PLATFORMS)
    votes = vote(found, title)
    plan = dict(title=title, artist="", original=winner(votes), votes=votes, found=found)
    if plan["original"]:
        return plan
    for name, who in interpretations(title)[1:]:
        if not _plain(name) or not _plain(who):
            continue
        split_found = search(name, "", PLATFORMS)
        split_votes = vote(split_found, name)
        if _voted(who, split_votes):
            return dict(title=name, artist=who, original=who, votes=split_votes, found=split_found)
    return plan


def usual_seconds(songs, title, artist=""):
    """这首歌平常多长：平台上歌名对得上、不是翻唱/改编/变速的版本（会员曲也算）时长的中位数；
    不到 3 首就不估（返回 0）。"""
    lengths = sorted(
        s["duration_ms"] / 1000
        for s in songs
        if s["source"] != "bilibili"
        and s["duration_ms"]
        and _relevant(s, title, artist)
        and not COVER.search(s["name"])
        and not ALTERED.search(s["name"])
    )
    return lengths[len(lengths) // 2] if len(lengths) >= 3 else 0


def odd_length(s, usual):
    """比平常长短差出 30 秒以上且超过两成：多半是混音、加长版或剪辑（歌名可能一字不差）。"""
    if not usual or not s["duration_ms"]:
        return False
    return abs(s["duration_ms"] / 1000 - usual) > max(30, 0.2 * usual)


def rank_original(songs, title, artist, usual=None):
    """原唱这一步的候选：这位歌手唱的、现在能放的，翻唱/现场/DJ/伴奏和不合格的 B站 视频都不要。

    长度和平常差得远的（混音常顶着一模一样的歌名）排最后；同样好的按：平台在 B站 前；
    配了网易云会员时网易云最前（320k），否则按 SOURCES 顺序。usual 不给就按 songs 自己估。
    """
    login = bool(_LOGIN)
    usual = usual_seconds(songs, title, artist) if usual is None else usual
    scored = []
    for s in songs:
        t = _relevant(s, title, artist)
        if not t or not s["free"] or _bad_bili(s):
            continue
        if NOT_ORIGINAL.search(s["name"]) or ALTERED.search(s["name"]):
            continue
        pref = 0 if login and s["source"] == "netease" else 1 + SOURCES.index(s["source"])
        key = (
            not odd_length(s, usual),
            s["source"] != "bilibili",
            not COVER.search(s["name"]),  # 「(粤语版)」「原唱」这类往后放
            t,
            s["duration_ms"] >= 120000 or not s["duration_ms"],
            -pref,
        )
        scored.append((key, s))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [s for _, s in scored]


def rank(songs, title, artist=""):
    """各家候选合在一起排，只留平台标成免费的；一个都没过就是没找到。

    点名了歌手就只要这位歌手唱的。原版优先：DJ/变速、翻唱/Live 往后放；
    同样好的，平台曲目排在 B站 视频前面，再按 SOURCES 的顺序。B站 不合格的视频直接不要。
    长度和平常差得远的（见 odd_length）也往后放。
    """
    usual = usual_seconds(songs, title, artist)
    scored = []
    for s in songs:
        t = _relevant(s, title, artist)
        if not t or not s["free"] or _bad_bili(s):
            continue
        key = (
            not ALTERED.search(s["name"]),
            not COVER.search(s["name"]),
            not odd_length(s, usual),
            s["duration_ms"] >= 120000 or not s["duration_ms"],  # 一两分钟的多半是剪过的
            s["source"] != "bilibili",
            t,
            -SOURCES.index(s["source"]),
        )
        scored.append((key, s))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [s for _, s in scored]


def _qq_url(song):
    for prefix, ext in (("M500", "mp3"), ("C400", "m4a")):
        req = {
            "comm": {"uin": "0", "format": "json", "ct": 24, "cv": 0},
            "req_0": {
                "module": "vkey.GetVkeyServer",
                "method": "CgiGetVkey",
                "param": {
                    "filename": [f"{prefix}{song['media']}.{ext}"],
                    "guid": "10000",
                    "songmid": [song["id"]],
                    "songtype": [0],
                    "uin": "0",
                    "loginflag": 1,
                    "platform": "20",
                },
            },
        }
        data = _json(
            "https://u.y.qq.com/cgi-bin/musicu.fcg?data=" + urllib.parse.quote(json.dumps(req)),
            "qq",
        )
        info = (data.get("req_0") or {}).get("data") or {}
        purl = ((info.get("midurlinfo") or [{}])[0]).get("purl")
        if purl and info.get("sip"):
            return info["sip"][0] + purl
    raise FetchError(VIP)  # 不登录时 QQ 音乐只给免费曲的地址


def _kugou_url(song):
    data = _json(
        "https://m.kugou.com/app/i/getSongInfo.php?cmd=playInfo&hash=" + str(song["id"]), "kugou"
    )
    if not data.get("url"):
        raise FetchError(VIP)
    return data["url"]


def _bili_url(song):
    pages = _bili("https://api.bilibili.com/x/player/pagelist?bvid=" + str(song["id"]))
    cid = ((pages.get("data") or [{}])[0]).get("cid")
    play = _bili(f"https://api.bilibili.com/x/player/playurl?bvid={song['id']}&cid={cid}&fnval=16")
    audios = (((play.get("data") or {}).get("dash")) or {}).get("audio") or []
    if not audios:
        raise FetchError("B站这条视频拿不到音轨")
    return max(audios, key=lambda a: a.get("bandwidth") or 0)["baseUrl"]


def _netease_url(song):
    login = netease_login()
    if not login:
        return f"https://music.163.com/song/media/outer/url?id={song['id']}.mp3"
    # 登录了：问播放接口要地址（带 cookie 只到 music.163.com），再去 CDN 下（不带 cookie）
    data = _json(
        "https://music.163.com/api/song/enhance/player/url?br=320000&ids="
        + urllib.parse.quote(json.dumps([song["id"]])),
        "netease",
        headers=_netease_headers(login),
    )
    info = (data.get("data") or [{}])[0]
    if not info.get("url") or info.get("freeTrialInfo"):
        # 登录了还只给空地址或试听段：会员或凭证不灵了，这首交给别家
        _warn(EXPIRED)
        raise FetchError(VIP)
    if info.get("br"):
        song["kbps"] = int(info["br"]) // 1000  # 平台给的码率，比按文件大小估的准
    return info["url"]


STREAM = {
    "netease": _netease_url,
    "qq": _qq_url,
    "kugou": _kugou_url,
    "bilibili": _bili_url,
}


LYRIC_SLACK = 2.0  # 和音源时长差不到这么多秒，才当成同一版录音（歌词时间轴对得上）


def lyric_for(got, title, artists, seconds):
    """取到的音源对应的 LRC 歌词（网易云接口，免登录），选副歌用；拿不到返回空串，不影响取音源。

    音源就是网易云的直接取它的；别家的在网易云按歌名找同一歌手、时长差不到 LYRIC_SLACK 秒的那版。
    """
    try:
        if got["source"] == "netease":
            ids = [got["id"]]
        else:
            ids = [
                s["id"]
                for s in search_netease(title + " " + (artists[0] if artists else ""))
                if title_score(title, s["titles"]) >= 2
                and (not artists or any(artist_hit(a, s) for a in artists))
                and abs(s["duration_ms"] / 1000 - seconds) <= LYRIC_SLACK
            ]
        for sid in ids[:2]:
            data = _json(f"https://music.163.com/api/song/lyric?id={sid}&lv=1", "netease")
            text = str((data.get("lrc") or {}).get("lyric") or "")
            if re.search(r"\[\d+:\d+", text):
                return text
    except Exception:  # noqa: BLE001  歌词只是锦上添花
        pass
    return ""


def is_audio(data):
    """mp3（ID3 或帧同步）、m4a/B站 m4s（ftyp）、flac、ogg。会员曲外链常跳到一张网页，大小够也不是音频。"""
    return (
        data[:3] == b"ID3"
        or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0)
        or data[4:8] == b"ftyp"
        or data[:4] in (b"fLaC", b"OggS")
    )


def download(song):
    audio = _get(STREAM[song["source"]](song), REFERER[song["source"]])
    if len(audio) < MIN_BYTES or not is_audio(audio):
        if song["source"] == "netease" and netease_login():
            _warn(EXPIRED)  # 登录了拿到的还是网页
        raise FetchError(VIP)
    return audio


def to_wav(data, dest):
    """任何格式解成 48 kHz 双声道 16 位 PCM WAV（分离模型吃双声道，单声道源两边复制）。"""
    import av

    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    resampler = av.AudioResampler(format="s16", layout="stereo", rate=48000)
    with av.open(io.BytesIO(data)) as box, wave.open(str(dest), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(48000)
        for frame in [*box.decode(audio=0), None]:  # None：把重采样器里剩下的也倒出来
            for chunk in resampler.resample(frame):
                out.writeframes(chunk.to_ndarray().tobytes())
    return str(dest)


def duration_of(path):
    with wave.open(str(path), "rb") as w:
        return w.getnframes() / w.getframerate()


# —— 曲库匹配（点歌钩子也用这个）——


def _same_artist(want, have):
    want, have = fold(want), fold(have)
    # 曲库里合唱写成「郑润泽 / 罗言」，点其中一位也算；繁体「花澤香菜」也认
    return bool(want and have and (want in have or have in want))


def match_catalog(all_songs, title, artist=""):
    """在曲库里找这首歌（歌名去掉版本括号后一致就算）。

    给了歌手就只认这位歌手的，别的歌手唱的不算；
    没给歌手：歌名一字不差的优先，再是原版优先，深情版/DJ/翻唱往后放。
    """

    def base_title(s):
        return fold(re.sub(r"[\(（\[【][^\)）\]】]*[\)）\]】]", "", s))

    for t, a in interpretations(title, artist):
        want = fold(t)
        if not want:
            continue
        found = [r for r in all_songs if want in (fold(r["title"]), base_title(r["title"]))]
        if a:
            found = [r for r in found if _same_artist(a, r.get("artist"))]
        if found:
            return sorted(
                found, key=lambda r: (fold(r["title"]) != want, bool(COVER.search(r["title"])))
            )
    return []


# —— 取音源 ——

ALL_VIP = "这首在各家平台上都要会员，拿不到免费音源"


def _cached(row):
    return {
        "id": row["id"],
        "title": row["title"],
        "artist": row.get("artist") or "",
        "source": "library",
        "source_name": row["title"],
        "cached": True,
    }


def _take(candidates, title, bili_artist, dry_run, why, tried, limit=6):
    """按顺序下载、解码、入库第一首能用的，返回结果；都不行返回 None，原因留在 why["last"]。"""
    fresh = [g for g in candidates if (g["source"], g["id"]) not in tried]
    for got in fresh[:limit]:
        tried.add((got["source"], got["id"]))
        try:
            audio = download(got)
        except FetchError as exc:
            why["last"] = str(exc)
            continue
        except OSError as exc:
            if got["source"] == "bilibili" and getattr(exc, "code", None) == 412:
                _warn(BILI_BLOCKED)
            why["last"] = "音源下载失败"
            continue
        # 解码到临时 WAV（量时长），入库时 add 按内容摘要存成 vocals/<sha256>.flac
        with tempfile.TemporaryDirectory(prefix="xiaoqi_song_") as temp:
            wav_path = Path(temp) / "source.wav"
            try:
                to_wav(audio, wav_path)
            except Exception:  # noqa: BLE001  PyAV 解不开的坏文件
                why["last"] = "下载到的音源解不开"
                continue
            seconds = duration_of(wav_path)
            if seconds < MIN_SECONDS:  # 外链偶尔只给试听片段
                why["last"] = "只拿到了试听片段"
                continue
            # B站视频标题不能当歌名：按点的歌名入库，歌手记认出来的那位（不知道就空着）
            name, who = (
                (title, bili_artist)
                if got["source"] == "bilibili"
                else (got["name"], got["artist"])
            )
            if dry_run:
                sid = None
            else:
                # B站 的「歌手」是上传者，不能拿来认歌词；用认出来的那位
                bili = got["source"] == "bilibili"
                singers = ([who] if who else []) if bili else (got.get("singers") or [])
                lyric = lyric_for(got, name, singers, seconds)
                sid = add(wav_path, name, who, lyric=lyric)
        return {
            "id": sid,
            "title": name,
            "artist": who,
            "duration": round(seconds, 1),
            "source": got["source"],
            "source_id": got["id"],
            "source_name": got["name"],
            "kbps": got.get("kbps") or round(len(audio) * 8 / seconds / 1000),
            "cached": False,
        }
    return None


def _fetch_original(plan, library, dry_run):
    """原唱的：曲库 → 平台搜索结果 →（没点名时）「歌名 原唱」再搜一次 → B站；
    都没有且没点名歌手，才用别人唱的版本（cover_of 写明原唱是谁）。"""
    title, who = plan["title"], plan["original"]
    hit = match_catalog(library, title, who)
    if hit:
        return _cached(hit[0])
    why = {"last": "网上没找到" + who + "唱的这首"}
    tried = set()
    usual = usual_seconds(plan["found"], title, who)  # B站 那一步没有平台时长可比，用这个
    stages = [
        lambda: plan["found"],
        # 只按歌名搜到的多是翻唱，原唱的免费版本可能没排进前十
        (lambda: search(title, who, PLATFORMS)) if not plan["artist"] else (lambda: []),
        lambda: search(title, who, ("bilibili",)),
    ]
    for stage in stages:
        songs = stage()
        ranked = rank_original(songs, title, who, usual or None)
        if not ranked and any(_relevant(s, title, who) and not s["free"] for s in songs):
            why["last"] = ALL_VIP
        got = _take(ranked, title, who, dry_run, why, tried)
        if got:
            return got
    if plan["artist"]:
        raise FetchError(why["last"])  # 点名了歌手：别人的版本不拿来顶
    print("取音源：", who, "唱的《" + title + "》都拿不到：", why["last"], file=sys.stderr)
    hit = match_catalog(library, title, "")
    got = _cached(hit[0]) if hit else None
    if not got:
        got = _take(rank(plan["found"], title), title, "", dry_run, why, tried)
    if not got:
        got = _take(rank(search(title, "", ("bilibili",)), title), title, "", dry_run, why, tried)
    if not got:
        raise FetchError(why["last"])
    if not _same_artist(who, got["artist"]):  # 原唱自己的 Live 之类不算翻唱
        got["cover_of"] = who
    return got


def _fetch_any(plan, library, dry_run):
    """定不出原唱：曲库里最像原版的 → 各家候选合在一起挑（老办法，各种读法都试）。"""
    title = plan["title"]
    hit = match_catalog(library, title, "")
    if hit:
        return _cached(hit[0])
    why = {"last": "没搜到这首歌"}
    tried = set()
    for i, (want_t, want_a) in enumerate(interpretations(title)):
        if i == 0:  # 整句歌名的平台结果计票时已经搜过
            found = plan["found"] + search(want_t, want_a, ("bilibili",))
        else:
            found = search(want_t, want_a)
        ranked = rank(found, want_t, want_a)
        if not ranked and any(_relevant(s, want_t, want_a) for s in found):
            why["last"] = ALL_VIP
        got = _take(ranked, want_t, want_a, dry_run, why, tried)
        if got:
            return got
    raise FetchError(why["last"])


def fetch(title, artist="", dry_run=False):
    """dry_run：照常搜、下载、解码，但不读不写曲库。"""
    if not _plain(title):
        raise FetchError("歌名是空的")
    plan = decide(title, artist)
    print(
        "取音源：《" + plan["title"] + "》原唱",
        plan["original"] or "（定不出）",
        "点名" if plan["artist"] else "计票",
        plan["votes"][:4],
        file=sys.stderr,
        flush=True,
    )
    library = [] if dry_run else rows()
    run = _fetch_original if plan["original"] else _fetch_any
    got = run(plan, library, dry_run)
    return {**got, "original": plan["original"], "votes": plan["votes"][:5]}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--title", required=True)
    ap.add_argument("--artist", default="")
    ap.add_argument("--dry-run", action="store_true", help="不读不写曲库")
    args = ap.parse_args(argv)
    try:
        result, code = {"ok": True, **fetch(args.title, args.artist, args.dry_run)}, 0
    except FetchError as exc:
        # reason 是能直接说给群友听的原因（要会员 / 只有试听 / 没搜到）
        result, code = {"ok": False, "error": str(exc), "reason": str(exc)}, 2
    except Exception as exc:  # noqa: BLE001
        result, code = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}, 1
    print(json.dumps({**result, "warnings": _WARNINGS}, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
