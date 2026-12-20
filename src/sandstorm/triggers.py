"""Cron schedules, inbound webhooks and Slack reactions for agent runs."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

logger = logging.getLogger(__name__)

TriggerType = Literal["cron", "webhook", "reaction"]

_SLUG_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
# Paths must be `/segment[/segment...]`, no `..`, no collision with core
# Sandstorm routes. Explicit segments-only grammar.
_PATH_PATTERN = re.compile(r"^/[A-Za-z0-9_\-]+(?:/[A-Za-z0-9_\-]+)*$")
_RESERVED_PATH_PREFIXES = (
    "/query",
    "/runs",
    "/health",
    "/slack",
    "/webhooks",
    "/ag-ui",
    "/static",
    "/assets",
)
_SECRET_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_CREDENTIAL_HEADER = re.compile(
    r"(?:^|[-_])(?:auth(?:orization|entication)?|cookie|secret|token|key|api[-_]?key|"
    r"credentials?|signature|password|bearer)(?:[-_]|$)",
    re.I,
)
# Dotted placeholder with safe lookup path. Whitespace inside braces is OK.
_TEMPLATE_PATTERN = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_-]+)*)\s*\}\}")


@dataclass(frozen=True, slots=True)
class TriggerDefinition:
    name: str
    type: TriggerType
    prompt: str
    # Cron-specific
    schedule: str | None = None
    # Webhook-specific
    path: str | None = None
    secret: str | None = field(default=None, repr=False)
    # Reaction-specific (Slack)
    emoji: str | None = None
    channels: tuple[str, ...] = ()

    def next_fire(self, after: datetime) -> datetime | None:
        """Return the next occurrence, or None for finished and non-cron triggers."""
        if self.type != "cron":
            return None
        from croniter import CroniterBadDateError, croniter

        # Cover croniter's full supported year range (1970 through 2099).
        dates = croniter(self.schedule or "", after, max_years_between_matches=130)
        try:
            return dates.get_next(datetime)
        except CroniterBadDateError:
            # A finite schedule may be finished. An impossible date such as
            # February 31 has no previous occurrence either and must fail validation.
            dates.get_prev(datetime, start_time=after + timedelta(seconds=1))
            return None


def load_triggers(sandstorm_config: Mapping[str, object]) -> list[TriggerDefinition]:
    """Parse + validate the `triggers` section of sandstorm.json.

    Raises ValueError on any shape problem; callers are expected to surface
    the error to the operator at startup, not to continue with a partial set.
    """
    raw = sandstorm_config.get("triggers")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("sandstorm.json 'triggers' must be a list")

    seen_names: set[str] = set()
    seen_paths: set[str] = set()
    seen_reactions: set[tuple[str, str]] = set()
    triggers: list[TriggerDefinition] = []

    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise ValueError(f"triggers[{index}] must be an object")
        name = entry.get("name")
        ttype = entry.get("type")
        prompt = entry.get("prompt")
        if not isinstance(name, str) or not _SLUG_PATTERN.match(name):
            raise ValueError(f"triggers[{index}] name must match {_SLUG_PATTERN.pattern}")
        if ttype not in ("cron", "webhook", "reaction"):
            raise ValueError(f"trigger {name!r} type must be cron / webhook / reaction")
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError(f"trigger {name!r} must have a non-empty prompt")
        if name in seen_names:
            raise ValueError(f"duplicate trigger name: {name!r}")
        seen_names.add(name)

        if ttype == "cron":
            schedule = entry.get("schedule")
            trigger = TriggerDefinition(name=name, type="cron", prompt=prompt, schedule=schedule)
            try:
                if not isinstance(schedule, str):
                    raise ValueError
                trigger.next_fire(datetime.now(UTC))
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(
                    f"trigger {name!r} has invalid cron schedule {schedule!r}"
                ) from exc
            triggers.append(trigger)
        elif ttype == "webhook":
            path = entry.get("path")
            if not isinstance(path, str) or not _PATH_PATTERN.match(path):
                raise ValueError(
                    f"trigger {name!r} path must start with / and match {_PATH_PATTERN.pattern}"
                )
            for reserved in _RESERVED_PATH_PREFIXES:
                if path == reserved or path.startswith(reserved + "/"):
                    raise ValueError(
                        f"trigger {name!r} path {path!r} collides with a reserved route "
                        f"({reserved}). Namespace webhook paths under /triggers/<name>."
                    )
            if path in seen_paths:
                raise ValueError(f"duplicate webhook path: {path!r}")
            seen_paths.add(path)
            secret = entry.get("secret")
            if secret is not None and not isinstance(secret, str):
                raise ValueError(f"trigger {name!r} secret must be a string")
            if not secret:
                logger.warning(
                    "Webhook trigger %r has no `secret` — do not expose its "
                    "endpoint to the public internet without auth.",
                    name,
                )
            triggers.append(
                TriggerDefinition(
                    name=name,
                    type="webhook",
                    prompt=prompt,
                    path=path,
                    secret=secret or None,
                )
            )
        else:  # reaction
            emoji = entry.get("emoji")
            channels = entry.get("channels")
            if not isinstance(emoji, str) or not emoji.strip():
                raise ValueError(
                    f"trigger {name!r} must specify a non-empty `emoji` "
                    "(Slack shortcode, without colons)"
                )
            if channels is None:
                channels_tuple: tuple[str, ...] = ()
            elif isinstance(channels, list) and all(isinstance(c, str) for c in channels):
                channels_tuple = tuple(channels)
            else:
                raise ValueError(
                    f"trigger {name!r} `channels` must be a list of strings or omitted"
                )
            # Dedup rules: two triggers for the same emoji cannot both be
            # wildcard (no channels), nor can a specific channel be listed
            # twice. We also reject wildcard + specific-channel for the same
            # emoji — otherwise a message in the specific channel fires both
            # the wildcard and the specific trigger, which is almost never
            # what the operator wants.
            if not channels_tuple:
                if (emoji, "*") in seen_reactions:
                    raise ValueError(f"reaction trigger :{emoji}: wildcard is defined twice")
                for existing_emoji, existing_channel in seen_reactions:
                    if existing_emoji == emoji and existing_channel != "*":
                        raise ValueError(
                            f"reaction trigger :{emoji}: is already defined for "
                            f"channel {existing_channel!r}; a wildcard would "
                            "double-fire in that channel"
                        )
                seen_reactions.add((emoji, "*"))
            else:
                if (emoji, "*") in seen_reactions:
                    raise ValueError(
                        f"reaction trigger :{emoji}: is already defined as a "
                        "wildcard; adding a specific channel would double-fire"
                    )
                for channel_id in channels_tuple:
                    key = (emoji, channel_id)
                    if key in seen_reactions:
                        raise ValueError(
                            f"reaction trigger :{emoji}: in {channel_id} is defined twice"
                        )
                    seen_reactions.add(key)
            triggers.append(
                TriggerDefinition(
                    name=name,
                    type="reaction",
                    prompt=prompt,
                    emoji=emoji,
                    channels=channels_tuple,
                )
            )

    return triggers


def _xml_escape(text: str) -> str:
    """Minimal XML escape to keep a closing tag inside the value from
    terminating the wrapper early."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_prompt(
    template: str,
    *,
    body: Mapping[str, object] | None = None,
    headers: Mapping[str, object] | None = None,
    message: Mapping[str, object] | None = None,
    channel: Mapping[str, object] | None = None,
    reaction: str | None = None,
    safe_wrap: bool = True,
) -> str:
    """Substitute `{{body.foo.bar}}` / `{{headers.x-foo}}` / `{{message.text}}`
    / `{{channel.id}}` / `{{reaction}}` placeholders.

    When `safe_wrap=True` (default) each interpolated value is XML-wrapped as
    `<trigger_value path="body.foo">...</trigger_value>` so a trigger caller
    can't use `body.*` content to inject "ignore previous instructions" into
    the system prompt. Set `safe_wrap=False` for tests or when the template
    author owns the source of all substitutions.

    No Jinja, no eval. Missing keys render as empty string (intentional: lets a
    single prompt template survive missing optional fields).
    """
    sources: dict[str, object] = {}
    if body is not None:
        sources["body"] = body
    if headers is not None:
        # Match the HTTP server's lowercase keys in offline previews too.
        # Never pass the webhook secret or common credential headers to an agent.
        sources["headers"] = {
            key.lower(): value
            for key, value in headers.items()
            if not _CREDENTIAL_HEADER.search(key)
        }
    if message is not None:
        sources["message"] = message
    if channel is not None:
        sources["channel"] = channel
    if reaction is not None:
        sources["reaction"] = reaction

    def _wrap(path: str, value: str) -> str:
        if not safe_wrap or not value:
            return value
        return f'<trigger_value path="{path}">{_xml_escape(value)}</trigger_value>'

    def _stringify(value: object) -> str:
        """Render a substituted value. Nested dicts/lists go through JSON so a
        caller reading the prompt sees real JSON, not Python repr like
        `{'key': 'val'}`."""
        if isinstance(value, (dict, list)):
            return json.dumps(value, default=str, sort_keys=True)
        return str(value)

    def replace(match: re.Match[str]) -> str:
        path = match.group(1)
        parts = path.split(".")
        root = sources.get(parts[0])
        if root is None:
            return ""
        # For single-key lookups on scalar roots (e.g. {{reaction}})
        if len(parts) == 1:
            value = _stringify(root) if not isinstance(root, Mapping) else ""
            return _wrap(path, value)
        cursor: object = root
        for segment in parts[1:]:
            if isinstance(cursor, Mapping):
                cursor = cursor.get(segment)
            else:
                return ""
            if cursor is None:
                return ""
        return _wrap(path, _stringify(cursor))

    return _TEMPLATE_PATTERN.sub(replace, template)


def resolve_webhook_secret(secret: str | None) -> str | None:
    """Resolve environment references only when mounting an HTTP route."""
    if not secret or not secret.startswith("${"):
        return secret
    match = _SECRET_REFERENCE.fullmatch(secret)
    if not match:
        raise ValueError("use a literal secret or a single ${ENV_VAR} reference")
    value = os.getenv(match[1])
    if not value or not value.strip():
        raise ValueError(f"{match[1]} is unset or empty")
    return value


def verify_webhook_secret(expected: str | None, received: str | None) -> bool:
    """Constant-time comparison of a webhook secret header.

    Returns True when no secret is configured (open endpoint, warning logged
    at load time) or when the header exactly matches the configured secret.
    """
    if not expected:
        return True
    if not received:
        return False
    return hmac.compare_digest(expected.encode(), received.encode())


async def start_cron_scheduler(
    triggers: list[TriggerDefinition],
    fire: Callable[[TriggerDefinition], Awaitable[None]],
) -> asyncio.Task | None:
    """Start an asyncio task that fires cron triggers at their next instant.

    Returns the task so the caller can cancel it on shutdown. When there are
    no cron triggers, returns None (nothing to run).
    """
    cron_triggers = [t for t in triggers if t.type == "cron"]
    if not cron_triggers:
        return None

    async def _loop() -> None:
        while True:
            now = datetime.now(UTC)
            next_times: list[tuple[datetime, TriggerDefinition]] = []
            for trigger in cron_triggers:
                if nxt := trigger.next_fire(now):
                    next_times.append((nxt, trigger))
            if not next_times:
                return
            next_times.sort(key=lambda pair: pair[0])
            earliest = next_times[0][0]
            sleep_seconds = max(0.0, (earliest - datetime.now(UTC)).total_seconds())
            try:
                await asyncio.sleep(sleep_seconds)
            except asyncio.CancelledError:
                logger.info("Cron scheduler cancelled")
                return
            due_cutoff = datetime.now(UTC)
            for fire_time, trigger in next_times:
                # Firing early would also schedule the same occurrence on the next loop.
                if fire_time > due_cutoff:
                    break
                try:
                    await fire(trigger)
                except Exception:
                    logger.exception("Cron trigger %r failed to fire", trigger.name)

    return asyncio.create_task(_loop(), name="sandstorm-cron-scheduler")
