from datetime import timedelta

import pytest

from fakes import NOW, FakeModel, github_event, make_harness, verdict
from fakes_rules import project_rules, rule
from proactive_agent.triage import inbox_event_id, triage_one

PROJECT = "checkout-demo"


def test_rule_decided_wake_reaches_the_inbox_without_calling_the_model():
    h = make_harness()
    event = github_event("ci-failed")
    (decision,) = triage_one(event, 1, h.deps)

    assert (decision.decision, decision.decided_by, decision.rule_id) == (
        "wake",
        "rule",
        "ci-default-branch-failed",
    )
    assert decision.status == "delivered"
    org_version = h.deps.config.ruleset.version
    project_version = h.rules.by_project[PROJECT].version
    assert (decision.org_version, decision.project_version) == (org_version, project_version)
    assert decision.ruleset_version == f"{org_version}+{project_version}"
    assert h.model.calls == []
    (sent,) = h.inbox.sent
    assert sent.event_id == inbox_event_id(event.event_key, PROJECT)
    assert (sent.project_id, sent.kind, sent.source, sent.urgency) == (
        PROJECT,
        "source",
        "triage",
        "high",
    )
    assert sent.event_key == event.event_key
    assert "type: com.github.workflow_run.completed" in sent.text


def test_record_goes_to_pending_and_ignore_goes_nowhere():
    h = make_harness()
    triage_one(github_event("pr-opened", delivery_id="a"), 1, h.deps)
    (ignored,) = triage_one(github_event("push", delivery_id="b"), 2, h.deps)

    assert len(h.pending.items) == 1 and h.inbox.sent == []
    assert ignored.decision == "ignore" and ignored.status == "delivered"
    assert len(h.decisions.docs) == 2  # 捨てたものも判断ログに残る


def test_event_without_an_assignment_is_logged_as_ignored():
    h = make_harness()
    (decision,) = triage_one(github_event("other-repo"), 1, h.deps)
    assert (decision.project_id, decision.decision, decision.rule_id) == (
        "(none)",
        "ignore",
        "routing:no-assignment",
    )
    assert h.decisions.docs  # 判断ログには残る
    assert h.inbox.sent == [] and h.model.calls == []


def test_rule_that_routes_to_the_model_records_the_models_probabilities():
    h = make_harness()
    event = github_event("untriaged-bug")
    (decision,) = triage_one(event, 1, h.deps)

    assert (decision.decided_by, decision.decision, decision.rule_id) == (
        "model",
        "wake",
        "model-issues",
    )
    assert decision.probabilities == {"wake": 0.83, "record": 0.16, "ignore": 0.01}
    assert decision.confidence == 0.74
    ((summary, charter),) = h.model.calls
    assert "title: クーポンが空だと" in summary
    assert charter == "charter of contoso/checkout-demo"
    assert len(h.inbox.sent) == 1


def test_event_no_rule_matches_also_goes_to_the_model():
    h = make_harness()
    event = github_event("pr-opened").model_copy(update={"type": "com.github.pull_request.edited"})
    (decision,) = triage_one(event, 1, h.deps)
    assert (decision.decided_by, decision.rule_id) == ("model", None)


@pytest.mark.parametrize(
    "answer, expected",
    [
        (verdict("wake", 0.59, 0.4, 0.01), "record"),  # しきい値の直下
        (verdict("wake", 0.6, 0.39, 0.01), "wake"),
        (verdict("ignore", 0.05, 0.1, 0.85), "ignore"),
        (verdict(None, 0, 0, 0), "record"),  # 拒否
    ],
)
def test_model_answer_below_the_threshold_or_refused_falls_back_to_record(answer, expected):
    h = make_harness(FakeModel(answer))
    (decision,) = triage_one(github_event("untriaged-bug"), 1, h.deps)
    assert decision.decision == expected
    assert decision.decided_by == "model"
    assert (len(h.inbox.sent), len(h.pending.items)) == {
        "wake": (1, 0),
        "record": (0, 1),
        "ignore": (0, 0),
    }[expected]


def test_redelivery_of_the_same_message_adds_nothing():
    h = make_harness()
    event = github_event("untriaged-bug")
    triage_one(event, 7, h.deps)
    again = triage_one(event, 7, h.deps)

    assert [d.decided_by for d in again] == ["model"]
    assert len(h.decisions.docs) == 1  # dedupe の判断を足さない
    assert len(h.model.calls) == 1 and len(h.inbox.sent) == 1


def test_same_event_arriving_as_a_new_message_is_logged_as_a_duplicate_and_not_delivered():
    h = make_harness()
    event = github_event("ci-failed")
    (first,) = triage_one(event, 7, h.deps)
    (dup,) = triage_one(event, 12, h.deps)

    assert dup.decided_by == "dedupe" and dup.decision == "ignore"
    assert dup.id == f"{first.id}:dup:12"
    assert dup.event_key == first.event_key  # 同じパーティションに残る
    assert first.id in dup.reason
    assert len(h.inbox.sent) == 1  # 配信は1回
    assert len(h.decisions.docs) == 2
    # 重複のメッセージが再配信されても、判断はこれ以上増えない
    triage_one(event, 12, h.deps)
    assert len(h.decisions.docs) == 2


def test_duplicate_of_a_model_decision_does_not_call_the_model_again():
    h = make_harness()
    event = github_event("untriaged-bug")
    triage_one(event, 1, h.deps)
    triage_one(event, 2, h.deps)
    assert len(h.model.calls) == 1


def test_crash_between_deciding_and_delivering_resumes_without_recalling_the_model():
    h = make_harness()
    event = github_event("untriaged-bug")
    h.inbox.fail_next = True
    with pytest.raises(RuntimeError):
        triage_one(event, 5, h.deps)
    (saved,) = h.decisions.docs.values()
    assert saved.status == "decided" and h.inbox.sent == []

    # モデルの答えが変わっていても、保存した判断で配信する
    h.model.verdict = verdict("ignore", 0.0, 0.0, 1.0)
    (resumed,) = triage_one(event, 5, h.deps)

    assert resumed.status == "delivered" and resumed.decision == "wake"
    assert len(h.model.calls) == 1
    assert len(h.inbox.sent) == 1 and len(h.decisions.docs) == 1


def test_crash_after_delivering_before_marking_delivered_does_not_send_twice():
    h = make_harness()
    event = github_event("ci-failed")
    h.decisions.fail_replace_once = True
    with pytest.raises(RuntimeError):
        triage_one(event, 5, h.deps)
    assert len(h.inbox.sent) == 1

    triage_one(event, 5, h.deps)  # 再配信
    # 再送は同じ MessageId で、Service Bus の重複検出が弾く（偽物も同じ振る舞い）
    assert len(h.inbox.sent) == 1 and len(h.inbox.dropped_as_duplicate) == 1
    (doc,) = h.decisions.docs.values()
    assert doc.status == "delivered"


def test_a_duplicate_that_arrives_before_the_redelivery_finishes_the_delivery_and_is_logged():
    h = make_harness()
    event = github_event("ci-failed")
    h.inbox.fail_next = True
    with pytest.raises(RuntimeError):
        triage_one(event, 5, h.deps)

    (dup,) = triage_one(event, 9, h.deps)
    assert dup.decided_by == "dedupe"
    assert len(h.inbox.sent) == 1
    original = h.decisions.docs[f"{event.event_key}:{PROJECT}"]
    assert original.status == "delivered" and original.sequence_number == 5
    # 本来のメッセージが再配信されても、判断は増えない
    triage_one(event, 5, h.deps)
    assert len(h.decisions.docs) == 2


def test_decisions_for_the_same_event_share_a_partition_key_and_distinct_ids():
    h = make_harness()
    event = github_event("ci-failed")
    triage_one(event, 1, h.deps)
    triage_one(event, 2, h.deps)
    assert {d.event_key for d in h.decisions.docs.values()} == {event.event_key}
    assert len(set(h.decisions.docs)) == 2


def test_redelivery_after_a_brief_read_the_pending_event_does_not_unread_it():
    """record の配信のあとで落ちて再配信されても、brief が付けた既読の印は消えない。"""
    h = make_harness()
    event = github_event("pr-opened", delivery_id="a")
    h.decisions.fail_replace_once = True  # pending に書いたあと、delivered にする前に落ちる
    with pytest.raises(RuntimeError):
        triage_one(event, 1, h.deps)
    (item,) = h.pending.items.values()
    h.pending.mark_read([item], "sched-morning-brief:t1", h.deps.clock())

    triage_one(event, 1, h.deps)  # 再配信

    (after,) = h.pending.items.values()
    assert after.read_by == "sched-morning-brief:t1"


# ---- M6: 控え、版の記録、学習したルール ----


def test_an_event_with_an_assignment_is_archived_before_it_is_decided():
    h = make_harness()
    event = github_event("pr-opened")
    triage_one(event, 1, h.deps)
    assert h.archive.events == {event.event_key: event}


def test_an_event_nobody_is_assigned_to_is_not_archived():
    h = make_harness()
    triage_one(github_event("other-repo"), 1, h.deps)
    assert h.archive.events == {}


def test_a_failure_to_archive_leaves_no_decision_without_a_body():
    h = make_harness()

    def broken(event, at):
        raise RuntimeError("Cosmos DB に書けない")

    h.deps.archive.add = broken
    with pytest.raises(RuntimeError):
        triage_one(github_event("pr-opened"), 1, h.deps)
    assert h.decisions.docs == {}


def test_every_decision_records_the_org_version_and_the_project_version_it_used():
    h = make_harness()
    org_version = h.deps.config.ruleset.version
    project_version = h.rules.by_project[PROJECT].version
    (ruled,) = triage_one(github_event("ci-failed", delivery_id="a"), 1, h.deps)
    (modeled,) = triage_one(github_event("untriaged-bug", delivery_id="b"), 2, h.deps)
    (dup,) = triage_one(github_event("ci-failed", delivery_id="a"), 9, h.deps)
    (unassigned,) = triage_one(github_event("other-repo"), 3, h.deps)

    for d in (ruled, modeled, dup):
        assert (d.org_version, d.project_version) == (org_version, project_version)
    assert (unassigned.org_version, unassigned.project_version) == (org_version, None)
    assert unassigned.ruleset_version == f"{org_version}+-"


def test_a_project_without_a_version_still_gets_the_org_rules_and_the_model():
    h = make_harness()
    h.rules.by_project.clear()
    (org_hit,) = triage_one(github_event("dependabot-critical"), 1, h.deps)
    (modeled,) = triage_one(github_event("pr-opened", delivery_id="x"), 2, h.deps)
    assert (org_hit.decision, org_hit.decided_by, org_hit.project_version) == ("wake", "rule", None)
    assert (modeled.decided_by, modeled.rule_id) == ("model", None)


def test_the_decision_follows_the_active_version_and_goes_back_when_it_does():
    h = make_harness()
    v1 = h.rules.by_project[PROJECT]
    v2 = project_rules(
        rule("ignore-pr", "ignore", "com.github.pull_request.opened"), project_id=PROJECT
    )

    (before,) = triage_one(github_event("pr-opened", delivery_id="1"), 1, h.deps)
    h.rules.by_project[PROJECT] = v2
    (during,) = triage_one(github_event("pr-opened", delivery_id="2"), 2, h.deps)
    h.rules.by_project[PROJECT] = v1
    (after,) = triage_one(github_event("pr-opened", delivery_id="3"), 3, h.deps)

    assert [(d.decision, d.project_version) for d in (before, during, after)] == [
        ("record", v1.version),
        ("ignore", v2.version),
        ("record", v1.version),
    ]


def test_a_learned_rule_decides_what_the_project_routed_to_the_model():
    h = make_harness()
    comment = github_event("issue-comment")
    learned = rule(
        "learned-comment",
        "ignore",
        comment.type,
        layer="learned",
        expires_at=NOW + timedelta(days=30),
    )
    base = h.rules.by_project[PROJECT]
    h.rules.by_project[PROJECT] = project_rules(*base.rules, learned, project_id=PROJECT)

    (decision,) = triage_one(comment, 1, h.deps)

    assert (decision.decided_by, decision.rule_id, decision.decision) == (
        "rule",
        "learned-comment",
        "ignore",
    )
    assert h.model.calls == []


def test_the_models_own_choice_is_recorded_even_when_the_threshold_turns_it_into_record():
    h = make_harness(FakeModel(verdict("wake", 0.55, 0.4, 0.05)))
    (fallback,) = triage_one(github_event("untriaged-bug", delivery_id="a"), 1, h.deps)
    assert (fallback.decision, fallback.model_choice) == ("record", "wake")

    h.model.verdict = verdict("ignore", 0.05, 0.05, 0.9)
    (chosen,) = triage_one(github_event("untriaged-bug", delivery_id="b"), 2, h.deps)
    assert (chosen.decision, chosen.model_choice) == ("ignore", "ignore")

    h.model.verdict = verdict(None, 0, 0, 0)
    (refused,) = triage_one(github_event("untriaged-bug", delivery_id="c"), 3, h.deps)
    assert (refused.decision, refused.model_choice) == ("record", None)
