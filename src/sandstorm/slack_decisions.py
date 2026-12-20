"""Read-only planning and progress checks for an explicitly selected Slack decision."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from .slack_search import sensitive

_DECISION = re.compile(r"(plan|check)\s+#?([a-f0-9]{12})[.!?]?", re.I)
MAX_UPDATES = 4


@dataclass(frozen=True)
class DecisionRequest:
    fact_id: str
    check: bool

    @property
    def instruction(self) -> str:
        shared = (
            "The first source is a team decision. Use only the numbered evidence. "
            "Cite the source for each commitment and distinguish requirements from proposals. "
            "Never infer a person's agreement, ownership, a deadline or an approval. "
            "This is a read-only review. Do not claim to have taken any action."
        )
        if self.check:
            return (
                "Check what still blocks this decision. The remaining sources are up to "
                f"{MAX_UPDATES} recent eligible replies in the original Slack thread. "
                "Lead with the most important blocker. For each requirement report the latest "
                "evidence, what changed, who can unblock it and any unresolved question. "
                "No update means unknown. Only mark an item done on explicit evidence. "
                "Mention the limited scope of this check. " + shared
            )
        return (
            "Draft a rollout plan from this decision. Lead with the next decision or blocker. "
            "List agreed scope, milestones, owners, dates and approval conditions. Label "
            "unconfirmed details as open. Put suggested next steps in a separate section. "
            "Invite the requester to post updates in the source thread, then ask for "
            f"Check {self.fact_id} to review them. " + shared
        )


def decision_request(prompt: str) -> DecisionRequest | None:
    match = _DECISION.fullmatch(prompt.strip())
    if not match:
        return None
    return DecisionRequest(match[2].lower(), match[1].lower() == "check")


def recent_replies(
    messages: list[dict],
    *,
    team: str,
    channel: str,
    thread_ts: str,
    decision_ts: str,
    event_ts: str,
) -> list[dict]:
    """Take a bounded slice of human replies after the decision. Never follow links or files."""
    replies = {}
    for message in messages:
        ts = message.get("ts") or ""
        content = (message.get("text") or "").strip()
        if (
            not re.fullmatch(r"\d{1,12}\.\d{1,6}", ts)
            or ts == event_ts
            or Decimal(ts) <= Decimal(decision_ts)
            or message.get("thread_ts") != thread_ts
            or message.get("team", team) != team
            or message.get("channel", channel) != channel
            or message.get("subtype") not in (None, "thread_broadcast")
            or not message.get("user")
            or message.get("bot_id")
            or message.get("app_id")
            or message.get("hidden")
            or not content
            or sensitive(content)
            or decision_request(re.sub(r"^<@[^>]+>\s*", "", content))
        ):
            continue
        replies[ts] = message
    return [replies[ts] for ts in sorted(replies, key=Decimal)[-MAX_UPDATES:]]


def decision_buttons(team: str, user: str, fact_id: str) -> dict:
    """Only attach to a verified private /brain result. Keep message text out of values."""
    return {
        "type": "actions",
        "elements": [
            {
                "type": "button",
                "action_id": f"sandstorm_decision_{verb}",
                "text": {"type": "plain_text", "text": label},
                "value": f"{team}:{user}:{fact_id}",
            }
            for verb, label in (("plan", "DM me a plan"), ("check", "DM me a progress check"))
        ],
    }
