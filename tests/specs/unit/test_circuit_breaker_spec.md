# Spec: tests/test_circuit_breaker.py

## Purpose

Pin `llm_gate.circuit_breaker`: `CircuitState` machine (CLOSED/OPEN/HALF_OPEN), the
single-probe-in-flight rule, probe-interval exponential backoff with cap, disabled mode,
status reporting and manual reset.

## Scope

- Module under test: `llm_gate.circuit_breaker`.
- 14 tests: StateTransitions 10, Disabled 2, StatusAndReset 2. All sync.
- NO `time.sleep` anywhere — probe-interval elapse is simulated by rewinding the
  breaker's monotonic reference: `cb._last_failure_time = time.monotonic() - (interval + 0.05)`.

## Preconditions

- Package `llm-gate` installed in the active environment (editable).
- Module fixture `circuit_breaker`: `CircuitBreaker(failure_threshold=3,
  probe_interval=1.0, max_probe_interval=10.0, enabled=True)`.
- Helper `_rewind(cb, interval)` applies the monotonic rewind for the CURRENT probe
  interval.

## Given-When-Then

### test_initial_state_is_closed

- **Given** a fresh breaker
- **When** state is queried
- **Then** it is `CLOSED` with 0 consecutive failures.

### test_closed_allows_execution

- **Given** a fresh breaker
- **When** `can_execute()` is called
- **Then** it returns `True`.

### test_closed_to_open_after_threshold_failures

- **Given** a breaker with `failure_threshold=3`
- **When** 2 failures are recorded, then a 3rd
- **Then** state stays `CLOSED` after the first 2 and becomes `OPEN` after the 3rd,
  with `get_consecutive_failures() == 3`.

### test_open_blocks_execution

- **Given** a breaker tripped OPEN (3 failures)
- **When** `can_execute()` is called
- **Then** it returns `False`.

### test_open_to_half_open_after_probe_interval

- **Given** a breaker tripped OPEN with probe interval 1.0 s
- **When** the monotonic clock reference is rewound past the interval
- **Then** `can_execute()` returns `True` AND the state transitions to `HALF_OPEN`.

### test_half_open_allows_single_probe

- **Given** a breaker in HALF_OPEN entered via probe-interval elapse
- **When** `can_execute()` is called twice
- **Then** the first returns `True` and the second `False` (single probe in flight).

### test_half_open_success_transitions_to_closed

- **Given** a breaker in HALF_OPEN (entered via rewind + `can_execute()`)
- **When** `record_success()` is called
- **Then** state is `CLOSED` and consecutive failures reset to 0.

### test_half_open_failure_transitions_to_open_with_backoff

- **Given** a breaker in HALF_OPEN with current probe interval 1.0 s
- **When** `record_failure()` is called
- **Then** state returns to `OPEN` and `get_status()["probe_interval"]` reports the
  doubled interval 2.0.

### test_success_in_closed_state_resets_failures

- **Given** a CLOSED breaker with 2 recorded failures (below threshold)
- **When** `record_success()` is called
- **Then** consecutive failures reset to 0 while staying `CLOSED`.

### test_exponential_backoff_caps_at_max

- **Given** a breaker reconfigured with `_max_probe_interval=4.0` and
  `_initial_probe_interval=1.0`
- **When** the trip → rewind → probe → fail cycle runs three times (rewinds 1.0, 2.0,
  4.0)
- **Then** the probe interval doubles 1.0 → 2.0 → 4.0 and stays capped at 4.0 on the
  third failure.

### test_disabled_circuit_breaker_always_allows_execution

- **Given** a breaker with `enabled=False`
- **When** failures are recorded and `can_execute()` is called
- **Then** execution is always allowed and the state remains `CLOSED`.

### test_disabled_circuit_breaker_ignores_records

- **Given** a breaker with `enabled=False`
- **When** failures and a success are recorded
- **Then** state remains `CLOSED` with 0 consecutive failures (records are no-ops).

### test_get_status_returns_all_info

- **Given** the fixture breaker with 2 recorded failures
- **When** `get_status()` is called
- **Then** the dict reports `enabled=True`, `state="closed"` (enum VALUE, string),
  `consecutive_failures=2`, `failure_threshold=3`, `probe_interval=1.0`,
  `max_probe_interval=10.0`, `half_open_probe_in_flight=False`.

### test_reset_resets_to_closed_state

- **Given** a breaker tripped OPEN
- **When** `reset()` is called
- **Then** state is `CLOSED`, consecutive failures 0, and probe interval back to the
  initial 1.0.

## Invariants

- CLOSED → (failures >= threshold) → OPEN; failure count only resets on success/reset.
- OPEN → probe interval elapsed (monotonic clock) → HALF_OPEN with exactly one probe
  in flight; further `can_execute()` calls are blocked until the probe resolves.
- HALF_OPEN success → CLOSED, probe interval restored to initial.
- HALF_OPEN failure → OPEN, probe interval doubled up to `max_probe_interval`.
- Disabled breakers short-circuit: `can_execute()` always `True`, records ignored.
- All timing uses `time.monotonic()` (immune to wall-clock jumps).
- `get_state()` returns the `CircuitState` enum member; `get_status()["state"]` its
  string value.

## Edge cases

- Failures beyond the threshold while CLOSED land directly in OPEN on the exact
  threshold failure (no overshoot wait).
- Backoff cap applies repeatedly — interval never exceeds `max_probe_interval` even
  after many HALF_OPEN failures.
- `record_failure()` in OPEN state (probe raced) only increments the counter and logs.
- Manual `reset()` from OPEN restores the INITIAL probe interval (not the backed-off
  one).

## Provenance

| llm-gate test | Origin |
|---|---|
| test_initial_state_is_closed | ported from finbot tests/finbot/test_llm_circuit_breaker.py::TestCircuitBreakerStateTransitions |
| test_closed_allows_execution | ported |
| test_closed_to_open_after_threshold_failures | ported |
| test_open_blocks_execution | ported |
| test_open_to_half_open_after_probe_interval | ported; `time.sleep(1.1)` replaced by monotonic rewind |
| test_half_open_allows_single_probe | ported; sleep replaced by rewind |
| test_half_open_success_transitions_to_closed | ported; sleep replaced by rewind |
| test_half_open_failure_transitions_to_open_with_backoff | ported; sleep replaced by rewind |
| test_success_in_closed_state_resets_failures | ported |
| test_exponential_backoff_caps_at_max | ported; sleeps 1.1/2.1/4.1 replaced by rewinds |
| test_disabled_circuit_breaker_always_allows_execution | ported from ::TestCircuitBreakerDisabled |
| test_disabled_circuit_breaker_ignores_records | ported |
| test_get_status_returns_all_info | ported from ::TestCircuitBreakerStatusAndReset |
| test_reset_resets_to_closed_state | ported |

Dropped finbot coverage: TestCircuitBreakerPoolIntegration (5 tests) — pool wiring is
finbot-orchestration-specific, out of llm-gate scope.
