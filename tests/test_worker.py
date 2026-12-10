import pytest

from fakes import make_event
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
