"""ルールの変更案を作る（設計書 4.2、19章）。人が書いた案と、判断ログの集計から出す案。

集計は決まった計算だけで、案の文章をモデルに書かせない。同じ判断ログと設定からは同じ案になる。
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import get_args

from proactive_agent.events import Urgency
from proactive_agent.rules import ProjectRules, TriageRule, rules_version, validate_project_rules
from proactive_agent.rulestore import Evidence, Proposal, ProposalOrigin
from proactive_agent.triage import Decision, TriageDecision

DEFAULT_WINDOW_DAYS = 14
DEFAULT_MIN_COUNT = 5
DEFAULT_MIN_CONFIDENCE = 0.8
DEFAULT_EXPIRY_DAYS = 30
_URGENCY_ORDER: tuple[Urgency, ...] = get_args(Urgency)  # low、normal、high


class NoChange(ValueError):
    """候補が、いまの有効な版と同じ。"""


@dataclass(frozen=True)
class AggregationParams:
    window_days: int = DEFAULT_WINDOW_DAYS
    min_count: int = DEFAULT_MIN_COUNT
    min_confidence: float = DEFAULT_MIN_CONFIDENCE
    expiry_days: int = DEFAULT_EXPIRY_DAYS


@dataclass(frozen=True)
class Candidate:
    rules: list[TriageRule]
    evidence: Evidence


def proposal_id_for(project_id: str, base_version: str | None, candidate_version: str) -> str:
    digest = sha256(f"{project_id}|{base_version}|{candidate_version}".encode()).hexdigest()
    return f"prop-{digest[:12]}"


def make_proposal(
    project_id: str,
    base: ProjectRules,
    rules: Sequence[TriageRule],
    org: Sequence[TriageRule],
    *,
    origin: ProposalOrigin,
    created_by: str,
    now: datetime,
    evidence: Sequence[Evidence] = (),
) -> Proposal:
    """候補のルールの全体から、案を作る。同じ案（base と候補が同じ）は同じ id になる。"""
    validate_project_rules(rules, org)
    candidate_version = rules_version(rules)
    if candidate_version == base.version:
        raise NoChange("候補が、いまの有効な版と同じ内容")
    return Proposal(
        id=proposal_id_for(project_id, base.version, candidate_version),
        project_id=project_id,
        base_version=base.version,
        candidate_version=candidate_version,
        rules=list(rules),
        origin=origin,
        evidence=list(evidence),
        created_by=created_by,
        created_at=now,
    )


def slug(event_type: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", event_type.lower()).strip("-")


def aggregate(
    project_id: str,
    decisions: Sequence[TriageDecision],
    base: ProjectRules,
    params: AggregationParams,
    now: datetime,
) -> list[Candidate]:
    """モデルがいつも同じ判断をしている種類のイベントを、learned のルールの候補にする。

    数えるのは、モデルが本当にその判断を選んだもの（`model_choice` が `decision` と同じ）だけ。
    しきい値に届かず record に倒した判断、モデルが拒否した判断、M6 より前の判断（`model_choice`
    がない）は数えない。件数が min_count 以上で、数えた判断がすべて同じで、選んだ判断の確率の
    平均が min_confidence 以上の種類について、候補を1つずつ作る。
    """
    since = now - timedelta(days=params.window_days)
    usable: dict[str, list[TriageDecision]] = defaultdict(list)
    excluded: Counter[str] = Counter()
    for d in decisions:
        if (
            d.project_id != project_id
            or d.decided_by != "model"
            or not since <= d.decided_at <= now
        ):
            continue
        if d.model_choice is not None and d.model_choice == d.decision and d.probabilities:
            usable[d.event_type].append(d)
        else:
            excluded[d.event_type] += 1

    existing = {r.rule_id for r in base.rules}
    found: list[Candidate] = []
    for event_type in sorted(usable):
        group = usable[event_type]
        choices = {d.decision for d in group}
        if len(group) < params.min_count or len(choices) != 1:
            continue
        decision: Decision = group[0].decision
        mean = sum((d.probabilities or {}).get(decision, 0.0) for d in group) / len(group)
        rule_id = f"learned-{slug(event_type)}"
        if mean < params.min_confidence or rule_id in existing:
            continue
        rule = TriageRule(
            rule_id=rule_id,
            layer="learned",
            match={"type": event_type},
            action=decision,
            urgency=_common_urgency(group),
            expires_at=now + timedelta(days=params.expiry_days),
        )
        evidence = Evidence(
            event_type=event_type,
            decision=decision,
            count=len(group),
            mean_probability=round(mean, 4),
            excluded=excluded[event_type],
            since=since,
            until=now,
        )
        found.append(Candidate([*base.rules, rule], evidence))
    return found


def _common_urgency(group: Sequence[TriageDecision]) -> Urgency:
    """いちばん多い緊急度。同数なら高いほう（見逃しより、うるさいほうに倒す）。"""
    counts = Counter(d.urgency for d in group)
    return max(counts, key=lambda u: (counts[u], _URGENCY_ORDER.index(u)))
