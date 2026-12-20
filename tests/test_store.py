"""Tests for the RunStore and dashboard/runs endpoints."""

import json
import os

import pytest

from sandstorm.store import Run, RunStore


class TestRunCreation:
    def test_create_returns_run_with_running_status(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        run = store.create(id="r1", prompt="hello", model="claude-sonnet-4-20250514")
        assert run.id == "r1"
        assert run.status == "running"
        assert run.prompt == "hello"
        assert run.model == "claude-sonnet-4-20250514"

    def test_create_truncates_long_prompts(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        long_prompt = "x" * 200
        run = store.create(id="r1", prompt=long_prompt, model=None)
        assert len(run.prompt) == 100

    def test_create_sets_started_at(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        run = store.create(id="r1", prompt="test", model=None)
        assert run.started_at is not None
        assert "T" in run.started_at  # ISO format

    def test_create_tracks_files_count(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        run = store.create(id="r1", prompt="test", model=None, files_count=3)
        assert run.files_count == 3

    def test_created_run_appears_in_list(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        store.create(id="r1", prompt="hello", model=None)
        runs = store.list()
        assert len(runs) == 1
        assert runs[0]["id"] == "r1"
        assert runs[0]["status"] == "running"


class TestRunCompletion:
    def test_complete_updates_status(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        store.create(id="r1", prompt="test", model=None)
        store.complete(id="r1", cost_usd=0.05, num_turns=3, duration_secs=12.5)
        runs = store.list()
        assert runs[0]["status"] == "completed"
        assert runs[0]["cost_usd"] == 0.05
        assert runs[0]["num_turns"] == 3
        assert runs[0]["duration_secs"] == 12.5

    def test_complete_persists_to_jsonl(self, tmp_path):
        path = tmp_path / "runs.jsonl"
        store = RunStore(path=path)
        store.create(id="r1", prompt="test", model=None)
        store.complete(id="r1", cost_usd=0.01)
        assert path.exists()
        lines = path.read_text().strip().split("\n")
        assert len(lines) == 1
        data = json.loads(lines[0])
        assert data["status"] == "completed"
        assert data["cost_usd"] == 0.01

    def test_complete_unknown_id_is_noop(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        store.complete(id="nonexistent")  # should not raise


class TestRunFailure:
    def test_fail_updates_status_and_error(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        store.create(id="r1", prompt="test", model=None)
        store.fail(id="r1", error="sandbox timeout", duration_secs=300.0)
        runs = store.list()
        assert runs[0]["status"] == "error"
        assert runs[0]["error"] == "sandbox timeout"
        assert runs[0]["duration_secs"] == 300.0

    def test_fail_persists_to_jsonl(self, tmp_path):
        path = tmp_path / "runs.jsonl"
        store = RunStore(path=path)
        store.create(id="r1", prompt="test", model=None)
        store.fail(id="r1", error="boom")
        data = json.loads(path.read_text().strip())
        assert data["status"] == "error"
        assert data["error"] == "boom"

    def test_fail_unknown_id_is_noop(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        store.fail(id="nonexistent", error="err")  # should not raise


class TestListOrdering:
    def test_list_returns_newest_first(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        store.create(id="r1", prompt="first", model=None)
        store.create(id="r2", prompt="second", model=None)
        store.create(id="r3", prompt="third", model=None)
        runs = store.list()
        assert [r["id"] for r in runs] == ["r3", "r2", "r1"]

    def test_list_respects_limit(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        for i in range(10):
            store.create(id=f"r{i}", prompt=f"run {i}", model=None)
        runs = store.list(limit=3)
        assert len(runs) == 3
        assert runs[0]["id"] == "r9"  # newest

    def test_list_default_limit(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl")
        for i in range(60):
            store.create(id=f"r{i}", prompt=f"run {i}", model=None)
        runs = store.list()
        assert len(runs) == 50  # default limit

    def test_reload_orders_overlapping_runs_by_start_and_keeps_latest_feedback(self, tmp_path):
        path = tmp_path / "runs.jsonl"
        store = RunStore(path)
        slow = store.create("slow", "long request", None)
        fast = store.create("fast", "brief request", None)
        slow.started_at = "2026-04-17T00:00:00+00:00"
        fast.started_at = "2026-04-17T00:00:01+00:00"
        store.complete("fast", cost_usd=0.01)
        store.complete("slow")
        store.set_feedback("fast", "positive", "U1")

        assert RunStore(path).list() == store.list()
        assert RunStore(path, maxlen=1).list() == store.list(limit=1)

    def test_late_completion_cannot_displace_newer_runs_after_compaction(self, tmp_path):
        path = tmp_path / "runs.jsonl"
        store = RunStore(path)
        for i in range(30):
            run = store.create(f"run-{i}", "test", None)
            run.started_at = f"2026-04-17T00:00:{i:02d}+00:00"
        for i in reversed(range(30)):
            store.complete(f"run-{i}")

        expected = store.list(limit=2)
        assert RunStore(path, maxlen=2).list() == expected
        assert len(path.read_text().splitlines()) == 2
        assert RunStore(path).list() == expected


class TestJsonlPersistence:
    def test_load_from_existing_file(self, tmp_path):
        path = tmp_path / "runs.jsonl"
        # Create store and add runs, then complete them so they persist
        store1 = RunStore(path=path)
        store1.create(id="r1", prompt="first", model="claude-sonnet-4-20250514")
        store1.complete(id="r1", cost_usd=0.02, num_turns=2, duration_secs=5.0)
        store1.create(id="r2", prompt="second", model="claude-sonnet-4-20250514")
        store1.complete(id="r2", cost_usd=0.03, num_turns=4, duration_secs=10.0)

        # Create new store from same file
        store2 = RunStore(path=path)
        runs = store2.list()
        assert len(runs) == 2
        assert runs[0]["id"] == "r2"
        assert runs[0]["status"] == "completed"
        assert runs[1]["id"] == "r1"

    def test_malformed_lines_skipped(self, tmp_path):
        path = tmp_path / "runs.jsonl"
        valid_run = {
            "id": "r1",
            "prompt": "test",
            "model": None,
            "status": "completed",
            "started_at": "2025-01-01T00:00:00+00:00",
            "cost_usd": None,
            "num_turns": None,
            "duration_secs": None,
            "error": None,
            "files_count": 0,
        }
        path.write_text(
            json.dumps(valid_run)
            + "\n"
            + "not valid json\n"
            + '{"incomplete": true}\n'
            + "\n"  # blank line
        )
        store = RunStore(path=path)
        runs = store.list()
        assert len(runs) == 1
        assert runs[0]["id"] == "r1"

    def test_nonexistent_file_starts_empty(self, tmp_path):
        store = RunStore(path=tmp_path / "nonexistent" / "runs.jsonl")
        assert store.list() == []

    def test_loads_pre_upgrade_rows_without_new_fields(self, tmp_path):
        """Rows written by pre-v0.9 versions lack new replay/resume fields; they must
        still load with defaults (forward-compat for deployments upgrading in place)."""
        path = tmp_path / "runs.jsonl"
        pre_upgrade_row = {
            "id": "legacy-1",
            "prompt": "old prompt",
            "model": "claude-sonnet-4-20250514",
            "status": "completed",
            "started_at": "2025-01-01T00:00:00+00:00",
            "cost_usd": 0.02,
            "num_turns": 3,
            "duration_secs": 12.0,
            "error": None,
            "files_count": 0,
            "feedback": None,
            "feedback_user": None,
        }
        path.write_text(json.dumps(pre_upgrade_row) + "\n")
        store = RunStore(path=path)
        runs = store.list()
        assert len(runs) == 1
        r = runs[0]
        assert r["id"] == "legacy-1"
        # New fields default cleanly
        assert r["raw_prompt"] == ""
        assert r["agent_session_id"] is None
        assert r["sandbox_id"] is None
        assert r["team_id"] is None
        assert r["config_snapshot"] is None

    def test_compacts_jsonl_beyond_10x_maxlen(self, tmp_path):
        """Ties in start time use file order, including during compaction."""
        path = tmp_path / "runs.jsonl"
        with path.open("w") as f:
            for i in range(60):
                f.write(
                    json.dumps(
                        {
                            "id": f"r{i}",
                            "prompt": "p",
                            "model": None,
                            "status": "completed",
                            "started_at": "2026-04-17T00:00:00+00:00",
                        }
                    )
                    + "\n"
                )

        store = RunStore(path=path, maxlen=5)
        # File must now hold exactly the live 5 entries
        lines = path.read_text().splitlines()
        assert len(lines) == 5
        loaded_ids = [r["id"] for r in store.list()]
        assert loaded_ids[0] == "r59"

    def test_bad_limit_never_compacts_away_history(self, tmp_path):
        path = tmp_path / "runs.jsonl"
        store = RunStore(path)
        store.create("id", "task", None)
        store.complete("id")
        previous = path.read_bytes()
        with pytest.raises(ValueError):
            RunStore(path, maxlen=0)
        assert path.read_bytes() == previous

    def test_new_fields_persist_on_create_and_complete(self, tmp_path):
        path = tmp_path / "runs.jsonl"
        store = RunStore(path=path)
        store.create(
            id="r1",
            prompt="x" * 200,  # display-truncated, raw kept full
            model="claude-opus-4-7",
            team_id="T_abc",
            user_id="U_xyz",
            channel_id="C_chan",
            thread_ts="1700000000.000001",
            config_snapshot={"model": "claude-opus-4-7", "allowed_tools": ["Read"]},
        )
        store.complete(
            id="r1",
            cost_usd=0.03,
            num_turns=2,
            duration_secs=6.0,
            agent_session_id="sess_12345",
            sandbox_id="sbx_abc",
        )
        # Reload from disk to confirm persistence
        store2 = RunStore(path=path)
        runs = store2.list()
        assert len(runs) == 1
        r = runs[0]
        assert r["raw_prompt"] == "x" * 200
        assert r["team_id"] == "T_abc"
        assert r["user_id"] == "U_xyz"
        assert r["channel_id"] == "C_chan"
        assert r["thread_ts"] == "1700000000.000001"
        assert r["config_snapshot"] == {"model": "claude-opus-4-7", "allowed_tools": ["Read"]}
        assert r["agent_session_id"] == "sess_12345"
        assert r["sandbox_id"] == "sbx_abc"

    def test_empty_file_starts_empty(self, tmp_path):
        path = tmp_path / "runs.jsonl"
        path.write_text("")
        store = RunStore(path=path)
        assert store.list() == []


class TestFileWriteErrors:
    def test_write_to_readonly_path_does_not_crash(self, tmp_path):
        path = tmp_path / "readonly" / "runs.jsonl"
        store = RunStore(path=path)
        store.create(id="r1", prompt="test", model=None)
        # Make the parent directory read-only
        (tmp_path / "readonly").mkdir(exist_ok=True)
        os.chmod(tmp_path / "readonly", 0o444)
        try:
            # complete() tries to write — should not raise
            store.complete(id="r1", cost_usd=0.01)
        finally:
            os.chmod(tmp_path / "readonly", 0o755)


class TestHistoryEviction:
    def test_maxlen_evicts_oldest(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl", maxlen=3)
        store.create(id="r1", prompt="first", model=None)
        store.create(id="r2", prompt="second", model=None)
        store.create(id="r3", prompt="third", model=None)
        store.create(id="r4", prompt="fourth", model=None)  # evicts r1
        runs = store.list()
        ids = [r["id"] for r in runs]
        assert "r1" not in ids
        assert len(runs) == 3
        assert ids == ["r4", "r3", "r2"]

    def test_evicted_run_removed_from_index(self, tmp_path):
        store = RunStore(path=tmp_path / "runs.jsonl", maxlen=2)
        store.create(id="r1", prompt="first", model=None)
        store.create(id="r2", prompt="second", model=None)
        store.create(id="r3", prompt="third", model=None)  # evicts r1
        # Completing evicted run should be a no-op
        store.complete(id="r1")
        runs = store.list()
        assert len(runs) == 2
        assert all(r["id"] != "r1" for r in runs)


class TestRunDataclass:
    def test_to_dict_returns_all_fields(self):
        run = Run(
            id="r1",
            prompt="test",
            model="claude-sonnet-4-20250514",
            status="running",
            started_at="2025-01-01T00:00:00+00:00",
        )
        d = run.to_dict()
        assert d["id"] == "r1"
        assert d["cost_usd"] is None
        assert d["files_count"] == 0


class TestDashboardEndpoint:
    def test_dashboard_returns_html(self, test_env_no_auth):
        from fastapi.testclient import TestClient

        from sandstorm.main import app

        with TestClient(app) as client:
            response = client.get("/")
            assert response.status_code == 200
            assert "text/html" in response.headers["content-type"]

    def test_dashboard_html_mentions_auth_required_state(self, test_env_no_auth):
        from fastapi.testclient import TestClient

        from sandstorm.main import app

        with TestClient(app) as client:
            response = client.get("/")
            assert response.status_code == 200
            assert "Run history is private when API auth is enabled." in response.text


class TestRunsEndpoint:
    def test_runs_returns_json_array(self, test_env_no_auth):
        from fastapi.testclient import TestClient

        from sandstorm.main import app

        with TestClient(app) as client:
            response = client.get("/runs")
            assert response.status_code == 200
            data = response.json()
            assert isinstance(data, list)

    def test_runs_returns_runs_after_creation(self, tmp_path, test_env_no_auth):
        """Verify the /runs endpoint surfaces runs from the store."""
        from unittest.mock import patch

        from fastapi.testclient import TestClient

        from sandstorm.main import app
        from sandstorm.store import RunStore

        test_store = RunStore(path=tmp_path / "runs.jsonl")
        test_store.create(id="test-1", prompt="hello", model="claude-sonnet-4-20250514")
        test_store.create(id="test-2", prompt="world", model=None)
        test_store.complete(id="test-1", cost_usd=0.05, num_turns=2, duration_secs=8.0)

        with patch("sandstorm.main.run_store", test_store), TestClient(app) as client:
            response = client.get("/runs")
            assert response.status_code == 200
            data = response.json()
            assert len(data) == 2
            # Newest first
            assert data[0]["id"] == "test-2"
            assert data[0]["status"] == "running"
            assert data[1]["id"] == "test-1"
            assert data[1]["status"] == "completed"
            assert data[1]["cost_usd"] == 0.05
            assert client.get("/runs?limit=1").json() == data[:1]
            assert client.get("/runs?limit=0").status_code == 422


def test_store_persists_workspace_scope_with_private_permissions(tmp_path):
    path = tmp_path / "runs.jsonl"
    store = RunStore(path=path)
    store.create("id", "task", None, slack_workspace_id="T1", slack_shared=True)
    store.complete("id")
    assert path.stat().st_mode & 0o777 == 0o600
    run = RunStore(path=path).get("id")
    assert run.slack_workspace_id == "T1" and run.slack_shared


def test_dashboard_summary_does_not_copy_replay_data(monkeypatch, tmp_path, test_env_no_auth):
    from fastapi.testclient import TestClient

    from sandstorm import main
    from sandstorm.store import Run, RunStore

    store = RunStore(path=tmp_path / "runs.jsonl")
    monkeypatch.setattr(main, "run_store", store)
    store.create("task1", "Prompt", None, raw_prompt="hidden prompt")
    store.create("trigger-test-1", "Trigger", None, team_id="__trigger__")
    store.create(
        "task2",
        "Question",
        "sonnet",
        thread_ts="100.00003",
        config_snapshot={"files": {"input.csv": "private attachment"}},
        team_id="workspace-id",
        sandbox_id="sandbox-id",
    )
    store.fail("task2", "Stopped")
    with TestClient(main.app) as client:
        assert client.get("/runs").json()[0]["config_snapshot"]["files"]
        assert client.get("/runs?view=bad").status_code == 422

        def no_deep_copy(_run):
            raise AssertionError("Summary unexpectedly read the full run")

        monkeypatch.setattr(Run, "to_dict", no_deep_copy)
        res = client.get("/runs?view=summary")
        assert res.status_code == 200 and res.headers["cache-control"] == "no-store"
        records = res.json()
        assert [r["origin"] for r in records] == ["slack", "trigger", "api"]
        assert records[0]["error"] == "Stopped"
        assert client.get("/runs?limit=1&view=summary").json() == records[:1]
        for field in ("raw_prompt", "config_snapshot", "sandbox_id", "team_id", "thread_ts"):
            assert field not in res.text
        assert "private attachment" not in res.text
