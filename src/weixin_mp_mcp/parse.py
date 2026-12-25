"""纯函数解析层：搜狗微信搜索结果（新 iweixin 结构 + 旧结构）、反爬识别、正文提取。

不依赖网络与 MCP，方便单测。逻辑对齐 2026-12 搜狗微信整站改版后的
``www.sogou.com/iweixin`` 结果页（Next.js/RSC，``<article class="result-card">`` 卡片，
直链即 mp.weixin.qq.com 签名链接），同时保留旧版 news-list 结构的解析回退。
"""

from __future__ import annotations

import html as _html
import re
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse, urlunparse

# ─── 基础文本工具 ────────────────────────────────────────────

_TAG_RE = re.compile(r"<[^>]*>")
_TIME_CONVERT_RE = re.compile(r"timeConvert\('(\d+)'\)")


def strip_tags(value: str) -> str:
    return _TAG_RE.sub("", value or "")


def text_of(raw: Optional[str]) -> str:
    """去标签 + 反转义 HTML 实体 + 规整空白。"""
    text = _html.unescape(strip_tags(raw or ""))
    text = text.replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


# ─── 反爬与页面形态识别 ──────────────────────────────────────

IWEIXIN_CARD_RE = re.compile(r'<article\s+class="result-card"', re.I)
_OLD_TITLE_ID_RE = re.compile(r'id\s*=\s*"sogou_vr_11002601_title_\d+"', re.I)


def is_anti_spider(body: str, final_url: str) -> bool:
    """判定响应是否命中搜狗/微信反爬拦截页。

    - 最终 URL 含 antispider，或响应体含拦截页独有资源 anti.min.css；
    - 页面含任一正常结果结构（新结构结果卡 / 旧结构标题锚点）时直接视为正常页
      （正常页脚本里可能含 "antispider" 字样，不能只凭文本计数误判）；
    - 无任何正常结构且响应体为空（软拒绝 200 + 空体），或出现 seccode/验证码文案。
    """
    if "antispider" in (final_url or "").lower():
        return True
    if "anti.min.css" in (body or ""):
        return True
    if IWEIXIN_CARD_RE.search(body or "") or _OLD_TITLE_ID_RE.search(body or ""):
        return False
    if not (body or "").strip():
        return True
    return bool(
        re.search(
            r"seccode|请输入验证码|您的访问出错了|访问过于频繁|请完成验证",
            body or "",
            re.I,
        )
    )


_WEIXIN_VERIFY_RE = re.compile(
    r"appmsgcaptcha|secitptpage|当前环境异常|环境异常|wappoc_appmsgcaptcha", re.I
)
_WEIXIN_EXPIRED_RE = re.compile(r"weui-msg__title[^>]*>\s*参数错误|<title[^>]*>\s*参数错误", re.I)


def is_weixin_verify_page(body: str, final_url: str = "") -> bool:
    """微信环境校验/安全拦截页（appmsgcaptcha / secitptpage 等）。"""
    target = (body or "") + "\n" + (final_url or "")
    return bool(_WEIXIN_VERIFY_RE.search(target))


def is_expired_signature_page(body: str) -> bool:
    """签名直链过期后的 weui「参数错误」提示页。"""
    return bool(_WEIXIN_EXPIRED_RE.search(body or ""))


# ─── 新结构（2026-12 iweixin result-card）────────────────────

_IWEIXIN_CARD_RE = re.compile(
    r'<article\s+class="result-card"[^>]*>[\s\S]*?</article>', re.I
)
_IWEIXIN_TITLE_RE = re.compile(
    r'<a\b([^>]*linkid&quot;:&quot;title&quot;[^>]*)>([\s\S]*?)</a>', re.I
)
_IWEIXIN_SUMMARY_RE = re.compile(
    r'linkid&quot;:&quot;summary&quot;[\s\S]*?<p\b[^>]*>([\s\S]*?)</p>', re.I
)
_IWEIXIN_METAINFO_RE = re.compile(
    r'linkid&quot;:&quot;metainfo&quot;[\s\S]*?<span\b[^>]*>([\s\S]*?)</span>\s*'
    r"<span\b[^>]*>([\s\S]*?)</span>",
    re.I,
)
_HREF_RE = re.compile(r'href\s*=\s*"([^"]*)"', re.I)


def extract_iweixin_results(body: str) -> List[Dict[str, str]]:
    """解析 iweixin 新结构结果页。

    每条结果是一张 ``<article class="result-card">`` 卡片：标题链接、摘要、账号+日期
    通过 ``data-log`` 里的 ``linkid`` 区分；标题 href 即 mp.weixin.qq.com 签名直链
    （HTML 中 ``&amp;`` 需反转义，否则直链参数错乱）。
    """
    rows: List[Dict[str, str]] = []
    for card_match in _IWEIXIN_CARD_RE.finditer(body or ""):
        card = card_match.group(0)
        title_match = _IWEIXIN_TITLE_RE.search(card)
        if not title_match:
            continue
        attrs, title_html = title_match.group(1), title_match.group(2)
        href_match = _HREF_RE.search(attrs)
        link = _html.unescape(href_match.group(1)) if href_match else ""
        summary_match = _IWEIXIN_SUMMARY_RE.search(card)
        meta_match = _IWEIXIN_METAINFO_RE.search(card)
        rows.append(
            {
                "title": text_of(title_html),
                "link": link,
                "publish_time": text_of(meta_match.group(2)) if meta_match else "",
                "account": text_of(meta_match.group(1)) if meta_match else "",
                "snippet": text_of(summary_match.group(1)) if summary_match else "",
            }
        )
    return rows


# ─── 旧结构（news-list + sogou 跳转链接）──────────────────────

_ANCHOR_RE = re.compile(r"<a\b([^>]*)>([\s\S]*?)</a>", re.I)
_SPAN_RE = re.compile(r"<span\b([^>]*)>([\s\S]*?)</span>", re.I)
_P_RE = re.compile(r"<p\b([^>]*)>([\s\S]*?)</p>", re.I)
_CLASS_ATTR_RE = re.compile(r'class\s*=\s*"([^"]*)"', re.I)


def _has_class(attrs: str, class_name: str) -> bool:
    m = _CLASS_ATTR_RE.search(attrs or "")
    if not m:
        return False
    return class_name in m.group(1).split()


def _collect_by_class(
    body: str, tag_re: re.Pattern, class_name: str
) -> List[Dict[str, Any]]:
    found = []
    for m in tag_re.finditer(body or ""):
        if not _has_class(m.group(1), class_name):
            continue
        found.append({"index": m.start(), "value": text_of(m.group(2))})
    return found


def normalize_publish_time(raw: str) -> str:
    m = _TIME_CONVERT_RE.search(raw or "")
    if not m:
        return raw
    try:
        return datetime.fromtimestamp(int(m.group(1))).strftime("%Y-%m-%d")
    except (ValueError, OSError, OverflowError):
        return raw


def extract_old_results(body: str) -> List[Dict[str, str]]:
    """解析旧版 news-list 结果页：标题锚点 id=sogou_vr_11002601_title_N，
    时间在 class 含 s2 的 span，账号在 class 含 account 的 a，摘要在 class 含 txt-info 的 p。
    时间/账号/摘要按「标题锚点区间」归属，避免按下标配对整体错位。
    """
    titles: List[Dict[str, Any]] = []
    accounts: List[Dict[str, Any]] = []
    for m in _ANCHOR_RE.finditer(body or ""):
        attrs = m.group(1) or ""
        if _OLD_TITLE_ID_RE.search(attrs):
            href_m = _HREF_RE.search(attrs)
            titles.append(
                {
                    "index": m.start(),
                    "link": _html.unescape(href_m.group(1)) if href_m else "",
                    "title": text_of(m.group(2)),
                }
            )
        elif _has_class(attrs, "account"):
            accounts.append({"index": m.start(), "value": text_of(m.group(2))})

    # 旧版页面里公众号名也常出现在 <p class="tit2"> / <span class="all-time-y2"> 等节点
    for cls in ("tit2", "account"):
        for item in _collect_by_class(body, _P_RE, cls):
            accounts.append(item)
    accounts.sort(key=lambda item: item["index"])

    times = [
        {"index": it["index"], "value": normalize_publish_time(it["value"])}
        for it in _collect_by_class(body, _SPAN_RE, "s2")
    ]
    snippets = _collect_by_class(body, _P_RE, "txt-info")

    rows: List[Dict[str, str]] = []
    total = len(body or "")
    for i, entry in enumerate(titles):
        region_end = titles[i + 1]["index"] if i + 1 < len(titles) else total

        def in_region(item: Dict[str, Any]) -> bool:
            return entry["index"] < item["index"] < region_end

        rows.append(
            {
                "title": entry["title"],
                "link": entry["link"],
                "publish_time": next((t["value"] for t in times if in_region(t)), ""),
                "account": next((a["value"] for a in accounts if in_region(a)), ""),
                "snippet": next((s["value"] for s in snippets if in_region(s)), ""),
            }
        )
    return rows


# ─── 链接规范化与真实链接还原 ────────────────────────────────

WEIXIN_ARTICLE_HOST = "mp.weixin.qq.com"
SOGOU_HOST = "weixin.sogou.com"


def absolutize_link(link: str) -> str:
    """把搜狗结果里的相对链接拼成绝对链接，并限定可信域（防注入外域）。"""
    if not link:
        return ""
    candidate = link if re.match(r"^https?://", link, re.I) else f"https://{SOGOU_HOST}{link}"
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https"):
        return ""
    if (parsed.hostname or "").lower() not in (SOGOU_HOST, WEIXIN_ARTICLE_HOST):
        return ""
    if parsed.port is not None:  # 带端口视为异域，拒绝
        return ""
    return candidate


def normalize_weixin_article_url(raw: str) -> Optional[str]:
    """规范化微信文章直链：仅接受 mp.weixin.qq.com，http 升级为 https。"""
    try:
        parsed = urlparse((raw or "").strip())
    except ValueError:
        return None
    if (parsed.hostname or "").lower() != WEIXIN_ARTICLE_HOST:
        return None
    if parsed.port is not None:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    return urlunparse(parsed._replace(scheme="https"))


_URL_FRAGMENT_MARKER = "url += '"


def extract_real_url(redirect_html: str) -> str:
    """从旧版搜狗跳转页的 JS 片段拼接出微信真实链接。"""
    full = ""
    cursor = 0
    text = redirect_html or ""
    while True:
        start = text.find(_URL_FRAGMENT_MARKER, cursor)
        if start < 0:
            break
        content_start = start + len(_URL_FRAGMENT_MARKER)
        end = text.find("'", content_start)
        if end < 0:
            break
        full += text[content_start:end]
        cursor = end + 1
    full = full.replace("@", "")
    if not full:
        return ""
    if re.match(r"^https?://", full, re.I):
        return full
    return "https://mp." + full


# ─── 正文提取 ────────────────────────────────────────────────

_BLOCK_CLOSE_RE = re.compile(
    r"</(?:p|div|section|li|h[1-6]|blockquote|tr|ul|ol)>", re.I
)
_BR_RE = re.compile(r"<br\s*/?>", re.I)
_CONTENT_START_MARKER = 'id="js_content"'
_CONTENT_END_RE = re.compile(
    r'id="js_tags"|class="rich_media_tool"|id="js_pc_qr_code"|<script', re.I
)


def extract_article_text(article_html: str) -> str:
    """从微信公众号文章页 HTML 中提取 ``id="js_content"`` 容器正文纯文本。"""
    body = article_html or ""
    start_idx = body.find(_CONTENT_START_MARKER)
    if start_idx < 0:
        return ""
    tag_end = body.find(">", start_idx)
    if tag_end < 0:
        return ""
    content = body[tag_end + 1 :]

    sentinel = _CONTENT_END_RE.search(content)
    cut = sentinel.start() if sentinel else len(content)
    if cut < len(content):
        tag_start = content.rfind("<", 0, cut)
        if tag_start >= 0:
            cut = tag_start
    content = content[:cut]

    content = _BR_RE.sub("\n", content)
    content = _BLOCK_CLOSE_RE.sub("\n", content)
    text = _html.unescape(strip_tags(content)).replace("\xa0", " ")
    lines = [re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in text.split("\n")]
    return "\n".join(line for line in lines if line)
