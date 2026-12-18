"""LLMGate: quota-aware multi-provider router for OpenAI-compatible endpoints.

Routes chat-completion calls across a global, ordered ``provider:model``
priority list with a retry ladder, quota cooldowns, provider-down short-circuit,
and health ping; typed CallResult outcomes with hook support. complete() never
raises: every failure is returned as CallResult(ok=False, ...).
"""

# pyright: strict

import asyncio
import importlib
import importlib.util
import logging
import random
import re
import ssl
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Literal, cast

# Default-path module object: _resolve_http_module("httpx") resolves to this
# same sys.modules entry, so patching llm_gate.gate.httpx.AsyncClient keeps
# gating the default construction site.
import httpx  # noqa: F401  # pyright: ignore[reportUnusedImport]
from openai import AsyncOpenAI

from llm_gate.config import (
    ModelRoute,
    ProviderConfig,
    models_from_list,
    reasoning_effort_by_model_from_any,
)
from llm_gate.hooks import (
    MetricsHook,
    StatsHook,
    emit_error,
    emit_retry,
    emit_retry_success,
    emit_stats,
)
from llm_gate.rate_limiter import AsyncRateLimiter
from llm_gate.transport import TransportConfig
from llm_gate.types import CallAttemptEvent, CallError, CallResult, PingResult

logger = logging.getLogger(__name__)

# Supported HTTP client modules; the module itself is resolved lazily at
# client-construction time so an unselected extra is never imported.
_HTTP_MODULE_NAMES: tuple[str, ...] = ("httpx", "httpx2")
_find_spec = importlib.util.find_spec  # alias seam: tests patch this


def _resolve_http_module(name: str) -> Any:
    """Resolve the HTTP client module by name (same object as `import name`)."""
    return importlib.import_module(name)


def _load_truststore() -> Any | None:
    """Return the truststore module when importable, else None (never raises)."""
    try:
        return importlib.import_module("truststore")
    except ImportError:
        return None


class ProviderInitError(Exception):
    """A provider's client could not be initialized (e.g. missing API key)."""


class LLMGate:
    """Router for OpenAI-compatible calls over a global model priority list.

    Features:
    - One ordered ``provider:model`` list: first route is tried first every call
    - Provider-down short-circuit: a connection error or 5xx skips the rest of
      that provider's routes and sets a per-provider cooldown
    - Per-provider limiting: AsyncRateLimiter (min interval) OR Semaphore (max parallel)
    - Lazy client construction per provider (cached)
    - Quota/dead-catalog cooldowns keyed "provider:model" (in-memory)
    - Typed results; hooks for stats/metrics that can never break the call path

    One instance per event loop: limiters and cached clients bind to the loop
    of first use — see the "Concurrency & event loops" note in README.md.
    """

    # a 429 announcing a retry delay of at least this many seconds marks the
    # model quota-exhausted (skipped until the window expires) instead of retrying
    QUOTA_SKIP_MIN_SECONDS = 900

    @staticmethod
    def _parse_quota_retry_delay(error_message: str) -> float | None:
        """Extract the announced retry delay (seconds) from a 429 body.

        Google free tier: 'retryDelay': '39064s' (also ISO-8601 'PT10H51M');
        returns None when no delay is announced (transient rate limit - normal
        retry ladder applies).
        """
        m = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", error_message)
        if m:
            return float(m.group(1))
        m = re.search(
            r"retryDelay['\"]?\s*[:=]\s*['\"]?PT(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?",
            error_message,
        )
        if m:
            h, mi, s = m.groups()
            return float(h or 0) * 3600 + float(mi or 0) * 60 + float(s or 0)
        return None

    @staticmethod
    def _is_retryable_error(error: Exception) -> bool:
        """Classify an error as retryable (transient) or permanent.

        Retryable: APIConnectionError, APITimeoutError, RateLimitError,
        InternalServerError. Permanent: AuthenticationError, BadRequestError,
        PermissionDeniedError, NotFoundError, UnprocessableEntityError, ConflictError.
        Unknown errors default to non-retryable (with a warning).
        """
        error_type = type(error).__name__
        error_module = type(error).__module__

        if error_module.startswith("openai"):
            if error_type in (
                "APIConnectionError",
                "APITimeoutError",
                "RateLimitError",
                "InternalServerError",
            ):
                return True

            if error_type in (
                "AuthenticationError",
                "BadRequestError",
                "PermissionDeniedError",
                "NotFoundError",
                "UnprocessableEntityError",
                "ConflictError",
            ):
                return False

        logger.warning(
            "Unknown error type '%s' from module '%s', treating as non-retryable",
            error_type,
            error_module,
        )
        return False

    def __init__(
        self,
        providers: list[ProviderConfig],
        transports: list[TransportConfig] | None = None,
        *,
        models: Sequence[str | ModelRoute] | None = None,
        stats_hook: StatsHook | None = None,
        metrics_hook: MetricsHook | None = None,
        http_module: Literal["httpx", "httpx2"] = "httpx",
        reasoning_effort_by_model: dict[str, str] | None = None,
    ) -> None:
        """Initialize the gate with connection providers and model routes.

        Args:
            providers: Connection-only provider definitions.
            transports: Named egress routes referenced by providers.
            models: Ordered ``"provider:model"`` routes (strings or
                ModelRoute objects); the first entry has the highest priority.
                ``None`` means no routes; ``complete()`` then returns
                AllModelsExhausted.
            reasoning_effort_by_model: Optional per-model reasoning-effort map
                (plain model id -> provider-specific effort string). Applied at
                request build only when the route's model id is mapped and the
                caller passes no explicit ``reasoning_effort`` kwarg; unmapped
                models never receive the field. Stored as ``{}`` when omitted
                or ``None``.

        Raises:
            ValueError: On an unknown or uninstalled http_module, duplicate
                provider names, blank provider name, a provider name containing
                ``":"``, negative rate_limit_interval, max_concurrent < 1,
                negative cooldown fields, blank transport name, duplicate
                transport names, a provider referencing an unknown transport,
                a malformed/duplicate model route, a model route referencing an
                unknown provider, or a malformed/blank
                reasoning_effort_by_model entry.
        """
        if http_module not in _HTTP_MODULE_NAMES:
            choices = ", ".join(repr(n) for n in _HTTP_MODULE_NAMES)
            raise ValueError(f"http_module must be one of {choices}, got {http_module!r}")
        if _find_spec(http_module) is None:
            raise ValueError(
                f"http_module {http_module!r} is not installed; install it with: "
                f"pip install 'llm-gate[{http_module}]'"
            )
        self._http_module: str = http_module

        names = [p.name for p in providers]
        for name in names:
            if not name or not name.strip():
                raise ValueError(f"Provider name must be non-empty, got {name!r}")
            if ":" in name:
                raise ValueError(
                    f"Provider name must not contain ':' (model routes use "
                    f"'<provider>:<model>' syntax), got {name!r}"
                )
        duplicates = {n for n in names if names.count(n) > 1}
        if duplicates:
            raise ValueError(f"Duplicate provider names: {sorted(duplicates)}")
        for provider in providers:
            if provider.rate_limit_interval < 0:
                raise ValueError(
                    f"rate_limit_interval must be non-negative for provider "
                    f"'{provider.name}', got {provider.rate_limit_interval}"
                )
            if provider.max_concurrent is not None and provider.max_concurrent < 1:
                raise ValueError(
                    f"max_concurrent must be >= 1 for provider '{provider.name}', "
                    f"got {provider.max_concurrent}"
                )
            for f_name in (
                "terminal_cooldown_s",
                "unavailable_cooldown_s",
                "unannounced_rate_limit_cooldown_s",
                "provider_cooldown_s",
            ):
                value = getattr(provider, f_name)
                if value < 0:
                    raise ValueError(
                        f"{f_name} must be non-negative for provider "
                        f"'{provider.name}', got {value}"
                    )

        if transports is None:
            transports = []
        transport_names = [t.name for t in transports]
        for t_name in transport_names:
            if not t_name or not t_name.strip():
                raise ValueError(f"Transport name must be non-empty, got {t_name!r}")
        t_duplicates = {n for n in transport_names if transport_names.count(n) > 1}
        if t_duplicates:
            raise ValueError(f"Duplicate transport names: {sorted(t_duplicates)}")
        known_transports = set(transport_names)
        for provider in providers:
            # `is not None` (not truthiness): a blank "" reference must FAIL here
            if provider.transport is not None and provider.transport not in known_transports:
                raise ValueError(
                    f"Provider '{provider.name}' references unknown transport "
                    f"'{provider.transport}'; available: {sorted(known_transports)}"
                )

        self.providers = providers
        self._by_name: dict[str, ProviderConfig] = {p.name: p for p in providers}
        self._stats_hook = stats_hook
        self._metrics_hook = metrics_hook

        # Ordered priority ladder; first route is tried first on every call.
        self.models: list[ModelRoute] = models_from_list(models or [])
        known_providers = set(names)
        for route in self.models:
            if route.provider not in known_providers:
                raise ValueError(
                    f"Model route '{route}' references unknown provider "
                    f"'{route.provider}'; available: {sorted(known_providers)}"
                )

        # Per-model reasoning effort: validated map, always a fresh dict.
        self.reasoning_effort_by_model: dict[str, str] = (
            reasoning_effort_by_model_from_any(reasoning_effort_by_model) or {}
        )

        if providers and not self.models:
            logger.warning(
                "LLMGate has %d provider(s) but no model routes; complete() "
                "will return AllModelsExhausted until 'models' is configured",
                len(providers),
            )
        unused_effort_keys = sorted(
            set(self.reasoning_effort_by_model) - {route.model for route in self.models}
        )
        if unused_effort_keys:
            logger.warning(
                "reasoning_effort_by_model entries match no configured model: %s",
                unused_effort_keys,
            )

        # Per-provider lazy clients and limiters (rate limiter OR semaphore).
        # Values are Any-typed: tests inject SimpleNamespace fakes.
        self._clients: dict[str, Any] = {}
        self._transports: dict[str, TransportConfig] = {t.name: t for t in transports}
        # HTTP clients the gate constructed itself (owned; closed in aclose).
        # Any: httpx2 clients are not httpx.AsyncClient, tests inject fakes.
        self._http_clients: dict[str, Any] = {}
        self._limiters: dict[str, AsyncRateLimiter | asyncio.Semaphore] = {}
        # Cooldown state: "provider:model" -> epoch-until the model's quota is
        # exhausted (429/dead-catalog/terminal), and provider -> epoch-until the
        # provider is treated as unreachable (connection error or 5xx).
        self._quota_until: dict[str, float] = {}
        self._provider_down_until: dict[str, float] = {}

        for provider in providers:
            if provider.max_concurrent is not None:
                self._limiters[provider.name] = asyncio.Semaphore(provider.max_concurrent)
            else:
                self._limiters[provider.name] = AsyncRateLimiter(
                    min_interval=provider.rate_limit_interval
                )

        logger.info("LLMGate initialized with %d provider(s): %s", len(providers), names)

    def _resolve_verify(
        self, transport: TransportConfig | None
    ) -> str | bool | ssl.SSLContext:
        """Resolve the AsyncClient `verify` kwarg for a provider's transport.

        Precedence: ca_bundle path > verify_ssl=False > truststore (httpx
        path only) > True. Truststore anchors TLS on the OS certificate
        store and also backs direct (transport=None) providers; the httpx2
        path keeps plain True (unchanged vs 0.2.0).
        """
        ca_bundle = transport.ca_bundle if transport is not None else None
        verify_ssl = transport.verify_ssl if transport is not None else True
        if ca_bundle:
            return ca_bundle
        if not verify_ssl:
            return False
        if self._http_module == "httpx":
            ts = _load_truststore()
            if ts is not None:
                return ts.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        return True

    async def _get_client(self, provider: ProviderConfig) -> Any:
        """Lazily construct (and cache) the OpenAI client for a provider.

        The gate always builds the HTTP client itself (trust_env=False —
        ambient proxy env vars can never hijack a provider) and passes it via
        http_client=.

        Raises:
            ProviderInitError: If the API key env var is unset, the transport's
                url_env var is unset, or socks support is missing ([socks] extra).
        """
        if provider.name in self._clients:
            return self._clients[provider.name]

        api_key = provider.get_api_key()
        if not api_key:
            raise ProviderInitError(
                f"API key not available for provider '{provider.name}'. "
                f"Set environment variable: {provider.api_key_env}"
            )

        logger.info(
            "Initializing client for provider '%s' with base URL: %s",
            provider.name,
            provider.api_base_url,
        )
        transport = (
            self._transports[provider.transport]
            if provider.transport is not None
            else None
        )
        logger.info(
            "Provider '%s' via transport '%s' (%s)",
            provider.name,
            transport.name if transport is not None else "(none)",
            transport.type if transport is not None else "direct",
        )

        url: str | None = None
        if transport is not None:
            url = transport.get_url()
            if transport.type in ("http", "socks5") and not url:
                if transport.url_env:
                    raise ProviderInitError(
                        f"Transport URL not available for provider "
                        f"'{provider.name}' via transport '{transport.name}'. "
                        f"Set environment variable: {transport.url_env}"
                    )
                raise ProviderInitError(
                    f"Transport '{transport.name}' of type '{transport.type}' "
                    f"has no usable URL"
                )

        # TLS resolution (always explicit): ca_bundle path wins over the flag;
        # on the httpx path the OS trust store (truststore) backs verify=True
        verify = self._resolve_verify(transport)

        client_kwargs: dict[str, Any] = {
            "timeout": provider.timeout,
            "trust_env": False,
            "verify": verify,
        }
        if transport is not None and transport.type in ("http", "socks5"):
            client_kwargs["proxy"] = url

        # single construction site: only the module reference differs between
        # the httpx and httpx2 paths
        http_mod = _resolve_http_module(self._http_module)
        logger.info(
            "building %s.AsyncClient for provider '%s'", self._http_module, provider.name
        )
        try:
            http_client = http_mod.AsyncClient(**client_kwargs)
        except ImportError as e:
            # socks5 without socksio: httpx raises a plain ImportError at
            # construction time, before the SDK client is ever built
            raise ProviderInitError(
                f"Provider '{provider.name}' requires socks support: {e}. "
                f"Install llm-gate[socks]"
            ) from e

        try:
            client = AsyncOpenAI(
                api_key=api_key,
                base_url=provider.api_base_url,
                max_retries=0,
                default_headers=provider.extra_headers,
                # http_client is Any: the gate-built client comes from the
                # selected HTTP module (httpx or httpx2)
                http_client=http_client,
            )
        except Exception:
            # Don't leak the HTTP client if the SDK constructor rejects it
            await http_client.aclose()
            raise
        self._clients[provider.name] = client
        self._http_clients[provider.name] = http_client
        return client

    @staticmethod
    def _is_provider_down(error: CallError) -> bool:
        """True when an error means the provider itself is unreachable.

        A connection error (DNS failure / refused / unreachable base URL) or
        any HTTP 5xx marks the provider down. ``APITimeoutError`` is a
        different type name and stays a per-model terminal failure - timeouts
        can be model-specific load, not a dead provider.
        """
        status_code = error.status_code
        return (
            status_code is not None and 500 <= status_code < 600
        ) or error.error_type == "APIConnectionError"

    async def _execute_call(
        self,
        provider: ProviderConfig,
        client: Any,
        params: dict[str, Any],
        agent_type: str,
    ) -> CallResult:
        """Execute one API call with the retry ladder and exponential backoff.

        Only transient errors (network, timeout, rate limit, 5xx) are retried;
        permanent errors fail immediately to allow model/provider fallback.
        """
        for attempt in range(provider.max_retries + 1):  # +1 for initial attempt
            try:
                response = await client.chat.completions.create(**params)

                # Validate response structure
                if not hasattr(response, "choices") or response.choices is None:
                    raise ValueError("Invalid API response: 'choices' is missing or None")

                if not response.choices:
                    raise ValueError("Invalid API response: 'choices' is empty")

                message = response.choices[0].message
                message_content = getattr(message, "content", None)

                if message_content is None:
                    raise ValueError("API returned empty message content")

                if attempt > 0:
                    total_delay = provider.initial_retry_delay * (2**attempt - 1)
                    logger.info(
                        "Provider '%s' succeeded after %d retry attempt(s) "
                        "(total delay: ~%.1fs)",
                        provider.name,
                        attempt,
                        total_delay,
                    )
                    emit_retry_success(self._metrics_hook, provider.name, agent_type)

                return CallResult(
                    ok=True,
                    content=message_content,
                    provider=provider.name,
                    model=params.get("model"),
                )

            except Exception as e:
                error_type = type(e).__name__
                error_msg = str(e)

                # Extract status code if available (openai errors carry
                # .response.status_code; kept attribute-agnostic like the original)
                status_code: int | None = None
                exc_response = cast(Any, getattr(e, "response", None))
                if exc_response is not None and hasattr(exc_response, "status_code"):
                    status_code = exc_response.status_code

                is_retryable = self._is_retryable_error(e)
                is_last_attempt = attempt == provider.max_retries

                # Quota window announced by the API (e.g. Google free tier:
                # "retryDelay": "39064s") - retrying inside this call is pointless;
                # hand the window up so the model chain switches to the next model.
                if status_code == 429:
                    quota_delay_s = self._parse_quota_retry_delay(error_msg)
                    if (
                        provider.honour_announced_quota
                        and quota_delay_s
                        and quota_delay_s >= self.QUOTA_SKIP_MIN_SECONDS
                    ):
                        retry_at = time.time() + quota_delay_s
                        logger.warning(
                            "Provider '%s' model '%s' quota exhausted for ~%.1fh "
                            "- aborting retries, next model",
                            provider.name,
                            params.get("model"),
                            quota_delay_s / 3600,
                        )
                        return CallResult(
                            ok=False,
                            error=CallError(
                                error_type="QuotaExhausted",
                                error=error_msg,
                                status_code=status_code,
                                provider=provider.name,
                                model=params.get("model"),
                                timestamp=datetime.now(timezone.utc),
                                quota_retry_at=retry_at,
                            ),
                        )
                    if not quota_delay_s:
                        retry_at = (
                            time.time() + provider.unannounced_rate_limit_cooldown_s
                        )
                        logger.warning(
                            "Provider '%s' model '%s' rate-limited without an "
                            "announced window - skipping %.0fmin, next model",
                            provider.name,
                            params.get("model"),
                            provider.unannounced_rate_limit_cooldown_s / 60,
                        )
                        return CallResult(
                            ok=False,
                            error=CallError(
                                error_type="RateLimitError",
                                error=error_msg,
                                status_code=status_code,
                                provider=provider.name,
                                model=params.get("model"),
                                timestamp=datetime.now(timezone.utc),
                                quota_retry_at=retry_at,
                            ),
                        )

                # Log with appropriate level (error text capped at 200 chars)
                excerpt = error_msg[:200]
                if status_code == 401:
                    logger.error(
                        f"Provider '{provider.name}' authentication error (401): "
                        f"Invalid API key (non-retryable, will try next provider)"
                    )
                elif status_code == 429:
                    logger.warning(
                        f"Provider '{provider.name}' rate limit exceeded (429): {excerpt}"
                    )
                elif status_code is not None and 500 <= status_code < 600:
                    logger.error(
                        f"Provider '{provider.name}' server error ({status_code}): "
                        f"{excerpt}"
                    )
                else:
                    logger.error(f"Provider '{provider.name}' error ({error_type}): {excerpt}")

                # If not retryable or last attempt, return error (allows fallback)
                if not is_retryable or is_last_attempt:
                    emit_error(self._metrics_hook, provider.name, agent_type, error_type)
                    return CallResult(
                        ok=False,
                        error=CallError(
                            error_type=error_type,
                            error=error_msg,
                            status_code=status_code,
                            provider=provider.name,
                            model=params.get("model"),
                            timestamp=datetime.now(timezone.utc),
                            retry_attempts=attempt,
                        ),
                    )

                # Retry with exponential backoff
                retry_delay = provider.initial_retry_delay * (2**attempt)

                # Add jitter (±10%) to avoid thundering herd
                jitter = retry_delay * 0.1 * (2 * random.random() - 1)
                actual_delay = retry_delay + jitter

                logger.info(
                    "Retryable error detected for provider '%s': %s. "
                    "Retrying in %.1fs (attempt %d/%d)",
                    provider.name,
                    error_type,
                    actual_delay,
                    attempt + 1,
                    provider.max_retries,
                )
                emit_retry(self._metrics_hook, provider.name, agent_type, error_type)

                # Wait before retry
                await asyncio.sleep(actual_delay)

        # Unreachable for max_retries >= 0 (return inside loop handles all cases);
        # a negative max_retries skips the ladder entirely and lands here.
        return CallResult(
            ok=False,
            error=CallError(
                error_type="MaxRetriesExceeded",
                error="Max retries exceeded",
                provider=provider.name,
                model=params.get("model"),
            ),
        )

    async def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        model: str | None = None,
        agent_type: str = "Unknown",
        **kwargs: Any,
    ) -> CallResult:
        """Call the LLM walking the global model priority list.

        Routes are tried in ``models`` order (first = highest priority). A
        provider that returns a connection error or 5xx is skipped for the rest
        of this call and for ``provider_cooldown_s`` seconds. An explicit
        ``model`` filters the configured routes by model id (an unlisted model
        is not callable). A ``reasoning_effort`` kwarg wins over the configured
        per-model map; passing ``reasoning_effort=None`` omits the field
        entirely for that call. Never raises.
        """
        if not self.providers:
            return CallResult(
                ok=False,
                error=CallError(
                    error_type="AllProvidersFailed",
                    error="No providers configured",
                ),
            )

        candidates = (
            [route for route in self.models if route.model == model]
            if model is not None
            else list(self.models)
        )

        now = time.time()
        # Same-call skips must not depend on the timed window: with
        # provider_cooldown_s == 0 the window expires immediately, yet all of
        # the down provider's remaining routes must still be skipped.
        down_this_call: set[str] = set()
        init_failed: set[str] = set()
        last_error: CallError | None = None

        for route in candidates:
            provider_name = route.provider
            key = f"{provider_name}:{route.model}"

            if (
                provider_name in down_this_call
                or self._provider_down_until.get(provider_name, 0.0) > now
            ):
                logger.info(
                    "Skipping %s: provider '%s' unavailable", key, provider_name
                )
                continue
            quota_until = self._quota_until.get(key, 0.0)
            if quota_until > now:
                logger.info(
                    "Skipping %s: quota exhausted, retry after %s",
                    key,
                    datetime.fromtimestamp(quota_until, tz=timezone.utc).isoformat(),
                )
                continue
            if provider_name in init_failed:
                continue

            provider = self._by_name[provider_name]
            try:
                client = await self._get_client(provider)
            except ProviderInitError as e:
                init_failed.add(provider_name)
                last_error = CallError(
                    error_type="ProviderInitError",
                    error=str(e),
                    provider=provider_name,
                )
                continue

            params: dict[str, Any] = {
                "model": route.model,
                "messages": messages,
                "temperature": temperature,
                "timeout": provider.timeout,
                **kwargs,
            }
            if "reasoning_effort" in kwargs:
                if kwargs["reasoning_effort"] is None:
                    del params["reasoning_effort"]  # explicit None = omit the field
            elif route.model in self.reasoning_effort_by_model:
                params["reasoning_effort"] = self.reasoning_effort_by_model[route.model]

            attempt_start = time.time()
            async with self._limiters[provider_name]:
                result = await self._execute_call(
                    provider, client, params, agent_type=agent_type
                )
            latency_ms = int((time.time() - attempt_start) * 1000)

            error = result.error
            if error is None:
                emit_stats(
                    self._stats_hook,
                    CallAttemptEvent(
                        provider=provider_name,
                        model=route.model,
                        agent_type=agent_type,
                        status="success",
                        latency_ms=latency_ms,
                    ),
                )
                logger.info(
                    "Provider '%s' model '%s' succeeded", provider_name, route.model
                )
                return result

            last_error = error
            retry_at = error.quota_retry_at
            if retry_at is not None:
                self._quota_until[key] = retry_at
                emit_stats(
                    self._stats_hook,
                    CallAttemptEvent(
                        provider=provider_name,
                        model=route.model,
                        agent_type=agent_type,
                        status="quota_exhausted",
                        latency_ms=latency_ms,
                        error_type=error.error_type,
                        quota_until=retry_at,
                    ),
                )
                logger.warning(
                    "%s daily quota exhausted - switching model (next try after %s)",
                    key,
                    datetime.fromtimestamp(retry_at, tz=timezone.utc).isoformat(),
                )
                continue

            if error.status_code in (403, 404):
                self._quota_until[key] = time.time() + provider.unavailable_cooldown_s
                emit_stats(
                    self._stats_hook,
                    CallAttemptEvent(
                        provider=provider_name,
                        model=route.model,
                        agent_type=agent_type,
                        status="failed",
                        latency_ms=latency_ms,
                        error_type=error.error_type,
                    ),
                )
                logger.warning(
                    "%s permanently unavailable - skipping %.0fmin",
                    key,
                    provider.unavailable_cooldown_s / 60,
                )
                continue

            if self._is_provider_down(error):
                down_this_call.add(provider_name)
                self._provider_down_until[provider_name] = (
                    time.time() + provider.provider_cooldown_s
                )
                emit_stats(
                    self._stats_hook,
                    CallAttemptEvent(
                        provider=provider_name,
                        model=route.model,
                        agent_type=agent_type,
                        status="failed",
                        latency_ms=latency_ms,
                        error_type=error.error_type,
                    ),
                )
                logger.warning(
                    "Provider '%s' unavailable (%s) via %s - skipping its "
                    "remaining models, re-probe after %.0fs",
                    provider_name,
                    error.error_type,
                    key,
                    provider.provider_cooldown_s,
                )
                continue

            self._quota_until[key] = time.time() + provider.terminal_cooldown_s
            emit_stats(
                self._stats_hook,
                CallAttemptEvent(
                    provider=provider_name,
                    model=route.model,
                    agent_type=agent_type,
                    status="failed",
                    latency_ms=latency_ms,
                    error_type=error.error_type,
                ),
            )
            logger.info(
                "%s failed after retries - cooling down %.0fmin",
                key,
                provider.terminal_cooldown_s / 60,
            )
            continue

        if last_error is not None:
            logger.error("All %d model route(s) failed", len(candidates))
            return CallResult(ok=False, error=last_error)
        logger.error("No model route was attempted or configured")
        return CallResult(
            ok=False,
            error=CallError(
                error_type="AllModelsExhausted",
                error="No model route available (empty list or all routes skipped)",
            ),
        )

    async def ping(self) -> PingResult:
        """Test connectivity with a minimal request.

        Walks the global model priority list (same order as complete, skipping
        provider-down and quota-exhausted routes) - the first route that answers
        is healthy. Bypasses limiting to give immediate feedback. Read-only:
        never writes cooldown state.
        """
        if not self.providers:
            return PingResult(ok=False, error="No providers configured")

        now = time.time()
        errors: list[str] = []
        for route in self.models:
            key = f"{route.provider}:{route.model}"
            if self._provider_down_until.get(route.provider, 0.0) > now:
                errors.append(f"{key}: provider unavailable")
                continue
            if self._quota_until.get(key, 0.0) > now:
                errors.append(f"{key}: quota exhausted")
                continue
            provider = self._by_name[route.provider]
            start = time.time()
            try:
                client = await self._get_client(provider)
                response = await client.chat.completions.create(
                    model=route.model,
                    messages=[{"role": "user", "content": "Respond with OK"}],
                    max_tokens=3,
                    temperature=0.0,
                    timeout=max(60.0, provider.timeout * 0.5),
                )
                # strict source parity: no `or ""` fallback - a None content
                # raises AttributeError here, is caught below, and the walk
                # counts this model as a failed probe
                content = response.choices[0].message.content
                latency_ms = (time.time() - start) * 1000
                return PingResult(
                    ok=True,
                    provider=route.provider,
                    model=route.model,
                    latency_ms=round(latency_ms, 0),
                    response=content.strip(),
                )
            except Exception as e:
                errors.append(f"{key}: {type(e).__name__}")
                continue

        return PingResult(ok=False, error="; ".join(errors[:6]) or "no model answered")

    def reset_cooldowns(self) -> None:
        """Clear all in-memory cooldown windows (per-model and per-provider)."""
        self._quota_until.clear()
        self._provider_down_until.clear()

    def validate(self) -> list[str]:
        """Cheap no-network configuration preflight; empty list = no problems.

        Pass 1 walks providers in config order (API key env resolution; a
        referenced http/socks5 transport resolving a non-empty URL). Pass 2
        walks ALL registered transports in config order (known type; 'direct'
        carries no url fields; http/socks5 carry exactly one of url/url_env —
        the ctor does not re-validate transport shape, so hand-built configs
        are caught here). Reads the environment but never writes it, builds no
        clients, touches no network. Constructor-raised concerns (blank or
        duplicate names, unknown transport references, malformed/duplicate
        model routes, a route referencing an unknown provider) raise before
        this can run and are out of scope. An empty model-route list is NOT a
        preflight problem: with providers but no routes, ``complete()`` simply
        returns ``AllModelsExhausted``.
        """
        problems: list[str] = []
        seen: set[str] = set()

        def add(msg: str) -> None:
            if msg not in seen:
                seen.add(msg)
                problems.append(msg)

        for provider in self.providers:
            if not provider.get_api_key():
                add(
                    f"provider '{provider.name}': environment variable "
                    f"'{provider.api_key_env}' is not set"
                )
            transport = (
                self._transports[provider.transport]
                if provider.transport is not None
                else None
            )
            if (
                transport is not None
                and transport.type in ("http", "socks5")
                and not transport.get_url()
            ):
                # keyed on the transport, not the provider: a transport shared
                # by several providers reports its problem once (first pass)
                if transport.url_env:
                    add(
                        f"transport '{transport.name}': environment variable "
                        f"'{transport.url_env}' is not set"
                    )
                else:
                    add(f"transport '{transport.name}': no usable URL")

        for transport in self._transports.values():
            if transport.type not in ("direct", "http", "socks5"):
                add(f"transport '{transport.name}': unknown type '{transport.type}'")
            elif transport.type == "direct":
                if transport.url or transport.url_env:
                    add(
                        f"transport '{transport.name}': type 'direct' must not "
                        f"set url or url_env"
                    )
            else:
                has_url, has_env = bool(transport.url), bool(transport.url_env)
                if has_url and has_env:
                    add(
                        f"transport '{transport.name}': exactly one of "
                        f"url/url_env required, got both"
                    )
                elif not has_url and not has_env:
                    add(
                        f"transport '{transport.name}': exactly one of "
                        f"url/url_env required, got neither"
                    )
        return problems

    async def aclose(self) -> None:
        """Close all cached clients. Per-client failures are swallowed with a warning."""
        for name, client in self._clients.items():
            try:
                await client.close()
            except Exception:
                logger.warning(
                    "Failed to close client for provider '%s'", name, exc_info=True
                )
        for name, http_client in self._http_clients.items():
            try:
                await http_client.aclose()
            except Exception:
                logger.warning(
                    "Failed to close HTTP client for provider '%s'", name, exc_info=True
                )
        self._clients.clear()
        self._http_clients.clear()

    @property
    def time_since_last_call(self) -> float:
        """Seconds elapsed since the last call across all rate limiters."""
        rate_limiters = [
            rl for rl in self._limiters.values() if isinstance(rl, AsyncRateLimiter)
        ]
        if not rate_limiters:
            return 0.0
        return max(rl.time_since_last_call for rl in rate_limiters)

    @property
    def is_ready(self) -> bool:
        """True if any rate limiter is ready (semaphores are always ready)."""
        rate_limiters = [
            rl for rl in self._limiters.values() if isinstance(rl, AsyncRateLimiter)
        ]
        if not rate_limiters:
            return True  # Semaphores are always "ready" (they just queue)
        return any(rl.is_ready for rl in rate_limiters)
