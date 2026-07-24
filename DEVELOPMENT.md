# 开发

## 架构

```text
LobeHub / Open WebUI
        │  SearXNG JSON
        ▼
FastAPI adapter (`/search`)
        │  Responses API + `web_search`
        ▼
Grok/xAI-compatible relay
```

`provider.py` 以模型最终输出的 JSON 作为主契约：Grok 在服务端搜索/浏览后，返回 URL、标题和短摘要。若兼容中转没有保留该 JSON，才尝试读取 Responses 的 `web_search_call.action.sources` 和 URL citations。所有上游请求时间和结果数量会写入容器日志。`provider.search` 给 `/search` 和 MCP `web_search` 共用；`provider.research` 只给可选的 MCP `web_research` 用，返回 answer + sources + limitations。

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q
```

测试完全离线：它们使用 `httpx.MockTransport` 模拟 Grok 中转站，不需要真实密钥。

本地运行：

```bash
cp .env.example .env
set -a && source .env && set +a
.venv/bin/python -m grok_searxng
```

## 测试范围

- 模型 JSON 的主结果解析与域名去重
- 无 JSON 时的原生 Responses sources/citations 兜底
- SearXNG JSON 输出形状
- LobeHub 把 `/search` 拼进 `api_key` 查询值时的鉴权兼容
- `/search` 与 `/mcp` 的 API_KEY 鉴权（Bearer / X-API-Key / 查询参数）
- Firecrawl 成功、超时、5xx、部分成功、无 key
- Markdown 字符上限与 `truncated`
- 非 HTTP URL、私网 URL 被拒绝
- MCP `web_search` 与 `web_fetch` 的工具发现与调用
- `web_research` 开关控制工具是否暴露

## MCP + Firecrawl

目标是在现有 FastAPI 应用和 Docker 镜像内加入 MCP，不另起第二个容器，也不改变
现有 `/search` 行为：

```text
                           ┌─ GET/POST /search ── SearXNG JSON
Client ── reverse proxy ───┤
                           └─ POST /mcp ── web_search / web_fetch / web_research
                                           │           │
                                           ▼           ▼
                                     Grok relay   Firecrawl API
```

`/mcp` 使用 Streamable HTTP MCP（FastMCP `stateless_http=True`），每个请求
独立会话，客户端无需 `Mcp-Session-Id`。父 ASGI 应用的 lifespan 合并了
FastMCP 的 lifespan，保证会话管理器在请求到达前初始化。

模块分工：

- `auth.py`：共享 `require_api_key` / `verify_access`。`/search` 接受 Bearer、
  `X-API-Key` 以及 LobeHub `api_key` 查询参数兼容；`/mcp` 只接受请求头。
- `models.py`：`SearchResult`、`FetchPage` 与 payload 构造。
- `provider.py`：`GrokSearchProvider` 暴露 `search`（JSON 主契约 + 原生来源兜底）
  与 `research`（可选，给 `web_research` 用，返回 answer + sources + limitations）。
- `firecrawl.py`：`FirecrawlProvider`，异步 scrape、并发信号量、按 URL 独立错误、
  `FETCH_MAX_CHARS` 裁剪与 `truncated` 标记、SSRF 防护（仅 HTTP/HTTPS、拒绝解析到
  私网/回环的地址、httpx request hook 拦截重定向到私网）。
- `mcp_server.py`：`build_mcp_server(settings)` 注册 `web_search`、`web_fetch`，
  当 `MCP_RESEARCH_ENABLED=true` 时再注册 `web_research`。
- `app.py`：`_mount_mcp` 在 `MCP_ENABLED` 时把 FastMCP 的 `http_app(path="/", ...)`
  挂载到 `/mcp`，外层包一层按请求解析 `Settings.from_env()` 的鉴权 ASGI 包装。

实现边界：

- `/search` 与 `/mcp` 共用一个客户端访问密钥 `API_KEY` 和日志体系。
- `GROK_API_KEY` 只访问 Grok 中转；`FIRECRAWL_API_KEY` 只访问 Firecrawl；
  `API_KEY` 只保护本服务入口。三个 key 不能混用。
- 搜索成功后不自动 fetch。由宿主 Agent 决定读取哪些来源、搜索多少轮。
- Firecrawl 单页失败不让整批失败；成功页面照常返回，失败页面给可操作的错误。
- 控制单次 URL 数、单页正文长度，避免 MCP 结果污染上下文。
- 不实现 Tavily、站点 map/crawl、来源缓存、搜索计划工具或回答缓存。

测试：

```bash
.venv/bin/pytest -q
```

测试离线覆盖：模型 JSON 与原生来源解析、SearXNG 输出形状、LobeHub
`/search` 拼接鉴权、`/mcp` 鉴权、Firecrawl 成功/超时/限流/部分成功/无 key、
Markdown 截断与 `truncated`、非 HTTP 与私网 URL 拒绝、`web_search` 调用
Grok、`web_research` 开关控制工具暴露。

完整设计：
[`docs/superpowers/specs/2026-07-24-grok-search-mcp-firecrawl-design.md`](docs/superpowers/specs/2026-07-24-grok-search-mcp-firecrawl-design.md)。
