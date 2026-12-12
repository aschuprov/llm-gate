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

Unknown keys inside a provider entry are rejected at parse time (typo
protection); the loader injects no defaults and no fallback providers.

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

## Concurrency & event loops

One `LLMGate` instance belongs to a single event loop: its rate limiters,
concurrency semaphore, and cached HTTP clients bind to the loop they first
run on. Create one gate per `asyncio.run()` call, or keep one gate for the
lifetime of a long-lived loop. Within that loop, `complete()` and `ping()`
are safe to call from many concurrent tasks — each provider is limited by
either a rate limiter (calls spaced `rate_limit_interval` apart, i.e.
serialized) or a `max_concurrent` semaphore, which bounds how many of its
calls run at once rather than serializing them.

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
