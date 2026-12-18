"""Unit tests for llm_gate.config — providers, model routes, strict parsing.

Spec: tests/specs/unit/test_config_spec.md
"""

import dataclasses

import pytest

from llm_gate.config import (
    ModelRoute,
    ProviderConfig,
    models_from_list,
    providers_from_dicts,
    reasoning_effort_by_model_from_any,
)

REQUIRED_ONLY = {
    "name": "test",
    "api_base_url": "https://test.api/v1",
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
    "provider_cooldown_s": 120.0,
    "extra_headers": {"X-Title": "t"},
}


def test_provider_config_attributes() -> None:
    """Verify ProviderConfig carries all core connection attributes."""
    provider = ProviderConfig(
        name="test",
        api_base_url="https://test.api/v1",
        api_key_env="TEST_API_KEY",
        timeout=300.0,
        max_retries=5,
        initial_retry_delay=2.0,
        rate_limit_interval=10.0,
    )

    assert provider.name == "test"
    assert provider.api_base_url == "https://test.api/v1"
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
    assert first.provider_cooldown_s == 300.0
    assert first.extra_headers == {}

    # Mutable defaults must not be shared between instances
    assert first.extra_headers is not second.extra_headers


def test_provider_config_cooldown_defaults() -> None:
    """Cooldown fields default to the documented windows."""
    provider = ProviderConfig(
        name="test",
        api_base_url="https://test.api/v1",
        api_key_env="TEST_API_KEY",
    )

    assert provider.terminal_cooldown_s == 1800.0
    assert provider.unavailable_cooldown_s == 21600.0
    assert provider.unannounced_rate_limit_cooldown_s == 3600.0
    assert provider.provider_cooldown_s == 300.0
    assert provider.honour_announced_quota is True


def test_providers_from_dicts_accepts_cooldown_keys() -> None:
    entry = {
        **REQUIRED_ONLY,
        "terminal_cooldown_s": 60.0,
        "unavailable_cooldown_s": 120.0,
        "unannounced_rate_limit_cooldown_s": 30.0,
        "provider_cooldown_s": 15.0,
        "honour_announced_quota": False,
    }

    (provider,) = providers_from_dicts([entry])

    assert provider.terminal_cooldown_s == 60.0
    assert provider.unavailable_cooldown_s == 120.0
    assert provider.unannounced_rate_limit_cooldown_s == 30.0
    assert provider.provider_cooldown_s == 15.0
    assert provider.honour_announced_quota is False


def test_providers_from_dicts_unknown_key_raises() -> None:
    entry = dict(REQUIRED_ONLY, timout=300.0)

    with pytest.raises(ValueError) as excinfo:
        providers_from_dicts([entry])

    message = str(excinfo.value)
    assert "timout" in message
    for allowed in ("name", "api_base_url", "api_key_env", "extra_headers"):
        assert allowed in message


def test_providers_from_dicts_removed_proxy_key_raises() -> None:
    """A stale `proxy` key must fail loudly and name the allowed set."""
    entry = dict(FULL, proxy="http://proxy:8080")

    with pytest.raises(ValueError) as excinfo:
        providers_from_dicts([entry])

    message = str(excinfo.value)
    assert "proxy" in message
    for allowed in ("name", "api_base_url", "api_key_env", "transport"):
        assert allowed in message


def test_providers_from_dicts_missing_required_key_raises() -> None:
    for key in ("name", "api_base_url", "api_key_env"):
        entry = {k: v for k, v in REQUIRED_ONLY.items() if k != key}

        with pytest.raises(ValueError) as excinfo:
            providers_from_dicts([entry])

        message = str(excinfo.value)
        assert key in message
        if key != "name":
            assert "test" in message


def test_providers_from_dicts_rejects_colon_in_name() -> None:
    """Provider names must not contain ':' — model routes split on it."""
    entry = dict(REQUIRED_ONLY, name="gateway:primary")

    with pytest.raises(ValueError) as excinfo:
        providers_from_dicts([entry])

    message = str(excinfo.value)
    assert "gateway:primary" in message
    assert ":" in message


def test_providers_from_dicts_model_key_migration_hint() -> None:
    """Removed model keys point at the new top-level llm.models list."""
    for key in ("model", "fallback_models"):
        entry = dict(REQUIRED_ONLY, **{key: "m1"})

        with pytest.raises(ValueError) as excinfo:
            providers_from_dicts([entry])

        message = str(excinfo.value)
        assert key in message
        assert "llm.models" in message
        assert "<provider>:<model>" in message


def test_model_route_is_frozen_and_str() -> None:
    route = ModelRoute(provider="p1", model="gpt:4")

    with pytest.raises(dataclasses.FrozenInstanceError):
        # setattr keeps pyright honest: direct assignment to a frozen field is
        # a static error even though the runtime contract is what we pin
        setattr(route, "provider", "p2")  # noqa: B010
    assert str(route) == "p1:gpt:4"


def test_models_from_list_parses_strings_and_routes() -> None:
    routes = models_from_list(
        ["p1:first", ModelRoute(provider="p2", model="second"), "p1:third"]
    )

    assert routes == [
        ModelRoute(provider="p1", model="first"),
        ModelRoute(provider="p2", model="second"),
        ModelRoute(provider="p1", model="third"),
    ]


def test_models_from_list_splits_first_colon_only() -> None:
    (route,) = models_from_list(["p1:vendor:model:v2"])

    assert route.provider == "p1"
    assert route.model == "vendor:model:v2"


def test_models_from_list_rejects_bad_shape() -> None:
    bad_entries: list[object] = ["", "p1", ":", "p1:", ":m", 42, None]

    for entry in bad_entries:
        with pytest.raises(ValueError):
            models_from_list([entry])


def test_models_from_list_flags_yaml_mapping_misparse() -> None:
    """Unquoted '- p1: gpt' parses as a mapping; tell the user to quote it."""
    with pytest.raises(ValueError) as excinfo:
        models_from_list([{"p1": "gpt"}])

    message = str(excinfo.value)
    assert "quote" in message
    assert "provider:model" in message


def test_models_from_list_rejects_duplicate_route() -> None:
    with pytest.raises(ValueError) as excinfo:
        models_from_list(["p1:m1", "p1:m1"])

    assert "duplicate" in str(excinfo.value)

    # Same model under different providers is NOT a duplicate
    assert models_from_list(["p1:m1", "p2:m1"]) == [
        ModelRoute(provider="p1", model="m1"),
        ModelRoute(provider="p2", model="m1"),
    ]


def test_reasoning_effort_map_passes_through_copy() -> None:
    raw = {"m1": "low", "m2": " high "}

    result = reasoning_effort_by_model_from_any(raw)

    # verbatim passthrough: no enum, no case/whitespace normalisation
    assert result == {"m1": "low", "m2": " high "}
    assert result is not raw
    assert reasoning_effort_by_model_from_any({}) == {}

    assert result is not None
    result["m3"] = "medium"
    assert raw == {"m1": "low", "m2": " high "}


def test_reasoning_effort_map_none_returns_none() -> None:
    assert reasoning_effort_by_model_from_any(None) is None


def test_reasoning_effort_map_rejects_invalid_shape() -> None:
    bad_cases: list[object] = [
        [],
        1,
        "low",
        {1: "low"},
        {"m1": 1},
        {"m1": None},
        {"": "low"},
        {"  ": "low"},
        {"m1": ""},
        {"m1": "  "},
    ]

    for raw in bad_cases:
        with pytest.raises(ValueError) as excinfo:
            reasoning_effort_by_model_from_any(raw)
        assert "reasoning_effort_by_model" in str(excinfo.value)

    # insertion order decides: the FIRST bad entry is the one reported
    with pytest.raises(ValueError) as excinfo:
        reasoning_effort_by_model_from_any({"good": "low", 2: "late-bad"})
    assert "model id 2" in str(excinfo.value)