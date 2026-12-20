"""Workspace-scoped Slack knowledge. Only extracted labels and corrections belong here."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from collections.abc import Iterable, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

SourceKey = tuple[str, str, str]  # workspace, channel, message timestamp

_DAY = 86400
_DELETED = 2**63 - 1
_KINDS = {
    "decision": (
        "decisions decide decided agreed approved rozhodnuti rozhodli schvalili "
        "beschluss beschlossen entscheidung entschieden"
    ),
    "owner": (
        "owners owns owned manages responsible vlastnik vlastni odpovida zodpovida "
        "verantwortlich zustandig betreut"
    ),
    "process": (
        "processes procedure runbook sop policy postup proces pravidlo prozess ablauf "
        "richtlinie regel"
    ),
    "fact": "facts fakt",
}
_KIND_WORDS = {word: kind for kind, words in _KINDS.items() for word in (kind, *words.split())}
_COMMON = (
    "a an about after and are at before by did do does for from how in is it of on or our "
    "the to was we what when where which who why with you your "
    "co je jak jsme kdy kdo kde na o pro se v ve z za "
    "der die das ein fur haben ist und wann wer wie wir"
)
_STOP_WORDS = frozenset(_COMMON.split())

# Ordinary indexed terms work even on Python builds without SQLite FTS5. Deleting a
# fact also deletes its terms, including on source edits and manual corrections.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS facts (
    id TEXT PRIMARY KEY, source BLOB NOT NULL UNIQUE,
    team_id TEXT NOT NULL, channel_id TEXT NOT NULL, message_ts TEXT NOT NULL,
    revision TEXT NOT NULL, version INTEGER NOT NULL, author_id TEXT NOT NULL,
    kind TEXT NOT NULL, text TEXT NOT NULL, subject TEXT NOT NULL, corrected_by TEXT,
    learned INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS recent ON facts(team_id, version DESC);
CREATE INDEX IF NOT EXISTS recent_kind ON facts(team_id, kind, version DESC);
CREATE INDEX IF NOT EXISTS in_channel ON facts(team_id, channel_id, version DESC);
CREATE INDEX IF NOT EXISTS expiration ON facts(learned);
CREATE TABLE IF NOT EXISTS terms (
    team_id TEXT NOT NULL, term TEXT NOT NULL,
    fact_id TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
    weight INTEGER NOT NULL, PRIMARY KEY (team_id, term, fact_id)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS for_fact ON terms(fact_id);
CREATE TABLE IF NOT EXISTS hidden (
    source BLOB PRIMARY KEY, team_id TEXT NOT NULL, version INTEGER NOT NULL, removed INTEGER
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS unhide ON hidden(removed);
CREATE INDEX IF NOT EXISTS hidden_team ON hidden(team_id);
CREATE TABLE IF NOT EXISTS reservations (
    source BLOB NOT NULL, version INTEGER NOT NULL, team_id TEXT NOT NULL,
    created INTEGER NOT NULL, PRIMARY KEY (source, version)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS spending ON reservations(team_id, created);
CREATE INDEX IF NOT EXISTS release ON reservations(created);
"""


@dataclass(frozen=True)
class Fact:
    id: str
    team_id: str
    channel_id: str
    message_ts: str
    revision: str
    author_id: str
    kind: str
    text: str
    subject: str = ""
    corrected_by: str | None = None


def _fact(row: sqlite3.Row) -> Fact:
    return Fact(**{field: row[field] for field in Fact.__dataclass_fields__})


def _version(timestamp: str) -> int:
    """Compare Slack timestamps exactly, including single-microsecond edits."""
    if not re.fullmatch(r"[0-9]{1,12}(?:\.[0-9]{1,6})?", timestamp):
        raise ValueError("Invalid Slack timestamp")
    seconds, _, fraction = timestamp.partition(".")
    return int(seconds) * 1_000_000 + int(fraction.ljust(6, "0"))


def _source(team: str, channel: str, ts: str) -> bytes:
    if not team or not channel:
        raise ValueError("A workspace and channel are required")
    return hashlib.sha256(f"{team}\0{channel}\0{_version(ts)}".encode()).digest()


def fold_text(text: str) -> str:
    """Match topic words and certainty cues even when people omit accents."""
    folded = unicodedata.normalize("NFKD", text.casefold())
    return "".join(c for c in folded if not unicodedata.combining(c))


def terms(text: str) -> list[str]:
    """Use the same Unicode folding and tokenization for extraction and lookup."""
    return [word for word in re.findall(r"[^\W_]+", fold_text(text)) if word not in _STOP_WORDS]


def _index(db: sqlite3.Connection, fact: Fact) -> None:
    weights = dict.fromkeys(terms(fact.text), 1)
    weights.update(dict.fromkeys(terms(fact.subject), 2))
    db.executemany(
        "INSERT INTO terms VALUES (?, ?, ?, ?)",
        ((fact.team_id, term, fact.id, weight) for term, weight in weights.items()),
    )


def _stale(db: sqlite3.Connection, source: bytes, version: int) -> bool:
    # A newer extraction may be in flight while an earlier model call finishes.
    return bool(
        db.execute(
            """SELECT 1 FROM facts WHERE source=?1 AND version>=?2
               UNION ALL SELECT 1 FROM hidden WHERE source=?1 AND version>=?2
               UNION ALL SELECT 1 FROM reservations WHERE source=?1 AND version>?2""",
            (source, version),
        ).fetchone()
    )


class BrainStore:
    """Lazy local SQLite store. Slack must verify live access before displaying any result."""

    def __init__(
        self, path: str | Path = ".sandstorm/brain.sqlite3", *, retention_days: int = 180
    ):
        if retention_days < 1:
            raise ValueError("retention_days must be positive")
        self._path = Path(path)
        self._ttl = retention_days * _DAY
        self._ready = False

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # A local data reset can remove the DB while the Slack worker stays up.
        if not self._ready or not self._path.exists():
            self._ready = False
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self._path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
        with closing(sqlite3.connect(self._path, timeout=0.25)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA secure_delete=ON")
            if not self._ready:
                db.executescript(_SCHEMA)
                self._ready = True
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            db.execute("DELETE FROM facts WHERE learned<=?", (now - self._ttl,))
            db.execute("DELETE FROM hidden WHERE removed<=?", (now - self._ttl,))
            db.execute("DELETE FROM reservations WHERE created<=?", (now - _DAY,))
            yield db

    def reserve_extraction(
        self, team_id: str, channel_id: str, message_ts: str, *, revision: str, daily_limit: int
    ) -> bool:
        """Charge once before calling a model. The UTC cap survives retries and restarts."""
        source, version = _source(team_id, channel_id, message_ts), _version(revision)
        if daily_limit < 1 or version < _version(message_ts):
            return False
        with self._transaction() as db:
            if _stale(db, source, version):
                return False
            now = int(time.time())
            count = db.execute(
                "SELECT count(*) FROM reservations WHERE team_id=? AND created>=?",
                (team_id, now - now % _DAY),
            ).fetchone()[0]
            if count >= daily_limit:
                return False
            return bool(
                db.execute(
                    "INSERT OR IGNORE INTO reservations VALUES (?, ?, ?, ?)",
                    (source, version, team_id, now),
                ).rowcount
            )

    def observe(
        self,
        team_id: str,
        channel_id: str,
        message_ts: str,
        *,
        revision: str,
        author_id: str,
        kind: str,
        text: str,
        subject: str = "",
    ) -> Fact | None:
        """Replace an older extraction in place, keeping a stable correction handle."""
        source, version = _source(team_id, channel_id, message_ts), _version(revision)
        text, subject = text.strip(), subject.strip()
        if not author_id or kind not in _KINDS or not 1 <= len(text) <= 512 or len(subject) > 128:
            raise ValueError("Invalid extracted fact")
        with self._transaction() as db:
            if version < _version(message_ts) or _stale(db, source, version):
                return None
            prior = db.execute("SELECT id FROM facts WHERE source=?", (source,)).fetchone()
            fact = Fact(
                prior["id"] if prior else secrets.token_hex(6),
                team_id,
                channel_id,
                message_ts,
                revision,
                author_id,
                kind,
                text,
                subject,
            )
            db.execute("DELETE FROM hidden WHERE source=?", (source,))
            db.execute("DELETE FROM facts WHERE source=?", (source,))
            db.execute(
                """INSERT INTO facts VALUES (
                    :id, :source, :team_id, :channel_id, :message_ts, :revision, :version,
                    :author_id, :kind, :text, :subject, :corrected_by, :learned)""",
                dict(
                    asdict(fact),
                    source=source,
                    version=version,
                    learned=int(time.time()),
                ),
            )
            _index(db, fact)
            return fact

    def discard(
        self,
        team_id: str,
        channel_id: str,
        message_ts: str,
        *,
        revision: str,
        invalidate_current: bool = False,
    ) -> None:
        """Drop a non-fact edit, or revoke only the version found stale by a live read."""
        source, version = _source(team_id, channel_id, message_ts), _version(revision)
        with self._transaction() as db:
            if invalidate_current:
                # Another edit can land while Slack is checking the old version.
                removed = db.execute(
                    "DELETE FROM facts WHERE source=? AND version=?", (source, version)
                )
                if not removed.rowcount:
                    return
            else:
                if _stale(db, source, version):
                    return
                db.execute("DELETE FROM facts WHERE source=?", (source,))
            db.execute(
                "INSERT OR REPLACE INTO hidden VALUES (?, ?, ?, ?)",
                (source, team_id, version, int(time.time())),
            )

    def delete_source(self, team_id: str, channel_id: str, message_ts: str) -> None:
        source = _source(team_id, channel_id, message_ts)
        with self._transaction() as db:
            db.execute("DELETE FROM facts WHERE source=?", (source,))
            db.execute(
                """INSERT INTO hidden VALUES (?, ?, ?, ?) ON CONFLICT(source) DO UPDATE
                   SET version=excluded.version, removed=excluded.removed
                   WHERE hidden.removed IS NOT NULL""",
                (source, team_id, _DELETED, int(time.time())),
            )

    def source_states(self, keys: Iterable[SourceKey]) -> dict[SourceKey, Fact | None]:
        """Resolve live search hits in one snapshot. Omit hidden sources entirely.

        A present key with value None has no local fact or correction. Keep the
        caller's original keys even when timestamps have equivalent spellings.
        """
        requested = {key: _source(*key) for key in keys}
        if not requested:
            return {}
        sources = list(set(requested.values()))
        visible: dict[bytes, Fact | None] = {}
        with self._transaction() as db:
            size = db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - 1
            for start in range(0, len(sources), size):
                batch = sources[start : start + size]
                values = ",".join("(?)" for _ in batch)
                rows = db.execute(
                    f"""WITH requested(source) AS (VALUES {values})
                        SELECT r.source AS requested_source, f.* FROM requested r
                        LEFT JOIN facts f ON f.source=r.source
                        LEFT JOIN hidden h ON h.source=r.source AND h.version=?
                        WHERE h.source IS NULL""",
                    (*batch, _DELETED),
                )
                for row in rows:
                    visible[row["requested_source"]] = _fact(row) if row["id"] else None
        return {key: visible[source] for key, source in requested.items() if source in visible}

    def purge_channel(self, team_id: str, channel_id: str) -> None:
        with self._transaction() as db:
            db.execute(
                """INSERT OR IGNORE INTO hidden SELECT source, team_id, ?, ? FROM facts
                   WHERE team_id=? AND channel_id=?""",
                (_DELETED, int(time.time()), team_id, channel_id),
            )
            db.execute("DELETE FROM facts WHERE team_id=? AND channel_id=?", (team_id, channel_id))

    def purge_team(self, team_id: str) -> None:
        """Remove even the suppression fingerprints and daily counts on uninstall."""
        with self._transaction() as db:
            for table in ("facts", "hidden", "reservations"):
                db.execute(f"DELETE FROM {table} WHERE team_id=?", (team_id,))

    def get(self, team_id: str, fact_id: str) -> Fact | None:
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM facts WHERE team_id=? AND id=?", (team_id, fact_id)
            ).fetchone()
            return _fact(row) if row else None

    def search(
        self, team_id: str, query: str, *, channel_id: str | None = None, limit: int = 10
    ) -> list[Fact]:
        """Rank by token coverage, subject matches and recency. Diversify repeated labels."""
        words = list(dict.fromkeys(terms(query)))[:32]
        if limit < 1 or (query.strip() and not words):
            return []
        # "Who owns checkout?" should prefer owners of checkout without including
        # unrelated owners. A category on its own is also useful for browsing.
        kind = next((_KIND_WORDS[word] for word in words if word in _KIND_WORDS), None)
        tokens = [word for word in words if word not in _KIND_WORDS]
        # A project name is a better signal than a match on the word "project".
        if len(tokens) > 1:
            tokens = [w for w in tokens if w not in {"project", "projekt", "projektu"}] or tokens
        limit = min(limit, 100)
        params: list[str | int] = [team_id]
        if tokens:
            placeholders = ",".join("?" for _ in tokens)
            sql = f"""SELECT f.* FROM terms t JOIN facts f ON f.id=t.fact_id
                      WHERE t.team_id=? AND t.term IN ({placeholders})"""
            params.extend(tokens)
        else:
            sql = "SELECT f.* FROM facts f WHERE f.team_id=?"
        if channel_id is not None:
            sql += " AND f.channel_id=?"
            params.append(channel_id)
        if tokens:
            sql += " GROUP BY f.id ORDER BY count(*) DESC,"
            if kind:
                sql += " (f.kind=?) DESC,"
                params.append(kind)
            sql += " sum(t.weight) DESC, f.version DESC"
        else:
            if kind:
                sql += " AND f.kind=?"
                params.append(kind)
            sql += " ORDER BY f.version DESC"
        with self._transaction() as db:
            rows = db.execute(sql + " LIMIT ?", (*params, limit * 3))
            seen = set()
            matches, repeated = [], []
            for row in rows:
                fact = _fact(row)
                key = (fact.channel_id, fact.kind, fact.subject.casefold(), fact.text.casefold())
                (repeated if key in seen else matches).append(fact)
                seen.add(key)
            return (matches + repeated)[:limit]

    def correct(
        self, team_id: str, fact_id: str, *, user_id: str, text: str, is_admin: bool = False
    ) -> bool:
        text = text.strip()
        if not user_id or not 1 <= len(text) <= 512:
            return False
        with self._transaction() as db:
            row = db.execute(
                "SELECT * FROM facts WHERE team_id=? AND id=? AND (author_id=? OR ?)",
                (team_id, fact_id, user_id, is_admin),
            ).fetchone()
            if not row:
                return False
            db.execute(
                "UPDATE facts SET text=?, subject='', corrected_by=? WHERE id=?",
                (text, user_id, fact_id),
            )
            db.execute("DELETE FROM terms WHERE fact_id=?", (fact_id,))
            _index(db, replace(_fact(row), text=text, subject=""))
            return True

    def forget(self, team_id: str, fact_id: str, *, user_id: str, is_admin: bool = False) -> bool:
        if not user_id:
            return False
        with self._transaction() as db:
            row = db.execute(
                "SELECT source FROM facts WHERE team_id=? AND id=? AND (author_id=? OR ?)",
                (team_id, fact_id, user_id, is_admin),
            ).fetchone()
            if not row:
                return False
            db.execute("DELETE FROM facts WHERE id=?", (fact_id,))
            # Only an explicit forget survives the retention period. Keep no content,
            # author, channel ID or timestamp in the suppression record.
            db.execute(
                "INSERT OR REPLACE INTO hidden VALUES (?, ?, ?, NULL)",
                (row["source"], team_id, _DELETED),
            )
            return True
