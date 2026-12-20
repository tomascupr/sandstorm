"""Durable claims, owner checks and state transitions for Slack routines."""

import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime

import pytest

from sandstorm.routines import Routine, RoutineStore

TASK = Routine("r1", "T1", "U1", "", "", "Review overdue invoices", "UTC", 100)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "state" / "routines.sqlite3"


@pytest.fixture
def store(path):
    return RoutineStore(path)


def test_lazy_private_storage_and_reopen(store, path):
    assert not store.exists
    assert store.list("T1", "U1") == []
    assert store.get("T1", "U1", "r1") is None
    store.recover("T1", now=101)
    store.purge("T1")
    assert store.due("T1", now=101) == []
    assert not path.parent.exists()
    reminder = replace(TASK, reminder=True, prompt="Follow up on Příbram’s order")
    assert reminder.prompt not in repr(reminder)
    assert store.add(reminder)
    assert store.exists
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    reopened = RoutineStore(path)
    assert reopened.get("T1", "U1", "r1") == reminder
    assert reopened.list("T1", "U1")[0].reminder is True
    assert not reopened.add(TASK)
    assert reopened.due("T1", now=100) == [reminder]
    path.unlink()
    assert not store.exists
    assert store.due("T1", now=100) == []
    assert store.add(TASK)
    assert store.list("T1", "U1") == [TASK]


@pytest.mark.parametrize("changes", [{"team": ""}, {"user": ""}, {"id": ""}, {"prompt": "  "}])
def test_refuse_incomplete_task(store, changes):
    with pytest.raises(ValueError):
        store.add(replace(TASK, **changes))


def test_queue_order_limits_and_isolation(store):
    later = replace(TASK, id="r2", user="U2", next_at=102)
    sooner = replace(TASK, id="r3", next_at=99)
    for r in (later, TASK, sooner, replace(TASK, team="T2", id="r4")):
        assert store.add(r)
    assert store.list("T1", "U1") == [sooner, TASK]
    assert store.due("T1", now=101) == [sooner, TASK]
    assert store.due("T1", now=103, limit=1) == [sooner]
    assert store.due("T1", now=103, limit=0) == []
    assert store.due("T1", now=103) == [sooner, TASK, later]
    assert store.claim(later, now=101) is None
    for foreign in [replace(TASK, team="T2"), replace(TASK, user="U2")]:
        assert store.get(foreign.team, foreign.user, foreign.id) is None
        assert not store.change(foreign, "delete", now=101)
        assert store.claim(foreign, now=101) is None
    assert store.claim(replace(TASK, channel="C1"), now=101) is None
    assert store.get("T1", "U1", "r1") == TASK


def test_concurrent_adds_enforce_owner_limit_across_connections(store, path):
    def try_add(index):
        try:
            return RoutineStore(path).add(replace(TASK, id=str(index)))
        except ValueError as exc:
            assert "10 saved routines" in str(exc)
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(try_add, range(16))) == 10
    paused, done, *others = store.list("T1", "U1")
    assert store.change(paused, "pause", now=20)
    assert store.finish(store.claim(done, now=100), now=101, status="done")
    assert not store.add(others[0])
    assert not try_add(20)
    assert store.add(replace(TASK, user="U2", id="r2"))
    assert store.add(replace(TASK, team="T2", id="r3"))
    assert store.change(others[0], "delete", now=102)
    assert try_add(20)


def test_single_claim_across_competing_workers_and_one_off_completion(store, path):
    assert store.add(TASK)
    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = pool.map(lambda _: RoutineStore(path).claim(TASK, now=105), range(12))
        (running,) = [claim for claim in claims if claim]
    assert running == replace(TASK, state="running", version=2)
    assert store.get("T1", "U1", "r1") == running
    assert not store.change(running, "delete", now=108)
    assert not store.change(TASK, "pause", now=108)
    assert store.finish(running, now=109, status="done")
    assert not store.finish(running, now=110, status="failed")
    assert not store.due("T1", now=200)
    (done,) = store.list("T1", "U1")
    assert done == replace(TASK, state="done", version=3, last_status="done", last_at=109)
    assert not store.change(done, "run", now=202)
    assert store.change(done, "delete", now=202)
    assert not store.list("T1", "U1")
    assert TASK.prompt.encode() not in path.read_bytes()


def test_stale_buttons_and_pending_dispatch_are_invalid_after_pause_resume(store):
    store.add(TASK)
    assert store.change(TASK, "pause", now=20)
    (paused,) = store.list("T1", "U1")
    assert not store.due("T1", now=105)
    assert not store.change(paused, "run", now=30)
    assert store.change(paused, "resume", now=40)
    assert not store.change(TASK, "delete", now=50)
    assert store.claim(TASK, now=105) is None
    assert store.due("T1", now=105) == [replace(TASK, version=3)]


def test_failure_pauses_and_past_followup_requires_a_new_time(store):
    store.add(TASK)
    assert store.finish(store.claim(TASK, now=100), now=115, status="failed")
    (paused,) = store.list("T1", "U1")
    assert paused.state == "paused" and paused.last_status == "failed"
    with pytest.raises(ValueError, match="time has passed"):
        store.change(paused, "resume", now=116)
    assert not store.due("T1", now=118)


def test_scheduled_time_zone_unavailable_after_deploy_pauses_next_run(store):
    task = replace(TASK, repeat="Every day at 08:00", tz="Unavailable/Zone")
    store.add(task)
    assert store.finish(store.claim(task, now=100), now=110, status="done")
    (paused,) = store.list("T1", "U1")
    assert paused.state == "paused" and paused.last_status == "done"
    assert store.change(paused, "delete", now=115)


def test_manual_run_and_late_poll_keep_local_schedule_across_dst(store):
    before = int(datetime.fromisoformat("2026-03-23T08:00:00Z").timestamp())
    after = int(datetime.fromisoformat("2026-03-30T07:00:00Z").timestamp())
    task = replace(TASK, tz="Europe/Prague", next_at=before, repeat="Every Monday at 09:00")
    store.add(task)
    assert store.change(task, "run", now=before - 60)
    (early,) = store.due("T1", now=before - 60)
    assert store.finish(store.claim(early, now=before - 60), now=before - 30, status="done")
    (monday,) = store.due("T1", now=before)
    assert monday.next_at == before
    assert store.finish(store.claim(monday, now=before), now=before + 30, status="done")
    (late,) = store.due("T1", now=after + 14 * 86400)
    assert late.next_at == after
    assert store.finish(
        store.claim(late, now=after + 14 * 86400), now=after + 15 * 86400, status="done"
    )
    assert store.get("T1", "U1", "r1").next_at == after + 21 * 86400


def test_restart_separates_interrupted_work_from_unclaimed_and_other_teams(store, path):
    recurring = replace(TASK, repeat="Every day at 08:00")
    ready = replace(TASK, id="r2")
    foreign = replace(TASK, team="T2", id="r3")
    for r in (recurring, ready, foreign):
        store.add(r)
    running = store.claim(recurring, now=101)
    other = store.claim(foreign, now=101)
    reopened = RoutineStore(path)
    reopened.recover("T1", now=120)
    assert reopened.due("T1", now=120) == [ready]
    assert reopened.get("T2", "U1", "r3") == other
    assert not store.finish(running, now=122, status="done")
    paused = reopened.get("T1", "U1", "r1")
    assert paused is not None
    assert paused.state == "paused" and paused.last_status == "interrupted"
    assert reopened.change(paused, "resume", now=125)
    resumed = reopened.get("T1", "U1", "r1")
    assert resumed and resumed.next_at == 8 * 3600


def test_channel_purge_and_uninstall_ignore_late_completions(store):
    channel = replace(TASK, channel="C1", thread_ts="20.001")
    dm = replace(TASK, id="r2")
    other = replace(TASK, team="T2", channel="C1", id="r3")
    for r in (channel, dm, other):
        store.add(r)
    running = store.claim(channel, now=101)
    store.purge("T1", "C1")
    assert not store.finish(running, now=102, status="done")
    assert store.list("T1", "U1") == [dm]
    store.purge("T1")
    assert not store.list("T1", "U1")
    assert store.list("T2", "U1") == [other]
