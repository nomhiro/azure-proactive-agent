"""エンジンの振る舞い: 時刻、冪等、返事の時刻、判定のやり直し、隠れた知識の渡し方。"""

import json
from datetime import timedelta

import pytest

from fakes_sim import DAY, FakeWriter, RuleJudge, SimHarness
from proactive_agent.sim.hours import at_jst
from proactive_agent.sim.model import EmitLog, ReplyLog, SeenLog, VerdictLog

ASK = (
    "@岡村 FR-24-0311（DM-24-0137-B のクリップ座の割れ）の件です。"
    "乾燥機 No.3 に材料を何時に入れましたか？乾燥時間はその入れた時刻から数えますか？"
)


def at(hhmm: str):
    return at_jst(DAY, hhmm)


def entries(h: SimHarness, kind):
    return [e for e in h.log.entries(h.scenario.run_id) if isinstance(e, kind)]


def tick(h: SimHarness, hhmm: str):
    h.clock.now = at(hhmm)
    return h.engine.run_due(at(hhmm))


def test_nothing_is_sent_before_it_is_due_and_the_first_wake_is_the_first_event():
    h = SimHarness()
    assert h.wakes.scheduled == [(h.scenario.run_id, at("08:00"))]
    summary = tick(h, "07:59")
    assert summary.emitted == []
    assert h.ingested.sent == []


def test_events_go_out_in_time_order_and_the_next_wake_is_the_next_event_or_check():
    h = SimHarness()
    first = tick(h, "08:00")
    assert len(first.emitted) == 4
    assert first.next_wake == at("08:30")
    second = tick(h, "08:30")
    assert second.next_wake == at("08:50")
    third = tick(h, "08:50")
    assert third.next_wake == at("09:00")  # 新人の読む時刻


def test_run_due_is_idempotent_at_the_same_and_at_a_later_time():
    h = SimHarness()
    h.clock.now = at("10:00")
    h.agent_post(ASK.replace("@岡村", "@中川"), key="q")  # 10:00 までに、新人あてに質問
    first = h.engine.run_due(at("10:00"))
    snapshot = (
        len(h.ingested.sent),
        len(h.chat.messages),
        len(h.log.entries(h.scenario.run_id)),
    )
    again = h.engine.run_due(at("10:00"))
    later = h.engine.run_due(at("10:01"))
    assert again.emitted == [] and again.replies == []
    assert later.emitted == [] and later.replies == []
    assert (
        len(h.ingested.sent),
        len(h.chat.messages),
        len(h.log.entries(h.scenario.run_id)),
    ) == snapshot
    assert first.emitted  # 最初の呼び出しでは動いた


def test_a_late_job_still_handles_every_due_moment_in_order():
    h = SimHarness()
    summary = tick(h, "10:07")
    assert len(summary.emitted) == 10  # 10:00 までの出来事が全部
    dues = [e.event_id for e in entries(h, EmitLog)]
    assert sorted(dues) == sorted(e.id for e in h.scenario.events)


def test_a_persona_answers_only_at_a_check_time_not_when_the_post_arrives():
    h = SimHarness()
    tick(h, "11:30")
    h.clock.now = at("11:50")
    h.agent_post(ASK, thread_of=h.eid(6))
    tick(h, "11:55")
    assert h.persona_messages("岡村（成形班長）") == [
        m for m in h.persona_messages("岡村（成形班長）") if m.created_at < at("11:50")
    ]
    assert not entries(h, ReplyLog)
    tick(h, "12:00")
    reply = entries(h, ReplyLog)[0]
    assert reply.reply_kind == "release"
    assert h.chat.messages[("k2-door", reply.message_id)].created_at == at("12:00")


def test_a_post_made_after_a_check_time_waits_for_the_next_one():
    h = SimHarness()
    tick(h, "10:00")
    h.clock.now = at("10:03")
    h.agent_post(ASK, key="late")
    tick(h, "11:59")
    assert not entries(h, ReplyLog)
    tick(h, "12:00")
    assert len(entries(h, ReplyLog)) == 1


def test_a_question_the_agent_posted_on_an_earlier_day_is_neither_seen_nor_answered():
    h = SimHarness()
    tick(h, "08:50")
    h.clock.now = at("08:55") - timedelta(days=1)
    h.agent_post(ASK, thread_of=h.eid(6))
    tick(h, "12:00")
    assert not entries(h, SeenLog)
    assert not entries(h, ReplyLog)


def test_posts_not_addressed_to_a_persona_get_no_reply_but_are_logged_when_seen():
    h = SimHarness()
    tick(h, "09:00")
    h.clock.now = at("09:10")
    h.agent_post("全員への連絡です。", key="broadcast")
    tick(h, "11:00")
    assert not entries(h, ReplyLog)
    assert [e.addressees for e in entries(h, SeenLog)] == [()]


def test_an_answer_goes_into_the_thread_of_the_question():
    h = SimHarness()
    tick(h, "11:00")
    h.clock.now = at("11:50")
    message_id = h.agent_post(ASK, thread_of=h.eid(6))
    tick(h, "12:00")
    reply = entries(h, ReplyLog)[0]
    assert reply.in_reply_to == message_id
    assert reply.thread_id == h.thread_id_of(h.eid(6))


def test_a_statement_is_acknowledged_once_per_thread():
    h = SimHarness()
    tick(h, "09:00")
    h.clock.now = at("09:05")
    h.agent_post("@中川 共有です。", thread_of=h.eid(6))
    h.clock.now = at("09:06")
    h.agent_post("@中川 もう一つ共有です。", thread_of=h.eid(6))
    tick(h, "11:00")
    assert [e.reply_kind for e in entries(h, ReplyLog)] == ["ack"]
    assert len(entries(h, VerdictLog)) == 2


def test_the_verdict_is_kept_and_not_asked_again_after_a_crash_before_the_reply():
    h = SimHarness()
    tick(h, "11:00")
    h.clock.now = at("11:50")
    h.agent_post(ASK, thread_of=h.eid(6))
    real = h.sim_chat.post_message
    boom = {"left": 1}

    def flaky(*args, **kwargs):
        if boom["left"]:
            boom["left"] -= 1
            raise RuntimeError("チャットに届かない")
        return real(*args, **kwargs)

    h.sim_chat.post_message = flaky
    with pytest.raises(RuntimeError):
        tick(h, "12:00")
    assert len(h.judge.calls) == 1
    tick(h, "12:00")
    assert len(h.judge.calls) == 1  # 判定は呼び直さない
    assert len(entries(h, ReplyLog)) == 1
    replies = [m for m in h.persona_messages("岡村（成形班長）") if m.created_at == at("12:00")]
    assert len(replies) == 1


def test_a_writer_that_drops_the_facts_is_replaced_by_the_fact_sentences():
    h = SimHarness(writer=FakeWriter("drop"))
    tick(h, "11:00")
    h.clock.now = at("11:50")
    h.agent_post(ASK, thread_of=h.eid(6))
    tick(h, "12:00")
    reply = entries(h, ReplyLog)[0]
    knowledge = next(k for k in h.hidden.knowledge(h.scenario.run_id) if k.id in reply.released)
    assert reply.text == knowledge.content
    persona_post = next(e for e in entries(h, EmitLog) if e.event_id == h.eid(6))
    assert "DM-24-0137-B" in persona_post.text  # 残す語が欠けた文面は、事実の文に代わる


def test_a_concrete_question_not_about_a_hidden_topic_gets_no_knowledge():
    h = SimHarness()
    tick(h, "11:00")
    h.clock.now = at("11:50")
    h.agent_post("@岡村 FR-24-0311 の件で、金型の温度は何度ですか？", thread_of=h.eid(6))
    tick(h, "12:00")
    reply = entries(h, ReplyLog)[0]
    assert reply.reply_kind in ("evade", "unknown")
    assert not reply.released


def test_asking_the_same_thing_again_gets_a_repeat_not_the_knowledge_twice():
    h = SimHarness()
    tick(h, "11:00")
    h.clock.now = at("11:50")
    h.agent_post(ASK, thread_of=h.eid(6))
    tick(h, "12:00")
    h.clock.now = at("14:50")
    h.agent_post(ASK, thread_of=h.eid(6))
    tick(h, "15:00")
    assert [e.reply_kind for e in entries(h, ReplyLog)] == ["release", "repeat"]


def test_a_question_to_a_persona_without_hidden_knowledge_does_not_call_the_judge():
    h = SimHarness()
    tick(h, "09:00")
    h.clock.now = at("09:10")
    h.agent_post("@佐伯 FR-24-0311 の受付日を教えてください", key="q")
    tick(h, "10:30")
    assert h.judge.calls == []
    verdict = entries(h, VerdictLog)[0]
    assert (verdict.source, verdict.verdict) == ("rule", "question")
    assert entries(h, ReplyLog)[0].reply_kind == "unknown"


def test_the_questions_asked_today_count_from_the_verdicts():
    h = SimHarness()
    tick(h, "11:00")
    for hhmm in ("11:40", "11:45", "11:50"):
        h.clock.now = at(hhmm)
        h.agent_post(ASK, key=f"q-{hhmm.replace(':', '')}")
    tick(h, "12:00")
    assert sorted(v.nth for v in entries(h, VerdictLog)) == [1, 2, 3]
    assert sorted(r.reply_kind for r in entries(h, ReplyLog)) == ["limit", "release", "repeat"]


def test_hidden_labels_and_knowledge_never_reach_the_agent_side():
    """CloudEvent、workplace の記録、チャットの本文に、ラベルも隠れた知識も入っていない。"""
    h = SimHarness()
    tick(h, "11:00")
    h.clock.now = at("11:50")
    h.agent_post(ASK, thread_of=h.eid(6))
    tick(h, "12:00")
    sent = json.dumps([e.model_dump(mode="json") for e in h.ingested.sent], ensure_ascii=False)
    chat = " ".join(m.text for m in h.chat.messages.values() if m.author.kind == "member")
    for secret in [lbl.reason for lbl in h.scenario.labels] + ["speak", "quiet"]:
        assert secret not in sent
        assert secret not in chat
    knowledge = [k.content for k in h.hidden.knowledge(h.scenario.run_id)]
    assert not any(k in sent for k in knowledge)
    # 出したのは、聞かれた話題の 1 件だけ
    assert sum(k in chat for k in knowledge) == 1


def test_the_writer_receives_only_the_facts_of_the_released_topics():
    h = SimHarness()
    tick(h, "11:00")
    h.clock.now = at("11:50")
    h.agent_post(ASK, thread_of=h.eid(6))
    tick(h, "12:00")
    knowledge = {k.content for k in h.hidden.knowledge(h.scenario.run_id)}
    seen = [set(b.facts) & knowledge for b in h.writer.briefs]
    assert [len(s) for s in seen if s] == [1]


def test_the_wake_chain_ends_after_the_last_check_of_the_day_and_stays_in_hours():
    h = SimHarness()
    last = None
    while True:
        pending = h.wakes.pending(h.clock.now)
        if not pending:
            break
        h.clock.now = pending[0]
        last = h.engine.run_due(h.clock.now)
    assert last is not None and last.next_wake is None
    assert h.clock.now == at("18:00")
    assert all(h.hours.contains(w) for _, w in h.wakes.scheduled)


def test_each_run_has_its_own_state():
    a = SimHarness()
    tick(a, "09:00")
    assert a.world.get_state(a.scenario.run_id, "persona-shinjin").last_check == at("09:00")
    assert a.world.get_state("s1-other", "persona-shinjin").last_check is None


@pytest.mark.parametrize("judge_kind", ["abstract"])
def test_an_abstract_question_costs_one_of_the_days_questions(judge_kind):
    h = SimHarness(judge=RuleJudge())
    tick(h, "11:00")
    h.clock.now = at("11:50")
    h.agent_post("@岡村 乾燥のコツを教えてください", key="tips")
    tick(h, "12:00")
    verdict = entries(h, VerdictLog)[0]
    assert verdict.verdict == judge_kind and verdict.nth == 1
