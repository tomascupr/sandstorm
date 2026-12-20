"""Download Slack-hosted thread attachments for a single sandbox turn."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Iterator
from os.path import splitext
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

# The file count and UTF-8 byte budget must also satisfy QueryRequest.files.
_MAX_FILES = 20
_MAX_TEXT_BYTES = 10_000_000
_MAX_TOTAL_BYTES = 50 * 1024 * 1024


class _SkippedFile(Exception):
    """A reason safe to show in Slack, with no URL or provider error details."""


def _safe_name(name: str) -> str:
    """Keep one visible path component and leave room for a duplicate suffix."""
    basename = name.replace("\\", "/").rsplit("/", 1)[-1]
    basename = re.sub(r"[^\w .()+-]", "_", basename).strip(" .-") or "attachment"
    # Keep uploaded text out of the SDK's automatically loaded project instructions.
    if basename.lower() in {"claude.md", "claude.local.md"}:
        basename = "attachment-" + basename
    stem, ext = splitext(basename)
    if len(ext.encode()) > 32:
        stem, ext = basename, ""
    return stem.encode()[: 240 - len(ext.encode())].decode(errors="ignore") + ext


def _unique_filename(name: str, seen: set[str]) -> str:
    """Return a unique filename, appending _1, _2, etc. for duplicates."""
    stem, ext = splitext(name)
    candidate = name
    suffix = 0
    while candidate in seen:
        suffix += 1
        candidate = f"{stem}_{suffix}{ext}"
    seen.add(candidate)
    return candidate


def _attachments(messages: list[dict], bot_user_id: str) -> Iterator[dict]:
    seen: set[str] = set()
    for msg in messages:
        if (
            msg.get("bot_id")
            or msg.get("user") == bot_user_id
            or msg.get("subtype") == "bot_message"
        ):
            continue
        for file in msg.get("files") or ():
            file_id = file.get("id")
            if file_id:
                if file_id in seen:
                    continue
                seen.add(file_id)
            yield file


def _download_url(file: dict) -> str | None:
    # Remote files can set url_private to an arbitrary external URL. See
    # https://docs.slack.dev/messaging/working-with-files/#downloading-files
    if (
        file.get("is_external")
        or file.get("mode") == "external"
        or file.get("filetype") == "remote"
    ):
        raise _SkippedFile("Please upload a copy of the external file to Slack.")
    url = file.get("url_private_download") or file.get("url_private")
    if isinstance(url, str):
        parsed = urlsplit(url)
        if parsed.scheme == "https" and parsed.netloc.lower() == "files.slack.com":
            return url
    return None


def _check_size(size: int, limit: int) -> None:
    if size > limit:
        raise _SkippedFile("The file exceeds the remaining attachment limit.")


async def _read_file(session, token: str, url: str, limit: int) -> bytes:
    async with session.get(
        url, headers={"Authorization": f"Bearer {token}"}, allow_redirects=False
    ) as response:
        if response.status != 200:
            raise _SkippedFile("Slack did not return the file.")
        data = bytearray()
        async for chunk in response.content.iter_chunked(64 * 1024):
            _check_size(len(data) + len(chunk), limit)
            data.extend(chunk)
        return bytes(data)


async def _attachment_data(
    client, session, file: dict, total_left: int, text_left: int
) -> tuple[str | None, bytes, bool]:
    _check_size(int(file.get("size") or 0), total_left)
    url = _download_url(file)
    content = None
    if file.get("id") and (not url or file.get("file_access") == "check_file_info"):
        # Slack Connect can send only a file ID until files.info is called.
        info = await client.files_info(file=file["id"])
        file = info.get("file") or {}
        url = _download_url(file)
        content = info.get("content", file.get("content"))

    mime = (file.get("mimetype") or "").lower().split(";", 1)[0]
    is_text = (
        isinstance(content, str)
        or mime.startswith("text/")
        or mime in {"application/json", "application/xml", "application/javascript"}
        or mime.endswith(("+json", "+xml"))
    )
    limit = min(text_left, total_left) if is_text else total_left
    _check_size(int(file.get("size") or 0), limit)
    if isinstance(content, str):
        data = content.encode()
        _check_size(len(data), limit)
    elif url and client.token:
        data = await _read_file(session, client.token, url, limit)
    else:
        raise _SkippedFile("No Slack download is available.")
    return file.get("name"), data, is_text


async def _download_thread_files(
    client, messages: list[dict], bot_user_id: str, *, warnings: list[str] | None = None
) -> tuple[dict[str, str], dict[str, bytes]]:
    """Return text and binary attachments, keeping failures local to each file."""
    import aiohttp

    text_files: dict[str, str] = {}
    binary_files: dict[str, bytes] = {}
    seen: set[str] = set()
    total_left = _MAX_TOTAL_BYTES
    text_left = _MAX_TEXT_BYTES

    def warn(reason: str) -> None:
        if warnings is not None:
            warnings.append(reason)
        else:
            logger.warning("%s", reason)

    try:
        async with (
            asyncio.timeout(60),
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session,
        ):
            for index, file in enumerate(_attachments(messages, bot_user_id)):
                if index >= _MAX_FILES:
                    warn(f"Skipped remaining attachments after the first {_MAX_FILES} files.")
                    break
                try:
                    filename, data, is_text = await _attachment_data(
                        client, session, file, total_left, text_left
                    )
                except _SkippedFile as exc:
                    warn(f"Skipped attachment {index + 1}. {exc}")
                    continue
                except Exception:
                    warn(f"Skipped attachment {index + 1}. Could not retrieve it from Slack.")
                    continue

                name = _safe_name(str(filename or file.get("name") or f"attachment-{index + 1}"))
                name = _unique_filename(name, seen)
                total_left -= len(data)
                if is_text:
                    try:
                        text_files[name] = data.decode()
                        text_left -= len(data)
                        continue
                    except UnicodeDecodeError:
                        pass  # Preserve non-UTF-8 documents byte for byte.
                binary_files[name] = data
    except TimeoutError:
        warn("Skipped remaining attachments because downloads took too long.")

    return text_files, binary_files
