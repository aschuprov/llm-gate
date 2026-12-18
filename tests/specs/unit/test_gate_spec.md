# Spec: tests/test_gate.py

## Purpose

Pin `llm_gate.gate.LLMGate`: constructor validation, the global ordered
`provider:model` ladder, rate limiting, client construction kwargs, initialization
errors, parameter passing, response validation, error result shape, retry ladder,
error classification, provider-init fallback, ping, concurrency limiters, lifecycle
(aclose) and never-raise guards. Provider-down semantics live in
`test_model_routing.py` (B34); this file wires explicit `models=[...]` lists at
routing sites.

## Scope

- Module under test: `llm_gate.gate` (class `LLMGate`, exception `ProviderInitError` —
  imported from `llm_gate.gate`, NOT from the package root).
- Clients faked via `gate._clients[...] = fake` / patched constructors; no network —
  construction is pinned by patching BOTH `llm_gate.gate.AsyncOpenAI` and
  `llm_gate.gate.httpx.AsyncClient`; the autouse guard blocks both; an inner patch
  inside the test body wins.
- 79 tests (39 ported + 40 new). No parametrize — multi-case checks loop inside a test.

## Preconditions

- Package installed editable; asyncio_mode=auto; `two_providers`, `openai_error`,
  `conn_error`, `timeout_error`, `no_real_clients`, `make_transport` fixtures from
  conftest.
- Determinism: every test's total sleep < 0.35 s; rate-limit intervals scaled
  (0.2 / 3x0.1 / 0.3) with proportional lower bounds.

## Given-When-Then

### TestConstructorValidation

#### test_duplicate_provider_names_raise_value_error
- **Given** two ProviderConfigs both named "p1"
- **When** `LLMGate([p1, p1])` is constructed → `ValueError` mentioning duplication.

#### test_blank_provider_name_raises_value_error
- **Given** providers named `""` and `"  "` (loop inside the test)
- **When** `LLMGate([p])` is constructed → `ValueError` for each.

#### test_negative_rate_limit_interval_raises_value_error
- **Given** a provider with `rate_limit_interval=-0.1`
- **When** constructed → `ValueError`.

#### test_max_concurrent_below_one_raises_value_error
- **Given** `max_concurrent=0`
- **When** constructed → `ValueError` (Semaphore(0) would deadlock).

#### test_negative_cooldown_fields_raise_value_error
- **Given** a provider with one of `terminal_cooldown_s` /
  `unavailable_cooldown_s` / `unannounced_rate_limit_cooldown_s` /
  `provider_cooldown_s` set to `-1` (loop over the four fields inside the test)
- **When** constructed → `ValueError` naming BOTH the field and the provider.

#### test_blank_transport_name_raises_value_error
- **Given** transports named `""` and `"  "` (loop inside the test)
- **When** `LLMGate([p], transports=[...])` is constructed → `ValueError` naming the
  bad value.

#### test_duplicate_transport_names_raise_value_error
- **Given** two transports both named "corp"
- **When** constructed → `ValueError` listing the duplicate.

#### test_unknown_transport_reference_raises_value_error
- **Given** a provider whose transport is "corp" (unconfigured), looped with a blank
  `""` reference (G5: blank FAILS, never coerced to direct)
- **When** constructed → `ValueError` naming BOTH the provider and the referenced
  name AND containing "available".

#### test_unreferenced_and_shared_transports_valid
- **Given** (a) `transports=None` with direct providers, (b) a list containing an
  unreferenced transport, (c) two providers referencing one transport
- **When** constructed → all three gates build and `_transports` maps names as
  configured.

#### test_provider_name_with_colon_raises_value_error
- **Given** a provider named `"p1:x"`
- **When** constructed → `ValueError` ("must not contain ':'"): route syntax is
  ambiguous.

#### test_unknown_model_route_provider_raises_value_error
- **Given** provider "p1" and `models=["p2:m1"]`
- **When** constructed → `ValueError` mentioning the unknown provider.

#### test_invalid_reasoning_effort_map_raises_value_error
- **Given** invalid `reasoning_effort_by_model` values looped inside the test:
  a non-mapping (`["low"]`), a non-string effort (`{"m1": 1}`), and a blank
  effort (`{"m1": ""}`)
- **When** `LLMGate(providers, models=["p1:m1"], reasoning_effort_by_model=...)`
  is constructed
- **Then** each raises `ValueError` naming `reasoning_effort_by_model` (bad map
  entries fail fast at the constructor; `validate()` is not extended).

#### test_reasoning_effort_map_defaults_to_empty_storage
- **Given** one gate built without the kwarg and one built with an explicit
  `reasoning_effort_by_model=None`
- **When** constructed
- **Then** both expose `reasoning_effort_by_model == {}` as distinct dicts
- **And** neither construction emits the unused-key warning (no map, no
  warning)
- **And** (same test) a caller-provided mapping is copied: mutating the input
  after construction leaves the gate's storage unchanged.

#### test_unused_reasoning_effort_map_keys_warn
- **Given** caplog at WARNING on `llm_gate.gate`; a gate with `models=["p1:m1"]`
  and `reasoning_effort_by_model={"m1": "low", "typo-model": "high"}`
- **When** constructed
- **Then** construction succeeds and exactly ONE WARNING lists the unused key
  `typo-model` (typo guard; never fails construction).

### TestMultiProvider

#### test_fallback_to_second_provider_on_failure
- **Given** two providers; p1's create raises `AuthenticationError` (401), p2 succeeds
- **When** `complete()` runs
- **Then** `ok=True`, `content` from p2, `provider == "p2"`.

#### test_first_provider_succeeds_no_fallback
- **Given** two providers, both succeeding
- **When** `complete()` runs
- **Then** result comes from p1 and p2's create was never awaited.

#### test_all_providers_fail_returns_error
- **Given** both providers failing with `AuthenticationError`
- **When** `complete()` runs
- **Then** `ok=False`, `error.error_type == "AuthenticationError"`,
  `error.provider` in `{"p1", "p2"}`.

#### test_model_override_uses_custom_model
- **Given** one provider and `models=["p1:custom-model"]`
- **When** `complete(..., model="custom-model")`
- **Then** the override filters the ladder to that route and create received
  `model="custom-model"`.

### TestRateLimiting (intervals scaled per determinism rules; elapsed measured
with time.monotonic() — WSL2 realtime can step backward under host clock sync)

#### test_complete_applies_rate_limiting
- **Given** one provider, `rate_limit_interval=0.2`
- **When** two consecutive `complete()` calls run
- **Then** monotonic elapsed >= 0.15 s (residual interval enforced).

#### test_rate_limiting_with_multiple_calls
- **Given** `rate_limit_interval=0.1`
- **When** 3 consecutive calls run
- **Then** monotonic elapsed >= 0.15 s (two inter-call gaps).

#### test_is_ready_reflects_rate_limiter_state
- **Given** `rate_limit_interval=0.3`
- **When** a call completes; `is_ready` queried immediately, then after rewinding
  the limiter's last-call stamp past the interval (no sleep — immune to
  realtime clock jumps, same trick as the circuit-breaker monotonic rewind)
- **Then** `False` then `True`.

#### test_time_since_last_call_tracks_elapsed
- **Given** `rate_limit_interval=0.2` and one completed call (which stamps
  `last_call > 0`)
- **When** the limiter's last-call stamp is rewound 0.15 s
- **Then** `time_since_last_call >= 0.1`.

### TestClientConstruction (construction pinned by patching BOTH `llm_gate.gate.httpx.AsyncClient` and `llm_gate.gate.AsyncOpenAI`; the autouse guard blocks both — an inner patch inside the test body wins)

#### test_http_transport_passes_proxy_and_never_trusts_env
- **Given** a provider with `transport="corp-gw"` and
  `transports=[TransportConfig(name="corp-gw", type="http", url="http://proxy.test:8080")]`
- **When** `complete()` triggers construction
- **Then** `httpx.AsyncClient` was called once with exactly
  `(proxy="http://proxy.test:8080", trust_env=False, verify=True, timeout=60.0)`
  and `AsyncOpenAI` received the mock's return value as `http_client`.

#### test_direct_transport_still_constructs_httpx_client
- **Given** a direct provider (`transport=None`), looped over timeout in
  (30.0, 120.0) with a fresh gate per value
- **When** construction runs
- **Then** `httpx.AsyncClient` was called once with exactly
  `(trust_env=False, verify=True, timeout=<t>)` and NO proxy key (timeout
  propagation pin), and `AsyncOpenAI` kwargs DO contain `http_client`.
  (Semantics inversion per R3.4 — the OLD test asserted httpx was never called
  and `http_client` absent.)

#### test_extra_headers_passed_as_default_headers
- **Given** `extra_headers={"X-Custom": "yes"}`
- **When** a client is constructed
- **Then** `AsyncOpenAI` kwargs `default_headers == {"X-Custom": "yes"}`.

#### test_client_constructed_with_base_url_api_key_zero_retries
- **When** a client is constructed
- **Then** kwargs: `base_url == provider.api_base_url`, `api_key == "test-key"`,
  `max_retries == 0`.

### TestTransportConstruction (construction pinned by patching BOTH `llm_gate.gate.httpx.AsyncClient` and `llm_gate.gate.AsyncOpenAI`; the autouse guard blocks both — an inner patch inside the test body wins)

#### test_socks5_transport_passes_socks_url
- **Given** a socks5 transport with `url="socks5h://127.0.0.1:1080"`
- **When** construction runs
- **Then** `httpx.AsyncClient` was called once with exactly
  `(proxy="socks5h://127.0.0.1:1080", trust_env=False, verify=True, timeout=60.0)`;
  `http_client` passed on to `AsyncOpenAI`.

#### test_ambient_proxy_env_never_hijacks_direct
- **Given** `monkeypatch.setenv` of `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`
  (mix of http:// and socks5:// values) and a direct provider
- **When** construction runs
- **Then** `httpx` kwargs are exactly `(trust_env=False, verify=True, timeout=60.0)`
  and `"proxy" not in kwargs`.

#### test_tls_kwargs_verify_flag_and_ca_bundle
- **Given** a loop of three gates: (direct, `verify_ssl=False`) → verify is False;
  (http, `ca_bundle="/ca/example.pem"`) → verify is the path; (direct,
  `ca_bundle=...`) → verify is the path
- **When** each constructs
- **Then** TLS is uniform across types; path wins over flag (both-set impossible
  per V11).

#### test_url_env_resolved_lazily_at_first_use
- **Given** (a) `url_env` with the var set (factory auto-setenv) → proxy kwarg
  equals the env value; (b) a fresh gate constructed while the var is UNSET, var
  set afterwards, then `complete()` → resolves (lazy, not init-time); (c) var set
  to `""` → `ProviderInitError` naming provider, transport name, and the env var
  NAME (G6).

#### test_url_env_unset_falls_back_to_next_provider
- **Given** p1 http/url_env with the var delenv'd, p2 direct with fake client
- **When** `complete()` runs
- **Then** `ok=True`, `provider=="p2"`; and (same test) all providers unset →
  `ok=False`, `error.error_type=="ProviderInitError"`; message contains the env
  var NAME and no resolved URL.

#### test_socks_missing_extra_raises_provider_init_error_with_hint
- **Given** Branch A: a single socks5 provider, `httpx` seam flat
  `side_effect=ImportError` (message mirroring the verified httpx text "Using
  SOCKS proxy, but the 'socksio' package is not installed...")
- **When** `complete()` runs
- **Then** `ok=False`, `error_type=="ProviderInitError"`, error contains
  "llm-gate[socks]". Branch B (separate with-block, fresh mocks): p1 socks5 +
  p2 direct with a kwargs-discriminating side_effect (inspects
  `kwargs.get("proxy")` — the direct provider's httpx call carries NO proxy key,
  so a subscript would KeyError-poison p2 — and raises only when a proxy value
  startswith socks5, else returns a mock) → `ok=True` from p2. The discrimination
  is REQUIRED — a flat side_effect would poison p2's direct construction too.

#### test_client_ctor_failure_closes_built_httpx_client
- **Given** a direct provider; `httpx` seam returns a mock with
  `aclose=AsyncMock()`; `AsyncOpenAI` patched with `side_effect=RuntimeError`
- **When** `await gate._get_client(provider)`
- **Then** `pytest.raises(RuntimeError)` AND the httpx mock's `aclose` was awaited
  exactly once AND the provider is in neither `_clients` nor `_http_clients`.

#### test_transport_log_names_transport_not_url
- **Given** an http transport with a credential-shaped url
  ("http://secret-user@proxy.example.invalid:8080"); caplog at INFO on
  `llm_gate.gate`
- **When** construction runs
- **Then** some record contains "via transport 'corp-gw' (http)" AND the URL
  substring appears in NO record (asserted against `caplog.text` — all records,
  not one).

### TestOpenAIInitialization

#### test_client_initialized_once_per_provider
- **Given** one provider; `AsyncOpenAI` patched to return a fake client
- **When** two `complete()` calls run
- **Then** the constructor was called exactly once (cache hit second time).

#### test_missing_api_key_raises_provider_init_error
- **Given** a provider whose `api_key_env` is unset
- **When** `await gate._get_client(provider)` is called
- **Then** `ProviderInitError` matching "API key not available".

### TestAPICalls

#### test_successful_call_returns_content
- **Given** a fake client returning content "Test response content"
- **When** `complete()` runs
- **Then** `ok=True`, `content == "Test response content"`.

#### test_call_passes_all_parameters
- **Given** a fake client; call with 2 messages, `temperature=0.7`,
  `response_format={"type": "json_object"}`
- **Then** create kwargs carry model, messages (len 2), temperature, response_format,
  `timeout == 60.0`.

#### test_first_route_model_is_used
- **Given** model route `p1:provider-default-model` (first route)
- **When** `complete()` without model override
- **Then** create kwargs `model == "provider-default-model"`.

### TestResponseValidation

#### test_missing_choices_fails_and_chain_continues
- **Given** routes `p1:m1`, `p1:m2`; create returns a response WITHOUT `choices`
  for m1, valid for m2
- **When** `complete()` runs
- **Then** `ok=True` from m2, create awaited exactly 2 times (no retry on validation
  failure), and `m1` got a 30-min cooldown (`_quota_until["<p>:m1"] > now + 25*60`).

#### test_empty_choices_fails_and_chain_continues
- Same as above with `choices=[]` for m1.

#### test_none_content_fails_and_chain_continues
- Same as above with `message.content=None` for m1.

### TestErrorHandling

#### test_error_includes_utc_timestamp
- **Given** create raising generic `Exception("API Error")`
- **When** `complete()` fails
- **Then** `error.timestamp` is a tz-aware UTC datetime.

#### test_error_includes_error_type
- **Given** create raising `ValueError("Invalid request")`
- **Then** `error.error_type == "ValueError"`.

#### test_error_includes_error_message
- **Given** create raising `Exception("Rate limit exceeded")`
- **Then** `error.error == "Rate limit exceeded"` (full text preserved).

#### test_error_includes_provider_name
- **Given** provider named "testprovider", create raising
- **Then** `error.provider == "testprovider"`.

### TestRetryLogic

#### test_retry_on_connection_error
- **Given** create fails twice with `APIConnectionError`, then succeeds
  (`max_retries=2`, delay 0.08)
- **When** `complete()` runs
- **Then** `ok=True`, create awaited 3 times, monotonic elapsed >= 0.15 s (backoff
  0.08 + 0.16 minus jitter).

#### test_no_retry_on_auth_error
- **Given** create always raises `AuthenticationError`
- **Then** `ok=False`, `error.error_type == "AuthenticationError"`, awaited once,
  monotonic elapsed < 0.2 s (no backoff slept).

#### test_retry_exhaustion_returns_error
- **Given** create always raises `APITimeoutError` (`max_retries=2`, delay 0.05)
- **Then** `ok=False`, `error_type == "APITimeoutError"`, `retry_attempts == 2`,
  awaited 3 times.

#### test_error_includes_retry_count
- **Given** create always raises `InternalServerError` (`max_retries=3`, delay 0.03)
- **Then** `error.retry_attempts == 3`, awaited 4 times.

### TestErrorClassification (B8)

#### test_connection_error_is_retryable → `_is_retryable_error(APIConnectionError)` is True.
#### test_timeout_error_is_retryable → `APITimeoutError` → True.
#### test_rate_limit_error_is_retryable → `RateLimitError` → True.
#### test_internal_server_error_is_retryable → `InternalServerError` → True.
#### test_auth_error_is_not_retryable → `AuthenticationError` → False.
#### test_bad_request_error_is_not_retryable → `BadRequestError` → False.
#### test_unknown_error_is_not_retryable → `ValueError` (non-openai module) → False.
#### test_permanent_4xx_errors_are_not_retryable
- Loop over `PermissionDeniedError`(403), `NotFoundError`(404),
  `UnprocessableEntityError`(422), `ConflictError`(409) → each False.
#### test_unknown_error_logs_warning
- **Given** caplog at WARNING on `llm_gate.gate`
- **When** an unknown error is classified
- **Then** a WARNING record mentioning the error type is logged and the result is False.

### TestProviderInit (error sites 7)

#### test_missing_api_key_falls_back_to_next_provider
- **Given** p1 without API key env, p2 with a fake client
- **When** `complete()` runs
- **Then** `ok=True`, `provider == "p2"` (init failure does not crash the call).

#### test_all_providers_missing_keys_report_provider_init_error
- **Given** both providers missing keys
- **Then** `ok=False`, `error.error_type == "ProviderInitError"`.

### TestPing (B12 subset)

#### test_ping_returns_ok_result
- **Given** a succeeding fake client
- **Then** `ok=True`, `provider`/`model` set, `latency_ms` float > 0, response "OK".

#### test_ping_returns_error_on_failure
- **Given** create raising `RuntimeError("Connection refused")`
- **Then** `ok=False`, error string contains "RuntimeError".

#### test_ping_handles_no_providers
- **Given** `LLMGate([])`
- **Then** `ok=False`, `error == "No providers configured"`.

#### test_ping_timeout_derived_from_provider_timeout_200
- **Given** `timeout=200.0`
- **Then** create received `timeout == 100.0` (max(60, 200*0.5)).

#### test_ping_timeout_floors_at_60
- **Given** `timeout=60.0`
- **Then** create received `timeout == 60.0` (max(60, 30)).

### TestConcurrencyLimiter (async-native; no executor patches)

#### test_semaphore_created_when_max_concurrent_set
- `max_concurrent=2` → limiter is `asyncio.Semaphore` with `_value == 2`.
#### test_rate_limiter_created_when_no_max_concurrent
- `max_concurrent=None` → limiter is `AsyncRateLimiter`.
#### test_both_limiter_types_in_multi_provider
- Semaphore provider + rate-limiter provider coexist in one gate.
#### test_semaphore_limits_concurrent_calls
- **Given** `max_concurrent=2`, an async create tracking in-flight count with
  `sleep(0.08)`, 5 concurrent `complete()` tasks
- **Then** peak in-flight == 2.
#### test_semaphore_releases_on_success
- `max_concurrent=1`, two sequential successful calls → `_value == 1` after.
#### test_semaphore_releases_on_error
- `max_concurrent=1`, failing create → `_value == 1` after.

### TestLifecycle

#### test_aclose_closes_cached_clients
- **Given** two cached fake clients with AsyncMock `close`
- **When** `aclose()` runs
- **Then** each close awaited once, `_clients` empty.
#### test_aclose_is_idempotent
- Two `aclose()` calls → close still awaited exactly once.
#### test_aclose_with_no_clients_is_noop
- `aclose()` with zero cached clients returns without raising.
#### test_aclose_closes_owned_httpx_clients
- **Given** p1 http-transport + p2 direct, construction driven through
  `complete()` with both seams patched (SDK fake gets `close=AsyncMock`; httpx
  mock return gets `aclose=AsyncMock`)
- **When** `aclose()` runs
- **Then** SDK close awaited once per provider, httpx aclose awaited once per
  provider, both dicts empty; second `aclose()` → all counts still exactly once.
  And (same test, fresh gate) `close`/`aclose` raising on p1's clients does not
  abort the loop: p2's closes still awaited once each, no exception escapes,
  both dicts still clear (warn-and-continue per item).

### TestGuards (never-raise contract; error sites 4/6/8)

#### test_empty_providers_returns_all_providers_failed
- **Given** `LLMGate([])`
- **When** `complete()` runs
- **Then** `ok=False`, `error.error_type == "AllProvidersFailed"` (site 6, no raise),
  and the type is NOT "AssertionError" (cannot be the autouse fixture's guard).

#### test_exhausted_side_effect_swallowed
- **Given** routes `p1:m1`, `p1:m2`; the create side_effect list holds ONE error
  (exhausted on the second call → StopAsyncIteration)
- **When** `complete()` runs
- **Then** no exception escapes; result is `ok=False` with
  `error.error_type == "StopAsyncIteration"` (the mock's exhausted side_effect
  surfaces as a normal terminal error).

#### test_negative_max_retries_reports_max_retries_exceeded
- **Given** `max_retries=-1` (documented: constructor does NOT validate it)
- **When** `complete()` runs
- **Then** `ok=False`, `error.error_type == "MaxRetriesExceeded"` (site 4, and not
  the autouse fixture's "AssertionError"), create never awaited.

## Invariants

- `complete()` NEVER raises for any input or error path — every failure is a
  `CallResult(ok=False, error=CallError(...))`.
- Error-site taxonomy: 3 terminal (`type(e).__name__` + retry_attempts), 4 loop tail
  ("MaxRetriesExceeded"), 5 per-route exhaustion ("AllModelsExhausted"), 6 complete
  exhaustion (last error, or "AllProvidersFailed" when no providers are configured),
  7 init failure ("ProviderInitError"), 8 unexpected exception guard
  (`type(e).__name__`). Sites 1-2 (quota) are pinned in test_model_routing.
- Retry ladder: only retryable openai errors; 429 handling precedes retryability; backoff
  `initial_retry_delay * 2**attempt ± 10%`; total attempts `max_retries + 1`.
- Limiter (Semaphore or AsyncRateLimiter) wraps the WHOLE retry ladder per model.
- Client construction: `max_retries=0` always (retries owned by the gate).
- `trust_env=False` on every constructed httpx client and proxy kwarg never
  present for direct.
- Transport URL never logged; error messages name env var NAMES not values.
- `ProviderInitError` (api key, url_env, socks) never escapes `complete()`.
- A transport is never a fallback tier — recovery stays provider-level.
- One owned httpx client per provider, closed exactly once by `aclose`.
- `reasoning_effort_by_model` is validated at construction (fail fast) and
  stored as a fresh dict (`None` → `{}`); keys matching no configured route
  emit one WARNING and never fail construction. Request application lands with
  the routing tests (Phase 2 / B35).

## Edge cases

- `max_retries=-1` skips the ladder entirely (loop tail error site).
- Validation failures (choices/content) are non-retryable ValueErrors → cooldown +
  next model.
- `ProviderInitError` is raised by `_get_client` but never escapes `complete()`.
- Semaphore-only gates: `time_since_last_call == 0.0`, `is_ready is True`.
- Blank `""` transport ref fails O7 (not coerced to direct).
- Empty-string url_env value = unset (G6).
- Hand-built `TransportConfig` is not re-validated by the gate (type validity is
  loader-only, V4); unreferenced transports allowed.

## Provenance

| llm-gate test | Origin |
|---|---|
| TestMultiProvider (4) | ported from source test_llm_client.py::TestMultiProvider |
| TestRateLimiting (4) | ported (intervals 0.5→0.2, 3x0.3→3x0.1, 1.0→0.3 + proportional bounds) |
| TestOpenAIInitialization (2) | ported (import-error test dropped: openai is a hard dep; ValueError → ProviderInitError) |
| TestAPICalls (3) | ported |
| TestErrorHandling (4) | ported (dict asserts → CallError attributes) |
| TestRetryLogic (4) | ported (retry-count test switched RateLimitError→InternalServerError: unannounced-429 now aborts the ladder) |
| TestErrorClassification (7) | ported |
| TestPing (5) | ported from TestStartupPing ping-shaped tests |
| TestConcurrencyLimiter (6) | ported, async-native rewrite (executor patches deleted) |
| TestConstructorValidation (4), TestClientConstruction (2 + 2 rewritten below), TestResponseValidation (3), permanent-4xx + unknown-warning (2), TestProviderInit (2), TestLifecycle (3), TestGuards (3) | new |
| TestConstructorValidation transport additions (4), TestTransportConstruction (8), test_aclose_closes_owned_httpx_clients | new (T2) |
| test_negative_cooldown_fields_raise_value_error | new (0.3.0 cooldown config; provider_cooldown_s added 0.4.0) |
| test_provider_name_with_colon_raises_value_error, test_unknown_model_route_provider_raises_value_error | new (0.4.0 model routes) |
| test_invalid_reasoning_effort_map_raises_value_error, test_reasoning_effort_map_defaults_to_empty_storage, test_unused_reasoning_effort_map_keys_warn | new (0.5.0 per-model reasoning effort) |

T2 rewrites (semantics changes, provenance retained):
- test_http_transport_passes_proxy_and_never_trusts_env — rewritten from
  test_proxy_provider_constructs_httpx_client (provider.proxy → transport name
  reference; kwargs pin extended to trust_env/verify).
- test_direct_transport_still_constructs_httpx_client — rewritten from
  test_no_proxy_provider_omits_http_client — semantics INVERTED per R3.4: direct
  now CONSTRUCTS an httpx client (trust_env=False) instead of omitting
  http_client; the inversion pins the ambient-env hijack fix.
