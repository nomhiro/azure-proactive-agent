"""承認の流れ（M5、設計書 18章）。worker に偽の Service Bus メッセージを渡して、振る舞いを確かめる。

見るのは、外から見えること。何が outbox に書かれたか、模擬の GitHub に何が書かれたか、エージェントが
どの応答から再開されたか、どのメッセージがどう決済されたか。
"""

import json
import logging
from datetime import datetime, timedelta

import pytest

from fakes import (
    NOW,
    SCOPE,
    FakeGitHub,
    FakeMembers,
    FakeRuns,
    ScriptedAgent,
    make_event,
    real_policy,
)
from fakes_outbox import FakeChat, FakeDispatchQueue, FakeMessage, FakeOutbox, FakeReceiver
from proactive_agent import worker
from proactive_agent.approvals import Suspension, parse_approvals
from proactive_agent.events import InboxEvent
from proactive_agent.run import resume_run
from proactive_agent.tools import GATED_TOOLS
from proactive_agent.turns import AgentResponseError, Final, NeedsTools, ToolCall
from test_worker import make_deps

REPO = "contoso/demo-app"
LEADER = "oid-leader"
MEMBER = "oid-member"
STRANGER = "oid-stranger"


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)


def comment(call_id: str = "g1", *, thread_key: str = "pr-42", **overrides) -> ToolCall:
    args = {"repo": REPO, "number": 42, "body": "レビューをお願いします", "thread_key": thread_key}
    return ToolCall(call_id, "github_comment", json.dumps({**args, **overrides}))


def assignees(call_id: str = "g2", *, thread_key: str = "pr-42") -> ToolCall:
    args = {"repo": REPO, "number": 42, "assignees": ["hana", "ken"], "thread_key": thread_key}
    return ToolCall(call_id, "github_set_assignees", json.dumps(args))


def post(call_id: str, text: str, thread_key: str = "pr-42") -> ToolCall:
    return ToolCall(call_id, "post_message", json.dumps({"thread_key": thread_key, "text": text}))


def event_message(event: InboxEvent) -> FakeMessage:
    return FakeMessage(event.event_id, [event.model_dump_json(exclude_none=True).encode()])


def approval_event(
    suspension_id: str,
    call_id: str,
    decision: str = "approve",
    actor: str = LEADER,
    event_id: str = "ap-1",
) -> InboxEvent:
    return InboxEvent(
        event_id=event_id,
        tenant_id="contoso",
        project_id="demo",
        kind="approval_result",
        actor_id=actor,
        source="test",
        received_at=NOW,
        suspension_id=suspension_id,
        call_id=call_id,
        decision=decision,
    )


class Rig:
    """worker の周りの偽物一式。同じ rig で何度か処理して、承認と再配信を再現する。"""

    def __init__(self) -> None:
        self.outbox = FakeOutbox()
        self.dispatch = FakeDispatchQueue()
        self.chat = FakeChat()
        self.runs = FakeRuns()
        self.members = FakeMembers()
        self.github = FakeGitHub()
        self.members.put("demo", LEADER, "leader")
        self.members.put("demo", MEMBER, "member")
        self.clock_now = NOW

    def handle(self, messages: list[FakeMessage], agent: ScriptedAgent) -> FakeReceiver:
        receiver = FakeReceiver()
        deps = make_deps(
            agent,
            self.runs,
            outbox=self.outbox,
            dispatch=self.dispatch,
            chat=self.chat,
            members=self.members,
            github=self.github,
        )
        object.__setattr__(deps, "clock", lambda: self.clock_now)
        worker._handle(receiver, "demo", messages, deps)
        return receiver

    def suspend(self, *calls: ToolCall, response_id: str = "resp_1") -> Suspension:
        """メンバーの依頼で、エージェントが承認の要る呼び出しをして、run が中断した状態にする。"""
        agent = ScriptedAgent([NeedsTools(calls, "s1", response_id)])
        receiver = self.handle([event_message(make_event("e1", text="PR にコメントして"))], agent)
        assert receiver.settled == {"e1": "complete"}
        return self.only_suspension()

    def only_suspension(self) -> Suspension:
        (suspension,) = self.outbox.suspensions.values()
        return suspension

    def cards(self) -> list:
        return [m for m in self.outbox.rows.values() if m.approval is not None]

    def texts(self, thread_key: str) -> list[str]:
        rows = sorted(self.outbox.rows.values(), key=lambda m: (m.created_at, m.run_id, m.seq))
        return [m.text for m in rows if m.thread_key == thread_key]


# ---- 承認待ちになる ----


def test_gated_call_is_not_executed_and_shows_a_card_with_the_stored_arguments():
    rig = Rig()
    agent = ScriptedAgent(
        [
            NeedsTools(
                (comment(body="本文の全文です。" * 3), post("p1", "確認します")), "s1", "resp_1"
            )
        ]
    )

    receiver = rig.handle([event_message(make_event("e1", text="PR にコメントして"))], agent)

    assert receiver.settled == {"e1": "complete"}
    assert rig.github.rows == {} and rig.github.calls == []
    suspension = rig.only_suspension()
    assert (suspension.status, suspension.response_id) == ("waiting", "resp_1")
    (call,) = suspension.calls
    assert (call.call_id, call.status, call.approver_role) == ("g1", "pending", "leader")
    assert json.loads(call.arguments) == {
        "repo": REPO,
        "number": 42,
        "body": "本文の全文です。" * 3,
    }
    # 同じターンの allow のツールは実行して、出力を取っておく。投稿は run の投稿として出る
    assert [o["call_id"] for o in suspension.ready_outputs] == ["p1"]
    (card,) = rig.cards()
    assert card.thread_key == "pr-42" and card.approval.call_id == "g1"
    assert card.approval.body == "本文の全文です。" * 3 and card.approval.number == 42
    assert "leader" in card.text and "本文の全文です。" in card.text
    assert [m.text for m in rig.outbox.rows.values() if m.approval is None] == ["確認します"]
    (receipt,) = rig.outbox.receipts.values()
    assert receipt.outbox_ids == [
        m.id for m in sorted(rig.outbox.rows.values(), key=lambda m: m.seq)
    ]
    assert rig.runs.statuses == ["started", "suspended"]
    assert rig.dispatch.ids() == receipt.outbox_ids


def test_suspension_card_and_receipt_are_written_together_or_not_at_all():
    rig = Rig()
    rig.outbox.fail_commit = True
    agent = ScriptedAgent([NeedsTools((comment(),), "s1", "resp_1")])

    receiver = rig.handle([event_message(make_event("e1", text="x"))], agent)

    assert receiver.settled == {"e1": "abandon"}
    assert rig.outbox.suspensions == {} and rig.outbox.rows == {} and rig.outbox.receipts == {}


@pytest.mark.parametrize(
    "bad",
    [
        {"repo": "someone/else"},
        {"number": 0},
        {"number": "42"},
        {"number": True},
        {"body": "   "},
        {"body": "あ" * 4001},
        {"thread_key": "Not Valid"},
    ],
)
def test_invalid_arguments_return_an_error_to_the_model_and_make_no_suspension(bad):
    rig = Rig()
    agent = ScriptedAgent(
        [NeedsTools((comment(**bad),), "s1", "resp_1"), Final("あきらめた", "s1", "resp_2")]
    )

    receiver = rig.handle([event_message(make_event("e1", text="x"))], agent)

    assert receiver.settled == {"e1": "complete"}
    assert rig.outbox.suspensions == {} and rig.cards() == []
    (output,) = agent.branches[0][1]
    assert output["output"].startswith("Error:")
    assert rig.runs.statuses == ["started", "completed"]


def test_invalid_assignees_are_rejected_before_a_card_is_made():
    rig = Rig()
    bad = ToolCall(
        "g2",
        "github_set_assignees",
        json.dumps(
            {"repo": REPO, "number": 1, "assignees": ["ok", "has space"], "thread_key": "t"}
        ),
    )
    agent = ScriptedAgent([NeedsTools((bad,), "s1", "r1"), Final("", "s1", "r2")])
    rig.handle([event_message(make_event("e1", text="x"))], agent)
    assert rig.outbox.suspensions == {} and agent.branches[0][1][0]["output"].startswith("Error:")


def test_a_valid_and_an_invalid_gated_call_in_one_turn_suspend_only_the_valid_one():
    rig = Rig()
    agent = ScriptedAgent([NeedsTools((comment("g1"), comment("g2", number=-1)), "s1", "resp_1")])
    rig.handle([event_message(make_event("e1", text="x"))], agent)
    suspension = rig.only_suspension()
    assert [c.call_id for c in suspension.calls] == ["g1"]
    assert [o["call_id"] for o in suspension.ready_outputs] == ["g2"]
    assert suspension.ready_outputs[0]["output"].startswith("Error:")


# ---- ロールのない承認は実行されない ----


@pytest.mark.parametrize(("actor", "reason"), [(MEMBER, "missing_role"), (STRANGER, "not_member")])
def test_approval_without_the_role_is_refused_without_calling_the_agent(actor, reason, caplog):
    rig = Rig()
    suspension = rig.suspend(comment())
    agent = ScriptedAgent([])  # 呼ばれたら pop で落ちる
    caplog.set_level(logging.INFO)

    receiver = rig.handle(
        [event_message(approval_event(suspension.id, "g1", actor=actor, event_id="ap-1"))], agent
    )

    assert receiver.settled == {"ap-1": "complete"}
    assert agent.inputs == [] and agent.branches == []
    assert rig.github.rows == {}
    stored = rig.only_suspension()
    (call,) = stored.calls
    assert call.status == "pending" and stored.status == "waiting"
    (denial,) = call.denials
    assert (denial.reason, denial.actor_id, denial.event_id) == (reason, actor, "ap-1")
    assert any("承認できません" in t and "leader" in t for t in rig.texts("pr-42"))
    assert "承認を拒否" in caplog.text and reason in caplog.text
    assert actor not in caplog.text  # oid の全体はログに出さない
    assert [r for r in rig.runs.history if r.event_ids == ["ap-1"]] == []


def test_a_denied_person_cannot_approve_later_by_trying_again_but_the_leader_still_can():
    rig = Rig()
    suspension = rig.suspend(comment())
    rig.handle(
        [event_message(approval_event(suspension.id, "g1", actor=MEMBER, event_id="ap-1"))],
        ScriptedAgent([]),
    )
    agent = ScriptedAgent([Final("コメントしました", "s2", "resp_2")])

    rig.handle([event_message(approval_event(suspension.id, "g1", event_id="ap-2"))], agent)

    assert list(rig.github.rows) == ["g1"]
    assert rig.only_suspension().calls[0].status == "approved"


def test_role_comes_from_the_policy_per_project_override():
    rig = Rig()
    rig.members.put("demo", "oid-pm", "pm")
    policy = parse_approvals(
        {
            "roles": ["leader", "pm", "member"],
            "defaults": {"github_comment": "leader", "github_set_assignees": "leader"},
            "projects": {"demo": {"github_comment": "pm"}},
        },
        GATED_TOOLS,
    )
    assert policy.role_for("demo", "github_comment") == "pm"
    assert policy.role_for("demo", "github_set_assignees") == "leader"
    assert policy.role_for("other", "github_comment") == "leader"


# ---- 承認すると1回だけ実行して再開する ----


def test_approval_executes_once_and_resumes_from_the_stored_response():
    rig = Rig()
    suspension = rig.suspend(comment(), post("p1", "確認します"), response_id="resp_1")
    agent = ScriptedAgent(
        [
            NeedsTools((post("p2", "コメントしました"),), "s2", "resp_2"),
            Final("done", "s2", "resp_3"),
        ]
    )

    receiver = rig.handle([event_message(approval_event(suspension.id, "g1"))], agent)

    assert receiver.settled == {"ap-1": "complete"}
    assert list(rig.github.rows) == ["g1"] and rig.github.calls == ["g1"]
    assert agent.inputs == []  # 会話には渡さない
    first_previous, first_outputs = agent.branches[0]
    assert first_previous == "resp_1"
    assert {o["call_id"] for o in first_outputs} == {"p1", "g1"}
    gated_output = next(o for o in first_outputs if o["call_id"] == "g1")["output"]
    assert "Done: github_comment g1" in gated_output and "pr-42" in gated_output
    assert agent.branches[1][0] == "resp_2"  # 続きは直前の応答につなぐ
    stored = rig.only_suspension()
    assert stored.status == "resumed" and stored.calls[0].status == "approved"
    assert stored.calls[0].decided_by == LEADER and stored.calls[0].output == gated_output
    assert "コメントしました" in rig.texts("pr-42")
    assert rig.runs.statuses[-1] == "completed"
    assert agent.stopped == ["s2"]


def test_a_failed_resume_is_sent_again_and_the_approved_call_runs_once(monkeypatch):
    """再開の最初の応答が failed（モデルの 429。設計書 20.19）でも、待って同じ応答から送り直す。"""
    monkeypatch.setattr("proactive_agent.run.sleep", lambda seconds: None)
    rig = Rig()
    suspension = rig.suspend(comment(), response_id="resp_1")
    failed = AgentResponseError("failed", status="failed", code="server_error")
    agent = ScriptedAgent([failed, Final("done", "s2", "resp_2")])

    receiver = rig.handle([event_message(approval_event(suspension.id, "g1"))], agent)

    assert receiver.settled == {"ap-1": "complete"}
    assert rig.github.calls == ["g1"]  # 送り直しても、実行は 1 回
    assert [previous for previous, _ in agent.branches] == ["resp_1", "resp_1"]
    assert agent.branches[0][1] == agent.branches[1][1]
    assert rig.runs.statuses[-1] == "completed"


def test_second_approval_with_a_new_event_id_does_nothing(caplog):
    rig = Rig()
    suspension = rig.suspend(comment())
    rig.handle(
        [event_message(approval_event(suspension.id, "g1"))],
        ScriptedAgent([Final("ok", "s2", "resp_2")]),
    )
    caplog.set_level(logging.INFO)
    again = ScriptedAgent([])

    receiver = rig.handle(
        [event_message(approval_event(suspension.id, "g1", event_id="ap-2"))], again
    )

    assert receiver.settled == {"ap-2": "complete"}
    assert rig.github.calls == ["g1"] and again.branches == []
    assert "pending でない" in caplog.text and "status=approved" in caplog.text


def test_redelivered_approval_event_is_skipped_by_its_receipt(caplog):
    rig = Rig()
    suspension = rig.suspend(comment())
    message = event_message(approval_event(suspension.id, "g1"))
    rig.handle([message], ScriptedAgent([Final("ok", "s2", "resp_2")]))
    posts_before = len(rig.outbox.rows)
    caplog.set_level(logging.INFO)
    again = ScriptedAgent([])

    receiver = rig.handle([message], again)

    assert receiver.settled == {"ap-1": "complete"}
    assert rig.github.calls == ["g1"] and again.branches == []
    assert len(rig.outbox.rows) == posts_before
    assert "受領証がある（処理済み）" in caplog.text


def test_approval_of_an_unknown_suspension_is_dropped_with_a_receipt():
    rig = Rig()
    receiver = rig.handle([event_message(approval_event("susp-nope", "g1"))], ScriptedAgent([]))
    assert receiver.settled == {"ap-1": "complete"}
    assert rig.github.rows == {} and list(rig.outbox.receipts)


def test_rejection_is_not_executed_and_resumes_with_a_rejection_output():
    rig = Rig()
    suspension = rig.suspend(comment())
    agent = ScriptedAgent(
        [NeedsTools((post("p2", "却下されました"),), "s2", "resp_2"), Final("", "s2", "resp_3")]
    )

    rig.handle([event_message(approval_event(suspension.id, "g1", decision="reject"))], agent)

    assert rig.github.rows == {} and rig.github.calls == []
    previous, outputs = agent.branches[0]
    assert previous == "resp_1"
    assert "NOT executed" in outputs[0]["output"] and "rejected" in outputs[0]["output"]
    assert rig.only_suspension().calls[0].status == "rejected"
    assert "却下されました" in rig.texts("pr-42")


def test_rejection_by_a_person_without_the_role_does_not_decide_the_call():
    rig = Rig()
    suspension = rig.suspend(comment())
    rig.handle(
        [event_message(approval_event(suspension.id, "g1", "reject", actor=MEMBER))],
        ScriptedAgent([]),
    )
    assert rig.only_suspension().calls[0].status == "pending"


def test_agent_can_ask_for_another_approval_after_resuming():
    rig = Rig()
    suspension = rig.suspend(comment())
    agent = ScriptedAgent([NeedsTools((assignees(),), "s2", "resp_2")])

    rig.handle([event_message(approval_event(suspension.id, "g1"))], agent)

    waiting = [s for s in rig.outbox.suspensions.values() if s.status == "waiting"]
    (new,) = waiting
    assert new.id != suspension.id and new.response_id == "resp_2"
    assert new.calls[0].tool == "github_set_assignees"
    assert [c.approval.call_id for c in rig.cards()] == ["g1", "g2"]
    assert rig.runs.statuses[-1] == "suspended"


def test_resume_is_held_until_every_gated_call_of_the_turn_is_decided():
    rig = Rig()
    suspension = rig.suspend(comment("g1"), assignees("g2"), post("p1", "二件頼みます"))
    first = ScriptedAgent([])

    rig.handle([event_message(approval_event(suspension.id, "g1", event_id="ap-1"))], first)

    assert first.branches == [] and list(rig.github.rows) == ["g1"]
    assert rig.only_suspension().status == "waiting"
    last = ScriptedAgent([Final("", "s2", "resp_2")])

    rig.handle(
        [event_message(approval_event(suspension.id, "g2", "reject", event_id="ap-2"))], last
    )

    (previous, outputs) = last.branches[0]
    assert previous == "resp_1"
    assert {o["call_id"] for o in outputs} == {"p1", "g1", "g2"}
    assert rig.only_suspension().status == "resumed"
    assert list(rig.github.rows) == ["g1"]


def test_expired_suspension_refuses_the_approval_and_notifies_the_thread():
    rig = Rig()
    suspension = rig.suspend(comment())
    rig.clock_now = suspension.expires_at + timedelta(minutes=1)
    agent = ScriptedAgent([])

    rig.handle([event_message(approval_event(suspension.id, "g1"))], agent)

    assert rig.github.rows == {} and agent.branches == []
    assert rig.only_suspension().status == "expired"
    assert any("期限が切れています" in t for t in rig.texts("pr-42"))


# ---- 落ちても1回 ----


def test_crash_between_execution_and_commit_executes_once_and_resumes_again():
    rig = Rig()
    suspension = rig.suspend(comment())
    message = event_message(approval_event(suspension.id, "g1"))
    rig.outbox.fail_commit = True
    first = ScriptedAgent([Final("一回目の返事", "s2", "resp_2")])

    receiver = rig.handle([message], first)

    assert receiver.settled == {"ap-1": "abandon"}
    assert list(rig.github.rows) == ["g1"]  # 実行は済んでいる
    assert rig.only_suspension().calls[0].status == "pending"  # 記録は済んでいない
    rig.outbox.fail_commit = False
    second = ScriptedAgent(
        [NeedsTools((post("p2", "コメントしました"),), "s3", "resp_9"), Final("", "s3", "resp_10")]
    )

    receiver = rig.handle([message], second)

    assert receiver.settled == {"ap-1": "complete"}
    assert rig.github.calls == ["g1", "g1"] and list(rig.github.rows) == ["g1"]  # 書き込みは1回
    assert first.branches[0][0] == "resp_1" and second.branches[0][0] == "resp_1"
    assert rig.only_suspension().calls[0].status == "approved"
    assert rig.texts("pr-42").count("コメントしました") == 1


def test_failure_to_execute_abandons_the_approval_and_leaves_the_call_pending():
    rig = Rig()
    suspension = rig.suspend(comment())
    rig.github.fail_next = True
    agent = ScriptedAgent([])

    receiver = rig.handle([event_message(approval_event(suspension.id, "g1"))], agent)

    assert receiver.settled == {"ap-1": "abandon"}
    assert rig.only_suspension().calls[0].status == "pending" and agent.branches == []


# ---- 束 ----


def test_approvals_are_handled_one_by_one_and_other_events_run_normally():
    rig = Rig()
    suspension = rig.suspend(comment("g1"), assignees("g2"))
    agent = ScriptedAgent(
        [Final("ok", "s2", "resp_n")]
    )  # 承認は再開しないので、通常の run の分だけ
    messages = [
        event_message(approval_event(suspension.id, "g1", event_id="ap-1")),
        event_message(make_event("e2", text="別のイベント")),
        event_message(approval_event(suspension.id, "g2", "reject", actor=MEMBER, event_id="ap-3")),
    ]

    receiver = rig.handle(messages, agent)

    assert receiver.settled == {"ap-1": "complete", "e2": "complete", "ap-3": "complete"}
    assert (
        len(agent.inputs) == 1 and "別のイベント" in agent.inputs[0]
    )  # 通常の run に承認は混ざらない
    assert "ap-1" not in agent.inputs[0] and "approval_result" not in agent.inputs[0]
    receipts = {tuple(r.event_ids) for r in rig.outbox.receipts.values()}
    assert {("ap-1",), ("e2",), ("ap-3",)} <= receipts
    calls = {c.call_id: c for c in rig.only_suspension().calls}
    assert calls["g1"].status == "approved" and calls["g2"].status == "pending"
    assert calls["g2"].denials[0].reason == "missing_role"


def test_a_failing_approval_abandons_it_and_the_later_ones_but_not_the_normal_run():
    rig = Rig()
    suspension = rig.suspend(comment("g1"), assignees("g2"))
    rig.github.fail_next = True
    agent = ScriptedAgent([Final("ok", "s2", "resp_n")])
    messages = [
        event_message(approval_event(suspension.id, "g1", event_id="ap-1")),
        event_message(approval_event(suspension.id, "g2", event_id="ap-2")),
        event_message(make_event("e3", text="別のイベント")),
    ]

    receiver = rig.handle(messages, agent)

    assert receiver.settled == {"ap-1": "abandon", "ap-2": "abandon", "e3": "complete"}


def test_resume_run_opens_the_branch_of_the_suspended_response_only():
    """resume_run は、Suspension の response_id から枝分かれし、会話を使わない。"""
    rig = Rig()
    suspension = rig.suspend(comment(), response_id="resp_77")
    agent = ScriptedAgent([Final("ok", "s2", "resp_78")])
    event = approval_event(suspension.id, "g1")
    from fakes import InMemoryStore, make_timer_harness

    result = resume_run(
        suspension,
        [{"type": "function_call_output", "call_id": "g1", "output": "x"}],
        event,
        InMemoryStore(),
        agent,
        timers=make_timer_harness().service,
        chat=FakeChat(),
        policy=real_policy(),
        github=SCOPE,
    )
    assert agent.branches == [
        ("resp_77", [{"type": "function_call_output", "call_id": "g1", "output": "x"}])
    ]
    assert result.final_text == "ok" and result.suspended is None


# ---- イベントの形 ----


def test_approval_result_requires_its_fields():
    base = {
        "event_id": "a",
        "tenant_id": "t",
        "project_id": "p",
        "kind": "approval_result",
        "source": "x",
        "received_at": datetime(2026, 12, 12, tzinfo=NOW.tzinfo),
    }
    with pytest.raises(ValueError):
        InboxEvent(**base)
    with pytest.raises(ValueError):
        InboxEvent(**base, actor_id="a", suspension_id="s", call_id="c")  # decision がない
    with pytest.raises(ValueError):
        InboxEvent(**{**base, "kind": "source"}, suspension_id="s")
    InboxEvent(**base, actor_id="a", suspension_id="s", call_id="c", decision="approve")


def test_policy_file_in_the_repo_is_valid_and_assigns_every_gated_tool():
    policy = real_policy()
    assert {t: policy.role_for("any", t) for t in GATED_TOOLS} == {
        "github_comment": "leader",
        "github_set_assignees": "leader",
    }


@pytest.mark.parametrize(
    "raw",
    [
        {"roles": ["a"], "defaults": {"github_comment": "a"}},  # github_set_assignees がない
        {"roles": ["a"], "defaults": {"github_comment": "b", "github_set_assignees": "a"}},
        {
            "roles": ["a"],
            "defaults": {"github_comment": "a", "github_set_assignees": "a", "x": "a"},
        },
        {
            "roles": ["a"],
            "defaults": {"github_comment": "a", "github_set_assignees": "a"},
            "projects": {"p": {"github_comment": "zz"}},
        },
    ],
)
def test_policy_with_a_missing_unknown_or_undefined_role_is_rejected(raw):
    with pytest.raises(ValueError):
        parse_approvals(raw, GATED_TOOLS)
