"""Central redaction for logs, errors, traces, and serialized results.

Secrets show up in more places than an API-key header: provider error bodies
can echo a bearer token, a failed URL can contain ``?api_key=...``, and a
serialized trace can carry a tool argument or an exception string. Redacting at
each call site is how one path gets missed.

Masks are deliberately **length-preserving** (``*`` per character). The browser
payload sends source text plus character offsets into that text; replacing a
secret with a shorter marker would silently shift every highlight after it.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable

_REGISTERED_SECRETS: set[str] = set()

_SECRET_ENV_PARTS = {
    "KEY",
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "CREDENTIAL",
    "CREDENTIALS",
    "APIKEY",
}

_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "authorization",
    "proxy_authorization",
    "cookie",
    "set_cookie",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "auth_token",
    "session_token",
    "secret",
    "client_secret",
    "api_secret",
    "password",
    "passwd",
    "pwd",
    "private_key",
    "bearer",
}

_KEY_NAMES = (
    r"api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|id[_-]?token|"
    r"auth[_-]?token|session[_-]?token|client[_-]?secret|api[_-]?secret|"
    r"secret|password|passwd|pwd|authorization|proxy[_-]?authorization|"
    r"cookie|set[_-]?cookie|token"
)

_AUTH_HEADER = re.compile(
    r"(?im)\b(Authorization|Proxy-Authorization|Cookie|Set-Cookie)\s*:\s*([^\r\n]+)"
)
_AUTH_HEADER_EQ = re.compile(
    r"(?i)\b(Authorization|Proxy-Authorization|Cookie|Set-Cookie)\s*=\s*"
    r"((?:(?:Bearer|Basic)\s+)?[^\s&;,]+)"
)
_AUTH_SCHEME = re.compile(
    r"(?i)\b(Bearer|Basic)(\s+)([A-Za-z0-9._~+/=-]+)"
)
_URL_USERINFO = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]*://)([^/\s:@]+)(?::([^/\s@]*))?@"
)
_QUERY_SECRET = re.compile(
    r"(?i)([?&](?:api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|"
    r"id[_-]?token|auth[_-]?token|session[_-]?token|token|secret|"
    r"client[_-]?secret|api[_-]?secret|password|passwd|pwd|auth|key|"
    r"signature|sig)=)([^&#\s]+)"
)
_KV_QUOTED = re.compile(
    r"(?i)([\"']?(?:" + _KEY_NAMES + r")[\"']?\s*[:=]\s*)([\"'])([^\"']*)\2"
)
_KV_UNQUOTED = re.compile(
    r"(?i)([\"']?(?:" + _KEY_NAMES + r")[\"']?\s*[:=]\s*)([^\s,;&}\]\"']+)"
)
_TOKEN_PREFIX = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|gsk_[A-Za-z0-9_-]{8,}|"
    r"AIza[0-9A-Za-z_-]{20,}|tvly-[A-Za-z0-9_-]{8,}|"
    r"fc-[A-Za-z0-9_-]{8,}|exa_[A-Za-z0-9_-]{8,}|"
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"xox[baprs]-[A-Za-z0-9-]{10,})"
)

# Metadata sometimes records whether a credential is configured without
# recording its value. Those presence markers are not secrets and must survive.
_SAFE_PLACEHOLDERS = {
    "",
    "set",
    "missing",
    "none",
    "unset",
    "present",
    "absent",
    "configured",
    "not configured",
    "redacted",
    "<redacted>",
    "***",
}


def _is_placeholder(value: Any) -> bool:
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, str):
        return value.strip().lower() in _SAFE_PLACEHOLDERS
    return False


def register_secret(value: str | None) -> None:
    """Remember a runtime secret (for example ``Settings.api_key``)."""
    if value and len(value) >= 4:
        _REGISTERED_SECRETS.add(value)


def _mask(value: str) -> str:
    return "*" * len(value)


def _env_secrets() -> list[str]:
    values: list[str] = []
    for name, value in os.environ.items():
        if not value or len(value) < 6:
            continue
        parts = [part for part in re.split(r"[^A-Za-z0-9]+", name.upper()) if part]
        if any(part in _SECRET_ENV_PARTS for part in parts):
            values.append(value)
    return values


def _known_secrets(extra: Iterable[str] | None = None) -> list[str]:
    values = set(_REGISTERED_SECRETS)
    values.update(_env_secrets())
    if extra:
        values.update(value for value in extra if value and len(value) >= 4)
    return sorted(values, key=len, reverse=True)


def _mask_userinfo(match: re.Match[str]) -> str:
    scheme, user, password = match.group(1), match.group(2), match.group(3)
    masked = scheme + _mask(user)
    if password is not None:
        masked += ":" + _mask(password)
    return masked + "@"


def _mask_after_prefix(match: re.Match[str], group: int) -> str:
    prefix = match.group(0)[: match.start(group) - match.start(0)]
    return prefix + _mask(match.group(group))


def _mask_if_not_placeholder(match: re.Match[str], value_group: int) -> str:
    value = match.group(value_group)
    if _is_placeholder(value):
        return match.group(0)
    return (
        match.group(0)[: match.start(value_group) - match.start(0)]
        + _mask(value)
        + match.group(0)[match.end(value_group) - match.start(0) :]
    )


def redact_text(text: str, secrets: Iterable[str] | None = None) -> str:
    """Return ``text`` with credentials masked, preserving its length."""
    if not isinstance(text, str) or not text:
        return text

    for secret in _known_secrets(secrets):
        if secret in text:
            text = text.replace(secret, _mask(secret))

    text = _AUTH_HEADER.sub(lambda m: _mask_after_prefix(m, 2), text)
    text = _AUTH_HEADER_EQ.sub(lambda m: _mask_after_prefix(m, 2), text)
    text = _AUTH_SCHEME.sub(
        lambda m: m.group(1) + m.group(2) + _mask(m.group(3)), text
    )
    text = _URL_USERINFO.sub(_mask_userinfo, text)
    text = _QUERY_SECRET.sub(
        lambda m: m.group(1) + _mask(m.group(2)), text
    )
    text = _KV_QUOTED.sub(
        lambda m: m.group(0)
        if _is_placeholder(m.group(3))
        else m.group(1) + m.group(2) + _mask(m.group(3)) + m.group(2),
        text,
    )
    text = _KV_UNQUOTED.sub(
        lambda m: _mask_if_not_placeholder(m, 2), text
    )
    text = _TOKEN_PREFIX.sub(lambda m: _mask(m.group(0)), text)
    return text


def _is_sensitive_key(key: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]+", "_", key.lower()).strip("_")
    if normalized in _SENSITIVE_KEYS:
        return True
    return normalized.endswith(
        ("_api_key", "_secret", "_password", "_passwd", "_token")
    )


def _mask_value(value: Any) -> Any:
    if _is_placeholder(value):
        return value
    if isinstance(value, str):
        return _mask(value)
    return _mask(str(value))


def redact_value(value: Any, secrets: Iterable[str] | None = None) -> Any:
    """Recursively redact strings and sensitive mapping values."""
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _is_sensitive_key(key):
                redacted[key] = _mask_value(item)
            else:
                redacted[key] = redact_value(item, secrets)
        return redacted
    if isinstance(value, list):
        return [redact_value(item, secrets) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_value(item, secrets) for item in value)
    if isinstance(value, set):
        return {redact_value(item, secrets) for item in value}
    return value
