"""Stats and metrics hook protocols plus safe inline emitters.

Single home of the "hooks never break the call path" contract: every emitter
None-guards and swallows any hook exception with a WARNING log.
"""

# pyright: strict

import logging
from typing import Protocol

from llm_gate.types import CallAttemptEvent

logger = logging.getLogger(__name__)


class StatsHook(Protocol):
    """Receives one event per provider/model attempt (success, failed, quota_exhausted).

    Called synchronously inline inside the call path on purpose: async persistence
    is the embedder's job inside the hook implementation, not the gate's.
    """

    def record_attempt(self, event: CallAttemptEvent) -> None: ...


class MetricsHook(Protocol):
    """Receives retry / retry-recovery / terminal-error signals.

    Called synchronously inline inside the call path on purpose (see StatsHook).
    """

    def on_retry(self, provider: str, agent_type: str, error_type: str) -> None: ...

    def on_retry_success(self, provider: str, agent_type: str) -> None: ...

    def on_error(self, provider: str, agent_type: str, error_type: str) -> None: ...


def emit_stats(hook: StatsHook | None, event: CallAttemptEvent) -> None:
    """Invoke the stats hook; None hook or raising hook is a no-op with a WARNING."""
    if hook is None:
        return
    try:
        hook.record_attempt(event)
    except Exception:
        logger.warning(
            "stats hook failed for %s:%s", event.provider, event.model, exc_info=True
        )


def emit_retry(
    hook: MetricsHook | None, provider: str, agent_type: str, error_type: str
) -> None:
    """Invoke the retry metric; None hook or raising hook is a no-op with a WARNING."""
    if hook is None:
        return
    try:
        hook.on_retry(provider, agent_type, error_type)
    except Exception:
        logger.warning(
            "metrics hook on_retry failed for %s/%s", provider, agent_type, exc_info=True
        )


def emit_retry_success(hook: MetricsHook | None, provider: str, agent_type: str) -> None:
    """Invoke the retry-success metric; None hook or raising hook is a no-op."""
    if hook is None:
        return
    try:
        hook.on_retry_success(provider, agent_type)
    except Exception:
        logger.warning(
            "metrics hook on_retry_success failed for %s/%s",
            provider,
            agent_type,
            exc_info=True,
        )


def emit_error(
    hook: MetricsHook | None, provider: str, agent_type: str, error_type: str
) -> None:
    """Invoke the error metric; None hook or raising hook is a no-op with a WARNING."""
    if hook is None:
        return
    try:
        hook.on_error(provider, agent_type, error_type)
    except Exception:
        logger.warning(
            "metrics hook on_error failed for %s/%s", provider, agent_type, exc_info=True
        )
