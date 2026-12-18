"""Unit tests for llm_gate.sync — SyncLLMGate blocking facade.

Spec: tests/specs/unit/test_sync_spec.md
"""

import asyncio
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from llm_gate.config import ProviderConfig
from llm_gate.gate import LLMGate
from llm_gate.sync import SyncLLMGate
from llm_gate.types import CallAttemptEvent, CallResult

MESSAGES: list[dict[str, str]] = [{"role": "user", "content": "ping"}]


class _RecordingStatsHook:
    """StatsHook recording events plus the thread name they fired on."""

    def __init__(self) -> None:
        self.events: list[CallAttemptEvent] = []
        self.thread_names: list[str] = []

    def record_attempt(self, event: CallAttemptEvent) -> None:
        self.events.append(event)
        self.thread_names.append(threading.current_thread().name)


@pytest.fixture
def make_sync(
    request: pytest.FixtureRequest,
    make_provider: Callable[..., ProviderConfig],
    fake_client: Callable[..., SimpleNamespace],
) -> Callable[..., SyncLLMGate]:
    """Module-local factory: SyncLLMGate with fakes injected pre-submit.

    Client injection happens on the TEST thread before any complete() —
    happens-before submit, so no cross-thread visibility issue. Every gate
    gets sg.close as a finalizer (idempotent, safe next to explicit closes).
    """

    def factory(
        providers: list[ProviderConfig], content: str = "sync-ok", **kwargs: Any
    ) -> SyncLLMGate:
        # kwargs may carry models=[...]; SyncLLMGate forwards them to the gate
        sg = SyncLLMGate(providers, **kwargs)
        for p in providers:
            sg._gate._clients[p.name] = fake_client(content)
        request.addfinalizer(sg.close)
        return sg

    return factory


def _override_client(sg: SyncLLMGate, create: Any) -> None:
    """Replace one provider's fake client with a custom async create."""
    sg._gate._clients["p1"] = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )


def test_constructor_starts_ready_daemon_worker_with_private_loop(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    sg = make_sync([make_provider("p1")])

    # the ctor blocks until the worker is ready, so all seams are bound
    assert isinstance(sg._gate, LLMGate)
    assert sg._thread.name == "llm-gate-sync"
    assert sg._thread.daemon is True
    assert sg._loop.is_running()


def test_custom_thread_name_used_by_worker_and_hooks_fire_there(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    hook = _RecordingStatsHook()
    sg = make_sync(
        [make_provider("p1")],
        models=["p1:m1"],
        stats_hook=hook,
        thread_name="billing-sync",
    )

    result = sg.complete(MESSAGES, 0.0)

    assert result.ok is True
    assert sg._thread.name == "billing-sync"
    assert hook.thread_names, "stats hook never fired"
    assert all(name == "billing-sync" for name in hook.thread_names)
    assert any(e.status == "success" for e in hook.events)


def test_constructor_value_error_propagates_and_worker_cleaned(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    cases: list[tuple[list[ProviderConfig], dict[str, Any]]] = [
        ([make_provider("dup"), make_provider("dup")], {}),
        ([make_provider("p1")], {"http_module": "bogus"}),
        ([make_provider("p1")], {"reasoning_effort_by_model": {"m1": ""}}),
    ]
    for providers, kwargs in cases:
        with pytest.raises(ValueError):
            make_sync(providers, **kwargs)

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and any(
        t.name == "llm-gate-sync" for t in threading.enumerate()
    ):
        time.sleep(0.02)
    assert not any(t.name == "llm-gate-sync" for t in threading.enumerate())


def test_constructor_forwards_reasoning_effort_map(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    sg = make_sync(
        [make_provider("p1")],
        models=["p1:m1", "p1:m2"],
        reasoning_effort_by_model={"m1": "low"},
    )
    plain = make_sync([make_provider("p2")], models=["p2:m2"])

    assert sg._gate.reasoning_effort_by_model == {"m1": "low"}
    assert plain._gate.reasoning_effort_by_model == {}

    # sync/async parity: the same per-route application the async gate does
    assert sg.complete(MESSAGES, 0.0, model="m1").ok is True
    create = sg._gate._clients["p1"].chat.completions.create
    assert create.await_args.kwargs["reasoning_effort"] == "low"

    assert sg.complete(MESSAGES, 0.0, model="m2").ok is True
    assert "reasoning_effort" not in create.await_args.kwargs


def test_complete_returns_callresult_and_forwards_arguments(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    for agent_type, expected_agent in ((None, "Unknown"), ("billing", "billing")):
        hook = _RecordingStatsHook()
        sg = make_sync(
            [make_provider("p1")], models=["p1:m-override"], stats_hook=hook
        )
        create = sg._gate._clients["p1"].chat.completions.create
        assert create.await_count == 0

        extra: dict[str, Any] = {
            "model": "m-override",
            "response_format": {"type": "json_object"},
        }
        if agent_type is not None:
            extra["agent_type"] = agent_type
        result = sg.complete(MESSAGES, 0.25, **extra)

        assert result.ok is True
        assert result.content == "sync-ok"
        assert result.provider == "p1"

        kwargs = create.await_args.kwargs
        assert kwargs["model"] == "m-override"
        assert kwargs["messages"] == MESSAGES
        assert kwargs["temperature"] == 0.25
        assert kwargs["response_format"] == {"type": "json_object"}
        assert kwargs["timeout"] == sg._gate.providers[0].timeout

        assert any(
            e.agent_type == expected_agent and e.status == "success"
            for e in hook.events
        )


def test_complete_returns_error_result_on_provider_failure(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    sg = make_sync([make_provider("p1")], models=["p1:m1"])
    _override_client(sg, AsyncMock(side_effect=RuntimeError("provider down")))

    result = sg.complete(MESSAGES, 0.0)  # returns, never raises

    assert result.ok is False
    assert result.error is not None
    assert result.error.error_type == "RuntimeError"
    assert result.error.provider == "p1"


def test_complete_from_many_threads_all_succeed(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    sg = make_sync([make_provider("p1", max_concurrent=8)], models=["p1:m1"])
    results: list[CallResult | None] = [None] * 8

    def worker(i: int) -> None:
        results[i] = sg.complete(MESSAGES, 0.0)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
        assert not t.is_alive(), "caller thread hung"

    assert all(r is not None and r.ok and r.content == "sync-ok" for r in results)


def test_complete_after_close_raises_runtime_error(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    sg = make_sync([make_provider("p1")])
    sg.close()

    with pytest.raises(RuntimeError, match="closed"):
        sg.complete(MESSAGES, 0.0)


async def test_complete_inside_running_event_loop_raises_runtime_error(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    sg = make_sync([make_provider("p1")])

    with pytest.raises(RuntimeError, match="running event loop"):
        sg.complete(MESSAGES, 0.0)


def test_close_drains_in_flight_call_and_runs_inner_aclose_once(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
    response_ns: Callable[[str], SimpleNamespace],
) -> None:
    started = threading.Event()
    release = threading.Event()

    async def blocking_create(**kwargs: Any) -> SimpleNamespace:
        started.set()
        # park OFF the worker loop (executor pool, bounded) so the loop stays
        # responsive while the call is in flight
        await asyncio.get_running_loop().run_in_executor(None, release.wait, 10)
        return response_ns("drained-answer")

    sg = make_sync([make_provider("p1")], models=["p1:m1"])
    _override_client(sg, blocking_create)
    aclose_spy = Mock(side_effect=sg._gate.aclose)
    sg._gate.aclose = aclose_spy

    outcomes: list[CallResult] = []

    def run_call() -> None:
        outcomes.append(sg.complete(MESSAGES, 0.0))

    t_call = threading.Thread(target=run_call)
    t_call.start()
    assert started.wait(5), "in-flight call never started"

    close_done = threading.Event()

    def run_close() -> None:
        sg.close()
        close_done.set()

    t_close = threading.Thread(target=run_close)
    t_close.start()
    # bounded negative proof: close() is still draining, the call not finished
    assert not close_done.wait(0.2)

    release.set()
    t_close.join(5)
    assert not t_close.is_alive(), "close() never finished draining"
    t_call.join(5)
    assert not t_call.is_alive(), "drained call never returned"

    assert len(outcomes) == 1
    assert outcomes[0].ok is True
    assert outcomes[0].content == "drained-answer"
    assert aclose_spy.call_count == 1


def test_close_idempotent_second_call_noop_and_worker_stopped(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    sg = make_sync([make_provider("p1")])
    aclose_spy = Mock(side_effect=sg._gate.aclose)
    sg._gate.aclose = aclose_spy

    sg.close()
    sg.close()  # idempotent no-op

    assert aclose_spy.call_count == 1
    assert not sg._thread.is_alive()
    assert not sg._loop.is_running()


def test_context_manager_closes_gate_on_exit(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    with make_sync([make_provider("p1")], models=["p1:m1"]) as sg:
        result = sg.complete(MESSAGES, 0.0)
        assert result.ok is True

    with pytest.raises(RuntimeError, match="closed"):
        sg.complete(MESSAGES, 0.0)


def test_reset_cooldowns_passthrough_clears_quota_and_provider_down(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
    response_ns: Callable[[str], SimpleNamespace],
) -> None:
    sg = make_sync([make_provider("p1")], models=["p1:m1"])
    models_called: list[str] = []

    async def recording_create(**kwargs: Any) -> SimpleNamespace:
        models_called.append(kwargs["model"])
        return response_ns("sync-ok")

    _override_client(sg, recording_create)
    # seed both cooldown maps; either would skip the only route
    sg._gate._quota_until["p1:m1"] = time.time() + 3600.0
    sg._gate._provider_down_until["p1"] = time.time() + 3600.0

    sg.reset_cooldowns()
    assert sg._gate._quota_until == {}
    assert sg._gate._provider_down_until == {}

    assert sg.complete(MESSAGES, 0.0).ok is True
    assert models_called == ["m1"]


def test_validate_passthrough_matches_inner_gate(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sg = make_sync([make_provider("p1")])
    assert sg.validate() == []
    assert sg.validate() == sg._gate.validate()

    p2 = make_provider("p2")
    monkeypatch.delenv("P2_API_KEY")
    sg2 = make_sync([p2])
    assert sg2.validate() == sg2._gate.validate()
    assert sg2.validate() != []


def test_worker_death_later_complete_returns_gate_closed(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
) -> None:
    sg = make_sync([make_provider("p1")])
    sg._loop.call_soon_threadsafe(sg._loop.stop)
    sg._thread.join(5)
    assert not sg._thread.is_alive()

    result = sg.complete(MESSAGES, 0.0)  # returned, not raised

    assert result.ok is False
    assert result.error is not None
    assert result.error.error_type == "GateClosed"


def test_crash_straggler_returns_worker_thread_lost(
    make_sync: Callable[..., SyncLLMGate],
    make_provider: Callable[..., ProviderConfig],
    response_ns: Callable[[str], SimpleNamespace],
) -> None:
    started = threading.Event()
    park_done = threading.Event()

    async def parked_create(**kwargs: Any) -> SimpleNamespace:
        started.set()
        # BOUNDED park in the executor pool — never a bare evt.wait:
        # executor threads are non-daemon, an unbounded park would hang
        # interpreter exit even after the assertion passes
        await asyncio.get_running_loop().run_in_executor(None, park_done.wait, 10)
        return response_ns("never-reached")

    sg = make_sync([make_provider("p1")], models=["p1:m1"])
    _override_client(sg, parked_create)

    outcomes: list[CallResult] = []

    def run_call() -> None:
        outcomes.append(sg.complete(MESSAGES, 0.0))

    t_call = threading.Thread(target=run_call)
    t_call.start()
    assert started.wait(5), "call never parked"

    # crash the worker under the parked call, then close from the test thread
    sg._loop.call_soon_threadsafe(sg._loop.stop)
    sg._thread.join(5)
    assert not sg._thread.is_alive()
    sg.close()

    t_call.join(5)
    assert not t_call.is_alive(), "straggler caller thread hung"
    assert len(outcomes) == 1
    assert outcomes[0].ok is False
    assert outcomes[0].error is not None
    assert outcomes[0].error.error_type == "WorkerThreadLost"

    # release the parked executor thread (non-daemon — pytest exit would hang)
    park_done.set()
