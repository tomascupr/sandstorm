"""Personal connections are managed in private Slack views, never in model prompts."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .personal_apps import PROSE_PREFIXES, AppError, PersonalApps, PersonalSession
from .slack_access import full_member
from .slack_blocks import button, excerpt, open_modal, plain, section, update_modal
from .slack_people import message_prompt

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

logger = logging.getLogger(__name__)
_LABELS = {
    "linear": "Linear",
    "notion": "Notion",
    "gmail": "Gmail",
    "googlecalendar": "Google Calendar",
    "googledrive": "Google Drive",
    "googlesheets": "Google Sheets",
    "googledocs": "Google Docs",
}
_VIEW = "sandstorm_apps"
_DISABLED = "Your operator can enable personal apps by configuring Composio for Sandstorm."
_ACCESS = "I couldn’t verify your access. Personal apps require full workspace membership."
_RETRY = "I couldn’t check your apps. Try /my-apps again in a minute."
_PATTERN = re.compile(r"my +((?:google +)?[\w.-]{1,60}):\s*(.*)", re.I | re.S)
_RESULT = "Private app result"


def apps_enabled() -> bool:
    return bool(os.getenv("SANDSTORM_COMPOSIO_API_KEY", "").strip())


def _service() -> PersonalApps:
    if not apps_enabled():
        raise AppError(_DISABLED)
    return PersonalApps(os.environ["SANDSTORM_COMPOSIO_API_KEY"])


def app_request(prompt: str) -> tuple[str, str] | None:
    """Reserve an explicit prefix. Unknown apps must not fall through to a shared account."""
    match = _PATTERN.fullmatch(prompt.strip())
    if not match:
        return None
    slug = match[1].casefold().replace(" ", "")
    if slug in PROSE_PREFIXES:
        return None
    if "google" + slug in _LABELS:
        slug = "google" + slug
    return slug, match[2].strip()


def personal_message(message: dict, bot: str) -> bool:
    text = message_prompt(message.get("text") or "", bot)
    return text == _RESULT or app_request(text) is not None


def _modal(*blocks: dict) -> dict:
    return {
        "type": "modal",
        "title": plain("My apps"),
        "callback_id": _VIEW,
        "close": plain("Close"),
        "blocks": list(blocks),
    }


def _refresh() -> dict:
    return button("Refresh", "sandstorm_apps_refresh", "list")


async def _view(client, team: str, user: str, action: dict) -> dict:
    if not await full_member(client, team, user):
        raise AppError(_ACCESS)
    service = _service()
    op, slug = action.get("action_id"), action.get("value", "")
    notice = ""
    if op in ("sandstorm_apps_connect", "sandstorm_apps_disconnect"):
        if slug not in service.slugs:
            raise AppError("That app isn’t available. Reopen /my-apps.")
        label = _LABELS.get(slug, slug)
        if op == "sandstorm_apps_connect":
            url = await service.connect(team, user, slug)
            return _modal(
                section(
                    f"Choose your {label} account and check the permissions before continuing. "
                    "Composio manages the connection. Keep this link private.",
                    accessory={**button("Continue", "sandstorm_apps_link", "open"), "url": url},
                ),
                section(
                    "When you finish in the browser, come back and refresh.", accessory=_refresh()
                ),
            )
        await service.disconnect(team, user, slug)
        notice = f"Disconnected {label}.\n\n"

    connected = await service.connected(team, user)
    blocks = [
        section(
            notice + "Read from one account at a time in a DM. Try “My Linear: Which issues "
            "are assigned to me?” Include the app name in each request.",
            accessory=_refresh(),
        ),
        section(
            "Composio manages sign-in. Sandstorm sends results to your model and sandbox. "
            "Personal apps stay out of channel work and routines."
        ),
    ]
    for slug in service.slugs:
        label = _LABELS.get(slug, slug)
        if slug in connected:
            control = button(
                "Disconnect",
                "sandstorm_apps_disconnect",
                slug,
                confirm=f"Remove your {label} connections from this Sandstorm installation? "
                "Earlier Slack messages will stay in place.",
            )
            label += "  ·  Connected"
        else:
            control = button("Connect", "sandstorm_apps_connect", slug)
        blocks.append(section(label, accessory=control))
    return _modal(*blocks)


def register_apps(app: AsyncApp) -> None:
    @app.command("/my-apps")
    @app.action("sandstorm_apps_home")
    @app.action(re.compile(r"^sandstorm_apps_(connect|disconnect|refresh)$"))
    async def manage(ack, body, client, context, respond):
        await ack()
        team = context.get("team_id") or ""
        user = body.get("user_id") or (body.get("user") or {}).get("id", "")
        action = (body.get("actions") or [{}])[0]
        loading = _modal(section("Checking your connections…"))
        if body.get("command") or action.get("action_id") == "sandstorm_apps_home":
            target = await open_modal(client, body, loading)
        else:
            view = body.get("view") or {}
            if view.get("callback_id") != _VIEW or not view.get("hash"):
                return
            # A stale click must not disconnect an account added since the last refresh.
            target = await update_modal(client, view, loading)
        if not target:
            if body.get("response_url"):
                await respond(text=_RETRY, response_type="ephemeral", replace_original=False)
            return
        try:
            async with asyncio.timeout(30):
                result = await _view(client, team, user, action)
        except AppError as exc:
            result = _modal(section(str(exc), accessory=_refresh()))
        except Exception as exc:
            logger.warning("Personal apps unavailable (%s)", type(exc).__name__)
            result = _modal(section(_RETRY, accessory=_refresh()))
        await update_modal(client, target, result)

    @app.action("sandstorm_apps_link")
    async def follow_link(ack):
        await ack()


@dataclass(repr=False)
class PersonalLookup:
    session: PersonalSession
    rules: list[str]
    approve: Callable[[str, dict], Awaitable[bool]]

    @property
    def tools(self) -> list[dict]:
        return self.session.tools

    async def execute(self, name: str, arguments: dict) -> str:
        tool = "mcp__personal__" + name
        gated = any(rule in ("*", "mcp__personal__*", tool) for rule in self.rules)
        if gated and not await self.approve(tool, arguments):
            raise AppError("Personal lookup declined.")
        return await self.session.execute(name, arguments)


async def open_personal(client, team: str, user: str, slug: str) -> PersonalSession:
    if not await full_member(client, team, user):
        raise AppError(_ACCESS)
    service = _service()
    if slug not in service.slugs:
        raise AppError("Choose an available app in /my-apps.")
    return await service.open(team, user, slug)


async def deliver_personal(client, channel: str, thread_ts: str, slug: str, answer: str) -> None:
    """Use literal text and a neutral fallback for notifications and later thread reads."""
    text = excerpt(answer.strip(), 12_000)
    blocks = [section(text[i : i + 2800]) for i in range(0, len(text), 2800)]
    label = _LABELS.get(slug, slug)
    blocks.append(
        {
            "type": "context",
            "elements": [
                plain(f"Start each new question with “My {label}:” to use this account.")
            ],
        }
    )
    await client.chat_postMessage(
        channel=channel,
        thread_ts=thread_ts,
        text=_RESULT,
        blocks=blocks,
        mrkdwn=False,
        unfurl_links=False,
        unfurl_media=False,
    )
