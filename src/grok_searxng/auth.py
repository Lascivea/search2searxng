from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request

from .config import Settings


def get_settings() -> Settings:
    return Settings.from_env()


def _candidate_keys(request: Request, authorization: str | None, x_api_key: str | None) -> list[str]:
    candidates: list[str] = []
    query_api_key = request.query_params.get("api_key", "")
    # LobeHub appends `/search` to SEARXNG_URL verbatim. When a deployment keeps
    # its key in that URL, the appended path becomes part of the query value
    # (for example `?api_key=secret/search`). Accept that single, deterministic
    # form while continuing to require the real key. This convenience is only
    # meaningful for /search; MCP does not read the query string.
    if query_api_key.endswith("/search"):
        query_api_key = query_api_key.removesuffix("/search")
    candidates.append(x_api_key or "")
    candidates.append(query_api_key)
    if authorization:
        candidates.append(authorization.removeprefix("Bearer ").strip())
    return candidates


def verify_access(settings: Settings, request: Request, authorization: str | None, x_api_key: str | None) -> None:
    if not settings.api_key:
        return
    for candidate in _candidate_keys(request, authorization, x_api_key):
        if candidate and hmac.compare_digest(candidate, settings.api_key):
            return
    raise HTTPException(status_code=401, detail="Invalid API key")


async def require_api_key(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
    x_api_key: Annotated[str | None, Header()] = None,
    settings: Settings = Depends(get_settings),
) -> Settings:
    """Shared dependency used by /search and /mcp.

    Returns the resolved settings so handlers do not need to call Settings.from_env()
    again. MCP only accepts Authorization and X-API-Key headers; the api_key query
    parameter fallback is still honored because verify_access reads it, but the
    MCP path does not advertise or document query-string auth.
    """
    verify_access(settings, request, authorization, x_api_key)
    return settings
