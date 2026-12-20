"""Parse explicit English schedules using the requester's Slack time zone."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True, slots=True)
class Plan:
    prompt: str = field(repr=False)
    next_at: int
    repeat: str
    reminder: bool


_WEEK = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_DAYS = {name: (i,) for i, name in enumerate(_WEEK)} | {"day": range(7), "weekday": range(5)}
_LABELS = {f"every {day.lower()}": day for day in _DAYS} | {"daily": "day", "weekdays": "weekday"}
_PREFIX = re.compile(
    r"(?:(?:can|could) you )?(?:please )?(?:schedule\s+)?(?:(remind me|follow up)\s+)?", re.I
)
_CLOCK = r"([0-9]{1,2})(?::([0-9]{2}))?(?:\s*(am|pm)\b)?"
_REPEAT = re.compile(rf"({'|'.join(_LABELS)}) at {_CLOCK}", re.I | re.ASCII)
_ONCE = re.compile(
    r"(?:on )?(today(?= at )|tomorrow(?= at )|[0-9]{4}-[0-9]{2}-[0-9]{2}) (?:at )?" + _CLOCK, re.I
)
_DURATION = r"([0-9]{1,5})\s*(minutes?|mins?|m|hours?|hrs?|h|days?|d|weeks?|w)\b"
_DELAY = re.compile("in " + _DURATION, re.I)
# An unsupported schedule must not become an instruction to act immediately.
_INTENT = re.compile(
    r"(?:(?:can|could) you )?(?:please )?"
    r"(?:(?:schedule )?remind me to |(?:schedule )?(?:schedule|remind me|follow up) "
    r"(?:(?:on|for) )?(?:in (?=\d|an? |one |two )|"
    r"at|tomorrow|today|tonight|next|this (?:morning|evening|afternoon|week)|"
    r"every|daily|weekly|monthly|weekdays|monday|tuesday|wednesday|thursday|friday|saturday|sunday)"
    r"|(?:every (?:day|weekday|monday|tuesday|wednesday|thursday|friday|saturday|sunday)|"
    r"today|tomorrow|daily|weekdays) (?:at|morning|evening|afternoon|night))\b",
    re.I,
)
_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
_HELP = (
    "Start with a time. Try ‘every weekday at 9am research suppliers’ "
    "or ‘in 2 hours check progress’."
)


def _schedule(text: str) -> tuple[str, re.Match[str] | None]:
    prefix = _PREFIX.match(text)
    assert prefix
    body = text[prefix.end() :]
    match = _REPEAT.match(body) or _ONCE.match(body) or _DELAY.match(body)
    return (prefix[1] or "").lower(), match


def routine_request(text: str) -> str | None:
    """Leave ordinary requests such as ‘remind me what we decided’ alone."""
    text = text.strip()
    _, match = _schedule(text)
    return text if match or _INTENT.match(text) else None


def _zone(tz: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError, OSError, TypeError):
        raise ValueError("Check your Slack time zone and try again.") from None


def _clock(match: re.Match[str]) -> time:
    hour, minute, period = int(match[2]), int(match[3] or 0), match[4]
    if hour > 23 or minute > 59 or (period and not 1 <= hour <= 12):
        raise ValueError("Use a time like 09:30 or 5pm.")
    if period:
        hour = hour % 12 + (12 if period.lower() == "pm" else 0)
    return time(hour, minute)


def _next(day: str, clock: time, zone: ZoneInfo, after: int) -> int:
    start = datetime.fromtimestamp(after, zone).date()
    # Cover the next week plus one more if a spring-forward gap skips a weekly slot.
    for offset in range(15):
        current = start + timedelta(days=offset)
        if current.weekday() not in _DAYS[day]:
            continue
        # fold=0 picks the first instant of a repeated hour. A missing hour
        # won't round-trip to the same wall time, so skip that occurrence.
        local = datetime.combine(current, clock, zone)
        stamp = int(local.timestamp())
        if stamp > after and datetime.fromtimestamp(stamp, zone) == local:
            return stamp
    raise ValueError("I couldn't find the next run. Choose another time.")


def next_occurrence(repeat: str, *, tz: str, after: int) -> int:
    """Return a strictly later epoch second from a saved plan's repeat label."""
    match = _REPEAT.fullmatch(repeat)
    if not match:
        raise ValueError(_HELP)
    return _next(_LABELS[match[1].lower()], _clock(match), _zone(tz), after)


def _task(mode: str, suffix: str) -> str:
    task = re.fullmatch(r"[,:]?\s+(.+)", suffix, re.S)
    if suffix and not task:
        raise ValueError(_HELP)
    prompt = task[1] if task else ""
    if re.match(r"(?:and )?" + _DURATION, prompt, re.I) or re.match(
        r"(?:at|or) (?:[0-9]|noon|midnight)", prompt, re.I
    ):
        raise ValueError("Give one time only. For example, try ‘in 90 minutes check progress’.")
    if re.match(r"(?:UTC|GMT|CET|CEST|[PMCE][DS]T)\b", prompt, re.I) or re.match(
        r"(?:Africa|America|Antarctica|Asia|Atlantic|Australia|Europe|Indian|Pacific)/",
        prompt,
        re.I,
    ):
        raise ValueError("Use your Slack time zone and omit the time zone from the request.")
    if mode == "remind me":
        prompt = re.sub(r"^to(?:\s+|$)", "", prompt, flags=re.I)
    if not prompt:
        raise ValueError("Include the task or reminder after the time.")
    return f"Follow up {prompt}" if mode == "follow up" else prompt


def parse_plan(text: str, *, tz: str, now: int) -> Plan:
    """Read the schedule first and preserve the remaining task as typed."""
    mode, match = _schedule(text.strip())
    if not match:
        raise ValueError(_HELP)
    prompt = _task(mode, match.string[match.end() :])
    zone = _zone(tz)
    repeat = ""
    if match.re is _DELAY:
        next_at = now + int(match[1]) * _SECONDS[match[2][0].lower()]
    elif match.re is _REPEAT:
        day = _LABELS[match[1].lower()]
        clock = _clock(match)
        repeat = f"Every {day} at {clock:%H:%M}"
        next_at = _next(day, clock, zone, now)
    else:
        when = match[1].lower()
        if when in ("today", "tomorrow"):
            target = datetime.fromtimestamp(now, zone).date() + timedelta(days=when == "tomorrow")
        else:
            try:
                target = date.fromisoformat(when)
            except ValueError:
                raise ValueError("Choose a valid date in YYYY-MM-DD format.") from None
        local = datetime.combine(target, _clock(match), zone)
        if local.utcoffset() != local.replace(fold=1).utcoffset():
            raise ValueError("That local time is skipped or repeated. Choose another time.")
        next_at = int(local.timestamp())
    if next_at <= now:
        raise ValueError("Choose a time in the future.")
    return Plan(prompt, next_at, repeat, mode == "remind me")
