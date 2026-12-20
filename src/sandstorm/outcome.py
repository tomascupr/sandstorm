"""Track the terminal SDK event independently of the transport and file transfers."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import RunStore


@dataclass
class RunOutcome:
    model: str | None = None
    cost_usd: float | None = None
    num_turns: int | None = None
    agent_session_id: str | None = None
    error: str | None = None
    received_result: bool = False
    started: float = field(default_factory=time.monotonic)

    def consume(self, line: str) -> dict:
        """Read metadata once, leaving the full event available to the transport."""
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            return {}
        if not isinstance(event, dict):
            return {}

        kind = event.get("type")
        subtype = event.get("subtype")
        if kind == "error" and not self.error:
            self.error = str(event.get("error") or "Agent execution failed")
        if kind == "result" or (kind == "system" and subtype == "init"):
            self.model = event.get("model") or self.model
            self.agent_session_id = event.get("session_id") or self.agent_session_id
        if kind == "result":
            self.received_result = True
            cost = event.get("total_cost_usd")
            self.cost_usd = cost if cost is not None else event.get("cost_usd")
            self.num_turns = event.get("num_turns")
            if not self.error:
                # The SDK can send subtype=success with is_error=true. Avoid
                # persisting the full result body in an error field.
                if subtype not in (None, "success", "end_turn"):
                    self.error = str(subtype or "Agent execution failed")
                elif event.get("is_error"):
                    self.error = str(event.get("error") or "Agent execution failed")
        return event

    @property
    def terminal_error(self) -> str | None:
        """Check only after draining all events, including any trailing errors."""
        if self.error or self.received_result:
            return self.error
        return "Agent stopped without a result"

    def finish(self, store: RunStore, run_id: str, *, sandbox_id: str | None = None) -> float:
        """Persist only after the generator completed sandbox cleanup."""
        duration = round(time.monotonic() - self.started, 3)
        self.error = self.terminal_error
        if self.error:
            store.fail(run_id, self.error, duration)
        else:
            store.complete(
                run_id,
                cost_usd=self.cost_usd,
                num_turns=self.num_turns,
                duration_secs=duration,
                model=self.model,
                agent_session_id=self.agent_session_id,
                sandbox_id=sandbox_id,
            )
        return duration
