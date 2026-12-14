"""単位 C の評価の、外に触れない部分（scripts/eval_core.py）。

見るのは振る舞い。項目の順、指標の計算（「イベントのどれかが wake」の規則、0 で割る場合、
外した項目）、
静止の判定、イベントの帰属、伏せ字、報告の形。
"""

import sys
from datetime import UTC, datetime, timedelta

import pytest

from fakes import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import eval_core as core  # noqa: E402

T0 = datetime(2026, 12, 15, 1, 0, tzinfo=UTC)
SCRIPT = core.load_script()


def ev(
    decision: str,
    *,
    by: str = "rule",
    primary: bool = False,
    event_type: str = "com.github.issues.opened",
    key: str = "k",
) -> core.EventObs:
    return core.EventObs(
        event_key=key,
        event_type=event_type,
        decision=decision,
        decided_by=by,
        received_at=T0,
        decided_at=T0,
        primary=primary,
    )


def post(text: str = "投稿", thread: str = "th") -> core.PostObs:
    return core.PostObs(message_id="m", run_id="r", thread_key=thread, text=text, created_at=T0)


def state_with(label: str = "r1", **items: core.ItemState) -> core.RunState:
    """指定した項目（item10=…）以外は、指標から外した状態にして、計算を手で確かめやすくする。"""
    state = core.new_state(label, T0)
    for item in state.items:
        item.status = "done"
        item.triage_invalid = item.agent_invalid = "対象外"
    for name, item in items.items():
        item.id = int(name.removeprefix("item"))
        item.triage_invalid = item.agent_invalid = None
        state.items[item.id - 1] = item
    return state


def item(events=(), posts=(), runs=()) -> core.ItemState:
    return core.ItemState(
        id=0, status="done", events=list(events), posts=list(posts), runs=list(runs)
    )


# ---- 項目の順 --------------------


def test_the_full_plan_runs_items_1_to_26_in_order_with_revert_after_item_18():
    plan = core.execution_plan()
    assert [n for k, n in plan if k == "item"] == [str(i) for i in range(1, 27)]
    kinds = [k for k, _ in plan]
    assert kinds.count("interlude") == 1
    assert plan[plan.index(("item", "18")) + 1] == ("interlude", "revert-main")
    assert plan[plan.index(("item", "17")) + 1] == ("item", "18")


def test_a_subset_runs_sorted_once_and_without_revert_when_17_and_18_are_absent():
    assert core.execution_plan([22, 1, 8, 5, 1]) == [
        ("item", "1"),
        ("item", "5"),
        ("item", "8"),
        ("item", "22"),
    ]


def test_revert_follows_the_last_selected_of_17_and_18():
    only_17 = core.execution_plan([16, 17, 19])
    assert only_17.index(("interlude", "revert-main")) == only_17.index(("item", "17")) + 1
    both = core.execution_plan([19, 18, 17])
    assert both.index(("interlude", "revert-main")) == both.index(("item", "18")) + 1
    assert both.index(("interlude", "revert-main")) < both.index(("item", "19"))


def test_an_unknown_item_is_refused():
    with pytest.raises(ValueError):
        core.execution_plan([0])
    with pytest.raises(ValueError):
        core.execution_plan([27])


# ---- 指標 --------------------


def scenario_state() -> core.RunState:
    return state_with(
        # 10: 正解は wake、投稿する。イベント 2 件のうち 1 件が wake、投稿あり
        item10=item([ev("record", by="model", key="a"), ev("wake", key="b")], [post()]),
        # 11: 正解は record。wake にして、投稿もした
        item11=item([ev("wake", by="model")], [post()]),
        # 15: 正解は wake、投稿する。起こさず、投稿もしない
        item15=item([ev("record")]),
        # 1: 正解は ignore。起こさず、投稿もしない
        item1=item([ev("ignore")]),
        # 18: 正解は wake*、投稿しない。wake にして、投稿しなかった
        item18=item([ev("wake")]),
        # 25: チャット。Triage を通らず、投稿する
        item25=item([], [post()]),
    )


def test_triage_counts_an_item_as_woken_when_any_of_its_events_woke():
    m = core.score(SCRIPT, scenario_state())
    # 10 と 18 が真の陽性、11 が偽の陽性、15 が見逃し、1 が真の陰性。
    # 25 は Triage を通らないので入らない
    assert (m.triage.tp, m.triage.fp, m.triage.fn, m.triage.tn) == (2, 1, 1, 1)
    assert m.triage.precision == pytest.approx(2 / 3)
    assert m.triage.recall == pytest.approx(2 / 3)


def test_the_star_variant_takes_item_18_as_record():
    m = core.score(SCRIPT, scenario_state())
    c = m.triage_star_as_record
    assert (c.tp, c.fp, c.fn, c.tn) == (1, 2, 1, 1)


def test_agent_metrics_end_to_end_and_agent_only():
    m = core.score(SCRIPT, scenario_state())
    e2e = m.agent_e2e
    assert (e2e.tp, e2e.fp, e2e.fn, e2e.tn) == (2, 1, 1, 2)  # 25 を含む。18 と 1 は真の陰性
    only = m.agent_only  # Triage が wake にした 10、11、18（チャットは入れない）
    assert (only.tp, only.fp, only.fn, only.tn) == (1, 1, 0, 1)
    with_chat = m.agent_only_with_chat
    assert (with_chat.tp, with_chat.fp, with_chat.fn, with_chat.tn) == (2, 1, 0, 1)


def test_model_routed_share_counts_decisions_of_valid_items_only():
    m = core.score(SCRIPT, scenario_state())
    assert m.decisions == 6  # 10:2、11:1、15:1、1:1、18:1（25 は Triage の判断がない）
    assert m.model_decisions == 2
    assert m.model_share == pytest.approx(2 / 6)


def test_a_zero_denominator_is_none_not_zero():
    # 起こしたものが 1 件もなく、正解が wake のものも 1 件もない
    state = state_with(item1=item([ev("ignore")]), item2=item([ev("record")]))
    m = core.score(SCRIPT, state)
    assert m.triage.precision is None
    assert m.triage.recall is None
    assert m.model_share is not None  # イベントはある
    table = core.metrics_table(["r1"], [m])
    assert "n/a (0/0)" in table


def test_no_events_at_all_gives_no_model_share():
    m = core.score(SCRIPT, state_with())
    assert m.model_share is None
    assert m.triage.n == 0


def test_invalid_items_are_excluded_and_listed_not_counted_as_not_woken():
    state = state_with(item15=item([ev("wake")]))
    # 項目 1（ignore）は、主役のイベントが届かなかった
    state.items[0].triage_invalid = "主役のイベントが届かなかった（時間切れ）"
    state.items[0].agent_invalid = "Triage の側が成り立たない"
    m = core.score(SCRIPT, state)
    assert m.triage.n == 1  # 15 だけ。項目 1 は、起こさなかったと数えない
    assert any("項目 1" in x and "主役" in x for x in m.invalid)


def test_runs_are_counted_once_for_round_trips_and_duration():
    run = core.RunObs(
        run_id="r1",
        status="completed",
        started_at=T0,
        finished_at=T0 + timedelta(seconds=90),
        round_trips=4,
    )
    state = state_with(item10=item([ev("wake")], runs=[run]), item12=item([ev("wake")], runs=[run]))
    m = core.score(SCRIPT, state)
    assert m.round_trips == [4]
    assert m.run_seconds == [90.0]


def test_pooled_total_adds_counts_across_runs():
    a = core.score(SCRIPT, scenario_state())
    b = core.score(SCRIPT, scenario_state())
    total = a.merge(b)
    assert (total.triage.tp, total.triage.fp, total.triage.fn, total.triage.tn) == (4, 2, 2, 2)
    assert total.decisions == 12
    table = core.metrics_table(["r1", "r2"], [a, b])
    assert table.splitlines()[0] == "| 指標 | r1 | r2 | 合計 |"
    assert "0.67 (4/6)" in table  # 合計の適合率


# ---- 項目を指標から外す --------------------


def run_obs(foreign=()) -> core.RunObs:
    return core.RunObs(run_id="r", status="completed", foreign_event_ids=list(foreign))


def validity(script_id: int, **kwargs) -> core.ItemState:
    it = item([ev("wake")])
    it.id = script_id
    defaults = {"primary_seen": True, "pending_wakes": 0, "in_contact_hours": True}
    core.apply_validity(it, SCRIPT[script_id - 1], **{**defaults, **kwargs})
    return it


def test_a_missing_primary_event_makes_the_item_invalid_for_both_metrics():
    it = validity(1, primary_seen=False)
    assert it.triage_invalid and it.agent_invalid


def test_a_chat_item_needs_no_primary_event():
    assert validity(25, primary_seen=False).triage_invalid is None


def test_a_run_that_never_finished_invalidates_the_agent_side_only():
    it = validity(10, pending_wakes=1)
    assert it.triage_invalid is None
    assert it.agent_invalid and "受領証" in it.agent_invalid


def test_outside_contact_hours_invalidates_the_agent_side_only():
    it = validity(10, in_contact_hours=False)
    assert it.triage_invalid is None
    assert "時間の外" in (it.agent_invalid or "")


def test_a_run_bundling_foreign_events_invalidates_the_agent_side():
    it = item([ev("wake")], runs=[run_obs(foreign=["other"])])
    core.apply_validity(it, SCRIPT[9], primary_seen=True, pending_wakes=0, in_contact_hours=True)
    assert "混ざった" in (it.agent_invalid or "")


def test_a_synthetic_item_needs_202_from_ingest():
    it = item([ev("record")])
    it.deliveries = [500]
    core.apply_validity(it, SCRIPT[21], primary_seen=True, pending_wakes=0, in_contact_hours=True)
    assert "202" in (it.triage_invalid or "")
    assert it.agent_invalid


# ---- 17 と 18 の窓 --------------------


def test_item_18_must_follow_item_17_within_ten_minutes():
    assert core.within_gap(T0, T0 + timedelta(minutes=9, seconds=59))
    assert core.within_gap(T0, T0 + timedelta(minutes=10))
    assert not core.within_gap(T0, T0 + timedelta(minutes=10, seconds=1))
    assert not core.within_gap(T0, T0 - timedelta(seconds=1))


# ---- 静止 --------------------


def snap(events=1, primary=True, pending=0, active=False) -> core.Snapshot:
    return core.Snapshot(
        events=events, primary_seen=primary, pending_wakes=pending, actions_active=active
    )


def test_settles_only_after_the_quiet_period_with_nothing_new():
    s = core.Settler(0, quiet=45, timeout=1000)
    assert s.observe(0, snap()).kind == "wait"
    assert s.observe(30, snap()).kind == "wait"
    assert s.observe(45, snap()).kind == "settled"


def test_a_new_event_restarts_the_quiet_period():
    s = core.Settler(0, quiet=45, timeout=1000)
    s.observe(0, snap(events=1))
    assert s.observe(40, snap(events=2)).kind == "wait"  # 40 秒で増えた
    assert s.observe(80, snap(events=2)).kind == "wait"  # 増えてから 40 秒
    assert s.observe(85, snap(events=2)).kind == "settled"


def test_waits_for_the_primary_event_and_for_wake_runs_and_actions():
    s = core.Settler(0, quiet=10, timeout=1000)
    assert "主役" in s.observe(100, snap(primary=False)).reason
    assert s.observe(200, snap(pending=1)).kind == "wait"
    assert s.observe(300, snap(pending=1)).kind == "wait"  # 受領証待ちは、何分たっても静止ではない
    assert s.observe(400, snap(active=True)).kind == "wait"
    assert s.observe(405, snap()).kind == "wait"  # Actions が動いていた最後の時刻から数える
    assert s.observe(410, snap()).kind == "settled"


def test_times_out_with_the_reason():
    s = core.Settler(0, quiet=10, timeout=60)
    verdict = s.observe(60, snap(primary=False))
    assert verdict.kind == "timeout"
    assert "主役" in verdict.reason


# ---- イベントの帰属 --------------------


def facts(key, event_type, subject, at=T0, **kw) -> core.EventFacts:
    return core.EventFacts(
        event_key=key, event_type=event_type, subject=subject, received_at=at, **kw
    )


def test_events_are_matched_by_identity_not_by_time_alone():
    pr = "nomhiro/proactive-agent-demo#12"
    found = [
        facts("a", "com.github.pull_request.opened", pr),
        facts("b", "com.github.pull_request.opened", "nomhiro/proactive-agent-demo#99"),
        facts("c", "com.github.issues.opened", "nomhiro/proactive-agent-demo#5"),
    ]
    att = core.Attribution(
        identity=[core.Match(subject=pr)],
        primary=[core.Match(type="com.github.pull_request.opened", subject=pr)],
    )
    mine, primary = att.split(found)
    assert [f.event_key for f in mine] == ["a"]
    assert primary == {"a"}


def test_the_after_condition_separates_two_items_on_the_same_pr():
    """項目 5（PR の作成）と 6（同じ PR のマージ）は、同じ番号の PR のイベントを持つ。"""
    pr = "nomhiro/proactive-agent-demo#12"
    opened = facts("opened", "com.github.pull_request.opened", pr, at=T0)
    merged = facts("merged", "com.github.pull_request.closed", pr, at=T0 + timedelta(minutes=3))
    six = core.Attribution(
        identity=[core.Match(subject=pr, after=T0 + timedelta(minutes=2))],
        primary=[core.Match(type="com.github.pull_request.closed", subject=pr)],
    )
    mine, primary = six.split([opened, merged])
    assert [f.event_key for f in mine] == ["merged"]
    assert primary == {"merged"}


def test_a_run_id_and_conclusion_pick_out_the_rerun_failure():
    failed = facts(
        "f", "com.github.workflow_run.completed", "r@main", run_id=7, conclusion="failure"
    )
    passed = facts(
        "p", "com.github.workflow_run.completed", "r@main", run_id=8, conclusion="success"
    )
    att = core.Attribution(
        identity=[core.Match(run_id=7)],
        primary=[
            core.Match(type="com.github.workflow_run.completed", run_id=7, conclusion="failure")
        ],
    )
    _, primary = att.split([failed, passed])
    assert primary == {"f"}


def test_facts_are_taken_from_the_payload_without_keeping_it():
    run = core.facts_from_event(
        "k",
        "com.github.workflow_run.completed",
        "r@main",
        T0,
        {
            "workflow_run": {
                "id": 5,
                "run_attempt": 2,
                "name": "Graph Update: pip in /.",
                "conclusion": "success",
                "head_branch": "main",
                "head_sha": "abc",
            },
            "sender": {"login": "ignored"},
        },
    )
    assert (run.run_id, run.run_attempt, run.branch, run.head_sha) == (5, 2, "main", "abc")
    assert run.run_name == "Graph Update: pip in /."
    assert not hasattr(run, "sender")
    push = core.facts_from_event("k2", "com.github.push", "r@refs/heads/x", T0, {"after": "def"})
    assert push.head_sha == "def"
    alert = core.facts_from_event(
        "k3",
        "com.github.dependabot_alert.created",
        "r#1",
        T0,
        {"alert": {"dependency": {"package": {"name": "zipp"}}}},
    )
    assert alert.package == "zipp"
    pull = core.facts_from_event(
        "k4",
        "com.github.pull_request.opened",
        "r#2",
        T0,
        {"pull_request": {"head": {"ref": "eval/r1/x", "sha": "1"}}},
    )
    assert (pull.branch, pull.head_sha) == ("eval/r1/x", "1")
    assert core.facts_from_event("k5", "t", None, T0, None).run_id is None


# ---- 伏せ字 --------------------


def test_redaction_hides_display_names_emails_and_guids():
    redact = core.Redactor(["山田 太郎", ""])
    text = "作者は山田 太郎（taro@example.com、oid 123e4567-e89b-12d3-a456-426614174000）"
    out = redact(text)
    assert "山田" not in out
    assert "@" not in out
    assert "123e4567" not in out
    assert "nomhiro" in redact("@nomhiro にお願い")  # ログインは伏せない（メンションに使う）


# ---- manifest --------------------


HEADER = "# 見出し\n"


def test_set_manifest_line_creates_replaces_and_appends():
    created = core.set_manifest_line("", "certifi", "2026.10.18", HEADER)
    assert created == "# 見出し\ncertifi==2026.10.18\n"
    replaced = core.set_manifest_line(created, "certifi", "2026.9.1", HEADER)
    assert replaced == "# 見出し\ncertifi==2026.9.1\n"
    appended = core.set_manifest_line(replaced, "zipp", "3.18.0", HEADER)
    assert appended.splitlines()[-2:] == ["certifi==2026.9.1", "zipp==3.18.0"]
    assert core.set_manifest_line(appended, "zipp", "3.18.0", HEADER) == appended  # 冪等


# ---- 報告 --------------------


def test_report_has_the_table_and_a_listing_with_post_texts_and_an_empty_grade_column():
    state = scenario_state()
    state.items[9].posts[0].text = "担当者がいません\n要約です"
    text = core.render_report(SCRIPT, ["r1"], [state])
    assert "| 指標 | r1 | 合計 |" in text
    assert "Triage の適合率（wake を正例）" in text
    assert "### 項目 10:" in text
    assert "担当者がいません<br>要約です" in text  # 改行は表の中で保てる形にする
    row = next(line for line in text.splitlines() if "担当者がいません" in line)
    assert row.endswith("| |")  # 採点の列は空
    assert "## 指標から外した項目" in text
    assert "（投稿なし）" in text


def test_items_never_run_are_left_out_of_metrics_and_invalid_list():
    state = core.new_state("t", T0)
    state.items[0].status = "done"
    m = core.score(SCRIPT, state)
    assert m.agent_e2e.n == 1  # 項目 1 だけ。残りの 25 件は未実行
    assert m.invalid == []
    assert core.item_listing(SCRIPT, ["t"], [state]).count("未実行") == 25
