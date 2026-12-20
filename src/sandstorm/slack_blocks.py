"""Bound user-provided text and display it literally in Slack Block Kit."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def excerpt(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def plain(text: str, limit: int = 3000) -> dict:
    return {"type": "plain_text", "text": excerpt(text, limit)}


def section(text: str, *, accessory: dict | None = None) -> dict:
    block = {"type": "section", "text": plain(text)}
    if accessory:
        block["accessory"] = accessory
    return block


def button(label: str, action: str, value: str, *, confirm: str = "") -> dict:
    block = {
        "type": "button",
        "text": plain(label, 75),
        "action_id": action,
        "value": value,
    }
    if confirm:
        block.update(
            style="danger",
            confirm={
                "title": plain(f"{label}?", 100),
                "text": plain(confirm, 300),
                "confirm": plain(label, 30),
                "deny": plain("Go back"),
                "style": "danger",
            },
        )
    return block


async def open_modal(client, body: dict, loading: dict) -> dict | None:
    """Spend Slack's short-lived trigger before fetching a private view's contents."""
    try:
        result = await client.views_open(trigger_id=body["trigger_id"], view=loading)
        return result["view"]
    except Exception:
        logger.info("Slack could not open a private view")
        return None


async def update_modal(client, view: dict, replacement: dict) -> dict | None:
    """Never publish a private result to a channel if a modal expired or was closed."""
    if not view.get("id"):
        return None
    try:
        result = await client.views_update(
            view_id=view["id"], hash=view.get("hash"), view=replacement
        )
        return result.get("view")
    except Exception:
        logger.info("Slack could not update a private view")
        return None
