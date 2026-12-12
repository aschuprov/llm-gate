# Spec: tests/test_validate.py

## Purpose

Pin `LLMGate.validate()`: a cheap, read-only configuration preflight returning
a list of human-readable problems (empty list = no problems found). Two passes:
per-provider environment resolution in config order (API key env set and
non-empty; a referenced http/socks5 transport resolving a non-empty URL), then
per-transport shape sanity (known type; `direct` carrying url fields; http/socks5
carrying exactly one of url/url_env). No network, no env writes, no client
construction — safe to call at startup before the first `complete()`.

## Scope

- Method under test: `llm_gate.gate.LLMGate.validate` (sync, pure read).
- Env manipulation via `monkeypatch` only (setenv/delenv); the method itself
  must never write the environment.
- Hand-built `TransportConfig` objects carry shapes the strict loader would
  reject (unknown type, direct+url, both/neither url sources): the gate ctor
  does NOT re-validate transport shape, so `validate()` is the safety net for
  programmatic construction. Ctor-raised concerns (blank/duplicate names,
  unknown transport references) are out of scope — they raise before
  `validate()` can run.
- 8 tests. No parametrize — multi-case checks loop inside a single test body.

## Preconditions

- Package `llm-gate` installed editable in the active environment.
- `make_provider` sets `<NAME>_API_KEY`; `make_transport` sets the env var
  named by `url_env` (both via monkeypatch, auto-undone per test).

## Given-When-Then

#### test_validate_returns_empty_when_everything_resolvable
- **Given** three providers (direct; via http transport with `url_env` set;
  via socks5 transport with a literal url) plus an unreferenced valid direct
  transport, all key/URL env vars set non-empty
- **When** `validate()` is called
- **Then** the result is `[]` (unreferenced-but-valid transports contribute
  nothing).

#### test_validate_api_key_env_missing_or_empty_names_provider_and_env
- **Given** one provider whose key env is looped over: deleted, set to `""`
- **When** `validate()` is called per variant
- **Then** exactly one problem each, naming the provider AND the env var NAME;
  a control run with a non-empty value returns `[]`.

#### test_validate_transport_url_env_missing_or_empty_names_transport_and_env
- **Given** a provider routed via a transport, looped over type http/socks5 ×
  url_env deleted / set to `""` (an empty env value counts as unresolved),
  with a sibling literal-url transport of the same type on the same gate
- **When** `validate()` is called per variant
- **Then** exactly one problem each, naming the transport AND the url_env NAME;
  the literal-url sibling contributes nothing. Plus a referenced http
  transport with NEITHER url NOR url_env: exactly TWO problems — the pass-1
  `no usable URL` message naming the transport (no url_env to name), then the
  pass-2 `got neither` message.

#### test_validate_direct_transport_with_url_fields_flagged
- **Given** hand-built direct transports, looped over carrying `url` /
  `url_env` (the strict loader forbids both; the ctor lets them through)
- **When** `validate()` is called per variant on a gate holding just that
  transport (no providers)
- **Then** exactly one problem each, naming the transport.

#### test_validate_unknown_transport_type_flagged
- **Given** a hand-built transport with `type="tor"`
- **When** `validate()` is called
- **Then** the result is exactly one problem naming the transport and the
  unknown type.

#### test_validate_http_transport_needs_exactly_one_url_source
- **Given** hand-built proxy transports, looped over type http/socks5 ×
  carrying BOTH url and url_env / NEITHER
- **When** `validate()` is called per variant
- **Then** two problems per gate in transport order, the first saying "got
  both", the second "got neither".

#### test_validate_reports_in_config_order
- **Given** providers [key-env-unset, routed via an env-unresolved http
  transport, healthy] and transports [that http transport, an unknown-type
  one]
- **When** `validate()` is called
- **Then** the result equals, in exact order: the provider key problem, the
  transport env problem, the unknown-type problem — all provider-pass
  problems before transport-pass problems, each pass in config order.

#### test_validate_dedups_shared_transport_problems
- **Given** two providers routed via the SAME http transport whose url_env is
  unset
- **When** `validate()` is called
- **Then** the shared transport problem appears exactly ONCE (transport
  problems are keyed on the transport, so the first occurrence wins and the
  second provider adds nothing).

## Invariants

- Pure read: no network calls, no `os.environ` writes, no client construction
  (pinned by the autouse `no_real_clients` guard raising on any real build).
- Unset and EMPTY env values are equally unresolved (falsy check, mirroring
  `get_url()`/`get_api_key()` semantics).
- Messages name env var NAMES, never resolved values.
- Report order: provider-pass problems (in provider config order) strictly
  before transport-pass problems (in transport config order).
- First-occurrence dedup on identical message strings; transport-resolution
  messages are provider-independent, so a transport shared by N providers is
  reported once.
- Pass 2 covers ALL registered transports, including ones no provider
  references.

## Edge cases

- A gate with zero providers still validates transports (pass 2 runs
  independently).
- http/socks5 with `url=None, url_env=None` yields BOTH a pass-1 "no usable
  URL" (when referenced) and a pass-2 "got neither" — distinct facts
  (unresolvable now vs misconfigured shape), both reported.
- `direct` transports with only TLS fields (`verify_ssl`, `ca_bundle`) are
  valid and contribute nothing.

## Provenance

| llm-gate test | Origin |
|---|---|
| test_validate_returns_empty_when_everything_resolvable | new (no source-project counterpart) |
| test_validate_api_key_env_missing_or_empty_names_provider_and_env | new |
| test_validate_transport_url_env_missing_or_empty_names_transport_and_env | new |
| test_validate_direct_transport_with_url_fields_flagged | new |
| test_validate_unknown_transport_type_flagged | new |
| test_validate_http_transport_needs_exactly_one_url_source | new |
| test_validate_reports_in_config_order | new |
| test_validate_dedups_shared_transport_problems | new |
