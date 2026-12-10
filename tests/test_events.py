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
