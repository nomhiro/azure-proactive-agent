from dataclasses import dataclass, field

import pytest

from fakes import github_event, make_harness
from proactive_agent import triage_worker
from proactive_agent.ingest_app import events_message_id
from proactive_agent.triage_worker import PoisonMessage, handle_message, parse_event


@dataclass
class FakeMessage:
    message_id: str
    body: list[bytes]
    sequence_number: int = 1
    delivery_count: int = 0


@dataclass
class FakeReceiver:
    settled: dict[str, str] = field(default_factory=dict)

    def complete_message(self, m: FakeMessage) -> None:
        self.settled[m.message_id] = "complete"

    def abandon_message(self, m: FakeMessage) -> None:
        self.settled[m.message_id] = "abandon"

    def dead_letter_message(self, m: FakeMessage, reason: str, error_description: str) -> None:
        self.settled[m.message_id] = f"dead-letter:{reason}"


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(triage_worker.time, "sleep", lambda _: None)


def message_for(sample: str, seq: int = 1, **kwargs) -> FakeMessage:
    event = github_event(sample, **kwargs)
    return FakeMessage(
        events_message_id(event.event_key), [event.model_dump_json(exclude_none=True).encode()], seq
    )


def test_decided_event_is_completed_and_its_decision_is_logged():
    h = make_harness()
    receiver = FakeReceiver()
    message = message_for("ci-failed")
    handle_message(receiver, message, h.deps)
    assert receiver.settled == {message.message_id: "complete"}
    assert len(h.decisions.docs) == 1 and len(h.inbox.sent) == 1


def test_failed_decision_is_abandoned_for_redelivery_and_resumes_from_the_saved_decision():
    h = make_harness()
    receiver = FakeReceiver()
    message = message_for("untriaged-bug", seq=4)
    h.inbox.fail_next = True
    handle_message(receiver, message, h.deps)
    assert receiver.settled == {message.message_id: "abandon"}

    handle_message(receiver, message, h.deps)
    assert receiver.settled == {message.message_id: "complete"}
    assert len(h.model.calls) == 1 and len(h.inbox.sent) == 1


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"source": "github"}'])
def test_unreadable_body_is_dead_lettered(body):
    h = make_harness()
    receiver = FakeReceiver()
    handle_message(receiver, FakeMessage("m", [body]), h.deps)
    assert receiver.settled == {"m": "dead-letter:PoisonMessage"}


def test_message_id_that_does_not_start_with_the_event_key_is_poison():
    event = github_event("push")
    with pytest.raises(PoisonMessage):
        parse_event(event.model_dump_json().encode(), "someone-elses-id")


def test_message_id_from_ingest_is_accepted():
    event = github_event("push")
    assert (
        parse_event(event.model_dump_json().encode(), events_message_id(event.event_key)) == event
    )
