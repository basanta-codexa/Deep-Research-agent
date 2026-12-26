from __future__ import annotations

import importlib

import pytest

from research_agent.config import JUDGE_DEFAULTS, PROVIDER_DEFAULTS, Settings
from research_agent.redaction import redact_text

config_module = importlib.import_module("research_agent.config")

ENV_NAMES = (
    "RA_PROVIDER",
    "RA_MODEL",
    "RA_BASE_URL",
    "RA_API_KEY",
    "RA_TEMPERATURE",
    "RA_MAX_TOKENS",
    "RA_THINK",
    "RA_JUDGE_MODEL",
    "RA_NUM_CTX",
    "RA_CACHE_PATH",
    "RA_CACHE_TTL",
    "RA_TIMEOUT",
    "RA_ADAPTIVE_RESEARCH_ENABLED",
    "RA_RESEARCH_MAX_ROUNDS",
    "RA_RESEARCH_MAX_FOLLOWUP_TASKS_PER_ROUND",
    "RA_RESEARCH_MAX_SOURCES",
    "RA_RESEARCH_MAX_FETCHES",
    "RA_RESEARCH_MAX_PER_DOMAIN",
    "RA_RESEARCH_TIME_BUDGET_S",
    "GROQ_API_KEY",
    "groq_api_key",
    "OPENAI_API_KEY",
    "openai_api_key",
    "OPENROUTER_API_KEY",
    "openrouter_api_key",
    "GEMINI_API_KEY",
    "gemini_api_key",
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def env_settings(monkeypatch, **values: str) -> Settings:
    monkeypatch.setattr(config_module, "load_dotenv", lambda path=None: None)
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return Settings.from_env()


def test_openrouter_provider_defaults():
    model, url = PROVIDER_DEFAULTS["openrouter"]
    assert model == "openai/gpt-oss-20b"
    assert url == "https://openrouter.ai/api/v1"
    assert JUDGE_DEFAULTS["openrouter"] == "openai/gpt-oss-20b"


def test_gemini_provider_defaults():
    model, url = PROVIDER_DEFAULTS["gemini"]
    assert model == "gemini-3.5-flash-lite"
    assert url == "https://generativelanguage.googleapis.com/v1beta/openai"
    assert JUDGE_DEFAULTS["gemini"] == "gemini-3.5-flash-lite"


def test_gemini_key_is_resolved_from_env(monkeypatch):
    monkeypatch.delenv("RA_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")

    assert Settings._resolve_api_key("gemini") == "test-key"


def test_gemini_lowercase_key_is_resolved(monkeypatch):
    monkeypatch.delenv("RA_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("gemini_api_key", "test-key")

    assert Settings._resolve_api_key("gemini") == "test-key"


def test_openrouter_key_is_resolved_from_env(monkeypatch):
    monkeypatch.delenv("RA_API_KEY", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")

    assert Settings._resolve_api_key("openrouter") == "test-key"


def test_openrouter_lowercase_key_is_resolved(monkeypatch):
    monkeypatch.delenv("RA_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setenv("openrouter_api_key", "test-key")

    assert Settings._resolve_api_key("openrouter") == "test-key"


# --------------------------------------------------------------------------- #
# Environment contract
# --------------------------------------------------------------------------- #
def test_defaults_with_an_empty_environment(monkeypatch):
    settings = env_settings(monkeypatch)

    assert settings.provider == "ollama"
    assert settings.model == "qwen3.5:4b"
    assert settings.base_url == "http://localhost:11434"
    assert settings.api_key is None
    assert settings.temperature == 0.2
    assert settings.max_tokens is None
    assert settings.think is False
    assert settings.judge_model == ""
    assert settings.num_ctx == 8192
    assert settings.cache_path == "cache/agent.sqlite3"
    assert settings.cache_ttl_s == 86_400
    assert settings.request_timeout == 20.0
    assert settings.provider_default_url() == "http://localhost:11434"
    assert settings.adaptive_research_enabled is False
    assert settings.research_max_rounds == 2
    assert settings.research_max_followup_tasks_per_round == 3
    assert settings.research_max_sources == 30
    assert settings.research_max_fetches == 40
    assert settings.research_max_per_domain == 5
    assert settings.research_time_budget_s is None


def test_all_documented_environment_variables_are_read(monkeypatch):
    settings = env_settings(
        monkeypatch,
        RA_PROVIDER="openrouter",
        RA_MODEL="custom/model",
        RA_BASE_URL="https://gateway.example/v1",
        RA_API_KEY="sk-config918273",
        RA_TEMPERATURE="0.7",
        RA_MAX_TOKENS="1234",
        RA_THINK="yes",
        RA_JUDGE_MODEL="judge/model",
        RA_NUM_CTX="16384",
        RA_CACHE_PATH="tmp/alternate.sqlite3",
        RA_CACHE_TTL="120",
        RA_TIMEOUT="7.5",
        RA_ADAPTIVE_RESEARCH_ENABLED="yes",
        RA_RESEARCH_MAX_ROUNDS="3",
        RA_RESEARCH_MAX_FOLLOWUP_TASKS_PER_ROUND="4",
        RA_RESEARCH_MAX_SOURCES="12",
        RA_RESEARCH_MAX_FETCHES="18",
        RA_RESEARCH_MAX_PER_DOMAIN="2",
        RA_RESEARCH_TIME_BUDGET_S="90.5",
    )

    assert settings.provider == "openrouter"
    assert settings.model == "custom/model"
    assert settings.base_url == "https://gateway.example/v1"
    assert settings.api_key == "sk-config918273"
    assert settings.temperature == 0.7
    assert settings.max_tokens == 1234
    assert settings.think is True
    assert settings.judge_model == "judge/model"
    assert settings.num_ctx == 16_384
    assert settings.cache_path == "tmp/alternate.sqlite3"
    assert settings.cache_ttl_s == 120
    assert settings.request_timeout == 7.5
    assert settings.adaptive_research_enabled is True
    assert settings.research_max_rounds == 3
    assert settings.research_max_followup_tasks_per_round == 4
    assert settings.research_max_sources == 12
    assert settings.research_max_fetches == 18
    assert settings.research_max_per_domain == 2
    assert settings.research_time_budget_s == 90.5


@pytest.mark.parametrize(
    ("provider", "model", "base_url", "judge_model"),
    [
        (
            "groq",
            "openai/gpt-oss-120b",
            "https://api.groq.com/openai/v1",
            "openai/gpt-oss-20b",
        ),
        (
            "openai",
            "gpt-4.1-mini",
            "https://api.openai.com/v1",
            "gpt-4.1-nano",
        ),
        (
            "openrouter",
            "openai/gpt-oss-20b",
            "https://openrouter.ai/api/v1",
            "openai/gpt-oss-20b",
        ),
        (
            "ollama",
            "qwen3.5:4b",
            "http://localhost:11434",
            "",
        ),
        (
            "gemini",
            "gemini-3.5-flash-lite",
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "gemini-3.5-flash-lite",
        ),
    ],
)
def test_provider_defaults_apply(monkeypatch, provider, model, base_url, judge_model):
    settings = env_settings(monkeypatch, RA_PROVIDER=provider)

    assert settings.model == model
    assert settings.base_url == base_url
    assert settings.judge_model == judge_model
    assert settings.provider_default_url() == base_url


def test_unknown_provider_falls_back_to_ollama_defaults(monkeypatch):
    settings = env_settings(monkeypatch, RA_PROVIDER="made-up")

    assert settings.provider == "made-up"
    assert settings.model == "qwen3.5:4b"
    assert settings.base_url == "http://localhost:11434"
    assert settings.judge_model == ""
    assert settings.provider_default_url() == "http://localhost:11434"


@pytest.mark.parametrize(
    ("provider", "env_name"),
    [
        ("groq", "GROQ_API_KEY"),
        ("openai", "OPENAI_API_KEY"),
        ("openrouter", "OPENROUTER_API_KEY"),
        ("gemini", "GEMINI_API_KEY"),
    ],
)
def test_provider_api_key_aliases_fill_in_the_key(monkeypatch, provider, env_name):
    monkeypatch.setattr(config_module, "load_dotenv", lambda path=None: None)
    monkeypatch.setenv("RA_PROVIDER", provider)
    monkeypatch.setenv(env_name, "provider-key-918273")

    settings = Settings.from_env()

    assert settings.api_key == "provider-key-918273"


def test_explicit_ra_api_key_beats_the_provider_key(monkeypatch):
    settings = env_settings(
        monkeypatch,
        RA_PROVIDER="openai",
        RA_API_KEY="explicit-key-918273",
        OPENAI_API_KEY="provider-key-918273",
    )

    assert settings.api_key == "explicit-key-918273"


def test_ollama_has_no_api_key_by_default(monkeypatch):
    assert Settings._resolve_api_key("ollama") is None


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("RA_TEMPERATURE", "hot"),
        ("RA_MAX_TOKENS", "many"),
        ("RA_NUM_CTX", "large"),
        ("RA_CACHE_TTL", "daily"),
        ("RA_TIMEOUT", "soon"),
    ],
)
def test_invalid_numeric_values_raise_with_the_variable_name(monkeypatch, name, value):
    with pytest.raises(ValueError, match=name):
        env_settings(monkeypatch, **{name: value})


def test_zero_or_blank_max_tokens_means_unlimited(monkeypatch):
    assert env_settings(monkeypatch, RA_MAX_TOKENS="").max_tokens is None
    assert env_settings(monkeypatch, RA_MAX_TOKENS="0").max_tokens is None
    assert env_settings(monkeypatch, RA_MAX_TOKENS="50").max_tokens == 50


@pytest.mark.parametrize("raw", ["1", "true", "YES", "on", " true "])
def test_truthy_think_values_enable_thinking(monkeypatch, raw):
    assert env_settings(monkeypatch, RA_THINK=raw).think is True


@pytest.mark.parametrize("raw", ["", "0", "false", "no", "off", "anything"])
def test_other_think_values_leave_thinking_off(monkeypatch, raw):
    assert env_settings(monkeypatch, RA_THINK=raw).think is False


def test_adaptive_research_is_off_by_default_and_blank_budget_is_unlimited(
    monkeypatch,
):
    assert (
        env_settings(monkeypatch, RA_ADAPTIVE_RESEARCH_ENABLED="").adaptive_research_enabled
        is False
    )
    assert env_settings(monkeypatch, RA_RESEARCH_TIME_BUDGET_S="").research_time_budget_s is None
    assert env_settings(monkeypatch, RA_RESEARCH_TIME_BUDGET_S="0").research_time_budget_s is None


# --------------------------------------------------------------------------- #
# Judge settings and redaction
# --------------------------------------------------------------------------- #
def test_judge_settings_without_a_judge_model_reuses_the_same_settings():
    settings = Settings(model="main-model", judge_model="")
    assert settings.judge_settings() is settings


def test_judge_settings_with_the_same_model_reuses_the_same_settings():
    settings = Settings(model="main-model", judge_model="main-model")
    assert settings.judge_settings() is settings


def test_judge_settings_swaps_only_the_model():
    settings = Settings(
        provider="openai",
        model="main-model",
        judge_model="cheap-model",
        base_url="https://api.openai.com/v1",
        api_key="sk-judge123456",
        temperature=0.1,
        max_tokens=200,
        num_ctx=4096,
    )

    judge = settings.judge_settings()

    assert judge is not settings
    assert judge.model == "cheap-model"
    assert judge.provider == "openai"
    assert judge.base_url == settings.base_url
    assert judge.api_key == settings.api_key
    assert judge.temperature == 0.1
    assert judge.max_tokens == 200
    assert judge.num_ctx == 4096
    assert settings.model == "main-model"


def test_api_key_is_registered_as_a_secret_and_hidden_from_repr_and_summary():
    secret = "sk-configrepr918273"
    settings = Settings(
        base_url="https://alice:hunter2@example.com/v1?api_key=querysecret123",
        api_key=secret,
    )

    rendered = repr(settings)
    summary = settings.safe_summary()
    masked = redact_text(f"key={secret}")

    assert secret not in rendered
    assert secret not in summary
    assert "hunter2" not in summary
    assert "querysecret123" not in summary
    assert "api_key=***" in summary
    assert secret not in masked
    assert "*" * len(secret) in masked


def test_safe_summary_says_none_when_no_key_is_set():
    settings = Settings()
    assert "api_key=none" in settings.safe_summary()


# --------------------------------------------------------------------------- #
# .env loading
# --------------------------------------------------------------------------- #
def test_missing_dotenv_file_is_a_no_op(tmp_path):
    path = tmp_path / "absent.env"
    config_module.load_dotenv(path)
    assert config_module.load_dotenv(path) is None


def test_dotenv_parses_quotes_exports_and_comments(tmp_path, monkeypatch):
    names = [
        "RA_TEST_DOTENV_PLAIN",
        "RA_TEST_DOTENV_DOUBLE",
        "RA_TEST_DOTENV_SINGLE",
        "RA_TEST_DOTENV_EXPORT",
        "RA_TEST_DOTENV_EQUALS",
    ]
    for name in names:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / ".env"
    path.write_text(
        "\n".join(
            [
                "# comment",
                "",
                "RA_TEST_DOTENV_PLAIN = value",
                'RA_TEST_DOTENV_DOUBLE="quoted value"',
                "RA_TEST_DOTENV_SINGLE='single quoted'",
                "export RA_TEST_DOTENV_EXPORT=exported",
                "RA_TEST_DOTENV_EQUALS=a=b=c",
                "IGNORED_LINE_WITHOUT_EQUALS",
            ]
        ),
        encoding="utf-8",
    )

    config_module.load_dotenv(path)

    assert config_module.os.environ["RA_TEST_DOTENV_PLAIN"] == "value"
    assert config_module.os.environ["RA_TEST_DOTENV_DOUBLE"] == "quoted value"
    assert config_module.os.environ["RA_TEST_DOTENV_SINGLE"] == "single quoted"
    assert config_module.os.environ["RA_TEST_DOTENV_EXPORT"] == "exported"
    assert config_module.os.environ["RA_TEST_DOTENV_EQUALS"] == "a=b=c"


def test_real_environment_variables_win_over_dotenv(tmp_path, monkeypatch):
    name = "RA_TEST_DOTENV_PRECEDENCE"
    monkeypatch.setenv(name, "from-real-env")
    path = tmp_path / ".env"
    path.write_text(f"{name}=from-file\n", encoding="utf-8")

    config_module.load_dotenv(path)

    assert config_module.os.environ[name] == "from-real-env"
