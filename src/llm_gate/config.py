"""Provider configuration, model routes, and strict dict parsing."""

# pyright: strict

import os
from collections.abc import Sequence
from dataclasses import dataclass, field, fields
from typing import Any, cast


@dataclass
class ProviderConfig:
    """Connection settings for a single OpenAI-compatible LLM provider.

    Providers are connection-only: model selection lives in the gate's
    ordered model-route list. Intentionally not frozen: embedders may mutate
    fields at runtime.
    """

    name: str
    api_base_url: str
    api_key_env: str
    timeout: float = 60.0
    max_retries: int = 2
    initial_retry_delay: float = 5.0
    rate_limit_interval: float = 0.0
    # Limits parallel requests; supersedes rate_limit_interval when set
    max_concurrent: int | None = None
    # Name of a TransportConfig to route this provider through; None → direct egress
    transport: str | None = None
    # Cooldown seconds written on failure paths; 0 disables that cooldown
    terminal_cooldown_s: float = 1800.0        # terminal failure after full ladder
    unavailable_cooldown_s: float = 21600.0    # 403/404 dead catalog entry
    unannounced_rate_limit_cooldown_s: float = 3600.0  # 429 without a window
    # Provider-wide skip window after a connection error or 5xx
    provider_cooldown_s: float = 300.0
    # False → announced 429 retry windows use the normal retry ladder, no skip state
    honour_announced_quota: bool = True
    extra_headers: dict[str, str] = field(default_factory=dict[str, str])

    def get_api_key(self) -> str | None:
        """Get API key from the environment variable named by api_key_env."""
        return os.environ.get(self.api_key_env)


@dataclass(frozen=True)
class ModelRoute:
    """One entry in the global priority ladder: model served by a provider.

    ``provider`` must match a :class:`ProviderConfig` name and must not contain
    ``":"``; ``model`` may contain colons (only the first colon in a config
    string separates provider from model).
    """

    provider: str
    model: str

    def __str__(self) -> str:
        return f"{self.provider}:{self.model}"


_ALLOWED_KEYS = frozenset(f.name for f in fields(ProviderConfig))
_REQUIRED_KEYS = ("name", "api_base_url", "api_key_env")
_REMOVED_MODEL_KEYS = frozenset({"model", "fallback_models"})


def providers_from_dicts(raw: list[dict[str, Any]]) -> list[ProviderConfig]:
    """Build ProviderConfig instances from raw dicts with strict validation.

    Raises:
        ValueError: On an unknown key (message names the key and the allowed key
            set; ``model`` / ``fallback_models`` get a 0.4.0 migration hint), on
            a missing required key (message names the provider and the key), or
            on a provider name containing ``":"`` (model routes use
            ``"<provider>:<model>"``).
    """
    configs: list[ProviderConfig] = []
    for index, entry in enumerate(raw):
        label = entry.get("name", f"#{index}")
        unknown = set(entry) - _ALLOWED_KEYS
        if unknown:
            removed = sorted(unknown & _REMOVED_MODEL_KEYS)
            if removed:
                raise ValueError(
                    f"provider {label!r}: key(s) {removed} were removed in 0.4.0; "
                    f"declare models in the top-level 'llm.models' list as "
                    f"'<provider>:<model>' entries"
                )
            raise ValueError(
                f"provider {label!r}: unknown key(s) {sorted(unknown)}; "
                f"allowed keys: {sorted(_ALLOWED_KEYS)}"
            )
        for key in _REQUIRED_KEYS:
            if key not in entry:
                raise ValueError(f"provider {label!r}: missing required key {key!r}")
        name = entry["name"]
        if isinstance(name, str) and ":" in name:
            raise ValueError(
                f"provider {label!r}: name must not contain ':' "
                f"(model routes use '<provider>:<model>' syntax)"
            )
        configs.append(ProviderConfig(**entry))
    return configs


def _parse_model_entry(entry: Any, index: int) -> ModelRoute:
    """Normalize one ``"<provider>:<model>"`` string or ModelRoute entry."""
    if isinstance(entry, ModelRoute):
        if not entry.provider or not entry.model:
            raise ValueError(
                f"model entry #{index} must have non-empty provider and model"
            )
        if ":" in entry.provider:
            raise ValueError(
                f"model entry #{index}: provider must not contain ':' "
                f"(got {entry.provider!r})"
            )
        return entry
    if isinstance(entry, dict):
        raise ValueError(
            f"model entry #{index} is a mapping, not a string; YAML parses "
            f"'- provider: model' as a mapping - quote the entry as "
            f"'- \"provider:model\"'"
        )
    if not isinstance(entry, str):
        raise ValueError(
            f"model entry #{index} must be a string 'provider:model' or "
            f"ModelRoute, got {type(entry).__name__}"
        )
    if not entry:
        raise ValueError(f"model entry #{index} must not be empty")
    if ":" not in entry:
        raise ValueError(
            f"model entry #{index} {entry!r} must be in 'provider:model' form"
        )
    provider, model = entry.split(":", 1)
    if not provider or not model:
        raise ValueError(
            f"model entry #{index} {entry!r} must have non-empty provider and model"
        )
    return ModelRoute(provider=provider, model=model)


def models_from_list(raw: Sequence[Any]) -> list[ModelRoute]:
    """Parse an ordered model-priority list; first entry is tried first.

    Accepts ``"<provider>:<model>"`` strings and already-parsed ModelRoute
    objects. Splits strings on the FIRST colon, so model ids may contain
    colons. Shape validation only — provider-reference validation belongs to
    :class:`llm_gate.gate.LLMGate` init.

    Raises:
        ValueError: On a non-string/non-route entry (a mapping gets a YAML
            quoting hint), an empty entry, a missing colon, an empty provider
            or model side, or a duplicate ``(provider, model)`` route.
    """
    routes: list[ModelRoute] = []
    seen: set[tuple[str, str]] = set()
    for index, entry in enumerate(raw):
        route = _parse_model_entry(entry, index)
        key = (route.provider, route.model)
        if key in seen:
            raise ValueError(f"duplicate model route {route} (entry #{index})")
        seen.add(key)
        routes.append(route)
    return routes


def reasoning_effort_by_model_from_any(raw: Any) -> dict[str, str] | None:
    """Validate a per-model reasoning-effort map; ``None`` stays ``None``.

    Accepts ``None`` (feature disabled) or a mapping of plain model id to
    provider-specific effort string. Keys and values are stored verbatim —
    exact model-id matching and provider vocabulary passthrough (no enum, no
    case/whitespace normalisation). The result is always a NEW dict, so the
    caller's mapping can never change routing mid-flight.

    Raises:
        ValueError: On a non-mapping value, a non-string/blank model id, or a
            non-string/blank effort level. Entries are checked in insertion
            order, so the first bad entry raises deterministically.
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(
            f"reasoning_effort_by_model must be a mapping of model id to "
            f"effort level, got {type(raw).__name__}"
        )
    result: dict[str, str] = {}
    for key, value in cast(dict[Any, Any], raw).items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError(
                f"reasoning_effort_by_model: model id {key!r} must be a "
                f"non-empty string"
            )
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"reasoning_effort_by_model: effort for model {key!r} must be "
                f"a non-empty string, got {value!r}"
            )
        result[key] = value
    return result
