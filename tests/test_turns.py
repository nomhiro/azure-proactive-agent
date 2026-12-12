"""応答の形は、2026-12-10 に Japan East の hosted agent で実測したものに合わせる。"""

import pytest

from proactive_agent.turns import AgentResponseError, Final, NeedsTools, ToolCall, parse_turn


def call(call_id: str, name: str = "memory_read", args: str = '{"path":"a.md"}') -> dict:
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": args}


def output(call_id: str, text: str = "ok") -> dict:
    return {"type": "function_call_output", "call_id": call_id, "output": text}


def message(text: str) -> dict:
    return {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": text}],
    }


def response(*items: dict, status: str = "completed") -> dict:
    return {"status": status, "agent_session_id": "sess1", "output": list(items)}


def test_unpaired_function_call_is_the_workers_turn():
    turn = parse_turn(response(call("c1")))
    assert turn == NeedsTools((ToolCall("c1", "memory_read", '{"path":"a.md"}'),), "sess1")


def test_call_already_run_inside_the_agent_is_not_pending():
    items = [call("c1", "get_server_time", "{}"), output("c1"), {"type": "reasoning"}]
    turn = parse_turn(response(*items, message("終わり")))
    assert turn == Final("終わり", "sess1")


def test_call_that_failed_inside_the_agent_is_not_pending():
    turn = parse_turn(response(call("c1", "dyn", "{}"), output("c1", "Error: not found")))
    assert isinstance(turn, Final)


def test_only_unpaired_calls_are_returned_when_mixed():
    items = [call("c1", "get_server_time", "{}"), output("c1"), call("c2"), call("c3")]
    turn = parse_turn(response(*items))
    assert isinstance(turn, NeedsTools)
    assert [c.call_id for c in turn.calls] == ["c2", "c3"]


def test_missing_arguments_become_an_empty_object():
    turn = parse_turn(response({"type": "function_call", "call_id": "c1", "name": "memory_list"}))
    assert isinstance(turn, NeedsTools)
    assert turn.calls[0].arguments == "{}"


def test_final_response_joins_the_message_text():
    turn = parse_turn(response(message("前"), {"type": "reasoning"}, message("後")))
    assert turn == Final("前後", "sess1")


@pytest.mark.parametrize("status", ["failed", "incomplete", "in_progress"])
def test_response_that_did_not_complete_raises(status: str):
    with pytest.raises(AgentResponseError):
        parse_turn(response(call("c1"), status=status))


def test_failed_response_keeps_the_status_and_the_error_code():
    """hosted agent は、モデルの 429 などを server_error の failed にして返す（設計書 20.19）。"""
    body = response(status="failed") | {
        "error": {"code": "server_error", "message": "An internal server error occurred."}
    }
    with pytest.raises(AgentResponseError) as raised:
        parse_turn(body)
    assert (raised.value.status, raised.value.code) == ("failed", "server_error")
