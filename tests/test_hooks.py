"""Tests for llm_gate.hooks: Protocols + safe emitters, asserted through LLMGate."""

import logging
from unittest.mock import Mock

from llm_gate.gate import LLMGate

MESSAGES = [{"role": "user", "content": "Hello"}]


async def test_none_hooks_success_path(make_provider, fake_client):
    """Gate constructed without hooks completes a successful call."""
    provider = make_provider("p1")
    gate = LLMGate(providers=[provider], models=["p1:m1"])
    gate._clients["p1"] = fake_client("OK")

    result = await gate.complete(messages=MESSAGES, temperature=0.3)

    assert result.ok is True
    assert result.content == "OK"


async def test_none_hooks_failure_path(make_provider, fake_client, conn_error):
    """None hooks on the retry and terminal-error paths never break the call."""
    provider = make_provider("p1", max_retries=1, initial_retry_delay=0.05)
    gate = LLMGate(providers=[provider], models=["p1:m1"])
    client = fake_client("OK")
    client.chat.completions.create.side_effect = conn_error()
    gate._clients["p1"] = client

    result = await gate.complete(messages=MESSAGES, temperature=0.3)

    assert result.ok is False
    assert result.error is not None


async def test_success_emits_stats_event(make_provider, fake_client):
    """A successful attempt emits exactly one stats event with full attribution."""
    stats = Mock()
    provider = make_provider("p1")
    gate = LLMGate(providers=[provider], models=["p1:m1"], stats_hook=stats)
    gate._clients["p1"] = fake_client("OK")

    result = await gate.complete(messages=MESSAGES, temperature=0.3, agent_type="Agent")

    assert result.ok is True
    stats.record_attempt.assert_called_once()
    event = stats.record_attempt.call_args.args[0]
    assert event.status == "success"
    assert event.provider == "p1"
    assert event.model == "m1"
    assert event.agent_type == "Agent"
    assert event.latency_ms is not None


async def test_model_walk_emits_one_event_per_outcome(
    make_provider, fake_client, openai_error
):
    """A 3-model walk emits 3 events with statuses quota_exhausted/failed/success."""
    import time

    stats = Mock()
    provider = make_provider("p1")
    gate = LLMGate(
        providers=[provider],
        models=["p1:m1", "p1:m2", "p1:m3"],
        stats_hook=stats,
    )
    client = fake_client("OK")
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [
        openai_error(429, "Rate limit exceeded"),
        openai_error(401, "Invalid API key"),
        good,
    ]
    gate._clients["p1"] = client

    result = await gate.complete(messages=MESSAGES, temperature=0.3)

    assert result.ok is True
    events = [call.args[0] for call in stats.record_attempt.call_args_list]
    assert [e.status for e in events] == ["quota_exhausted", "failed", "success"]
    assert [e.model for e in events] == ["m1", "m2", "m3"]
    now = time.time()
    assert events[0].quota_until is not None
    assert now < events[0].quota_until <= now + 3605


async def test_retryable_error_emits_retry(make_provider, fake_client, conn_error):
    """A retryable failure triggers on_retry once (one retry) and never on_error."""
    metrics = Mock()
    provider = make_provider("p1", max_retries=2, initial_retry_delay=0.05)
    gate = LLMGate(providers=[provider], models=["p1:m1"], metrics_hook=metrics)
    client = fake_client("OK")
    good = client.chat.completions.create.return_value
    client.chat.completions.create.side_effect = [conn_error(), good]
    gate._clients["p1"] = client

    result = await gate.complete(messages=MESSAGES, temperature=0.3, agent_type="Agent")

    assert result.ok is True
    metrics.on_retry.assert_called_once()
    assert metrics.on_retry.call_args.args == ("p1", "Agent", "APIConnectionError")
    metrics.on_error.assert_not_called()


async def test_success_after_retry_emits_retry_success(make_provider, fake_client, conn_error):
    """Recovery on a retry attempt triggers on_retry_success exactly once."""
    metrics = Mock()
    provider = make_provider("p1", max_retries=2, initial_retry_delay=0.05)
    gate = LLMGate(providers=[provider], models=["p1:m1"], metrics_hook=metrics)
    client = fake_client("OK")
    client.chat.completions.create.side_effect = [
        conn_error(),
        client.chat.completions.create.return_value,
    ]
    gate._clients["p1"] = client

    result = await gate.complete(messages=MESSAGES, temperature=0.3, agent_type="Agent")

    assert result.ok is True
    metrics.on_retry_success.assert_called_once()
    assert metrics.on_retry_success.call_args.args == ("p1", "Agent")


async def test_terminal_error_emits_error(make_provider, fake_client, openai_error):
    """A terminal (permanent) failure triggers on_error once, never on_retry."""
    metrics = Mock()
    provider = make_provider("p1")
    gate = LLMGate(providers=[provider], models=["p1:m1"], metrics_hook=metrics)
    client = fake_client("OK")
    client.chat.completions.create.side_effect = openai_error(401, "Invalid API key")
    gate._clients["p1"] = client

    result = await gate.complete(messages=MESSAGES, temperature=0.3, agent_type="Agent")

    assert result.ok is False
    metrics.on_error.assert_called_once()
    assert metrics.on_error.call_args.args == ("p1", "Agent", "AuthenticationError")
    metrics.on_retry.assert_not_called()


async def test_raising_hooks_swallowed_and_logged(
    make_provider, fake_client, conn_error, caplog
):
    """Raising hooks never change the call outcome; each failure logs a WARNING."""
    stats = Mock()
    stats.record_attempt.side_effect = RuntimeError("stats hook boom")
    metrics = Mock()
    metrics.on_retry.side_effect = RuntimeError("metrics hook boom")
    metrics.on_retry_success.side_effect = RuntimeError("metrics hook boom")
    provider = make_provider("p1", max_retries=2, initial_retry_delay=0.05)
    gate = LLMGate(
        providers=[provider],
        models=["p1:m1"],
        stats_hook=stats,
        metrics_hook=metrics,
    )
    client = fake_client("OK")
    client.chat.completions.create.side_effect = [
        conn_error(),
        client.chat.completions.create.return_value,
    ]
    gate._clients["p1"] = client

    with caplog.at_level(logging.WARNING, logger="llm_gate.hooks"):
        result = await gate.complete(messages=MESSAGES, temperature=0.3)

    assert result.ok is True
    assert result.content == "OK"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) >= 2
