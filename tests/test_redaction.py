from __future__ import annotations

import json

from research_agent.evidence import Evidence, EvidenceStore
from research_agent.redaction import redact_text, redact_value, register_secret
from research_agent.retrieval.fetch import FetchError
from research_agent.tracing import Tracer


def test_registered_secret_is_masked_everywhere_and_keeps_length():
    secret = "registered-secret-value-918273"
    register_secret(secret)
    text = f"before {secret} middle {secret} after"

    masked = redact_text(text)

    assert secret not in masked
    assert len(masked) == len(text)
    assert masked.startswith("before ")
    assert masked.endswith(" after")


def test_likely_secret_environment_variables_are_masked(monkeypatch):
    secret = "env-secret-value-445566"
    monkeypatch.setenv("MY_SERVICE_TOKEN", secret)

    masked = redact_text(f"token was {secret} here")

    assert secret not in masked
    assert len(masked) == len("token was  here") + len(secret)


def test_explicit_secret_argument_is_masked():
    masked = redact_text("value=visible-123456", secrets=["visible-123456"])
    assert masked == "value=" + "*" * len("visible-123456")


def test_auth_headers_are_masked_including_equals_form():
    token = "abc123token"
    samples = [
        f"Authorization: Bearer {token}",
        f"Proxy-Authorization: Basic {token}",
        f"Authorization=Bearer {token}",
        f"Cookie: session={token}",
        f"Set-Cookie: session={token}; HttpOnly",
    ]
    for sample in samples:
        masked = redact_text(sample)
        assert token not in masked, sample
        assert len(masked) == len(sample), sample


def test_standalone_bearer_and_basic_tokens_are_masked_even_when_short():
    for sample, token in (
        ("Bearer abc123", "abc123"),
        ("Basic dXNlcjpwYXNz", "dXNlcjpwYXNz"),
    ):
        masked = redact_text(sample)
        assert token not in masked
        assert masked.startswith(sample.split()[0] + " ")


def test_url_userinfo_and_sensitive_query_parameters_are_masked():
    text = (
        "fetch https://alice:hunter2@example.com/path"
        "?api_key=abc123&token=tok456&sig=sig789&keep=yes"
    )

    masked = redact_text(text)

    for secret in ("alice", "hunter2", "abc123", "tok456", "sig789"):
        assert secret not in masked
    assert "https://" in masked
    assert "@example.com/path" in masked
    assert "&keep=yes" in masked
    assert len(masked) == len(text)


def test_key_value_credentials_are_masked_in_plain_and_json_text():
    text = (
        "api_key=abc123 password: hunter2 "
        '{"client_secret": "topsecret", "token": "tok999"}'
    )

    masked = redact_text(text)

    for value in ("abc123", "hunter2", "topsecret", "tok999"):
        assert value not in masked
    assert "api_key=" in masked
    assert "password: " in masked
    assert '"client_secret": "' in masked
    assert len(masked) == len(text)


def test_safe_presence_placeholders_are_not_redacted():
    text = (
        'api_key="set" password=missing token: "configured" '
        '"secret": "not configured" auth_token=<redacted>'
    )
    assert redact_text(text) == text

    payload = {
        "api_key": "set",
        "password": "missing",
        "token": "",
        "secret": None,
        "authorization": "***",
        "refresh_token": "redacted",
        "nested": [{"api_key": "absent"}],
    }
    assert redact_value(payload) == payload


def test_provider_token_prefixes_are_masked():
    tokens = [
        "sk-abcdefgh12345",
        "gsk_abcdefgh12345",
        "AIza" + "A" * 24,
        "tvly-abcdefgh12345",
        "fc-abcdefgh12345",
        "exa_abcdefgh12345",
        "ghp_" + "a" * 24,
        "github_pat_" + "b" * 24,
        "xoxb-1234567890-abcdef",
    ]
    text = " ".join(f"prefix{i}={token}" for i, token in enumerate(tokens))
    masked = redact_text(text)

    for token in tokens:
        assert token not in masked
    assert len(masked) == len(text)


def test_redact_value_recurses_and_masks_sensitive_keys_by_value():
    secret = "sk-sensitivevalue1234"
    payload = {
        "question": f"use {secret}",
        "api_key": secret,
        "authorization": "Bearer abc123",
        "headers": {"X-Test": f"Authorization: Bearer {secret}"},
        "rows": [{"password": "hunter2", "label": "keep me"}],
        "pair": ("token=abc123", 7),
        "parallel_key": "keep",
    }

    safe = redact_value(payload)
    rendered = json.dumps(safe, default=str)

    for value in (secret, "abc123", "hunter2"):
        assert value not in rendered
    assert safe["api_key"] == "*" * len(secret)
    assert safe["rows"][0]["password"] == "*" * len("hunter2")
    assert safe["rows"][0]["label"] == "keep me"
    assert safe["parallel_key"] == "keep"
    assert safe["pair"][1] == 7


def test_evidence_serialization_redacts_claim_and_url():
    secret = "sk-evidenceleak12345"
    item = Evidence(
        id="ev_11111111",
        claim=f"saw api_key={secret} in output",
        quote="a real quote",
        url=f"https://example.com/?token={secret}",
    )
    rendered = json.dumps(item.to_dict())

    assert secret not in rendered
    assert "*" * len(secret) in rendered


def test_evidence_markdown_redacts_claim_and_url():
    secret = "sk-storeleak1234567"
    store = EvidenceStore()
    store.register_source("https://example.com/x", "a real quote")
    item = store.add(
        claim=f"the response leaked {secret}",
        quote="a real quote",
        url=f"https://example.com/x?api_key={secret}",
    )
    assert item is not None

    markdown = store.to_markdown()

    assert secret not in markdown
    assert item.id in markdown


def test_trace_json_summary_and_html_redact_secrets():
    secret = "sk-traceleak1234567"
    tracer = Tracer(f"question about {secret}")
    with tracer.activate():
        with tracer.span(
            "plan", kind="stage", note=f"api_key={secret}"
        ) as item:
            item.attributes["authorization"] = f"Bearer {secret}"

    tracer.spans[0].error = f"RuntimeError: Authorization: Bearer {secret}"
    as_dict = tracer.to_dict()
    summary = tracer.summary()
    html = tracer.to_html()

    for rendered in (json.dumps(as_dict), json.dumps(summary), html):
        assert secret not in rendered
    assert "*" * len(secret) in json.dumps(as_dict)


def test_fetch_error_redacts_at_the_exception_boundary():
    secret = "sk-fetcherror123456"
    error = FetchError(f"failed https://example.com/?api_key={secret}")
    assert secret not in str(error)
    assert "*" * len(secret) in str(error)
