"""Unit tests for llm_gate.types — frozen result/event dataclasses.

Spec: tests/specs/unit/test_types_spec.md
"""

import dataclasses
import inspect
from datetime import datetime, timedelta, timezone

import pytest
from openai.resources.chat.completions import AsyncCompletions

import llm_gate
from llm_gate.circuit_breaker import CircuitBreaker, CircuitState
from llm_gate.config import (
    ModelRoute,
    ProviderConfig,
    models_from_list,
    providers_from_dicts,
)
from llm_gate.gate import LLMGate
from llm_gate.hooks import MetricsHook, StatsHook
from llm_gate.rate_limiter import AsyncRateLimiter
from llm_gate.sync import SyncLLMGate
from llm_gate.transport import TransportConfig, transports_from_dicts
from llm_gate.types import CallAttemptEvent, CallError, CallResult, PingResult
from llm_gate.yaml_loader import GateConfig, load_config


def _assert_frozen(instance: object, field_name: str) -> None:
    with pytest.raises(dataclasses.FrozenInstanceError):
        setattr(instance, field_name, "mutation")


def test_call_error_is_frozen() -> None:
    error = CallError(error_type="RateLimitError", error="boom")
    _assert_frozen(error, "error_type")


def test_call_result_is_frozen() -> None:
    result = CallResult(ok=True)
    _assert_frozen(result, "content")


def test_ping_result_is_frozen() -> None:
    ping = PingResult(ok=True)
    _assert_frozen(ping, "latency_ms")


def test_call_attempt_event_is_frozen() -> None:
    event = CallAttemptEvent(provider="p", model="m", agent_type="a", status="success")
    _assert_frozen(event, "status")


def test_type_field_defaults() -> None:
    result = CallResult(ok=True)
    assert result.content is None
    assert result.provider is None
    assert result.model is None
    assert result.error is None

    ping = PingResult(ok=True)
    assert ping.provider is None
    assert ping.model is None
    assert ping.latency_ms == 0.0
    assert ping.response is None
    assert ping.error is None

    error = CallError(error_type="E", error="msg")
    assert error.status_code is None
    assert error.provider is None
    assert error.model is None
    assert error.retry_attempts == 0
    assert error.timestamp is None
    assert error.quota_retry_at is None

    event = CallAttemptEvent(provider="p", model="m", agent_type="a", status="failed")
    assert event.latency_ms is None
    assert event.error_type is None
    assert event.quota_until is None


def test_success_result_shape() -> None:
    result = CallResult(ok=True, content="answer", provider="p1", model="m1")
    assert result.ok is True
    assert result.content == "answer"
    assert result.provider == "p1"
    assert result.model == "m1"
    assert result.error is None

    ping = PingResult(ok=True, provider="p1", model="m1", latency_ms=12.5, response="OK")
    assert ping.ok is True
    assert ping.provider == "p1"
    assert ping.model == "m1"
    assert ping.latency_ms == 12.5
    assert ping.response == "OK"
    assert ping.error is None


def test_failure_result_shape() -> None:
    timestamp = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    error = CallError(
        error_type="QuotaExhausted",
        error="daily quota exceeded",
        status_code=429,
        provider="p1",
        model="m1",
        retry_attempts=2,
        timestamp=timestamp,
        quota_retry_at=39123.5,
    )
    result = CallResult(ok=False, error=error)

    assert result.ok is False
    assert result.content is None
    assert result.provider is None
    assert result.model is None
    assert result.error is error

    assert error.error_type == "QuotaExhausted"
    assert error.error == "daily quota exceeded"
    assert error.status_code == 429
    assert error.provider == "p1"
    assert error.model == "m1"
    assert error.retry_attempts == 2
    assert error.timestamp is timestamp
    assert error.quota_retry_at == 39123.5


def test_call_error_timestamp_aware_utc() -> None:
    timestamp = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    error = CallError(error_type="E", error="msg", timestamp=timestamp)

    assert error.timestamp is timestamp
    assert error.timestamp is not None
    assert error.timestamp.utcoffset() == timedelta(0)

    error = CallError(error_type="E", error="msg", quota_retry_at=39123.0)
    assert error.quota_retry_at == 39123.0


def test_public_exports() -> None:
    expected: dict[str, object] = {
        "AsyncRateLimiter": AsyncRateLimiter,
        "CallAttemptEvent": CallAttemptEvent,
        "CallError": CallError,
        "CallResult": CallResult,
        "CircuitBreaker": CircuitBreaker,
        "CircuitState": CircuitState,
        "GateConfig": GateConfig,
        "LLMGate": LLMGate,
        "MetricsHook": MetricsHook,
        "ModelRoute": ModelRoute,
        "PingResult": PingResult,
        "ProviderConfig": ProviderConfig,
        "StatsHook": StatsHook,
        "SyncLLMGate": SyncLLMGate,
        "TransportConfig": TransportConfig,
        "load_config": load_config,
        "models_from_list": models_from_list,
        "providers_from_dicts": providers_from_dicts,
        "transports_from_dicts": transports_from_dicts,
    }
    assert set(llm_gate.__all__) == set(expected)
    for name, obj in expected.items():
        assert getattr(llm_gate, name) is obj
    assert "load_providers" not in llm_gate.__all__
    assert llm_gate.__version__ == "0.5.0"


def test_openai_sdk_supports_reasoning_effort() -> None:
    """The declared openai floor exposes reasoning_effort on the async path."""
    parameters = inspect.signature(AsyncCompletions.create).parameters
    assert "reasoning_effort" in parameters
