"""Learn source pointers from public Slack events. Read the actual messages on demand."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Iterable
from decimal import Decimal
from pathlib import Path

from .brain import BrainStore, Fact
from .brain_extract import ClassificationUnavailable, classify, local_candidate, model_available
from .slack_access import full_member, public_membership
from .slack_decisions import DecisionRequest, decision_request, recent_replies
from .slack_search import (
    Evidence,
    live_search,
    private_sources,
    search_intent,
    sensitive,
    source_url,
)

logger = logging.getLogger(__name__)
MAX_SOURCES = 5
_TS = re.compile(r"[0-9]{1,12}\.[0-9]{1,6}")
_FILTER = re.compile(r'(?:^|\s)(?:-?\w+:\S|[<"][#@]|"\S|-\w)', re.I)


def brain_enabled() -> bool:
    return os.environ.get("SANDSTORM_SLACK_BRAIN", "1") == "1"


def daily_limit() -> int:
    raw = os.environ.get("SANDSTORM_BRAIN_DAILY_LIMIT", "0").strip()
    if not raw.isdigit() or not 0 <= int(raw) <= 100_000:
        raise ValueError("SANDSTORM_BRAIN_DAILY_LIMIT must be an integer from 0 to 100000.")
    return int(raw)


class SlackBrain:
    """Scope knowledge by workspace, even for an enterprise-wide Slack installation."""

    def __init__(self, path: str | Path = ".sandstorm/brain.sqlite3") -> None:
        self.enabled = brain_enabled()
        self.daily_limit = daily_limit()
        self.path = Path(path)
        self.store = BrainStore(path)
        self._learning: dict[tuple[str, str, str], str] = {}
        self._slots = asyncio.Semaphore(4)

    def invalidate(self, team: str, channel: str | None = None) -> None:
        """Invalidate outstanding classifications too, even during an API request."""
        for key in list(self._learning):
            if key[0] == team and (not channel or key[1] == channel):
                del self._learning[key]
        if self.path.is_file():
            if channel:
                self.store.purge_channel(team, channel)
            else:
                self.store.purge_team(team)

    async def public_channel(self, client, team: str, channel: str) -> bool:
        member = await public_membership(client, team, channel)
        if member is False:
            self.invalidate(team, channel)
        return member is True

    async def observe(self, client, event: dict, team: str, *, shared: bool, bot: str) -> None:
        """Never respond, call tools, open a sandbox or subscribe to private traffic here."""
        channel = event.get("channel", "")
        if not team or not channel:
            return
        subtype = event.get("subtype")
        if shared or subtype in ("channel_convert_to_private", "channel_archive"):
            self.invalidate(team, channel)
            return
        if event.get("channel_type") not in (None, "channel") or not channel.startswith("C"):
            return
        if subtype == "message_deleted":
            ts = event.get("deleted_ts") or ""
            if _TS.fullmatch(ts):
                self._learning.pop((team, channel, ts), None)
                if self.enabled or self.path.is_file():
                    self.store.delete_source(team, channel, ts)
            return
        edited = subtype == "message_changed"
        # Slack's edit payload can omit channel_type. Live membership and public
        # visibility are still required before classifying a replacement.
        if not self.enabled or (not edited and event.get("channel_type") != "channel"):
            return
        message = (event.get("message") or {}) if edited else event
        ts = message.get("ts") or ""
        revision = (message.get("edited") or {}).get("ts") or ts
        if not _TS.fullmatch(ts) or not _TS.fullmatch(revision):
            return
        author = message.get("user")
        text = (message.get("text") or "").strip()
        key = (team, channel, ts)
        if key in self._learning and Decimal(self._learning[key]) >= Decimal(revision):
            return
        if (
            not author
            or author == bot
            or message.get("bot_id")
            or message.get("app_id")
            or message.get("subtype") not in (None, "thread_broadcast")
            or message.get("team", team) != team
            or (bot and f"<@{bot}" in text)
        ):
            if edited:
                self._learning.pop(key, None)
                self.store.discard(*key, revision=revision)
            return
        candidate = local_candidate(text)
        can_classify = bool(self.daily_limit and model_available())
        if not candidate or (not candidate.certain and not can_classify):
            if edited:
                self._learning.pop(key, None)
                self.store.discard(*key, revision=revision)
            return

        self._learning[key] = revision
        try:
            async with self._slots, asyncio.timeout(18):
                if not await self.public_channel(client, team, channel):
                    return
                if not await full_member(client, team, author):
                    return
                if self._learning.get(key) != revision:
                    return
                if can_classify and self.store.reserve_extraction(
                    *key, revision=revision, daily_limit=self.daily_limit
                ):
                    try:
                        candidate = await classify(text, candidate)
                    except ClassificationUnavailable:
                        logger.warning("Brain classification unavailable, using local signals")
                    if self._learning.get(key) != revision:
                        return
                if candidate and candidate.certain:
                    self.store.observe(
                        *key,
                        revision=revision,
                        author_id=author,
                        kind=candidate.kind,
                        text=candidate.tags,
                        subject=candidate.subject,
                    )
                elif edited or self.daily_limit:
                    self.store.discard(*key, revision=revision)
        finally:
            if self._learning.get(key) == revision:
                self._learning.pop(key)

    async def _read(self, client, fact: Fact) -> Evidence | None:
        """Check exact message identity, author and edit generation before every use."""
        team, channel, ts = fact.team_id, fact.channel_id, fact.message_ts
        try:
            result = await client.reactions_get(channel=channel, timestamp=ts)
            message = result.get("message") or {}
            if (
                result.get("channel") != channel
                or message.get("ts") != ts
                or message.get("user") != fact.author_id
                or message.get("team", team) != team
                or message.get("bot_id")
            ):
                return None
            revision = (message.get("edited") or {}).get("ts") or ts
            if revision != fact.revision:
                # A missed edit must not cause a stale correction to be returned.
                if _TS.fullmatch(revision) and Decimal(revision) > Decimal(fact.revision):
                    self.store.discard(
                        team, channel, ts, revision=fact.revision, invalidate_current=True
                    )
                return None
            text = fact.text if fact.corrected_by else (message.get("text") or "").strip()
            if not text or sensitive(text):
                return None
            permalink = await client.chat_getPermalink(channel=channel, message_ts=ts)
            url = source_url(permalink.get("permalink", ""), channel, ts)
            if not url:
                return None
            return Evidence(
                channel,
                ts,
                url,
                text[:1500],
                fact.kind,
                fact.id,
                bool(fact.corrected_by),
                thread_ts=message.get("thread_ts") or ts,
                author_id=fact.corrected_by or fact.author_id,
            )
        except Exception as exc:
            if (getattr(exc, "response", None) or {}).get("error") == "message_not_found":
                self.store.delete_source(team, channel, ts)
            return None

    async def verified(self, client, team: str, facts: Iterable[Fact]) -> list[Evidence]:
        facts = list(facts)[:MAX_SOURCES]
        channels = {fact.channel_id for fact in facts}
        checks = await asyncio.gather(*(self.public_channel(client, team, c) for c in channels))
        allowed = {c for c, ok in zip(channels, checks, strict=True) if ok}
        readable = [fact for fact in facts if fact.channel_id in allowed]
        sources = await asyncio.gather(*(self._read(client, fact) for fact in readable))
        # A correction or forget may land during any of the Slack reads.
        current = self.store.source_states((team, f.channel_id, f.message_ts) for f in readable)
        return [
            source
            for fact, source in zip(readable, sources, strict=True)
            if source and current.get((team, fact.channel_id, fact.message_ts)) == fact
        ]

    def _allow_live_hit(self, fact: Fact | None) -> bool:
        # Even with learning off, never let a raw search hit undo a correction.
        # Forgotten sources are absent from source_states and are excluded by callers.
        return fact is None or (not self.enabled and not fact.corrected_by)

    async def combine(
        self, client, team: str, event: dict, query: str, live: list[Evidence]
    ) -> list[Evidence]:
        """Prioritize relevant local records, without persisting any live search data."""
        if not self.path.is_file():
            return live
        channel = event["channel"]
        other: list[Evidence] = []
        known: dict[str, Fact] = {}
        states = self.store.source_states((team, s.channel, s.ts) for s in live)
        for source in live:
            key = (team, source.channel, source.ts)
            if key not in states:
                continue
            fact = states[key]
            if self._allow_live_hit(fact):
                other.append(source)
            elif self.enabled and fact:
                known[fact.id] = fact
        if not self.enabled:
            return other
        dm = channel.startswith("D")
        # Slack alone interprets search operators, mentions and quoted phrases.
        if not _FILTER.search(query):
            if not dm:
                for fact in self.store.search(team, query, channel_id=channel, limit=3):
                    known.setdefault(fact.id, fact)
            for fact in self.store.search(team, query, limit=MAX_SOURCES):
                known.setdefault(fact.id, fact)
        if not known or not await full_member(client, team, event["user"]):
            return other
        if not dm and not await self.public_channel(client, team, channel):
            return [item for item in other if item.channel == channel]
        matches = [
            fact
            for fact in known.values()
            if fact.channel_id != channel or fact.message_ts != event["ts"]
        ]
        if not dm:
            matches.sort(key=lambda fact: fact.channel_id != channel)
        return await self.verified(client, team, matches) + other

    async def open_decision_dm(self, client, team: str, user: str, action: dict) -> dict | None:
        """Start a thread with the clicking member, regardless of the slash command channel."""
        verb = action["action_id"].rsplit("_", 1)[-1]
        value = (action.get("value") or "").split(":")
        if (
            not self.enabled
            or not self.path.is_file()
            or len(value) != 3
            or value[:2] != [team, user]
            or not re.fullmatch(r"[UW][A-Z0-9]+", user)
        ):
            return None
        prompt = f"{verb.capitalize()} {value[-1]}"
        intent = decision_request(prompt)
        if not intent or not await full_member(client, team, user):
            return None
        fact = self.store.get(team, intent.fact_id)
        if not fact or fact.kind != "decision" or not await self.verified(client, team, [fact]):
            return None
        # chat:write opens the bot's 1:1 conversation when addressed to a user ID.
        title = "Progress check" if intent.check else "Rollout plan"
        result = await client.chat_postMessage(
            channel=user, text=f"{title} for decision {fact.id}. I'll reply in this thread."
        )
        channel = result.get("channel") or ""
        ts = result.get("ts") or ""
        if not re.fullmatch(r"D[A-Z0-9]+", channel) or not _TS.fullmatch(ts):
            return None
        return {
            "type": "message",
            "channel_type": "im",
            "channel": channel,
            "ts": ts,
            "user": user,
            "text": prompt,
        }

    async def _reply(
        self, client, team: str, channel: str, message: dict, fact: Fact | None
    ) -> Evidence | None:
        ts = message["ts"]
        if not await full_member(client, team, message["user"]):
            return None
        if fact:
            return await self._read(client, fact)
        permalink = await client.chat_getPermalink(channel=channel, message_ts=ts)
        url = source_url(permalink.get("permalink", ""), channel, ts)
        if not url:
            return None
        return Evidence(
            channel, ts, url, message["text"].strip()[:1500], "update", author_id=message["user"]
        )

    async def _decision_sources(
        self, client, team: str, event: dict, decision: DecisionRequest
    ) -> list[Evidence]:
        """A DM or the decision's channel can receive the verified plan and updates."""
        if not self.enabled or not self.path.is_file():
            return []
        fact = self.store.get(team, decision.fact_id)
        channel = event["channel"]
        dm = channel.startswith("D") and event.get("channel_type", "im") == "im"
        if (
            not fact
            or fact.kind != "decision"
            or (not dm and channel != fact.channel_id)
            or not await full_member(client, team, event["user"])
        ):
            return []
        sources = await self.verified(client, team, [fact])
        if not decision.check or not sources:
            return sources
        thread = sources[0].thread_ts
        if not thread or not _TS.fullmatch(thread):
            return []
        page = await client.conversations_replies(
            channel=fact.channel_id,
            ts=thread,
            oldest=fact.message_ts,
            inclusive=False,
            limit=100,
        )
        # Replies arrive oldest first. A truncated page can omit the latest blocker.
        if (
            not isinstance(page.get("messages"), list)
            or page.get("has_more")
            or (page.get("response_metadata") or {}).get("next_cursor")
        ):
            return []
        replies = recent_replies(
            page["messages"],
            team=team,
            channel=fact.channel_id,
            thread_ts=thread,
            decision_ts=fact.message_ts,
            event_ts=event["ts"],
        )
        # Honor corrections and explicit forgets on updates as well as the decision.
        messages = {(team, fact.channel_id, reply["ts"]): reply for reply in replies}
        states = self.store.source_states(messages)
        updates = await asyncio.gather(
            *(
                self._reply(client, team, fact.channel_id, messages[k], f)
                for k, f in states.items()
            )
        )
        states[(team, fact.channel_id, fact.message_ts)] = fact
        if self.store.source_states(states) != states:
            return []
        return sources + [source for source in updates if source]

    async def lookup(
        self, client, team: str, event: dict, prompt: str, *, shared: bool
    ) -> list[Evidence] | None:
        """Return evidence for the audience. None means the turn was handled privately."""
        decision = decision_request(prompt)
        if decision:
            if not self.enabled:
                await private_sources(
                    client,
                    event,
                    [],
                    "Company knowledge is disabled. Share the decision in this thread instead.",
                )
                return None
            if not shared:
                try:
                    async with asyncio.timeout(10):
                        sources = await self._decision_sources(client, team, event, decision)
                    if sources:
                        return sources
                except Exception:
                    logger.warning("Could not verify the decision thread")
            await private_sources(
                client,
                event,
                [],
                "I couldn't verify this decision here. Use /brain in a DM to find a current "
                "decision ID, then send Plan ID or Check ID in the DM or its source channel.",
            )
            return None
        query, explicit = search_intent(prompt, files=bool(event.get("files")))
        if query is None:
            return []
        if shared or not query or len(query) > 500 or sensitive(query):
            if not explicit:
                return []
            reason = (
                "I use only this thread in shared channels."
                if shared
                else "Try a short question without secrets, such as “Search Slack: launch dates”."
            )
            await private_sources(client, event, [], reason)
            return None

        live, reason = await live_search(client, event, query, team)
        try:
            async with asyncio.timeout(6):
                found = await self.combine(client, team, event, query, live)
        except Exception:
            # Don't use live matches when a correction or a deletion could supersede them.
            logger.warning("Could not verify workspace evidence")
            found = []
            reason = "I couldn't verify the sources. Please try again."
        channel = event["channel"]
        dm = channel.startswith("D") and event.get("channel_type", "im") == "im"
        visible: list[Evidence] = []
        personal: list[Evidence] = []
        seen = set()
        for source in found:
            if source.url in seen:
                continue
            seen.add(source.url)
            target = visible if dm or channel == source.channel else personal
            if len(target) < MAX_SOURCES:
                target.append(source)
        if personal:
            await private_sources(
                client,
                event,
                personal,
                "Related public messages, just for you. Ask in a DM to combine these sources.",
                only_reply=not visible,
            )
        elif explicit and not visible:
            await private_sources(
                client, event, [], reason or "I found no matching public messages."
            )
        if not visible and (explicit or personal):
            return None
        return visible

    async def still_visible(
        self,
        client,
        team: str,
        user: str,
        sources: list[Evidence],
        *,
        event: dict | None = None,
        prompt: str = "",
    ) -> bool:
        """During inference a person can edit, revoke, or remove a source."""
        if decision := decision_request(prompt):
            if not event or event.get("user") != user:
                return False
            return sources == await self._decision_sources(client, team, event, decision)
        live = [source for source in sources if not source.fact_id]
        if live:
            if not event or event.get("user") != user:
                return False
            query, _ = search_intent(prompt, files=bool(event.get("files")))
            if not query:
                return False
            refreshed, _ = await live_search(client, event, query, team)
            if not all(source in refreshed for source in live):
                return False
        if not self.path.is_file():
            return not any(source.fact_id for source in sources)
        states = self.store.source_states((team, s.channel, s.ts) for s in sources)
        known: list[Fact] = []
        for source in sources:
            key = (team, source.channel, source.ts)
            if key not in states:
                return False
            fact = states[key]
            if source.fact_id:
                if not fact or fact.id != source.fact_id:
                    return False
                known.append(fact)
            elif not self._allow_live_hit(fact):
                # Apply the same rule as combine() if a classification landed mid-run.
                return False
        if not known:
            return True
        if not await full_member(client, team, user):
            return False
        current = await self.verified(client, team, known)
        return current == [source for source in sources if source.fact_id]
