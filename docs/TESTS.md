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
  multi-case checks loop INSIDE a single test (e.g. missing-required-key loops the 4
  keys; dead-catalog checks 403 AND 404; permanent-4xx loops the 4 exception classes).
  This keeps "N passed" phase gates exactly matching pytest output.

## Mock-seam policy

No real network ever: LLM clients are faked with `AsyncMock`/`SimpleNamespace` seams;
client construction is pinned by patching `llm_gate.gate.AsyncOpenAI` /
`llm_gate.gate.httpx.AsyncClient` (P2+). The `no_real_clients` autouse guard blocks
BOTH `llm_gate.gate.AsyncOpenAI` and `llm_gate.gate.httpx.AsyncClient`; construction
tests re-patch inside the test body — the inner patch wins. Hooks are asserted with
plain `Mock` (`call_count`/`call_args`), never `AsyncMock`.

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
clients faked; deliberately stays DIRECT-only — its fake clients are pre-injected
into `_clients`, so `_get_client` never runs and transport wiring would exercise
nothing while coupling ~20 fallback tests to transport code); `openai_error(status)`
helper (httpx.Request + httpx.Response; factories for openai exception classes);
`no_real_clients` autouse (blocks BOTH `llm_gate.gate.AsyncOpenAI` and
`llm_gate.gate.httpx.AsyncClient` with `side_effect=AssertionError` — construction
tests re-patch inside the test body; inner patch wins).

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
- `asyncio_mode="auto"` + `asyncio_default_fixture_loop_scope="function"` in pyproject.
- caplog always with `caplog.at_level(level, logger="llm_gate.<mod>")`.

## Behavior contract B1-B29 (canonical matrix)

| # | Behavior | Covering tests (file :: name) |
|---|---|--- |
| B1 | Providers in config order; per provider chain [last-good, primary, *fallbacks] dedup; explicit model pins ONE model but cooldown-skip still applies; pinned success still sets affinity | model_fallback :: test_affinity_tries_last_good_model_first, test_explicit_model_override_pins_single_model, test_pinned_model_cooldown_still_skips, test_pinned_model_success_sets_affinity; gate :: TestMultiProvider (4) |
| B2 | Affinity: success sticks provider→model until it fails | model_fallback :: test_affinity_tries_last_good_model_first, test_dead_catalog_entry_skipped_for_hours (second call) |
| B3 | Cooldown store in-memory, key "provider:model" | model_fallback :: test_cooldown_key_is_provider_and_model + every _quota_until assert |
| B4 | 429 with announced window ≥900s → abort retry ladder immediately, skip model until window end, status quota_exhausted; <900s → normal ladder | model_fallback :: parser tests (B14), test_announced_429_quota_skip_full_path, test_announced_429_below_threshold_retries_normally |
| B5 | 429 without announced window → skip model 3600s | model_fallback :: test_unannounced_429_gets_default_quota_skip |
| B6 | 403/404 → skip model 6h (dead catalog) | model_fallback :: test_dead_catalog_entry_skipped_for_hours (checks 403 AND 404) |
| B7 | Terminal failure after retries → skip model 30min | model_fallback :: test_terminal_failure_cools_model_down_30min |
| B8 | Retryable = APIConnection/APITimeout/RateLimit/InternalServerError; permanent = Authentication/BadRequest/PermissionDenied/NotFound/UnprocessableEntity/Conflict; unknown → non-retryable + warning | gate :: TestErrorClassification (7 + permanent-4xx loop test + unknown-warning test) |
| B9 | Backoff initial_retry_delay*2^attempt ±10% jitter; total attempts max_retries+1 | gate :: TestRetryLogic (4) |
| B10 | Response validation (choices missing/empty, content None) → non-retryable failed attempt, next model | gate :: TestResponseValidation (3) |
| B11 | Limiter held across WHOLE retry ladder per model-attempt (semaphore: slot held through backoff; rate limiter: acquisition spacing only) | model_fallback :: TestLimiterScope (acquire-once test + semaphore-order test) |
| B12 | ping(): full chain walk, cooled models skipped+listed, bypasses limiters, max_tokens=3 temperature=0.0 timeout=max(60, t/2), first success wins, errors join first 6, empty→message | gate :: TestPing (5); model_fallback :: TestPingChain (5) |
| B13 | Breaker CLOSED/OPEN/HALF_OPEN, single probe in flight, probe 60→600s doubling | circuit_breaker :: all 14 |
| B14 | Parser regexes verbatim (retryDelay seconds + ISO PT) | model_fallback :: test_parse_retry_delay_google_seconds, ::_iso_duration, ::_absent_returns_none, ::_decimal_seconds |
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
| B27 | load_config/GateConfig round-trip: llm.transports parsed strictly (unknown key inside a transport entry → ValueError); providers+transports fields assert exactly; missing/empty transports section → []; enabled:false → GateConfig([], []) BEFORE parsing either section (0/null still parse); empty/comment-only doc → ([], []); unknown transport ref in YAML passes load_config and surfaces as ValueError at LLMGate init naming both sides | yaml_loader :: test_load_config_happy_path_with_sibling_keys, test_load_config_disabled_returns_empty_gate_config, test_load_config_missing_llm_section_returns_empty, test_load_config_optional_defaults, test_load_config_unknown_transport_key_raises, test_load_config_unknown_transport_reference_surfaces_at_gate_init |
| B28 | Public surface: __all__ == exactly 16 names (set equality), every name resolves to its submodule identity, load_providers ABSENT, __version__ == "0.2.0" | types :: test_public_exports |
| B29 | Log hygiene: client-init line carries provider name + transport name + type ("via transport 'corp-gw' (http)" / "(none) (direct)"); the transport URL appears in NO log record at any level for the init path | gate :: test_transport_log_names_transport_not_url |
