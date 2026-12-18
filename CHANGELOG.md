# Changelog

## 0.5.0 — 2026-12-18

Per-model reasoning effort (additive).

- **Optional map on both gates.** `LLMGate` / `SyncLLMGate` accept
  `reasoning_effort_by_model: dict[str, str] | None = None`; omitting it (or
  passing `None`) leaves request bodies unchanged from 0.4.0. Keys are plain
  model ids — no `provider:model` parsing — so the same id under two providers
  shares one entry. Invalid maps raise `ValueError` at construction; ids that
  match no configured route log one warning.
- **Per-route application.** The map is applied at request build only to
  mapped routes. An explicit `reasoning_effort=` kwarg wins over the map, and
  `reasoning_effort=None` removes the key so the body never carries
  `reasoning_effort: null` (per-call opt-out). Unmapped models never receive
  the field, and every retry attempt of a mapped route carries it.
- **Fall-through on 400.** A rejected effort value is a permanent per-model
  failure, so the ladder moves on to the next route (no strip-and-retry).
- **YAML.** `llm.reasoning_effort_by_model` parses through the same
  validator; an absent map is `None`, and a bad shape/entry fails at
  `load_config`.
- **`ping()` unaffected** — it keeps its minimal body (`max_tokens=3`).
- `config.example.yaml` and the README document the feature; the map stays
  commented out in the shipped template.
- Requires `openai>=1.58.0` — `reasoning_effort` is a native parameter on the
  async client (no `extra_body`).
- Pin `llm-gate==0.5.0`.

## 0.4.0 — 2026-12-13

Global model priority ladder and provider-down short-circuit (breaking).

- **Providers are connection-only.** The provider `model` and `fallback_models`
  keys are removed. Routing priority comes from the top-level `llm.models`
  list of quoted `"<provider>:<model>"` entries: list order is priority, the
  first entry is tried first, and only the first colon splits provider from
  model (model ids may contain colons). Provider names may not contain `:`.
- **Model affinity removed.** Every call walks the ladder top to bottom; a
  previously successful model never jumps the queue.
- **Explicit overrides filter the ladder.** `complete(model=...)` tries only
  the configured routes carrying that model id; an unlisted model returns
  `AllModelsExhausted`.
- **Provider-down short-circuit.** An `APIConnectionError` or any HTTP 5xx on
  the final retry-ladder error skips ALL of that provider's remaining routes
  for the call and for `provider_cooldown_s` seconds (default 300; `0`
  re-probes on the next call). `APITimeoutError` stays a per-model failure,
  and no per-model cooldown is written on provider-down, so recovery
  re-probes the same route first.
- **Reset clears everything.** `reset_cooldowns()` clears both per-model quota
  windows and per-provider down windows.
- New public exports: `ModelRoute` and `models_from_list`.
- `config.example.yaml` documents the new priority ladder, the quoting rule,
  and `provider_cooldown_s`.

### Migration

1. Move each provider's `model` / `fallback_models` values into the top-level
   `llm.models` list as quoted `"provider:model"` entries, ordered by desired
   priority.
2. Construct with `LLMGate(cfg.providers, cfg.transports, models=cfg.models)`
   (`SyncLLMGate` accepts the same keyword).
3. Pin `llm-gate==0.4.0`; 0.3.0 configs with provider-level models fail at
   parse time with a migration hint.