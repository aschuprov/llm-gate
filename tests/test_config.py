"""Unit tests for llm_gate.config — ProviderConfig and providers_from_dicts.

Spec: tests/specs/unit/test_config_spec.md
"""

import pytest

from llm_gate.config import ProviderConfig, providers_from_dicts

REQUIRED_ONLY = {
    "name": "test",
    "api_base_url": "https://test.api/v1",
    "model": "gpt-3.5-turbo",
    "api_key_env": "TEST_API_KEY",
}
FULL = {
    **REQUIRED_ONLY,
    "timeout": 300.0,
    "max_retries": 5,
    "initial_retry_delay": 2.0,
    "rate_limit_interval": 10.0,
    "max_concurrent": 2,
    "transport": "relay",
    "fallback_models": ["m2", "m3"],
    "extra_headers": {"X-Title": "t"},
}


def test_provider_config_attributes() -> None:
    """Verify ProviderConfig carries all core attributes."""
    provider = ProviderConfig(
        name="test",
        api_base_url="https://test.api/v1",
        model="gpt-3.5-turbo",
        api_key_env="TEST_API_KEY",
        timeout=300.0,
        max_retries=5,
        initial_retry_delay=2.0,
        rate_limit_interval=10.0,
    )

    assert provider.name == "test"
    assert provider.api_base_url == "https://test.api/v1"
    assert provider.model == "gpt-3.5-turbo"
    assert provider.api_key_env == "TEST_API_KEY"
    assert provider.timeout == 300.0
    assert provider.max_retries == 5
    assert provider.initial_retry_delay == 2.0
    assert provider.rate_limit_interval == 10.0


def test_get_api_key_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify get_api_key() reads from environment variable."""
    monkeypatch.setenv("TEST_PROVIDER_KEY", "secret-key-123")

    provider = ProviderConfig(
        name="test",
        api_base_url="https://test.api/v1",
        model="gpt-3.5-turbo",
        api_key_env="TEST_PROVIDER_KEY",
        timeout=300.0,
        max_retries=5,
        initial_retry_delay=2.0,
        rate_limit_interval=10.0,
    )

    assert provider.get_api_key() == "secret-key-123"


def test_get_api_key_returns_none_when_not_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify get_api_key() returns None when env var not set."""
    monkeypatch.delenv("NONEXISTENT_KEY", raising=False)

    provider = ProviderConfig(
        name="test",
        api_base_url="https://test.api/v1",
        model="gpt-3.5-turbo",
        api_key_env="NONEXISTENT_KEY",
        timeout=300.0,
        max_retries=5,
        initial_retry_delay=2.0,
        rate_limit_interval=10.0,
    )

    assert provider.get_api_key() is None


def test_providers_from_dicts_happy_path() -> None:
    configs = providers_from_dicts([FULL, dict(REQUIRED_ONLY, name="second")])

    assert len(configs) == 2
    assert [c.name for c in configs] == ["test", "second"]
    assert configs[0] == ProviderConfig(**FULL)


def test_providers_from_dicts_optional_defaults() -> None:
    first = providers_from_dicts([REQUIRED_ONLY])[0]
    second = providers_from_dicts([REQUIRED_ONLY])[0]

    assert first.timeout == 60.0
    assert first.max_retries == 2
    assert first.initial_retry_delay == 5.0
    assert first.rate_limit_interval == 0.0
    assert first.max_concurrent is None
    assert first.transport is None
    assert first.fallback_models == []
    assert first.extra_headers == {}

    # Mutable defaults must not be shared between instances
    assert first.fallback_models is not second.fallback_models
    assert first.extra_headers is not second.extra_headers


def test_provider_config_cooldown_defaults() -> None:
    """Cooldown fields default to the pre-0.3.0 hard-coded windows."""
    provider = ProviderConfig(
        name="test",
        api_base_url="https://test.api/v1",
        model="gpt-3.5-turbo",
        api_key_env="TEST_API_KEY",
    )

    assert provider.terminal_cooldown_s == 1800.0
    assert provider.unavailable_cooldown_s == 21600.0
    assert provider.unannounced_rate_limit_cooldown_s == 3600.0
    assert provider.honour_announced_quota is True


def test_providers_from_dicts_accepts_cooldown_keys() -> None:
    entry = {
        **REQUIRED_ONLY,
        "terminal_cooldown_s": 60.0,
        "unavailable_cooldown_s": 120.0,
        "unannounced_rate_limit_cooldown_s": 30.0,
        "honour_announced_quota": False,
    }

    (provider,) = providers_from_dicts([entry])

    assert provider.terminal_cooldown_s == 60.0
    assert provider.unavailable_cooldown_s == 120.0
    assert provider.unannounced_rate_limit_cooldown_s == 30.0
    assert provider.honour_announced_quota is False


def test_providers_from_dicts_unknown_key_raises() -> None:
    entry = dict(REQUIRED_ONLY, timout=300.0)

    with pytest.raises(ValueError) as excinfo:
        providers_from_dicts([entry])

    message = str(excinfo.value)
    assert "timout" in message
    for allowed in ("name", "api_base_url", "model", "api_key_env", "extra_headers"):
        assert allowed in message


def test_providers_from_dicts_removed_proxy_key_raises() -> None:
    """The 0.2.0 field swap removed `proxy` — a stale key must fail loudly."""
    entry = dict(FULL, proxy="http://proxy:8080")

    with pytest.raises(ValueError) as excinfo:
        providers_from_dicts([entry])

    message = str(excinfo.value)
    assert "proxy" in message
    for allowed in ("name", "api_base_url", "model", "api_key_env", "transport"):
        assert allowed in message


def test_providers_from_dicts_missing_required_key_raises() -> None:
    for key in ("name", "api_base_url", "model", "api_key_env"):
        entry = {k: v for k, v in REQUIRED_ONLY.items() if k != key}

        with pytest.raises(ValueError) as excinfo:
            providers_from_dicts([entry])

        message = str(excinfo.value)
        assert key in message
        if key != "name":
            assert "test" in message
