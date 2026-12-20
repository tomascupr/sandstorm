"""Personal Slack Home. Show work, explain the audience and make controls discoverable."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING

from . import cancellation, store
from .config import load_sandstorm_config
from .memory import memory_store
from .slack_access import full_member, is_admin, public_membership, tenant_id
from .slack_approvals import approval_tools
from .slack_apps import apps_enabled
from .slack_blocks import button, excerpt, plain, section
from .slack_brain import brain_enabled
from .slack_search import search_enabled
from .store import Run

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

logger = logging.getLogger(__name__)
_MAX_PERSONAL = 12


async def suggest_prompts(
    client, channel: str, *, team: str | None = None, thread_ts: str | None = None, entities=()
):
    """Show a channel shortcut only after confirming the context is public and internal."""
    if not channel:
        return
    # Slack rejects runtime suggestions when agent_view defines static prompts.
    prompts = [
        {
            "title": "Analyze a spreadsheet",
            "message": "Analyze a spreadsheet for changes and outliers. Ask me for the file "
            "if it's missing, then show how you checked the numbers.",
        },
        {
            "title": "Compare options",
            "message": "Compare two options with sources and recommend one. "
            "Ask me what I'm deciding first.",
        },
        {
            "title": "Build a rollout plan",
            "message": "Build a rollout plan with owners and checkpoints. "
            "Ask me what we decided first.",
        },
    ]
    if search_enabled():
        channel_id = next(
            (
                item.get("value")
                for item in entities
                if isinstance(item, dict)
                and item.get("type") == "slack#/types/channel_id"
                and re.fullmatch(r"C[A-Z0-9]+", str(item.get("value")))
            ),
            None,
        )
        if channel_id:
            try:
                async with asyncio.timeout(2):
                    if (
                        not team
                        or not brain_enabled()
                        or not await public_membership(client, team, channel_id)
                    ):
                        channel_id = None
            except TimeoutError:
                channel_id = None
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
    try:
        await client.assistant_threads_setSuggestedPrompts(
            channel_id=channel,
            prompts=prompts,
            **({"thread_ts": thread_ts} if thread_ts else {}),
        )
    except Exception as exc:
        logger.warning("Could not set Slack suggestions (%s)", type(exc).__name__)


def _header(text: str) -> dict:
    return {"type": "header", "text": plain(text, 150)}


def _activity(team: str, user: str, workspace: str) -> list[dict]:
    def mine(run: Run) -> bool:
        return (
            run.team_id == team
            and run.user_id == user
            and (run.slack_workspace_id or run.team_id) == workspace
        )

    def running(run: Run) -> bool:
        return mine(run) and run.status == "running" and cancellation.is_registered(run.id)

    active = store.run_store.find_most_recent(running)
    latest = store.run_store.find_most_recent(mine)
    if not latest:
        return [section("No Sandstorm runs yet. Start in Messages or mention me in a thread.")]
    blocks = []
    if active:
        stopping = cancellation.is_cancelled(active.id)
        cancel = (
            None
            if stopping
            else button(
                "Stop run",
                "sandstorm_cancel_run",
                active.id,
                confirm="Stop this run? Work already done in connected tools will remain.",
            )
        )
        label = "Stopping" if stopping else "Running"
        blocks.append(section(f"{label} · {active.id}\n{active.prompt}", accessory=cancel))
    if latest != active:
        status = {"completed": "Completed", "error": "Failed"}.get(latest.status, "Running")
        if latest.error and latest.error.startswith("cancelled"):
            status = "Stopped"
        details = [status, latest.id]
        if latest.model:
            details.append(latest.model)
        if latest.duration_secs is not None:
            details.append(f"{latest.duration_secs:.1f}s")
        if latest.cost_usd is not None:
            details.append(f"${latest.cost_usd:.4f}")
        blocks.append(section(" · ".join(details) + "\n" + latest.prompt))
    return blocks


def _guide(member: bool) -> list[dict]:
    tips = [
        "Attach a report in Messages and ask which numbers changed.",
        "Mention me in a thread to draft a plan. Everyone in the channel can see the reply.",
    ]
    if search_enabled():
        tips.append(
            "Ask “Search Slack: what did we decide?” Start with “Thread only” to skip lookup."
        )
    if approval_tools():
        tips.append("Some tools need your approval. Check the request in Slack before it expires.")
    blocks = [_header("Try a task"), section("\n\n".join(tips))]
    if member:
        blocks.append(
            section(
                "Schedule a task or reminder in Messages. Try “Remind me in 30 minutes to "
                "review the forecast”. You can check the time and destination before saving.",
                accessory=button("My routines", "sandstorm_routines_home", "list"),
            )
        )
    if member and apps_enabled():
        blocks.append(
            section(
                "Connect your accounts for private lookups. In Messages, try "
                "“My Calendar: What’s my first meeting tomorrow?”",
                accessory=button("My apps", "sandstorm_apps_home", "list"),
            )
        )
    if brain_enabled() and member:
        blocks.extend(
            [
                _header("Company brain"),
                section(
                    "I learn decisions, owners, processes and facts from internal public channels "
                    "I join. Ask /brain in a DM to see sources or turn a decision into a plan. "
                    "Source authors and admins can correct or forget entries.",
                    accessory=button("Browse knowledge", "sandstorm_browse", "recent"),
                ),
            ]
        )
    return blocks


def _preferences(team: str, user: str, member: bool) -> list[dict]:
    visible = memory_store.list(team, user)
    personal = [m for m in visible if m.scope == "user"]
    blocks = [_header("Your preferences")]
    if personal:
        blocks.append(
            section("Only used in your DMs. Search all your entries with /memories user.")
        )
        for memory in reversed(personal[-_MAX_PERSONAL:]):
            blocks.append(
                section(
                    excerpt(memory.text, 500),
                    accessory=button(
                        "Forget",
                        "sandstorm_forget_memory",
                        memory.id,
                        confirm="Remove this personal preference? This cannot be undone.",
                    ),
                )
            )
    else:
        blocks.append(
            section("No personal memories yet. Try /remember show amounts in euros for your DMs.")
        )
    if member:
        team_memories = [m for m in visible if m.scope == "team"]
        if team_memories:
            blocks.append(_header("Team preferences"))
            lines = [excerpt(m.text, 300) for m in reversed(team_memories[-5:])]
            blocks.append(section("\n".join(lines) + "\n\nSearch with /memories team."))
    return blocks


def _admin_settings() -> list[dict]:
    """Describe configured behavior without exposing webhook paths, secrets or prompts."""
    from .triggers import load_triggers

    try:
        config = load_sandstorm_config() or {}
        triggers = load_triggers(config)
    except (OSError, ValueError):
        return [section("I couldn't load the project settings. Check sandstorm.json.")]
    blocks = []
    channels = config.get("channels")
    if isinstance(channels, Mapping) and channels:
        labels = [
            f"{channel} · {settings.get('starter', 'default')} · "
            f"{settings.get('model', 'default')}"
            for channel, settings in channels.items()
            if isinstance(settings, Mapping)
        ]
        if labels:
            blocks.extend([_header("Channel defaults"), section("\n".join(labels))])
    if triggers:
        lines = []
        for trigger in triggers:
            if trigger.type == "cron":
                label = f"Schedule {trigger.schedule}"
            elif trigger.type == "webhook":
                label = "Webhook with secret" if trigger.secret else "Webhook without secret"
            else:
                label = f"Reaction :{trigger.emoji}:"
            lines.append(f"{trigger.name} · {label}")
        blocks.extend([_header("Project triggers"), section("\n".join(lines))])
    return blocks


def build_home_view(
    *,
    team_id: str,
    user_id: str,
    workspace: str | None = None,
    member: dict | None = None,
    notice: str = "",
) -> dict:
    blocks = [_header("Sandstorm")]
    if notice:
        blocks.append(section(notice))
    blocks.extend(_activity(team_id, user_id, workspace or team_id))
    blocks.extend(_guide(bool(member)))
    blocks.extend(_preferences(team_id, user_id, bool(member)))
    if is_admin(member):
        blocks.extend(_admin_settings())
    blocks.append(
        section(
            "Use /cancel in the original conversation or /model to choose a model there.",
            accessory=button("Refresh", "sandstorm_refresh_home", "refresh"),
        )
    )
    return {"type": "home", "blocks": blocks}


async def publish_home_view(
    client, *, user_id: str, team_id: str, workspace: str | None = None, notice: str = ""
) -> None:
    if not user_id or not team_id:
        return
    try:
        member = await full_member(client, workspace, user_id) if workspace else None
        view = build_home_view(
            team_id=team_id, user_id=user_id, workspace=workspace, member=member, notice=notice
        )
        await client.views_publish(user_id=user_id, view=view)
    except Exception as exc:
        logger.warning("Could not publish Slack Home (%s)", type(exc).__name__)


def register_home_actions(app: AsyncApp) -> None:
    @app.action("sandstorm_refresh_home")
    @app.action("sandstorm_forget_memory")
    @app.action("sandstorm_cancel_run")
    async def manage_home(ack, body, client, context):
        await ack()
        action = body["actions"][0]
        value = action.get("value")
        user = (body.get("user") or {}).get("id")
        tenant, workspace = tenant_id(context), context.get("team_id")
        if not tenant or not workspace or not user or not value:
            return
        notice = ""
        if action["action_id"] == "sandstorm_forget_memory":
            try:
                removed = memory_store.forget_by_id(value, team_id=tenant, user_id=user)
                notice = "Forgot this preference." if removed else "Preference unavailable."
            except OSError:
                notice = "I couldn't remove that preference. Try again or contact the app owner."
        elif action["action_id"] == "sandstorm_cancel_run":
            run = store.run_store.get(value)
            if (
                run
                and run.user_id == user
                and run.team_id == tenant
                and (run.slack_workspace_id or run.team_id) == workspace
                and run.status == "running"
                and cancellation.request_cancellation(value)
            ):
                notice = "Stop requested. Refresh to see the final status."
            else:
                notice = "No active run available to stop."
        await publish_home_view(
            client, user_id=user, team_id=tenant, workspace=workspace, notice=notice
        )
