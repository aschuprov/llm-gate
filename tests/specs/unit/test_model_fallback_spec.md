# Spec: tests/test_model_fallback.py

## Purpose

Pin the model-fallback and quota-semantics core of `llm_gate.gate.LLMGate` (behaviors
B1-B7, B11, B12, B14): quota retry-delay parsing, the per-provider model chain walk
(quota-exhausted model skipped until its window expires), model affinity, explicit
model pinning, dead-catalog (403/404) and terminal-failure cooldowns, announced vs
unannounced 429 decision path, limiter scope across the retry ladder, and ping()'s
full-chain walk. Covers error sites 1 (429 announced >= 900s → "QuotaExhausted") and
2 (429 unannounced → "RateLimitError" + 1h skip), completing the §1.8 inventory.

## Scope

- Module under test: `llm_gate.gate.LLMGate` (static parser `_parse_quota_retry_delay`,
  `complete()`, `ping()`, internal `_execute_call` for the direct unannounced-429 port).
- 26 tests (13 ported + 13 new): 4 parser (module-level, sync), 5 quota semantics +
  10 chain walk (module-level, async), `TestLimiterScope` (2), `TestPingChain` (5).
  No parametrize — multi-case checks loop inside a single test.
- Chain-walk providers are named "google" with model "primary" and fallbacks
  ["second", "third"] (source-suite parity); clients faked via `gate._clients[...]`;
  hooks asserted with plain `Mock`.

## Preconditions

- Package installed editable; asyncio_mode=auto; conftest fixtures `make_provider`,
  `fake_client`, `openai_error`, `timeout_error`, `conn_error`, `no_real_clients`.
- Determinism: every test's total sleep < 0.35 s; cooldown windows asserted as RANGES
  captured immediately before the assert — quota (now, now+delay+5]; 6h > now+5*3600;
  30min > now+25*60; unannounced <= now+3605; announced full-path window
  (now+39000, now+39200] for a 39064 s delay.
- `openai_error(429, message)` yields `RateLimitError` whose `str(e)` carries the
  message verbatim (verified: the parser runs on `str(e)`).

## Given-When-Then

### Parser (B14) — module level

#### test_parse_retry_delay_google_seconds (ported)
- **Given** a 429 body containing `'retryDelay': '39064s'`
- **When** `_parse_quota_retry_delay` runs
- **Then** 39064.0. In the same test (gate-condition, no extra test): `'0s'` → 0.0 and
  `'PT'` → 0.0, pinning the falsiness semantics — a zero window routes to the
  UNANNOUNCED branch (documented intent; prevents a silent "fix" to `is not None`).

#### test_parse_retry_delay_iso_duration (ported)
- **Given** `'retryDelay': 'PT10H51M'` → 10*3600 + 51*60 = 39060.0.

#### test_parse_retry_delay_absent_returns_none (ported)
- **Given** a 429 body without any retryDelay → None.

#### test_parse_retry_delay_decimal_seconds (new)
- **Given** `'retryDelay': '12.5s'` → 12.5 (fractional seconds parse; < 900 → normal
  ladder, not quota skip).

### Quota semantics (B4-B7, error sites 1-2) — module level

#### test_unannounced_429_gets_default_quota_skip (ported)
- **Given** a client whose create raises `RateLimitError` (429) WITHOUT a parseable
  window; `_execute_call` invoked directly (source-suite seam adaptation)
- **When** the call executes
- **Then** `ok=False`, `error.error_type == "RateLimitError"`,
  `error.status_code == 429`, `now < error.quota_retry_at <= now + 3605`,
  create awaited exactly once (site 2; no retry ladder).

#### test_announced_429_quota_skip_full_path (new, error site 1)
- **Given** provider "google" (primary + second, `max_retries=2`), stats hook `Mock`;
  create raises 429 `'retryDelay': '39064s'` for "primary", succeeds for "second"
- **When** `complete()` runs
- **Then** ok=True from "second"; "primary" consumed exactly ONE create call (ladder
  aborted immediately despite retryable RateLimitError); stats event
  `status="quota_exhausted"` with `quota_until` in (now+39000, now+39200] and
  `error_type="QuotaExhausted"`; `_quota_until["google:primary"]` in the same range.

#### test_announced_429_below_threshold_retries_normally (new, B4)
- **Given** create raises 429 `'retryDelay': '800s'` for "primary" (< 900 s threshold,
  `max_retries=2`, backoff 0.05), succeeds for "second"
- **When** `complete()` runs
- **Then** ok=True from "second"; "primary" consumed THREE create calls (normal retry
  ladder), then the chain fell back; `_quota_until["google:primary"] > now + 25*60`
  (generic 30-min cooldown, NOT the 800 s window).

#### test_dead_catalog_entry_skipped_for_hours (ported, B6 — loops 403 AND 404)
- For status in (403, 404): first complete() → ok from "second", models called
  ["primary", "second"], `_quota_until["google:primary"] > now + 5*3600`; second
  complete() → "primary" not re-probed (models ["second"] only).

#### test_terminal_failure_cools_model_down_30min (ported, B7)
- **Given** "primary" raises `APITimeoutError` (`max_retries=0` → terminal), "second" ok
- **Then** first complete() ok with models ["primary", "second"],
  `_quota_until["google:primary"] > now + 25*60`; second complete() → ["second"] only.

### Chain walk (B1-B3) — module level

#### test_quota_exhaustion_switches_to_next_model (ported)
- **Given** "primary" raises announced 429 (39064 s), "second" succeeds
- **Then** ok, models ["primary", "second"], `_model_affinity["google"] == "second"`,
  `now < _quota_until["google:primary"] <= now + 39069`.

#### test_skipped_quota_model_not_called_again (ported)
- **Given** `_quota_until["google:primary"]` pre-injected to now+3600, create always ok
- **Then** models ["second"] only.

#### test_affinity_tries_last_good_model_first (ported, B1/B2)
- **Given** `_model_affinity["google"] = "third"` pre-set
- **Then** models ["third"] only (chain dedup: affinity, primary, fallbacks).

#### test_explicit_model_override_pins_single_model (ported, B1)
- **Given** `complete(..., model="third")`
- **Then** models ["third"] only.

#### test_all_models_failed_returns_error (ported)
- **Given** create always raises `Exception("boom")` (`max_retries=0`)
- **Then** ok=False, `error.error_type == "Exception"`, models
  ["primary", "second", "third"] (full walk).

#### test_all_models_cooled_returns_all_models_exhausted (ported; source name
test_ping_reports_failure_when_chain_empty — chain semantics survive, error site 5)
- **Given** all three model keys pre-cooled; create side_effect AssertionError
- **Then** ok=False, `error.error_type == "AllModelsExhausted"`,
  `error.provider == "google"`, create NEVER awaited.

#### test_winning_provider_and_model_reported (ported; source test_meta_out_reports_winning_model)
- **Given** "primary" fails generically, "second" succeeds
- **Then** ok=True, `result.provider == "google"`, `result.model == "second"`
  (CallResult replaces the source's meta_out).

#### test_pinned_model_cooldown_still_skips (new, B1)
- **Given** `complete(..., model="primary")` with `_quota_until["google:primary"]` cooled
- **Then** create never awaited (await_count == 0), ok=False,
  `error.error_type == "AllModelsExhausted"` (pinned model skipped like any other).

#### test_pinned_model_success_sets_affinity (new, B1)
- **Given** `complete(..., model="third")` succeeds
- **Then** `_model_affinity["google"] == "third"` (pinning still sticks affinity).

#### test_cooldown_key_is_provider_and_model (new, B3)
- **Given** p1 and p2 BOTH with model "shared"; `_quota_until["p1:shared"]` cooled
- **When** `complete()` runs
- **Then** p1's create never awaited, result from p2 (`provider == "p2"`, await_count 1)
  — the cooldown key isolates providers.

### TestLimiterScope (B11)

#### test_limiter_acquired_once_per_model_attempt (new)
- **Given** one model, `max_retries=2`; a spy rate limiter (AsyncRateLimiter subclass
  counting `__aenter__`); create fails twice then succeeds (3 awaits)
- **When** `complete()` runs
- **Then** create await_count == 3 while the limiter was acquired exactly ONCE — the
  `async with limiter` wraps the whole retry ladder, not each attempt.

#### test_semaphore_slot_held_across_whole_ladder (new)
- **Given** `max_concurrent=1`, `max_retries=2`; two concurrent `complete()` tasks
  tagged by their message content ("A" fails twice then succeeds, "B" succeeds);
  create appends its caller tag and sleeps briefly
- **When** both tasks run
- **Then** tag order == ["A", "A", "A", "B"] — B could not enter between A's attempts;
  both results ok.

### TestPingChain (B12)

#### test_ping_full_chain_first_wins (new; rewrite of the source's mislabeled
test_ping_falls_through_to_working_model)
- **Given** p1 (m1 + fallback m2) whose m1 response has `content=None` and m2 raises
  RuntimeError; p2 succeeds
- **When** `ping()` runs
- **Then** ok=True from p2 (`provider == "p2"`, `model == "m1"`); p1 create awaited
  exactly 2 times, p2 exactly 1. The content=None response counts as a FAILURE —
  strict source parity (no `or ""` fallback): the walk continued past p1:m1 instead
  of returning an empty-string success.

#### test_ping_reports_cooled_models_in_error (new)
- **Given** p1 (m1 + m2) with both keys cooled
- **Then** ok=False, error contains "p1:m1: quota exhausted" and "p1:m2: quota
  exhausted", create never awaited.

#### test_ping_error_joins_first_six (new)
- **Given** one provider with 8 model candidates, create always raises
- **Then** ok=False, error splits into exactly 6 "; "-joined entries referencing the
  first six models (m7/m8 absent), create awaited 8 times (full walk, capped report).

#### test_ping_bypasses_limiters (new)
- **Given** two providers, each with a spy rate limiter; p1 create raises, p2 succeeds
- **Then** ok=True from p2 and BOTH spies' acquire counts == 0.

#### test_ping_uses_minimal_params (new)
- **Given** provider `timeout=160.0`, succeeding client
- **When** `ping()` runs
- **Then** create kwargs: `max_tokens == 3`, `temperature == 0.0`,
  `timeout == 80.0` (max(60, 160*0.5)), messages == one user message
  "Respond with OK".

## Invariants

- 429 decision path (checked BEFORE retryability): announced >= 900 s → site 1
  "QuotaExhausted" + window, ladder aborted at one attempt; unannounced (incl. 0 s /
  "PT") → site 2 "RateLimitError" + now+3600; announced < 900 s → normal retry ladder.
- Cooldown store `_quota_until` is in-memory, keyed "provider:model"; skips happen in
  both `complete()` chain walks and `ping()` walks, and emit NO hook event.
- Failure cooldowns: quota → announced window; 403/404 → 6 h; other terminal → 30 min.
- Success on any model sets `_model_affinity[provider]` — including pinned-model
  success; affinity leads the next chain, deduplicated.
- Limiter (rate limiter or semaphore) is held across the WHOLE retry ladder per
  model-attempt; ping() touches no limiter at all.
- ping() response handling is strict: `content=None` is a failed probe, never an
  empty-string success.

## Edge cases

- Zero announced window ("0s" / "PT") parses to 0.0 and is treated as unannounced.
- Fractional delays ("12.5s") parse; below 900 s they retry, never quota-skip.
- All models cooled → "AllModelsExhausted" with zero create calls (never touches the
  client); pinned+cooled behaves identically.
- Same model name under different providers: a cooldown on one never blocks the other.
- Error report in ping caps at 6 joined entries while the walk itself is uncapped.

## Provenance

| llm-gate test | Origin |
|---|---|
| 3 parser + test_unannounced_429_gets_default_quota_skip | ported (unannounced now via `_execute_call` + `openai_error(429, ...)` instead of a custom exception class) |
| test_quota_exhaustion_switches_to_next_model … test_winning_provider_and_model_reported (7 chain tests) | ported (faked `_execute_openai_call` → create side_effect lists; dict asserts → CallResult/CallError attributes; `meta_out` → CallResult fields) |
| test_dead_catalog_entry_skipped_for_hours | ported, now loops 403 AND 404 inside one test |
| test_all_models_cooled_returns_all_models_exhausted | ported from source test_ping_reports_failure_when_chain_empty |
| test_parse_retry_delay_decimal_seconds, announced-429 full path + below-threshold, pinned/cooled + pinned-affinity + key isolation | new |
| TestLimiterScope (2) | new (B11 pin: the P2 structure 362-365 kept retries inside the limiter block) |
| TestPingChain (5) | new (first test rewrites the source's mislabeled test_ping_falls_through_to_working_model as a real ping() walk) |

Source suite reconciliation (16 tests): 13 ported + 1 relocated (call-stats recording →
tests/test_hooks.py) + 1 rewritten as TestPingChain walk test + 1 dropped
(compose_status, TG-specific).
