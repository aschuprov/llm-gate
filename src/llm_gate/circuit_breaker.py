"""
Circuit Breaker for outage resilience.

Protects against cascading LLM failures by blocking new calls after consecutive failures.

State transitions:
- CLOSED → failures >= threshold → OPEN
- OPEN → probe_interval elapsed → HALF_OPEN (allows 1 call as probe)
- HALF_OPEN success → CLOSED, reset probe_interval to original
- HALF_OPEN failure → OPEN, probe_interval *= 2 (up to max)
"""

# pyright: strict

import logging
import time
from enum import Enum

logger = logging.getLogger(__name__)


class CircuitState(Enum):
    """Circuit breaker states"""
    CLOSED = "closed"   # Normal operation - allow all calls
    OPEN = "open"       # Blocking calls - probe_interval not yet elapsed
    HALF_OPEN = "half_open"  # Testing recovery - allow 1 probe call


class CircuitBreaker:
    """
    Circuit breaker for LLM call execution.

    Uses time.monotonic() for timing to avoid issues with system clock changes.

    Thread-safe for single-threaded asyncio context (no locks needed).
    """

    def __init__(
        self,
        failure_threshold: int = 3,
        probe_interval: float = 60.0,
        max_probe_interval: float = 600.0,
        enabled: bool = True,
    ) -> None:
        """
        Initialize circuit breaker.

        Args:
            failure_threshold: Number of consecutive failures to trigger OPEN state
            probe_interval: Initial seconds to wait before allowing probe call (in OPEN state)
            max_probe_interval: Maximum seconds to wait (exponential backoff cap)
            enabled: Whether circuit breaker is active
        """
        self._enabled = enabled
        self._failure_threshold = failure_threshold
        self._initial_probe_interval = probe_interval
        self._max_probe_interval = max_probe_interval

        # State
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._last_failure_time: float = 0.0
        self._current_probe_interval = probe_interval

        # HALF_OPEN state: track if probe call is in flight
        self._half_open_probe_in_flight: bool = False

    def can_execute(self) -> bool:
        """
        Check if LLM call execution is allowed.

        Caller MUST call record_success or record_failure for every granted
        can_execute() probe, or HALF_OPEN blocks forever.

        Returns:
            True if call can execute, False if blocked

        State behavior:
        - CLOSED: Always True (normal operation)
        - OPEN: False until probe_interval elapsed, then transitions to HALF_OPEN
        - HALF_OPEN: True once (allows probe), then False until reset
        """
        if not self._enabled:
            return True

        if self._state == CircuitState.CLOSED:
            return True

        elif self._state == CircuitState.OPEN:
            # Check if probe interval has elapsed
            elapsed = time.monotonic() - self._last_failure_time
            if elapsed >= self._current_probe_interval:
                # Transition to HALF_OPEN for probe attempt
                logger.info(
                    f"Circuit breaker: OPEN → HALF_OPEN (probe after {elapsed:.1f}s, "
                    f"interval={self._current_probe_interval}s)"
                )
                self._state = CircuitState.HALF_OPEN
                self._half_open_probe_in_flight = True  # Mark probe as in-flight
                return True  # Allow first probe call
            return False

        elif self._state == CircuitState.HALF_OPEN:
            # Allow only ONE probe call at a time
            if not self._half_open_probe_in_flight:
                self._half_open_probe_in_flight = True
                logger.debug("Circuit breaker: HALF_OPEN - allowing probe call")
                return True
            logger.debug("Circuit breaker: HALF_OPEN - probe already in flight, blocking")
            return False

        return True  # Fallback

    def record_success(self) -> None:
        """
        Record successful LLM execution.

        Transitions:
        - Any state → CLOSED (reset failure count and probe interval)
        """
        if not self._enabled:
            return

        prev_state = self._state
        prev_failures = self._consecutive_failures

        # Reset state to CLOSED on success
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._current_probe_interval = self._initial_probe_interval
        self._half_open_probe_in_flight = False

        if prev_state != CircuitState.CLOSED:
            logger.info(
                f"Circuit breaker: {prev_state.value} → CLOSED "
                f"(success after {prev_failures} failures)"
            )

    def record_failure(self) -> None:
        """
        Record failed LLM execution.

        Transitions:
        - CLOSED: increment failures, transition to OPEN if threshold reached
        - HALF_OPEN: transition to OPEN, double probe interval (exponential backoff)
        - OPEN: increment failures (rare - call executed during transition)
        """
        if not self._enabled:
            return

        self._consecutive_failures += 1
        self._last_failure_time = time.monotonic()

        if self._state == CircuitState.CLOSED:
            if self._consecutive_failures >= self._failure_threshold:
                self._state = CircuitState.OPEN
                logger.warning(
                    f"Circuit breaker: CLOSED → OPEN "
                    f"({self._consecutive_failures} consecutive failures, "
                    f"threshold={self._failure_threshold})"
                )

        elif self._state == CircuitState.HALF_OPEN:
            # Probe failed - go back to OPEN with longer interval
            self._state = CircuitState.OPEN
            self._current_probe_interval = min(
                self._current_probe_interval * 2,
                self._max_probe_interval
            )
            logger.warning(
                f"Circuit breaker: HALF_OPEN → OPEN "
                f"(probe failed, next probe in {self._current_probe_interval}s)"
            )
            self._half_open_probe_in_flight = False

        elif self._state == CircuitState.OPEN:
            # Already open - just log
            logger.debug(
                f"Circuit breaker: OPEN (failure {self._consecutive_failures})"
            )

    def get_state(self) -> CircuitState:
        """Get current circuit breaker state"""
        return self._state

    def get_consecutive_failures(self) -> int:
        """Get current consecutive failure count"""
        return self._consecutive_failures

    def is_enabled(self) -> bool:
        """Check if circuit breaker is enabled"""
        return self._enabled

    def reset(self) -> None:
        """Manually reset circuit breaker to CLOSED state (for testing/recovery)"""
        prev_state = self._state
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._current_probe_interval = self._initial_probe_interval
        self._half_open_probe_in_flight = False
        logger.info(f"Circuit breaker: manually reset from {prev_state.value} to CLOSED")

    def get_status(self) -> dict[str, object]:
        """Get circuit breaker status for monitoring"""
        return {
            "enabled": self._enabled,
            "state": self._state.value,
            "consecutive_failures": self._consecutive_failures,
            "failure_threshold": self._failure_threshold,
            "probe_interval": self._current_probe_interval,
            "max_probe_interval": self._max_probe_interval,
            "half_open_probe_in_flight": self._half_open_probe_in_flight,
        }
