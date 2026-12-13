"""llm-gate: quota-aware multi-provider router for OpenAI-compatible LLM endpoints."""

# pyright: strict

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

__all__ = [
    "AsyncRateLimiter",
    "CallAttemptEvent",
    "CallError",
    "CallResult",
    "CircuitBreaker",
    "CircuitState",
    "GateConfig",
    "LLMGate",
    "MetricsHook",
    "ModelRoute",
    "PingResult",
    "ProviderConfig",
    "StatsHook",
    "SyncLLMGate",
    "TransportConfig",
    "load_config",
    "models_from_list",
    "providers_from_dicts",
    "transports_from_dicts",
]

__version__ = "0.4.0"
