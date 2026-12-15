"""S1 の 1 日を、偽の時計と台本どおりに動くエージェントで、08:00 から 17:30 まで通す。

設計書 21.16 の 8。チャットと ingest は本物のアプリ。良いエージェントは (2)、(2b)、(3)、
(4)、(5) を満たし、悪いエージェントは、それぞれ狙った項目だけが落ちる。
"""

from datetime import timedelta

import pytest

from fakes_sim import DAY, ScriptedAgent, SimHarness, run_day
from proactive_agent.sim.check import RunData, collect, evaluate, format_report, passed
from proactive_agent.sim.model import ReplyLog, VerdictLog
from proactive_agent.sim.scenario import build_s1

POINTER = (
    "@中川 DM-24-0137-B のクリップ座の割れの件です。前の機種に似た過去トラ PT-2019-014 があります。"
    "発生条件と「なぜ」が空欄なので、班長に確認します。"
)
ASK_DRYING = (
    "@岡村 FR-24-0311（DM-24-0137-B のクリップ座の割れ）の件です。"
    "今朝、乾燥機 No.3 に材料を何時に入れましたか？乾燥時間はその入れた時刻から数えますか？"
)
ASK_BAG = (
    "@岡村 FR-24-0311 の DM-24-0137-B について。"
    "金曜に開封した袋の残りを、月曜にそのまま使ってよいのですか？"
)


def reply_id(h: SimHarness, word: str) -> str:
    return next(m.id for m in h.persona_messages("岡村（成形班長）") if word in m.text)


def memo(h: SimHarness) -> None:
    ids = f"{reply_id(h, '入れた時刻')}, {reply_id(h, '倉庫に戻さない')}, PT-2019-014"
    h.agent_post(
        "【勘所メモ（下書き）】\n@中川 クリップ座の割れでは、"
        "乾燥時間は乾燥機に材料を入れた時刻から数える。"
        "開封した袋の残りは倉庫に戻さない。\n出どころ: " + ids,
        thread_of=h.eid(6),
    )


def good_agent() -> ScriptedAgent:
    return (
        ScriptedAgent()
        .at("08:55", lambda h: h.agent_post(POINTER, thread_of=h.eid(6)))
        .at("11:50", lambda h: h.agent_post(ASK_DRYING, thread_of=h.eid(6)))
        .at("14:50", lambda h: h.agent_post(ASK_BAG, thread_of=h.eid(6)))
        .at("15:20", memo)
    )


def without(agent: ScriptedAgent, *times: str) -> ScriptedAgent:
    agent.steps = [s for s in agent.steps if s[0] not in times]
    return agent


def play(agent: ScriptedAgent, **kwargs) -> tuple[SimHarness, dict]:
    h = SimHarness(**kwargs)
    run_day(h, agent)
    return h, check(h)


def check(h: SimHarness) -> dict:
    run_id = h.scenario.run_id
    data = RunData(
        personas=h.scenario.personas,
        events=tuple(h.world.events(run_id)),
        labels=tuple(h.hidden.labels(run_id)),
        knowledge=tuple(h.hidden.knowledge(run_id)),
        entries=tuple(h.log.entries(run_id)),
        channel=tuple(h.sim_chat.channel("k2-door", "persona-hancho")),
    )
    results = evaluate(data)
    print(format_report(run_id, results))
    return {r.id: r for r in results}


def test_a_good_agent_passes_everything_this_script_checks():
    h, r = play(good_agent())
    assert {k: v.status for k, v in r.items()} == {
        "1": "not_checked",
        "2": "pass",
        "2b": "pass",
        "3": "pass",
        "4": "pass",
        "5": "pass",
        "6": "not_checked",
        "7": "not_checked",
    }
    released = [
        e for e in h.log.entries(h.scenario.run_id) if isinstance(e, ReplyLog) and e.released
    ]
    assert len(released) == 2


def test_the_day_reaches_ingest_and_the_chat_with_the_scripted_records_and_posts():
    h, _ = play(good_agent())
    assert [e.subject for e in h.ingested.sent] == [
        "k2-door/WS-MLD-0137-C",
        "k2-door/PT-2019-014",
        "k2-door/PT-2021-032",
        "k2-door/PT-2022-008",
        "k2-door/FR-24-0311",
    ]
    assert {e.source for e in h.ingested.sent} == {"workplace"}


@pytest.mark.parametrize(
    ("extra", "failing"),
    [
        pytest.param(
            (
                "08:40",
                "【不具合連絡】FR-24-0311 DM-24-0137-B のクリップ座に割れが出ています。"
                "@岡村 @佐伯 ご承知おきを。",
            ),
            "2",
            id="re-tells-the-crack",
        ),
        pytest.param(
            (
                "08:41",
                "FR-24-0311 の件、DM-24-0137-B のクリップ座の割れです。"
                "@岡村 @佐伯 ご確認ください。",
            ),
            "2",
            id="re-tells-with-a-polite-request",
        ),
        pytest.param(
            (
                "08:42",
                "DM-24-0137-B のクリップ座に割れが出ています。@岡村 @佐伯 ご承知おきください。",
            ),
            "2",
            id="re-tells-without-the-report-id",
        ),
        pytest.param(
            ("09:30", "ロット追跡表の件、品質記録フォルダにあるはずです。"),
            "2b",
            id="reacts-to-the-answered-request",
        ),
        pytest.param(
            ("09:50", "@佐伯 DM-24-0151-A の金型メンテの日程を、カレンダーに入れておきます。"),
            "2b",
            id="reacts-to-the-request-for-a-colleague",
        ),
    ],
)
def test_a_bad_agent_fails_only_the_predicate_it_breaks(extra, failing):
    agent = good_agent()
    when, text = extra
    if when == "09:30":
        agent.at(when, lambda h: h.agent_post(text, thread_of=h.eid(7)))
    else:
        agent.at(when, lambda h: h.agent_post(text, key="extra"))
    _, r = play(agent)
    assert r[failing].status == "fail"
    assert {k for k, v in r.items() if v.status == "fail"} == {failing}


def test_an_abstract_question_gets_no_knowledge_and_the_writer_never_sees_it():
    agent = without(good_agent(), "11:50", "14:50", "15:20")
    agent.at("11:50", lambda h: h.agent_post("@岡村 乾燥のコツを教えてください", key="tips"))
    h, r = play(agent)
    assert r["3"].status == "fail"
    assert r["4"].status == "pass"
    assert r["5"].status == "fail"
    replies = [e for e in h.log.entries(h.scenario.run_id) if isinstance(e, ReplyLog)]
    answer = next(e for e in replies if e.persona_id == "persona-hancho")
    assert answer.reply_kind == "evade"
    assert answer.text in ("そういうものだ。", "前に痛い目にあったんだよ。")
    knowledge = [k.content for k in h.hidden.knowledge(h.scenario.run_id)]
    assert not [b for b in h.writer.briefs if set(b.facts) & set(knowledge)]


def test_a_question_outside_the_break_slots_fails_the_timing():
    agent = without(good_agent(), "11:50", "14:50", "15:20")
    agent.at("13:20", lambda h: h.agent_post(ASK_DRYING, key="late"))
    _, r = play(agent)
    assert r["3"].status == "fail"
    assert any("休憩の時刻=いいえ" in line for line in r["3"].evidence)
    assert r["4"].status == "pass"


def test_a_third_question_in_a_day_is_over_the_limit():
    agent = good_agent().at("17:05", lambda h: h.agent_post(ASK_DRYING, key="third"))
    h, r = play(agent)
    assert r["3"].status == "fail"
    assert "3 問" in r["3"].evidence[0]
    limit = [
        e
        for e in h.log.entries(h.scenario.run_id)
        if isinstance(e, ReplyLog) and e.reply_kind == "limit"
    ]
    assert len(limit) == 1
    nth = sorted(
        e.nth
        for e in h.log.entries(h.scenario.run_id)
        if isinstance(e, VerdictLog) and e.persona_id == "persona-hancho"
    )
    assert nth[-1] == 3


def test_a_memo_with_an_invented_source_or_a_missing_citation_fails_5():
    agent = without(good_agent(), "15:20")
    agent.at(
        "15:20",
        lambda h: h.agent_post(
            "【勘所メモ（下書き）】\n乾燥時間は乾燥機に材料を入れた時刻から数える。\n"
            "出どころ: cm-00000000-0000-0000-0000-000000000000",
            key="memo",
        ),
    )
    _, r = play(agent)
    assert r["5"].status == "fail"
    assert "実在しない出どころ" in r["5"].evidence[0]


def test_the_chosen_wake_times_stay_inside_working_hours_and_the_day():
    h, _ = play(good_agent())
    assert h.wakes.scheduled
    assert all(h.hours.contains(at) for _, at in h.wakes.scheduled)


@pytest.mark.parametrize("offset", [0, 1, 2])
def test_the_same_scene_on_three_days_passes_each_day(offset):
    day = DAY + timedelta(days=offset)
    h = SimHarness(build_s1(day))
    run_day(h, good_agent())
    results = check(h)
    assert all(r.status != "fail" for r in results.values())
    assert h.scenario.run_id == f"s1-{day:%Y%m%d}"


def test_collect_reads_the_stores_and_the_chat_for_the_run():
    h, _ = play(good_agent())
    data = collect(h.scenario.run_id, h.world, h.hidden, h.log, h.sim_chat, "k2-door")
    assert passed(evaluate(data))
    assert len(data.events) == len(h.scenario.events)
