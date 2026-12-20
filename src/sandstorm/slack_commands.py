"""Private slash command responses for knowledge, preferences and active runs."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING

from .cancellation import request_cancellation
from .memory import Memory, MemoryScope, memory_store
from .slack_access import full_member, tenant_id
from .slack_blocks import button, excerpt, section

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

    from .slack import SlackAgent

logger = logging.getLogger(__name__)
_SCOPE: dict[str, MemoryScope] = {
    "/remember": "user",
    "/channel-remember": "channel",
    "/team-remember": "team",
}
_AUDIENCE = {
    "user": "your DMs with Sandstorm",
    "channel": "everyone using Sandstorm in this conversation",
    "team": "full members across this Slack installation",
}
_MEMORY_LIMIT = 12
_WRITE_ERROR = "I couldn't save that change. Please retry or contact the app owner."


def _parse_scope(text: str) -> tuple[str, MemoryScope | None]:
    """Accept an optional scope on either side of the search text."""
    for scope in _SCOPE.values():
        if text == scope:
            return "", scope
        if text.startswith(scope + " "):
            return text[len(scope) :].strip(), scope
        if text.endswith(" " + scope):
            return text[: -len(scope)].strip(), scope
    return text, None


def _memory_matches(memories: list[Memory], term: str, user: str, *, include_team: bool) -> dict:
    term = term.casefold()
    matches = [
        memory
        for memory in memories
        if (include_team or memory.scope != "team") and term in memory.text.casefold()
    ]
    if not matches:
        return {"text": "No matching memories. Use `/remember` with a preference to save one."}
    matches.sort(key=lambda m: m.created_at, reverse=True)
    label = "Saved memories"
    if len(matches) > _MEMORY_LIMIT:
        label += f" · Latest {_MEMORY_LIMIT} of {len(matches)}. Add a keyword to narrow the list."
    blocks = [section(label)]
    for m in matches[:_MEMORY_LIMIT]:
        forget = None
        if m.user_id == user:
            forget = button(
                "Forget",
                "sandstorm_remove_preference",
                f"{m.scope}:{m.id}",
                confirm=f"Remove this memory for {_AUDIENCE[m.scope]}? This cannot be undone.",
            )
        blocks.append(
            section(f"{m.scope.capitalize()} · {excerpt(m.text, 500)}", accessory=forget)
        )
    blocks.append(section("Only the person who added a memory can remove it."))
    return {"text": label, "blocks": blocks}


async def _preferences(client, command: dict) -> dict:
    name = command["command"]
    raw = (command.get("text") or "").strip()
    tenant, user = tenant_id(command), command.get("user_id")
    channel = command.get("channel_id")
    if not tenant or not user or not channel:
        return {"text": "I couldn't verify this conversation. Try again in Slack."}
    if name in _SCOPE:
        scope = _SCOPE[name]
        if not raw:
            return {
                "text": f"Use `{name}` with a preference. It will apply to {_AUDIENCE[scope]}."
            }
        if scope == "team" and not await full_member(client, command.get("team_id", ""), user):
            return {"text": "I can only save team memories for verified workspace members."}
        memory_store.remember(tenant, user, raw, scope=scope, channel_id=channel)
        return {"text": f"Saved for {_AUDIENCE[scope]}. Review with `/memories {scope}`."}

    term, scope = _parse_scope(raw)
    if name == "/forget":
        if not term:
            return {"text": "Try `/forget oat milk` or `/forget team Berlin`."}
        deleted = memory_store.forget(tenant, user, term, scope=scope, channel_id=channel)
        if not deleted:
            return {"text": "No matching memory that you added. Check `/memories`."}
        return {"text": f"Forgot {deleted} memor{'y' if deleted == 1 else 'ies'}."}

    memories = memory_store.list(tenant, user, scope=scope, channel_id=channel)
    include_team = True
    if scope == "team" or any(m.scope == "team" for m in memories):
        include_team = bool(await full_member(client, command.get("team_id", ""), user))
        if scope == "team" and not include_team:
            return {"text": "Only verified workspace members can review team memories."}
    return _memory_matches(memories, term, user, include_team=include_team)


def register_commands(app: AsyncApp, agent: SlackAgent) -> None:
    @app.command(re.compile(r"^/(?:remember|team-remember|channel-remember|forget|memories)$"))
    async def preferences(ack, command, client, respond):
        await ack()
        try:
            reply = await _preferences(client, command)
        except OSError:
            logger.error("Slack memory storage unavailable")
            reply = {"text": _WRITE_ERROR}
        await respond(**reply, response_type="ephemeral")

    @app.action("sandstorm_remove_preference")
    async def forget_one(ack, body, context, respond):
        await ack()
        value = body["actions"][0].get("value") or ""
        scope, _, memory_id = value.partition(":")
        tenant = tenant_id(context)
        user = (body.get("user") or {}).get("id")
        channel = (body.get("channel") or {}).get("id")
        if not (
            tenant and user and channel and memory_id and scope in ("user", "channel", "team")
        ):
            return
        try:
            removed = memory_store.forget_by_id(
                memory_id, team_id=tenant, user_id=user, scope=scope, channel_id=channel
            )
            text = "Forgot this memory." if removed else "This memory is no longer available."
        except OSError:
            text = _WRITE_ERROR
        if body.get("response_url"):
            await respond(text=text, response_type="ephemeral", replace_original=True)

    @app.command("/model")
    async def model_choice(ack, command, respond):
        await ack()
        model = (command.get("text") or "").strip()
        key = (tenant_id(command), command.get("channel_id"), command.get("user_id"))
        if not all(key):
            text = "I couldn't verify this conversation."
        elif not model:
            current = agent.models.get(key)
            text = (
                f"Your model here is `{current}`."
                if current
                else "You're using the default model here."
            )
            text += " Try `/model sonnet` or `/model clear`."
        elif model.lower() in {"clear", "reset", "none"}:
            agent.models.pop(key, None)
            text = "Your next request here will use the default model."
        elif len(model) > 256 or re.search(r"[\s`<>]", model):
            text = "Enter a single model name, for example `/model sonnet`."
        else:
            agent.models[key] = model
            text = f"You'll use `{model}` here until I restart. Reset with `/model clear`."
        await respond(text=text, response_type="ephemeral")

    @app.command("/brain")
    async def handle_brain(ack, command, client, respond):
        await ack()
        try:
            async with asyncio.timeout(10):
                await agent.brain.command(client, command, respond)
        except Exception as exc:
            logger.warning("Company brain unavailable (%s)", type(exc).__name__)
            await respond(text="I couldn't verify the source or your access. Please try again.")

    @app.command("/cancel")
    async def handle_cancel(ack, command, respond):
        await ack()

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
