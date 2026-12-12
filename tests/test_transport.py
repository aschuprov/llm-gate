"""Unit tests for llm_gate.transport — TransportConfig and transports_from_dicts.

Spec: tests/specs/unit/test_transport_spec.md
"""

import pytest

from llm_gate.transport import TransportConfig, transports_from_dicts


def test_transport_config_defaults() -> None:
    """Only required fields supplied -> library defaults for the optionals."""
    config = TransportConfig(name="t", type="http", url="http://p:8080")

    assert config.verify_ssl is True
    assert config.url_env is None
    assert config.ca_bundle is None


def test_get_url_literal_env_and_direct(monkeypatch: pytest.MonkeyPatch) -> None:
    """Literal url beats url_env; env value returned; unset/direct -> None."""
    both = TransportConfig(name="t", type="http", url="http://p:8080", url_env="T_URL")
    from_env = TransportConfig(name="t", type="socks5", url_env="T_URL")
    from_env_unset = TransportConfig(name="t", type="socks5", url_env="T_MISSING_URL")
    direct = TransportConfig(name="t", type="direct")

    monkeypatch.setenv("T_URL", "socks5://h:1080")
    monkeypatch.delenv("T_MISSING_URL", raising=False)

    assert both.get_url() == "http://p:8080"
    assert from_env.get_url() == "socks5://h:1080"
    assert from_env_unset.get_url() is None
    assert direct.get_url() is None

    # Set-but-EMPTY value resolves falsy — treated as unset downstream (B23).
    monkeypatch.setenv("T_URL", "")
    assert from_env.get_url() == ""


def test_transports_from_dicts_happy_path() -> None:
    """Valid entries round-trip in input order; both TLS branches covered."""
    raw = [
        {"name": "plain", "type": "direct", "verify_ssl": False},
        {"name": "gw", "type": "http", "url": "http://p:8080"},
        {"name": "tor", "type": "socks5", "url_env": "T_URL"},
        {"name": "corp", "type": "http", "url": "https://p:8443", "ca_bundle": "/ca.pem"},
    ]

    configs = transports_from_dicts(raw)

    assert len(configs) == 4
    for config, entry in zip(configs, raw, strict=True):
        assert config == TransportConfig(**entry)
    assert [c.name for c in configs] == ["plain", "gw", "tor", "corp"]


def test_transports_from_dicts_unknown_key_raises() -> None:
    """unknown key -> ValueError naming it and the sorted allowed set."""
    entry = {"name": "t", "type": "http", "url": "http://p:8080", "ur": "x"}

    with pytest.raises(ValueError) as excinfo:
        transports_from_dicts([entry])

    message = str(excinfo.value)
    assert "'ur'" in message
    for allowed in ("name", "type", "url", "url_env", "verify_ssl", "ca_bundle"):
        assert allowed in message


def test_transports_from_dicts_missing_required_key_raises() -> None:
    """missing key named; label is #<i> for name-less, entry name otherwise."""
    variants = (
        ({"type": "http", "url": "http://p:8080"}, "name", "#0"),
        ({"name": "corp", "url": "http://p:8080"}, "type", "corp"),
    )
    for entry, key, label in variants:
        with pytest.raises(ValueError) as excinfo:
            transports_from_dicts([entry])

        message = str(excinfo.value)
        assert key in message
        assert f"transport {label!r}:" in message


def test_transports_from_dicts_unknown_type_raises() -> None:
    """type outside the enum -> ValueError naming value + the 3 allowed."""
    entry = {"name": "t", "type": "tor"}

    with pytest.raises(ValueError) as excinfo:
        transports_from_dicts([entry])

    message = str(excinfo.value)
    assert "'tor'" in message
    for allowed in ("direct", "http", "socks5"):
        assert allowed in message


def test_transports_from_dicts_url_rules() -> None:
    """per-type URL shape rules, one distinguishing substring each."""
    cases = (
        ({"name": "t", "type": "direct", "url": "http://p:8080"}, "forbidden for type 'direct'"),
        ({"name": "t", "type": "direct", "url_env": "T_URL"}, "forbidden for type 'direct'"),
        ({"name": "t", "type": "http", "url": "http://p:8080", "url_env": "T_URL"}, "got both"),
        ({"name": "t", "type": "socks5"}, "got neither"),
        ({"name": "t", "type": "http", "url": "socks5://h:1080"}, "must start with"),
        ({"name": "t", "type": "socks5", "url": "http://h:8080"}, "must start with"),
    )
    for entry, fragment in cases:
        with pytest.raises(ValueError) as excinfo:
            transports_from_dicts([entry])

        assert fragment in str(excinfo.value)


def test_transports_from_dicts_tls_contradiction_raises() -> None:
    """falsy verify_ssl (False/0/null) + ca_bundle -> ValueError."""
    for falsy in (False, 0, None):
        entry = {"name": "t", "type": "direct", "verify_ssl": falsy, "ca_bundle": "/ca.pem"}
        with pytest.raises(ValueError) as excinfo:
            transports_from_dicts([entry])

        assert "ca_bundle" in str(excinfo.value)

    # Absent verify_ssl defaults True — only EXPLICIT falsy triggers.
    (config,) = transports_from_dicts([{"name": "t", "type": "direct", "ca_bundle": "/ca.pem"}])

    assert config.ca_bundle == "/ca.pem"
    assert config.verify_ssl is True


def test_loader_leaves_name_checks_to_gate() -> None:
    """Blank/duplicate names parse fine — name policing is gate-init (B19)."""
    configs = transports_from_dicts(
        [
            {"name": "", "type": "direct"},
            {"name": "dup", "type": "http", "url": "http://p:8080"},
            {"name": "dup", "type": "socks5", "url_env": "T_URL"},
        ]
    )

    assert [c.name for c in configs] == ["", "dup", "dup"]
