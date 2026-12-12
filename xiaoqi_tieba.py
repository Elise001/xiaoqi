"""贴吧读取：用无头 Edge 抓移动版页面，解出帖子文字与图片。

为什么要起浏览器：官方 /v1/tools/fetch 对 /p/ 与 /f?kw= 直接 404，r.jina.ai 也拿到 403。
无头 Edge 用自己单独的资料目录（系统临时目录下的 xiaoqi_tieba_edge），不碰主人的 Edge：
和正在运行的 Edge 共用资料目录时，新进程把网址转交给已开的浏览器就退出，什么也吐不出来。
贴吧不用登录；它拦的是 User-Agent 里的 HeadlessEdg，所以报普通桌面 Edge 的 UA。

浏览器读帖要 XIAOQI_TIEBA_STUDY=on 才开（enabled()）；没开时读帖直接抛 TiebaError，
不在后台偷偷起 Edge。search_threads 走 DeepSeek 搜索，不受这个开关管。

对外：
    bar_topics(bar, limit=10)      吧首页帖子列表
    bar_scan(bar, pages, keyword)  连翻几页按关键词筛标题
    thread(tid, pages=1, floors=8) 帖子正文（含图片 URL）
    read(url_or_tid, floors=8)     按链接或编号读帖
    brief(data)                    压成一段可直接喂给模型的文本
    search_threads(keyword, bar)   经 DeepSeek 搜索列帖子
"""

from __future__ import annotations

import html
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import quote, urljoin

from xiaoqi_autosong_v1.song_engine import run_tree

DEFAULT_BAR = "三国志幻想大陆"

_EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
_PROFILE = Path(tempfile.gettempdir()) / "xiaoqi_tieba_edge"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/156.0.0.0 Safari/537.36 Edg/156.0.0.0"
)

_MO = "https://tieba.baidu.com/mo/q/m?" + "mo_device=1&"
_TAG = re.compile(r"<[^>]+>")
_IMG = re.compile(r'<img[^>]+src="([^"]+)"')
_VERIFY = ("百度安全验证", "wappass.baidu.com", "网络不给力")


class TiebaError(RuntimeError):
    """抓不到（验证页、浏览器缺失、超时）都抛这个。"""


def enabled() -> bool:
    """XIAOQI_TIEBA_STUDY 没显式打开就不起浏览器：后台补课和 read_tieba 工具都不读帖。"""
    return os.environ.get("XIAOQI_TIEBA_STUDY", "off").strip().lower() not in (
        "",
        "0",
        "off",
        "false",
        "no",
    )


def _edge() -> str:
    for p in _EDGE_CANDIDATES:
        if os.path.isfile(p):
            return p
    raise TiebaError("找不到 msedge.exe")


def _dump(url: str, wait_ms: int = 9000) -> str:
    """跑一次无头 Edge（用自己的资料目录），返回渲染后的 DOM。"""
    if not enabled():
        raise TiebaError("贴吧读帖没开（XIAOQI_TIEBA_STUDY 未打开），这会儿读不了帖子")
    _PROFILE.mkdir(parents=True, exist_ok=True)
    cmd = [
        _edge(),
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        f"--user-data-dir={_PROFILE}",
        f"--user-agent={_UA}",
        f"--virtual-time-budget={wait_ms}",
        "--dump-dom",
        url,
    ]
    # 资料目录还没有百度 cookie 时，第一次打开会回验证页并种下 cookie，再开一次就过了
    for _ in range(2):
        try:
            # Edge 会拉起一串子进程；超时只杀主进程会留下后台 Edge，所以杀整棵进程树
            proc = run_tree(cmd, capture_output=True, timeout=wait_ms / 1000 + 45)
            body = proc.stdout.decode("utf-8", "ignore")
        except subprocess.TimeoutExpired as exc:
            raise TiebaError("浏览器超时") from exc
        if not body.strip():
            raise TiebaError("浏览器没吐内容")
        if not any(mark in body[:2000] for mark in _VERIFY):
            return body
    raise TiebaError("撞上百度安全验证")


def _text(fragment: str) -> str:
    raw = re.sub(r"<br\s*/?>", "\n", fragment)
    raw = _TAG.sub("\n", raw)
    raw = html.unescape(raw)
    lines = [ln.strip() for ln in raw.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _one_line(fragment: str, limit: int = 160) -> str:
    return re.sub(r"\s+", " ", _text(fragment)).strip()[:limit]


def bar_url(bar: str = DEFAULT_BAR, pn: int = 0) -> str:
    return f"{_MO}kw={quote(bar)}&pn={pn}"


def thread_url(tid: str, pn: int = 1) -> str:
    return f"{_MO}kz={tid}&pn={pn}"


def bar_topics(bar: str = DEFAULT_BAR, limit: int = 10, pn: int = 0) -> list[dict]:
    """吧首页的帖子标题列表（按页面顺序，置顶帖会混在里头）。"""
    dom = _dump(bar_url(bar, pn))
    items = []
    # 帖子卡片是 <a href="/p/<tid>?..." class="j_common ti_item ...">…</a>；
    # 卡片里还嵌了一个指向用户主页的 <a>，所以不能简单按 </a> 截断，
    # 改成「从这张卡开头，切到下一张卡开头」。
    pattern = re.compile(r'<a\b[^>]*href="/p/(\d+)[^"]*"[^>]*class="[^"]*ti_item[^"]*"[^>]*>', re.S)
    marks = list(pattern.finditer(dom))
    for idx, mark in enumerate(marks):
        end = marks[idx + 1].start() if idx + 1 < len(marks) else mark.end() + 4000
        block = dom[mark.end() : end]
        title_m = re.search(r'class="[^"]*ti_title[^"]*"[^>]*>(.*?)</div>', block, re.S)
        author_m = re.search(r'class="[^"]*ti_author[^"]*"[^>]*>(.*?)</', block, re.S)
        time_m = re.search(r'class="[^"]*ti_time[^"]*"[^>]*>(.*?)</', block, re.S)
        title = _one_line(title_m.group(1) if title_m else "", 80)
        if not title:
            continue
        items.append(
            {
                "tid": mark.group(1),
                "title": title,
                "author": _one_line(author_m.group(1), 24) if author_m else "",
                "time": _one_line(time_m.group(1), 24) if time_m else "",
                "url": thread_url(mark.group(1)),
            }
        )
        if len(items) >= limit:
            break
    return items


def bar_scan(
    bar: str = DEFAULT_BAR, pages: int = 2, keyword: str = "", limit: int = 8
) -> list[dict]:
    """在吧首页连着翻几页，按关键词筛标题——比贴吧自带搜索靠谱。

    贴吧站内搜索偏爱陈年高赞帖，问「最新」时它给的全是两三年前的；
    吧首页的 pn 是帖子偏移量（pn=0/30/60…），越往后越旧，所以从头翻几页
    再按标题筛，拿到的才是最近真有人顶起来的帖子。tid 越大越新。
    """
    words = [w for w in re.split(r"[\s,，、/]+", keyword or "") if len(w) >= 2]
    cores = _core_terms(words)
    seen, hits = set(), []
    for page in range(max(1, pages)):
        try:
            items = bar_topics(bar, limit=40, pn=page * 30)
        except TiebaError:
            if page == 0:
                raise
            break
        for item in items:
            if item["tid"] in seen:
                continue
            seen.add(item["tid"])
            if cores:
                # 多词按命中数量打分：问「魔将 阵容」只想看这两样都在的帖，
                # 但「世界魔将」这种连写词得拆出「魔将」才匹配得上标题
                score = sum(1 for w in cores if w in item["title"])
                if score == 0:
                    continue
            else:
                score = 0
            hits.append({**item, "page": page, "score": score})
        if cores and len(hits) >= limit:
            break
    hits.sort(key=lambda i: (i.get("score", 0), _tid_key(i["tid"])), reverse=True)
    return hits[:limit]


def _core_terms(words: list[str]) -> list[str]:
    """把关键词拆成能跟标题对上的小词：整词 + 长词的二字切片（去重、保序）。"""
    out = []
    for word in words:
        if word not in out:
            out.append(word)
        if len(word) >= 4:
            for i in range(len(word) - 1):
                piece = word[i : i + 2]
                if piece not in out:
                    out.append(piece)
    return out


def _tid_key(tid: str) -> int:
    """帖子 id 是自增的，数字越大越新（比页面上的「10-25」「21:40」可靠）。"""
    return int(tid) if str(tid).isdigit() else 0


def _img_ok(src: str) -> bool:
    host = src.split("/")[2] if "//" in src else ""
    return any(h in host for h in ("tiebapic.baidu.com", "imgsa.baidu.com", "hiphotos"))


def _floors_of(dom: str) -> list[dict]:
    """从移动版帖子 DOM 里抠楼层：作者、时间、正文、图。"""
    out = []
    for block in re.split(r'<li[^>]+class="[^"]*list_item[^"]*"', dom)[1:]:
        content_m = re.search(r'class="content"[^>]*>(.*?)</div>', block, re.S)
        body = content_m.group(1) if content_m else ""
        imgs = [s for s in _IMG.findall(body) if _img_ok(s)]
        text = re.sub(r"\n{2,}", "\n", _text(body)).strip()
        if not text and not imgs:
            continue
        author_m = re.search(r'class="user_name[^"]*"[^>]*>(.*?)</a>', block, re.S)
        time_m = re.search(r'class="list_item_time"[^>]*>(.*?)</span>', block, re.S)
        out.append(
            {
                "author": _one_line(author_m.group(1), 24) if author_m else "",
                "time": _one_line(time_m.group(1), 24) if time_m else "",
                "text": text[:1500],
                "images": [urljoin("https:", s) if s.startswith("//") else s for s in imgs],
            }
        )
    return out


def thread(tid: str, pages: int = 1, floors: int = 8) -> dict:
    """帖子正文：标题 + 若干楼层（作者/时间/文字/图片 URL）。"""
    dom = _dump(thread_url(tid, 1))
    title_m = re.search(r"<title>(.*?)</title>", dom, re.S)
    title = (
        html.unescape(_one_line(title_m.group(1), 90)).replace("-百度贴吧", "") if title_m else ""
    )
    out = _floors_of(dom)
    for pn in range(2, max(2, pages + 1)):
        if len(out) >= floors:
            break
        try:
            out.extend(_floors_of(_dump(thread_url(tid, pn))))
        except TiebaError:
            break
    return {"tid": tid, "title": title, "url": thread_url(tid), "floors": out[:floors]}


def read(tid_or_url: str, floors: int = 8) -> dict:
    """按链接或编号读一个帖子（thread() 的结果加上全帖图片数）。"""
    tid_m = re.search(r"/p/(\d+)", tid_or_url) or re.search(r"kz=(\d+)", tid_or_url)
    tid = tid_m.group(1) if tid_m else str(tid_or_url).strip()
    if not tid.isdigit():
        raise TiebaError("这个链接里没找到帖子编号")
    data = thread(tid, floors=floors)
    data["image_count"] = sum(len(f["images"]) for f in data["floors"])
    return data


def brief(data: dict, max_floors: int = 5, max_chars: int = 900) -> str:
    """把 read() 的结果压成一段短文本，够模型用又不撑爆上下文。"""
    head = f"【贴吧】{data.get('title') or '（无标题）'}"
    lines = [head]
    for f in data["floors"][:max_floors]:
        who = f.get("author") or "吧友"
        when = f"（{f['time']}）" if f.get("time") else ""
        body = re.sub(r"\s+", " ", f.get("text") or "").strip()
        if not body and not f.get("images"):
            continue
        lines.append(f"{who}{when}：{body[:220]}")
    if data.get("image_count"):
        lines.append(f"（帖子里有 {data['image_count']} 张图，没看图）")
    return "\n".join(lines)[:max_chars]


def search_threads(keyword: str, bar: str = DEFAULT_BAR, limit: int = 6) -> list[dict]:
    """用 DeepSeek 搜索把「吧 + 关键词」变成帖子清单（吧首页不按关键词筛）。

    两路搜：先按 site 限定搜帖子，再用松散查询抓「回复：」「梗」「大佬」这类
    只在回帖标题里出现的线索——梗常常就是这么散出来的，限定 site 会漏。
    """
    import xiaoqi_websearch as websearch

    def _collect(query, want, bucket):
        try:
            rows = websearch.ds_search(query, want=want)
        except Exception:  # noqa: BLE001 - 一路挂了就走另一路
            return
        for title, url, rest in rows:
            tid_m = re.search(r"/p/(\d+)", url) or re.search(r"[?&]kz=(\d+)", url)
            if not tid_m:
                continue
            tid = tid_m.group(1)
            if tid in bucket:
                continue
            title = re.sub(r"【[^】]{0,24}吧】_百度贴吧.*$", "", title).strip()
            title = re.sub(r"^【(?:图片|视频|公告|攻略)】", "", title).strip()
            date_m = re.match(r"\d{4}-\d{2}-\d{2}", rest)
            bucket[tid] = {
                "tid": tid,
                "title": title,
                "snippet": rest[:120],
                "date": date_m.group(0) if date_m else "",
                "url": thread_url(tid),
            }

    found = {}
    _collect(f"site:tieba.baidu.com/p {bar} {keyword}".strip(), limit, found)
    _collect(f"{bar} {keyword}", limit * 2, found)
    items = list(found.values())
    items.sort(key=lambda i: (_tid_key(i.get("tid", "")), i.get("date") or ""), reverse=True)
    return items[:limit]


if __name__ == "__main__":
    started = time.time()
    print("== 吧首页 ==")
    for it in bar_topics(limit=5)[:5]:
        print(" -", it["tid"], it["title"], it["author"], it["time"])
    print("== 搜帖子 ==")
    for it in search_threads("阵容 攻略", limit=3):
        print(" -", it["tid"], it["title"], it["date"])
    print(f"用时 {time.time() - started:.1f}s")
