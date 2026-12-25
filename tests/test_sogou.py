import unittest
from pathlib import Path

from weixin_mp_mcp.sogou import (
    ClientConfig,
    WeixinClient,
    WeixinSearchError,
    build_search_url,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeResponse:
    def __init__(self, status_code=200, body="", url="https://www.sogou.com/iweixin?tab=weixin_vertical"):
        self.status_code = status_code
        self.content = body.encode("utf-8")
        self.url = url
        self.text = body


class FakeSession:
    def __init__(self, transport, routes):
        self.transport = transport
        self.routes = routes
        self.closed = False

    def get(self, url, headers=None, timeout=None, allow_redirects=True):
        self.transport.calls.append({"url": url, "headers": headers or {}})
        for matcher, handler in self.routes:
            if matcher(url):
                return handler(url)
        raise AssertionError(f"unexpected url: {url}")

    def close(self):
        self.closed = True


class FakeTransport:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.session_count = 0

    def factory(self):
        self.session_count += 1
        return FakeSession(self, self.routes)


def fast_config(**kwargs):
    base = dict(max_attempts=3, retry_delay=0.0, page_delay=(0.0, 0.0), link_delay=(0.0, 0.0))
    base.update(kwargs)
    return ClientConfig(**base)


def make_client(routes, **cfg):
    transport = FakeTransport(routes)
    slept = []
    client = WeixinClient(
        fast_config(**cfg),
        session_factory=transport.factory,
        sleep_fn=slept.append,
    )
    return client, transport, slept


class SearchTests(unittest.TestCase):
    def test_iweixin_search_returns_rows(self):
        html = fixture("iweixin-search-page.html")
        client, transport, _ = make_client(
            [
                (lambda u: u == "https://weixin.sogou.com/", lambda u: FakeResponse(200, "<html>home</html>", u)),
                (lambda u: u.startswith("https://weixin.sogou.com/weixin"), lambda u: FakeResponse(200, html)),
            ]
        )
        rows = client.search("高血压 指南")
        self.assertEqual(len(rows), 3)
        first = rows[0]
        self.assertEqual(first["title"], "测试公众号搜索改版适配指南")
        self.assertEqual(first["account"], "测试账号甲")
        self.assertEqual(first["publish_time"], "2026-05-06")
        self.assertEqual(first["page"], "1")
        # 直链统一升级为 https
        self.assertTrue(first["real_url"].startswith("https://mp.weixin.qq.com/s?"))
        self.assertEqual(first["link"], first["real_url"])
        # 先预热首页，再搜索
        self.assertTrue(transport.calls[0]["url"].startswith("https://weixin.sogou.com/"))
        self.assertTrue(transport.calls[1]["url"].startswith("https://weixin.sogou.com/weixin"))
        # 浏览器指纹头
        ua = transport.calls[1]["headers"]["User-Agent"]
        self.assertIn("Chrome/", ua)
        self.assertNotIn("python-requests", ua.lower())
        self.assertEqual(transport.calls[1]["headers"]["Referer"], "https://weixin.sogou.com/")

    def test_antispider_exhausted_raises_not_empty(self):
        html = fixture("search-page-antispider.html")
        client, transport, slept = make_client(
            [
                (lambda u: u == "https://weixin.sogou.com/", lambda u: FakeResponse(200, "<html>home</html>", u)),
                (lambda u: u.startswith("https://weixin.sogou.com/weixin"), lambda u: FakeResponse(200, html)),
            ]
        )
        with self.assertRaises(WeixinSearchError) as ctx:
            client.search("高血压")
        self.assertTrue(ctx.exception.blocked)
        self.assertIn("反爬", str(ctx.exception))
        self.assertIn("并非没有搜索结果", str(ctx.exception))
        # 3 次重试 = 3 个新会话 + 2 次退避等待
        self.assertEqual(transport.session_count, 3)
        self.assertEqual(len(slept), 2)

    def test_empty_body_soft_block_retries_then_raises(self):
        client, transport, _ = make_client(
            [
                (lambda u: u == "https://weixin.sogou.com/", lambda u: FakeResponse(200, "", u)),
                (lambda u: u.startswith("https://weixin.sogou.com/weixin"), lambda u: FakeResponse(200, "")),
            ]
        )
        with self.assertRaises(WeixinSearchError) as ctx:
            client.search("高血压")
        self.assertTrue(ctx.exception.blocked)
        self.assertEqual(transport.session_count, 3)

    def test_blocked_then_success_on_retry(self):
        html = fixture("iweixin-search-page.html")
        state = {"n": 0}

        def handler(u):
            state["n"] += 1
            if state["n"] == 1:  # 第 1 次搜索被拦
                return FakeResponse(200, fixture("search-page-antispider.html"))
            return FakeResponse(200, html)

        client, transport, slept = make_client(
            [
                (lambda u: u == "https://weixin.sogou.com/", lambda u: FakeResponse(200, "<html>home</html>", u)),
                (lambda u: u.startswith("https://weixin.sogou.com/weixin"), handler),
            ]
        )
        rows = client.search("高血压")
        self.assertEqual(len(rows), 3)
        self.assertEqual(transport.session_count, 2)
        self.assertEqual(len(slept), 1)

    def test_http_403_blocking_raises(self):
        client, transport, _ = make_client(
            [
                (lambda u: u == "https://weixin.sogou.com/", lambda u: FakeResponse(200, "<html>home</html>", u)),
                (lambda u: u.startswith("https://weixin.sogou.com/weixin"), lambda u: FakeResponse(403, "forbidden")),
            ]
        )
        with self.assertRaises(WeixinSearchError) as ctx:
            client.search("高血压")
        self.assertTrue(ctx.exception.blocked)
        self.assertEqual(transport.session_count, 3)

    def test_old_structure_resolves_redirect_links(self):
        old_html = fixture("search-page.html")
        redirect_html = fixture("link-redirect-full.html")

        def handler(u):
            if "/link?url=" in u:
                return FakeResponse(200, redirect_html, u)
            return FakeResponse(200, old_html)

        client, transport, _ = make_client(
            [
                (lambda u: u == "https://weixin.sogou.com/", lambda u: FakeResponse(200, "<html>home</html>", u)),
                (lambda u: "weixin.sogou.com" in u, handler),
            ]
        )
        rows = client.search("测试")
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["real_url"], "https://mp.weixin.qq.com/s?src=11&timestamp=1787792205&ver=6929&signature=abc123def456")
        self.assertEqual(rows[0]["link"], "https://weixin.sogou.com/link?url=abc123")

    def test_search_all_stops_after_single_page_iweixin(self):
        html = fixture("iweixin-search-page.html")
        client, transport, _ = make_client(
            [
                (lambda u: u == "https://weixin.sogou.com/", lambda u: FakeResponse(200, "<html>home</html>", u)),
                (lambda u: u.startswith("https://weixin.sogou.com/weixin"), lambda u: FakeResponse(200, html)),
            ]
        )
        rows = client.search_all("高血压", max_pages=10)
        self.assertEqual(len(rows), 3)
        search_calls = [c for c in transport.calls if c["url"].startswith("https://weixin.sogou.com/weixin")]
        self.assertEqual(len(search_calls), 1)

    def test_search_url_encodes_query(self):
        url = build_search_url("高血压 指南", 1)
        self.assertIn("type=2", url)
        self.assertIn("page=1", url)
        self.assertNotIn(" ", url)

    def test_trust_env_default_false(self):
        cfg = fast_config()
        self.assertFalse(cfg.trust_env)


class ArticleTests(unittest.TestCase):
    ARTICLE_URL = "https://mp.weixin.qq.com/s?__biz=abc&mid=1&idx=1&sn=xyz"

    def test_article_returns_text_and_caches(self):
        client, transport, _ = make_client(
            [
                (
                    lambda u: "mp.weixin.qq.com" in u,
                    lambda u: FakeResponse(200, fixture("article.html"), u),
                )
            ]
        )
        text = client.article(self.ARTICLE_URL)
        self.assertIn("第一段 加粗内容 结束。", text)
        self.assertEqual(len(transport.calls), 1)

        again = client.article(self.ARTICLE_URL.replace("https://", "http://"))
        self.assertEqual(again, text)
        self.assertEqual(len(transport.calls), 1)  # 命中缓存

    def test_article_verify_page_reports_clearly(self):
        verify_html = '<html><body><p>当前环境异常</p><script src="/secitptpage/verify.html"></script></body></html>'
        client, _, _ = make_client(
            [
                (
                    lambda u: "mp.weixin.qq.com" in u,
                    lambda u: FakeResponse(200, verify_html, "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=x"),
                )
            ]
        )
        result = client.article(self.ARTICLE_URL)
        self.assertTrue(result.startswith("获取文章内容失败:"))
        self.assertIn("环境验证", result)

    def test_article_expired_signature_reports_clearly(self):
        expired = '<h2 class="weui-msg__title">参数错误</h2>'
        client, _, _ = make_client(
            [(lambda u: "mp.weixin.qq.com" in u, lambda u: FakeResponse(200, expired, u))]
        )
        result = client.article(self.ARTICLE_URL)
        self.assertTrue(result.startswith("获取文章内容失败:"))
        self.assertIn("签名无效或已过期", result)

    def test_article_invalid_url(self):
        client, _, _ = make_client([])
        result = client.article("https://evil.com/s")
        self.assertTrue(result.startswith("获取文章内容失败:"))
        self.assertIn("有效的微信公众号文章链接", result)


if __name__ == "__main__":
    unittest.main()
