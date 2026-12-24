"""run の結果が outbox に届くまでの流れ（17章）。受領証があれば、再配信や束の拡大でも
エージェントを呼び直さず、二重に投稿しない。"""

import json
from datetime import UTC, datetime

import pytest

from fakes import (
    NOW,
    SCOPE,
    FakePending,
    FakeRuns,
    InMemoryStore,
    ScriptedAgent,
    make_event,
    make_timer_harness,
    real_policy,
)
from fakes_outbox import FakeChat, FakeDispatchQueue, FakeOutbox
from proactive_agent import worker
from proactive_agent.chat import AGENT_AUTHOR, Author, thread_id_for
from proactive_agent.events import InboxEvent
from proactive_agent.run import run_batch
from proactive_agent.turns import Final, NeedsTools, ToolCall
from test_worker import (
    armed_message,
    brief_harness,
    handle,
    make_followup,
    message_for,
    pending_event,
)


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(worker.time, "sleep", lambda _: None)


def post(thread_key: str, text: str, call_id: str = "c") -> ToolCall:
    return ToolCall(call_id, "post_message", json.dumps({"thread_key": thread_key, "text": text}))


def posting_agent(*posts: tuple[str, str]) -> ScriptedAgent:
    calls = tuple(post(k, t, f"c{i}") for i, (k, t) in enumerate(posts))
    return ScriptedAgent([NeedsTools(calls, None), Final("done", None)])


class Rig:
    """worker の周りの偽物。同じ rig で何度か処理して、再配信を再現する。"""

    def __init__(self) -> None:
        self.outbox = FakeOutbox()
        self.dispatch = FakeDispatchQueue()
        self.chat = FakeChat()
        self.runs = FakeRuns()

    def handle(self, messages, agent, **kw):
        return handle(
            messages,
            agent,
            self.runs,
            outbox=self.outbox,
            dispatch=self.dispatch,
            chat=self.chat,
            **kw,
        )


def test_posts_become_outbox_rows_and_a_receipt_then_dispatch_requests():
    rig = Rig()
    agent = posting_agent(("ci-main", "CI が落ちた"), ("pr-12", "PR が止まっている"))

    receiver = rig.handle([message_for("e1"), message_for("e2")], agent)

    assert receiver.settled == {"e1": "complete", "e2": "complete"}
    rows = sorted(rig.outbox.rows.values(), key=lambda r: r.seq)
    assert [(r.thread_key, r.text, r.status, r.attempts) for r in rows] == [
        ("ci-main", "CI が落ちた", "pending", 0),
        ("pr-12", "PR が止まっている", "pending", 0),
    ]
    (receipt,) = rig.outbox.receipts.values()
    assert receipt.event_ids == ["e1", "e2"]
    assert receipt.outbox_ids == [r.id for r in rows]
    assert rows[0].id == f"{receipt.run_id}-01" and rows[1].id == f"{receipt.run_id}-02"
    assert rig.dispatch.ids() == receipt.outbox_ids
    assert rig.runs.history[-1].outbox_ids == receipt.outbox_ids


def test_run_without_posts_still_writes_a_receipt():
    rig = Rig()
    rig.handle([message_for("e1")], ScriptedAgent([Final("何もなし", None)]))
    (receipt,) = rig.outbox.receipts.values()
    assert receipt.event_ids == ["e1"] and receipt.outbox_ids == []
    assert rig.outbox.rows == {} and rig.dispatch.enqueued == []


def test_failed_run_writes_nothing_to_the_outbox():
    class Failing(ScriptedAgent):
        def respond(self, conversation_id, input):
            raise RuntimeError("agent down")

    rig = Rig()
    receiver = rig.handle([message_for("e1")], Failing([]))
    assert receiver.settled == {"e1": "abandon"}
    assert rig.outbox.rows == {} and rig.outbox.receipts == {} and rig.dispatch.enqueued == []


def test_posts_of_a_failed_attempt_are_dropped_and_the_retry_posts_once():
    class FailAfterPosting(ScriptedAgent):
        failed = False

        def respond_after(self, previous_response_id, input):
            if not self.failed:
                self.failed = True
                raise RuntimeError("agent down")
            return super().respond_after(previous_response_id, input)

    rig = Rig()
    turn = NeedsTools((post("ci-main", "一回目"),), None)
    agent = FailAfterPosting(
        [turn, NeedsTools((post("ci-main", "二回目"),), None), Final("", None)]
    )
    message = message_for("e1")

    assert rig.handle([message], agent).settled == {"e1": "abandon"}
    assert rig.outbox.rows == {}
    assert rig.handle([message], agent).settled == {"e1": "complete"}
    assert [r.text for r in rig.outbox.rows.values()] == ["二回目"]


def test_redelivery_after_the_receipt_does_not_run_the_agent_or_post_twice():
    """outbox に書いたあと、complete の前に落ちた（dispatch の依頼の送信で失敗した）場合。"""
    rig = Rig()
    message = message_for("e1")
    rig.dispatch.fail = True
    assert rig.handle([message], posting_agent(("ci-main", "CI が落ちた"))).settled == {
        "e1": "abandon"
    }
    assert len(rig.outbox.rows) == 1 and rig.dispatch.enqueued == []

    rig.dispatch.fail = False
    silent = ScriptedAgent([])  # 呼ばれたら、応答がなくて落ちる
    assert rig.handle([message], silent).settled == {"e1": "complete"}

    assert silent.inputs == []
    assert len(rig.outbox.rows) == 1 and len(rig.outbox.receipts) == 1
    assert rig.dispatch.ids() == [rig.outbox.only_row().id]  # 依頼は送り直された


def test_redelivery_after_a_complete_that_never_happened_resends_the_requests():
    rig = Rig()
    message = message_for("e1")
    rig.handle([message], posting_agent(("ci-main", "CI が落ちた")))
    rig.handle([message], ScriptedAgent([]))  # complete が届かず再配信された
    assert rig.dispatch.ids() == [rig.outbox.only_row().id] * 2
    assert len(rig.outbox.rows) == 1


def test_enlarged_batch_runs_only_the_new_event():
    """受領証のある e1 に e2 が加わった束。e2 だけ run し、e1 の分は再投稿しない。"""
    rig = Rig()
    first = message_for("e1")
    rig.handle([first], posting_agent(("ci-main", "e1 の件")))
    first_row = rig.outbox.only_row()

    agent = posting_agent(("pr-12", "e2 の件"))
    receiver = rig.handle([first, message_for("e2")], agent)

    assert receiver.settled == {"e1": "complete", "e2": "complete"}
    prompt = agent.inputs[0]
    assert "text e2" in prompt and "text e1" not in prompt
    texts = sorted(r.text for r in rig.outbox.rows.values())
    assert texts == ["e1 の件", "e2 の件"]  # 二重の投稿はない
    assert len(rig.outbox.receipts) == 2
    assert rig.dispatch.ids().count(first_row.id) == 2  # e1 の依頼は送り直された


def test_batch_whose_events_all_have_receipts_runs_nothing():
    rig = Rig()
    rig.handle([message_for("e1"), message_for("e2")], posting_agent(("k", "t")))
    agent = ScriptedAgent([])
    receiver = rig.handle([message_for("e1"), message_for("e2")], agent)
    assert receiver.settled == {"e1": "complete", "e2": "complete"}
    assert agent.inputs == []


def test_receipt_lookup_failure_abandons_the_batch_without_running():
    rig = Rig()
    rig.outbox.fail_lookup = True
    agent = ScriptedAgent([])
    receiver = rig.handle([message_for("e1"), message_for("e2")], agent)
    assert receiver.settled == {"e1": "abandon", "e2": "abandon"}
    assert agent.inputs == []


def test_outbox_write_failure_abandons_and_sends_no_request():
    rig = Rig()
    rig.outbox.fail_commit = True
    receiver = rig.handle([message_for("e1")], posting_agent(("k", "t")))
    assert receiver.settled == {"e1": "abandon"}
    assert rig.dispatch.enqueued == []


def test_followup_is_closed_when_a_redelivery_finds_the_receipt():
    """受領証のあと、done にする前に落ちた。再配信で閉じ、エージェントは呼ばない。"""
    rig = Rig()
    harness = make_timer_harness()
    make_followup(harness)
    message = armed_message(harness)
    rig.dispatch.fail = True
    rig.handle([message], posting_agent(("k", "t")), timers=harness)
    assert harness.store.only().status == "active"

    rig.dispatch.fail = False
    agent = ScriptedAgent([])
    receiver = rig.handle([message], agent, timers=harness)

    assert receiver.settled == {message.message_id: "complete"}
    assert agent.inputs == [] and harness.store.only().status == "done"


def test_handled_brief_does_not_hand_new_pending_events_to_another_run():
    """受領証のある brief に別のイベントが加わった束。保留イベントは、その run に渡さない。"""
    harness = brief_harness()
    brief = armed_message(harness)
    pending = FakePending()
    pending.add(pending_event(1))
    rig = Rig()
    rig.dispatch.fail = True
    rig.handle(
        [brief], posting_agent(("brief-2026-12-11", "PR が1件")), timers=harness, pending=pending
    )
    pending.add(pending_event(2))  # brief の後に届いた分
    rig.dispatch.fail = False

    agent = ScriptedAgent([Final("ok", None)])
    rig.handle([brief, message_for("e1")], agent, timers=harness, pending=pending)

    assert "pending events" not in agent.inputs[0]
    assert pending.items["p2"].read_by is None  # 報告されていないものを、既読にしない
    assert pending.items["p1"].read_by == brief.message_id


# ---- member_message と thread_key ----


def member_event(event_id: str, thread_key: str, text: str) -> InboxEvent:
    return InboxEvent(
        event_id=event_id,
        tenant_id="contoso",
        project_id="demo",
        kind="member_message",
        actor_id="oid-1",
        source="chat",
        received_at=NOW,
        text=text,
        thread_key=thread_key,
    )


def test_member_message_prompt_carries_the_thread_history_and_the_reply_uses_its_key():
    chat = FakeChat()
    member = Author(kind="member", id="oid-1", name="Hana")
    chat.add_message(
        "demo", "m-1", message_id="a1", author=AGENT_AUTHOR, text="CI が落ちた", at=NOW
    )
    chat.add_message(
        "demo",
        "m-1",
        message_id="m1",
        author=member,
        text="@agent 原因は？",
        at=NOW.replace(minute=1),
    )
    chat.add_message("demo", "other", message_id="o1", author=member, text="別の話題", at=NOW)
    agent = posting_agent(("m-1", "テストが落ちています"))

    result = run_batch(
        [member_event("m1", "m-1", "@agent 原因は？")],
        InMemoryStore(),
        agent,
        timers=make_timer_harness().service,
        chat=chat,
        policy=real_policy(),
        github=SCOPE,
        clock=lambda: NOW,
    )

    prompt = agent.inputs[0]
    assert "thread_key=m-1" in prompt and "CI が落ちた" in prompt and "Hana" in prompt
    assert "wrote to you" in prompt
    assert "別の話題" not in prompt
    # 書き込みの ID も渡す（勘所メモの出どころに書けるように）
    assert '"id": "a1"' in prompt and '"id": "m1"' in prompt
    assert [(p.thread_key, p.text) for p in result.posts] == [("m-1", "テストが落ちています")]


def run_reply_in_agent_thread(text: str):
    """エージェントが始めたスレッドに岡村が text と書き、モデルは投稿せずに終わる。"""
    chat = FakeChat()
    okamura = Author(kind="member", id="oid-1", name="岡村")
    newcomer = Author(kind="member", id="oid-2", name="新人")
    yesterday = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    morning = NOW.replace(hour=1)

    def write(key, message_id, author, body, at):
        chat.add_message("demo", key, message_id=message_id, author=author, text=body, at=at)

    write("m-9", "n1", newcomer, "割れの記録を確認しました", morning)
    write("m-9", "h0", okamura, "昨日の話", yesterday)
    write("m-9", "h1", okamura, "乾燥機、何時に入れた？", morning)
    write("m-8", "n2", newcomer, "追跡表を置きました", morning)
    write("trouble-1", "q1", AGENT_AUTHOR, "最初に見る項目は何ですか？ @岡村", morning)
    write("trouble-1", "h2", okamura, text, NOW)
    agent = ScriptedAgent([Final("明日の 9:30 にタイマーを置きました。", None)])
    result = run_batch(
        [member_event("h2", "trouble-1", text)],
        InMemoryStore(),
        agent,
        timers=make_timer_harness().service,
        chat=chat,
        policy=real_policy(),
        github=SCOPE,
        clock=lambda: NOW,
    )
    return agent.inputs[0], result.posts


def test_a_reply_in_a_thread_the_agent_started_does_not_force_a_post():
    # 答えや相づちにまで書き返し、班長に「続きは明日」と 2 度書いた（21.19 の 12-24）
    prompt, posts = run_reply_in_agent_thread("続きは明日にしてくれ")

    assert posts == ()
    assert "wrote to you" not in prompt and "nobody is waiting for a reply" in prompt


def test_a_reply_brings_what_the_same_member_wrote_today_in_other_threads():
    # 「見てみないと」の手がかりは、別のスレッドの「何時に入れた？」にあった（21.19 の 12-24）
    prompt, _ = run_reply_in_agent_thread("それは見てみないと言えんな")

    section = prompt[prompt.index("## what the same members wrote today") :]
    section = section[: section.index("## your posts today")]
    assert "乾燥機、何時に入れた？" in section and "割れの記録を確認しました" in section  # 題
    assert "昨日の話" not in prompt and "追跡表" not in prompt
    assert "見てみないと" not in section


def test_a_mention_in_a_thread_the_agent_started_is_still_always_answered():
    prompt, posts = run_reply_in_agent_thread("@agent 原因は何だった？")

    assert [p.thread_key for p in posts] == ["trouble-1"]
    assert "wrote to you" in prompt and "what the same members wrote today" not in prompt


def test_the_prompt_lists_the_agents_posts_of_today_across_threads_but_not_yesterdays():
    # 起きたスレッドの履歴だけでは、別のスレッドで同じ人に何問聞いたかが分からない（21.19 の 12-22）
    chat = FakeChat()
    yesterday = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    chat.add_message(
        "demo",
        "trouble-1",
        message_id="old",
        author=AGENT_AUTHOR,
        text="昨日の質問 @岡村",
        at=yesterday,
    )
    chat.add_message(
        "demo",
        "trouble-1",
        message_id="q1",
        author=AGENT_AUTHOR,
        text="今朝の質問 @岡村",
        at=NOW.replace(hour=0, minute=31),
    )
    newcomer = Author(kind="member", id="persona-shinjin", name="新人")
    chat.add_message("demo", "m-2", message_id="cm-2", author=newcomer, text="分かりません", at=NOW)
    agent = ScriptedAgent([Final("ok", None)])

    run_batch(
        [member_event("cm-2", "m-2", "分かりません")],
        InMemoryStore(),
        agent,
        timers=make_timer_harness().service,
        chat=chat,
        policy=real_policy(),
        github=SCOPE,
        clock=lambda: NOW,
    )

    prompt = agent.inputs[0]
    section = prompt[prompt.index("## your posts today") :]
    assert '"id": "q1"' in section and '"thread_key": "trouble-1"' in section
    assert "今朝の質問 @岡村" in section
    assert "昨日の質問" not in prompt


def test_thread_history_is_capped_at_twenty_messages():
    chat = FakeChat()
    member = Author(kind="member", id="oid-1", name="Hana")
    for i in range(30):
        chat.add_message(
            "demo",
            "m-1",
            message_id=f"x{i}",
            author=member,
            text=f"msg-{i:02d}",
            at=datetime(2026, 12, 11, 8, i, tzinfo=UTC),
        )
    agent = ScriptedAgent([Final("ok", None)])
    run_batch(
        [member_event("m1", "m-1", "続き")],
        InMemoryStore(),
        agent,
        timers=make_timer_harness().service,
        chat=chat,
        policy=real_policy(),
        github=SCOPE,
        clock=lambda: NOW,
    )
    prompt = agent.inputs[0]
    assert "msg-29" in prompt and "msg-10" in prompt and "msg-09" not in prompt


def test_a_chat_message_triage_woke_carries_its_thread_and_silence_stays_silent():
    # Triage が起こした書き込み（@agent がない）。履歴と書き込みの ID は渡すが、返事は
    # 求めず、黙って終えても worker は最後の応答を書かない（設計書 21.19）
    chat = FakeChat()
    newcomer = Author(kind="member", id="persona-shinjin", name="新人")
    chat.add_message(
        "demo", "m-1", message_id="cm-1", author=newcomer, text="異常なしと見ています", at=NOW
    )
    agent = ScriptedAgent([Final("黙る", None)])
    woken = make_event("e1", text="type: com.contoso.chat.message.posted").model_copy(
        update={"thread_key": "m-1"}
    )

    result = run_batch(
        [woken],
        InMemoryStore(),
        agent,
        timers=make_timer_harness().service,
        chat=chat,
        policy=real_policy(),
        github=SCOPE,
        clock=lambda: NOW,
    )

    prompt = agent.inputs[0]
    assert "thread_key=m-1" in prompt and '"id": "cm-1"' in prompt
    assert "異常なしと見ています" in prompt
    assert "without @agent" in prompt and "wrote to you" not in prompt
    assert result.posts == ()


def test_source_events_get_no_thread_history():
    agent = ScriptedAgent([Final("ok", None)])
    chat = FakeChat()
    chat.add_message("demo", "m-1", message_id="x", author=AGENT_AUTHOR, text="過去", at=NOW)
    run_batch(
        [make_event("e1", text="PR")],
        InMemoryStore(),
        agent,
        timers=make_timer_harness().service,
        chat=chat,
        policy=real_policy(),
        github=SCOPE,
        clock=lambda: NOW,
    )
    assert "chat thread history" not in agent.inputs[0]
    assert thread_id_for("demo", "m-1") not in agent.inputs[0]
