"""Slack Bolt event routing and transport entrypoints."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from typing import TYPE_CHECKING

from . import store, telemetry
from .app_home import publish_home_view, register_home_actions, suggest_prompts
from .routines import RoutineStore
from .slack_access import tenant_id
from .slack_agent import SlackAgent
from .slack_apps import app_request, personal_message, register_apps
from .slack_brain_ui import register_brain, review_notice
from .slack_commands import register_commands
from .slack_people import message_prompt
from .slack_routine_ui import RoutineUI
from .slack_routines import RoutineWorker, running_routines

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

logger = logging.getLogger(__name__)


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

    class SandstormApp(AsyncApp):
        sandstorm_routines: RoutineWorker

    app = SandstormApp(
        token=token,
        signing_secret=signing_secret or os.environ.get("SLACK_SIGNING_SECRET"),
        process_before_response=process_before_response,
    )
    agent = SlackAgent()
    worker = RoutineWorker(app.client, agent, RoutineStore())
    app.sandstorm_routines = worker
    routines = RoutineUI(worker.store)
    routines.register(app)
    seen: dict[str, float] = {}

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
        prompt = message_prompt(event.get("text") or "", bot_user_id or "")
        if not prompt:
            if not event.get("files"):
                await client.chat_postMessage(
                    channel=event["channel"],
                    thread_ts=event.get("thread_ts") or event["ts"],
                    text="Tell me what you'd like me to do in this thread.",
                )
                return
            prompt = "Summarize the attached files and highlight anything that needs attention."
        shared = bool(body.get("is_ext_shared_channel") or event.get("is_ext_shared_channel"))
        personal = app_request(prompt)
        if personal:
            if shared or not event["channel"].startswith("D") or event.get("channel_type") != "im":
                await client.chat_postEphemeral(
                    channel=event["channel"],
                    user=user_id,
                    text="Ask me in a direct message to use a personal app. Try /my-apps.",
                )
                return
            if not personal[1] or event.get("files"):
                await client.chat_postMessage(
                    channel=event["channel"],
                    thread_ts=event.get("thread_ts") or event["ts"],
                    text="Ask a question without attachments. Try “My Linear: What’s due today?”",
                )
                return
            prompt = personal[1]
        elif await routines.handle(client, event, context, prompt, shared=shared):
            return
        await agent.turn(
            event,
            client,
            context,
            prompt=prompt,
            user_id=user_id,
            shared=shared,
            personal=personal[0] if personal else None,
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
        if kind == "member_left_channel" and event.get("user") != context.get("bot_user_id"):
            return
        channel = event.get("old_channel_id") or event.get("channel_id") or event.get("channel")
        if kind == "app_uninstalled":
            channel = ""
        elif not channel or not isinstance(channel, str):
            return
        routines.purge(team, channel)
        try:
            worker.purge(team, channel)
        finally:
            agent.brain.invalidate(team, channel)

    @app.event("agent_session_stopped")
    async def handle_stop(event, context):
        agent.stop(event, context)

    # Keep old installations usable during the one-way agent_view migration.
    @app.event(re.compile(r"^assistant_thread_(started|context_changed)$"))
    async def legacy_start(event, client):
        thread = event.get("assistant_thread") or {}
        await suggest_prompts(
            client, thread.get("channel_id", ""), thread_ts=thread.get("thread_ts")
        )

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
        if body.get("view"):
            await review_notice(client, body["view"], started=bool(event))
        if event:
            await agent.turn(
                event, client, context, prompt=event["text"], user_id=user, shared=False
            )
        elif not body.get("view") and body.get("response_url"):
            await respond(
                text="I couldn't start the review. Try /brain in a direct message.",
                response_type="ephemeral",
                replace_original=False,
            )

    @app.action(re.compile(r"^sandstorm_tool_(approve|decline)$"))
    async def decide_tool(ack, body, context, respond):
        await ack()
        status = agent.approvals.resolve(body, context.get("team_id"))
        if body.get("response_url"):
            await respond(
                text=status or "This request is no longer available to you. Nothing changed.",
                response_type="ephemeral",
                replace_original=bool(status),
            )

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
        run = store.run_store.get(run_id)
        if (
            not run
            or run.team_id != tenant_id(context)
            or run.channel_id != channel
            or sentiment not in ("positive", "negative")
            or run.thread_ts != (body.get("message") or {}).get("thread_ts")
        ):
            return
        store.run_store.set_feedback(run_id, sentiment, user)
        # Editing the streamed message here can discard the actual answer.
        await client.chat_postEphemeral(
            channel=channel, thread_ts=run.thread_ts, user=user, text="Thanks for the feedback."
        )

    register_commands(app, agent)
    register_apps(app)
    register_brain(app, agent.brain)
    register_home_actions(app)

    @app.event("app_home_opened")
    async def handle_app_home_opened(event, client, context):
        if event.get("tab") == "messages":
            entities = (event.get("context") or {}).get("entities") or []
            await suggest_prompts(
                client, event.get("channel"), team=context.get("team_id"), entities=entities
            )
        elif event.get("tab") == "home":
            await publish_home_view(
                client,
                user_id=event["user"],
                team_id=tenant_id(context),
                workspace=context.get("team_id"),
            )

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
        if channel.startswith("D") and personal_message(message, context.get("bot_user_id") or ""):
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
        try:
            async with running_routines(app):
                await handler.start_async()
        finally:
            await handler.close_async()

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
        lifespan=lambda _: running_routines(app),
        routes=[
            Route("/slack/events", endpoint=endpoint, methods=["POST"]),
            Route("/health", endpoint=health, methods=["GET"]),
        ],
    )
    logger.info("Starting Sandstorm Slack bot in HTTP mode on %s:%d", host, port)
    uvicorn.run(starlette_app, host=host, port=port)
