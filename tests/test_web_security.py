from __future__ import annotations

import pytest

import web.security as security
from web.security import (
    ConcurrencyGate,
    SlidingWindowRateLimiter,
    load_web_security,
    parse_bearer_token,
    token_matches,
)


def test_web_security_defaults_are_active_and_token_stays_unset(monkeypatch):
    for name in (
        "RA_WEB_TOKEN",
        "RA_WEB_RATE_LIMIT",
        "RA_WEB_RATE_WINDOW_S",
        "RA_WEB_MAX_CONCURRENCY",
        "RA_WEB_MAX_TOKENS",
        "RA_WEB_MAX_COST_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    # An empty value beats any value in a local .env without loading it.
    monkeypatch.setenv("RA_WEB_TOKEN", "")

    config = load_web_security()

    assert config.token is None
    assert config.rate_limit == security.DEFAULT_RATE_LIMIT
    assert config.max_concurrency == security.DEFAULT_MAX_CONCURRENCY
    assert config.max_tokens == security.DEFAULT_MAX_RUN_TOKENS
    assert config.max_cost_usd == security.DEFAULT_MAX_RUN_COST_USD


def test_web_security_reads_env_overrides(monkeypatch):
    monkeypatch.setenv("RA_WEB_TOKEN", "  secret  ")
    monkeypatch.setenv("RA_WEB_RATE_LIMIT", "7")
    monkeypatch.setenv("RA_WEB_RATE_WINDOW_S", "30")
    monkeypatch.setenv("RA_WEB_MAX_CONCURRENCY", "4")
    monkeypatch.setenv("RA_WEB_MAX_TOKENS", "1234")
    monkeypatch.setenv("RA_WEB_MAX_COST_USD", "2.5")

    config = load_web_security()

    assert config.token == "secret"
    assert config.rate_limit == 7
    assert config.rate_window_s == 30.0
    assert config.max_concurrency == 4
    assert config.max_tokens == 1234
    assert config.max_cost_usd == 2.5


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("RA_WEB_RATE_LIMIT", "0"),
        ("RA_WEB_RATE_LIMIT", "abc"),
        ("RA_WEB_RATE_WINDOW_S", "0"),
        ("RA_WEB_MAX_CONCURRENCY", "0"),
        ("RA_WEB_MAX_TOKENS", "-1"),
        ("RA_WEB_MAX_COST_USD", "0"),
    ],
)
def test_web_security_rejects_invalid_numbers(monkeypatch, name, value):
    monkeypatch.setenv("RA_WEB_TOKEN", "secret")
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        load_web_security()


def test_parse_bearer_token_accepts_case_insensitive_scheme():
    assert parse_bearer_token("Bearer abc") == "abc"
    assert parse_bearer_token("bearer   abc  ") == "abc"
    assert parse_bearer_token("Basic abc") is None
    assert parse_bearer_token("Bearer") is None
    assert parse_bearer_token(None) is None


def test_token_matches_is_exact_and_handles_unicode():
    assert token_matches("secret", "secret") is True
    assert token_matches("secret", "secret2") is False
    assert token_matches("secret", None) is False
    assert token_matches("sécret", "sécret") is True


def test_rate_limiter_is_a_sliding_window(monkeypatch):
    now = 0.0
    monkeypatch.setattr(security.time, "monotonic", lambda: now)
    limiter = SlidingWindowRateLimiter(limit=2, window_s=10.0)

    assert limiter.check("client") == (True, 0.0)
    now = 1.0
    assert limiter.check("client") == (True, 0.0)
    now = 2.0
    allowed, retry_after = limiter.check("client")
    assert allowed is False
    assert retry_after == pytest.approx(8.0)
    assert limiter.check("other") == (True, 0.0)

    now = 10.0
    assert limiter.check("client") == (True, 0.0)


def test_concurrency_gate_limits_and_release_is_idempotent():
    gate = ConcurrencyGate(limit=1)
    release = gate.try_acquire()
    assert release is not None
    assert gate.active == 1
    assert gate.try_acquire() is None

    release()
    release()
    assert gate.active == 0
    second = gate.try_acquire()
    assert second is not None
    second()
    assert gate.active == 0
