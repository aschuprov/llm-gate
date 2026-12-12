"""Frozen result and event types returned by llm-gate."""

# pyright: strict

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class CallError:
    """Error details for a failed LLM call.

    Attributes:
        error_type: Exception class name or synthesized site label
            (e.g. "QuotaExhausted", "AllProvidersFailed").
        error: Full provider error text (unlogged; logs carry a 200-char excerpt).
        status_code: HTTP status code when the provider returned one.
        provider: Provider name the error is attributed to.
        model: Model the error is attributed to.
        retry_attempts: Number of retry attempts consumed before giving up.
        timestamp: Aware UTC datetime of the failure; None when not applicable.
        quota_retry_at: Epoch seconds until which the model is skipped
            (quota/dead-catalog cooldown end); None when no cooldown was applied.
    """

    error_type: str
    error: str
    status_code: int | None = None
    provider: str | None = None
    model: str | None = None
    retry_attempts: int = 0
    timestamp: datetime | None = None
    quota_retry_at: float | None = None


@dataclass(frozen=True)
class CallResult:
    """Outcome of a single complete() call."""

    ok: bool
    content: str | None = None
    provider: str | None = None
    model: str | None = None
    error: CallError | None = None


@dataclass(frozen=True)
class PingResult:
    """Outcome of a ping() probe."""

    ok: bool
    provider: str | None = None
    model: str | None = None
    latency_ms: float = 0.0
    response: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class CallAttemptEvent:
    """Stats-hook event describing one provider/model attempt.

    Attributes:
        status: One of "success", "failed", "quota_exhausted".
        latency_ms: Whole milliseconds the attempt took; None when unknown.
        error_type: Exception class name / site label on non-success attempts.
        quota_until: Epoch-seconds cooldown end set by "quota_exhausted" attempts.
    """

    provider: str
    model: str
    agent_type: str
    status: str
    latency_ms: int | None = None
    error_type: str | None = None
    quota_until: float | None = None
