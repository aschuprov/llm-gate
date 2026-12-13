"""Tests for HTTP module selection (httpx/httpx2) and truststore TLS resolution.

Spec: tests/specs/unit/test_http_module_spec.md
"""

import logging
import ssl
import sys
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

import llm_gate.gate
from llm_gate.config import ProviderConfig
from llm_gate.gate import LLMGate
from llm_gate.gate import _load_truststore as _real_load_truststore
from llm_gate.transport import TransportConfig

MESSAGES = [{"role": "user", "content": "Hello"}]


async def test_default_http_module_is_httpx_with_standard_kwargs(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
    fake_client: Callable[..., SimpleNamespace],
) -> None:
    """Default gate asks the resolver for 'httpx'; kwargs are the 0.2.0 set."""
    # precondition: the suite must never have imported the httpx2 extra
    monkeypatch.delitem(sys.modules, "httpx2", raising=False)
    resolve = Mock()
    provider = make_provider("p1")
    with (
        patch("llm_gate.gate._resolve_http_module", resolve),
        patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
    ):
        mock_openai.return_value = fake_client("OK")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
    assert result.ok is True
    resolve.assert_called_once_with("httpx")
    http_mod = resolve.return_value
    http_mod.AsyncClient.assert_called_once_with(timeout=60.0, trust_env=False, verify=True)
    assert "proxy" not in http_mod.AsyncClient.call_args.kwargs
    assert mock_openai.call_args.kwargs["http_client"] is http_mod.AsyncClient.return_value
    assert "httpx2" not in sys.modules


def test_unknown_http_module_raises_value_error_listing_choices(
    make_provider: Callable[..., ProviderConfig],
) -> None:
    """A name outside the supported set fails fast, listing both choices."""
    provider = make_provider("p1")
    bad_module: Any = "requests"  # deliberate bad value: runtime validation pin
    with pytest.raises(ValueError, match="http_module") as excinfo:
        LLMGate(providers=[provider], http_module=bad_module)
    message = str(excinfo.value)
    assert "'httpx'" in message
    assert "'httpx2'" in message
    assert "'requests'" in message


def test_httpx2_absent_raises_value_error_naming_extra(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
) -> None:
    """find_spec miss names the extra to install: llm-gate[httpx2]."""
    monkeypatch.setattr(llm_gate.gate, "_find_spec", Mock(return_value=None))
    provider = make_provider("p1")
    with pytest.raises(ValueError, match="not installed") as excinfo:
        LLMGate(providers=[provider], http_module="httpx2")
    message = str(excinfo.value)
    assert "httpx2" in message
    assert "llm-gate[httpx2]" in message


async def test_httpx2_module_builds_client_with_same_kwargs_and_logs_module_name(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
    make_transport: Callable[..., TransportConfig],
    fake_client: Callable[..., SimpleNamespace],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """httpx2 builds with identical kwargs; the init log names the module."""
    monkeypatch.setattr(llm_gate.gate, "_find_spec", Mock(return_value=object()))
    fake_mod = Mock()
    monkeypatch.setattr(
        llm_gate.gate, "_resolve_http_module", Mock(return_value=fake_mod)
    )
    corp = make_transport("corp", type="http", url="http://proxy.test:8080")
    provider = make_provider("h2p", transport="corp")
    with patch("llm_gate.gate.AsyncOpenAI") as mock_openai:
        mock_openai.return_value = fake_client("OK")
        gate = LLMGate(
            providers=[provider],
            transports=[corp],
            models=["h2p:m1"],
            http_module="httpx2",
        )
        with caplog.at_level(logging.INFO, logger="llm_gate.gate"):
            result = await gate.complete(messages=MESSAGES, temperature=0.3)
    assert result.ok is True
    fake_mod.AsyncClient.assert_called_once_with(
        proxy="http://proxy.test:8080", trust_env=False, verify=True, timeout=60.0
    )
    assert mock_openai.call_args.kwargs["http_client"] is fake_mod.AsyncClient.return_value
    assert any(
        "httpx2.AsyncClient" in record.getMessage()
        for record in caplog.records
        if record.name == "llm_gate.gate" and record.levelno == logging.INFO
    )


async def test_httpx2_path_never_applies_truststore(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
    make_transport: Callable[..., TransportConfig],
    fake_client: Callable[..., SimpleNamespace],
) -> None:
    """On httpx2 verify is True / ca_bundle — truststore is httpx-path only."""
    sentinel_ctx = object()
    fake_ts = Mock()
    fake_ts.SSLContext.return_value = sentinel_ctx
    monkeypatch.setattr(llm_gate.gate, "_load_truststore", lambda: fake_ts)
    monkeypatch.setattr(llm_gate.gate, "_find_spec", Mock(return_value=object()))

    cases: list[tuple[str, TransportConfig | None, object]] = [
        ("default", None, True),
        (
            "ca_bundle",
            make_transport("ca", type="direct", ca_bundle="/ca/example.pem"),
            "/ca/example.pem",
        ),
    ]
    for label, transport, expected in cases:
        fake_mod = Mock()
        monkeypatch.setattr(
            llm_gate.gate, "_resolve_http_module", Mock(return_value=fake_mod)
        )
        provider = make_provider(
            f"h2_{label}", transport=transport.name if transport is not None else None
        )
        with patch("llm_gate.gate.AsyncOpenAI") as mock_openai:
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(
                providers=[provider],
                transports=[transport] if transport is not None else None,
                models=[f"{provider.name}:m1"],
                http_module="httpx2",
            )
            result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        verify = fake_mod.AsyncClient.call_args.kwargs["verify"]
        assert verify == expected, f"{label}: expected verify={expected!r}, got {verify!r}"
        assert verify is not sentinel_ctx
    fake_ts.SSLContext.assert_not_called()


async def test_truststore_precedence_on_httpx_path(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
    make_transport: Callable[..., TransportConfig],
    fake_client: Callable[..., SimpleNamespace],
) -> None:
    """ca_bundle > verify_ssl=False > truststore > True; direct providers too."""
    sentinel_ctx = object()
    fake_ts = Mock()
    fake_ts.SSLContext.return_value = sentinel_ctx
    plain = make_transport("plain", type="direct")
    flag_off = make_transport("flag_off", type="direct", verify_ssl=False)
    # loader-forbidden combination, ctor-legal when hand-built: bundle wins
    ca_and_flag = make_transport(
        "ca_and_flag",
        type="http",
        url="http://proxy.test:8080",
        ca_bundle="/ca/example.pem",
        verify_ssl=False,
    )
    cases: list[tuple[str, TransportConfig | None, object, object]] = [
        ("direct", None, fake_ts, sentinel_ctx),  # transport=None still truststore
        ("flag_off", flag_off, fake_ts, False),
        ("ca_beats_flag", ca_and_flag, fake_ts, "/ca/example.pem"),
        ("no_truststore", plain, None, True),
    ]
    for label, transport, loader_result, expected in cases:
        monkeypatch.setattr(llm_gate.gate, "_load_truststore", lambda r=loader_result: r)
        provider = make_provider(
            f"ts_{label}", transport=transport.name if transport is not None else None
        )
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(
                providers=[provider],
                transports=[transport] if transport is not None else None,
                models=[f"{provider.name}:m1"],
            )
            result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        verify = mock_http.call_args.kwargs["verify"]
        assert verify == expected, f"{label}: expected verify={expected!r}, got {verify!r}"
        if label == "direct":
            assert verify is sentinel_ctx  # identity: the truststore context itself


async def test_real_truststore_loader_yields_ssl_context_on_httpx_path(
    monkeypatch: pytest.MonkeyPatch,
    make_provider: Callable[..., ProviderConfig],
    fake_client: Callable[..., SimpleNamespace],
) -> None:
    """Production wiring: the real loader hands a truststore SSLContext in.

    The autouse `_no_truststore` fixture pins the loader off for every other
    test; re-patch the original (bound at module import, before the fixture
    swaps the module attribute) so the real code path executes once.
    """
    pytest.importorskip("truststore")
    monkeypatch.setattr(llm_gate.gate, "_load_truststore", _real_load_truststore)
    provider = make_provider("ts_real")
    with (
        patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
        patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
    ):
        mock_openai.return_value = fake_client("OK")
        gate = LLMGate(providers=[provider], models=["ts_real:m1"])
        result = await gate.complete(messages=MESSAGES, temperature=0.3)

    assert result.ok is True
    verify = mock_http.call_args.kwargs["verify"]
    assert isinstance(verify, ssl.SSLContext)


async def test_client_init_log_names_module_never_url(
    make_provider: Callable[..., ProviderConfig],
    make_transport: Callable[..., TransportConfig],
    fake_client: Callable[..., SimpleNamespace],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The client-init INFO line names the module; no URL/credential leaks."""
    cred_url = "http://secret-user:secret-token@proxy.example.invalid:8080"
    corp_gw = make_transport("corp-gw", type="http", url=cred_url)
    provider = make_provider("p1", transport="corp-gw")
    with (
        patch("llm_gate.gate.httpx.AsyncClient"),
        patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
    ):
        mock_openai.return_value = fake_client("OK")
        gate = LLMGate(providers=[provider], transports=[corp_gw], models=["p1:m1"])
        with caplog.at_level(logging.DEBUG, logger="llm_gate.gate"):
            result = await gate.complete(messages=MESSAGES, temperature=0.3)
    assert result.ok is True
    assert any(
        "httpx.AsyncClient" in record.getMessage()
        for record in caplog.records
        if record.name == "llm_gate.gate" and record.levelno == logging.INFO
    )
    # the credential-shaped transport URL appears in NO captured record
    assert cred_url not in caplog.text
    assert "proxy.example.invalid" not in caplog.text
    assert "secret-user" not in caplog.text
    assert "secret-token" not in caplog.text
