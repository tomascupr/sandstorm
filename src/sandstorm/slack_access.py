"""Slack identities and visibility checks shared by commands, Home, and knowledge reads."""

from __future__ import annotations

import asyncio


def tenant_id(context) -> str:
    """Existing personal preferences and runs follow the Enterprise Grid install."""
    return context.get("enterprise_id") or context.get("team_id") or ""


def is_admin(user: dict | None) -> bool:
    return bool(user and (user.get("is_admin") is True or user.get("is_owner") is True))


async def _joined(client, channel: str) -> bool:
    """Some conversations.info responses omit is_member. Check the bot's own memberships."""
    cursor = None
    seen: set[str] = set()
    while True:
        page = await client.users_conversations(
            types="public_channel", exclude_archived=True, limit=200, cursor=cursor
        )
        if any(c.get("id") == channel for c in page.get("channels") or []):
            return True
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor or cursor in seen:
            break
        seen.add(cursor)
    # A missing or truncated listing cannot prove the bot has left.
    return False


async def full_member(client, team: str, user_id: str) -> dict | None:
    """Only full internal workspace members have access to all local public channels."""
    if not team or not user_id:
        return None
    try:
        async with asyncio.timeout(4):
            response = await client.users_info(user=user_id)
        user = response.get("user") or {}
    except Exception:
        return None
    if (
        not isinstance(user, dict)
        or user.get("id") != user_id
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


async def public_membership(client, team: str, channel: str) -> bool | None:
    """Only True grants access. False confirms revocation. None keeps entries hidden for retry."""
    if not team or not channel:
        return None
    try:
        result = await client.conversations_info(channel=channel)
    except Exception as exc:
        error = (getattr(exc, "response", None) or {}).get("error")
        return False if error in ("channel_not_found", "not_in_channel") else None
    info = result.get("channel") or {}
    if info.get("id") != channel:
        return None
    if (
        info.get("is_member") is False
        or any(
            info.get(flag)
            for flag in (
                "is_private",
                "is_archived",
                "is_shared",
                "is_org_shared",
                "is_ext_shared",
                "is_pending_ext_shared",
                "pending_shared",
            )
        )
        or (info.get("context_team_id") or team) != team
        or set(info.get("shared_team_ids") or []) - {team}
    ):
        return False
    if info.get("is_channel") is not True or not all(
        info.get(flag) is False for flag in ("is_private", "is_archived", "is_shared")
    ):
        return None
    if "is_member" in info:
        return True if info["is_member"] is True else None
    try:
        async with asyncio.timeout(5):
            if await _joined(client, channel):
                return True
    except Exception:
        pass
    return None
