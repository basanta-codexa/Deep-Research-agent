from __future__ import annotations

import asyncio
import importlib
import socket

import httpx
import pytest

from research_agent.retrieval.fetch import (
    FetchError,
    _resolve_host,
    fetch,
    pin_public_url,
)

fetch_module = importlib.import_module("research_agent.retrieval.fetch")


def install_transport(monkeypatch, handler):
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(fetch_module.httpx, "AsyncClient", factory)


def test_pin_public_url_rewrites_to_the_validated_ip(monkeypatch):
    async def resolve(host, port):
        assert (host, port) == ("example.com", 443)
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    target = asyncio.run(pin_public_url("https://example.com/a?b=1"))

    assert target.connect_url == "https://93.184.216.34/a?b=1"
    assert target.host_header == "example.com"
    assert target.sni_hostname == "example.com"
    assert target.logical_url == "https://example.com/a?b=1"


def test_pin_public_url_brackets_ipv6_and_keeps_host_header(monkeypatch):
    async def resolve(host, port):
        return ["2606:2800:220:1:248:1893:25c8:1946"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    target = asyncio.run(pin_public_url("http://example.com:80/path"))

    assert target.connect_url.startswith("http://[2606:2800:220:1:248:1893:25c8:1946]:80/")
    assert target.host_header == "example.com"
    assert target.sni_hostname is None


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["10.0.0.5"],
        ["93.184.216.34", "127.0.0.1"],
    ],
)
def test_pin_public_url_rejects_any_non_public_resolution(monkeypatch, addresses):
    async def resolve(host, port):
        return addresses

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    with pytest.raises(FetchError):
        asyncio.run(pin_public_url("https://example.com/"))


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "file:///etc/passwd",
    ],
)
def test_pin_public_url_rejects_non_public_literals_and_schemes(url):
    with pytest.raises(FetchError):
        asyncio.run(pin_public_url(url))


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com:443/",
        "https://example.com:80/",
        "http://example.com:8080/",
        "https://user:pass@example.com/",
    ],
)
def test_pin_public_url_enforces_scheme_ports_and_rejects_credentials(url):
    with pytest.raises(FetchError):
        asyncio.run(pin_public_url(url))


def test_fetch_connects_to_pinned_ip_not_hostname(monkeypatch):
    resolved: list[str] = []

    async def resolve(host, port):
        resolved.append(host)
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            text="content fetched from the pinned address",
        )

    install_transport(monkeypatch, handler)
    document = asyncio.run(fetch("https://example.com/page"))

    assert document.text == "content fetched from the pinned address"
    assert document.final_url == "https://example.com/page"
    assert resolved == ["example.com"]
    assert len(seen) == 1
    assert seen[0].url.host == "93.184.216.34"
    assert seen[0].headers["host"] == "example.com"
    assert seen[0].extensions["sni_hostname"] == "example.com"


def test_redirect_to_private_address_is_rejected_before_connecting(monkeypatch):
    async def resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            302,
            headers={"location": "http://127.0.0.1/secret"},
        )

    install_transport(monkeypatch, handler)
    with pytest.raises(FetchError):
        asyncio.run(fetch("https://example.com/start"))

    assert len(seen) == 1
    assert seen[0] == "https://93.184.216.34/start"


def test_each_redirect_hop_is_resolved_and_pinned_again(monkeypatch):
    answers = {
        "first.example": ["93.184.216.34"],
        "second.example": ["93.184.216.35"],
    }

    async def resolve(host, port):
        return answers[host]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.host, request.headers["host"]))
        if request.headers["host"] == "first.example":
            return httpx.Response(
                302, headers={"location": "https://second.example/final"}
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            text="second page",
        )

    install_transport(monkeypatch, handler)
    document = asyncio.run(fetch("https://first.example/start"))

    assert seen == [
        ("93.184.216.34", "first.example"),
        ("93.184.216.35", "second.example"),
    ]
    assert document.final_url == "https://second.example/final"


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "10.0.0.1",
        "100.64.0.1",
        "127.0.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.168.1.1",
        "192.0.2.1",
        "198.18.0.1",
        "198.51.100.1",
        "203.0.113.1",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "::1",
        "fe80::1",
        "fc00::1",
        "ff02::1",
        "2001:db8::1",
        "::ffff:127.0.0.1",
        "2002:7f00:1::",
        "2001:0000:4136:e378:8000:63bf:3fff:fdd2",
        "64:ff9b::7f00:1",
        "64:ff9b:1::1",
    ],
)
def test_non_public_and_transition_addresses_are_rejected(address: str):
    assert fetch_module._is_public_address(address) is False


@pytest.mark.parametrize(
    "address",
    [
        "8.8.8.8",
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
        "::ffff:8.8.8.8",
        "64:ff9b::808:808",
    ],
)
def test_globally_routable_addresses_are_allowed(address: str):
    assert fetch_module._is_public_address(address) is True


def test_dns_resolution_failure_is_wrapped_as_a_fetch_error():
    async def scenario():
        loop = asyncio.get_running_loop()
        original = loop.getaddrinfo

        async def fail(*args, **kwargs):
            raise socket.gaierror("name not known")

        loop.getaddrinfo = fail
        try:
            with pytest.raises(FetchError) as caught:
                await _resolve_host("missing.example", 443)
        finally:
            loop.getaddrinfo = original
        return caught.value

    error = asyncio.run(scenario())
    assert "could not resolve missing.example" in str(error)
    assert isinstance(error.__cause__, socket.gaierror)


def test_dns_resolution_with_no_addresses_is_a_fetch_error():
    async def scenario():
        loop = asyncio.get_running_loop()
        original = loop.getaddrinfo

        async def empty(*args, **kwargs):
            return []

        loop.getaddrinfo = empty
        try:
            with pytest.raises(FetchError) as caught:
                await _resolve_host("empty.example", 443)
        finally:
            loop.getaddrinfo = original
        return caught.value

    error = asyncio.run(scenario())
    assert "no addresses returned" in str(error)


def test_dns_rebinding_on_redirect_hop_is_blocked_before_connecting(monkeypatch):
    answers = iter([["93.184.216.34"], ["127.0.0.1"]])
    calls: list[str] = []

    async def resolve(host, port):
        calls.append(host)
        return next(answers)

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://example.com/next"})

    install_transport(monkeypatch, handler)
    with pytest.raises(FetchError) as caught:
        asyncio.run(fetch("https://example.com/start"))

    assert calls == ["example.com", "example.com"]
    assert len(seen) == 1
    assert seen[0] == "https://93.184.216.34/start"
    assert "non-public" in str(caught.value)


def test_too_many_redirects_fails_safely(monkeypatch):
    async def resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "/next"})

    install_transport(monkeypatch, handler)
    with pytest.raises(FetchError) as caught:
        asyncio.run(fetch("https://example.com/start"))

    assert len(seen) == fetch_module.MAX_REDIRECTS + 1
    assert "too many redirects" in str(caught.value)


@pytest.mark.parametrize(
    "location",
    ["file:///etc/passwd", "ftp://example.com/file", "javascript:alert(1)"],
)
def test_redirect_to_non_http_scheme_is_rejected(monkeypatch, location: str):
    async def resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": location})

    install_transport(monkeypatch, handler)
    with pytest.raises(FetchError):
        asyncio.run(fetch("https://example.com/start"))

    assert len(seen) == 1


def test_fetch_error_redacts_secret_in_the_requested_url(monkeypatch):
    async def resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    secret = "sk-fetchsecret123456"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, headers={"content-type": "text/plain"})

    install_transport(monkeypatch, handler)
    with pytest.raises(FetchError) as caught:
        asyncio.run(fetch(f"https://example.com/fail?api_key={secret}"))

    assert secret not in str(caught.value)
    assert "*" * len(secret) in str(caught.value)


def test_network_failures_are_wrapped_as_fetch_errors(monkeypatch):
    async def resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection reset")

    install_transport(monkeypatch, handler)
    with pytest.raises(FetchError) as caught:
        asyncio.run(fetch("https://example.com/start"))

    assert "fetch failed" in str(caught.value)
    assert "connection reset" in str(caught.value)


def test_fetched_document_shape_and_truncation_contract(monkeypatch):
    async def resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    monkeypatch.setattr(fetch_module, "MAX_BYTES", 20)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/plain; charset=utf-8"},
            text="x" * 50,
        )

    install_transport(monkeypatch, handler)
    document = asyncio.run(fetch("https://example.com/long"))

    assert document.url == "https://example.com/long"
    assert document.final_url == "https://example.com/long"
    assert document.status == 200
    assert document.content_type == "text/plain"
    assert document.truncated is True
    assert document.from_cache is False
    assert document.text == "x" * 20
    assert document.elapsed_ms >= 0.0
    assert set(document.__dataclass_fields__) == {
        "url",
        "final_url",
        "title",
        "text",
        "status",
        "content_type",
        "truncated",
        "from_cache",
        "elapsed_ms",
    }


def test_fetch_cache_returns_a_document_marked_from_cache(monkeypatch, tmp_path):
    from research_agent.retrieval.cache import Cache

    async def resolve(host, port):
        return ["93.184.216.34"]

    monkeypatch.setattr(fetch_module, "_resolve_host", resolve)
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            text="cached page text",
        )

    install_transport(monkeypatch, handler)
    cache = Cache(tmp_path / "cache.sqlite3", ttl_s=60)

    async def scenario():
        first = await fetch("https://example.com/page#fragment", cache=cache)
        second = await fetch("https://example.com/page", cache=cache)
        stored = await cache.aget("fetch:https://example.com/page")
        return first, second, stored

    first, second, stored = asyncio.run(scenario())

    assert len(requests) == 1
    assert first.from_cache is False
    assert second.from_cache is True
    assert second.url == "https://example.com/page"
    assert second.text == "cached page text"
    assert second.elapsed_ms == 0.0
    assert stored["text"] == "cached page text"
