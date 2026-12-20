"""Private previews and owner-only controls for Slack routines."""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from time import time
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .routine_time import parse_plan, routine_request
from .routines import Routine, RoutineStore
from .slack_apps import app_request
from .slack_blocks import button, section
from .slack_routines import can_deliver, routine_policy
from .slack_search import sensitive

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

logger = logging.getLogger(__name__)
_LIST = {"my routines", "list routines"}
_HERE = re.compile(r"^(?:(?:can|could) you )?(?:please )?schedule\s+here(?:\s+|$)", re.I)
_PREFIX = "sandstorm_routine_"
_STALE = "That control is no longer available. Open /routine to check your current schedules."
_EXPIRED = "Preview expired or already used. Check /routine before sending the request again."
_ACCESS = "I couldn’t verify your workspace membership. Only full members can use routines."
_CHANNEL = (
    "To schedule here, use an internal public channel that both you and Sandstorm have joined. "
    "Leave out ‘here’ for delivery by DM."
)
_HELP = (
    "Try a reminder or a task in a DM\n"
    "• Remind me in 30 minutes to check the forecast\n"
    "• Every Monday at 9am research supplier news\n"
    "To post in a public channel, use /routine here followed by the schedule and task."
)


def _when(r: Routine, stamp: int) -> str:
    try:
        zone = ZoneInfo(r.tz)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        zone = UTC  # Keep older routines manageable if the host loses zone data.
    return f"{datetime.fromtimestamp(stamp, zone):%a %d %b %Y at %H:%M} ({zone})"


def _past_due(r: Routine) -> bool:
    return r.state == "paused" and not r.repeat and r.next_at <= time()


def _actor(body: dict, team: str) -> str:
    user = body.get("user") or {}
    if not team or user.get("team_id", team) != team or len(body.get("actions") or []) != 1:
        return ""
    return user.get("id") or ""


def _details(r: Routine, *, preview: bool = False) -> list[dict]:
    # Only a validated Slack channel ID goes into mrkdwn. Keep task text literal.
    destination = "by DM"
    if r.channel:
        destination = ("· thread in " if r.thread_ts else "in ") + f"<#{r.channel}>"
    kind = "Reminder" if r.reminder else "Agent task"
    heading = f"*{kind}* {destination}"
    if not preview:
        heading += f"  ·  *{r.state.capitalize()}*"
    schedule = r.repeat or "One time"
    if r.state == "active" and r.next_at <= time():
        schedule += "\nQueued for delivery"
    elif r.state == "active":
        schedule += f"\nNext run  ·  {_when(r, r.next_at)}"
    elif r.state == "paused":
        schedule += f"  ·  {r.tz}" if r.repeat else f"  ·  {_when(r, r.next_at)}"
        if _past_due(r):
            schedule += "\nThat time has passed. Create a new schedule to try again."
    if r.last_at:
        schedule += f"\nLast run  ·  {r.last_status}  ·  {_when(r, r.last_at)}"
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": heading}},
        section(r.prompt),
        section(schedule),
    ]


def _actions(r: Routine, *, preview: bool = False) -> dict:
    value = f"{r.id}:{r.version}"
    buttons = []
    if preview:
        buttons.append({"style": "primary", **button("Schedule", _PREFIX + "confirm", value)})
        buttons.append(button("Cancel", _PREFIX + "discard", value))
    elif r.state == "active":
        buttons.append(button("Pause", _PREFIX + "pause", value))
        timing = (
            "The usual schedule continues after this run."
            if r.repeat
            else "This replaces the scheduled one-time delivery."
        )
        cost = "" if r.reminder else " This uses model and sandbox credits."
        if r.next_at > time():
            buttons.append(button("Run now", _PREFIX + "run", value, confirm=timing + cost))
    elif r.state == "paused" and not _past_due(r):
        buttons.append(button("Resume", _PREFIX + "resume", value))
    if not preview:
        buttons.append(
            button("Delete", _PREFIX + "delete", value, confirm="Remove this schedule for good?")
        )
    return {"type": "actions", "elements": buttons}


@dataclass(slots=True)
class _Preview:
    routine: Routine
    expires: int
    timer: asyncio.TimerHandle


class RoutineUI:
    def __init__(self, store: RoutineStore):
        self.store = store
        self._pending: dict[str, _Preview] = {}

    def purge(self, team: str, channel: str) -> None:
        for key, preview in list(self._pending.items()):
            r = preview.routine
            if team == r.team and (not channel or channel == r.channel):
                self._pending.pop(key).timer.cancel()

    def _preview(self, r: Routine, now: int) -> dict:
        # A timer also forgets the prompt when no further requests arrive.
        if len(self._pending) >= 256:
            self._pending.pop(next(iter(self._pending))).timer.cancel()
        ttl = min(600, r.next_at - now)
        timer = asyncio.get_running_loop().call_later(ttl, self._pending.pop, r.id, None)
        self._pending[r.id] = _Preview(r, now + ttl, timer)
        if r.reminder:
            scope = "I’ll post only this reminder text. No model, tools or files will be used."
        else:
            scope = (
                "I’ll use this task and the original thread text."
                if r.thread_ts
                else "I’ll start from this task alone, without the original thread."
            )
            scope += (
                " I can’t read attached files or use personal apps on a schedule."
                "\nEach run uses model and sandbox credits. " + routine_policy()
            )
        title = "Review your reminder" if r.reminder else "Review your task"
        return {
            "text": title,
            "blocks": [
                *_details(r, preview=True),
                section(scope + "\nConfirm within 10 minutes and before the first run."),
                _actions(r, preview=True),
            ],
        }

    def _list(self, team: str, user: str, notice: str = "") -> dict:
        routines = self.store.list(team, user)
        title = notice or ("Your routines" if routines else "You have no saved routines yet.")
        blocks = [section(title)]
        for r in routines:
            blocks.extend(_details(r))
            if r.state != "running":
                blocks.append(_actions(r))
        blocks.append(section(_HELP))
        return {"text": title, "blocks": blocks}

    async def _change(self, client, team: str, user: str, action: dict) -> dict:
        op = action["action_id"].removeprefix(_PREFIX)
        value = action.get("value")
        if not isinstance(value, str) or not re.fullmatch(r"[\w-]{1,80}:[1-9]\d{0,15}", value):
            return {"text": _STALE}
        key, version = value.split(":")
        if op in ("confirm", "discard"):
            pending = self._pending.get(key)
            if not pending:
                return {"text": _EXPIRED}
            r = pending.routine
        else:
            r = self.store.get(team, user, key)
        if not r or (r.team, r.user, str(r.version)) != (team, user, version):
            return {"text": _STALE}
        destination = r.channel if op in ("confirm", "run", "resume") else ""
        if not await can_deliver(client, team, user, destination):
            return {"text": _CHANNEL if destination else _ACCESS}
        now = int(time())
        if op in ("confirm", "discard"):
            # Consume only after verifying ownership, with no await before the write.
            entry = self._pending.pop(key, None)
            if not entry:
                return {"text": _EXPIRED}
            entry.timer.cancel()
            if now >= entry.expires:
                return {"text": _EXPIRED}
            if op == "discard":
                return {"text": "Cancelled. Nothing was scheduled.", "replace_original": True}
            if not self.store.add(r):
                return {"text": _STALE}
            return {
                "text": "Scheduled. Use /routine to manage your routines.",
                "blocks": [section("Scheduled"), *_details(r), _actions(r)],
                "replace_original": True,
            }
        if not self.store.change(r, op, now=now):
            return {"text": _STALE}
        notice = {"run": "Queued.", "resume": "Resumed.", "delete": "Deleted.", "pause": "Paused."}
        return {**self._list(team, user, notice[op]), "replace_original": True}

    async def _reply(
        self,
        client,
        team: str,
        user: str,
        text: str = "",
        *,
        channel: str = "",
        thread_ts: str = "",
        shared: bool = False,
        action: dict | None = None,
    ) -> dict:
        if not team or not user:
            return {"text": _ACCESS}
        try:
            async with asyncio.timeout(10):
                if action is not None:
                    return await self._change(client, team, user, action)
                text = text.strip()
                here = _HERE.match(text) or re.match(r"^here(?:\s+|$)", text, re.I)
                if here and (shared or not re.fullmatch(r"C[A-Z0-9]+", channel)):
                    return {"text": _CHANNEL}
                if not here:
                    channel = thread_ts = ""
                member = await can_deliver(client, team, user, channel)
                if not member:
                    return {"text": _CHANNEL if channel else _ACCESS}
                if text.casefold() in _LIST | {"", "list"}:
                    return self._list(team, user)
                if len(text) > 1500:
                    return {"text": "Keep the schedule and task under 1,500 characters."}
                if sensitive(text):
                    return {"text": "Remove possible credentials and try again."}
                tz, now = member.get("tz") or "UTC", int(time())
                plan = parse_plan(text[here.end() :] if here else text, tz=tz, now=now)
                task = re.sub(r"^follow up (?:on )?", "", plan.prompt, flags=re.I)
                if not plan.reminder and app_request(task):
                    return {
                        "text": "Personal apps are only available in live DMs. "
                        "Try a reminder instead, like ‘Remind me in 1 hour to check Gmail’."
                    }
                routine = Routine(
                    id=secrets.token_urlsafe(16),
                    team=team,
                    user=user,
                    channel=channel,
                    thread_ts=thread_ts,
                    prompt=plan.prompt,
                    tz=tz,
                    next_at=plan.next_at,
                    repeat=plan.repeat,
                    reminder=plan.reminder,
                )
                return self._preview(routine, now)
        except ValueError as exc:
            return {"text": str(exc)}
        except Exception as exc:
            logger.warning("Slack routines unavailable (%s)", type(exc).__name__)
            return {"text": "I couldn’t check your routines. Try /routine again in a minute."}

    async def handle(self, client, event: dict, context, prompt: str, *, shared: bool) -> bool:
        text = prompt.strip()
        if text.casefold() not in _LIST and not _HERE.match(text) and not routine_request(text):
            return False
        channel, user = event["channel"], event["user"]
        reply = await self._reply(
            client,
            context.get("team_id"),
            user,
            text,
            channel=channel,
            thread_ts=event.get("thread_ts") or "",
            shared=shared,
        )
        if channel.startswith("D"):
            await client.chat_postMessage(
                channel=channel, thread_ts=event.get("thread_ts") or event["ts"], **reply
            )
        else:
            await client.chat_postEphemeral(channel=channel, user=user, **reply)
        return True

    def register(self, app: AsyncApp) -> None:
        @app.command("/routine")
        async def routine(ack, command, client, respond):
            await ack()
            reply = await self._reply(
                client,
                command.get("team_id"),
                command.get("user_id"),
                command.get("text") or "",
                channel=command.get("channel_id") or "",
            )
            await respond(**reply, response_type="ephemeral")

        @app.action("sandstorm_routines_home")
        async def home(ack, client, context, body):
            await ack()
            team = context.get("team_id")
            if user := _actor(body, team):
                reply = await self._reply(client, team, user)
                await client.chat_postMessage(channel=user, **reply)

        @app.action(re.compile(r"^sandstorm_routine_(confirm|discard|pause|resume|delete|run)$"))
        async def change(ack, body, client, context, respond):
            await ack()
            if body.get("response_url"):
                team = context.get("team_id")
                reply = await self._reply(
                    client, team, _actor(body, team), action=body["actions"][0]
                )
                reply.setdefault("replace_original", False)
                await respond(**reply, response_type="ephemeral")
