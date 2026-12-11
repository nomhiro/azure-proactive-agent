"""Triage（設計書 4.2）。判断の型と、events の1件を処理する状態の移り変わり。

1つの判断は2つの状態を通る。

  decided    判断を判断ログ（Cosmos DB）に書いた。まだ inbox や保留に届けていない
  delivered  wake は inbox に送った、record は保留に書いた（ignore は届けるものがない）

判断を先に保存するので、判断と配信のあいだで落ちても、再配信されたメッセージは保存した判断を使って
配信からやり直す。モデルは呼び直さない（呼び直すと確率が揺れ、同じイベントが別の判断になりうる）。
inbox への送信は、MessageId が同じなので、Service Bus の重複検出が二重送信を弾く。
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict

from proactive_agent.events import InboxEvent, Urgency
from proactive_agent.gateway import GatewayEvent, summarize
from proactive_agent.registry import Config
from proactive_agent.rules import Assignment, RuleHit, apply_rules, route

log = logging.getLogger(__name__)

Decision = Literal["wake", "record", "ignore"]
NO_PROJECT = "(none)"
# 最大の確率がこれに届かないモデルの判断は record にする（設計書 4.2）。調整は M6 の評価で行う。
CONFIDENCE_THRESHOLD = 0.6
CHARTER_EXCERPT_CHARS = 2000


class TriageDecision(BaseModel):
    """判断ログの1件。Cosmos DB のコンテナー decisions に入る（パーティションキーは event_key）。"""

    model_config = ConfigDict(extra="ignore")  # Cosmos DB が足す _etag などは読み捨てる

    id: str  # f"{event_key}:{project_id}"。重複扱いは末尾に :dup:<sequence_number>
    event_key: str
    project_id: str
    tenant_id: str
    decision: Decision
    decided_by: Literal["dedupe", "rule", "model"]
    rule_id: str | None = None
    ruleset_version: str
    probabilities: dict[str, float] | None = None  # モデルが返した値そのまま
    confidence: float | None = None
    urgency: Urgency = "normal"
    reason: str
    status: Literal["decided", "delivered"]
    # events のメッセージの sequence number。同じメッセージの再配信と、窓の外で再び届いた
    # 同じイベントを見分けるのに使う（再配信は同じ番号、届き直したものは新しい番号）。
    sequence_number: int
    event_type: str
    subject: str | None = None
    received_at: datetime
    decided_at: datetime


class PendingEvent(BaseModel):
    """record の保留イベント。brief が読んで既読にする。コンテナー pending（/project_id）。"""

    model_config = ConfigDict(extra="ignore")

    id: str  # inbox の event_id と同じ決め方
    project_id: str
    tenant_id: str
    event_key: str
    event_type: str
    subject: str | None
    summary: str
    urgency: Urgency
    received_at: datetime
    decision_id: str
    reason: str
    # brief が既読にした印（M3）。read_by は、既読にした timer イベントの event_id。
    read_by: str | None = None
    read_at: datetime | None = None


@dataclass(frozen=True)
class ModelVerdict:
    """Decisions API の答え。choice が None なら、モデルが回答を拒否した。"""

    choice: Decision | None
    probabilities: dict[str, float]
    confidence: float | None
    urgency: Urgency


class DecisionPort(Protocol):
    def decide(self, summary: str, charter_excerpt: str) -> ModelVerdict: ...


class DecisionStore(Protocol):
    def get(self, event_key: str, decision_id: str) -> TriageDecision | None: ...

    def create(self, decision: TriageDecision) -> bool:
        """なければ書いて True。同じ id がすでにあれば何もせず False。"""
        ...

    def replace(self, decision: TriageDecision) -> None: ...


class PendingStore(Protocol):
    def add(self, item: PendingEvent) -> None:
        """なければ書く。すでにあれば何もしない（再配信で、既読の印を消さない）。"""
        ...


class InboxSender(Protocol):
    def send(self, event: InboxEvent) -> None: ...


class CharterReader(Protocol):
    def __call__(self, tenant_id: str, project_id: str) -> str: ...


@dataclass(frozen=True)
class TriageDeps:
    config: Config
    decisions: DecisionStore
    pending: PendingStore
    inbox: InboxSender
    model: DecisionPort
    charter: CharterReader
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)


def inbox_event_id(event_key: str, project_id: str) -> str:
    """inbox の event_id と MessageId、pending の id。同じ入力からは必ず同じ値になる。"""
    return hashlib.sha256((event_key + project_id).encode()).hexdigest()[:32]


def triage_one(event: GatewayEvent, sequence_number: int, deps: TriageDeps) -> list[TriageDecision]:
    """events の1件を処理する。担当するプロジェクトごとに判断を1件ずつ返す。

    同じメッセージの再配信は、保存した判断をそのまま使い、何も足さない。別のメッセージとして
    届いた同じイベント（窓の外の重複）は、dedupe の判断を別の id で足して、配信しない。
    """
    targets = route(event, deps.config.assignments)
    return [_triage_for(event, sequence_number, a, deps) for a in targets or [None]]


def _triage_for(
    event: GatewayEvent, sequence_number: int, assignment: Assignment | None, deps: TriageDeps
) -> TriageDecision:
    key = event.event_key
    project_id = assignment.project_id if assignment else NO_PROJECT
    decision_id = f"{key}:{project_id}"

    doc = deps.decisions.get(key, decision_id)
    if doc is None:
        doc = _decide(event, sequence_number, assignment, deps)
        if not deps.decisions.create(doc):
            # 別のメッセージが先に書いた。読み直して、先に書かれたものとして扱う。
            existing = deps.decisions.get(key, decision_id)
            if existing is None:
                raise RuntimeError(f"判断 {decision_id} を作れず、読むこともできない")
            doc = existing

    if doc.status == "decided":
        # 判断は済んだが、配信の前に落ちた。保存した判断で配信からやり直す。
        _deliver(doc, event, deps)
        doc = doc.model_copy(update={"status": "delivered"})
        deps.decisions.replace(doc)

    if doc.sequence_number == sequence_number:
        return doc
    dup = _duplicate_of(doc, event, sequence_number, deps)
    deps.decisions.create(dup)  # 同じ重複のメッセージが再配信されたときは、すでにあってよい
    log.info("重複 event_key=%s project=%s seq=%d を捨てた", key, project_id, sequence_number)
    return dup


def _decide(
    event: GatewayEvent, sequence_number: int, assignment: Assignment | None, deps: TriageDeps
) -> TriageDecision:
    now = deps.clock()
    ruleset = deps.config.ruleset
    base = {
        "event_key": event.event_key,
        "ruleset_version": ruleset.version,
        "sequence_number": sequence_number,
        "event_type": event.type,
        "subject": event.subject,
        "received_at": event.time,
        "decided_at": now,
    }
    if assignment is None:
        return TriageDecision(
            **base,
            id=f"{event.event_key}:{NO_PROJECT}",
            project_id=NO_PROJECT,
            tenant_id=NO_PROJECT,
            decision="ignore",
            decided_by="rule",
            rule_id="routing:no-assignment",
            urgency="low",
            reason="担当するプロジェクトがない",
            status="delivered",  # 届けるものがない
        )

    scope = {
        **base,
        "id": f"{event.event_key}:{assignment.project_id}",
        "project_id": assignment.project_id,
        "tenant_id": assignment.tenant_id,
    }
    hit = apply_rules(event, assignment.project_id, ruleset)
    if hit is not None and hit.rule.action != "triage":
        return _by_rule(scope, hit)
    return _by_model(scope, event, assignment, hit, deps)


def _by_rule(scope: dict, hit: RuleHit) -> TriageDecision:
    rule = hit.rule
    assert rule.action != "triage"
    return TriageDecision(
        **scope,
        decision=rule.action,
        decided_by="rule",
        rule_id=rule.rule_id,
        urgency=rule.urgency,
        reason=f"ルール {rule.rule_id}（{rule.layer}）が {rule.action} と決めた",
        status="delivered" if rule.action == "ignore" else "decided",
    )


def _by_model(
    scope: dict, event: GatewayEvent, assignment: Assignment, hit: RuleHit | None, deps: TriageDeps
) -> TriageDecision:
    charter = deps.charter(assignment.tenant_id, assignment.project_id)[:CHARTER_EXCERPT_CHARS]
    verdict = deps.model.decide(summarize(event), charter)
    rule_id = hit.rule.rule_id if hit else None
    routed_by = f"ルール {rule_id} がモデルに回した。" if hit else "どのルールにも当たらなかった。"

    if verdict.choice is None:
        decision: Decision = "record"
        reason = f"{routed_by}モデルが回答を拒否したので record にした"
    else:
        top = verdict.probabilities.get(verdict.choice, 0.0)
        if top < CONFIDENCE_THRESHOLD:
            decision = "record"
            reason = (
                f"{routed_by}モデルは {verdict.choice} を選んだが、確率 {top:.2f} が"
                f"しきい値 {CONFIDENCE_THRESHOLD} に届かないので record にした"
            )
        else:
            decision = verdict.choice
            reason = f"{routed_by}モデルが {decision} を確率 {top:.2f} で選んだ"
    return TriageDecision(
        **scope,
        decision=decision,
        decided_by="model",
        rule_id=rule_id,
        probabilities=verdict.probabilities,
        confidence=verdict.confidence,
        urgency=verdict.urgency,
        reason=reason,
        status="delivered" if decision == "ignore" else "decided",
    )


def _duplicate_of(
    doc: TriageDecision, event: GatewayEvent, sequence_number: int, deps: TriageDeps
) -> TriageDecision:
    return TriageDecision(
        id=f"{doc.id}:dup:{sequence_number}",
        event_key=doc.event_key,
        project_id=doc.project_id,
        tenant_id=doc.tenant_id,
        decision="ignore",
        decided_by="dedupe",
        ruleset_version=deps.config.ruleset.version,
        urgency="low",
        reason=f"重複。{doc.id} は sequence {doc.sequence_number} で処理済み（{doc.decision}）",
        status="delivered",
        sequence_number=sequence_number,
        event_type=event.type,
        subject=event.subject,
        received_at=event.time,
        decided_at=deps.clock(),
    )


def _deliver(doc: TriageDecision, event: GatewayEvent, deps: TriageDeps) -> None:
    event_id = inbox_event_id(doc.event_key, doc.project_id)
    summary = summarize(event)
    if doc.decision != "ignore":
        log.info(
            "配信 %s event_key=%s project=%s event_id=%s",
            doc.decision,
            doc.event_key,
            doc.project_id,
            event_id,
        )
    if doc.decision == "wake":
        deps.inbox.send(
            InboxEvent(
                event_id=event_id,
                tenant_id=doc.tenant_id,
                project_id=doc.project_id,
                kind="source",
                source="triage",
                event_key=doc.event_key,
                urgency=doc.urgency,
                received_at=doc.received_at,
                # M2 には GatewayEvent の保管先がない。エージェントに渡す内容は要約をここに持つ。
                text=f"{summary}\ntriage: {doc.reason}",
            )
        )
    elif doc.decision == "record":
        deps.pending.add(
            PendingEvent(
                id=event_id,
                project_id=doc.project_id,
                tenant_id=doc.tenant_id,
                event_key=doc.event_key,
                event_type=doc.event_type,
                subject=doc.subject,
                summary=summary,
                urgency=doc.urgency,
                received_at=doc.received_at,
                decision_id=doc.id,
                reason=doc.reason,
            )
        )
