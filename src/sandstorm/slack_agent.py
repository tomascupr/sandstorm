"""Prepare Slack requests, manage each thread and deliver agent results."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import re
import uuid
from decimal import Decimal
from functools import partial
from weakref import WeakValueDictionary

from . import cancellation, store, telemetry
from .models import QueryRequest
from .outcome import RunOutcome
from .sandbox import run_agent_in_sandbox
from .slack_access import tenant_id
from .slack_approvals import SlackApprovals
from .slack_brain import SlackBrain
from .slack_context import memory_revision, prepare_request, select_memories
from .slack_decisions import decision_request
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


def _failure_notice(run_id: str, error: str) -> str:
    if error == "cancelled by user":
        return "Stopped this run."
    reason = {
        "error_max_turns": "I reached the turn limit.",
        "error_max_budget_usd": "I reached the spending limit.",
        "error_max_structured_output_retries": "I couldn't format a valid result.",
        "Agent stopped without a result": "The agent stopped before returning a result.",
        "source_changed": "I couldn't reverify the sources. Ask again for the latest information.",
    }.get(error, "I couldn't finish this task.")
    return f"{reason} Check the run log for {run_id} before trying again."


async def _stream_to_slack(
    request: QueryRequest,
    run_id: str,
    streamer,
    client,
    channel: str,
    thread_ts: str,
    *,
    keep_alive: bool = False,
    sandbox_id: str | None = None,
    sandbox_id_out: list[str] | None = None,
    binary_files: dict[str, bytes] | None = None,
    active: ActiveRun | None = None,
    workspace_id: str | None = None,
    original_prompt: str | None = None,
    warnings: list[str] | None = None,
    approvals: SlackApprovals | None = None,
    brain: SlackBrain | None = None,
    sources: list[Evidence] | None = None,
    source_event: dict | None = None,
    shared: bool = False,
) -> RunOutcome:
    """Consume to exhaustion so files and sandbox cleanup after result are honored."""
    active = active or ActiveRun(run_id, thread_ts)
    output = SlackStream(
        client,
        streamer,
        channel=channel,
        thread_ts=thread_ts,
        team_id=workspace_id or request.team_id,
        user_id=request.user_id,
        active=active,
    )
    # Keep the requester's prompt, excluding thread history and attachment bodies.
    recorded = original_prompt or request.prompt
    if sensitive(recorded):
        recorded = "[sensitive Slack request]"
    store.run_store.create(
        id=run_id,
        prompt=recorded,
        raw_prompt="" if recorded.startswith(("[reaction: ", "[sensitive Slack")) else None,
        model=request.model,
        files_count=len(request.files or {}) + len(binary_files or {}),
        team_id=request.team_id,
        user_id=request.user_id,
        channel_id=channel,
        thread_ts=thread_ts,
        slack_workspace_id=workspace_id,
        slack_shared=shared,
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
    outcome = RunOutcome(model=request.model)
    sandbox_ids = sandbox_id_out if sandbox_id_out is not None else []
    notices = list(warnings or [])
    uploaded = 0
    controls: dict = {}
    try:
        if sources:
            controls["transient_context"] = await references(client, sources)
        elif approvals and approvals.rules:
            if not workspace_id or not request.user_id:
                raise ValueError("Missing requester for tool approvals")
            controls["approval_tools"] = approvals.rules
            controls["approve_tool"] = partial(
                approvals.request,
                client=client,
                workspace=workspace_id,
                channel=channel,
                thread_ts=thread_ts,
                user=request.user_id,
                run_id=run_id,
            )
        async for line in run_agent_in_sandbox(
            request,
            run_id,
            keep_alive=keep_alive,
            sandbox_id=sandbox_id,
            sandbox_id_out=sandbox_ids,
            binary_files=binary_files,
            **controls,
        ):
            event = outcome.consume(line)
            if cancellation.is_cancelled(run_id) or outcome.error:
                continue
            if sources:
                # Only release the final synthesis. Its sources may have changed mid-run.
                if event.get("type") != "result":
                    continue
                async with asyncio.timeout(12):
                    if not brain or not await brain.still_visible(
                        client,
                        workspace_id or "",
                        request.user_id or "",
                        sources,
                        event=source_event,
                        prompt=original_prompt or "",
                    ):
                        outcome.error = "source_changed"
                        continue
                if not cancellation.is_cancelled(run_id):
                    await output.consume(event)
            elif event.get("type") == "file" and event.get("data"):
                try:
                    name = event.get("name") or "file"
                    await client.files_upload_v2(
                        channel=channel,
                        thread_ts=thread_ts,
                        file=base64.b64decode(event["data"], validate=True),
                        filename=name,
                        title=event.get("relative_path") or name,
                    )
                    uploaded += 1
                except Exception:
                    logger.warning("[%s] Slack upload failed", run_id)
                    notices.append("I couldn't upload an output file. Check files:write.")
            elif event.get("code") == "sandbox_expired":
                notices.append("The previous sandbox expired. I started a new one.")
            else:
                await output.consume(event)
    except asyncio.CancelledError:
        outcome.error = "Worker stopped"
        raise
    except Exception as exc:
        # Never echo an SDK error, tool payload or validation dump to a channel.
        logger.error("[%s] Slack agent execution failed (%s)", run_id, type(exc).__name__)
        outcome.error = type(exc).__name__
    finally:
        if cancellation.is_cancelled(run_id):
            outcome.error = "cancelled by user"
        duration = outcome.finish(
            store.run_store,
            run_id,
            sandbox_id=sandbox_ids[0] if sandbox_ids and not sources else None,
        )

    blocks = None
    if outcome.error:
        notices = [_failure_notice(run_id, outcome.error)]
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
    ) -> None:
        tenant = tenant_id(context)
        workspace = context.get("team_id")
        if not tenant or not workspace or not user_id or not event.get("ts"):
            return
        channel = event["channel"]
        thread_ts = event.get("thread_ts") or event["ts"]
        key = (workspace, channel, thread_ts)
        thread = {"channel": channel, "thread_ts": thread_ts}
        session = {"channel_id": channel, "thread_ts": thread_ts}
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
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
                        title=f"Reaction · {reaction}" if reaction else _session_title(prompt),
                    )
                except Exception:
                    # Older installs can still signal work with a reaction.
                    with contextlib.suppress(Exception):
                        await client.reactions_add(
                            channel=channel, timestamp=event["ts"], name="eyes"
                        )
                        using_reaction = True
                warnings: list[str] = []

                async def prepare_turn():
                    # Explicit search is read-only. For normal follow-ups, prior files
                    # count too, so a question about a report can still use the tools.
                    _, explicit = search_intent(prompt, files=bool(event.get("files")))
                    decision = decision_request(prompt) if not reaction else None
                    request, binary = await prepare_request(
                        client,
                        event=event,
                        prompt=decision.instruction if decision else prompt,
                        team_id=tenant,
                        user_id=user_id,
                        bot_user_id=context.get("bot_user_id", ""),
                        # The selected decision has its own verified context.
                        thread_ts=event["ts"] if decision else thread_ts,
                        model_override=self.models.get((tenant, channel, user_id)),
                        warnings=warnings,
                        read_files=not decision and (not explicit or bool(reaction)),
                    )
                    sources = []
                    if (
                        not reaction
                        and event.get("type") in ("message", "app_mention")
                        and not (binary or request.files)
                    ):
                        sources = await self.brain.lookup(
                            client, workspace, event, prompt, shared=shared
                        )
                    request._memories = ()
                    if sources == []:
                        request._memories = await select_memories(
                            client, request, workspace, shared=shared
                        )
                    return (request, binary), sources

                work = asyncio.create_task(prepare_turn())
                prepared = await cancellation.wait_unless_cancelled(work, cancelled)
                if prepared is None:
                    return
                (request, binary), sources = prepared
                if sources is None:
                    return
                # Resolve BOTH IDs inside the lock. A queued reply must see its predecessor.
                prior = store.run_store.find_thread_session(tenant, channel, thread_ts)
                if prior and (
                    prior.slack_workspace_id != workspace
                    or prior.slack_shared != shared
                    or prior.user_id != user_id
                    or prior.slack_memory_revision != memory_revision(request)
                    or sources
                ):
                    prior = None
                if sources:
                    request.allowed_tools = []
                sandbox_id = prior.sandbox_id if prior else None
                if prior and sandbox_id:
                    request.resume = prior.agent_session_id
                streamer = await client.chat_stream(
                    **thread,
                    recipient_team_id=workspace,
                    recipient_user_id=user_id,
                    task_display_mode="plan",
                    buffer_size=1,
                )
                with telemetry.get_tracer().start_as_current_span(
                    "slack.turn", attributes={"sandstorm.request_id": run_id}
                ) as span:
                    result = await _stream_to_slack(
                        request,
                        run_id,
                        streamer,
                        client,
                        channel,
                        thread_ts,
                        keep_alive=not sources,
                        sandbox_id=sandbox_id,
                        binary_files=binary or None,
                        active=active,
                        workspace_id=workspace,
                        original_prompt=f"[reaction: {reaction}]" if reaction else prompt,
                        warnings=warnings,
                        approvals=self.approvals,
                        brain=self.brain,
                        sources=sources,
                        source_event=event if sources else None,
                        shared=shared,
                    )
                    if result.error:
                        telemetry.set_span_error(span, RuntimeError("Slack agent run failed"))
            except Exception as exc:
                logger.error(
                    "[%s] Could not process Slack request (%s)", run_id, type(exc).__name__
                )
                if not cancelled.is_set():
                    await client.chat_postMessage(
                        **thread,
                        text=f"I couldn't process this request. Check the bot logs for {run_id}.",
                    )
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
