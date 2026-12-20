"""Handle local files at the CLI boundary."""

from pathlib import Path

import click

from .models import MAX_INPUT_FILES, MAX_TEXT_BYTES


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
