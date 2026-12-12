"""ルールの運用（M6、設計書 19章）。seed、有効化、切り戻しの条件と、守るべき不変条件を見る。"""

from datetime import timedelta

import pytest

from fakes import NOW, real_config, real_policy
from fakes_rules import (
    LEADER,
    OTHER,
    PROJECT,
    FakeRuleStore,
    event_of,
    members_with,
    recorded,
    rule,
)
from proactive_agent.proposals import make_proposal
from proactive_agent.rule_admin import (
    ActivationDenied,
    NotEvaluated,
    QuietingNotAcknowledged,
    RuleError,
    StaleProposal,
    activate,
    evaluate,
    read_project_rules,
    rollback,
    seed,
)
from proactive_agent.rules import ProjectRules, apply_rules
from proactive_agent.rulestore import RuleConflict

ORG = real_config().ruleset.org
ROLE = real_policy().rules_activate
PR_OPENED = "com.github.pull_request.opened"
CI = "com.github.workflow_run.completed"
SINCE = NOW - timedelta(days=14)

V1 = [rule("record-pr", "record", PR_OPENED)]
V2 = [rule("ignore-pr", "ignore", PR_OPENED)]


def seeded(rules=V1) -> FakeRuleStore:
    store = FakeRuleStore()
    seed(store, PROJECT, rules, ORG, NOW)
    return store


def propose(store, rules, **kwargs):
    base = read_project_rules(store, PROJECT, ORG)
    return make_proposal(
        PROJECT, base, rules, ORG, origin="human", created_by="author", now=NOW, **kwargs
    )


def evaluated(store, rules, decisions=(), events=()):
    proposal = propose(store, rules)
    store.put_proposal(proposal)
    archive = {e.event_key: e for e in events}
    return evaluate(store, proposal, list(decisions), archive, ORG, SINCE, NOW)


def do_activate(store, proposal_id, *, actor=LEADER, members=None, **kwargs):
    return activate(
        store,
        members or members_with(ROLE),
        ROLE,
        PROJECT,
        proposal_id,
        actor,
        "テスト",
        NOW,
        **kwargs,
    )


def test_seed_makes_the_first_version_active_and_is_safe_to_repeat():
    store = FakeRuleStore()
    version, created = seed(store, PROJECT, V1, ORG, NOW)
    assert created and version.origin == "seed" and version.parent is None
    assert store.actives[PROJECT].version == version.version
    assert [h.kind for h in store.actives[PROJECT].history] == ["seed"]

    again, created_again = seed(store, PROJECT, V1, ORG, NOW)
    assert not created_again and again == version
    assert len(store.actives[PROJECT].history) == 1


def test_seed_does_not_overwrite_a_different_active_version():
    store = seeded()
    with pytest.raises(RuleError, match="上書きしない"):
        seed(store, PROJECT, V2, ORG, NOW)


def test_activation_switches_the_pointer_and_records_who_when_and_from_which_version():
    store = seeded()
    proposal = evaluated(store, V2)

    active = do_activate(store, proposal.id)

    assert active.version == proposal.candidate_version
    entry = active.history[-1]
    assert (entry.kind, entry.by, entry.from_version, entry.to_version, entry.proposal_id) == (
        "activate",
        LEADER,
        proposal.base_version,
        proposal.candidate_version,
        proposal.id,
    )
    assert store.proposals[(PROJECT, proposal.id)].status == "activated"
    created = store.versions[(PROJECT, proposal.candidate_version)]
    assert (created.origin, created.parent) == ("proposal", proposal.base_version)
    assert read_project_rules(store, PROJECT, ORG).rules == tuple(V2)


def test_a_person_without_the_role_or_outside_the_project_cannot_activate():
    store = seeded()
    proposal = evaluated(store, V2)
    before = store.actives[PROJECT]

    with pytest.raises(ActivationDenied) as no_role:
        do_activate(store, proposal.id, actor=OTHER)
    with pytest.raises(ActivationDenied) as stranger:
        do_activate(store, proposal.id, actor="stranger")

    assert (no_role.value.reason, stranger.value.reason) == ("missing_role", "not_member")
    assert store.actives[PROJECT] == before  # 有効な版は変わらない
    assert store.proposals[(PROJECT, proposal.id)].status == "evaluated"


def test_the_required_role_comes_from_the_policy_not_a_hard_coded_name():
    store = seeded()
    proposal = evaluated(store, V2)
    with pytest.raises(ActivationDenied):
        do_activate(store, proposal.id, members=members_with("pm"))  # leader が要る
    assert do_activate(store, proposal.id, members=members_with(ROLE)).version


def test_an_unevaluated_proposal_cannot_be_activated():
    store = seeded()
    proposal = propose(store, V2)
    store.put_proposal(proposal)
    with pytest.raises(NotEvaluated):
        do_activate(store, proposal.id)


def test_a_proposal_whose_base_is_no_longer_active_must_be_evaluated_again():
    """間に入った版の変更を、黙って消さない。"""
    store = seeded()
    first = evaluated(store, V2)
    other = evaluated(store, [rule("wake-ci", "wake", CI, urgency="high"), *V1])
    do_activate(store, other.id)

    with pytest.raises(StaleProposal):
        do_activate(store, first.id)
    with pytest.raises(StaleProposal):
        evaluate(store, first, [], {}, ORG, SINCE, NOW)
    assert read_project_rules(store, PROJECT, ORG).rules == tuple(other.rules)


def test_a_shadow_report_for_another_pair_is_not_accepted():
    store = seeded()
    proposal = evaluated(store, V2)
    stale_report = proposal.shadow.model_copy(update={"candidate_version": "000000000000"})
    store.put_proposal(proposal.model_copy(update={"shadow": stale_report}))
    with pytest.raises(NotEvaluated):
        do_activate(store, proposal.id)


def wake_to_quiet():
    ci = event_of("ci-failed", "ci")
    base_rules = [rule("wake-ci", "wake", CI, urgency="high")]
    decisions = [recorded(ci, "wake", rule_id="wake-ci", urgency="high")]
    return ci, base_rules, decisions


def test_a_change_that_quiets_a_high_urgency_wake_needs_explicit_acknowledgement():
    ci, base_rules, decisions = wake_to_quiet()
    store = seeded(base_rules)
    proposal = evaluated(store, [rule("ignore-ci", "ignore", CI)], decisions, [ci])
    assert proposal.shadow.caution == 1

    with pytest.raises(QuietingNotAcknowledged):
        do_activate(store, proposal.id)
    assert read_project_rules(store, PROJECT, ORG).rules == tuple(base_rules)

    active = do_activate(store, proposal.id, accept_quieting=True)
    assert active.version == proposal.candidate_version


def test_a_quieter_change_for_a_normal_urgency_wake_does_not_need_acknowledgement():
    ci = event_of("ci-failed", "ci")
    store = seeded([rule("wake-ci", "wake", CI, urgency="normal")])
    proposal = evaluated(
        store,
        [rule("ignore-ci", "ignore", CI)],
        [recorded(ci, "wake", rule_id="wake-ci")],
        [ci],
    )
    assert (proposal.shadow.quieting, proposal.shadow.caution) == (1, 0)
    assert do_activate(store, proposal.id).version == proposal.candidate_version


def test_rollback_returns_to_the_previous_version_and_the_decisions_return_with_it():
    store = seeded()
    pr = event_of("pr-opened", "pr")
    proposal = evaluated(store, V2)
    do_activate(store, proposal.id)

    active = rollback(store, members_with(ROLE), ROLE, PROJECT, None, LEADER, "戻す", NOW)

    assert active.version == proposal.base_version
    assert active.history[-1].kind == "rollback"
    assert active.history[-1].from_version == proposal.candidate_version
    assert read_project_rules(store, PROJECT, ORG).rules == tuple(V1)
    # 版は消えていない。また有効にもできる
    assert (PROJECT, proposal.candidate_version) in store.versions
    assert (
        apply_rules(pr, ORG, read_project_rules(store, PROJECT, ORG).rules, NOW).rule.action
        == "record"
    )


def test_rollback_skips_the_shadow_evaluation_but_not_the_role():
    store = seeded()
    do_activate(store, evaluated(store, V2).id)
    with pytest.raises(ActivationDenied):
        rollback(store, members_with(ROLE), ROLE, PROJECT, None, OTHER, "戻す", NOW)
    rollback(store, members_with(ROLE), ROLE, PROJECT, None, LEADER, "戻す", NOW)


def test_rollback_to_an_unknown_or_current_version_is_refused():
    store = seeded()
    members = members_with(ROLE)
    with pytest.raises(RuleError, match="戻り先"):
        rollback(store, members, ROLE, PROJECT, None, LEADER, "戻す", NOW)
    current = store.actives[PROJECT].version
    with pytest.raises(RuleError, match="いま有効"):
        rollback(store, members, ROLE, PROJECT, current, LEADER, "戻す", NOW)
    with pytest.raises(RuleError, match="がない"):
        rollback(store, members, ROLE, PROJECT, "ffffffffffff", LEADER, "戻す", NOW)


def test_two_switches_racing_on_the_pointer_lose_one_instead_of_overwriting():
    store = seeded()
    proposal = evaluated(store, V2)
    store.inject_conflict = True  # 読んだあとに別の操作が印を書き換える
    with pytest.raises(RuleConflict):
        do_activate(store, proposal.id)
    assert read_project_rules(store, PROJECT, ORG).rules == tuple(V1)


def test_a_project_without_a_pointer_has_no_project_rules_and_can_activate_a_first_version():
    store = FakeRuleStore()
    assert read_project_rules(store, PROJECT, ORG) == ProjectRules(PROJECT, None)
    proposal = evaluated(store, V1)
    assert proposal.base_version is None
    assert do_activate(store, proposal.id).history[-1].from_version is None


def test_a_version_whose_content_does_not_match_its_hash_is_not_loaded():
    store = seeded()
    ((_, stored),) = store.versions.items()
    tampered = stored.model_dump(mode="json")
    tampered["rules"][0]["action"] = "wake"
    with pytest.raises(ValueError):
        type(stored).model_validate(tampered)
