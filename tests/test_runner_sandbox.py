"""Offline integration checks for the E2B lifecycle and JSON Lines bridge."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from e2b import (
    CommandExitException,
    FileNotFoundException,
    SandboxException,
    SandboxNotFoundException,
    TemplateNotFoundException,
)

from sandstorm import cancellation, sandbox
from sandstorm.models import QueryRequest

_RESULT = '{"type":"result","subtype":"success"}'


@pytest.fixture
def sbx(monkeypatch, test_env_no_auth):
    """Use the real generator and config builder, replacing only remote operations."""
    monkeypatch.delenv("CLAUDE_CODE_USE_VERTEX", raising=False)
    monkeypatch.setattr(sandbox, "load_sandstorm_config", lambda: {})
    monkeypatch.setattr(sandbox, "_extract_generated_files", AsyncMock(return_value=[]))
    instance = AsyncMock(sandbox_id="sbx-current")

    async def commands(cmd, **kwargs):
        if cmd == sandbox._RUNNER_COMMAND:
            return await instance.run(**kwargs)

    async def success(**kwargs):
        await kwargs["on_stdout"](_RESULT + "\n")

    instance.commands.run.side_effect = commands
    instance.run.side_effect = success
    remote = MagicMock(
        create=AsyncMock(return_value=instance), connect=AsyncMock(return_value=instance)
    )
    monkeypatch.setattr(sandbox, "AsyncSandbox", remote)
    return instance


async def _collect(request=None, **kwargs):
    async with asyncio.timeout(3):
        return [
            json.loads(line)
            async for line in sandbox.run_agent_in_sandbox(
                request or QueryRequest(prompt="hello"), "run", **kwargs
            )
        ]


def _read_config(sbx):
    files = sbx.files.write_files.await_args.args[0]
    uploaded = {entry["path"]: entry["data"] for entry in files}
    assert uploaded[f"{sandbox.RUNNER_DIR}/runner.mjs"] == sandbox._RUNNER_SCRIPT
    return json.loads(uploaded[f"{sandbox.RUNNER_DIR}/agent_config.json"])


def test_partial_coalesced_and_unterminated_records_keep_order(sbx, monkeypatch):
    # A queue of one forces E2B's callbacks to wait for a slow consumer.
    monkeypatch.setattr(sandbox, "_QUEUE_MAXSIZE", 1)
    sandbox._extract_generated_files.return_value = ['{"type":"file","name":"result.pdf"}']

    async def chunks(on_stdout, on_stderr, **kwargs):
        assert kwargs["retain_output"] is False
        await on_stdout('{"type":"system","subtype":"init"}\r\n\n{"type":"str')
        await on_stderr("notice\n")
        await on_stdout('eam_event","text":"světe\u2028"}\n{"type":"assistant"}\n' + _RESULT)

    sbx.run.side_effect = chunks
    events = asyncio.run(_collect(QueryRequest(prompt="hi", include_partial_messages=True)))
    assert events == [
        {"type": "system", "subtype": "init"},
        {"type": "stderr", "data": "notice"},
        {"type": "stream_event", "text": "světe\u2028"},
        {"type": "assistant"},
        {"type": "result", "subtype": "success"},
        {"type": "file", "name": "result.pdf"},
    ]
    assert _read_config(sbx)["include_partial_messages"] is True
    sbx.kill.assert_awaited_once()
    sbx.pause.assert_not_awaited()


def test_reconnect_refreshes_runner_config_key_and_attachments(sbx, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    ids = []
    request = QueryRequest(
        prompt="continue",
        resume="prior",
        timeout=3600,
        files={"input.txt": "sample"},
        anthropic_api_key="current-key",
    )
    asyncio.run(
        _collect(
            request,
            keep_alive=True,
            sandbox_id="sbx-current",
            sandbox_id_out=ids,
            binary_files={"image.png": b"data"},
        )
    )
    sandbox.AsyncSandbox.connect.assert_awaited_once_with(
        "sbx-current", api_key=request.e2b_api_key, timeout=3600
    )
    sandbox.AsyncSandbox.create.assert_not_awaited()
    assert ids == ["sbx-current"]
    assert _read_config(sbx)["resume"] == "prior"
    assert sbx.run.await_args.kwargs["envs"]["ANTHROPIC_API_KEY"] == "current-key"
    assert sbx.run.await_args.kwargs["timeout"] == 3600
    assert sbx.commands.run.await_args_list[0].args[0] == sandbox.INSTALL_SDK
    assert sandbox._extract_generated_files.await_args.args[1] == {"image.png", "input.txt"}
    sbx.pause.assert_awaited_once_with(mode="filesystem")
    sbx.kill.assert_not_awaited()


def test_template_and_vertex_credentials_are_refreshed_per_turn(sbx, monkeypatch, tmp_path):
    key = tmp_path / "vertex.json"
    key.write_text("test credential")
    monkeypatch.setenv("SANDSTORM_TEMPLATE", "my-template")
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))
    asyncio.run(_collect(keep_alive=True))
    assert sandbox.AsyncSandbox.create.await_args.kwargs["template"] == "my-template"
    assert "envs" not in sandbox.AsyncSandbox.create.await_args.kwargs
    path = sbx.run.await_args.kwargs["envs"]["GOOGLE_APPLICATION_CREDENTIALS"]
    sbx.files.write.assert_awaited_once_with(path, "test credential")
    sbx.files.remove.assert_awaited_once_with(path)
    sbx.pause.assert_awaited_once()


def test_expired_sandbox_restarts_once_without_stale_sdk_session(sbx):
    sandbox.AsyncSandbox.connect.side_effect = SandboxNotFoundException("expired")
    ids = []
    request = QueryRequest(prompt="continue", resume="prior", fork_session=True)
    events = asyncio.run(_collect(request, keep_alive=True, sandbox_id="gone", sandbox_id_out=ids))
    assert events[0]["code"] == "sandbox_expired"
    assert events[1]["type"] == "result"
    assert _read_config(sbx)["resume"] is None
    assert _read_config(sbx)["fork_session"] is None
    assert request.resume == "prior" and request.fork_session
    assert ids == ["sbx-current"]
    sandbox.AsyncSandbox.create.assert_awaited_once()
    sbx.run.assert_awaited_once()


def test_connect_error_is_not_a_reason_to_replay(sbx):
    sandbox.AsyncSandbox.connect.side_effect = RuntimeError("transport")
    with pytest.raises(RuntimeError, match="transport"):
        asyncio.run(_collect(sandbox_id="existing"))
    sandbox.AsyncSandbox.create.assert_not_awaited()
    sbx.run.assert_not_awaited()


@pytest.mark.parametrize(
    "missing", [SandboxException("no template", status_code=404), TemplateNotFoundException()]
)
def test_template_fallback_setup_failure_kills_sandbox(sbx, missing):
    sandbox.AsyncSandbox.create.side_effect = [missing, sbx]
    sbx.commands.run.side_effect = [None, RuntimeError("install failed")]
    ids = []
    with pytest.raises(RuntimeError, match="install failed"):
        asyncio.run(_collect(keep_alive=True, sandbox_id_out=ids))
    assert sandbox.AsyncSandbox.create.await_args.kwargs["template"] == sandbox.FALLBACK_TEMPLATE
    assert sbx.commands.run.await_args_list[0].args[0] == sandbox.PREPARE_RUNNER_DIR
    assert sbx.commands.run.await_args.args[0] == sandbox.INSTALL_SDK
    assert ids == []
    sbx.kill.assert_awaited_once()
    sbx.pause.assert_not_awaited()


def test_creation_errors_other_than_a_missing_template_never_switch_template(sbx):
    sandbox.AsyncSandbox.create.side_effect = SandboxException("rate limited", status_code=429)
    with pytest.raises(SandboxException):
        asyncio.run(_collect())
    sandbox.AsyncSandbox.create.assert_awaited_once()


def test_reconnect_upload_failure_does_not_repeat_the_run(sbx):
    sbx.files.write_files.side_effect = FileNotFoundException("upload failed")
    with pytest.raises(FileNotFoundException):
        asyncio.run(_collect(keep_alive=True, sandbox_id="existing"))
    sandbox.AsyncSandbox.create.assert_not_awaited()
    sbx.kill.assert_awaited_once()
    sbx.run.assert_not_awaited()


def test_failed_pause_does_not_advertise_reusable_sandbox(sbx):
    sbx.pause.side_effect = RuntimeError("pause failed")
    ids = []
    events = asyncio.run(_collect(keep_alive=True, sandbox_id_out=ids))
    assert events == [json.loads(_RESULT)]
    assert ids == []
    sbx.kill.assert_awaited_once()


@pytest.mark.parametrize("disconnect", [True, False])
def test_cancellation_during_pause_destroys_the_sandbox(sbx, disconnect):
    async def cancel(*, mode):
        assert mode == "filesystem"
        if disconnect:
            raise asyncio.CancelledError
        assert cancellation.request_cancellation("run")

    sbx.pause.side_effect = cancel
    cancellation.register_run("run")
    ids = []
    try:
        run = _collect(keep_alive=True, sandbox_id_out=ids)
        if disconnect:
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(run)
        else:
            assert asyncio.run(run)[-1]["error"] == "cancelled by user"
    finally:
        cancellation.unregister_run("run")
    assert ids == []
    sbx.kill.assert_awaited_once()


@pytest.mark.parametrize("error", [RuntimeError("crashed"), None])
def test_command_without_result_is_never_successful(sbx, error):
    sbx.run.side_effect = error
    with pytest.raises(RuntimeError, match="crashed|without a result"):
        asyncio.run(_collect(keep_alive=True))
    sbx.kill.assert_awaited_once()
    sbx.pause.assert_not_awaited()


def test_structured_failure_is_reported_once_and_skips_file_publication(sbx):
    async def failure(on_stdout, **kwargs):
        await on_stdout('{"type":"error","error":"model unavailable"}\n')
        raise CommandExitException(stdout=None, stderr=None, exit_code=1, error=None)

    sbx.run.side_effect = failure
    events = asyncio.run(_collect(keep_alive=True))
    assert events == [{"type": "error", "error": "model unavailable"}]
    sandbox._extract_generated_files.assert_not_awaited()
    sbx.kill.assert_awaited_once()


def test_early_cancellation_survives_reregistration(sbx):
    first = cancellation.register_run("run")
    try:
        assert cancellation.request_cancellation("run")
        assert cancellation.register_run("run") is first
        events = asyncio.run(_collect(keep_alive=True))
        assert events == [{"type": "error", "error": "cancelled by user"}]
        sandbox.AsyncSandbox.create.assert_not_awaited()
    finally:
        cancellation.unregister_run("run")
    assert cancellation.cancellation_event("run") is None


@pytest.mark.parametrize("stage", ["installation", "agent"])
def test_cancellation_wakes_a_silent_run_and_releases_it(sbx, stage):
    async def exercise():
        entered = asyncio.Event()
        stopped = asyncio.Event()

        async def silent(*args, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        if stage == "agent":
            sbx.run.side_effect = silent
        else:
            sbx.commands.run.side_effect = silent
        cancellation.register_run("run")
        try:
            ids = []
            task = asyncio.create_task(_collect(keep_alive=True, sandbox_id_out=ids))
            await asyncio.wait_for(entered.wait(), 1)
            assert cancellation.request_cancellation("run")
            events = await asyncio.wait_for(task, 1)
            assert events == [{"type": "error", "error": "cancelled by user"}]
            assert stopped.is_set()
            assert ids == []
        finally:
            cancellation.unregister_run("run")

    asyncio.run(exercise())
    sbx.kill.assert_awaited_once()
    sbx.pause.assert_not_awaited()
    sandbox._extract_generated_files.assert_not_awaited()


def test_disconnecting_consumer_cannot_deadlock_on_a_full_queue(sbx, monkeypatch):
    monkeypatch.setattr(sandbox, "_QUEUE_MAXSIZE", 1)

    async def burst(on_stdout, **kwargs):
        await on_stdout('{"type":"assistant"}\n' * 100)

    async def exercise():
        stream = sandbox.run_agent_in_sandbox(QueryRequest(prompt="hi"), keep_alive=True)
        await anext(stream)
        await asyncio.sleep(0)
        await asyncio.wait_for(stream.aclose(), 1)

    sbx.run.side_effect = burst
    asyncio.run(exercise())
    sbx.kill.assert_awaited_once()
    sbx.pause.assert_not_awaited()


def _control(tool="Write", key="one"):
    return (
        json.dumps(
            {
                "type": "approval_request",
                "request_id": key,
                "tool_name": tool,
                "tool_input": {"arg": "private argument"},
            }
        )
        + "\n"
    )


def _background(sbx, wait, send):
    handle = AsyncMock()
    handle.send_stdin.side_effect = send

    async def launch(*, background, stdin, on_stdout, on_stderr, **kwargs):
        assert background is stdin is True
        assert kwargs["retain_output"] is False

        async def run():
            await wait(on_stdout, on_stderr)

        handle.wait.side_effect = run
        return handle

    sbx.run.side_effect = launch
    return handle


def test_unconfigured_approval_protocol_keeps_foreground_mode_and_drops_controls(sbx):
    async def rogue(on_stdout, **kwargs):
        assert "stdin" not in kwargs and "background" not in kwargs
        await on_stdout(_control() + _RESULT)

    sbx.run.side_effect = rogue
    callback = AsyncMock()
    assert asyncio.run(_collect(approve_tool=callback, approval_tools=[])) == [json.loads(_RESULT)]
    callback.assert_not_awaited()


def test_background_control_is_private_and_correlates_concurrent_replies(sbx, caplog):
    sent = []
    second_sent, done = asyncio.Event(), asyncio.Event()

    async def answer(tool, args):
        assert args == {"arg": "private argument"}
        if tool == "Write":
            await second_sent.wait()
            return True
        return False

    async def send(line):
        reply = json.loads(line)
        assert reply["type"] == "approval_decision"
        sent.append((reply["request_id"], reply["approved"]))
        if reply["request_id"] == "two":
            second_sent.set()
        if len(sent) == 2:
            done.set()

    async def wait(on_stdout, _):
        data = _control() + _control() + _control("mcp__test__save", "two")
        await on_stdout(data[:12])
        await on_stdout(data[12:])
        await done.wait()
        await on_stdout(_RESULT)

    handle = _background(sbx, wait, send)
    callback = AsyncMock(side_effect=answer)
    tools = ["Write", "mcp__test__*"]
    events = asyncio.run(_collect(approve_tool=callback, approval_tools=tools))
    assert _read_config(sbx)["approval_tools"] == tools
    assert events == [json.loads(_RESULT)]
    assert sent == [("two", False), ("one", True)]
    assert callback.await_count == 2
    handle.wait.assert_awaited_once()
    assert "private argument" not in caplog.text


@pytest.mark.parametrize("reason", ["absent", "unmatched", "error", "timeout", "truthy"])
def test_no_explicit_approval_means_deny(sbx, caplog, monkeypatch, reason):
    replied = asyncio.Event()

    async def decide(*_):
        if reason == "timeout":
            await asyncio.Event().wait()
        if reason == "error":
            raise RuntimeError("private argument")
        return "yes"

    async def send(line):
        assert json.loads(line)["approved"] is False
        replied.set()

    async def wait(on_stdout, _):
        await on_stdout(_control())
        await replied.wait()
        await on_stdout(_RESULT)

    monkeypatch.setattr(sandbox, "_APPROVAL_TIMEOUT", 0.01)
    _background(sbx, wait, send)
    callback = AsyncMock(side_effect=decide)
    events = asyncio.run(
        _collect(
            approval_tools=["Read" if reason == "unmatched" else "*"],
            approve_tool=None if reason == "absent" else callback,
        )
    )
    assert events == [json.loads(_RESULT)]
    assert callback.await_count == (0 if reason in ("absent", "unmatched") else 1)
    assert "private argument" not in caplog.text


def test_cancellation_releases_the_waiting_command_and_approval_callback(sbx):
    entered, closed = asyncio.Event(), asyncio.Event()

    async def decide(*_):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def wait(on_stdout, _):
        await on_stdout(_control())
        await asyncio.Event().wait()

    async def exercise():
        cancellation.register_run("run")
        try:
            task = asyncio.create_task(_collect(approval_tools=["*"], approve_tool=decide))
            await asyncio.wait_for(entered.wait(), 1)
            assert cancellation.request_cancellation("run")
            return await asyncio.wait_for(task, 1)
        finally:
            cancellation.unregister_run("run")

    handle = _background(sbx, wait, None)
    assert asyncio.run(exercise()) == [{"type": "error", "error": "cancelled by user"}]
    assert closed.is_set()
    handle.send_stdin.assert_not_awaited()
    sbx.kill.assert_awaited_once()


def test_stdin_failure_stops_a_pending_agent_without_replaying(sbx, caplog):
    async def wait(on_stdout, _):
        await on_stdout(_control())
        await asyncio.Event().wait()

    _background(sbx, wait, RuntimeError("private argument"))
    with pytest.raises(RuntimeError, match="Could not deliver a tool approval"):
        asyncio.run(_collect(approval_tools=["*"], keep_alive=True))
    assert "private argument" not in caplog.text
    sbx.run.assert_awaited_once()
    sbx.kill.assert_awaited_once()


def test_transient_context_is_stdin_only_and_cannot_inherit_or_save_a_session(
    sbx, monkeypatch, caplog
):
    from sandstorm.memory import Memory

    evidence = '[1] Private source\n[2] rozhodnutí "A"'
    config = {
        "template_skills": True,
        "skills_dir": "unused",
        "mcp_servers": {"x": {"command": "${UNSET_VAR}"}},
        "agents": {"x": {"prompt": "go"}},
        "output_format": {"type": "json_schema"},
    }
    monkeypatch.setattr(sandbox, "load_sandstorm_config", lambda: config)
    monkeypatch.setenv("LINEAR_API_KEY", "unused")
    request = QueryRequest(
        prompt="Summarize",
        resume="previous",
        fork_session=True,
        allowed_tools=["Bash", "Skill"],
        include_partial_messages=True,
        files={"input.txt": "sample"},
    )
    request._memories = (Memory("id", "team", "user", "personal preference", "date"),)
    monkeypatch.setattr(
        "sandstorm.config.memory_store.list",
        lambda *args, **kwargs: pytest.fail("A transient request cannot look up memories"),
    )

    async def wait(on_stdout, on_stderr):
        await on_stderr(evidence)
        await on_stdout(json.dumps({"type": "user", "message": evidence}) + "\n")
        await on_stdout(_control())
        await on_stdout(
            json.dumps(
                {
                    "type": "result",
                    "subtype": "success",
                    "result": "Answer [2]",
                    "session_id": "unusable",
                    "diagnostic": evidence,
                }
            )
        )

    callback = AsyncMock()
    handle = _background(sbx, wait, None)
    ids = []
    events = asyncio.run(
        _collect(
            request,
            transient_context=evidence,
            keep_alive=True,
            sandbox_id="old",
            sandbox_id_out=ids,
            binary_files={"unused": b""},
            approval_tools=["*"],
            approve_tool=callback,
        )
    )
    assert events == [{"type": "result", "subtype": "success", "result": "Answer [2]"}]
    handle.send_stdin.assert_awaited_once()
    assert json.loads(handle.send_stdin.await_args.args[0]) == {
        "type": "transient_context",
        "context": evidence,
    }
    uploaded = _read_config(sbx)
    assert uploaded["ephemeral"] is True
    assert "personal preference" not in str(uploaded)
    envs = sbx.run.await_args.kwargs["envs"]
    assert (
        envs["DISABLE_PROMPT_CACHING"] == envs["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    )
    assert "LINEAR_API_KEY" not in envs
    assert uploaded["allowed_tools"] == []
    for key in ("mcp_servers", "agents", "has_skills", "output_format", "fork_session", "resume"):
        assert not uploaded[key]
    assert (
        "Private source" not in str(sbx.files.mock_calls) + str(sbx.run.await_args) + caplog.text
    )
    assert request.resume == "previous" and request.allowed_tools == ["Bash", "Skill"]
    assert ids == []
    callback.assert_not_awaited()
    sandbox.AsyncSandbox.connect.assert_not_awaited()
    sandbox.AsyncSandbox.create.assert_awaited_once()
    sandbox._extract_generated_files.assert_not_awaited()
    sbx.files.write_files.assert_awaited_once()
    sbx.pause.assert_not_awaited()
    sbx.kill.assert_awaited_once()


def test_missing_or_undeliverable_transient_context_fails_closed(sbx, caplog):
    with pytest.raises(ValueError, match="Missing transient"):
        asyncio.run(_collect(transient_context=" "))
    sandbox.AsyncSandbox.create.assert_not_awaited()
    handle = _background(sbx, None, RuntimeError("private context"))
    with pytest.raises(RuntimeError, match="Slack synthesis failed"):
        asyncio.run(_collect(transient_context="private context"))
    assert "private context" not in caplog.text
    handle.wait.assert_not_awaited()
    sbx.kill.assert_awaited_once()


def test_text_only_does_not_consult_project_integrations_or_reuse_a_session(sbx, monkeypatch):
    config = {
        "model": "sonnet",
        "system_prompt": "private",
        "system_prompt_append": "private",
        "mcp_servers": {"x": {"command": "private"}},
        "agents": {"x": {"prompt": "private"}},
        "skills_dir": "private",
        "template_skills": True,
    }
    monkeypatch.setattr(sandbox, "load_sandstorm_config", lambda: config)
    monkeypatch.setattr(sandbox, "_build_agent_config", MagicMock(side_effect=AssertionError))
    monkeypatch.setattr(sandbox, "_load_skills_dir", MagicMock(side_effect=AssertionError))
    monkeypatch.setenv("LINEAR_API_KEY", "private")
    request = QueryRequest(
        prompt="Just a question",
        resume="previous",
        files={"input.txt": "private"},
        extra_skills={"custom": "private"},
        allowed_tools=["Bash"],
    )
    request._channel_instructions = "private"
    text = {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Hello"},
        },
    }

    async def stream(on_stdout, on_stderr, **kwargs):
        assert "stdin" not in kwargs and "background" not in kwargs
        assert "LINEAR_API_KEY" not in kwargs["envs"]
        await on_stderr("private")
        for event in [
            {"type": "user", "message": "private"},
            {**text, "parent_tool_use_id": "private"},
            {"type": "stream_event", "event": {"delta": {"type": "thinking_delta"}}},
            {**text, "session_id": "private"},
            {**json.loads(_RESULT), "result": "Hello", "session_id": "private"},
        ]:
            await on_stdout(json.dumps(event) + "\n")

    sbx.run.side_effect = stream
    callback = AsyncMock()
    events = asyncio.run(
        _collect(
            request,
            text_only=True,
            keep_alive=True,
            sandbox_id="old",
            binary_files={"unused": b""},
            approval_tools=["*"],
            approve_tool=callback,
        )
    )
    assert events == [text, {**json.loads(_RESULT), "result": "Hello"}]
    sent = _read_config(sbx)
    assert sent["text_only"] is sent["include_partial_messages"] is True
    assert sent["prompt"] == request.prompt and sent["model"] == "sonnet"
    assert sent["allowed_tools"] == [] and sent["max_turns"] == 1
    assert "private" not in str(sent)
    assert "resume" not in sent
    callback.assert_not_awaited()
    sandbox.AsyncSandbox.connect.assert_not_awaited()
    sandbox._extract_generated_files.assert_not_awaited()
    sbx.files.write_files.assert_awaited_once()
    sbx.pause.assert_not_awaited()
    sbx.kill.assert_awaited_once()


def test_stateless_text_service_cannot_receive_slack_sources(sbx):
    with pytest.raises(ValueError, match="Slack search"):
        asyncio.run(_collect(text_only=True, transient_context="private"))
    sandbox.AsyncSandbox.create.assert_not_awaited()
