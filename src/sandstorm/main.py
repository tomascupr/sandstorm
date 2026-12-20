import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import urllib.request
import uuid
from contextlib import asynccontextmanager
from importlib.util import find_spec
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse

from . import _LOG_DATEFMT, _LOG_FORMAT, __version__, cancellation, telemetry
from .auth import load_api_keys, verify_api_token
from .config import load_project_dotenv as load_dotenv
from .config import load_sandstorm_config
from .e2b_api import webhook_request
from .memory import memory_store
from .models import MAX_INPUT_FILES, MAX_TEXT_BYTES, QueryRequest
from .outcome import RunOutcome
from .sandbox import run_agent_in_sandbox
from .slack_routes import router as slack_router
from .store import build_config_snapshot, run_store
from .telemetry import (
    get_tracer,
    record_error,
    record_request,
    record_request_duration,
    record_webhook_event,
    set_span_error,
)

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format=_LOG_FORMAT,
    datefmt=_LOG_DATEFMT,
)
logger = logging.getLogger(__name__)

_WEBHOOK_SECRET = os.environ.get("SANDSTORM_WEBHOOK_SECRET", "")


def _auto_register_webhook() -> str | None:
    """Register an E2B lifecycle webhook from sandstorm.json config.

    Returns the webhook ID on success, None if skipped or on failure.
    """
    global _WEBHOOK_SECRET

    config = load_sandstorm_config()
    webhook_url = config.get("webhook_url") if config else None
    api_key = os.environ.get("E2B_API_KEY", "")

    if not webhook_url or not api_key:
        return None

    # Auto-append /webhooks/e2b if not already present
    if not webhook_url.rstrip("/").endswith("/webhooks/e2b"):
        webhook_url = webhook_url.rstrip("/") + "/webhooks/e2b"

    # Resolve or generate webhook secret
    secret = os.environ.get("SANDSTORM_WEBHOOK_SECRET", "")
    if not secret:
        secret = secrets.token_hex(32)
        _WEBHOOK_SECRET = secret
        logger.info("Auto-generated webhook secret (set SANDSTORM_WEBHOOK_SECRET to persist)")

    payload: dict = {
        "name": "sandstorm-auto",
        "url": webhook_url,
        "enabled": True,
        "signatureSecret": secret,
        "events": [
            "sandbox.lifecycle.created",
            "sandbox.lifecycle.updated",
            "sandbox.lifecycle.killed",
        ],
    }

    try:
        result = webhook_request("POST", "", api_key, payload)
        webhook_id = result.get("id") if isinstance(result, dict) else None
        logger.info("Auto-registered E2B webhook: id=%s url=%s", webhook_id, webhook_url)
        return webhook_id
    except Exception:
        logger.warning("Failed to auto-register E2B webhook", exc_info=True)
        return None


_TRIGGER_TASKS: set[asyncio.Task] = set()


def _spawn_trigger_task(coro) -> asyncio.Task:
    """Fire-and-forget a trigger coroutine, keeping a strong reference.

    asyncio only holds weak references to tasks, so without a pinning set a
    long agent run could be garbage-collected mid-flight. The done-callback
    removes the task on completion so the set doesn't grow unbounded.
    """
    task = asyncio.create_task(coro)
    _TRIGGER_TASKS.add(task)
    task.add_done_callback(_TRIGGER_TASKS.discard)
    return task


async def _setup_triggers(app: FastAPI):
    """Load triggers from sandstorm.json, mount webhook routes, start cron."""
    from .triggers import (
        TriggerDefinition,
        load_triggers,
        render_prompt,
        resolve_webhook_secret,
        start_cron_scheduler,
        verify_webhook_secret,
    )

    config = load_sandstorm_config()
    if config is None:
        return None
    try:
        triggers = load_triggers(config)
    except ValueError as exc:
        logger.error("Invalid triggers in sandstorm.json: %s", exc)
        return None
    if not triggers:
        return None

    async def _fire_trigger(trigger: TriggerDefinition, *, rendered: str | None = None) -> None:
        prompt = rendered if rendered is not None else trigger.prompt
        req_id = f"trigger-{trigger.name}-{uuid.uuid4().hex[:6]}"
        try:
            request = QueryRequest(
                prompt=prompt,
                model=None,
                max_turns=None,
                timeout=None,
                files=None,
                output_format={},
                team_id="__trigger__",
                user_id=trigger.name,
                anthropic_api_key=None,
                e2b_api_key=None,
                openrouter_api_key=None,
            )
        except ValueError:
            # Validation errors can include the full request, including the payload.
            logger.error(
                "[%s] trigger %s: invalid prompt or provider settings", req_id, trigger.name
            )
            return
        run_store.create(
            id=req_id,
            prompt=prompt,
            model=None,
            team_id="__trigger__",
            user_id=trigger.name,
            raw_prompt=prompt,
        )
        cancellation.register_run(req_id)
        outcome = RunOutcome()
        try:
            async for line in run_agent_in_sandbox(request, req_id):
                outcome.consume(line)
        except Exception:
            logger.exception("[%s] trigger %s failed", req_id, trigger.name)
            outcome.error = "trigger execution failed"
        finally:
            outcome.finish(run_store, req_id)
            cancellation.unregister_run(req_id)

    for trigger in triggers:
        if trigger.type != "webhook":
            continue

        try:
            secret = resolve_webhook_secret(trigger.secret)
        except ValueError as exc:
            logger.error("Webhook trigger %r disabled: %s", trigger.name, exc)
            continue

        def _make_handler(t: TriggerDefinition, expected_secret: str | None):
            async def _handler(request: Request) -> JSONResponse:
                header = request.headers.get("x-sandstorm-trigger-secret")
                if not verify_webhook_secret(expected_secret, header):
                    return JSONResponse({"error": "invalid trigger secret"}, status_code=401)
                try:
                    body = await request.json()
                except Exception:
                    # Malformed / non-JSON payloads don't silently become {}:
                    # the prompt template likely expects {{body.*}} and we'd
                    # fire the agent with mostly-empty context, which is
                    # surprising. Return 400 so the caller fixes the request.
                    return JSONResponse({"error": "invalid JSON body"}, status_code=400)
                rendered = render_prompt(
                    t.prompt,
                    body=body if isinstance(body, dict) else {"raw": body},
                    headers=dict(request.headers),
                )
                _spawn_trigger_task(_fire_trigger(t, rendered=rendered))
                return JSONResponse({"status": "accepted", "trigger": t.name}, status_code=202)

            return _handler

        app.add_api_route(
            trigger.path or "",
            _make_handler(trigger, secret),
            methods=["POST"],
            name=f"trigger_{trigger.name}",
            summary=f"Sandstorm trigger: {trigger.name}",
        )
        logger.info("Mounted webhook trigger %s at %s", trigger.name, trigger.path)

    async def _fire_cron(t: TriggerDefinition) -> None:
        # Fire-and-forget so the cron scheduler's own loop doesn't block on
        # the agent run — two co-scheduled triggers must fire together, not
        # serialise behind a 5-minute agent on a 2-minute cron.
        _spawn_trigger_task(_fire_trigger(t, rendered=None))

    return await start_cron_scheduler(triggers, _fire_cron)


def _auto_deregister_webhook(webhook_id: str | None) -> None:
    """Deregister the auto-registered E2B webhook (best-effort cleanup)."""
    if webhook_id is None:
        return
    try:
        api_key = os.environ.get("E2B_API_KEY", "")
        webhook_request("DELETE", f"/{webhook_id}", api_key)
        logger.info("Deregistered E2B webhook: id=%s", webhook_id)
    except Exception:
        logger.warning("Failed to deregister E2B webhook id=%s", webhook_id, exc_info=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        load_api_keys()
    except ValueError as e:
        logger.critical("Authentication validation failed: %s", e)
        raise
    if not _WEBHOOK_SECRET:
        logger.warning(
            "SANDSTORM_WEBHOOK_SECRET not set — webhook signature verification disabled"
        )
    webhook_id = _auto_register_webhook()
    scheduler_task = await _setup_triggers(app)
    yield
    if scheduler_task is not None:
        scheduler_task.cancel()
    _auto_deregister_webhook(webhook_id)


app = FastAPI(
    title="Sandstorm",
    description=(
        "Run the Sandstorm company agent in an isolated E2B sandbox, stream results "
        "over SSE, and inspect or stop work. Connect Slack for cited company knowledge."
    ),
    version=__version__,
    lifespan=lifespan,
)
telemetry.init(app)

cors_origins = [o.strip() for o in os.environ.get("CORS_ORIGINS", "*").split(",")]

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

app.include_router(slack_router)

if find_spec("ag_ui") is not None:
    from .ag_ui import router as ag_ui_router

    app.include_router(ag_ui_router)


_PACKAGE = Path(__file__).parent
_DASHBOARD_HTML = (_PACKAGE / "dashboard.html").read_text(encoding="utf-8")
app.mount("/static", StaticFiles(directory=_PACKAGE / "static"), name="static")
app.mount("/assets", StaticFiles(directory=_PACKAGE / "assets"), name="assets")


class ValidationIssue(BaseModel):
    loc: list[str | int]
    msg: str
    type: str


class InvalidRequest(BaseModel):
    detail: list[ValidationIssue]


_VALIDATION_RESPONSE: dict[int | str, dict] = {
    422: {"model": InvalidRequest, "description": "Invalid request fields"}
}


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """Keep useful field locations without echoing credentials or request contents."""
    issues = []
    for error in exc.errors():
        loc, message, kind = error["loc"], error["msg"], error["type"]
        # Dictionary keys are user data too. Our custom validators can include
        # filenames or skill and agent names in their local error messages.
        if (
            len(loc) > 1
            and loc[0] == "body"
            and loc[1] in {"files", "extra_agents", "extra_skills"}
        ):
            loc = loc[:2]
            if kind == "value_error":
                if loc[1] == "files":
                    message = (
                        f"Use distinct relative paths for up to {MAX_INPUT_FILES} files "
                        f"and {MAX_TEXT_BYTES:,} bytes of UTF-8 text combined."
                    )
                else:
                    message = "Use only ASCII letters, numbers, underscores and hyphens in names."
        issues.append(ValidationIssue(loc=loc, msg=message, type=kind))
    return JSONResponse(InvalidRequest(detail=issues).model_dump(), status_code=422)


@app.get("/", summary="Dashboard", description="Runs dashboard UI.", response_class=HTMLResponse)
async def dashboard():
    return HTMLResponse(
        _DASHBOARD_HTML,
        headers={
            "Content-Security-Policy": (
                "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
                "form-action 'none'; object-src 'none'"
            ),
            "Referrer-Policy": "no-referrer",
            "Cache-Control": "no-store",
        },
    )


@app.get(
    "/runs",
    responses=_VALIDATION_RESPONSE,
    dependencies=[Depends(verify_api_token)],
    summary="List runs",
    description="Returns recent agent runs, newest first.",
)
async def list_runs(
    response: Response,
    limit: int = Query(50, ge=1, le=1000),
    view: Literal["full", "summary"] = "full",
):
    response.headers["Cache-Control"] = "no-store"
    return run_store.list(limit=limit, summary=view == "summary")


@app.get(
    "/health",
    responses=_VALIDATION_RESPONSE,
    summary="Health check",
    description="Returns 200 if the server is running.",
)
async def health(deep: bool = Query(False, description="Run deep health checks")):
    result: dict = {"status": "ok", "version": __version__}
    if not deep:
        return result

    # Check configured API keys
    result["checks"] = {}
    result["checks"]["anthropic_api_key"] = bool(os.environ.get("ANTHROPIC_API_KEY"))
    result["checks"]["e2b_api_key"] = bool(os.environ.get("E2B_API_KEY"))

    def check_e2b() -> None:
        with urllib.request.urlopen("https://api.e2b.dev/health", timeout=5):
            pass

    try:
        await asyncio.to_thread(check_e2b)
        result["checks"]["e2b_api"] = True
    except Exception:
        result["checks"]["e2b_api"] = False
        result["status"] = "degraded"

    return result


@app.post(
    "/webhooks/e2b",
    summary="E2B webhook receiver",
    description=(
        "Receives E2B sandbox lifecycle events (created, updated, killed) for logging"
        " and diagnostics. Verifies HMAC signature when SANDSTORM_WEBHOOK_SECRET is set."
    ),
)
async def e2b_webhook(request: Request):
    """Receive E2B sandbox lifecycle events for logging and diagnostics."""
    body = await request.body()

    with get_tracer().start_as_current_span("webhook.e2b") as span:
        # Verify HMAC signature when a secret is configured
        if _WEBHOOK_SECRET:
            raw_signature = request.headers.get("e2b-signature", "")
            # Strip optional "sha256=" prefix (common webhook convention)
            signature = raw_signature.removeprefix("sha256=")
            expected = hmac.new(_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                logger.warning("E2B webhook: invalid signature — rejecting")
                sig_err = ValueError("invalid webhook signature")
                set_span_error(span, sig_err)
                record_error(error_type="webhook_signature")
                return JSONResponse({"error": "invalid signature"}, status_code=401)

        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            set_span_error(span, exc)
            record_error(error_type="webhook_json")
            return JSONResponse({"error": "invalid JSON"}, status_code=400)

        event_type = payload.get("type", "unknown")
        sandbox_id = payload.get("sandboxId", "unknown")
        metadata = (payload.get("eventData") or {}).get("sandbox_metadata") or {}
        request_id = metadata.get("request_id", "unknown")

        span.set_attribute("sandstorm.webhook.event_type", event_type)
        span.set_attribute("sandstorm.sandbox_id", sandbox_id)
        span.set_attribute("sandstorm.request_id", request_id)

        logger.info(
            "[%s] E2B lifecycle event: %s sandbox=%s",
            request_id,
            event_type,
            sandbox_id,
        )

        record_webhook_event(event_type=event_type)
        return {"status": "ok"}


@app.post(
    "/query",
    dependencies=[Depends(verify_api_token)],
    response_class=EventSourceResponse,
    responses={
        **_VALIDATION_RESPONSE,
        200: {"content": {"text/event-stream": {"schema": {"type": "string"}}}},
        401: {"description": "Missing or rejected bearer token"},
        503: {"description": "Could not save memory before execution"},
    },
    summary="Run agent in sandbox",
    description=(
        "Execute a Claude Agent SDK query in an isolated E2B sandbox."
        " Returns a Server-Sent Events stream of JSON messages"
        " including system, assistant, result, and error events."
    ),
)
async def query(request: QueryRequest):
    req_id = uuid.uuid4().hex[:8]
    logger.info("[%s] Query received (%d characters)", req_id, len(request.prompt))

    if request.remember:
        try:
            memory_store.remember(request.team_id, request.user_id, request.remember)
        except OSError:
            logger.error("[%s] Memory storage unavailable", req_id)
            return JSONResponse(
                {"error": "Could not save memory. The run did not start."}, status_code=503
            )

    async def event_generator():
        start = time.monotonic()
        run_store.create(
            id=req_id,
            prompt=request.prompt,
            model=request.model,
            files_count=len(request.files) if request.files else 0,
            team_id=request.team_id,
            user_id=request.user_id,
            channel_id=request.channel_id,
            raw_prompt=request.prompt,
            config_snapshot=build_config_snapshot(
                {
                    "model": request.model,
                    "max_turns": request.max_turns,
                    "timeout": request.timeout,
                    "allowed_tools": request.allowed_tools,
                    "files": request.files,
                }
            ),
        )
        cancellation.register_run(req_id)
        outcome = RunOutcome(model=request.model)
        with get_tracer().start_as_current_span(
            "query",
            attributes={
                "sandstorm.request_id": req_id,
                "sandstorm.model": request.model or "",
                "sandstorm.timeout": request.timeout or 0,
                "sandstorm.file_count": len(request.files) if request.files else 0,
            },
        ) as span:
            try:
                async for line in run_agent_in_sandbox(request, req_id):
                    outcome.consume(line)
                    yield {"data": line}
                if not outcome.received_result and not outcome.error:
                    outcome.error = outcome.terminal_error
                    yield {
                        "data": json.dumps(
                            {"type": "error", "error": outcome.error, "request_id": req_id}
                        )
                    }
            except asyncio.CancelledError:
                outcome.error = "Client disconnected"
                raise
            except Exception as exc:
                # The E2B command transport may raise a plain Exception even after a result.
                # A partial response is not proof of successful execution or cleanup.
                logger.error("[%s] Query interrupted (%s)", req_id, type(exc).__name__)
                if not outcome.error:
                    outcome.error = "Agent execution interrupted"
                    yield {
                        "data": json.dumps(
                            {"type": "error", "error": outcome.error, "request_id": req_id}
                        )
                    }
            finally:
                outcome.finish(run_store, req_id)
                if outcome.error:
                    set_span_error(span, RuntimeError("Agent execution failed"))
                    record_error(error_type="agent")
                record_request(model=outcome.model, status="error" if outcome.error else "ok")
                record_request_duration(time.monotonic() - start, model=outcome.model)
                cancellation.unregister_run(req_id)

    return EventSourceResponse(event_generator(), ping=30)


@app.post(
    "/runs/{run_id}/cancel",
    responses=_VALIDATION_RESPONSE,
    dependencies=[Depends(verify_api_token)],
    summary="Cancel an in-flight run",
    description=(
        "Signal cancellation to a running agent. Returns 404 when the run_id"
        " is unknown, 409 when the run has already completed."
    ),
)
async def cancel_run(run_id: str):
    run = run_store.get(run_id)
    if run is None:
        return JSONResponse({"error": "unknown run_id"}, status_code=404)
    if run.status != "running":
        return JSONResponse(
            {"error": f"run status is {run.status}, cannot cancel"}, status_code=409
        )
    if cancellation.request_cancellation(run_id):
        return {"status": "cancelling", "run_id": run_id}
    # Run has a "running" status in the store but no active event: fail the
    # record so the operator isn't stuck with a zombie.
    run_store.fail(run_id, "cancelled (stale registration)")
    return JSONResponse({"error": "run had no active cancellation event"}, status_code=409)
