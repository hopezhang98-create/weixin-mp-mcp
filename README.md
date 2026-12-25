# weixin-mp-mcp · 微信公众号内容搜索 MCP 服务（2026-12 搜狗改版适配版）

> 修复原版 `fancyboi999/weixin_search_mcp` 在 2026-12 搜狗微信整站改版后 **搜索恒返回空结果** 的问题，并改造为适合在 **ModelScope 魔搭 MCP 广场托管部署** 的 STDIO MCP 服务；也支持 Streamable HTTP 自建部署。

## 为什么需要它

- 2026-12 搜狗微信搜索整站改版：`weixin.sogou.com/weixin` 302 到 `www.sogou.com/iweixin`，结果页变成 Next.js/RSC 的 `<article class="result-card">` 卡片，标题链接就是 `mp.weixin.qq.com` 签名直链；旧版解析器（`sogou_vr_11002601_title_*`）一行也解析不出来。
- 旧版在命中反爬时 `return []`，调用方（模型）会把「被拦截」误读成「没有结果」。
- 旧版真链解析写死了 2025-06 的过期 cookie，且默认走环境代理，代理出口 IP 容易被搜狗判为爬虫。

本服务的处理：

1. 适配 iweixin 新结构（保留旧结构回退）；解析标题 / 链接 / 公众号 / 发布日期 / 摘要。
2. 每次尝试新建会话并先访问首页预热；完整现代浏览器请求头；反爬拦截 / HTTP 403/429/503 / 空响应按指数退避重建会话重试（默认 3 次）。
3. **重试耗尽后抛错**（MCP `isError=true`），错误文案明确写出「被反爬拦截（并非没有搜索结果）」与建议等待秒数，绝不静默返回空列表。
4. 默认不走环境代理（`trust_env=False`），可用 `WEIXIN_MCP_TRUST_ENV=1` 恢复。
5. 正文抓取识别微信「环境验证」页与签名失效页，返回可操作的中文提示。

## 工具

| 工具 | 参数 | 返回 |
| --- | --- | --- |
| `weixin_search` | `query`（必填）、`page`（默认 1） | 单页结果列表 |
| `weixin_search_all` | `query`（必填）、`max_pages`（默认 10） | 自动翻页去重聚合；新版搜狗单页即全部结果，自动停止 |
| `get_weixin_article_content` | `real_url`（必填，mp.weixin.qq.com 链接）、`referer`（可选） | 正文纯文本；失败返回「获取文章内容失败: …」说明 |

每条搜索结果的字段：

```json
{
  "title": "中国高血压防治指南(2024年修订版)",
  "link": "https://mp.weixin.qq.com/s?src=11&...",
  "real_url": "https://mp.weixin.qq.com/s?src=11&...",
  "publish_time": "2026-08-05",
  "account": "临城街道社区卫生服务中心",
  "snippet": "来源：省级健康科普资源库 …",
  "page": "1"
}
```

## 配置

### STDIO（ModelScope 托管 / 本地 uvx）

```json
{
  "mcpServers": {
    "weixin_search_mcp": {
      "command": "uvx",
      "args": ["--from", "weixin-mp-mcp", "weixin-mp-mcp", "--transport", "stdio"]
    }
  }
}
```

### Streamable HTTP（自建服务器 / 容器）

```json
{
  "mcpServers": {
    "weixin_search_mcp": {
      "type": "streamable_http",
      "url": "http://127.0.0.1:8809/mcp"
    }
  }
}
```

启动：

```bash
weixin-mp-mcp --transport http --host 0.0.0.0 --port 8809
# 或 Docker
docker build -t weixin-mp-mcp .
docker run -p 8809:8809 weixin-mp-mcp
```

## 环境变量（均可选）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `WEIXIN_MCP_TIMEOUT` | `15` | 单次 HTTP 超时（秒） |
| `WEIXIN_MCP_MAX_ATTEMPTS` | `3` | 搜索最大尝试次数（含首次） |
| `WEIXIN_MCP_RETRY_DELAY` | `2.5` | 退避基数（秒），按 2 倍指数增长 |
| `WEIXIN_MCP_USER_AGENT` | 内置 Chrome/Edge 142 UA | 自定义 UA；覆盖后不再发送配套 Client Hints |
| `WEIXIN_MCP_TRUST_ENV` | `0` | 设为 `1` 时走环境代理（海外环境可能需要） |
| `WEIXIN_MCP_MAX_PAGES` | `10` | `weixin_search_all` 最大页数上限（硬上限 30） |
| `WEIXIN_MCP_ARTICLE_CACHE` | `32` | 正文 LRU 缓存条数，0 禁用 |
| `WEIXIN_MCP_PORT` / `PORT` | `8809` | HTTP 监听端口 |
| `WEIXIN_MCP_TRANSPORT` | `http` | 默认传输方式（`stdio` / `http` / `sse`） |

## 部署到 ModelScope MCP 广场

ModelScope 对 **STDIO 类型**服务提供平台托管（平台用 `uvx` 从 PyPI 安装并运行，再生成 StreamableHTTP/SSE 访问地址）；对 StreamableHTTP/SSE 只做代理，需要你已有公网服务地址。步骤：

1. **发布 PyPI 包**（名字 `weixin-mp-mcp` 当前未被占用；若发布时已被占用，改 `pyproject.toml` 里的 `name` 与本 README 配置块里的两处包名一致）：

   ```bash
   python -m pip install --upgrade build twine
   python -m build
   twine upload dist/*
   ```

2. **推送本目录到 GitHub 仓库**（README 即本文件，含上面的 STDIO 配置块；平台快速创建会解析该配置块，JSON 块内不要写注释）。

3. **在 ModelScope 创建 MCP 服务**：进入「MCP 广场 → 创建 MCP 服务」：
   - 快速创建：填 GitHub 仓库地址，平台自动解析 README 里的 STDIO 配置；
   - 或自定义创建：服务配置选择 STDIO，粘贴上面的 STDIO JSON；然后「部署」生成托管链接（StreamableHTTP / SSE）。
   平台会自动安装、启动并调用 `tools/list` 检测；检测通过后即可在页面获取托管端点（形如 `https://mcp.api-inference.modelscope.net/xxxx/mcp`）。

4. **验证**（在工作区根目录用 mcp-lab 探测）：

   把生成的新端点加进 `mcp-lab/services.json`（`test.tool = "weixin_search"`，`test.args = {"query": "中国高血压防治指南 2025", "page": 1}`）后运行：

   ```bash
   node mcp-lab/probe.mjs --only weixin-search
   ```

   期望：握手成功、3 个工具、冒烟调用返回非空结果数组。

> 若不想发布 PyPI：也可以把本项目部署到任意可公网访问的服务器（Docker / `--transport http`），再在 ModelScope 用「自定义创建 → StreamableHTTP」填写 `https://你的域名/mcp`。

## 已知限制

- **公众号正文抓取受微信侧风控限制**：云服务器 IP 抓取 `mp.weixin.qq.com` 签名直链常被跳到环境验证页（`wappoc_appmsgcaptcha`）。此时工具返回明确的失败说明，不会返回空字符串；搜索结果里的标题、公众号、日期、摘要、链接仍可用于判断与引用线索。
- 搜狗签名直链有时效（数分钟），过期后需重新搜索拿新链接；签名链接本身也绑定请求环境，跨设备打开可能要求验证。
- 搜狗反爬策略会变化；被拦截时服务会明确报错并建议等待重试，不会伪装成「无结果」。
- 微信公众号文章属于二次来源（解读/转载/科普），不是官方指南全文；用于临床决策时请把它当「线索」，引用仍应回到原指南。

## 开发与测试

```bash
python -m venv .venv
.venv/Scripts/pip install -e .      # Windows；Linux/macOS: .venv/bin/pip install -e .
python -m unittest discover -s tests -v
```

- 26 个单元测试全部离线（fixtures 覆盖 iweixin 新结构、旧结构、反爬页、跳转页、文章正文、验证页/过期页、搜索重试与错误语义、正文缓存）。
- 真机冒烟（需要可直连搜狗的网络；工作区自带代理时请确保 `WEIXIN_MCP_TRUST_ENV=0`）：

  ```python
  from weixin_mp_mcp.sogou import WeixinClient
  c = WeixinClient()
  rows = c.search_all("高血压 指南")
  print(len(rows), rows[0]["title"], rows[0]["publish_time"], rows[0]["account"])
  ```

## 许可

MIT
