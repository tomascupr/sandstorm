"""Prepare Slack requests, manage each thread and deliver agent results."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import re
import uuid
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from weakref import WeakValueDictionary

from . import cancellation, store, telemetry
from .models import QueryRequest
from .outcome import RunOutcome
from .personal_apps import AppError, PersonalSession
from .sandbox import run_agent_in_sandbox
from .slack_access import full_member, tenant_id
from .slack_approvals import SlackApprovals
from .slack_apps import PersonalLookup, deliver_personal, open_personal
from .slack_brain import SlackBrain
from .slack_context import memory_revision, prepare_request, select_memories
from .slack_decisions import decision_request
from .slack_routines import can_deliver, routine_tools
from .slack_search import (
    Evidence,
    citation_block,
    references,
    search_intent,
    sensitive,
)
from .slack_stream import ActiveRun, SlackStream, metadata_blocks
from .store import build_config_snapshot

logger = logging.getLogger(__name__)
ThreadKey = tuple[str, str, str]


def _session_title(prompt: str) -> str:
    # Titles are visible in the sidebar. Omit links, mentions and extra lines.
    if sensitive(prompt):
        return "Sandstorm"
    title = re.sub(r"<[^>]*>|https?://\S+", "", prompt.partition("\n")[0])
    return " ".join(title.split())[:100] or "Sandstorm"


_FAILURES = {
    "error_max_turns": "I reached the turn limit.",
    "error_max_budget_usd": "I reached the spending limit.",
    "error_max_structured_output_retries": "I couldn't format a valid result.",
    "Agent stopped without a result": "The agent stopped before returning a result.",
    "Agent execution failed": "I couldn't finish this task.",
    "Worker stopped": "Sandstorm stopped while processing this task.",
    "delivery_failed": "I couldn't deliver the scheduled result. Check files:write for uploads.",
    "Personal app lookup failed": "I couldn’t verify the result. Check /my-apps and try again.",
    "cancelled by user": "Stopped this run.",
    "source_changed": "I couldn't verify the sources again. Ask again for the latest information.",
}


def _failure_notice(run_id: str, error: str, *, read_only: bool) -> str:
    reason = _FAILURES[error]
    if error in {"source_changed", "cancelled by user", "Personal app lookup failed"}:
        return reason
    advice = (
        "Try asking a shorter question."
        if read_only
        else "Check which actions finished before retrying."
    )
    return f"{reason} {advice} Run ID {run_id}."


@dataclass(frozen=True, kw_only=True, repr=False)
class _Turn:
    """The requester may differ from the message author on a reaction trigger."""

    event: dict
    tenant: str
    workspace: str
    user: str
    bot: str
    prompt: str
    shared: bool
    reaction: str | None
    routine: bool
    personal: str | None

    @property
    def channel(self) -> str:
        return self.event["channel"]

    @property
    def thread_ts(self) -> str:
        return self.event.get("thread_ts") or self.event["ts"]


@dataclass(repr=False)
class _Task:
    request: QueryRequest
    binary_files: dict[str, bytes]
    notices: list[str]
    sources: list[Evidence]
    session: PersonalSession | None = None


def _resume(turn: _Turn, task: _Task) -> str | None:
    """Resolve both IDs under the thread lock, after checking the current audience."""
    prior = store.run_store.find_thread_session(turn.tenant, turn.channel, turn.thread_ts)
    if (
        not prior
        or not prior.sandbox_id
        or prior.slack_workspace_id != turn.workspace
        or prior.slack_shared != turn.shared
        or prior.user_id != turn.user
        or prior.slack_memory_revision != memory_revision(task.request)
    ):
        return None
    task.request.resume = prior.agent_session_id
    return prior.sandbox_id


def _record_start(turn: _Turn, task: _Task, run_id: str) -> None:
    request = task.request
    # Keep the requester's prompt, excluding thread history and attachment bodies.
    recorded = f"[reaction: {turn.reaction}]" if turn.reaction else turn.prompt
    if turn.personal:
        recorded = "[personal app lookup]"
    elif sensitive(recorded):
        recorded = "[sensitive Slack request]"
    store.run_store.create(
        id=run_id,
        prompt=recorded,
        raw_prompt="" if recorded != turn.prompt or turn.personal else None,
        model=request.model,
        files_count=len(request.files or {}) + len(task.binary_files),
        team_id=request.team_id,
        user_id=request.user_id,
        channel_id=turn.channel,
        thread_ts=turn.thread_ts,
        slack_workspace_id=turn.workspace,
        slack_shared=turn.shared,
        slack_memory_revision=memory_revision(request),
        config_snapshot=build_config_snapshot(
            {
                "model": request.model,
                "allowed_tools": request.allowed_tools,
                "timeout": request.timeout,
                "max_turns": request.max_turns,
            }
        ),
    )


class SlackAgent:
    """Serialize a single Slack thread, allowing unrelated threads to run in parallel."""

    def __init__(self) -> None:
        # Owners and waiters hold a strong reference. No active lock can be evicted.
        self.locks: WeakValueDictionary[ThreadKey, asyncio.Lock] = WeakValueDictionary()
        self.active: dict[ThreadKey, ActiveRun] = {}
        self.models: dict[tuple[str, str, str], str] = {}
        self.approvals = SlackApprovals()
        self.brain = SlackBrain()

    def stop(self, event: dict, context) -> None:
        key = (context.get("team_id"), event.get("channel", ""), event.get("thread_ts", ""))
        active = self.active.get(key)
        if not active or not event.get("user") or active.stopped_by:
            return
        # A delayed stop for a previous message must not kill its successor.
        timestamps = event.get("streaming_message_ts") or []
        if timestamps and active.stream_ts not in timestamps:
            return
        if event.get("event_ts") and Decimal(event["event_ts"]) < Decimal(active.event_ts):
            return
        if cancellation.request_cancellation(active.run_id):
            active.stopped_by = event["user"]

    async def _prepare(self, client, turn: _Turn) -> _Task | None:
        """A private reply ends the turn here, before creating a sandbox or run record."""
        event, prompt = turn.event, turn.prompt
        session = None
        if turn.personal:
            session = await open_personal(client, turn.workspace, turn.user, turn.personal)
        _, explicit = search_intent(prompt, files=bool(event.get("files")))
        interactive = not (turn.reaction or turn.routine or session)
        decision = decision_request(prompt) if interactive else None
        notices: list[str] = []
        request, binary = await prepare_request(
            client,
            event=event,
            prompt=decision.instruction if decision else prompt,
            team_id=turn.tenant,
            user_id=turn.user,
            bot_user_id=turn.bot,
            # A selected decision has its own verified context.
            thread_ts=event["ts"] if decision or session else turn.thread_ts,
            model_override=self.models.get((turn.tenant, turn.channel, turn.user)),
            warnings=notices,
            read_files=not (turn.routine or decision or session)
            and (not explicit or bool(turn.reaction)),
            tool_limit=routine_tools() if turn.routine else None,
        )
        sources = []
        if interactive and not (binary or request.files):
            sources = await self.brain.lookup(
                client, turn.workspace, event, prompt, shared=turn.shared
            )
            if sources is None:
                return None
        if turn.routine or sources or session:
            request._memories = ()
        else:
            request._memories = await select_memories(
                client, request, turn.workspace, shared=turn.shared
            )
        if sources or session:
            request.allowed_tools = []
        if session:
            request.prompt = prompt
            request._channel_instructions = ""
        return _Task(request, binary, notices, sources, session)

    async def _controls(self, client, turn: _Turn, task: _Task, run_id: str) -> dict:
        if task.sources:
            return {"transient_context": await references(client, task.sources)}
        approve = partial(
            self.approvals.request,
            client=client,
            workspace=turn.workspace,
            channel=turn.channel,
            thread_ts=turn.thread_ts,
            user=turn.user,
            run_id=run_id,
        )
        if task.session:
            return {"personal_tools": PersonalLookup(task.session, self.approvals.rules, approve)}
        if not self.approvals.rules:
            return {}
        return {"approval_tools": self.approvals.rules, "approve_tool": approve}

    async def _verified(self, client, turn: _Turn, task: _Task, cancelled: asyncio.Event) -> bool:
        """Check again immediately before posting, including after sandbox cleanup."""

        async def visible() -> bool:
            if task.session:
                member = await full_member(client, turn.workspace, turn.user)
                return bool(member) and await task.session.is_active()
            return await self.brain.still_visible(
                client,
                turn.workspace,
                turn.user,
                task.sources,
                event=turn.event,
                prompt=turn.prompt,
            )

        try:
            async with asyncio.timeout(12):
                check = asyncio.create_task(visible())
                return await cancellation.wait_unless_cancelled(check, cancelled) is True
        except Exception as exc:
            logger.warning("Slack sources could not be verified (%s)", type(exc).__name__)
            return False

    async def _run(
        self, client, turn: _Turn, task: _Task, active: ActiveRun, cancelled: asyncio.Event
    ) -> RunOutcome:
        """Drain all agent events, including files and cleanup after the SDK result."""
        run_id = active.run_id
        request, sources, notices = task.request, task.sources, task.notices
        reusable = not (sources or turn.routine or task.session)
        sandbox_id = _resume(turn, task) if reusable else None
        output = SlackStream(
            client,
            channel=turn.channel,
            thread_ts=turn.thread_ts,
            team_id=turn.workspace,
            user_id=turn.user,
            active=active,
        )
        _record_start(turn, task, run_id)
        outcome = RunOutcome(model=request.model)
        sandbox_ids: list[str] = []
        uploaded = 0
        pending = None
        try:
            controls = await self._controls(client, turn, task, run_id)
            async for line in run_agent_in_sandbox(
                request,
                run_id,
                keep_alive=reusable,
                sandbox_id=sandbox_id,
                sandbox_id_out=sandbox_ids,
                binary_files=task.binary_files or None,
                **controls,
            ):
                event = outcome.consume(line)
                if cancelled.is_set() or outcome.error:
                    continue
                if sources or task.session:
                    # A result can be followed by a transport or cleanup failure.
                    if event.get("type") == "result":
                        pending = event
                elif event.get("type") == "file" and event.get("data"):
                    try:
                        name = event.get("name") or "file"
                        await client.files_upload_v2(
                            channel=turn.channel,
                            thread_ts=turn.thread_ts,
                            file=base64.b64decode(event["data"], validate=True),
                            filename=name,
                            title=event.get("relative_path") or name,
                        )
                        uploaded += 1
                    except Exception:
                        logger.warning("[%s] Slack upload failed", run_id)
                        if turn.routine:
                            outcome.error = "delivery_failed"
                        notices.append("I couldn't upload an output file. Check files:write.")
                elif event.get("code") == "sandbox_expired":
                    notices.append("The previous sandbox expired. I started a new one.")
                else:
                    await output.consume(event)
            if turn.routine and not (outcome.terminal_error or output.has_text or uploaded):
                outcome.error = "delivery_failed"
            if pending and not outcome.terminal_error and not cancelled.is_set():
                if not await self._verified(client, turn, task, cancelled):
                    outcome.error = "source_changed"
                elif turn.personal:
                    answer = pending.get("result")
                    if isinstance(answer, str) and answer.strip():
                        await deliver_personal(
                            client, turn.channel, turn.thread_ts, turn.personal, answer
                        )
                    else:
                        outcome.error = "Personal app lookup failed"
                else:
                    await output.consume(pending)
        except asyncio.CancelledError:
            outcome.error = "Worker stopped"
            raise
        except Exception as exc:
            # Never echo an SDK error, tool payload or validation dump to a channel.
            logger.error("[%s] Slack agent execution failed (%s)", run_id, type(exc).__name__)
            outcome.error = "Agent execution failed"
        finally:
            if task.session:
                outcome.agent_session_id = None
                if outcome.terminal_error:
                    outcome.error = "Personal app lookup failed"
            if cancelled.is_set():
                outcome.error = "cancelled by user"
            elif outcome.error and outcome.error not in _FAILURES:
                # Provider errors can contain private prompts, evidence or tool input.
                outcome.error = "Agent execution failed"
            duration = outcome.finish(
                store.run_store,
                run_id,
                sandbox_id=sandbox_ids[0] if sandbox_ids and reusable else None,
            )

        if task.session and not outcome.error:
            return outcome
        blocks = None
        if outcome.error:
            notices = [_failure_notice(run_id, outcome.error, read_only=bool(sources))]
        else:
            if not output.has_text:
                notices.insert(0, "Files attached." if uploaded else "No text or files returned.")
            blocks = metadata_blocks(
                run_id, outcome.model, outcome.cost_usd, outcome.num_turns, duration
            )
            if sources:
                blocks.insert(0, citation_block(sources))
        await output.finish(blocks, "\n".join(dict.fromkeys(notices))[:2000])
        return outcome

    async def turn(
        self,
        event: dict,
        client,
        context,
        *,
        prompt: str,
        user_id: str,
        shared: bool,
        trigger_ts: str | None = None,
        reaction: str | None = None,
        routine: bool = False,
        personal: str | None = None,
    ) -> bool:
        tenant = tenant_id(context)
        workspace = context.get("team_id")
        if not tenant or not workspace or not user_id or not event.get("ts"):
            return False
        if personal and (
            shared
            or routine
            or reaction
            or not event["channel"].startswith("D")
            or event.get("channel_type") != "im"
            or event.get("user") != user_id
        ):
            return False
        turn = _Turn(
            event=event,
            tenant=tenant,
            workspace=workspace,
            user=user_id,
            bot=context.get("bot_user_id", ""),
            prompt=prompt,
            shared=shared,
            reaction=reaction,
            routine=routine,
            personal=personal,
        )
        channel, thread_ts = turn.channel, turn.thread_ts
        key = (workspace, channel, thread_ts)
        thread = {"channel": channel, "thread_ts": thread_ts}
        session = {"channel_id": channel, "thread_ts": thread_ts}
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            if turn.routine and not await can_deliver(
                client, workspace, user_id, "" if channel.startswith("D") else channel
            ):
                return False
            run_id = uuid.uuid4().hex[:12]
            active = ActiveRun(run_id, trigger_ts or event["ts"], requested_by=user_id)
            self.active[key] = active
            cancelled = cancellation.register_run(run_id)
            using_reaction = False
            try:
                try:
                    await client.agents_sessions_setStatus(
                        **session,
                        status="processing",
                        initiator_user_id=user_id,
                        title="Private app lookup"
                        if personal
                        else (f"Reaction · {reaction}" if reaction else _session_title(prompt)),
                    )
                except Exception:
                    # Older installs can still signal work with a reaction.
                    with contextlib.suppress(Exception):
                        await client.reactions_add(
                            channel=channel, timestamp=event["ts"], name="eyes"
                        )
                        using_reaction = True
                work = asyncio.create_task(self._prepare(client, turn))
                task = await cancellation.wait_unless_cancelled(work, cancelled)
                if task is None:
                    return False
                with telemetry.get_tracer().start_as_current_span(
                    "slack.turn", attributes={"sandstorm.request_id": run_id}
                ) as span:
                    result = await self._run(client, turn, task, active, cancelled)
                    if result.error:
                        telemetry.set_span_error(span, RuntimeError("Slack agent run failed"))
                    return not result.error
            except AppError as exc:
                if not cancelled.is_set():
                    await client.chat_postMessage(
                        **thread, text=f"{exc} Use /my-apps to review connections."
                    )
                return False
            except Exception as exc:
                logger.error(
                    "[%s] Could not process Slack request (%s)", run_id, type(exc).__name__
                )
                if not cancelled.is_set():
                    await client.chat_postMessage(
                        **thread,
                        text=f"I couldn't finish. Give the app owner run ID {run_id}.",
                    )
                return False
            finally:
                cancellation.unregister_run(run_id)
                self.active.pop(key, None)
                with contextlib.suppress(Exception):
                    await client.agents_sessions_setStatus(**session, status="active")
                if using_reaction:
                    with contextlib.suppress(Exception):
                        await client.reactions_remove(
                            channel=channel, timestamp=event["ts"], name="eyes"
                        )
                if active.stopped_by:
                    await client.chat_postMessage(
                        **thread, text=f"Stopped at <@{active.stopped_by}>'s request."
                    )
