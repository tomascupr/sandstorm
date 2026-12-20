"""Exercise CLI file delivery without creating a live sandbox."""

import pytest
from click.testing import CliRunner

from sandstorm.cli import cli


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
