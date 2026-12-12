"""Provider configuration and strict dict parsing."""

# pyright: strict

import os
from dataclasses import dataclass, field, fields
from typing import Any


@dataclass
class ProviderConfig:
    """Configuration for a single OpenAI-compatible LLM provider.

    Intentionally not frozen: embedders may mutate `fallback_models` at runtime.
    """

    name: str
    api_base_url: str
    model: str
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
    # False → announced 429 retry windows use the normal retry ladder, no skip state
    honour_announced_quota: bool = True
    # Same-class models to switch to when the primary is unavailable or its
    # daily quota is exhausted
    fallback_models: list[str] = field(default_factory=list[str])
    extra_headers: dict[str, str] = field(default_factory=dict[str, str])

    def get_api_key(self) -> str | None:
        """Get API key from the environment variable named by api_key_env."""
        return os.environ.get(self.api_key_env)


_ALLOWED_KEYS = frozenset(f.name for f in fields(ProviderConfig))
_REQUIRED_KEYS = ("name", "api_base_url", "model", "api_key_env")


def providers_from_dicts(raw: list[dict[str, Any]]) -> list[ProviderConfig]:
    """Build ProviderConfig instances from raw dicts with strict validation.

    Raises:
        ValueError: On an unknown key (message names the key and the allowed key set)
            or on a missing required key (message names the provider and the key).
    """
    configs: list[ProviderConfig] = []
    for index, entry in enumerate(raw):
        label = entry.get("name", f"#{index}")
        unknown = set(entry) - _ALLOWED_KEYS
        if unknown:
            raise ValueError(
                f"provider {label!r}: unknown key(s) {sorted(unknown)}; "
                f"allowed keys: {sorted(_ALLOWED_KEYS)}"
            )
        for key in _REQUIRED_KEYS:
            if key not in entry:
                raise ValueError(f"provider {label!r}: missing required key {key!r}")
        configs.append(ProviderConfig(**entry))
    return configs
