from __future__ import annotations

import asyncio

from research_agent.config import Settings
from research_agent.retrieval.cache import NullCache
from research_agent.retrieval.fetch import Document
from research_agent.retrieval.limits import (
    RetrievalLimits,
    activate_limits,
    canonical_url,
    content_hash,
    current_limits,
)
from research_agent.retrieval.search import SearchResult
from research_agent.tools import web as web_module
from research_agent.tools.web import make_web_tools


class FakeBackend:
    name = "fake"

    def __init__(self, results):
        self.results = results
        self.calls = []

    async def search(self, query, max_results=5):
        self.calls.append((query, max_results))
        return self.results[:max_results]


def make_tools(monkeypatch, pages, *, hits=None):
    async def fake_fetch(url, *, cache=None, timeout=None):
        page = pages.get(url)
        if page is None:
            raise web_module.FetchError("404")
        return Document(
            url=url,
            final_url=url,
            title=f"Title {url}",
            text=page,
        )

    monkeypatch.setattr(web_module, "fetch", fake_fetch)
    backend = FakeBackend(
        hits
        or [
            SearchResult(
                title="Result",
                url=url,
                snippet="snippet",
                rank=index + 1,
            )
            for index, url in enumerate(pages)
        ]
    )
    return {
        tool.name: tool
        for tool in make_web_tools(
            Settings(provider="ollama"),
            cache=NullCache(),
            backend=backend,
        )
    }


def test_canonical_url_strips_fragment_www_and_trailing_slash_but_keeps_query():
    assert canonical_url("HTTPS://www.Example.com/a/") == "https://example.com/a"
    assert canonical_url("https://example.com/a?x=1#part") == "https://example.com/a?x=1"
    assert canonical_url("https://example.com/") == "https://example.com/"


def test_content_hash_ignores_whitespace_case():
    assert content_hash("Hello   World\n") == content_hash("hello world")


def test_no_active_limiter_leaves_global_state_empty():
    assert current_limits() is None


def test_fetch_page_blocks_duplicate_canonical_url(monkeypatch):
    url = "https://example.com/page"
    tools = make_tools(monkeypatch, {url: "Some page text."})
    limits = RetrievalLimits()

    async def scenario():
        with activate_limits(limits):
            first = await tools["fetch_page"].fn(url=url)
            second = await tools["fetch_page"].fn(url=url + "#fragment")
        return first, second

    first, second = asyncio.run(scenario())

    assert first.startswith("URL: https://example.com/page")
    assert second.startswith("ERROR: already fetched")
    assert limits.fetches == 1
    assert limits.duplicate_urls == 1
    assert len(limits.unique_sources) == 1
    assert limits.limit_hit is None


def test_max_sources_is_enforced_across_tool_calls(monkeypatch):
    pages = {
        "https://example.com/a": "Page A text.",
        "https://example.com/b": "Page B text.",
    }
    tools = make_tools(monkeypatch, pages)
    limits = RetrievalLimits(max_sources=1, max_fetches=10, max_per_domain=10)

    async def scenario():
        with activate_limits(limits):
            first = await tools["fetch_page"].fn(url="https://example.com/a")
            second = await tools["fetch_page"].fn(url="https://example.com/b")
        return first, second

    first, second = asyncio.run(scenario())

    assert first.startswith("URL:")
    assert "unique source limit reached" in second
    assert limits.fetches == 1
    assert len(limits.unique_sources) == 1
    assert limits.limit_hit == "source_limit"


def test_max_fetches_is_bounded_separately_from_accepted_sources(monkeypatch):
    pages = {
        "https://example.com/a": "First page text.",
        "https://example.com/b": "Second page text.",
    }
    tools = make_tools(monkeypatch, pages)
    limits = RetrievalLimits(max_sources=10, max_fetches=1, max_per_domain=10)

    async def scenario():
        with activate_limits(limits):
            first = await tools["fetch_page"].fn(url="https://example.com/a")
            second = await tools["fetch_page"].fn(url="https://example.com/b")
        return first, second

    first, second = asyncio.run(scenario())

    assert first.startswith("URL:")
    assert "fetch limit reached" in second
    assert limits.fetches == 1
    assert limits.limit_hit == "fetch_limit"


def test_per_domain_cap_allows_other_domains(monkeypatch):
    pages = {
        "https://example.com/a": "A text.",
        "https://example.com/b": "B text.",
        "https://docs.python.org/3/c": "C text.",
    }
    tools = make_tools(monkeypatch, pages)
    limits = RetrievalLimits(max_sources=10, max_fetches=10, max_per_domain=1)

    async def scenario():
        with activate_limits(limits):
            a = await tools["fetch_page"].fn(url="https://example.com/a")
            b = await tools["fetch_page"].fn(url="https://example.com/b")
            c = await tools["fetch_page"].fn(url="https://docs.python.org/3/c")
        return a, b, c

    a, b, c = asyncio.run(scenario())

    assert a.startswith("URL:")
    assert "per-domain source cap reached" in b
    assert c.startswith("URL:")
    assert limits.source_domains == {
        "docs.python.org": 1,
        "example.com": 1,
    }
    assert limits.limit_hit == "per_domain_limit"


def test_duplicate_content_from_another_url_is_not_a_new_source(monkeypatch):
    pages = {
        "https://example.com/a": "The same syndicated article text.",
        "https://mirror.example.com/b": "The same syndicated article text.",
    }
    tools = make_tools(monkeypatch, pages)
    limits = RetrievalLimits(max_sources=10, max_fetches=10, max_per_domain=10)

    async def scenario():
        with activate_limits(limits):
            first = await tools["fetch_page"].fn(url="https://example.com/a")
            second = await tools["fetch_page"].fn(url="https://mirror.example.com/b")
        return first, second

    first, second = asyncio.run(scenario())

    assert first.startswith("URL: https://example.com/a")
    assert second.startswith("ERROR: duplicate content already fetched")
    assert limits.fetches == 2
    assert limits.duplicate_content == 1
    assert limits.content_hashes
    # The mirror copy was fetched but never accepted as an independent source.
    assert limits.unique_sources == {"https://example.com/a"}
    assert limits.source_domains == {"example.com": 1}


def test_read_source_tries_next_result_after_per_domain_cap(monkeypatch):
    hits = [
        SearchResult("Blog", "https://example.com/blog", "snippet", 1),
        SearchResult("Docs", "https://docs.python.org/3/page", "snippet", 2),
    ]
    pages = {
        "https://example.com/a": "Already read page text.",
        "https://example.com/blog": "Blocked blog page text.",
        "https://docs.python.org/3/page": "Docs page has the answer.",
    }
    tools = make_tools(monkeypatch, pages, hits=hits)
    limits = RetrievalLimits(max_sources=10, max_fetches=10, max_per_domain=1)

    async def scenario():
        with activate_limits(limits):
            await tools["fetch_page"].fn(url="https://example.com/a")
            return await tools["read_source"].fn(query="python docs", focus="answer")

    output = asyncio.run(scenario())

    assert "https://docs.python.org/3/page" in output
    assert "Docs page has the answer." in output
    assert limits.source_domains == {"example.com": 1, "docs.python.org": 1}


def test_concurrent_fetches_cannot_exceed_source_cap(monkeypatch):
    pages = {
        f"https://example.com/{index}": f"Page {index} text."
        for index in range(6)
    }
    started = []

    async def slow_fetch(url, *, cache=None, timeout=None):
        started.append(url)
        await asyncio.sleep(0.01)
        return Document(url=url, final_url=url, title="t", text=pages[url])

    monkeypatch.setattr(web_module, "fetch", slow_fetch)
    tools = make_tools(monkeypatch, pages)
    limits = RetrievalLimits(max_sources=2, max_fetches=10, max_per_domain=10)

    async def scenario():
        with activate_limits(limits):
            await asyncio.gather(
                *(
                    tools["fetch_page"].fn(url=url)
                    for url in pages
                )
            )

    asyncio.run(scenario())

    assert len(limits.unique_sources) == 2
    assert limits.fetches == 2
    assert limits.limit_hit == "source_limit"


def test_limits_are_isolated_between_concurrent_contexts():
    first = RetrievalLimits()
    second = RetrievalLimits()

    async def read(limit):
        with activate_limits(limit):
            await asyncio.sleep(0)
            assert current_limits() is limit
            limit.begin_fetch("https://example.com/a")
            return current_limits()

    async def scenario():
        seen = await asyncio.gather(read(first), read(second))
        assert current_limits() is None
        return seen

    seen = asyncio.run(scenario())
    assert seen == [first, second]
    assert first is not second
