# llm-gate

Quota-aware multi-provider router for OpenAI-compatible LLM endpoints.
Routes chat-completion calls across a configurable chain of providers and
models with free-tier quota awareness: 429 quota-window parsing, per-model
cooldowns, model affinity, retry ladders with jittered backoff, per-provider
rate limiting / concurrency caps, and per-provider transport routing
(direct / HTTP proxy / SOCKS5).

Changing environments — e.g. pointing everything at a corporate
OpenAI-compatible gateway — is a config-only change.

## Install

```bash
pip install llm-gate            # core: openai + httpx
pip install llm-gate[yaml]      # + pyyaml for load_config()
pip install llm-gate[socks]     # + socksio for socks5:// transports
pip install 'llm-gate[httpx2]'  # + httpx2 client module (Python >=3.11)
pip install llm-gate[tls]       # + truststore OS-root TLS on the httpx path
```

## Quickstart

```python
import asyncio

from llm_gate import LLMGate, load_config

cfg = load_config("config.yaml")
gate = LLMGate(cfg.providers, cfg.transports)


async def main() -> None:
    result = await gate.complete(
        messages=[{"role": "user", "content": "Say OK"}],
        temperature=0.0,
    )
    if result.ok:
        print(result.content, result.provider, result.model)
    else:
        print(result.error.error_type, result.error.error)
    await gate.aclose()


asyncio.run(main())
```

`complete()` never raises: every failure path lands in `CallResult.error`.
On success the winning `provider` / `model` are reported; on quota exhaustion
the failing model is skipped until the announced window ends and the chain
(fallbacks, then next provider) takes over.

Before serving traffic, run the no-network preflight: `gate.validate()`
returns a list of configuration problems — unset API-key env vars, proxy URL
env vars that resolve to nothing, transports with an unusable URL shape —
in config order; an empty list means everything resolvable was resolved. It
reads the environment but never writes it, builds no clients, and touches
no network. Constructor-level mistakes (blank/duplicate names, unknown
transport references) still raise at construction.

A fully commented template covering every provider and transport option ships
in [`config.example.yaml`](config.example.yaml).

## Corporate gateway: a 4-key provider

Any OpenAI-compatible endpoint (corporate gateway, vLLM, Ollama, LiteLLM
proxy) needs exactly four keys:

```yaml
llm:
  providers:
    - name: corp-gw
      api_base_url: https://llm-gw.corp.example/v1
      model: gpt-4o-mini
      api_key_env: CORP_LLM_API_KEY   # env var NAME; key read at first use, cached
```

Optional keys and their defaults:

| Key | Default | Meaning |
|---|---|---|
| `timeout` | `60.0` | per-attempt HTTP timeout, seconds |
| `max_retries` | `2` | retries per model before the chain moves on |
| `initial_retry_delay` | `5.0` | first backoff; doubles per attempt (±10% jitter) |
| `rate_limit_interval` | `0.0` | min seconds between this provider's attempts |
| `max_concurrent` | `None` | parallel-request cap (supersedes `rate_limit_interval`) |
| `transport` | `None` | name of a transport to route this provider's egress; omitted → direct |
| `fallback_models` | `[]` | same-class models to walk when the primary is quota-dead |
| `extra_headers` | `{}` | headers added to every request to this provider |
| `terminal_cooldown_s` | `1800.0` | seconds a model is skipped after exhausting its whole retry ladder; `0` re-probes every call (more doomed requests against a dead model) |
| `unavailable_cooldown_s` | `21600.0` | skip window for a 403/404 dead catalog entry; `0` = same trade-off |
| `unannounced_rate_limit_cooldown_s` | `3600.0` | skip window for a 429 without an announced retry delay; `0` = same trade-off |
| `honour_announced_quota` | `true` | `false` → announced 429 windows are retried in-call (normal ladder) instead of skipping the model until the window ends |

Unknown keys inside a provider entry are rejected at parse time (typo
protection); the loader injects no defaults and no fallback providers.

Cooldown state is in-memory and per gate instance (keyed `provider:model`):
a gate constructed per run starts with clean windows. A long-lived gate can
call `gate.reset_cooldowns()` to clear all quota-skip windows at once —
model affinity (the last-good model per provider) is deliberately kept.

## Transports

Route each provider's HTTP egress independently of its API settings. Omit
`transport` for a direct connection.

```yaml
llm:
  providers:
    - name: openai
      api_base_url: https://api.openai.com/v1
      model: gpt-4o-mini
      api_key_env: OPENAI_API_KEY
      transport: socks-relay          # omitted → direct
  transports:
    - name: corp-gw
      type: http
      url_env: CORP_PROXY_URL         # env var NAME; resolved at first use
    - name: socks-relay
      type: socks5
      url: socks5h://127.0.0.1:1080   # socks5h: DNS resolved at the relay
```

| Key | Default | Meaning |
|---|---|---|
| `name` | required | reference key used by providers |
| `type` | required | `direct` \| `http` \| `socks5` |
| `url` | `None` | literal proxy URL (required for http/socks5, XOR `url_env`; forbidden for `direct`) |
| `url_env` | `None` | env var NAME holding the URL (keeps hosts out of configs; forbidden for `direct`) |
| `verify_ssl` | `true` | `false` → accept corporate TLS inspection / self-signed |
| `ca_bundle` | `None` | CA bundle file path (requires `verify_ssl: true`) |

`http` accepts `http://`/`https://` URLs; `socks5` accepts `socks5://`/`socks5h://`
(socks5h resolves DNS at the relay — recommended). socks5 transports need the
`[socks]` extra: a missing install fails that provider's initialization and the
chain falls through to the next provider. Transport URLs are never logged.

> **Breaking (0.2.0):** ambient `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY`
> environment variables are NO LONGER honored — every route is explicit and
> deterministic. If you relied on env-var proxies, define an `http` transport
> with `url_env: HTTPS_PROXY` instead. Also breaking: `load_providers()` →
> `load_config()` (returns `GateConfig`), and the provider `proxy:` key →
> `transport:` name reference.

## HTTP client module & TLS

The gate builds and owns the HTTP client for every provider
(`trust_env=False` always — ambient proxy env vars never apply) and hands
it to the OpenAI SDK via `http_client=`. Which client implementation gets
built is an explicit constructor choice:

```python
gate = LLMGate(cfg.providers, cfg.transports, http_module="httpx2")
```

`http_module` accepts `"httpx"` (default) or `"httpx2"`; anything else — or
a module that is not installed — raises `ValueError` at construction, with
the pip extra named in the message. httpx2 is an optional extra:
`pip install 'llm-gate[httpx2]'` (Python >=3.11; on 3.10 the extra resolves
empty and the constructor error says so). Both paths are first-class and
construct clients with identical kwargs (`timeout`, `trust_env=False`,
resolved TLS, proxy for routed transports); one INFO log line names the
module whenever a client is built.

TLS verification per provider resolves as `ca_bundle` path >
`verify_ssl: false` > truststore > plain `True`.

> **Behavior change (0.3.0):** on the httpx path, when `truststore` is
> importable the trust anchors move from certifi (httpx's default) to the
> operating system's certificate store — enterprise roots installed on the
> host now work without a bundle file, including for direct (no-proxy)
> providers. `truststore` is not a dependency: install it with
> `pip install llm-gate[tls]`. Opt out per transport with `ca_bundle` (pin
> a bundle file) or `verify_ssl: false` (accept TLS inspection /
> self-signed). The httpx2 path keeps plain `verify=True` — unchanged.

## Concurrency & event loops

One `LLMGate` instance belongs to a single event loop: its rate limiters,
concurrency semaphore, and cached HTTP clients bind to the loop they first
run on. Create one gate per `asyncio.run()` call, or keep one gate for the
lifetime of a long-lived loop. Within that loop, `complete()` and `ping()`
are safe to call from many concurrent tasks — each provider is limited by
either a rate limiter (calls spaced `rate_limit_interval` apart, i.e.
serialized) or a `max_concurrent` semaphore, which bounds how many of its
calls run at once rather than serializing them. Applications without an
event loop should not manage `asyncio.run` per call — the
[`SyncLLMGate`](#synchronous-usage) façade below does it right.

## Synchronous usage

Applications without an event loop — thread-per-request services, CLI
tools, schedulers — use `SyncLLMGate`: a blocking façade that owns one
daemon worker thread and one private event loop, constructs its inner
`LLMGate` on that loop, and never touches `asyncio.run`.

```python
from llm_gate import SyncLLMGate, load_config

cfg = load_config("config.yaml")

with SyncLLMGate(cfg.providers, cfg.transports) as gate:
    result = gate.complete(
        messages=[{"role": "user", "content": "Say OK"}],
        temperature=0.0,
    )
    if not result.ok:
        print(result.error.error_type, result.error.error)
```

The constructor takes the same providers/transports/hooks/`http_module`
arguments as `LLMGate` (plus `thread_name` for diagnostics) and blocks
until the inner gate is ready — construction errors surface on the calling
thread. `complete()` blocks the calling thread until the call resolves
(bounded by the provider timeout ladder) and is callable from many threads,
including concurrently. Semantics match the async path: it never raises —
every failure comes back as `CallResult(ok=False, ...)` — except two
programming errors that do raise: calling a closed gate, and calling from
inside a running event loop (use `LLMGate` directly there). Hooks run on
the worker thread, not the caller's. `validate()` and `reset_cooldowns()`
pass through to the inner gate.

`close()` — also run by the `with` block on exit — drains in-flight calls
cooperatively (pending calls are never cancelled), closes the inner gate's
clients exactly once, stops the loop, and joins the worker; it is
idempotent. The worker is a daemon thread, so the process may exit without
`close()`, but in-flight calls are then dropped at interpreter exit. Never
mix the façade with manual use of its inner gate: the façade owns its loop
and its gate — async call sites get their own `LLMGate` instance.

## Hooks

Observe the gate without touching the call path — hooks are optional,
synchronous, and any exception inside them is swallowed and logged:

```python
from llm_gate import CallAttemptEvent, LLMGate, StatsHook


class AttemptLogger(StatsHook):
    def record_attempt(self, event: CallAttemptEvent) -> None:
        print(event.provider, event.model, event.status, event.latency_ms)


gate = LLMGate(providers, stats_hook=AttemptLogger())
```

`MetricsHook` adds `on_retry` / `on_retry_success` / `on_error` for
counter-style instrumentation (e.g. Prometheus).

`StatsHook` is the recommended observation path and is treated as stable
within 0.x: instrumentation can rely on its shape — the call-path API does
not depend on either hook.

## Health check

`await gate.ping()` walks every provider and model (cooldown-skipped models
are listed in the error text), bypassing limiters — use it for startup checks.
`gate.is_ready` / `gate.time_since_last_call` expose limiter state for probes.

## Bundled utilities

Two embedder-facing primitives are exported alongside the gate (the gate's
own cooldowns are internal and do not use the breaker):

- `AsyncRateLimiter(min_interval)` — async context manager enforcing a minimum
  spacing between acquisitions (`is_ready`, `time_since_last_call`, `reset`).
- `CircuitBreaker(failure_threshold, probe_interval, max_probe_interval,
  enabled)` — CLOSED/OPEN/HALF_OPEN state machine with single-probe half-open
  and backoff doubling;
  call `record_success`/`record_failure` for every granted `can_execute()`.

## Version

`llm_gate.__version__` mirrors the package version.

## License

MIT — see [LICENSE](LICENSE).
