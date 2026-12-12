"""M6（ルールの更新）のテスト用の偽物と、ルール・判断の作り方。"""

from __future__ import annotations

from datetime import datetime, timedelta

from fakes import NOW, FakeMembers, github_event
from proactive_agent.gateway import GatewayEvent
from proactive_agent.rules import ProjectRules, TriageRule, rules_version
from proactive_agent.rulestore import (
    ActiveRules,
    Proposal,
    RuleConflict,
    RuleVersion,
)
from proactive_agent.triage import Decision, TriageDecision

PROJECT = "demo"
LEADER = "leader-oid"
OTHER = "other-oid"


class FakeRuleStore:
    """Cosmos DB の rulesets と同じく、有効な印は etag が合うときだけ置き換える。"""

    def __init__(self) -> None:
        self.versions: dict[tuple[str, str], RuleVersion] = {}
        self.actives: dict[str, ActiveRules] = {}
        self.proposals: dict[tuple[str, str], Proposal] = {}
        self._etag = 0
        self.inject_conflict = False
        self.fail_reads = False

    def _stamp(self, active: ActiveRules) -> ActiveRules:
        self._etag += 1
        return active.model_copy(update={"etag": f'"{self._etag}"'})

    def get_active(self, project_id: str) -> ActiveRules | None:
        if self.fail_reads:
            raise RuntimeError("Cosmos DB に届かない")
        return self.actives.get(project_id)

    def create_active(self, active: ActiveRules) -> ActiveRules:
        if active.project_id in self.actives:
            raise RuleConflict("すでにある")
        self.actives[active.project_id] = self._stamp(active)
        return self.actives[active.project_id]

    def replace_active(self, active: ActiveRules) -> ActiveRules:
        stored = self.actives[active.project_id]
        if self.inject_conflict:
            self.inject_conflict = False
            self.actives[active.project_id] = self._stamp(stored)  # 別の操作が先に書いた
        stored = self.actives[active.project_id]
        if stored.etag != active.etag:
            raise RuleConflict("etag が合わない")
        self.actives[active.project_id] = self._stamp(active)
        return self.actives[active.project_id]

    def get_version(self, project_id: str, version: str) -> RuleVersion | None:
        if self.fail_reads:
            raise RuntimeError("Cosmos DB に届かない")
        return self.versions.get((project_id, version))

    def put_version(self, version: RuleVersion) -> RuleVersion:
        return self.versions.setdefault((version.project_id, version.version), version)

    def get_proposal(self, project_id: str, proposal_id: str) -> Proposal | None:
        return self.proposals.get((project_id, proposal_id))

    def put_proposal(self, proposal: Proposal) -> None:
        self.proposals[(proposal.project_id, proposal.id)] = proposal

    def list_proposals(self, project_id: str) -> list[Proposal]:
        return [p for (pid, _), p in self.proposals.items() if pid == project_id]


def rule(
    rule_id: str,
    action: str,
    type: str = "*",
    *,
    layer: str = "project",
    urgency: str = "normal",
    expires_at: datetime | None = None,
) -> TriageRule:
    return TriageRule.model_validate(
        {
            "rule_id": rule_id,
            "layer": layer,
            "match": {"type": type},
            "action": action,
            "urgency": urgency,
            **({"expires_at": expires_at} if expires_at else {}),
        }
    )


def project_rules(*rules: TriageRule, project_id: str = PROJECT) -> ProjectRules:
    return ProjectRules(project_id, rules_version(rules), tuple(rules))


def members_with(role: str | None = "leader") -> FakeMembers:
    members = FakeMembers()
    if role:
        members.put(PROJECT, LEADER, role)
    members.put(PROJECT, OTHER)  # ロールのないメンバー
    return members


def event_of(sample: str, delivery_id: str, repo: str = "contoso/demo-app") -> GatewayEvent:
    return github_event(sample, delivery_id=delivery_id, repo=repo)


def recorded(
    event: GatewayEvent,
    decision: Decision,
    *,
    by: str = "rule",
    rule_id: str | None = None,
    urgency: str = "normal",
    project_id: str = PROJECT,
    decided_at: datetime = NOW,
    probabilities: dict[str, float] | None = None,
    model_choice: Decision | None = None,
    sequence_number: int = 1,
) -> TriageDecision:
    """判断ログの1件。別の版のときの判断も、この形で作れる。"""
    return TriageDecision(
        id=f"{event.event_key}:{project_id}",
        event_key=event.event_key,
        project_id=project_id,
        tenant_id="contoso",
        decision=decision,
        decided_by=by,
        rule_id=rule_id,
        ruleset_version="x+y",
        probabilities=probabilities,
        model_choice=model_choice,
        urgency=urgency,
        reason="テスト",
        status="delivered",
        sequence_number=sequence_number,
        event_type=event.type,
        subject=event.subject,
        received_at=event.time,
        decided_at=decided_at,
    )


def model_decision(
    event: GatewayEvent,
    choice: Decision,
    top: float = 0.9,
    *,
    decided_at: datetime = NOW,
    urgency: str = "normal",
) -> TriageDecision:
    """モデルが choice を確率 top で選んだ判断（しきい値以上なら、そのまま decision になる）。"""
    rest = (1 - top) / 2
    probabilities = {k: (top if k == choice else rest) for k in ("wake", "record", "ignore")}
    return recorded(
        event,
        choice,
        by="model",
        urgency=urgency,
        decided_at=decided_at,
        probabilities=probabilities,
        model_choice=choice,
    )


def days_ago(days: float) -> datetime:
    return NOW - timedelta(days=days)
