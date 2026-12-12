"""変更案（M6、設計書 19章）。集計の案が、決まった条件のときだけ、決まった形で出ることを見る。"""

from datetime import timedelta

import pytest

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
from proactive_agent.proposals import (
    AggregationParams,
    NoChange,
    aggregate,
    make_proposal,
    proposal_id_for,
)
from proactive_agent.rules import ProjectRules
from proactive_agent.triage import TriageDecision

ORG = real_config().ruleset.org
NONE = ProjectRules(PROJECT, None)
PARAMS = AggregationParams(window_days=14, min_count=5, min_confidence=0.8, expiry_days=30)


def comments(n: int, choice="ignore", top=0.9, **kwargs) -> list[TriageDecision]:
    return [
        model_decision(event_of("issue-comment", f"{choice}{i}"), choice, top, **kwargs)
        for i in range(n)
    ]


def test_a_kind_of_event_the_model_always_decides_the_same_way_becomes_a_learned_rule():
    (candidate,) = aggregate(PROJECT, comments(5), NONE, PARAMS, NOW)

    (learned,) = candidate.rules
    assert learned.rule_id == "learned-com-github-issue-comment-created"
    assert (learned.layer, learned.action, learned.match.type) == (
        "learned",
        "ignore",
        "com.github.issue_comment.created",
    )
    assert learned.expires_at == NOW + timedelta(days=30)
    e = candidate.evidence
    assert (e.event_type, e.decision, e.count, e.mean_probability) == (
        "com.github.issue_comment.created",
        "ignore",
        5,
        0.9,
    )


def test_the_proposal_keeps_the_existing_rules_and_adds_the_learned_rule_last():
    base = project_rules(rule("record-pr", "record", "com.github.pull_request.opened"))
    (candidate,) = aggregate(PROJECT, comments(5), base, PARAMS, NOW)
    assert [r.rule_id for r in candidate.rules] == [
        "record-pr",
        "learned-com-github-issue-comment-created",
    ]


@pytest.mark.parametrize(
    "decisions, why",
    [
        (comments(4), "件数が足りない"),
        (comments(3) + comments(2, "wake"), "判断がそろっていない"),
        (comments(5, top=0.7), "確率の平均がしきい値に届かない"),
        (comments(5, decided_at=days_ago(15)), "期間の外"),
    ],
)
def test_no_proposal_unless_count_agreement_confidence_and_period_all_hold(decisions, why):
    assert aggregate(PROJECT, decisions, NONE, PARAMS, NOW) == [], why


def test_decisions_the_model_did_not_really_choose_are_not_counted():
    """しきい値に届かず record に倒した判断と、拒否した判断は、集計の根拠にしない。"""
    good = comments(4)
    event = event_of("issue-comment", "fallback")
    fallback = recorded(  # wake を 0.55 で選んだが、しきい値に届かず record になった
        event,
        "record",
        by="model",
        probabilities={"wake": 0.55, "record": 0.4, "ignore": 0.05},
        model_choice="wake",
    )
    refused = recorded(event_of("issue-comment", "refused"), "record", by="model", probabilities={})
    before_m6 = recorded(  # model_choice のない（M6 より前の）判断
        event_of("issue-comment", "old"),
        "ignore",
        by="model",
        probabilities={"wake": 0.05, "record": 0.05, "ignore": 0.9},
    )

    assert aggregate(PROJECT, [*good, fallback, refused, before_m6], NONE, PARAMS, NOW) == []
    (found,) = aggregate(PROJECT, [*comments(5), fallback, refused, before_m6], NONE, PARAMS, NOW)
    assert (found.evidence.count, found.evidence.excluded) == (5, 3)


def test_rule_decisions_other_projects_and_duplicates_are_not_counted():
    ruled = [recorded(event_of("issue-comment", f"r{i}"), "ignore", rule_id="x") for i in range(5)]
    other = [
        model_decision(event_of("issue-comment", f"o{i}"), "ignore").model_copy(
            update={"project_id": "another"}
        )
        for i in range(5)
    ]
    assert aggregate(PROJECT, ruled + other, NONE, PARAMS, NOW) == []


def test_a_kind_already_covered_by_a_learned_rule_is_not_proposed_again():
    learned = rule(
        "learned-com-github-issue-comment-created",
        "ignore",
        layer="learned",
        expires_at=NOW + timedelta(days=1),
    )
    assert aggregate(PROJECT, comments(5), project_rules(learned), PARAMS, NOW) == []


def test_the_same_inputs_give_the_same_proposal_id_and_a_no_op_is_refused():
    base = project_rules(rule("record-pr", "record", "com.github.pull_request.opened"))
    (candidate,) = aggregate(PROJECT, comments(5), base, PARAMS, NOW)
    first = make_proposal(
        PROJECT, base, candidate.rules, ORG, origin="aggregation", created_by="agg", now=NOW
    )
    again = make_proposal(
        PROJECT, base, candidate.rules, ORG, origin="aggregation", created_by="agg", now=NOW
    )
    assert first.id == again.id == proposal_id_for(PROJECT, base.version, first.candidate_version)
    assert first.status == "draft" and first.base_version == base.version
    with pytest.raises(NoChange):
        make_proposal(PROJECT, base, list(base.rules), ORG, origin="human", created_by="h", now=NOW)


def test_a_candidate_that_breaks_the_rules_of_layers_is_refused():
    clash = rule("org-dependabot-critical", "ignore", "x")  # org の rule_id と重複
    with pytest.raises(ValueError):
        make_proposal(PROJECT, NONE, [clash], ORG, origin="human", created_by="h", now=NOW)
