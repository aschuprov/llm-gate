"""Blocking facade over LLMGate running on one private event loop.

`SyncLLMGate.complete()` blocks the calling thread until the call resolves;
it is callable from any thread, including N concurrent caller threads.
`asyncio.run` is never used. Stats/metrics hooks run on the worker thread,
not the caller's. The worker is a daemon thread, so the host process may
exit without `close()` (in-flight calls are dropped at interpreter exit);
call `close()` to drain in-flight calls cleanly.
"""

# pyright: strict

import asyncio
import logging
import threading
from collections.abc import Sequence
from concurrent.futures import Future
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Literal

from llm_gate.config import ModelRoute, ProviderConfig
from llm_gate.gate import LLMGate
from llm_gate.hooks import MetricsHook, StatsHook
from llm_gate.transport import TransportConfig
from llm_gate.types import CallError, CallResult

logger = logging.getLogger(__name__)


@dataclass
class _SyncState:
    """Handoff between the calling thread (ctor) and the worker thread."""

    ready: threading.Event = field(default_factory=threading.Event)
    loop: asyncio.AbstractEventLoop | None = None
    gate: LLMGate | None = None
    ctor_error: BaseException | None = None


def _thread_main(
    state: _SyncState,
    providers: list[ProviderConfig],
    transports: list[TransportConfig] | None,
    models: Sequence[str | ModelRoute] | None,
    stats_hook: StatsHook | None,
    metrics_hook: MetricsHook | None,
    http_module: Literal["httpx", "httpx2"],
    reasoning_effort_by_model: dict[str, str] | None,
) -> None:
    """Worker body: own the loop, construct the gate ON that loop, serve forever.

    The inner gate's limiters and cached clients bind to the loop of first
    use ("one LLMGate per event loop"), which is why construction happens
    here rather than on the caller's thread.
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    state.loop = loop
    try:
        try:
            state.gate = LLMGate(
                providers,
                transports=transports,
                models=models,
                stats_hook=stats_hook,
                metrics_hook=metrics_hook,
                http_module=http_module,
                reasoning_effort_by_model=reasoning_effort_by_model,
            )
        except BaseException as e:
            state.ctor_error = e
            state.ready.set()
            return
        state.ready.set()
        loop.run_forever()
    finally:
        loop.close()


class SyncLLMGate:
    """Thread-safe blocking facade over one privately-owned LLMGate.

    Owns exactly one daemon worker thread and one private event loop; the
    inner gate is constructed on that loop and is unreachable from the
    public surface except through the passthroughs below. `complete()` has
    the same never-raise semantics as `LLMGate.complete()` — every failure
    comes back as `CallResult(ok=False, ...)` — with exactly two programming
    errors raised instead: calling a closed gate, and calling from inside a
    running event loop (use `LLMGate` directly there).

    `close()` drains in-flight calls cooperatively (never cancels them — a
    cancellation would raise inside caller threads), runs the inner
    `aclose()` exactly once, stops the loop, and joins the thread. It is
    idempotent. If the worker died mid-call, straggler futures are completed
    with a `WorkerThreadLost` CallResult after the join.

    `_gate` / `_thread` / `_loop` are private seams for tests and
    diagnostics — same policy as `LLMGate._clients`: not public API.
    """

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
        thread_name: str = "llm-gate-sync",
    ) -> None:
        """Start the worker thread and block until the inner gate is ready.

        Raises:
            ValueError: Whatever the inner LLMGate constructor raised
                (duplicate/blank provider names, a provider name containing
                ':', negative cooldown fields, unknown or uninstalled
                http_module, bad transport references, malformed/duplicate
                model routes, a route referencing an unknown provider, invalid
                reasoning_effort_by_model entries, ...) — re-raised here on the
                calling thread after the worker thread is joined and cleaned
                up.
            RuntimeError: The worker thread died before signaling ready.
        """
        self._closed = False
        self._close_lock = threading.Lock()
        self._pending: set[Future[CallResult]] = set()
        self._pending_lock = threading.Lock()
        self._drained = threading.Event()

        state = _SyncState()
        thread = threading.Thread(
            target=_thread_main,
            name=thread_name,  # named before start: tests poll for the name
            daemon=True,
            args=(
                state,
                providers,
                transports,
                models,
                stats_hook,
                metrics_hook,
                http_module,
                reasoning_effort_by_model,
            ),
        )
        thread.start()
        while not state.ready.wait(0.1):
            if not thread.is_alive():
                raise RuntimeError(
                    f"{thread_name}: worker thread died during initialization"
                )
        if state.ctor_error is not None:
            thread.join()
            raise state.ctor_error
        assert state.gate is not None
        assert state.loop is not None
        self._thread = thread
        self._gate = state.gate
        self._loop = state.loop

    def complete(
        self,
        messages: list[dict[str, str]],
        temperature: float,
        model: str | None = None,
        agent_type: str = "Unknown",
        **kwargs: Any,
    ) -> CallResult:
        """Blocking call with provider fallback; returns, never raises.

        Blocks the calling thread until the inner gate resolves the call
        (bounded by the provider timeout ladder — same semantics as the
        async path, including the per-model ``reasoning_effort`` precedence).
        Raises only for the two programming errors: a closed
        gate, or a call from inside a running event loop. If the worker
        thread dies abnormally without close(), an in-flight call blocks
        until close() completes it with WorkerThreadLost.
        """
        if self._closed:
            raise RuntimeError("SyncLLMGate is closed")
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass  # plain thread — the supported calling context
        else:
            raise RuntimeError("called from a running event loop; use LLMGate directly")

        coro = self._gate.complete(
            messages, temperature, model=model, agent_type=agent_type, **kwargs
        )
        with self._close_lock:
            # RACE-FREE INVARIANT: submit + pending registration are atomic
            # vs close()'s flip. Any future submitted before the flip is in
            # _pending before close()'s drain starts; any attempt after the
            # flip returns a GateClosed CallResult (the step-above
            # RuntimeError stays for the common after-close case; this
            # in-lock re-check covers the raced one). Without this,
            # run_coroutine_threadsafe on a stopped-but-not-closed loop
            # SUCCEEDS and fut.result() would hang forever.
            if self._closed:
                coro.close()  # never submitted: avoid "never awaited" at GC
                return CallResult(
                    ok=False,
                    error=CallError(
                        error_type="GateClosed", error="SyncLLMGate is closed"
                    ),
                )
            try:
                fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
            except RuntimeError as e:
                coro.close()
                return CallResult(
                    ok=False,
                    error=CallError(error_type="GateClosed", error=str(e)),
                )
            with self._pending_lock:
                self._pending.add(fut)
        fut.add_done_callback(self._discard_pending)
        try:
            return fut.result()
        except Exception as e:
            return CallResult(
                ok=False,
                error=CallError(error_type=type(e).__name__, error=str(e)),
            )

    def _discard_pending(self, fut: Future[CallResult]) -> None:
        """Done-callback: forget a finished future; signal drain completion."""
        with self._pending_lock:
            self._pending.discard(fut)
            if not self._pending and self._closed:
                self._drained.set()

    def close(self) -> None:
        """Close the facade: drain in-flight calls, stop the worker, join it.

        Draining is cooperative — in-flight calls are NEVER cancelled
        (cancelling would raise in caller threads and break complete()'s
        never-raise parity); close() blocks until every pending call
        resolves naturally. The inner gate's aclose() runs exactly once.
        Straggler futures from a dead worker are completed after the join
        (no writer remains, so this is race-free). A concurrent second
        close() returns as soon as the flag flips — only the first caller
        drains and joins.
        """
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        # Unlocked truthiness read (GIL-safe): after the flip, complete()
        # only removes entries — anything submitted before the flip is
        # already registered (see the RACE-FREE INVARIANT in complete()).
        while self._pending:
            if not self._thread.is_alive():
                break
            self._drained.wait(0.05)
        if self._thread.is_alive():
            # Build the coroutine first so a failed submit cannot leak it
            # un-awaited (mirror of complete()'s coro.close() discipline).
            # Attribute lookup at CALL time keeps the aclose-exactly-once
            # contract intact when the inner method is wrapped post-ctor.
            aclose_coro = self._gate.aclose()
            try:
                aclose_fut = asyncio.run_coroutine_threadsafe(aclose_coro, self._loop)
            except RuntimeError:
                aclose_coro.close()
                logger.warning("inner gate aclose could not be submitted", exc_info=True)
            else:
                try:
                    # Bounded: on a stopped-but-open loop the callback never
                    # runs and an unbounded result() would hang close() forever
                    aclose_fut.result(timeout=5.0)
                except Exception:
                    logger.warning("inner gate aclose failed", exc_info=True)
            try:
                self._loop.call_soon_threadsafe(self._loop.stop)
            except RuntimeError:
                # loop already closed by a dead/dying worker — the join and
                # straggler completion below still terminate close() cleanly
                logger.warning("worker loop already closed", exc_info=True)
        self._thread.join()
        for fut in list(self._pending):
            if not fut.done():
                fut.set_result(
                    CallResult(
                        ok=False,
                        error=CallError(
                            error_type="WorkerThreadLost",
                            error="worker thread exited before the call completed",
                        ),
                    )
                )

    def reset_cooldowns(self) -> None:
        """Clear the inner gate's per-model and per-provider cooldown windows.

        A direct call — dict.clear() is GIL-atomic, no loop hop needed.
        """
        self._gate.reset_cooldowns()

    def validate(self) -> list[str]:
        """Return the inner gate's no-network configuration preflight problems."""
        return self._gate.validate()

    def __enter__(self) -> "SyncLLMGate":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()  # returns None — exceptions propagate
