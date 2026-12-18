"""Model-priority and quota-semantics tests for LLMGate (B1-B7, B11, B12, B14, B31, B34, B35).

Covers: quota-retry-delay parsing, the global ordered ``provider:model`` walk
(quota-exhausted routes skipped until their window expires), explicit model
overrides, dead-catalog (403/404) and terminal-failure cooldowns, announced vs
unannounced 429 decision path (error sites 1-2), provider-down short-circuit on
connection errors / 5xx with per-provider cooldown recovery, limiter scope
across the retry ladder, and ping()'s global walk. Also the configurable
cooldown windows, zero-cooldown re-probe semantics, reset_cooldowns(), and
per-route ``reasoning_effort`` application (map / explicit override /
explicit ``None`` opt-out / ping exclusion).
"""

import asyncio
import itertools
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from llm_gate.config import ProviderConfig
from llm_gate.gate import LLMGate
from llm_gate.rate_limiter import AsyncRateLimiter

MESSAGES = [{"role": "user", "content": "hi"}]

# Google free-tier shaped 429 body: a retry window announced in seconds
ANNOUNCED_429 = "429 quota exceeded: 'retryDelay': '39064s'"


def _models_called(client: Any) -> list[str]:
    """Model names in call order, from the faked client's create mock."""
    return [c.kwargs["model"] for c in client.chat.completions.create.call_args_list]


def _none_content_response() -> SimpleNamespace:
    """A response whose single choice carries content=None (strict ping parity)."""
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None))])


def _routes(provider: str, models: tuple[str, ...]) -> list[str]:
    return [f"{provider}:{m}" for m in models]


def _google_gate(
    make_provider: Callable[..., ProviderConfig],
    fake_client: Callable[..., SimpleNamespace],
    *,
    stats_hook: Any = None,
    models: tuple[str, ...] = ("primary", "second", "third"),
    **provider_kwargs: Any,
) -> tuple[LLMGate, Any]:
    """Gate with one "google" provider and an explicit priority ladder."""
    provider_kwargs.setdefault("max_retries", 0)
    provider = make_provider("google", **provider_kwargs)
    gate = LLMGate(
        providers=[provider],
        models=_routes("google", models),
        stats_hook=stats_hook,
    )
    client = fake_client("ok")
    gate._clients["google"] = client
    return gate, client


class _AcquireSpyRateLimiter(AsyncRateLimiter):
    """AsyncRateLimiter that counts context-manager acquisitions."""

    def __init__(self) -> None:
        super().__init__(min_interval=0.0)
        self.acquire_count = 0

    async def __aenter__(self) -> AsyncRateLimiter:
        self.acquire_count += 1
        return await super().__aenter__()


# ---------------------------------------------------------------------------
# quota retry-delay parsing (B14)
# ---------------------------------------------------------------------------

def test_parse_retry_delay_google_seconds():
    assert LLMGate._parse_quota_retry_delay("429 ... 'retryDelay': '39064s' ...") == 39064.0
    # zero-window pins: 0.0 is FALSY and routes to the unannounced-429 branch
    # (a zero delay is no usable window) - documented intent, prevents a silent
    # "fix" to `is not None` semantics
    assert LLMGate._parse_quota_retry_delay("'retryDelay': '0s'") == 0.0
    assert LLMGate._parse_quota_retry_delay("'retryDelay': 'PT'") == 0.0


def test_parse_retry_delay_iso_duration():
    msg = "429 ... 'retryDelay': 'PT10H51M' ..."
    assert LLMGate._parse_quota_retry_delay(msg) == 10 * 3600 + 51 * 60


def test_parse_retry_delay_absent_returns_none():
    assert LLMGate._parse_quota_retry_delay("429 upstream busy, retry shortly") is None


def test_parse_retry_delay_decimal_seconds():
    assert LLMGate._parse_quota_retry_delay("'retryDelay': '12.5s'") == 12.5


# ---------------------------------------------------------------------------
# quota semantics: announced vs unannounced 429, dead catalog, terminal cooldown
# ---------------------------------------------------------------------------

async def test_unannounced_429_gets_default_quota_skip(make_provider, fake_client, openai_error):
    """A 429 WITHOUT a parseable retry window classifies as a quota skip of 1h
    instead of falling to the generic 30-min re-probe cooldown."""
    provider = make_provider("google", max_retries=2)
    gate = LLMGate(providers=[provider])
    client = fake_client("ok")
    client.chat.completions.create.side_effect = openai_error(
        429, "429 upstream rate limited, no window announced"
    )
    gate._clients["google"] = client

    result = await gate._execute_call(provider, client, {"model": "primary"}, "test")

    assert result.ok is False
    assert result.error is not None
    assert result.error.error_type == "RateLimitError"  # error site 2
    assert result.error.status_code == 429
    now = time.time()
    assert result.error.quota_retry_at is not None
    assert now < result.error.quota_retry_at <= now + 3605
    assert client.chat.completions.create.await_count == 1  # no retry ladder


async def test_announced_429_quota_skip_full_path(make_provider, fake_client, openai_error):
    """A 429 announcing >= 900s aborts the retry ladder immediately (ONE create
    call despite retryable RateLimitError and max_retries=2), quota-cools the
    model, and the walk switches to the next route."""
    stats = Mock()
    gate, client = _google_gate(
        make_provider,
        fake_client,
        stats_hook=stats,
        max_retries=2,
    )
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [openai_error(429, ANNOUNCED_429), good]

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.model == "second"
    assert _models_called(client) == ["primary", "second"]  # single attempt on primary
    event = stats.record_attempt.call_args_list[0].args[0]
    assert event.status == "quota_exhausted"
    assert event.error_type == "QuotaExhausted"  # error site 1
    now = time.time()
    assert event.quota_until is not None
    assert now + 39000 < event.quota_until <= now + 39200
    assert now + 39000 < gate._quota_until["google:primary"] <= now + 39200


async def test_announced_429_below_threshold_retries_normally(
    make_provider, fake_client, openai_error
):
    """A 429 announcing < 900s is NOT a quota skip: the normal retry ladder runs
    (3 attempts with max_retries=2), then the walk falls back to the next route."""
    gate, client = _google_gate(
        make_provider, fake_client,
        max_retries=2, initial_retry_delay=0.05,
    )
    below = openai_error(429, "429 quota exceeded: 'retryDelay': '800s'")
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [below, below, below, good]

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.model == "second"
    assert _models_called(client) == ["primary", "primary", "primary", "second"]
    assert gate._quota_until["google:primary"] > time.time() + 25 * 60  # generic 30min


async def test_dead_catalog_entry_skipped_for_hours(make_provider, fake_client, openai_error):
    for status in (403, 404):
        gate, client = _google_gate(make_provider, fake_client)
        good = client.chat.completions.create.return_value
        client.chat.completions.create.side_effect = [
            openai_error(status, "model not found"), good, good,
        ]

        first = await gate.complete(messages=MESSAGES, temperature=0.0)
        assert first.ok is True
        assert _models_called(client) == ["primary", "second"]
        assert gate._quota_until["google:primary"] > time.time() + 5 * 3600

        await gate.complete(messages=MESSAGES, temperature=0.0)
        assert _models_called(client) == ["primary", "second", "second"]  # not re-probed


async def test_terminal_failure_cools_model_down_30min(make_provider, fake_client, timeout_error):
    gate, client = _google_gate(make_provider, fake_client)
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [timeout_error(), good, good]

    first = await gate.complete(messages=MESSAGES, temperature=0.0)
    assert first.ok is True
    assert _models_called(client) == ["primary", "second"]
    assert gate._quota_until["google:primary"] > time.time() + 25 * 60

    await gate.complete(messages=MESSAGES, temperature=0.0)
    assert _models_called(client) == ["primary", "second", "second"]  # cooled down


# ---------------------------------------------------------------------------
# configurable cooldown windows + zero-cooldown re-probe + reset (B31)
# ---------------------------------------------------------------------------

async def test_custom_terminal_cooldown_field_used(make_provider, fake_client, timeout_error):
    gate, client = _google_gate(make_provider, fake_client, terminal_cooldown_s=120.0)
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [timeout_error(), good, good]

    first = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert first.ok is True
    assert _models_called(client) == ["primary", "second"]
    now = time.time()
    assert now < gate._quota_until["google:primary"] <= now + 125


async def test_custom_unavailable_cooldown_field_used(make_provider, fake_client, openai_error):
    for status in (403, 404):
        gate, client = _google_gate(
            make_provider, fake_client, unavailable_cooldown_s=600.0
        )
        good = client.chat.completions.create.return_value
        client.chat.completions.create.side_effect = [
            openai_error(status, "model not found"), good,
        ]

        result = await gate.complete(messages=MESSAGES, temperature=0.0)

        assert result.ok is True
        assert _models_called(client) == ["primary", "second"]
        now = time.time()
        assert now < gate._quota_until["google:primary"] <= now + 605


async def test_custom_unannounced_rate_limit_cooldown_field_used(
    make_provider, fake_client, openai_error
):
    provider = make_provider(
        "google", max_retries=2, unannounced_rate_limit_cooldown_s=300.0
    )
    gate = LLMGate(providers=[provider], models=["google:m1"])
    client = fake_client("ok")
    client.chat.completions.create.side_effect = openai_error(
        429, "429 upstream rate limited, no window announced"
    )
    gate._clients["google"] = client

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is False
    assert result.error is not None
    assert result.error.error_type == "RateLimitError"
    now = time.time()
    assert result.error.quota_retry_at is not None
    assert now < result.error.quota_retry_at <= now + 305
    assert now < gate._quota_until["google:m1"] <= now + 305


async def test_honour_announced_quota_false_runs_normal_ladder(
    make_provider, fake_client, openai_error
):
    gate, client = _google_gate(
        make_provider,
        fake_client,
        models=("primary", "second"),
        max_retries=2,
        initial_retry_delay=0.03,
        honour_announced_quota=False,
    )
    client.chat.completions.create.side_effect = openai_error(429, ANNOUNCED_429)

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is False
    assert result.error is not None
    # normal ladder ran on BOTH routes: 3 attempts each, no skip state
    assert _models_called(client) == ["primary"] * 3 + ["second"] * 3
    assert result.error.quota_retry_at is None
    now = time.time()
    assert gate._quota_until  # generic terminal cooldown WAS written
    for until in gate._quota_until.values():
        # terminal-sized cooldown, never the ~39000 s announced window
        assert until <= now + 2000


async def test_zero_cooldown_retried_on_next_complete(
    make_provider, fake_client, openai_error, timeout_error
):
    # Deterministic wall clock: WSL2 realtime can step BACKWARD under load,
    # which would make the zero-length cooldown window look still active and
    # turn this assertion into an environment flake. Gate cooldowns use
    # time.time() on purpose (absolute windows), so the test feeds a strictly
    # increasing fake clock instead of touching production behavior.
    clock = Mock()
    clock.time.side_effect = itertools.count(start=1_000_000.0, step=1.0)
    cases = [
        ("terminal", dict(terminal_cooldown_s=0.0), lambda: timeout_error()),
        ("unavailable", dict(unavailable_cooldown_s=0.0), lambda: openai_error(404, "gone")),
    ]
    with patch("llm_gate.gate.time", clock):
        for _label, provider_kwargs, failure in cases:
            gate, client = _google_gate(
                make_provider, fake_client, models=("primary", "second"), **provider_kwargs
            )
            good = client.chat.completions.create.return_value
            client.chat.completions.create.side_effect = [
                failure(), good, failure(), good,
            ]

            first = await gate.complete(messages=MESSAGES, temperature=0.0)
            assert first.ok is True
            assert _models_called(client) == ["primary", "second"]  # walk moved on

            # second call re-probes PRIMARY first: the zero cooldown did not skip it
            second = await gate.complete(messages=MESSAGES, temperature=0.0)
            assert second.ok is True
            assert second.model == "second"
            assert _models_called(client) == ["primary", "second", "primary", "second"]


async def test_reset_cooldowns_clears_quota_and_provider_down(
    make_provider, fake_client
):
    gate, _client = _google_gate(make_provider, fake_client)
    gate._quota_until["google:primary"] = time.time() + 3600
    gate._provider_down_until["google"] = time.time() + 3600

    gate.reset_cooldowns()

    assert gate._quota_until == {}
    assert gate._provider_down_until == {}


# ---------------------------------------------------------------------------
# global priority ladder: order, no affinity, overrides
# ---------------------------------------------------------------------------

async def test_global_priority_walks_models_in_list_order(
    make_provider, fake_client
):
    p1 = make_provider("p1", max_retries=0)
    p2 = make_provider("p2", max_retries=0)
    gate = LLMGate(providers=[p1, p2], models=["p1:a", "p2:b", "p1:c"])
    c1 = fake_client("ok")
    c2 = fake_client("ok")
    good = c1.chat.completions.create.return_value
    c1.chat.completions.create.side_effect = [Exception("a failed"), good]
    c2.chat.completions.create.side_effect = Exception("b failed")
    gate._clients["p1"] = c1
    gate._clients["p2"] = c2

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.provider == "p1"
    assert result.model == "c"
    assert _models_called(c1) == ["a", "c"]
    assert _models_called(c2) == ["b"]


async def test_first_model_success_short_circuits_walk(make_provider, fake_client):
    p1 = make_provider("p1")
    p2 = make_provider("p2")
    gate = LLMGate(providers=[p1, p2], models=["p1:a", "p2:b"])
    c1 = fake_client("from-p1")
    c2 = fake_client("from-p2")
    gate._clients["p1"] = c1
    gate._clients["p2"] = c2

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.model == "a"
    assert c1.chat.completions.create.await_count == 1
    assert c2.chat.completions.create.await_count == 0


async def test_no_affinity_last_good_not_promoted(make_provider, fake_client):
    """A later-route success never changes the next call's order."""
    p1 = make_provider("p1", max_retries=0, terminal_cooldown_s=0.0)
    gate = LLMGate(providers=[p1], models=["p1:a", "p1:b"])
    client = fake_client("ok")
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [
        Exception("a failed"), good, Exception("a failed"), good,
    ]
    gate._clients["p1"] = client

    first = await gate.complete(messages=MESSAGES, temperature=0.0)
    second = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert first.model == "b"
    assert second.model == "b"
    # priority order held: "a" is always probed before "b"
    assert _models_called(client) == ["a", "b", "a", "b"]


async def test_quota_exhaustion_switches_to_next_model(make_provider, fake_client, openai_error):
    gate, client = _google_gate(make_provider, fake_client)
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [openai_error(429, ANNOUNCED_429), good]

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.content == "ok"
    assert _models_called(client) == ["primary", "second"]
    now = time.time()
    assert now < gate._quota_until["google:primary"] <= now + 39069


async def test_skipped_quota_model_not_called_again(make_provider, fake_client):
    gate, client = _google_gate(make_provider, fake_client)
    gate._quota_until["google:primary"] = time.time() + 3600

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert _models_called(client) == ["second"]  # primary skipped: window active


async def test_explicit_model_override_filters_routes(make_provider, fake_client):
    gate, client = _google_gate(make_provider, fake_client)

    result = await gate.complete(messages=MESSAGES, temperature=0.0, model="third")

    assert result.ok is True
    assert _models_called(client) == ["third"]


async def test_override_with_unlisted_model_returns_exhausted(
    make_provider, fake_client
):
    gate, client = _google_gate(make_provider, fake_client)

    result = await gate.complete(messages=MESSAGES, temperature=0.0, model="ghost")

    assert result.ok is False
    assert result.error is not None
    assert result.error.error_type == "AllModelsExhausted"
    assert client.chat.completions.create.await_count == 0


async def test_override_filters_global_list_preserving_order(
    make_provider, fake_client
):
    p1 = make_provider("p1", max_retries=0)
    p2 = make_provider("p2", max_retries=0)
    gate = LLMGate(providers=[p1, p2], models=["p1:a", "p2:a", "p1:b"])
    c1 = fake_client("ok")
    c2 = fake_client("ok")
    c1.chat.completions.create.side_effect = Exception("p1 down")
    good = c2.chat.completions.create.return_value
    c2.chat.completions.create.side_effect = [good]
    gate._clients["p1"] = c1
    gate._clients["p2"] = c2

    result = await gate.complete(messages=MESSAGES, temperature=0.0, model="a")

    assert result.ok is True
    assert result.provider == "p2"
    assert result.model == "a"
    assert _models_called(c1) == ["a"]
    assert _models_called(c2) == ["a"]


async def test_all_models_failed_returns_error(make_provider, fake_client):
    gate, client = _google_gate(make_provider, fake_client)
    client.chat.completions.create.side_effect = Exception("boom")

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is False
    assert result.error is not None
    assert result.error.error_type == "Exception"
    assert _models_called(client) == ["primary", "second", "third"]


async def test_all_models_cooled_returns_all_models_exhausted(make_provider, fake_client):
    gate, client = _google_gate(make_provider, fake_client)
    client.chat.completions.create.side_effect = AssertionError(
        "quota-skipped models must not be executed"
    )
    for m in ("primary", "second", "third"):
        gate._quota_until[f"google:{m}"] = time.time() + 3600

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is False
    assert result.error is not None
    assert result.error.error_type == "AllModelsExhausted"
    assert result.error.provider is None  # synthesized: no attempt carried a provider
    assert client.chat.completions.create.await_count == 0


async def test_winning_provider_and_model_reported(make_provider, fake_client):
    gate, client = _google_gate(make_provider, fake_client)
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [Exception("x"), good]

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.provider == "google"
    assert result.model == "second"


async def test_pinned_model_cooldown_still_skips(make_provider, fake_client):
    gate, client = _google_gate(
        make_provider, fake_client, models=("primary", "second")
    )
    gate._quota_until["google:primary"] = time.time() + 3600

    result = await gate.complete(messages=MESSAGES, temperature=0.0, model="primary")

    assert result.ok is False
    assert result.error is not None
    assert result.error.error_type == "AllModelsExhausted"
    assert client.chat.completions.create.await_count == 0


async def test_cooldown_key_is_provider_and_model(make_provider, fake_client):
    p1 = make_provider("p1", max_retries=0)
    p2 = make_provider("p2", max_retries=0)
    gate = LLMGate(providers=[p1, p2], models=["p1:shared", "p2:shared"])
    c1 = fake_client("from-p1")
    c2 = fake_client("from-p2")
    gate._clients["p1"] = c1
    gate._clients["p2"] = c2
    gate._quota_until["p1:shared"] = time.time() + 3600

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.provider == "p2"
    assert c1.chat.completions.create.await_count == 0
    assert c2.chat.completions.create.await_count == 1


# ---------------------------------------------------------------------------
# provider-down short-circuit + recovery (B34)
# ---------------------------------------------------------------------------

async def test_connection_error_skips_remaining_provider_routes_this_call(
    make_provider, fake_client, conn_error
):
    p1 = make_provider("p1", max_retries=0)
    p2 = make_provider("p2", max_retries=0)
    gate = LLMGate(providers=[p1, p2], models=["p1:a", "p1:b", "p2:c"])
    c1 = fake_client("ok")
    c2 = fake_client("ok")
    c1.chat.completions.create.side_effect = conn_error()
    gate._clients["p1"] = c1
    gate._clients["p2"] = c2

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.provider == "p2"
    assert _models_called(c1) == ["a"]  # "b" skipped: provider is down
    assert gate._provider_down_until["p1"] > time.time()


async def test_five_xx_marks_provider_down(make_provider, fake_client, openai_error):
    for status in (500, 502, 503):
        p1 = make_provider("p1", max_retries=0)
        gate = LLMGate(providers=[p1], models=["p1:a", "p1:b"])
        client = fake_client("ok")
        client.chat.completions.create.side_effect = openai_error(status)
        gate._clients["p1"] = client

        result = await gate.complete(messages=MESSAGES, temperature=0.0)

        assert result.ok is False
        assert result.error is not None
        assert result.error.error_type == "InternalServerError"
        assert _models_called(client) == ["a"]  # "b" skipped after the 5xx
        assert gate._quota_until == {}  # no per-model cooldown on provider-down
        assert gate._provider_down_until["p1"] > time.time()


async def test_interleaved_provider_down_skips_scattered_routes(
    make_provider, fake_client, conn_error
):
    p1 = make_provider("p1", max_retries=0)
    p2 = make_provider("p2", max_retries=0)
    gate = LLMGate(
        providers=[p1, p2], models=["p1:a", "p2:x", "p1:b", "p2:y"]
    )
    c1 = fake_client("ok")
    c2 = fake_client("ok")
    c1.chat.completions.create.side_effect = conn_error()
    good = c2.chat.completions.create.return_value
    c2.chat.completions.create.side_effect = [Exception("x failed"), good]
    gate._clients["p1"] = c1
    gate._clients["p2"] = c2

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.provider == "p2"
    assert result.model == "y"
    assert _models_called(c1) == ["a"]  # scattered "b" skipped
    assert _models_called(c2) == ["x", "y"]


async def test_provider_down_cooldown_recovers_next_call(
    make_provider, fake_client, conn_error
):
    p1 = make_provider("p1", max_retries=0)
    p2 = make_provider("p2", max_retries=0)
    gate = LLMGate(providers=[p1, p2], models=["p1:a", "p2:b"])
    c1 = fake_client("ok")
    c2 = fake_client("ok")
    c1.chat.completions.create.side_effect = conn_error()
    gate._clients["p1"] = c1
    gate._clients["p2"] = c2

    first = await gate.complete(messages=MESSAGES, temperature=0.0)
    assert first.provider == "p2"
    assert gate._provider_down_until["p1"] > time.time()

    # rewind the window: the provider is probed again and wins
    gate._provider_down_until["p1"] = 0.0
    c1.chat.completions.create.side_effect = None
    second = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert second.ok is True
    assert second.provider == "p1"
    assert second.model == "a"


async def test_zero_provider_cooldown_skips_only_within_call(
    make_provider, fake_client, conn_error
):
    """provider_cooldown_s=0 expires instantly; down_this_call must still skip."""
    p1 = make_provider("p1", max_retries=0, provider_cooldown_s=0.0)
    gate = LLMGate(providers=[p1], models=["p1:a", "p1:b"])
    client = fake_client("ok")
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [conn_error(), good]
    gate._clients["p1"] = client

    first = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert first.ok is False
    assert first.error is not None
    assert first.error.error_type == "APIConnectionError"
    assert _models_called(client) == ["a"]  # "b" skipped in the same call
    assert gate._provider_down_until["p1"] <= time.time()

    # next call re-probes the provider (window expired) and succeeds
    client.chat.completions.create.side_effect = None
    second = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert second.ok is True
    assert second.model == "a"
    assert _models_called(client) == ["a", "a"]


async def test_apitimeout_is_per_model_not_provider_down(
    make_provider, fake_client, timeout_error
):
    p1 = make_provider("p1", max_retries=0)
    gate = LLMGate(providers=[p1], models=["p1:a", "p1:b"])
    client = fake_client("ok")
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [timeout_error(), good]
    gate._clients["p1"] = client

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.model == "b"  # the provider is NOT marked down
    assert gate._provider_down_until == {}
    assert gate._quota_until["p1:a"] > time.time()


async def test_five_xx_aborts_provider_but_other_providers_continue(
    make_provider, fake_client, openai_error
):
    p1 = make_provider("p1", max_retries=0)
    p2 = make_provider("p2", max_retries=0)
    gate = LLMGate(providers=[p1, p2], models=["p1:a", "p2:b"])
    c1 = fake_client("ok")
    c2 = fake_client("ok")
    c1.chat.completions.create.side_effect = openai_error(500)
    gate._clients["p1"] = c1
    gate._clients["p2"] = c2

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.provider == "p2"
    assert gate._provider_down_until["p1"] > time.time()


async def test_provider_init_error_skips_provider_routes_this_call(
    make_provider, fake_client, monkeypatch
):
    p1 = make_provider("p1")
    p2 = make_provider("p2")
    monkeypatch.delenv("P1_API_KEY", raising=False)
    gate = LLMGate(
        providers=[p1, p2], models=["p1:a", "p1:b", "p2:c"]
    )
    gate._clients["p2"] = fake_client("ok")
    calls: list[str] = []
    original = gate._get_client

    async def spy(provider: ProviderConfig) -> Any:
        calls.append(provider.name)
        return await original(provider)

    gate._get_client = spy  # type: ignore[method-assign]

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is True
    assert result.provider == "p2"
    assert calls == ["p1", "p2"]  # p1 probed once, both its routes skipped
    assert gate._provider_down_until == {}  # env may heal: no timed window


async def test_empty_models_returns_all_models_exhausted(make_provider):
    gate = LLMGate(providers=[make_provider("p1")], models=[])

    result = await gate.complete(messages=MESSAGES, temperature=0.0)

    assert result.ok is False
    assert result.error is not None
    assert result.error.error_type == "AllModelsExhausted"
    assert result.error.provider is None


def test_providers_without_models_warns(make_provider, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="llm_gate.gate"):
        LLMGate(providers=[make_provider("p1")])

    assert "no model routes" in caplog.text


# ---------------------------------------------------------------------------
# limiter scope across the retry ladder (B11)
# ---------------------------------------------------------------------------

class TestLimiterScope:
    async def test_limiter_acquired_once_per_model_attempt(
        self, make_provider, fake_client, conn_error
    ):
        provider = make_provider("p1", max_retries=2, initial_retry_delay=0.05)
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        spy = _AcquireSpyRateLimiter()
        gate._limiters["p1"] = spy
        client = fake_client("ok")
        good = client.chat.completions.create.return_value
        client.chat.completions.create.side_effect = [conn_error(), conn_error(), good]
        gate._clients["p1"] = client

        result = await gate.complete(messages=MESSAGES, temperature=0.3)

        assert result.ok is True
        assert client.chat.completions.create.await_count == 3  # full retry ladder
        assert spy.acquire_count == 1  # limiter held across the WHOLE ladder

    async def test_semaphore_slot_held_across_whole_ladder(
        self, make_provider, response_ns, conn_error
    ):
        provider = make_provider(
            "p1", max_concurrent=1, max_retries=2, initial_retry_delay=0.03
        )
        gate = LLMGate(providers=[provider], models=["p1:m1"])
        tags: list[str] = []
        counts = {"A": 0, "B": 0}

        async def tagged_create(**kwargs: Any) -> Any:
            tag = kwargs["messages"][0]["content"]
            counts[tag] += 1
            tags.append(tag)
            await asyncio.sleep(0.02)
            if tag == "A" and counts["A"] <= 2:
                raise conn_error()
            return response_ns("ok")

        client = SimpleNamespace(
            chat=SimpleNamespace(
                completions=SimpleNamespace(create=AsyncMock(side_effect=tagged_create))
            )
        )
        gate._clients["p1"] = client

        msg_a = [{"role": "user", "content": "A"}]
        msg_b = [{"role": "user", "content": "B"}]
        results = await asyncio.gather(
            gate.complete(messages=msg_a, temperature=0.3),
            gate.complete(messages=msg_b, temperature=0.3),
        )

        assert all(r.ok for r in results)
        assert tags == ["A", "A", "A", "B"]  # B waited for A's whole ladder


# ---------------------------------------------------------------------------
# ping() walks the global priority list (B12)
# ---------------------------------------------------------------------------

class TestPingChain:
    async def test_ping_full_chain_first_wins(self, make_provider, fake_client):
        p1 = make_provider("p1", max_retries=0)
        p2 = make_provider("p2", max_retries=0)
        gate = LLMGate(
            providers=[p1, p2], models=["p1:m1", "p1:m2", "p2:m1"]
        )
        c1 = fake_client("OK")
        c1.chat.completions.create.side_effect = [
            _none_content_response(),
            RuntimeError("m2 down"),
        ]
        c2 = fake_client("OK")
        gate._clients["p1"] = c1
        gate._clients["p2"] = c2

        result = await gate.ping()

        assert result.ok is True
        assert result.provider == "p2"
        assert result.model == "m1"
        # content=None counts as a FAILED probe (strict source parity: no `or ""`
        # fallback) - the walk continued past p1:m1, p1:m2 raised, p2 answered
        assert c1.chat.completions.create.await_count == 2
        assert c2.chat.completions.create.await_count == 1

    async def test_ping_reports_cooled_models_in_error(self, make_provider, fake_client):
        provider = make_provider("p1", max_retries=0)
        gate = LLMGate(providers=[provider], models=["p1:m1", "p1:m2"])
        client = fake_client("OK")
        gate._clients["p1"] = client
        for m in ("m1", "m2"):
            gate._quota_until[f"p1:{m}"] = time.time() + 3600

        result = await gate.ping()

        assert result.ok is False
        assert result.error is not None
        assert "p1:m1: quota exhausted" in result.error
        assert "p1:m2: quota exhausted" in result.error
        assert client.chat.completions.create.await_count == 0

    async def test_ping_skips_provider_down_routes(self, make_provider, fake_client):
        p1 = make_provider("p1", max_retries=0)
        p2 = make_provider("p2", max_retries=0)
        gate = LLMGate(providers=[p1, p2], models=["p1:m1", "p2:m1"])
        c1 = fake_client("OK")
        c2 = fake_client("OK")
        gate._clients["p1"] = c1
        gate._clients["p2"] = c2
        gate._provider_down_until["p1"] = time.time() + 3600

        result = await gate.ping()

        assert result.ok is True
        assert result.provider == "p2"
        assert c1.chat.completions.create.await_count == 0

        # every route skipped -> the report names the provider-down window
        gate._provider_down_until["p2"] = time.time() + 3600
        result_all = await gate.ping()

        assert result_all.ok is False
        assert result_all.error is not None
        assert "p1:m1: provider unavailable" in result_all.error

    async def test_ping_error_joins_first_six(self, make_provider, fake_client):
        provider = make_provider("p1", max_retries=0)
        models = ["p1:m1", *[f"p1:m{i}" for i in range(2, 9)]]
        gate = LLMGate(providers=[provider], models=models)
        client = fake_client("OK")
        client.chat.completions.create.side_effect = RuntimeError("down")
        gate._clients["p1"] = client

        result = await gate.ping()

        assert result.ok is False
        assert result.error is not None
        entries = result.error.split("; ")
        assert len(entries) == 6  # report capped at six joined entries
        assert client.chat.completions.create.await_count == 8  # walk itself uncapped
        assert "m7" not in result.error
        assert "m8" not in result.error

    async def test_ping_bypasses_limiters(self, make_provider, fake_client):
        gate = LLMGate(
            providers=[make_provider("p1"), make_provider("p2")],
            models=["p1:m1", "p2:m1"],
        )
        spy1 = _AcquireSpyRateLimiter()
        spy2 = _AcquireSpyRateLimiter()
        gate._limiters["p1"] = spy1
        gate._limiters["p2"] = spy2
        c1 = fake_client("OK")
        c1.chat.completions.create.side_effect = RuntimeError("p1 down")
        c2 = fake_client("OK")
        gate._clients["p1"] = c1
        gate._clients["p2"] = c2

        result = await gate.ping()

        assert result.ok is True
        assert result.provider == "p2"
        assert spy1.acquire_count == 0
        assert spy2.acquire_count == 0

    async def test_ping_uses_minimal_params(self, make_provider, fake_client):
        provider = make_provider("p1", timeout=160.0, max_retries=0)
        gate = LLMGate(
            providers=[provider],
            models=["p1:m1"],
            reasoning_effort_by_model={"m1": "low"},
        )
        client = fake_client("OK")
        gate._clients["p1"] = client

        result = await gate.ping()

        assert result.ok is True
        kwargs = client.chat.completions.create.call_args.kwargs
        assert "reasoning_effort" not in kwargs
        assert kwargs["max_tokens"] == 3
        assert kwargs["temperature"] == 0.0
        assert kwargs["timeout"] == 80.0  # max(60, 160 * 0.5)
        assert kwargs["messages"] == [{"role": "user", "content": "Respond with OK"}]


# ---------------------------------------------------------------------------
# Per-model reasoning effort (B35)
# ---------------------------------------------------------------------------


async def test_mapped_model_receives_reasoning_effort(make_provider, fake_client):
    provider = make_provider("p1", max_retries=0)
    gate = LLMGate(
        providers=[provider],
        models=["p1:m1"],
        reasoning_effort_by_model={"m1": "low"},
    )
    client = fake_client("OK")
    gate._clients["p1"] = client

    result = await gate.complete(MESSAGES, 0.0)

    assert result.ok is True
    call = client.chat.completions.create.call_args_list[0]
    assert call.kwargs["reasoning_effort"] == "low"


async def test_unmapped_model_in_same_walk_gets_no_field(
    make_provider, fake_client, openai_error, response_ns
):
    provider = make_provider("p1", max_retries=0)
    gate = LLMGate(
        providers=[provider],
        models=["p1:a", "p1:b"],
        reasoning_effort_by_model={"a": "low"},
    )
    client = fake_client("OK")
    client.chat.completions.create.side_effect = [
        openai_error(401, "bad key"),
        response_ns("ok"),
    ]
    gate._clients["p1"] = client

    result = await gate.complete(MESSAGES, 0.0)

    assert result.ok is True
    assert result.model == "b"
    calls = client.chat.completions.create.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs["reasoning_effort"] == "low"
    assert "reasoning_effort" not in calls[1].kwargs


async def test_no_map_leaves_create_params_unchanged(make_provider, fake_client):
    provider = make_provider("p1", max_retries=0)
    gate = LLMGate(providers=[provider], models=["p1:m1"])
    client = fake_client("OK")
    gate._clients["p1"] = client

    result = await gate.complete(MESSAGES, 0.0)

    assert result.ok is True
    kwargs = client.chat.completions.create.call_args.kwargs
    assert set(kwargs) == {"model", "messages", "temperature", "timeout"}


async def test_explicit_kwarg_overrides_map_including_none(make_provider, fake_client):
    for explicit, expected in (("high", "high"), (None, None)):
        provider = make_provider("p1", max_retries=0)
        gate = LLMGate(
            providers=[provider],
            models=["p1:m1"],
            reasoning_effort_by_model={"m1": "low"},
        )
        client = fake_client("OK")
        gate._clients["p1"] = client

        result = await gate.complete(MESSAGES, 0.0, reasoning_effort=explicit)

        assert result.ok is True
        kwargs = client.chat.completions.create.call_args.kwargs
        if expected is None:
            assert "reasoning_effort" not in kwargs
        else:
            assert kwargs["reasoning_effort"] == expected


async def test_every_retry_attempt_carries_reasoning_effort(
    make_provider, fake_client, conn_error, response_ns
):
    provider = make_provider("p1", max_retries=2, initial_retry_delay=0.02)
    gate = LLMGate(
        providers=[provider],
        models=["p1:m1"],
        reasoning_effort_by_model={"m1": "low"},
    )
    client = fake_client("OK")
    client.chat.completions.create.side_effect = [
        conn_error(),
        conn_error(),
        response_ns("ok"),
    ]
    gate._clients["p1"] = client

    result = await gate.complete(MESSAGES, 0.0)

    assert result.ok is True
    calls = client.chat.completions.create.call_args_list
    assert len(calls) == 3
    for call in calls:
        assert call.kwargs["reasoning_effort"] == "low"


async def test_400_on_mapped_route_falls_through_to_next_route(
    make_provider, fake_client, openai_error, response_ns
):
    provider = make_provider("p1", max_retries=2)
    gate = LLMGate(
        providers=[provider],
        models=["p1:mapped", "p1:plain"],
        reasoning_effort_by_model={"mapped": "low"},
    )
    client = fake_client("OK")
    client.chat.completions.create.side_effect = [
        openai_error(400, "unsupported"),
        response_ns("ok"),
    ]
    gate._clients["p1"] = client

    result = await gate.complete(MESSAGES, 0.0)

    assert result.ok is True
    assert result.model == "plain"
    calls = client.chat.completions.create.call_args_list
    assert len(calls) == 2  # the 400 is permanent: one attempt on the primary
    assert calls[0].kwargs["reasoning_effort"] == "low"
    assert "reasoning_effort" not in calls[1].kwargs


async def test_same_model_id_under_two_providers_both_get_field(
    make_provider, fake_client, openai_error, response_ns
):
    gate = LLMGate(
        providers=[make_provider("p1"), make_provider("p2")],
        models=["p1:shared", "p2:shared"],
        reasoning_effort_by_model={"shared": "low"},
    )
    c1 = fake_client("OK")
    c1.chat.completions.create.side_effect = openai_error(401, "bad key")
    c2 = fake_client("OK")
    c2.chat.completions.create.side_effect = [response_ns("ok")]
    gate._clients["p1"] = c1
    gate._clients["p2"] = c2

    result = await gate.complete(MESSAGES, 0.0)

    assert result.ok is True
    assert result.provider == "p2"
    assert c1.chat.completions.create.call_args.kwargs["reasoning_effort"] == "low"
    assert c2.chat.completions.create.call_args.kwargs["reasoning_effort"] == "low"


async def test_pinned_model_override_still_gets_map_entry(make_provider, fake_client):
    provider = make_provider("p1", max_retries=0)
    gate = LLMGate(
        providers=[provider],
        models=["p1:first", "p1:second", "p1:third"],
        reasoning_effort_by_model={"third": "low"},
    )
    client = fake_client("OK")
    gate._clients["p1"] = client

    result = await gate.complete(MESSAGES, 0.0, model="third")

    assert result.ok is True
    assert result.model == "third"
    kwargs = client.chat.completions.create.call_args.kwargs
    assert kwargs["reasoning_effort"] == "low"
