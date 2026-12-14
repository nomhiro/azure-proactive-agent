"""影の評価（設計書 4.2、19章）。判断ログを、候補のルールで再生して、判断が変わるイベントを出す。

純粋関数だけを置く。同じ判断、イベント、ルール、時刻からは、同じ結果（並び順を含む）になる。

比べるのは、いまの有効な版（base）の再生と、候補の再生である。記録された判断は参考の列にして、
過去に版が切り替わったことによる差を、候補の変更による差と混ぜない。モデルは呼び直さない
（確率が揺れるので、ルールの変化だけを見る）。ルールが決めないイベントは、記録がモデルの判断なら
その判断を base と候補の両方で使い、記録がルールの判断なら「未定」（モデルに回って決まる）にする。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Literal

from pydantic import BaseModel, ConfigDict

from proactive_agent.events import Urgency
from proactive_agent.gateway import GatewayEvent
from proactive_agent.rules import (
    LastWake,
    ProjectRules,
    TriageRule,
    apply_rules,
    collapse_key,
    collapse_step,
    collapsed_rule_id,
)
from proactive_agent.triage import TriageDecision

Outcome = Literal["wake", "record", "ignore", "undetermined"]
QUIET_OUTCOMES: frozenset[Outcome] = frozenset({"record", "ignore", "undetermined"})


class Verdict(BaseModel):
    """ある条件での、1件の判断。by は決めたもの（ルール、モデルの記録、決まらない）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    decision: Outcome
    by: Literal["rule", "model", "undetermined"]
    rule_id: str | None = None
    urgency: Urgency = "normal"


class ShadowRow(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    event_key: str
    event_type: str
    subject: str | None
    received_at: datetime
    recorded: Verdict  # 判断ログに残っていた判断（参考）
    base: Verdict
    candidate: Verdict
    # 元が wake で、新しい判断が静か（record、ignore、未定）。元の緊急度が high なら要注意
    quieting: bool
    caution: bool


class ShadowReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    project_id: str
    base_version: str | None  # 有効な版がなければ None
    candidate_version: str
    since: datetime
    computed_at: datetime
    replayed: int
    unreplayable: int  # 本文が event_archive にない（M6 より前、TTL で消えた）
    changed: list[ShadowRow]
    model_to_rule: int  # モデルの判断だったものが、ルールで決まるようになる件数
    rule_to_model: int  # ルールが決めていたものが、決まらなくなる（未定）件数

    @property
    def quieting(self) -> int:
        return sum(r.quieting for r in self.changed)

    @property
    def caution(self) -> int:
        return sum(r.caution for r in self.changed)


def recorded_verdict(d: TriageDecision) -> Verdict:
    return Verdict(
        decision=d.decision,
        by="rule" if d.decided_by == "rule" else "model",
        rule_id=d.rule_id,
        urgency=d.urgency,
    )


# 再生の中だけで持つ「ルールと key ごとの、最後の wake」。Triage の collapse の状態（Cosmos DB）は
# 読まない。再生する側（base と候補）ごとに空から始め、時刻の順に進める
WakeLog = dict[tuple[str, str], LastWake]


def _rule_verdict(rule: TriageRule, event: GatewayEvent, wakes: WakeLog) -> Verdict:
    """ルールが決める判断。collapse のあるルールは、wakes の中の直前の wake と比べてまとめる。"""
    if rule.collapse is not None:
        key = collapse_key(rule.collapse, event)
        if key is not None:
            slot = (rule.rule_id, key)
            window = timedelta(minutes=rule.collapse.window_minutes)
            step = collapse_step(wakes.get(slot), event.event_key, event.time, window)
            if step == "collapse":
                return Verdict(
                    decision="record",
                    by="rule",
                    rule_id=collapsed_rule_id(rule.rule_id),
                    urgency=rule.urgency,
                )
            if step == "claim":
                wakes[slot] = LastWake(event.event_key, event.time)
    return Verdict(decision=rule.action, by="rule", rule_id=rule.rule_id, urgency=rule.urgency)


def verdict_under(
    event: GatewayEvent,
    recorded: TriageDecision,
    org: Sequence[TriageRule],
    rules: ProjectRules,
    now: datetime,
    wakes: WakeLog,
) -> Verdict:
    """wakes は、この再生の中で collapse が見る、最後の wake。決めたルールが wake なら更新する。"""
    hit = apply_rules(event, org, rules.rules, now)
    if hit is not None and hit.rule.action != "triage":
        return _rule_verdict(hit.rule, event, wakes)
    if recorded.decided_by == "model":
        return Verdict(
            decision=recorded.decision,
            by="model",
            rule_id=hit.rule.rule_id if hit else None,
            urgency=recorded.urgency,
        )
    return Verdict(decision="undetermined", by="undetermined", urgency=recorded.urgency)


def replay(
    project_id: str,
    decisions: Sequence[TriageDecision],
    archive: Mapping[str, GatewayEvent],
    org: Sequence[TriageRule],
    base: ProjectRules,
    candidate: ProjectRules,
    since: datetime,
    now: datetime,
) -> ShadowReport:
    """project_id の判断ログのうち、since 以降のものを、base と候補で再生する。

    重複（decided_by が dedupe）は数えない。ほかのプロジェクトの判断が混ざっていても除く。
    collapse のあるルールは、再生の中だけで、received_at の順に「最後の wake」を持って、本番の
    Triage と同じ式でまとめる（候補に collapse を足すと、wake が record になる行として出る）。
    since より前のイベントと、本文がなく再生できないイベントは、その状態に入らない。なので、
    期間の最初の wake と、再生できないイベントの直後は、本番よりまとめが少なく見える。
    candidate.version は、候補のルールから決めた版でなければならない。
    """
    if candidate.version is None:
        raise ValueError("候補には版が要る")
    mine = sorted(
        (
            d
            for d in decisions
            if d.project_id == project_id
            and d.decided_by != "dedupe"
            and since <= d.decided_at <= now
        ),
        key=lambda d: (d.received_at, d.event_key),
    )
    base_wakes: WakeLog = {}
    candidate_wakes: WakeLog = {}
    changed: list[ShadowRow] = []
    replayed = unreplayable = model_to_rule = rule_to_model = 0
    for d in mine:
        event = archive.get(d.event_key)
        if event is None:
            unreplayable += 1
            continue
        replayed += 1
        before = verdict_under(event, d, org, base, now, base_wakes)
        after = verdict_under(event, d, org, candidate, now, candidate_wakes)
        model_to_rule += before.by == "model" and after.by == "rule"
        rule_to_model += before.by == "rule" and after.by == "undetermined"
        if before.decision == after.decision:
            continue
        quieting = before.decision == "wake" and after.decision in QUIET_OUTCOMES
        changed.append(
            ShadowRow(
                event_key=d.event_key,
                event_type=d.event_type,
                subject=d.subject,
                received_at=d.received_at,
                recorded=recorded_verdict(d),
                base=before,
                candidate=after,
                quieting=quieting,
                caution=quieting and before.urgency == "high",
            )
        )
    return ShadowReport(
        project_id=project_id,
        base_version=base.version,
        candidate_version=candidate.version,
        since=since,
        computed_at=now,
        replayed=replayed,
        unreplayable=unreplayable,
        changed=changed,
        model_to_rule=model_to_rule,
        rule_to_model=rule_to_model,
    )
