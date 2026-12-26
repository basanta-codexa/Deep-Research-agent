"""Run-scoped retrieval limits for adaptive research.

A single research run may execute several rounds and many concurrent
sub-agents. The limits that matter for cost and source quality are therefore
*per run*, not per tool call:

  * maximum unique sources accepted into the evidence base
  * maximum total fetch attempts (bounded separately from accepted sources)
  * maximum accepted sources per domain
  * avoid re-fetching the same canonical URL or identical page content

Limits live in a ``ContextVar`` so concurrent runs in one process stay
isolated, and asyncio sub-tasks inherit the active limiter when they are
created. When no limiter is active (the default one-pass pipeline), fetching
behaves exactly as before.

The limiter is deliberately deterministic and synchronous. Each tool call
reserves a fetch slot before awaiting the network, so concurrent workers cannot
race past a cap.
"""

from __future__ import annotations

import hashlib
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Iterator
from urllib.parse import urlsplit, urlunsplit

DEFAULT_MAX_SOURCES = 30
DEFAULT_MAX_FETCHES = 40
DEFAULT_MAX_PER_DOMAIN = 5

_WHITESPACE = re.compile(r"\s+")


def canonical_url(url: str) -> str:
    """Stable URL key for deduplication.

    Scheme and host are case-insensitive, ``www.`` is ignored, fragments are
    dropped (they do not change the fetched document), and a trailing slash
    on a non-root path is normalised. Query parameters are preserved because
    they can identify different documents.
    """
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    scheme = parts.scheme.lower()
    host = parts.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit((scheme, host, path, parts.query, ""))


def domain_of(url: str) -> str:
    try:
        host = urlsplit(url).netloc.lower()
    except ValueError:
        return ""
    return host.removeprefix("www.")


def content_hash(text: str) -> str:
    """Hash normalised page text so syndicated copies count once."""
    normalised = _WHITESPACE.sub(" ", text or "").strip().lower()
    return hashlib.sha1(normalised.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class FetchCheck:
    allowed: bool
    canonical_url: str = ""
    reason: str = ""  # duplicate_url | fetch_limit | source_limit | per_domain_limit
    message: str = ""


@dataclass(slots=True)
class BlockedFetch:
    reason: str
    url: str
    detail: str = ""


@dataclass(slots=True)
class RetrievalLimits:
    """Counters and caps for one research run."""

    max_sources: int | None = DEFAULT_MAX_SOURCES
    max_fetches: int | None = DEFAULT_MAX_FETCHES
    max_per_domain: int | None = DEFAULT_MAX_PER_DOMAIN

    fetches: int = 0
    unique_sources: set[str] = field(default_factory=set)
    source_domains: dict[str, int] = field(default_factory=dict)
    content_hashes: dict[str, str] = field(default_factory=dict)
    duplicate_urls: int = 0
    duplicate_content: int = 0
    blocked_fetches: list[BlockedFetch] = field(default_factory=list)
    _seen_urls: set[str] = field(default_factory=set)
    _in_flight: set[str] = field(default_factory=set)
    _in_flight_domains: dict[str, int] = field(default_factory=dict)

    # -- caps ----------------------------------------------------------- #
    def _block(self, reason: str, url: str, detail: str) -> FetchCheck:
        self.blocked_fetches.append(BlockedFetch(reason, url, detail))
        return FetchCheck(False, url, reason, detail)

    @property
    def limit_hit(self) -> str | None:
        """The strongest hard-budget block observed, if any."""
        reasons = {block.reason for block in self.blocked_fetches}
        for reason in ("fetch_limit", "source_limit", "per_domain_limit"):
            if reason in reasons:
                return reason
        return None

    # -- lifecycle ------------------------------------------------------ #
    def begin_fetch(self, url: str) -> FetchCheck:
        """Reserve one fetch slot or refuse with an explicit reason."""
        canonical = canonical_url(url)
        if not canonical:
            return self._block("invalid_url", canonical, "URL is empty")

        if canonical in self._seen_urls:
            self.duplicate_urls += 1
            message = (
                f"already fetching {canonical}"
                if canonical in self._in_flight
                else f"already fetched {canonical}"
            )
            return self._block("duplicate_url", canonical, message)

        if self.max_fetches is not None and self.fetches >= self.max_fetches:
            return self._block(
                "fetch_limit",
                canonical,
                f"fetch limit reached ({self.fetches}/{self.max_fetches})",
            )

        in_flight = len(self._in_flight)
        if (
            self.max_sources is not None
            and len(self.unique_sources) + in_flight >= self.max_sources
        ):
            return self._block(
                "source_limit",
                canonical,
                f"unique source limit reached ({len(self.unique_sources)}/"
                f"{self.max_sources})",
            )

        domain = domain_of(canonical)
        if self.max_per_domain is not None:
            used = self.source_domains.get(domain, 0) + self._in_flight_domains.get(
                domain, 0
            )
            if used >= self.max_per_domain:
                return self._block(
                    "per_domain_limit",
                    canonical,
                    f"per-domain source cap reached for {domain} "
                    f"({used}/{self.max_per_domain})",
                )

        self.fetches += 1
        self._seen_urls.add(canonical)
        self._in_flight.add(canonical)
        self._in_flight_domains[domain] = self._in_flight_domains.get(domain, 0) + 1
        return FetchCheck(True, canonical)

    def complete_fetch(
        self,
        canonical: str,
        *,
        final_url: str = "",
        text: str = "",
    ) -> str:
        """Record a successful fetch.

        Returns ``"new"``, ``"duplicate_url"`` or ``"duplicate_content"``.
        The caller should not feed duplicate content to the extractor as if it
        were independent evidence.
        """
        self._release(canonical)
        final_canonical = canonical_url(final_url) or canonical
        final_domain = domain_of(final_canonical)

        if final_canonical in self.unique_sources:
            self.duplicate_urls += 1
            return "duplicate_url"

        digest = content_hash(text) if text else ""
        if digest and digest in self.content_hashes:
            self.duplicate_content += 1
            # The URL stays known (via `_seen_urls`) so a retry does not fetch
            # the same copy again, but it is not an independent source.
            return "duplicate_content"

        self._seen_urls.add(final_canonical)
        self.unique_sources.add(final_canonical)
        self.source_domains[final_domain] = self.source_domains.get(final_domain, 0) + 1
        if digest:
            self.content_hashes[digest] = final_canonical
        return "new"

    def fail_fetch(self, canonical: str) -> None:
        """Release an in-flight reservation after a failed fetch."""
        self._release(canonical)

    def _release(self, canonical: str) -> None:
        if canonical not in self._in_flight:
            return
        self._in_flight.remove(canonical)
        domain = domain_of(canonical)
        remaining = self._in_flight_domains.get(domain, 0) - 1
        if remaining > 0:
            self._in_flight_domains[domain] = remaining
        else:
            self._in_flight_domains.pop(domain, None)

    # -- reporting ------------------------------------------------------ #
    def stats(self) -> dict:
        return {
            "max_sources": self.max_sources,
            "max_fetches": self.max_fetches,
            "max_per_domain": self.max_per_domain,
            "fetches": self.fetches,
            "unique_sources": len(self.unique_sources),
            "duplicate_urls": self.duplicate_urls,
            "duplicate_content": self.duplicate_content,
            "source_domains": dict(sorted(self.source_domains.items())),
            "blocked_fetches": len(self.blocked_fetches),
            "limit_hit": self.limit_hit,
        }


_CURRENT_LIMITS: ContextVar[RetrievalLimits | None] = ContextVar(
    "retrieval_limits", default=None
)


def current_limits() -> RetrievalLimits | None:
    return _CURRENT_LIMITS.get()


@contextmanager
def activate_limits(limits: RetrievalLimits) -> Iterator[RetrievalLimits]:
    token = _CURRENT_LIMITS.set(limits)
    try:
        yield limits
    finally:
        _CURRENT_LIMITS.reset(token)
