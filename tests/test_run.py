import json

import pytest

from fakes import NOW, InMemoryStore, ScriptedAgent, make_event, make_timer_harness
from proactive_agent.run import InvalidBatch, RunLimitExceeded
from proactive_agent.run import run_batch as run_batch_with
from proactive_agent.turns import Final, NeedsTools, ToolCall

CHARTER = "contoso/demo/charter.md"


def run_batch(events, store, agent, **kwargs):
    kwargs.setdefault("timers", make_timer_harness().service)
    kwargs.setdefault("clock", lambda: NOW)
    return run_batch_with(events, store, agent, **kwargs)


def tool_turn(*calls: tuple[str, str, dict], session: str = "s1") -> NeedsTools:
    return NeedsTools(tuple(ToolCall(cid, name, json.dumps(a)) for cid, name, a in calls), session)


def test_agent_reads_and_writes_memory_through_function_call_round_trips():
    store = InMemoryStore({CHARTER: "# 目的\n決済画面の移行"})
    agent = ScriptedAgent(
        [
            tool_turn(("c1", "memory_read", {"path": "charter.md"})),
            tool_turn(("c2", "memory_write", {"path": "notes/a.md", "content": "メモ"})),
            Final("記録した", "s1"),
        ]
    )

    result = run_batch([make_event("e1", text="PR が止まっている")], store, agent)

    assert result.final_text == "記録した"
    assert result.round_trips == 2
    assert result.tool_names == ("memory_read", "memory_write")
    assert store.files["contoso/demo/notes/a.md"] == "メモ"
    # 2回目の入力は、1回目の呼び出しに対する function_call_output。
    assert agent.inputs[1] == [
        {"type": "function_call_output", "call_id": "c1", "output": "# 目的\n決済画面の移行"}
    ]


def test_first_prompt_carries_charter_index_and_every_event():
    store = InMemoryStore({CHARTER: "憲章の本文", "contoso/demo/index.md": "目次の本文"})
    agent = ScriptedAgent([Final("ok", None)])

    run_batch([make_event("e1", text="一件目"), make_event("e2", text="二件目")], store, agent)

    prompt = agent.inputs[0]
    assert isinstance(prompt, str)
    for expected in ("憲章の本文", "目次の本文", "一件目", "二件目"):
        assert expected in prompt


def test_two_events_of_one_project_are_handled_in_a_single_agent_run():
    agent = ScriptedAgent([Final("ok", "s1")])
    run_batch([make_event("e1"), make_event("e2")], InMemoryStore(), agent)
    assert len(agent.inputs) == 1


def test_duplicate_event_ids_are_handled_once():
    agent = ScriptedAgent([Final("ok", None)])
    run_batch(
        [make_event("e1", text="同じ"), make_event("e1", text="同じ")], InMemoryStore(), agent
    )
    assert agent.inputs[0].count("同じ") == 1


def test_run_id_does_not_depend_on_event_order():
    ids = []
    for events in ([make_event("e1"), make_event("e2")], [make_event("e2"), make_event("e1")]):
        ids.append(run_batch(events, InMemoryStore(), ScriptedAgent([Final("", None)])).run_id)
    assert ids[0] == ids[1]


def test_round_trip_cap_aborts_the_run_and_stops_the_session():
    endless = [tool_turn((f"c{i}", "memory_list", {})) for i in range(20)]
    agent = ScriptedAgent(endless)

    with pytest.raises(RunLimitExceeded):
        run_batch([make_event("e1")], InMemoryStore(), agent, max_round_trips=3)

    # 最初の応答 + 3回の往復 + 上限を超えた4回目の応答まで。
    assert len(agent.inputs) == 4
    assert agent.stopped == ["s1"]


def test_run_at_exactly_the_cap_succeeds():
    agent = ScriptedAgent(
        [
            tool_turn(("c1", "memory_list", {})),
            tool_turn(("c2", "memory_list", {})),
            Final("ok", "s1"),
        ]
    )
    assert run_batch([make_event("e1")], InMemoryStore(), agent, max_round_trips=2).round_trips == 2


def test_sessions_are_stopped_even_when_the_agent_fails():
    class Failing(ScriptedAgent):
        def respond(self, conversation_id, input):
            if self.inputs:
                raise RuntimeError("agent down")
            return super().respond(conversation_id, input)

    agent = Failing([tool_turn(("c1", "memory_list", {}))])

    with pytest.raises(RuntimeError):
        run_batch([make_event("e1")], InMemoryStore(), agent)

    assert agent.stopped == ["s1"]


def test_a_failure_to_stop_the_session_does_not_fail_the_run():
    class CannotStop(ScriptedAgent):
        def stop_session(self, session_id):
            raise RuntimeError("stop failed")

    result = run_batch([make_event("e1")], InMemoryStore(), CannotStop([Final("ok", "s1")]))
    assert result.final_text == "ok"


def test_memory_error_is_returned_to_the_model_and_the_run_continues():
    store = InMemoryStore({CHARTER: "原本"})
    agent = ScriptedAgent(
        [
            tool_turn(("c1", "memory_write", {"path": "charter.md", "content": "改ざん"})),
            Final("諦めた", None),
        ]
    )

    run_batch([make_event("e1")], store, agent)

    assert store.files[CHARTER] == "原本"
    assert agent.inputs[1][0]["output"].startswith("Error:")


def test_events_of_different_projects_are_rejected():
    with pytest.raises(InvalidBatch):
        run_batch(
            [make_event("e1", project_id="a"), make_event("e2", project_id="b")],
            InMemoryStore(),
            ScriptedAgent([]),
        )


def test_empty_batch_is_rejected():
    with pytest.raises(InvalidBatch):
        run_batch([], InMemoryStore(), ScriptedAgent([]))
