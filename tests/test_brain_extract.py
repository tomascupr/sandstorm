"""Multilingual shortlist and structured selection with no outbound requests."""

import asyncio
import json

import httpx2
import pytest

from sandstorm.brain_extract import (
    Candidate,
    ClassificationUnavailable,
    classify,
    local_candidate,
    model_available,
)
from sandstorm.models import PROVIDER_TOGGLE_KEYS


@pytest.mark.parametrize(
    ("text", "kind", "topics"),
    [
        ("*Decision:* We chose Aurora for checkout.", "decision", "aurora checkout"),
        ("Atlas: Ana approved the new launch date.", "decision", "atlas launch"),
        ("We agreed that CHECKOUT handles refunds.", "decision", "checkout refunds"),
        ("Rozhodli jsme se používat Atlas pro rozvoz.", "decision", "atlas rozvoz"),
        ("Wir haben Atlas für den Einkauf beschlossen.", "decision", "atlas einkauf"),
        ("<@U4|User> owns global refunds.", "owner", "global refunds"),
        ("Owner: Treasury migration — <@U0000000000>", "owner", "treasury migration"),
        ("Billing is owned by Alice", "owner", "billing"),
        ("Za expedici odpovídá Petra Nováková.", "owner", "expedici"),
        ("Tomáš má na starosti rozvoz.", "owner", "rozvoz"),
        ("Lisa ist für den Einkauf verantwortlich.", "owner", "einkauf"),
        ("Policy: refund claims must be filed within 14 days.", "process", "refund claims"),
        ("Postup: vyžádat souhlas financí.", "process", "souhlas financi"),
        ("Richtlinie: Anträge brauchen eine Freigabe.", "process", "antrage freigabe"),
        ("The source of truth for billing is Stripe.", "fact", "billing stripe"),
        ("The Atlas pilot deadline is 2026-12-29.", "fact", "atlas pilot"),
        ("Ceník pro Vídeň platí od ledna.", "fact", "cenik viden"),
        ("Die neue Preisliste gilt ab Juni.", "fact", "preisliste"),
    ],
)
def test_local_match(text, kind, topics):
    result = local_candidate(text)
    assert result.certain and result.kind == kind
    assert set(topics.split()).issubset(result.tags.split())
    assert result.subject and len(result.subject) <= 80
    assert "alice" not in result.tags and "lisa" not in result.tags and "petra" not in result.tags


@pytest.mark.parametrize(
    ("text", "tags"),
    [
        ("Owner: Treasury migration — <@U123>.", "treasury migration"),
        ("Owner: Maya manages inventory", "inventory"),
        ("Za sklad odpovídá Petr.", "sklad"),
        ("Honza odpovídá za sklad.", "sklad"),
        ("Für die Inventur ist Martin zuständig.", "inventur"),
        ("Zuständig für Einkauf sind Lisa und Max.", "einkauf"),
    ],
)
def test_owner_labels_keep_the_topic_without_the_name(text, tags):
    candidate = local_candidate(text)
    assert candidate and candidate.kind == "owner" and candidate.tags == tags


@pytest.mark.parametrize(
    ("follow_up", "topic"),
    [
        ("Jo owns the scanner test due Friday. Eli suggested another date.", "scanner test"),
        ("<@U256> owns a scanner test.", "scanner test"),
        ("The scanner test is owned by Jo.", "scanner test"),
        ("Jo owns hiring and Eli owns payroll.", "hiring"),
        ("Za sklad odpovídá Milan.", "sklad"),
        ("Petr má na starosti sklad a Eva má na starosti dopravu.", "sklad"),
        ("Für die Inventur ist Martin zuständig.", "inventur"),
        ("Owner: Alice.", ""),
    ],
)
def test_a_decision_keeps_only_the_topic_of_the_first_assignment(follow_up, topic):
    candidate = local_candidate(f"Decision: Launch Atlas. {follow_up}")
    assert candidate and candidate.kind == "decision"
    assert candidate.tags == f"launch atlas {topic}".strip()


def test_long_decision_keeps_its_subject_and_assignment_inside_the_label_budget():
    subject = "communications responsibilities"
    text = f"Decision: {subject} for international distribution partners. Jo owns incident triage."
    candidate = local_candidate(text)
    assert candidate and candidate.subject == subject
    labels = candidate.tags.split()
    assert {"incident", "triage"} <= set(labels)
    assert len(labels) <= 6 and len(candidate.tags) <= 100


@pytest.mark.parametrize(
    "text",
    [
        "Who owns billing?",
        "Maya owns billing？",
        "Who owns pricing",
        "The pricing owner is TBD",
        "Kdo odpovídá za vrácení peněz",
        "Ist der Termin beschlossen",
        "What is the decision",
        "No news.",
        "Policy discussion tomorrow.",
        "We haven't decided how to roll out Atlas.",
        "Maybe Alice owns checkout",
        "Myslim, ze za sklad odpovida Ondrej.",
        "Predbezne rozhodnuti: Sklad se stehuje do Prahy.",
        "Vorlaufiger Beschluss: Wir ziehen nach Dresden.",
        "Vorschlag: Tom ist für Einkauf verantwortlich.",
        "Návrh rozhodnutí: schválit změnu cen.",
        "Decision: send details to someone@example.com",
        "Decision: call +420 777 123 456",
        "Decision: use OPENAI_API_KEY=sample",
        "Decision: use xoxb-test",
        "Decision: paste sk-ant-secret",
        "Decision: <https://example.com/hidden>",
        "Owner: Alice",
        "Decision: " + "text " * 501,
    ],
)
def test_local_rejects_chat_or_sensitive_content(text):
    assert local_candidate(text) is None


def test_unconfirmed_match_needs_model_and_stays_sparse():
    result = local_candidate("We use Atlas for invoicing. " + "topic " * 30 + "extra " * 30)
    assert result and not result.certain
    assert "atlas" in result.tags and "invoicing" in result.tags
    assert len(result.tags.split()) <= 6 and len(result.tags) <= 100
    assert len(set(result.tags.split())) == len(result.tags.split())


@pytest.fixture
def clean_env(monkeypatch):
    for name in (
        *PROVIDER_TOGGLE_KEYS,
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "OPENROUTER_API_KEY",
        "SANDSTORM_BRAIN_BASE_URL",
        "SANDSTORM_BRAIN_API_KEY",
        "SANDSTORM_BRAIN_MODEL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "example-direct")


@pytest.mark.parametrize(
    "name",
    (
        *PROVIDER_TOGGLE_KEYS,
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_CUSTOM_HEADERS",
        "OPENROUTER_API_KEY",
        "SANDSTORM_BRAIN_BASE_URL",
    ),
)
def test_ambiguous_provider_is_unavailable(clean_env, monkeypatch, name):
    assert model_available()
    monkeypatch.setenv(name, "https://example.org")
    assert not model_available()


@pytest.mark.parametrize(
    "endpoint",
    ["http://gateway.invalid", "https://x@gateway.invalid", "https://gateway.invalid:bad"],
)
def test_invalid_endpoint_never_falls_back_to_direct_key(clean_env, monkeypatch, endpoint):
    monkeypatch.setenv("SANDSTORM_BRAIN_API_KEY", "explicit")
    monkeypatch.setenv("SANDSTORM_BRAIN_BASE_URL", endpoint)
    assert not model_available()


@pytest.fixture
def sdk(clean_env, monkeypatch):
    anthropic = pytest.importorskip("anthropic")
    original_client = anthropic.AsyncAnthropic
    requests = []

    def send(text, *, status=200, stop="end_turn"):
        def handler(request):
            requests.append(request)
            return httpx2.Response(
                status,
                json={
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "text", "text": text}],
                    "stop_reason": stop,
                    "model": "local",
                    "id": "test",
                    "usage": {"input_tokens": 1, "output_tokens": 1},
                },
            )

        def client(**kwargs):
            assert kwargs["max_retries"] == 0 and kwargs["timeout"] <= 5
            assert kwargs["open_telemetry"] is False
            http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
            return original_client(http_client=http, **kwargs)

        monkeypatch.setattr(anthropic, "AsyncAnthropic", client)
        source = "We use Atlas for refunds. <@U1234|Internal> <https://example.org/restricted>"
        return asyncio.run(classify(source, local_candidate(source)))

    return send, requests


def test_sdk_sends_scrubbed_input_and_only_selects_existing_terms(sdk):
    send, requests = sdk
    assert send('{"kind":"process","topics":[1,0]}') == Candidate(
        "process", "refunds atlas", "refunds atlas", True
    )
    (request,) = requests
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["authorization"] == "Bearer example-direct"
    body = json.loads(request.content)
    assert body["model"] == "claude-haiku-5-5"
    assert body["output_config"]["effort"] == "low"
    assert "tools" not in body and body["max_tokens"] <= 128
    assert "U1234" not in str(body) and "restricted" not in str(body)
    schema = body["output_config"]["format"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["topics"]["items"]["type"] == "integer"


def test_explicit_classifier_key_alone_selects_direct_api(monkeypatch, sdk):
    send, requests = sdk
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://default.invalid")
    monkeypatch.setenv("SANDSTORM_BRAIN_API_KEY", "example-classifier")
    assert send('{"kind":"skip","topics":[]}') is None
    (request,) = requests
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["authorization"] == "Bearer example-classifier"


def test_sdk_uses_only_explicit_key_for_custom_provider(monkeypatch, sdk):
    send, requests = sdk
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://default.invalid")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "another-provider")
    monkeypatch.setenv("SANDSTORM_BRAIN_API_KEY", "example-classifier")
    monkeypatch.setenv("SANDSTORM_BRAIN_MODEL", "custom")
    monkeypatch.setenv("SANDSTORM_BRAIN_BASE_URL", "https://classifier.invalid/api")
    assert send('{"kind":"skip","topics":[]}') is None
    (request,) = requests
    assert str(request.url) == "https://classifier.invalid/api/v1/messages"
    assert request.headers["authorization"] == "Bearer example-classifier"
    assert "x-api-key" not in request.headers
    assert json.loads(request.content)["model"] == "custom"


@pytest.mark.parametrize(
    "output",
    [
        '{"kind":"skip","topics":[]}',
        '{"kind":"owner","topics":[-1]}',
        '{"kind":"process","topics":[4]}',
        '{"kind":"fact","topics":[0],"claim":"invented"}',
        '{"kind":"fact","topics":["0"]}',
        '{"kind":"fact","topics":[0,1,0,1,0,1,0]}',
        "Invalid JSON",
    ],
)
def test_model_rejection_or_invalid_selection_never_yields_a_fact(sdk, output):
    send, _ = sdk
    assert send(output) is None


def test_refusal_and_unavailable_are_distinct(sdk, monkeypatch):
    send, requests = sdk
    assert send("Sorry, I cannot do that.", stop="refusal") is None
    assert send('{"kind":"fact","topics":[0]}', stop="max_tokens") is None
    with pytest.raises(ClassificationUnavailable) as error:
        send("sensitive provider detail", status=503)
    assert "sensitive" not in str(error.value)
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    with pytest.raises(ClassificationUnavailable):
        send("must never be called")
    assert len(requests) == 3
