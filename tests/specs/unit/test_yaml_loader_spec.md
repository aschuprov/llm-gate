# Spec: tests/test_yaml_loader.py

## Purpose

Pin `llm_gate.yaml_loader.load_config()` and the `GateConfig` it returns:
reading a YAML file, selecting the top-level `llm` mapping (sibling top-level
keys ignored, forward compatible), honoring the `enabled` kill-switch, parsing
the ordered `llm.models` priority list, and delegating entry validation to
`providers_from_dicts` / `transports_from_dicts` / `models_from_list`
(strictness applies only inside entries; cross-entry checks — a dangling
transport reference, an unknown route provider — belong to `LLMGate` init, not
the loader).

## Scope

- Module under test: `llm_gate.yaml_loader` (plus `LLMGate.__init__`
  validation for the unknown-reference boundary test).
- Pure sync tests — real config files written to pytest's `tmp_path`; env
  access only via `monkeypatch`; no network.
- 12 tests; `load_providers` retired in 0.2.0. No parametrize — the
  missing-required-key test loops the 3 required keys inside a single test
  body.
- The happy-path test doubles as the finbot shape-compatibility sanity check:
  its YAML replicates the structure of the finbot `config.yaml` `llm:`
  section (2 connection-only providers, an ordered `models:` list, `enabled`,
  ignored `circuit_breaker` sub-key inside `llm:`) with sanitized values —
  `*.example.invalid` hosts and generic env-var/model names; no real finbot
  URLs, hosts, or model catalogs enter committed files.

## Preconditions

- Package `llm-gate` installed in the active environment with the `[yaml]`
  extra (pyyaml).
- Input files created inside `tmp_path` by the tests themselves.

## Given-When-Then

### test_load_config_happy_path_with_sibling_keys

- **Given** a YAML document whose top level contains a `scraping:` sibling key
  plus an `llm:` mapping with `enabled: true`, a `circuit_breaker:` sub-key
  (ignored), a 2-provider `providers:` list (gateway routed via
  `transport: corp-gw` plus explicit tuning fields; relay minimal), an
  ordered `models:` list (`gateway:primary-a`, `relay:relay-m`, and a
  colon-bearing model id `gateway:vendor:model-v2`) and a `transports:`
  section (corp-gw `http` via `url_env: CORP_PROXY_URL`; socks-relay `socks5`
  with a literal `socks5h://` URL), with `CORP_PROXY_URL` set via monkeypatch
- **When** `load_config(path)` is called
- **Then** `GateConfig.providers` holds 2 `ProviderConfig` instances in file
  order, every field equal to the YAML value (gateway.transport == "corp-gw",
  relay minimal/defaults), `GateConfig.models` round-trips the routes in list
  order (the third keeps its full model id `vendor:model-v2`), AND
  `GateConfig.transports` round-trips 2 entries in file order (names, types,
  url/url_env placement).

### test_load_config_disabled_returns_empty_gate_config

- **Given** an `llm:` mapping with `enabled: false` whose single provider
  entry, single models entry, AND single transports entry each contain an
  unknown/bogus key (any would raise if parsed)
- **When** `load_config(path)` is called
- **Then** it returns `GateConfig([], [], [])` with no raise — the kill-switch
  short-circuits before ANY section parsing (source parity with the settings
  loader the port derives from).
- **And** (same test) falsy-but-not-false `enabled` values (`0`, `null`) with
  a valid provider present still PARSE it — only explicit YAML `false`
  disables (strict `is False` semantics; `0` and `None` are not `False`).

### test_load_config_missing_llm_section_returns_empty

- **Given** a YAML document with only unrelated top-level keys (no `llm:`)
- **When** `load_config(path)` is called
- **Then** it returns `GateConfig([], [], [])`.
- **And** (same test) an empty or comment-only document (`yaml.safe_load`
  returns `None`) returns `GateConfig([], [], [])`.
- **And** (same test) calling `load_config()` on a nonexistent path raises
  `FileNotFoundError` untouched (no wrapping into another error type).

### test_load_config_unknown_provider_key_raises

- **Given** an `llm.providers` entry carrying an unknown key (a `timout` typo)
- **When** `load_config(path)` is called
- **Then** `ValueError` is raised whose message names the unknown key.

### test_load_config_missing_required_key_raises

- **Given** the 3 minimal-entry variants, each with exactly one required key
  removed
- **When** `load_config(path)` is called per variant (loop inside the test,
  one file per variant)
- **Then** each call raises `ValueError` naming the missing key.

### test_load_config_optional_defaults

- **Given** an `llm.providers` entry specifying only the 3 required keys and
  NO `transports:` / `models:` sections
- **When** `load_config(path)` is called
- **Then** the returned `ProviderConfig` carries the library defaults
  (`timeout=60.0`, `max_retries=2`, `initial_retry_delay=5.0`,
  `rate_limit_interval=0.0`, `max_concurrent=None`, `transport=None`,
  `provider_cooldown_s=300.0`, `extra_headers={}`) — the loader applies NO
  application-style default fill (which would be 300/6/10.0/10.0) — AND
  `cfg.transports == []` AND `cfg.models == []` AND
  `cfg.reasoning_effort_by_model is None` (the new field defaults to `None`).
- **And** (same test) an explicit empty `transports: []` section also yields
  `[]`.

### test_load_config_unknown_transport_key_raises

- **Given** an `llm.transports` entry carrying an unknown key
- **When** `load_config(path)` is called
- **Then** `ValueError` is raised whose message names the unknown key
  (strictness delegation pin: the transport loader is strict too).

### test_load_config_unknown_transport_reference_surfaces_at_gate_init

- **Given** a provider referencing `transport: nope` with no such entry in
  `transports:`
- **When** `load_config(path)` is called
- **Then** it SUCCEEDS (`cfg.providers[0].transport == "nope"`,
  `cfg.transports == []`, `cfg.models == [ModelRoute("gateway", "m1")]`) —
  cross-entry validation is not the loader's job.
- **And** (same test) constructing
  `LLMGate(cfg.providers, cfg.transports, models=cfg.models)` raises
  `ValueError` naming the provider ("gateway") AND the referenced name
  ("nope").

### test_example_config_template_matches_current_schema

- **Given** the shipped `config.example.yaml`
- **When** `load_config()` parses it and `LLMGate` is constructed with its
  routes
- **Then** `cfg.reasoning_effort_by_model is None` (the documented block stays
  COMMENTED — the shipped template is behavior-neutral),
  providers are `primary`/`backup`, the models ladder is exactly
  `primary:gpt-4o-mini`, `backup:llama-3.1-8b-instruct`, `primary:gpt-4o`,
  and `gate.models == cfg.models` (every route references a real provider).
- **And** the raw template text contains the 0.4.0 guidance paragraphs:
  "LIST ORDER IS PRIORITY", "QUOTE every entry", and
  "provider_cooldown_s", plus the 0.5.0 hint
  "reasoning_effort_by_model" — the template cannot silently drift from the
  features it documents.

### test_load_config_parses_models_section

- **Given** an `llm.models` list with `"gateway:first"` and
  `"gateway:vendor:second"`
- **When** `load_config(path)` is called
- **Then** `cfg.models` is `[ModelRoute("gateway", "first"),
  ModelRoute("gateway", "vendor:second")]` — order preserved, only the first
  colon splits provider from model.

### test_load_config_parses_reasoning_effort_map

- **Given** an `llm:` document with routes `"gateway:m1"` / `"gateway:m2"` and
  a `reasoning_effort_by_model: {"m1": "low", "m2": "high"}` mapping
- **When** `load_config(path)` is called
- **Then** `cfg.reasoning_effort_by_model == {"m1": "low", "m2": "high"}` and
  `LLMGate(cfg.providers, cfg.transports, models=cfg.models,
  reasoning_effort_by_model=cfg.reasoning_effort_by_model)` stores that map
  (the loader parses it; the gate does NOT read `GateConfig` itself).
- **And** (same test) an invalid document — a non-mapping `[low]` and a
  mapping with a blank entry `{"m1": ""}` — makes `load_config` raise
  `ValueError` naming `reasoning_effort_by_model` (validation is delegated to
  `reasoning_effort_by_model_from_any`, so bad YAML fails at load, not only
  at gate init).

### test_load_config_flags_unquoted_model_mapping

- **Given** an unquoted `- gateway: gpt` entry (YAML parses it as a mapping)
- **When** `load_config(path)` is called
- **Then** `ValueError` contains "quote" and "provider:model".

## Invariants

- Recognized `llm` children == `enabled` / `providers` / `transports` /
  `models` / `reasoning_effort_by_model`; every other child key is ignored
  (forward compatibility), as are sibling top-level keys of `llm:`.
- Strictness boundary: strict INSIDE both entry types (provider dicts and
  transport dicts, via the strict `*_from_dicts` loaders); NO cross-entry
  validation in the loader — an unknown transport reference surfaces at
  `LLMGate` init instead.
- `enabled` defaults to `True` when absent; only explicit YAML `false`
  disables (strict `is False` — `0` / `null` leave the gate enabled), and it
  returns `GateConfig([], [], [])` BEFORE parsing any section.
- An empty or comment-only document (`safe_load` → `None`) is treated as no
  config → `GateConfig([], [])` (the `or {}` guard).
- The file is read with explicit `encoding="utf-8"` — locale-default codecs
  on Windows must not mangle or reject non-ASCII configs (source parity).
- pyyaml is imported lazily inside `load_config`; the ImportError hint names
  `load_config()` (`pip install llm-gate[yaml]`); `import llm_gate` never
  pulls `yaml` into `sys.modules` (verified by the phase-gate command, not a
  unit test — cleanly simulating ModuleNotFoundError requires import-machinery
  hacks out of proportion to the 3-line guard branch).
- No default provider injection and no optional-key default fill — the
  `ProviderConfig` / `TransportConfig` dataclass defaults are the single
  source of defaults.
- `GateConfig.transports` and `GateConfig.models` both use `default_factory`
  — no shared mutable default; a missing or empty `transports:` / `models:`
  section yields `[]` (direct-only configs keep working).
  `GateConfig.reasoning_effort_by_model` is now the LAST field (default
  `None`), so the positional `GateConfig([], [], [])` pin stays valid.
- `reasoning_effort_by_model` is parsed through
  `reasoning_effort_by_model_from_any`; absent -> `None`, and a non-mapping
  or a blank entry fails at load with a ValueError naming the parameter.
- Value-type coercion/validation is out of scope: YAML scalars pass through
  to the dataclasses untouched.

## Edge cases

- Empty or absent `transports:` / `models:` section under `llm:` → `[]`
  (pinned in the optional-defaults test).
- Bogus entries under a disabled gate — in `providers`, `models`, AND
  `transports` — are never parsed (pinned in the disabled test).
- Unknown transport reference passes `load_config` and fails at `LLMGate`
  init naming both sides (pinned in the boundary test).
- Empty (0-byte) or comment-only document → `safe_load` returns `None` →
  `GateConfig([], [])`, never an `AttributeError` (pinned in the
  missing-section test).
- Missing config file → `FileNotFoundError` propagates unchanged (pinned in
  the missing-section test).
- pyyaml not installed at call time → `ImportError` advising
  `pip install llm-gate[yaml]` (straight-line guard; covered by the
  lazy-import phase-gate check, not a unit test).

## Provenance

| llm-gate test | Origin |
|---|---|
| test_load_config_happy_path_with_sibling_keys | carried+renamed from test_load_providers_happy_path_with_sibling_keys (gains the transports: section) |
| test_load_config_disabled_returns_empty_gate_config | carried+renamed from test_load_providers_disabled_returns_empty (gains the bogus transports key) |
| test_load_config_missing_llm_section_returns_empty | carried+renamed from test_load_providers_missing_llm_section_returns_empty |
| test_load_config_unknown_provider_key_raises | carried+renamed from test_load_providers_unknown_provider_key_raises |
| test_load_config_missing_required_key_raises | carried+renamed from test_load_providers_missing_required_key_raises |
| test_load_config_optional_defaults | carried+renamed from test_load_providers_optional_defaults (gains transports asserts) |
| test_load_config_unknown_transport_key_raises | new (transport-loader strictness delegation pin) |
| test_load_config_unknown_transport_reference_surfaces_at_gate_init | new (loader/gate validation-boundary pin) |
| test_load_config_parses_models_section, test_load_config_flags_unquoted_model_mapping | new (0.4.0 `llm.models`) |
| test_example_config_template_matches_current_schema | new (0.4.0 template drift guard) |
| test_load_config_parses_reasoning_effort_map | new (0.5.0 `llm.reasoning_effort_by_model`) |

6 carried-and-renamed from the load_providers tests + 5 new (0.4.0) + 1 new
(0.5.0).

Plan-sketch deviation (§1.9): the source application loader reads the file
with `encoding="utf-8"` and guards `safe_load(...) or {}`; the plan §1.9
sketch omitted both. Restored for source parity — the empty-document guard
is pinned in the missing-section test.
