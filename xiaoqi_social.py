"""XiaoQi 6.1: 从微信卡片/引用消息里抽出公开链接与标题。

不做任何网页抓取——链接正文交给 DeepSeek 官方 tools/fetch 那条路。
"""

import html
import re
import urllib.parse

HOSTS = (
    "mp.weixin.qq.com",
    "weixin.qq.com",
    "zhihu.com",
    "zhuanlan.zhihu.com",
    "bilibili.com",
    "b23.tv",
    "douyin.com",
    "v.douyin.com",
    "github.com",
    "news.cn",
    "xinhuanet.com",
    "chinanews.com.cn",
    "people.com.cn",
    "163.com",
    "sina.com.cn",
    "thepaper.cn",
    "36kr.com",
)
URL = re.compile(r'https?://[^\s<>"\'\u3000]+', re.I)


def allowed(url):
    p = urllib.parse.urlsplit(url)
    host = (p.hostname or "").lower().rstrip(".")
    return (
        p.scheme == "https"
        and not p.username
        and not p.password
        and (p.port is None or p.port == 443)
        and host in HOSTS
    )


def unpack_card(message):
    """Extract public URL and article title from WeChat's text/XML-like card fields."""
    texts = []
    for key in ("content", "title", "description", "desc", "url", "link", "appmsg"):
        v = message.get(key)
        if v is not None:
            texts.append(str(v)[:4000])
    raw = html.unescape(" ".join(texts))
    for tag in ("title", "des", "description", "url"):
        raw = re.sub(
            rf"<{tag}[^>]*>(.*?)</{tag}>",
            lambda m: " " + html.unescape(m.group(1)) + " ",
            raw,
            flags=re.S | re.I,
        )
    urls = [m.group(0).rstrip(".,，。；;！!）)") for m in URL.finditer(raw)]
    urls = [u for u in urls if allowed(u)]
    summary = re.sub(r"<[^>]{1,160}>", " ", raw)
    summary = re.sub(r"\s+", " ", summary).strip()[:550]
    return urls[0] if urls else "", summary


def unpack_refer_msg(raw_content):
    """Extract quote reply details from WeChat appmsg (type 57) XML.

    Returns quote metadata, including svrid/localid when present.
    """
    raw_str = str(raw_content or "")
    if "<refermsg>" not in raw_str:
        return None
    try:
        title_m = re.search(r"<title>(.*?)</title>", raw_str, re.DOTALL)
        title = html.unescape(title_m.group(1)).strip() if title_m else ""
        refer_m = re.search(r"<refermsg>(.*?)</refermsg>", raw_str, re.DOTALL)
        if not refer_m:
            return None
        refer_xml = refer_m.group(1)
        name_m = re.search(r"<displayname>(.*?)</displayname>", refer_xml, re.DOTALL)
        disp_name = html.unescape(name_m.group(1)).strip() if name_m else ""
        content_m = re.search(r"<content>(.*?)</content>", refer_xml, re.DOTALL)
        type_m = re.search(r"<type>(\d+)</type>", refer_xml)
        refer_type = type_m.group(1) if type_m else ""
        refer_content = html.unescape(content_m.group(1)).strip() if content_m else ""
        # Clean leading wxid_xxx prefix in WeChat group quote content
        refer_content = re.sub(
            r"^(?:wxid_[A-Za-z0-9_\-]+|[A-Za-z0-9_\-]{5,})[:：]\s*", "", refer_content
        ).strip()
        # If quoted content is XML image/sticker/media, collapse into readable indicator
        if refer_type == "3" or "<img " in refer_content or "<msg><img" in refer_content:
            refer_content = "[图片]"
        elif refer_type == "47" or "<emoji " in refer_content or "<msg><emoji" in refer_content:
            refer_content = "[表情]"
        elif refer_type == "34" or "<voice " in refer_content:
            refer_content = "[语音]"
        elif refer_type == "43" or "<video " in refer_content:
            refer_content = "[视频]"
        usr_m = re.search(r"<chatusr>(.*?)</chatusr>", refer_xml, re.DOTALL)
        chatusr = usr_m.group(1).strip() if usr_m else ""
        svrid_m = re.search(r"<svrid>(.*?)</svrid>", refer_xml, re.DOTALL | re.IGNORECASE)
        localid_m = re.search(
            r"<(?:localid|local_id)>(.*?)</(?:localid|local_id)>",
            refer_xml,
            re.DOTALL | re.IGNORECASE,
        )
        return {
            "title": title,
            "displayname": disp_name,
            "content": refer_content,
            "chatusr": chatusr,
            "svrid": html.unescape(svrid_m.group(1)).strip() if svrid_m else "",
            "localid": html.unescape(localid_m.group(1)).strip() if localid_m else "",
        }
    except Exception:
        return None
