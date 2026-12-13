"""Shared test fixtures for llm-gate."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from openai import (
    APIConnectionError,
    APITimeoutError,
    AuthenticationError,
    BadRequestError,
    ConflictError,
    InternalServerError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    UnprocessableEntityError,
)

import llm_gate.gate  # noqa: F401 — imported so "llm_gate.gate.AsyncOpenAI" is patchable
from llm_gate.config import ProviderConfig
from llm_gate.gate import LLMGate
from llm_gate.transport import TransportConfig


def _response_ns(content: str) -> SimpleNamespace:
    """OpenAI-response-shaped namespace with a single choice."""
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )


@pytest.fixture(autouse=True)
def no_real_clients(monkeypatch: pytest.MonkeyPatch) -> None:
    """Block real AsyncOpenAI/httpx.AsyncClient construction anywhere in the suite.

    Tests that verify construction re-patch llm_gate.gate.AsyncOpenAI and/or
    llm_gate.gate.httpx.AsyncClient inside the test body — the inner patch wins.
    """
    monkeypatch.setattr(
        "llm_gate.gate.AsyncOpenAI", Mock(side_effect=AssertionError("real client built"))
    )
    monkeypatch.setattr(
        "llm_gate.gate.httpx.AsyncClient",
        Mock(side_effect=AssertionError("real httpx client built")),
    )


@pytest.fixture(autouse=True)
def _no_truststore(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin truststore OUT of every test; truststore tests re-patch it (inner wins).

    truststore is installed in the dev venv ([tls] extra); without this pin the
    httpx path would hand every client a truststore SSLContext and the TLS
    baselines (verify=True) would drift. Tests exercising truststore patch
    llm_gate.gate._load_truststore inside the test body.
    """
    monkeypatch.setattr(llm_gate.gate, "_load_truststore", lambda: None)


@pytest.fixture
def make_transport(monkeypatch: pytest.MonkeyPatch) -> Callable[..., TransportConfig]:
    """Factory for test TransportConfig objects.

    Passing url_env="X" also does monkeypatch.setenv("X", "http://env-proxy.test:8080")
    (overridable by the caller's own setenv); type is always passed explicitly —
    it determines the test's meaning and has no sensible default.
    """

    def factory(name: str = "t1", **kwargs: Any) -> TransportConfig:
        url_env = kwargs.get("url_env")
        if url_env:
            monkeypatch.setenv(url_env, "http://env-proxy.test:8080")
        return TransportConfig(name=name, **kwargs)

    return factory


@pytest.fixture
def make_provider(monkeypatch: pytest.MonkeyPatch) -> Callable[..., ProviderConfig]:
    """Factory for test ProviderConfig objects with fast retry/limit defaults."""

    def factory(name: str = "p1", **kwargs: Any) -> ProviderConfig:
        monkeypatch.setenv(f"{name.upper()}_API_KEY", "test-key")
        params: dict[str, Any] = {
            "rate_limit_interval": 0.05,
            "max_retries": 2,
            "initial_retry_delay": 0.1,
            "timeout": 60.0,
        }
        params.update(kwargs)
        return ProviderConfig(
            name=name,
            api_base_url=f"https://{name}.test/v1",
            api_key_env=f"{name.upper()}_API_KEY",
            **params,
        )

    return factory


@pytest.fixture
def response_ns() -> Callable[[str], SimpleNamespace]:
    """Factory for a successful OpenAI chat-completion response shape."""
    return _response_ns


@pytest.fixture
def fake_client() -> Callable[[str], SimpleNamespace]:
    """Factory for a fake OpenAI client returning the given content."""

    def factory(content: str = "OK") -> SimpleNamespace:
        return SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(
                    create=AsyncMock(return_value=_response_ns(content))
                )
            )
        )

    return factory


@pytest.fixture
def two_providers(
    make_provider: Callable[..., ProviderConfig],
    fake_client: Callable[[str], SimpleNamespace],
) -> SimpleNamespace:
    """Two providers ("p1", "p2") on one gate, both clients pre-faked."""
    p1 = make_provider("p1")
    p2 = make_provider("p2")
    gate = LLMGate(providers=[p1, p2], models=["p1:m1", "p2:m1"])
    gate._clients["p1"] = fake_client("OK-1")
    gate._clients["p2"] = fake_client("OK-2")
    return SimpleNamespace(p1=p1, p2=p2, gate=gate)


_STATUS_EXC: dict[int, type[Exception]] = {
    400: BadRequestError,
    401: AuthenticationError,
    403: PermissionDeniedError,
    404: NotFoundError,
    409: ConflictError,
    422: UnprocessableEntityError,
    429: RateLimitError,
}


@pytest.fixture
def openai_error() -> Callable[..., Exception]:
    """Factory for openai status exceptions carrying a real httpx response."""

    def factory(status: int, message: str | None = None) -> Exception:
        request = httpx.Request("POST", "https://test.invalid/v1")
        response = httpx.Response(status, request=request)
        exc_class: type[Exception]
        if 500 <= status < 600:
            exc_class = InternalServerError
        else:
            exc_class = _STATUS_EXC[status]
        # called via Any: openai stubs reference a vendored httpx namespace
        build = cast(Any, exc_class)
        return build(message=message or f"HTTP {status}", response=response, body=None)

    return factory


@pytest.fixture
def conn_error() -> Callable[..., APIConnectionError]:
    """Factory for APIConnectionError with a real httpx request."""

    def factory(message: str = "Connection failed") -> APIConnectionError:
        request = httpx.Request("POST", "https://test.invalid/v1")
        build = cast(Any, APIConnectionError)
        return build(message=message, request=request)

    return factory


@pytest.fixture
def timeout_error() -> Callable[..., APITimeoutError]:
    """Factory for APITimeoutError with a real httpx request."""

    def factory() -> APITimeoutError:
        request = httpx.Request("POST", "https://test.invalid/v1")
        build = cast(Any, APITimeoutError)
        return build(request=request)

    return factory
