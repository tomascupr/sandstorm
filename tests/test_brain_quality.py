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


def test_questions_retrieve_the_right_source_among_other_updates(tmp_path):
    store = BrainStore(tmp_path / "brain.sqlite3")
    sources = []
    for i, example in enumerate(SAMPLE["keep"], 1):
        candidate = local_candidate(example["message"])
        assert candidate and candidate.certain and candidate.kind == example["kind"], example
        source = store.observe(
            "T1",
            "C1",
            str(i),
            revision=str(i),
            author_id="U1",
            kind=candidate.kind,
            text=candidate.tags,
            subject=candidate.subject,
        )
        sources.append((source, example))

    # Questions compete with other messages on the same topics. For the
    # date-only question, the decision and the owner's update have identical topics.
    for source, example in sources:
        question = example["question"]
        matches = store.search("T1", question, limit=example.get("max_rank", 1))
        assert source in matches, question
