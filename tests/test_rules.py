import copy
from datetime import timedelta

import pytest

from fakes import NOW, REPO_ROOT, github_event, real_config, seed_rules
from fakes_rules import rule
from proactive_agent.registry import load_project_rules_file, load_ruleset
from proactive_agent.rules import (
    Condition,
    TriageRule,
    apply_rules,
    route,
    rules_version,
    validate_project_rules,
)

CONFIG = real_config()
PROJECT = "checkout-demo"
CHECKOUT = seed_rules().rules  # demo/rules/checkout-demo.yaml（seed の元）


def decide(event, project=CHECKOUT):
    return apply_rules(event, CONFIG.ruleset.org, project, NOW)


def hit(sample_key: str, **kwargs):
    return decide(github_event(sample_key, **kwargs))


@pytest.mark.parametrize(
    "sample, rule_id, action",
    [
        ("ci-failed", "ci-default-branch-failed", "wake"),
        ("p0-issue", "issue-p0-opened", "wake"),
        ("dependabot-critical", "org-dependabot-critical", "wake"),
        ("pr-opened", "record-pr-opened", "record"),
        ("push", "ignore-push", "ignore"),
        ("bot-issue", "ignore-bot-sender-type", "ignore"),
        ("untriaged-bug", "model-issues", "triage"),
        ("issue-comment", "model-issue-comment", "triage"),
    ],
)
def test_sample_events_hit_the_documented_rule(sample, rule_id, action):
    found = hit(sample)
    assert found is not None
    assert (found.rule.rule_id, found.rule.action) == (rule_id, action)


def test_dependabot_critical_from_a_bot_still_wakes_because_org_rules_come_first():
    event = github_event("dependabot-critical")
    assert event.data["sender"]["type"] == "Bot"
    found = decide(event)
    assert found.rule.layer == "org" and found.rule.action == "wake"


def test_failed_ci_on_a_feature_branch_does_not_wake():
    event = github_event("ci-failed")
    data = copy.deepcopy(event.data)
    data["workflow_run"]["head_branch"] = "feature/x"
    branch_event = event.model_copy(update={"data": data})
    assert decide(branch_event) is None


def test_event_matching_no_rule_goes_to_the_model_path():
    event = github_event("pr-opened").model_copy(update={"type": "com.github.pull_request.edited"})
    assert decide(event) is None


def test_unmerged_closed_pr_is_not_recorded_by_the_merge_rule():
    event = github_event("pr-opened")
    data = copy.deepcopy(event.data)
    data["action"] = "closed"
    closed = event.model_copy(update={"type": "com.github.pull_request.closed", "data": data})
    assert decide(closed) is None
    data["pull_request"]["merged"] = True
    merged = closed.model_copy(update={"data": data})
    assert decide(merged).rule.rule_id == "record-pr-merged"


def test_a_project_without_rules_gets_only_the_org_rules():
    assert decide(github_event("push"), project=()) is None
    assert decide(github_event("dependabot-critical"), project=()).rule.layer == "org"


def test_routing_by_repository_ignores_case_and_requires_an_assignment():
    event = github_event("pr-opened", repo="Contoso/Checkout-API")
    assert [a.project_id for a in route(event, CONFIG.assignments)] == [PROJECT]
    assert route(github_event("other-repo"), CONFIG.assignments) == []


def test_ruleset_version_is_stable_and_changes_with_content():
    config = real_config()
    assert len(config.ruleset.version) == 12
    assert config.ruleset.version == real_config().ruleset.version
    changed = load_ruleset(
        {
            "org": [
                {
                    "rule_id": "x",
                    "layer": "org",
                    "match": {"type": "*"},
                    "action": "wake",
                }
            ]
        }
    )
    assert changed.version != config.ruleset.version


def test_ruleset_rejects_a_rule_placed_in_the_wrong_layer_or_duplicated():
    rule = {"rule_id": "x", "layer": "project", "match": {}, "action": "ignore"}
    with pytest.raises(ValueError):
        load_ruleset({"org": [rule]})
    org_rule = {**rule, "layer": "org"}
    with pytest.raises(ValueError):
        load_ruleset({"org": [org_rule, org_rule]})
    with pytest.raises(ValueError):
        load_ruleset({"projects": {"p": [rule]}})  # projects は YAML に持たない


@pytest.mark.parametrize("kwargs", [{}, {"equals": 1, "exists": True}])
def test_a_condition_needs_exactly_one_operator(kwargs):
    with pytest.raises(ValueError):
        Condition(path="a", **kwargs)


def test_conditions_do_not_confuse_booleans_numbers_and_strings():
    assert Condition(path="a", equals=True).holds({"a": True})
    assert not Condition(path="a", equals=True).holds({"a": 1})
    assert not Condition(path="a", equals=1).holds({"a": "1"})
    assert Condition(path="a.b", one_of=["x", "y"]).holds({"a": [{"b": "y"}]})
    assert Condition(path="a", exists=False).holds({})


# ---- M6: learned の層と、プロジェクトの版 ----

PR_OPENED = "com.github.pull_request.opened"
TRIAGE_COMMENTS = rule("model-comments", "triage", "com.github.issue_comment.*")


def learned(rule_id: str, action: str, type: str, **kwargs):
    return rule(
        rule_id, action, type, layer="learned", expires_at=NOW + timedelta(days=30), **kwargs
    )


def test_a_learned_rule_replaces_the_model_route_of_a_project_triage_rule():
    comment = github_event("issue-comment")
    found = decide(comment, [TRIAGE_COMMENTS])
    assert (found.rule.rule_id, found.rule.action) == ("model-comments", "triage")

    taken_over = decide(comment, [TRIAGE_COMMENTS, learned("learned-c", "ignore", comment.type)])
    assert (taken_over.rule.rule_id, taken_over.rule.layer) == ("learned-c", "learned")


def test_a_learned_rule_never_overrides_a_decided_project_or_org_rule():
    pr = github_event("pr-opened")
    project = [rule("record-pr", "record", PR_OPENED), learned("learned-pr", "wake", PR_OPENED)]
    assert decide(pr, project).rule.rule_id == "record-pr"

    dependabot = github_event("dependabot-critical")
    ignore_all = learned("learned-all", "ignore", "*")
    assert decide(dependabot, [ignore_all]).rule.layer == "org"


def test_an_org_triage_rule_is_not_replaced_by_lower_layers():
    org = [rule("org-model", "triage", PR_OPENED, layer="org")]
    pr = github_event("pr-opened")
    found = apply_rules(pr, org, [learned("learned-pr", "ignore", PR_OPENED)], NOW)
    assert found.rule.rule_id == "org-model"


def test_an_expired_learned_rule_does_not_match():
    pr = github_event("pr-opened")
    expiring = learned("learned-pr", "ignore", PR_OPENED)
    assert apply_rules(pr, [], [expiring], expiring.expires_at - timedelta(seconds=1)).rule
    assert apply_rules(pr, [], [expiring], expiring.expires_at) is None


def test_expires_at_is_required_for_learned_and_forbidden_elsewhere():
    base = {"rule_id": "x", "match": {}, "action": "ignore"}
    with pytest.raises(ValueError):
        TriageRule.model_validate({**base, "layer": "learned"})
    with pytest.raises(ValueError):
        TriageRule.model_validate({**base, "layer": "project", "expires_at": NOW})
    with pytest.raises(ValueError):
        TriageRule.model_validate({**base, "layer": "learned", "expires_at": "2026-12-20T00:00:00"})


def test_project_rules_are_validated_for_layer_order_and_duplicate_ids():
    project = rule("a", "record", PR_OPENED)
    late_project = rule("b", "ignore", "x")
    with pytest.raises(ValueError, match="learned より前"):
        validate_project_rules([learned("l", "ignore", "y"), late_project], CONFIG.ruleset.org)
    with pytest.raises(ValueError, match="重複"):
        validate_project_rules([project, project], [])
    with pytest.raises(ValueError, match="org"):
        validate_project_rules([rule("o", "wake", "x", layer="org")], [])
    validate_project_rules([project, late_project, learned("l", "ignore", "y")], [])


def test_the_project_version_depends_on_content_and_order_only():
    a, b = rule("a", "record", "x"), rule("b", "ignore", "y")
    assert rules_version([a, b]) == rules_version([a.model_copy(), b.model_copy()])
    assert rules_version([a, b]) != rules_version([b, a])
    assert len(rules_version([a])) == 12


def test_the_seed_files_are_valid_project_rules():
    for name in ("checkout-demo", "verify-m6", "verify-m6-v2"):
        rules = load_project_rules_file(REPO_ROOT / "demo" / "rules" / f"{name}.yaml")
        validate_project_rules(rules, CONFIG.ruleset.org)
        assert {r.layer for r in rules} == {"project"}
