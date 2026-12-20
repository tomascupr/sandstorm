"""Async Python client for the Sandstorm API."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import httpx

_INSTALL_CLIENT = 'Install the client extra with uv add "duvo-sandstorm[client]".'


@dataclass
class SandstormEvent:
    """A single event from the Sandstorm SSE stream."""

    type: str
    data: dict

    @property
    def text(self) -> str | None:
        """Extract assistant text content, if any."""
        message = self.data.get("message")
        if self.type != "assistant" or not isinstance(message, dict):
            return None
        content = message.get("content")
        if not isinstance(content, list):
            return None
        parts = [
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        return "".join(parts) if parts else None


class SandstormClient:
    """Async client for the Sandstorm API.

    Usage::

        async with SandstormClient("https://your-host") as client:
            async for event in client.query("Hello world"):
                print(event.type, event.data)
    """

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout: float = 300,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> SandstormClient:
        if self._client is not None:
            raise RuntimeError("This SandstormClient is already active")
        try:
            import httpx
        except ImportError as exc:
            raise RuntimeError(_INSTALL_CLIENT) from exc

        headers = {}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=httpx.Timeout(self.timeout, connect=10),
        )
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()

    def _active_client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("Use 'async with' to create the client")
        return self._client

    async def health(self) -> dict:
        """Check server health."""
        resp = await self._active_client().get("/health")
        resp.raise_for_status()
        return resp.json()

    async def query(
        self,
        prompt: str,
        *,
        model: str | None = None,
        max_turns: int | None = None,
        timeout: int | None = None,
        files: dict[str, str] | None = None,
        **kwargs,
    ):
        """Send a query and yield SandstormEvent objects from the SSE stream.

        Args:
            prompt: The task for the agent.
            model: Optional model override.
            max_turns: Optional max turns override.
            timeout: Optional sandbox timeout in seconds.
            files: Optional files to upload ({path: content}).
            **kwargs: Additional fields passed to POST /query.

        Yields:
            SandstormEvent for each SSE event.
        """
        client = self._active_client()

        try:
            from httpx_sse import aconnect_sse
        except ImportError as exc:
            raise RuntimeError(_INSTALL_CLIENT) from exc

        body: dict = {"prompt": prompt, **kwargs}
        if model is not None:
            body["model"] = model
        if max_turns is not None:
            body["max_turns"] = max_turns
        if timeout is not None:
            body["timeout"] = timeout
        if files is not None:
            body["files"] = files

        async with aconnect_sse(client, "POST", "/query", json=body) as event_source:
            event_source.response.raise_for_status()
            async for sse in event_source.aiter_sse():
                try:
                    data = json.loads(sse.data)
                except (json.JSONDecodeError, TypeError):
                    continue
                if isinstance(data, dict):
                    yield SandstormEvent(type=data.get("type", "unknown"), data=data)
