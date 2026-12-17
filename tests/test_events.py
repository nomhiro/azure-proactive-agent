import json

import pytest
from pydantic import ValidationError

from fakes import make_event
from proactive_agent.events import InboxEvent


def test_event_survives_a_json_round_trip():
    event = make_event("e1", text="本文")
    assert InboxEvent.model_validate_json(event.model_dump_json()) == event


def test_unknown_fields_are_rejected():
    payload = make_event("e1").model_dump_json()[:-1] + ',"surprise":1}'
    with pytest.raises(ValidationError):
        InboxEvent.model_validate_json(payload)


def test_unknown_kind_is_rejected():
    payload = make_event("e1").model_dump_json().replace('"source"', '"mystery"', 1)
    with pytest.raises(ValidationError):
        InboxEvent.model_validate_json(payload)


def test_a_source_event_may_carry_the_thread_of_a_chat_message_triage_woke():
    event = make_event("e1").model_copy(update={"thread_key": "m-1"})
    assert InboxEvent.model_validate_json(event.model_dump_json()).thread_key == "m-1"


TIMER_FIELDS = {"timer_id": "fu-1", "arm_token": "t1", "due_at": "2026-12-17T00:30:00Z"}
APPROVAL_FIELDS = {
    "actor_id": "oid-1",
    "suspension_id": "s1",
    "call_id": "c1",
    "decision": "approve",
}


@pytest.mark.parametrize(
    ("kind", "extra", "thread_key"),
    [
        ("source", {}, "Not A Key"),
        ("timer", TIMER_FIELDS, "m-1"),
        ("approval_result", APPROVAL_FIELDS, "m-1"),
    ],
)
def test_a_thread_key_is_refused_when_malformed_or_on_a_kind_without_threads(
    kind, extra, thread_key
):
    payload = json.loads(make_event("e1").model_dump_json()) | {"kind": kind, **extra}
    InboxEvent.model_validate(payload)  # thread_key がなければ通る
    with pytest.raises(ValidationError, match="thread_key"):
        InboxEvent.model_validate(payload | {"thread_key": thread_key})
