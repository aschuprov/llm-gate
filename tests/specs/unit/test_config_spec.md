# Spec: tests/test_config.py

## Purpose

Pin `llm_gate.config`: the `ProviderConfig` dataclass (attributes, env-based API key
lookup) and `providers_from_dicts()` strict parsing (happy path, optional defaults,
unknown-key rejection, missing-required-key rejection).

## Scope

- Module under test: `llm_gate.config`.
- Pure sync tests — env access via `monkeypatch` only, no network, no filesystem.
- 10 tests. No parametrize — the missing-required-key test loops the 4 required keys
  inside a single test body.

## Preconditions

- Package `llm-gate` installed in the active environment (editable).
- Env manipulation exclusively through `monkeypatch.setenv` / `monkeypatch.delenv`.

## Given-When-Then

#### test_provider_config_attributes

- **Given** a `ProviderConfig` constructed with explicit values for the 8 core fields
  (name, api_base_url, model, api_key_env, timeout, max_retries, initial_retry_delay,
  rate_limit_interval)
- **When** attributes are read
- **Then** each attribute equals the value passed in.

#### test_get_api_key_from_env

- **Given** env var `TEST_PROVIDER_KEY=secret-key-123` (set via monkeypatch) and a
  provider with `api_key_env="TEST_PROVIDER_KEY"`
- **When** `get_api_key()` is called
- **Then** it returns `"secret-key-123"`.

#### test_get_api_key_returns_none_when_not_set

- **Given** a provider with `api_key_env="NONEXISTENT_KEY"` and that variable absent
  from the environment (monkeypatch-delenv'd with `raising=False`)
- **When** `get_api_key()` is called
- **Then** it returns `None`.

#### test_providers_from_dicts_happy_path

- **Given** a raw list of two dicts — one specifying all 16 allowed keys (the 0.2.0
  swap: `transport: "relay"` where `proxy` used to be), one specifying
  only the 4 required keys
- **When** `providers_from_dicts(raw)` is called
- **Then** it returns 2 `ProviderConfig` instances in input order; the first compares
  equal (field-for-field, lists/dicts by value) to `ProviderConfig(**full_dict)`.

#### test_providers_from_dicts_optional_defaults

- **Given** a raw dict with only the 4 required keys
- **When** parsed into a `ProviderConfig`
- **Then** defaults are `timeout=60.0`, `max_retries=2`, `initial_retry_delay=5.0`,
  `rate_limit_interval=0.0`, `max_concurrent=None`, `transport=None`, `fallback_models=[]`,
  `extra_headers={}`.
- **And** parsing two such dicts yields independent mutable defaults
  (`fallback_models` / `extra_headers` are not shared between instances).

#### test_provider_config_cooldown_defaults

- **Given** a `ProviderConfig` constructed with only the 4 required keys
- **When** the cooldown fields are read
- **Then** defaults are `terminal_cooldown_s=1800.0`,
  `unavailable_cooldown_s=21600.0`, `unannounced_rate_limit_cooldown_s=3600.0`,
  `honour_announced_quota=True` (the 0.2.0 hard-coded windows, now per-provider
  fields).

#### test_providers_from_dicts_accepts_cooldown_keys

- **Given** a raw dict specifying all four cooldown keys with non-default values
  (`terminal_cooldown_s`, `unavailable_cooldown_s`,
  `unannounced_rate_limit_cooldown_s`, `honour_announced_quota=False`)
- **When** `providers_from_dicts([entry])` is called
- **Then** the returned `ProviderConfig` carries exactly those values (strict
  parsing accepts the new keys; full round-trip).

#### test_providers_from_dicts_unknown_key_raises

- **Given** a raw dict containing an unknown key (e.g. a `timout` typo)
- **When** `providers_from_dicts([entry])` is called
- **Then** `ValueError` is raised whose message names the unknown key AND the allowed
  key set (message contains the unknown key plus each allowed key name).

#### test_providers_from_dicts_removed_proxy_key_raises

- **Given** the full dict plus a `proxy` key (the field removed in the 0.2.0
  transport swap)
- **When** `providers_from_dicts([entry])` is called
- **Then** `ValueError` is raised whose message contains "proxy" and the allowed
  key set (removal regression pin).

#### test_providers_from_dicts_missing_required_key_raises

- **Given** the 4 minimal-entry variants, each with exactly one required key removed
- **When** `providers_from_dicts([entry])` is called for each variant (loop inside the
  test)
- **Then** each call raises `ValueError` naming the missing key; when the entry still
  carries its `name`, the message names that provider as well.

## Invariants

- Allowed key set == the 16 `ProviderConfig` dataclass field names including
  `transport` and the four cooldown keys, derived from `dataclasses.fields`
  (no drift possible when fields change).
- Required keys are exactly `name`, `api_base_url`, `model`, `api_key_env`.
- Unknown keys are rejected even when all required keys are present (typo protection).
- `get_api_key()` reads the environment at call time (never cached on the dataclass).
- `ProviderConfig` is intentionally NOT frozen — embedders mutate `fallback_models`.

## Edge cases

- Unknown-key check runs before missing-required check (a typo'd dict fails with the
  most actionable message).
- Missing `name` itself: the error still fires and names the key (provider label falls
  back to the entry index).
- Mutable defaults (`fallback_models`, `extra_headers`) must use `default_factory` —
  sharing between instances is a bug (asserted).

## Provenance

| llm-gate test | Origin |
|---|---|
| test_provider_config_attributes | ported from finbot tests/finbot/test_llm_client.py::TestProviderConfig (8-arg construction) |
| test_get_api_key_from_env | ported; `os.environ[...] =` adapted to `monkeypatch.setenv` |
| test_get_api_key_returns_none_when_not_set | ported |
| test_providers_from_dicts_happy_path | new |
| test_providers_from_dicts_optional_defaults | new (pins documented lib-default divergence from finbot YAML fill) |
| test_providers_from_dicts_unknown_key_raises | new |
| test_providers_from_dicts_missing_required_key_raises | new |
| test_providers_from_dicts_removed_proxy_key_raises | new (T2 removal regression pin) |
| test_provider_config_cooldown_defaults, test_providers_from_dicts_accepts_cooldown_keys | new (0.3.0 cooldown fields) |

T2 semantics change: `test_providers_from_dicts_happy_path` (FULL dict swaps
`proxy` → `transport: "relay"`) and `test_providers_from_dicts_optional_defaults`
(`proxy=None` → `transport=None`) follow the 0.2.0 field swap. Count 7 → 8.
0.3.0 cooldown config: count 8 → 10.
