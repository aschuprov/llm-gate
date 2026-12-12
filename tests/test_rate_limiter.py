"""Unit tests for llm_gate.rate_limiter.AsyncRateLimiter.

Spec: tests/specs/unit/test_rate_limiter_spec.md
"""

import asyncio
import time

import pytest

from llm_gate.rate_limiter import AsyncRateLimiter


class TestAsyncRateLimiter:
    """Core rate limiting behavior.

    Elapsed time is measured with time.monotonic() and "interval elapsed" states
    are produced by rewinding last_call: the realtime clock can step backward
    under host clock sync.
    """

    async def test_acquire_waits_when_called_too_soon(self) -> None:
        """Verify acquire waits when called before min_interval has elapsed."""
        limiter = AsyncRateLimiter(min_interval=0.2)

        # First call
        async with limiter:
            pass

        # Second call should wait
        start = time.monotonic()
        async with limiter:
            pass
        elapsed = time.monotonic() - start

        # Should have waited approximately 0.2 seconds
        assert 0.15 < elapsed < 0.35

    async def test_acquire_consecutive_calls_honor_interval(self) -> None:
        """Verify multiple consecutive calls respect min_interval."""
        limiter = AsyncRateLimiter(min_interval=0.1)
        call_times = []

        for _ in range(3):
            start = time.monotonic()
            async with limiter:
                call_times.append(time.monotonic() - start)

        # First call should be instant
        assert call_times[0] < 0.05
        # Subsequent calls should wait
        assert call_times[1] >= 0.08
        assert call_times[2] >= 0.08

    async def test_is_ready_returns_false_when_waiting(self) -> None:
        """Verify is_ready returns False when called too soon."""
        limiter = AsyncRateLimiter(min_interval=1.0)

        async with limiter:
            pass

        # Immediately after, should not be ready
        assert limiter.is_ready is False

    async def test_is_ready_becomes_true_after_interval(self) -> None:
        """Verify is_ready becomes True after min_interval elapses."""
        limiter = AsyncRateLimiter(min_interval=0.1)

        async with limiter:
            pass

        assert limiter.is_ready is False

        # Simulate the interval having elapsed (rewind instead of sleeping -
        # immune to realtime clock jumps)
        limiter.last_call = time.time() - 0.15

        assert limiter.is_ready is True

    async def test_concurrent_acquires_are_serialized(self) -> None:
        """Verify concurrent calls are properly serialized by lock."""
        limiter = AsyncRateLimiter(min_interval=0.1)
        results = []

        async def make_call(index: int) -> None:
            async with limiter:
                results.append((index, time.monotonic()))
                await asyncio.sleep(0.01)

        # Launch multiple concurrent calls
        tasks = [make_call(i) for i in range(3)]
        await asyncio.gather(*tasks)

        # Verify calls were serialized (order preserved)
        assert len(results) == 3
        assert results[0][0] == 0
        assert results[1][0] == 1
        assert results[2][0] == 2

        # Verify timing respects rate limit
        time_diff_1 = results[1][1] - results[0][1]
        time_diff_2 = results[2][1] - results[1][1]
        # Should be at least 0.1 seconds between calls
        assert time_diff_1 >= 0.08
        assert time_diff_2 >= 0.08

    def test_negative_interval_raises_value_error(self) -> None:
        """Verify negative min_interval is rejected at construction."""
        with pytest.raises(ValueError, match="non-negative"):
            AsyncRateLimiter(min_interval=-0.1)

    def test_reset_clears_state(self) -> None:
        """Verify reset() returns the limiter to the never-used state."""
        limiter = AsyncRateLimiter(min_interval=60.0)

        limiter.last_call = time.time()
        assert limiter.is_ready is False

        limiter.reset()

        assert limiter.last_call == 0.0
        assert limiter.is_ready is True
