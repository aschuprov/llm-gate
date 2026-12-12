# Spec: tests/test_hooks.py

## Purpose

Pin `llm_gate.hooks`: the StatsHook/MetricsHook Protocols and the module-level safe
emitters (`emit_stats`, `emit_retry`, `emit_retry_success`, `emit_error`) — None hooks
are no-ops, raising hooks never break the call path, and the gate invokes them at the
contract points (per-attempt stats, retry, retry-success, terminal error).

## Scope

- Modules under test: `llm_gate.hooks` (emitters) exercised through `llm_gate.gate.LLMGate`.
- Hooks are plain `unittest.mock.Mock` (never `AsyncMock`) — the contract is sync-inline.
- 8 tests (all new). No parametrize.

## Preconditions

- Package installed editable; asyncio_mode=auto.
- Gate clients faked via `gate._clients[...] = fake_client(...)`; openai exceptions via
  the `openai_error` / `conn_error` conftest fixtures.
- `no_real_clients` autouse fixture active (no network).

## Given-When-Then

### test_none_hooks_success_path

- **Given** a gate constructed without any hooks and a succeeding fake client
- **When** `complete()` runs
- **Then** it returns `CallResult(ok=True)` with content — None hooks are safe no-ops.

### test_none_hooks_failure_path

- **Given** a gate without hooks whose client raises retryable `APIConnectionError`
  until exhaustion (`max_retries=1`, delay 0.05)
- **When** `complete()` runs
- **Then** it returns `ok=False` without raising — retry and error emitters with a None
  hook are safe no-ops.

### test_success_emits_stats_event

- **Given** a gate with a Mock `stats_hook` and a succeeding client
- **When** `complete(..., agent_type="Agent")` succeeds
- **Then** `record_attempt` is called exactly once with a `CallAttemptEvent` whose
  `status == "success"`, `provider == "p1"`, `model == "m1"`, `agent_type == "Agent"`,
  and `latency_ms` is not None.

### test_model_walk_emits_one_event_per_outcome

- **Given** a gate with a Mock `stats_hook`; provider model `m1` with fallbacks
  `["m2", "m3"]`; create raises an unannounced 429 for `m1`, an `AuthenticationError`
  for `m2`, succeeds for `m3`
- **When** `complete()` walks the chain
- **Then** `record_attempt` received exactly 3 events with statuses
  `["quota_exhausted", "failed", "success"]` for models `["m1", "m2", "m3"]`, and the
  quota event carries `quota_until` ≈ now+3600 (≤ now+3605).

### test_retryable_error_emits_retry

- **Given** a gate with a Mock `metrics_hook`; create fails once with
  `APIConnectionError` then succeeds (`max_retries=2`, delay 0.05)
- **When** `complete(..., agent_type="Agent")` succeeds after one retry
- **Then** `on_retry` was called once with `("p1", "Agent", "APIConnectionError")` and
  `on_error` was never called.

### test_success_after_retry_emits_retry_success

- **Given** the same recovery scenario as above
- **When** the call succeeds on a retry attempt
- **Then** `on_retry_success` was called exactly once with `("p1", "Agent")`.

### test_terminal_error_emits_error

- **Given** a gate with a Mock `metrics_hook`; create always raises
  `AuthenticationError` (permanent, no retries)
- **When** `complete(..., agent_type="Agent")` fails
- **Then** `on_error` was called once with `("p1", "Agent", "AuthenticationError")` and
  `on_retry` was never called.

### test_raising_hooks_swallowed_and_logged

- **Given** a gate whose `stats_hook` and `metrics_hook` are Mocks raising
  `RuntimeError` on every call; create fails once with `APIConnectionError` then
  succeeds
- **When** `complete()` runs under `caplog.at_level(WARNING, logger="llm_gate.hooks")`
- **Then** the call still returns `ok=True` and at least 2 WARNING records from
  `llm_gate.hooks` were logged (one per emitter kind triggered).

## Invariants

- Emitters execute inline (sync) inside the call path — no scheduling, no threads.
- Every emitter None-guards first and wraps the hook call in `try/except Exception`
  with a WARNING log: hook failures can never change a call outcome.
- Hook invocation points: `record_attempt` per provider/model attempt outcome;
  `on_retry` before each backoff sleep; `on_retry_success` when attempt > 0 succeeds;
  `on_error` on terminal failure. Quota-skip of a cooled model emits NOTHING.

## Edge cases

- Recovery on the first attempt (attempt 0) emits `on_retry_success` zero times.
- A model skipped by cooldown produces no stats event (covered in test_model_walk
  semantics; deep pinned in P3 test_model_fallback.py).

## Provenance

| llm-gate test | Origin |
|---|---|
| all 8 | new (hooks are a new llm-gate concept; replaces finbot record_call/Prometheus asserts) |
