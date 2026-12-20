"""Slack event routing and per-thread sandbox lifecycle."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import re
import time
import uuid
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from . import cancellation, telemetry
from .memory import memory_store
from .models import QueryRequest
from .outcome import RunOutcome
from .sandbox import run_agent_in_sandbox
from .slack_approvals import SlackApprovals
from .slack_brain import SlackBrain
from .slack_context import prepare_request
from .slack_decisions import decision_request
from .slack_manifest import load_manifest
from .slack_search import (
    Evidence,
    citation_block,
    references,
    search_enabled,
    search_intent,
    sensitive,
)
from .slack_stream import ActiveRun, SlackStream, metadata_blocks
from .store import build_config_snapshot, run_store

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

logger = logging.getLogger(__name__)
ThreadKey = tuple[str, str, str]


def _tenant(context) -> str:
    return context.get("enterprise_id") or context.get("team_id") or ""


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
    run_store.create(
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
            controls["transient_context"] = references(sources)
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
            run_store, run_id, sandbox_id=sandbox_ids[0] if sandbox_ids and not sources else None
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
        if active.stream_ts and timestamps and active.stream_ts not in timestamps:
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
        tenant = _tenant(context)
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
                        shared=shared,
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
                    return (request, binary), sources

                work = asyncio.create_task(prepare_turn())
                stopped = asyncio.create_task(cancelled.wait())
                try:
                    await asyncio.wait((work, stopped), return_when=asyncio.FIRST_COMPLETED)
                    if cancelled.is_set():
                        return
                    (request, binary), sources = work.result()
                    if sources is None:
                        return
                finally:
                    stopped.cancel()
                    work.cancel()
                    await asyncio.gather(stopped, work, return_exceptions=True)
                # Resolve BOTH IDs inside the lock. A queued reply must see its predecessor.
                prior = run_store.find_thread_session(tenant, channel, thread_ts)
                if prior and (
                    prior.slack_workspace_id != workspace
                    or prior.slack_shared != shared
                    or prior.user_id != user_id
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


def create_slack_app(
    *,
    bot_token: str | None = None,
    signing_secret: str | None = None,
    process_before_response: bool = False,
) -> AsyncApp:
    """Create a Bolt app for a single installation and a long-lived event loop."""
    from slack_bolt.async_app import AsyncApp
    from slack_bolt.response import BoltResponse

    token = bot_token or os.environ.get("SLACK_BOT_TOKEN")
    if not token:
        raise ValueError("Set SLACK_BOT_TOKEN before starting Sandstorm.")
    app = AsyncApp(
        token=token,
        signing_secret=signing_secret or os.environ.get("SLACK_SIGNING_SECRET"),
        process_before_response=process_before_response,
    )
    agent = SlackAgent()
    seen: dict[str, float] = {}
    suggestions = load_manifest()["features"]["agent_view"]["suggested_prompts"]

    def already_seen(event_id: str) -> bool:
        now = time.monotonic()
        while seen and now - next(iter(seen.values())) > 900:
            seen.pop(next(iter(seen)))
        if event_id in seen:
            return True
        if len(seen) >= 4096:
            seen.pop(next(iter(seen)))
        seen[event_id] = now
        return False

    @app.middleware
    async def deduplicate_events(body, next):
        # Bolt verifies HTTP signatures before user middleware, including on retries.
        if body.get("event_id") and already_seen(body["event_id"]):
            return BoltResponse(status=200, body="")
        return await next()

    async def on_request(event, client, context, body):
        user_id = event.get("user")
        bot_user_id = context.get("bot_user_id")
        if (
            not user_id
            or event.get("bot_id")
            or event.get("app_id")
            or user_id == bot_user_id
            or event.get("subtype") not in (None, "file_share", "thread_broadcast")
            or not event.get("channel")
            or not event.get("ts")
        ):
            return
        prompt = (event.get("text") or "").strip()
        if bot_user_id:
            prompt = re.sub(rf"<@{re.escape(bot_user_id)}(?:\|[^>]*)?>", "", prompt).strip()
        if not prompt:
            if not event.get("files"):
                await client.chat_postMessage(
                    channel=event["channel"],
                    thread_ts=event.get("thread_ts") or event["ts"],
                    text="Tell me what you'd like me to do in this thread.",
                )
                return
            prompt = "Summarize the attached files and highlight anything that needs attention."
        await agent.turn(
            event,
            client,
            context,
            prompt=prompt,
            user_id=user_id,
            shared=bool(body.get("is_ext_shared_channel") or event.get("is_ext_shared_channel")),
        )

    @app.event("app_mention")
    async def handle_mention(event, client, context, body):
        await on_request(event, client, context, body)

    @app.event("message")
    async def handle_message(event, client, context, body):
        if event.get("channel_type") == "im" or event.get("channel", "").startswith("D"):
            await on_request(event, client, context, body)
        else:
            try:
                await agent.brain.observe(
                    client,
                    event,
                    context.get("team_id"),
                    shared=bool(
                        body.get("is_ext_shared_channel") or event.get("is_ext_shared_channel")
                    ),
                    bot=context.get("bot_user_id"),
                )
            except Exception as exc:
                logger.warning("Skipped Slack knowledge event (%s)", type(exc).__name__)

    @app.event(
        re.compile(
            r"^(channel_deleted|channel_archive|channel_shared|channel_left|channel_id_changed|"
            r"member_left_channel|app_uninstalled)$"
        )
    )
    async def channel_changed(event, context):
        team = context.get("team_id")
        kind = event["type"]
        if not team:
            return
        if kind == "app_uninstalled":
            agent.brain.invalidate(team)
            return
        if kind == "member_left_channel" and event.get("user") != context.get("bot_user_id"):
            return
        channel = event.get("old_channel_id") or event.get("channel_id") or event.get("channel")
        if channel and isinstance(channel, str):
            agent.brain.invalidate(team, channel)

    @app.command("/brain")
    async def handle_brain(ack, command, client, respond):
        await ack()
        try:
            async with asyncio.timeout(10):
                await agent.brain.command(client, command, respond)
        except Exception as exc:
            logger.warning("Company brain unavailable (%s)", type(exc).__name__)
            await respond(text="I couldn't verify the source or your access. Please try again.")

    @app.event("agent_session_stopped")
    async def handle_stop(event, context):
        agent.stop(event, context)

    async def suggest(client, channel: str, *, thread_ts: str | None = None, entities=()):
        if not channel:
            return
        prompts = list(suggestions)
        if search_enabled():
            channel_id = next(
                (
                    item.get("value")
                    for item in entities
                    if item.get("type") == "slack#/types/channel_id"
                    and re.fullmatch(r"C[A-Z0-9]+", str(item.get("value")))
                ),
                None,
            )
            prompts.insert(
                0,
                {
                    "title": "Search this channel" if channel_id else "Search Slack",
                    "message": (
                        f"Search Slack: in:<#{channel_id}> decisions"
                        if channel_id
                        else "Search Slack: latest launch decisions"
                    ),
                },
            )
        await client.assistant_threads_setSuggestedPrompts(
            channel_id=channel, prompts=prompts, **({"thread_ts": thread_ts} if thread_ts else {})
        )

    # Keep old installations usable during the one-way agent_view migration.
    @app.event(re.compile(r"^assistant_thread_(started|context_changed)$"))
    async def legacy_start(event, client):
        thread = event.get("assistant_thread") or {}
        await suggest(client, thread.get("channel_id", ""), thread_ts=thread.get("thread_ts"))

    @app.event("app_context_changed")
    async def app_context_changed(event):
        # Only use a snapshot on app_home_opened. Do not retain a user's browsing activity.
        return

    @app.action("sandstorm_open_source")
    async def open_source(ack):
        await ack()

    @app.action(re.compile(r"^sandstorm_decision_(plan|check)$"))
    async def review_decision(ack, body, client, context, respond):
        await ack()
        team = context.get("team_id") or ""
        user = (body.get("user") or {}).get("id") or ""
        trigger = body.get("trigger_id")
        if trigger and already_seen(f"decision:{team}:{trigger}"):
            return
        try:
            async with asyncio.timeout(10):
                event = await agent.brain.open_decision_dm(client, team, user, body["actions"][0])
        except Exception:
            logger.warning("Could not start a private decision review")
            event = None
        if event:
            await agent.turn(
                event, client, context, prompt=event["text"], user_id=user, shared=False
            )
        elif body.get("response_url"):
            await respond(
                text="I couldn't start the review. Try /brain in a direct message.",
                response_type="ephemeral",
                replace_original=False,
            )

    @app.action(re.compile(r"^sandstorm_tool_(approve|decline)$"))
    async def decide_tool(ack, body, context, respond):
        await ack()
        status = agent.approvals.resolve(body, context.get("team_id"))
        if status and body.get("response_url"):
            await respond(text=status, replace_original=True)

    @app.action(re.compile(r"^sandstorm_feedback(?:_positive|_negative)?$"))
    async def handle_feedback(ack, body, client, context):
        await ack()
        action = body["actions"][0]
        value = action.get("value") or ""
        if action["action_id"] == "sandstorm_feedback":
            sentiment, _, run_id = value.partition(":")
        else:
            sentiment, run_id = action["action_id"].rsplit("_", 1)[-1], value
        user = body["user"]["id"]
        channel = body["channel"]["id"]
        run = run_store.get(run_id)
        if (
            not run
            or run.team_id != _tenant(context)
            or run.channel_id != channel
            or sentiment not in ("positive", "negative")
            or run.thread_ts != (body.get("message") or {}).get("thread_ts")
        ):
            return
        run_store.set_feedback(run_id, sentiment, user)
        # Editing the streamed message here can discard the actual answer.
        await client.chat_postEphemeral(
            channel=channel, thread_ts=run.thread_ts, user=user, text="Thanks for the feedback."
        )

    def _command_scope(command) -> tuple[str | None, str | None]:
        # On Enterprise Grid, the bot is installed on the enterprise and the
        # sub-workspace team_id rotates per channel. Prefer enterprise_id so
        # memories stay scoped to the whole tenant; fall back to team_id for
        # single-workspace installs where enterprise_id is absent.
        tenant = command.get("enterprise_id") or command.get("team_id")
        return tenant, command.get("user_id")

    def _parse_scope_filter(text: str) -> tuple[str, str | None]:
        """Split `/memories team` or `/forget foo channel` into (remainder, scope)."""
        stripped = text.strip()
        for word in ("team", "channel", "user"):
            if stripped == word:
                return "", word
            if stripped.startswith(word + " "):
                return stripped[len(word) + 1 :].strip(), word
            if stripped.endswith(" " + word):
                return stripped[: -(len(word) + 1)].strip(), word
        return stripped, None

    @app.command("/remember")
    async def handle_remember(ack, command, respond):
        await ack()
        text = (command.get("text") or "").strip()
        if not text:
            await respond(text="Usage: `/remember <fact>`. Example: `/remember likes oat milk`.")
            return
        team_id, user_id = _command_scope(command)
        memory_store.remember(team_id, user_id, text, scope="user")
        await respond(text=f"Remembered (user): _{text}_")

    @app.command("/team-remember")
    async def handle_team_remember(ack, command, respond):
        await ack()
        text = (command.get("text") or "").strip()
        if not text:
            await respond(
                text="Usage: `/team-remember <fact>`. Example: `/team-remember we ship to Berlin`."
            )
            return
        team_id, user_id = _command_scope(command)
        memory_store.remember(team_id, user_id, text, scope="team")
        await respond(text=f"Remembered (team): _{text}_")

    @app.command("/channel-remember")
    async def handle_channel_remember(ack, command, respond):
        await ack()
        text = (command.get("text") or "").strip()
        channel_id = command.get("channel_id") or ""
        if not text:
            await respond(
                text=(
                    "Usage: `/channel-remember <fact>`. "
                    "Visible to everyone who uses Sandstorm in this channel."
                )
            )
            return
        if not channel_id:
            await respond(text="Channel-scoped memory requires a channel context.")
            return
        team_id, user_id = _command_scope(command)
        memory_store.remember(team_id, user_id, text, scope="channel", channel_id=channel_id)
        await respond(text=f"Remembered (channel): _{text}_")

    @app.command("/forget")
    async def handle_forget(ack, command, respond):
        await ack()
        raw = (command.get("text") or "").strip()
        substring, scope_filter = _parse_scope_filter(raw)
        if not substring:
            await respond(
                text=(
                    "Usage: `/forget <substring> [user|channel|team]`. "
                    "Omit the scope to match all visible memories."
                )
            )
            return
        team_id, user_id = _command_scope(command)
        channel_id = command.get("channel_id") or None
        deleted = memory_store.forget(
            team_id,
            user_id,
            substring,
            scope=scope_filter,  # type: ignore[arg-type]
            channel_id=channel_id,
        )
        if deleted:
            await respond(text=f"Forgot {deleted} memor{'y' if deleted == 1 else 'ies'}.")
        else:
            await respond(text=f"No memory matched `{substring}`.")

    @app.command("/memories")
    async def handle_memories(ack, command, respond):
        await ack()
        raw = (command.get("text") or "").strip()
        _, scope_filter = _parse_scope_filter(raw)
        team_id, user_id = _command_scope(command)
        channel_id = command.get("channel_id") or None
        memories = memory_store.list(
            team_id,
            user_id,
            scope=scope_filter,  # type: ignore[arg-type]
            channel_id=channel_id,
        )
        if not memories:
            await respond(text="No memories yet. Use `/remember <fact>` to add one.")
            return
        lines = [f"{i + 1}. [{m.scope}] {m.text}" for i, m in enumerate(memories)]
        header = (
            "Your memories" if scope_filter is None else f"{scope_filter.capitalize()} memories"
        )
        await respond(text=f"{header}:\n" + "\n".join(lines))

    @app.command("/model")
    async def handle_model(ack, command, respond):
        await ack()
        # Slash commands do not carry thread_ts, so /model scopes to
        # (tenant, channel, user) instead of per-thread. The override then
        # applies to that user's next @mention or DM in this channel.
        model = (command.get("text") or "").strip()
        tenant = command.get("enterprise_id") or command.get("team_id") or ""
        channel = command.get("channel_id") or ""
        user_id = command.get("user_id") or ""
        key = (tenant, channel, user_id)
        if not model:
            current = agent.models.get(key)
            await respond(
                text=(
                    f"Current model override in this channel: `{current}`"
                    if current
                    else "No model override set in this channel."
                )
                + " Pass a model name to set one: `/model sonnet`."
            )
            return
        if model.lower() in {"clear", "reset", "none"}:
            agent.models.pop(key, None)
            await respond(text="Cleared model override. Will use the configured default.")
            return
        agent.models[key] = model
        await respond(text=f"Model override set for this channel: `{model}`")

    @app.command("/cancel")
    async def handle_cancel(ack, command, respond):
        await ack()
        from .cancellation import request_cancellation

        workspace = command.get("team_id")
        channel = command.get("channel_id") or ""
        invoker = command.get("user_id") or ""
        # Includes preparation (history, downloads and search), before a sandbox exists.
        run = next(
            (
                active
                for (team, room, _), active in reversed(agent.active.items())
                if team == workspace and room == channel and active.requested_by == invoker
            ),
            None,
        )
        if run is None:
            await respond(text="You have no in-flight run to cancel in this channel.")
            return
        if request_cancellation(run.run_id):
            await respond(text=f"Requested cancellation of run `{run.run_id}`.")
        else:
            await respond(text="This run is already finishing.")

    # ── 4.5 App Home tab ──────────────────────────────────────────────────────

    @app.event("app_home_opened")
    async def handle_app_home_opened(event, client, context):
        from .app_home import publish_home_view

        if event.get("tab") == "messages":
            entities = (event.get("context") or {}).get("entities") or []
            await suggest(client, event.get("channel"), entities=entities)
        elif event.get("tab") == "home":
            await publish_home_view(client, user_id=event["user"], team_id=_tenant(context))

    @app.action("sandstorm_forget_memory")
    async def handle_forget_memory_action(ack, body, client, context):
        await ack()
        from .app_home import publish_home_view

        memory_id = body.get("actions", [{}])[0].get("value") or ""
        tenant = context.get("enterprise_id") or context.get("team_id")
        user_id = (body.get("user") or {}).get("id") or ""
        # Ownership check: only forget the clicking user's own memory. Without
        # this, any user who can open App Home could delete another user's
        # memory by crafting an action payload with that memory id.
        if memory_id:
            memory_store.forget_by_id(memory_id, team_id=tenant, user_id=user_id, scope="user")
        await publish_home_view(client, user_id=user_id, team_id=tenant)

    @app.action("sandstorm_cancel_run")
    async def handle_cancel_run_action(ack, body, client, context):
        await ack()
        from .app_home import publish_home_view
        from .cancellation import request_cancellation

        run_id = body.get("actions", [{}])[0].get("value") or ""
        tenant = context.get("enterprise_id") or context.get("team_id")
        user_id = (body.get("user") or {}).get("id") or ""
        # Ownership check: only cancel runs that belong to the clicking user
        # in their own tenant.
        if run_id:
            run = run_store.get(run_id)
            if (
                run is not None
                and run.team_id == tenant
                and run.user_id == user_id
                and run.status == "running"
            ):
                request_cancellation(run_id)
        await publish_home_view(client, user_id=user_id, team_id=tenant)

    @app.event("reaction_added")
    async def handle_reaction(event, client, context, body):
        user_id = event.get("user")
        if not user_id or user_id == context.get("bot_user_id"):
            return
        emoji = event.get("reaction")
        item = event.get("item") or {}
        if item.get("type") != "message":
            return
        channel = item.get("channel")
        ts = item.get("ts")
        if not channel or not ts:
            return

        from .config import load_sandstorm_config
        from .triggers import load_triggers, render_prompt

        config = load_sandstorm_config()
        if config is None:
            return
        try:
            triggers = load_triggers(config)
        except ValueError:
            logger.exception("Failed to load triggers for reaction event")
            return

        matches = [
            t
            for t in triggers
            if t.type == "reaction"
            and t.emoji == emoji
            and (not t.channels or channel in t.channels)
        ]
        if not matches:
            return

        try:
            response = await client.reactions_get(channel=channel, timestamp=ts)
        except Exception:
            logger.warning("Could not retrieve the reacted-to message")
            return
        message = response.get("message") or {}
        if message.get("ts") != ts or response.get("channel", channel) != channel:
            return

        for trigger in matches:
            rendered = render_prompt(
                trigger.prompt,
                message={"text": message.get("text", ""), "user": message.get("user", "")},
                channel={"id": channel},
                reaction=emoji,
            )
            await agent.turn(
                {**message, "channel": channel},
                client,
                context,
                prompt=rendered,
                user_id=user_id,
                shared=bool(body.get("is_ext_shared_channel")),
                trigger_ts=event.get("event_ts"),
                reaction=emoji,
            )

    return app


# ── CLI entrypoints ───────────────────────────────────────────────────────────


def run_socket_mode(bot_token: str | None = None, app_token: str | None = None) -> None:
    """Start bot in Socket Mode (dev — no public URL needed)."""
    from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

    telemetry.init()
    app = create_slack_app(bot_token=bot_token)
    app_token = app_token or os.environ.get("SLACK_APP_TOKEN")
    if not app_token:
        raise RuntimeError("Set SLACK_APP_TOKEN in .env for Socket Mode.")

    logger.info("Starting Sandstorm Slack bot in Socket Mode...")

    async def _start():
        handler = AsyncSocketModeHandler(app, app_token)
        await handler.start_async()

    asyncio.run(_start())


def run_http_mode(
    bot_token: str | None = None,
    signing_secret: str | None = None,
    host: str = "0.0.0.0",
    port: int = 3000,
) -> None:
    """Start bot in HTTP mode (production)."""
    import uvicorn
    from slack_bolt.adapter.starlette.async_handler import AsyncSlackRequestHandler
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    secret = signing_secret or os.environ.get("SLACK_SIGNING_SECRET")
    if not secret:
        raise RuntimeError("SLACK_SIGNING_SECRET is required for Slack HTTP mode")
    telemetry.init()
    app = create_slack_app(bot_token=bot_token, signing_secret=secret)
    app_handler = AsyncSlackRequestHandler(app)

    async def endpoint(req: Request):
        return await app_handler.handle(req)

    async def health(req: Request):
        return JSONResponse({"status": "ok"})

    starlette_app = Starlette(
        routes=[
            Route("/slack/events", endpoint=endpoint, methods=["POST"]),
            Route("/health", endpoint=health, methods=["GET"]),
        ]
    )
    logger.info("Starting Sandstorm Slack bot in HTTP mode on %s:%d", host, port)
    uvicorn.run(starlette_app, host=host, port=port)
