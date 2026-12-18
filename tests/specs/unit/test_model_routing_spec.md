# Spec: tests/test_model_routing.py

## Purpose

Pin the global model-priority ladder and quota semantics of `LLMGate`:
`llm.models` order is priority, explicit overrides filter the ladder, there is
no affinity, per-model quota/dead-catalog/terminal cooldowns keep their 0.3.0
semantics, and a provider that is unreachable (connection error or 5xx) is
short-circuited for the rest of the call and for `provider_cooldown_s`.
Also pins the quota-retry-delay parser, limiter scope across the retry ladder,
ping()'s read-only walk over the same ladder, and the per-route application of
the optional per-model `reasoning_effort` map.

## Scope

- Module under test: `llm_gate.gate` (`LLMGate`), configured with explicit
  `models=[...]` ladders.
- No network; clients are faked through `gate._clients[...]`.
- 54 tests. No parametrize — multi-case checks loop inside one test.

## Given-When-Then

### Quota retry-delay parsing (B14)

#### test_parse_retry_delay_google_seconds
- Google `'retryDelay': '<N>s'` parses to N seconds; `0s` and bare `PT` parse
  to `0.0` (falsy → unannounced branch, documented intent).

#### test_parse_retry_delay_iso_duration
- `PT10H51M` parses to 10h51m in seconds.

#### test_parse_retry_delay_absent_returns_none
- A 429 message without a window returns `None`.

#### test_parse_retry_delay_decimal_seconds
- `'retryDelay': '12.5s'` parses to `12.5`.

### Quota semantics (B4-B7)

#### test_unannounced_429_gets_default_quota_skip
- **Given** a 429 without a parseable window and `max_retries=2`
- **When** `_execute_call` runs
- **Then** one create call only (ladder aborted), `error.quota_retry_at` ~1 h.

#### test_announced_429_quota_skip_full_path
- **Given** a 429 announcing 39064 s, then success
- **When** `complete()`
- **Then** one attempt on `primary`, stats event `quota_exhausted` with
  `quota_until` ~39064 s, success on `second`, `_quota_until` keyed
  `"google:primary"`.

#### test_announced_429_below_threshold_retries_normally
- **Given** a 429 announcing 800 s and `max_retries=2`
- **When** `complete()`
- **Then** the normal ladder runs (3 attempts on primary), then `second`
  succeeds; primary gets the generic 30-min cooldown.

#### test_dead_catalog_entry_skipped_for_hours
- **Given** 403 and 404 (loop)
- **When** two `complete()` calls
- **Then** the first moves to `second`; the second does not re-probe primary
  (`_quota_until` > now + 5 h).

#### test_terminal_failure_cools_model_down_30min
- **Given** `APITimeoutError` then success
- **Then** primary cools for 30 min; the next call starts at `second`.

### Configurable cooldowns and reset (B31)

#### test_custom_terminal_cooldown_field_used
- `terminal_cooldown_s=120` → primary window ≤ now + 125 s.

#### test_custom_unavailable_cooldown_field_used
- `unavailable_cooldown_s=600` with 403/404 → window ≤ now + 605 s.

#### test_custom_unannounced_rate_limit_cooldown_field_used
- `unannounced_rate_limit_cooldown_s=300` on a single route → `quota_retry_at`
  and `_quota_until["google:m1"]` ≤ now + 305 s.

#### test_honour_announced_quota_false_runs_normal_ladder
- **Given** `honour_announced_quota=False`, two routes, announced 429
- **Then** 3 attempts on each route, final `quota_retry_at is None`, and every
  cooldown is terminal-sized (≤ now + 2000 s), never the announced window.

#### test_zero_cooldown_retried_on_next_complete
- **Given** `terminal_cooldown_s=0` / `unavailable_cooldown_s=0` (loop) and a
  strictly increasing fake wall clock (the gate's `time.time` is patched, so a
  WSL2 realtime step cannot masquerade as an active zero-length window)
- **When** two `complete()` calls with `[failure, success]` each
- **Then** both calls walk `primary` first (zero window does not skip it) and
  win on `second`.

#### test_reset_cooldowns_clears_quota_and_provider_down
- Seeded `_quota_until` and `_provider_down_until` are both emptied.

### Global priority ladder (B1/B2)

#### test_global_priority_walks_models_in_list_order
- **Given** `["p1:a", "p2:b", "p1:c"]`, a→fail, b→fail
- **Then** the winner is `p1:c`; call order is exactly `a`, `b`, `c`.

#### test_first_model_success_short_circuits_walk
- **Given** `["p1:a", "p2:b"]` and p1 succeeding
- **Then** p2's create is never awaited.

#### test_no_affinity_last_good_not_promoted
- **Given** `["p1:a", "p1:b"]`, a→fail / b→success, zero terminal cooldown
- **Then** both calls probe `a` before `b` (`["a", "b", "a", "b"]`): a later
  success never jumps the queue.

#### test_quota_exhaustion_switches_to_next_model
- Announced 429 on primary → success on `second`; window on `google:primary`.

#### test_skipped_quota_model_not_called_again
- An active quota window on primary skips it; only `second` is called.

#### test_explicit_model_override_filters_routes
- `complete(model="third")` calls only the `third` route.

#### test_override_with_unlisted_model_returns_exhausted
- An override model absent from `llm.models` yields `AllModelsExhausted` with
  zero calls (the list is the source of truth).

#### test_override_filters_global_list_preserving_order
- **Given** `["p1:a", "p2:a", "p1:b"]` and `model="a"`
- **Then** only `p1:a`, `p2:a` are tried, in that order; p2 wins.

#### test_all_models_failed_returns_error
- Generic failure on all three routes → last error returned, three calls.

#### test_all_models_cooled_returns_all_models_exhausted
- All routes quota-skipped → synthesized `AllModelsExhausted`,
  `error.provider is None`, zero calls.

#### test_winning_provider_and_model_reported
- First route fails, second succeeds → `provider="google"`, `model="second"`.

#### test_pinned_model_cooldown_still_skips
- An override to a route under a quota window returns `AllModelsExhausted`
  without calls.

#### test_cooldown_key_is_provider_and_model
- A quota window on `p1:shared` does not affect `p2:shared`; p2 wins.

### Provider-down short-circuit and recovery (B34)

#### test_connection_error_skips_remaining_provider_routes_this_call
- **Given** `["p1:a", "p1:b", "p2:c"]`, p1 raises `APIConnectionError`
- **Then** only `p1:a` is attempted, p1 is marked down, p2 wins.

#### test_five_xx_marks_provider_down
- **Given** 500/502/503 (loop), routes `["p1:a", "p1:b"]`
- **Then** only `a` is attempted, no per-model cooldown, provider marked down.

#### test_interleaved_provider_down_skips_scattered_routes
- **Given** `["p1:a", "p2:x", "p1:b", "p2:y"]` and p1 connection failure
- **Then** p1:a fails, p2:x fails, p1:b is skipped, p2:y wins; exact call order.

#### test_provider_down_cooldown_recovers_next_call
- After a connection failure the next call uses p2; rewinding the provider
  window re-probes p1 and it wins.

#### test_zero_provider_cooldown_skips_only_within_call
- **Given** `provider_cooldown_s=0`, routes `["p1:a", "p1:b"]`
- **When** `a` fails with `APIConnectionError`
- **Then** `b` is skipped in the same call (local set), the timed window is
  already expired, and the next call re-probes `a` successfully.

#### test_apitimeout_is_per_model_not_provider_down
- `APITimeoutError` on `a` cools only `a`; `_provider_down_until` stays empty
  and `b` is attempted.

#### test_five_xx_aborts_provider_but_other_providers_continue
- A 500 on p1 marks p1 down; p2 still answers.

#### test_provider_init_error_skips_provider_routes_this_call
- **Given** p1 missing its API key and routes `["p1:a", "p1:b", "p2:c"]`
- **Then** p1 is probed once (spy), both its routes are skipped, p2 wins, and
  no timed provider window is written (env may heal).

#### test_empty_models_returns_all_models_exhausted
- Providers configured with `models=[]` → synthesized `AllModelsExhausted`,
  `error.provider is None`.

#### test_providers_without_models_warns
- Constructing with providers and no routes logs one WARNING mentioning
  "no model routes"; construction still succeeds.

### Limiter scope (B11)

#### test_limiter_acquired_once_per_model_attempt
- The rate limiter is held across the whole retry ladder (1 acquisition for 3
  attempts).

#### test_semaphore_slot_held_across_whole_ladder
- A second concurrent call waits until the first finishes its full ladder.

### ping() global walk (B12)

#### test_ping_full_chain_first_wins
- None-content and a raised error count as failed probes; the walk continues
  to the next route and wins there.

#### test_ping_reports_cooled_models_in_error
- Quota-skipped routes are listed as `"<route>: quota exhausted"`, zero calls.

#### test_ping_skips_provider_down_routes
- A route under an active provider window is skipped and reported as
  `"<route>: provider unavailable"`; other providers are still probed.

#### test_ping_error_joins_first_six
- The walk itself is uncapped (8 attempts) but the report joins the first six
  entries only.

#### test_ping_bypasses_limiters
- Neither provider's limiter is acquired.

#### test_ping_uses_minimal_params
- `max_tokens=3`, `temperature=0.0`, `timeout=max(60, provider.timeout/2)`; the
  gate is built with a map covering the pinged model and the create kwargs
  contain NO `reasoning_effort` key at all.

### Per-model reasoning effort (B35)

#### test_mapped_model_receives_reasoning_effort
- **Given** a gate built with `reasoning_effort_by_model={"m1": "low"}` and one
  route `p1:m1`
- **When** `complete()` runs
- **Then** the create kwargs carry `reasoning_effort == "low"`.

#### test_unmapped_model_in_same_walk_gets_no_field
- **Given** routes `p1:a`, `p1:b` and a map covering only `a`; `a` fails with
  401
- **When** `complete()` falls through to `b`
- **Then** call 1 carries `reasoning_effort`, call 2 has NO `reasoning_effort`
  key at all.

#### test_no_map_leaves_create_params_unchanged
- **Given** a gate built without the map
- **When** `complete()` runs
- **Then** the create kwargs keys are exactly
  `{"model", "messages", "temperature", "timeout"}`.

#### test_explicit_kwarg_overrides_map_including_none
- Loops two cases on a mapped route:
  - `reasoning_effort="high"` → the key is present with `"high"`, never `"low"`;
  - `reasoning_effort=None` → the key is ABSENT from the create kwargs
    (explicit `None` omits the field).

#### test_every_retry_attempt_carries_reasoning_effort
- **Given** a mapped route, `max_retries=2`, `initial_retry_delay=0.02` and
  side effect `[conn_error(), conn_error(), response_ns("ok")]`
- **When** `complete()` runs
- **Then** all three `call_args_list` entries carry `reasoning_effort == "low"`.

#### test_400_on_mapped_route_falls_through_to_next_route
- **Given** routes `p1:mapped`, `p1:plain`, map `{"mapped": "low"}` and side
  effect `[openai_error(400, "unsupported"), response_ns("ok")]`
- **When** `complete()` runs
- **Then** the primary is attempted ONCE (permanent failure, no retry), the
  result comes from `plain`, call 1 carries `"low"`, and call 2 has NO
  `reasoning_effort` key (per-route selectivity survives the fall-through).

#### test_same_model_id_under_two_providers_both_get_field
- **Given** routes `p1:shared`, `p2:shared`, map `{"shared": "low"}`, p1 fails
  with 401
- **When** `complete()` runs
- **Then** both providers' create kwargs carry `"low"`.

#### test_pinned_model_override_still_gets_map_entry
- **Given** a map `{"third": "low"}` and `complete(model="third")`
- **When** the pinned route runs
- **Then** its create kwargs carry the field.

## Invariants

- Priority is list order on every call; success never mutates order.
- `_quota_until` keys stay `"provider:model"`; provider names cannot contain
  `":"`, so keys stay unambiguous even for model ids containing `":"`.
- Provider-down is decided on the final error of the retry ladder.
- `APITimeoutError` is per-model; only `APIConnectionError` (exact type name)
  and 5xx are provider-down.
- Provider-down writes NO per-model cooldown, so recovery re-probes the same
  route first.
- `down_this_call` guarantees same-call skipping even with
  `provider_cooldown_s=0`.
- Any real attempt sets `last`; a pure-skip walk returns
  `AllModelsExhausted` with no provider.