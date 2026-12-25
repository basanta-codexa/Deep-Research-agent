from __future__ import annotations

import asyncio
import importlib

import pytest

from research_agent.retrieval.cache import Cache
from research_agent.retrieval.search import (
    CachedSearch,
    DuckDuckGoBackend,
    SearchError,
    SearchResult,
)

search_module = importlib.import_module("research_agent.retrieval.search")


def test_search_result_round_trips_with_the_stable_wire_shape():
    row = SearchResult(
        title="Python docs", url="https://example.com/doc", snippet="A snippet.", rank=2
    )

    payload = row.to_dict()

    assert list(payload) == ["title", "url", "snippet", "rank"]
    assert SearchResult.from_dict(payload) == row
    assert SearchResult.from_dict(
        {"title": "t", "url": "https://example.com", "snippet": "s"}
    ).rank == 0


def test_cached_search_uses_a_normalized_key_and_preserves_round_trip(tmp_path):
    class FakeBackend:
        name = "fake"

        def __init__(self) -> None:
            self.calls: list[tuple[str, int]] = []

        async def search(self, query: str, max_results: int = 5):
            self.calls.append((query, max_results))
            return [
                SearchResult(
                    title="Result",
                    url="https://example.com/result",
                    snippet=f"{query.strip()} snippet",
                    rank=1,
                )
            ]

    async def scenario():
        cache = Cache(tmp_path / "cache.sqlite3", ttl_s=60)
        backend = FakeBackend()
        cached = CachedSearch(backend, cache, ttl_s=60)

        first = await cached.search("  GIL  ", 3)
        second = await cached.search("gil", 3)
        different_limit = await cached.search("gil", 5)
        stored = await cache.aget("search:fake:3:gil")
        return backend, first, second, different_limit, stored, cached.name

    backend, first, second, different_limit, stored, name = asyncio.run(scenario())

    assert name == "fake+cache"
    assert backend.calls == [("  GIL  ", 3), ("gil", 5)]
    assert first == second
    assert different_limit[0].snippet == "gil snippet"
    assert stored == [
        {
            "title": "Result",
            "url": "https://example.com/result",
            "snippet": "GIL snippet",
            "rank": 1,
        }
    ]


def test_duckduckgo_backend_normalizes_rows_off_the_event_loop(monkeypatch):
    calls: list[tuple[int, str, int]] = []

    class FakeDDGS:
        def __init__(self, *, timeout: int) -> None:
            self.timeout = timeout

        def text(self, query: str, *, max_results: int):
            calls.append((self.timeout, query, max_results))
            return [
                {
                    "title": "  First  ",
                    "href": "https://first.example",
                    "body": "  First body  ",
                },
                {
                    "title": "Second",
                    "url": "https://second.example",
                    "body": "Second body",
                },
                {"title": "Missing URL"},
            ]

    monkeypatch.setattr(search_module, "DDGS", FakeDDGS)

    results = asyncio.run(DuckDuckGoBackend(timeout=7, retries=0).search("query", 2))

    assert calls == [(7, "query", 2)]
    assert results == [
        SearchResult("First", "https://first.example", "First body", 1),
        SearchResult("Second", "https://second.example", "Second body", 2),
    ]


def test_duckduckgo_backend_drops_relative_and_non_http_urls(monkeypatch):
    class FakeDDGS:
        def __init__(self, *, timeout: int) -> None:
            self.timeout = timeout

        def text(self, query: str, *, max_results: int):
            return [
                {
                    "title": "Redirect",
                    "href": "/go/v1/AYiK2F1nA9Slay3EhAGI4dHVl",
                    "body": "Internal redirect",
                },
                {
                    "title": "Bad scheme",
                    "href": "javascript:alert(1)",
                    "body": "Not fetchable",
                },
                {
                    "title": "Good",
                    "href": "https://example.com/good",
                    "body": "Usable",
                },
                {
                    "title": "Messy",
                    "href": "  https://example.com/messy  ",
                    "body": "Also usable",
                },
            ]

    monkeypatch.setattr(search_module, "DDGS", FakeDDGS)

    results = asyncio.run(
        DuckDuckGoBackend(timeout=7, retries=0).search("query", 4)
    )

    assert results == [
        SearchResult("Good", "https://example.com/good", "Usable", 1),
        SearchResult("Messy", "https://example.com/messy", "Also usable", 2),
    ]


def test_cached_search_does_not_cache_empty_results(tmp_path):
    class EmptyBackend:
        name = "empty"

        def __init__(self) -> None:
            self.calls = 0

        async def search(self, query: str, max_results: int = 5):
            self.calls += 1
            return []

    async def scenario():
        cache = Cache(tmp_path / "cache.sqlite3", ttl_s=60)
        backend = EmptyBackend()
        cached = CachedSearch(backend, cache, ttl_s=60)
        first = await cached.search("nothing", 3)
        second = await cached.search("nothing", 3)
        stored = await cache.aget("search:empty:3:nothing")
        return backend, first, second, stored

    backend, first, second, stored = asyncio.run(scenario())

    assert first == []
    assert second == []
    assert backend.calls == 2
    assert stored is None


def test_cached_search_refreshes_stale_invalid_url_entries(tmp_path):
    class FreshBackend:
        name = "fake"

        def __init__(self) -> None:
            self.calls = 0

        async def search(self, query: str, max_results: int = 5):
            self.calls += 1
            return [
                SearchResult(
                    title="Fresh",
                    url="https://example.com/fresh",
                    snippet="fresh snippet",
                    rank=1,
                )
            ]

    async def scenario():
        cache = Cache(tmp_path / "cache.sqlite3", ttl_s=60)
        key = "search:fake:3:gil"
        await cache.aset(
            key,
            [
                {
                    "title": "Stale redirect",
                    "url": "/go/v1/AYiK2F1nA9Slay3EhAGI4dHVl",
                    "snippet": "old",
                    "rank": 1,
                }
            ],
            ttl_s=60,
        )
        backend = FreshBackend()
        cached = CachedSearch(backend, cache, ttl_s=60)
        results = await cached.search("gil", 3)
        stored = await cache.aget(key)
        return backend, results, stored

    backend, results, stored = asyncio.run(scenario())

    assert backend.calls == 1
    assert results == [
        SearchResult("Fresh", "https://example.com/fresh", "fresh snippet", 1)
    ]
    assert stored == [
        {
            "title": "Fresh",
            "url": "https://example.com/fresh",
            "snippet": "fresh snippet",
            "rank": 1,
        }
    ]


def test_duckduckgo_backend_wraps_failures_in_search_error(monkeypatch):
    class BrokenDDGS:
        def __init__(self, *, timeout: int) -> None:
            self.timeout = timeout

        def text(self, query: str, *, max_results: int):
            raise RuntimeError("rate limited")

    monkeypatch.setattr(search_module, "DDGS", BrokenDDGS)
    backend = DuckDuckGoBackend(timeout=1, retries=0)

    with pytest.raises(SearchError) as caught:
        asyncio.run(backend.search("query", 2))

    assert "RuntimeError" in str(caught.value)
    assert "rate limited" in str(caught.value)
