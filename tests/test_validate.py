"""Unit tests for llm_gate.gate.LLMGate.validate — no-network config preflight.

Spec: tests/specs/unit/test_validate_spec.md
"""

from collections.abc import Callable

import pytest

from llm_gate.config import ProviderConfig
from llm_gate.gate import LLMGate
from llm_gate.transport import TransportConfig


def test_validate_returns_empty_when_everything_resolvable(
    make_provider: Callable[..., ProviderConfig],
    make_transport: Callable[..., TransportConfig],
) -> None:
    """Direct, env-URL http, literal-URL socks5, orphan direct -> no problems."""
    corp = make_transport("corp", type="http", url_env="CORP_PROXY_URL")
    socks = make_transport("socks", type="socks5", url="socks5://proxy.test:1080")
    orphan = make_transport("orphan", type="direct")
    providers = [
        make_provider("pa"),
        make_provider("pb", transport="corp"),
        make_provider("pc", transport="socks"),
    ]
    gate = LLMGate(providers=providers, transports=[corp, socks, orphan])

    assert gate.validate() == []


def test_validate_api_key_env_missing_or_empty_names_provider_and_env(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
) -> None:
    """Unset and empty key env each yield ONE problem naming provider + env NAME."""
    provider = make_provider("p1")  # sets P1_API_KEY
    gate = LLMGate(providers=[provider])

    for mode in ("unset", "empty"):
        if mode == "unset":
            monkeypatch.delenv("P1_API_KEY", raising=False)
        else:
            monkeypatch.setenv("P1_API_KEY", "")
        problems = gate.validate()
        assert len(problems) == 1
        assert "p1" in problems[0]
        assert "P1_API_KEY" in problems[0]

    monkeypatch.setenv("P1_API_KEY", "a-real-key")
    assert gate.validate() == []


def test_validate_transport_url_env_missing_or_empty_names_transport_and_env(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
    make_transport: Callable[..., TransportConfig],
) -> None:
    """http/socks5 with unset or EMPTY url_env -> one problem; literal URL is quiet."""
    for t_type in ("http", "socks5"):
        for mode in ("unset", "empty"):
            proxy = make_transport("corp", type=t_type, url_env="CORP_PROXY_URL")
            literal = make_transport("lit", type=t_type, url="http://proxy.test:8080")
            if mode == "unset":
                monkeypatch.delenv("CORP_PROXY_URL", raising=False)
            else:
                monkeypatch.setenv("CORP_PROXY_URL", "")
            gate = LLMGate(
                providers=[make_provider("p1", transport="corp")],
                transports=[proxy, literal],
            )

            problems = gate.validate()

            assert len(problems) == 1
            assert "corp" in problems[0]
            assert "CORP_PROXY_URL" in problems[0]

    # referenced http transport with NEITHER url NOR url_env: pass 1 reports
    # "no usable URL" (there is no url_env to name), pass 2 reports "got neither"
    bare = make_transport("corp", type="http")
    gate = LLMGate(
        providers=[make_provider("p1", transport="corp")],
        transports=[bare],
    )

    problems = gate.validate()

    assert len(problems) == 2
    assert "corp" in problems[0]
    assert "no usable URL" in problems[0]
    assert "corp" in problems[1]
    assert "got neither" in problems[1]


def test_validate_direct_transport_with_url_fields_flagged(
    make_transport: Callable[..., TransportConfig],
) -> None:
    """Hand-built direct carrying url or url_env is flagged (ctor lets it pass)."""
    for field, value in (("url", "http://proxy.test:8080"), ("url_env", "DIRECT_URL")):
        bad = make_transport("bad", type="direct", **{field: value})
        gate = LLMGate(providers=[], transports=[bad])

        problems = gate.validate()

        assert len(problems) == 1
        assert "bad" in problems[0]


def test_validate_unknown_transport_type_flagged(
    make_transport: Callable[..., TransportConfig],
) -> None:
    """Unknown type -> exactly one problem naming transport and type."""
    gate = LLMGate(providers=[], transports=[make_transport("mystery", type="tor")])

    assert gate.validate() == ["transport 'mystery': unknown type 'tor'"]


def test_validate_http_transport_needs_exactly_one_url_source(
    make_transport: Callable[..., TransportConfig],
) -> None:
    """Both url sources or neither -> one problem each, in transport order."""
    for t_type in ("http", "socks5"):
        both = make_transport("both_t", type=t_type, url="http://p.test:8080", url_env="BOTH_URL")
        neither = make_transport("neither_t", type=t_type)
        gate = LLMGate(providers=[], transports=[both, neither])

        problems = gate.validate()

        assert len(problems) == 2
        assert "both_t" in problems[0]
        assert "got both" in problems[0]
        assert "neither_t" in problems[1]
        assert "got neither" in problems[1]


def test_validate_reports_in_config_order(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
    make_transport: Callable[..., TransportConfig],
) -> None:
    """Exact list equality: provider-pass problems first, then transport-pass."""
    broken = make_transport("corp", type="http", url_env="CORP_PROXY_URL")
    monkeypatch.delenv("CORP_PROXY_URL", raising=False)
    weird = make_transport("weird", type="tor")
    pa = make_provider("pa")
    monkeypatch.delenv("PA_API_KEY", raising=False)
    gate = LLMGate(
        providers=[pa, make_provider("pb", transport="corp"), make_provider("pc")],
        transports=[broken, weird],
    )

    assert gate.validate() == [
        "provider 'pa': environment variable 'PA_API_KEY' is not set",
        "transport 'corp': environment variable 'CORP_PROXY_URL' is not set",
        "transport 'weird': unknown type 'tor'",
    ]


def test_validate_dedups_shared_transport_problems(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
    make_transport: Callable[..., TransportConfig],
) -> None:
    """Two providers share one broken transport -> that problem reported once."""
    corp = make_transport("corp", type="http", url_env="CORP_PROXY_URL")
    monkeypatch.delenv("CORP_PROXY_URL", raising=False)
    gate = LLMGate(
        providers=[
            make_provider("pa", transport="corp"),
            make_provider("pb", transport="corp"),
        ],
        transports=[corp],
    )

    problems = gate.validate()

    assert len(problems) == 1
    assert "corp" in problems[0]
    assert "CORP_PROXY_URL" in problems[0]
