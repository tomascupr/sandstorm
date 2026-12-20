"""Exercise Slack file transfers without a live workspace."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from sandstorm import slack_files
from sandstorm.models import QueryRequest

aiohttp = pytest.importorskip("aiohttp")

URL = "https://files.slack.com/files-pri/T1-F1/download/data.txt"


@pytest.fixture
def client():
    return AsyncMock(token="test-token", files_info=AsyncMock(return_value={}))


@pytest.fixture
def session(monkeypatch):
    session = MagicMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr(aiohttp, "ClientSession", MagicMock(return_value=session))
    return session


def _response(*chunks, status=200):
    response = MagicMock(status=status)
    response.__aenter__.return_value = response
    response.content.iter_chunked.return_value.__aiter__.return_value = chunks
    return response


def _file(file_id="F1", **overrides):
    return {
        "id": file_id,
        "name": "data.txt",
        "mimetype": "text/plain",
        "url_private": URL,
        **overrides,
    }


def _download(client, *files):
    warnings = []
    messages = [{"user": "U1", "files": files}]
    text, binary = asyncio.run(
        slack_files._download_thread_files(client, messages, "BOT", warnings=warnings)
    )
    assert QueryRequest.validate_file_paths(text) == text
    return text, binary, warnings


def test_authorized_stream_passes_exact_bytes_without_extra_metadata_calls(client, session):
    session.get.return_value = _response(b"Brno ", b"\xc4", b"\x8cR")
    assert _download(client, _file()) == ({"data.txt": "Brno ČR"}, {}, [])
    session.get.assert_called_once_with(
        URL, headers={"Authorization": "Bearer test-token"}, allow_redirects=False
    )
    client.files_info.assert_not_called()


def test_connect_file_placeholder_is_resolved_and_downloaded_once(client, session):
    placeholder = {"id": "F1", "file_access": "check_file_info"}
    client.files_info.return_value = {
        "file": _file(name="report.pdf", mimetype="application/pdf", url_private_download=URL)
    }
    session.get.return_value = _response(b"%PDF")
    assert _download(client, placeholder, _file()) == ({}, {"report.pdf": b"%PDF"}, [])
    client.files_info.assert_awaited_once_with(file="F1")
    session.get.assert_called_once()


def test_empty_inline_content_and_duplicate_file_names(client, session):
    client.files_info.side_effect = [
        {"content": ""},
        {"file": {"name": "notes.txt", "content": "notes"}},
    ]
    text, binary, warnings = _download(client, {"id": "F1", "name": "notes.txt"}, {"id": "F2"})
    assert text == {"notes.txt": "", "notes_1.txt": "notes"} and not binary and not warnings
    session.get.assert_not_called()


@pytest.mark.parametrize(
    "fields",
    [
        {"is_external": True},
        {"mode": "external"},
        {"filetype": "remote"},
        {"url_private": "https://example.com/doc"},
        {"url_private": "https://files.slack.com.example.com/doc"},
        {"url_private": "http://files.slack.com/doc"},
        {"url_private": "https://files.slack.com:8080/doc"},
        {"url_private": None},
    ],
)
def test_external_or_unavailable_files_never_receive_a_token(client, session, fields):
    text, binary, warnings = _download(client, _file(**fields))
    assert not text and not binary and len(warnings) == 1
    assert "http" not in warnings[0] and "test-token" not in warnings[0]
    session.get.assert_not_called()


def test_remote_file_after_metadata_lookup_skipped(client, session):
    client.files_info.return_value = {"file": _file(mode="external")}
    text, binary, warnings = _download(client, {"id": "F1"})
    assert not text and not binary and "external" in warnings[0]
    session.get.assert_not_called()


def test_http_error_or_unavailable_info_does_not_hide_other_files(client, session):
    client.files_info.side_effect = RuntimeError("private details")
    session.get.side_effect = [_response(status=302), _response(status=403), _response(b"ok")]
    text, binary, warnings = _download(client, {"id": "F1"}, _file("F2"), _file("F3"), _file("F4"))
    assert text == {"data.txt": "ok"} and not binary
    assert len(warnings) == 3 and "private details" not in "".join(warnings)
    assert all(call.kwargs["allow_redirects"] is False for call in session.get.call_args_list)


def test_bots_and_repeated_file_ids_do_not_consume_file_slots(client, session, monkeypatch):
    monkeypatch.setattr(slack_files, "MAX_INPUT_FILES", 2)
    session.get.side_effect = [_response(b"one"), _response(b"two")]
    warnings = []
    messages = [
        {"user": "BOT", "files": [_file()]},
        {"bot_id": "B123", "files": [_file()]},
        {"user": "U1", "files": [_file("F2"), _file("F2")]},
        {"user": "U2", "files": [_file("F3"), _file("F4")]},
    ]
    text, binary = asyncio.run(
        slack_files._download_thread_files(client, messages, "BOT", warnings=warnings)
    )
    assert text == {"data.txt": "one", "data_1.txt": "two"} and not binary
    assert session.get.call_count == 2 and "first 2" in warnings[0]


def test_stream_and_inline_text_limits_count_utf8_bytes(client, session, monkeypatch):
    monkeypatch.setattr(slack_files, "MAX_TEXT_BYTES", 4)
    client.files_info.return_value = {"content": "ČČ"}
    session.get.side_effect = [_response(b"hi"), _response(b"h", b"el", b"lo"), _response(b"ok")]
    text, binary, warnings = _download(
        client, _file(), {"id": "F2"}, _file("F3", size=1), _file("F4")
    )
    assert text == {"data.txt": "hi", "data_1.txt": "ok"} and not binary
    assert len(warnings) == 2


def test_binary_and_text_share_total_budget_and_oversize_stream_stops(
    client, session, monkeypatch
):
    monkeypatch.setattr(slack_files, "_MAX_TOTAL_BYTES", 5)

    async def stream():
        yield b"12"
        yield b"34"
        pytest.fail("The response was read after crossing the limit")

    oversized = _response()
    oversized.content.iter_chunked.return_value = stream()
    session.get.side_effect = [_response(b"hi"), oversized, _response(b"abc")]
    text, binary, warnings = _download(
        client,
        _file(),
        _file("F2", size=4),
        _file("F3", mimetype="image/png"),
        _file("F4", mimetype="image/png"),
    )
    assert text == {"data.txt": "hi"} and binary == {"data_1.txt": b"abc"}
    assert len(warnings) == 2 and session.get.call_count == 3


def test_basenames_are_safe_unique_across_types_and_preserve_unicode(client, session):
    session.get.side_effect = [_response(b"1"), _response(b"2"), _response(b"3"), _response(b"4")]
    text, binary, warnings = _download(
        client,
        _file(name="../../účty.csv"),
        _file("F2", name="C:\\Users\\účty.csv", mimetype="application/octet-stream"),
        _file("F3", name="../CLAUDE.md"),
        _file("F4", name="𐍈" * 150 + ".txt"),
    )
    assert text["účty.csv"] == "1"
    assert binary == {"účty_1.csv": b"2"}
    assert text["attachment-CLAUDE.md"] == "3"
    assert all(len(name.encode()) < 256 for name in text)
    assert any(name.endswith(".txt") for name in text)
    assert not warnings


def test_badly_labelled_text_is_preserved_in_binary_map(client, session):
    session.get.return_value = _response(b"\xff\xfe")
    assert _download(client, _file()) == ({}, {"data.txt": b"\xff\xfe"}, [])


def test_cancellation_is_propagated(client, session):
    session.get.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        _download(client, _file())
