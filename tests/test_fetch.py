from __future__ import annotations

import asyncio
import importlib

import httpx
import pytest

from research_agent.retrieval.fetch import (
    FetchError,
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
