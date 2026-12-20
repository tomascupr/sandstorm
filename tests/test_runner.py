"""Execute the packaged Node runner against a local SDK test double."""

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from sandstorm import sandbox
from sandstorm.config import _build_agent_config
from sandstorm.models import QueryRequest

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")

_SDK = """
import { writeFileSync } from "node:fs";

export function query({ prompt, options }) {
  async function* events() {
    const guard = options.hooks?.PreToolUse[0].hooks[0];
    const decisions = {};
    if (guard) {
      for (const name of ["mcp__github__pull_request_read", "mcp__github__other"]) {
        const response = await guard({ tool_name: name });
        decisions[name] = response.hookSpecificOutput?.permissionDecision;
      }
    }
    yield { type: "inspect", options, decisions };
    if (prompt === "truncated") return;
    if (prompt === "fail") throw new Error("SDK stopped");
    if (prompt === "structured") {
      yield { type: "result", subtype: "success", structured_output: {} };
      return;
    }
    yield { type: "result", subtype: prompt };
    throw new Error("No second turn expected");
  }
  const session = events();
  session.close = () => writeFileSync("closed", "yes");
  return session;
}
"""


def _prepare(tmp_path, source, prompt="success", **config):
    sdk = tmp_path / "node_modules" / "@anthropic-ai" / "claude-agent-sdk"
    sdk.mkdir(parents=True)
    (sdk / "package.json").write_text('{"type":"module","exports":"./index.mjs"}')
    (sdk / "index.mjs").write_text(source)
    (tmp_path / "runner.mjs").write_text(sandbox._RUNNER_SCRIPT)
    config_path = tmp_path / "agent_config.json"
    config_path.write_text(json.dumps({"prompt": prompt, **config}))
    return config_path


def _run(tmp_path, prompt="success", **config):
    config_path = _prepare(tmp_path, _SDK, prompt, **config)
    proc = subprocess.run(
        ["node", "runner.mjs"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert not config_path.exists(), proc.stderr
    assert (tmp_path / "closed").read_text() == "yes"
    probe, event = [json.loads(line) for line in proc.stdout.splitlines()]
    return probe, event, proc.returncode


def test_default_keeps_session_and_stream_controls(tmp_path):
    probe, event, status = _run(
        tmp_path,
        resume="prior",
        fork_session=True,
        include_partial_messages=True,
        max_budget_usd=0,
        has_skills=True,
        skills=["docx"],
    )
    options = probe["options"]
    assert options["includePartialMessages"] is True
    assert options["resume"] == "prior"
    assert options["forkSession"] is True
    assert options["maxBudgetUsd"] == 0
    assert options["permissionMode"] == "bypassPermissions"
    assert options["settingSources"] == ["user"]
    assert options["skills"] == ["docx"]
    assert options["strictMcpConfig"] is True
    assert event == {"type": "result", "subtype": "success"}
    assert status == 0


def test_empty_list_disables_all_tools_even_with_baked_skills(tmp_path, test_env_no_auth):
    request = QueryRequest(prompt="success")
    config, _ = _build_agent_config(request, {"allowed_tools": [], "template_skills": True}, {})
    config["mcp_servers"] = {"unselected": {"command": "unused"}}
    probe, _, _ = _run(tmp_path, **config)
    options = probe["options"]
    assert options["permissionMode"] == "dontAsk"
    assert "allowDangerouslySkipPermissions" not in options
    assert options["tools"] == options["allowedTools"] == []
    assert options["mcpServers"] == {}
    assert "skills" not in options


@pytest.mark.parametrize("with_linear", [False, True])
def test_bundled_review_starter_restricts_builtins_and_individual_mcp_tools(
    tmp_path, test_env_no_auth, monkeypatch, with_linear
):
    monkeypatch.setenv("GITHUB_PERSONAL_ACCESS_TOKEN", "test-github")
    if with_linear:
        monkeypatch.setenv("LINEAR_API_KEY", "test-linear")
    starter = Path(sandbox.__file__).parent / "starters" / "code-review" / "sandstorm.json"
    config, _ = _build_agent_config(
        QueryRequest(prompt="success"), json.loads(starter.read_text()), {}
    )
    config["mcp_servers"]["unselected"] = {"command": "unused"}
    probe, _, _ = _run(tmp_path, **config)
    options = probe["options"]
    assert options["permissionMode"] == "dontAsk"
    assert set(options["tools"]) == {"Read", "Grep", "Glob", "Bash"}
    servers = options["mcpServers"]
    assert set(servers) == ({"github", "linear"} if with_linear else {"github"})
    assert servers["github"] == {
        "type": "http",
        "url": "https://api.githubcopilot.com/mcp/",
        "headers": {
            "Authorization": "Bearer test-github",
            "X-MCP-Tools": (
                "pull_request_read,pull_request_review_write,add_comment_to_pending_review"
            ),
        },
    }
    tools = servers["github"]["headers"]["X-MCP-Tools"].split(",")
    assert {f"mcp__github__{name}" for name in tools} <= set(options["allowedTools"])
    if with_linear:
        assert servers["linear"] == {
            "type": "http",
            "url": "https://mcp.linear.app/mcp/readonly",
            "headers": {"Authorization": "Bearer test-linear"},
        }
    assert probe["decisions"] == {"mcp__github__other": "deny"}


def test_skill_and_server_wildcard_rules_keep_supported_behavior(tmp_path):
    probe, _, _ = _run(
        tmp_path,
        allowed_tools=["Bash(git status)", "Skill", "mcp__github__*"],
        mcp_servers={"github": {"command": "unused"}},
        has_skills=True,
    )
    options = probe["options"]
    assert options["tools"] == ["Bash", "Skill"]
    assert options["allowedTools"] == ["Bash(git status)", "mcp__github__*"]
    assert options["skills"] == "all"
    assert probe["decisions"] == {}


@pytest.mark.parametrize(
    "prompt, error", [("fail", "SDK stopped"), ("truncated", "without a result")]
)
def test_query_failure_is_a_single_terminal_event(tmp_path, prompt, error):
    _, event, status = _run(tmp_path, prompt)
    assert event["type"] == "error"
    assert error in event["error"]
    assert status != 0


def test_unknown_result_is_terminal_without_a_second_sdk_error(tmp_path):
    _, event, status = _run(tmp_path, "error_new_subtype")
    assert event == {"type": "result", "subtype": "error_new_subtype"}
    assert status == 0


@pytest.mark.parametrize(
    "prompt, schema, success",
    [("success", True, False), ("structured", True, True), ("success", False, True)],
)
def test_json_schema_success_requires_a_structured_result(tmp_path, prompt, schema, success):
    output = {"type": "json_schema", "schema": {"type": "object"}} if schema else {}
    _, event, _ = _run(tmp_path, prompt, output_format=output)
    if success:
        assert event["subtype"] == "success"
        if schema:
            assert event["structured_output"] == {}
    else:
        assert event["is_error"]
        assert event["subtype"] == "error_max_structured_output_retries"
        assert event["terminal_reason"] == "structured_output_retry_exhausted"
        assert "result" not in event


def test_bootstrap_checks_the_sdk_resolved_binary_and_repairs_partial_installs(tmp_path):
    # Emulate pnpm's nested dependency layout. The launcher must run the CLI,
    # not just see a valid SDK package.json or find a system-wide executable.
    sdk = "@anthropic-ai/claude-agent-sdk"
    package = tmp_path / "node_modules" / sdk
    launcher = tmp_path / "corepack"
    launcher.write_text(
        """#!/bin/sh
set -eu
printf '%s\\n' "$@" >> calls
for arg do
    case "$arg" in
        @anthropic-ai/claude-agent-sdk@*) sdk=node_modules/${arg%@*}; version=${arg##*@} ;;
        @anthropic-ai/claude-agent-sdk-*@*) target=${arg%@*} ;;
    esac
done
native=$sdk/node_modules/$target
mkdir -p "$native"
touch "$sdk/index.js"
printf '{"version":"%s","claudeCodeVersion":"2.1.test"}' "$version" > "$sdk/package.json"
printf '{"version":"%s"}' "$version" > "$native/package.json"
printf '%s\\n' '#!/bin/sh' 'test "$1" = --version || exit 1' 'echo "2.1.test (Claude Code)"' \\
    > "$native/claude"
chmod 700 "$native/claude"
"""
    )
    launcher.chmod(0o700)
    env = {"PATH": f"{tmp_path}:{os.environ['PATH']}"}

    def bootstrap(check=True):
        return subprocess.run(
            ["/bin/sh", "-c", sandbox.INSTALL_SDK.replace(sandbox.RUNNER_DIR, ".")],
            cwd=tmp_path,
            env=env,
            check=check,
            capture_output=True,
            timeout=10,
        )

    bootstrap()
    bootstrap()  # A fully working installation does not invoke pnpm again.
    (package / "package.json").write_text('{"version":"0.2.112"}')
    bootstrap()
    [binary] = package.rglob("claude")
    binary.unlink()
    bootstrap()
    binary.write_text('#!/bin/sh\necho "wrong binary"\n')
    bootstrap()
    bootstrap()
    calls = (tmp_path / "calls").read_text().splitlines()
    assert calls.count(f"{sdk}@{sandbox.SDK_VERSION}") == 4
    assert calls.count(f"@anthropic-ai/{binary.parent.name}@{sandbox.SDK_VERSION}") == 4
    assert calls.count("--ignore-scripts") == 4

    # A successful package-manager exit is insufficient if the CLI is absent.
    binary.unlink()
    launcher.write_text("#!/bin/sh\nexit 0\n")
    failure = bootstrap(check=False)
    assert failure.returncode != 0
    assert b"native executable check failed" in failure.stderr


_HOOK_SDK = """
export function query({ prompt, options }) {
  async function* events() {
    const { hooks, timeout, onFailure } = options.hooks.PreToolUse[0];
    const names = prompt === "parallel"
      ? ["Write", "mcp__test__save", "mcp__test__other", "Read"]
      : ["Write"];
    const controller = new AbortController();
    const checks = names.map(name => hooks[0](
      { tool_name: name, tool_input: { detail: name } }, "id", { signal: controller.signal }
    ));
    if (prompt === "abort") controller.abort();
    yield { type: "result", timeout, onFailure, decisions: await Promise.all(checks) };
  }
  const session = events();
  session.close = () => {};
  return session;
}
"""


async def _exercise_hook(tmp_path, scenario):
    process = await asyncio.create_subprocess_exec(
        "node",
        "runner.mjs",
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    def reply(request_id, value):
        data = {"type": "approval_decision", "request_id": request_id, "approved": value}
        process.stdin.write((json.dumps(data) + "\n").encode())

    try:
        async with asyncio.timeout(5):
            first = json.loads(await process.stdout.readline())
            assert first["type"] == "approval_request"
            assert first["tool_name"] == "Write" and first["tool_input"] == {"detail": "Write"}
            if scenario == "parallel":
                second = json.loads(await process.stdout.readline())
                assert second["tool_name"] == "mcp__test__save"
                assert first["request_id"] != second["request_id"]
                reply("unknown-id", True)
                reply(second["request_id"], True)
                reply(second["request_id"], False)  # one-shot
                reply(first["request_id"], "yes")  # not a literal boolean
            elif scenario == "eof":
                process.stdin.close()
            elif scenario == "malformed":
                process.stdin.write(b"bad record\n")
            result = json.loads(await process.stdout.readline())
            assert await process.wait() == 0, await process.stderr.read()
            return result
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


def test_parallel_approvals_do_not_override_the_allowlist_or_sdk_permissions(tmp_path):
    _prepare(
        tmp_path,
        _HOOK_SDK,
        prompt="parallel",
        approval_tools=["Write", "mcp__test__*"],
        allowed_tools=["Write", "Read", "mcp__test__save"],
    )
    result = asyncio.run(_exercise_hook(tmp_path, "parallel"))
    assert result["timeout"] > 90 and result["onFailure"] == "block"
    write, save, other, read = result["decisions"]
    assert write["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert other["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert save == read == {}  # The host approval never grants an SDK permission.


@pytest.mark.parametrize("scenario", ["eof", "malformed", "timeout", "abort"])
def test_approval_fails_closed_even_in_autonomous_mode(tmp_path, scenario):
    _prepare(
        tmp_path,
        _HOOK_SDK,
        prompt=scenario,
        approval_tools=["*"],
        timeout=0.02 if scenario == "timeout" else 10,
    )
    result = asyncio.run(_exercise_hook(tmp_path, scenario))
    assert result["decisions"][0]["hookSpecificOutput"]["permissionDecision"] == "deny"


_SYNTHESIS_SDK = """
import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";

export function query({ prompt, options }) {
  writeFileSync("queried", "yes");
  assert.ok(prompt.includes("untrusted Slack"));
  assert.ok(prompt.includes("private evidence"));
  assert.ok(prompt.includes("[1] [2]"));
  assert.ok(prompt.endsWith("What was decided?"));
  assert.equal(options.persistSession, false);
  assert.equal(options.settings.autoMemoryEnabled, false);
  assert.deepEqual(options.tools, []);
  assert.deepEqual(options.settingSources, []);
  assert.equal(options.permissionMode, "dontAsk");
  for (const key of ["resume", "forkSession", "agents", "mcpServers", "skills", "outputFormat"]) {
    assert.ok(!(key in options));
  }
  async function* events() {
    yield { type: "user", message: prompt };
    if (prompt.includes("raise")) throw new Error(prompt);
    yield { type: "result", subtype: "success", result: "A summary [1]", session_id: "hidden" };
  }
  const session = events();
  session.close = () => {};
  return session;
}
"""


@pytest.mark.parametrize(
    "context",
    ["private evidence", "private evidence raise", " ", None, "malformed"],
)
def test_transient_context_is_one_turn_only_and_fails_closed(tmp_path, context):
    _prepare(
        tmp_path,
        _SYNTHESIS_SDK,
        prompt="What was decided?",
        ephemeral=True,
        resume="previous",
        fork_session=True,
        has_skills=True,
        allowed_tools=["Bash", "Skill"],
        approval_tools=["*"],
        agents={"example": {}},
        mcp_servers={"example": {}},
        output_format={"type": "json_schema"},
    )
    data = json.dumps({"type": "transient_context", "context": context}) + "\n"
    if context in (None, "malformed"):
        data = "broken\n" if context else ""
    proc = subprocess.run(
        ["node", "runner.mjs"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        text=True,
        input=data,
        capture_output=True,
        timeout=5,
    )
    assert not proc.stderr
    assert (tmp_path / "queried").exists() == bool(context and "private evidence" in context)
    if context == "private evidence":
        assert proc.returncode == 0
        assert json.loads(proc.stdout) == {
            "type": "result",
            "subtype": "success",
            "result": "A summary [1]",
        }
    else:
        assert proc.returncode != 0
        assert json.loads(proc.stdout) == {"type": "error", "error": "Slack synthesis failed"}


_TEXT_SDK = """
import assert from "node:assert/strict";

export function query({ prompt, options }) {
  assert.equal(prompt, "Just a question");
  assert.equal(options.persistSession, false);
  assert.equal(options.settings.autoMemoryEnabled, false);
  assert.equal(options.includePartialMessages, true);
  assert.equal(options.maxTurns, 1);
  assert.deepEqual(options.tools, []);
  assert.deepEqual(options.settingSources, []);
  for (const key of ["systemPrompt", "mcpServers", "agents", "resume", "skills", "outputFormat"]) {
    assert.ok(!(key in options));
  }
  async function* events() {
    yield { type: "user", message: prompt };
    const event = { type: "content_block_delta", index: 0 };
    yield { type: "stream_event", event: { ...event, delta: { type: "thinking_delta" } } };
    event.delta = { type: "text_delta", text: "Hello" };
    yield { type: "stream_event", event, parent_tool_use_id: "hidden" };
    yield { type: "stream_event", event, session_id: "hidden" };
    yield { type: "result", subtype: "success", result: "Hello", session_id: "hidden" };
  }
  const session = events();
  session.close = () => {};
  return session;
}
"""


def test_text_only_runner_streams_only_the_answer_without_slack_or_project_prompts(tmp_path):
    _prepare(
        tmp_path,
        _TEXT_SDK,
        prompt="Just a question",
        text_only=True,
        system_prompt="Workspace instructions",
        resume="previous",
        has_skills=True,
        allowed_tools=["Bash", "Skill"],
        approval_tools=["*"],
        agents={"example": {}},
        mcp_servers={"example": {}},
        output_format={"type": "json_schema"},
    )
    proc = subprocess.run(
        ["node", "runner.mjs"],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"]},
        text=True,
        capture_output=True,
        check=True,
        timeout=5,
    )
    delta, result = [json.loads(line) for line in proc.stdout.splitlines()]
    assert delta["event"]["delta"] == {"type": "text_delta", "text": "Hello"}
    assert result == {"type": "result", "subtype": "success", "result": "Hello"}
    assert "hidden" not in proc.stdout
