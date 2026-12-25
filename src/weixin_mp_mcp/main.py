"""MCP 服务入口：微信公众号内容搜索（搜狗微信 2026-12 改版适配版）。

工具：
- weixin_search(query, page)        单页搜索
- weixin_search_all(query, max_pages) 自动翻页聚合（新版单页即全部结果）
- get_weixin_article_content(real_url, referer) 抓取文章正文

传输：
  uvx --from weixin-mp-mcp weixin-mp-mcp --transport stdio
  weixin-mp-mcp --transport http --port 8809
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from typing import Annotated, Dict, List, Optional

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from .sogou import WeixinSearchError, get_client

logging.basicConfig(
    stream=sys.stderr,
    level=os.environ.get("WEIXIN_MCP_LOG_LEVEL", "INFO"),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("weixin_mp_mcp")

mcp = FastMCP(
    "微信公众号内容获取",
    instructions=(
        "搜索微信公众号文章并获取正文。结果字段：title(标题)、link/real_url(文章链接)、"
        "publish_time(发布日期)、account(公众号名称)、snippet(摘要)、page(页码)。"
        "若返回错误提示被反爬拦截，表示不是没有结果，请稍后重试。"
    ),
)


def _raise_tool_error(exc: WeixinSearchError) -> None:
    suffix = ""
    if exc.retry_after_seconds:
        suffix = f"（建议 {exc.retry_after_seconds} 秒后再试）"
    raise ToolError(f"{exc}{suffix}")


@mcp.tool
def weixin_search(
    query: Annotated[str, "搜索关键词（疾病名、指南名、公众号关注主题等）"],
    page: Annotated[int, "页码，默认1；搜狗 2026-12 改版后单页即全部结果，翻页通常返回相同内容"] = 1,
) -> List[Dict[str, str]]:
    """在搜狗微信搜索中搜索指定关键词，返回单页微信公众号文章列表。

    Returns:
        每项包含 title, link, real_url, publish_time, account, snippet, page。
        被搜狗反爬拦截或请求失败时抛出错误（不会用空列表伪装成无结果）。
    """
    try:
        return get_client().search(query, page)
    except WeixinSearchError as exc:
        _raise_tool_error(exc)


@mcp.tool
def weixin_search_all(
    query: Annotated[str, "搜索关键词"],
    max_pages: Annotated[int, "最大页数，默认10；新版搜狗单页即全部结果，会自动提前停止"] = 10,
) -> List[Dict[str, str]]:
    """搜索所有页面的微信公众号文章（自动翻页并去重）。

    Returns:
        聚合后的结果列表，字段同 weixin_search。
    """
    try:
        return get_client().search_all(query, max_pages)
    except WeixinSearchError as exc:
        _raise_tool_error(exc)


@mcp.tool
def get_weixin_article_content(
    real_url: Annotated[str, "微信公众号文章链接（mp.weixin.qq.com，来自 weixin_search 的 real_url/link）"],
    referer: Annotated[Optional[str], "可选，请求来源（通常留空即可）"] = None,
) -> str:
    """获取微信公众号文章正文纯文本。

    Returns:
        正文纯文本；失败时返回以「获取文章内容失败:」开头的说明
        （如微信要求环境验证、签名链接过期、未能解析正文）。
    """
    return get_client().article(real_url, referer or None)


def _parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="微信公众号内容获取 MCP 服务")
    parser.add_argument(
        "--transport",
        type=str,
        default=os.environ.get("WEIXIN_MCP_TRANSPORT", "http"),
        choices=["stdio", "http", "streamable-http", "sse"],
        help="传输方式：stdio / http(=streamable-http) / sse，默认 http",
    )
    parser.add_argument("--host", type=str, default=os.environ.get("WEIXIN_MCP_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT") or os.environ.get("WEIXIN_MCP_PORT") or "8809"),
    )
    return parser.parse_args(argv)


def app(argv: Optional[List[str]] = None) -> None:
    args = _parse_args(argv)
    transport = "http" if args.transport == "streamable-http" else args.transport
    try:
        if transport == "stdio":
            try:
                for stream in (sys.stdin, sys.stdout, sys.stderr):
                    reconfigure = getattr(stream, "reconfigure", None)
                    if reconfigure is not None:
                        reconfigure(encoding="utf-8")
            except Exception:
                pass
            logger.info("weixin-mp-mcp starting (stdio)")
            mcp.run(transport="stdio", show_banner=False)
        else:
            logger.info("weixin-mp-mcp starting (%s) on %s:%s", transport, args.host, args.port)
            mcp.run(transport=transport, host=args.host, port=args.port, show_banner=False)
    except KeyboardInterrupt:
        logger.info("Server stopped by user")
    except Exception as exc:  # noqa: BLE001
        logger.error("Error running server: %s", exc)
        sys.exit(1)


if __name__ == "__main__":
    app()
