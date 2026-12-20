"""Exercise CLI file delivery without creating a live sandbox."""

import base64
import json
import shlex

import pytest
from click.testing import CliRunner

from sandstorm.cli import cli
from sandstorm.store import RunStore


@pytest.fixture
def workspace(tmp_path, monkeypatch, test_env_no_auth):
    root = tmp_path / "workspace"
    root.mkdir()
    monkeypatch.chdir(root)
    return root


def test_query_refuses_two_external_files_with_the_same_basename(
    workspace, mock_sandbox, monkeypatch
):
    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", mock_sandbox)
    for folder in ("a", "b"):
        directory = workspace.parent / folder
        directory.mkdir()
        (directory / "report.csv").write_text(f"private contents from {folder}")
    result = CliRunner().invoke(
        cli, ["query", "compare", "-f", "../a/report.csv", "-f", "../b/report.csv"]
    )
    assert result.exit_code == 1
    assert "report.csv" in result.stderr and "Rename" in result.stderr
    assert "private contents" not in result.stderr
    mock_sandbox.assert_not_called()


def test_query_keeps_distinct_project_paths_and_original_text_bytes(workspace, monkeypatch):
    for folder in ("a", "b"):
        directory = workspace / folder
        directory.mkdir()
        (directory / "report.csv").write_bytes(f"den,cena\r\npo,{folder}\r\n".encode())
    uploads = []

    async def stream(request, run_id):
        uploads.append(request.files)
        yield '{"type":"result","subtype":"success"}'

    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", stream)
    result = CliRunner().invoke(
        cli, ["run", "compare", "-f", "a/report.csv", "-f", "b/report.csv"]
    )
    assert result.exit_code == 0, result.stderr
    assert uploads == [
        {"a/report.csv": "den,cena\r\npo,a\r\n", "b/report.csv": "den,cena\r\npo,b\r\n"}
    ]


def test_query_counts_combined_utf8_bytes_before_submitting(workspace, mock_sandbox, monkeypatch):
    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", mock_sandbox)
    monkeypatch.setattr("sandstorm.cli_files.MAX_TEXT_BYTES", 3)
    for name in ("a.txt", "b.txt"):
        (workspace / name).write_text("č", encoding="utf-8")
    result = CliRunner().invoke(cli, ["compare", "-f", "a.txt", "-f", "b.txt"])
    assert result.exit_code == 1
    assert "b.txt" in result.stderr and "max 3 bytes" in result.stderr
    mock_sandbox.assert_not_called()


def _file(path, data=b"abc"):
    return {
        "type": "file",
        "relative_path": path,
        "name": path.rpartition("/")[2],
        "size": len(data),
        "data": base64.b64encode(data).decode(),
    }


@pytest.fixture
def generated(workspace, monkeypatch):
    history = RunStore(workspace / "runs.jsonl")
    history.create("prior", "make a report", None)
    history.complete("prior")
    monkeypatch.setattr("sandstorm.store.run_store", history)
    events = [
        {"type": "result", "subtype": "success", "result": "Ready."},
        _file("south/report.pdf", b"\x00\xff\x10"),
        _file("north/report.pdf", b""),
    ]

    async def stream(request, run_id):
        for event in events:
            yield json.dumps(event)

    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", stream)
    return events


@pytest.mark.parametrize("args", [["query", "test"], ["run", "test"], ["replay", "prior"]])
@pytest.mark.parametrize("machine", [False, True])
def test_saves_outputs_after_result_and_keeps_stdout_clean(workspace, generated, args, machine):
    args = [*args, "--output-dir", "saved files"]
    if machine:
        args.append("--json-output")
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.stderr
    directory = workspace / "saved files"
    assert (directory / "south/report.pdf").read_bytes() == b"\x00\xff\x10"
    assert (directory / "north/report.pdf").read_bytes() == b""
    assert (directory / "north/report.pdf").stat().st_mode & 0o077 == 0
    assert "south/report.pdf" in result.stderr and "north/report.pdf" in result.stderr
    if machine:
        assert [json.loads(line) for line in result.stdout.splitlines()] == generated
    else:
        assert result.stdout.strip() == "Ready."


@pytest.mark.parametrize(
    ("starter", "path"),
    [("research-brief", "brief.pdf"), ("api-extractor", "output/openapi.yaml")],
)
def test_starter_first_command_saves_the_promised_file(
    workspace, generated, monkeypatch, starter, path
):
    runner = CliRunner()
    setup = runner.invoke(cli, ["init", starter])
    assert setup.exit_code == 0, setup.output
    directory = workspace / starter
    monkeypatch.chdir(directory)
    command = setup.stdout.splitlines()[-1].strip()
    assert command in (directory / "README.md").read_text()
    generated[1:] = [_file(path)]
    result = runner.invoke(cli, shlex.split(command)[1:])
    assert result.exit_code == 0, result.stderr
    assert (directory / "artifacts" / path).read_bytes() == b"abc"


def test_trigger_only_accepts_output_directory_for_live_runs(workspace, generated):
    trigger = {"name": "report", "type": "cron", "schedule": "0 9 * * *", "prompt": "draft"}
    (workspace / "sandstorm.json").write_text(json.dumps({"triggers": [trigger]}))
    args = ["trigger", "test", "report", "--output-dir", "saved"]
    result = CliRunner().invoke(cli, [*args, "--dry-run"])
    assert result.exit_code == 2 and "--output-dir" in result.stderr
    assert not (workspace / "saved").exists()
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.stderr
    assert (workspace / "saved/south/report.pdf").read_bytes() == b"\x00\xff\x10"


def test_human_mode_explains_how_to_keep_outputs(workspace, generated):
    result = CliRunner().invoke(cli, ["draft a report"])
    assert result.exit_code == 0 and result.stdout.strip() == "Ready."
    assert "2 files" in result.stderr and "--output-dir" in result.stderr
    assert not list(workspace.rglob("*.pdf"))


def test_missing_outputs_get_a_clear_notice(workspace, generated):
    del generated[1:]
    result = CliRunner().invoke(cli, ["draft", "--output-dir", "saved"])
    assert result.exit_code == 0 and result.stdout.strip() == "Ready."
    assert "no files" in result.stderr


def test_unusable_output_path_stops_before_submission(workspace, mock_sandbox, monkeypatch):
    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", mock_sandbox)
    (workspace / "reports").write_text("existing")
    result = CliRunner().invoke(cli, ["draft", "--output-dir", "reports/subdirectory"])
    assert result.exit_code != 0
    assert "reports" in result.stderr
    mock_sandbox.assert_not_called()


def test_file_events_are_discarded_on_late_failure(workspace, generated):
    generated.append({"type": "error", "error": "connection lost"})
    result = CliRunner().invoke(cli, ["query", "test", "--output-dir", "reports"])
    assert result.exit_code == 1 and "connection lost" in result.stderr
    assert not list(workspace.rglob("*.pdf"))


@pytest.mark.parametrize(
    "bad",
    [
        _file("../escaped"),
        _file("nested/../../escaped"),
        _file(".hidden"),
        _file(r"..\escaped"),
        _file("south/report.pdf"),
        {**_file("invalid"), "data": "%%%"},
        {**_file("truncated"), "size": 6},
    ],
)
def test_no_partial_output_for_invalid_or_colliding_files(workspace, generated, bad):
    generated.append(bad)
    result = CliRunner().invoke(cli, ["run", "test", "--output-dir", "reports"])
    assert result.exit_code == 1 and "Error:" in result.stderr
    assert not (workspace / "escaped").exists()
    assert not [path for path in (workspace / "reports").rglob("*") if path.is_file()]


def test_existing_destination_file_is_preserved(workspace, generated):
    existing = workspace / "reports/north/report.pdf"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"previous")
    result = CliRunner().invoke(cli, ["run", "test", "--output-dir", "reports"])
    assert result.exit_code == 1 and "already exists" in result.stderr
    assert result.stdout.strip() == "Ready."
    assert existing.read_bytes() == b"previous"
    assert not (workspace / "reports/south/report.pdf").exists()


def test_output_directory_symlinks_are_never_followed(workspace, generated):
    directory = workspace / "reports"
    directory.mkdir()
    (directory / "south").symlink_to(workspace, target_is_directory=True)
    result = CliRunner().invoke(cli, ["query", "test", "--output-dir", "reports"])
    assert result.exit_code == 1 and "Error:" in result.stderr
    assert not (workspace / "report.pdf").exists()


def test_replay_report_cannot_overwrite_a_generated_file(workspace, generated):
    result = CliRunner().invoke(
        cli,
        ["replay", "prior", "--output-dir", "reports", "-o", "reports/south/report.pdf"],
    )
    assert result.exit_code == 1 and "report" in result.stderr
    assert (workspace / "reports/south/report.pdf").read_bytes() == b"\x00\xff\x10"
