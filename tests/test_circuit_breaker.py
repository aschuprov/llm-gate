"""Unit tests for llm_gate.circuit_breaker — state machine, backoff, status.

Spec: tests/specs/unit/test_circuit_breaker_spec.md

Determinism: no time.sleep — probe-interval elapse is simulated by rewinding the
breaker's monotonic reference (`_rewind` below).
"""

import time

import pytest

from llm_gate.circuit_breaker import CircuitBreaker, CircuitState


@pytest.fixture
def circuit_breaker() -> CircuitBreaker:
    """CircuitBreaker with default test configuration."""
    return CircuitBreaker(
        failure_threshold=3,
        probe_interval=1.0,  # Short for tests
        max_probe_interval=10.0,
        enabled=True,
    )


def _rewind(cb: CircuitBreaker, interval: float) -> None:
    """Simulate `interval` seconds elapsed since the last failure (monotonic)."""
    cb._last_failure_time = time.monotonic() - (interval + 0.05)


class TestCircuitBreakerStateTransitions:
    """CLOSED/OPEN/HALF_OPEN lifecycle."""

    def test_initial_state_is_closed(self, circuit_breaker: CircuitBreaker) -> None:
        """Circuit breaker starts in CLOSED state"""
        assert circuit_breaker.get_state() == CircuitState.CLOSED
        assert circuit_breaker.get_consecutive_failures() == 0

    def test_closed_allows_execution(self, circuit_breaker: CircuitBreaker) -> None:
        """CLOSED state allows all task execution"""
        assert circuit_breaker.can_execute() is True

    def test_closed_to_open_after_threshold_failures(
        self, circuit_breaker: CircuitBreaker
    ) -> None:
        """CLOSED transitions to OPEN after failure_threshold consecutive failures"""
        # First 2 failures - still CLOSED
        circuit_breaker.record_failure()
        assert circuit_breaker.get_state() == CircuitState.CLOSED
        circuit_breaker.record_failure()
        assert circuit_breaker.get_state() == CircuitState.CLOSED

        # Third failure - transitions to OPEN
        circuit_breaker.record_failure()
        assert circuit_breaker.get_state() == CircuitState.OPEN
        assert circuit_breaker.get_consecutive_failures() == 3

    def test_open_blocks_execution(self, circuit_breaker: CircuitBreaker) -> None:
        """OPEN state blocks task execution"""
        # Trip the circuit breaker
        for _ in range(3):
            circuit_breaker.record_failure()

        assert circuit_breaker.get_state() == CircuitState.OPEN
        assert circuit_breaker.can_execute() is False

    def test_open_to_half_open_after_probe_interval(
        self, circuit_breaker: CircuitBreaker
    ) -> None:
        """OPEN transitions to HALF_OPEN after probe_interval elapses"""
        # Trip the circuit breaker
        for _ in range(3):
            circuit_breaker.record_failure()

        assert circuit_breaker.get_state() == CircuitState.OPEN

        # Simulate probe interval elapsing
        _rewind(circuit_breaker, 1.0)

        # Next can_execute check transitions to HALF_OPEN and allows execution
        assert circuit_breaker.can_execute() is True
        assert circuit_breaker.get_state() == CircuitState.HALF_OPEN

    def test_half_open_allows_single_probe(
        self, circuit_breaker: CircuitBreaker
    ) -> None:
        """HALF_OPEN allows exactly one probe task"""
        # Trip to OPEN, simulate probe interval elapsed
        for _ in range(3):
            circuit_breaker.record_failure()
        _rewind(circuit_breaker, 1.0)

        # First check transitions to HALF_OPEN and allows
        assert circuit_breaker.can_execute() is True
        assert circuit_breaker.get_state() == CircuitState.HALF_OPEN

        # Second check is blocked (probe already in flight)
        assert circuit_breaker.can_execute() is False

    def test_half_open_success_transitions_to_closed(
        self, circuit_breaker: CircuitBreaker
    ) -> None:
        """HALF_OPEN transitions to CLOSED on successful probe"""
        # Trip to OPEN, simulate probe interval elapsed
        for _ in range(3):
            circuit_breaker.record_failure()
        _rewind(circuit_breaker, 1.0)

        # Transition to HALF_OPEN
        circuit_breaker.can_execute()
        assert circuit_breaker.get_state() == CircuitState.HALF_OPEN

        # Record success
        circuit_breaker.record_success()

        # Should be back to CLOSED
        assert circuit_breaker.get_state() == CircuitState.CLOSED
        assert circuit_breaker.get_consecutive_failures() == 0

    def test_half_open_failure_transitions_to_open_with_backoff(
        self, circuit_breaker: CircuitBreaker
    ) -> None:
        """HALF_OPEN transitions to OPEN on failure, with doubled probe interval"""
        # Trip to OPEN, simulate probe interval elapsed
        for _ in range(3):
            circuit_breaker.record_failure()
        _rewind(circuit_breaker, 1.0)

        # Transition to HALF_OPEN
        circuit_breaker.can_execute()
        assert circuit_breaker.get_state() == CircuitState.HALF_OPEN

        # Record failure
        circuit_breaker.record_failure()

        # Should be back to OPEN
        assert circuit_breaker.get_state() == CircuitState.OPEN
        # Probe interval should have doubled
        status = circuit_breaker.get_status()
        assert status["probe_interval"] == 2.0

    def test_success_in_closed_state_resets_failures(
        self, circuit_breaker: CircuitBreaker
    ) -> None:
        """Success in CLOSED state resets consecutive failures"""
        # Some failures, but not enough to trip
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        assert circuit_breaker.get_consecutive_failures() == 2

        # Success resets
        circuit_breaker.record_success()
        assert circuit_breaker.get_consecutive_failures() == 0
        assert circuit_breaker.get_state() == CircuitState.CLOSED

    def test_exponential_backoff_caps_at_max(
        self, circuit_breaker: CircuitBreaker
    ) -> None:
        """Probe interval exponential backoff caps at max_probe_interval"""
        circuit_breaker._max_probe_interval = 4.0
        circuit_breaker._initial_probe_interval = 1.0

        # First OPEN -> HALF_OPEN -> failure loop
        for _ in range(3):
            circuit_breaker.record_failure()
        _rewind(circuit_breaker, 1.0)
        circuit_breaker.can_execute()
        circuit_breaker.record_failure()  # Back to OPEN, interval = 2.0

        # Second loop
        _rewind(circuit_breaker, 2.0)
        circuit_breaker.can_execute()
        circuit_breaker.record_failure()  # Back to OPEN, interval = 4.0 (capped)

        status = circuit_breaker.get_status()
        assert status["probe_interval"] == 4.0

        # Third loop - should stay at max
        _rewind(circuit_breaker, 4.0)
        circuit_breaker.can_execute()
        circuit_breaker.record_failure()

        status = circuit_breaker.get_status()
        assert status["probe_interval"] == 4.0  # Still capped


class TestCircuitBreakerDisabled:
    """Disabled breaker short-circuits everything."""

    def test_disabled_circuit_breaker_always_allows_execution(self) -> None:
        """Disabled circuit breaker always allows execution"""
        circuit_breaker = CircuitBreaker(
            failure_threshold=1,
            enabled=False,  # Disabled
        )

        # Even after failures, should allow execution
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        assert circuit_breaker.can_execute() is True
        assert circuit_breaker.get_state() == CircuitState.CLOSED

    def test_disabled_circuit_breaker_ignores_records(self) -> None:
        """Disabled circuit breaker ignores success/failure records"""
        circuit_breaker = CircuitBreaker(
            failure_threshold=1,
            enabled=False,  # Disabled
        )

        # Record failures and success
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()
        circuit_breaker.record_success()

        # State should remain CLOSED with 0 failures
        assert circuit_breaker.get_state() == CircuitState.CLOSED
        assert circuit_breaker.get_consecutive_failures() == 0


class TestCircuitBreakerStatusAndReset:
    """Status reporting and manual reset."""

    def test_get_status_returns_all_info(self, circuit_breaker: CircuitBreaker) -> None:
        """get_status() returns complete circuit breaker information"""
        circuit_breaker.record_failure()
        circuit_breaker.record_failure()

        status = circuit_breaker.get_status()

        assert status["enabled"] is True
        assert status["state"] == CircuitState.CLOSED.value
        assert status["consecutive_failures"] == 2
        assert status["failure_threshold"] == 3
        assert status["probe_interval"] == 1.0
        assert status["max_probe_interval"] == 10.0
        assert status["half_open_probe_in_flight"] is False

    def test_reset_resets_to_closed_state(self, circuit_breaker: CircuitBreaker) -> None:
        """Manual reset resets circuit breaker to CLOSED state"""
        # Trip the circuit breaker
        for _ in range(3):
            circuit_breaker.record_failure()
        assert circuit_breaker.get_state() == CircuitState.OPEN

        # Reset
        circuit_breaker.reset()

        # Verify reset to initial state
        assert circuit_breaker.get_state() == CircuitState.CLOSED
        assert circuit_breaker.get_consecutive_failures() == 0
        assert circuit_breaker.get_status()["probe_interval"] == 1.0
