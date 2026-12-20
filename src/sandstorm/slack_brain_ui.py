"""Private Slack views over the same live-verified knowledge as /brain."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from typing import TYPE_CHECKING

from .brain import Fact
from .slack_access import full_member, is_admin
from .slack_blocks import button, plain, section
from .slack_brain import MAX_SOURCES, SlackBrain
from .slack_decisions import decision_buttons
from .slack_search import sensitive, source_blocks

if TYPE_CHECKING:
    from slack_bolt.async_app import AsyncApp

logger = logging.getLogger(__name__)
_HELP = (
    "Try /brain launch or /brain owner. DM me Plan ID or Check ID to review a decision. "
    "Source authors and admins can use /brain correct ID new text or /brain forget ID."
)
_ACCESS = "I couldn't verify your access. Try /brain in a DM as a full workspace member."
_CHANGED = "This entry changed or is no longer available. Open the company brain again."
_UNAVAILABLE = "I couldn't check Slack right now. Please try again."
_DISABLED = "The company brain is disabled."
_EMPTY = (
    "No matching, accessible company knowledge yet. Try a topic or owner. "
    "I learn from new messages in internal public channels I join."
)
_SEARCH = "sandstorm_search_brain"
_CORRECT = "sandstorm_correct_entry"


def _stamp(fact: Fact) -> str:
    """An old button must not overwrite a newer source revision or correction."""
    version = "\0".join((fact.revision, fact.corrected_by or "", fact.text))
    return hashlib.sha256(version.encode()).hexdigest()[:20]


def _modal(blocks: list[dict]) -> dict:
    return {
        "type": "modal",
        "title": plain("Company brain"),
        "close": plain("Close"),
        "blocks": blocks,
    }


def _form(callback: str, blocks: list[dict], *, value: str = "") -> dict:
    editing = callback == _CORRECT
    label = "Updated knowledge for your team" if editing else "Search by topic, decision or owner"
    hint = (
        "Save only facts your workspace may see. The original Slack message stays unchanged."
        if editing
        else "Leave blank to see recent entries."
    )
    field = {
        "type": "input",
        # Slack preserves input with matching block/action IDs across a view update.
        # A previous search phrase must never prefill the correction field.
        "block_id": callback,
        "label": plain(label),
        "hint": plain(hint),
        "optional": not editing,
        "element": {
            "type": "plain_text_input",
            "action_id": "text",
            "multiline": editing,
            "max_length": 512 if editing else 120,
        },
    }
    view = _modal([*blocks, field] if editing else [field, *blocks])
    view.update(callback_id=callback, submit=plain("Save correction" if editing else "Search"))
    if value:
        view["private_metadata"] = value
    return view


def _input(view: dict) -> str:
    field = view.get("state", {}).get("values", {}).get(view["callback_id"], {}).get("text", {})
    return (field.get("value") or "").strip()


async def _browse(brain: SlackBrain, client, user: dict, query: str) -> list[dict]:
    team, actor = user["team_id"], user["id"]
    facts = brain.store.search(team, query, limit=MAX_SOURCES)
    sources = await brain.verified(client, team, facts)
    by_id = {fact.id: fact for fact in facts}
    blocks = []
    for source, block in zip(sources, await source_blocks(client, sources), strict=True):
        if not source.fact_id:
            continue
        fact = by_id[source.fact_id]
        actions = decision_buttons(team, actor, fact.id) if fact.kind == "decision" else []
        if is_admin(user) or fact.author_id == actor:
            value = f"{team}:{actor}:{fact.id}:{_stamp(fact)}"
            actions += [
                button("Correct", "sandstorm_brain_correct", value),
                button(
                    "Forget",
                    "sandstorm_brain_forget",
                    value,
                    confirm="Remove this entry for the workspace and prevent relearning it? "
                    "The original message stays in Slack.",
                ),
            ]
        blocks.append(block)
        if actions:
            blocks.append({"type": "actions", "elements": actions})
    return blocks


def _can_edit(brain: SlackBrain, user: dict, value: str) -> Fact | None:
    team, actor = user["team_id"], user["id"]
    parts = value.split(":")
    if len(parts) != 4 or parts[:2] != [team, actor]:
        return None
    fact = brain.store.get(team, parts[2])
    if not fact or _stamp(fact) != parts[3]:
        return None
    return fact if fact.author_id == actor or is_admin(user) else None


async def _change(
    brain: SlackBrain, client, user: dict, fact: Fact, *, correction: str | None
) -> str:
    """Apply the same checks to buttons, modal submissions and typed commands."""
    identity = {"user_id": user["id"], "is_admin": is_admin(user)}
    if correction is None:
        if brain.store.forget(fact.team_id, fact.id, **identity):
            return "Forgot this entry. The original Slack message is unchanged."
    else:
        if not 1 <= len(correction) <= 512:
            return "Enter a correction of up to 512 characters."
        if sensitive(correction):
            return "Remove sensitive information before saving a correction."
        if not await brain.verified(client, fact.team_id, [fact]):
            return _CHANGED
        if brain.store.correct(fact.team_id, fact.id, text=correction, **identity):
            return "Updated this entry for the workspace. The Slack source is unchanged."
    return _CHANGED


async def _command(brain: SlackBrain, client, command: dict) -> dict:
    if not brain.enabled:
        return {"text": _DISABLED}
    raw = (command.get("text") or "").strip()
    if raw.lower() == "help":
        return {"text": _HELP}
    team, channel = command.get("team_id", ""), command.get("channel_id", "")
    user = await full_member(client, team, command.get("user_id", ""))
    if (
        not user
        or not channel
        or (not channel.startswith("D") and not await brain.public_channel(client, team, channel))
    ):
        return {"text": _ACCESS}
    verb, _, args = raw.partition(" ")
    if verb in ("correct", "forget"):
        fact_id, _, replacement = args.strip().partition(" ")
        if not fact_id or (verb == "forget" and replacement):
            return {"text": _HELP}
        fact = brain.store.get(team, fact_id)
        if not fact or not (is_admin(user) or fact.author_id == user["id"]):
            return {"text": "Only the source author or a workspace admin can change this entry."}
        status = await _change(
            brain,
            client,
            user,
            fact,
            correction=replacement.strip() if verb == "correct" else None,
        )
        return {"text": status}
    blocks = await _browse(brain, client, user, raw)
    if not blocks:
        return {"text": f"{_EMPTY} {_HELP}"}
    return {"text": "Company brain", "blocks": [*blocks, section(_HELP)]}


async def _update(client, view: dict, replacement: dict) -> None:
    """Never publish a private result to a channel if a modal expired or was closed."""
    if not view.get("id"):
        return
    try:
        await client.views_update(view_id=view["id"], hash=view.get("hash"), view=replacement)
    except Exception:
        logger.info("Slack could not update a private company brain view")


async def review_notice(client, view: dict, *, started: bool) -> None:
    text = (
        "I started the review in a direct message. Open Messages to follow along."
        if started
        else "I couldn't start this review. Try /brain in a direct message."
    )
    await _update(client, view, _modal([section(text)]))


async def _open(client, body: dict, loading: dict) -> dict | None:
    try:
        result = await client.views_open(trigger_id=body["trigger_id"], view=loading)
        return result["view"]
    except Exception:
        logger.info("Slack could not open a private company brain view")
        return None


def register_brain(app: AsyncApp, brain: SlackBrain) -> None:
    @app.command("/brain")
    async def command_brain(ack, command, client, respond):
        await ack()
        try:
            async with asyncio.timeout(10):
                reply = await _command(brain, client, command)
        except Exception as exc:
            logger.warning("Company brain unavailable (%s)", type(exc).__name__)
            reply = {"text": _UNAVAILABLE}
        await respond(**reply, response_type="ephemeral")

    @app.action("sandstorm_browse")
    @app.view(_SEARCH)
    async def browse(ack, body, client, context):
        loading = _modal([section("Checking current Slack sources…")])
        query = ""
        if body.get("type") == "view_submission":
            query = _input(body["view"])
            await ack(response_action="update", view=loading)
            # Slack generates a new hash for the loading screen.
            target = {"id": body["view"]["id"]}
        else:
            await ack()
            target = await _open(client, body, loading)
            if not target:
                return
        try:
            async with asyncio.timeout(10):
                user = await full_member(client, context.get("team_id"), body["user"]["id"])
                if not brain.enabled or not user:
                    view = _modal([section(_ACCESS if brain.enabled else _DISABLED)])
                else:
                    blocks = await _browse(brain, client, user, query)
                    view = _form(_SEARCH, blocks or [section(_EMPTY)])
        except Exception:
            view = _form(_SEARCH, [section(_UNAVAILABLE)])
        await _update(client, target, view)

    @app.action("sandstorm_brain_correct")
    @app.action("sandstorm_brain_forget")
    async def change_entry(ack, body, client, context, respond):
        await ack()
        action = body["actions"][0]
        edit = action["action_id"] == "sandstorm_brain_correct"
        target = body.get("view") or {}
        if edit and not target:
            # Use Slack's short-lived trigger immediately, before making any other API calls.
            target = await _open(client, body, _modal([section("Checking the source…")]))
            if not target:
                if body.get("response_url"):
                    await respond(
                        text=_UNAVAILABLE, response_type="ephemeral", replace_original=False
                    )
                return
        status = _CHANGED
        try:
            async with asyncio.timeout(10):
                user = await full_member(client, context.get("team_id"), body["user"]["id"])
                value = action.get("value") or ""
                if brain.enabled and user and (fact := _can_edit(brain, user, value)):
                    if edit:
                        sources = await brain.verified(client, fact.team_id, [fact])
                        if sources:
                            await _update(
                                client,
                                target,
                                _form(_CORRECT, await source_blocks(client, sources), value=value),
                            )
                            return
                    else:
                        status = await _change(brain, client, user, fact, correction=None)
        except Exception:
            status = _UNAVAILABLE
        if target:
            await _update(client, target, _modal([section(status)]))
        elif body.get("response_url"):
            await respond(text=status, response_type="ephemeral", replace_original=True)

    @app.view(_CORRECT)
    async def save_correction(ack, body, client, context, view):
        text = _input(view)
        if not text or sensitive(text):
            await ack(
                response_action="errors",
                errors={_CORRECT: "Enter a correction without sensitive information."},
            )
            return
        await ack(response_action="update", view=_modal([section("Verifying this correction…")]))
        status = _CHANGED
        try:
            async with asyncio.timeout(10):
                user = await full_member(client, context.get("team_id"), body["user"]["id"])
                value = view.get("private_metadata") or ""
                if brain.enabled and user and (fact := _can_edit(brain, user, value)):
                    status = await _change(brain, client, user, fact, correction=text)
        except Exception:
            status = _UNAVAILABLE
        await _update(client, {"id": view["id"]}, _modal([section(status)]))
