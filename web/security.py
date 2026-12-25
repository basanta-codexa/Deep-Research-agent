"""Web-facing controls for an endpoint that spends money and fetches pages.

Three independent limits, each with its own failure mode:

* Bearer authentication fails closed: no configured ``RA_WEB_TOKEN`` means no
  research runs (503), not an open endpoint.
* A per-client sliding window stops one caller from saturating the service.
* A global concurrency gate bounds simultaneous runs so a burst of clients
  cannot fan out into unbounded provider and outbound-request load.
"""

from __future__ import annotations

import hmac
import os
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import Callable

from research_agent.config import load_dotenv
from research_agent.redaction import register_secret

DEFAULT_RATE_LIMIT = 5
DEFAULT_RATE_WINDOW_S = 60.0
DEFAULT_MAX_CONCURRENCY = 2
DEFAULT_MAX_RUN_TOKENS = 200_000
DEFAULT_MAX_RUN_COST_USD = 1.0


@dataclass(frozen=True, slots=True)
class WebSecurityConfig:
    token: str | None = None
    rate_limit: int = DEFAULT_RATE_LIMIT
    rate_window_s: float = DEFAULT_RATE_WINDOW_S
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    max_tokens: int | None = DEFAULT_MAX_RUN_TOKENS
    max_cost_usd: float | None = DEFAULT_MAX_RUN_COST_USD


def _env_positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if value < 1:
        raise ValueError(f"{name} must be at least 1, got {value}")
    return value


def _env_positive_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0, got {value}")
    return value


def load_web_security() -> WebSecurityConfig:
    """Read web controls from the environment, applying safe defaults."""
    load_dotenv()
    raw_token = os.getenv("RA_WEB_TOKEN")
    token = raw_token.strip() if raw_token and raw_token.strip() else None
    register_secret(token)
    return WebSecurityConfig(
        token=token,
        rate_limit=_env_positive_int("RA_WEB_RATE_LIMIT", DEFAULT_RATE_LIMIT),
        rate_window_s=_env_positive_float(
            "RA_WEB_RATE_WINDOW_S", DEFAULT_RATE_WINDOW_S
        ),
        max_concurrency=_env_positive_int(
            "RA_WEB_MAX_CONCURRENCY", DEFAULT_MAX_CONCURRENCY
        ),
        max_tokens=_env_positive_int("RA_WEB_MAX_TOKENS", DEFAULT_MAX_RUN_TOKENS),
        max_cost_usd=_env_positive_float(
            "RA_WEB_MAX_COST_USD", DEFAULT_MAX_RUN_COST_USD
        ),
    )


def parse_bearer_token(header: str | None) -> str | None:
    if not header:
        return None
    parts = header.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def token_matches(expected: str, provided: str | None) -> bool:
    if provided is None:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


class SlidingWindowRateLimiter:
    """Allow at most ``limit`` requests per key in any ``window_s`` window."""

    def __init__(self, limit: int, window_s: float) -> None:
        self.limit = limit
        self.window_s = window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds)."""
        now = time.monotonic()
        cutoff = now - self.window_s
        with self._lock:
            queue = self._hits[key]
            while queue and queue[0] <= cutoff:
                queue.popleft()
            if len(queue) >= self.limit:
                retry_after = max(0.0, queue[0] + self.window_s - now)
                return False, retry_after
            queue.append(now)
            if len(self._hits) > 4096:
                stale = [
                    item
                    for item, hits in self._hits.items()
                    if not hits or hits[-1] <= cutoff
                ]
                for item in stale:
                    self._hits.pop(item, None)
            return True, 0.0


class ConcurrencyGate:
    """Bound simultaneous runs; ``try_acquire`` returns an idempotent release."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self._active = 0
        self._lock = threading.Lock()

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    def try_acquire(self) -> Callable[[], None] | None:
        with self._lock:
            if self._active >= self.limit:
                return None
            self._active += 1
        released = False
        release_lock = threading.Lock()

        def release() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            with self._lock:
                self._active = max(0, self._active - 1)

        return release
