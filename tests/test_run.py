import json
from zoneinfo import ZoneInfo

import pytest

from fakes import (
    NOW,
    SCOPE,
    InMemoryStore,
    ScriptedAgent,
    make_event,
    make_timer_harness,
    real_policy,
)
from fakes_outbox import FakeChat
from proactive_agent.events import InboxEvent
from proactive_agent.run import InvalidBatch, RunLimitExceeded
from proactive_agent.run import run_batch as run_batch_with
from proactive_agent.turns import AgentResponseError, Final, NeedsTools, ToolCall

CHARTER = "contoso/demo/charter.md"


def run_batch(events, store, agent, **kwargs):
    kwargs.setdefault("timers", make_timer_harness().service)
    kwargs.setdefault("chat", FakeChat())
    kwargs.setdefault("clock", lambda: NOW)
    kwargs.setdefault("policy", real_policy())
    kwargs.setdefault("github", SCOPE)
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
    # 2回目の入力は、1回目の応答につなげた function_call_output（応答の鎖。20.8）。
    assert agent.branches[0][0] == "resp_auto_0"
    assert agent.branches[0][1] == [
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
    assert len(agent.inputs) + len(agent.branches) == 4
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
        def respond_after(self, previous_response_id, input):
            raise RuntimeError("agent down")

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
    assert agent.branches[0][1][0]["output"].startswith("Error:")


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


def test_agent_can_set_a_followup_through_a_tool_round_trip():
    harness = make_timer_harness()
    agent = ScriptedAgent(
        [
            tool_turn(
                ("c1", "followup_set", {"due_at": "2026-12-11T10:00:00+00:00", "note": "PR #12"})
            ),
            Final("明日見る", "s1"),
        ]
    )

    result = run_batch([make_event("e1")], InMemoryStore(), agent, timers=harness.service)

    assert result.tool_names == ("followup_set",)
    timer = harness.store.only()
    assert (timer.project_id, timer.note, timer.status) == ("demo", "PR #12", "active")
    assert harness.scheduler.events()[0].timer_id == timer.id
    assert timer.id in agent.branches[0][1][0]["output"]


def test_prompt_has_the_current_time_and_no_pending_section_outside_a_brief():
    agent = ScriptedAgent([Final("ok", None)])
    run_batch([make_event("e1")], InMemoryStore(), agent, timezone=ZoneInfo("Asia/Tokyo"))
    prompt = agent.inputs[0]
    assert "Current time: 2026-12-11T09:00:00Z (UTC), 2026-12-11T18:00:00+09:00" in prompt
    # 曜日は書く。モデルに日付から数えさせると、平日の昼を「時間外」と読み違えた（設計書 20.32）
    assert "the project's timezone), Friday." in prompt
    assert "pending events" not in prompt


def test_every_turn_after_the_first_continues_from_the_previous_response():
    """2 ターン目以降の応答からも承認再開できるよう、往復は応答の鎖にする（設計書 20.8）。"""
    agent = ScriptedAgent(
        [
            tool_turn(("c1", "memory_list", {})),
            tool_turn(("c2", "memory_list", {})),
            Final("ok", "s1"),
        ]
    )

    run_batch([make_event("e1")], InMemoryStore(), agent)

    assert len(agent.inputs) == 1  # conversation に渡すのは最初のターンだけ
    assert [previous for previous, _ in agent.branches] == ["resp_auto_0", "resp_auto_1"]


def server_error() -> AgentResponseError:
    """hosted agent がモデルの 429 を包んで返す failed（設計書 20.19 で実測した形）。"""
    return AgentResponseError("failed", status="failed", code="server_error")


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    slept: list[float] = []
    monkeypatch.setattr("proactive_agent.run.sleep", slept.append)
    return slept


def test_a_failed_turn_is_sent_again_from_the_same_response_without_rerunning_tools(waits):
    """往復の途中の failed で run 全体をやり直さない。同じ応答から同じ出力をもう一度渡す。"""
    store = InMemoryStore()
    agent = ScriptedAgent(
        [
            tool_turn(("c1", "memory_write", {"path": "notes/a.md", "content": "一度だけ"})),
            server_error(),
            Final("ok", "s1"),
        ]
    )

    result = run_batch([make_event("e1")], store, agent)

    assert result.final_text == "ok"
    assert result.tool_names == ("memory_write",)  # ツールは 1 回だけ
    assert len(agent.branches) == 2
    assert agent.branches[0] == agent.branches[1]  # 同じ応答から、同じ出力
    assert waits == [30.0]


def test_a_turn_that_keeps_failing_gives_up_after_bounded_retries(waits):
    agent = ScriptedAgent(
        [tool_turn(("c1", "memory_list", {})), server_error(), server_error(), server_error()]
    )

    with pytest.raises(AgentResponseError):
        run_batch([make_event("e1")], InMemoryStore(), agent)

    assert len(agent.branches) == 3
    assert waits == [30.0, 60.0]
    assert agent.stopped == ["s1"]


def test_an_incomplete_response_is_not_retried(waits):
    incomplete = AgentResponseError("incomplete", status="incomplete", code=None)
    agent = ScriptedAgent([tool_turn(("c1", "memory_list", {})), incomplete])

    with pytest.raises(AgentResponseError):
        run_batch([make_event("e1")], InMemoryStore(), agent)

    assert len(agent.branches) == 1
    assert waits == []


def test_a_failed_first_turn_is_sent_again_in_a_new_conversation(waits):
    """最初のターンが failed なら、run ごと再配信する前に、新しい conversation で送り直す。"""

    class Counting(ScriptedAgent):
        started = 0

        def start_conversation(self):
            self.started += 1
            return super().start_conversation()

    agent = Counting([server_error(), Final("ok", "s1")])

    result = run_batch([make_event("e1")], InMemoryStore(), agent)

    assert result.final_text == "ok"
    assert agent.started == 2
    assert len(agent.inputs) == 2 and agent.inputs[0] == agent.inputs[1]
    assert waits == [30.0]


def test_waiting_stops_when_the_run_budget_is_spent(waits, monkeypatch):
    """1 つの run で待つ合計には上限がある（worker のロックの更新の内側に収める）。"""
    monkeypatch.setattr("proactive_agent.run.RUN_RETRY_BUDGET", 40.0)
    agent = ScriptedAgent(
        [
            tool_turn(("c1", "memory_list", {})),
            server_error(),
            tool_turn(("c2", "memory_list", {})),
            server_error(),
        ]
    )

    with pytest.raises(AgentResponseError):
        run_batch([make_event("e1")], InMemoryStore(), agent)

    assert waits == [30.0]  # 2 度目の failed は、残りの 10 秒では待たずに諦める


def member_request(thread_key: str = "ask-1") -> InboxEvent:
    return InboxEvent(
        event_id=f"m-{thread_key}",
        tenant_id="contoso",
        project_id="demo",
        kind="member_message",
        actor_id="oid-1",
        source="chat",
        received_at=NOW,
        text="今週のリリースに入りそうな PR は？",
        thread_key=thread_key,
    )


def test_a_member_request_answered_only_in_the_final_text_is_still_posted_to_its_thread():
    """答えを post_message に渡さずに終わっても、依頼した人に届く（設計書 20.32）。"""
    agent = ScriptedAgent([Final("候補は PR #35 です。", None)])
    result = run_batch([member_request()], InMemoryStore(), agent)
    assert [(p.thread_key, p.text) for p in result.posts] == [("ask-1", "候補は PR #35 です。")]


def test_a_member_request_already_answered_in_its_thread_gets_no_second_post():
    agent = ScriptedAgent(
        [
            tool_turn(("c1", "post_message", {"thread_key": "ask-1", "text": "候補は #35"})),
            Final("投稿しました。", None),
        ]
    )
    result = run_batch([member_request()], InMemoryStore(), agent)
    assert [(p.thread_key, p.text) for p in result.posts] == [("ask-1", "候補は #35")]


def test_the_final_text_of_a_run_woken_by_github_is_not_posted():
    """GitHub の出来事で起きた run の最後の応答（知らせなかった理由など）は、誰も待っていない。"""
    agent = ScriptedAgent([Final("P0 ではないので知らせませんでした。", None)])
    result = run_batch([make_event("e1")], InMemoryStore(), agent)
    assert result.posts == ()
