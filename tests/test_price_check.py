"""Run the documented file comparison with a deterministic stand-in for the model."""

import base64
import csv
import json
import shlex
import shutil
from decimal import Decimal
from pathlib import Path

from click.testing import CliRunner

from sandstorm.cli import cli
from sandstorm.config import load_sandstorm_config

EXAMPLE = Path(__file__).resolve().parents[1] / "examples" / "price-check"


def test_price_check_command_and_reference_total(tmp_path, monkeypatch, test_env_no_auth):
    project = tmp_path / "price-check"
    shutil.copytree(EXAMPLE, project)
    monkeypatch.chdir(project)
    assert load_sandstorm_config()["allowed_tools"] == ["Read", "Write"]
    expected = (project / "expected.csv").read_bytes()
    (project / "expected.csv").unlink()

    async def compare(request, *args, **kwargs):
        assert set(request.files) == {"previous.csv", "current.csv"}

        def rows(name):
            return {r["sku"]: r for r in csv.DictReader(request.files[name].splitlines())}

        old, new = rows("previous.csv"), rows("current.csv")
        assert old.keys() - new.keys() == {"S01"}
        assert new.keys() - old.keys() == {"S02"}
        changes = {}
        for sku in old.keys() & new.keys():
            delta = Decimal(new[sku]["unit_eur"]) - Decimal(old[sku]["unit_eur"])
            if delta:
                changes[sku] = delta * int(old[sku]["monthly_units"])
        assert sum(changes.values()) == 130
        report = list(csv.DictReader(expected.decode().splitlines()))
        assert [row["sku"] for row in report] == sorted(changes, key=changes.get, reverse=True)
        for row in report:
            assert Decimal(row["monthly_change_eur"]) == changes[row["sku"]]
        yield json.dumps({"type": "result", "subtype": "success", "result": "€130"})
        yield json.dumps(
            {"type": "file", "name": "changes.csv", "data": base64.b64encode(expected).decode()}
        )

    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", compare)
    command = (project / "README.md").read_text().split("\nds ", 1)[1].split("\n```")[0]
    result = CliRunner().invoke(cli, shlex.split(command.replace("\\\n", " ")))
    assert result.exit_code == 0, result.output
    assert (project / "results" / "changes.csv").read_bytes() == expected
