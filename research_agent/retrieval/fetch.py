"""Fetching and extracting readable text from a URL.

Two things here are not optional:

1. **SSRF guard.** The model chooses URLs. A model can be steered by page text it
   already read (prompt injection), so "fetch this URL" is attacker-controlled
   input. Without a guard, `http://169.254.169.254/` (cloud metadata) or
   `http://localhost:11434` reaches services the model should never touch.

2. **Size cap while streaming.** `await response.read()` on a 2GB video is how
   you run out of memory. We stop reading at 2MB.

Extraction uses trafilatura, which strips navigation, ads and boilerplate.
Raw HTML is mostly chrome; feeding it to a 4B model is expensive and confusing.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
import trafilatura

from ..redaction import redact_text
from .cache import CacheBackend

MAX_BYTES = 2_000_000
MAX_REDIRECTS = 5
ALLOWED_SCHEMES = {"http", "https"}
SCHEME_DEFAULT_PORTS = {"http": 80, "https": 443}
ALLOWED_CONTENT_TYPES = (
    "text/html",
    "application/xhtml+xml",
    "text/plain",
    "text/xml",
    "application/xml",
)
_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
_NAT64_LOCAL = ipaddress.ip_network("64:ff9b:1::/48")
USER_AGENT = "research-agent/0.1 (+https://github.com/; educational project)"


class FetchError(Exception):
    """Anything the caller should show the model rather than crash on."""

    def __init__(self, message: str = "") -> None:
        # A rejected URL can carry a credential in its query string. Redact at
        # the error boundary so direct callers and logs are safe too, not only
        # the tool wrapper that normally prints tool errors.
        super().__init__(redact_text(str(message)))


@dataclass(slots=True)
class Document:
    url: str
    final_url: str
    title: str
    text: str
    status: int = 0
    content_type: str = ""
    truncated: bool = False
    from_cache: bool = False
    elapsed_ms: float = 0.0


# --------------------------------------------------------------------------- #
# SSRF guard + DNS pinning
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class PinnedTarget:
    """A URL validated once and rewritten to the exact IP we will connect to.

    Resolving and then handing the hostname to an HTTP client is a TOCTOU race:
    the second lookup can return 127.0.0.1 (DNS rebinding). We resolve here,
    reject any non-public answer, and connect to the validated address while
    keeping the original hostname in Host and TLS SNI.
    """

    logical_url: str
    connect_url: str
    host_header: str
    sni_hostname: str | None


def _split_public_url(url: str) -> tuple[str, str, int | None, Any]:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise FetchError(f"invalid URL {url!r}: {exc}") from exc
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise FetchError(
            f"only http/https URLs can be fetched, got {parts.scheme or 'no scheme'!r}"
        )
    if parts.username is not None or parts.password is not None:
        raise FetchError("URLs with credentials are not allowed")
    if not parts.hostname:
        raise FetchError("URL has no host")
    if any(ch.isspace() or ord(ch) < 32 for ch in parts.hostname):
        raise FetchError("URL host contains control characters")
    allowed_port = SCHEME_DEFAULT_PORTS[scheme]
    if port is not None and port != allowed_port:
        raise FetchError(f"port {port} is not allowed for {scheme} (only {allowed_port})")
    return scheme, parts.hostname, port, parts


async def _resolve_host(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError(f"could not resolve {host}: {exc}") from exc
    addresses: list[str] = []
    seen: set[str] = set()
    for info in infos:
        address = str(info[4][0]).split("%")[0]
        if address not in seen:
            seen.add(address)
            addresses.append(address)
    if not addresses:
        raise FetchError(f"could not resolve {host}: no addresses returned")
    return addresses


def _is_public_address(
    value: str | ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    """True only for a globally routable unicast address.

    ``is_global`` alone is not enough: Python treats multicast as global, and
    IPv6 transition prefixes such as NAT64/6to4 can embed a private IPv4
    address while still looking global. Reject those explicitly.
    """
    if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        address = value
    else:
        try:
            address = ipaddress.ip_address(value)
        except ValueError:
            return False
    if not address.is_global or address.is_multicast:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return _is_public_address(address.ipv4_mapped)
        if address.sixtofour is not None:
            return _is_public_address(address.sixtofour)
        if address.teredo is not None:
            server, client = address.teredo
            return _is_public_address(server) and _is_public_address(client)
        if address in _NAT64_WELL_KNOWN:
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
            return _is_public_address(embedded)
        if address in _NAT64_LOCAL:
            return False
    return True


async def pin_public_url(url: str) -> PinnedTarget:
    """Validate a public http(s) URL and pin it to one resolved address."""
    scheme, host, port, parts = _split_public_url(url)
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None

    if literal is not None:
        if not _is_public_address(literal):
            raise FetchError(
                f"{host} is a non-public address ({literal}); refusing to fetch it"
            )
        address = str(literal)
        host_ascii = host
    else:
        host_ascii = host.encode("idna").decode("ascii")
        addresses = await _resolve_host(host_ascii, port or SCHEME_DEFAULT_PORTS[scheme])
        blocked = [a for a in addresses if not _is_public_address(a)]
        if blocked:
            raise FetchError(
                f"{host} resolves to non-public address(es) {sorted(blocked)}; refusing to fetch"
            )
        address = addresses[0]

    pinned_ip = ipaddress.ip_address(address)
    connect_host = f"[{address}]" if pinned_ip.version == 6 else address
    connect_netloc = (
        f"{connect_host}:{port}" if port is not None else connect_host
    )
    path = parts.path or "/"
    connect_url = urlunsplit((scheme, connect_netloc, path, parts.query, ""))
    header_host = f"[{host_ascii}]" if ":" in host_ascii else host_ascii
    if port is not None and port != SCHEME_DEFAULT_PORTS[scheme]:
        header_host = f"{header_host}:{port}"
    logical_url = urlunsplit((scheme, parts.netloc, path, parts.query, ""))

    return PinnedTarget(
        logical_url=logical_url,
        connect_url=connect_url,
        host_header=header_host,
        sni_hostname=host_ascii if scheme == "https" else None,
    )


async def assert_public_url(url: str) -> None:
    """Reject anything that is not a public http(s) endpoint."""
    await pin_public_url(url)


def _normalize(url: str) -> str:
    url = url.strip()
    if not url:
        raise FetchError("empty URL")
    if "://" not in url:
        url = "https://" + url
    return url.split("#", 1)[0]


# --------------------------------------------------------------------------- #
# Extraction
# --------------------------------------------------------------------------- #
class _TextExtractor(HTMLParser):
    """Last-resort fallback when trafilatura finds nothing."""

    SKIP = {"script", "style", "noscript", "svg", "head"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self.SKIP:
            self._skipping += 1
        elif tag in {"p", "br", "div", "li", "h1", "h2", "h3", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self._skipping:
            self._skipping -= 1

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def extract_text(html: str, url: str, content_type: str) -> tuple[str | None, str]:
    if content_type in {"text/plain", "text/xml", "application/xml"}:
        return None, html.strip()

    title: str | None = None
    text: str | None = None
    try:
        metadata = trafilatura.extract_metadata(html, default_url=url)
        if metadata is not None:
            title = metadata.title
    except Exception:
        pass

    try:
        text = trafilatura.extract(
            html,
            url=url,
            include_comments=False,
            include_tables=True,
            favor_recall=True,
        )
    except Exception:
        text = None

    if not text:
        fallback = _TextExtractor()
        fallback.feed(html)
        text = fallback.text()[:20_000]

    return title, text


# --------------------------------------------------------------------------- #
# Fetch
# --------------------------------------------------------------------------- #
async def fetch(
    url: str,
    *,
    cache: CacheBackend | None = None,
    timeout: float = 20.0,
) -> Document:
    url = _normalize(url)
    cache_key = f"fetch:{url}"
    if cache is not None:
        hit = await cache.aget(cache_key)
        if hit is not None:
            document = Document(**hit)
            document.from_cache = True
            document.elapsed_ms = 0.0
            return document

    started = time.perf_counter()
    document = await _download(url, timeout)
    document.elapsed_ms = (time.perf_counter() - started) * 1000.0

    if cache is not None and document.text:
        await cache.aset(cache_key, asdict(document))
    return document


async def _download(url: str, timeout: float) -> Document:
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.1",
    }
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        # Resolved and checked on EVERY hop: a public URL can redirect to
        # 127.0.0.1. Each hop gets a fresh client so connections are never
        # reused across hosts, and trust_env=False so an environment proxy
        # cannot re-resolve the hostname for us.
        target = await pin_public_url(current)
        extensions = (
            {"sni_hostname": target.sni_hostname}
            if target.sni_hostname is not None
            else None
        )
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(timeout),
                headers=headers,
                trust_env=False,
                follow_redirects=False,
            ) as client:
                async with client.stream(
                    "GET",
                    target.connect_url,
                    headers={"Host": target.host_header},
                    extensions=extensions,
                    follow_redirects=False,
                ) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise FetchError(f"redirect from {current} without Location")
                        current = urljoin(current, location)
                        continue

                    if response.status_code >= 400:
                        raise FetchError(f"HTTP {response.status_code} for {current}")

                    content_type = (
                        (response.headers.get("content-type") or "")
                        .split(";")[0]
                        .strip()
                        .lower()
                    )
                    if content_type and not any(
                        content_type.startswith(t) for t in ALLOWED_CONTENT_TYPES
                    ):
                        raise FetchError(
                            f"unsupported content-type {content_type!r}; "
                            "only text pages are supported"
                        )

                    chunks: list[bytes] = []
                    size = 0
                    truncated = False
                    async for chunk in response.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_BYTES:
                            keep = len(chunk) - (size - MAX_BYTES)
                            chunks.append(chunk[:keep])
                            truncated = True
                            break
                        chunks.append(chunk)

                    raw = b"".join(chunks)
                    encoding = response.charset_encoding or "utf-8"
                    final_url = target.logical_url
                    status = response.status_code
                    break
        except httpx.InvalidURL as exc:
            raise FetchError(f"invalid redirect from {current}: {exc}") from exc
        except httpx.HTTPError as exc:
            raise FetchError(f"fetch failed for {current}: {exc}") from exc
    else:
        raise FetchError(f"too many redirects (>{MAX_REDIRECTS}) for {url}")

    html = raw.decode(encoding, errors="replace")
    title, text = extract_text(html, final_url, content_type)

    if not text:
        raise FetchError(f"no readable text extracted from {final_url}")

    return Document(
        url=url,
        final_url=final_url,
        title=title or "",
        text=text,
        status=status,
        content_type=content_type,
        truncated=truncated,
    )
