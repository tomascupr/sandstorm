"""In-memory cancellation primitive for in-flight agent runs.

A run registers an `asyncio.Event` at start and unregisters it in a finally
block. The sandbox worker waits on the event even when the SDK is silent.
Cancellation stops the command and destroys its sandbox. Surfaces:

- HTTP: ``POST /runs/<run_id>/cancel``
- Slack: ``/cancel`` slash command
- CLI: ``ds cancel <run_id>``
- App Home: ``[Cancel]`` button

No persistence: a server restart forgets in-flight runs. That's fine,
because an in-flight run can't survive a restart anyway.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TypeVar

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

# Module-level registry. Keys are run_ids; values are asyncio.Events that,
# when set, signal the streaming generator to break.
_active_runs: dict[str, asyncio.Event] = {}


async def wait_unless_cancelled(work: asyncio.Future[_T], signal: asyncio.Event) -> _T | None:
    """Own and drain both waiters. Stop takes priority even if work just finished."""
    stopped = asyncio.create_task(signal.wait())
    try:
        if not signal.is_set():
            await asyncio.wait((work, stopped), return_when=asyncio.FIRST_COMPLETED)
    finally:
        stopped.cancel()
        work.cancel()
        await asyncio.gather(stopped, work, return_exceptions=True)
    return None if signal.is_set() else work.result()


def register_run(run_id: str) -> asyncio.Event:
    """Keep earlier cancellation signals when a run crosses processing stages."""
    return _active_runs.setdefault(run_id, asyncio.Event())


def cancellation_event(run_id: str) -> asyncio.Event | None:
    """Return a live run's signal without registering a new run."""
    return _active_runs.get(run_id)


def unregister_run(run_id: str) -> None:
    """Remove a run's cancellation event. Safe to call multiple times."""
    _active_runs.pop(run_id, None)


def request_cancellation(run_id: str) -> bool:
    """Signal cancellation for the named run.

    Returns True when the run was live and got cancelled; False when the
    run id is not registered (already completed, failed, or never existed).
    """
    event = _active_runs.get(run_id)
    if event is None:
        return False
    event.set()
    logger.info("Cancellation requested for run %s", run_id)
    return True


def is_cancelled(run_id: str) -> bool:
    """Cheap O(1) check for the streaming loop."""
    event = _active_runs.get(run_id)
    return event is not None and event.is_set()


def is_registered(run_id: str) -> bool:
    """True when the run has a registered cancellation event."""
    return run_id in _active_runs
