# Spec: tests/test_sync.py

## Purpose

Pin `SyncLLMGate` (`llm_gate.sync`): a thread-safe blocking facade that owns one
daemon worker thread and one private event loop, constructs its inner `LLMGate`
ON that loop, and exposes `complete()` as a never-raise blocking call for
plain-threaded consumers. Pin the submit-vs-close discipline (in-lock re-check +
in-lock pending registration; cooperative drain that never cancels; inner
`aclose()` exactly once; crash stragglers mapped to `WorkerThreadLost`), ctor
error propagation to the calling thread, argument forwarding to the inner gate,
and the `reset_cooldowns()` / `validate()` passthroughs.

## Scope

- Class under test: `llm_gate.sync.SyncLLMGate` (public blocking facade).
- Tests drive the public surface plus the documented private seams
  `sg._gate` / `sg._thread` / `sg._loop` (same policy as `LLMGate._clients`).
- Fake clients are injected from the TEST thread before the first `complete()`
  (happens-before submit — safe), via a module-local `make_sync` factory that
  forwards `models=[...]` through to the inner gate (routing sites pass
  explicit ladders),
  also registers `sg.close` as a finalizer.
- Blocking fakes never park ON the worker loop: their waits run via
  `asyncio.get_running_loop().run_in_executor(None, evt.wait, <bound>)` so the
  loop stays responsive; the park timeout bounds the non-daemon executor thread.
- Thread coordination ONLY via `threading.Event` with bounded waits
  (timeout=5, assert the wait/join succeeded); the single negative wait allowed
  is 0.2 s (close-drain ordering proof); no `threading.active_count()`
  assertions, no unbounded sleeps.
- 16 tests (one `async def` — asyncio auto mode). No parametrize — multi-case
  checks loop inside one test.

## Preconditions

- Package `llm-gate` installed editable in the active environment.
- `make_provider` sets `<NAME>_API_KEY` via monkeypatch; `fake_client` /
  `response_ns` build OpenAI-shaped fakes (conftest).
- The autouse `no_real_clients` guard blocks any real client construction.

## Given-When-Then

#### test_constructor_starts_ready_daemon_worker_with_private_loop
- **Given** a `SyncLLMGate` constructed over one provider
- **When** the constructor returns
- **Then** the worker was already ready (ctor blocks until then): `_gate` is an
  `LLMGate` instance, `_thread.name == "llm-gate-sync"`, the thread is a
  daemon, and `_loop.is_running()` is True (a private loop the facade owns).

#### test_custom_thread_name_used_by_worker_and_hooks_fire_there
- **Given** a `SyncLLMGate` constructed with `thread_name="billing-sync"` and a
  recording stats hook
- **When** `complete()` succeeds
- **Then** the worker thread is named "billing-sync" AND every hook event was
  recorded on that worker thread (hooks run on the worker thread, not the
  caller's), including at least one `success` event.

#### test_constructor_value_error_propagates_and_worker_cleaned
- **Given** inner-ctor failures looped over: duplicate provider names; a bogus
  `http_module`; an invalid map entry (`reasoning_effort_by_model={"m1": ""}`)
- **When** `SyncLLMGate(...)` is constructed
- **Then** `ValueError` is raised on the CALLING thread (ctor error
  propagation), and a bounded poll (≤2 s) observes NO thread named
  "llm-gate-sync" left in `threading.enumerate()` (worker cleaned up).

#### test_constructor_forwards_reasoning_effort_map
- **Given** a facade built with `reasoning_effort_by_model={"m1": "low"}` over
  `models=["p1:m1", "p1:m2"]`, and a second facade built without the kwarg
- **When** both constructors return, then `sg.complete(MESSAGES, 0.0,
  model="m1")` and `sg.complete(MESSAGES, 0.0, model="m2")` are called
- **Then** the first inner gate stores `{"m1": "low"}` as
  `sg._gate.reasoning_effort_by_model` and the second stores `{}` (the façade
  exposes no attribute of its own; the inner gate owns the map); sync/async
  parity holds — the `m1` create call carries
  `reasoning_effort == "low"` and the `m2` create call has NO
  `reasoning_effort` key at all.

#### test_complete_returns_callresult_and_forwards_arguments
- **Given** a facade over one faked provider, looped over agent_type omitted
  (default) and `agent_type="billing"`
- **When** `complete()` is called with `model="m-override"`, `temperature=0.25`
  and an extra `response_format` kwarg
- **Then** the result is ok with the faked content and provider name; the fake
  `create` received EXACTLY the forwarded kwargs — `model="m-override"`, the
  messages, `temperature=0.25`, `response_format`, and the provider's own
  `timeout`; the stats event carries `agent_type=="Unknown"` (default) /
  `"billing"` (custom) respectively.

#### test_complete_returns_error_result_on_provider_failure
- **Given** a facade whose fake client raises on every `create`
- **When** `complete()` is called
- **Then** it RETURNS (never raises) a `CallResult` with `ok=False` and the
  error attributed to the provider.

#### test_complete_from_many_threads_all_succeed
- **Given** a facade over one provider with inner `max_concurrent=8` and an
  immediate fake
- **When** 8 caller threads call `complete()` concurrently
- **Then** every thread finishes within the bounded join and every result is
  ok with the faked content (no peak-parallelism asserts — concurrency safety
  only).

#### test_complete_after_close_raises_runtime_error
- **Given** a closed facade
- **When** `complete()` is called
- **Then** `RuntimeError` is raised (programming error #1 — closed gate).

#### test_complete_inside_running_event_loop_raises_runtime_error
- **Given** a facade and a running event loop on the test thread (async test)
- **When** `complete()` is called from inside that loop
- **Then** `RuntimeError` is raised telling the caller to use `LLMGate`
  directly (programming error #2 — the facade must not block a loop).

#### test_close_drains_in_flight_call_and_runs_inner_aclose_once
- **Given** an in-flight call whose fake `create` signals `started` then parks
  (via the executor, off the worker loop) until `release`; a `close()` thread;
  the inner `aclose` wrapped in a spy post-ctor
- **When** the call starts, then `close()` begins, then 0.2 s passes, then
  `release` is set
- **Then** `close()` had NOT finished within the 0.2 s negative wait (it was
  draining, not cancelling); after release both threads join within bounds;
  the drained call resolves `ok=True` with the released content (cooperative
  drain, never cancelled); the inner `aclose` spy ran EXACTLY once.

#### test_close_idempotent_second_call_noop_and_worker_stopped
- **Given** a closed facade with an `aclose` spy
- **When** `close()` is called a second time
- **Then** it returns without raising; the spy count is still 1; the worker
  thread is dead and its loop no longer running.

#### test_context_manager_closes_gate_on_exit
- **Given** a facade used as a context manager
- **When** `complete()` runs inside the `with` block and again after exit
- **Then** the in-block call is ok; the after-exit call raises `RuntimeError`
  (`__exit__` closed the gate; exceptions still propagate — `__exit__`
  returns None).

#### test_reset_cooldowns_passthrough_clears_quota_and_provider_down
- **Given** a facade with one route, seeded with BOTH a per-model quota window
  and a per-provider down window (either would skip the route)
- **When** `reset_cooldowns()` is called, then `complete()`
- **Then** the wrapper's `reset_cooldowns()` cleared both `_quota_until` and
  `_provider_down_until` (direct call — GIL-atomic `dict.clear()`), and the
  following `complete()` executed the route once.

#### test_validate_passthrough_matches_inner_gate
- **Given** one facade with every env resolvable and one with a missing key env
- **When** `validate()` is called on each
- **Then** the healthy facade returns `[]`; the broken one returns exactly the
  inner gate's list (non-empty) — the wrapper adds nothing of its own.

#### test_worker_death_later_complete_returns_gate_closed
- **Given** a facade whose worker loop is stopped and thread joined (dead
  worker, loop closed by the thread's cleanup)
- **When** `complete()` is called afterwards
- **Then** a `CallResult` (not an exception) with `error_type=="GateClosed"`
  is returned — the `run_coroutine_threadsafe` failure on the closed loop maps
  to a typed result.

#### test_crash_straggler_returns_worker_thread_lost
- **Given** an in-flight call parked in the executor pool (bounded 10 s wait);
  the worker loop stopped and thread joined while the call is parked; then
  `close()` from the test thread
- **When** the caller thread's `complete()` unblocks
- **Then** it joins within bounds and RETURNS `ok=False` with
  `error_type=="WorkerThreadLost"` (close completes stragglers after the join
  — no writer remains, so race-free); after the assert, the parked event is
  set to release the non-daemon executor thread (pytest must not hang at
  interpreter exit).

## Invariants

- RACE-FREE INVARIANT (submit vs close): any future submitted before the
  `_closed` flip is registered in `_pending` BEFORE `_close_lock` is released
  — so close()'s drain always observes it; any complete() attempt after the
  flip gets a `GateClosed` `CallResult` via the in-lock `_closed` re-check
  (submit + registration are atomic vs the flip). On the re-check hit the
  never-submitted coroutine is `close()`d to avoid a "never awaited" warning.
- Never-raise parity: `complete()` returns a `CallResult` for every failure
  EXCEPT exactly two programming errors, raised: calling a closed gate;
  calling from inside a running event loop.
- close() drains cooperatively and NEVER cancels in-flight futures (a
  cancellation would raise inside caller threads); the inner `aclose()` runs
  exactly once, looked up at call time (spy-wrappable post-ctor).
- Lock discipline: `_pending_lock` is only ever taken while holding
  `_close_lock` (in complete()); `_discard_pending` takes only
  `_pending_lock`; close()'s drain loop reads `_pending` unlocked (GIL-safe
  truthiness). No lock cycle.
- The inner `LLMGate` is constructed on the worker thread with the private
  loop installed (one gate per loop); it is unreachable from the public
  surface except through the passthroughs.
- The worker thread is a daemon: the host process may exit without close()
  (in-flight calls dropped); close() is the clean path.

## Edge cases

- Worker death mid-call with the loop closed: later submits map to
  `GateClosed` (RuntimeError from the closed loop is caught and typed).
- Worker death mid-call during close(): straggler futures are completed with
  `WorkerThreadLost` only AFTER the thread join — no writer remains.
- Constructor failure: the worker thread is joined before the error is
  re-raised, leaving no thread behind.
- Parks in the executor pool are time-bounded (10 s) because executor threads
  are non-daemon — an unbounded park would hang interpreter exit even after
  the assertion passes.
- The crash test prints a harmless "Task was destroyed but it is pending!"
  stderr line at GC of the abandoned `complete()` task on the closed loop —
  expected noise, not a failure.
- Abnormal worker death racing `close()` (loop closed or stopped-but-open
  while the thread still reports alive) is guarded, not test-pinned: the
  aclose submit failure closes the coroutine, the aclose wait is bounded at
  5 s, and a `RuntimeError` from the loop-stop call is swallowed with a
  warning — `close()` always reaches the join and straggler completion.
  These micro-windows cannot be reproduced deterministically without fake
  thread objects that would hang the drain loop themselves; verified by
  review.
- A racing second `close()` returns at the flag flip before the first
  caller finishes draining; only the first caller drains and joins.
- In-flight calls on a worker that died without `close()` block until
  `close()` completes them with `WorkerThreadLost`.

## Provenance

| llm-gate test | Origin |
|---|---|
| test_constructor_starts_ready_daemon_worker_with_private_loop | new (no source-project counterpart) |
| test_custom_thread_name_used_by_worker_and_hooks_fire_there | new |
| test_constructor_value_error_propagates_and_worker_cleaned | new |
| test_complete_returns_callresult_and_forwards_arguments | new |
| test_complete_returns_error_result_on_provider_failure | new |
| test_complete_from_many_threads_all_succeed | new |
| test_complete_after_close_raises_runtime_error | new |
| test_complete_inside_running_event_loop_raises_runtime_error | new |
| test_close_drains_in_flight_call_and_runs_inner_aclose_once | new |
| test_close_idempotent_second_call_noop_and_worker_stopped | new |
| test_context_manager_closes_gate_on_exit | new |
| test_reset_cooldowns_passthrough_clears_quota_state | new |
| test_validate_passthrough_matches_inner_gate | new |
| test_worker_death_later_complete_returns_gate_closed | new |
| test_crash_straggler_returns_worker_thread_lost | new |
| test_constructor_forwards_reasoning_effort_map | new (0.5.0 per-model reasoning effort) |
