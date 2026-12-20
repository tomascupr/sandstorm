"""One-time, requester-only approvals for configured SDK tools."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
from dataclasses import dataclass

from . import cancellation

logger = logging.getLogger(__name__)
_TIMEOUT = 90
_TOOL = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,255}")
# Fail closed when we can't show the requester the full action safely.
_SENSITIVE = re.compile(
    r"(?:password|passwd|secret|authorization|access[ _-]?token|refresh[ _-]?token|"
    r'api[ _-]?key|private[ _-]?key|cookie|credentials?|bearer|"(?:auth|token)")'
    r'["\s:=]|xox[baprs]-|sk-(?:ant-|proj-)|-----BEGIN [A-Z ]*PRIVATE KEY',
    re.I,
)


def approval_tools() -> list[str]:
    """Accept an exact SDK name, all tools, or the calls on one MCP server."""
    value = os.environ.get("SANDSTORM_SLACK_APPROVAL_TOOLS", "").strip()
    if not value:
        return []
    rules = [item.strip() for item in value.split(",")]
    for rule in rules:
        if rule == "*" or re.fullmatch(r"mcp__[A-Za-z0-9_.-]+__\*", rule):
            continue
        if not _TOOL.fullmatch(rule) or (
            rule.startswith("mcp__") and not re.fullmatch(r"mcp__[\w.-]+__[\w.:-]+", rule)
        ):
            raise ValueError(
                "Invalid SANDSTORM_SLACK_APPROVAL_TOOLS. Use comma-separated SDK names, "
                "mcp__server__* or *."
            )
    return list(dict.fromkeys(rules))


def _preview(arguments: dict) -> str:
    """Put the destination and action first without eliding any input."""
    first = ("to", "recipient", "channel", "destination", "subject", "command", "file_path")
    ordered = {name: arguments[name] for name in first if name in arguments}
    ordered.update(arguments)
    return (
        "\n".join(
            f"{json.dumps(name, ensure_ascii=False)}: {json.dumps(value, ensure_ascii=False)}"
            for name, value in ordered.items()
        )
        or "(No arguments)"
    )


async def _status(client, channel: str, thread_ts: str, state: str) -> None:
    """A missing session or older installation must never decide a tool call."""
    try:
        async with asyncio.timeout(2):
            await client.agents_sessions_setStatus(
                channel_id=channel, thread_ts=thread_ts, status=state
            )
    except Exception:
        logger.debug("Approval status update unavailable")


@dataclass(frozen=True)
class _Pending:
    workspace: str
    channel: str
    thread_ts: str
    user: str
    run_id: str
    decision: asyncio.Future[bool]


class SlackApprovals:
    """Hold only routing data and futures. Never put tool arguments in button values."""

    def __init__(self) -> None:
        self.rules = approval_tools()
        self.pending: dict[str, _Pending] = {}

    async def request(
        self,
        tool: str,
        arguments: dict,
        *,
        client,
        workspace: str,
        channel: str,
        thread_ts: str,
        user: str,
        run_id: str,
    ) -> bool:
        signal = cancellation.cancellation_event(run_id)
        if not signal or signal.is_set() or not _TOOL.fullmatch(tool):
            return False
        preview = _preview(arguments)
        # A first tool call can precede the first visible thread reply. Slack may hide
        # a threaded ephemeral message in this case. Keep the token bound to the turn.
        recipient = {"channel": channel, "user": user}
        if len(preview) > 2400 or _SENSITIVE.search(preview):
            await client.chat_postEphemeral(
                **recipient,
                text=f"Declined {tool}. The full input is too long or sensitive to preview.",
            )
            return False

        key = secrets.token_urlsafe(24)
        decision = asyncio.get_running_loop().create_future()
        self.pending[key] = _Pending(workspace, channel, thread_ts, user, run_id, decision)
        text = f"Allow {tool} once? Run {run_id} will wait up to {_TIMEOUT} seconds."
        buttons = [
            {
                "type": "button",
                "action_id": f"sandstorm_tool_{action}",
                "text": {"type": "plain_text", "text": label},
                "style": style,
                "value": key,
            }
            for action, label, style in (
                ("approve", "Approve once", "primary"),
                ("decline", "Decline", "danger"),
            )
        ]
        stopped = asyncio.create_task(signal.wait())
        delivered = False
        try:
            async with asyncio.timeout(_TIMEOUT):
                await client.chat_postEphemeral(
                    **recipient,
                    text=text,
                    blocks=[
                        {"type": "section", "text": {"type": "plain_text", "text": text}},
                        {"type": "section", "text": {"type": "plain_text", "text": preview}},
                        {"type": "actions", "elements": buttons},
                    ],
                )
                delivered = True
                if not signal.is_set() and not decision.done():
                    await _status(client, channel, thread_ts, "suspended")
                await asyncio.wait((decision, stopped), return_when=asyncio.FIRST_COMPLETED)
                return not signal.is_set() and decision.result()
        except TimeoutError:
            return False
        except Exception:
            logger.warning("[%s] Approval unavailable, declining tool", run_id)
            return False
        finally:
            self.pending.pop(key, None)
            decision.cancel()
            stopped.cancel()
            await asyncio.gather(stopped, return_exceptions=True)
            if (
                delivered
                and not signal.is_set()
                and not any(call.run_id == run_id for call in self.pending.values())
            ):
                await _status(client, channel, thread_ts, "processing")

    def resolve(self, body: dict, workspace: str) -> str | None:
        """Accept exactly one decision from the original Slack recipient while the run is live."""
        actions = body.get("actions") or []
        if len(actions) != 1:
            return None
        action = actions[0]
        if action.get("action_id") not in {"sandstorm_tool_approve", "sandstorm_tool_decline"}:
            return None
        key = action.get("value", "")
        call = self.pending.get(key)
        thread = (body.get("message") or {}).get("thread_ts")
        if (
            not call
            or call.decision.done()
            or call.workspace != workspace
            or call.channel != (body.get("channel") or {}).get("id")
            or call.user != (body.get("user") or {}).get("id")
            or (thread and call.thread_ts != thread)
            or not cancellation.is_registered(call.run_id)
            or cancellation.is_cancelled(call.run_id)
        ):
            return None
        approved = action["action_id"] == "sandstorm_tool_approve"
        call.decision.set_result(approved)
        return "Approved once." if approved else "Declined."
