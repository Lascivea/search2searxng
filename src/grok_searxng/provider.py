from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .models import SearchResult


class UpstreamError(RuntimeError):
    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


_INSTRUCTIONS = """Use the web search tool to find current, relevant sources for the query.
Return only valid JSON (no markdown) in this exact shape:
{{"results":[{{"url":"https://...","title":"...","content":"short factual snippet"}}]}}
Return as many results as requested, up to {count}. Use one or more web searches as needed.
Prioritize official sites, primary sources, reputable publications, and subject-matter sources.
Every result must have an absolute URL. Include all relevant source types, including social platforms when useful.
Do not include an answer outside the JSON object."""

# Uvicorn configures this logger at the configured LOG_LEVEL, unlike arbitrary
# module loggers which otherwise default to WARNING inside the container.
logger = logging.getLogger("uvicorn.error")
_RETRYABLE_UPSTREAM_STATUS_CODES = {429, 502, 503}


def _extract_text(data: dict[str, Any], mode: str) -> str:
    if mode == "chat_completions":
        choices = data.get("choices") or []
        if choices:
            content = (choices[0].get("message") or {}).get("content", "")
            if isinstance(content, str):
                return content
        return ""
    if isinstance(data.get("output_text"), str):
        return data["output_text"]
    text: list[str] = []
    for item in data.get("output") or []:
        for part in item.get("content") or []:
            if part.get("type") in {"output_text", "text"} and isinstance(part.get("text"), str):
                text.append(part["text"])
    return "\n".join(text)


def _normalize_results(items: list[dict[str, Any]], count: int, max_per_domain: int) -> list[SearchResult]:
    results: list[SearchResult] = []
    seen: set[str] = set()
    domain_counts: dict[str, int] = {}
    for item in items:
        url = str(item.get("url") or item.get("link") or "").strip()
        if not url.startswith(("https://", "http://")) or url in seen:
            continue
        domain = urlsplit(url).netloc.lower().removeprefix("www.")
        if domain and max_per_domain > 0 and domain_counts.get(domain, 0) >= max_per_domain:
            continue
        seen.add(url)
        if domain:
            domain_counts[domain] = domain_counts.get(domain, 0) + 1
        title = str(item.get("title") or "").strip()
        results.append(SearchResult(
            url=url,
            title=domain if not title or title == url else title,
            content=str(item.get("content") or item.get("snippet") or "Source found by Grok web search.").strip(),
            source_type=str(item.get("source_type") or "web"),
        ))
        if len(results) == count:
            break
    return results


def _extract_native_results(data: dict[str, Any], count: int, max_per_domain: int) -> list[dict[str, str]]:
    """Extract URLs emitted by the built-in web search tool, without model rewriting."""
    candidates: list[dict[str, Any]] = []
    for item in data.get("output") or []:
        if item.get("type") == "web_search_call":
            for source in (item.get("action") or {}).get("sources") or []:
                if isinstance(source, dict):
                    candidates.append(source)
        for part in item.get("content") or []:
            for annotation in part.get("annotations") or []:
                if isinstance(annotation, dict) and annotation.get("type") == "url_citation":
                    candidates.append(annotation)
    return _normalize_results(candidates, count, max_per_domain)


def _parse_results(text: str, count: int, max_per_domain: int) -> list[SearchResult]:
    try:
        start, end = text.find("{"), text.rfind("}")
        raw = json.loads(text[start:end + 1] if start >= 0 and end >= start else text)
    except (json.JSONDecodeError, TypeError) as exc:
        raise UpstreamError("Grok returned no parseable search result JSON") from exc
    items = raw.get("results", []) if isinstance(raw, dict) else []
    return _normalize_results([item for item in items if isinstance(item, dict)], count, max_per_domain)


_RESEARCH_INSTRUCTIONS = """Use the web search tool to research the query and answer it with citations.
Return only valid JSON (no markdown) in this exact shape:
{{"answer":"<a concise factual answer that cites the included sources>","results":[{{"url":"https://...","title":"...","content":"short snippet"}}]}}
The "answer" must be self-contained and reference the listed URLs. Include as many relevant sources as needed, up to {count}.
Do not include any text outside the JSON object."""


class GrokSearchProvider:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._client = client

    async def _call_grok(self, query: str, instructions: str) -> dict[str, Any]:
        """Send one Grok request with the server-side web_search tool attached.

        Returns the raw Responses/Chat JSON. Retries 5xx/429 with backoff and
        converts terminal upstream failures into UpstreamError. Shared by
        `search` (JSON results contract) and `research` (answer + sources).
        """
        if not self.settings.grok_api_key:
            raise UpstreamError("GROK_API_KEY is not configured", 500)
        tool: dict[str, Any] = {"type": self.settings.grok_search_tool_type}
        if self.settings.search_max_uses > 0:
            tool["max_uses"] = self.settings.search_max_uses
        if self.settings.grok_api_mode == "chat_completions":
            endpoint = f"{self.settings.grok_base_url}/chat/completions"
            payload = {
                "model": self.settings.grok_model,
                "messages": [{"role": "system", "content": instructions}, {"role": "user", "content": query}],
                "tools": [tool],
                "temperature": 0,
            }
        elif self.settings.grok_api_mode == "responses":
            endpoint = f"{self.settings.grok_base_url}/responses"
            payload = {"model": self.settings.grok_model, "instructions": instructions, "input": query, "tools": [tool]}
        else:
            raise UpstreamError("GROK_API_MODE must be responses or chat_completions", 500)
        close_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.settings.request_timeout)
        try:
            response: httpx.Response | None = None
            for attempt in range(1, self.settings.upstream_retry_attempts + 1):
                started_at = time.perf_counter()
                response = await client.post(endpoint, headers={"Authorization": f"Bearer {self.settings.grok_api_key}", "Content-Type": "application/json"}, json=payload)
                logger.info(
                    "Grok upstream response status=%s elapsed=%.2fs attempt=%s/%s query=%r",
                    response.status_code,
                    time.perf_counter() - started_at,
                    attempt,
                    self.settings.upstream_retry_attempts,
                    query,
                )
                if response.status_code not in _RETRYABLE_UPSTREAM_STATUS_CODES or attempt == self.settings.upstream_retry_attempts:
                    break
                logger.warning("Grok upstream returned HTTP %s (attempt %s/%s); retrying", response.status_code, attempt, self.settings.upstream_retry_attempts)
                await asyncio.sleep(attempt)
            assert response is not None
            if response.status_code >= 500:
                detail = response.text[:500].replace("\n", " ")
                logger.warning(
                    "Grok upstream failed with HTTP %s after %s attempts; response=%r",
                    response.status_code,
                    self.settings.upstream_retry_attempts,
                    detail,
                )
                raise UpstreamError(
                    "Grok upstream service timed out" if response.status_code == 504 else "Grok upstream service failed",
                    504 if response.status_code == 504 else 502,
                )
            if response.status_code >= 400:
                detail = response.text[:500].replace("\n", " ")
                logger.warning("Grok upstream rejected the request with HTTP %s; response=%r", response.status_code, detail)
                raise UpstreamError(f"Grok upstream rejected the request ({response.status_code})", 502)
            return response.json()
        except httpx.TimeoutException as exc:
            raise UpstreamError("Grok upstream request timed out", 504) from exc
        except httpx.HTTPError as exc:
            raise UpstreamError("Unable to reach Grok upstream", 502) from exc
        finally:
            if close_client:
                await client.aclose()

    async def search(self, query: str, count: int, instructions: str | None = None) -> list[SearchResult]:
        text = instructions or _INSTRUCTIONS.format(count=count)
        data = await self._call_grok(query, text)
        parse_started_at = time.perf_counter()
        try:
            results = _parse_results(
                _extract_text(data, self.settings.grok_api_mode),
                count,
                self.settings.max_results_per_domain,
            )
        except UpstreamError:
            # The reference MCP extracts URLs from the model's final response.
            # Some relays also expose native sources; use them only as a no-cost
            # fallback, never as the primary contract.
            results = _extract_native_results(data, count, self.settings.max_results_per_domain)
            if results:
                logger.warning("Grok returned non-JSON text; recovered %s native sources for query=%r", len(results), query)
            else:
                logger.warning("Grok returned no parseable JSON or sources for query=%r", query)
        logger.info(
            "Grok search returned %s normalized results in %.3fs for query=%r",
            len(results),
            time.perf_counter() - parse_started_at,
            query,
        )
        return results

    async def research(self, query: str, count: int) -> dict[str, Any]:
        """Return a Grok-synthesized answer plus its sources.

        Used only by the optional MCP `web_research` tool. The answer is
        clearly a second-hand synthesis: callers that need original page text
        must still use `web_fetch`.
        """
        data = await self._call_grok(query, _RESEARCH_INSTRUCTIONS.format(count=count))
        text = _extract_text(data, self.settings.grok_api_mode)
        answer = ""
        sources: list[SearchResult] = []
        try:
            start, end = text.find("{"), text.rfind("}")
            raw = json.loads(text[start:end + 1] if start >= 0 and end >= start else text)
            if isinstance(raw, dict):
                answer = str(raw.get("answer") or "").strip()
                items = raw.get("results") if isinstance(raw.get("results"), list) else []
                sources = _normalize_results([i for i in items if isinstance(i, dict)], count, self.settings.max_results_per_domain)
        except (json.JSONDecodeError, TypeError):
            # No JSON envelope: fall back to native sources and the raw text.
            answer = text.strip()
            sources = _extract_native_results(data, count, self.settings.max_results_per_domain)
        limitations: list[str] = []
        if not answer:
            limitations.append("upstream did not return a synthesized answer")
        if not sources:
            limitations.append("no source URLs were exposed by upstream")
        return {
            "query": query,
            "answer": answer,
            "sources": [s.to_dict() for s in sources],
            "limitations": limitations,
        }
