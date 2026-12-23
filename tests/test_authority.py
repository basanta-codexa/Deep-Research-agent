from __future__ import annotations

import asyncio

from research_agent.authority import (
    rank_search_results,
    source_tier,
    trust_rank,
)
from research_agent.config import Settings
from research_agent.retrieval.cache import NullCache
from research_agent.retrieval.fetch import Document, FetchError
from research_agent.retrieval.search import SearchResult
from research_agent.subagent import READER_PROMPT, parse_source_output
from research_agent.tools import web as web_module
from research_agent.tools.web import make_subagent_tools


class FakeBackend:
    name = "fake"

    def __init__(self, results):
        self.results = results
        self.calls = []

    async def search(self, query, max_results=5):
        self.calls.append((query, max_results))
        return self.results[:max_results]


def result(title: str, url: str, rank: int = 1) -> SearchResult:
    return SearchResult(title=title, url=url, snippet="snippet", rank=rank)


def test_source_tier_prefers_primary_docs_and_downranks_aggregators():
    assert source_tier("https://docs.python.org/3/library/asyncio.html") == "primary"
    assert source_tier("https://peps.python.org/pep-0008/") == "primary"
    assert source_tier("https://www.postgresql.org/docs/current/") == "primary"
    assert source_tier("https://www.nist.gov/publications") == "primary"
    assert source_tier("https://stackoverflow.com/questions/1") == "community"
    assert source_tier("https://realpython.com/python-asyncio/") == "aggregator"
    assert source_tier("https://example.com/article") == "unknown"
    assert trust_rank("primary") < trust_rank("community") < trust_rank("unknown")
    assert trust_rank("unknown") < trust_rank("aggregator")


def test_rank_search_results_puts_authoritative_sources_first_stably():
    hits = [
        result("tutorial", "https://realpython.com/a", 1),
        result("unknown", "https://example.com/b", 2),
        result("community", "https://stackoverflow.com/questions/1", 3),
        result("docs", "https://docs.python.org/3/a", 4),
        result("docs 2", "https://docs.python.org/3/b", 5),
    ]

    ranked = rank_search_results(hits)

    assert [item.url for item in ranked] == [
        "https://docs.python.org/3/a",
        "https://docs.python.org/3/b",
        "https://stackoverflow.com/questions/1",
        "https://example.com/b",
        "https://realpython.com/a",
    ]


def test_read_source_prefers_authoritative_hit_and_reports_tier(monkeypatch):
    hits = [
        result("Tutorial", "https://realpython.com/asyncio", 1),
        result("Docs", "https://docs.python.org/3/library/asyncio.html", 2),
    ]
    backend = FakeBackend(hits)
    fetched: list[str] = []

    async def fake_fetch(url, *, cache=None, timeout=None):
        fetched.append(url)
        return Document(
            url=url,
            final_url=url,
            title="Asyncio docs",
            text="The first paragraph explains the event loop in enough detail.",
        )

    monkeypatch.setattr(web_module, "fetch", fake_fetch)
    tools = make_subagent_tools(
        Settings(provider="ollama"), cache=NullCache(), backend=backend
    )
    read_source = tools[0]
    output = asyncio.run(
        read_source.fn(query="python asyncio", focus="event loop", max_chars=600)
    )

    assert fetched == ["https://docs.python.org/3/library/asyncio.html"]
    assert backend.calls == [("python asyncio", 5)]
    assert "SOURCE_TIER: primary" in output
    parsed = parse_source_output(output)
    assert parsed is not None
    assert parsed[0] == "https://docs.python.org/3/library/asyncio.html"
    assert parsed[1] == "Asyncio docs"


def test_read_source_falls_back_through_ranked_results(monkeypatch):
    hits = [
        result("Docs", "https://docs.python.org/3/missing", 1),
        result("Community", "https://stackoverflow.com/questions/1", 2),
        result("Tutorial", "https://realpython.com/asyncio", 3),
    ]
    backend = FakeBackend(hits)
    fetched: list[str] = []

    async def fake_fetch(url, *, cache=None, timeout=None):
        fetched.append(url)
        if url.endswith("/missing"):
            raise FetchError("403")
        return Document(url=url, final_url=url, title="Answer", text="Useful text here.")

    monkeypatch.setattr(web_module, "fetch", fake_fetch)
    tool = make_subagent_tools(
        Settings(provider="ollama"), cache=NullCache(), backend=backend
    )[0]
    output = asyncio.run(tool.fn(query="q", focus="f", max_chars=600))

    assert fetched == [
        "https://docs.python.org/3/missing",
        "https://stackoverflow.com/questions/1",
    ]
    assert "URL: https://stackoverflow.com/questions/1" in output
    assert "SOURCE_TIER: community" in output


def test_reader_prompt_asks_for_multiple_independent_sources():
    lowered = READER_PROMPT.lower()
    assert "2-3 times" in lowered
    assert "independent sources" in lowered
    assert "primary" in lowered
    assert "aggregator" in lowered
