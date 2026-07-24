from __future__ import annotations

import logging
from typing import Annotated, Any

from fastmcp import FastMCP

from .config import Settings
from .firecrawl import FetchError, FirecrawlProvider
from .models import search_results_to_payload
from .provider import GrokSearchProvider, UpstreamError

logger = logging.getLogger("uvicorn.error")


_VALID_SEARCH_MODES = {"balanced", "realtime", "social", "unrestricted"}


def _mode_instructions(query: str, count: int, mode: str) -> str:
    """Express `search_mode` as a soft hint inside the existing JSON contract.

    We do not alter the model's server-side web_search tool options; instead the
    mode biases the system instructions. `balanced` is the default; the others
    add a short qualifier. This keeps a single contract for /search and MCP.
    """
    base = (
        "Use the web search tool to find current, relevant sources for the query.\n"
        "Return only valid JSON (no markdown) in this exact shape:\n"
        '{"results":[{"url":"https://...","title":"...","content":"short factual snippet"}]}\n'
        f"Return as many results as requested, up to {count}. Use one or more web searches as needed.\n"
        "Prioritize official sites, primary sources, reputable publications, and subject-matter sources.\n"
        "Every result must have an absolute URL. Include all relevant source types, including social platforms when useful.\n"
        "Do not include an answer outside the JSON object."
    )
    hint = ""
    if mode == "realtime":
        hint = " Focus on the most recent information and mark time-sensitive results."
    elif mode == "social":
        hint = " Include posts from social platforms (X, Reddit, forums) when they are primary sources."
    elif mode == "unrestricted":
        hint = " Do not avoid any site because of its type; include any source that is directly relevant."
    return base + hint + f"\nQuery: {query}"


def build_mcp_server(settings: Settings | None = None) -> FastMCP:
    """Build the FastMCP server with web_search, web_fetch and optional web_research.

    The server is built once at app startup so tool registration reflects the
    `MCP_ENABLED`, `MCP_RESEARCH_ENABLED` and Firecrawl configuration. Handlers
    resolve settings per request through `Settings.from_env()` to stay
    consistent with the rest of the ASGI app.
    """
    if settings is None:
        settings = Settings.from_env()
    mcp = FastMCP("grok-search")

    @mcp.tool(
        name="web_search",
        description=(
            "Discover web pages relevant to a query using Grok server-side web search. "
            "Returns a structured list of sources (url, title, snippet, source_type). "
            "Does not return full page text; call web_fetch for the original content of "
            "the sources you want to inspect."
        ),
    )
    async def web_search(
        query: Annotated[str, "The search question. Keep it self-contained and specific."],
        max_results: Annotated[int, "Maximum number of results to return. The server enforces a global cap."] = 10,
        search_mode: Annotated[str, "One of: balanced, realtime, social, unrestricted. Defaults to balanced."] = "balanced",
    ) -> dict[str, Any]:
        s = Settings.from_env()
        mode = (search_mode or "balanced").strip().lower()
        if mode not in _VALID_SEARCH_MODES:
            raise ValueError(f"search_mode must be one of {sorted(_VALID_SEARCH_MODES)}")
        count = max(1, min(int(max_results), s.max_results))
        try:
            results = await GrokSearchProvider(s).search(query, count, instructions=_mode_instructions(query, count, mode))
        except UpstreamError as exc:
            return {"query": query, "results": [], "error": str(exc), "status_code": exc.status_code}
        return search_results_to_payload(query, results)

    @mcp.tool(
        name="web_fetch",
        description=(
            "Fetch the original Markdown content of one or more already-known URLs via Firecrawl. "
            "Use this after web_search to read the full text of the sources you want to verify or quote. "
            "Does not summarize: the page text is returned as-is (truncated to the server's char limit). "
            "Per-URL failures are returned inline so partial success is preserved."
        ),
    )
    async def web_fetch(
        urls: Annotated[list[str], "One or more public HTTP/HTTPS URLs. The server caps the count."],
        question: Annotated[str, "Optional reading goal. Not used to generate an answer; kept for context."] = "",
        max_chars: Annotated[int, "Optional per-page character cap. Cannot exceed the server limit."] = 0,
    ) -> dict[str, Any]:
        s = Settings.from_env()
        provider = FirecrawlProvider(s)
        if isinstance(urls, str):
            urls = [urls]
        if not isinstance(urls, list) or not urls:
            return {"pages": [], "error": "urls must be a non-empty list"}
        try:
            pages = await provider.fetch(urls, max_chars_override=max_chars or None)
        except FetchError as exc:
            return {"pages": [], "error": str(exc), "status_code": exc.status_code}
        return {"pages": [p.to_dict() for p in pages]}

    if settings.mcp_research_enabled:

        @mcp.tool(
            name="web_research",
            description=(
                "Optional shortcut: let Grok search, browse and synthesize an answer with citations. "
                "The returned 'answer' is a second-hand synthesis; call web_fetch to inspect original text. "
                "'limitations' lists missing pieces (no answer, no sources, etc.)."
            ),
        )
        async def web_research(
            query: Annotated[str, "The question to research."],
            max_results: Annotated[int, "Maximum number of sources to include."] = 10,
        ) -> dict[str, Any]:
            s = Settings.from_env()
            count = max(1, min(int(max_results), s.max_results))
            try:
                return await GrokSearchProvider(s).research(query, count)
            except UpstreamError as exc:
                return {"query": query, "answer": "", "sources": [], "limitations": [str(exc)], "status_code": exc.status_code}

    return mcp
