"""Runtime configuration, read from environment variables.

Rule: configuration is read once, at the edge of the program, and passed down as
an object. No module-level globals, no ``os.getenv`` scattered through the code.
That is what makes the eval harness able to run the same code against five
different models in a loop.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from .redaction import redact_text, register_secret
from .retrieval.limits import (
    DEFAULT_MAX_FETCHES,
    DEFAULT_MAX_PER_DOMAIN,
    DEFAULT_MAX_SOURCES,
)

Provider = Literal["ollama", "groq", "openai", "openrouter", "gemini"]

# (default model, default base url) per provider.
PROVIDER_DEFAULTS: dict[str, tuple[str, str]] = {
    "ollama": ("qwen3.5:4b", "http://localhost:11434"),
    "groq": ("openai/gpt-oss-120b", "https://api.groq.com/openai/v1"),
    "openai": ("gpt-4.1-mini", "https://api.openai.com/v1"),
    "openrouter": ("openai/gpt-oss-20b", "https://openrouter.ai/api/v1"),
    "gemini": (
        "gemini-3.5-flash-lite",
        "https://generativelanguage.googleapis.com/v1beta/openai",
    ),
}

# Cheap model for classification-style calls (support judging, conflict scan).
# Empty = same as the main model.
JUDGE_DEFAULTS: dict[str, str] = {
    "groq": "openai/gpt-oss-20b",
    "ollama": "",
    "openai": "gpt-4.1-nano",
    "openrouter": "openai/gpt-oss-20b",
    "gemini": "gemini-3.5-flash-lite",
}

_ENV_FILE = Path(__file__).resolve().parents[1] / ".env"


def load_dotenv(path: Path = _ENV_FILE) -> None:
    """Minimal .env reader. Real environment variables always win.

    That precedence matters: CI sets RA_MODEL=..., and your local .env must not
    silently override it. Also keeps secrets out of the repo (see .gitignore).
    """
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().removeprefix("export ").strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _env_str(name: str, default: str) -> str:
    value = os.getenv(name)
    return value if value else default


def _env_any(*names: str) -> str | None:
    for name in names:
        value = os.getenv(name)
        if value:
            return value
    return None


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(slots=True)
class Settings:
    provider: Provider = "ollama"
    model: str = "qwen3.5:4b"
    base_url: str | None = None
    api_key: str | None = field(default=None, repr=False)
    temperature: float = 0.2
    max_tokens: int | None = None
    # Local reasoning models expose a "thinking" stream. Off by default:
    # thinking tokens are billed as output and we do not use them yet.
    think: bool = False
    # Verification is a classification task, not a research task. A small model
    # does it in <1s where the big one takes 15-40s, so route by job, not by
    # "best model". Empty means "use `model`".
    judge_model: str = ""
    # Ollama's default context is 4096 tokens, which a research agent blows
    # through in two steps. Bigger = more memory, slower prompt processing.
    num_ctx: int = 8192
    # Retrieval
    cache_path: str = "cache/agent.sqlite3"
    cache_ttl_s: int = 86_400
    request_timeout: float = 20.0
    # Adaptive research controller (Phase 2). Off by default until measured;
    # every default is deliberately conservative.
    adaptive_research_enabled: bool = False
    research_max_rounds: int = 2
    research_max_followup_tasks_per_round: int = 3
    research_max_sources: int = DEFAULT_MAX_SOURCES
    research_max_fetches: int = DEFAULT_MAX_FETCHES
    research_max_per_domain: int = DEFAULT_MAX_PER_DOMAIN
    research_time_budget_s: float | None = None

    def __post_init__(self) -> None:
        register_secret(self.api_key)

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        provider = _env_str("RA_PROVIDER", "ollama")
        default_model, default_url = PROVIDER_DEFAULTS.get(
            provider, PROVIDER_DEFAULTS["ollama"]
        )
        default_judge = JUDGE_DEFAULTS.get(provider, "")
        return cls(
            provider=provider,  # type: ignore[arg-type]
            model=_env_str("RA_MODEL", default_model),
            base_url=os.getenv("RA_BASE_URL") or default_url,
            api_key=cls._resolve_api_key(provider),
            temperature=_env_float("RA_TEMPERATURE", 0.2),
            max_tokens=_env_int("RA_MAX_TOKENS", 0) or None,
            think=_env_bool("RA_THINK", False),
            judge_model=_env_str("RA_JUDGE_MODEL", default_judge),
            num_ctx=_env_int("RA_NUM_CTX", 8192),
            cache_path=_env_str("RA_CACHE_PATH", "cache/agent.sqlite3"),
            cache_ttl_s=_env_int("RA_CACHE_TTL", 86_400),
            request_timeout=_env_float("RA_TIMEOUT", 20.0),
            adaptive_research_enabled=_env_bool(
                "RA_ADAPTIVE_RESEARCH_ENABLED", False
            ),
            research_max_rounds=_env_int("RA_RESEARCH_MAX_ROUNDS", 2),
            research_max_followup_tasks_per_round=_env_int(
                "RA_RESEARCH_MAX_FOLLOWUP_TASKS_PER_ROUND", 3
            ),
            research_max_sources=_env_int(
                "RA_RESEARCH_MAX_SOURCES", DEFAULT_MAX_SOURCES
            ),
            research_max_fetches=_env_int(
                "RA_RESEARCH_MAX_FETCHES", DEFAULT_MAX_FETCHES
            ),
            research_max_per_domain=_env_int(
                "RA_RESEARCH_MAX_PER_DOMAIN", DEFAULT_MAX_PER_DOMAIN
            ),
            research_time_budget_s=(
                _env_float("RA_RESEARCH_TIME_BUDGET_S", 0.0) or None
            ),
        )

    @staticmethod
    def _resolve_api_key(provider: str) -> str | None:
        explicit = _env_any("RA_API_KEY")
        if explicit:
            return explicit
        if provider == "groq":
            return _env_any("GROQ_API_KEY", "groq_api_key")
        if provider == "openai":
            return _env_any("OPENAI_API_KEY", "openai_api_key")
        if provider == "openrouter":
            return _env_any("OPENROUTER_API_KEY", "openrouter_api_key")
        if provider == "gemini":
            return _env_any("GEMINI_API_KEY", "gemini_api_key")
        return None

    def provider_default_url(self) -> str:
        return PROVIDER_DEFAULTS.get(
            self.provider, PROVIDER_DEFAULTS["ollama"]
        )[1]

    def judge_settings(self) -> "Settings":
        """Settings for classification jobs: same provider, cheaper model."""
        if not self.judge_model or self.judge_model == self.model:
            return self
        return replace(self, model=self.judge_model)

    def safe_summary(self) -> str:
        """Loggable config. Never print the key itself."""
        key = "***" if self.api_key else "none"
        base_url = redact_text(self.base_url) if self.base_url else self.base_url
        return (
            f"provider={self.provider} model={self.model} "
            f"base_url={base_url} api_key={key}"
        )
