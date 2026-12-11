import copy

import pytest

from fakes import github_event, real_config
from proactive_agent.registry import load_ruleset
from proactive_agent.rules import Condition, apply_rules, route

CONFIG = real_config()
PROJECT = "checkout-demo"


def hit(sample_key: str, **kwargs):
    return apply_rules(github_event(sample_key, **kwargs), PROJECT, CONFIG.ruleset)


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
    found = apply_rules(event, PROJECT, CONFIG.ruleset)
    assert found.rule.layer == "org" and found.rule.action == "wake"


def test_failed_ci_on_a_feature_branch_does_not_wake():
    event = github_event("ci-failed")
    data = copy.deepcopy(event.data)
    data["workflow_run"]["head_branch"] = "feature/x"
    branch_event = event.model_copy(update={"data": data})
    assert apply_rules(branch_event, PROJECT, CONFIG.ruleset) is None


def test_event_matching_no_rule_goes_to_the_model_path():
    event = github_event("pr-opened").model_copy(update={"type": "com.github.pull_request.edited"})
    assert apply_rules(event, PROJECT, CONFIG.ruleset) is None


def test_unmerged_closed_pr_is_not_recorded_by_the_merge_rule():
    event = github_event("pr-opened")
    data = copy.deepcopy(event.data)
    data["action"] = "closed"
    closed = event.model_copy(update={"type": "com.github.pull_request.closed", "data": data})
    assert apply_rules(closed, PROJECT, CONFIG.ruleset) is None
    data["pull_request"]["merged"] = True
    merged = closed.model_copy(update={"data": data})
    assert apply_rules(merged, PROJECT, CONFIG.ruleset).rule.rule_id == "record-pr-merged"


def test_project_rules_apply_only_to_their_project():
    assert apply_rules(github_event("push"), "another-project", CONFIG.ruleset) is None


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
    with pytest.raises(ValueError):
        load_ruleset({"projects": {"p": [rule, rule]}})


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
