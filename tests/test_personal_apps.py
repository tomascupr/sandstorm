"""Composio v3.1 contracts over loopback. Never send live credentials."""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from sandstorm import personal_apps as apps
from sandstorm.personal_apps import AppError, PersonalApps

web = pytest.importorskip("aiohttp.web")
utils = pytest.importorskip("aiohttp.test_utils")

KEY = "fake-composio-key"
USER = "slack:T1:U1"
AUTH = {"auth_scheme": "OAUTH2", "is_disabled": False}
ACCOUNT = {
    "id": "ca_1",
    "user_id": USER,
    "alias": "slack-T1-U1-a1b2c3d4",
    "toolkit": {"slug": "gmail"},
    "status": "ACTIVE",
    "is_disabled": False,
    "auth_config": AUTH,
    "state": {"val": {"oauth_token": "private"}},
}
SESSION = {
    "session_id": "trs_1",
    "config": {"user_id": USER, "connected_accounts": {"GMAIL": ["ca_1"]}},
}
NAME = "GMAIL_FETCH_EMAILS"
SCHEMA = {"type": "object", "properties": {"query": {"type": "string"}, "user_id": {}}}
TOOL = {
    "slug": NAME,
    "toolkit": {"slug": "GMAIL"},
    "input_parameters": SCHEMA,
    "description": "List messages",
    "tags": ["readOnlyHint"],
    "no_auth": False,
    "is_deprecated": False,
}


@asynccontextmanager
async def server(monkeypatch, *replies):
    seen = []

    async def respond(request):
        body = await request.json() if request.can_read_body else None
        seen.append((request.method, request.path, dict(request.query), body))
        assert request.headers["x-api-key"] == KEY
        reply = replies[len(seen) - 1]
        if isinstance(reply, web.Response):
            return reply
        return web.json_response(reply, status=201 if request.path.endswith("/session") else 200)

    api = web.Application()
    api.router.add_route("*", "/{tail:.*}", respond)
    async with utils.TestServer(api) as local:
        monkeypatch.setattr(apps, "_API", str(local.make_url("/api/v3.1")))
        yield seen
    assert len(seen) == len(replies)


@pytest.mark.parametrize(
    "url",
    ["https://connect.composio.dev/link/ln_abc123", "https://app.composio.dev/link/lt_abc123xyz"],
)
def test_link_and_look_up_mail_over_rest(monkeypatch, url):
    client = PersonalApps(KEY)

    async def run():
        account = ACCOUNT.copy()
        del account["user_id"]  # Composio is retiring this response field.
        accounts = {"items": [account]}
        async with server(
            monkeypatch,
            {"items": []},
            {"session_id": "trs_0", "config": {"user_id": USER}},
            {"redirect_url": url},
            accounts,
            SESSION,
            {"items": [TOOL, dict(TOOL, slug="GMAIL_SEND_EMAIL")]},
            accounts,
            {
                "result_type": "completed",
                "error": None,
                "data": {"text": "Dobrý den"},
                "log_id": KEY,
            },
        ) as seen:
            assert await client.connect("T1", "U1", "gmail") == url
            account["alias"] = seen[2][3]["alias"]
            session = await client.open("T1", "U1", "gmail")
            assert session.tools == [
                {"name": NAME, "description": "List messages", "input_schema": SCHEMA}
            ]
            result = await session.execute(NAME, {"query": "subject:hello"})
            assert json.loads(result) == {"text": "Dobrý den"}
        assert [(verb, path) for verb, path, _, _ in seen] == [
            ("GET", "/api/v3.1/connected_accounts"),
            ("POST", "/api/v3.1/tool_router/session"),
            ("POST", "/api/v3.1/tool_router/session/trs_0/link"),
            ("GET", "/api/v3.1/connected_accounts"),
            ("POST", "/api/v3.1/tool_router/session"),
            ("GET", "/api/v3.1/tool_router/session/trs_1/tools"),
            ("GET", "/api/v3.1/connected_accounts"),
            ("POST", "/api/v3.1/tool_router/session/trs_1/execute"),
        ]
        assert seen[2][3]["toolkit"] == "gmail"
        for n in (0, 3, 6):
            assert seen[n][2] == {
                "user_ids": USER,
                "account_type": "PRIVATE",
                "toolkit_slugs": "gmail",
                "statuses": "ACTIVE",
                "limit": "100",
            }
        config = seen[4][3]
        assert config["user_id"] == USER
        assert config["toolkits"] == {"enable": ["gmail"]}
        assert config["connected_accounts"] == {"gmail": ["ca_1"]}
        for setting in ("manage_connections", "workbench", "proxy_execute"):
            assert config[setting] == {"enable": False}
        assert config["instant"] is False
        assert NAME in config["tools"]["gmail"]["enable"]
        assert seen[-1][-1] == {"tool_slug": NAME, "arguments": {"query": "subject:hello"}}
        assert KEY not in str(seen) and "private" not in str(seen)

    asyncio.run(run())


def mock_client(*results):
    client = PersonalApps(KEY)
    client._request = AsyncMock(side_effect=results)
    return client


def test_only_private_active_oauth_accounts_for_this_owner():
    client = mock_client(
        {"items": [ACCOUNT], "next_cursor": "next"},
        {
            "items": [
                dict(ACCOUNT, toolkit={"slug": "linear"}),
                dict(ACCOUNT, toolkit={"slug": "notion"}, user_id="slack:T2:U1"),
                dict(ACCOUNT, toolkit={"slug": "googledocs"}, alias="slack-T1-U10-x"),
                dict(
                    ACCOUNT,
                    toolkit={"slug": "googlecalendar"},
                    experimental={"account_type": "SHARED"},
                ),
                dict(ACCOUNT, toolkit={"slug": "googledrive"}, is_disabled=True),
                dict(
                    ACCOUNT,
                    toolkit={"slug": "googlesheets"},
                    auth_config=dict(AUTH, is_disabled=True),
                ),
                dict(ACCOUNT, toolkit={"slug": "asana"}),
            ]
        },
    )
    assert asyncio.run(client.connected("T1", "U1")) == {"gmail", "linear"}
    assert client._request.call_args.kwargs["params"]["cursor"] == "next"


def test_disconnect_includes_pending_account_but_never_another_owner_or_toolkit():
    client = mock_client(
        {
            "items": [
                ACCOUNT,
                dict(ACCOUNT, id="ca_2", status="INITIATED"),
                dict(ACCOUNT, id="ca_3", user_id="slack:T1:U2"),
                dict(ACCOUNT, id="ca_4", toolkit={"slug": "notion"}),
                dict(ACCOUNT, id="ca_5", experimental={"account_type": "SHARED"}),
                dict(ACCOUNT, id="ca_6/../../other"),
            ]
        },
        {"success": True},
        {"success": True},
    )
    asyncio.run(client.disconnect("T1", "U1", "gmail"))
    listing, *deletes = client._request.call_args_list
    assert "statuses" not in listing.kwargs["params"]
    assert {call.args for call in deletes} == {
        ("DELETE", "/connected_accounts/ca_1"),
        ("DELETE", "/connected_accounts/ca_2"),
    }


@pytest.mark.parametrize(
    "redirect",
    [
        "http://connect.composio.dev/link/ln_foo",
        "https://connect.composio.dev.evil.invalid/link/ln_foo",
        "https://connect.composio.dev@evil.invalid/link/ln_foo",
        "https://connect.composio.dev/link/ln_foo?redirect=example",
        "https://connect.composio.dev/mcp",
        None,
    ],
)
def test_only_managed_links(redirect):
    client = mock_client({"items": []}, SESSION, {"redirect_url": redirect})
    with pytest.raises(AppError):
        asyncio.run(client.connect("T1", "U1", "gmail"))


def test_session_and_owner_binding():
    for bad in [
        {"session_id": "trs_../x"},
        {"config": {"user_id": "slack:T2:U1"}},
        {"config": {"user_id": USER}},
        {"config": {"user_id": USER, "connected_accounts": {"gmail": ["ca_1", "ca_2"]}}},
        {"config": {"user_id": USER, "connected_accounts": {"notion": ["ca_1"]}}},
        {"config": {"user_id": USER, "connected_accounts": {"gmail": ["ca_2"]}}},
    ]:
        client = mock_client({"items": [ACCOUNT]}, SESSION | bad)
        with pytest.raises(AppError):
            asyncio.run(client.open("T1", "U1", "gmail"))
    with pytest.raises(AppError):
        asyncio.run(mock_client().connected("T1", "U1:U2"))


def test_disallowed_slug_and_duplicate_connections():
    client = mock_client()
    with pytest.raises(AppError, match="enabled"):
        asyncio.run(client.connect("T1", "U1", "any"))
    client._request.assert_not_called()
    duplicates = {"items": [ACCOUNT, dict(ACCOUNT, id="ca_2")]}
    client = mock_client(duplicates, duplicates)
    with pytest.raises(AppError, match="already connected"):
        asyncio.run(client.connect("T1", "U1", "gmail"))
    with pytest.raises(AppError, match="Multiple accounts"):
        asyncio.run(client.open("T1", "U1", "gmail"))


def test_incomplete_listing_never_runs_or_disconnects_anything():
    page = {"items": [ACCOUNT], "next_cursor": "repeated"}
    client = mock_client(page, page)
    with pytest.raises(AppError):
        asyncio.run(client.disconnect("T1", "U1", "gmail"))
    assert all(call.args[0] == "GET" for call in client._request.call_args_list)


@pytest.mark.parametrize(
    "items",
    [
        [],
        [dict(ACCOUNT, user_id="slack:T1:U2")],
        [dict(ACCOUNT, status="EXPIRED")],
        [dict(ACCOUNT, id="ca_replacement")],
        [ACCOUNT, dict(ACCOUNT, id="ca_2")],
    ],
)
def test_recheck_the_original_account_on_every_call(items):
    client = mock_client({"items": [ACCOUNT]}, SESSION, {"items": [TOOL]}, {"items": items})
    session = asyncio.run(client.open("T1", "U1", "gmail"))
    with pytest.raises(AppError):
        asyncio.run(session.execute(NAME, {}))
    assert client._request.call_args.args[1] == "/connected_accounts"


def test_reject_meta_tools_wrong_toolkits_and_write_hints():
    bad = [
        dict(TOOL, **changes)
        for changes in (
            {"slug": "COMPOSIO_MANAGE_CONNECTIONS"},
            {"slug": "GMAIL_SEND_EMAIL"},
            {"toolkit": {"slug": "linear"}},
            {"is_deprecated": True},
            {"no_auth": True},
            {"tags": ["readOnlyHint", "updateHint"]},
            {"tags": []},
            {"input_parameters": []},
        )
    ]
    client = mock_client({"items": [ACCOUNT]}, SESSION, {"items": bad})
    with pytest.raises(AppError, match="read tools"):
        asyncio.run(client.open("T1", "U1", "gmail"))


def test_reject_unlisted_tools_arguments_and_delegated_mailbox():
    client = mock_client({"items": [ACCOUNT]}, SESSION, {"items": [TOOL]})
    session = asyncio.run(client.open("T1", "U1", "gmail"))
    for name, args in [
        ("GMAIL_SEND_EMAIL", {}),
        ("GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID", {}),
        (NAME, {"connected_account_id": "ca_2"}),
        (NAME, {"user_id": "other@example.org"}),
        (NAME, {"query": "x" * 12001}),
    ]:
        with pytest.raises(AppError):
            asyncio.run(session.execute(name, args))
    assert client._request.call_count == 3


def test_limit_concurrent_lookups_and_bound_results():
    accounts = {"items": [ACCOUNT]}
    response = {"result_type": "completed", "data": {"text": "ž" * 12000}}
    client = mock_client(accounts, SESSION, {"items": [TOOL]}, *([accounts, response] * 8))

    async def run():
        session = await client.open("T1", "U1", "gmail")
        return await asyncio.gather(
            *(session.execute(NAME, {}) for _ in range(10)), return_exceptions=True
        )

    results = asyncio.run(run())
    assert sum(isinstance(x, AppError) for x in results) == 2
    assert all(
        len(x.encode()) <= 20000 and "Truncated" in x for x in results if isinstance(x, str)
    )


def test_read_only_extension(monkeypatch):
    monkeypatch.setenv("SANDSTORM_PERSONAL_TOOLS", '{"asana":["ASANA_GET_A_TASK"]}')
    client = mock_client(
        {"items": [dict(ACCOUNT, toolkit={"slug": "asana"})]},
        dict(SESSION, config={"user_id": USER, "connected_accounts": {"asana": ["ca_1"]}}),
        {"items": [dict(TOOL, slug="ASANA_GET_A_TASK", toolkit={"slug": "ASANA"})]},
    )
    assert client.slugs == (
        "linear",
        "notion",
        "gmail",
        "googlecalendar",
        "googledrive",
        "googlesheets",
        "googledocs",
        "asana",
    )
    session = asyncio.run(client.open("T1", "U1", "asana"))
    assert session.tools[0]["name"] == "ASANA_GET_A_TASK"


@pytest.mark.parametrize(
    "bad",
    [
        "[]",
        "{",
        '{"linear":["LINEAR_RUN_QUERY_OR_MUTATION"]}',
        '{"asana":["ASANA_CREATE_TASK"]}',
        '{"asana":["ASANA_GET_ACCESS_TOKEN"]}',
        '{"asana":["GMAIL_FETCH_EMAILS"]}',
        '{"composio":["COMPOSIO_SEARCH_TOOLS"]}',
        '{"docs":["DOCS_GET_DOCUMENT"]}',
        '{"tasks":["TASKS_GET_TASK"]}',
        '{"asana":[]}',
        json.dumps({f"app{i}": [f"APP{i}_GET_ITEM"] for i in range(31)}),
    ],
)
def test_bad_configuration_stops_personal_apps(monkeypatch, bad):
    monkeypatch.setenv("SANDSTORM_PERSONAL_TOOLS", bad)
    with pytest.raises(AppError, match="SANDSTORM_PERSONAL_TOOLS"):
        PersonalApps(KEY)


def test_no_provider_diagnostics_or_redirects(monkeypatch):
    async def run():
        for response in (
            web.Response(status=302, headers={"Location": "/unexpected"}),
            web.Response(status=403, text=KEY),
            web.Response(text=KEY),
            web.Response(text="x" * 2000001),
        ):
            async with server(monkeypatch, response):
                with pytest.raises(AppError) as err:
                    await PersonalApps(KEY).connected("T1", "U1")
            assert KEY not in str(err.value)

    asyncio.run(run())


def test_never_return_failed_data_or_challenge_links():
    accounts = {"items": [ACCOUNT]}
    client = mock_client(
        accounts,
        SESSION,
        {"items": [TOOL]},
        accounts,
        {"result_type": "input_required", "data": {"link": KEY}, "error": KEY},
    )
    session = asyncio.run(client.open("T1", "U1", "gmail"))
    with pytest.raises(AppError, match="complete that lookup") as err:
        asyncio.run(session.execute(NAME, {}))
    assert KEY not in str(err.value)
