# Spec: tests/test_transport.py

## Purpose

Pin `llm_gate.transport`: the `TransportConfig` dataclass (fields, defaults,
env-based URL resolution) and `transports_from_dicts()` strict parsing
(validation matrix V1-V12 in the fixed check order), plus the deliberate
loader/gate name-check split (blank and duplicate transport names are a
gate-init concern, never a loader error).

## Scope

- Module under test: `llm_gate.transport` — imported directly from the
  submodule (transport names are NOT exported from `llm_gate.__init__` until
  phase T3).
- Pure sync tests; env access via `monkeypatch` only; no network, no
  filesystem, no gate import.
- 9 tests. No parametrize — multi-case checks loop inside a single test body
  (V5-V10 in one loop; the three falsy `verify_ssl` values in one loop).

## Preconditions

- Package `llm-gate` installed editable in the active environment.
- Stdlib-only module — no `[yaml]`/`[socks]` extra needed.

## Given-When-Then

#### test_transport_config_defaults
- **Given** `TransportConfig(name="t", type="http", url="http://p:8080")`
  constructed with only the fields a real entry must supply
- **When** the optional-field attributes are read
- **Then** `verify_ssl` is `True`, `url_env` is `None`, `ca_bundle` is `None`.
- **And** no mutable-default fields exist, so no isolation companion test is
  needed.

#### test_get_url_literal_env_and_direct
- **Given** four configs: literal `url` + `url_env` both set; `url_env` only
  with the var set via `monkeypatch`; `url_env` only with the var unset
  (`monkeypatch.delenv`, `raising=False`); neither field (direct)
- **When** `get_url()` is called on each
- **Then** the literal `url` wins over `url_env`; the env case returns the var
  value; the unset case returns `None`; the direct case returns `None`.
- **And** (same test) a var set to the empty string makes `get_url()` return
  `""` — falsy, treated as unset downstream (those semantics are pinned at the
  gate in B23, not here).

#### test_transports_from_dicts_happy_path
- **Given** 4 valid entries: direct with `verify_ssl=False`; http with literal
  `url`; socks5 with `url_env`; http with `url` AND `ca_bundle`
  (`verify_ssl` left at default `True` — falsy `verify_ssl` + `ca_bundle` is
  V11-invalid)
- **When** `transports_from_dicts(raw)` is called
- **Then** a 4-length list in input order, each entry comparing equal to
  `TransportConfig(**entry)`. (V12; both TLS round-trips covered — the falsy
  flag on the direct entry, the `ca_bundle` path branch on the 4th.)

#### test_transports_from_dicts_unknown_key_raises
- **Given** an entry with a key outside the 6-field set
- **When** parsed
- **Then** `ValueError` whose message contains the unknown key AND every
  allowed key name. (V1.)

#### test_transports_from_dicts_missing_required_key_raises
- **Given** the two variants (name removed; type removed), looped inside the
  test
- **When** each is parsed
- **Then** each raises `ValueError` naming the missing key; the name-missing
  variant's message carries the fallback label `#<i>`; the type-missing
  variant's message carries the entry's name as the label. (V2/V3.)

#### test_transports_from_dicts_unknown_type_raises
- **Given** an entry with `type="tor"`
- **When** parsed
- **Then** `ValueError` naming `'tor'` and all three allowed types
  (`direct`, `http`, `socks5`). (V4.)

#### test_transports_from_dicts_url_rules
- **Given** the 6 invalid entries looped inside the test: direct+`url`;
  direct+`url_env`; http with BOTH `url` and `url_env`; socks5 with NEITHER;
  http with a `socks5://` url; socks5 with an `http://` url
- **When** each is parsed alone
- **Then** each raises `ValueError` with a distinguishing substring
  ("forbidden for type 'direct'" / "got both" / "got neither" /
  "must start with"). (V5-V10.)

#### test_transports_from_dicts_tls_contradiction_raises
- **Given** `ca_bundle` set, looped over `verify_ssl` in (`False`, `0`,
  `None` — YAML `null`)
- **When** parsed
- **Then** `ValueError` each time. **And** (same test) an entry with
  `ca_bundle` but NO `verify_ssl` key parses fine (default `True`; only
  explicit falsy triggers). (V11.)

#### test_loader_leaves_name_checks_to_gate
- **Given** entries with a blank name `""` and two entries sharing one name
- **When** parsed
- **Then** BOTH parse without error (name policing is gate-init — the
  provider-split parity: loader validates per-entry shape, gate validates
  cross-entry invariants).

## Invariants

- Allowed key set == the 6 `TransportConfig` field names, derived from
  `dataclasses.fields` at import time — no drift when fields change.
- Required keys are exactly `name` and `type`.
- Fixed check order per entry: unknown-key → required → type → URL rules →
  TLS (error precedence deterministic).
- The loader itself never reads `os.environ` — `get_url()` does, at call
  time, never cached.
- The scheme check applies to `url` only, NEVER to the `url_env` value (a
  var name has no scheme).

## Edge cases

- Error label falls back to `#<index>` when `name` is missing from the entry.
- Falsy `verify_ssl` boundary: `0` / `null` DO trigger V11; key absence
  passes (defaults `True`).
- A literal blank `url=""` is rejected by the loader for `http`/`socks5` (the
  scheme check fails on it); only a hand-built `TransportConfig` can carry it,
  and then `get_url()` truthiness falls through and treats it as unset
  downstream.
- `direct` + TLS fields (`verify_ssl` / `ca_bundle`) is VALID — TLS options
  apply to all transport types.

## Provenance

| llm-gate test | Origin |
|---|---|
| test_transport_config_defaults | new (no source-project counterpart) |
| test_get_url_literal_env_and_direct | new |
| test_transports_from_dicts_happy_path | new |
| test_transports_from_dicts_unknown_key_raises | new |
| test_transports_from_dicts_missing_required_key_raises | new |
| test_transports_from_dicts_unknown_type_raises | new |
| test_transports_from_dicts_url_rules | new |
| test_transports_from_dicts_tls_contradiction_raises | new |
| test_loader_leaves_name_checks_to_gate | new |
