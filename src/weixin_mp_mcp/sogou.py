"""搜狗微信搜索 / 公众号文章抓取客户端。

相对原版（fancyboi999/weixin_search_mcp 0.2.1）的关键修复：
1. 适配 2026-12 搜狗微信整站改版（www.sogou.com/iweixin result-card 卡片，直链即文章链接），
   并保留旧结构解析回退；
2. 反爬拦截 / 网络失败不再静默返回空列表，重试耗尽后抛出带明确文案的 WeixinSearchError，
   让调用方（模型）能区分「被拦截」与「确实无结果」；
3. 每次尝试使用全新会话（先访问首页预热拿 cookie），统一现代浏览器请求头；
4. 默认不走环境代理（trust_env=False），避免代理出口 IP 被搜狗判为爬虫；可用
   WEIXIN_MCP_TRUST_ENV=1 恢复（海外环境可能需要）；
5. 正文抓取识别微信环境验证页 / 签名失效页并给出可操作提示；签名直链 http→https 统一。
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

import requests

from .parse import (
    IWEIXIN_CARD_RE,
    SOGOU_HOST,
    WEIXIN_ARTICLE_HOST,
    absolutize_link,
    extract_article_text,
    extract_iweixin_results,
    extract_old_results,
    extract_real_url,
    is_anti_spider,
    is_expired_signature_page,
    is_weixin_verify_page,
    normalize_weixin_article_url,
)

logger = logging.getLogger("weixin_mp_mcp")

# ─── 常量 ────────────────────────────────────────────────────

BROWSER_MAJOR_VERSION = 142
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/{BROWSER_MAJOR_VERSION}.0.0.0 Safari/537.36 "
    f"Edg/{BROWSER_MAJOR_VERSION}.0.0.0"
)

SEARCH_URL = f"https://{SOGOU_HOST}/weixin"
HOME_URL = f"https://{SOGOU_HOST}/"
WEIXIN_HOME_URL = f"https://{WEIXIN_ARTICLE_HOST}/"
BLOCKING_STATUSES = frozenset({403, 429, 503})

HTML_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
    "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
)
HTML_ACCEPT_LANGUAGE = "zh-CN,zh;q=0.9,en;q=0.8"
NAVIGATE_FETCH_METADATA_HEADERS = {
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}
CLIENT_HINT_HEADERS = {
    "sec-ch-ua": (
        f'"Chromium";v="{BROWSER_MAJOR_VERSION}", '
        f'"Microsoft Edge";v="{BROWSER_MAJOR_VERSION}", "Not?A_Brand";v="24"'
    ),
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}

ARTICLE_FAILURE_PREFIX = "获取文章内容失败:"
DEFAULT_PAGE = 1
DEFAULT_MAX_PAGES = 10
MAX_PAGES_HARD = 30


class WeixinSearchError(RuntimeError):
    """搜索失败（反爬拦截 / 网络 / 上游异常）。明确携带是否被拦截与建议等待秒数。"""

    def __init__(self, message: str, *, blocked: bool = False, retry_after_seconds: Optional[int] = None):
        super().__init__(message)
        self.blocked = blocked
        self.retry_after_seconds = retry_after_seconds


@dataclass
class ClientConfig:
    timeout: float = 15.0
    max_attempts: int = 3
    retry_delay: float = 2.5
    page_delay: Tuple[float, float] = (1.0, 1.0)
    link_delay: Tuple[float, float] = (0.2, 0.4)
    user_agent: str = DEFAULT_USER_AGENT
    trust_env: bool = False
    max_pages: int = DEFAULT_MAX_PAGES
    article_cache_size: int = 32

    @classmethod
    def from_env(cls) -> "ClientConfig":
        def env_float(name: str, default: float) -> float:
            raw = os.environ.get(name)
            if not raw:
                return default
            try:
                value = float(raw)
                return value if value > 0 else default
            except ValueError:
                return default

        def env_int(name: str, default: int) -> int:
            raw = os.environ.get(name)
            if not raw:
                return default
            try:
                value = int(raw)
                return value if value > 0 else default
            except ValueError:
                return default

        return cls(
            timeout=env_float("WEIXIN_MCP_TIMEOUT", 15.0),
            max_attempts=env_int("WEIXIN_MCP_MAX_ATTEMPTS", 3),
            retry_delay=env_float("WEIXIN_MCP_RETRY_DELAY", 2.5),
            user_agent=os.environ.get("WEIXIN_MCP_USER_AGENT", "").strip() or DEFAULT_USER_AGENT,
            trust_env=os.environ.get("WEIXIN_MCP_TRUST_ENV", "0") == "1",
            max_pages=min(env_int("WEIXIN_MCP_MAX_PAGES", DEFAULT_MAX_PAGES), MAX_PAGES_HARD),
            article_cache_size=env_int("WEIXIN_MCP_ARTICLE_CACHE", 32),
        )


# ─── 请求头 ──────────────────────────────────────────────────


def browser_headers(cfg: ClientConfig, referer: Optional[str] = None) -> Dict[str, str]:
    headers: Dict[str, str] = {
        "User-Agent": cfg.user_agent,
        "Accept": HTML_ACCEPT,
        "Accept-Language": HTML_ACCEPT_LANGUAGE,
        **NAVIGATE_FETCH_METADATA_HEADERS,
    }
    if cfg.user_agent == DEFAULT_USER_AGENT:
        headers.update(CLIENT_HINT_HEADERS)
    if referer:
        headers["Referer"] = referer
    return headers


def build_search_url(query: str, page: int) -> str:
    return (
        f"{SEARCH_URL}?type=2&s_from=input&query={quote(query)}&ie=utf8"
        f"&page={page}&_sug_=n&_sug_type_="
    )


def _estimate_retry_after(cfg: ClientConfig) -> int:
    total = 0.0
    for attempt in range(1, cfg.max_attempts):
        total += cfg.retry_delay * (2 ** (attempt - 1)) + 1.0
    return max(30, int(total + 0.999))


# ─── 客户端 ──────────────────────────────────────────────────


class WeixinClient:
    def __init__(
        self,
        config: Optional[ClientConfig] = None,
        *,
        session_factory: Optional[Callable[[], requests.Session]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self.cfg = config or ClientConfig.from_env()
        self._sleep = sleep_fn
        self._session_factory = session_factory or self._new_session
        self._article_cache: "OrderedDict[str, str]" = OrderedDict()
        self._cache_lock = threading.Lock()

    # -- 基础 --------------------------------------------------

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        # 默认不读环境代理：常见代理出口 IP 会被搜狗直接判反爬（PR #9 结论）
        session.trust_env = self.cfg.trust_env
        return session

    def _jitter_sleep(self, low: float, high: float) -> None:
        if high <= 0:
            return
        delay = low + random.random() * max(0.0, high - low)
        self._sleep(delay)

    def _warm_up(self, session: requests.Session) -> None:
        """访问首页取得 SNUID/SUV 等会话 cookie；失败不阻断搜索。"""
        try:
            session.get(
                HOME_URL,
                headers=browser_headers(self.cfg),
                timeout=min(self.cfg.timeout, 10),
            )
        except requests.RequestException:
            pass

    def _sleep_before_retry(self, attempt: int) -> None:
        base = self.cfg.retry_delay * (2 ** (attempt - 1))
        self._jitter_sleep(base, base + 1.0)

    # -- 搜索 --------------------------------------------------

    def search_page(self, query: str, page: int = DEFAULT_PAGE) -> Dict[str, Any]:
        """搜索单页。返回 {"rows": [...], "single_page": bool}。

        反爬 / 网络失败重试耗尽后抛 WeixinSearchError（blocked=True 表示被拦截）。
        真实无结果返回 {"rows": [], "single_page": True}。
        """
        query = (query or "").strip()
        if not query:
            raise WeixinSearchError("搜索关键词不能为空")
        page = max(1, int(page or 1))

        last_reason = ""
        for attempt in range(1, self.cfg.max_attempts + 1):
            session = self._session_factory()
            try:
                if attempt == 1:
                    self._warm_up(session)
                referer = (
                    HOME_URL
                    if page <= 1
                    else build_search_url(query, page - 1)
                )
                try:
                    resp = session.get(
                        build_search_url(query, page),
                        headers=browser_headers(self.cfg, referer),
                        timeout=self.cfg.timeout,
                    )
                except requests.RequestException as exc:
                    last_reason = f"网络错误: {exc}"
                    if attempt < self.cfg.max_attempts:
                        self._sleep_before_retry(attempt)
                        continue
                    raise WeixinSearchError(f"搜狗微信搜索请求失败：{last_reason}") from exc

                status = resp.status_code
                body = resp.content.decode("utf-8", "replace")
                final_url = resp.url or ""

                if status != 200:
                    last_reason = f"搜狗返回 HTTP {status}"
                    if status in BLOCKING_STATUSES:
                        if attempt < self.cfg.max_attempts:
                            self._sleep_before_retry(attempt)
                            continue
                        raise WeixinSearchError(
                            f"搜狗微信搜索被反爬拦截（并非没有搜索结果）：{last_reason}，已重试 "
                            f"{self.cfg.max_attempts} 次。建议 {_estimate_retry_after(self.cfg)} 秒后再试。",
                            blocked=True,
                            retry_after_seconds=_estimate_retry_after(self.cfg),
                        )
                    raise WeixinSearchError(f"搜狗微信搜索上游异常：{last_reason}")

                if is_anti_spider(body, final_url):
                    last_reason = "命中反爬拦截页或空响应"
                    if attempt < self.cfg.max_attempts:
                        self._sleep_before_retry(attempt)
                        continue
                    raise WeixinSearchError(
                        f"搜狗微信搜索被反爬拦截（并非没有搜索结果）：{last_reason}，已重试 "
                        f"{self.cfg.max_attempts} 次。建议 {_estimate_retry_after(self.cfg)} 秒后再试。",
                        blocked=True,
                        retry_after_seconds=_estimate_retry_after(self.cfg),
                    )

                # 新结构（2026-12 iweixin result-card）：直链即真实链接，单页即全部结果
                if IWEIXIN_CARD_RE.search(body):
                    raw_rows = extract_iweixin_results(body)
                    rows = self._map_iweixin_rows(raw_rows, page)
                    if not raw_rows:
                        logger.warning("页面含 iweixin 结果卡但解析出 0 行，搜狗页面结构可能已调整")
                    return {"rows": rows, "single_page": True}

                # 旧结构回退：news-list + 跳转链接解析
                old_rows = extract_old_results(body)
                if not old_rows:
                    return {"rows": [], "single_page": True}
                rows = self._resolve_old_rows(session, old_rows, page, final_url)
                return {"rows": rows, "single_page": False}
            finally:
                try:
                    session.close()
                except Exception:
                    pass
        raise WeixinSearchError(f"搜狗微信搜索失败：{last_reason or '未知错误'}")

    def _map_iweixin_rows(self, raw_rows: List[Dict[str, str]], page: int) -> List[Dict[str, str]]:
        rows: List[Dict[str, str]] = []
        for raw in raw_rows:
            link = normalize_weixin_article_url(raw.get("link", ""))
            if not link:
                # 异常链接（非 mp.weixin.qq.com）直接丢弃，避免把不可信域带出
                continue
            rows.append(
                {
                    "title": raw.get("title", ""),
                    "link": link,
                    "real_url": link,
                    "publish_time": raw.get("publish_time", ""),
                    "account": raw.get("account", ""),
                    "snippet": raw.get("snippet", ""),
                    "page": str(page),
                }
            )
        return rows

    def _resolve_old_rows(
        self, session: requests.Session, raw_rows: List[Dict[str, str]], page: int, referer: str
    ) -> List[Dict[str, str]]:
        rows: List[Dict[str, str]] = []
        for idx, raw in enumerate(raw_rows):
            if idx > 0:
                self._jitter_sleep(*self.cfg.link_delay)
            link = absolutize_link(raw.get("link", ""))
            if not link:
                continue
            real_url = ""
            if (urlparse(link).hostname or "").lower() == WEIXIN_ARTICLE_HOST:
                real_url = normalize_weixin_article_url(link) or ""
            else:
                real_url = self._resolve_sogou_link(session, link, referer)
            rows.append(
                {
                    "title": raw.get("title", ""),
                    "link": link,
                    "real_url": real_url,
                    "publish_time": raw.get("publish_time", ""),
                    "account": raw.get("account", ""),
                    "snippet": raw.get("snippet", ""),
                    "page": str(page),
                }
            )
        return rows

    def _resolve_sogou_link(self, session: requests.Session, link: str, referer: str) -> str:
        try:
            resp = session.get(
                link,
                headers=browser_headers(self.cfg, referer),
                timeout=self.cfg.timeout,
                allow_redirects=True,
            )
        except requests.RequestException:
            return ""
        if resp.status_code != 200:
            return ""
        body = resp.content.decode("utf-8", "replace")
        if is_anti_spider(body, resp.url or ""):
            return ""
        real = extract_real_url(body)
        return normalize_weixin_article_url(real) or ""

    def search(self, query: str, page: int = DEFAULT_PAGE) -> List[Dict[str, str]]:
        """单页搜索（对外工具 weixin_search）。"""
        return self.search_page(query, page)["rows"]

    def search_all(self, query: str, max_pages: int = DEFAULT_MAX_PAGES) -> List[Dict[str, str]]:
        """自动翻页聚合（对外工具 weixin_search_all）。新版搜狗单页即全部结果，会自动停止。"""
        limit = max(1, min(int(max_pages or DEFAULT_MAX_PAGES), self.cfg.max_pages, MAX_PAGES_HARD))
        all_rows: List[Dict[str, str]] = []
        seen = set()
        for page in range(1, limit + 1):
            try:
                result = self.search_page(query, page)
            except WeixinSearchError:
                if page == 1:
                    raise
                logger.warning("第 %s 页搜索失败，返回已获取的前 %s 页结果", page, page - 1)
                break
            for row in result["rows"]:
                key = row.get("real_url") or row.get("link") or (row.get("title"), row.get("publish_time"))
                if key in seen:
                    continue
                seen.add(key)
                all_rows.append(row)
            if result["single_page"] or not result["rows"]:
                break
            if page < limit:
                self._jitter_sleep(*self.cfg.page_delay)
        return all_rows

    # -- 正文 --------------------------------------------------

    def _cache_get(self, url: str) -> Optional[str]:
        with self._cache_lock:
            if url in self._article_cache:
                self._article_cache.move_to_end(url)
                return self._article_cache[url]
        return None

    def _cache_put(self, url: str, text: str) -> None:
        if self.cfg.article_cache_size <= 0:
            return
        with self._cache_lock:
            self._article_cache[url] = text
            self._article_cache.move_to_end(url)
            while len(self._article_cache) > self.cfg.article_cache_size:
                self._article_cache.popitem(last=False)

    def article(self, real_url: str, referer: Optional[str] = None) -> str:
        """获取公众号文章正文纯文本；失败返回以「获取文章内容失败:」开头的说明。"""
        normalized = normalize_weixin_article_url(real_url)
        if not normalized:
            return f"{ARTICLE_FAILURE_PREFIX} 未拿到有效的微信公众号文章链接（需为 mp.weixin.qq.com 链接）"
        cached = self._cache_get(normalized)
        if cached is not None:
            return cached

        headers = browser_headers(self.cfg, referer or WEIXIN_HOME_URL)
        last_failure = "未知错误"
        for attempt in range(1, 3):
            session = self._session_factory()
            try:
                try:
                    resp = session.get(normalized, headers=headers, timeout=self.cfg.timeout)
                except requests.RequestException as exc:
                    last_failure = f"网络错误: {exc}"
                    if attempt == 1:
                        self._jitter_sleep(1.5, 2.5)
                        continue
                    return f"{ARTICLE_FAILURE_PREFIX} {last_failure}"

                if resp.status_code != 200:
                    last_failure = f"HTTP 状态码 {resp.status_code}"
                    if attempt == 1 and (resp.status_code == 429 or resp.status_code >= 500):
                        self._jitter_sleep(1.5, 2.5)
                        continue
                    return f"{ARTICLE_FAILURE_PREFIX} {last_failure}"

                body = resp.content.decode("utf-8", "replace")
                final_url = resp.url or ""
                if is_weixin_verify_page(body, final_url):
                    return (
                        f"{ARTICLE_FAILURE_PREFIX} 微信要求环境验证：请在浏览器中打开该链接完成验证后再访问"
                        "（云服务器 IP 常见触发，属微信侧限制；文章标题/摘要/链接仍可从搜索结果获取）"
                    )
                if is_expired_signature_page(body):
                    return (
                        f"{ARTICLE_FAILURE_PREFIX} 文章链接签名无效或已过期：请重新搜索获取新的文章链接后再抓取正文"
                    )
                text = extract_article_text(body)
                if not text:
                    return f"{ARTICLE_FAILURE_PREFIX} 未能解析到正文内容"
                self._cache_put(normalized, text)
                return text
            finally:
                try:
                    session.close()
                except Exception:
                    pass
        return f"{ARTICLE_FAILURE_PREFIX} {last_failure}"


_default_client: Optional[WeixinClient] = None
_default_lock = threading.Lock()


def get_client() -> WeixinClient:
    global _default_client
    with _default_lock:
        if _default_client is None:
            _default_client = WeixinClient()
        return _default_client
