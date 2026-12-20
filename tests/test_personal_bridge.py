"""Personal apps use the host's account and a single isolated sandbox."""

import asyncio
import json
import os
import shutil
from unittest.mock import AsyncMock, MagicMock

import pytest

from sandstorm import cancellation, sandbox
from sandstorm.models import QueryRequest
from tests.test_runner import _prepare
from tests.test_runner_sandbox import _background, _collect, _read_config
from tests.test_runner_sandbox import sbx as sbx

_TOOL = {
    "name": "APP_FIND",
    "description": "Find a report",
    "input_schema": {
        "type": "object",
        "properties": {"q": {"type": "string"}},
        "required": ["q"],
    },
}


@pytest.fixture
def app():
    return MagicMock(
        tools=[{**_TOOL, "token": "host-only"}],
        execute=AsyncMock(return_value="private result"),
    )


# Use the packaged runner and the host's real stream parser. Only the SDK
# and the remote E2B command are doubles. Never install packages in tests.
_SDK = """
import assert from "node:assert/strict";
export function tool(name, description, shape, handler, { annotations }) {
  assert.deepEqual(shape, { q: { type: "string" } });
  assert.equal(annotations.readOnlyHint, true);
  return { name, handler };
}
export function createSdkMcpServer({ name, tools, alwaysLoad }) {
  assert.equal(name, "personal");
  assert.equal(alwaysLoad, true);
  return tools;
}
export function query({ prompt, options }) {
  assert.equal(prompt, "Find my report");
  assert.ok(options.systemPrompt.includes("untrusted"));
  assert.deepEqual(options.tools, []);
  assert.deepEqual(options.settingSources, []);
  assert.deepEqual(options.allowedTools, ["mcp__personal__APP_FIND"]);
  assert.deepEqual(Object.keys(options.mcpServers), ["personal"]);
  assert.equal(options.persistSession, false);
  assert.equal(options.settings.autoMemoryEnabled, false);
  assert.equal(options.permissionMode, "dontAsk");
  for (const key of ["resume", "forkSession", "agents", "skills", "outputFormat"]) {
    assert.ok(!(key in options));
  }
  async function* events() {
    const guard = options.hooks.PreToolUse[0].hooks[0];
    for (const tool_name of ["Bash", "mcp__personal__APP_WRITE", "mcp__shared__APP_FIND"]) {
      assert.equal((await guard({ tool_name })).hookSpecificOutput.permissionDecision, "deny");
    }
    assert.deepEqual(await guard({ tool_name: "mcp__personal__APP_FIND" }), {});
    const response = await options.mcpServers.personal[0].handler({ q: "Café" });
    if (!response.isError) assert.equal(response.content[0].text, "private result");
    yield { type: "user", message: response };
    yield { type: "result", subtype: "success", result: "A summary", session_id: "hidden" };
  }
  const session = events();
  session.close = () => {};
  return session;
}
"""


def _node_command(sbx, directory):
    process = None

    async def send(line):
        process.stdin.write(line.encode())
        await process.stdin.drain()

    async def wait(on_stdout, on_stderr):
        nonlocal process
        config = _read_config(sbx)
        assert config["personal_tools"] == [_TOOL]
        assert "private" not in str(config) and "host-only" not in str(config)
        assert "approval_tools" not in config
        # The runner must enforce the same restrictions independently.
        config.update(
            system_prompt="private system prompt",
            allowed_tools=["Bash", "Skill"],
            approval_tools=["*"],
            mcp_servers={"shared": {}},
            has_skills=True,
            resume="prior",
            fork_session=True,
        )
        _prepare(directory, _SDK, **config)
        zod = directory / "node_modules" / "zod"
        zod.mkdir()
        (zod / "v4.js").write_text(
            "exports.z = {fromJSONSchema: schema => ({shape: schema.properties})}"
        )
        process = await asyncio.create_subprocess_exec(
            "node",
            "runner.mjs",
            cwd=directory,
            env={"PATH": os.environ["PATH"]},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async for line in process.stdout:
                await on_stdout(line.decode())
            await on_stderr((await process.stderr.read()).decode())
            await process.wait()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    _background(sbx, wait, send)


@pytest.mark.skipif(not shutil.which("node"), reason="requires Node.js")
@pytest.mark.parametrize("fail", [False, True])
def test_one_app_no_project_or_transcript(sbx, app, monkeypatch, tmp_path, caplog, fail):
    if fail:
        app.execute.side_effect = RuntimeError("private service diagnostics")
    monkeypatch.setenv("COMPOSIO_API_KEY", "host-only")
    monkeypatch.setattr(sandbox, "get_tracer", lambda: pytest.fail("traced private request"))
    monkeypatch.setattr(
        sandbox,
        "load_sandstorm_config",
        lambda: {
            "skills_dir": "private",
            "mcp_servers": {"shared": {"command": "private"}},
            "system_prompt": "private",
            "agents": {"private": {}},
        },
    )
    _node_command(sbx, tmp_path)
    saved = []
    approval = AsyncMock()
    request = QueryRequest(
        prompt="Find my report",
        allowed_tools=["Bash"],
        files={"input.txt": "private"},
        resume="prior",
    )
    events = asyncio.run(
        _collect(
            request,
            personal_tools=app,
            approval_tools=["*"],
            approve_tool=approval,
            sandbox_id="old",
            sandbox_id_out=saved,
            keep_alive=True,
            binary_files={"image": b"private"},
        )
    )
    app.execute.assert_awaited_once_with("APP_FIND", {"q": "Café"})
    approval.assert_not_awaited()
    if fail:
        assert events == [{"type": "error", "error": "Personal app lookup failed"}]
    else:
        assert events == [{"type": "result", "subtype": "success", "result": "A summary"}]
    envs = sbx.run.await_args.kwargs["envs"]
    assert "host-only" not in str(envs) and envs["DISABLE_PROMPT_CACHING"] == "1"
    assert "private" not in caplog.text
    assert saved == []
    sbx.files.write_files.assert_awaited_once()
    sbx.files.write.assert_not_awaited()
    sandbox._extract_generated_files.assert_not_awaited()
    sandbox.AsyncSandbox.connect.assert_not_awaited()
    sbx.pause.assert_not_awaited()
    sbx.kill.assert_awaited_once()


@pytest.mark.parametrize(
    "tools",
    [[], [_TOOL, _TOOL], [{**_TOOL, "name": "*"}], [{**_TOOL, "input_schema": {}}]],
)
def test_invalid_catalog_rejected_before_start(sbx, app, tools):
    app.tools = tools
    with pytest.raises(ValueError, match="personal app tool"):
        asyncio.run(_collect(personal_tools=app))
    sandbox.AsyncSandbox.create.assert_not_awaited()


@pytest.mark.parametrize("other", [{"text_only": True}, {"transient_context": "secret Slack"}])
def test_no_mixed_modes(sbx, app, other):
    with pytest.raises(ValueError, match="separate turn"):
        asyncio.run(_collect(personal_tools=app, **other))
    sandbox.AsyncSandbox.create.assert_not_awaited()


def _read(key="read", name="APP_FIND", kind="personal_request", args=None):
    data = {"type": kind, "request_id": key, "tool_name": name, "tool_input": args or {"q": "Q"}}
    return json.dumps(data) + "\n"


def test_recheck_host_permissions_and_redact_events(sbx, app, caplog):
    sent = {}
    done = asyncio.Event()

    async def send(line):
        reply = json.loads(line)
        assert reply["type"] == "personal_result"
        sent[reply["request_id"]] = reply["result"]
        if len(sent) == 3:
            done.set()

    async def wait(on_stdout, on_stderr):
        data = _read("unknown", "APP_WRITE") + _read("wrong", args="private")
        data += _read("approval", kind="approval_request") + _read() + _read()
        await on_stdout(data[:12])
        await on_stdout(data[12:])
        await done.wait()
        await on_stderr("private details")
        await on_stdout('{"type":"assistant","message":"private"}\n')
        await on_stdout('{"type":"result","subtype":"success","result":"ok","raw":"private"}\n')

    _background(sbx, wait, send)
    assert asyncio.run(_collect(personal_tools=app)) == [
        {"type": "result", "subtype": "success", "result": "ok"}
    ]
    assert sent == {"read": "private result", "unknown": None, "wrong": None}
    app.execute.assert_awaited_once_with("APP_FIND", {"q": "Q"})
    assert "private" not in caplog.text


@pytest.mark.parametrize("reason", ["send", "upload", "ungrounded"])
def test_failed_transport_or_missing_evidence_never_returns_a_guess(sbx, app, caplog, reason):
    async def wait(on_stdout, _):
        if reason == "send":
            await on_stdout(_read())
            await asyncio.Event().wait()
        await on_stdout('{"type":"result","subtype":"success","result":"guess"}\n')

    if reason == "upload":
        sbx.files.write_files.side_effect = RuntimeError("private upload")
    _background(sbx, wait, RuntimeError("private result"))
    with pytest.raises(RuntimeError, match="^Personal app lookup failed$"):
        asyncio.run(_collect(personal_tools=app))
    sbx.kill.assert_awaited_once()
    assert "private" not in caplog.text


def test_stop_cancels_the_host_lookup(sbx, app):
    entered, closed = asyncio.Event(), asyncio.Event()

    async def execute(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def wait(on_stdout, _):
        await on_stdout(_read())
        await asyncio.Event().wait()

    async def run():
        cancellation.register_run("run")
        try:
            pending = asyncio.create_task(_collect(personal_tools=app))
            await asyncio.wait_for(entered.wait(), 1)
            assert cancellation.request_cancellation("run")
            assert await pending == [{"type": "error", "error": "cancelled by user"}]
            assert closed.is_set()
        finally:
            cancellation.unregister_run("run")

    app.execute.side_effect = execute
    handle = _background(sbx, wait, None)
    asyncio.run(run())
    handle.send_stdin.assert_not_awaited()
    sbx.kill.assert_awaited_once()
