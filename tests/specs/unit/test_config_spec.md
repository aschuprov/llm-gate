# Spec: tests/test_config.py

## Purpose

Pin `llm_gate.config`: the connection-only `ProviderConfig` dataclass
(attributes, env-based API key lookup, cooldown defaults),
`providers_from_dicts()` strict parsing, the frozen `ModelRoute` value type,
`models_from_list()` ordered priority parsing, and the
`reasoning_effort_by_model_from_any()` per-model effort-map validator.

## Scope

- Module under test: `llm_gate.config`.
- 21 tests (18 pre-0.5.0 + 3 reasoning-effort map checks).
- Pure sync tests — env access via `monkeypatch` only, no network, no filesystem.
- No parametrize — the missing-required-key, bad-shape, and removed-key checks
  loop their cases inside one test body.

## Preconditions

- Package `llm-gate` installed in the active environment (editable).
- Env manipulation exclusively through `monkeypatch.setenv` / `monkeypatch.delenv`.

## Given-When-Then

#### test_provider_config_attributes

- **Given** a `ProviderConfig` constructed with explicit connection fields
  (name, api_base_url, api_key_env, timeout, max_retries,
  initial_retry_delay, rate_limit_interval)
- **When** attributes are read
- **Then** each attribute equals the value passed in.

#### test_get_api_key_from_env

- **Given** env var `TEST_PROVIDER_KEY=secret-key-123` and a provider with
  `api_key_env="TEST_PROVIDER_KEY"`
- **When** `get_api_key()` is called
- **Then** it returns `"secret-key-123"`.

#### test_get_api_key_returns_none_when_not_set

- **Given** a provider with `api_key_env="NONEXISTENT_KEY"` and that variable
  absent from the environment
- **When** `get_api_key()` is called
- **Then** it returns `None`.

#### test_providers_from_dicts_happy_path

- **Given** a raw list of two dicts — one with every allowed key (including
  `provider_cooldown_s`), one with only the 3 required keys
- **When** `providers_from_dicts(raw)` is called
- **Then** it returns 2 `ProviderConfig` instances in input order; the first
  compares equal to `ProviderConfig(**full_dict)`.

#### test_providers_from_dicts_optional_defaults

- **Given** a raw dict with only the 3 required keys
- **When** parsed into a `ProviderConfig`
- **Then** defaults are `timeout=60.0`, `max_retries=2`,
  `initial_retry_delay=5.0`, `rate_limit_interval=0.0`,
  `max_concurrent=None`, `transport=None`, `provider_cooldown_s=300.0`,
  `extra_headers={}`.
- **And** parsing two such dicts yields independent mutable defaults
  (`extra_headers` is not shared).

#### test_provider_config_cooldown_defaults

- **Given** a `ProviderConfig` constructed with only the 3 required keys
- **When** the cooldown fields are read
- **Then** defaults are `terminal_cooldown_s=1800.0`,
  `unavailable_cooldown_s=21600.0`,
  `unannounced_rate_limit_cooldown_s=3600.0`,
  `provider_cooldown_s=300.0`, `honour_announced_quota=True`.

#### test_providers_from_dicts_accepts_cooldown_keys

- **Given** a raw dict specifying all five cooldown keys with non-default
  values
- **When** `providers_from_dicts([entry])` is called
- **Then** the returned `ProviderConfig` carries exactly those values.

#### test_providers_from_dicts_unknown_key_raises

- **Given** a raw dict containing an unknown key (`timout`)
- **When** `providers_from_dicts([entry])` is called
- **Then** `ValueError` names the unknown key AND the allowed key set.

#### test_providers_from_dicts_removed_proxy_key_raises

- **Given** the full dict plus a `proxy` key
- **When** `providers_from_dicts([entry])` is called
- **Then** `ValueError` contains "proxy" and the allowed key set.

#### test_providers_from_dicts_missing_required_key_raises

- **Given** the 3 minimal-entry variants, each missing one required key
- **When** `providers_from_dicts([entry])` is called per variant (loop inside
  the test)
- **Then** each call raises `ValueError` naming the missing key; when the
  entry still carries its `name`, the message names that provider too.

#### test_providers_from_dicts_rejects_colon_in_name

- **Given** a provider entry with `name: "gateway:primary"`
- **When** parsed
- **Then** `ValueError` names the provider and explains that model routes use
  `'<provider>:<model>'` syntax.

#### test_providers_from_dicts_model_key_migration_hint

- **Given** provider entries carrying the removed `model` or
  `fallback_models` keys (loop inside the test)
- **When** parsed
- **Then** `ValueError` names the removed key and points at the top-level
  `llm.models` list with `'<provider>:<model>'` entries.

#### test_model_route_is_frozen_and_str

- **Given** `ModelRoute(provider="p1", model="gpt:4")`
- **When** an attribute is assigned and `str()` is called
- **Then** assignment raises `FrozenInstanceError` and `str()` is
  `"p1:gpt:4"`.

#### test_models_from_list_parses_strings_and_routes

- **Given** a mixed list of strings and `ModelRoute` objects
- **When** `models_from_list` runs
- **Then** it returns `ModelRoute` objects in input order.

#### test_models_from_list_splits_first_colon_only

- **Given** `"p1:vendor:model:v2"`
- **When** parsed
- **Then** provider is `"p1"` and model is `"vendor:model:v2"`.

#### test_models_from_list_rejects_bad_shape

- **Given** the entries `""`, `"p1"`, `":"`, `"p1:"`, `":m"`, `42`, `None`
  (loop inside the test)
- **When** each is parsed
- **Then** each raises `ValueError`.

#### test_models_from_list_flags_yaml_mapping_misparse

- **Given** an entry that is a mapping (`{"p1": "gpt"}`, what YAML produces
  for an unquoted `- p1: gpt`)
- **When** parsed
- **Then** `ValueError` tells the user to quote `"provider:model"`.

#### test_models_from_list_rejects_duplicate_route

- **Given** `["p1:m1", "p1:m1"]`
- **When** parsed
- **Then** `ValueError` says "duplicate".
- **And** (same test) `["p1:m1", "p2:m1"]` parses — same model under different
  providers is allowed.

#### test_reasoning_effort_map_passes_through_copy

- **Given** a mapping of plain model ids to provider-specific effort strings,
  including a value with surrounding whitespace (`{"m1": "low", "m2": " high "}`)
- **When** `reasoning_effort_by_model_from_any(raw)` is called
- **Then** it returns a NEW `dict[str, str]` equal to the input with keys and
  values stored verbatim (no stripping, no case folding)
- **And** mutating the result does not touch the caller's mapping; an empty
  mapping returns an empty dict (not `None`).

#### test_reasoning_effort_map_none_returns_none

- **Given** `raw=None`
- **When** the helper is called
- **Then** it returns `None` (an absent YAML key stays absent; the gate
  normalises `None` to `{}` itself).

#### test_reasoning_effort_map_rejects_invalid_shape

- **Given** invalid raw values looped inside the test: a non-dict (`[]`, `1`,
  `"low"`), a non-str key (`{1: "low"}`), a non-str value (`{"m1": 1}`,
  `{"m1": None}`), a blank key (`{"": "low"}`, `{"  ": "low"}`), and a blank
  value (`{"m1": ""}`, `{"m1": "  "}`)
- **When** each is passed to the helper
- **Then** each raises `ValueError` whose message names
  `reasoning_effort_by_model`
- **And** (same test) a two-entry mapping with a bad SECOND entry
  (`{"good": "low", 2: "late-bad"}`) reports that entry — insertion order
  decides, the first bad entry wins deterministically.

## Invariants

- Allowed key set == the `ProviderConfig` dataclass field names (derived from
  `dataclasses.fields`, so it cannot drift).
- Required provider keys are exactly `name`, `api_base_url`, `api_key_env`.
- Unknown keys are rejected even when all required keys are present.
- `model` / `fallback_models` are removed keys with a targeted migration hint.
- Provider names containing `:` are rejected at parse time.
- `get_api_key()` reads the environment at call time (never cached).
- `ProviderConfig` is intentionally NOT frozen.
- `ModelRoute` is frozen; `models_from_list` preserves input order and rejects
  duplicates.
- Provider-existence validation is NOT done here — it belongs to
  `LLMGate.__init__`.
- `reasoning_effort_by_model_from_any` validates shape AND entries in one
  place so both `LLMGate.__init__` and `load_config` reuse it; `None` passes
  through, every dict (including `{}`) becomes a fresh copy, and key/value
  strings are stored verbatim.

## Edge cases

- Unknown-key check runs before missing-required check.
- Missing `name` itself: the error names the key and uses the entry index as
  the label.
- Mutable `extra_headers` uses `default_factory` (asserted).
- A colon in a provider name is rejected; colons in the model id are allowed.
- `models_from_list` accepts `ModelRoute` objects as well as strings.
- Empty model-id sides (`"p:"`, `":m"`, `":"`) are rejected.
- YAML mapping entries get the quote-the-string hint.
- Reasoning-effort validation walks entries in insertion order: the first bad
  key or value raises deterministically; whitespace-only keys/values count as
  blank.