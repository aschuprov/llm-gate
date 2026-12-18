# llm-gate — Test Strategy

Single home for the test architecture: behavior contract, spec-first workflow, mock
seams, determinism rules, and per-file counts.

## Spec-first workflow

Every test file has a spec in `tests/specs/unit/<file>_spec.md` written BEFORE the test
code in the same phase. A spec contains: Purpose / Scope / Preconditions / one
Given-When-Then per named test / Invariants / Edge cases. Hard rules:

- Test names in the spec == test names in code (drift is checked by grep at each phase
  gate).
- Counts are pytest-collected test cases == test functions. NO `parametrize` anywhere —
  multi-case checks loop INSIDE a single test (e.g. missing-required-key loops the 3
  keys; dead-catalog checks 403 AND 404; permanent-4xx loops the 4 exception classes).
  This keeps "N passed" phase gates exactly matching pytest output.

## Mock-seam policy

No real network ever: LLM clients are faked with `AsyncMock`/`SimpleNamespace` seams;
client construction is pinned by patching `llm_gate.gate.AsyncOpenAI` /
`llm_gate.gate.httpx.AsyncClient` (P2+). The `no_real_clients` autouse guard blocks
BOTH `llm_gate.gate.AsyncOpenAI` and `llm_gate.gate.httpx.AsyncClient`; construction
tests re-patch inside the test body — the inner patch wins. Hooks are asserted with
plain `Mock` (`call_count`/`call_args`), never `AsyncMock`.

The pluggable HTTP module adds module-resolution seams instead of new patch targets:
`http_module` tests patch `llm_gate.gate._find_spec` (installability) and
`llm_gate.gate._resolve_http_module` (fake module object). The default path needs no
patching — `_resolve_http_module("httpx")` returns the same `sys.modules` object the
autouse guard already blocks, so every pre-existing construction test survives
unchanged.

### Fixture catalog

In `tests/conftest.py`:

- `make_provider(monkeypatch)` — factory producing a `ProviderConfig` named `name`
  (default `"p1"`); internally does `monkeypatch.setenv(f"{name.upper()}_API_KEY",
  "test-key")`; defaults `rate_limit_interval=0.05`, `max_retries=2`,
  `initial_retry_delay=0.1`, `timeout=60.0`; kwargs override all.
- `response_ns(content)` — OpenAI-response-shaped `SimpleNamespace`
  (`choices=[SimpleNamespace(message=SimpleNamespace(content=content))]`).
- `fake_client(content="OK")` — `SimpleNamespace(chat=SimpleNamespace(completions=
  SimpleNamespace(create=AsyncMock(return_value=response_ns(content)))))`.

Gate-dependent fixtures: `two_providers` ("p1","p2" + gate with both
clients faked and `models=["p1:m1", "p2:m1"]`; deliberately stays DIRECT-only —
its fake clients are pre-injected into `_clients`, so `_get_client` never runs
and transport wiring would exercise nothing while coupling ~20 routing tests to
transport code). No model auto-derivation helper: routing sites pass explicit
literal `models=[...]` lists (clearer intent than magic defaults);
`openai_error(status)`
helper (httpx.Request + httpx.Response; factories for openai exception classes);
`no_real_clients` autouse (blocks BOTH `llm_gate.gate.AsyncOpenAI` and
`llm_gate.gate.httpx.AsyncClient` with `side_effect=AssertionError` — construction
tests re-patch inside the test body; inner patch wins);
`_no_truststore` autouse (neutralizes `llm_gate.gate._load_truststore` to
`lambda: None` — every test starts from the truststore-absent baseline, so TLS
default tests keep asserting `verify=True`; truststore tests re-patch
`_load_truststore` inside the test body — inner patch wins).

`make_transport(monkeypatch)` — factory producing a `TransportConfig`
(default name `"t1"`; `type` always passed explicitly — it determines the test's
meaning). FOOTGUN: passing `url_env="X"` also does
`monkeypatch.setenv("X", "http://env-proxy.test:8080")` (overridable by the caller's
own `setenv`); unset-scenario tests MUST `monkeypatch.delenv(name, raising=False)`
after the factory.

## Determinism rules

- Real-sleep budget: suite target ≤8 s, hard cap 15 s; no single test sleeps >0.35 s.
- Circuit breaker: monotonic rewind `cb._last_failure_time = time.monotonic() -
  (interval + 0.05)` instead of `time.sleep`.
- Rate-limiting intervals scaled down (0.5→0.2, 3×0.3→3×0.1, 1.0→0.3) with proportional
  lower-bound asserts.
- Cooldown asserts are RANGES captured immediately before assert: quota
  (now, now+delay+5]; 6h > now+5*3600; 30min > now+25*60; unannounced ≤ now+3605.
- Ordering: message-tag lists, not clocks.
- Sync-façade tests coordinate threads ONLY via `threading.Event` with bounded
  waits (`wait(5)` asserted True). No `threading.active_count()` assertions;
  worker-exit checks poll `threading.enumerate()` BY NAME with a ≤2 s bound.
  Exactly one negative wait exists in the suite — 0.2 s, proving close() is
  still draining while an in-flight call is parked; every other wait must
  succeed within its bound.
- Blocking fakes inside the worker loop park via
  `run_in_executor(None, evt.wait, 10)` — BOUNDED, never a bare `evt.wait()`:
  executor threads are non-daemon, so an unbounded park would hang pytest at
  interpreter exit even after the assert passes (the event is set after the
  assert to release the parked thread).
- `close()` dead-worker loop windows (aclose submit on a stopped loop, stop on
  a closed loop) are guarded in CODE (bounded `result(timeout=5)`, guarded
  `call_soon_threadsafe`) and intentionally NOT test-pinned — the crash-test
  spec documents the expected `Task was destroyed` stderr noise instead.
- `asyncio_mode="auto"` + `asyncio_default_fixture_loop_scope="function"` in pyproject.
- caplog always with `caplog.at_level(level, logger="llm_gate.<mod>")`.

## Per-file counts (246 total)

| File | N | Focus |
|---|---|---|
| test_gate.py | 79 | construction validation, retry ladder, transports, TLS kwargs, lifecycle |
| test_model_routing.py | 54 | global priority ladder, provider-down recursion/skip, quota-window parsing, cooldown semantics, per-model reasoning effort |
| test_sync.py | 16 | SyncLLMGate façade: worker lifecycle, close drain, passthroughs |
| test_circuit_breaker.py | 14 | bundled breaker state machine |
| test_config.py | 21 | strict provider parsing, ModelRoute, models_from_list, reasoning-effort map helper |
| test_types.py | 10 | public surface: exports, versions, result shapes, openai SDK capability pin |
| test_transport.py | 9 | strict transport parsing, URL rules, TLS contradiction |
| test_validate.py | 8 | validate() preflight: env resolution, transport shape, ordering |
| test_yaml_loader.py | 12 | YAML onboarding round-trip incl. llm.models and the reasoning-effort map; template drift guard |
| test_http_module.py | 8 | http_module selection, truststore precedence, log hygiene |
| test_hooks.py | 8 | hook protocols swallow exceptions |
| test_rate_limiter.py | 7 | bundled limiter spacing |

## Behavior contract B1-B35 (canonical matrix)

| # | Behavior | Covering tests (file :: name) |
|---|---|--- |
| B1 | Global priority ladder: `llm.models` order is priority on every call; explicit `complete(model=...)` filters the configured routes preserving order (an unlisted model is not callable → AllModelsExhausted); quota-skip still applies to a pinned route | model_routing :: test_global_priority_walks_models_in_list_order, test_first_model_success_short_circuits_walk, test_explicit_model_override_filters_routes, test_override_with_unlisted_model_returns_exhausted, test_override_filters_global_list_preserving_order, test_pinned_model_cooldown_still_skips; gate :: TestMultiProvider (4) |
| B2 | No affinity: a later-route success never promotes that route on the next call | model_routing :: test_no_affinity_last_good_not_promoted, test_dead_catalog_entry_skipped_for_hours (second call) |
| B3 | Cooldown store in-memory, key "provider:model" | model_routing :: test_cooldown_key_is_provider_and_model + every _quota_until assert |
| B4 | 429 with announced window ≥900s → abort retry ladder immediately, skip model until window end, status quota_exhausted; <900s → normal ladder | model_routing :: parser tests (B14), test_announced_429_quota_skip_full_path, test_announced_429_below_threshold_retries_normally |
| B5 | 429 without announced window → skip model 3600s | model_routing :: test_unannounced_429_gets_default_quota_skip |
| B6 | 403/404 → skip model 6h (dead catalog) | model_routing :: test_dead_catalog_entry_skipped_for_hours (checks 403 AND 404) |
| B7 | Terminal failure after retries → skip model 30min | model_routing :: test_terminal_failure_cools_model_down_30min |
| B8 | Retryable = APIConnection/APITimeout/RateLimit/InternalServerError; permanent = Authentication/BadRequest/PermissionDenied/NotFound/UnprocessableEntity/Conflict; unknown → non-retryable + warning | gate :: TestErrorClassification (7 + permanent-4xx loop test + unknown-warning test) |
| B9 | Backoff initial_retry_delay*2^attempt ±10% jitter; total attempts max_retries+1 | gate :: TestRetryLogic (4) |
| B10 | Response validation (choices missing/empty, content None) → non-retryable failed attempt, next route | gate :: TestResponseValidation (3) |
| B11 | Limiter held across WHOLE retry ladder per model-attempt (semaphore: slot held through backoff; rate limiter: acquisition spacing only) | model_routing :: TestLimiterScope (acquire-once test + semaphore-order test) |
| B12 | ping(): global ladder walk, quota- and provider-down-skipped routes skipped+listed, bypasses limiters, max_tokens=3 temperature=0.0 timeout=max(60, t/2), first success wins, errors join first 6, empty→message | gate :: TestPing (5); model_routing :: TestPingChain (6) |
| B13 | Breaker CLOSED/OPEN/HALF_OPEN, single probe in flight, probe 60→600s doubling | circuit_breaker :: all 14 |
| B14 | Parser regexes verbatim (retryDelay seconds + ISO PT) | model_routing :: test_parse_retry_delay_google_seconds, ::_iso_duration, ::_absent_returns_none, ::_decimal_seconds |
| B15 | TransportConfig model: 6 fields, defaults verify_ssl=True / url_env=None / ca_bundle=None; get_url() = literal url (truthiness — blank "" falls through) else os.environ.get(url_env) at call time else None; empty-string env value resolves falsy (treated as unset downstream, G6) | transport :: test_transport_config_defaults, test_get_url_literal_env_and_direct |
| B16 | transports_from_dicts entry shape: unknown key → ValueError naming key + sorted allowed set; missing name/type → ValueError with label (entry name if present else #<i>); type not in {direct, http, socks5} → ValueError naming value + the 3 allowed; valid entries round-trip in input order; blank/duplicate names PARSE fine (gate-init concern — provider-split parity) | transport :: test_transports_from_dicts_happy_path, test_transports_from_dicts_unknown_key_raises, test_transports_from_dicts_missing_required_key_raises, test_transports_from_dicts_unknown_type_raises, test_loader_leaves_name_checks_to_gate |
| B17 | URL rules per type: direct forbids url AND url_env; http/socks5 require exactly one of url/url_env (both → error, neither → error); literal url scheme must match type (http: http:// https://; socks5: socks5:// socks5h://); scheme check applies to url only, NEVER to the url_env value | transport :: test_transports_from_dicts_url_rules |
| B18 | TLS contradiction at load: verify_ssl falsy (False / 0 / null) combined with ca_bundle set → ValueError; absent verify_ssl + ca_bundle parses (only explicit falsy triggers) | transport :: test_transports_from_dicts_tls_contradiction_raises |
| B19 | Gate init transport validation O5-O7: blank transport name → ValueError naming it; duplicate transport names → ValueError listing them; provider.transport not resolving (unknown OR blank "" — G5, never coerced to direct) → ValueError naming provider AND referenced name AND the available set; transports=None ≡ [] ≡ all-direct; unreferenced and shared transports valid | gate :: test_blank_transport_name_raises_value_error, test_duplicate_transport_names_raise_value_error, test_unknown_transport_reference_raises_value_error, test_unreferenced_and_shared_transports_valid |
| B20 | Per-type httpx kwargs: EVERY provider gets a gate-built httpx.AsyncClient(timeout=provider.timeout, trust_env=False, verify=<resolved TLS>) passed as http_client= to AsyncOpenAI (api_key/base_url/max_retries=0/default_headers shape unchanged); proxy=<resolved url> ONLY for http/socks5, ABSENT key for direct; timeout propagates verbatim (two values pinned) | gate :: test_direct_transport_still_constructs_httpx_client, test_http_transport_passes_proxy_and_never_trusts_env, test_socks5_transport_passes_socks_url, test_extra_headers_passed_as_default_headers, test_client_constructed_with_base_url_api_key_zero_retries |
| B21 | Direct determinism (INVERSION of pre-0.2.0 omit-http_client semantics): ambient HTTP_PROXY/HTTPS_PROXY/ALL_PROXY set in the environment → direct client still gets NO proxy kwarg and trust_env=False — ambient env can never hijack a provider | gate :: test_ambient_proxy_env_never_hijacks_direct, test_direct_transport_still_constructs_httpx_client |
| B22 | TLS kwargs matrix at construction: verify_ssl=False → verify=False; ca_bundle → verify=<path> (path wins over flag); defaults → verify=True passed explicitly (G2 single code path); TLS fields apply to direct transports too | gate :: test_tls_kwargs_verify_flag_and_ca_bundle |
| B23 | Lazy url_env: resolved at FIRST client construction, never at gate init or load; var set (even set after gate construction) → resolved URL in proxy kwarg; unset OR empty-string value → ProviderInitError naming provider + transport + env var NAME (never a value); failure → CallResult(ok=False, error_type="ProviderInitError") with fallback to next provider — complete() never raises | gate :: test_url_env_resolved_lazily_at_first_use, test_url_env_unset_falls_back_to_next_provider |
| B24 | socks5 without the [socks] extra: ImportError at httpx construction → ProviderInitError containing "llm-gate[socks]" → error_type="ProviderInitError" + provider fallback; direct/http providers never require socksio (lazy failure surface) | gate :: test_socks_missing_extra_raises_provider_init_error_with_hint |
| B25 | Ctor-failure leak seal: AsyncOpenAI(...) rejects → the gate-built httpx client's aclose awaited EXACTLY once, exception propagates, client enters no registry | gate :: test_client_ctor_failure_closes_built_httpx_client |
| B26 | Lifecycle ownership: _http_clients registry one client per provider (shared transport still one each); aclose() closes SDK clients then owned httpx clients (each awaited exactly once, warn-and-continue per item), clears BOTH dicts; second aclose() is a no-op | gate :: test_aclose_closes_owned_httpx_clients |
| B27 | load_config/GateConfig round-trip: llm.transports and llm.models parsed strictly; providers+transports+models fields assert exactly; models preserve order and split the FIRST colon only; unquoted `- p: m` mapping → quoting hint; missing/empty sections → []; enabled:false → GateConfig([], [], []) BEFORE parsing any section (0/null still parse); empty/comment-only doc → ([], [], []); unknown transport ref in YAML passes load_config and surfaces as ValueError at LLMGate init naming both sides | yaml_loader :: test_load_config_happy_path_with_sibling_keys, test_load_config_disabled_returns_empty_gate_config, test_load_config_missing_llm_section_returns_empty, test_load_config_optional_defaults, test_load_config_unknown_transport_key_raises, test_load_config_unknown_transport_reference_surfaces_at_gate_init, test_load_config_parses_models_section, test_load_config_flags_unquoted_model_mapping, test_example_config_template_matches_current_schema |
| B28 | Public surface: __all__ == exactly 19 names (set equality), every name resolves to its submodule identity (SyncLLMGate included), load_providers ABSENT, __version__ == "0.5.0" | types :: test_public_exports |
| B29 | Log hygiene: client-init line carries the http module name + provider name + transport name + type ("building httpx.AsyncClient for provider 'p1'", "via transport 'corp-gw' (http)" / "(none) (direct)"); the transport URL appears in NO log record at any level for the init path | gate :: test_transport_log_names_transport_not_url; http_module :: test_client_init_log_names_module_never_url |
| B30 | http_module selection: ctor rejects unknown names (message lists httpx AND httpx2) and uninstalled modules (message names the pip extra `llm-gate[httpx2]`); default path builds via the module-level httpx (same sys.modules object — autouse patch keeps gating); httpx2 path builds via the resolved module with IDENTICAL kwargs (timeout, trust_env=False, verify, proxy for routed) and AsyncOpenAI receives that client as http_client; truststore precedence ca_bundle > verify_ssl=False > truststore(httpx only) > True, httpx2 path never sees the SSLContext; real truststore loader yields an ssl.SSLContext on the httpx path; GATE-level import invariant: a default-path gate call does not (re)import httpx2 (openai imports httpx2 transitively at conftest import, so the pin is delitem-scrub then never-reimport — NOT process-level absence) | http_module :: all 8 |
| B31 | Cooldowns as config: ProviderConfig defaults == former constants (1800/21600/3600, honour True) + provider_cooldown_s=300; strict parse round-trips all 5 _s keys; ctor rejects negative _s values naming provider AND field; each field overrides its window (terminal/unavailable/provider via _quota_until/_provider_down_until ranges, unannounced via quota_retry_at); honour_announced_quota=False → announced 429 runs the normal ladder, final error has quota_retry_at None and no announced-window entry; 0 disables — the route is RE-attempted on the NEXT complete() (same call still moves the walk; provider-down still skipped same-call via down_this_call); reset_cooldowns() clears BOTH _quota_until and _provider_down_until | config :: test_provider_config_cooldown_defaults, test_providers_from_dicts_accepts_cooldown_keys; gate :: test_negative_cooldown_fields_raise_value_error; model_routing :: test_custom_terminal_cooldown_field_used, test_custom_unavailable_cooldown_field_used, test_custom_unannounced_rate_limit_cooldown_field_used, test_honour_announced_quota_false_runs_normal_ladder, test_zero_cooldown_retried_on_next_complete, test_reset_cooldowns_clears_quota_and_provider_down |
| B32 | validate() preflight: no network, no env writes, no client construction; empty list when everything resolvable; per provider — API key env unset OR empty → message naming provider + env NAME (never a value); referenced http/socks5 transport with unset/empty url_env → message naming transport + env (literal-url and direct transports contribute nothing); pass 2 walks ALL transports — unknown type, direct with url fields, http/socks5 without exactly one URL source; output is config order (providers then transports), first-occurrence dedup (shared transport reports once) | validate :: all 8; sync :: test_validate_passthrough_matches_inner_gate |
| B33 | SyncLLMGate façade: ctor returns only after the inner gate is ready on the worker thread's OWN loop (named daemon thread, loop running, inner is LLMGate); `models` forwarded through the worker; custom thread_name used by worker AND hooks fire there; inner ctor ValueError re-raised on the CALLING thread with the worker cleaned up; complete() forwards args verbatim (model, temperature, response_format, timeout, agent_type) and never raises on provider failure; 8 concurrent caller threads all succeed; after close → RuntimeError; inside a running loop → RuntimeError; close() drains in-flight calls cooperatively (0.2 s negative proof, then release → ok result with released content; NEVER cancels), inner aclose exactly once, idempotent, worker stopped + loop not running; `with` block closes on exit; reset_cooldowns clears both inner maps / validate passthroughs match the inner gate; worker death mid-call → later complete returns GateClosed CallResult; worker crash with a parked call → straggler completes with WorkerThreadLost after the join | sync :: all 16 |
| B34 | Provider-down short-circuit (0.4.0): APIConnectionError (exact type name, NOT isinstance — APITimeoutError subclasses it) or any HTTP 5xx on the final ladder error marks the provider down → all of its remaining routes are skipped for the rest of the call and for provider_cooldown_s (default 300; after the window the next complete() re-probes once); NO per-model cooldown is written, so recovery re-probes the same route first; APITimeoutError stays per-model; ProviderInitError skips the provider's routes for this call without a timed window (env may heal); provider_cooldown_s=0 still skips the remainder of the same call via a call-local set; empty models with providers logs one ctor WARNING and complete() returns AllModelsExhausted | model_routing :: test_connection_error_skips_remaining_provider_routes_this_call, test_five_xx_marks_provider_down, test_interleaved_provider_down_skips_scattered_routes, test_provider_down_cooldown_recovers_next_call, test_zero_provider_cooldown_skips_only_within_call, test_apitimeout_is_per_model_not_provider_down, test_five_xx_aborts_provider_but_other_providers_continue, test_provider_init_error_skips_provider_routes_this_call, test_empty_models_returns_all_models_exhausted, test_providers_without_models_warns |
| B35 | Per-model reasoning effort (0.5.0): optional `reasoning_effort_by_model` map on both gates (default None = unchanged; ctor fail-fast on a non-mapping or blank model id/effort, unused ids log one WARNING); keys are plain model ids, values verbatim passthrough; applied per route only to mapped models; explicit `reasoning_effort=` wins, explicit `None` omits the field (never sends null); unmapped models never receive it; every retry attempt of a mapped route carries it; 400 falls through to the next route; same model id under two providers both get it; pinned route gets it; `ping()` never sends the field; YAML `llm.reasoning_effort_by_model` round-trips (absent -> None, invalid fails at load); sync façade forwards the map | config :: test_reasoning_effort_map_passes_through_copy, test_reasoning_effort_map_none_returns_none, test_reasoning_effort_map_rejects_invalid_shape; gate :: test_invalid_reasoning_effort_map_raises_value_error, test_reasoning_effort_map_defaults_to_empty_storage, test_unused_reasoning_effort_map_keys_warn; model_routing :: test_mapped_model_receives_reasoning_effort, test_unmapped_model_in_same_walk_gets_no_field, test_no_map_leaves_create_params_unchanged, test_explicit_kwarg_overrides_map_including_none, test_every_retry_attempt_carries_reasoning_effort, test_400_on_mapped_route_falls_through_to_next_route, test_same_model_id_under_two_providers_both_get_field, test_pinned_model_override_still_gets_map_entry, test_ping_uses_minimal_params; sync :: test_constructor_forwards_reasoning_effort_map; yaml_loader :: test_load_config_parses_reasoning_effort_map; types :: test_openai_sdk_supports_reasoning_effort |
