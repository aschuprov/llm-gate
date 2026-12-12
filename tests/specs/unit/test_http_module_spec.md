# Spec: tests/test_http_module.py

## Purpose

Pin the pluggable HTTP client module: `http_module` is an explicit gate ctor
choice (`"httpx"` default, `"httpx2"` optional extra, never a hard dependency),
unknown or uninstalled names fail fast at construction, and the resolved module
is the single construction site for the per-provider HTTP client. On the httpx
path only, `verify=True` is backed by the OS trust store via `truststore` when
importable (deliberate behavior change; opt-outs: `ca_bundle`,
`verify_ssl: false`). The httpx2 path keeps plain `True` (unchanged vs 0.2.0).

## Scope

- Seams under test: `llm_gate.gate._find_spec`, `_resolve_http_module`,
  `_load_truststore` (all module-level, all patched per test); ctor param
  `LLMGate(http_module=...)`; `_resolve_verify` via observed AsyncClient kwargs.
- The autouse `_no_truststore` conftest fixture pins `_load_truststore ->
  lambda: None` for the whole suite (truststore IS installed in the dev venv;
  without the pin every httpx-path TLS baseline would drift to an SSLContext).
  Truststore tests re-patch `_load_truststore` inside the test body — the
  inner patch wins.
- The gate never imports the real `httpx2` package: the httpx2 tests inject a
  fake module via `_resolve_http_module`. (openai 3.68 itself imports httpx2
  transitively at conftest import time — outside the gate's control, which is
  why `test_default_...` scrubs `sys.modules` first.) That test pins the
  meaningful half: a default-path call does not (re)import httpx2.
- 7 tests. No parametrize — multi-case checks loop inside a single test body.

## Preconditions

- Package `llm-gate` installed editable in the active environment.
- `make_provider` sets `<NAME>_API_KEY` via monkeypatch; `make_transport`
  builds hand-built `TransportConfig` objects (the strict loader rejects
  `verify_ssl=False` + `ca_bundle` together, but programmatic construction
  can still produce that pair — the gate must resolve it deterministically).
- Autouse `no_real_clients` (AsyncOpenAI + httpx.AsyncClient blocked) and
  `_no_truststore` apply; tests re-patch the specific seam they exercise.

## Given-When-Then

#### test_default_http_module_is_httpx_with_standard_kwargs
- **Given** a direct provider on a default-constructed gate
  (`http_module` unset) and `_resolve_http_module` patched with a Mock
- **When** `complete()` triggers lazy client construction
- **Then** the resolver was asked for `"httpx"` exactly once; the module's
  `AsyncClient` got exactly `timeout`, `trust_env=False`, `verify=True` (no
  `proxy` kwarg); and the gate never imported `"httpx2"` — `sys.modules` does
  not contain it after the call (a delitem precondition scrubs openai's
  transitive import so the check is meaningful).

#### test_unknown_http_module_raises_value_error_listing_choices
- **Given** a valid provider and `http_module="requests"`
- **When** the gate is constructed
- **Then** `ValueError` fires before any provider processing, and the message
  contains both `'httpx'` and `'httpx2'`.

#### test_httpx2_absent_raises_value_error_naming_extra
- **Given** a valid provider, `http_module="httpx2"`, and `_find_spec`
  patched to return `None` (package absent)
- **When** the gate is constructed
- **Then** `ValueError` names `"httpx2"` and the exact install token
  `llm-gate[httpx2]`.

#### test_httpx2_module_builds_client_with_same_kwargs_and_logs_module_name
- **Given** an http proxy transport (literal URL), `http_module="httpx2"`
  with `_find_spec` returning a non-None sentinel, `_resolve_http_module`
  returning a fake module (Mock), and AsyncOpenAI patched
- **When** `complete()` triggers lazy client construction
- **Then** the fake module's `AsyncClient` got the same kwargs as the httpx
  path (`proxy`, `trust_env=False`, `verify=True`, `timeout`); AsyncOpenAI
  received the fake module's client instance as `http_client`; and an INFO
  record of `llm_gate.gate` names `httpx2`.

#### test_httpx2_path_never_applies_truststore
- **Given** an httpx2 gate (`_find_spec` sentinel, fake module) with
  `_load_truststore` patched to a fake truststore module whose
  `SSLContext(...)` returns a sentinel context
- **When** clients are built for a direct-default provider and a
  `ca_bundle` provider (loop)
- **Then** `verify` is `True` for the default case and the ca_bundle path for
  the bundle case — never the sentinel SSLContext (truststore is httpx-path
  only), and `SSLContext` is never called.

#### test_truststore_precedence_on_httpx_path
- **Given** httpx-path gates with `_load_truststore` looped over four
  variants: fake module (SSLContext -> sentinel) with a transport=None
  provider; fake module with `verify_ssl=False`; fake module with
  `ca_bundle` (AND `verify_ssl=False` — bundle wins over the flag);
  loader -> None
- **When** clients are built per variant
- **Then** `verify` is respectively the sentinel SSLContext (truststore
  backs direct providers too, not just proxied ones), `False`, the ca_bundle
  path, and `True`.

#### test_real_truststore_loader_yields_ssl_context_on_httpx_path
- **Given** the REAL `_load_truststore` (re-patched over the autouse
  `_no_truststore` pin), truststore importable (importorskip otherwise), a
  default httpx gate with a direct provider
- **When** a client is built
- **Then** `AsyncClient` receives `verify=` that is a real `ssl.SSLContext`
  instance — the production default-path wiring, not a Mock sentinel.

#### test_client_init_log_names_module_never_url
- **Given** an http transport whose URL carries credentials
  (`http://user:secret@...`) on a default httpx gate
- **When** client construction runs under DEBUG capture
- **Then** some INFO record of `llm_gate.gate` names the module
  (`httpx.AsyncClient`); the credential URL (and its userinfo) appears in NO
  captured record at any level.

## Invariants

- Single construction site: only `_get_client` builds HTTP clients, via
  `_resolve_http_module(self._http_module).AsyncClient(**client_kwargs)`;
  the module reference is the only thing that differs between paths.
- Default-path identity: `_resolve_http_module("httpx")` returns the same
  `sys.modules` object as the module-level `import httpx`, so patching
  `llm_gate.gate.httpx.AsyncClient` keeps gating the default path.
- `httpx2` is never a hard dependency and never imported by the gate on the
  default path (pinned by the scrubbed `sys.modules` check).
- Precedence `ca_bundle > verify_ssl=False > truststore > True`; truststore
  applies to direct (transport=None) providers; the httpx2 path falls to
  `True`.
- Ctor fails fast on bad `http_module` BEFORE provider validation.
- Log hygiene (B29 extension): the client-init line carries the module name
  and provider name only — never a URL or credential.

## Edge cases

- Hand-built transport with both `ca_bundle` and `verify_ssl=False`
  (loader-forbidden, ctor-legal): ca_bundle wins deterministically.
- truststore importable but transport opted out via `verify_ssl=False`:
  no SSLContext is built.
- Loader returning None (package absent): httpx path degrades to plain
  `verify=True`, never raises.

## Provenance

| llm-gate test | Origin |
|---|---|
| test_default_http_module_is_httpx_with_standard_kwargs | new (no source-project counterpart) |
| test_unknown_http_module_raises_value_error_listing_choices | new |
| test_httpx2_absent_raises_value_error_naming_extra | new |
| test_httpx2_module_builds_client_with_same_kwargs_and_logs_module_name | new |
| test_httpx2_path_never_applies_truststore | new |
| test_truststore_precedence_on_httpx_path | new |
| test_real_truststore_loader_yields_ssl_context_on_httpx_path | new |
| test_client_init_log_names_module_never_url | new (extends B29 pin of test_gate.py) |
