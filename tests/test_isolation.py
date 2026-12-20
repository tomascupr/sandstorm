"""Verify that test collection and execution leave a developer's project untouched."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from sandstorm.memory import MemoryStore
from sandstorm.store import RunStore


def test_pytest_preserves_project_data_and_isolates_each_task(tmp_path):
    # Startup reads happen before fixtures, so exercise pytest in a new interpreter.
    shutil.copyfile(Path(__file__).with_name("conftest.py"), tmp_path / "conftest.py")
    env = tmp_path / ".env"
    env.write_text("SANDSTORM_TEST_SENTINEL=local\n")
    history = tmp_path / ".sandstorm/runs.jsonl"
    store = RunStore(history)
    store.create("saved", "Existing run", None)
    store.complete("saved")
    preferences = tmp_path / ".sandstorm/memories.jsonl"
    old = MemoryStore(preferences).remember(None, None, "Existing preference")
    with preferences.open("a") as out:
        # A normal application import would migrate and remove both rows.
        out.write(json.dumps({**old.to_dict(), "deleted": True}) + "\n")
    before = {path: path.read_bytes() for path in (env, history, preferences)}

    (tmp_path / "test_probe.py").write_text(
        """import os
import pytest
from sandstorm import main

assert "SANDSTORM_TEST_SENTINEL" not in os.environ
assert "E2B_API_KEY" not in os.environ
assert not main.run_store.list()

@pytest.mark.parametrize("prompt", ["first", "second"])
def test_query(client_no_auth, prompt, tmp_path):
    assert not main.run_store.list()
    assert not main.memory_store.list(None, None)
    response = client_no_auth.post("/query", json={"prompt": prompt, "remember": "new"})
    assert response.status_code == 200
    assert (tmp_path / ".sandstorm/runs.jsonl").exists()
    assert (tmp_path / ".sandstorm/memories.jsonl").exists()
"""
    )
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "test_probe.py"],
        cwd=tmp_path,
        env={**os.environ, "E2B_API_KEY": "synthetic", "PYTEST_ADDOPTS": ""},
        check=True,
        timeout=30,
    )
    for path, data in before.items():
        assert path.read_bytes() == data
