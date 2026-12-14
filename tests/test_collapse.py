"""同じワークフローの失敗をまとめる（設計書 12.3、20章 B2）。

Triage の振る舞い（最初、窓の中、窓の外、別のワークフロー、再配信、他の Triage との競合）と、
影の評価の再生、ルールの形（版のハッシュが変わらないこと）を見る。
"""

import random
from dataclasses import replace
from datetime import timedelta

import pytest
from azure.cosmos.exceptions import (
    CosmosAccessConditionFailedError,
    CosmosResourceExistsError,
    CosmosResourceNotFoundError,
)
from pydantic import ValidationError

from fakes import NOW, REPO_ROOT, github_event, make_harness, real_config
from fakes_rules import PROJECT, project_rules, recorded
from proactive_agent.collapse import CosmosCollapseStore, collapse_state_id
from proactive_agent.console.rules import describe_match
from proactive_agent.gateway import GatewayEvent
from proactive_agent.registry import load_project_rules_file
from proactive_agent.rules import (
    Collapse,
    LastWake,
    TriageRule,
    collapse_key,
    collapse_step,
    rules_version,
)
from proactive_agent.shadow import replay
from proactive_agent.triage import triage_one

RULE_ID = "ci-default-branch-failed"
CHECKOUT = "checkout-demo"
WINDOW = timedelta(minutes=10)
KEY = ["repository.full_name", "workflow_run.workflow_id", "workflow_run.head_branch"]


def ci_failure(
    delivery_id: str, *, at=NOW, workflow_id: int | None = 4242, repo: str | None = None
) -> GatewayEvent:
    """main の CI の失敗。再実行は、同じ workflow_id で、別の配信（delivery_id）として届く。"""
    base = github_event("ci-failed", delivery_id=delivery_id, repo=repo)
    run = {**base.data["workflow_run"], "id": 49183764437}
    if workflow_id is not None:
        run["workflow_id"] = workflow_id
    return base.model_copy(update={"data": {**base.data, "workflow_run": run}, "time": at})


def state_of(h, event: GatewayEvent, project: str = CHECKOUT) -> LastWake | None:
    key = collapse_key(Collapse(key=KEY, window_minutes=10), event)
    return h.collapse.get(project, RULE_ID, key)


# ---- Triage ----


def test_the_first_failure_wakes_and_becomes_the_last_wake():
    h = make_harness()
    first = ci_failure("d-1")

    (decision,) = triage_one(first, 1, h.deps)

    assert (decision.decision, decision.rule_id, decision.collapsed_into) == (
        "wake",
        RULE_ID,
        None,
    )
    assert [e.event_key for e in h.inbox.sent] == [first.event_key]
    assert state_of(h, first).event_key == first.event_key


def test_a_second_failure_inside_the_window_is_recorded_as_collapsed_and_still_reaches_the_brief():
    h = make_harness()
    first = ci_failure("d-1")
    rerun = ci_failure("d-2", at=NOW + timedelta(seconds=46))
    triage_one(first, 1, h.deps)

    (decision,) = triage_one(rerun, 2, h.deps)

    assert (decision.decision, decision.decided_by) == ("record", "rule")
    assert decision.rule_id == f"{RULE_ID}:collapsed"
    assert decision.collapsed_into == first.event_key
    assert "1件にまとめて" in decision.reason and "46 秒" in decision.reason
    assert len(h.inbox.sent) == 1  # 2件目は起こさない
    (pending,) = h.pending.items.values()  # brief には見える
    assert (pending.event_key, pending.decision_id) == (rerun.event_key, decision.id)
    assert h.model.calls == []
    assert state_of(h, rerun).event_key == first.event_key  # 最後の wake は動かない


def test_a_failure_after_the_window_wakes_again_and_the_window_counts_from_the_last_wake():
    h = make_harness()
    first = ci_failure("d-1")
    later = ci_failure("d-2", at=NOW + WINDOW + timedelta(seconds=1))
    right_after = ci_failure("d-3", at=NOW + WINDOW + timedelta(minutes=2))
    # まとめられたイベントは窓を延ばさない。9 分後のものは、その後の 11 分後を窓の外にする
    collapsed = ci_failure("d-4", at=NOW + timedelta(minutes=9))

    (a,) = triage_one(first, 1, h.deps)
    (b,) = triage_one(collapsed, 2, h.deps)
    (c,) = triage_one(later, 3, h.deps)
    (d,) = triage_one(right_after, 4, h.deps)

    assert [x.decision for x in (a, b, c, d)] == ["wake", "record", "wake", "record"]
    assert d.collapsed_into == later.event_key  # 直近の wake にまとまる
    assert [e.event_key for e in h.inbox.sent] == [first.event_key, later.event_key]


def test_a_failure_exactly_at_the_window_length_is_still_collapsed():
    h = make_harness()
    triage_one(ci_failure("d-1"), 1, h.deps)
    (decision,) = triage_one(ci_failure("d-2", at=NOW + WINDOW), 2, h.deps)
    assert decision.decision == "record"


def test_a_different_workflow_wakes_independently():
    h = make_harness()
    triage_one(ci_failure("d-1", workflow_id=1), 1, h.deps)

    (other,) = triage_one(
        ci_failure("d-2", workflow_id=2, at=NOW + timedelta(seconds=5)), 2, h.deps
    )

    assert other.decision == "wake" and other.collapsed_into is None
    assert len(h.inbox.sent) == 2


def test_a_failure_whose_key_cannot_be_built_still_wakes_every_time():
    h = make_harness()
    triage_one(ci_failure("d-1", workflow_id=None), 1, h.deps)
    (second,) = triage_one(ci_failure("d-2", workflow_id=None), 2, h.deps)

    assert second.decision == "wake"
    assert len(h.inbox.sent) == 2 and h.collapse.docs == {}


def test_a_redelivered_event_gets_the_decision_it_got_the_first_time():
    h = make_harness()
    first, rerun = ci_failure("d-1"), ci_failure("d-2", at=NOW + timedelta(seconds=46))
    (first_decision,) = triage_one(first, 1, h.deps)
    (collapsed,) = triage_one(rerun, 2, h.deps)
    claims = h.collapse.claims

    # 窓が過ぎたあとに、どちらの再配信が来ても、保存した判断のまま
    later = replace(h.deps, clock=lambda: NOW + timedelta(hours=1))
    assert triage_one(first, 1, later) == [first_decision]
    assert triage_one(rerun, 2, later) == [collapsed]

    assert h.collapse.claims == claims
    assert len(h.inbox.sent) == 1 and len(h.pending.items) == 1


def test_the_same_event_arriving_again_as_a_new_message_is_a_duplicate_and_leaves_the_state():
    h = make_harness()
    first = ci_failure("d-1")
    triage_one(first, 1, h.deps)

    (dup,) = triage_one(first, 7, h.deps)

    assert (dup.decided_by, dup.decision) == ("dedupe", "ignore")
    assert state_of(h, first).event_key == first.event_key
    assert len(h.inbox.sent) == 1


def test_a_crash_between_taking_the_slot_and_saving_the_decision_wakes_exactly_once():
    h = make_harness()
    first, rerun = ci_failure("d-1"), ci_failure("d-2", at=NOW + timedelta(seconds=46))
    h.decisions.fail_create_once = True
    with pytest.raises(RuntimeError):
        triage_one(first, 1, h.deps)  # 状態は書いたが、判断を保存する前に落ちた
    assert state_of(h, first).event_key == first.event_key and h.inbox.sent == []

    (collapsed,) = triage_one(rerun, 2, h.deps)  # 再配信の前に、2件目が来る
    (redelivered,) = triage_one(first, 1, h.deps)  # 再配信は、自分の印を見て起こす

    assert collapsed.decision == "record" and redelivered.decision == "wake"
    assert [e.event_key for e in h.inbox.sent] == [first.event_key]


def test_two_triage_replicas_racing_on_an_empty_slot_let_exactly_one_wake_through():
    h = make_harness()
    first, rerun = ci_failure("d-1"), ci_failure("d-2", at=NOW + timedelta(seconds=46))
    key = collapse_key(Collapse(key=KEY, window_minutes=10), first)
    # rerun を処理する Triage が空の状態を読んだあと、別の Triage が first の印を書く
    h.collapse.before_claim = lambda: h.collapse.put(
        CHECKOUT, RULE_ID, key, LastWake(first.event_key, first.time)
    )

    (loser,) = triage_one(rerun, 2, h.deps)
    (winner,) = triage_one(first, 1, h.deps)  # 先に印を書いた側は、自分の印を見て起こす

    assert (loser.decision, loser.collapsed_into) == ("record", first.event_key)
    assert winner.decision == "wake"
    assert [e.event_key for e in h.inbox.sent] == [first.event_key]


def test_two_triage_replicas_racing_on_an_expired_slot_let_exactly_one_wake_through():
    h = make_harness()
    old = ci_failure("d-0", at=NOW - timedelta(hours=1))
    a, b = ci_failure("d-1"), ci_failure("d-2", at=NOW + timedelta(seconds=3))
    triage_one(old, 1, h.deps)
    key = collapse_key(Collapse(key=KEY, window_minutes=10), a)
    h.collapse.before_claim = lambda: h.collapse.put(
        CHECKOUT, RULE_ID, key, LastWake(a.event_key, a.time)
    )  # b が古い印を読んだあと、a が書き換える

    (lost,) = triage_one(b, 2, h.deps)

    assert (lost.decision, lost.collapsed_into) == ("record", a.event_key)


def test_a_late_event_older_than_the_last_wake_does_not_move_the_state_back():
    h = make_harness()
    newest = ci_failure("d-1", at=NOW)
    late = ci_failure("d-2", at=NOW - timedelta(minutes=30))
    triage_one(newest, 1, h.deps)

    (decision,) = triage_one(late, 2, h.deps)

    assert decision.decision == "wake"  # 自分の窓の中に wake がないので、起こす
    assert state_of(h, newest).event_key == newest.event_key


def test_when_the_state_cannot_be_written_the_decision_is_not_saved_so_redelivery_retries():
    h = make_harness()
    h.collapse.claim = lambda *args: False  # 他の Triage と続けてぶつかる
    with pytest.raises(RuntimeError, match="collapse の状態"):
        triage_one(ci_failure("d-1"), 1, h.deps)
    assert h.decisions.docs == {} and h.inbox.sent == []


# ---- 純粋な式 ----


def test_collapse_step_is_a_function_of_the_event_and_the_last_wake_only():
    last = LastWake("e-0", NOW)
    assert collapse_step(None, "e-1", NOW, WINDOW) == "claim"
    assert collapse_step(last, "e-0", NOW + timedelta(hours=3), WINDOW) == "pass"
    assert collapse_step(last, "e-1", NOW + timedelta(minutes=3), WINDOW) == "collapse"
    assert collapse_step(last, "e-1", NOW - timedelta(minutes=3), WINDOW) == "collapse"
    assert collapse_step(last, "e-1", NOW + timedelta(minutes=11), WINDOW) == "claim"
    assert collapse_step(last, "e-1", NOW - timedelta(minutes=11), WINDOW) == "pass"


def test_the_key_ignores_what_changes_on_a_rerun_and_separates_workflows_and_repositories():
    spec = Collapse(key=KEY, window_minutes=10)
    first = ci_failure("d-1")
    assert collapse_key(spec, first) == collapse_key(spec, ci_failure("d-2", at=NOW + WINDOW))
    assert collapse_key(spec, first) != collapse_key(spec, ci_failure("d-3", workflow_id=9))
    assert collapse_key(spec, first) != collapse_key(spec, ci_failure("d-4", repo="contoso/other"))
    assert collapse_key(spec, ci_failure("d-5", workflow_id=None)) is None


# ---- ルールの形 ----


def test_collapse_is_only_for_wake_rules_and_needs_a_key_and_a_positive_window():
    base = {"rule_id": "r", "layer": "project", "match": {"type": "*"}}
    ok = {"key": ["a"], "window_minutes": 10}
    TriageRule.model_validate({**base, "action": "wake", "collapse": ok})
    for action in ("record", "ignore", "triage"):
        with pytest.raises(ValidationError, match="wake"):
            TriageRule.model_validate({**base, "action": action, "collapse": ok})
    for bad in ({"key": [], "window_minutes": 10}, {"key": ["a"], "window_minutes": 0}):
        with pytest.raises(ValidationError):
            TriageRule.model_validate({**base, "action": "wake", "collapse": bad})


def test_rules_without_collapse_keep_their_version_hash_so_stored_versions_still_validate():
    """collapse を足す前に作った版のハッシュ。変わると、有効な版を Triage が読めなくなる。"""
    demo = REPO_ROOT / "demo" / "rules"
    assert rules_version(load_project_rules_file(demo / "verify-m6.yaml")) == "a0c1e79785a4"
    assert rules_version(load_project_rules_file(demo / "verify-m6-v2.yaml")) == "bb90bf14e7b8"
    assert real_config().ruleset.version == "cee0c55ab3fc"
    plain = TriageRule.model_validate(
        {"rule_id": "r", "layer": "project", "match": {"type": "*"}, "action": "wake"}
    )
    assert "collapse" not in plain.model_dump(mode="json")


def test_the_demo_seeds_collapse_only_the_ci_rule_for_ten_minutes():
    for name in ("demo", "checkout-demo"):
        rules = load_project_rules_file(REPO_ROOT / "demo" / "rules" / f"{name}.yaml")
        collapsing = {r.rule_id: r.collapse for r in rules if r.collapse}
        assert collapsing == {RULE_ID: Collapse(key=KEY, window_minutes=10)}, name


def test_the_console_shows_the_collapse_next_to_the_match():
    rule = next(
        r
        for r in load_project_rules_file(REPO_ROOT / "demo" / "rules" / "demo.yaml")
        if r.rule_id == RULE_ID
    )
    assert "10 分に1件" in describe_match(rule) and "workflow_run.workflow_id" in describe_match(
        rule
    )


# ---- 影の評価 ----


def _ci_rule(*, collapse: bool) -> TriageRule:
    return TriageRule.model_validate(
        {
            "rule_id": RULE_ID,
            "layer": "project",
            "match": {"type": "com.github.workflow_run.completed"},
            "action": "wake",
            "urgency": "high",
            **({"collapse": {"key": KEY, "window_minutes": 10}} if collapse else {}),
        }
    )


def _replay(decisions, events, base, candidate):
    ORG = real_config().ruleset.org
    archive = {e.event_key: e for e in events}
    return replay(PROJECT, decisions, archive, ORG, base, candidate, NOW - timedelta(days=14), NOW)


def _failures():
    repo = "contoso/demo-app"
    first = ci_failure("d-1", repo=repo, at=NOW - timedelta(hours=2))
    rerun = ci_failure("d-2", repo=repo, at=NOW - timedelta(hours=2) + timedelta(seconds=46))
    next_day = ci_failure("d-3", repo=repo, at=NOW - timedelta(hours=1))
    return [first, rerun, next_day]


def test_replay_shows_adding_collapse_as_a_quieting_change_for_the_rerun_only():
    events = _failures()
    decisions = [recorded(e, "wake", rule_id=RULE_ID, urgency="high") for e in events]
    plain = project_rules(_ci_rule(collapse=False))
    collapsing = project_rules(_ci_rule(collapse=True))

    report = _replay(decisions, events, plain, collapsing)

    (row,) = report.changed
    assert row.event_key == events[1].event_key
    assert (row.base.decision, row.candidate.decision) == ("wake", "record")
    assert row.candidate.rule_id == f"{RULE_ID}:collapsed"
    assert (row.quieting, row.caution) == (True, True)  # 緊急度 high の wake が静かになる


def test_replay_of_the_same_collapsing_rules_on_both_sides_reports_no_change_in_any_order():
    events = _failures()
    decisions = [recorded(e, "wake", rule_id=RULE_ID, urgency="high") for e in events]
    rules = project_rules(_ci_rule(collapse=True))
    random.Random(3).shuffle(decisions)

    report = _replay(decisions, events, rules, rules)

    assert report.changed == [] and report.replayed == 3


def test_replay_state_only_sees_replayable_events_so_a_missing_body_is_not_counted_as_a_wake():
    first, rerun, _ = _failures()
    decisions = [recorded(e, "wake", rule_id=RULE_ID, urgency="high") for e in (first, rerun)]
    plain = project_rules(_ci_rule(collapse=False))
    collapsing = project_rules(_ci_rule(collapse=True))

    report = _replay(decisions, [rerun], plain, collapsing)  # first の本文がない

    assert report.unreplayable == 1 and report.changed == []  # rerun が最初の wake に見える


# ---- Cosmos DB の store（コンテナーの偽物で、etag の振る舞いだけを見る） ----


class FakeContainer:
    """create は同じ id で 409、replace は etag が合わなければ 412、なければ 404。"""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}
        self.n = 0
        self.replace_calls: list[dict] = []

    def _write(self, body: dict) -> dict:
        self.n += 1
        self.items[body["id"]] = {**body, "_etag": f'"{self.n}"'}
        return self.items[body["id"]]

    def create_item(self, body):
        if body["id"] in self.items:
            raise CosmosResourceExistsError(message="conflict")
        return self._write(body)

    def read_item(self, item, partition_key):
        if item not in self.items:
            raise CosmosResourceNotFoundError(message="not found")
        return self.items[item]

    def replace_item(self, item, body, *, etag, match_condition):
        self.replace_calls.append({"etag": etag, "match_condition": str(match_condition)})
        if item not in self.items:
            raise CosmosResourceNotFoundError(message="not found")
        if self.items[item]["_etag"] != etag:
            raise CosmosAccessConditionFailedError(message="precondition failed")
        return self._write(body)


def test_the_cosmos_store_creates_once_and_replaces_only_with_the_etag_it_read():
    container = FakeContainer()
    store = CosmosCollapseStore(container)
    a, b, c = (LastWake(f"e-{i}", NOW + timedelta(minutes=i)) for i in range(3))

    assert store.get("p", RULE_ID, "k") is None
    assert store.claim("p", RULE_ID, "k", a, None) is True
    assert store.claim("p", RULE_ID, "k", b, None) is False  # 先に作られている
    seen = store.get("p", RULE_ID, "k")
    assert (seen.event_key, seen.at) == ("e-0", a.at) and seen.etag
    assert store.claim("p", RULE_ID, "k", b, seen) is True
    assert store.claim("p", RULE_ID, "k", c, seen) is False  # 古い etag
    assert store.get("p", RULE_ID, "k").event_key == "e-1"
    doc = container.items[collapse_state_id(RULE_ID, "k")]
    assert (doc["type"], doc["project_id"], doc["rule_id"]) == ("collapse", "p", RULE_ID)
    assert "etag" not in doc
    assert all("IfNotModified" in call["match_condition"] for call in container.replace_calls)


def test_the_cosmos_store_treats_a_deleted_state_as_a_lost_race_and_refuses_a_blind_write():
    store = CosmosCollapseStore(FakeContainer())
    seen = LastWake("e-0", NOW, '"9"')
    assert store.claim("p", RULE_ID, "k", LastWake("e-1", NOW), seen) is False  # 読んだ後に消えた
    with pytest.raises(ValueError):
        store.claim("p", RULE_ID, "k", LastWake("e-1", NOW), LastWake("e-0", NOW))
