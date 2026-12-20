"""Persistence, retrieval and source lifecycle tests using only temporary SQLite stores."""

import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from types import SimpleNamespace

import pytest

from sandstorm import brain
from sandstorm.brain import BrainStore

SOURCE = ("T1", "C1", "1734290001.000012")


@pytest.fixture
def path(tmp_path):
    return tmp_path / "state" / "brain.sqlite3"


@pytest.fixture
def store(path):
    return BrainStore(path)


@pytest.fixture
def clock(monkeypatch):
    # One second before UTC midnight. Avoid changing the process-wide time module.
    clock = SimpleNamespace(now=86_399)
    monkeypatch.setattr(brain, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


def observe(store, source=SOURCE, *, revision=None, text="checkout", **fields):
    return store.observe(
        *source,
        revision=revision or source[2],
        author_id="U1",
        kind="owner",
        text=text,
        **fields,
    )


def test_lazy_private_and_durable(store, path):
    assert not path.parent.exists()
    fact = observe(store)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    reopened = BrainStore(path)
    assert reopened.get("T1", fact.id) == fact == reopened.get_source(*SOURCE)
    assert reopened.get("T2", fact.id) is None
    assert reopened.get_source("T1", "C2", SOURCE[2]) is None
    assert reopened.search("T2", "checkout") == []


def test_removing_local_state_recreates_an_empty_private_store(store, path):
    observe(store)
    path.unlink()
    assert store.search("T1", "") == []
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_relevance_recent_first_and_distinct_sources(store):
    older = observe(store, ("T1", "C1", "1"), text="ČÚPR delivery", subject="Rohlík")
    newer = observe(store, ("T1", "C1", "2"), text="ČÚPR delivery", subject="Rohlík")
    other = observe(store, ("T1", "C1", "3"), text="delivery metrics")
    foreign = observe(store, ("T1", "C2", "4"), text="new route")
    observe(store, ("T2", "C1", "5"), text="delivery rohlik")
    assert store.search("T1", "who owns rohlík and delivery?", limit=2) == [newer, other]
    assert store.search("T1", "Kdo je Cupr?") == [newer, older]
    assert store.search("T1", "", limit=1) == [foreign]
    assert store.search("T1", "", channel_id="C1", limit=1) == [other]
    assert store.search("T1", "route", channel_id="C1") == []
    assert store.search("T1", "route", limit=0) == []
    assert store.search("T1", "?!?") == []


def test_search_uses_literal_tokens_and_non_latin_scripts(store):
    fact = observe(store, text="Straße Ма́ркетинг_Москва 東京")
    assert store.search("T1", "STRASSE") == [fact]
    assert store.search("T1", 'маркетинг "москва"') == [fact]
    assert store.search("T1", "東京") == [fact]
    assert store.search("T1", "'); DROP TABLE facts;--") == []
    assert store.search("T1", "owner") == [fact]


def test_query_kind_prioritizes_relevant_topics_instead_of_unrelated_people(store):
    responsible = observe(store, ("T1", "C1", "10"))
    unrelated = observe(store, ("T1", "C1", "20"), text="returns")
    decision = store.observe(
        "T1", "C1", "30", revision="30", author_id="U1", kind="decision", text="checkout"
    )
    assert store.search("T1", "Who owns checkout?") == [responsible, decision]
    assert store.search("T1", "Kdo je vlastník checkout?") == [responsible, decision]
    assert store.search("T1", "owners") == [unrelated, responsible]
    assert store.search("T1", "decisions") == [decision]
    assert store.search("T1", "decision about runway") == []


def test_source_versions_and_replays_never_downgrade(store, path):
    first = observe(store, text="oldtopic")
    second = observe(store, revision="1734290001.000013", text="newtopic")
    assert second.id == first.id
    assert store.search("T1", "oldtopic") == []
    assert observe(store) is None
    assert observe(store, revision=second.revision, text="retry") is None
    store.discard(*SOURCE, revision=first.revision)
    assert BrainStore(path).search("T1", "newtopic") == [second]
    assert b"oldtopic" not in path.read_bytes()


def test_edit_can_stop_being_knowledge_and_then_return(store):
    old = observe(store)
    store.discard(*SOURCE, revision="1734290001.000014")
    assert store.get("T1", old.id) is None
    assert not store.source_hidden(*SOURCE)  # still available to Slack live search
    assert observe(store, revision="1734290001.000013") is None
    assert observe(store, revision="1734290001.000014") is None
    latest = observe(store, revision="1734290001.000015")
    assert store.search("T1", "checkout") == [latest]


def test_earlier_model_result_cannot_overwrite_later_pending_edit(store):
    assert store.reserve_extraction(*SOURCE, revision=SOURCE[2], daily_limit=5)
    assert store.reserve_extraction(*SOURCE, revision="1734290002.1", daily_limit=5)
    assert observe(store) is None
    assert observe(store, revision="1734290002.100000")
    assert not store.reserve_extraction(*SOURCE, revision="1734290002.100", daily_limit=5)


def test_stale_live_read_invalidates_only_the_exact_observed_version(store):
    fact = observe(store)
    store.discard(*SOURCE, revision=fact.revision)  # Ordinary duplicate delivery.
    assert store.get_source(*SOURCE) == fact
    store.discard(*SOURCE, revision=fact.revision, invalidate_current=True)
    assert store.get_source(*SOURCE) is None
    assert observe(store) is None
    newer = observe(store, revision="1734290002.100")
    store.discard(*SOURCE, revision=fact.revision, invalidate_current=True)
    assert store.get_source(*SOURCE) == newer


def test_delete_beats_in_flight_or_out_of_order_source(store, clock):
    store.delete_source(*SOURCE)
    assert store.source_hidden(*SOURCE)
    assert not store.source_hidden("T2", "C1", SOURCE[2])
    assert observe(store) is None
    assert not store.reserve_extraction(*SOURCE, revision=SOURCE[2], daily_limit=5)
    clock.now += 180 * 86400
    assert not store.source_hidden(*SOURCE)


@pytest.mark.parametrize(
    ("team", "user", "admin"), [("T1", "U2", False), ("T2", "U1", True), ("T1", "", True)]
)
def test_change_requires_owner_or_workspace_admin(store, team, user, admin):
    fact = observe(store)
    assert not store.correct(team, fact.id, user_id=user, text="update", is_admin=admin)
    assert not store.forget(team, fact.id, user_id=user, is_admin=admin)
    assert store.get("T1", fact.id) == fact


def test_correction_replaces_stale_keywords_and_records_editor(store, path):
    fact = observe(store, subject="acquisition")
    assert not store.correct("T1", fact.id, user_id="U1", text="   ")
    assert not store.correct("T1", fact.id, user_id="U1", text="x" * 513)
    assert store.correct("T1", fact.id, user_id="U1", text="discounts")
    assert store.correct("T1", fact.id, user_id="UA", text="  Invoicing  ", is_admin=True)
    assert observe(store) is None
    corrected = BrainStore(path).get_source(*SOURCE)
    assert corrected.corrected_by == "UA"
    assert corrected.author_id == "U1"
    assert corrected.text == "Invoicing"
    assert store.search("T1", "invoicing") == [corrected]
    assert store.search("T1", "acquisition discounts checkout") == []
    assert observe(store, revision="1734290002.123").corrected_by is None


@pytest.mark.parametrize(("user", "admin"), [("U1", False), ("UA", True)])
def test_forget_erases_content_and_persists_only_suppression(store, path, clock, user, admin):
    fact = observe(store, text="privatephrase", subject="privatecategory")
    assert store.forget("T1", fact.id, user_id=user, is_admin=admin)
    assert not store.forget("T1", fact.id, user_id=user, is_admin=admin)
    store.delete_source(*SOURCE)  # cannot turn a permanent suppression into an expiring one
    clock.now += 365 * 86400
    reopened = BrainStore(path)
    assert reopened.source_hidden(*SOURCE)
    assert reopened.get_source(*SOURCE) is None
    assert not observe(reopened, revision="1734290003.000012")
    assert not reopened.search("T1", "")
    data = path.read_bytes()
    for value in (fact.text, fact.subject, fact.message_ts, fact.id):
        assert value.encode() not in data


def test_channel_purge_and_uninstall_have_different_scopes(store):
    assert store.reserve_extraction(*SOURCE, revision=SOURCE[2], daily_limit=1)
    removed = observe(store)
    kept = observe(store, ("T1", "C2", SOURCE[2]))
    foreign = observe(store, ("T2", "C1", SOURCE[2]))
    store.purge_channel("T1", "C1")
    assert store.search("T1", "") == [kept]
    assert store.get("T1", removed.id) is None
    assert observe(store) is None
    assert store.source_hidden(*SOURCE)
    store.purge_team("T1")
    assert store.search("T1", "") == []
    assert not store.source_hidden(*SOURCE)
    assert store.reserve_extraction(*SOURCE, revision=SOURCE[2], daily_limit=1)
    assert store.search("T2", "checkout") == [foreign]


def test_ttl_removes_text_and_index_on_read(path, clock):
    store = BrainStore(path, retention_days=1)
    fact = observe(store, text="expirycanary")
    clock.now += 86_399
    assert store.get("T1", fact.id)
    clock.now += 1
    assert store.get("T1", fact.id) is None
    assert store.search("T1", "expirycanary") == []
    assert b"expirycanary" not in path.read_bytes()


def test_tightening_retention_applies_to_previous_entries(store, path, clock):
    fact = observe(store)
    clock.now += 2 * 86400
    store.correct("T1", fact.id, user_id="U1", text="changed")
    assert BrainStore(path, retention_days=1).search("T1", "") == []


def test_budget_utc_rollover_deduplicates_for_24_hours_across_restart(store, path, clock):
    source = ("T1", "C1", "11.1")
    assert not store.reserve_extraction(*source, revision="11.1", daily_limit=0)
    assert store.reserve_extraction(*source, revision="11.1", daily_limit=1)
    assert not store.reserve_extraction("T1", "C2", "12", revision="12", daily_limit=1)
    assert store.reserve_extraction("T2", "C1", "11.1", revision="11.1", daily_limit=1)
    clock.now += 1
    reopened = BrainStore(path)
    assert not reopened.reserve_extraction("T1", "C1", "11.10", revision="11.10", daily_limit=1)
    assert reopened.reserve_extraction("T1", "C2", "12", revision="12", daily_limit=1)
    clock.now += 86_400
    assert reopened.reserve_extraction(*source, revision="11.1", daily_limit=1)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM reservations").fetchone()[0] == 1


def test_concurrent_budget_reservations_cannot_overspend(path):
    def try_reserve(n):
        store = BrainStore(path)
        return store.reserve_extraction("T1", "C1", str(n), revision=str(n), daily_limit=3)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(try_reserve, range(16)))
    assert sum(results) == 3


def test_rollback_on_id_collision_preserves_other_workspace(store, monkeypatch):
    original = observe(store)
    monkeypatch.setattr(brain.secrets, "token_hex", lambda _: original.id)
    with pytest.raises(sqlite3.IntegrityError):
        observe(store, ("T2", "C1", "123.4"))
    assert store.search("T1", "checkout") == [original]
    assert store.search("T2", "") == []
