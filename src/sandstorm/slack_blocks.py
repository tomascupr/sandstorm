"""Bound user-provided text and display it literally in Slack Block Kit."""

from __future__ import annotations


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
