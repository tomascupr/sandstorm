"""Render the packaged Slack manifest for either supported transport."""

from __future__ import annotations

from importlib.resources import files
from urllib.parse import urlsplit


def load_manifest(*, http_url: str | None = None, search: bool = True, brain: bool = True) -> dict:
    import yaml

    manifest = yaml.safe_load(
        files("sandstorm").joinpath("slack-manifest.yaml").read_text(encoding="utf-8")
    )
    if http_url is not None:
        parsed = urlsplit(http_url)
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError("Invalid port in the Slack events URL.") from exc
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.fragment
            or parsed.query
            or len(http_url) > 3000
            or any(c.isspace() for c in http_url)
        ):
            raise ValueError("Provide the full HTTPS URL of your Slack events endpoint.")
        settings = manifest["settings"]
        settings["socket_mode_enabled"] = False
        settings["event_subscriptions"]["request_url"] = http_url
        settings["interactivity"]["request_url"] = http_url
        for command in manifest["features"]["slash_commands"]:
            command["url"] = http_url
    scopes = manifest["oauth_config"]["scopes"]
    if not search:
        scopes["bot"].remove("search:read.public")
        scopes.pop("bot_optional")
    if not brain:
        scopes["bot"].remove("channels:read")
        features = manifest["features"]
        features["slash_commands"] = [
            item for item in features["slash_commands"] if item["command"] != "/brain"
        ]
        events = manifest["settings"]["event_subscriptions"]["bot_events"]
        # Keep app_uninstalled so previously collected workspace records are purged.
        events[:] = [
            item
            for item in events
            if item
            not in {
                "message.channels",
                "channel_shared",
                "channel_archive",
                "channel_deleted",
                "member_left_channel",
            }
        ]
    if not (search and brain):
        description = (
            "Sandstorm helps your team research questions, analyze files and work together "
            "in Slack threads. Follow progress, stop an active task and ask a follow-up "
            "in the same conversation."
        )
        if brain:
            description += (
                " It learns topics and source links in public channels it joins. "
                "Use /brain to review, correct and forget them."
            )
        if search:
            description += (
                " It uses keyword and semantic search on public messages you can access. "
                "Semantic search requires Slack Pro, Business+ or Enterprise+ with AI search "
                "enabled."
            )
        manifest["display_information"]["long_description"] = description
    return manifest


def render_manifest(**options) -> str:
    import yaml

    return yaml.safe_dump(load_manifest(**options), sort_keys=False, allow_unicode=True)
