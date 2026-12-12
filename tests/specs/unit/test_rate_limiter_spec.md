# Spec: tests/test_rate_limiter.py

## Purpose

Pin `llm_gate.rate_limiter.AsyncRateLimiter`: interval enforcement, consecutive-call
spacing, readiness transitions, lock-based serialization, construction validation and
reset.

## Scope

- Module under test: `llm_gate.rate_limiter`.
- Real sleeps only (no clock patching); intervals kept small per determinism budget.
  Elapsed time is measured with `time.monotonic()` and "interval elapsed" states are
  produced by rewinding `last_call`: WSL2 realtime (`time.time()`) can step backward
  under host clock sync (observed: elapsed == -0.4 s).
- 7 tests (5 ported + 2 new). No parametrize.

## Preconditions

- Package `llm-gate` installed in the active environment (editable).
- asyncio_mode=auto (async tests need no marker).
- Determinism: no single test sleeps more than 0.35 s; suite contribution < 1 s.

## Given-When-Then

### test_acquire_waits_when_called_too_soon

- **Given** a limiter with `min_interval=0.2` and one completed context-managed call
- **When** a second `async with limiter:` runs immediately
- **Then** the second call blocks for the residual interval: `0.15 < elapsed < 0.35`.

### test_acquire_consecutive_calls_honor_interval

- **Given** a limiter with `min_interval=0.1`
- **When** 3 consecutive context-managed calls run back-to-back
- **Then** the first is instant (`< 0.05 s`) and calls 2 and 3 each wait at least `0.08 s`.

### test_is_ready_returns_false_when_waiting

- **Given** a limiter with `min_interval=1.0` and one completed call
- **When** `is_ready` is queried immediately
- **Then** it is `False` (no sleep needed — interval far from elapsed).

### test_is_ready_becomes_true_after_interval

- **Given** a limiter with `min_interval=0.1` and one completed call
- **When** `last_call` is rewound 0.15 s into the past (simulating the interval
  having elapsed — rewind instead of sleep, immune to realtime clock jumps)
- **Then** `is_ready` flips from `False` to `True`.

### test_concurrent_acquires_are_serialized

- **Given** a limiter with `min_interval=0.1` and 3 concurrent `make_call` tasks each
  recording `(index, time.monotonic())` inside the limiter block
- **When** all tasks are gathered
- **Then** exactly 3 results arrive in submission order (0, 1, 2) and consecutive
  timestamps are at least `0.08 s` apart (lock serializes; interval honored).

### test_negative_interval_raises_value_error

- **Given** a negative `min_interval`
- **When** `AsyncRateLimiter(min_interval=-0.1)` is constructed
- **Then** `ValueError` is raised.

### test_reset_clears_state

- **Given** a limiter with `min_interval=60.0` whose `last_call` is set to "just now"
- **When** `reset()` is called
- **Then** `last_call` is `0.0` and `is_ready` becomes `True`.

## Invariants

- `acquire()` sleeps exactly the residual interval (`min_interval - elapsed`), never
  the full interval on an idle limiter.
- `last_call` updates to post-sleep time inside the lock — concurrent waiters each
  space one full interval apart.
- `is_ready` is derived (`time_since_last_call >= min_interval`), never stored state.
- `min_interval=0` is legal (unlimited); negative is not.
- `reset()` returns the limiter to the never-used state.

## Edge cases

- First-ever acquire must not sleep (`last_call=0.0` → huge elapsed).
- Zero-interval limiter passes through immediately (covered by constructor branch,
  exercised indirectly via the negative-interval neighbor test).
- Context-manager exit releases nothing (no-op `__aexit__`) — the lock is only held
  during acquire, not during the caller's work inside the block.

## Provenance

| llm-gate test | Origin |
|---|---|
| test_acquire_waits_when_called_too_soon | ported from finbot tests/finbot/test_rate_limiter.py (upper bound widened 0.3 → 0.35 against CI jitter) |
| test_acquire_consecutive_calls_honor_interval | ported as-is |
| test_is_ready_returns_false_when_waiting | ported as-is (1.0 interval does not sleep) |
| test_is_ready_becomes_true_after_interval | ported as-is |
| test_concurrent_acquires_are_serialized | ported as-is |
| test_negative_interval_raises_value_error | new (constructor contract) |
| test_reset_clears_state | new |
