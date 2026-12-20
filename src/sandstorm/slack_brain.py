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
from .slack_decisions import DecisionRequest, decision_buttons, decision_request, recent_replies
from .slack_search import (
    Evidence,
    live_search,
    private_sources,
    search_intent,
    sensitive,
    source_blocks,
    source_url,
)

logger = logging.getLogger(__name__)
_MAX_SOURCES = 5
_TS = re.compile(r"[0-9]{1,12}\.[0-9]{1,6}")
_FILTER = re.compile(r'(?:^|\s)(?:-?\w+:\S|[<"][#@]|"\S|-\w)', re.I)
_HELP = (
    "Use /brain to see recent decisions, owners, processes and facts. "
    "Try /brain launch or /brain owner. DM me Plan ID to draft a rollout or Check ID "
    "to review replies to a decision. The author or a workspace admin can use "
    "/brain correct ID new text or /brain forget ID. Editing or deleting the source in "
    "Slack also updates the brain."
)


def brain_enabled() -> bool:
    return os.environ.get("SANDSTORM_SLACK_BRAIN", "1") == "1"


def daily_limit() -> int:
    raw = os.environ.get("SANDSTORM_BRAIN_DAILY_LIMIT", "0").strip()
    if not raw.isdigit() or not 0 <= int(raw) <= 100_000:
        raise ValueError("SANDSTORM_BRAIN_DAILY_LIMIT must be an integer from 0 to 100000.")
    return int(raw)


def _internal_public(channel: dict, team: str, channel_id: str) -> bool:
    """A C prefix alone proves neither current membership nor visibility."""
    return (
        channel.get("id") == channel_id
        and channel.get("is_channel") is True
        and channel.get("is_private") is False
        and channel.get("is_archived") is False
        and channel.get("is_shared") is False
        and not channel.get("is_org_shared")
        and not channel.get("is_ext_shared")
        and not channel.get("is_pending_ext_shared")
        and not channel.get("pending_shared")
        and (channel.get("context_team_id") or team) == team
        and not (set(channel.get("shared_team_ids") or []) - {team})
    )


async def _joined(client, channel: str) -> bool:
    """Some conversations.info responses omit is_member. Check the bot's own memberships."""
    cursor = None
    for _ in range(3):
        page = await client.users_conversations(
            types="public_channel", exclude_archived=True, limit=200, cursor=cursor
        )
        if any(c.get("id") == channel for c in page.get("channels") or []):
            return True
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    # A missing or truncated listing cannot prove the bot has left.
    return False


async def _member(client, team: str, user_id: str) -> dict | None:
    """Only full internal workspace members have access to all local public channels."""
    if not team or not user_id:
        return None
    response = await client.users_info(user=user_id)
    user = response.get("user") or {}
    if (
        user.get("id") != user_id
        or user.get("team_id") != team
        or user.get("is_restricted") is not False
        or user.get("is_ultra_restricted") is not False
        or user.get("deleted") is not False
        or user.get("is_bot") is not False
        or user.get("is_stranger")
        or user.get("is_app_user")
    ):
        return None
    return user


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

    async def _public(self, client, team: str, channel: str) -> bool:
        try:
            result = await client.conversations_info(channel=channel)
        except Exception as exc:
            if (getattr(exc, "response", None) or {}).get("error") in (
                "channel_not_found",
                "not_in_channel",
            ):
                self.invalidate(team, channel)
            return False
        info = result.get("channel") or {}
        if info.get("id") != channel:
            return False
        if info.get("is_member") is False or any(
            info.get(flag)
            for flag in (
                "is_private",
                "is_archived",
                "is_shared",
                "is_ext_shared",
                "is_org_shared",
                "is_pending_ext_shared",
                "pending_shared",
            )
        ):
            self.invalidate(team, channel)
            return False
        if not _internal_public(info, team, channel):
            return False
        if "is_member" in info:
            return info["is_member"] is True
        try:
            return await _joined(client, channel)
        except Exception:
            return False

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
                if not await self._public(client, team, channel):
                    return
                if not await _member(client, team, author):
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
            )
        except Exception as exc:
            if (getattr(exc, "response", None) or {}).get("error") == "message_not_found":
                self.store.delete_source(team, channel, ts)
            return None

    async def _verified(self, client, team: str, facts: Iterable[Fact]) -> list[Evidence]:
        facts = list(facts)[:_MAX_SOURCES]
        channels = {fact.channel_id for fact in facts}
        checks = await asyncio.gather(*(self._public(client, team, c) for c in channels))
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
            if self.enabled and fact:
                known[fact.id] = fact
            elif not fact or not fact.corrected_by:
                other.append(source)
        if not self.enabled:
            return other
        dm = channel.startswith("D")
        # Slack alone interprets search operators, mentions and quoted phrases.
        if not _FILTER.search(query):
            if not dm:
                for fact in self.store.search(team, query, channel_id=channel, limit=3):
                    known.setdefault(fact.id, fact)
            for fact in self.store.search(team, query, limit=_MAX_SOURCES):
                known.setdefault(fact.id, fact)
        if not known or not await _member(client, team, event["user"]):
            return other
        if not dm and not await self._public(client, team, channel):
            return [item for item in other if item.channel == channel]
        matches = [
            fact
            for fact in known.values()
            if fact.channel_id != channel or fact.message_ts != event["ts"]
        ]
        if not dm:
            matches.sort(key=lambda fact: fact.channel_id != channel)
        return await self._verified(client, team, matches) + other

    async def command(self, client, command: dict, respond) -> None:
        """Browse privately. Only a source's author or a workspace admin can change it."""
        if not self.enabled:
            await respond(text="The company brain is disabled.")
            return
        team = command.get("team_id", "")
        channel = command.get("channel_id", "")
        user_id = command.get("user_id", "")
        raw = (command.get("text") or "").strip()
        if raw.lower() == "help":
            await respond(text=_HELP)
            return
        user = await _member(client, team, user_id)
        if (
            not user
            or not channel
            or (not channel.startswith("D") and not await self._public(client, team, channel))
        ):
            await respond(text="Use /brain as a workspace member in a DM with Sandstorm.")
            return
        verb, _, args = raw.partition(" ")
        if verb in ("correct", "forget"):
            fact_id, _, replacement = args.strip().partition(" ")
            replacement = replacement.strip()
            if (verb == "correct" and not 1 <= len(replacement) <= 512) or (
                verb == "forget" and replacement
            ):
                await respond(text=_HELP)
                return
            fact = self.store.get(team, fact_id)
            admin = user.get("is_admin") is True or user.get("is_owner") is True
            if not fact or not (admin or fact.author_id == user_id):
                await respond(
                    text="Only the source author or a workspace admin can change this entry."
                )
                return
            if verb == "forget":
                ok = self.store.forget(team, fact_id, user_id=user_id, is_admin=admin)
                status = "Forgot this entry. The original Slack message is unchanged."
            else:
                if sensitive(replacement):
                    await respond(text="Remove sensitive information before saving a correction.")
                    return
                if not await self._verified(client, team, [fact]):
                    await respond(text="The source is no longer available.")
                    return
                ok = self.store.correct(
                    team, fact_id, user_id=user_id, text=replacement, is_admin=admin
                )
                status = "Updated this entry for the workspace. The Slack source is unchanged."
            await respond(text=status if ok else "This entry is no longer available.")
            return

        facts = self.store.search(team, raw, limit=_MAX_SOURCES)
        sources = await self._verified(client, team, facts)
        blocks = []
        for item, block in zip(sources, source_blocks(sources), strict=True):
            blocks.append(block)
            if item.kind == "decision" and item.fact_id:
                blocks.append(decision_buttons(team, user_id, item.fact_id))
        if not blocks:
            await respond(text=f"No matching, accessible company knowledge yet. {_HELP}")
            return
        blocks.append({"type": "section", "text": {"type": "plain_text", "text": _HELP}})
        await respond(text="Company brain", blocks=blocks, response_type="ephemeral")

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
        if not intent or not await _member(client, team, user):
            return None
        fact = self.store.get(team, intent.fact_id)
        if not fact or fact.kind != "decision" or not await self._verified(client, team, [fact]):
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
        if not await _member(client, team, message["user"]):
            return None
        if fact:
            return await self._read(client, fact)
        permalink = await client.chat_getPermalink(channel=channel, message_ts=ts)
        url = source_url(permalink.get("permalink", ""), channel, ts)
        if not url:
            return None
        return Evidence(channel, ts, url, message["text"].strip()[:1500], "update")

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
            or not await _member(client, team, event["user"])
        ):
            return []
        sources = await self._verified(client, team, [fact])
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
            if not shared and self.enabled:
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
            if len(target) < _MAX_SOURCES:
                target.append(source)
        if personal:
            try:
                await private_sources(
                    client,
                    event,
                    personal,
                    "Related public messages, just for you. Ask in a DM to combine these sources.",
                )
            except Exception:
                # Ephemeral delivery is best effort. Never fall back to a public response.
                logger.warning("Could not deliver private source links")
        if not visible and (explicit or personal):
            if not personal:
                await private_sources(
                    client, event, [], reason or "I found no matching public messages."
                )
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
            elif fact:
                # This live search hit has since been classified or corrected.
                return False
        if not known:
            return True
        if not await _member(client, team, user):
            return False
        current = await self._verified(client, team, known)
        return current == [source for source in sources if source.fact_id]
