from datetime import datetime

import pytest

from sandstorm.routine_time import Plan, next_occurrence, parse_plan, routine_request


def stamp(utc):
    return int(datetime.fromisoformat(utc + "+00:00").timestamp())


# Friday afternoon in Prague.
NOW = stamp("2027-01-08 15:55")


@pytest.mark.parametrize(
    ("text", "prompt", "utc", "repeat", "reminder"),
    [
        (
            "every weekday at 9am research supplier news",
            "research supplier news",
            "2027-01-11 08:00",
            "Every weekday at 09:00",
            False,
        ),
        (
            "Schedule every Monday at 09:00, check Ops",
            "check Ops",
            "2027-01-11 08:00",
            "Every Monday at 09:00",
            False,
        ),
        (
            "EVERY DAY AT 5 PM: Review #Sales",
            "Review #Sales",
            "2027-01-08 16:00",
            "Every day at 17:00",
            False,
        ),
        (
            "remind me every Friday at 12AM to lock up",
            "lock up",
            "2027-01-14 23:00",
            "Every Friday at 00:00",
            True,
        ),
        ("tomorrow at 14:30 check stock", "check stock", "2027-01-09 13:30", "", False),
        ("today at 17:00 check stock", "check stock", "2027-01-08 16:00", "", False),
        ("daily at 4pm check", "check", "2027-01-09 15:00", "Every day at 16:00", False),
        ("weekdays at 8am check", "check", "2027-01-11 07:00", "Every weekday at 08:00", False),
        ("in 1 hour check orders", "check orders", "2027-01-08 16:55", "", False),
        ("remind me tomorrow at 9 to pay", "pay", "2027-01-09 08:00", "", True),
        (
            "schedule remind me in 2 days :wave: sales/returns",
            ":wave: sales/returns",
            "2027-01-10 15:55",
            "",
            True,
        ),
        (
            "Follow up in 2 hours on Jo's answer",
            "Follow up on Jo's answer",
            "2027-01-08 17:55",
            "",
            False,
        ),
        (
            "please remind me in 30 minutes to check <#C1|ops>",
            "check <#C1|ops>",
            "2027-01-08 16:25",
            "",
            True,
        ),
        ("remind me on 2028-02-29 at 12pm to pay", "pay", "2028-02-29 11:00", "", True),
        ("2027-06-05 13:15 check status", "check status", "2027-06-05 11:15", "", False),
        (
            "Can you schedule every Sunday at 17:30 check\nTwo posts",
            "check\nTwo posts",
            "2027-01-10 16:30",
            "Every Sunday at 17:30",
            False,
        ),
    ],
)
def test_request_and_result(text, prompt, utc, repeat, reminder):
    assert routine_request(f" {text}  ") == text
    actual = parse_plan(text, tz="Europe/Prague", now=NOW)
    assert actual == Plan(prompt, stamp(utc), repeat, reminder)
    if repeat:
        assert next_occurrence(repeat, tz="Europe/Prague", after=NOW) == actual.next_at


@pytest.mark.parametrize(
    "text",
    [
        "",
        "What happens every Monday at 09:00?",
        "Schedule a meeting with Jo",
        "Remind me what we decided",
        "Follow up with Jo on pricing",
        "in 2 reports",
        "Today 2 invoices arrived",
        "Every day the depot closes at 17:00",
        "Have we shipped this?",
    ],
)
def test_ordinary_messages_go_to_the_agent(text):
    assert routine_request(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "every day at 24:00 ping",
        "every Monday at 09:60 ping",
        "every weekday at 13pm ping",
        "in 0 hours ping",
        "in -5 hours ping",
        "in 1 hour",
        "today at 9 am ping",
        "tomorrow at 9:2 ping",
        "tomorrow at 9:00:30 ping",
        "tomorrow at 09:00 UTC ping",
        "tomorrow at 9am Europe/London ping",
        "tomorrow at 9 or 10 ping",
        "in 1 hour and 20 minutes ping",
        "in 1h 20m ping",
        "2027-02-29 at 9 ping",
        "2026-12-01 at 12pm ping",
        "remind me in 3 minutes to",
        "Schedule an update",
    ],
)
def test_refuse_unclear_or_invalid_schedules(text):
    with pytest.raises(ValueError) as err:
        parse_plan(text, tz="Europe/Prague", now=NOW)
    assert "ping" not in str(err.value)


def test_timezone_failures_do_not_fall_back_to_server_time():
    with pytest.raises(ValueError, match="Slack time zone"):
        parse_plan("in 10 minutes ping", tz="Moon/Sea_of_Tranquility", now=NOW)
    with pytest.raises(ValueError, match="Start with a time"):
        next_occurrence("", tz="UTC", after=NOW)


@pytest.mark.parametrize("day", ["2027-03-28", "2027-10-31"])
def test_one_off_requires_a_unique_wall_time(day):
    with pytest.raises(ValueError, match="skipped or repeated"):
        parse_plan(f"{day} at 02:30 ping", tz="Europe/Prague", now=NOW)


def test_tomorrow_follows_the_local_date():
    plan = parse_plan("tomorrow at 9 ping", tz="Asia/Kolkata", now=stamp("2027-01-08 20:00"))
    assert plan.next_at == stamp("2027-01-10 03:30")


@pytest.mark.parametrize(
    ("repeat", "after", "next_at"),
    [
        # Spring forward. A Sunday slot falls in the gap and must not run at 03:30.
        ("Every Sunday at 02:30", "2027-03-21 01:30", "2027-04-04 00:30"),
        ("Every weekday at 09:00", "2027-03-26 08:00", "2027-03-29 07:00"),
        # Fall back. Run in the first 02:30 slot only.
        ("Every day at 02:30", "2027-10-31 00:29", "2027-10-31 00:30"),
        ("Every day at 02:30", "2027-10-31 00:30", "2027-11-01 01:30"),
        ("Every day at 02:30", "2027-10-31 01:15", "2027-11-01 01:30"),
    ],
)
def test_local_recurring_slots_across_dst(repeat, after, next_at):
    assert next_occurrence(repeat, tz="Europe/Prague", after=stamp(after)) == stamp(next_at)


def test_relative_time_uses_elapsed_seconds_across_dst():
    plan = parse_plan(
        "remind me in 30m to call", tz="Europe/Prague", now=stamp("2027-03-28 00:45")
    )
    assert plan.next_at == stamp("2027-03-28 01:15")
