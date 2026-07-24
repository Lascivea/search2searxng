from __future__ import annotations

import hmac
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .auth import get_settings, require_api_key
from .config import Settings
from .models import SearchResult
from .provider import GrokSearchProvider, UpstreamError

_mcp_state: dict[str, object] = {}


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Compose the MCP app's lifespan into the parent ASGI app.

    FastMCP's StreamableHTTPSessionManager must be initialized before any
    request reaches `/mcp`. We enter its lifespan here and yield, so the
    task group stays alive for the whole process lifetime.
    """
    mcp_app = _mcp_state.get("app")
    if mcp_app is not None:
        async with mcp_app.lifespan(app):  # type: ignore[arg-type]
            yield
    else:
        yield


app = FastAPI(title="Grok SearXNG Adapter", version="1.0.0", docs_url=None, redoc_url=None, lifespan=_lifespan)


def _response(query: str, results: list[SearchResult]) -> dict:
    return {
        "query": query,
        "number_of_results": len(results),
        "results": [{"url": r.url, "title": r.title, "content": r.content, "engine": "grok", "category": "general", "score": 1.0} for r in results],
        "answers": [], "corrections": [], "infoboxes": [], "suggestions": [], "unresponsive_engines": [],
    }


async def _search(query: str, count: int, settings: Settings) -> dict:
    if not query.strip():
        raise HTTPException(status_code=400, detail="q/query must not be empty")
    if count < 1:
        raise HTTPException(status_code=400, detail="count must be at least 1")
    try:
        results = await GrokSearchProvider(settings).search(query.strip(), min(count, settings.max_results))
    except UpstreamError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    return _response(query, results)


@app.get("/healthz")
async def healthz() -> dict:
    return {"status": "ok"}


@app.get("/search", dependencies=[Depends(require_api_key)])
async def get_search(
    q: Annotated[str, Query(min_length=1)],
    format: str = "json",
    count: int = 10,
    settings: Settings = Depends(get_settings),
) -> JSONResponse:
    if format != "json":
        raise HTTPException(status_code=400, detail="Only format=json is supported")
    return JSONResponse(await _search(q, count, settings))


@app.post("/search", dependencies=[Depends(require_api_key)])
async def post_search(request: Request, settings: Settings = Depends(get_settings)) -> JSONResponse:
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Request body must be JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="Request body must be an object")
    query = body.get("q", body.get("query", ""))
    count = body.get("count", body.get("number_of_results", 10))
    if not isinstance(query, str) or not isinstance(count, int):
        raise HTTPException(status_code=400, detail="q/query must be a string and count must be an integer")
    return JSONResponse(await _search(query, count, settings))


def _mount_mcp(app: FastAPI, settings: Settings) -> None:
    """Mount the Streamable HTTP MCP app at /mcp behind the shared API key.

    MCP accepts Authorization: Bearer <API_KEY> and X-API-Key. Unlike /search
    it does not read the api_key query parameter, because MCP clients should
    use headers. When MCP_ENABLED=false, nothing is mounted and /mcp 404s.

    The API key is resolved per request from Settings.from_env() so changing
    environment variables (or test monkeypatch) takes effect without
    rebuilding the app. We use stateless HTTP transport so each request runs
    in its own session; no Mcp-Session-Id header is required.
    """
    if not settings.mcp_enabled:
        return
    from starlette.requests import Request as StarletteRequest
    from starlette.responses import JSONResponse as StarletteJSONResponse

    from .mcp_server import build_mcp_server

    mcp_app = build_mcp_server(settings).http_app(path="/", transport="streamable-http", stateless_http=True)
    _mcp_state["app"] = mcp_app

    async def auth_mcp(scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await mcp_app(scope, receive, send)
            return
        request = StarletteRequest(scope, receive=receive)
        live = Settings.from_env()
        auth = request.headers.get("authorization")
        x_key = request.headers.get("x-api-key")
        candidate = (x_key or "").strip()
        if auth:
            candidate = candidate or auth.removeprefix("Bearer ").strip()
        if live.api_key and not (candidate and hmac.compare_digest(candidate, live.api_key)):
            response = StarletteJSONResponse(status_code=401, content={"detail": "Invalid API key"})
            await response(scope, receive, send)
            return
        await mcp_app(scope, receive, send)

    app.mount("/mcp", auth_mcp)


_mount_mcp(app, Settings.from_env())
