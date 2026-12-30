import json
from dataclasses import replace
from datetime import timedelta

import pytest

from fakes import (
    NOW,
    REPO_ROOT,
    SCOPE,
    FakeGitHub,
    FakeMembers,
    FakePending,
    FakeRuns,
    InMemoryStore,
    ScriptedAgent,
    TimerHarness,
    make_event,
    make_timer_harness,
    real_policy,
)
from fakes_outbox import FakeChat, FakeDispatchQueue, FakeMessage, FakeOutbox, FakeReceiver
from proactive_agent import worker
from proactive_agent.events import InboxEvent
from proactive_agent.schedules import Schedules, ScheduleSpec, load_schedules
from proactive_agent.timers import Timer
from proactive_agent.triage import PendingEvent
from proactive_agent.turns import Final, NeedsTools, ToolCall
from proactive_agent.worker import PoisonMessage, WorkerDeps, parse_event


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


def message_for(event_id: str, project: str = "demo") -> FakeMessage:
    event = make_event(event_id, project_id=project, text=f"text {event_id}")
    return FakeMessage(event_id, [event.model_dump_json().encode()])


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)


def make_deps(
    agent: ScriptedAgent,
    runs: FakeRuns | None = None,
    timers: TimerHarness | None = None,
    pending: FakePending | None = None,
    outbox: FakeOutbox | None = None,
    dispatch: FakeDispatchQueue | None = None,
    chat: FakeChat | None = None,
    members: FakeMembers | None = None,
    github: FakeGitHub | None = None,
) -> WorkerDeps:
    return WorkerDeps(
        store=InMemoryStore(),
        agent=agent,
        runs=runs or FakeRuns(),
        timers=(timers or make_timer_harness()).service,
        pending=pending or FakePending(),
        schedules=Schedules([], {"demo": "Asia/Tokyo"}),
        outbox=outbox or FakeOutbox(),
        dispatch=dispatch or FakeDispatchQueue(),
        chat=chat or FakeChat(),
        policy=real_policy(),
        members=members or FakeMembers(),
        github=github or FakeGitHub(),
        github_scopes={"demo": SCOPE},
        clock=lambda: NOW,
    )


def handle(
    messages: list[FakeMessage], agent: ScriptedAgent, runs: FakeRuns | None = None, **kw
) -> FakeReceiver:
    receiver = FakeReceiver()
    worker._handle(receiver, "demo", messages, make_deps(agent, runs, **kw))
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


# ---- M3: タイマーと brief ----

BRIEF = ScheduleSpec("contoso", "demo", "morning-brief", "0 9 * * 1-5", "Asia/Tokyo", True, "朝")


def armed_message(harness: TimerHarness, sequence_number: int | None = None) -> FakeMessage:
    event: InboxEvent = harness.scheduler.arrive(sequence_number)
    return FakeMessage(event.event_id, [event.model_dump_json().encode()])


def make_followup(harness: TimerHarness) -> Timer:
    return harness.service.set_followup(
        "contoso", "demo", NOW + timedelta(minutes=30), "返信を見る"
    )


def pending_event(n: int, **changes) -> PendingEvent:
    base = {
        "id": f"p{n}",
        "project_id": "demo",
        "tenant_id": "contoso",
        "event_key": f"k{n}",
        "event_type": "com.github.pull_request.opened",
        "subject": f"contoso/checkout-web#{n}",
        "summary": f"PR {n} opened",
        "urgency": "normal",
        "received_at": NOW - timedelta(hours=n),
        "decision_id": f"k{n}:demo",
        "reason": "record",
    }
    return PendingEvent(**{**base, **changes})


class FailOnce(ScriptedAgent):
    """最初の応答だけ失敗する（worker が落ちたときの再配信を見る）。"""

    def respond(self, conversation_id, input):
        if not self.inputs:
            self.inputs.append(input)
            raise RuntimeError("agent down")
        return super().respond(conversation_id, input)


def test_followup_wakes_the_agent_and_is_done_after_the_run():
    harness = make_timer_harness()
    timer = make_followup(harness)
    agent = ScriptedAgent([Final("見た", None)])
    receiver = handle([armed_message(harness)], agent, timers=harness)

    assert receiver.settled == {f"{timer.id}:{timer.armed_token}": "complete"}
    assert len(agent.inputs) == 1 and "返信を見る" in agent.inputs[0]
    assert harness.store.only().status == "done"


def test_cancelled_timer_message_is_completed_without_a_run():
    harness = make_timer_harness()
    timer = make_followup(harness)
    message = armed_message(harness)
    harness.service.cancel_followup("demo", timer.id)
    agent, runs = ScriptedAgent([]), FakeRuns()

    receiver = handle([message], agent, runs, timers=harness)

    assert receiver.settled == {message.message_id: "complete"}
    assert agent.inputs == [] and runs.history == []


def test_discarded_timer_message_does_not_hold_back_the_other_events():
    harness = make_timer_harness()
    timer = make_followup(harness)
    stale = armed_message(harness)
    harness.service.cancel_followup("demo", timer.id)
    agent = ScriptedAgent([Final("ok", None)])

    receiver = handle([stale, message_for("e1")], agent, timers=harness)

    assert receiver.settled == {stale.message_id: "complete", "e1": "complete"}
    assert len(agent.inputs) == 1


def test_failed_run_abandons_the_timer_message_and_redelivery_runs_it_again():
    harness = make_timer_harness()
    make_followup(harness)
    message = armed_message(harness)
    agent = FailOnce([Final("今度は通った", None)])

    assert handle([message], agent, timers=harness).settled == {message.message_id: "abandon"}
    assert harness.store.only().status == "active"  # まだ done にしない

    assert handle([message], agent, timers=harness).settled == {message.message_id: "complete"}
    assert harness.store.only().status == "done"


def test_run_over_the_cap_dead_letters_the_message_and_closes_the_followup():
    harness = make_timer_harness()
    make_followup(harness)
    message = armed_message(harness)
    loop = NeedsTools((ToolCall("c", "memory_list", "{}"),), None)

    receiver = handle([message], ScriptedAgent([loop] * 20), timers=harness)

    assert receiver.settled == {message.message_id: "dead-letter:RunLimitExceeded"}
    assert harness.store.only().status == "done"


def test_timer_store_failure_abandons_everything_in_the_batch():
    harness = make_timer_harness()
    make_followup(harness)
    message = armed_message(harness)
    harness.store.conflicts_to_inject = 1  # Fire の書き込みがぶつかる

    receiver = handle([message, message_for("e1")], ScriptedAgent([]), timers=harness)

    assert receiver.settled == {message.message_id: "abandon", "e1": "abandon"}


def brief_harness() -> TimerHarness:
    harness = make_timer_harness()
    harness.service.sync([BRIEF])
    harness.now = harness.store.only().armed_due_at + timedelta(seconds=5)
    return harness


def test_brief_reports_unread_pending_events_and_marks_them_read_after_the_run():
    harness = brief_harness()
    message = armed_message(harness)
    pending = FakePending()
    for n in (1, 2):
        pending.add(pending_event(n))
    runs = FakeRuns()
    agent = ScriptedAgent([Final("PR が2件あります", None)])

    receiver = handle([message], agent, runs, timers=harness, pending=pending)

    prompt = agent.inputs[0]
    assert "PR 1 opened" in prompt and "PR 2 opened" in prompt and "2 unread" in prompt
    assert receiver.settled == {message.message_id: "complete"}
    assert {p.read_by for p in pending.items.values()} == {message.message_id}
    done = runs.history[-1]
    assert done.final_text == "PR が2件あります"
    assert done.pending_event_ids == ["p2", "p1"]  # 古い順（received_at）


def test_second_brief_does_not_get_what_the_first_already_reported():
    harness = brief_harness()
    pending = FakePending()
    pending.add(pending_event(1))
    first = armed_message(harness)
    handle([first], ScriptedAgent([Final("1件", None)]), timers=harness, pending=pending)

    pending.add(pending_event(2))  # 次の brief までに届いた分
    second = armed_message(harness)  # 1回目の起床で arm された次の回
    agent, runs = ScriptedAgent([Final("1件", None)]), FakeRuns()
    handle([second], agent, runs, timers=harness, pending=pending)

    assert "PR 2 opened" in agent.inputs[0] and "PR 1 opened" not in agent.inputs[0]
    assert runs.history[-1].pending_event_ids == ["p2"]


def test_failed_brief_leaves_the_events_unread_and_the_retry_gets_the_same_set():
    harness = brief_harness()
    message = armed_message(harness)
    pending = FakePending()
    pending.add(pending_event(1))
    agent = FailOnce([Final("ok", None)])

    handle([message], agent, timers=harness, pending=pending)
    assert pending.items["p1"].read_by is None

    runs = FakeRuns()
    handle([message], agent, runs, timers=harness, pending=pending)
    assert pending.items["p1"].read_by == message.message_id
    assert runs.history[-1].pending_event_ids == ["p1"]


def test_redelivered_brief_after_marking_still_sees_the_events_it_marked():
    """既読にしたあと、complete の前に落ちた。再配信された同じ回には、同じ束を見せる。"""
    harness = brief_harness()
    message = armed_message(harness)
    pending = FakePending()
    pending.add(pending_event(1))
    pending.mark_read([pending.items["p1"]], message.message_id, NOW)
    agent = ScriptedAgent([Final("ok", None)])

    handle([message], agent, timers=harness, pending=pending)

    assert "PR 1 opened" in agent.inputs[0]


def test_non_brief_run_does_not_read_or_mark_pending_events():
    pending = FakePending()
    pending.add(pending_event(1))
    agent = ScriptedAgent([Final("ok", None)])
    handle([message_for("e1")], agent, pending=pending)
    assert "PR 1 opened" not in agent.inputs[0] and "pending events" not in agent.inputs[0]
    assert pending.items["p1"].read_by is None


def test_brief_with_nothing_unread_still_runs_and_says_so():
    harness = brief_harness()
    agent = ScriptedAgent([Final("特になし", None)])
    handle([armed_message(harness)], agent, timers=harness)
    assert "0 unread" in agent.inputs[0]


def test_prompt_carries_the_current_time_in_the_project_timezone():
    agent = ScriptedAgent([Final("ok", None)])
    handle([message_for("e1")], agent)
    assert "2026-12-11T09:00:00Z (UTC), 2026-12-11T18:00:00+09:00 (Asia/Tokyo" in agent.inputs[0]


def test_the_asking_rules_of_the_project_reach_the_tools():
    """設定の決まりが run に渡らないと、質問の検査は黙って消える。"""
    (rule,) = load_schedules(REPO_ROOT / "config").asking["k2-door"]
    question = json.dumps({"thread_key": "t-1", "text": "@岡村 何時からですか？"})
    outcomes = {}
    for asking in ({"demo": (rule,)}, {}):
        agent = ScriptedAgent(
            [NeedsTools((ToolCall("c1", "post_message", question),), None, "r1"), Final("ok", None)]
        )
        deps = replace(
            make_deps(agent), schedules=Schedules([], {"demo": "Asia/Tokyo"}, asking=asking)
        )
        worker._handle(FakeReceiver(), "demo", [message_for("e1")], deps)
        outcomes[bool(asking)] = agent.branches[-1][1][0]["output"]
    assert "ask_member" in outcomes[True]
    assert outcomes[False].startswith("キューに入れた")
