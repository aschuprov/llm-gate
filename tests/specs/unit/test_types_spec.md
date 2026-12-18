# Spec: tests/test_types.py

## Purpose

Pin the frozen result/event dataclasses of `llm_gate.types` (`CallError`, `CallResult`,
`PingResult`, `CallAttemptEvent`): immutability, field defaults, success/failure shapes,
the aware-UTC timestamp + epoch-float quota contract, and the public export surface of
the package.

## Scope

- Module under test: `llm_gate.types` (plus the `llm_gate` package `__all__`).
- Public surface and dependency-floor pins: the exact export set/version and
  the `openai` SDK capability the gate relies on.
- Pure dataclass/SDK-introspection tests — no network, no mocks, no async,
  no filesystem.
- Config parsing behavior is covered by `test_config_spec.md`, not here.

## Preconditions

- Package `llm-gate` installed in the active environment (editable).
- 10 tests, all sync. No parametrize — multi-case checks loop inside one test.

## Given-When-Then

### test_call_error_is_frozen

- **Given** a constructed `CallError`
- **When** any field is assigned via `setattr`
- **Then** `dataclasses.FrozenInstanceError` is raised.

### test_call_result_is_frozen

- **Given** a constructed `CallResult`
- **When** any field is assigned via `setattr`
- **Then** `dataclasses.FrozenInstanceError` is raised.

### test_ping_result_is_frozen

- **Given** a constructed `PingResult`
- **When** any field is assigned via `setattr`
- **Then** `dataclasses.FrozenInstanceError` is raised.

### test_call_attempt_event_is_frozen

- **Given** a constructed `CallAttemptEvent`
- **When** any field is assigned via `setattr`
- **Then** `dataclasses.FrozenInstanceError` is raised.

### test_type_field_defaults

- **Given** each type constructed with only its required fields
- **When** default-valued fields are read
- **Then** `CallResult` defaults `content/provider/model/error` to `None`;
  `PingResult` defaults `provider/model/response/error` to `None` and `latency_ms` to `0.0`;
  `CallError` defaults `status_code/provider/model/timestamp/quota_retry_at` to `None` and
  `retry_attempts` to `0`; `CallAttemptEvent` defaults `latency_ms/error_type/quota_until`
  to `None`.

### test_success_result_shape

- **Given** a success `CallResult` (ok, content, provider, model set) and a success
  `PingResult` (ok, provider, model, latency_ms, response set)
- **When** fields are read
- **Then** every field equals the value passed in and both `error` fields are `None`.

### test_failure_result_shape

- **Given** a `CallResult(ok=False, error=CallError(...))` with every `CallError` field set
  explicitly
- **When** fields are read
- **Then** `content` is `None`, `error` is the exact `CallError` instance, and every
  `CallError` field round-trips (`error_type`, `error`, `status_code`, `provider`, `model`,
  `retry_attempts`, `timestamp`, `quota_retry_at`).

### test_call_error_timestamp_aware_utc

- **Given** a `datetime` with `tzinfo=timezone.utc` and a float epoch value
- **When** both are stored in a `CallError`
- **Then** `timestamp` is the same object with `utcoffset() == timedelta(0)`, and
  `quota_retry_at` equals the float epoch seconds.

### test_public_exports

- **Given** the installed `llm_gate` package
- **When** `__all__` and `getattr` are checked
- **Then** `set(llm_gate.__all__)` equals EXACTLY the 19 expected names (set
  equality): `AsyncRateLimiter`, `CallAttemptEvent`, `CallError`, `CallResult`,
  `CircuitBreaker`, `CircuitState`, `GateConfig`, `LLMGate`, `MetricsHook`,
  `ModelRoute`, `PingResult`, `ProviderConfig`, `StatsHook`, `SyncLLMGate`,
  `TransportConfig`, `load_config`, `models_from_list`, `providers_from_dicts`,
  `transports_from_dicts`; each name resolves via `getattr` to the very
  class/function imported from its submodule; `"load_providers"` is NOT in
  `llm_gate.__all__`; and `llm_gate.__version__` equals "0.5.0".

### test_openai_sdk_supports_reasoning_effort

- **Given** the `openai` the dev environment resolves (the declared floor is
  `openai>=1.58.0`; this is a capability check on the resolved SDK, not a
  floor parser)
- **When** `inspect.signature(AsyncCompletions.create).parameters` is read
  (`AsyncCompletions` imported from `openai.resources.chat.completions`)
- **Then** `"reasoning_effort"` is among the parameters — the async client is
  the code path the gate actually calls, and the parameter is native (no
  `extra_body`); no client is constructed, so the autouse no-network guard is
  untouched.

## Invariants

- All four dataclasses are `@dataclass(frozen=True)` — no field is ever writable.
- `CallError.timestamp` is an aware UTC `datetime` (contract: producers must pass
  `datetime.now(timezone.utc)`); `quota_retry_at` is epoch seconds as `float`.
- `CallAttemptEvent.status` is one of `success`, `failed`, `quota_exhausted` (documented
  contract; enforced by producers in later phases).
- Exported names in `__all__` match what the submodules define (no phantom exports).

## Edge cases

- Frozenness must hold for reference-typed fields (`error`, `timestamp`), not just scalars.
- Defaults must not be shared mutable state — all defaulted fields here are immutables.
- `latency_ms == 0.0` default distinguishes "unset" from a measured zero-latency ping.

## Provenance

New tests written for llm-gate (no finbot counterpart — finbot returned `str | error dict`).
test_public_exports rewritten in T3: the v0.1.0 subset check (names appended
per phase) is superseded by exact-set equality over the 16 exported names —
a REMOVAL (`load_providers`) must fail the suite, which a subset check
cannot catch.
test_openai_sdk_supports_reasoning_effort is new in 0.5.0: it pins that the
resolved `openai` exposes the native `reasoning_effort` kwarg the gate passes
(the declared floor `openai>=1.58.0` is enforced by packaging, not by this
test).
