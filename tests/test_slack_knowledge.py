"""Prove a decision can be learned, cited, corrected and revoked through Slack."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("slack_bolt")
from slack_bolt.context.respond.async_respond import AsyncRespond  # noqa: E402
from slack_bolt.request.async_request import AsyncBoltRequest  # noqa: E402
from slack_sdk.web.async_client import AsyncWebClient  # noqa: E402

from sandstorm import cancellation, slack, slack_brain  # noqa: E402
from sandstorm.brain import BrainStore  # noqa: E402
from sandstorm.slack_brain import SlackBrain  # noqa: E402
from sandstorm.slack_search import search_intent  # noqa: E402
from tests.test_slack_agent import SUCCESS, Workspace, message  # noqa: E402


def member(user="U1", **changes):
    return {
        "id": user,
        "team_id": "T1",
        "is_restricted": False,
        "is_ultra_restricted": False,
        "is_bot": False,
        "deleted": False,
        **changes,
    }


def public(channel="C1", **changes):
    return {
        "id": channel,
        "is_channel": True,
        "is_member": True,
        "is_private": False,
        "is_archived": False,
        "is_shared": False,
        "context_team_id": "T1",
        **changes,
    }


def evidence(channel="C1", ts="1720001000.000555", text="Decision: Atlas launches on Friday."):
    return {**message(text, channel=channel, ts=ts, user="U2"), "type": "message", "team": "T1"}


def link(channel, ts):
    return f"https://work.slack.com/archives/{channel}/p{ts.replace('.', '')}"


def hit(**changes):
    source = evidence()
    return {
        "team_id": "T1",
        "content": source["text"],
        "message_ts": source["ts"],
        "channel_id": source["channel"],
        "is_author_bot": False,
        "permalink": link(source["channel"], source["ts"]),
        **changes,
    }


def ask(**changes):
    return message("What did we decide about Atlas?", ts="1720002000.000001", **changes)


@pytest.fixture(name="w")
def knowledge_workspace(monkeypatch, tmp_path):
    w = Workspace(monkeypatch, tmp_path)
    w.events = [{**SUCCESS, "result": "Here is the decision [1]."}]
    w.responses["conversations.info"] = lambda p: {"channel": public(p["channel"])}
    w.responses["users.info"] = lambda p: {"user": member(p["user"])}
    w.responses["reactions.get"] = {"channel": "C1", "message": evidence()}
    w.responses["chat.getPermalink"] = lambda p: {"permalink": link(p["channel"], p["message_ts"])}
    w.responded = []

    async def record(_respond, **kwargs):
        w.responded.append(kwargs)

    monkeypatch.setattr(AsyncRespond, "__call__", record)
    return w


def command(w, text, *, user="U2", channel="D1", name="/brain"):
    payload = {
        "team_id": "T1",
        "channel_id": channel,
        "user_id": user,
        "api_app_id": "A1",
        "command": name,
        "text": text,
        "response_url": "https://hooks.slack.invalid/test",
    }
    result = asyncio.run(w.app.async_dispatch(AsyncBoltRequest(body=payload, mode="socket_mode")))
    assert result.status == 200 and w.responded
    return w.responded[-1]


def test_natural_question_gets_transient_cited_context_from_this_event(w):
    w.responses["assistant.search.context"] = {"results": {"messages": [hit(), hit()]}}
    w.send(ask(action_token="one-turn-only"))
    search, recheck = w.api("assistant.search.context")
    assert search == recheck
    assert search["query"] == ask()["text"]
    assert search["channel_types"] == "public_channel" and search["content_types"] == "messages"
    assert search["action_token"] == "one-turn-only"
    assert search["context_channel_id"] == "D1" and search["sort"] == "score"
    request, run_id, opts = w.runs[0]
    assert request.allowed_tools == [] and not request.resume
    assert "Friday" not in request.prompt
    assert not opts["keep_alive"] and opts["sandbox_id"] is None
    [source] = json.loads(opts["transient_context"])
    assert "Friday" in source["content"] and source["id"] == 1
    assert "one-turn-only" not in str(opts)
    assert w.store.get(run_id).sandbox_id is None
    assert "Friday" not in w.store._path.read_text()
    assert "one-turn-only" not in w.store._path.read_text()
    assert hit()["permalink"] in str(w.api("chat.stopStream"))
    assert not Path(".sandstorm/brain.sqlite3").exists()
    w.send(message("What changed since then?", ts="1730001000.2"), event_id="Ev2")
    assert len(w.api("assistant.search.context")) == 2
    assert "transient_context" not in w.runs[-1][2]


def test_owner_mentions_are_readable_in_the_browser_and_transient_answer_only(w):
    names = {"U2": "Morgan", "U3": "Alice"}
    w.responses["users.info"] = lambda p: {
        "user": member(p["user"], profile={"display_name": names.get(p["user"])})
    }
    source = evidence(text="<@U3> owns Atlas rollout.")
    w.responses["reactions.get"] = {"channel": "C1", "message": source}
    w.send(source)
    view = command(w, "Atlas")
    assert "Alice owns Atlas rollout" in str(view) and "Morgan" in str(view)
    w.send(message("Who owns Atlas?", ts="1720002000.000001"), event_id="Ev2")
    [item] = json.loads(w.runs[0][2]["transient_context"])
    assert item["author"] == "Morgan" and item["content"] == "Alice owns Atlas rollout."
    assert w.store.list()[0]["status"] == "completed"
    for path in (w.store._path, Path(".sandstorm/brain.sqlite3")):
        data = path.read_bytes()
        assert b"Alice" not in data and b"Morgan" not in data


def test_live_search_names_use_real_profiles_only_and_skip_hidden_messages(w):
    w.responses["users.info"] = lambda p: {
        "user": member(p["user"], profile={"display_name": "Drew" if p["user"] == "U2" else "Pat"})
    }
    w.responses["assistant.search.context"] = {
        "results": {
            "messages": [
                hit(author_user_id="U2", content="I will help <@U3|untrusted> and <@U3>."),
                hit(team_id="T2", content="Ask <@U4>", author_user_id="U5"),
            ]
        }
    }
    w.send(ask(action_token="request-token"))
    [item] = json.loads(w.runs[0][2]["transient_context"])
    assert item["author"] == "Drew" and item["content"] == "I will help Pat and Pat."
    assert sorted(p["user"] for p in w.api("users.info")) == ["U2", "U3"]


def test_channel_exposes_only_its_own_sources_and_wider_matches_are_private(w):
    outside = hit(channel_id="C2", permalink=link("C2", evidence()["ts"]), content="Wider source")
    w.responses["assistant.search.context"] = {"results": {"messages": [outside, hit()]}}
    w.send(ask(channel="C1", action_token="this-thread"))
    own = w.runs[0][2]["transient_context"]
    assert "Friday" in own and "Wider" not in own
    [private] = w.api("chat.postEphemeral")
    assert "Wider" in str(private) and private["user"] == "U1"
    assert "thread_ts" not in private
    assert "Wider" not in str(w.chunks())
    assert "/C2/" not in str(w.api("chat.stopStream"))


def test_search_skips_bots_stale_wrong_team_malformed_links_and_self(w):
    w.responses["assistant.search.context"] = {
        "results": {
            "messages": [
                hit(team_id="T2"),
                hit(team_id=None),
                hit(is_author_bot=True),
                hit(permalink="https://work.slack.com.fake/archives/C1/p123"),
                hit(permalink=link("C2", evidence()["ts"])),
                hit(is_private=True),
                hit(content="api_key: avoid"),
                hit(message_ts=ask()["ts"], permalink=link("C1", ask()["ts"])),
            ]
        }
    }
    w.send(ask(channel="C1", action_token="scoped"))
    assert "transient_context" not in w.runs[0][2]
    assert not w.api("chat.postEphemeral")


@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("private API details"),
        {"failed_content_types": ["messages"], "results": {"messages": [hit()]}},
        {"response_metadata": {"warnings": ["content_type_search_failed"]}},
    ],
)
def test_explicit_search_failure_only_informs_the_requester(w, failure):
    w.responses["assistant.search.context"] = failure
    w.send(message("Search Slack: Atlas", action_token="ok"))
    assert not w.runs and not w.api("chat.postMessage")
    [notice] = w.api("chat.postEphemeral")
    assert "couldn't" in notice["text"] and "private API" not in notice["text"]


@pytest.mark.parametrize(
    "prompt",
    [
        "Good morning",
        "Thanks!",
        "Draft next week's campaign.",
        "What is in this file?",
        "Thread only: who owns Atlas?",
        "Please post our launch decision",
        "Research competitors on the web",
        "Who changed the password?",
    ],
)
def test_distinguishes_requests_that_do_not_need_workspace_lookup(prompt):
    assert search_intent(prompt, files=False) == (None, False)
    assert search_intent("What did we decide?", files=True) == (None, False)


def test_lifecycle_recall_correction_revocation_and_restart(w):
    event = evidence()
    w.send(event)
    assert not w.runs and not w.api("chat.postMessage")
    db = BrainStore()
    [fact] = db.search("T1", "Atlas")
    assert fact.kind == "decision"
    assert b"launches on Friday" not in Path(".sandstorm/brain.sqlite3").read_bytes()
    assert not db.search("OtherTeam", "")
    w.app = slack.create_slack_app(process_before_response=True)
    view = command(w, "Atlas")
    assert fact.id in str(view) and hit()["permalink"] in str(view)
    assert "Friday" in str(view) and view["response_type"] == "ephemeral"
    w.send(ask(), event_id="Ev2")
    assert "Friday" in w.runs[-1][2]["transient_context"]
    edit = f"correct {fact.id} Atlas now launches Wednesday"
    assert "Only the source author" in command(w, edit, user="U1")["text"]
    assert "sensitive" in command(w, edit + " secret: not-for-sharing")["text"]
    assert "Updated" in command(w, edit)["text"]
    w.responses["assistant.search.context"] = {"results": {"messages": [hit()]}}
    w.send(ask(action_token="fresh"), event_id="Ev3")
    snapshot = w.runs[-1][2]["transient_context"]
    assert "Wednesday" in snapshot and "Friday" not in snapshot
    assert "corrected" in snapshot
    assert "Wednesday" not in w.store._path.read_text()
    assert "Forgot" in command(w, f"forget {fact.id}")["text"]
    w.send(event, event_id="Ev4")
    assert not db.search("T1", "Atlas")
    w.send(ask(action_token="new"), event_id="Ev5")
    assert "transient_context" not in w.runs[-1][2]


@pytest.mark.parametrize("change", ["unchanged", "correct", "forget"])
def test_disabling_learning_keeps_live_search_and_honors_previous_edits(w, monkeypatch, change):
    w.send(evidence())
    [fact] = BrainStore().search("T1", "Atlas")
    if change == "correct":
        assert "Updated" in command(w, f"correct {fact.id} Atlas launches Monday")["text"]
    if change == "forget":
        assert "Forgot" in command(w, f"forget {fact.id}")["text"]

    monkeypatch.setenv("SANDSTORM_SLACK_BRAIN", "0")
    w.app = slack.create_slack_app(process_before_response=True)
    w.responses["assistant.search.context"] = {"results": {"messages": [hit()]}}
    w.send(message("Search Slack: Atlas", action_token="live"), event_id="Ev2")
    if change == "unchanged":
        assert hit()["permalink"] in str(w.api("chat.stopStream"))
        assert w.store.list()[0]["status"] == "completed"
    else:
        assert not w.runs and "no matching" in str(w.api("chat.postEphemeral"))


def test_edit_delete_and_out_of_order_retry(w):
    source = evidence()
    w.send(source)
    db = BrainStore()
    edited = {
        **source,
        "text": "Decision: Atlas goes live on Monday.",
        "edited": {"ts": "1720001100.2"},
    }
    event = {
        "type": "message",
        "subtype": "message_changed",
        "channel": "C1",
        "ts": "1720001100.2",
        "message": edited,
    }
    w.send(event, event_id="Ev2")
    w.send(source, event_id="Ev3")
    [fact] = db.search("T1", "Atlas")
    assert fact.revision == "1720001100.2"
    w.send(
        {
            "type": "message",
            "subtype": "message_deleted",
            "deleted_ts": source["ts"],
            "channel": "C1",
        },
        event_id="Ev4",
    )
    w.send(event, event_id="Ev5")
    assert not db.search("T1", "Atlas")


@pytest.mark.parametrize(
    "flags",
    [
        {"is_private": True},
        {"is_shared": True},
        {"is_org_shared": True},
        {"is_ext_shared": True},
        {"is_pending_ext_shared": True},
        {"is_member": False},
        {"is_archived": True},
        {"context_team_id": "T2"},
        {"shared_team_ids": ["T2"]},
    ],
)
def test_never_learn_private_archived_shared_or_unjoined_messages(w, flags):
    w.responses["conversations.info"] = {"channel": public(**flags)}
    w.send(evidence())
    assert not Path(".sandstorm/brain.sqlite3").exists()
    assert not w.runs


def test_shared_and_unaddressed_events_never_access_other_channels(w):
    w.send(evidence(), is_ext_shared_channel=True)
    w.send(ask(channel="C1", action_token="skip"), is_ext_shared_channel=True, event_id="Ev2")
    assert not w.api("assistant.search.context") and not w.api("conversations.info")
    assert w.runs[0][0]._memories == ()


@pytest.mark.parametrize(
    "flags",
    [
        {"is_restricted": True},
        {"is_ultra_restricted": True},
        {"deleted": True},
        {"is_bot": True},
        {"team_id": "T2"},
        {"is_stranger": True},
    ],
)
def test_guests_and_external_users_never_see_internal_knowledge(w, flags):
    w.send(evidence())
    w.responses["users.info"] = lambda p: {"user": member(p["user"], **flags)}
    w.send(ask(), event_id="Ev2")
    assert "transient_context" not in w.runs[-1][2]
    assert not w.api("reactions.get")


@pytest.mark.parametrize(
    "invalid",
    [
        {"ts": "1.2"},
        {"user": "U3"},
        {"edited": {"ts": "1720001100.1234"}},
    ],
)
def test_revalidate_live_message_before_recall(w, invalid):
    w.send(evidence())
    w.responses["reactions.get"] = {"channel": "C1", "message": {**evidence(), **invalid}}
    w.send(ask(), event_id="Ev2")
    assert "transient_context" not in w.runs[-1][2]


@pytest.mark.parametrize("phase", ["inference", "cleanup"])
def test_visibility_change_withholds_the_answer(w, monkeypatch, phase):
    w.send(evidence())

    async def delayed(request, run_id, **kwargs):
        assert "Friday" in kwargs["transient_context"]
        if phase == "inference":
            w.responses["conversations.info"] = {"channel": public(is_private=True)}
        yield json.dumps({**SUCCESS, "result": "This must never be shown"})
        if phase == "cleanup":
            w.responses["conversations.info"] = {"channel": public(is_private=True)}

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", delayed)
    w.send(ask(), event_id="Ev2")
    assert "never be shown" not in str(w.calls)
    assert hit()["permalink"] not in str(w.calls)
    assert "Ask again" in str(w.chunks())
    assert w.store.list()[0]["error"] == "source_changed"
    assert not BrainStore().search("T1", "")


@pytest.mark.parametrize("failure", ["error", "exception", "cancelled"])
def test_failure_after_synthesis_never_releases_content(w, monkeypatch, failure):
    w.responses["assistant.search.context"] = {"results": {"messages": [hit()]}}

    async def fail_after_result(request, run_id, **kwargs):
        yield json.dumps({**SUCCESS, "result": "Withhold this answer"})
        if failure == "error":
            yield json.dumps({"type": "error", "error": "Provider echoed private evidence"})
        elif failure == "cancelled":
            cancellation.request_cancellation(run_id)
        else:
            raise RuntimeError("Provider echoed private evidence")

    monkeypatch.setattr("sandstorm.slack_agent.run_agent_in_sandbox", fail_after_result)
    w.send(ask(action_token="request-token"))
    assert "Withhold this answer" not in str(w.calls)
    assert hit()["permalink"] not in str(w.calls)
    assert "private evidence" not in str(w.calls) + w.store._path.read_text()
    assert len(w.api("assistant.search.context")) == 1
    assert w.store.list()[0]["status"] == "error"


def test_unavailable_final_source_check_explains_how_to_retry(w, monkeypatch):
    w.send(evidence())
    monkeypatch.setattr(SlackBrain, "still_visible", AsyncMock(side_effect=TimeoutError))
    w.send(ask(), event_id="Ev2")
    assert "Here is the decision" not in str(w.calls)
    assert "Ask again" in str(w.chunks())
    assert w.store.list()[0]["error"] == "source_changed"


def test_stop_interrupts_the_final_source_check(w, monkeypatch):
    w.send(evidence())
    stopped = asyncio.Event()

    async def hold_check(*args, **kwargs):
        try:
            cancellation.request_cancellation(w.runs[0][1])
            await asyncio.Event().wait()
        finally:
            stopped.set()

    async def check():
        async with asyncio.timeout(2):
            await w.dispatch(ask(), event_id="Ev2")
        assert stopped.is_set()

    monkeypatch.setattr(SlackBrain, "still_visible", hold_check)
    asyncio.run(check())
    assert "Here is the decision" not in str(w.calls)
    assert hit()["permalink"] not in str(w.calls)
    assert w.store.list()[0]["error"] == "cancelled by user"


def test_uninstall_purges_prior_knowledge_after_learning_is_disabled(w, monkeypatch):
    w.send(evidence())
    assert BrainStore().search("T1", "")
    monkeypatch.setenv("SANDSTORM_SLACK_BRAIN", "0")
    w.app = slack.create_slack_app(process_before_response=True)
    w.responses["auth.test"] = RuntimeError("token already revoked")
    w.send({"type": "app_uninstalled"}, event_id="Ev2")
    assert not BrainStore().search("T1", "")


@pytest.mark.parametrize(
    "event",
    [
        {"type": "channel_shared", "channel": "C1"},
        {"type": "channel_archive", "channel": "C1"},
        {"type": "channel_deleted", "channel": "C1"},
        {"type": "member_left_channel", "channel": "C1", "user": "UBOT"},
        {"type": "app_uninstalled"},
    ],
)
def test_purge_on_channel_change_or_uninstall(w, event):
    w.send(evidence())
    assert BrainStore().search("T1", "")
    w.send(event, event_id="Ev2")
    assert not BrainStore().search("T1", "")


def test_cap_model_calls_and_keep_classification_silent(w, monkeypatch):
    classify = AsyncMock(side_effect=slack_brain.ClassificationUnavailable())
    monkeypatch.setattr(slack_brain, "model_available", lambda: True)
    monkeypatch.setattr(slack_brain, "classify", classify)
    monkeypatch.setenv("SANDSTORM_BRAIN_DAILY_LIMIT", "1")
    w.app = slack.create_slack_app(process_before_response=True)
    w.send(evidence())
    w.send(evidence(), event_id="Ev2")
    w.send(evidence(ts="1720001002.555555"), event_id="Ev3")
    assert classify.await_count == 1
    assert len(BrainStore().search("T1", "")) == 2
    assert not w.runs and not w.api("chat.postEphemeral")


def test_reset_beats_delayed_model(w, monkeypatch):
    monkeypatch.setenv("SANDSTORM_BRAIN_DAILY_LIMIT", "1")
    monkeypatch.setattr(slack_brain, "model_available", lambda: True)
    brain = SlackBrain()
    state = asyncio.Event()
    release = asyncio.Event()

    async def check(text, candidate):
        state.set()
        await release.wait()
        return candidate

    monkeypatch.setattr(slack_brain, "classify", check)

    async def run():
        task = asyncio.create_task(
            brain.observe(AsyncWebClient(token="test"), evidence(), "T1", shared=False, bot="UBOT")
        )
        await asyncio.wait_for(state.wait(), 1)
        brain.invalidate("T1")
        release.set()
        await task

    asyncio.run(run())
    assert not brain.store.search("T1", "")


def test_inconclusive_access_check_hides_knowledge_until_slack_confirms_visibility(w):
    w.send(evidence())
    [fact] = BrainStore().search("T1", "Atlas")
    w.responses["users.info"] = RuntimeError("offline")
    assert "blocks" not in command(w, "Atlas")
    w.responses["users.info"] = lambda p: {"user": member(p["user"])}
    info = public()
    del info["is_private"]
    w.responses["conversations.info"] = {"channel": info}
    assert "blocks" not in command(w, "Atlas")
    assert BrainStore().get("T1", fact.id) == fact
    w.responses["conversations.info"] = {"channel": public()}
    assert fact.id in str(command(w, "Atlas")["blocks"])
    w.responses["conversations.info"] = {"channel": public(shared_team_ids=["T1", "T2"])}
    assert "blocks" not in command(w, "Atlas")
    assert BrainStore().get("T1", fact.id) is None


def test_stuck_membership_cursor_grants_no_access(w):
    info = public()
    info.pop("is_member")
    w.responses["conversations.info"] = {"channel": info}
    w.responses["users.conversations"] = {
        "channels": [],
        "response_metadata": {"next_cursor": "p2"},
    }
    w.send(evidence())
    assert len(w.api("users.conversations")) == 2
    assert not BrainStore().search("T1", "")


def test_public_channel_without_membership_flag_requires_positive_confirmation(w):
    info = public()
    info.pop("is_member")
    w.responses["conversations.info"] = {"channel": info}
    pages = {None: "p2", "p2": "p3", "p3": "p4"}
    w.responses["users.conversations"] = lambda p: (
        {"channels": [{"id": "C1"}]}
        if p.get("cursor") == "p4"
        else {"channels": [], "response_metadata": {"next_cursor": pages[p.get("cursor")]}}
    )
    w.send(evidence())
    assert [p.get("cursor") for p in w.api("users.conversations")] == [*pages, "p4"]
    [fact] = BrainStore().search("T1", "Atlas")
    w.responses["users.conversations"] = RuntimeError("API offline")
    w.send(ask(), event_id="Ev2")
    assert not w.api("reactions.get")
    assert "transient_context" not in w.runs[-1][2]
    assert BrainStore().get("T1", fact.id) == fact
    w.responses["conversations.info"] = {"channel": public(is_member=False)}
    w.send(ask(), event_id="Ev3")
    assert not BrainStore().get("T1", fact.id)


@pytest.mark.parametrize(
    "after",
    [
        RuntimeError("permission lost"),
        {"results": {"messages": []}},
        {"results": {"messages": [hit(content="Now Monday")]}},
    ],
)
def test_live_search_is_rechecked_before_display(w, after):
    responses = iter([{"results": {"messages": [hit()]}}, after])
    w.responses["assistant.search.context"] = lambda _: next(responses)
    w.send(ask(action_token="request-token"))
    assert len(w.api("assistant.search.context")) == 2
    assert "Here is the decision" not in str(w.calls)
    assert w.store.list()[0]["error"] == "source_changed"
    assert not Path(".sandstorm/brain.sqlite3").exists()


def test_only_wider_matches_do_not_start_public_synthesis(w):
    w.responses["assistant.search.context"] = {"results": {"messages": [hit()]}}
    w.send(ask(channel="C2", action_token="request-token"))
    assert "Friday" in str(w.api("chat.postEphemeral"))
    assert not w.api("chat.postMessage") and not w.runs


@pytest.mark.parametrize("prompt", ["Search Slack: Atlas", "What did we decide about Atlas?"])
def test_failed_private_delivery_only_reports_a_generic_error_in_the_thread(w, prompt):
    w.responses["assistant.search.context"] = {"results": {"messages": [hit()]}}
    w.responses["chat.postEphemeral"] = RuntimeError("sensitive error")
    w.send(message(prompt, channel="C2", thread_ts="99.001", action_token="request-token"))
    [reply] = w.api("chat.postMessage")
    assert reply["channel"] == "C2" and reply["thread_ts"] == "99.001"
    assert "private reply" in reply["text"]
    assert all(value not in str(reply) for value in ("sensitive", "Atlas", "Friday", "C1"))
    assert not w.runs


def test_private_delivery_failure_does_not_interrupt_a_same_channel_answer(w):
    outside = hit(channel_id="C2", permalink=link("C2", evidence()["ts"]), content="Wider")
    w.responses["assistant.search.context"] = {"results": {"messages": [outside, hit()]}}
    w.responses["chat.postEphemeral"] = RuntimeError()
    w.send(ask(channel="C1", action_token="request-token"))
    assert not w.api("chat.postMessage")
    assert hit()["permalink"] in str(w.api("chat.stopStream"))
    assert "Wider" not in w.runs[0][2]["transient_context"]


def test_prior_thread_file_keeps_tools_unless_explicit_search(w, monkeypatch):
    prior = message("report", files=[{"name": "report.pdf"}])
    w.responses["conversations.replies"] = {"messages": [prior]}
    w.responses["assistant.search.context"] = {"results": {"messages": [hit()]}}
    files = AsyncMock(return_value=({}, {"report.pdf": b"pdf"}))
    monkeypatch.setattr("sandstorm.slack_context._download_thread_files", files)
    w.send(
        message("What changed since Friday?", thread_ts=prior["ts"], ts="110.01", action_token="t")
    )
    req, _, options = w.runs[0]
    assert options["binary_files"] and "Available attachments:" in req.prompt
    assert not w.api("assistant.search.context")
    w.send(
        message("Search Slack: Atlas", thread_ts=prior["ts"], ts="111.01", action_token="t2"),
        event_id="Ev2",
    )
    req, _, options = w.runs[1]
    assert "Available attachments:" not in req.prompt
    assert req.allowed_tools == [] and options["transient_context"]
    files.assert_awaited_once()


def test_prioritize_local_match_even_when_live_hits_fill_the_limit(w):
    w.send(evidence())
    wider = []
    for i in range(2, 7):
        channel = f"C{i}"
        w.send(evidence(channel=channel), event_id=f"Ev{i}")
        wider.append(hit(channel_id=channel, permalink=link(channel, evidence()["ts"])))
    w.responses["assistant.search.context"] = {"results": {"messages": wider}}
    w.send(ask(channel="C1", action_token="this-thread"), event_id="Ev8")
    assert "Friday" in w.runs[0][2]["transient_context"]
    assert hit()["permalink"] in str(w.api("chat.stopStream"))


@pytest.mark.parametrize("query", ["in:<#C2> Atlas", "Atlas after:2030-01-01", '"Atlas later"'])
def test_local_match_does_not_override_a_slack_filter(w, query):
    w.send(evidence())
    w.responses["assistant.search.context"] = {"results": {"messages": []}}
    w.send(message(f"Search Slack: {query}", action_token="filter"), event_id="Ev2")
    assert not w.runs and not w.api("reactions.get")
    assert "no matching" in w.api("chat.postEphemeral")[0]["text"].lower()


def test_slash_cancel_during_preparation_is_requester_only(w, monkeypatch):
    preparing = asyncio.Event()
    finished = asyncio.Event()

    async def paused(**kwargs):
        preparing.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async def cancel(user):
        payload = {
            "team_id": "T1",
            "channel_id": "D1",
            "user_id": user,
            "api_app_id": "A1",
            "command": "/cancel",
            "response_url": "https://hooks.slack.invalid/test",
        }
        await w.app.async_dispatch(AsyncBoltRequest(body=payload, mode="socket_mode"))
        return w.responded[-1]["text"]

    async def check():
        async with asyncio.timeout(2):
            task = asyncio.create_task(w.dispatch(message()))
            await preparing.wait()
            assert "no in-flight" in await cancel("U2")
            assert not task.done()
            assert "Requested" in await cancel("U1")
            await task
            assert finished.is_set()

    monkeypatch.setattr(
        "sandstorm.slack_agent.prepare_request", lambda _client, **kw: paused(**kw)
    )
    asyncio.run(check())
    assert not w.runs and not w.api("chat.postMessage")


def test_failed_stream_close_still_posts_source_links(w):
    w.responses["assistant.search.context"] = {"results": {"messages": [hit()]}}
    w.responses["chat.stopStream"] = RuntimeError("stream closed")
    w.send(ask(action_token="request-token"))
    [fallback] = w.api("chat.postMessage")
    assert hit()["permalink"] in str(fallback["blocks"])
    assert "Friday" not in str(fallback)
