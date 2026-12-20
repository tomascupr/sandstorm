"""Preview a fictional Slack decision using the packaged company-agent example."""

import json
import re
import textwrap
from pathlib import Path

import click


def _example_directory() -> Path:
    package = Path(__file__).resolve().parent
    example = package / "company-agent"
    if not example.is_dir() and package.parent.name == "src":
        # Editable installs read the same two public files that Hatch includes in wheels.
        example = package.parent.parent / "examples" / "company-agent"
    return example


@click.command()
@click.option("--prompt", "prompt_only", is_flag=True, help="Print only the rendered prompt.")
def demo(prompt_only: bool) -> None:
    """Preview a Slack decision and rollout request offline."""
    from .brain_extract import local_candidate
    from .triggers import load_triggers, render_prompt

    directory = _example_directory()
    try:
        config = json.loads((directory / "sandstorm.json").read_text(encoding="utf-8"))
        event = json.loads((directory / "decision.json").read_text(encoding="utf-8"))
        (trigger,) = load_triggers(config)
        prompt = render_prompt(trigger.prompt, **event)
        text = event["message"]["text"]
        allowed_tools = ", ".join(config["allowed_tools"])
        candidate = local_candidate(text)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise click.ClickException(
            "Cannot load the bundled rollout example. Reinstall Sandstorm or restore "
            "examples/company-agent in the source checkout."
        ) from exc
    if prompt_only:
        click.echo(prompt)
        return

    click.echo("Sandstorm  /  Offline demo  /  Fictional Slack conversation\n")
    click.secho("1. A team shares a decision in Slack", bold=True)
    display = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2 (\1)", text)
    click.echo(textwrap.fill(display, width=76))
    if candidate:
        click.secho("\n2. The company brain recognizes a " + candidate.kind, bold=True)
        click.echo("Topics    " + ", ".join(candidate.tags.split()))
        click.echo("A live answer would check the original message and cite it.")
    else:
        click.secho("\n2. The company brain skips this message", bold=True)
    click.secho(f"\n3. A teammate reacts with :{trigger.emoji}:", bold=True)
    click.echo("The agent would draft a rollout plan in the thread.")
    click.echo("Tools     " + allowed_tools)
    click.echo("\nThis preview used no Slack connection, model, tools or sandbox.")
    click.echo("Inspect the exact request with ds demo --prompt.")
    click.echo("Run ds init to set up a project or ds slack setup to connect Slack.")
