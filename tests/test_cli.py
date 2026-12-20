import json
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

import sandstorm.cli as cli_module
from sandstorm.cli import cli
from sandstorm.toolpacks import resolve_toolpack


def _make_fake_run_agent_in_sandbox(seen=None):
    async def _run(request, request_id):
        if seen is not None:
            seen["request_id"] = request_id
            seen["prompt"] = request.prompt
            seen["request"] = request
        yield json.dumps(
            {
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": f"handled: {request.prompt}"}]},
            }
        )
        yield json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "num_turns": 1,
                "cost_usd": 0.005,
                "total_cost_usd": 0.005,
                "model": request.model or "sonnet",
            }
        )

    return _run


def _disable_dotenv(monkeypatch):
    for module in ("cli", "cli_runs", "cli_project", "cli_webhook"):
        monkeypatch.setattr(f"sandstorm.{module}.load_dotenv", lambda: None)


class TestCli:
    def test_bare_prompt_defaults_to_query(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")
        seen = {}

        import sandstorm.sandbox as sandbox

        monkeypatch.setattr(sandbox, "run_agent_in_sandbox", _make_fake_run_agent_in_sandbox(seen))

        runner = CliRunner()
        result = runner.invoke(cli, ["hello from cli"])

        assert result.exit_code == 0
        assert "handled: hello from cli" in result.output
        assert seen["request_id"] == "cli"

    @pytest.mark.parametrize("command", ["query", "run"])
    @pytest.mark.parametrize("timeout", [None, 42])
    def test_query_defers_to_project_timeout(self, tmp_path, monkeypatch, command, timeout):
        from sandstorm.config import _build_agent_config, load_sandstorm_config

        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")
        (tmp_path / "sandstorm.json").write_text('{"timeout": 123}')
        seen = {}
        monkeypatch.setattr(
            "sandstorm.sandbox.run_agent_in_sandbox", _make_fake_run_agent_in_sandbox(seen)
        )
        args = [command, "test"]
        if timeout:
            args.extend(["--timeout", str(timeout)])
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert seen["request"].timeout == timeout
        config, _ = _build_agent_config(seen["request"], load_sandstorm_config(), {})
        assert config["timeout"] == (timeout or 123)

    @pytest.mark.parametrize("as_json", [True, False])
    @pytest.mark.parametrize(
        "events, expected",
        [
            ([], "without a result"),
            ([{"type": "error", "error": "cancelled by user"}], "cancelled by user"),
            ([{"type": "result", "subtype": "error_max_turns"}], "error_max_turns"),
            (
                [{"type": "result", "is_error": True, "subtype": "success"}],
                "Agent execution failed",
            ),
            (
                [
                    {"type": "result", "subtype": "success"},
                    {"type": "error", "error": "cleanup failed"},
                ],
                "cleanup failed",
            ),
        ],
    )
    def test_failed_query_has_nonzero_status(
        self, tmp_path, monkeypatch, as_json, events, expected
    ):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")

        async def run(*args):
            for event in events:
                yield json.dumps(event)

        monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", run)
        args = ["run", "explain"] + (["--json-output"] if as_json else [])
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 1
        assert expected in result.stderr
        assert "Result: success" not in result.stderr
        assert [json.loads(line) for line in result.stdout.splitlines()] == (
            events if as_json else []
        )

    def test_query_prints_total_cost_over_legacy_cost(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")

        async def run(*args):
            yield '{"type":"result","subtype":"success","cost_usd":2.5,"total_cost_usd":0}'

        monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", run)
        result = CliRunner().invoke(cli, ["query", "test"])
        assert result.exit_code == 0 and "cost: $0.0000" in result.stderr

    @pytest.mark.parametrize("with_assistant", [True, False])
    def test_query_prints_final_answer_once(self, monkeypatch, with_assistant):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")

        async def run(*args):
            if with_assistant:
                yield '{"type":"assistant","message":{"content":[{"type":"text","text":"ok"}]}}'
            yield '{"type":"result","subtype":"success","result":"ok"}'

        monkeypatch.setattr("sandstorm.sandbox.run_agent_in_sandbox", run)
        result = CliRunner().invoke(cli, ["query", "test"])
        assert result.exit_code == 0 and result.stdout.strip() == "ok"

    def test_validation_failure_keeps_private_prompt_out_of_stderr(self, monkeypatch):
        _disable_dotenv(monkeypatch)
        monkeypatch.delenv("E2B_API_KEY", raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        result = CliRunner().invoke(cli, ["query", "private prompt"])
        assert result.exit_code == 1
        assert "e2b_api_key is required" in result.stderr
        assert "private" not in result.stderr and "input_value" not in result.stderr

    def test_query_rejects_binary_uploads(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")

        binary_file = tmp_path / "image.bin"
        binary_file.write_bytes(b"\xff\x00\xfe")

        runner = CliRunner()
        result = runner.invoke(cli, ["query", "inspect file", "-f", str(binary_file)])

        assert result.exit_code == 1
        assert "image.bin is not a text file" in result.output

    def test_query_rejects_files_exceeding_size_cap(self, tmp_path, monkeypatch):
        """Regression: the CLI used to read_text() any size, letting a huge
        file OOM the process before QueryRequest's 10MB/file validator fired.
        Now the per-file cap is enforced upstream with a friendly error."""
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")

        big = tmp_path / "huge.txt"
        # 11 MB of newline-terminated ascii — just above the 10 MB cap
        big.write_text("a\n" * (11 * 1024 * 1024 // 2))

        runner = CliRunner()
        result = runner.invoke(cli, ["query", "summarise", "-f", str(big)])

        assert result.exit_code == 1
        assert "huge.txt" in result.output
        assert "max" in result.output

    def test_query_uses_relative_paths_for_uploaded_files(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")

        nested_dir = tmp_path / "src"
        nested_dir.mkdir()
        text_file = nested_dir / "main.py"
        text_file.write_text("print('hi')")

        seen = {}

        async def _capture_request(request, request_id):
            seen["files"] = request.files
            async for line in _make_fake_run_agent_in_sandbox(seen)(request, request_id):
                yield line

        import sandstorm.sandbox as sandbox

        monkeypatch.setattr(sandbox, "run_agent_in_sandbox", _capture_request)
        monkeypatch.chdir(tmp_path)

        runner = CliRunner()
        result = runner.invoke(cli, ["query", "inspect", "-f", str(text_file)])

        assert result.exit_code == 0
        assert seen["files"] == {"src/main.py": "print('hi')"}

    def test_query_reports_missing_mcp_env_vars(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")
        monkeypatch.delenv("LINEAR_API_KEY", raising=False)
        (tmp_path / "sandstorm.json").write_text(
            json.dumps(
                {
                    "mcp_servers": {
                        "linear": {
                            "command": "npx",
                            "args": ["-y", "linear-mcp"],
                            "env": {"LINEAR_ACCESS_TOKEN": "${LINEAR_API_KEY}"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["query", "inspect ticket"])

        assert result.exit_code == 1
        assert "mcp_servers.linear requires environment variable LINEAR_API_KEY" in result.output

    def test_init_list_shows_catalog(self, monkeypatch):
        _disable_dotenv(monkeypatch)
        runner = CliRunner()
        result = runner.invoke(cli, ["init", "--list"])

        assert result.exit_code == 0
        assert "general-assistant" in result.output
        assert "research-brief" in result.output
        assert "competitive-analysis" in result.output

    def test_init_scaffolds_default_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(cli, ["init", "general-assistant"])

        starter_dir = tmp_path / "general-assistant"
        assert result.exit_code == 0
        assert starter_dir.is_dir()
        assert (starter_dir / "sandstorm.json").exists()
        assert (starter_dir / "README.md").exists()
        assert (starter_dir / ".env.example").exists()
        assert "Initialized general-assistant" in result.output

    def test_init_alias_uses_canonical_directory(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(cli, ["init", "issue-triage"])

        assert result.exit_code == 0
        assert (tmp_path / "support-triage").is_dir()
        assert not (tmp_path / "issue-triage").exists()
        assert "Initialized support-triage" in result.output

    def test_init_interactive_writes_focus_sentence_and_env_file(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("E2B_API_KEY", raising=False)
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["init"],
            input=(
                "document-analyst\n"
                "Help customer success review onboarding calls\n"
                "sk-test-key\n"
                "e2b-test-key\n"
            ),
        )

        starter_dir = tmp_path / "document-analyst"
        config = json.loads((starter_dir / "sandstorm.json").read_text(encoding="utf-8"))

        assert result.exit_code == 0
        assert config["system_prompt_append"] == "Help customer success review onboarding calls"
        assert "sk-test-key" not in result.output and "e2b-test-key" not in result.output
        assert (starter_dir / ".env").read_text(encoding="utf-8").splitlines() == [
            "ANTHROPIC_API_KEY='sk-test-key'",
            "E2B_API_KEY='e2b-test-key'",
        ]
        assert (starter_dir / ".env").stat().st_mode & 0o777 == 0o600

    def test_init_interactive_uses_openrouter_vars(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://openrouter.ai/api")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["init"],
            input=("general-assistant\nUse this for vendor research\nsk-or-test-key\n"),
        )

        starter_dir = tmp_path / "general-assistant"
        env_lines = (starter_dir / ".env").read_text(encoding="utf-8").splitlines()

        assert result.exit_code == 0
        assert "OPENROUTER_API_KEY" in result.output
        assert "sk-or-test-key" not in result.output
        assert "ANTHROPIC_API_KEY" not in result.output
        assert env_lines == [
            "E2B_API_KEY='e2b-test-key'",
            "ANTHROPIC_BASE_URL='https://openrouter.ai/api'",
            "OPENROUTER_API_KEY='sk-or-test-key'",
        ]

    def test_init_interactive_reports_default_openrouter_base_url(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-test-key")
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        monkeypatch.delenv("E2B_API_KEY", raising=False)
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["init"],
            input=("general-assistant\nUse this for vendor research\ne2b-test-key\n"),
        )

        starter_dir = tmp_path / "general-assistant"
        env_lines = (starter_dir / ".env").read_text(encoding="utf-8").splitlines()

        assert result.exit_code == 0
        assert "Using default OpenRouter base URL: https://openrouter.ai/api" in result.output
        assert env_lines == [
            "ANTHROPIC_BASE_URL='https://openrouter.ai/api'",
            "OPENROUTER_API_KEY='sk-or-test-key'",
            "E2B_API_KEY='e2b-test-key'",
        ]

    def test_init_explicit_directory_scaffolds_without_prompting(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        target_dir = Path("my-audit")

        runner = CliRunner()
        result = runner.invoke(cli, ["init", "security-audit", str(target_dir)])

        assert result.exit_code == 0
        skill_path = tmp_path / "my-audit" / ".claude" / "skills" / "owasp-top-10" / "SKILL.md"
        assert skill_path.exists()
        assert (tmp_path / "my-audit" / ".env").exists() is False

    def test_init_fails_on_existing_non_empty_directory_without_force(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        starter_dir = tmp_path / "general-assistant"
        starter_dir.mkdir()
        (starter_dir / "notes.txt").write_text("keep", encoding="utf-8")

        runner = CliRunner()
        result = runner.invoke(cli, ["init", "general-assistant"])

        assert result.exit_code == 1
        assert "already exists and is not empty" in result.output

    def test_init_force_overwrites_managed_files_only(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        starter_dir = tmp_path / "support-triage"
        starter_dir.mkdir()
        (starter_dir / "sandstorm.json").write_text('{"system_prompt":"old"}', encoding="utf-8")
        (starter_dir / "keep.txt").write_text("leave me", encoding="utf-8")

        runner = CliRunner()
        result = runner.invoke(cli, ["init", "support-triage", "--force"])

        config = json.loads((starter_dir / "sandstorm.json").read_text(encoding="utf-8"))

        assert result.exit_code == 0
        assert config["model"] == "sonnet"
        assert (starter_dir / "keep.txt").read_text(encoding="utf-8") == "leave me"

    def test_init_rejects_unknown_starter(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(cli, ["init", "unknown-starter"])

        assert result.exit_code == 2
        assert "Unknown starter" in result.output

    def test_init_prints_file_upload_next_step_for_document_analyst(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(cli, ["init", "document-analyst"])

        assert result.exit_code == 0
        assert "-f /path/to/transcript.txt" in result.output

    def test_init_rejects_scaffold_path_traversal(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setattr(
            "sandstorm.cli.scaffold_files",
            lambda *args, **kwargs: {"../../escape.txt": "nope"},
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["init", "general-assistant"])

        assert result.exit_code == 1
        assert "resolves outside" in result.output
        assert not (tmp_path.parent / "escape.txt").exists()

    def test_init_interactive_skips_env_write_when_required_values_left_blank(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setattr(
            "sandstorm.cli._resolve_init_env_values",
            lambda: ({}, ["ANTHROPIC_API_KEY", "E2B_API_KEY"]),
        )

        runner = CliRunner()
        result = runner.invoke(
            cli,
            ["init"],
            input=("general-assistant\nKeep answers concise\n \n \n"),
        )

        starter_dir = tmp_path / "general-assistant"

        assert result.exit_code == 0
        assert not (starter_dir / ".env").exists()
        assert "left blank" in result.output
        assert "ANTHROPIC_API_KEY, E2B_API_KEY" in result.output

    def test_init_sanitizes_newlines_in_env_values(self, tmp_path, monkeypatch):
        answers = iter(["sk-test\nline2", "e2b-test-key"])
        starter_dir = tmp_path / "general-assistant"
        starter_dir.mkdir()
        monkeypatch.setattr(
            "sandstorm.cli._resolve_init_env_values",
            lambda: ({}, ["ANTHROPIC_API_KEY", "E2B_API_KEY"]),
        )
        monkeypatch.setattr("sandstorm.cli.click.prompt", lambda *args, **kwargs: next(answers))

        env_written, missing = cli_module._maybe_prompt_for_env_file(starter_dir)
        env_lines = (starter_dir / ".env").read_text(encoding="utf-8").splitlines()

        assert env_written is True
        assert missing == []
        assert env_lines == [
            "ANTHROPIC_API_KEY='sk-test line2'",
            "E2B_API_KEY='e2b-test-key'",
        ]

    def test_add_list_shows_toolpacks(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "--list"])

        assert result.exit_code == 0
        assert "linear" in result.output
        assert "LINEAR_API_KEY" in result.output
        assert "notion" in result.output
        assert "firecrawl" in result.output
        assert "exa" in result.output
        assert "github" in result.output
        assert "no project" in result.output

    def test_add_list_marks_installed_toolpack(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        (tmp_path / "sandstorm.json").write_text(
            json.dumps(
                {
                    "mcp_servers": {
                        "linear": {
                            "command": "npx",
                            "args": ["-y", "linear-mcp"],
                            "env": {"LINEAR_ACCESS_TOKEN": "${LINEAR_API_KEY}"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "--list"])

        assert result.exit_code == 0
        assert "installed" in result.output

    def test_add_list_marks_customized_toolpack(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        (tmp_path / "sandstorm.json").write_text(
            json.dumps({"mcp_servers": {"linear": {"command": "custom"}}}),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "--list"])

        assert result.exit_code == 0
        assert "customized (use --force)" in result.output

    def test_add_requires_project_config(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("LINEAR_API_KEY", "lin-api-key")

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear"])

        assert result.exit_code == 1
        assert "sandstorm.json not found" in result.output

    def test_add_installs_linear_and_updates_env_files(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.delenv("LINEAR_API_KEY", raising=False)
        (tmp_path / "sandstorm.json").write_text(
            json.dumps({"model": "sonnet", "allowed_tools": ["Read"]}),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear"], input="lin-api-key\n")

        config = json.loads((tmp_path / "sandstorm.json").read_text(encoding="utf-8"))
        env_lines = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
        env_example_lines = (tmp_path / ".env.example").read_text(encoding="utf-8").splitlines()

        assert result.exit_code == 0
        assert config["mcp_servers"]["linear"] == {
            "command": "npx",
            "args": ["-y", "linear-mcp"],
            "env": {"LINEAR_ACCESS_TOKEN": "${LINEAR_API_KEY}"},
        }
        assert "lin-api-key" not in result.output
        assert config["allowed_tools"] == ["Read", "mcp__linear__*"]
        assert env_lines == ["LINEAR_API_KEY='lin-api-key'"]
        assert env_example_lines == ["LINEAR_API_KEY="]
        assert (tmp_path / ".env").stat().st_mode & 0o777 == 0o600

    def test_add_persists_existing_shell_env_without_prompt(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("LINEAR_API_KEY", "lin-api-key")
        (tmp_path / "sandstorm.json").write_text('{"model":"sonnet"}', encoding="utf-8")
        prompted = False

        def _prompt(*args, **kwargs):
            nonlocal prompted
            prompted = True
            return "unexpected"

        monkeypatch.setattr("sandstorm.cli.click.prompt", _prompt)

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear"])

        assert result.exit_code == 0
        assert prompted is False
        assert "no allowed_tools list" in result.output
        assert "LINEAR_API_KEY='lin-api-key'" in (tmp_path / ".env").read_text(encoding="utf-8")

    def test_add_is_idempotent(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("LINEAR_API_KEY", "lin-api-key")
        (tmp_path / "sandstorm.json").write_text(
            json.dumps(
                {
                    "mcp_servers": {
                        "linear": {
                            "command": "npx",
                            "args": ["-y", "linear-mcp"],
                            "env": {"LINEAR_ACCESS_TOKEN": "${LINEAR_API_KEY}"},
                        }
                    },
                    "allowed_tools": ["Read", "mcp__linear__*"],
                }
            ),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear"])

        assert result.exit_code == 0
        assert "already installed" in result.output
        assert "Updated .env and .env.example." in result.output

    def test_add_does_not_rewrite_matching_env_files(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("LINEAR_API_KEY", "lin-api-key")
        (tmp_path / "sandstorm.json").write_text(
            json.dumps(
                {
                    "mcp_servers": {
                        "linear": {
                            "command": "npx",
                            "args": ["-y", "linear-mcp"],
                            "env": {"LINEAR_ACCESS_TOKEN": "${LINEAR_API_KEY}"},
                        }
                    },
                    "allowed_tools": ["Read", "mcp__linear__*"],
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / ".env").write_text("LINEAR_API_KEY='lin-api-key'\n", encoding="utf-8")
        (tmp_path / ".env.example").write_text("LINEAR_API_KEY=\n", encoding="utf-8")
        env_mtime = (tmp_path / ".env").stat().st_mtime_ns
        example_mtime = (tmp_path / ".env.example").stat().st_mtime_ns

        time.sleep(0.01)

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear"])

        assert result.exit_code == 0
        assert (tmp_path / ".env").stat().st_mtime_ns == env_mtime
        assert (tmp_path / ".env.example").stat().st_mtime_ns == example_mtime
        assert ".env and .env.example already match." in result.output

    def test_add_appends_missing_example_key_even_when_file_exists(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("LINEAR_API_KEY", "lin-api-key")
        (tmp_path / "sandstorm.json").write_text('{"model":"sonnet"}', encoding="utf-8")
        (tmp_path / ".env.example").write_text("OTHER_KEY=\n", encoding="utf-8")

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear"])

        assert result.exit_code == 0
        assert (tmp_path / ".env.example").read_text(encoding="utf-8").splitlines() == [
            "OTHER_KEY=",
            "LINEAR_API_KEY=",
        ]

    def test_add_preserves_project_env_over_shell_env(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("LINEAR_API_KEY", "shell-key")
        (tmp_path / "sandstorm.json").write_text(
            json.dumps(
                {
                    "mcp_servers": {
                        "linear": {
                            "command": "npx",
                            "args": ["-y", "linear-mcp"],
                            "env": {"LINEAR_ACCESS_TOKEN": "${LINEAR_API_KEY}"},
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / ".env").write_text("LINEAR_API_KEY='project-key'\n", encoding="utf-8")
        prompted = False

        def _prompt(*args, **kwargs):
            nonlocal prompted
            prompted = True
            return "unexpected"

        monkeypatch.setattr("sandstorm.cli.click.prompt", _prompt)

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear"])

        assert result.exit_code == 0
        assert prompted is False
        assert (tmp_path / ".env").read_text(encoding="utf-8").splitlines() == [
            "LINEAR_API_KEY='project-key'"
        ]

    def test_add_rejects_conflicting_toolpack_without_force(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("LINEAR_API_KEY", "lin-api-key")
        (tmp_path / "sandstorm.json").write_text(
            json.dumps({"mcp_servers": {"linear": {"command": "custom"}}}),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear"])

        assert result.exit_code == 1
        assert "Use --force to overwrite it" in result.output

    def test_add_force_overwrites_only_toolpack_server(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("LINEAR_API_KEY", "lin-api-key")
        (tmp_path / "sandstorm.json").write_text(
            json.dumps(
                {
                    "mcp_servers": {
                        "linear": {"command": "custom"},
                        "unrelated": {"command": "other"},
                    }
                }
            ),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear", "--force"])

        config = json.loads((tmp_path / "sandstorm.json").read_text(encoding="utf-8"))

        assert result.exit_code == 0
        assert config["mcp_servers"]["linear"]["command"] == "npx"
        assert config["mcp_servers"]["unrelated"] == {"command": "other"}

    @pytest.mark.parametrize("tools", [[], ["Read", "mcp__linear__get_issue"]])
    def test_add_preserves_existing_tool_restrictions_on_reinstall(
        self, tmp_path, monkeypatch, tools
    ):
        monkeypatch.setenv("LINEAR_API_KEY", "local-placeholder")
        path = tmp_path / "sandstorm.json"
        project = {"mcp_servers": {"linear": {"command": "custom"}}, "allowed_tools": tools}
        path.write_text(json.dumps(project))
        for extra in (["--force"], []):
            result = CliRunner().invoke(cli, ["add", "linear", *extra])
            assert result.exit_code == 0, result.output
            assert ("tools are disabled" in result.output) == (not tools)
            assert json.loads(path.read_text())["allowed_tools"] == tools

    def test_add_honors_tool_restrictions_set_before_install(self, tmp_path, monkeypatch):
        monkeypatch.setenv("LINEAR_API_KEY", "local-placeholder")
        path = tmp_path / "sandstorm.json"
        tools = ["Read", "mcp__linear__get_issue"]
        path.write_text(json.dumps({"allowed_tools": tools}))
        result = CliRunner().invoke(cli, ["add", "linear"])
        assert result.exit_code == 0 and json.loads(path.read_text())["allowed_tools"] == tools

    def test_add_rejects_invalid_allowed_tools_shape(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("LINEAR_API_KEY", "lin-api-key")
        (tmp_path / "sandstorm.json").write_text(
            json.dumps({"allowed_tools": "Read"}),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["add", "linear"])

        assert result.exit_code == 1
        assert "allowed_tools" in result.output

    def test_toolpack_canonical_config_is_immutable(self):
        toolpack = resolve_toolpack("linear")

        with pytest.raises(TypeError):
            toolpack.mcp_server_config["command"] = "custom"

    @pytest.mark.parametrize(
        "slug,env_var",
        [
            ("notion", "NOTION_TOKEN"),
            ("firecrawl", "FIRECRAWL_API_KEY"),
            ("exa", "EXA_API_KEY"),
            ("github", "GITHUB_TOKEN"),
        ],
    )
    def test_add_installs_new_toolpack(self, tmp_path, monkeypatch, slug, env_var):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv(env_var, "test-key")
        (tmp_path / "sandstorm.json").write_text(
            json.dumps({"model": "sonnet", "allowed_tools": ["Read"]}),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(cli, ["add", slug])

        config = json.loads((tmp_path / "sandstorm.json").read_text(encoding="utf-8"))
        assert result.exit_code == 0
        assert slug in config["mcp_servers"]
        assert f"mcp__{slug}__*" in config["allowed_tools"]
        env_lines = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
        assert any(env_var in line for line in env_lines)

    def test_add_custom_wires_npm_mcp(self, tmp_path, monkeypatch):
        """`ds add --custom zapier --package mcp-remote --arg URL --env TOKEN`
        produces a valid mcp_servers entry and updates env files."""
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("ZAPIER_MCP_TOKEN", "zap-key")
        (tmp_path / "sandstorm.json").write_text('{"model":"sonnet"}', encoding="utf-8")

        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "add",
                "--custom",
                "zapier",
                "--package",
                "mcp-remote",
                "--arg",
                "https://mcp.zapier.app/mcp",
                "--env",
                "ZAPIER_MCP_TOKEN",
            ],
        )

        assert result.exit_code == 0, result.output
        config = json.loads((tmp_path / "sandstorm.json").read_text(encoding="utf-8"))
        assert config["mcp_servers"]["zapier"] == {
            "command": "npx",
            "args": ["-y", "mcp-remote", "https://mcp.zapier.app/mcp"],
            "env": {"ZAPIER_MCP_TOKEN": "${ZAPIER_MCP_TOKEN}"},
        }
        env_example_lines = (tmp_path / ".env.example").read_text(encoding="utf-8").splitlines()
        assert any("ZAPIER_MCP_TOKEN" in line for line in env_example_lines)

    def test_add_custom_uvx_runtime(self, tmp_path, monkeypatch):
        """--runtime uvx uses uvx instead of npx and skips the `-y` flag."""
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("DATABASE_URI", "postgres://x:y@host/db")
        (tmp_path / "sandstorm.json").write_text('{"model":"sonnet"}', encoding="utf-8")

        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "add",
                "--custom",
                "postgres",
                "--runtime",
                "uvx",
                "--package",
                "postgres-mcp",
                "--env",
                "DATABASE_URI",
            ],
        )

        assert result.exit_code == 0, result.output
        config = json.loads((tmp_path / "sandstorm.json").read_text(encoding="utf-8"))
        assert config["mcp_servers"]["postgres"] == {
            "command": "uvx",
            "args": ["postgres-mcp"],
            "env": {"DATABASE_URI": "${DATABASE_URI}"},
        }

    def test_add_custom_is_idempotent(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("FOO_TOKEN", "x")
        (tmp_path / "sandstorm.json").write_text('{"model":"sonnet"}', encoding="utf-8")
        args = [
            "add",
            "--custom",
            "foo",
            "--package",
            "@foo/mcp",
            "--env",
            "FOO_TOKEN",
        ]
        runner = CliRunner()
        assert runner.invoke(cli, args).exit_code == 0
        second = runner.invoke(cli, args)
        assert second.exit_code == 0, second.output
        assert "already installed" in second.output

    def test_add_custom_rejects_conflict_without_force(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("FOO_TOKEN", "x")
        (tmp_path / "sandstorm.json").write_text(
            json.dumps(
                {
                    "model": "sonnet",
                    "mcp_servers": {"foo": {"command": "npx", "args": ["-y", "other"], "env": {}}},
                }
            ),
            encoding="utf-8",
        )
        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "add",
                "--custom",
                "foo",
                "--package",
                "@foo/mcp",
                "--env",
                "FOO_TOKEN",
            ],
        )
        assert result.exit_code != 0
        assert "--force" in result.output

    def test_add_custom_rejects_invalid_slug(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        (tmp_path / "sandstorm.json").write_text('{"model":"sonnet"}', encoding="utf-8")

        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "add",
                "--custom",
                "BadSlug!",
                "--package",
                "@foo/mcp",
            ],
        )
        assert result.exit_code != 0

    def test_add_custom_rejects_invalid_env_name(self, tmp_path, monkeypatch):
        """--env MY_VAR ok; --env 'MY KEY' or 123BADNAME must error at CLI
        time rather than silently land in sandstorm.json."""
        monkeypatch.chdir(tmp_path)
        _disable_dotenv(monkeypatch)
        (tmp_path / "sandstorm.json").write_text('{"model":"sonnet"}', encoding="utf-8")

        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "add",
                "--custom",
                "thing",
                "--package",
                "@foo/mcp",
                "--env",
                "MY KEY",
            ],
        )
        assert result.exit_code != 0
        assert "MY KEY" in result.output

    def test_webhook_register_rejects_non_http_url(self, monkeypatch):
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(cli, ["webhook", "register", "file:///tmp/webhook"])

        assert result.exit_code == 1
        assert "URL must use http:// or https://" in result.output

    def test_webhook_test_rejects_non_http_url(self, monkeypatch):
        _disable_dotenv(monkeypatch)

        runner = CliRunner()
        result = runner.invoke(cli, ["webhook", "test", "file:///tmp/webhook"])

        assert result.exit_code == 1
        assert "URL must use http:// or https://" in result.output


class TestUpgrade:
    @pytest.fixture
    def installer(self, monkeypatch):
        import io
        from unittest.mock import Mock

        response = {
            "info": {"version": "1.2.3"},
            "releases": {"1.2.3": [{"upload_time_iso_8601": "2026-04-17T00:00:00Z"}]},
        }
        monkeypatch.setattr(
            "urllib.request.urlopen", lambda *a, **k: io.BytesIO(json.dumps(response).encode())
        )
        install = Mock()
        install.return_value.returncode = 0
        monkeypatch.setattr("subprocess.run", install)
        return install

    def test_upgrade_already_at_latest(self, monkeypatch, installer):
        monkeypatch.setattr("importlib.metadata.version", lambda _: "1.2.3")
        result = CliRunner().invoke(cli, ["upgrade"])
        assert result.exit_code == 0
        assert "Already up to date" in result.output
        installer.assert_not_called()

    def test_upgrade_prompts_before_install(self, monkeypatch, installer):
        monkeypatch.setattr("importlib.metadata.version", lambda _: "0.8.1")
        result = CliRunner().invoke(cli, ["upgrade"], input="n\n")
        assert result.exit_code == 0
        assert "1.2.3" in result.output and "2026-04-17" in result.output
        assert "Cancelled" in result.output
        installer.assert_not_called()

    @pytest.mark.parametrize("uv", ["/opt/bin/uv", None])
    @pytest.mark.parametrize("installed", ["1.0.0", "1.2.0"])
    def test_upgrade_uses_current_interpreter_and_reports_actual_version(
        self, monkeypatch, installer, uv, installed
    ):
        import sys

        versions = iter(["1.0.0", installed])
        monkeypatch.setattr("importlib.metadata.version", lambda _: next(versions))
        monkeypatch.setattr("shutil.which", lambda _: uv)
        result = CliRunner().invoke(cli, ["upgrade", "-y"])
        assert result.exit_code == 0, result.output
        expected = (
            [uv, "pip", "install", "--python", sys.executable]
            if uv
            else [sys.executable, "-m", "pip", "install"]
        )
        installer.assert_called_once_with(
            [*expected, "--upgrade", "duvo-sandstorm>=1.0.0"], check=False
        )
        assert "-> 1.2.3" not in result.output
        if installed == "1.0.0":
            assert "No upgrade installed" in result.output
        else:
            assert f"-> {installed}" in result.output and "ds doctor" in result.output

    def test_upgrade_preserves_installer_failure(self, monkeypatch, installer):
        monkeypatch.setattr("importlib.metadata.version", lambda _: "1.0.0")
        installer.return_value.returncode = 3
        result = CliRunner().invoke(cli, ["upgrade", "--yes"])
        assert result.exit_code == 3 and "failed" in result.stderr
        assert "Upgraded" not in result.output


class TestReplay:
    def test_replay_unknown_id_exits_with_error(self, tmp_path, monkeypatch):
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")

        # Point run_store at an empty JSONL so no runs are visible to replay
        from sandstorm.store import RunStore

        monkeypatch.setattr("sandstorm.store.run_store", RunStore(path=tmp_path / "runs.jsonl"))

        runner = CliRunner()
        result = runner.invoke(cli, ["replay", "nonexistent"])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_replay_starts_fresh_and_reports_metrics(self, tmp_path, monkeypatch):
        _disable_dotenv(monkeypatch)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-key")
        monkeypatch.setenv("E2B_API_KEY", "e2b-test-key")

        from sandstorm.store import RunStore

        rs = RunStore(path=tmp_path / "runs.jsonl")
        rs.create(
            id="orig-1",
            prompt="compare two things",
            model="claude-opus-4-7",
            raw_prompt="compare these two competitor pricing pages",
            config_snapshot={
                "model": "claude-opus-4-7",
                "allowed_tools": ["Read", "Bash"],
                "timeout": 300,
            },
        )
        rs.complete(
            id="orig-1",
            cost_usd=0.15,
            num_turns=8,
            duration_secs=42.0,
            model="claude-opus-4-7",
            agent_session_id="sess_original_abc",
        )
        monkeypatch.setattr("sandstorm.store.run_store", rs)

        import sandstorm.sandbox as sandbox

        seen: dict = {}
        monkeypatch.setattr(sandbox, "run_agent_in_sandbox", _make_fake_run_agent_in_sandbox(seen))

        runner = CliRunner()
        result = runner.invoke(
            cli,
            [
                "replay",
                "orig-1",
                "--model",
                "claude-haiku-4-5-20251001",
                "--budget",
                "0.05",
            ],
        )
        assert result.exit_code == 0, result.output

        # A new sandbox cannot read the previous sandbox's SDK transcript.
        req = seen["request"]
        assert req.prompt == "compare these two competitor pricing pages"
        assert req.model == "claude-haiku-4-5-20251001"
        assert req.resume is None and req.fork_session is None
        assert req.allowed_tools == []
        assert req.max_budget_usd == 0.05

        assert "Replay report" in result.stderr
        assert "orig-1" in result.output
        assert "claude-haiku-4-5-20251001" in result.output
