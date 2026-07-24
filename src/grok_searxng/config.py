import os
from dataclasses import dataclass


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer") from exc


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, str(default)).strip().lower()
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    grok_base_url: str
    grok_api_key: str
    grok_model: str
    grok_api_mode: str
    grok_search_tool_type: str
    api_key: str
    request_timeout: int
    upstream_retry_attempts: int
    max_results: int
    max_results_per_domain: int
    search_max_uses: int
    log_level: str
    # MCP and Firecrawl configuration (next phase). Defaults keep /search
    # behavior unchanged and require explicit opt-in for fetch.
    mcp_enabled: bool
    mcp_research_enabled: bool
    firecrawl_api_key: str
    firecrawl_base_url: str
    firecrawl_timeout: int
    firecrawl_retry_attempts: int
    fetch_max_urls: int
    fetch_max_chars: int

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            grok_base_url=os.getenv("GROK_BASE_URL", "https://api.x.ai/v1").rstrip("/"),
            grok_api_key=os.getenv("GROK_API_KEY", ""),
            grok_model=os.getenv("GROK_MODEL", "grok-4"),
            grok_api_mode=os.getenv("GROK_API_MODE", "responses").lower(),
            grok_search_tool_type=os.getenv("GROK_SEARCH_TOOL_TYPE", "web_search"),
            api_key=os.getenv("API_KEY", ""),
            request_timeout=_int("REQUEST_TIMEOUT", 240),
            upstream_retry_attempts=_int("UPSTREAM_RETRY_ATTEMPTS", 3),
            max_results=_int("MAX_RESULTS", 10),
            max_results_per_domain=_int("MAX_RESULTS_PER_DOMAIN", 3),
            search_max_uses=_int("SEARCH_MAX_USES", 1),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            mcp_enabled=_bool("MCP_ENABLED", True),
            mcp_research_enabled=_bool("MCP_RESEARCH_ENABLED", False),
            firecrawl_api_key=os.getenv("FIRECRAWL_API_KEY", ""),
            firecrawl_base_url=os.getenv("FIRECRAWL_BASE_URL", "https://api.firecrawl.dev").rstrip("/"),
            firecrawl_timeout=_int("FIRECRAWL_TIMEOUT", 60),
            firecrawl_retry_attempts=_int("FIRECRAWL_RETRY_ATTEMPTS", 2),
            fetch_max_urls=_int("FETCH_MAX_URLS", 5),
            fetch_max_chars=_int("FETCH_MAX_CHARS", 40000),
        )
