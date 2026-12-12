"""影の評価（M6、設計書 19章）。判断ログの再生が、判断の変わるイベントだけを出すことを見る。"""

import random
from datetime import timedelta

from fakes import NOW, real_config
from fakes_rules import (
    PROJECT,
    days_ago,
    event_of,
    model_decision,
    project_rules,
    recorded,
    rule,
)
from proactive_agent.shadow import replay

ORG = real_config().ruleset.org
SINCE = days_ago(14)

PR_OPENED = "com.github.pull_request.opened"
PUSH = "com.github.push"


def run(decisions, events, base, candidate, *, since=SINCE):
    archive = {e.event_key: e for e in events}
    return replay(PROJECT, decisions, archive, ORG, base, candidate, since, NOW)


def test_only_the_events_whose_decision_changes_are_listed_with_base_candidate_and_recorded():
    pr = event_of("pr-opened", "pr")
    push = event_of("push", "push")
    base = project_rules(
        rule("record-pr", "record", PR_OPENED), rule("ignore-push", "ignore", PUSH)
    )
    candidate = project_rules(
        rule("ignore-pr", "ignore", PR_OPENED), rule("ignore-push", "ignore", PUSH)
    )
    decisions = [
        recorded(pr, "record", rule_id="record-pr"),
        recorded(push, "ignore", rule_id="ignore-push"),
    ]

    report = run(decisions, [pr, push], base, candidate)

    assert (report.replayed, report.unreplayable) == (2, 0)
    (row,) = report.changed
    assert row.event_key == pr.event_key
    assert (row.recorded.decision, row.base.decision, row.candidate.decision) == (
        "record",
        "record",
        "ignore",
    )
    assert (row.base.rule_id, row.candidate.rule_id) == ("record-pr", "ignore-pr")
    assert (row.quieting, row.caution) == (False, False)
    assert (report.base_version, report.candidate_version) == (base.version, candidate.version)


def test_a_difference_caused_only_by_an_earlier_version_switch_is_not_listed():
    """記録された判断が、いまの有効な版と違っていても、候補が base と同じなら一覧に出ない。"""
    pr = event_of("pr-opened", "pr")
    base = project_rules(rule("record-pr", "record", PR_OPENED))
    candidate = project_rules(rule("record-pr", "record", PR_OPENED), rule("x", "ignore", PUSH))
    old_decision = recorded(pr, "wake", rule_id="old-rule", urgency="high")  # 昔の版では wake

    report = run([old_decision], [pr], base, candidate)

    assert report.changed == []
    assert report.replayed == 1


def test_model_decisions_are_reused_unless_the_candidate_takes_the_event_over():
    comment = event_of("issue-comment", "c1")
    other = event_of("issue-comment", "c2")
    decisions = [
        model_decision(comment, "record"),
        model_decision(other, "wake"),
    ]
    base = project_rules()
    # 候補は issue_comment の1件目と同じ種類を ignore にする（2件とも同じ type）
    candidate = project_rules(rule("learned-comment", "ignore", comment.type))

    report = run(decisions, [comment, other], base, candidate)

    assert report.model_to_rule == 2  # どちらもモデルからルールに移る
    changes = {r.event_key: (r.base.decision, r.candidate.decision) for r in report.changed}
    # record のまま ignore になるもの、wake が ignore になるもの。base ではモデルの記録を使う
    assert changes == {comment.event_key: ("record", "ignore"), other.event_key: ("wake", "ignore")}
    (quieted,) = [r for r in report.changed if r.quieting]
    assert quieted.event_key == other.event_key


def test_a_rule_that_stops_matching_leaves_the_event_undetermined_not_guessed():
    pr = event_of("pr-opened", "pr")
    base = project_rules(rule("record-pr", "record", PR_OPENED))
    candidate = project_rules(rule("record-push", "record", PUSH))

    report = run([recorded(pr, "record", rule_id="record-pr")], [pr], base, candidate)

    (row,) = report.changed
    assert (row.base.decision, row.candidate.decision) == ("record", "undetermined")
    assert row.candidate.by == "undetermined"
    assert report.rule_to_model == 1


def test_waking_events_that_become_quieter_are_flagged_and_high_urgency_needs_attention():
    ci = event_of("ci-failed", "ci")
    comment = event_of("issue-comment", "cm")
    base = project_rules(
        rule("wake-ci", "wake", ci.type, urgency="high"),
        rule("wake-comment", "wake", comment.type, urgency="normal"),
    )
    candidate = project_rules(
        rule("record-ci", "record", ci.type), rule("ignore-comment", "ignore", comment.type)
    )
    decisions = [
        recorded(ci, "wake", rule_id="wake-ci", urgency="high"),
        recorded(comment, "wake", rule_id="wake-comment"),
    ]

    report = run(decisions, [ci, comment], base, candidate)

    by_key = {r.event_key: r for r in report.changed}
    assert (by_key[ci.event_key].quieting, by_key[ci.event_key].caution) == (True, True)
    assert (by_key[comment.event_key].quieting, by_key[comment.event_key].caution) == (True, False)
    assert (report.quieting, report.caution) == (2, 1)


def test_louder_changes_are_not_quieting():
    pr = event_of("pr-opened", "pr")
    base = project_rules(rule("record-pr", "record", PR_OPENED))
    candidate = project_rules(rule("wake-pr", "wake", PR_OPENED))
    report = run([recorded(pr, "record", rule_id="record-pr")], [pr], base, candidate)
    assert [(r.quieting, r.caution) for r in report.changed] == [(False, False)]


def test_events_without_an_archived_body_are_counted_but_not_replayed():
    pr = event_of("pr-opened", "pr")
    old = event_of("pr-opened", "old")
    decisions = [recorded(pr, "record"), recorded(old, "record")]
    report = run(decisions, [pr], project_rules(), project_rules(rule("x", "ignore", PR_OPENED)))
    assert (report.replayed, report.unreplayable) == (1, 1)


def test_duplicates_other_projects_and_decisions_outside_the_period_are_left_out():
    pr = event_of("pr-opened", "pr")
    base = project_rules()
    candidate = project_rules(rule("ignore-pr", "ignore", PR_OPENED))
    dup = recorded(pr, "ignore", by="dedupe")
    elsewhere = recorded(pr, "record", project_id="another")
    too_old = recorded(pr, "record", decided_at=SINCE - timedelta(seconds=1))
    # 判断がモデルでもルールでもない dedupe と、ほかのプロジェクト、期間外は、数にも入らない
    report = run([dup, elsewhere, too_old], [pr], base, candidate)
    assert (report.replayed, report.unreplayable, report.changed) == (0, 0, [])


def test_the_same_inputs_give_the_same_report_in_any_input_order():
    events = [event_of("pr-opened", f"d{i}") for i in range(6)]
    decisions = [recorded(e, "record", rule_id="r") for e in events]
    base = project_rules(rule("r", "record", PR_OPENED))
    candidate = project_rules(rule("i", "ignore", PR_OPENED))
    first = run(decisions, events, base, candidate)
    shuffled = decisions[:]
    random.Random(1).shuffle(shuffled)
    second = run(shuffled, events[::-1], base, candidate)
    assert first == second
    assert [r.event_key for r in first.changed] == sorted(
        e.event_key for e in events
    )  # received_at が同じなら event_key 順


def test_an_expired_learned_rule_does_not_apply_in_the_replay():
    pr = event_of("pr-opened", "pr")
    live = rule("learned-pr", "ignore", PR_OPENED, layer="learned", expires_at=NOW + timedelta(1))
    dead = rule("learned-pr", "ignore", PR_OPENED, layer="learned", expires_at=NOW - timedelta(1))
    decisions = [recorded(pr, "record", rule_id="r")]
    base = project_rules(rule("r", "record", PR_OPENED))
    assert run(decisions, [pr], base, project_rules(*base.rules, live)).changed == []
    # r が先に当たるので、learned は効かない（決まった判断は下の層で書き換わらない）
    only_learned = project_rules(live)
    assert [r.candidate.decision for r in run(decisions, [pr], base, only_learned).changed] == [
        "ignore"
    ]
    assert run(decisions, [pr], base, project_rules(dead)).changed[0].candidate.decision == (
        "undetermined"
    )
