"""Execute, replay and cancel runs from the command line."""

import asyncio
import json
import logging
import math
import os
import secrets
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import click
from e2b import AuthenticationException, SandboxException
from pydantic import ValidationError

from . import _LOG_DATEFMT, _LOG_FORMAT
from .config import load_project_dotenv as load_dotenv
from .models import QueryRequest
from .outcome import RunOutcome


def configure_logging() -> None:
    """Keep diagnostics separate from machine-readable command output."""
    logging.basicConfig(
        level=logging.INFO,
        format=_LOG_FORMAT,
        datefmt=_LOG_DATEFMT,
        stream=sys.stderr,
    )


def _cli_request(**kwargs) -> QueryRequest:
    """Keep prompts, file contents and provider keys out of validation errors."""
    try:
        return QueryRequest(**kwargs)
    except ValidationError as exc:
        errors = exc.errors(include_input=False, include_url=False)
        messages = []
        for error in errors:
            path = ".".join(map(str, error["loc"]))
            messages.append(f"{path}: {error['msg']}" if path else error["msg"])
        raise click.ClickException("\n".join(messages)) from exc


def _print_event(event: dict) -> bool:
    """Render a human-facing event, keeping status messages on stderr."""
    event_type = event.get("type")
    printed_text = False

    if event_type == "assistant":
        message = event.get("message", {})
        for block in message.get("content", []):
            if block.get("type") == "text":
                click.echo(block["text"], nl=False)
                printed_text |= bool(block["text"])
            elif block.get("type") == "tool_use":
                click.echo(f"[tool: {block.get('name', 'unknown')}]", nl=False, err=True)

    elif event_type == "result":
        subtype = event.get("subtype", "unknown")
        num_turns = event.get("num_turns", "?")
        cost = event.get("total_cost_usd")
        if cost is None:
            cost = event.get("cost_usd")
        cost_str = f"${cost:.4f}" if cost is not None else "n/a"
        click.echo(
            f"\n--- Result: {subtype} | turns: {num_turns} | cost: {cost_str} ---",
            err=True,
        )
        structured_output = event.get("structured_output")
        if structured_output is not None:
            click.echo(json.dumps(structured_output, indent=2))

    return printed_text


def _run_cli_agent(request: QueryRequest, request_id: str, *, json_output: bool) -> RunOutcome:
    """Run once and report success only after the stream and cleanup finish."""
    from .sandbox import run_agent_in_sandbox

    outcome = RunOutcome(model=request.model)

    async def _run() -> None:
        result = None
        printed_text = False
        async for line in run_agent_in_sandbox(request, request_id):
            previous_error = outcome.error
            event = outcome.consume(line)
            if json_output:
                click.echo(line)
            if event.get("type") == "result" and not previous_error:
                result = event
            elif not json_output and not outcome.error:
                printed_text |= _print_event(event)

        if error := outcome.terminal_error:
            if result and isinstance(result.get("errors"), list):
                details = [item for item in result["errors"] if isinstance(item, str)]
                if details:
                    error += "\n" + "\n".join(details)
            raise click.ClickException(error)
        if result and not json_output:
            text = result.get("result")
            if text and not printed_text and result.get("structured_output") is None:
                click.echo(text)
            _print_event(result)

    try:
        asyncio.run(_run())
    except KeyboardInterrupt as exc:
        click.echo("Interrupted.", err=True)
        raise SystemExit(130) from exc
    except (ValueError, RuntimeError, SandboxException, AuthenticationException) as exc:
        raise click.ClickException(outcome.error or str(exc)) from exc
    except click.ClickException:
        raise
    except Exception as exc:
        raise click.ClickException(outcome.error or "Agent execution interrupted") from exc
    return outcome


@click.command()
@click.argument("prompt")
@click.option("--model", "-m", default=None, help="Model to use.")
@click.option("--max-turns", default=None, type=int, help="Maximum agent turns.")
@click.option(
    "--timeout",
    "-t",
    type=click.IntRange(5, 3600),
    help="Sandbox timeout in seconds. Defaults to sandstorm.json or 300.",
)
@click.option("--json-output", is_flag=True, help="Output raw JSON lines.")
@click.option(
    "--anthropic-api-key",
    default=None,
    help="Anthropic API key [env: ANTHROPIC_API_KEY].",
)
@click.option(
    "--e2b-api-key",
    default=None,
    help="E2B API key [env: E2B_API_KEY].",
)
@click.option(
    "--openrouter-api-key",
    default=None,
    help="OpenRouter API key [env: OPENROUTER_API_KEY].",
)
@click.option(
    "--file",
    "-f",
    "file_paths",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, resolve_path=True),
    help="File to upload to the sandbox (repeatable).",
)
def query(
    prompt: str,
    model: str | None,
    max_turns: int | None,
    timeout: int | None,
    json_output: bool,
    anthropic_api_key: str | None,
    e2b_api_key: str | None,
    openrouter_api_key: str | None,
    file_paths: tuple[str, ...],
) -> None:
    """Run a one-off agent query in a sandbox."""
    load_dotenv()

    configure_logging()

    files: dict[str, str] | None = None
    if file_paths:
        files = {}
        cwd = Path.cwd()
        # Match QueryRequest.validate_file_paths: 10 MB per file and 20 files
        # total. Guarding here avoids a p.read_text() OOM on huge files before
        # Pydantic's validator would reject the request.
        _CLI_MAX_FILE_BYTES = 10 * 1024 * 1024
        _CLI_MAX_FILE_COUNT = 20
        if len(file_paths) > _CLI_MAX_FILE_COUNT:
            click.echo(
                f"Error: too many files ({len(file_paths)}, max {_CLI_MAX_FILE_COUNT})",
                err=True,
            )
            raise SystemExit(1)
        for fp in file_paths:
            p = Path(fp)
            try:
                size = p.stat().st_size
            except OSError as exc:
                click.echo(f"Error: cannot stat {p}: {exc}", err=True)
                raise SystemExit(1) from exc
            if size > _CLI_MAX_FILE_BYTES:
                click.echo(
                    f"Error: {p.name} is {size:,} bytes (max {_CLI_MAX_FILE_BYTES:,})",
                    err=True,
                )
                raise SystemExit(1)
            try:
                rel_path = p.relative_to(cwd)
            except ValueError:
                rel_path = Path(p.name)
            key = str(rel_path)
            try:
                files[key] = p.read_text()
            except UnicodeDecodeError as exc:
                click.echo(f"Error: {key} is not a text file", err=True)
                raise SystemExit(1) from exc

    request = _cli_request(
        prompt=prompt,
        model=model,
        max_turns=max_turns,
        timeout=timeout,
        files=files,
        anthropic_api_key=anthropic_api_key,
        e2b_api_key=e2b_api_key,
        openrouter_api_key=openrouter_api_key,
    )
    _run_cli_agent(request, "cli", json_output=json_output)


def _replay_tools(requested: str | None, snapshot: dict, *, slack: bool) -> list[str]:
    """Replays never automatically repeat tool calls or inherit a Slack approval."""
    from .config import load_sandstorm_config

    tools = [name.strip() for name in (requested or "").split(",") if name.strip()]
    if not tools:
        return []
    if slack:
        raise click.ClickException("Slack replays are prompt-only. Omit --allowed-tools.")
    project = load_sandstorm_config() or {}
    for source in (snapshot, project):
        allowed = source.get("allowed_tools")
        if allowed is not None and (
            not isinstance(allowed, list) or any(tool not in allowed for tool in tools)
        ):
            raise click.ClickException(
                "Each requested tool must match the saved and current project rules when set."
            )
    return tools


@click.command()
@click.argument("run_id")
@click.option("--model", "-m", default=None, help="Override the model used for the replay.")
@click.option("--budget", type=float, help="Positive SDK budget in USD, excluding sandbox costs.")
@click.option(
    "--allowed-tools",
    default=None,
    help="Opt into exact tools (e.g. Read,Glob). Replays default to no tools.",
)
@click.option(
    "--output",
    "-o",
    type=click.Path(dir_okay=False, resolve_path=True),
    default=None,
    help="Write the successful replay's Markdown report to this file. Defaults to stderr.",
)
@click.option("--json-output", is_flag=True, help="Stream raw JSON events to stdout.")
@click.option("--anthropic-api-key", default=None, help="Anthropic API key.")
@click.option("--e2b-api-key", default=None, help="E2B API key.")
@click.option("--openrouter-api-key", default=None, help="OpenRouter API key.")
def replay(
    run_id: str,
    model: str | None,
    budget: float | None,
    allowed_tools: str | None,
    output: str | None,
    json_output: bool,
    anthropic_api_key: str | None,
    e2b_api_key: str | None,
    openrouter_api_key: str | None,
) -> None:
    """Run a stored prompt in a fresh sandbox using current credentials.

    The original transcript stays in the original sandbox. Explicitly enabling
    tools can repeat actions. Slack replays use only the requester's prompt
    and cannot use tools or attachments.
    """
    load_dotenv()
    configure_logging()

    from .store import run_store

    original = run_store.get(run_id)
    if original is None:
        raise click.ClickException(f"run_id {run_id!r} not found in run store")
    if original.status == "running":
        raise click.ClickException("Wait until the original run has finished.")
    # The display prompt is truncated at 100 characters and may omit constraints.
    if not original.raw_prompt.strip():
        raise click.ClickException("This run has no saved full prompt to replay.")
    if budget is not None and (not math.isfinite(budget) or budget <= 0):
        raise click.BadParameter("Use a positive, finite USD amount.", param_hint="--budget")

    snapshot = original.config_snapshot or {}
    slack = original.thread_ts is not None
    if slack and ("files" in snapshot or original.raw_prompt.startswith("Thread context:\n")):
        raise click.ClickException(
            "This legacy Slack record may include thread history. Run a new prompt instead."
        )
    tools = _replay_tools(allowed_tools, snapshot, slack=slack)
    mcp_servers = [tool.split("__", 2)[1] for tool in tools if tool.startswith("mcp__")]

    request = _cli_request(
        prompt=original.raw_prompt,
        model=model or snapshot.get("model") or original.model,
        max_turns=snapshot.get("max_turns"),
        timeout=snapshot.get("timeout"),
        files=None if slack else snapshot.get("files"),
        output_format={} if slack else None,
        allowed_tools=tools,
        allowed_mcp_servers=mcp_servers,
        allowed_skills=None if "Skill" in tools else [],
        allowed_agents=None if {"Agent", "Task"}.intersection(tools) else [],
        anthropic_api_key=anthropic_api_key,
        e2b_api_key=e2b_api_key,
        openrouter_api_key=openrouter_api_key,
        max_budget_usd=budget,
    )
    request._memory_scopes = frozenset()

    replay_id = f"replay-{secrets.token_hex(3)}"
    click.echo(
        f"Replaying {run_id} as {replay_id} in a fresh sandbox "
        f"(model={request.model or 'default'}, tools={','.join(tools) or 'none'}).",
        err=True,
    )
    if slack:
        click.echo(
            "Slack prompt only. Thread history, attachments, memory and approvals are excluded.",
            err=True,
        )
    elif original.files_count > len(request.files or {}):
        click.echo("Warning: some original attachments were not saved.", err=True)

    outcome = _run_cli_agent(request, replay_id, json_output=json_output)
    report_lines = _format_replay_report(
        original=original,
        replay_id=replay_id,
        replay_cost=outcome.cost_usd,
        replay_turns=outcome.num_turns,
        replay_duration=time.monotonic() - outcome.started,
        replay_model=outcome.model,
        budget=budget,
    )
    report = "\n".join(report_lines)
    if output:
        try:
            Path(output).write_text(report + "\n", encoding="utf-8")
        except OSError as exc:
            raise click.ClickException(
                f"Replay completed, but the report could not be saved to {output}: {exc}"
            ) from exc
        click.echo(f"\nReport written to {output}", err=True)
    else:
        click.echo("\n" + report, err=True)


@click.command()
@click.argument("run_id")
@click.option(
    "--server",
    default="http://localhost:8000",
    show_default=True,
    help="Sandstorm server URL.",
)
@click.option(
    "--api-key",
    default=None,
    help="Sandstorm API token [env: SANDSTORM_API_KEY].",
)
def cancel(run_id: str, server: str, api_key: str | None) -> None:
    """Cancel an in-flight run by id.

    Posts to `<server>/runs/<run_id>/cancel`. Returns non-zero when the run
    id is unknown (404) or already finished (409).
    """
    load_dotenv()
    token = api_key or os.environ.get("SANDSTORM_API_KEY", "")
    url = server.rstrip("/") + f"/runs/{run_id}/cancel"
    req = urllib.request.Request(url, method="POST", data=b"")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            click.echo(resp.read().decode())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace") if exc.fp else ""
        click.echo(f"Error: HTTP {exc.code}: {detail}", err=True)
        raise SystemExit(1) from exc
    except urllib.error.URLError as exc:
        click.echo(f"Error: {exc.reason}", err=True)
        raise SystemExit(1) from exc


def _format_replay_report(
    *,
    original,
    replay_id: str,
    replay_cost: float | None,
    replay_turns: int | None,
    replay_duration: float,
    replay_model: str | None,
    budget: float | None,
) -> list[str]:
    """Build a Markdown table without treating missing metrics as zero."""

    def _delta(new: float | None, old: float | None) -> str:
        if old is None or new is None:
            return "n/a"
        diff = new - old
        pct = f" ({diff / old:+.1%})" if old else ""
        arrow = "↓" if diff < 0 else ("↑" if diff > 0 else "→")
        return f"{arrow} {diff:+.4f}{pct}"

    cost = f"{replay_cost:.4f}" if replay_cost is not None else "n/a"
    lines = [
        f"# Replay report: {original.id} → {replay_id}",
        "",
        "| Metric | Original | Replay | Δ |",
        "| --- | --- | --- | --- |",
        f"| Model | {original.model or 'default'} | {replay_model or 'default'} | n/a |",
        f"| Cost (USD) | {original.cost_usd if original.cost_usd is not None else 'n/a'} | "
        f"{cost} | {_delta(replay_cost, original.cost_usd)} |",
        f"| Turns | {original.num_turns if original.num_turns is not None else 'n/a'} | "
        f"{replay_turns if replay_turns is not None else 'n/a'} | "
        f"{_delta(replay_turns, original.num_turns)} |",
        f"| Duration (s) | "
        f"{original.duration_secs if original.duration_secs is not None else 'n/a'} | "
        f"{replay_duration:.1f} | {_delta(replay_duration, original.duration_secs)} |",
    ]
    if budget is not None:
        lines.append(f"| SDK budget | n/a | USD {budget:g} | n/a |")
    lines.append("")
    lines.append("> Replayed the saved prompt in a fresh sandbox.")
    return lines
