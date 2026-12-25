import unittest
from pathlib import Path

from weixin_mp_mcp import parse

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class IweixinParseTests(unittest.TestCase):
    def test_extract_iweixin_results(self):
        rows = parse.extract_iweixin_results(fixture("iweixin-search-page.html"))
        self.assertEqual(len(rows), 3)

        first = rows[0]
        self.assertEqual(first["title"], "测试公众号搜索改版适配指南")  # <em> 标签剥离
        self.assertEqual(first["account"], "测试账号甲")
        self.assertEqual(first["publish_time"], "2026-05-06")
        self.assertIn("搜狗微信搜索已整站改版", first["snippet"])
        # href 中的 &amp; 必须解码
        self.assertIn("&timestamp=", first["link"])
        self.assertNotIn("&amp;", first["link"])
        self.assertTrue(first["link"].startswith("http://mp.weixin.qq.com/s?"))

        second = rows[1]
        self.assertEqual(second["title"], '第二篇"引用"标题样例')
        self.assertEqual(second["account"], "测试账号乙")
        self.assertEqual(second["publish_time"], "2026-05-05")

        third = rows[2]
        self.assertEqual(third["snippet"], "")
        self.assertEqual(third["account"], "测试账号丙")
        self.assertEqual(third["publish_time"], "2026-05-04")


class OldStructureParseTests(unittest.TestCase):
    def test_extract_old_results_regions(self):
        rows = parse.extract_old_results(fixture("search-page.html"))
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["title"], "公众号测试文章标题一 & 特辑")
        self.assertEqual(rows[0]["account"], "测试公众号A")
        self.assertEqual(rows[0]["publish_time"], "2024-01-01")
        self.assertEqual(rows[0]["link"], "/link?url=abc123")

        self.assertEqual(rows[1]["title"], "测试文章标题二<完整版>")
        self.assertEqual(rows[1]["publish_time"], "2024-02-15")
        self.assertEqual(rows[1]["link"], "https://weixin.sogou.com/link?url=def456")

        self.assertEqual(rows[2]["title"], "测试文章标题三 完")
        self.assertEqual(rows[2]["publish_time"], "2024-03-20")

    def test_normalize_publish_time_timeconvert(self):
        self.assertEqual(parse.normalize_publish_time("document.write(timeConvert('1788797730'))"), "2026-09-08")
        self.assertEqual(parse.normalize_publish_time("2024-01-01"), "2024-01-01")


class AntiSpiderTests(unittest.TestCase):
    def test_normal_iweixin_page_not_antispider(self):
        body = fixture("iweixin-search-page.html")
        self.assertFalse(parse.is_anti_spider(body, "https://www.sogou.com/iweixin?tab=weixin_vertical"))

    def test_antispider_fixture_detected(self):
        body = fixture("search-page-antispider.html")
        self.assertTrue(parse.is_anti_spider(body, "https://weixin.sogou.com/antispider/"))

    def test_empty_body_is_soft_block(self):
        self.assertTrue(parse.is_anti_spider("", "https://www.sogou.com/iweixin?x=1"))

    def test_normal_old_page_not_antispider(self):
        self.assertFalse(parse.is_anti_spider(fixture("search-page.html"), "https://weixin.sogou.com/weixin"))


class LinkTests(unittest.TestCase):
    def test_absolutize_link(self):
        self.assertEqual(parse.absolutize_link("/link?url=abc"), "https://weixin.sogou.com/link?url=abc")
        self.assertEqual(
            parse.absolutize_link("https://weixin.sogou.com/link?url=x"),
            "https://weixin.sogou.com/link?url=x",
        )
        self.assertEqual(parse.absolutize_link("https://evil.com/x"), "")
        self.assertEqual(parse.absolutize_link("https://weixin.sogou.com.evil.com/x"), "")
        self.assertEqual(parse.absolutize_link(".evil.com/x"), "")

    def test_normalize_weixin_article_url(self):
        self.assertEqual(
            parse.normalize_weixin_article_url("http://mp.weixin.qq.com/s?src=11&x=1"),
            "https://mp.weixin.qq.com/s?src=11&x=1",
        )
        self.assertEqual(
            parse.normalize_weixin_article_url("https://mp.weixin.qq.com/s?__biz=abc"),
            "https://mp.weixin.qq.com/s?__biz=abc",
        )
        self.assertIsNone(parse.normalize_weixin_article_url("https://evil.com/s"))
        self.assertIsNone(parse.normalize_weixin_article_url("http://mp.weixin.qq.com.evil.com/s"))
        self.assertIsNone(parse.normalize_weixin_article_url(""))

    def test_extract_real_url(self):
        url = parse.extract_real_url(fixture("link-redirect-full.html"))
        self.assertEqual(url, "https://mp.weixin.qq.com/s?src=11&timestamp=1787792205&ver=6929&signature=abc123def456")

    def test_weixin_verify_and_expired_pages(self):
        self.assertTrue(
            parse.is_weixin_verify_page("<html>当前环境异常</html>", "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha")
        )
        self.assertTrue(parse.is_weixin_verify_page('<script src=".../secitptpage/verify.html"></script>'))
        self.assertFalse(parse.is_weixin_verify_page(fixture("article.html")))
        self.assertTrue(parse.is_expired_signature_page('<h2 class="weui-msg__title">参数错误</h2>'))
        self.assertFalse(parse.is_expired_signature_page(fixture("article.html")))


class ArticleTextTests(unittest.TestCase):
    def test_extract_article_text(self):
        text = parse.extract_article_text(fixture("article.html"))
        lines = text.split("\n")
        self.assertEqual(
            lines,
            [
                "第一段 加粗内容 结束。",
                "第二段包含 “引号” 与 — 破折号。",
                "嵌套小节内容 测试。",
                "换行",
                "之后的内容",
                "列表项一",
                "列表项二",
            ],
        )
        self.assertNotIn("tracking pixel", text)
        self.assertNotIn("<", text)

    def test_no_content_container(self):
        self.assertEqual(parse.extract_article_text("<html><body>hi</body></html>"), "")


if __name__ == "__main__":
    unittest.main()
