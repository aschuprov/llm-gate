"""YAML config loading for gate configuration (optional [yaml] extra)."""

# pyright: strict

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from llm_gate.config import (
    ModelRoute,
    ProviderConfig,
    models_from_list,
    providers_from_dicts,
    reasoning_effort_by_model_from_any,
)
from llm_gate.transport import TransportConfig, transports_from_dicts


@dataclass
class GateConfig:
    """Full gate configuration parsed from one YAML document."""

    providers: list[ProviderConfig]
    transports: list[TransportConfig] = field(default_factory=list[TransportConfig])
    # Ordered priority ladder; first route is tried first
    models: list[ModelRoute] = field(default_factory=list[ModelRoute])
    # Plain model id -> provider-specific effort; None means the feature is off
    reasoning_effort_by_model: dict[str, str] | None = None


def load_config(path: str | Path) -> GateConfig:
    """Load gate configuration (providers, transports, models, effort map).

    Reads the top-level ``llm`` mapping; all other top-level keys are ignored
    (forward compatible), as are keys inside ``llm:`` other than ``enabled`` /
    ``providers`` / ``transports`` / ``models`` / ``reasoning_effort_by_model``.
    Explicit ``llm.enabled: false`` disables the gate and returns an empty
    GateConfig before any section parsing. Provider entries are validated
    strictly by :func:`llm_gate.config.providers_from_dicts`, model routes by
    :func:`llm_gate.config.models_from_list`, transport entries by
    :func:`llm_gate.transport.transports_from_dicts`, and the optional
    reasoning-effort map by
    :func:`llm_gate.config.reasoning_effort_by_model_from_any`.

    Deliberately absent vs application-layer loaders: no default provider
    injection and no optional-key default fill — the dataclass defaults are the
    single source of defaults. An empty or comment-only document parses as
    ``GateConfig([], [], [])``.

    Requires pyyaml (``pip install llm-gate[yaml]``); the import is lazy so
    the core library works without the extra.

    Raises:
        FileNotFoundError: If ``path`` does not exist (propagated untouched).
        ImportError: If pyyaml is not installed.
        ValueError: On an unknown or missing provider/transport key, or an
            invalid ``reasoning_effort_by_model`` shape/entry (non-mapping,
            non-string or blank model id / effort level).
    """
    try:
        import yaml
    except ModuleNotFoundError as exc:
        raise ImportError(
            "pyyaml is not installed — install llm-gate[yaml] to use load_config()"
        ) from exc

    doc: Any = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    llm_cfg: Any = doc.get("llm", {})
    if llm_cfg.get("enabled", True) is False:
        return GateConfig(providers=[], transports=[], models=[])
    return GateConfig(
        providers=providers_from_dicts(llm_cfg.get("providers", [])),
        transports=transports_from_dicts(llm_cfg.get("transports", [])),
        models=models_from_list(llm_cfg.get("models", [])),
        reasoning_effort_by_model=reasoning_effort_by_model_from_any(
            llm_cfg.get("reasoning_effort_by_model")
        ),
    )
