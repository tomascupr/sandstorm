"""E2B sandbox lifecycle: create, run agent, stream output, cleanup."""

import asyncio
import contextlib
import json
import logging
import os
import re
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from functools import partial
from importlib.resources import files as pkg_files
from pathlib import Path
from typing import Protocol

from e2b import (
    AsyncCommandHandle,
    AsyncSandbox,
    CommandExitException,
    FileNotFoundException,
    SandboxException,
    SandboxNotFoundException,
    TemplateNotFoundException,
)

from .cancellation import cancellation_event
from .config import _PROVIDER_ENV_KEYS, _build_agent_config, load_sandstorm_config
from .files import (
    _create_extraction_marker,
    _extract_generated_files,
    _load_skills_dir,
    _upload_files,
    _upload_skills,
)
from .models import QueryRequest
from .outcome import RunOutcome
from .telemetry import (
    _NoOpTracer,
    get_tracer,
    record_agent_execution,
    record_sandbox_creation,
    sandbox_started,
    sandbox_stopped,
)

logger = logging.getLogger(__name__)

TEMPLATE = "work-43ca/sandstorm"
FALLBACK_TEMPLATE = "claude-code"

# Shared by the template builder and the cold-start / existing sandbox upgrade.
# Use the last JS line of pnpm for Corepack on Node 24. Newer pnpm releases
# ship native launchers that older Corepack versions cannot resolve.
SDK_VERSION = "0.3.353"
RUNNER_DIR = "/opt/agent-runner"
PREPARE_RUNNER_DIR = f"install -d -m 700 -o user -g user {RUNNER_DIR}"
INSTALL_SDK = f"""
set -eu
cd {RUNNER_DIR}
sdk=@anthropic-ai/claude-agent-sdk
native="$sdk-$(node -p 'process.platform + "-" + process.arch +
    (process.platform === "linux" && !process.report.getReport().header.glibcVersionRuntime
        ? "-musl" : "")')"

# Resolve from the SDK itself, just like its query() launcher under pnpm.
sdk_ready() {{
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 node - "$sdk" "$native" <<'JS'
const [sdk, native] = process.argv.slice(2);
const load = require("node:module").createRequire(require.resolve("./node_modules/" + sdk));
const pkg = load("./package.json");
if (pkg.version !== "{SDK_VERSION}" || load(native + "/package.json").version !== pkg.version)
  process.exit(1);
const cli = load.resolve(native + "/claude");
const version = require("node:child_process").execFileSync(cli, ["--version"],
  {{ encoding: "utf8", timeout: 10000 }}).trim().split(" ")[0];
if (version !== pkg.claudeCodeVersion) process.exit(1);
JS
}}

if ! sdk_ready 2>/dev/null; then
    test -f package.json || echo '{{"private":true}}' > package.json
    if command -v corepack >/dev/null; then
        set -- corepack pnpm@10.34.10
    else
        set -- pnpm
    fi
    # Force relinking even if pnpm thinks a partial install is up to date.
    # Require this target explicitly and skip binaries for other platforms.
    "$@" add --ignore-scripts --save-exact --force --no-optional \\
        "$sdk@{SDK_VERSION}" "$native@{SDK_VERSION}"
    sdk_ready || {{ echo "Claude Agent SDK native executable check failed" >&2; exit 1; }}
fi
""".strip()
_SDK_INSTALL_TIMEOUT = 120
_APPROVAL_TIMEOUT = 100
_QUEUE_MAXSIZE = 256
_RUNNER_SCRIPT = pkg_files("sandstorm").joinpath("runner.mjs").read_text()
_RUNNER_COMMAND = (
    "if [ -x /opt/doc-tools/bin/python ]; then "
    "export PATH=/opt/doc-tools/bin:$PATH VIRTUAL_ENV=/opt/doc-tools; fi; "
    f"exec node {RUNNER_DIR}/runner.mjs"
)
_GCP_CREDENTIALS_SANDBOX_PATH = "/home/user/.config/gcloud/service_account.json"
_Emit = Callable[[str], Awaitable[None]]
_ApproveTool = Callable[[str, dict], Awaitable[bool]]
_ReadTool = Callable[[str, dict], Awaitable[str]]
_APP_ERROR = "Personal app lookup failed"


class PersonalTools(Protocol):
    """A read-only connection already scoped to one owner and one app by the host."""

    @property
    def tools(self) -> list[dict]: ...

    async def execute(self, name: str, arguments: dict) -> str: ...


def _app_catalog(connection: PersonalTools) -> list[dict]:
    # Never serialize the connection itself or pass through other backend fields.
    catalog = []
    seen = set()
    for tool in connection.tools:
        name = tool.get("name")
        description = tool.get("description")
        schema = tool.get("input_schema")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,48}", name)
            or name in seen
            or not isinstance(description, str)
            or not isinstance(schema, dict)
            or schema.get("type") != "object"
        ):
            raise ValueError("Invalid personal app tool")
        seen.add(name)
        catalog.append({"name": name, "description": description, "input_schema": schema})
    if not catalog:
        raise ValueError("Missing personal app tools")
    return catalog


def _read_gcp_credentials(request: QueryRequest) -> str | None:
    """Read GCP service account JSON if Vertex AI is configured."""
    if "CLAUDE_CODE_USE_VERTEX" not in request._provider_env:
        return None

    gcp_creds_path = request._provider_env.get("GOOGLE_APPLICATION_CREDENTIALS")
    if not gcp_creds_path:
        raise RuntimeError(
            "GOOGLE_APPLICATION_CREDENTIALS is required when using Vertex AI — "
            "set it in .env to the path of your GCP service account JSON key"
        )
    creds_file = Path(gcp_creds_path)
    if not creds_file.is_absolute():
        creds_file = Path.cwd() / creds_file
    try:
        return creds_file.read_text()
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"GOOGLE_APPLICATION_CREDENTIALS file not found: {gcp_creds_path}"
        ) from exc


def _runner_env(request: QueryRequest) -> dict[str, str]:
    """Pass current provider settings only to this turn's runner, including on resume."""
    envs = {key: value for key in _PROVIDER_ENV_KEYS if (value := os.environ.get(key))}
    envs.update(request._provider_env)
    # The host path is replaced with the uploaded sandbox path in _execute.
    envs.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
    if key := envs.pop("OPENROUTER_API_KEY", None):
        envs["ANTHROPIC_AUTH_TOKEN"] = key
    if envs.get("ANTHROPIC_BASE_URL"):
        envs["ANTHROPIC_API_KEY"] = ""
    return envs


async def _create_sandbox(
    api_key: str | None,
    timeout: int,
    request_id: str,
    *,
    private: bool = False,
) -> tuple[AsyncSandbox, bool]:
    """Acquire the sandbox before doing any work that may need cleanup."""
    # The server loads its project .env after importing this module.
    template = os.environ.get("SANDSTORM_TEMPLATE") or TEMPLATE
    tracer = _NoOpTracer() if private else get_tracer()
    with tracer.start_as_current_span(
        "sandbox.create", attributes={"sandstorm.template": template}
    ) as span:
        start = time.monotonic()
        try:
            sbx = await AsyncSandbox.create(
                template=template,
                api_key=api_key,
                timeout=timeout,
                metadata={"request_id": request_id},
            )
        except SandboxException as exc:
            # E2B's create endpoint can surface a missing template as a
            # generic SandboxException with HTTP status 404.
            if template == FALLBACK_TEMPLATE or (
                not isinstance(exc, TemplateNotFoundException) and exc.status_code != 404
            ):
                raise
            logger.warning(
                "[%s] Template %r not found, using %r", request_id, template, FALLBACK_TEMPLATE
            )
            template = FALLBACK_TEMPLATE
            sbx = await AsyncSandbox.create(
                template=template,
                api_key=api_key,
                timeout=timeout,
                metadata={"request_id": request_id},
            )
        span.set_attribute("sandstorm.template_fallback", template == FALLBACK_TEMPLATE)
        span.set_attribute("sandstorm.sandbox_id", sbx.sandbox_id)
        record_sandbox_creation(time.monotonic() - start, template=template)
        return sbx, template == FALLBACK_TEMPLATE


async def _release(
    sbx: AsyncSandbox,
    request_id: str,
    *,
    pause: bool,
    cancelled: asyncio.Event | None,
    private: bool = False,
) -> bool:
    """Only a successful pause leaves a reusable, non-billable sandbox."""
    tracer = _NoOpTracer() if private else get_tracer()
    with tracer.start_as_current_span(
        "sandbox.cleanup", attributes={"sandstorm.sandbox_id": sbx.sandbox_id}
    ):
        saved = False
        try:
            if pause and not (cancelled and cancelled.is_set()):
                # The SDK transcript and working files live on disk. Discard
                # background processes and credentials held in process memory.
                await sbx.pause(mode="filesystem")
                saved = not (cancelled and cancelled.is_set())
        except Exception:
            logger.warning(
                "[%s] Could not pause sandbox, killing instead", request_id, exc_info=True
            )
        finally:
            # A disconnect can interrupt pause itself. Always destroy a
            # sandbox that has no confirmed snapshot, even during cancellation.
            if not saved:
                try:
                    await asyncio.shield(sbx.kill())
                except Exception:
                    logger.error(
                        "[%s] Failed to destroy sandbox %s",
                        request_id,
                        sbx.sandbox_id,
                        exc_info=True,
                    )
        return saved


class _HostBridge:
    """Keep control records private to one run and its background command."""

    def __init__(
        self,
        tools: list[str],
        callback: _ApproveTool | _ReadTool | None,
        cancelled: asyncio.Event | None,
        *,
        personal: bool = False,
    ) -> None:
        self.tools = tools
        self.callback = callback
        self.cancelled = cancelled
        self.personal = personal
        self.answered = False
        self.request_type = "personal_request" if personal else "approval_request"
        self.requests: asyncio.Queue[dict] = asyncio.Queue(_QUEUE_MAXSIZE)
        self.write_lock = asyncio.Lock()

    def _selected(self, name: str) -> bool:
        if self.personal:
            return name in self.tools
        return any(
            rule in ("*", name)
            or (rule.startswith("mcp__") and rule.endswith("__*") and name.startswith(rule[:-1]))
            for rule in self.tools
        )

    async def _answer(self, handle: AsyncCommandHandle[None], request: dict) -> None:
        name, args = request.get("tool_name"), request.get("tool_input")
        answer = None
        if (
            self.callback
            and isinstance(name, str)
            and isinstance(args, dict)
            and self._selected(name)
            and not (self.cancelled and self.cancelled.is_set())
        ):
            try:
                # The command and sandbox still have their original deadlines.
                async with asyncio.timeout(_APPROVAL_TIMEOUT):
                    answer = await self.callback(name, args)
            except Exception:
                # Neither prompt arguments nor callback errors belong in logs.
                pass
        async with self.write_lock:
            if self.cancelled and self.cancelled.is_set():
                return
            response = {"request_id": request["request_id"]}
            if self.personal:
                result = answer if isinstance(answer, str) and answer.strip() else None
                response.update(type="personal_result", result=result)
                self.answered |= result is not None
            else:
                response.update(type="approval_decision", approved=answer is True)
            await handle.send_stdin(json.dumps(response) + "\n")

    async def _respond(self, handle: AsyncCommandHandle[None]) -> None:
        # A long user decision must not stall stdout or a second simultaneous
        # request. Only the final writes to the command's stdin are serialized.
        seen: set[str] = set()
        async with asyncio.TaskGroup() as pending:
            while True:
                request = await self.requests.get()
                key = request.get("request_id")
                if not isinstance(key, str) or not key:
                    raise ValueError("Missing host request ID")
                if key not in seen:
                    seen.add(key)
                    pending.create_task(self._answer(handle, request))

    async def wait(self, handle: AsyncCommandHandle[None]) -> None:
        command = asyncio.create_task(handle.wait())
        replies = asyncio.create_task(self._respond(handle))
        try:
            done, _ = await asyncio.wait((command, replies), return_when=asyncio.FIRST_COMPLETED)
            if replies in done:
                # A failed stdin delivery invalidates this run. Don't retry a
                # tool whose execution state is no longer known.
                raise RuntimeError("Could not deliver a tool approval decision")
            await command
        finally:
            replies.cancel()
            command.cancel()
            await asyncio.gather(replies, command, return_exceptions=True)


def _text_delta(event: dict) -> dict | None:
    """Keep only top-level text, never thinking, tool arguments or a session ID."""
    if event.get("type") != "stream_event" or event.get("parent_tool_use_id"):
        return None
    block = event.get("event")
    if not isinstance(block, dict) or block.get("type") != "content_block_delta":
        return None
    delta = block.get("delta")
    if not isinstance(delta, dict) or delta.get("type") != "text_delta":
        return None
    if not isinstance(delta.get("text"), str):
        return None
    return {
        "type": "stream_event",
        "event": {
            "type": "content_block_delta",
            "index": block["index"] if isinstance(block.get("index"), int) else 0,
            "delta": {"type": "text_delta", "text": delta["text"]},
        },
    }


async def _run_command(
    sbx: AsyncSandbox,
    envs: dict[str, str],
    timeout: int,
    emit: _Emit,
    bridge: _HostBridge | None,
    transient_context: str | None,
    text_only: bool,
) -> bool:
    """Frame E2B's arbitrary UTF-8 chunks as one complete SDK event per record."""
    pending = ""
    outcome = RunOutcome()
    personal = bridge is not None and bridge.personal
    private = text_only or transient_context is not None or personal
    private_error = "Text response failed" if text_only else "Slack synthesis failed"
    if personal:
        private_error = _APP_ERROR

    async def on_stdout(chunk: str) -> None:
        nonlocal pending
        records = (pending + chunk).split("\n")
        pending = records.pop()
        for record in records:
            if line := record.strip():
                event = outcome.consume(line)
                if event.get("type") in ("approval_request", "personal_request"):
                    if (
                        bridge
                        and event["type"] == bridge.request_type
                        and not (outcome.received_result or outcome.error)
                    ):
                        await bridge.requests.put(event)
                elif private:
                    # The normal stream can contain replayed input, model
                    # diagnostics, and a session ID. None belong in this reply.
                    if text_only and (delta := _text_delta(event)):
                        await emit(json.dumps(delta))
                    elif event.get("type") == "result" and not outcome.error:
                        if personal and bridge is not None and not bridge.answered:
                            raise RuntimeError(_APP_ERROR)
                        keys = ("type", "subtype", "result", "total_cost_usd", "num_turns")
                        await emit(json.dumps({key: event[key] for key in keys if key in event}))
                    elif event.get("type") in ("error", "result"):
                        await emit(json.dumps({"type": "error", "error": private_error}))
                elif event:
                    await emit(line)

    async def on_stderr(chunk: str) -> None:
        if not private and (text := chunk.strip()):
            await emit(json.dumps({"type": "stderr", "data": text}))

    try:
        run = partial(
            sbx.commands.run,
            _RUNNER_COMMAND,
            timeout=timeout,
            envs=envs,
            on_stdout=on_stdout,
            on_stderr=on_stderr,
            retain_output=False,
        )
        if transient_context is not None:
            handle = await run(background=True, stdin=True)
            context = {"type": "transient_context", "context": transient_context}
            await handle.send_stdin(json.dumps(context) + "\n")
            await handle.wait()
        elif bridge:
            handle = await run(background=True, stdin=True)
            await bridge.wait(handle)
        else:
            await run()
    except CommandExitException:
        # A structured error from runner.mjs is already terminal. Do not mask
        # it with the generic exit code or silently swallow a real crash.
        if pending.strip():
            await on_stdout("\n")
        if not outcome.error:
            if private:
                raise RuntimeError(private_error) from None
            raise
    except Exception:
        # Transport exceptions may include the stdin payload or diagnostics.
        if private:
            raise RuntimeError(private_error) from None
        raise
    if pending.strip():
        await on_stdout("\n")
    if not outcome.received_result and not outcome.error:
        raise RuntimeError("Agent stopped without a result")
    return not outcome.error


async def _execute(
    sbx: AsyncSandbox,
    request: QueryRequest,
    request_id: str,
    *,
    fallback: bool,
    agent_config: dict,
    skills: dict[str, dict[str, str]],
    binary_files: dict[str, bytes],
    gcp_credentials: str | None,
    emit: _Emit,
    bridge: _HostBridge | None,
    transient_context: str | None,
) -> bool:
    """Run the same setup and execution on a fresh or reconnected sandbox."""
    if fallback:
        await sbx.commands.run(PREPARE_RUNNER_DIR, user="root", timeout=10)
    await sbx.commands.run(INSTALL_SDK, timeout=_SDK_INSTALL_TIMEOUT)
    if skills:
        await _upload_skills(sbx, skills, request_id)
    if request.files:
        await _upload_files(sbx, request.files, request_id)
    if binary_files:
        await sbx.files.write_files(
            [{"path": f"/home/user/{name}", "data": data} for name, data in binary_files.items()]
        )

    envs = _runner_env(request)
    text_only = agent_config.get("text_only", False)
    personal = bridge is not None and bridge.personal
    private = text_only or transient_context is not None or personal
    if private:
        envs["DISABLE_PROMPT_CACHING"] = "1"
        envs["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    if not agent_config["has_skills"]:
        envs["CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS"] = "1"
    if gcp_credentials:
        envs["GOOGLE_APPLICATION_CREDENTIALS"] = _GCP_CREDENTIALS_SANDBOX_PATH
        await sbx.files.write(_GCP_CREDENTIALS_SANDBOX_PATH, gcp_credentials)
    # Refresh the script as well as the prompt, so paused sessions upgrade
    # with the server. E2B's write_files creates missing parent directories.
    await sbx.files.write_files(
        [
            {"path": "/home/user/.claude/settings.json", "data": "{}"},
            {"path": f"{RUNNER_DIR}/runner.mjs", "data": _RUNNER_SCRIPT},
            {"path": f"{RUNNER_DIR}/agent_config.json", "data": json.dumps(agent_config)},
        ]
    )

    marker = None
    if not private:
        try:
            marker = await _create_extraction_marker(sbx, request_id)
        except Exception:
            logger.warning("[%s] Failed to create extraction marker", request_id, exc_info=True)

    model = agent_config.get("model")
    start = time.monotonic()
    tracer = _NoOpTracer() if personal else get_tracer()
    with tracer.start_as_current_span(
        "agent.execute",
        attributes={
            "sandstorm.model": model or "",
            "sandstorm.sandbox_id": sbx.sandbox_id,
            "sandstorm.has_skills": agent_config["has_skills"],
        },
    ):
        try:
            if not await _run_command(
                sbx, envs, agent_config["timeout"], emit, bridge, transient_context, text_only
            ):
                return False
        finally:
            record_agent_execution(time.monotonic() - start, model=model)

    if gcp_credentials:
        # A new copy is supplied on every turn, so don't save it in the snapshot.
        with contextlib.suppress(FileNotFoundException):
            await sbx.files.remove(_GCP_CREDENTIALS_SANDBOX_PATH)
    if marker is not None:
        inputs = set(request.files or {}) | set(binary_files)
        try:
            for file_event in await _extract_generated_files(sbx, inputs, request_id, marker):
                await emit(file_event)
        except Exception:
            logger.warning("[%s] File extraction failed", request_id, exc_info=True)
    return True


async def run_agent_in_sandbox(
    request: QueryRequest,
    request_id: str = "",
    *,
    keep_alive: bool = False,
    sandbox_id: str | None = None,
    sandbox_id_out: list[str] | None = None,
    binary_files: dict[str, bytes] | None = None,
    approve_tool: _ApproveTool | None = None,
    approval_tools: list[str] | None = None,
    transient_context: str | None = None,
    text_only: bool = False,
    personal_tools: PersonalTools | None = None,
) -> AsyncGenerator[str, None]:
    """Yield one JSON record per event and retain only successfully paused sandbox IDs."""
    signal = cancellation_event(request_id)
    cancelled = json.dumps({"type": "error", "error": "cancelled by user"})
    if signal and signal.is_set():
        yield cancelled
        return

    config = load_sandstorm_config() or {}
    personal = personal_tools is not None
    if personal and (text_only or transient_context is not None):
        raise ValueError("Personal app lookups require a separate turn")
    if transient_context is not None:
        if text_only:
            raise ValueError("Text-only turns cannot use Slack search context")
        if not isinstance(transient_context, str) or not transient_context.strip():
            raise ValueError("Missing transient Slack context")
    if text_only or transient_context is not None or personal:
        # Stateless turns can neither inherit nor produce an agent workspace.
        # Remove integrations before resolving any MCP credentials or skills.
        keep_alive, sandbox_id, binary_files, approval_tools = False, None, None, None
        config = {**config, "mcp_servers": None, "agents": None, "template_skills": False}
        config.pop("skills_dir", None)
        request = request.model_copy(
            update={
                "files": None,
                "resume": None,
                "fork_session": None,
                "allowed_tools": [],
                "extra_agents": None,
                "extra_skills": None,
                "output_format": {},
                "include_partial_messages": text_only,
            }
        )
        request._memories = ()
    disk_skills = _load_skills_dir(config["skills_dir"]) if config.get("skills_dir") else {}
    bridge = None
    if text_only or personal_tools is not None:
        # No project instructions, channel context, or memory lookup. Only
        # server-side inference defaults apply to these stateless requests.
        agent_config = {
            "text_only": text_only,
            "prompt": request.prompt,
            "model": request.model or config.get("model"),
            "timeout": request.timeout or config.get("timeout", 300),
            "max_turns": 1 if text_only else request.max_turns or config.get("max_turns", 10),
            "max_budget_usd": request.max_budget_usd,
            "allowed_tools": [],
            "has_skills": False,
            "include_partial_messages": text_only,
        }
        if personal_tools is not None:
            catalog = _app_catalog(personal_tools)
            agent_config["personal_tools"] = catalog
            bridge = _HostBridge(
                [tool["name"] for tool in catalog], personal_tools.execute, signal, personal=True
            )
        skills = {}
    else:
        agent_config, skills = _build_agent_config(request, config, disk_skills)
        if transient_context is not None:
            agent_config["ephemeral"] = True
    if approval_tools:
        agent_config["approval_tools"] = list(approval_tools)
        bridge = _HostBridge(agent_config["approval_tools"], approve_tool, signal)
    gcp_credentials = _read_gcp_credentials(request)
    timeout = agent_config["timeout"]

    sbx = None
    fallback = False
    if sandbox_id:
        try:
            sbx = await AsyncSandbox.connect(
                sandbox_id, api_key=request.e2b_api_key, timeout=timeout
            )
        except SandboxNotFoundException:
            # Retry only a positively expired ID, never a run that might have
            # already taken actions. The fresh sandbox has no prior transcript.
            agent_config.update(resume=None, fork_session=None)
            yield json.dumps(
                {
                    "type": "warning",
                    "code": "sandbox_expired",
                    "message": "Previous sandbox expired. Starting fresh from the Slack thread.",
                }
            )
    if sbx is None:
        if signal and signal.is_set():
            yield cancelled
            return
        sbx, fallback = await _create_sandbox(
            request.e2b_api_key, timeout, request_id, private=personal
        )
    sandbox_started()
    # Async E2B callbacks can await queue space. A separate wake-up signal
    # lets a silent, failed or cancelled command finish even when the queue
    # is full, without sacrificing a delta or terminal result.
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
    ready = asyncio.Event()

    async def emit(line: str) -> None:
        await queue.put(line)
        ready.set()

    tasks: list[asyncio.Task] = []
    successful = False
    try:
        if config.get("template_skills") and not fallback:
            # Explicit skill overrides take precedence over a baked skill.
            skills = {
                k: v
                for k, v in skills.items()
                if k not in disk_skills or k in (request.extra_skills or {})
            }
        else:
            agent_config["skills"] = list(skills)
        if not signal or not signal.is_set():
            worker = asyncio.create_task(
                _execute(
                    sbx,
                    request,
                    request_id,
                    fallback=fallback,
                    agent_config=agent_config,
                    skills=skills,
                    binary_files=binary_files or {},
                    gcp_credentials=gcp_credentials,
                    emit=emit,
                    bridge=bridge,
                    transient_context=transient_context,
                )
            )
            tasks.append(worker)
            if signal:
                tasks.append(asyncio.create_task(signal.wait()))
            for task in tasks:
                task.add_done_callback(lambda _: ready.set())

            while not signal or not signal.is_set():
                if not queue.empty():
                    yield queue.get_nowait()
                elif worker.done():
                    try:
                        successful = worker.result()
                    except Exception:
                        if personal:
                            raise RuntimeError(_APP_ERROR) from None
                        raise
                    break
                else:
                    ready.clear()
                    await ready.wait()
    finally:
        for task in tasks:
            task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            sandbox_stopped()
            saved = await _release(
                sbx,
                request_id,
                pause=keep_alive and successful,
                cancelled=signal,
                private=personal,
            )
            if saved and sandbox_id_out is not None:
                sandbox_id_out.append(sbx.sandbox_id)

    if signal and signal.is_set():
        yield cancelled
