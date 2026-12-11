import json
from dataclasses import dataclass, field

import pytest

from fakes import FakeRuns, InMemoryStore, ScriptedAgent, make_event
from proactive_agent import worker
from proactive_agent.turns import Final, NeedsTools, ToolCall
from proactive_agent.worker import PoisonMessage, parse_event


def test_event_body_is_parsed_when_it_matches_the_session():
    event = make_event("e1", project_id="demo", text="本文")
    assert parse_event(event.model_dump_json().encode(), "demo") == event


def test_event_for_another_project_is_poison():
    body = make_event("e1", project_id="a").model_dump_json().encode()
    with pytest.raises(PoisonMessage):
        parse_event(body, "b")


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"event_id": 1}'])
def test_unreadable_body_is_poison(body: bytes):
    with pytest.raises(PoisonMessage):
        parse_event(body, "demo")


@dataclass
class FakeMessage:
    message_id: str
    body: list[bytes]
    delivery_count: int = 0


@dataclass
class FakeReceiver:
    """決済の結果（complete / abandon / dead-letter）だけを記録する。"""

    settled: dict[str, str] = field(default_factory=dict)

    def complete_message(self, m: FakeMessage) -> None:
        self.settled[m.message_id] = "complete"

    def abandon_message(self, m: FakeMessage) -> None:
        self.settled[m.message_id] = "abandon"

    def dead_letter_message(self, m: FakeMessage, reason: str, error_description: str) -> None:
        self.settled[m.message_id] = f"dead-letter:{reason}"


def message_for(event_id: str, project: str = "demo") -> FakeMessage:
    event = make_event(event_id, project_id=project, text=f"text {event_id}")
    return FakeMessage(event_id, [event.model_dump_json().encode()])


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)


def handle(
    messages: list[FakeMessage], agent: ScriptedAgent, runs: FakeRuns | None = None
) -> FakeReceiver:
    receiver = FakeReceiver()
    worker._handle(receiver, "demo", messages, InMemoryStore(), agent, runs or FakeRuns())
    return receiver


def test_all_messages_of_a_successful_run_are_completed_after_one_agent_run():
    agent = ScriptedAgent([Final("ok", None)])
    receiver = handle([message_for("e1"), message_for("e2")], agent)
    assert receiver.settled == {"e1": "complete", "e2": "complete"}
    assert len(agent.inputs) == 1


def test_failed_run_abandons_every_message_so_they_are_redelivered():
    class Failing(ScriptedAgent):
        def respond(self, conversation_id, input):
            raise RuntimeError("agent down")

    receiver = handle([message_for("e1"), message_for("e2")], Failing([]))
    assert receiver.settled == {"e1": "abandon", "e2": "abandon"}


def test_run_over_the_round_trip_cap_is_dead_lettered_not_retried():
    loop = NeedsTools((ToolCall("c", "memory_list", "{}"),), None)
    agent = ScriptedAgent([loop] * 20)
    receiver = handle([message_for("e1")], agent)
    assert receiver.settled == {"e1": "dead-letter:RunLimitExceeded"}


def test_unreadable_message_is_dead_lettered_and_the_rest_still_run():
    bad = FakeMessage("bad", [json.dumps({"nope": 1}).encode()])
    agent = ScriptedAgent([Final("ok", None)])
    receiver = handle([bad, message_for("e1")], agent)
    assert receiver.settled == {"bad": "dead-letter:PoisonMessage", "e1": "complete"}


def test_message_for_another_project_is_dead_lettered():
    receiver = handle([message_for("e1", project="other")], ScriptedAgent([]))
    assert receiver.settled == {"e1": "dead-letter:PoisonMessage"}


def test_run_is_recorded_as_started_then_completed_with_its_event_keys():
    runs = FakeRuns()
    event = make_event("e1", text="t").model_copy(update={"event_key": "key-1"})
    message = FakeMessage("e1", [event.model_dump_json().encode()])
    handle([message], ScriptedAgent([Final("ok", None)]), runs)

    assert runs.statuses == ["started", "completed"]
    done = runs.history[-1]
    assert (done.project_id, done.event_ids, done.event_keys) == ("demo", ["e1"], ["key-1"])
    assert done.round_trips == 0 and done.finished_at is not None


def test_failed_run_is_recorded_as_failed_with_the_error():
    class Failing(ScriptedAgent):
        def respond(self, conversation_id, input):
            raise RuntimeError("agent down")

    runs = FakeRuns()
    handle([message_for("e1")], Failing([]), runs)
    assert runs.statuses == ["started", "failed"]
    assert "agent down" in runs.history[-1].error


def test_run_still_completes_when_the_record_cannot_be_written():
    receiver = handle([message_for("e1")], ScriptedAgent([Final("ok", None)]), FakeRuns(fail=True))
    assert receiver.settled == {"e1": "complete"}
