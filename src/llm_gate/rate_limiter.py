"""
AsyncRateLimiter utility for controlling request rates in async contexts

Implements a token bucket-style rate limiter that enforces minimum intervals
between consecutive operations to prevent API rate limit violations.
"""

# pyright: strict
import asyncio
import logging
import time
from types import TracebackType

logger = logging.getLogger(__name__)


class AsyncRateLimiter:
    """
    Async-safe rate limiter that enforces minimum time intervals between operations.

    Uses a simple sliding window approach: tracks the last operation time and
    sleeps if the minimum interval hasn't elapsed since then.

    Thread-safe for asyncio context using asyncio.Lock.

    Example:
        >>> rate_limiter = AsyncRateLimiter(min_interval=10.0)  # 1 request per 10 seconds
        >>> async with rate_limiter:
        ...     await some_api_call()  # Will wait if called too soon after previous call
    """

    def __init__(self, min_interval: float) -> None:
        """
        Initialize rate limiter.

        Args:
            min_interval: Minimum seconds between consecutive operations
                (e.g., 10.0 for 1 request per 10 seconds)
        """
        if min_interval < 0:
            raise ValueError(f"min_interval must be non-negative, got {min_interval}")

        self.min_interval = min_interval
        self.last_call = 0.0
        self.lock = asyncio.Lock()

        # Avoid division by zero when logging
        if min_interval > 0:
            logger.info(
                f"Initialized AsyncRateLimiter with min_interval={min_interval}s "
                f"(max {60.0 / min_interval:.2f} requests/minute)"
            )
        else:
            logger.info(
                f"Initialized AsyncRateLimiter with min_interval={min_interval}s (unlimited)"
            )

    async def acquire(self) -> None:
        """
        Acquire rate limit slot, sleeping if necessary to maintain minimum interval.

        This method blocks until enough time has passed since the last operation.
        """
        async with self.lock:
            now = time.time()
            elapsed = now - self.last_call

            if elapsed < self.min_interval:
                wait_time = self.min_interval - elapsed
                logger.debug(
                    f"Rate limit: waiting {wait_time:.2f}s "
                    f"(elapsed: {elapsed:.2f}s, min: {self.min_interval}s)"
                )
                await asyncio.sleep(wait_time)
            else:
                logger.debug(
                    f"Rate limit: no wait needed "
                    f"(elapsed: {elapsed:.2f}s >= min: {self.min_interval}s)"
                )

            self.last_call = time.time()

    async def __aenter__(self) -> "AsyncRateLimiter":
        """Context manager entry - acquire rate limit slot."""
        await self.acquire()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Context manager exit - nothing to release."""

    def reset(self) -> None:
        """Reset the rate limiter state (for testing or manual control)."""
        self.last_call = 0.0
        logger.debug("Rate limiter reset")

    @property
    def time_since_last_call(self) -> float:
        """Get seconds elapsed since last operation."""
        return time.time() - self.last_call

    @property
    def is_ready(self) -> bool:
        """Check if rate limiter is ready (minimum interval has passed)."""
        return self.time_since_last_call >= self.min_interval
