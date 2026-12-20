"""Tests for the in-memory cancellation primitive."""

from __future__ import annotations

import asyncio

from sandstorm.cancellation import (
    _active_runs,
    is_cancelled,
    is_registered,
    register_run,
    request_cancellation,
    unregister_run,
    wait_unless_cancelled,
)


def test_stop_wins_a_simultaneous_result_and_drains_preparation():
    async def run():
        signal = asyncio.Event()
        already_finished = asyncio.get_running_loop().create_future()
        already_finished.set_result(True)
        signal.set()
        assert await wait_unless_cancelled(already_finished, signal) is None

        signal.clear()
        started = asyncio.Event()
        cleaned_up = asyncio.Event()

        async def prepare():
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                cleaned_up.set()

        work = asyncio.create_task(prepare())
        waiter = asyncio.create_task(wait_unless_cancelled(work, signal))
        await started.wait()
        signal.set()
        assert await asyncio.wait_for(waiter, timeout=1) is None
        assert work.cancelled() and cleaned_up.is_set()

    asyncio.run(run())


class TestRegistry:
    def setup_method(self) -> None:
        _active_runs.clear()

    def test_register_creates_live_event(self):
        register_run("r1")
        assert is_registered("r1")
        assert is_cancelled("r1") is False

    def test_unregister_removes_event(self):
        register_run("r1")
        unregister_run("r1")
        assert is_registered("r1") is False
        assert is_cancelled("r1") is False

    def test_unregister_unknown_is_noop(self):
        unregister_run("never-existed")  # should not raise


class TestRequestCancellation:
    def setup_method(self) -> None:
        _active_runs.clear()

    def test_request_on_live_run_returns_true(self):
        register_run("r1")
        assert request_cancellation("r1") is True
        assert is_cancelled("r1") is True

    def test_request_on_unknown_returns_false(self):
        assert request_cancellation("nope") is False

    def test_event_can_be_awaited(self):
        async def _go() -> bool:
            event = register_run("r1")

            # Schedule cancellation after a zero-sleep yield
            async def _cancel_soon() -> None:
                await asyncio.sleep(0)
                request_cancellation("r1")

            asyncio.create_task(_cancel_soon())
            await asyncio.wait_for(event.wait(), timeout=1.0)
            return event.is_set()

        assert asyncio.run(_go()) is True


def test_active_run_remains_cancellable_outside_recent_history(
    client_no_auth, tmp_path, monkeypatch
):
    from sandstorm import main
    from sandstorm.store import RunStore

    path = tmp_path / "runs.jsonl"
    store = RunStore(path, maxlen=2)
    monkeypatch.setattr(main, "run_store", store)
    active = store.create("slow", "long request", None)
    signal = register_run("slow")
    try:
        for i in range(3):
            run = store.create(f"fast{i}", "brief request", None)
            store.complete(run.id)

        assert [r["id"] for r in store.list()] == ["fast2", "fast1"]
        response = client_no_auth.post("/runs/slow/cancel")
        assert response.status_code == 200 and signal.is_set()
        assert store.find_most_recent(lambda r: r.status == "running") is active
        store.fail("slow", "cancelled by user")
        assert store.get("slow") is None
        assert RunStore(path).get("slow").error == "cancelled by user"
        assert RunStore(path, maxlen=2).list() == store.list()
    finally:
        unregister_run("slow")
