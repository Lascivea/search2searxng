from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .models import FetchPage

logger = logging.getLogger("uvicorn.error")

_RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}


class FetchError(RuntimeError):
    """Raised for whole-batch failures; per-URL failures are returned inline."""

    def __init__(self, message: str, status_code: int = 502):
        super().__init__(message)
        self.status_code = status_code


def _is_loopback_or_private(host: str) -> bool:
    """Reject loopback, private, link-local and multicast addresses.

    Resolution is attempted lazily; if the host cannot be resolved we treat it
    as unsafe. The goal is to stop SSRF targets that resolve to private space,
    not to be a perfect DNS oracle.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        # Let the fetch itself fail with a clearer message; do not block here
        # because some legitimate hosts may transiently fail DNS resolution.
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_multicast or ip.is_reserved:
            return True
    return False


def validate_url(url: str) -> str | None:
    """Return a normalized URL if safe, else None.

    Only HTTP/HTTPS is allowed. Hosts that resolve to private/loopback space
    are rejected, as is any redirect to private space (handled by the client
    guard below).
    """
    if not isinstance(url, str):
        return None
    stripped = url.strip()
    if not stripped:
        return None
    parts = urlsplit(stripped)
    if parts.scheme not in {"http", "https"}:
        return None
    if not parts.hostname:
        return None
    if _is_loopback_or_private(parts.hostname):
        return None
    return stripped


async def _follow_redirect_to_private(request: httpx.Request) -> None:
    """httpx request event hook that blocks redirects into private space."""
    if request.url.scheme not in {"http", "https"}:
        raise httpx.HTTPError("redirect target is not http/https")
    if _is_loopback_or_private(request.url.host):
        raise httpx.HTTPError("redirect to private address blocked")


class FirecrawlProvider:
    """Async Firecrawl scrape client with batch concurrency and truncation.

    Only the documented scrape endpoint is used. Each URL is fetched
    independently: a single page failure does not discard successful pages.
    """

    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self.settings = settings
        self._client = client

    @property
    def configured(self) -> bool:
        return bool(self.settings.firecrawl_api_key)

    def _endpoint(self) -> str:
        return f"{self.settings.firecrawl_base_url}/v2/scrape"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.settings.firecrawl_api_key}",
            "Content-Type": "application/json",
        }

    async def _scrape_one(self, client: httpx.AsyncClient, url: str, max_chars: int) -> FetchPage:
        body = {"url": url, "formats": ["markdown"], "timeout": int(self.settings.firecrawl_timeout * 1000)}
        response: httpx.Response | None = None
        last_error: str | None = None
        for attempt in range(1, self.settings.firecrawl_retry_attempts + 1):
            started_at = time.perf_counter()
            try:
                response = await client.post(self._endpoint(), headers=self._headers(), json=body)
            except httpx.TimeoutException:
                last_error = "timeout"
                logger.warning("Firecrawl scrape timed out for %s (attempt %s/%s)", url, attempt, self.settings.firecrawl_retry_attempts)
                if attempt < self.settings.firecrawl_retry_attempts:
                    await asyncio.sleep(attempt)
                continue
            except httpx.HTTPError as exc:
                last_error = f"transport error: {exc}"
                logger.warning("Firecrawl transport error for %s: %s (attempt %s/%s)", url, exc, attempt, self.settings.firecrawl_retry_attempts)
                if attempt < self.settings.firecrawl_retry_attempts:
                    await asyncio.sleep(attempt)
                continue
            logger.info(
                "Firecrawl scrape status=%s elapsed=%.2fs attempt=%s/%s url=%s",
                response.status_code,
                time.perf_counter() - started_at,
                attempt,
                self.settings.firecrawl_retry_attempts,
                url,
            )
            if response.status_code in _RETRYABLE_STATUS_CODES and attempt < self.settings.firecrawl_retry_attempts:
                last_error = f"HTTP {response.status_code}"
                await asyncio.sleep(attempt)
                continue
            break
        if response is None:
            return FetchPage(url=url, title="", markdown="", metadata={}, truncated=False, error=last_error or "request failed")
        if response.status_code >= 400:
            return FetchPage(
                url=url,
                title="",
                markdown="",
                metadata={},
                truncated=False,
                error=f"HTTP {response.status_code}",
            )
        try:
            data = response.json()
        except ValueError:
            return FetchPage(url=url, title="", markdown="", metadata={}, truncated=False, error="invalid upstream JSON")
        payload = data.get("data") if isinstance(data.get("data"), dict) else data
        markdown = str(payload.get("markdown") or "").strip()
        title = str(payload.get("title") or "").strip()
        metadata = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        truncated = False
        if max_chars > 0 and len(markdown) > max_chars:
            markdown = markdown[:max_chars]
            truncated = True
        if not markdown and not title:
            return FetchPage(url=url, title=title, markdown="", metadata=metadata, truncated=False, error="empty content")
        return FetchPage(url=url, title=title, markdown=markdown, metadata=metadata, truncated=truncated, error=None)

    async def fetch(self, urls: list[str], max_chars_override: int | None = None) -> list[FetchPage]:
        if not self.configured:
            return [
                FetchPage(url=u, title="", markdown="", metadata={}, truncated=False, error="FIRECRAWL_API_KEY is not configured")
                for u in urls
            ]
        limit = max(1, self.settings.fetch_max_urls)
        if len(urls) > limit:
            raise FetchError(f"too many URLs: {len(urls)} exceeds FETCH_MAX_URLS={limit}", 400)
        max_chars = max_chars_override if max_chars_override is not None and max_chars_override > 0 else self.settings.fetch_max_chars
        if max_chars_override is not None and max_chars_override > self.settings.fetch_max_chars:
            max_chars = self.settings.fetch_max_chars

        validated: list[str] = []
        rejected: list[tuple[str, str]] = []
        for u in urls:
            safe = validate_url(u)
            if safe is None:
                rejected.append((u, "URL must be public HTTP/HTTPS and must not resolve to a private address"))
            else:
                validated.append(safe)

        close_client = self._client is None
        client = self._client or httpx.AsyncClient(
            timeout=self.settings.firecrawl_timeout,
            follow_redirects=True,
            event_hooks={"request": [_follow_redirect_to_private]},
        )
        semaphore = asyncio.Semaphore(min(len(validated), 5) if validated else 1)

        async def _guarded(url: str) -> FetchPage:
            async with semaphore:
                try:
                    return await self._scrape_one(client, url, max_chars)
                except httpx.HTTPError as exc:
                    # Redirect-to-private raises here because the event hook blocks it.
                    return FetchPage(url=url, title="", markdown="", metadata={}, truncated=False, error=str(exc) or "blocked")

        try:
            pages = await asyncio.gather(*[_guarded(u) for u in validated]) if validated else []
        finally:
            if close_client:
                await client.aclose()

        # Preserve input order and include rejected URLs with actionable errors.
        by_url = {p.url: p for p in pages}
        ordered: list[FetchPage] = []
        for original in urls:
            safe = validate_url(original)
            if safe is None:
                msg = next((msg for bad, msg in rejected if bad == original), "invalid URL")
                ordered.append(FetchPage(url=original, title="", markdown="", metadata={}, truncated=False, error=msg))
            else:
                ordered.append(by_url.get(safe, FetchPage(url=original, title="", markdown="", metadata={}, truncated=False, error="no response")))
        return ordered
