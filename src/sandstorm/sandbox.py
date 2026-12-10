"""Sandbox lifecycle: create, run agent, stream output, cleanup.

E2B is the default runtime provider; runtime.provider="floo" in
sandstorm.json selects Floo sandboxes instead (see the Floo adapter below).
"""

import asyncio
import contextlib
import json
import logging
import os
import posixpath
import shlex
import time
from collections.abc import AsyncGenerator
from importlib.resources import files as pkg_files
from pathlib import Path
from types import SimpleNamespace

from e2b import AsyncSandbox, NotFoundException

from .cancellation import is_cancelled
from .config import _PROVIDER_ENV_KEYS, _build_agent_config, load_sandstorm_config
from .files import (
    _create_extraction_marker,
    _extract_generated_files,
    _load_skills_dir,
    _upload_files,
    _upload_skills,
)
from .models import QueryRequest
from .telemetry import (
    get_tracer,
    record_agent_execution,
    record_queue_drop,
    record_sandbox_creation,
    sandbox_started,
    sandbox_stopped,
)

logger = logging.getLogger(__name__)

# Custom template with Agent SDK pre-installed (built via build_template.py).
# Falls back to E2B's "claude-code" template + runtime install if custom not found.
TEMPLATE = os.environ.get("SANDSTORM_TEMPLATE", "work-43ca/sandstorm")
FALLBACK_TEMPLATE = "claude-code"

# Claude Agent SDK version — single source of truth (also imported by build_template.py)
SDK_VERSION = "0.2.112"

_QUEUE_MAXSIZE = 10_000  # Buffer for sync→async bridge; drops if consumer is slow
_SDK_INSTALL_TIMEOUT = 120  # Fallback npm install timeout (seconds)
_RUNNER_TIMEOUT = 1800  # Max agent execution time (30 minutes)

# Path inside the sandbox where GCP credentials are uploaded
_GCP_CREDENTIALS_SANDBOX_PATH = "/home/user/.config/gcloud/service_account.json"

# Load the runner script that executes inside the sandbox
_RUNNER_SCRIPT = pkg_files("sandstorm").joinpath("runner.mjs").read_text()


def _read_gcp_credentials() -> str | None:
    """Read GCP service account JSON if Vertex AI is configured."""
    if not os.environ.get("CLAUDE_CODE_USE_VERTEX"):
        return None

    gcp_creds_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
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


# ── Floo runtime provider ─────────────────────────────────────────────────────
# Floo sandboxes (https://getfloo.com) via the floo-sandbox Python SDK, whose
# Sandbox API mirrors Modal's: App.lookup, Sandbox.create(app, image, env,
# timeout), sandbox.exec(*args) with streamed stdout/stderr, and
# sandbox.filesystem read/write. The adapter below exposes the same small
# surface sandbox.py and files.py already use on E2B's AsyncSandbox
# (sandbox_id, commands.run, files.write_files/read, kill, pause), so the
# agent lifecycle above it is provider-agnostic. The SDK is imported lazily:
# E2B-only installs do not need it. Install with `pip install floo-sandbox`.


def _floo_sdk():
    """Import the optional floo-sandbox SDK, with an actionable error."""
    try:
        import floo_sandbox
    except ImportError as exc:
        raise RuntimeError(
            "runtime.provider='floo' requires the floo-sandbox package — "
            "install it with: pip install floo-sandbox"
        ) from exc
    return floo_sandbox


def _ensure_floo_api_key(api_key: str | None) -> str:
    """Resolve the Floo key and expose it where the SDK reads it.

    The SDK authenticates from FLOO_API_KEY (plus FLOO_ORG_ID for a person's
    key acting in an org). FLOO_KEY is accepted as an alias, matching the
    env var name Floo's MCP/API surfaces use.
    """
    key = api_key or os.environ.get("FLOO_API_KEY") or os.environ.get("FLOO_KEY")
    if not key:
        raise RuntimeError(
            "Floo API key required when runtime.provider is 'floo' — "
            "pass floo_api_key in the request body or set FLOO_API_KEY"
        )
    os.environ["FLOO_API_KEY"] = key
    return key


class _FlooCommands:
    """E2B-shaped commands.run over Floo Sandbox.exec, with streaming."""

    def __init__(self, sbx) -> None:
        self._sbx = sbx

    async def run(self, command, timeout=None, on_stdout=None, on_stderr=None):
        proc = await asyncio.to_thread(
            lambda: self._sbx.exec("bash", "-lc", command, timeout=timeout, bufsize=1)
        )
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []

        async def _drain(stream, parts, callback) -> None:
            async for chunk in stream:
                text = chunk if isinstance(chunk, str) else chunk.decode(errors="replace")
                parts.append(text)
                if callback is not None:
                    callback(text)

        await asyncio.gather(
            _drain(proc.stdout, stdout_parts, on_stdout),
            _drain(proc.stderr, stderr_parts, on_stderr),
        )
        exit_code = await asyncio.to_thread(proc.wait)
        return SimpleNamespace(
            stdout="".join(stdout_parts), stderr="".join(stderr_parts), exit_code=exit_code
        )


class _FlooFiles:
    """E2B-shaped files.write_files/read over Floo's sandbox filesystem."""

    def __init__(self, sbx) -> None:
        self._filesystem = sbx.filesystem

    async def write_files(self, files) -> None:
        def _write() -> None:
            for entry in files:
                parent = posixpath.dirname(entry["path"])
                if parent:
                    self._filesystem.make_directory(parent, create_parents=True)
                data = entry["data"]
                self._filesystem.write_bytes(
                    data if isinstance(data, bytes) else data.encode(), entry["path"]
                )

        await asyncio.to_thread(_write)

    async def read(self, path, format="bytes"):  # noqa: A002 - mirrors E2B's signature
        data = await asyncio.to_thread(self._filesystem.read_bytes, path)
        return data if format == "bytes" else data.decode()


class _FlooSandbox:
    """Wrap a Floo Sandbox in the AsyncSandbox surface Sandstorm uses."""

    def __init__(self, sbx) -> None:
        self._sbx = sbx
        self.commands = _FlooCommands(sbx)
        self.files = _FlooFiles(sbx)

    @property
    def sandbox_id(self) -> str:
        return self._sbx.object_id

    async def kill(self) -> None:
        await asyncio.to_thread(self._sbx.terminate)

    async def pause(self) -> None:
        # Only sandboxes created persistent (keep_alive runs) can pause;
        # anything else raises and the caller's fallback kills it instead.
        await asyncio.to_thread(self._sbx._experimental_pause)

    async def set_timeout(self, timeout: int) -> None:
        # Floo fixes lifetime at create time (persistent sandboxes live
        # until terminated), so there is nothing to extend on reconnect.
        logger.debug("Floo sandbox %s: set_timeout(%s) is a no-op", self.sandbox_id, timeout)


def _floo_image(floo):
    """Image with Node and the Agent SDK, mirroring the E2B template's job."""
    return (
        floo.Image.debian_slim()
        .apt_install("nodejs", "npm", "git", "curl", "ca-certificates")
        .run_commands(
            "mkdir -p /home/user/.claude /opt/agent-runner"
            " && cd /opt/agent-runner && npm init -y"
            f" && npm install @anthropic-ai/claude-agent-sdk@{SDK_VERSION}"
        )
    )


async def _create_floo_sandbox(
    api_key: str | None,
    timeout: int,
    envs: dict[str, str],
    request_id: str,
    keep_alive: bool,
) -> _FlooSandbox:
    """Create a Floo sandbox running the same runner setup as E2B."""
    _ensure_floo_api_key(api_key)
    floo = _floo_sdk()

    def _create():
        app = floo.App.lookup(
            os.environ.get("SANDSTORM_FLOO_APP", "sandstorm"), create_if_missing=True
        )
        return floo.Sandbox.create(
            app=app,
            image=_floo_image(floo),
            env={**envs, "HOME": "/home/user"},
            timeout=timeout,
            # Persistent sandboxes can pause/resume for keep_alive sessions;
            # one-shot runs keep the plain timeout lifetime.
            _experimental_persistent=keep_alive,
        )

    logger.info("[%s] Creating Floo sandbox", request_id)
    return _FlooSandbox(await asyncio.to_thread(_create))


async def _connect_floo_sandbox(api_key: str | None, sandbox_id: str) -> _FlooSandbox:
    """Reconnect to a paused/running Floo sandbox by id."""
    _ensure_floo_api_key(api_key)
    floo = _floo_sdk()
    sbx = await asyncio.to_thread(floo.Sandbox.from_id, sandbox_id)
    return _FlooSandbox(sbx)


async def _create_sandbox(
    api_key: str | None,
    timeout: int,
    envs: dict[str, str],
    request_id: str,
    *,
    provider: str = "e2b",
    floo_api_key: str | None = None,
    keep_alive: bool = False,
):
    """Create sandbox, falling back to base template + runtime SDK install."""
    if provider == "floo":
        start = time.monotonic()
        sbx = await _create_floo_sandbox(floo_api_key, timeout, envs, request_id, keep_alive)
        record_sandbox_creation(time.monotonic() - start, template="floo")
        sandbox_started()
        logger.info("[%s] Floo sandbox created: %s", request_id, sbx.sandbox_id)
        return sbx
    with get_tracer().start_as_current_span(
        "sandbox.create", attributes={"sandstorm.template": TEMPLATE}
    ) as span:
        start = time.monotonic()
        logger.info("[%s] Creating sandbox template=%s", request_id, TEMPLATE)
        used_fallback = False
        try:
            sbx = await AsyncSandbox.create(
                template=TEMPLATE,
                api_key=api_key,
                timeout=timeout,
                envs=envs,
                metadata={"request_id": request_id},
            )
        except NotFoundException:
            used_fallback = True
            span.set_attribute("sandstorm.template_fallback", True)
            logger.warning(
                "[%s] Template %r not found, falling back to %r (adds ~15s overhead)",
                request_id,
                TEMPLATE,
                FALLBACK_TEMPLATE,
            )
            sbx = await AsyncSandbox.create(
                template=FALLBACK_TEMPLATE,
                api_key=api_key,
                timeout=timeout,
                envs=envs,
                metadata={"request_id": request_id},
            )
            await sbx.commands.run(
                "mkdir -p /opt/agent-runner"
                " && cd /opt/agent-runner"
                " && npm init -y"
                f" && npm install @anthropic-ai/claude-agent-sdk@{SDK_VERSION}",
                timeout=_SDK_INSTALL_TIMEOUT,
            )
        duration = time.monotonic() - start
        span.set_attribute("sandstorm.template_fallback", used_fallback)
        span.set_attribute("sandstorm.sandbox_id", sbx.sandbox_id)
        record_sandbox_creation(
            duration, template=FALLBACK_TEMPLATE if used_fallback else TEMPLATE
        )
        sandbox_started()
        logger.info("[%s] Sandbox created: %s", request_id, sbx.sandbox_id)
        return sbx


async def _cleanup(task: asyncio.Task | None, sbx, request_id: str) -> None:
    """Cancel the background command task and destroy the sandbox."""
    with get_tracer().start_as_current_span(
        "sandbox.cleanup",
        attributes={"sandstorm.sandbox_id": sbx.sandbox_id},
    ):
        # task may be None if an error occurred before create_task()
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        elif task is not None:
            # Task finished — suppress any command exit exception
            try:
                task.result()
            except Exception:
                logger.warning(
                    "[%s] Task exception suppressed (runner likely streamed the error)",
                    request_id,
                    exc_info=True,
                )
        logger.info("[%s] Destroying sandbox %s", request_id, sbx.sandbox_id)
        await sbx.kill()


def _to_str(data) -> str:
    """Coerce callback data to str (E2B may pass non-string types)."""
    return data if isinstance(data, str) else str(data)


async def run_agent_in_sandbox(
    request: QueryRequest,
    request_id: str = "",
    *,
    keep_alive: bool = False,
    sandbox_id: str | None = None,
    sandbox_id_out: list[str] | None = None,
    binary_files: dict[str, bytes] | None = None,
) -> AsyncGenerator[str, None]:
    """Create a sandbox (E2B or Floo), run the Agent SDK query(), yield messages."""
    queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
    _queue_full_warned = False

    def _enqueue(data: str) -> None:
        """Put data on the queue, dropping if full (sync callbacks can't await)."""
        nonlocal _queue_full_warned
        try:
            queue.put_nowait(data)
        except asyncio.QueueFull:
            record_queue_drop()
            if not _queue_full_warned:
                _queue_full_warned = True
                logger.warning(
                    "[%s] Queue full (maxsize=%d), dropping messages — consumer can't keep up",
                    request_id,
                    queue.maxsize,
                )
                # Notify client via SSE so they know data was lost
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(
                        json.dumps(
                            {
                                "type": "warning",
                                "message": "Output buffer full, some messages may be dropped",
                            }
                        )
                    )

    sandstorm_config = load_sandstorm_config() or {}
    provider = (sandstorm_config.get("runtime") or {}).get("provider", "e2b")
    task = None

    # Load skills from skills_dir (needed by both paths for _build_agent_config)
    disk_skills: dict[str, dict[str, str]] = {}
    if sandstorm_config.get("skills_dir"):
        disk_skills.update(_load_skills_dir(sandstorm_config["skills_dir"]))

    agent_config, merged_skills = _build_agent_config(request, sandstorm_config, disk_skills)
    has_skills = agent_config["has_skills"]
    timeout = agent_config["timeout"]

    # Track input file names to exclude from file extraction later
    input_file_names: set[str] = set()
    if request.files:
        input_file_names.update(request.files.keys())
    if binary_files:
        input_file_names.update(binary_files.keys())

    if sandbox_id:
        # connect() auto-resumes a paused sandbox; callers handle NotFoundException.
        logger.info("[%s] Reconnecting to sandbox %s", request_id, sandbox_id)
        sbx = await AsyncSandbox.connect(sandbox_id, api_key=request.e2b_api_key)
        await sbx.set_timeout(timeout)
        sandbox_started()

        # Upload extra skills that aren't already in the sandbox
        extra_skills_to_upload = {k: v for k, v in merged_skills.items() if k not in disk_skills}
        if extra_skills_to_upload:
            await _upload_skills(sbx, extra_skills_to_upload, request_id)

        # Upload user files if provided
        if request.files:
            await _upload_files(sbx, request.files, request_id)
        if binary_files:
            logger.info("[%s] Uploading %d binary files", request_id, len(binary_files))
            await sbx.files.write_files(
                [
                    {"path": f"/home/user/{path}", "data": data}
                    for path, data in binary_files.items()
                ]
            )

        # Write new agent_config with the new prompt
        await sbx.files.write_files(
            [
                {
                    "path": "/opt/agent-runner/agent_config.json",
                    "data": json.dumps(agent_config),
                },
            ]
        )
    else:
        # --- Normal create path ---
        # Build sandbox env vars: API key + any provider env vars from .env
        sandbox_envs: dict[str, str] = {}
        if request.anthropic_api_key:
            sandbox_envs["ANTHROPIC_API_KEY"] = request.anthropic_api_key
        for key in _PROVIDER_ENV_KEYS:
            val = os.environ.get(key)
            if val:
                sandbox_envs[key] = val

        # Per-request OpenRouter key overrides env var
        if request.openrouter_api_key:
            sandbox_envs["ANTHROPIC_AUTH_TOKEN"] = request.openrouter_api_key

        # When using a custom base URL with auth token (e.g. OpenRouter), the SDK
        # must NOT receive a real ANTHROPIC_API_KEY — otherwise it validates model
        # names against Anthropic's API and rejects non-Claude models.
        if sandbox_envs.get("ANTHROPIC_BASE_URL") and sandbox_envs.get("ANTHROPIC_AUTH_TOKEN"):
            sandbox_envs["ANTHROPIC_API_KEY"] = ""

        # Eagerly read GCP credentials (TOCTOU fix: read now, upload later)
        gcp_creds_content = _read_gcp_credentials()
        if gcp_creds_content:
            sandbox_envs["GOOGLE_APPLICATION_CREDENTIALS"] = _GCP_CREDENTIALS_SANDBOX_PATH

        sbx = await _create_sandbox(
            request.e2b_api_key,
            timeout,
            sandbox_envs,
            request_id,
            provider=provider,
            floo_api_key=request.floo_api_key,
            keep_alive=keep_alive,
        )
        if sandbox_id_out is not None:
            sandbox_id_out.append(sbx.sandbox_id)

    try:
        if not sandbox_id:
            # Full setup only needed for fresh sandboxes
            # Build Claude Agent SDK settings
            settings: dict = {
                "permissions": {"allow": [], "deny": []},
            }
            if not has_skills:
                settings["env"] = {"CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1"}

            # Create all needed directories in a single command
            dirs = ["/home/user/.claude"]
            if gcp_creds_content:
                dirs.append(posixpath.dirname(_GCP_CREDENTIALS_SANDBOX_PATH))
            await sbx.commands.run(
                " && ".join(f"mkdir -p {shlex.quote(d)}" for d in dirs),
                timeout=5,
            )

            # Upload skills (batch mkdir + batch write)
            # When template_skills is set, disk skills are already baked into the
            # sandbox image — only upload extra skills that aren't in the template.
            skills_to_upload = merged_skills
            if sandstorm_config.get("template_skills"):
                skills_to_upload = {k: v for k, v in merged_skills.items() if k not in disk_skills}
            if skills_to_upload:
                await _upload_skills(sbx, skills_to_upload, request_id)

            # Upload user files (batch write)
            if request.files:
                await _upload_files(sbx, request.files, request_id)
            if binary_files:
                logger.info("[%s] Uploading %d binary files", request_id, len(binary_files))
                await sbx.files.write_files(
                    [
                        {"path": f"/home/user/{path}", "data": data}
                        for path, data in binary_files.items()
                    ]
                )

            # Batch-write all infrastructure files in a single API call
            if gcp_creds_content:
                logger.info("[%s] Uploading GCP credentials to sandbox", request_id)
            await sbx.files.write_files(
                [
                    {
                        "path": "/home/user/.claude/settings.json",
                        "data": json.dumps(settings, indent=2),
                    },
                    {"path": "/opt/agent-runner/runner.mjs", "data": _RUNNER_SCRIPT},
                    {
                        "path": "/opt/agent-runner/agent_config.json",
                        "data": json.dumps(agent_config),
                    },
                    *(
                        [{"path": _GCP_CREDENTIALS_SANDBOX_PATH, "data": gcp_creds_content}]
                        if gcp_creds_content
                        else []
                    ),
                ]
            )

        extraction_marker = None
        try:
            extraction_marker = await _create_extraction_marker(sbx, request_id)
        except Exception:
            logger.warning("[%s] Failed to create extraction marker", request_id, exc_info=True)

        # Run the SDK query() via the runner script
        logger.info(
            "[%s] Starting agent (model=%s, max_turns=%s)",
            request_id,
            agent_config.get("model"),
            agent_config.get("max_turns"),
        )

        def _on_stdout(data):
            _enqueue(_to_str(data))

        def _on_stderr(data):
            text = _to_str(data).strip()
            if text:
                _enqueue(json.dumps({"type": "stderr", "data": text}))

        async def run_command():
            try:
                await sbx.commands.run(
                    "node /opt/agent-runner/runner.mjs",
                    timeout=_RUNNER_TIMEOUT,
                    on_stdout=_on_stdout,
                    on_stderr=_on_stderr,
                )
            finally:
                await queue.put(None)

        agent_start = time.monotonic()
        with get_tracer().start_as_current_span(
            "agent.execute",
            attributes={
                "sandstorm.model": agent_config.get("model") or "",
                "sandstorm.sandbox_id": sbx.sandbox_id,
                "sandstorm.has_skills": has_skills,
            },
        ):
            task = asyncio.create_task(run_command())

            # Yield messages from queue until the process ends or the run
            # is cancelled. is_cancelled() is an O(1) dict check; cancellation
            # breaks the loop and the finally block tears the sandbox down.
            while True:
                line = await queue.get()
                if line is None:
                    break
                line = line.strip()
                if line:
                    yield line
                if is_cancelled(request_id):
                    logger.info("[%s] Cancellation received — stopping stream", request_id)
                    yield json.dumps({"type": "error", "error": "cancelled by user"})
                    break

            record_agent_execution(
                time.monotonic() - agent_start,
                model=agent_config.get("model"),
            )

        # Extract files created by the agent (sandbox still alive)
        if extraction_marker is not None:
            try:
                generated = await _extract_generated_files(
                    sbx,
                    input_file_names,
                    request_id,
                    extraction_marker,
                )
                for file_event in generated:
                    yield file_event
            except Exception:
                logger.warning("[%s] File extraction failed", request_id, exc_info=True)

    finally:
        sandbox_stopped()
        if keep_alive:
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
            elif task is not None:
                try:
                    task.result()
                except Exception:
                    logger.warning("[%s] Task exception suppressed", request_id, exc_info=True)
            # Pause preserves filesystem + running processes and stops billing
            # for compute. connect() on the next message auto-resumes. If pause
            # fails, fall back to kill() so we never orphan a billable sandbox.
            try:
                await sbx.pause()
                logger.info("[%s] Paused sandbox %s", request_id, sbx.sandbox_id)
            except Exception:
                logger.error(
                    "[%s] Failed to pause sandbox %s — killing instead to avoid "
                    "orphaning a billable sandbox",
                    request_id,
                    sbx.sandbox_id,
                    exc_info=True,
                )
                with contextlib.suppress(Exception):
                    await sbx.kill()
        else:
            await _cleanup(task, sbx, request_id)
