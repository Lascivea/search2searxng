from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class SearchResult:
    url: str
    title: str
    content: str
    source_type: str = "web"

    def to_dict(self) -> dict[str, str]:
        return {"url": self.url, "title": self.title, "content": self.content, "source_type": self.source_type}


@dataclass(frozen=True)
class FetchPage:
    url: str
    title: str
    markdown: str
    metadata: dict[str, Any]
    truncated: bool
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "title": self.title,
            "markdown": self.markdown,
            "metadata": self.metadata,
            "truncated": self.truncated,
            "error": self.error,
        }


def search_results_to_payload(query: str, results: list[SearchResult]) -> dict[str, Any]:
    return {
        "query": query,
        "results": [r.to_dict() for r in results],
    }


def fetch_pages_to_payload(pages: list[FetchPage]) -> dict[str, Any]:
    return {"pages": [p.to_dict() for p in pages]}
