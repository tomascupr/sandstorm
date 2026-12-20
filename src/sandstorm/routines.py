"""Durable Slack routines. Claim work before dispatch and never replay uncertain effects."""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from .routine_time import next_occurrence

_LIMIT = 10
_SCHEMA = """
CREATE TABLE IF NOT EXISTS routines (
    id TEXT PRIMARY KEY, team TEXT NOT NULL, user TEXT NOT NULL,
    channel TEXT NOT NULL, thread_ts TEXT NOT NULL, prompt TEXT NOT NULL,
    tz TEXT NOT NULL, next_at INTEGER NOT NULL, repeat TEXT NOT NULL, reminder INTEGER NOT NULL,
    state TEXT NOT NULL, version INTEGER NOT NULL,
    last_at INTEGER NOT NULL, last_status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS owner ON routines(team, user);
CREATE INDEX IF NOT EXISTS queue ON routines(team, state, next_at);
"""


@dataclass(frozen=True, slots=True)
class Routine:
    id: str
    team: str
    user: str
    channel: str
    thread_ts: str
    prompt: str = field(repr=False)
    tz: str
    next_at: int
    repeat: str = ""
    reminder: bool = False
    state: str = "active"
    version: int = 1
    last_at: int = 0
    last_status: str = ""


def _routine(row: sqlite3.Row) -> Routine:
    return Routine(**dict(row, reminder=bool(row["reminder"])))


def _find(db: sqlite3.Connection, team: str, user: str, id: str) -> Routine | None:
    row = db.execute(
        "SELECT * FROM routines WHERE team=? AND user=? AND id=?", (team, user, id)
    ).fetchone()
    return _routine(row) if row else None


class RoutineStore:
    """Slack workspace IDs, not Enterprise Grid IDs, scope both ownership and dispatch."""

    def __init__(self, path: str | Path = ".sandstorm/routines.sqlite3"):
        self._path = Path(path)
        self._ready = False

    @property
    def exists(self) -> bool:
        return self._path.exists()

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if not self._ready or not self.exists:
            self._ready = False
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self._path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        with closing(sqlite3.connect(self._path, timeout=0.25)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA secure_delete=ON")
            if not self._ready:
                db.executescript(_SCHEMA)
                self._ready = True
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db

    def add(self, r: Routine) -> bool:
        if not r.team or not r.user or not r.id or not r.prompt.strip():
            raise ValueError("A routine needs a workspace, an owner, an ID and a task.")
        if r.state != "active" or r.version != 1:
            raise ValueError("Only a new routine can be scheduled.")
        with self._transaction(write=True) as db:
            if db.execute("SELECT 1 FROM routines WHERE id=?", (r.id,)).fetchone():
                return False
            count = db.execute(
                "SELECT COUNT(*) FROM routines WHERE team=? AND user=?", (r.team, r.user)
            ).fetchone()[0]
            if count >= _LIMIT:
                raise ValueError(
                    f"You have {_LIMIT} saved routines, including paused and completed ones. "
                    "Delete one before adding another."
                )
            db.execute(
                """INSERT INTO routines VALUES (
                    :id, :team, :user, :channel, :thread_ts, :prompt, :tz, :next_at, :repeat,
                    :reminder, :state, :version, :last_at, :last_status)""",
                asdict(r),
            )
            return True

    def get(self, team: str, user: str, id: str) -> Routine | None:
        if not self.exists:
            return None
        with self._transaction() as db:
            return _find(db, team, user, id)

    def list(self, team: str, user: str) -> list[Routine]:
        if not self.exists:
            return []
        with self._transaction() as db:
            rows = db.execute(
                """SELECT * FROM routines WHERE team=? AND user=?
                   ORDER BY state='done', state='paused', next_at, id""",
                (team, user),
            )
            return [_routine(row) for row in rows]

    def due(self, team: str, *, now: int, limit: int = 5) -> list[Routine]:
        if limit < 1 or not self.exists:
            return []
        with self._transaction() as db:
            rows = db.execute(
                """SELECT * FROM routines WHERE team=? AND state='active' AND next_at<=?
                   ORDER BY next_at, id LIMIT ?""",
                (team, now, limit),
            )
            return [_routine(row) for row in rows]

    def _update(self, old: Routine, new: Routine | None) -> bool:
        if not self.exists:
            return False
        with self._transaction(write=True) as db:
            # Compare the entire snapshot under the write lock. In particular, a stale
            # button or pending dispatch cannot act after a pause and resume cycle.
            if _find(db, old.team, old.user, old.id) != old:
                return False
            if new is None:
                db.execute("DELETE FROM routines WHERE id=?", (old.id,))
            else:
                db.execute(
                    """UPDATE routines SET state=:state, next_at=:next_at, last_at=:last_at,
                       last_status=:last_status, version=version+1 WHERE id=:id""",
                    asdict(new),
                )
            return True

    def change(self, r: Routine, action: str, *, now: int) -> bool:
        if action == "delete" and r.state != "running":
            return self._update(r, None)
        if action == "pause" and r.state == "active":
            return self._update(r, replace(r, state="paused"))
        if action == "run" and r.state == "active":
            return self._update(r, replace(r, next_at=now))
        if action == "resume" and r.state == "paused":
            when = r.next_at
            if r.repeat:
                when = next_occurrence(r.repeat, tz=r.tz, after=now)
            elif when <= now:
                raise ValueError("That time has passed. Create a new follow-up for a future time.")
            return self._update(r, replace(r, state="active", next_at=when))
        return False

    def claim(self, r: Routine, *, now: int) -> Routine | None:
        if r.state != "active" or r.next_at > now:
            return None
        running = replace(r, state="running", version=r.version + 1)
        return running if self._update(r, running) else None

    def finish(self, r: Routine, *, now: int, status: str) -> bool:
        if r.state != "running":
            return False
        state = "done" if status == "done" else "paused"
        when = r.next_at
        if state == "done" and r.repeat:
            # Calculate from completion so missed occurrences coalesce into this one run.
            try:
                when = next_occurrence(r.repeat, tz=r.tz, after=now)
            except ValueError:
                # A saved time zone can disappear after an upgrade. Preserve the result.
                state = "paused"
            else:
                state = "active"
        return self._update(
            r, replace(r, state=state, next_at=when, last_at=now, last_status=status)
        )

    def recover(self, team: str, *, now: int) -> None:
        """Once at startup, pause work the previous worker may have already delivered."""
        if not self.exists:
            return
        with self._transaction(write=True) as db:
            db.execute(
                """UPDATE routines SET state='paused', last_at=?, last_status='interrupted',
                   version=version+1 WHERE team=? AND state='running'""",
                (now, team),
            )

    def purge(self, team: str, channel: str = "") -> None:
        if not self.exists:
            return
        with self._transaction(write=True) as db:
            db.execute(
                "DELETE FROM routines WHERE team=? AND (?='' OR channel=?)",
                (team, channel, channel),
            )
