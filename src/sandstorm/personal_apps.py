"""Private Composio connections. Only read tool schemas and results cross into E2B."""

from __future__ import annotations

import json
import os
import re
import secrets

_API = "https://backend.composio.dev/api/v3.1"
_UNAVAILABLE = "I couldn't reach your connected app. Please try again."
_INVALID = "I couldn't verify the connection. Please reconnect the app."
# Reserve natural introductions such as "My question:" for ordinary Slack work.
PROSE_PREFIXES = frozenset(
    ["ask", "goal", "goals", "note", "notes", "plan", "question", "request", "task", "tasks"]
)

# Reviewed against https://docs.composio.dev/toolkits/<slug>. Composio's action
# tags are best-effort hints. Never grant a whole toolkit based on tags alone.
_READS = {
    "linear": (
        "LINEAR_SEARCH_ISSUES",
        "LINEAR_GET_LINEAR_ISSUE",
        "LINEAR_LIST_LINEAR_ISSUES",
        "LINEAR_GET_CURRENT_USER",
        "LINEAR_LIST_LINEAR_PROJECTS",
    ),
    "notion": (
        "NOTION_SEARCH_NOTION_PAGE",
        "NOTION_GET_PAGE_MARKDOWN",
        "NOTION_FETCH_BLOCK_CONTENTS",
        "NOTION_QUERY_DATA_SOURCE",
        "NOTION_FETCH_COMMENTS",
    ),
    "gmail": (
        "GMAIL_FETCH_EMAILS",
        "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID",
        "GMAIL_FETCH_MESSAGE_BY_THREAD_ID",
    ),
    "googlecalendar": (
        "GOOGLECALENDAR_FIND_EVENT",
        "GOOGLECALENDAR_LIST_CALENDARS",
        "GOOGLECALENDAR_FIND_FREE_SLOTS",
    ),
    "googledrive": (
        "GOOGLEDRIVE_FIND_FILE",
        "GOOGLEDRIVE_GET_FILE_METADATA",
        "GOOGLEDRIVE_GET_DOCUMENT",
        "GOOGLEDRIVE_GET_SPREADSHEET_VALUES",
    ),
    "googlesheets": (
        "GOOGLESHEETS_SEARCH_SPREADSHEETS",
        "GOOGLESHEETS_GET_SHEET_NAMES",
        "GOOGLESHEETS_BATCH_GET",
    ),
    "googledocs": ("GOOGLEDOCS_SEARCH_DOCUMENTS", "GOOGLEDOCS_GET_DOCUMENT_PLAINTEXT"),
}


class AppError(RuntimeError):
    """Safe to display. Never forward provider errors, headers or account records."""


def _toolkits() -> dict[str, tuple[str, ...]]:
    allowed = _READS.copy()
    try:
        extra = json.loads(os.getenv("SANDSTORM_PERSONAL_TOOLS") or "{}")
        if not isinstance(extra, dict) or len(extra) > 30:
            raise ValueError
        for slug, names in extra.items():
            if (
                not re.fullmatch(r"[a-z][a-z0-9_]{0,23}", slug)
                or slug in allowed
                or slug in PROSE_PREFIXES
                or slug in {"composio", "calendar", "docs", "drive", "sheets"}
                or not isinstance(names, list)
                or not 1 <= len(names) <= 8
            ):
                raise ValueError
            for name in names:
                if (
                    not isinstance(name, str)
                    or len(name) > 48
                    or not re.fullmatch(
                        slug.upper() + r"_(GET|LIST|FETCH|FIND|SEARCH|READ|RETRIEVE)_[A-Z0-9_]+",
                        name,
                    )
                    or re.search(
                        r"_(PROXY|EXECUTE|REPLACE|UPDATE|CREATE|DELETE|TOKEN|SECRET|API_KEY)S?(_|$)",
                        name,
                    )
                ):
                    raise ValueError
            allowed[slug] = tuple(dict.fromkeys(names))
    except (ValueError, RecursionError):
        raise AppError("Ask your operator to check SANDSTORM_PERSONAL_TOOLS.") from None
    return allowed


def _owner(team: str, user: str) -> str:
    if not all(
        isinstance(part, str) and re.fullmatch(r"[A-Z0-9]{1,32}", part) for part in (team, user)
    ):
        raise AppError(_INVALID)
    return f"slack:{team}:{user}"


def _alias_prefix(owner: str) -> str:
    # Composio is phasing out user_id in responses. Keep an owner marker
    # in the alias as a second check on the user_ids filter.
    return owner.replace(":", "-") + "-"


def _items(page: dict) -> list[dict]:
    items = page.get("items")
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise AppError(_UNAVAILABLE)
    return items


def _slug(item: dict) -> str:
    toolkit = item.get("toolkit")
    return str(toolkit.get("slug", "")).lower() if isinstance(toolkit, dict) else ""


class PersonalApps:
    def __init__(self, api_key: str):
        if not api_key.strip():
            raise AppError("Personal apps are disabled.")
        self._key = api_key.strip()
        self._reads = _toolkits()
        self.slugs = tuple(self._reads)

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        import aiohttp

        try:
            async with (
                aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as client,
                client.request(
                    method,
                    _API + path,
                    headers={"x-api-key": self._key},
                    allow_redirects=False,
                    **kwargs,
                ) as response,
            ):
                if response.status not in (200, 201):
                    raise AppError(_UNAVAILABLE)
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > 2_000_000:
                        raise AppError("That response was too large. Try a narrower request.")
                result = json.loads(body)
                if not isinstance(result, dict):
                    raise AppError(_UNAVAILABLE)
                return result
        except (aiohttp.ClientError, OSError, ValueError, RecursionError):
            raise AppError(_UNAVAILABLE) from None

    async def _accounts(
        self, owner: str, toolkit: str | None = None, *, active: bool = True
    ) -> dict[str, set[str]]:
        params = {"user_ids": owner, "account_type": "PRIVATE", "limit": "100"}
        if toolkit is not None:
            if toolkit not in self._reads:
                raise AppError("That app isn't enabled.")
            params["toolkit_slugs"] = toolkit
        if active:
            params["statuses"] = "ACTIVE"
        found: dict[str, set[str]] = {}
        cursors: set[str] = set()
        while True:
            page = await self._request("GET", "/connected_accounts", params=params.copy())
            for item in _items(page):
                slug, account = _slug(item), item.get("id")
                auth = item.get("auth_config")
                sharing = item.get("experimental", {})
                if (
                    slug not in self._reads
                    or not isinstance(account, str)
                    or not re.fullmatch(r"ca_[a-zA-Z0-9_-]+", account)
                    or item.get("user_id", owner) != owner
                    or not str(item.get("alias")).startswith(_alias_prefix(owner))
                    or not isinstance(sharing, dict)
                    or sharing.get("account_type", "PRIVATE") != "PRIVATE"
                    or not isinstance(auth, dict)
                    or auth.get("auth_scheme") != "OAUTH2"
                ):
                    continue
                if active and (
                    item.get("status") != "ACTIVE"
                    or item.get("is_disabled") is not False
                    or auth.get("is_disabled") is not False
                ):
                    continue
                found.setdefault(slug, set()).add(account)
            cursor = page.get("next_cursor")
            if not cursor:
                return found
            if not isinstance(cursor, str) or cursor in cursors or len(cursors) >= 5:
                raise AppError(_UNAVAILABLE)
            cursors.add(cursor)
            params["cursor"] = cursor

    async def connected(self, team: str, user: str) -> set[str]:
        return set(await self._accounts(_owner(team, user)))

    async def _session(self, owner: str, slug: str, account: str | None = None) -> str:
        config: dict = {
            "user_id": owner,
            "toolkits": {"enable": [slug]},
            "tools": {slug: {"enable": self._reads[slug]}},
            "workbench": {"enable": False},
            "proxy_execute": {"enable": False},
            "instant": False,
        }
        if account:
            config["connected_accounts"] = {slug: [account]}
            config["manage_connections"] = {"enable": False}
            config["preload"] = {"tools": list(self._reads[slug])}
        result = await self._request("POST", "/tool_router/session", json=config)
        sid = result.get("session_id")
        returned = result.get("config")
        if (
            not isinstance(sid, str)
            or not re.fullmatch(r"trs_[A-Za-z0-9_-]+", sid)
            or not isinstance(returned, dict)
            or returned.get("user_id") != owner
        ):
            raise AppError(_INVALID)
        if account:
            pins = returned.get("connected_accounts")
            if not isinstance(pins, dict) or len(pins) != 1:
                raise AppError(_INVALID)
            toolkit, ids = next(iter(pins.items()))
            if toolkit.lower() != slug or ids != [account]:
                raise AppError(_INVALID)
        return f"/tool_router/session/{sid}"

    async def connect(self, team: str, user: str, slug: str) -> str:
        owner = _owner(team, user)
        if slug in await self._accounts(owner, slug):
            raise AppError("This app is already connected. Disconnect it to switch accounts.")
        path = await self._session(owner, slug)
        alias = _alias_prefix(owner) + secrets.token_hex(4)
        result = await self._request(
            "POST", path + "/link", json={"toolkit": slug, "alias": alias}
        )
        url = result.get("redirect_url")
        if not isinstance(url, str) or not re.fullmatch(
            r"https://(?:connect|app)\.composio\.dev/link/[a-zA-Z0-9_-]{1,1024}", url
        ):
            raise AppError(_INVALID)
        return url

    async def disconnect(self, team: str, user: str, slug: str) -> None:
        # Also remove pending and inactive connections. Never accept account IDs from Slack.
        accounts = await self._accounts(_owner(team, user), slug, active=False)
        for account in accounts.get(slug, ()):
            result = await self._request("DELETE", f"/connected_accounts/{account}")
            if result.get("success") is not True:
                raise AppError("Disconnect failed. Check your apps and try again.")

    async def open(self, team: str, user: str, slug: str) -> PersonalSession:
        owner = _owner(team, user)
        accounts = (await self._accounts(owner, slug)).get(slug)
        if not accounts:
            raise AppError("Connect this app first.")
        if len(accounts) != 1:
            raise AppError("Multiple accounts are connected. Disconnect and reconnect one.")
        account = next(iter(accounts))
        path = await self._session(owner, slug, account)
        catalog = await self._request("GET", path + "/tools", params={"limit": "100"})
        return PersonalSession(self, owner, slug, account, path, _items(catalog))


class PersonalSession:
    """One Slack request, one private account. The model cannot select either."""

    def __init__(
        self,
        apps: PersonalApps,
        owner: str,
        slug: str,
        account: str,
        path: str,
        catalog: list[dict],
    ):
        self._apps, self._owner, self._slug = apps, owner, slug
        self._account, self._path = account, path
        self._calls = 0
        self._fields: dict[str, set[str]] = {}
        self.tools: list[dict] = []
        for tool in catalog:
            name, tags = tool.get("slug"), tool.get("tags")
            schema = tool.get("input_parameters")
            if (
                name not in apps._reads[slug]
                or name in self._fields
                or _slug(tool) != slug
                or tool.get("is_deprecated") is not False
                or tool.get("no_auth") is not False
                or not isinstance(tags, list)
                or "readOnlyHint" not in tags
                or any(tag in tags for tag in ("createHint", "updateHint", "destructiveHint"))
                or not isinstance(schema, dict)
                or schema.get("type") != "object"
                or not isinstance(schema.get("properties"), dict)
            ):
                continue
            self._fields[name] = set(schema["properties"])
            self.tools.append(
                {
                    "name": name,
                    "description": str(tool.get("description", ""))[:640],
                    "input_schema": schema,
                }
            )
        if not self.tools or len(json.dumps(self.tools)) > 65536:
            raise AppError("I couldn't load read tools for this app.")

    async def is_active(self) -> bool:
        accounts = await self._apps._accounts(self._owner, self._slug)
        return accounts.get(self._slug) == {self._account}

    async def execute(self, name: str, arguments: dict) -> str:
        self._calls += 1
        if self._calls > 8:
            raise AppError("This request reached the app lookup limit.")
        if (
            not isinstance(name, str)
            or name not in self._fields
            or not isinstance(arguments, dict)
            or arguments.keys() - self._fields[name]
            or (self._slug == "gmail" and arguments.get("user_id", "me") != "me")
            or len(json.dumps(arguments)) > 12000
        ):
            raise AppError("That lookup isn't available.")
        if not await self.is_active():
            raise AppError(_INVALID)
        result = await self._apps._request(
            "POST", self._path + "/execute", json={"tool_slug": name, "arguments": arguments}
        )
        data = result.get("data")
        if (
            result.get("result_type") != "completed"
            or result.get("error")
            or not isinstance(data, dict)
        ):
            raise AppError("The app couldn't complete that lookup.")
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        if len(text) > 20000:
            return text[:19900].decode(errors="ignore") + "\n[Truncated. Request a smaller range.]"
        return text.decode()
