"""CLI trigger previews never need credentials, an agent or a live Slack workspace."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from sandstorm.cli import cli


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sandstorm.config._config_cache", None)
    monkeypatch.delenv("E2B_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("HOOK_SECRET", raising=False)
    triggers = [
        {"type": "cron", "name": "daily", "schedule": "0 9 * * *", "prompt": "Brief the team"},
        {
            "type": "webhook",
            "name": "issue",
            "path": "/hooks/issue",
            "secret": "configured-secret",
            "prompt": (
                "Review {{body.issue.title}} {{headers.x-event-id}}"
                "{{headers.x-sandstorm-trigger-secret}}{{headers.authorization}}"
            ),
        },
        {
            "type": "reaction",
            "name": "plan",
            "emoji": "clipboard",
            "channels": ["C123"],
            "prompt": "{{reaction}} in {{channel.id}} by {{message.user}} {{message.text}}",
        },
        {
            "type": "webhook",
            "name": "raw",
            "path": "/hooks/raw",
            "secret": "${HOOK_SECRET}",
            "prompt": "{{body.task}}",
        },
    ]
    config = {"triggers": triggers, "mcp_servers": {"x": {"url": "${MISSING_URL}"}}}
    Path("sandstorm.json").write_text(json.dumps(config))
    return CliRunner()


@pytest.fixture
def preview(project, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("A preview tried to load credentials or start a run")

    for name in ("load_dotenv", "_cli_request", "_run_cli_agent"):
        monkeypatch.setattr(f"sandstorm.cli.{name}", unexpected)

    def invoke(name, data=None, *, dry_run=True):
        args = ["trigger", "test", name]
        if dry_run:
            args.append("--dry-run")
        if data is not None:
            raw = data if isinstance(data, bytes) else json.dumps(data).encode()
            Path("fixture.json").write_bytes(raw)
            args.extend(["--fixture", "fixture.json"])
        return project.invoke(cli, args)

    return invoke


def test_webhook_preview_is_a_copyable_prompt_with_escaped_values(preview):
    result = preview(
        "issue",
        {
            "body": {"issue": {"title": "Čaj <3 & coffee"}},
            "headers": {
                "X-Event-ID": "evt",
                "X-Sandstorm-Trigger-Secret": "private",
                "Authorization": "Bearer private",
            },
        },
    )
    assert result.exit_code == 0, result.output
    assert "Dry run" in result.stderr
    assert result.stdout == (
        'Review <trigger_value path="body.issue.title">Čaj &lt;3 &amp; coffee</trigger_value> '
        '<trigger_value path="headers.x-event-id">evt</trigger_value>\n'
    )
    assert "private" not in result.output and "configured-secret" not in result.output


def test_reaction_preview_and_defaults(preview):
    result = preview(
        "plan",
        {
            "message": {"text": "Pilot on Friday", "user": "U456"},
            "channel": {"id": "C123"},
            "reaction": "clipboard",
        },
    )
    assert result.exit_code == 0, result.output
    assert '<trigger_value path="message.text">Pilot on Friday</trigger_value>' in result.stdout
    assert '<trigger_value path="message.user">U456</trigger_value>' in result.stdout
    empty = preview("plan")
    assert empty.exit_code == 0
    assert '<trigger_value path="channel.id">C123</trigger_value>' in empty.stdout
    assert '<trigger_value path="reaction">clipboard</trigger_value>' in empty.stdout
    assert "message.text" not in empty.stdout


def test_cron_and_unset_webhook_credentials_work_offline(preview):
    assert preview("daily").stdout == "Brief the team\n"
    assert preview("raw", {"body": {"task": "Plan"}}).exit_code == 0


@pytest.mark.parametrize(
    ("name", "data"),
    [
        ("issue", []),
        ("issue", {"message": {}}),
        ("issue", {"body": "private"}),
        ("issue", {"headers": []}),
        ("issue", {"headers": {"x-event-id": 1}}),
        ("issue", b'{"body": "private"'),
        ("issue", b" " * 1_000_001),
        ("plan", {"body": {}}),
        ("plan", {"reaction": "different"}),
        ("plan", {"message": {"user": 3}}),
        ("plan", {"message": {"unavailable": "private"}}),
        ("plan", {"channel": "C123"}),
        ("plan", {"channel": {"id": []}}),
        ("plan", {"channel": {"id": "C999"}}),
        ("daily", {}),
    ],
)
def test_invalid_fixture_is_rejected_without_printing_contents(preview, name, data):
    result = preview(name, data)
    assert result.exit_code == 2, result.output
    assert "--fixture" in result.stderr
    assert not result.stdout and "private" not in result.stderr


def test_fixture_cannot_start_a_live_run(preview):
    result = preview("issue", {}, dry_run=False)
    assert result.exit_code == 2 and "--fixture requires --dry-run" in result.stderr


def test_missing_trigger_and_empty_prompt_fail_clearly(preview):
    assert "Unknown trigger" in preview("missing").stderr
    assert "empty" in preview("raw").stderr


@pytest.mark.parametrize("args", [["list"], ["test", "issue", "--dry-run"]])
@pytest.mark.parametrize(
    ("config", "message"),
    [
        (None, "No sandstorm.json"),
        ("bad JSON", "Cannot read sandstorm.json"),
        ('{"triggers": [{"name": "issue"}]}', "type must be"),
        (
            '{"triggers":[{"name":"bad","type":"cron","prompt":"x","schedule":"0 0 31 2 *"}]}',
            "invalid cron schedule",
        ),
    ],
)
def test_trigger_commands_explain_configuration_errors(project, args, config, message):
    if config is None:
        Path("sandstorm.json").unlink()
    else:
        Path("sandstorm.json").write_text(config)
    result = project.invoke(cli, ["trigger", *args])
    assert result.exit_code == 1 and message in result.stderr
    assert not result.stdout and "Traceback" not in result.stderr


def test_list_needs_no_credentials_and_keeps_secret_values_private(project, preview):
    result = project.invoke(cli, ["trigger", "list"])
    assert result.exit_code == 0, result.stderr
    assert "UTC" in result.stdout and "secret-required" in result.stdout
    assert ":clipboard: in C123" in result.stdout
    assert "configured-secret" not in result.output and "HOOK_SECRET" not in result.output


def test_list_distinguishes_finished_schedules_from_upcoming_runs(project):
    task = {"name": "old", "type": "cron", "prompt": "draft", "schedule": "0 0 1 1 * 0 2022"}
    Path("sandstorm.json").write_text(json.dumps({"triggers": [task]}))
    result = project.invoke(cli, ["trigger", "list"])
    assert result.exit_code == 0 and "finished" in result.stdout


@pytest.mark.parametrize("subtype", ["success", "error_max_turns"])
def test_live_trigger_preserves_raw_prompt_and_reports_failure(
    project, test_env, monkeypatch, subtype
):
    calls = []

    async def run(request, request_id):
        calls.append((request, request_id))
        yield json.dumps({"type": "result", "subtype": subtype, "result": "draft"})

    monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", run)
    result = project.invoke(cli, ["trigger", "test", "issue"])
    assert result.exit_code == (0 if subtype == "success" else 1), result.output
    assert "Live run" in result.stderr and "charges" in result.stderr
    assert "configured-secret" not in result.output
    [(request, request_id)] = calls
    assert request_id == "trigger-issue" and "{{body.issue.title}}" in request.prompt
    assert (request.team_id, request.user_id) == ("__trigger__", "issue")
    if subtype == "success":
        assert "draft" in result.stdout
    else:
        assert subtype in result.stderr
