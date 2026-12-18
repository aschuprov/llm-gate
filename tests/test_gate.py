"""Tests for llm_gate.gate.LLMGate: routing, retries, classification, ping, limits."""

import asyncio
import logging
import time
from datetime import timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest

from llm_gate.gate import LLMGate, ProviderInitError
from llm_gate.rate_limiter import AsyncRateLimiter
from llm_gate.transport import TransportConfig
from llm_gate.types import CallResult

MESSAGES = [{"role": "user", "content": "Hello"}]


class TestConstructorValidation:
    def test_duplicate_provider_names_raise_value_error(self, make_provider):
        with pytest.raises(ValueError, match="[Dd]uplicate"):
            LLMGate(providers=[make_provider("p1"), make_provider("p1")])

    def test_blank_provider_name_raises_value_error(self, make_provider):
        for name in ("", "   "):
            provider = make_provider(name)
            with pytest.raises(ValueError, match="name"):
                LLMGate(providers=[provider], models=["p1:m1"])

    def test_negative_rate_limit_interval_raises_value_error(self, make_provider):
        provider = make_provider("p1", rate_limit_interval=-0.1)
        with pytest.raises(ValueError, match="rate_limit_interval"):
            LLMGate(providers=[provider], models=["p1:m1"])

    def test_max_concurrent_below_one_raises_value_error(self, make_provider):
        provider = make_provider("p1", max_concurrent=0)
        with pytest.raises(ValueError, match="max_concurrent"):
            LLMGate(providers=[provider], models=["p1:m1"])

    def test_negative_cooldown_fields_raise_value_error(self, make_provider):
        for f_name in (
            "terminal_cooldown_s",
            "unavailable_cooldown_s",
            "unannounced_rate_limit_cooldown_s",
            "provider_cooldown_s",
        ):
            provider = make_provider("p1", **{f_name: -1})
            with pytest.raises(ValueError, match=f_name) as excinfo:
                LLMGate(providers=[provider], models=["p1:m1"])
            message = str(excinfo.value)
            assert "p1" in message
            assert "-1" in message

    def test_blank_transport_name_raises_value_error(self, make_provider, make_transport):
        provider = make_provider("p1")
        for name in ("", "   "):
            transport = make_transport(name, type="direct")
            with pytest.raises(ValueError, match="Transport name must be non-empty") as excinfo:
                LLMGate(providers=[provider], transports=[transport])
            assert repr(name) in str(excinfo.value)

    def test_duplicate_transport_names_raise_value_error(self, make_provider, make_transport):
        provider = make_provider("p1")
        transports = [
            make_transport("corp", type="http", url="http://a.test:8080"),
            make_transport("corp", type="direct"),
        ]
        with pytest.raises(ValueError, match="Duplicate transport names") as excinfo:
            LLMGate(providers=[provider], transports=transports)
        assert "'corp'" in str(excinfo.value)

    def test_unknown_transport_reference_raises_value_error(self, make_provider):
        for ref in ("corp", ""):  # blank "" must FAIL here, never coerce to direct
            provider = make_provider("p1", transport=ref)
            with pytest.raises(ValueError, match="unknown transport") as excinfo:
                LLMGate(providers=[provider], models=["p1:m1"])
            message = str(excinfo.value)
            assert "p1" in message
            assert repr(ref) in message
            assert "available" in message

    def test_unreferenced_and_shared_transports_valid(self, make_provider, make_transport):
        gate_none = LLMGate(providers=[make_provider("p1")])  # transports=None ≡ []
        assert gate_none._transports == {}

        orphan = make_transport("unused", type="direct")
        gate_orphan = LLMGate(providers=[make_provider("p2")], transports=[orphan])
        assert gate_orphan._transports == {"unused": orphan}

        shared = make_transport("corp", type="http", url="http://proxy.test:8080")
        gate_shared = LLMGate(
            providers=[
                make_provider("pa", transport="corp"),
                make_provider("pb", transport="corp"),
            ],
            transports=[shared],
        )
        assert gate_shared._transports == {"corp": shared}

    def test_provider_name_with_colon_raises_value_error(self, make_provider):
        with pytest.raises(ValueError, match="must not contain ':'"):
            LLMGate(providers=[make_provider("p1:x")])

    def test_unknown_model_route_provider_raises_value_error(self, make_provider):
        with pytest.raises(ValueError, match="unknown provider"):
            LLMGate(providers=[make_provider("p1")], models=["p2:m1"])

    def test_invalid_reasoning_effort_map_raises_value_error(self, make_provider):
        provider = make_provider("p1")
        bad_maps: list[Any] = [["low"], {"m1": 1}, {"m1": ""}]

        for bad_map in bad_maps:
            with pytest.raises(ValueError, match="reasoning_effort_by_model"):
                LLMGate(
                    providers=[provider],
                    models=["p1:m1"],
                    reasoning_effort_by_model=bad_map,
                )

    def test_reasoning_effort_map_defaults_to_empty_storage(
        self, make_provider, caplog
    ):
        provider = make_provider("p1")
        with caplog.at_level(logging.WARNING, logger="llm_gate.gate"):
            omitted = LLMGate(providers=[provider], models=["p1:m1"])
            explicit_none = LLMGate(
                providers=[provider], models=["p1:m1"], reasoning_effort_by_model=None
            )

        assert not [
            record
            for record in caplog.records
            if "match no configured model" in record.getMessage()
        ]
        assert omitted.reasoning_effort_by_model == {}
        assert explicit_none.reasoning_effort_by_model == {}
        assert (
            omitted.reasoning_effort_by_model
            is not explicit_none.reasoning_effort_by_model
        )

        source = {"m1": "low"}
        gate = LLMGate(
            providers=[provider], models=["p1:m1"], reasoning_effort_by_model=source
        )
        source["m2"] = "high"
        assert gate.reasoning_effort_by_model == {"m1": "low"}

    def test_unused_reasoning_effort_map_keys_warn(self, make_provider, caplog):
        provider = make_provider("p1")
        with caplog.at_level(logging.WARNING, logger="llm_gate.gate"):
            gate = LLMGate(
                providers=[provider],
                models=["p1:m1"],
                reasoning_effort_by_model={"m1": "low", "typo-model": "high"},
            )

        assert gate.reasoning_effort_by_model == {"m1": "low", "typo-model": "high"}
        warnings = [
            record
            for record in caplog.records
            if "match no configured model" in record.getMessage()
        ]
        assert len(warnings) == 1
        assert warnings[0].levelno == logging.WARNING
        assert "['typo-model']" in warnings[0].getMessage()


class TestMultiProvider:
    async def test_fallback_to_second_provider_on_failure(
        self, two_providers, openai_error
    ):
        two_providers.gate._clients["p1"].chat.completions.create.side_effect = (
            openai_error(401, "Invalid key")
        )
        result = await two_providers.gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert result.content == "OK-2"
        assert result.provider == "p2"

    async def test_first_provider_succeeds_no_fallback(self, two_providers):
        result = await two_providers.gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert result.content == "OK-1"
        assert result.provider == "p1"
        assert two_providers.gate._clients["p2"].chat.completions.create.await_count == 0

    async def test_all_providers_fail_returns_error(self, two_providers, openai_error):
        error = openai_error(401, "Invalid key")
        two_providers.gate._clients["p1"].chat.completions.create.side_effect = error
        two_providers.gate._clients["p2"].chat.completions.create.side_effect = error
        result = await two_providers.gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is False
        assert result.error is not None
        assert result.error.error_type == "AuthenticationError"
        assert result.error.provider in {"p1", "p2"}

    async def test_model_override_uses_custom_model(self, make_provider, fake_client):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:custom-model"])
        gate._clients["p1"] = fake_client("OK")
        await gate.complete(messages=MESSAGES, temperature=0.3, model="custom-model")
        kwargs = gate._clients["p1"].chat.completions.create.call_args.kwargs
        assert kwargs["model"] == "custom-model"


class TestRateLimiting:
    # elapsed measured with time.monotonic(): the realtime clock can step
    # backward under host clock sync
    async def test_complete_applies_rate_limiting(self, make_provider, fake_client):
        provider = make_provider("p1", rate_limit_interval=0.2)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        gate._clients["p1"] = fake_client("OK")
        start = time.monotonic()
        await gate.complete(messages=MESSAGES, temperature=0.3)
        await gate.complete(messages=MESSAGES, temperature=0.3)
        elapsed = time.monotonic() - start
        assert elapsed >= 0.15, f"Rate limiting not working: {elapsed:.2f}s < 0.15s"

    async def test_rate_limiting_with_multiple_calls(self, make_provider, fake_client):
        provider = make_provider("p1", rate_limit_interval=0.1)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        gate._clients["p1"] = fake_client("OK")
        start = time.monotonic()
        for _ in range(3):
            await gate.complete(messages=MESSAGES, temperature=0.3)
        elapsed = time.monotonic() - start
        assert elapsed >= 0.15, f"3 calls underpaced: {elapsed:.2f}s < 0.15s"

    async def test_is_ready_reflects_rate_limiter_state(self, make_provider, fake_client):
        provider = make_provider("p1", rate_limit_interval=0.3)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        assert gate.is_ready is True
        gate._clients["p1"] = fake_client("OK")
        await gate.complete(messages=MESSAGES, temperature=0.3)
        assert gate.is_ready is False
        # rewind the limiter's last-call stamp instead of sleeping (same trick
        # as the circuit-breaker monotonic rewind) - immune to realtime jumps
        limiter = gate._limiters["p1"]
        assert isinstance(limiter, AsyncRateLimiter)
        limiter.last_call = time.time() - (0.3 + 0.05)
        assert gate.is_ready is True

    async def test_time_since_last_call_tracks_elapsed(self, make_provider, fake_client):
        provider = make_provider("p1", rate_limit_interval=0.2)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        gate._clients["p1"] = fake_client("OK")
        limiter = gate._limiters["p1"]
        assert isinstance(limiter, AsyncRateLimiter)
        assert limiter.last_call == 0.0
        await gate.complete(messages=MESSAGES, temperature=0.3)
        assert limiter.last_call > 0.0  # stamped by the call
        limiter.last_call = time.time() - 0.15  # rewind 0.15s of elapsed time
        assert gate.time_since_last_call >= 0.1


class TestClientConstruction:
    async def test_http_transport_passes_proxy_and_never_trusts_env(
        self, make_provider, fake_client
    ):
        provider = make_provider("p1", transport="corp-gw")
        corp_gw = TransportConfig(name="corp-gw", type="http", url="http://proxy.test:8080")
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(providers=[provider], transports=[corp_gw], models=["p1:m1"])
            result = await gate.complete(messages=MESSAGES, temperature=0.3)
        mock_http.assert_called_once_with(
            proxy="http://proxy.test:8080", trust_env=False, verify=True, timeout=60.0
        )
        kwargs = mock_openai.call_args.kwargs
        assert kwargs["http_client"] is mock_http.return_value
        assert result.ok is True

    async def test_direct_transport_still_constructs_httpx_client(
        self, make_provider, fake_client
    ):
        for timeout in (30.0, 120.0):
            provider = make_provider("p1", timeout=timeout)
            with (
                patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
                patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
            ):
                mock_openai.return_value = fake_client("OK")
                gate = LLMGate(providers=[provider], models=["p1:m1"])
                await gate.complete(messages=MESSAGES, temperature=0.3)
            mock_http.assert_called_once_with(trust_env=False, verify=True, timeout=timeout)
            assert "proxy" not in mock_http.call_args.kwargs
            assert "http_client" in mock_openai.call_args.kwargs

    async def test_extra_headers_passed_as_default_headers(self, make_provider, fake_client):
        provider = make_provider("p1", extra_headers={"X-Custom": "yes"})
        with (
            patch("llm_gate.gate.httpx.AsyncClient"),
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(providers=[provider], models=["p1:m1"])
            await gate.complete(messages=MESSAGES, temperature=0.3)
        assert mock_openai.call_args.kwargs["default_headers"] == {"X-Custom": "yes"}

    async def test_client_constructed_with_base_url_api_key_zero_retries(
        self, make_provider, fake_client
    ):
        provider = make_provider("base")
        with (
            patch("llm_gate.gate.httpx.AsyncClient"),
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(providers=[provider], models=["base:m1"])
            await gate.complete(messages=MESSAGES, temperature=0.3)
        kwargs = mock_openai.call_args.kwargs
        assert kwargs["base_url"] == "https://base.test/v1"
        assert kwargs["api_key"] == "test-key"
        assert kwargs["max_retries"] == 0


class TestTransportConstruction:
    async def test_socks5_transport_passes_socks_url(
        self, make_provider, make_transport, fake_client
    ):
        provider = make_provider("p1", transport="socks")
        socks = make_transport("socks", type="socks5", url="socks5h://127.0.0.1:1080")
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(providers=[provider], transports=[socks], models=["p1:m1"])
            result = await gate.complete(messages=MESSAGES, temperature=0.3)
        mock_http.assert_called_once_with(
            proxy="socks5h://127.0.0.1:1080", trust_env=False, verify=True, timeout=60.0
        )
        assert mock_openai.call_args.kwargs["http_client"] is mock_http.return_value
        assert result.ok is True

    async def test_ambient_proxy_env_never_hijacks_direct(
        self, make_provider, fake_client, monkeypatch
    ):
        monkeypatch.setenv("HTTP_PROXY", "http://ambient.test:8080")
        monkeypatch.setenv("HTTPS_PROXY", "http://ambient2.test:8080")
        monkeypatch.setenv("ALL_PROXY", "socks5://ambient3.test:1080")
        provider = make_provider("p1")
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(providers=[provider], models=["p1:m1"])
            result = await gate.complete(messages=MESSAGES, temperature=0.3)
        mock_http.assert_called_once_with(trust_env=False, verify=True, timeout=60.0)
        assert "proxy" not in mock_http.call_args.kwargs
        assert result.ok is True

    async def test_tls_kwargs_verify_flag_and_ca_bundle(
        self, make_provider, make_transport, fake_client
    ):
        cases = [
            (make_transport("plain", type="direct", verify_ssl=False), False),
            (
                make_transport(
                    "intercepted",
                    type="http",
                    url="http://proxy.test:8080",
                    ca_bundle="/ca/example.pem",
                ),
                "/ca/example.pem",
            ),
            (
                make_transport("direct-ca", type="direct", ca_bundle="/ca/example.pem"),
                "/ca/example.pem",
            ),
        ]
        for index, (transport, expected_verify) in enumerate(cases):
            provider = make_provider(f"tls{index}", transport=transport.name)
            with (
                patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
                patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
            ):
                mock_openai.return_value = fake_client("OK")
                gate = LLMGate(
                    providers=[provider],
                    transports=[transport],
                    models=[f"{provider.name}:m1"],
                )
                await gate.complete(messages=MESSAGES, temperature=0.3)
            assert mock_http.call_args.kwargs["verify"] == expected_verify, (
                f"{transport.name}: expected verify={expected_verify!r}"
            )

    async def test_url_env_resolved_lazily_at_first_use(
        self, make_provider, make_transport, fake_client, monkeypatch
    ):
        # (a) var set (factory auto-setenv) → proxy kwarg equals the env value
        provider = make_provider("lazy-a", transport="lazy")
        lazy = make_transport("lazy", type="http", url_env="LAZY_PROXY_URL")
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(
                providers=[provider], transports=[lazy], models=["lazy-a:m1"]
            )
            await gate.complete(messages=MESSAGES, temperature=0.3)
        assert mock_http.call_args.kwargs["proxy"] == "http://env-proxy.test:8080"

        # (b) gate built while the var is UNSET; var set AFTERWARDS → still resolves
        provider_b = make_provider("lazy-b", transport="late")
        late = make_transport("late", type="http", url_env="LATE_PROXY_URL")
        monkeypatch.delenv("LATE_PROXY_URL", raising=False)
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate_b = LLMGate(
                providers=[provider_b], transports=[late], models=["lazy-b:m1"]
            )
            monkeypatch.setenv("LATE_PROXY_URL", "http://late-set.test:8080")
            await gate_b.complete(messages=MESSAGES, temperature=0.3)
        assert mock_http.call_args.kwargs["proxy"] == "http://late-set.test:8080"

        # (c) var set to the empty string → treated as unset: ProviderInitError
        provider_c = make_provider("lazy-c", transport="blank")
        blank = make_transport("blank", type="http", url_env="BLANK_PROXY_URL")
        monkeypatch.setenv("BLANK_PROXY_URL", "")  # overrides the factory setenv
        gate_c = LLMGate(providers=[provider_c], transports=[blank])
        with pytest.raises(ProviderInitError) as excinfo:
            await gate_c._get_client(provider_c)
        message = str(excinfo.value)
        assert "lazy-c" in message
        assert "blank" in message
        assert "BLANK_PROXY_URL" in message

    async def test_url_env_unset_falls_back_to_next_provider(
        self, make_provider, make_transport, fake_client, monkeypatch
    ):
        # p1's transport URL env is unset → init failure falls back to p2
        p1 = make_provider("p1", transport="unset")
        unset = make_transport("unset", type="http", url_env="UNSET_PROXY_URL")
        monkeypatch.delenv("UNSET_PROXY_URL", raising=False)
        p2 = make_provider("p2")
        gate = LLMGate(
            providers=[p1, p2], transports=[unset], models=["p1:m1", "p2:m1"]
        )
        gate._clients["p2"] = fake_client("from-p2")
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert result.provider == "p2"
        assert result.content == "from-p2"

        # all providers unset → ok=False with ProviderInitError naming the env
        # var (url provider LAST so its message is the surviving one) and no URL
        keyless = make_provider("keyless")
        monkeypatch.delenv("KEYLESS_API_KEY", raising=False)
        p1_again = make_provider("p1x", transport="unset")
        gate_all = LLMGate(
            providers=[keyless, p1_again],
            transports=[unset],
            models=["keyless:m1", "p1x:m1"],
        )
        result_all = await gate_all.complete(messages=MESSAGES, temperature=0.3)
        assert result_all.ok is False
        assert result_all.error is not None
        assert result_all.error.error_type == "ProviderInitError"
        assert "UNSET_PROXY_URL" in result_all.error.error
        assert "http://" not in result_all.error.error

    async def test_socks_missing_extra_raises_provider_init_error_with_hint(
        self, make_provider, make_transport, fake_client
    ):
        # Branch A: single socks5 provider; flat ImportError on the httpx seam
        provider = make_provider("p1", transport="socks")
        socks = make_transport("socks", type="socks5", url="socks5h://127.0.0.1:1080")
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_http.side_effect = ImportError(
                "Using SOCKS proxy, but the 'socksio' package is not installed."
            )
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(
                providers=[provider], transports=[socks], models=["p1:m1"]
            )
            result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is False
        assert result.error is not None
        assert result.error.error_type == "ProviderInitError"
        assert "llm-gate[socks]" in result.error.error

        # Branch B: socks5 provider + direct sibling — the side_effect must
        # discriminate by kwargs: raise ONLY on the socks proxy call, return a
        # mock for the direct sibling's (proxy-less) construction
        def socks_only(**kwargs):
            proxy = kwargs.get("proxy")
            if proxy is not None and str(proxy).startswith("socks5"):
                raise ImportError(
                    "Using SOCKS proxy, but the 'socksio' package is not installed."
                )
            return Mock()

        socks_provider = make_provider("s1", transport="socks")
        direct_provider = make_provider("s2")
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_http.side_effect = socks_only
            mock_openai.return_value = fake_client("OK")
            gate_b = LLMGate(
                providers=[socks_provider, direct_provider],
                transports=[socks],
                models=["s1:m1", "s2:m1"],
            )
            result_b = await gate_b.complete(messages=MESSAGES, temperature=0.3)
        assert result_b.ok is True
        assert result_b.provider == "s2"

    async def test_client_ctor_failure_closes_built_httpx_client(self, make_provider):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_http.return_value.aclose = AsyncMock()
            mock_openai.side_effect = RuntimeError("SDK rejected the client")
            with pytest.raises(RuntimeError, match="SDK rejected the client"):
                await gate._get_client(provider)
        mock_http.return_value.aclose.assert_awaited_once()
        assert "p1" not in gate._clients
        assert "p1" not in gate._http_clients

    async def test_transport_log_names_transport_not_url(
        self, make_provider, make_transport, fake_client, caplog
    ):
        import logging

        provider = make_provider("p1", transport="corp-gw")
        corp_gw = make_transport(
            "corp-gw",
            type="http",
            url="http://secret-user@proxy.example.invalid:8080",
        )
        with (
            patch("llm_gate.gate.httpx.AsyncClient"),
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(
                providers=[provider], transports=[corp_gw], models=["p1:m1"]
            )
            with caplog.at_level(logging.INFO, logger="llm_gate.gate"):
                result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert "via transport 'corp-gw' (http)" in caplog.text
        # the credential-shaped URL appears in NO captured record
        assert "proxy.example.invalid" not in caplog.text
        assert "secret-user" not in caplog.text


class TestOpenAIInitialization:
    async def test_client_initialized_once_per_provider(self, make_provider, fake_client):
        provider = make_provider("p1")
        with (
            patch("llm_gate.gate.httpx.AsyncClient"),
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_openai.return_value = fake_client("OK")
            gate = LLMGate(providers=[provider], models=["p1:m1"])
            await gate.complete(messages=MESSAGES, temperature=0.3)
            await gate.complete(messages=MESSAGES, temperature=0.3)
        assert mock_openai.call_count == 1

    async def test_missing_api_key_raises_provider_init_error(
        self, make_provider, monkeypatch
    ):
        provider = make_provider("nokey")
        monkeypatch.delenv("NOKEY_API_KEY", raising=False)
        gate = LLMGate(providers=[provider], models=["nokey:m1"])
        with pytest.raises(ProviderInitError, match="API key not available"):
            await gate._get_client(provider)


class TestAPICalls:
    async def test_successful_call_returns_content(self, make_provider, fake_client):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        gate._clients["p1"] = fake_client("Test response content")
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert result.content == "Test response content"

    async def test_call_passes_all_parameters(self, make_provider, fake_client):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        gate._clients["p1"] = fake_client("OK")
        messages = [
            {"role": "system", "content": "You are helpful"},
            {"role": "user", "content": "Hi"},
        ]
        await gate.complete(
            messages=messages,
            temperature=0.7,
            response_format={"type": "json_object"},
        )
        kwargs = gate._clients["p1"].chat.completions.create.call_args.kwargs
        assert kwargs["model"] == "m1"
        assert kwargs["temperature"] == 0.7
        assert kwargs["response_format"] == {"type": "json_object"}
        assert kwargs["timeout"] == 60.0
        assert len(kwargs["messages"]) == 2

    async def test_first_route_model_is_used(self, make_provider, fake_client):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:provider-default-model"])
        gate._clients["p1"] = fake_client("OK")
        await gate.complete(messages=MESSAGES, temperature=0.3)
        kwargs = gate._clients["p1"].chat.completions.create.call_args.kwargs
        assert kwargs["model"] == "provider-default-model"


class TestResponseValidation:
    async def test_missing_choices_fails_and_chain_continues(
        self, make_provider, fake_client, response_ns
    ):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1", "p1:m2"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = [
            SimpleNamespace(),
            response_ns("OK"),
        ]
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert result.model == "m2"
        assert client.chat.completions.create.await_count == 2
        assert gate._quota_until["p1:m1"] > time.time() + 25 * 60

    async def test_empty_choices_fails_and_chain_continues(
        self, make_provider, fake_client, response_ns
    ):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1", "p1:m2"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = [
            SimpleNamespace(choices=[]),
            response_ns("OK"),
        ]
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert result.model == "m2"
        assert client.chat.completions.create.await_count == 2
        assert gate._quota_until["p1:m1"] > time.time() + 25 * 60

    async def test_none_content_fails_and_chain_continues(
        self, make_provider, fake_client, response_ns
    ):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1", "p1:m2"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None))]),
            response_ns("OK"),
        ]
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert result.model == "m2"
        assert client.chat.completions.create.await_count == 2
        assert gate._quota_until["p1:m1"] > time.time() + 25 * 60


class TestErrorHandling:
    async def test_error_includes_utc_timestamp(self, make_provider, fake_client):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = Exception("API Error")
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is False
        assert result.error is not None
        assert result.error.timestamp is not None
        assert result.error.timestamp.tzinfo == timezone.utc

    async def test_error_includes_error_type(self, make_provider, fake_client):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = ValueError("Invalid request")
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.error is not None
        assert result.error.error_type == "ValueError"

    async def test_error_includes_error_message(self, make_provider, fake_client):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = Exception("Rate limit exceeded")
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.error is not None
        assert result.error.error == "Rate limit exceeded"

    async def test_error_includes_provider_name(self, make_provider, fake_client):
        provider = make_provider("testprovider")
        gate = LLMGate(providers=[provider], models=["testprovider:m1"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = Exception("API Error")
        gate._clients["testprovider"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.error is not None
        assert result.error.provider == "testprovider"


class TestRetryLogic:
    async def test_retry_on_connection_error(
        self, make_provider, fake_client, conn_error
    ):
        provider = make_provider("p1", initial_retry_delay=0.08)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        client = fake_client("Success")
        good = client.chat.completions.create.return_value
        client.chat.completions.create.side_effect = [conn_error(), conn_error(), good]
        gate._clients["p1"] = client
        start = time.monotonic()
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        elapsed = time.monotonic() - start
        assert result.ok is True
        assert result.content == "Success"
        assert client.chat.completions.create.await_count == 3
        assert elapsed >= 0.15, f"Backoff not working: {elapsed:.2f}s < 0.15s"

    async def test_no_retry_on_auth_error(self, make_provider, fake_client, openai_error):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = openai_error(401, "Invalid API key")
        gate._clients["p1"] = client
        start = time.monotonic()
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        elapsed = time.monotonic() - start
        assert result.ok is False
        assert result.error is not None
        assert result.error.error_type == "AuthenticationError"
        assert client.chat.completions.create.await_count == 1
        assert elapsed < 0.2, f"Auth error should not retry: {elapsed:.2f}s >= 0.2s"

    async def test_retry_exhaustion_returns_error(
        self, make_provider, fake_client, timeout_error
    ):
        provider = make_provider("p1", max_retries=2, initial_retry_delay=0.05)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = timeout_error()
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is False
        assert result.error is not None
        assert result.error.error_type == "APITimeoutError"
        assert result.error.retry_attempts == 2
        assert client.chat.completions.create.await_count == 3

    async def test_error_includes_retry_count(self, make_provider, fake_client, openai_error):
        provider = make_provider("p1", max_retries=3, initial_retry_delay=0.03)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = openai_error(500, "Internal")
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is False
        assert result.error is not None
        assert result.error.retry_attempts == 3
        assert client.chat.completions.create.await_count == 4


class TestErrorClassification:
    def test_connection_error_is_retryable(self, make_provider, conn_error):
        gate = LLMGate(providers=[make_provider("p1")])
        assert gate._is_retryable_error(conn_error()) is True

    def test_timeout_error_is_retryable(self, make_provider, timeout_error):
        gate = LLMGate(providers=[make_provider("p1")])
        assert gate._is_retryable_error(timeout_error()) is True

    def test_rate_limit_error_is_retryable(self, make_provider, openai_error):
        gate = LLMGate(providers=[make_provider("p1")])
        assert gate._is_retryable_error(openai_error(429, "Rate limit exceeded")) is True

    def test_internal_server_error_is_retryable(self, make_provider, openai_error):
        gate = LLMGate(providers=[make_provider("p1")])
        assert gate._is_retryable_error(openai_error(500, "Internal server error")) is True

    def test_auth_error_is_not_retryable(self, make_provider, openai_error):
        gate = LLMGate(providers=[make_provider("p1")])
        assert gate._is_retryable_error(openai_error(401, "Invalid API key")) is False

    def test_bad_request_error_is_not_retryable(self, make_provider, openai_error):
        gate = LLMGate(providers=[make_provider("p1")])
        assert gate._is_retryable_error(openai_error(400, "Invalid request")) is False

    def test_unknown_error_is_not_retryable(self, make_provider):
        gate = LLMGate(providers=[make_provider("p1")])
        assert gate._is_retryable_error(ValueError("Some unknown error")) is False

    def test_permanent_4xx_errors_are_not_retryable(self, make_provider, openai_error):
        gate = LLMGate(providers=[make_provider("p1")])
        for status in (403, 404, 422, 409):
            error = openai_error(status)
            assert gate._is_retryable_error(error) is False, (
                f"{type(error).__name__} should not be retryable"
            )

    def test_unknown_error_logs_warning(self, make_provider, caplog):
        import logging

        gate = LLMGate(providers=[make_provider("p1")])
        with caplog.at_level(logging.WARNING, logger="llm_gate.gate"):
            retryable = gate._is_retryable_error(ValueError("mystery"))
        assert retryable is False
        assert any("ValueError" in r.message for r in caplog.records)


class TestProviderInit:
    async def test_missing_api_key_falls_back_to_next_provider(
        self, make_provider, fake_client, monkeypatch
    ):
        p1 = make_provider("p1")
        monkeypatch.delenv("P1_API_KEY", raising=False)
        p2 = make_provider("p2")
        gate = LLMGate(providers=[p1, p2], models=["p1:m1", "p2:m1"])
        gate._clients["p2"] = fake_client("from-p2")
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert result.provider == "p2"
        assert result.content == "from-p2"

    async def test_all_providers_missing_keys_report_provider_init_error(
        self, make_provider, monkeypatch
    ):
        p1 = make_provider("p1")
        p2 = make_provider("p2")
        monkeypatch.delenv("P1_API_KEY", raising=False)
        monkeypatch.delenv("P2_API_KEY", raising=False)
        gate = LLMGate(providers=[p1, p2], models=["p1:m1", "p2:m1"])
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is False
        assert result.error is not None
        assert result.error.error_type == "ProviderInitError"


class TestPing:
    async def test_ping_returns_ok_result(self, make_provider, fake_client, response_ns):
        provider = make_provider("testping")
        gate = LLMGate(providers=[provider], models=["testping:m1"])
        client = fake_client("OK")

        async def slow_create(**kwargs):
            await asyncio.sleep(0.01)
            return response_ns("OK")

        client.chat.completions.create = AsyncMock(side_effect=slow_create)
        gate._clients["testping"] = client
        result = await gate.ping()
        assert result.ok is True
        assert result.provider == "testping"
        assert result.model == "m1"
        assert isinstance(result.latency_ms, float)
        assert result.latency_ms > 0
        assert result.response == "OK"

    async def test_ping_returns_error_on_failure(self, make_provider, fake_client):
        provider = make_provider("testping")
        gate = LLMGate(providers=[provider], models=["testping:m1"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = RuntimeError("Connection refused")
        gate._clients["testping"] = client
        result = await gate.ping()
        assert result.ok is False
        assert result.error is not None
        assert "RuntimeError" in result.error

    async def test_ping_handles_no_providers(self):
        gate = LLMGate(providers=[])
        result = await gate.ping()
        assert result.ok is False
        assert result.error == "No providers configured"

    async def test_ping_timeout_derived_from_provider_timeout_200(
        self, make_provider, fake_client
    ):
        provider = make_provider("pingto", timeout=200.0)
        gate = LLMGate(providers=[provider], models=["pingto:m1"])
        gate._clients["pingto"] = fake_client("OK")
        await gate.ping()
        kwargs = gate._clients["pingto"].chat.completions.create.call_args.kwargs
        assert kwargs["timeout"] == 100.0

    async def test_ping_timeout_floors_at_60(self, make_provider, fake_client):
        provider = make_provider("pingto", timeout=60.0)
        gate = LLMGate(providers=[provider], models=["pingto:m1"])
        gate._clients["pingto"] = fake_client("OK")
        await gate.ping()
        kwargs = gate._clients["pingto"].chat.completions.create.call_args.kwargs
        assert kwargs["timeout"] == 60.0


class TestConcurrencyLimiter:
    def test_semaphore_created_when_max_concurrent_set(self, make_provider):
        provider = make_provider("p1", max_concurrent=2)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        assert isinstance(gate._limiters["p1"], asyncio.Semaphore)
        assert gate._limiters["p1"]._value == 2

    def test_rate_limiter_created_when_no_max_concurrent(self, make_provider):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        assert isinstance(gate._limiters["p1"], AsyncRateLimiter)

    def test_both_limiter_types_in_multi_provider(self, make_provider):
        sem_provider = make_provider("local", max_concurrent=2)
        rl_provider = make_provider("cloud")
        gate = LLMGate(providers=[sem_provider, rl_provider])
        assert isinstance(gate._limiters["local"], asyncio.Semaphore)
        assert isinstance(gate._limiters["cloud"], AsyncRateLimiter)

    async def test_semaphore_limits_concurrent_calls(
        self, make_provider, fake_client, response_ns
    ):
        provider = make_provider("p1", max_concurrent=2)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        in_flight = 0
        peak = 0

        async def slow_create(**kwargs):
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.08)
            in_flight -= 1
            return response_ns("OK")

        client = fake_client("OK")
        client.chat.completions.create = AsyncMock(side_effect=slow_create)
        gate._clients["p1"] = client
        results = await asyncio.gather(
            *[gate.complete(messages=MESSAGES, temperature=0.3) for _ in range(5)]
        )
        assert all(r.ok for r in results)
        assert peak == 2, f"Expected max 2 concurrent, saw {peak}"

    async def test_semaphore_releases_on_success(self, make_provider, fake_client):
        provider = make_provider("p1", max_concurrent=1)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        gate._clients["p1"] = fake_client("OK")
        await gate.complete(messages=MESSAGES, temperature=0.3)
        await gate.complete(messages=MESSAGES, temperature=0.3)
        limiter = gate._limiters["p1"]
        assert isinstance(limiter, asyncio.Semaphore)
        assert limiter._value == 1

    async def test_semaphore_releases_on_error(self, make_provider, fake_client):
        provider = make_provider("p1", max_concurrent=1)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = Exception("API failure")
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is False
        limiter = gate._limiters["p1"]
        assert isinstance(limiter, asyncio.Semaphore)
        assert limiter._value == 1


class TestLifecycle:
    async def test_aclose_closes_cached_clients(self, two_providers):
        clients = list(two_providers.gate._clients.values())
        for client in clients:
            client.close = AsyncMock()
        await two_providers.gate.aclose()
        for client in clients:
            client.close.assert_awaited_once()
        assert two_providers.gate._clients == {}

    async def test_aclose_is_idempotent(self, make_provider, fake_client):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        client = fake_client("OK")
        close = AsyncMock()
        client.close = close
        gate._clients["p1"] = client
        await gate.aclose()
        await gate.aclose()
        close.assert_awaited_once()
        assert gate._clients == {}

    async def test_aclose_with_no_clients_is_noop(self, make_provider):
        gate = LLMGate(providers=[make_provider("p1")])
        await gate.aclose()
        assert gate._clients == {}

    async def test_aclose_closes_owned_httpx_clients(
        self, make_provider, make_transport, fake_client
    ):
        # p1 (http transport) must fail its CALL so fallback constructs p2 too
        p1 = make_provider("p1", transport="corp")
        corp = make_transport("corp", type="http", url="http://proxy.test:8080")
        p2 = make_provider("p2")
        sdk1, sdk2 = fake_client("boom"), fake_client("OK-2")
        sdk1.chat.completions.create.side_effect = RuntimeError("dead")
        sdk1.close = AsyncMock()
        sdk2.close = AsyncMock()
        http1, http2 = Mock(), Mock()
        http1.aclose = AsyncMock()
        http2.aclose = AsyncMock()
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_http.side_effect = [http1, http2]
            mock_openai.side_effect = [sdk1, sdk2]
            gate = LLMGate(
                providers=[p1, p2], transports=[corp], models=["p1:m1", "p2:m1"]
            )
            result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is True
        assert result.provider == "p2"
        assert set(gate._http_clients) == {"p1", "p2"}

        await gate.aclose()
        sdk1.close.assert_awaited_once()
        sdk2.close.assert_awaited_once()
        http1.aclose.assert_awaited_once()
        http2.aclose.assert_awaited_once()
        assert gate._clients == {}
        assert gate._http_clients == {}

        # second aclose() is a no-op — all counts still exactly once
        await gate.aclose()
        sdk1.close.assert_awaited_once()
        sdk2.close.assert_awaited_once()
        http1.aclose.assert_awaited_once()
        http2.aclose.assert_awaited_once()

        # warn-and-continue: a raising close()/aclose() on one provider does
        # not abort the loop — the remaining clients still close, dicts clear
        sdk3, sdk4 = fake_client("boom"), fake_client("OK-4")
        sdk3.chat.completions.create.side_effect = RuntimeError("dead")
        sdk3.close = AsyncMock(side_effect=RuntimeError("close failed"))
        sdk4.close = AsyncMock()
        http3, http4 = Mock(), Mock()
        http3.aclose = AsyncMock(side_effect=RuntimeError("aclose failed"))
        http4.aclose = AsyncMock()
        with (
            patch("llm_gate.gate.httpx.AsyncClient") as mock_http,
            patch("llm_gate.gate.AsyncOpenAI") as mock_openai,
        ):
            mock_http.side_effect = [http3, http4]
            mock_openai.side_effect = [sdk3, sdk4]
            gate_b = LLMGate(
                providers=[p1, p2], transports=[corp], models=["p1:m1", "p2:m1"]
            )
            await gate_b.complete(messages=MESSAGES, temperature=0.3)
        await gate_b.aclose()  # must not raise despite both p1 closes failing
        sdk3.close.assert_awaited_once()
        sdk4.close.assert_awaited_once()
        http3.aclose.assert_awaited_once()
        http4.aclose.assert_awaited_once()
        assert gate_b._clients == {}
        assert gate_b._http_clients == {}


class TestGuards:
    async def test_empty_providers_returns_all_providers_failed(self):
        gate = LLMGate(providers=[])
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert isinstance(result, CallResult)
        assert result.ok is False
        assert result.error is not None
        assert result.error.error_type == "AllProvidersFailed"
        assert result.error.error_type != "AssertionError"  # not the autouse guard

    async def test_exhausted_side_effect_swallowed(self, make_provider, fake_client):
        provider = make_provider("p1")
        gate = LLMGate(providers=[provider], models=["p1:m1", "p1:m2"])
        client = fake_client("OK")
        client.chat.completions.create.side_effect = [Exception("boom")]
        gate._clients["p1"] = client
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert isinstance(result, CallResult)
        assert result.ok is False
        assert result.error is not None
        assert result.error.error_type == "StopAsyncIteration"

    async def test_negative_max_retries_reports_max_retries_exceeded(
        self, make_provider, fake_client
    ):
        provider = make_provider("p1", max_retries=-1)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        gate._clients["p1"] = fake_client("OK")
        result = await gate.complete(messages=MESSAGES, temperature=0.3)
        assert result.ok is False
        assert result.error is not None
        assert result.error.error_type == "MaxRetriesExceeded"
        assert result.error.error_type != "AssertionError"  # not the autouse guard
        assert gate._clients["p1"].chat.completions.create.await_count == 0

