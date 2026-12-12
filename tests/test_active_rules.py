"""Triage が有効な版を読み直す動き（M6、設計書 19章）。キャッシュ、最後に読めた版、版の検査。"""

import logging

import pytest

from fakes import NOW, real_config
from fakes_rules import PROJECT, FakeRuleStore, members_with, rule
from proactive_agent.active_rules import CachedProjectRules, RulesUnavailable
from proactive_agent.rule_admin import rollback, seed
from proactive_agent.rules import rules_version
from proactive_agent.rulestore import RuleVersion

ORG = real_config().ruleset.org
V1 = [rule("record-pr", "record", "com.github.pull_request.opened")]
V2 = [rule("ignore-pr", "ignore", "com.github.pull_request.opened")]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make(store: FakeRuleStore, clock: Clock) -> CachedProjectRules:
    return CachedProjectRules(store, ORG, ttl_seconds=30, clock=clock)


def switch_to(store: FakeRuleStore, rules) -> str:
    """有効な版を rules に切り替える（rollback と同じ印の切り替え）。"""
    version = RuleVersion(
        id=f"v-{rules_version(rules)}",
        project_id=PROJECT,
        version=rules_version(rules),
        rules=rules,
        origin="human",
        created_by="t",
        created_at=NOW,
    )
    store.put_version(version)
    active = store.actives[PROJECT]
    store.replace_active(active.model_copy(update={"version": version.version}))
    return version.version


def test_a_project_without_a_pointer_has_no_project_rules():
    cache = make(FakeRuleStore(), Clock())
    got = cache.get(PROJECT)
    assert (got.version, got.rules) == (None, ())


def test_the_active_version_is_cached_for_the_ttl_then_read_again():
    store, clock = FakeRuleStore(), Clock()
    seed(store, PROJECT, V1, ORG, NOW)
    cache = make(store, clock)
    first = cache.get(PROJECT)
    v2 = switch_to(store, V2)

    clock.now += 29
    assert cache.get(PROJECT).version == first.version  # まだ古い版（キャッシュの間）
    clock.now += 2
    assert cache.get(PROJECT).version == v2  # ttl を過ぎたので新しい版


def test_rollback_takes_effect_without_a_message_when_refresh_runs_in_the_idle_loop(caplog):
    store, clock = FakeRuleStore(), Clock()
    v1, _ = seed(store, PROJECT, V1, ORG, NOW)
    cache = make(store, clock)
    cache.get(PROJECT)
    switch_to(store, V2)
    clock.now += 31
    cache.refresh_due()
    v2 = cache.get(PROJECT).version

    members = members_with("leader")
    rollback(store, members, "leader", PROJECT, v1.version, "leader-oid", "戻す", NOW)
    clock.now += 31
    with caplog.at_level(logging.INFO):
        cache.refresh_due()  # メッセージを受けずに、待ちが明けたとき
    assert cache.get(PROJECT).version == v1.version != v2
    assert any(f"version={v1.version}" in m and f"前={v2}" in m for m in caplog.messages)


def test_an_unchanged_pointer_does_not_log_or_read_the_version_again(caplog):
    store, clock = FakeRuleStore(), Clock()
    seed(store, PROJECT, V1, ORG, NOW)
    cache = make(store, clock)
    cache.get(PROJECT)
    reads = []
    original = store.get_version
    store.get_version = lambda *a: reads.append(a) or original(*a)

    clock.now += 31
    with caplog.at_level(logging.INFO):
        cache.get(PROJECT)
    assert reads == [] and caplog.messages == []


def test_failure_to_read_keeps_the_last_good_version_and_warns(caplog):
    store, clock = FakeRuleStore(), Clock()
    v1, _ = seed(store, PROJECT, V1, ORG, NOW)
    cache = make(store, clock)
    cache.get(PROJECT)
    store.fail_reads = True
    clock.now += 31
    with caplog.at_level(logging.WARNING):
        assert cache.get(PROJECT).version == v1.version
    assert any("使い続ける" in m for m in caplog.messages)

    store.fail_reads = False
    v2 = switch_to(store, V2)
    clock.now += 31
    assert cache.get(PROJECT).version == v2  # 読めるようになれば追いつく


def test_an_active_version_that_fails_validation_is_not_used_and_the_last_good_one_stays(caplog):
    store, clock = FakeRuleStore(), Clock()
    v1, _ = seed(store, PROJECT, V1, ORG, NOW)
    cache = make(store, clock)
    cache.get(PROJECT)
    clash = [rule("org-dependabot-critical", "ignore", "x")]  # org と rule_id が重複
    switch_to(store, clash)
    clock.now += 31
    with caplog.at_level(logging.WARNING):
        assert cache.get(PROJECT).version == v1.version
    assert caplog.messages


def test_without_a_last_good_version_the_failure_surfaces_so_the_message_is_retried():
    store = FakeRuleStore()
    seed(store, PROJECT, V1, ORG, NOW)
    store.fail_reads = True
    cache = make(store, Clock())
    with pytest.raises(RulesUnavailable):
        cache.get(PROJECT)
    store.fail_reads = False
    assert cache.get(PROJECT).version  # 次の試みで読める
