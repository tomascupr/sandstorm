"""Slack events endpoint for FastAPI — mounts slack-bolt as an HTTP handler."""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Slack"])

# Lazy singleton with async lock to prevent duplicate initialization
_handler = None
_handler_lock = asyncio.Lock()


async def _get_handler():
    """Lazily create the slack-bolt handler (imports slack deps on first call)."""
    global _handler
    if _handler is not None:
        return _handler

    async with _handler_lock:
        if _handler is not None:
            return _handler

        from slack_bolt.adapter.fastapi.async_handler import AsyncSlackRequestHandler

        from .slack import create_slack_app

        # Bolt keeps strong references to its background listeners. Acknowledge
        # after verification, without blocking on the sandbox.
        slack_app = create_slack_app()
        _handler = AsyncSlackRequestHandler(slack_app)
        return _handler


@router.post("/slack/events")
async def slack_events(request: Request):
    """Handle Slack event subscriptions (URL verification, events, interactions)."""
    if not os.environ.get("SLACK_BOT_TOKEN"):
        return JSONResponse({"error": "SLACK_BOT_TOKEN not configured"}, status_code=503)

    if not os.environ.get("SLACK_SIGNING_SECRET"):
        return JSONResponse({"error": "SLACK_SIGNING_SECRET not configured"}, status_code=503)
    if not _slack_installed():
        return JSONResponse({"error": "Slack extra not installed"}, status_code=503)

    # Delegate to slack-bolt (handles signature verification, URL verification, events)
    handler = await _get_handler()
    return await handler.handle(request)


@asynccontextmanager
async def slack_background():
    if not (
        os.getenv("SLACK_BOT_TOKEN") and os.getenv("SLACK_SIGNING_SECRET") and _slack_installed()
    ):
        yield
        return
    from .slack_routines import running_routines

    handler = await _get_handler()
    async with running_routines(handler.app):
        yield


def _slack_installed() -> bool:
    from importlib.util import find_spec

    return find_spec("slack_bolt") is not None
