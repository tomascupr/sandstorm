"""Run confirmed Slack routines on the installation's long-lived event loop."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager, suppress
from functools import partial
from typing import TYPE_CHECKING

from .routines import Routine, RoutineStore
from .slack_access import full_member, public_membership
from .slack_approvals import approval_tools
from .slack_blocks import section

if TYPE_CHECKING:
    from .slack_agent import SlackAgent

logger = logging.getLogger(__name__)


def routine_tools() -> list[str]:
    value = os.getenv("SANDSTORM_ROUTINE_TOOLS", "WebSearch,WebFetch")
    return list(dict.fromkeys(t.strip() for t in value.split(",") if t.strip()))


def routine_policy() -> str:
    tools = routine_tools()
    if not tools:
        return "Scheduled tasks run without tools."
    policy = "Scheduled tasks can use " + ", ".join(tools)[:300] + " where enabled."
    if approval_tools():
        policy += " I’ll still ask for any required approvals in Slack."
    return policy


async def can_deliver(client, team: str, user: str, channel: str) -> dict | None:
    """Check both memberships. A public channel may become shared between runs."""
    member = await full_member(client, team, user)
    if not member or not channel:
        return member
    if not channel.startswith("C"):
        return None
    try:
        async with asyncio.timeout(10):
            if await public_membership(client, team, channel) is not True:
                return None
            cursor = None
            seen = set()
            while True:
                page = await client.conversations_members(
                    channel=channel, limit=200, cursor=cursor
                )
                if user in (page.get("members") or []):
                    return member
                cursor = (page.get("response_metadata") or {}).get("next_cursor")
                if not cursor or cursor in seen:
                    return None
                seen.add(cursor)
    except Exception:
        return None


class RoutineWorker:
    """One worker per installation. A stopped process never retries uncertain work."""

    def __init__(self, client, agent: SlackAgent, store: RoutineStore):
        self.client = client
        self.agent = agent
        self.store = store
        self.context: dict = {}
        self.active: dict[Routine, asyncio.Task] = {}

    def purge(self, team: str, channel: str = "") -> None:
        for r, task in self.active.items():
            if team == r.team and (not channel or channel == r.channel):
                task.cancel()
        self.store.purge(team, channel)

    async def _deliver(self, r: Routine) -> str:
        member = await can_deliver(self.client, r.team, r.user, r.channel)
        if not member:
            return "access"
        title = "Reminder" if r.reminder else "Scheduled task"
        text = f"{title} · {r.prompt}"
        if r.channel:
            profile = member.get("profile") or {}
            name = profile.get("display_name") or profile.get("real_name") or r.user
            text = f"{title} from {name} · {r.prompt}"
        posted = await self.client.chat_postMessage(
            channel=r.channel or r.user,
            thread_ts=r.thread_ts or None,
            text=text,
            blocks=[section(text)],
            mrkdwn=False,
            unfurl_links=False,
            unfurl_media=False,
        )
        channel = posted.get("channel", "")
        ts = posted.get("ts")
        if not ts or (channel != r.channel if r.channel else not channel.startswith("D")):
            return "delivery"
        if r.reminder:
            return "done"
        ok = await self.agent.turn(
            {"channel": channel, "user": r.user, "ts": ts, "thread_ts": r.thread_ts or ts},
            self.client,
            self.context,
            prompt=r.prompt,
            user_id=r.user,
            shared=False,
            routine=True,
        )
        return "done" if ok else "failed"

    async def dispatch(self, candidate: Routine) -> None:
        now = int(time.time())
        r = self.store.claim(candidate, now=now)
        if not r:
            return
        status = "interrupted"
        try:
            status = await self._deliver(r)
        except Exception as exc:
            logger.warning("Routine delivery failed (%s)", type(exc).__name__)
            status = "failed"
        finally:
            saved = self.store.finish(r, now=int(time.time()), status=status)
        if saved and status != "done" and await full_member(self.client, r.team, r.user):
            reason = (
                "I couldn't verify channel access."
                if status == "access"
                else "Check what finished before trying again."
            )
            with suppress(Exception):
                await self.client.chat_postMessage(
                    channel=r.user,
                    text=f"I paused a routine. {reason} Open /routine to review it.",
                )

    def _finished(self, r: Routine, task: asyncio.Task) -> None:
        self.active.pop(r, None)
        if not task.cancelled() and task.exception():
            logger.error("Could not save routine state (%s)", type(task.exception()).__name__)

    async def tick(self) -> None:
        if not self.store.exists or len(self.active) >= 3:
            return
        if not self.context:
            auth = await self.client.auth_test()
            team, bot = auth.get("team_id"), auth.get("user_id")
            if not team or not bot:
                return
            self.store.recover(team, now=int(time.time()))
            self.context = {
                "team_id": team,
                "bot_user_id": bot,
                "enterprise_id": auth.get("enterprise_id"),
            }
        due = self.store.due(
            self.context["team_id"], now=int(time.time()), limit=3 - len(self.active)
        )
        for r in due:
            if r not in self.active:
                task = asyncio.create_task(self.dispatch(r))
                self.active[r] = task
                task.add_done_callback(partial(self._finished, r))

    async def run(self) -> None:
        try:
            while True:
                try:
                    await self.tick()
                except Exception as exc:
                    logger.warning("Could not check routines (%s)", type(exc).__name__)
                await asyncio.sleep(15)
        finally:
            for task in self.active.values():
                task.cancel()
            await asyncio.gather(*self.active.values(), return_exceptions=True)


@asynccontextmanager
async def running_routines(app):
    worker = getattr(app, "sandstorm_routines", None)
    if not worker:
        yield
        return
    task = asyncio.create_task(worker.run())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
