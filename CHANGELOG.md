# Changelog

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