"""Handle local files at the CLI boundary."""

import base64
import os
from contextlib import ExitStack
from pathlib import Path, PureWindowsPath

import click

from .models import MAX_INPUT_FILES, MAX_TEXT_BYTES

output_directory = click.option(
    "--output-dir",
    type=click.Path(file_okay=False, writable=True, resolve_path=True, path_type=Path),
    help="Save generated files under this directory after success. Never overwrite files.",
)


def read_inputs(paths: tuple[Path, ...]) -> dict[str, str] | None:
    """Keep project-relative names and enforce the combined byte limit while reading."""
    if not paths:
        return None
    if len(paths) > MAX_INPUT_FILES:
        raise click.ClickException(f"Too many files ({len(paths)}, max {MAX_INPUT_FILES}).")
    cwd = Path.cwd()
    files = {}
    remaining = MAX_TEXT_BYTES
    for path in paths:
        key = path.relative_to(cwd).as_posix() if path.is_relative_to(cwd) else path.name
        if key in files:
            raise click.ClickException(
                f"Multiple uploads map to {key!r}. Rename one or move both into the project."
            )
        if not path.is_file():
            raise click.ClickException(f"Expected a regular file at {path}.")
        try:
            with path.open("rb") as source:
                data = source.read(remaining + 1)
            if len(data) > remaining:
                raise click.ClickException(
                    f"{key} exceeds the combined upload limit (max {MAX_TEXT_BYTES:,} bytes)."
                )
            remaining -= len(data)
            files[key] = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise click.ClickException(
                f"{key} is not a text file. Use a UTF-8 file or upload it in Slack."
            ) from exc
        except OSError as exc:
            raise click.ClickException(f"Could not read {key}: {exc}") from exc
    return files


def _output_path(root: Path, event: dict) -> Path:
    """Keep generated paths inside the selected directory, including nested outputs."""
    relative = event.get("relative_path", event.get("name"))
    if (
        not isinstance(relative, str)
        or not relative.isprintable()
        or "\\" in relative
        or PureWindowsPath(relative).drive
        or any(not part or part.startswith(".") for part in relative.split("/"))
    ):
        raise click.ClickException("A generated file had an invalid relative path.")
    target = root / relative
    if target.resolve() != target:
        raise click.ClickException(f"Cannot save {relative!r} through a symbolic link.")
    return target


def _output_data(event: dict) -> bytes:
    try:
        data = base64.b64decode(event["data"], validate=True)
    except (KeyError, ValueError, TypeError) as exc:
        raise click.ClickException("Invalid generated file data.") from exc
    if event.get("size", len(data)) != len(data):
        raise click.ClickException("A generated file arrived with an incorrect size.")
    return data


def save_outputs(root: Path, events: list[dict]) -> None:
    """Publish a successful run's files together and roll back only our own writes."""
    saved = []
    try:
        with ExitStack() as rollback:
            for event in events:
                target = _output_path(root, event)
                data = _output_data(event)
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                rollback.callback(target.unlink, missing_ok=True)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                saved.append(target)
            rollback.pop_all()
    except FileExistsError as exc:
        raise click.ClickException(
            f"Cannot save generated files. {exc.filename} already exists."
        ) from exc
    except OSError as exc:
        raise click.ClickException(f"Could not save generated files. {exc}") from exc
    for path in saved:
        click.echo(f"Saved {path}", err=True)
