"""Unit tests for llm_gate.yaml_loader — load_config / GateConfig.

Spec: tests/specs/unit/test_yaml_loader_spec.md
"""

from collections.abc import Sequence
from pathlib import Path

import pytest

from llm_gate import LLMGate, ModelRoute, load_config

# Production config.yaml `llm:` section SHAPE with sanitized values: a top-level
# sibling key, `enabled`, an ignored `circuit_breaker` sub-key, 2 connection-only
# providers (gateway routed via a transport; relay minimal), an ordered models
# priority list, and a transports section. Hosts are *.example.invalid; env-var
# names and model names are generic.
HAPPY_YAML = """\
scraping:
  feeds:
    - https://news.example.invalid/rss

llm:
  enabled: true
  circuit_breaker:
    enabled: true
    failure_threshold: 3
  providers:
    - name: gateway
      api_base_url: https://gateway.example.invalid/v1
      api_key_env: GATEWAY_API_KEY
      timeout: 60
      max_retries: 2
      initial_retry_delay: 5.0
      rate_limit_interval: 3.5
      transport: corp-gw
    - name: relay
      api_base_url: https://relay.example.invalid/v1
      api_key_env: RELAY_API_KEY
  models:
    - "gateway:primary-a"
    - "relay:relay-m"
    - "gateway:vendor:model-v2"
  transports:
    - name: corp-gw
      type: http
      url_env: CORP_PROXY_URL
    - name: socks-relay
      type: socks5
      url: socks5h://127.0.0.1:1080
"""

# Minimal valid provider entry: one line per required key.
REQUIRED_FIELDS = (
    "name: gateway",
    "api_base_url: https://gateway.example.invalid/v1",
    "api_key_env: GATEWAY_API_KEY",
)


def write_config(tmp_path: Path, content: str) -> Path:
    config = tmp_path / "config.yaml"
    config.write_text(content)
    return config


def entry_config(fields: Sequence[str], enabled: str | None = None) -> str:
    """Build a config whose llm.providers holds ONE entry from field lines."""
    header = "llm:\n"
    if enabled is not None:
        header += f"  enabled: {enabled}\n"
    lines = [f"    - {fields[0]}"] + [f"      {field}" for field in fields[1:]]
    return header + "  providers:\n" + "\n".join(lines) + "\n"


def test_load_config_happy_path_with_sibling_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production-shape llm: section parses; sibling keys ignored."""
    monkeypatch.setenv("CORP_PROXY_URL", "http://corp-proxy.example.invalid:8080")
    config = write_config(tmp_path, HAPPY_YAML)

    cfg = load_config(config)

    gateway, relay = cfg.providers
    assert gateway.name == "gateway"
    assert gateway.api_base_url == "https://gateway.example.invalid/v1"
    assert gateway.api_key_env == "GATEWAY_API_KEY"
    assert gateway.timeout == 60.0
    assert gateway.max_retries == 2
    assert gateway.initial_retry_delay == 5.0
    assert gateway.rate_limit_interval == 3.5
    assert gateway.transport == "corp-gw"
    assert relay.name == "relay"
    assert relay.api_base_url == "https://relay.example.invalid/v1"
    assert relay.api_key_env == "RELAY_API_KEY"
    assert relay.transport is None

    assert cfg.models == [
        ModelRoute(provider="gateway", model="primary-a"),
        ModelRoute(provider="relay", model="relay-m"),
        ModelRoute(provider="gateway", model="vendor:model-v2"),
    ]

    corp_gw, socks_relay = cfg.transports
    assert corp_gw.name == "corp-gw"
    assert corp_gw.type == "http"
    assert corp_gw.url_env == "CORP_PROXY_URL"
    assert corp_gw.url is None
    assert socks_relay.name == "socks-relay"
    assert socks_relay.type == "socks5"
    assert socks_relay.url == "socks5h://127.0.0.1:1080"
    assert socks_relay.url_env is None


def test_load_config_disabled_returns_empty_gate_config(tmp_path: Path) -> None:
    """enabled: false kills the gate before ANY section parsing."""
    config = write_config(
        tmp_path,
        "llm:\n"
        "  enabled: false\n"
        "  providers:\n"
        "    - name: gateway\n"
        "      bogus_key: 1\n"
        "  models:\n"
        "    - bogus\n"
        "  transports:\n"
        "    - name: t1\n"
        "      type: http\n"
        "      url: http://proxy.example.invalid:8080\n"
        "      bogus_key: 2\n",
    )

    cfg = load_config(config)

    assert cfg.providers == []
    assert cfg.transports == []
    assert cfg.models == []

    # Falsy-but-not-false values do NOT disable (strict `is False` semantics):
    # 0 (int) and null (None) leave the gate enabled and providers parsed.
    for enabled_value in ("0", "null"):
        config = write_config(tmp_path, entry_config(list(REQUIRED_FIELDS), enabled=enabled_value))

        (provider,) = load_config(config).providers

        assert provider.name == "gateway"


def test_load_config_missing_llm_section_returns_empty(tmp_path: Path) -> None:
    """No llm: key -> empty config; missing file -> FileNotFoundError."""
    config = write_config(tmp_path, "scraping:\n  feeds: []\n")

    cfg = load_config(config)

    assert cfg.providers == []
    assert cfg.transports == []
    assert cfg.models == []

    # Empty or comment-only document: safe_load returns None -> empty config.
    for content in ("", "# comment only\n"):
        empty = write_config(tmp_path, content)
        cfg = load_config(empty)

        assert cfg.providers == []
        assert cfg.transports == []
        assert cfg.models == []

    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "nope.yaml")


def test_load_config_parses_models_section(tmp_path: Path) -> None:
    """llm.models preserves order and splits only the first colon."""
    config = write_config(
        tmp_path,
        entry_config(list(REQUIRED_FIELDS))
        + "  models:\n"
        + '    - "gateway:first"\n'
        + '    - "gateway:vendor:second"\n',
    )

    cfg = load_config(config)

    assert cfg.models == [
        ModelRoute(provider="gateway", model="first"),
        ModelRoute(provider="gateway", model="vendor:second"),
    ]


def test_load_config_parses_reasoning_effort_map(tmp_path: Path) -> None:
    """llm.reasoning_effort_by_model parses; invalid shapes fail at load."""
    body = (
        entry_config(list(REQUIRED_FIELDS))
        + "  models:\n"
        + '    - "gateway:m1"\n'
        + '    - "gateway:m2"\n'
        + "  reasoning_effort_by_model:\n"
        + "    m1: low\n"
        + "    m2: high\n"
    )
    config = write_config(tmp_path, body)

    cfg = load_config(config)

    expected = {"m1": "low", "m2": "high"}
    assert cfg.reasoning_effort_by_model == expected
    # The loader parses the map; the gate only stores what the caller forwards.
    gate = LLMGate(
        cfg.providers,
        cfg.transports,
        models=cfg.models,
        reasoning_effort_by_model=cfg.reasoning_effort_by_model,
    )
    assert gate.reasoning_effort_by_model == expected

    # Bad YAML fails at load, not only at gate init: a non-mapping and a
    # mapping with a blank entry both name the parameter in the message.
    invalid_sections = (
        "  reasoning_effort_by_model: [low]\n",
        '  reasoning_effort_by_model:\n    m1: ""\n',
    )
    for invalid_section in invalid_sections:
        invalid = write_config(tmp_path, entry_config(list(REQUIRED_FIELDS)) + invalid_section)

        with pytest.raises(ValueError) as excinfo:
            load_config(invalid)

        assert "reasoning_effort_by_model" in str(excinfo.value)


def test_load_config_flags_unquoted_model_mapping(tmp_path: Path) -> None:
    """An unquoted '- gateway: gpt' becomes a mapping; the loader must explain."""
    config = write_config(
        tmp_path,
        entry_config(list(REQUIRED_FIELDS))
        + "  models:\n"
        + "    - gateway: gpt\n",
    )

    with pytest.raises(ValueError) as excinfo:
        load_config(config)

    message = str(excinfo.value)
    assert "quote" in message
    assert "provider:model" in message


def test_load_config_unknown_provider_key_raises(tmp_path: Path) -> None:
    """Strictness applies inside provider dicts: unknown key -> ValueError."""
    config = write_config(tmp_path, entry_config(list(REQUIRED_FIELDS) + ["timout: 300"]))

    with pytest.raises(ValueError) as excinfo:
        load_config(config)

    assert "timout" in str(excinfo.value)


def test_load_config_missing_required_key_raises(tmp_path: Path) -> None:
    keys = ("name", "api_base_url", "api_key_env")

    for index, key in enumerate(keys):
        fields = list(REQUIRED_FIELDS[:index]) + list(REQUIRED_FIELDS[index + 1 :])
        config = write_config(tmp_path, entry_config(fields))

        with pytest.raises(ValueError) as excinfo:
            load_config(config)

        assert key in str(excinfo.value)


def test_load_config_optional_defaults(tmp_path: Path) -> None:
    """Loader applies NO default fill; missing models/transports -> []."""
    config = write_config(tmp_path, entry_config(list(REQUIRED_FIELDS)))

    cfg = load_config(config)

    assert cfg.transports == []
    assert cfg.models == []
    assert cfg.reasoning_effort_by_model is None
    (provider,) = cfg.providers
    assert provider.timeout == 60.0
    assert provider.max_retries == 2
    assert provider.initial_retry_delay == 5.0
    assert provider.rate_limit_interval == 0.0
    assert provider.max_concurrent is None
    assert provider.transport is None
    assert provider.provider_cooldown_s == 300.0
    assert provider.extra_headers == {}

    # An explicit empty transports: section is the same as no section at all.
    explicit_empty = write_config(
        tmp_path, entry_config(list(REQUIRED_FIELDS)) + "  transports: []\n"
    )

    assert load_config(explicit_empty).transports == []


def test_load_config_unknown_transport_key_raises(tmp_path: Path) -> None:
    """Strictness applies inside transport dicts too: unknown key -> ValueError."""
    config = write_config(
        tmp_path,
        "llm:\n"
        "  providers:\n"
        "    - name: gateway\n"
        "      api_base_url: https://gateway.example.invalid/v1\n"
        "      api_key_env: GATEWAY_API_KEY\n"
        "  transports:\n"
        "    - name: corp-gw\n"
        "      type: http\n"
        "      url: http://proxy.example.invalid:8080\n"
        "      prot: 1\n",
    )

    with pytest.raises(ValueError) as excinfo:
        load_config(config)

    assert "prot" in str(excinfo.value)


def test_load_config_unknown_transport_reference_surfaces_at_gate_init(tmp_path: Path) -> None:
    """A dangling transport ref passes load_config and fails at gate init."""
    config = write_config(
        tmp_path,
        "llm:\n"
        "  providers:\n"
        "    - name: gateway\n"
        "      api_base_url: https://gateway.example.invalid/v1\n"
        "      api_key_env: GATEWAY_API_KEY\n"
        "      transport: nope\n"
        "  models:\n"
        '    - "gateway:m1"\n',
    )

    cfg = load_config(config)

    assert cfg.providers[0].transport == "nope"
    assert cfg.transports == []
    assert cfg.models == [ModelRoute(provider="gateway", model="m1")]

    with pytest.raises(ValueError) as excinfo:
        LLMGate(cfg.providers, cfg.transports, models=cfg.models)

    assert "gateway" in str(excinfo.value)
    assert "nope" in str(excinfo.value)


def test_example_config_template_matches_current_schema() -> None:
    """The shipped template parses, routes resolve, and new-feature docs exist."""
    template = Path(__file__).resolve().parents[1] / "config.example.yaml"

    cfg = load_config(template)

    # The documented block stays COMMENTED OUT: the shipped template must
    # remain behavior-neutral (an active map could change request bodies).
    assert cfg.reasoning_effort_by_model is None
    assert [p.name for p in cfg.providers] == ["primary", "backup"]
    assert cfg.models == [
        ModelRoute(provider="primary", model="gpt-4o-mini"),
        ModelRoute(provider="backup", model="llama-3.1-8b-instruct"),
        ModelRoute(provider="primary", model="gpt-4o"),
    ]
    gate = LLMGate(cfg.providers, cfg.transports, models=cfg.models)
    assert gate.models == cfg.models  # every route references a real provider

    text = template.read_text(encoding="utf-8")
    for hint in (
        "LIST ORDER IS PRIORITY",
        "QUOTE every entry",
        "provider_cooldown_s",
        "reasoning_effort_by_model",
    ):
        assert hint in text, f"config.example.yaml must document {hint!r}"
