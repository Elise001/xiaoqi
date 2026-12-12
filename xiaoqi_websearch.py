"""实时网页检索：查询清洗、相关性打分、DeepSeek 官方搜索、诊断轨迹。

从 xiaoqi_tools.py 抽出，让检索管线可以单独跑回归。
只返回真实抓到的网页标题/摘要/链接，绝不编造来源。

信源只留 DeepSeek 官方 Search API（/v1/tools/search，走同一个 DEEPSEEK_API_KEY）。
按 logs/search_trace.jsonl 的线上记录：它 39 次调用全部成功、p90 0.6 秒，回复里用上的
结果几乎都出自它；必应网页 232 条只留下 4 条、从没当过首条；谷歌新闻 RSS 经代理 p90 22 秒、
最长卡 121 秒；中文维基 15 次里 4 次报错、其余多是无关词条，这三家都已删掉。
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from html import unescape
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TRACE_LOG = ROOT / "logs" / "search_trace.jsonl"
TRACE_MAX_BYTES = 1_000_000

KEEP_SCORE = 0.6
LONG_QUERY_SCALE = 2.4
CACHE_TTL = 900
_MAX_KEEP = 4
_PER_SEARCH = 8
# 一次检索（含重组重试、深读）最多占这么多秒，超了就拿已有结果回，不让回复干等
SEARCH_BUDGET = 15
_SEARCH_TIMEOUT = 8
_DEEP_TIMEOUT = 6

_CACHE: dict = {}
# 最近几次 live_search 的结果：[(时刻, 检索单元集合, 结果)]
_RECENT: list = []
RECENT_TTL = 180
_CACHE_LOCK = threading.Lock()
_TRACE_LOCK = threading.Lock()


# ---------------------------------------------------------------- 查询清洗

# 聊天里的填充词：要东西/叫她去查的说法、问法、转述、时间副词、版本攻略类泛词。
# 出现在哪都删——留在检索词里会变成相关度打分时“必须命中”的词（「来点 油价」把
# 「油价调整通知」全判成不相关）。时效性由 time_sensitive() 从原话里另外判断。
_FILLER = sorted(
    {
        # 要东西 / 叫她去查
        "来点",
        "来个",
        "来份",
        "来一份",
        "来一下",
        "整点",
        "给我",
        "给咱",
        "给俺",
        "你帮我",
        "帮我",
        "帮忙",
        "麻烦你",
        "麻烦",
        "看一下",
        "看看",
        "说说",
        "讲讲",
        "查一下",
        "查查看",
        "查查",
        "查下",
        "搜一下",
        "搜搜看",
        "搜搜",
        "搜下",
        "百度一下",
        "去网上查",
        "去网上搜",
        "网上查一下",
        "网上搜一下",
        "能不能查到",
        "能不能搜到",
        "能不能帮我",
        "可以帮我查查吗",
        "文字回复我就行",
        "文字回复",
        "回复我就行",
        "发文字",
        # 问法 / 转述
        "是不是真的",
        "真的假的",
        "是不是",
        "有没有",
        "到底",
        "究竟",
        "我想知道",
        "我想问",
        "想问一下",
        "问一下",
        "请问",
        "告诉我",
        "说一下",
        "你知道",
        "想了解",
        "帮我问",
        "我听说",
        "听说",
        "据说",
        "有人说",
        "网上说",
        "新闻说",
        "看到说",
        "是什么时候",
        "什么时候",
        "是什么",
        "是多少",
        "多少钱",
        "多少克",
        "是谁",
        "何时",
        "干嘛",
        "怎么样",
        "怎么办",
        "怎么改的",
        "是怎么",
        "怎么",
        "哪里",
        "哪位",
        "多少",
        "哪个队伍",
        "哪支队伍",
        "哪个队",
        "哪支队",
        "哪只队",
        "哪几个",
        "哪个",
        "哪支",
        "哪只",
        "有啥",
        "有个",
        "有一些",
        "一些",
        "有些",
        "情况",
        "还是",
        # 时间副词：时效性另算，不留在检索词里
        "最新的",
        "最新",
        "实时",
        "当前",
        "目前",
        "现在",
        "今天的",
        "今天",
        "今日",
        "昨天",
        "前天",
        "最近",
        "刚才",
        "刚刚",
        "这周",
        "这期",
        # 版本/攻略类泛词：留着会把「军团分红」泡成「最新是 改」这种搜不中的词
        "改成",
        "改的",
        "改了",
        "调整",
        "规则",
        "机制",
        "算法",
        "攻略",
        "推荐",
        "最强",
        "版本",
        "一克",
        "每克",
    },
    key=len,
    reverse=True,
)

_TIMELY = re.compile(r"最新|实时|现在|目前|当前|今天|今日|今晚|昨天|刚刚|刚才|最近|这周|本周|今年")

_SPEAKER = re.compile(
    r"^(?:对方|我|用户|好友|群成员|小柒|大肥鱼|小鲸鱼|system|assistant|user)[:：]\s*"
)
_MENTION = re.compile(r"@\S+|wxid_[A-Za-z0-9_-]+[:：]?")
_SELF_NAMES = re.compile(r"小鲸鱼|大肥鱼|小柒|小叽")
# 一句话里夹着反驳、铺垫、请求时，只取“帮我搜一下…”后面那一截
_IMPERATIVE = re.compile(
    r"(?:顺便|再|也|然后|另外|麻烦)?\s*(?:帮我|帮忙|麻烦你?|你)?\s*"
    r"(?<![调检查审普巡勘核热])(?:搜一下|搜一搜|搜搜|查一下|查一查|查查|查下|搜下|搜索|百度一下|搜|查)"
    r"(?:一下)?[，,：:\s]*"
)
_PUNCT = re.compile(r"[，,。；;：:！!？?\"'“”‘’（）()【】\[\]《》〈〉…—\-—/\\|、]+")
# 三幻专属词：不带游戏名会被《三国志·战略版》的攻略占满，先钉住游戏名。
# 这些词的数值和规则跟版本走，光靠印象答容易记串，所以「三幻词 + 问法」也算要查现况
_SANHUAN = re.compile(
    r"三幻|三国志幻想大陆|魔将|魔窟|董阴张|霍去病|命魂|爬塔|军团|分红|跨服|拍卖|功勋|专武|战魂|风物志",
    re.I,
)
_ESPORTS = re.compile(r"lpl|英雄联盟|lol|世界赛|全球总决赛|s\d{2}|s赛|msi", re.I)

# ---- 要不要上网查（wants_live_search）：只看对方自己打的字
# 时效类话题词：出现了才可能要查现况。「今天」「今年」这类时间词单独出现多半只是闲聊
_TIMELY_TOPIC = re.compile(
    r"(?:202[4-9]|203[0-9]|最新|世界赛|全球总决赛|S\d+|季后赛|总决赛|淘汰赛|瑞士轮|入围赛|奥运会|世界杯|"
    r"春季赛|夏季赛|MSI|亚运会|赛程|对阵|比分|战况|排名|积分|战绩|名单|首发|冠军|热搜|汇率|金价|"
    r"谁赢|赢了没|赢了吗|打完了?没|打完了吗|几比几|谁打谁|都有谁|有哪些人|选手|队员|预测|"
    r"黄金|油价|天气|气温|股价|发布会|什么时候发布|何时发布|哪年发布|发布日期)"
)
# 光有话题词不够，还得是在问、在要：「其实AL没有淘汰，32号打淘汰赛」是陈述，不查
_ASKING = re.compile(
    r"[？?]|吗|呢|多少|几|什么|啥|哪|怎么|怎样|如何|谁|是不是|有没有|"
    r"来点|来个|来份|整点|给我|说说|讲讲|看看|求"
)
_GAME_ASK = re.compile(
    r"怎么|怎样|多少|是不是|有没有|改了|改的|调整|规则|机制|算法|攻略|阵容|最强|推荐|现在|最近|这周|这期|版本"
)
# 「我得去查一下」是对方自己要去查，不是叫她查
_SELF_LOOKUP = re.compile(r"(?<![帮给替让叫])我(?:得|要|先|再|自己)?去?(?:查|搜)(?:一下|查|搜)?")
_EXPLICIT_SEARCH = re.compile(
    r"搜一下|查一下|帮我查|帮我搜|去搜|去查|查查|搜搜|百度|搜索|看看网上|查一查"
)
_KNOWLEDGE_CHECK = re.compile(r"(?:了解|知道|听说过|熟悉)")

_PARTICLES = "的了啊呀呢吧嘛么哦呗吗哈啦嘞"
_STOP_SINGLE = set("我你他她它咱俺您这那是有在和跟把被就都还又才年改分才最多少要该能会怎办样")
_LEAD_TRIM = "的是在有和跟把被就都还又才这那我你他她它"


def wants_live_search(text):
    """这句话要不要上网查：明确叫她查返回 "explicit"，在问时效性事实或三幻机制返回 "timely"，否则 ""。"""
    text = str(text or "")
    if _EXPLICIT_SEARCH.search(_SELF_LOOKUP.sub(" ", text)):
        return "explicit"
    if _KNOWLEDGE_CHECK.search(text):
        topic = re.sub(r"了解|知道|听说过|熟悉|你|吗|不|没|[，,。！？?\s]+", "", text)
        if len(topic) >= 2:
            return "timely"
    if _TIMELY_TOPIC.search(text) and _ASKING.search(text):
        return "timely"
    if _SANHUAN.search(text) and _GAME_ASK.search(text):
        return "timely"
    return ""


def time_sensitive(text):
    """原话是不是在问“现在/最新”的情况（搜到后按日期排序用）。检索词里不留这些词，这个信号单独带着走。"""
    return bool(_TIMELY.search(str(text or "")))


def _enrich(s):
    """给游戏/赛事类检索词补上下文：三幻钉游戏名，赛事补年份和“战报”。重复调用结果不变。"""
    if _SANHUAN.search(s) and "三国志幻想大陆" not in s and "三幻" not in s:
        s = f"三国志幻想大陆 {s}"
    year = str(dt.date.today().year)
    if _ESPORTS.search(s):
        s = re.sub(r"(?:英雄联盟赛事|英雄联盟)(?=\s|$)", "", s).strip()
        if not re.search(r"20\d\d", s):
            s = f"{s} {year}"
        if re.search(r"淘汰|出局|战况|比分|战报|晋级|冠军", s):
            if "世界赛" not in s and "全球总决赛" not in s and not re.search(r"s\d", s, re.I):
                s = f"世界赛 {s}"
            if not re.search(r"战报|赛果|比分", s):
                s = f"{s} 战报"
        elif re.search(r"赛程|赛制|打到哪|走到哪|哪一轮|几轮|名单|瑞士轮", s):
            s = f"{year}英雄联盟全球总决赛 赛程"
    elif re.search(r"世界杯|美加墨", s):
        s = f"{year} 世界杯 赛程"
    return s


def normalize_query(text):
    """把一句聊天清洗成检索词：剥称呼/@、请求和问法、语气词、时间副词，保留内容和专有名词。

    这是唯一的一份清洗：意图判断后直接把原话交给 live_search，打分时也按它拆词。
    对自己的输出再清洗一遍结果不变。
    """
    s = str(text or "").strip()
    if not s:
        return ""
    s = _SPEAKER.sub("", s)
    s = _MENTION.sub(" ", s).strip()
    imperative = _IMPERATIVE.search(s)
    if imperative and len(s) - imperative.end() >= 2:
        s = s[imperative.end() :]
    s = _SELF_NAMES.sub(" ", s)
    s = _PUNCT.sub(" ", s)
    s = re.sub(r"(?<=\S)(?:已经被|已经|被)(?=\S)", " ", s)
    for word in _FILLER:
        s = s.replace(word, " ")
    s = re.sub(r"^\s*(?:百度|去搜|去查)", " ", s)
    s = _enrich(re.sub(r"\s+", " ", s).strip())
    parts = []
    for token in s.split():
        # 中英混排（2022年S12、S赛）拆成独立片段，别让整句挤成一个打分单元；
        # 单个字母（S赛、A股）粘着后面的中文，别把词拆碎
        runs = re.findall(r"[A-Za-z0-9][A-Za-z0-9.\-]*|[\u4e00-\u9fff]+", token)
        merged = []
        for run in runs:
            if merged and re.fullmatch(r"20\d\d", merged[-1]) and run.startswith("年"):
                run = run[1:]  # 「2026年世界赛」→「2026」「世界赛」，别留个「年世界赛」去打分
            if not run:
                continue
            if merged and len(merged[-1]) == 1 and merged[-1].isalpha() and run[0] >= "一":
                merged[-1] += run
            else:
                merged.append(run)
        for run in merged:
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]*", run):
                piece = run.strip(".-")
            else:
                piece = run.strip(_PARTICLES).lstrip(_LEAD_TRIM).strip(_PARTICLES)
                piece = piece.replace("队伍", "").strip(_PARTICLES)
            if not piece:
                continue
            if len(piece) == 1 and piece in _STOP_SINGLE:
                continue
            if piece not in parts:
                parts.append(piece)
    if not parts and s:
        parts = [s[:40]]
    return " ".join(parts)[:80]


# ---------------------------------------------------------------- 相关性打分

_SYNONYMS = {
    "世界赛": ("世界赛", "全球总决赛", "世界总决赛", "s赛", "s16", "s15", "总决赛"),
    "全球总决赛": ("全球总决赛", "世界赛", "s赛", "s16", "世界总决赛"),
    "s赛": ("s赛", "世界赛", "全球总决赛", "s16"),
    "s16": ("s16", "s15", "全球总决赛", "世界赛"),
    "lpl": ("lpl", "英雄联盟", "lol", "联赛"),
    "英雄联盟": ("英雄联盟", "lol", "lpl", "s16", "全球总决赛"),
    "淘汰": ("淘汰", "出局", "止步", "晋级", "赛果", "战报", "击败", "战胜", "拿下", "比分"),
    "出局": ("出局", "淘汰", "止步", "无缘", "赛果", "战报"),
    "晋级": ("晋级", "淘汰", "出线", "赛果", "战报"),
    "战报": ("战报", "赛果", "比分", "击败", "战胜", "拿下", "赛况"),
    "赛程": ("赛程", "对阵", "开赛", "日程", "轮次"),
    "世界杯": ("世界杯", "world cup", "美加墨"),
    "金价": ("金价", "黄金", "gold"),
    "天气": ("天气", "气温", "预报"),
}

_SCORE_BONUS = re.compile(
    r"(战报|赛果|比分|击败|战胜|拿下|晋级|出局|淘汰|夺冠|冠军|"
    r"\d+-\d+|bo[35])",
    re.I,
)
_JUNK_TITLE = re.compile(
    r"(直播间|直播页面|下载|官网首页|app下载|个人空间|登录|"
    r"短视频大全|高清在线观看|_?360图片|360图片|360文库|360问答|360视频|-360图片)",
    re.I,
)
_LOW_VALUE_HOSTS = ("baike.baidu.com", "wikipedia.org")
# 搜索引擎自己的聚合页（360 的图片/视频/文库内页），标题就是检索词本身，没有信息量
_SELF_PAGE_HOSTS = (
    "image.so.com",
    "v.so.com",
    "wenku.so.com",
    "baike.so.com",
    "wenda.so.com",
    "m.v.360.cn",
    "pic.sogou.com",
    "image.baidu.com",
)
# 问到“世界赛/全球总决赛”时，普通 LPL 联赛战报不算数
_WORLDS_INTENT = re.compile(
    r"(世界赛|全球总决赛|世界总决赛|s赛|s1\d|瑞士轮|入围赛|世界锦标赛)", re.I
)
# 页面正文里出现这些，就说明它确实在讲世界赛阶段，而不是联赛日常
_WORLDS_SIGNAL = re.compile(
    r"(世界赛|全球总决赛|世界总决赛|s赛|s1\d|瑞士轮|入围赛|世界锦标赛|"
    r"16强|八强|四强|半决赛|淘汰赛|止步|出局)",
    re.I,
)


def query_units(query):
    """把检索词拆成打分单元：[(单元, 权重, 同义词元组)]。"""
    units = []
    seen = set()
    for token in normalize_query(query).split():
        for match in re.finditer(r"[A-Za-z0-9][A-Za-z0-9\.\+\-]*|[\u4e00-\u9fff]+", token):
            frag = match.group(0)
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\.\+\-]*", frag):
                if len(frag) < 2:
                    continue
                unit, weight = frag.lower(), 1.0
            else:
                if len(frag) == 1:
                    continue
                if len(frag) >= 5:
                    for i in range(len(frag) - 1):
                        bigram = frag[i : i + 2]
                        if bigram not in seen:
                            seen.add(bigram)
                            units.append((bigram, 0.5, (bigram,)))
                    continue
                unit, weight = frag, 0.9
            if unit in seen:
                continue
            seen.add(unit)
            variants = _SYNONYMS.get(unit.lower(), _SYNONYMS.get(unit, (unit,)))
            units.append((unit, weight, variants))
    return units


_SELF_SEARCH_LINK = re.compile(
    r"(/s\?|/ns\?|/search\?|/web\?|news\.so\.com|image\.so\.com|baidu\.com/s\?|"
    r"sogou\.com/web\?|bing\.com/search\?)",
    re.I,
)


def _clean_snippet(text):
    """摘要里常混进“反馈”“查看更多”这类站内按钮文字，清掉。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    for junk in ("反馈", "查看更多", "举报", "阅读全文", "详情", "展开"):
        s = s.replace(junk, " ")
    s = re.sub(r"\s+", " ", s).strip(" -·|")
    return s


def relevance(query, title, snippet, host="", timely=False, units=None):
    """按单元覆盖率打分；新闻类内容加分，百科/直播/聚合页减分。返回 (分数, 命中单元)。

    timely：对方问的是眼下的情况，摘要开头的发布日期近的加分、两个月前的减分。
    units：query_units(query) 的结果，同一次搜索给多条打分时传进来省得重拆。
    """
    units = query_units(query) if units is None else units
    # 标题常被塞成「真标题|标签|标签|…」，只拿前两段做主体匹配，别让标签冒充内容
    head = " ".join(re.split(r"[|｜丨]", str(title))[:2]).strip() or str(title)
    text = (head + " " + str(snippet)).lower()
    if not units:
        return 1.0, []
    total = sum(weight for _, weight, _ in units) or 1.0
    # 长问题（空闲学习的整句话题、聊天原话）大多是叙述词，要求按比例全命中就什么都留不下：
    # 分母超过约 6 个词后只按平方根增长。按 logs/search_trace.jsonl 回放，0.6 的门槛下
    # 新放进来的只有长问题里命中最多的那几条，短查询不受影响。
    total = min(total, LONG_QUERY_SCALE * math.sqrt(total))
    hits, hit_weight = [], 0.0
    for unit, weight, variants in units:
        if any(str(v).lower() in text for v in variants):
            hits.append(unit)
            hit_weight += weight
    score = hit_weight / total
    if len(units) >= 2 and len(hits) < 2:
        score *= 0.5
    if _SCORE_BONUS.search(text):
        score += 0.12
    # 问了“世界赛”，正文（标题主体，不含标签）里却还是联赛，就别混进来
    if _WORLDS_INTENT.search(query.lower()) and not _WORLDS_SIGNAL.search(head.lower()):
        score -= 0.6
    years = re.findall(r"20\d\d", text)
    if str(dt.date.today().year) in years:
        score += 0.15
    elif years:
        # 只提到往年的页面（比如 2022 年的赛程）要压下去
        score -= 0.18
    if "百科" in str(title) or str(host).endswith(_LOW_VALUE_HOSTS):
        score -= 0.25
    if str(host).endswith(_SELF_PAGE_HOSTS):
        score -= 0.6
    if _JUNK_TITLE.search(str(title)) and len(str(snippet)) < 20:
        score -= 0.12
    if len(str(snippet)) < 12:
        score -= 0.08
    published = re.match(r"(20\d\d-\d\d-\d\d)", str(snippet))
    if timely and published:
        try:
            age = (dt.date.today() - dt.date.fromisoformat(published.group(1))).days
        except ValueError:
            age = None
        if age is not None and age <= 7:
            score += 0.1
        elif age is not None and age > 60:
            score -= 0.2
    return round(score, 3), hits


def _normalize_result_link(href):
    """只收公网 http(s) 链接；内网、带账号密码、相对路径的一律不要。"""
    href = unescape(str(href or "")).strip()
    if href.startswith("//"):
        href = "https:" + href
    try:
        parsed = urllib.parse.urlsplit(href)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username
            or parsed.password
        ):
            return None
        host = parsed.hostname.lower()
        if host == "localhost" or host.endswith((".local", ".internal")):
            return None
        try:
            if not ipaddress.ip_address(host).is_global:
                return None
        except ValueError:
            pass
        return href[:1200]
    except ValueError:
        return None


# ---------------------------------------------------------------- DeepSeek 官方 Search / Fetch

# 自带中文索引，返回标题/链接/摘要/日期；按次计费（约 $0.75/千次），走 DEEPSEEK_API_KEY
_DEEPSEEK_TOOLS = "https://api.deepseek.com/v1/tools"
_PROVIDER = "DeepSeek"
_DS_KEY = {}
_BLOCK_COOLDOWN = 300  # 额度/鉴权被拒后先歇 5 分钟
_blocked_until = 0.0


class ProviderBlocked(RuntimeError):
    """额度、鉴权或频率限制，不是网络错误。"""


def _ds_api_key():
    if _DS_KEY.get("key"):
        return _DS_KEY["key"]
    key = os.environ.get("DEEPSEEK_API_KEY") or ""
    if not key:
        try:
            secrets = json.loads(
                (ROOT / "private" / "secrets.json").read_text(encoding="utf-8-sig")
            )
            key = str(secrets.get("DEEPSEEK_API_KEY") or "")
        except Exception:
            key = ""
    _DS_KEY["key"] = key
    return key


def _ds_post(path, payload, timeout=_SEARCH_TIMEOUT):
    key = _ds_api_key()
    if not key:
        raise ProviderBlocked("缺少 DEEPSEEK_API_KEY")
    request = urllib.request.Request(
        _DEEPSEEK_TOOLS + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 402, 403, 429):
            raise ProviderBlocked(f"DeepSeek 搜索 HTTP {exc.code}")
        raise


def _strip_tags(text):
    s = re.sub(r"<[^>]+>", " ", str(text or ""))
    s = s.replace("&nbsp;", " ").replace("\xa0", " ")
    return re.sub(r"\s+", " ", s).strip()


def _parse_ds_search(payload):
    """官方搜索返回 {results:[{title,url,snippet,date}]} → [(标题, 链接, 摘要)]，摘要前缀日期。"""
    results = []
    for item in (payload or {}).get("results") or []:
        if not isinstance(item, dict):
            continue
        title = _strip_tags(item.get("title") or "")
        link = str(item.get("url") or "").strip()
        snippet = _strip_tags(item.get("snippet") or "")
        published = str(item.get("date") or "")[:10]
        if not title or not link:
            continue
        if published:
            snippet = f"{published} {snippet}".strip()
        results.append((title, link, snippet))
    return results


def ds_search(query, want=_PER_SEARCH, timeout=_SEARCH_TIMEOUT):
    """官方搜索一次 → [(标题, 链接, 摘要)]，不打分不缓存（贴吧找帖子也用它）。"""
    payload = {
        "query": query,
        "count": max(1, min(int(want), 50)),
        "need_content": False,
        "ori_question": query[:128],
    }
    return _parse_ds_search(_ds_post("/search", payload, timeout=timeout))


def ds_fetch(url, timeout=30):
    """官方 Fetch API：把网页正文取成 Markdown，用于摘要太空时深读。"""
    payload = _ds_post("/fetch", {"url": str(url)[:2048]}, timeout=timeout)
    if isinstance(payload, dict):
        return str(payload.get("content") or "")
    return ""


_DEEP_MIN_SNIPPET = 40  # 首条摘要短于这个字数，就值得深读一次正文
_DEEP_LIMIT = 600


def deep_read(item, timeout=_DEEP_TIMEOUT):
    """摘要太短时，用官方 Fetch 补一段正文开头。失败不吭声，绝不阻断回答。"""
    link = str(item.get("link") or "")
    if not link.startswith("http"):
        return ""
    try:
        body = ds_fetch(link, timeout=timeout)
    except Exception:
        return ""
    body = re.sub(r"[ \t]+", " ", str(body or "")).strip()
    # 正文前面常挂着一串导航链接，从第一个 Markdown 标题（\# 是官方转义写法）开始截
    heading = re.search(r"(?:\\?#){1,4}\s", body)
    if heading and heading.start() < 1200:
        body = body[heading.start() :]
    return body[:_DEEP_LIMIT]


# ---------------------------------------------------------------- 检索

_NEWSY = re.compile(r"(战报|赛果|比分|淘汰|出局|晋级|冠军|夺冠|战绩|战况)")


def _cache_get(key):
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if not hit:
            return None
        stamp, payload = hit
        if time.time() - stamp > CACHE_TTL:
            _CACHE.pop(key, None)
            return None
        return payload


def _cache_put(key, payload):
    now = time.time()
    with _CACHE_LOCK:
        if len(_CACHE) >= 200:  # 不同检索词只增不减，过期的顺手清掉
            for old in [k for k, (stamp, _) in _CACHE.items() if now - stamp > CACHE_TTL]:
                del _CACHE[old]
        _CACHE[key] = (now, payload)


def search_domestic(query, trace=None, want=_MAX_KEEP, timely=False, timeout=_SEARCH_TIMEOUT):
    """搜一次并按相关度打分。返回排好序的结果列表（可能为空）。

    只缓存有结果的检索：空结果缓存起来，几秒后同一个问题再问一遍也只会拿到空。
    """
    cleaned = normalize_query(query)
    if len(cleaned) < 2:
        return []
    key = (cleaned.lower(), timely)
    cached = _cache_get(key)
    if cached is not None:
        _trace_add(trace, {"step": "cache", "hit": True, "query": cleaned, "count": len(cached)})
        return list(cached)
    global _blocked_until
    left = _blocked_until - time.time()
    if left > 0:
        _trace_add(
            trace,
            {"step": "provider", "name": _PROVIDER, "status": "cooldown", "left_s": int(left)},
        )
        return []

    started = time.time()
    try:
        raw = ds_search(cleaned, timeout=timeout)[:_PER_SEARCH]
    except ProviderBlocked as exc:
        _blocked_until = time.time() + _BLOCK_COOLDOWN
        _trace_add(
            trace,
            {
                "step": "provider",
                "name": _PROVIDER,
                "status": "blocked",
                "reason": str(exc),
                "cooldown_s": _BLOCK_COOLDOWN,
            },
        )
        return []
    except Exception as exc:  # 网络/解析失败都不该中断回复
        _trace_add(
            trace,
            {
                "step": "provider",
                "name": _PROVIDER,
                "status": "error",
                "error": f"{type(exc).__name__} {str(exc)[:80]}".strip(),
                "ms": int((time.time() - started) * 1000),
            },
        )
        return []

    kept, dropped, seen = [], [], set()
    units = query_units(cleaned)
    for title, href, snip in raw:
        link = _normalize_result_link(href)
        if not link:
            dropped.append({"title": title[:60], "score": None, "why": "链接不可用"})
            continue
        if link in seen:
            continue
        if _SELF_SEARCH_LINK.search(link):
            dropped.append({"title": title[:60], "score": None, "why": "搜索引擎聚合页"})
            continue
        host = urllib.parse.urlsplit(link).hostname or ""
        snip = _clean_snippet(snip)[:200]
        score, hits = relevance(cleaned, title, snip, host, timely=timely, units=units)
        item = {
            "title": title[:120],
            "link": link,
            "snippet": snip,
            "score": score,
            "hits": hits,
            "provider": _PROVIDER,
        }
        if score >= KEEP_SCORE:
            seen.add(link)
            kept.append(item)
        else:
            dropped.append({"title": title[:60], "score": score, "hits": hits, "why": "相关度不足"})
    _trace_add(
        trace,
        {
            "step": "provider",
            "name": _PROVIDER,
            "status": "ok",
            "raw": len(raw),
            "kept": kept,
            "dropped": dropped[:6],
            "ms": int((time.time() - started) * 1000),
        },
    )
    kept.sort(key=lambda item: (-item["score"], -len(item["snippet"])))
    picked = kept[:want]
    if picked:
        _cache_put(key, picked)
    return picked


def recompose(query, today=None):
    """一次搜不到时，把关键词重组成更适合搜索引擎的形式。"""
    s = str(query or "").strip()
    year = str((today or dt.date.today()).year)
    if re.search(r"(世界赛|全球总决赛|s赛|季后赛|春季赛|夏季赛|msi|总决赛)", s, re.I):
        if not re.search(r"20\d\d", s):
            s = f"{s} {year}"
    if _NEWSY.search(s) and not re.search(r"(战报|赛果|比分|赛程)", s):
        s = f"{s} 战报"
    return s.strip()[:80]


def _render(results, query, timely=False):
    stamp = dt.datetime.now().strftime("%m-%d %H:%M")
    lines = [f"实时联网搜索结果（检索词：{query}｜抓取时间：{stamp}｜{len(results)} 条）"]
    if timely:
        lines[0] += "\n对方问的是眼下的情况：按日期最近的那条说，旧日期的只当参考。"
    for i, item in enumerate(results, 1):
        snippet = item["snippet"] or "（无摘要，点开链接看原文）"
        lines.append(
            f"{i}. {item['title']}\n摘要：{snippet}\n来源：{item['provider']}｜{item['link']}"
        )
    return "\n\n".join(lines)


def live_search(raw_query, trace=None):
    """完整检索链路：清洗 → 搜索打分 → 搜不到就重组再搜一次 → 首条摘要太短就深读。

    返回 {text, query, kind: live|empty, timely, trace, results}；搜不到时 text 为空串。
    trace 是可选 list，会被追加成逐步的诊断记录，方便回归和排障。
    """
    trace = trace if isinstance(trace, list) else []
    cleaned = normalize_query(raw_query)
    timely = time_sensitive(raw_query)
    _trace_add(
        trace, {"step": "clean", "in": str(raw_query)[:80], "out": cleaned, "timely": timely}
    )

    def finish(kind, text="", used=cleaned, results=(), **extra):
        _trace_add(trace, {"step": "result", "kind": kind, "query": used, **extra})
        _log_trace(raw_query, trace)
        outcome = {
            "text": text,
            "query": used,
            "kind": kind,
            "timely": timely,
            "trace": trace,
            "results": list(results),
        }
        _remember(cleaned, outcome)
        return outcome

    if len(cleaned) < 2:
        return finish("empty", reason="关键词清洗后为空")

    deadline = time.time() + SEARCH_BUDGET
    results = search_domestic(cleaned, trace, timely=timely)
    used = cleaned
    if not results:
        retry = recompose(cleaned)
        left = deadline - time.time()
        if retry and retry != cleaned and left >= 3:
            _trace_add(
                trace,
                {"step": "retry", "query": retry, "reason": "首轮无有效结果，补年份/战报重搜"},
            )
            results = search_domestic(
                retry, trace, timely=timely, timeout=min(_SEARCH_TIMEOUT, left)
            )
            if results:
                used = retry
    if not results:
        return finish("empty", used=used, reason="没有相关结果")

    left = deadline - time.time()
    if len(str(results[0].get("snippet") or "")) < _DEEP_MIN_SNIPPET and left >= 2:
        excerpt = deep_read(results[0], timeout=min(_DEEP_TIMEOUT, left))
        if excerpt:
            results[0]["snippet"] = f"{results[0]['snippet']} {excerpt}".strip()
            _trace_add(
                trace, {"step": "deep", "url": results[0]["link"][:80], "chars": len(excerpt)}
            )
    return finish(
        "live",
        _render(results, used, timely),
        used,
        results,
        count=len(results),
        top=results[0]["title"][:60],
    )


def _unit_set(query):
    return {unit for unit, _, _ in query_units(query)}


def _remember(cleaned, outcome):
    units = _unit_set(cleaned)
    if not units:
        return
    now = time.monotonic()
    with _CACHE_LOCK:
        _RECENT[:] = [r for r in _RECENT if now - r[0] < RECENT_TTL][-20:]
        _RECENT.append((now, units, outcome))


PLANNED_KEEP = 6
PLANNED_SNIPPET = 360


def planned_search(queries, raw="", trace=None):
    """模型结合上下文写好的检索词（日期已换成具体哪天）：原样去搜，不再按聊天口吻清洗。

    11-04 晚问"明天谁打谁"，清洗把「11月5日」「GG对澳龙」都剥掉了，只剩「2026 英雄联盟全球总决赛 赛程」；
    相关度打分又把英文赛程页、"四分之一决赛：TES对阵IG"这种正对题的结果当不相关扔了。
    所以这里只去掉聚合页和重复链接，按搜索引擎给的顺序每条留前几条，相关不相关交给回复模型判断。
    返回值同 live_search。
    """
    trace = trace if isinstance(trace, list) else []
    queries = [str(q).strip()[:80] for q in queries if str(q or "").strip()][:2]
    results, seen = [], set()
    deadline = time.time() + SEARCH_BUDGET
    for query in queries:
        left = deadline - time.time()
        if left < 2:
            break
        started = time.time()
        try:
            raw_hits = ds_search(query, timeout=min(_SEARCH_TIMEOUT, left))[:_PER_SEARCH]
        except Exception as exc:  # noqa: BLE001  搜不到就当没结果，别打断回复
            _trace_add(trace, {"step": "provider", "query": query, "status": "error",
                               "error": f"{type(exc).__name__} {str(exc)[:80]}"})
            continue
        kept = []
        for title, href, snip in raw_hits:
            link = _normalize_result_link(href)
            if not link or link in seen or _SELF_SEARCH_LINK.search(link):
                continue
            seen.add(link)
            kept.append({"title": title[:120], "link": link,
                         "snippet": _clean_snippet(snip)[:PLANNED_SNIPPET], "provider": _PROVIDER})
        results += kept[: PLANNED_KEEP // max(1, len(queries)) + 1]
        _trace_add(trace, {"step": "planned", "query": query, "raw": len(raw_hits),
                           "kept": [k["title"][:60] for k in kept],
                           "ms": int((time.time() - started) * 1000)})
    results = results[:PLANNED_KEEP]
    used = "｜".join(queries)
    kind = "live" if results else "empty"
    _trace_add(trace, {"step": "result", "kind": kind, "query": used, "count": len(results)})
    _log_trace(raw or used, trace)
    outcome = {
        "text": _render(results, used, timely=True) if results else "",
        "query": used,
        "kind": kind,
        "timely": True,
        "trace": trace,
        "results": results,
    }
    for query in queries:
        _remember(normalize_query(query), outcome)
    return outcome


def recent_outcome(raw_query):
    """RECENT_TTL 秒内搜过、且检索词覆盖了这次全部检索单元的那次结果（含没搜到的），没有返回 None。

    聊天工具 web_search 用它避免把本轮自动搜索刚搜过的问题再搜一遍。
    """
    units = _unit_set(normalize_query(raw_query))
    if not units:
        return None
    now = time.monotonic()
    with _CACHE_LOCK:
        for stamp, seen, outcome in reversed(_RECENT):
            if now - stamp < RECENT_TTL and units <= seen:
                return outcome
    return None


def search_text(query):
    """「搜索 xx」「百科 xx」命令：把搜到的结果直接给人看，搜不到就照实说。"""
    outcome = live_search(query)
    return outcome["text"] or f"没搜到「{outcome['query'] or query}」的相关结果。"


# ---------------------------------------------------------------- 诊断轨迹


def _trace_add(trace, entry):
    if isinstance(trace, list):
        trace.append(entry)


def _log_trace(raw_query, trace):
    """追加一行到 logs/search_trace.jsonl；超过 TRACE_MAX_BYTES 就砍掉前一半的行。

    砍旧不砍新：状态命令按当天的行数数搜索次数，今天的行要留着。
    """
    record = {
        "ts": dt.datetime.now().isoformat(timespec="seconds"),
        "raw": str(raw_query)[:120],
        "trace": trace,
    }
    line = json.dumps(record, ensure_ascii=False) + "\n"
    try:
        with _TRACE_LOCK:
            TRACE_LOG.parent.mkdir(exist_ok=True)
            if TRACE_LOG.exists() and TRACE_LOG.stat().st_size > TRACE_MAX_BYTES:
                data = TRACE_LOG.read_bytes()
                tmp = TRACE_LOG.with_suffix(".tmp")
                tmp.write_bytes(data[data.find(b"\n", len(data) // 2) + 1 :])
                os.replace(tmp, TRACE_LOG)
            with open(TRACE_LOG, "a", encoding="utf-8") as fh:
                fh.write(line)
    except OSError:
        pass
