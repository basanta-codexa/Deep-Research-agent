"""Search: one interface, swappable backends.

The agent never learns which search engine you use. That matters because search
APIs die, rate-limit, and change pricing more often than any other dependency in
this project.

DuckDuckGo is the default because it needs no API key, which keeps the project
runnable by anyone who clones it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

from ddgs import DDGS

from .cache import CacheBackend


class SearchError(Exception):
    """Backend refused or failed. Callers turn this into tool text."""


def _is_http_url(url: object) -> bool:
    """Only absolute http(s) URLs can be fetched or cited.

    DuckDuckGo occasionally returns internal relative links such as
    ``/go/v1/...``; those are not pages and waste a fetch attempt.
    """
    if not isinstance(url, str):
        return False
    parts = urlsplit(url.strip())
    return parts.scheme in {"http", "https"} and bool(parts.netloc)


@dataclass(slots=True)
class SearchResult:
    title: str
    url: str
    snippet: str
    rank: int = 0

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "rank": self.rank,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SearchResult":
        return cls(
            title=data["title"],
            url=data["url"],
            snippet=data["snippet"],
            rank=data.get("rank", 0),
        )


class SearchBackend(Protocol):
    name: str

    async def search(self, query: str, max_results: int = 5) -> list[SearchResult]:
        ...


class DuckDuckGoBackend:
    """No API key, no cost. `ddgs` scrapes HTML, so it is rate-limited by IP."""

    name = "duckduckgo"

    def __init__(self, timeout: float = 20.0, retries: int = 1) -> None:
        self.timeout = timeout
        self.retries = retries

    async def search(self, query: str, max_results: int = 5) -> list[SearchResult]:
        def _blocking_call() -> list[dict]:
            return DDGS(timeout=int(self.timeout)).text(query, max_results=max_results)

        last: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                # `ddgs` is synchronous HTTP. Calling it directly would freeze the
                # event loop for the whole request — including any other
                # sub-agents running concurrently (step 6). to_thread moves it off.
                rows = await asyncio.to_thread(_blocking_call)
                break
            except Exception as exc:
                last = exc
                if attempt < self.retries:
                    await asyncio.sleep(1.5 * (attempt + 1))
        else:
            raise SearchError(f"search failed: {type(last).__name__}: {last}")

        results: list[SearchResult] = []
        for row in rows:
            url = row.get("href") or row.get("url") or ""
            if not _is_http_url(url):
                continue
            results.append(
                SearchResult(
                    title=(row.get("title") or "").strip(),
                    url=url.strip(),
                    snippet=(row.get("body") or "").strip(),
                    rank=len(results) + 1,
                )
            )
        return results


class CachedSearch:
    """Decorator around a backend: same interface, adds a persistent cache."""

    def __init__(
        self, backend: SearchBackend, cache: CacheBackend, ttl_s: int = 3_600
    ):
        self.backend = backend
        self.cache = cache
        self.ttl_s = ttl_s
        self.name = f"{backend.name}+cache"

    async def search(self, query: str, max_results: int = 5) -> list[SearchResult]:
        key = f"search:{self.backend.name}:{max_results}:{query.strip().lower()}"
        cached = await self.cache.aget(key)
        if cached is not None:
            cached_results = _usable_results(cached)
            if cached_results:
                return cached_results
            # Empty or stale entries (for example old relative redirect links)
            # should be refreshed instead of served again.

        results = _usable_results(
            await self.backend.search(query, max_results)
        )
        if results:
            await self.cache.aset(
                key, [r.to_dict() for r in results], ttl_s=self.ttl_s
            )
        return results


def _usable_results(rows: object) -> list[SearchResult]:
    """Parse cached/backend rows, dropping entries without a fetchable URL."""
    if not isinstance(rows, list):
        return []
    results: list[SearchResult] = []
    for row in rows:
        if isinstance(row, SearchResult):
            if _is_http_url(row.url):
                results.append(row)
            continue
        if not isinstance(row, dict) or not _is_http_url(row.get("url")):
            continue
        try:
            results.append(SearchResult.from_dict(row))
        except (KeyError, TypeError):
            continue
    return results
