# Grok Search MCP + Firecrawl 设计

## 目标

在当前 `grok-searxng` 项目内增加 MCP 能力。最终只需要构建和运行一个 Docker
容器，同时服务两类客户端：

- 通过 `/search` 使用 SearXNG JSON 的 LobeHub、Open WebUI。
- 通过 `/mcp` 使用搜索与网页读取工具的 MCP Agent。

镜像继续由 Docker Compose 在服务器本地构建，不推送到镜像仓库。现有
SearXNG 接口、鉴权兼容和部署地址保持不变。

## 为什么 MCP 需要独立 fetch

xAI `web_search` 将搜索和浏览放在 Grok 的服务端执行，但 API 通常只返回模型
文本、引用和有限的 source 信息，不会把 Grok 看到的完整网页内容无损交给宿主
Agent。

如果 MCP 只返回 Grok 的完整回答，宿主 Agent 只能阅读二手总结，无法自行检查
原文、发现遗漏或比较来源。因此 MCP 的默认路径必须把“发现来源”和“读取原文”
拆开：

```text
web_search → Agent 选择来源 → web_fetch → Agent 基于原文回答
```

Firecrawl 负责第二步。它不是每次搜索的自动兜底，也不参与 SearXNG `/search`。

## 总体架构

同一个 FastAPI/ASGI 进程挂载 SearXNG 路由和 Streamable HTTP MCP：

```text
                                    ┌─ Grok/xAI-compatible relay
                                    │
Client ── API_KEY ── ASGI app ─────┼─ /search
                    │               │
                    └─ /mcp ────────┤─ web_search
                                    ├─ web_research
                                    └─ web_fetch ── Firecrawl API
```

共享模块：

- `GrokProvider`：现有 Responses API、重试、计时、来源规范化。
- `FirecrawlProvider`：新增异步 scrape 客户端、批量控制、正文裁剪。
- `Auth`：统一解析 Bearer、`X-API-Key`；仅 `/search` 保留 LobeHub 查询参数兼容。
- `Models`：搜索来源、抓取页面、逐项错误和 MCP structured content。

## MCP 工具

### `web_search`

用途：发现与问题相关的网页。

输入：

- `query`：必填搜索问题。
- `max_results`：可选，受服务端上限约束。
- `search_mode`：可选，`balanced`、`realtime`、`social`、`unrestricted`。

输出：

```json
{
  "query": "example",
  "results": [
    {
      "title": "Example",
      "url": "https://example.com",
      "snippet": "Relevant factual summary",
      "source_type": "web"
    }
  ]
}
```

它复用当前 Grok JSON 主契约和原生 citations/sources 兜底。结果包含 X、新闻、
官方网站、论坛和普通网页；服务端不做硬性站点屏蔽。宿主 Agent 自己决定继续
搜索多少轮以及 fetch 哪些结果。

### `web_fetch`

用途：把已知 URL 的原始网页正文交给宿主 Agent。

输入：

- `urls`：一至 `FETCH_MAX_URLS` 个 HTTP/HTTPS URL。
- `question`：可选，说明阅读目标；不触发额外模型回答。
- `max_chars`：可选，不能超过服务端 `FETCH_MAX_CHARS`。

Firecrawl 请求 Markdown 和 metadata。输出按 URL 独立记录，允许部分成功：

```json
{
  "pages": [
    {
      "url": "https://example.com",
      "title": "Example",
      "markdown": "...",
      "metadata": {},
      "truncated": false,
      "error": null
    }
  ]
}
```

对超长页面裁剪正文并设置 `truncated=true`。不在服务端对正文生成摘要，避免
宿主 Agent 再次只能看到二手内容。

### `web_research`

用途：快速获得 Grok 完成的搜索、浏览和带引用回答。

这是可选的快捷工具，不是默认搜索路径。输出必须区分：

- `answer`：Grok 生成的综合回答。
- `sources`：引用来源。
- `limitations`：来源字段缺失、上游未暴露原文等限制。

通过 `MCP_RESEARCH_ENABLED` 控制是否暴露，初始建议默认关闭，避免增加工具数量
和误调用。需要网页端式快速体验时再打开。

## 鉴权和环境变量

入口访问统一使用现有 `API_KEY`：

- MCP 优先接受 `Authorization: Bearer <API_KEY>`。
- 也可接受 `X-API-Key`。
- MCP 不默认把 key 放进 URL。
- `/search` 继续保留 `api_key` 查询参数兼容 LobeHub。

上游使用两个独立 key：

- `GROK_API_KEY`：访问 Grok 中转站。
- `FIRECRAWL_API_KEY`：访问 Firecrawl。

新增配置：

```dotenv
MCP_ENABLED=true
MCP_RESEARCH_ENABLED=false
FIRECRAWL_API_KEY=replace-with-firecrawl-key
FIRECRAWL_BASE_URL=https://api.firecrawl.dev
FIRECRAWL_TIMEOUT=60
FIRECRAWL_RETRY_ATTEMPTS=2
FETCH_MAX_URLS=5
FETCH_MAX_CHARS=40000
```

Firecrawl key 缺失时：

- `/search` 和 MCP `web_search` 仍正常工作。
- `web_fetch` 返回明确的未配置错误。
- 也可以选择启动时不注册 `web_fetch`；实现阶段优先采用“保留工具并给明确错误”，
  便于发现部署配置问题。

## 延迟、失败和安全

- 搜索和 fetch 不自动串联，避免每次查询都承担抓取延迟。
- 批量 fetch 并发执行，但使用信号量限制并发。
- 某个 URL 失败时返回该项错误，其他成功结果不丢失。
- 只允许 HTTP/HTTPS，拒绝 loopback、私网地址和重定向到私网，降低 SSRF 风险。
- 日志记录 request id、工具名、耗时、结果数量和上游状态，不记录 API key 与完整正文。
- Grok 5xx/超时沿用现有重试策略；Firecrawl 使用独立、更短的重试与超时。
- MCP 结构化结果和文本结果保持一致，方便不同客户端消费。

## 测试

全部单元测试离线完成：

- 现有 `/search` 测试全部保留并通过。
- MCP 初始化、工具发现和鉴权。
- `web_search` 与 `/search` 共享 provider，输出字段正确。
- Firecrawl 成功、超时、限流、上游错误和无 key。
- 多 URL 部分成功。
- Markdown 字符上限与 `truncated`。
- 非 HTTP URL、私网 URL、私网重定向被拒绝。
- MCP `web_research` 开关控制工具是否暴露。

部署验证：

1. Compose 在本地构建单个镜像。
2. `/healthz` 正常。
3. 真实 `/search` 返回 SearXNG JSON。
4. MCP Inspector 能列出工具并调用 `web_search`。
5. `web_fetch` 能返回真实公开网页 Markdown。
6. LobeHub/Open WebUI 原有搜索不回归。

## 明日实现范围

包含：

- 同容器 `/mcp`。
- `web_search`、`web_fetch`。
- Firecrawl 云 API 配置。
- 可选 `web_research`。
- Compose、示例环境变量、测试和部署文档。

不包含：

- Firecrawl 自托管服务。
- Tavily、Exa 或其他搜索 provider。
- 自动 crawl/map。
- 自动 search 后 fetch。
- 搜索计划、session/source cache。
- 新镜像仓库或自动推送。
