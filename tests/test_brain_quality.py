"""Local regression corpus of fictional Slack messages in English, Czech and German."""

import json
from pathlib import Path

from sandstorm.brain import BrainStore
from sandstorm.brain_extract import local_candidate

SAMPLE = json.loads(
    Path(__file__).with_name("fixtures").joinpath("brain_quality.json").read_text(encoding="utf-8")
)


def test_ambiguous_and_temporary_messages_are_never_learned_locally():
    for text in SAMPLE["skip"]:
        candidate = local_candidate(text)
        assert not candidate or not candidate.certain, text


def _learn(store, timestamp, kind, message):
    candidate = local_candidate(message)
    assert candidate and candidate.certain and candidate.kind == kind, message
    return store.observe(
        "T1",
        "C1",
        timestamp,
        revision=timestamp,
        author_id="U1",
        kind=candidate.kind,
        text=candidate.tags,
        subject=candidate.subject,
    )


def test_questions_retrieve_the_right_source_among_other_updates(tmp_path):
    store = BrainStore(tmp_path / "brain.sqlite3")
    sources = [
        (_learn(store, str(i), item["kind"], item["message"]), item)
        for i, item in enumerate(SAMPLE["keep"], 1)
    ]

    # Questions compete with other messages on the same topics. For the
    # date-only question, the decision and the owner's update have identical topics.
    for source, example in sources:
        question = example["question"]
        matches = store.search("T1", question, limit=example.get("max_rank", 1))
        assert source in matches, question


def test_bundled_decision_can_be_found_by_the_assigned_task_without_slack_search(tmp_path):
    store = BrainStore(tmp_path / "brain.sqlite3")
    sample = Path(__file__).resolve().parents[1] / "examples/company-agent/decision.json"
    message = json.loads(sample.read_text(encoding="utf-8"))["message"]["text"]
    decision = _learn(store, "1", "decision", message)
    _learn(store, "2", "owner", "Alex owns scanner maintenance.")

    assert store.search("T1", "Who owns the scanner test?", limit=1) == [decision]
    assert store.search("T1", "What did we decide about pickup lockers?") == [decision]
    assert decision.subject == "pilot pickup"
    assert len(decision.text.split()) <= 6
    assert not {"jo", "eli", "owns", "suggested"} & set(decision.text.split())
