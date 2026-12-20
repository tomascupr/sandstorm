"""Render the public parts of an Agent SDK conversation in Slack."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

# https://docs.slack.dev/reference/methods/chat.startStream/#limits
_MAX_TEXT = 12_000
_MAX_TASKS = 50
_ROTATE_AFTER = 540  # Slack finalizes a stream after ten minutes, even if active.
_TOOL_TITLES = {
    "WebSearch": "Search the web",
    "WebFetch": "Read a web page",
    "Read": "Read a file",
    "Write": "Write a file",
    "Edit": "Edit a file",
    "Bash": "Run a command",
    "Grep": "Search file contents",
    "Glob": "Find files",
    "Agent": "Run a subagent",
    "Task": "Run a subagent",
    "Skill": "Use a skill",
}


@dataclass
class ActiveRun:
    """Live state for the native Stop control, scoped to one Slack thread."""

    run_id: str
    event_ts: str
    stream_ts: str | None = None
    stopped_by: str | None = None
    requested_by: str | None = None


def metadata_blocks(
    run_id: str,
    model: str | None,
    cost_usd: float | None,
    num_turns: int | None,
    duration_secs: float | None,
) -> list[dict]:
    parts = []
    if model:
        parts.append(f"Model: {model}")
    if num_turns is not None:
        parts.append(f"Turns: {num_turns}")
    if cost_usd is not None:
        parts.append(f"Cost: ${cost_usd:.4f}")
    if duration_secs is not None:
        parts.append(f"Duration: {duration_secs:.1f}s")

    blocks = []
    if parts:
        blocks.append(
            {"type": "context", "elements": [{"type": "plain_text", "text": "  ·  ".join(parts)}]}
        )
    feedback: dict = {"type": "feedback_buttons", "action_id": "sandstorm_feedback"}
    for sentiment, label in (("positive", "Helpful"), ("negative", "Not helpful")):
        feedback[f"{sentiment}_button"] = {
            "text": {"type": "plain_text", "text": label},
            "value": f"{sentiment}:{run_id}",
            "accessibility_label": f"Rate this answer as {label.lower()}",
        }
    blocks.append({"type": "context_actions", "elements": [feedback]})
    return blocks


class SlackStream:
    """Batch partial text, map public tool events to tasks and recover delivery failures."""

    def __init__(
        self,
        client,
        *,
        channel: str,
        thread_ts: str,
        team_id: str | None,
        user_id: str | None,
        active: ActiveRun,
    ):
        self.client = client
        self.stream = None
        self.active = active
        self.thread = {"channel": channel, "thread_ts": thread_ts}
        self.recipient = {"recipient_team_id": team_id, "recipient_user_id": user_id}
        self.started: float | None = None
        self.text_length = 0
        self.tasks: dict[str, str] = {}
        self.task_count = 0
        self.has_text = False
        self.partial = ""
        self.buffer = ""
        self.last_flush = time.monotonic()
        self.fallback = False

    async def _start_stream(self) -> None:
        if self.stream is not None:
            await self.stream.stop(session_status="processing")
            self.active.stream_ts = None
            self.started = None
            self.text_length = 0
            # A tool may finish after rotation. Keep its title and count its ID
            # against the new message's limit when we post its final status.
            self.task_count = len(self.tasks)
        self.stream = await self.client.chat_stream(
            **self.thread, **self.recipient, task_display_mode="plan", buffer_size=1
        )

    async def _send(self, *, text: str = "", chunks: list[dict] | None = None) -> None:
        if self.active.stopped_by or self.fallback:
            return
        try:
            now = time.monotonic()
            if self.stream is None or (
                self.started is not None
                and (
                    now - self.started >= _ROTATE_AFTER or self.text_length + len(text) > _MAX_TEXT
                )
            ):
                await self._start_stream()
            assert self.stream is not None
            # Use explicit chunks. On a rejected request the SDK retains its
            # markdown_text buffer and would send it again when stopping.
            if text:
                await self.stream.append(chunks=[{"type": "markdown_text", "text": text}])
                self.text_length += len(text)
            elif chunks:
                await self.stream.append(chunks=chunks)
            if not self.stream.ts:
                raise RuntimeError("Slack did not return a stream timestamp")
            self.started = self.started or now
            self.active.stream_ts = self.stream.ts
        except Exception:
            logger.warning("[%s] Slack streaming interrupted", self.active.run_id)
            self.fallback = True

    async def _flush(self) -> None:
        while self.buffer and not self.fallback:
            part = self.buffer[:_MAX_TEXT]
            await self._send(text=part)
            if not self.fallback:
                self.buffer = self.buffer[len(part) :]
            self.last_flush = time.monotonic()

    async def _text(self, text: str, *, delta: bool = False) -> None:
        if not text:
            return
        # The SDK sends a complete assistant block as well as the deltas.
        if self.partial and not delta:
            prefix, self.partial = self.partial, ""
            # Formatting can be normalized in the final block.
            text = text[len(prefix) :] if text.startswith(prefix) else ""
        elif not self.partial and self.has_text:
            self.buffer += "\n\n"
        if delta:
            self.partial += text
        self.has_text = True
        self.buffer += text
        if not delta or len(self.buffer) >= 384 or time.monotonic() - self.last_flush >= 1:
            await self._flush()

    async def _task(self, block: dict) -> None:
        if self.fallback:
            return
        await self._flush()
        if block.get("type") == "tool_use":
            task_id = block.get("id")
            if not task_id or task_id in self.tasks or self.task_count >= _MAX_TASKS:
                return
            title = _TOOL_TITLES.get(block.get("name", ""), "Use a connected tool")
            self.task_count += 1
            self.tasks[task_id] = title
            status = "in_progress"
        else:
            task_id = block.get("tool_use_id", "")
            title = self.tasks.get(task_id)
            if not title:
                return
            status = "error" if block.get("is_error") else "complete"
        await self._send(
            chunks=[{"type": "task_update", "id": task_id, "title": title, "status": status}]
        )
        if status != "in_progress":
            self.tasks.pop(task_id, None)

    async def consume(self, event: dict) -> None:
        """Show only main-agent text and tool lifecycles. Never expose raw inputs or results."""
        if event.get("parent_tool_use_id") or self.active.stopped_by:
            return
        kind = event.get("type")
        if kind == "stream_event":
            raw = event.get("event") or {}
            delta = raw.get("delta") or {}
            if raw.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
                await self._text(delta.get("text", ""), delta=True)
            elif raw.get("type") == "content_block_start":
                self.partial = ""
                block = raw.get("content_block") or {}
                if block.get("type") == "text":
                    await self._text(block.get("text", ""), delta=True)
            elif raw.get("type") == "content_block_stop":
                await self._flush()
            return
        if kind in ("assistant", "user"):
            for block in (event.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                if kind == "assistant" and block.get("type") == "text":
                    await self._text(block.get("text", ""))
                elif (kind == "assistant" and block.get("type") == "tool_use") or (
                    kind == "user" and block.get("type") == "tool_result"
                ):
                    await self._task(block)
        elif kind == "result" and not self.has_text and isinstance(event.get("result"), str):
            await self._text(event["result"])

    async def finish(self, blocks: list[dict] | None, notice: str = "") -> None:
        if self.active.stopped_by:
            # Slack has already stopped every stream listed on the event.
            return
        if notice:
            self.partial = ""
            await self._text(notice)
        await self._flush()
        attached = False
        if self.started is not None and self.stream is not None:
            remaining = [
                {
                    "type": "task_update",
                    "id": task_id,
                    "title": title,
                    "status": "error" if blocks is None else "complete",
                }
                for task_id, title in self.tasks.items()
            ]
            try:
                await self.stream.stop(blocks=blocks, chunks=remaining or None)
                attached = True
            except Exception:
                logger.warning("[%s] Slack could not close the stream", self.active.run_id)
        # A rejected stream must not turn a successful run into a silent answer.
        # Only send text that Slack did not acknowledge. Disable parsing and unfurls.
        if self.fallback:
            for start in range(0, len(self.buffer), 3900):
                await self.client.chat_postMessage(
                    **self.thread,
                    text=self.buffer[start : start + 3900],
                    mrkdwn=False,
                    unfurl_links=False,
                    unfurl_media=False,
                )
        if not attached and blocks:
            sources = [
                block
                for block in blocks
                if block.get("type") == "context"
                and any(element["type"] == "mrkdwn" for element in block["elements"])
            ]
            if sources:
                await self.client.chat_postMessage(
                    **self.thread,
                    text="Slack sources",
                    blocks=sources,
                    unfurl_links=False,
                    unfurl_media=False,
                )
