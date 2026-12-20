"""Resolve visible Slack authors and mentions for this response only."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable

_MENTION = re.compile(r"<@([UW][A-Z0-9]{1,24})(?:\|[^>\n]{0,80})?>")
_ID = re.compile(r"[UW][A-Z0-9]{1,24}")


def message_prompt(text: str, bot: str) -> str:
    """Apply the same mention handling to new events, thread history and reactions."""
    if bot:
        text = re.sub(rf"<@{re.escape(bot)}(?:\|[^>]*)?>", "", text)
    return text.strip()


async def display_names(
    client, messages: Iterable[tuple[str | None, str]], *, exclude: str = ""
) -> dict[str, str]:
    """Accept only already-visible (author, text) pairs. Never use profiles to grant access."""
    ids: dict[str, None] = {}
    for author, text in messages:
        if author and author != exclude and _ID.fullmatch(author):
            ids[author] = None
        for match in _MENTION.finditer(text):
            if match[1] != exclude:
                ids[match[1]] = None

    async def resolve(uid: str) -> tuple[str, str]:
        try:
            async with asyncio.timeout(2):
                result = await client.users_info(user=uid)
            user = result.get("user") or {}
            profile = user.get("profile") or {}
            name = profile.get("display_name") or profile.get("real_name")
            if user.get("id", uid) == uid and name:
                clean = " ".join(name.split()).translate(str.maketrans("", "", "<>@[]"))
                return uid, clean[:80] or uid
        except Exception:
            pass  # Profile lookups are optional and can be rate-limited.
        return uid, uid

    return dict(await asyncio.gather(*(resolve(uid) for uid in list(ids)[:20])))


def expand_mentions(text: str, names: dict[str, str]) -> str:
    """Plain text only. Never ping a person or trust an inline alias."""
    return _MENTION.sub(lambda match: names.get(match[1], match[1]), text)
