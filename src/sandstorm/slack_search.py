"""Find live workspace evidence for one Slack turn. Never persist search responses."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)
_EXPLICIT = re.compile(r"^search\s+slack(?:\s*:\s*|\s+for\s+|$)", re.I)
_QUESTION = re.compile(
    r"^(?:who|when|where|why|which|what|how|has|have|did|do we|are we|is there|"
    r"catch me up|bring me up to speed|find|summari[sz]e|recap|remind me|"
    r"kdo|co|kdy|proč|jak|wer|wann|was|wo|wie)\b|"
    r"\b(?:we decided|agreed|decisions?|owner|handoff|runbook|status update|"
    r"action items|last discussed|decided|schválili|rozhodnutí|beschlossen)\b|[?？]$",
    re.I,
)
_TASK = re.compile(
    r"^(?:(?:could|can|would) you |please )?(?:send|post|create|run|update|delete|"
    r"attach|upload|download|schedule|research|draft|build|compare|write|translate|"
    r"search the web|analy[sz]e|calculate|open|edit|execute)\b|"
    r"\b(?:web search|on the web|on the internet|the attached|spreadsheet|this file|"
    r"this thread|do not search|don't search|thread only|ignore slack)\b|https?://",
    re.I,
)
_SENSITIVE = re.compile(
    r"password|secret|(?:api|private)[ _-]?key|authorization|(?:access|refresh)[ _-]?token|"
    r"bearer\s|xox[baprs]-|sk-(?:ant-|proj-)|-----BEGIN|[A-Za-z0-9+/=_-]{60,}",
    re.I,
)


def sensitive(text: str) -> bool:
    return bool(_SENSITIVE.search(text))


def search_enabled() -> bool:
    return os.environ.get("SANDSTORM_SLACK_SEARCH", "1") == "1"


def search_intent(prompt: str, *, files: bool) -> tuple[str | None, bool]:
    """Look up knowledge questions, preserving tool and attachment workflows."""
    explicit = _EXPLICIT.match(prompt)
    if explicit:
        return prompt[explicit.end() :].strip(), True
    if (
        files
        or not 8 <= len(prompt) <= 500
        or "\n" in prompt
        or _TASK.search(prompt)
        or _SENSITIVE.search(prompt)
        or not _QUESTION.search(prompt)
    ):
        return None, False
    return prompt, False


def source_url(url: str, channel: str, timestamp: str) -> str | None:
    """Only turn a real Slack message permalink into a clickable citation."""
    if not re.fullmatch(r"C[A-Z0-9]+", channel) or not re.fullmatch(
        r"\d{1,11}\.\d{1,6}", timestamp
    ):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or not re.fullmatch(
        r"[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.slack(?:-gov)?\.com", parts.netloc
    ):
        return None
    if parts.path != f"/archives/{channel}/p{timestamp.replace('.', '')}":
        return None
    # Slack sometimes appends thread routing parameters. Keep only the canonical path.
    return f"https://{parts.netloc}{parts.path}"


@dataclass(frozen=True)
class Evidence:
    channel: str
    ts: str
    url: str
    content: str = field(repr=False)
    kind: str = "message"
    fact_id: str | None = None
    corrected: bool = False
    thread_ts: str | None = None

    @property
    def date(self) -> str:
        return datetime.fromtimestamp(float(self.ts), tz=UTC).date().isoformat()

    @property
    def label(self) -> str:
        label = f"{self.kind.capitalize()} · {self.date}"
        if self.fact_id:
            label += f" · {self.fact_id}"
        if self.corrected:
            label += " · corrected"
        return label


def references(sources: list[Evidence]) -> str:
    """Send only bounded excerpts with numbered references over transient stdin."""
    return json.dumps(
        [
            {"id": i, "source": item.label, "content": item.content[:1500]}
            for i, item in enumerate(sources, 1)
        ],
        ensure_ascii=False,
    )


def citation_block(sources: list[Evidence]) -> dict:
    return {
        "type": "context",
        "elements": [
            {"type": "mrkdwn", "text": f"<{item.url}|[{i}] {item.label}>"}
            for i, item in enumerate(sources, 1)
        ],
    }


def source_blocks(sources: list[Evidence]) -> list[dict]:
    blocks = []
    for i, item in enumerate(sources, 1):
        content = " ".join(item.content.split())
        excerpt = content if len(content) <= 420 else content[:417] + "..."
        blocks.append(
            {
                "type": "section",
                "text": {"type": "plain_text", "text": f"{item.label}\n{excerpt}"},
                "accessory": {
                    "type": "button",
                    "action_id": "sandstorm_open_source",
                    "text": {"type": "plain_text", "text": f"Source {i}"},
                    "url": item.url,
                },
            }
        )
    return blocks


async def private_sources(
    client, event: dict, sources: list[Evidence], text: str, *, only_reply: bool = True
) -> None:
    """Slack hides ephemeral replies to parent messages without a thread. Use the channel."""
    blocks = source_blocks(sources)
    if blocks:
        blocks.insert(0, {"type": "section", "text": {"type": "plain_text", "text": text}})
    try:
        await client.chat_postEphemeral(
            channel=event["channel"], user=event["user"], text=text, blocks=blocks or None
        )
    except Exception:
        logger.warning("Could not deliver a private Slack reply")
        if only_reply:
            # Never include the query, source count, reason or excerpts in a shared thread.
            await client.chat_postMessage(
                channel=event["channel"],
                thread_ts=event.get("thread_ts") or event["ts"],
                text="I couldn't send a private reply. Please try again in a DM.",
            )


async def live_search(
    client, event: dict, query: str, workspace: str
) -> tuple[list[Evidence], str]:
    """One relevance-sorted page, using only this message's action token."""
    token = event.get("action_token")
    if not search_enabled():
        return [], "Public Slack search is disabled."
    if not token:
        return [], "Slack didn't grant search access for this message."
    try:
        async with asyncio.timeout(5):
            response = await client.assistant_search_context(
                query=query,
                action_token=token,
                context_channel_id=event["channel"],
                content_types=["messages"],
                channel_types=["public_channel"],
                include_bots=False,
                include_context_messages=False,
                include_archived_channels=False,
                sort="score",
                limit=8,
            )
        if response.get("failed_content_types") or "content_type_search_failed" in (
            (response.get("response_metadata") or {}).get("warnings") or []
        ):
            return [], "Slack couldn't search messages for this request."
        sources: list[Evidence] = []
        for message in (response.get("results") or {}).get("messages") or []:
            if not isinstance(message, dict):
                continue
            channel = message.get("channel_id") or ""
            ts = message.get("message_ts") or ""
            content = (message.get("content") or "").strip()
            if (
                message.get("team_id") != workspace
                or message.get("is_author_bot")
                or message.get("is_private")
                or not content
                or _SENSITIVE.search(content)
                or (channel == event["channel"] and ts == event["ts"])
            ):
                continue
            url = source_url(message.get("permalink") or "", channel, ts)
            if url:
                sources.append(Evidence(channel, ts, url, content[:1500]))
        return sources, ""
    except Exception:
        # Slack errors can contain private payloads. Never include a response in logs.
        logger.info("Public Slack search unavailable for this request")
        return [], "I couldn't search public Slack messages. Check access or try again."
