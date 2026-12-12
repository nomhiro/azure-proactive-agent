"""プロジェクト demo の骨組み（M7 の単位 A1、設計書 20章）。まだ Azure には置かない。

公開リポジトリでは誰でも Issue とコメントを書ける。外の人の書き込みでエージェントを起こしたり、
判断モデルに回したりしないことを、seed のルールに実際のイベントを通して確かめる。
"""

import re
from datetime import UTC, datetime

import pytest

from fakes import REPO_ROOT
from proactive_agent.gateway import GatewayEvent
from proactive_agent.github_target import scopes_by_project
from proactive_agent.registry import load_config, load_project_rules_file
from proactive_agent.rules import Assignment, TriageRule, apply_rules, validate_project_rules

NOW = datetime(2026, 12, 14, tzinfo=UTC)
DEMO = REPO_ROOT / "demo"
REPO = "nomhiro/proactive-agent-demo"
TRUSTED = ["OWNER", "MEMBER", "COLLABORATOR"]
OUTSIDERS = [
    "NONE",
    "CONTRIBUTOR",
    "FIRST_TIMER",
    "FIRST_TIME_CONTRIBUTOR",
    "MANNEQUIN",
    "SOMETHING_GITHUB_ADDS_LATER",
    "owner",  # 大文字小文字の違いも通さない
    "",
    None,  # 項目がない
]


def demo_assignments() -> list[Assignment]:
    """有効な担当割り当て（config/assignments.yaml）のうち、demo のもの。コピーは持たない。"""
    config = load_config(REPO_ROOT / "config")
    return [a for a in config.assignments if a.project_id == "demo"]


def seed_rules() -> list[TriageRule]:
    return load_project_rules_file(DEMO / "rules" / "demo.yaml")


def event(type_: str, **data) -> GatewayEvent:
    return GatewayEvent(
        source="github",
        id="d1",
        type=type_,
        time=NOW,
        data={"repository": {"full_name": REPO, "default_branch": "main"}, **data},
    )


def decide(e: GatewayEvent) -> str:
    config = load_config(REPO_ROOT / "config")
    hit = apply_rules(e, config.ruleset.org, seed_rules(), NOW)
    assert hit is not None, "受け皿のルールがあるので、必ず何かに当たる"
    return hit.rule.action


def association(path: str, value: str | None) -> dict:
    """path（issue.author_association など）に値を置いた payload。None は項目なし。"""
    head, _, leaf = path.rpartition(".")
    return {head: {} if value is None else {leaf: value}}


# ---- 担当割り当てと charter ----


def test_the_demo_assignment_is_live_for_the_public_repo_and_allows_only_the_owner():
    (a,) = demo_assignments()
    assert (a.project_id, a.github, a.repos) == ("demo", "live", [REPO])
    assert a.allowed_logins == ["nomhiro"]


def test_the_demo_assignment_fits_next_to_the_other_projects():
    scopes = scopes_by_project(load_config(REPO_ROOT / "config").assignments)
    assert scopes["demo"].target == "live" and scopes["checkout-demo"].target == "sim"
    assert not (DEMO / "assignments.yaml").exists()  # 正本は config 1つ。写しは持たない


def test_the_charter_lists_only_the_github_login_and_no_directory_ids():
    charter = (DEMO / "memory" / "contoso" / "demo" / "charter.md").read_text(encoding="utf-8")
    members = re.search(
        r"## メンバー\n\| GitHub \| ロール \|\n\|---\|---\|\n((?:\|.*\n)+)", charter
    )
    assert members is not None
    logins = [row.split("|")[1].strip() for row in members.group(1).splitlines()]
    assert logins == demo_assignments()[0].allowed_logins
    assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", charter)
    assert "30 分" in charter and REPO in charter


# ---- seed のルール ----


def test_the_seed_rules_are_valid_next_to_the_org_rules():
    config = load_config(REPO_ROOT / "config")
    validate_project_rules(seed_rules(), config.ruleset.org)


def test_every_rule_that_wakes_or_asks_the_model_names_a_trusted_author_or_is_audited():
    """起こす・モデルに回すルールは、許可した作者を条件に持つ。例外は、作者の概念がない2つだけ。"""
    author_free = {"ci-default-branch-failed", "issue-p0-labeled"}
    for rule in seed_rules():
        if rule.action not in ("wake", "triage") or rule.rule_id in author_free:
            continue
        guards = [c for c in rule.match.where if c.path.endswith("author_association")]
        assert [g.one_of for g in guards] == [TRUSTED], rule.rule_id
    labeled = next(r for r in seed_rules() if r.rule_id == "issue-p0-labeled")
    assert any(c.path == "sender.login" and c.one_of == ["nomhiro"] for c in labeled.match.where)


@pytest.mark.parametrize("who", OUTSIDERS)
@pytest.mark.parametrize(
    ("type_", "path", "expected"),
    [
        ("com.github.issues.opened", "issue.author_association", "record"),
        ("com.github.issues.edited", "issue.author_association", "record"),
        ("com.github.issue_comment.created", "comment.author_association", "ignore"),
    ],
)
def test_outsiders_never_wake_the_agent_or_reach_the_model(type_, path, expected, who):
    assert decide(event(type_, **association(path, who))) == expected


@pytest.mark.parametrize("who", OUTSIDERS)
def test_an_outsiders_issue_with_a_p0_label_does_not_wake(who):
    issue = {"labels": [{"name": "P0"}], **association("issue.author_association", who)["issue"]}
    assert decide(event("com.github.issues.opened", issue=issue)) == "record"


@pytest.mark.parametrize("who", TRUSTED)
def test_the_owner_members_and_collaborators_can_wake_and_ask_the_model(who):
    assert (
        decide(event("com.github.issues.opened", **association("issue.author_association", who)))
        == "triage"
    )
    assert (
        decide(
            event(
                "com.github.issue_comment.created", **association("comment.author_association", who)
            )
        )
        == "triage"
    )
    p0 = {"issue": {"labels": [{"name": "P0"}], "author_association": who}}
    assert decide(event("com.github.issues.opened", **p0)) == "wake"


def test_a_p0_label_applied_by_the_owner_wakes_and_by_anyone_else_does_not():
    base = {"label": {"name": "P0"}, "issue": {"author_association": "NONE"}}
    assert decide(event("com.github.issues.labeled", **base, sender={"login": "nomhiro"})) == "wake"
    assert (
        decide(event("com.github.issues.labeled", **base, sender={"login": "stranger"})) == "record"
    )


def test_events_with_no_specific_rule_are_ignored_not_sent_to_the_model():
    assert decide(event("com.github.pull_request.synchronize")) == "ignore"
    assert (
        decide(
            event(
                "com.github.workflow_run.completed",
                workflow_run={"conclusion": "success", "head_branch": "main"},
            )
        )
        == "ignore"
    )
    assert decide(event("com.github.check_run.completed")) == "ignore"


def test_the_twelve_three_table_still_holds_for_system_events():
    failed = {"workflow_run": {"conclusion": "failure", "head_branch": "main"}}
    assert decide(event("com.github.workflow_run.completed", **failed)) == "wake"
    branch = {"workflow_run": {"conclusion": "failure", "head_branch": "feature"}}
    assert decide(event("com.github.workflow_run.completed", **branch)) == "ignore"
    assert decide(event("com.github.push")) == "ignore"
    assert decide(event("com.github.pull_request.opened")) == "record"
    assert decide(event("com.github.pull_request_review.submitted")) == "record"
    critical = {"alert": {"security_advisory": {"severity": "critical"}}}
    assert decide(event("com.github.dependabot_alert.created", **critical)) == "wake"
    assert decide(event("com.github.dependabot_alert.created")) == "record"
    bot = {"sender": {"type": "Bot", "login": "dependabot[bot]"}}
    assert decide(event("com.github.issues.opened", **bot)) == "ignore"
